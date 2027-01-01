from __future__ import annotations

"""Member leveling / XP: storage, curve, and per-guild settings (G1).

Storage is one new PostgreSQL table, ``public.dank_member_levels`` (see
``postgres/migrations/202612300001_leveling.sql``), reached through the shared
``verification_reminder_postgres._connect`` helper exactly like the server
backup and action-center ledgers. Sync cores are wrapped in
``asyncio.to_thread``. A missing table raises :class:`LevelingUnavailable`;
callers must award nothing in that case (fail closed, never guess).

Per-guild settings live in the canonical guild config under the single key
``leveling_settings_v1`` (the one source of truth for enable/disable and
level -> role rewards). Leveling defaults OFF, matching the welcome-card
convention for new engagement features: a server turns it on deliberately.

Leveling Depth I (2026-12-30) extends that same payload — no parallel
store — with: no-XP channel/role lists, XP multipliers (server-wide,
per-role, per-channel), one timed double-XP window, and level-up
announcement routing (current channel / DM / chosen channel / off) with a
custom message template. Old payloads (``{"enabled", "rewards"}`` only)
load unchanged; every new field defaults to the pre-Depth-I behaviour.

Multiplier precedence (one rule, also stated in the panel): a channel or
role on the No-XP list means no XP at all. Otherwise the channel
multiplier wins if one is set, else the highest matching role multiplier,
else the server-wide multiplier. A multiplier of 0 therefore means "XP
computes to zero" through the normal path, which is deliberately distinct
from the No-XP lists (those skip the award before any maths). While a
double-XP window is active, its multiplier multiplies whatever the chain
above produced. Multipliers are bounded to 0-5x.

Level curve (simple, stated in the panel copy too): reaching level ``n``
(n >= 2) costs ``100 * (n - 1)`` XP for that step, so the total XP needed
for level ``n`` is ``50 * n * (n - 1)``. Level 1 is the starting level.
Message XP: one award of 15-25 XP per member per 60 seconds (anti-farm
cooldown).

Voice sweep (deepening Slice 6, 2026-12-31): the shared voice-activity
tracker (``voice_activity_service``) credits whole minutes in voice;
each credited minute earns ``voice_xp_per_minute`` XP (default 5,
0 = voice XP off) scaled by the multiplier chain minus channel
multipliers (role / server-wide / double-XP still apply). Voice awards
use their own path with NO message cooldown — the one-minute credit
cadence is the rate limit — and never touch the message cooldown
stamp. The same settings payload also gains the reward mode
(``stack`` keeps every earned reward role; ``replace`` keeps only the
highest) and ``remove_rewards_on_drop`` (staff XP removals take back
reward roles the member no longer qualifies for; replace mode always
keeps roles in sync by definition). Weekly XP gains are recorded in
``dank_leveling_weekly`` (earned awards only — staff corrections are
not gains) for the weekly leaderboard; ``dank_leveling_weekly_posts``
claim-marks each week's winners post so it happens exactly once.

Polish batch (remainders R5, 2026-12-31): the same settings payload
also carries ``rank_card_color`` — one named accent colour for the
rank card (guild-level only: the rank-card renderer is fed an empty
member-preference map, so there is no per-member colour to override;
empty = today's look) — and ``level_announce_messages``, a
level -> text map of per-level level-up message overrides. The
announcement precedence is one rule, honoured everywhere an
announcement is rendered: a per-level override wins, then the guild
custom message, then the guild's chosen variety pack (R6). A whole-server XP reset
(:func:`reset_guild_xp_sync`) deletes only that guild's rows from
``dank_member_levels`` and returns the affected member ids so the
caller can re-sync reward roles through the one existing sync path.

Variety packs (remainders R6, 2026-12-31): the same payload also
carries ``announce_pack`` — the key of the guild's chosen built-in
level-up message pack (:mod:`stoney_verify.leveling_announce_packs`)
— plus its shuffle-bag rotation state (``announce_pack_bag``, the
pack indices not yet used this cycle, and ``announce_pack_last``,
the most recently drawn index). Owner-directed: a guild with no
custom message gets its chosen pack (General until it picks one) —
nobody has to write anything. The bag is dealt through in random
order, so every message in the pack is used once before any can
repeat, and the first draw after a reshuffle is never the message
that closed the previous cycle. Drawing is pure
(:func:`draw_pack_template` returns the template plus the settings
with the bag advanced); the announce callers persist the advanced
settings through the one guild-config write path. Switching packs
resets the bag. Precedence is unchanged: per-level override ->
guild custom message -> chosen pack.

Statroles (remainders R2, 2026-12-31): the same settings payload also
carries ``statroles`` — a list of rules ``{level, role_id}`` meaning
"a member whose level is at or above ``level`` holds ``role_id``".
Level is the only stat used, because level is the stat this module
already tracks (``dank_member_levels``); no new tracking is invented.
Statroles are NOT a second store or a second sync: they extend the
one ``leveling_settings_v1`` payload and are synced by the same
:func:`reward_role_changes` maths (and therefore the same single
``sync_reward_roles`` runtime path) as level reward roles, honouring
the same stack/replace mode and remove-on-drop setting. A guild may
have at most ``MAX_STATROLES_PER_GUILD`` rules. Unlike the rewards
map (one role per level), several statroles may share one threshold.
"""

import asyncio
import random
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from .leveling_announce_packs import ANNOUNCE_PACKS, DEFAULT_PACK_KEY, pack_label, pack_messages
from .verification_reminder_postgres import _connect

