from __future__ import annotations

"""Join-gate runtime (remainders R3, 2026-12-31).

Called from the join flow (``events.on_member_join``) right after the
Slice 8 raid enforcement, with the risk profile Dank already computed
for the joining member. Depending on the guild's ``join_gate_v1``
settings (see ``join_gate_service``) a high-risk join is flagged to
the mod log, or the member is kicked / banned and the action is
reported. The default mode is off, so nothing changes until a guild
turns the gate on.

Everything fails quietly after a warning: enforcement must never
break the join flow, and a failed kick/ban is never reported as if
it happened.
"""

import logging
from datetime import datetime, timezone
from typing import Any

import discord

from .guild_config import get_guild_config
from .modlog import _post_modlog
from .services import join_gate_service as svc

logger = logging.getLogger(__name__)


def _top_reasons(risk_profile: Any, *, limit: int = 3) -> list[str]:
    if not isinstance(risk_profile, dict):
        return []
    reasons = risk_profile.get("reasons") or risk_profile.get("risk_reasons") or []
    out: list[str] = []
    for reason in reasons or ():
        text = str(reason or "").strip()
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _embed(*, title: str, color: Any, member: Any, score: int, settings: svc.JoinGateSettings, risk_profile: Any) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Member", value=f"{member} (`{getattr(member, 'id', '?')}`)", inline=False)
    embed.add_field(
        name="Risk score",
        value=f"**{score}** — gate threshold is **{int(settings.threshold)}** (mode: **{settings.mode}**)",
        inline=False,
    )
    reasons = _top_reasons(risk_profile)
    if reasons:
        embed.add_field(name="Top reasons", value="\n".join(f"• {r}" for r in reasons), inline=False)
    embed.set_footer(text="Join gate • Protection Center")
    return embed


async def enforce_join_gate(member: Any, risk_profile: Any) -> tuple[str, bool]:
    """Apply the join gate to one joining member.

    Returns ``(raidlog_message, member_gone)``. An empty message with
    ``member_gone=False`` means no visible action was taken (gate off,
    score below threshold, flag-only, or a failed action that must not
    be claimed).
    """
    try:
        guild = getattr(member, "guild", None)
        if guild is None or bool(getattr(member, "bot", False)):
            return "", False
        owner_id = getattr(guild, "owner_id", None)
        if owner_id is not None and int(getattr(member, "id", 0) or 0) == int(owner_id):
            return "", False
        settings = svc.settings_from_config(await get_guild_config(int(guild.id)))
        score = svc.extract_score(risk_profile)
        action = svc.decide(score, settings)
        if action is None:
            return "", False
        if action == "flag":
            await _post_modlog(
                guild,
                _embed(
                    title="🚩 Join gate flag",
                    color=discord.Color.orange(),
                    member=member, score=score, settings=settings,
                    risk_profile=risk_profile,
                ),
            )
            return "", False
        reason = f"Join gate: risk score {score} at or above threshold {int(settings.threshold)}"
        try:
            if action == "kick":
                await member.kick(reason=reason)
            else:
                await member.ban(reason=reason)
        except Exception as exc:
            logger.warning(
                "join gate %s failed guild=%s member=%s: %s",
                action, getattr(guild, "id", "?"), getattr(member, "id", "?"),
                type(exc).__name__,
            )
            return "", False
        if action == "kick":
            title, emoji = "🚪 Join gate kick", "🚪"
        else:
            title, emoji = "🔨 Join gate ban", "🔨"
        await _post_modlog(
            guild,
            _embed(
                title=title,
                color=discord.Color.red(),
                member=member, score=score, settings=settings,
                risk_profile=risk_profile,
            ),
        )
        return (
            f"{emoji} **Join gate {action}:** {member} (`{getattr(member, 'id', '?')}`) — "
            f"risk score **{score}** at or above the threshold of **{int(settings.threshold)}**.",
            True,
        )
    except Exception as exc:
        logger.warning("join gate enforcement failed: %s", type(exc).__name__)
        return "", False


__all__ = ["enforce_join_gate"]
