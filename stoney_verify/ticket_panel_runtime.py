from __future__ import annotations

"""Restart-safe runtime registration for the canonical public ticket panel.

Ticket creation behavior remains owned by
``commands_ext.public_ticket_panel_clean``.  This module owns only the Discord
runtime bindings that must exist even when slash-command profile selection or an
unrelated command registration failure skips the public ticket command module.
"""

import asyncio
import copy
import os
import time
from typing import Any, Mapping

import discord

from .commands_ext import public_ticket_panel_clean as panel
from .startup_guards.discord_api_safety import fetch_message_with_api_safety

_RUNTIME_VIEW_REGISTERED = False
_RUNTIME_FALLBACK_LISTENER_REGISTERED = False
_RUNTIME_READY_RECONCILER_REGISTERED = False
_RUNTIME_READY_RECONCILE_STARTED = False
_RUNTIME_REGISTRATION_ERROR = ""
_BOUND_PANEL_MESSAGE_IDS: set[int] = set()

_TICKET_PANEL_APPLICATION_ID_KEY = "ticket_panel_application_id"
_PUBLIC_PANEL_EMBED_VERSION_KEY = "ticket_panel_public_embed_version"

_TICKET_SELECT_COMPONENT_TYPE = 3
_TICKET_PICKER_CONTENT = "Choose a ticket type."
_TICKET_PICKER_TITLE = "Create Ticket"


def _env_int(name: str, default: int) -> int:
    try:
        raw = str(os.getenv(name, "") or "").strip()
        if not raw:
            return int(default)
        return max(0, int(raw))
    except Exception:
        return int(default)


def _legacy_panel_reconcile_limit() -> int:
    return max(
        1,
        min(
            200,
            _env_int("DANK_TICKET_PANEL_LEGACY_RECONCILE_PER_START", 50),
        ),
    )


def _custom_id(interaction: discord.Interaction) -> str:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    try:
        return str(data.get("custom_id") or "").strip()
    except Exception:
        return ""


