from __future__ import annotations

"""Fix-it-here list for Dank Shield Setup / Check surfaces.

The Configuration Check used to *name* leftover items ("Optional later",
"…and 2 more") with no way to act on them. This module owns the structured
leftover inventory behind that check: every item the health builder can
call undone, optional, or broken is collected once, with the exact action
that resolves it on the same panel:

- ``create_pick`` — a safe default can be created in place, or an existing
  item can be chosen with the guild resource browser for exactly this slot.
- ``route`` — a required item; the button opens the guided one-item screen
  (or the plan / services / ticket-menu screen) for exactly that item.
- ``clear`` — a stale saved value; the button clears it in place.
- ``recheck`` — a transient check failure; the button re-runs the check.
- ``owner`` — the bot genuinely cannot fix it (guild permissions, role
  hierarchy). The panel names the one owner action in plain words; there
  is no fake fix button.

Optional items also carry a **Skip for now** action that records the skip
in the guild config (``setup_optional_skips``), so the panel stops nagging
until the item is configured or the skip is the only thing left.

Setup state still comes from the one shared derivation: this module reads
the same config + service-state helpers the health builder uses and never
forks a second setup-phase computation.
"""

from dataclasses import dataclass
from typing import Any, Optional

import discord

from ..guild_config import get_guild_config
from ..ui.resource_browser import DankGuildResourceBrowserView
from ..setup_resource_picker_binding import _resource_kinds as _picker_resource_kinds
from ..commands_ext import public_setup_recommend as setup
from ..commands_ext import public_setup_solid as solid

SKIP_CONFIG_KEY = "setup_optional_skips"

KIND_CREATE_PICK = "create_pick"
KIND_ROUTE = "route"
KIND_CLEAR = "clear"
KIND_RECHECK = "recheck"
KIND_OWNER = "owner"

# Optional items that are not guided-setup requirements. Each mirrors the
# shape of setup._GUIDED_ONE_ITEM_SPECS so create/pick share one code path.
OPTIONAL_SPECS: dict[str, dict[str, Any]] = {
    "closed_ticket_folder": {
        "title": "Choose the Closed-Ticket Folder",
        "kind": "category",
        "save_keys": ("ticket_archive_category_id",),
        "default_name": "ARCHIVE_CATEGORY_NAME",
    },
    "transcript_channel": {
        "title": "Choose the Transcript Channel",
        "kind": "text",
        "save_keys": ("transcripts_channel_id",),
        "default_name": "TRANSCRIPTS_CHANNEL_NAME",
        "topic": "Saved ticket transcripts are posted here.",
        "category_keys": ("management_category_id", "staff_tools_category_id"),
        "overwrite_kind": "staff",
    },
    "ticket_panel_channel": {
        "title": "Choose the Support Ticket Panel Channel",
        "kind": "text",
        "save_keys": ("ticket_panel_channel_id", "support_channel_id"),
        "default_name": "TICKET_PANEL_CHANNEL_NAME",
        "topic": "Press Create Ticket here to open a support ticket.",
        "category_keys": ("start_category_id", "welcome_category_id"),
        "overwrite_kind": "public",
        # This slot is one of the two ticket entry points (see
        # ticket_entry_points): its picker detects where each panel
        # already lives and keeps this door separate from Verification.
        "slot": "support",
    },
    "waiting_role": {
        "title": "Choose the Waiting Role",
        "kind": "role",
        "save_keys": ("unverified_role_id",),
        "default_name": "DEFAULT_UNVERIFIED_ROLE_NAME",
    },
}

CONTROL_ROLE_KEYS = ("server_control_role_id", "control_role_id", "perm_role_id")


@dataclass(frozen=True)
class SetupLeftover:
    """One named leftover on a Setup/Check surface, with its inline fix."""

    key: str
    label: str
    detail: str
    kind: str
    required: bool = False
    # Guided one-item spec key (required items) or OPTIONAL_SPECS key.
    spec_key: str = ""
    # Guided target name for route items without a one-item spec.
    route_target: str = ""
    # Plain-words owner action for kind == KIND_OWNER.
    owner_action: str = ""

    @property
    def spec(self) -> dict[str, Any]:
        if self.spec_key in setup._GUIDED_ONE_ITEM_SPECS:
            return dict(setup._GUIDED_ONE_ITEM_SPECS[self.spec_key])
        return dict(OPTIONAL_SPECS.get(self.spec_key, {}))

    @property
    def skippable(self) -> bool:
        return not self.required and self.kind in {KIND_CREATE_PICK, KIND_CLEAR}


