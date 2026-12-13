"""Canonical domain models for unified multi-provider proxy management."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import quote, unquote, urlparse

from .errors import InvalidArguments

__all__ = [
    "CATEGORIES",
    "EXCLUSIVITIES",
    "IP_VERSIONS",
    "ROTATION_MODES",
    "STATUSES",
    "BalanceInfo",
    "CheckResult",
    "LocationInfo",
    "PriceQuote",
    "ProxyCategory",
    "ProxyExclusivity",
    "ProxyItem",
    "ProxyStatus",
    "RotationMode",
    "make_proxy_id",
    "parse_proxy_url",
]

ProxyCategory = Literal["datacenter", "isp", "residential", "mobile"]
ProxyExclusivity = Literal["dedicated", "shared", "pool"]
IpVersion = Literal["ipv4", "ipv6"]
RotationMode = Literal["static", "by_link", "by_api", "rotating"]
ProxyStatus = Literal["active", "expired", "dead", "quarantined"]

CATEGORIES: tuple[ProxyCategory, ...] = ("datacenter", "isp", "residential", "mobile")
EXCLUSIVITIES: tuple[ProxyExclusivity, ...] = ("dedicated", "shared", "pool")
IP_VERSIONS: tuple[IpVersion, ...] = ("ipv4", "ipv6")
ROTATION_MODES: tuple[RotationMode, ...] = ("static", "by_link", "by_api", "rotating")
STATUSES: tuple[ProxyStatus, ...] = ("active", "expired", "dead", "quarantined")


def make_proxy_id(provider: str, external_id: str) -> str:
    """Build a deterministic short ID for a proxy record."""
    if external_id:
        return f"{provider}:{external_id}"
    digest = hashlib.sha256(f"{provider}:{external_id}".encode()).hexdigest()[:12]
    return f"{provider}:{digest}"


def parse_proxy_url(raw: str) -> dict[str, Any]:
    """Parse a proxy URL (`socks5://user:pass@host:port`, `http://...`, or `host:port[:user:pass]`)."""
    text = raw.strip()
    if not text:
        raise InvalidArguments("Proxy URL cannot be empty.")

    if "://" in text:
        parsed = urlparse(text)
        scheme = (parsed.scheme or "http").lower()
        if scheme in ("socks5h", "socks4", "socks"):
            scheme = "socks5"
        elif scheme == "https":
            scheme = "http"
        if scheme not in ("http", "socks5"):
            raise InvalidArguments(f"Unsupported proxy protocol {scheme!r}; use http or socks5.")
        if not parsed.hostname or not parsed.port:
            raise InvalidArguments(f"Proxy URL must include host and port: {raw!r}")
        return {
            "protocol": scheme,
            "host": parsed.hostname,
            "port": int(parsed.port),
            "username": unquote(parsed.username) if parsed.username else None,
            "password": unquote(parsed.password) if parsed.password else None,
        }

    parts = text.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return {"protocol": "http", "host": parts[0], "port": int(parts[1]), "username": None, "password": None}
    if len(parts) == 4 and parts[1].isdigit():
        return {"protocol": "http", "host": parts[0], "port": int(parts[1]), "username": parts[2], "password": parts[3]}
    raise InvalidArguments(f"Cannot parse proxy {raw!r}; expected scheme://[user:pass@]host:port or host:port[:user:pass].")


@dataclass
class ProxyItem:
    """Canonical representation of one proxy regardless of vendor or manual origin."""

    id: str
    provider: str
    external_id: str
    host: str
    port_http: int | None = None
    port_socks5: int | None = None
    username: str | None = None
    password: str | None = None
    category: ProxyCategory = "datacenter"
    exclusivity: ProxyExclusivity = "dedicated"
    ip_version: IpVersion = "ipv4"
    rotation: RotationMode = "static"
    country: str = ""
    city: str = ""
    operator: str = ""
    raw_type: str = ""
    change_ip_urls: list[str] = field(default_factory=list)
    status: ProxyStatus = "active"
    expires_at: str | None = None
    auto_renew: bool = False
    label: str = ""
    tags: list[str] = field(default_factory=list)
    provider_meta: dict[str, Any] = field(default_factory=dict)
    # Health & rotation telemetry
    last_checked_at: float | None = None
    latency_ms: int | None = None
    exit_ip: str | None = None
    exit_country: str | None = None
    use_count: int = 0
    last_used_at: float | None = None
    fail_count: int = 0
    cooldown_until: float | None = None
    last_error: str | None = None

    @property
    def protocols(self) -> list[str]:
        out: list[str] = []
        if self.port_http is not None:
            out.append("http")
        if self.port_socks5 is not None:
            out.append("socks5")
        return out

    @property
    def change_ip_url(self) -> str | None:
        return self.change_ip_urls[0] if self.change_ip_urls else None

    def url(self, protocol: str | None = None, *, redact_secret: bool = False) -> str:
        """Return a ready-to-use proxy URL (`socks5://...` or `http://...`)."""
        chosen = (protocol or "").lower()
        if chosen == "socks5" and self.port_socks5 is not None:
            scheme, port = "socks5", self.port_socks5
        elif chosen == "http" and self.port_http is not None:
            scheme, port = "http", self.port_http
        elif not chosen:
            if self.port_socks5 is not None:
                scheme, port = "socks5", self.port_socks5
            elif self.port_http is not None:
                scheme, port = "http", self.port_http
            else:
                raise InvalidArguments(f"Proxy {self.id} has neither HTTP nor SOCKS5 port configured.")
        else:
            raise InvalidArguments(f"Proxy {self.id} does not support protocol {chosen!r}.")

        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        if self.username:
            user = quote(self.username, safe="")
            pwd = "***" if redact_secret else quote(self.password or "", safe="")
            creds = f"{user}:{pwd}@" if (self.password is not None or redact_secret) else f"{user}@"
        else:
            creds = ""
        return f"{scheme}://{creds}{host}:{port}"

    def to_dict(self, *, include_secrets: bool = True) -> dict[str, Any]:
        data = asdict(self)
        data["protocols"] = self.protocols
        data["change_ip_url"] = self.change_ip_url
        try:
            data["url"] = self.url(redact_secret=not include_secrets)
        except InvalidArguments:
            data["url"] = None
        if not include_secrets and data.get("password"):
            data["password"] = "***"  # noqa: S105
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProxyItem:
        allowed = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in allowed}
        return cls(**filtered)


@dataclass(frozen=True)
class BalanceInfo:
    """Unified provider account balance (fiat and/or remaining traffic GB)."""

    provider: str
    amount: float | None = None
    currency: str = ""
    traffic_left_gb: float | None = None
    ok: bool = True
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LocationInfo:
    """Available country/city/operator entry from a provider catalog."""

    provider: str
    country: str
    country_id: str | None = None
    city: str | None = None
    city_id: str | None = None
    geo_id: str | None = None
    operator: str | None = None
    available: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PriceQuote:
    """Unified price estimate for buying/extending proxies."""

    provider: str
    category: ProxyCategory
    exclusivity: ProxyExclusivity
    ip_version: IpVersion
    country: str
    period_days: int
    count: int
    total_price: float
    currency: str
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one live proxy health check."""

    proxy_id: str
    ok: bool
    latency_ms: int | None = None
    exit_ip: str | None = None
    exit_country: str | None = None
    error: str | None = None
    checked_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
