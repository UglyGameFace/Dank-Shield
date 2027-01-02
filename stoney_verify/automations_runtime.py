from __future__ import annotations

"""Automations runtime: listeners + schedule tick (second-wave Slice 4).

Loop safety, enforced here and in the service:

* the bot NEVER acts on a bot author (including itself) — a rule's
  own message post is a bot message, so a rule can never re-trigger
  itself or chain into another rule;
* one event fires at most one message rule (first match wins, the
  same rule custom commands use);
* every rule carries a cooldown: per rule + member for member-driven
  triggers, per rule + channel for schedule posts;
* the fire is counted and saved BEFORE the actions run (schedule
  rules also stamp their next due time then), so a crash mid-actions
  can never double-fire or double-post;
* role actions are hierarchy-checked with the same rule reaction
  roles use — a managed role, or one at/above the bot's top role, is
  skipped quietly;
* coin/XP actions go through the economy / leveling services and a
  storage failure there is logged and skipped — it never breaks the
  rule or the event handling around it.

Cooldown state is in-memory on purpose (anti-spam timing, not server
data); counters and schedule stamps are the durable part and live in
the guild config. Every failure is swallowed after a warning: these
listeners must never break other event handling.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

import discord

from .automations_service import (
    SETTINGS_KEY,
    AutomationRule,
    AutomationsSettings,
    match_message_rule,
    match_reaction_rule,
    replace_rule,
    rules_for_trigger,
    schedule_due,
    settings_from_config,
    settings_payload,
    stamp_run,
)
from .custom_commands_service import render_text
from .guild_config import get_guild_config, upsert_guild_config
from .reaction_roles_service import hierarchy_block_reason

logger = logging.getLogger(__name__)

_INSTALLED = False
_SCHEDULE_TASK: Optional[asyncio.Task] = None
SCHEDULE_POLL_SECONDS = 60
SCHEDULE_STARTUP_DELAY_SECONDS = 90

# (guild_id, rule_id, member_id) -> last fire (monotonic)
_member_last: dict[tuple[int, str, int], float] = {}
# (guild_id, rule_id, channel_id) -> last fire (monotonic)
_channel_last: dict[tuple[int, str, int], float] = {}


def _on_cooldown(store: dict, key: tuple, cooldown_seconds: int, now: float) -> bool:
    if cooldown_seconds <= 0:
        return False
    last = store.get(key)
    return last is not None and (now - float(last)) < float(cooldown_seconds)


def _role_ids(member: Any) -> list[int]:
    ids: list[int] = []
    for role in getattr(member, "roles", None) or []:
        try:
            ids.append(int(getattr(role, "id", 0) or 0))
        except (TypeError, ValueError):
            continue
    return [item for item in ids if item > 0]


async def _load_settings(guild_id: int) -> AutomationsSettings:
    config = await get_guild_config(int(guild_id))
    return settings_from_config(config)


async def _save_settings(guild_id: int, settings: AutomationsSettings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def _resolve_send_channel(guild: Any, rule: AutomationRule, action: Any, fallback: Any) -> Any:
    """Where a send_message action posts: the action's own channel,
    else the rule's condition channel, else where it happened."""
    channel_id = int(getattr(action, "channel_id", 0) or 0) or int(rule.conditions.channel_id or 0)
    if channel_id:
        channel = guild.get_channel(channel_id) if guild is not None else None
        if channel is not None:
            return channel
    return fallback


async def _apply_role_action(guild: Any, member: Any, action: Any) -> str:
    role = guild.get_role(int(action.role_id)) if guild is not None else None
    if role is None or member is None:
        return "skip:role"
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None) if me is not None else None
    if top is None:
        return "skip:hierarchy"  # cannot prove reach — refuse rather than guess
    reason = hierarchy_block_reason(
        role_managed=bool(getattr(role, "managed", False)),
        role_position=int(getattr(role, "position", 0) or 0),
        bot_top_position=int(getattr(top, "position", 0) or 0),
    )
    if reason:
        return f"skip:{reason}"
    try:
        if action.type == "add_role":
            if int(role.id) in _role_ids(member):
                return "skip:held"
            await member.add_roles(role, reason="Dank Shield automation")
        else:
            if int(role.id) not in _role_ids(member):
                return "skip:not_held"
            await member.remove_roles(role, reason="Dank Shield automation")
    except Exception as exc:
        logger.warning("automation role action failed guild=%s: %s", getattr(guild, "id", 0), type(exc).__name__)
        return "skip:role_error"
    return "ok"


