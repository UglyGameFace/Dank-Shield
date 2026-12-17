from __future__ import annotations

"""Staff surface for Seasonal Server Names.

Reached from Dank Shield navigation (and ``/dank seasonal-names``), which
routes here after the registry check. Every open and every button press
re-runs the setup permission gate, so the panel itself can never be used
by a non-staff member who somehow receives it.
"""

from typing import Any

import discord

from stoney_verify import seasonal_nicknames as seasonal


def _summary(result: dict[str, Any]) -> str:
    skipped = result.get("skipped") or []
    lines = []
    if result.get("action") == "apply":
        lines.append(f"Phase **{result.get('phase')}** applied.")
        lines.append(f"Names changed: **{result.get('applied', 0)}**")
        lines.append(f"Already correct: **{result.get('already', 0)}**")
        lines.append(f"Opted out (left alone): **{result.get('opted_out', 0)}**")
    else:
        if result.get("retry_pending"):
            lines.append(f"Restore will retry automatically for **{result['retry_pending']}** member(s).")
        else:
            lines.append("Seasonal restore finished.")
        lines.append(f"Names changed: **{result.get('restored', 0)}**")
        lines.append(f"Already correct: **{result.get('already', 0)}**")
    if result.get("preserved"):
        lines.append(f"Names left as they were: **{result['preserved']}**")
    if skipped:
        reasons: dict[str, int] = {}
        for entry in skipped:
            reasons[str(entry.get("reason"))] = reasons.get(str(entry.get("reason")), 0) + 1
        detail = ", ".join(f"{reason} ×{count}" for reason, count in sorted(reasons.items()))
        lines.append(f"Skipped: **{len(skipped)}** ({detail})")
    else:
        lines.append("Skipped: **0**")
    return "\n".join(lines)


def _staff_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎄 Seasonal Server Names — Staff",
        description=(
            "Decorate every human member's server name for the holiday "
            "season. The style changes on its own through December and "
            "the bot's names start being restored on January 2. Manual "
            "nickname changes and opt-outs are left alone.\n\n"
            "**Apply now** starts a season with one snapshot and applies "
            "today's style. It cannot replace this season's saved names.\n\n"
            "**Post the member panel** puts the take-it-off / put-it-back / "
            "make-my-own panel in the profile role selector channel.\n\n"
            "**Restore everyone now** starts restoring the names the bot "
            "still controls. Temporary failures retry before it turns off."
        ),
        color=discord.Color.green(),
    )
    return embed


class SeasonalNamesStaffView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=600)

    async def _gate(self, interaction: discord.Interaction) -> bool:
        from .public_setup_group import _require_setup_permission

        return await _require_setup_permission(interaction)

    @discord.ui.button(label="Apply now", style=discord.ButtonStyle.success, emoji="🎄")
    async def apply_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not await self._gate(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await seasonal.enable_and_apply(interaction.guild)
            text = _summary(result)
        except seasonal.SeasonalNamesError as exc:
            text = f"❌ {exc}"
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(label="Post the member panel", style=discord.ButtonStyle.primary, emoji="📌")
    async def panel_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not await self._gate(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            posted = await seasonal.post_panel(interaction.guild)
            text = f"✅ Member panel posted in <#{posted['channel_id']}>."
        except seasonal.SeasonalNamesError as exc:
            text = f"❌ {exc}"
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(label="Restore everyone now", style=discord.ButtonStyle.danger, emoji="↩️")
    async def restore_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not await self._gate(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await seasonal.restore_everyone_now(interaction.guild)
            text = _summary(result)
        except seasonal.SeasonalNamesError as exc:
            text = f"❌ {exc}"
        await interaction.followup.send(text, ephemeral=True)


async def open_seasonal_names_staff(interaction: discord.Interaction) -> None:
    """Navigation owner: staff-only Seasonal Server Names control panel."""
    from .public_setup_group import _require_setup_permission

    if not await _require_setup_permission(interaction):
        return
    payload = {"embed": _staff_embed(), "view": SeasonalNamesStaffView(), "ephemeral": True}
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


__all__ = ["SeasonalNamesStaffView", "open_seasonal_names_staff"]
