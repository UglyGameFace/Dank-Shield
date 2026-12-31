from __future__ import annotations

"""Custom Commands panel (G10) — reached from /dank home / search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_custom_commands_panel` (the same shape
reaction roles used in PR #1024).

Panel path (depth <= 3 from /dank home): Home -> Custom Commands ->
Add a Command / Add an Auto-Reply (short forms) / Remove (house
picker). Editing is remove + re-add — the list says so in plain words.

What members get:

* **Custom commands** — staff save a name and a fixed reply. A member
  posting ``!name`` (on its own, or followed by extra words) gets the
  reply. Each command has its own cooldown per member (10 seconds
  unless staff set another) so it can't be spammed.
* **Auto-replies (autoresponders)** — staff save a word or phrase and
  a fixed reply. Any member message containing the phrase gets the
  reply, at most once per channel per cooldown (60 seconds unless
  staff set another), so it can never spam or loop. The bot never
  answers itself or other bots, and a message that fires a command
  never also fires an auto-reply.

Replies are plain text with three fill-ins: ``{user}`` (the member's
display name — plain text, never a ping), ``{server}`` (the server
name) and ``{count}`` (how many times that item has been used in this
server). Any other ``{...}`` fill-in is refused when saving. Saved
replies can NEVER ping: @everyone, @here, role and member mentions
typed into a reply are defused, and every reply is sent with all
mentions off.

Caps, stated in the panel: up to 25 commands and 25 auto-replies per
server. Settings live in the canonical guild config under
``custom_commands_v1`` — one source of truth. Only server managers
can add or remove; anyone the home route lets through can view.
"""

from typing import Any

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.custom_commands_runtime import install_custom_commands_runtime
from stoney_verify.custom_commands_service import (
    DEFAULT_COMMAND_COOLDOWN_SECONDS,
    DEFAULT_RESPONDER_COOLDOWN_SECONDS,
    MAX_COMMANDS_PER_GUILD,
    MAX_RESPONDERS_PER_GUILD,
    SETTINGS_KEY,
    AutoResponder,
    CustomCommand,
    CustomCommandsSettings,
    add_command,
    add_responder,
    clean_cooldown,
    clean_keyword,
    clean_name,
    clean_text,
    name_error,
    remove_command,
    remove_responder,
    settings_from_config,
    settings_payload,
    unknown_variables,
)
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.ui.picker import DankPickerView, make_choice

_REGISTERED = False


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> CustomCommandsSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: CustomCommandsSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _variables_error(text: str) -> str:
    unknown = unknown_variables(text)
    if not unknown:
        return ""
    listed = ", ".join("{" + name + "}" for name in unknown)
    return (
        f"That reply uses {listed}, which isn't a fill-in Dank Shield knows. "
        "The only fill-ins are {user}, {server} and {count} — fix the reply and try again."
    )


def _panel_embed(guild: discord.Guild, settings: CustomCommandsSettings) -> discord.Embed:
    embed = discord.Embed(
        title="💬 Custom Commands",
        description=(
            "Staff save fixed replies that members trigger by chatting.\n\n"
            "**Commands:** post `!name` and the bot replies with the saved text.\n"
            "**Auto-replies:** when a member's message contains a saved word or "
            "phrase, the bot replies with the saved text (at most once per "
            "channel per cooldown, so it can never spam or loop).\n\n"
            "Replies can use {user} (the member's display name — plain text, "
            "never a ping), {server} (this server's name) and {count} (how "
            "many times that item has been used here). Saved replies can "
            "never ping @everyone, @here, roles or members — mentions typed "
            "into a reply are switched off. To change an item, remove it and "
            "add it again."
        ),
        color=discord.Color.blurple(),
    )
    if not settings.commands:
        commands_value = "None yet. A server manager can add one below — you need a name and the reply text."
    else:
        commands_value = "\n".join(
            f"`!{c.name}` — used {c.count} time(s), {c.cooldown_seconds}s cooldown — {c.text[:80]}"
            for c in settings.commands
        )
    embed.add_field(
        name=f"Commands in this server ({len(settings.commands)} of {MAX_COMMANDS_PER_GUILD} max)",
        value=commands_value[:1024],
        inline=False,
    )
    if not settings.responders:
        responders_value = "None yet. A server manager can add one below — you need a word or phrase and the reply text."
    else:
        responders_value = "\n".join(
            f"“{r.keyword}” — used {r.count} time(s), {r.cooldown_seconds}s per-channel cooldown — {r.text[:80]}"
            for r in settings.responders
        )
    embed.add_field(
        name=f"Auto-replies in this server ({len(settings.responders)} of {MAX_RESPONDERS_PER_GUILD} max)",
        value=responders_value[:1024],
        inline=False,
    )
    embed.set_footer(text="Only server managers can add or remove. The bot never answers itself or other bots.")
    return embed


class AddCommandModal(discord.ui.Modal, title="Add a custom command"):
    name = discord.ui.TextInput(label="Command name (members post !name)", max_length=32, required=True, placeholder="e.g. rules")
    text = discord.ui.TextInput(
        label="Reply text (fill-ins: {user} {server} {count})",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )
    cooldown = discord.ui.TextInput(
        label="Cooldown seconds per member (blank = 10)",
        max_length=5,
        required=False,
        placeholder="10",
    )

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add custom commands.")
        name = clean_name(str(self.name.value))
        problem = name_error(str(self.name.value))
        if problem:
            return await _reply(interaction, problem)
        text = clean_text(str(self.text.value))
        if not text:
            return await _reply(interaction, "Add the reply text first.")
        problem = _variables_error(text)
        if problem:
            return await _reply(interaction, problem)
        cooldown = clean_cooldown(str(self.cooldown.value), DEFAULT_COMMAND_COOLDOWN_SECONDS)
        settings = await _load_settings(interaction.guild.id)
        updated, error = add_command(settings, CustomCommand(name=name, text=text, cooldown_seconds=cooldown))
        if error == "duplicate":
            return await _reply(interaction, f"There is already a command called `!{name}`. Remove it first if you want to change its reply.")
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_COMMANDS_PER_GUILD} commands. Remove one before adding another.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that command. Try again.")
        await _reply(
            interaction,
            f"✅ Command saved: posting `!{name}` now replies with your text.",
            embed=_panel_embed(interaction.guild, updated),
        )


