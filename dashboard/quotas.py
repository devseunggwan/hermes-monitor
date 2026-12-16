"""Pure account-usage transformations for Hermes Monitor."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

# Exception class names only: a raw message could carry a token, an absolute home path or a URL.
_SAFE_FAILURE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,59}")
# The one place an email may appear: the account's sign-in address, shown so its row tells which login it is.
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,63}")

FIVE_HOURS_S = 5 * 3600
ONE_WEEK_S = 7 * 86400
# Published Codex window lengths, keyed by normalized label: agent.account_usage labels Codex
# windows "Session" / "Weekly" by their limit_window_seconds. Other providers carry no such contract.
_CODEX_WINDOW_SECONDS = {"session": FIVE_HOURS_S, "weekly": ONE_WEEK_S}
# A bench's reset and the hit window's own reset come from separate responses; allow for drift.
RESET_MATCH_TOLERANCE_S = 15 * 60
# The first slice of a window extrapolates from too little usage to mean anything.
PACE_MIN_ELAPSED_FRACTION = 0.05


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _epoch(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp())
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _label_key(value: Any) -> str:
    return str(value or "").lower().replace("-", "_").replace(" ", "_")


def _window(raw: Any, label: str | None = None, seconds: int | None = None) -> dict[str, Any] | None:
    source_label = _value(raw, "label")
    used = _value(raw, "used_percent")
    try:
        percent = float(used)
    except (TypeError, ValueError, OverflowError):
        return None
    window = {"label": label or str(source_label or ""), "used_percent": percent, "reset_at": _epoch(_value(raw, "reset_at"))}
    if seconds is not None:
        window["window_seconds"] = seconds
    return window


def _pace(window: Mapping[str, Any], now: int) -> dict[str, Any] | None:
    """Share of the window elapsed, and when usage at the rate so far runs out if before reset."""
    seconds, reset_at, used = window.get("window_seconds"), window.get("reset_at"), window.get("used_percent")
    if not isinstance(seconds, int) or not isinstance(reset_at, int) or not isinstance(used, float):
        return None
    elapsed = seconds - (reset_at - now)
    if elapsed < seconds * PACE_MIN_ELAPSED_FRACTION or elapsed > seconds:
        return None
    pace: dict[str, Any] = {"expected_percent": round(elapsed / seconds * 100, 1), "exhausts_at": None}
    remaining = reset_at - now
    # Compared without dividing: a near-zero percentage would overflow the projected time.
    if 0 < used < 100 and (100 - used) * elapsed < used * remaining:
        pace["exhausts_at"] = now + int((100 - used) * elapsed / used)
    return pace


def _with_pace(window: dict[str, Any], now: int) -> dict[str, Any]:
    pace = _pace(window, now)
    return {**window, "pace": pace} if pace is not None else window


# Display labels of the five-hour and weekly rows, for providers whose quota is exactly those two windows.
_EXHAUSTED_ROWS = {"claude": ("5h", "week"), "codex": ("Session", "Weekly")}


def _hit_window_seconds(until: int, now: int, held: list[dict[str, Any]]) -> int | None:
    """Length of the window whose limit Hermes benched the account on, or ``None`` when unknown.

    A bench resetting more than five hours out can only be the weekly limit. Closer than that, either
    window fits, so the pre-bench reading decides: the window whose own reset matches the bench's.
    """
    if until - now > FIVE_HOURS_S:
        return ONE_WEEK_S
    matches = {
        window.get("window_seconds")
        for window in held
        if isinstance(window.get("reset_at"), int) and abs(window["reset_at"] - until) <= RESET_MATCH_TOLERANCE_S
    }
    return matches.pop() if len(matches) == 1 else None


def _exhausted_windows(
    provider_id: str, until: int, now: int | None, held: list[dict[str, Any]], benched_at: Any = None
) -> list[dict[str, Any]]:
    """Rows for an account Hermes benched until *until* when no later reading is held.

    A weekly-exhausted account cannot spend its session window, so once a full session has passed
    since the bench that row reads 0% (before that, pre-bench usage may remain and it carries none);
    the row appears only when the held reading had a session window, since some plans have none. A
    session-exhausted account's weekly figure is unknown without a reading, so it carries none. When
    the limit that was hit cannot be told, neither row claims a figure and both show the bench's reset.
    """
    labels = _EXHAUSTED_ROWS.get(provider_id)
    if labels is None or now is None:
        return [{"label": "limit", "used_percent": 100.0, "reset_at": until}]
    session, week = labels
    hit = _hit_window_seconds(until, now, held)
    if hit == ONE_WEEK_S:
        if not any(window.get("window_seconds") == FIVE_HOURS_S for window in held):
            return [{"label": week, "used_percent": 100.0, "reset_at": until, "window_seconds": ONE_WEEK_S}]
        drained = isinstance(benched_at, (int, float)) and now - benched_at >= FIVE_HOURS_S
        session_row, week_row = (0.0 if drained else None, None), (100.0, until)
    elif hit == FIVE_HOURS_S:
        session_row, week_row = (100.0, until), (None, None)
    else:
        session_row, week_row = (None, until), (None, until)
    return [
        {"label": session, "used_percent": session_row[0], "reset_at": session_row[1], "window_seconds": FIVE_HOURS_S},
        {"label": week, "used_percent": week_row[0], "reset_at": week_row[1], "window_seconds": ONE_WEEK_S},
    ]


def _windows(snapshot: Any) -> list[Any]:
    raw = _value(snapshot, "windows", [])
    if isinstance(raw, Mapping):
        return [dict(value, label=_value(value, "label", key)) if isinstance(value, Mapping) else value for key, value in raw.items()]
    return list(raw) if isinstance(raw, (list, tuple)) else []


def reading_record(snapshot: Any) -> dict[str, Any] | None:
    """Plain-JSON copy of a usage reading with only the fields the transforms read.

    Kept on disk so a held reading outlives the process; the transforms accept it like the live
    snapshot. ``None`` when the reading has no usable window (nothing worth holding).
    """
    if snapshot is None or isinstance(snapshot, BaseException):
        return None
    windows = []
    for item in _windows(snapshot):
        try:
            used = float(_value(item, "used_percent"))
        except (TypeError, ValueError, OverflowError):
            continue
        windows.append({"label": str(_value(item, "label") or ""), "used_percent": used, "reset_at": _epoch(_value(item, "reset_at"))})
    if not windows:
        return None
    plan = _value(snapshot, "plan")
    return {"plan": plan if isinstance(plan, str) else None, "windows": windows}


# Window names in Anthropic's ``anthropic-ratelimit-unified-<window>-*`` response headers, mapped to
# the labels agent.account_usage gives the same windows.
_HEADER_WINDOW_LABELS = {"5h": "five_hour", "7d": "seven_day"}
READING_ORIGIN_HEADERS = "response_headers"


def header_reading(record: Any) -> dict[str, Any] | None:
    """Usage reading built from a Hermes record of Anthropic's unified rate-limit response headers.

    The record keeps, per window, a utilization fraction (``0.48`` = 48 %), its reset epoch and the
    time Hermes received it. Returns the reading shape the transforms accept, plus ``received_at``,
    or ``None`` when the record has no usable window. Hermes keeps a window a later response omitted
    with its older receive time, so ``received_at`` is the oldest receive time among windows that had
    not reset by the newest response: a reading counts as taken after a bench only when every current
    window in it was. Percentages keep full precision so that 99.99 %
    does not read as a hit limit; the renderer rounds. ``mixed_receive_times`` marks a reading whose
    windows arrived at different times, which gets no pace.
    """
    raw = _value(record, "windows")
    if not isinstance(raw, Mapping):
        return None
    windows = []
    received = []
    for name, values in raw.items():
        if not isinstance(values, Mapping):
            continue
        try:
            fraction = float(values.get("utilization"))
        except (TypeError, ValueError, OverflowError):
            continue
        if fraction != fraction or fraction in (float("inf"), float("-inf")):
            continue
        reset_at = _epoch(values.get("reset"))
        windows.append({
            "label": _HEADER_WINDOW_LABELS.get(str(name), str(name)),
            "used_percent": fraction * 100,
            "reset_at": reset_at,
        })
        captured_at = _epoch(values.get("captured_at"))
        if captured_at is not None:
            received.append((captured_at, reset_at))
    if not windows or not received:
        return None
    newest = max(captured for captured, _ in received)
    # A window that had already reset by the newest response is shown as reset, not as a current
    # figure, so its old receive time does not age the reading.
    current = [captured for captured, reset_at in received if reset_at is None or reset_at > newest]
    reading = {"plan": None, "windows": windows, "received_at": min(current) if current else newest}
    if len({captured for captured, _ in received}) > 1:
        # Windows received at different times: one receive time cannot date them all for pace.
        reading["mixed_receive_times"] = True
    return reading


def _claude(source: Any) -> dict[str, Any]:
    if source is None or isinstance(source, BaseException):
        return {"id": "claude", "label": "Claude", "status": "n/a", "windows": []}
    indexed = {_label_key(_value(item, "label", "")): item for item in _windows(source)}
    # agent.account_usage labels Claude windows "Current session" (five_hour) and "Current week" (seven_day)
    five = next((item for key, item in indexed.items() if key in {"five_hour", "5_hour", "5h", "current_session", "session"}), None)
    week = next((item for key, item in indexed.items() if key in {"seven_day", "7_day", "week", "weekly", "current_week"}), None)
    # Anthropic may omit either window (five_hour has come back null with only seven_day set).
    normalized = [
        window
        for window in (_window(five, "5h", FIVE_HOURS_S), _window(week, "week", ONE_WEEK_S))
        if window is not None
    ]
    if not normalized:
        return {"id": "claude", "label": "Claude", "status": "n/a", "windows": []}
    return {"id": "claude", "label": "Claude", "status": "ok", "windows": normalized}


def _codex(source: Any) -> dict[str, Any]:
    if source is None or isinstance(source, BaseException):
        return {"id": "codex", "label": "Codex", "status": "n/a", "windows": []}
    normalized = [_window(item, seconds=_CODEX_WINDOW_SECONDS.get(_label_key(_value(item, "label")))) for item in _windows(source)]
    if not normalized or any(item is None for item in normalized):
        return {"id": "codex", "label": "Codex", "status": "n/a", "windows": []}
    return {"id": "codex", "label": "Codex", "status": "ok", "windows": normalized}


def _deepseek(source: Any) -> dict[str, Any]:
    unavailable = {"id": "deepseek", "label": "DeepSeek", "status": "n/a", "balance": None, "windows": []}
    if source is None or isinstance(source, BaseException) or not isinstance(source, Mapping):
        return unavailable
    balances = source.get("balance_infos")
    if source.get("is_available") is False or not isinstance(balances, list) or not balances:
        return unavailable
    first = balances[0]
    if not isinstance(first, Mapping):
        return unavailable
    try:
        amount = float(first["total_balance"])
        currency = str(first["currency"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return unavailable
    return {"id": "deepseek", "label": "DeepSeek", "status": "ok", "balance": {"currency": currency, "amount": amount}, "windows": []}


def _generic(source: Any, provider_id: str, label: str) -> dict[str, Any]:
    unavailable = {"id": provider_id, "label": label, "status": "n/a", "windows": []}
    if source is None or isinstance(source, BaseException):
        return unavailable
    normalized = [_window(item) for item in _windows(source)]
    if not normalized or any(item is None for item in normalized):
        return unavailable
    return {"id": provider_id, "label": label, "status": "ok", "windows": normalized}


def _limit_reached(windows: list[dict[str, Any]], now: int | None, held: bool) -> bool:
    """A window at 100% that has not reset yet. A reset time is needed to tell that about
    *held* figures: without one the window may have emptied since they were read."""

    def still_full(window: dict[str, Any]) -> bool:
        reset_at = window.get("reset_at")
        if reset_at is None:
            return not held
        return now is None or reset_at > now

    return any(window["used_percent"] >= 100 and still_full(window) for window in windows)


def _account(raw: Any, transform: Any, index: int, now: int | None = None) -> dict[str, Any]:
    metadata = raw if isinstance(raw, Mapping) and "source" in raw else {"source": raw, "account_label": "default", "active": True}
    source = metadata.get("source")
    normalized = transform(source)
    label = metadata.get("account_label")
    if not isinstance(label, str) or not label.strip() or "@" in label:
        label = f"account {index + 1}"
    plan = _value(source, "plan")
    if not isinstance(plan, str) or "@" in plan or len(plan) > 80:
        plan = None
    status, windows = normalized["status"], normalized.get("windows", [])
    exhausted_until = _epoch(metadata.get("exhausted_until"))
    stale_since = _epoch(metadata.get("stale_since"))
    read_at, benched_at = _value(metadata, "read_at"), _value(metadata, "benched_at")
    if isinstance(read_at, (int, float)) and isinstance(benched_at, (int, float)):
        # Both times known: the held reading is superseded only if it was taken before the bench.
        superseded = read_at < benched_at
    else:
        superseded = stale_since is not None
    estimated = False
    if exhausted_until is not None and (status == "n/a" or superseded):
        # Hermes benched this account on a quota 429 until a known reset, and the held figures
        # predate that bench (or there are none). A reading taken after the bench wins, even cached.
        stale_since = None
        status, windows = "exhausted", _exhausted_windows(normalized["id"], exhausted_until, now, windows, benched_at)
        # These rows come from the bench, not from a usage reading; the menu must not show them as measured.
        estimated = True
    if status == "ok" and _limit_reached(windows, now, held=stale_since is not None):
        # A window read at 100% is a hit limit whether or not Hermes has benched the account; usage
        # cannot fall before that window resets, so held figures still tell it while the reset is ahead.
        stale_since = None
        status = "exhausted"
    result = {
        "account_label": label,
        "plan": plan,
        "active": bool(metadata.get("active")),
        "status": status,
        "windows": windows,
        "balance": normalized.get("balance"),
    }
    # Pace is taken at the moment the figures were read: a reading reused inside the refetch interval
    # is older than now. Figures held after a failed read (stale) get no pace at all.
    if status == "ok" and stale_since is None and now is not None:
        sampled_at = int(read_at) if isinstance(read_at, (int, float)) and read_at <= now else now
        result["windows"] = [_with_pace(window, sampled_at) for window in windows]
    if stale_since is not None and status == "ok":
        result["stale_since"] = stale_since
    if metadata.get("reading_origin") == READING_ORIGIN_HEADERS and status in ("ok", "exhausted") and not estimated:
        # Figures from the rate-limit headers of Hermes's last request on this account, not from the
        # usage API: say so and when.
        result["reading_origin"] = READING_ORIGIN_HEADERS
        if isinstance(read_at, (int, float)):
            result["reading_at"] = int(read_at)
        if now is not None and _value(source, "mixed_receive_times") is True:
            result["windows"] = [{k: v for k, v in window.items() if k != "pace"} for window in result["windows"]]
    if now is not None and status in ("ok", "exhausted") and not estimated:
        # A held reading can outlive a window's reset (header figures, or a usage-API reading reused
        # inside the refetch interval): mark such windows, whose figure is the one before that reset.
        result["windows"] = [
            {**{k: v for k, v in window.items() if k != "pace"}, "reset_passed": True}
            if isinstance(window.get("reset_at"), int) and window["reset_at"] <= now
            else window
            for window in result["windows"]
        ]
    if estimated:
        result["estimated"] = True
    pool_entries = metadata.get("pool_entries")
    if isinstance(pool_entries, int) and not isinstance(pool_entries, bool) and pool_entries > 1:
        result["pool_entries"] = pool_entries
    profile = metadata.get("profile")
    if isinstance(profile, str) and profile.strip() and "@" not in profile and len(profile) <= 64:
        result["profile"] = profile.strip()
    email = metadata.get("account_email")
    if isinstance(email, str) and _EMAIL.fullmatch(email.strip()):
        result["account_email"] = email.strip()
    return result


def _provider(source: Any, transform: Any, *, key_source: bool = False, now: int | None = None) -> dict[str, Any]:
    envelope = source if isinstance(source, Mapping) and isinstance(source.get("accounts"), list) else None
    raw_accounts = envelope["accounts"] if envelope is not None else [source]
    accounts = [_account(raw, transform, index, now) for index, raw in enumerate(raw_accounts)]
    active = next((account for account in accounts if account["active"]), None)
    identity = transform(None)
    result = {
        "id": identity["id"],
        "label": identity["label"],
        "status": active["status"] if active else "n/a",
        "account_label": active["account_label"] if active else None,
        "plan": active["plan"] if active else None,
        "pool_size": int(envelope.get("pool_size", 0)) if envelope is not None else 0,
        "windows": active["windows"] if active else [],
        "accounts": accounts,
    }
    if identity["id"] == "deepseek":
        result["balance"] = active["balance"] if active else None
    if key_source:
        source_name = envelope.get("key_source") if envelope is not None else None
        result["key_source"] = source_name if isinstance(source_name, str) and "@" not in source_name else None
    failures = envelope.get("failures") if envelope is not None else None
    if isinstance(failures, (list, tuple)):
        safe = sorted({str(item) for item in failures if isinstance(item, str) and _SAFE_FAILURE.fullmatch(item)})
        if safe:
            result["failures"] = safe[:4]
    return result


def build_quotas_response(sources: Mapping[str, Any], *, now: int) -> dict[str, Any]:
    """Build a secret-free payload for every active remote provider."""
    known = {
        "anthropic": (_claude, False),
        "openai-codex": (_codex, False),
        "deepseek": (_deepseek, True),
    }
    known_rank = {"anthropic": 0, "openai-codex": 1, "deepseek": 2}
    providers = []
    for provider_id in sorted(sources, key=lambda item: (known_rank.get(item, 3), item)):
        source = sources.get(provider_id)
        envelope = source if isinstance(source, Mapping) else {}
        if provider_id in known:
            transform, include_key_source = known[provider_id]
        else:
            raw_label = envelope.get("provider_label")
            label = (
                raw_label
                if isinstance(raw_label, str) and raw_label.strip() and "@" not in raw_label
                else provider_id.replace("-", " ").title()
            )
            transform = lambda value, item=provider_id, name=label[:80]: _generic(value, item, name)
            include_key_source = False
        providers.append(_provider(source, transform, key_source=include_key_source, now=int(now)))
    return {
        "generated_at": int(now),
        "providers": providers,
    }
