"""Pure summary of the shared Claude pool for Hermes Monitor.

``claude-pool-sync status --json`` compares a shared set of Claude accounts with this machine's Hermes
``anthropic`` credential pool. The Quotas menu shows only two counts from it: how many accounts are shared and
how many of those the local pool holds. Account names, pool rows and the CLI's own words (stderr) never leave
this module, so the payload carries no identifier and no secret.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# The CLI exits 2 when it could not read the shared or the local pool, and changes nothing.
UNREADABLE_POOL_EXIT = 2


@dataclass(frozen=True)
class StatusRun:
    """One ``status --json`` run: its exit code and stdout, or ``failure`` when it did not finish."""

    returncode: int = 0
    stdout: str = ""
    failure: str | None = None


def _error(message: str, now: int) -> dict[str, Any]:
    return {"generated_at": now, "state": "error", "shared": None, "local": None, "error": message}


def _status_object(stdout: str) -> dict[str, Any] | None:
    try:
        value = json.loads(stdout)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def build_pool_sync_response(run: StatusRun, *, now: int) -> dict[str, Any]:
    """``{state: "ok", shared, local}``, or ``{state: "error", error}`` with a fixed phrase per failure."""
    if run.failure is not None:
        return _error(run.failure, now)
    if run.returncode == UNREADABLE_POOL_EXIT:
        return _error("could not read the shared or local pool", now)
    if run.returncode != 0:
        return _error(f"exited {run.returncode}", now)
    status = _status_object(run.stdout)
    if status is None:
        return _error("printed no JSON object", now)
    raw = status.get("accounts")
    if not isinstance(raw, list):
        return _error("reported no account list", now)
    accounts = [account for account in raw if isinstance(account, dict) and isinstance(account.get("account"), str)]
    local = sum(1 for account in accounts if isinstance(account.get("local"), dict))
    return {"generated_at": now, "state": "ok", "shared": len(accounts), "local": local, "error": None}
