"""Unit tests for rb-proxy: models, registry, rotator, Proxy6, MobileProxy.space, checker, and CLI."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import rb_proxy
from rb_proxy.core import services
from rb_proxy.core.errors import AuthRequired, InvalidArguments, ProviderError
from rb_proxy.core.models import CheckResult, ProxyItem, parse_proxy_url
from rb_proxy.core.registry import ProxyRegistry
from rb_proxy.providers import MobileProxyProvider, Proxy6Provider, ShadowProxyProvider, get_provider
from rb_proxy.providers.checker import check_many, check_proxy, trigger_change_ip_urls

from .test_cli import invoke, invoke_json

# --- models & URL parsing ----------------------------------------------------


def test_parse_proxy_url_formats() -> None:
    p1 = parse_proxy_url("socks5://alice:s%40cret@1.2.3.4:1080")
    assert p1 == {"protocol": "socks5", "host": "1.2.3.4", "port": 1080, "username": "alice", "password": "s@cret"}

    p2 = parse_proxy_url("10.0.0.1:8080:bob:pass123")
    assert p2 == {"protocol": "http", "host": "10.0.0.1", "port": 8080, "username": "bob", "password": "pass123"}

    p3 = parse_proxy_url("10.0.0.2:3128")
    assert p3 == {"protocol": "http", "host": "10.0.0.2", "port": 3128, "username": None, "password": None}

    with pytest.raises(InvalidArguments):
        parse_proxy_url("")
    with pytest.raises(InvalidArguments):
        parse_proxy_url("ftp://1.2.3.4:21")
    with pytest.raises(InvalidArguments):
        parse_proxy_url("not-a-proxy")


def test_proxy_item_url_and_redaction() -> None:
    item = ProxyItem(
        id="manual:1",
        provider="manual",
        external_id="1",
        host="1.2.3.4",
        port_http=8080,
        port_socks5=1080,
        username="u",
        password="secret",
    )
    assert item.protocols == ["http", "socks5"]
    assert item.url() == "socks5://u:secret@1.2.3.4:1080"
    assert item.url("http") == "http://u:secret@1.2.3.4:8080"
    assert item.url("socks5", redact_secret=True) == "socks5://u:***@1.2.3.4:1080"
    redacted = item.to_dict(include_secrets=False)
    assert redacted["password"] == "***"
    assert "***" in redacted["url"]


# --- registry, sync, rotator & postgres mock ---------------------------------


def test_registry_manual_and_sync_preserves_manual(tmp_path: Path) -> None:
    reg = ProxyRegistry(database_url="", sqlite_path=tmp_path / "reg.sqlite")
    assert reg.backend_kind == "sqlite"

    vps = services.add_manual_proxy(
        "socks5://u:p@5.6.7.8:1080",
        category="datacenter",
        exclusivity="dedicated",
        country="nl",
        label="hetzner-nl",
        tags=["vps", "spider"],
        change_ip_urls=["https://vps.example/rotate"],
        registry=reg,
    )
    assert vps.provider == "manual"
    assert vps.rotation == "by_link"
    assert vps.country == "NL"

    p6_item = ProxyItem(
        id="proxy6:100",
        provider="proxy6",
        external_id="100",
        host="9.9.9.9",
        port_socks5=9000,
        category="datacenter",
        exclusivity="shared",
        ip_version="ipv4",
        country="RU",
    )
    stat1 = reg.sync_provider("proxy6", [p6_item])
    assert stat1 == {"added": 1, "updated": 0, "expired": 0, "total": 1}

    reg.add_tags("proxy6:100", ["client:acme"])
    # Second sync drops proxy6:100 -> marked expired, manual untouched
    stat2 = reg.sync_provider("proxy6", [])
    assert stat2["expired"] == 1
    p6_after = reg.get("proxy6:100")
    assert p6_after is not None and p6_after.status == "expired"
    vps_after = reg.get(vps.id)
    assert vps_after is not None and vps_after.status == "active"


def test_registry_pick_strategies_and_quarantine(tmp_path: Path) -> None:
    reg = ProxyRegistry(database_url="", sqlite_path=tmp_path / "pick.sqlite")
    a = services.add_manual_proxy("socks5://1.1.1.1:1080", country="RU", tags=["pool"], registry=reg)
    b = services.add_manual_proxy("socks5://2.2.2.2:1080", country="RU", tags=["pool"], registry=reg)

    first = services.pick_proxy(tag="pool", strategy="least-used", registry=reg)
    second = services.pick_proxy(tag="pool", strategy="least-used", registry=reg)
    assert {first.id, second.id} == {a.id, b.id}

    # Quarantine `a`, so only `b` is picked
    services.report_failure(a.id, cooldown_seconds=600, reason="HTTP 429", registry=reg)
    third = services.pick_proxy(tag="pool", strategy="round-robin", registry=reg)
    assert third.id == b.id

    # Clear quarantine restores `a`
    reg.clear_quarantine(a.id)
    a_after = reg.get(a.id)
    assert a_after is not None and a_after.status == "active"

    # Random strategy works
    rand = services.pick_proxy(tag="pool", strategy="random", registry=reg)
    assert rand.id in {a.id, b.id}


def test_registry_postgres_backend_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, str] = {}

    class _FakeCursor:
        def __init__(self) -> None:
            self.rowcount = 0
            self._rows: list[tuple[Any, ...]] = []

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            if "INSERT INTO" in sql:
                store[params[0]] = params[9]
            elif "SELECT payload_json FROM" in sql and "WHERE id" in sql:
                val = store.get(params[0])
                self._rows = [(val,)] if val else []
            elif "SELECT payload_json FROM" in sql:
                self._rows = [(v,) for _, v in sorted(store.items())]
            elif "DELETE FROM" in sql:
                self.rowcount = 1 if store.pop(params[0], None) is not None else 0

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    class _FakePsycopg:
        @staticmethod
        def connect(_url: str, autocommit: bool = True) -> _FakeConn:
            return _FakeConn()

    real_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: _FakePsycopg() if name == "psycopg" else real_import(name, *a, **kw),
    )

    reg = ProxyRegistry(database_url="postgresql://user:pass@100.66.83.84:5433/tools_cache?sslmode=disable")
    assert reg.backend_kind == "postgres"
    item = services.add_manual_proxy("http://1.2.3.4:8080", country="DE", registry=reg)
    assert reg.get(item.id) is not None
    assert len(reg.list_proxies(country="DE")) == 1
    assert reg.remove(item.id) is True
    assert reg.get(item.id) is None


# --- Proxy6 provider ---------------------------------------------------------


def test_proxy6_provider_full_lifecycle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/badkey/"):
            return httpx.Response(200, json={"status": "no", "error_id": 100, "error": "Error key"})
        if path.endswith("/k1/"):
            return httpx.Response(200, json={"status": "yes", "user_id": "7", "balance": "120.50", "currency": "RUB"})
        if "/getproxy/" in path:
            return httpx.Response(
                200,
                json={
                    "status": "yes",
                    "list": {
                        "11": {
                            "id": "11",
                            "ip": "1.2.3.4",
                            "host": "1.2.3.4",
                            "port": "8000",
                            "user": "u1",
                            "pass": "p1",
                            "type": "socks",
                            "country": "ru",
                            "version": "3",
                            "active": "1",
                            "date_end": "2027-01-01",
                            "descr": "shared-ru",
                        },
                        "12": {
                            "id": "12",
                            "ip": "2a00::1",
                            "host": "2a00::1",
                            "port": "8001",
                            "user": "u2",
                            "pass": "p2",
                            "type": "http",
                            "country": "nl",
                            "version": "6",
                            "active": "1",
                        },
                    },
                },
            )
        if "/getcountry/" in path:
            return httpx.Response(200, json={"status": "yes", "list": ["ru", "nl", "us"]})
        if "/getprice/" in path:
            return httpx.Response(200, json={"status": "yes", "price": 99.0, "price_single": 49.5, "currency": "RUB"})
        if "/buy/" in path:
            return httpx.Response(
                200,
                json={
                    "status": "yes",
                    "list": {"20": {"id": "20", "host": "5.5.5.5", "port": "9000", "type": "socks", "version": "4", "country": "ru"}},
                },
            )
        if "/prolong/" in path:
            return httpx.Response(200, json={"status": "yes", "price": 50.0, "currency": "RUB"})
        if "/settype/" in path or "/setdescr/" in path:
            return httpx.Response(200, json={"status": "yes"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    p6 = Proxy6Provider(api_key="k1", transport=transport)

    assert p6.health_check().status == "ok"
    bal = p6.balance()
    assert bal.amount == 120.50 and bal.currency == "RUB"

    items = p6.list_proxies()
    assert len(items) == 2
    shared = next(i for i in items if i.external_id == "11")
    assert shared.category == "datacenter" and shared.exclusivity == "shared" and shared.ip_version == "ipv4"
    assert shared.port_socks5 == 8000 and shared.country == "RU"
    v6 = next(i for i in items if i.external_id == "12")
    assert v6.ip_version == "ipv6" and v6.exclusivity == "dedicated" and v6.port_http == 8001

    # Proxy6 "auto" type supports both HTTP and SOCKS5 on the same port
    auto_item = p6._parse_proxy("13", {"id": "13", "host": "1.2.3.4", "port": "8000", "type": "auto", "version": "4", "country": "ru", "active": "1"})
    assert auto_item.port_http == 8000 and auto_item.port_socks5 == 8000 and auto_item.protocols == ["http", "socks5"]

    locs = p6.list_locations(country="ru")
    assert len(locs) == 1 and locs[0].country == "RU"

    quote = p6.quote(category="datacenter", exclusivity="shared", ip_version="ipv4", country="ru", period_days=30, count=2)
    assert quote.total_price == 99.0

    bought = p6.buy(country="ru", period_days=30, count=1, protocol="socks5", comment="test")
    assert len(bought) == 1 and bought[0].external_id == "20"

    prolonged = p6.prolong(["20"], 30)
    assert prolonged["ok"] is True

    upd = p6.update_proxy(bought[0], protocol="http", comment="renamed")
    assert upd["updated"] == {"protocol": "http", "comment": "renamed"}

    # Bad key -> AuthRequired
    bad = Proxy6Provider(api_key="badkey", transport=transport)
    with pytest.raises(AuthRequired):
        bad.balance()

    # Transport error must redact api_key from URL path
    def _boom(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    broken = Proxy6Provider(api_key="super_secret_p6_key", transport=httpx.MockTransport(_boom))
    broken.retries = 0
    with pytest.raises(ProviderError) as exc_info:
        broken.balance()
    assert "super_secret_p6_key" not in exc_info.value.message
    assert "***" in exc_info.value.message


# --- MobileProxy.space provider ----------------------------------------------


def test_mobileproxy_provider_full_lifecycle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "changeip.mobileproxy.space" in str(request.url):
            return httpx.Response(200, json={"status": "OK", "new_ip": "185.10.20.30", "proxy_id": 501})
        cmd = request.url.params.get("command")
        if cmd == "get_balance":
            return httpx.Response(200, json={"status": "ok", "balance": "1500.00", "currency": "RUB"})
        if cmd == "get_my_proxy":
            return httpx.Response(
                200,
                json=[
                    {
                        "proxy_id": "501",
                        "proxy_hostname": "m1.mps.ru",
                        "proxy_http_port": "8000",
                        "proxy_socks5_port": "9000",
                        "proxy_login": "mlogin",
                        "proxy_pass": "mpass",
                        "proxy_country": "RU",
                        "proxy_city": "Moscow",
                        "proxy_operator": "Beeline",
                        "proxy_key": "pkey501",
                        "proxy_exp": "2027-02-01",
                        "proxy_auto_renewal": "1",
                    }
                ],
            )
        if cmd == "get_id_country":
            return httpx.Response(200, json={"id_country": {"1": {"name": "Russia", "iso": "RU"}}})
        if cmd == "buyproxy":
            if request.url.params.get("amount_only") == "true":
                return httpx.Response(200, json={"status": "ok", "amount": 2990, "currency": "RUB"})
            return httpx.Response(200, json={"status": "ok", "proxy_id": ["501"]})
        if cmd in ("change_equipment", "edit_proxy", "change_proxy_login_password", "reboot_proxy", "proxy_ip", "get_geo_operator_list"):
            return httpx.Response(200, json={"status": "ok", "command": cmd})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    mp = MobileProxyProvider(api_key="tok", transport=transport)

    assert mp.health_check().status == "ok"
    assert mp.balance().amount == 1500.0

    items = mp.list_proxies()
    assert len(items) == 1
    slot = items[0]
    assert slot.category == "mobile" and slot.exclusivity == "dedicated" and slot.rotation == "by_link"
    assert slot.port_http == 8000 and slot.port_socks5 == 9000 and slot.operator == "Beeline"
    assert slot.change_ip_url is not None and "pkey501" in slot.change_ip_url

    locs = mp.list_locations(country="RU")
    assert len(locs) == 1 and locs[0].country_id == "1"

    quote = mp.quote(category="mobile", country="1", period_days=30, count=1)
    assert quote.total_price == 2990.0

    bought = mp.buy(category="mobile", country="1", period_days=30, count=1)
    assert len(bought) == 1 and bought[0].external_id == "501"

    rot = mp.rotate_ip(slot)
    assert rot["ok"] is True and rot["new_ip"] == "185.10.20.30"

    sw = mp.switch_endpoint(slot, country="1", operator="MTS", blacklist_current=True)
    assert sw["ok"] is True

    ed = mp.update_proxy(slot, rotation_minutes=10, auto_renew=False, ip_whitelist=["1.2.3.4"], comment="main")
    assert ed["ok"] is True

    rc = mp.rotate_credentials(slot, username="u2", password="p2")
    assert rc["ok"] is True

    rb = mp.reboot(slot)
    assert rb["ok"] is True

    assert mp.get_proxy_ip(slot, check_spam=True)["ok"] is True
    assert mp.get_available_equipment(slot)["ok"] is True


# --- checker & change_ip_url -------------------------------------------------


def test_checker_sync_async_and_change_ip() -> None:
    item = ProxyItem(id="manual:chk", provider="manual", external_id="chk", host="1.2.3.4", port_socks5=1080)

    ok_sync = httpx.MockTransport(lambda _r: httpx.Response(200, json={"ip": "8.8.8.8", "country": "us"}))
    res = check_proxy(item, transport=ok_sync)
    assert res.ok is True and res.exit_ip == "8.8.8.8" and res.exit_country == "US"

    fail_sync = httpx.MockTransport(lambda _r: httpx.Response(502))
    res_bad = check_proxy(item, transport=fail_sync)
    assert res_bad.ok is False and res_bad.error == "HTTP 502"

    async def _async_handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ip": "9.9.9.9"})

    results = check_many([item], transport=httpx.MockTransport(_async_handler))
    assert len(results) == 1 and results[0].ok is True and results[0].exit_ip == "9.9.9.9"

    rot = trigger_change_ip_urls(
        ["https://bad.example/rot", "https://good.example/rot"],
        transport=httpx.MockTransport(
            lambda r: httpx.Response(500) if "bad" in str(r.url) else httpx.Response(200, json={"new_ip": "4.4.4.4"})
        ),
    )
    assert rot["ok"] is True and rot["new_ip"] == "4.4.4.4"

    with pytest.raises(ProviderError):
        trigger_change_ip_urls(
            ["https://bad.example/rot"],
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        )


# --- CLI end-to-end ----------------------------------------------------------


def test_cli_add_list_pick_fail_remove_and_import(tmp_path: Path) -> None:
    code, added = invoke_json(
        "add",
        "socks5://u:p@1.2.3.4:1080",
        "--category",
        "datacenter",
        "--exclusivity",
        "dedicated",
        "--country",
        "NL",
        "--tag",
        "vps",
    )
    assert code == 0
    pid = added["proxy"]["id"]

    code, listed = invoke_json("list", "--tag", "vps")
    assert code == 0 and listed["count"] == 1

    code, picked = invoke_json("pick", "--tag", "vps")
    assert code == 0 and picked["url"] == "socks5://u:p@1.2.3.4:1080"

    code, failed = invoke_json("fail", pid, "--cooldown", "600", "--reason", "429")
    assert code == 0 and failed["status"] == "quarantined"

    code, removed = invoke_json("remove", pid)
    assert code == 0 and removed["removed"] is True

    txt = tmp_path / "proxies.txt"
    txt.write_text("# comment\nhttp://10.0.0.1:8080\nsocks5://10.0.0.2:1080\n", encoding="utf-8")
    code, imp = invoke_json("import", str(txt), "--tag", "bulk")
    assert code == 0 and imp["count"] == 2

    # Human table rendering smoke check
    res = invoke("list", "--tag", "bulk")
    assert res.exit_code == 0 and "manual:" in res.stdout

    # Public API & unknown provider check
    assert "ProxyRegistry" in rb_proxy.__all__
    with pytest.raises(InvalidArguments):
        get_provider("unknown_vendor")
    assert json.loads(invoke("balance", "--provider", "proxy6", "--json").stdout)["ok"] is False


def test_services_sync_check_mutate_buy_and_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reg = ProxyRegistry(database_url="", sqlite_path=tmp_path / "svc.sqlite")

    def mp_handler(request: httpx.Request) -> httpx.Response:
        if "changeip.mobileproxy.space" in str(request.url):
            return httpx.Response(200, json={"status": "OK", "new_ip": "185.1.2.3"})
        cmd = request.url.params.get("command")
        if cmd == "get_balance":
            return httpx.Response(200, json={"status": "ok", "balance": "500", "currency": "RUB"})
        if cmd == "get_my_proxy":
            return httpx.Response(
                200,
                json=[
                    {
                        "proxy_id": "77",
                        "proxy_hostname": "m.mps.ru",
                        "proxy_http_port": "8000",
                        "proxy_socks5_port": "9000",
                        "proxy_login": "u",
                        "proxy_pass": "p",
                        "proxy_country": "RU",
                        "proxy_city": "SPB",
                        "proxy_operator": "MTS",
                        "proxy_key": "k77",
                    }
                ],
            )
        if cmd == "get_id_country":
            return httpx.Response(200, json={"id_country": {"1": {"name": "Russia", "iso": "RU"}}})
        if cmd == "buyproxy":
            if request.url.params.get("amount_only") == "true":
                return httpx.Response(200, json={"status": "ok", "amount": 1000, "currency": "RUB"})
            return httpx.Response(200, json={"status": "ok", "proxy_id": ["77"]})
        if cmd in ("change_equipment", "edit_proxy", "change_proxy_login_password", "reboot_proxy"):
            return httpx.Response(200, json={"status": "ok", "cmd": cmd})
        return httpx.Response(404)

    mp = MobileProxyProvider(api_key="tok", transport=httpx.MockTransport(mp_handler))
    factory = lambda _name: mp  # noqa: E731

    # Sync + re-sync (updates existing preserving telemetry)
    s1 = services.sync_providers(providers=["mobileproxy"], registry=reg, factory=factory)
    assert s1["ok"] is True and s1["synced"]["mobileproxy"]["added"] == 1
    s2 = services.sync_providers(providers=["mobileproxy"], registry=reg, factory=factory)
    assert s2["synced"]["mobileproxy"]["updated"] == 1

    # Check proxies & record_check
    async def _chk(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ip": "185.0.0.1", "country": "ru"})

    checked = services.check_proxies(provider="mobileproxy", registry=reg, transport=httpx.MockTransport(_chk))
    assert len(checked) == 1 and checked[0].ok is True
    mp_checked = reg.get("mobileproxy:77")
    assert mp_checked is not None and mp_checked.exit_ip == "185.0.0.1"

    # Record failed check -> status dead
    reg.record_check(CheckResult(proxy_id="mobileproxy:77", ok=False, error="timeout"))
    mp_dead = reg.get("mobileproxy:77")
    assert mp_dead is not None and mp_dead.status == "dead"
    reg.set_status("mobileproxy:77", "active")

    # Rotate IP, switch endpoint, update, rotate_credentials, reboot
    rot = services.rotate_ip("mobileproxy:77", registry=reg, factory=factory)
    assert rot["new_ip"] == "185.1.2.3"
    sw = services.switch_endpoint("mobileproxy:77", country="1", city="Moscow", operator="Beeline", registry=reg, factory=factory)
    assert sw["ok"] is True
    upd = services.update_proxy("mobileproxy:77", auto_renew=False, rotation_minutes=5, comment="prod", registry=reg, factory=factory)
    assert upd["ok"] is True
    rc = services.rotate_credentials("mobileproxy:77", username="u9", password="p9", registry=reg, factory=factory)
    assert rc["ok"] is True
    rb = services.reboot_proxy("mobileproxy:77", registry=reg, factory=factory)
    assert rb["ok"] is True

    # Catalog, quote, buy, prolong
    assert len(services.list_locations("mobileproxy", factory=factory)) == 1
    assert services.quote_price("mobileproxy", category="mobile", country="1", factory=factory).total_price == 1000.0
    bought = services.buy_proxies("mobileproxy", category="mobile", country="1", registry=reg, factory=factory)
    assert len(bought) == 1
    assert services.prolong_proxies("mobileproxy", ["77"], 30, factory=factory)["ok"] is True

    # Manual proxy rotate + update comment + unsupported ops
    man = services.add_manual_proxy(
        "socks5://1.1.1.1:1080",
        change_ip_urls=["https://vps.example/rot"],
        registry=reg,
    )
    mrot = services.rotate_ip(
        man.id,
        registry=reg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"new_ip": "7.7.7.7"})),
    )
    assert mrot["new_ip"] == "7.7.7.7"
    mupd = services.update_proxy(man.id, comment="my-vps", registry=reg)
    assert mupd["ok"] is True
    with pytest.raises(InvalidArguments):
        services.switch_endpoint(man.id, country="RU", registry=reg)
    with pytest.raises(InvalidArguments):
        services.rotate_credentials(man.id, registry=reg)
    with pytest.raises(InvalidArguments):
        services.reboot_proxy(man.id, registry=reg)

    # CLI sync, rotate, switch, buy --dry-run, buy, check
    monkeypatch.setattr(services, "get_provider", factory)
    code, sync_out = invoke_json("sync", "-p", "mobileproxy")
    assert code == 0 and sync_out["ok"] is True
    code, rot_out = invoke_json("rotate", "mobileproxy:77")
    assert code == 0 and rot_out["new_ip"] == "185.1.2.3"
    code, sw_out = invoke_json("switch", "mobileproxy:77", "--operator", "Beeline")
    assert code == 0 and sw_out["ok"] is True
    code, dry_out = invoke_json("buy", "-p", "mobileproxy", "--category", "mobile", "--country", "1", "--dry-run")
    assert code == 0 and dry_out["dry_run"] is True and dry_out["quote"]["total_price"] == 1000.0
    code, buy_out = invoke_json("buy", "-p", "mobileproxy", "--category", "mobile", "--country", "1")
    assert code == 0 and buy_out["count"] == 1
    # Balance human table render
    bal_res = invoke("balance", "-p", "mobileproxy")
    assert bal_res.exit_code == 0 and "mobileproxy" in bal_res.stdout
    # Check CLI with mocked check_many
    monkeypatch.setattr(services, "check_many", lambda items, **_kw: [CheckResult(proxy_id=i.id, ok=True, latency_ms=42) for i in items])
    code, chk_out = invoke_json("check", "mobileproxy:77")
    assert code == 0 and chk_out["ok_count"] == 1


# --- ShadowProxy provider ----------------------------------------------------


def test_shadowproxy_provider_full_lifecycle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("api-key") == "sp_key"
        path = request.url.path
        if path.endswith("/balance"):
            return httpx.Response(
                200,
                json={"status": "ok", "code": "200", "message": {"balance": "100.50", "referralBalance": "25.00"}},
            )
        if path.endswith("/countries"):
            return httpx.Response(
                200,
                json={"status": "ok", "message": [{"code": "US", "operators": ["AT&T"]}, {"code": "DE"}]},
            )
        if path.endswith("/tariffs"):
            return httpx.Response(
                200,
                json={"status": "ok", "message": [{"type": "RESIDENT", "pricePerGb": 3.5}, {"type": "ISP_USA", "price": 5.0}]},
            )
        if path.endswith("/packages") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": [
                        {
                            "id": "pkg-1",
                            "type": "RESIDENT",
                            "proxies": [
                                {
                                    "id": "px-1",
                                    "host": "res.shadowproxy.io",
                                    "httpPort": 8080,
                                    "socksPort": 1080,
                                    "login": "u1",
                                    "password": "p1",
                                    "location": "US",
                                    "rotation": "BY_REQUEST",
                                }
                            ],
                        }
                    ],
                },
            )
        if path.endswith("/packages") and request.method == "POST":
            return httpx.Response(200, json={"status": "ok", "message": {"id": "pkg-new"}})
        if path.endswith("/packages/pkg-new/proxies") and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": [
                        {
                            "id": "px-new",
                            "host": "res.shadowproxy.io",
                            "port": 1080,
                            "protocol": "socks5",
                            "login": "u2",
                            "password": "p2",
                            "location": "US",
                            "rotation": "BY_TIME",
                        }
                    ],
                },
            )
        if path.endswith("/purchase-traffic"):
            return httpx.Response(200, json={"status": "ok", "message": {"purchasedGb": 5}})
        if path.endswith("/traffic"):
            return httpx.Response(200, json={"status": "ok", "message": {"usedGb": 1.2}})
        return httpx.Response(404)

    sp = ShadowProxyProvider(api_key="sp_key", transport=httpx.MockTransport(handler))
    assert sp.health_check().status == "ok"

    bal = sp.balance()
    assert bal.amount == 100.5 and bal.currency == "USD" and bal.raw["referral_balance"] == 25.0

    items = sp.list_proxies()
    assert len(items) == 1
    assert items[0].category == "residential" and items[0].exclusivity == "pool" and items[0].rotation == "rotating"
    assert items[0].port_http == 8080 and items[0].port_socks5 == 1080

    locs = sp.list_locations(country="US")
    assert len(locs) == 1 and locs[0].operator == "AT&T"

    quote = sp.quote(category="residential", country="US", count=2)
    assert quote.total_price == 7.0 and quote.currency == "USD"

    bought = sp.buy(category="residential", country="US", count=1, rotation="BY_TIME", rotation_interval=30)
    assert len(bought) == 1 and bought[0].external_id == "px-new" and bought[0].port_socks5 == 1080

    assert sp.purchase_traffic("IPV6_GB", 5)["purchasedGb"] == 5
    assert sp.get_traffic(package_id="pkg-1", week=1)["usedGb"] == 1.2

    # Error handling
    err_sp = ShadowProxyProvider(
        api_key="sp_key",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"status": "error", "code": "INSUFFICIENT_BALANCE", "message": "low"})
        ),
    )
    with pytest.raises(ProviderError):
        err_sp.balance()
