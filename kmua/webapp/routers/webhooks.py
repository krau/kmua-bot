"""Payment webhook endpoints (unauthenticated by panel JWT; verified per provider)."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from kmua.common.utils import spawn
from kmua.config import app_config
from kmua.logger import logger
from kmua.payments import service as payment_service

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


@router.post("/afdian/{secret}")
async def afdian_webhook(secret: str, request: Request) -> dict[str, Any]:
    """Receive Afdian order webhook wake-up and trigger API-verified fulfillment.

    The webhook payload is never trusted directly: `out_trade_no` is treated
    strictly as a wake-up hint and verified against Afdian's authenticated
    `query-order` endpoint before granting credits or posting sponsor thanks.
    """
    expected = app_config.payment_afdian_webhook_secret.strip()
    if not (
        app_config.payment_enabled
        and app_config.payment_afdian_enabled
        and expected
        and hmac.compare_digest(secret.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(status_code=404, detail="Not found")

    try:
        payload = await request.json()
    except Exception:
        return {"ec": 200, "em": ""}

    data_obj = payload.get("data") if isinstance(payload, dict) else None
    order = data_obj.get("order") if isinstance(data_obj, dict) else None
    out_trade_no = (
        str(order.get("out_trade_no") or "").strip()
        if isinstance(order, dict)
        else ""
    )
    if out_trade_no:
        logger.info(f"payments: Afdian webhook received for order {out_trade_no}")
        spawn(
            _verify_afdian_order_safe(out_trade_no),
            name=f"afdian-webhook-{out_trade_no}",
        )

    return {"ec": 200, "em": ""}


async def _verify_afdian_order_safe(out_trade_no: str) -> None:
    try:
        await payment_service.handle_afdian_webhook(out_trade_no)
    except Exception as e:
        logger.warning(
            f"payments: Afdian webhook verification failed for {out_trade_no}: "
            f"{e.__class__.__name__}: {e}"
        )