def skipped_keys(cfg: Any) -> frozenset[str]:
    """Recorded optional-item skips for this guild's config."""

    raw = setup._cfg_value(cfg, SKIP_CONFIG_KEY, None)
    if isinstance(raw, str):
        values = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        values = [str(part).strip() for part in raw]
    else:
        values = []
    return frozenset(value for value in values if value)


async def record_skip(guild_id: int, key: str, *, actor: Any = None) -> frozenset[str]:
    """Persist one explicit "Skip for now" press for an optional item."""

    from ..commands_ext.public_setup_config_writer import upsert_guild_config

    cfg = await get_guild_config(int(guild_id), refresh=True)
    current = set(skipped_keys(cfg))
    current.add(str(key))
    payload: dict[str, Any] = {
        SKIP_CONFIG_KEY: sorted(current),
        "__config_write_mode": "explicit_override",
        "__config_write_source": "/dank setup fix list skip",
    }
    if actor is not None:
        payload["configured_by_id"] = str(getattr(actor, "id", "") or "")
        payload["configured_by_name"] = str(actor)
    await upsert_guild_config(int(guild_id), payload)
    solid.invalidate_guild_config(int(guild_id))
    return frozenset(current)


async def _access_blocker_lines(guild: discord.Guild) -> list[str]:
    """Access blockers for this guild, from the one contextual audit.

    Setup leftovers and access blockers used to be computed by two
    separate derivations, so the fix list could declare "nothing left
    undone" on a panel that still listed blockers. Completion wording
    must consult the same audit the Check panel renders.
    """

    try:
        from ..commands_ext import public_contextual_permission_repair as contextual_repair

        return await contextual_repair.setup_access_blocker_lines(guild)
    except Exception:
        return []


async def completion_message(guild: discord.Guild) -> str:
    """The only truthful 'done' sentence for the fix-list flow.

    "Nothing left undone" is earned only when BOTH derivations are
    empty: no setup leftovers (the caller already knows that) and no
    access blockers.
    """

    blockers = await _access_blocker_lines(guild)
    if blockers:
        return (
            "That was the last setup item. Access blockers remain — "
            "press Fix Issues on the Check panel."
        )
    return "That was the last leftover. Nothing is left undone."


def chunk_lines(lines: list[str], *, limit: int = 1000) -> list[str]:
    """Split lines into field-sized chunks without dropping any line."""

    chunks: list[str] = []
    current = ""
    for line in lines:
        piece = str(line)[:limit]
        if current and len(current) + 1 + len(piece) > limit:
            chunks.append(current)
            current = piece
        else:
            current = f"{current}\n{piece}" if current else piece
    if current:
        chunks.append(current)
    return chunks


def leftover_line(leftover: SetupLeftover) -> str:
    marker = "🚫" if leftover.required else ("🔐" if leftover.kind == KIND_OWNER else "⚠️")
    return f"{marker} **{leftover.label}** — {leftover.detail}"


