from __future__ import annotations

"""Canonical per-guild verification-mode policy.

Public Dank Shield servers may enable Simple Verify, Voice Verify, or an
allowlisted ID/Web verification flow. The persisted setup-service state is the
authority for whether Simple Verify is actually enabled; legacy mode aliases
are accepted only when no specialized service or explicit Simple Verify switch
contradicts them.
"""

import os
from typing import Any, Mapping, Optional

DEFAULT_ID_VERIFY_ALLOWED_GUILD_IDS: frozenset[int] = frozenset({1357215261001912320})
DEFAULT_ID_VERIFY_ALLOWED_GUILD_NAMES: frozenset[str] = frozenset()
BASIC_VERIFY_CUSTOM_ID = "dank:basic_verify:v1"
BASIC_VERIFY_FOOTER = "Dank Shield Basic Verify"
LEGACY_BASIC_VERIFY_FOOTERS = ("dank_shield:basic_verify:v1",)

_ID_MODE_VALUES: frozenset[str] = frozenset(
    {
        "id",
        "id_check",
        "id_verify",
        "identity",
        "identity_verify",
        "website",
        "web",
        "web_verify",
        "upload_id",
        "id_web",
        "id_web_verify",
        "id_voice_check",
        "id_voice",
    }
)
_VOICE_MODE_VALUES: frozenset[str] = frozenset(
    {
        "voice_check",
        "voice",
        "vc",
        "vc_verify",
        "voice_verify",
        "id_voice_check",
        "id_voice",
    }
)
_BASIC_MODE_VALUES: frozenset[str] = frozenset(
    {
        "basic_verify",
        "basic_button",
        "basic_button_verify",
        "simple_verify",
        "public_basic",
        "button_verify",
    }
)
_BASIC_SWITCH_KEYS: tuple[str, ...] = (
    "basic_verify_enabled",
    "basic_button_verify_enabled",
)
_MODE_KEYS: tuple[str, ...] = (
    "verification_mode",
    "verify_mode",
    "verification_flow",
    "setup_type",
    "setup_choice",
    "setup_mode",
    "verification_panel_style",
)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        text = str(value).strip()
        if not text or text.lower() in {"none", "null"}:
            return int(default)
        return int(text)
    except Exception:
        return int(default)


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else str(default or "")
    except Exception:
        return str(default or "")


def _cfg_value(cfg: Any, key: str, default: Any = None) -> Any:
    try:
        value = getattr(cfg, key, None)
        if value is not None:
            return value
    except Exception:
        pass
    try:
        if hasattr(cfg, "get"):
            value = cfg.get(key)
            if value is not None:
                return value
    except Exception:
        pass
    for bucket in ("settings", "config", "metadata", "meta"):
        try:
            nested = getattr(cfg, bucket, None)
            if isinstance(nested, Mapping) and nested.get(key) is not None:
                return nested.get(key)
        except Exception:
            pass
        try:
            if hasattr(cfg, "get"):
                nested = cfg.get(bucket)
                if isinstance(nested, Mapping) and nested.get(key) is not None:
                    return nested.get(key)
        except Exception:
            pass
    return default


def _env_id_set(name: str) -> set[int]:
    raw = os.getenv(name, "")
    out: set[int] = set()
    for part in str(raw or "").replace(";", ",").split(","):
        value = _safe_int(part, 0)
        if value > 0:
            out.add(value)
    return out


def _env_name_set(name: str) -> set[str]:
    raw = os.getenv(name, "")
    out: set[str] = set()
    for part in str(raw or "").replace(";", ",").split(","):
        text = _safe_str(part).lower()
        if text:
            out.add(text)
    return out


def _normalized_mode(value: Any) -> str:
    mode = _safe_str(value).lower()
    for separator in ("-", " ", "/", "+"):
        mode = mode.replace(separator, "_")
    while "__" in mode:
        mode = mode.replace("__", "_")
    return mode.strip("_")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return _safe_str(value).lower() in {"1", "true", "yes", "y", "on", "enabled"}


