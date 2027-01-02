from __future__ import annotations

"""Discord API safety guard for production stability.

This guard addresses the exact log patterns seen in production:

- repeated audit-log 429s
- transient Discord 5xx/no-healthy-upstream errors while sending modlogs
- bursty channel edits during ticket close/rename flows
- concurrent single-message GET bursts from recovery/runtime owners

It does not change business rules. It serializes and retries Discord API calls in
places where Discord itself is telling us to slow down. Security-critical AntiNuke
audit reads remain serialized and honor real 429 backoff, but they do not sit behind
the generic six-second spacing used for non-urgent audit lookups.
"""

import asyncio
import os
import time
from collections import defaultdict, deque
from typing import Any, AsyncIterator, DefaultDict, Optional

import discord

from stoney_verify.startup_recovery_coordinator import (
    wait_for_startup_recovery_quiet_period,
)

_PATCHED = False
_ORIGINAL_GUILD_AUDIT_LOGS = None
_AUDIT_LOCKS: DefaultDict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_AUDIT_LAST_CALL: dict[int, float] = {}
_AUDIT_LAST_RATE_LIMIT: dict[int, float] = {}
_AUDIT_429_STRIKES: dict[int, int] = {}
_CHANNEL_EDIT_LOCKS: DefaultDict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_CHANNEL_LAST_EDIT: dict[int, float] = {}

# Discloud enforces a process-wide Discord API ceiling (currently observed as
# 300 requests / 30 seconds). discord.py protects Discord route buckets, but it
# cannot protect a hosting-provider aggregate counter spanning unrelated routes.
# Recovery-only callers reserve conservatively weighted request slots here so
# startup work leaves headroom for normal moderation, interactions, and status
# traffic instead of consuming the entire process budget.
_RECOVERY_REST_WINDOW_SECONDS = 30.0
_RECOVERY_REST_LOOP: asyncio.AbstractEventLoop | None = None
_RECOVERY_REST_LOCK: asyncio.Lock | None = None
_RECOVERY_REST_RESERVED_AT: deque[float] = deque()
_RECOVERY_REST_WAITERS = 0

# Single-message fetches use Discord's same /channels/{channel}/messages/{id}
# route family. Multiple owners can otherwise collide on one channel bucket or
# duplicate the same message GET concurrently. Keep this state process-wide and
# loop-local, exactly like the recovery budget state above.
_MESSAGE_FETCH_LOOP: asyncio.AbstractEventLoop | None = None
_MESSAGE_FETCH_LOCKS: dict[int, asyncio.Lock] = {}
_MESSAGE_FETCH_INFLIGHT: dict[tuple[int, int], asyncio.Task[Any]] = {}
_MESSAGE_FETCH_COALESCED = 0

# Interaction priority over recovery traffic.
#
# Every Discord-facing recovery path in the bot reserves through
# reserve_recovery_discord_rest_requests() before issuing REST work, while
# live interaction callbacks flow around that budget entirely. Without an
# explicit priority signal, a saturated recovery queue (minutes of paced
# history/archived scans after a restart) leaves a member's press competing
# for the same event loop and HTTP client with no way to jump the queue —
# the 2026-12-31 incident, where the owner's presses in a live panel went
# unacknowledged past the 2.5s watchdog window while the Lobby reconcile
# was still running. The component runtime stamps every interaction ingress
# here (one monotonic write, never blocking); recovery reservations then
# yield — outside the budget lock — while interaction traffic is in flight
# or was seen within the quiet window, and resume when the server is quiet.
# The budget numbers themselves do not change: the total request rate can
# only go down, never up, so the host-ceiling protection stays intact.
_INTERACTION_LAST_ACTIVITY_AT = 0.0
_INTERACTION_INFLIGHT = 0
_INTERACTION_YIELD_COUNT = 0
_INTERACTION_YIELDED_SECONDS = 0.0

# Global Discord rate-limit circuit breaker.
#
# A route-level 429 is one caller being told to slow down; a GLOBAL 429
# ("You are being blocked from accessing our API temporarily due to
# exceeding global rate limits", 2027-01-01 incident) is Discord rejecting
# the token's traffic wholesale — including the FIRST response to every
# live interaction, so no amount of interaction priority can save a press
# while the block stands. Every continued background request during the
# block is another hit against a blocked token and can only prolong it.
# This breaker is therefore process-wide and shared: the first global 429
# seen by ANY guarded path (audit logs, sends, channel edits) trips it,
# recovery/background reservations wait it out instead of firing, and the
# pause escalates exponentially across consecutive trips (45s, 90s, 180s,
# ... capped) instead of retrying on a fixed metronome. A guarded audit
# call that completes cleanly proves Discord is answering again and
# resets the escalation.
_GLOBAL_429_STRIKES = 0
_GLOBAL_429_UNTIL = 0.0
_GLOBAL_429_TRIPS = 0


