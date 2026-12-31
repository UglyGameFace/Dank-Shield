from __future__ import annotations

"""Leveling / XP inside /dank levels (G1 + Leveling Depth I).

Panel path (depth <= 3 from /dank): /dank levels panel -> buttons for
Leaderboard, My Rank Card, On/Off (server managers), Rewards, XP Rules
(server managers), Statroles (server managers; remainders R2 — automatic
roles by level, rules stored in the same settings payload) and Manage
Member XP (server managers).
Reward roles are set with /dank levels reward-set (Discord's own role
picker), which keeps one source of truth: leveling_settings_v1 in the
canonical guild config.

Depth I adds, all inside that same settings payload: no-XP channel/role
lists, XP multipliers (server-wide / per-role / per-channel, 0-5x), one
timed double-XP window, staff XP tools (add / remove / set level / reset
one member, each written to the server's mod-log channel), and level-up
announcement routing (current channel / DM / chosen channel / off) with a
custom message template.

Multiplier precedence (one rule, stated in the panel too): a channel or
role on the No-XP list means no XP at all. Otherwise the channel
multiplier wins if set, then the highest matching role multiplier, then
the server-wide multiplier. An active double-XP window multiplies the
result of that chain.

Polish batch (remainders R5, 2026-12-31), all inside the same
settings payload: a guild rank-card accent colour (XP Rules -> Rank
Card Colour; guild-level only — the rank-card renderer takes no
per-member colour), per-level level-up message overrides (Level-Up
Messages -> Per-Level Messages; precedence per-level override ->
guild custom message -> default), and a whole-server XP reset
(Manage Member XP -> Reset All Server XP) behind two separate
confirm presses, mod-logged, with reward roles re-synced through the
one existing sync path.

Variety packs (remainders R6, 2026-12-31), same payload again:
built-in themed level-up message packs (Level-Up Messages ->
Message Pack) — a guild that writes nothing gets its chosen pack
(General until it picks another), drawn shuffle-bag style so no
message repeats until the whole pack has been used. Precedence:
per-level override -> guild custom message -> chosen pack.
"""

import time
from dataclasses import replace
from io import BytesIO
from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.guild_config import get_guild_config, get_modlog_channel_id, upsert_guild_config
from stoney_verify.ui.picker import DankMultiPickerView, DankPickerView, make_choice
from stoney_verify.leveling_runtime import install_leveling_runtime, role_grant_blocker
from stoney_verify.leveling_service import (
    ADMIN_MAX_SET_LEVEL,
    ADMIN_XP_MAX_AMOUNT,
    ANNOUNCE_PACKS,
    MAX_LEVEL_ANNOUNCE_OVERRIDES,
    MAX_REWARD_LEVEL,
    MAX_STATROLES_PER_GUILD,
    MULTIPLIER_MAX,
    MULTIPLIER_MIN,
    RANK_CARD_COLORS,
    SETTINGS_KEY,
    DoubleXpWindow,
    LevelingSettings,
    LevelingUnavailable,
    StatroleRule,
    add_statrole_rule,
    admin_adjust_xp,
    announce_pack_label,
    announce_pack_size,
    announce_source_text,
    clear_level_announce_override,
    get_member,
    leaderboard,
    parse_settings,
    preview_pack_messages,
    rank_card_color_hex,
    rank_card_color_label,
    rank_of,
    remove_statrole_rule,
    reset_guild_xp,
    set_level_announce_override,
    set_opt_out,
    settings_from_config,
    settings_payload,
    week_start_for,
    weekly_leaderboard,
    with_announce_pack,
)

_REGISTERED = False
levels_group = app_commands.Group(name="levels", description="Member levels, XP, and the server leaderboard.")

_PRECEDENCE_TEXT = (
    "How XP is worked out: a channel or role on the No-XP list means no XP at all. "
    "Otherwise a channel multiplier wins first, then the highest role multiplier, "
    "then the server-wide multiplier. A Double XP event multiplies the result."
)


async def _reply(interaction: discord.Interaction, content: str, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


async def _defer(interaction: discord.Interaction) -> None:
    """Acknowledge before any settings load/save, so a slow backend cannot
    eat Discord's response window. Idempotent: if an earlier check already
    replied (e.g. the manager gate), this is a no-op, never a double ack.
    ``_reply`` above already routes to followup once deferred. A failed
    defer never blocks the handler: ``_reply`` still answers, exactly as
    ``commands_ext.common.safe_defer`` treats defer failures."""
    if interaction.response.is_done():
        return
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        pass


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


async def _save_and_confirm(
    interaction: discord.Interaction, settings: LevelingSettings, message: str, **kwargs: Any,
) -> None:
    if interaction.guild is None or not await _save_settings(interaction.guild.id, settings):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, message, **kwargs)


def _duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _multiplier_text(value: float) -> str:
    return f"{float(value):g}x"


