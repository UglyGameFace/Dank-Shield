from __future__ import annotations

"""Self-service "LFG Now" role with a hard 4-hour expiry.

Members toggle the role from the persistent public LFG board. The grant is
leased in the CAS-backed guild config (the same store the public LFG panel
uses — no new tables): the lease is written BEFORE the role is assigned, so a
bot restart can always recover and remove the role, mirroring the birthday
role-lease pattern in ``birthday_service``/``birthday_runtime``.

Reconciliation rules, applied by one bounded worker:
- lease expired and member still has the role -> remove the role, clear lease
- lease present but member no longer has the role -> clear the lease
  (a manual/staff removal cancels the pending expiry; nothing is re-granted)
- member left the guild -> clear the lease

The role is resolved from the guild config key ``community_lfg_now_v1``
(``role_id``), falling back to an exact-name match on "LFG Now" so a guild
only has to create the role. A configured/discovered role must be safely
manageable by the bot and carry no moderation permissions.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import discord

from .guild_config import compare_and_swap_guild_config_key, get_guild_config

SETTINGS_KEY = "community_lfg_now_v1"
LEASES_KEY = "community_lfg_now_leases_v1"
ROLE_NAME = "LFG Now"
LEASE_DURATION = timedelta(hours=4)
MAX_LEASES_PER_GUILD = 500
TICK_SECONDS = 30
SWEEP_SECONDS = 60
MAX_GUILDS_PER_TICK = 4
_MAX_ATTEMPTS = 3
_TASK: asyncio.Task | None = None
_CURSOR = 0

_DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "manage_messages", "ban_members", "kick_members", "moderate_members",
    "mention_everyone", "manage_webhooks", "view_audit_log",
)


class LFGNowError(RuntimeError):
    pass


def _id(value: Any) -> int:
    try:
        raw = str(value or "").strip()
        return int(raw) if raw.isdecimal() and 0 < len(raw) <= 20 and int(raw) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def _is_unavailable(cfg: Any) -> bool:
    return isinstance(cfg, Mapping) and str(cfg.get("source", "")).startswith("unavailable:")


def parse_settings(cfg: Any) -> dict[str, Any]:
    """Return {"enabled": bool, "role_id": int} from a guild config mapping."""
    row = cfg.get(SETTINGS_KEY) if isinstance(cfg, Mapping) else None
    if not isinstance(row, Mapping):
        return {"enabled": True, "role_id": 0}
    enabled = row.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "no", "off"}
    return {"enabled": bool(enabled), "role_id": _id(row.get("role_id"))}


def parse_leases(cfg: Any) -> dict[int, dict[str, Any]]:
    """Return {user_id: {"role_id": int, "expires_at": datetime}}; bad rows drop."""
    row = cfg.get(LEASES_KEY) if isinstance(cfg, Mapping) else None
    raw = row.get("leases") if isinstance(row, Mapping) else None
    leases: dict[int, dict[str, Any]] = {}
    if not isinstance(raw, Mapping):
        return leases
    for user_key, entry in raw.items():
        user_id = _id(user_key)
        if not user_id or not isinstance(entry, Mapping):
            continue
        expires = _parse_time(entry.get("expires_at"))
        role_id = _id(entry.get("role_id"))
        if expires is None or not role_id:
            continue
        leases[user_id] = {"role_id": role_id, "expires_at": expires}
    return leases


def _leases_payload(leases: Mapping[int, Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "leases": {
            str(user_id): {
                "role_id": str(entry["role_id"]),
                "expires_at": entry["expires_at"].isoformat(),
            }
            for user_id, entry in sorted(leases.items())
        }
    }


def lease_expiry(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)) + LEASE_DURATION


def due_user_ids(leases: Mapping[int, Mapping[str, Any]], now: datetime) -> list[int]:
    return [uid for uid, entry in leases.items() if entry["expires_at"] <= now]


def role_is_manageable(guild: Any, role: Any) -> bool:
    """Bot can safely grant/remove this role and it grants no staff powers."""
    me = getattr(guild, "me", None)
    if me is None or not isinstance(role, discord.Role):
        return False
    if role.managed or role.is_default():
        return False
    permissions = role.permissions
    if any(getattr(permissions, name, False) for name in _DANGEROUS_PERMISSIONS):
        return False
    try:
        if not (me.guild_permissions.manage_roles or me.guild_permissions.administrator):
            return False
        return bool(role < me.top_role)
    except Exception:
        return False


def resolve_role(guild: Any, cfg: Any) -> discord.Role | None:
    """Configured role_id wins; otherwise an exact "LFG Now" name match."""
    settings = parse_settings(cfg)
    if settings["role_id"]:
        role = guild.get_role(settings["role_id"])
        return role if isinstance(role, discord.Role) else None
    for role in getattr(guild, "roles", []) or []:
        if isinstance(role, discord.Role) and role.name.strip().casefold() == ROLE_NAME.casefold():
            return role
    return None


async def _mutate_leases(guild_id: int, mutate) -> dict[int, dict[str, Any]]:
    """CAS loop: read leases, apply ``mutate`` (may raise LFGNowError), write."""
    for _ in range(_MAX_ATTEMPTS):
        cfg = await get_guild_config(guild_id, refresh=True)
        if _is_unavailable(cfg):
            raise LFGNowError("Server settings are unavailable. Try again shortly.")
        current = cfg.get(LEASES_KEY) if isinstance(cfg, Mapping) else None
        leases = parse_leases(cfg)
        updated = mutate(dict(leases))
        if updated is None or updated == leases:
            return leases
        if len(updated) > MAX_LEASES_PER_GUILD:
            raise LFGNowError("Too many active LFG Now leases in this server.")
        won, _ = await compare_and_swap_guild_config_key(
            guild_id, LEASES_KEY, expected=current,
            value=_leases_payload(updated) if updated else None,
            source="community_lfg_now_leases",
        )
        if won:
            return updated
    raise LFGNowError("LFG Now settings changed repeatedly. Try again shortly.")


async def _save_lease(guild_id: int, user_id: int, role_id: int, expires_at: datetime) -> None:
    def apply(leases):
        leases[user_id] = {"role_id": role_id, "expires_at": expires_at}
        return leases
    await _mutate_leases(guild_id, apply)


async def _clear_lease(guild_id: int, user_id: int) -> None:
    def apply(leases):
        leases.pop(user_id, None)
        return leases
    await _mutate_leases(guild_id, apply)


async def grant_lfg_now(guild: Any, member: Any, *, now: datetime | None = None) -> datetime:
    """Grant the LFG Now role for 4 hours. Lease is stored before assignment."""
    cfg = await get_guild_config(int(guild.id))
    if _is_unavailable(cfg):
        raise LFGNowError("Server settings are unavailable. Try again shortly.")
    if not parse_settings(cfg)["enabled"]:
        raise LFGNowError("LFG Now is turned off in this server.")
    role = resolve_role(guild, cfg)
    if role is None:
        raise LFGNowError("No “LFG Now” role is set up in this server yet.")
    if not role_is_manageable(guild, role):
        raise LFGNowError("The LFG Now role can't be managed by the bot here. Staff need to check its position and permissions.")
    expires = lease_expiry(now)
    # Store expiry before assignment so a restart can always remove it.
    await _save_lease(int(guild.id), int(member.id), int(role.id), expires)
    if role not in member.roles:
        try:
            await member.add_roles(role, reason="LFG Now: self-service, expires in 4 hours")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await _clear_lease(int(guild.id), int(member.id))
            raise LFGNowError("Discord refused the role grant. Try again shortly.") from exc
    return expires


async def revoke_lfg_now(guild: Any, member: Any) -> bool:
    """Member/staff-initiated removal: drop the role (if held) and the lease."""
    cfg = await get_guild_config(int(guild.id))
    leases = parse_leases(cfg)
    entry = leases.get(int(member.id))
    role = guild.get_role(entry["role_id"]) if entry else resolve_role(guild, cfg)
    removed = False
    if isinstance(role, discord.Role) and role in member.roles and role_is_manageable(guild, role):
        try:
            await member.remove_roles(role, reason="LFG Now: turned off by member/staff")
            removed = True
        except (discord.Forbidden, discord.HTTPException):
            pass
    if entry:
        await _clear_lease(int(guild.id), int(member.id))
    return removed or bool(entry)


async def member_lease(guild_id: int, user_id: int) -> dict[str, Any] | None:
    cfg = await get_guild_config(guild_id)
    if _is_unavailable(cfg):
        return None
    return parse_leases(cfg).get(int(user_id))


async def reconcile_guild(bot: Any, guild: Any, *, now: datetime | None = None) -> dict[str, int]:
    """One reconciliation pass for a guild. Returns outcome counts."""
    counts = {"expired_removed": 0, "stale_cleared": 0, "held": 0}
    cfg = await get_guild_config(int(guild.id))
    if _is_unavailable(cfg):
        return counts
    leases = parse_leases(cfg)
    if not leases:
        return counts
    instant = now or datetime.now(timezone.utc)
    for user_id, entry in leases.items():
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                await _clear_lease(int(guild.id), user_id)
                counts["stale_cleared"] += 1
                continue
            except (discord.Forbidden, discord.HTTPException):
                counts["held"] += 1
                continue
        role = guild.get_role(entry["role_id"])
        if not isinstance(role, discord.Role) or role not in member.roles:
            # Manual removal (or role deleted) cancels the pending expiry.
            await _clear_lease(int(guild.id), user_id)
            counts["stale_cleared"] += 1
            continue
        if entry["expires_at"] > instant:
            continue
        if not role_is_manageable(guild, role):
            counts["held"] += 1
            print(f"[lfg-now] expiry held by role hierarchy guild={guild.id} user={user_id}")
            continue
        try:
            await member.remove_roles(role, reason="LFG Now: 4-hour lease expired")
        except (discord.Forbidden, discord.HTTPException):
            counts["held"] += 1
            continue
        await _clear_lease(int(guild.id), user_id)
        counts["expired_removed"] += 1
    return counts


async def _worker(bot: Any) -> None:
    global _CURSOR
    await bot.wait_until_ready()
    print("🟢 LFG Now lease worker started (4-hour expiry, restart-safe leases)")
    last_sweep: dict[int, float] = {}
    import time as _time
    while not bot.is_closed():
        try:
            guilds = list(getattr(bot, "guilds", []) or [])
            if guilds:
                selected = []
                for offset in range(min(MAX_GUILDS_PER_TICK, len(guilds))):
                    selected.append(guilds[(_CURSOR + offset) % len(guilds)])
                _CURSOR = (_CURSOR + len(selected)) % len(guilds)
                for guild in selected:
                    gid = int(guild.id)
                    now_mono = _time.monotonic()
                    if now_mono - last_sweep.get(gid, 0.0) < SWEEP_SECONDS:
                        continue
                    last_sweep[gid] = now_mono
                    try:
                        await reconcile_guild(bot, guild)
                    except Exception as exc:
                        print(f"⚠️ lfg_now guild={gid} err={type(exc).__name__}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ lfg_now sweep err={type(exc).__name__}")
        await asyncio.sleep(TICK_SECONDS)


def start_lfg_now_worker(bot: Any) -> asyncio.Task:
    global _TASK
    if _TASK is None or _TASK.done():
        _TASK = asyncio.create_task(_worker(bot), name="community_lfg_now_leases")
    return _TASK