SETTINGS_KEY = "leveling_settings_v1"
TABLE = "public.dank_member_levels"
WEEKLY_TABLE = "public.dank_leveling_weekly"
WEEKLY_POSTS_TABLE = "public.dank_leveling_weekly_posts"
REWARD_MODES = ("stack", "replace")
VOICE_XP_DEFAULT_PER_MINUTE = 5
VOICE_XP_MAX_PER_MINUTE = 100
COOLDOWN_SECONDS = 60
XP_MIN = 15
XP_MAX = 25
MAX_REWARD_LEVEL = 100
MAX_STATROLES_PER_GUILD = 50
MULTIPLIER_MIN = 0.0
MULTIPLIER_MAX = 5.0
MAX_NO_XP_ENTRIES = 50
ANNOUNCE_MODES = ("channel", "dm", "custom", "off")
DEFAULT_ANNOUNCE_TEMPLATE = "🎉 {user} reached **Level {level}**!"
# Appended to PACK announcements at milestone levels only (R6
# follow-up) — see announce_message_for.
MILESTONE_FLAIR = "🏆 **Milestone level!** That one took real work — huge achievement! 🎉"
MAX_ANNOUNCE_TEMPLATE_LENGTH = 500
ADMIN_XP_MAX_AMOUNT = 1_000_000
ADMIN_MAX_SET_LEVEL = 1000
# R5: named rank-card accent colours (key -> (label, hex)). No
# free-form hex: a guild picks one of these, or "" for today's look.
RANK_CARD_COLORS: dict[str, tuple[str, str]] = {
    "green": ("Green", "#34C759"),
    "purple": ("Purple", "#A855F7"),
    "gold": ("Gold", "#FFD166"),
    "ocean": ("Ocean Blue", "#00D4FF"),
    "pink": ("Hot Pink", "#FF3CAC"),
    "orange": ("Firestorm Orange", "#FF5A36"),
    "teal": ("Teal", "#20C7B7"),
    "red": ("Red", "#FF3B30"),
    "white": ("White", "#F4F4F5"),
}
MAX_LEVEL_ANNOUNCE_OVERRIDES = 50


class LevelingUnavailable(RuntimeError):
    """The leveling table is missing/unreachable; award nothing."""


# ---------------------------------------------------------------------------
# Level curve (pure)
# ---------------------------------------------------------------------------

def xp_for_level(level: int) -> int:
    """Total XP required to *be* ``level``. Level 1 requires 0."""
    level = int(level)
    if level <= 1:
        return 0
    return 50 * level * (level - 1)


def level_for_xp(xp: int) -> int:
    xp = max(0, int(xp))
    level = 1
    while xp_for_level(level + 1) <= xp:
        level += 1
    return level


def level_progress(xp: int) -> tuple[int, int, int]:
    """(level, xp into this level, xp needed for the next level step)."""
    level = level_for_xp(xp)
    base = xp_for_level(level)
    return level, int(xp) - base, xp_for_level(level + 1) - base


# ---------------------------------------------------------------------------
# Settings (pure parsing; storage is the canonical guild config key)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DoubleXpWindow:
    """One timed extra multiplier, evaluated on award (no scheduler)."""

    start_ts: float = 0.0
    end_ts: float = 0.0
    multiplier: float = 2.0

    def is_active(self, now_ts: float) -> bool:
        return self.start_ts <= float(now_ts) < self.end_ts

    def seconds_remaining(self, now_ts: float) -> int:
        return max(0, int(self.end_ts - float(now_ts))) if self.is_active(now_ts) else 0


@dataclass(frozen=True)
class StatroleRule:
    """One statrole rule: at ``level`` or above, hold ``role_id``."""

    level: int = 0
    role_id: int = 0


@dataclass(frozen=True)
class LevelingSettings:
    enabled: bool = False
    rewards: Mapping[int, int] = None  # level -> role_id
    statroles: tuple = ()  # tuple[StatroleRule, ...]
    # Depth I additions (all default to the pre-Depth-I behaviour).
    no_xp_channel_ids: frozenset = frozenset()
    no_xp_role_ids: frozenset = frozenset()
    global_multiplier: float = 1.0
    role_multipliers: Mapping[int, float] = None  # role_id -> multiplier
    channel_multipliers: Mapping[int, float] = None  # channel_id -> multiplier
    double_xp: Optional[DoubleXpWindow] = None
    announce_mode: str = "channel"  # one of ANNOUNCE_MODES
    announce_channel_id: Optional[int] = None
    announce_message: str = ""  # empty = DEFAULT_ANNOUNCE_TEMPLATE
    # Voice sweep additions (default to stack mode + no drop removal,
    # i.e. exactly the pre-sweep reward behaviour).
    voice_xp_per_minute: int = VOICE_XP_DEFAULT_PER_MINUTE
    reward_mode: str = "stack"  # one of REWARD_MODES
    remove_rewards_on_drop: bool = False
    # R5 additions (both default to today's behaviour).
    rank_card_color: str = ""  # a RANK_CARD_COLORS key; "" = today's look
    level_announce_messages: Mapping[int, str] = None  # level -> override text
    # R6 additions: the chosen variety pack + its shuffle-bag state.
    announce_pack: str = DEFAULT_PACK_KEY  # a leveling_announce_packs key
    announce_pack_bag: tuple = ()  # pack indices not yet drawn this cycle
    announce_pack_last: int = -1  # most recently drawn pack index; -1 = none

    def __post_init__(self) -> None:
        object.__setattr__(self, "rewards", dict(self.rewards or {}))
        color_key = str(self.rank_card_color or "").strip().lower()
        object.__setattr__(
            self, "rank_card_color", color_key if color_key in RANK_CARD_COLORS else "",
        )
        overrides: dict[int, str] = {}
        for level, text in dict(self.level_announce_messages or {}).items():
            try:
                level_int = int(level)
            except (TypeError, ValueError):
                continue
            clean = str(text or "").strip()[:MAX_ANNOUNCE_TEMPLATE_LENGTH]
            if 2 <= level_int <= ADMIN_MAX_SET_LEVEL and clean:
                overrides[level_int] = clean
            if len(overrides) >= MAX_LEVEL_ANNOUNCE_OVERRIDES:
                break
        object.__setattr__(self, "level_announce_messages", overrides)
        pack_key = str(self.announce_pack or "").strip().lower()
        if pack_key not in ANNOUNCE_PACKS:
            pack_key = DEFAULT_PACK_KEY
        object.__setattr__(self, "announce_pack", pack_key)
        pack_size = len(pack_messages(pack_key))
        bag: list[int] = []
        seen_indices: set[int] = set()
        for item in self.announce_pack_bag or ():
            try:
                index = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= index < pack_size and index not in seen_indices:
                seen_indices.add(index)
                bag.append(index)
        object.__setattr__(self, "announce_pack_bag", tuple(bag))
        try:
            last = int(self.announce_pack_last)
        except (TypeError, ValueError):
            last = -1
        object.__setattr__(self, "announce_pack_last", last if 0 <= last < pack_size else -1)
        rules: list[StatroleRule] = []
        seen: set[tuple[int, int]] = set()
        for rule in self.statroles or ():
            if isinstance(rule, Mapping):
                level, role_id = rule.get("level"), rule.get("role_id")
            else:
                level, role_id = getattr(rule, "level", 0), getattr(rule, "role_id", 0)
            try:
                level, role_id = int(level), int(role_id)
            except (TypeError, ValueError):
                continue
            if not (2 <= level <= MAX_REWARD_LEVEL and role_id > 0):
                continue
            if (level, role_id) in seen:
                continue
            seen.add((level, role_id))
            rules.append(StatroleRule(level=level, role_id=role_id))
            if len(rules) >= MAX_STATROLES_PER_GUILD:
                break
        object.__setattr__(
            self, "statroles",
            tuple(sorted(rules, key=lambda r: (r.level, r.role_id))),
        )
        object.__setattr__(self, "no_xp_channel_ids", frozenset(self.no_xp_channel_ids or ()))
        object.__setattr__(self, "no_xp_role_ids", frozenset(self.no_xp_role_ids or ()))
        object.__setattr__(self, "role_multipliers", dict(self.role_multipliers or {}))
        object.__setattr__(self, "channel_multipliers", dict(self.channel_multipliers or {}))