def _panel_embed(guild: discord.Guild, settings: LevelingSettings) -> discord.Embed:
    embed = discord.Embed(
        title="⭐ Levels & XP",
        description=(
            "Members earn 15–25 XP for chatting, at most once a minute, "
            "and XP for every minute spent in voice chat.\n"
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
    _add_depth1_fields(embed, guild, settings)
    _add_voice_fields(embed, guild, settings)
    _add_statrole_fields(embed, guild, settings)
    embed.set_footer(text="Use /dank levels rank to see a rank card. Members can opt out any time.")
    return embed


def _statrole_lines(guild: discord.Guild, settings: LevelingSettings) -> list[str]:
    lines = []
    for rule in settings.statroles:
        role = guild.get_role(int(rule.role_id)) if hasattr(guild, "get_role") else None
        if role is None:
            lines.append(
                f"Level {int(rule.level)} or above → a deleted role — this rule does nothing "
                "until a role with that ID exists again, or you remove the rule."
            )
        else:
            lines.append(f"Level {int(rule.level)} or above → {role.mention}")
    return lines


def _add_statrole_fields(embed: discord.Embed, guild: discord.Guild, settings: LevelingSettings) -> None:
    """Statroles summary field, kept in its own builder section."""
    if settings.statroles:
        value = "\n".join(_statrole_lines(guild, settings))[:1024]
    else:
        value = "None set. Managers: use the Statroles button below to add one."
    embed.add_field(
        name=f"Statroles — automatic roles by level ({len(settings.statroles)} of {MAX_STATROLES_PER_GUILD} max)",
        value=value,
        inline=False,
    )


def _add_voice_fields(embed: discord.Embed, guild: discord.Guild, settings: LevelingSettings) -> None:
    """Voice sweep summary field, kept in its own builder section."""
    if int(settings.voice_xp_per_minute) > 0:
        voice = f"**{settings.voice_xp_per_minute} XP per minute** in voice chat (the AFK channel does not count)."
    else:
        voice = "Off — time in voice earns no XP (voice time is still counted in Server Analytics)."
    if settings.reward_mode == "replace":
        rewards = "Replace — members keep only their highest level reward role."
    else:
        rewards = "Stack — members keep every reward role they earn."
    if settings.remove_rewards_on_drop:
        rewards += " If a member's level drops below a reward, that role is taken back."
    embed.add_field(name="Voice XP", value=voice, inline=False)
    embed.add_field(name="Reward roles", value=rewards, inline=False)


def _add_depth1_fields(embed: discord.Embed, guild: discord.Guild, settings: LevelingSettings) -> None:
    """Depth I summary fields, kept in their own builder section."""
    rules = [
        f"No-XP channels: **{len(settings.no_xp_channel_ids)}** · No-XP roles: **{len(settings.no_xp_role_ids)}**",
        f"Server-wide multiplier: **{_multiplier_text(settings.global_multiplier)}**",
    ]
    if settings.channel_multipliers:
        rules.append(f"Channel multipliers set: **{len(settings.channel_multipliers)}**")
    if settings.role_multipliers:
        rules.append(f"Role multipliers set: **{len(settings.role_multipliers)}**")
    rules.append(_PRECEDENCE_TEXT)
    embed.add_field(name="XP rules", value="\n".join(rules), inline=False)
    window = settings.double_xp
    if window is not None:
        now_ts = time.time()
        if window.is_active(now_ts):
            value = f"🟢 **On now:** {_multiplier_text(window.multiplier)} — {_duration_text(window.seconds_remaining(now_ts))} left."
        elif window.end_ts <= now_ts:
            value = "The last Double XP event has ended."
        else:
            value = f"Starts in {_duration_text(int(window.start_ts - now_ts))}: {_multiplier_text(window.multiplier)} for {_duration_text(int(window.end_ts - window.start_ts))}."
        embed.add_field(name="Double XP event", value=value, inline=False)
    mode_labels = {
        "channel": "Posted in the channel where the member was chatting",
        "dm": "Sent to the member in a DM",
        "custom": "Posted in a chosen channel",
        "off": "Off — no level-up posts",
    }
    announce = mode_labels.get(settings.announce_mode, mode_labels["channel"])
    if settings.announce_mode == "custom" and settings.announce_channel_id:
        channel = guild.get_channel(int(settings.announce_channel_id))
        announce += f" ({channel.mention if channel else 'a deleted channel'})"
    if settings.announce_message:
        announce += f"\nCustom message: “{settings.announce_message}”"
    else:
        announce += (
            f"\nMessage pack: **{announce_pack_label(settings)}** "
            f"({announce_pack_size(settings)} different messages, rotated so none repeats "
            "until every one has been used) — managers can change it under XP Rules → Level-Up Messages → Message Pack."
        )
    if settings.level_announce_messages:
        announce += (
            f"\nPer-level messages set for level(s): "
            + ", ".join(str(level) for level in sorted(settings.level_announce_messages))
            + " — those win over the custom message for that level."
        )
    embed.add_field(name="Level-up messages", value=announce, inline=False)
    embed.add_field(
        name="Rank card colour",
        value=(
            f"**{rank_card_color_label(settings)}** — managers can change it under XP Rules → Rank Card Colour."
            if settings.rank_card_color else
            "Default (today's look) — managers can pick a colour under XP Rules → Rank Card Colour."
        ),
        inline=False,
    )


def _weekly_embed(guild: discord.Guild, this_week: list[dict[str, Any]], last_week: list[dict[str, Any]]) -> discord.Embed:
    embed = discord.Embed(title=f"📅 {guild.name} — This Week's XP Race", color=discord.Color.teal())
    if this_week:
        lines = []
        for row in this_week:
            # Mention markup, never a raw ID: Discord renders it as
            # the member's name, tappable to their profile, whether
            # or not the member is in cache. These panels are sent
            # with AllowedMentions.none(), so nobody gets pinged.
            lines.append(f"**{row['rank']}.** <@{int(row['user_id'])}> — {row['xp_gained']} XP earned this week")
        embed.description = "\n".join(lines)
    else:
        embed.description = "No XP earned yet this week. Chat or join voice to start the race."
    if last_week:
        lines = []
        for row in last_week[:3]:
            lines.append(f"**{row['rank']}.** <@{int(row['user_id'])}> — {row['xp_gained']} XP")
        embed.add_field(name="Last week's winners", value="\n".join(lines), inline=False)
    embed.set_footer(text="Weeks run Monday to Sunday (UTC). Staff XP corrections do not count toward the race.")
    return embed


def _leaderboard_embed(guild: discord.Guild, rows: list[dict[str, Any]]) -> discord.Embed:
    embed = discord.Embed(title=f"🏆 {guild.name} Leaderboard", color=discord.Color.gold())
    if not rows:
        embed.description = "No one has earned XP yet. Chat to get on the board."
        return embed
    lines = []
    for row in rows:
        # Mention markup (see _weekly_embed): always a clickable
        # username, never a raw "Member <id>".
        lines.append(f"**{row['rank']}.** <@{int(row['user_id'])}> — Level {row['level']} · {row['xp']} XP")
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
        from stoney_verify.profile_signature_style import derive_custom_colors, effective_profile_style

        style = effective_profile_style({}, guild_config)
        # R5: guild rank-card accent colour. Guild-level only — the
        # renderer above is fed an empty member-preference map, so
        # there is no per-member colour in this path to override.
        accent_hex = rank_card_color_hex(settings_from_config(guild_config))
        if accent_hex:
            primary, secondary, tertiary, highlight = derive_custom_colors(accent_hex)
            style = {
                **style,
                "color_mode": "custom",
                "custom_primary": primary,
                "custom_secondary": secondary,
                "custom_tertiary": tertiary,
                "custom_highlight": highlight,
            }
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


async def _log_admin_xp_action(
    interaction: discord.Interaction, *, action: str, target_name: str, details: str,
) -> bool:
    """Write one staff XP change to the server's configured mod-log channel.

    Same pattern as the moderation commands: resolve the mod-log channel
    from the guild config and post an embed there. Returns False when no
    mod-log channel is configured or the post fails, so the caller can
    tell the staff member the action was not logged.
    """
    guild = interaction.guild
    if guild is None:
        return False
    try:
        channel_id = int(await get_modlog_channel_id(guild.id) or 0)
        if channel_id <= 0:
            return False
        channel = guild.get_channel(channel_id)
        if channel is None:
            return False
        embed = discord.Embed(title=f"⭐ Leveling — {action}", color=discord.Color.orange())
        embed.add_field(name="Member", value=str(target_name)[:1024], inline=False)
        embed.add_field(name="Staff member", value=f"{interaction.user} ({interaction.user.id})", inline=False)
        embed.add_field(name="Details", value=str(details)[:1024], inline=False)
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        return True
    except Exception:
        return False


def _parse_multiplier_input(raw: str) -> float | None:
    try:
        value = float(str(raw).strip().rstrip("xX"))
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if not MULTIPLIER_MIN <= value <= MULTIPLIER_MAX:
        return None
    return value


# ---------------------------------------------------------------------------
# Shared view base: only the member who opened the panel can use it.
# ---------------------------------------------------------------------------

class _OwnedView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


async def _require_manager(interaction: discord.Interaction) -> bool:
    if not _manager(interaction):
        await _reply(interaction, "Only server managers can change leveling settings.")
        return False
    return True


# ---------------------------------------------------------------------------
# Main levels panel
# ---------------------------------------------------------------------------

class LevelingPanelView(_OwnedView):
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

    @discord.ui.button(label="Weekly Leaderboard", emoji="📅", style=discord.ButtonStyle.secondary, row=0)
    async def weekly_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from datetime import datetime, timedelta, timezone

        today = datetime.now(timezone.utc).date()
        this_start = week_start_for(today)
        try:
            this_week = await weekly_leaderboard(interaction.guild.id, week_start=this_start, limit=10)
            last_week = await weekly_leaderboard(interaction.guild.id, week_start=this_start - timedelta(days=7), limit=3)
        except LevelingUnavailable:
            return await _reply(interaction, "Leveling storage is not ready yet.")
        await _reply(interaction, embed=_weekly_embed(interaction.guild, this_week, last_week), content=None)

    @discord.ui.button(label="Turn On / Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, enabled=not settings.enabled)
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

    @discord.ui.button(label="XP Rules", emoji="⚙️", style=discord.ButtonStyle.secondary, row=2)
    async def rules_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "⚙️ **XP Rules** — pick what to change.\n" + _PRECEDENCE_TEXT,
            view=LevelingRulesView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Statroles", emoji="🎖️", style=discord.ButtonStyle.secondary, row=2)
    async def statroles_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await open_statroles_panel(interaction)

    @discord.ui.button(label="Manage Member XP", emoji="🛠️", style=discord.ButtonStyle.secondary, row=2)
    async def admin_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(
            interaction,
            "🛠️ **Manage Member XP** — pick a member first. Every change is written to the mod-log channel.",
            view=AdminMemberPickView(owner_id=interaction.user.id),
        )


# ---------------------------------------------------------------------------
# XP Rules home
# ---------------------------------------------------------------------------

class LevelingRulesView(_OwnedView):
    @discord.ui.button(label="No-XP Channels", emoji="🚫", style=discord.ButtonStyle.secondary, row=0)
    async def noxp_channels_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        current = _names_for_ids(interaction.guild, settings.no_xp_channel_ids, kind="channel")
        await _reply(
            interaction,
            "🚫 **No-XP Channels** — messages in these channels earn no XP.\n"
            f"Right now: {current}\nUse the picker to add channels, or the button under it to take channels off the list.",
            view=NoXpChannelsView(owner_id=interaction.user.id, current_ids=settings.no_xp_channel_ids),
        )

    @discord.ui.button(label="No-XP Roles", emoji="🚫", style=discord.ButtonStyle.secondary, row=0)
    async def noxp_roles_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        current = _names_for_ids(interaction.guild, settings.no_xp_role_ids, kind="role")
        await _reply(
            interaction,
            "🚫 **No-XP Roles** — members holding any of these roles earn no XP.\n"
            f"Right now: {current}\nUse the picker to add roles, or the button under it to take roles off the list.",
            view=NoXpRolesView(owner_id=interaction.user.id, current_ids=settings.no_xp_role_ids),
        )

    @discord.ui.button(label="XP Multipliers", emoji="✖️", style=discord.ButtonStyle.secondary, row=1)
    async def multipliers_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        lines = [f"Server-wide: **{_multiplier_text(settings.global_multiplier)}**"]
        for role_id, value in sorted(settings.role_multipliers.items()):
            role = interaction.guild.get_role(int(role_id))
            lines.append(f"Role {role.mention if role else 'a deleted role'}: **{_multiplier_text(value)}**")
        for channel_id, value in sorted(settings.channel_multipliers.items()):
            channel = interaction.guild.get_channel(int(channel_id))
            lines.append(f"Channel {channel.mention if channel else 'a deleted channel'}: **{_multiplier_text(value)}**")
        lines.append(_PRECEDENCE_TEXT)
        lines.append(f"Multipliers can be {MULTIPLIER_MIN:g}x to {MULTIPLIER_MAX:g}x. Setting one to 0 makes XP come out as zero there.")
        await _reply(
            interaction,
            "✖️ **XP Multipliers**\n" + "\n".join(lines),
            view=MultipliersView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Double XP Event", emoji="⏰", style=discord.ButtonStyle.secondary, row=1)
    async def double_xp_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        window = settings.double_xp
        now_ts = time.time()
        if window is None:
            status = "No Double XP event is set."
        elif window.is_active(now_ts):
            status = f"🟢 On now: **{_multiplier_text(window.multiplier)}**, {_duration_text(window.seconds_remaining(now_ts))} left."
        elif window.end_ts <= now_ts:
            status = "The last event has ended."
        else:
            status = f"Set to start in {_duration_text(int(window.start_ts - now_ts))} at {_multiplier_text(window.multiplier)}."
        await _reply(
            interaction,
            "⏰ **Double XP Event** — one timed event that multiplies everyone's XP while it runs. "
            "It starts and ends on its own; nothing else to press.\n" + status,
            view=DoubleXpView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Level-Up Messages", emoji="📣", style=discord.ButtonStyle.secondary, row=2)
    async def announce_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "📣 **Level-Up Messages** — choose where the level-up post goes and what it says.\n"
            f"Right now the words come from **{announce_source_text(settings)}**. "
            "A message set for one level (Per-Level Messages) still wins for that level.\n"
            "The message can use {user}, {level} and {server}.",
            view=AnnounceView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Voice XP & Rewards", emoji="🎙️", style=discord.ButtonStyle.secondary, row=2)
    async def voice_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "🎙️ **Voice XP & Reward Roles**\n"
            f"Voice XP: **{settings.voice_xp_per_minute} XP per minute** in voice (AFK channel never counts). "
            "Voice XP uses the same multipliers and No-XP lists as chat.\n"
            f"Reward roles: **{'Replace — only the highest reward role is kept' if settings.reward_mode == 'replace' else 'Stack — every earned reward role is kept'}**.\n"
            f"Take rewards back when a level drops: **{'On' if settings.remove_rewards_on_drop else 'Off'}** "
            "(Replace mode always keeps roles in line with the member's level).",
            view=VoiceRewardsView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Rank Card Colour", emoji="🎨", style=discord.ButtonStyle.secondary, row=3)
    async def rank_color_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "🎨 **Rank Card Colour** — the accent colour on every member's rank card in this server.\n"
            f"Right now: **{rank_card_color_label(settings)}**.\n"
            "Pick a colour below. Picking Default puts the card back to today's look.",
            view=_rank_card_color_picker(interaction, settings),
        )


def _rank_card_color_picker(interaction: discord.Interaction, settings: LevelingSettings) -> DankPickerView:
    async def _picked(pick_interaction: discord.Interaction, value: str) -> None:
        if not await _require_manager(pick_interaction):
            return
        await _defer(pick_interaction)
        key = "" if value == "default" else str(value)
        current = await _load_settings(pick_interaction.guild.id)
        updated = replace(current, rank_card_color=key)
        if not await _save_settings(pick_interaction.guild.id, updated):
            return await _reply(pick_interaction, "Couldn't save that colour. Try again.")
        await _reply(
            pick_interaction,
            f"✅ Rank cards in this server now use the **{rank_card_color_label(updated)}** accent. "
            "Use My Rank Card on the levels panel to see it.",
        )

    choices = [make_choice("Default (today's look)", "default", description="No accent change")]
    for key, (label, hex_value) in RANK_CARD_COLORS.items():
        choices.append(make_choice(label, key, description=hex_value))
    return DankPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_picked,
        custom_id="dank:leveling:rank_card_color",
        placeholder="Pick the rank card colour…",
        title="Rank Card Colour",
        timeout=300,
    )


def _names_for_ids(guild: discord.Guild, ids: Any, *, kind: str) -> str:
    names = []
    for item_id in sorted(int(i) for i in ids or ()):
        if kind == "channel":
            obj = guild.get_channel(item_id)
            names.append(obj.mention if obj else f"a deleted channel ({item_id})")
        else:
            obj = guild.get_role(item_id)
            names.append(obj.mention if obj else f"a deleted role ({item_id})")
    return ", ".join(names) if names else "none"


# ---------------------------------------------------------------------------
# No-XP list pickers (add via entity picker, remove via the framework
# multi-picker — raw Select subclasses are banned by the construction gates)
# ---------------------------------------------------------------------------

def _remove_noxp_picker(interaction: discord.Interaction, *, kind: str, ids: Any) -> DankMultiPickerView:
    guild = interaction.guild
    choices = []
    for item_id in sorted(int(i) for i in ids or ())[:25]:
        obj = guild.get_channel(item_id) if kind == "channel" else guild.get_role(item_id)
        name = str(getattr(obj, "name", "") or f"ID {item_id}")
        choices.append(make_choice(name, str(item_id)))

    async def _on_pick(pick_interaction: discord.Interaction, values: list[str]) -> None:
        if not await _require_manager(pick_interaction):
            return
        picked = {int(v) for v in values if str(v).isdigit()}
        if not picked:
            return await _reply(pick_interaction, "Nothing was picked, so nothing changed.")
        await _defer(pick_interaction)
        settings = await _load_settings(pick_interaction.guild.id)
        if kind == "channel":
            updated = replace(settings, no_xp_channel_ids=settings.no_xp_channel_ids - picked)
            label = "channel(s)"
        else:
            updated = replace(settings, no_xp_role_ids=settings.no_xp_role_ids - picked)
            label = "role(s)"
        await _save_and_confirm(pick_interaction, updated, f"✅ Took {len(picked)} {label} off the No-XP list.")

    return DankMultiPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_on_pick,
        custom_id=f"dank:leveling:remove_noxp_{kind}",
        placeholder=f"Pick the {kind}s to take off the No-XP list…",
        title=f"Take {kind}s off the No-XP list",
        min_values=1,
    )


class NoXpChannelsView(_OwnedView):
    def __init__(self, *, owner_id: int, current_ids: Any) -> None:
        super().__init__(owner_id=owner_id)
        self.current_ids = frozenset(int(i) for i in current_ids or ())

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder="Add channels that earn no XP…",
        min_values=1, max_values=10, channel_types=[discord.ChannelType.text], row=0,
    )
    async def add_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        picked = {int(channel.id) for channel in select.values}
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, no_xp_channel_ids=settings.no_xp_channel_ids | picked)
        await _save_and_confirm(interaction, updated, f"✅ Added {len(picked)} channel(s) to the No-XP list. Messages there now earn no XP.")

    @discord.ui.button(label="Take Channels Off the List", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if not settings.no_xp_channel_ids:
            return await _reply(interaction, "The No-XP channel list is already empty.")
        await _reply(
            interaction,
            "Pick the channels to take off the No-XP list. They will earn XP again.",
            view=_remove_noxp_picker(interaction, kind="channel", ids=settings.no_xp_channel_ids),
        )


class NoXpRolesView(_OwnedView):
    def __init__(self, *, owner_id: int, current_ids: Any) -> None:
        super().__init__(owner_id=owner_id)
        self.current_ids = frozenset(int(i) for i in current_ids or ())

    @discord.ui.select(
        cls=discord.ui.RoleSelect, placeholder="Add roles that earn no XP…",
        min_values=1, max_values=10, row=0,
    )
    async def add_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        picked = {int(role.id) for role in select.values}
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, no_xp_role_ids=settings.no_xp_role_ids | picked)
        await _save_and_confirm(interaction, updated, f"✅ Added {len(picked)} role(s) to the No-XP list. Members holding them now earn no XP.")

    @discord.ui.button(label="Take Roles Off the List", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if not settings.no_xp_role_ids:
            return await _reply(interaction, "The No-XP role list is already empty.")
        await _reply(
            interaction,
            "Pick the roles to take off the No-XP list. Members holding them will earn XP again.",
            view=_remove_noxp_picker(interaction, kind="role", ids=settings.no_xp_role_ids),
        )


# ---------------------------------------------------------------------------
# Multipliers
# ---------------------------------------------------------------------------

class _MultiplierModal(discord.ui.Modal):
    value_input = discord.ui.TextInput(
        label="Multiplier (0 to 5, e.g. 2 or 0.5)", placeholder="2",
        min_length=1, max_length=6, required=True,
    )

    def __init__(self, *, kind: str, target_id: int = 0, target_label: str = "") -> None:
        super().__init__(title=f"Set {kind} multiplier"[:45])
        self.kind = kind
        self.target_id = int(target_id)
        self.target_label = target_label

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        value = _parse_multiplier_input(str(self.value_input.value))
        if value is None:
            return await _reply(interaction, f"That is not a multiplier I can use. Type a number from {MULTIPLIER_MIN:g} to {MULTIPLIER_MAX:g}, like 2 or 0.5.")
        settings = await _load_settings(interaction.guild.id)
        if self.kind == "server-wide":
            updated = replace(settings, global_multiplier=value)
            message = f"✅ Server-wide XP multiplier is now **{_multiplier_text(value)}**."
        elif self.kind == "role":
            mapping = dict(settings.role_multipliers)
            if value == 1.0:
                mapping.pop(self.target_id, None)
                message = f"✅ Cleared the role multiplier for {self.target_label} (back to the normal rules)."
            else:
                mapping[self.target_id] = value
                message = f"✅ Members with {self.target_label} now earn **{_multiplier_text(value)}** XP."
            updated = replace(settings, role_multipliers=mapping)
        else:
            mapping = dict(settings.channel_multipliers)
            if value == 1.0:
                mapping.pop(self.target_id, None)
                message = f"✅ Cleared the channel multiplier for {self.target_label} (back to the normal rules)."
            else:
                mapping[self.target_id] = value
                message = f"✅ Messages in {self.target_label} now earn **{_multiplier_text(value)}** XP."
            updated = replace(settings, channel_multipliers=mapping)
        await _save_and_confirm(interaction, updated, message)


class _MultiplierRolePickView(_OwnedView):
    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Pick the role…", min_values=1, max_values=1, row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        if not await _require_manager(interaction):
            return
        role = select.values[0]
        await interaction.response.send_modal(
            _MultiplierModal(kind="role", target_id=int(role.id), target_label=role.mention),
        )


class _MultiplierChannelPickView(_OwnedView):
    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder="Pick the channel…",
        min_values=1, max_values=1, channel_types=[discord.ChannelType.text], row=0,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        if not await _require_manager(interaction):
            return
        channel = select.values[0]
        await interaction.response.send_modal(
            _MultiplierModal(kind="channel", target_id=int(channel.id), target_label=channel.mention),
        )


class MultipliersView(_OwnedView):
    @discord.ui.button(label="Server-Wide Multiplier", emoji="🌐", style=discord.ButtonStyle.secondary, row=0)
    async def global_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_MultiplierModal(kind="server-wide"))

    @discord.ui.button(label="Role Multiplier", emoji="🎭", style=discord.ButtonStyle.secondary, row=0)
    async def role_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(interaction, "Pick the role to set a multiplier for. Tip: typing 1 clears that role's multiplier.", view=_MultiplierRolePickView(owner_id=interaction.user.id))

    @discord.ui.button(label="Channel Multiplier", emoji="💬", style=discord.ButtonStyle.secondary, row=0)
    async def channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(interaction, "Pick the channel to set a multiplier for. Tip: typing 1 clears that channel's multiplier.", view=_MultiplierChannelPickView(owner_id=interaction.user.id))


