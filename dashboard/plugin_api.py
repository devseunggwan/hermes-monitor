"""Hermes Monitor dashboard API.

All databases are opened read-only. External usage calls are isolated behind
small wrappers and individually limited to 15 seconds.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import FunctionType
from typing import Any, Callable
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Query

try:
    import fcntl
except ImportError:  # Windows: the store is then guarded within one process only.
    fcntl = None

try:
    from .pool_sync import StatusRun, build_pool_sync_response
    from .quotas import READING_ORIGIN_HEADERS, build_quotas_response, header_reading, reading_record
    from .workers import build_workers_response, hash_arguments
except ImportError:  # Loaded by file path by the Hermes plugin loader: no package, no sys.path entry.
    import importlib.util as _ilu

    def _load_sibling(name: str) -> Any:
        spec = _ilu.spec_from_file_location(f"hermes_monitor_{name}", Path(__file__).with_name(f"{name}.py"))
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling module {name!r}")
        module = _ilu.module_from_spec(spec)
        # A dataclass looks its module up in sys.modules while the class is created.
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    _quotas = _load_sibling("quotas")
    build_quotas_response, reading_record = _quotas.build_quotas_response, _quotas.reading_record
    header_reading, READING_ORIGIN_HEADERS = _quotas.header_reading, _quotas.READING_ORIGIN_HEADERS
    _workers = _load_sibling("workers")
    build_workers_response, hash_arguments = _workers.build_workers_response, _workers.hash_arguments
    _pool_sync = _load_sibling("pool_sync")
    StatusRun, build_pool_sync_response = _pool_sync.StatusRun, _pool_sync.build_pool_sync_response


router = APIRouter()
TIMEOUT_S = 15
CACHE_TTL_S = 60
# Below the Desktop's 10 s workers poll, so every poll sees fresh worker state (a build is ~1 ms).
WORKERS_CACHE_TTL_S = 5


class TTLCache:
    def __init__(self, ttl: int = CACHE_TTL_S) -> None:
        self.ttl = ttl
        self._value: dict[str, Any] | None = None
        self._stored_at = 0.0

    def clear(self) -> None:
        self._value = None
        self._stored_at = 0.0

    def get(self, *, now: float) -> dict[str, Any] | None:
        if self._value is None or now - self._stored_at >= self.ttl:
            return None
        return self._value

    def set(self, value: dict[str, Any], *, now: float) -> dict[str, Any]:
        self._value = value
        self._stored_at = now
        return value


_workers_cache = TTLCache(WORKERS_CACHE_TTL_S)
_quotas_cache = TTLCache()
_workers_lock = asyncio.Lock()
_quotas_lock = asyncio.Lock()
# One status run identifies every pooled token with the provider and takes 3 to 9 s, so it is held longer.
POOL_SYNC_CACHE_TTL_S = 300
_pool_sync_cache = TTLCache(POOL_SYNC_CACHE_TTL_S)
_pool_sync_lock = asyncio.Lock()


def _readonly_connection(path: Path) -> sqlite3.Connection:
    resolved = path.expanduser().resolve(strict=True)
    uri = f"file:{quote(str(resolved), safe='/')}"
    connection = sqlite3.connect(f"{uri}?mode=ro", uri=True)
    try:
        connection.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return connection
    except sqlite3.OperationalError as error:
        connection.close()
        # A WAL database nobody has open keeps no -wal/-shm file, and a read-only connection cannot
        # create them. With no -wal there is no writer, so the file alone is the whole database.
        if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_CANTOPEN or Path(f"{resolved}-wal").exists():
            raise
    return sqlite3.connect(f"{uri}?immutable=1", uri=True)


def _hermes_home() -> Path:
    configured = os.environ.get("HERMES_HOME")
    home = Path(configured).expanduser() if configured else Path.home() / ".hermes"
    # A named profile points HERMES_HOME at ``<root>/profiles/<name>`` while
    # kanban and the profile roster remain rooted at ``<root>``.
    if home.parent.name == "profiles":
        return home.parent.parent
    return home


def _load_running_tasks() -> list[dict[str, Any]]:
    """Running cards; ``last_heartbeat_at`` is present only when the board has that column."""
    database = _hermes_home() / "kanban.db"
    with closing(_readonly_connection(database)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
        heartbeat = "last_heartbeat_at" in columns
        rows = connection.execute(
            f"SELECT id, title, assignee, started_at{', last_heartbeat_at' if heartbeat else ''} "
            "FROM tasks WHERE status = ? ORDER BY started_at, id",
            ("running",),
        ).fetchall()
    tasks = []
    for row in rows:
        task = {"id": row[0], "title": row[1], "assignee": row[2], "started_at": row[3], "kanban_url": None}
        if heartbeat:
            task["last_heartbeat_at"] = row[4]
        tasks.append(task)
    return tasks


def _safe_profile_database(assignee: str) -> Path | None:
    if not assignee or assignee in {".", ".."} or Path(assignee).name != assignee:
        return None
    if assignee == "default":
        # The default profile is the root home itself; its sessions are not under profiles/.
        root_database = _hermes_home() / "state.db"
        return root_database if root_database.is_file() else None
    profiles = (_hermes_home() / "profiles").resolve()
    candidate = (profiles / assignee / "state.db").resolve()
    return candidate if candidate.is_relative_to(profiles) and candidate.is_file() else None


def _extract_calls(tool_calls: Any, timestamp: float) -> list[dict[str, Any]]:
    if isinstance(tool_calls, str):
        try:
            tool_calls = json.loads(tool_calls)
        except (TypeError, ValueError):
            return []
    if not isinstance(tool_calls, list):
        return []
    events = []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else call
        name = function.get("name") or call.get("tool_name")
        if not name:
            continue
        events.append({"tool_name": str(name), "arguments_hash": hash_arguments(function.get("arguments", {})), "timestamp": timestamp})
    return events


# A worker's session starts within about a minute of its run (measured -53 s to +78 s over 303
# runs); the window leaves room without reaching a retry's session, and the closest match wins.
SESSION_MATCH_BEFORE_S = 60
SESSION_MATCH_AFTER_S = 300


def _card_session(connection: sqlite3.Connection, card_id: str, started: float) -> str | None:
    """The worker session of *card_id*'s run: it opens with the card id ("work kanban task <id>").

    Matching on start time alone picks another card's session when several start together on one
    profile. The id must stand as a whole token, so ``t_1`` never claims ``t_10``'s session.
    """
    token = re.compile(rf"(?<![\w-]){re.escape(card_id)}(?![\w-])")
    candidates = connection.execute(
        "SELECT s.id, (SELECT m.content FROM messages m WHERE m.session_id = s.id ORDER BY m.id LIMIT 1) "
        "FROM sessions s WHERE s.source = ? AND s.started_at BETWEEN ? AND ? ORDER BY ABS(s.started_at - ?)",
        ("kanban", started - SESSION_MATCH_BEFORE_S, started + SESSION_MATCH_AFTER_S, started),
    ).fetchall()
    return next((session_id for session_id, first in candidates if isinstance(first, str) and token.search(first)), None)


def _load_tool_events(task: dict[str, Any]) -> list[dict[str, Any]]:
    database = _safe_profile_database(str(task.get("assignee") or ""))
    if database is None:
        return []
    started = float(task.get("started_at") or 0)
    card_id = str(task.get("id") or "")
    if not card_id:
        return []
    with closing(_readonly_connection(database)) as connection:
        session = _card_session(connection, card_id, started)
        if session is None:
            return []
        rows = connection.execute(
            "SELECT tool_calls, timestamp FROM messages WHERE session_id = ? AND tool_calls IS NOT NULL "
            "AND active = 1 AND compacted = 0 ORDER BY timestamp DESC, id DESC LIMIT 200",
            (session,),
        ).fetchall()
    events: list[dict[str, Any]] = []
    for tool_calls, timestamp in reversed(rows):
        events.extend(_extract_calls(tool_calls, float(timestamp)))
    return events


def _build_workers_payload() -> dict[str, Any]:
    now = int(time.time())
    tasks = _load_running_tasks()
    activity = {str(task["id"]): _load_tool_events(task) for task in tasks}
    return build_workers_response(tasks, activity, now=now)


def _active_pool_token(provider: str) -> str | None:
    """Token of the credential Hermes will use next for *provider* (pool order), if any.

    Without it the usage API reads the legacy singleton login, which is stale once the
    user adds a second account and moves it to priority 0.
    """
    try:
        entry = importlib.import_module("agent.credential_pool").load_pool(provider).peek()
    except Exception:
        return None
    return getattr(entry, "runtime_api_key", None) or getattr(entry, "access_token", None) if entry else None


def _fetch_account_usage(provider: str, api_key: str | None = None, use_pool: bool = True) -> Any:
    module = importlib.import_module("agent.account_usage")
    token = api_key or (_active_pool_token(provider) if use_pool else None)
    if provider == "anthropic" and token:
        # Hermes <=0.21 accepts api_key here but its Anthropic fetcher ignores it
        # and resolves the legacy singleton instead. Clone the Hermes fetcher with
        # an isolated resolver so concurrent gateway requests are never mutated.
        fetcher = getattr(module, "_fetch_anthropic_account_usage", None)
        if isinstance(fetcher, FunctionType):
            namespace = dict(fetcher.__globals__)
            namespace["resolve_anthropic_token"] = lambda: token
            isolated = FunctionType(
                fetcher.__code__, namespace, fetcher.__name__, fetcher.__defaults__, fetcher.__closure__
            )
            isolated.__kwdefaults__ = fetcher.__kwdefaults__
            result = isolated(api_key=token)
            return asyncio.run(result) if inspect.isawaitable(result) else result
    result = module.fetch_account_usage(provider, api_key=token) if token else module.fetch_account_usage(provider)
    return asyncio.run(result) if inspect.isawaitable(result) else result


def _entry_token(entry: Any) -> str | None:
    return getattr(entry, "runtime_api_key", None) or getattr(entry, "access_token", None)


def _safe_account_label(entry: Any, index: int, secrets: tuple[str, ...]) -> str:
    label = str(getattr(entry, "label", "") or "").strip()
    if not label or "@" in label or any(secret in label for secret in secrets):
        return f"account {index + 1}"
    return label[:80]


async def _entry_snapshot(provider: str, entry: Any, shared: dict[str, Any] | None = None) -> Any:
    """Usage snapshot for one pool entry, fetched at most once per credential.

    A shared (global/Keychain) credential store resolves the same entries for every profile
    home, so a per-profile fetch would issue N identical calls to the provider's usage API.
    Those endpoints rate-limit aggressively (Anthropic answers 429 with a ~3 minute
    ``Retry-After``), which turned every window into "n/a"; ``shared`` carries the snapshot —
    including a failed one — across profiles.
    """
    key = getattr(entry, "id", None)
    if shared is not None and key is not None and key in shared:
        return shared[key]
    token = _entry_token(entry)
    if not token:
        return None
    result = await _limited_call(_fetch_account_usage, provider, token, False)
    if shared is not None and key is not None:
        shared[key] = result
    return result


def _failure_name(error: BaseException) -> str:
    """Exception class name only.

    Exception messages can embed tokens, absolute home paths or URLs, so a failure is
    identified by its class name and nothing else.
    """
    name = type(error).__name__
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,59}", name) else "Error"


async def _collect_usage_provider(
    provider: str,
    pool: Any = None,
    label: str | None = None,
    shared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    failure: str | None = None
    try:
        pool = pool or importlib.import_module("agent.credential_pool").load_pool(provider)
        active = pool.peek()
        entries = sorted(pool.entries(), key=lambda entry: getattr(entry, "priority", 0))
    except Exception as error:
        entries, active = [], None
        failure = _failure_name(error)

    if not entries:
        source = await _limited_call(_fetch_account_usage, provider, None, False)
        return {
            "pool_size": 0,
            "provider_label": label,
            "failure": failure,
            "accounts": [{"entry_id": None, "account_label": "default", "active": True, "source": source}],
        }

    active_id = getattr(active, "id", None)
    secrets = tuple(
        secret
        for entry in entries
        for secret in (
            getattr(entry, "runtime_api_key", None),
            getattr(entry, "access_token", None),
            getattr(entry, "refresh_token", None),
        )
        if isinstance(secret, str) and secret
    )
    calls = [_entry_snapshot(provider, entry, shared) for entry in entries]
    snapshots = await asyncio.gather(*calls)
    return {
        "pool_size": len(entries),
        "provider_label": label,
        "failure": failure,
        "accounts": [
            {
                "entry_id": getattr(entry, "id", None),
                "account_label": _safe_account_label(entry, index, secrets),
                "active": bool(active is entry or (active_id is not None and getattr(entry, "id", None) == active_id)),
                "source": snapshots[index],
            }
            for index, entry in enumerate(entries)
        ],
    }


# Last successful usage per pool entry. The usage endpoint answers bursts with 429 for minutes,
# so a failed read falls back to the previous figures (flagged stale) instead of n/a.
LAST_GOOD_MAX_AGE_S = 6 * 3600
# The endpoint rate-limits each account within a few calls (Retry-After of minutes), and Hermes
# reads it too to rank pool entries, so one account is read at most this often and backs off
# after a failure. With a dozen pooled accounts a two-minute interval kept the endpoint at 429.
MIN_REFETCH_S = 600
FAILURE_BACKOFF_S = 300
_last_good: dict[str, tuple[float, Any]] = {}
_last_failure: dict[str, float] = {}
# Fingerprint of the token behind each entry's held reading and failure: an entry keeps its id
# when its source signs in to another account, and that account's figures or backoff must not
# carry over to the new login.
_held_token: dict[str, str] = {}


def _forget_other_token(key: str, token: str) -> str:
    """Drop the held reading and backoff of *key* when they came from another token."""
    fingerprint = _token_fingerprint(token)
    if _held_token.get(key, fingerprint) != fingerprint:
        _last_good.pop(key, None)
        _last_failure.pop(key, None)
        _held_token.pop(key, None)
    return fingerprint


def _recent(key: str | None, force: bool = False) -> tuple[Any, int | None] | None:
    """Cached reading to serve instead of a live call, or ``None`` when a call is due.

    *force* skips the refetch interval but never the failure backoff: a usage API that just
    answered 429 keeps answering it for minutes. The backoff is checked first so a forced read
    that failed inside the refetch interval keeps its figures flagged stale.
    """
    if key is None:
        return None
    now = time.time()
    if now - _last_failure.get(key, 0.0) < FAILURE_BACKOFF_S:
        return _remember(key, None)
    cached = _last_good.get(key)
    # A failure newer than the held reading means its figures are not current: once the backoff ends,
    # read again instead of serving them as fresh for the rest of the interval.
    retry_failure = _last_failure.get(key, 0.0) > cached[0] if cached is not None else False
    if not force and cached is not None and not retry_failure and now - cached[0] < MIN_REFETCH_S:
        return cached[1], None
    return None


def _known_unreadable(snapshot: Any) -> bool:
    """An account a read can only 401 on: revoked (Hermes marked it dead), or benched with an
    expired token that Hermes will not refresh until the bench lifts."""
    if snapshot.dead:
        return True
    expires_at_ms = snapshot.expires_at_ms
    return (
        snapshot.exhausted_until is not None
        and expires_at_ms is not None
        and expires_at_ms <= time.time() * 1000
    )


def _read_at(provider: str, entry_id: str | None) -> float | None:
    """When the figures held for this entry were read from the usage API, if any are held."""
    cached = _last_good.get(f"{provider}:{entry_id}") if entry_id is not None else None
    return cached[0] if cached is not None else None


def _remember(key: str | None, result: Any) -> tuple[Any, int | None]:
    """Store a good *result*, or substitute the last good one; returns ``(result, stale_since)``."""
    now = time.time()
    if key is None:
        return result, None
    if result is not None:
        _last_good[key] = (now, result)
        return result, None
    cached = _last_good.get(key)
    if cached is None or now - cached[0] > LAST_GOOD_MAX_AGE_S:
        return None, None
    return cached[1], int(cached[0])


async def _snapshot_fetch(
    provider: str, snapshot: _PoolEntrySnapshot, shared: dict[str, Any] | None, force: bool = False
) -> Any:
    """Fetch usage for one sibling snapshot entry; never refreshes the sibling's token."""
    key = snapshot.entry_id
    if shared is not None and key is not None and key in shared:
        return shared[key]
    cache_key = f"{provider}:{key}" if key is not None else None
    fingerprint = _forget_other_token(cache_key, snapshot.access_token) if cache_key and snapshot.access_token else None
    result = _recent(cache_key, force)
    if result is None and _known_unreadable(snapshot):
        result = _remember(cache_key, None)
    if result is None:
        live = (
            await _limited_call(_fetch_account_usage, provider, snapshot.access_token, False)
            if snapshot.access_token
            else None
        )
        if cache_key is not None and fingerprint is not None:
            _held_token[cache_key] = fingerprint
        if live is None and cache_key is not None and fingerprint is not None:
            failed_at = time.time()
            _last_failure[cache_key] = failed_at
            await _limited_call(_persist_usage, cache_key, None, failed_at, fingerprint)
        result = _remember(cache_key, live)
        if live is not None and cache_key is not None:
            await _limited_call(_persist_usage, cache_key, live, None, fingerprint)
    if shared is not None and key is not None:
        shared[key] = result
    return result


