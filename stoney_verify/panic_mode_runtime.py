from __future__ import annotations

"""Panic mode: one-press server lockdown and byte-identical restore.

Engaging panic mode snapshots every channel's ``@everyone`` permission
overwrite, replaces it with a deny for talking (send_messages, plus
connect/speak on voice-like channels), and pauses invites. Lifting panic
mode restores each snapshotted overwrite exactly as it was — including
deleting overwrites that did not exist before the engage — and unpauses
invites.

State lives in the guild config under ``panic_mode_*`` keys, written
directly through :func:`guild_config.upsert_guild_config`. It deliberately
does NOT route through ``save_antinuke_settings``: that helper's filter
drops keys it does not know, which would silently lose the snapshot.

Note on invites: the pinned discord.py (2.7.1) exposes the paused state
as the ``Guild.invites_paused`` property, but the ``Guild.edit`` keyword
is ``invites_disabled``. The helper below tries the pinned library's
keyword first and falls back to ``invites_paused`` so the intent survives
a library rename.
"""

import json
from datetime import datetime, timezone
from typing import Any, Mapping

import discord

from .guild_config import get_guild_config, upsert_guild_config
from .modlog import _post_modlog

PANIC_ACTIVE_KEY = "panic_mode_active"
PANIC_SNAPSHOT_KEY = "panic_mode_snapshot"
PANIC_ENGAGED_AT_KEY = "panic_mode_engaged_at"
PANIC_ENGAGED_BY_KEY = "panic_mode_engaged_by"
PANIC_LIFTED_AT_KEY = "panic_mode_lifted_at"

_ENGAGE_REASON = "Dank Shield Panic mode engaged"
_LIFT_REASON = "Dank Shield Panic mode lifted"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _parse_snapshot(raw: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, Mapping):
        return {}
    snapshot: dict[str, dict[str, Any]] = {}
    for channel_id, entry in raw.items():
        if not isinstance(entry, Mapping):
            continue
        try:
            snapshot[str(channel_id)] = {
                "allow": int(entry.get("allow", 0) or 0),
                "deny": int(entry.get("deny", 0) or 0),
                "had_overwrite": _as_bool(entry.get("had_overwrite", False)),
            }
        except Exception:
            continue
    return snapshot


async def get_panic_state(guild_id: int) -> dict[str, Any]:
    """Return the persisted panic state for a guild (never raises on shape)."""

    cfg = await get_guild_config(int(guild_id), refresh=True)
    if not isinstance(cfg, Mapping):
        cfg = {}
    return {
        "active": _as_bool(cfg.get(PANIC_ACTIVE_KEY, False)),
        "snapshot": _parse_snapshot(cfg.get(PANIC_SNAPSHOT_KEY)),
        "engaged_at": cfg.get(PANIC_ENGAGED_AT_KEY),
        "engaged_by": cfg.get(PANIC_ENGAGED_BY_KEY),
    }


def _deny_flags(channel: Any) -> discord.Permissions:
    """Talk-deny flags appropriate to the channel type."""

    channel_type = getattr(channel, "type", None)
    type_name = str(getattr(channel_type, "name", channel_type) or "").lower()
    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or type_name in {
        "voice",
        "stage_voice",
    }:
        return discord.Permissions(send_messages=True, connect=True, speak=True)
    if type_name == "category":
        return discord.Permissions(send_messages=True, connect=True, speak=True)
    return discord.Permissions(send_messages=True)


def _snapshot_channel(channel: Any, role: Any) -> dict[str, Any]:
    overwrite = channel.overwrites_for(role)
    allow, deny = overwrite.pair()
    overwrites = getattr(channel, "overwrites", None)
    if isinstance(overwrites, Mapping):
        had_overwrite = role in overwrites
    else:
        had_overwrite = bool(allow.value or deny.value)
    return {
        "allow": int(allow.value),
        "deny": int(deny.value),
        "had_overwrite": bool(had_overwrite),
    }


async def _set_invites_paused(guild: Any, paused: bool) -> None:
    try:
        await guild.edit(invites_disabled=bool(paused), reason="Dank Shield Panic mode")
    except TypeError:
        await guild.edit(invites_paused=bool(paused), reason="Dank Shield Panic mode")


