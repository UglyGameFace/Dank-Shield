from __future__ import annotations

"""VC Callouts: storage shape, shuffle-bag rotation and the pure
trigger decisions.

Storage is the canonical guild config under the single key
``vc_callouts_v1`` — one source of truth, the same pattern temp
voice / leveling use::

    {"channel_id": 123,          # 0 = fall back to the mod-log channel
     "ping_role_id": 0,          # 0 = callouts ping nobody
     "dead_enabled": false,      # dead-VC auto-nudge (default OFF)
     "alone_enabled": false,     # alone-in-VC auto-nudge (default OFF)
     "bag": [3, 1, ...],         # general-pack indices not yet drawn
     "bag_last": -1,             # last general index drawn
     "alone_bag": [...],         # alone-pack indices not yet drawn
     "alone_bag_last": -1,
     "last_dead_post_at": 0,     # epoch seconds, dead-VC cooldown
     "last_alone_post_at": {"42": 1700000000}}   # member id -> epoch

Rotation is the leveling packs' shuffle-bag (R6): the bag holds the
pack indices not yet used this cycle, in draw order; an empty bag is
refilled with a fresh shuffle of the whole pack, and the first draw
of the new cycle is never the message that closed the previous one.
The general pack and the alone subset keep SEPARATE bags, so an
alone nudge never burns a general callout or the other way round.

Trigger rules (the panel states these in the same plain words):

* Dead-VC nudge: every voice channel has been empty at every check
  for at least 2 hours straight AND at least 5 non-bot members are
  online; at most once per 6 hours per server.
* Alone-in-VC nudge: a member has been alone in a voice channel for
  at least 5 minutes; at most once per member per 3 hours, and never
  twice for the same sitting.
"""

import random
from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional, Sequence

from .vc_callouts_packs import ALONE_MESSAGES, CALLOUT_MESSAGES

SETTINGS_KEY = "vc_callouts_v1"

DEAD_EMPTY_SECONDS = 2 * 60 * 60
DEAD_MIN_ONLINE = 5
DEAD_COOLDOWN_SECONDS = 6 * 60 * 60
ALONE_SIT_SECONDS = 5 * 60
ALONE_COOLDOWN_SECONDS = 3 * 60 * 60
MAX_ALONE_COOLDOWN_ENTRIES = 200


def _safe_id(value: Any) -> int:
    try:
        if value is None or isinstance(value, bool):
            return 0
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _safe_ts(value: Any) -> int:
    try:
        if value is None or isinstance(value, bool):
            return 0
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _clean_bag(raw: Any, size: int) -> tuple[int, ...]:
    """Stored bag indices: ints in range, deduped, order kept."""
    out: list[int] = []
    seen: set[int] = set()
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            try:
                index = int(item)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if 0 <= index < size and index not in seen:
                seen.add(index)
                out.append(index)
    return tuple(out)


def _clean_last(raw: Any, size: int) -> int:
    try:
        index = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return -1
    return index if 0 <= index < size else -1


@dataclass(frozen=True)
class VcCalloutSettings:
    channel_id: int = 0
    ping_role_id: int = 0
    dead_enabled: bool = False
    alone_enabled: bool = False
    bag: tuple[int, ...] = ()
    bag_last: int = -1
    alone_bag: tuple[int, ...] = ()
    alone_bag_last: int = -1
    last_dead_post_at: int = 0
    # (member_id, epoch seconds) pairs, most recent last.
    last_alone_post_at: tuple[tuple[int, int], ...] = ()


