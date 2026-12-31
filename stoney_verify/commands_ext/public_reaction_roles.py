from __future__ import annotations

"""Reaction Roles panel (G9) — reached from /dank home / search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_reaction_roles_panel` (the same shape
starboard/giveaways visibility used in PR #1023).

Panel path (depth <= 3 from /dank home): Home -> Reaction Roles ->
Add a Binding (short form) / Remove a Binding (house picker).

Plain words throughout. A binding ties one emoji on one chosen
message to one role: adding that reaction grants the role, removing
it takes the role away. Roles the bot can never touch (managed roles,
or roles at/above the bot's own top role) are refused at add time
with the reason said plainly, and skipped silently at reaction time.
Bindings live in the canonical guild config under
``reaction_roles_v1`` — one source of truth, capped at
``MAX_BINDINGS_PER_GUILD`` per server.
"""

from typing import Any

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.reaction_roles_runtime import install_reaction_roles_runtime
from stoney_verify.reaction_roles_service import (
    MAX_BINDINGS_PER_GUILD,
    SETTINGS_KEY,
    ReactionRoleBinding,
    add_binding,
    bindings_from_config,
    bindings_payload,
    clean_emoji,
    emoji_key,
    hierarchy_block_reason,
    parse_message_ref,
    parse_role_id,
    remove_binding,
)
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


async def _load_bindings(guild_id: int) -> list[ReactionRoleBinding]:
    return bindings_from_config(await get_guild_config(int(guild_id)))


async def _save_bindings(guild_id: int, bindings: list[ReactionRoleBinding]) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: bindings_payload(bindings)})
        return await _load_bindings(guild_id) == list(bindings)
    except Exception:
        return False


def _role_label(guild: discord.Guild, role_id: int) -> str:
    role = guild.get_role(int(role_id)) if hasattr(guild, "get_role") else None
    if role is None:
        return f"a deleted role (`{int(role_id)}`) — this binding does nothing until the role exists again"
    return role.mention


def _panel_embed(guild: discord.Guild, bindings: list[ReactionRoleBinding]) -> discord.Embed:
    embed = discord.Embed(
        title="🎭 Reaction Roles",
        description=(
            "Pick a message, an emoji, and a role. When a member adds that "
            "reaction to that message, they get the role; when they remove "
            "the reaction, the role is taken away.\n\n"
            "**One choice per message (unique):** on a message marked unique, "
            "reacting for one role removes the member's other roles from that "
            "same message — good for pick-one posts like colours.\n"
            "**Lock role:** a message can require a role first — members "
            "without it get nothing from that message's reactions."
        ),
        color=discord.Color.blurple(),
    )
    if not bindings:
        embed.add_field(
            name="Bindings in this server",
            value="None yet. A server manager can add one below — you need a message link, an emoji, and a role.",
            inline=False,
        )
    else:
        by_message: dict[int, list[ReactionRoleBinding]] = {}
        for binding in bindings:
            by_message.setdefault(int(binding.message_id), []).append(binding)
        blocks: list[str] = []
        for message_id, group in by_message.items():
            first = group[0]
            header = f"**Message `{message_id}`**"
            if first.unique:
                header += " · one choice only"
            if first.lock_role_id:
                header += f" · needs {_role_label(guild, int(first.lock_role_id))} first"
            lines = [header]
            for binding in group:
                lines.append(f"{binding.emoji} → {_role_label(guild, int(binding.role_id))}")
            blocks.append("\n".join(lines))
        embed.add_field(
            name=f"Bindings in this server ({len(bindings)} of {MAX_BINDINGS_PER_GUILD} max)",
            value="\n\n".join(blocks)[:1024],
            inline=False,
        )
    embed.set_footer(
        text="Roles at or above the bot's own top role, and managed roles, can never be given this way — the panel says so when you try."
    )
    return embed


