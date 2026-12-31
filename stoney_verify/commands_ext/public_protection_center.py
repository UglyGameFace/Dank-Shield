from __future__ import annotations

"""Unified public protection center.

This is the production-facing safety surface. It intentionally keeps Automod
(content filtering) and Spam Guard (behavior/rate protection) as separate engines
under the hood, while exposing one simple /dank protection command to guild
owners.
"""

import asyncio
import dataclasses
import os
import re
import unicodedata
from typing import Any, Awaitable, Callable, Mapping

import discord

from ..panel_lifecycle import PRIVATE_MENU_TTL_SECONDS
from ..ui.picker import DankChannelSelect, DankPickerView, DankRoleSelect, make_choice
from .. import anti_nuke as anti_nuke_service
from .. import panic_mode_runtime
from ..services import join_gate_service, security_depth_service

from ..guild_config import get_cached_guild_config, get_guild_config, invalidate_guild_config, upsert_guild_config
from ..interaction_guard import log_interaction_failure, run_guarded_interaction, safe_send_interaction
from ..settings_registry import (
    SPAM_GUARD_PRESETS,
    invite_shield_enabled as _registry_invite_shield_enabled,
    link_shield_enabled as _registry_link_shield_enabled,
)
from ..security_stats import (
    SECURITY_STATS_ENABLED_KEY,
    refresh_security_stats_display,
)
from .public_setup_group import _require_setup_permission, dank_group

_ATTACHED = False

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
SPACE_RE = re.compile(r"\s+")
MAX_FILTER_PACK_IMPORT_TERMS = 700
MAX_FILTER_PACK_CHARS = 22000

LEET_MAP = str.maketrans(
    {
        "@": "a",
        "4": "a",
        "0": "o",
        "1": "i",
        "!": "i",
        "|": "i",
        "3": "e",
        "5": "s",
        "$": "s",
        "7": "t",
        "+": "t",
        "8": "b",
        "9": "g",
        "6": "g",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "у": "y",
        "к": "k",
        "м": "m",
        "н": "h",
        "т": "t",
    }
)

AUTOMOD_PRESETS: dict[str, dict[str, Any]] = {
    "off": {
        "automod_enabled": False,
        "automod_block_invites": False,
        "automod_block_links": False,
        "automod_max_mentions": 0,
        "automod_caps_ratio": 0,
        "automod_max_custom_emojis": 0,
        "automod_link_policy": "allow_links",
        "automod_preset": "off",
    },
    "safe": {
        "automod_enabled": True,
        "automod_block_invites": True,
        "automod_block_links": False,
        "automod_max_mentions": 8,
        "automod_caps_ratio": 0.85,
        "automod_max_custom_emojis": 14,
        "automod_link_policy": "invite_shield",
        "automod_preset": "safe",
    },
    "strict": {
        "automod_enabled": True,
        "automod_block_invites": True,
        "automod_block_links": True,
        "automod_max_mentions": 5,
        "automod_caps_ratio": 0.75,
        "automod_max_custom_emojis": 10,
        "automod_link_policy": "link_lockdown",
        "automod_preset": "strict",
    },
}

SPAM_PRESETS: dict[str, dict[str, Any]] = SPAM_GUARD_PRESETS


SPAM_MODE_LABELS = {
    "log_only": "Alert Only",
    "delete_only": "Delete Messages",
    "timeout": "Timeout User",
    "quarantine": "Quarantine + Restore",
    "kick": "Kick User",
    "ban": "Ban User",
}

PROTECTION_ERROR_GUIDANCE = (
    "Nothing was changed unless the success message says it was. Reopen `/dank protection`, "
    "press Refresh, and check `/dank diagnostics` with the Error ID if it repeats."
)

STRICT_LOCKDOWN_KEY = "antinuke_strict_lockdown"


def _protection_panel_load_timeout_seconds() -> float:
    """Bound Protection's read-only live-state load without guild-specific tuning."""
    try:
        raw = float(
            str(
                os.getenv("DANK_PROTECTION_PANEL_LOAD_TIMEOUT_SECONDS", "4")
                or "4"
            ).strip()
        )
    except Exception:
        raw = 4.0
    return max(1.0, min(raw, 15.0))


PROTECTION_FINAL_EDIT_TIMEOUT_SECONDS = 5.0


def _embed_field_text(value: Any, *, limit: int = 1024) -> str:
    """Keep dynamic embed fields within Discord's documented field-value limit."""
    text = str(value or "")
    safe_limit = max(1, int(limit))
    if len(text) <= safe_limit:
        return text
    if safe_limit == 1:
        return "…"
    return text[: safe_limit - 1] + "…"


def _clean_filter_item(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = ZERO_WIDTH_RE.sub("", text)
    text = text.replace(",", " ")
    text = SPACE_RE.sub(" ", text).strip().casefold()
    return text


def _csv_items(value: Any) -> list[str]:
    raw = str(value or "")
    out: list[str] = []
    for chunk in raw.replace("\n", ",").split(","):
        item = _clean_filter_item(chunk)
        if item and item not in out:
            out.append(item)
    return out


def _merge_imported_filter_terms(existing_value: Any, raw_terms: Any) -> tuple[list[str], int, int]:
    """Merge vetted line-delimited terms into the canonical Automod filter list."""

    existing = _csv_items(existing_value)
    seen = set(existing)
    imported: list[str] = []
    skipped = 0

    for raw in str(raw_terms or "").splitlines():
        item = _clean_filter_item(raw)
        if not item or len(item) < 2 or len(item) > 80 or item in seen:
            skipped += 1
            continue

        trial = existing + imported + [item]
        if len(",".join(trial)) > MAX_FILTER_PACK_CHARS:
            break

        imported.append(item)
        seen.add(item)
        if len(imported) >= MAX_FILTER_PACK_IMPORT_TERMS:
            break

    return existing + imported, len(imported), skipped


def _parse_csvish_codes(value: Any) -> list[str]:
    out: list[str] = []
    for chunk in re.split(r"[\s,;]+", str(value or "")):
        code = chunk.strip().strip("/")
        code = code.replace("https://discord.gg/", "").replace("http://discord.gg/", "")
        code = code.replace("https://discord.com/invite/", "").replace("http://discord.com/invite/", "")
        code = re.sub(r"[^A-Za-z0-9-]+", "", code)[:32]
        if code and code not in out:
            out.append(code)
    return out


def _parse_antinuke_id_list(value: Any, *, limit: int = 100) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()

    for match in re.findall(r"\d{5,25}", str(value or "")):
        try:
            item = int(match)
        except Exception:
            continue

        if item <= 0 or item in seen:
            continue

        seen.add(item)
        out.append(item)

        if len(out) >= limit:
            break

    return out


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
    try:
        for bucket in ("settings", "config", "metadata", "meta"):
            nested = getattr(cfg, bucket, None)
            if isinstance(nested, Mapping) and nested.get(key) is not None:
                return nested.get(key)
    except Exception:
        pass
    try:
        if hasattr(cfg, "get"):
            for bucket in ("settings", "config", "metadata", "meta"):
                nested = cfg.get(bucket)
                if isinstance(nested, Mapping) and nested.get(key) is not None:
                    return nested.get(key)
    except Exception:
        pass
    return default


def _cfg_bool(cfg: Any, key: str, default: bool = False) -> bool:
    raw = _cfg_value(cfg, key, default)
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "y", "on", "enabled"}


def _antinuke_health_message(prefix: str, missing: list[str], *, strict: bool) -> str:
    items = [str(item) for item in missing if str(item).strip()]
    message = prefix + " **" + "; ".join(items) + "**."
    strict_items = [item for item in items if item.startswith("Strict Lockdown:")]
    bot_items = [item for item in items if item not in strict_items]

    if strict_items:
        message += (
            "\n\n**Strict Lockdown** is the blocker here. Normal **Contain** can remain "
            "enabled with staff permissions; Strict Lockdown requires removing the listed "
            "delegated authority first."
        )
    if bot_items:
        message += (
            "\n\nThese remaining items are Dank Shield containment/readiness requirements. "
            "Fix only the items actually listed above; **Administrator is not required**."
        )
    elif strict and not strict_items:
        message += "\n\nStrict Lockdown has no delegated-authority blocker."
    return message


def _cfg_int(cfg: Any, key: str, default: int = 0) -> int:
    try:
        raw = _cfg_value(cfg, key, default)
        if raw is None or isinstance(raw, bool):
            return int(default)
        return int(float(str(raw).strip()))
    except Exception:
        return int(default)


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(float(str(value).strip()))
    except Exception:
        parsed = int(default)
    return max(int(minimum), min(int(maximum), parsed))


def _normalize_for_filter(value: Any, *, compact: bool) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = ZERO_WIDTH_RE.sub("", text).translate(LEET_MAP)
    out: list[str] = []
    last_space = False
    for ch in text:
        if ch.isalnum():
            out.append(ch)
            last_space = False
        elif not compact and not last_space:
            out.append(" ")
            last_space = True
    normalized = "".join(out).strip()
    return normalized if not compact else normalized.replace(" ", "")


def _bad_word_hit(content: str, bad_words: list[str]) -> str | None:
    raw_lower = str(content or "").casefold()
    normalized_spaced = _normalize_for_filter(content, compact=False)
    normalized_compact = _normalize_for_filter(content, compact=True)
    for word in bad_words:
        token = _clean_filter_item(word)
        if len(token) < 2:
            continue
        token_spaced = _normalize_for_filter(token, compact=False)
        token_compact = _normalize_for_filter(token, compact=True)
        if not token_compact:
            continue
        if " " in token:
            if token in raw_lower or token_spaced in normalized_spaced or token_compact in normalized_compact:
                return token
            continue
        if len(token_compact) <= 2:
            try:
                if re.search(r"(?<!\w)" + re.escape(token_compact) + r"(?!\w)", normalized_spaced):
                    return token
            except Exception:
                pass
            continue
        if token_compact in normalized_compact:
            return token
    return None


async def _load_spam_settings(guild_id: int) -> tuple[dict[str, Any], str]:
    try:
        from stoney_verify.spam_guard import get_spam_settings

        settings = await get_spam_settings(int(guild_id))
        return dict(settings or {}), "loaded"
    except Exception as exc:
        return {"enabled": False, "mode": "unknown"}, f"unavailable:{type(exc).__name__}"


async def _save_spam_settings(guild_id: int, patch: dict[str, Any], member: discord.Member | None) -> tuple[dict[str, Any], bool]:
    try:
        from stoney_verify.spam_guard import save_spam_settings

        settings, persisted = await save_spam_settings(int(guild_id), dict(patch), updated_by=member)
        _invalidate_invite_policy_cache(int(guild_id))
        return dict(settings or {}), bool(persisted)
    except Exception:
        return dict(patch), False


def _invalidate_invite_policy_cache(guild_id: int) -> None:
    """Make invite blocker changes live immediately."""
    try:
        from stoney_verify.invite_policy_engine import invalidate_invite_policy

        invalidate_invite_policy(int(guild_id))
    except Exception:
        pass


def _invite_shield_enabled_for_ui(cfg: Any, spam: dict[str, Any] | None = None) -> bool:
    return _registry_invite_shield_enabled(cfg, spam)


def _link_shield_enabled_for_ui(cfg: Any, spam: dict[str, Any] | None = None) -> bool:
    return _registry_link_shield_enabled(cfg, spam)


async def _save_automod(guild_id: int, updates: dict[str, Any]) -> Any:
    saved = await upsert_guild_config(int(guild_id), dict(updates))
    invalidate_guild_config(int(guild_id))
    _invalidate_invite_policy_cache(int(guild_id))
    return saved


async def _send_ephemeral(interaction: discord.Interaction, content: str = "", **kwargs: Any) -> None:
    await safe_send_interaction(interaction, content=content, ephemeral=True, action_name="protection.ephemeral", **kwargs)


async def _require_antinuke_owner(interaction: discord.Interaction) -> bool:
    """Keep AntiNuke's disarm/trust/threshold controls at the guild-owner root."""

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return False

    user_id = int(getattr(interaction.user, "id", 0) or 0)
    if user_id != int(getattr(guild, "owner_id", 0) or 0):
        await _send_ephemeral(
            interaction,
            "❌ Only the **server owner** can change AntiNuke status, response mode, trust lists, or detection thresholds. "
            "This prevents a compromised delegated admin from disarming server protection before an attack.",
        )
        return False

    return True


async def _guard_protection_action(
    interaction: discord.Interaction,
    action_name: str,
    action: Callable[[], Awaitable[None]],
    *,
    defer: bool = True,
) -> None:
    await run_guarded_interaction(
        interaction,
        action,
        defer=defer,
        ephemeral=True,
        action_name=action_name,
        error_title="❌ Protection action failed safely",
        error_guidance=PROTECTION_ERROR_GUIDANCE,
    )


def _link_policy_label(cfg: Any) -> str:
    block_links = _cfg_bool(cfg, "automod_block_links", False)
    block_invites = _cfg_bool(cfg, "automod_block_invites", False)
    if block_links:
        return "🔒 Link Lockdown — blocks all external links and Discord invites"
    if block_invites:
        return "🛡️ Invite Shield — blocks Discord invite links to other/bad servers"
    return "⚪ Links allowed — no invite/link blocking"


def _invite_delete_health(guild: discord.Guild, channel: Any | None) -> str:
    """Describe whether live Invite Shield can delete messages here."""

    me = getattr(guild, "me", None)
    if me is None:
        return "⚠️ bot member unavailable"

    perms = None
    try:
        permissions_for = getattr(channel, "permissions_for", None)
        if callable(permissions_for):
            perms = permissions_for(me)
    except Exception:
        perms = None
    if perms is None:
        perms = getattr(me, "guild_permissions", None)

    if perms is None:
        return "⚠️ permissions unavailable"
    if bool(getattr(perms, "administrator", False)):
        return "✅ ready (Administrator)"

    missing: list[str] = []
    if not bool(getattr(perms, "view_channel", False)):
        missing.append("View Channel")
    if not bool(getattr(perms, "manage_messages", False)):
        missing.append("Manage Messages")
    if missing:
        return "❌ missing " + ", ".join(missing)
    return "✅ ready"


