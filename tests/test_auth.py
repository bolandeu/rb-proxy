"""Tests of `auth status` and the credential store with test providers; the report shape is the contract with other
tools.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import ClassVar

import pytest

from rb_proxy import providers
from rb_proxy.core.errors import AuthRequired, ProviderError
from rb_proxy.credentials import health
from rb_proxy.credentials import manager as credentials
from rb_proxy.providers import Health, Provider, Quota

from .test_cli import invoke, invoke_json, plain

NS = "proxy"  # keychain service and env prefix use the command name, not the package
PREFIX = re.sub(r"[^A-Z0-9]", "_", NS.upper())
GOOD, BAD = "good-secret-123", "bad-secret-456"  # gitleaks:allow (fake keys)


@pytest.fixture
def fake_keyring(monkeypatch: pytest.MonkeyPatch):
    """In-memory stand-in for the OS keychain so auth tests don't touch it."""
    store: dict[tuple[str, str], str] = {}

    def fake_set_password(service: str, username: str, password: str) -> None:
        store[(service, username)] = password

    def fake_get_password(service: str, username: str) -> str | None:
        return store.get((service, username))

    def fake_delete_password(service: str, username: str) -> None:
        store.pop((service, username), None)

    monkeypatch.setattr(credentials.keyring, "set_password", fake_set_password)
    monkeypatch.setattr(credentials.keyring, "get_password", fake_get_password)
    monkeypatch.setattr(credentials.keyring, "delete_password", fake_delete_password)
    return store


# --- test providers: a required API key one, an optional two-field one ----------


class Demo(Provider):
    """A provider with no transport at all: health_check() decides from the credential."""

    name = "demo"
    path = "/me"  # "/down" simulates the service being unreachable
    expires_at: datetime | None = None

    def health_check(self) -> Health:
        credential = self.credential()
        if self.path == "/down":
            raise ProviderError(self.name, "ConnectError while calling GET /me")
        if (credential or {}).get("api_key") != GOOD:
            raise AuthRequired(self.name)
        return Health(expires_at=self.expires_at, quota=Quota(remaining=42))


class Extra(Demo):
    name = "extra"
    required = False
    credential_fields = ("user", "api_key")


@pytest.fixture
def demo_providers(monkeypatch: pytest.MonkeyPatch, fake_keyring):
    monkeypatch.setattr(providers, "all_providers", lambda: [Demo, Extra])
    monkeypatch.setattr(Demo, "path", "/me")
    monkeypatch.setattr(Demo, "expires_at", None)
    return fake_keyring


