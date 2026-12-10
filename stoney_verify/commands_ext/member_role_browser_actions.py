from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Optional

import discord

from .member_role_browser_common import (
    OwnedView,
    action_blockers,
    action_lock,
    apply_staff_basic_verification,
    display_name,
    record_member_action,
    reply_ephemeral,
    require_review,
    role_action_blockers,
    timestamp,
    trim,
    unban_blockers,
)
from .member_role_browser_review import open_review_panel
from .member_message_presets import build_presets, fetch_rules_text, render_preset
from ..ui.picker import DankPickerView, DankRoleSelect, make_choice


_DESTRUCTIVE_PRECHECK_TIMEOUT_SECONDS = 8.0
_DESTRUCTIVE_DISCORD_TIMEOUT_SECONDS = 15.0
_MEMBER_CARD_ROLE_LIMIT = 12

# Timeout presets shown in the modal (label, minutes). Discord's maximum is 28 days.
TIMEOUT_PRESETS: tuple[tuple[str, int], ...] = (
    ("10 minutes", 10),
    ("1 hour", 60),
    ("6 hours", 360),
    ("1 day", 1440),
    ("1 week", 10080),
)
TIMEOUT_DEFAULT_MINUTES = 60
TIMEOUT_MAX_MINUTES = 40320


def resolve_timeout_minutes(preset: str, custom: str) -> tuple[Optional[int], str]:
    """Pick the timeout length: exact minutes win over the preset when given.

    Returns ``(minutes, "")`` or ``(None, error message)``.
    """

    raw = str(custom or "").strip()
    if raw:
        try:
            minutes = int(raw)
        except ValueError:
            return None, "❌ Exact minutes must be a whole number."
    else:
        try:
            minutes = int(str(preset or TIMEOUT_DEFAULT_MINUTES).strip())
        except ValueError:
            minutes = TIMEOUT_DEFAULT_MINUTES
    if minutes < 1 or minutes > TIMEOUT_MAX_MINUTES:
        return None, "❌ Duration must be between 1 and 40,320 minutes (28 days)."
    return minutes, ""


def describe_minutes(minutes: int) -> str:
    for label, value in TIMEOUT_PRESETS:
        if value == minutes:
            return label
    return f"{minutes} minute(s)"


# ---------------------------------------------------------------------------
# Member panel context (verification provenance + stored member/entry facts)
#
# The stored facts come from the tickets member-context service
# (guild_members + member_events). The embed builder below stays pure: it
# takes plain dicts, so it is unit-testable without a database. Fetching
# happens in fetch_member_panel_context(), called by the views/callers.
# ---------------------------------------------------------------------------

_PANEL_CONTEXT_TIMEOUT_SECONDS = 8.0

_VERIFICATION_EVENT_TYPES = (
    "verification_approved",
    "verification_denied",
    "verification_resubmit_requested",
    "verification_updated",
    "provider_verification_result",
)

# verification_source values recorded by verification_new/service.py.
_VERIFICATION_METHOD_LABELS: dict[str, str] = {
    "staff_appeal": "Manual staff ID review (staff appeal)",
    "ticket_staff_approval": "Staff approval in ticket",
    "vc_staff_approval": "Staff approval in VC",
    "ticket_staff_denial": "Staff denial in ticket",
    "vc_staff_denial": "Staff denial in VC",
    "ticket_resubmit_requested": "Staff asked for a resubmission in ticket",
}

_PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "didit": "Didit",
    "shufti": "Shufti",
}


def _panel_text(value: Any) -> str:
    return str(value or "").strip()


def _panel_timestamp(value: Any) -> str:
    """Render a datetime or an ISO timestamp string as a Discord timestamp."""
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return value.strip()
        return timestamp(parsed)
    return timestamp(value if isinstance(value, datetime) else None)


def _verification_status_label(member_row: Optional[dict]) -> str:
    """Mirror of tickets_new.member_context_service._derive_verification_label.

    Mirrored (not imported) so this module keeps no import cycle with the
    tickets package; the two must change together.
    """
    if not isinstance(member_row, dict):
        return "Not Synced Yet"
    if member_row.get("has_staff_role"):
        return "Staff"
    if member_row.get("has_verified_role"):
        return "Verified"
    if member_row.get("has_unverified"):
        return "Pending Verification"
    role_state = _panel_text(member_row.get("role_state")).lower()
    if role_state == "staff_ok":
        return "Staff"
    if role_state == "verified_ok":
        return "Verified"
    if role_state == "unverified_only":
        return "Pending Verification"
    if role_state in {
        "verified_conflict",
        "staff_conflict",
        "missing_verified_role",
        "missing_unverified",
    }:
        return "Needs Review"
    if role_state == "left_guild":
        return "Left Guild"
    return "Not Synced Yet"


def _provider_from_actor(name: Any) -> str:
    text = _panel_text(name).lower()
    if text.startswith("system:provider:"):
        return text.split(":", 2)[-1]
    return ""


def _latest_verification_events(events: Any) -> tuple[Optional[dict], Optional[dict]]:
    """Return (latest provider event, latest approval event) from event rows."""
    provider_event: Optional[dict] = None
    approval_event: Optional[dict] = None
    if isinstance(events, (list, tuple)):
        for event in events:
            if not isinstance(event, dict):
                continue
            meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
            if provider_event is None and (
                event.get("event_type") == "provider_verification_result"
                or _panel_text(meta.get("provider"))
            ):
                provider_event = event
            if approval_event is None and event.get("event_type") == "verification_approved":
                approval_event = event
    return provider_event, approval_event


