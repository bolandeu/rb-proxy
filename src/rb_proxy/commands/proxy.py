"""CLI commands for unified proxy registry, vendor APIs, health checks, rotation, and live mutation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import typer
from rich.table import Table

from .. import output
from ..core import services
from ..core.errors import InvalidArguments
from ..core.models import IpVersion, ProxyCategory, ProxyExclusivity, RotationMode
from ..core.registry import ProxyRegistry, RotationStrategy


def _render_balances(data: dict[str, Any]) -> None:
    table = Table(title="Proxy Provider Balances")
    table.add_column("Provider")
    table.add_column("Balance", justify="right")
    table.add_column("Traffic GB", justify="right")
    table.add_column("Status")
    for row in data["balances"]:
        bal = f"{row['amount']} {row['currency']}" if row.get("amount") is not None else "-"
        gb = f"{row['traffic_left_gb']:.2f}" if row.get("traffic_left_gb") is not None else "-"
        status = "ok" if row.get("ok") else str(row.get("error") or "error")
        table.add_row(str(row["provider"]), bal, gb, status)
    output.human.console.print(table)


def _render_proxies(data: dict[str, Any]) -> None:
    table = Table(title=f"Proxies ({data['count']})")
    table.add_column("ID")
    table.add_column("Type")
    table.add_column("Country")
    table.add_column("Rotation")
    table.add_column("Status")
    table.add_column("Latency", justify="right")
    table.add_column("Tags")
    for row in data["proxies"]:
        ptype = f"{row['category']}/{row['exclusivity']}/{row['ip_version']}"
        lat = f"{row['latency_ms']} ms" if row.get("latency_ms") is not None else "-"
        table.add_row(
            str(row["id"]),
            ptype,
            str(row.get("country") or "-"),
            str(row.get("rotation") or "-"),
            str(row.get("status") or "-"),
            lat,
            ",".join(row.get("tags") or []),
        )
    output.human.console.print(table)


@output.guard
def balance(
    ctx: typer.Context,
    provider: list[str] | None = typer.Option(None, "--provider", "-p", help="Provider name(s) or 'all'."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Check unified account balances across configured proxy providers.

    Example: {cli} balance --json
    """
    items = services.get_balances(providers=provider)
    payload = {"balances": [b.to_dict() for b in items], "ok": all(b.ok for b in items)}
    output.emit_success(ctx, payload, render_human=_render_balances)


