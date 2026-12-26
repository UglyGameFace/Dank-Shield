from __future__ import annotations

"""Shared provenance store for protected actions taken outside the bot process.

The anti-nuke self-action proof (anti_nuke_self_action_runtime) can only see
requests issued by the running bot process. Legitimate out-of-process tooling
that acts with the bot identity (maintenance scripts, one-off admin work run
through the container) produces audit-log entries the bot never authorized,
which the fail-closed path otherwise treats as token compromise.

This module is the pre-registration half of real-user detection: before an
external tool performs a protected action with the bot identity, it records
the intended action here — guild, action, target, the initiating user's id,
and the source — in a store the bot process can read (the container-local
JSON file below; registrations are also mirrored to the guild's DB config
row for durability/audit). The bot then verifies the audit entry against the
registration before treating it as compromise:

- exact match (guild + action + target, unexpired) -> trusted, actor named;
- close but not exact (target mismatch, or recently expired) -> ambiguous:
  the zero-damage runtime holds self-ejection and alerts the owner;
- no registration at all -> unchanged fail-closed compromise handling.

Registrations are one-time and short-lived. They never weaken the marker
path for in-process actions.
"""

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from . import guild_config

_DEFAULT_TTL_SECONDS = 300
_MAX_TTL_SECONDS = 3600
# A registration that expired only moments before the audit entry arrived is
# still evidence a known tool was at work; treat it as ambiguous, not hostile.
_EXPIRED_GRACE_SECONDS = 300
_MIRROR_KEY = "antinuke_external_provenance_v1"
_MIRROR_LIMIT = 50
_LOCK = threading.Lock()


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _store_path() -> Path:
    raw = str(
        os.getenv("DANK_ANTINUKE_EXTERNAL_PROVENANCE_FILE")
        or "data/antinuke_external_provenance.json"
    ).strip()
    return Path(raw or "data/antinuke_external_provenance.json")


def _load_records() -> list[dict[str, Any]]:
    try:
        payload = json.loads(_store_path().read_text(encoding="utf-8"))
    except Exception:
        payload = {}
    records = payload.get("registrations") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        return []
    return [dict(item) for item in records if isinstance(item, Mapping)]


