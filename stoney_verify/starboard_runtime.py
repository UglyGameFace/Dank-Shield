from __future__ import annotations

"""Starboard runtime: reaction listeners (G6).

Listens to raw reaction add/remove events (raw, so reactions on
messages the bot has not cached still count). On each event for the
configured emoji the message is re-fetched and its reactions are
recounted from Discord itself — the recount, with the author's own
star removed, is the count that decides and that gets displayed.
That makes add and remove share one idempotent path:

* no mapping + count reaches the threshold -> claim, then post once;
* mapping exists -> EDIT the existing post with the current count;
* count drops below the threshold after posting -> the post stays
  (standard behaviour), only its displayed count is updated — unless
  the server opted in to delete-below-threshold, in which case the
  saved post and its mapping row are deleted;
* messages in channels on the server's ignore list never sync.

Every failure is swallowed after a warning: starboard must never
break other event handling, and missing permissions fail quietly.
"""

import logging
from typing import Any, Optional

import discord

from .guild_config import get_guild_config
from .starboard_service import (
    StarboardSettings,
    StarboardUnavailable,
    claim_post,
    complete_post,
    decide,
    delete_post_mapping,
    effective_count,
    emoji_matches,
    first_image_url,
    get_post,
    release_post,
    settings_from_config,
    update_count,
)

logger = logging.getLogger(__name__)

_INSTALLED = False


def build_starboard_embed(message: Any, settings: StarboardSettings, count: int) -> discord.Embed:
    author = message.author
    channel = message.channel
    embed = discord.Embed(
        description=str(getattr(message, "content", "") or "")[:4000] or None,
        color=discord.Color.gold(),
        timestamp=getattr(message, "created_at", None),
    )
    name = str(getattr(author, "display_name", None) or getattr(author, "name", "Member"))
    avatar = getattr(author, "display_avatar", None)
    embed.set_author(name=name, icon_url=getattr(avatar, "url", None) if avatar else None)
    embed.add_field(
        name="Source",
        value=f"[Jump to message]({message.jump_url}) in {getattr(channel, 'mention', 'the original channel')}",
        inline=False,
    )
    image = first_image_url(getattr(message, "attachments", None))
    if image:
        embed.set_image(url=image)
    embed.set_footer(text=f"{settings.emoji} {int(count)} · #{getattr(channel, 'name', '')}")
    return embed


def starboard_content(settings: StarboardSettings, count: int) -> str:
    return f"{settings.emoji} **{int(count)}**"


async def _recount(message: Any, settings: StarboardSettings) -> Optional[int]:
    """Current effective star count for a message, or None if the
    configured reaction is not present at all."""
    author_id = int(getattr(message.author, "id", 0) or 0)
    for reaction in getattr(message, "reactions", []) or []:
        if not emoji_matches(getattr(reaction, "emoji", ""), settings.emoji):
            continue
        author_reacted = False
        try:
            async for user in reaction.users():
                if int(getattr(user, "id", 0) or 0) == author_id:
                    author_reacted = True
                    break
        except Exception:
            # If the reactor list cannot be read, fall back to the raw
            # count minus nothing — better a slightly generous count
            # than breaking the event; the common path reads it fine.
            author_reacted = False
        return effective_count(int(getattr(reaction, "count", 0) or 0), author_reacted=author_reacted)
    return 0