def _parse_multiplier(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return max(MULTIPLIER_MIN, min(MULTIPLIER_MAX, number))


def _parse_id_list(raw: Any) -> frozenset:
    out: set[int] = set()
    if isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if value > 0:
                out.add(value)
            if len(out) >= MAX_NO_XP_ENTRIES:
                break
    return frozenset(out)


def _parse_multiplier_map(raw: Any) -> dict[int, float]:
    out: dict[int, float] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            try:
                target_id = int(key)
            except (TypeError, ValueError):
                continue
            multiplier = _parse_multiplier(value)
            if target_id > 0 and multiplier is not None:
                out[target_id] = multiplier
    return out


def _parse_double_xp(raw: Any) -> Optional[DoubleXpWindow]:
    if not isinstance(raw, Mapping):
        return None
    try:
        start_ts, end_ts = float(raw.get("start_ts") or 0), float(raw.get("end_ts") or 0)
    except (TypeError, ValueError):
        return None
    if not end_ts > start_ts > 0:
        return None
    multiplier = _parse_multiplier(raw.get("multiplier"))
    return DoubleXpWindow(
        start_ts=start_ts, end_ts=end_ts,
        multiplier=2.0 if multiplier is None else multiplier,
    )


def parse_settings(raw: Any) -> LevelingSettings:
    if not isinstance(raw, Mapping):
        return LevelingSettings()
    rewards: dict[int, int] = {}
    raw_rewards = raw.get("rewards")
    if isinstance(raw_rewards, Mapping):
        for key, value in raw_rewards.items():
            try:
                level, role_id = int(key), int(value)
            except (TypeError, ValueError):
                continue
            if 2 <= level <= MAX_REWARD_LEVEL and role_id > 0:
                rewards[level] = role_id
    statroles: list[StatroleRule] = []
    raw_statroles = raw.get("statroles")
    if isinstance(raw_statroles, (list, tuple)):
        for row in raw_statroles:
            if isinstance(row, Mapping):
                statroles.append(StatroleRule(
                    level=row.get("level") or 0, role_id=row.get("role_id") or 0,
                ))
    global_multiplier = _parse_multiplier(raw.get("global_multiplier"))
    announce_mode = str(raw.get("announce_mode") or "channel").strip().lower()
    if announce_mode not in ANNOUNCE_MODES:
        announce_mode = "channel"
    try:
        announce_channel_id = int(raw.get("announce_channel_id") or 0) or None
    except (TypeError, ValueError):
        announce_channel_id = None
    announce_message = str(raw.get("announce_message") or "").strip()[:MAX_ANNOUNCE_TEMPLATE_LENGTH]
    try:
        voice_rate = int(raw.get("voice_xp_per_minute"))
    except (TypeError, ValueError):
        voice_rate = VOICE_XP_DEFAULT_PER_MINUTE
    voice_rate = max(0, min(VOICE_XP_MAX_PER_MINUTE, voice_rate))
    reward_mode = str(raw.get("reward_mode") or "stack").strip().lower()
    if reward_mode not in REWARD_MODES:
        reward_mode = "stack"
    level_announce_messages: dict[int, str] = {}
    raw_overrides = raw.get("level_announce_messages")
    if isinstance(raw_overrides, Mapping):
        for key, value in raw_overrides.items():
            try:
                level_announce_messages[int(key)] = str(value or "")
            except (TypeError, ValueError):
                continue
    raw_bag = raw.get("announce_pack_bag")
    if not isinstance(raw_bag, (list, tuple)):
        raw_bag = ()
    try:
        raw_last = int(raw.get("announce_pack_last"))
    except (TypeError, ValueError):
        raw_last = -1
    return LevelingSettings(
        enabled=raw.get("enabled") is True,
        rewards=rewards,
        statroles=tuple(statroles),
        no_xp_channel_ids=_parse_id_list(raw.get("no_xp_channel_ids")),
        no_xp_role_ids=_parse_id_list(raw.get("no_xp_role_ids")),
        global_multiplier=1.0 if global_multiplier is None else global_multiplier,
        role_multipliers=_parse_multiplier_map(raw.get("role_multipliers")),
        channel_multipliers=_parse_multiplier_map(raw.get("channel_multipliers")),
        double_xp=_parse_double_xp(raw.get("double_xp")),
        announce_mode=announce_mode,
        announce_channel_id=announce_channel_id,
        announce_message=announce_message,
        voice_xp_per_minute=voice_rate,
        reward_mode=reward_mode,
        remove_rewards_on_drop=raw.get("remove_rewards_on_drop") is True,
        rank_card_color=str(raw.get("rank_card_color") or ""),
        level_announce_messages=level_announce_messages,
        announce_pack=str(raw.get("announce_pack") or ""),
        announce_pack_bag=tuple(raw_bag),
        announce_pack_last=raw_last,
    )


def settings_payload(settings: LevelingSettings) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": bool(settings.enabled),
        "rewards": {str(level): int(role) for level, role in sorted(settings.rewards.items())},
        "statroles": [
            {"level": int(rule.level), "role_id": int(rule.role_id)}
            for rule in settings.statroles
        ],
        "no_xp_channel_ids": sorted(int(c) for c in settings.no_xp_channel_ids),
        "no_xp_role_ids": sorted(int(r) for r in settings.no_xp_role_ids),
        "global_multiplier": float(settings.global_multiplier),
        "role_multipliers": {str(k): float(v) for k, v in sorted(settings.role_multipliers.items())},
        "channel_multipliers": {str(k): float(v) for k, v in sorted(settings.channel_multipliers.items())},
        "announce_mode": settings.announce_mode,
        "announce_message": settings.announce_message,
        "voice_xp_per_minute": int(settings.voice_xp_per_minute),
        "reward_mode": str(settings.reward_mode),
        "remove_rewards_on_drop": bool(settings.remove_rewards_on_drop),
        "rank_card_color": str(settings.rank_card_color or ""),
        "level_announce_messages": {
            str(level): str(text)
            for level, text in sorted((settings.level_announce_messages or {}).items())
        },
        "announce_pack": str(settings.announce_pack or DEFAULT_PACK_KEY),
        "announce_pack_bag": [int(index) for index in settings.announce_pack_bag],
        "announce_pack_last": int(settings.announce_pack_last),
    }
    if settings.announce_channel_id:
        payload["announce_channel_id"] = int(settings.announce_channel_id)
    if settings.double_xp is not None:
        payload["double_xp"] = {
            "start_ts": float(settings.double_xp.start_ts),
            "end_ts": float(settings.double_xp.end_ts),
            "multiplier": float(settings.double_xp.multiplier),
        }
    return payload


