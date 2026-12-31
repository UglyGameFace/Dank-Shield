from __future__ import annotations

"""Shared voice-activity accumulation (deepening Slice 6, 2026-12-31).

One in-memory tracker fed by voice-state events. It knows nothing
about Discord objects or storage: callers hand it (guild, user,
channel, timestamp) transitions, and a periodic sweep asks it for
whole-minute credits. Each credit is one member's finished minutes
in one channel, and the runtime fans every credit out to BOTH
consumers — analytics voice minutes and leveling voice XP — so the
two features can never disagree about how long someone was in voice.

Rules (stated in the panels too): bots are never tracked (the
runtime filters them), the guild AFK channel counts as not in voice,
and only whole minutes are credited — the leftover seconds stay in
the session and count toward the next minute. A bot restart loses
the open sessions' un-credited minutes; sessions are re-seeded from
whoever is in voice when the runtime installs, and counting starts
from there. Nothing is backfilled or guessed.
"""

from dataclasses import dataclass, field
from typing import Iterable, Optional


@dataclass(frozen=True)
class VoiceCredit:
    guild_id: int
    user_id: int
    channel_id: int
    minutes: int
    role_ids: tuple[int, ...] = ()


@dataclass
class _Session:
    channel_id: int
    credited_through: float  # timestamp up to which minutes were credited
    role_ids: tuple[int, ...] = ()


@dataclass
class VoiceTracker:
    """Open voice sessions keyed by (guild_id, user_id)."""

    sessions: dict[tuple[int, int], _Session] = field(default_factory=dict)

    def join(self, guild_id: int, user_id: int, channel_id: int, *, now: float, role_ids: Iterable[int] = ()) -> None:
        """Start (or restart) a session in ``channel_id`` at ``now``."""
        self.sessions[(int(guild_id), int(user_id))] = _Session(
            channel_id=int(channel_id), credited_through=float(now),
            role_ids=tuple(int(r) for r in role_ids or ()),
        )

    def _credit_upto(self, key: tuple[int, int], now: float) -> Optional[VoiceCredit]:
        session = self.sessions.get(key)
        if session is None:
            return None
        minutes = int((float(now) - session.credited_through) // 60)
        if minutes <= 0:
            return None
        session.credited_through += minutes * 60
        return VoiceCredit(
            guild_id=key[0], user_id=key[1], channel_id=session.channel_id,
            minutes=minutes, role_ids=session.role_ids,
        )

    def leave(self, guild_id: int, user_id: int, *, now: float) -> Optional[VoiceCredit]:
        """End a session, returning its final whole-minute credit."""
        key = (int(guild_id), int(user_id))
        credit = self._credit_upto(key, now)
        self.sessions.pop(key, None)
        return credit

    def switch(self, guild_id: int, user_id: int, channel_id: int, *, now: float, role_ids: Iterable[int] = ()) -> Optional[VoiceCredit]:
        """Move a session to another channel; credits the old channel first."""
        credit = self.leave(guild_id, user_id, now=now)
        self.join(guild_id, user_id, channel_id, now=now, role_ids=role_ids)
        return credit

    def refresh_roles(self, guild_id: int, user_id: int, role_ids: Iterable[int]) -> None:
        session = self.sessions.get((int(guild_id), int(user_id)))
        if session is not None:
            session.role_ids = tuple(int(r) for r in role_ids or ())

    def sweep(self, *, now: float) -> list[VoiceCredit]:
        """Whole-minute credits for every open session (sessions stay open)."""
        credits = []
        for key in list(self.sessions):
            credit = self._credit_upto(key, now)
            if credit is not None:
                credits.append(credit)
        return credits

    def active_guilds(self) -> set[int]:
        return {guild_id for guild_id, _user_id in self.sessions}


__all__ = ["VoiceCredit", "VoiceTracker"]
