from __future__ import annotations

import asyncio
import os
import traceback
from typing import Any

import discord
from discord.ext import commands as ext_commands

from .globals import bot, DISCORD_TOKEN, GUILD_ID, get_supabase, claim_startup_flag

# ============================================================
# IMPORT ORDER MATTERS
# ------------------------------------------------------------
# commands.py defines a no-op @bot.event on_ready
# events.py defines real runtime event behavior for:
# - VC sweeper
# - stale verification reconciliation
#
# commands MUST load BEFORE events so events owns the final
# core runtime behavior.
# ============================================================

# Normalize compatibility globals before importing modules
# that rely on them.
try:
    from . import globals as _g  # type: ignore

    if not hasattr(_g, "SUPABASE_ENABLED"):
        _g.SUPABASE_ENABLED = bool(get_supabase())
    if not hasattr(_g, "VC_SESSIONS_TABLE"):
        _g.VC_SESSIONS_TABLE = "vc_verify_sessions"
    if not hasattr(_g, "VC_VERIFY_ACCESS_MINUTES"):
        _g.VC_VERIFY_ACCESS_MINUTES = 30
    if not hasattr(_g, "TICKET_LAST_ACTIVITY"):
        _g.TICKET_LAST_ACTIVITY = {}
except Exception:
    pass

# ============================================================
# CORE MODULES / OWNERS
# ============================================================
from . import tickets  # noqa: F401
from . import vc_verify  # noqa: F401
from . import modlog  # noqa: F401
from . import verify_ui  # noqa: F401
from . import transcripts  # noqa: F401
from . import timers  # noqa: F401
from . import commands  # noqa: F401
from . import events  # noqa: F401

# Thin ticket listener bridge
try:
    from . import ticket_events  # noqa: F401
except Exception as e:
    ticket_events = None  # type: ignore
    print("⚠️ ticket_events import failed:", repr(e))

# ============================================================
# SUPPORTING SERVICES
# ============================================================
from .members_new import service as _members_service  # noqa: F401
from .members_new.activity_tracker import (
    install_activity_tracker as _install_activity_tracker,
    persisted_last_heartbeat_at as _persisted_last_heartbeat_at,
)
from .interaction_guard import (
    install_component_interaction_runtime as _install_component_interaction_runtime,
)
from .startup_recovery_coordinator import startup_recovery_slot
from .tickets_new import service as _tickets_service  # noqa: F401
from .tickets_new import transcript_service as _transcript_service  # noqa: F401
from .tickets_new import panel as _tickets_panel  # noqa: F401
from .tickets_new import sync_service as _tickets_sync_service  # noqa: F401
from .verification_new import service as _verification_service  # noqa: F401
from .verification_new import voice_verify as _voice_verify_service  # noqa: F401
from .verification_new.basic_verify import (
    install_basic_verify_runtime as _install_basic_verify_runtime,
)

# Native Basic Verify persistence. Register the fixed persistent view and a
# delayed on_interaction safety listener before Discord login. discord.py gets
# the persistent view first chance to acknowledge; the listener only takes over
# if the click is still unanswered after the short grace window.
try:
    _install_basic_verify_runtime(bot, strict=True)
except Exception as e:
    print(
        "❌ critical Basic Verify runtime install failed:",
        repr(e),
    )
    raise

# Production-wide component lifecycle safety. The runtime never replays stale
# business actions. It proves whether discord.py has an owner for each private
# component, self-recovers orphaned private menus to a fresh Control Center, and
# records components that still miss the acknowledgement window.
try:
    if not _install_component_interaction_runtime(bot):
        raise RuntimeError("shared component lifecycle runtime did not register")
except Exception as e:
    print(
        "❌ critical component_runtime install failed:",
        repr(e),
    )
    raise


# Native authoritative member activity tracking. This is an explicit runtime
# service, not a startup monkey patch.
try:
    _install_activity_tracker(bot)
except Exception as e:
    print(
        "❌ authoritative activity tracker install failed:",
        repr(e),
    )

try:
    from .members_new.sync_service import (
        run_departed_reconciliation_for_guild as _run_departed_reconciliation_for_guild,
        run_full_member_sync_for_guild as _run_full_member_sync_for_guild,
    )
except Exception:
    _run_departed_reconciliation_for_guild = None  # type: ignore
    _run_full_member_sync_for_guild = None  # type: ignore

try:
    from .tickets_new.sync_service import (
        sync_active_ticket_channels_for_guild as _sync_active_ticket_channels_for_guild,
    )
except Exception:
    _sync_active_ticket_channels_for_guild = None  # type: ignore

# ============================================================
# API SERVERS
# ============================================================
from .api_new.server import start_api
from .share_router_public_server import media_server_ready, start_share_router_public_server

try:
    from .bot_actions_api import start_bot_actions_server
except Exception:
    start_bot_actions_server = None

# ============================================================
# WORKERS
# ============================================================
from .workers.bot_command_worker import start_worker
from .workers.metrics_sync_worker import start_metrics_worker
from .workers.ticket_automation_worker import start_ticket_automation_worker


# Native public startup scope marker. Runtime fallback guards can detect this and
# avoid monkey-patching app.py's on_ready listener once the native path is active.
_NATIVE_PUBLIC_STARTUP_SCOPE = True

_STARTED_LEGACY_ACTIONS_API = False
_STARTED_NEW_ACTIONS_API = False
_STARTED_SHARE_PUBLIC_SERVER = False
_STARTED_WORKERS = False
_DID_SLASH_MAINTENANCE = False
_DID_GLOBAL_COMMAND_CLEANUP = False
_DID_KICK_TIMER_RESUME = False
_DID_DEPARTED_RECONCILE = False
_DID_TICKET_SYNC = False
_DID_TICKET_EVENTS_SETUP = False
_DID_PERMISSION_SELF_CHECK = False

_STARTUP_BACKGROUND_TASK: asyncio.Task | None = None
_SKIPPED_UNCONFIGURED_STARTUP_GUILDS: set[int] = set()

