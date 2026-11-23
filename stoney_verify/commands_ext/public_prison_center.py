from __future__ import annotations

"""Prison doorway inside the /mod Moderation Center.

The live /mod surface is a panel (ModerationCenterView), not slash
subcommands, so Prison lives here alongside timeout/kick/ban: pick a
member, then imprison (duration + reason modal) or release. All
enforcement is delegated to ``stoney_verify.community_prison``; this
module is only the staff-facing doorway, using the same gates as the
other member actions (_staff_check via the center, require_review,
action_blockers, action_lock, record_member_action).
"""

from typing import Any, Optional

import discord

from .. import community_prison as prison
from ..ui.picker import DankUserSelect
from .member_role_browser_common import (
    action_blockers,
    action_lock,
    record_member_action,
    reply_ephemeral,
    require_review,
)
from .public_mod_command_center import (
    _OwnedView,
    _lookup_failure,
    _private,
    _require_staff,
    resolve_current_mod_member,
)

PRISON_PRESETS: tuple[tuple[str, str], ...] = (
    ("15 minutes", "15m"),
    ("1 hour", "1h"),
    ("6 hours", "6h"),
    ("24 hours", "24h"),
    ("Until lifted", "until_lifted"),
)
PRISON_DEFAULT_KEY = "1h"


def resolve_prison_seconds(preset_key: str, custom_text: str) -> tuple[bool, Optional[int], str]:
    """(ok, seconds_or_None_for_until_lifted, error). Exact minutes win."""
    custom = str(custom_text or "").strip()
    if custom:
        try:
            minutes = int(custom)
        except ValueError:
            return False, None, "Exact minutes must be a whole number."
        try:
            return True, prison.resolve_duration("custom", minutes), ""
        except prison.PrisonError as exc:
            return False, None, str(exc)
    try:
        return True, prison.resolve_duration(preset_key or PRISON_DEFAULT_KEY), ""
    except prison.PrisonError as exc:
        return False, None, str(exc)


def _center_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🔒 Prison",
        description=(
            "Pick a member to imprison or release.\n\n"
            "An imprisoned member keeps only the Prison role and can see "
            "only the prison voice channel until they are released or the "
            "timer ends. Their roles are saved and restored on release."
        ),
        color=discord.Color.dark_red(),
    )
    embed.set_footer(text="Imprison and release are logged to the mod-log and the member's record.")
    return embed


def prison_member_embed(member: discord.Member, record: Optional[dict]) -> discord.Embed:
    if record is None:
        embed = discord.Embed(
            title="🔒 Prison — Member",
            description=f"{member.mention} (`{member.id}`) is **not** imprisoned.",
            color=discord.Color.blurple(),
        )
        return embed
    embed = discord.Embed(
        title="🔒 Prison — Member",
        description=f"{member.mention} (`{member.id}`) is **imprisoned**.",
        color=discord.Color.dark_red(),
    )
    imprisoned_at = record.get("imprisoned_at")
    since = f"<t:{int(imprisoned_at.timestamp())}:R>" if imprisoned_at else "unknown"
    embed.add_field(
        name="Status",
        value=f"Imprisoned {since} by {record.get('actor_label') or 'Staff'}",
        inline=False,
    )
    embed.add_field(name="Reason", value=(record.get("reason") or "No reason provided.")[:1024], inline=False)
    expires = record.get("expires_at")
    if expires is not None:
        ts = int(expires.timestamp())
        sentence = f"Auto-release <t:{ts}:F> • <t:{ts}:R>"
    else:
        sentence = "Until a staff member releases them"
    embed.add_field(name="Sentence", value=sentence, inline=False)
    return embed


async def _fresh_member(interaction: discord.Interaction, user_id: int) -> Optional[discord.Member]:
    target, status = await resolve_current_mod_member(interaction.guild, user_id)
    if target is None:
        await _private(interaction, _lookup_failure(status, user_id))
        return None
    return target


class PrisonMemberSelect(DankUserSelect):
    """Pick the member to imprison or release (house picker framework)."""

    def __init__(self, owner_id: int) -> None:
        super().__init__(
            author_id=int(owner_id),
            on_pick=self._open_member,
            placeholder="Pick a member for prison…",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.custom_id = "dank:mod:prison:member:v1"

    async def _open_member(self, interaction: discord.Interaction, selected: object) -> None:
        if not await _require_staff(interaction):
            return
        member_id = int(getattr(selected, "id", 0) or 0)
        if member_id <= 0:
            return await _private(interaction, "❌ Select a member.")
        center = self.view
        await open_prison_member(
            interaction, member_id,
            owner_id=center.owner_id, center=center, replace_original=True,
        )


class PrisonCenterView(_OwnedView):
    """Prison entry inside /mod. Doubles as the parent PrisonMemberView
    returns to (rebuild/render_embed mirror ModerationCenterView)."""

    role = None

    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id)
        self.add_item(PrisonMemberSelect(owner_id))

    def rebuild(self) -> None:
        """Called by PrisonMemberView's Back button; nothing to recompute."""

    def render_embed(self) -> discord.Embed:
        return _center_embed()


