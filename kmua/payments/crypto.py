"""Read-only on-chain pollers for USDT-TRC20 (TronGrid) and USDC-EVM (JSON-RPC)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from kmua import database
from kmua.config import app_config
from kmua.logger import logger

from .chains import (
    ERC20_TRANSFER_TOPIC,
    TRC20_USDT_DECIMALS,
    TRON_EXPLORER_TX_PREFIX,
    EvmUsdcChain,
    dust_threshold_decimal,
    enabled_evm_chains,
    evm_rpc_url,
    normalize_evm_address,
    pad_evm_address_topic,
    units_to_decimal,
    unpad_evm_address_topic,
)

TRONGRID_API_BASE = "https://api.trongrid.io"


@dataclass(frozen=True)
class CryptoTransfer:
    provider: str  # "trc20_usdt" | "evm_usdc"
    chain: str  # "tron" | "base" | "arbitrum" | ...
    currency: str  # "USDT" | "USDC"
    tx_hash: str
    log_index: int
    from_address: str
    to_address: str
    amount: Decimal
    tx_url: str
    block_or_ts: int

    @property
    def external_tx_id(self) -> str:
        return f"{self.chain}:{self.tx_hash.lower()}:{self.log_index}"


async def poll_trc20_usdt(
    *, http_client: httpx.AsyncClient | None = None
) -> list[CryptoTransfer]:
    """Poll newly confirmed incoming USDT-TRC20 transfers to the configured Tron address.

    On first run (no stored cursor), initializes the cursor to `now` so
    historical transfers are never replayed into sponsor announcements.
    """
    address = app_config.payment_trc20_address.strip()
    contract = app_config.payment_trc20_usdt_contract.strip()
    if not address or not contract:
        return []

    cursor_key = "trc20_usdt:tron"
    raw_cursor = await database.get_payment_cursor(cursor_key)
    now_ms = int(time.time() * 1000)
    if raw_cursor is None:
        await database.set_payment_cursor(cursor_key, str(now_ms))
        logger.info(
            f"payments: initialized TRC20 cursor at {now_ms} for {address[:6]}...{address[-4:]}"
        )
        return []

    min_ts = max(0, int(raw_cursor) - 60_000)  # 60s overlap; DB unique constraint deduplicates
    headers: dict[str, str] = {"Accept": "application/json"}
    if app_config.payment_trc20_trongrid_api_key.strip():
        headers["TRON-PRO-API-KEY"] = app_config.payment_trc20_trongrid_api_key.strip()

    url = f"{TRONGRID_API_BASE}/v1/accounts/{address}/transactions/trc20"
    params = {
        "only_confirmed": "true",
        "only_to": "true",
        "contract_address": contract,
        "min_timestamp": str(min_ts),
        "limit": "50",
        "order_by": "block_timestamp,asc",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await client.get(url, params=params, headers=headers)
        resp.raise_for_status()
        body = resp.json()
    finally:
        if owns_client:
            await client.aclose()

    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []

    dust_floor = dust_threshold_decimal()
    transfers: list[CryptoTransfer] = []
    max_ts = int(raw_cursor)
    tx_seen_counts: dict[str, int] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        tx_hash = str(row.get("transaction_id") or "").strip()
        to_addr = str(row.get("to") or "").strip()
        from_addr = str(row.get("from") or "").strip()
        if not tx_hash or to_addr != address:
            continue
        tx_key = tx_hash.lower()
        per_tx_index = tx_seen_counts.get(tx_key, 0)
        tx_seen_counts[tx_key] = per_tx_index + 1
        token_info = row.get("token_info") if isinstance(row.get("token_info"), dict) else {}
        decimals = int(token_info.get("decimals", TRC20_USDT_DECIMALS))
        try:
            amount = units_to_decimal(row.get("value", "0"), decimals=decimals)
        except Exception:
            continue
        ts = int(row.get("block_timestamp") or 0)
        if ts > max_ts:
            max_ts = ts
        if amount < dust_floor:
            continue
        transfers.append(
            CryptoTransfer(
                provider=database.PROVIDER_TRC20_USDT,
                chain="tron",
                currency="USDT",
                tx_hash=tx_hash,
                log_index=per_tx_index,
                from_address=from_addr,
                to_address=to_addr,
                amount=amount,
                tx_url=f"{TRON_EXPLORER_TX_PREFIX}{tx_hash}",
                block_or_ts=ts,
            )
        )

    if max_ts > int(raw_cursor):
        await database.set_payment_cursor(cursor_key, str(max_ts))

    return transfers


async def _evm_rpc_call(
    client: httpx.AsyncClient, rpc_url: str, method: str, params: list[Any]
) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    resp = await client.post(rpc_url, json=payload)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or "error" in data:
        raise RuntimeError(f"EVM RPC {method} error: {data.get('error') if isinstance(data, dict) else data}")
    return data.get("result")


async def poll_evm_usdc_chain(
    chain: EvmUsdcChain, *, http_client: httpx.AsyncClient | None = None
) -> list[CryptoTransfer]:
    """Poll confirmed incoming USDC ERC-20 `Transfer` logs on one EVM chain.

    First run seeds the cursor to `latest_block - confirmations` so historical
    transfers are never replayed.
    """
    raw_addr = app_config.payment_evm_address.strip()
    if not raw_addr:
        return []
    receive_addr = normalize_evm_address(raw_addr)
    rpc = evm_rpc_url(chain)
    cursor_key = f"evm_usdc:{chain.key}"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    try:
        latest_hex = await _evm_rpc_call(client, rpc, "eth_blockNumber", [])
        latest_block = int(latest_hex, 16)
        safe_head = max(0, latest_block - chain.confirmations)

        raw_cursor = await database.get_payment_cursor(cursor_key)
        if raw_cursor is None:
            await database.set_payment_cursor(cursor_key, str(safe_head))
            logger.info(
                f"payments: initialized EVM USDC cursor for {chain.key} at block {safe_head}"
            )
            return []

        last_block = int(raw_cursor)
        if safe_head <= last_block:
            return []

        start_block = last_block + 1
        # Bound catch-up span if the bot was offline for a long time (prevent huge RPC bursts).
        max_total_blocks = chain.max_block_span * 10
        if safe_head - start_block > max_total_blocks:
            logger.warning(
                f"payments: {chain.key} lag ({safe_head - start_block} blocks) exceeds catch-up "
                f"cap; advancing start block"
            )
            start_block = safe_head - max_total_blocks

        to_topic = pad_evm_address_topic(receive_addr)
        dust_floor = dust_threshold_decimal()
        transfers: list[CryptoTransfer] = []

        cur = start_block
        while cur <= safe_head:
            end = min(safe_head, cur + chain.max_block_span - 1)
            logs = await _evm_rpc_call(
                client,
                rpc,
                "eth_getLogs",
                [
                    {
                        "fromBlock": hex(cur),
                        "toBlock": hex(end),
                        "address": chain.usdc_contract,
                        "topics": [ERC20_TRANSFER_TOPIC, None, to_topic],
                    }
                ],
            )
            if isinstance(logs, list):
                for entry in logs:
                    if not isinstance(entry, dict) or entry.get("removed"):
                        continue
                    tx_hash = str(entry.get("transactionHash") or "").strip()
                    topics = entry.get("topics") or []
                    if not tx_hash or len(topics) < 3:
                        continue
                    from_addr = unpad_evm_address_topic(str(topics[1]))
                    to_addr = unpad_evm_address_topic(str(topics[2]))
                    if to_addr != receive_addr:
                        continue
                    raw_val_hex = str(entry.get("data") or "0x0")
                    try:
                        amount = units_to_decimal(
                            int(raw_val_hex, 16), decimals=chain.decimals
                        )
                    except Exception:
                        continue
                    if amount < dust_floor:
                        continue
                    log_index = int(str(entry.get("logIndex") or "0x0"), 16)
                    block_num = int(str(entry.get("blockNumber") or "0x0"), 16)
                    transfers.append(
                        CryptoTransfer(
                            provider=database.PROVIDER_EVM_USDC,
                            chain=chain.key,
                            currency="USDC",
                            tx_hash=tx_hash,
                            log_index=log_index,
                            from_address=from_addr,
                            to_address=to_addr,
                            amount=amount,
                            tx_url=f"{chain.explorer_tx_prefix}{tx_hash}",
                            block_or_ts=block_num,
                        )
                    )
            await database.set_payment_cursor(cursor_key, str(end))
            cur = end + 1

        return transfers
    finally:
        if owns_client:
            await client.aclose()


async def poll_all_crypto_transfers() -> list[CryptoTransfer]:
    """Poll TRC20 USDT and all enabled EVM USDC chains, isolating per-chain errors."""
    if not app_config.payment_crypto_enabled:
        return []
    results: list[CryptoTransfer] = []
    if app_config.payment_trc20_address.strip():
        try:
            results.extend(await poll_trc20_usdt())
        except Exception as e:
            logger.warning(
                f"payments: TRC20 poll failed: {e.__class__.__name__}: {e}"
            )
    for chain in enabled_evm_chains():
        try:
            results.extend(await poll_evm_usdc_chain(chain))
        except Exception as e:
            logger.warning(
                f"payments: EVM USDC poll failed on {chain.key}: "
                f"{e.__class__.__name__}: {e}"
            )
    return results


__all__ = [
    "TRONGRID_API_BASE",
    "CryptoTransfer",
    "poll_all_crypto_transfers",
    "poll_evm_usdc_chain",
    "poll_trc20_usdt",
]