async def sync_starboard(bot: Any, guild: Any, channel: Any, message: Any, settings: StarboardSettings) -> str:
    """One recount-and-sync pass. Returns the decision action taken."""
    guild_id = int(guild.id)
    starboard_channel = guild.get_channel(int(settings.channel_id)) if settings.channel_id else None
    count = await _recount(message, settings)
    if count is None:
        count = 0
    try:
        existing = await get_post(guild_id, int(message.id))
    except StarboardUnavailable:
        return "skip"
    has_post = bool(existing and int(existing.get("starboard_message_id") or 0))
    decision = decide(
        settings,
        count=count,
        has_existing_post=has_post,
        author_is_bot=bool(getattr(message.author, "bot", False)),
        in_guild=True,
        is_starboard_channel=int(getattr(channel, "id", 0) or 0) == int(settings.channel_id),
        source_nsfw=bool(getattr(channel, "nsfw", False)),
        starboard_nsfw=bool(getattr(starboard_channel, "nsfw", False)) if starboard_channel is not None else False,
        source_channel_id=int(getattr(channel, "id", 0) or 0),
    )
    if decision.action == "skip":
        return "skip"
    if starboard_channel is None:
        logger.warning("starboard channel missing guild=%s channel=%s", guild_id, settings.channel_id)
        return "skip"
    if decision.action == "delete":
        try:
            post = await starboard_channel.fetch_message(int(existing["starboard_message_id"]))
            await post.delete()
        except Exception as exc:  # already gone / no permission: still drop the mapping
            logger.warning("starboard delete failed guild=%s message=%s: %s", guild_id, message.id, type(exc).__name__)
        try:
            await delete_post_mapping(guild_id, int(message.id))
        except StarboardUnavailable:
            pass
        return "delete"
    if decision.action == "edit":
        try:
            post = await starboard_channel.fetch_message(int(existing["starboard_message_id"]))
            await post.edit(
                content=starboard_content(settings, count),
                embed=build_starboard_embed(message, settings, count),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await update_count(guild_id, int(message.id), count)
        except Exception as exc:  # missing post / permissions: fail quietly
            logger.warning("starboard edit failed guild=%s message=%s: %s", guild_id, message.id, type(exc).__name__)
        return "edit"
    # post: claim first so concurrent events can never double-post
    try:
        if not await claim_post(
            guild_id, int(message.id), int(getattr(channel, "id", 0) or 0), count,
            author_id=int(getattr(message.author, "id", 0) or 0),
        ):
            return "skip"  # another event claimed it first
    except StarboardUnavailable:
        return "skip"
    try:
        post = await starboard_channel.send(
            content=starboard_content(settings, count),
            embed=build_starboard_embed(message, settings, count),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception as exc:
        logger.warning("starboard post failed guild=%s message=%s: %s", guild_id, message.id, type(exc).__name__)
        await release_post(guild_id, int(message.id))
        return "skip"
    try:
        await complete_post(guild_id, int(message.id), int(post.id), count)
    except StarboardUnavailable:
        pass
    return "post"


async def _handle_payload(bot: Any, payload: Any) -> None:
    guild_id = getattr(payload, "guild_id", None)
    if guild_id is None:
        return  # DM reaction
    try:
        config = await get_guild_config(int(guild_id))
    except Exception:
        return
    settings = settings_from_config(config)
    if not settings.enabled or not settings.channel_id:
        return
    if not emoji_matches(getattr(payload, "emoji", ""), settings.emoji):
        return
    guild = bot.get_guild(int(guild_id)) if hasattr(bot, "get_guild") else None
    if guild is None:
        return
    channel = guild.get_channel(int(payload.channel_id))
    if channel is None:
        return
    if int(payload.channel_id) == int(settings.channel_id):
        return  # never star the starboard itself
    try:
        message = await channel.fetch_message(int(payload.message_id))
    except Exception as exc:
        logger.warning("starboard fetch failed guild=%s message=%s: %s", guild_id, payload.message_id, type(exc).__name__)
        return
    if bool(getattr(message.author, "bot", False)):
        return
    await sync_starboard(bot, guild, channel, message, settings)


async def on_raw_reaction_add(bot: Any, payload: Any) -> None:
    try:
        await _handle_payload(bot, payload)
    except Exception as exc:  # never break other event handling
        logger.warning("starboard reaction-add failed: %s", type(exc).__name__)


async def on_raw_reaction_remove(bot: Any, payload: Any) -> None:
    try:
        await _handle_payload(bot, payload)
    except Exception as exc:
        logger.warning("starboard reaction-remove failed: %s", type(exc).__name__)


def _add_listener(bot: Any, name: str, handler: Any) -> None:
    # discord.py raw payload events are dispatched via bot.add_listener
    # with a wrapper that receives (payload,); other listeners in this
    # codebase receive the bot explicitly, so adapt here.
    async def _wrapper(payload: Any, _handler: Any = handler, _bot: Any = bot) -> None:
        await _handler(_bot, payload)

    _wrapper.__name__ = f"starboard_{name}"
    bot.add_listener(_wrapper, name)


def install_starboard_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_starboard_installed", False)):
        _INSTALLED = True
        return True
    _add_listener(bot, "on_raw_reaction_add", on_raw_reaction_add)
    _add_listener(bot, "on_raw_reaction_remove", on_raw_reaction_remove)
    bot._dank_starboard_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "build_starboard_embed", "install_starboard_runtime",
    "on_raw_reaction_add", "on_raw_reaction_remove", "starboard_content",
    "sync_starboard",
]
