from __future__ import annotations

"""Share Router single-door mode: one intake channel + a destination prompt.

A guild that enables single-door mode designates ONE channel as its share
intake. A member drops a link there (mobile share sheets only need this one
plain, non-age-restricted channel), and Dank Shield asks *that member* where
it should go, using the house picker: one of the guild's saved Share Router
destinations, Download to DM, or DM to a Friend. Delivery reuses the canonical routing
pipeline (:func:`share_router_runtime.deliver_routed_share`) and the
canonical download core (:func:`share_router_private_downloads.
handle_download_dm_request`) — no second media path is created here.

The same prompt powers the posted panel's buttons, so a link found in any
channel can be copied into Share a Link and routed or DM-downloaded.

Deviation note: a "Share or Download" message context menu was built
(:func:`_share_or_download_context`) but is deliberately NOT registered on
the application-command tree. The bot's public command surface is a pinned
contract (stoney_verify/command_surface_contract.py: exactly one context
menu, "View Dank Profile"; the compact-v2 compactor rejects any other
root, and the production audit fetches context menus by user-command
type). Registering a second context menu would break startup compaction
and the audit contract for every guild. The callback stays here, tested,
so enabling it later is a one-line registration once the contract is
amended on purpose.

Guilds without single-door mode enabled never touch this module's flows:
``route_message`` only diverts messages posted in the configured door
channel of an enabled guild.
"""

import re
import time
from typing import Any, Optional

import discord
from discord import app_commands

from .share_router_media_resolver import provider_for_url
from .share_router_runtime import (
    URL_RE,
    _message_share_text,
    deliver_routed_share,
    guild_single_door_state,
    guild_single_door_state_snapshot,
    save_single_door_last_pick,
    save_single_door_state,
)
from .ui.picker import DankPickerView, DankUserSelect, make_choice

PANEL_SHARE_CUSTOM_ID = "dank:share:door:share:v1"
PANEL_DM_CUSTOM_ID = "dank:share:door:dm:v1"
PANEL_FRIEND_CUSTOM_ID = "dank:share:door:friend:v1"
PICKER_CUSTOM_ID = "dank:share:door:pick:v1"
DM_VALUE = "__dm__"
FRIEND_VALUE = "__friend__"

_VIDEO_PROVIDERS = frozenset({
    "youtube", "tiktok", "twitch", "streamable", "vimeo",
    "instagram", "facebook", "x", "reddit", "threads",
})
_VIDEO_KEYWORDS = ("clip", "video", "gaming", "stream", "movie")
_MEME_KEYWORDS = ("meme", "gif", "funny")
_IMAGE_KEYWORDS = ("wallpaper", "art", "image", "photo")
_MUSIC_KEYWORDS = ("music", "song", "jukebox", "audio")


def _normalize_words(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold())
    return f" {' '.join(text.split())} "


def _destination_haystack(destination: dict[str, Any], target_name: str) -> str:
    return _normalize_words(
        f"{destination.get('label', '')} {destination.get('keywords', '')} {target_name}"
    )


def guess_destination_id(
    url: str,
    destinations: list[dict[str, Any]],
    target_names: dict[int, str],
    *,
    last_pick_id: int = 0,
) -> int:
    """Smart default destination for one shared link.

    Scores the guild's OWN saved destinations (label + the keywords stored
    from its original source channel + the destination's live name) against
    the link's provider class. Nothing is hardcoded to one guild. Falls
    back to the member's last pick, then to no guess (0).
    """
    if not destinations:
        return 0
    provider = provider_for_url(url or "")
    lowered = str(url or "").casefold()
    if provider in _VIDEO_PROVIDERS:
        wanted = _VIDEO_KEYWORDS
    elif provider == "imgur" or "tenor.com" in lowered or "giphy.com" in lowered \
            or lowered.split("?")[0].endswith(".gif"):
        wanted = _MEME_KEYWORDS
    elif provider == "pinterest":
        wanted = _IMAGE_KEYWORDS
    elif provider in {"spotify", "soundcloud"}:
        wanted = _MUSIC_KEYWORDS
    else:
        wanted = ()
    best_id = 0
    best_score = 0
    for destination in destinations:
        target_id = int(destination.get("target_channel_id") or 0)
        if target_id <= 0:
            continue
        haystack = _destination_haystack(destination, target_names.get(target_id, ""))
        score = sum(1 for word in wanted if f" {word}" in haystack or f"{word} " in haystack)
        if score > best_score:
            best_score = score
            best_id = target_id
    if best_id:
        return best_id
    if last_pick_id and any(
        int(d.get("target_channel_id") or 0) == int(last_pick_id) for d in destinations
    ):
        return int(last_pick_id)
    return 0


