from __future__ import annotations

"""Native per-guild AntiNuke protection for Dank Shield."""

import asyncio
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Deque, Mapping, Optional

import discord

from .globals import bot, get_supabase
from .guild_config import _merge_row_settings, get_guild_config, upsert_guild_config
from .modlog import _post_modlog


ANTINUKE_DEFAULTS: dict[str, Any] = {
    "antinuke_enabled": False,
    "antinuke_mode": "contain",
    "antinuke_window_seconds": 15,
    "antinuke_channel_delete_threshold": 2,
    "antinuke_role_delete_threshold": 2,
    "antinuke_ban_threshold": 3,
    "antinuke_kick_threshold": 3,
    "antinuke_webhook_create_threshold": 2,
    "antinuke_protect_role_escalation": True,
    "antinuke_trusted_user_ids": [],
    "antinuke_trusted_role_ids": [],
    "antinuke_trusted_bot_ids": [],
}

# The six threshold fields a preset controls, in ANTINUKE_DEFAULTS order.
ANTINUKE_PRESET_KEYS: tuple[str, ...] = (
    "antinuke_window_seconds",
    "antinuke_channel_delete_threshold",
    "antinuke_role_delete_threshold",
    "antinuke_ban_threshold",
    "antinuke_kick_threshold",
    "antinuke_webhook_create_threshold",
)

# Presets only set the thresholds above, which govern trusted/delegated
# actors. Untrusted actors are always first-strike (threshold 1) in the
# engine, under every preset. There is deliberately no stored preset key:
# the current preset is derived from the saved thresholds, so the flat
# threshold keys stay the single source of truth.
ANTINUKE_PRESETS: dict[str, dict[str, int]] = {
    "Balanced": {
        "antinuke_window_seconds": 15,
        "antinuke_channel_delete_threshold": 2,
        "antinuke_role_delete_threshold": 2,
        "antinuke_ban_threshold": 3,
        "antinuke_kick_threshold": 3,
        "antinuke_webhook_create_threshold": 2,
    },
    "Relaxed": {
        "antinuke_window_seconds": 30,
        "antinuke_channel_delete_threshold": 5,
        "antinuke_role_delete_threshold": 5,
        "antinuke_ban_threshold": 10,
        "antinuke_kick_threshold": 10,
        "antinuke_webhook_create_threshold": 5,
    },
    "Strict": {
        "antinuke_window_seconds": 15,
        "antinuke_channel_delete_threshold": 2,
        "antinuke_role_delete_threshold": 2,
        "antinuke_ban_threshold": 2,
        "antinuke_kick_threshold": 2,
        "antinuke_webhook_create_threshold": 2,
    },
}

DANGEROUS_PERMISSION_NAMES: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "ban_members",
    "kick_members",
    "manage_webhooks",
    "moderate_members",
)

_DESTRUCTIVE_THRESHOLD_KEYS: tuple[str, ...] = (
    "antinuke_channel_delete_threshold",
    "antinuke_role_delete_threshold",
    "antinuke_ban_threshold",
    "antinuke_kick_threshold",
    "antinuke_webhook_create_threshold",
)

_ACTION_WINDOWS: dict[tuple[int, int, str], Deque[float]] = defaultdict(deque)
_TRIGGER_COOLDOWNS: dict[tuple[int, int, str], float] = {}
_SEEN_AUDIT_ENTRY_IDS: dict[int, float] = {}
_AUDIT_CLAIM_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
_CONTAINMENT_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}

_TRIGGER_COOLDOWN_SECONDS = 30.0
_AUDIT_ENTRY_MAX_AGE_SECONDS = 30.0
_AUDIT_DEDUPE_TTL_SECONDS = 90.0
_AUDIT_SEARCH_LIMIT = 50
_AUDIT_LOOKUP_RETRIES = 4

_AGGREGATE_ACTION_KEY = "__destructive__"
_SLOW_BURN_ACTION_KEY = "__delegated_long_horizon__"
_SLOW_BURN_ACTIONS = frozenset(
    {
        "channel_create",
        "channel_update",
        "channel_delete",
        "role_create",
        "role_update",
        "role_delete",
        "member_role_remove",
        "member_timeout",
        "ban",
        "kick",
        "member_prune",
        "webhook_create",
        "webhook_update",
        "webhook_delete",
    }
)
_SLOW_BURN_WINDOW_SECONDS = 600
_DELEGATED_SLOW_BURN_CEILING = 8
_CONTAINMENT_COOLDOWN_KEY = "__containment__"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "n", "off", "disabled"}:
        return False
    return bool(default)


def _safe_id_list(value: Any, *, limit: int = 100) -> list[int]:
    if isinstance(value, (list, tuple, set)):
        source = list(value)
    elif value is None:
        source = []
    else:
        source = [value]

    out: list[int] = []
    seen: set[int] = set()
    for raw in source:
        candidate = _safe_int(raw, 0)
        if candidate <= 0 or candidate in seen:
            continue
        seen.add(candidate)
        out.append(candidate)
        if len(out) >= limit:
            break
    return out


def _cfg_value(cfg: Any, key: str, default: Any = None) -> Any:
    try:
        if hasattr(cfg, "get"):
            value = cfg.get(key)
            if value is not None:
                return value
    except Exception:
        pass
    try:
        value = getattr(cfg, key, None)
        if value is not None:
            return value
    except Exception:
        pass
    return default


def normalize_antinuke_settings(cfg: Any) -> dict[str, Any]:
    defaults = dict(ANTINUKE_DEFAULTS)
    mode = str(
        _cfg_value(cfg, "antinuke_mode", defaults["antinuke_mode"]) or "contain"
    ).strip().lower()
    if mode not in {"alert", "contain"}:
        mode = "contain"

    return {
        "antinuke_enabled": _safe_bool(
            _cfg_value(cfg, "antinuke_enabled", defaults["antinuke_enabled"]),
            bool(defaults["antinuke_enabled"]),
        ),
        "antinuke_mode": mode,
        "antinuke_window_seconds": max(
            5,
            min(
                120,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_window_seconds",
                        defaults["antinuke_window_seconds"],
                    ),
                    defaults["antinuke_window_seconds"],
                ),
            ),
        ),
        "antinuke_channel_delete_threshold": max(
            2,
            min(
                25,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_channel_delete_threshold",
                        defaults["antinuke_channel_delete_threshold"],
                    ),
                    defaults["antinuke_channel_delete_threshold"],
                ),
            ),
        ),
        "antinuke_role_delete_threshold": max(
            2,
            min(
                25,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_role_delete_threshold",
                        defaults["antinuke_role_delete_threshold"],
                    ),
                    defaults["antinuke_role_delete_threshold"],
                ),
            ),
        ),
        "antinuke_ban_threshold": max(
            2,
            min(
                50,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_ban_threshold",
                        defaults["antinuke_ban_threshold"],
                    ),
                    defaults["antinuke_ban_threshold"],
                ),
            ),
        ),
        "antinuke_kick_threshold": max(
            2,
            min(
                50,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_kick_threshold",
                        defaults["antinuke_kick_threshold"],
                    ),
                    defaults["antinuke_kick_threshold"],
                ),
            ),
        ),
        "antinuke_webhook_create_threshold": max(
            2,
            min(
                25,
                _safe_int(
                    _cfg_value(
                        cfg,
                        "antinuke_webhook_create_threshold",
                        defaults["antinuke_webhook_create_threshold"],
                    ),
                    defaults["antinuke_webhook_create_threshold"],
                ),
            ),
        ),
        "antinuke_protect_role_escalation": _safe_bool(
            _cfg_value(
                cfg,
                "antinuke_protect_role_escalation",
                defaults["antinuke_protect_role_escalation"],
            ),
            True,
        ),
        "antinuke_trusted_user_ids": _safe_id_list(
            _cfg_value(
                cfg,
                "antinuke_trusted_user_ids",
                defaults["antinuke_trusted_user_ids"],
            )
        ),
        "antinuke_trusted_role_ids": _safe_id_list(
            _cfg_value(
                cfg,
                "antinuke_trusted_role_ids",
                defaults["antinuke_trusted_role_ids"],
            )
        ),
        "antinuke_trusted_bot_ids": _safe_id_list(
            _cfg_value(
                cfg,
                "antinuke_trusted_bot_ids",
                defaults["antinuke_trusted_bot_ids"],
            )
        ),
    }


