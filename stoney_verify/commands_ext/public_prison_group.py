from __future__ import annotations

"""
Public Prison commands, attached to the grouped /mod surface:

/mod prison  — segregate a member into the prison voice channel
/mod release — release a member and restore the roles saved at imprison time

These live in their own module (mirroring how the other /mod subcommands are
organised) but register onto the shared ``mod_group`` from
``public_mod_group`` so staff keep one moderation surface, one staff gate
(``_staff_check``), and one hierarchy helper (``_actor_can_moderate_target``).
The enforcement itself lives in ``stoney_verify.community_prison``.
"""

from typing import Any, Optional

import discord
from discord import app_commands

from .. import community_prison as prison
from ..globals import now_utc  # noqa: F401  (kept for parity with public_mod_group)
from .common import (
    _staff_check,
    RUNTIME_STATS,
    member_autocomplete,
    require_target_member,
    safe_defer,
    safe_followup,
)
from .public_mod_group import _actor_can_moderate_target, mod_group

_REGISTERED = False


def _actor_label(user: Any) -> str:
    try:
        return f"{user} (`{int(user.id)}`)"
    except Exception:
        return "Staff"


@mod_group.command(name="prison", description="Imprison a member: prison voice channel only, until released or the timer ends.")
@app_commands.describe(
    member="Mention, ID, username, or display name of the member to imprison",
    duration="How long the sentence lasts",
    custom_minutes="Only used with the Custom duration (1 minute to 30 days)",
    reason="Reason saved to the mod-log prison record",
)
@app_commands.choices(
    duration=[
        app_commands.Choice(name="15 minutes", value="15m"),
        app_commands.Choice(name="1 hour", value="1h"),
        app_commands.Choice(name="6 hours", value="6h"),
        app_commands.Choice(name="24 hours", value="24h"),
        app_commands.Choice(name="Custom (use custom_minutes)", value="custom"),
        app_commands.Choice(name="Until lifted", value="until_lifted"),
    ]
)
@app_commands.autocomplete(member=member_autocomplete)
async def mod_prison_group_command(
    interaction: discord.Interaction,
    member: str,
    duration: app_commands.Choice[str],
    custom_minutes: Optional[int] = None,
    reason: Optional[str] = None,
) -> None:
    if not _staff_check(interaction):
        return await interaction.response.send_message("❌ Staff only.", ephemeral=True)

    await safe_defer(interaction, ephemeral=True)

    guild = interaction.guild
    if not guild or not guild.me:
        return await safe_followup(interaction, "❌ Invalid context.", ephemeral=True)

    target = await require_target_member(interaction, member)
    if target is None:
        return

    me = guild.me
    if not me.guild_permissions.manage_roles:
        return await safe_followup(interaction, "❌ I lack **Manage Roles** permission.", ephemeral=True)

    ok, why = _actor_can_moderate_target(interaction=interaction, target=target, action="imprison")
    if not ok:
        return await safe_followup(interaction, f"❌ {why}", ephemeral=True)

    guard_error = prison.check_imprison_guards(guild, interaction.user, target)
    if guard_error:
        return await safe_followup(interaction, f"❌ {guard_error}", ephemeral=True)

    duration_value = getattr(duration, "value", duration)
    try:
        duration_seconds = prison.resolve_duration(duration_value, custom_minutes)
    except prison.PrisonError as exc:
        return await safe_followup(interaction, f"❌ {exc}", ephemeral=True)

    action_reason = (reason or "").strip() or f"Imprisoned by {interaction.user} ({interaction.user.id})"
    try:
        record = await prison.imprison_member(
            guild,
            target,
            actor_id=int(interaction.user.id),
            actor_label=_actor_label(interaction.user),
            reason=action_reason,
            duration_seconds=duration_seconds,
            bot=interaction.client,
        )
    except prison.PrisonError as exc:
        return await safe_followup(interaction, f"❌ {exc}", ephemeral=True)
    except discord.Forbidden:
        return await safe_followup(interaction, "❌ Forbidden (permissions/hierarchy).", ephemeral=True)
    except Exception as exc:
        return await safe_followup(interaction, f"❌ Error: {exc}", ephemeral=True)

    try:
        RUNTIME_STATS["mod_actions"] = int(RUNTIME_STATS.get("mod_actions", 0)) + 1
    except Exception:
        pass

    length = prison.format_duration(duration_seconds)
    return await safe_followup(
        interaction,
        f"🔒 Imprisoned {target.mention} — {length.lower() if duration_seconds else length}. "
        "They can now see only the prison voice channel. The record is in the mod-log with a Release button.",
        ephemeral=True,
    )


@mod_group.command(name="release", description="Release a member from prison and restore the roles saved when they were imprisoned.")
@app_commands.describe(
    member="Mention, ID, username, or display name of the member to release",
    reason="Reason saved to the mod-log release record",
)
@app_commands.autocomplete(member=member_autocomplete)
async def mod_release_group_command(
    interaction: discord.Interaction,
    member: str,
    reason: Optional[str] = None,
) -> None:
    if not _staff_check(interaction):
        return await interaction.response.send_message("❌ Staff only.", ephemeral=True)

    await safe_defer(interaction, ephemeral=True)

    guild = interaction.guild
    if not guild or not guild.me:
        return await safe_followup(interaction, "❌ Invalid context.", ephemeral=True)

    target = await require_target_member(interaction, member)
    if target is None:
        return

    action_reason = (reason or "").strip() or f"Released by {interaction.user} ({interaction.user.id})"
    try:
        summary = await prison.release_member(
            guild,
            int(target.id),
            actor_label=_actor_label(interaction.user),
            reason=action_reason,
            bot=interaction.client,
        )
    except prison.PrisonError as exc:
        return await safe_followup(interaction, f"❌ {exc}", ephemeral=True)
    except discord.Forbidden:
        return await safe_followup(interaction, "❌ Forbidden (permissions/hierarchy).", ephemeral=True)
    except Exception as exc:
        return await safe_followup(interaction, f"❌ Error: {exc}", ephemeral=True)

    if summary is None:
        return await safe_followup(interaction, f"{target.mention} has no active prison record.", ephemeral=True)

    try:
        RUNTIME_STATS["mod_actions"] = int(RUNTIME_STATS.get("mod_actions", 0)) + 1
    except Exception:
        pass

    restored = len(summary.get("restored_role_ids") or [])
    note = ""
    if summary.get("discrepancies"):
        note = "\n⚠️ Some saved roles could not be restored — see the release record in the mod-log."
    return await safe_followup(
        interaction,
        f"🔓 Released {target.mention}. Restored {restored} saved role(s).{note}",
        ephemeral=True,
    )


def register_public_prison_group_commands(bot: Any, tree: app_commands.CommandTree) -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    # Subcommands were attached to the shared /mod group at import time;
    # public_mod_group's registrar owns adding the group itself to the tree.
    _REGISTERED = True
    try:
        print("✅ public_prison_group: registered /mod prison + /mod release")
    except Exception:
        pass


__all__ = ["register_public_prison_group_commands"]
