"""ShadowProxy (`shadowproxy.io/api/user-api`) API provider: residential, ISP, mobile, and IPv6 traffic pools."""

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
    RotationMode,
    make_proxy_id,
)
from .base import Health
from .proxy_base import ProxyProvider

__all__ = ["ShadowProxyProvider"]

_PACKAGE_TYPE_TO_AXES: dict[str, tuple[ProxyCategory, ProxyExclusivity, IpVersion, RotationMode]] = {
    "RESIDENT": ("residential", "pool", "ipv4", "rotating"),
    "PREMIUM_RESIDENT": ("residential", "pool", "ipv4", "rotating"),
    "PREMIUM_RESIDENTIAL": ("residential", "pool", "ipv4", "rotating"),
    "RESIDENTIAL_LITE": ("residential", "pool", "ipv4", "rotating"),
    "MOBILE": ("mobile", "dedicated", "ipv4", "rotating"),
    "MOBILE_GB": ("mobile", "pool", "ipv4", "rotating"),
    "ISP_USA": ("isp", "dedicated", "ipv4", "static"),
    "ISP_EU": ("isp", "dedicated", "ipv4", "static"),
    "IPV6": ("datacenter", "pool", "ipv6", "rotating"),
    "IPV6_GB": ("datacenter", "pool", "ipv6", "rotating"),
}


def _axes_to_package_type(category: ProxyCategory, ip_version: IpVersion, country: str = "") -> str:
    if ip_version == "ipv6":
        return "IPV6_GB"
    if category == "residential":
        return "RESIDENT"
    if category == "mobile":
        return "MOBILE"
    if category == "isp":
        return "ISP_USA" if country.upper() in ("", "US", "USA") else "ISP_EU"
    raise InvalidArguments(f"ShadowProxy does not have a package type for category={category!r}, ip_version={ip_version!r}.")