def parse_settings(raw: Any) -> VcCalloutSettings:
    """Settings from the stored payload. Bad rows are dropped, never
    fatal — a hand-edited or old payload just loses the broken part."""
    payload = raw if isinstance(raw, Mapping) else {}
    alone_posts: list[tuple[int, int]] = []
    raw_alone = payload.get("last_alone_post_at")
    if isinstance(raw_alone, Mapping):
        for key, value in raw_alone.items():
            member_id = _safe_id(key)
            stamp = _safe_ts(value)
            if member_id and stamp:
                alone_posts.append((member_id, stamp))
    alone_posts.sort(key=lambda pair: pair[1])
    return VcCalloutSettings(
        channel_id=_safe_id(payload.get("channel_id")),
        ping_role_id=_safe_id(payload.get("ping_role_id")),
        dead_enabled=bool(payload.get("dead_enabled")),
        alone_enabled=bool(payload.get("alone_enabled")),
        bag=_clean_bag(payload.get("bag"), len(CALLOUT_MESSAGES)),
        bag_last=_clean_last(payload.get("bag_last"), len(CALLOUT_MESSAGES)),
        alone_bag=_clean_bag(payload.get("alone_bag"), len(ALONE_MESSAGES)),
        alone_bag_last=_clean_last(payload.get("alone_bag_last"), len(ALONE_MESSAGES)),
        last_dead_post_at=_safe_ts(payload.get("last_dead_post_at")),
        last_alone_post_at=tuple(alone_posts[-MAX_ALONE_COOLDOWN_ENTRIES:]),
    )


def settings_from_config(config: Mapping[str, Any] | None) -> VcCalloutSettings:
    if not isinstance(config, Mapping):
        return VcCalloutSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def settings_payload(settings: VcCalloutSettings) -> dict[str, Any]:
    return {
        "channel_id": int(settings.channel_id),
        "ping_role_id": int(settings.ping_role_id),
        "dead_enabled": bool(settings.dead_enabled),
        "alone_enabled": bool(settings.alone_enabled),
        "bag": [int(index) for index in settings.bag],
        "bag_last": int(settings.bag_last),
        "alone_bag": [int(index) for index in settings.alone_bag],
        "alone_bag_last": int(settings.alone_bag_last),
        "last_dead_post_at": int(settings.last_dead_post_at),
        "last_alone_post_at": {
            str(int(member_id)): int(stamp)
            for member_id, stamp in settings.last_alone_post_at
        },
    }


def set_channel(settings: VcCalloutSettings, channel_id: int) -> VcCalloutSettings:
    return replace(settings, channel_id=_safe_id(channel_id))


def set_ping_role(settings: VcCalloutSettings, role_id: int) -> VcCalloutSettings:
    return replace(settings, ping_role_id=_safe_id(role_id))


def set_dead_enabled(settings: VcCalloutSettings, enabled: bool) -> VcCalloutSettings:
    return replace(settings, dead_enabled=bool(enabled))


def set_alone_enabled(settings: VcCalloutSettings, enabled: bool) -> VcCalloutSettings:
    return replace(settings, alone_enabled=bool(enabled))


def _draw(bag: tuple[int, ...], last: int, size: int, rng: Any) -> tuple[int, tuple[int, ...]]:
    remaining = list(bag)
    if not remaining:
        remaining = list(range(size))
        (rng if rng is not None else random).shuffle(remaining)
        if len(remaining) > 1 and remaining[0] == int(last):
            remaining[0], remaining[1] = remaining[1], remaining[0]
    index = remaining.pop(0)
    return index, tuple(remaining)


def draw_callout(
    settings: VcCalloutSettings, *, alone: bool = False, rng: Any = None,
) -> tuple[str, VcCalloutSettings]:
    """Draw the next template. ``alone=True`` draws from the
    {member} subset (the alone-in-VC nudge only); anything else
    draws from the general pack. Returns ``(template, settings)``
    with the matching bag advanced — the caller persists the
    settings so the rotation survives restarts."""
    if alone:
        index, bag = _draw(settings.alone_bag, settings.alone_bag_last, len(ALONE_MESSAGES), rng)
        return ALONE_MESSAGES[index], replace(settings, alone_bag=bag, alone_bag_last=int(index))
    index, bag = _draw(settings.bag, settings.bag_last, len(CALLOUT_MESSAGES), rng)
    return CALLOUT_MESSAGES[index], replace(settings, bag=bag, bag_last=int(index))


