"""Proxy6 (`px6.link`) API provider: IPv4 dedicated, IPv4 shared, and IPv6 datacenter proxies."""

from __future__ import annotations

from typing import Any, ClassVar

from ..core.errors import AuthRequired, InvalidArguments, ProviderError
from ..core.models import (
    BalanceInfo,
    IpVersion,
    LocationInfo,
    PriceQuote,
    ProxyCategory,
    ProxyExclusivity,
    ProxyItem,
    make_proxy_id,
)
from .base import Health
from .proxy_base import ProxyProvider

__all__ = ["Proxy6Provider"]

# Proxy6 version codes: 4 = IPv4 dedicated, 3 = IPv4 shared, 6 = IPv6 dedicated
_VERSION_TO_AXES: dict[str, tuple[ProxyCategory, ProxyExclusivity, IpVersion, str]] = {
    "4": ("datacenter", "dedicated", "ipv4", "ipv4"),
    "3": ("datacenter", "shared", "ipv4", "ipv4_shared"),
    "6": ("datacenter", "dedicated", "ipv6", "ipv6"),
}


def _axes_to_version(category: ProxyCategory, exclusivity: ProxyExclusivity, ip_version: IpVersion) -> int:
    if category != "datacenter":
        raise InvalidArguments(f"Proxy6 only sells datacenter proxies, not {category!r}.")
    if ip_version == "ipv6":
        if exclusivity == "shared":
            raise InvalidArguments("Proxy6 does not offer shared IPv6 proxies.")
        return 6
    if exclusivity == "shared":
        return 3
    if exclusivity == "dedicated":
        return 4
    raise InvalidArguments(f"Proxy6 does not support exclusivity={exclusivity!r}.")


