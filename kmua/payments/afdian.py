"""Afdian (爱发电) OpenAPI client, order classifier, and checkout URL builder."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from kmua.common.memory_store import memttlcache
from kmua.config import PaymentCreditPlan, app_config
from kmua.logger import logger

AFDIAN_API_BASE = "https://afdian.com/api/open"
AFDIAN_ORDER_STATUS_PAID = 2

_ORDER_NO_RE = re.compile(
    r"(?<![A-Za-z0-9])(KM[0-9A-F]{10})(?![A-Za-z0-9])", re.IGNORECASE
)
_TG_CHAT_BIND_RE = re.compile(r"(?:chat|group)\s*[:=：]\s*(-\d{6,})", re.IGNORECASE)
_TG_USER_BIND_RE = re.compile(r"(?:tg|uid|user)\s*[:=：]\s*(\d{5,})", re.IGNORECASE)

_SPONSOR_NAME_TTL = 3600
_MAX_SPONSOR_PAGES = 20


@dataclass(frozen=True)
class AfdianOrderClassification:
    is_credits_purchase: bool
    total_credits: int
    matched_plans: tuple[tuple[str, int], ...]  # ((plan_name, count), ...)
    # Sum of configured `cny_price * count`; compared against the paid amount.
    expected_cny: Decimal = Decimal("0")


def _price_dec(raw: str) -> Decimal:
    try:
        return Decimal(str(raw).strip())
    except InvalidOperation:
        return Decimal("0")


def sign_afdian_request(
    *, user_id: str, token: str, params_json: str, ts: int
) -> str:
    """Compute Afdian's official MD5 request signature."""
    raw = f"{token}params{params_json}ts{ts}user_id{user_id}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def _post_afdian(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    user_id = app_config.payment_afdian_user_id.strip()
    token = app_config.payment_afdian_token.strip()
    if not user_id or not token:
        raise RuntimeError("Afdian user_id or token is not configured")

    params_json = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    ts = int(time.time())
    payload = {
        "user_id": user_id,
        "params": params_json,
        "ts": ts,
        "sign": sign_afdian_request(
            user_id=user_id, token=token, params_json=params_json, ts=ts
        ),
    }
    url = f"{AFDIAN_API_BASE}/{endpoint.lstrip('/')}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict) or data.get("ec") != 200:
        em = data.get("em") if isinstance(data, dict) else repr(data)
        raise RuntimeError(f"Afdian API {endpoint} error: {em}")
    return data.get("data") or {}


async def query_orders_page(
    *, out_trade_no: str | None = None, page: int = 1
) -> tuple[list[dict[str, Any]], int]:
    """Fetch one page from Afdian `query-order` and return `(orders, total_page)`."""
    params: dict[str, Any] = {"page": page}
    if out_trade_no:
        params["out_trade_no"] = out_trade_no.strip()
    data = await _post_afdian("query-order", params)
    items = data.get("list") or []
    try:
        total_page = max(1, int(data.get("total_page") or 1))
    except (TypeError, ValueError):
        total_page = 1
    return [item for item in items if isinstance(item, dict)], total_page


async def query_orders(
    *, out_trade_no: str | None = None, page: int = 1
) -> list[dict[str, Any]]:
    """Fetch paid/recent orders from Afdian `query-order`."""
    items, _ = await query_orders_page(out_trade_no=out_trade_no, page=page)
    return items


async def query_sponsor_name(afdian_user_id: str) -> str | None:
    """Resolve an Afdian sponsor's display name (paginated and cached for 1 hour)."""
    uid = (afdian_user_id or "").strip()
    if not uid:
        return None
    cache_key = f"afdian:sponsor_name:{uid}"
    cached = await memttlcache.get(cache_key)
    if isinstance(cached, str):
        return cached or None
    try:
        page = 1
        while page <= _MAX_SPONSOR_PAGES:
            data = await _post_afdian("query-sponsor", {"page": page})
            entries = data.get("list") or []
            found_name: str | None = None
            for entry in entries:
                user_obj = entry.get("user") if isinstance(entry, dict) else None
                if not isinstance(user_obj, dict):
                    continue
                entry_uid = str(user_obj.get("user_id") or "").strip()
                entry_name = str(user_obj.get("name") or "").strip()
                if entry_uid and entry_name:
                    await memttlcache.set(
                        f"afdian:sponsor_name:{entry_uid}",
                        entry_name,
                        ttl=_SPONSOR_NAME_TTL,
                    )
                if entry_uid == uid:
                    found_name = entry_name
            if found_name is not None:
                if not found_name:
                    await memttlcache.set(cache_key, "", ttl=_SPONSOR_NAME_TTL)
                return found_name or None
            try:
                total_page = int(data.get("total_page") or 1)
            except (TypeError, ValueError):
                total_page = 1
            if not entries or page >= total_page:
                break
            page += 1
    except Exception as e:
        logger.debug(
            f"afdian: query-sponsor lookup failed for {uid}: {e.__class__.__name__}: {e}"
        )
        return None
    await memttlcache.set(cache_key, "", ttl=300)
    return None


def _plan_lookups(
    plans: list[PaymentCreditPlan] | None = None,
) -> tuple[dict[str, PaymentCreditPlan], dict[str, PaymentCreditPlan]]:
    plan_list = plans if plans is not None else app_config.payment_credit_plans
    by_sku: dict[str, PaymentCreditPlan] = {}
    by_plan: dict[str, PaymentCreditPlan] = {}
    for plan in plan_list:
        if plan.afdian_sku_id.strip():
            by_sku[plan.afdian_sku_id.strip()] = plan
        elif plan.afdian_plan_id.strip():
            # Only standalone (non-SKU) plans match by bare `plan_id`.
            by_plan[plan.afdian_plan_id.strip()] = plan
    return by_sku, by_plan


