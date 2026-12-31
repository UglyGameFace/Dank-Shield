from __future__ import annotations

"""Custom commands + autoresponders: storage shape and pure decisions (G10).

Boringly simple, on purpose (deepening audit §8 G10, against Carl
TagScript / MEE6): staff save a fixed plain-text reply, members trigger
it, and the only "language" is three variables — ``{user}``,
``{server}``, ``{count}``. There is NO code execution and NO template
engine: an unknown ``{variable}`` is refused at save time with a plain
message, so a saved reply can never surprise anyone later.

Storage is the canonical guild config under the single key
``custom_commands_v1`` — one source of truth, the same pattern
reaction roles / starboard / leveling use. The payload holds both
lists plus each item's persisted use counter::

    {"commands":   [{"name": "rules", "text": "...", "cooldown_seconds": 10, "count": 3}],
     "responders": [{"keyword": "invite link", "text": "...", "cooldown_seconds": 60, "count": 1}]}

* A custom command fires when a message IS its trigger: ``!name`` on
  its own or followed by a space and anything (the extra words are
  ignored — the reply is fixed text). Matching is case-insensitive.
* An autoresponder fires when a message CONTAINS its keyword/phrase
  (case-insensitive substring).
* A message that fires a custom command never also fires a responder
  (command wins) — one message, at most one reply, so the two can
  never chain or loop off each other.

Mention safety: every reply is sent with ``AllowedMentions.none()``
AND the rendered text is neutralised first (``@everyone`` / ``@here``
and raw ``<@...>`` mention markup are defused), so a saved reply can
never ping anyone — not even if staff typed a ping into it.
``{user}`` substitutes the member's DISPLAY NAME (plain text), never
a mention, so it cannot ping either.
"""

import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

SETTINGS_KEY = "custom_commands_v1"
MAX_COMMANDS_PER_GUILD = 25
MAX_RESPONDERS_PER_GUILD = 25
MAX_NAME_LENGTH = 32
MAX_KEYWORD_LENGTH = 100
MAX_TEXT_LENGTH = 1000
DEFAULT_COMMAND_COOLDOWN_SECONDS = 10
DEFAULT_RESPONDER_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 3600

ALLOWED_VARIABLES = ("user", "server", "count")

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_VARIABLE_RE = re.compile(r"\{([^{}]*)\}")
_MENTION_MARKUP_RE = re.compile(r"<@[!&]?\d+>|<#\d+>")
_ZWSP = "​"


def clean_name(value: Any) -> str:
    """Normalised command name: lower-case, no leading ``!``, trimmed."""
    text = str(value or "").strip().lower()
    if text.startswith("!"):
        text = text[1:].strip()
    return text[:MAX_NAME_LENGTH]


def name_error(value: Any) -> str:
    """Plain reason a command name can't be used, or "" when it's fine."""
    name = clean_name(value)
    if not name:
        return "Give the command a name first (letters and numbers, like: rules)."
    if not _NAME_RE.match(name):
        return (
            "That name won't work. Use 2–32 letters, numbers, dashes or "
            "underscores, starting with a letter or number — no spaces."
        )
    return ""


def clean_keyword(value: Any) -> str:
    return str(value or "").strip()[:MAX_KEYWORD_LENGTH]


def clean_text(value: Any) -> str:
    return str(value or "").strip()[:MAX_TEXT_LENGTH]


def unknown_variables(text: Any) -> list[str]:
    """``{...}`` names in the text that are not one of the three
    supported variables. Save-time validation refuses these plainly
    instead of guessing what they meant."""
    found: list[str] = []
    for match in _VARIABLE_RE.finditer(str(text or "")):
        name = match.group(1).strip().lower()
        if name not in ALLOWED_VARIABLES and name not in found:
            found.append(name)
    return found


def clean_cooldown(value: Any, default: int) -> int:
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return int(default)
    return max(0, min(int(seconds), MAX_COOLDOWN_SECONDS))


def _safe_count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class CustomCommand:
    name: str = ""
    text: str = ""
    cooldown_seconds: int = DEFAULT_COMMAND_COOLDOWN_SECONDS
    count: int = 0


@dataclass(frozen=True)
class AutoResponder:
    keyword: str = ""
    text: str = ""
    cooldown_seconds: int = DEFAULT_RESPONDER_COOLDOWN_SECONDS
    count: int = 0


