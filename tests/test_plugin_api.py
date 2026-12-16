import asyncio
import builtins
import dataclasses
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute

from dashboard import plugin_api

try:
    from agent import credential_pool as _real_credential_pool
    import agent.anthropic_credentials as _real_anthropic_credentials
except Exception:  # pragma: no cover - run outside the Hermes venv
    _real_credential_pool = None
    _real_anthropic_credentials = None


NOW = 1_700_000_000
CANARY = "canary-value-must-not-appear"

# Single hermetic profile so cross-profile collection tests never touch the real ~/.hermes.
_FAKE_PROFILES = [("default", Path("/tmp/fake-hermes"))]


def _result_provider(result, provider_id):
    return next(provider for provider in result["providers"] if provider["id"] == provider_id)


def _empty_runtime_import(name):
    if name == "agent.credential_pool":
        return SimpleNamespace(PROVIDER_REGISTRY={}, load_pool=lambda provider: _FakePool([], None))
    if name == "agent.account_usage":
        return SimpleNamespace(_USAGE_FETCHERS={}, fetch_account_usage=lambda *args, **kwargs: None)
    raise AssertionError(name)


def _read_key_with_home(root: Path, env_key: str | None = None):
    environment = {"HERMES_HOME": str(root)}
    if env_key is not None:
        environment["DEEPSEEK_API_KEY"] = env_key
    with patch.dict(os.environ, environment, clear=True):
        return plugin_api._read_deepseek_key()


def _write_env(path: Path, value: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"DEEPSEEK_API_KEY={value}\n", encoding="utf-8")


def _write_auth_json(home: Path, credential_pool: dict) -> None:
    """Write a minimal but valid Hermes auth.json holding *credential_pool* rows."""
    home.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "providers": {},
        "active_provider": None,
        "credential_pool": credential_pool,
    }
    (home / "auth.json").write_text(json.dumps(payload), encoding="utf-8")


def test_routes_are_relative_and_registered():
    routes = plugin_api.router.routes
    assert all(isinstance(route, APIRoute) for route in routes)
    assert {route.path for route in routes if isinstance(route, APIRoute)} == {"/workers", "/quotas", "/pool-sync"}


def test_plugin_api_loads_by_file_path_with_its_siblings():
    """The Hermes loader runs plugin_api.py by file path, so the sibling modules load through `_load_sibling`."""
    path = Path(plugin_api.__file__)
    script = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('hm_file_loaded_api', {str(path)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        "print(sorted(route.path for route in module.router.routes))\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=path.parent, check=False)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "['/pool-sync', '/quotas', '/workers']"


def test_deepseek_key_environment_wins_over_files():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _write_env(root / ".env", "root-value")
        _write_env(root / "profiles" / "alpha" / ".env", "profile-value")

        assert _read_key_with_home(root, "environment-value") == "environment-value"
        with patch.dict(os.environ, {"HERMES_HOME": str(root), "DEEPSEEK_API_KEY": "environment-value"}, clear=True):
            assert plugin_api._read_deepseek_credential()[1] == "env"


def test_deepseek_key_falls_back_to_root_env():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _write_env(root / ".env", "root-value")
        _write_env(root / "profiles" / "alpha" / ".env", "profile-value")

        assert _read_key_with_home(root) == "root-value"
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True):
            assert plugin_api._read_deepseek_credential()[1] == "root"


def test_deepseek_key_uses_first_profile_alphabetically():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _write_env(root / "profiles" / "zulu" / ".env", "zulu-value")
        _write_env(root / "profiles" / "alpha" / ".env", "alpha-value")

        assert _read_key_with_home(root) == "alpha-value"


def test_deepseek_key_is_none_when_unconfigured():
    with tempfile.TemporaryDirectory() as directory:
        assert _read_key_with_home(Path(directory)) is None


def test_sqlite_connections_are_enforced_read_only():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.db"
        with sqlite3.connect(path) as writable:
            writable.execute("CREATE TABLE sample (value TEXT)")
        with plugin_api._readonly_connection(path) as readonly:
            try:
                readonly.execute("INSERT INTO sample VALUES ('forbidden')")
            except sqlite3.OperationalError as error:
                assert "readonly" in str(error).lower()
            else:
                raise AssertionError("read-only connection unexpectedly accepted a write")


def test_workers_endpoint_exact_shape_and_fresh_bypasses_cache():
    calls = []

    def fake_build():
        calls.append(1)
        return {"generated_at": NOW, "count": 0, "workers": []}

    with patch.object(plugin_api, "_build_workers_payload", fake_build):
        plugin_api._workers_cache.clear()
        first = asyncio.run(plugin_api.get_workers(fresh=0))
        cached = asyncio.run(plugin_api.get_workers(fresh=0))
        refreshed = asyncio.run(plugin_api.get_workers(fresh=1))

    assert first == cached == refreshed == {"generated_at": NOW, "count": 0, "workers": []}
    assert len(calls) == 2


def test_quotas_endpoint_source_failure_is_nd_and_secret_free():
    async def fake_sources(force=False):
        return {"anthropic": RuntimeError(CANARY), "openai-codex": RuntimeError(CANARY), "deepseek": RuntimeError(CANARY)}

    with patch.object(plugin_api, "_collect_quota_sources", fake_sources), patch.object(plugin_api.time, "time", lambda: NOW):
        plugin_api._quotas_cache.clear()
        result = asyncio.run(plugin_api.get_quotas(fresh=1))

    assert [provider["status"] for provider in result["providers"]] == ["n/a", "n/a", "n/a"]
    assert CANARY not in json.dumps(result)


class _FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self):
        return self.body


def test_deepseek_balance_valid_response_is_mapped_without_exposing_key():
    response = _FakeResponse(b'{"is_available":true,"balance_infos":[{"currency":"USD","total_balance":"4.50"}]}')
    with patch.object(plugin_api, "_read_deepseek_key", lambda: CANARY), patch.object(
        plugin_api.urllib.request, "urlopen", return_value=response
    ):
        source = plugin_api._fetch_deepseek_balance()

    result = plugin_api.build_quotas_response({"deepseek": source}, now=NOW)
    assert _result_provider(result, "deepseek")["balance"] == {"currency": "USD", "amount": 4.5}
    assert CANARY not in json.dumps(result)


def test_deepseek_missing_key_is_unavailable_without_network_or_secret_output():
    output = io.StringIO()
    with patch.object(plugin_api, "_read_deepseek_key", return_value=None), patch.object(
        plugin_api.urllib.request, "urlopen"
    ) as urlopen, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        source = asyncio.run(plugin_api._limited_call(plugin_api._fetch_deepseek_balance))

    result = plugin_api.build_quotas_response({"deepseek": source}, now=NOW)
    deepseek = _result_provider(result, "deepseek")
    assert deepseek["status"] == "n/a"
    assert deepseek["balance"] is None
    assert deepseek["accounts"][0]["status"] == "n/a"
    urlopen.assert_not_called()
    assert CANARY not in output.getvalue()


def test_deepseek_http_error_timeout_and_malformed_json_are_secret_free_and_unavailable():
    failures = (
        urllib.error.URLError(CANARY),
        TimeoutError(CANARY),
        _FakeResponse(b"not-json"),
    )
    for failure in failures:
        output = io.StringIO()
        urlopen = patch.object(plugin_api.urllib.request, "urlopen", side_effect=failure) if isinstance(
            failure, BaseException
        ) else patch.object(plugin_api.urllib.request, "urlopen", return_value=failure)
        with patch.object(plugin_api, "_read_deepseek_key", return_value=CANARY), urlopen, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            source = asyncio.run(plugin_api._limited_call(plugin_api._fetch_deepseek_balance))

        result = plugin_api.build_quotas_response({"deepseek": source}, now=NOW)
        assert _result_provider(result, "deepseek")["status"] == "n/a"
        assert _result_provider(result, "deepseek")["balance"] is None
        assert CANARY not in json.dumps(result)
        assert CANARY not in output.getvalue()


def test_collection_isolates_failed_provider_and_preserves_two_healthy_sources():
    def fake_account_usage(provider, api_key=None, use_pool=True):
        if provider == "anthropic":
            raise TimeoutError(CANARY)
        return {"windows": [{"label": "primary", "used_percent": 20, "reset_at": NOW}]}

    deepseek = {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "3"}]}
    entry = _pool_entry("active", "primary", "runtime-token", 0)
    pools = {provider: _FakePool([entry], entry) for provider in ("anthropic", "openai-codex")}
    registry = {
        provider: SimpleNamespace(name=provider, inference_base_url="https://example.invalid") for provider in pools
    }

    def fake_import(name):
        if name == "agent.credential_pool":
            return _fake_credential_module(registry, pools)
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS=dict.fromkeys(pools), fetch_account_usage=lambda *args, **kwargs: None)
        raise AssertionError(name)

    output = io.StringIO()
    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(
        plugin_api, "_fetch_account_usage", fake_account_usage
    ), patch.object(plugin_api, "_read_deepseek_credential", return_value=("deepseek-key", "env")), patch.object(
        plugin_api, "_fetch_deepseek_balance", return_value=deepseek
    ), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    result = plugin_api.build_quotas_response(sources, now=NOW)
    assert [provider["status"] for provider in result["providers"]] == ["n/a", "ok", "ok"]
    assert CANARY not in json.dumps(result)
    assert CANARY not in output.getvalue()


class _FakePool:
    def __init__(self, entries, active=None):
        self._entries = entries
        self._active = active

    def entries(self):
        return list(self._entries)

    def peek(self):
        return self._active

    def select(self):
        return self._active


@pytest.fixture(autouse=True)
def _clear_last_good(tmp_path):
    plugin_api._last_good.clear()
    plugin_api._last_failure.clear()
    plugin_api._held_token.clear()
    plugin_api._emails.clear()
    plugin_api._email_failures.clear()
    plugin_api._emails_loaded = False
    # The profile lookup is real network I/O; tests that exercise it patch it themselves.
    # The email store is redirected so a test never reads or writes the real Hermes home.
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value=None), \
            patch.object(plugin_api, "_claude_code_email", return_value=None), \
            patch.object(plugin_api, "_email_store_path", return_value=tmp_path / "account-emails.json"), \
            patch.object(plugin_api, "_usage_store_path", return_value=tmp_path / "account-usage.json"):
        yield
    plugin_api._last_good.clear()
    plugin_api._last_failure.clear()
    plugin_api._held_token.clear()
    plugin_api._emails.clear()
    plugin_api._email_failures.clear()
    plugin_api._emails_loaded = False