def env(demo: str | None = None, extra: str | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    if demo is not None:
        values[f"{PREFIX}_DEMO_API_KEY"] = demo
    if extra is not None:
        values |= {f"{PREFIX}_EXTRA_USER": "me", f"{PREFIX}_EXTRA_API_KEY": extra}
    return values


def status(*args: str, **values: str | None) -> tuple[int, dict, str]:
    result = invoke("auth", "status", *args, "--json", env=env(**values))
    assert GOOD not in result.output and BAD not in result.output, "a credential value leaked into the output"
    return result.exit_code, json.loads(result.stdout), result.output


def by_provider(payload: dict) -> dict[str, dict]:
    return {entry["provider"]: entry for entry in payload["credentials"]}


# --- the auth status shape: changing any of this is a breaking change ---------------------

TOP_KEYS = ["ok", "tool", "version", "checked_at", "credentials"]
ENTRY_KEYS = ["provider", "required", "fields", "source", "source_ref", "status", "expires_at", "quota", "message"]
SOURCES = {"env", "keychain", "file", "missing"}
STATUSES = {"ok", "missing", "invalid", "expired", "quota_exhausted", "unreachable", "unchecked"}


@pytest.mark.parametrize("args", [(), ("--check",)])
def test_report_shape_is_the_cross_tool_contract(demo_providers, args: tuple[str, ...]) -> None:
    _, payload, _ = status(*args, demo=GOOD)
    assert [k for k in payload if k != "error"] == TOP_KEYS
    assert payload["tool"] == "proxy"
    assert isinstance(payload["version"], str)
    assert datetime.fromisoformat(payload["checked_at"].replace("Z", "+00:00")).tzinfo is not None
    assert payload["checked_at"].endswith("Z")
    for entry in payload["credentials"]:
        assert list(entry) == ENTRY_KEYS
        assert isinstance(entry["required"], bool)
        assert all(isinstance(field, str) for field in entry["fields"])
        assert entry["source"] in SOURCES
        assert entry["status"] in STATUSES
        assert entry["quota"] is None or set(entry["quota"]) == {"remaining", "limit", "unit"}


def test_presence_only_without_check(demo_providers) -> None:
    code, payload, _ = status(demo=GOOD)
    demo = by_provider(payload)["demo"]
    assert (code, payload["ok"], demo["status"], demo["source"]) == (0, True, "unchecked", "env")
    assert demo["source_ref"] == f"{PREFIX}_DEMO_API_KEY"
    assert by_provider(payload)["extra"]["status"] == "missing"  # optional: reported, not a problem


def test_missing_required_is_exit_3(demo_providers) -> None:
    code, payload, _ = status()
    demo = by_provider(payload)["demo"]
    assert (code, demo["status"], demo["source"]) == (3, "missing", "missing")
    assert f"{PREFIX}_DEMO_API_KEY" in demo["source_ref"] and "keychain" in demo["source_ref"]
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CREDENTIALS_UNHEALTHY"
    assert list(by_provider(payload)) == ["demo", "extra"]


def test_check_ok(demo_providers) -> None:
    code, payload, _ = status("--check", demo=GOOD)
    demo = by_provider(payload)["demo"]
    assert (code, demo["status"], demo["message"]) == (0, "ok", None)
    assert demo["quota"] == {"remaining": 42, "limit": None, "unit": "requests"}


def test_check_invalid_is_exit_3(demo_providers) -> None:
    code, payload, _ = status("--check", demo=BAD)
    assert (code, by_provider(payload)["demo"]["status"]) == (3, "invalid")


def test_invalid_optional_is_still_a_problem(demo_providers) -> None:
    code, payload, _ = status("--check", demo=GOOD, extra=BAD)
    assert (code, by_provider(payload)["extra"]["status"]) == (3, "invalid")
    code, payload, _ = status("--check", demo=GOOD, extra=GOOD)
    assert (code, by_provider(payload)["extra"]["status"]) == (0, "ok")


def test_unreachable_counts_only_for_required(demo_providers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Demo, "path", "/down")  # Extra inherits it
    code, payload, _ = status("--check", demo=GOOD, extra=GOOD)
    assert code == 3
    assert {e["status"] for e in payload["credentials"]} == {"unreachable"}
    monkeypatch.setattr(providers, "all_providers", lambda: [Extra])
    code, _, _ = status("--check", extra=GOOD)
    assert code == 0


def test_check_timeout_is_unreachable(demo_providers, monkeypatch: pytest.MonkeyPatch) -> None:
    # The 10 s limit is the provider's client timeout (HttpProvider.probe);
    # hitting it surfaces as ProviderError, which auth status reports as unreachable.
    def timed_out(self) -> Health:
        raise ProviderError(self.name, f"ReadTimeout after {health.CHECK_TIMEOUT:g} s while calling GET /me")

    monkeypatch.setattr(Demo, "health_check", timed_out)
    code, payload, _ = status("--check", demo=GOOD)
    demo = by_provider(payload)["demo"]
    assert (code, demo["status"]) == (3, "unreachable")
    assert "ReadTimeout" in demo["message"]


def test_past_expiry_is_expired(demo_providers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Demo, "expires_at", datetime.now(UTC) - timedelta(minutes=1))
    code, payload, _ = status("--check", demo=GOOD)
    demo = by_provider(payload)["demo"]
    assert (code, demo["status"]) == (3, "expired")
    assert demo["expires_at"].endswith("Z")


def test_error_messages_are_scrubbed(demo_providers, monkeypatch: pytest.MonkeyPatch) -> None:
    def leaky(self) -> Health:
        raise RuntimeError(f"boom with {credentials.get_secret('demo')}")

    monkeypatch.setattr(Demo, "health_check", leaky)
    _, payload, _ = status("--check", demo=BAD)  # status() itself asserts no leak
    assert "***" in by_provider(payload)["demo"]["message"]


def test_keychain_and_mixed_sources(demo_providers) -> None:
    credentials.store_credential("demo", {"api_key": GOOD})
    credentials.store_credential("extra", {"user": "me", "api_key": GOOD})
    _, payload, _ = status("--check", extra=None)
    entries = by_provider(payload)
    assert (entries["demo"]["source"], entries["demo"]["status"]) == ("keychain", "ok")
    assert entries["demo"]["source_ref"] == f"keychain service {NS}:demo"

    result = invoke("auth", "status", "--json", env={f"{PREFIX}_EXTRA_API_KEY": GOOD})
    extra = by_provider(json.loads(result.stdout))["extra"]
    assert extra["source"] == "env"
    assert extra["source_ref"] == f"{PREFIX}_EXTRA_API_KEY; rest from keychain service {NS}:extra"


def test_provider_filter_and_unknown_provider(demo_providers) -> None:
    code, payload, _ = status("--provider", "extra")
    assert (code, list(by_provider(payload))) == (0, ["extra"])
    code, payload, _ = status("--provider", "nope")
    assert code == 2
    assert payload["error"]["code"] == "INVALID_ARGUMENTS"


def test_human_output(demo_providers) -> None:
    result = invoke("auth", "status", env=env(demo=BAD))
    assert result.exit_code == 0
    assert "demo: unchecked (env:" in plain(result.stdout)
    assert "extra (optional): missing" in plain(result.stdout)
    assert BAD not in result.output


def test_no_providers_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "all_providers", lambda: [])
    code, payload = invoke_json("auth", "status")
    assert (code, payload["credentials"]) == (0, [])