def render_callout(
    template: str, *, server_name: str,
    channel_mention: Optional[str] = None, member_mention: Optional[str] = None,
) -> str:
    """Render one template. ``{channel}`` falls back to the plain
    words "voice chat" when no channel context exists; whitespace
    is normalised so no render can carry a double space."""
    text = str(template or "")
    text = text.replace("{server}", str(server_name or "this server"))
    text = text.replace("{channel}", str(channel_mention or "voice chat"))
    text = text.replace("{member}", str(member_mention or "Someone"))
    return " ".join(text.split())


def preview_callouts(
    *, server_name: str, count: int = 3, rng: Any = None,
    channel_mention: Optional[str] = None,
) -> list[str]:
    """A few rendered samples from the general pack. A preview
    never touches the rotation state — it is a look, not a draw."""
    picks = (rng if rng is not None else random).sample(
        list(CALLOUT_MESSAGES), min(max(1, int(count)), len(CALLOUT_MESSAGES)),
    )
    return [
        render_callout(template, server_name=server_name, channel_mention=channel_mention)
        for template in picks
    ]


def dead_vc_should_post(
    settings: VcCalloutSettings, *, empty_for_seconds: int, online_count: int, now: int,
) -> bool:
    """The dead-VC rule, exactly as the panel states it: the toggle
    is on, every voice channel has been empty for at least
    DEAD_EMPTY_SECONDS straight, at least DEAD_MIN_ONLINE non-bot
    members are online, and the per-server cooldown has passed."""
    if not settings.dead_enabled:
        return False
    if int(empty_for_seconds) < DEAD_EMPTY_SECONDS:
        return False
    if int(online_count) < DEAD_MIN_ONLINE:
        return False
    if int(now) - int(settings.last_dead_post_at) < DEAD_COOLDOWN_SECONDS:
        return False
    return True


def alone_should_post(
    settings: VcCalloutSettings, *, member_id: int, sat_for_seconds: int,
    already_nudged: bool, now: int,
) -> bool:
    """The alone-in-VC rule, exactly as the panel states it: the
    toggle is on, the member has sat alone for at least
    ALONE_SIT_SECONDS, this sitting has not been nudged yet, and
    the per-member cooldown has passed."""
    if not settings.alone_enabled:
        return False
    if int(sat_for_seconds) < ALONE_SIT_SECONDS:
        return False
    if already_nudged:
        return False
    last = dict(settings.last_alone_post_at).get(_safe_id(member_id), 0)
    if int(now) - int(last) < ALONE_COOLDOWN_SECONDS:
        return False
    return True


def record_dead_post(settings: VcCalloutSettings, *, now: int) -> VcCalloutSettings:
    return replace(settings, last_dead_post_at=int(now))


def record_alone_post(
    settings: VcCalloutSettings, *, member_id: int, now: int,
) -> VcCalloutSettings:
    entries = dict(settings.last_alone_post_at)
    target = _safe_id(member_id)
    if not target:
        return settings
    entries[target] = int(now)
    ordered = sorted(entries.items(), key=lambda pair: pair[1])
    return replace(
        settings,
        last_alone_post_at=tuple(ordered[-MAX_ALONE_COOLDOWN_ENTRIES:]),
    )


__all__ = [
    "ALONE_COOLDOWN_SECONDS",
    "ALONE_SIT_SECONDS",
    "DEAD_COOLDOWN_SECONDS",
    "DEAD_EMPTY_SECONDS",
    "DEAD_MIN_ONLINE",
    "SETTINGS_KEY",
    "VcCalloutSettings",
    "alone_should_post",
    "dead_vc_should_post",
    "draw_callout",
    "parse_settings",
    "preview_callouts",
    "record_alone_post",
    "record_dead_post",
    "render_callout",
    "set_alone_enabled",
    "set_channel",
    "set_dead_enabled",
    "set_ping_role",
    "settings_from_config",
    "settings_payload",
]