def _pool_entry(identifier, label, token, priority):
    return SimpleNamespace(
        id=identifier,
        label=label,
        priority=priority,
        runtime_api_key=token,
        access_token=token,
    )


def _fake_credential_module(registry, pools):
    def read_credential_pool(provider):
        pool = pools.get(provider, _FakePool([]))
        return [
            {
                "id": entry.id,
                "label": entry.label,
                "priority": entry.priority,
                "source": "manual",
                "auth_type": "api_key",
                "access_token": entry.access_token,
            }
            for entry in pool.entries()
        ]

    return SimpleNamespace(
        PROVIDER_REGISTRY=registry,
        load_pool=lambda provider: pools.get(provider, _FakePool([])),
        read_credential_pool=read_credential_pool,
    )


def _usage_snapshot(percent=10):
    return {
        "plan": "Pro",
        "windows": [
            {"label": "five_hour", "used_percent": percent, "reset_at": NOW},
            {"label": "seven_day", "used_percent": percent + 10, "reset_at": NOW},
        ],
    }


def test_anthropic_fetch_isolates_active_token_from_legacy_singleton_resolver():
    def legacy_resolver():
        return "legacy-token"

    def anthropic_fetcher(base_url=None, api_key=None):
        return {"resolved": globals()["resolve_anthropic_token"](), "api_key": api_key}

    anthropic_fetcher.__globals__["resolve_anthropic_token"] = legacy_resolver
    module = SimpleNamespace(
        _fetch_anthropic_account_usage=anthropic_fetcher,
        fetch_account_usage=lambda provider, api_key=None: {"resolved": "wrong", "api_key": api_key},
    )
    with patch.object(plugin_api.importlib, "import_module", return_value=module):
        result = plugin_api._fetch_account_usage("anthropic", "active-token", False)

    assert result == {"resolved": "active-token", "api_key": "active-token"}


def test_anthropic_active_oauth_token_populates_both_windows():
    active = _pool_entry("active", "primary", "valid-oauth-token", 0)
    pool = _FakePool([active], active)
    calls = []

    def fake_import(name):
        if name == "agent.credential_pool":
            return SimpleNamespace(load_pool=lambda provider: pool)
        if name == "agent.account_usage":
            def fetch(provider, api_key=None):
                calls.append((provider, api_key))
                return _usage_snapshot()
            return SimpleNamespace(fetch_account_usage=fetch)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import):
        source = asyncio.run(plugin_api._collect_usage_provider("anthropic"))
    claude = plugin_api.build_quotas_response({"anthropic": source}, now=NOW)["providers"][0]

    assert calls == [("anthropic", "valid-oauth-token")]
    assert claude["status"] == "ok"
    assert [window["label"] for window in claude["windows"]] == ["5h", "week"]


def test_usage_collection_never_selects_an_expiring_token():
    active = SimpleNamespace(
        id="oauth-own", label="claude", priority=0, access_token="old-access",
        refresh_token="old-refresh", expires_at_ms=(NOW - 3600) * 1000,
    )
    select_calls = []

    class Pool(_FakePool):
        def select(self):
            select_calls.append(1)
            return self._active

    with patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()):
        envelope = asyncio.run(
            plugin_api._collect_usage_provider("anthropic", Pool([active], active), "Anthropic", None)
        )

    assert select_calls == []
    assert envelope["accounts"][0]["source"]["windows"]


def test_dynamic_provider_enumeration_excludes_local_only_and_providers_without_usage():
    entries = {
        "anthropic": _pool_entry("a", "primary", "anthropic-token", 0),
        "openai-codex": _pool_entry("c", "primary", "codex-token", 0),
        "mystery": _pool_entry("m", "primary", "mystery-token", 0),
        "lmstudio": _pool_entry("l", "local", "local-token", 0),
    }
    registry = {
        "anthropic": SimpleNamespace(display_name="Anthropic", inference_base_url="https://api.anthropic.com"),
        "openai-codex": SimpleNamespace(display_name="OpenAI Codex", inference_base_url="https://chatgpt.com"),
        "mystery": SimpleNamespace(display_name="Mystery Plan", inference_base_url="https://example.invalid"),
        "lmstudio": SimpleNamespace(display_name="LM Studio", inference_base_url="http://127.0.0.1:1234/v1"),
    }
    pools = {provider: _FakePool([entry], entry) for provider, entry in entries.items()}

    def fake_import(name):
        if name == "agent.credential_pool":
            return _fake_credential_module(registry, pools)
        if name == "agent.account_usage":
            return SimpleNamespace(
                _USAGE_FETCHERS={"anthropic": object(), "openai-codex": object()},
                fetch_account_usage=lambda provider, api_key=None: _usage_snapshot() if provider != "mystery" else None,
            )
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())
    result = plugin_api.build_quotas_response(sources, now=NOW)

    # "mystery" has no usage fetcher, so it could only ever render n/a: it is dropped.
    assert [provider["id"] for provider in result["providers"]] == ["claude", "codex"]
    assert [provider["status"] for provider in result["providers"]] == ["ok", "ok"]
    assert "mystery-token" not in json.dumps(result)


def test_collection_uses_active_pool_account_and_isolates_each_account():
    first = _pool_entry("first", "primary", "pool-token-one", 0)
    second = _pool_entry("second", "backup", "pool-token-two", 1)
    pools = {
        "anthropic": _FakePool([first, second], first),
        "openai-codex": _FakePool([first], first),
    }

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {
                provider: SimpleNamespace(name=provider, inference_base_url="https://example.invalid")
                for provider in pools
            }
            return _fake_credential_module(registry, pools)
        if name == "agent.account_usage":
            def fetch(provider, api_key=None):
                if api_key == "pool-token-two":
                    raise TimeoutError(CANARY)
                return {
                    "plan": "Plus" if api_key else "Default",
                    "windows": [
                        {"label": "five_hour", "used_percent": 10, "reset_at": NOW},
                        {"label": "seven_day", "used_percent": 20, "reset_at": NOW},
                    ],
                }
            return SimpleNamespace(_USAGE_FETCHERS=dict.fromkeys(pools), fetch_account_usage=fetch)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(
        plugin_api, "_fetch_deepseek_balance", side_effect=RuntimeError(CANARY)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())
    result = plugin_api.build_quotas_response(sources, now=NOW)
    claude = result["providers"][0]

    assert claude["account_label"] == "primary"
    assert claude["plan"] == "Plus"
    assert claude["pool_size"] == 2
    assert [account["active"] for account in claude["accounts"]] == [True, False]
    assert [account["status"] for account in claude["accounts"]] == ["ok", "n/a"]
    codex = result["providers"][1]
    assert codex["account_label"] == "primary"
    assert codex["pool_size"] == 1
    assert codex["accounts"][0]["active"] is True
    assert "pool-token-one" not in json.dumps(result)
    assert "pool-token-two" not in json.dumps(result)
    assert CANARY not in json.dumps(result)


def test_empty_pool_is_not_reported_as_an_active_provider():
    calls = []

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {
                "anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com"),
                "openai-codex": SimpleNamespace(name="Codex", inference_base_url="https://chatgpt.com"),
            }
            return _fake_credential_module(registry, {})
        if name == "agent.account_usage":
            def fetch(provider, **kwargs):
                calls.append((provider, kwargs))
                return None
            return SimpleNamespace(
                _USAGE_FETCHERS={"anthropic": object(), "openai-codex": object()}, fetch_account_usage=fetch
            )
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())
    result = plugin_api.build_quotas_response(sources, now=NOW)

    assert result["providers"] == []
    assert calls == []


def test_unavailable_pool_falls_back_to_singleton_without_retrying_pool_token():
    entry = _pool_entry("active", "primary", "pool-token", 0)
    calls = []

    class BrokenPool:
        def entries(self):
            raise RuntimeError(CANARY)

        def peek(self):
            return entry

    def fake_import(name):
        if name == "agent.credential_pool":
            return SimpleNamespace(load_pool=lambda provider: BrokenPool())
        if name == "agent.account_usage":
            def fetch(provider, **kwargs):
                calls.append((provider, kwargs))
                return {"plan": "Pro", "windows": [{"label": "primary", "used_percent": 5, "reset_at": NOW}]}
            return SimpleNamespace(fetch_account_usage=fetch)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import):
        source = asyncio.run(plugin_api._collect_usage_provider("openai-codex"))

    assert source["pool_size"] == 0
    assert calls == [("openai-codex", {})]


def test_deepseek_key_source_is_reported_without_key_and_missing_key_is_unavailable():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _write_env(root / "profiles" / "alpha" / ".env", "deepseek-secret-value")
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True):
            key, source = plugin_api._read_deepseek_credential()
        assert key == "deepseek-secret-value"
        assert source == "alpha"

        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True), patch.object(
            plugin_api.importlib, "import_module", side_effect=_empty_runtime_import
        ), patch.object(
            plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
        ), patch.object(
            plugin_api.urllib.request, "urlopen", return_value=_FakeResponse(
                b'{"is_available":true,"balance_infos":[{"currency":"USD","total_balance":"2"}]}'
            )
        ):
            sources = asyncio.run(plugin_api._collect_quota_sources())
        deepseek = _result_provider(plugin_api.build_quotas_response(sources, now=NOW), "deepseek")
        assert deepseek["key_source"] == "alpha"
        assert deepseek["accounts"][0]["active"] is True
        assert "deepseek-secret-value" not in json.dumps(deepseek)

    with tempfile.TemporaryDirectory() as directory, patch.dict(
        os.environ, {"HERMES_HOME": directory}, clear=True
    ), patch.object(plugin_api.importlib, "import_module", side_effect=_empty_runtime_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())
    assert plugin_api.build_quotas_response(sources, now=NOW)["providers"] == []


def test_deepseek_key_source_never_exposes_key_from_unsafe_profile_name():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        key = "credential-like-canary"
        _write_env(root / "profiles" / key / ".env", key)

        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True):
            resolved_key, source = plugin_api._read_deepseek_credential()

    assert resolved_key == key
    assert source == "profile"
    assert key not in source


