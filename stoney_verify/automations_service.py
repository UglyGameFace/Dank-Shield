from __future__ import annotations

"""Automations: trigger → condition → action rules (second-wave Slice 4).

Boringly simple, on purpose — the anti-TagScript. A rule is one
trigger, a small set of conditions, and up to three actions picked
from a short list. There is NO scripting, NO template engine beyond
the three fill-ins custom commands already use ({user}, {server},
{count}), and NO way for a rule to fire another rule: the bot never
acts on bot messages, and every rule carries a cooldown.

What already existed and is NOT rebuilt here (Slice 4 audit):

* custom commands + autoresponders (G10) — a keyword message gets one
  fixed reply. Still the right tool for a plain fixed reply; this
  module is for when the reply needs company (a role, coins, XP) or
  the trigger is not a message at all.
* welcome/leave posts, leveling announcements + role rewards,
  reaction roles, Embed Studio one-shot scheduled posts — each keeps
  its own system; automations sit beside them, not over them.

Storage is the canonical guild config under the single key
``automations_v1`` — the same pattern custom commands / leveling /
starboard use, so there is no new table and no migration::

    {"enabled": true,
     "rules": [{"id": "welcome-boost", "name": "Welcome boost",
                "enabled": true,
                "trigger": {"type": "member_join"},
                "conditions": {"channel_id": 0, "require_role_id": 0,
                               "cooldown_seconds": 0},
                "actions": [{"type": "send_message", "text": "...",
                             "channel_id": 0},
                            {"type": "give_coins", "amount": 100}],
                "count": 0, "last_run_at": ""}]}

Triggers: ``message_keyword`` (keyword substring, like an
autoresponder), ``member_join``, ``member_leave``, ``reaction_add``
(emoji match on any message), ``schedule`` (every N minutes),
``level_up`` (a member's level rises — fed by the leveling runtime).

Actions: ``send_message`` (channel_id 0 = where it happened, or the
condition channel), ``add_role`` / ``remove_role`` (hierarchy-checked
at run time), ``give_coins`` (economy service), ``give_xp`` (the
leveling voice-grant path, so it never touches the chat-XP cooldown).

Loop safety lives in the runtime; the pure decisions that can be
tested without Discord (parsing, validation, matching, cooldown and
schedule due checks) live here.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from .custom_commands_service import clean_cooldown, clean_keyword, clean_text, unknown_variables

SETTINGS_KEY = "automations_v1"
MAX_RULES_PER_GUILD = 25
MAX_ACTIONS_PER_RULE = 3
MAX_NAME_LENGTH = 40
MAX_EMOJI_LENGTH = 100
DEFAULT_COOLDOWN_SECONDS = 60
MIN_SCHEDULE_MINUTES = 15
MAX_SCHEDULE_MINUTES = 10080  # one week
MAX_COINS_AMOUNT = 100000
MAX_XP_AMOUNT = 1000

TRIGGER_TYPES = (
    "message_keyword",
    "member_join",
    "member_leave",
    "reaction_add",
    "schedule",
    "level_up",
)
ACTION_TYPES = ("send_message", "add_role", "remove_role", "give_coins", "give_xp")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return int(default)


def _safe_id(value: Any) -> int:
    number = _safe_int(value, 0)
    return number if number > 0 else 0


def clean_name(value: Any) -> str:
    return str(value or "").strip()[:MAX_NAME_LENGTH]


def make_rule_id(name: str, existing: Sequence[str]) -> str:
    """Slug id from the rule name, made unique with a -2, -3 suffix."""
    base = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-_")
    if not base:
        base = "rule"
    if len(base) < 2:
        base = base + "-rule"
    base = base[:MAX_NAME_LENGTH]
    taken = {str(item) for item in existing}
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base[: MAX_NAME_LENGTH - 3]}-{suffix}"
        suffix += 1
    return candidate


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Trigger:
    type: str = "message_keyword"
    keyword: str = ""
    emoji: str = ""
    interval_minutes: int = 0


@dataclass(frozen=True)
class Conditions:
    channel_id: int = 0
    require_role_id: int = 0
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS


@dataclass(frozen=True)
class Action:
    type: str = "send_message"
    text: str = ""
    channel_id: int = 0
    role_id: int = 0
    amount: int = 0


@dataclass(frozen=True)
class AutomationRule:
    id: str = ""
    name: str = ""
    enabled: bool = True
    trigger: Trigger = field(default_factory=Trigger)
    conditions: Conditions = field(default_factory=Conditions)
    actions: tuple[Action, ...] = ()
    count: int = 0
    last_run_at: str = ""


@dataclass(frozen=True)
class AutomationsSettings:
    enabled: bool = True
    rules: tuple[AutomationRule, ...] = ()


# ---------------------------------------------------------------------------
# Parsing (bad rows are dropped, never fatal — same rule as G10)
# ---------------------------------------------------------------------------


def _parse_trigger(raw: Any) -> Optional[Trigger]:
    if not isinstance(raw, Mapping):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    if kind not in TRIGGER_TYPES:
        return None
    keyword = clean_keyword(raw.get("keyword"))
    emoji = str(raw.get("emoji") or "").strip()[:MAX_EMOJI_LENGTH]
    interval = _safe_int(raw.get("interval_minutes"), 0)
    if kind == "message_keyword" and not keyword:
        return None
    if kind == "reaction_add" and not emoji:
        return None
    if kind == "schedule":
        if not (MIN_SCHEDULE_MINUTES <= interval <= MAX_SCHEDULE_MINUTES):
            return None
    else:
        interval = 0
    return Trigger(type=kind, keyword=keyword, emoji=emoji, interval_minutes=interval)


def _parse_conditions(raw: Any) -> Conditions:
    payload = raw if isinstance(raw, Mapping) else {}
    return Conditions(
        channel_id=_safe_id(payload.get("channel_id")),
        require_role_id=_safe_id(payload.get("require_role_id")),
        cooldown_seconds=clean_cooldown(payload.get("cooldown_seconds"), DEFAULT_COOLDOWN_SECONDS),
    )


def _parse_action(raw: Any) -> Optional[Action]:
    if not isinstance(raw, Mapping):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    if kind not in ACTION_TYPES:
        return None
    if kind == "send_message":
        text = clean_text(raw.get("text"))
        if not text or unknown_variables(text):
            return None
        return Action(type=kind, text=text, channel_id=_safe_id(raw.get("channel_id")))
    if kind in ("add_role", "remove_role"):
        role_id = _safe_id(raw.get("role_id"))
        if not role_id:
            return None
        return Action(type=kind, role_id=role_id)
    amount = _safe_int(raw.get("amount"), 0)
    cap = MAX_COINS_AMOUNT if kind == "give_coins" else MAX_XP_AMOUNT
    if not (1 <= amount <= cap):
        return None
    return Action(type=kind, amount=amount)


def _parse_rule(raw: Any) -> Optional[AutomationRule]:
    if not isinstance(raw, Mapping):
        return None
    rule_id = str(raw.get("id") or "").strip().lower()
    name = clean_name(raw.get("name"))
    trigger = _parse_trigger(raw.get("trigger"))
    if not rule_id or not _ID_RE.match(rule_id) or not name or trigger is None:
        return None
    actions: list[Action] = []
    rows = raw.get("actions")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            action = _parse_action(row)
            if action is not None:
                actions.append(action)
            if len(actions) >= MAX_ACTIONS_PER_RULE:
                break
    if not actions:
        return None
    count = _safe_int(raw.get("count"), 0)
    return AutomationRule(
        id=rule_id,
        name=name,
        enabled=bool(raw.get("enabled", True)),
        trigger=trigger,
        conditions=_parse_conditions(raw.get("conditions")),
        actions=tuple(actions),
        count=max(0, count),
        last_run_at=str(raw.get("last_run_at") or "")[:40],
    )


def parse_settings(raw: Any) -> AutomationsSettings:
    payload = raw if isinstance(raw, Mapping) else {}
    rules: list[AutomationRule] = []
    seen: set[str] = set()
    rows = payload.get("rules")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            rule = _parse_rule(row)
            if rule is None or rule.id in seen:
                continue
            seen.add(rule.id)
            rules.append(rule)
            if len(rules) >= MAX_RULES_PER_GUILD:
                break
    return AutomationsSettings(enabled=bool(payload.get("enabled", True)), rules=tuple(rules))


def settings_from_config(config: Mapping[str, Any] | None) -> AutomationsSettings:
    if not isinstance(config, Mapping):
        return AutomationsSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def rule_payload(rule: AutomationRule) -> dict[str, Any]:
    return {
        "id": rule.id,
        "name": rule.name,
        "enabled": bool(rule.enabled),
        "trigger": {
            "type": rule.trigger.type,
            "keyword": rule.trigger.keyword,
            "emoji": rule.trigger.emoji,
            "interval_minutes": int(rule.trigger.interval_minutes),
        },
        "conditions": {
            "channel_id": int(rule.conditions.channel_id),
            "require_role_id": int(rule.conditions.require_role_id),
            "cooldown_seconds": int(rule.conditions.cooldown_seconds),
        },
        "actions": [
            {
                "type": a.type,
                "text": a.text,
                "channel_id": int(a.channel_id),
                "role_id": int(a.role_id),
                "amount": int(a.amount),
            }
            for a in rule.actions
        ],
        "count": int(rule.count),
        "last_run_at": rule.last_run_at,
    }


def settings_payload(settings: AutomationsSettings) -> dict[str, Any]:
    return {
        "enabled": bool(settings.enabled),
        "rules": [rule_payload(rule) for rule in settings.rules],
    }


# ---------------------------------------------------------------------------
# Validation for new rules (plain reasons, save-time — never a surprise later)
# ---------------------------------------------------------------------------


def rule_from_payload(raw: Any, existing_ids: Sequence[str]) -> tuple[Optional[AutomationRule], str]:
    """Build a rule from an untrusted payload. Returns (rule, error):
    the rule and "" on success, or None and a plain reason."""
    if not isinstance(raw, Mapping):
        return None, "That rule didn't arrive in a usable shape."
    name = clean_name(raw.get("name"))
    if len(name) < 2:
        return None, "Give the rule a name first (at least 2 characters)."
    trigger = _parse_trigger(raw.get("trigger"))
    if trigger is None:
        kind = str((raw.get("trigger") or {}).get("type") or "").strip().lower() if isinstance(raw.get("trigger"), Mapping) else ""
        if kind == "message_keyword":
            return None, "A message rule needs the word or phrase that triggers it."
        if kind == "reaction_add":
            return None, "A reaction rule needs the emoji that triggers it."
        if kind == "schedule":
            return None, f"A schedule rule needs an interval between {MIN_SCHEDULE_MINUTES} and {MAX_SCHEDULE_MINUTES} minutes."
        return None, "Pick a trigger: a message word or phrase, a member joining or leaving, a reaction, a schedule, or a level up."
    conditions = _parse_conditions(raw.get("conditions"))
    actions: list[Action] = []
    rows = raw.get("actions")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            action = _parse_action(row)
            if action is None:
                kind = str(row.get("type") or "") if isinstance(row, Mapping) else ""
                if kind == "send_message":
                    bad = unknown_variables(clean_text(row.get("text"))) if isinstance(row, Mapping) else []
                    if bad:
                        return None, (
                            "That message uses fill-ins I don't know: "
                            + ", ".join("{" + item + "}" for item in bad)
                            + ". Only {user}, {server} and {count} work."
                        )
                    return None, "A send-a-message action needs the message text."
                if kind in ("add_role", "remove_role"):
                    return None, "A role action needs the role's ID."
                if kind in ("give_coins", "give_xp"):
                    cap = MAX_COINS_AMOUNT if kind == "give_coins" else MAX_XP_AMOUNT
                    return None, f"That amount won't work — use a whole number between 1 and {cap}."
                return None, "Pick an action: send a message, give or take a role, give coins, or give XP."
            actions.append(action)
            if len(actions) > MAX_ACTIONS_PER_RULE:
                return None, f"A rule can do at most {MAX_ACTIONS_PER_RULE} things."
    if not actions:
        return None, "Give the rule at least one thing to do: send a message, give or take a role, give coins, or give XP."
    if trigger.type == "schedule":
        has_home = any(
            a.type == "send_message" and (a.channel_id or conditions.channel_id) for a in actions
        )
        if not has_home:
            return None, "A schedule rule needs to know where to post: set a channel on its message action (or a rule channel)."
    rule = AutomationRule(
        id=make_rule_id(name, existing_ids),
        name=name,
        enabled=bool(raw.get("enabled", True)),
        trigger=trigger,
        conditions=conditions,
        actions=tuple(actions),
    )
    return rule, ""


def add_rule(
    settings: AutomationsSettings, new: AutomationRule
) -> tuple[AutomationsSettings, str]:
    """Add a rule. Returns (settings, error): "" or "cap"."""
    if len(settings.rules) >= MAX_RULES_PER_GUILD:
        return settings, "cap"
    return AutomationsSettings(enabled=settings.enabled, rules=settings.rules + (new,)), ""


def remove_rule(settings: AutomationsSettings, rule_id: str) -> tuple[AutomationsSettings, bool]:
    target = str(rule_id or "").strip().lower()
    out = tuple(rule for rule in settings.rules if rule.id != target)
    return AutomationsSettings(enabled=settings.enabled, rules=out), len(out) != len(settings.rules)


def set_rule_enabled(
    settings: AutomationsSettings, rule_id: str, enabled: bool
) -> tuple[AutomationsSettings, bool]:
    target = str(rule_id or "").strip().lower()
    changed = False
    rules = []
    for rule in settings.rules:
        if rule.id == target and bool(rule.enabled) != bool(enabled):
            rule = AutomationRule(
                id=rule.id, name=rule.name, enabled=bool(enabled), trigger=rule.trigger,
                conditions=rule.conditions, actions=rule.actions, count=rule.count,
                last_run_at=rule.last_run_at,
            )
            changed = True
        rules.append(rule)
    return AutomationsSettings(enabled=settings.enabled, rules=tuple(rules)), changed


def with_master_switch(settings: AutomationsSettings, enabled: bool) -> AutomationsSettings:
    return AutomationsSettings(enabled=bool(enabled), rules=settings.rules)


# ---------------------------------------------------------------------------
# Matching + due decisions (pure; the runtime does the Discord work)
# ---------------------------------------------------------------------------


def conditions_pass(
    rule: AutomationRule, *, channel_id: int = 0, role_ids: Sequence[int] = ()
) -> bool:
    """Channel + required-role conditions. Only consulted for
    member-driven triggers — schedule rules have no member, so the
    runtime never calls this for them (a required role on a schedule
    rule is simply inert)."""
    if rule.conditions.channel_id and int(channel_id or 0) != int(rule.conditions.channel_id):
        return False
    if rule.conditions.require_role_id:
        try:
            ids = {int(item) for item in role_ids}
        except (TypeError, ValueError):
            return False
        if int(rule.conditions.require_role_id) not in ids:
            return False
    return True


def match_message_rule(
    settings: AutomationsSettings, content: Any, *, channel_id: int = 0, role_ids: Sequence[int] = ()
) -> Optional[AutomationRule]:
    if not settings.enabled:
        return None
    text = str(content or "").lower()
    if not text:
        return None
    for rule in settings.rules:
        if not rule.enabled or rule.trigger.type != "message_keyword":
            continue
        if rule.trigger.keyword and rule.trigger.keyword.lower() in text:
            if conditions_pass(rule, channel_id=channel_id, role_ids=role_ids):
                return rule
    return None


def rules_for_trigger(settings: AutomationsSettings, trigger_type: str) -> tuple[AutomationRule, ...]:
    if not settings.enabled:
        return ()
    return tuple(
        rule for rule in settings.rules if rule.enabled and rule.trigger.type == trigger_type
    )


def match_reaction_rule(
    settings: AutomationsSettings, emoji: Any, *, role_ids: Sequence[int] = ()
) -> Optional[AutomationRule]:
    """Emoji match: a rule's emoji matches the reaction's string form
    (``⭐`` or ``:star:``-style custom ``<:name:id>``) or its bare name."""
    if not settings.enabled:
        return None
    raw = str(emoji or "").strip()
    if not raw:
        return None
    name = raw
    if raw.startswith("<") and raw.endswith(">"):
        parts = raw.strip("<>").split(":")
        if len(parts) >= 2:
            name = parts[-2]
    for rule in rules_for_trigger(settings, "reaction_add"):
        wanted = rule.trigger.emoji.strip()
        if wanted and (wanted == raw or wanted == name or wanted.strip(":") == name):
            if conditions_pass(rule, role_ids=role_ids):
                return rule
    return None


def schedule_due(rule: AutomationRule, now: datetime) -> bool:
    """A schedule rule is due when its interval has elapsed since the
    last claimed run. A rule that has never run is due immediately
    (its first post lands on the first tick, then the interval rules)."""
    if rule.trigger.type != "schedule" or not rule.enabled:
        return False
    if not rule.last_run_at:
        return True
    try:
        last = datetime.fromisoformat(rule.last_run_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    elapsed = (now - last).total_seconds()
    return elapsed >= int(rule.trigger.interval_minutes) * 60


def stamp_run(rule: AutomationRule, now: datetime) -> AutomationRule:
    """The rule after a fire: count + 1, and for schedule rules the
    run stamp the next due check reads. The runtime saves this BEFORE
    performing the actions, so a crash can never double-fire."""
    return AutomationRule(
        id=rule.id,
        name=rule.name,
        enabled=rule.enabled,
        trigger=rule.trigger,
        conditions=rule.conditions,
        actions=rule.actions,
        count=int(rule.count) + 1,
        last_run_at=now.astimezone(timezone.utc).isoformat() if rule.trigger.type == "schedule" else rule.last_run_at,
    )


def replace_rule(settings: AutomationsSettings, updated: AutomationRule) -> AutomationsSettings:
    return AutomationsSettings(
        enabled=settings.enabled,
        rules=tuple(updated if rule.id == updated.id else rule for rule in settings.rules),
    )


def describe_rule(rule: AutomationRule) -> str:
    """One plain line naming trigger, conditions and actions — used by
    the panel, the snapshot, and the help guide wording."""
    trigger = rule.trigger
    if trigger.type == "message_keyword":
        head = f"when a message contains “{trigger.keyword}”"
    elif trigger.type == "member_join":
        head = "when a member joins"
    elif trigger.type == "member_leave":
        head = "when a member leaves"
    elif trigger.type == "reaction_add":
        head = f"when someone reacts with {trigger.emoji}"
    elif trigger.type == "schedule":
        head = f"every {int(trigger.interval_minutes)} minutes"
    else:
        head = "when a member levels up"
    parts = []
    for action in rule.actions:
        if action.type == "send_message":
            parts.append("sends a message")
        elif action.type == "add_role":
            parts.append("gives a role")
        elif action.type == "remove_role":
            parts.append("takes a role")
        elif action.type == "give_coins":
            parts.append(f"gives {int(action.amount)} coins")
        elif action.type == "give_xp":
            parts.append(f"gives {int(action.amount)} XP")
    return head + " → " + (", ".join(parts) if parts else "does nothing")


__all__ = [
    "ACTION_TYPES",
    "DEFAULT_COOLDOWN_SECONDS",
    "MAX_ACTIONS_PER_RULE",
    "MAX_COINS_AMOUNT",
    "MAX_NAME_LENGTH",
    "MAX_RULES_PER_GUILD",
    "MAX_SCHEDULE_MINUTES",
    "MAX_XP_AMOUNT",
    "MIN_SCHEDULE_MINUTES",
    "SETTINGS_KEY",
    "TRIGGER_TYPES",
    "Action",
    "AutomationRule",
    "AutomationsSettings",
    "Conditions",
    "Trigger",
    "add_rule",
    "clean_name",
    "conditions_pass",
    "describe_rule",
    "make_rule_id",
    "match_message_rule",
    "match_reaction_rule",
    "parse_settings",
    "remove_rule",
    "replace_rule",
    "rule_from_payload",
    "rule_payload",
    "rules_for_trigger",
    "schedule_due",
    "set_rule_enabled",
    "settings_from_config",
    "settings_payload",
    "stamp_run",
    "with_master_switch",
]