def antinuke_preset_name(settings: Any) -> Optional[str]:
    """Return the preset the settings exactly match, or None for custom.

    Pure equality check against ANTINUKE_PRESETS over the preset keys,
    after the same normalization applied to saved settings. Nothing is
    stored: a guild whose thresholds match no preset is simply custom.
    """

    clean = normalize_antinuke_settings(settings or {})
    for name, preset in ANTINUKE_PRESETS.items():
        if all(clean[key] == preset[key] for key in ANTINUKE_PRESET_KEYS):
            return name
    return None


async def get_antinuke_settings(
    guild_id: int,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    cfg = await get_guild_config(int(guild_id), refresh=bool(refresh))
    return normalize_antinuke_settings(cfg)


_TRUST_LIST_KEYS = (
    "antinuke_trusted_user_ids",
    "antinuke_trusted_role_ids",
    "antinuke_trusted_bot_ids",
)


async def _verify_persisted_trust_lists(
    guild_id: int,
    expected: Mapping[str, Any],
) -> None:
    """Read canonical source row directly; never accept cache as save proof.

    During PostgREST outages, upsert_guild_config can return a previous cached
    configuration. This verification intentionally raises instead of replying
    'saved' for a stale read or a failed RPC. It performs no DB writes.
    """
    def read_canonical() -> dict[str, Any]:
        sb = get_supabase()
        if sb is None:
            raise RuntimeError("AntiNuke trust list save is unverified: database unavailable")
        response = (
            sb.table("guild_configs")
            .select("settings,config,metadata,meta")
            .eq("guild_id", str(int(guild_id)))
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", None)
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], Mapping):
            raise RuntimeError("AntiNuke trust list save is unverified: canonical row unavailable")
        return dict(rows[0])

    try:
        canonical = await asyncio.wait_for(asyncio.to_thread(read_canonical), timeout=12.0)
    except Exception:
        raise RuntimeError("AntiNuke trust list save could not be verified against the database") from None
    actual = normalize_antinuke_settings(_merge_row_settings(canonical))
    for key in _TRUST_LIST_KEYS:
        if key in expected and _safe_id_list(expected[key]) != actual[key]:
            raise RuntimeError("AntiNuke trust list did not survive database read-back")


async def save_antinuke_settings(
    guild_id: int,
    patch: Mapping[str, Any],
) -> dict[str, Any]:
    allowed = set(ANTINUKE_DEFAULTS)
    clean_patch = {
        str(key): value
        for key, value in dict(patch or {}).items()
        if str(key) in allowed
    }
    saved = await upsert_guild_config(int(guild_id), clean_patch)
    if any(key in clean_patch for key in _TRUST_LIST_KEYS):
        # Read-back from the ACTUAL source table, not a potentially stale
        # guild_config cache or an echoed RPC result.
        await _verify_persisted_trust_lists(int(guild_id), clean_patch)
    return normalize_antinuke_settings(saved)


def dangerous_permissions_added(before: Any, after: Any) -> list[str]:
    added: list[str] = []
    before_permissions = getattr(before, "permissions", before)
    after_permissions = getattr(after, "permissions", after)
    for name in DANGEROUS_PERMISSION_NAMES:
        try:
            old = bool(getattr(before_permissions, name, False))
            new = bool(getattr(after_permissions, name, False))
        except Exception:
            old = False
            new = False
        if new and not old:
            added.append(name)
    return added


def dangerous_permissions_changed(before: Any, after: Any) -> list[str]:
    changed: list[str] = []
    before_permissions = getattr(before, "permissions", before)
    after_permissions = getattr(after, "permissions", after)
    for name in DANGEROUS_PERMISSION_NAMES:
        try:
            old = bool(getattr(before_permissions, name, False))
            new = bool(getattr(after_permissions, name, False))
        except Exception:
            old = False
            new = False
        if old != new:
            changed.append(name)
    return changed


def role_has_dangerous_permissions(role: Any) -> bool:
    permissions = getattr(role, "permissions", None)
    if permissions is None:
        return False
    return any(
        bool(getattr(permissions, name, False))
        for name in DANGEROUS_PERMISSION_NAMES
    )


def _overwrite_grants_dangerous_permissions(overwrite: Any) -> bool:
    """Return whether an overwrite explicitly grants an AntiNuke-risk permission."""

    for name in DANGEROUS_PERMISSION_NAMES:
        try:
            if getattr(overwrite, name, None) is True:
                return True
        except Exception:
            continue
    return False


def _actor_role_ids(actor: Any) -> set[int]:
    out: set[int] = set()
    for role in list(getattr(actor, "roles", []) or []):
        role_id = _safe_int(getattr(role, "id", 0), 0)
        if role_id > 0:
            out.add(role_id)
    return out


def _actor_is_owner_or_bot(guild: discord.Guild, actor: Any) -> bool:
    actor_id = _safe_int(getattr(actor, "id", 0), 0)
    if actor_id <= 0:
        return False
    if actor_id == _safe_int(getattr(guild, "owner_id", 0), 0):
        return True
    try:
        return bool(
            getattr(bot, "user", None) is not None
            and actor_id == int(bot.user.id)
        )
    except Exception:
        return False


def _actor_is_configured_trusted(
    actor: Any,
    settings: Mapping[str, Any],
    *,
    ignore_role_ids: Optional[set[int]] = None,
) -> bool:
    actor_id = _safe_int(getattr(actor, "id", 0), 0)
    if actor_id <= 0:
        return False

    trusted_users = set(
        _safe_id_list(settings.get("antinuke_trusted_user_ids"))
    )
    if actor_id in trusted_users:
        return True

    ignored = {
        _safe_int(value, 0)
        for value in (ignore_role_ids or set())
        if _safe_int(value, 0) > 0
    }
    trusted_roles = set(
        _safe_id_list(settings.get("antinuke_trusted_role_ids"))
    ) - ignored
    return bool(trusted_roles.intersection(_actor_role_ids(actor)))


def is_trusted_actor(
    guild: discord.Guild,
    actor: Any,
    settings: Mapping[str, Any],
    *,
    ignore_role_ids: Optional[set[int]] = None,
) -> bool:
    """Compatibility trust helper.

    Owner/bot are absolute roots. Configured trusted users/roles are delegated
    operators, but AntiNuke's destructive-event engine still applies emergency
    ceilings to them rather than treating them as infinitely exempt.
    """

    if _actor_is_owner_or_bot(guild, actor):
        return True
    return _actor_is_configured_trusted(
        actor,
        settings,
        ignore_role_ids=ignore_role_ids,
    )