def test_pool_labels_never_expose_email_or_token_in_response_or_logs():
    runtime_token = "sensitive-runtime-token"
    access_token = "sensitive-access-token"
    foreign_token = "foreign-account-token"
    refresh_token = "sensitive-refresh-token"
    entry = _pool_entry("unsafe", access_token, runtime_token, 0)
    entry.access_token = access_token
    foreign_entry = _pool_entry("foreign", f"backup-{refresh_token}", foreign_token, 1)
    foreign_entry.refresh_token = refresh_token

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {
                "anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com"),
                "openai-codex": SimpleNamespace(name="Codex", inference_base_url="https://chatgpt.com"),
            }
            return SimpleNamespace(
                PROVIDER_REGISTRY=registry,
                load_pool=lambda provider: _FakePool([entry, foreign_entry], entry),
            )
        if name == "agent.account_usage":
            return SimpleNamespace(
                _USAGE_FETCHERS={"anthropic": object(), "openai-codex": object()},
                fetch_account_usage=lambda provider, api_key=None: {
                    "plan": "Plus",
                    "windows": [{"label": "primary", "used_percent": 1, "reset_at": NOW}],
                },
            )
        raise AssertionError(name)

    output = io.StringIO()
    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(
        plugin_api, "_fetch_deepseek_balance", side_effect=RuntimeError(CANARY)
    ), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        result = plugin_api.build_quotas_response(asyncio.run(plugin_api._collect_quota_sources()), now=NOW)

    serialized = json.dumps(result)
    assert runtime_token not in serialized
    assert access_token not in serialized
    assert foreign_token not in serialized
    assert refresh_token not in serialized
    assert CANARY not in serialized
    assert runtime_token not in output.getvalue()
    assert access_token not in output.getvalue()
    assert foreign_token not in output.getvalue()
    assert refresh_token not in output.getvalue()
    assert CANARY not in output.getvalue()


def test_worker_tool_events_expose_only_name_hash_and_timestamp():
    raw = [{"function": {"name": "terminal", "arguments": {"command": CANARY, "token": CANARY}}}]

    events = plugin_api._extract_calls(raw, 123.0)

    assert len(events) == 1
    assert set(events[0]) == {"tool_name", "arguments_hash", "timestamp"}
    assert events[0]["tool_name"] == "terminal"
    assert len(events[0]["arguments_hash"]) == 16
    assert CANARY not in json.dumps(events)


def test_enumerate_profiles_lists_default_then_sorted_sibling_dirs():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "profiles" / "zulu").mkdir(parents=True)
        (root / "profiles" / "alpha").mkdir(parents=True)
        (root / "profiles" / "default").mkdir(parents=True)  # duplicate of the root home → skipped
        (root / "profiles" / "bad name").mkdir(parents=True)  # space → rejected by the name filter
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True):
            profiles = plugin_api._enumerate_profiles()

    assert profiles[0] == ("default", root)
    assert [name for name, _ in profiles[1:]] == ["alpha", "zulu"]


def test_named_profile_quota_read_never_writes_or_copies_root_credentials():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "root"
        work = root / "profiles" / "work"
        _write_auth_json(root, {
            "anthropic": [
                {
                    "id": "root-oauth", "label": "root", "source": "manual",
                    "auth_type": "oauth", "priority": 0, "access_token": "root-access",
                    "refresh_token": "root-refresh", "expires_at_ms": (NOW - 3600) * 1000,
                }
            ]
        })
        _write_auth_json(work, {
            "anthropic": [
                {
                    "id": "work-oauth", "label": "work", "source": "manual",
                    "auth_type": "oauth", "priority": 0, "access_token": "work-access",
                    "refresh_token": "work-refresh", "expires_at_ms": (NOW + 3600) * 1000,
                }
            ]
        })
        root_before = (root / "auth.json").read_bytes()
        work_before = (work / "auth.json").read_bytes()
        override: dict[str, Path | None] = {"home": None}

        def set_home(value):
            previous = override["home"]
            override["home"] = Path(value)
            return previous

        def reset_home(previous):
            override["home"] = previous

        constants = SimpleNamespace(
            get_hermes_home=lambda: Path(os.environ["HERMES_HOME"]),
            set_hermes_home_override=set_home,
            reset_hermes_home_override=reset_home,
        )

        def read_credential_pool(provider):
            home = override["home"] or constants.get_hermes_home()
            payload = json.loads((home / "auth.json").read_text(encoding="utf-8"))
            return payload["credential_pool"].get(provider, [])

        credential_module = SimpleNamespace(read_credential_pool=read_credential_pool)

        def fake_import(name):
            if name == "hermes_constants":
                return constants
            if name == "agent.credential_pool":
                return credential_module
            raise AssertionError(name)

        with patch.dict(os.environ, {"HERMES_HOME": str(work)}, clear=True), \
                patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), \
                patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()):
            profiles = plugin_api._enumerate_profiles()
            source = asyncio.run(
                plugin_api._collect_usage_provider_cross_profile("anthropic", profiles, "Anthropic")
            )

        assert source is not None
        assert profiles[:2] == [("work", work), ("default", root)]
        assert (root / "auth.json").read_bytes() == root_before
        assert (work / "auth.json").read_bytes() == work_before
        stored_work = json.loads((work / "auth.json").read_text(encoding="utf-8"))
        assert {row["id"] for row in stored_work["credential_pool"]["anthropic"]} == {"work-oauth"}
        assert [account["profile"] for account in source["accounts"]] == ["work", "default"]


def test_sibling_quota_read_is_strictly_read_only_and_never_mutates_stores():
    if _real_credential_pool is None:
        raise unittest.SkipTest("real agent package required")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "root"
        alpha = root / "profiles" / "alpha"
        # alpha holds an aged DEAD manual entry (past the 24h prune window) and an expiring
        # Anthropic OAuth entry — exactly the rows the old peek()/select() path mutated.
        alpha_pool = {
            "anthropic": [
                {
                    "id": "manual-dead", "label": "stale", "source": "manual",
                    "auth_type": "api_key", "priority": 0, "access_token": "manual-secret-token",
                    "last_status": "dead", "last_status_at": NOW - 3 * 86400,
                    "last_error_reason": "invalid_token",
                },
                {
                    "id": "oauth-exp", "label": "claude", "source": "manual",
                    "auth_type": "oauth", "priority": 1, "access_token": "oauth-access-token",
                    "refresh_token": "oauth-refresh-token", "expires_at_ms": (NOW - 3600) * 1000,
                },
            ]
        }
        _write_auth_json(root, {})
        _write_auth_json(alpha, alpha_pool)

        root_before = (root / "auth.json").read_bytes()
        alpha_before = (alpha / "auth.json").read_bytes()

        refresh_calls = []

        def _record_refresh(*args, **kwargs):
            refresh_calls.append(1)
            return {"access_token": "x", "refresh_token": "y", "expires_at_ms": 0}

        with patch.object(_real_anthropic_credentials, "refresh_anthropic_oauth_pure", side_effect=_record_refresh), \
                patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()):
            with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True):
                snapshots = plugin_api._snapshot_pool_for_profile(_real_credential_pool, "anthropic", alpha)
                assert snapshots is not None
                assert {snapshot.entry_id for snapshot in snapshots} == {"manual-dead", "oauth-exp"}
                envelope = asyncio.run(plugin_api._collect_usage_from_snapshots("anthropic", snapshots, "Anthropic", {}))

        # Both stores byte-identical: the sibling was read, never written.
        assert (root / "auth.json").read_bytes() == root_before
        assert (alpha / "auth.json").read_bytes() == alpha_before
        root_text = (root / "auth.json").read_text(encoding="utf-8")
        assert "manual-secret-token" not in root_text
        assert "oauth-refresh-token" not in root_text
        assert refresh_calls == []
        assert [account["active"] for account in envelope["accounts"]] == [False, False]


def test_cross_profile_readonly_snapshots_dedup_and_label_by_profile():
    if _real_credential_pool is None:
        raise unittest.SkipTest("real agent package required")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "root"
        alpha = root / "profiles" / "alpha"
        _write_auth_json(root, {
            "openai-codex": [
                {"id": "id-a", "label": "primary", "source": "manual", "auth_type": "api_key", "priority": 0, "access_token": "token-a"},
                {"id": "id-b", "label": "backup", "source": "manual", "auth_type": "api_key", "priority": 1, "access_token": "token-b"},
            ]
        })
        _write_auth_json(alpha, {
            "openai-codex": [
                {"id": "id-c", "label": "alpha-primary", "source": "manual", "auth_type": "api_key", "priority": 0, "access_token": "token-c"},
            ]
        })
        profiles = [("default", root), ("alpha", alpha)]

        def fake_usage(provider, api_key=None, use_pool=True):
            return {"plan": "Pro", "windows": [{"label": "primary", "used_percent": 10, "reset_at": NOW}]}

        with patch.dict(os.environ, {"HERMES_HOME": str(root)}, clear=True), \
                patch.object(plugin_api, "_fetch_account_usage", side_effect=fake_usage):
            source = asyncio.run(plugin_api._collect_usage_provider_cross_profile("openai-codex", profiles, "Codex"))

        codex = _result_provider(plugin_api.build_quotas_response({"openai-codex": source}, now=NOW), "codex")

        assert [account["account_label"] for account in codex["accounts"]] == ["primary", "backup", "alpha-primary"]
        assert [account["profile"] for account in codex["accounts"]] == ["default", "default", "alpha"]
        assert [account["active"] for account in codex["accounts"]] == [True, False, False]
        assert codex["pool_size"] == 3
        assert "token-a" not in json.dumps(source)
        assert "token-c" not in json.dumps(source)


def test_cross_profile_reuses_one_fetch_per_unique_credential():
    root = Path("/tmp/hermes-root")
    profiles = [
        ("default", root),
        ("profile-alpha", root / "profiles" / "profile-alpha"),
        ("profile-beta", root / "profiles" / "profile-beta"),
    ]
    entry_a = _pool_entry("id-a", "primary", "token-a", 0)
    entry_b = _pool_entry("id-b", "backup", "token-b", 1)
    calls = []

    def load_pool(provider):
        # A shared (global/Keychain) store resolves the same two credentials for every home.
        return _FakePool([entry_a, entry_b], entry_a)

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {"anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com")}
            return _fake_credential_module(registry, {"anthropic": load_pool("anthropic")})
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"anthropic": object()}, fetch_account_usage=lambda *a, **k: None)
        raise AssertionError(name)

    def fake_usage(provider, api_key=None, use_pool=True):
        calls.append((provider, api_key))
        return _usage_snapshot()

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=profiles
    ), patch.object(plugin_api, "_fetch_account_usage", side_effect=fake_usage), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    claude = _result_provider(plugin_api.build_quotas_response(sources, now=NOW), "claude")

    # Three profiles share one credential store: each credential must be fetched once, not once per profile.
    # Fetches run concurrently, so their order is not part of the contract.
    assert sorted(calls) == [("anthropic", "token-a"), ("anthropic", "token-b")]
    assert [account["account_label"] for account in claude["accounts"]] == ["primary", "backup"]
    assert [account["profile"] for account in claude["accounts"]] == ["default", "default"]
    assert claude["pool_size"] == 2
    assert claude["status"] == "ok"


