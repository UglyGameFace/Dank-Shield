from __future__ import annotations

"""Member roster + member detail for the dashboard (revamp Slice 7).

Until this slice the dashboard's member information was scattered:
Home deep-linked into the transitional tickets workspace's ``#members``
tab, verification reads lived on the Verification page, quarantine on
Protection, XP on Engagement. This module is the bot-side half of the
standalone Members page, following the same queue pattern as Slices
2–6:

- ``build_members_snapshot`` returns one page of the guild's REAL
  roster — the bot's member list (who is actually in the server,
  with current roles and join dates) — enriched per member with
  the stores the dashboard cannot read itself: XP / level from
  the leveling service's Postgres table (one bulk read,
  ``xp_rows_for_users``), quarantine state from the security-depth
  service (Slice 2's store), and warning counts from the ``warns``
  table. Search + filters (verified / unverified / quarantined /
  role) and pagination happen here, over the enriched rows, so the
  page the dashboard renders is the page the bot actually has.

  Roster completeness: the bot runs with
  ``chunk_guilds_at_startup=False``, so its member cache only holds
  members seen through gateway events — for The 420 Lobby that was
  exactly 1 of 220 members (the bot itself) when this slice was
  first exercised live. The snapshot therefore ensures the roster
  the same way the bot's own member sync does
  (``members_new.service._ensure_member_list``): when the guild
  isn't chunked yet, ``guild.chunk()`` loads the full list through
  the gateway (one request per 1,000 members, cached afterwards) —
  never a REST roster scrape. If the roster still comes back empty
  for a non-empty guild the snapshot reports ``roster_unavailable``
  instead of serving a phantom page, and a still-partial roster is
  flagged ``roster_partial`` with both counts attached.
- ``build_member_detail`` assembles one member's full picture from
  the SAME stores the earlier slices used — verification role state
  + the latest ID result (member_events allowlist: provider /
  result / date only, exactly like Slice 6) + the latest staff
  decision, leveling row + rank, the quarantine save (Slice 2), the
  member's warnings, and their member_events history.

Actions: the page's only write is quarantine RESTORE, which is not
implemented here at all — it reuses Slice 2's ``quarantine_restore``
bot command (``restore_quarantine_roles``), the same function the
Discord incident post's button runs. There is deliberately no
quarantine-engage, kick, ban, or timeout command in this slice: the
bot exposes no queue-callable service for them (anti-nuke's
containment is a kick-first incident response, not a staff button,
and the Discord mod panels act inside Discord), so the dashboard
does not invent new moderation powers. See the slice report.

Availability is reported per store, never faked: if the leveling
Postgres is down the rows still render with ``xp: null`` and
``xp_available: false``; if the quarantine store is down the filter
reports unavailable instead of "nobody is quarantined".
"""

import asyncio
from typing import Any, Mapping, Optional

from .guild_config import get_guild_config
from .leveling_service import (
    LevelingUnavailable,
    get_member,
    level_progress,
    rank_of,
    xp_rows_for_users,
)
from .services import security_depth_service as quarantine_store

PAGE_SIZE_MIN = 10
PAGE_SIZE_MAX = 100
ROLES_PER_ROW = 3
HISTORY_LIMIT = 25
WARNS_LIMIT = 25
QUARANTINE_LIST_LIMIT = 1000
FILTERS = ("all", "verified", "unverified", "quarantined", "role", "online")


def _presence_available(guild: Any) -> bool:
    """True when the gateway connection actually carries presence data.

    Presence only exists when the bot connected with the privileged
    GUILD_PRESENCES intent (portal toggle + build_intents). Without it
    discord.py reports every member offline, so an "online" count built
    from statuses would be a fabricated zero — callers must be able to
    tell "nobody is online" apart from "presence is not available".
    Reads the intent set off the guild's gateway state defensively so
    roster fakes without a state simply report unavailable.
    """
    state = getattr(guild, "_state", None)
    intents = getattr(state, "_intents", None)
    return bool(getattr(intents, "presences", False))