async def open_prison_member(
    interaction: discord.Interaction, user_id: int, *,
    owner_id: int, center: Any = None, replace_original: bool = False,
) -> None:
    if interaction.guild is None or not await _require_staff(interaction):
        return
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=not replace_original)
    target = await _fresh_member(interaction, user_id)
    if target is None:
        return
    if not await require_review(interaction):
        return
    record = await prison.member_record(int(interaction.guild.id), int(user_id))
    parent = center if center is not None else PrisonCenterView(owner_id)
    view = PrisonMemberView(owner_id=owner_id, member_id=int(user_id), center=parent, record=record)
    embed = prison_member_embed(target, record)
    if replace_original:
        await interaction.edit_original_response(
            embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await _private(interaction, embed=embed, view=view)


class PrisonMemberView(_OwnedView):
    def __init__(self, *, owner_id: int, member_id: int, center: Any, record: Optional[dict]) -> None:
        super().__init__(owner_id)
        self.member_id = int(member_id)
        self.center = center
        self.record = record
        for child in self.children:
            if getattr(child, "label", None) == "Release":
                child.disabled = record is None

    @discord.ui.button(label="Imprison…", emoji="🔒", style=discord.ButtonStyle.danger, row=0)
    async def imprison(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(MemberPrisonModal(self))

    @discord.ui.button(label="Release", emoji="🔓", style=discord.ButtonStyle.success, row=0)
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await require_review(interaction):
            return
        target = await _fresh_member(interaction, self.member_id)
        if target is None:
            return
        actor_label = f"{interaction.user} (`{int(interaction.user.id)}`)"
        async with action_lock(interaction.guild.id, target.id, "release"):
            try:
                summary = await prison.release_member(
                    interaction.guild, int(target.id),
                    actor_label=actor_label,
                    reason="Released from the /mod prison panel.",
                    bot=interaction.client,
                )
            except prison.PrisonError as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return
        if summary is None:
            await interaction.followup.send("That prison record is already closed.", ephemeral=True)
            return
        await record_member_action(
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            target_id=target.id,
            action="release",
            reason="Released from the /mod prison panel.",
            metadata={"ok": True, "restored": len(summary.get("restored_role_ids") or [])},
        )
        restored = len(summary.get("restored_role_ids") or [])
        await interaction.followup.send(
            f"🔓 Released {target.mention}. Restored {restored} saved role(s).",
            ephemeral=True,
        )
        record = await prison.member_record(int(interaction.guild.id), int(target.id))
        view = PrisonMemberView(owner_id=self.owner_id, member_id=self.member_id, center=self.center, record=record)
        await interaction.edit_original_response(
            embed=prison_member_embed(target, record), view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True)
        self.center.rebuild()
        await interaction.edit_original_response(
            embed=self.center.render_embed(), view=self.center,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _prison_duration_select() -> discord.ui.Select:
    return discord.ui.Select(
        options=[
            discord.SelectOption(label=label, value=key, default=key == PRISON_DEFAULT_KEY)
            for label, key in PRISON_PRESETS
        ],
        min_values=1,
        max_values=1,
    )


class MemberPrisonModal(discord.ui.Modal, title="Imprison member"):
    """One step: pick a length, give a reason. Exact minutes stay available."""

    duration = discord.ui.Label(
        text="How long",
        description="They will see only the prison voice channel until release.",
        component=_prison_duration_select(),
    )
    exact_minutes = discord.ui.Label(
        text="Or exact minutes (optional)",
        component=discord.ui.TextInput(
            placeholder="Leave empty to use the length above",
            max_length=6,
            required=False,
        ),
    )
    reason = discord.ui.Label(
        text="Reason",
        description="Saved to the mod-log prison record.",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=400,
            placeholder="Why is this member being imprisoned?",
        ),
    )

    def __init__(self, parent: PrisonMemberView) -> None:
        super().__init__(timeout=300)
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await require_review(interaction):
            return
        target = await _fresh_member(interaction, self.parent.member_id)
        if target is None:
            return
        select = self.duration.component
        values = list(getattr(select, "values", []) or [])
        preset = values[0] if values else PRISON_DEFAULT_KEY
        custom = str(getattr(self.exact_minutes.component, "value", "") or "")
        ok, seconds, error = resolve_prison_seconds(preset, custom)
        if not ok:
            await reply_ephemeral(interaction, f"❌ {error}")
            return
        blockers = await action_blockers(interaction.guild, interaction.user, target, "prison")
        if blockers:
            await reply_ephemeral(interaction, "❌ Imprison blocked:\n• " + "\n• ".join(blockers))
            return
        guard_error = prison.check_imprison_guards(interaction.guild, interaction.user, target)
        if guard_error:
            await reply_ephemeral(interaction, f"❌ {guard_error}")
            return
        reason = str(getattr(self.reason.component, "value", "") or "").strip()
        actor_label = f"{interaction.user} (`{int(interaction.user.id)}`)"
        async with action_lock(interaction.guild.id, target.id, "prison"):
            try:
                await prison.imprison_member(
                    interaction.guild, target,
                    actor_id=int(interaction.user.id),
                    actor_label=actor_label,
                    reason=reason or f"Imprisoned by {interaction.user} ({interaction.user.id})",
                    duration_seconds=seconds,
                    bot=interaction.client,
                )
                result = (
                    f"🔒 Imprisoned {target.mention} — "
                    f"{prison.format_duration(seconds).lower() if seconds else 'until lifted'}. "
                    "They can now see only the prison voice channel."
                )
                succeeded = True
            except prison.PrisonError as exc:
                result = f"❌ {exc}"
                succeeded = False
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action="prison",
                reason=reason,
                metadata={"ok": succeeded, "duration_seconds": seconds},
            )
        await interaction.followup.send(result, ephemeral=True)


async def open_prison_center(interaction: discord.Interaction) -> None:
    if not await _require_staff(interaction):
        return
    await _private(
        interaction,
        embed=_center_embed(),
        view=PrisonCenterView(int(interaction.user.id)),
    )


__all__ = ["PrisonCenterView", "PrisonMemberView", "MemberPrisonModal", "open_prison_center", "resolve_prison_seconds"]