def test_accounts_sharing_a_label_are_told_apart_by_entry_id():
    root = Path("/tmp/hermes-root")
    entries = [_pool_entry("id-a", "dup", "token-a", 0), _pool_entry("id-b", "dup", "token-b", 1), _pool_entry("id-c", "solo", "token-c", 2)]

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {"anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com")}
            return _fake_credential_module(registry, {"anthropic": _FakePool(entries, entries[0])})
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"anthropic": object()}, fetch_account_usage=lambda *a, **k: None)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=[("default", root)]
    ), patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    claude = _result_provider(plugin_api.build_quotas_response(sources, now=NOW), "claude")

    assert [account["account_label"] for account in claude["accounts"]] == ["dup · id-a", "dup · id-b", "solo"]


def test_pool_resolution_failure_is_reported_as_nd_instead_of_hidden():
    def read_credential_pool(provider):
        raise RuntimeError(CANARY)

    def fake_import(name):
        if name == "agent.credential_pool":
            return SimpleNamespace(
                PROVIDER_REGISTRY={"anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com")},
                read_credential_pool=read_credential_pool,
            )
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"anthropic": object()}, fetch_account_usage=lambda provider, **kwargs: None)
        raise AssertionError(name)

    output = io.StringIO()
    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(plugin_api, "_read_deepseek_credential", return_value=(None, None)), \
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        result = plugin_api.build_quotas_response(asyncio.run(plugin_api._collect_quota_sources()), now=NOW)

    claude = _result_provider(result, "claude")
    assert claude["status"] == "n/a"
    assert claude["failures"] == ["RuntimeError"]
    assert CANARY not in json.dumps(result)
    assert CANARY not in output.getvalue()


def test_unconfigured_provider_without_credential_is_hidden_from_collection():
    # A provider with no pool entries, no singleton snapshot and no failure is
    # "not configured": the filter must drop it so the footer only shows real accounts.
    def load_pool(provider):
        return _FakePool([], None)  # empty everywhere → no credential at all

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {"gemini": SimpleNamespace(name="Gemini", inference_base_url="https://generativelanguage.googleapis.com")}
            return _fake_credential_module(registry, {"gemini": load_pool("gemini")})
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"gemini": object()}, fetch_account_usage=lambda *a, **k: None)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(plugin_api, "_fetch_account_usage", return_value=None), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    assert "gemini" not in sources
    assert plugin_api.build_quotas_response(sources, now=NOW)["providers"] == []


def test_configured_provider_with_credential_but_failed_fetch_stays_visible_as_nd():
    # A provider with a pool credential whose usage fetch fails (rate-limit/refresh) must
    # stay visible with status n/a, not vanish like an unconfigured provider.
    entry = _pool_entry("id-x", "primary", "token-x", 0)

    def load_pool(provider):
        return _FakePool([entry], entry)

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {"openrouter": SimpleNamespace(name="OpenRouter", inference_base_url="https://openrouter.ai/api")}
            return _fake_credential_module(registry, {"openrouter": load_pool("openrouter")})
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"openrouter": object()}, fetch_account_usage=lambda *a, **k: None)
        raise AssertionError(name)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=_FAKE_PROFILES
    ), patch.object(plugin_api, "_fetch_account_usage", return_value=None), patch.object(
        plugin_api, "_read_deepseek_credential", return_value=(None, None)
    ):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    assert "openrouter" in sources
    provider = _result_provider(plugin_api.build_quotas_response(sources, now=NOW), "openrouter")
    assert provider["status"] == "n/a"
    assert provider["pool_size"] == 1


def test_secret_scope_helpers_degrade_without_agent_package():
    # Outside the Hermes serve process there is no agent.secret_scope module; the helpers
    # must return None without breaking read-only credential snapshots.
    # The Hermes venv used to run these tests ships the real agent package, so force the
    # degradation path by making the agent.secret_scope import fail.
    real_import = builtins.__import__

    def _no_secret_scope(name, *args, **kwargs):
        if name == "agent.secret_scope":
            raise ImportError("agent.secret_scope unavailable (simulated)")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_no_secret_scope):
        scope_token = plugin_api._install_secret_scope(Path("/tmp/not-hermes"))
        assert scope_token is None
        plugin_api._reset_secret_scope(scope_token)  # must not raise


def test_bench_outranks_stale_figures_but_not_a_live_reading():
    future = NOW + 3600
    base = {"account_label": "spent", "active": False, "source": _usage_snapshot(), "exhausted_until": future}

    def render(account):
        source = {"pool_size": 1, "accounts": [account]}
        return plugin_api.build_quotas_response({"anthropic": source}, now=NOW)["providers"][0]["accounts"][0]

    stale = render(dict(base, stale_since=NOW - 600))
    assert stale["status"] == "exhausted" and "stale_since" not in stale
    # Neither held window resets with the bench, so neither row claims a figure.
    assert stale["windows"] == [
        {"label": "5h", "used_percent": None, "reset_at": future, "window_seconds": 18_000},
        {"label": "week", "used_percent": None, "reset_at": future, "window_seconds": 604_800},
    ]

    live = render(base)
    assert live["status"] == "ok" and [w["label"] for w in live["windows"]] == ["5h", "week"]

    before_bench = render(dict(base, read_at=NOW - 60, benched_at=NOW - 30))
    assert before_bench["status"] == "exhausted"
    after_bench = render(dict(base, read_at=NOW - 10, benched_at=NOW - 30))
    assert after_bench["status"] == "ok"
    assert "read_at" not in after_bench and "benched_at" not in after_bench

    stale_after_bench = render(dict(base, read_at=NOW - 10, benched_at=NOW - 30, stale_since=NOW - 10))
    assert stale_after_bench["status"] == "ok" and stale_after_bench["stale_since"] == NOW - 10


def test_read_at_tracks_the_held_reading():
    assert plugin_api._read_at("anthropic", "a") is None
    plugin_api._remember("anthropic:a", _usage_snapshot())
    read_at = plugin_api._read_at("anthropic", "a")
    assert read_at is not None and abs(read_at - plugin_api.time.time()) < 5
    assert plugin_api._snapshot_from_row("anthropic", {"id": "a", "last_status_at": 123.5}).benched_at == 123.5


def test_readonly_connection_reads_a_wal_database_nobody_has_open():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "kanban.db"
        with contextlib.closing(sqlite3.connect(path)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("CREATE TABLE tasks (id TEXT)")
            writer.execute("INSERT INTO tasks VALUES ('t_a')")
            writer.commit()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # The state of a board no process has open: every page is in the main file and there is no
        # -wal/-shm (some SQLite builds keep an empty -wal on close, so drop it as Hermes' does).
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)

        with contextlib.closing(plugin_api._readonly_connection(path)) as reader:
            assert reader.execute("SELECT id FROM tasks").fetchall() == [("t_a",)]
            with pytest.raises(sqlite3.OperationalError):
                reader.execute("INSERT INTO tasks VALUES ('t_b')")
        assert not Path(f"{path}-wal").exists() and not Path(f"{path}-shm").exists()


def _kanban_board(root, columns="id TEXT, title TEXT, assignee TEXT, status TEXT, started_at INTEGER, last_heartbeat_at INTEGER", rows=()):
    with contextlib.closing(sqlite3.connect(root / "kanban.db")) as connection:
        connection.execute(f"CREATE TABLE tasks ({columns})")
        for row in rows:
            connection.execute(f"INSERT INTO tasks VALUES ({', '.join('?' * len(row))})", row)
        connection.commit()


def test_running_tasks_carry_the_heartbeat_only_when_the_board_has_it():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _kanban_board(root, rows=[("t_a", "A", "default", "running", NOW - 60, NOW - 5), ("t_b", "B", "default", "done", NOW, None)])
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert plugin_api._load_running_tasks() == [
                {"id": "t_a", "title": "A", "assignee": "default", "started_at": NOW - 60, "kanban_url": None, "last_heartbeat_at": NOW - 5}
            ]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _kanban_board(root, "id TEXT, title TEXT, assignee TEXT, status TEXT, started_at INTEGER",
                      rows=[("t_a", "A", "default", "running", NOW - 60)])
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert "last_heartbeat_at" not in plugin_api._load_running_tasks()[0]


def _session_store(path, sessions):
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)")
        connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, content TEXT, "
                           "tool_calls TEXT, timestamp REAL, active INTEGER, compacted INTEGER)")
        for session_id, started_at, card_id, tool in sessions:
            connection.execute("INSERT INTO sessions VALUES (?, 'kanban', ?)", (session_id, started_at))
            connection.execute("INSERT INTO messages (session_id, content, tool_calls, timestamp, active, compacted) "
                               "VALUES (?, ?, NULL, ?, 1, 0)", (session_id, f"work kanban task {card_id}", started_at))
            calls = json.dumps([{"function": {"name": tool, "arguments": "{}"}}])
            connection.execute("INSERT INTO messages (session_id, content, tool_calls, timestamp, active, compacted) "
                               "VALUES (?, '', ?, ?, 1, 0)", (session_id, calls, started_at + 1))
        connection.commit()


def test_tool_events_come_from_the_cards_own_session():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _session_store(root / "state.db", [
            ("other", NOW + 5, "t_other", "other_tool"),      # closest start, another card
            ("mine", NOW + 20, "t_mine", "my_tool"),          # the card's own session
            ("retry", NOW + 400, "t_mine", "retry_tool"),     # a later run of the same card
        ])
        task = {"id": "t_mine", "assignee": "default", "started_at": NOW}
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert [e["tool_name"] for e in plugin_api._load_tool_events(task)] == ["my_tool"]
            # No session opens with the card: no activity rather than another card's.
            assert plugin_api._load_tool_events({**task, "id": "t_absent"}) == []


def test_a_card_id_inside_a_longer_id_does_not_claim_that_session():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        # Only the longer card's session exists yet; the shorter id is a prefix of it.
        _session_store(root / "state.db", [("longer", NOW + 5, "t_10", "longer_tool"), ("dashed", NOW + 6, "t_1-b", "dashed_tool")])
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert plugin_api._load_tool_events({"id": "t_1", "assignee": "default", "started_at": NOW}) == []
            assert [e["tool_name"] for e in plugin_api._load_tool_events({"id": "t_10", "assignee": "default", "started_at": NOW})] == ["longer_tool"]