def settings_from_config(config: Mapping[str, Any] | None) -> LevelingSettings:
    if not isinstance(config, Mapping):
        return LevelingSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def rewards_due(old_level: int, new_level: int, rewards: Mapping[int, int]) -> list[tuple[int, int]]:
    """(level, role_id) pairs earned moving from old_level to new_level."""
    return [
        (level, int(rewards[level]))
        for level in sorted(rewards)
        if int(old_level) < level <= int(new_level)
    ]


def reward_roles_for_level(level: int, rewards: Mapping[int, int], mode: str) -> set[int]:
    """The reward role ids a member at ``level`` should hold.

    stack: every reward at or below the level. replace: only the
    single highest reward at or below the level."""
    earned = [lvl for lvl in rewards if int(lvl) <= int(level)]
    if not earned:
        return set()
    if str(mode or "stack").strip().lower() == "replace":
        return {int(rewards[max(earned)])}
    return {int(rewards[lvl]) for lvl in earned}


def add_statrole_rule(
    rules: Any, *, level: int, role_id: int,
) -> tuple[tuple, str]:
    """Add one statrole rule. Returns ``(rules, error)`` where error is
    "" on success, "cap" at MAX_STATROLES_PER_GUILD, "duplicate" when
    the exact level+role rule already exists, or "invalid" for an
    out-of-range level / role."""
    try:
        level, role_id = int(level), int(role_id)
    except (TypeError, ValueError):
        return tuple(rules or ()), "invalid"
    if not (2 <= level <= MAX_REWARD_LEVEL and role_id > 0):
        return tuple(rules or ()), "invalid"
    current = list(LevelingSettings(statroles=tuple(rules or ())).statroles)
    if any(r.level == level and r.role_id == role_id for r in current):
        return tuple(current), "duplicate"
    if len(current) >= MAX_STATROLES_PER_GUILD:
        return tuple(current), "cap"
    current.append(StatroleRule(level=level, role_id=role_id))
    return tuple(sorted(current, key=lambda r: (r.level, r.role_id))), ""


def remove_statrole_rule(
    rules: Any, *, level: int, role_id: int,
) -> tuple[tuple, bool]:
    """Remove the exact level+role rule; returns (rules, removed)."""
    try:
        level, role_id = int(level), int(role_id)
    except (TypeError, ValueError):
        return tuple(rules or ()), False
    current = list(LevelingSettings(statroles=tuple(rules or ())).statroles)
    out = tuple(r for r in current if not (r.level == level and r.role_id == role_id))
    return out, len(out) != len(current)


def statrole_roles_for_level(level: int, rules: Any, mode: str) -> set[int]:
    """The statrole role ids a member at ``level`` should hold.

    Same mode semantics as :func:`reward_roles_for_level`: stack keeps
    every rule at or below the level; replace keeps only the roles of
    the single highest earned threshold."""
    parsed = LevelingSettings(statroles=tuple(rules or ())).statroles
    earned = [r for r in parsed if int(r.level) <= int(level)]
    if not earned:
        return set()
    if str(mode or "stack").strip().lower() == "replace":
        top = max(int(r.level) for r in earned)
        return {int(r.role_id) for r in earned if int(r.level) == top}
    return {int(r.role_id) for r in earned}


def reward_role_changes(
    held_role_ids: Any, level: int, settings: LevelingSettings,
) -> tuple[set[int], set[int]]:
    """(role ids to grant, role ids to remove) syncing reward roles.

    Only roles that appear in the rewards map or the statrole rules
    are ever touched — statroles share this one sync, so a role that
    is both a reward and a statrole is granted/removed exactly once.
    Removals happen in replace mode whenever a held reward role is
    not the one the member's level earns, and in stack mode only
    when ``remove_rewards_on_drop`` is on and the member no longer
    qualifies for that reward."""
    held = set()
    for role_id in held_role_ids or ():
        try:
            held.add(int(role_id))
        except (TypeError, ValueError):
            continue
    reward_role_ids = {int(role) for role in settings.rewards.values()}
    reward_role_ids |= {int(rule.role_id) for rule in settings.statroles}
    should_hold = reward_roles_for_level(level, settings.rewards, settings.reward_mode)
    should_hold |= statrole_roles_for_level(level, settings.statroles, settings.reward_mode)
    to_add = should_hold - held
    to_remove: set[int] = set()
    for role_id in held & reward_role_ids:
        if role_id in should_hold:
            continue
        if settings.reward_mode == "replace" or settings.remove_rewards_on_drop:
            to_remove.add(role_id)
    return to_add, to_remove


# ---------------------------------------------------------------------------
# Depth I pure logic: no-XP lists, multipliers, announcements, admin maths
# ---------------------------------------------------------------------------

def is_no_xp(settings: LevelingSettings, *, channel_id: Any, role_ids: Any) -> bool:
    """True when the channel or any of the member's roles is on a No-XP list."""
    try:
        if int(channel_id or 0) in settings.no_xp_channel_ids:
            return True
    except (TypeError, ValueError):
        pass
    for role_id in role_ids or ():
        try:
            if int(role_id) in settings.no_xp_role_ids:
                return True
        except (TypeError, ValueError):
            continue
    return False