def _member_status(member: Any) -> str:
    """The member's Discord status string ('online', 'idle', 'dnd',
    'offline', ...). discord.py's Status enum stringifies to exactly
    these words; anything unrecognized collapses to 'offline'."""
    raw = _safe_str(getattr(member, "status", "offline")).lower()
    return raw if raw in {"online", "idle", "dnd", "offline", "invisible"} else "offline"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else str(default or "")
    except Exception:
        return str(default or "")


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return str(value.isoformat())
        except Exception:
            return None
    text = _safe_str(value)
    return text or None


def _member_roles(member: Any) -> list[Any]:
    """The member's roles, highest first, @everyone excluded."""
    guild = getattr(member, "guild", None)
    guild_id = int(getattr(guild, "id", 0) or 0)
    roles = []
    for role in getattr(member, "roles", None) or []:
        role_id = int(getattr(role, "id", 0) or 0)
        if role_id > 0 and role_id != guild_id:
            roles.append(role)
    roles.sort(key=lambda role: int(getattr(role, "position", 0) or 0), reverse=True)
    return roles


def _avatar_url(member: Any) -> Optional[str]:
    avatar = getattr(member, "display_avatar", None)
    url = getattr(avatar, "url", None) if avatar is not None else None
    return _safe_str(url) or None


def _member_name(member: Any) -> str:
    return (
        _safe_str(getattr(member, "display_name", ""))
        or _safe_str(getattr(member, "name", ""))
        or str(getattr(member, "id", "") or "")
    )


# ---------------------------------------------------------------------------
# Supabase-side stores (warns + member_events + verification tokens)
# ---------------------------------------------------------------------------


def _warn_counts_sync(guild_id: int) -> Optional[dict[int, int]]:
    """Warning counts per member from the ``warns`` table.

    Returns None when the store is unreachable — the snapshot then
    reports warns as unavailable instead of zero.
    """
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("warns")
            .select("user_id")
            .eq("guild_id", str(int(guild_id)))
            .limit(10000)
            .execute()
        )
    except Exception:
        return None
    counts: dict[int, int] = {}
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        user_id = _safe_int(row.get("user_id"))
        if user_id > 0:
            counts[user_id] = counts.get(user_id, 0) + 1
    return counts


def _member_warns_sync(guild_id: int, user_id: int) -> Optional[list[dict[str, Any]]]:
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("warns")
            .select("reason,created_at")
            .eq("guild_id", str(int(guild_id)))
            .eq("user_id", str(int(user_id)))
            .order("created_at", desc=True)
            .limit(WARNS_LIMIT)
            .execute()
        )
    except Exception:
        return None
    out: list[dict[str, Any]] = []
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        out.append({"reason": _safe_str(row.get("reason")), "created_at": _iso(row.get("created_at"))})
    return out


def _member_history_sync(guild_id: int, user_id: int) -> Optional[list[dict[str, Any]]]:
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("member_events")
            .select("event_type,title,created_at")
            .eq("guild_id", str(int(guild_id)))
            .eq("user_id", str(int(user_id)))
            .order("created_at", desc=True)
            .limit(HISTORY_LIMIT)
            .execute()
        )
    except Exception:
        return None
    out: list[dict[str, Any]] = []
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        out.append(
            {
                "event_type": _safe_str(row.get("event_type")),
                "title": _safe_str(row.get("title")),
                "created_at": _iso(row.get("created_at")),
            }
        )
    return out