def _write_records(records: list[dict[str, Any]]) -> None:
    path = _store_path()
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(
        json.dumps(
            {"version": 1, "registrations": records},
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _prune(records: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if float(record.get("expires_at") or 0) + _EXPIRED_GRACE_SECONDS > now
    ]


def _normalize_record(record: Mapping[str, Any]) -> dict[str, Any]:
    actions = record.get("actions")
    if not isinstance(actions, list):
        single = str(record.get("action") or "").strip().lower()
        actions = [single] if single else []
    return {
        "nonce": str(record.get("nonce") or "").strip().lower(),
        "guild_id": _safe_int(record.get("guild_id"), 0),
        "actions": [
            str(item).strip().lower() for item in actions if str(item).strip()
        ],
        "target_key": str(record.get("target_key") or "").strip().lower(),
        "actor_id": _safe_int(record.get("actor_id"), 0),
        "source": str(record.get("source") or "external-tool")[:80],
        "job_id": str(record.get("job_id") or "")[:120],
        "created_at": float(record.get("created_at") or 0),
        "expires_at": float(record.get("expires_at") or 0),
    }


def register_external_action(
    guild_id: int,
    action: str,
    *,
    target_key: str = "",
    actor_id: int = 0,
    source: str = "external-tool",
    job_id: str = "",
    ttl_seconds: int = _DEFAULT_TTL_SECONDS,
    nonce: Optional[str] = None,
    now: Optional[float] = None,
) -> str:
    """Pre-register one intended out-of-process protected action.

    Returns the nonce the caller should stamp into the Discord audit-log
    reason as ``[DSA:<nonce>]`` so the bot can bind the audit entry to this
    exact registration. Registering without stamping also works when the
    action, guild, and target all match exactly.
    """

    gid = _safe_int(guild_id, 0)
    action_name = str(action or "").strip().lower()
    if gid <= 0 or not action_name:
        return ""
    current = time.time() if now is None else float(now)
    ttl = max(30, min(_MAX_TTL_SECONDS, int(ttl_seconds)))
    token = str(nonce or "").strip().lower() or secrets.token_hex(12)
    record = _normalize_record(
        {
            "nonce": token,
            "guild_id": gid,
            "actions": [action_name],
            "target_key": str(target_key or "").strip().lower(),
            "actor_id": _safe_int(actor_id, 0),
            "source": str(source or "external-tool"),
            "job_id": str(job_id or ""),
            "created_at": current,
            "expires_at": current + ttl,
        }
    )
    with _LOCK:
        records = _prune(_load_records(), current)
        records.append(record)
        _write_records(records)
    return token


def lookup_by_nonce(
    nonce: str,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    token = str(nonce or "").strip().lower()
    if not token:
        return None
    current = time.time() if now is None else float(now)
    with _LOCK:
        records = _prune(_load_records(), current)
    for record in records:
        normalized = _normalize_record(record)
        if normalized["nonce"] == token:
            return normalized
    return None


def consume_registration(nonce: str) -> Optional[dict[str, Any]]:
    """Remove and return a registration (one-time use)."""

    token = str(nonce or "").strip().lower()
    if not token:
        return None
    with _LOCK:
        records = _load_records()
        kept: list[dict[str, Any]] = []
        found: Optional[dict[str, Any]] = None
        for record in records:
            normalized = _normalize_record(record)
            if normalized["nonce"] == token and found is None:
                found = normalized
                continue
            kept.append(record)
        if found is not None:
            _write_records(kept)
    return found


def _match_state(
    record: Mapping[str, Any],
    guild_id: int,
    action_name: str,
    target_key: str,
    now: float,
) -> str:
    normalized = _normalize_record(record)
    if normalized["guild_id"] != guild_id:
        return "none"
    if action_name not in normalized["actions"]:
        return "none"
    expired = float(normalized["expires_at"]) <= now
    if expired:
        # Recently expired registrations are ambiguity evidence only.
        return "partial"
    if normalized["target_key"] and normalized["target_key"] != target_key:
        return "partial"
    if normalized["target_key"] and not target_key:
        return "partial"
    if not normalized["target_key"] and target_key:
        # Registered without a target but the real action had one: close,
        # not exact. The nonce-stamped path can still bind it precisely.
        return "partial"
    return "exact"


def find_registration(
    guild_id: int,
    action_name: str,
    target_key: str = "",
    *,
    now: Optional[float] = None,
) -> tuple[str, Optional[dict[str, Any]]]:
    """Classify shared-store evidence for an audit entry.

    Returns ("exact", record), ("partial", record), or ("none", None).
    Exact wins over partial when several registrations exist.
    """

    gid = _safe_int(guild_id, 0)
    action = str(action_name or "").strip().lower()
    target = str(target_key or "").strip().lower()
    if gid <= 0 or not action:
        return "none", None
    current = time.time() if now is None else float(now)
    with _LOCK:
        records = _prune(_load_records(), current)
    partial: Optional[dict[str, Any]] = None
    for record in records:
        state = _match_state(record, gid, action, target, current)
        if state == "exact":
            return "exact", _normalize_record(record)
        if state == "partial" and partial is None:
            partial = _normalize_record(record)
    if partial is not None:
        return "partial", partial
    return "none", None


async def mirror_registration(record: Mapping[str, Any]) -> bool:
    """Best-effort DB mirror of a registration into the guild config row.

    The file store is the verification source (it is what the bot can read
    synchronously when an audit entry lands); the mirror keeps an audit
    trail in the same durable store that mirrors the compromise quarantine.
    """

    normalized = _normalize_record(record)
    gid = normalized["guild_id"]
    if gid <= 0 or not normalized["nonce"]:
        return False
    try:
        cfg = await guild_config.get_guild_config(gid, refresh=True)
        raw = cfg.get(_MIRROR_KEY)
        existing: list[Any] = []
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                existing = parsed
        elif isinstance(raw, list):
            existing = list(raw)
        kept = [
            item
            for item in existing
            if not (
                isinstance(item, Mapping)
                and str(item.get("nonce") or "").strip().lower()
                == normalized["nonce"]
            )
        ]
        kept.append(normalized)
        await guild_config.upsert_guild_config(
            gid,
            {_MIRROR_KEY: json.dumps(kept[-_MIRROR_LIMIT:], separators=(",", ":"))},
        )
        return True
    except Exception:
        return False


async def register_external_action_mirrored(
    guild_id: int,
    action: str,
    **kwargs: Any,
) -> str:
    """Register in the file store and mirror to the DB; returns the nonce."""

    nonce = register_external_action(guild_id, action, **kwargs)
    if nonce:
        record = lookup_by_nonce(nonce)
        if record is not None:
            await mirror_registration(record)
    return nonce


__all__ = [
    "consume_registration",
    "find_registration",
    "lookup_by_nonce",
    "mirror_registration",
    "register_external_action",
    "register_external_action_mirrored",
]


if __name__ == "__main__":
    # Operator/tooling entry point, e.g. from inside the bot container:
    #   python -m stoney_verify.anti_nuke_external_provenance \
    #       --guild 123 --action channel_delete --target-key id:456 \
    #       --actor 789 --source external-tool
    # Prints the nonce to stamp into the Discord audit-log reason as
    # [DSA:<nonce>] on the request that performs the action.
    import argparse

    parser = argparse.ArgumentParser(
        description="Pre-register an out-of-process protected action."
    )
    parser.add_argument("--guild", type=int, required=True)
    parser.add_argument("--action", required=True)
    parser.add_argument("--target-key", default="")
    parser.add_argument("--actor", type=int, default=0)
    parser.add_argument("--source", default="external-tool")
    parser.add_argument("--job-id", default="")
    parser.add_argument("--ttl", type=int, default=_DEFAULT_TTL_SECONDS)
    args = parser.parse_args()
    print(
        register_external_action(
            args.guild,
            args.action,
            target_key=args.target_key,
            actor_id=args.actor,
            source=args.source,
            job_id=args.job_id,
            ttl_seconds=args.ttl,
        )
    )