def classify_afdian_order(
    order: dict[str, Any],
    *,
    plans: list[PaymentCreditPlan] | None = None,
) -> AfdianOrderClassification:
    """Distinguish a paid Credits SKU order from an uncompensated donation.

    Matches `sku_detail[].sku_id` first (shop goods / SKU), then falls back to
    `plan_id` if configured. Orders that match no configured credit plan are
    treated as uncompensated sponsorships.
    """
    by_sku, by_plan = _plan_lookups(plans)
    sku_detail = order.get("sku_detail")
    matched: list[tuple[str, int]] = []
    total_credits = 0
    expected_cny = Decimal("0")

    if isinstance(sku_detail, list) and sku_detail:
        for item in sku_detail:
            if not isinstance(item, dict):
                continue
            sku_id = str(item.get("sku_id") or "").strip()
            if sku_id and sku_id in by_sku:
                plan = by_sku[sku_id]
                try:
                    count = max(1, int(item.get("count") or 1))
                except (TypeError, ValueError):
                    count = 1
                total_credits += plan.credits * count
                expected_cny += _price_dec(plan.cny_price) * count
                matched.append((plan.name, count))
        if matched:
            return AfdianOrderClassification(
                is_credits_purchase=True,
                total_credits=total_credits,
                matched_plans=tuple(matched),
                expected_cny=expected_cny,
            )

    plan_id = str(order.get("plan_id") or "").strip()
    if plan_id and plan_id in by_plan:
        plan = by_plan[plan_id]
        try:
            months = max(1, int(order.get("month") or 1))
        except (TypeError, ValueError):
            months = 1
        return AfdianOrderClassification(
            is_credits_purchase=True,
            total_credits=plan.credits * months,
            matched_plans=((plan.name, months),),
            expected_cny=_price_dec(plan.cny_price) * months,
        )

    return AfdianOrderClassification(
        is_credits_purchase=False, total_credits=0, matched_plans=()
    )


def extract_order_binding(
    order: dict[str, Any],
) -> tuple[str | None, int | None, int | None]:
    """Extract `(order_no, tg_user_id, tg_chat_id)` from `custom_order_id` or `remark`.

    Only explicit `tg:`/`uid:`/`user:` and `chat:`/`group:` prefixes bind a
    Telegram target; bare numbers in a remark are ignored so a casual note can
    never route credits to a stranger's account.
    """
    custom_id = str(order.get("custom_order_id") or "").strip()
    remark = str(order.get("remark") or "").strip()

    order_no: str | None = None
    for candidate in (custom_id, remark):
        if not candidate:
            continue
        m = _ORDER_NO_RE.search(candidate)
        if m:
            order_no = m.group(1).upper()
            break

    tg_user_id: int | None = None
    tg_chat_id: int | None = None
    if remark:
        mc = _TG_CHAT_BIND_RE.search(remark)
        if mc:
            tg_chat_id = int(mc.group(1))
        mu = _TG_USER_BIND_RE.search(remark)
        if mu:
            tg_user_id = int(mu.group(1))

    return order_no, tg_user_id, tg_chat_id


AFDIAN_CHECKOUT_BASE = "https://afdian.com/order/create"


def build_afdian_checkout_url(
    plan: PaymentCreditPlan, custom_order_id: str
) -> str | None:
    """Build an Afdian checkout URL carrying `custom_order_id` when supported.

    Priority:
    1. Explicit `plan.afdian_url` (with `custom_order_id` attached).
    2. Official `https://afdian.com/order/create` URL when `afdian_plan_id` is set
       (`product_type=1` + `sku` JSON when `afdian_sku_id` is also set; otherwise `product_type=0`).
    3. Fallback to `payment_afdian_profile_url` verbatim (profile pages do not
       forward `custom_order_id`, so we do not falsely append it).
    """
    explicit = plan.afdian_url.strip()
    if explicit:
        parsed = urlparse(explicit)
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        params["custom_order_id"] = custom_order_id
        return urlunparse(parsed._replace(query=urlencode(params)))

    plan_id = plan.afdian_plan_id.strip()
    sku_id = plan.afdian_sku_id.strip()
    if plan_id:
        params: dict[str, str] = {
            "product_type": "1" if sku_id else "0",
            "plan_id": plan_id,
            "custom_order_id": custom_order_id,
        }
        if sku_id:
            params["sku"] = json.dumps(
                [{"sku_id": sku_id, "count": 1}], separators=(",", ":")
            )
        return f"{AFDIAN_CHECKOUT_BASE}?{urlencode(params)}"

    profile_url = app_config.payment_afdian_profile_url.strip()
    return profile_url or None


def checkout_url_has_order_binding(url: str | None) -> bool:
    """True if `url` explicitly carries `custom_order_id` for automatic order binding."""
    if not url:
        return False
    params = dict(parse_qsl(urlparse(url).query, keep_blank_values=True))
    return bool(params.get("custom_order_id"))


__all__ = [
    "AFDIAN_API_BASE",
    "AFDIAN_CHECKOUT_BASE",
    "AFDIAN_ORDER_STATUS_PAID",
    "AfdianOrderClassification",
    "build_afdian_checkout_url",
    "checkout_url_has_order_binding",
    "classify_afdian_order",
    "extract_order_binding",
    "query_orders",
    "query_orders_page",
    "query_sponsor_name",
    "sign_afdian_request",
]