# Foreign prefix commands owned by other bots in the same server.
_IGNORED_FOREIGN_PREFIX_COMMANDS = {
    "ask",
}



def _dank_disable_runtime_command_prune() -> bool:
    return _env_true("DANK_DISABLE_RUNTIME_COMMAND_PRUNE", True)

def _dank_allow_dangerous_global_clear() -> bool:
    return _env_true("DANK_DANGEROUS_CLEAR_ALL_GLOBAL_COMMANDS_ON_BOOT", False)

def _env_true(name: str, default: bool = False) -> bool:
    try:
        raw = os.getenv(name, "")
        if not raw:
            return bool(default)
        return str(raw).strip().lower() in {"1", "true", "yes", "y", "on"}
    except Exception:
        return bool(default)


def _env_str(name: str, default: str = "") -> str:
    try:
        raw = os.getenv(name)
        if raw is None:
            return default
        text = str(raw).strip()
        return text if text else default
    except Exception:
        return default


def _env_int(name: str, default: int = 0) -> int:
    try:
        raw = _env_str(name, "")
        return int(raw) if raw else int(default)
    except Exception:
        return int(default)


def _public_scope_enabled() -> bool:
    profile = _env_str("DANK_COMMAND_PROFILE", "public").lower()
    deployment = _env_str("DANK_DEPLOYMENT_MODE", "").lower()
    if not deployment:
        if _env_true("DANK_PRODUCTION_MODE", False):
            deployment = "production"
        elif _env_true("DANK_PUBLIC_MODE", False):
            deployment = "public"
        else:
            deployment = "development"
    return profile in {"public", "minimal"} or deployment in {"public", "prod", "production"}


def _unique_guilds(guilds: list[Any]) -> list[discord.Guild]:
    out: list[discord.Guild] = []
    seen: set[int] = set()
    for guild in guilds:
        try:
            gid = int(getattr(guild, "id", 0) or 0)
            if gid <= 0 or gid in seen:
                continue
            seen.add(gid)
            out.append(guild)
        except Exception:
            continue
    return sorted(out, key=lambda g: int(getattr(g, "id", 0) or 0))


def _track_background_task(task: asyncio.Task, *, label: str = "") -> None:
    try:
        def _done_callback(t: asyncio.Task) -> None:
            try:
                exc = t.exception()
                if exc is not None:
                    if label:
                        print(f"⚠️ Background task failed [{label}]:", repr(exc))
                    else:
                        print("⚠️ Background task failed:", repr(exc))
            except asyncio.CancelledError:
                if label:
                    print(f"ℹ️ Background task cancelled [{label}]")
            except Exception:
                pass

        task.add_done_callback(_done_callback)
    except Exception:
        pass


def _setup_ticket_events_once() -> None:
    global _DID_TICKET_EVENTS_SETUP

    if _DID_TICKET_EVENTS_SETUP:
        return

    _DID_TICKET_EVENTS_SETUP = True

    if ticket_events is None:
        print("⚠️ ticket_events unavailable; listener registration skipped.")
        return

    try:
        if hasattr(ticket_events, "setup"):
            ticket_events.setup(bot)
            print("✅ ticket_events.setup(bot) registered.")
        else:
            print("⚠️ ticket_events.setup not found; listener registration skipped.")
    except Exception as e:
        print("❌ ticket_events.setup(bot) failed:", repr(e))


async def _configured_runtime_guild_ids(
    guild_ids: list[int],
) -> set[int] | None:
    """Resolve configured public guilds in bounded Supabase batches."""

    clean_ids = sorted(
        {
            int(guild_id)
            for guild_id in guild_ids
            if int(guild_id) > 0
        }
    )
    if not clean_ids:
        return set()

    sb = get_supabase()
    if sb is None:
        return None

    table_name = _env_str(
        "DANK_GUILD_CONFIG_TABLE",
        "guild_configs",
    ) or "guild_configs"
    batch_size = max(
        25,
        min(
            500,
            _env_int("DANK_STARTUP_CONFIG_BATCH_SIZE", 200),
        ),
    )

    def _read() -> set[int]:
        configured: set[int] = set()
        for start in range(0, len(clean_ids), batch_size):
            batch = clean_ids[start : start + batch_size]
            response = (
                sb.table(table_name)
                .select("guild_id")
                .in_("guild_id", [str(guild_id) for guild_id in batch])
                .execute()
            )
            for row in list(getattr(response, "data", None) or []):
                if not isinstance(row, dict):
                    continue
                try:
                    guild_id = int(str(row.get("guild_id") or "0"))
                except Exception:
                    guild_id = 0
                if guild_id > 0:
                    configured.add(guild_id)
        return configured

    try:
        return await asyncio.to_thread(_read)
    except Exception as exc:
        print(
            "⚠️ Public startup bulk guild-config scope failed; "
            f"falling back to per-guild cache reads: {exc!r}"
        )
        return None


async def _guild_config_source(guild_id: int, *, refresh: bool = False) -> str:
    try:
        from .guild_config import get_guild_config

        cfg = await asyncio.wait_for(get_guild_config(int(guild_id), refresh=refresh), timeout=4.0)
        return str(getattr(cfg, "source", "") or "")
    except Exception as e:
        print(f"⚠️ Runtime guild config source check failed guild={guild_id}: {repr(e)}")
        return ""


async def _resolve_env_guild() -> discord.Guild | None:
    try:
        guild_id_int = int(str(GUILD_ID or "0") or 0)
    except Exception:
        guild_id_int = 0

    if not guild_id_int:
        return None

    guild = bot.get_guild(guild_id_int)
    if guild is not None:
        return guild

    try:
        await bot.fetch_guild(guild_id_int)
        guild = bot.get_guild(guild_id_int)
        if guild is not None:
            return guild

        print(
            "⚠️ fetch_guild succeeded but guild is still not in cache; "
            "startup tasks that require a cached Guild object will be skipped."
        )
        return None
    except Exception as e:
        print("⚠️ Could not resolve env guild:", repr(e))
        return None