def base_multiplier(settings: LevelingSettings, *, channel_id: Any, role_ids: Any) -> float:
    """The precedence chain: channel, then highest matching role, then global."""
    try:
        channel_multiplier = settings.channel_multipliers.get(int(channel_id or 0))
    except (TypeError, ValueError):
        channel_multiplier = None
    if channel_multiplier is not None:
        return float(channel_multiplier)
    role_matches = []
    for role_id in role_ids or ():
        try:
            value = settings.role_multipliers.get(int(role_id))
        except (TypeError, ValueError):
            continue
        if value is not None:
            role_matches.append(float(value))
    if role_matches:
        return max(role_matches)
    return float(settings.global_multiplier)


def effective_multiplier(
    settings: LevelingSettings, *, channel_id: Any, role_ids: Any, now_ts: float,
) -> float:
    """Base chain, times the double-XP window multiplier while it is active."""
    result = base_multiplier(settings, channel_id=channel_id, role_ids=role_ids)
    window = settings.double_xp
    if window is not None and window.is_active(now_ts):
        result *= float(window.multiplier)
    return max(MULTIPLIER_MIN, min(MULTIPLIER_MAX * MULTIPLIER_MAX, result))


def scaled_award_amount(base_amount: int, multiplier: float) -> int:
    """Apply a multiplier to a base 15-25 roll; 0 means the award is empty."""
    return int(round(int(base_amount) * float(multiplier)))


def rank_card_color_hex(settings: LevelingSettings) -> str:
    """The hex for the guild's chosen rank-card accent, or "" for today's look."""
    entry = RANK_CARD_COLORS.get(str(settings.rank_card_color or ""))
    return entry[1] if entry else ""


def rank_card_color_label(settings: LevelingSettings) -> str:
    entry = RANK_CARD_COLORS.get(str(settings.rank_card_color or ""))
    return entry[0] if entry else "Default (today's look)"


def set_level_announce_override(
    messages: Any, *, level: int, text: str,
) -> tuple[dict[int, str], str]:
    """Set one per-level announcement override. Returns ``(messages,
    error)`` where error is "" on success, "cap" at
    MAX_LEVEL_ANNOUNCE_OVERRIDES, or "invalid" for a bad level/text."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        return dict(LevelingSettings(level_announce_messages=dict(messages or {})).level_announce_messages), "invalid"
    clean = str(text or "").strip()
    current = dict(LevelingSettings(level_announce_messages=dict(messages or {})).level_announce_messages)
    if not (2 <= level <= ADMIN_MAX_SET_LEVEL and clean):
        return current, "invalid"
    if level not in current and len(current) >= MAX_LEVEL_ANNOUNCE_OVERRIDES:
        return current, "cap"
    current[level] = clean[:MAX_ANNOUNCE_TEMPLATE_LENGTH]
    return dict(sorted(current.items())), ""


def clear_level_announce_override(messages: Any, *, level: int) -> tuple[dict[int, str], bool]:
    """Remove one per-level override; returns (messages, removed)."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        return dict(messages or {}), False
    current = dict(LevelingSettings(level_announce_messages=dict(messages or {})).level_announce_messages)
    removed = current.pop(level, None) is not None
    return current, removed


def render_template(template: str, *, user_mention: str, level: int, server_name: str) -> str:
    """Fill one announcement template's {user} / {level} / {server}."""
    return (
        str(template)
        .replace("{user}", str(user_mention))
        .replace("{level}", str(int(level)))
        .replace("{server}", str(server_name))
    )[:2000]


def render_announce_message(
    settings: LevelingSettings, *, user_mention: str, level: int, server_name: str,
) -> str:
    # Precedence (R5): per-level override -> guild custom message ->
    # default template. The pack draw (R6) needs rotation state, so
    # live announcements go through announce_message_for; this pure
    # renderer stays for the two state-free sources.
    override = (settings.level_announce_messages or {}).get(int(level))
    template = override or settings.announce_message or DEFAULT_ANNOUNCE_TEMPLATE
    return render_template(
        template, user_mention=user_mention, level=level, server_name=server_name,
    )


def draw_pack_template(
    settings: LevelingSettings, *, rng: Any = None,
) -> tuple[str, LevelingSettings]:
    """Draw the next template from the guild's chosen pack (R6).

    Shuffle-bag: the bag holds the pack indices not yet used this
    cycle, in draw order. An empty bag is refilled with a fresh
    shuffle of the whole pack, and the first draw of the new cycle
    is never the message that closed the previous one. Returns
    ``(template, settings)`` where the settings carry the advanced
    bag — the caller persists them through the guild-config write
    path, so the rotation survives restarts."""
    messages = pack_messages(settings.announce_pack)
    bag = list(settings.announce_pack_bag)
    if not bag:
        bag = list(range(len(messages)))
        (rng if rng is not None else random).shuffle(bag)
        if len(bag) > 1 and bag[0] == int(settings.announce_pack_last):
            bag[0], bag[1] = bag[1], bag[0]
    index = bag.pop(0)
    updated = replace(
        settings, announce_pack_bag=tuple(bag), announce_pack_last=int(index),
    )
    return messages[index], updated


def announce_message_for(
    settings: LevelingSettings, *, user_mention: str, level: int, server_name: str,
    rng: Any = None,
) -> tuple[str, Optional[LevelingSettings]]:
    """The level-up announcement text under the one precedence (R6):
    per-level override -> guild custom message -> chosen pack.

    Returns ``(text, updated_settings)``. ``updated_settings`` is
    only not-None when a pack message was drawn — the caller then
    persists it so the shuffle-bag advances. The state-free sources
    change nothing and return None."""
    override = (settings.level_announce_messages or {}).get(int(level))
    if override or settings.announce_message:
        return render_announce_message(
            settings, user_mention=user_mention, level=level, server_name=server_name,
        ), None
    template, updated = draw_pack_template(settings, rng=rng)
    text = render_template(
        template, user_mention=user_mention, level=level, server_name=server_name,
    )
    if int(level) > 0 and int(level) % 10 == 0:
        # Milestone flair (R6 follow-up): a round-number level drawn
        # from a pack gets an extra celebratory line, so hitting 10,
        # 20, ... 100 feels bigger than an ordinary level. Pack-only
        # by design — the owner's own custom and per-level words
        # above render exactly as written.
        text = f"{text}\n{MILESTONE_FLAIR}"
    return text, updated