async def bot_add_authorization(
    guild: discord.Guild,
    target: Any,
    actor: Any,
    settings: Optional[Mapping[str, Any]] = None,
) -> tuple[bool, str]:
    """Return whether one bot-add event is explicitly authorized.

    Trusted bot IDs and explicitly trusted delegated inviters are authorization
    signals. The physical guild owner must pre-approve the bot target because a
    Discord bot cannot contain the owner after a malicious addition. Durable
    hostile reputation always outranks either trust signal.
    """

    clean = dict(settings or await get_antinuke_settings(int(guild.id)))
    target_id = _safe_int(getattr(target, "id", 0), 0)
    actor_id = _safe_int(getattr(actor, "id", 0), 0)
    if target_id <= 0:
        return False, "bot target could not be resolved"

    trusted_bot_ids = set(_safe_id_list(clean.get("antinuke_trusted_bot_ids")))
    target_trusted = target_id in trusted_bot_ids

    owner_id = _safe_int(getattr(guild, "owner_id", 0), 0)
    actor_is_owner = actor_id > 0 and actor_id == owner_id
    actor_is_dank = False
    try:
        actor_is_dank = bool(
            getattr(bot, "user", None) is not None
            and actor_id > 0
            and actor_id == int(bot.user.id)
        )
    except Exception:
        actor_is_dank = False

    delegated_trust = (
        not actor_is_owner
        and not actor_is_dank
        and _actor_is_configured_trusted(actor, clean)
    )
    candidate_authorized = target_trusted or actor_is_dank or delegated_trust
    if not candidate_authorized:
        if actor_is_owner:
            return False, "guild owner must pre-approve this bot ID"
        return False, "bot target and inviter are not explicitly trusted"

    try:
        from .anti_nuke_hostile_actor_runtime import get_actor_reputation

        reputation = await get_actor_reputation(
            int(guild.id),
            target_id,
            refresh=True,
        )
    except Exception:
        reputation = None

    if reputation and bool(reputation.get("active")):
        return False, "bot has active hostile reputation"

    if target_trusted:
        return True, "bot ID is explicitly trusted"
    if actor_is_dank:
        return True, "Dank Shield initiated the addition"
    return True, "inviter is explicitly trusted"


def _role_is_default(role: Any) -> bool:
    try:
        return bool(role.is_default())
    except Exception:
        return False


def _role_is_managed(role: Any) -> bool:
    return bool(getattr(role, "managed", False))


def _is_own_managed_bot_role(guild: discord.Guild, role: Any) -> bool:
    """Return whether this is one of Dank Shield's own managed integration roles."""

    if role is None or not _role_is_managed(role):
        return False
    role_id = _safe_int(getattr(role, "id", 0), 0)
    if role_id <= 0:
        return False
    me = getattr(guild, "me", None)
    return any(
        _safe_int(getattr(candidate, "id", 0), 0) == role_id
        for candidate in list(getattr(me, "roles", []) or [])
    )


def _role_is_below(role: Any, other: Any) -> bool:
    try:
        return bool(role < other)
    except Exception:
        return False


def _member_is_manageable_by_bot(
    guild: discord.Guild,
    member: Any,
) -> bool:
    me = getattr(guild, "me", None)
    bot_top = getattr(me, "top_role", None)
    member_top = getattr(member, "top_role", None)
    if bot_top is None or member_top is None:
        return False
    return _role_is_below(member_top, bot_top)


def _member_timeout_until(member: Any) -> Optional[datetime]:
    for attr_name in ("timed_out_until", "communication_disabled_until"):
        try:
            value = getattr(member, attr_name, None)
        except Exception:
            value = None
        if not isinstance(value, datetime):
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _timeout_was_extended(before: Any, after: Any) -> bool:
    now = datetime.now(timezone.utc)
    before_until = _member_timeout_until(before)
    after_until = _member_timeout_until(after)
    if after_until is None or after_until <= now:
        return False
    if before_until is None or before_until <= now:
        return True
    return after_until > before_until


def _dangerous_hierarchy_blockers(
    guild: discord.Guild,
    member: Any,
    settings: Mapping[str, Any],
) -> list[str]:
    """Return dangerous roles/members that Dank Shield cannot contain."""

    top_role = getattr(member, "top_role", None)
    if top_role is None:
        return ["resolve Dank Shield top role"]

    blockers: list[str] = []
    for role in list(getattr(guild, "roles", []) or []):
        if not role_has_dangerous_permissions(role):
            continue

        role_name = str(
            getattr(role, "name", "dangerous-role") or "dangerous-role"
        )
        if _role_is_default(role):
            blockers.append("@everyone grants dangerous permissions")
            continue

        role_members = list(getattr(role, "members", []) or [])
        if role_members and all(
            _actor_is_owner_or_bot(guild, found)
            for found in role_members
        ):
            continue

        if _role_is_managed(role):
            blockers.append(f"managed @{role_name} cannot be stripped")
            continue

        if not _role_is_below(role, top_role):
            blockers.append(f"@{role_name}")
            continue

        for holder in role_members:
            if _actor_is_owner_or_bot(guild, holder):
                continue
            holder_top = getattr(holder, "top_role", None)
            if holder_top is None or not _role_is_below(holder_top, top_role):
                holder_id = _safe_int(getattr(holder, "id", 0), 0)
                holder_label = (
                    f"member {holder_id}" if holder_id > 0 else "a member"
                )
                blockers.append(
                    f"{holder_label} outranks Dank Shield while inheriting "
                    f"@{role_name}"
                )

    return blockers


def _dangerous_overwrite_blockers(
    guild: discord.Guild,
    bot_member: Any,
) -> list[str]:
    """Return dangerous channel/category overwrites that containment cannot revoke.

    Channel permission overwrites can grant destructive power to an otherwise
    harmless-looking role or member. A role-only readiness scan therefore is not
    sufficient. We inspect the overwrite principals themselves and reject contain
    mode when the bot could not remove the principal that carries the grant.
    """

    bot_top = getattr(bot_member, "top_role", None)
    if bot_top is None:
        return ["resolve Dank Shield top role for channel overwrites"]

    blockers: list[str] = []
    for channel in list(getattr(guild, "channels", []) or []):
        overwrites = getattr(channel, "overwrites", None)
        if not hasattr(overwrites, "items"):
            continue
        channel_name = str(getattr(channel, "name", "channel") or "channel")

        try:
            items = list(overwrites.items())
        except Exception:
            continue

        for target, overwrite in items:
            if not _overwrite_grants_dangerous_permissions(overwrite):
                continue

            if hasattr(target, "roles") and hasattr(target, "top_role"):
                if _actor_is_owner_or_bot(guild, target):
                    continue
                if not _member_is_manageable_by_bot(guild, target):
                    target_id = _safe_int(getattr(target, "id", 0), 0)
                    blockers.append(
                        f"#{channel_name} grants dangerous permissions directly "
                        f"to member {target_id or 'unknown'} above Dank Shield"
                    )
                continue

            role = target
            role_name = str(getattr(role, "name", "role") or "role")
            if _role_is_default(role):
                blockers.append(
                    f"#{channel_name} grants dangerous permissions to @everyone"
                )
                continue

            role_members = list(getattr(role, "members", []) or [])
            untrusted_members = [
                found
                for found in role_members
                if not _actor_is_owner_or_bot(guild, found)
            ]
            if not untrusted_members:
                continue

            if _role_is_managed(role) or not _role_is_below(role, bot_top):
                blockers.append(
                    f"#{channel_name} grants dangerous permissions to "
                    f"unmanageable @{role_name}"
                )
                continue

            for holder in untrusted_members:
                if not _member_is_manageable_by_bot(guild, holder):
                    holder_id = _safe_int(getattr(holder, "id", 0), 0)
                    blockers.append(
                        f"#{channel_name} grants dangerous permissions through "
                        f"@{role_name} to member {holder_id or 'unknown'} above Dank Shield"
                    )

    return blockers