# ---------------------------------------------------------------------------
# Double-XP window
# ---------------------------------------------------------------------------

class _DoubleXpModal(discord.ui.Modal, title="Start a Double XP event"):
    multiplier_input = discord.ui.TextInput(
        label="Multiplier while the event runs (0.5 to 5)", placeholder="2",
        min_length=1, max_length=6, required=True,
    )
    hours_input = discord.ui.TextInput(
        label="How many hours from now? (1 to 336)", placeholder="24",
        min_length=1, max_length=4, required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        multiplier = _parse_multiplier_input(str(self.multiplier_input.value))
        try:
            hours = int(str(self.hours_input.value).strip())
        except (TypeError, ValueError):
            hours = 0
        if multiplier is None or multiplier <= 0:
            return await _reply(interaction, "Type a multiplier above 0 and up to 5, like 2.")
        if not 1 <= hours <= 336:
            return await _reply(interaction, "Type a whole number of hours from 1 to 336 (two weeks).")
        now_ts = time.time()
        window = DoubleXpWindow(start_ts=now_ts, end_ts=now_ts + hours * 3600, multiplier=multiplier)
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, double_xp=window)
        await _save_and_confirm(
            interaction, updated,
            f"✅ Double XP is **on now** at **{_multiplier_text(multiplier)}** for the next {_duration_text(hours * 3600)}. It ends on its own.",
        )


