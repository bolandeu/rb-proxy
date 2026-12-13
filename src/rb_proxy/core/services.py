"""Pure Python service layer for rb-proxy: balances, sync, manual/VPS add, check, pick, rotate, mutate."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from ..providers import PROVIDER_CLASSES, ProxyProvider, get_provider
from ..providers.checker import DEFAULT_CHECK_URL, check_many, trigger_change_ip_urls
from .errors import CliError, InvalidArguments
from .models import (
    BalanceInfo,
    CheckResult,
    IpVersion,
    LocationInfo,
    PriceQuote,
    ProxyCategory,
    ProxyExclusivity,
    ProxyItem,
    RotationMode,
    make_proxy_id,
    parse_proxy_url,
)
from .registry import ProxyRegistry, RotationStrategy

__all__ = [
    "add_manual_proxy",
    "buy_proxies",
    "check_proxies",
    "get_balances",
    "import_manual_proxies",
    "list_locations",
    "pick_proxy",
    "prolong_proxies",
    "quote_price",
    "reboot_proxy",
    "report_failure",
    "rotate_credentials",
    "rotate_ip",
    "switch_endpoint",
    "sync_providers",
    "update_proxy",
]

ProviderFactory = Callable[[str], ProxyProvider]


def _default_factory(name: str) -> ProxyProvider:
    return get_provider(name)


def _resolve_provider_names(providers: list[str] | None) -> list[str]:
    if not providers or "all" in [p.lower() for p in providers]:
        return sorted(PROVIDER_CLASSES)
    names: list[str] = []
    for raw in providers:
        for part in raw.split(","):
            key = part.strip().lower()
            if not key:
                continue
            if key not in PROVIDER_CLASSES:
                known = ", ".join(sorted(PROVIDER_CLASSES))
                raise InvalidArguments(f"Unknown proxy provider {key!r}. Available: {known}.")
            if key not in names:
                names.append(key)
    return names


def get_balances(
    *,
    providers: list[str] | None = None,
    factory: ProviderFactory = _default_factory,
) -> list[BalanceInfo]:
    """Fetch unified balances from one, several, or all registered providers."""
    names = _resolve_provider_names(providers)
    results: list[BalanceInfo] = []
    for name in names:
        try:
            results.append(factory(name).balance())
        except CliError as exc:
            results.append(BalanceInfo(provider=name, ok=False, error=f"{exc.code}: {exc.message}"))
    return results


def sync_providers(
    *,
    providers: list[str] | None = None,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    """Pull active proxies from vendor APIs into the unified registry without touching manual proxies."""
    reg = registry or ProxyRegistry()
    names = _resolve_provider_names(providers)
    summary: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name in names:
        try:
            items = factory(name).list_proxies()
            summary[name] = reg.sync_provider(name, items)
        except CliError as exc:
            errors[name] = f"{exc.code}: {exc.message}"
    return {"ok": len(errors) == 0, "synced": summary, "errors": errors}


def add_manual_proxy(
    raw_url: str,
    *,
    category: ProxyCategory = "datacenter",
    exclusivity: ProxyExclusivity = "dedicated",
    ip_version: IpVersion = "ipv4",
    rotation: RotationMode | None = None,
    country: str = "",
    city: str = "",
    operator: str = "",
    label: str = "",
    tags: list[str] | None = None,
    change_ip_urls: list[str] | None = None,
    registry: ProxyRegistry | None = None,
) -> ProxyItem:
    """Register a self-hosted VPS or manual proxy directly into the registry."""
    reg = registry or ProxyRegistry()
    parsed = parse_proxy_url(raw_url)
    host = str(parsed["host"])
    port = int(parsed["port"])
    protocol = str(parsed["protocol"])
    ext_id = hashlib.sha256(f"{host}:{port}:{parsed['username'] or ''}".encode()).hexdigest()[:12]
    urls = [u.strip() for u in (change_ip_urls or []) if u.strip()]
    eff_rotation: RotationMode = rotation or ("by_link" if urls else "static")
    item = ProxyItem(
        id=make_proxy_id("manual", ext_id),
        provider="manual",
        external_id=ext_id,
        host=host,
        port_http=port if protocol == "http" else None,
        port_socks5=port if protocol == "socks5" else None,
        username=parsed["username"],
        password=parsed["password"],
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        rotation=eff_rotation,
        country=country.upper(),
        city=city,
        operator=operator,
        raw_type="manual",
        change_ip_urls=urls,
        label=label,
        tags=[t.strip() for t in (tags or []) if t.strip()],
    )
    return reg.upsert(item)


def import_manual_proxies(
    lines: list[str],
    *,
    category: ProxyCategory = "datacenter",
    exclusivity: ProxyExclusivity = "dedicated",
    ip_version: IpVersion = "ipv4",
    country: str = "",
    tags: list[str] | None = None,
    registry: ProxyRegistry | None = None,
) -> list[ProxyItem]:
    """Bulk-import manual/VPS proxies (one per line, ignoring empty lines and `#` comments)."""
    reg = registry or ProxyRegistry()
    added: list[ProxyItem] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        added.append(
            add_manual_proxy(
                line,
                category=category,
                exclusivity=exclusivity,
                ip_version=ip_version,
                country=country,
                tags=tags,
                registry=reg,
            )
        )
    return added


def check_proxies(
    *,
    proxy_ids: list[str] | None = None,
    provider: str | None = None,
    category: str | None = None,
    country: str | None = None,
    tag: str | None = None,
    check_url: str = DEFAULT_CHECK_URL,
    timeout: float = 10.0,
    concurrency: int = 16,
    protocol: str | None = None,
    registry: ProxyRegistry | None = None,
    transport: Any = None,
) -> list[CheckResult]:
    """Run live health checks against selected proxies and persist telemetry to the registry."""
    reg = registry or ProxyRegistry()
    if proxy_ids:
        items = [item for pid in proxy_ids if (item := reg.get(pid)) is not None]
    else:
        items = reg.list_proxies(provider=provider, category=category, country=country, tag=tag)
    results = check_many(
        items,
        check_url=check_url,
        timeout=timeout,
        concurrency=concurrency,
        protocol=protocol,
        transport=transport,
    )
    for res in results:
        reg.record_check(res)
    return results


def pick_proxy(
    *,
    provider: str | None = None,
    category: str | None = None,
    exclusivity: str | None = None,
    ip_version: str | None = None,
    rotation: str | None = None,
    country: str | None = None,
    tag: str | None = None,
    protocol: str | None = None,
    strategy: RotationStrategy = "least-used",
    registry: ProxyRegistry | None = None,
) -> ProxyItem:
    """Acquire the next healthy proxy matching filters, raising InvalidArguments if none available."""
    reg = registry or ProxyRegistry()
    chosen = reg.pick(
        provider=provider,
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        rotation=rotation,
        country=country,
        tag=tag,
        protocol=protocol,
        strategy=strategy,
    )
    if chosen is None:
        raise InvalidArguments("No healthy proxy matches the requested filters.")
    return chosen


def report_failure(
    proxy_id: str,
    *,
    cooldown_seconds: float = 300.0,
    reason: str | None = None,
    registry: ProxyRegistry | None = None,
) -> ProxyItem:
    """Place a proxy into temporary quarantine after a 429/ban/timeout."""
    reg = registry or ProxyRegistry()
    item = reg.report_fail(proxy_id, cooldown_seconds=cooldown_seconds, reason=reason)
    if item is None:
        raise InvalidArguments(f"Proxy {proxy_id!r} not found in registry.")
    return item


def _require_item(reg: ProxyRegistry, proxy_id: str) -> ProxyItem:
    item = reg.get(proxy_id)
    if item is None:
        raise InvalidArguments(f"Proxy {proxy_id!r} not found in registry.")
    return item


def rotate_ip(
    proxy_id: str,
    *,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
    transport: Any = None,
) -> dict[str, Any]:
    """Rotate IP on a `by_link` or `by_api` proxy (works for both vendor and manual/VPS proxies)."""
    reg = registry or ProxyRegistry()
    item = _require_item(reg, proxy_id)
    if item.provider == "manual":
        if not item.change_ip_urls:
            raise InvalidArguments(f"Manual proxy {proxy_id!r} has no change_ip_urls configured.")
        result = trigger_change_ip_urls(item.change_ip_urls, transport=transport)
    else:
        result = factory(item.provider).rotate_ip(item)
    if result.get("new_ip"):
        item.exit_ip = str(result["new_ip"])
        reg.upsert(item)
    return {"proxy_id": item.id, "provider": item.provider, **result}


def switch_endpoint(
    proxy_id: str,
    *,
    country: str | None = None,
    city: str | None = None,
    operator: str | None = None,
    geo_id: str | None = None,
    equipment_id: str | None = None,
    blacklist_current: bool = False,
    check_after: bool = True,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    """Switch underlying modem/equipment/GEO/operator on a live provider slot."""
    reg = registry or ProxyRegistry()
    item = _require_item(reg, proxy_id)
    if item.provider == "manual":
        raise InvalidArguments("Manual proxies do not support switch_endpoint.")
    prov = factory(item.provider)
    res = prov.switch_endpoint(
        item,
        country=country,
        city=city,
        operator=operator,
        geo_id=geo_id,
        equipment_id=equipment_id,
        blacklist_current=blacklist_current,
        check_after=check_after,
    )
    if country:
        item.country = country.upper()
    if city:
        item.city = city
    if operator:
        item.operator = operator
    reg.upsert(item)
    return {"proxy_id": item.id, **res}


def update_proxy(
    proxy_id: str,
    *,
    protocol: str | None = None,
    auto_renew: bool | None = None,
    rotation_minutes: int | None = None,
    ip_whitelist: list[str] | None = None,
    comment: str | None = None,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    """Update live proxy settings (protocol, auto-renew, timer, whitelist, comment)."""
    reg = registry or ProxyRegistry()
    item = _require_item(reg, proxy_id)
    if item.provider == "manual":
        if comment is not None:
            item.label = comment
            reg.upsert(item)
            return {"ok": True, "proxy_id": item.id, "provider": "manual", "updated": {"comment": comment}}
        raise InvalidArguments("Manual proxy update only supports 'comment'.")
    res = factory(item.provider).update_proxy(
        item,
        protocol=protocol,
        auto_renew=auto_renew,
        rotation_minutes=rotation_minutes,
        ip_whitelist=ip_whitelist,
        comment=comment,
    )
    if comment is not None:
        item.label = comment
    if auto_renew is not None:
        item.auto_renew = auto_renew
    reg.upsert(item)
    return {"proxy_id": item.id, **res}


def rotate_credentials(
    proxy_id: str,
    *,
    username: str | None = None,
    password: str | None = None,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    """Rotate login/password on a provider proxy slot."""
    reg = registry or ProxyRegistry()
    item = _require_item(reg, proxy_id)
    if item.provider == "manual":
        raise InvalidArguments("Manual proxies do not support rotate_credentials.")
    res = factory(item.provider).rotate_credentials(item, username=username, password=password)
    if username is not None:
        item.username = username
    if password is not None:
        item.password = password
    reg.upsert(item)
    return {"proxy_id": item.id, **res}


def reboot_proxy(
    proxy_id: str,
    *,
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    """Hard-reboot the physical equipment/modem backing a proxy slot."""
    reg = registry or ProxyRegistry()
    item = _require_item(reg, proxy_id)
    if item.provider == "manual":
        raise InvalidArguments("Manual proxies do not support reboot.")
    res = factory(item.provider).reboot(item)
    return {"proxy_id": item.id, **res}


def list_locations(
    provider: str,
    *,
    country: str | None = None,
    only_available: bool = True,
    factory: ProviderFactory = _default_factory,
) -> list[LocationInfo]:
    return factory(provider).list_locations(country=country, only_available=only_available)


def quote_price(
    provider: str,
    *,
    category: ProxyCategory = "datacenter",
    exclusivity: ProxyExclusivity = "dedicated",
    ip_version: IpVersion = "ipv4",
    country: str = "ru",
    period_days: int = 30,
    count: int = 1,
    factory: ProviderFactory = _default_factory,
) -> PriceQuote:
    return factory(provider).quote(
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        country=country,
        period_days=period_days,
        count=count,
    )


def buy_proxies(
    provider: str,
    *,
    category: ProxyCategory = "datacenter",
    exclusivity: ProxyExclusivity = "dedicated",
    ip_version: IpVersion = "ipv4",
    country: str = "ru",
    period_days: int = 30,
    count: int = 1,
    protocol: str = "socks5",
    registry: ProxyRegistry | None = None,
    factory: ProviderFactory = _default_factory,
    **kwargs: Any,
) -> list[ProxyItem]:
    """Purchase proxies from a vendor and immediately persist them into the registry."""
    reg = registry or ProxyRegistry()
    items = factory(provider).buy(
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        country=country,
        period_days=period_days,
        count=count,
        protocol=protocol,
        **kwargs,
    )
    for item in items:
        reg.upsert(item)
    return items


def prolong_proxies(
    provider: str,
    external_ids: list[str],
    period_days: int,
    *,
    factory: ProviderFactory = _default_factory,
) -> dict[str, Any]:
    return factory(provider).prolong(external_ids, period_days)