# Visible panel controls and the details they explain stay grouped together.
# Existing mutation callbacks remain authoritative; no feature is retired.
_PROTECTION_SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("overview", "Overview", "See current protections and choose a preset"),
    ("links", "Links & Invites", "Control unwanted links and invite spam"),
    ("filters", "Content Filters", "Manage Automod words and test matching"),
    ("spam", "Spam Guard", "Manage rate limits and spam response"),
    ("antinuke", "AntiNuke", "Control destructive-action detection and recovery"),
    ("raid", "Raid, Panic & Honeypot", "Acting raid mode, panic automation and the trap channel"),
    ("tools", "Other Tools", "Open voice safety and server counters"),
)

_PROTECTION_SECTION_BUTTONS = {
    "overview": ("safe", "strict", "off"),
    "links": ("block_invites", "block_links", "allow_links", "invite_settings"),
    "filters": ("add_filter", "import_pack", "test"),
    "spam": ("edit_spamguard",),
    "antinuke": (
        "antinuke_toggle", "antinuke_mode", "antinuke_strict_lockdown",
        "antinuke_trusted", "antinuke_thresholds", "antinuke_preset",
        "antinuke_restore_member", "panic_mode",
    ),
    "raid": (
        "panic_auto", "panic_auto_lift", "raid_mode",
        "raid_settings", "honeypot",
        "join_gate", "join_gate_score",
    ),
    "tools": ("voice_safety", "live_stats"),
}

_PROTECTION_BUTTON_SECTIONS = {
    "dank_protection:" + button: section
    for section, buttons in _PROTECTION_SECTION_BUTTONS.items()
    for button in buttons
}


def _protection_section_for_interaction(interaction: discord.Interaction) -> str:
    data = getattr(interaction, "data", None)
    custom_id = data.get("custom_id", "") if isinstance(data, dict) else ""
    return _PROTECTION_BUTTON_SECTIONS.get(str(custom_id), "overview")


def _protection_embed(
    guild: discord.Guild,
    cfg: Any,
    spam: dict[str, Any],
    spam_source: str,
    *,
    channel: Any | None = None,
    load_warning: str = "",
    section: str = "overview",
) -> discord.Embed:
    """One mobile-sized section; details remain accessible, not truncated away."""
    if section not in _PROTECTION_SECTION_BUTTONS:
        section = "overview"
    automod_on = _cfg_bool(cfg, "automod_enabled", False)
    spam_on = bool(spam.get("enabled"))
    antinuke = anti_nuke_service.normalize_antinuke_settings(cfg)
    embed = discord.Embed(
        title=f"🛡️ Protection • {next(label for key, label, _ in _PROTECTION_SECTIONS if key == section)}",
        color=discord.Color.green() if automod_on and spam_on else discord.Color.gold(),
    )
    if section == "overview":
        embed.description = (
            "**Your protection at a glance**\n"
            f"Automod: **{'On' if automod_on else 'Off'}**  •  "
            f"Spam Guard: **{'On' if spam_on else 'Off'}**\n"
            f"AntiNuke: **{'On' if antinuke['antinuke_enabled'] else 'Off'}**  •  "
            f"Links: **{_link_policy_label(cfg)}**\n\n"
            "Choose a section for its settings. **Safe** is the recommended "
            "starting preset; Strict and Off change protection."
        )
    elif section == "links":
        embed.description = "Manage invite spam and links. Only this section's controls are shown."
        embed.add_field(
            name="Current rules",
            value=(
                f"Invites: **{'Blocked' if _cfg_bool(cfg, 'automod_block_invites', False) else 'Allowed'}**\n"
                f"Other links: **{'Blocked' if _cfg_bool(cfg, 'automod_block_links', False) else 'Allowed'}**\n"
                f"**Live delete access here:** {_invite_delete_health(guild, channel)}"
            ),
            inline=False,
        )
        embed.add_field(
            name="How it works",
            value="Invite Blocker changes Discord invites; Link Shield changes all URLs. "
                  "Invite Settings controls exceptions and special cases.\n"
                  "**Modern app cards:** visible Components V2 text is checked; "
                  "generated previews and support URLs are excluded.",
            inline=False,
        )
    elif section == "filters":
        bad_words = _csv_items(_cfg_value(cfg, "automod_bad_words", ""))
        embed.description = "Build content rules and test them before enabling stricter enforcement."
        embed.add_field(
            name="Automod filters",
            value=(
                f"Enabled: **{'Yes' if automod_on else 'No'}**\n"
                f"Preset: **{_cfg_value(cfg, 'automod_preset', 'custom') or 'custom'}**\n"
                f"Bad-word rules: **{len(bad_words)}**  •  "
                f"Max mentions: **{_cfg_int(cfg, 'automod_max_mentions', 0) or 'Off'}**"
            ),
            inline=False,
        )
    elif section == "spam":
        embed.description = "Adjust rapid messages, repeated content and the response to spam."
        embed.add_field(
            name="Spam Guard status",
            value=(
                f"Enabled: **{'Yes' if spam_on else 'No'}**\n"
                f"Response: **{spam.get('mode', 'unknown')}**  •  "
                f"Window: **{spam.get('window_seconds', '—')}s**\n"
                f"Messages: **{spam.get('message_threshold', '—')}**  •  "
                f"Duplicates: **{spam.get('duplicate_threshold', '—')}**\n"
                f"Invite threshold: **{spam.get('invite_threshold', '—')}**  •  "
                f"Timeout: **{spam.get('timeout_minutes', '—')}m**\n"
                f"Storage: **{spam_source}**"
            ),
            inline=False,
        )
    elif section == "antinuke":
        missing = anti_nuke_service.antinuke_permission_health(
            guild, {**antinuke, "antinuke_enabled": True},
        )
        embed.description = (
            "Owner-only protection against destructive staff or bot actions. "
            "Use Trust Lists and Thresholds for detailed settings."
        )
        embed.add_field(
            name="AntiNuke — destructive action protection",
            value=_embed_field_text(
                f"Enabled: **{'Yes' if antinuke['antinuke_enabled'] else 'No'}**  •  "
                f"Mode: **{antinuke['antinuke_mode']}**\n"
                f"Strict Lockdown: **{'On' if _cfg_bool(antinuke, STRICT_LOCKDOWN_KEY, False) else 'Off'}**\n"
                f"Panic mode: **{'ON — server locked down' if _cfg_bool(cfg, panic_mode_runtime.PANIC_ACTIVE_KEY, False) else 'Off'}**\n"
                f"Permission health: **{'Ready' if not missing else 'Missing: ' + ', '.join(missing)}**\n"
                f"Preset: **{anti_nuke_service.antinuke_preset_name(antinuke) or 'Custom'}**\n"
                f"Window: **{antinuke['antinuke_window_seconds']}s**  •  "
                f"Channel / role deletes: **{antinuke['antinuke_channel_delete_threshold']} / {antinuke['antinuke_role_delete_threshold']}**\n"
                f"Mass bans / kicks: **{antinuke['antinuke_ban_threshold']} / {antinuke['antinuke_kick_threshold']}**  •  "
                f"Webhook creates: **{antinuke['antinuke_webhook_create_threshold']}**\n"
                "Presets set these thresholds for trusted/delegated actors only. "
                "Untrusted actors are first-strike (threshold 1) under every preset.\n"
                f"Trusted: **{len(antinuke['antinuke_trusted_user_ids'])} users**, "
                f"**{len(antinuke['antinuke_trusted_role_ids'])} roles**, "
                f"**{len(antinuke['antinuke_trusted_bot_ids'])} bots**"
            ),
            inline=False,
        )
    elif section == "raid":
        embed.description = (
            "Deeper defences that act on their own — each one is off "
            "until you turn it on here."
        )
        _add_security_depth_fields(embed, cfg)
        _add_join_gate_fields(embed, cfg)
    else:
        embed.description = (
            "**Voice Safety** opens opt-in voice moderation and consent settings.\n"
            "**Server Stats** opens member counters and their layout tools.\n\n"
            "These features keep their own permission checks and settings."
        )
    if load_warning:
        embed.add_field(
            name="⚠️ Live state incomplete",
            value=_embed_field_text(str(load_warning), limit=240),
            inline=False,
        )
    embed.set_footer(text="Only this section is shown • Select another section for more")
    return embed


def _add_security_depth_fields(embed: discord.Embed, cfg: Any) -> None:
    """Slice 8 status fields for the Raid, Panic & Honeypot section.

    Kept in its own builder so the section embed stays within the
    mobile panel field budget.
    """
    settings = security_depth_service.settings_from_config(cfg)
    lift = settings.panic_auto_lift_minutes
    embed.add_field(
        name="Panic automation & raid mode",
        value=(
            f"Panic auto-trigger on containment: **{'On' if settings.panic_auto_trigger else 'Off'}** "
            f"• Auto-lift: **{f'{lift} minutes' if lift > 0 else 'Never — lift by hand'}**\n"
            f"Acting raid mode: **{'On' if settings.raid_mode_enabled else 'Off — RaidGuard only alerts'}**\n"
            f"On a raid alert: invites pause for **{settings.raid_duration_minutes} minutes** "
            f"and accounts younger than **{settings.raid_min_account_age_days} day(s)** are kicked on join. "
            "Auto-trigger only fires after a containment that actually neutralized the actor."
        ),
        inline=False,
    )
    embed.add_field(
        name="Honeypot & quarantine",
        value=(
            f"Honeypot channel: **{f'<#{settings.honeypot_channel_id}>' if settings.honeypot_channel_id else 'Not set'}** "
            f"• Action: **{'Kick' if settings.honeypot_action == 'kick' else f'Timeout {settings.honeypot_timeout_minutes} minutes'}**\n"
            "Anyone who is not staff and posts in the trap channel is punished "
            "and reported to the mod log. When AntiNuke contains someone, the "
            "roles they held are saved and the incident post carries a "
            "**Restore Roles** button for staff — always on, no setting needed."
        ),
        inline=False,
    )


def _add_join_gate_fields(embed: discord.Embed, cfg: Any) -> None:
    """Join gate (remainders R3) status for the Raid, Panic & Honeypot section."""
    settings = join_gate_service.settings_from_config(cfg)
    mode_label = {
        "off": "Off",
        "flag": "Flag only — report to the mod log",
        "kick": "Kick",
        "ban": "Ban",
    }[settings.mode]
    embed.add_field(
        name="Join gate — acting on the risk score",
        value=(
            f"Mode: **{mode_label}** • Score needed: **{settings.threshold} or higher**\n"
            "Dank scores every joining member. With the gate on, a member at "
            "or above the score is flagged, kicked or banned on join, and the "
            "action is reported to the mod log.\n"
            "Off = nothing changes; Dank still scores and alerts as today."
        ),
        inline=False,
    )


async def _ack_protection_entry(interaction: discord.Interaction) -> None:
    """Acknowledge a Protection interaction before permissions or backend reads.

    Some delegated-staff permission checks can consult the configured role cache.
    On a cold cache that path may perform synchronous configuration lookup, so
    the acknowledgement must happen before even the authorization helper.
    """
    if interaction.response.is_done():
        return
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception as exc:
        log_interaction_failure(
            interaction,
            exc,
            stage="protection_entry_defer_failed",
            action_name="protection.entry.defer",
            fix_hint="Dank Shield could not acknowledge the Protection interaction in time.",
        )


async def _show_protection_loading(interaction: discord.Interaction) -> None:
    embed = discord.Embed(
        title="🛡️ Opening Protection Center",
        description=(
            "Loading this server's current Automod, Spam Guard, and AntiNuke state. "
            "The panel will stay usable even if one backend is slow."
        ),
        color=discord.Color.blurple(),
    )
    try:
        await interaction.edit_original_response(
            content="⏳ Loading Protection Center…",
            embed=embed,
            view=None,
        )
    except Exception as exc:
        log_interaction_failure(
            interaction,
            exc,
            stage="protection_loading_edit_failed",
            action_name="protection.refresh.loading",
            fix_hint="Dank Shield acknowledged the click but could not replace the existing panel with its loading state.",
        )
        await safe_send_interaction(
            interaction,
            content="⏳ Loading Protection Center…",
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
            action_name="protection.refresh.loading_fallback",
        )


