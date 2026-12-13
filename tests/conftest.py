"""Shared fixtures: rerun a test file under the CI environment, and give each test its own local database."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

# Typer reads these once, at import, and then forces terminal output — what a CI runner sets.
CI_ENV = {"GITHUB_ACTIONS": "true", "FORCE_COLOR": "1", "PY_COLORS": "1"}


@pytest.fixture(autouse=True)
def _isolate_proxy_env_and_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate every test from host PROXY_DATABASE_URL, vendor API keys, and local SQLite."""
    for var in (
        "PROXY_DATABASE_URL",
        "PROXY6_API_KEY",
        "MOBILEPROXY_API_KEY",
        "SHADOWPROXY_API_KEY",
        "PROXY_PROXY6_API_KEY",
        "PROXY_MOBILEPROXY_API_KEY",
        "PROXY_SHADOWPROXY_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("rb_proxy.core.registry.user_data_dir", lambda *_a, **_kw: str(tmp_path / "data"))


@pytest.fixture
def same_in_ci(request: pytest.FixtureRequest) -> Callable[[str], None]:
    """Rerun this file's tests matching `-k` under CI_ENV in a fresh interpreter: the only way to set a value read at import."""
    if request.config.getoption("--snapshot-update"):
        pytest.skip("the snapshots are being written; there is nothing to compare yet")

    def run(selection: str) -> None:
        options = ["-k", selection, "-p", "no:cacheprovider", "--no-cov", "-q"]
        command = [sys.executable, "-m", "pytest", str(request.path), *options]
        env = {**os.environ, **CI_ENV}
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        assert result.returncode == 0, result.stdout[-3000:]

    return run