@output.guard
def sync(
    ctx: typer.Context,
    provider: list[str] | None = typer.Option(None, "--provider", "-p", help="Provider name(s) or 'all'."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Sync active proxies from vendor APIs into the unified registry without touching manual proxies.

    Example: {cli} sync --provider proxy6,mobileproxy --json
    """
    result = services.sync_providers(providers=provider)
    output.emit_success(ctx, result, render_human=lambda d: output.human.key_values("sync", d))


@output.guard
def add(
    ctx: typer.Context,
    url: str = typer.Argument(..., help="Proxy URL (socks5://user:pass@host:port or host:port[:user:pass])."),
    category: str = typer.Option("datacenter", "--category", "-c", help="Network category: datacenter|isp|residential|mobile."),
    exclusivity: str = typer.Option("dedicated", "--exclusivity", "-e", help="Access model: dedicated|shared|pool."),
    ip_version: str = typer.Option("ipv4", "--ip-version", help="IP version: ipv4|ipv6."),
    rotation: str | None = typer.Option(None, "--rotation", help="Rotation mode: static|by_link|by_api|rotating."),
    country: str = typer.Option("", "--country", help="ISO-2 country code (e.g. RU, NL, US)."),
    city: str = typer.Option("", "--city", help="City name."),
    operator: str = typer.Option("", "--operator", help="Mobile carrier / ISP name."),
    label: str = typer.Option("", "--label", help="Human-readable label (e.g. hetzner-nl-1)."),
    tag: list[str] | None = typer.Option(None, "--tag", "-t", help="Repeatable tag (e.g. --tag vps --tag spider)."),
    change_ip_url: list[str] | None = typer.Option(None, "--change-ip-url", help="Repeatable IP rotation URL."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Add a self-hosted VPS or manual proxy directly into the registry.

    Example: {cli} add socks5://user:pass@1.2.3.4:1080 --country NL --tag vps --json
    """
    item = services.add_manual_proxy(
        url,
        category=cast(ProxyCategory, category),
        exclusivity=cast(ProxyExclusivity, exclusivity),
        ip_version=cast(IpVersion, ip_version),
        rotation=cast(RotationMode | None, rotation),
        country=country,
        city=city,
        operator=operator,
        label=label,
        tags=tag,
        change_ip_urls=change_ip_url,
    )
    payload = {"proxy": item.to_dict(include_secrets=False)}
    output.emit_success(ctx, payload, render_human=lambda d: output.human.echo(f"added {d['proxy']['id']}"))


@output.guard
def import_(
    ctx: typer.Context,
    file: Path = typer.Argument(..., help="Text file with one proxy URL per line."),
    category: str = typer.Option("datacenter", "--category", "-c", help="Network category: datacenter|isp|residential|mobile."),
    exclusivity: str = typer.Option("dedicated", "--exclusivity", "-e", help="Access model: dedicated|shared|pool."),
    ip_version: str = typer.Option("ipv4", "--ip-version", help="IP version: ipv4|ipv6."),
    country: str = typer.Option("", "--country", help="ISO-2 country code."),
    tag: list[str] | None = typer.Option(None, "--tag", "-t", help="Repeatable tag."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Bulk-import manual or VPS proxies from a text file.

    Example: {cli} import proxies.txt --tag vps --json
    """
    if not file.is_file():
        raise InvalidArguments(f"Import file does not exist: {file}")
    lines = file.read_text(encoding="utf-8").splitlines()
    items = services.import_manual_proxies(
        lines,
        category=cast(ProxyCategory, category),
        exclusivity=cast(ProxyExclusivity, exclusivity),
        ip_version=cast(IpVersion, ip_version),
        country=country,
        tags=tag,
    )
    payload = {"count": len(items), "ids": [item.id for item in items]}
    output.emit_success(ctx, payload, render_human=lambda d: output.human.echo(f"imported {d['count']} proxies"))


@output.guard
def list_(
    ctx: typer.Context,
    provider: str | None = typer.Option(None, "--provider", "-p", help="Filter by provider (manual, proxy6, mobileproxy)."),
    category: str | None = typer.Option(None, "--category", "-c", help="Filter by category (datacenter|isp|residential|mobile)."),
    exclusivity: str | None = typer.Option(None, "--exclusivity", "-e", help="Filter by exclusivity (dedicated|shared|pool)."),
    ip_version: str | None = typer.Option(None, "--ip-version", help="Filter by IP version (ipv4|ipv6)."),
    rotation: str | None = typer.Option(None, "--rotation", help="Filter by rotation (static|by_link|by_api|rotating)."),
    country: str | None = typer.Option(None, "--country", help="Filter by ISO-2 country code."),
    status: str | None = typer.Option(None, "--status", help="Filter by status (active|expired|dead|quarantined)."),
    tag: str | None = typer.Option(None, "--tag", "-t", help="Filter by tag."),
    show_secrets: bool = typer.Option(False, "--show-secrets", help="Include raw passwords in output."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """List proxies in the registry with canonical type and status filters.

    Example: {cli} list --category mobile --country RU --json
    """
    items = ProxyRegistry().list_proxies(
        provider=provider,
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        rotation=rotation,
        country=country,
        status=status,
        tag=tag,
    )
    payload = {"count": len(items), "proxies": [x.to_dict(include_secrets=show_secrets) for x in items]}
    output.emit_success(ctx, payload, render_human=_render_proxies)


@output.guard
def check(
    ctx: typer.Context,
    proxy_id: list[str] | None = typer.Argument(None, help="Specific proxy ID(s) to check; all matching if omitted."),
    provider: str | None = typer.Option(None, "--provider", "-p", help="Filter by provider."),
    category: str | None = typer.Option(None, "--category", "-c", help="Filter by category."),
    country: str | None = typer.Option(None, "--country", help="Filter by country."),
    tag: str | None = typer.Option(None, "--tag", "-t", help="Filter by tag."),
    timeout: float = typer.Option(10.0, "--timeout", min=1.0, help="Per-proxy timeout in seconds."),
    concurrency: int = typer.Option(16, "--concurrency", min=1, max=64, help="Concurrent health checks."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Run live connectivity and latency checks and persist telemetry to the registry.

    Example: {cli} check --tag vps --json
    """
    results = services.check_proxies(
        proxy_ids=proxy_id,
        provider=provider,
        category=category,
        country=country,
        tag=tag,
        timeout=timeout,
        concurrency=concurrency,
    )
    ok_cnt = sum(1 for r in results if r.ok)
    payload = {"checked": len(results), "ok_count": ok_cnt, "failed_count": len(results) - ok_cnt, "results": [r.to_dict() for r in results]}
    output.emit_success(
        ctx,
        payload,
        render_human=lambda d: output.human.echo(f"checked {d['checked']}: {d['ok_count']} ok, {d['failed_count']} failed"),
    )


@output.guard
def pick(
    ctx: typer.Context,
    provider: str | None = typer.Option(None, "--provider", "-p", help="Filter by provider."),
    category: str | None = typer.Option(None, "--category", "-c", help="Filter by category."),
    exclusivity: str | None = typer.Option(None, "--exclusivity", "-e", help="Filter by exclusivity."),
    ip_version: str | None = typer.Option(None, "--ip-version", help="Filter by IP version."),
    rotation: str | None = typer.Option(None, "--rotation", help="Filter by rotation mode."),
    country: str | None = typer.Option(None, "--country", help="Filter by country."),
    tag: str | None = typer.Option(None, "--tag", "-t", help="Filter by tag."),
    protocol: str | None = typer.Option(None, "--protocol", help="Preferred protocol (socks5 or http)."),
    strategy: str = typer.Option("least-used", "--strategy", help="Selection strategy: least-used|round-robin|random."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Pick the next healthy proxy URL matching filters using rotation strategy.

    Example: {cli} pick --category mobile --country RU --json
    """
    chosen = services.pick_proxy(
        provider=provider,
        category=category,
        exclusivity=exclusivity,
        ip_version=ip_version,
        rotation=rotation,
        country=country,
        tag=tag,
        protocol=protocol,
        strategy=cast(RotationStrategy, strategy),
    )
    url = chosen.url(protocol)
    payload = {"id": chosen.id, "provider": chosen.provider, "url": url, "proxy": chosen.to_dict(include_secrets=True)}
    output.emit_success(ctx, payload, render_human=lambda d: output.human.echo(d["url"]))


@output.guard
def rotate(
    ctx: typer.Context,
    proxy_id: str = typer.Argument(..., help="Proxy ID to rotate IP on."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Trigger IP rotation via `change_ip_urls` or the provider's API.

    Example: {cli} rotate mobileproxy:12345 --json
    """
    result = services.rotate_ip(proxy_id)
    output.emit_success(ctx, result, render_human=lambda d: output.human.key_values("rotate", d))


@output.guard
def switch(
    ctx: typer.Context,
    proxy_id: str = typer.Argument(..., help="Proxy ID whose equipment/GEO/operator should be switched."),
    country: str | None = typer.Option(None, "--country", help="Target country ID or ISO code."),
    city: str | None = typer.Option(None, "--city", help="Target city ID or name."),
    operator: str | None = typer.Option(None, "--operator", help="Target mobile operator."),
    geo_id: str | None = typer.Option(None, "--geo-id", help="Provider GEO ID."),
    equipment_id: str | None = typer.Option(None, "--equipment-id", help="Specific equipment/modem ID."),
    blacklist_current: bool = typer.Option(False, "--blacklist-current", help="Blacklist current modem before switching."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Switch live equipment, modem, GEO, or operator on a provider slot (e.g. MobileProxy change_equipment).

    Example: {cli} switch mobileproxy:12345 --operator Beeline --blacklist-current --json
    """
    result = services.switch_endpoint(
        proxy_id,
        country=country,
        city=city,
        operator=operator,
        geo_id=geo_id,
        equipment_id=equipment_id,
        blacklist_current=blacklist_current,
    )
    output.emit_success(ctx, result, render_human=lambda d: output.human.key_values("switch", d))


@output.guard
def fail(
    ctx: typer.Context,
    proxy_id: str = typer.Argument(..., help="Proxy ID to quarantine."),
    cooldown: float = typer.Option(300.0, "--cooldown", min=0.0, help="Quarantine duration in seconds."),
    reason: str = typer.Option("reported failure", "--reason", help="Failure reason."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Mark a proxy as failed and place it into temporary quarantine.

    Example: {cli} fail proxy6:101 --cooldown 600 --reason "HTTP 429" --json
    """
    item = services.report_failure(proxy_id, cooldown_seconds=cooldown, reason=reason)
    output.emit_success(
        ctx,
        {"id": item.id, "status": item.status, "fail_count": item.fail_count, "cooldown_until": item.cooldown_until},
        render_human=lambda d: output.human.echo(f"quarantined {d['id']} (fails={d['fail_count']})"),
    )


@output.guard
def remove(
    ctx: typer.Context,
    proxy_id: str = typer.Argument(..., help="Proxy ID to remove from the local registry."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Remove a proxy record from the registry.

    Example: {cli} remove manual:abc123 --json
    """
    removed = ProxyRegistry().remove(proxy_id)
    output.emit_success(
        ctx,
        {"id": proxy_id, "removed": removed},
        render_human=lambda d: output.human.echo(f"removed {d['id']}" if d["removed"] else f"not found: {d['id']}"),
    )


@output.guard
def buy(
    ctx: typer.Context,
    provider: str = typer.Option(..., "--provider", "-p", help="Vendor provider (proxy6, mobileproxy)."),
    category: str = typer.Option("datacenter", "--category", "-c", help="Category: datacenter|isp|residential|mobile."),
    exclusivity: str = typer.Option("dedicated", "--exclusivity", "-e", help="Exclusivity: dedicated|shared|pool."),
    ip_version: str = typer.Option("ipv4", "--ip-version", help="IP version: ipv4|ipv6."),
    country: str = typer.Option("ru", "--country", help="Country code or provider country ID."),
    period: int = typer.Option(30, "--period", min=1, help="Rental period in days."),
    count: int = typer.Option(1, "--count", min=1, help="Number of proxies to buy."),
    protocol: str = typer.Option("socks5", "--protocol", help="Protocol: socks5|http."),
    dry_run: bool = output.DryRunOption,
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
) -> None:
    """Purchase proxies from a vendor (use `--dry-run` to fetch a price quote without spending).

    Example: {cli} buy -p proxy6 --country ru --period 30 --count 2 --dry-run --json
    """
    if output.is_dry_run(ctx):
        quote = services.quote_price(
            provider,
            category=cast(ProxyCategory, category),
            exclusivity=cast(ProxyExclusivity, exclusivity),
            ip_version=cast(IpVersion, ip_version),
            country=country,
            period_days=period,
            count=count,
        )
        output.emit_success(
            ctx,
            {"dry_run": True, "quote": quote.to_dict()},
            render_human=lambda d: output.human.echo(
                f"dry-run quote: {d['quote']['total_price']} {d['quote']['currency']} for {d['quote']['count']}x"
            ),
        )
        return

    items = services.buy_proxies(
        provider,
        category=cast(ProxyCategory, category),
        exclusivity=cast(ProxyExclusivity, exclusivity),
        ip_version=cast(IpVersion, ip_version),
        country=country,
        period_days=period,
        count=count,
        protocol=protocol,
    )
    payload = {"count": len(items), "proxies": [x.to_dict(include_secrets=False) for x in items]}
    output.emit_success(ctx, payload, render_human=_render_proxies)


def register(root: typer.Typer) -> None:
    """Register all proxy management commands on the root Typer app."""
    for name, fn in (
        ("balance", balance),
        ("sync", sync),
        ("add", add),
        ("import", import_),
        ("list", list_),
        ("check", check),
        ("pick", pick),
        ("rotate", rotate),
        ("switch", switch),
        ("fail", fail),
        ("remove", remove),
        ("buy", buy),
    ):
        root.command(name)(fn)