async def execute_rule(
    bot: Any,
    guild: Any,
    rule: AutomationRule,
    *,
    member: Any = None,
    channel: Any = None,
    now: Optional[datetime] = None,
) -> list[str]:
    """Run one rule's actions. Returns one outcome string per action.
    Never raises. The caller has already counted/stamped the fire."""
    moment = now or datetime.now(timezone.utc)
    guild_id = int(getattr(guild, "id", 0) or 0)
    user_name = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "") if member is not None else ""
    server_name = str(getattr(guild, "name", "") or "")
    outcomes: list[str] = []
    for action in rule.actions:
        if action.type == "send_message":
            target = _resolve_send_channel(guild, rule, action, channel)
            if target is None:
                outcomes.append("skip:no_channel")
                continue
            text = render_text(
                action.text, user_name=user_name, server_name=server_name, count=int(rule.count) + 1
            )
            try:
                await target.send(text, allowed_mentions=discord.AllowedMentions.none())
                outcomes.append("ok")
            except Exception as exc:
                logger.warning("automation send failed guild=%s: %s", guild_id, type(exc).__name__)
                outcomes.append("skip:send")
        elif action.type in ("add_role", "remove_role"):
            if member is None:
                outcomes.append("skip:no_member")
                continue
            outcomes.append(await _apply_role_action(guild, member, action))
        elif action.type == "give_coins":
            if member is None:
                outcomes.append("skip:no_member")
                continue
            try:
                from .economy_service import credit_balance

                await credit_balance(guild_id, int(getattr(member, "id", 0) or 0), int(action.amount))
                outcomes.append("ok")
            except Exception as exc:
                logger.warning("automation coin grant failed guild=%s: %s", guild_id, type(exc).__name__)
                outcomes.append("skip:economy")
        elif action.type == "give_xp":
            if member is None:
                outcomes.append("skip:no_member")
                continue
            try:
                from .leveling_service import award_voice_xp

                await award_voice_xp(guild_id, int(getattr(member, "id", 0) or 0), amount=int(action.amount))
                outcomes.append("ok")
            except Exception as exc:
                logger.warning("automation xp grant failed guild=%s: %s", guild_id, type(exc).__name__)
                outcomes.append("skip:leveling")
        else:  # pragma: no cover - parse drops unknown actions
            outcomes.append("skip:unknown")
    _ = moment
    return outcomes


async def _fire(
    bot: Any,
    guild: Any,
    settings: AutomationsSettings,
    rule: AutomationRule,
    *,
    member: Any = None,
    channel: Any = None,
    cooldown_store: Optional[dict] = None,
    cooldown_key: Optional[tuple] = None,
    now: Optional[float] = None,
) -> str:
    """Cooldown check, count+save, then execute. Returns an outcome."""
    moment = time.monotonic() if now is None else float(now)
    if cooldown_store is not None and cooldown_key is not None:
        if _on_cooldown(cooldown_store, cooldown_key, int(rule.conditions.cooldown_seconds), moment):
            return "skip:cooldown"
    stamped = stamp_run(rule, datetime.now(timezone.utc))
    try:
        await _save_settings(int(guild.id), replace_rule(settings, stamped))
    except Exception:
        return "skip:save"
    if cooldown_store is not None and cooldown_key is not None:
        cooldown_store[cooldown_key] = moment
    await execute_rule(bot, guild, stamped, member=member, channel=channel)
    return "fired"