class DoubleXpView(_OwnedView):
    @discord.ui.button(label="Start Double XP", emoji="▶️", style=discord.ButtonStyle.success, row=0)
    async def start_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_DoubleXpModal())

    @discord.ui.button(label="End Double XP Now", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def end_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if settings.double_xp is None:
            return await _reply(interaction, "There is no Double XP event to end.")
        updated = replace(settings, double_xp=None)
        await _save_and_confirm(interaction, updated, "✅ The Double XP event is cleared. XP is back to the normal rules.")


# ---------------------------------------------------------------------------
# Level-up announcements
# ---------------------------------------------------------------------------

class _AnnounceMessageModal(discord.ui.Modal, title="Level-up message"):
    message_input = discord.ui.TextInput(
        label="Message ({user} {level} {server})",
        placeholder="🎉 {user} reached Level {level} in {server}!",
        style=discord.TextStyle.paragraph, min_length=1, max_length=500, required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        text = str(self.message_input.value).strip()
        if not text:
            return await _reply(interaction, "The message cannot be empty.")
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, announce_message=text)
        await _save_and_confirm(interaction, updated, f"✅ Level-up message saved: “{text}”")


class _AnnounceChannelPickView(_OwnedView):
    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder="Pick the channel for level-up posts…",
        min_values=1, max_values=1, channel_types=[discord.ChannelType.text], row=0,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        channel = select.values[0]
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, announce_mode="custom", announce_channel_id=int(channel.id))
        await _save_and_confirm(interaction, updated, f"✅ Level-up posts now go to {channel.mention}.")


