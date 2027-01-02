from __future__ import annotations

"""Server basics snapshot + apply for the dashboard's Server Settings page.

The mockup's Server card edits the server's basic wiring: the staff
role and the log (modlog) channel. Both live as top-level keys in the
canonical guild config (``staff_role_id`` / ``modlog_channel_id``) —
the same store the bot's own setup writes — so, like every other
dashboard slice, this goes through the bot-command queue with the
guild in hand:

- ``build_server_settings_snapshot`` returns the two current values
  with their Discord names resolved here.
- ``apply_server_settings`` validates each patched id against the
  guild itself (the role must exist; the channel must be a text
  channel the bot can see), writes through the one guild-config write
  path (explicit_override is the config store's default mode, which
  is what permits changing these protected ``*_id`` keys), clears via
  the config store's own clear path when a patch nulls a field, then
  RE-READS the config and compares. The dashboard reports "saved"
  only when this returns ``status: ok``.

Only these two fields are editable here. Other pages own their own
settings; this module deliberately does not grow a general config
editor.
"""

from typing import Any, Mapping

from .guild_config import clear_guild_config_keys, get_guild_config, upsert_guild_config

EDITABLE_KEYS = frozenset({"staff_role_id", "modlog_channel_id"})
WRITE_SOURCE = "dashboard_server_settings"


def _as_id(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _role_name(guild: Any, role_id: int | None) -> str | None:
    if not role_id:
        return None
    role = guild.get_role(int(role_id)) if hasattr(guild, "get_role") else None
    if role is None:
        return None
    name = str(getattr(role, "name", "") or "").strip()
    return name or None


def _channel_name(guild: Any, channel_id: int | None) -> str | None:
    if not channel_id:
        return None
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is None:
        return None
    name = str(getattr(channel, "name", "") or "").strip()
    return name or None


def _settings_from_config(config: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "staff_role_id": _as_id(config.get("staff_role_id")),
        "modlog_channel_id": _as_id(config.get("modlog_channel_id")),
    }


async def build_server_settings_snapshot(guild: Any) -> dict[str, Any]:
    """Dashboard snapshot for one guild's server basics."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    settings = _settings_from_config(config)
    return {
        "status": "ok",
        "settings": settings,
        "names": {
            "staff_role": _role_name(guild, settings["staff_role_id"]),
            "modlog_channel": _channel_name(guild, settings["modlog_channel_id"]),
        },
    }


def _validate_target(guild: Any, key: str, value: int) -> str | None:
    """Return an error string when the id does not resolve in-guild."""
    if key == "staff_role_id":
        role = guild.get_role(value) if hasattr(guild, "get_role") else None
        if role is None:
            return f"Role {value} is not a role in this server."
        return None
    channel = guild.get_channel(value) if hasattr(guild, "get_channel") else None
    if channel is None:
        return f"Channel {value} is not a channel in this server."
    # Text-channel check without importing discord here: log targets
    # must accept messages. Categories and voice channels do not.
    if not hasattr(channel, "send"):
        return f"Channel {value} cannot receive log messages."
    return None


async def apply_server_settings(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Apply a dashboard patch to the guild's server basics.

    A patch value of ``None`` clears the field. Returns the read-back
    settings plus per-field verification: ``status`` is ``"ok"`` only
    when every patched field reads back exactly as intended.
    """
    guild_id = int(guild.id)
    writes: dict[str, Any] = {}
    clears: list[str] = []
    applied: list[str] = []
    intended: dict[str, Any] = {}

    for key, value in dict(patch or {}).items():
        if key not in EDITABLE_KEYS:
            continue
        if value is None:
            clears.append(key)
            intended[key] = None
            applied.append(key)
            continue
        target = _as_id(value)
        if target is None:
            return {
                "status": "invalid",
                "error": f"{key} must be a Discord id or null.",
                "applied": [],
                "mismatches": [],
                "settings": _settings_from_config(await get_guild_config(guild_id)),
            }
        problem = _validate_target(guild, key, target)
        if problem:
            return {
                "status": "invalid",
                "error": problem,
                "applied": [],
                "mismatches": [],
                "settings": _settings_from_config(await get_guild_config(guild_id)),
            }
        writes[key] = target
        intended[key] = target
        applied.append(key)

    if clears:
        await clear_guild_config_keys(guild_id, clears, source=WRITE_SOURCE)
    if writes:
        writes["__config_write_source"] = WRITE_SOURCE
        await upsert_guild_config(guild_id, writes)

    actual = _settings_from_config(await get_guild_config(guild_id))
    mismatches = [key for key in applied if intended.get(key) != actual.get(key)]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "settings": actual,
        "names": {
            "staff_role": _role_name(guild, actual["staff_role_id"]),
            "modlog_channel": _channel_name(guild, actual["modlog_channel_id"]),
        },
    }


__all__ = [
    "EDITABLE_KEYS",
    "apply_server_settings",
    "build_server_settings_snapshot",
]