class AddBindingModal(discord.ui.Modal, title="Add a reaction role binding"):
    message_ref = discord.ui.TextInput(
        label="Message link (or message ID)",
        max_length=200,
        required=True,
        placeholder="Right-click a message → Copy Link, then paste it here",
    )
    emoji = discord.ui.TextInput(label="Emoji (e.g. ✅ or a custom emoji)", max_length=64, required=True)
    role_id = discord.ui.TextInput(label="Role ID to give", max_length=25, required=True, placeholder="The role's numbers only")
    lock_role_id = discord.ui.TextInput(
        label="Lock role ID (optional — must already hold it)",
        max_length=25,
        required=False,
        placeholder="Leave blank if anyone can use it",
    )
    unique = discord.ui.TextInput(
        label="One choice only on this message? Type YES",
        max_length=5,
        required=False,
        placeholder="Blank = members can hold several",
    )

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add reaction role bindings.")
        guild = interaction.guild
        message_id, channel_id = parse_message_ref(str(self.message_ref.value))
        if not message_id:
            return await _reply(interaction, "That message link didn't parse. Right-click the message, choose Copy Link, and paste the whole link — or paste just the message ID.")
        emoji = clean_emoji(str(self.emoji.value))
        if not emoji:
            return await _reply(interaction, "Add an emoji first.")
        role_id = parse_role_id(str(self.role_id.value))
        if role_id is None or not role_id:
            return await _reply(interaction, "That role ID didn't parse. Paste the role's numbers only.")
        role = guild.get_role(int(role_id))
        if role is None:
            return await _reply(interaction, "That role isn't in this server. Check the ID and try again.")
        me = getattr(guild, "me", None)
        top = getattr(me, "top_role", None) if me is not None else None
        if top is not None:
            block = hierarchy_block_reason(
                role_managed=bool(getattr(role, "managed", False)),
                role_position=int(getattr(role, "position", 0) or 0),
                bot_top_position=int(getattr(top, "position", 0) or 0),
            )
            if block == "managed":
                return await _reply(interaction, f"{role.mention} is a managed role (it belongs to a bot or integration), so Dank Shield can never give or remove it. Pick a regular role instead.")
            if block == "hierarchy":
                return await _reply(interaction, f"{role.mention} sits at or above Dank Shield's own top role, so Dank Shield can't give or remove it. Move Dank Shield's role higher in Server Settings → Roles, or pick a lower role.")
        lock_role_id = parse_role_id(str(self.lock_role_id.value))
        if lock_role_id is None:
            return await _reply(interaction, "That lock role ID didn't parse. Paste the role's numbers only, or leave it blank.")
        if lock_role_id and guild.get_role(int(lock_role_id)) is None:
            return await _reply(interaction, "That lock role isn't in this server. Check the ID and try again.")
        unique = str(self.unique.value or "").strip().lower() in {"yes", "y", "true", "on", "unique"}
        bindings = await _load_bindings(guild.id)
        new = ReactionRoleBinding(
            message_id=int(message_id),
            channel_id=int(channel_id),
            emoji=emoji,
            role_id=int(role_id),
            unique=unique,
            lock_role_id=int(lock_role_id or 0),
        )
        updated, error = add_binding(bindings, new)
        if error == "cap":
            return await _reply(interaction, f"This server already has the maximum of {MAX_BINDINGS_PER_GUILD} bindings. Remove one before adding another.")
        if not await _save_bindings(guild.id, updated):
            return await _reply(interaction, "Couldn't save that binding. Try again.")
        note = ""
        if channel_id:
            channel = guild.get_channel(int(channel_id))
            if channel is not None and hasattr(channel, "fetch_message"):
                try:
                    message = await channel.fetch_message(int(message_id))
                    await message.add_reaction(emoji)
                except Exception:
                    note = " I couldn't put the reaction on the message myself — add it once by hand and members can tap it from there."
        await _reply(
            interaction,
            f"✅ Binding saved: reacting {emoji} on that message now gives {role.mention}.{note}",
            embed=_panel_embed(guild, updated),
        )


def _binding_pick_view(*, owner_id: int, guild: discord.Guild, bindings: list[ReactionRoleBinding]) -> DankPickerView:
    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove reaction role bindings.")
        message_id_text, _, key = value.partition("|")
        current = await _load_bindings(interaction.guild.id)
        target = next(
            (b for b in current if int(b.message_id) == int(message_id_text) and emoji_key(b.emoji) == key),
            None,
        )
        if target is None:
            return await _reply(interaction, "That binding is already gone.")
        updated, removed = remove_binding(current, int(target.message_id), target.emoji)
        if not removed or not await _save_bindings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't remove that binding. Try again.")
        await _reply(
            interaction,
            f"✅ Binding removed: {target.emoji} on message `{target.message_id}` no longer changes roles.",
            embed=_panel_embed(interaction.guild, updated),
        )

    choices = []
    for binding in bindings[:25]:
        role = guild.get_role(int(binding.role_id)) if hasattr(guild, "get_role") else None
        choices.append(
            make_choice(
                f"{binding.emoji} → {getattr(role, 'name', 'deleted role')}"[:100],
                f"{int(binding.message_id)}|{emoji_key(binding.emoji)}",
                description=f"Message {int(binding.message_id)}",
                emoji=None,
            )
        )
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id="dank:reaction_roles:pick:remove",
        placeholder="Pick a binding to remove…",
        title="Reaction Roles",
        timeout=300,
    )


class ReactionRolesPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Add a Binding", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add reaction role bindings.")
        await interaction.response.send_modal(AddBindingModal(owner_id=self.owner_id))

    @discord.ui.button(label="Remove a Binding", emoji="➖", style=discord.ButtonStyle.secondary, row=0)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can remove reaction role bindings.")
        bindings = await _load_bindings(interaction.guild.id)
        if not bindings:
            return await _reply(interaction, "There are no bindings to remove yet.")
        await _reply(interaction, "Pick the binding to remove:", view=_binding_pick_view(owner_id=self.owner_id, guild=interaction.guild, bindings=bindings))

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        bindings = await _load_bindings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, bindings))


async def open_reaction_roles_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    bindings = await _load_bindings(interaction.guild.id)
    await _reply(interaction, None, embed=_panel_embed(interaction.guild, bindings), view=ReactionRolesPanelView(owner_id=interaction.user.id))


def register_public_reaction_roles(bot: Any, tree: Any) -> None:
    """Install the raw-reaction runtime. No slash group is attached:
    the panel is reached through the navigation registry route only,
    keeping the /dank contract at 24 of 25 children."""
    global _REGISTERED
    install_reaction_roles_runtime(bot)
    _REGISTERED = True


__all__ = ["open_reaction_roles_panel", "register_public_reaction_roles"]