def _global_429_base_seconds() -> float:
    return min(
        300.0,
        max(5.0, _env_float("DANK_GLOBAL_429_BASE_SECONDS", 45.0)),
    )


def _global_429_max_seconds() -> float:
    return min(
        3600.0,
        max(
            _global_429_base_seconds(),
            _env_float("DANK_GLOBAL_429_MAX_SECONDS", 900.0),
        ),
    )


def _is_global_rate_limit_error(error: BaseException) -> bool:
    """True only for Discord's token-wide block, not a per-route 429."""

    try:
        if bool(getattr(error, "is_global", False)):
            return True
        status = int(getattr(error, "status", 0) or 0)
        if status != 429:
            return False
        text = repr(error).lower()
        return any(
            marker in text
            for marker in (
                "global rate",
                "exceeding global",
                "being blocked from accessing",
            )
        )
    except Exception:
        return False


def note_global_rate_limit(error: BaseException | None = None) -> float:
    """Trip (or escalate) the global breaker. Returns the pause seconds."""

    global _GLOBAL_429_STRIKES
    global _GLOBAL_429_UNTIL
    global _GLOBAL_429_TRIPS

    _GLOBAL_429_STRIKES = max(0, int(_GLOBAL_429_STRIKES)) + 1
    _GLOBAL_429_TRIPS = max(0, int(_GLOBAL_429_TRIPS)) + 1
    base = _global_429_base_seconds()
    cooldown = min(
        _global_429_max_seconds(),
        base * (2 ** min(int(_GLOBAL_429_STRIKES) - 1, 20)),
    )
    if error is not None:
        cooldown = max(cooldown, _retry_after(error, 0.0))
        cooldown = min(_global_429_max_seconds(), cooldown)
    now = _recovery_rest_now()
    _GLOBAL_429_UNTIL = max(float(_GLOBAL_429_UNTIL or 0.0), now + cooldown)
    _warn(
        "global 429 circuit breaker tripped "
        f"strike={int(_GLOBAL_429_STRIKES)} pause={cooldown:.1f}s; "
        "recovery/background REST paused, interactions unaffected"
    )
    return cooldown


def note_global_rate_limit_cleared() -> None:
    """Reset escalation after a guarded call proves Discord answers again."""

    global _GLOBAL_429_STRIKES
    global _GLOBAL_429_UNTIL

    if int(_GLOBAL_429_STRIKES) > 0 or float(_GLOBAL_429_UNTIL or 0.0) > 0:
        _log("global 429 circuit breaker cleared after a clean Discord call")
    _GLOBAL_429_STRIKES = 0
    _GLOBAL_429_UNTIL = 0.0


def global_rate_limit_remaining() -> float:
    until = float(_GLOBAL_429_UNTIL or 0.0)
    if until <= 0:
        return 0.0
    return max(0.0, until - _recovery_rest_now())


def global_rate_limit_active() -> bool:
    return global_rate_limit_remaining() > 0.0


def global_rate_limit_snapshot() -> dict[str, int | float]:
    return {
        "active": int(global_rate_limit_active()),
        "remaining_seconds": round(global_rate_limit_remaining(), 3),
        "strikes": max(0, int(_GLOBAL_429_STRIKES)),
        "trips": max(0, int(_GLOBAL_429_TRIPS)),
    }


def _reset_global_rate_limit_state() -> None:
    global _GLOBAL_429_STRIKES
    global _GLOBAL_429_UNTIL
    global _GLOBAL_429_TRIPS

    _GLOBAL_429_STRIKES = 0
    _GLOBAL_429_UNTIL = 0.0
    _GLOBAL_429_TRIPS = 0


async def _wait_for_global_rate_limit(*, label: str) -> float:
    """Hold recovery/background work until Discord's global block lifts.

    Polls in bounded slices through the same fakeable sleep as the rest of
    the recovery budget, so a fresh trip during the wait extends the hold
    instead of the waiter firing into the block on a stale deadline.
    """

    waited = 0.0
    warned = False
    while True:
        remaining = global_rate_limit_remaining()
        if remaining <= 0:
            return waited
        if not warned:
            _warn(
                "recovery REST held by global 429 circuit breaker "
                f"label={label} remaining={remaining:.1f}s"
            )
            warned = True
        step = min(remaining, 5.0)
        await _recovery_rest_sleep(step)
        waited += step