def _safe_id(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0


def _component_type(interaction: discord.Interaction) -> int:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    return _safe_id(data.get("component_type"))


def _selected_values(interaction: discord.Interaction) -> list[str]:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    values = data.get("values")
    if not isinstance(values, list):
        return []
    return [str(value or "").strip() for value in values if str(value or "").strip()]


def _interaction_age_ms(interaction: discord.Interaction) -> int:
    """Best-effort age of the Discord interaction when our listener sees it."""
    try:
        created_at = getattr(interaction, "created_at", None)
        if created_at is None:
            return -1
        age = (discord.utils.utcnow() - created_at).total_seconds() * 1000.0
        return max(0, int(round(age)))
    except Exception:
        return -1


def _response_done(interaction: discord.Interaction) -> bool:
    try:
        return bool(interaction.response.is_done())
    except Exception:
        return False


def _trace(
    interaction: discord.Interaction,
    stage: str,
    *,
    elapsed_ms: int | None = None,
) -> None:
    """Emit narrow telemetry for the clean Create Ticket interaction only."""
    try:
        guild = getattr(interaction, "guild", None)
        user = getattr(interaction, "user", None)
        parts = [
            "🔎 ticket_panel_trace",
            f"stage={stage}",
            f"interaction={_safe_id(getattr(interaction, 'id', 0))}",
            f"guild={_safe_id(getattr(guild, 'id', 0))}",
            f"user={_safe_id(getattr(user, 'id', 0))}",
            f"custom_id={_custom_id(interaction)!r}",
            f"age_ms={_interaction_age_ms(interaction)}",
            f"response_done={_response_done(interaction)}",
        ]
        if elapsed_ms is not None:
            parts.append(f"listener_elapsed_ms={max(0, int(elapsed_ms))}")
        print(" ".join(parts))
    except Exception:
        pass


def _is_ticket_category_select(interaction: discord.Interaction) -> bool:
    """Identify only the temporary category picker emitted by the canonical panel.

    The select's Discord custom_id is intentionally not treated as durable state.
    Temporary views may use generated custom IDs, so recovery is instead scoped
    to the exact ticket-picker surface plus one selected value.  The current
    per-user menu session is validated again before delegation.
    """
    if _component_type(interaction) != _TICKET_SELECT_COMPONENT_TYPE:
        return False
    if len(_selected_values(interaction)) != 1:
        return False

    message = getattr(interaction, "message", None)
    if message is None:
        return False

    try:
        content = str(getattr(message, "content", "") or "").strip()
    except Exception:
        content = ""
    if content != _TICKET_PICKER_CONTENT:
        return False

    try:
        embeds = list(getattr(message, "embeds", None) or [])
    except Exception:
        embeds = []
    return any(
        str(getattr(embed, "title", "") or "").strip() == _TICKET_PICKER_TITLE
        for embed in embeds
    )


def _current_ticket_menu_session_id(interaction: discord.Interaction) -> str:
    guild = getattr(interaction, "guild", None)
    user = getattr(interaction, "user", None)
    guild_id = _safe_id(getattr(guild, "id", 0))
    user_id = _safe_id(getattr(user, "id", 0))
    if guild_id <= 0 or user_id <= 0:
        return ""

    try:
        key = panel._session_key(guild_id, user_id)
        state = panel._MENU_SESSIONS.get(key) or {}
        session_id = str(state.get("id") or "")
        if not session_id:
            return ""
        if not panel._menu_session_current(guild_id, user_id, session_id):
            return ""
        return session_id
    except Exception:
        return ""


async def _recover_ticket_category_select(
    interaction: discord.Interaction,
    *,
    started: float,
) -> None:
    """Recover a category select when discord.py's temporary view dispatch misses it."""
    selected = _selected_values(interaction)
    if len(selected) != 1:
        return

    guild = getattr(interaction, "guild", None)
    user = getattr(interaction, "user", None)
    guild_id = _safe_id(getattr(guild, "id", 0))
    user_id = _safe_id(getattr(user, "id", 0))
    if guild is None or user is None or guild_id <= 0 or user_id <= 0:
        return

    session_id = _current_ticket_menu_session_id(interaction)

    # Acknowledge first so a DB/config lookup cannot burn Discord's component
    # response window.  deferred_message_update keeps the source ephemeral
    # message editable by the canonical callback.
    try:
        await interaction.response.defer()
    except Exception:
        if _response_done(interaction):
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            _trace(
                interaction,
                "category_ack_observed_during_fallback",
                elapsed_ms=elapsed_ms,
            )
            return
        raise

    elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
    _trace(interaction, "category_fallback_dispatch", elapsed_ms=elapsed_ms)

    if not session_id:
        await panel._stale_ticket_menu(interaction)
        _trace(interaction, "category_fallback_stale", elapsed_ms=elapsed_ms)
        return

    rows, _warning = await panel._load_rows(guild)
    slug = selected[0]
    valid_slugs = {panel._row_slug(row) for row in rows}
    if slug not in valid_slugs:
        await panel._stale_ticket_menu(interaction)
        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        _trace(interaction, "category_fallback_invalid_value", elapsed_ms=elapsed_ms)
        return

    # Delegate the actual transition to the canonical ticket-type pick
    # handler. This runtime layer does not create tickets or own
    # category semantics.
    await panel._apply_ticket_type_pick(interaction, rows, user_id, session_id, slug)
    elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
    _trace(interaction, "category_fallback_return", elapsed_ms=elapsed_ms)


async def _ticket_panel_fallback_listener(
    interaction: discord.Interaction,
) -> None:
    """Recover clean-panel interactions only when earlier component dispatch missed them."""
    started = time.monotonic()
    try:
        if interaction.type is not discord.InteractionType.component:
            return

        if _custom_id(interaction) in panel.PANEL_BUTTON_CUSTOM_IDS:
            _trace(interaction, "listener_received")

            # Give discord.py's registered component handlers the first chance to
            # acknowledge the interaction. The canonical handler has its own
            # interaction-id lock, so this listener cannot create a duplicate
            # ticket/menu if another route wakes at nearly the same time.
            await asyncio.sleep(0.15)
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            if _response_done(interaction):
                _trace(
                    interaction,
                    "ack_observed_before_fallback",
                    elapsed_ms=elapsed_ms,
                )
                return

            _trace(interaction, "fallback_dispatch", elapsed_ms=elapsed_ms)
            await panel.handle_public_ticket_panel_click(interaction)
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            _trace(interaction, "fallback_return", elapsed_ms=elapsed_ms)
            return

        if not _is_ticket_category_select(interaction):
            return

        _trace(interaction, "category_listener_received")

        # Temporary/ephemeral views normally dispatch through discord.py.  The
        # live failure proved that path can miss while the persistent panel
        # button still works, so give it the same bounded recovery chance.
        await asyncio.sleep(0.15)
        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        if _response_done(interaction):
            _trace(
                interaction,
                "category_ack_observed_before_fallback",
                elapsed_ms=elapsed_ms,
            )
            return

        await _recover_ticket_category_select(interaction, started=started)
    except Exception as exc:
        try:
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            _trace(interaction, "fallback_exception", elapsed_ms=elapsed_ms)
            print(
                "⚠️ ticket_panel_runtime fallback failed: "
                f"{type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


def bind_public_ticket_panel_message(bot: Any, message_id: int) -> bool:
    mid = _safe_id(message_id)
    if mid <= 0:
        return False
    if mid in _BOUND_PANEL_MESSAGE_IDS:
        return True
    try:
        add_view = getattr(bot, "add_view", None)
        if not callable(add_view):
            return False
        add_view(panel.PublicCreateTicketPanelView(), message_id=mid)
        _BOUND_PANEL_MESSAGE_IDS.add(mid)
        return True
    except Exception as exc:
        try:
            print(
                "⚠️ ticket_panel_runtime exact message bind failed "
                f"message={mid} error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return False


def _row_ticket_panel_config(row: Mapping[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    try:
        for bucket in ("settings", "config", "metadata", "meta"):
            nested = row.get(bucket)
            if isinstance(nested, Mapping):
                cfg.update(dict(nested))
        for key, value in row.items():
            if key not in {"settings", "config", "metadata", "meta"} and value is not None:
                cfg[key] = value
    except Exception:
        pass
    return cfg


async def _discover_ticket_panel_rows(
    guild_ids: list[int],
) -> dict[int, dict[str, Any]]:
    if not guild_ids:
        return {}

    try:
        from .globals import get_supabase
        from .guild_config import GUILD_CONFIG_TABLE_FALLBACKS
    except Exception:
        return {}

    sb = get_supabase()
    if sb is None:
        return {}

    def _read() -> dict[int, dict[str, Any]]:
        found: dict[int, dict[str, Any]] = {}
        for start in range(0, len(guild_ids), 100):
            batch = guild_ids[start : start + 100]
            rows = None
            for table_name in GUILD_CONFIG_TABLE_FALLBACKS:
                try:
                    response = (
                        sb.table(table_name)
                        .select("guild_id,settings,config,metadata,meta")
                        .in_("guild_id", [str(gid) for gid in batch])
                        .execute()
                    )
                    rows = list(getattr(response, "data", None) or [])
                    break
                except Exception:
                    continue
            for row in list(rows or []):
                if not isinstance(row, Mapping):
                    continue
                gid = _safe_id(row.get("guild_id"))
                if gid <= 0:
                    continue
                cfg = _row_ticket_panel_config(row)
                if (
                    _safe_id(cfg.get("ticket_panel_channel_id")) > 0
                    or _safe_id(cfg.get("support_channel_id")) > 0
                ):
                    found[gid] = cfg
        return found

    try:
        return await asyncio.to_thread(_read)
    except Exception as exc:
        try:
            print(
                "⚠️ ticket_panel_runtime panel discovery failed "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return {}


def _message_custom_ids(message: Any) -> set[str]:
    found: set[str] = set()

    def visit(component: Any) -> None:
        try:
            custom_id = str(getattr(component, "custom_id", "") or "").strip()
            if custom_id:
                found.add(custom_id)
        except Exception:
            pass
        try:
            for child in list(getattr(component, "children", None) or []):
                visit(child)
        except Exception:
            pass

    try:
        for component in list(getattr(message, "components", None) or []):
            visit(component)
    except Exception:
        pass
    return found


def _message_looks_like_ticket_panel(message: Any) -> bool:
    ids = _message_custom_ids(message)
    if ids.intersection(set(panel.PANEL_BUTTON_CUSTOM_IDS)):
        return True

    try:
        embeds = list(getattr(message, "embeds", None) or [])
    except Exception:
        embeds = []
    for embed in embeds:
        title = str(getattr(embed, "title", "") or "").strip()
        footer = str(getattr(getattr(embed, "footer", None), "text", "") or "").strip()
        if title == "🎫 Need help? Open a ticket":
            return True
        if "Dank Shield ticket panel" in footer:
            return True
    return False


def _public_ticket_embed_without_internal_details(message: Any) -> discord.Embed | None:
    """Preserve existing public copy while removing legacy operational fields."""
    embeds = list(getattr(message, "embeds", None) or [])
    if len(embeds) != 1 or not isinstance(embeds[0], discord.Embed):
        return None
    original = embeds[0]
    indices = [
        index
        for index, field in enumerate(original.fields)
        if str(getattr(field, "name", "") or "").strip().casefold() == "panel lifetime"
    ]
    if not indices:
        return None
    cleaned = copy.deepcopy(original)
    for index in reversed(indices):
        cleaned.remove_field(index)
    return cleaned


async def _reserve_recovery_requests(
    weight: int,
    *,
    label: str,
) -> None:
    try:
        from .startup_guards.discord_api_safety import (
            reserve_recovery_discord_rest_requests,
        )
        await reserve_recovery_discord_rest_requests(
            max(1, int(weight)),
            label=label,
        )
    except Exception:
        return


async def _persist_ticket_panel_identity(
    guild: discord.Guild,
    channel: discord.TextChannel,
    message: discord.Message,
) -> None:
    await panel.persist_public_ticket_panel_identity(
        int(guild.id),
        int(channel.id),
        int(message.id),
        application_id=_safe_id(
            getattr(getattr(guild, "me", None), "id", 0)
        ),
        presentation_version=panel.PUBLIC_PANEL_EMBED_VERSION,
    )


async def _post_current_ticket_panel(
    bot: Any,
    channel: discord.TextChannel,
) -> discord.Message:
    await _reserve_recovery_requests(
        1,
        label=(
            "ticket panel replacement post "
            f"guild={int(channel.guild.id)} channel={int(channel.id)}"
        ),
    )
    message = await panel.post_public_ticket_panel_message(channel)
    bind_public_ticket_panel_message(bot, int(message.id))
    return message


async def _delete_stale_foreign_panel_if_safe(
    message: discord.Message,
) -> bool:
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None)
    if not isinstance(channel, discord.TextChannel) or not isinstance(guild, discord.Guild):
        return False
    if not _message_looks_like_ticket_panel(message):
        return False

    me = getattr(guild, "me", None)
    try:
        if me is None or not bool(channel.permissions_for(me).manage_messages):
            return False
    except Exception:
        return False

    try:
        await _reserve_recovery_requests(
            1,
            label=(
                "ticket panel stale foreign delete "
                f"guild={int(guild.id)} channel={int(channel.id)}"
            ),
        )
        await message.delete()
        return True
    except Exception:
        return False


async def _reconcile_saved_ticket_panel(
    bot: Any,
    guild: discord.Guild,
    cfg: Mapping[str, Any],
    *,
    allow_legacy_rest: bool,
) -> str:
    channel_id = _safe_id(
        cfg.get("ticket_panel_channel_id")
        or cfg.get("support_channel_id")
        or cfg.get("ticket_support_channel_id")
    )
    message_id = _safe_id(
        cfg.get("ticket_panel_message_id")
        or cfg.get("support_message_id")
        or cfg.get("ticket_support_message_id")
    )
    saved_application_id = _safe_id(
        cfg.get(_TICKET_PANEL_APPLICATION_ID_KEY)
    )
    current_application_id = _safe_id(
        getattr(getattr(guild, "me", None), "id", 0)
    )

    channel = guild.get_channel(channel_id) if channel_id > 0 else None
    if not isinstance(channel, discord.TextChannel):
        return "no_channel"

    if message_id > 0 and (
        saved_application_id > 0
        and saved_application_id == current_application_id
        and _safe_id(cfg.get(_PUBLIC_PANEL_EMBED_VERSION_KEY)) >= panel.PUBLIC_PANEL_EMBED_VERSION
    ):
        return (
            "bound"
            if bind_public_ticket_panel_message(bot, message_id)
            else "bind_failed"
        )

    if not allow_legacy_rest:
        return "legacy_deferred"

    message: discord.Message | None = None
    if message_id > 0:
        try:
            message = await fetch_message_with_api_safety(
                channel,
                message_id,
                label=(
                    "ticket panel identity "
                    f"guild={int(guild.id)}"
                ),
                recovery=True,
            )
        except discord.NotFound:
            return "missing_message"
        except Exception as exc:
            try:
                print(
                    "⚠️ ticket_panel_runtime saved panel fetch failed "
                    f"guild={guild.id} channel={channel.id} message={message_id} "
                    f"error={type(exc).__name__}: {exc}"
                )
            except Exception:
                pass
            return "fetch_failed"
    else:
        try:
            await _reserve_recovery_requests(
                1,
                label=(
                    "ticket panel legacy history "
                    f"guild={int(guild.id)} channel={int(channel.id)}"
                ),
            )
            async for candidate in channel.history(limit=60):
                if _message_looks_like_ticket_panel(candidate):
                    message = candidate
                    break
        except Exception:
            return "scan_failed"
        if message is None:
            return "not_found"

    author_id = _safe_id(
        getattr(getattr(message, "author", None), "id", 0)
    )

    if author_id == current_application_id and current_application_id > 0:
        if not _message_looks_like_ticket_panel(message):
            return "saved_message_not_ticket_panel"
        ids = _message_custom_ids(message)
        needs_button_upgrade = panel.PANEL_BUTTON_CUSTOM_ID not in ids
        cleaned_embed = _public_ticket_embed_without_internal_details(message)
        if needs_button_upgrade or cleaned_embed is not None:
            # Existing panels can already have the canonical button ID but still
            # expose old staff diagnostics. Refresh their copy once, then record
            # the version so large installations do not refetch each restart.
            try:
                await _reserve_recovery_requests(
                    1,
                    label=(
                        "ticket panel public copy refresh "
                        f"guild={int(guild.id)} channel={int(channel.id)}"
                    ),
                )
                kwargs: dict[str, Any] = {}
                if needs_button_upgrade:
                    kwargs["embed"] = panel._panel_embed(guild)
                    kwargs["view"] = panel.PublicCreateTicketPanelView()
                else:
                    kwargs["embed"] = cleaned_embed
                await message.edit(**kwargs)
            except Exception:
                return "refresh_failed"

        await _persist_ticket_panel_identity(guild, channel, message)
        return (
            "migrated_current"
            if bind_public_ticket_panel_message(bot, int(message.id))
            else "bind_failed"
        )

    # A component message created by a different Discord application cannot
    # route its button interaction to the currently running application.
    # Replace only a message that is clearly the configured ticket panel.
    if _message_looks_like_ticket_panel(message):
        replacement = await _post_current_ticket_panel(bot, channel)
        deleted = await _delete_stale_foreign_panel_if_safe(message)
        return (
            "replaced_foreign_deleted"
            if deleted
            else "replaced_foreign"
        )

    return "saved_message_not_ticket_panel"


async def _reconcile_ticket_panels_after_ready(bot: Any) -> None:
    global _RUNTIME_READY_RECONCILE_STARTED
    if _RUNTIME_READY_RECONCILE_STARTED:
        return
    _RUNTIME_READY_RECONCILE_STARTED = True

    try:
        guilds = {
            int(guild.id): guild
            for guild in list(getattr(bot, "guilds", []) or [])
            if isinstance(guild, discord.Guild)
        }
        rows = await _discover_ticket_panel_rows(sorted(guilds))
        legacy_limit = _legacy_panel_reconcile_limit()
        legacy_used = 0
        counts: dict[str, int] = {}

        for gid, cfg in rows.items():
            guild = guilds.get(int(gid))
            if not isinstance(guild, discord.Guild):
                continue

            current_application_id = _safe_id(
                getattr(getattr(guild, "me", None), "id", 0)
            )
            saved_application_id = _safe_id(
                cfg.get(_TICKET_PANEL_APPLICATION_ID_KEY)
            )
            needs_legacy_rest = not (
                saved_application_id > 0
                and saved_application_id == current_application_id
            )
            allow_legacy_rest = True
            if needs_legacy_rest:
                if legacy_used >= legacy_limit:
                    allow_legacy_rest = False
                else:
                    legacy_used += 1

            result = await _reconcile_saved_ticket_panel(
                bot,
                guild,
                cfg,
                allow_legacy_rest=allow_legacy_rest,
            )
            counts[result] = counts.get(result, 0) + 1
            await asyncio.sleep(0)

        print(
            "✅ ticket_panel_runtime reconciliation complete "
            f"guilds={len(rows)} legacy_rest={legacy_used} results={counts}"
        )
    except Exception as exc:
        try:
            print(
                "⚠️ ticket_panel_runtime reconciliation failed "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


def _register_persistent_view_on_ready(bot: Any) -> bool:
    """Construct + register the persistent Create Ticket view inside the loop.

    A discord.py view built with no running event loop has no stopped
    future, so ViewStore silently discards every press on it (the
    2026-11-23 share-hub panel defect). Install therefore never constructs
    the view itself; construction happens here, from the on_ready
    listener, inside the bot's loop. The registered flags are set only on
    a successful add_view, so a failure is retried on the next on_ready
    refire (reconnect).
    """
    global _RUNTIME_VIEW_REGISTERED
    global _RUNTIME_REGISTRATION_ERROR

    if _RUNTIME_VIEW_REGISTERED:
        return True

    try:
        add_view = getattr(bot, "add_view", None)
        if not callable(add_view):
            raise RuntimeError("Discord client has no callable add_view")
        add_view(panel.PublicCreateTicketPanelView())
        _RUNTIME_VIEW_REGISTERED = True
        panel._PANEL_VIEW_REGISTERED = True
        _RUNTIME_REGISTRATION_ERROR = ""
        print("✅ ticket_panel_runtime: persistent view registered on ready")
        return True
    except Exception as exc:
        _RUNTIME_REGISTRATION_ERROR = (
            "persistent view: "
            f"{type(exc).__name__}: {exc}"
        )
        print(
            "⚠️ ticket_panel_runtime: persistent view registration failed "
            f"on ready: {type(exc).__name__}: {exc}"
        )
        return False


async def _ticket_panel_ready_listener(bot: Any) -> None:
    # Register the persistent view first, now that the event loop is
    # running; a view constructed before this point would be born dead.
    _register_persistent_view_on_ready(bot)
    try:
        asyncio.create_task(
            _reconcile_ticket_panels_after_ready(bot),
            name="ticket-panel-reconcile",
        )
    except Exception as exc:
        try:
            print(
                "⚠️ ticket_panel_runtime could not schedule reconciliation "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


def ticket_panel_runtime_status() -> dict[str, Any]:
    return {
        "persistent_view_registered": bool(_RUNTIME_VIEW_REGISTERED),
        "fallback_listener_registered": bool(
            _RUNTIME_FALLBACK_LISTENER_REGISTERED
        ),
        "panel_reconciler_registered": bool(
            _RUNTIME_READY_RECONCILER_REGISTERED
        ),
        "ready": bool(
            _RUNTIME_VIEW_REGISTERED
            or _RUNTIME_FALLBACK_LISTENER_REGISTERED
        ),
        "error": str(_RUNTIME_REGISTRATION_ERROR or ""),
    }


def install_public_ticket_panel_runtime(
    bot: Any,
    *,
    strict: bool = False,
) -> bool:
    """Install restart-safe handlers for already-posted clean ticket panels.

    The persistent view is the primary route.  The delayed listener is an
    independent recovery route for a missed persistent-view or temporary
    category-select dispatch.  Neither route owns ticket creation; both delegate
    to the canonical clean panel.

    The view itself is constructed later, inside the on_ready reconciler
    (see _register_persistent_view_on_ready): constructing it here, at
    import time with no running event loop, would register a born-dead
    view whose presses discord.py silently discards.
    """
    global _RUNTIME_VIEW_REGISTERED
    global _RUNTIME_FALLBACK_LISTENER_REGISTERED
    global _RUNTIME_READY_RECONCILER_REGISTERED
    global _RUNTIME_REGISTRATION_ERROR

    errors: list[str] = []

    # This module is the runtime registration authority. The clean command
    # registrar mirrors these flags after calling this installer, but its flags
    # are never trusted as proof that Discord registrations actually exist.
    if not _RUNTIME_FALLBACK_LISTENER_REGISTERED:
        try:
            add_listener = getattr(bot, "add_listener", None)
            if not callable(add_listener):
                raise RuntimeError(
                    "Discord client has no callable add_listener"
                )
            add_listener(
                _ticket_panel_fallback_listener,
                "on_interaction",
            )
            _RUNTIME_FALLBACK_LISTENER_REGISTERED = True
            panel._PANEL_FALLBACK_LISTENER_REGISTERED = True
        except Exception as exc:
            errors.append(
                "fallback listener: "
                f"{type(exc).__name__}: {exc}"
            )

    if not _RUNTIME_READY_RECONCILER_REGISTERED:
        try:
            add_listener = getattr(bot, "add_listener", None)
            if not callable(add_listener):
                raise RuntimeError(
                    "Discord client has no callable add_listener"
                )

            async def _ready_reconciler() -> None:
                await _ticket_panel_ready_listener(bot)

            add_listener(_ready_reconciler, "on_ready")
            _RUNTIME_READY_RECONCILER_REGISTERED = True
        except Exception as exc:
            errors.append(
                "panel reconciler: "
                f"{type(exc).__name__}: {exc}"
            )

    ready = bool(
        _RUNTIME_VIEW_REGISTERED
        or _RUNTIME_FALLBACK_LISTENER_REGISTERED
        or _RUNTIME_READY_RECONCILER_REGISTERED
    )
    _RUNTIME_REGISTRATION_ERROR = " | ".join(errors)

    if ready and not errors and _RUNTIME_VIEW_REGISTERED:
        print(
            "✅ ticket_panel_runtime ready "
            "persistent_view=True fallback_listener=True "
            f"panel_reconciler={_RUNTIME_READY_RECONCILER_REGISTERED}"
        )
    elif ready and not errors:
        print(
            "✅ ticket_panel_runtime ready "
            "persistent_view=deferred_to_ready fallback_listener=True "
            f"panel_reconciler={_RUNTIME_READY_RECONCILER_REGISTERED}"
        )
    elif ready:
        print(
            "⚠️ ticket_panel_runtime degraded but operational "
            f"persistent_view={_RUNTIME_VIEW_REGISTERED} "
            "fallback_listener="
            f"{_RUNTIME_FALLBACK_LISTENER_REGISTERED} "
            f"error={_RUNTIME_REGISTRATION_ERROR}"
        )
    else:
        message = "Public ticket panel has no registered interaction handler"
        if _RUNTIME_REGISTRATION_ERROR:
            message += f": {_RUNTIME_REGISTRATION_ERROR}"
        print(f"❌ ticket_panel_runtime unavailable: {message}")
        if strict:
            raise RuntimeError(message)

    return ready


__all__ = [
    "bind_public_ticket_panel_message",
    "install_public_ticket_panel_runtime",
    "ticket_panel_runtime_status",
]