def antinuke_permission_health(
    guild: discord.Guild,
    settings: Optional[Mapping[str, Any]] = None,
) -> list[str]:
    clean = normalize_antinuke_settings(settings or {})
    if not clean["antinuke_enabled"]:
        return []

    member = getattr(guild, "me", None)
    if member is None:
        return ["Resolve bot member"]

    permissions = getattr(member, "guild_permissions", None)
    if permissions is None:
        return ["Resolve bot permissions"]

    missing: list[str] = []
    if not bool(
        getattr(permissions, "view_audit_log", False)
        or getattr(permissions, "administrator", False)
    ):
        missing.append("View Audit Log")

    if clean["antinuke_mode"] == "contain":
        if not bool(
            getattr(permissions, "manage_roles", False)
            or getattr(permissions, "administrator", False)
        ):
            missing.append("Manage Roles")
        if not bool(
            getattr(permissions, "kick_members", False)
            or getattr(permissions, "administrator", False)
        ):
            missing.append("Kick Members")
        if not bool(
            getattr(permissions, "manage_channels", False)
            or getattr(permissions, "administrator", False)
        ):
            missing.append("Manage Channels")
        if not bool(
            getattr(permissions, "manage_webhooks", False)
            or getattr(permissions, "administrator", False)
        ):
            missing.append("Manage Webhooks")

        hierarchy_blockers = _dangerous_hierarchy_blockers(
            guild,
            member,
            clean,
        )
        if hierarchy_blockers:
            unique = list(dict.fromkeys(hierarchy_blockers))
            shown = ", ".join(unique[:5])
            if len(unique) > 5:
                shown += f" (+{len(unique) - 5} more)"
            missing.append(
                f"Role hierarchy: move Dank Shield above {shown}"
            )

        overwrite_blockers = _dangerous_overwrite_blockers(guild, member)
        if overwrite_blockers:
            unique = list(dict.fromkeys(overwrite_blockers))
            shown = ", ".join(unique[:5])
            if len(unique) > 5:
                shown += f" (+{len(unique) - 5} more)"
            missing.append(f"Channel overwrite containment: {shown}")

    return missing


def _record_action(
    guild_id: int,
    actor_id: int,
    action_key: str,
    *,
    window_seconds: int,
) -> int:
    now = time.monotonic()
    key = (int(guild_id), int(actor_id), str(action_key))
    window = _ACTION_WINDOWS[key]
    cutoff = now - max(1, int(window_seconds))
    while window and window[0] < cutoff:
        window.popleft()
    window.append(now)
    return len(window)


def _aggregate_threshold(settings: Mapping[str, Any]) -> int:
    values = [
        max(1, _safe_int(settings.get(key), 1))
        for key in _DESTRUCTIVE_THRESHOLD_KEYS
    ]
    return min(values) if values else 2


def _slow_burn_threshold(settings: Mapping[str, Any]) -> int:
    return min(
        _DELEGATED_SLOW_BURN_CEILING,
        max(4, _aggregate_threshold(settings) * 2),
    )


def _trigger_ready(
    guild_id: int,
    actor_id: int,
    action_key: str,
) -> bool:
    key = (int(guild_id), int(actor_id), str(action_key))
    last = _TRIGGER_COOLDOWNS.get(key)
    if last is None:
        return True
    return time.monotonic() - last >= _TRIGGER_COOLDOWN_SECONDS


def _mark_triggered(
    guild_id: int,
    actor_id: int,
    action_key: str,
) -> None:
    _TRIGGER_COOLDOWNS[
        (int(guild_id), int(actor_id), str(action_key))
    ] = time.monotonic()


def _lock_for(
    store: dict[Any, asyncio.Lock],
    key: Any,
) -> asyncio.Lock:
    lock = store.get(key)
    if lock is None:
        lock = asyncio.Lock()
        store[key] = lock
    return lock


def _prune_seen_audit_entries() -> None:
    now = time.monotonic()
    stale = [
        key
        for key, seen_at in _SEEN_AUDIT_ENTRY_IDS.items()
        if now - seen_at > _AUDIT_DEDUPE_TTL_SECONDS
    ]
    for key in stale[:500]:
        _SEEN_AUDIT_ENTRY_IDS.pop(key, None)


def _audit_entry_seen(entry: Any) -> bool:
    entry_id = _safe_int(getattr(entry, "id", 0), 0)
    if entry_id <= 0:
        return False
    _prune_seen_audit_entries()
    return entry_id in _SEEN_AUDIT_ENTRY_IDS


def _consume_audit_entry(entry: Any) -> bool:
    entry_id = _safe_int(getattr(entry, "id", 0), 0)
    if entry_id <= 0:
        return False

    _prune_seen_audit_entries()
    if entry_id in _SEEN_AUDIT_ENTRY_IDS:
        return True
    _SEEN_AUDIT_ENTRY_IDS[entry_id] = time.monotonic()
    return False


def _audit_entry_is_fresh(
    entry: Any,
    *,
    max_age_seconds: float = _AUDIT_ENTRY_MAX_AGE_SECONDS,
) -> bool:
    created_at = getattr(entry, "created_at", None)
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age = (
        datetime.now(timezone.utc)
        - created_at.astimezone(timezone.utc)
    ).total_seconds()
    return -2.0 <= age <= max(1.0, float(max_age_seconds))


def _audit_action(name: str) -> Any:
    return getattr(discord.AuditLogAction, str(name), None)


def _log_audit_lookup_failure(
    guild: discord.Guild,
    action_name: str,
    exc: BaseException,
    *,
    attempt: int,
    retries: int,
) -> None:
    try:
        print(
            "⚠️ antinuke audit lookup failed "
            f"guild={getattr(guild, 'id', 'unknown')} "
            f"action={action_name} attempt={attempt}/{retries} "
            f"error={type(exc).__name__}: {exc}"
        )
    except Exception:
        pass


async def _find_recent_audit_entry(
    guild: discord.Guild,
    action_name: str,
    *,
    target_id: Optional[int] = None,
    retries: int = _AUDIT_LOOKUP_RETRIES,
) -> Optional[Any]:
    action = _audit_action(action_name)
    if action is None:
        return None

    attempts = max(1, int(retries))
    for attempt in range(1, attempts + 1):
        try:
            async for entry in guild.audit_logs(
                limit=_AUDIT_SEARCH_LIMIT,
                action=action,
            ):
                if _audit_entry_seen(entry):
                    continue
                if not _audit_entry_is_fresh(entry):
                    continue
                if target_id is not None:
                    target = getattr(entry, "target", None)
                    found_target_id = _safe_int(
                        getattr(target, "id", 0),
                        0,
                    )
                    if found_target_id != int(target_id):
                        continue
                return entry
        except discord.Forbidden as exc:
            _log_audit_lookup_failure(
                guild,
                action_name,
                exc,
                attempt=attempt,
                retries=attempts,
            )
            return None
        except Exception as exc:
            _log_audit_lookup_failure(
                guild,
                action_name,
                exc,
                attempt=attempt,
                retries=attempts,
            )

        if attempt < attempts:
            await asyncio.sleep(min(1.2, 0.4 * attempt))
    return None


async def _claim_recent_audit_entry(
    guild: discord.Guild,
    action_name: str,
    *,
    target_id: Optional[int] = None,
    retries: int = _AUDIT_LOOKUP_RETRIES,
    preserve_guild_owner: bool = False,
) -> Optional[Any]:
    """Atomically claim one audit entry, optionally preserving owner evidence.

    Some native event fallbacks need the audit actor only to decide whether the
    canonical owner incident listener must own classification. In those paths a
    physical-guild-owner entry must remain unconsumed so gateway event ordering
    cannot suppress the later severity-aware owner policy.
    """

    key = (int(guild.id), str(action_name))
    lock = _lock_for(_AUDIT_CLAIM_LOCKS, key)
    async with lock:
        entry = await _find_recent_audit_entry(
            guild,
            action_name,
            target_id=target_id,
            retries=retries,
        )
        if entry is None:
            return None

        if preserve_guild_owner:
            actor_id = _safe_int(getattr(getattr(entry, "user", None), "id", 0), 0)
            owner_id = _safe_int(getattr(guild, "owner_id", 0), 0)
            if actor_id > 0 and actor_id == owner_id:
                return entry

        if _consume_audit_entry(entry):
            return None
        return entry


