"""Staff decision panel for staff ID appeals (Didit / Shufti alternative).

When a member chooses the staff appeal, a human reviews a redacted ID image
in the private verification ticket — the one disclosed exception to the
provider flow. Before this module, both appeal entry points posted only the
disclosure text: no staff view, no Verify / Deny buttons, and no role logic,
so an appeal could never actually be decided from Discord.

This module provides:

- :class:`StaffAppealDecisionView` — a persistent (timeout=None) view with
  Verify / Deny buttons. Like the sibling ``VerifyView`` and the provider
  result views, it is NOT dispatched through ``bot.add_view``; presses are
  routed by the raw ``on_interaction`` handler
  (``interaction_handlers.handle_component_interaction`` →
  ``verify_ui.maybe_handle_verify_ui_interaction``), which is the healthy
  registration class for every ``sv:verify:*`` surface in this codebase.
- :func:`post_staff_appeal_panel` — posts the panel into the ticket when an
  appeal starts, deduped against an already-open panel, and re-postable
  after a decision so a denied member can appeal again with a clearer image.
- :func:`build_staff_appeal_decision_record` — the ONLY record shape a staff
  appeal decision produces: pass/fail, deciding staff, date, and
  ``method="staff_appeal"``. No ID image, name, date of birth, or any other
  ID content is ever accepted, stored, or logged here.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import discord

try:
    from ..globals import bot  # type: ignore
except Exception:  # pragma: no cover - import fallback for isolated tests
    bot = None  # type: ignore

STAFF_APPEAL_METHOD = "staff_appeal"

STAFF_APPEAL_PANEL_MARKER = "stoney_verify:staff_appeal_panel:v1"

VERIFY_ACTION = "appealverify"
DENY_ACTION = "appealdeny"

# Channel id -> final result ("approved" / "declined") decided in this
# process. The Discord-side guard is stronger and survives restarts: the
# panel's buttons are disabled on the message itself when a decision lands,
# so a decided panel can never be pressed again. This registry only stops
# duplicate handling inside one process (double clicks, retries).
STAFF_APPEAL_DECIDED: Dict[int, str] = {}


def appeal_decision_custom_id(action: str, owner_id: int) -> str:
    """Custom id for a staff appeal decision button.

    Lives in the ``sv:verify:`` namespace so the existing raw interaction
    router hands it to ``verify_ui.maybe_handle_verify_ui_interaction``,
    where ``parts[2]`` is the action and ``parts[3]`` carries the ticket
    owner's user id.
    """
    return f"sv:verify:{action}:{int(owner_id or 0)}"


def parse_appeal_decision_custom_id(custom_id: str) -> Optional[Tuple[str, int]]:
    """Parse a staff appeal decision custom id, or return None."""
    parts = str(custom_id or "").split(":")
    if len(parts) != 4 or parts[0] != "sv" or parts[1] != "verify":
        return None
    action = parts[2].strip().lower()
    if action not in {VERIFY_ACTION, DENY_ACTION}:
        return None
    try:
        owner_id = int(parts[3])
    except Exception:
        return None
    if owner_id <= 0:
        return None
    return action, owner_id


def build_staff_appeal_decision_record(
    *,
    result: str,
    staff_id: int,
    user_id: int,
    channel_id: int,
    decided_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The complete record of a staff appeal decision — allowlisted keys only.

    ``result`` is constrained to approved/declined; anything else becomes
    "other". No field here can carry ID content: the record is built from
    ids, a timestamp, and the fixed method marker only.
    """
    clean_result = str(result or "").strip().lower()
    if clean_result not in {"approved", "declined"}:
        clean_result = "other"
    ts = decided_at or datetime.now(timezone.utc)
    return {
        "result": clean_result,
        "method": STAFF_APPEAL_METHOD,
        "decided_by": int(staff_id or 0) or None,
        "decided_at": ts.isoformat(),
        "user_id": int(user_id or 0) or None,
        "channel_id": int(channel_id or 0) or None,
    }


def appeal_decision_for(channel_id: int) -> Optional[str]:
    try:
        return STAFF_APPEAL_DECIDED.get(int(channel_id or 0))
    except Exception:
        return None


def mark_appeal_decided(channel_id: int, result: str) -> None:
    try:
        STAFF_APPEAL_DECIDED[int(channel_id or 0)] = str(result or "")
    except Exception:
        pass


def clear_appeal_decided(channel_id: int) -> None:
    try:
        STAFF_APPEAL_DECIDED.pop(int(channel_id or 0), None)
    except Exception:
        pass


class StaffAppealDecisionView(discord.ui.View):
    """Staff-only Verify / Deny buttons for one member's appeal.

    Dispatch is via the raw interaction handler (see module docstring), so
    the callbacks on this view are intentionally not used; the buttons are
    inert carriers of their custom ids, exactly like ``VerifyView``.
    """

    def __init__(self, *, owner_id: int, decided: bool = False):
        super().__init__(timeout=None)
        self.owner_id = int(owner_id or 0)
        self.add_item(
            discord.ui.Button(
                label="Verify",
                style=discord.ButtonStyle.success,
                emoji="✅",
                custom_id=appeal_decision_custom_id(VERIFY_ACTION, self.owner_id),
                row=0,
                disabled=bool(decided),
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Deny",
                style=discord.ButtonStyle.danger,
                emoji="⛔",
                custom_id=appeal_decision_custom_id(DENY_ACTION, self.owner_id),
                row=0,
                disabled=bool(decided),
            )
        )