def _member_id_result_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    """Latest ID-verification result for one member.

    Same allowlist the dashboard already displays (Slice 6): the
    provider event metadata carries provider / result / decided_at
    and nothing else — no document data exists to leak.
    """
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("member_events")
            .select("created_at,metadata")
            .eq("guild_id", str(int(guild_id)))
            .eq("user_id", str(int(user_id)))
            .eq("event_type", "provider_verification_result")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception:
        return None
    rows = getattr(res, "data", None) or []
    if not rows or not isinstance(rows[0], dict):
        return {"found": False}
    meta = rows[0].get("metadata") if isinstance(rows[0].get("metadata"), dict) else {}
    result = _safe_str(meta.get("result"))
    lower = result.lower()
    return {
        "found": True,
        "result": result or "unknown",
        "passed": True if lower == "approved" else (False if lower == "declined" else None),
        "provider": _safe_str(meta.get("provider")).lower() or None,
        "decided_at": _iso(meta.get("decided_at")) or _iso(rows[0].get("created_at")),
    }


def _member_last_decision_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("verification_tokens")
            .select("decision,decided_at")
            .eq("guild_id", str(int(guild_id)))
            .eq("requester_id", str(int(user_id)))
            .neq("decision", "PENDING")
            .order("decided_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception:
        return None
    rows = getattr(res, "data", None) or []
    if not rows or not isinstance(rows[0], dict):
        return {"found": False}
    return {
        "found": True,
        "decision": _safe_str(rows[0].get("decision")).upper() or None,
        "decided_at": _iso(rows[0].get("decided_at")),
    }


def _stored_member_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    """Last-synced guild_members row — the fallback for a member who
    has left (the live roster no longer carries them)."""
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("guild_members")
            .select("user_id,username,display_name,role_names,joined_at,in_guild")
            .eq("guild_id", str(int(guild_id)))
            .eq("user_id", str(int(user_id)))
            .limit(1)
            .execute()
        )
    except Exception:
        return None
    rows = getattr(res, "data", None) or []
    if not rows or not isinstance(rows[0], dict):
        return None
    return rows[0]


# ---------------------------------------------------------------------------
# Roster snapshot (paginated, searchable, filterable)
# ---------------------------------------------------------------------------


def _clamp_page(value: Any) -> int:
    return max(1, _safe_int(value, 1) or 1)


def _clamp_page_size(value: Any) -> int:
    size = _safe_int(value, 25) or 25
    return max(PAGE_SIZE_MIN, min(PAGE_SIZE_MAX, size))


async def _ensure_roster(guild: Any) -> list[Any]:
    """The guild's full member list, chunking first if needed.

    Mirrors ``members_new.service._ensure_member_list``: the bot
    starts with ``chunk_guilds_at_startup=False``, so without this
    the cache can hold a tiny fraction of the guild (measured live:
    1 of 220 in The 420 Lobby — the bot itself). ``guild.chunk()``
    is the gateway path the bot's own sync uses; once chunked, the
    cache serves every later snapshot with no further requests.
    """
    try:
        if not getattr(guild, "chunked", False) and hasattr(guild, "chunk"):
            try:
                await guild.chunk(cache=True)
            except Exception:
                pass
    except Exception:
        pass
    return list(getattr(guild, "members", None) or [])


