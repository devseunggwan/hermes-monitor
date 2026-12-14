import asyncio
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

from dashboard import plugin_api
from dashboard.pool_sync import StatusRun, build_pool_sync_response


NOW = 1_700_000_000
CANARY = "canary-value-must-not-appear"


def account(index, *, local=True):
    """One ``accounts`` row with the keys ``claude-pool-sync status --json`` prints; every value is fake."""
    row = {
        "account": f"{CANARY}-{index}",
        "match": "organization",
        "plan": "unchanged",
        "reason": CANARY,
        "conflict": False,
        "ledger": {"cooled": False, "cooled_until": None, "utilization": 0, "utilization_resets_at": None},
    }
    row["local"] = (
        {"id": CANARY, "label": CANARY, "source": CANARY, "last_status": "ok", "reset_at": None} if local else None
    )
    return row


def status_json(accounts):
    return json.dumps({
        "read_at": "2026-01-01T00:00:00Z",
        "accounts": accounts,
        "local_only": [],
        "duplicates": [],
        "unidentified": [],
        "shared_token_rows": [],
        "ledger_error": None,
    })


def ok(shared, local):
    return {"generated_at": NOW, "state": "ok", "shared": shared, "local": local, "error": None}


def error(message):
    return {"generated_at": NOW, "state": "error", "shared": None, "local": None, "error": message}


def test_counts_shared_accounts_and_those_the_local_pool_holds():
    stdout = status_json([account(1), account(2), account(3, local=False)])
    assert build_pool_sync_response(StatusRun(stdout=stdout), now=NOW) == ok(3, 2)


def test_every_shared_account_held_locally():
    stdout = status_json([account(i) for i in range(12)])
    assert build_pool_sync_response(StatusRun(stdout=stdout), now=NOW) == ok(12, 12)


def test_empty_shared_pool_reads_zero_of_zero():
    assert build_pool_sync_response(StatusRun(stdout=status_json([])), now=NOW) == ok(0, 0)


def test_malformed_rows_are_not_counted():
    rows = [account(1), "not a row", {"local": {}}, {"account": 7, "local": {}}, {**account(2), "local": "yes"}]
    assert build_pool_sync_response(StatusRun(stdout=status_json(rows)), now=NOW) == ok(2, 1)


def test_payload_carries_no_account_value():
    stdout = status_json([account(1), account(2, local=False)])
    assert CANARY not in json.dumps(build_pool_sync_response(StatusRun(stdout=stdout), now=NOW))


def test_error_branches_use_fixed_phrases():
    cases = [
        (StatusRun(failure="claude-pool-sync not found"), "claude-pool-sync not found"),
        (StatusRun(returncode=2, stdout=""), "could not read the shared or local pool"),
        (StatusRun(returncode=1, stdout=status_json([account(1)])), "exited 1"),
        (StatusRun(stdout="not json"), "printed no JSON object"),
        (StatusRun(stdout="[1, 2]"), "printed no JSON object"),
        (StatusRun(stdout=json.dumps({"accounts": "x"})), "reported no account list"),
        (StatusRun(stdout=json.dumps({"read_at": "x"})), "reported no account list"),
    ]
    for run, message in cases:
        assert build_pool_sync_response(run, now=NOW) == error(message), run


# -- adapter: runs a real executable standing in for the CLI ------------------------------------


def _fake_cli(folder: Path, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / plugin_api.POOL_SYNC_COMMAND
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _isolated(tmp_path: Path):
    """CLI not on PATH (system folders only); the Hermes home and the user's home are scratch folders."""
    return patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "HERMES_HOME": str(tmp_path / "hermes"),
                                   "HOME": str(tmp_path / "home")})


def test_adapter_reports_a_missing_cli(tmp_path):
    with _isolated(tmp_path):
        assert plugin_api._run_pool_sync_status() == StatusRun(failure="claude-pool-sync not found")


def test_adapter_finds_the_cli_in_the_hermes_bin_folder_and_passes_status_json(tmp_path):
    fixture = tmp_path / "status.json"
    fixture.write_text(status_json([account(1), account(2, local=False)]), encoding="utf-8")
    seen = tmp_path / "argv"
    _fake_cli(tmp_path / "hermes" / "bin", f'echo "$@" > "{seen}"\necho "{CANARY}" >&2\ncat "{fixture}"')
    with _isolated(tmp_path):
        run = plugin_api._run_pool_sync_status()
    assert seen.read_text(encoding="utf-8").strip() == "status --json"
    assert run.returncode == 0 and run.failure is None
    assert build_pool_sync_response(run, now=NOW) == ok(2, 1)


def test_adapter_finds_the_cli_in_local_bin(tmp_path):
    _fake_cli(tmp_path / "home" / ".local" / "bin", "exit 2")
    with _isolated(tmp_path):
        run = plugin_api._run_pool_sync_status()
    assert run == StatusRun(returncode=2, stdout="")


def test_adapter_drops_stderr(tmp_path):
    _fake_cli(tmp_path / "hermes" / "bin", f'echo "{CANARY}" >&2\nexit 3')
    with _isolated(tmp_path):
        run = plugin_api._run_pool_sync_status()
    assert CANARY not in repr(run)
    assert build_pool_sync_response(run, now=NOW) == error("exited 3")


def test_adapter_stops_a_cli_that_outlives_the_timeout(tmp_path):
    _fake_cli(tmp_path / "hermes" / "bin", "sleep 5")
    with _isolated(tmp_path), patch.object(plugin_api, "TIMEOUT_S", 0.5):
        assert plugin_api._run_pool_sync_status() == StatusRun(failure="timed out after 0.5 s")


def test_route_serves_the_summary_and_caches_it(tmp_path):
    calls = tmp_path / "calls"
    fixture = tmp_path / "status.json"
    fixture.write_text(status_json([account(i) for i in range(3)]), encoding="utf-8")
    _fake_cli(tmp_path / "hermes" / "bin", f'echo x >> "{calls}"\ncat "{fixture}"')
    plugin_api._pool_sync_cache.clear()
    try:
        with _isolated(tmp_path):
            first = asyncio.run(plugin_api.get_pool_sync())
            second = asyncio.run(plugin_api.get_pool_sync())
    finally:
        plugin_api._pool_sync_cache.clear()
    assert {key: first[key] for key in ("state", "shared", "local", "error")} == {
        "state": "ok", "shared": 3, "local": 3, "error": None,
    }
    assert second == first
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
    assert CANARY not in json.dumps(first)