class ShadowProxyProvider(ProxyProvider):
    """Adapter for ShadowProxy (`https://shadowproxy.io/api/user-api`)."""

    abstract = False
    name: ClassVar[str] = "shadowproxy"
    base_url: str = "https://shadowproxy.io/api/user-api"
    credential_fields: ClassVar[tuple[str, ...]] = ("api_key",)
    legacy_env: ClassVar[dict[str, str]] = {"api_key": "SHADOWPROXY_API_KEY"}
    capabilities: ClassVar[frozenset[str]] = frozenset({"balance", "list", "locations", "quote", "buy"})

    def auth_headers(self) -> dict[str, str]:
        return {"api-key": self.require_api_key(), "Content-Type": "application/json"}

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        probe: bool = False,
    ) -> Any:
        if probe:
            resp = self.probe(path, method=method, params=params or None)
        else:
            resp = self.request(method, path, params=params or None, json=json_body)
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError(self.name, f"non-JSON response for {method} {path}") from exc
        if isinstance(data, dict) and str(data.get("status", "")).lower() == "error":
            code = str(data.get("code") or "ERROR")
            msg = str(data.get("message") or "unknown error")
            if code in ("UNAUTHORIZED", "INVALID_API_KEY", "AUTH_REQUIRED"):
                raise AuthRequired(self.name)
            raise ProviderError(self.name, f"ShadowProxy {code}: {msg}")
        return data.get("message") if isinstance(data, dict) and "message" in data else data

    def health_check(self) -> Health:
        msg = self._call("GET", "/balance", probe=True)
        bal = msg.get("balance") if isinstance(msg, dict) else None
        return Health(status="ok", message=f"balance={bal} USD")

    def balance(self) -> BalanceInfo:
        msg = self._call("GET", "/balance")
        amount = float(msg["balance"]) if isinstance(msg, dict) and msg.get("balance") is not None else None
        ref = float(msg["referralBalance"]) if isinstance(msg, dict) and msg.get("referralBalance") is not None else None
        return BalanceInfo(
            provider=self.name,
            amount=amount,
            currency="USD",
            raw={"referral_balance": ref, **(msg if isinstance(msg, dict) else {})},
        )

    def list_packages(self) -> list[dict[str, Any]]:
        """Return raw active ShadowProxy packages (`GET /packages`)."""
        msg = self._call("GET", "/packages")
        return msg if isinstance(msg, list) else []

    def list_tariffs(self) -> list[dict[str, Any]]:
        """Return ShadowProxy tariffs with prices (`GET /tariffs`)."""
        msg = self._call("GET", "/tariffs")
        return msg if isinstance(msg, list) else (list(msg.values()) if isinstance(msg, dict) else [])

    def get_traffic(self, *, package_id: str | None = None, week: int | None = None) -> Any:
        """Fetch traffic usage history (`GET /traffic`)."""
        params: dict[str, Any] = {}
        if package_id:
            params["packageId"] = package_id
        if week is not None:
            params["week"] = week
        return self._call("GET", "/traffic", params=params)

    def purchase_traffic(self, package_type: str, amount_gb: int, *, balance_source: str = "BALANCE") -> Any:
        """Top up GB traffic on a package type (`POST /purchase-traffic`)."""
        if amount_gb < 1:
            raise InvalidArguments("amount_gb must be an integer >= 1.")
        return self._call(
            "POST",
            "/purchase-traffic",
            json_body={"type": package_type, "amountGb": int(amount_gb), "balanceSource": balance_source},
        )

    def create_package(self, package_type: str) -> dict[str, Any]:
        """Create a new package (`POST /packages`)."""
        res = self._call("POST", "/packages", json_body={"type": package_type})
        return res if isinstance(res, dict) else {"result": res}

    def _parse_proxy(self, row: dict[str, Any], *, pkg_type: str = "RESIDENT", pkg_id: str = "") -> ProxyItem:
        category, exclusivity, ip_version, default_rot = _PACKAGE_TYPE_TO_AXES.get(
            pkg_type.upper(), ("residential", "pool", "ipv4", "rotating")
        )
        ext_id = str(row.get("id") or row.get("proxyId") or f"{pkg_id}:{row.get('host')}:{row.get('port')}")
        host = str(row.get("host") or row.get("ip") or "")
        proto = str(row.get("protocol") or row.get("type") or "http").lower()
        port_http = int(row["httpPort"]) if row.get("httpPort") else None
        port_socks5 = int(row["socksPort"]) if row.get("socksPort") else (
            int(row["socks5Port"]) if row.get("socks5Port") else None
        )
        if port_http is None and port_socks5 is None and row.get("port"):
            p = int(row["port"])
            if "socks" in proto:
                port_socks5 = p
            else:
                port_http = p
        rot_raw = str(row.get("rotation") or "").upper()
        rotation: RotationMode = "rotating" if rot_raw in ("BY_REQUEST", "BY_TIME") else default_rot
        return ProxyItem(
            id=make_proxy_id(self.name, ext_id),
            provider=self.name,
            external_id=ext_id,
            host=host,
            port_http=port_http,
            port_socks5=port_socks5,
            username=str(row["login"] or row.get("username")) if (row.get("login") or row.get("username")) else None,
            password=str(row["password"]) if row.get("password") else None,
            category=category,
            exclusivity=exclusivity,
            ip_version=ip_version,
            rotation=rotation,
            country=str(row.get("location") or row.get("country") or "").upper(),
            operator=str(row.get("operator") or ""),
            raw_type=pkg_type.upper(),
            status="active",
            expires_at=str(row["expiresAt"]) if row.get("expiresAt") else None,
            provider_meta={"package_id": pkg_id, "package_type": pkg_type, "rotation_raw": rot_raw},
        )

    def list_proxies(self) -> list[ProxyItem]:
        packages = self.list_packages()
        items: list[ProxyItem] = []
        for pkg in packages:
            if not isinstance(pkg, dict):
                continue
            pkg_id = str(pkg.get("id") or pkg.get("packageId") or "")
            pkg_type = str(pkg.get("type") or "RESIDENT")
            proxies = pkg.get("proxies") or []
            if isinstance(proxies, list):
                for row in proxies:
                    if isinstance(row, dict):
                        items.append(self._parse_proxy(row, pkg_type=pkg_type, pkg_id=pkg_id))
        return items

    def list_locations(
        self,
        *,
        country: str | None = None,
        only_available: bool = True,
        package_type: str = "RESIDENT",
    ) -> list[LocationInfo]:
        msg = self._call("GET", "/countries", params={"packageType": package_type})
        rows = msg if isinstance(msg, list) else (list(msg.values()) if isinstance(msg, dict) else [])
        out: list[LocationInfo] = []
        for entry in rows:
            if isinstance(entry, str):
                cc = entry.upper()
                if country and cc != country.upper():
                    continue
                out.append(LocationInfo(provider=self.name, country=cc, available=True))
            elif isinstance(entry, dict):
                cc = str(entry.get("code") or entry.get("country") or entry.get("iso") or "").upper()
                if country and cc != country.upper():
                    continue
                operators = entry.get("operators")
                if isinstance(operators, list) and operators:
                    for op in operators:
                        out.append(LocationInfo(provider=self.name, country=cc, operator=str(op), available=True))
                else:
                    out.append(LocationInfo(provider=self.name, country=cc, available=True))
        return out

    def quote(
        self,
        *,
        category: ProxyCategory = "residential",
        exclusivity: ProxyExclusivity = "pool",
        ip_version: IpVersion = "ipv4",
        country: str = "US",
        period_days: int = 30,
        count: int = 1,
    ) -> PriceQuote:
        pkg_type = _axes_to_package_type(category, ip_version, country)
        tariffs = self.list_tariffs()
        unit_price = 0.0
        matched: dict[str, Any] = {}
        for t in tariffs:
            if isinstance(t, dict) and str(t.get("type", "")).upper() == pkg_type:
                matched = t
                unit_price = float(t.get("price") or t.get("pricePerGb") or 0.0)
                break
        return PriceQuote(
            provider=self.name,
            category=category,
            exclusivity=exclusivity,
            ip_version=ip_version,
            country=country.upper(),
            period_days=period_days,
            count=count,
            total_price=round(unit_price * count, 4),
            currency="USD",
            raw={"package_type": pkg_type, "tariff": matched},
        )

    def buy(
        self,
        *,
        category: ProxyCategory = "residential",
        exclusivity: ProxyExclusivity = "pool",
        ip_version: IpVersion = "ipv4",
        country: str = "US",
        period_days: int = 30,
        count: int = 1,
        protocol: str = "socks5",
        **kwargs: Any,
    ) -> list[ProxyItem]:
        """Create a proxy on an existing or newly created ShadowProxy package (`POST /packages/{id}/proxies`)."""
        pkg_type = str(kwargs.get("package_type") or _axes_to_package_type(category, ip_version, country))
        pkg_id = str(kwargs.get("package_id") or "")
        if not pkg_id:
            created = self.create_package(pkg_type)
            pkg_id = str(created.get("id") or created.get("packageId") or "")
            if not pkg_id:
                raise ProviderError(self.name, "Failed to obtain packageId from create_package.")

        payload: dict[str, Any] = {
            "location": country.upper(),
            "quantity": count,
            "rotation": str(kwargs.get("rotation") or "BY_REQUEST").upper(),
        }
        if kwargs.get("rotation_interval") is not None:
            payload["rotationInterval"] = int(kwargs["rotation_interval"])

        msg = self._call("POST", f"/packages/{pkg_id}/proxies", json_body=payload)
        rows = msg if isinstance(msg, list) else (msg.get("proxies", [msg]) if isinstance(msg, dict) else [])
        return [self._parse_proxy(r, pkg_type=pkg_type, pkg_id=pkg_id) for r in rows if isinstance(r, dict)]