async def build_members_snapshot(
    guild: Any,
    *,
    search: Any = "",
    filter: Any = "all",
    role_id: Any = None,
    page: Any = 1,
    page_size: Any = 25,
) -> dict[str, Any]:
    """One page of the guild's roster for the dashboard Members page."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    if not isinstance(config, Mapping) or getattr(config, "is_unconfigured", False):
        return {"status": "storage_unavailable"}

    verified_role_id = _safe_int(config.get("verified_role_id"))
    unverified_role_id = _safe_int(config.get("unverified_role_id"))

    roster = await _ensure_roster(guild)
    member_count = _safe_int(getattr(guild, "member_count", None), len(roster))
    if not roster and member_count > 0:
        # The cache has nobody but Discord says the guild has members:
        # serving an empty roster here would be a lie of omission.
        return {"status": "roster_unavailable", "member_count": member_count}

    try:
        quarantine_rows = await asyncio.to_thread(
            quarantine_store.list_quarantine_sync, guild_id, limit=QUARANTINE_LIST_LIMIT
        )
        quarantine_available = True
    except quarantine_store.QuarantineUnavailable:
        quarantine_rows = []
        quarantine_available = False
    warn_counts = await asyncio.to_thread(_warn_counts_sync, guild_id)
    quarantined = {int(row["user_id"]): row for row in quarantine_rows or []}

    # XP for the whole roster in ONE bulk read (the leaderboard's
    # 25-row cap cannot serve a roster). Failure marks XP
    # unavailable; the roster itself still renders.
    xp_by_user: dict[int, int] = {}
    xp_available = True
    try:
        xp_by_user = await xp_rows_for_users(guild_id, [int(getattr(m, "id", 0) or 0) for m in roster])
    except LevelingUnavailable:
        xp_available = False

    presence_available = _presence_available(guild)

    rows: list[dict[str, Any]] = []
    verified_count = 0
    unverified_count = 0
    quarantined_count = 0
    online_count = 0
    for member in roster:
        user_id = int(getattr(member, "id", 0) or 0)
        if user_id <= 0:
            continue
        roles = _member_roles(member)
        role_ids = [int(getattr(role, "id", 0) or 0) for role in roles]
        verified = bool(verified_role_id and verified_role_id in role_ids)
        if verified:
            verified_count += 1
        if unverified_role_id and unverified_role_id in role_ids:
            unverified_count += 1
        held = user_id in quarantined
        if held:
            quarantined_count += 1
        status = _member_status(member)
        # Invisible members report as offline — that is what Discord
        # shows everyone, the bot included. Only count a member as
        # online when presence data actually exists.
        if presence_available and status != "offline":
            online_count += 1
        xp = xp_by_user.get(user_id) if xp_available else None
        level = level_progress(int(xp))[0] if xp is not None else None
        rows.append(
            {
                "user_id": str(user_id),
                "name": _member_name(member),
                "username": _safe_str(getattr(member, "name", "")) or None,
                "is_bot": bool(getattr(member, "bot", False)),
                "avatar_url": _avatar_url(member),
                "roles": [
                    {"id": str(int(getattr(role, "id", 0) or 0)), "name": _safe_str(getattr(role, "name", ""))}
                    for role in roles[:ROLES_PER_ROW]
                ],
                "role_count": len(roles),
                "role_ids": [str(r) for r in role_ids],
                "verified": verified,
                "has_unverified_role": bool(unverified_role_id and unverified_role_id in role_ids),
                "quarantined": held,
                "status": status,
                "xp": xp,
                "level": level,
                "warns": (warn_counts.get(user_id, 0) if warn_counts is not None else None),
                "joined_at": _iso(getattr(member, "joined_at", None)),
                "_xp_sort": xp if xp is not None else -1,
                "_joined_sort": _iso(getattr(member, "joined_at", None)) or "",
            }
        )

    counts = {
        "total": len(rows),
        "verified": verified_count,
        # Unverified means holding the guild's Unverified role — NOT
        # "everyone without the verified role" (that swept in bots,
        # staff and long-time members who hold neither role; measured
        # live in The 420 Lobby: 49 by the old arithmetic vs 17 actual
        # role holders in Discord).
        "unverified": unverified_count,
        "quarantined": quarantined_count,
        # Online is a real count only when presence data exists; null
        # (not 0) when it does not, so the dashboard can say
        # "unavailable" instead of inventing an empty server.
        "online": online_count if presence_available else None,
    }

    # -- filter + search over the enriched rows.
    active_filter = _safe_str(filter).lower() or "all"
    if active_filter not in FILTERS:
        active_filter = "all"
    wanted_role = _safe_int(role_id)
    query = _safe_str(search).lower()

    def _matches(row: Mapping[str, Any]) -> bool:
        if active_filter == "verified" and not row["verified"]:
            return False
        if active_filter == "unverified" and not row["has_unverified_role"]:
            return False
        if active_filter == "quarantined" and not row["quarantined"]:
            return False
        if active_filter == "online" and not (presence_available and row["status"] != "offline"):
            return False
        if active_filter == "role" and wanted_role > 0 and str(wanted_role) not in row["role_ids"]:
            return False
        if query:
            haystack = " ".join(
                part
                for part in (
                    _safe_str(row.get("name")).lower(),
                    _safe_str(row.get("username")).lower(),
                    _safe_str(row.get("user_id")),
                )
                if part
            )
            if query not in haystack:
                return False
        return True

    filtered = [row for row in rows if _matches(row)]
    # Mockup order: highest level first; ties by earliest join.
    filtered.sort(key=lambda row: (-int(row["_xp_sort"]), row["_joined_sort"], _safe_str(row.get("name")).lower()))

    total_filtered = len(filtered)
    size = _clamp_page_size(page_size)
    current_page = _clamp_page(page)
    page_count = max(1, (total_filtered + size - 1) // size)
    if current_page > page_count:
        current_page = page_count
    start = (current_page - 1) * size
    page_rows = []
    for row in filtered[start : start + size]:
        page_rows.append({key: value for key, value in row.items() if not key.startswith("_")})

    guild_roles = []
    for role in sorted(
        (r for r in (getattr(guild, "roles", None) or []) if int(getattr(r, "id", 0) or 0) != guild_id),
        key=lambda r: int(getattr(r, "position", 0) or 0),
        reverse=True,
    )[:250]:
        guild_roles.append({"id": str(int(getattr(role, "id", 0) or 0)), "name": _safe_str(getattr(role, "name", ""))})

    return {
        "status": "ok",
        "member_count": member_count,
        "roster_count": len(rows),
        "roster_partial": bool(member_count and len(rows) < member_count),
        "counts": counts,
        "presence_available": presence_available,
        "xp_available": xp_available,
        "quarantine_available": quarantine_available,
        "warns_available": warn_counts is not None,
        "filter": active_filter,
        "role_id": str(wanted_role) if wanted_role > 0 else None,
        "search": _safe_str(search),
        "page": current_page,
        "page_size": size,
        "page_count": page_count,
        "total_filtered": total_filtered,
        "roles": guild_roles,
        "members": page_rows,
    }


# ---------------------------------------------------------------------------
# Member detail
# ---------------------------------------------------------------------------


async def build_member_detail(guild: Any, user_id: Any) -> dict[str, Any]:
    """One member's full picture, from the slices' own stores."""
    guild_id = int(guild.id)
    target_id = _safe_int(user_id)
    if target_id <= 0:
        return {"status": "invalid", "detail": "missing user_id"}

    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    if not isinstance(config, Mapping) or getattr(config, "is_unconfigured", False):
        return {"status": "storage_unavailable"}
    verified_role_id = _safe_int(config.get("verified_role_id"))
    unverified_role_id = _safe_int(config.get("unverified_role_id"))

    member = guild.get_member(target_id) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(target_id)
        except Exception:
            member = None

    stored = None
    if member is None:
        stored = await asyncio.to_thread(_stored_member_sync, guild_id, target_id)
        if stored is None:
            return {"status": "member_not_found", "user_id": str(target_id)}

    if member is not None:
        roles = _member_roles(member)
        role_ids = [int(getattr(role, "id", 0) or 0) for role in roles]
        member_block = {
            "user_id": str(target_id),
            "name": _member_name(member),
            "username": _safe_str(getattr(member, "name", "")) or None,
            "is_bot": bool(getattr(member, "bot", False)),
            "avatar_url": _avatar_url(member),
            "in_guild": True,
            "joined_at": _iso(getattr(member, "joined_at", None)),
            "account_created_at": _iso(getattr(member, "created_at", None)),
            "roles": [
                {"id": str(int(getattr(role, "id", 0) or 0)), "name": _safe_str(getattr(role, "name", ""))}
                for role in roles
            ],
        }
        has_verified = bool(verified_role_id and verified_role_id in role_ids)
        has_unverified = bool(unverified_role_id and unverified_role_id in role_ids)
    else:
        stored_names = stored.get("role_names") if isinstance(stored, dict) else None
        member_block = {
            "user_id": str(target_id),
            "name": _safe_str((stored or {}).get("display_name")) or _safe_str((stored or {}).get("username")) or str(target_id),
            "username": _safe_str((stored or {}).get("username")) or None,
            "is_bot": False,
            "avatar_url": None,
            "in_guild": bool((stored or {}).get("in_guild")),
            "joined_at": _iso((stored or {}).get("joined_at")),
            "account_created_at": None,
            "roles": [
                {"id": None, "name": _safe_str(name)}
                for name in (stored_names if isinstance(stored_names, list) else [])
                if _safe_str(name)
            ],
        }
        has_verified = False
        has_unverified = False

    id_result, last_decision, warns, history = await asyncio.gather(
        asyncio.to_thread(_member_id_result_sync, guild_id, target_id),
        asyncio.to_thread(_member_last_decision_sync, guild_id, target_id),
        asyncio.to_thread(_member_warns_sync, guild_id, target_id),
        asyncio.to_thread(_member_history_sync, guild_id, target_id),
    )
    verification_available = id_result is not None or last_decision is not None

    leveling_block: Optional[dict[str, Any]] = None
    leveling_available = True
    try:
        xp_row = await get_member(guild_id, target_id)
        if xp_row is not None:
            member_rank = await rank_of(guild_id, target_id)
            xp = int(xp_row.get("xp") or 0)
            level, into, needed = level_progress(xp)
            leveling_block = {
                "xp": xp,
                "level": level,
                "into_level": into,
                "next_level_xp": needed,
                "progress_pct": int(round(100 * into / needed)) if needed else 100,
                "rank": member_rank,
                "opted_out": bool(xp_row.get("opted_out")),
            }
    except LevelingUnavailable:
        leveling_available = False

    quarantine_block: dict[str, Any] = {"held": False}
    quarantine_available = True
    try:
        saves = await asyncio.to_thread(
            quarantine_store.list_quarantine_sync, guild_id, limit=QUARANTINE_LIST_LIMIT
        )
        for save in saves or []:
            if int(save.get("user_id") or 0) == target_id:
                saved_roles = []
                for saved_id in save.get("role_ids") or []:
                    role = guild.get_role(int(saved_id)) if hasattr(guild, "get_role") else None
                    saved_roles.append(
                        {
                            "id": str(int(saved_id)),
                            "name": _safe_str(getattr(role, "name", "")) or None,
                        }
                    )
                quarantine_block = {
                    "held": True,
                    "reason": _safe_str(save.get("reason")),
                    "held_at": _iso(save.get("created_at")),
                    "saved_roles": saved_roles,
                }
                break
    except quarantine_store.QuarantineUnavailable:
        quarantine_available = False
        quarantine_block = {"held": False}

    return {
        "status": "ok",
        "member": member_block,
        "verification": {
            "available": verification_available,
            "has_verified_role": has_verified,
            "has_unverified_role": has_unverified,
            "id_result": id_result if (id_result and id_result.get("found")) else None,
            "last_decision": last_decision if (last_decision and last_decision.get("found")) else None,
        },
        "leveling": leveling_block,
        "leveling_available": leveling_available,
        "quarantine": quarantine_block,
        "quarantine_available": quarantine_available,
        "warns": warns,
        "warns_available": warns is not None,
        "history": history,
        "history_available": history is not None,
    }


__all__ = [
    "FILTERS",
    "build_member_detail",
    "build_members_snapshot",
]