def _explicit_basic_switch(cfg: Any) -> Optional[bool]:
    for key in _BASIC_SWITCH_KEYS:
        value = _cfg_value(cfg, key, None)
        if value is not None:
            return _truthy(value)
    return None


def _service_state(cfg: Any) -> Any:
    # Import lazily so this policy module remains lightweight and does not create
    # a setup import cycle for callers that only need allowlist helpers.
    from ..setup_service_state import service_state_from_config

    return service_state_from_config(cfg)


def id_verify_allowed_guild_ids() -> set[int]:
    configured = _env_id_set("DANK_ID_VERIFY_ALLOWED_GUILD_IDS")
    configured |= _env_id_set("ID_VERIFY_ALLOWED_GUILD_IDS")
    return set(DEFAULT_ID_VERIFY_ALLOWED_GUILD_IDS) | configured


def id_verify_allowed_guild_names() -> set[str]:
    # Name matching is opt-in only through env. The built-in safety policy is ID-only.
    configured = _env_name_set("DANK_ID_VERIFY_ALLOWED_GUILD_NAMES")
    configured |= _env_name_set("ID_VERIFY_ALLOWED_GUILD_NAMES")
    return set(DEFAULT_ID_VERIFY_ALLOWED_GUILD_NAMES) | configured


def guild_id(guild: Any) -> int:
    return _safe_int(getattr(guild, "id", 0), 0)


def guild_name(guild: Any) -> str:
    return _safe_str(getattr(guild, "name", "")).lower()


def id_verify_allowed_for_guild(guild: Any, cfg: Any = None) -> bool:
    gid = guild_id(guild)
    if gid > 0 and gid in id_verify_allowed_guild_ids():
        return True
    name = guild_name(guild)
    if name and name in id_verify_allowed_guild_names():
        return True

    # Do not allow a random guild_config field to enable ID verification outside
    # the allowlist. That prevents public servers from accidentally inheriting an
    # old legacy single-server web panel.
    _ = cfg
    return False


def config_requests_id_verify(cfg: Any) -> bool:
    """Recognize every canonical and persisted setup representation of ID mode."""
    for key in _MODE_KEYS:
        if _normalized_mode(_cfg_value(cfg, key)) in _ID_MODE_VALUES:
            return True

    for key in (
        "id_verify_enabled",
        "id_web_verify_enabled",
        "identity_verify_enabled",
        "website_verify_enabled",
        "require_id_verify",
        "verification_requires_id",
    ):
        if _truthy(_cfg_value(cfg, key, None)):
            return True
    return False


def config_requests_voice_verify(cfg: Any) -> bool:
    """Recognize current and historical persisted Voice Verify representations."""
    for key in _MODE_KEYS:
        if _normalized_mode(_cfg_value(cfg, key)) in _VOICE_MODE_VALUES:
            return True

    for key in (
        "voice_verification_enabled",
        "vc_verify_enabled",
        "voice_verify_enabled",
        "enable_vc_verify",
        "verification_allows_voice",
    ):
        if _truthy(_cfg_value(cfg, key, None)):
            return True
    return False


def _legacy_basic_mode_requested(cfg: Any, state: Any) -> bool:
    """Preserve old Basic Verify configs without overriding newer service truth."""
    explicit = _explicit_basic_switch(cfg)
    if explicit is not None:
        return bool(explicit)

    # Specialized persisted services and legacy specialized mode strings are
    # authoritative. A stale aggregate verification flag must never turn Voice
    # or ID verification back into one-click Basic Verify.
    if bool(getattr(state, "voice_verify", False) or getattr(state, "id_verify", False)):
        return False
    if config_requests_voice_verify(cfg) or config_requests_id_verify(cfg):
        return False

    for key in _MODE_KEYS:
        if _normalized_mode(_cfg_value(cfg, key)) in _BASIC_MODE_VALUES:
            return True
    return False