# --- legacy env names -------------------------------------------------------------


class Legacy(Demo):
    name = "legacy"
    legacy_env: ClassVar[dict[str, str]] = {"api_key": "OLD_LEGACY_TOKEN"}


def test_legacy_env_name_is_a_source(monkeypatch: pytest.MonkeyPatch, fake_keyring) -> None:
    monkeypatch.setattr(providers, "all_providers", lambda: [Legacy])
    result = invoke("auth", "status", "--check", "--json", env={"OLD_LEGACY_TOKEN": GOOD})
    entry = by_provider(json.loads(result.stdout))["legacy"]
    assert (result.exit_code, entry["source"], entry["status"]) == (0, "env", "ok")
    assert entry["source_ref"] == "OLD_LEGACY_TOKEN"

    # the standard name wins over the legacy one
    both = {"OLD_LEGACY_TOKEN": BAD, f"{PREFIX}_LEGACY_API_KEY": GOOD}
    entry = by_provider(json.loads(invoke("auth", "status", "--check", "--json", env=both).stdout))["legacy"]
    assert (entry["source_ref"], entry["status"]) == (f"{PREFIX}_LEGACY_API_KEY", "ok")

    missing = by_provider(json.loads(invoke("auth", "status", "--json").stdout))["legacy"]
    assert "OLD_LEGACY_TOKEN" in missing["source_ref"]


def test_keychain_beats_legacy_env_unless_legacy_first(monkeypatch: pytest.MonkeyPatch, fake_keyring) -> None:
    monkeypatch.setattr(providers, "all_providers", lambda: [Legacy])
    credentials.store_credential("legacy", {"api_key": GOOD})
    env = {"OLD_LEGACY_TOKEN": BAD}
    entry = by_provider(json.loads(invoke("auth", "status", "--check", "--json", env=env).stdout))["legacy"]
    assert (entry["source"], entry["status"]) == ("keychain", "ok")  # default: legacy env is the last resort

    monkeypatch.setattr(Legacy, "legacy_env_first", True)
    entry = by_provider(json.loads(invoke("auth", "status", "--check", "--json", env=env).stdout))["legacy"]
    assert (entry["source"], entry["source_ref"], entry["status"]) == ("env", "OLD_LEGACY_TOKEN", "invalid")