# AntiNuke deliberately searches 50 recent entries for these high-risk actions.
# That request shape is the narrow contract that lets the existing API safety layer
# distinguish live security attribution from ordinary logging/diagnostic lookups
# without importing AntiNuke or creating another listener/runtime owner.
_SECURITY_PRIORITY_AUDIT_LIMIT = 50
_SECURITY_PRIORITY_AUDIT_ACTION_NAMES = frozenset(
    {
        "channel_create",
        "channel_update",
        "channel_delete",
        "role_delete",
        "ban",
        "kick",
        "member_prune",
        "role_update",
        "member_role_update",
        "member_update",
        "role_create",
        "bot_add",
        "webhook_create",
        "webhook_update",
        "webhook_delete",
    }
)


def _log(message: str) -> None:
    try:
        print(f"🧯 discord_api_safety {message}")
    except Exception:
        pass


def _warn(message: str) -> None:
    try:
        print(f"⚠️ discord_api_safety {message}")
    except Exception:
        pass


def _env_float(name: str, default: float) -> float:
    try:
        raw = str(os.getenv(name, "") or "").strip()
        if not raw:
            return float(default)
        return max(0.0, float(raw))
    except Exception:
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        raw = str(os.getenv(name, "") or "").strip()
        if not raw:
            return int(default)
        return max(0, int(raw))
    except Exception:
        return int(default)


def _recovery_rest_budget_per_30s() -> int:
    # Discloud's host-wide ceiling is stricter than discord.py's per-route
    # buckets. Recovery is optional background work; preserve most of the
    # observed 300/30s allowance for live interactions, moderation, command
    # responses, and unrelated runtime traffic. Clamp overrides as well so an
    # old deployment value cannot silently restore the unsafe 100+/30s burst.
    return max(
        20,
        min(
            60,
            _env_int("DANK_RECOVERY_DISCORD_REST_BUDGET_PER_30S", 40),
        ),
    )


