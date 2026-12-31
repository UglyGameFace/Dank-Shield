from __future__ import annotations

"""Compact presentation layer for the canonical public ``/dank setup`` flow.

This module registers no command. It replaces oversized presentation callbacks
only after the canonical setup owner has loaded, preserving every existing
feature service and callback owner underneath it.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from time import monotonic
from typing import Any, Optional

import discord

from ..guild_config import get_guild_config
from ..navigation_registry import CATEGORIES
from ..ui.picker import DankPickerView, chunk_choices, make_choice, order_choices
from ..setup_service_state import (
    SETUP_ACTION_TEST,
    mark_setup_completed,
    service_state_from_config,
    setup_phase,
)
from . import public_setup_recommend as setup

_PATCHED = False
_ORIGINAL_HEALTH = setup._build_plain_setup_health_embed
_ORIGINAL_PROGRESS = setup._setup_progress
_ORIGINAL_CATEGORY_PAYLOAD = setup.solid._build_category_manager_payload

FEATURE_AREAS = tuple(
    (
        category.key,
        category.label,
        category.emoji,
        category.description,
    )
    for category in CATEGORIES
)

TEST_SPECS = {
    "tickets": (
        "Tickets", "🎫",
        "Create a test ticket. Confirm staff can claim, close, reopen, save a transcript, and delete it.",
    ),
    "simple_verify": (
        "Simple Verify", "✅",
        "Post or refresh the Verify panel, then use a second account. Confirm its role and channel access.",
    ),
    "verification": (
        "Verification", "✅",
        "Use a second account to complete the configured flow and confirm its final role and access.",
    ),
    "voice_verify": (
        "Voice Verify", "🎙️",
        "Request Voice Verify from a second account. Confirm staff can receive, claim, and complete it privately.",
    ),
    "id_verify": (
        "ID / Web Verify", "🪪",
        "Use an approved test account. Confirm review stays private and the final decision updates access.",
    ),
    "spam_guard": (
        "SpamGuard", "🛡️",
        "Use a private test channel. Confirm the intended protection and log appear without blocking normal messages.",
    ),
    "logs": (
        "Logs", "🧾",
        "Confirm the other test actions appear once in the correct configured log channels.",
    ),
}

_TEST_SESSION_TTL_SECONDS = 30 * 60
_TEST_SESSION_LIMIT = 512
_TEST_SESSIONS: dict[
    tuple[int, int, int],
    tuple[float, tuple[str, ...], frozenset[str]],
] = {}

ButtonCallback = Callable[[discord.Interaction], Awaitable[None]]


def _add(
    view: discord.ui.View,
    label: str,
    emoji: str,
    style: discord.ButtonStyle,
    custom_id: str,
    callback: ButtonCallback,
    row: int,
    *,
    disabled: bool = False,
) -> discord.ui.Button:
    item = discord.ui.Button(
        label=label,
        emoji=emoji,
        style=style,
        custom_id=custom_id,
        row=row,
        disabled=disabled,
    )
    item.callback = callback
    view.add_item(item)
    return item


def _enabled_text(state: Any) -> str:
    try:
        labels = [str(value) for value in state.enabled_labels() if str(value).strip()]
    except Exception:
        labels = []
    return " · ".join(labels) if labels else "None selected yet"


def _trim_lines(value: Any, limit: int, fallback: str = "") -> str:
    lines = [line.strip() for line in str(value or "").splitlines() if line.strip()]
    kept = lines[:limit]
    if len(lines) > limit:
        kept.append(f"…and {len(lines) - limit} more")
    return "\n".join(kept) or fallback


def _all_lines(value: Any) -> list[str]:
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def _add_all_lines_field(
    embed: discord.Embed,
    name: str,
    lines: list[str],
    *,
    fallback: str = "",
) -> None:
    """Add every line, chunking across fields — never "…and N more".

    A named leftover the owner cannot see is a leftover they cannot
    fix; Discord's 1024-char field limit is handled by continuing into
    extra fields instead of hiding items.
    """

    clean = [str(line).strip() for line in lines if str(line).strip()]
    if not clean:
        if fallback:
            embed.add_field(name=name, value=fallback, inline=False)
        return
    chunks: list[str] = []
    current = ""
    for line in clean:
        piece = line[:1000]
        if current and len(current) + 1 + len(piece) > 1000:
            chunks.append(current)
            current = piece
        else:
            current = f"{current}\n{piece}" if current else piece
    if current:
        chunks.append(current)
    for index, chunk in enumerate(chunks):
        embed.add_field(
            name=name if index == 0 else f"{name} (cont.)",
            value=chunk,
            inline=False,
        )


async def _require_guild(interaction: discord.Interaction) -> Optional[discord.Guild]:
    if not await setup.solid._require_setup_permission(interaction):
        return None
    if interaction.guild is not None:
        return interaction.guild
    await interaction.response.send_message("❌ This must be used inside a server.", ephemeral=True)
    return None


async def _action_error(interaction: discord.Interaction, label: str, exc: Exception) -> None:
    message = f"❌ {label}: `{type(exc).__name__}: {str(exc)[:220]}`"
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(message, ephemeral=True)
        else:
            await interaction.followup.send(message, ephemeral=True)
    except Exception:
        pass


async def _route_area(interaction: discord.Interaction, area: str) -> None:
    if not await setup.solid._require_setup_permission(interaction):
        return

    # Setup's feature picker shares the canonical Dank Shield category registry
    # instead of maintaining a second, stale navigation taxonomy.
    from ..commands_ext import public_command_surface_v2 as navigation

    await navigation._open_category(interaction, str(area or "").strip())


class _CompactPickerView(DankPickerView):
    """House picker for compact setup panels.

    Pages long choice lists with chunk_choices so every option stays
    reachable past Discord's 25-option select limit.
    """

    def __init__(
        self,
        *,
        choices: Any,
        on_pick: Any,
        custom_id: str,
        placeholder: str,
        title: str,
        on_home: Any = None,
        page: int = 0,
        current_values: Any = (),
        relevance_terms: Any = (),
    ) -> None:
        # Relevance-first ordering (current value, then purpose match,
        # then alphabetical) happens before paging, so the best choice
        # is on the page the picker opens on.
        all_choices = order_choices(
            list(choices or []),
            current_values=tuple(str(value) for value in (current_values or ())),
            relevance_terms=tuple(str(term) for term in (relevance_terms or ())),
        )
        pages = chunk_choices(all_choices) or [[]]
        page = max(0, min(int(page), len(pages) - 1))
        super().__init__(
            author_id=0,
            choices=pages[page],
            on_pick=on_pick,
            custom_id=f"{custom_id}:{page}" if len(pages) > 1 else custom_id,
            placeholder=(
                f"{placeholder} • Page {page + 1}/{len(pages)}"
                if len(pages) > 1 else placeholder
            ),
            title=title,
            timeout=900,
            on_home=on_home,
            home_label="Back",
        )
        self._all_choices = all_choices
        self._picker_on_pick = on_pick
        self._base_custom_id = custom_id
        self._base_placeholder = placeholder
        self._picker_title = title
        self._picker_on_home = on_home
        self._picker_current_values = tuple(
            str(value) for value in (current_values or ())
        )
        self._picker_relevance_terms = tuple(
            str(term) for term in (relevance_terms or ())
        )
        self.page = page
        self.pages = len(pages)
        if len(pages) > 1:
            self.add_item(_CompactPageButton(delta=-1, disabled=page <= 0))
            self.add_item(_CompactPageButton(delta=1, disabled=page >= len(pages) - 1))

    def _for_page(self, page: int) -> "_CompactPickerView":
        return _CompactPickerView(
            choices=self._all_choices,
            on_pick=self._picker_on_pick,
            custom_id=self._base_custom_id,
            placeholder=self._base_placeholder,
            title=self._picker_title,
            on_home=self._picker_on_home,
            page=page,
            current_values=self._picker_current_values,
            relevance_terms=self._picker_relevance_terms,
        )


class _CompactPageButton(discord.ui.Button):
    def __init__(self, *, delta: int, disabled: bool) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            emoji="◀️" if delta < 0 else "▶️",
            style=discord.ButtonStyle.secondary,
            custom_id=(
                "dank_setup_compact:picker:prev" if delta < 0
                else "dank_setup_compact:picker:next"
            ),
            row=2,
            disabled=bool(disabled),
        )
        self.delta = int(delta)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, _CompactPickerView):
            return
        page = max(0, min(view.page + self.delta, view.pages - 1))
        await interaction.response.edit_message(view=view._for_page(page))


def _feature_area_choices() -> list[Any]:
    return [
        make_choice(label, value, description=description[:100], emoji=emoji)
        for value, label, emoji, description in FEATURE_AREAS
    ]


async def _open_feature_area_picker(
    interaction: discord.Interaction,
    host_view: discord.ui.View,
) -> None:
    async def on_pick(pick_interaction: discord.Interaction, value: str) -> None:
        await _route_area(pick_interaction, value)

    async def on_home(home_interaction: discord.Interaction) -> None:
        message = getattr(home_interaction, "message", None)
        embeds = getattr(message, "embeds", None) if message is not None else None
        await home_interaction.response.edit_message(
            embed=embeds[0] if embeds else None,
            view=host_view,
        )

    picker = _CompactPickerView(
        choices=_feature_area_choices(),
        on_pick=on_pick,
        custom_id="dank_setup_compact:area:v1",
        placeholder="Choose a section…",
        title="Choose a Section",
        on_home=on_home,
    )
    message = getattr(interaction, "message", None)
    embeds = getattr(message, "embeds", None) if message is not None else None
    await interaction.response.edit_message(
        embed=embeds[0] if embeds else None,
        view=picker,
    )


class CompactSetupHomeView(discord.ui.View):
    def __init__(self, *, ready: bool = False, started: bool = False, completed: bool = False) -> None:
        super().__init__(timeout=900)
        self.ready = bool(ready)
        self.started = bool(started)
        self.completed = bool(completed)
        if self.started:
            _add(self, "Choose a Section", "🧭", discord.ButtonStyle.secondary, "dank_setup_compact:area:open:v1", self._area, 0)

        if self.completed:
            primary = ("View Setup Summary", "✅")
        elif self.ready:
            primary = (SETUP_ACTION_TEST, "🧪")
        elif self.started:
            primary = ("Continue Setup", "➡️")
        else:
            primary = ("Start Setup", "⚡")
        _add(self, *primary, discord.ButtonStyle.success, "dank_setup_home:continue", self._primary, 1)

        if self.started:
            _add(self, "Change Plan", "🧭", discord.ButtonStyle.secondary, "dank_setup_home:plan", self._plan, 1)
            _add(self, "Check Configuration", "🩺", discord.ButtonStyle.secondary, "dank_setup_home:check", self._check, 2)
            _add(self, "Advanced", "⚙️", discord.ButtonStyle.secondary, "dank_setup_home:advanced", self._advanced, 2)
        _add(self, "Welcome & Cards", "👋", discord.ButtonStyle.secondary, "dank_setup_home:welcome", self._welcome, 2)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_home:close", self._close, 2)

    async def _area(self, interaction: discord.Interaction) -> None:
        await _open_feature_area_picker(interaction, self)

    async def _primary(self, interaction: discord.Interaction) -> None:
        if self.completed:
            await setup._open_completed_summary(interaction)
        elif self.ready:
            await _open_tests(interaction)
        elif self.started:
            await _open_guided(interaction)
        else:
            await _open_plan(interaction)

    async def _plan(self, interaction: discord.Interaction) -> None:
        await _open_plan(interaction)

    async def _check(self, interaction: discord.Interaction) -> None:
        await setup._open_health_check(interaction)

    async def _advanced(self, interaction: discord.Interaction) -> None:
        await _open_advanced(interaction)

    async def _welcome(self, interaction: discord.Interaction) -> None:
        # Welcome setup lives inside the one Setup home: it opens the
        # existing welcome flow (which gates on setup permission itself)
        # instead of being a separate destination admins must discover.
        from ..welcome_setup_ui import open_welcome_setup

        await open_welcome_setup(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await setup._close_setup(interaction)


class CompactManagerView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)
        _add(self, "Choose a Section", "🧭", discord.ButtonStyle.secondary, "dank_setup_compact:area:open:v1", self._area, 0)
        _add(self, "Change Plan", "🧭", discord.ButtonStyle.primary, "dank_setup_compact:plan", self._plan, 1)
        _add(self, "Check Configuration", "🩺", discord.ButtonStyle.secondary, "dank_setup_compact:check", self._check, 1)
        _add(self, "Advanced", "⚙️", discord.ButtonStyle.secondary, "dank_setup_compact:advanced", self._advanced, 2)
        _add(self, "Setup Home", "🏠", discord.ButtonStyle.secondary, "dank_setup_compact:home", self._home, 2)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_compact:close", self._close, 2)

    async def _area(self, interaction: discord.Interaction) -> None:
        await _open_feature_area_picker(interaction, self)

    async def _plan(self, interaction: discord.Interaction) -> None:
        await _open_plan(interaction)

    async def _check(self, interaction: discord.Interaction) -> None:
        await setup._open_health_check(interaction)

    async def _advanced(self, interaction: discord.Interaction) -> None:
        await _open_advanced(interaction)

    async def _home(self, interaction: discord.Interaction) -> None:
        await setup._home_edit(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await setup._close_setup(interaction)


class CompactAdvancedView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)
        _add(self, "Repair / Restart", "🧯", discord.ButtonStyle.danger, "dank_setup_advanced:repair", self._repair, 0)
        _add(self, "Help", "❓", discord.ButtonStyle.secondary, "dank_setup_advanced:help", self._help, 0)
        _add(self, "Manage Features", "🧰", discord.ButtonStyle.primary, "dank_setup_advanced:features", self._features, 1)
        _add(self, "Setup Home", "🏠", discord.ButtonStyle.secondary, "dank_setup_advanced:home", self._home, 1)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_advanced:close", self._close, 1)

    async def _repair(self, interaction: discord.Interaction) -> None:
        await setup._open_advanced_danger_zone(interaction)

    async def _help(self, interaction: discord.Interaction) -> None:
        if await setup.solid._require_setup_permission(interaction):
            await setup.solid._edit_or_followup(interaction, embed=_help_embed(), view=CompactAdvancedView())

    async def _features(self, interaction: discord.Interaction) -> None:
        await _open_manager(interaction)

    async def _home(self, interaction: discord.Interaction) -> None:
        await setup._home_edit(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await setup._close_setup(interaction)


class CompactReviewView(discord.ui.View):
    def __init__(self, *, ready: bool) -> None:
        super().__init__(timeout=900)
        self.ready = bool(ready)
        _add(
            self,
            SETUP_ACTION_TEST if ready else "Fix Next Required Item",
            "🧪" if ready else "➡️",
            discord.ButtonStyle.success,
            "dank_setup_review:next",
            self._next,
            0,
        )
        _add(self, "Setup Home", "🏠", discord.ButtonStyle.secondary, "dank_setup_review:home", self._home, 1)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_review:close", self._close, 1)

    async def _next(self, interaction: discord.Interaction) -> None:
        if not await setup.solid._require_setup_permission(interaction):
            return
        if self.ready:
            await _open_tests(interaction)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("❌ This must be used inside a server.", ephemeral=True)
            return
        target, _title, _explanation, key = await setup._guided_setup_target(guild)
        await setup._open_guided_target(interaction, target, key)

    async def _home(self, interaction: discord.Interaction) -> None:
        await setup._home_edit(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await setup._close_setup(interaction)


def _help_embed() -> discord.Embed:
    return discord.Embed(
        title="❓ Setup Help",
        description=(
            "**Start / Continue Setup** handles one required item at a time.\n"
            "**Choose a section** opens the same categorized Dank Shield navigation used by `/dank home`.\n"
            "**Check Configuration** automatically validates saved roles, channels, and permissions.\n"
            "**Test Features** walks through real member and staff behavior."
        ),
        color=discord.Color.blurple(),
    )


async def _main_payload(guild: discord.Guild) -> tuple[discord.Embed, discord.ui.View]:
    progress, done, total, next_step = await _ORIGINAL_PROGRESS(guild)
    try:
        state = service_state_from_config(await get_guild_config(guild.id, refresh=True))
    except Exception:
        state = service_state_from_config(None)

    started = bool(state.setup_choice)
    ready = bool(total and done >= total)
    issues = [line for line in str(progress).splitlines() if line.startswith(("⚠️", "🚫", "❌"))]

    # Status and next step come from the one shared setup-phase
    # derivation, so this panel can never disagree with home/Check
    # about what state this server's setup is in. The view's completed
    # state comes from the same phase: a fully configured server gets
    # the summary as its primary action, and the guided test stays
    # available under Check Configuration as an optional walkthrough.
    phase = setup_phase(
        started=started,
        done=done,
        total=total,
        completed=bool(state.completed),
        next_step=str(next_step or ""),
    )
    completed = bool(phase.is_complete)
    status = phase.status_label
    next_text = phase.next_step

    embed = discord.Embed(
        title="🚀 Dank Shield Setup",
        description=(
            f"**{status}** · `{done}/{total}` required\n"
            f"Plan: **{state.setup_label}**\nEnabled: {_enabled_text(state)}"
        ),
        color=discord.Color.green() if ready else discord.Color.blurple(),
    )
    embed.add_field(name="Next", value=next_text, inline=False)
    if issues:
        _add_all_lines_field(embed, "Needs attention", issues)
    return embed, CompactSetupHomeView(ready=ready, started=started, completed=completed)


async def _health_embed(guild: discord.Guild) -> discord.Embed:
    original = await _ORIGINAL_HEALTH(guild)
    fields = {str(field.name): str(field.value) for field in original.fields}
    target, _title, _explanation, _key = await setup._guided_setup_target(guild)

    if target == "ready":
        embed = discord.Embed(
            title="✅ Configuration Check Passed",
            description=(
                "Saved roles, channels, choices, and permissions look ready. "
                "This check does **not** claim the real feature flows were tested."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Next",
            value="Press **Test Features** and confirm each enabled flow in the server.",
            inline=False,
        )
    else:
        blockers = fields.get("Fix These First") or fields.get("Try this") or original.description
        embed = discord.Embed(
            title="🚫 Configuration Needs Attention",
            description="Fix this before testing features.",
            color=discord.Color.red(),
        )
        _add_all_lines_field(
            embed,
            "Fix next",
            _all_lines(blockers),
            fallback="Return to guided setup.",
        )

    warnings = fields.get("Optional Later", "")
    if warnings and not warnings.lstrip().startswith("✅"):
        _add_all_lines_field(embed, "Optional later", _all_lines(warnings))
    return embed


async def _open_plan(interaction: discord.Interaction) -> None:
    guild = await _require_guild(interaction)
    if guild is None:
        return
    await setup.solid._safe_defer_update(interaction)
    from . import public_setup_fresh_choice as fresh

    hidden = (
        "\n\n🔒 ID/Web plans are hidden because this server is not approved for them."
        if not fresh.id_verify_allowed_for_guild(guild)
        else ""
    )
    embed = discord.Embed(
        title="⚡ Choose a Setup Plan",
        description="Pick the closest goal. You can change individual features later." + hidden,
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Changing plans does not delete server items.")
    await setup.solid._edit_or_followup(interaction, embed=embed, view=fresh.SetupTypeChoiceView(guild=guild))


async def _open_guided(interaction: discord.Interaction, *, saved_message: str = "") -> None:
    guild = await _require_guild(interaction)
    if guild is None:
        return
    await setup.solid._safe_defer_update(interaction)
    target, title, explanation, key = await setup._guided_setup_target(guild)
    if target == "ready":
        await setup._open_health_check(interaction, saved_message=saved_message, already_deferred=True)
        return

    _progress, done, total, _next = await _ORIGINAL_PROGRESS(guild)
    saved = f"✅ {saved_message}\n\n" if saved_message else ""
    embed = discord.Embed(
        title=f"⚡ Quick Setup · {done}/{total}",
        description=f"{saved}**Next: {title}**\n{explanation}",
        color=discord.Color.blurple(),
    )
    view = setup.ContinueSetupView(target=target, requirement_key=key, ready=False)
    await setup.solid._edit_or_followup(interaction, embed=embed, view=view)


async def _open_manager(interaction: discord.Interaction) -> None:
    guild = await _require_guild(interaction)
    if guild is None:
        return
    try:
        state = service_state_from_config(await get_guild_config(guild.id, refresh=True))
        enabled = _enabled_text(state)
    except Exception:
        enabled = "Could not load right now"
    embed = discord.Embed(
        title="🧰 Manage Dank Shield",
        description=f"Choose one Dank Shield section below.\nEnabled: **{enabled}**",
        color=discord.Color.blurple(),
    )
    await setup.solid._edit_or_followup(interaction, embed=embed, view=CompactManagerView())


async def _open_advanced(interaction: discord.Interaction) -> None:
    if not await setup.solid._require_setup_permission(interaction):
        return
    embed = discord.Embed(
        title="⚙️ Advanced Setup",
        description="Troubleshooting and recovery stay here so they do not crowd normal setup.",
        color=discord.Color.blurple(),
    )
    await setup.solid._edit_or_followup(interaction, embed=embed, view=CompactAdvancedView())


async def _category_payload(
    guild: discord.Guild,
    *,
    title: str = "🎫 Ticket Menu",
) -> tuple[discord.Embed, Any]:
    _old, view = await _ORIGINAL_CATEGORY_PAYLOAD(guild, title=title)
    error = str(getattr(view, "db_error", "") or "")
    loaded_rows = list(getattr(view, "rows", []) or [])
    if error:
        embed = discord.Embed(title=title, description="Ticket choices could not be loaded.", color=discord.Color.red())
        embed.add_field(name="Error", value=error[:1024], inline=False)
        return embed, view

    rows = [
        row
        for row in loaded_rows
        if isinstance(row, dict)
        and setup._plain_bool(row.get("is_enabled", row.get("enabled", True)), default=True)
    ]
    default = next((row for row in rows if bool(row.get("is_default"))), {})
    embed = discord.Embed(
        title=title,
        description=(
            f"Choices enabled: **{len(rows)}**\n"
            f"Default fallback: **{default.get('name') or 'Not chosen'}**\n"
            "Use the controls below to edit, add, reorder, or review choices."
        ),
        color=discord.Color.blurple(),
    )
    warning = setup.solid._category_governance_text(rows)
    if not str(warning).lstrip().startswith("✅"):
        embed.add_field(name="Needs attention", value=str(warning)[:1024], inline=False)
    return embed, view


async def _launch_state(guild: discord.Guild) -> dict[str, Any]:
    state = await setup.load_setup_service_state(guild.id)
    return {
        "tickets": bool(state.tickets),
        "verification": bool(state.verification_enabled),
        "basic_verify": bool(state.simple_verify),
        "voice_verify": bool(state.voice_verify),
        "id_verify": bool(state.id_verify),
        "spam_guard": bool(state.spam_guard),
        "logs": bool(state.logs),
        "completed": bool(state.completed),
    }


def required_test_keys(state: dict[str, Any]) -> tuple[str, ...]:
    keys: list[str] = []
    if state.get("tickets"):
        keys.append("tickets")

    specific = False
    for source, key in (
        ("basic_verify", "simple_verify"),
        ("voice_verify", "voice_verify"),
        ("id_verify", "id_verify"),
    ):
        if state.get(source):
            keys.append(key)
            specific = True
    if state.get("verification") and not specific:
        keys.append("verification")
    if state.get("spam_guard"):
        keys.append("spam_guard")
    if state.get("logs"):
        keys.append("logs")
    return tuple(keys)


def _confirmed(
    state: dict[str, Any],
    values: Optional[set[str] | frozenset[str]],
) -> frozenset[str]:
    return frozenset(set(required_test_keys(state)).intersection(set(values or set())))


# ---------------------------------------------------------------------------
# Guided-test confirmations are also a durable record, not just a session.
#
# The per-message session cache above is a convenience for one panel; on
# its own it stranded setup completion (2026-12-28, owner report): the
# owner marked every enabled flow, pressed Setup Home, and the marks —
# keyed to that one ephemeral message, in memory, 30-minute TTL — were
# unreachable from every other panel, and no other panel offered Finish
# Setup. Every mark is therefore written to guild config under
# ``setup_guided_test_confirmed`` and merged back on open, so progress
# survives panel changes, restarts, and TTL expiry. The stored set is
# always intersected with the guild's *current* required flows, so a
# feature turned off drops out and a feature turned on starts
# unconfirmed — the record can never claim a flow that is not required.
# ---------------------------------------------------------------------------

GUIDED_TEST_CONFIRMED_KEY = "setup_guided_test_confirmed"


def _persisted_confirmed_from_config(
    cfg: Any,
    state: dict[str, Any],
) -> frozenset[str]:
    raw: Any = None
    try:
        raw = cfg.get(GUIDED_TEST_CONFIRMED_KEY) if hasattr(cfg, "get") else None
    except Exception:
        raw = None
    if raw is None:
        try:
            raw = getattr(cfg, GUIDED_TEST_CONFIRMED_KEY, None)
        except Exception:
            raw = None
    if isinstance(raw, str):
        values = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        values = [str(value) for value in raw]
    else:
        values = []
    return _confirmed(state, {value for value in values if value})


async def _load_persisted_confirmed(
    guild_id: int,
    state: dict[str, Any],
) -> frozenset[str]:
    try:
        cfg = await get_guild_config(int(guild_id), refresh=True)
    except Exception:
        return frozenset()
    return _persisted_confirmed_from_config(cfg, state)


async def _write_guided_test_confirmed(guild_id: int, values: Any) -> None:
    """Default durable writer (a seam so tests can substitute the store)."""

    from ..commands_ext.public_setup_config_writer import upsert_guild_config

    await upsert_guild_config(
        int(guild_id),
        {
            GUIDED_TEST_CONFIRMED_KEY: sorted(str(value) for value in values),
            "setup_guided_test_confirmed_at": datetime.now(timezone.utc).isoformat(),
            "__config_write_mode": "explicit_override",
            "__config_write_source": "/dank setup guided test",
        },
    )


async def _persist_confirmed(
    interaction: discord.Interaction,
    state: dict[str, Any],
    confirmed: Optional[set[str] | frozenset[str]],
) -> frozenset[str]:
    checked = _confirmed(state, confirmed)
    guild = getattr(interaction, "guild", None)
    guild_id = int(getattr(guild, "id", 0) or 0)
    if guild_id:
        try:
            await _write_guided_test_confirmed(guild_id, checked)
        except Exception:
            pass
    return checked


async def _load_all_confirmed(
    interaction: discord.Interaction,
    state: dict[str, Any],
) -> frozenset[str]:
    """Session marks merged with the durable record for this guild."""

    checked = set(_load_test_session(interaction, state))
    guild = getattr(interaction, "guild", None)
    guild_id = int(getattr(guild, "id", 0) or 0)
    if guild_id:
        checked |= await _load_persisted_confirmed(guild_id, state)
    return _confirmed(state, checked)


def _test_session_key(interaction: discord.Interaction) -> tuple[int, int, int]:
    guild_id = int(getattr(getattr(interaction, "guild", None), "id", 0) or 0)
    user_id = int(getattr(getattr(interaction, "user", None), "id", 0) or 0)
    message_id = int(getattr(getattr(interaction, "message", None), "id", 0) or 0)
    return guild_id, user_id, message_id


def _purge_test_sessions(now: Optional[float] = None) -> None:
    current = monotonic() if now is None else float(now)
    expired = [
        key
        for key, (saved_at, _signature, _confirmed_values) in _TEST_SESSIONS.items()
        if current - saved_at > _TEST_SESSION_TTL_SECONDS
    ]
    for key in expired:
        _TEST_SESSIONS.pop(key, None)
    if len(_TEST_SESSIONS) > _TEST_SESSION_LIMIT:
        oldest = sorted(_TEST_SESSIONS, key=lambda key: _TEST_SESSIONS[key][0])
        for key in oldest[: len(_TEST_SESSIONS) - _TEST_SESSION_LIMIT]:
            _TEST_SESSIONS.pop(key, None)


def _load_test_session(
    interaction: discord.Interaction,
    state: dict[str, Any],
) -> frozenset[str]:
    _purge_test_sessions()
    key = _test_session_key(interaction)
    saved = _TEST_SESSIONS.get(key)
    if saved is None:
        return frozenset()
    _saved_at, signature, values = saved
    current_signature = required_test_keys(state)
    if signature != current_signature:
        _TEST_SESSIONS.pop(key, None)
        return frozenset()
    return _confirmed(state, values)


def _save_test_session(
    interaction: discord.Interaction,
    state: dict[str, Any],
    values: Optional[set[str] | frozenset[str]],
) -> frozenset[str]:
    _purge_test_sessions()
    confirmed = _confirmed(state, values)
    _TEST_SESSIONS[_test_session_key(interaction)] = (
        monotonic(),
        required_test_keys(state),
        confirmed,
    )
    _purge_test_sessions()
    return confirmed


def _clear_test_session(interaction: discord.Interaction) -> None:
    _TEST_SESSIONS.pop(_test_session_key(interaction), None)


async def _open_test_area_picker(
    interaction: discord.Interaction,
    state: dict[str, Any],
    confirmed: frozenset[str],
    *,
    placeholder: str = "Choose a feature to test…",
    home_factory: Any = None,
) -> None:
    state = dict(state)
    confirmed = frozenset(confirmed)
    choices = [
        make_choice(
            TEST_SPECS[key][0],
            key,
            emoji="✅" if key in confirmed else TEST_SPECS[key][1],
            description=("Tested" if key in confirmed else "Not tested") + " · open instructions",
        )
        for key in required_test_keys(state)
    ]

    async def on_pick(pick_interaction: discord.Interaction, value: str) -> None:
        await _open_feature_test(pick_interaction, state, confirmed, value)

    async def on_home(home_interaction: discord.Interaction) -> None:
        message = getattr(home_interaction, "message", None)
        embeds = getattr(message, "embeds", None) if message is not None else None
        if home_factory is not None:
            home_view = home_factory(state, confirmed)
        else:
            home_view = CompactTestView(state, confirmed=confirmed)
        await home_interaction.response.edit_message(
            embed=embeds[0] if embeds else None,
            view=home_view,
        )

    picker = _CompactPickerView(
        choices=choices,
        on_pick=on_pick,
        custom_id="dank_setup_test:area:v1",
        placeholder=placeholder,
        title="Test Your Setup",
        on_home=on_home,
    )
    message = getattr(interaction, "message", None)
    embeds = getattr(message, "embeds", None) if message is not None else None
    await interaction.response.edit_message(
        embed=embeds[0] if embeds else None,
        view=picker,
    )


class CompactTestView(discord.ui.View):
    def __init__(
        self,
        state: Optional[dict[str, Any]] = None,
        *,
        confirmed: Optional[set[str] | frozenset[str]] = None,
    ) -> None:
        super().__init__(timeout=900)
        self.state = dict(state or {})
        self.confirmed = _confirmed(self.state, confirmed)
        required = set(required_test_keys(self.state))
        if required:
            _add(self, "Choose a Feature to Test", "🧪", discord.ButtonStyle.secondary, "dank_setup_test:area:open:v1", self._area, 0)
        if not self.state.get("completed"):
            _add(
                self,
                "Finish Setup",
                "🏁",
                discord.ButtonStyle.success,
                "dank_setup_test:finish",
                self._finish,
                1,
                disabled=not required.issubset(self.confirmed),
            )
        _add(self, "Recheck Configuration", "🩺", discord.ButtonStyle.secondary, "dank_setup_test:check", self._check, 1)
        _add(self, "Setup Home", "🏠", discord.ButtonStyle.secondary, "dank_setup_test:home", self._home, 2)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_test:close", self._close, 2)

    async def _area(self, interaction: discord.Interaction) -> None:
        await _open_test_area_picker(interaction, self.state, self.confirmed)

    async def _finish(self, interaction: discord.Interaction) -> None:
        await _finish(interaction, self.confirmed)

    async def _check(self, interaction: discord.Interaction) -> None:
        await setup._open_health_check(interaction)

    async def _home(self, interaction: discord.Interaction) -> None:
        await setup._home_edit(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        _clear_test_session(interaction)
        await setup._close_setup(interaction)


class FeatureTestView(discord.ui.View):
    def __init__(self, state: dict[str, Any], confirmed: frozenset[str], key: str) -> None:
        super().__init__(timeout=900)
        self.state = dict(state)
        self.confirmed = frozenset(confirmed)
        self.key = key

        if key == "tickets":
            _add(self, "Post / Refresh Ticket Panel", "🎫", discord.ButtonStyle.primary, "dank_setup_test:ticket_panel", self._ticket_panel, 0)
            _add(self, "Create Test Ticket", "🧪", discord.ButtonStyle.primary, "dank_setup_test:create_ticket", self._ticket, 0)
        elif key == "simple_verify":
            _add(self, "Post / Refresh Panel", "✅", discord.ButtonStyle.primary, "dank_setup_test:verify_panel", self._verify_panel, 0)

        _add(
            self,
            "Tested" if key in confirmed else "Mark Tested",
            "✅",
            discord.ButtonStyle.success,
            "dank_setup_test:mark",
            self._mark,
            1,
        )
        _add(self, "Back to Checklist", "↩️", discord.ButtonStyle.secondary, "dank_setup_test:back", self._back, 1)
        _add(self, "Close", "✖️", discord.ButtonStyle.danger, "dank_setup_test:close_feature", self._close, 1)

    async def _ticket_panel(self, interaction: discord.Interaction) -> None:
        try:
            from .public_ticket_panel_commands import post_ticket_panel_callback
            await post_ticket_panel_callback(interaction)
        except Exception as exc:
            await _action_error(interaction, "Could not post the ticket panel", exc)

    async def _ticket(self, interaction: discord.Interaction) -> None:
        await setup._create_setup_test_ticket(interaction)

    async def _verify_panel(self, interaction: discord.Interaction) -> None:
        try:
            from .public_verify_basic_panel import verify_panel
            await verify_panel(interaction)
        except Exception as exc:
            await _action_error(interaction, "Could not post the Verify panel", exc)

    async def _mark(self, interaction: discord.Interaction) -> None:
        if not await setup.solid._require_setup_permission(interaction):
            return
        await setup.solid._safe_defer_update(interaction)
        await _render_tests(interaction, self.state, frozenset(set(self.confirmed) | {self.key}))

    async def _back(self, interaction: discord.Interaction) -> None:
        await setup.solid._safe_defer_update(interaction)
        await _render_tests(interaction, self.state, self.confirmed)

    async def _close(self, interaction: discord.Interaction) -> None:
        _clear_test_session(interaction)
        await setup._close_setup(interaction)


async def _render_tests(
    interaction: discord.Interaction,
    state: dict[str, Any],
    confirmed: Optional[set[str] | frozenset[str]] = None,
) -> None:
    checked = _save_test_session(interaction, state, confirmed)
    # Renders are monotonic: a stale panel can never shrink the record.
    guild = getattr(interaction, "guild", None)
    if guild is not None:
        checked = _confirmed(
            state, checked | await _load_persisted_confirmed(guild.id, state)
        )
        _save_test_session(interaction, state, checked)
    await _persist_confirmed(interaction, state, checked)
    required = set(required_test_keys(state))
    lines = [
        f"{'✅' if key in checked else '⬜'} **{TEST_SPECS[key][0]}**"
        for key in required_test_keys(state)
    ]
    remaining_labels = [
        TEST_SPECS[key][0]
        for key in required_test_keys(state)
        if key not in checked
    ]
    if state.get("completed"):
        finish = "Setup is already finished. Select any area to test it again."
    elif required.issubset(checked):
        finish = "Every enabled feature is marked tested. **Finish Setup** is unlocked."
    else:
        finish = (
            "Still to confirm: "
            + ", ".join(remaining_labels)
            + ". Finish Setup unlocks after every enabled feature is marked tested."
        )

    embed = discord.Embed(
        title="🧪 Test Features",
        description=(
            "The automatic configuration check passed. Now verify real Discord "
            "behavior one feature at a time."
        ),
        color=discord.Color.green() if required.issubset(checked) else discord.Color.blurple(),
    )
    embed.add_field(
        name=f"Progress · {len(checked)} of {len(required)} flows confirmed",
        value="\n".join(lines) or "No enabled features require testing.",
        inline=False,
    )
    embed.add_field(name="Finish", value=finish, inline=False)
    await setup.solid._edit_or_followup(
        interaction,
        embed=embed,
        view=CompactTestView(state, confirmed=checked),
    )


async def _open_tests(
    interaction: discord.Interaction,
    *,
    confirmed: Optional[set[str] | frozenset[str]] = None,
) -> None:
    guild = await _require_guild(interaction)
    if guild is None:
        return
    await setup.solid._safe_defer_update(interaction)
    target, _title, _explanation, _key = await setup._guided_setup_target(guild)
    if target != "ready":
        await setup._open_health_check(interaction, already_deferred=True)
        return
    state = await _launch_state(guild)
    if confirmed is None:
        confirmed = await _load_all_confirmed(interaction, state)
    await _render_tests(interaction, state, confirmed)


async def _open_feature_test(
    interaction: discord.Interaction,
    state: dict[str, Any],
    confirmed: frozenset[str],
    key: str,
) -> None:
    if not await setup.solid._require_setup_permission(interaction):
        return
    if key not in required_test_keys(state):
        await _render_tests(interaction, state, confirmed)
        return

    label, emoji, instructions = TEST_SPECS[key]
    tested = key in confirmed
    embed = discord.Embed(
        title=f"{emoji} Test {label}",
        description=instructions,
        color=discord.Color.green() if tested else discord.Color.blurple(),
    )
    embed.add_field(
        name="Status",
        value=(
            "✅ Marked tested. Run it again whenever needed."
            if tested
            else "⬜ Check the real result first, then press **Mark Tested**."
        ),
        inline=False,
    )
    await setup.solid._edit_or_followup(
        interaction,
        embed=embed,
        view=FeatureTestView(state, confirmed, key),
    )


async def _finish(
    interaction: discord.Interaction,
    confirmed: Optional[set[str] | frozenset[str]] = None,
) -> None:
    guild = await _require_guild(interaction)
    if guild is None:
        return
    await setup.solid._safe_defer_update(interaction)
    target, _title, _explanation, _key = await setup._guided_setup_target(guild)
    if target != "ready":
        await setup._open_health_check(interaction, already_deferred=True)
        return

    state = await _launch_state(guild)
    required = set(required_test_keys(state))
    # Finish must work from any panel, not only the one message where
    # the marks were pressed: merge the caller's set with the session
    # and the durable record before judging completeness.
    checked = _confirmed(state, confirmed)
    checked = _confirmed(state, checked | await _load_all_confirmed(interaction, state))
    if not state.get("completed") and not required.issubset(checked):
        await _render_tests(interaction, state, checked)
        return

    completed = await mark_setup_completed(guild.id, actor=interaction.user)
    _clear_test_session(interaction)
    await _persist_confirmed(interaction, state, frozenset())
    embed = discord.Embed(
        title="✅ Setup Finished",
        description=(
            "The enabled features were confirmed. Setup counts as "
            "complete while every required item stays configured — if "
            "one is removed, Home and Setup will name exactly what is "
            "missing."
        ),
        color=discord.Color.green(),
    )
    embed.add_field(name="Enabled", value=_enabled_text(completed), inline=False)
    await setup.solid._edit_or_followup(interaction, embed=embed, view=setup.FinishedSetupView())


def apply_compact_setup_patch() -> None:
    global _PATCHED
    if _PATCHED:
        return
    setup._build_plain_setup_health_embed = _health_embed
    setup._build_setup_help_embed = _help_embed
    setup._product_main_setup_payload = _main_payload
    setup._open_choose_setup_type = _open_plan
    setup._open_guided_setup = _open_guided
    setup._open_manage_setup = _open_manager
    setup._open_advanced_settings = _open_manager
    setup._open_test_launch = _open_tests
    setup._finish_setup = _finish
    setup.ProductSetupHomeView = CompactSetupHomeView
    setup.ManageSetupView = CompactManagerView
    setup.AdvancedSettingsHubView = CompactManagerView
    setup.SetupReviewView = CompactReviewView
    setup.LaunchTestView = CompactTestView
    setup.solid._build_category_manager_payload = _category_payload
    _PATCHED = True


def register_public_setup_compact_commands(bot: Any, tree: Any) -> None:
    _ = bot, tree
    apply_compact_setup_patch()
    print("✅ public_setup_compact: compact navigation and explicit feature testing active")


__all__ = [
    "CompactAdvancedView",
    "CompactManagerView",
    "CompactReviewView",
    "CompactSetupHomeView",
    "CompactTestView",
    "FeatureTestView",
    "apply_compact_setup_patch",
    "register_public_setup_compact_commands",
    "required_test_keys",
]
