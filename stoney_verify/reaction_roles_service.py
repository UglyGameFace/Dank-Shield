from __future__ import annotations

"""Reaction roles: bindings, parsing, and pure decisions (G9).

A binding ties one emoji on one chosen message to one role: adding
that reaction grants the role, removing it takes the role away.

Storage is the canonical guild config under the single key
``reaction_roles_v1`` — a flat list of bindings, exactly the pattern
starboard / leveling / social-alerts settings use (one source of
truth, no new table, no migration). Each binding also carries the
two message-level options Carl-bot made standard:

* ``unique`` — reacting to one emoji on that message removes the
  member's other roles from that same message's set (one choice per
  message, e.g. pick-a-colour posts).
* ``lock_role_id`` — a member must already hold this role before any
  binding on that message will grant them anything.

The options live on every binding of a message and are kept in step
by :func:`add_binding` (a later add for the same message restates the
message's options for all of its bindings), so there is exactly one
effective setting per message and no second store to drift.

Hierarchy is decided here, purely: a role the bot may never touch
(managed/integration, or at/above the bot's own top role) yields a
plain reason string the panel can show and the runtime can skip on.
"""

import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

SETTINGS_KEY = "reaction_roles_v1"
MAX_BINDINGS_PER_GUILD = 50
MAX_EMOJI_LENGTH = 64

_MESSAGE_LINK_RE = re.compile(
    r"discord(?:app)?\.com/channels/(\d{1,25})/(\d{1,25})/(\d{5,25})"
)
_BARE_ID_RE = re.compile(r"^\s*(\d{15,25})\s*$")


