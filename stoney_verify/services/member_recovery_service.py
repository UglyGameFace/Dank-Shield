from __future__ import annotations

"""Member recovery + message-history capture for server backups (G4 remainder).

Two plain, honest pieces:

- **Message-history capture.** When a structure backup is created with the
  history option on, this module reads recent messages from the text/news
  channels the bot can see and stores them inside the backup snapshot as
  plain data (author display name + content + timestamp). The data is
  export/view only: it can never be re-posted as the original authors, and
  nothing in this module (or the restore engine) tries to.

- **Member recovery roster.** A CSV of the server's current members built
  from the live guild member list, flagging who holds the server's Dank
  verification role (``guild_config.verified_role_id`` — the same source of
  truth the member panels use via ``role_truth``). Dank cannot pull anyone
  into a server and cannot see anyone's IP; this list is simply who to
  invite back and what roles they had.

- **Role re-apply on rejoin (Slice 7).** Separately from this roster,
  ``member_role_snapshot_service`` saves each member's role ids when
  they LEAVE, and — only when the server turns the toggle on — the
  recovery runtime hands those roles back when the same person
  rejoins (roles that still exist, are not managed, and sit below the
  bot's top role). That is the only role re-application Dank does,
  and the panel copy says exactly that.
"""

import csv
import io
import json
from datetime import datetime
from typing import Any, Mapping, Optional

DEFAULT_HISTORY_PER_CHANNEL = 50
# Deepening Slice 7 (2026-12-31): raised 200 -> 500. The snapshot
# payload ceiling (2 MB) is the hard limit; 500 messages per channel
# fits it for typical servers. 2,000 per channel would need history
# stored outside the snapshot document — design-gated, not built.
MAX_HISTORY_PER_CHANNEL = 500
HISTORY_KIND = "dank_message_history_export"
ROSTER_COLUMNS = (
    "user_id",
    "name",
    "display_name",
    "roles",
    "verified",
    "verified_date",
    "joined_at",
)


def clamp_history_per_channel(value: Any) -> int:
    """Bound a requested per-channel history cap to [1, MAX]."""

    try:
        cap = int(value)
    except (TypeError, ValueError):
        return DEFAULT_HISTORY_PER_CHANNEL
    return max(1, min(cap, MAX_HISTORY_PER_CHANNEL))


def _int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "")
    except Exception:
        return default
    return text if text else default


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def serialize_message(message: Any) -> dict[str, Any]:
    """One captured message as plain data. Author *display name* only as
    text — the author id is kept as data for reference, never as a claim
    the message can be re-posted by that author."""

    author = getattr(message, "author", None)
    return {
        "author_id": str(_int(getattr(author, "id", 0))),
        "author_name": _str(
            getattr(author, "display_name", None) or getattr(author, "name", "")
        ),
        "content": _str(getattr(message, "content", "")),
        "created_at": _iso(getattr(message, "created_at", None)),
    }


async def capture_message_history(
    guild: Any,
    channels: list,
    *,
    per_channel: Any = DEFAULT_HISTORY_PER_CHANNEL,
) -> dict[str, Any]:
    """Capture recent messages from every readable text/news channel.

    Channels the bot cannot view (the hidden-channel pattern from
    ``server_backup_service``) are skipped and counted; a channel whose
    history read fails is counted as unreadable. Either way the result is
    stamped ``complete: False`` so the backup is marked partial.
    """

    from stoney_verify.services import server_backup_service as backup_service

    cap = clamp_history_per_channel(per_channel)
    guild_id = _int(getattr(guild, "id", 0))
    rows: list[dict[str, Any]] = []
    unreadable = 0
    total = 0
    for channel in channels:
        if backup_service._channel_hidden(channel, guild):
            unreadable += 1
            continue
        if backup_service._channel_type(channel) not in ("text", "news"):
            continue
        history = getattr(channel, "history", None)
        if not callable(history):
            unreadable += 1
            continue
        try:
            messages = []
            async for message in history(limit=cap, oldest_first=False):
                messages.append(serialize_message(message))
                if len(messages) >= cap:  # defensive: fakes may ignore limit
                    break
        except Exception:
            unreadable += 1
            continue
        messages.reverse()  # store oldest first, like a reader expects
        total += len(messages)
        rows.append(
            {
                "channel_key": f"chan:{_int(getattr(channel, 'id', 0))}",
                "channel_id": str(_int(getattr(channel, "id", 0))),
                "name": _str(getattr(channel, "name", "")),
                "messages": messages,
            }
        )
    return {
        "kind": HISTORY_KIND,
        "per_channel_cap": cap,
        "guild_id": str(guild_id),
        "channels": rows,
        "total_messages": total,
        "unreadable_channels": unreadable,
        "complete": unreadable == 0,
        "note": (
            "Captured message history is plain saved data for viewing and "
            "export only. It cannot be re-posted as the original authors."
        ),
    }