def preview_pack_messages(
    settings: LevelingSettings, *, user_mention: str, level: int, server_name: str,
    count: int = 3, rng: Any = None,
) -> list[str]:
    """A few rendered samples from the chosen pack. A preview never
    touches the rotation state — it is a look, not a draw."""
    messages = list(pack_messages(settings.announce_pack))
    picks = (rng if rng is not None else random).sample(
        messages, min(max(1, int(count)), len(messages)),
    )
    return [
        render_template(
            template, user_mention=user_mention, level=level, server_name=server_name,
        )
        for template in picks
    ]


def with_announce_pack(
    settings: LevelingSettings, pack_key: Any,
) -> tuple[LevelingSettings, str]:
    """Switch the chosen pack. Returns ``(settings, error)`` where
    error is "" on success or "invalid" for an unknown pack.
    Switching resets the shuffle-bag: a fresh pack starts a fresh
    cycle. Picking the already-chosen pack changes nothing."""
    key = str(pack_key or "").strip().lower()
    if key not in ANNOUNCE_PACKS:
        return settings, "invalid"
    if key == settings.announce_pack:
        return settings, ""
    return replace(
        settings, announce_pack=key, announce_pack_bag=(), announce_pack_last=-1,
    ), ""


def announce_pack_label(settings: LevelingSettings) -> str:
    return pack_label(settings.announce_pack)


def announce_pack_size(settings: LevelingSettings) -> int:
    return len(pack_messages(settings.announce_pack))


def announce_source_text(settings: LevelingSettings) -> str:
    """Plain-words name of where level-up words come from right now
    (ignoring per-level overrides, which the panel lists separately)."""
    if settings.announce_message:
        return "the server's own custom message"
    return f"the {announce_pack_label(settings)} message pack"


def xp_after_admin(xp: int, action: str, value: int) -> int:
    """New stored XP for an admin action. Pure; validates its inputs."""
    xp = max(0, int(xp))
    action = str(action or "").strip().lower()
    value = int(value)
    if action == "add":
        if not 1 <= value <= ADMIN_XP_MAX_AMOUNT:
            raise ValueError(f"Add an amount between 1 and {ADMIN_XP_MAX_AMOUNT} XP")
        return xp + value
    if action == "remove":
        if not 1 <= value <= ADMIN_XP_MAX_AMOUNT:
            raise ValueError(f"Remove an amount between 1 and {ADMIN_XP_MAX_AMOUNT} XP")
        return max(0, xp - value)
    if action == "set_level":
        if not 1 <= value <= ADMIN_MAX_SET_LEVEL:
            raise ValueError(f"Set a level between 1 and {ADMIN_MAX_SET_LEVEL}")
        return xp_for_level(value)
    if action == "reset":
        return 0
    raise ValueError(f"Unknown admin XP action: {action!r}")


# ---------------------------------------------------------------------------
# Award logic (pure core; the Postgres layer feeds it the stored row)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AwardResult:
    awarded: bool
    xp: int
    old_level: int
    new_level: int
    amount: int = 0  # XP actually added by this award (0 when not awarded)


def _apply_award_core(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime, validate_range: bool,
) -> AwardResult:
    if validate_range and not XP_MIN <= int(amount) <= XP_MAX:
        raise ValueError(f"XP amount must be between {XP_MIN} and {XP_MAX}")
    if int(amount) < 0:
        raise ValueError("XP amount cannot be negative")
    old_level = level_for_xp(xp)
    if opted_out or int(amount) == 0:
        return AwardResult(False, int(xp), old_level, old_level)
    if last_award_at is not None:
        elapsed = (now - last_award_at).total_seconds()
        if elapsed < COOLDOWN_SECONDS:
            return AwardResult(False, int(xp), old_level, old_level)
    new_xp = int(xp) + int(amount)
    return AwardResult(True, new_xp, old_level, level_for_xp(new_xp), amount=int(amount))


def apply_award(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime,
) -> AwardResult:
    """Apply one award to a stored row's values, enforcing the cooldown."""
    return _apply_award_core(
        xp=xp, last_award_at=last_award_at, opted_out=opted_out,
        amount=amount, now=now, validate_range=True,
    )


def apply_scaled_award(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime,
) -> AwardResult:
    """Like :func:`apply_award` but for a multiplier-scaled amount (any >= 0)."""
    return _apply_award_core(
        xp=xp, last_award_at=last_award_at, opted_out=opted_out,
        amount=amount, now=now, validate_range=False,
    )


def sort_leaderboard(rows: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """XP descending; ties broken by lowest user id (stable, deterministic)."""
    return sorted(rows, key=lambda r: (-int(r.get("xp") or 0), int(r.get("user_id") or 0)))


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers)
# ---------------------------------------------------------------------------

def _validate_ids(guild_id: Any, user_id: Any) -> tuple[int, int]:
    if type(guild_id) is not int or type(user_id) is not int or guild_id <= 0 or user_id <= 0:
        raise ValueError("Valid guild and user ids required")
    return guild_id, user_id


def leveling_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select guild_id, user_id, xp, last_award_at, opted_out "
                f"from {TABLE} limit 0"
            )
            cur.execute(
                "select has_table_privilege(current_user, %s, 'SELECT') "
                "and has_table_privilege(current_user, %s, 'INSERT') "
                "and has_table_privilege(current_user, %s, 'UPDATE')",
                (TABLE, TABLE, TABLE),
            )
            row = cur.fetchone()
            return bool(row and row[0] is True)
    except Exception:
        return False