async def _resolve_runtime_guilds() -> list[discord.Guild]:
    """
    Resolve startup-maintenance scope.

    Public/production mode is intentionally config-first: only guilds with a
    saved Supabase guild_configs row are eligible for startup maintenance. This
    prevents one beta env GUILD_ID from leaking ticket/member maintenance into
    another server after public invite.
    """
    if _public_scope_enabled():
        guilds = _unique_guilds(list(getattr(bot, "guilds", []) or []))
        configured: list[discord.Guild] = []
        configured_ids = await _configured_runtime_guild_ids(
            [int(guild.id) for guild in guilds]
        )

        if configured_ids is not None:
            configured = [
                guild
                for guild in guilds
                if int(guild.id) in configured_ids
            ]
            skipped_ids = [
                int(guild.id)
                for guild in guilds
                if int(guild.id) not in configured_ids
            ]
            if skipped_ids:
                _SKIPPED_UNCONFIGURED_STARTUP_GUILDS.update(skipped_ids)
                print(
                    "🌐 Public startup scope skipped unconfigured guilds "
                    f"count={len(skipped_ids)} sample={skipped_ids[:8]}"
                )
        else:
            skipped_ids: list[int] = []
            for index, guild in enumerate(guilds):
                gid = int(getattr(guild, "id", 0) or 0)
                source = await _guild_config_source(gid, refresh=False)
                if source.startswith("supabase:"):
                    configured.append(guild)
                else:
                    skipped_ids.append(gid)
                    _SKIPPED_UNCONFIGURED_STARTUP_GUILDS.add(gid)

                if (index + 1) % 25 == 0:
                    try:
                        await asyncio.sleep(0)
                    except Exception:
                        pass

            if skipped_ids:
                print(
                    "🌐 Public startup scope fallback skipped unconfigured guilds "
                    f"count={len(skipped_ids)} sample={skipped_ids[:8]}"
                )

        if not configured:
            print("⚠️ Public startup scope found no configured guilds for startup maintenance.")
        return configured

    env_guild = await _resolve_env_guild()
    return [env_guild] if env_guild is not None else []


async def _resolve_runtime_guild() -> discord.Guild | None:
    guilds = await _resolve_runtime_guilds()
    return guilds[0] if guilds else None


def _role_check_line(
    *,
    role_obj: discord.Role | None,
    bot_top_role: discord.Role | None,
    label: str,
) -> tuple[str, bool]:
    try:
        if role_obj is None:
            return (f"{label}: MISSING", False)

        if bot_top_role is None:
            return (f"{label}: UNKNOWN (bot top role missing)", False)

        ok = int(bot_top_role.position) > int(role_obj.position)
        if ok:
            return (f"{label}: OK ({role_obj.name})", True)

        return (
            f"{label}: FAIL ({role_obj.name} is at/above bot top role {bot_top_role.name})",
            False,
        )
    except Exception as e:
        return (f"{label}: ERROR ({repr(e)})", False)


def _perm_check_line(
    *,
    perms: discord.Permissions,
    perm_name: str,
    label: str,
) -> tuple[str, bool]:
    try:
        ok = bool(getattr(perms, perm_name, False))
        return (f"{label}: {'OK' if ok else 'MISSING'}", ok)
    except Exception as e:
        return (f"{label}: ERROR ({repr(e)})", False)