async def _log_panic_event(guild: Any, *, engaged: bool, actor: Any, channels_changed: int) -> None:
    try:
        actor_label = "Unknown"
        if actor is not None:
            actor_label = str(
                getattr(actor, "mention", None)
                or getattr(actor, "name", None)
                or getattr(actor, "id", "Unknown")
            )
        embed = discord.Embed(
            title="🚨 Panic mode engaged" if engaged else "✅ Panic mode lifted",
            color=discord.Color.red() if engaged else discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Changed by", value=actor_label, inline=False)
        embed.add_field(
            name="What happened",
            value=(
                f"@everyone can no longer post or join/speak in voice in {channels_changed} channel(s), "
                "and invites are paused. Lift Panic mode from the Protection Center to restore "
                "the exact previous channel permissions."
                if engaged
                else f"Previous @everyone permissions were restored in {channels_changed} channel(s), "
                "and invites are unpaused."
            ),
            inline=False,
        )
        embed.set_footer(text="Panic mode • Protection Center")
        await _post_modlog(guild, embed)
    except Exception:
        # The lockdown/restore itself already happened; a missing log
        # channel must never make the panel report the action failed.
        pass


async def engage_panic_mode(guild: Any, *, actor: Any = None) -> dict[str, Any]:
    """Engage panic mode. Idempotent: a second engage keeps the first snapshot."""

    state = await get_panic_state(int(guild.id))
    if state["active"]:
        return {
            "status": "already_engaged",
            "channels_changed": 0,
            "snapshot": state["snapshot"],
            "failures": [],
        }

    role = getattr(guild, "default_role", None)
    if role is None:
        return {"status": "unavailable", "channels_changed": 0, "snapshot": {}, "failures": ["@everyone role unavailable"]}

    channels = [
        channel
        for channel in list(getattr(guild, "channels", []) or [])
        if callable(getattr(channel, "overwrites_for", None))
        and callable(getattr(channel, "set_permissions", None))
    ]

    snapshot: dict[str, dict[str, Any]] = {}
    for channel in channels:
        try:
            snapshot[str(int(channel.id))] = _snapshot_channel(channel, role)
        except Exception:
            continue

    # Persist BEFORE mutating anything, so a crash mid-engage still leaves
    # a snapshot the lift path can restore from.
    await upsert_guild_config(
        int(guild.id),
        {
            PANIC_ACTIVE_KEY: True,
            PANIC_SNAPSHOT_KEY: snapshot,
            PANIC_ENGAGED_AT_KEY: _now_iso(),
            PANIC_ENGAGED_BY_KEY: str(int(getattr(actor, "id", 0) or 0)) if actor is not None else "",
        },
    )

    changed = 0
    failures: list[str] = []
    for channel in channels:
        entry = snapshot.get(str(int(channel.id)))
        if entry is None:
            continue
        try:
            flags = _deny_flags(channel)
            allow = discord.Permissions(entry["allow"]) & ~flags
            deny = discord.Permissions(entry["deny"]) | flags
            overwrite = discord.PermissionOverwrite.from_pair(allow, deny)
            await channel.set_permissions(role, overwrite=overwrite, reason=_ENGAGE_REASON)
            changed += 1
        except Exception as exc:
            failures.append(f"{getattr(channel, 'id', '?')}: {type(exc).__name__}")

    await _set_invites_paused(guild, True)
    await _log_panic_event(guild, engaged=True, actor=actor, channels_changed=changed)
    return {"status": "engaged", "channels_changed": changed, "snapshot": snapshot, "failures": failures}


async def lift_panic_mode(guild: Any, *, actor: Any = None) -> dict[str, Any]:
    """Lift panic mode, restoring every snapshotted overwrite byte-identically."""

    state = await get_panic_state(int(guild.id))
    if not state["active"]:
        return {"status": "not_engaged", "channels_changed": 0, "failures": []}

    role = getattr(guild, "default_role", None)
    if role is None:
        return {"status": "unavailable", "channels_changed": 0, "failures": ["@everyone role unavailable"]}

    snapshot: dict[str, dict[str, Any]] = state["snapshot"]
    restored = 0
    failures: list[str] = []
    for channel in list(getattr(guild, "channels", []) or []):
        entry = snapshot.get(str(int(getattr(channel, "id", 0) or 0)))
        if entry is None or not callable(getattr(channel, "set_permissions", None)):
            continue
        try:
            if not entry["had_overwrite"]:
                await channel.set_permissions(role, overwrite=None, reason=_LIFT_REASON)
            else:
                overwrite = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(entry["allow"]),
                    discord.Permissions(entry["deny"]),
                )
                await channel.set_permissions(role, overwrite=overwrite, reason=_LIFT_REASON)
            restored += 1
        except Exception as exc:
            failures.append(f"{getattr(channel, 'id', '?')}: {type(exc).__name__}")

    await _set_invites_paused(guild, False)
    await upsert_guild_config(
        int(guild.id),
        {
            PANIC_ACTIVE_KEY: False,
            PANIC_SNAPSHOT_KEY: {},
            PANIC_LIFTED_AT_KEY: _now_iso(),
        },
    )
    await _log_panic_event(guild, engaged=False, actor=actor, channels_changed=restored)
    return {"status": "lifted", "channels_changed": restored, "failures": failures}


__all__ = [
    "PANIC_ACTIVE_KEY",
    "PANIC_SNAPSHOT_KEY",
    "PANIC_ENGAGED_AT_KEY",
    "PANIC_ENGAGED_BY_KEY",
    "PANIC_LIFTED_AT_KEY",
    "engage_panic_mode",
    "get_panic_state",
    "lift_panic_mode",
]
