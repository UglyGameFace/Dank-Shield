from __future__ import annotations

"""The two ticket entry points are different doors — keep them separate.

A server can have BOTH of these at once, and they are not interchangeable:

- 🎫 **Support Ticket Panel** — the panel in the normal support channel.
  Members press Create Ticket there to open a general support ticket.
  Config: ``ticket_panel_channel_id`` / ``support_channel_id``; the posted
  panel message is persisted as ``ticket_panel_message_id``.
- ✅ **Verification** — the panel in the verification channel. Its ticket
  button opens a *verification* ticket/appeal for staff, not a support
  ticket. Config: ``verify_channel_id`` / ``verification_channel_id``;
  the posted panel message is persisted as
  ``basic_verify_panel_message_id``.

Downstream ticket creation routes off whichever panel was pressed, and
the config keys were always distinct — the confusion lived in setup:
one generic "create ticket channel" label and name-only picker relevance.
This module is the one place that knows where each panel actually lives
(from the bot's own persisted panel records), so every picker can:

- recommend the channel that already hosts the slot's own panel,
- label what already lives in each channel, and
- demote the *other* door's channel for this slot,

and so a pick that would put both doors in one channel always stops for
an explicit confirmation instead of saving silently.
"""

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

import discord

SUPPORT_SLOT = "support"
VERIFY_SLOT = "verify"

SUPPORT_CHANNEL_KEYS = ("ticket_panel_channel_id", "support_channel_id")
VERIFY_CHANNEL_KEYS = ("verify_channel_id", "verification_channel_id")
SUPPORT_PANEL_MESSAGE_KEYS = ("ticket_panel_message_id",)
VERIFY_PANEL_MESSAGE_KEYS = ("basic_verify_panel_message_id",)


def _raw(cfg: Any, key: str) -> Any:
    if cfg is None:
        return None
    if isinstance(cfg, Mapping):
        return cfg.get(key)
    return getattr(cfg, key, None)


def _cfg_id(cfg: Any, *keys: str) -> int:
    for key in keys:
        try:
            value = int(str(_raw(cfg, key) or "").strip() or 0)
        except Exception:
            value = 0
        if value > 0:
            return value
    return 0


def panel_locations(cfg: Any) -> tuple[int, int]:
    """Return ``(support_panel_channel_id, verification_channel_id)``."""

    return (
        _cfg_id(cfg, *SUPPORT_CHANNEL_KEYS),
        _cfg_id(cfg, *VERIFY_CHANNEL_KEYS),
    )


def _panel_badge(cfg: Any, slot: str) -> str:
    if slot == SUPPORT_SLOT:
        posted = _cfg_id(cfg, *SUPPORT_PANEL_MESSAGE_KEYS) > 0
        return (
            "🎫 Support panel already here"
            if posted
            else "🎫 Chosen for Support tickets"
        )
    posted = _cfg_id(cfg, *VERIFY_PANEL_MESSAGE_KEYS) > 0
    return (
        "✅ Verification panel already here"
        if posted
        else "✅ Chosen for Verification"
    )


@dataclass(frozen=True)
class EntryPointSignals:
    """Picker signals for one entry-point slot, from panel detection."""

    current_ids: tuple[int, ...] = ()
    annotations: dict[int, str] = field(default_factory=dict)
    demote_ids: tuple[int, ...] = ()
    relevance_terms: tuple[str, ...] = ()


def slot_signals(cfg: Any, slot: str) -> EntryPointSignals:
    """Detection signals for picking ``slot``'s channel.

    The slot's own panel location is the top relevance signal; the other
    door's channel is annotated as the wrong door and demoted to the end
    of the list (never removed — a deliberate shared channel stays
    possible, it just has to be confirmed).
    """

    support_id, verify_id = panel_locations(cfg)
    if slot == VERIFY_SLOT:
        own_id, other_id = verify_id, support_id
        own_badge = _panel_badge(cfg, VERIFY_SLOT)
        other_badge = _panel_badge(cfg, SUPPORT_SLOT) + " — not verification"
        terms = ("verify", "verification")
    else:
        own_id, other_id = support_id, verify_id
        own_badge = _panel_badge(cfg, SUPPORT_SLOT)
        other_badge = _panel_badge(cfg, VERIFY_SLOT) + " — not support"
        terms = ("support", "ticket", "help")

    annotations: dict[int, str] = {}
    if own_id > 0:
        annotations[own_id] = own_badge
    demote: tuple[int, ...] = ()
    if other_id > 0 and other_id != own_id:
        annotations[other_id] = other_badge
        demote = (other_id,)
    return EntryPointSignals(
        current_ids=(own_id,) if own_id > 0 else (),
        annotations=annotations,
        demote_ids=demote,
        relevance_terms=terms,
    )


def other_slot_channel_id(cfg: Any, slot: str) -> int:
    support_id, verify_id = panel_locations(cfg)
    return support_id if slot == VERIFY_SLOT else verify_id


def shared_channel_embed(*, slot: str, channel: Any) -> discord.Embed:
    """Explain, in plain words, what sharing one channel would mean."""

    name = str(getattr(channel, "name", "") or "that channel")
    if slot == VERIFY_SLOT:
        title = "⚠️ That's your Support channel"
        body = (
            f"**#{name}** already hosts the 🎫 Support Ticket Panel, where "
            "members open normal support tickets. Using it as the ✅ "
            "Verification channel too puts both panels in one channel — "
            "members will see Verify and Create Ticket side by side."
        )
    else:
        title = "⚠️ That's your Verification channel"
        body = (
            f"**#{name}** already hosts the ✅ Verification panel, whose "
            "ticket button opens a verification ticket for staff — not a "
            "support ticket. Using it for the 🎫 Support Ticket Panel too "
            "puts both panels in one channel."
        )
    return discord.Embed(
        title=title,
        description=body + "\n\nKeep them separate if you can. Share only if that is really what you want.",
        color=discord.Color.orange(),
    )


ConfirmCallback = Callable[[discord.Interaction], Awaitable[None]]


class SharedChannelConfirmView(discord.ui.View):
    """Explicit confirm before one channel serves both ticket doors."""

    def __init__(
        self,
        *,
        on_confirm: ConfirmCallback,
        on_cancel: ConfirmCallback,
    ) -> None:
        super().__init__(timeout=900)
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel

        confirm = discord.ui.Button(
            label="Yes, Share It",
            emoji="⚠️",
            style=discord.ButtonStyle.danger,
            custom_id="dank_entry_points:share_confirm",
            row=0,
        )
        confirm.callback = self._confirm
        self.add_item(confirm)

        cancel = discord.ui.Button(
            label="Pick Different",
            emoji="↩️",
            style=discord.ButtonStyle.secondary,
            custom_id="dank_entry_points:share_cancel",
            row=0,
        )
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await self._on_confirm(interaction)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await self._on_cancel(interaction)


__all__ = [
    "SUPPORT_CHANNEL_KEYS",
    "SUPPORT_PANEL_MESSAGE_KEYS",
    "SUPPORT_SLOT",
    "VERIFY_CHANNEL_KEYS",
    "VERIFY_PANEL_MESSAGE_KEYS",
    "VERIFY_SLOT",
    "EntryPointSignals",
    "SharedChannelConfirmView",
    "other_slot_channel_id",
    "panel_locations",
    "shared_channel_embed",
    "slot_signals",
]