@dataclass(frozen=True)
class CustomCommandsSettings:
    commands: tuple[CustomCommand, ...] = ()
    responders: tuple[AutoResponder, ...] = ()


def parse_settings(raw: Any) -> CustomCommandsSettings:
    """Settings from the stored payload. Bad rows are dropped, never
    fatal — a hand-edited or old payload just loses the broken row."""
    payload = raw if isinstance(raw, Mapping) else {}
    commands: list[CustomCommand] = []
    seen: set[str] = set()
    rows = payload.get("commands")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            name = clean_name(row.get("name"))
            text = clean_text(row.get("text"))
            if not name or not text or name_error(name) or name in seen:
                continue
            seen.add(name)
            commands.append(
                CustomCommand(
                    name=name,
                    text=text,
                    cooldown_seconds=clean_cooldown(row.get("cooldown_seconds"), DEFAULT_COMMAND_COOLDOWN_SECONDS),
                    count=_safe_count(row.get("count")),
                )
            )
            if len(commands) >= MAX_COMMANDS_PER_GUILD:
                break
    responders: list[AutoResponder] = []
    seen_keywords: set[str] = set()
    rows = payload.get("responders")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            keyword = clean_keyword(row.get("keyword"))
            text = clean_text(row.get("text"))
            key = keyword.lower()
            if not keyword or not text or key in seen_keywords:
                continue
            seen_keywords.add(key)
            responders.append(
                AutoResponder(
                    keyword=keyword,
                    text=text,
                    cooldown_seconds=clean_cooldown(row.get("cooldown_seconds"), DEFAULT_RESPONDER_COOLDOWN_SECONDS),
                    count=_safe_count(row.get("count")),
                )
            )
            if len(responders) >= MAX_RESPONDERS_PER_GUILD:
                break
    return CustomCommandsSettings(commands=tuple(commands), responders=tuple(responders))


def settings_from_config(config: Mapping[str, Any] | None) -> CustomCommandsSettings:
    if not isinstance(config, Mapping):
        return CustomCommandsSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def settings_payload(settings: CustomCommandsSettings) -> dict[str, Any]:
    return {
        "commands": [
            {
                "name": c.name,
                "text": c.text,
                "cooldown_seconds": int(c.cooldown_seconds),
                "count": int(c.count),
            }
            for c in settings.commands
        ],
        "responders": [
            {
                "keyword": r.keyword,
                "text": r.text,
                "cooldown_seconds": int(r.cooldown_seconds),
                "count": int(r.count),
            }
            for r in settings.responders
        ],
    }


def add_command(
    settings: CustomCommandsSettings, new: CustomCommand
) -> tuple[CustomCommandsSettings, str]:
    """Add a command. Returns (settings, error): "" on success,
    "duplicate" when the name is taken, "cap" at the per-server max.
    (Editing is remove + re-add — the panel says so.)"""
    if any(c.name == new.name for c in settings.commands):
        return settings, "duplicate"
    if len(settings.commands) >= MAX_COMMANDS_PER_GUILD:
        return settings, "cap"
    return (
        CustomCommandsSettings(commands=settings.commands + (new,), responders=settings.responders),
        "",
    )


def remove_command(
    settings: CustomCommandsSettings, name: str
) -> tuple[CustomCommandsSettings, bool]:
    target = clean_name(name)
    out = tuple(c for c in settings.commands if c.name != target)
    return (
        CustomCommandsSettings(commands=out, responders=settings.responders),
        len(out) != len(settings.commands),
    )


def add_responder(
    settings: CustomCommandsSettings, new: AutoResponder
) -> tuple[CustomCommandsSettings, str]:
    """Add a responder. Returns (settings, error): "" / "duplicate"
    (same keyword, case-insensitive) / "cap"."""
    if any(r.keyword.lower() == new.keyword.lower() for r in settings.responders):
        return settings, "duplicate"
    if len(settings.responders) >= MAX_RESPONDERS_PER_GUILD:
        return settings, "cap"
    return (
        CustomCommandsSettings(commands=settings.commands, responders=settings.responders + (new,)),
        "",
    )