class AnnounceView(_OwnedView):
    async def _set_mode(self, interaction: discord.Interaction, mode: str, message: str) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, announce_mode=mode)
        await _save_and_confirm(interaction, updated, message)

    @discord.ui.button(label="Post in the Same Channel", emoji="💬", style=discord.ButtonStyle.secondary, row=0)
    async def channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_mode(interaction, "channel", "✅ Level-up posts now appear in the channel where the member was chatting.")

    @discord.ui.button(label="DM the Member", emoji="✉️", style=discord.ButtonStyle.secondary, row=0)
    async def dm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_mode(interaction, "dm", "✅ Level-up messages now go to the member in a DM.")

    @discord.ui.button(label="Pick a Channel", emoji="📣", style=discord.ButtonStyle.secondary, row=1)
    async def custom_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(interaction, "Pick the channel where level-up posts should go.", view=_AnnounceChannelPickView(owner_id=interaction.user.id))

    @discord.ui.button(label="Turn Level-Up Posts Off", emoji="🔕", style=discord.ButtonStyle.secondary, row=1)
    async def off_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_mode(interaction, "off", "✅ Level-up posts are off. Members still earn XP and roles silently.")

    @discord.ui.button(label="Set the Message Words", emoji="✏️", style=discord.ButtonStyle.secondary, row=2)
    async def message_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_AnnounceMessageModal())

    @discord.ui.button(label="Per-Level Messages", emoji="🎯", style=discord.ButtonStyle.secondary, row=2)
    async def per_level_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await open_per_level_announce_panel(interaction)

    @discord.ui.button(label="Message Pack", emoji="🎁", style=discord.ButtonStyle.secondary, row=3)
    async def pack_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await open_announce_pack_panel(interaction)


# ---------------------------------------------------------------------------
# Per-level level-up message overrides (R5). Precedence, honoured by
# render_announce_message: per-level override -> guild custom message
# -> pack/default template.
# ---------------------------------------------------------------------------

def _per_level_announce_text(settings: LevelingSettings) -> str:
    lines = [
        "🎯 **Per-Level Messages** — a message set for one level is used for that "
        "level-up instead of the server's custom message. It can use {user}, {level} and {server}.",
    ]
    if settings.level_announce_messages:
        lines.append("Set so far:")
        for level in sorted(settings.level_announce_messages):
            lines.append(f"• Level {level}: “{settings.level_announce_messages[level]}”")
    else:
        lines.append("None set yet — every level uses the server's message.")
    lines.append(f"A server can set up to {MAX_LEVEL_ANNOUNCE_OVERRIDES} per-level messages.")
    return "\n".join(lines)


async def open_per_level_announce_panel(interaction: discord.Interaction) -> None:
    """Plain opener for the per-level messages view (manager-gated by callers)."""
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(
        interaction, _per_level_announce_text(settings),
        view=PerLevelAnnounceView(owner_id=interaction.user.id),
    )


class _LevelAnnounceModal(discord.ui.Modal, title="Per-level level-up message"):
    level_input = discord.ui.TextInput(
        label="Level (2 to 1000)", placeholder="10",
        min_length=1, max_length=4, required=True,
    )
    message_input = discord.ui.TextInput(
        label="Message for that level ({user} {level} {server})",
        placeholder="🎉 {user} just hit Level {level} in {server}!",
        style=discord.TextStyle.paragraph, min_length=1, max_length=500, required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        try:
            level = int(str(self.level_input.value).strip())
        except (TypeError, ValueError):
            return await _reply(interaction, "Type a whole number for the level, like 10.")
        text = str(self.message_input.value).strip()
        settings = await _load_settings(interaction.guild.id)
        updated_messages, error = set_level_announce_override(
            settings.level_announce_messages, level=level, text=text,
        )
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_LEVEL_ANNOUNCE_OVERRIDES} per-level messages. Clear one before adding another.")
        if error:
            return await _reply(interaction, "That message was not saved. The level must be 2 to 1000 and the message cannot be empty.")
        updated = replace(settings, level_announce_messages=updated_messages)
        await _save_and_confirm(
            interaction, updated,
            f"✅ Level {level} level-ups now say: “{updated_messages[level]}”",
        )


def _per_level_clear_picker(interaction: discord.Interaction, settings: LevelingSettings) -> DankPickerView:
    async def _picked(pick_interaction: discord.Interaction, value: str) -> None:
        if not await _require_manager(pick_interaction):
            return
        await _defer(pick_interaction)
        current = await _load_settings(pick_interaction.guild.id)
        updated_messages, removed = clear_level_announce_override(
            current.level_announce_messages, level=int(value),
        )
        if not removed:
            return await _reply(pick_interaction, "That per-level message is already gone.")
        updated = replace(current, level_announce_messages=updated_messages)
        await _save_and_confirm(
            pick_interaction, updated,
            f"✅ Cleared the Level {value} message. Level {value} level-ups use the server's message again.",
        )

    choices = [
        make_choice(f"Level {level}", str(level), description=str(text)[:100])
        for level, text in sorted((settings.level_announce_messages or {}).items())[:25]
    ]
    return DankPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_picked,
        custom_id="dank:leveling:per_level_clear",
        placeholder="Pick the level whose message to clear…",
        title="Per-Level Messages",
        timeout=300,
    )