async def _claim_recent_audit_entry_any(
    guild: discord.Guild,
    action_names: tuple[str, ...],
    *,
    retries: int = 3,
) -> tuple[Optional[str], Optional[Any]]:
    """Claim the newest unconsumed audit entry across related action types."""

    names = tuple(str(name) for name in action_names if str(name))
    if not names:
        return None, None

    key = (int(guild.id), "any:" + ",".join(sorted(names)))
    lock = _lock_for(_AUDIT_CLAIM_LOCKS, key)
    async with lock:
        attempts = max(1, int(retries))
        for attempt in range(1, attempts + 1):
            candidates: list[tuple[str, Any]] = []
            for action_name in names:
                entry = await _find_recent_audit_entry(
                    guild,
                    action_name,
                    retries=1,
                )
                if entry is not None:
                    candidates.append((action_name, entry))

            if candidates:
                action_name, entry = max(
                    candidates,
                    key=lambda item: _safe_int(
                        getattr(item[1], "id", 0),
                        0,
                    ),
                )
                if not _consume_audit_entry(entry):
                    return action_name, entry

            if attempt < attempts:
                await asyncio.sleep(min(1.0, 0.35 * attempt))

    return None, None


def _manageable_member_roles(
    guild: discord.Guild,
    actor: discord.Member,
) -> tuple[list[discord.Role], list[discord.Role]]:
    """Split every non-default actor role into removable vs blocked roles.

    Emergency containment cannot assume destructive power is visible in a role's
    base permissions because channel/category overwrites can carry that power.
    """

    me = getattr(guild, "me", None)
    if not isinstance(me, discord.Member):
        return [], list(getattr(actor, "roles", []) or [])

    member_manageable = _member_is_manageable_by_bot(guild, actor)
    removable: list[discord.Role] = []
    blocked: list[discord.Role] = []

    for role in list(getattr(actor, "roles", []) or []):
        try:
            if _role_is_default(role):
                continue
            if (
                not member_manageable
                or _role_is_managed(role)
                or not _role_is_below(role, me.top_role)
            ):
                blocked.append(role)
            else:
                removable.append(role)
        except Exception:
            blocked.append(role)

    return removable, blocked


def _manageable_dangerous_roles(
    guild: discord.Guild,
    actor: discord.Member,
) -> tuple[list[discord.Role], list[discord.Role]]:
    """Compatibility helper retained for focused tests and callers."""

    removable, blocked = _manageable_member_roles(guild, actor)
    return (
        [role for role in removable if role_has_dangerous_permissions(role)],
        [role for role in blocked if role_has_dangerous_permissions(role)],
    )


async def _contain_actor(
    guild: discord.Guild,
    actor: Any,
    *,
    reason: str,
) -> tuple[list[str], list[str]]:
    """Definitively remove a proven malicious actor, with role stripping fallback.

    Kicking is intentional here: a confirmed destructive actor can retain power
    through member-specific or channel/category permission overwrites even after all
    visibly dangerous base roles are removed. Removal from the guild neutralizes
    those grants. If Discord hierarchy blocks the kick, strip every manageable role
    as a best-effort fallback and report containment as incomplete so later events
    keep retrying rather than starting the success cooldown.
    """

    actor_id = _safe_int(
        actor if isinstance(actor, int) else getattr(actor, "id", 0),
        0,
    )
    if actor_id <= 0:
        return [], ["actor could not be resolved"]
    if actor_id == _safe_int(getattr(guild, "owner_id", 0), 0):
        return [], ["guild owner cannot be contained by Discord bots"]

    member = actor if isinstance(actor, discord.Member) else None
    if member is None:
        try:
            member = guild.get_member(actor_id) or await guild.fetch_member(actor_id)
        except Exception:
            member = None
    if not isinstance(member, discord.Member):
        return [], ["actor member could not be resolved"]

    # Quarantine role save (deepening Slice 8): whatever happens next —
    # kick or strip — the roles the actor holds right now are saved
    # first, so staff can hand them back from the incident post if the
    # containment turns out to be a false positive. Best-effort: a
    # storage failure never blocks containment.
    try:
        from .services import security_depth_service as _quarantine

        await _quarantine.save_quarantine(
            int(guild.id),
            actor_id,
            [int(role.id) for role in getattr(member, "roles", None) or ()],
            reason=str(reason),
        )
    except Exception:
        pass

    try:
        await guild.kick(
            member,
            reason=f"{reason} • definitive AntiNuke containment",
        )
        return ["removed member from server"], []
    except Exception:
        pass

    removable, blocked = _manageable_member_roles(guild, member)
    removed: list[discord.Role] = []
    if removable:
        try:
            await member.remove_roles(*removable, reason=reason)
            removed = list(removable)
        except Exception:
            blocked = list(dict.fromkeys([*blocked, *removable]))

    blocked_names = [str(getattr(role, "name", role)) for role in blocked]
    blocked_names.append("member removal failed")
    return (
        [str(getattr(role, "name", role)) for role in removed],
        list(dict.fromkeys(blocked_names)),
    )


def _actor_label(actor: Any) -> str:
    actor_id = _safe_int(getattr(actor, "id", 0), 0)
    mention = getattr(actor, "mention", None)
    name = str(actor or "Unknown")
    if mention and actor_id > 0:
        return f"{mention} (`{actor_id}`)"
    if actor_id > 0:
        return f"{name} (`{actor_id}`)"
    return name


