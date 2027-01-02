from __future__ import annotations

"""Automations panel (second-wave Slice 4) — reached from /dank home /
search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_automations_panel` (the same shape
custom commands used in G10).

Panel path (depth <= 3 from /dank home): Home -> Automations ->
Add a Rule (one short form) / Remove (house picker) / On-Off.

What a rule is, in plain words: WHEN something happens (a message
contains a word or phrase, a member joins or leaves, someone reacts
with an emoji, a member levels up, or every N minutes on a schedule)
the bot DOES up to three things (sends a message, gives or takes a
role, gives coins, gives XP). Rules can be limited to one channel or
to members holding a role, and every rule waits out its cooldown
between fires for the same member, so a rule can never spam or loop —
and the bot never acts on its own messages or other bots.

This panel's form covers the everyday rules: a message and/or a role
grant. Coin and XP grants, channel/role limits and per-rule
cooldowns ride the same rule shape through the server dashboard's
queue actions (automations_add_rule), and every rule — however it
was created — is listed here in plain words. Editing is remove +
re-add; the panel says so.

Schedule rules created here post in the channel this panel was
opened in. Join/leave messages post in the server's system channel
unless the rule names a channel. Settings live in the canonical
guild config under ``automations_v1`` — one source of truth. Only
server managers can add, remove or switch rules off.
"""

from typing import Any

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.automations_runtime import install_automations_runtime
from stoney_verify.automations_service import (
    DEFAULT_COOLDOWN_SECONDS,
    MAX_RULES_PER_GUILD,
    SETTINGS_KEY,
    AutomationsSettings,
    add_rule,
    describe_rule,
    remove_rule,
    rule_from_payload,
    settings_from_config,
    settings_payload,
    with_master_switch,
)
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.ui.picker import DankPickerView, make_choice

_REGISTERED = False

_TRIGGER_CODES = {
    "keyword": "message_keyword",
    "message": "message_keyword",
    "join": "member_join",
    "leave": "member_leave",
    "reaction": "reaction_add",
    "schedule": "schedule",
    "level": "level_up",
    "levelup": "level_up",
    "level up": "level_up",
}


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> AutomationsSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: AutomationsSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _panel_embed(guild: discord.Guild, settings: AutomationsSettings) -> discord.Embed:
    state = "ON" if settings.enabled else "OFF — no rule will fire"
    embed = discord.Embed(
        title="⚙️ Automations",
        description=(
            "Rules that react when something happens: a message containing a "
            "word or phrase, a member joining or leaving, a reaction, a level "
            "up, or a schedule. Each rule can send a message, give or take a "
            "role, give coins, or give XP — with an optional channel or "
            f"must-hold-a-role limit, and a {DEFAULT_COOLDOWN_SECONDS}-second "
            "wait between fires for the same member so nothing can spam or "
            "loop. The bot never acts on its own messages or other bots, and "
            "saved messages can never ping anyone.\n\n"
            f"**Automations are {state}.** To change a rule, remove it and "
            "add it again."
        ),
        color=discord.Color.blurple(),
    )
    if not settings.rules:
        value = "None yet. A server manager can add one below — you need a name, what sets it off, and at least a message or a role to give."
    else:
        value = "\n".join(
            f"**{rule.name}** — {describe_rule(rule)} (fired {rule.count} time(s){'' if rule.enabled else ', OFF'})"
            for rule in settings.rules
        )
    embed.add_field(
        name=f"Rules in this server ({len(settings.rules)} of {MAX_RULES_PER_GUILD} max)",
        value=value[:1024],
        inline=False,
    )
    embed.set_footer(text="Only server managers can add, remove or switch automations. Schedule rules made here post in the channel this panel was opened in; join/leave messages post in the system channel unless the rule names a channel.")
    return embed


