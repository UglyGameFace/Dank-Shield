from __future__ import annotations

"""Press-answer guarantee for Dank Shield (menu spec §4.6 B6/B7, Slice 1).

Every button / picker / modal press that reaches the running bot must
visibly answer, and every press must leave a press -> answer log pair so
an unanswered press is detectable in production logs (the measurement
behind the "zero unanswered presses" soak).

This module is deliberately small and dependency-light:

- ``PRESS_ERROR_TABLE`` is the ONE central plain-words error table for
  the press path. Wording rule: say what happened, say that nothing was
  changed when that is true, and name the next thing to press. No
  "temporarily unavailable" variants live here.
- ``track_press`` is installed once by the component interaction runtime
  (``interaction_guard.install_component_interaction_runtime``), which
  already sees every component interaction the bot receives. Coverage is
  therefore by construction: any View, picker, raw listener, or dynamic
  item press passes through it. Handlers that answer visibly are never
  double-answered — the tracker only speaks when, after a grace window,
  the interaction is still unanswered, and a lost race against a late
  real answer is treated as answered.
- Where an existing flow already supplies a fix (for example the stale
  private-menu recovery in ``interaction_guard`` reopens the feature or
  the Control Center in place), that flow answers first and this tracker
  only records the pair.

No Discord state is mutated by the tracker besides the one fallback
message itself. No views are constructed at import time.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

import discord

_LOG = logging.getLogger("dank_shield.press_answer")

# How long a real handler gets to answer before the tracker concludes the
# press would otherwise go unanswered. Matches the component observer's
# acknowledgement window in interaction_guard.
PRESS_ANSWER_GRACE_SECONDS = 2.5

_RECENT_PRESS_LIMIT = 500


# ---------------------------------------------------------------------------
# B7 — one plain-words error table for the press path
# ---------------------------------------------------------------------------

PRESS_ERROR_TABLE: dict[str, str] = {
    "generic": (
        "❌ Something went wrong with that press. Nothing was changed. "
        "Try again, and if it keeps happening open `/dank home` and run the Check screen."
    ),
    "unanswered": (
        "❌ That press reached Dank Shield but no answer came back in time. "
        "It may still be finishing — wait a moment, then open a fresh panel with "
        "`/dank home` and check before pressing again. If it stays silent, "
        "tell server staff so it can be logged."
    ),
    "panel_expired": (
        "♻️ That panel expired or belonged to an older bot session. The press was not carried out. "
        "Open a fresh panel with `/dank home`."
    ),
    "stale_version": (
        "♻️ That panel was posted by an older version of Dank Shield. The press was not carried out. "
        "Open the new panel with `/dank home`."
    ),
    "not_your_panel": (
        "That panel belongs to someone else, so your press changed nothing. "
        "Open your own with `/dank home`."
    ),
    "no_permission": (
        "You don't have permission to use that control, so nothing was changed. "
        "If you should have access, ask a server admin to check your role."
    ),
    "still_working": (
        "⏳ That action is still running from your last press. Nothing was changed twice. "
        "Wait a moment, then look at the panel again."
    ),
    "command_failed": (
        "Nothing was changed. Try again, then check `/dank diagnostics` if it keeps happening."
    ),
    "defer_failed": (
        "Discord did not accept that press in time, so nothing was changed. "
        "Reopen the panel with `/dank home` and try again."
    ),
    "send_failed": (
        "Dank Shield could not send its answer in Discord, so nothing was changed. "
        "Reopen the panel with `/dank home`; if it repeats, check the bot's send permissions in this channel."
    ),
    "not_set_up": (
        "That feature is not set up in this server yet, so nothing was changed. "
        "A server admin can set it up from `/dank home` → Setup."
    ),
    "missing_target": (
        "What that press pointed at is gone (deleted or moved), so nothing was changed. "
        "Reopen the panel with `/dank home` to see the current list."
    ),
}


def press_error(key: str, **fmt: Any) -> str:
    """Return the plain-words table entry for ``key`` (generic fallback)."""

    text = PRESS_ERROR_TABLE.get(key) or PRESS_ERROR_TABLE["generic"]
    if fmt:
        try:
            return text.format(**fmt)
        except Exception:
            return text
    return text


# ---------------------------------------------------------------------------
# press -> answer records + logging
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PressAnswerRecord:
    trace_id: str
    custom_id: str = ""
    component_type: str = ""
    guild_id: int = 0
    channel_id: int = 0
    user_id: int = 0
    message_id: int = 0
    outcome: str = "received"  # received | answered | fallback_sent | answer_failed
    detail: Mapping[str, Any] = field(default_factory=dict)


_RECENT_PRESSES: list[PressAnswerRecord] = []
_PRESS_COUNTS: dict[str, int] = {
    "received": 0,
    "answered": 0,
    "fallback_sent": 0,
    "answer_failed": 0,
}
_PENDING_TASKS: set[asyncio.Task[Any]] = set()
# Trace ids whose "received" record already exists. Lets any render path
# note the press it is answering (see note_press_received) without ever
# double-counting when the runtime listener got there first.
_RECEIVED_TRACES: dict[str, float] = {}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        text = str(value).strip()
        return int(text) if text else int(default)
    except Exception:
        return int(default)


def _safe_text(value: Any, *, limit: int = 400) -> str:
    try:
        text = str(value or "").strip()
    except Exception:
        text = repr(value)
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    return text[: max(0, int(limit))]


def _response_done(interaction: Any) -> bool:
    try:
        return bool(interaction.response.is_done())
    except Exception:
        return False


def _trace_id(interaction: Any) -> str:
    try:
        iid = _safe_int(getattr(interaction, "id", 0), 0)
        if iid:
            return str(iid)[-10:]
    except Exception:
        pass
    return str(int(time.time() * 1000))[-10:]


def _record(record: PressAnswerRecord) -> PressAnswerRecord:
    _RECENT_PRESSES.append(record)
    while len(_RECENT_PRESSES) > _RECENT_PRESS_LIMIT:
        _RECENT_PRESSES.pop(0)
    if record.outcome in _PRESS_COUNTS:
        _PRESS_COUNTS[record.outcome] += 1
    print(
        "🎛️ press_answer "
        f"outcome={record.outcome} trace={record.trace_id} "
        f"custom_id={record.custom_id!r} component_type={record.component_type or '-'} "
        f"guild={record.guild_id} channel={record.channel_id} "
        f"user={record.user_id} message={record.message_id}"
        + (f" detail={dict(record.detail)}" if record.detail else "")
    )
    try:
        _LOG.info(
            "press_answer outcome=%s trace=%s custom_id=%s guild_id=%s user_id=%s",
            record.outcome,
            record.trace_id,
            record.custom_id,
            record.guild_id,
            record.user_id,
        )
    except Exception:
        pass
    return record


def recent_press_answers(*, limit: int = 50) -> list[PressAnswerRecord]:
    try:
        size = max(1, min(int(limit), _RECENT_PRESS_LIMIT))
    except Exception:
        size = 50
    return list(_RECENT_PRESSES[-size:])


def press_answer_status() -> dict[str, int]:
    return dict(_PRESS_COUNTS)


def clear_press_answer_records() -> None:
    """Test/diagnostic helper: clear the in-memory press pair ring."""

    _RECENT_PRESSES.clear()
    _RECEIVED_TRACES.clear()
    for key in _PRESS_COUNTS:
        _PRESS_COUNTS[key] = 0


def _is_trackable_press(interaction: Any) -> bool:
    try:
        return getattr(interaction, "type", None) in (
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        )
    except Exception:
        return False


def is_tracked_press(interaction: Any) -> bool:
    """True when ``interaction`` is a press this tracker counts."""

    return _is_trackable_press(interaction)


def note_press_received(interaction: Any) -> bool:
    """Record this press as received iff nobody has recorded it yet.

    Returns True when this call created the record. Idempotent by trace
    id: the component runtime listener records every press, but discord.py
    gives no ordering guarantee between that listener and the pressed
    view's own callback — a panel rendered inside the callback (the Check
    screen is the known case) can read the counters before the listener's
    record lands and report "0 received" for the very press that opened
    it. Render paths that display the counters therefore note the press
    they are answering first; whichever side runs first creates the one
    and only "received" record.
    """

    if not _is_trackable_press(interaction):
        return False
    trace = _trace_id(interaction)
    if trace in _RECEIVED_TRACES:
        return False
    _RECEIVED_TRACES[trace] = time.monotonic()
    while len(_RECEIVED_TRACES) > _RECENT_PRESS_LIMIT:
        _RECEIVED_TRACES.pop(next(iter(_RECEIVED_TRACES)))
    _record(_base_record(interaction, "received"))
    return True


def _base_record(interaction: Any, outcome: str, **detail: Any) -> PressAnswerRecord:
    data = getattr(interaction, "data", None) or {}
    if not isinstance(data, Mapping):
        data = {}
    guild = getattr(interaction, "guild", None)
    channel = getattr(interaction, "channel", None)
    user = getattr(interaction, "user", None)
    message = getattr(interaction, "message", None)
    return PressAnswerRecord(
        trace_id=_trace_id(interaction),
        custom_id=_safe_text(data.get("custom_id"), limit=180),
        component_type=_safe_text(data.get("component_type"), limit=60),
        guild_id=_safe_int(getattr(guild, "id", 0), 0),
        channel_id=_safe_int(getattr(channel, "id", 0), 0),
        user_id=_safe_int(getattr(user, "id", 0), 0),
        message_id=_safe_int(getattr(message, "id", 0), 0),
        outcome=outcome,
        detail=detail,
    )


async def answer_press_if_unanswered(
    interaction: Any,
    *,
    error_key: str = "unanswered",
) -> str:
    """Answer ``interaction`` with the table text iff nobody else has.

    Returns the outcome: ``answered`` (a real handler answered first),
    ``fallback_sent`` (this fallback is the visible answer), or
    ``answer_failed`` (Discord refused even the fallback).
    """

    if _response_done(interaction):
        _record(_base_record(interaction, "answered"))
        return "answered"
    try:
        await interaction.response.send_message(
            content=press_error(error_key),
            ephemeral=True,
        )
    except Exception as exc:
        # A late real answer winning the race also lands here
        # (InteractionResponded); that is an answer, not a failure.
        if _response_done(interaction):
            _record(_base_record(interaction, "answered", via="late_race"))
            return "answered"
        _record(
            _base_record(
                interaction,
                "answer_failed",
                error_type=type(exc).__name__,
                error=_safe_text(exc, limit=180),
            )
        )
        return "answer_failed"
    _record(_base_record(interaction, "fallback_sent", error_key=error_key))
    return "fallback_sent"


async def _resolve_press(
    interaction: Any, grace_seconds: float, error_key: str = "unanswered"
) -> None:
    try:
        if grace_seconds > 0:
            await asyncio.sleep(grace_seconds)
        await answer_press_if_unanswered(interaction, error_key=error_key)
    except Exception:
        # The tracker must never take down the interaction pipeline.
        pass


def track_press(
    interaction: Any,
    *,
    grace_seconds: float | None = None,
    error_key: str = "unanswered",
) -> bool:
    """Record one press and schedule its answer check.

    Called by the component interaction runtime for every component /
    modal interaction. Returns False (and records nothing) for other
    interaction types or when no event loop is running.

    ``error_key`` selects the fallback wording if nobody answers: the
    runtime passes ``panel_expired`` when the ViewStore definitely has
    no owner for the pressed custom_id (Slice 2, spec B5), so a stale
    same-app panel gets the stale-panel wording instead of the generic
    unanswered one.
    """

    if not _is_trackable_press(interaction):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    note_press_received(interaction)
    grace = PRESS_ANSWER_GRACE_SECONDS if grace_seconds is None else float(grace_seconds)
    task = loop.create_task(_resolve_press(interaction, grace, error_key))
    _PENDING_TASKS.add(task)
    task.add_done_callback(_PENDING_TASKS.discard)
    return True


__all__ = [
    "PRESS_ANSWER_GRACE_SECONDS",
    "PRESS_ERROR_TABLE",
    "PressAnswerRecord",
    "answer_press_if_unanswered",
    "clear_press_answer_records",
    "is_tracked_press",
    "note_press_received",
    "press_answer_status",
    "press_error",
    "recent_press_answers",
    "track_press",
]
