from __future__ import annotations

"""Temporary voice channels: storage shape and pure decisions (G12).

Boringly simple, on purpose (deepening audit §8 G12, against
MEE6 / Carl-bot Premium temp voice): a server manager picks ONE
join-to-create hub voice channel. When a member joins the hub, the
bot makes them a personal voice channel, moves them into it, and
remembers it. When the channel becomes empty it is deleted. The
channel's owner can rename it, set a user limit, and lock or unlock
it; if the owner has left, someone sitting in the channel can claim
it (the audit's owner-control depth: rename / limit / lock / claim).

Storage is the canonical guild config under the single key
``temp_voice_v1`` — one source of truth, the same pattern reaction
roles / custom commands / starboard use. The payload holds the hub
plus every live temp channel::

    {"hub_channel_id": 123,
     "channels": [{"channel_id": 456, "owner_id": 789,
                   "name": "Sam's channel", "user_limit": 0,
                   "locked": false}]}

Tracking the channels in the config is what makes restart
reconciliation possible: on startup the runtime walks this list,
deletes tracked channels that are empty (or already gone from
Discord), and keeps the ones people are still sitting in — a temp
channel is never left stranded by a restart.
"""

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

SETTINGS_KEY = "temp_voice_v1"
MAX_TEMP_CHANNELS_PER_GUILD = 50
MAX_CHANNEL_NAME_LENGTH = 100
MAX_USER_LIMIT = 99


def _safe_id(value: Any) -> int:
    try:
        if value is None or isinstance(value, bool):
            return 0
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def clean_name(value: Any) -> str:
    """A usable voice-channel name: trimmed, single-spaced, capped."""
    text = " ".join(str(value or "").split())
    return text[:MAX_CHANNEL_NAME_LENGTH].strip()


def default_channel_name(display_name: Any) -> str:
    name = clean_name(display_name) or "Member"
    return clean_name(f"{name}'s channel")


def clean_user_limit(value: Any) -> int:
    """User limit 0–99; 0 means no limit. Junk input becomes 0."""
    try:
        limit = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return max(0, min(int(limit), MAX_USER_LIMIT))


@dataclass(frozen=True)
class TempChannel:
    channel_id: int = 0
    owner_id: int = 0
    name: str = ""
    user_limit: int = 0
    locked: bool = False


@dataclass(frozen=True)
class TempVoiceSettings:
    hub_channel_id: int = 0
    channels: tuple[TempChannel, ...] = ()


def parse_settings(raw: Any) -> TempVoiceSettings:
    """Settings from the stored payload. Bad rows are dropped, never
    fatal — a hand-edited or old payload just loses the broken row."""
    payload = raw if isinstance(raw, Mapping) else {}
    channels: list[TempChannel] = []
    seen: set[int] = set()
    rows = payload.get("channels")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            channel_id = _safe_id(row.get("channel_id"))
            owner_id = _safe_id(row.get("owner_id"))
            if not channel_id or not owner_id or channel_id in seen:
                continue
            seen.add(channel_id)
            channels.append(
                TempChannel(
                    channel_id=channel_id,
                    owner_id=owner_id,
                    name=clean_name(row.get("name")),
                    user_limit=clean_user_limit(row.get("user_limit")),
                    locked=bool(row.get("locked")),
                )
            )
            if len(channels) >= MAX_TEMP_CHANNELS_PER_GUILD:
                break
    return TempVoiceSettings(
        hub_channel_id=_safe_id(payload.get("hub_channel_id")),
        channels=tuple(channels),
    )


def settings_from_config(config: Mapping[str, Any] | None) -> TempVoiceSettings:
    if not isinstance(config, Mapping):
        return TempVoiceSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def settings_payload(settings: TempVoiceSettings) -> dict[str, Any]:
    return {
        "hub_channel_id": int(settings.hub_channel_id),
        "channels": [
            {
                "channel_id": int(c.channel_id),
                "owner_id": int(c.owner_id),
                "name": c.name,
                "user_limit": int(c.user_limit),
                "locked": bool(c.locked),
            }
            for c in settings.channels
        ],
    }


def set_hub(settings: TempVoiceSettings, hub_channel_id: int) -> TempVoiceSettings:
    return TempVoiceSettings(hub_channel_id=_safe_id(hub_channel_id), channels=settings.channels)


def find_channel(settings: TempVoiceSettings, channel_id: int) -> Optional[TempChannel]:
    target = _safe_id(channel_id)
    for channel in settings.channels:
        if int(channel.channel_id) == target:
            return channel
    return None