def _safe_id(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def emoji_key(value: Any) -> str:
    """Stable comparison key for an emoji.

    Unicode emoji compare as themselves; custom emoji compare by id
    (``custom:<id>``) so a renamed custom emoji still matches its
    binding. Accepts strings (``<:name:id>`` / ``<a:name:id>`` /
    ``name:id``), discord ``PartialEmoji``-like objects (``.id``), or
    plain names.
    """
    ident = getattr(value, "id", None)
    if ident:
        return f"custom:{int(ident)}"
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("<") and text.endswith(">"):
        inner = text[1:-1]
        if inner.startswith("a:"):
            inner = inner[2:]
        parts = inner.rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit():
            return f"custom:{parts[1]}"
        return text
    # A bare "name:id" for a custom emoji.
    parts = text.rsplit(":", 1)
    if len(parts) == 2 and parts[1].isdigit() and parts[0]:
        return f"custom:{parts[1]}"
    return text


def clean_emoji(value: Any) -> str:
    """The display/stored form of an emoji, length-capped."""
    return str(value or "").strip()[:MAX_EMOJI_LENGTH]


def parse_message_ref(value: Any) -> tuple[int, int]:
    """Parse a message link or bare message ID.

    Returns ``(message_id, channel_id)``; channel_id is 0 when only a
    bare message ID was given (raw reaction events carry the channel,
    so bindings still work — the channel is only used to pre-place the
    reaction and to label the panel list). ``(0, 0)`` = unparseable.
    """
    text = str(value or "").strip()
    if not text:
        return (0, 0)
    link = _MESSAGE_LINK_RE.search(text)
    if link:
        return (int(link.group(3)), int(link.group(2)))
    bare = _BARE_ID_RE.match(text)
    if bare:
        return (int(bare.group(1)), 0)
    return (0, 0)


def parse_role_id(value: Any) -> Optional[int]:
    """Role ID from panel text: digits, or a ``<@&id>`` mention.

    Returns None for non-blank unparseable text, 0 for blank.
    """
    text = str(value or "").strip()
    if not text:
        return 0
    if text.startswith("<@&") and text.endswith(">"):
        text = text[3:-1]
    if text.isdigit():
        return int(text)
    return None


@dataclass(frozen=True)
class ReactionRoleBinding:
    message_id: int = 0
    channel_id: int = 0
    emoji: str = ""
    role_id: int = 0
    unique: bool = False
    lock_role_id: int = 0


def parse_bindings(raw: Any) -> list[ReactionRoleBinding]:
    """Bindings from the stored payload (``{"bindings": [...]}`` or a
    bare list). Bad rows are dropped, never fatal — a deleted message
    or role just makes its binding inert downstream."""
    rows: Any = raw.get("bindings") if isinstance(raw, Mapping) else raw
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return []
    bindings: list[ReactionRoleBinding] = []
    seen: set[tuple[int, str]] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        message_id = _safe_id(row.get("message_id"))
        role_id = _safe_id(row.get("role_id"))
        emoji = clean_emoji(row.get("emoji"))
        if not message_id or not role_id or not emoji:
            continue
        key = (message_id, emoji_key(emoji))
        if key in seen:
            continue
        seen.add(key)
        bindings.append(
            ReactionRoleBinding(
                message_id=message_id,
                channel_id=_safe_id(row.get("channel_id")),
                emoji=emoji,
                role_id=role_id,
                unique=row.get("unique") is True,
                lock_role_id=_safe_id(row.get("lock_role_id")),
            )
        )
        if len(bindings) >= MAX_BINDINGS_PER_GUILD:
            break
    return bindings


def bindings_from_config(config: Mapping[str, Any] | None) -> list[ReactionRoleBinding]:
    if not isinstance(config, Mapping):
        return []
    return parse_bindings(config.get(SETTINGS_KEY))


def bindings_payload(bindings: Sequence[ReactionRoleBinding]) -> dict[str, Any]:
    return {
        "bindings": [
            {
                "message_id": int(b.message_id),
                "channel_id": int(b.channel_id),
                "emoji": clean_emoji(b.emoji),
                "role_id": int(b.role_id),
                "unique": bool(b.unique),
                "lock_role_id": int(b.lock_role_id),
            }
            for b in bindings
        ]
    }


def find_binding(
    bindings: Sequence[ReactionRoleBinding], message_id: int, emoji: Any
) -> Optional[ReactionRoleBinding]:
    key = emoji_key(emoji)
    if not key:
        return None
    for binding in bindings:
        if int(binding.message_id) == int(message_id) and emoji_key(binding.emoji) == key:
            return binding
    return None


def bindings_for_message(
    bindings: Sequence[ReactionRoleBinding], message_id: int
) -> list[ReactionRoleBinding]:
    return [b for b in bindings if int(b.message_id) == int(message_id)]


def add_binding(
    bindings: Sequence[ReactionRoleBinding], new: ReactionRoleBinding
) -> tuple[list[ReactionRoleBinding], str]:
    """Add (or replace) a binding.

    Returns ``(bindings, error)`` where error is "" on success or
    "cap" when the guild is already at MAX_BINDINGS_PER_GUILD and this
    is a genuinely new binding. Re-adding the same message + emoji
    replaces that binding's role. The new binding's unique / lock
    options are message-level: they are applied to every binding on
    the same message so the message has exactly one setting.
    """
    key = (int(new.message_id), emoji_key(new.emoji))
    existing = {(int(b.message_id), emoji_key(b.emoji)) for b in bindings}
    if key not in existing and len(bindings) >= MAX_BINDINGS_PER_GUILD:
        return list(bindings), "cap"
    out: list[ReactionRoleBinding] = []
    for binding in bindings:
        if (int(binding.message_id), emoji_key(binding.emoji)) == key:
            continue  # replaced below
        if int(binding.message_id) == int(new.message_id):
            binding = ReactionRoleBinding(
                message_id=binding.message_id,
                channel_id=binding.channel_id or int(new.channel_id),
                emoji=binding.emoji,
                role_id=binding.role_id,
                unique=bool(new.unique),
                lock_role_id=int(new.lock_role_id),
            )
        out.append(binding)
    out.append(new)
    return out, ""


def remove_binding(
    bindings: Sequence[ReactionRoleBinding], message_id: int, emoji: Any
) -> tuple[list[ReactionRoleBinding], bool]:
    key = emoji_key(emoji)
    out = [
        b
        for b in bindings
        if not (int(b.message_id) == int(message_id) and emoji_key(b.emoji) == key)
    ]
    return out, len(out) != len(bindings)


def hierarchy_block_reason(
    *, role_managed: bool, role_position: int, bot_top_position: int
) -> str:
    """Plain reason a role can never be granted/removed by the bot,
    or "" when the hierarchy allows it. Strict: a role AT the bot's
    top role is already out of reach."""
    if role_managed:
        return "managed"
    if int(role_position) >= int(bot_top_position):
        return "hierarchy"
    return ""


def lock_satisfied(member_role_ids: Any, binding: ReactionRoleBinding) -> bool:
    """True when the member may use this binding: no lock role set, or
    the member already holds the lock role."""
    if not binding.lock_role_id:
        return True
    try:
        ids = {int(r) for r in (member_role_ids or ())}
    except (TypeError, ValueError):
        return False
    return int(binding.lock_role_id) in ids


__all__ = [
    "MAX_BINDINGS_PER_GUILD",
    "MAX_EMOJI_LENGTH",
    "SETTINGS_KEY",
    "ReactionRoleBinding",
    "add_binding",
    "bindings_for_message",
    "bindings_from_config",
    "bindings_payload",
    "clean_emoji",
    "emoji_key",
    "find_binding",
    "hierarchy_block_reason",
    "lock_satisfied",
    "parse_bindings",
    "parse_message_ref",
    "parse_role_id",
    "remove_binding",
]
