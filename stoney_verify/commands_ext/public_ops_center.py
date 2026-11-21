from __future__ import annotations

"""One Ops home for status, diagnostics, logs, and server stats.

Menu Phase 3 folded the former logs_activity, server_stats and diagnostics
navigation destinations into the surviving ``status`` destination. This view
is only a doorway: every section reuses the exact opener the old destination
route used, including its own permission checks, so nothing about who can
open what has changed.
"""

from typing import Any, Optional

import discord

from ..panel_lifecycle import PRIVATE_MENU_TTL_SECONDS


OPS_SECTIONS: tuple[str, ...] = ("status", "diagnostics", "logs", "stats")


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
        await _private(interaction, "❌ Open your own Ops panel to use these controls.")
        return False


def _ops_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📊 Status, Logs & Stats",
        description=(
            "One home for checking on Dank Shield and the server.\n\n"
            "**Bot Status** — is the bot online and running?\n"
            "**Diagnostics** — read-only health checks; nothing is changed.\n"
            "**Logs & Activity** — where join, leave, and moderation logs appear.\n"
            "**Server Stats** — member and ticket counters, and repairs."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Staff sections still check permissions when opened.")
    return embed


async def open_ops_section(interaction: discord.Interaction, section: str) -> None:
    """Open one Ops section through its original owner, unchanged."""
    if section == "status":
        from .public_command_hub import _invoke_saved
        return await _invoke_saved("status", interaction)
    if section == "diagnostics":
        from .public_command_hub import _invoke_saved
        return await _invoke_saved("diagnostics", interaction)
    if section == "logs":
        from .public_setup_group import _require_setup_permission
        if not await _require_setup_permission(interaction):
            return
        from .public_setup_recommend import _open_advanced_logs_activity
        return await _open_advanced_logs_activity(interaction)
    if section == "stats":
        from .public_server_stats import open_server_stats_center
        return await open_server_stats_center(interaction)
    return await _private(interaction, "❌ That Ops section is not available.")


class OpsCenterView(_OwnedView):
    @discord.ui.button(label="Bot Status", emoji="📡", style=discord.ButtonStyle.primary, custom_id="dank:ops:status:v1", row=0)
    async def status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_ops_section(interaction, "status")

    @discord.ui.button(label="Diagnostics", emoji="🩺", style=discord.ButtonStyle.secondary, custom_id="dank:ops:diagnostics:v1", row=0)
    async def diagnostics(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_ops_section(interaction, "diagnostics")

    @discord.ui.button(label="Logs & Activity", emoji="🧾", style=discord.ButtonStyle.secondary, custom_id="dank:ops:logs:v1", row=0)
    async def logs(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_ops_section(interaction, "logs")

    @discord.ui.button(label="Server Stats", emoji="📊", style=discord.ButtonStyle.secondary, custom_id="dank:ops:stats:v1", row=0)
    async def stats(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_ops_section(interaction, "stats")

    @discord.ui.button(label="Dank Shield Home", emoji="🏠", style=discord.ButtonStyle.secondary, custom_id="dank:ops:home:v1", row=1)
    async def home(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from .public_command_surface_v2 import open_compact_dank_home
        await open_compact_dank_home(interaction)


async def open_ops_center(
    interaction: discord.Interaction, *, section: Optional[str] = None,
) -> None:
    """Open the Ops home, or one section directly (shortcut routing)."""
    if section is not None:
        return await open_ops_section(interaction, str(section))
    await _private(
        interaction,
        embed=_ops_embed(),
        view=OpsCenterView(int(interaction.user.id)),
    )


__all__ = ["OPS_SECTIONS", "OpsCenterView", "open_ops_center", "open_ops_section"]