class AddResponderModal(discord.ui.Modal, title="Add an auto-reply"):
    keyword = discord.ui.TextInput(label="Word or phrase to watch for", max_length=100, required=True, placeholder="e.g. invite link")
    text = discord.ui.TextInput(
        label="Reply text (fill-ins: {user} {server} {count})",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )
    cooldown = discord.ui.TextInput(
        label="Cooldown seconds per channel (blank = 60)",
        max_length=5,
        required=False,
        placeholder="60",
    )

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add auto-replies.")
        keyword = clean_keyword(str(self.keyword.value))
        if not keyword:
            return await _reply(interaction, "Add the word or phrase to watch for first.")
        text = clean_text(str(self.text.value))
        if not text:
            return await _reply(interaction, "Add the reply text first.")
        problem = _variables_error(text)
        if problem:
            return await _reply(interaction, problem)
        cooldown = clean_cooldown(str(self.cooldown.value), DEFAULT_RESPONDER_COOLDOWN_SECONDS)
        settings = await _load_settings(interaction.guild.id)
        updated, error = add_responder(settings, AutoResponder(keyword=keyword, text=text, cooldown_seconds=cooldown))
        if error == "duplicate":
            return await _reply(interaction, f"There is already an auto-reply for “{keyword}”. Remove it first if you want to change its reply.")
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_RESPONDERS_PER_GUILD} auto-replies. Remove one before adding another.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that auto-reply. Try again.")
        await _reply(
            interaction,
            f"✅ Auto-reply saved: messages containing “{keyword}” now get your reply (at most once per {cooldown}s in each channel).",
            embed=_panel_embed(interaction.guild, updated),
        )


def _remove_command_view(*, owner_id: int, guild: discord.Guild, settings: CustomCommandsSettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove custom commands.")
        current = await _load_settings(interaction.guild.id)
        updated, removed = remove_command(current, value)
        if not removed:
            return await _reply(interaction, "That command is already gone.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't remove that command. Try again.")
        await _reply(
            interaction,
            f"✅ Command removed: `!{clean_name(value)}` no longer replies.",
            embed=_panel_embed(interaction.guild, updated),
        )

    choices = [
        make_choice(f"!{c.name}"[:100], c.name, description=f"Used {c.count} time(s)", emoji=None)
        for c in settings.commands[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:custom_commands:pick:remove_command",
        placeholder="Pick a command to remove…",
        title="Custom Commands",
        timeout=300,
    )


def _remove_responder_view(*, owner_id: int, guild: discord.Guild, settings: CustomCommandsSettings) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove auto-replies.")
        current = await _load_settings(interaction.guild.id)
        updated, removed = remove_responder(current, value)
        if not removed:
            return await _reply(interaction, "That auto-reply is already gone.")
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't remove that auto-reply. Try again.")
        await _reply(
            interaction,
            f"✅ Auto-reply removed: “{value}” no longer triggers a reply.",
            embed=_panel_embed(interaction.guild, updated),
        )

    choices = [
        make_choice(r.keyword[:100], r.keyword, description=f"Used {r.count} time(s)", emoji=None)
        for r in settings.responders[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:custom_commands:pick:remove_responder",
        placeholder="Pick an auto-reply to remove…",
        title="Custom Commands",
        timeout=300,
    )


class CustomCommandsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Add a Command", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_command_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add custom commands.")
        await interaction.response.send_modal(AddCommandModal(owner_id=self.owner_id))

    @discord.ui.button(label="Add an Auto-Reply", emoji="💬", style=discord.ButtonStyle.primary, row=0)
    async def add_responder_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add auto-replies.")
        await interaction.response.send_modal(AddResponderModal(owner_id=self.owner_id))

    @discord.ui.button(label="Remove a Command", emoji="➖", style=discord.ButtonStyle.secondary, row=1)
    async def remove_command_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove custom commands.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.commands:
            return await _reply(interaction, "There are no commands to remove yet.")
        await _reply(interaction, "Pick the command to remove:", view=_remove_command_view(owner_id=self.owner_id, guild=interaction.guild, settings=settings))

    @discord.ui.button(label="Remove an Auto-Reply", emoji="➖", style=discord.ButtonStyle.secondary, row=1)
    async def remove_responder_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove auto-replies.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.responders:
            return await _reply(interaction, "There are no auto-replies to remove yet.")
        await _reply(interaction, "Pick the auto-reply to remove:", view=_remove_responder_view(owner_id=self.owner_id, guild=interaction.guild, settings=settings))

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


async def open_custom_commands_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings), view=CustomCommandsPanelView(owner_id=interaction.user.id))


def register_public_custom_commands(bot: Any, tree: Any) -> None:
    """Install the on_message runtime. No slash group is attached:
    the panel is reached through the navigation registry route only,
    keeping the /dank contract at 24 of 25 children."""
    global _REGISTERED
    install_custom_commands_runtime(bot)
    _REGISTERED = True


__all__ = ["open_custom_commands_panel", "register_public_custom_commands"]