def remove_responder(
    settings: CustomCommandsSettings, keyword: str
) -> tuple[CustomCommandsSettings, bool]:
    target = clean_keyword(keyword).lower()
    out = tuple(r for r in settings.responders if r.keyword.lower() != target)
    return (
        CustomCommandsSettings(commands=settings.commands, responders=out),
        len(out) != len(settings.responders),
    )


def match_command(settings: CustomCommandsSettings, content: Any) -> Optional[CustomCommand]:
    """The command a message triggers, or None. The message must BE
    the trigger: ``!name`` alone or ``!name`` + space + anything."""
    text = str(content or "").strip()
    if not text.startswith("!"):
        return None
    head = text[1:].split(None, 1)[0].lower() if text[1:].strip() else ""
    if not head:
        return None
    for command in settings.commands:
        if command.name == head:
            return command
    return None


def match_responder(settings: CustomCommandsSettings, content: Any) -> Optional[AutoResponder]:
    """The first responder whose keyword appears in the message
    (case-insensitive substring), or None."""
    text = str(content or "").lower()
    if not text:
        return None
    for responder in settings.responders:
        if responder.keyword and responder.keyword.lower() in text:
            return responder
    return None


def sanitise_mentions(text: str) -> str:
    """Defuse anything in a saved reply that could ping: literal
    @everyone / @here and raw mention markup get a zero-width space,
    so the words still read the same but Discord sees no mention.
    Replies are ALSO sent with AllowedMentions.none() — this is the
    second lock on the same door."""
    out = _MENTION_MARKUP_RE.sub(lambda m: "<@" + _ZWSP + m.group(0)[2:], str(text or ""))
    out = out.replace("@everyone", "@" + _ZWSP + "everyone")
    out = out.replace("@here", "@" + _ZWSP + "here")
    return out


def render_text(text: str, *, user_name: str, server_name: str, count: int) -> str:
    """Substitute the three variables, then sanitise mentions.

    ``{user}`` is the member's display name as PLAIN TEXT — never a
    mention — so a reply can never ping the member who triggered it.
    Unknown variables are refused at save time; any that somehow
    survive are left exactly as typed.
    """
    def _sub(match: re.Match[str]) -> str:
        name = match.group(1).strip().lower()
        if name == "user":
            return str(user_name or "")
        if name == "server":
            return str(server_name or "")
        if name == "count":
            return str(int(count))
        return match.group(0)

    return sanitise_mentions(_VARIABLE_RE.sub(_sub, str(text or "")))


def bump_command(settings: CustomCommandsSettings, name: str) -> CustomCommandsSettings:
    target = clean_name(name)
    return CustomCommandsSettings(
        commands=tuple(
            CustomCommand(c.name, c.text, c.cooldown_seconds, c.count + 1) if c.name == target else c
            for c in settings.commands
        ),
        responders=settings.responders,
    )


def bump_responder(settings: CustomCommandsSettings, keyword: str) -> CustomCommandsSettings:
    target = clean_keyword(keyword).lower()
    return CustomCommandsSettings(
        commands=settings.commands,
        responders=tuple(
            AutoResponder(r.keyword, r.text, r.cooldown_seconds, r.count + 1)
            if r.keyword.lower() == target
            else r
            for r in settings.responders
        ),
    )


__all__ = [
    "ALLOWED_VARIABLES",
    "DEFAULT_COMMAND_COOLDOWN_SECONDS",
    "DEFAULT_RESPONDER_COOLDOWN_SECONDS",
    "MAX_COMMANDS_PER_GUILD",
    "MAX_COOLDOWN_SECONDS",
    "MAX_KEYWORD_LENGTH",
    "MAX_NAME_LENGTH",
    "MAX_RESPONDERS_PER_GUILD",
    "MAX_TEXT_LENGTH",
    "SETTINGS_KEY",
    "AutoResponder",
    "CustomCommand",
    "CustomCommandsSettings",
    "add_command",
    "add_responder",
    "bump_command",
    "bump_responder",
    "clean_cooldown",
    "clean_keyword",
    "clean_name",
    "clean_text",
    "match_command",
    "match_responder",
    "name_error",
    "parse_settings",
    "remove_command",
    "remove_responder",
    "render_text",
    "sanitise_mentions",
    "settings_from_config",
    "settings_payload",
    "unknown_variables",
]