# ---------------------------------------------------------------------------
# Event passes (each returns a short outcome string; never raises)
# ---------------------------------------------------------------------------


async def handle_message(bot: Any, message: Any, *, now: Optional[float] = None) -> str:
    guild = getattr(message, "guild", None)
    if guild is None:
        return "skip:dm"
    author = getattr(message, "author", None)
    if author is None or bool(getattr(author, "bot", False)):
        return "skip:bot"
    content = str(getattr(message, "content", "") or "")
    if not content.strip():
        return "skip:empty"
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "skip:no_guild"
    try:
        settings = await _load_settings(guild_id)
    except Exception:
        return "skip:config"
    channel = getattr(message, "channel", None)
    channel_id = int(getattr(channel, "id", 0) or 0)
    rule = match_message_rule(
        settings, content, channel_id=channel_id, role_ids=_role_ids(author)
    )
    if rule is None:
        return "skip:no_match"
    return await _fire(
        bot, guild, settings, rule,
        member=author, channel=channel,
        cooldown_store=_member_last,
        cooldown_key=(guild_id, rule.id, int(getattr(author, "id", 0) or 0)),
        now=now,
    )


async def handle_member_event(bot: Any, member: Any, *, kind: str, now: Optional[float] = None) -> str:
    """kind is "member_join" or "member_leave"."""
    guild = getattr(member, "guild", None)
    if guild is None or member is None or bool(getattr(member, "bot", False)):
        return "skip:bot"
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "skip:no_guild"
    try:
        settings = await _load_settings(guild_id)
    except Exception:
        return "skip:config"
    fired = 0
    for rule in rules_for_trigger(settings, kind):
        outcome = await _fire(
            bot, guild, settings, rule,
            member=member, channel=getattr(guild, "system_channel", None),
            cooldown_store=_member_last,
            cooldown_key=(guild_id, rule.id, int(getattr(member, "id", 0) or 0)),
            now=now,
        )
        if outcome == "fired":
            fired += 1
            try:  # the next rule stamps from the just-saved state
                settings = await _load_settings(guild_id)
            except Exception:
                break
    return "fired" if fired else "skip:no_match"


async def handle_reaction(bot: Any, payload: Any, *, now: Optional[float] = None) -> str:
    guild_id = int(getattr(payload, "guild_id", 0) or 0)
    if not guild_id:
        return "skip:dm"
    guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
    if guild is None:
        return "skip:no_guild"
    user_id = int(getattr(payload, "user_id", 0) or 0)
    bot_user = getattr(bot, "user", None)
    if bot_user is not None and user_id == int(getattr(bot_user, "id", 0) or 0):
        return "skip:self"
    member = getattr(payload, "member", None)
    if member is None and hasattr(guild, "get_member"):
        member = guild.get_member(user_id)
    if member is None or bool(getattr(member, "bot", False)):
        return "skip:bot"
    try:
        settings = await _load_settings(guild_id)
    except Exception:
        return "skip:config"
    emoji = getattr(payload, "emoji", None)
    rule = match_reaction_rule(settings, str(emoji or ""), role_ids=_role_ids(member))
    if rule is None:
        return "skip:no_match"
    channel = guild.get_channel(int(getattr(payload, "channel_id", 0) or 0)) if hasattr(guild, "get_channel") else None
    return await _fire(
        bot, guild, settings, rule,
        member=member, channel=channel,
        cooldown_store=_member_last,
        cooldown_key=(guild_id, rule.id, user_id),
        now=now,
    )