async def _post_incident(
    guild: discord.Guild,
    *,
    title: str,
    actor: Any,
    action_label: str,
    target_label: str,
    response_label: str,
    count_label: str = "",
    details: str = "",
) -> None:
    embed = discord.Embed(
        title=title,
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Actor", value=_actor_label(actor), inline=False)
    embed.add_field(name="Detected", value=action_label, inline=False)
    embed.add_field(
        name="Target",
        value=target_label[:1024] or "Unknown",
        inline=False,
    )
    if count_label:
        embed.add_field(
            name="Threshold",
            value=count_label[:1024],
            inline=False,
        )
    embed.add_field(
        name="Response",
        value=response_label[:1024],
        inline=False,
    )
    if details:
        embed.add_field(
            name="Details",
            value=details[:1024],
            inline=False,
        )
    embed.set_footer(text="AntiNuke • action matched to the Discord audit log")
    await _post_modlog(guild, embed)


async def _process_claimed_destructive_event(
    guild: discord.Guild,
    *,
    entry: Any,
    action_key: str,
    action_label: str,
    target_label: str,
    threshold_key: str,
    threshold_override: Optional[int] = None,
) -> bool:
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return False
    # Keep the irreversible safety boundary inside the canonical engine.
    # Future callers cannot punish channel/webhook creation in normal Contain.
    if action_key in {"channel_create", "webhook_create"} and not _creation_containment_authorized(settings):
        return False

    actor = getattr(entry, "user", None)
    actor_id = _safe_int(getattr(actor, "id", 0), 0)
    if actor_id <= 0:
        return True
    if _actor_is_owner_or_bot(guild, actor):
        return True

    delegated_trust = _actor_is_configured_trusted(actor, settings)
    window_seconds = int(settings["antinuke_window_seconds"])

    if threshold_override is not None:
        threshold = max(1, int(threshold_override))
    elif delegated_trust:
        threshold = int(settings[threshold_key])
    else:
        threshold = 1

    count = _record_action(
        int(guild.id),
        actor_id,
        action_key,
        window_seconds=window_seconds,
    )
    aggregate_count = _record_action(
        int(guild.id),
        actor_id,
        _AGGREGATE_ACTION_KEY,
        window_seconds=window_seconds,
    )
    aggregate_threshold = (
        _aggregate_threshold(settings) if delegated_trust else 1
    )

    category_triggered = count >= threshold
    aggregate_triggered = aggregate_count >= aggregate_threshold

    slow_count = 0
    slow_threshold = 0
    slow_triggered = False
    if action_key in _SLOW_BURN_ACTIONS:
        slow_count = _record_action(
            int(guild.id),
            actor_id,
            _SLOW_BURN_ACTION_KEY,
            window_seconds=_SLOW_BURN_WINDOW_SECONDS,
        )
        slow_threshold = _slow_burn_threshold(settings)
        slow_triggered = slow_count >= slow_threshold

    if not category_triggered and not aggregate_triggered and not slow_triggered:
        return True

    containment_lock = _lock_for(
        _CONTAINMENT_LOCKS,
        (int(guild.id), actor_id),
    )
    async with containment_lock:
        if not _trigger_ready(
            int(guild.id),
            actor_id,
            _CONTAINMENT_COOLDOWN_KEY,
        ):
            return True

        removed: list[str] = []
        blocked: list[str] = []
        containment_succeeded = settings["antinuke_mode"] == "alert"

        if settings["antinuke_mode"] == "contain":
            removed, blocked = await _contain_actor(
                guild,
                actor,
                reason=f"Dank Shield AntiNuke containment: {action_label}",
            )
            containment_succeeded = bool(removed) and not blocked

        if containment_succeeded:
            _mark_triggered(
                int(guild.id),
                actor_id,
                _CONTAINMENT_COOLDOWN_KEY,
            )

    if settings["antinuke_mode"] == "alert":
        response = "Alert-only mode: no roles were changed."
    elif containment_succeeded:
        response = "Contained actor: " + ", ".join(removed)
    elif removed and blocked:
        response = (
            "Partial containment only. Removed: "
            + ", ".join(removed)
            + ". Still blocked by Discord hierarchy/managed authority: "
            + ", ".join(blocked)
            + ". Dank Shield will retry on the next attributed destructive action."
        )
    elif blocked:
        response = (
            "Containment failed because Discord would not let Dank Shield fully "
            "neutralize the actor: "
            + ", ".join(blocked)
            + ". Dank Shield will retry on the next attributed destructive action."
        )
    else:
        response = (
            "Containment could not neutralize the actor. "
            "Dank Shield will retry on the next attributed destructive action."
        )

    trigger_source: list[str] = []
    if not delegated_trust:
        trigger_source.append("untrusted actor • first-strike policy")
    if category_triggered:
        trigger_source.append(f"{action_key} {count}/{threshold}")
    if aggregate_triggered:
        trigger_source.append(
            f"mixed destructive actions {aggregate_count}/{aggregate_threshold}"
        )
    if slow_triggered:
        trigger_source.append(
            "delegated long-horizon "
            f"{_SLOW_BURN_WINDOW_SECONDS}s {slow_count}/{slow_threshold}"
        )

    await _post_incident(
        guild,
        title="🚨 AntiNuke Triggered",
        actor=actor,
        action_label=action_label,
        target_label=target_label,
        response_label=response,
        count_label=(
            f"{window_seconds}s window • " + " • ".join(trigger_source)
        ),
    )
    if settings["antinuke_mode"] == "contain":
        # Quarantine record (Slice 8): the roles saved at containment
        # get their own incident post with a one-press restore. The
        # worker re-registers the button after restarts.
        try:
            from .security_depth_runtime import QuarantineRestoreView
            from .services import security_depth_service as _quarantine

            save = await _quarantine.fetch_quarantine(int(guild.id), actor_id)
            if save is not None and save["role_ids"]:
                role_names = []
                for role_id in save["role_ids"]:
                    role = guild.get_role(int(role_id))
                    role_names.append(role.name if role is not None else f"role {role_id}")
                embed = discord.Embed(
                    title="🧊 Quarantine record — roles saved",
                    color=discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.add_field(name="Member", value=_actor_label(actor), inline=False)
                embed.add_field(
                    name="Saved roles",
                    value=(", ".join(role_names) or "None")[:1024],
                    inline=False,
                )
                embed.add_field(
                    name="Restore",
                    value=(
                        "If this containment was a mistake, press **Restore Roles** "
                        "after the member rejoins (or right away if they are still here). "
                        "Roles that no longer exist or sit above the bot are skipped."
                    ),
                    inline=False,
                )
                embed.set_footer(text="Quarantine • AntiNuke containment")
                message = await _post_modlog(
                    guild, embed,
                    view=QuarantineRestoreView(int(guild.id), actor_id),
                )
                if message is not None:
                    await _quarantine.set_quarantine_message(int(guild.id), actor_id, int(message.id))
        except Exception:
            pass
        # Panic auto-trigger (Slice 8): only on a containment that
        # actually neutralized the actor, and only when the guild
        # turned it on; the helper checks both.
        if containment_succeeded:
            try:
                from .security_depth_runtime import maybe_auto_panic

                await maybe_auto_panic(guild)
            except Exception:
                pass
    return True


def _creation_containment_authorized(settings: Mapping[str, Any] | None) -> bool:
    """Creation alone is not evidence for irreversible AntiNuke containment.

    Only explicit owner-selected Strict Lockdown permits treating channel and
    webhook creation as punitive actions; missing settings fail non-punitively.
    """
    return bool(
        isinstance(settings, Mapping)
        and settings.get("antinuke_enabled") is True
        and settings.get("antinuke_mode") == "contain"
        and settings.get("antinuke_strict_lockdown") is True
    )


async def _handle_threshold_event(
    guild: discord.Guild,
    *,
    audit_action: str,
    action_key: str,
    action_label: str,
    target_id: Optional[int],
    target_label: str,
    threshold_key: str,
    threshold_override: Optional[int] = None,
) -> bool:
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return False
    # Native fallback must not bypass the gateway's creation safety boundary.
    if audit_action in {"channel_create", "webhook_create"} and not _creation_containment_authorized(settings):
        return False

    entry = await _claim_recent_audit_entry(
        guild,
        audit_action,
        target_id=target_id,
    )
    if entry is None:
        return False

    return await _process_claimed_destructive_event(
        guild,
        entry=entry,
        action_key=action_key,
        action_label=action_label,
        target_label=target_label,
        threshold_key=threshold_key,
        threshold_override=threshold_override,
    )


async def _handle_role_permission_escalation(
    before: discord.Role,
    after: discord.Role,
) -> None:
    added = dangerous_permissions_added(before, after)
    if not added:
        return

    guild = after.guild
    if _is_own_managed_bot_role(guild, after):
        # Discord OAuth reauthorization updates the bot's managed integration
        # role. Treating that platform-owned self-role change as hostile would
        # let Fix Access trigger AntiNuke against the human authorizing recovery.
        return
    settings = await get_antinuke_settings(int(guild.id))
    if (
        not settings["antinuke_enabled"]
        or not settings["antinuke_protect_role_escalation"]
    ):
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "role_update",
        target_id=int(after.id),
        preserve_guild_owner=True,
    )
    if entry is None:
        return

    actor = getattr(entry, "user", None)
    if _actor_is_owner_or_bot(guild, actor):
        return

    rollback = "Alert-only mode: dangerous permission change was not reverted."
    if settings["antinuke_mode"] == "contain":
        try:
            me = guild.me
            if (
                isinstance(me, discord.Member)
                and _role_is_below(after, me.top_role)
                and not after.managed
            ):
                await after.edit(
                    permissions=before.permissions,
                    reason=(
                        "Dank Shield AntiNuke rollback: "
                        "dangerous role permission escalation"
                    ),
                )
                rollback = "Reverted the role permissions to their previous state."
            else:
                rollback = (
                    "Could not revert the role because it is managed or above "
                    "Dank Shield's role."
                )
        except Exception as exc:
            rollback = f"Role rollback failed safely: {type(exc).__name__}."

        actor_id = _safe_int(getattr(actor, "id", 0), 0)
        lock = _lock_for(_CONTAINMENT_LOCKS, (int(guild.id), actor_id))
        async with lock:
            removed, blocked = await _contain_actor(
                guild,
                actor,
                reason=(
                    "Dank Shield AntiNuke containment: "
                    "dangerous role permission escalation"
                ),
            )

        if removed:
            rollback += " Containment actions: " + ", ".join(removed) + "."
        if blocked:
            rollback += (
                " Could not fully contain actor because of Discord authority: "
                + ", ".join(blocked)
                + "."
            )

    await _post_incident(
        guild,
        title="🚨 AntiNuke Permission Escalation",
        actor=actor,
        action_label=(
            "Dangerous permissions added to a role: " + ", ".join(added)
        ),
        target_label=f"@{after.name} (`{after.id}`)",
        response_label=rollback,
    )


async def _handle_member_dangerous_role_grant(
    before: discord.Member,
    after: discord.Member,
) -> None:
    guild = after.guild
    settings = await get_antinuke_settings(int(guild.id))
    if (
        not settings["antinuke_enabled"]
        or not settings["antinuke_protect_role_escalation"]
    ):
        return

    trusted_role_ids = set(
        _safe_id_list(settings.get("antinuke_trusted_role_ids"))
    )
    before_ids = {int(role.id) for role in list(before.roles or [])}
    new_roles = [
        role
        for role in list(after.roles or [])
        if int(role.id) not in before_ids
        and (
            role_has_dangerous_permissions(role)
            or int(role.id) in trusted_role_ids
        )
    ]
    if not new_roles:
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "member_role_update",
        target_id=int(after.id),
        preserve_guild_owner=True,
    )
    if entry is None:
        return

    actor = getattr(entry, "user", None)
    if _actor_is_owner_or_bot(guild, actor):
        return

    sensitive_names = ", ".join(
        str(getattr(role, "name", role.id)) for role in new_roles
    )
    response = "Alert-only mode: security-sensitive role grant was not reverted."

    if settings["antinuke_mode"] == "contain":
        me = guild.me
        target_manageable = _member_is_manageable_by_bot(guild, after)
        removable = [
            role
            for role in new_roles
            if (
                isinstance(me, discord.Member)
                and target_manageable
                and not role.managed
                and _role_is_below(role, me.top_role)
            )
        ]
        blocked = [role for role in new_roles if role not in removable]

        if removable:
            try:
                await after.remove_roles(
                    *removable,
                    reason=(
                        "Dank Shield AntiNuke rollback: security-sensitive role grant"
                    ),
                )
                response = (
                    "Removed newly granted security-sensitive roles: "
                    + ", ".join(role.name for role in removable)
                    + "."
                )
            except Exception as exc:
                response = (
                    "Security-sensitive role rollback failed safely: "
                    f"{type(exc).__name__}."
                )
                blocked = list(dict.fromkeys([*blocked, *removable]))
                removable = []

        if blocked:
            response += (
                " Could not remove higher/managed roles or modify the target member: "
                + ", ".join(role.name for role in blocked)
                + "."
            )

        actor_id = _safe_int(getattr(actor, "id", 0), 0)
        lock = _lock_for(_CONTAINMENT_LOCKS, (int(guild.id), actor_id))
        async with lock:
            removed_actor, blocked_actor = await _contain_actor(
                guild,
                actor,
                reason=(
                    "Dank Shield AntiNuke containment: security-sensitive role grant"
                ),
            )

        if removed_actor:
            response += " Containment actions: " + ", ".join(removed_actor) + "."
        if blocked_actor:
            response += (
                " Could not fully contain actor because of Discord authority: "
                + ", ".join(blocked_actor)
                + "."
            )

    await _post_incident(
        guild,
        title="🚨 AntiNuke Security-Sensitive Role Grant",
        actor=actor,
        action_label=(
            "Dangerous or trusted-exemption role(s) granted to a member"
        ),
        target_label=f"{after.mention} (`{after.id}`) • {sensitive_names}",
        response_label=response,
    )