class Borrowed(Demo):
    name = "xmlriver"
    shared_namespaces = ("serp",)


def test_shared_namespace_is_read(monkeypatch: pytest.MonkeyPatch, fake_keyring) -> None:
    """A provider can read the credential another CLI stored (e.g. wordstat reading serp's key)."""
    monkeypatch.setattr(providers, "all_providers", lambda: [Borrowed])
    fake_keyring[("serp:xmlriver", "xmlriver")] = json.dumps({"api_key": GOOD})
    entry = by_provider(json.loads(invoke("auth", "status", "--check", "--json").stdout))["xmlriver"]
    assert (entry["source"], entry["status"]) == ("keychain", "ok")
    assert entry["source_ref"] == "keychain service serp:xmlriver"
    assert Borrowed().credential() == {"api_key": GOOD}

    env = {"SERP_XMLRIVER_API_KEY": GOOD}
    entry = by_provider(json.loads(invoke("auth", "status", "--json", env=env).stdout))["xmlriver"]
    assert (entry["source"], entry["source_ref"]) == ("env", "SERP_XMLRIVER_API_KEY")

    credentials.store_credential("xmlriver", {"api_key": BAD})  # our own namespace comes first
    entry = by_provider(json.loads(invoke("auth", "status", "--check", "--json").stdout))["xmlriver"]
    assert (entry["source_ref"], entry["status"]) == (f"keychain service {NS}:xmlriver", "invalid")


# --- per-target providers: one entry per stored target --------------------------


class Deploy(Demo):
    name = "deploy"
    per_target = True


@pytest.fixture
def deploy_provider(monkeypatch: pytest.MonkeyPatch, fake_keyring):
    monkeypatch.setattr(providers, "all_providers", lambda: [Deploy])
    monkeypatch.setattr(Demo, "path", "/me")
    monkeypatch.setattr(Demo, "expires_at", None)
    return fake_keyring


def test_per_target_reports_each_stored_target(deploy_provider) -> None:
    credentials.store_credential("deploy:a.example.com", {"api_key": GOOD})
    credentials.store_credential("deploy:b.example.com", {"api_key": BAD})
    code, payload, _ = status("--check")
    entries = by_provider(payload)
    assert list(entries) == ["deploy:a.example.com", "deploy:b.example.com"]
    assert (entries["deploy:a.example.com"]["status"], entries["deploy:b.example.com"]["status"]) == ("ok", "invalid")
    assert entries["deploy:a.example.com"]["source_ref"] == f"keychain service {NS}:deploy:a.example.com"
    assert code == 3

    code, payload, _ = status("--check", "--provider", "deploy:a.example.com")
    assert (code, list(by_provider(payload))) == (0, ["deploy:a.example.com"])

    credentials.delete_credential("deploy:b.example.com")
    assert list(by_provider(status()[1])) == ["deploy:a.example.com"]


def test_per_target_env_only_target_by_name(deploy_provider) -> None:
    target_env = {f"{PREFIX}_DEPLOY_C_EXAMPLE_COM_API_KEY": GOOD}
    result = invoke("auth", "status", "--check", "--provider", "deploy:c.example.com", "--json", env=target_env)
    entry = by_provider(json.loads(result.stdout))["deploy:c.example.com"]
    assert (result.exit_code, entry["source"], entry["status"]) == (0, "env", "ok")
    assert entry["source_ref"] == f"{PREFIX}_DEPLOY_C_EXAMPLE_COM_API_KEY"


def test_per_target_with_no_targets_is_missing(deploy_provider) -> None:
    code, payload, _ = status()
    entry = by_provider(payload)["deploy"]
    assert (code, entry["status"]) == (3, "missing")
    assert "deploy:<target>" in entry["message"]


# --- login / logout --------------------------------------------------------------