def basic_verify_allowed_for_guild(guild: Any, cfg: Any = None) -> bool:
    """Return whether one-click Basic Verify may grant access in this guild.

    Any persisted ID/Web request blocks Basic Verify so an unavailable protected
    ID flow can never silently downgrade into one-click role access. Otherwise
    an explicit Simple Verify switch is authoritative, allowing intentional
    Simple + Voice configurations while preserving Voice-only separation.
    """
    if config_requests_id_verify(cfg):
        return False

    explicit = _explicit_basic_switch(cfg)
    if explicit is not None:
        return bool(explicit)

    state = _service_state(cfg)
    if config_requests_voice_verify(cfg) or bool(getattr(state, "voice_verify", False)):
        return False
    if bool(getattr(state, "simple_verify", False)):
        return True
    return _legacy_basic_mode_requested(cfg, state)


def reminder_path_available_for_guild(guild: Any, cfg: Any = None) -> bool:
    """Return whether unverified reminders may run in this guild.

    Reminders exist to move pending members through whatever verification
    path the guild actually offers: Basic Verify, or ID Verify when the
    guild both requests it and is on the ID-verify allowlist. An ID request
    without allowlist access leaves no working path, so reminders stay off
    there instead of pointing members at a flow that cannot complete.
    """
    if basic_verify_allowed_for_guild(guild, cfg):
        return True
    return bool(
        config_requests_id_verify(cfg) and id_verify_allowed_for_guild(guild, cfg)
    )


def effective_verification_mode(guild: Any, cfg: Any = None) -> str:
    """Resolve the primary access-verification mode for policy consumers.

    ``basic_button`` means Basic Verify may grant access. ``id_verify`` is the
    protected allowlisted ID/ticket path. ``voice_verify`` means Voice Verify is
    enabled without Simple Verify. ``disabled`` means no Basic/ID/Voice access
    verification mode is currently authorized.
    """
    if config_requests_id_verify(cfg) and id_verify_allowed_for_guild(guild, cfg):
        return "id_verify"

    state = _service_state(cfg)
    if basic_verify_allowed_for_guild(guild, cfg):
        return "basic_button"
    if bool(getattr(state, "voice_verify", False)) or config_requests_voice_verify(cfg):
        return "voice_verify"
    return "disabled"


def basic_verify_disabled_reason(guild: Any, cfg: Any = None) -> str:
    if basic_verify_allowed_for_guild(guild, cfg):
        return ""

    id_requested = config_requests_id_verify(cfg)
    if id_requested and id_verify_allowed_for_guild(guild, cfg):
        return (
            "This server uses protected ID/Web verification. Use the configured "
            "verification ticket and staff approval flow instead of Basic Verify."
        )

    state = _service_state(cfg)
    if bool(getattr(state, "voice_verify", False)) or config_requests_voice_verify(cfg):
        return (
            "This server uses Voice Verify without Simple Verify. Use the configured "
            "verification ticket/voice flow instead of the Basic Verify button."
        )

    if id_requested:
        return id_verify_disabled_reason(guild, cfg)

    return (
        "Basic Button Verification is not enabled for this server. "
        "Staff can enable Simple Verify from `/dank setup` if that is the intended access flow."
    )


def id_verify_disabled_reason(guild: Any, cfg: Any = None) -> str:
    if id_verify_allowed_for_guild(guild, cfg):
        return ""
    gid = guild_id(guild)
    name = getattr(guild, "name", "this server")
    return (
        f"ID verification is not enabled for {name} (`{gid}`). "
        "Choose an available verification mode in `/dank setup`; Dank Shield will not silently downgrade a protected ID request to Basic Verify."
    )


__all__ = [
    "BASIC_VERIFY_CUSTOM_ID",
    "BASIC_VERIFY_FOOTER",
    "LEGACY_BASIC_VERIFY_FOOTERS",
    "DEFAULT_ID_VERIFY_ALLOWED_GUILD_IDS",
    "basic_verify_allowed_for_guild",
    "basic_verify_disabled_reason",
    "config_requests_id_verify",
    "config_requests_voice_verify",
    "effective_verification_mode",
    "id_verify_allowed_for_guild",
    "id_verify_disabled_reason",
]
