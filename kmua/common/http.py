"""Shared pooled HTTP client factories for agent and general bot requests.

Centralises ``httpx.AsyncClient`` pooling so repeated requests (model calls,
per-chat overrides, RSS polling, media/link fetching) reuse TCP/TLS connections
instead of creating and tearing down a new connection pool on every call.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

import httpx
import httpx2

from kmua.config import app_config

_POOL_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=30,
    keepalive_expiry=60.0,
)
_HTTPX2_POOL_LIMITS = httpx2.Limits(
    max_connections=100,
    max_keepalive_connections=30,
    keepalive_expiry=60.0,
)

# Cache: proxy URL (or "" for direct agent client) -> httpx.AsyncClient / httpx2.AsyncClient
_clients: dict[str, httpx.AsyncClient] = {}
_httpx2_clients: dict[str, httpx2.AsyncClient] = {}
_outbound_clients: dict[tuple[str, bool], httpx.AsyncClient] = {}
_shared_client: httpx.AsyncClient | None = None
_no_redirect_client: httpx.AsyncClient | None = None


def resolve_outbound_proxy() -> str | None:
    """Return the configured egress proxy URL for external content fetches, if any."""
    raw = getattr(app_config, "outbound_proxy", None)
    if raw:
        stripped = str(raw).strip()
        if stripped:
            return stripped
    return None


def _self_hosted_hosts() -> set[str]:
    """Hostnames of configured internal/self-hosted companion services."""
    hosts: set[str] = set()
    for field in (
        "manyacg_api_url",
        "aniobjcut_api_url",
        "infographic_api_url",
        "btts_api_url",
        "agent_crawl_api_url",
        "webapp_url",
    ):
        val = getattr(app_config, field, None)
        if not val:
            continue
        try:
            host = urlparse(str(val)).hostname
        except Exception:
            host = None
        if host:
            hosts.add(host.lower().rstrip("."))
    return hosts


def is_internal_or_self_hosted_url(url: str) -> bool:
    """True when *url* targets loopback/private networks or a configured companion service."""
    try:
        host = urlparse(url).hostname
    except Exception:
        return False
    if not host:
        return False
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        ip = None
    if ip is not None and not ip.is_global:
        return True
    return lowered in _self_hosted_hosts()


def _redact_proxy_url(proxy: str) -> str:
    """Strip credentials from a proxy URL before including it in errors or logs."""
    try:
        parsed = urlparse(proxy)
    except Exception:
        return "<redacted>"
    if not parsed.scheme or not parsed.hostname:
        return "<redacted>"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    auth = "<redacted>@" if (parsed.username is not None or parsed.password is not None) else ""
    return f"{parsed.scheme}://{auth}{host}{port}"


def _resolve_proxy(provider_proxy: str | None) -> str | None:
    """Return the effective proxy URL for the current call.

    Precedence: explicit provider ``proxy`` > global ``agent_proxy``.
    Empty strings are treated as unset.
    """
    if provider_proxy:
        stripped = provider_proxy.strip()
        if stripped:
            return stripped
    global_proxy = getattr(app_config, "agent_proxy", None)
    if global_proxy:
        stripped = str(global_proxy).strip()
        if stripped:
            return stripped
    return None


def get_agent_http_client(
    provider_proxy: str | None = None,
) -> httpx.AsyncClient | None:
    """Return a cached ``httpx.AsyncClient`` configured for the resolved proxy.

    Returns ``None`` when no proxy is configured (callers that still want a
    shared direct pool can use :func:`get_agent_direct_http_client`).
    """
    proxy = _resolve_proxy(provider_proxy)
    if proxy is None:
        return None

    cached = _clients.get(proxy)
    if cached is not None and not cached.is_closed:
        return cached

    try:
        client = httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=_POOL_LIMITS,
            trust_env=True,
        )
    except Exception as exc:  # pragma: no cover - invalid proxy URL
        raise ValueError(
            f"Invalid proxy URL {_redact_proxy_url(proxy)!r}: {exc.__class__.__name__}"
        ) from None

    _clients[proxy] = client
    return client


def get_agent_direct_http_client() -> httpx.AsyncClient:
    """Return a process-wide pooled direct ``httpx.AsyncClient`` for agent calls."""
    cached = _clients.get("")
    if cached is not None and not cached.is_closed:
        return cached
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=10.0),
        limits=_POOL_LIMITS,
        trust_env=True,
    )
    _clients[""] = client
    return client


def get_agent_httpx2_client(
    provider_proxy: str | None = None,
) -> httpx2.AsyncClient:
    """Return a cached pooled ``httpx2.AsyncClient`` for pydantic-ai OpenAI providers."""
    proxy = _resolve_proxy(provider_proxy)
    key = proxy or ""
    cached = _httpx2_clients.get(key)
    if cached is not None and not cached.is_closed:
        return cached
    try:
        client = httpx2.AsyncClient(
            proxy=proxy,
            timeout=httpx2.Timeout(60.0, connect=10.0),
            limits=_HTTPX2_POOL_LIMITS,
            trust_env=True,
        )
    except Exception as exc:  # pragma: no cover - invalid proxy URL
        raise ValueError(
            f"Invalid proxy URL {_redact_proxy_url(proxy)!r}: {exc.__class__.__name__}"
        ) from None
    _httpx2_clients[key] = client
    return client


def get_shared_http_client() -> httpx.AsyncClient:
    """Return a process-wide pooled ``httpx.AsyncClient`` (follows redirects)."""
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        return _shared_client
    _shared_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=_POOL_LIMITS,
        follow_redirects=True,
    )
    return _shared_client


def get_no_redirect_http_client() -> httpx.AsyncClient:
    """Return a process-wide pooled ``httpx.AsyncClient`` with follow_redirects=False."""
    global _no_redirect_client
    if _no_redirect_client is not None and not _no_redirect_client.is_closed:
        return _no_redirect_client
    _no_redirect_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=_POOL_LIMITS,
        follow_redirects=False,
    )
    return _no_redirect_client


def get_outbound_http_client(*, follow_redirects: bool = True) -> httpx.AsyncClient:
    """Return a pooled ``httpx.AsyncClient`` routed through ``outbound_proxy`` when set."""
    proxy = resolve_outbound_proxy()
    if proxy is None:
        return (
            get_shared_http_client()
            if follow_redirects
            else get_no_redirect_http_client()
        )
    key = (proxy, follow_redirects)
    cached = _outbound_clients.get(key)
    if cached is not None and not cached.is_closed:
        return cached
    try:
        client = httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=_POOL_LIMITS,
            follow_redirects=follow_redirects,
            trust_env=False,
        )
    except Exception as exc:  # pragma: no cover - invalid proxy URL
        raise ValueError(
            f"Invalid outbound_proxy URL {_redact_proxy_url(proxy)!r}: "
            f"{exc.__class__.__name__}"
        ) from None
    _outbound_clients[key] = client
    return client


def get_external_http_client(
    url: str, *, follow_redirects: bool = True
) -> httpx.AsyncClient:
    """Route external URLs through ``outbound_proxy`` while keeping internal/self-hosted
    services direct."""
    if is_internal_or_self_hosted_url(url):
        return (
            get_shared_http_client()
            if follow_redirects
            else get_no_redirect_http_client()
        )
    return get_outbound_http_client(follow_redirects=follow_redirects)


async def close_agent_http_clients() -> None:
    """Close all cached pooled HTTP clients (idempotent)."""
    global _shared_client, _no_redirect_client
    clients: list[httpx.AsyncClient | httpx2.AsyncClient] = [
        *_clients.values(),
        *_httpx2_clients.values(),
        *_outbound_clients.values(),
    ]
    _clients.clear()
    _httpx2_clients.clear()
    _outbound_clients.clear()
    if _shared_client is not None:
        clients.append(_shared_client)
        _shared_client = None
    if _no_redirect_client is not None:
        clients.append(_no_redirect_client)
        _no_redirect_client = None
    for client in clients:
        try:
            await client.aclose()
        except Exception:
            pass


__all__ = [
    "close_agent_http_clients",
    "get_agent_direct_http_client",
    "get_agent_http_client",
    "get_agent_httpx2_client",
    "get_external_http_client",
    "get_no_redirect_http_client",
    "get_outbound_http_client",
    "get_shared_http_client",
    "is_internal_or_self_hosted_url",
    "resolve_outbound_proxy",
]