ANTHROPIC_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
# A login's email does not change, so one profile call per account a day is enough.
EMAIL_TTL_S = 24 * 3600
EMAIL_FAILURE_BACKOFF_S = 30 * 60
_emails: dict[str, "_StoredEmail"] = {}
_email_failures: dict[str, float] = {}


def _fetch_anthropic_email(token: str) -> str | None:
    """Sign-in email of an Anthropic OAuth token; a read-only GET that never refreshes the token."""
    request = urllib.request.Request(
        ANTHROPIC_PROFILE_URL,
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        body = json.loads(response.read().decode("utf-8"))
    account = body.get("account") if isinstance(body, dict) else None
    email = account.get("email") if isinstance(account, dict) else None
    return email if isinstance(email, str) else None


def _claude_code_email() -> str | None:
    """Email of the Claude Code login, from its own config file (no network call).

    Read on every build: ``claude /login`` can switch the account at any time. The config sits in
    ``CLAUDE_CONFIG_DIR`` when set (as Hermes resolves the Claude Code credentials), else the home.
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    path = Path(override).expanduser() / ".claude.json" if override else Path.home() / ".claude.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    account = config.get("oauthAccount") if isinstance(config, dict) else None
    email = account.get("emailAddress") if isinstance(account, dict) else None
    return email if isinstance(email, str) else None


EMAIL_STORE = Path("cache") / "hermes-monitor" / "account-emails.json"
_emails_loaded = False
# One lock for every store file this process writes; the file lock covers other processes.
_store_lock = threading.Lock()


@dataclass(frozen=True)
class _StoredEmail:
    read_at: float
    email: str
    # Hash of the token the email was read with: a pool entry Hermes seeds from a singleton
    # source keeps its id when that source signs in to another account, so the id alone cannot
    # tell a stale email from a current one.
    fingerprint: str | None


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _email_store_path() -> Path:
    return _hermes_home() / EMAIL_STORE


def _read_stored_emails(path: Path) -> dict[str, _StoredEmail]:
    """Emails kept from earlier runs; a missing or malformed file reads as empty."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    stored = {}
    for key, value in raw.items():
        value = value if isinstance(value, dict) else {}
        email, read_at, fingerprint = value.get("email"), value.get("read_at"), value.get("fingerprint")
        if isinstance(email, str) and isinstance(read_at, (int, float)):
            stored[key] = _StoredEmail(float(read_at), email, fingerprint if isinstance(fingerprint, str) else None)
    return stored


def _locked_store_update(
    path: Path,
    read: Callable[[Path], dict[str, Any]],
    dump: Callable[[dict[str, Any]], dict[str, Any]],
    update: Callable[[dict[str, Any]], bool],
) -> None:
    """Read-modify-write a JSON store under a lock every backend process shares.

    Several Desktop backends can run on one Hermes home, each with its own memory; re-reading the
    file inside the lock keeps one process from replacing what another just stored. The write is
    an atomic replace of an owner-only file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _store_lock, open(path.with_name(f".{path.name}.lock"), "a") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        stored = read(path)
        if not update(stored):
            return
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created 0600
        os.close(descriptor)
        temporary = Path(name)
        try:
            temporary.write_text(json.dumps(dump(stored), sort_keys=True), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _update_stored_emails(path: Path, update: Callable[[dict[str, _StoredEmail]], bool]) -> None:
    def dump(stored: dict[str, _StoredEmail]) -> dict[str, Any]:
        return {
            key: {"email": entry.email, "read_at": entry.read_at, "fingerprint": entry.fingerprint}
            for key, entry in stored.items()
        }

    _locked_store_update(path, _read_stored_emails, dump, update)


def _store_email(path: Path, key: str, entry: _StoredEmail) -> None:
    def keep_newer(stored: dict[str, _StoredEmail]) -> bool:
        current = stored.get(key)
        if current is not None and current.read_at > entry.read_at:
            return False
        stored[key] = entry
        return True

    _update_stored_emails(path, keep_newer)


def _prune_stored_emails(path: Path, provider: str, live_keys: set[str]) -> None:
    """Drop stored emails of *provider* entries no longer in any pool (e.g. ``hermes auth remove``)."""
    def drop_removed(stored: dict[str, _StoredEmail]) -> bool:
        removed = [key for key in stored if key.startswith(f"{provider}:") and key not in live_keys]
        for key in removed:
            del stored[key]
        return bool(removed)

    _update_stored_emails(path, drop_removed)


async def _load_stored_emails() -> None:
    # A benched account's token expires and a restart empties memory, so the email read while
    # the token was valid is the only one available until the bench lifts.
    global _emails_loaded
    if _emails_loaded:
        return
    # Concurrent first callers may each read the file; that is harmless, while marking it loaded
    # before the read lands would let them proceed without the stored emails.
    stored = await asyncio.to_thread(_read_stored_emails, _email_store_path())
    for key, value in stored.items():
        _emails.setdefault(key, value)
    _emails_loaded = True


async def _account_email(provider: str, snapshot: _PoolEntrySnapshot) -> str | None:
    """Email *snapshot*'s credential is signed in with, when the provider can tell it (Anthropic only)."""
    if provider != "anthropic":
        return None
    if snapshot.source == "claude_code" and not snapshot.dead:
        return await _limited_call(_claude_code_email)
    if snapshot.entry_id is None:
        return None
    await _load_stored_emails()
    key = f"{provider}:{snapshot.entry_id}"
    now = time.time()
    cached = _emails.get(key)
    known = cached.email if cached is not None else None
    # Dead, tokenless or benched-and-expired rows can only fail a read; the stored email is the
    # best answer they have.
    if not snapshot.access_token or _known_unreadable(snapshot):
        return known
    fingerprint = _token_fingerprint(snapshot.access_token)
    # A token other than the one the email was read with may belong to another login: re-read it.
    if cached is not None and cached.fingerprint == fingerprint and now - cached.read_at < EMAIL_TTL_S:
        return known
    if now - _email_failures.get(key, 0.0) < EMAIL_FAILURE_BACKOFF_S:
        return known
    email = await _limited_call(_fetch_anthropic_email, snapshot.access_token)
    if email:
        entry = _StoredEmail(now, email, fingerprint)
        _emails[key] = entry
        # Persisting every read keeps a restart within the once-a-day profile read.
        await _limited_call(_store_email, _email_store_path(), key, entry)
        return email
    _email_failures[key] = now
    # A failed re-read keeps the email already known.
    return known


USAGE_STORE = Path("cache") / "hermes-monitor" / "account-usage.json"


def _usage_store_path() -> Path:
    return _hermes_home() / USAGE_STORE


def _read_stored_usage(path: Path) -> dict[str, dict[str, Any]]:
    """Held readings and failure times from the store; a missing or malformed file reads as empty."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    stored: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        read_at, failed_at, fingerprint = value.get("read_at"), value.get("failed_at"), value.get("fingerprint")
        reading = reading_record(value.get("reading")) if isinstance(value.get("reading"), dict) else None
        entry = {
            "read_at": float(read_at) if isinstance(read_at, (int, float)) and reading is not None else None,
            "reading": reading,
            "failed_at": float(failed_at) if isinstance(failed_at, (int, float)) else None,
            "fingerprint": fingerprint if isinstance(fingerprint, str) else None,
        }
        if entry["read_at"] is not None or entry["failed_at"] is not None:
            stored[key] = entry
    return stored


def _store_usage(path: Path, key: str, *, reading: dict[str, Any] | None = None, read_at: float | None = None,
                 failed_at: float | None = None, fingerprint: str | None = None) -> None:
    """Record one entry's newest reading or failure, dropping entries too old to be served.

    A write from another token than the stored one replaces the entry: its reading and backoff
    belong to the login that token signed in to.
    """
    empty: dict[str, Any] = {"read_at": None, "reading": None, "failed_at": None, "fingerprint": fingerprint}

    def merge(stored: dict[str, dict[str, Any]]) -> bool:
        entry = stored.setdefault(key, dict(empty))
        if entry.get("fingerprint") != fingerprint:
            entry = stored[key] = dict(empty)
        if reading is not None and read_at is not None and read_at > (entry["read_at"] or 0.0):
            entry["read_at"], entry["reading"] = read_at, reading
        if failed_at is not None and failed_at > (entry["failed_at"] or 0.0):
            entry["failed_at"] = failed_at
        horizon = time.time() - LAST_GOOD_MAX_AGE_S
        for old in [k for k, v in stored.items() if max(v["read_at"] or 0.0, v["failed_at"] or 0.0) < horizon]:
            del stored[old]
        return True

    _locked_store_update(path, _read_stored_usage, lambda stored: stored, merge)


def _persist_usage(key: str, live: Any, failed_at: float | None, fingerprint: str | None) -> None:
    """Store a live reading (with the time ``_remember`` gave it) or a failed read's time."""
    try:
        if failed_at is not None:
            _store_usage(_usage_store_path(), key, failed_at=failed_at, fingerprint=fingerprint)
            return
        record, held = reading_record(live), _last_good.get(key)
        if record is not None and held is not None:
            _store_usage(_usage_store_path(), key, reading=record, read_at=held[0], fingerprint=fingerprint)
    except OSError:
        # The store only carries readings across processes; an unwritable cache dir must not cost
        # this process its figures.
        pass


def _merge_stored_usage() -> None:
    """Adopt readings and failures other processes (or this one before a restart) stored.

    Read once per collection, so every backend on one Hermes home serves the newest held reading
    and waits out a failure backoff another backend started instead of calling again.
    """
    for key, entry in _read_stored_usage(_usage_store_path()).items():
        read_at, reading, failed_at, fingerprint = entry["read_at"], entry["reading"], entry["failed_at"], entry["fingerprint"]
        if fingerprint != _held_token.get(key, fingerprint):
            # Another token wrote it; the newer side wins whole, never a mix of two logins.
            held_newest = max(_last_good.get(key, (0.0, None))[0], _last_failure.get(key, 0.0))
            if max(read_at or 0.0, failed_at or 0.0) <= held_newest:
                continue
            _last_good.pop(key, None)
            _last_failure.pop(key, None)
        if fingerprint is not None:
            _held_token[key] = fingerprint
        if read_at is not None and read_at > _last_good.get(key, (0.0, None))[0]:
            _last_good[key] = (read_at, reading)
        if failed_at is not None and failed_at > _last_failure.get(key, 0.0):
            _last_failure[key] = failed_at


def _read_header_records(home_path: Path) -> dict[str, Any]:
    """Unified rate-limit header records Hermes kept for *home_path*'s pool entries, by entry id.

    Hermes writes them only when its build carries ``agent.anthropic_unified_usage``; without that
    module, or with no file, there are none. A plain file read that never writes.
    """
    try:
        module = importlib.import_module("agent.anthropic_unified_usage")
        records = module.read_record(module.record_path(home_path))
    except Exception:
        return {}
    return records if isinstance(records, dict) else {}


def _secret_fingerprint(token: str) -> str:
    """``sha256:<16 hex>``, the form Hermes stores beside a header record for its token."""
    return "sha256:" + hashlib.sha256(token.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def _header_fallback(record: Any, snapshot: _PoolEntrySnapshot) -> dict[str, Any] | None:
    """Reading from the entry's header record, when the record is known to belong to its current token.

    A record without a fingerprint, or an entry whose token cannot be read now (e.g. an expired
    borrowed login), cannot be tied to the current login and is not shown.
    """
    if not isinstance(record, dict) or not snapshot.access_token:
        return None
    if record.get("token_fingerprint") != _secret_fingerprint(snapshot.access_token):
        return None
    return header_reading(record)


def _email_matches_token(provider: str, snapshot: _PoolEntrySnapshot, email: str | None) -> bool:
    """Whether *email* is known to belong to the snapshot's current credential.

    ``_account_email`` falls back to the email stored for the entry when a re-read fails, and that
    email may be the previous login's. It is fine as a label, but merging rows on it would join two
    accounts, so only an email read with this very token (or Claude Code's own config) counts.
    """
    if not email:
        return False
    if provider == "anthropic" and snapshot.source == "claude_code" and not snapshot.dead:
        return True
    if snapshot.entry_id is None or not snapshot.access_token:
        return False
    stored = _emails.get(f"{provider}:{snapshot.entry_id}")
    return stored is not None and stored.email == email and stored.fingerprint == _token_fingerprint(snapshot.access_token)


async def _collect_usage_from_snapshots(
    provider: str,
    snapshots: list[_PoolEntrySnapshot],
    label: str | None,
    shared: dict[str, Any] | None,
    active: bool = False,
    force: bool = False,
    header_records: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect usage from a profile's immutable snapshots, strictly read-only.

    An expired OAuth token is fetched as-is (and reports ``n/a`` on failure); it is never
    refreshed. The first priority-sorted account is marked active only for the backend's own
    profile, without invoking the mutating ``CredentialPool.peek()``/``select()`` path.
    An account the usage API gives no figures for (none read, none held) falls back to the
    rate-limit headers Hermes recorded for it in *header_records*, flagged as such.
    """
    if not snapshots:
        return {"pool_size": 0, "provider_label": label, "failure": None, "accounts": []}
    snapshots = sorted(snapshots, key=lambda snapshot: snapshot.priority)
    secrets = tuple(
        secret for snapshot in snapshots for secret in (snapshot.access_token, snapshot.refresh_token) if secret
    )
    calls = [_snapshot_fetch(provider, snapshot, shared, force) for snapshot in snapshots]
    results = await asyncio.gather(*calls)
    emails = await asyncio.gather(*(_account_email(provider, snapshot) for snapshot in snapshots))
    # Hermes skips benched and dead rows, so the account in use is the first one that is neither.
    active_index = next(
        (i for i, snapshot in enumerate(snapshots) if snapshot.exhausted_until is None and not snapshot.dead), 0
    )
    accounts = []
    for index, snapshot in enumerate(snapshots):
        source, stale_since = results[index]
        read_at = _read_at(provider, snapshot.entry_id)
        origin = None
        if source is None and header_records and snapshot.entry_id is not None:
            fallback = _header_fallback(header_records.get(snapshot.entry_id), snapshot)
            if fallback is not None:
                source, read_at, origin = fallback, float(fallback["received_at"]), READING_ORIGIN_HEADERS
        account = {
            "entry_id": snapshot.entry_id,
            "account_label": _safe_account_label(snapshot, index, secrets),
            "account_email": emails[index],
            # Merge key only; never part of the payload (build_quotas_response picks its fields).
            "identity_email": emails[index] if _email_matches_token(provider, snapshot, emails[index]) else None,
            "active": active and index == active_index,
            "source": source,
            "stale_since": stale_since,
            "exhausted_until": snapshot.exhausted_until,
            "benched_at": snapshot.benched_at,
            "read_at": read_at,
            # Cross-profile merge key only; never part of the payload (build_quotas_response picks its fields).
            "credential_fingerprint": _secret_fingerprint(snapshot.access_token) if snapshot.access_token else None,
        }
        if origin is not None:
            account["reading_origin"] = origin
        accounts.append(account)
    return {
        "pool_size": len(snapshots),
        "provider_label": label,
        "failure": None,
        "accounts": accounts,
    }


def _is_local_only_provider(config: Any) -> bool:
    urls = (
        getattr(config, "inference_base_url", None),
        getattr(config, "base_url", None),
        getattr(config, "portal_base_url", None),
    )
    remote_seen = False
    for value in urls:
        if not isinstance(value, str) or not value.strip():
            continue
        host = (urlparse(value).hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return True
        remote_seen = True
    return not remote_seen and getattr(config, "auth_type", None) == "external_process"


def _provider_label(config: Any, provider: str) -> str:
    for attribute in ("display_name", "name"):
        value = getattr(config, attribute, None)
        if isinstance(value, str) and value.strip() and "@" not in value:
            return value.strip()[:80]
    return provider.replace("-", " ").title()[:80]


def _read_env_key(path: Path, name: str) -> str | None:
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            candidate, value = line.split("=", 1)
            if candidate.strip() == name:
                return value.strip().strip("\"'") or None
    except OSError:
        return None
    return None


def _read_deepseek_credential() -> tuple[str | None, str | None]:
    environment_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if environment_key:
        return environment_key, "env"

    root = _hermes_home()
    root_key = _read_env_key(root / ".env", "DEEPSEEK_API_KEY")
    if root_key:
        return root_key, "root"

    try:
        profile_envs = sorted((root / "profiles").glob("*/.env"), key=lambda path: path.parent.name)
    except OSError:
        return None, None
    for path in profile_envs:
        profile_key = _read_env_key(path, "DEEPSEEK_API_KEY")
        if profile_key:
            profile = path.parent.name
            safe_profile = (
                profile
                if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", profile)
                and "@" not in profile
                and profile_key not in profile
                and profile not in profile_key
                else "profile"
            )
            return profile_key, safe_profile
    return None, None


def _read_deepseek_key() -> str | None:
    return _read_deepseek_credential()[0]


def _fetch_deepseek_balance(key: str | None = None) -> Any:
    key = key or _read_deepseek_key()
    if not key:
        raise RuntimeError("DeepSeek credentials unavailable")
    request = urllib.request.Request(
        "https://api.deepseek.com/user/balance",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        return json.loads(response.read().decode("utf-8"))


async def _limited_call(function: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.wait_for(asyncio.to_thread(function, *args), timeout=TIMEOUT_S)
    except Exception:
        return None


def _enumerate_profiles() -> list[tuple[str, Path]]:
    """Return ``(profile_name, home_path)`` for the backend's own home and every named profile.

    The backend's own home is first (labelled ``default``); it carries the pool the current
    session actually resolves against. Remaining entries are the sibling profiles under
    ``<root>/profiles/``, in alphabetical order. Only plain directory names survive (no
    separators, ``@``, or control characters), so a profile name can never smuggle a path or
    a credential-shaped label into the response.
    """
    root = _hermes_home()
    try:
        own_home = Path(importlib.import_module("hermes_constants").get_hermes_home()).expanduser()
    except Exception:
        configured = os.environ.get("HERMES_HOME")
        own_home = Path(configured).expanduser() if configured else root
    own_name = own_home.name if own_home.parent == root / "profiles" else "default"
    profiles: list[tuple[str, Path]] = [(own_name, own_home)]
    if own_home != root:
        profiles.append(("default", root))
    profiles_dir = root / "profiles"
    try:
        children = sorted((entry for entry in profiles_dir.iterdir() if entry.is_dir()), key=lambda p: p.name)
    except OSError:
        return profiles
    for child in children:
        name = child.name
        if child == own_home or name == "default":
            # The root home is already labelled "default"; a sibling directory of the same name
            # is either a stray or a duplicate of the root profile, so it is not enumerated.
            continue
        if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
            profiles.append((name, child))
    return profiles


def _install_secret_scope(home_path: Path) -> Any:
    """Bind *home_path*'s profile secret scope; returns a reset token (or ``None``).

    The Desktop serve multiplexes profiles and fails closed with ``UnscopedSecretError``
    on any ``get_secret`` read with no scope installed. Pool loading resolves singletons
    (the Anthropic OAuth/Keychain token, env API keys) through ``get_secret``, so the read
    must run inside the profile's own scope. Degrades to no scope when the module is absent
    (e.g. under tests), where ``get_secret`` falls back to the process env anyway.
    """
    try:
        from agent.secret_scope import build_profile_secret_scope, set_secret_scope
    except Exception:
        return None
    try:
        scope = build_profile_secret_scope(home_path)
    except Exception:
        scope = {}
    return set_secret_scope(scope, profile_home=str(home_path))


def _reset_secret_scope(token: Any) -> None:
    if token is None:
        return
    try:
        from agent.secret_scope import reset_secret_scope
    except Exception:
        return
    reset_secret_scope(token)


def _home_override_api() -> tuple[Any, Any]:
    """Context-local home override pair (set/reset), or ``(None, None)`` when unavailable.

    ``hermes_constants.set_hermes_home_override`` binds the home in a ``ContextVar``, so it
    never mutates the process-global ``HERMES_HOME`` env. This is the only supported seam for
    reading another profile's store; there is deliberately no env-swap fallback.
    """
    try:
        constants = importlib.import_module("hermes_constants")
        set_override = getattr(constants, "set_hermes_home_override", None)
        reset_override = getattr(constants, "reset_hermes_home_override", None)
    except Exception:
        return None, None
    if callable(set_override) and callable(reset_override):
        return set_override, reset_override
    return None, None


@dataclass(frozen=True)
class _PoolEntrySnapshot:
    """Immutable read-only view of one credential-pool row.

    Carries only the identity and token material needed to fetch a sibling's usage. It never
    holds a live ``CredentialPool`` — whose ``peek``/``select``/``reclaim``/``_available_entries``
    prune, refresh and persist — so a sibling's store cannot be mutated from outside its own scope.
    """

    entry_id: str | None
    label: str
    priority: int
    source: str
    auth_type: str
    access_token: str
    refresh_token: str | None
    expires_at_ms: int | None
    provider: str
    exhausted_until: int | None = None
    dead: bool = False
    benched_at: float | None = None


def _claude_code_token() -> str:
    credentials = importlib.import_module("agent.anthropic_credentials")
    creds = credentials.read_claude_code_credentials()
    if creds and credentials.is_claude_code_token_valid(creds):
        return str(creds.get("accessToken") or "")
    return ""


def _borrowed_token(provider: str, source: str, memo: dict[str, str] | None = None) -> str:
    """Secret of a borrowed row, which Hermes persists without it; ``""`` when unavailable.

    Must run inside the profile's home override + secret scope. Strictly read-only: an expired
    Claude Code token is skipped, never refreshed (its refresh tokens are single-use, so a
    refresh here would log Claude Code out) and nothing is written. The Claude Code login is
    one per machine (a Keychain read of ~40 ms), so *memo* shares it across profiles; ``env:``
    secrets are per profile and are not memoised.
    """
    try:
        if provider == "anthropic" and source == "claude_code":
            if memo is None:
                return _claude_code_token()
            if "claude_code" not in memo:
                memo["claude_code"] = _claude_code_token()
            return memo["claude_code"]
        elif source.startswith("env:"):
            return str(importlib.import_module("agent.secret_scope").get_secret(source[4:]) or "")
    except Exception:
        pass
    return ""


def _exhausted_until(row: dict[str, Any], now: float) -> int | None:
    """Reset epoch of a row Hermes benched for quota exhaustion, while that bench still holds."""
    if row.get("last_status") != "exhausted":
        return None
    reset_at = row.get("last_error_reset_at")
    if not isinstance(reset_at, (int, float)) or reset_at <= now:
        return None
    return int(reset_at)


def _snapshot_from_row(provider: str, row: dict[str, Any], memo: dict[str, str] | None = None) -> _PoolEntrySnapshot:
    refresh_token = row.get("refresh_token")
    expires_at_ms = row.get("expires_at_ms")
    source = str(row.get("source") or "")

    def _priority() -> int:
        try:
            return int(row.get("priority") or 0)
        except (TypeError, ValueError):
            return 0

    return _PoolEntrySnapshot(
        entry_id=row.get("id") if isinstance(row.get("id"), str) else None,
        label=str(row.get("label") or ""),
        priority=_priority(),
        source=source,
        auth_type=str(row.get("auth_type") or ""),
        access_token=str(row.get("access_token") or "") or _borrowed_token(provider, source, memo),
        refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
        expires_at_ms=int(expires_at_ms) if isinstance(expires_at_ms, (int, float)) else None,
        provider=provider,
        exhausted_until=_exhausted_until(row, time.time()),
        dead=row.get("last_status") == "dead",
        benched_at=float(row["last_status_at"]) if isinstance(row.get("last_status_at"), (int, float)) else None,
    )


def _snapshot_pool_for_profile(
    credential_module: Any, provider: str, home_path: Path, *, own: bool = False, memo: dict[str, str] | None = None
) -> list[_PoolEntrySnapshot] | None:
    """Read-only immutable snapshot of a profile's pool entries.

    Built entirely inside the profile's home + secret scope using ``read_credential_pool`` (a
    plain auth.json read). Never ``load_pool`` (which seeds/prunes and persists), ``peek``,
    ``select``, ``reclaim`` or ``_available_entries``. Returns ``None`` when the context-local
    home override is unavailable, so the caller skips that sibling instead of falling back to a
    process-global env swap.
    """
    read_credential_pool = getattr(credential_module, "read_credential_pool", None)
    if not callable(read_credential_pool):
        return None
    set_override, reset_override = _home_override_api()
    if not own and set_override is None:
        return None
    def read() -> list[_PoolEntrySnapshot]:
        # Built in scope: a borrowed row resolves its secret from this profile.
        rows = read_credential_pool(provider)
        if not isinstance(rows, list):
            return []
        return [_snapshot_from_row(provider, row, memo) for row in rows if isinstance(row, dict)]

    secret_token = _install_secret_scope(home_path)
    try:
        if own:
            return read()
        token = set_override(str(home_path))
        try:
            return read()
        finally:
            reset_override(token)
    finally:
        _reset_secret_scope(secret_token)


def _reading_rank(account: dict[str, Any]) -> int:
    """0 usage API reading, 1 recorded headers, 2 none: an older API reading still beats newer headers."""
    if account.get("source") is None:
        return 2
    return 1 if account.get("reading_origin") == READING_ORIGIN_HEADERS else 0


_READING_FIELDS = ("source", "read_at", "stale_since", "reading_origin")


def _reading_key(account: dict[str, Any]) -> tuple[int, float]:
    return _reading_rank(account), -(account.get("read_at") or 0.0)


def _adopt_better_reading(kept: dict[str, Any], other: dict[str, Any]) -> None:
    """Move *other*'s reading onto *kept* when both hold the same credential and *other*'s ranks
    higher; every other field stays *kept*'s. Profiles can keep one entry id for different logins."""
    fingerprint = kept.get("credential_fingerprint")
    if fingerprint is None or other.get("credential_fingerprint") != fingerprint:
        return
    if _reading_key(other) >= _reading_key(kept):
        return
    for field in _READING_FIELDS:
        if field in other:
            kept[field] = other[field]
        else:
            kept.pop(field, None)


def _merge_same_account(
    order: list[str], accounts_by_id: dict[str, dict[str, Any]], entry_active: dict[str, bool]
) -> list[str]:
    """Collapse pool entries signed in to one account (same email) into one row.

    Two entries of one login report one quota, so listing both shows an account twice. The row
    kept prefers a usage API reading over recorded headers, then the newest reading, then pool
    order, and takes the newest bench of any
    entry; it is active when any of its entries is, and carries how many entries it stands for.
    Rows whose email is not confirmed for their current token (``identity_email``) stay apart.
    """
    groups: dict[str, list[str]] = {}
    for entry_id in order:
        email = accounts_by_id[entry_id].get("identity_email")
        if isinstance(email, str) and email.strip():
            groups.setdefault(email.strip().lower(), []).append(entry_id)
    merged: list[str] = []
    for entry_id in order:
        email = accounts_by_id[entry_id].get("identity_email")
        group = groups.get(email.strip().lower()) if isinstance(email, str) and email.strip() else None
        if group is None or len(group) == 1:
            merged.append(entry_id)
            continue
        if entry_id != group[0]:
            continue  # the group's row is placed where its first entry was
        members = group
        kept = min(members, key=lambda member: (*_reading_key(accounts_by_id[member]), members.index(member)))
        row = {**accounts_by_id[kept], "pool_entries": len(members)}
        # A bench on any entry is the account's: carry the newest one so the transform can still
        # weigh it against the kept reading's time.
        benches = [accounts_by_id[m] for m in members if accounts_by_id[m].get("exhausted_until") is not None]
        if benches:
            bench = max(benches, key=lambda account: account.get("benched_at") or 0.0)
            if row.get("exhausted_until") is None or (bench.get("benched_at") or 0.0) > (row.get("benched_at") or 0.0):
                row["exhausted_until"], row["benched_at"] = bench["exhausted_until"], bench.get("benched_at")
        accounts_by_id[kept] = row
        entry_active[kept] = any(entry_active[member] for member in members)
        merged.append(kept)
    return merged


async def _collect_usage_provider_cross_profile(
    provider: str, profiles: list[tuple[str, Path]], label: str, force: bool = False
) -> dict[str, Any] | None:
    """Collect *provider* usage across every profile, deduplicating accounts by entry id.

    Accounts are tagged with their ``profile`` (the profile whose own auth.json holds the
    entry). A shared singleton/Keychain fallback (empty pool, ``entry_id is None``) is reported
    once, from the first profile that resolves it. Only the backend's own home can mark an
    account ``active``; accounts surfaced from sibling profiles are always ``active=False``.
    """
    credential_module = importlib.import_module("agent.credential_pool")
    accounts_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    entry_profile: dict[str, str] = {}
    entry_active: dict[str, bool] = {}
    singleton_account: dict[str, Any] | None = None
    singleton_profile = "default"
    singleton_active = True
    shared: dict[str, Any] = {}
    memo: dict[str, str] = {}
    failures: set[str] = set()
    for profile_index, (profile_name, home_path) in enumerate(profiles):
        # Every profile, including the active one, is read through an immutable snapshot.
        # This keeps quota reads from pruning, refreshing, or persisting any auth.json.
        try:
            # File and Keychain reads block, so they run off the event loop that serves Desktop.
            snapshots = await asyncio.to_thread(
                _snapshot_pool_for_profile, credential_module, provider, home_path,
                own=profile_index == 0, memo=memo,
            )
        except Exception as error:
            failures.add(_failure_name(error))
            continue
        if snapshots is None:
            continue
        # Only Anthropic responses carry the unified headers Hermes records.
        header_records = await asyncio.to_thread(_read_header_records, home_path) if provider == "anthropic" else None
        try:
            envelope = await _collect_usage_from_snapshots(
                provider, snapshots, label, shared, active=profile_index == 0, force=force,
                header_records=header_records,
            )
        except Exception as error:
            failures.add(_failure_name(error))
            continue
        if envelope.get("failure"):
            failures.add(str(envelope["failure"]))
        for account in envelope.get("accounts", []):
            entry_id = account.get("entry_id")
            if entry_id is None:
                # Shared singleton/Keychain fallback: report once, from the backend's own home.
                if profile_index == 0 and singleton_account is None:
                    singleton_account = account
                    singleton_profile = profile_name
                    singleton_active = bool(account.get("active"))
                continue
            if entry_id in accounts_by_id:
                # The same entry listed by another profile: its reading may be the better one (e.g. only
                # that profile's home recorded headers for it). Keep the first profile's row and state.
                _adopt_better_reading(accounts_by_id[entry_id], account)
                continue
            accounts_by_id[entry_id] = account
            order.append(entry_id)
            entry_profile[entry_id] = profile_name
            entry_active[entry_id] = profile_index == 0 and bool(account.get("active"))
    if provider == "anthropic" and not failures:
        # Every profile's pool was read, so an id missing from all of them was removed.
        live_keys = {f"{provider}:{entry_id}" for entry_id in order}
        for key in [key for key in _emails if key.startswith(f"{provider}:") and key not in live_keys]:
            del _emails[key]
        await _limited_call(_prune_stored_emails, _email_store_path(), provider, live_keys)
    pool_size = len(order)
    order = _merge_same_account(order, accounts_by_id, entry_active)
    accounts: list[dict[str, Any]] = []
    # Two pool entries can carry the same label (the same name given to two logins); the entry id
    # tells their rows apart. Ids are random pool keys, not secrets.
    label_counts = Counter(accounts_by_id[entry_id].get("account_label") for entry_id in order)
    for entry_id in order:
        account = dict(accounts_by_id[entry_id])
        account.pop("entry_id", None)
        if label_counts[account.get("account_label")] > 1:
            account["account_label"] = f"{account.get('account_label')} · {entry_id}"
        account["profile"] = entry_profile[entry_id]
        account["active"] = entry_active[entry_id]
        accounts.append(account)
    if singleton_account is not None:
        account = dict(singleton_account)
        account.pop("entry_id", None)
        account["profile"] = singleton_profile
        account["active"] = singleton_active
        accounts.insert(0, account)
    if not accounts and not failures:
        return None
    return {
        "pool_size": pool_size,
        "provider_label": label,
        "accounts": accounts,
        "failures": sorted(failures)[:4],
    }


def _reads_account_usage(provider: str, supported: set[str]) -> bool:
    """Whether Hermes can read *provider*'s usage: a built-in fetcher or a profile usage hook."""
    if provider in supported:
        return True
    try:
        profile = importlib.import_module("providers").get_provider_profile(provider)
        base_hook = importlib.import_module("providers.base").ProviderProfile.fetch_account_usage
    except Exception:
        return False
    return profile is not None and type(profile).fetch_account_usage is not base_hook


async def _collect_quota_sources(force: bool = False) -> dict[str, Any]:
    credential_module = importlib.import_module("agent.credential_pool")
    account_usage_module = importlib.import_module("agent.account_usage")
    registry = getattr(credential_module, "PROVIDER_REGISTRY", {})
    supported = set(getattr(account_usage_module, "_USAGE_FETCHERS", {}))
    deepseek_key, deepseek_source = _read_deepseek_credential()
    profiles = _enumerate_profiles()
    await asyncio.to_thread(_merge_stored_usage)

    providers: list[tuple[str, str]] = []
    for provider in sorted(set(registry) | supported):
        # A provider Hermes cannot read usage for would be a permanent n/a row.
        if not (deepseek_key if provider == "deepseek" else _reads_account_usage(provider, supported)):
            continue
        config = registry.get(provider)
        if config is not None and _is_local_only_provider(config):
            continue
        providers.append((provider, _provider_label(config, provider)))

    if deepseek_key and all(provider != "deepseek" for provider, _ in providers):
        providers.append(("deepseek", "DeepSeek"))

    known_rank = {"anthropic": 0, "openai-codex": 1, "deepseek": 2}
    providers.sort(key=lambda item: (known_rank.get(item[0], 3), item[0]))

    sources: dict[str, Any] = {}
    for provider, label in providers:
        if provider == "deepseek":
            # DeepSeek is key-based (DEEPSEEK_API_KEY resolved from env → root .env → the first
            # profile .env that holds it), not a credential-pool provider, so there is no pool to
            # aggregate across profiles here.
            snapshot = await _limited_call(_fetch_deepseek_balance, deepseek_key)
            sources[provider] = {
                "provider_label": label,
                "pool_size": 1 if deepseek_key else 0,
                "key_source": deepseek_source,
                "accounts": [{"account_label": "default", "active": True, "source": snapshot}],
            }
            continue
        source = await _collect_usage_provider_cross_profile(provider, profiles, label, force)
        if source is None:
            continue
        accounts = source.get("accounts", [])
        resolved = any(account.get("source") is not None for account in accounts)
        # Keep dropping a provider that is simply unconfigured (empty pool, no snapshot,
        # no failure). A provider whose resolution *failed* stays in the payload as n/a
        # with its failure names, so a footer "n/a" is never indistinguishable from a
        # silently swallowed error.
        if source.get("pool_size") == 0 and not resolved and not source.get("failures"):
            continue
        sources[provider] = source
    return sources


async def _cached(cache: TTLCache, lock: asyncio.Lock, fresh: int, builder: Callable[[], Any]) -> dict[str, Any]:
    now = time.monotonic()
    if not fresh:
        cached = cache.get(now=now)
        if cached is not None:
            return cached
    async with lock:
        now = time.monotonic()
        if not fresh:
            cached = cache.get(now=now)
            if cached is not None:
                return cached
        value = builder()
        if inspect.isawaitable(value):
            value = await value
        return cache.set(value, now=time.monotonic())


@router.get("/workers")
async def get_workers(fresh: int = Query(default=0, ge=0, le=1)) -> dict[str, Any]:
    return await _cached(_workers_cache, _workers_lock, fresh, lambda: asyncio.to_thread(_build_workers_payload))


@router.get("/quotas")
async def get_quotas(
    fresh: int = Query(default=0, ge=0, le=1), force: int = Query(default=0, ge=0, le=1)
) -> dict[str, Any]:
    """``fresh`` skips the payload cache; ``force`` also re-reads accounts inside their refetch interval."""
    async def build() -> dict[str, Any]:
        sources = await _collect_quota_sources(force=bool(force))
        return build_quotas_response(sources, now=int(time.time()))

    return await _cached(_quotas_cache, _quotas_lock, fresh or force, build)


POOL_SYNC_COMMAND = "claude-pool-sync"


def _pool_sync_program() -> str | None:
    """Path of the sync CLI: on ``PATH``, else in the folders it is installed into.

    The Desktop backend's ``PATH`` may lack ``~/.local/bin`` and the Hermes ``bin`` folder.
    """
    found = shutil.which(POOL_SYNC_COMMAND)
    if found:
        return found
    for folder in (_hermes_home() / "bin", Path.home() / ".local" / "bin"):
        candidate = folder / POOL_SYNC_COMMAND
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _run_pool_sync_status() -> StatusRun:
    """Run ``claude-pool-sync status --json`` (read-only); its stderr is dropped, since it may name accounts."""
    program = _pool_sync_program()
    if program is None:
        return StatusRun(failure=f"{POOL_SYNC_COMMAND} not found")
    try:
        completed = subprocess.run(
            [program, "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return StatusRun(failure=f"timed out after {TIMEOUT_S} s")
    except OSError as error:
        return StatusRun(failure=f"could not start ({_failure_name(error)})")
    return StatusRun(returncode=completed.returncode, stdout=completed.stdout)


@router.get("/pool-sync")
async def get_pool_sync() -> dict[str, Any]:
    """Shared and local account counts of the shared Claude pool; read when the Quotas menu opens."""
    async def build() -> dict[str, Any]:
        run = await asyncio.to_thread(_run_pool_sync_status)
        return build_pool_sync_response(run, now=int(time.time()))

    return await _cached(_pool_sync_cache, _pool_sync_lock, 0, build)
