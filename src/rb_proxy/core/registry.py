"""Unified proxy registry backed by PostgreSQL (`PROXY_DATABASE_URL`) or local SQLite.

Stores provider-synced and manual/VPS proxies in one table, supports filtering by canonical
proxy axes (`category`, `exclusivity`, `ip_version`, `rotation`, `country`, `tag`), health
telemetry, quarantine cooldowns, and rotation strategies (`least-used`, `round-robin`, `random`).
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import random
import sqlite3
import time
from pathlib import Path
from typing import Any, Literal

from platformdirs import user_data_dir

from .models import CheckResult, ProxyItem, ProxyStatus

__all__ = ["ProxyRegistry", "RotationStrategy"]

RotationStrategy = Literal["least-used", "round-robin", "random"]

_TABLE = "proxy_registry"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    category TEXT NOT NULL,
    exclusivity TEXT NOT NULL,
    ip_version TEXT NOT NULL,
    rotation TEXT NOT NULL,
    country TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
)
"""


def _default_sqlite_path() -> Path:
    return Path(user_data_dir("rb-proxy")) / "registry.sqlite"


class ProxyRegistry:
    """Persistent proxy store supporting PostgreSQL (`PROXY_DATABASE_URL`) and local SQLite."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        sqlite_path: Path | None = None,
    ) -> None:
        env_url = os.environ.get("PROXY_DATABASE_URL", "").strip()
        self._pg_url = (database_url if database_url is not None else env_url).strip() or None
        if self._pg_url and not self._pg_url.startswith(("postgres://", "postgresql://")):
            self._pg_url = None
        self._sqlite_path = sqlite_path or _default_sqlite_path()
        self._initialized = False

    @property
    def backend_kind(self) -> str:
        return "postgres" if self._pg_url else "sqlite"

    def _connect_sqlite(self) -> sqlite3.Connection:
        self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._sqlite_path), timeout=10.0)
        if not self._initialized:
            conn.execute(_DDL)
            conn.commit()
            self._initialized = True
        return conn

    def _connect_pg(self) -> Any:
        psycopg = importlib.import_module("psycopg")
        conn = psycopg.connect(self._pg_url or "", autocommit=True)
        if not self._initialized:
            with conn.cursor() as cur:
                cur.execute(_DDL)
            self._initialized = True
        return conn

    def upsert(self, item: ProxyItem) -> ProxyItem:
        """Insert or update a proxy record while preserving local telemetry/tags if already present."""
        now = time.time()
        blob = json.dumps(item.to_dict(include_secrets=True), ensure_ascii=False)
        params = (
            item.id,
            item.provider,
            item.external_id,
            item.category,
            item.exclusivity,
            item.ip_version,
            item.rotation,
            item.country.upper(),
            item.status,
            blob,
            now,
        )
        if self._pg_url:
            with self._connect_pg() as conn, conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {_TABLE}
                        (id, provider, external_id, category, exclusivity, ip_version, rotation, country, status, payload_json, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        category = EXCLUDED.category,
                        exclusivity = EXCLUDED.exclusivity,
                        ip_version = EXCLUDED.ip_version,
                        rotation = EXCLUDED.rotation,
                        country = EXCLUDED.country,
                        status = EXCLUDED.status,
                        payload_json = EXCLUDED.payload_json,
                        updated_at = EXCLUDED.updated_at
                    """,  # noqa: S608
                    params,
                )
            return item

        with contextlib.closing(self._connect_sqlite()) as conn:
            conn.execute(
                f"""
                INSERT INTO {_TABLE}
                    (id, provider, external_id, category, exclusivity, ip_version, rotation, country, status, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    category = excluded.category,
                    exclusivity = excluded.exclusivity,
                    ip_version = excluded.ip_version,
                    rotation = excluded.rotation,
                    country = excluded.country,
                    status = excluded.status,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,  # noqa: S608
                params,
            )
            conn.commit()
        return item

    def get(self, proxy_id: str) -> ProxyItem | None:
        if self._pg_url:
            with self._connect_pg() as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload_json FROM {_TABLE} WHERE id = %s", (proxy_id,))  # noqa: S608
                row = cur.fetchone()
                return ProxyItem.from_dict(json.loads(row[0])) if row else None
        with contextlib.closing(self._connect_sqlite()) as conn:
            row = conn.execute(f"SELECT payload_json FROM {_TABLE} WHERE id = ?", (proxy_id,)).fetchone()  # noqa: S608
            return ProxyItem.from_dict(json.loads(row[0])) if row else None

    def remove(self, proxy_id: str) -> bool:
        if self._pg_url:
            with self._connect_pg() as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {_TABLE} WHERE id = %s", (proxy_id,))  # noqa: S608
                return bool(cur.rowcount)
        with contextlib.closing(self._connect_sqlite()) as conn:
            cur = conn.execute(f"DELETE FROM {_TABLE} WHERE id = ?", (proxy_id,))  # noqa: S608
            conn.commit()
            return bool(cur.rowcount)

    def _load_all(self) -> list[ProxyItem]:
        if self._pg_url:
            with self._connect_pg() as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload_json FROM {_TABLE} ORDER BY id")  # noqa: S608
                rows = cur.fetchall()
        else:
            with contextlib.closing(self._connect_sqlite()) as conn:
                rows = conn.execute(f"SELECT payload_json FROM {_TABLE} ORDER BY id").fetchall()  # noqa: S608
        return [ProxyItem.from_dict(json.loads(row[0])) for row in rows]

    def list_proxies(
        self,
        *,
        provider: str | None = None,
        category: str | None = None,
        exclusivity: str | None = None,
        ip_version: str | None = None,
        rotation: str | None = None,
        country: str | None = None,
        status: str | None = None,
        tag: str | None = None,
    ) -> list[ProxyItem]:
        """Return proxies matching all provided filter criteria."""
        items = self._load_all()
        if provider:
            p = provider.strip().lower()
            items = [x for x in items if x.provider.lower() == p]
        if category:
            c = category.strip().lower()
            items = [x for x in items if x.category.lower() == c]
        if exclusivity:
            e = exclusivity.strip().lower()
            items = [x for x in items if x.exclusivity.lower() == e]
        if ip_version:
            v = ip_version.strip().lower()
            items = [x for x in items if x.ip_version.lower() == v]
        if rotation:
            r = rotation.strip().lower()
            items = [x for x in items if x.rotation.lower() == r]
        if country:
            cc = country.strip().upper()
            items = [x for x in items if x.country.upper() == cc]
        if status:
            s = status.strip().lower()
            items = [x for x in items if x.status.lower() == s]
        if tag:
            t = tag.strip().lower()
            items = [x for x in items if any(existing.lower() == t for existing in x.tags)]
        return items

    def sync_provider(self, provider: str, items: list[ProxyItem]) -> dict[str, int]:
        """Merge freshly fetched proxies for `provider` without touching `manual` or other providers."""
        existing_map = {item.id: item for item in self.list_proxies(provider=provider)}
        seen_ids: set[str] = set()
        added = 0
        updated = 0

        for fresh in items:
            seen_ids.add(fresh.id)
            prev = existing_map.get(fresh.id)
            if prev is not None:
                # Preserve local tags, custom label, usage & health telemetry
                fresh.tags = list(dict.fromkeys([*prev.tags, *fresh.tags]))
                if prev.label and not fresh.label:
                    fresh.label = prev.label
                fresh.last_checked_at = prev.last_checked_at
                fresh.latency_ms = prev.latency_ms
                fresh.exit_ip = prev.exit_ip
                fresh.exit_country = prev.exit_country
                fresh.use_count = prev.use_count
                fresh.last_used_at = prev.last_used_at
                fresh.fail_count = prev.fail_count
                fresh.cooldown_until = prev.cooldown_until
                fresh.last_error = prev.last_error
                updated += 1
            else:
                added += 1
            self.upsert(fresh)

        expired = 0
        if provider != "manual":
            for old_id, old_item in existing_map.items():
                if old_id not in seen_ids and old_item.status != "expired":
                    old_item.status = "expired"
                    self.upsert(old_item)
                    expired += 1

        return {"added": added, "updated": updated, "expired": expired, "total": len(items)}

    def add_tags(self, proxy_id: str, tags: list[str]) -> ProxyItem | None:
        item = self.get(proxy_id)
        if item is None:
            return None
        clean = [t.strip() for t in tags if t.strip()]
        item.tags = list(dict.fromkeys([*item.tags, *clean]))
        return self.upsert(item)

    def record_check(self, result: CheckResult) -> ProxyItem | None:
        item = self.get(result.proxy_id)
        if item is None:
            return None
        item.last_checked_at = result.checked_at or time.time()
        item.latency_ms = result.latency_ms
        if result.ok:
            item.exit_ip = result.exit_ip or item.exit_ip
            item.exit_country = result.exit_country or item.exit_country
            item.last_error = None
            item.fail_count = 0
            item.cooldown_until = None
            if item.status in ("dead", "quarantined"):
                item.status = "active"
        else:
            item.fail_count += 1
            item.last_error = result.error
            item.status = "dead"
        return self.upsert(item)

    def report_fail(
        self,
        proxy_id: str,
        *,
        cooldown_seconds: float = 300.0,
        reason: str | None = None,
    ) -> ProxyItem | None:
        """Put a proxy into temporary quarantine after a 429/ban/connection failure."""
        item = self.get(proxy_id)
        if item is None:
            return None
        item.fail_count += 1
        item.last_error = reason or "reported failure"
        item.cooldown_until = time.time() + max(0.0, cooldown_seconds)
        item.status = "quarantined"
        return self.upsert(item)

    def clear_quarantine(self, proxy_id: str) -> ProxyItem | None:
        item = self.get(proxy_id)
        if item is None:
            return None
        item.cooldown_until = None
        item.fail_count = 0
        item.last_error = None
        if item.status in ("quarantined", "dead"):
            item.status = "active"
        return self.upsert(item)

    def pick(
        self,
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
    ) -> ProxyItem | None:
        """Select a healthy proxy matching filters and record its usage."""
        now = time.time()
        candidates = self.list_proxies(
            provider=provider,
            category=category,
            exclusivity=exclusivity,
            ip_version=ip_version,
            rotation=rotation,
            country=country,
            tag=tag,
        )
        eligible: list[ProxyItem] = []
        for item in candidates:
            if item.status in ("expired", "dead"):
                continue
            if item.cooldown_until is not None and item.cooldown_until > now:
                continue
            if protocol and protocol.lower() not in item.protocols:
                continue
            if not item.protocols:
                continue
            eligible.append(item)

        if not eligible:
            return None

        if strategy == "random":
            chosen = random.choice(eligible)  # noqa: S311
        elif strategy == "round-robin":
            chosen = min(eligible, key=lambda x: (x.last_used_at or 0.0, x.id))
        else:  # least-used
            chosen = min(eligible, key=lambda x: (x.use_count, x.last_used_at or 0.0, x.id))

        chosen.use_count += 1
        chosen.last_used_at = now
        if chosen.status == "quarantined":
            chosen.status = "active"
            chosen.cooldown_until = None
        return self.upsert(chosen)

    def set_status(self, proxy_id: str, status: ProxyStatus) -> ProxyItem | None:
        item = self.get(proxy_id)
        if item is None:
            return None
        item.status = status
        return self.upsert(item)