async def _replace_protection_loading_with_error(
    interaction: discord.Interaction,
    *,
    error_id: str,
) -> None:
    """Guarantee that a visible loading card never becomes the terminal UI state."""

    message = (
        "❌ Protection Center could not finish opening. No protection setting was changed. "
        f"Error ID: `{str(error_id or 'unknown')}`. "
        "Reopen `/dank protection` after this deployment or check `/dank diagnostics`."
    )
    try:
        await asyncio.wait_for(
            interaction.edit_original_response(
                content=message,
                embed=None,
                view=None,
            ),
            timeout=PROTECTION_FINAL_EDIT_TIMEOUT_SECONDS,
        )
        return
    except Exception as exc:
        log_interaction_failure(
            interaction,
            exc,
            stage="protection_terminal_error_edit_failed",
            action_name="protection.refresh.terminal_error",
            fix_hint="Dank Shield could not replace the Protection loading card with its terminal error state.",
        )

    try:
        await asyncio.wait_for(
            safe_send_interaction(
                interaction,
                content=message,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action_name="protection.refresh.terminal_error_fallback",
            ),
            timeout=PROTECTION_FINAL_EDIT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        log_interaction_failure(
            interaction,
            exc,
            stage="protection_terminal_error_followup_failed",
            action_name="protection.refresh.terminal_error_fallback",
            fix_hint="Discord did not accept either Protection terminal-state response.",
        )


async def _load_protection_panel_state(
    guild_id: int,
    *,
    timeout_seconds: float | None = None,
) -> tuple[Any, dict[str, Any], str, list[str], list[tuple[str, BaseException]]]:
    """Load independent read-only sources with bounded waits and safe fallbacks."""

    timeout = (
        _protection_panel_load_timeout_seconds()
        if timeout_seconds is None
        else max(0.01, float(timeout_seconds))
    )
    warnings: list[str] = []
    failures: list[tuple[str, BaseException]] = []

    async def load_config() -> Any:
        try:
            return await asyncio.wait_for(
                get_guild_config(int(guild_id), refresh=True),
                timeout=timeout,
            )
        except Exception as exc:
            failures.append(("protection_config_refresh_failed", exc))
            fallback_timeout = min(1.0, max(0.05, timeout / 4.0))
            try:
                cached = await asyncio.wait_for(
                    get_guild_config(int(guild_id), refresh=False),
                    timeout=fallback_timeout,
                )
                warnings.append(
                    "Guild configuration refresh was slow/unavailable, so the most recent cached state is shown."
                )
                return cached
            except Exception as fallback_exc:
                failures.append(("protection_config_cache_failed", fallback_exc))
                warnings.append(
                    "Guild configuration is temporarily unavailable. Settings controls are locked until live state loads."
                )
                return {}

    async def load_spam() -> tuple[dict[str, Any], str]:
        try:
            settings, source = await asyncio.wait_for(
                _load_spam_settings(int(guild_id)),
                timeout=timeout,
            )
            if str(source or "").strip().lower().startswith("unavailable:"):
                warnings.append(
                    "Spam Guard state is temporarily unavailable. Settings controls are locked until live state loads."
                )
            return settings, source
        except Exception as exc:
            failures.append(("protection_spam_load_failed", exc))
            warnings.append(
                "Spam Guard state is temporarily unavailable. Settings controls are locked until live state loads."
            )
            return {"enabled": False, "mode": "unknown"}, "unavailable:timeout"

    cfg, spam_result = await asyncio.gather(load_config(), load_spam())
    spam, spam_source = spam_result
    return cfg, spam, spam_source, warnings, failures


async def _refresh_security_stats_after_panel(
    interaction: discord.Interaction,
    guild: discord.Guild,
) -> None:
    """Refresh optional live counters only after the Protection panel is visible."""
    try:
        await refresh_security_stats_display(guild, force=True)
    except Exception as exc:
        log_interaction_failure(
            interaction,
            exc,
            stage="security_stats_refresh_failed",
            action_name="protection.live_stats.refresh",
            fix_hint="The Protection Center still works; check Manage Channels/Manage Roles if the live stats display stops updating.",
        )


async def _refresh_panel(interaction: discord.Interaction, *, content: str | None = None, section: str | None = None) -> None:
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    # Idempotent: direct callers may already have acknowledged before
    # authorization; internal refreshes still remain safe.
    await _ack_protection_entry(interaction)

    # Make the acknowledgement visible immediately. A deferred interaction with
    # no subsequent edit looks like a dead button on Discord mobile.
    await _show_protection_loading(interaction)

    try:
        cfg, spam, spam_source, load_warnings, load_failures = await _load_protection_panel_state(
            int(guild.id)
        )
    except Exception as exc:
        record = log_interaction_failure(
            interaction,
            exc,
            stage="protection_state_load_unhandled",
            action_name="protection.refresh.load_state",
            fix_hint="Protection could not finish its bounded state load.",
        )
        await _replace_protection_loading_with_error(
            interaction,
            error_id=record.error_id,
        )
        return

    for stage, exc in load_failures:
        log_interaction_failure(
            interaction,
            exc,
            stage=stage,
            action_name="protection.refresh.load_state",
            fix_hint="Protection opened in a fail-closed degraded state; retry Refresh or inspect /dank diagnostics.",
        )

    degraded = bool(load_warnings)
    selected_section = section or _protection_section_for_interaction(interaction)
    if selected_section not in _PROTECTION_SECTION_BUTTONS:
        selected_section = "overview"
    try:
        embed = _protection_embed(
            guild,
            cfg,
            spam,
            spam_source,
            channel=getattr(interaction, "channel", None),
            load_warning="\n".join(load_warnings),
            section=selected_section,
        )
        view = ProtectionCenterView(
            author_id=int(interaction.user.id),
            cfg=cfg,
            spam=spam,
            degraded=degraded,
            section=selected_section,
        )
    except Exception as exc:
        record = log_interaction_failure(
            interaction,
            exc,
            stage="protection_panel_render_failed",
            action_name="protection.refresh.render",
            fix_hint="Protection live state loaded, but the final panel could not be constructed.",
        )
        await _replace_protection_loading_with_error(
            interaction,
            error_id=record.error_id,
        )
        return

    final_content = content or "Protection Center refreshed."
    if degraded:
        final_content += " ⚠️ Live state is incomplete; mutating controls are temporarily locked."

    try:
        await asyncio.wait_for(
            interaction.edit_original_response(
                content=final_content,
                embed=embed,
                view=view,
            ),
            timeout=PROTECTION_FINAL_EDIT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        record = log_interaction_failure(
            interaction,
            exc,
            stage="protection_refresh_edit_failed",
            action_name="protection.refresh",
            fix_hint="Dank Shield could not replace the Protection loading card with the final panel.",
        )
        await _replace_protection_loading_with_error(
            interaction,
            error_id=record.error_id,
        )
        return

    # Live counter repair is useful, but it must never hold the UI hostage.
    await _refresh_security_stats_after_panel(interaction, guild)


def _normalize_spam_mode_for_ui(value: Any) -> str:
    text = str(value or "timeout").strip().lower()
    return text if text in SPAM_MODE_LABELS else "timeout"


def _protection_state(cfg: Any, spam: dict[str, Any]) -> str:
    """Return off/safe/strict/custom for live button labels."""
    try:
        automod_on = _cfg_bool(cfg, "automod_enabled", False)
        invites_on = _cfg_bool(cfg, "automod_block_invites", False)
        links_on = _cfg_bool(cfg, "automod_block_links", False)
        spam_on = bool((spam or {}).get("enabled"))
        preset = str(_cfg_value(cfg, "automod_preset", "custom") or "custom").strip().lower()
        if not automod_on and not invites_on and not links_on and not spam_on:
            return "off"
        if spam_on and invites_on and links_on and preset == "strict":
            return "strict"
        if spam_on and invites_on and not links_on and preset == "safe":
            return "safe"
        if spam_on and invites_on and links_on:
            try:
                if int((spam or {}).get("message_threshold", 99) or 99) <= int(SPAM_PRESETS["strict"]["message_threshold"]):
                    return "strict"
            except Exception:
                return "strict"
        if spam_on and invites_on and not links_on:
            return "safe"
        return "custom"
    except Exception:
        return "custom"


def _decorate_quick_mode_buttons(view: discord.ui.View, cfg: Any, spam: dict[str, Any]) -> None:
    state = _protection_state(cfg, spam or {})
    invite_on = _invite_shield_enabled_for_ui(cfg, spam or {})
    links_on = _link_shield_enabled_for_ui(cfg, spam or {})
    antinuke = anti_nuke_service.normalize_antinuke_settings(cfg)
    strict_lockdown = _cfg_bool(antinuke, STRICT_LOCKDOWN_KEY, False)
    for child in list(getattr(view, "children", []) or []):
        custom_id = str(getattr(child, "custom_id", "") or "")
        if custom_id == "dank_protection:safe":
            child.label = f"Safe Defaults: {'ON' if state == 'safe' else 'OFF'}"
            child.style = discord.ButtonStyle.success if state == "safe" else discord.ButtonStyle.secondary
            child.emoji = "🟢"
        elif custom_id == "dank_protection:strict":
            child.label = f"Strict Mode: {'ON' if state == 'strict' else 'OFF'}"
            child.style = discord.ButtonStyle.success if state == "strict" else discord.ButtonStyle.secondary
            child.emoji = "🔒"
        elif custom_id == "dank_protection:off":
            child.label = "Protection: OFF" if state == "off" else "Turn Off"
            child.style = discord.ButtonStyle.success if state == "off" else discord.ButtonStyle.danger
            child.emoji = "⏸️"
        elif custom_id == "dank_protection:block_invites":
            child.label = f"Invite Blocker: {'ON' if invite_on else 'OFF'}"
            child.style = discord.ButtonStyle.success if invite_on else discord.ButtonStyle.secondary
            child.emoji = "🛡️" if invite_on else "⚪"
        elif custom_id == "dank_protection:block_links":
            child.label = f"All Links: {'ON' if links_on else 'OFF'}"
            child.style = discord.ButtonStyle.success if links_on else discord.ButtonStyle.secondary
            child.emoji = "🔗" if links_on else "⚪"
        elif custom_id == "dank_protection:edit_spamguard":
            child.label = "Spam Guard Actions"
            child.emoji = "🛡️"
        elif custom_id == "dank_protection:antinuke_toggle":
            antinuke_on = bool(antinuke["antinuke_enabled"])
            child.label = f"AntiNuke: {'ON' if antinuke_on else 'OFF'}"
            child.style = discord.ButtonStyle.success if antinuke_on else discord.ButtonStyle.secondary
            child.emoji = "🚨" if antinuke_on else "⚪"
        elif custom_id == "dank_protection:antinuke_mode":
            child.label = f"Mode: {str(antinuke['antinuke_mode']).upper()}"
            child.style = (
                discord.ButtonStyle.danger
                if antinuke["antinuke_mode"] == "contain"
                else discord.ButtonStyle.secondary
            )
        elif custom_id == "dank_protection:antinuke_preset":
            child.label = (
                "Preset: "
                f"{anti_nuke_service.antinuke_preset_name(antinuke) or 'Custom'}"
            )
        elif custom_id == "dank_protection:antinuke_strict_lockdown":
            child.label = f"Lockdown: {'ON' if strict_lockdown else 'OFF'}"
            child.style = discord.ButtonStyle.danger if strict_lockdown else discord.ButtonStyle.secondary
            child.emoji = "🔐" if strict_lockdown else "🔓"
        elif custom_id == "dank_protection:panic_mode":
            panic_on = _cfg_bool(cfg, panic_mode_runtime.PANIC_ACTIVE_KEY, False)
            child.label = f"Panic mode: {'ON' if panic_on else 'OFF'}"
            child.style = discord.ButtonStyle.danger if panic_on else discord.ButtonStyle.secondary
            child.emoji = "🚨" if panic_on else "⚪"
        elif custom_id == "dank_protection:live_stats":
            live_stats_on = _cfg_bool(cfg, SECURITY_STATS_ENABLED_KEY, False)
            child.label = f"Server Stats: {'ON' if live_stats_on else 'SET UP'}"
            child.style = discord.ButtonStyle.success if live_stats_on else discord.ButtonStyle.secondary


async def _apply_protection_preset(interaction: discord.Interaction, preset: str) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    preset = str(preset or "safe").strip().lower()
    if preset not in AUTOMOD_PRESETS or preset not in SPAM_PRESETS:
        preset = "safe"

    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    current_cfg = await get_guild_config(int(guild.id), refresh=True)
    current_spam, _ = await _load_spam_settings(int(guild.id))
    current_state = _protection_state(current_cfg, current_spam)
    target = "off" if preset in {"safe", "strict"} and current_state == preset else preset

    automod_updates = dict(AUTOMOD_PRESETS[target])
    automod_updates["automod_updated_by_id"] = str(int(interaction.user.id))
    await _save_automod(int(guild.id), automod_updates)
    spam_settings, persisted = await _save_spam_settings(int(guild.id), dict(SPAM_PRESETS[target]), member)

    if target == "off":
        note = "✅ Protection turned **OFF**."
        if preset in {"safe", "strict"} and current_state == preset:
            note = f"✅ **{preset.title()}** was already ON, so I turned protection **OFF**."
    else:
        note = f"✅ Protection preset set to **{target.title()}**."
    note += f" Spam Guard saving: {'DB-backed' if persisted else 'runtime/fallback'}; mode `{spam_settings.get('mode', 'unknown')}`."
    await _refresh_panel(interaction, content=note)


async def _set_link_policy(interaction: discord.Interaction, policy: str) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    if policy == "invite_shield":
        updates = {"automod_enabled": True, "automod_block_invites": True, "automod_block_links": False, "automod_link_policy": "invite_shield", "automod_updated_by_id": str(int(interaction.user.id))}
        label = "Invite Shield enabled — Discord server invite links are blocked, normal links are allowed."
    elif policy == "link_lockdown":
        updates = {"automod_enabled": True, "automod_block_invites": True, "automod_block_links": True, "automod_link_policy": "link_lockdown", "automod_updated_by_id": str(int(interaction.user.id))}
        label = "Link Lockdown enabled — all external links and Discord invites are blocked."
    else:
        updates = {"automod_block_invites": False, "automod_block_links": False, "automod_link_policy": "allow_links", "automod_updated_by_id": str(int(interaction.user.id))}
        label = "Links allowed — invite/link blocking is off."
    await _save_automod(int(guild.id), updates)
    await _refresh_panel(interaction, content=f"✅ {label}")


async def _toggle_invite_shield(interaction: discord.Interaction) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    cfg = await get_guild_config(int(guild.id), refresh=True)
    spam, _spam_source = await _load_spam_settings(int(guild.id))
    invite_on = _invite_shield_enabled_for_ui(cfg, spam)
    member = interaction.user if isinstance(interaction.user, discord.Member) else None

    if invite_on:
        automod_updates = {
            "automod_enabled": False,
            "automod_block_invites": False,
            "automod_block_links": False,
            "automod_link_policy": "allow_links",
            "automod_updated_by_id": str(int(interaction.user.id)),
        }
        spam_patch = {"invite_shield_enabled": False, "invite_hard_block_enabled": False, "automod_block_invites": False, "block_invites": False}
        label = "Discord Invite Blocker is now **OFF**. Discord invite links are allowed again."
    else:
        automod_updates = {
            "automod_enabled": True,
            "automod_block_invites": True,
            "automod_block_links": False,
            "automod_link_policy": "invite_shield",
            "automod_updated_by_id": str(int(interaction.user.id)),
        }
        spam_patch = {
            "invite_shield_enabled": True,
            "invite_hard_block_enabled": True,
            "automod_block_invites": True,
            "block_invites": True,
            "block_external_invites_only": True,
            "allow_server_invites": True,
        }
        label = "Discord Invite Blocker is now **ON**. External Discord invite links are blocked; this server's invites stay allowed."

    await _save_automod(int(guild.id), automod_updates)
    _settings, persisted = await _save_spam_settings(int(guild.id), spam_patch, member)
    await _refresh_panel(interaction, content=f"✅ {label} Saving: {'DB-backed' if persisted else 'runtime/fallback'}.")


async def _toggle_link_shield(interaction: discord.Interaction) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    cfg = await get_guild_config(int(guild.id), refresh=True)
    links_on = _cfg_bool(cfg, "automod_block_links", False)
    invites_on = _cfg_bool(cfg, "automod_block_invites", False)

    if links_on:
        updates = {
            "automod_enabled": bool(invites_on),
            "automod_block_invites": bool(invites_on),
            "automod_block_links": False,
            "automod_link_policy": "invite_shield" if invites_on else "allow_links",
            "automod_updated_by_id": str(int(interaction.user.id)),
        }
        label = "Link Shield disabled. Normal links are allowed again."
    else:
        updates = {
            "automod_enabled": True,
            "automod_block_invites": True,
            "automod_block_links": True,
            "automod_link_policy": "link_lockdown",
            "automod_updated_by_id": str(int(interaction.user.id)),
        }
        label = "Link Shield enabled. All external links and Discord invites are blocked."

    await _save_automod(int(guild.id), updates)
    await _refresh_panel(interaction, content=f"✅ {label}")


async def _add_bad_word(interaction: discord.Interaction, word: str) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cleaned = _clean_filter_item(word)
    if len(cleaned) < 2 or len(cleaned) > 80:
        await _send_ephemeral(interaction, "❌ Use a 2-80 character word or phrase. Commas and invisible characters are cleaned automatically.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    items = _csv_items(_cfg_value(cfg, "automod_bad_words", ""))
    existed = cleaned in [x.casefold() for x in items]
    if not existed:
        items.append(cleaned)
    updates = {"automod_enabled": True, "automod_bad_words": ",".join(items), "automod_updated_by_id": str(int(interaction.user.id))}
    await _save_automod(int(guild.id), updates)
    verify_cfg = await get_guild_config(int(guild.id), refresh=True)
    saved_items = _csv_items(_cfg_value(verify_cfg, "automod_bad_words", ""))
    if cleaned not in [x.casefold() for x in saved_items]:
        await _send_ephemeral(interaction, "❌ I tried to save that filter, but it did not survive read-back. Do not rely on it yet; check the guild config table/schema.")
        return
    await _refresh_panel(interaction, content=f"✅ `{cleaned}` {'already existed' if existed else 'added'}. Obfuscated variants are checked too.")


async def _test_text(interaction: discord.Interaction, text: str) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    bad_words = _csv_items(_cfg_value(cfg, "automod_bad_words", ""))
    hit = _bad_word_hit(text, bad_words)
    normalized = _normalize_for_filter(text, compact=True)
    if hit:
        await _send_ephemeral(interaction, f"✅ Would block: **blocked word/phrase `{hit}`**\nNormalized check: `{normalized[:300]}`")
        return
    await _send_ephemeral(interaction, f"⚪ Would not block with current bad-word filters.\nNormalized check: `{normalized[:300]}`")


async def _send_updated_protection_snapshot(
    interaction: discord.Interaction,
    content: str,
) -> None:
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    cfg = await get_guild_config(int(guild.id), refresh=True)
    spam, spam_source = await _load_spam_settings(int(guild.id))

    await _send_ephemeral(
        interaction,
        content,
        embed=_protection_embed(guild, cfg, spam, spam_source),
        view=ProtectionCenterView(
            author_id=int(interaction.user.id),
            cfg=cfg,
            spam=spam,
        ),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _toggle_antinuke(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    current = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    target_enabled = not bool(current["antinuke_enabled"])
    candidate = {**current, "antinuke_enabled": target_enabled}

    if target_enabled:
        missing = anti_nuke_service.antinuke_permission_health(guild, candidate)
        if missing:
            await _send_ephemeral(
                interaction,
                _antinuke_health_message(
                    "❌ AntiNuke was not enabled. Readiness blockers:",
                    missing,
                    strict=_cfg_bool(candidate, STRICT_LOCKDOWN_KEY, False),
                ),
            )
            return

    saved = await anti_nuke_service.save_antinuke_settings(
        int(guild.id),
        {"antinuke_enabled": target_enabled},
    )
    await _refresh_panel(
        interaction,
        content=(
            "✅ AntiNuke is now **ON**."
            if saved["antinuke_enabled"]
            else "✅ AntiNuke is now **OFF**. Detection settings are saved for later."
        ),
    )


async def _toggle_antinuke_mode(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    current = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    target_mode = "alert" if current["antinuke_mode"] == "contain" else "contain"
    candidate = {**current, "antinuke_mode": target_mode}
    if target_mode == "alert":
        candidate[STRICT_LOCKDOWN_KEY] = False

    if current["antinuke_enabled"]:
        missing = anti_nuke_service.antinuke_permission_health(guild, candidate)
        if missing:
            await _send_ephemeral(
                interaction,
                _antinuke_health_message(
                    "❌ AntiNuke mode was not changed. Readiness blockers:",
                    missing,
                    strict=_cfg_bool(candidate, STRICT_LOCKDOWN_KEY, False),
                ),
            )
            return

    patch: dict[str, Any] = {"antinuke_mode": target_mode}
    if target_mode == "alert":
        patch[STRICT_LOCKDOWN_KEY] = False
    saved = await anti_nuke_service.save_antinuke_settings(int(guild.id), patch)
    note = f"✅ AntiNuke response mode set to **{saved['antinuke_mode'].upper()}**."
    if target_mode == "alert" and _cfg_bool(current, STRICT_LOCKDOWN_KEY, False):
        note += " Strict Lockdown was turned off because it only applies to Contain mode."
    await _refresh_panel(interaction, content=note)


async def _toggle_antinuke_strict_lockdown(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    current = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    if not current["antinuke_enabled"]:
        await _send_ephemeral(
            interaction,
            "Enable AntiNuke first. Normal Contain is the recommended starting mode; "
            "Strict Lockdown is an optional additional restriction.",
        )
        return
    if current["antinuke_mode"] != "contain":
        await _send_ephemeral(
            interaction,
            "Strict Lockdown only applies to **Contain** mode. Switch the response mode to Contain first.",
        )
        return

    target = not _cfg_bool(current, STRICT_LOCKDOWN_KEY, False)
    candidate = {**current, STRICT_LOCKDOWN_KEY: target}
    if target:
        # Phase 3 Slice 5: enabling Strict Lockdown is a Dank Shield Pro
        # action. The gate sits on this off->on transition only — turning
        # Strict off is always free, and the runtime readers of the flag are
        # never gated, so a guild whose coverage lapses keeps the protection
        # it already has on. A guild with Strict already on never reaches
        # here (the toggle would be turning it off).
        from stoney_verify.services import membership_gate

        decision = await membership_gate.premium_decision(
            guild_id=int(guild.id),
            client=interaction.client,
            action="enable AntiNuke Strict Lockdown",
            premium_feature="antinuke_strict",
            grandfathered=False,
        )
        if decision is not None:
            await _send_ephemeral(
                interaction,
                embed=membership_gate.pro_denial_embed(
                    "antinuke_strict",
                    decision,
                    detail=(
                        "Strict Lockdown is the Pro tier of AntiNuke. Normal "
                        "Contain stays free, and turning Strict off is always "
                        "free — the gate only applies to switching it on."
                    ),
                ),
            )
            return
        missing = anti_nuke_service.antinuke_permission_health(guild, candidate)
        if missing:
            await _send_ephemeral(
                interaction,
                _antinuke_health_message(
                    "❌ Strict Lockdown was not enabled. Readiness blockers:",
                    missing,
                    strict=True,
                ),
            )
            return

    saved = await anti_nuke_service.save_antinuke_settings(
        int(guild.id),
        {STRICT_LOCKDOWN_KEY: target},
    )
    await _refresh_panel(
        interaction,
        content=(
            "✅ Strict Lockdown is now **ON**. Delegated restricted authority must remain removed."
            if saved[STRICT_LOCKDOWN_KEY]
            else "✅ Strict Lockdown is now **OFF**. Normal Contain remains active."
        ),
    )


async def _toggle_panic_mode(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    state = await panic_mode_runtime.get_panic_state(int(guild.id))
    if state["active"]:
        result = await panic_mode_runtime.lift_panic_mode(guild, actor=interaction.user)
        if result["status"] == "lifted":
            note = (
                "✅ Panic mode is now **OFF**. The exact previous @everyone channel "
                f"permissions were restored in {result['channels_changed']} channel(s) "
                "and invites are unpaused."
            )
        else:
            note = "Panic mode could not be lifted. Nothing else was changed; press Refresh and try again."
    else:
        result = await panic_mode_runtime.engage_panic_mode(guild, actor=interaction.user)
        if result["status"] == "engaged":
            note = (
                "🚨 Panic mode is now **ON**. @everyone can no longer post in channels "
                "or join/speak in voice, and invites are paused. Press Panic mode again "
                "to restore the exact previous channel permissions."
            )
            if result["failures"]:
                note += f" ⚠️ {len(result['failures'])} channel(s) could not be updated: {', '.join(result['failures'])}."
        elif result["status"] == "already_engaged":
            note = "🚨 Panic mode is already **ON**. The original saved permissions are unchanged."
        else:
            note = "Panic mode could not be engaged. Nothing was changed; press Refresh and try again."
    await _refresh_panel(interaction, content=note)


async def _save_antinuke_trust_lists(
    guild_id: int,
    *,
    trusted_users: Any,
    trusted_roles: Any,
    trusted_bots: Any,
) -> tuple[list[int], list[int], list[int]]:
    users = _parse_antinuke_id_list(trusted_users)
    roles = _parse_antinuke_id_list(trusted_roles)
    bots = _parse_antinuke_id_list(trusted_bots)
    for raw_value, parsed in ((trusted_users, users), (trusted_bots, bots)):
        if str(raw_value or "").strip() and not parsed:
            raise ValueError("No valid Discord IDs were provided. Nothing was saved.")

    await anti_nuke_service.save_antinuke_settings(
        int(guild_id),
        {
            "antinuke_trusted_user_ids": users,
            "antinuke_trusted_role_ids": roles,
            "antinuke_trusted_bot_ids": bots,
        },
    )
    return users, roles, bots


class AntiNukeTrustedIdsModal(discord.ui.Modal):
    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(title="AntiNuke User + Bot Trust", timeout=300)

        self.trusted_users = discord.ui.TextInput(
            label="Trusted inviter user IDs",
            placeholder="123456789012345678, 987654321098765432",
            default=", ".join(str(x) for x in settings["antinuke_trusted_user_ids"]),
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=1500,
        )

        self.trusted_bots = discord.ui.TextInput(
            label="Pre-approved bot IDs",
            placeholder="Bot user IDs the owner approves before they join",
            default=", ".join(str(x) for x in settings["antinuke_trusted_bot_ids"]),
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=1500,
        )

        self.add_item(self.trusted_users)
        self.add_item(self.trusted_bots)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_antinuke_owner(interaction):
                return

            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return

            current = await anti_nuke_service.get_antinuke_settings(int(guild.id), refresh=True)
            users, roles, bots = await _save_antinuke_trust_lists(
                int(guild.id),
                trusted_users=self.trusted_users.value,
                trusted_roles=current["antinuke_trusted_role_ids"],
                trusted_bots=self.trusted_bots.value,
            )

            await _send_updated_protection_snapshot(
                interaction,
                "✅ AntiNuke trust lists saved: "
                f"**{len(users)} trusted users**, **{len(roles)} trusted roles**, and "
                f"**{len(bots)} pre-approved bots**.",
            )

        await _guard_protection_action(
            interaction,
            "protection.antinuke.trusted_ids",
            action,
            defer=True,
        )


async def _update_antinuke_trusted_roles(
    guild_id: int,
    selected_role_ids: Any,
    *,
    remove: bool = False,
    blocked_role_ids: set[int] | None = None,
) -> list[int]:
    settings = await anti_nuke_service.get_antinuke_settings(int(guild_id))
    current = set(
        _parse_antinuke_id_list(settings.get("antinuke_trusted_role_ids"))
    )
    selected = set(_parse_antinuke_id_list(selected_role_ids))
    blocked = {
        int(role_id)
        for role_id in (blocked_role_ids or set())
        if int(role_id) > 0
    }

    current.difference_update(blocked)
    if remove:
        current.difference_update(selected)
    else:
        current.update(selected - blocked)

    role_ids = sorted(current)
    saved = await anti_nuke_service.save_antinuke_settings(
        int(guild_id),
        {"antinuke_trusted_role_ids": role_ids},
    )
    if hasattr(saved, "get"):
        return _parse_antinuke_id_list(
            saved.get("antinuke_trusted_role_ids", role_ids)
        )
    return role_ids


def _antinuke_trust_manager_text(
    guild: discord.Guild,
    settings: dict[str, Any],
    *,
    notice: str = "",
) -> str:
    role_ids = _parse_antinuke_id_list(
        settings.get("antinuke_trusted_role_ids")
    )
    labels: list[str] = []
    for role_id in role_ids[:15]:
        role = guild.get_role(int(role_id))
        if role is None:
            labels.append(f"`missing role {role_id}`")
            continue
        name = str(
            getattr(role, "name", "role") or "role"
        ).replace("`", "'")
        labels.append(f"`@{name}`")

    role_text = ", ".join(labels) if labels else "None"
    extra = f"\n\n{notice}" if notice else ""
    return (
        "**AntiNuke Trust Manager**\n"
        f"**Trusted roles ({len(role_ids)}):** {role_text}\n"
        f"**Trusted users:** "
        f"{len(settings['antinuke_trusted_user_ids'])} • "
        f"**Pre-approved bots:** "
        f"{len(settings['antinuke_trusted_bot_ids'])}\n\n"
        "Use the role selectors below to add or remove roles. "
        "Use **Edit User/Bot IDs** only for individual users or "
        "pre-approved bots. `@everyone` is never accepted as a trusted role."
        + extra
    )


async def _edit_antinuke_trust_manager(
    interaction: discord.Interaction,
    *,
    selected_role_ids: Any,
    remove: bool,
) -> None:
    if not await _require_antinuke_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(
            interaction,
            "❌ This must be used inside a server.",
        )
        return

    default_role_id = int(
        getattr(getattr(guild, "default_role", None), "id", 0) or 0
    )
    role_ids = await _update_antinuke_trusted_roles(
        int(guild.id),
        selected_role_ids,
        remove=remove,
        blocked_role_ids={default_role_id} if default_role_id > 0 else set(),
    )
    settings = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    notice = (
        f"✅ {'Removed from' if remove else 'Added to'} trusted roles. "
        f"Current trusted-role count: **{len(role_ids)}**."
    )
    await interaction.response.edit_message(
        content=_antinuke_trust_manager_text(
            guild,
            settings,
            notice=notice,
        ),
        view=AntiNukeTrustManagerView(),
    )


async def _ignore_role_pick(interaction: discord.Interaction, role: object) -> None:
    return None


class AntiNukeTrustedRoleAddSelect(DankRoleSelect):
    """House role picker for adding AntiNuke trusted roles.

    Uses the framework's DankRoleSelect wrapper. The wrapper's own
    callback only forwards the first picked role, so this subclass
    keeps the exact guarded multi-role flow the raw RoleSelect used.
    The trust manager view carries no single owner, so the framework
    owner check is open (author_id=0) and the real gate stays in
    _guard_protection_action / _require_antinuke_owner, as before.
    """

    def __init__(self) -> None:
        super().__init__(
            author_id=0,
            on_pick=_ignore_role_pick,
            placeholder="Add trusted moderator roles…",
            min_values=1,
            max_values=10,
            row=0,
        )
        self.custom_id = "dank_protection:antinuke_trusted_roles_add"

    async def callback(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            await _edit_antinuke_trust_manager(
                interaction,
                selected_role_ids=[
                    int(role.id) for role in self.values
                ],
                remove=False,
            )

        await _guard_protection_action(
            interaction,
            "protection.antinuke.trusted_roles.add",
            action,
            defer=False,
        )


class AntiNukeTrustedRoleRemoveSelect(DankRoleSelect):
    """House role picker for removing AntiNuke trusted roles.

    Same contract as AntiNukeTrustedRoleAddSelect, with remove=True.
    """

    def __init__(self) -> None:
        super().__init__(
            author_id=0,
            on_pick=_ignore_role_pick,
            placeholder="Remove trusted roles…",
            min_values=1,
            max_values=10,
            row=1,
        )
        self.custom_id = "dank_protection:antinuke_trusted_roles_remove"

    async def callback(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            await _edit_antinuke_trust_manager(
                interaction,
                selected_role_ids=[
                    int(role.id) for role in self.values
                ],
                remove=True,
            )

        await _guard_protection_action(
            interaction,
            "protection.antinuke.trusted_roles.remove",
            action,
            defer=False,
        )


class AntiNukeTrustManagerView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.add_item(AntiNukeTrustedRoleAddSelect())
        self.add_item(AntiNukeTrustedRoleRemoveSelect())

    @discord.ui.button(
        label="Edit User/Bot IDs",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="dank_protection:antinuke_trusted_ids_edit",
        row=2,
    )
    async def edit_ids_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button

        async def action() -> None:
            await _open_antinuke_trusted_modal(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.trusted_ids.open",
            action,
            defer=False,
        )

    @discord.ui.button(
        label="Back to Protection",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        custom_id="dank_protection:antinuke_trust:back:v1",
        row=3,
    )
    async def back_to_protection(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await _ack_protection_entry(interaction)
        if not await _require_setup_permission(interaction):
            return
        await _refresh_panel(interaction, content="Back to Protection Center.", section="antinuke")


class AntiNukeThresholdsModal(discord.ui.Modal):
    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(title="AntiNuke Detection Thresholds", timeout=300)

        self.window_seconds = discord.ui.TextInput(
            label="Detection window seconds",
            default=str(settings["antinuke_window_seconds"]),
            min_length=1,
            max_length=3,
            required=True,
        )

        self.channel_deletes = discord.ui.TextInput(
            label="Channel deletes before trigger",
            default=str(settings["antinuke_channel_delete_threshold"]),
            min_length=1,
            max_length=2,
            required=True,
        )

        self.role_deletes = discord.ui.TextInput(
            label="Role deletes before trigger",
            default=str(settings["antinuke_role_delete_threshold"]),
            min_length=1,
            max_length=2,
            required=True,
        )

        self.member_removals = discord.ui.TextInput(
            label="Mass bans/kicks before trigger",
            default=str(settings["antinuke_ban_threshold"]),
            min_length=1,
            max_length=2,
            required=True,
        )

        self.webhooks = discord.ui.TextInput(
            label="Webhook creates before trigger",
            default=str(settings["antinuke_webhook_create_threshold"]),
            min_length=1,
            max_length=2,
            required=True,
        )

        for item in (
            self.window_seconds,
            self.channel_deletes,
            self.role_deletes,
            self.member_removals,
            self.webhooks,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_antinuke_owner(interaction):
                return

            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return

            removal_threshold = _bounded_int(
                self.member_removals.value,
                default=5,
                minimum=2,
                maximum=50,
            )

            saved = await anti_nuke_service.save_antinuke_settings(
                int(guild.id),
                {
                    "antinuke_window_seconds": _bounded_int(
                        self.window_seconds.value,
                        default=15,
                        minimum=5,
                        maximum=120,
                    ),
                    "antinuke_channel_delete_threshold": _bounded_int(
                        self.channel_deletes.value,
                        default=3,
                        minimum=2,
                        maximum=25,
                    ),
                    "antinuke_role_delete_threshold": _bounded_int(
                        self.role_deletes.value,
                        default=3,
                        minimum=2,
                        maximum=25,
                    ),
                    "antinuke_ban_threshold": removal_threshold,
                    "antinuke_kick_threshold": removal_threshold,
                    "antinuke_webhook_create_threshold": _bounded_int(
                        self.webhooks.value,
                        default=3,
                        minimum=2,
                        maximum=25,
                    ),
                },
            )

            await _send_updated_protection_snapshot(
                interaction,
                "✅ AntiNuke thresholds saved. "
                f"Window `{saved['antinuke_window_seconds']}s`, "
                f"channels `{saved['antinuke_channel_delete_threshold']}`, "
                f"roles `{saved['antinuke_role_delete_threshold']}`, "
                f"bans/kicks `{saved['antinuke_ban_threshold']}`, "
                f"webhooks `{saved['antinuke_webhook_create_threshold']}`.",
            )

        await _guard_protection_action(
            interaction,
            "protection.antinuke.thresholds",
            action,
            defer=True,
        )


async def _open_antinuke_trusted_modal(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    settings = await anti_nuke_service.get_antinuke_settings(int(guild.id), refresh=True)
    await interaction.response.send_modal(AntiNukeTrustedIdsModal(settings))


async def _open_antinuke_trust_manager(
    interaction: discord.Interaction,
) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(
            interaction,
            "❌ This must be used inside a server.",
        )
        return

    settings = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    await interaction.response.send_message(
        _antinuke_trust_manager_text(guild, settings),
        view=AntiNukeTrustManagerView(),
        ephemeral=True,
    )


async def _open_antinuke_thresholds_modal(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    settings = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    await interaction.response.send_modal(AntiNukeThresholdsModal(settings))


_ANTINUKE_PRESET_DESCRIPTIONS = {
    "Balanced": "The default thresholds for trusted/delegated actors.",
    "Relaxed": "Higher thresholds for trusted/delegated actors doing bulk cleanup.",
    "Strict": "The lowest thresholds for trusted/delegated actors.",
}


async def _apply_antinuke_preset(interaction: discord.Interaction, preset_name: str) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    preset = anti_nuke_service.ANTINUKE_PRESETS.get(str(preset_name or ""))
    if preset is None:
        await _send_ephemeral(interaction, "❌ That AntiNuke preset is not available.")
        return

    # Only the existing flat threshold keys are written; no preset key is
    # stored, so the thresholds stay the single source of truth.
    saved = await anti_nuke_service.save_antinuke_settings(
        int(guild.id),
        dict(preset),
    )
    applied = anti_nuke_service.antinuke_preset_name(saved) or str(preset_name)
    await _refresh_panel(
        interaction,
        content=(
            f"✅ AntiNuke preset set to **{applied}**. These thresholds govern "
            "trusted/delegated actors; untrusted actors stay first-strike "
            "(threshold 1) under every preset."
        ),
        section="antinuke",
    )


class AntiNukePresetPickerView(DankPickerView):
    """House picker for the AntiNuke threshold presets.

    Picking a preset saves only that preset's flat threshold keys through
    save_antinuke_settings and refreshes the AntiNuke section. Back returns
    to the AntiNuke section untouched.
    """

    def __init__(self, *, author_id: int, settings: dict[str, Any]) -> None:
        self.author_id = int(author_id)
        current = anti_nuke_service.antinuke_preset_name(settings)

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            async def action() -> None:
                await _apply_antinuke_preset(interaction, value)

            await _guard_protection_action(
                interaction, "protection.antinuke.preset", action, defer=True,
            )

        async def on_home(interaction: discord.Interaction) -> None:
            await _refresh_panel(interaction, section="antinuke")

        super().__init__(
            author_id=self.author_id,
            choices=[
                make_choice(
                    name,
                    name,
                    description=_ANTINUKE_PRESET_DESCRIPTIONS[name],
                    default=(current == name),
                )
                for name in anti_nuke_service.ANTINUKE_PRESETS
            ],
            on_pick=on_pick,
            custom_id="dank_protection:antinuke_preset:v1",
            placeholder=f"Preset: {current or 'Custom'}",
            title="AntiNuke Preset",
            timeout=300,
            on_home=on_home,
            on_cancel=on_home,
            home_label="Back",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await safe_send_interaction(interaction, content="Open your own Protection Center with `/dank protection` so settings stay clear.", ephemeral=True, action_name="protection.owner_check")
            return False
        return True


async def _open_antinuke_preset_picker(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return

    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    settings = await anti_nuke_service.get_antinuke_settings(int(guild.id))
    message = getattr(interaction, "message", None)
    embeds = getattr(message, "embeds", None) if message is not None else None
    await interaction.response.edit_message(
        embed=embeds[0] if embeds else None,
        view=AntiNukePresetPickerView(
            author_id=int(interaction.user.id),
            settings=settings,
        ),
    )


class SpamGuardSettingsModal(discord.ui.Modal):
    def __init__(self, spam: dict[str, Any]) -> None:
        super().__init__(title="Edit Spam Guard")
        self.current_mode = _normalize_spam_mode_for_ui(spam.get("mode", "timeout"))
        self.window_seconds = discord.ui.TextInput(label="Watch window seconds", default=str(spam.get("window_seconds", 12)), min_length=1, max_length=4, required=True)
        self.message_threshold = discord.ui.TextInput(label="Messages allowed in window", default=str(spam.get("message_threshold", 5)), min_length=1, max_length=3, required=True)
        self.duplicate_threshold = discord.ui.TextInput(label="Duplicate messages allowed", default=str(spam.get("duplicate_threshold", 3)), min_length=1, max_length=3, required=True)
        self.invite_threshold = discord.ui.TextInput(label="Invite links allowed in window", default=str(spam.get("invite_threshold", 2)), min_length=1, max_length=3, required=True)
        self.timeout_minutes = discord.ui.TextInput(label="Timeout minutes when triggered", default=str(spam.get("timeout_minutes", 30)), min_length=1, max_length=4, required=True)
        for item in (self.window_seconds, self.message_threshold, self.duplicate_threshold, self.invite_threshold, self.timeout_minutes):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            member = interaction.user if isinstance(interaction.user, discord.Member) else None
            patch = {
                "enabled": True,
                "mode": self.current_mode,
                "apply_to_verified_users": True,
                "block_external_invites_only": True,
                "allow_server_invites": True,
                "window_seconds": _bounded_int(self.window_seconds.value, default=12, minimum=5, maximum=60),
                "message_threshold": _bounded_int(self.message_threshold.value, default=5, minimum=2, maximum=20),
                "duplicate_threshold": _bounded_int(self.duplicate_threshold.value, default=3, minimum=2, maximum=10),
                "invite_threshold": _bounded_int(self.invite_threshold.value, default=2, minimum=1, maximum=10),
                "multi_invite_immediate": 2,
                "delete_history": 8,
                "timeout_minutes": _bounded_int(self.timeout_minutes.value, default=30, minimum=1, maximum=10080),
                "cooldown_seconds": 20,
            }
            spam_settings, persisted = await _save_spam_settings(int(guild.id), patch, member)
            await _refresh_panel(
                interaction,
                content=(
                    "✅ Spam Guard updated. "
                    f"Window `{spam_settings.get('window_seconds')}`s, messages `{spam_settings.get('message_threshold')}`, duplicates `{spam_settings.get('duplicate_threshold')}`, "
                    f"invite threshold `{spam_settings.get('invite_threshold')}`, timeout `{spam_settings.get('timeout_minutes')}`m. Saving: {'DB-backed' if persisted else 'runtime/fallback'}."
                ),
            )

        await _guard_protection_action(interaction, "protection.spam_detection_modal", action, defer=True)


async def _set_spam_response_mode(interaction: discord.Interaction, mode: str) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    clean_mode = _normalize_spam_mode_for_ui(mode)
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    settings, persisted = await _save_spam_settings(int(guild.id), {"enabled": True, "mode": clean_mode}, member)
    await _refresh_panel(
        interaction,
        content=(
            f"✅ Spam Guard response set to **{SPAM_MODE_LABELS[clean_mode]}** "
            f"(`{settings.get('mode', clean_mode)}`). Saving: {'DB-backed' if persisted else 'runtime/fallback'}."
        ),
    )


class SpamResponseModePickerView(DankPickerView):
    """House picker for the Spam Guard response action.

    Keeps the old mode select's gate and save exactly: the pick runs
    the same guarded action, which saves {"enabled": True, "mode": ...}
    through _set_spam_response_mode and refreshes the Protection
    panel. Back/Close returns to the Spam Guard editor untouched.
    """

    def __init__(self, *, author_id: int, spam: dict[str, Any]) -> None:
        self.author_id = int(author_id)
        self.spam = dict(spam or {})
        clean = _normalize_spam_mode_for_ui(self.spam.get("mode", "timeout"))

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            async def action() -> None:
                await _set_spam_response_mode(interaction, value)

            await _guard_protection_action(interaction, "protection.spam_response_mode", action, defer=True)

        async def on_home(interaction: discord.Interaction) -> None:
            await interaction.response.edit_message(
                view=SpamGuardEditorView(author_id=self.author_id, spam=self.spam),
            )

        super().__init__(
            author_id=self.author_id,
            choices=[
                make_choice("Alert Only", "log_only", description="Log the incident without punishment.", default=clean == "log_only"),
                make_choice("Delete Messages", "delete_only", description="Delete matching spam messages only.", default=clean == "delete_only"),
                make_choice("Timeout User", "timeout", description="Delete matching spam and timeout the user.", default=clean == "timeout"),
                make_choice("Quarantine + Restore", "quarantine", description="Move to quarantine and show staff restore.", default=clean == "quarantine"),
                make_choice("Kick User", "kick", description="Delete matching spam and kick the user.", default=clean == "kick"),
                make_choice("Ban User", "ban", description="Delete matching spam and ban the user.", default=clean == "ban"),
            ],
            on_pick=on_pick,
            custom_id="dank_protection:spam_response_mode:v2",
            placeholder=f"Response action: {SPAM_MODE_LABELS.get(clean, 'Timeout User')}",
            title="Spam Guard Actions",
            timeout=300,
            on_home=on_home,
            on_cancel=on_home,
            home_label="Back",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await safe_send_interaction(interaction, content="Open your own Protection Center so settings stay clear.", ephemeral=True, action_name="protection.editor.owner_check")
            return False
        return True


class SpamResponseModeOpenButton(discord.ui.Button):
    """Swaps the Spam Guard editor for the response-action picker on the same message."""

    def __init__(self, spam: dict[str, Any]) -> None:
        clean = _normalize_spam_mode_for_ui((spam or {}).get("mode", "timeout"))
        super().__init__(
            label=f"Response Action: {SPAM_MODE_LABELS.get(clean, 'Timeout User')}",
            emoji="⚖️",
            style=discord.ButtonStyle.primary,
            custom_id="dank_protection:spam_response_mode:open:v1",
            row=0,
        )
        self.spam = dict(spam or {})

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, SpamGuardEditorView) or not await view.interaction_check(interaction):
            return
        message = getattr(interaction, "message", None)
        embeds = getattr(message, "embeds", None) if message is not None else None
        await interaction.response.edit_message(
            embed=embeds[0] if embeds else None,
            view=SpamResponseModePickerView(author_id=view.author_id, spam=self.spam),
        )


class SpamGuardActionSettingsModal(discord.ui.Modal, title="Spam Guard Actions"):
    def __init__(self, spam: dict[str, Any]) -> None:
        super().__init__(timeout=300)
        self.timeout_minutes = discord.ui.TextInput(label="Timeout minutes", default=str(spam.get("timeout_minutes", 30)), min_length=1, max_length=5, required=True)
        self.delete_history = discord.ui.TextInput(label="Matching messages to delete", default=str(spam.get("delete_history", 8)), min_length=1, max_length=3, required=True)
        self.cooldown_seconds = discord.ui.TextInput(label="Repeat action cooldown seconds", default=str(spam.get("cooldown_seconds", 20)), min_length=1, max_length=4, required=True)
        self.quarantine_role_id = discord.ui.TextInput(label="Quarantine role ID, optional", default=str(spam.get("quarantine_role_id", "")), required=False, max_length=25)
        self.allowed_invite_codes = discord.ui.TextInput(label="Allowed invite codes, optional", default=", ".join(list(spam.get("allowed_invite_codes") or [])), required=False, style=discord.TextStyle.paragraph, max_length=1000)
        for item in (self.timeout_minutes, self.delete_history, self.cooldown_seconds, self.quarantine_role_id, self.allowed_invite_codes):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            role_id = str(self.quarantine_role_id.value or "").strip()
            if role_id and not role_id.isdigit():
                await _send_ephemeral(interaction, "❌ Quarantine role ID must be blank or a numeric role ID.")
                return
            member = interaction.user if isinstance(interaction.user, discord.Member) else None
            patch = {
                "timeout_minutes": _bounded_int(self.timeout_minutes.value, default=30, minimum=1, maximum=10080),
                "delete_history": _bounded_int(self.delete_history.value, default=8, minimum=1, maximum=30),
                "cooldown_seconds": _bounded_int(self.cooldown_seconds.value, default=20, minimum=5, maximum=300),
                "quarantine_role_id": role_id,
                "allowed_invite_codes": _parse_csvish_codes(str(self.allowed_invite_codes.value or "")),
            }
            settings, persisted = await _save_spam_settings(int(guild.id), patch, member)
            await _refresh_panel(
                interaction,
                content=(
                    "✅ Spam Guard action settings updated. "
                    f"Timeout `{settings.get('timeout_minutes')}`m, delete `{settings.get('delete_history')}`, cooldown `{settings.get('cooldown_seconds')}`s. "
                    f"Saving: {'DB-backed' if persisted else 'runtime/fallback'}."
                ),
            )

        await _guard_protection_action(interaction, "protection.spam_action_modal", action, defer=True)


class SpamGuardDetectionButton(discord.ui.Button):
    def __init__(self, spam: dict[str, Any]):
        super().__init__(label="Edit Detection", emoji="📊", style=discord.ButtonStyle.secondary, custom_id="dank_protection:spam_edit_detection", row=1)
        self.spam = dict(spam or {})

    async def callback(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await interaction.response.send_modal(SpamGuardSettingsModal(self.spam))

        await _guard_protection_action(interaction, "protection.open_spam_detection_modal", action, defer=False)


class SpamGuardActionsButton(discord.ui.Button):
    def __init__(self, spam: dict[str, Any]):
        super().__init__(label="Action Settings", emoji="⚖️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:spam_edit_actions", row=1)
        self.spam = dict(spam or {})

    async def callback(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await interaction.response.send_modal(SpamGuardActionSettingsModal(self.spam))

        await _guard_protection_action(interaction, "protection.open_spam_action_modal", action, defer=False)


class SpamGuardEditorView(discord.ui.View):
    def __init__(self, *, author_id: int, spam: dict[str, Any]):
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        self.spam = dict(spam or {})
        self.add_item(SpamResponseModeOpenButton(self.spam))
        self.add_item(SpamGuardDetectionButton(self.spam))
        self.add_item(SpamGuardActionsButton(self.spam))

    @discord.ui.button(
        label="Back to Protection",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        custom_id="dank_protection:spamguard_editor:back:v1",
        row=2,
    )
    async def back_to_protection(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        _ = button
        await _ack_protection_entry(interaction)
        if not await _require_setup_permission(interaction):
            return
        await _refresh_panel(interaction, content="Back to Protection Center.", section="spam")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != int(self.author_id):
            await safe_send_interaction(interaction, content="Open your own Protection Center so settings stay clear.", ephemeral=True, action_name="protection.editor.owner_check")
            return False
        return True


async def _open_spamguard_editor(interaction: discord.Interaction) -> None:
    if not await _require_setup_permission(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return

    spam, spam_source = await _load_spam_settings(int(guild.id))
    mode = _normalize_spam_mode_for_ui(spam.get("mode", "timeout"))
    embed = discord.Embed(
        title="🛡️ Spam Guard Actions",
        description=(
            "Choose what happens after Dank Shield detects behavior spam, invite floods, or likely hacked-account activity.\n\n"
            "**Detection Numbers** = message speed, duplicate threshold, invite threshold.\n"
            "**Action Settings** = timeout length, spam messages deleted, quarantine role, allowed invite codes."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Current response", value=f"**Action:** {SPAM_MODE_LABELS.get(mode, mode)} (`{mode}`)\n**Saving:** `{spam_source}`", inline=False)
    embed.add_field(
        name="Current numbers",
        value=(
            f"Window `{spam.get('window_seconds', '—')}s` • Messages `{spam.get('message_threshold', '—')}` • Duplicates `{spam.get('duplicate_threshold', '—')}`\n"
            f"Invite threshold `{spam.get('invite_threshold', '—')}` • Timeout `{spam.get('timeout_minutes', '—')}m` • Delete `{spam.get('delete_history', '—')}`"
        ),
        inline=False,
    )
    await _send_ephemeral(interaction, embed=embed, view=SpamGuardEditorView(author_id=int(interaction.user.id), spam=spam), allowed_mentions=discord.AllowedMentions.none())


class AddFilterModal(discord.ui.Modal, title="Add Automod Filter"):
    word = discord.ui.TextInput(label="Word or phrase to block", max_length=80, required=True, placeholder="Example: scam phrase")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            await _add_bad_word(interaction, str(self.word.value))

        await _guard_protection_action(interaction, "protection.add_filter_modal", action, defer=True)


class TestFilterModal(discord.ui.Modal, title="Test Protection Filter"):
    text = discord.ui.TextInput(label="Text to test privately", style=discord.TextStyle.paragraph, max_length=700, required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        async def action() -> None:
            await _test_text(interaction, str(self.text.value))

        await _guard_protection_action(interaction, "protection.test_filter_modal", action, defer=True)


class StarterPackImportModal(discord.ui.Modal, title="Import Starter Filter Pack"):
    terms = discord.ui.TextInput(
        label="Paste vetted line-delimited filter terms",
        style=discord.TextStyle.paragraph,
        max_length=3500,
        required=True,
        placeholder="Paste one term or phrase per line. Review source quality first.",
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return

            cfg = await get_guild_config(int(guild.id), refresh=True)
            merged, imported_count, skipped = _merge_imported_filter_terms(
                _cfg_value(cfg, "automod_bad_words", ""),
                self.terms.value,
            )
            if imported_count <= 0:
                await _send_ephemeral(
                    interaction,
                    "⚪ No new valid terms were imported. They may already exist, be invalid, or exceed the filter-pack limits.",
                )
                return

            await _save_automod(
                int(guild.id),
                {
                    "automod_enabled": True,
                    "automod_bad_words": ",".join(merged),
                    "automod_filter_pack_imported_count": imported_count,
                    "automod_filter_pack_skipped_count": skipped,
                    "automod_filter_pack_updated_by_id": str(int(interaction.user.id)),
                    "automod_updated_by_id": str(int(interaction.user.id)),
                },
            )
            await _send_ephemeral(
                interaction,
                (
                    f"✅ Imported **{imported_count}** starter-pack filters. "
                    f"Skipped `{skipped}` duplicates/invalid entries. "
                    "Use **Test** in Protection Center to verify bypass behavior."
                ),
            )

        await _guard_protection_action(interaction, "protection.import_filter_pack_modal", action, defer=True)


class RestoreMemberModal(discord.ui.Modal, title="Restore Member"):
    user_id = discord.ui.TextInput(
        label="Discord user ID",
        placeholder="Paste the exact user ID to restore",
        min_length=5,
        max_length=25,
        required=True,
    )
    reason = discord.ui.TextInput(
        label="Reason for owner restore",
        placeholder="False positive, appeal approved, trusted again…",
        max_length=300,
        required=False,
        style=discord.TextStyle.paragraph,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return

            actor_id = int(getattr(interaction.user, "id", 0) or 0)
            owner_id = int(getattr(guild, "owner_id", 0) or 0)
            if actor_id <= 0 or actor_id != owner_id:
                await _send_ephemeral(
                    interaction,
                    "❌ Only the **physical server owner** can clear AntiNuke hostile reputation.",
                )
                return

            raw_user_id = str(self.user_id.value or "").strip()
            if not raw_user_id.isdigit():
                await _send_ephemeral(interaction, "❌ Enter a numeric Discord user ID.")
                return
            target_id = int(raw_user_id)
            if target_id <= 0 or target_id == owner_id:
                await _send_ephemeral(interaction, "❌ That Discord user ID cannot be restored here.")
                return

            from .. import anti_nuke_hostile_actor_runtime as hostile_runtime

            current = await hostile_runtime.get_actor_reputation(
                int(guild.id),
                target_id,
                refresh=True,
            )
            hostile_cleared = False
            if current and current.get("active"):
                hostile_cleared = await hostile_runtime.clear_hostile_reputation_for_owner_intent(
                    guild,
                    target_id,
                    actor_id=actor_id,
                    reason=(
                        str(self.reason.value or "").strip()
                        or "Physical server owner restored this Discord ID from Protection Center"
                    ),
                )
                if not hostile_cleared:
                    await _send_ephemeral(
                        interaction,
                        "❌ The hostile record could not be cleared durably, so I stopped before changing the Discord ban.",
                    )
                    return

            target = discord.Object(id=target_id)
            was_banned = False
            try:
                ban_entry = await guild.fetch_ban(target)
                target = getattr(ban_entry, "user", None) or target
                was_banned = True
            except discord.NotFound:
                was_banned = False
            except discord.Forbidden:
                await _send_ephemeral(
                    interaction,
                    "❌ I could not check the Discord ban list. I need **Ban Members** permission.",
                )
                return

            if was_banned:
                try:
                    await guild.unban(
                        target,
                        reason=(
                            str(self.reason.value or "").strip()
                            or f"Dank Shield owner restore by {interaction.user} ({actor_id})"
                        ),
                    )
                except discord.Forbidden:
                    await _send_ephemeral(
                        interaction,
                        "❌ The AntiNuke record was cleared, but Discord would not let me unban that user. Check **Ban Members** permission.",
                    )
                    return

            notes = []
            if hostile_cleared:
                notes.append("AntiNuke hostile reputation cleared")
            elif current and not current.get("active"):
                notes.append("AntiNuke hostile reputation was already cleared")
            else:
                notes.append("no active AntiNuke hostile reputation existed")
            notes.append("Discord ban removed" if was_banned else "user was not currently Discord-banned")
            await _send_ephemeral(
                interaction,
                "✅ Restore complete for "
                f"`{target_id}`: "
                + "; ".join(notes)
                + ".",
            )

        await _guard_protection_action(
            interaction,
            "protection.antinuke.restore_member",
            action,
            defer=True,
        )


class _ProtectionSectionPickerView(DankPickerView):
    """House picker for switching Protection Center sections.

    Keeps the old section select's gate: setup permission is re-checked
    on every switch before the panel refreshes at the chosen section.
    """

    def __init__(self, *, author_id: int, current: str) -> None:
        self.author_id = int(author_id)
        self.current = current

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            if not await _require_setup_permission(interaction):
                return
            await _refresh_panel(interaction, section=value)

        async def on_home(interaction: discord.Interaction) -> None:
            await _refresh_panel(interaction, section=self.current)

        super().__init__(
            author_id=self.author_id,
            choices=[
                make_choice(label, key, description=hint, default=(current == key))
                for key, label, hint in _PROTECTION_SECTIONS
            ],
            on_pick=on_pick,
            custom_id="dank_protection:section:v2",
            placeholder="Choose what to manage",
            title="Protection Center",
            timeout=PRIVATE_MENU_TTL_SECONDS,
            on_home=on_home,
            home_label="Back",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await safe_send_interaction(interaction, content="Open your own Protection Center with `/dank protection` so settings stay clear.", ephemeral=True, action_name="protection.owner_check")
            return False
        return True


class _ProtectionSectionOpenButton(discord.ui.Button):
    """Swaps the Protection Center panel for the section picker on the same message."""

    def __init__(self, *, author_id: int, section: str) -> None:
        super().__init__(
            label="Switch Section", emoji="🧭",
            style=discord.ButtonStyle.secondary,
            custom_id="dank_protection:section:open:v1", row=0,
        )
        self.author_id = int(author_id)
        self.section = section

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ProtectionCenterView) or not await view.interaction_check(interaction):
            return
        message = getattr(interaction, "message", None)
        embeds = getattr(message, "embeds", None) if message is not None else None
        await interaction.response.edit_message(
            embed=embeds[0] if embeds else None,
            view=_ProtectionSectionPickerView(author_id=self.author_id, current=self.section),
        )



# ---------------------------------------------------------------------------
# Security depth (deepening Slice 8): raid section controls.
#
# These buttons are built dynamically in ProtectionCenterView.__init__
# instead of @discord.ui.button decorators: the class already carries
# 23 decorated buttons and Discord caps a view at 25 children.
# ---------------------------------------------------------------------------

_SECURITY_DEPTH_BUTTONS = {
    "panic_auto": ("Panic Auto-Trigger", "🚨"),
    "panic_auto_lift": ("Panic Auto-Lift", "⏱️"),
    "raid_mode": ("Raid Mode", "🛡️"),
    "raid_settings": ("Raid Settings", "⚙️"),
    "honeypot": ("Honeypot", "🍯"),
    "join_gate": ("Join Gate", "🚪"),
    "join_gate_score": ("Join Gate Score", "🎯"),
}


def _decorate_security_depth_button(button: discord.ui.Button, cfg: Any) -> None:
    settings = security_depth_service.settings_from_config(cfg)
    name = getattr(button, "action_name", "")
    if name == "panic_auto":
        button.label = f"Panic Auto-Trigger: {'ON' if settings.panic_auto_trigger else 'OFF'}"
        button.style = discord.ButtonStyle.danger if settings.panic_auto_trigger else discord.ButtonStyle.secondary
    elif name == "panic_auto_lift":
        lift = settings.panic_auto_lift_minutes
        button.label = f"Auto-Lift: {lift}m" if lift > 0 else "Auto-Lift: Never"
    elif name == "raid_mode":
        button.label = f"Raid Mode: {'ON' if settings.raid_mode_enabled else 'OFF'}"
        button.style = discord.ButtonStyle.danger if settings.raid_mode_enabled else discord.ButtonStyle.secondary
    elif name == "honeypot":
        button.label = "Honeypot: Set" if settings.honeypot_channel_id else "Honeypot: Not Set"
    elif name == "join_gate":
        gate = join_gate_service.settings_from_config(cfg)
        button.label = f"Join Gate: {gate.mode.upper()}"
        button.style = (
            discord.ButtonStyle.danger if gate.mode in {"kick", "ban"}
            else discord.ButtonStyle.primary if gate.mode == "flag"
            else discord.ButtonStyle.secondary
        )
    elif name == "join_gate_score":
        gate = join_gate_service.settings_from_config(cfg)
        button.label = f"Join Gate Score: {gate.threshold}"


async def _save_security_depth(guild_id: int, **patch: Any) -> security_depth_service.SecurityDepthSettings:
    cfg = await get_guild_config(int(guild_id), refresh=True)
    current = security_depth_service.settings_from_config(cfg)
    updated = dataclasses.replace(current, **patch)
    await upsert_guild_config(
        int(guild_id),
        {security_depth_service.SETTINGS_KEY: security_depth_service.settings_payload(updated)},
    )
    return updated


async def _save_join_gate(guild_id: int, **patch: Any) -> join_gate_service.JoinGateSettings:
    cfg = await get_guild_config(int(guild_id), refresh=True)
    current = join_gate_service.settings_from_config(cfg)
    updated = dataclasses.replace(current, **patch)
    await upsert_guild_config(
        int(guild_id),
        {join_gate_service.SETTINGS_KEY: join_gate_service.settings_payload(updated)},
    )
    return updated


async def _cycle_join_gate(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    current = join_gate_service.settings_from_config(cfg)
    modes = join_gate_service.MODES
    next_mode = modes[(modes.index(current.mode) + 1) % len(modes)]
    updated = await _save_join_gate(int(guild.id), mode=next_mode)
    notes = {
        "off": "🚪 Join gate is now **OFF**. Nothing changes; Dank still scores and alerts as today.",
        "flag": (
            f"🚩 Join gate is now **FLAG**. Joining members with a risk score of "
            f"**{updated.threshold} or higher** are reported to the mod log and left alone."
        ),
        "kick": (
            f"🚪 Join gate is now **KICK**. Joining members with a risk score of "
            f"**{updated.threshold} or higher** are kicked on join."
        ),
        "ban": (
            f"🔨 Join gate is now **BAN**. Joining members with a risk score of "
            f"**{updated.threshold} or higher** are banned on join."
        ),
    }
    await _refresh_panel(interaction, content=notes[updated.mode], section="raid")


class JoinGateScoreModal(discord.ui.Modal):
    def __init__(self, settings: join_gate_service.JoinGateSettings) -> None:
        super().__init__(title="Join Gate Score", timeout=300)
        self.threshold = discord.ui.TextInput(
            label="Risk score that triggers the gate (1-100)",
            placeholder="70",
            default=str(settings.threshold),
            required=True,
            max_length=3,
        )
        self.add_item(self.threshold)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_antinuke_owner(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            raw = str(self.threshold.value or "").strip()
            if not raw.isdigit() or not (join_gate_service.THRESHOLD_MIN <= int(raw) <= join_gate_service.THRESHOLD_MAX):
                await _send_ephemeral(
                    interaction,
                    "❌ Use a whole number from 1 to 100 for the join gate score.",
                )
                return
            updated = await _save_join_gate(int(guild.id), threshold=int(raw))
            await _send_ephemeral(
                interaction,
                f"🎯 Join gate score saved: the gate now acts on joining members "
                f"with a risk score of **{updated.threshold} or higher** "
                f"(mode: **{updated.mode}**).",
            )

        await _guard_protection_action(interaction, "protection.join_gate_score", action, defer=True)


async def _toggle_panic_auto(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    current = security_depth_service.settings_from_config(cfg)
    updated = await _save_security_depth(int(guild.id), panic_auto_trigger=not current.panic_auto_trigger)
    note = (
        "🚨 Panic auto-trigger is now **ON**. After an AntiNuke containment, "
        "Panic mode engages by itself."
        if updated.panic_auto_trigger else
        "Panic auto-trigger is now **OFF**. Panic mode only engages when a person presses it."
    )
    await _refresh_panel(interaction, content=note, section="raid")


async def _toggle_raid_mode(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    current = security_depth_service.settings_from_config(cfg)
    updated = await _save_security_depth(int(guild.id), raid_mode_enabled=not current.raid_mode_enabled)
    note = (
        "🛡️ Acting raid mode is now **ON**. A RaidGuard alert pauses invites "
        "and kicks too-new accounts on join until the timer ends."
        if updated.raid_mode_enabled else
        "Acting raid mode is now **OFF**. RaidGuard goes back to alerting only."
    )
    await _refresh_panel(interaction, content=note, section="raid")


class PanicAutoLiftModal(discord.ui.Modal):
    def __init__(self, settings: security_depth_service.SecurityDepthSettings) -> None:
        super().__init__(title="Panic Auto-Lift", timeout=300)
        self.minutes = discord.ui.TextInput(
            label="Lift panic mode after this many minutes",
            placeholder="15 — or 0 for never (lift by hand)",
            default=str(settings.panic_auto_lift_minutes),
            required=True,
            max_length=3,
        )
        self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_antinuke_owner(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            raw = str(self.minutes.value or "").strip()
            if not raw.isdigit() or int(raw) > security_depth_service.PANIC_AUTO_LIFT_MAX:
                await _send_ephemeral(
                    interaction,
                    f"❌ Use a whole number from 0 to {security_depth_service.PANIC_AUTO_LIFT_MAX} minutes.",
                )
                return
            updated = await _save_security_depth(int(guild.id), panic_auto_lift_minutes=int(raw))
            await _send_ephemeral(
                interaction,
                "⏱️ Panic auto-lift saved: "
                + (f"panic mode lifts itself after **{updated.panic_auto_lift_minutes} minutes**."
                   if updated.panic_auto_lift_minutes > 0 else
                   "panic mode **never** lifts itself — a person lifts it by hand."),
            )

        await _guard_protection_action(interaction, "protection.panic_auto_lift", action, defer=True)


class RaidSettingsModal(discord.ui.Modal):
    def __init__(self, settings: security_depth_service.SecurityDepthSettings) -> None:
        super().__init__(title="Raid Mode Settings", timeout=300)
        self.min_age = discord.ui.TextInput(
            label="Minimum account age (days, 1-90)",
            default=str(settings.raid_min_account_age_days),
            required=True,
            max_length=2,
        )
        self.duration = discord.ui.TextInput(
            label="Raid mode length (minutes, 5-240)",
            default=str(settings.raid_duration_minutes),
            required=True,
            max_length=3,
        )
        self.add_item(self.min_age)
        self.add_item(self.duration)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        async def action() -> None:
            if not await _require_antinuke_owner(interaction):
                return
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            age_raw = str(self.min_age.value or "").strip()
            dur_raw = str(self.duration.value or "").strip()
            if not age_raw.isdigit() or not (1 <= int(age_raw) <= 90):
                await _send_ephemeral(interaction, "❌ Minimum account age must be a whole number from 1 to 90 days.")
                return
            if not dur_raw.isdigit() or not (5 <= int(dur_raw) <= 240):
                await _send_ephemeral(interaction, "❌ Raid mode length must be a whole number from 5 to 240 minutes.")
                return
            updated = await _save_security_depth(
                int(guild.id),
                raid_min_account_age_days=int(age_raw),
                raid_duration_minutes=int(dur_raw),
            )
            await _send_ephemeral(
                interaction,
                f"🛡️ Raid settings saved: accounts younger than **{updated.raid_min_account_age_days} day(s)** "
                f"are kicked during raid mode, which lasts **{updated.raid_duration_minutes} minutes**.",
            )

        await _guard_protection_action(interaction, "protection.raid_settings", action, defer=True)


class HoneypotView(discord.ui.View):
    """Trap-channel setup: pick the channel, choose the punishment."""

    def __init__(self, *, author_id: int, settings: security_depth_service.SecurityDepthSettings) -> None:
        super().__init__(timeout=PRIVATE_MENU_TTL_SECONDS)
        self.author_id = int(author_id)
        self.settings = settings
        self.add_item(DankChannelSelect(
            author_id=self.author_id,
            on_pick=self._on_pick_channel,
            placeholder="Choose the honeypot (trap) channel…",
            channel_types=[discord.ChannelType.text],
            row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await safe_send_interaction(interaction, content="Open your own Protection Center to change the honeypot.", ephemeral=True, action_name="honeypot.owner_check")
            return False
        return True

    async def _save_and_note(self, interaction: discord.Interaction, note: str, **patch: Any) -> None:
        guild = interaction.guild
        if guild is None:
            await _send_ephemeral(interaction, "❌ This must be used inside a server.")
            return
        self.settings = await _save_security_depth(int(guild.id), **patch)
        await self._edit(interaction, note)

    async def _edit(self, interaction: discord.Interaction, note: str) -> None:
        s = self.settings
        embed = discord.Embed(
            title="🍯 Honeypot Channel",
            description=(
                f"Channel: **{f'<#{s.honeypot_channel_id}>' if s.honeypot_channel_id else 'Not set'}**\n"
                f"Action: **{'Kick' if s.honeypot_action == 'kick' else f'Timeout {s.honeypot_timeout_minutes} minutes'}**\n\n"
                "Anyone who is not staff and posts in the trap channel is "
                "punished and reported to the mod log. Pick a channel that "
                "looks tempting but nobody should ever post in."
            ),
            color=discord.Color.orange(),
        )
        embed.set_footer(text=note)
        for child in self.children:
            custom_id = str(getattr(child, "custom_id", "") or "")
            if custom_id == "dank_honeypot:action":
                child.label = f"Action: {'Kick' if s.honeypot_action == 'kick' else 'Timeout'}"
            elif custom_id == "dank_honeypot:clear":
                child.disabled = not s.honeypot_channel_id
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def _on_pick_channel(self, interaction: discord.Interaction, channel: Any) -> None:
        await _ack_protection_entry(interaction)
        if not await _require_antinuke_owner(interaction):
            return
        await self._save_and_note(
            interaction,
            f"✅ Honeypot channel set to #{getattr(channel, 'name', channel.id)}.",
            honeypot_channel_id=int(channel.id),
        )

    @discord.ui.button(label="Action: Timeout", emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="dank_honeypot:action", row=1)
    async def action_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _ack_protection_entry(interaction)
        if not await _require_antinuke_owner(interaction):
            return
        new_action = "kick" if self.settings.honeypot_action == "timeout" else "timeout"
        await self._save_and_note(
            interaction,
            f"✅ Honeypot action is now **{new_action}**.",
            honeypot_action=new_action,
        )

    @discord.ui.button(label="Timeout Minutes", emoji="⏱️", style=discord.ButtonStyle.secondary, custom_id="dank_honeypot:timeout", row=1)
    async def timeout_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await interaction.response.send_modal(HoneypotTimeoutModal(self))

    @discord.ui.button(label="Clear Honeypot", emoji="🧹", style=discord.ButtonStyle.danger, custom_id="dank_honeypot:clear", row=1)
    async def clear_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _ack_protection_entry(interaction)
        if not await _require_antinuke_owner(interaction):
            return
        await self._save_and_note(
            interaction,
            "✅ Honeypot cleared. No channel is trapped now.",
            honeypot_channel_id=0,
        )


class HoneypotTimeoutModal(discord.ui.Modal):
    def __init__(self, view: HoneypotView) -> None:
        super().__init__(title="Honeypot Timeout Length", timeout=300)
        self.view_ref = view
        self.minutes = discord.ui.TextInput(
            label="Timeout length in minutes (1-40320)",
            default=str(view.settings.honeypot_timeout_minutes),
            required=True,
            max_length=5,
        )
        self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ack_protection_entry(interaction)
        if not await _require_antinuke_owner(interaction):
            return
        raw = str(self.minutes.value or "").strip()
        if not raw.isdigit() or not (1 <= int(raw) <= 40320):
            await _send_ephemeral(interaction, "❌ Use a whole number from 1 to 40320 minutes (28 days).")
            return
        await self.view_ref._save_and_note(
            interaction,
            f"✅ Honeypot timeout is now **{int(raw)} minutes**.",
            honeypot_timeout_minutes=int(raw),
        )


async def _open_honeypot(interaction: discord.Interaction) -> None:
    if not await _require_antinuke_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        await _send_ephemeral(interaction, "❌ This must be used inside a server.")
        return
    cfg = await get_guild_config(int(guild.id), refresh=True)
    settings = security_depth_service.settings_from_config(cfg)
    view = HoneypotView(author_id=int(interaction.user.id), settings=settings)
    await view._edit(interaction, "Pick the trap channel, then choose the punishment.")


class _SecurityDepthButton(discord.ui.Button):
    """One raid-section button, built per panel (see the note above)."""

    def __init__(self, name: str) -> None:
        label, emoji = _SECURITY_DEPTH_BUTTONS[name]
        super().__init__(
            label=label,
            emoji=emoji,
            style=discord.ButtonStyle.secondary,
            custom_id=f"dank_protection:{name}",
        )
        self.action_name = name

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        name = self.action_name

        async def action() -> None:
            if name == "panic_auto":
                await _toggle_panic_auto(interaction)
            elif name == "raid_mode":
                await _toggle_raid_mode(interaction)
            elif name == "join_gate":
                await _cycle_join_gate(interaction)
            elif name == "honeypot":
                await _open_honeypot(interaction)
            elif name in {"panic_auto_lift", "raid_settings", "join_gate_score"}:
                guild = interaction.guild
                if guild is None:
                    await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                    return
                # send_modal is this branch's acknowledgement, and Discord
                # forbids it after a defer — so seed the modal from the
                # synchronous config cache (populated when the panel was
                # opened) instead of a DB-backed refresh before the ack.
                cfg = get_cached_guild_config(int(guild.id))
                if name == "join_gate_score":
                    gate = join_gate_service.settings_from_config(cfg)
                    await interaction.response.send_modal(JoinGateScoreModal(gate))
                    return
                settings = security_depth_service.settings_from_config(cfg)
                if name == "panic_auto_lift":
                    await interaction.response.send_modal(PanicAutoLiftModal(settings))
                else:
                    await interaction.response.send_modal(RaidSettingsModal(settings))

        await _guard_protection_action(
            interaction,
            f"protection.security_depth.{name}",
            action,
            defer=name not in {"panic_auto_lift", "raid_settings", "join_gate_score"},
        )


class ProtectionCenterView(discord.ui.View):
    def __init__(
        self,
        *,
        author_id: int,
        cfg: Any | None = None,
        spam: dict[str, Any] | None = None,
        degraded: bool = False,
        section: str = "overview",
    ) -> None:
        super().__init__(timeout=PRIVATE_MENU_TTL_SECONDS)
        self.author_id = int(author_id)
        self.cfg = cfg
        self.spam = dict(spam or {})
        self.degraded = bool(degraded)
        self.section = section if section in _PROTECTION_SECTION_BUTTONS else "overview"
        _decorate_quick_mode_buttons(self, cfg, self.spam)

        # Keep each original handler and custom_id; move controls into one
        # section at a time. Rebuild rows rather than crowding five full rows.
        existing = {str(getattr(item, "custom_id", "")): item
                    for item in self.children}
        self.clear_items()
        self.add_item(_ProtectionSectionOpenButton(author_id=self.author_id, section=self.section))
        visible = _PROTECTION_SECTION_BUTTONS[self.section] + ("refresh", "close")
        for index, name in enumerate(visible):
            if name in _SECURITY_DEPTH_BUTTONS:
                item = _SecurityDepthButton(name)
                _decorate_security_depth_button(item, cfg)
            else:
                item = existing[f"dank_protection:{name}"]
            item.row = 1 + index // 4
            self.add_item(item)


        if self.degraded:
            for child in list(self.children):
                custom_id = str(getattr(child, "custom_id", "") or "")
                if custom_id not in {"dank_protection:refresh", "dank_protection:close"}:
                    child.disabled = True
                elif custom_id == "dank_protection:refresh":
                    child.label = "Retry Live State"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await safe_send_interaction(interaction, content="Open your own Protection Center with `/dank protection` so settings stay clear.", ephemeral=True, action_name="protection.owner_check")
            return False
        return True

    @discord.ui.button(label="Safe", emoji="🟢", style=discord.ButtonStyle.success, custom_id="dank_protection:safe")
    async def safe_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _apply_protection_preset(interaction, "safe")

        await _guard_protection_action(interaction, "protection.safe", action, defer=True)

    @discord.ui.button(label="Strict", emoji="🔒", style=discord.ButtonStyle.primary, custom_id="dank_protection:strict")
    async def strict_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _apply_protection_preset(interaction, "strict")

        await _guard_protection_action(interaction, "protection.strict", action, defer=True)

    @discord.ui.button(label="Off", emoji="⏸️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:off")
    async def off_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _apply_protection_preset(interaction, "off")

        await _guard_protection_action(interaction, "protection.off", action, defer=True)

    @discord.ui.button(label="Edit Spam Guard", emoji="🛠️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:edit_spamguard", row=1)
    async def edit_spamguard_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _open_spamguard_editor(interaction)

        await _guard_protection_action(interaction, "protection.open_spamguard_editor", action, defer=False)

    @discord.ui.button(label="Invite Blocker", emoji="🛡️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:block_invites", row=0)
    async def block_invites_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_invite_shield(interaction)

        await _guard_protection_action(interaction, "protection.invite_blocker", action, defer=True)

    @discord.ui.button(label="Voice Safety", emoji="🎙️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:voice_safety", row=1)
    async def voice_safety_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            from .public_voice_safety import open_voice_safety_center

            await open_voice_safety_center(interaction)

        await _guard_protection_action(
            interaction,
            "protection.voice_safety",
            action,
            defer=False,
        )

    @discord.ui.button(label="Invite Settings", emoji="⚙️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:invite_settings", row=2)
    async def invite_settings_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            from .public_protection_invite_ui import open_invite_shield

            await open_invite_shield(interaction)

        await _guard_protection_action(
            interaction,
            "protection.invite_settings",
            action,
            defer=True,
        )

    @discord.ui.button(label="Link Shield", emoji="🔗", style=discord.ButtonStyle.secondary, custom_id="dank_protection:block_links", row=1)
    async def block_links_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_link_shield(interaction)

        await _guard_protection_action(interaction, "protection.link_shield", action, defer=True)

    @discord.ui.button(label="Add Filter", emoji="➕", style=discord.ButtonStyle.secondary, custom_id="dank_protection:add_filter", row=2)
    async def add_filter_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await interaction.response.send_modal(AddFilterModal())

        await _guard_protection_action(interaction, "protection.open_add_filter_modal", action, defer=False)

    @discord.ui.button(label="Import Pack", emoji="🌐", style=discord.ButtonStyle.secondary, custom_id="dank_protection:import_pack", row=2)
    async def import_pack_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await interaction.response.send_modal(StarterPackImportModal())

        await _guard_protection_action(interaction, "protection.open_import_filter_pack_modal", action, defer=False)

    @discord.ui.button(label="Test", emoji="🧪", style=discord.ButtonStyle.secondary, custom_id="dank_protection:test", row=2)
    async def test_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await interaction.response.send_modal(TestFilterModal())

        await _guard_protection_action(interaction, "protection.open_test_filter_modal", action, defer=False)

    @discord.ui.button(label="Allow Links", emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="dank_protection:allow_links", row=2)
    async def allow_links_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _set_link_policy(interaction, "allow_links")

        await _guard_protection_action(interaction, "protection.allow_links", action, defer=True)

    @discord.ui.button(label="Server Stats", emoji="📊", style=discord.ButtonStyle.secondary, custom_id="dank_protection:live_stats", row=3)
    async def live_stats_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            from .public_server_stats import open_server_stats_center
            await open_server_stats_center(interaction)

        await _guard_protection_action(
            interaction,
            "protection.server_stats",
            action,
            defer=False,
        )

    @discord.ui.button(label="Strict Lockdown", emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_strict_lockdown", row=3)
    async def antinuke_strict_lockdown_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_antinuke_strict_lockdown(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.strict_lockdown",
            action,
            defer=True,
        )

    @discord.ui.button(label="AntiNuke", emoji="⚪", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_toggle", row=4)
    async def antinuke_toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_antinuke(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.toggle",
            action,
            defer=True,
        )

    @discord.ui.button(label="Mode", emoji="🛡️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_mode", row=4)
    async def antinuke_mode_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_antinuke_mode(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.mode",
            action,
            defer=True,
        )

    @discord.ui.button(label="Trust Lists", emoji="✅", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_trusted", row=4)
    async def antinuke_trusted_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _open_antinuke_trust_manager(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.open_trusted",
            action,
            defer=False,
        )

    @discord.ui.button(label="Thresholds", emoji="📊", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_thresholds", row=4)
    async def antinuke_thresholds_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _open_antinuke_thresholds_modal(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.open_thresholds",
            action,
            defer=False,
        )

    # Decorator row is 1 only so the class-level layout fits Discord's
    # five-per-row limit (row 4 already holds five AntiNuke buttons);
    # ProtectionCenterView.__init__ re-rows visible items per section.
    @discord.ui.button(label="Preset", emoji="🎚️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_preset", row=1)
    async def antinuke_preset_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _open_antinuke_preset_picker(interaction)

        await _guard_protection_action(
            interaction,
            "protection.antinuke.open_preset",
            action,
            defer=False,
        )

    @discord.ui.button(label="Restore Member", emoji="♻️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:antinuke_restore_member", row=4)
    async def antinuke_restore_member_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            guild = interaction.guild
            if guild is None:
                await _send_ephemeral(interaction, "❌ This must be used inside a server.")
                return
            if int(getattr(interaction.user, "id", 0) or 0) != int(getattr(guild, "owner_id", 0) or 0):
                await _send_ephemeral(
                    interaction,
                    "❌ Only the **physical server owner** can restore a hostile AntiNuke identity.",
                )
                return
            await interaction.response.send_modal(RestoreMemberModal())

        await _guard_protection_action(
            interaction,
            "protection.antinuke.open_restore_member",
            action,
            defer=False,
        )

    # Decorator row is 3 only so the class-level layout fits Discord's
    # five-per-row limit (row 4 already holds five AntiNuke buttons);
    # ProtectionCenterView.__init__ re-rows visible items per section.
    @discord.ui.button(label="Panic mode", emoji="⚪", style=discord.ButtonStyle.secondary, custom_id="dank_protection:panic_mode", row=3)
    async def panic_mode_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await _toggle_panic_mode(interaction)

        await _guard_protection_action(
            interaction,
            "protection.panic_mode",
            action,
            defer=True,
        )

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="dank_protection:refresh", row=3)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            if not await _require_setup_permission(interaction):
                return
            await _refresh_panel(interaction, section=self.section)

        await _guard_protection_action(interaction, "protection.refresh", action, defer=True)

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.secondary, custom_id="dank_protection:close", row=3)
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button

        async def action() -> None:
            await interaction.response.edit_message(
                content="Protection Center closed. Reopen it with `/dank protection`.",
                embed=None,
                view=None,
            )

        await _guard_protection_action(interaction, "protection.close", action, defer=False)


@dank_group.command(name="protection", description="Open the unified Automod + Spam Guard + AntiNuke protection center.")
async def protection_center(interaction: discord.Interaction) -> None:
    await _ack_protection_entry(interaction)
    if not await _require_setup_permission(interaction):
        return

    async def action() -> None:
        await _refresh_panel(
            interaction,
            content="🛡️ Protection Center opened from `/dank protection`.",
        )

    await run_guarded_interaction(
        interaction,
        action,
        defer=True,
        ephemeral=True,
        action_name="/dank protection",
        error_title="❌ Protection Center failed safely",
        error_guidance=PROTECTION_ERROR_GUIDANCE,
    )


def register_public_protection_center_commands(bot: Any, tree: Any) -> None:
    _ = tree
    global _ATTACHED
    if _ATTACHED:
        return
    _ATTACHED = True
    from ..security_depth_runtime import install_security_depth_runtime

    install_security_depth_runtime(bot)
    from .public_voice_safety import register_voice_safety_consent

    register_voice_safety_consent(bot)
    try:
        print("✅ public_protection_center: attached /dank protection")
    except Exception:
        pass


__all__ = ["register_public_protection_center_commands"]