def test_default_assignee_reads_the_root_session_store():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "state.db").touch()
        (root / "profiles" / "named").mkdir(parents=True)
        (root / "profiles" / "named" / "state.db").touch()
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert plugin_api._safe_profile_database("default") == root / "state.db"
            assert plugin_api._safe_profile_database("named") == (root / "profiles" / "named" / "state.db").resolve()
            for unsafe in ("", ".", "..", "../named", "a/b", "missing"):
                assert plugin_api._safe_profile_database(unsafe) is None
        (root / "state.db").unlink()
        with patch.dict(os.environ, {"HERMES_HOME": str(root)}):
            assert plugin_api._safe_profile_database("default") is None


def test_workers_cache_expires_before_the_desktop_poll():
    poll_s = 10  # desktop/plugin.js WORKER_INTERVAL_MS
    assert plugin_api._workers_cache.ttl < poll_s
    assert plugin_api._quotas_cache.ttl == 60

    workers = plugin_api.TTLCache(plugin_api.WORKERS_CACHE_TTL_S)
    workers.set({"count": 1}, now=0.0)
    assert workers.get(now=poll_s) is None

    quotas = plugin_api.TTLCache()
    quotas.set({"providers": []}, now=0.0)
    assert quotas.get(now=poll_s) == {"providers": []}


def _claude_code_module(creds, valid):
    return SimpleNamespace(read_claude_code_credentials=lambda: creds, is_claude_code_token_valid=lambda _: valid)


def test_borrowed_claude_code_row_reads_its_token_read_only():
    row = {"id": "cc", "label": "claude_code", "source": "claude_code", "auth_type": "oauth"}
    creds = {"accessToken": "borrowed-token", "refreshToken": "never-used"}

    def fake_import(name):
        assert name == "agent.anthropic_credentials"
        return _claude_code_module(creds, True)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import):
        snapshot = plugin_api._snapshot_from_row("anthropic", row)
    assert snapshot.access_token == "borrowed-token"
    assert snapshot.refresh_token is None


def test_claude_code_login_is_read_once_per_collection():
    row = {"id": "cc", "label": "claude_code", "source": "claude_code", "auth_type": "oauth"}
    reads = []

    def read_creds():
        reads.append(1)
        return {"accessToken": "borrowed-token"}

    module = SimpleNamespace(read_claude_code_credentials=read_creds, is_claude_code_token_valid=lambda _: True)
    memo = {}
    with patch.object(plugin_api.importlib, "import_module", return_value=module):
        tokens = [plugin_api._snapshot_from_row("anthropic", row, memo).access_token for _ in range(6)]
    assert tokens == ["borrowed-token"] * 6 and len(reads) == 1


def test_cross_profile_collection_shares_one_memo_off_the_event_loop():
    seen = []

    def fake_snapshot_pool(credential_module, provider, home_path, *, own=False, memo=None):
        import threading
        seen.append((id(memo), threading.current_thread() is threading.main_thread()))
        return []

    profiles = [("default", Path("/tmp/a")), ("one", Path("/tmp/b")), ("two", Path("/tmp/c"))]
    with patch.object(plugin_api.importlib, "import_module", return_value=SimpleNamespace()), patch.object(
        plugin_api, "_snapshot_pool_for_profile", fake_snapshot_pool
    ):
        asyncio.run(plugin_api._collect_usage_provider_cross_profile("anthropic", profiles, "Claude"))
    assert len(seen) == 3
    assert len({memo_id for memo_id, _ in seen}) == 1
    assert not any(on_main for _, on_main in seen)


def test_expired_borrowed_claude_code_token_is_skipped_not_refreshed():
    row = {"id": "cc", "label": "claude_code", "source": "claude_code", "auth_type": "oauth"}
    module = _claude_code_module({"accessToken": "expired-token"}, False)
    with patch.object(plugin_api.importlib, "import_module", return_value=module):
        snapshot = plugin_api._snapshot_from_row("anthropic", row)
    assert snapshot.access_token == ""


def test_exhausted_row_reports_hermes_bench_until_its_reset():
    future = int(plugin_api.time.time()) + 3600
    row = {"id": "x", "label": "spent", "access_token": "expired", "last_status": "exhausted",
           "last_error_reset_at": float(future)}
    assert plugin_api._snapshot_from_row("anthropic", row).exhausted_until == future
    past = dict(row, last_error_reset_at=float(future - 7200))
    assert plugin_api._snapshot_from_row("anthropic", past).exhausted_until is None

    source = {"pool_size": 1, "accounts": [{"account_label": "spent", "active": False, "source": None,
                                             "exhausted_until": future, "benched_at": NOW - 86_400}]}
    account = plugin_api.build_quotas_response({"anthropic": source}, now=NOW)["providers"][0]["accounts"][0]
    assert account["status"] == "exhausted"
    # The bench ends far beyond NOW, so the weekly limit was hit; with no reading there is no
    # evidence of a session window, so only the week row is shown.
    assert account["windows"] == [
        {"label": "week", "used_percent": 100.0, "reset_at": future, "window_seconds": 604_800},
    ]


def test_failed_read_falls_back_to_last_good_flagged_stale():
    good = _usage_snapshot()
    assert plugin_api._remember("entry", good) == (good, None)
    result, stale_since = plugin_api._remember("entry", None)
    assert result is good and isinstance(stale_since, int)

    plugin_api._last_good["entry"] = (plugin_api.time.time() - plugin_api.LAST_GOOD_MAX_AGE_S - 1, good)
    assert plugin_api._remember("entry", None) == (None, None)

    source = {"pool_size": 1, "accounts": [{"account_label": "a", "active": True, "source": good,
                                             "stale_since": NOW}]}
    account = plugin_api.build_quotas_response({"anthropic": source}, now=NOW)["providers"][0]["accounts"][0]
    assert account["status"] == "ok" and account["stale_since"] == NOW


def test_each_account_is_read_at_most_once_per_interval_and_backs_off_after_failure():
    snapshot = plugin_api._PoolEntrySnapshot("a", "acct", 0, "manual", "oauth", "t1", None, None, "anthropic")
    calls = []

    def fetch(*args):
        calls.append(args)
        return _usage_snapshot() if len(calls) == 1 else None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        first = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        second = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 1 and second == first == (_usage_snapshot(), None)

        stored_at, value = plugin_api._last_good["anthropic:a"]
        plugin_api._last_good["anthropic:a"] = (stored_at - plugin_api.MIN_REFETCH_S, value)
        failed = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 2 and failed[0] == value and failed[1] is not None
        backoff = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 2 and backoff[0] == value


def test_force_rereads_inside_the_refetch_interval_but_keeps_the_failure_backoff():
    snapshot = plugin_api._PoolEntrySnapshot("a", "acct", 0, "manual", "oauth", "t1", None, None, "anthropic")
    calls = []

    def fetch(*args):
        calls.append(args)
        return _usage_snapshot(len(calls)) if len(calls) < 3 else None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        held = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 1 and held[0] == _usage_snapshot(1)

        forced = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None, force=True))
        assert len(calls) == 2 and forced == (_usage_snapshot(2), None)

        failed = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None, force=True))
        assert len(calls) == 3 and failed[0] == _usage_snapshot(2) and failed[1] is not None
        backoff = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None, force=True))
        assert len(calls) == 3 and backoff[0] == _usage_snapshot(2)
        # A plain read inside the refetch interval must not hide the failure behind fresh-looking figures.
        plain = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 3 and plain[0] == _usage_snapshot(2) and plain[1] is not None


def test_after_the_backoff_a_failed_read_is_retried_inside_the_refetch_interval():
    snapshot = plugin_api._PoolEntrySnapshot("a", "acct", 0, "manual", "oauth", "t1", None, None, "anthropic")
    calls = []

    def fetch(*args):
        calls.append(args)
        return None if len(calls) == 2 else _usage_snapshot(len(calls))

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        failed = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None, force=True))
        assert len(calls) == 2 and failed[1] is not None
        # The backoff ends while the held reading is still inside the refetch interval.
        plugin_api._last_failure["anthropic:a"] -= plugin_api.FAILURE_BACKOFF_S + 1
        stored_at, value = plugin_api._last_good["anthropic:a"]
        plugin_api._last_good["anthropic:a"] = (stored_at - plugin_api.FAILURE_BACKOFF_S - 2, value)
        retried = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        assert len(calls) == 3 and retried == (_usage_snapshot(3), None)


def test_quotas_route_force_skips_the_payload_cache_and_reaches_the_collector():
    received = []

    async def collect(force=False):
        received.append(force)
        return {}

    plugin_api._quotas_cache.clear()
    with patch.object(plugin_api, "_collect_quota_sources", side_effect=collect):
        asyncio.run(plugin_api.get_quotas(fresh=0, force=0))
        asyncio.run(plugin_api.get_quotas(fresh=0, force=0))  # served from the payload cache
        asyncio.run(plugin_api.get_quotas(fresh=0, force=1))
        asyncio.run(plugin_api.get_quotas(fresh=1, force=0))
    plugin_api._quotas_cache.clear()

    assert received == [False, True, False]


def test_benched_account_with_expired_token_is_not_called():
    future = int(plugin_api.time.time()) + 3600
    expired_ms = (int(plugin_api.time.time()) - 60) * 1000
    valid_ms = (int(plugin_api.time.time()) + 3600) * 1000
    spent = plugin_api._PoolEntrySnapshot("a", "spent", 0, "manual", "oauth", "t1", None, expired_ms, "anthropic", future)
    live = plugin_api._PoolEntrySnapshot("b", "spent-live", 1, "manual", "oauth", "t2", None, valid_ms, "anthropic", future)
    calls = []

    def fetch(*args):
        calls.append(args)
        return _usage_snapshot()

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        assert asyncio.run(plugin_api._snapshot_fetch("anthropic", spent, None)) == (None, None)
        assert asyncio.run(plugin_api._snapshot_fetch("anthropic", live, None))[0] == _usage_snapshot()
    assert [call[1] for call in calls] == ["t2"]


def test_dead_account_is_not_called():
    row = {"id": "d", "label": "revoked", "access_token": "t", "last_status": "dead"}
    snapshot = plugin_api._snapshot_from_row("anthropic", row)
    assert snapshot.dead is True
    with patch.object(plugin_api, "_fetch_account_usage", side_effect=AssertionError("called")):
        assert asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None)) == (None, None)


