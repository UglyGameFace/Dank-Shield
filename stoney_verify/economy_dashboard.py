from __future__ import annotations

"""Economy snapshot + settings apply for the dashboard.

The economy settings live in the canonical guild config under
``economy_settings_v1`` (see :mod:`stoney_verify.economy_service`) and
member balances live in the bot's own Postgres
(``dank_economy_balances``). The dashboard can read neither store
directly, so — exactly like the leveling slice — it queues bot
commands and this module does the work with the guild in hand:

- ``build_economy_snapshot`` returns the parsed settings (serialized
  through the service's own ``settings_payload``, so every clamp and
  default matches what the bot runs), guild totals (accounts in the
  economy + currency in circulation), the richest members with names
  resolved here, and the service's own min/max bounds so the page can
  label its inputs honestly.
- ``apply_economy_settings`` merges a dashboard patch over the
  CURRENT settings, re-parses the merged payload through
  ``parse_settings`` (the bot's own validation is the only
  validation), writes it through the one guild-config write path,
  then RE-READS the config and compares every patched field. The
  dashboard reports "saved" only when this returns ``status: ok``.

Enabling or disabling the economy is a settings field like any other
here — this module never flips it on its own; only a dashboard patch
that carries ``enabled`` changes it.
"""

from typing import Any, Mapping

from .economy_service import (
    MAX_CURRENCY_NAME_LENGTH,
    MAX_DAILY_AMOUNT,
    MAX_EARN_AMOUNT,
    MAX_MAX_BET,
    MAX_PAY_CAP,
    MAX_PAY_COOLDOWN_SECONDS,
    MAX_WEEKLY_AMOUNT,
    MAX_WORK_AMOUNT,
    MAX_WORK_COOLDOWN_SECONDS,
    MIN_DAILY_AMOUNT,
    MIN_EARN_AMOUNT,
    MIN_MAX_BET,
    MIN_PAY_CAP,
    MIN_WEEKLY_AMOUNT,
    MIN_WORK_AMOUNT,
    SETTINGS_KEY,
    EconomyUnavailable,
    economy_totals,
    leaderboard,
    parse_settings,
    settings_from_config,
    settings_payload,
)
from .guild_config import get_guild_config, upsert_guild_config

# Payload keys a dashboard patch may touch — the full settings payload.
# The merge base is the current full payload, never a blank slate, so
# a partial patch cannot reset fields it did not mention.
EDITABLE_KEYS = frozenset({
    "enabled",
    "currency_name",
    "daily_amount",
    "earn_amount",
    "pay_cap",
    "pay_cooldown_seconds",
    "weekly_amount",
    "work_min_amount",
    "work_max_amount",
    "work_cooldown_seconds",
    "gambling_enabled",
    "max_bet",
})

LEADERBOARD_LIMIT_MAX = 25  # economy_service._leaderboard_sync's own cap

# The service's clamp bounds, shipped with the snapshot so the page's
# inputs carry the same limits the bot enforces.
BOUNDS = {
    "currency_name_max_length": MAX_CURRENCY_NAME_LENGTH,
    "daily_amount": [MIN_DAILY_AMOUNT, MAX_DAILY_AMOUNT],
    "earn_amount": [MIN_EARN_AMOUNT, MAX_EARN_AMOUNT],
    "pay_cap": [MIN_PAY_CAP, MAX_PAY_CAP],
    "pay_cooldown_seconds": [0, MAX_PAY_COOLDOWN_SECONDS],
    "weekly_amount": [MIN_WEEKLY_AMOUNT, MAX_WEEKLY_AMOUNT],
    "work_amount": [MIN_WORK_AMOUNT, MAX_WORK_AMOUNT],
    "work_cooldown_seconds": [0, MAX_WORK_COOLDOWN_SECONDS],
    "max_bet": [MIN_MAX_BET, MAX_MAX_BET],
}


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(LEADERBOARD_LIMIT_MAX, value))


async def _member_name(guild: Any, user_id: int) -> str | None:
    member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            member = None
    if member is None:
        return None
    name = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "").strip()
    return name or None


async def build_economy_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's economy (bot-command path)."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    settings = settings_from_config(config)

    balances_available = True
    totals = {"accounts": 0, "circulation": 0}
    entries: list[dict[str, Any]] = []
    try:
        totals = await economy_totals(guild_id)
    except EconomyUnavailable:
        balances_available = False
    # The service's leaderboard needs a valid caller id for its rank
    # lookup; the bot's own member id serves (its rank is discarded).
    caller_id = int(getattr(getattr(guild, "me", None), "id", 0) or 0)
    rows: list = []
    if balances_available and caller_id > 0:
        try:
            rows, _rank, _mine = await leaderboard(guild_id, caller_id, _clamp_limit(limit))
        except EconomyUnavailable:
            balances_available = False
            rows = []
    for index, (user_id, balance) in enumerate(rows):
        entries.append(
            {
                "rank": index + 1,
                "user_id": str(int(user_id)),
                "name": await _member_name(guild, int(user_id)),
                "balance": int(balance),
            }
        )

    return {
        "status": "ok",
        "settings": settings_payload(settings),
        "bounds": BOUNDS,
        "balances_available": balances_available,
        "totals": totals,
        "leaderboard": entries,
    }


async def apply_economy_settings(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a dashboard patch into the guild's economy settings.

    Returns the read-back settings plus per-field verification:
    ``status`` is ``"ok"`` only when every patched field reads back
    exactly as intended after the write.
    """
    guild_id = int(guild.id)
    current = settings_from_config(await get_guild_config(guild_id))
    merged: dict[str, Any] = dict(settings_payload(current))
    applied: list[str] = []

    for key, value in dict(patch or {}).items():
        if key not in EDITABLE_KEYS:
            continue
        merged[key] = value
        applied.append(key)

    parsed = parse_settings(merged)
    intended = settings_payload(parsed)
    await upsert_guild_config(guild_id, {SETTINGS_KEY: intended})
    saved = settings_from_config(await get_guild_config(guild_id))
    actual = settings_payload(saved)
    mismatches = [key for key in applied if intended.get(key) != actual.get(key)]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "settings": actual,
        "bounds": BOUNDS,
    }


__all__ = [
    "BOUNDS",
    "EDITABLE_KEYS",
    "apply_economy_settings",
    "build_economy_snapshot",
]
