"""Safe outbound HTTP: SSRF guard plus size-limited, redirect-checked fetching.

Every outbound request made on behalf of the agent (web fetching, media
downloads) goes through here. URLs whose host resolves to a non-global IP
(loopback, private, link-local, metadata ranges), localhost or .local names
are rejected, and redirects are re-checked hop by hop.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from kmua.common.http import get_outbound_http_client, resolve_outbound_proxy
from kmua.config import app_config

MAX_REDIRECTS = 5
DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MB


def is_safe_web_url(url: str) -> bool:
    """Return True when the URL's host is a public internet host.

    Rejects: non-http(s) schemes, missing host, localhost, *.local names,
    hosts that fail DNS resolution, and hosts resolving to any non-global IP.
    """
    if not url.startswith(("http://", "https://")):
        return False
    host = urlparse(url).hostname
    if not host:
        return False
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        ip = None
    if ip is not None:
        return ip.is_global
    try:
        infos = socket.getaddrinfo(lowered, None)
    except socket.gaierror:
        return False
    for info in infos:
        addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if not addr.is_global:
            return False
    return True


class UnsafeUrlError(ValueError):
    """Raised when a URL fails the SSRF guard."""


class OutboundProxyRequiredError(UnsafeUrlError):
    """Raised when outbound_proxy_required is enabled without an outbound_proxy."""


@dataclass(frozen=True, slots=True)
class SafeDownloadResult:
    """Bytes fetched after the SSRF and size checks, plus response MIME type."""

    data: bytes
    media_type: str | None = None


async def safe_download(
    url: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = 30.0,
) -> SafeDownloadResult:
    """Download *url* safely and retain the final response MIME type."""
    if getattr(app_config, "outbound_proxy_required", False) and not resolve_outbound_proxy():
        raise OutboundProxyRequiredError(
            "Outbound proxy is required (outbound_proxy_required=true) "
            "but outbound_proxy is not configured."
        )
    current = url
    client = get_outbound_http_client(follow_redirects=False)
    for _ in range(MAX_REDIRECTS + 1):
        if not await asyncio.to_thread(is_safe_web_url, current):
            raise UnsafeUrlError(f"Unsafe URL: {current}")
        async with client.stream("GET", current, timeout=timeout) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise httpx.HTTPError(f"Redirect without Location: {current}")
                current = urljoin(current, location)
                continue
            if resp.status_code != 200:
                raise httpx.HTTPStatusError(
                    f"GET {current} -> {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            # First layer: the declared Content-Length, when present.
            content_length = resp.headers.get("content-length")
            if content_length is not None:
                try:
                    declared = int(content_length)
                except ValueError:
                    declared = None
                if declared is not None and declared > max_bytes:
                    raise httpx.HTTPError(
                        f"Content exceeds {max_bytes} bytes: {current}"
                    )
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise httpx.HTTPError(
                        f"Content exceeds {max_bytes} bytes: {current}"
                    )
                chunks.append(chunk)
            media_type = resp.headers.get("content-type", "")
            media_type = media_type.split(";", 1)[0].strip().lower() or None
            return SafeDownloadResult(b"".join(chunks), media_type)
    raise httpx.HTTPError(f"Too many redirects: {url}")


async def safe_download_bytes(
    url: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = 30.0,
) -> bytes:
    """Download *url* safely, returning only the payload bytes."""
    return (await safe_download(url, max_bytes=max_bytes, timeout=timeout)).data


def _extract_html_text(raw: bytes) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "aside"]):
            tag.decompose()
        return soup.get_text("\n", strip=True)
    except Exception:
        return raw.decode("utf-8", errors="replace")


async def safe_fetch_text(
    url: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = 30.0,
) -> str:
    """Fetch *url* and return its text content (HTML stripped to text)."""
    raw = await safe_download_bytes(url, max_bytes=max_bytes, timeout=timeout)
    return await asyncio.to_thread(_extract_html_text, raw)
