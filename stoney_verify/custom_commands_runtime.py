from __future__ import annotations

"""Custom commands + autoresponders runtime: the on_message listener (G10).

Loop-proofing and spam-proofing, all enforced here and in the service:

* the bot NEVER answers its own messages, other bots, or DMs;
* a message that fires a custom command never also fires an
  autoresponder (command wins — one message, at most one reply);
* custom commands carry a per-command, per-member cooldown;
* autoresponders carry a per-responder, per-CHANNEL cooldown
  (default 60s), so a busy channel can never make one spam;
* every reply is rendered through the service (three variables only)
  and sent with ``AllowedMentions.none()`` — a saved reply can never
  ping @everyone, @here, a role, or a member;
* the persisted use counter ({count}) is bumped and saved BEFORE the
  reply is sent, so the number in the reply is the real new total and
  a send failure never double-counts on a retry of the same message.

Cooldown state is in-memory on purpose: it is anti-spam timing, not
server data — a restart simply resets the timers. Counters are the
durable part and live in the guild config. Every failure is swallowed
after a warning: this listener must never break other event handling.
"""

import logging
import time
from typing import Any, Optional

import discord

from .custom_commands_service import (
    SETTINGS_KEY,
    bump_command,
    bump_responder,
    match_command,
    match_responder,
    render_text,
    settings_from_config,
    settings_payload,
)
from .guild_config import get_guild_config, upsert_guild_config

logger = logging.getLogger(__name__)

_INSTALLED = False

# (guild_id, command_name, user_id) -> last fire time (monotonic)
_command_last: dict[tuple[int, str, int], float] = {}
# (guild_id, responder_keyword_lower, channel_id) -> last fire time
_responder_last: dict[tuple[int, str, int], float] = {}


def _on_cooldown(store: dict, key: tuple, cooldown_seconds: int, now: float) -> bool:
    if cooldown_seconds <= 0:
        return False
    last = store.get(key)
    return last is not None and (now - float(last)) < float(cooldown_seconds)


async def _save_settings(guild_id: int, settings: Any) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


async def handle_message(bot: Any, message: Any, *, now: Optional[float] = None) -> str:
    """One message pass. Returns a short outcome string:
    "command" / "responder" / "skip:<reason>". Never raises."""
    moment = time.monotonic() if now is None else float(now)
    guild = getattr(message, "guild", None)
    if guild is None:
        return "skip:dm"
    author = getattr(message, "author", None)
    if author is None or bool(getattr(author, "bot", False)):
        return "skip:bot"
    bot_user = getattr(bot, "user", None)
    if bot_user is not None and int(getattr(author, "id", 0) or 0) == int(getattr(bot_user, "id", 0) or 0):
        return "skip:self"
    content = str(getattr(message, "content", "") or "")
    if not content.strip():
        return "skip:empty"
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "skip:no_guild"
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return "skip:config"
    settings = settings_from_config(config)
    if not settings.commands and not settings.responders:
        return "skip:empty_settings"
    channel = getattr(message, "channel", None)
    channel_id = int(getattr(channel, "id", 0) or 0)
    user_id = int(getattr(author, "id", 0) or 0)
    user_name = str(getattr(author, "display_name", "") or getattr(author, "name", "") or "")
    server_name = str(getattr(guild, "name", "") or "")

    command = match_command(settings, content)
    if command is not None:
        key = (guild_id, command.name, user_id)
        if _on_cooldown(_command_last, key, int(command.cooldown_seconds), moment):
            return "skip:command_cooldown"
        updated = bump_command(settings, command.name)
        bumped = next(c for c in updated.commands if c.name == command.name)
        try:
            await _save_settings(guild_id, updated)
        except Exception:
            return "skip:save"
        _command_last[key] = moment
        text = render_text(command.text, user_name=user_name, server_name=server_name, count=bumped.count)
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            logger.warning("custom command send failed guild=%s: %s", guild_id, type(exc).__name__)
            return "skip:send"
        return "command"

    responder = match_responder(settings, content)
    if responder is not None:
        key = (guild_id, responder.keyword.lower(), channel_id)
        if _on_cooldown(_responder_last, key, int(responder.cooldown_seconds), moment):
            return "skip:responder_cooldown"
        updated = bump_responder(settings, responder.keyword)
        bumped = next(r for r in updated.responders if r.keyword.lower() == responder.keyword.lower())
        try:
            await _save_settings(guild_id, updated)
        except Exception:
            return "skip:save"
        _responder_last[key] = moment
        text = render_text(responder.text, user_name=user_name, server_name=server_name, count=bumped.count)
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            logger.warning("autoresponder send failed guild=%s: %s", guild_id, type(exc).__name__)
            return "skip:send"
        return "responder"

    return "skip:no_match"


async def on_message(bot: Any, message: Any) -> None:
    try:
        await handle_message(bot, message)
    except Exception as exc:  # never break other event handling
        logger.warning("custom commands message pass failed: %s", type(exc).__name__)


def install_custom_commands_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_custom_commands_installed", False)):
        _INSTALLED = True
        return True

    async def _wrapper(message: Any, _bot: Any = bot) -> None:
        await on_message(_bot, message)

    _wrapper.__name__ = "custom_commands_on_message"
    bot.add_listener(_wrapper, "on_message")
    bot._dank_custom_commands_installed = True
    _INSTALLED = True
    return True


__all__ = ["handle_message", "install_custom_commands_runtime", "on_message"]