def _verification_field_value(context: Optional[dict]) -> str:
    if context is None or context.get("lookup_failed"):
        return "⚠️ Verification lookup unavailable."
    row = context.get("member_row") if isinstance(context.get("member_row"), dict) else None
    events = context.get("events")
    provider_event, approval_event = _latest_verification_events(events)

    lines = [f"**Status:** {_verification_status_label(row)}"]
    if row is None and provider_event is None and approval_event is None:
        lines.append("**Method:** Not recorded")
        lines.append("**Verified by:** Not recorded")
        return "\n".join(lines)

    row = row or {}
    provider = ""
    if provider_event is not None:
        meta = provider_event.get("metadata") or {}
        provider = _panel_text(meta.get("provider")).lower()
    if not provider:
        provider = _provider_from_actor(row.get("approved_by_name"))
    if not provider and approval_event is not None:
        provider = _provider_from_actor(approval_event.get("actor_name"))
    provider_label = _PROVIDER_DISPLAY_NAMES.get(provider, provider.title() if provider else "")

    source = _panel_text(row.get("verification_source"))
    if provider:
        method = f"{provider_label} (ID provider)"
    elif source in _VERIFICATION_METHOD_LABELS:
        method = _VERIFICATION_METHOD_LABELS[source]
    elif source:
        method = source.replace("_", " ")
    else:
        method = "Not recorded"

    if source in {"ticket_staff_denial", "vc_staff_denial", "ticket_resubmit_requested"}:
        lines.append(f"**Last decision:** {_VERIFICATION_METHOD_LABELS[source]}")
    else:
        lines.append(f"**Method:** {method}")

    approved_by = _panel_text(row.get("approved_by"))
    approved_by_name = _panel_text(row.get("approved_by_name"))
    if provider:
        lines.append(f"**Verified by:** {provider_label} (automated ID check)")
    elif approved_by_name and _provider_from_actor(approved_by_name):
        lines.append(
            "**Verified by:** "
            + _PROVIDER_DISPLAY_NAMES.get(
                _provider_from_actor(approved_by_name), "ID provider"
            )
            + " (automated ID check)"
        )
    elif approved_by_name:
        if approved_by.isdigit() and int(approved_by) > 0:
            lines.append(f"**Verified by:** {approved_by_name} (<@{approved_by}>)")
        else:
            lines.append(f"**Verified by:** {approved_by_name}")
    else:
        lines.append("**Verified by:** Not recorded")

    when = ""
    when_label = "Verified"
    if approval_event is not None and approval_event.get("created_at"):
        when = _panel_timestamp(approval_event.get("created_at"))
    elif provider_event is not None:
        meta = provider_event.get("metadata") or {}
        if meta.get("decided_at"):
            when = _panel_timestamp(meta.get("decided_at"))
        elif provider_event.get("created_at"):
            when = _panel_timestamp(provider_event.get("created_at"))
    elif row.get("updated_at"):
        when = _panel_timestamp(row.get("updated_at"))
        when_label = "Record updated"
    if when:
        lines.append(f"**{when_label}:** {when}")

    ticket_id = _panel_text(row.get("verification_ticket_id")) or _panel_text(
        row.get("source_ticket_id")
    )
    if not ticket_id and approval_event is not None:
        meta = approval_event.get("metadata") or {}
        ticket_id = _panel_text(meta.get("channel_id"))
    if ticket_id.isdigit():
        lines.append(f"**Verification ticket:** <#{ticket_id}>")

    if provider_event is not None:
        meta = provider_event.get("metadata") or {}
        detail_bits = []
        if meta.get("result"):
            detail_bits.append(f"Result: {_panel_text(meta.get('result'))}")
        if meta.get("over_21") is not None:
            detail_bits.append(f"21+: {'Yes' if meta.get('over_21') else 'No'}")
        if meta.get("session_ref"):
            ref = _panel_text(meta.get("session_ref"))
            detail_bits.append(f"Session: `{trim(ref, 24)}`")
        if detail_bits:
            lines.append("**Provider result:** " + " · ".join(detail_bits))

    reason = _panel_text(row.get("approval_reason"))
    if reason and reason.upper() not in {"APPROVED", "APPROVED (STAFF APPEAL)"}:
        lines.append(f"**Decision:** {trim(reason, 200)}")
    return trim("\n".join(lines), 1024)