def test_active_account_is_first_one_not_exhausted():
    future = int(plugin_api.time.time()) + 3600
    snapshots = [
        plugin_api._PoolEntrySnapshot("a", "spent", 0, "manual", "oauth", "t1", None, None, "anthropic", future),
        plugin_api._PoolEntrySnapshot("b", "live", 1, "manual", "oauth", "t2", None, None, "anthropic", None),
    ]
    with patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots("anthropic", snapshots, "Claude", {}, active=True))
    assert [account["active"] for account in envelope["accounts"]] == [False, True]

    dead_first = [plugin_api._PoolEntrySnapshot("d", "revoked", 0, "manual", "oauth", "t0", None, None, "anthropic", None, True)] + snapshots
    with patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots("anthropic", dead_first, "Claude", {}, active=True))
    assert [account["active"] for account in envelope["accounts"]] == [False, False, True]


# Captured before the autouse fixture stubs them out.
_REAL_FETCH_ANTHROPIC_EMAIL = plugin_api._fetch_anthropic_email
_REAL_CLAUDE_CODE_EMAIL = plugin_api._claude_code_email


def _oauth_snapshot(entry_id="a", token="t1", source="manual", dead=False):
    return plugin_api._PoolEntrySnapshot(entry_id, "acct", 0, source, "oauth", token, None, None, "anthropic", None, dead)


def test_anthropic_email_is_read_from_the_oauth_profile_without_leaking_the_token():
    # Field names from a live GET /api/oauth/profile response (account.email).
    body = {"account": {"email": "person@example.com", "uuid": "u"}, "organization": {"organization_type": "claude_max"}}
    response = SimpleNamespace(read=lambda: json.dumps(body).encode("utf-8"))
    seen = []

    @contextlib.contextmanager
    def fake_urlopen(request, timeout):
        seen.append((request.full_url, request.get_method(), request.get_header("Authorization"), timeout))
        yield response

    with patch.object(plugin_api.urllib.request, "urlopen", side_effect=fake_urlopen):
        assert _REAL_FETCH_ANTHROPIC_EMAIL(CANARY) == "person@example.com"
    assert seen == [(plugin_api.ANTHROPIC_PROFILE_URL, "GET", f"Bearer {CANARY}", plugin_api.TIMEOUT_S)]

    for malformed in ({}, {"account": None}, {"account": {"email": 3}}, []):
        response = SimpleNamespace(read=lambda body=malformed: json.dumps(body).encode("utf-8"))
        with patch.object(plugin_api.urllib.request, "urlopen", side_effect=lambda r, timeout: contextlib.nullcontext(response)):
            assert _REAL_FETCH_ANTHROPIC_EMAIL("t") is None


def test_claude_code_email_reads_its_config_and_honours_claude_config_dir():
    with tempfile.TemporaryDirectory() as directory:
        home, override = Path(directory) / "home", Path(directory) / "override"
        home.mkdir()
        override.mkdir()
        # Field names from a real ~/.claude.json (oauthAccount.emailAddress).
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "home@example.com"}}), encoding="utf-8")
        (override / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "dir@example.com"}}), encoding="utf-8")
        with patch.object(plugin_api.Path, "home", return_value=home):
            with patch.dict(os.environ, {}, clear=True):
                assert _REAL_CLAUDE_CODE_EMAIL() == "home@example.com"
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(override)}, clear=True):
                assert _REAL_CLAUDE_CODE_EMAIL() == "dir@example.com"
            (home / ".claude.json").write_text("{not json", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                assert _REAL_CLAUDE_CODE_EMAIL() is None
        with patch.object(plugin_api.Path, "home", return_value=Path(directory) / "missing"), patch.dict(os.environ, {}, clear=True):
            assert _REAL_CLAUDE_CODE_EMAIL() is None


def test_account_email_is_cached_per_entry_and_backs_off_after_a_failure():
    snapshot = _oauth_snapshot()
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value="person@example.com") as fetch:
        assert asyncio.run(plugin_api._account_email("anthropic", snapshot)) == "person@example.com"
        assert asyncio.run(plugin_api._account_email("anthropic", snapshot)) == "person@example.com"
    assert fetch.call_count == 1

    # Past the TTL a failed re-read keeps the known email and is not retried inside the backoff.
    held = plugin_api._emails["anthropic:a"]
    plugin_api._emails["anthropic:a"] = dataclasses.replace(held, read_at=held.read_at - plugin_api.EMAIL_TTL_S)
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value=None) as fetch:
        assert asyncio.run(plugin_api._account_email("anthropic", snapshot)) == "person@example.com"
        assert asyncio.run(plugin_api._account_email("anthropic", snapshot)) == "person@example.com"
    assert fetch.call_count == 1

    # An entry never read successfully reports None, also inside its backoff.
    other = _oauth_snapshot("b", "t2")
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=RuntimeError(CANARY)) as fetch:
        assert asyncio.run(plugin_api._account_email("anthropic", other)) is None
        assert asyncio.run(plugin_api._account_email("anthropic", other)) is None
    assert fetch.call_count == 1


def _store(path, key, read_at, email, fingerprint=None):
    plugin_api._store_email(path, key, plugin_api._StoredEmail(read_at, email, fingerprint))


def test_account_email_survives_a_restart_through_the_owner_only_store():
    store = plugin_api._email_store_path()
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value="person@example.com"):
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot())) == "person@example.com"
    assert store.stat().st_mode & 0o777 == 0o600
    assert json.loads(store.read_text(encoding="utf-8"))["anthropic:a"]["email"] == "person@example.com"
    assert sorted(p.name for p in store.parent.iterdir()) == sorted([store.name, f".{store.name}.lock"])  # no temp file left

    # A restart empties memory; the stored email is served without a network call.
    plugin_api._emails.clear()
    plugin_api._emails_loaded = False
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=AssertionError("called")):
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot())) == "person@example.com"


def test_concurrent_account_reads_all_land_in_the_store():
    snapshots = [_oauth_snapshot(f"e{i}", f"t{i}") for i in range(8)]

    def fetch(token):
        time.sleep(0.01 * (8 - int(token[1:])))  # finish in reverse order, as live reads do
        return f"{token}@example.com"

    async def resolve_all():
        return await asyncio.gather(*(plugin_api._account_email("anthropic", s) for s in snapshots))

    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=fetch):
        asyncio.run(resolve_all())
    stored = plugin_api._read_stored_emails(plugin_api._email_store_path())
    assert {key: entry.email for key, entry in stored.items()} == {f"anthropic:e{i}": f"t{i}@example.com" for i in range(8)}

    # After a restart every concurrent first read is served from the store, not only the first.
    plugin_api._emails.clear()
    plugin_api._emails_loaded = False
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=AssertionError("called")):
        assert asyncio.run(resolve_all()) == [f"t{i}@example.com" for i in range(8)]


def test_dead_and_tokenless_rows_keep_their_stored_email_without_a_profile_call():
    store = plugin_api._email_store_path()
    _store(store, "anthropic:a", 0.0, "dead@example.com")
    _store(store, "anthropic:b", 0.0, "bare@example.com")
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=AssertionError("called")):
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(dead=True))) == "dead@example.com"
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot("b", token=""))) == "bare@example.com"


def test_an_unchanged_email_reread_persists_its_new_read_time():
    store = plugin_api._email_store_path()
    expired = time.time() - plugin_api.EMAIL_TTL_S - 1
    _store(store, "anthropic:a", expired, "person@example.com", fingerprint=plugin_api._token_fingerprint("t1"))
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value="person@example.com") as fetch:
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot())) == "person@example.com"
    assert fetch.call_count == 1
    read_at = plugin_api._read_stored_emails(store)["anthropic:a"].read_at
    assert time.time() - read_at < 5


def test_benched_account_with_an_expired_token_keeps_its_stored_email_without_a_profile_call():
    store = plugin_api._email_store_path()
    now = time.time()
    _store(store, "anthropic:a", now - plugin_api.EMAIL_TTL_S - 1, "person@example.com")
    benched = plugin_api._PoolEntrySnapshot(
        "a", "acct", 0, "manual", "oauth", "t1", None, int((now - 60) * 1000), "anthropic",
        exhausted_until=int(now + 3600))
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=AssertionError("called")):
        assert asyncio.run(plugin_api._account_email("anthropic", benched)) == "person@example.com"
    assert "anthropic:a" not in plugin_api._email_failures


def test_a_new_token_on_the_same_entry_rereads_the_email():
    # A seeded singleton entry keeps its id when its source signs in to another account.
    store = plugin_api._email_store_path()
    _store(store, "anthropic:a", time.time(), "old@example.com", fingerprint=plugin_api._token_fingerprint("t1"))
    with patch.object(plugin_api, "_fetch_anthropic_email", return_value="new@example.com") as fetch:
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(token="t2"))) == "new@example.com"
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(token="t2"))) == "new@example.com"
    assert fetch.call_count == 1
    assert plugin_api._read_stored_emails(store)["anthropic:a"].email == "new@example.com"


def test_store_writes_merge_with_what_another_backend_stored():
    store = plugin_api._email_store_path()
    _store(store, "anthropic:a", 100.0, "a@example.com")
    # Another backend process, holding nothing about "a", stores "b".
    _store(store, "anthropic:b", 50.0, "b@example.com")
    # An older read of "a" from a lagging process does not replace the newer one.
    _store(store, "anthropic:a", 10.0, "stale@example.com")
    stored = plugin_api._read_stored_emails(store)
    assert {key: entry.email for key, entry in stored.items()} == {"anthropic:a": "a@example.com", "anthropic:b": "b@example.com"}


def _collect_with_pool(entry_ids, fail=False):
    def fake_snapshot_pool(credential_module, provider, home_path, *, own=False, memo=None):
        if fail:
            raise OSError("unreadable auth.json")
        return [_oauth_snapshot(entry_id, f"tok-{entry_id}") for entry_id in entry_ids]

    with patch.object(plugin_api.importlib, "import_module", return_value=SimpleNamespace()), \
            patch.object(plugin_api, "_snapshot_pool_for_profile", fake_snapshot_pool), \
            patch.object(plugin_api, "_fetch_account_usage", return_value=None):
        asyncio.run(plugin_api._collect_usage_provider_cross_profile("anthropic", [("default", Path("/tmp/a"))], "Claude"))


def test_removed_pool_entries_lose_their_stored_email_unless_a_pool_read_failed():
    store = plugin_api._email_store_path()
    for key in ("anthropic:a", "anthropic:gone", "openai-codex:x"):
        _store(store, key, time.time(), f"{key}@example.com")
    _collect_with_pool(["a"], fail=True)
    assert set(plugin_api._read_stored_emails(store)) == {"anthropic:a", "anthropic:gone", "openai-codex:x"}
    _collect_with_pool(["a"])
    assert set(plugin_api._read_stored_emails(store)) == {"anthropic:a", "openai-codex:x"}
    assert "anthropic:gone" not in plugin_api._emails