async def _handle_member_role_removal(
    before: discord.Member,
    after: discord.Member,
) -> None:
    before_roles = {
        int(role.id): role
        for role in list(getattr(before, "roles", []) or [])
        if not _role_is_default(role)
    }
    after_ids = {
        int(role.id)
        for role in list(getattr(after, "roles", []) or [])
    }
    removed_roles = [
        role for role_id, role in before_roles.items() if role_id not in after_ids
    ]
    if not removed_roles:
        return

    guild = after.guild
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "member_role_update",
        target_id=int(after.id),
    )
    if entry is None:
        return

    await _process_claimed_destructive_event(
        guild,
        entry=entry,
        action_key="member_role_remove",
        action_label="Member role removal",
        target_label=(
            f"{after.mention} (`{after.id}`) • removed: "
            + ", ".join(str(getattr(role, "name", role.id)) for role in removed_roles[:10])
        ),
        threshold_key="antinuke_role_delete_threshold",
    )


async def _handle_member_timeout(
    before: discord.Member,
    after: discord.Member,
) -> None:
    if not _timeout_was_extended(before, after):
        return

    guild = after.guild
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "member_update",
        target_id=int(after.id),
    )
    if entry is None:
        return

    until = _member_timeout_until(after)
    until_label = until.isoformat() if until is not None else "unknown"
    await _process_claimed_destructive_event(
        guild,
        entry=entry,
        action_key="member_timeout",
        action_label="Member timeout applied or extended",
        target_label=f"{after.mention} (`{after.id}`) • until {until_label}",
        threshold_key="antinuke_kick_threshold",
    )


async def _handle_dangerous_role_create(role: discord.Role) -> None:
    if not role_has_dangerous_permissions(role):
        return

    guild = role.guild
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "role_create",
        target_id=int(role.id),
        preserve_guild_owner=True,
    )
    if entry is None:
        return

    actor = getattr(entry, "user", None)
    if _actor_is_owner_or_bot(guild, actor):
        return

    response = "Alert-only mode: newly created dangerous role was left unchanged."
    if settings["antinuke_mode"] == "contain":
        deleted = False
        try:
            me = guild.me
            if (
                isinstance(me, discord.Member)
                and not role.managed
                and _role_is_below(role, me.top_role)
            ):
                await role.delete(
                    reason=(
                        "Dank Shield AntiNuke rollback: dangerous role creation"
                    )
                )
                deleted = True
        except Exception:
            deleted = False

        actor_id = _safe_int(getattr(actor, "id", 0), 0)
        lock = _lock_for(_CONTAINMENT_LOCKS, (int(guild.id), actor_id))
        async with lock:
            removed, blocked = await _contain_actor(
                guild,
                actor,
                reason=(
                    "Dank Shield AntiNuke containment: dangerous role creation"
                ),
            )

        response = (
            "Deleted the newly created dangerous role."
            if deleted
            else (
                "Could not delete the newly created dangerous role because of "
                "Discord hierarchy/management."
            )
        )
        if removed:
            response += " Containment actions: " + ", ".join(removed) + "."
        if blocked:
            response += (
                " Could not fully contain actor: "
                + ", ".join(blocked)
                + "."
            )

    await _post_incident(
        guild,
        title="🚨 AntiNuke Dangerous Role Created",
        actor=actor,
        action_label="Dangerous role created",
        target_label=f"@{role.name} (`{role.id}`)",
        response_label=response,
    )