def _member_details_field_value(
    member: discord.Member,
    context: Optional[dict],
) -> str:
    lines: list[str] = []
    username = _panel_text(getattr(member, "name", ""))
    if username:
        lines.append(f"**Username:** `{trim(username, 64)}`")
    nickname = _panel_text(getattr(member, "nick", "")) or ""
    row = None
    if isinstance(context, dict) and isinstance(context.get("member_row"), dict):
        row = context["member_row"]
    if not nickname and row is not None:
        nickname = _panel_text(row.get("nickname"))
    if nickname:
        lines.append(f"**Nickname:** {trim(nickname, 64)}")
    top_role = getattr(member, "top_role", None)
    top_label = ""
    try:
        if top_role is not None and not top_role.is_default():
            top_label = _panel_text(getattr(top_role, "mention", ""))
    except Exception:
        top_label = ""
    if not top_label and row is not None:
        top_label = _panel_text(row.get("top_role")) or _panel_text(
            row.get("highest_role_name")
        )
    if top_label:
        lines.append(f"**Top role:** {top_label}")
    if row is not None:
        times_joined = row.get("times_joined") or 0
        times_left = row.get("times_left") or 0
        if times_joined or times_left:
            lines.append(f"**Joins:** {times_joined} joined · {times_left} left")
        if row.get("first_seen_at"):
            lines.append(f"**First seen:** {_panel_timestamp(row.get('first_seen_at'))}")
        if row.get("last_seen_at"):
            lines.append(f"**Last seen:** {_panel_timestamp(row.get('last_seen_at'))}")
        previous: list[str] = []
        for key in ("previous_usernames", "previous_display_names", "previous_nicknames"):
            values = row.get(key)
            if isinstance(values, (list, tuple)):
                previous.extend(_panel_text(v) for v in values if _panel_text(v))
        if previous:
            lines.append(f"**Previously:** {trim(', '.join(previous[:5]), 200)}")
        entry_bits: list[str] = []
        if row.get("entry_method"):
            entry_bits.append(f"Method: {_panel_text(row.get('entry_method'))}")
        if row.get("invite_code"):
            entry_bits.append(f"Invite: `{trim(_panel_text(row.get('invite_code')), 32)}`")
        invited_by_name = _panel_text(row.get("invited_by_name"))
        invited_by = _panel_text(row.get("invited_by"))
        if invited_by_name or invited_by:
            if invited_by.isdigit() and int(invited_by) > 0:
                entry_bits.append(
                    f"Invited by: {invited_by_name or 'Unknown'} (<@{invited_by}>)"
                )
            elif invited_by_name:
                entry_bits.append(f"Invited by: {invited_by_name}")
        vouched_by_name = _panel_text(row.get("vouched_by_name"))
        if vouched_by_name:
            entry_bits.append(f"Vouched by: {vouched_by_name}")
        if entry_bits:
            lines.append("**Entry:** " + " · ".join(entry_bits))
    return trim("\n".join(lines), 1024)


async def fetch_member_panel_context(guild_id: int, user_id: int) -> dict:
    """Fetch the stored member row + verification events for the panel.

    Never raises: a failed lookup returns lookup_failed=True so the panel
    degrades to its live-Discord facts instead of blocking moderation.
    """
    try:
        from stoney_verify.globals import get_supabase

        if not get_supabase():
            return {"member_row": None, "events": [], "lookup_failed": True}
        from stoney_verify.tickets_new.member_context_service import (
            get_guild_member_row,
            list_member_event_rows,
        )

        row, events = await asyncio.wait_for(
            asyncio.gather(
                get_guild_member_row(guild_id=int(guild_id), user_id=int(user_id)),
                list_member_event_rows(
                    guild_id=int(guild_id),
                    user_id=int(user_id),
                    limit=20,
                    event_types=list(_VERIFICATION_EVENT_TYPES),
                ),
            ),
            timeout=_PANEL_CONTEXT_TIMEOUT_SECONDS,
        )
        return {"member_row": row, "events": events or [], "lookup_failed": False}
    except Exception:
        return {"member_row": None, "events": [], "lookup_failed": True}


async def member_detail_embed_with_context(
    member: discord.Member,
    selected_role: Optional[discord.Role],
) -> discord.Embed:
    """member_detail_embed plus the stored verification/member context."""
    guild_id = int(getattr(getattr(member, "guild", None), "id", 0) or 0)
    context = (
        await fetch_member_panel_context(guild_id, int(member.id))
        if guild_id
        else {"member_row": None, "events": [], "lookup_failed": True}
    )
    return member_detail_embed(member, selected_role, context=context)


def member_detail_embed(
    member: discord.Member,
    selected_role: Optional[discord.Role],
    *,
    context: Optional[dict] = None,
) -> discord.Embed:
    # One compact facts line instead of a paragraph of status lines. A single
    # line reads the same on phones, where inline fields stack vertically.
    if member.is_timed_out():
        status = f"⏱️ Timed out until {timestamp(member.timed_out_until, 'f')}"
    else:
        status = "Active"
    facts = (
        f"Joined {timestamp(member.joined_at)} · "
        f"Account made {timestamp(member.created_at)} · {status}"
    )
    embed = discord.Embed(
        title=f"👤 {trim(display_name(member), 200)}",
        description=(
            f"{member.mention} · `{member.id}`"
            + (" · 🤖 Bot" if member.bot else "")
            + f"\n{facts}"
        ),
        color=member.color if member.color.value else discord.Color.blurple(),
    )
    try:
        embed.set_thumbnail(url=member.display_avatar.url)
    except Exception:
        pass

    roles = [
        role.mention
        for role in reversed(member.roles)
        if not role.is_default()
    ]
    shown = roles[:_MEMBER_CARD_ROLE_LIMIT]
    hidden = len(roles) - len(shown)
    embed.add_field(
        name=f"Roles ({len(roles)})",
        value=trim(
            (" ".join(shown) + (f" +{hidden} more" if hidden > 0 else ""))
            if roles
            else "No assigned roles.",
            1024,
        ),
        inline=False,
    )
    embed.add_field(
        name="Verification",
        value=_verification_field_value(context),
        inline=False,
    )
    details = _member_details_field_value(member, context)
    if details:
        embed.add_field(name="Member details", value=details, inline=False)
    if selected_role is not None:
        embed.add_field(
            name="Browser context",
            value=f"Selected from {selected_role.mention}.",
            inline=False,
        )
    embed.set_footer(
        text=(
            "Every destructive action re-checks permissions and role hierarchy "
            "at click time."
        )
    )
    return embed