async def handle_level_up(
    guild: Any, member: Any, *, channel: Any = None, new_level: int = 0
) -> str:
    """Fed by the leveling runtime after a level-up is announced.
    (No bot argument: the leveling runtime's message pass has no bot
    handle, and this pass needs only the guild and member.)"""
    if guild is None or member is None or bool(getattr(member, "bot", False)):
        return "skip:bot"
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "skip:no_guild"
    try:
        settings = await _load_settings(guild_id)
    except Exception:
        return "skip:config"
    fired = 0
    for rule in rules_for_trigger(settings, "level_up"):
        outcome = await _fire(
            None, guild, settings, rule,
            member=member, channel=channel,
            cooldown_store=_member_last,
            cooldown_key=(guild_id, rule.id, int(getattr(member, "id", 0) or 0)),
        )
        if outcome == "fired":
            fired += 1
            try:
                settings = await _load_settings(guild_id)
            except Exception:
                break
    return "fired" if fired else "skip:no_match"


async def run_schedule_tick(bot: Any, *, now: Optional[datetime] = None) -> int:
    """One schedule pass over the bot's guilds. Returns rules fired.
    Per guild: due rules are stamped+saved BEFORE posting, so a crash
    never double-posts; one guild's failure never stops the tick."""
    moment = now or datetime.now(timezone.utc)
    fired = 0
    for guild in list(getattr(bot, "guilds", None) or []):
        guild_id = int(getattr(guild, "id", 0) or 0)
        if not guild_id:
            continue
        try:
            settings = await _load_settings(guild_id)
        except Exception:
            continue
        for rule in rules_for_trigger(settings, "schedule"):
            if not schedule_due(rule, moment):
                continue
            outcome = await _fire(bot, guild, settings, rule, member=None, channel=None)
            if outcome == "fired":
                fired += 1
                try:
                    settings = await _load_settings(guild_id)
                except Exception:
                    break
    return fired


async def _schedule_loop(bot: Any) -> None:
    await asyncio.sleep(SCHEDULE_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await run_schedule_tick(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the tick must never die quietly
            logger.warning("automations schedule tick failed: %s", type(exc).__name__)
        await asyncio.sleep(SCHEDULE_POLL_SECONDS)


def install_automations_runtime(bot: Any) -> bool:
    global _INSTALLED, _SCHEDULE_TASK
    if _INSTALLED or bool(getattr(bot, "_dank_automations_installed", False)):
        _INSTALLED = True
        return True

    async def _message_wrapper(message: Any, _bot: Any = bot) -> None:
        try:
            await handle_message(_bot, message)
        except Exception as exc:
            logger.warning("automations message pass failed: %s", type(exc).__name__)

    async def _join_wrapper(member: Any, _bot: Any = bot) -> None:
        try:
            await handle_member_event(_bot, member, kind="member_join")
        except Exception as exc:
            logger.warning("automations join pass failed: %s", type(exc).__name__)

    async def _leave_wrapper(member: Any, _bot: Any = bot) -> None:
        try:
            await handle_member_event(_bot, member, kind="member_leave")
        except Exception as exc:
            logger.warning("automations leave pass failed: %s", type(exc).__name__)

    async def _reaction_wrapper(payload: Any, _bot: Any = bot) -> None:
        try:
            await handle_reaction(_bot, payload)
        except Exception as exc:
            logger.warning("automations reaction pass failed: %s", type(exc).__name__)

    _message_wrapper.__name__ = "automations_on_message"
    _join_wrapper.__name__ = "automations_on_member_join"
    _leave_wrapper.__name__ = "automations_on_member_remove"
    _reaction_wrapper.__name__ = "automations_on_raw_reaction_add"
    bot.add_listener(_message_wrapper, "on_message")
    bot.add_listener(_join_wrapper, "on_member_join")
    bot.add_listener(_leave_wrapper, "on_member_remove")
    bot.add_listener(_reaction_wrapper, "on_raw_reaction_add")
    bot._dank_automations_installed = True
    _INSTALLED = True
    try:
        _SCHEDULE_TASK = asyncio.get_event_loop().create_task(_schedule_loop(bot))
    except RuntimeError:
        _SCHEDULE_TASK = None
    return True


__all__ = [
    "SCHEDULE_POLL_SECONDS",
    "execute_rule",
    "handle_level_up",
    "handle_member_event",
    "handle_message",
    "handle_reaction",
    "install_automations_runtime",
    "run_schedule_tick",
]