async def _run_permission_self_check_once() -> None:
    global _DID_PERMISSION_SELF_CHECK

    if _DID_PERMISSION_SELF_CHECK:
        return

    if _public_scope_enabled():
        _DID_PERMISSION_SELF_CHECK = True
        print("ℹ️ Legacy env startup permission self-check skipped in public scope; per-guild runtime check owns setup health.")
        return

    if not claim_startup_flag("permission_self_check"):
        _DID_PERMISSION_SELF_CHECK = True
        print("ℹ️ Startup permission self-check already claimed elsewhere; skipping here.")
        return

    _DID_PERMISSION_SELF_CHECK = True

    guild = await _resolve_env_guild()
    if guild is None:
        print("⚠️ Permission self-check skipped: guild could not be resolved.")
        return

    try:
        me = guild.me
        if me is None and getattr(bot, "user", None):
            try:
                me = await guild.fetch_member(bot.user.id)  # type: ignore[arg-type]
            except Exception:
                me = None

        if me is None:
            print("⚠️ Permission self-check skipped: bot member could not be resolved.")
            return

        perms = me.guild_permissions
        bot_top_role = getattr(me, "top_role", None)

        try:
            from .globals import (
                UNVERIFIED_ROLE_ID,
                VERIFIED_ROLE_ID,
                RESIDENT_ROLE_ID,
                STAFF_ROLE_ID,
                MODLOG_CHANNEL_ID,
            )
        except Exception:
            UNVERIFIED_ROLE_ID = 0  # type: ignore[assignment]
            VERIFIED_ROLE_ID = 0  # type: ignore[assignment]
            RESIDENT_ROLE_ID = 0  # type: ignore[assignment]
            STAFF_ROLE_ID = 0  # type: ignore[assignment]
            MODLOG_CHANNEL_ID = 0  # type: ignore[assignment]

        required_perm_lines: list[tuple[str, bool]] = [
            _perm_check_line(perms=perms, perm_name="view_audit_log", label="View Audit Log"),
            _perm_check_line(perms=perms, perm_name="manage_roles", label="Manage Roles"),
            _perm_check_line(perms=perms, perm_name="kick_members", label="Kick Members"),
            _perm_check_line(perms=perms, perm_name="ban_members", label="Ban Members"),
            _perm_check_line(perms=perms, perm_name="moderate_members", label="Moderate Members"),
            _perm_check_line(perms=perms, perm_name="manage_channels", label="Manage Channels"),
            _perm_check_line(perms=perms, perm_name="send_messages", label="Send Messages"),
            _perm_check_line(perms=perms, perm_name="read_message_history", label="Read Message History"),
            _perm_check_line(perms=perms, perm_name="attach_files", label="Attach Files"),
        ]

        hierarchy_lines: list[tuple[str, bool]] = [
            _role_check_line(
                role_obj=guild.get_role(int(UNVERIFIED_ROLE_ID or 0)) if int(UNVERIFIED_ROLE_ID or 0) > 0 else None,
                bot_top_role=bot_top_role,
                label="Hierarchy > Unverified",
            ),
            _role_check_line(
                role_obj=guild.get_role(int(VERIFIED_ROLE_ID or 0)) if int(VERIFIED_ROLE_ID or 0) > 0 else None,
                bot_top_role=bot_top_role,
                label="Hierarchy > Verified",
            ),
            _role_check_line(
                role_obj=guild.get_role(int(RESIDENT_ROLE_ID or 0)) if int(RESIDENT_ROLE_ID or 0) > 0 else None,
                bot_top_role=bot_top_role,
                label="Hierarchy > Resident",
            ),
            _role_check_line(
                role_obj=guild.get_role(int(STAFF_ROLE_ID or 0)) if int(STAFF_ROLE_ID or 0) > 0 else None,
                bot_top_role=bot_top_role,
                label="Hierarchy > Staff",
            ),
        ]

        modlog_channel_line = "Modlog Channel: UNKNOWN"
        modlog_channel_ok = False
        try:
            modlog_channel = None
            if int(MODLOG_CHANNEL_ID or 0) > 0:
                modlog_channel = guild.get_channel(int(MODLOG_CHANNEL_ID))
                if modlog_channel is None:
                    try:
                        modlog_channel = await guild.fetch_channel(int(MODLOG_CHANNEL_ID))
                    except Exception:
                        modlog_channel = None

            if isinstance(modlog_channel, discord.TextChannel):
                ch_perms = modlog_channel.permissions_for(me)
                modlog_channel_ok = bool(
                    ch_perms.view_channel
                    and ch_perms.send_messages
                    and ch_perms.embed_links
                    and ch_perms.read_message_history
                )
                if modlog_channel_ok:
                    modlog_channel_line = f"Modlog Channel: OK (#{modlog_channel.name})"
                else:
                    modlog_channel_line = (
                        f"Modlog Channel: FAIL (#{modlog_channel.name} missing one of: "
                        f"View Channel / Send Messages / Embed Links / Read Message History)"
                    )
            else:
                modlog_channel_line = "Modlog Channel: MISSING OR NOT TEXT CHANNEL"
        except Exception as e:
            modlog_channel_line = f"Modlog Channel: ERROR ({repr(e)})"
            modlog_channel_ok = False

        all_lines = [line for line, _ in required_perm_lines] + [line for line, _ in hierarchy_lines] + [modlog_channel_line]
        all_ok = all(ok for _, ok in required_perm_lines) and all(ok for _, ok in hierarchy_lines) and modlog_channel_ok

        print("🔎 Startup permission self-check:")
        for line in all_lines:
            print(f"   - {line}")

        embed = discord.Embed(
            title="🩺 Bot Permission / Hierarchy Self-Check",
            color=discord.Color.green() if all_ok else discord.Color.red(),
            timestamp=discord.utils.utcnow(),
            description=(
                "Startup self-check for moderation attribution, role actions, and logging."
                if all_ok
                else "One or more startup checks failed. Staff action attribution or moderation flows may be unreliable."
            ),
        )

        try:
            embed.add_field(
                name="Bot",
                value=(
                    f"{me.mention}\n"
                    f"Top role: `{getattr(bot_top_role, 'name', 'Unknown')}` "
                    f"(`{getattr(bot_top_role, 'id', '0')}`)"
                ),
                inline=False,
            )
        except Exception:
            pass

        embed.add_field(
            name="Required Permissions",
            value="\n".join([line for line, _ in required_perm_lines])[:1024],
            inline=False,
        )
        embed.add_field(
            name="Role Hierarchy",
            value="\n".join([line for line, _ in hierarchy_lines])[:1024],
            inline=False,
        )
        embed.add_field(
            name="Logging Channel",
            value=modlog_channel_line[:1024],
            inline=False,
        )

        if not all_ok:
            missing_items = [line for line, ok in required_perm_lines if not ok]
            bad_hierarchy = [line for line, ok in hierarchy_lines if not ok]
            notes = missing_items + bad_hierarchy
            if not modlog_channel_ok:
                notes.append(modlog_channel_line)
            embed.add_field(
                name="What Needs Fixing",
                value="\n".join(notes)[:1024] if notes else "Unknown startup check failure.",
                inline=False,
            )

        try:
            ch = modlog._get_modlog_channel(guild)
            if ch is not None:
                await ch.send(embed=embed)
        except Exception as e:
            print("⚠️ Failed posting startup permission self-check to modlog:", repr(e))

    except Exception as e:
        print("⚠️ Permission self-check failed:", repr(e))
        try:
            traceback.print_exc()
        except Exception:
            pass


async def _maybe_resume_kick_timers_once() -> None:
    global _DID_KICK_TIMER_RESUME

    if _DID_KICK_TIMER_RESUME:
        return

    _DID_KICK_TIMER_RESUME = True

    try:
        if hasattr(commands, "kick_timer_resume_all"):
            await commands.kick_timer_resume_all()
            print("✅ Resumed persisted kick timers.")
        else:
            print("ℹ️ commands.kick_timer_resume_all not found; skipping kick timer resume.")
    except Exception as e:
        print("⚠️ Kick timer resume failed:", repr(e))


async def _maybe_run_departed_reconcile_once() -> None:
    global _DID_DEPARTED_RECONCILE

    if _DID_DEPARTED_RECONCILE:
        return

    _DID_DEPARTED_RECONCILE = True

    if _run_departed_reconciliation_for_guild is None:
        print("⚠️ Departed reconcile helper unavailable; skipping.")
        return

    guilds = await _resolve_runtime_guilds()
    if not guilds:
        print("⚠️ Skipping departed reconcile: no configured guilds resolved.")
        return

    for index, guild in enumerate(guilds):
        try:
            gid = int(guild.id)
            checkpoint = await _persisted_last_heartbeat_at(gid)
            if checkpoint is None:
                print(
                    "ℹ️ Departed reconciliation skipped "
                    f"guild={gid} reason=no_durable_restart_checkpoint"
                )
                continue

            print(f"🧹 Running departed-member reconciliation guild={gid}...")
            async with startup_recovery_slot(gid, "member_departure_reconcile"):
                summary_departed = await _run_departed_reconciliation_for_guild(guild)
            print("✅ Departed reconciliation complete:", summary_departed)
        except Exception as e:
            print(f"❌ Departed reconcile failed guild={getattr(guild, 'id', 'unknown')}:", repr(e))

        if index + 1 < len(guilds):
            try:
                await asyncio.sleep(0.25)
            except Exception:
                pass


