from __future__ import annotations

"""Join-gate enforcement (remainders R3, 2026-12-31): settings + decisions.

Settings live in the canonical guild config under ``join_gate_v1`` —
the one source of truth. Dank already scores every joining member
(``assess_member_join_risk`` in the join flow); this gate is the
optional enforcement layer on top of that score:

* ``off`` (default) — nothing changes; Dank still scores and alerts
  exactly as today.
* ``flag`` — a member at or above the threshold is reported to the
  mod log and left alone.
* ``kick`` / ``ban`` — a member at or above the threshold is kicked
  or banned on join, and the action is reported to the mod log.

The default is OFF, so enabling this is always a deliberate choice.
"""

from dataclasses import dataclass
from typing import Any, Mapping, Optional

SETTINGS_KEY = "join_gate_v1"
MODES = ("off", "flag", "kick", "ban")
DEFAULT_MODE = "off"
DEFAULT_THRESHOLD = 70
THRESHOLD_MIN = 1
THRESHOLD_MAX = 100


@dataclass(frozen=True)
class JoinGateSettings:
    mode: str = DEFAULT_MODE
    threshold: int = DEFAULT_THRESHOLD


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def parse_settings(raw: Any) -> JoinGateSettings:
    if not isinstance(raw, Mapping):
        return JoinGateSettings()
    mode = str(raw.get("mode") or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        mode = DEFAULT_MODE
    return JoinGateSettings(
        mode=mode,
        threshold=_bounded_int(raw.get("threshold"), DEFAULT_THRESHOLD, THRESHOLD_MIN, THRESHOLD_MAX),
    )


def settings_payload(settings: JoinGateSettings) -> dict[str, Any]:
    return {
        "mode": str(settings.mode),
        "threshold": int(settings.threshold),
    }


def settings_from_config(config: Mapping[str, Any] | None) -> JoinGateSettings:
    if not isinstance(config, Mapping):
        return JoinGateSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def extract_score(risk_profile: Any) -> int:
    """Risk score from a join risk profile, bounded 0–100.

    Prefers ``risk_score`` (the canonical key), falls back to
    ``score``; anything unusable reads as 0 (no action).
    """
    if not isinstance(risk_profile, Mapping):
        return 0
    for key in ("risk_score", "score"):
        value = risk_profile.get(key)
        if value is None:
            continue
        try:
            return max(0, min(100, int(value)))
        except (TypeError, ValueError):
            continue
    return 0


def decide(score: Any, settings: JoinGateSettings) -> Optional[str]:
    """The action to take for ``score`` under ``settings``, or None.

    None when the gate is off or the score is below the threshold;
    otherwise the configured mode (``flag`` / ``kick`` / ``ban``).
    """
    if settings.mode not in MODES or settings.mode == "off":
        return None
    try:
        value = int(score)
    except (TypeError, ValueError):
        return None
    if value < int(settings.threshold):
        return None
    return settings.mode


__all__ = [
    "DEFAULT_MODE", "DEFAULT_THRESHOLD", "MODES", "SETTINGS_KEY",
    "THRESHOLD_MAX", "THRESHOLD_MIN", "JoinGateSettings", "decide",
    "extract_score", "parse_settings", "settings_from_config",
    "settings_payload",
]