async def collect_setup_leftovers(guild: discord.Guild) -> list[SetupLeftover]:
    """Collect every undone item the Setup Check can name, with its fix.

    Mirrors the health builder's conditions key-for-key (same config keys,
    same helpers) so Check and this list can never disagree about what is
    undone — the fix list only adds the action each item was missing.
    """

    cfg = await get_guild_config(guild.id, refresh=True)
    services = setup._selected_setup_services(cfg)
    skips = skipped_keys(cfg)
    leftovers: list[SetupLeftover] = []

    def add(item: SetupLeftover) -> None:
        if not item.required and item.key in skips:
            return
        leftovers.append(item)

    setup_choice = str(setup._cfg_value(cfg, "setup_choice", "") or "").strip()
    any_service = any(
        (services["tickets"], services["verify"], services["spam_guard"], services["logs"])
    )
    if not setup_choice:
        leftovers.append(SetupLeftover(
            key="setup_type",
            label="Choose what this server should use",
            detail="No setup plan is chosen yet.",
            kind=KIND_ROUTE,
            required=True,
            route_target="setup_type",
        ))
    elif not any_service:
        leftovers.append(SetupLeftover(
            key="services",
            label="Turn on at least one feature",
            detail="A plan is chosen but every feature is off.",
            kind=KIND_ROUTE,
            required=True,
            route_target="services",
        ))

    bot_member = getattr(guild, "me", None)
    missing_permissions = setup._missing_setup_permissions(
        getattr(bot_member, "guild_permissions", None),
        services,
    )
    if missing_permissions:
        names = ", ".join(missing_permissions)
        leftovers.append(SetupLeftover(
            key="permissions",
            label="Dank Shield is missing permissions",
            detail=f"Missing: {names}. The bot cannot grant these to itself.",
            kind=KIND_OWNER,
            required=True,
            owner_action=(
                "Server Settings → Roles → Dank Shield → turn on: "
                f"{names}. Then press Recheck."
            ),
        ))

    if services["tickets"]:
        if not setup._has_role(guild, cfg, "staff_role_id"):
            leftovers.append(SetupLeftover(
                key="ticket_staff_role",
                label="Choose the ticket staff role",
                detail="Nobody is assigned to answer tickets yet.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="ticket_staff_role",
            ))
        if not setup._has_channel(guild, cfg, "ticket_category_id"):
            leftovers.append(SetupLeftover(
                key="ticket_folder",
                label="Choose the new-ticket folder",
                detail="New tickets have nowhere to open.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="ticket_folder",
            ))
        try:
            category_load = await solid._category_load(guild)
            if category_load.error:
                leftovers.append(SetupLeftover(
                    key="ticket_choices",
                    label="Fix the ticket choices",
                    detail="Ticket choices could not be checked.",
                    kind=KIND_ROUTE,
                    required=True,
                    route_target="ticket_choices",
                ))
            elif not category_load.rows:
                leftovers.append(SetupLeftover(
                    key="ticket_choices",
                    label="Create at least one ticket choice",
                    detail="Members cannot open a ticket until a choice exists.",
                    kind=KIND_ROUTE,
                    required=True,
                    route_target="ticket_choices",
                ))
        except Exception:
            add(SetupLeftover(
                key="ticket_choices_unchecked",
                label="Ticket choices could not be checked",
                detail="The check itself failed just now; it usually passes on a recheck.",
                kind=KIND_RECHECK,
            ))
        if not setup._has_channel(guild, cfg, "ticket_archive_category_id", "archive_category_id"):
            add(SetupLeftover(
                key="closed_ticket_folder",
                label="Closed-ticket folder",
                detail="Optional, but keeps finished tickets away from open ones.",
                kind=KIND_CREATE_PICK,
                spec_key="closed_ticket_folder",
            ))
        if not setup._has_channel(guild, cfg, "transcripts_channel_id"):
            add(SetupLeftover(
                key="transcript_channel",
                label="Transcript channel",
                detail="Choose one if staff should receive saved ticket history.",
                kind=KIND_CREATE_PICK,
                spec_key="transcript_channel",
            ))
        if not setup._has_channel(guild, cfg, "ticket_panel_channel_id", "support_channel_id"):
            add(SetupLeftover(
                key="ticket_panel_channel",
                label="🎫 Support Ticket Panel channel",
                detail=(
                    "Where members open normal support tickets. This is a "
                    "different door from the ✅ Verification channel — its "
                    "ticket button opens a verification ticket, not support."
                ),
                kind=KIND_CREATE_PICK,
                spec_key="ticket_panel_channel",
            ))

    if services["verify"]:
        if not setup._has_channel(guild, cfg, "verify_channel_id", "verification_channel_id"):
            leftovers.append(SetupLeftover(
                key="verification_channel",
                label="Choose the verification channel",
                detail="Members have nowhere to press Verify.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="verification_channel",
            ))
        if not setup._has_role(guild, cfg, "verified_role_id", "member_role_id", "approved_role_id"):
            leftovers.append(SetupLeftover(
                key="verified_role",
                label="Choose the approved-member role",
                detail="Verified members would receive no role.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="verified_role",
            ))
        if not setup._has_role(guild, cfg, "unverified_role_id"):
            add(SetupLeftover(
                key="waiting_role",
                label="Waiting role",
                detail="Optional, but useful when new members should have limited access.",
                kind=KIND_CREATE_PICK,
                spec_key="waiting_role",
            ))

    if services["voice"]:
        if not setup._has_typed_channel(
            guild, cfg, discord.VoiceChannel,
            "vc_verify_channel_id", "vc_verify_vc_id", "voice_verify_channel_id",
        ):
            leftovers.append(SetupLeftover(
                key="voice_verify_channel",
                label="Choose the Voice Verify room",
                detail="Voice Verify has no private room yet.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="voice_verify_channel",
            ))
        if not setup._has_typed_channel(
            guild, cfg, discord.TextChannel,
            "vc_verify_queue_channel_id", "vc_queue_channel_id",
            "vc_request_channel_id", "vc_verify_requests_channel_id",
        ):
            leftovers.append(SetupLeftover(
                key="voice_verify_staff_channel",
                label="Choose the Voice Verify staff channel",
                detail="Staff have nowhere to receive Voice Verify requests.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="voice_verify_staff_channel",
            ))

    if services["id"] and not setup.id_verify_allowed_for_guild(guild):
        leftovers.append(SetupLeftover(
            key="id_not_entitled",
            label="ID/Web Verify is not available here",
            detail="Choose Simple Verify or Voice Verify instead.",
            kind=KIND_ROUTE,
            required=True,
            route_target="setup_type",
        ))

    if services["logs"]:
        if not setup._has_channel(guild, cfg, "modlog_channel_id", "raidlog_channel_id"):
            leftovers.append(SetupLeftover(
                key="modlog_channel",
                label="Choose the log channel",
                detail="Moderation and security logs have nowhere to go.",
                kind=KIND_ROUTE,
                required=True,
                spec_key="modlog_channel",
            ))

    has_saved_control_id = any(setup._attr_id(cfg, key) > 0 for key in CONTROL_ROLE_KEYS)
    has_control_role = any(
        guild.get_role(setup._attr_id(cfg, key)) is not None for key in CONTROL_ROLE_KEYS
    )
    if has_saved_control_id and not has_control_role:
        add(SetupLeftover(
            key="stale_control_role",
            label="Old setup-admin role is gone",
            detail="The saved role no longer exists. Clear it, or choose another role.",
            kind=KIND_CLEAR,
        ))

    return leftovers