class Proxy6Provider(ProxyProvider):
    """Adapter for Proxy6 (`https://px6.link/api/{api_key}/{method}/`)."""

    abstract = False
    name: ClassVar[str] = "proxy6"
    base_url: str = "https://px6.link/api"
    credential_fields: ClassVar[tuple[str, ...]] = ("api_key",)
    legacy_env: ClassVar[dict[str, str]] = {"api_key": "PROXY6_API_KEY"}
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"balance", "list", "locations", "quote", "buy", "prolong", "update_proxy"}
    )

    def _call(self, method: str = "", params: dict[str, Any] | None = None, *, probe: bool = False) -> dict[str, Any]:
        key = self.require_api_key()
        path = f"/{key}/{method}/" if method else f"/{key}/"
        try:
            if probe:
                resp = self.probe(path, params=params or None)
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise ProviderError(self.name, f"non-JSON response for {method or 'balance'}") from exc
            else:
                data = self.get_json(path, **(params or {}))
        except ProviderError as exc:
            # Proxy6 embeds the API key in the URL path — never leak it in error messages.
            sanitized = exc.message.replace(key, "***")
            raise ProviderError(self.name, sanitized, status=exc.status, action=exc.action) from exc
        if not isinstance(data, dict):
            raise ProviderError(self.name, f"unexpected response shape for {method or 'balance'}")
        if data.get("status") != "yes":
            err_id = data.get("error_id")
            err_msg = str(data.get("error") or "unknown error")
            if err_id in (100, 105):
                raise AuthRequired(self.name)
            raise ProviderError(self.name, f"Proxy6 error {err_id}: {err_msg}")
        return data

    def health_check(self) -> Health:
        data = self._call("", probe=True)
        bal = data.get("balance")
        cur = data.get("currency", "")
        return Health(status="ok", message=f"balance={bal} {cur}".strip())

    def balance(self) -> BalanceInfo:
        data = self._call("")
        raw_bal = data.get("balance")
        amount = float(raw_bal) if raw_bal is not None else None
        return BalanceInfo(
            provider=self.name,
            amount=amount,
            currency=str(data.get("currency") or "RUB").upper(),
            raw={"user_id": data.get("user_id")},
        )

    def _parse_proxy(self, raw_id: str, row: dict[str, Any]) -> ProxyItem:
        ver = str(row.get("version") or "4")
        category, exclusivity, ip_version, raw_type = _VERSION_TO_AXES.get(
            ver, ("datacenter", "dedicated", "ipv4", f"v{ver}")
        )
        proto = str(row.get("type") or "http").lower()
        port = int(row["port"]) if row.get("port") else None
        if proto == "auto":
            # Proxy6 "auto" proxies accept both HTTP and SOCKS5 on the same port.
            port_http = port
            port_socks5 = port
        else:
            port_http = port if proto == "http" else None
            port_socks5 = port if proto in ("socks", "socks5") else None
        active = str(row.get("active", "1")) == "1"
        ext_id = str(row.get("id") or raw_id)
        return ProxyItem(
            id=make_proxy_id(self.name, ext_id),
            provider=self.name,
            external_id=ext_id,
            host=str(row.get("host") or row.get("ip") or ""),
            port_http=port_http,
            port_socks5=port_socks5,
            username=str(row["user"]) if row.get("user") else None,
            password=str(row["pass"]) if row.get("pass") else None,
            category=category,
            exclusivity=exclusivity,
            ip_version=ip_version,
            rotation="static",
            country=str(row.get("country") or "").upper(),
            raw_type=raw_type,
            status="active" if active else "expired",
            expires_at=str(row["date_end"]) if row.get("date_end") else None,
            label=str(row.get("descr") or ""),
            provider_meta={"version": ver, "type": proto, "ip": row.get("ip")},
        )

    def list_proxies(self) -> list[ProxyItem]:
        data = self._call("getproxy", {"state": "active"})
        raw_list = data.get("list") or {}
        if isinstance(raw_list, dict):
            return [self._parse_proxy(str(k), v) for k, v in raw_list.items() if isinstance(v, dict)]
        if isinstance(raw_list, list):
            return [self._parse_proxy(str(i), v) for i, v in enumerate(raw_list) if isinstance(v, dict)]
        return []

    def list_locations(self, *, country: str | None = None, only_available: bool = True) -> list[LocationInfo]:
        data = self._call("getcountry", {"version": 4})
        raw = data.get("list") or []
        out: list[LocationInfo] = []
        for code in raw:
            cc = str(code).upper()
            if country and cc != country.upper():
                continue
            out.append(LocationInfo(provider=self.name, country=cc, country_id=cc.lower(), available=True))
        return out

    def quote(
        self,
        *,
        category: ProxyCategory = "datacenter",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "ru",
        period_days: int = 30,
        count: int = 1,
    ) -> PriceQuote:
        version = _axes_to_version(category, exclusivity, ip_version)
        data = self._call("getprice", {"count": count, "period": period_days, "version": version})
        return PriceQuote(
            provider=self.name,
            category=category,
            exclusivity=exclusivity,
            ip_version=ip_version,
            country=country.upper(),
            period_days=period_days,
            count=count,
            total_price=float(data.get("price", 0.0)),
            currency=str(data.get("currency") or "RUB").upper(),
            raw={"price_single": data.get("price_single"), "version": version},
        )

    def buy(
        self,
        *,
        category: ProxyCategory = "datacenter",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "ru",
        period_days: int = 30,
        count: int = 1,
        protocol: str = "socks5",
        **kwargs: Any,
    ) -> list[ProxyItem]:
        version = _axes_to_version(category, exclusivity, ip_version)
        px_type = "socks" if protocol.lower() in ("socks", "socks5") else "http"
        params: dict[str, Any] = {
            "count": count,
            "period": period_days,
            "country": country.lower(),
            "version": version,
            "type": px_type,
        }
        if kwargs.get("comment"):
            params["descr"] = str(kwargs["comment"])
        data = self._call("buy", params)
        raw_list = data.get("list") or {}
        if isinstance(raw_list, dict):
            return [self._parse_proxy(str(k), v) for k, v in raw_list.items() if isinstance(v, dict)]
        return []

    def prolong(self, external_ids: list[str], period_days: int) -> dict[str, Any]:
        if not external_ids:
            raise InvalidArguments("At least one proxy external_id is required for prolong.")
        data = self._call("prolong", {"ids": ",".join(external_ids), "period": period_days})
        return {
            "ok": True,
            "provider": self.name,
            "ids": external_ids,
            "period_days": period_days,
            "price": float(data.get("price", 0.0)),
            "currency": str(data.get("currency") or "RUB").upper(),
        }

    def update_proxy(
        self,
        item: ProxyItem,
        *,
        protocol: str | None = None,
        auto_renew: bool | None = None,
        rotation_minutes: int | None = None,
        ip_whitelist: list[str] | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        updated: dict[str, Any] = {}
        if protocol is not None:
            px_type = "socks" if protocol.lower() in ("socks", "socks5") else "http"
            self._call("settype", {"ids": item.external_id, "type": px_type})
            updated["protocol"] = "socks5" if px_type == "socks" else "http"
        if comment is not None:
            self._call("setdescr", {"ids": item.external_id, "new": comment})
            updated["comment"] = comment
        if not updated:
            raise InvalidArguments("Proxy6 update_proxy supports 'protocol' and/or 'comment'.")
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "updated": updated}