async def downloads_tier_allows(guild_id: int, client: Any) -> bool:
    """The download queue's submission gate, unchanged, for new entry points.

    Mirrors share_router_download_queue._downloads_tier_allows exactly:
    unconfigured membership short-circuits, a pre-arming (grandfathered)
    setup stays free, and a marker-carrying setup is checked normally.
    """
    if client is None:
        return True
    from stoney_verify.services import membership, membership_gate

    if not membership.membership_configured():
        return True
    from .share_router_runtime import guild_download_tier_state

    downloads_active, marker = await guild_download_tier_state(int(guild_id))
    decision = await membership_gate.premium_decision(
        guild_id=int(guild_id),
        client=client,
        action="use Share Router downloads",
        premium_feature="share_router_downloads",
        grandfathered=bool(downloads_active and not marker),
    )
    return decision is None


def _valid_destinations(
    guild: discord.Guild, state: dict[str, Any],
) -> list[dict[str, Any]]:
    valid: list[dict[str, Any]] = []
    for destination in state.get("destinations") or []:
        target = guild.get_channel(int(destination.get("target_channel_id") or 0))
        if isinstance(target, discord.TextChannel):
            item = dict(destination)
            item["target"] = target
            valid.append(item)
    return valid


def _first_url(text: str) -> str:
    found = URL_RE.findall(text or "")
    return found[0] if found else ""


class _StubShareMessage:
    """Minimal message surface for modal/context shares (a pasted link).

    The runtime's delivery helpers only use getattr access (guild, channel,
    author, content, embeds, attachments), so a stub carrying the link is
    enough to reuse them without posting a fake source message.
    """

    def __init__(
        self, *, guild: Any, channel: Any, author: Any, content: str,
    ) -> None:
        self.guild = guild
        self.channel = channel
        self.author = author
        self.content = content
        self.embeds: list[Any] = []
        self.attachments: list[Any] = []
        self.id = 0
        self.jump_url = ""

    async def delete(self) -> None:
        return None