def apply_fixlist_to_health_embed(
    embed: discord.Embed,
    leftovers: list[SetupLeftover],
) -> discord.Embed:
    """Replace the health embed's truncated leftover fields with the full list.

    Every leftover is named, none is hidden behind "…and N more", and the
    field points at the Fix It Here button that carries each item's fix.
    """

    drop = {"Optional later", "Optional Later", "Fix next", "Fix These First"}
    for index in range(len(embed.fields) - 1, -1, -1):
        if str(embed.fields[index].name) in drop:
            embed.remove_field(index)
    if not leftovers:
        return embed
    lines = [leftover_line(item) for item in leftovers]
    for index, chunk in enumerate(chunk_lines(lines)):
        embed.add_field(
            name=(
                f"Still to fix ({len(leftovers)}) — press Fix It Here"
                if index == 0
                else "Still to fix (cont.)"
            ),
            value=chunk,
            inline=False,
        )
    return embed


def fixlist_embed(leftover: SetupLeftover, *, index: int, total: int) -> discord.Embed:
    embed = discord.Embed(
        title=f"🛠️ Fix It Here · {index + 1} of {total}",
        description=f"**{leftover.label}**\n{leftover.detail}",
        color=discord.Color.red() if leftover.required else discord.Color.orange(),
    )
    if leftover.kind == KIND_OWNER:
        field_name, field_value = (
            "Only you can do this one",
            leftover.owner_action or leftover.detail,
        )
    elif leftover.kind == KIND_CREATE_PICK:
        field_name, field_value = (
            "Fix it now",
            "**Create for me** makes the normal default and connects it. "
            "**Choose** picks one you already have. Nothing else is changed.",
        )
    elif leftover.kind == KIND_CLEAR:
        field_name, field_value = (
            "Fix it now",
            "**Clear it** removes the dead saved value. **Choose** picks a replacement role.",
        )
    elif leftover.kind == KIND_RECHECK:
        field_name, field_value = (
            "Fix it now",
            "Press **Recheck** to run this check again right here.",
        )
    else:
        field_name, field_value = (
            "Fix it now",
            "Press **Fix This Item** — it opens exactly this item, nothing else.",
        )
    embed.add_field(name=field_name, value=field_value, inline=False)
    if leftover.skippable:
        embed.set_footer(text="Not needed? Press Skip for now and this panel stops asking.")
    return embed


