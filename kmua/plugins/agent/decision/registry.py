"""Pluggable protocol registry and cached factory for decision models."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx

from kmua.config import ProviderConfig, app_config

from .base import DecisionModel
from .protocols import GeminiDecisionModel, SystemOneDecisionModel
from .types import DecisionConfigError

_DECISION_MODEL_CACHE_MAX = 64

_PROTOCOL_REGISTRY: dict[str, type[DecisionModel]] = {}
_PROTOCOL_ALIASES: dict[str, str] = {}
_decision_model_cache: OrderedDict[tuple[Any, ...], DecisionModel] = OrderedDict()


def _normalize_protocol_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def register_decision_protocol(
    name: str,
    model_cls: type[DecisionModel],
    *,
    aliases: Iterable[str] = (),
    overwrite: bool = False,
) -> None:
    """Register a pluggable :class:`DecisionModel` protocol implementation.

    Custom protocols can then be selected via ``ProviderConfig.decision_protocol``,
    ``ProviderConfig.api_type``, an inline spec prefix ``"<protocol>:<provider>/<model>"``,
    or the explicit ``protocol=`` argument of :func:`make_decision_model`.
    """
    canonical = _normalize_protocol_name(name)
    if not canonical:
        raise DecisionConfigError("Decision protocol name must be non-empty")
    if not issubclass(model_cls, DecisionModel):
        raise DecisionConfigError(
            f"{model_cls!r} must be a subclass of DecisionModel"
        )
    if canonical in _PROTOCOL_REGISTRY and not overwrite:
        raise DecisionConfigError(
            f"Decision protocol {canonical!r} is already registered"
        )
    _PROTOCOL_REGISTRY[canonical] = model_cls
    for alias in aliases:
        norm = _normalize_protocol_name(alias)
        if norm and norm != canonical:
            if norm in _PROTOCOL_REGISTRY and not overwrite:
                raise DecisionConfigError(
                    f"Alias {norm!r} collides with registered protocol"
                )
            _PROTOCOL_ALIASES[norm] = canonical
    _decision_model_cache.clear()


def unregister_decision_protocol(name: str) -> None:
    """Remove a registered protocol (and any aliases pointing to it)."""
    canonical = resolve_protocol_name(name)
    if canonical is None:
        return
    _PROTOCOL_REGISTRY.pop(canonical, None)
    for alias in [k for k, v in _PROTOCOL_ALIASES.items() if v == canonical]:
        _PROTOCOL_ALIASES.pop(alias, None)
    _decision_model_cache.clear()


def resolve_protocol_name(name: str | None) -> str | None:
    """Resolve a protocol name or alias to its canonical registered name."""
    if not name:
        return None
    norm = _normalize_protocol_name(name)
    if norm in _PROTOCOL_REGISTRY:
        return norm
    return _PROTOCOL_ALIASES.get(norm)


def get_decision_protocol(name: str) -> type[DecisionModel]:
    """Return the :class:`DecisionModel` subclass registered for *name*."""
    canonical = resolve_protocol_name(name)
    if canonical is None:
        available = ", ".join(sorted(_PROTOCOL_REGISTRY))
        raise DecisionConfigError(
            f"Unknown decision protocol {name!r}. Available: {available}"
        )
    return _PROTOCOL_REGISTRY[canonical]


def list_decision_protocols() -> tuple[str, ...]:
    """Return all canonical registered decision protocol names."""
    return tuple(sorted(_PROTOCOL_REGISTRY))


def clear_decision_model_cache() -> None:
    """Evict all cached :class:`DecisionModel` instances."""
    _decision_model_cache.clear()


def parse_decision_spec(spec: str) -> tuple[str | None, str, str]:
    """Parse ``[protocol:][provider/]model`` into ``(protocol, provider, model)``.

    An inline protocol prefix is recognized only when ``:`` appears before any
    ``/`` and the prefix matches a registered protocol name or alias, so model
    tags containing colons (e.g. ``local/qwen3:8b``) are never misparsed.
    """
    raw = spec.strip()
    if not raw:
        raise DecisionConfigError("Decision model spec must be non-empty")

    inline_protocol: str | None = None
    head, sep, tail = raw.partition(":")
    if sep and "/" not in head:
        resolved = resolve_protocol_name(head)
        if resolved is not None:
            inline_protocol = resolved
            raw = tail.strip()
            if not raw:
                raise DecisionConfigError(
                    f"Decision model spec {spec!r} is missing a model name"
                )

    if "/" in raw:
        provider_name, _, model_name = raw.partition("/")
        provider_name = provider_name.strip()
        model_name = model_name.strip()
    else:
        provider_name = "default"
        model_name = raw

    if not provider_name or not model_name:
        raise DecisionConfigError(f"Invalid decision model spec: {spec!r}")
    return inline_protocol, provider_name, model_name


def infer_decision_protocol(
    cfg: ProviderConfig,
    model_name: str,
    *,
    explicit_protocol: str | None = None,
) -> str:
    """Determine which registered decision protocol to use for *(cfg, model_name)*.

    Precedence:
    1. Explicit *explicit_protocol* (function argument or inline spec prefix)
    2. ``cfg.decision_protocol``
    3. ``cfg.api_type`` if it matches a registered decision protocol/alias
    4. Heuristic from provider URL / model name (Gemini Decisions vs System One)
    5. Default ``"systemone"``
    """
    if explicit_protocol is not None:
        canonical = resolve_protocol_name(explicit_protocol)
        if canonical is None:
            available = ", ".join(sorted(_PROTOCOL_REGISTRY))
            raise DecisionConfigError(
                f"Unknown decision protocol {explicit_protocol!r}. "
                f"Available: {available}"
            )
        return canonical

    if cfg.decision_protocol:
        canonical = resolve_protocol_name(cfg.decision_protocol)
        if canonical is None:
            available = ", ".join(sorted(_PROTOCOL_REGISTRY))
            raise DecisionConfigError(
                f"Provider has unknown decision_protocol {cfg.decision_protocol!r}. "
                f"Available: {available}"
            )
        return canonical

    api_type_proto = resolve_protocol_name(cfg.api_type)
    if api_type_proto is not None:
        return api_type_proto

    url_parts = urlsplit(cfg.url.strip())
    host = url_parts.netloc.lower()
    path = url_parts.path.rstrip("/").lower()
    lower_model = model_name.strip().lower()

    if (
        path.endswith("/decisions")
        or "generativelanguage.googleapis.com" in host
        or lower_model.startswith("gemini-decision")
    ):
        return "gemini_decision"

    if (
        path.endswith("/systemone")
        or "typesafe.ai" in host
        or lower_model.startswith("jev")
    ):
        return "systemone"

    return "systemone"


def make_decision_model(
    spec: str,
    *,
    protocol: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    max_retries: int | None = None,
    default_timeout: float | None = None,
) -> DecisionModel:
    """Build (or reuse cached) :class:`DecisionModel` for a model spec.

    Accepts ``"provider/model"``, bare ``"model"`` (uses ``"default"``), or
    ``"<protocol>:<provider>/<model>"`` to override the protocol inline.
    """
    inline_protocol, provider_name, model_name = parse_decision_spec(spec)
    providers = app_config.agent_providers
    if provider_name not in providers:
        raise DecisionConfigError(
            f"Provider {provider_name!r} not found in agent_providers. "
            f"Available: {list(providers.keys())}"
        )
    cfg = providers[provider_name]
    if not cfg.url or not cfg.url.strip():
        raise DecisionConfigError(
            f"Provider {provider_name!r} has an empty url for decision model {model_name!r}"
        )

    resolved_protocol = infer_decision_protocol(
        cfg,
        model_name,
        explicit_protocol=protocol or inline_protocol,
    )
    model_cls = get_decision_protocol(resolved_protocol)

    effective_retries = (
        app_config.agent_decision_max_retries
        if max_retries is None
        else max(0, int(max_retries))
    )
    if default_timeout is not None:
        effective_timeout: float | None = (
            float(default_timeout) if default_timeout > 0 else None
        )
    else:
        cfg_timeout = (
            app_config.agent_decision_timeout
            if app_config.agent_decision_timeout is not None
            else app_config.agent_small_model_timeout
        )
        effective_timeout = float(cfg_timeout) if cfg_timeout > 0 else None

    if http_client is not None:
        return model_cls(
            model_name,
            base_url=cfg.url,
            api_key=cfg.key,
            proxy=cfg.proxy,
            http_client=http_client,
            max_retries=effective_retries,
            default_timeout=effective_timeout,
        )

    cache_key = (
        resolved_protocol,
        model_cls,
        provider_name,
        model_name,
        cfg.url,
        cfg.key,
        cfg.api_type,
        cfg.decision_protocol,
        cfg.proxy,
        app_config.agent_proxy,
        effective_retries,
        effective_timeout,
    )
    cached = _decision_model_cache.get(cache_key)
    if cached is not None:
        _decision_model_cache.move_to_end(cache_key)
        return cached

    built = model_cls(
        model_name,
        base_url=cfg.url,
        api_key=cfg.key,
        proxy=cfg.proxy,
        max_retries=effective_retries,
        default_timeout=effective_timeout,
    )
    if len(_decision_model_cache) >= _DECISION_MODEL_CACHE_MAX:
        _decision_model_cache.popitem(last=False)
    _decision_model_cache[cache_key] = built
    return built


def _register_builtin_protocols() -> None:
    register_decision_protocol(
        SystemOneDecisionModel.protocol,
        SystemOneDecisionModel,
        aliases=("system_one", "typesafe", "jev"),
        overwrite=True,
    )
    register_decision_protocol(
        GeminiDecisionModel.protocol,
        GeminiDecisionModel,
        aliases=("gemini", "gemini-decision", "google"),
        overwrite=True,
    )


_register_builtin_protocols()