class PerLevelAnnounceView(_OwnedView):
    @discord.ui.button(label="Set a Level Message", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def set_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_LevelAnnounceModal())

    @discord.ui.button(label="Clear a Level Message", emoji="↩️", style=discord.ButtonStyle.secondary, row=0)
    async def clear_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if not settings.level_announce_messages:
            return await _reply(interaction, "There are no per-level messages to clear yet.")
        await _reply(
            interaction,
            "Pick the level whose own message should be cleared:",
            view=_per_level_clear_picker(interaction, settings),
        )


# ---------------------------------------------------------------------------
# Level-up message variety packs (R6). Precedence: per-level override
# -> guild custom message -> chosen pack. A guild with no custom
# message gets its pack — nobody has to write anything. The pack is
# drawn shuffle-bag style by the service, so no message repeats
# until every message in the pack has been used.
# ---------------------------------------------------------------------------

def _announce_pack_text(settings: LevelingSettings) -> str:
    lines = [
        "🎁 **Message Pack** — ready-made level-up messages, so nobody has to write their own. "
        "They rotate like a shuffled deck: every message in the pack is used once before any of them can come up again.",
        f"Right now the words come from **{announce_source_text(settings)}**.",
        "Packs:",
    ]
    for key, (label, messages) in ANNOUNCE_PACKS.items():
        marker = " ✅ (this server's pack)" if key == settings.announce_pack else ""
        lines.append(f"• **{label}** — {len(messages)} messages{marker}")
    lines.append(
        "A per-level message still wins for its level, and a custom message "
        "(Set the Message Words) wins over the pack."
    )
    return "\n".join(lines)


async def open_announce_pack_panel(interaction: discord.Interaction) -> None:
    """Plain opener for the message-pack view (manager-gated by callers)."""
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(
        interaction, _announce_pack_text(settings),
        view=AnnouncePackView(owner_id=interaction.user.id),
    )


def _announce_pack_picker(interaction: discord.Interaction, settings: LevelingSettings) -> DankPickerView:
    async def _picked(pick_interaction: discord.Interaction, value: str) -> None:
        if not await _require_manager(pick_interaction):
            return
        await _defer(pick_interaction)
        current = await _load_settings(pick_interaction.guild.id)
        updated, error = with_announce_pack(current, value)
        if error:
            return await _reply(pick_interaction, "That pack is not on the list.")
        if updated == current:
            return await _reply(
                pick_interaction,
                f"This server already uses the **{announce_pack_label(current)}** pack — nothing changed.",
            )
        await _save_and_confirm(
            pick_interaction, updated,
            f"✅ Level-up messages now come from the **{announce_pack_label(updated)}** pack "
            f"({announce_pack_size(updated)} different messages, none repeating until all have been used).",
        )

    choices = [
        make_choice(
            label, key,
            description=f"{len(messages)} messages"
            + (" — this server's pack" if key == settings.announce_pack else ""),
        )
        for key, (label, messages) in ANNOUNCE_PACKS.items()
    ]
    return DankPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_picked,
        custom_id="dank:leveling:announce_pack",
        placeholder="Pick the message pack for this server…",
        title="Message Pack",
        timeout=300,
    )


class AnnouncePackView(_OwnedView):
    @discord.ui.button(label="Choose a Pack", emoji="🎁", style=discord.ButtonStyle.primary, row=0)
    async def choose_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "Pick the pack this server's level-up messages come from:",
            view=_announce_pack_picker(interaction, settings),
        )

    @discord.ui.button(label="Preview a Few", emoji="👀", style=discord.ButtonStyle.secondary, row=0)
    async def preview_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        samples = preview_pack_messages(
            settings, user_mention="@Member", level=10,
            server_name=str(getattr(interaction.guild, "name", "this server")),
        )
        lines = [f"👀 **A few from the {announce_pack_label(settings)} pack:**"]
        lines.extend(f"• {sample}" for sample in samples)
        lines.append("A preview is just a look — it does not use up any messages in the rotation.")
        await _reply(interaction, "\n".join(lines))


# ---------------------------------------------------------------------------
# Staff XP tools: pick a member, then add / remove / set level / reset.
# ---------------------------------------------------------------------------

class _VoiceRateModal(discord.ui.Modal):
    def __init__(self) -> None:
        super().__init__(title="Voice XP per minute")
        self.rate_input = discord.ui.TextInput(
            label="XP per minute in voice (0 to 100; 0 = off)",
            min_length=1, max_length=3, required=True,
        )
        self.add_item(self.rate_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        try:
            value = int(str(self.rate_input.value).strip())
        except (TypeError, ValueError):
            return await _reply(interaction, "Type a whole number, like 5.")
        if not 0 <= value <= 100:
            return await _reply(interaction, "Voice XP can be 0 to 100 XP per minute.")
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, voice_xp_per_minute=value)
        await _save_and_confirm(
            interaction, updated,
            f"✅ Voice XP is now **{value} XP per minute**." if value else "✅ Voice XP is now **off**. Voice time is still counted in Server Analytics.",
        )


class VoiceRewardsView(_OwnedView):
    @discord.ui.button(label="Set Voice XP Rate", emoji="🎙️", style=discord.ButtonStyle.primary, row=0)
    async def rate_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_VoiceRateModal())

    @discord.ui.button(label="Reward Roles: Stack / Replace", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def mode_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, reward_mode="replace" if settings.reward_mode == "stack" else "stack")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _reply(
            interaction,
            "✅ Reward roles now use **Replace** — members keep only their highest reward role. "
            "Roles line up the next time a member's level changes."
            if updated.reward_mode == "replace" else
            "✅ Reward roles now use **Stack** — members keep every reward role they earn.",
        )

    @discord.ui.button(label="Take Rewards Back on Level Drop: On / Off", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def drop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, remove_rewards_on_drop=not settings.remove_rewards_on_drop)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _reply(
            interaction,
            "✅ When a member's level drops below a reward, that role is now **taken back**."
            if updated.remove_rewards_on_drop else
            "✅ Reward roles are now **kept** even if a member's level drops (unless Replace mode is on).",
        )


class AdminMemberPickView(_OwnedView):
    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Pick the member…", min_values=1, max_values=1, row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        if not await _require_manager(interaction):
            return
        user = select.values[0]
        try:
            info = await get_member(interaction.guild.id, int(user.id))
        except LevelingUnavailable:
            return await _reply(interaction, "Leveling storage is not ready yet.")
        current = "no XP yet" if info is None else f"Level **{info['level']}** · {info['xp']} XP"
        await _reply(
            interaction,
            f"🛠️ Managing XP for **{user}** — right now: {current}.\nPick a change below. Every change is written to the mod-log channel.",
            view=MemberXpActionsView(owner_id=interaction.user.id, member_id=int(user.id), member_name=str(user)),
        )

    @discord.ui.button(label="Reset All Server XP", emoji="🗑️", style=discord.ButtonStyle.danger, row=1)
    async def reset_all_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(
            interaction,
            "⚠️ **Reset ALL server XP** — this is for the whole server, not one member. "
            "Nothing happens yet. Press the next button only if you mean to start the reset.",
            view=ServerResetFirstConfirmView(owner_id=interaction.user.id),
        )


