from __future__ import annotations

"""Automations snapshot + rule management for the dashboard queue
(second-wave Slice 4).

Rules live in the canonical guild config under ``automations_v1``
(see :mod:`stoney_verify.automations_service`), which the dashboard
cannot read or write directly, so — exactly like the leveling and
economy slices — it queues bot commands and this module does the
work with the guild in hand:

- ``build_automations_snapshot`` returns the parsed settings
  (serialized through the service's own payload builder, so every
  clamp and default matches what the bot runs), one plain-language
  line per rule, and the service's caps so the page can label its
  limits honestly.
- ``add_automation_rule`` validates the payload through the
  service's own ``rule_from_payload`` (the bot's validation is the
  only validation), writes through the one guild-config write path,
  then RE-READS the config and confirms the new rule is really
  there before the dashboard may say "saved".
- ``remove_automation_rule`` and ``set_automations_enabled`` follow
  the same write → re-read → verify shape.

Editing a rule is remove + re-add, the same plain rule the custom
commands panel uses.
"""

from typing import Any, Mapping

from .automations_service import (
    MAX_ACTIONS_PER_RULE,
    MAX_COINS_AMOUNT,
    MAX_RULES_PER_GUILD,
    MAX_SCHEDULE_MINUTES,
    MAX_XP_AMOUNT,
    MIN_SCHEDULE_MINUTES,
    SETTINGS_KEY,
    add_rule,
    describe_rule,
    remove_rule,
    rule_from_payload,
    rule_payload,
    settings_from_config,
    settings_payload,
    with_master_switch,
)
from .guild_config import get_guild_config, upsert_guild_config


async def _load(guild_id: int):
    config = await get_guild_config(int(guild_id))
    return settings_from_config(config)


async def _save(guild_id: int, settings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def _snapshot_dict(guild_id: int, settings) -> dict[str, Any]:
    return {
        "status": "ok",
        "guild_id": str(int(guild_id)),
        "settings": settings_payload(settings),
        "rules": [
            {**rule_payload(rule), "summary": describe_rule(rule)} for rule in settings.rules
        ],
        "limits": {
            "max_rules_per_guild": MAX_RULES_PER_GUILD,
            "max_actions_per_rule": MAX_ACTIONS_PER_RULE,
            "min_schedule_minutes": MIN_SCHEDULE_MINUTES,
            "max_schedule_minutes": MAX_SCHEDULE_MINUTES,
            "max_coins_amount": MAX_COINS_AMOUNT,
            "max_xp_amount": MAX_XP_AMOUNT,
        },
    }


async def build_automations_snapshot(guild: Any) -> dict[str, Any]:
    settings = await _load(int(guild.id))
    return _snapshot_dict(int(guild.id), settings)


async def add_automation_rule(guild: Any, raw_rule: Mapping[str, Any]) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    rule, error = rule_from_payload(raw_rule, [existing.id for existing in settings.rules])
    if rule is None:
        return {"status": "error", "error": error}
    updated, add_error = add_rule(settings, rule)
    if add_error == "cap":
        return {
            "status": "error",
            "error": f"This server already has the most rules it can hold ({MAX_RULES_PER_GUILD}). Remove one first.",
        }
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    if not any(existing.id == rule.id for existing in verified.rules):
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return {**_snapshot_dict(guild_id, verified), "added_rule_id": rule.id}


async def remove_automation_rule(guild: Any, rule_id: str) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    updated, removed = remove_rule(settings, str(rule_id or ""))
    if not removed:
        return {"status": "error", "error": "That rule isn't on this server anymore."}
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    if any(existing.id == str(rule_id).strip().lower() for existing in verified.rules):
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return _snapshot_dict(guild_id, verified)


async def set_automations_enabled(guild: Any, enabled: bool) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    await _save(guild_id, with_master_switch(settings, bool(enabled)))
    verified = await _load(guild_id)
    if bool(verified.enabled) != bool(enabled):
        return {"status": "error", "error": "That save didn't stick when I read it back — nothing was changed."}
    return _snapshot_dict(guild_id, verified)


__all__ = [
    "add_automation_rule",
    "build_automations_snapshot",
    "remove_automation_rule",
    "set_automations_enabled",
]
