from __future__ import annotations

"""Prison: role-based member segregation with snapshot restore and a timer.

Imprisoning a member is a staff moderation action with real enforcement:

- a persistent record is written to the CAS-backed guild config BEFORE any
  role changes (the same store and pattern as the LFG Now leases in
  ``community_lfg_now`` — no new tables, restart-safe);
- the member's current roles are snapshotted into the record, every
  removable role is stripped, and only the configured Prison role remains;
- the Prison role carries a deny-view overwrite on every channel/category
  except the prison category itself (applied by the setup/live pass and by
  the channel-create hook below), so an imprisoned member can see ONLY the
  prison voice channel — no text channels, no LFG, no hub-chat;
- if the member is in voice they are moved into the prison voice channel,
  and the voice-state hook moves them back if they surface anywhere else;
- leaving and rejoining does not help: records survive the leave (Discord
  drops roles, not our records) and the join hook re-applies segregation;
- a bounded reconcile worker auto-releases at expiry, restores the
  snapshotted roles, heals out-of-band role changes, and re-strips roles
  that other systems re-grant while a sentence is active.

Release restores only what the snapshot holds. Roles that were deleted or
that the bot can no longer manage are reported as discrepancies in the
mod-log release record instead of being silently dropped or clobbered.

Native Discord timeouts are independent: prison never reads them as a
release condition and releasing a member never lifts an active timeout.
The snapshot records the timeout state at imprison time for staff context
only.

Settings live in the guild config key ``community_prison_v1``
(``enabled``, ``role_id``, ``channel_id``, ``category_id``). The feature is
fail-closed: without a configured, safely manageable Prison role and an
existing prison voice channel, imprisoning refuses with a staff-facing
error. Records live in ``community_prison_records_v1``.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

import discord

from .guild_config import (
    compare_and_swap_guild_config_key,
    get_guild_config,
    get_modlog_channel_id,
)

SETTINGS_KEY = "community_prison_v1"
RECORDS_KEY = "community_prison_records_v1"
ROLE_NAME = "Prison"
MAX_RECORDS_PER_GUILD = 200
TICK_SECONDS = 30
SWEEP_SECONDS = 60
MAX_GUILDS_PER_TICK = 4
_MAX_ATTEMPTS = 3
_TASK: asyncio.Task | None = None
_CURSOR = 0
_LISTENERS_ATTACHED = False

RELEASE_BUTTON_PREFIX = "dank:prison:release:v1:"

_DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "manage_messages", "ban_members", "kick_members", "moderate_members",
    "mention_everyone", "manage_webhooks", "view_audit_log",
)

# Staff gates reused by the release button (same config keys the member
# review UI and role-truth helpers read).
_STAFF_ROLE_KEYS = ("staff_role_id", "vc_staff_role_id")


class PrisonError(RuntimeError):
    pass


def _id(value: Any) -> int:
    try:
        raw = str(value or "").strip()
        return int(raw) if raw.isdecimal() and 0 < len(raw) <= 20 and int(raw) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else None
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _is_unavailable(cfg: Any) -> bool:
    return isinstance(cfg, Mapping) and str(cfg.get("source", "")).startswith("unavailable:")


# --------------------------------------------------------------------------
# Settings / records parsing
# --------------------------------------------------------------------------

def parse_settings(cfg: Any) -> dict[str, Any]:
    """Return prison settings from a guild config mapping (fail-closed)."""
    row = cfg.get(SETTINGS_KEY) if isinstance(cfg, Mapping) else None
    if not isinstance(row, Mapping):
        return {"enabled": False, "role_id": 0, "channel_id": 0, "category_id": 0}
    enabled = row.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    return {
        "enabled": bool(enabled),
        "role_id": _id(row.get("role_id")),
        "channel_id": _id(row.get("channel_id")),
        "category_id": _id(row.get("category_id")),
    }


def _clean_record(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    imprisoned_at = _parse_time(entry.get("imprisoned_at"))
    if imprisoned_at is None:
        return None
    role_ids: list[int] = []
    raw_roles = entry.get("role_ids")
    if isinstance(raw_roles, (list, tuple)):
        for raw in raw_roles:
            rid = _id(raw)
            if rid and rid not in role_ids:
                role_ids.append(rid)
    return {
        "actor_id": _id(entry.get("actor_id")),
        "actor_label": str(entry.get("actor_label") or "")[:200],
        "reason": str(entry.get("reason") or "")[:900],
        "imprisoned_at": imprisoned_at,
        "expires_at": _parse_time(entry.get("expires_at")),
        "role_ids": role_ids,
        "voice_channel_id": _id(entry.get("voice_channel_id")),
        "timed_out_until": _parse_time(entry.get("timed_out_until")),
        "modlog_message_id": _id(entry.get("modlog_message_id")),
    }


def parse_records(cfg: Any) -> dict[int, dict[str, Any]]:
    """Return {user_id: record}; malformed rows drop instead of crashing."""
    row = cfg.get(RECORDS_KEY) if isinstance(cfg, Mapping) else None
    raw = row.get("records") if isinstance(row, Mapping) else None
    records: dict[int, dict[str, Any]] = {}
    if not isinstance(raw, Mapping):
        return records
    for user_key, entry in raw.items():
        user_id = _id(user_key)
        record = _clean_record(entry)
        if user_id and record is not None:
            records[user_id] = record
    return records


def _records_payload(records: Mapping[int, Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "records": {
            str(user_id): {
                "actor_id": str(entry.get("actor_id") or 0),
                "actor_label": str(entry.get("actor_label") or ""),
                "reason": str(entry.get("reason") or ""),
                "imprisoned_at": _iso(entry.get("imprisoned_at")),
                "expires_at": _iso(entry.get("expires_at")),
                "role_ids": [str(rid) for rid in entry.get("role_ids") or []],
                "voice_channel_id": str(entry.get("voice_channel_id") or 0),
                "timed_out_until": _iso(entry.get("timed_out_until")),
                "modlog_message_id": str(entry.get("modlog_message_id") or 0),
            }
            for user_id, entry in sorted(records.items())
        }
    }


def record_is_expired(record: Mapping[str, Any], now: datetime) -> bool:
    expires = record.get("expires_at")
    return isinstance(expires, datetime) and expires <= now


def resolve_duration(duration_key: Any, custom_minutes: Any = None) -> int | None:
    """Map a staff duration choice to seconds; None means "until lifted".

    Raises PrisonError for an unusable custom value so the caller can show
    the message verbatim.
    """
    key = str(duration_key or "").strip().lower()
    fixed = {"15m": 15 * 60, "1h": 60 * 60, "6h": 6 * 60 * 60, "24h": 24 * 60 * 60}
    if key in fixed:
        return fixed[key]
    if key in {"until_lifted", "until", "manual", ""}:
        return None
    if key == "custom":
        try:
            minutes = int(custom_minutes)
        except (TypeError, ValueError):
            minutes = 0
        if minutes < 1 or minutes > 60 * 24 * 30:
            raise PrisonError("Custom duration must be between 1 minute and 30 days.")
        return minutes * 60
    raise PrisonError("Unknown duration. Pick 15m, 1h, 6h, 24h, a custom length, or until lifted.")


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "Until lifted"
    seconds = int(seconds)
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} hour" + ("s" if hours != 1 else "")
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute" + ("s" if minutes != 1 else "")
    return f"{seconds} seconds"


# --------------------------------------------------------------------------
# Role helpers (duck-typed like the rest of the codebase's service layer)
# --------------------------------------------------------------------------

def _role_is_default(role: Any) -> bool:
    try:
        return bool(role.is_default())
    except Exception:
        return int(getattr(role, "id", 0) or 0) == 0


def role_manageable(guild: Any, role: Any) -> bool:
    """Bot can add/remove this role and it is not an integration role."""
    if role is None or _role_is_default(role):
        return False
    if getattr(role, "managed", False):
        return False
    me = getattr(guild, "me", None)
    if me is None:
        return False
    try:
        perms = me.guild_permissions
        if not (getattr(perms, "manage_roles", False) or getattr(perms, "administrator", False)):
            return False
        return bool(role < me.top_role)
    except Exception:
        return False


def prison_role_is_safe(guild: Any, role: Any) -> bool:
    """The Prison role itself must be manageable and grant no staff powers."""
    if not role_manageable(guild, role):
        return False
    permissions = getattr(role, "permissions", None)
    return not any(getattr(permissions, name, False) for name in _DANGEROUS_PERMISSIONS)


def resolve_role(guild: Any, cfg: Any) -> Any:
    """Configured role_id only — a punishment role is never name-guessed."""
    settings = parse_settings(cfg)
    if not settings["role_id"]:
        return None
    try:
        return guild.get_role(settings["role_id"])
    except Exception:
        return None


def resolve_channel(guild: Any, cfg: Any) -> Any:
    settings = parse_settings(cfg)
    if not settings["channel_id"]:
        return None
    try:
        channel = guild.get_channel(settings["channel_id"])
    except Exception:
        return None
    # Voice channels carry a member list / move target surface; stage and
    # plain voice channels both satisfy it.
    return channel if channel is not None and hasattr(channel, "members") else None


def member_timeout_until(member: Any) -> datetime | None:
    for attr in ("timed_out_until", "communication_disabled_until"):
        value = getattr(member, attr, None)
        parsed = _parse_time(value)
        if parsed is not None:
            return parsed
    return None


def snapshot_member(member: Any, prison_role_id: int) -> dict[str, Any]:
    role_ids: list[int] = []
    for role in getattr(member, "roles", []) or []:
        rid = int(getattr(role, "id", 0) or 0)
        if rid and rid != prison_role_id and not _role_is_default(role) and rid not in role_ids:
            role_ids.append(rid)
    voice = getattr(member, "voice", None)
    voice_channel = getattr(voice, "channel", None) if voice else None
    return {
        "role_ids": role_ids,
        "voice_channel_id": int(getattr(voice_channel, "id", 0) or 0),
        "timed_out_until": member_timeout_until(member),
    }


def check_imprison_guards(guild: Any, actor: Any, target: Any) -> str | None:
    """Hierarchy/bot guards mirroring the /mod group's moderation safety.

    Returns an error string for staff, or None when the action may proceed.
    """
    if target is None:
        return "That member could not be found."
    if getattr(target, "bot", False):
        return "Bots can't be imprisoned."
    actor_id = int(getattr(actor, "id", 0) or 0)
    target_id = int(getattr(target, "id", 0) or 0)
    owner_id = int(getattr(guild, "owner_id", 0) or 0)
    if actor_id and target_id == actor_id:
        return "You can't imprison yourself."
    if target_id and target_id == owner_id:
        return "You can't imprison the server owner."
    me = getattr(guild, "me", None)
    if me is not None and target_id == int(getattr(me, "id", 0) or 0):
        return "You can't imprison the bot."
    # The bot must be able to strip the target's top role, or segregation
    # would silently half-apply.
    if me is not None:
        try:
            perms = me.guild_permissions
            if not getattr(perms, "administrator", False) and me.top_role <= target.top_role:
                return "I can't imprison that member (role hierarchy)."
        except Exception:
            return "Could not verify role hierarchy."
    if actor_id and actor_id != owner_id:
        try:
            if actor.top_role <= target.top_role:
                return "You can't imprison that member because they have an equal or higher role than you."
        except Exception:
            return "Could not verify staff role hierarchy."
    return None


# --------------------------------------------------------------------------
# Record persistence (CAS, mirroring community_lfg_now)
# --------------------------------------------------------------------------

async def _mutate_records(guild_id: int, mutate) -> dict[int, dict[str, Any]]:
    for _ in range(_MAX_ATTEMPTS):
        cfg = await get_guild_config(guild_id, refresh=True)
        if _is_unavailable(cfg):
            raise PrisonError("Server settings are unavailable. Try again shortly.")
        current = cfg.get(RECORDS_KEY) if isinstance(cfg, Mapping) else None
        records = parse_records(cfg)
        updated = mutate(dict(records))
        if updated is None or updated == records:
            return records
        if len(updated) > MAX_RECORDS_PER_GUILD:
            raise PrisonError("Too many active prison records in this server.")
        won, _ = await compare_and_swap_guild_config_key(
            guild_id, RECORDS_KEY, expected=current,
            value=_records_payload(updated) if updated else None,
            source="community_prison_records",
        )
        if won:
            return updated
    raise PrisonError("Prison records changed repeatedly. Try again shortly.")


async def _save_record(guild_id: int, user_id: int, record: Mapping[str, Any]) -> None:
    def apply(records):
        records[user_id] = dict(record)
        return records
    await _mutate_records(guild_id, apply)


async def _clear_record(guild_id: int, user_id: int) -> None:
    def apply(records):
        records.pop(user_id, None)
        return records
    await _mutate_records(guild_id, apply)


async def _patch_record(guild_id: int, user_id: int, **fields: Any) -> None:
    def apply(records):
        entry = records.get(user_id)
        if entry is None:
            return None
        entry = dict(entry)
        entry.update(fields)
        records[user_id] = entry
        return records
    await _mutate_records(guild_id, apply)


async def member_record(guild_id: int, user_id: int) -> dict[str, Any] | None:
    cfg = await get_guild_config(guild_id)
    if _is_unavailable(cfg):
        return None
    return parse_records(cfg).get(int(user_id))


# --------------------------------------------------------------------------
# Mod-log posting (same direct-send pattern as commands_ext/moderation)
# --------------------------------------------------------------------------

def build_imprison_embed(*, guild: Any, target: Any, actor_label: str,
                         reason: str, duration_seconds: int | None,
                         record: Mapping[str, Any]) -> discord.Embed:
    embed = discord.Embed(
        title="🔒 Member Imprisoned",
        color=discord.Color.dark_red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Member", value=f"<@{int(target.id)}> `{int(target.id)}`", inline=False)
    embed.add_field(name="Staff", value=str(actor_label)[:1024], inline=False)
    embed.add_field(name="Reason", value=(reason or "No reason provided.")[:1024], inline=False)
    embed.add_field(name="Duration", value=format_duration(duration_seconds), inline=True)
    expires = record.get("expires_at")
    if isinstance(expires, datetime):
        ts = int(expires.timestamp())
        embed.add_field(name="Release At", value=f"<t:{ts}:F> • <t:{ts}:R>", inline=True)
    else:
        embed.add_field(name="Release At", value="Until a staff member releases them", inline=True)
    saved = len(record.get("role_ids") or [])
    embed.add_field(
        name="Segregation",
        value=(
            f"Roles saved for restore: {saved}. The member now holds only the "
            "Prison role and can see only the prison voice channel."
        ),
        inline=False,
    )
    timed_out = record.get("timed_out_until")
    if isinstance(timed_out, datetime) and timed_out > datetime.now(timezone.utc):
        ts = int(timed_out.timestamp())
        embed.add_field(
            name="Native Timeout",
            value=f"Also under a Discord timeout until <t:{ts}:F>. Prison does not change it, and release will not lift it.",
            inline=False,
        )
    embed.set_footer(text="Prison record — use the Release button or /mod release to free this member.")
    return embed


def build_release_embed(*, target_id: int, actor_label: str, reason: str,
                        automatic: bool, summary: Mapping[str, Any]) -> discord.Embed:
    title = "🔓 Prison — Auto-Released" if automatic else "🔓 Member Released from Prison"
    embed = discord.Embed(
        title=title,
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Member", value=f"<@{int(target_id)}> `{int(target_id)}`", inline=False)
    embed.add_field(name="Released By", value=str(actor_label)[:1024], inline=False)
    embed.add_field(name="Reason", value=(reason or "No reason provided.")[:1024], inline=False)
    restored = summary.get("restored_role_ids") or []
    embed.add_field(name="Roles Restored", value=str(len(restored)), inline=True)
    discrepancies = summary.get("discrepancies") or []
    if discrepancies:
        embed.add_field(
            name="Restore Notes",
            value="\n".join(f"• {line}" for line in discrepancies)[:1024],
            inline=False,
        )
    if not summary.get("member_present", True):
        embed.add_field(
            name="Note",
            value="The member is not in the server; the record was cleared and nothing was restored.",
            inline=False,
        )
    embed.set_footer(text="Prison record closed.")
    return embed


async def _post_modlog(guild: Any, embed: discord.Embed, view: Any = None) -> Any:
    try:
        channel_id = int(await get_modlog_channel_id(int(guild.id)) or 0)
    except Exception:
        channel_id = 0
    if not channel_id:
        return None
    channel = guild.get_channel(channel_id) if hasattr(guild, "get_channel") else None
    if channel is None or not hasattr(channel, "send"):
        return None
    try:
        if view is not None:
            return await channel.send(
                embed=embed, view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except Exception as exc:
        print(f"⚠️ prison modlog send failed guild={guild.id}: {exc!r}")
        return None


# --------------------------------------------------------------------------
# Imprison / release
# --------------------------------------------------------------------------

async def _strip_roles(guild: Any, member: Any, prison_role: Any) -> list[int]:
    """Remove every manageable role except the Prison role. Returns kept ids
    that could not be removed (managed or above the bot) for the record."""
    kept: list[int] = []
    removable = []
    for role in list(getattr(member, "roles", []) or []):
        rid = int(getattr(role, "id", 0) or 0)
        if not rid or _role_is_default(role) or rid == int(prison_role.id):
            continue
        if role_manageable(guild, role):
            removable.append(role)
        else:
            kept.append(rid)
    if removable:
        try:
            await member.remove_roles(*removable, reason="Prison: roles snapshotted and stripped for segregation")
        except Exception:
            # Fall back to one-by-one so a single bad role cannot block the rest.
            for role in removable:
                try:
                    await member.remove_roles(role, reason="Prison: roles snapshotted and stripped for segregation")
                except Exception:
                    kept.append(int(role.id))
    return kept


async def imprison_member(
    guild: Any,
    member: Any,
    *,
    actor_id: int = 0,
    actor_label: str = "",
    reason: str = "",
    duration_seconds: int | None = None,
    bot: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Segregate a member. Returns the stored record.

    Re-imprisoning an already-imprisoned member updates duration/reason and
    keeps the ORIGINAL pre-prison snapshot — re-snapshotting after the strip
    would erase the roles release is supposed to restore.
    """
    guild_id = int(guild.id)
    user_id = int(member.id)
    cfg = await get_guild_config(guild_id)
    if _is_unavailable(cfg):
        raise PrisonError("Server settings are unavailable. Try again shortly.")
    settings = parse_settings(cfg)
    if not settings["enabled"]:
        raise PrisonError("Prison is not set up in this server yet.")
    role = resolve_role(guild, cfg)
    if role is None:
        raise PrisonError("The configured Prison role no longer exists.")
    if not prison_role_is_safe(guild, role):
        raise PrisonError("The Prison role can't be managed by the bot here, or it grants staff powers. Staff need to check its position and permissions.")
    channel = resolve_channel(guild, cfg)
    if channel is None:
        raise PrisonError("The configured prison voice channel no longer exists.")

    instant = now or datetime.now(timezone.utc)
    existing = parse_records(cfg).get(user_id)
    if existing is not None:
        snapshot = {
            "role_ids": list(existing.get("role_ids") or []),
            "voice_channel_id": int(existing.get("voice_channel_id") or 0),
            "timed_out_until": existing.get("timed_out_until"),
        }
    else:
        snapshot = snapshot_member(member, int(role.id))
    expires = instant + timedelta(seconds=int(duration_seconds)) if duration_seconds else None
    record: dict[str, Any] = {
        "actor_id": int(actor_id or 0),
        "actor_label": str(actor_label or "")[:200],
        "reason": str(reason or "")[:900],
        "imprisoned_at": existing["imprisoned_at"] if existing else instant,
        "expires_at": expires,
        "role_ids": snapshot["role_ids"],
        "voice_channel_id": snapshot["voice_channel_id"],
        "timed_out_until": snapshot["timed_out_until"],
        "modlog_message_id": int(existing.get("modlog_message_id") or 0) if existing else 0,
    }
    # Record first: a crash after this point is recoverable by the worker.
    await _save_record(guild_id, user_id, record)

    if role not in (getattr(member, "roles", []) or []):
        try:
            await member.add_roles(role, reason="Prison: segregation")
        except Exception as exc:
            raise PrisonError("Discord refused the Prison role grant. The record is saved; the worker will keep retrying segregation.") from exc
    await _strip_roles(guild, member, role)

    voice = getattr(member, "voice", None)
    current_channel = getattr(voice, "channel", None) if voice else None
    if current_channel is not None and int(getattr(current_channel, "id", 0) or 0) != int(channel.id):
        try:
            await member.move_to(channel, reason="Prison: moved to the prison voice channel")
        except Exception:
            pass  # The voice-state hook and worker keep enforcing placement.

    if bot is not None:
        embed = build_imprison_embed(
            guild=guild, target=member, actor_label=actor_label or "Staff",
            reason=reason, duration_seconds=duration_seconds, record=record,
        )
        view = PrisonReleaseView(user_id)
        message = await _post_modlog(guild, embed, view=view)
        if message is not None:
            try:
                register_release_view(bot, message_id=int(message.id), user_id=user_id)
            except Exception:
                pass
            try:
                await _patch_record(guild_id, user_id, modlog_message_id=int(message.id))
                record["modlog_message_id"] = int(message.id)
            except PrisonError:
                pass
    return record


