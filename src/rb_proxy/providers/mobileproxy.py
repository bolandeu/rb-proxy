"""MobileProxy.space (`mpsapi.com`) API provider: dedicated mobile proxies with live equipment & IP control."""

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
from .checker import trigger_change_ip_urls
from .proxy_base import ProxyProvider

__all__ = ["MobileProxyProvider"]


class MobileProxyProvider(ProxyProvider):
    """Adapter for MobileProxy.space (`https://mobileproxy.space/api.html?command=...`)."""

    abstract = False
    name: ClassVar[str] = "mobileproxy"
    base_url: str = "https://mobileproxy.space"
    credential_fields: ClassVar[tuple[str, ...]] = ("api_key",)
    legacy_env: ClassVar[dict[str, str]] = {"api_key": "MOBILEPROXY_API_KEY"}
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {
            "balance",
            "list",
            "locations",
            "quote",
            "buy",
            "prolong",
            "rotate_ip",
            "switch_endpoint",
            "update_proxy",
            "rotate_credentials",
            "reboot",
        }
    )

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.require_api_key()}"}

    def _call(self, command: str, params: dict[str, Any] | None = None, *, probe: bool = False) -> Any:
        query = {"command": command, **(params or {})}
        if probe:
            resp = self.probe("/api.html", params=query)
            try:
                data = resp.json()
            except ValueError as exc:
                raise ProviderError(self.name, f"non-JSON response for {command}") from exc
        else:
            data = self.get_json("/api.html", **query)

        if isinstance(data, dict) and str(data.get("status", "")).lower() == "err":
            msg = str(data.get("message") or data.get("error") or "unknown error")
            if "auth" in msg.lower() or "token" in msg.lower() or "key" in msg.lower():
                raise AuthRequired(self.name)
            raise ProviderError(self.name, f"MobileProxy error ({command}): {msg}")
        return data

    def health_check(self) -> Health:
        data = self._call("get_balance", probe=True)
        bal = data.get("balance") if isinstance(data, dict) else None
        return Health(status="ok", message=f"balance={bal}")

    def balance(self) -> BalanceInfo:
        data = self._call("get_balance")
        raw_bal = data.get("balance") if isinstance(data, dict) else None
        amount = float(raw_bal) if raw_bal is not None else None
        currency = str(data.get("currency") or "RUB").upper() if isinstance(data, dict) else "RUB"
        return BalanceInfo(
            provider=self.name,
            amount=amount,
            currency=currency,
            raw=data if isinstance(data, dict) else {},
        )

    def _parse_proxy(self, row: dict[str, Any]) -> ProxyItem:
        ext_id = str(row.get("proxy_id") or row.get("id") or "")
        change_urls: list[str] = []
        raw_change = row.get("proxy_change_ip_url") or row.get("change_ip_url")
        if raw_change:
            change_urls.append(str(raw_change))
        elif row.get("proxy_key"):
            change_urls.append(f"https://changeip.mobileproxy.space/?proxy_key={row['proxy_key']}&format=json")

        port_http = int(row["proxy_http_port"]) if row.get("proxy_http_port") else None
        port_socks5 = int(row["proxy_socks5_port"]) if row.get("proxy_socks5_port") else None
        host = str(row.get("proxy_hostname") or row.get("proxy_host_ip") or row.get("host") or "")
        country = str(row.get("proxy_country") or row.get("country") or "").upper()
        city = str(row.get("proxy_city") or row.get("city") or "")
        operator = str(row.get("proxy_operator") or row.get("operator") or "")
        active = str(row.get("proxy_active", "1")) != "0"

        return ProxyItem(
            id=make_proxy_id(self.name, ext_id),
            provider=self.name,
            external_id=ext_id,
            host=host,
            port_http=port_http,
            port_socks5=port_socks5,
            username=str(row["proxy_login"]) if row.get("proxy_login") else None,
            password=str(row["proxy_pass"]) if row.get("proxy_pass") else None,
            category="mobile",
            exclusivity="dedicated",
            ip_version="ipv4",
            rotation="by_link" if change_urls else "by_api",
            country=country,
            city=city,
            operator=operator,
            raw_type="mobile_dedicated",
            change_ip_urls=change_urls,
            status="active" if active else "expired",
            expires_at=str(row["proxy_exp"]) if row.get("proxy_exp") else None,
            auto_renew=str(row.get("proxy_auto_renewal", "0")) == "1",
            label=str(row.get("proxy_comment") or ""),
            provider_meta={
                "proxy_key": row.get("proxy_key"),
                "geoid": row.get("geoid"),
                "eid": row.get("eid"),
                "id_country": row.get("id_country"),
                "id_city": row.get("id_city"),
                "reboot_time": row.get("proxy_reboot_time"),
                "auto_change_equipment": row.get("proxy_auto_change_equipment"),
            },
        )

    def list_proxies(self) -> list[ProxyItem]:
        data = self._call("get_my_proxy")
        rows = data if isinstance(data, list) else (data.get("list") or data.get("proxies") or [])
        if isinstance(rows, dict):
            rows = list(rows.values())
        return [self._parse_proxy(row) for row in rows if isinstance(row, dict)]

    def list_locations(self, *, country: str | None = None, only_available: bool = True) -> list[LocationInfo]:
        params: dict[str, Any] = {"only_avaliable": 1} if only_available else {}
        data = self._call("get_id_country", params)
        raw = data.get("id_country") if isinstance(data, dict) else data
        items: list[LocationInfo] = []
        if isinstance(raw, dict):
            for cid, info in raw.items():
                name = info.get("name", str(cid)) if isinstance(info, dict) else str(info)
                code = str(info.get("iso", name)).upper() if isinstance(info, dict) else str(name).upper()
                if country and country.upper() not in (code, str(cid)):
                    continue
                items.append(LocationInfo(provider=self.name, country=code, country_id=str(cid), available=True))
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                cid = str(entry.get("id_country") or entry.get("id") or "")
                code = str(entry.get("iso") or entry.get("country") or cid).upper()
                if country and country.upper() not in (code, cid):
                    continue
                items.append(LocationInfo(provider=self.name, country=code, country_id=cid, available=True))
        return items

    def quote(
        self,
        *,
        category: ProxyCategory = "mobile",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "1",
        period_days: int = 30,
        count: int = 1,
    ) -> PriceQuote:
        if category != "mobile":
            raise InvalidArguments(f"MobileProxy.space only sells mobile proxies, not {category!r}.")
        data = self._call(
            "buyproxy",
            {"id_country": country, "period": period_days, "num": count, "amount_only": "true"},
        )
        total = float(data.get("amount") or data.get("price") or 0.0) if isinstance(data, dict) else 0.0
        return PriceQuote(
            provider=self.name,
            category="mobile",
            exclusivity="dedicated",
            ip_version="ipv4",
            country=str(country).upper(),
            period_days=period_days,
            count=count,
            total_price=total,
            currency=str(data.get("currency") or "RUB").upper() if isinstance(data, dict) else "RUB",
            raw=data if isinstance(data, dict) else {},
        )

    def buy(
        self,
        *,
        category: ProxyCategory = "mobile",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "1",
        period_days: int = 30,
        count: int = 1,
        protocol: str = "socks5",
        **kwargs: Any,
    ) -> list[ProxyItem]:
        if category != "mobile":
            raise InvalidArguments(f"MobileProxy.space only sells mobile proxies, not {category!r}.")
        params: dict[str, Any] = {
            "id_country": country,
            "period": period_days,
            "num": count,
            "auto_renewal": 1 if kwargs.get("auto_renew", True) else 0,
        }
        for key in ("operator", "geoid", "id_city", "coupons_code"):
            if kwargs.get(key) is not None:
                params[key] = kwargs[key]
        data = self._call("buyproxy", params)
        proxy_ids = data.get("proxy_id") if isinstance(data, dict) else None
        if proxy_ids:
            ids_str = ",".join(str(x) for x in proxy_ids) if isinstance(proxy_ids, list) else str(proxy_ids)
            fetched = self._call("get_my_proxy", {"proxy_id": ids_str})
            rows = fetched if isinstance(fetched, list) else [fetched]
            return [self._parse_proxy(r) for r in rows if isinstance(r, dict)]
        return []

    def prolong(self, external_ids: list[str], period_days: int) -> dict[str, Any]:
        if not external_ids:
            raise InvalidArguments("At least one proxy external_id is required for prolong.")
        data = self._call("buyproxy", {"proxy_id": ",".join(external_ids), "period": period_days})
        return {
            "ok": True,
            "provider": self.name,
            "ids": external_ids,
            "period_days": period_days,
            "response": data,
        }

    def rotate_ip(self, item: ProxyItem) -> dict[str, Any]:
        urls = list(item.change_ip_urls)
        proxy_key = item.provider_meta.get("proxy_key")
        if not urls and proxy_key:
            urls.append(f"https://changeip.mobileproxy.space/?proxy_key={proxy_key}&format=json")
        if not urls:
            raise InvalidArguments(f"Proxy {item.id} has no change_ip_url or proxy_key.")
        normalized = [u if "format=json" in u else (f"{u}&format=json" if "?" in u else f"{u}?format=json") for u in urls]
        return trigger_change_ip_urls(normalized, transport=self.transport)

    def switch_endpoint(
        self,
        item: ProxyItem,
        *,
        country: str | None = None,
        city: str | None = None,
        operator: str | None = None,
        geo_id: str | None = None,
        equipment_id: str | None = None,
        blacklist_current: bool = False,
        check_after: bool = True,
    ) -> dict[str, Any]:
        """Switch modem/SIM (`change_equipment`) on an active MobileProxy slot."""
        params: dict[str, Any] = {
            "proxy_id": item.external_id,
            "add_to_black_list": 1 if blacklist_current else 0,
            "check_after_change": "true" if check_after else "false",
        }
        if country is not None:
            params["id_country"] = country
        if city is not None:
            params["id_city"] = city
        if operator is not None:
            params["operator"] = operator
        if geo_id is not None:
            params["geoid"] = geo_id
        if equipment_id is not None:
            params["eid"] = equipment_id
        data = self._call("change_equipment", params)
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "response": data}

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
        """Update slot settings via MobileProxy `edit_proxy`."""
        params: dict[str, Any] = {"proxy_id": item.external_id}
        if rotation_minutes is not None:
            params["proxy_reboot_time"] = int(rotation_minutes)
        if auto_renew is not None:
            params["proxy_auto_renewal"] = 1 if auto_renew else 0
        if ip_whitelist is not None:
            params["proxy_ipauth"] = ",".join(ip_whitelist) if ip_whitelist else "-1"
        if comment is not None:
            params["proxy_comment"] = comment[:255]
        if len(params) == 1:
            raise InvalidArguments("MobileProxy update_proxy requires at least one setting to change.")
        data = self._call("edit_proxy", params)
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "response": data}

    def rotate_credentials(
        self,
        item: ProxyItem,
        *,
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"proxy_id": item.external_id}
        if username is not None:
            params["proxy_login"] = username
        if password is not None:
            params["proxy_pass"] = password
        data = self._call("change_proxy_login_password", params)
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "response": data}

    def reboot(self, item: ProxyItem) -> dict[str, Any]:
        data = self._call("reboot_proxy", {"proxy_id": item.external_id})
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "response": data}

    def get_proxy_ip(self, item: ProxyItem, *, check_spam: bool = False) -> dict[str, Any]:
        """Fetch current exit IP (and optional IPGuardian spam status) via `proxy_ip`."""
        params: dict[str, Any] = {"proxy_id": item.external_id}
        if check_spam:
            params["check_spam"] = "1"
        return {"ok": True, "provider": self.name, "external_id": item.external_id, "response": self._call("proxy_ip", params)}

    def get_available_equipment(self, item: ProxyItem) -> dict[str, Any]:
        """List available modems/operators for switching via `get_geo_operator_list`."""
        return {
            "ok": True,
            "provider": self.name,
            "external_id": item.external_id,
            "response": self._call("get_geo_operator_list", {"proxy_id": item.external_id}),
        }
