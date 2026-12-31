from __future__ import annotations

"""Read-only server status for the staff `/dank home`.

Each source is loaded independently with a short time limit. A source that is
slow or broken shows as unknown instead of blocking or failing the home
screen. Nothing here writes config or changes Discord state.
"""

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, TypeVar

import discord

from ..setup_service_state import SetupPhase

T = TypeVar("T")

HOME_STATUS_SOURCE_TIMEOUT_SECONDS = 1.8
HOME_ATTENTION_LIMIT = 4

PROTECTION_LABELS = {
    "off": "Off",
    "safe": "On · Safe",
    "strict": "On · Strict",
    "custom": "On · Custom",
}


@dataclass(frozen=True)
class AttentionItem:
    text: str
    feature_key: str
    button_label: str


@dataclass(frozen=True)
class HomeStatus:
    guild_name: str
    setup: Optional[SetupPhase] = None
    protection: Optional[str] = None
    open_tickets: Optional[int] = None
    pending_verification: Optional[int] = None
    @property
    def setup_done(self) -> Optional[bool]:
        """Derived completion: True only in the complete phase.

        Setup state is a phase (see ``setup_service_state.setup_phase``)
        derived from verified configuration — a server with every
        required item configured is complete, whether or not the
        optional guided test was ever run, and a server missing a
        required item is not complete no matter what was attested.
        """

        if self.setup is None:
            return None
        return bool(self.setup.is_complete)

    @property
    def setup_label(self) -> str:
        if self.setup is None:
            return "Unknown"
        return self.setup.status_label

    @property
    def protection_label(self) -> str:
        return PROTECTION_LABELS.get(str(self.protection or ""), "Unknown")

    @property
    def tickets_label(self) -> str:
        return "Unknown" if self.open_tickets is None else str(self.open_tickets)

    @property
    def attention(self) -> list[AttentionItem]:
        items: list[AttentionItem] = []
        if self.setup is not None and not self.setup.is_complete:
            # Same words the Setup panel itself uses for this phase
            # (setup_phase is the one source). A non-complete phase is
            # always a genuine gap — no plan chosen, or a required item
            # missing — and next_step names the exact piece, so this
            # item is always actionable truth. A fully configured
            # server is in the complete phase, so the guided test's
            # optional checklist can never appear here (2026-12-31:
            # it previously nagged fully configured servers forever).
            items.append(
                AttentionItem(
                    f"Setup — {self.setup.status_label}: {self.setup.next_step}",
                    "setup_center",
                    self.setup.primary_action_label,
                )
            )
        if self.pending_verification:
            count = int(self.pending_verification)
            people = "person is" if count == 1 else "people are"
            items.append(
                AttentionItem(f"{count} {people} waiting to be verified.", "verification", "Review verifications")
            )
        if self.protection == "off":
            # "Safe Defaults" is the protection centre's real one-press
            # control that turns protection on from off; the route button
            # names the control the user will actually find there.
            items.append(AttentionItem("Spam and raid protection is off.", "protection", "Safe Defaults"))
        if self.open_tickets:
            count = int(self.open_tickets)
            items.append(
                AttentionItem(
                    f"{count} open ticket{'s' if count != 1 else ''}.",
                    "tickets",
                    "Open tickets",
                )
            )
        return items[:HOME_ATTENTION_LIMIT]

    @property
    def headline(self) -> str:
        count = len(self.attention)
        if count == 0:
            return "Everything looks good"
        return "1 thing needs you" if count == 1 else f"{count} things need you"


async def _bounded(loader: Callable[[], Awaitable[T]], timeout: float) -> Optional[T]:
    try:
        return await asyncio.wait_for(loader(), timeout=timeout)
    except Exception:
        return None


def _cfg_value(cfg: Any, key: str) -> Any:
    from .public_protection_center import _cfg_value as protection_cfg_value

    return protection_cfg_value(cfg, key, None)


def pending_verification_count(guild: discord.Guild, cfg: Any) -> Optional[int]:
    """Members currently holding this server's saved Unverified role."""

    try:
        role_id = int(_cfg_value(cfg, "unverified_role_id") or 0)
    except (TypeError, ValueError):
        return None
    if role_id <= 0:
        return None
    role = guild.get_role(role_id)
    if role is None:
        return None
    return sum(1 for member in role.members if not getattr(member, "bot", False))


async def load_home_status(
    guild: discord.Guild,
    *,
    timeout: float = HOME_STATUS_SOURCE_TIMEOUT_SECONDS,
) -> HomeStatus:
    async def load_config() -> Any:
        from stoney_verify.guild_config import get_guild_config

        return await get_guild_config(int(guild.id))

    async def load_protection_mode(cfg: Any) -> Optional[str]:
        from .public_protection_center import _load_spam_settings, _protection_state

        spam, source = await _load_spam_settings(int(guild.id))
        if str(source or "").startswith("unavailable:"):
            return None
        return _protection_state(cfg, spam)

    async def load_open_tickets() -> int:
        from stoney_verify.tickets_new.repository import list_open_tickets_for_guild

        return len(await list_open_tickets_for_guild(guild_id=int(guild.id)))

    async def load_setup_phase(cfg: Any) -> Optional[SetupPhase]:
        # The Setup panel's own progress computation, fed through the one
        # shared phase derivation — home/Check must never restate setup
        # state from the finished flag alone. The phase derives from
        # verified configuration, so home needs nothing from the guided
        # test's attestation record.
        from ..setup_service_state import service_state_from_config, setup_phase
        from .public_setup_recommend import _setup_progress

        progress_text, done, total, next_step = await _setup_progress(guild)
        if str(progress_text or "").startswith("🚫") or int(total or 0) <= 0:
            return None
        state = service_state_from_config(cfg)
        return setup_phase(
            started=bool(state.setup_choice),
            done=int(done or 0),
            total=int(total or 0),
            completed=bool(state.completed),
            next_step=str(next_step or ""),
        )

    cfg, open_tickets = await asyncio.gather(
        _bounded(load_config, timeout),
        _bounded(load_open_tickets, timeout),
    )
    protection = None
    setup = None
    pending = None
    if cfg is not None:
        protection = await _bounded(lambda: load_protection_mode(cfg), timeout)
        setup = await _bounded(lambda: load_setup_phase(cfg), timeout)
        try:
            pending = pending_verification_count(guild, cfg)
        except Exception:
            pending = None

    return HomeStatus(
        guild_name=str(getattr(guild, "name", "") or "This server"),
        setup=setup,
        protection=protection,
        open_tickets=open_tickets,
        pending_verification=pending,
    )


__all__ = [
    "AttentionItem",
    "HomeStatus",
    "PROTECTION_LABELS",
    "load_home_status",
    "pending_verification_count",
]
