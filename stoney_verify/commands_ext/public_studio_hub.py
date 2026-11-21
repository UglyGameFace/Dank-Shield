from __future__ import annotations

"""One Studio Hub for every Dank Shield studio.

Menu Phase 4 gathered the studios that were split across the Design,
Voice and Welcome areas behind a single ``studio_hub`` destination. This
view is only a doorway: every button dispatches to the studio's existing
opener (through the canonical feature route for registered studios), so
each studio keeps its own permission checks and behaviour. The join and
exit card studios remain separate editors by design; the hub offers them
behind one "Join & Exit Cards" choice.
"""

from typing import Any, Optional

import discord

from ..panel_lifecycle import PRIVATE_MENU_TTL_SECONDS


async def _private(
    interaction: discord.Interaction,
    content: str = "",
    *,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
) -> None:
    payload: dict[str, Any] = {
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if content:
        payload["content"] = content
    if embed is not None:
        payload["embed"] = embed
    if view is not None:
        payload["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


class _OwnedView(discord.ui.View):
    def __init__(self, owner_id: int, *, timeout: float = PRIVATE_MENU_TTL_SECONDS) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) == self.owner_id:
            return True
        await _private(interaction, "❌ Open your own Studio Hub to use these controls.")
        return False


def _hub_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎬 Studio Hub",
        description=(
            "Every studio in one place.\n\n"
            "**Post Builder** — announcements and styled posts.\n"
            "**Design Studio** — channel and category appearance.\n"
            "**Soundboard Studio** — native Discord sounds.\n"
            "**Live Captions** — text captions for voice chat.\n"
            "**Join & Exit Cards** — the cards members see when they arrive or leave."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Each studio still checks its own permissions when opened.")
    return embed


def _cards_embed() -> discord.Embed:
    embed = discord.Embed(
        title="👋 Join & Exit Cards",
        description=(
            "Pick which card to design.\n\n"
            "**Join Card Studio** — the card shown when a member joins.\n"
            "**Exit Card Studio** — the card shown when a member leaves."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Both studios keep their own settings and previews.")
    return embed


async def _open_feature(interaction: discord.Interaction, feature_key: str) -> None:
    """Dispatch through the canonical route so gating stays identical."""
    from .public_command_surface_v2 import _route_feature
    await _route_feature(interaction, feature_key)


class StudioHubView(_OwnedView):
    @discord.ui.button(label="Post Builder", emoji="📣", style=discord.ButtonStyle.primary, custom_id="dank:studios:post_builder:v1", row=0)
    async def post_builder(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_feature(interaction, "embed_studio")

    @discord.ui.button(label="Design Studio", emoji="🎨", style=discord.ButtonStyle.secondary, custom_id="dank:studios:design:v1", row=0)
    async def design_studio(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_feature(interaction, "server_design")

    @discord.ui.button(label="Soundboard Studio", emoji="🔊", style=discord.ButtonStyle.secondary, custom_id="dank:studios:soundboard:v1", row=0)
    async def soundboard_studio(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_feature(interaction, "soundboard_studio")

    @discord.ui.button(label="Live Captions", emoji="📝", style=discord.ButtonStyle.secondary, custom_id="dank:studios:captions:v1", row=1)
    async def live_captions(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_feature(interaction, "live_captions")

    @discord.ui.button(label="Join & Exit Cards", emoji="👋", style=discord.ButtonStyle.secondary, custom_id="dank:studios:cards:v1", row=1)
    async def cards(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _private(
            interaction,
            embed=_cards_embed(),
            view=CardStudioChoiceView(int(interaction.user.id)),
        )

    @discord.ui.button(label="Dank Shield Home", emoji="🏠", style=discord.ButtonStyle.secondary, custom_id="dank:studios:home:v1", row=1)
    async def home(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from .public_command_surface_v2 import open_compact_dank_home
        await open_compact_dank_home(interaction)


class CardStudioChoiceView(_OwnedView):
    @discord.ui.button(label="Join Card Studio", emoji="🖼️", style=discord.ButtonStyle.primary, custom_id="dank:studios:cards:join:v1", row=0)
    async def join_cards(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from ..welcome_card_studio_ui import open_welcome_card_studio
        await open_welcome_card_studio(interaction)

    @discord.ui.button(label="Exit Card Studio", emoji="🚪", style=discord.ButtonStyle.secondary, custom_id="dank:studios:cards:exit:v1", row=0)
    async def exit_cards(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from ..exit_card_studio_ui import open_exit_card_studio
        await open_exit_card_studio(interaction)

    @discord.ui.button(label="Studio Hub", emoji="🎬", style=discord.ButtonStyle.secondary, custom_id="dank:studios:cards:back:v1", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_studio_hub(interaction)


async def open_studio_hub(interaction: discord.Interaction) -> None:
    """Open the Studio Hub home."""
    await _private(
        interaction,
        embed=_hub_embed(),
        view=StudioHubView(int(interaction.user.id)),
    )


__all__ = ["CardStudioChoiceView", "StudioHubView", "open_studio_hub"]