class SetupFixListView(discord.ui.View):
    """One leftover per page, each with its own fix buttons on the page."""

    def __init__(
        self,
        *,
        guild_id: int,
        leftovers: list[SetupLeftover],
        page: int = 0,
    ) -> None:
        super().__init__(timeout=900)
        self.guild_id = int(guild_id)
        self.leftovers = list(leftovers)
        self.page = max(0, min(int(page), len(self.leftovers) - 1)) if self.leftovers else 0
        if not self.leftovers:
            return
        item = self.leftovers[self.page]

        if item.kind == KIND_CREATE_PICK:
            _button(self, "Create for me", "✨", discord.ButtonStyle.success,
                    f"dank_setup_fix:create:{item.key}", self._create, 0)
            _button(self, "Choose", "🔎", discord.ButtonStyle.primary,
                    f"dank_setup_fix:choose:{item.key}", self._choose, 0)
        elif item.kind == KIND_ROUTE:
            _button(self, "Fix This Item", "➡️", discord.ButtonStyle.success,
                    f"dank_setup_fix:route:{item.key}", self._route, 0)
        elif item.kind == KIND_CLEAR:
            _button(self, "Clear It", "🧹", discord.ButtonStyle.success,
                    f"dank_setup_fix:clear:{item.key}", self._clear, 0)
            _button(self, "Choose Role", "🔎", discord.ButtonStyle.primary,
                    f"dank_setup_fix:choose:{item.key}", self._choose, 0)
        elif item.kind in {KIND_RECHECK, KIND_OWNER}:
            _button(self, "Recheck", "🔄", discord.ButtonStyle.primary,
                    f"dank_setup_fix:recheck:{item.key}", self._recheck, 0)

        if item.skippable:
            _button(self, "Skip for now", "⏭️", discord.ButtonStyle.secondary,
                    f"dank_setup_fix:skip:{item.key}", self._skip, 1)

        if len(self.leftovers) > 1:
            _button(self, "Previous", "◀️", discord.ButtonStyle.secondary,
                    "dank_setup_fix:prev", self._prev, 2, disabled=self.page <= 0)
            _button(self, "Next", "▶️", discord.ButtonStyle.secondary,
                    "dank_setup_fix:next", self._next, 2,
                    disabled=self.page >= len(self.leftovers) - 1)
        _button(self, "Back to Check", "🩺", discord.ButtonStyle.secondary,
                "dank_setup_fix:back", self._back, 3)
        _button(self, "Close", "✖️", discord.ButtonStyle.danger,
                "dank_setup_fix:close", self._close, 3)

    @property
    def current(self) -> Optional[SetupLeftover]:
        if not self.leftovers:
            return None
        return self.leftovers[self.page]

    def embed(self) -> discord.Embed:
        item = self.current
        if item is None:
            return discord.Embed(
                title="✅ Nothing Left Undone",
                description="Every setup item is configured or skipped.",
                color=discord.Color.green(),
            )
        return fixlist_embed(item, index=self.page, total=len(self.leftovers))

    async def _refresh(self, interaction: discord.Interaction, *, page: Optional[int] = None) -> None:
        guild = interaction.guild
        if guild is None:
            return
        leftovers = await collect_setup_leftovers(guild)
        if not leftovers:
            await setup._open_health_check(
                interaction,
                saved_message=await completion_message(guild),
                already_deferred=True,
            )
            return
        target_page = self.page if page is None else page
        view = SetupFixListView(guild_id=self.guild_id, leftovers=leftovers, page=target_page)
        await solid._edit_or_followup(interaction, embed=view.embed(), view=view)

    async def _create(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        guild = interaction.guild
        item = self.current
        if guild is None or item is None:
            return
        await solid._safe_defer_update(interaction)
        try:
            created = await _create_default_item(guild, item)
        except Exception as exc:
            return await _fix_error(interaction, item, exc)
        if created is None:
            return await _fix_error(
                interaction, item,
                RuntimeError("Discord did not create it. Check the bot's permissions, then try again."),
            )
        payload = {
            str(key): str(int(getattr(created, "id", 0)))
            for key in item.spec.get("save_keys", ())
        }
        payload.update(setup._guided_managed_resource_patch(item.spec_key, int(getattr(created, "id", 0)), created=True))
        if not payload:
            return await _fix_error(interaction, item, RuntimeError("That item has no save target."))
        await solid._save_config(interaction, payload)
        await self._refresh(interaction)

    async def _choose(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        guild = interaction.guild
        item = self.current
        if guild is None or item is None:
            return
        spec = item.spec
        kind = str(spec.get("kind", ""))
        if item.kind == KIND_CLEAR:
            # The only clear-kind leftover is the stale setup-admin role;
            # choosing a replacement is a role pick.
            kind = "role"
            spec = {
                "title": "Choose the Setup-Admin Role",
                "save_keys": CONTROL_ROLE_KEYS[:1],
            }
        page = self.page

        async def on_home(home_interaction: discord.Interaction) -> None:
            leftovers = await collect_setup_leftovers(guild)
            view = SetupFixListView(guild_id=self.guild_id, leftovers=leftovers, page=page)
            await home_interaction.response.edit_message(embed=view.embed(), view=view)

        async def save_pick(pick_interaction: discord.Interaction, picked: Any) -> None:
            payload = {
                str(key): str(int(getattr(picked, "id", 0)))
                for key in spec.get("save_keys", ())
            }
            if not payload or int(getattr(picked, "id", 0) or 0) <= 0:
                return await _fix_error(pick_interaction, item, RuntimeError("I could not read that selection."))
            await solid._save_config(pick_interaction, payload)
            leftovers = await collect_setup_leftovers(guild)
            if not leftovers:
                return await setup._open_health_check(
                    pick_interaction,
                    saved_message=await completion_message(guild),
                    already_deferred=True,
                )
            view = SetupFixListView(guild_id=self.guild_id, leftovers=leftovers, page=page)
            await solid._edit_or_followup(pick_interaction, embed=view.embed(), view=view)

        slot = str(spec.get("slot", "") or "")

        async def on_pick(pick_interaction: discord.Interaction, picked: Any) -> None:
            # ACK FIRST, then the slow work. The config upsert alone was
            # measured at 1520ms live; saving before acknowledging pushed
            # these picks past the press tracker's 2.5s window, which
            # then sent a false "nothing was changed" fallback for picks
            # that saved seconds later (2026-12-28, DANK-A4992517 /
            # DANK-DC117EBC). The guided path defers first — so do we.
            await solid._safe_defer_update(pick_interaction)
            if slot:
                # Cross-guard: never silently put both ticket doors in
                # one channel. Picking the other door's channel stops
                # for an explicit confirmation naming the consequence.
                from . import ticket_entry_points as entry_points

                cfg_now = await get_guild_config(guild.id, refresh=True)
                other_id = entry_points.other_slot_channel_id(cfg_now, slot)
                if other_id > 0 and int(getattr(picked, "id", 0) or 0) == other_id:
                    async def on_confirm(confirm_interaction: discord.Interaction) -> None:
                        await solid._safe_defer_update(confirm_interaction)
                        await save_pick(confirm_interaction, picked)

                    async def on_cancel(cancel_interaction: discord.Interaction) -> None:
                        await solid._safe_defer_update(cancel_interaction)
                        leftovers = await collect_setup_leftovers(guild)
                        view = SetupFixListView(
                            guild_id=self.guild_id, leftovers=leftovers, page=page
                        )
                        await solid._edit_or_followup(
                            cancel_interaction, embed=view.embed(), view=view
                        )

                    confirm_view = entry_points.SharedChannelConfirmView(
                        on_confirm=on_confirm,
                        on_cancel=on_cancel,
                    )
                    await solid._edit_or_followup(
                        pick_interaction,
                        embed=entry_points.shared_channel_embed(slot=slot, channel=picked),
                        view=confirm_view,
                    )
                    return
            await save_pick(pick_interaction, picked)

        if kind == "role":
            resource_kinds: tuple[str, ...] = ("role",)
            channel_type = None
        else:
            channel_type = {
                "category": discord.ChannelType.category,
                "text": discord.ChannelType.text,
                "voice": discord.ChannelType.voice,
            }.get(kind)
            resource_kinds = _picker_resource_kinds((channel_type,))

        from ..commands_ext import public_setup_defaults as defaults

        relevance_terms: tuple[str, ...] = (
            str(spec.get("title", "") or ""),
            str(getattr(defaults, str(spec.get("default_name", "")), "") or ""),
        )
        current_ids: tuple[int, ...] = ()
        annotations: dict[int, str] = {}
        demote_ids: tuple[int, ...] = ()
        if slot:
            # Detection over guessing: where each panel already lives
            # (persisted panel records in config) drives this picker's
            # order and labels — the slot's own panel channel first,
            # the other door's channel labelled and demoted.
            from . import ticket_entry_points as entry_points

            try:
                cfg_for_browser = await get_guild_config(guild.id, refresh=True)
                signals = entry_points.slot_signals(cfg_for_browser, slot)
                current_ids = signals.current_ids
                annotations = dict(signals.annotations)
                demote_ids = signals.demote_ids
                relevance_terms = relevance_terms + tuple(signals.relevance_terms)
            except Exception:
                current_ids, annotations, demote_ids = (), {}, ()
        browser = DankGuildResourceBrowserView(
            guild=guild,
            author_id=int(interaction.user.id),
            resource_kinds=resource_kinds,
            on_pick=on_pick,
            custom_id=f"dank_setup_fix:pick:{item.key}"[:80],
            title=f"🔎 {spec.get('title', item.label)}",
            placeholder="Choose one I already have",
            on_home=on_home,
            home_label="Back to Fix List",
            current_ids=current_ids,
            relevance_terms=relevance_terms,
            annotations=annotations,
            demote_ids=demote_ids,
        )
        await interaction.response.edit_message(embed=browser.embed(), view=browser)

    async def _route(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        item = self.current
        if item is None:
            return
        if item.spec_key:
            return await setup._open_guided_target(interaction, "", item.spec_key)
        if item.route_target == "setup_type":
            return await setup._open_choose_setup_type(interaction)
        if item.route_target == "services":
            return await setup._open_services(interaction)
        if item.route_target == "ticket_choices":
            return await setup._open_ticket_menu(interaction)
        return await setup._open_guided_setup(interaction)

    async def _clear(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        item = self.current
        if item is None:
            return
        await solid._safe_defer_update(interaction)
        await solid._clear_config_keys(interaction, CONTROL_ROLE_KEYS)
        await self._refresh(interaction)

    async def _recheck(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        await solid._safe_defer_update(interaction)
        await self._refresh(interaction)

    async def _skip(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        guild = interaction.guild
        item = self.current
        if guild is None or item is None:
            return
        await solid._safe_defer_update(interaction)
        await record_skip(guild.id, item.key, actor=interaction.user)
        await self._refresh(interaction)

    async def _prev(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        view = SetupFixListView(guild_id=self.guild_id, leftovers=self.leftovers, page=self.page - 1)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _next(self, interaction: discord.Interaction) -> None:
        if not await solid._require_setup_permission(interaction):
            return
        view = SetupFixListView(guild_id=self.guild_id, leftovers=self.leftovers, page=self.page + 1)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def _back(self, interaction: discord.Interaction) -> None:
        await setup._open_health_check(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await setup._close_setup(interaction)


def _button(
    view: discord.ui.View,
    label: str,
    emoji: str,
    style: discord.ButtonStyle,
    custom_id: str,
    callback: Any,
    row: int,
    *,
    disabled: bool = False,
) -> discord.ui.Button:
    item = discord.ui.Button(
        label=label,
        emoji=emoji,
        style=style,
        custom_id=custom_id[:100],
        row=row,
        disabled=bool(disabled),
    )
    item.callback = callback
    view.add_item(item)
    return item


async def _fix_error(interaction: discord.Interaction, item: SetupLeftover, exc: Exception) -> None:
    message = f"❌ {item.label}: {str(exc)[:300]}"
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(message, ephemeral=True)
        else:
            await interaction.followup.send(message, ephemeral=True)
    except Exception:
        pass


async def _create_default_item(guild: discord.Guild, item: SetupLeftover) -> Optional[Any]:
    """Create (or reuse) the safe default for one create_pick leftover."""

    from ..commands_ext import public_setup_defaults as defaults

    spec = item.spec
    if not spec:
        return None
    cfg = await get_guild_config(guild.id, refresh=True)
    default_name = str(getattr(defaults, str(spec.get("default_name", "")), "") or "")
    if not default_name:
        return None

    staff_role = setup._guided_configured_role(guild, cfg, "staff_role_id", "vc_staff_role_id")
    control_role = setup._guided_configured_role(guild, cfg, *CONTROL_ROLE_KEYS)
    unverified_role = setup._guided_configured_role(guild, cfg, "unverified_role_id")
    staff_overwrites = defaults._staff_overwrites(guild, staff_role, control_role)
    public_overwrites = defaults._public_overwrites(guild, staff_role, control_role, unverified_role)

    category = None
    category_keys = tuple(str(key) for key in spec.get("category_keys", ()))
    if category_keys:
        category = setup._guided_configured_channel(guild, cfg, discord.CategoryChannel, *category_keys)

    notes: list[str] = []
    created: list[str] = []
    reused: list[str] = []
    kind = str(spec.get("kind", ""))
    if kind == "role":
        return await defaults._ensure_role(
            guild, default_name, create_missing_roles=True,
            notes=notes, created=created, reused=reused,
        )
    if kind == "category":
        return await defaults._ensure_category(
            guild, default_name, overwrites=staff_overwrites,
            notes=notes, created=created, reused=reused,
        )
    if kind == "text":
        overwrites = public_overwrites if str(spec.get("overwrite_kind", "")) == "public" else staff_overwrites
        return await defaults._ensure_text(
            guild, default_name, category=category, overwrites=overwrites,
            topic=str(spec.get("topic", "") or ""),
            notes=notes, created=created, reused=reused,
        )
    return None


class SetupFixListButton(discord.ui.Button):
    """Health-panel button that opens the fix list for its leftovers."""

    def __init__(self, *, guild_id: int, count: int) -> None:
        super().__init__(
            label="Fix It Here",
            emoji="🛠️",
            style=discord.ButtonStyle.primary,
            custom_id="dank_setup_review:fix_list",
            row=2,
            disabled=int(count) <= 0,
        )
        self.guild_id = int(guild_id)
        self.count = int(count)

    async def callback(self, interaction: discord.Interaction) -> None:
        await open_setup_fixlist(interaction)


async def open_setup_fixlist(interaction: discord.Interaction, *, page: int = 0) -> None:
    if not await solid._require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message(
            "❌ This must be used inside a server.", ephemeral=True
        )
    await solid._safe_defer_update(interaction)
    leftovers = await collect_setup_leftovers(guild)
    if not leftovers:
        return await setup._open_health_check(
            interaction,
            saved_message=await completion_message(guild),
            already_deferred=True,
        )
    view = SetupFixListView(guild_id=guild.id, leftovers=leftovers, page=page)
    await solid._edit_or_followup(interaction, embed=view.embed(), view=view)


__all__ = [
    "KIND_CLEAR",
    "KIND_CREATE_PICK",
    "KIND_OWNER",
    "KIND_RECHECK",
    "KIND_ROUTE",
    "OPTIONAL_SPECS",
    "SKIP_CONFIG_KEY",
    "SetupFixListButton",
    "SetupFixListView",
    "SetupLeftover",
    "apply_fixlist_to_health_embed",
    "chunk_lines",
    "collect_setup_leftovers",
    "completion_message",
    "fixlist_embed",
    "leftover_line",
    "open_setup_fixlist",
    "record_skip",
    "skipped_keys",
]