async def _run_dm_download(
    interaction: discord.Interaction,
    *,
    guild: discord.Guild,
    member: discord.Member,
    url: str,
    recipient: Optional[discord.Member] = None,
) -> None:
    """Tier-gate, then run the canonical download core toward a DM.

    Without ``recipient`` the file goes to the requesting member's own DM
    (Download to DM). With one, it goes to that friend's DM instead; the
    tier gate, cooldown and problem reports stay with the requester.
    """
    if not await downloads_tier_allows(int(guild.id), interaction.client):
        await interaction.followup.send(
            "Downloads are a Dank Shield Pro feature for this server.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    async def problem(text: str) -> None:
        try:
            await interaction.followup.send(
                text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            pass

    if recipient is None:
        started = (
            "📥 Download started — the file (or a download link, if it's large) "
            "will arrive in your DMs."
        )
    else:
        started = (
            "📨 Download started — the file (or a download link, if it's large) "
            f"will arrive in {recipient.mention}'s DMs."
        )
    await interaction.followup.send(
        started,
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )
    from .share_router_private_downloads import handle_download_dm_request

    await handle_download_dm_request(
        guild=guild, member=member, url=url, problem=problem,
        recipient=recipient,
    )


async def _ephemeral_reply(interaction: discord.Interaction, text: str) -> None:
    """Private one-off reply, whether or not the response was deferred."""
    payload: dict[str, Any] = {
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, **payload)
        else:
            await interaction.response.send_message(text, **payload)
    except Exception:
        pass


def _resolve_friend(
    guild: discord.Guild, picked: Any,
) -> tuple[Optional[discord.Member], str]:
    """Validate a friend pick. Returns (member, "") or (None, reason)."""
    picked_id = int(getattr(picked, "id", 0) or 0)
    member = picked if isinstance(picked, discord.Member) else None
    picked_guild = getattr(member, "guild", None) if member is not None else None
    if picked_guild is not None and int(getattr(picked_guild, "id", 0) or 0) != int(guild.id):
        member = None
    if member is None and picked_id:
        getter = getattr(guild, "get_member", None)
        if callable(getter):
            member = getter(picked_id)
    if member is None or not isinstance(member, discord.Member):
        return None, (
            "That person isn't a member of this server. Pick a friend "
            "from this server and try again — nothing was sent."
        )
    if bool(getattr(member, "bot", False)):
        return None, "Bots can't receive video DMs. Pick a person instead — nothing was sent."
    return member, ""


class FriendPickerView(discord.ui.View):
    """Owner-checked friend picker built on the house DankUserSelect."""

    def __init__(
        self,
        *,
        author_id: int,
        guild: discord.Guild,
        url: str,
        ctx: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        self.guild = guild
        self.url = url
        self.ctx = ctx

        async def on_pick(interaction: discord.Interaction, picked: Any) -> None:
            await self._picked(interaction, picked)

        self.add_item(DankUserSelect(
            author_id=int(author_id),
            on_pick=on_pick,
            placeholder="Pick a friend in this server…",
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(interaction.user, "id", 0) or 0) == self.author_id:
            return True
        await _ephemeral_reply(interaction, "❌ Open your own Share Hub prompt to use this picker.")
        return False

    async def _picked(self, interaction: discord.Interaction, picked: Any) -> None:
        guild = interaction.guild or self.guild
        sender = interaction.user
        if guild is None or not isinstance(sender, discord.Member):
            return
        friend, reason = _resolve_friend(guild, picked)
        if friend is None:
            await _ephemeral_reply(interaction, f"❌ {reason}")
            return
        if int(friend.id) == int(sender.id):
            await _ephemeral_reply(
                interaction,
                "That's you — use Download to DM to send it to yourself. Nothing was sent.",
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        await _run_dm_download(
            interaction, guild=guild, member=sender, url=self.url, recipient=friend,
        )
        ctx = self.ctx or {}
        if ctx.get("cleanup_source"):
            # Same door-drop cleanup as Download to DM: the file is on its
            # way to the friend, so delete the original post and the prompt.
            await _delete_quietly(ctx.get("message"))
            await _delete_quietly(ctx.get("prompt_message"))


async def _open_friend_picker(
    interaction: discord.Interaction,
    *,
    guild: discord.Guild,
    member: discord.Member,
    url: str,
    ctx: Optional[dict[str, Any]] = None,
) -> None:
    """Show the friend picker for an already-known video link."""
    view = FriendPickerView(
        author_id=int(member.id), guild=guild, url=url, ctx=ctx,
    )
    text = "📨 Who should get this video? Pick a friend in this server."
    if interaction.response.is_done():
        await interaction.followup.send(
            text, view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            text, view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _delete_quietly(message: Any) -> None:
    """Best-effort delete: cleanup must never fail the share itself."""
    if message is None:
        return
    try:
        await message.delete()
    except Exception:
        pass


async def _dm_link_back(author: Any, url: str, *, what: str) -> bool:
    """DM the author their link so deleting the door post loses nothing.

    Returns True only when the DM actually landed; callers must keep the
    original post when this returns False (closed DMs, no URL to return).
    """
    if author is None or not url:
        return False
    try:
        await author.send(
            f"🔗 Your Share Router link ({what}) — here it is so nothing "
            f"is lost:\n{url}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    except Exception:
        return False


async def _picker_pick(
    interaction: discord.Interaction,
    value: str,
    *,
    ctx: dict[str, Any],
) -> None:
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return
    ctx["resolved"] = True  # A pick settles the prompt: no timeout cleanup.
    url = str(ctx.get("url") or "")
    if value == FRIEND_VALUE:
        if not url:
            await _ephemeral_reply(
                interaction, "That share has no single video link to download.",
            )
            return
        await _open_friend_picker(
            interaction, guild=guild, member=member, url=url, ctx=ctx,
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    if value == DM_VALUE:
        if not url:
            await interaction.followup.send(
                "That share has no single video link to download.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await _run_dm_download(interaction, guild=guild, member=member, url=url)
        if ctx.get("cleanup_source"):
            # Door drop: the file is on its way to the member's DMs, so the
            # hub keeps nothing — delete the original post and the prompt.
            await _delete_quietly(ctx.get("message"))
            await _delete_quietly(ctx.get("prompt_message"))
        return
    target_id = int(value or 0)
    target = guild.get_channel(target_id)
    if not isinstance(target, discord.TextChannel):
        await interaction.followup.send(
            "That destination no longer exists. Ask staff to refresh Share Router setup.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    sent, _reason = await deliver_routed_share(
        ctx["message"],
        target,
        author=member,
        cleanup_source=bool(ctx.get("cleanup_source")),
    )
    if sent:
        await save_single_door_last_pick(int(guild.id), int(member.id), target_id)
        await interaction.followup.send(
            f"✅ Shared to {target.mention}.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        # The ephemeral confirmation above is the receipt; the public
        # prompt is deleted so the door channel stays clean.
        await _delete_quietly(ctx.get("prompt_message"))
    else:
        await interaction.followup.send(
            "⚠️ That share could not be delivered there. You should have a DM "
            "with the reason, and the original post was kept.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


def build_picker_view(
    *,
    author_id: int,
    destinations: list[dict[str, Any]],
    default_target_id: int,
    ctx: dict[str, Any],
) -> DankPickerView:
    """The one destination prompt used by the door, the panel and the menu."""
    choices = []
    for destination in destinations:
        target = destination["target"]
        label = str(destination.get("label") or "").strip() or f"#{target.name}"
        choices.append(make_choice(
            label=f"Share to #{target.name}",
            value=str(int(target.id)),
            description=f"via {label}"[:100],
            emoji="🔗",
            default=int(target.id) == int(default_target_id or 0),
        ))
    choices.append(make_choice(
        label="Download to DM",
        value=DM_VALUE,
        description="Get the video file (or a download link) in your DMs.",
        emoji="📥",
    ))
    choices.append(make_choice(
        label="DM to a Friend",
        value=FRIEND_VALUE,
        description="Send the video file (or a download link) to a friend's DMs.",
        emoji="📨",
    ))

    async def on_pick(interaction: discord.Interaction, value: str) -> None:
        await _picker_pick(interaction, value, ctx=ctx)

    async def on_cancel(interaction: discord.Interaction) -> None:
        prompt = ctx.get("prompt_message")
        if not ctx.get("cleanup_source") or prompt is None:
            # Panel/context flows: nothing in the door channel to clean.
            if prompt is not None:
                try:
                    await prompt.edit(content="Share cancelled — your post was kept.", view=None)
                    return
                except Exception:
                    pass
            await interaction.response.edit_message(
                content="Share cancelled.", embed=None, view=None,
            )
            return
        ctx["resolved"] = True
        url = str(ctx.get("url") or "")
        if await _dm_link_back(interaction.user, url, what="share cancelled"):
            try:
                await interaction.response.send_message(
                    "Share cancelled — I sent your link to your DMs and "
                    "cleaned up the channel.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                pass
            await _delete_quietly(ctx.get("message"))
            await _delete_quietly(prompt)
            return
        # The DM did not land: keep the original post so the link is not
        # lost, and say so on the prompt itself.
        try:
            await prompt.edit(
                content="Share cancelled — I couldn't DM you the link, "
                        "so your post was kept.",
                view=None,
            )
        except Exception:
            try:
                await interaction.response.edit_message(
                    content="Share cancelled — I couldn't DM you the link, "
                            "so your post was kept.",
                    embed=None, view=None,
                )
            except Exception:
                pass

    async def on_timeout() -> None:
        # No interaction exists here, so the receipt is the DM itself.
        # Door drops only: DM the link back first; delete the original
        # only when that DM landed, but always remove the prompt.
        if ctx.get("resolved") or not ctx.get("cleanup_source"):
            return
        ctx["resolved"] = True
        prompt = ctx.get("prompt_message")
        source = ctx.get("message")
        url = str(ctx.get("url") or "")
        author = getattr(source, "author", None)
        if await _dm_link_back(author, url, what="share timed out"):
            await _delete_quietly(source)
        await _delete_quietly(prompt)

    return DankPickerView(
        author_id=int(author_id),
        choices=choices,
        on_pick=on_pick,
        custom_id=PICKER_CUSTOM_ID,
        placeholder="Where should this go?",
        title="Share Router",
        cancel_label="Cancel",
        on_cancel=on_cancel,
        on_timeout=on_timeout,
    )


async def handle_single_door_message(message: discord.Message) -> None:
    """Prompt the author of a door-channel post for a destination."""
    try:
        guild = message.guild
        if guild is None or not isinstance(message.channel, discord.TextChannel):
            return
        if getattr(message.author, "bot", False) or getattr(message, "webhook_id", None):
            return
        if not isinstance(message.author, discord.Member):
            return
        state = await guild_single_door_state(int(guild.id))
        if not state["enabled"] or int(message.channel.id) != state["channel_id"]:
            return
        text = _message_share_text(message)
        url = _first_url(text)
        if not url and not list(getattr(message, "attachments", []) or []):
            return  # Ordinary conversation in the door channel: leave it alone.
        destinations = _valid_destinations(guild, state)
        target_names = {
            int(d["target_channel_id"]): d["target"].name for d in destinations
        }
        last_pick = int((state.get("last_pick") or {}).get(str(int(message.author.id)), 0))
        guess = guess_destination_id(url, destinations, target_names, last_pick_id=last_pick)
        ctx: dict[str, Any] = {
            "message": message,
            "url": url,
            "cleanup_source": True,
            "prompt_message": None,
        }
        view = build_picker_view(
            author_id=int(message.author.id),
            destinations=destinations,
            default_target_id=guess,
            ctx=ctx,
        )
        prompt = await message.reply(
            content=(
                f"{message.author.mention} — where should this go? "
                "Pick a destination and the original post is cleaned up."
            ),
            view=view,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions(users=True),
        )
        ctx["prompt_message"] = prompt
    except Exception as exc:  # The gateway path must never raise.
        print(f"⚠️ share_router single-door prompt failed error={type(exc).__name__}")


# ---------------------------------------------------------------------------
# Posted panel
# ---------------------------------------------------------------------------


def single_door_panel_embed(state: dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(
        title="🔗 Share Here",
        description=(
            "One channel for every share.\n\n"
            "📱 **From your phone:** share into this channel, then tap the "
            "destination Dank Shield suggests.\n"
            "🔗 **Share a Link:** paste a link and pick where it lands.\n"
            "📥 **Download to DM:** paste a video link and get the file "
            "(or a download link, if it's large) in your DMs.\n"
            "📨 **DM to a Friend:** paste a video link, pick a friend in "
            "this server, and the file (or a download link) goes to "
            "their DMs.\n\n"
            "Found a link somewhere else? Copy it, then tap **Share a Link** "
            "here — it lands in the same destinations."
        ),
        color=discord.Color.blurple(),
    )
    names = [str(d.get("label") or "") for d in state.get("destinations") or []]
    names = [name for name in names if name]
    if names:
        embed.add_field(
            name="Destinations", value=", ".join(names)[:1024], inline=False,
        )
    return embed


class ShareLinkModal(discord.ui.Modal, title="Share a Link"):
    link = discord.ui.TextInput(
        label="Link to share",
        placeholder="https://…",
        max_length=1400,
        required=True,
    )

    def __init__(self, *, door_channel: discord.TextChannel) -> None:
        super().__init__()
        self.door_channel = door_channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        url = str(self.link.value or "").strip()
        # Snapshot, not the awaited locked read: on_submit must reach its
        # response inside Discord's ack window (same defect as the panel's
        # interaction_check — see SingleDoorPanelView below).
        state = guild_single_door_state_snapshot(int(guild.id))
        destinations = _valid_destinations(guild, state)
        target_names = {
            int(d["target_channel_id"]): d["target"].name for d in destinations
        }
        last_pick = int((state.get("last_pick") or {}).get(str(int(member.id)), 0))
        guess = guess_destination_id(
            _first_url(url), destinations, target_names, last_pick_id=last_pick,
        )
        stub = _StubShareMessage(
            guild=guild, channel=self.door_channel, author=member, content=url,
        )
        ctx: dict[str, Any] = {
            "message": stub, "url": _first_url(url),
            "cleanup_source": False, "prompt_message": None,
        }
        view = build_picker_view(
            author_id=int(member.id),
            destinations=destinations,
            default_target_id=guess,
            ctx=ctx,
        )
        await interaction.response.send_message(
            "Where should this go?", view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DownloadDMModal(discord.ui.Modal, title="Download to DM"):
    link = discord.ui.TextInput(
        label="Video link",
        placeholder="https://…",
        max_length=1400,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _run_dm_download(
            interaction, guild=guild, member=member,
            url=str(self.link.value or "").strip(),
        )


class FriendDMModal(discord.ui.Modal, title="DM to a Friend"):
    link = discord.ui.TextInput(
        label="Video link",
        placeholder="https://…",
        max_length=1400,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        await _open_friend_picker(
            interaction, guild=guild, member=member,
            url=str(self.link.value or "").strip(),
        )


class SingleDoorPanelView(discord.ui.View):
    """Fixed IDs + no timeout: one registered view works after restarts."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # NO await before the callback's modal response: discord.py awaits
        # this check first, and a modal cannot be deferred, so awaiting the
        # _DATA_LOCK-guarded state read here burned Discord's ~3s ack window
        # under lock contention (component_unacknowledged, 2026-11-23). The
        # lock-free snapshot keeps the same stale-panel checks, synchronously.
        started = time.monotonic()
        if interaction.guild is None or bool(getattr(interaction.user, "bot", False)):
            await interaction.response.send_message(
                "Use this panel inside its Discord server.", ephemeral=True,
            )
            return False
        guild_id = int(interaction.guild.id)
        try:
            state = guild_single_door_state_snapshot(guild_id)
            channel_id = int(getattr(interaction, "channel_id", 0) or 0)
            message_id = int(getattr(getattr(interaction, "message", None), "id", 0) or 0)
            if (
                not state["enabled"]
                or state["channel_id"] != channel_id
                or not state["panel_message_id"]
                or state["panel_message_id"] != message_id
            ):
                print(
                    "share_router single-door interaction_check "
                    f"guild={guild_id} result=stale_panel "
                    f"elapsed_ms={(time.monotonic() - started) * 1000.0:.0f}"
                )
                await interaction.response.send_message(
                    "This panel was replaced. Use the current Share panel in the share channel.",
                    ephemeral=True,
                )
                return False
        except Exception:
            print(
                "share_router single-door interaction_check "
                f"guild={guild_id} result=error "
                f"elapsed_ms={(time.monotonic() - started) * 1000.0:.0f}"
            )
            await interaction.response.send_message(
                "Panel verification is unavailable. Try again shortly.",
                ephemeral=True,
            )
            return False
        print(
            "share_router single-door interaction_check "
            f"guild={guild_id} result=ok "
            f"elapsed_ms={(time.monotonic() - started) * 1000.0:.0f}"
        )
        return True

    @discord.ui.button(
        label="Share a Link", emoji="🔗", style=discord.ButtonStyle.primary,
        custom_id=PANEL_SHARE_CUSTOM_ID, row=0,
    )
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return
        await interaction.response.send_modal(ShareLinkModal(door_channel=channel))

    @discord.ui.button(
        label="Download to DM", emoji="📥", style=discord.ButtonStyle.success,
        custom_id=PANEL_DM_CUSTOM_ID, row=0,
    )
    async def download(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(DownloadDMModal())

    @discord.ui.button(
        label="DM to a Friend", emoji="📨", style=discord.ButtonStyle.secondary,
        custom_id=PANEL_FRIEND_CUSTOM_ID, row=0,
    )
    async def dm_friend(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(FriendDMModal())


async def post_single_door_panel(
    channel: discord.TextChannel, *, replace_message_id: int = 0,
) -> discord.Message:
    """Post (or refresh in place) the panel and persist its message id."""
    guild = channel.guild
    state = await guild_single_door_state(int(guild.id))
    embed = single_door_panel_embed(state)
    view = SingleDoorPanelView()
    message: Optional[discord.Message] = None
    existing_id = int(replace_message_id or state.get("panel_message_id") or 0)
    if existing_id:
        try:
            existing = await channel.fetch_message(existing_id)
            if getattr(getattr(existing, "author", None), "id", None) == guild.me.id:
                message = await existing.edit(embed=embed, view=view)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    if message is None:
        message = await channel.send(embed=embed, view=view)
    await save_single_door_state(
        int(guild.id), panel_message_id=int(message.id),
    )
    return message


# ---------------------------------------------------------------------------
# Anywhere-share: message context menu
# ---------------------------------------------------------------------------


async def _share_or_download_context(
    interaction: discord.Interaction, message: discord.Message,
) -> None:
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return await interaction.response.send_message(
            "This only works inside a server.", ephemeral=True,
        )
    text = _message_share_text(message)
    url = _first_url(text)
    if not url and not list(getattr(message, "attachments", []) or []):
        return await interaction.response.send_message(
            "That message has no link or video attachment to share.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    state = await guild_single_door_state(int(guild.id))
    destinations = _valid_destinations(guild, state)
    if not destinations:
        return await interaction.response.send_message(
            "Share Router has no destinations set up in this server yet.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    target_names = {
        int(d["target_channel_id"]): d["target"].name for d in destinations
    }
    last_pick = int((state.get("last_pick") or {}).get(str(int(member.id)), 0))
    guess = guess_destination_id(url, destinations, target_names, last_pick_id=last_pick)
    ctx: dict[str, Any] = {
        "message": message, "url": url,
        "cleanup_source": False, "prompt_message": None,
    }
    view = build_picker_view(
        author_id=int(member.id),
        destinations=destinations,
        default_target_id=guess,
        ctx=ctx,
    )
    await interaction.response.send_message(
        "Where should this go? The original message stays where it is.",
        view=view, ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


share_or_download_context_menu = app_commands.ContextMenu(
    name="Share or Download",
    callback=_share_or_download_context,
)

def register_single_door(bot: Any, tree: Any) -> None:
    """Register the persistent panel view.

    The context menu is intentionally not attached to the tree — see the
    module docstring's deviation note about the pinned command contract.

    The view must NOT be constructed here: registration runs at import time
    with no running event loop, and a discord.py view built outside a loop
    gets no stopped-future, so ViewStore silently discards every press
    (``_dispatch_item`` returns None — the 2026-11-23 panel timeout).
    Construction is deferred to a one-shot ``on_ready`` listener, which
    runs inside the bot's own loop; the bot-attribute flags keep both the
    listener attach and the view registration idempotent across reconnects.
    """
    _ = tree
    if bot is None:
        return
    if bool(getattr(bot, "_share_single_door_ready_listener_attached", False)):
        return

    async def _register_panel_view_on_ready() -> None:
        if bool(getattr(bot, "_share_single_door_panel_view_registered", False)):
            return
        try:
            bot.add_view(SingleDoorPanelView())
        except Exception as exc:
            print(f"⚠️ share_router single-door panel view failed: {type(exc).__name__}: {exc}")
            return
        bot._share_single_door_panel_view_registered = True

    adder = getattr(bot, "add_listener", None)
    if not callable(adder):
        print("⚠️ share_router single-door panel listener failed: bot has no add_listener")
        return
    adder(_register_panel_view_on_ready, "on_ready")
    bot._share_single_door_ready_listener_attached = True


__all__ = [
    "DM_VALUE",
    "FRIEND_VALUE",
    "FriendPickerView",
    "PANEL_DM_CUSTOM_ID",
    "PANEL_FRIEND_CUSTOM_ID",
    "PANEL_SHARE_CUSTOM_ID",
    "SingleDoorPanelView",
    "build_picker_view",
    "downloads_tier_allows",
    "guess_destination_id",
    "handle_single_door_message",
    "post_single_door_panel",
    "register_single_door",
    "share_or_download_context_menu",
    "single_door_panel_embed",
]
