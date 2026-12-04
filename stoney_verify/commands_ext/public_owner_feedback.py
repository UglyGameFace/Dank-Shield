from __future__ import annotations

"""Private member-to-owner feedback panel.

A single persistent button opens a modal. The submitted message is sent by
DM to the guild owner ONLY (resolved live from ``guild.owner_id``). Nothing
is posted to any staff channel, ticket channel, or log channel, and no
ticket channel is created: the whole point is that members can raise a
concern about anyone — including staff — and only the owner sees it.

The sender is identified to the owner (username + user ID) so the owner can
follow up; the sender receives only an ephemeral confirmation.
"""

import discord

BUTTON_CUSTOM_ID = "dank_shield:owner_feedback:talk_to_owner:v1"
BUTTON_LABEL = "Talk to the Owner Privately"

_registered = False


async def _resolve_owner(guild, client):
    """Resolve the guild owner as a DM-able user/member, live from the guild."""
    owner_id = int(getattr(guild, "owner_id", 0) or 0)
    if not owner_id:
        return None
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        owner = get_member(owner_id)
        if owner is not None:
            return owner
    fetch_member = getattr(guild, "fetch_member", None)
    if callable(fetch_member):
        try:
            return await fetch_member(owner_id)
        except Exception:
            pass
    fetch_user = getattr(client, "fetch_user", None)
    if callable(fetch_user):
        try:
            return await fetch_user(owner_id)
        except Exception:
            pass
    return None


async def _deliver_feedback(interaction: discord.Interaction, text: str) -> bool:
    """DM the guild owner the member's message. Returns True only on a
    confirmed DM send. There is deliberately no fallback destination."""
    guild = interaction.guild
    if guild is None:
        return False
    owner = await _resolve_owner(guild, interaction.client)
    if owner is None:
        return False
    sender = interaction.user
    content = (
        "**Private message from a server member**\n"
        f"From: {sender} ({getattr(sender, 'mention', '')}, ID {sender.id})\n"
        f"Server: {guild.name}\n\n"
        f"{text}"
    )
    try:
        await owner.send(content, allowed_mentions=discord.AllowedMentions.none())
    except Exception as exc:
        print(
            f"⚠️ owner_feedback DM failed guild={guild.id} "
            f"error={type(exc).__name__}"
        )
        return False
    return True


class OwnerFeedbackModal(discord.ui.Modal, title="Message the Owner Privately"):
    message = discord.ui.TextInput(
        label="Your message to the owner",
        placeholder="Say whatever you need to say. Only the server owner will see this.",
        style=discord.TextStyle.paragraph,
        required=True,
        min_length=1,
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
        delivered = await _deliver_feedback(interaction, str(self.message.value).strip())
        if delivered:
            return await interaction.response.send_message(
                "Sent. Your message went to the server owner only — no other "
                "staff will see it.",
                ephemeral=True,
            )
        return await interaction.response.send_message(
            "I couldn't deliver that to the owner right now. Nothing was "
            "sent anywhere else — please try again later, or DM the owner "
            "directly from their profile.",
            ephemeral=True,
        )


class OwnerFeedbackView(discord.ui.View):
    """Persistent panel view. Registered on ready (inside the event loop)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label=BUTTON_LABEL,
        style=discord.ButtonStyle.primary,
        custom_id=BUTTON_CUSTOM_ID,
    )
    async def talk_to_owner(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if interaction.guild is None or getattr(interaction.user, "bot", False):
            return await interaction.response.send_message(
                "Use this button inside the server.", ephemeral=True
            )
        await interaction.response.send_modal(OwnerFeedbackModal())


def register_public_owner_feedback_commands(_bot, tree) -> None:
    global _registered
    if _registered:
        return
    _registered = True
    # The view must NOT be constructed here: registration runs at import
    # time with no running event loop, and a discord.py view built outside
    # a loop gets silently discarded on press (the 2026-11-23 share-hub
    # panel timeout, same pattern as the CHEERS panel). Construction is
    # deferred to an on_ready listener, which runs inside the bot's loop;
    # the bot-attribute flag keeps registration idempotent across
    # reconnects (a failed add_view is retried on the next ready).
    if bool(getattr(_bot, "_owner_feedback_view_registered", False)):
        return

    async def _register_view_on_ready() -> None:
        if bool(getattr(_bot, "_owner_feedback_view_registered", False)):
            return
        _bot.add_view(OwnerFeedbackView())
        _bot._owner_feedback_view_registered = True
        print("✅ owner_feedback: persistent Talk to the Owner view registered")

    adder = getattr(_bot, "add_listener", None)
    if not callable(adder):
        print("⚠️ owner_feedback view listener failed: bot has no add_listener")
        return
    adder(_register_view_on_ready, "on_ready")