class AddRuleModal(discord.ui.Modal, title="Add an automation rule"):
    name = discord.ui.TextInput(label="Rule name", max_length=40, required=True, placeholder="e.g. Welcome boost")
    trigger = discord.ui.TextInput(
        label="What sets it off: keyword / join / leave / reaction / schedule / level",
        max_length=20,
        required=True,
        placeholder="keyword",
    )
    detail = discord.ui.TextInput(
        label="Detail: the word or phrase, the emoji, or minutes between schedule posts",
        max_length=100,
        required=False,
        placeholder="Blank for join / leave / level",
    )
    text = discord.ui.TextInput(
        label="Message to send (optional; fill-ins {user} {server} {count})",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=False,
    )
    role_id = discord.ui.TextInput(
        label="Role ID to give when it fires (optional)",
        max_length=20,
        required=False,
        placeholder="Blank = no role",
    )

    def __init__(self, *, owner_id: int, panel_channel_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.panel_channel_id = int(panel_channel_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add automation rules.")
        code = str(self.trigger.value or "").strip().lower()
        trigger_type = _TRIGGER_CODES.get(code)
        if trigger_type is None:
            return await _reply(interaction, "That trigger won't work. Use one word: keyword, join, leave, reaction, schedule or level.")
        detail = str(self.detail.value or "").strip()
        trigger: dict[str, Any] = {"type": trigger_type}
        if trigger_type == "message_keyword":
            trigger["keyword"] = detail
        elif trigger_type == "reaction_add":
            trigger["emoji"] = detail
        elif trigger_type == "schedule":
            try:
                trigger["interval_minutes"] = int(detail)
            except (TypeError, ValueError):
                return await _reply(interaction, "For a schedule rule, the detail is the number of minutes between posts (15 to 10080).")
        actions: list[dict[str, Any]] = []
        text = str(self.text.value or "").strip()
        if text:
            action: dict[str, Any] = {"type": "send_message", "text": text}
            if trigger_type == "schedule" and self.panel_channel_id:
                action["channel_id"] = self.panel_channel_id
            actions.append(action)
        role_raw = str(self.role_id.value or "").strip()
        if role_raw:
            try:
                role_id = int(role_raw)
            except (TypeError, ValueError):
                return await _reply(interaction, "That role ID won't work — paste the role's number ID, or leave it blank.")
            actions.append({"type": "add_role", "role_id": role_id})
        settings = await _load_settings(interaction.guild.id)
        rule, problem = rule_from_payload(
            {"name": str(self.name.value or ""), "trigger": trigger, "actions": actions},
            [existing.id for existing in settings.rules],
        )
        if rule is None:
            return await _reply(interaction, problem)
        updated, error = add_rule(settings, rule)
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_RULES_PER_GUILD} rules. Remove one before adding another.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that rule. Try again.")
        await _reply(
            interaction,
            f"✅ Rule saved: **{rule.name}** — {describe_rule(rule)}.",
            embed=_panel_embed(interaction.guild, updated),
        )


def _remove_rule_view(*, owner_id: int, guild: discord.Guild, settings: AutomationsSettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove automation rules.")
        current = await _load_settings(interaction.guild.id)
        updated, removed = remove_rule(current, value)
        if not removed:
            return await _reply(interaction, "That rule is already gone.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't remove that rule. Try again.")
        await _reply(
            interaction,
            "✅ Rule removed.",
            embed=_panel_embed(interaction.guild, updated),
        )

    choices = [
        make_choice(rule.name[:100], rule.id, description=describe_rule(rule)[:100], emoji=None)
        for rule in settings.rules[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:automations:pick:remove_rule",
        placeholder="Pick a rule to remove…",
        title="Automations",
        timeout=300,
    )


class AutomationsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int, panel_channel_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.panel_channel_id = int(panel_channel_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Add a Rule", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_rule_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add automation rules.")
        await interaction.response.send_modal(AddRuleModal(owner_id=self.owner_id, panel_channel_id=self.panel_channel_id))

    @discord.ui.button(label="Remove a Rule", emoji="➖", style=discord.ButtonStyle.secondary, row=0)
    async def remove_rule_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove automation rules.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.rules:
            return await _reply(interaction, "There are no rules to remove yet.")
        await _reply(interaction, "Pick the rule to remove:", view=_remove_rule_view(owner_id=self.owner_id, guild=interaction.guild, settings=settings))

    @discord.ui.button(label="Turn On/Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can switch automations.")
        settings = await _load_settings(interaction.guild.id)
        updated = with_master_switch(settings, not settings.enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't switch automations. Try again.")
        await _reply(
            interaction,
            f"✅ Automations are now {'ON' if updated.enabled else 'OFF'}.",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


async def open_automations_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    channel_id = int(getattr(interaction.channel, "id", 0) or 0)
    await _reply(
        interaction,
        None,
        embed=_panel_embed(interaction.guild, settings),
        view=AutomationsPanelView(owner_id=interaction.user.id, panel_channel_id=channel_id),
    )


def register_public_automations(bot: Any, tree: Any) -> None:
    """Install the automations runtime. No slash group is attached:
    the panel is reached through the navigation registry route only,
    keeping the /dank contract at 24 of 25 children."""
    global _REGISTERED
    install_automations_runtime(bot)
    _REGISTERED = True


__all__ = ["open_automations_panel", "register_public_automations"]