class MemberActionView(OwnedView):
    # The mobile-panel guardrail caps unpartitioned views at 9 buttons and
    # this card passed that long ago, so the card is split into two focused
    # sections shown one at a time: Moderation (punishments, their undo
    # actions, and the member tools) and Roles (role add/remove). Refresh
    # and Back stay available in both sections. Sections are rebuilt from
    # a cleared view, the partitioning pattern the guardrail recognizes.
    _SECTIONS: dict[str, tuple[tuple[str, int], ...]] = {
        "main": (
            ("Timeout", 0),
            ("Kick", 0),
            ("Ban", 0),
            ("Remove Timeout", 0),
            ("Unban", 0),
            ("Verify", 1),
            ("Review history", 1),
            ("Message", 1),
            ("Refresh", 2),
            ("Back", 2),
            ("Roles", 2),
        ),
        "roles": (
            ("Add Role", 0),
            ("Remove Role", 0),
            ("Refresh", 1),
            ("Back", 1),
            ("Moderation", 1),
        ),
    }

    def __init__(
        self,
        *,
        owner_id: int,
        member: discord.Member,
        browser: Any,
    ) -> None:
        self.member_id = int(member.id)
        self.browser = browser
        super().__init__(owner_id)
        self.section = "main"
        self._items_by_label = {
            str(getattr(item, "label", "")): item for item in self.children
        }
        self._show_section("main")

    def _show_section(self, section: str) -> None:
        layout = self._SECTIONS[section]
        self.section = section
        self.clear_items()
        for label, row in layout:
            item = self._items_by_label[label]
            item.row = row
            self.add_item(item)

    def _member(self, guild: discord.Guild) -> Optional[discord.Member]:
        member = guild.get_member(self.member_id)
        return member if isinstance(member, discord.Member) else None

    async def _fresh_target(
        self,
        interaction: discord.Interaction,
    ) -> Optional[discord.Member]:
        guild = interaction.guild
        if guild is None:
            await reply_ephemeral(interaction, "❌ This moderation action requires a server.")
            return None
        try:
            fetched = await guild.fetch_member(self.member_id)
        except discord.NotFound as exc:
            if getattr(exc, "code", None) == 10007:
                message = "ℹ️ Discord confirms that member is no longer in the server."
            else:
                message = "⚠️ Discord could not confirm current membership. No action was taken."
            await reply_ephemeral(interaction, message)
            return None
        except Exception:
            await reply_ephemeral(
                interaction, "⚠️ Live member lookup failed. No action was taken; try again.",
            )
            return None
        if isinstance(fetched, discord.Member):
            return fetched
        await reply_ephemeral(
            interaction, "⚠️ Discord returned incomplete membership data. No action was taken.",
        )
        return None

    @discord.ui.button(
        label="Verify",
        emoji="✅",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def verify(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self._fresh_target(interaction)
        if target is None:
            return
        blockers = await action_blockers(
            interaction.guild,
            interaction.user,
            target,
            "verify",
        )
        if blockers:
            await reply_ephemeral(
                interaction,
                "❌ Verification blocked:\n• " + "\n• ".join(blockers),
            )
            return
        async with action_lock(interaction.guild.id, target.id, "verify"):
            ok, message = await apply_staff_basic_verification(
                interaction.guild,
                target,
            )
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action="verify",
                reason=message,
                metadata={"ok": bool(ok)},
            )
        await interaction.followup.send(
            ("✅ " if ok else "❌ ") + message,
            ephemeral=True,
        )

    @discord.ui.button(
        label="Review history",
        emoji="🧠",
        style=discord.ButtonStyle.primary,
        row=1,
    )
    async def review(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self._fresh_target(interaction)
        if target is not None:
            await open_review_panel(interaction, target)

    @discord.ui.button(
        label="Message",
        emoji="💬",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def message(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="💬 Message member",
                description=(
                    "Send a **preset message** based on this server's own rules, "
                    "or write a **custom message**."
                ),
                color=discord.Color.blurple(),
            ),
            view=MemberMessageChoiceView(self),
        )

    @discord.ui.button(
        label="Timeout",
        emoji="⏱️",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def timeout_member(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.send_modal(MemberTimeoutModal(self))

    @discord.ui.button(
        label="Kick",
        emoji="👢",
        style=discord.ButtonStyle.danger,
        row=0,
    )
    async def kick(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.send_modal(
            MemberDestructiveActionModal(self, action="kick")
        )

    @discord.ui.button(
        label="Ban",
        emoji="🔨",
        style=discord.ButtonStyle.danger,
        row=0,
    )
    async def ban(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.send_modal(
            MemberDestructiveActionModal(self, action="ban")
        )

    @discord.ui.button(
        label="Remove Timeout",
        emoji="▶️",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def remove_timeout(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self._fresh_target(interaction)
        if target is None:
            return
        blockers = await action_blockers(
            interaction.guild,
            interaction.user,
            target,
            "clear_timeout",
        )
        if blockers:
            await reply_ephemeral(
                interaction,
                "❌ Remove Timeout blocked:\n• " + "\n• ".join(blockers),
            )
            return
        audit_reason = (
            "Timeout removed via Dank Shield member panel by "
            f"{interaction.user} ({interaction.user.id})"
        )
        async with action_lock(interaction.guild.id, target.id, "clear_timeout"):
            if target.is_timed_out():
                try:
                    await target.timeout(None, reason=audit_reason)
                    ok = True
                    changed = True
                    result = f"Timeout removed for {target.mention}."
                except discord.Forbidden:
                    ok = False
                    changed = False
                    result = (
                        "Discord blocked removing the timeout. Check "
                        "Moderate Members and role hierarchy."
                    )
                except Exception as exc:
                    ok = False
                    changed = False
                    result = f"Remove Timeout failed: {type(exc).__name__}."
            else:
                # Same no-op semantics as the bulk Clear Timeout action:
                # nothing to clear is a success with changed=False.
                ok = True
                changed = False
                result = f"{target.mention} does not have an active timeout."
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action="clear_timeout",
                reason=result,
                metadata={"ok": ok, "changed": changed},
            )
        prefix = "✅ " if changed else ("ℹ️ " if ok else "❌ ")
        await interaction.followup.send(prefix + result, ephemeral=True)

    @discord.ui.button(
        label="Unban",
        emoji="🔓",
        style=discord.ButtonStyle.success,
        row=0,
    )
    async def unban(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if guild is None:
            await reply_ephemeral(
                interaction, "❌ This moderation action requires a server."
            )
            return
        # The banned user is no longer a member, so this works from the
        # stored user ID only — never through member resolution.
        blockers = unban_blockers(guild, interaction.user, self.member_id)
        if blockers:
            await reply_ephemeral(
                interaction,
                "❌ Unban blocked:\n• " + "\n• ".join(blockers),
            )
            return
        audit_reason = (
            "Unban via Dank Shield member panel by "
            f"{interaction.user} ({interaction.user.id})"
        )
        async with action_lock(guild.id, self.member_id, "unban"):
            try:
                ban_entry = await guild.fetch_ban(
                    discord.Object(id=self.member_id)
                )
            except discord.NotFound:
                ban_entry = None
            except discord.Forbidden:
                await reply_ephemeral(
                    interaction,
                    "❌ Dank Shield could not check the ban list. "
                    "It needs Ban Members permission.",
                )
                return
            except Exception as exc:
                await reply_ephemeral(
                    interaction,
                    f"❌ Ban lookup failed: {type(exc).__name__}. Nothing changed.",
                )
                return
            if ban_entry is None:
                await record_member_action(
                    guild_id=guild.id,
                    actor_id=interaction.user.id,
                    target_id=self.member_id,
                    action="unban",
                    reason="User was not banned; nothing to unban.",
                    metadata={"ok": True, "changed": False},
                )
                await interaction.followup.send(
                    "ℹ️ That user is not currently banned. Nothing to unban.",
                    ephemeral=True,
                )
                return
            banned_user = (
                getattr(ban_entry, "user", None)
                or discord.Object(id=self.member_id)
            )
            try:
                await guild.unban(banned_user, reason=audit_reason)
                ok = True
                changed = True
                result = f"{display_name(banned_user)} was unbanned."
            except discord.NotFound:
                ok = True
                changed = False
                result = "That user is not currently banned. Nothing to unban."
            except discord.Forbidden:
                ok = False
                changed = False
                result = (
                    "Discord blocked the unban. Check Ban Members and "
                    "role hierarchy."
                )
            except Exception as exc:
                ok = False
                changed = False
                result = f"Unban failed: {type(exc).__name__}."
            await record_member_action(
                guild_id=guild.id,
                actor_id=interaction.user.id,
                target_id=self.member_id,
                action="unban",
                reason=result,
                metadata={"ok": ok, "changed": changed},
            )
        prefix = "✅ " if changed else ("ℹ️ " if ok else "❌ ")
        await interaction.followup.send(prefix + result, ephemeral=True)

    @discord.ui.button(
        label="Add Role",
        emoji="➕",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def add_role(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="➕ Add Role",
                description=(
                    "Choose one role to add. Permissions, protected-role rules, "
                    "and hierarchy will be re-checked."
                ),
                color=discord.Color.blurple(),
            ),
            view=MemberRoleActionView(self, action="add_role"),
        )

    @discord.ui.button(
        label="Remove Role",
        emoji="➖",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def remove_role(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="➖ Remove Role",
                description=(
                    "Choose one role to remove. Permissions, protected-role rules, "
                    "and hierarchy will be re-checked."
                ),
                color=discord.Color.blurple(),
            ),
            view=MemberRoleActionView(self, action="remove_role"),
        )

    @discord.ui.button(
        label="Refresh",
        emoji="🔄",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def refresh(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer()
        target = await self._fresh_target(interaction)
        if target is not None:
            await interaction.edit_original_response(
                embed=await member_detail_embed_with_context(target, self.browser.role),
                view=self,
            )

    @discord.ui.button(
        label="Back",
        emoji="◀️",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def back(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        self.browser.rebuild()
        await interaction.response.edit_message(
            embed=self.browser.render_embed(),
            view=self.browser,
        )

    @discord.ui.button(
        label="Roles",
        emoji="🎭",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def roles_section(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        self._show_section("roles")
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Moderation",
        emoji="🛡️",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def moderation_section(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        self._show_section("main")
        await interaction.response.edit_message(view=self)


class MemberRoleSelect(DankRoleSelect):
    """House role picker for single-member role actions.

    Uses the framework's DankRoleSelect wrapper (owner check, house
    wording); the pick routes into the same add/remove flow the raw
    RoleSelect used.
    """

    def __init__(self, parent: "MemberRoleActionView") -> None:
        self.parent_view = parent
        super().__init__(
            author_id=int(parent.owner_id),
            on_pick=self._apply_role,
            placeholder="Choose a role\u2026",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.custom_id = f"dank_members_browser:{parent.action}"

    async def _apply_role(self, interaction: discord.Interaction, role: discord.Role) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self.parent_view.parent._fresh_target(interaction)
        if not isinstance(role, discord.Role) or target is None:
            return
        blockers = await role_action_blockers(
            interaction.guild,
            interaction.user,
            target,
            role,
            self.parent_view.action,
        )
        if blockers:
            await reply_ephemeral(
                interaction,
                "❌ Role action blocked:\n• " + "\n• ".join(blockers),
            )
            return
        action_label = (
            "added" if self.parent_view.action == "add_role" else "removed"
        )
        async with action_lock(
            interaction.guild.id,
            target.id,
            self.parent_view.action,
        ):
            try:
                audit_reason = (
                    f"Dank Shield member browser by {interaction.user} "
                    f"({interaction.user.id})"
                )
                if self.parent_view.action == "add_role":
                    if role not in target.roles:
                        await target.add_roles(role, reason=audit_reason)
                else:
                    if role in target.roles:
                        await target.remove_roles(role, reason=audit_reason)
                ok = True
                message = (
                    f"{role.mention} was {action_label} for {target.mention}."
                )
            except discord.Forbidden:
                ok = False
                message = (
                    "Discord blocked the role update. Check Manage Roles and "
                    "role hierarchy."
                )
            except Exception as exc:
                ok = False
                message = f"Role update failed: {type(exc).__name__}."
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action=self.parent_view.action,
                reason=f"{role.name} ({role.id})",
                metadata={
                    "ok": ok,
                    "role_id": str(role.id),
                    "role_name": role.name,
                },
            )
        await interaction.followup.send(
            ("✅ " if ok else "❌ ") + message,
            ephemeral=True,
        )


class MemberRoleActionView(OwnedView):
    def __init__(self, parent: MemberActionView, *, action: str) -> None:
        self.parent = parent
        self.action = action
        super().__init__(parent.owner_id)
        self.add_item(MemberRoleSelect(self))

    @discord.ui.button(
        label="Back",
        emoji="◀️",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def back(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await interaction.response.defer()
        target = await self.parent._fresh_target(interaction)
        if target is not None:
            await interaction.edit_original_response(
                embed=await member_detail_embed_with_context(target, self.parent.browser.role),
                view=self.parent,
            )


async def deliver_staff_message(
    parent: "MemberActionView",
    interaction: discord.Interaction,
    text: str,
    *,
    preset_key: str = "",
) -> None:
    """Shared DM delivery for custom + preset messages (same checks/logging
    the original Message modal always used). Assumes response is deferred."""
    if not await require_review(interaction):
        return
    target = await parent._fresh_target(interaction)
    if target is None:
        return
    blockers = await action_blockers(interaction.guild, interaction.user, target, "dm")
    if blockers:
        await reply_ephemeral(interaction, "❌ Message blocked:\n• " + "\n• ".join(blockers))
        return
    try:
        await target.send(str(text or "").strip(), allowed_mentions=discord.AllowedMentions.none())
        ok = True
        result = f"Private message sent to {target.mention}."
    except discord.Forbidden:
        ok = False
        result = "That member has DMs disabled or blocked the bot. No message was sent."
    except Exception as exc:
        ok = False
        result = f"Message failed: {type(exc).__name__}."
    await record_member_action(
        guild_id=interaction.guild.id,
        actor_id=interaction.user.id,
        target_id=target.id,
        action="dm",
        reason=(f"Staff preset message ({preset_key}) sent from member card" if preset_key else "Staff message sent from role browser") if ok else result,
        metadata={"ok": ok, **({"preset": preset_key} if preset_key else {})},
    )
    await interaction.followup.send(("✅ " if ok else "❌ ") + result, ephemeral=True)


class MemberMessageChoiceView(OwnedView):
    def __init__(self, parent: MemberActionView) -> None:
        self.parent = parent
        super().__init__(parent.owner_id)

    @discord.ui.button(label="Preset message", emoji="📋", style=discord.ButtonStyle.primary, row=0)
    async def preset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer()
        cfg = None
        try:
            from stoney_verify.guild_config import get_guild_config
            cfg = await get_guild_config(interaction.guild.id) if interaction.guild else None
        except Exception:
            cfg = None
        rules_text = await fetch_rules_text(interaction.guild, cfg) if interaction.guild else ""
        presets = build_presets(rules_text, server_name=getattr(interaction.guild, "name", ""))
        by_key = {p.key: p for p in presets}
        server_name = getattr(interaction.guild, "name", "") or "the server"

        async def _on_pick(pick_interaction: discord.Interaction, value: str) -> None:
            chosen = by_key.get(value)
            if chosen is None:
                await reply_ephemeral(pick_interaction, "❌ That preset is no longer available.")
                return
            target = await self.parent._fresh_target(pick_interaction)
            if target is None:
                return
            text = render_preset(chosen, server_name=server_name, member_name=display_name(target))
            await pick_interaction.response.edit_message(
                embed=discord.Embed(title="📋 Preset preview", description=text, color=discord.Color.blurple())
                .set_footer(text="This is exactly what will be DMed. You can edit it before sending."),
                view=MemberMessagePreviewView(self.parent, preset_key=chosen.key, text=text),
            )

        picker = DankPickerView(
            author_id=int(self.parent.owner_id),
            choices=[make_choice(p.label, p.key, description=(p.rule_text[:100] if p.rule_text else "")) for p in presets],
            on_pick=_on_pick,
            custom_id="dank_members:message_preset:v1",
            placeholder="Choose a rule / preset…",
            title="Preset message",
        )
        source = "this server's rules" if rules_text.strip() else "generic categories (no readable server rules found)"
        await interaction.edit_original_response(
            embed=discord.Embed(title="📋 Preset message", description=f"Presets from {source}. Pick one to preview it before anything is sent.", color=discord.Color.blurple()),
            view=picker,
        )

    @discord.ui.button(label="Custom message", emoji="✏️", style=discord.ButtonStyle.secondary, row=0)
    async def custom(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(MemberMessageModal(self.parent))

    @discord.ui.button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary, row=0)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer()
        target = await self.parent._fresh_target(interaction)
        if target is not None:
            await interaction.edit_original_response(embed=await member_detail_embed_with_context(target, self.parent.browser.role), view=self.parent)


class MemberMessagePreviewView(OwnedView):
    def __init__(self, parent: MemberActionView, *, preset_key: str, text: str) -> None:
        self.parent = parent
        self.preset_key = preset_key
        self.text = text
        super().__init__(parent.owner_id)

    @discord.ui.button(label="Send", emoji="📨", style=discord.ButtonStyle.success, row=0)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer(ephemeral=True, thinking=True)
        await deliver_staff_message(self.parent, interaction, self.text, preset_key=self.preset_key)

    @discord.ui.button(label="Edit before sending", emoji="✏️", style=discord.ButtonStyle.secondary, row=0)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(MemberMessageModal(self.parent, default_text=self.text, preset_key=self.preset_key))

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.secondary, row=0)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.defer()
        target = await self.parent._fresh_target(interaction)
        if target is not None:
            await interaction.edit_original_response(embed=await member_detail_embed_with_context(target, self.parent.browser.role), view=self.parent)


class MemberMessageModal(discord.ui.Modal, title="Message member"):
    message = discord.ui.TextInput(
        label="Private message",
        style=discord.TextStyle.paragraph,
        max_length=1500,
        placeholder="Please complete verification or contact staff if you need help.",
    )

    def __init__(self, parent: MemberActionView, *, default_text: str = "", preset_key: str = "") -> None:
        super().__init__(timeout=300)
        self.parent = parent
        self.preset_key = preset_key
        if default_text:
            try:
                self.message.default = str(default_text)[:1500]
            except Exception:
                pass

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await deliver_staff_message(self.parent, interaction, str(self.message.value or ""), preset_key=self.preset_key)


def build_duration_select(
    options: list[tuple[str, str]], *, default_value: str,
) -> discord.ui.Select:
    """Shared modal duration select (timeout, prison).

    Lives here because a modal select is the picker census's D-class
    exception: a house View cannot live inside a Modal, so modal selects
    are built raw in this one file.
    """
    return discord.ui.Select(
        options=[
            discord.SelectOption(label=label, value=value, default=value == default_value)
            for label, value in options
        ],
        min_values=1,
        max_values=1,
    )


def _timeout_duration_select() -> discord.ui.Select:
    return build_duration_select(
        [(label, str(minutes)) for label, minutes in TIMEOUT_PRESETS],
        default_value=str(TIMEOUT_DEFAULT_MINUTES),
    )


class MemberTimeoutModal(discord.ui.Modal, title="Timeout member"):
    """One step: pick a length, give a reason. Exact minutes stay available."""

    duration = discord.ui.Label(
        text="How long",
        description="They can still read, but can't chat or join voice.",
        component=_timeout_duration_select(),
    )
    exact_minutes = discord.ui.Label(
        text="Or exact minutes (optional)",
        component=discord.ui.TextInput(
            placeholder="Leave empty to use the length above",
            max_length=6,
            required=False,
        ),
    )
    reason = discord.ui.Label(
        text="Reason",
        description="Saved to the moderation log.",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=400,
            placeholder="Why is this timeout needed?",
        ),
    )

    def __init__(self, parent: MemberActionView) -> None:
        super().__init__(timeout=300)
        self.parent = parent

    def _chosen_minutes(self) -> tuple[Optional[int], str]:
        select = self.duration.component
        values = list(getattr(select, "values", []) or [])
        preset = values[0] if values else str(TIMEOUT_DEFAULT_MINUTES)
        custom = str(getattr(self.exact_minutes.component, "value", "") or "")
        return resolve_timeout_minutes(preset, custom)

    def _reason_text(self) -> str:
        return str(getattr(self.reason.component, "value", "") or "").strip()

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await require_review(interaction):
            return
        target = await self.parent._fresh_target(interaction)
        if target is None:
            return
        minutes, error = self._chosen_minutes()
        if minutes is None:
            await reply_ephemeral(interaction, error)
            return
        blockers = await action_blockers(
            interaction.guild,
            interaction.user,
            target,
            "timeout",
        )
        if blockers:
            await reply_ephemeral(
                interaction,
                "❌ Timeout blocked:\n• " + "\n• ".join(blockers),
            )
            return
        reason = self._reason_text()
        async with action_lock(interaction.guild.id, target.id, "timeout"):
            try:
                until = discord.utils.utcnow() + timedelta(minutes=minutes)
                await target.timeout(
                    until,
                    reason=(
                        f"{reason} | By {interaction.user} "
                        f"({interaction.user.id})"
                    ),
                )
                ok = True
                result = (
                    f"{target.mention} was timed out for "
                    f"**{describe_minutes(minutes)}**."
                )
            except discord.Forbidden:
                ok = False
                result = (
                    "Discord blocked the timeout. Check Moderate Members and "
                    "role hierarchy."
                )
            except Exception as exc:
                ok = False
                result = f"Timeout failed: {type(exc).__name__}."
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action="timeout",
                reason=reason,
                metadata={"ok": ok, "minutes": minutes},
            )
        await interaction.followup.send(
            ("✅ " if ok else "❌ ") + result,
            ephemeral=True,
        )


class MemberDestructiveActionModal(discord.ui.Modal):
    reason = discord.ui.TextInput(
        label="Reason",
        style=discord.TextStyle.paragraph,
        max_length=400,
        placeholder="Required moderation reason",
    )
    confirmation = discord.ui.TextInput(
        label="Type the action to confirm",
        placeholder="KICK or BAN",
        max_length=4,
    )

    def __init__(self, parent: MemberActionView, *, action: str) -> None:
        self.parent = parent
        self.action = action
        super().__init__(title=f"Confirm {action.title()}", timeout=300)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        if not await require_review(interaction):
            return

        try:
            target = await asyncio.wait_for(
                self.parent._fresh_target(interaction),
                timeout=_DESTRUCTIVE_PRECHECK_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            await reply_ephemeral(
                interaction,
                "❌ Member refresh timed out. Nothing happened; try the action again.",
            )
            return
        if target is None:
            return

        if (
            str(self.confirmation.value or "").strip().casefold()
            != self.action.casefold()
        ):
            await reply_ephemeral(
                interaction,
                f"❌ Confirmation did not match `{self.action.upper()}`. "
                "Nothing happened.",
            )
            return

        try:
            blockers = await asyncio.wait_for(
                action_blockers(
                    interaction.guild,
                    interaction.user,
                    target,
                    self.action,
                ),
                timeout=_DESTRUCTIVE_PRECHECK_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            await reply_ephemeral(
                interaction,
                "❌ Moderation safety checks timed out. Nothing happened; try again.",
            )
            return
        if blockers:
            await reply_ephemeral(
                interaction,
                f"❌ {self.action.title()} blocked:\n• "
                + "\n• ".join(blockers),
            )
            return

        reason = str(self.reason.value or "").strip()
        audit_reason = (
            f"{reason} | By {interaction.user} ({interaction.user.id})"
        )

        async with action_lock(
            interaction.guild.id,
            target.id,
            self.action,
        ):
            try:
                if self.action == "kick":
                    await asyncio.wait_for(
                        target.kick(reason=audit_reason),
                        timeout=_DESTRUCTIVE_DISCORD_TIMEOUT_SECONDS,
                    )
                else:
                    await asyncio.wait_for(
                        interaction.guild.ban(
                            target,
                            reason=audit_reason,
                            delete_message_seconds=0,
                        ),
                        timeout=_DESTRUCTIVE_DISCORD_TIMEOUT_SECONDS,
                    )
                ok = True
                verb = "kicked" if self.action == "kick" else "banned"
                result = f"{display_name(target)} was {verb}."
            except asyncio.TimeoutError:
                ok = False
                result = (
                    f"Discord did not confirm the {self.action} in time. "
                    "Check the server state before retrying so the action is not duplicated."
                )
            except discord.Forbidden:
                ok = False
                result = (
                    f"Discord blocked the {self.action}. Check permissions and "
                    "role hierarchy."
                )
            except Exception as exc:
                ok = False
                result = f"{self.action.title()} failed: {type(exc).__name__}."

        try:
            await interaction.followup.send(
                ("✅ " if ok else "❌ ") + result,
                ephemeral=True,
            )
        finally:
            await record_member_action(
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=target.id,
                action=self.action,
                reason=reason,
                metadata={"ok": ok},
            )


__all__ = [
    "MemberActionView",
    "fetch_member_panel_context",
    "member_detail_embed",
    "member_detail_embed_with_context",
]
