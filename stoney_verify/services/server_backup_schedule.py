from __future__ import annotations

"""Scheduled automatic structure backups (deepening Slice 7).

Settings live in the canonical guild config under
``server_backup_schedule_v1`` — the one source of truth — as
``{enabled, interval, last_run_at}`` where interval is ``daily`` or
``weekly``. The schedule worker (``server_backup_schedule_runtime``)
checks every hour; a guild is due when it has never run or its last
run is at least the interval old. Automatic backups are structure
only (no message history), labelled "Automatic backup", created by
the bot (created_by 0), and land in the same 10-per-guild rotation
as manual ones — pinned backups are protected from that rotation.
Turning the schedule on is a manager action on the backups panel
(the membership gate lives on that panel's actions, as with manual
creation); the worker itself never re-gates.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

SETTINGS_KEY = "server_backup_schedule_v1"
INTERVALS = ("daily", "weekly")
_INTERVAL_DELTAS = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}
AUTO_LABEL = "Automatic backup"


@dataclass(frozen=True)
class BackupSchedule:
    enabled: bool = False
    interval: str = "daily"
    last_run_at: Optional[datetime] = None

    def is_due(self, now: datetime) -> bool:
        if not self.enabled:
            return False
        if self.last_run_at is None:
            return True
        return now - self.last_run_at >= _INTERVAL_DELTAS.get(self.interval, timedelta(days=1))


def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def parse_schedule(raw: Any) -> BackupSchedule:
    if not isinstance(raw, Mapping):
        return BackupSchedule()
    interval = str(raw.get("interval") or "daily").strip().lower()
    if interval not in INTERVALS:
        interval = "daily"
    return BackupSchedule(
        enabled=raw.get("enabled") is True,
        interval=interval,
        last_run_at=_parse_ts(raw.get("last_run_at")),
    )


def schedule_from_config(config: Mapping[str, Any] | None) -> BackupSchedule:
    if not isinstance(config, Mapping):
        return BackupSchedule()
    return parse_schedule(config.get(SETTINGS_KEY))


def schedule_payload(schedule: BackupSchedule) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": bool(schedule.enabled),
        "interval": str(schedule.interval),
    }
    if schedule.last_run_at is not None:
        payload["last_run_at"] = schedule.last_run_at.astimezone(timezone.utc).isoformat()
    return payload


__all__ = [
    "AUTO_LABEL", "INTERVALS", "SETTINGS_KEY", "BackupSchedule",
    "parse_schedule", "schedule_from_config", "schedule_payload",
]