async def release_member(
    guild: Any,
    user_id: int,
    *,
    actor_label: str = "",
    reason: str = "",
    automatic: bool = False,
    bot: Any = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Release a member and restore the snapshot. Returns a summary dict,
    or None when no record exists.

    The record is cleared only once the Prison role is actually off the
    member (or the member is gone); a failed role removal keeps the record
    so the worker/staff can retry instead of losing the snapshot.
    """
    guild_id = int(guild.id)
    user_id = int(user_id)
    cfg = await get_guild_config(guild_id)
    if _is_unavailable(cfg):
        raise PrisonError("Server settings are unavailable. Try again shortly.")
    record = parse_records(cfg).get(user_id)
    if record is None:
        return None
    role = resolve_role(guild, cfg)
    channel = resolve_channel(guild, cfg)

    member = None
    if hasattr(guild, "get_member"):
        member = guild.get_member(user_id)
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            member = None

    summary: dict[str, Any] = {
        "member_present": member is not None,
        "restored_role_ids": [],
        "discrepancies": [],
    }
    if member is None:
        await _clear_record(guild_id, user_id)
        return summary

    if role is not None and role in (getattr(member, "roles", []) or []):
        if not role_manageable(guild, role):
            raise PrisonError("The Prison role can't be managed by the bot here. Staff need to check its position.")
        try:
            await member.remove_roles(role, reason="Prison: released")
        except Exception as exc:
            raise PrisonError("Discord refused the Prison role removal. The record is kept so nothing is lost.") from exc

    held_ids = {int(getattr(r, "id", 0) or 0) for r in getattr(member, "roles", []) or []}
    to_restore = []
    for rid in record.get("role_ids") or []:
        rid = int(rid)
        if rid in held_ids:
            summary["restored_role_ids"].append(rid)
            continue
        saved_role = guild.get_role(rid) if hasattr(guild, "get_role") else None
        if saved_role is None:
            summary["discrepancies"].append(f"Role `{rid}` no longer exists and could not be restored.")
            continue
        if not role_manageable(guild, saved_role):
            summary["discrepancies"].append(
                f"Role {getattr(saved_role, 'name', rid)} (`{rid}`) is managed or above the bot and could not be restored."
            )
            continue
        to_restore.append(saved_role)
    if to_restore:
        try:
            await member.add_roles(*to_restore, reason="Prison: release — restoring roles saved at imprison time")
            summary["restored_role_ids"].extend(int(r.id) for r in to_restore)
        except Exception:
            for saved_role in to_restore:
                try:
                    await member.add_roles(saved_role, reason="Prison: release — restoring roles saved at imprison time")
                    summary["restored_role_ids"].append(int(saved_role.id))
                except Exception:
                    summary["discrepancies"].append(
                        f"Role {getattr(saved_role, 'name', saved_role.id)} (`{saved_role.id}`) could not be restored (Discord refused)."
                    )

    # Best-effort: put them back where they were, if they are still sitting
    # in the prison channel and that room still exists.
    voice = getattr(member, "voice", None)
    current_channel = getattr(voice, "channel", None) if voice else None
    prior_id = int(record.get("voice_channel_id") or 0)
    if (
        channel is not None and current_channel is not None
        and int(getattr(current_channel, "id", 0) or 0) == int(channel.id)
        and prior_id and prior_id != int(channel.id)
        and hasattr(guild, "get_channel")
    ):
        prior_channel = guild.get_channel(prior_id)
        if prior_channel is not None and hasattr(prior_channel, "members"):
            try:
                await member.move_to(prior_channel, reason="Prison: release — returned to prior voice channel")
            except Exception:
                pass

    await _clear_record(guild_id, user_id)

    if bot is not None:
        embed = build_release_embed(
            target_id=user_id, actor_label=actor_label or ("Auto-release (timer)" if automatic else "Staff"),
            reason=reason, automatic=automatic, summary=summary,
        )
        await _post_modlog(guild, embed)
    return summary


# --------------------------------------------------------------------------
# Enforcement hooks (events.py / channel create)
# --------------------------------------------------------------------------

async def _active_record(guild_id: int, user_id: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
    cfg = await get_guild_config(guild_id)
    if _is_unavailable(cfg):
        return {}, None
    settings = parse_settings(cfg)
    if not settings["enabled"]:
        return settings, None
    return settings, parse_records(cfg).get(int(user_id))


async def enforce_voice_state(member: Any, before: Any, after: Any) -> bool:
    """Move an imprisoned member back to prison if they surface elsewhere.

    Loop-safe: the move we trigger lands them in the prison channel, which
    this check accepts, so each escape attempt costs exactly one move.
    """
    if member is None or getattr(member, "bot", False):
        return False
    guild = getattr(member, "guild", None)
    if guild is None:
        return False
    after_channel = getattr(after, "channel", None) if after else None
    if after_channel is None:
        return False  # Disconnect: the role (and record) still segregate them.
    settings, record = await _active_record(int(guild.id), int(member.id))
    if record is None:
        return False
    prison_channel_id = settings["channel_id"]
    if not prison_channel_id or int(getattr(after_channel, "id", 0) or 0) == prison_channel_id:
        return False
    cfg = await get_guild_config(int(guild.id))
    channel = resolve_channel(guild, cfg)
    if channel is None:
        return False
    try:
        await member.move_to(channel, reason="Prison: returned to the prison voice channel")
        return True
    except Exception:
        return False


async def handle_member_join(member: Any) -> bool:
    """Re-apply segregation when an imprisoned member rejoins.

    Discord drops roles on leave; the record is what survives. An expired
    record is simply cleared — the member re-enters through the normal
    verification flow and the stale snapshot is NOT restored over it.
    """
    if member is None or getattr(member, "bot", False):
        return False
    guild = getattr(member, "guild", None)
    if guild is None:
        return False
    guild_id = int(guild.id)
    settings, record = await _active_record(guild_id, int(member.id))
    if record is None:
        return False
    if record_is_expired(record, datetime.now(timezone.utc)):
        await _clear_record(guild_id, int(member.id))
        return False
    cfg = await get_guild_config(guild_id)
    role = resolve_role(guild, cfg)
    if role is None or not prison_role_is_safe(guild, role):
        return False
    if role not in (getattr(member, "roles", []) or []):
        try:
            await member.add_roles(role, reason="Prison: sentence still active — re-applied on rejoin")
        except Exception:
            return False
    await _strip_roles(guild, member, role)
    return True


async def handle_channel_create(channel: Any) -> bool:
    """Give the Prison role a deny-view overwrite on channels created while
    the feature is configured, so new rooms don't leak to prisoners."""
    guild = getattr(channel, "guild", None)
    if guild is None:
        return False
    cfg = await get_guild_config(int(guild.id))
    if _is_unavailable(cfg):
        return False
    settings = parse_settings(cfg)
    if not settings["enabled"] or not settings["role_id"]:
        return False
    if int(getattr(channel, "id", 0) or 0) in {settings["channel_id"], settings["category_id"]}:
        return False
    role = guild.get_role(settings["role_id"]) if hasattr(guild, "get_role") else None
    if role is None:
        return False
    try:
        await channel.set_permissions(role, view_channel=False, reason="Prison: new channels stay hidden from imprisoned members")
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# Release button (persistent view on the mod-log prison record)
# --------------------------------------------------------------------------

async def _interaction_is_staff(interaction: Any) -> bool:
    member = getattr(interaction, "user", None)
    guild = getattr(interaction, "guild", None)
    if member is None or guild is None:
        return False
    if int(getattr(member, "id", 0) or 0) == int(getattr(guild, "owner_id", 0) or 0):
        return True
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and getattr(perms, "administrator", False):
        return True
    try:
        cfg = await get_guild_config(int(guild.id))
    except Exception:
        cfg = {}
    staff_ids = {_id(cfg.get(key)) for key in _STAFF_ROLE_KEYS if isinstance(cfg, Mapping)}
    staff_ids.discard(0)
    return any(int(getattr(r, "id", 0) or 0) in staff_ids for r in getattr(member, "roles", []) or [])


class PrisonReleaseView(discord.ui.View):
    """Persistent Release button attached to a mod-log prison record."""

    def __init__(self, user_id: int):
        super().__init__(timeout=None)
        self.user_id = int(user_id)
        button = discord.ui.Button(
            label="Release",
            style=discord.ButtonStyle.success,
            emoji="🔓",
            custom_id=f"{RELEASE_BUTTON_PREFIX}{self.user_id}",
        )
        button.callback = self._on_release
        self.add_item(button)

    async def _on_release(self, interaction: discord.Interaction) -> None:
        try:
            custom_id = str((getattr(interaction, "data", None) or {}).get("custom_id") or "")
        except Exception:
            custom_id = ""
        target_id = self.user_id
        if custom_id.startswith(RELEASE_BUTTON_PREFIX):
            parsed = _id(custom_id[len(RELEASE_BUTTON_PREFIX):])
            if parsed:
                target_id = parsed
        if not await _interaction_is_staff(interaction):
            await interaction.response.send_message("❌ Staff only.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("❌ Invalid context.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        actor = interaction.user
        actor_label = f"{actor} (`{int(actor.id)}`)"
        try:
            summary = await release_member(
                guild, target_id,
                actor_label=actor_label,
                reason="Released from the mod-log prison record.",
                bot=interaction.client,
            )
        except PrisonError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        if summary is None:
            await interaction.followup.send("That prison record is already closed.", ephemeral=True)
            return
        try:
            for child in self.children:
                child.disabled = True
            await interaction.message.edit(view=self)
        except Exception:
            pass
        await interaction.followup.send(f"🔓 Released <@{target_id}>.", ephemeral=True)


def register_release_view(bot: Any, *, message_id: int, user_id: int) -> None:
    add_view = getattr(bot, "add_view", None)
    if callable(add_view):
        add_view(PrisonReleaseView(int(user_id)), message_id=int(message_id))


# --------------------------------------------------------------------------
# Reconcile worker (same bounded pattern as the LFG Now lease worker)
# --------------------------------------------------------------------------

async def reconcile_guild(bot: Any, guild: Any, *, now: datetime | None = None) -> dict[str, int]:
    """One reconciliation pass. Returns outcome counts."""
    counts = {
        "auto_released": 0, "manual_release_healed": 0, "restripped": 0,
        "voice_returned": 0, "held": 0, "expired_away_cleared": 0,
    }
    cfg = await get_guild_config(int(guild.id))
    if _is_unavailable(cfg):
        return counts
    settings = parse_settings(cfg)
    if not settings["enabled"]:
        return counts
    records = parse_records(cfg)
    if not records:
        return counts
    instant = now or datetime.now(timezone.utc)
    role = resolve_role(guild, cfg)
    channel = resolve_channel(guild, cfg)

    for user_id, record in records.items():
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if member is None and hasattr(guild, "fetch_member"):
            try:
                member = await guild.fetch_member(user_id)
            except Exception:
                member = None
        if member is None:
            # Away from the server: the record is the sentence. It stays
            # until expiry so a rejoin re-applies it; after expiry it is
            # cleared with nothing to restore.
            if record_is_expired(record, instant):
                await _clear_record(int(guild.id), user_id)
                counts["expired_away_cleared"] += 1
            else:
                counts["held"] += 1
            continue

        if record_is_expired(record, instant):
            try:
                summary = await release_member(
                    guild, user_id,
                    actor_label="Auto-release (timer)",
                    reason="Prison sentence expired.",
                    automatic=True, bot=bot, now=instant,
                )
            except PrisonError:
                counts["held"] += 1
                continue
            if summary is not None:
                counts["auto_released"] += 1
            continue

        if role is None or not prison_role_is_safe(guild, role):
            counts["held"] += 1
            continue

        if role not in (getattr(member, "roles", []) or []):
            # Staff removed the Prison role by hand: treat it as a release,
            # restore the snapshot, and say so in the mod-log rather than
            # leaving the member stripped with no record of why.
            try:
                summary = await release_member(
                    guild, user_id,
                    actor_label="Staff (Prison role removed manually)",
                    reason="Prison role was removed by hand; snapshot restored and record closed.",
                    bot=bot, now=instant,
                )
            except PrisonError:
                counts["held"] += 1
                continue
            if summary is not None:
                counts["manual_release_healed"] += 1
            continue

        # Sentence active and role held: an imprisoned member holds ONLY
        # the Prison role, so re-strip anything other systems re-granted
        # since imprisonment (self-roles, verification, events). The
        # snapshot is only the restore list for release; it is never a
        # list of roles allowed during the sentence.
        extras = [
            r for r in getattr(member, "roles", []) or []
            if int(getattr(r, "id", 0) or 0) != int(role.id)
            and not _role_is_default(r)
            and role_manageable(guild, r)
        ]
        if extras:
            try:
                await member.remove_roles(*extras, reason="Prison: roles re-granted during an active sentence are removed")
                counts["restripped"] += 1
            except Exception:
                counts["held"] += 1
                continue

        # Voice placement backstop for any event the hook missed.
        voice = getattr(member, "voice", None)
        current_channel = getattr(voice, "channel", None) if voice else None
        if (
            channel is not None and current_channel is not None
            and int(getattr(current_channel, "id", 0) or 0) != int(channel.id)
        ):
            try:
                await member.move_to(channel, reason="Prison: returned to the prison voice channel")
                counts["voice_returned"] += 1
            except Exception:
                pass
    return counts


async def _worker(bot: Any) -> None:
    global _CURSOR
    await bot.wait_until_ready()
    print("🔒 Prison reconcile worker started (record-driven, restart-safe)")
    # Re-register Release buttons for records posted before this restart.
    try:
        for guild in list(getattr(bot, "guilds", []) or []):
            cfg = await get_guild_config(int(guild.id))
            if _is_unavailable(cfg) or not parse_settings(cfg)["enabled"]:
                continue
            for user_id, record in parse_records(cfg).items():
                if record.get("modlog_message_id"):
                    register_release_view(bot, message_id=int(record["modlog_message_id"]), user_id=user_id)
    except Exception as exc:
        print(f"⚠️ prison release-view re-register failed: {exc!r}")
    last_sweep: dict[int, float] = {}
    import time as _time
    while not bot.is_closed():
        try:
            guilds = list(getattr(bot, "guilds", []) or [])
            if guilds:
                selected = []
                for offset in range(min(MAX_GUILDS_PER_TICK, len(guilds))):
                    selected.append(guilds[(_CURSOR + offset) % len(guilds)])
                _CURSOR = (_CURSOR + len(selected)) % len(guilds)
                for guild in selected:
                    gid = int(guild.id)
                    now_mono = _time.monotonic()
                    if now_mono - last_sweep.get(gid, 0.0) < SWEEP_SECONDS:
                        continue
                    last_sweep[gid] = now_mono
                    try:
                        await reconcile_guild(bot, guild)
                    except Exception as exc:
                        print(f"⚠️ prison guild={gid} err={type(exc).__name__}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ prison sweep err={type(exc).__name__}")
        await asyncio.sleep(TICK_SECONDS)


def start_prison_worker(bot: Any) -> asyncio.Task:
    global _TASK, _LISTENERS_ATTACHED
    if not _LISTENERS_ATTACHED and hasattr(bot, "add_listener"):
        try:
            bot.add_listener(handle_channel_create, "on_guild_channel_create")
            _LISTENERS_ATTACHED = True
        except Exception:
            pass
    if _TASK is None or _TASK.done():
        _TASK = asyncio.create_task(_worker(bot), name="community_prison_records")
    return _TASK
