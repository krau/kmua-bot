"""Read-only on-chain pollers for USDT-TRC20 (TronGrid) and USDC-EVM (JSON-RPC)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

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
_TRC20_PAGE_LIMIT = 200
_TRC20_MAX_PAGES = 25


def _redact_url(url: str) -> str:
    """Strip path/query credentials (e.g. Alchemy/Infura API keys) from RPC URLs."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return "<redacted-url>"
    return f"{parsed.scheme}://{parsed.netloc}/***"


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


@dataclass(frozen=True)
class CryptoPollBatch:
    """One atomic unit of fetched transfers paired with the cursor to commit AFTER processing."""

    cursor_key: str
    next_cursor: str | None
    transfers: list[CryptoTransfer]
    # Block range `(from, to)` skipped by the catch-up cap; needs manual reconciliation.
    skipped_range: tuple[int, int] | None = None


async def fetch_trc20_usdt_batches(
    *, http_client: httpx.AsyncClient | None = None
) -> list[CryptoPollBatch]:
    """Fetch newly confirmed incoming USDT-TRC20 transfers with full cursor pagination.

    Does NOT advance the stored cursor (except first-boot seeding at `now`) so callers
    can commit the cursor only after all transfers have been safely processed.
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

    current_cursor = int(raw_cursor)
    min_ts = max(0, current_cursor - 60_000)  # 60s overlap; DB unique constraint deduplicates
    headers: dict[str, str] = {"Accept": "application/json"}
    if app_config.payment_trc20_trongrid_api_key.strip():
        headers["TRON-PRO-API-KEY"] = app_config.payment_trc20_trongrid_api_key.strip()

    url = f"{TRONGRID_API_BASE}/v1/accounts/{address}/transactions/trc20"
    base_params = {
        "only_confirmed": "true",
        "only_to": "true",
        "contract_address": contract,
        "min_timestamp": str(min_ts),
        "limit": str(_TRC20_PAGE_LIMIT),
        "order_by": "block_timestamp,asc",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    all_rows: list[dict[str, Any]] = []
    truncated = False
    try:
        fingerprint: str | None = None
        seen_fingerprints: set[str] = set()
        for page_idx in range(_TRC20_MAX_PAGES):
            params = dict(base_params)
            if fingerprint:
                params["fingerprint"] = fingerprint
            try:
                resp = await client.get(url, params=params, headers=headers)
                resp.raise_for_status()
                body = resp.json()
            except httpx.HTTPStatusError as e:
                raise RuntimeError(
                    f"TronGrid HTTP {e.response.status_code} from {_redact_url(url)}"
                ) from None
            except httpx.RequestError as e:
                raise RuntimeError(
                    f"TronGrid request error ({e.__class__.__name__}) from {_redact_url(url)}"
                ) from None

            rows = body.get("data") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError("TronGrid returned invalid data field")
            for row in rows:
                if isinstance(row, dict):
                    all_rows.append(row)

            meta = body.get("meta") if isinstance(body, dict) else None
            next_fp = (
                str(meta.get("fingerprint") or "").strip()
                if isinstance(meta, dict)
                else ""
            )
            if not next_fp or not rows or next_fp in seen_fingerprints:
                break
            seen_fingerprints.add(next_fp)
            fingerprint = next_fp
            if page_idx + 1 >= _TRC20_MAX_PAGES:
                truncated = True
                logger.warning(
                    f"payments: TRC20 poll hit page cap ({_TRC20_MAX_PAGES} pages, "
                    f"{len(all_rows)} rows); will continue on next tick"
                )
    finally:
        if owns_client:
            await client.aclose()

    dust_floor = dust_threshold_decimal()
    transfers: list[CryptoTransfer] = []
    max_ts = current_cursor
    tx_seen_counts: dict[str, int] = {}

    for row in all_rows:
        tx_hash = str(row.get("transaction_id") or "").strip()
        to_addr = str(row.get("to") or "").strip()
        from_addr = str(row.get("from") or "").strip()
        if not tx_hash or to_addr != address:
            continue
        tx_key = tx_hash.lower()
        per_tx_index = tx_seen_counts.get(tx_key, 0)
        tx_seen_counts[tx_key] = per_tx_index + 1
        token_info = (
            row.get("token_info") if isinstance(row.get("token_info"), dict) else {}
        )
        try:
            decimals = int(token_info.get("decimals", TRC20_USDT_DECIMALS))
            amount = units_to_decimal(row.get("value", "0"), decimals=decimals)
            ts = int(row.get("block_timestamp") or 0)
        except (TypeError, ValueError, ArithmeticError):
            logger.warning(
                f"payments: skipping malformed TronGrid row for tx {tx_hash}"
            )
            continue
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

    # When truncated at page cap, stop 1ms before max_ts so unfetched rows sharing
    # the boundary timestamp are still returned on the next tick.
    target_ts = (max_ts - 1) if truncated else max_ts
    next_cursor = str(target_ts) if target_ts > current_cursor else None
    if not transfers and next_cursor is None:
        return []
    return [
        CryptoPollBatch(
            cursor_key=cursor_key, next_cursor=next_cursor, transfers=transfers
        )
    ]


async def poll_trc20_usdt(
    *, http_client: httpx.AsyncClient | None = None, commit_cursor: bool = True
) -> list[CryptoTransfer]:
    """Poll newly confirmed incoming USDT-TRC20 transfers to the configured Tron address."""
    batches = await fetch_trc20_usdt_batches(http_client=http_client)
    transfers: list[CryptoTransfer] = []
    for batch in batches:
        transfers.extend(batch.transfers)
        if commit_cursor and batch.next_cursor is not None:
            await database.set_payment_cursor(batch.cursor_key, batch.next_cursor)
    return transfers


async def _evm_rpc_call(
    client: httpx.AsyncClient, rpc_url: str, method: str, params: list[Any]
) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        resp = await client.post(rpc_url, json=payload)
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(
            f"EVM RPC {method} HTTP {e.response.status_code} from {_redact_url(rpc_url)}"
        ) from None
    except httpx.RequestError as e:
        raise RuntimeError(
            f"EVM RPC {method} request error ({e.__class__.__name__}) from {_redact_url(rpc_url)}"
        ) from None
    if not isinstance(data, dict) or "error" in data or "result" not in data:
        err_detail = data.get("error") if isinstance(data, dict) else type(data).__name__
        raise RuntimeError(f"EVM RPC {method} error: {err_detail}")
    return data.get("result")


async def fetch_evm_usdc_chain_batches(
    chain: EvmUsdcChain, *, http_client: httpx.AsyncClient | None = None
) -> list[CryptoPollBatch]:
    """Fetch confirmed incoming USDC ERC-20 `Transfer` logs in block chunks.

    Returns one `CryptoPollBatch` per completed chunk without committing cursors
    so callers commit each chunk's cursor only after processing its transfers.
    First run seeds the cursor to `latest_block - (confirmations - 1)`.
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
        if not isinstance(latest_hex, str):
            raise RuntimeError(
                f"EVM RPC eth_blockNumber returned non-hex result on {chain.key}"
            )
        latest_block = int(latest_hex, 16)
        # A tx in block B has `confirmations` confirmations once latest_block >= B + confirmations - 1.
        safe_head = max(0, latest_block - max(0, chain.confirmations - 1))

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
        max_total_blocks = chain.max_block_span * 10
        skipped_range: tuple[int, int] | None = None
        if safe_head - start_block > max_total_blocks:
            new_start = safe_head - max_total_blocks
            skipped_range = (start_block, new_start - 1)
            logger.warning(
                f"payments: {chain.key} lag ({safe_head - start_block} blocks) exceeds catch-up "
                f"cap; skipping blocks {skipped_range[0]}-{skipped_range[1]} "
                "(manual reconciliation required)"
            )
            start_block = new_start

        to_topic = pad_evm_address_topic(receive_addr)
        dust_floor = dust_threshold_decimal()
        batches: list[CryptoPollBatch] = []

        cur = start_block
        while cur <= safe_head:
            end = min(safe_head, cur + chain.max_block_span - 1)
            try:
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
                if not isinstance(logs, list):
                    raise RuntimeError(
                        f"EVM RPC eth_getLogs returned {type(logs).__name__} instead of list"
                    )
                chunk_transfers: list[CryptoTransfer] = []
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
                    amount = units_to_decimal(
                        int(raw_val_hex, 16), decimals=chain.decimals
                    )
                    if amount < dust_floor:
                        continue
                    log_index = int(str(entry.get("logIndex") or "0x0"), 16)
                    block_num = int(str(entry.get("blockNumber") or "0x0"), 16)
                    if block_num > safe_head:
                        continue
                    chunk_transfers.append(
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
            except Exception as e:
                if batches:
                    logger.warning(
                        f"payments: EVM USDC chunk {cur}-{end} failed on {chain.key} "
                        f"after {len(batches)} completed chunk(s): {e.__class__.__name__}: {e}"
                    )
                    break
                raise
            batches.append(
                CryptoPollBatch(
                    cursor_key=cursor_key,
                    next_cursor=str(end),
                    transfers=chunk_transfers,
                    # Report the gap once, with the first chunk that commits past it.
                    skipped_range=skipped_range if not batches else None,
                )
            )
            cur = end + 1

        return batches
    finally:
        if owns_client:
            await client.aclose()


async def poll_evm_usdc_chain(
    chain: EvmUsdcChain,
    *,
    http_client: httpx.AsyncClient | None = None,
    commit_cursor: bool = True,
) -> list[CryptoTransfer]:
    """Poll confirmed incoming USDC ERC-20 `Transfer` logs on one EVM chain."""
    batches = await fetch_evm_usdc_chain_batches(chain, http_client=http_client)
    transfers: list[CryptoTransfer] = []
    for batch in batches:
        transfers.extend(batch.transfers)
        if commit_cursor and batch.next_cursor is not None:
            await database.set_payment_cursor(batch.cursor_key, batch.next_cursor)
    return transfers


async def fetch_all_crypto_batches() -> list[list[CryptoPollBatch]]:
    """Fetch pending transfer batches per chain, isolating per-chain errors.

    Returns a list of per-chain batch lists so each chain's chunks are processed
    and committed strictly in order without advancing cursors on failure.
    """
    if not app_config.payment_crypto_enabled:
        return []
    per_chain: list[list[CryptoPollBatch]] = []
    if app_config.payment_trc20_address.strip():
        try:
            trc_batches = await fetch_trc20_usdt_batches()
            if trc_batches:
                per_chain.append(trc_batches)
        except Exception as e:
            logger.warning(
                f"payments: TRC20 poll failed: {e.__class__.__name__}: {e}"
            )
    for chain in enabled_evm_chains():
        try:
            evm_batches = await fetch_evm_usdc_chain_batches(chain)
            if evm_batches:
                per_chain.append(evm_batches)
        except Exception as e:
            logger.warning(
                f"payments: EVM USDC poll failed on {chain.key}: "
                f"{e.__class__.__name__}: {e}"
            )
    return per_chain


async def poll_all_crypto_transfers() -> list[CryptoTransfer]:
    """Poll TRC20 USDT and all enabled EVM USDC chains, committing cursors immediately."""
    results: list[CryptoTransfer] = []
    for chain_batches in await fetch_all_crypto_batches():
        for batch in chain_batches:
            results.extend(batch.transfers)
            if batch.next_cursor is not None:
                await database.set_payment_cursor(batch.cursor_key, batch.next_cursor)
    return results


__all__ = [
    "TRONGRID_API_BASE",
    "CryptoPollBatch",
    "CryptoTransfer",
    "fetch_all_crypto_batches",
    "fetch_evm_usdc_chain_batches",
    "fetch_trc20_usdt_batches",
    "poll_all_crypto_transfers",
    "poll_evm_usdc_chain",
    "poll_trc20_usdt",
]