def build_staff_appeal_panel_embed(
    *,
    member_mention: str = "",
    member_id: int = 0,
) -> discord.Embed:
    mention = str(member_mention or "").strip()
    if not mention and int(member_id or 0) > 0:
        mention = f"<@{int(member_id)}>"
    e = discord.Embed(
        title="🙋 Staff Appeal — Decision Needed",
        color=discord.Color.orange(),
        description=(
            f"{mention} chose the staff appeal and will post a redacted ID "
            "image in this ticket.\n\n"
            "**Staff only:** check that the date of birth on the image shows "
            "the member is **21 or older**, then press **Verify** or "
            "**Deny**.\n\n"
            "Nothing from the ID is recorded — only the pass/fail result, "
            "your staff id, and the date are saved."
        ),
    )
    e.set_footer(text=STAFF_APPEAL_PANEL_MARKER)
    return e


def build_staff_appeal_result_embed(
    record: Dict[str, Any],
    *,
    member_mention: str = "",
) -> discord.Embed:
    approved = record.get("result") == "approved"
    mention = str(member_mention or "").strip()
    if not mention and record.get("user_id"):
        mention = f"<@{int(record['user_id'])}>"
    staff_id = record.get("decided_by")
    staff_mention = f"<@{int(staff_id)}>" if staff_id else "a staff member"
    if approved:
        e = discord.Embed(
            title="✅ Verified by Staff Appeal",
            color=discord.Color.green(),
            description=(
                f"{mention} was verified by {staff_mention} through the "
                "staff appeal. The **Verified** role has been granted and "
                "**Unverified** removed."
            ),
        )
    else:
        e = discord.Embed(
            title="⛔ Staff Appeal Denied",
            color=discord.Color.red(),
            description=(
                f"{mention} — staff could not confirm from that image that "
                "you are 21 or older, so this appeal was denied by "
                f"{staff_mention}. You keep the **Unverified** role.\n\n"
                "You can still verify either way:\n"
                "• Run the automated **Verify with ID** check in this ticket "
                "(Didit, or Shufti if Didit can't complete it), or\n"
                "• Post a clearer redacted ID image and press **Ask Staff "
                "to Verify Me Instead** again for a new appeal."
            ),
        )
    e.set_footer(text=f"Method: staff appeal • {record.get('decided_at') or ''}")
    return e


async def _find_open_panel_message(channel: discord.TextChannel):
    """Return this bot's undecided staff appeal panel message, if present."""
    try:
        me_id = int(getattr(getattr(bot, "user", None), "id", 0) or 0)
        async for msg in channel.history(limit=80):
            if me_id and int(getattr(getattr(msg, "author", None), "id", 0) or 0) != me_id:
                continue
            if not msg.embeds:
                continue
            footer_text = str(
                getattr(getattr(msg.embeds[0], "footer", None), "text", "") or ""
            )
            if STAFF_APPEAL_PANEL_MARKER not in footer_text:
                continue
            # A decided panel carries disabled buttons; only an undecided
            # panel counts as open.
            try:
                components = msg.components or []
                buttons = [
                    c
                    for row in components
                    for c in (getattr(row, "children", None) or [])
                ]
                if buttons and all(getattr(b, "disabled", False) for b in buttons):
                    continue
            except Exception:
                pass
            return msg
    except Exception:
        pass
    return None


async def post_staff_appeal_panel(
    channel: discord.TextChannel,
    *,
    owner_id: int,
    owner_member: Optional[discord.Member] = None,
) -> str:
    """Post the staff decision panel for an appeal. Returns a status word.

    "posted" — a new panel was sent; "existing" — an undecided panel is
    already in the ticket; "" — posting failed. Starting a fresh appeal
    after a decision clears the decided registry so the new panel is live.
    """
    if not isinstance(channel, discord.TextChannel):
        return ""
    oid = int(owner_id or getattr(owner_member, "id", 0) or 0)
    if oid <= 0:
        return ""

    if appeal_decision_for(channel.id):
        clear_appeal_decided(channel.id)
    else:
        existing = await _find_open_panel_message(channel)
        if existing is not None:
            return "existing"

    mention = ""
    try:
        if isinstance(owner_member, discord.Member):
            mention = owner_member.mention
    except Exception:
        mention = ""

    try:
        await channel.send(
            embed=build_staff_appeal_panel_embed(
                member_mention=mention,
                member_id=oid,
            ),
            view=StaffAppealDecisionView(owner_id=oid),
        )
        return "posted"
    except Exception:
        return ""


async def disable_staff_appeal_panel(
    message: Optional[discord.Message],
    *,
    owner_id: int,
) -> None:
    """Disable both buttons on a decided panel message (best effort)."""
    if message is None:
        return
    try:
        await message.edit(view=StaffAppealDecisionView(owner_id=owner_id, decided=True))
    except Exception:
        pass


__all__ = [
    "STAFF_APPEAL_METHOD",
    "STAFF_APPEAL_PANEL_MARKER",
    "VERIFY_ACTION",
    "DENY_ACTION",
    "StaffAppealDecisionView",
    "appeal_decision_custom_id",
    "parse_appeal_decision_custom_id",
    "build_staff_appeal_decision_record",
    "build_staff_appeal_panel_embed",
    "build_staff_appeal_result_embed",
    "post_staff_appeal_panel",
    "disable_staff_appeal_panel",
    "appeal_decision_for",
    "mark_appeal_decided",
    "clear_appeal_decided",
]
