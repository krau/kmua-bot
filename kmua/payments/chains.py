"""Chain metadata and helpers for USDT-TRC20 and USDC-EVM payment tracking."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from kmua.config import app_config

# keccak256("Transfer(address,address,uint256)")
ERC20_TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)


@dataclass(frozen=True)
class EvmUsdcChain:
    key: str
    display_name: str
    usdc_contract: str
    decimals: int
    confirmations: int
    default_rpc_url: str
    explorer_tx_prefix: str
    max_block_span: int = 500


EVM_USDC_CHAINS: dict[str, EvmUsdcChain] = {
    "base": EvmUsdcChain(
        key="base",
        display_name="Base",
        usdc_contract="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        decimals=6,
        confirmations=6,
        default_rpc_url="https://mainnet.base.org",
        explorer_tx_prefix="https://basescan.org/tx/",
    ),
    "arbitrum": EvmUsdcChain(
        key="arbitrum",
        display_name="Arbitrum",
        usdc_contract="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        decimals=6,
        confirmations=12,
        default_rpc_url="https://arb1.arbitrum.io/rpc",
        explorer_tx_prefix="https://arbiscan.io/tx/",
    ),
    "optimism": EvmUsdcChain(
        key="optimism",
        display_name="Optimism",
        usdc_contract="0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
        decimals=6,
        confirmations=6,
        default_rpc_url="https://mainnet.optimism.io",
        explorer_tx_prefix="https://optimistic.etherscan.io/tx/",
    ),
    "polygon": EvmUsdcChain(
        key="polygon",
        display_name="Polygon",
        usdc_contract="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        decimals=6,
        confirmations=16,
        default_rpc_url="https://polygon-rpc.com",
        explorer_tx_prefix="https://polygonscan.com/tx/",
    ),
    "ethereum": EvmUsdcChain(
        key="ethereum",
        display_name="Ethereum",
        usdc_contract="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        decimals=6,
        confirmations=3,
        default_rpc_url="https://ethereum-rpc.publicnode.com",
        explorer_tx_prefix="https://etherscan.io/tx/",
    ),
}

TRON_EXPLORER_TX_PREFIX = "https://tronscan.org/#/transaction/"
TRC20_USDT_DECIMALS = 6


def enabled_evm_chains() -> list[EvmUsdcChain]:
    """Return configured, supported EVM USDC chains in user-configured order."""
    if not app_config.payment_evm_address.strip():
        return []
    result: list[EvmUsdcChain] = []
    seen: set[str] = set()
    for raw in app_config.payment_evm_chains:
        key = raw.strip().lower()
        if key in EVM_USDC_CHAINS and key not in seen:
            seen.add(key)
            result.append(EVM_USDC_CHAINS[key])
    return result


def evm_rpc_url(chain: EvmUsdcChain) -> str:
    override = app_config.payment_evm_rpc_overrides.get(chain.key, "").strip()
    return override or chain.default_rpc_url


def normalize_evm_address(address: str) -> str:
    addr = address.strip().lower()
    if addr.startswith("0x"):
        addr = addr[2:]
    if len(addr) != 40 or any(c not in "0123456789abcdef" for c in addr):
        raise ValueError(f"Invalid EVM address: {address!r}")
    return f"0x{addr}"


def pad_evm_address_topic(address: str) -> str:
    """Encode an EVM address into a 32-byte indexed log topic."""
    norm = normalize_evm_address(address)[2:]
    return "0x" + norm.rjust(64, "0")


def unpad_evm_address_topic(topic: str) -> str:
    raw = topic.strip().lower()
    if raw.startswith("0x"):
        raw = raw[2:]
    return "0x" + raw[-40:]


def units_to_decimal(raw_units: int | str, decimals: int = 6) -> Decimal:
    return Decimal(int(raw_units)) / (Decimal(10) ** decimals)


def format_amount_display(value: str | Decimal) -> str:
    """Render an amount nicely (strip trailing zeros while keeping at least 2 decimals)."""
    try:
        d = Decimal(str(value))
        if not d.is_finite():
            return str(value)
        d = d.normalize()
    except Exception:
        return str(value)
    if d == d.to_integral():
        return f"{d:.2f}"
    text = format(d, "f")
    frac = text.split(".", 1)[1] if "." in text else ""
    if len(frac) < 2:
        return f"{d:.2f}"
    return text


def mask_address(address: str | None) -> str:
    if not address:
        return "匿名地址"
    s = address.strip()
    if len(s) <= 12:
        return s
    return f"{s[:6]}...{s[-4:]}"


def dust_threshold_decimal() -> Decimal:
    try:
        val = Decimal(str(app_config.payment_crypto_dust_threshold_usd))
        return max(Decimal("0"), val)
    except Exception:
        return Decimal("0.01")


__all__ = [
    "ERC20_TRANSFER_TOPIC",
    "EVM_USDC_CHAINS",
    "TRC20_USDT_DECIMALS",
    "TRON_EXPLORER_TX_PREFIX",
    "EvmUsdcChain",
    "dust_threshold_decimal",
    "enabled_evm_chains",
    "evm_rpc_url",
    "format_amount_display",
    "mask_address",
    "normalize_evm_address",
    "pad_evm_address_topic",
    "units_to_decimal",
    "unpad_evm_address_topic",
]
