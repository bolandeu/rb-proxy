"""Live proxy health checker and `change_ip_url` trigger (HTTP + SOCKS5 via httpx)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ..core.errors import ProviderError
from ..core.models import CheckResult, ProxyItem

__all__ = ["DEFAULT_CHECK_URL", "check_many", "check_proxy", "trigger_change_ip_urls"]

DEFAULT_CHECK_URL = "https://api.ipify.org?format=json"
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _extract_ip_and_country(response: httpx.Response) -> tuple[str | None, str | None]:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            ip = payload.get("ip") or payload.get("origin") or payload.get("query")
            country = payload.get("country") or payload.get("countryCode") or payload.get("country_code")
            return (str(ip) if ip else None, str(country).upper() if country else None)
    except ValueError:
        pass
    text = response.text.strip()
    return (text[:64] if text else None, None)


def check_proxy(
    item: ProxyItem,
    *,
    check_url: str = DEFAULT_CHECK_URL,
    timeout: float = 10.0,
    protocol: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> CheckResult:
    """Verify that `item` routes traffic successfully and measure latency + exit IP."""
    started = time.monotonic()
    checked_at = time.time()
    try:
        proxy_url = item.url(protocol)
        kwargs: dict[str, Any] = {"timeout": timeout}
        if transport is not None:
            kwargs["transport"] = transport
        else:
            kwargs["proxy"] = proxy_url
        with httpx.Client(**kwargs) as client:
            resp = client.get(check_url)
        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.is_error:
            return CheckResult(
                proxy_id=item.id,
                ok=False,
                latency_ms=latency_ms,
                error=f"HTTP {resp.status_code}",
                checked_at=checked_at,
            )
        exit_ip, exit_country = _extract_ip_and_country(resp)
        return CheckResult(
            proxy_id=item.id,
            ok=True,
            latency_ms=latency_ms,
            exit_ip=exit_ip,
            exit_country=exit_country,
            checked_at=checked_at,
        )
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return CheckResult(
            proxy_id=item.id,
            ok=False,
            latency_ms=latency_ms,
            error=f"{type(exc).__name__}: {exc}",
            checked_at=checked_at,
        )


async def _check_one_async(
    item: ProxyItem,
    *,
    semaphore: asyncio.Semaphore,
    check_url: str,
    timeout: float,
    protocol: str | None,
    transport: httpx.AsyncBaseTransport | None,
) -> CheckResult:
    async with semaphore:
        started = time.monotonic()
        checked_at = time.time()
        try:
            proxy_url = item.url(protocol)
            kwargs: dict[str, Any] = {"timeout": timeout}
            if transport is not None:
                kwargs["transport"] = transport
            else:
                kwargs["proxy"] = proxy_url
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.get(check_url)
            latency_ms = int((time.monotonic() - started) * 1000)
            if resp.is_error:
                return CheckResult(
                    proxy_id=item.id,
                    ok=False,
                    latency_ms=latency_ms,
                    error=f"HTTP {resp.status_code}",
                    checked_at=checked_at,
                )
            exit_ip, exit_country = _extract_ip_and_country(resp)
            return CheckResult(
                proxy_id=item.id,
                ok=True,
                latency_ms=latency_ms,
                exit_ip=exit_ip,
                exit_country=exit_country,
                checked_at=checked_at,
            )
        except Exception as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return CheckResult(
                proxy_id=item.id,
                ok=False,
                latency_ms=latency_ms,
                error=f"{type(exc).__name__}: {exc}",
                checked_at=checked_at,
            )


def check_many(
    items: list[ProxyItem],
    *,
    check_url: str = DEFAULT_CHECK_URL,
    timeout: float = 10.0,
    concurrency: int = 16,
    protocol: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[CheckResult]:
    """Check a list of proxies concurrently and return results in the same order."""
    if not items:
        return []

    async def _run() -> list[CheckResult]:
        sem = asyncio.Semaphore(max(1, concurrency))
        tasks = [
            _check_one_async(
                item,
                semaphore=sem,
                check_url=check_url,
                timeout=timeout,
                protocol=protocol,
                transport=transport,
            )
            for item in items
        ]
        return list(await asyncio.gather(*tasks))

    return asyncio.run(_run())


def trigger_change_ip_urls(
    urls: list[str],
    *,
    timeout: float = 20.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Call `change_ip_urls` in order until one succeeds; supports JSON or plain-text responses."""
    errors: list[str] = []
    with httpx.Client(timeout=timeout, headers={"User-Agent": _BROWSER_UA}, transport=transport) as client:
        for url in urls:
            try:
                resp = client.get(url)
                if resp.is_error:
                    errors.append(f"{url}: HTTP {resp.status_code}")
                    continue
                try:
                    data: Any = resp.json()
                except ValueError:
                    data = resp.text.strip()
                new_ip = data.get("new_ip") if isinstance(data, dict) else None
                return {"ok": True, "url": url, "new_ip": new_ip, "response": data}
            except httpx.TransportError as exc:
                errors.append(f"{url}: {type(exc).__name__}")
    raise ProviderError("rotate_ip", f"All change_ip_urls failed: {'; '.join(errors)}")