async def _bootstrap_new_guild_members(guild: discord.Guild) -> None:
    """Populate member truth once when Dank Shield is newly added to a guild."""

    if _run_full_member_sync_for_guild is None:
        return

    gid = int(getattr(guild, "id", 0) or 0)
    if gid <= 0:
        return

    try:
        await asyncio.sleep(5.0)
        invite_baseline_ok = False
        async with startup_recovery_slot(gid, "member_initial_bootstrap"):
            summary = await _run_full_member_sync_for_guild(guild)
            try:
                from .members_new.join_context_service import warm_invite_cache_for_guild

                invite_baseline_ok = bool(
                    await warm_invite_cache_for_guild(guild)
                )
            except Exception:
                invite_baseline_ok = False
        print(
            "✅ New-guild member bootstrap complete "
            f"guild={gid} active={int(summary.get('active_members_synced') or 0)} "
            f"marked_departed={int(summary.get('marked_departed') or 0)} "
            f"errors={int(summary.get('errors') or 0)} "
            f"invite_baseline={'ready' if invite_baseline_ok else 'lazy'}"
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(
            "⚠️ New-guild member bootstrap failed "
            f"guild={gid} error={type(exc).__name__}: {str(exc)[:250]}"
        )


async def _schedule_new_guild_member_bootstrap(guild: discord.Guild) -> None:
    try:
        task = asyncio.create_task(
            _bootstrap_new_guild_members(guild),
            name=f"member_initial_bootstrap_{int(guild.id)}",
        )
        _track_background_task(
            task,
            label=f"member_initial_bootstrap:{int(guild.id)}",
        )
    except Exception as exc:
        print(
            "⚠️ Failed scheduling new-guild member bootstrap "
            f"guild={getattr(guild, 'id', 0)} error={exc!r}"
        )


async def _maybe_run_ticket_sync_once() -> None:
    global _DID_TICKET_SYNC

    if _DID_TICKET_SYNC:
        return

    _DID_TICKET_SYNC = True

    if not _env_true("DANK_STARTUP_TICKET_BACKFILL", default=False):
        print(
            "ℹ️ Startup ticket sync/backfill disabled; "
            "set DANK_STARTUP_TICKET_BACKFILL=true only for explicit repair runs."
        )
        return

    if _sync_active_ticket_channels_for_guild is None:
        print("⚠️ Ticket sync helper unavailable; skipping startup ticket sync.")
        return

    guilds = await _resolve_runtime_guilds()
    if not guilds:
        print("⚠️ Skipping startup ticket sync: no configured guilds resolved.")
        return

    for guild in guilds:
        try:
            print(f"🎫 Running startup ticket sync/backfill guild={guild.id}...")
            summary = await _sync_active_ticket_channels_for_guild(
                guild,
                source="startup_ticket_sync",
                include_closed_visible_channels=True,
                dry_run=False,
            )
            print("✅ Startup ticket sync complete:", summary)
        except Exception as e:
            print(f"❌ Startup ticket sync failed guild={getattr(guild, 'id', 'unknown')}:", repr(e))


async def _sync_beta_guild_commands_if_requested(guild_id_int: int) -> None:
    if guild_id_int <= 0:
        return
    if not _env_true("DANK_SYNC_BETA_GUILD_COMMANDS", True):
        return

    guild_obj = discord.Object(id=int(guild_id_int))
    try:
        bot.tree.copy_global_to(guild=guild_obj)
        print(f"🌐 Public startup scope copied global commands to beta guild tree guild={guild_id_int}")
    except Exception as e:
        print(f"⚠️ Public startup scope copy_global_to beta guild failed guild={guild_id_int}:", repr(e))

    try:
        synced_guild = await bot.tree.sync(guild=guild_obj)
        print(
            "🌐 Public startup scope beta guild slash sync complete "
            f"guild={guild_id_int} commands={len(synced_guild)}"
        )
    except Exception as e:
        print(f"⚠️ Public startup scope beta guild slash sync failed guild={guild_id_int}:", repr(e))


async def _run_slash_maintenance_once() -> None:
    global _DID_SLASH_MAINTENANCE
    global _DID_GLOBAL_COMMAND_CLEANUP

    if _DID_SLASH_MAINTENANCE:
        return

    _DID_SLASH_MAINTENANCE = True

    try:
        try:
            print("🧩 local global commands:", [c.name for c in bot.tree.get_commands()])
        except Exception:
            pass

        public_scope = _public_scope_enabled()
        guild_id_int = _env_int("GUILD_ID", 0)

        if public_scope:
            if _env_true("CLEAR_GLOBAL_COMMANDS_ON_BOOT", default=False) and not _DID_GLOBAL_COMMAND_CLEANUP:
                _DID_GLOBAL_COMMAND_CLEANUP = True
                try:
                    (
                        bot.tree.clear_commands(guild=None)
                        if _dank_allow_dangerous_global_clear()
                        else print("🧭 Dank Shield skipped global command clear; stable command surface active")
                    )
                    await bot.tree.sync()
                    print("🧹 Cleared old global Discord application commands.")
                except Exception as e:
                    print("⚠️ Global command cleanup failed:", repr(e))

            synced_global = await bot.tree.sync()
            print(f"🌐 Public startup scope global slash sync complete commands={len(synced_global)} mode=public")
            await _sync_beta_guild_commands_if_requested(guild_id_int)
            return

        if guild_id_int:
            guild_obj = discord.Object(id=guild_id_int)

            try:
                bot.tree.copy_global_to(guild=guild_obj)
                print("✅ Copied global commands to guild tree.")
            except Exception as e:
                print("⚠️ copy_global_to failed:", repr(e))

            if _env_true("CLEAR_GLOBAL_COMMANDS_ON_BOOT", default=False) and not _DID_GLOBAL_COMMAND_CLEANUP:
                _DID_GLOBAL_COMMAND_CLEANUP = True
                try:
                    (
                        bot.tree.clear_commands(guild=None)
                        if _dank_allow_dangerous_global_clear()
                        else print("🧭 Dank Shield skipped global command clear; stable command surface active")
                    )
                    await bot.tree.sync()
                    print("🧹 Cleared old global Discord application commands.")
                except Exception as e:
                    print("⚠️ Global command cleanup failed:", repr(e))

            synced_guild = await bot.tree.sync(guild=guild_obj)
            print(
                f"✅ Guild slash sync complete: {len(synced_guild)} "
                f"command(s) for guild {guild_id_int}."
            )

            try:
                guild_commands = bot.tree.get_commands(guild=guild_obj)
                print("🧩 local guild commands:", [c.name for c in guild_commands])
            except Exception:
                pass
        else:
            synced_global = await bot.tree.sync()
            print(f"✅ Global slash sync complete: {len(synced_global)} command(s).")

    except Exception as e:
        print("❌ Slash maintenance failed:", repr(e))


async def _start_legacy_actions_api_once() -> None:
    global _STARTED_LEGACY_ACTIONS_API

    if _STARTED_LEGACY_ACTIONS_API:
        return

    if not claim_startup_flag("legacy_actions_api"):
        _STARTED_LEGACY_ACTIONS_API = True
        print("ℹ️ Legacy Bot Actions API startup already claimed elsewhere; skipping here.")
        return

    _STARTED_LEGACY_ACTIONS_API = True

    if start_bot_actions_server is None:
        print("⚠️ Legacy Bot Actions API unavailable")
        return

    try:
        legacy_started = await start_bot_actions_server(bot)
        if legacy_started:
            print("🌐 Legacy Bot Actions API started")
        else:
            print("🧯 Legacy Bot Actions API skipped; secured structured API is the active path")
    except Exception as e:
        print("⚠️ Legacy API failed:", repr(e))


async def _start_new_api_once() -> None:
    global _STARTED_NEW_ACTIONS_API

    if _STARTED_NEW_ACTIONS_API:
        return

    if not claim_startup_flag("structured_bot_api"):
        _STARTED_NEW_ACTIONS_API = True
        print("ℹ️ New Bot API startup already claimed elsewhere; skipping here.")
        return

    _STARTED_NEW_ACTIONS_API = True

    try:
        await start_api(bot)
        print("🌐 New Bot API started")
    except Exception as e:
        print("❌ New API failed:", repr(e))


async def _start_private_voice_bridge_once() -> None:
    """Start only the narrow, independently authenticated Discloud VLAN probe."""
    if not _env_true("DANK_VOICE_BRIDGE_ENABLED"):
        return
    if not claim_startup_flag("voice_companion_bridge"):
        return
    try:
        from .voice_companion_bridge import start_private_voice_bridge

        await start_private_voice_bridge()
        print("🔐 Voice companion private status bridge listening on VLAN port 8097")
    except Exception as exc:
        # A diagnostic bridge failure never authorizes or changes voice capture.
        print(f"⚠️ Voice companion private bridge unavailable: {type(exc).__name__}")


async def _start_share_public_server_once() -> None:
    global _STARTED_SHARE_PUBLIC_SERVER

    if _STARTED_SHARE_PUBLIC_SERVER:
        return

    # setup_hook starts the public listener before Discord gateway readiness so
    # Discloud's TYPE=site proxy always has an origin. Keep this on_ready path as
    # an idempotent fallback if the early attempt failed.
    if media_server_ready():
        _STARTED_SHARE_PUBLIC_SERVER = True
        claim_startup_flag("share_router_public_server")
        print("🔗 Share Router public server already ready from pre-gateway setup")
        return

    if not claim_startup_flag("share_router_public_server"):
        _STARTED_SHARE_PUBLIC_SERVER = True
        print("ℹ️ Share Router public server startup already claimed elsewhere; skipping here.")
        return

    _STARTED_SHARE_PUBLIC_SERVER = True

    try:
        started = await start_share_router_public_server()
        if started:
            print("🔗 Share Router public server started")
        else:
            print("ℹ️ Share Router public server is not configured for public playback")
    except Exception as e:
        print("❌ Share Router public server failed:", repr(e))


async def _start_workers_once() -> None:
    global _STARTED_WORKERS

    if _STARTED_WORKERS:
        return

    if not claim_startup_flag("background_workers"):
        _STARTED_WORKERS = True
        print("ℹ️ Background worker startup already claimed elsewhere; skipping here.")
        return

    _STARTED_WORKERS = True

    try:
        worker_task = start_worker()
        if worker_task is not None:
            print("🤖 Bot command worker startup requested")
        else:
            print("ℹ️ Bot command worker was not started")
    except Exception as e:
        print("⚠️ Worker start failed:", repr(e))

    try:
        metrics_task = start_metrics_worker()
        if metrics_task is not None:
            print("📡 Metrics sync worker startup requested")
        else:
            print("ℹ️ Metrics sync worker was not started")
    except Exception as e:
        print("⚠️ Metrics worker failed:", repr(e))

    try:
        automation_task = start_ticket_automation_worker()
        if automation_task is not None:
            print("🤖 Ticket automation worker startup requested")
        else:
            print("ℹ️ Ticket automation worker was not started")
    except Exception as e:
        print("⚠️ Ticket automation worker failed:", repr(e))

    try:
        from .trusted_advert_cleanup import start_trusted_advert_worker
        task = start_trusted_advert_worker(bot)
        if task is not None:
            print("🧹 Opt-in trusted advert expiry worker started")
    except Exception as e:
        print("⚠️ Trusted advert worker failed:", type(e).__name__)

    try:
        from .trusted_advert_bulk import start_bulk_worker
        task = start_bulk_worker(bot)
        if task is not None:
            print("🫥 Opt-in trusted embed bulk worker started")
    except Exception as e:
        print("⚠️ Trusted embed bulk worker failed:", type(e).__name__)

    try:
        from .community_lfg_public_panel import start_public_board_worker
        task = start_public_board_worker(bot)
        if task is not None:
            print("🎮 Persistent public LFG panel worker started")
    except Exception as exc:
        print("⚠️ Public LFG panel worker unavailable:", type(exc).__name__)

    try:
        from .community_lfg_now import start_lfg_now_worker
        task = start_lfg_now_worker(bot)
        if task is not None:
            print("🟢 LFG Now lease worker started (4-hour role expiry)")
    except Exception as exc:
        print("⚠️ LFG Now lease worker unavailable:", type(exc).__name__)

    try:
        from .community_prison import start_prison_worker
        task = start_prison_worker(bot)
        if task is not None:
            print("🔒 Prison reconcile worker started (record-driven segregation)")
    except Exception as exc:
        print("⚠️ Prison worker unavailable:", type(exc).__name__)

    try:
        from .community_lfg_atlas_publisher import start_atlas_publisher
        task = start_atlas_publisher(bot)
        if task is not None:
            print("🌍 Host-consent LFG Atlas posting/removal worker started")
    except Exception as exc:
        print("⚠️ Atlas posting worker unavailable:", type(exc).__name__)

    try:
        from .verification_reminders import start_unverified_reminder_worker

        start_unverified_reminder_worker(bot)
        print("🔔 Opt-in verification reminder worker started")
    except Exception as e:
        print("⚠️ Verification reminder worker failed:", repr(e))

    try:
        from .birthday_runtime import start_birthday_worker
        start_birthday_worker(bot)
        print("🎂 Native opt-in birthday worker started (indexed due queue)")
    except Exception as e:
        print("⚠️ Birthday worker could not start:", type(e).__name__)

    try:
        from .social_alerts_runtime import start_social_alerts_worker
        start_social_alerts_worker(bot)
        print("📣 Social / stream alerts worker started (per-feed poll, ~10 min)")
    except Exception as e:
        print("⚠️ Social alerts worker could not start:", type(e).__name__)

    try:
        from .analytics_runtime import start_analytics_worker
        start_analytics_worker(bot)
        print("📊 Historical analytics worker started (dirty-guild rollup, ~5 min)")
    except Exception as e:
        print("⚠️ Analytics worker could not start:", type(e).__name__)

    try:
        from .voice_activity_runtime import start_voice_activity_worker
        start_voice_activity_worker(bot)
        print("🎙️ Voice activity worker started (voice minutes + voice XP sweep, 60s)")
    except Exception as e:
        print("⚠️ Voice activity worker could not start:", type(e).__name__)

    try:
        from .server_backup_schedule_runtime import start_backup_schedule_worker
        start_backup_schedule_worker(bot)
        print("🗂️ Automatic backup worker started (schedule check, hourly)")
    except Exception as e:
        print("⚠️ Automatic backup worker could not start:", type(e).__name__)

    try:
        from .security_depth_runtime import start_security_depth_worker
        start_security_depth_worker(bot)
        print("🚨 Security depth worker started (panic auto-lift, raid expiry, quarantine buttons, 60s)")
    except Exception as e:
        print("⚠️ Security depth worker could not start:", type(e).__name__)

    try:
        from .giveaway_runtime import start_giveaway_worker
        start_giveaway_worker(bot)
        print("🎉 Giveaway worker started (timed draws + startup reconcile, 30s)")
    except Exception as e:
        print("⚠️ Giveaway worker could not start:", type(e).__name__)

    try:
        from .temp_voice_runtime import start_temp_voice_worker
        start_temp_voice_worker(bot)
        print("🔊 Temp voice worker started (startup reconcile of leftover channels, 60s)")
    except Exception as e:
        print("⚠️ Temp voice worker could not start:", type(e).__name__)

    try:
        from .vc_callouts_runtime import start_vc_callouts_worker
        start_vc_callouts_worker(bot)
        print("📣 VC callouts worker started (dead-VC + alone-in-VC nudges, 60s)")
    except Exception as e:
        print("⚠️ VC callouts worker could not start:", type(e).__name__)

    try:
        from .somewhere_420_runtime import start_somewhere_420_worker
        start_somewhere_420_worker(bot)
        print("🌍 Opt-in 4:20 delivery worker started (indexed due queue)")
    except Exception as e:
        print("⚠️ 4:20 delivery worker failed:", type(e).__name__)

    try:
        from .action_member_setup_worker import start_member_setup_automatic_worker
        task = start_member_setup_automatic_worker(bot)
        if task is not None:
            print("📋 Member Setup reminder worker started (guild switch default off)")
    except Exception as e:
        print("⚠️ Member Setup reminder worker failed:", type(e).__name__)

    try:
        from .embed_studio_schedule_runtime import start_embed_studio_schedule_worker
        task = start_embed_studio_schedule_worker(bot)
        if task is not None:
            print("🗓️ Opt-in Embed Studio scheduled sender started (indexed due claims)")
    except Exception as e:
        print("⚠️ Embed Studio scheduled sender failed:", type(e).__name__)

    try:
        from .embed_studio_live_runtime import start_embed_studio_live_worker
        task = start_embed_studio_live_worker(bot)
        if task is not None:
            print("🔄 Opt-in Studio hourly Live Text worker started (shard-owned)")
    except Exception as e:
        print("⚠️ Studio Live Text worker failed:", type(e).__name__)


async def _startup_background_runner() -> None:
    try:
        await asyncio.sleep(5.0)

        try:
            await _maybe_run_departed_reconcile_once()
        except Exception as e:
            print("⚠️ Background departed reconcile failed:", repr(e))

        try:
            await asyncio.sleep(2.0)
        except Exception:
            pass

        try:
            await _maybe_run_ticket_sync_once()
        except Exception as e:
            print("⚠️ Background ticket sync failed:", repr(e))

    except asyncio.CancelledError:
        return
    except Exception as e:
        print("⚠️ Startup background runner failed:", repr(e))


def _ensure_startup_background_runner() -> None:
    global _STARTUP_BACKGROUND_TASK

    try:
        if _STARTUP_BACKGROUND_TASK and not _STARTUP_BACKGROUND_TASK.done():
            return
    except Exception:
        pass

    try:
        task = asyncio.create_task(_startup_background_runner(), name="startup_background_runner")
        _STARTUP_BACKGROUND_TASK = task
        _track_background_task(task, label="startup_background_runner")
        print("🧩 Startup background runner scheduled.")
    except Exception as e:
        print("⚠️ Failed to schedule startup background runner:", repr(e))


def _should_ignore_foreign_prefix_command(
    ctx: ext_commands.Context,
    error: BaseException,
) -> bool:
    try:
        if not isinstance(error, ext_commands.CommandNotFound):
            return False

        msg = getattr(ctx, "message", None)
        if msg is None:
            return False

        if getattr(msg.author, "bot", False):
            return True

        content = str(getattr(msg, "content", "") or "").strip()
        lowered = content.lower()

        invoked = str(getattr(ctx, "invoked_with", "") or "").strip().lower()
        prefix = str(getattr(ctx, "prefix", "") or "")

        if prefix == "!" and invoked in _IGNORED_FOREIGN_PREFIX_COMMANDS:
            return True

        for name in _IGNORED_FOREIGN_PREFIX_COMMANDS:
            trigger = f"!{name}"
            if lowered == trigger or lowered.startswith(trigger + " "):
                return True

        return False
    except Exception:
        return False


# Register ticket event listeners once at import/startup time.
_setup_ticket_events_once()


@bot.listen("on_ready")
async def on_ready() -> None:
    try:
        if _public_scope_enabled():
            print(f"🌐 Public startup maintenance ready: {bot.user}")
        else:
            print(f"🤖 Bot ready: {bot.user}")

        await _run_slash_maintenance_once()
        await _maybe_resume_kick_timers_once()
        await _start_legacy_actions_api_once()
        await _start_new_api_once()
        await _start_private_voice_bridge_once()
        await _start_share_public_server_once()
        await _start_workers_once()
        await _run_permission_self_check_once()

        # Heavy work stays in the background.
        _ensure_startup_background_runner()

    except Exception as e:
        print("❌ app.py on_ready listener failed:", repr(e))
        try:
            traceback.print_exc()
        except Exception:
            pass


@bot.listen("on_guild_join")
async def on_guild_join_member_bootstrap(guild: discord.Guild) -> None:
    await _schedule_new_guild_member_bootstrap(guild)


@bot.event
async def on_command_error(ctx: ext_commands.Context, error: Exception) -> None:
    """
    Silence foreign prefix-command noise from other bots in the same server.
    """
    try:
        base_error = getattr(error, "original", error)

        if _should_ignore_foreign_prefix_command(ctx, base_error):
            return

        if isinstance(base_error, ext_commands.CommandNotFound):
            try:
                raw = str(getattr(getattr(ctx, "message", None), "content", "") or "").strip()
                if raw:
                    print(f"ℹ️ Ignored unknown prefix command: {raw}")
            except Exception:
                pass
            return

        try:
            if ctx.command and hasattr(ctx.command, "on_error"):
                return
        except Exception:
            pass

        try:
            cog = getattr(ctx.command, "cog", None) if getattr(ctx, "command", None) else None
            if cog is not None:
                cog_handler_name = f"{cog.__class__.__name__}_error"
                if hasattr(cog, cog_handler_name):
                    return
        except Exception:
            pass

        print("⚠️ Prefix command error:", repr(base_error))
        try:
            traceback.print_exception(type(base_error), base_error, base_error.__traceback__)
        except Exception:
            pass

    except Exception as e:
        print("⚠️ on_command_error handler failed:", repr(e))


def _dank_login_backoff_state_file() -> str:
    import os as _os
    return _os.getenv("DANK_LOGIN_BACKOFF_STATE_FILE", ".dank_login_backoff_until")

def _dank_login_429_backoff_seconds() -> int:
    import os as _os
    raw = _os.getenv("DANK_LOGIN_429_BACKOFF_SECONDS", "1800")
    try:
        return max(300, int(raw))
    except Exception:
        return 1800

def _dank_is_login_rate_limited(exc: BaseException) -> bool:
    status = getattr(getattr(exc, "response", None), "status", None)
    raw = str(exc).lower()
    return status == 429 or "429" in raw or "too many requests" in raw or "global rate" in raw

def _dank_sleep_if_login_backoff_active() -> None:
    import os as _os
    import time as _time

    path = _dank_login_backoff_state_file()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            until = float((fh.read() or "0").strip())
    except Exception:
        return

    remaining = int(until - _time.time())
    if remaining > 0:
        print(f"🧯 Dank Shield login backoff active; sleeping {remaining}s before Discord login")
        _time.sleep(remaining)

def _dank_record_login_rate_limit_and_sleep(exc: BaseException) -> None:
    import time as _time

    seconds = _dank_login_429_backoff_seconds()
    until = _time.time() + seconds

    try:
        with open(_dank_login_backoff_state_file(), "w", encoding="utf-8") as fh:
            fh.write(str(until))
    except Exception:
        pass

    print(f"🧯 Dank Shield hit Discord login 429; sleeping {seconds}s before allowing restart")
    print(f"🧯 Discord said: {exc!r}")
    _time.sleep(seconds)


def run() -> None:
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing.")
    _dank_sleep_if_login_backoff_active()
    try:
        bot.run(DISCORD_TOKEN)
    except discord.HTTPException as exc:
        if _dank_is_login_rate_limited(exc):
            _dank_record_login_rate_limit_and_sleep(exc)
            return
        raise
if __name__ == "__main__":
    run()