def test_email_store_reads_missing_or_malformed_files_as_empty(tmp_path):
    path = tmp_path / "emails.json"
    assert plugin_api._read_stored_emails(path) == {}
    for body in ("{not json", "[]", json.dumps({"k": "v"}), json.dumps({"k": {"email": 3, "read_at": 1}})):
        path.write_text(body, encoding="utf-8")
        assert plugin_api._read_stored_emails(path) == {}
    path.write_text(json.dumps({"k": {"email": "e@example.com", "read_at": 5}, "bad": None}), encoding="utf-8")
    assert plugin_api._read_stored_emails(path) == {"k": plugin_api._StoredEmail(5.0, "e@example.com", None)}


def test_account_email_skips_other_providers_dead_and_tokenless_rows_and_reads_claude_code_locally():
    with patch.object(plugin_api, "_fetch_anthropic_email", side_effect=AssertionError("called")):
        assert asyncio.run(plugin_api._account_email("openai-codex", _oauth_snapshot())) is None
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(dead=True))) is None
        assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(token=""))) is None
        with patch.object(plugin_api, "_claude_code_email", return_value="cc@example.com"):
            assert asyncio.run(plugin_api._account_email("anthropic", _oauth_snapshot(source="claude_code"))) == "cc@example.com"


def test_collected_accounts_carry_their_email_into_the_quotas_payload():
    snapshots = [_oauth_snapshot("a", "t1"), _oauth_snapshot("b", "t2")]
    emails = {"t1": "one@example.com", "t2": None}
    with patch.object(plugin_api, "_fetch_account_usage", return_value=_usage_snapshot()), \
            patch.object(plugin_api, "_fetch_anthropic_email", side_effect=lambda token: emails[token]):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots("anthropic", snapshots, "Claude", {}, active=True))
    claude = _result_provider(plugin_api.build_quotas_response({"anthropic": envelope}, now=NOW), "claude")
    assert [account.get("account_email") for account in claude["accounts"]] == ["one@example.com", None]
    assert "t1" not in json.dumps(claude) and "t2" not in json.dumps(claude)


def _forget_process_memory():
    """What a restart or a second backend process starts with: nothing held in memory."""
    plugin_api._last_good.clear()
    plugin_api._last_failure.clear()
    plugin_api._held_token.clear()


def test_a_held_reading_survives_a_restart_and_is_served_stale_after_a_failed_read():
    snapshot = plugin_api._PoolEntrySnapshot("a", "acct", 0, "manual", "oauth", "t1", None, None, "anthropic")
    calls = []

    def fetch(*args):
        calls.append(args)
        return _usage_snapshot(40) if len(calls) == 1 else None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        _forget_process_memory()
        plugin_api._merge_stored_usage()
        stored_at, _ = plugin_api._last_good["anthropic:a"]
        plugin_api._last_good["anthropic:a"] = (stored_at - plugin_api.MIN_REFETCH_S, plugin_api._last_good["anthropic:a"][1])
        held, stale_since = asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))

    assert len(calls) == 2
    assert stale_since is not None
    source = {"pool_size": 1, "accounts": [{"account_label": "a", "active": True, "source": held, "stale_since": stale_since}]}
    account = plugin_api.build_quotas_response({"anthropic": source}, now=NOW)["providers"][0]["accounts"][0]
    assert account["status"] == "ok" and account["stale_since"] == stale_since
    assert [window["used_percent"] for window in account["windows"]] == [40.0, 50.0]


def test_a_failure_backoff_is_shared_through_the_store():
    snapshot = plugin_api._PoolEntrySnapshot("a", "acct", 0, "manual", "oauth", "t1", None, None, "anthropic")
    calls = []

    def fetch(*args):
        calls.append(args)
        return None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None))
        _forget_process_memory()
        plugin_api._merge_stored_usage()
        asyncio.run(plugin_api._snapshot_fetch("anthropic", snapshot, None, force=True))

    assert len(calls) == 1


def test_usage_store_drops_old_and_malformed_entries(tmp_path):
    path = tmp_path / "usage.json"
    old = time.time() - plugin_api.LAST_GOOD_MAX_AGE_S - 60
    path.write_text(json.dumps({
        "anthropic:old": {"read_at": old, "reading": {"plan": None, "windows": [{"label": "x", "used_percent": 1, "reset_at": None}]}},
        "anthropic:bad": "not an object",
        "anthropic:empty": {"read_at": time.time(), "reading": {"windows": []}},
    }))
    assert set(plugin_api._read_stored_usage(path)) == {"anthropic:old"}
    plugin_api._store_usage(path, "anthropic:new", failed_at=time.time())
    assert set(plugin_api._read_stored_usage(path)) == {"anthropic:new"}
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    path.write_text("{not json")
    assert plugin_api._read_stored_usage(path) == {}


def test_a_held_reading_and_backoff_do_not_carry_over_to_another_login_on_the_same_entry():
    first = plugin_api._PoolEntrySnapshot("a", "acct", 0, "claude_code", "oauth", "token-old", None, None, "anthropic")
    second = dataclasses.replace(first, access_token="token-new")
    calls = []

    def fetch(provider, token, use_pool):
        calls.append(token)
        return _usage_snapshot(99) if token == "token-old" else None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch):
        asyncio.run(plugin_api._snapshot_fetch("anthropic", first, None))
        plugin_api._last_failure["anthropic:a"] = time.time()  # the old login is also in backoff
        plugin_api._store_usage(plugin_api._usage_store_path(), "anthropic:a", failed_at=time.time(),
                                fingerprint=plugin_api._token_fingerprint("token-old"))
        _forget_process_memory()
        plugin_api._merge_stored_usage()
        result = asyncio.run(plugin_api._snapshot_fetch("anthropic", second, None))

    # The new login is called despite the old login's backoff, and its failure shows nothing held.
    assert calls == ["token-old", "token-new"]
    assert result == (None, None)
    stored = plugin_api._read_stored_usage(plugin_api._usage_store_path())["anthropic:a"]
    assert stored["reading"] is None and stored["fingerprint"] == plugin_api._token_fingerprint("token-new")


def test_an_email_held_from_an_earlier_token_does_not_merge_rows():
    # Entry "relogged" signed in to another account; its profile re-read failed, so the label still
    # carries the email stored for the old token, which is entry "other"'s account.
    stored = plugin_api._StoredEmail(time.time(), "old@example.com", plugin_api._token_fingerprint("token-before"))
    plugin_api._emails["anthropic:relogged"] = stored
    plugin_api._emails["anthropic:other"] = plugin_api._StoredEmail(
        time.time(), "old@example.com", plugin_api._token_fingerprint("token-other"))
    relogged = plugin_api._PoolEntrySnapshot("relogged", "a", 0, "manual", "oauth", "token-after", None, None, "anthropic")
    other = plugin_api._PoolEntrySnapshot("other", "b", 1, "manual", "oauth", "token-other", None, None, "anthropic")

    assert not plugin_api._email_matches_token("anthropic", relogged, "old@example.com")
    assert plugin_api._email_matches_token("anthropic", other, "old@example.com")
    borrowed = dataclasses.replace(relogged, source="claude_code")
    assert plugin_api._email_matches_token("anthropic", borrowed, "cc@example.com")

    async def account_email(provider, snapshot):
        return "old@example.com"

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=lambda p, token, u: _usage_snapshot(85 if token == "token-after" else 10)), \
            patch.object(plugin_api, "_account_email", side_effect=account_email):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots("anthropic", [relogged, other], None, {}, active=True))
    accounts = {account["entry_id"]: account for account in envelope["accounts"]}
    order = plugin_api._merge_same_account(list(accounts), accounts, {key: account["active"] for key, account in accounts.items()})
    assert order == ["relogged", "other"]


def _merge(rows):
    order = [row["entry_id"] for row in rows]
    accounts = {row["entry_id"]: {"account_email": "same@example.com", "identity_email": "same@example.com", **row}
                for row in rows}
    active = {entry_id: False for entry_id in order}
    merged = plugin_api._merge_same_account(order, accounts, active)
    assert len(merged) == 1
    return accounts[merged[0]]


def test_merging_keeps_the_newest_reading_of_equal_rank():
    for rows in (
        [{"entry_id": "old", "source": _usage_snapshot(10), "read_at": NOW - 3500},
         {"entry_id": "new", "source": _usage_snapshot(95), "read_at": NOW - 200}],
        [{"entry_id": "new", "source": _usage_snapshot(95), "read_at": NOW - 200},
         {"entry_id": "old", "source": _usage_snapshot(10), "read_at": NOW - 3500}],
    ):
        assert _merge(rows)["entry_id"] == "new"


def test_merging_keeps_an_older_usage_api_reading_over_newer_headers():
    api = {"entry_id": "api", "source": _usage_snapshot(10), "read_at": NOW - 600}
    headers = {"entry_id": "headers", "source": _usage_snapshot(95), "read_at": NOW - 120,
               "reading_origin": "response_headers"}
    empty = {"entry_id": "empty", "source": None}
    for rows in ([api, headers, empty], [empty, headers, api]):
        assert _merge(rows)["entry_id"] == "api"
    # With no API reading, recorded headers still beat an entry that has nothing.
    assert _merge([empty, headers])["entry_id"] == "headers"


def test_merging_keeps_a_newer_bench_from_another_entry():
    until = NOW + 2 * 86_400
    row = _merge([
        {"entry_id": "read", "source": _usage_snapshot(10), "stale_since": NOW - 3600, "read_at": NOW - 3600},
        {"entry_id": "benched", "source": None, "exhausted_until": until, "benched_at": NOW - 600},
    ])
    assert row["entry_id"] == "read" and row["exhausted_until"] == until and row["benched_at"] == NOW - 600
    account = plugin_api.build_quotas_response({"anthropic": {"pool_size": 2, "accounts": [row]}}, now=NOW)["providers"][0]["accounts"][0]
    assert account["status"] == "exhausted" and account["estimated"] is True

    # A reading taken after the bench still wins over it.
    later = _merge([
        {"entry_id": "read", "source": _usage_snapshot(10), "read_at": NOW - 60},
        {"entry_id": "benched", "source": None, "exhausted_until": until, "benched_at": NOW - 600},
    ])
    account = plugin_api.build_quotas_response({"anthropic": {"pool_size": 2, "accounts": [later]}}, now=NOW)["providers"][0]["accounts"][0]
    assert account["status"] == "ok" and "estimated" not in account