def build_roster(guild: Any, *, verified_role_id: int = 0) -> list[dict[str, Any]]:
    """Recovery roster from the guild's current members.

    ``verified`` is true when the member holds the server's Dank
    verification role (``verified_role_id``). There is no stored
    verification *date* to read back, so ``verified_date`` stays empty —
    the column exists so a future store can fill it without changing the
    export shape.
    """

    verified_id = _int(verified_role_id)
    rows: list[dict[str, Any]] = []
    for member in list(getattr(guild, "members", None) or []):
        role_rows = list(getattr(member, "roles", None) or [])
        role_names: list[str] = []
        verified = False
        for role in role_rows:
            role_id = _int(getattr(role, "id", 0))
            if role_id == _int(getattr(guild, "id", 0)):
                continue  # @everyone is not a saved role
            name = _str(getattr(role, "name", ""))
            if name:
                role_names.append(name)
            if verified_id > 0 and role_id == verified_id:
                verified = True
        rows.append(
            {
                "user_id": str(_int(getattr(member, "id", 0))),
                "name": _str(getattr(member, "name", "")),
                "display_name": _str(
                    getattr(member, "display_name", None)
                    or getattr(member, "name", "")
                ),
                "roles": role_names,
                "verified": verified,
                "verified_date": "",
                "joined_at": _iso(getattr(member, "joined_at", None)),
            }
        )
    rows.sort(key=lambda row: (row["name"].lower(), row["user_id"]))
    return rows


def roster_to_csv(rows: list[Mapping[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(ROSTER_COLUMNS)
    for row in rows:
        roles = row.get("roles") or []
        if not isinstance(roles, str):
            roles = "; ".join(str(name) for name in roles)
        writer.writerow(
            [
                _str(row.get("user_id")),
                _str(row.get("name")),
                _str(row.get("display_name")),
                roles,
                "yes" if row.get("verified") else "no",
                _str(row.get("verified_date")),
                _str(row.get("joined_at")),
            ]
        )
    return buffer.getvalue()


def snapshot_history(snapshot: Any) -> Optional[dict[str, Any]]:
    if not isinstance(snapshot, Mapping):
        return None
    history = snapshot.get("message_history")
    return dict(history) if isinstance(history, Mapping) else None


def history_export_bytes(snapshot: Any) -> Optional[bytes]:
    """The captured history of one backup as a JSON export file, or None
    when that backup has no captured history."""

    history = snapshot_history(snapshot)
    if history is None:
        return None
    payload = {
        "kind": HISTORY_KIND,
        "note": (
            "Exported message history from a Dank Shield server backup. "
            "Plain saved data for viewing only — these messages cannot be "
            "re-posted as the original authors."
        ),
        "history": history,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


__all__ = [
    "DEFAULT_HISTORY_PER_CHANNEL",
    "HISTORY_KIND",
    "MAX_HISTORY_PER_CHANNEL",
    "ROSTER_COLUMNS",
    "build_roster",
    "capture_message_history",
    "clamp_history_per_channel",
    "history_export_bytes",
    "roster_to_csv",
    "serialize_message",
    "snapshot_history",
]