async def _handle_bot_add(member: discord.Member) -> None:
    if not bool(getattr(member, "bot", False)):
        return

    guild = member.guild
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return

    entry = await _claim_recent_audit_entry(
        guild,
        "bot_add",
        target_id=int(member.id),
    )
    if entry is None:
        return

    actor = getattr(entry, "user", None)
    authorized, authorization_reason = await bot_add_authorization(
        guild,
        member,
        actor,
        settings,
    )
    if authorized:
        return

    response = "Alert-only mode: newly added bot was left in the server."
    if settings["antinuke_mode"] == "contain":
        removed_bot = False
        try:
            await guild.kick(
                member,
                reason=(
                    "Dank Shield AntiNuke rollback: unauthorized bot addition"
                ),
            )
            removed_bot = True
        except Exception:
            removed_bot = False

        actor_id = _safe_int(getattr(actor, "id", 0), 0)
        owner_id = _safe_int(getattr(guild, "owner_id", 0), 0)
        removed: list[str] = []
        blocked: list[str] = []
        if actor_id > 0 and actor_id != owner_id:
            lock = _lock_for(_CONTAINMENT_LOCKS, (int(guild.id), actor_id))
            async with lock:
                removed, blocked = await _contain_actor(
                    guild,
                    actor,
                    reason=(
                        "Dank Shield AntiNuke containment: unauthorized bot addition"
                    ),
                )

        response = (
            "Removed the newly added bot."
            if removed_bot
            else (
                "Could not remove the newly added bot. Check Kick Members and "
                "role hierarchy immediately."
            )
        )
        if removed:
            response += " Inviter containment: " + ", ".join(removed) + "."
        if blocked:
            response += (
                " Could not fully contain inviter: "
                + ", ".join(blocked)
                + "."
            )

    await _post_incident(
        guild,
        title="🚨 AntiNuke Unauthorized Bot Added",
        actor=actor,
        action_label="Bot added to server",
        target_label=f"{member} (`{member.id}`)",
        response_label=response,
        details=authorization_reason,
    )


async def _handle_webhook_change(
    channel: discord.abc.GuildChannel,
) -> None:
    guild = channel.guild
    settings = await get_antinuke_settings(int(guild.id))
    if not settings["antinuke_enabled"]:
        return

    action_name, entry = await _claim_recent_audit_entry_any(
        guild,
        ("webhook_create", "webhook_update", "webhook_delete"),
    )
    if entry is None or action_name is None:
        return

    labels = {
        "webhook_create": "Webhook creation",
        "webhook_update": "Webhook modification",
        "webhook_delete": "Webhook deletion",
    }

    await _process_claimed_destructive_event(
        guild,
        entry=entry,
        action_key=action_name,
        action_label=labels.get(action_name, "Webhook administrative change"),
        target_label=(
            f"#{getattr(channel, 'name', 'channel')} (`{channel.id}`)"
        ),
        threshold_key="antinuke_webhook_create_threshold",
    )


@bot.listen("on_guild_channel_create")
async def antinuke_on_guild_channel_create(
    channel: discord.abc.GuildChannel,
) -> None:
    await _handle_threshold_event(
        channel.guild,
        audit_action="channel_create",
        action_key="channel_create",
        action_label="Channel creation burst",
        target_id=int(channel.id),
        target_label=(
            f"#{getattr(channel, 'name', 'created-channel')} (`{channel.id}`)"
        ),
        threshold_key="antinuke_channel_delete_threshold",
    )


@bot.listen("on_guild_channel_update")
async def antinuke_on_guild_channel_update(
    before: discord.abc.GuildChannel,
    after: discord.abc.GuildChannel,
) -> None:
    if getattr(before, "overwrites", None) == getattr(after, "overwrites", None):
        return
    await _handle_threshold_event(
        after.guild,
        audit_action="channel_update",
        action_key="channel_update",
        action_label="Channel permission overwrite mutation",
        target_id=int(after.id),
        target_label=(
            f"#{getattr(after, 'name', 'updated-channel')} (`{after.id}`)"
        ),
        threshold_key="antinuke_channel_delete_threshold",
    )


@bot.listen("on_guild_channel_delete")
async def antinuke_on_guild_channel_delete(
    channel: discord.abc.GuildChannel,
) -> None:
    await _handle_threshold_event(
        channel.guild,
        audit_action="channel_delete",
        action_key="channel_delete",
        action_label="Mass channel deletion",
        target_id=int(channel.id),
        target_label=(
            f"#{getattr(channel, 'name', 'deleted-channel')} (`{channel.id}`)"
        ),
        threshold_key="antinuke_channel_delete_threshold",
    )


@bot.listen("on_guild_role_delete")
async def antinuke_on_guild_role_delete(role: discord.Role) -> None:
    await _handle_threshold_event(
        role.guild,
        audit_action="role_delete",
        action_key="role_delete",
        action_label="Mass role deletion",
        target_id=int(role.id),
        target_label=f"@{role.name} (`{role.id}`)",
        threshold_key="antinuke_role_delete_threshold",
    )


@bot.listen("on_member_ban")
async def antinuke_on_member_ban(
    guild: discord.Guild,
    user: discord.User | discord.Member,
) -> None:
    await _handle_threshold_event(
        guild,
        audit_action="ban",
        action_key="ban",
        action_label="Mass member bans",
        target_id=int(user.id),
        target_label=f"{user} (`{user.id}`)",
        threshold_key="antinuke_ban_threshold",
    )


@bot.listen("on_member_remove")
async def antinuke_on_member_remove(member: discord.Member) -> None:
    handled = await _handle_threshold_event(
        member.guild,
        audit_action="kick",
        action_key="kick",
        action_label="Mass member kicks",
        target_id=int(member.id),
        target_label=f"{member} (`{member.id}`)",
        threshold_key="antinuke_kick_threshold",
    )
    if handled:
        return

    await _handle_threshold_event(
        member.guild,
        audit_action="member_prune",
        action_key="member_prune",
        action_label="Member prune triggered",
        target_id=None,
        target_label=(
            f"prune event observed while {member} (`{member.id}`) left"
        ),
        threshold_key="antinuke_kick_threshold",
        threshold_override=1,
    )


@bot.listen("on_webhooks_update")
async def antinuke_on_webhooks_update(
    channel: discord.abc.GuildChannel,
) -> None:
    await _handle_webhook_change(channel)


@bot.listen("on_guild_role_create")
async def antinuke_on_guild_role_create(role: discord.Role) -> None:
    if role_has_dangerous_permissions(role):
        await _handle_dangerous_role_create(role)
        return
    await _handle_threshold_event(
        role.guild,
        audit_action="role_create",
        action_key="role_create",
        action_label="Role creation burst",
        target_id=int(role.id),
        target_label=f"@{role.name} (`{role.id}`)",
        threshold_key="antinuke_role_delete_threshold",
    )


@bot.listen("on_guild_role_update")
async def antinuke_on_guild_role_update(
    before: discord.Role,
    after: discord.Role,
) -> None:
    if _is_own_managed_bot_role(after.guild, after):
        return
    added = dangerous_permissions_added(before, after)
    if added:
        await _handle_role_permission_escalation(before, after)
        return
    changed = dangerous_permissions_changed(before, after)
    if not changed:
        return
    await _handle_threshold_event(
        after.guild,
        audit_action="role_update",
        action_key="role_update",
        action_label="Dangerous role permission reduction or mutation",
        target_id=int(after.id),
        target_label=f"@{after.name} (`{after.id}`) • changed: {', '.join(changed)}",
        threshold_key="antinuke_role_delete_threshold",
    )


@bot.listen("on_member_update")
async def antinuke_on_member_update(
    before: discord.Member,
    after: discord.Member,
) -> None:
    await _handle_member_dangerous_role_grant(before, after)
    await _handle_member_role_removal(before, after)
    await _handle_member_timeout(before, after)


@bot.listen("on_member_join")
async def antinuke_on_member_join(member: discord.Member) -> None:
    await _handle_bot_add(member)


__all__ = [
    "ANTINUKE_DEFAULTS",
    "DANGEROUS_PERMISSION_NAMES",
    "antinuke_permission_health",
    "bot_add_authorization",
    "dangerous_permissions_added",
    "dangerous_permissions_changed",
    "get_antinuke_settings",
    "is_trusted_actor",
    "normalize_antinuke_settings",
    "role_has_dangerous_permissions",
    "save_antinuke_settings",
]