def test_pool_entries_signed_in_to_one_account_show_as_one_row():
    root = Path("/tmp/hermes-root")
    entries = [_pool_entry("id-a", "first", "token-a", 0), _pool_entry("id-b", "second", "token-b", 1),
               _pool_entry("id-c", "other", "token-c", 2)]
    emails = {"id-a": "Same@example.com", "id-b": "same@example.com", "id-c": "other@example.com"}

    def fake_import(name):
        if name == "agent.credential_pool":
            registry = {"anthropic": SimpleNamespace(name="Anthropic", inference_base_url="https://api.anthropic.com")}
            return _fake_credential_module(registry, {"anthropic": _FakePool(entries, entries[0])})
        if name == "agent.account_usage":
            return SimpleNamespace(_USAGE_FETCHERS={"anthropic": object()}, fetch_account_usage=lambda *a, **k: None)
        raise AssertionError(name)

    tokens = {"id-a": "token-a", "id-b": "token-b", "id-c": "token-c"}
    for entry_id, email in emails.items():
        # Read with each entry's current token, so the email may serve as the merge key.
        plugin_api._emails[f"anthropic:{entry_id}"] = plugin_api._StoredEmail(
            time.time(), email, plugin_api._token_fingerprint(tokens[entry_id]))

    async def account_email(provider, snapshot):
        return emails[snapshot.entry_id]

    def fetch(provider, token, use_pool):
        return None if token == "token-a" else _usage_snapshot(30)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import), patch.object(
        plugin_api, "_enumerate_profiles", return_value=[("default", root)]
    ), patch.object(plugin_api, "_fetch_account_usage", side_effect=fetch), patch.object(
        plugin_api, "_account_email", side_effect=account_email
    ), patch.object(plugin_api, "_read_deepseek_credential", return_value=(None, None)):
        sources = asyncio.run(plugin_api._collect_quota_sources())

    claude = _result_provider(plugin_api.build_quotas_response(sources, now=NOW), "claude")
    rows = [(a["account_email"], a["account_label"], a["active"], a.get("pool_entries")) for a in claude["accounts"]]
    # The readable entry is kept, it is active because its twin is, and the row says it stands for two.
    assert rows == [("same@example.com", "second", True, 2), ("other@example.com", "other", False, None)]
    assert claude["status"] == "ok" and claude["account_label"] == "second"
    assert claude["pool_size"] == 3  # pool entries, not rows
    assert "identity_email" not in json.dumps(claude)


# A Hermes header record as written for a 200 on an inference-only OAuth token: 7d window only.
def _header_record_for(token, utilization=0.48, captured_at=NOW - 120):
    return {
        "captured_at": captured_at, "status_code": 200, "token_fingerprint": plugin_api._secret_fingerprint(token),
        "fields": {"status": "allowed", "representative_claim": "seven_day"},
        "windows": {"7d": {"utilization": utilization, "reset": NOW + 86_400, "status": "allowed",
                           "captured_at": captured_at}},
    }


def test_secret_fingerprint_matches_the_form_hermes_writes():
    # sha256("canary-value-must-not-appear")[:16], the digest Hermes stores beside a record.
    import hashlib

    expected = "sha256:" + hashlib.sha256(CANARY.encode("utf-8")).hexdigest()[:16]
    assert plugin_api._secret_fingerprint(CANARY) == expected


def test_unreadable_usage_api_falls_back_to_recorded_headers():
    snapshots = [_oauth_snapshot("a", "token-a"), _oauth_snapshot("b", "token-b")]
    records = {"a": _header_record_for("token-a"), "b": _header_record_for("token-b")}

    def usage(provider, api_key=None, use_pool=True):
        return _usage_snapshot() if api_key == "token-b" else None

    with patch.object(plugin_api, "_fetch_account_usage", side_effect=usage):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots(
            "anthropic", snapshots, "Claude", {}, active=True, header_records=records))
    by_id = {account["entry_id"]: account for account in envelope["accounts"]}
    assert by_id["a"]["reading_origin"] == "response_headers" and by_id["a"]["read_at"] == NOW - 120
    assert by_id["a"]["source"]["windows"] == [{"label": "seven_day", "used_percent": 48.0, "reset_at": NOW + 86_400}]
    # The usage API answered for b: its figures win over the recorded headers.
    assert "reading_origin" not in by_id["b"] and by_id["b"]["source"] == _usage_snapshot()

    claude = _result_provider(plugin_api.build_quotas_response({"anthropic": envelope}, now=NOW), "claude")
    row = claude["accounts"][0]
    assert row["status"] == "ok" and row["reading_origin"] == "response_headers" and row["reading_at"] == NOW - 120
    assert [(w["label"], w["used_percent"]) for w in row["windows"]] == [("week", 48.0)]
    assert "token-a" not in json.dumps(claude) and "sha256:" not in json.dumps(claude)


def test_a_header_record_from_another_token_is_not_shown():
    snapshots = [_oauth_snapshot("a", "token-now")]
    with patch.object(plugin_api, "_fetch_account_usage", return_value=None):
        envelope = asyncio.run(plugin_api._collect_usage_from_snapshots(
            "anthropic", snapshots, "Claude", {}, header_records={"a": _header_record_for("token-before")}))
    account = envelope["accounts"][0]
    assert account["source"] is None and "reading_origin" not in account


def test_a_header_record_not_tied_to_the_current_token_is_not_shown():
    record = _header_record_for("token-a")
    unfingerprinted = {k: v for k, v in record.items() if k != "token_fingerprint"}
    for snapshot, header in ((_oauth_snapshot("a", ""), record), (_oauth_snapshot("a", "token-a"), unfingerprinted)):
        with patch.object(plugin_api, "_fetch_account_usage", return_value=None):
            envelope = asyncio.run(plugin_api._collect_usage_from_snapshots(
                "anthropic", [snapshot], "Claude", {}, header_records={"a": header}))
        assert envelope["accounts"][0]["source"] is None


def test_a_later_profiles_reading_for_another_login_is_not_adopted(tmp_path):
    def records(home):
        return {"a": _header_record_for("token-b")} if home.name == "alpha" else {}

    def snapshots(_module, _provider, home, **_):
        return [_oauth_snapshot("a", "token-b" if home.name == "alpha" else "token-a")]

    profiles = [("default", tmp_path / "default"), ("alpha", tmp_path / "alpha")]
    with patch.object(plugin_api, "_snapshot_pool_for_profile", side_effect=snapshots), \
            patch.object(plugin_api, "_read_header_records", side_effect=records), \
            patch.object(plugin_api, "_fetch_account_usage", return_value=None):
        source = asyncio.run(plugin_api._collect_usage_provider_cross_profile("anthropic", profiles, "Claude"))
    assert source is not None
    row = source["accounts"][0]
    assert row["source"] is None and "reading_origin" not in row
    # The merge key stays in the backend.
    assert "sha256:" not in json.dumps(plugin_api.build_quotas_response({"anthropic": source}, now=NOW))


def test_a_held_usage_reading_still_wins_over_recorded_headers():
    snapshot = _oauth_snapshot("a", "token-a")
    plugin_api._last_good["anthropic:a"] = (plugin_api.time.time() - 600, _usage_snapshot())
    plugin_api._last_failure["anthropic:a"] = plugin_api.time.time()
    envelope = asyncio.run(plugin_api._collect_usage_from_snapshots(
        "anthropic", [snapshot], "Claude", {}, header_records={"a": _header_record_for("token-a")}))
    account = envelope["accounts"][0]
    assert account["source"] == _usage_snapshot() and account["stale_since"] is not None
    assert "reading_origin" not in account


def test_header_records_come_from_each_profiles_own_home_and_only_for_anthropic(tmp_path):
    seen = []

    def records(home):
        seen.append(home)
        return {"a": _header_record_for("token-a")}

    snapshots = [_oauth_snapshot("a", "token-a")]
    profiles = [("default", tmp_path / "root"), ("alpha", tmp_path / "root" / "profiles" / "alpha")]
    with patch.object(plugin_api, "_snapshot_pool_for_profile", side_effect=lambda *a, **k: snapshots), \
            patch.object(plugin_api, "_read_header_records", side_effect=records), \
            patch.object(plugin_api, "_fetch_account_usage", return_value=None):
        source = asyncio.run(plugin_api._collect_usage_provider_cross_profile("anthropic", profiles, "Claude"))
        assert source is not None and source["accounts"][0]["reading_origin"] == "response_headers"
        assert seen == [home for _, home in profiles]
        seen.clear()
        asyncio.run(plugin_api._collect_usage_provider_cross_profile("openai-codex", profiles, "Codex"))
    assert seen == []


def test_a_header_record_only_a_later_profile_has_still_shows(tmp_path):
    def records(home):
        return {"a": _header_record_for("token-a")} if home.name == "alpha" else {}

    snapshots = [_oauth_snapshot("a", "token-a")]
    for names in (("default", "alpha"), ("alpha", "default")):
        profiles = [(name, tmp_path / name) for name in names]
        with patch.object(plugin_api, "_snapshot_pool_for_profile", side_effect=lambda *a, **k: snapshots), \
                patch.object(plugin_api, "_read_header_records", side_effect=records), \
                patch.object(plugin_api, "_fetch_account_usage", return_value=None):
            source = asyncio.run(plugin_api._collect_usage_provider_cross_profile("anthropic", profiles, "Claude"))
        assert source is not None
        row = source["accounts"][0]
        assert row["reading_origin"] == "response_headers" and row["profile"] == names[0]


def test_read_header_records_uses_hermes_reader_and_degrades_without_it(tmp_path):
    calls = []
    module = SimpleNamespace(
        record_path=lambda home: calls.append(home) or home / "record.json",
        read_record=lambda path: {"a": {"windows": {}}} if path == tmp_path / "record.json" else {},
    )
    real_import = plugin_api.importlib.import_module

    def fake_import(name, *args):
        return module if name == "agent.anthropic_unified_usage" else real_import(name, *args)

    with patch.object(plugin_api.importlib, "import_module", side_effect=fake_import):
        assert plugin_api._read_header_records(tmp_path) == {"a": {"windows": {}}}
    assert calls == [tmp_path]

    def missing(name, *args):
        if name == "agent.anthropic_unified_usage":
            raise ModuleNotFoundError(name)
        return real_import(name, *args)

    with patch.object(plugin_api.importlib, "import_module", side_effect=missing):
        assert plugin_api._read_header_records(tmp_path) == {}


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for name, value in globals().items():
        if name.startswith("test_") and callable(value):
            suite.addTest(unittest.FunctionTestCase(value, description=name))
    return suite