def find_owned(settings: TempVoiceSettings, owner_id: int) -> Optional[TempChannel]:
    target = _safe_id(owner_id)
    for channel in settings.channels:
        if int(channel.owner_id) == target:
            return channel
    return None


def track_channel(
    settings: TempVoiceSettings, new: TempChannel
) -> tuple[TempVoiceSettings, str]:
    """Track a freshly created temp channel. Returns (settings,
    error): "" on success, "duplicate" when that channel or that
    owner is already tracked (one temp channel per member),
    "cap" at the per-server max."""
    if find_channel(settings, new.channel_id) is not None:
        return settings, "duplicate"
    if find_owned(settings, new.owner_id) is not None:
        return settings, "duplicate"
    if len(settings.channels) >= MAX_TEMP_CHANNELS_PER_GUILD:
        return settings, "cap"
    return (
        TempVoiceSettings(hub_channel_id=settings.hub_channel_id, channels=settings.channels + (new,)),
        "",
    )


def untrack_channel(settings: TempVoiceSettings, channel_id: int) -> tuple[TempVoiceSettings, bool]:
    target = _safe_id(channel_id)
    out = tuple(c for c in settings.channels if int(c.channel_id) != target)
    return (
        TempVoiceSettings(hub_channel_id=settings.hub_channel_id, channels=out),
        len(out) != len(settings.channels),
    )


def _replace(settings: TempVoiceSettings, updated: TempChannel) -> TempVoiceSettings:
    return TempVoiceSettings(
        hub_channel_id=settings.hub_channel_id,
        channels=tuple(
            updated if int(c.channel_id) == int(updated.channel_id) else c
            for c in settings.channels
        ),
    )


def rename_channel(settings: TempVoiceSettings, channel_id: int, name: str) -> tuple[TempVoiceSettings, bool]:
    current = find_channel(settings, channel_id)
    cleaned = clean_name(name)
    if current is None or not cleaned:
        return settings, False
    return _replace(settings, TempChannel(current.channel_id, current.owner_id, cleaned, current.user_limit, current.locked)), True


def set_user_limit(settings: TempVoiceSettings, channel_id: int, user_limit: Any) -> tuple[TempVoiceSettings, bool]:
    current = find_channel(settings, channel_id)
    if current is None:
        return settings, False
    return _replace(settings, TempChannel(current.channel_id, current.owner_id, current.name, clean_user_limit(user_limit), current.locked)), True


def set_locked(settings: TempVoiceSettings, channel_id: int, locked: bool) -> tuple[TempVoiceSettings, bool]:
    current = find_channel(settings, channel_id)
    if current is None:
        return settings, False
    return _replace(settings, TempChannel(current.channel_id, current.owner_id, current.name, current.user_limit, bool(locked))), True


def claim_decision(channel: TempChannel, *, claimant_id: int, occupant_ids: Any) -> str:
    """Whether a member sitting in a temp channel may claim it:
    "ok" when the owner is not in the channel, "own" when the
    claimant already owns it, "owner_present" when the owner is
    still sitting in it, "not_inside" when the claimant is not in
    the channel at all."""
    occupants = {_safe_id(value) for value in (occupant_ids or ())}
    if _safe_id(claimant_id) == int(channel.owner_id):
        return "own"
    if _safe_id(claimant_id) not in occupants:
        return "not_inside"
    if int(channel.owner_id) in occupants:
        return "owner_present"
    return "ok"


def transfer_owner(settings: TempVoiceSettings, channel_id: int, new_owner_id: int) -> tuple[TempVoiceSettings, bool]:
    current = find_channel(settings, channel_id)
    owner = _safe_id(new_owner_id)
    if current is None or not owner:
        return settings, False
    return _replace(settings, TempChannel(current.channel_id, owner, current.name, current.user_limit, current.locked)), True


__all__ = [
    "MAX_CHANNEL_NAME_LENGTH",
    "MAX_TEMP_CHANNELS_PER_GUILD",
    "MAX_USER_LIMIT",
    "SETTINGS_KEY",
    "TempChannel",
    "TempVoiceSettings",
    "claim_decision",
    "clean_name",
    "clean_user_limit",
    "default_channel_name",
    "find_channel",
    "find_owned",
    "parse_settings",
    "rename_channel",
    "set_hub",
    "set_locked",
    "set_user_limit",
    "settings_from_config",
    "settings_payload",
    "track_channel",
    "transfer_owner",
    "untrack_channel",
]
