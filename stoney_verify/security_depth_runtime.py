from __future__ import annotations

"""Security depth runtime (deepening Slice 8, 2026-12-31).

Wires the Slice 8 settings (``security_depth_service``) into the
existing protection systems without replacing any of them:

* ``maybe_auto_panic`` — called by the AntiNuke engine after a
  containment; engages Panic mode when the guild turned the
  auto-trigger on.
* A 60-second worker — lifts Panic mode when its auto-lift timer
  expires, ends expired raid modes (invites unpause), and
  re-registers quarantine Restore buttons for unrestored saves
  (the community-prison reconcile pattern, so the buttons survive
  restarts).
* The panic incident post carries a staff-only **Restore From
  Backup** button (remainders R4) opening the existing Server
  Backups restore flow for the pre-panic snapshot recorded in the
  panic state at engage time; the same worker re-registers it from
  the recorded panic post id after restarts.
* ``maybe_activate_raid_mode`` + ``enforce_raid_join`` — called from
  the join flow: a RaidGuard alert starts raid mode (invites pause,
  state stamped), and while it runs, accounts younger than the
  guild's minimum age are kicked on join.
* ``on_message`` — the honeypot listener: a non-staff message in the
  trap channel deletes the message, applies the configured action,
  and posts a staff incident.

Everything fails quietly after a warning: none of this may break
joins, messages, or the AntiNuke engine it hangs off.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import discord

from . import panic_mode_runtime
from .guild_config import get_guild_config, upsert_guild_config
from .member_recovery_runtime import _role_blocker
from .modlog import _post_modlog
from .services import security_depth_service as svc
from .services import server_backup_service as backup_service

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 60
RESTORE_BUTTON_PREFIX = "dank_quarantine:restore:"
PANIC_RESTORE_BUTTON_PREFIX = "dank_panic:restore_backup:"
_registered_views: set[int] = set()
_registered_panic_views: set[int] = set()


async def _settings(guild_id: int) -> svc.SecurityDepthSettings:
    return svc.settings_from_config(await get_guild_config(int(guild_id)))


# ---------------------------------------------------------------------------
# Panic auto-trigger + auto-lift
# ---------------------------------------------------------------------------

async def maybe_auto_panic(guild: Any) -> bool:
    """Engage Panic mode after an AntiNuke containment, when enabled."""
    try:
        settings = await _settings(int(guild.id))
        if not settings.panic_auto_trigger:
            return False
        state = await panic_mode_runtime.get_panic_state(int(guild.id))
        if state["active"]:
            return False
        result = await panic_mode_runtime.engage_panic_mode(guild, actor=None)
        return result.get("status") == "engaged"
    except Exception as exc:
        logger.warning("panic auto-trigger failed guild=%s: %s", getattr(guild, "id", "?"), type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# Raid mode
# ---------------------------------------------------------------------------

async def maybe_activate_raid_mode(guild: Any) -> bool:
    """Start raid mode after a RaidGuard alert, when enabled."""
    try:
        config = await get_guild_config(int(guild.id))
        settings = svc.settings_from_config(config)
        if not settings.raid_mode_enabled:
            return False
        now = datetime.now(timezone.utc)
        if svc.raid_active(config, now=now):
            return False
        until = now + timedelta(minutes=int(settings.raid_duration_minutes))
        await upsert_guild_config(int(guild.id), {svc.RAID_UNTIL_KEY: until.isoformat()})
        await panic_mode_runtime._set_invites_paused(guild, True)
        embed = discord.Embed(
            title="🚨 Raid mode ON",
            color=discord.Color.red(),
            timestamp=now,
        )
        embed.add_field(
            name="What happened",
            value=(
                f"RaidGuard detected a raid, so invites are paused and accounts "
                f"younger than **{settings.raid_min_account_age_days} day(s)** are "
                f"kicked on join. Raid mode ends by itself in "
                f"**{settings.raid_duration_minutes} minutes**."
            ),
            inline=False,
        )
        embed.set_footer(text="Raid mode • Protection Center")
        await _post_modlog(guild, embed)
        return True
    except Exception as exc:
        logger.warning("raid mode activation failed guild=%s: %s", getattr(guild, "id", "?"), type(exc).__name__)
        return False


async def engage_raid_mode(guild: Any, *, actor_label: str = "") -> dict[str, Any]:
    """Start raid mode manually (dashboard / staff action).

    Same state the RaidGuard path writes — ``raid_mode_until`` in the
    guild config plus paused invites — so the join enforcement, the
    60-second expiry tick and the dashboard all read one truth. Manual
    engage does not require the auto (RaidGuard) switch: a staff member
    pressing the button IS the trigger.
    """
    config = await get_guild_config(int(guild.id))
    settings = svc.settings_from_config(config)
    now = datetime.now(timezone.utc)
    if svc.raid_active(config, now=now):
        return {"status": "already_active", "until": config.get(svc.RAID_UNTIL_KEY)}
    until = now + timedelta(minutes=int(settings.raid_duration_minutes))
    await upsert_guild_config(int(guild.id), {svc.RAID_UNTIL_KEY: until.isoformat()})
    await panic_mode_runtime._set_invites_paused(guild, True)
    embed = discord.Embed(
        title="🚨 Raid mode ON",
        color=discord.Color.red(),
        timestamp=now,
    )
    embed.add_field(
        name="What happened",
        value=(
            f"Raid mode was started manually{f' by {actor_label}' if actor_label else ''}. "
            f"Invites are paused and accounts younger than "
            f"**{settings.raid_min_account_age_days} day(s)** are kicked on join. "
            f"Raid mode ends by itself in **{settings.raid_duration_minutes} minutes** "
            f"or when staff end it."
        ),
        inline=False,
    )
    embed.set_footer(text="Raid mode • Protection Center")
    await _post_modlog(guild, embed)
    return {"status": "engaged", "until": until.isoformat()}


async def lift_raid_mode(guild: Any) -> dict[str, Any]:
    """End raid mode now (dashboard / staff action)."""
    config = await get_guild_config(int(guild.id))
    now = datetime.now(timezone.utc)
    if not svc.raid_active(config, now=now):
        return {"status": "not_active"}
    await _end_raid_mode(guild)
    return {"status": "lifted"}


async def enforce_raid_join(member: Any) -> str:
    """Kick a too-new account while raid mode is active. '' = no action."""
    try:
        guild = getattr(member, "guild", None)
        if guild is None or bool(getattr(member, "bot", False)):
            return ""
        config = await get_guild_config(int(guild.id))
        now = datetime.now(timezone.utc)
        if not svc.raid_active(config, now=now):
            return ""
        settings = svc.settings_from_config(config)
        age = svc.account_age_days(getattr(member, "created_at", None), now=now)
        if age >= int(settings.raid_min_account_age_days):
            return ""
        await guild.kick(member, reason=f"Raid mode: account is {age} day(s) old (minimum {settings.raid_min_account_age_days})")
        return (
            f"🚨 **Raid mode kick:** {member} (`{member.id}`) — account is "
            f"{age} day(s) old; raid mode minimum is {settings.raid_min_account_age_days}."
        )
    except Exception as exc:
        logger.warning("raid join enforcement failed: %s", type(exc).__name__)
        return ""


async def _end_raid_mode(guild: Any) -> None:
    await upsert_guild_config(int(guild.id), {svc.RAID_UNTIL_KEY: ""})
    await panic_mode_runtime._set_invites_paused(guild, False)
    embed = discord.Embed(
        title="✅ Raid mode ended",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="What happened",
        value="The raid timer ran out. Invites are unpaused and new accounts are no longer kicked on join.",
        inline=False,
    )
    embed.set_footer(text="Raid mode • Protection Center")
    await _post_modlog(guild, embed)


# ---------------------------------------------------------------------------
# Honeypot
# ---------------------------------------------------------------------------

def _is_staff(member: Any) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_messages or perms.manage_guild))


async def on_message(message: discord.Message) -> None:
    guild = getattr(message, "guild", None)
    author = getattr(message, "author", None)
    channel = getattr(message, "channel", None)
    if guild is None or author is None or channel is None:
        return
    # Members carry guild_permissions; webhook/user authors do not.
    if bool(getattr(author, "bot", False)) or not hasattr(author, "guild_permissions"):
        return
    try:
        settings = await _settings(int(guild.id))
        if not settings.honeypot_channel_id or int(channel.id) != int(settings.honeypot_channel_id):
            return
        if _is_staff(author):
            return
        content = str(getattr(message, "content", "") or "")[:200]
        try:
            await message.delete()
        except Exception:
            pass
        action_label = ""
        try:
            if settings.honeypot_action == "kick":
                await guild.kick(author, reason="Honeypot channel: posted in the trap channel")
                action_label = "kicked"
            else:
                await author.timeout(
                    timedelta(minutes=int(settings.honeypot_timeout_minutes)),
                    reason="Honeypot channel: posted in the trap channel",
                )
                action_label = f"timed out for {settings.honeypot_timeout_minutes} minutes"
        except (discord.Forbidden, discord.HTTPException) as exc:
            action_label = f"could not be punished ({type(exc).__name__})"
        embed = discord.Embed(
            title="🍯 Honeypot sprung",
            color=discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Member", value=f"{author} (`{author.id}`)", inline=False)
        embed.add_field(name="Channel", value=f"<#{int(channel.id)}>", inline=False)
        embed.add_field(name="Message", value=content or "(no text content)", inline=False)
        embed.add_field(name="Action", value=action_label, inline=False)
        embed.set_footer(text="Honeypot • Protection Center")
        await _post_modlog(guild, embed)
    except Exception as exc:  # the honeypot must never break message handling
        logger.warning("honeypot failed guild=%s: %s", getattr(guild, "id", "?"), type(exc).__name__)


# ---------------------------------------------------------------------------
# Quarantine restore button (community-prison pattern)
# ---------------------------------------------------------------------------

async def restore_quarantine_roles(guild: Any, user_id: int) -> dict[str, Any]:
    """Hand a quarantined member's saved roles back (one source of truth).

    Used by the incident post's Restore Roles button AND the dashboard's
    bot-command queue, so both surfaces run the identical restore: fetch
    the save, re-add every role the bot may manage, mark the save
    restored. Returns a status dict instead of raising on storage issues:

    * ``storage_unavailable`` — quarantine table unreachable.
    * ``already_closed`` — no save, or it was already restored.
    * ``member_absent`` — member not in the guild; the save stays open.
    * ``restored`` — with ``granted`` / ``skipped`` role-name lists.
    """
    guild_id = int(guild.id)
    user_id = int(user_id)
    try:
        save = await svc.fetch_quarantine(guild_id, user_id)
    except svc.QuarantineUnavailable:
        return {"status": "storage_unavailable", "granted": [], "skipped": []}
    if save is None or save.get("restored_at") is not None:
        return {"status": "already_closed", "granted": [], "skipped": []}
    member = guild.get_member(user_id)
    if member is None:
        return {"status": "member_absent", "granted": [], "skipped": []}
    granted: list[str] = []
    skipped: list[str] = []
    for role_id in save["role_ids"]:
        role = guild.get_role(int(role_id))
        blocker = _role_blocker(guild, role)
        if blocker is not None:
            skipped.append(f"{getattr(role, 'name', role_id)} ({blocker})")
            continue
        if role in member.roles:
            continue
        try:
            await member.add_roles(role, reason="Quarantine restore (roles saved at containment)")
            granted.append(role.name)
        except (discord.Forbidden, discord.HTTPException) as exc:
            skipped.append(f"{role.name} ({type(exc).__name__})")
    try:
        await svc.mark_quarantine_restored(guild_id, user_id)
    except svc.QuarantineUnavailable:
        pass
    return {"status": "restored", "granted": granted, "skipped": skipped}


async def list_quarantine_entries(guild: Any) -> dict[str, Any]:
    """Pending quarantine saves for the dashboard list (bot-command path).

    The quarantine table lives in the bot's own Postgres, unreachable
    from the dashboard's Supabase reads — so the dashboard queues a
    ``quarantine_list`` command and the bot returns the rows (with
    member names resolved here, where the guild is in hand) as the
    command result.
    """
    try:
        rows = await svc.list_quarantine(int(guild.id))
    except svc.QuarantineUnavailable:
        return {"status": "storage_unavailable", "entries": []}
    entries: list[dict[str, Any]] = []
    for row in rows:
        user_id = int(row["user_id"])
        name = ""
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if member is None and hasattr(guild, "fetch_member"):
            try:
                member = await guild.fetch_member(user_id)
            except Exception:
                member = None
        if member is not None:
            name = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "")
        entries.append(
            {
                "user_id": str(user_id),
                "username": name or None,
                "role_count": len(row["role_ids"]),
                "reason": row["reason"],
                "held_at": row["created_at"],
            }
        )
    return {"status": "ok", "entries": entries}


class QuarantineRestoreView(discord.ui.View):
    """Persistent Restore Roles button on a quarantine incident post."""

    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=None)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        button = discord.ui.Button(
            label="Restore Roles",
            style=discord.ButtonStyle.success,
            emoji="↩️",
            custom_id=f"{RESTORE_BUTTON_PREFIX}{self.guild_id}:{self.user_id}",
        )
        button.callback = self._on_restore
        self.add_item(button)

    async def _on_restore(self, interaction: discord.Interaction) -> None:
        guild_id, user_id = self.guild_id, self.user_id
        try:
            custom_id = str((getattr(interaction, "data", None) or {}).get("custom_id") or "")
        except Exception:
            custom_id = ""
        if custom_id.startswith(RESTORE_BUTTON_PREFIX):
            parts = custom_id[len(RESTORE_BUTTON_PREFIX):].split(":")
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                guild_id, user_id = int(parts[0]), int(parts[1])
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.administrator or perms.manage_roles)):
            return await interaction.response.send_message(
                "Only staff who can manage roles can restore quarantined roles.", ephemeral=True,
            )
        guild = interaction.guild
        if guild is None or int(guild.id) != guild_id:
            return await interaction.response.send_message("Open this inside the same server.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        result = await restore_quarantine_roles(guild, user_id)
        if result["status"] == "storage_unavailable":
            return await interaction.followup.send("Quarantine storage is not ready yet.", ephemeral=True)
        if result["status"] == "already_closed":
            return await interaction.followup.send("That quarantine record is already closed.", ephemeral=True)
        if result["status"] == "member_absent":
            return await interaction.followup.send(
                "That member is not in the server right now. The saved roles stay on record — "
                "press Restore Roles again after they rejoin.",
                ephemeral=True,
            )
        granted, skipped = result["granted"], result["skipped"]
        try:
            for child in self.children:
                child.disabled = True
            await interaction.message.edit(view=self)
        except Exception:
            pass
        text = f"↩️ Restored roles for <@{user_id}>: {', '.join(granted) if granted else 'none needed'}."
        if skipped:
            text += f" Skipped: {', '.join(skipped)}."
        await interaction.followup.send(text, ephemeral=True)


def register_quarantine_view(bot: Any, *, message_id: int, guild_id: int, user_id: int) -> None:
    if int(message_id) in _registered_views:
        return
    add_view = getattr(bot, "add_view", None)
    if callable(add_view):
        add_view(QuarantineRestoreView(int(guild_id), int(user_id)), message_id=int(message_id))
        _registered_views.add(int(message_id))


# ---------------------------------------------------------------------------
# Panic post: Restore From Backup button (remainders R4)
# ---------------------------------------------------------------------------

async def resolve_pre_panic_backup(guild_id: int) -> dict[str, Any] | None:
    """The full pre-panic backup row for a guild, or None.

    One source of truth: the backup id recorded in the panic state at
    engage time. Panics engaged before that recording existed fall back
    to resolving, at press time, the most recent backup created before
    the recorded panic start. A recorded id whose row was deleted since
    also falls back, so a stale id never points the flow at nothing.
    """

    state = await panic_mode_runtime.get_panic_state(int(guild_id))
    recorded = int(state.get("pre_panic_backup_id") or 0)
    if recorded > 0:
        row = await backup_service.get_backup(int(guild_id), recorded)
        if row is not None and isinstance(row.get("snapshot"), Mapping):
            return row
    fallback_id = await panic_mode_runtime.resolve_pre_panic_backup_id(
        int(guild_id), state.get("engaged_at")
    )
    if fallback_id > 0 and fallback_id != recorded:
        row = await backup_service.get_backup(int(guild_id), int(fallback_id))
        if row is not None and isinstance(row.get("snapshot"), Mapping):
            return row
    return None


class PanicRestoreBackupView(discord.ui.View):
    """Persistent Restore From Backup button on the panic incident post.

    The press itself restores nothing: it opens the existing Server
    Backups restore flow (mode → plan preview → safety check → final
    confirm) for the pre-panic snapshot, exactly as the Backups panel
    does. Staff gate matches the neighbouring quarantine Restore Roles
    button (Administrator or Manage Roles); the restore flow then
    applies its own setup-permission gate at every step.
    """

    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = int(guild_id)
        button = discord.ui.Button(
            label="Restore From Backup",
            style=discord.ButtonStyle.primary,
            emoji="♻️",
            custom_id=f"{PANIC_RESTORE_BUTTON_PREFIX}{self.guild_id}",
        )
        button.callback = self._on_restore
        self.add_item(button)

    async def _on_restore(self, interaction: discord.Interaction) -> None:
        guild_id = self.guild_id
        try:
            custom_id = str((getattr(interaction, "data", None) or {}).get("custom_id") or "")
        except Exception:
            custom_id = ""
        if custom_id.startswith(PANIC_RESTORE_BUTTON_PREFIX):
            raw = custom_id[len(PANIC_RESTORE_BUTTON_PREFIX):]
            if raw.isdigit():
                guild_id = int(raw)
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.administrator or perms.manage_roles)):
            return await interaction.response.send_message(
                "Only staff who can manage roles can restore from a backup.", ephemeral=True,
            )
        guild = interaction.guild
        if guild is None or int(guild.id) != guild_id:
            return await interaction.response.send_message("Open this inside the same server.", ephemeral=True)
        try:
            row = await resolve_pre_panic_backup(guild_id)
        except Exception as exc:
            logger.warning("panic restore lookup failed guild=%s: %s", guild_id, type(exc).__name__)
            row = None
        if row is None:
            return await interaction.response.send_message(
                "No backup from before this panic was found, so there is nothing "
                "to restore from. Nothing was changed.",
                ephemeral=True,
            )
        from .server_backup_ui import _open_restore_flow

        await _open_restore_flow(interaction, int(row["backup_id"]))


async def register_panic_restore_view(bot: Any, *, message_id: int, guild_id: int) -> None:
    """Re-bind the panic post's Restore From Backup button after a restart.

    Async by design (construction-gate B1): persistent views are built
    inside async code, here the security-depth worker tick.
    """

    if int(message_id) in _registered_panic_views:
        return
    add_view = getattr(bot, "add_view", None)
    if callable(add_view):
        add_view(PanicRestoreBackupView(int(guild_id)), message_id=int(message_id))
        _registered_panic_views.add(int(message_id))


# ---------------------------------------------------------------------------
# Worker: panic auto-lift, raid expiry, quarantine view reconcile
# ---------------------------------------------------------------------------

async def _tick(bot: Any) -> None:
    now = datetime.now(timezone.utc)
    for guild in list(getattr(bot, "guilds", None) or ()):
        try:
            config = await get_guild_config(int(guild.id))
            settings = svc.settings_from_config(config)
            state = await panic_mode_runtime.get_panic_state(int(guild.id))
            if state["active"] and svc.panic_lift_due(
                engaged_at=state.get("engaged_at"), settings=settings, now=now,
            ):
                await panic_mode_runtime.lift_panic_mode(guild, actor=None)
            panic_message_id = int(state.get("message_id") or 0)
            if panic_message_id > 0:
                await register_panic_restore_view(
                    bot, message_id=panic_message_id, guild_id=int(guild.id),
                )
            until = svc.parse_until(config.get(svc.RAID_UNTIL_KEY)) if isinstance(config, dict) else None
            if until is not None and now >= until:
                await _end_raid_mode(guild)
        except Exception as exc:
            logger.warning("security depth tick failed guild=%s: %s", getattr(guild, "id", "?"), type(exc).__name__)
    try:
        for row in await svc.pending_quarantine():
            register_quarantine_view(
                bot,
                message_id=int(row["modlog_message_id"]),
                guild_id=int(row["guild_id"]),
                user_id=int(row["user_id"]),
            )
    except svc.QuarantineUnavailable:
        pass
    except Exception as exc:
        logger.warning("quarantine view reconcile failed: %s", type(exc).__name__)


async def _worker(bot: Any) -> None:
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await _tick(bot)
        except Exception as exc:
            logger.warning("security depth worker failed: %s", type(exc).__name__)


def start_security_depth_worker(bot: Any) -> bool:
    global _TASK
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


def install_security_depth_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_security_depth_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot._dank_security_depth_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "PANIC_RESTORE_BUTTON_PREFIX", "PanicRestoreBackupView",
    "QuarantineRestoreView", "enforce_raid_join", "engage_raid_mode",
    "install_security_depth_runtime", "lift_raid_mode",
    "list_quarantine_entries",
    "maybe_activate_raid_mode", "maybe_auto_panic", "on_message",
    "restore_quarantine_roles",
    "register_panic_restore_view", "register_quarantine_view",
    "resolve_pre_panic_backup", "start_security_depth_worker",
]