def test_auth_login_logout_round_trip(demo_providers) -> None:
    assert by_provider(status()[1])["demo"]["status"] == "missing"

    result = invoke("auth", "login", "--provider", "demo", "--non-interactive")
    assert result.exit_code == 2  # no env var set, non-interactive can't prompt

    result = invoke("auth", "login", "--provider", "demo", "--non-interactive", env=env(demo=GOOD))
    assert result.exit_code == 0
    assert by_provider(status()[1])["demo"]["source"] == "keychain"

    assert invoke("auth", "logout", "--provider", "demo").exit_code == 0
    assert by_provider(status()[1])["demo"]["status"] == "missing"


def test_env_var_works_when_keyring_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.errors

    def broken_get_password(service: str, username: str) -> str | None:
        raise keyring.errors.NoKeyringError("no backend")

    monkeypatch.setattr(credentials.keyring, "get_password", broken_get_password)
    monkeypatch.setattr(providers, "all_providers", lambda: [Demo])
    code, payload, _ = status(demo=GOOD)
    assert (code, by_provider(payload)["demo"]["source"]) == (0, "env")


def test_unavailable_keychain_warns_once_and_only_without_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Called directly: running the CLI would reset logging (configure_logging) and drop caplog's handler.
    import keyring.errors

    def broken_get_password(service: str, username: str) -> str | None:
        raise keyring.errors.NoKeyringError("no backend")

    monkeypatch.setattr(credentials.keyring, "get_password", broken_get_password)
    monkeypatch.setattr(credentials, "_keychain_problem", None)
    monkeypatch.setattr(credentials, "_warned_missing", False)
    caplog.set_level("DEBUG", logger=credentials.log.name)

    monkeypatch.setenv(f"{PREFIX}_DEMO_API_KEY", GOOD)  # every key in env: the keychain doesn't matter
    assert credentials.get_credential("demo", env_fields=["api_key"]) == {"api_key": GOOD}
    credentials.locate_fields("demo", ["api_key"])
    assert [r.levelname for r in caplog.records] == ["DEBUG"]

    monkeypatch.delenv(f"{PREFIX}_DEMO_API_KEY")  # nothing anywhere: now it's worth a warning — once
    credentials.locate_fields("demo", ["api_key"])
    credentials.locate_fields("demo", ["api_key"])
    assert [r.levelname for r in caplog.records].count("WARNING") == 1


def doctor_checks(**values: str | None) -> tuple[dict, dict[str, dict]]:
    result = invoke("doctor", "--json", env=env(**values))
    payload = json.loads(result.stdout)
    return payload, {check["name"]: check for check in payload["checks"]}


def test_doctor_reports_credential_checks(fake_keyring) -> None:
    _, payload = invoke_json("doctor")
    names = [check["name"] for check in payload["checks"]]
    assert "credential_store" in names
    assert "credential" in names


def test_doctor_is_healthy_with_env_credentials_and_no_keychain(
    demo_providers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "store_backend", lambda: None)
    payload, checks = doctor_checks(demo=GOOD)
    assert checks["credential_store"]["ok"] is True
    assert "environment variables" in checks["credential_store"]["detail"]
    assert checks["credential"]["ok"] is True
    assert "demo" in checks["credential"]["detail"]
    assert payload["healthy"] is True


def test_doctor_makes_no_provider_health_call(demo_providers, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(self) -> Health:
        pytest.fail("doctor must stay offline: no provider health call")

    monkeypatch.setattr(Demo, "health_check", forbidden)
    payload, checks = doctor_checks(demo=GOOD)
    assert checks["credential"]["ok"] is True
    assert "demo: unchecked" in checks["credential"]["detail"]
    assert payload["healthy"] is True


def test_doctor_fails_for_a_missing_required_credential(demo_providers) -> None:
    payload, checks = doctor_checks()
    assert checks["credential"]["ok"] is False
    assert payload["healthy"] is False


def test_doctor_never_names_a_provider_the_package_does_not_register(demo_providers) -> None:
    result = invoke("doctor", "--json", env=env(demo=BAD))
    assert "default" not in result.stdout