# ---------------------------------------------------------------------------
# Whole-server XP reset (R5): two separate confirm presses. The first
# press changes nothing; only the second — which says plainly it
# cannot be undone — runs the reset.
# ---------------------------------------------------------------------------

class ServerResetFirstConfirmView(_OwnedView):
    @discord.ui.button(label="Yes, I Want to Reset Everyone's XP", emoji="⚠️", style=discord.ButtonStyle.danger, row=0)
    async def first_confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        # First press only: nothing has been changed.
        await _reply(
            interaction,
            "⚠️ **Last check.** The next press wipes **every member's XP and levels in this server only**, "
            "back to 0 XP and Level 1. Other servers are not touched. **This cannot be undone.**",
            view=ServerResetFinalConfirmView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Cancel", emoji="↩️", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, "Okay — nothing was changed.")


class ServerResetFinalConfirmView(_OwnedView):
    @discord.ui.button(label="Yes, Wipe All XP — This Cannot Be Undone", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def final_confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _run_server_xp_reset(interaction)

    @discord.ui.button(label="Cancel", emoji="↩️", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, "Okay — nothing was changed.")


async def _run_server_xp_reset(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    try:
        affected_ids = await reset_guild_xp(int(guild.id))
    except LevelingUnavailable:
        return await _reply(interaction, "Leveling storage is not ready yet. Nothing was changed.")
    count = len(affected_ids)
    # Reward-role resync through the ONE existing sync path, at
    # Level 1 (post-reset): replace mode / take-back-on-drop take
    # roles back here; in stack mode with take-back off, members keep
    # their reward roles — the final message says which happened.
    removed_count = 0
    resynced = 0
    try:
        from stoney_verify.leveling_runtime import sync_reward_roles

        settings = await _load_settings(guild.id)
        if settings.rewards or settings.statroles:
            for user_id in affected_ids:
                member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
                if member is None:
                    continue
                _granted, removed = await sync_reward_roles(member, settings, 1)
                resynced += 1
                removed_count += len(removed)
    except Exception:
        removed_count = 0
        resynced = 0
    logged = await _log_admin_xp_action(
        interaction, action="Reset all server XP",
        target_name=f"{guild.name} ({guild.id})",
        details=f"{count} member(s) reset to 0 XP / Level 1 by {interaction.user}",
    )
    if removed_count:
        role_note = f" The role sync took back {removed_count} reward role(s) members no longer qualify for."
    elif resynced:
        role_note = " No reward roles were taken back — under this server's reward settings, members keep the roles they already hold."
    else:
        role_note = " Reward roles follow the server's normal reward settings the next time each member's level is synced."
    message = (
        f"✅ **Server XP reset done.** {count} member(s) in this server were reset to 0 XP and Level 1."
        f"{role_note}"
    )
    if not logged:
        message += "\n⚠️ The reset was done, but I could not post it to the mod-log channel (none is set up, or I cannot post there)."
    await _reply(interaction, message)


class _AdminAmountModal(discord.ui.Modal):
    def __init__(self, *, action: str, member_id: int, member_name: str) -> None:
        titles = {"add": "Add XP", "remove": "Remove XP", "set_level": "Set level"}
        super().__init__(title=titles[action])
        self.action = action
        self.member_id = int(member_id)
        self.member_name = member_name
        label = f"New level (1 to {ADMIN_MAX_SET_LEVEL})" if action == "set_level" else f"XP amount (1 to {ADMIN_XP_MAX_AMOUNT})"
        self.amount_input = discord.ui.TextInput(label=label, min_length=1, max_length=10, required=True)
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        try:
            value = int(str(self.amount_input.value).strip())
        except (TypeError, ValueError):
            return await _reply(interaction, "Type a whole number, like 250.")
        await _run_admin_adjust(interaction, action=self.action, member_id=self.member_id, member_name=self.member_name, value=value)


async def _run_admin_adjust(
    interaction: discord.Interaction, *, action: str, member_id: int, member_name: str, value: int = 0,
) -> None:
    labels = {"add": "Added XP", "remove": "Removed XP", "set_level": "Set level", "reset": "Reset XP"}
    try:
        outcome = await admin_adjust_xp(interaction.guild.id, int(member_id), action=action, value=int(value))
    except LevelingUnavailable:
        return await _reply(interaction, "Leveling storage is not ready yet. Nothing was changed.")
    except ValueError as exc:
        return await _reply(interaction, f"That change was not made: {exc}")
    # Keep reward roles in line with the member's new level (this is
    # the path where levels DROP, so replace mode / remove-on-drop
    # take roles back here).
    role_note = ""
    try:
        member = interaction.guild.get_member(int(member_id)) if interaction.guild is not None else None
        if member is not None:
            from stoney_verify.leveling_runtime import sync_reward_roles

            settings = await _load_settings(interaction.guild.id)
            granted, removed = await sync_reward_roles(member, settings, int(outcome["new_level"]))
            if granted:
                role_note += f" Granted: {', '.join(granted)}."
            if removed:
                role_note += f" Taken back: {', '.join(removed)}."
    except Exception:
        role_note = ""
    details = (
        f"XP {outcome['old_xp']} → {outcome['new_xp']} · "
        f"Level {outcome['old_level']} → {outcome['new_level']}"
    )
    logged = await _log_admin_xp_action(
        interaction, action=labels[action], target_name=f"{member_name} ({member_id})", details=details,
    )
    message = f"✅ {labels[action]} for **{member_name}**: {details}.{role_note}"
    if not logged:
        message += "\n⚠️ The change was made, but I could not post it to the mod-log channel (none is set up, or I cannot post there)."
    await _reply(interaction, message)


class MemberXpActionsView(_OwnedView):
    def __init__(self, *, owner_id: int, member_id: int, member_name: str) -> None:
        super().__init__(owner_id=owner_id)
        self.member_id = int(member_id)
        self.member_name = member_name

    @discord.ui.button(label="Add XP", emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_AdminAmountModal(action="add", member_id=self.member_id, member_name=self.member_name))

    @discord.ui.button(label="Remove XP", emoji="➖", style=discord.ButtonStyle.secondary, row=0)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_AdminAmountModal(action="remove", member_id=self.member_id, member_name=self.member_name))

    @discord.ui.button(label="Set Level", emoji="🎚️", style=discord.ButtonStyle.secondary, row=0)
    async def set_level_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await interaction.response.send_modal(_AdminAmountModal(action="set_level", member_id=self.member_id, member_name=self.member_name))

    @discord.ui.button(label="Reset XP", emoji="🗑️", style=discord.ButtonStyle.danger, row=1)
    async def reset_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _reply(
            interaction,
            f"⚠️ This wipes **{self.member_name}** back to 0 XP and Level 1. This cannot be undone. Are you sure?",
            view=ResetConfirmView(owner_id=interaction.user.id, member_id=self.member_id, member_name=self.member_name),
        )


class ResetConfirmView(_OwnedView):
    def __init__(self, *, owner_id: int, member_id: int, member_name: str) -> None:
        super().__init__(owner_id=owner_id)
        self.member_id = int(member_id)
        self.member_name = member_name

    @discord.ui.button(label="Yes, Reset Their XP", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _run_admin_adjust(interaction, action="reset", member_id=self.member_id, member_name=self.member_name)

    @discord.ui.button(label="Cancel", emoji="↩️", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, "Okay — nothing was changed.")


# ---------------------------------------------------------------------------
# Statroles (R2): automatic roles by level, inside the levels panel.
# Rules live in the same leveling_settings_v1 payload (statroles list)
# and are applied by the one sync_reward_roles path — no new listener,
# no second store. Panel path: /dank home -> Levels & XP -> Statroles.
# ---------------------------------------------------------------------------

def _statroles_embed(guild: discord.Guild, settings: LevelingSettings) -> discord.Embed:
    embed = discord.Embed(
        title="🎖️ Statroles — Automatic Roles by Level",
        description=(
            "A statrole gives a member a role automatically when their level "
            "reaches the rule's level, using the level the bot already tracks. "
            "Roles line up the next time a member's level changes, with the same "
            "Stack / Replace and take-back-on-drop settings as level reward roles.\n"
            f"This server can have up to **{MAX_STATROLES_PER_GUILD} rules**."
        ),
        color=discord.Color.blurple(),
    )
    if settings.statroles:
        value = "\n".join(_statrole_lines(guild, settings))[:1024]
    else:
        value = "None yet. A server manager can add one below — pick a role, then type the level."
    embed.add_field(
        name=f"Rules in this server ({len(settings.statroles)} of {MAX_STATROLES_PER_GUILD} max)",
        value=value,
        inline=False,
    )
    embed.set_footer(
        text="Roles at or above the bot's own top role, and managed roles, can never be given this way — the panel says so when you try."
    )
    return embed


class _StatroleThresholdModal(discord.ui.Modal):
    def __init__(self, *, role_id: int, role_label: str) -> None:
        super().__init__(title="Statrole level")
        self.role_id = int(role_id)
        self.role_label = role_label
        self.level_input = discord.ui.TextInput(
            label=f"Level that earns the role (2 to {MAX_REWARD_LEVEL})",
            placeholder="10", min_length=1, max_length=3, required=True,
        )
        self.add_item(self.level_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _require_manager(interaction):
            return
        guild = interaction.guild
        try:
            level = int(str(self.level_input.value).strip())
        except (TypeError, ValueError):
            return await _reply(interaction, "Type a whole number for the level, like 10.")
        if not 2 <= level <= MAX_REWARD_LEVEL:
            return await _reply(interaction, f"The level must be between 2 and {MAX_REWARD_LEVEL}.")
        role = guild.get_role(self.role_id) if hasattr(guild, "get_role") else None
        blocker = role_grant_blocker(guild, role)
        if blocker is not None:
            return await _reply(interaction, f"That rule was not saved: {blocker}. Pick a lower, regular role instead.")
        settings = await _load_settings(guild.id)
        updated_rules, error = add_statrole_rule(settings.statroles, level=level, role_id=self.role_id)
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_STATROLES_PER_GUILD} statrole rules. Remove one before adding another.")
        if error == "duplicate":
            return await _reply(interaction, f"That rule already exists: Level {level} or above → {self.role_label}.")
        if error:
            return await _reply(interaction, "That rule was not saved. Check the level and role and try again.")
        updated = replace(settings, statroles=updated_rules)
        if not await _save_settings(guild.id, updated):
            return await _reply(interaction, "Couldn't save that rule. Try again.")
        await _reply(
            interaction,
            f"✅ Statrole saved: members at **Level {level}** or above now get {self.role_label}. "
            "Roles line up the next time a member's level changes.",
            embed=_statroles_embed(guild, updated),
        )


class _StatroleRolePickView(_OwnedView):
    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Pick the role for the new statrole…", min_values=1, max_values=1, row=0)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        if not await _require_manager(interaction):
            return
        role = select.values[0]
        blocker = role_grant_blocker(interaction.guild, role)
        if blocker is not None:
            return await _reply(interaction, f"That role can't be a statrole: {blocker}. Pick a lower, regular role instead.")
        await interaction.response.send_modal(
            _StatroleThresholdModal(role_id=int(role.id), role_label=role.mention),
        )


def _statrole_remove_picker(interaction: discord.Interaction, settings: LevelingSettings) -> DankPickerView:
    guild = interaction.guild

    async def _picked(pick_interaction: discord.Interaction, value: str) -> None:
        if not await _require_manager(pick_interaction):
            return
        await _defer(pick_interaction)
        level_text, _, role_text = value.partition("|")
        current = await _load_settings(pick_interaction.guild.id)
        updated_rules, removed = remove_statrole_rule(
            current.statroles, level=int(level_text), role_id=int(role_text),
        )
        if not removed:
            return await _reply(pick_interaction, "That rule is already gone.")
        updated = replace(current, statroles=updated_rules)
        if not await _save_settings(pick_interaction.guild.id, updated):
            return await _reply(pick_interaction, "Couldn't remove that rule. Try again.")
        await _reply(
            pick_interaction,
            f"✅ Statrole removed: Level {level_text} or above no longer gives that role by itself. "
            "Members who already hold the role keep it until their level is synced again.",
            embed=_statroles_embed(pick_interaction.guild, updated),
        )

    choices = []
    for rule in settings.statroles[:25]:
        role = guild.get_role(int(rule.role_id)) if hasattr(guild, "get_role") else None
        name = str(getattr(role, "name", "") or "deleted role")
        choices.append(make_choice(
            f"Level {int(rule.level)}+ → {name}"[:100],
            f"{int(rule.level)}|{int(rule.role_id)}",
            description="Pick to remove this rule",
        ))
    return DankPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_picked,
        custom_id="dank:leveling:statroles:remove",
        placeholder="Pick the statrole rule to remove…",
        title="Statroles",
        timeout=300,
    )


class StatrolesPanelView(_OwnedView):
    @discord.ui.button(label="Add a Rule", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if len(settings.statroles) >= MAX_STATROLES_PER_GUILD:
            return await _reply(interaction, f"This server already has the maximum of {MAX_STATROLES_PER_GUILD} statrole rules. Remove one before adding another.")
        await _reply(
            interaction,
            "Pick the role for the new statrole. Next you will type the level that earns it.",
            view=_StatroleRolePickView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Remove a Rule", emoji="➖", style=discord.ButtonStyle.secondary, row=0)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require_manager(interaction):
            return
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        if not settings.statroles:
            return await _reply(interaction, "There are no statrole rules to remove yet.")
        await _reply(
            interaction,
            "Pick the statrole rule to remove:",
            view=_statrole_remove_picker(interaction, settings),
        )

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _defer(interaction)
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_statroles_embed(interaction.guild, settings))


async def open_statroles_panel(interaction: discord.Interaction) -> None:
    """Plain statroles opener — called by the levels panel's Statroles
    button (the real route -> opener chain), never a Command object."""
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(
        interaction, None,
        embed=_statroles_embed(interaction.guild, settings),
        view=StatrolesPanelView(owner_id=interaction.user.id),
    )


# ---------------------------------------------------------------------------
# Panel opener + slash commands
# ---------------------------------------------------------------------------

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
    if not await _save_settings(interaction.guild.id, replace(settings, rewards=rewards)):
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
    if not await _save_settings(interaction.guild.id, replace(settings, rewards=rewards)):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, f"✅ Removed the Level {int(level)} reward.")


def register_public_leveling(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_leveling_runtime(bot)
    from stoney_verify.voice_activity_runtime import install_voice_activity_runtime

    install_voice_activity_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(levels_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = [
    "levels_group", "open_announce_pack_panel", "open_levels_panel",
    "open_per_level_announce_panel", "open_statroles_panel",
    "register_public_leveling",
]