def recovery_request_weight(limit: int, *, page_size: int = 100) -> int:
    """Conservatively reserve the maximum REST pages for a bounded iterator."""

    safe_limit = max(1, int(limit or 1))
    safe_page = max(1, int(page_size or 1))
    return max(1, (safe_limit + safe_page - 1) // safe_page)


def _recovery_rest_now() -> float:
    return time.monotonic()


async def _recovery_rest_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _interaction_priority_enabled() -> bool:
    raw = str(os.getenv("DANK_INTERACTION_PRIORITY_ENABLED", "") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _interaction_quiet_seconds() -> float:
    return min(
        30.0,
        max(0.25, _env_float("DANK_INTERACTION_PRIORITY_QUIET_SECONDS", 3.0)),
    )


def _interaction_max_yield_seconds() -> float:
    return min(
        120.0,
        max(1.0, _env_float("DANK_INTERACTION_PRIORITY_MAX_YIELD_SECONDS", 15.0)),
    )


def _interaction_poll_seconds() -> float:
    return min(
        0.5,
        max(0.01, _env_float("DANK_INTERACTION_PRIORITY_POLL_SECONDS", 0.05)),
    )


def _reset_interaction_priority_state() -> None:
    global _INTERACTION_INFLIGHT
    global _INTERACTION_LAST_ACTIVITY_AT
    global _INTERACTION_YIELD_COUNT
    global _INTERACTION_YIELDED_SECONDS

    _INTERACTION_LAST_ACTIVITY_AT = 0.0
    _INTERACTION_INFLIGHT = 0
    _INTERACTION_YIELD_COUNT = 0
    _INTERACTION_YIELDED_SECONDS = 0.0


def note_interaction_activity() -> None:
    """Stamp one live interaction ingress. Cheap, sync, never raises."""

    global _INTERACTION_LAST_ACTIVITY_AT

    try:
        _INTERACTION_LAST_ACTIVITY_AT = _recovery_rest_now()
    except Exception:
        pass


def begin_interaction_activity() -> None:
    global _INTERACTION_INFLIGHT

    _INTERACTION_INFLIGHT = max(0, int(_INTERACTION_INFLIGHT)) + 1
    note_interaction_activity()


def end_interaction_activity() -> None:
    global _INTERACTION_INFLIGHT

    note_interaction_activity()
    _INTERACTION_INFLIGHT = max(0, int(_INTERACTION_INFLIGHT) - 1)


class _InteractionActivityGuard:
    async def __aenter__(self) -> "_InteractionActivityGuard":
        begin_interaction_activity()
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        end_interaction_activity()
        return False


def interaction_activity_guard() -> _InteractionActivityGuard:
    """Mark an interaction handler as in flight for recovery yielding."""

    return _InteractionActivityGuard()


def interaction_traffic_active() -> bool:
    """True while an interaction is in flight or arrived within the quiet window."""

    if int(_INTERACTION_INFLIGHT) > 0:
        return True
    last = float(_INTERACTION_LAST_ACTIVITY_AT or 0.0)
    if last <= 0:
        return False
    idle = _recovery_rest_now() - last
    # A negative idle means the stamp came from a different clock reading
    # (only possible when tests fake the monotonic clock); it is not live
    # traffic and must never hold recovery hostage.
    return 0.0 <= idle < _interaction_quiet_seconds()


async def _wait_for_interaction_priority(*, label: str) -> float:
    """Yield recovery capacity while live interaction traffic is active.

    Sleeps outside the budget lock and returns the seconds spent yielding.
    The wait is capped per reservation so a permanently busy server still
    lets recovery trickle one unit at a time instead of starving forever;
    every later reservation re-checks, so under continuous load recovery
    advances in single units separated by full yield windows. A handler
    that (unusually) reserves recovery capacity while itself in flight is
    therefore delayed by at most the cap, never deadlocked.
    """

    global _INTERACTION_YIELD_COUNT
    global _INTERACTION_YIELDED_SECONDS

    if not _interaction_priority_enabled():
        return 0.0
    if not interaction_traffic_active():
        return 0.0

    started = _recovery_rest_now()
    deadline = started + _interaction_max_yield_seconds()
    poll = _interaction_poll_seconds()
    warned = False

    while interaction_traffic_active():
        remaining = deadline - _recovery_rest_now()
        if remaining <= 0:
            break
        if not warned:
            _log(
                "recovery yielding to live interaction traffic "
                f"label={label}"
            )
            warned = True
        await _recovery_rest_sleep(min(poll, remaining))

    waited = max(0.0, _recovery_rest_now() - started)
    if waited > 0:
        _INTERACTION_YIELD_COUNT += 1
        _INTERACTION_YIELDED_SECONDS += waited
    return waited


def _ensure_recovery_rest_budget_state() -> asyncio.Lock:
    global _RECOVERY_REST_LOOP
    global _RECOVERY_REST_LOCK
    global _RECOVERY_REST_WAITERS

    loop = asyncio.get_running_loop()
    if _RECOVERY_REST_LOOP is not loop:
        _RECOVERY_REST_LOOP = loop
        _RECOVERY_REST_LOCK = asyncio.Lock()
        _RECOVERY_REST_RESERVED_AT.clear()
        _RECOVERY_REST_WAITERS = 0

    assert _RECOVERY_REST_LOCK is not None
    return _RECOVERY_REST_LOCK


def recovery_discord_rest_budget_snapshot() -> dict[str, int | float]:
    now = _recovery_rest_now()
    cutoff = now - _RECOVERY_REST_WINDOW_SECONDS
    reserved = sum(1 for item in _RECOVERY_REST_RESERVED_AT if item > cutoff)
    last_activity = float(_INTERACTION_LAST_ACTIVITY_AT or 0.0)
    return {
        "budget_per_30s": _recovery_rest_budget_per_30s(),
        "reserved_in_window": reserved,
        "waiting": max(0, int(_RECOVERY_REST_WAITERS)),
        "window_seconds": _RECOVERY_REST_WINDOW_SECONDS,
        "interaction_inflight": max(0, int(_INTERACTION_INFLIGHT)),
        "interaction_active": int(interaction_traffic_active()),
        "interaction_idle_seconds": (
            round(now - last_activity, 3) if last_activity > 0 else -1.0
        ),
        "interaction_yield_count": int(_INTERACTION_YIELD_COUNT),
        "interaction_yielded_seconds": round(
            float(_INTERACTION_YIELDED_SECONDS),
            3,
        ),
        "global_429_active": int(global_rate_limit_active()),
        "global_429_remaining_seconds": round(
            global_rate_limit_remaining(),
            3,
        ),
        "global_429_strikes": max(0, int(_GLOBAL_429_STRIKES)),
    }


async def reserve_recovery_discord_rest_requests(
    weight: int = 1,
    *,
    label: str = "recovery",
) -> None:
    """Reserve conservative process-wide Discord REST capacity for recovery I/O.

    This does not replace discord.py's route-aware limiter. It protects the
    stricter hosting-provider aggregate request ceiling by pacing only bulk
    recovery paths that can otherwise span many unrelated Discord routes.
    """

    global _RECOVERY_REST_WAITERS

    safe_label = str(label or "recovery")[:120]

    # Recovery traffic is optional catch-up work. Keep it completely silent
    # during the cold-start quiet window so live Discord interactions and the
    # site health endpoint establish themselves before any historical REST work.
    await wait_for_startup_recovery_quiet_period()

    # Live presses and commands always win: while interaction traffic is in
    # flight or was seen within the quiet window, recovery waits here —
    # before consuming any budget — and only proceeds once the server has
    # been quiet (or the bounded yield cap forces a single-unit trickle).
    await _wait_for_interaction_priority(label=safe_label)

    # A global Discord block rejects even interaction first responses, and
    # every background request fired into it can only prolong it. Recovery
    # is optional work: it waits the block out here, at the one choke
    # point every recovery/background path already reserves through.
    await _wait_for_global_rate_limit(label=safe_label)

    budget = _recovery_rest_budget_per_30s()
    requested = max(1, min(int(weight or 1), budget))
    warned = False

    while True:
        lock = _ensure_recovery_rest_budget_state()
        wait_for = 0.0

        async with lock:
            now = _recovery_rest_now()
            cutoff = now - _RECOVERY_REST_WINDOW_SECONDS
            while _RECOVERY_REST_RESERVED_AT and _RECOVERY_REST_RESERVED_AT[0] <= cutoff:
                _RECOVERY_REST_RESERVED_AT.popleft()

            if len(_RECOVERY_REST_RESERVED_AT) + requested <= budget:
                _RECOVERY_REST_RESERVED_AT.extend([now] * requested)
                return

            oldest = _RECOVERY_REST_RESERVED_AT[0]
            wait_for = max(
                0.05,
                (oldest + _RECOVERY_REST_WINDOW_SECONDS) - now + 0.02,
            )

        if not warned:
            _warn(
                "recovery REST budget pacing "
                f"label={safe_label} weight={requested} wait={wait_for:.2f}s "
                f"budget={budget}/30s"
            )
            warned = True

        _RECOVERY_REST_WAITERS += 1
        try:
            await _recovery_rest_sleep(wait_for)
        finally:
            _RECOVERY_REST_WAITERS = max(0, _RECOVERY_REST_WAITERS - 1)


def _ensure_message_fetch_state() -> None:
    global _MESSAGE_FETCH_LOOP
    global _MESSAGE_FETCH_COALESCED

    loop = asyncio.get_running_loop()
    if _MESSAGE_FETCH_LOOP is loop:
        return

    _MESSAGE_FETCH_LOOP = loop
    _MESSAGE_FETCH_LOCKS.clear()
    _MESSAGE_FETCH_INFLIGHT.clear()
    _MESSAGE_FETCH_COALESCED = 0


def message_fetch_safety_snapshot() -> dict[str, int]:
    return {
        "channels": len(_MESSAGE_FETCH_LOCKS),
        "inflight": sum(
            1
            for task in _MESSAGE_FETCH_INFLIGHT.values()
            if task is not None and not task.done()
        ),
        "coalesced": max(0, int(_MESSAGE_FETCH_COALESCED)),
    }


async def fetch_message_with_api_safety(
    channel: Any,
    message_id: int,
    *,
    label: str = "message fetch",
    recovery: bool = False,
) -> Any:
    """Serialize one-message REST GETs by channel and coalesce duplicate IDs.

    Discord.py remains the authority for route-aware rate-limit retries. This
    helper only prevents multiple Dank Shield owners from creating avoidable
    same-channel bursts. Recovery callers can additionally reserve from the
    existing process-wide recovery budget so startup work still leaves headroom
    for live moderation and interactions.
    """

    global _MESSAGE_FETCH_COALESCED

    channel_id = int(getattr(channel, "id", 0) or 0)
    resolved_message_id = int(message_id or 0)
    if channel_id <= 0 or resolved_message_id <= 0:
        raise ValueError("channel and message IDs must be positive")

    _ensure_message_fetch_state()
    key = (channel_id, resolved_message_id)
    existing = _MESSAGE_FETCH_INFLIGHT.get(key)
    if existing is not None and not existing.done():
        _MESSAGE_FETCH_COALESCED += 1
        _log(
            "message fetch coalesced "
            f"label={str(label or 'message fetch')[:100]} "
            f"channel={channel_id} message={resolved_message_id}"
        )
        return await asyncio.shield(existing)

    async def _run() -> Any:
        if recovery:
            # Wait for aggregate recovery capacity *before* taking the channel
            # route lock. A slow startup budget must never block a live guarded
            # fetch that needs the same channel.
            await reserve_recovery_discord_rest_requests(
                1,
                label=(
                    "message fetch "
                    f"{str(label or 'recovery')[:90]} "
                    f"channel={channel_id}"
                ),
            )

        lock = _MESSAGE_FETCH_LOCKS.setdefault(channel_id, asyncio.Lock())
        async with lock:
            return await channel.fetch_message(resolved_message_id)

    task = asyncio.create_task(
        _run(),
        name=f"dank-safe-message-fetch-{channel_id}-{resolved_message_id}",
    )
    _MESSAGE_FETCH_INFLIGHT[key] = task

    def _cleanup(finished: asyncio.Task[Any]) -> None:
        if _MESSAGE_FETCH_INFLIGHT.get(key) is finished:
            _MESSAGE_FETCH_INFLIGHT.pop(key, None)
        if not any(
            fetch_key[0] == channel_id and not inflight.done()
            for fetch_key, inflight in _MESSAGE_FETCH_INFLIGHT.items()
        ):
            _MESSAGE_FETCH_LOCKS.pop(channel_id, None)

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def reserve_bulk_discord_rest_requests(
    weight: int = 1,
    *,
    label: str = "bulk_mutation",
) -> None:
    """Share the proven process-wide REST budget with bounded bulk mutations.

    The existing recovery budget deliberately keeps headroom below the hosting
    provider's aggregate ceiling. Reviewed bulk mutations use the same pool so
    startup recovery and admin-triggered rename bursts cannot independently
    consume that headroom at the same time.
    """

    await reserve_recovery_discord_rest_requests(
        weight,
        label=f"bulk:{str(label or 'mutation')[:100]}",
    )


def _audit_cooldown_seconds() -> float:
    return _env_float("DANK_AUDIT_LOG_COOLDOWN_SECONDS", 6.0)


def _audit_after_429_cooldown_seconds() -> float:
    return _env_float("DANK_AUDIT_LOG_429_COOLDOWN_SECONDS", 45.0)


def _audit_429_max_cooldown_seconds() -> float:
    return min(
        3600.0,
        max(
            _audit_after_429_cooldown_seconds(),
            _env_float("DANK_AUDIT_LOG_429_MAX_COOLDOWN_SECONDS", 600.0),
        ),
    )


def _audit_escalated_cooldown_seconds(guild_id: int) -> float:
    """Per-guild audit cooldown after consecutive 429s: 45, 90, 180, ...

    The pre-fix behaviour was a fixed 45s wait, so during Discord's
    2027-01-01 global block the audit path became a metronome firing one
    doomed request every 45.0s per guild indefinitely. Consecutive 429s
    now double the wait (capped); a clean call resets the guild's count.
    """

    strikes = max(0, int(_AUDIT_429_STRIKES.get(int(guild_id), 0) or 0))
    if strikes <= 0:
        return _audit_after_429_cooldown_seconds()
    return min(
        _audit_429_max_cooldown_seconds(),
        _audit_after_429_cooldown_seconds()
        * (2 ** min(strikes - 1, 20)),
    )


def _channel_edit_gap_seconds() -> float:
    return _env_float("DANK_CHANNEL_EDIT_GAP_SECONDS", 1.5)


def _send_retry_attempts() -> int:
    return max(1, min(5, _env_int("DANK_DISCORD_SEND_RETRY_ATTEMPTS", 3)))


def _is_retryable_discord_error(error: BaseException) -> bool:
    try:
        status = int(getattr(error, "status", 0) or 0)
        if status in {429, 500, 502, 503, 504}:
            return True
    except Exception:
        pass
    text = repr(error).lower()
    return any(
        marker in text
        for marker in (
            "no healthy upstream",
            "service unavailable",
            "temporarily unavailable",
            "gateway timeout",
            "bad gateway",
            "rate limited",
            "429",
            "503",
            "502",
            "504",
        )
    )


def _retry_after(error: BaseException, fallback: float) -> float:
    try:
        retry_after = getattr(error, "retry_after", None)
        if retry_after is not None:
            return max(float(retry_after), float(fallback))
    except Exception:
        pass
    return float(fallback)


def _audit_action_name(action: Any) -> str:
    name = getattr(action, "name", None)
    if name:
        return str(name).strip().lower()
    text = str(action or "").strip().lower()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text


def _is_security_priority_audit_request(kwargs: dict[str, Any]) -> bool:
    try:
        limit = int(kwargs.get("limit", 0) or 0)
    except Exception:
        limit = 0
    if limit < _SECURITY_PRIORITY_AUDIT_LIMIT:
        return False
    action_name = _audit_action_name(kwargs.get("action"))
    return action_name in _SECURITY_PRIORITY_AUDIT_ACTION_NAMES


async def _sleep_until_allowed(
    last_map: dict[int, float],
    key: int,
    gap_seconds: float,
) -> None:
    try:
        now = time.monotonic()
        last = float(last_map.get(int(key), 0.0) or 0.0)
        wait_for = (last + float(gap_seconds)) - now
        if wait_for > 0:
            await asyncio.sleep(wait_for)
    except Exception:
        pass


async def _guarded_audit_logs(
    self: discord.Guild,
    *args: Any,
    **kwargs: Any,
) -> AsyncIterator[Any]:
    """Serialize audit requests and back off after 429s.

    ``_dank_priority`` remains an internal escape hatch for future security callers
    and is consumed here before the request reaches discord.py. Current AntiNuke
    requests are also recognized by their 50-entry high-risk-action request shape.
    Priority requests skip only our artificial generic spacing; they still share the
    guild lock and still honor the post-429 cooldown.
    """

    if _ORIGINAL_GUILD_AUDIT_LOGS is None:
        return

    explicit_priority = bool(kwargs.pop("_dank_priority", False))
    priority = explicit_priority or _is_security_priority_audit_request(kwargs)
    guild_id = int(getattr(self, "id", 0) or 0)
    lock = _AUDIT_LOCKS[guild_id]
    async with lock:
        # While Discord's global block stands, do not fire at all: wait it
        # out through the shared breaker instead of spending the one
        # request the fixed cooldown used to allow every 45s.
        await _wait_for_global_rate_limit(label=f"audit logs guild={guild_id}")

        now = time.monotonic()
        last_429 = float(_AUDIT_LAST_RATE_LIMIT.get(guild_id, 0.0) or 0.0)
        if last_429 > 0:
            wait_429 = (
                last_429 + _audit_escalated_cooldown_seconds(guild_id)
            ) - now
            if wait_429 > 0:
                _warn(
                    "audit-log cooldown after 429 "
                    f"guild={guild_id} wait={wait_429:.1f}s"
                )
                await asyncio.sleep(wait_429)

        if not priority:
            await _sleep_until_allowed(
                _AUDIT_LAST_CALL,
                guild_id,
                _audit_cooldown_seconds(),
            )
        _AUDIT_LAST_CALL[guild_id] = time.monotonic()

        try:
            iterator = _ORIGINAL_GUILD_AUDIT_LOGS(self, *args, **kwargs)
            async for entry in iterator:
                yield entry
        except discord.HTTPException as e:
            status = int(getattr(e, "status", 0) or 0)
            if status == 429 or "429" in repr(e):
                _AUDIT_LAST_RATE_LIMIT[guild_id] = time.monotonic()
                _AUDIT_429_STRIKES[guild_id] = (
                    max(0, int(_AUDIT_429_STRIKES.get(guild_id, 0) or 0)) + 1
                )
                if _is_global_rate_limit_error(e):
                    note_global_rate_limit(e)
                _warn(
                    "audit-log 429 captured "
                    f"guild={guild_id}; callers will use fallback/cached data"
                )
                return
            raise
        else:
            # A full clean read proves Discord is answering again: reset
            # this guild's escalation and the shared global breaker.
            if _AUDIT_429_STRIKES.pop(guild_id, 0):
                _AUDIT_LAST_RATE_LIMIT.pop(guild_id, None)
            note_global_rate_limit_cleared()


async def _retrying_send(
    original,
    self: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    attempts = _send_retry_attempts()
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return await original(self, *args, **kwargs)
        except Exception as e:
            last_error = e
            if _is_global_rate_limit_error(e):
                # Sends stay interaction-priority and keep their own retry
                # behaviour, but the trip is recorded so recovery/background
                # work pauses instead of prolonging the block.
                note_global_rate_limit(e)
            if attempt >= attempts or not _is_retryable_discord_error(e):
                raise
            wait_for = _retry_after(e, min(2.0 * attempt, 8.0))
            channel_id = getattr(self, "id", "unknown")
            _warn(
                "send retry "
                f"channel={channel_id} attempt={attempt}/{attempts} "
                f"wait={wait_for:.1f}s error={type(e).__name__}"
            )
            await asyncio.sleep(wait_for)
    if last_error is not None:
        raise last_error
    return None


async def _retrying_channel_edit(
    original,
    self: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    channel_id = int(getattr(self, "id", 0) or 0)
    lock = _CHANNEL_EDIT_LOCKS[channel_id]
    async with lock:
        await _sleep_until_allowed(
            _CHANNEL_LAST_EDIT,
            channel_id,
            _channel_edit_gap_seconds(),
        )
        _CHANNEL_LAST_EDIT[channel_id] = time.monotonic()
        attempts = 3
        last_error: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            try:
                return await original(self, *args, **kwargs)
            except Exception as e:
                last_error = e
                if _is_global_rate_limit_error(e):
                    note_global_rate_limit(e)
                if attempt >= attempts or not _is_retryable_discord_error(e):
                    raise
                wait_for = _retry_after(e, min(2.0 * attempt, 8.0))
                _warn(
                    "channel edit retry "
                    f"channel={channel_id} attempt={attempt}/{attempts} "
                    f"wait={wait_for:.1f}s error={type(e).__name__}"
                )
                await asyncio.sleep(wait_for)
        if last_error is not None:
            raise last_error
    return None


def _patch_send_method(cls: Any, attr_name: str = "send") -> None:
    original = getattr(cls, attr_name, None)
    if not callable(original) or getattr(
        original,
        "_discord_api_safety_wrapped",
        False,
    ):
        return

    async def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        return await _retrying_send(original, self, *args, **kwargs)

    try:
        setattr(_wrapped, "_discord_api_safety_wrapped", True)
    except Exception:
        pass
    setattr(cls, attr_name, _wrapped)


def _patch_edit_method(cls: Any, attr_name: str = "edit") -> None:
    original = getattr(cls, attr_name, None)
    if not callable(original) or getattr(
        original,
        "_discord_api_safety_wrapped",
        False,
    ):
        return

    async def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        return await _retrying_channel_edit(original, self, *args, **kwargs)

    try:
        setattr(_wrapped, "_discord_api_safety_wrapped", True)
    except Exception:
        pass
    setattr(cls, attr_name, _wrapped)


def install_discord_api_safety() -> None:
    global _PATCHED, _ORIGINAL_GUILD_AUDIT_LOGS
    if _PATCHED:
        return

    original_audit = getattr(discord.Guild, "audit_logs", None)
    if callable(original_audit) and not getattr(
        original_audit,
        "_discord_api_safety_wrapped",
        False,
    ):
        _ORIGINAL_GUILD_AUDIT_LOGS = original_audit
        try:
            setattr(
                _guarded_audit_logs,
                "_discord_api_safety_wrapped",
                True,
            )
        except Exception:
            pass
        discord.Guild.audit_logs = _guarded_audit_logs  # type: ignore[method-assign]

    for cls in (
        discord.TextChannel,
        discord.Thread,
        discord.DMChannel,
    ):
        try:
            _patch_send_method(cls)
        except Exception as e:
            _warn(f"failed patching {cls}.send: {e!r}")

    for cls in (
        discord.TextChannel,
        discord.VoiceChannel,
        discord.StageChannel,
        discord.CategoryChannel,
    ):
        try:
            _patch_edit_method(cls)
        except Exception as e:
            _warn(f"failed patching {cls}.edit: {e!r}")

    _PATCHED = True
    _log(
        "active; audit logs serialized, Discord sends retried, "
        "channel edits queued"
    )


install_discord_api_safety()

__all__ = [
    "begin_interaction_activity",
    "end_interaction_activity",
    "fetch_message_with_api_safety",
    "global_rate_limit_active",
    "global_rate_limit_remaining",
    "global_rate_limit_snapshot",
    "install_discord_api_safety",
    "interaction_activity_guard",
    "interaction_traffic_active",
    "message_fetch_safety_snapshot",
    "note_global_rate_limit",
    "note_global_rate_limit_cleared",
    "note_interaction_activity",
    "recovery_discord_rest_budget_snapshot",
    "recovery_request_weight",
    "reserve_bulk_discord_rest_requests",
    "reserve_recovery_discord_rest_requests",
]