def _fetch_row_sync(guild_id: int, user_id: int, *, for_update: bool = False) -> Optional[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select xp, last_award_at, opted_out "
                f"from {TABLE} where guild_id=%s and user_id=%s"
                + (" for update" if for_update else ""),
                (guild_id, user_id),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    if row is None:
        return None
    return {"xp": int(row[0]), "last_award_at": row[1], "opted_out": bool(row[2])}


def _save_row_sync(guild_id: int, user_id: int, *, xp: int, last_award_at: Optional[datetime], opted_out: bool) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {TABLE} (guild_id, user_id, xp, last_award_at, opted_out, updated_at) "
                "values (%s, %s, %s, %s, %s, now()) "
                "on conflict (guild_id, user_id) do update set xp=excluded.xp, "
                "last_award_at=excluded.last_award_at, opted_out=excluded.opted_out, "
                "updated_at=now()",
                (guild_id, user_id, int(xp), last_award_at, bool(opted_out)),
            )
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def award_message_xp_sync(
    guild_id: int, user_id: int, *, amount: Optional[int] = None, now: Optional[datetime] = None,
    multiplier: float = 1.0,
) -> AwardResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    base = int(amount) if amount is not None else random.randint(XP_MIN, XP_MAX)
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    if float(multiplier) == 1.0:
        result = apply_award(
            xp=current["xp"], last_award_at=current["last_award_at"],
            opted_out=current["opted_out"], amount=base, now=moment,
        )
    else:
        result = apply_scaled_award(
            xp=current["xp"], last_award_at=current["last_award_at"],
            opted_out=current["opted_out"],
            amount=scaled_award_amount(base, multiplier), now=moment,
        )
    if result.awarded:
        _save_row_sync(
            guild_id, user_id, xp=result.xp,
            last_award_at=moment, opted_out=current["opted_out"],
        )
    return result


def award_voice_xp_sync(
    guild_id: int, user_id: int, *, amount: int, now: Optional[datetime] = None,
) -> AwardResult:
    """Voice XP: no message cooldown (the per-minute credit cadence is
    the rate limit) and the message cooldown stamp is left untouched,
    so chatting and voice never block each other."""
    guild_id, user_id = _validate_ids(guild_id, user_id)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    result = _apply_award_core(
        xp=current["xp"], last_award_at=None, opted_out=current["opted_out"],
        amount=int(amount), now=moment, validate_range=False,
    )
    if result.awarded:
        _save_row_sync(
            guild_id, user_id, xp=result.xp,
            last_award_at=current["last_award_at"], opted_out=current["opted_out"],
        )
    return result


def admin_adjust_xp_sync(guild_id: int, user_id: int, *, action: str, value: int = 0) -> dict[str, Any]:
    """Staff XP change (add / remove / set_level / reset) on one member.

    Bypasses the message cooldown by design (it is a correction tool, not
    an award) and preserves the member's cooldown stamp and opt-out flag.
    Returns the before/after XP and levels so callers can audit-log them.
    """
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    new_xp = xp_after_admin(current["xp"], action, value)
    _save_row_sync(
        guild_id, user_id, xp=new_xp,
        last_award_at=current["last_award_at"], opted_out=current["opted_out"],
    )
    return {
        "old_xp": int(current["xp"]), "new_xp": int(new_xp),
        "old_level": level_for_xp(current["xp"]), "new_level": level_for_xp(new_xp),
    }


def reset_guild_xp_sync(guild_id: int) -> list[int]:
    """Whole-server XP reset (R5): delete ONLY this guild's rows from
    ``dank_member_levels`` and return the affected user ids, so the
    caller can count them, mod-log the reset, and re-sync reward
    roles through the existing sync path. No other guild is touched:
    the delete is scoped by ``guild_id`` in the same statement that
    first reads that guild's member ids."""
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select user_id from " + TABLE + " where guild_id=%s order by user_id asc",
                (guild_id,),
            )
            user_ids = [int(r[0]) for r in cur.fetchall()]
            cur.execute(
                "delete from " + TABLE + " where guild_id=%s",
                (guild_id,),
            )
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    return user_ids


def get_member_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id)
    if row is None:
        return None
    level, into, needed = level_progress(row["xp"])
    return {**row, "level": level, "into_level": into, "next_level_xp": needed}


def xp_rows_for_users_sync(guild_id: int, user_ids: Any) -> dict[int, int]:
    """Bulk XP read for a set of members (dashboard roster, Slice 7).

    The leaderboard caps at 25 rows, which is useless for a member
    roster; this returns ``{user_id: xp}`` for exactly the ids asked
    about, in one query. Members with no XP row are simply absent
    from the result — the caller renders them as "no XP yet", never
    as 0-earned. Raises :class:`LevelingUnavailable` on storage
    failure so the caller can mark XP unavailable instead of lying.
    """
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    cleaned: list[int] = []
    for value in user_ids or ():
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id > 0 and user_id not in cleaned:
            cleaned.append(user_id)
    if not cleaned:
        return {}
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select user_id, xp from " + TABLE + " where guild_id=%s and user_id = any(%s)",
                (guild_id, cleaned),
            )
            rows = cur.fetchall()
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    return {int(r[0]): int(r[1]) for r in rows}


def leaderboard_sync(guild_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    limit = max(1, min(25, int(limit)))
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select user_id, xp from " + TABLE +
                " where guild_id=%s and not opted_out order by xp desc, user_id asc limit %s",
                (guild_id, limit),
            )
            rows = [{"user_id": int(r[0]), "xp": int(r[1])} for r in cur.fetchall()]
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    return [
        {**row, "rank": index + 1, "level": level_for_xp(row["xp"])}
        for index, row in enumerate(sort_leaderboard(rows))
    ]


def rank_of_sync(guild_id: int, user_id: int) -> Optional[int]:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select xp from " + TABLE + " where guild_id=%s and user_id=%s",
                (guild_id, user_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute(
                "select count(*) from " + TABLE +
                " where guild_id=%s and not opted_out and (xp > %s or (xp = %s and user_id < %s))",
                (guild_id, int(row[0]), int(row[0]), user_id),
            )
            ahead = cur.fetchone()
            return int(ahead[0]) + 1 if ahead else None
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def set_opt_out_sync(guild_id: int, user_id: int, *, opted_out: bool) -> None:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id, for_update=True) or {
        "xp": 0, "last_award_at": None, "opted_out": False,
    }
    _save_row_sync(
        guild_id, user_id, xp=row["xp"],
        last_award_at=row["last_award_at"], opted_out=bool(opted_out),
    )


# ---------------------------------------------------------------------------
# Weekly gains (voice sweep): earned XP per member per week
# ---------------------------------------------------------------------------

def week_start_for(day: date) -> date:
    """The Monday (UTC week start) of the week containing ``day``."""
    return day - timedelta(days=day.weekday())


