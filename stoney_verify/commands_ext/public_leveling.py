from __future__ import annotations

"""Leveling / XP inside /dank levels (G1).

Panel path (depth <= 3 from /dank): /dank levels panel -> buttons for
Leaderboard, My Rank Card, On/Off (server managers), and Rewards.
Reward roles are set with /dank levels reward-set (Discord's own role
picker), which keeps one source of truth: leveling_settings_v1 in the
canonical guild config.
"""

from io import BytesIO
from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.leveling_runtime import install_leveling_runtime
from stoney_verify.leveling_service import (
    SETTINGS_KEY,
    LevelingSettings,
    LevelingUnavailable,
    get_member,
    leaderboard,
    parse_settings,
    rank_of,
    set_opt_out,
    settings_from_config,
    settings_payload,
)

_REGISTERED = False
levels_group = app_commands.Group(name="levels", description="Member levels, XP, and the server leaderboard.")


async def _reply(interaction: discord.Interaction, content: str, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> LevelingSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: LevelingSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        saved = await _load_settings(guild_id)
        return saved == settings
    except Exception:
        return False


def _panel_embed(guild: discord.Guild, settings: LevelingSettings) -> discord.Embed:
    embed = discord.Embed(
        title="⭐ Levels & XP",
        description=(
            "Members earn 15–25 XP for chatting, at most once a minute.\n"
            "Each new level takes 100 XP more than the last "
            "(Level 2 at 100 XP, Level 3 at 300 XP, Level 4 at 600 XP)."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Leveling is", value="On ✅" if settings.enabled else "Off — a server manager can turn it on below.", inline=False)
    if settings.rewards:
        lines = []
        for level in sorted(settings.rewards):
            role = guild.get_role(int(settings.rewards[level]))
            lines.append(f"Level {level} → {role.mention if role else 'a deleted role'}")
        embed.add_field(name="Level-up role rewards", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Level-up role rewards", value="None set. Managers: `/dank levels reward-set`", inline=False)
    embed.set_footer(text="Use /dank levels rank to see a rank card. Members can opt out any time.")
    return embed


def _leaderboard_embed(guild: discord.Guild, rows: list[dict[str, Any]]) -> discord.Embed:
    embed = discord.Embed(title=f"🏆 {guild.name} Leaderboard", color=discord.Color.gold())
    if not rows:
        embed.description = "No one has earned XP yet. Chat to get on the board."
        return embed
    lines = []
    for row in rows:
        member = guild.get_member(int(row["user_id"]))
        name = member.display_name if member else f"Member {row['user_id']}"
        lines.append(f"**{row['rank']}.** {name} — Level {row['level']} · {row['xp']} XP")
    embed.description = "\n".join(lines)
    return embed


async def _rank_card_file(member: discord.Member, guild_config: Any) -> discord.File | None:
    """Reuse the existing profile signature renderer for the rank card."""
    try:
        info = await get_member(member.guild.id, member.id)
        rank = await rank_of(member.guild.id, member.id)
        if info is None:
            return None
        from stoney_verify.profile_signature_live_renderer import render_member_profile_signature
        from stoney_verify.profile_signature_style import effective_profile_style

        style = effective_profile_style({}, guild_config)
        image = await render_member_profile_signature(
            member,
            style=style,
            role_labels=[f"Level {info['level']}", f"Rank #{rank}" if rank else "Unranked"],
            date_labels=[f"{info['xp']} XP total"],
            platform_labels=[],
        )
        return discord.File(BytesIO(image), filename=f"rank-{member.id}.png")
    except Exception:
        return None


async def _show_rank(interaction: discord.Interaction, member: discord.Member) -> None:
    guild = interaction.guild
    try:
        info = await get_member(guild.id, member.id)
        rank = await rank_of(guild.id, member.id)
    except LevelingUnavailable:
        return await _reply(interaction, "Leveling storage is not ready yet. No XP has been recorded.")
    if info is None:
        return await _reply(interaction, f"{member.display_name} has no XP yet.")
    config = await get_guild_config(int(guild.id))
    card = await _rank_card_file(member, config)
    text = (
        f"⭐ **{member.display_name}** — Level **{info['level']}** · {info['xp']} XP"
        + (f" · Rank **#{rank}**" if rank else "")
        + f"\n{info['into_level']} / {info['next_level_xp']} XP toward the next level."
    )
    if card is not None:
        return await _reply(interaction, text, file=card)
    return await _reply(interaction, text)


class LevelingPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Leaderboard", emoji="🏆", style=discord.ButtonStyle.primary, row=0)
    async def leaderboard_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            rows = await leaderboard(interaction.guild.id, limit=10)
        except LevelingUnavailable:
            return await _reply(interaction, "Leveling storage is not ready yet.")
        await _reply(interaction, embed=_leaderboard_embed(interaction.guild, rows), content=None)

    @discord.ui.button(label="My Rank Card", emoji="⭐", style=discord.ButtonStyle.secondary, row=0)
    async def rank_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _show_rank(interaction, interaction.user)

    @discord.ui.button(label="Turn On / Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can turn leveling on or off.")
        settings = await _load_settings(interaction.guild.id)
        updated = LevelingSettings(enabled=not settings.enabled, rewards=settings.rewards)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _reply(
            interaction,
            f"Leveling is now **{'on' if updated.enabled else 'off'}** for this server.",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Stop / Start Counting Me", emoji="🙋", style=discord.ButtonStyle.secondary, row=1)
    async def optout_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            info = await get_member(interaction.guild.id, interaction.user.id)
            opted = bool(info and info.get("opted_out"))
            await set_opt_out(interaction.guild.id, interaction.user.id, opted_out=not opted)
        except LevelingUnavailable:
            return await _reply(interaction, "Leveling storage is not ready yet.")
        await _reply(
            interaction,
            "You are now **counted** in leveling again." if opted else "Okay — your messages no longer earn XP and you are off the leaderboard.",
        )


async def open_levels_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(
        interaction, None,
        embed=_panel_embed(interaction.guild, settings),
        view=LevelingPanelView(owner_id=interaction.user.id),
    )


@levels_group.command(name="panel", description="Open the levels panel: leaderboard, rank cards, and settings.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_levels_panel(interaction)


@levels_group.command(name="leaderboard", description="Show this server's top members by XP.")
async def leaderboard_command(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    try:
        rows = await leaderboard(interaction.guild.id, limit=10)
    except LevelingUnavailable:
        return await _reply(interaction, "Leveling storage is not ready yet.")
    await _reply(interaction, None, embed=_leaderboard_embed(interaction.guild, rows))


@levels_group.command(name="rank", description="Show a member's level, XP, rank, and rank card.")
@app_commands.describe(member="Whose rank to show (defaults to you)")
async def rank_command(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    await _show_rank(interaction, member or interaction.user)


@levels_group.command(name="reward-set", description="Give a role when members reach a level (server managers).")
@app_commands.describe(level="Level that earns the role (2-100)", role="Role to give at that level")
async def reward_set_command(interaction: discord.Interaction, level: app_commands.Range[int, 2, 100], role: discord.Role) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can set level rewards.")
    settings = await _load_settings(interaction.guild.id)
    rewards = dict(settings.rewards)
    rewards[int(level)] = int(role.id)
    if not await _save_settings(interaction.guild.id, LevelingSettings(enabled=settings.enabled, rewards=rewards)):
        return await _reply(interaction, "Couldn't save that reward. Try again.")
    await _reply(interaction, f"✅ Members who reach **Level {int(level)}** now get {role.mention}.", )


@levels_group.command(name="reward-remove", description="Remove a level's role reward (server managers).")
@app_commands.describe(level="Level whose reward to remove")
async def reward_remove_command(interaction: discord.Interaction, level: app_commands.Range[int, 2, 100]) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can change level rewards.")
    settings = await _load_settings(interaction.guild.id)
    rewards = dict(settings.rewards)
    if int(level) not in rewards:
        return await _reply(interaction, f"There is no reward set for Level {int(level)}.")
    del rewards[int(level)]
    if not await _save_settings(interaction.guild.id, LevelingSettings(enabled=settings.enabled, rewards=rewards)):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, f"✅ Removed the Level {int(level)} reward.")


def register_public_leveling(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_leveling_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(levels_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["levels_group", "open_levels_panel", "register_public_leveling"]