def record_weekly_gain_sync(guild_id: int, user_id: int, *, amount: int, day: date) -> None:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    if int(amount) <= 0:
        return
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {WEEKLY_TABLE} (guild_id, week_start, user_id, xp_gained) "
                "values (%s, %s, %s, %s) "
                "on conflict (guild_id, week_start, user_id) "
                "do update set xp_gained = " + WEEKLY_TABLE + ".xp_gained + excluded.xp_gained, updated_at = now()",
                (guild_id, week_start_for(day), user_id, int(amount)),
            )
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def weekly_leaderboard_sync(guild_id: int, *, week_start: date, limit: int = 10) -> list[dict[str, Any]]:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    limit = max(1, min(25, int(limit)))
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select user_id, xp_gained from {WEEKLY_TABLE} "
                "where guild_id=%s and week_start=%s and xp_gained > 0 "
                "order by xp_gained desc, user_id asc limit %s",
                (guild_id, week_start, limit),
            )
            rows = [{"user_id": int(r[0]), "xp_gained": int(r[1])} for r in cur.fetchall()]
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    return [{**row, "rank": index + 1} for index, row in enumerate(rows)]


def weekly_post_guilds_sync(week_start: date) -> list[int]:
    """Guilds with weekly gains in ``week_start`` and no winners post yet."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select distinct w.guild_id from {WEEKLY_TABLE} w "
                f"left join {WEEKLY_POSTS_TABLE} p "
                "on p.guild_id = w.guild_id and p.week_start = w.week_start "
                "where w.week_start=%s and p.guild_id is null order by w.guild_id asc",
                (week_start,),
            )
            return [int(r[0]) for r in cur.fetchall()]
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def claim_weekly_post_sync(guild_id: int, week_start: date) -> bool:
    """True exactly once per (guild, week): this caller posts the winners."""
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {WEEKLY_POSTS_TABLE} (guild_id, week_start) values (%s, %s) "
                "on conflict (guild_id, week_start) do nothing",
                (guild_id, week_start),
            )
            return int(cur.rowcount or 0) == 1
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


async def award_message_xp(guild_id: int, user_id: int, **kwargs: Any) -> AwardResult:
    return await asyncio.to_thread(award_message_xp_sync, guild_id, user_id, **kwargs)


async def award_voice_xp(guild_id: int, user_id: int, **kwargs: Any) -> AwardResult:
    return await asyncio.to_thread(award_voice_xp_sync, guild_id, user_id, **kwargs)


async def record_weekly_gain(guild_id: int, user_id: int, **kwargs: Any) -> None:
    return await asyncio.to_thread(record_weekly_gain_sync, guild_id, user_id, **kwargs)


async def weekly_leaderboard(guild_id: int, **kwargs: Any) -> list[dict[str, Any]]:
    return await asyncio.to_thread(weekly_leaderboard_sync, guild_id, **kwargs)


async def weekly_post_guilds(week_start: date) -> list[int]:
    return await asyncio.to_thread(weekly_post_guilds_sync, week_start)


async def claim_weekly_post(guild_id: int, week_start: date) -> bool:
    return await asyncio.to_thread(claim_weekly_post_sync, guild_id, week_start)


async def get_member(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    return await asyncio.to_thread(get_member_sync, guild_id, user_id)


async def xp_rows_for_users(guild_id: int, user_ids: Any) -> dict[int, int]:
    return await asyncio.to_thread(xp_rows_for_users_sync, guild_id, user_ids)


async def leaderboard(guild_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
    return await asyncio.to_thread(leaderboard_sync, guild_id, limit=limit)


async def rank_of(guild_id: int, user_id: int) -> Optional[int]:
    return await asyncio.to_thread(rank_of_sync, guild_id, user_id)


async def set_opt_out(guild_id: int, user_id: int, *, opted_out: bool) -> None:
    return await asyncio.to_thread(set_opt_out_sync, guild_id, user_id, opted_out=opted_out)


async def admin_adjust_xp(guild_id: int, user_id: int, **kwargs: Any) -> dict[str, Any]:
    return await asyncio.to_thread(admin_adjust_xp_sync, guild_id, user_id, **kwargs)


async def reset_guild_xp(guild_id: int) -> list[int]:
    return await asyncio.to_thread(reset_guild_xp_sync, guild_id)


async def leveling_ready() -> bool:
    return await asyncio.to_thread(leveling_ready_sync)


__all__ = [
    "ADMIN_MAX_SET_LEVEL", "ADMIN_XP_MAX_AMOUNT", "ANNOUNCE_MODES",
    "ANNOUNCE_PACKS", "DEFAULT_PACK_KEY",
    "COOLDOWN_SECONDS", "DEFAULT_ANNOUNCE_TEMPLATE",
    "MAX_LEVEL_ANNOUNCE_OVERRIDES", "MAX_STATROLES_PER_GUILD",
    "MULTIPLIER_MAX", "RANK_CARD_COLORS",
    "MULTIPLIER_MIN", "REWARD_MODES", "SETTINGS_KEY", "TABLE",
    "VOICE_XP_DEFAULT_PER_MINUTE", "VOICE_XP_MAX_PER_MINUTE",
    "WEEKLY_POSTS_TABLE", "WEEKLY_TABLE", "XP_MAX", "XP_MIN",
    "AwardResult", "DoubleXpWindow", "LevelingSettings", "LevelingUnavailable",
    "StatroleRule", "add_statrole_rule",
    "admin_adjust_xp", "admin_adjust_xp_sync", "announce_message_for",
    "announce_pack_label", "announce_pack_size", "announce_source_text",
    "apply_award",
    "apply_scaled_award", "award_message_xp", "award_voice_xp",
    "award_voice_xp_sync", "base_multiplier", "claim_weekly_post",
    "claim_weekly_post_sync", "clear_level_announce_override",
    "draw_pack_template",
    "effective_multiplier", "get_member",
    "is_no_xp", "leaderboard",
    "level_for_xp", "level_progress", "leveling_ready", "parse_settings",
    "rank_card_color_hex", "rank_card_color_label", "rank_of",
    "pack_label", "pack_messages", "preview_pack_messages",
    "record_weekly_gain", "record_weekly_gain_sync",
    "remove_statrole_rule", "render_announce_message", "render_template", "reset_guild_xp",
    "reset_guild_xp_sync", "reward_role_changes",
    "set_level_announce_override",
    "reward_roles_for_level", "rewards_due", "statrole_roles_for_level",
    "scaled_award_amount", "set_opt_out", "settings_from_config",
    "settings_payload", "sort_leaderboard", "week_start_for",
    "with_announce_pack",
    "weekly_leaderboard", "weekly_leaderboard_sync", "weekly_post_guilds",
    "weekly_post_guilds_sync", "xp_after_admin", "xp_for_level",
    "xp_rows_for_users", "xp_rows_for_users_sync",
]
