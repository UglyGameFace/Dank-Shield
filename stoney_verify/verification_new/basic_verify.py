from __future__ import annotations

"""Basic Discord-button verification flow.

This is the default public-server verification flow:
- new members keep the configured Unverified role
- the verification channel shows a Verify button
- clicking Verify grants Verified / effective Member access and removes Unverified
- no ID upload website, token, ticket, or old Dank Shield panel is involved
"""

import asyncio
import os
from typing import Any, Mapping, Optional

import discord

from stoney_verify.guild_config import (
    GUILD_CONFIG_TABLE_FALLBACKS,
    get_guild_config,
    upsert_guild_config,
)
from stoney_verify.globals import get_supabase
from stoney_verify.voice_safety_consent import (
    VOICE_SAFETY_DISCLOSURE_MARKER,
    verification_message_discloses_voice_safety,
)
from stoney_verify.setup_engine.loader import snapshot_from_config
from stoney_verify.startup_guards.discord_api_safety import fetch_message_with_api_safety
from stoney_verify.setup_engine.verification_modes import (
    BASIC_VERIFY_CUSTOM_ID,
    BASIC_VERIFY_FOOTER,
    LEGACY_BASIC_VERIFY_FOOTERS,
    basic_verify_allowed_for_guild,
    basic_verify_disabled_reason,
)

_BASIC_VERIFY_LOCKS: dict[str, asyncio.Lock] = {}
_BASIC_VERIFY_INTERACTION_CLAIMS: dict[int, float] = {}
_BASIC_VERIFY_INTERACTION_CLAIM_TTL_SECONDS = 15 * 60.0
_BASIC_VERIFY_INTERACTION_CLAIM_MAX = 4096
_RUNTIME_VIEW_REGISTERED = False
_RUNTIME_FALLBACK_LISTENER_REGISTERED = False
_RUNTIME_REGISTRATION_ERROR: str = ""
_BASIC_VERIFY_PANEL_MESSAGE_ID_KEY = "basic_verify_panel_message_id"
_BASIC_VERIFY_PANEL_APPLICATION_ID_KEY = "basic_verify_panel_application_id"
_BASIC_VERIFY_PANEL_COMPONENT_ID_KEY = "basic_verify_panel_component_id"
_BASIC_VERIFY_PANEL_EMBED_VERSION_KEY = "basic_verify_panel_embed_version"
_BASIC_VERIFY_PANEL_EMBED_VERSION = 2
_RUNTIME_READY_RECONCILER_REGISTERED = False
_RUNTIME_READY_RECONCILE_STARTED = False
_BOUND_PANEL_MESSAGE_IDS: set[int] = set()


def _env_int(name: str, default: int) -> int:
    try:
        raw = str(os.getenv(name, "") or "").strip()
        if not raw:
            return int(default)
        return max(0, int(raw))
    except Exception:
        return int(default)


def _legacy_panel_backfill_wave_size() -> int:
    # Existing installations created before panel-message persistence need one
    # bounded history lookup. Process those migrations in fair background waves,
    # but never permanently skip a guild just because an earlier wave was full.
    configured = _env_int("DANK_BASIC_VERIFY_LEGACY_PANEL_BACKFILL_PER_WAVE", 0)
    if configured <= 0:
        # Backward-compatible interpretation of the old per-start setting:
        # it now controls wave size rather than becoming a permanent skip cap.
        configured = _env_int("DANK_BASIC_VERIFY_LEGACY_PANEL_BACKFILL_PER_START", 50)
    return max(1, min(200, configured))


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


def _claim_basic_verify_interaction(interaction: Any) -> bool:
    """Atomically let exactly one dispatcher own one Discord interaction ID.

    Basic Verify intentionally has both a persistent View callback and an
    emergency on_interaction fallback. Under event-loop or network delay, both
    routes can observe response.is_done() == False before either defer finishes.
    Claiming synchronously by Discord interaction ID prevents the second route
    from issuing a duplicate acknowledgement (Discord 40060) or repeating role
    work while preserving the fallback when the persistent callback never runs.
    """

    interaction_id = _safe_int(getattr(interaction, "id", 0), 0)
    if interaction_id <= 0:
        # Test doubles or malformed events without a real Discord interaction ID
        # cannot be safely cross-dispatch deduplicated.
        return True

    try:
        now = float(asyncio.get_running_loop().time())
    except Exception:
        now = 0.0

    if interaction_id in _BASIC_VERIFY_INTERACTION_CLAIMS:
        return False

    if now > 0:
        expired_before = now - _BASIC_VERIFY_INTERACTION_CLAIM_TTL_SECONDS
        for claimed_id, claimed_at in list(_BASIC_VERIFY_INTERACTION_CLAIMS.items()):
            if claimed_at > 0 and claimed_at < expired_before:
                _BASIC_VERIFY_INTERACTION_CLAIMS.pop(claimed_id, None)

    while len(_BASIC_VERIFY_INTERACTION_CLAIMS) >= _BASIC_VERIFY_INTERACTION_CLAIM_MAX:
        try:
            oldest_id = next(iter(_BASIC_VERIFY_INTERACTION_CLAIMS))
        except StopIteration:
            break
        _BASIC_VERIFY_INTERACTION_CLAIMS.pop(oldest_id, None)

    _BASIC_VERIFY_INTERACTION_CLAIMS[interaction_id] = now
    return True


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


def _channel_from_cfg(guild: discord.Guild, cfg: Any, *keys: str) -> Optional[discord.TextChannel]:
    for key in keys:
        cid = _safe_int(_cfg_value(cfg, key, 0), 0)
        if cid <= 0:
            continue
        channel = guild.get_channel(cid)
        if isinstance(channel, discord.TextChannel):
            return channel
    return None


def _clean_name(value: str) -> str:
    return str(value or "").lower().replace("_", "-").replace(" ", "-")


def _channel_by_name(guild: discord.Guild, *tokens: str) -> Optional[discord.TextChannel]:
    wanted = tuple(_clean_name(token) for token in tokens if str(token or "").strip())
    if not wanted:
        return None
    try:
        for channel in list(getattr(guild, "text_channels", []) or []):
            if not isinstance(channel, discord.TextChannel):
                continue
            name = _clean_name(getattr(channel, "name", ""))
            if any(token in name for token in wanted):
                return channel
    except Exception:
        pass
    return None


def _reconcile_verify_channel(
    guild: discord.Guild,
    cfg: Any,
) -> Optional[discord.TextChannel]:
    """Resolve the one Basic Verify channel without REST or all-channel scans."""
    return (
        _channel_from_cfg(
            guild,
            cfg,
            "verify_channel_id",
            "verification_channel_id",
        )
        or _channel_by_name(guild, "verification", "verify")
    )


def _role(guild: discord.Guild, role_id: int) -> Optional[discord.Role]:
    try:
        role = guild.get_role(int(role_id or 0)) if int(role_id or 0) > 0 else None
        return role if isinstance(role, discord.Role) else None
    except Exception:
        return None


def _bot_can_manage_role(guild: discord.Guild, role: discord.Role) -> tuple[bool, str]:
    me = getattr(guild, "me", None)
    if not isinstance(me, discord.Member):
        return False, "Dank Shield could not resolve its bot member."
    try:
        if not me.guild_permissions.manage_roles and not me.guild_permissions.administrator:
            return False, "Dank Shield is missing Manage Roles."
        if role >= me.top_role:
            return False, f"Dank Shield's role must be above {role.mention}."
    except Exception:
        return False, "Discord role hierarchy could not be checked."
    return True, ""


def _dedupe_roles(roles: list[Optional[discord.Role]]) -> list[discord.Role]:
    out: list[discord.Role] = []
    seen: set[int] = set()
    for role in roles:
        if not isinstance(role, discord.Role) or role.is_default():
            continue
        if int(role.id) in seen:
            continue
        seen.add(int(role.id))
        out.append(role)
    return out


def _lock_for(guild_id: int, user_id: int) -> asyncio.Lock:
    key = f"{int(guild_id)}:{int(user_id)}"
    lock = _BASIC_VERIFY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _BASIC_VERIFY_LOCKS[key] = lock
    return lock


def build_basic_verify_embed(guild: discord.Guild, cfg: Any) -> discord.Embed:
    rules = _channel_from_cfg(guild, cfg, "rules_channel_id", "rule_channel_id", "rules_text_channel_id") or _channel_by_name(guild, "rules", "rule")
    voice_safety = bool(_cfg_value(cfg, "voice_safety_enabled", False))
    rules_text = rules.mention if rules else "the server rules"

    embed = discord.Embed(
        title="🛡️ Verify Your Access",
        description=(
            f"Please read {rules_text} before verifying.\n"
            f"Tap **{'Agree & Verify' if voice_safety else 'Verify'}** to accept "
            "the rules and unlock server access."
        ),
        color=discord.Color.green(),
    )
    if voice_safety:
        # The disclosure must name the processor members actually agree to.
        # The local Watch backend transcribes on the private voice worker;
        # anything else keeps the existing Gemini wording.
        local_voice = os.getenv("DANK_VOICE_SAFETY_BACKEND", "").strip().lower() == "watch"
        processing_copy = (
            "Audio is transcribed locally by the server's private voice worker "
            "and reviewed by a local advisory model. "
            if local_voice
            else "Audio is processed using **Google Gemini**. "
        )
        embed.add_field(
            name=f"🎙️ {VOICE_SAFETY_DISCLOSURE_MARKER}",
            value=(
                "Selected voice channels use AI moderation to detect potentially "
                "**inappropriate, hateful, harassing, lewd, sexually explicit, or offensive comments** "
                "that may make others uncomfortable or violate server rules.\n\n"
                + processing_copy
                + "Staff may receive private "
                "safety alerts, but Dank Shield does not store raw audio.\n\n"
                "By selecting **Agree & Verify**, you consent to monitoring in designated "
                "channels. If you decline, press **Decline & Exit**. Your access roles "
                "will be removed, Unverified assigned, and a 10-second grace period offered "
                "to change your mind before removal."
            ),
            inline=False,
        )
    embed.set_footer(text=f"{BASIC_VERIFY_FOOTER} • access only")
    return embed

def is_basic_verify_panel_embed(embed: discord.Embed) -> bool:
    """Return true for old or current Basic Verify embeds.

    This lets Dank Shield update stale panels instead of posting duplicates.
    """

    try:
        footer_text = str(getattr(getattr(embed, "footer", None), "text", "") or "")
        if BASIC_VERIFY_FOOTER in footer_text:
            return True
        if any(marker in footer_text for marker in LEGACY_BASIC_VERIFY_FOOTERS):
            return True
        if footer_text.strip() in {"Dank Shield Basic Verify", "Dank Shield Basic Verify • access only"}:
            return True

        title_text = str(getattr(embed, "title", "") or "").lower()
        desc_text = str(getattr(embed, "description", "") or "").lower()
        data_text = str(embed.to_dict()).lower()

        if "basic verify" in footer_text.lower():
            return True

        # Old panel looked like a welcome message but talked about Verify/Unverified.
        if "welcome to" in title_text and ("verify" in data_text or "unverified" in data_text):
            return True

        # New panel is verify-only.
        if "verify" in title_text and ("server access" in title_text or "server access" in desc_text):
            return True
    except Exception:
        pass
    return False


async def _ack(interaction: discord.Interaction) -> bool:
    """Claim and acknowledge one Verify click before any DB/role work."""
    try:
        # A completed response means another dispatcher already claimed this
        # Discord interaction. Never perform the role mutation a second time.
        if interaction.response.is_done():
            return False
        await interaction.response.defer(ephemeral=True, thinking=True)
        return True
    except Exception as exc:
        try:
            print(
                "basic_verify ack failed "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return False


async def _reply(interaction: discord.Interaction, message: str, *, ok: bool) -> None:
    prefix = "✅ " if ok else "❌ "
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(prefix + message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.followup.send(prefix + message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    except Exception as exc:
        try:
            print(f"basic_verify reply failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass


class BasicVerifyButton(discord.ui.Button):
    def __init__(self, *, voice_safety_agreement: bool = False) -> None:
        label = "Agree & Verify" if voice_safety_agreement else "Verify"
        super().__init__(label=label, emoji="✅", style=discord.ButtonStyle.success, custom_id=BASIC_VERIFY_CUSTOM_ID)

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        # The raw on_interaction listener is the canonical live owner because it
        # sees component ingress directly and can acknowledge immediately. Keep
        # the persistent View as a restart-safe backup only when listener
        # registration is unavailable.
        if _RUNTIME_FALLBACK_LISTENER_REGISTERED:
            return
        await maybe_handle_basic_verify_interaction(interaction)


class BasicVerifyDeclineButton(discord.ui.Button):
    def __init__(self) -> None:
        from stoney_verify.verification_new.decline_exit import DECLINE_CUSTOM_ID
        super().__init__(
            label="Decline & Exit", emoji="🚪",
            style=discord.ButtonStyle.secondary, custom_id=DECLINE_CUSTOM_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if _RUNTIME_FALLBACK_LISTENER_REGISTERED:
            return
        from stoney_verify.verification_new.decline_exit import decline_and_exit
        await decline_and_exit(interaction, from_verify=True)


class BasicVerifyView(discord.ui.View):
    def __init__(self, *, voice_safety_agreement: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(BasicVerifyButton(voice_safety_agreement=voice_safety_agreement))
        if voice_safety_agreement:
            self.add_item(BasicVerifyDeclineButton())


async def _basic_verify_fallback_listener(
    interaction: discord.Interaction,
) -> None:
    """Own Basic Verify component ingress and acknowledge without a grace delay.

    The persistent View remains registered so old panels survive restarts, but
    when this listener is available it is the single live dispatcher. This
    avoids making a user wait behind a View/listener race before the required
    Discord interaction acknowledgement.
    """
    try:
        if interaction.type is not discord.InteractionType.component:
            return

        data = (
            interaction.data
            if isinstance(interaction.data, dict)
            else {}
        )
        custom_id = str(data.get("custom_id") or "")
        from stoney_verify.verification_new.decline_exit import DECLINE_CUSTOM_ID, decline_and_exit
        if custom_id == DECLINE_CUSTOM_ID:
            if not interaction.response.is_done():
                await decline_and_exit(interaction, from_verify=True)
            return
        if custom_id != BASIC_VERIFY_CUSTOM_ID:
            return

        try:
            print(
                "➡️ basic_verify interaction ingress "
                f"interaction={getattr(interaction, 'id', 0)} "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)} "
                f"response_done={interaction.response.is_done()}"
            )
        except Exception:
            pass

        if interaction.response.is_done():
            return

        await maybe_handle_basic_verify_interaction(interaction)
    except Exception as exc:
        try:
            print(
                "❌ basic_verify: interaction listener failed "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


def basic_verify_runtime_status() -> dict[str, Any]:
    return {
        "persistent_view_registered": bool(
            _RUNTIME_VIEW_REGISTERED
        ),
        "fallback_listener_registered": bool(
            _RUNTIME_FALLBACK_LISTENER_REGISTERED
        ),
        "ready": bool(
            _RUNTIME_VIEW_REGISTERED
            or _RUNTIME_FALLBACK_LISTENER_REGISTERED
        ),
        "error": str(_RUNTIME_REGISTRATION_ERROR or ""),
    }


def _register_persistent_view_on_ready(bot: Any) -> bool:
    """Construct + register the persistent Basic Verify view inside the loop.

    A discord.py view built with no running event loop has no stopped
    future, so ViewStore silently discards every press on it (the
    2026-11-23 share-hub panel defect). Install therefore never constructs
    the view itself; construction happens here, from the on_ready
    listener, inside the bot's loop. The registered flag is set only on a
    successful add_view, so a failure is retried on the next on_ready
    refire (reconnect).
    """
    global _RUNTIME_VIEW_REGISTERED
    global _RUNTIME_REGISTRATION_ERROR

    if _RUNTIME_VIEW_REGISTERED:
        return True

    try:
        add_view = getattr(bot, "add_view", None)
        if not callable(add_view):
            raise RuntimeError(
                "Discord client has no callable add_view"
            )

        add_view(BasicVerifyView())
        _RUNTIME_VIEW_REGISTERED = True
        _RUNTIME_REGISTRATION_ERROR = ""
        print("✅ basic_verify: persistent view registered on ready")
        return True
    except Exception as exc:
        _RUNTIME_REGISTRATION_ERROR = (
            "persistent view: "
            f"{type(exc).__name__}: {exc}"
        )
        print(
            "⚠️ basic_verify: persistent view registration failed on ready: "
            f"{type(exc).__name__}: {exc}"
        )
        return False


def install_basic_verify_runtime(
    bot: Any,
    *,
    strict: bool = False,
) -> bool:
    """Install the restart-safe Basic Verify view plus immediate interaction owner.

    The on_interaction listener is the canonical live owner so a Verify click is
    acknowledged as soon as component ingress is observed. The persistent View
    remains registered as a restart-safe backup if listener registration ever
    fails. The view itself is constructed later, inside the on_ready
    reconciler (see _register_persistent_view_on_ready): constructing it
    here, at import time with no running event loop, would register a
    born-dead view whose presses discord.py silently discards.
    """
    global _RUNTIME_VIEW_REGISTERED
    global _RUNTIME_FALLBACK_LISTENER_REGISTERED
    global _RUNTIME_REGISTRATION_ERROR
    global _RUNTIME_READY_RECONCILER_REGISTERED

    if (
        _RUNTIME_VIEW_REGISTERED
        and _RUNTIME_FALLBACK_LISTENER_REGISTERED
        and _RUNTIME_READY_RECONCILER_REGISTERED
    ):
        return True

    errors: list[str] = []

    if not _RUNTIME_FALLBACK_LISTENER_REGISTERED:
        try:
            add_listener = getattr(bot, "add_listener", None)
            if not callable(add_listener):
                raise RuntimeError(
                    "Discord client has no callable add_listener"
                )

            add_listener(
                _basic_verify_fallback_listener,
                "on_interaction",
            )
            _RUNTIME_FALLBACK_LISTENER_REGISTERED = True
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
                await _basic_verify_ready_listener(bot)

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

    if _RUNTIME_VIEW_REGISTERED and _RUNTIME_FALLBACK_LISTENER_REGISTERED:
        print(
            "✅ basic_verify runtime ready "
            "owner=on_interaction immediate_ack=True persistent_view_backup=True "
            f"panel_reconciler={_RUNTIME_READY_RECONCILER_REGISTERED}"
        )
    elif ready and _RUNTIME_READY_RECONCILER_REGISTERED:
        print(
            "✅ basic_verify runtime ready "
            "owner=on_interaction immediate_ack=True "
            "persistent_view_backup=deferred_to_ready "
            f"panel_reconciler={_RUNTIME_READY_RECONCILER_REGISTERED}"
        )
    elif ready:
        print(
            "⚠️ basic_verify runtime degraded but operational "
            f"persistent_view={_RUNTIME_VIEW_REGISTERED} "
            f"delayed_fallback={_RUNTIME_FALLBACK_LISTENER_REGISTERED} "
            f"error={_RUNTIME_REGISTRATION_ERROR}"
        )
    else:
        message = (
            "Basic Verify has no registered interaction handler"
        )
        if _RUNTIME_REGISTRATION_ERROR:
            message += f": {_RUNTIME_REGISTRATION_ERROR}"

        print(f"❌ basic_verify runtime unavailable: {message}")

        if strict:
            raise RuntimeError(message)

    return ready

def register_basic_verify_runtime(bot: Any) -> bool:
    """Backward-compatible alias for older callers."""
    return install_basic_verify_runtime(bot, strict=False)


async def _persist_basic_verify_panel_message_id(
    guild_id: int,
    message_id: int,
    *,
    application_id: int = 0,
    presentation_version: int = 0,
) -> None:
    gid = _safe_int(guild_id, 0)
    mid = _safe_int(message_id, 0)
    aid = _safe_int(application_id, 0)
    if gid <= 0 or mid <= 0:
        return
    patch = {
        _BASIC_VERIFY_PANEL_MESSAGE_ID_KEY: str(mid),
        _BASIC_VERIFY_PANEL_COMPONENT_ID_KEY: BASIC_VERIFY_CUSTOM_ID,
        "__config_write_mode": "explicit_override",
        "__config_write_source": "basic_verify.panel_identity",
    }
    if aid > 0:
        patch[_BASIC_VERIFY_PANEL_APPLICATION_ID_KEY] = str(aid)
    if int(presentation_version or 0) > 0:
        patch[_BASIC_VERIFY_PANEL_EMBED_VERSION_KEY] = int(presentation_version)
    try:
        await upsert_guild_config(gid, patch)
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify panel identity persistence failed "
                f"guild={gid} message={mid} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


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


def _message_has_strict_basic_verify_signature(message: Any) -> bool:
    """Require Dank Shield-specific proof before treating a foreign message as ours."""
    if BASIC_VERIFY_CUSTOM_ID in _message_custom_ids(message):
        return True
    try:
        for embed in list(getattr(message, "embeds", None) or []):
            footer_text = str(
                getattr(getattr(embed, "footer", None), "text", "") or ""
            ).strip()
            if BASIC_VERIFY_FOOTER in footer_text:
                return True
            if footer_text in {
                "Dank Shield Basic Verify",
                "Dank Shield Basic Verify • access only",
            }:
                return True
    except Exception:
        pass
    return False


def _message_looks_like_basic_verify_panel(message: Any) -> bool:
    if BASIC_VERIFY_CUSTOM_ID in _message_custom_ids(message):
        return True
    try:
        for embed in list(getattr(message, "embeds", None) or []):
            if is_basic_verify_panel_embed(embed):
                return True
    except Exception:
        pass
    return False


async def _reserve_basic_verify_recovery_request(*, label: str) -> None:
    try:
        from stoney_verify.startup_guards.discord_api_safety import (
            reserve_recovery_discord_rest_requests,
        )
        await reserve_recovery_discord_rest_requests(1, label=label)
    except Exception:
        pass


async def _delete_stale_foreign_basic_verify_panel(message: Any) -> bool:
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None)
    if not isinstance(channel, discord.TextChannel) or not isinstance(guild, discord.Guild):
        return False
    if not _message_has_strict_basic_verify_signature(message):
        return False
    me = getattr(guild, "me", None)
    try:
        if me is None or not bool(channel.permissions_for(me).manage_messages):
            return False
    except Exception:
        return False
    try:
        await _reserve_basic_verify_recovery_request(
            label=(
                "basic verify stale foreign delete "
                f"guild={int(guild.id)} channel={int(channel.id)}"
            )
        )
        await message.delete()
        return True
    except Exception:
        return False


def _bind_basic_verify_panel_message(
    bot: Any,
    message_id: int,
) -> bool:
    mid = _safe_int(message_id, 0)
    if mid <= 0:
        return False
    if mid in _BOUND_PANEL_MESSAGE_IDS:
        return True
    try:
        add_view = getattr(bot, "add_view", None)
        if not callable(add_view):
            return False
        add_view(BasicVerifyView(), message_id=mid)
        _BOUND_PANEL_MESSAGE_IDS.add(mid)
        return True
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify message-bound view registration failed "
                f"message={mid} error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return False


async def _scan_basic_verify_panels(
    channel: discord.TextChannel,
    *,
    limit: int = 80,
) -> tuple[list[Any], list[Any]]:
    """Return current-app and foreign-app Basic Verify messages newest first."""
    current: list[Any] = []
    foreign: list[Any] = []
    me_id = _safe_int(getattr(getattr(channel.guild, "me", None), "id", 0), 0)

    async for message in channel.history(limit=max(1, int(limit))):
        author_id = _safe_int(
            getattr(getattr(message, "author", None), "id", 0),
            0,
        )
        if author_id > 0 and author_id == me_id:
            if _message_looks_like_basic_verify_panel(message):
                current.append(message)
            continue

        # Foreign messages require the strict Dank Shield signature before they
        # are even candidates for cleanup. The broad historical-title heuristic
        # is only safe for messages authored by the current bot.
        if _message_has_strict_basic_verify_signature(message):
            foreign.append(message)

    return current, foreign


async def _cleanup_foreign_basic_verify_panels(messages: list[Any]) -> int:
    removed = 0
    for message in list(messages or []):
        try:
            if await _delete_stale_foreign_basic_verify_panel(message):
                removed += 1
        except Exception:
            continue
    return removed


async def post_basic_verify_panel(
    channel: discord.TextChannel,
    *,
    actor_id: int = 0,
    bot_instance: Any = None,
    require_history_scan_for_post: bool = False,
) -> str:
    if not isinstance(channel, discord.TextChannel):
        return "invalid_channel"
    cfg = await get_guild_config(channel.guild.id, refresh=True)
    if not basic_verify_allowed_for_guild(channel.guild, cfg):
        return "disabled"
    embed = build_basic_verify_embed(channel.guild, cfg)
    view = BasicVerifyView(voice_safety_agreement=bool(_cfg_value(cfg, "voice_safety_enabled", False)))

    history_scan_completed = False
    current_panels: list[Any] = []
    foreign_panels: list[Any] = []
    try:
        current_panels, foreign_panels = await _scan_basic_verify_panels(
            channel,
            limit=80,
        )
        history_scan_completed = True
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify panel history scan failed "
                f"guild={getattr(channel.guild, 'id', 0)} "
                f"channel={getattr(channel, 'id', 0)} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass

    me_id = _safe_int(getattr(getattr(channel.guild, "me", None), "id", 0), 0)
    target_bot = bot_instance
    if target_bot is None:
        try:
            from stoney_verify.globals import bot as target_bot
        except Exception:
            target_bot = None

    if current_panels:
        msg = current_panels[0]
        await msg.edit(embed=embed, view=view)
        await _persist_basic_verify_panel_message_id(
            int(channel.guild.id),
            int(msg.id),
            application_id=me_id,
            presentation_version=_BASIC_VERIFY_PANEL_EMBED_VERSION,
        )
        if target_bot is not None:
            _bind_basic_verify_panel_message(target_bot, int(msg.id))
        removed = await _cleanup_foreign_basic_verify_panels(foreign_panels)
        if foreign_panels:
            print(
                "♻️ basic_verify legacy foreign cleanup "
                f"guild={channel.guild.id} channel={channel.id} "
                f"found={len(foreign_panels)} removed={removed} "
                "replacement=current_existing"
            )
        return "updated"

    if require_history_scan_for_post and not history_scan_completed:
        return "scan_failed"

    msg = await channel.send(
        embed=embed,
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await _persist_basic_verify_panel_message_id(
        int(channel.guild.id),
        int(msg.id),
        application_id=_safe_int(
            getattr(getattr(msg, "author", None), "id", 0),
            _safe_int(getattr(getattr(channel.guild, "me", None), "id", 0), 0),
        ),
        presentation_version=_BASIC_VERIFY_PANEL_EMBED_VERSION,
    )
    if target_bot is not None:
        _bind_basic_verify_panel_message(target_bot, int(msg.id))
    removed = await _cleanup_foreign_basic_verify_panels(foreign_panels)
    if foreign_panels:
        print(
            "♻️ basic_verify legacy foreign cleanup "
            f"guild={channel.guild.id} channel={channel.id} "
            f"found={len(foreign_panels)} removed={removed} "
            "replacement=current_posted"
        )
    _ = actor_id
    return "posted"


def _row_basic_verify_config(row: Mapping[str, Any]) -> dict[str, Any]:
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


async def _discover_basic_verify_panel_rows(
    guild_ids: list[int],
) -> dict[int, dict[str, Any]]:
    if not guild_ids:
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
                        .select(
                            "guild_id,verify_channel_id,settings,config,metadata,meta"
                        )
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
                gid = _safe_int(row.get("guild_id"), 0)
                if gid <= 0:
                    continue
                found[gid] = _row_basic_verify_config(row)
        return found

    try:
        return await asyncio.to_thread(_read)
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify panel discovery failed "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return {}


async def _reconcile_one_basic_verify_panel(
    bot: Any,
    guild: discord.Guild,
    cfg: Mapping[str, Any],
    *,
    allow_legacy_rest: bool = True,
) -> str:
    persisted_mid = _safe_int(
        _cfg_value(cfg, _BASIC_VERIFY_PANEL_MESSAGE_ID_KEY, 0),
        0,
    )
    saved_application_id = _safe_int(
        _cfg_value(cfg, _BASIC_VERIFY_PANEL_APPLICATION_ID_KEY, 0),
        0,
    )
    saved_component_id = str(
        _cfg_value(cfg, _BASIC_VERIFY_PANEL_COMPONENT_ID_KEY, "") or ""
    ).strip()
    current_application_id = _safe_int(
        getattr(getattr(guild, "me", None), "id", 0),
        0,
    )

    # Only zero-REST bind when persisted ownership AND the exact component
    # contract are both proven current. Message/application identity alone is
    # insufficient because an older Basic Verify message can be authored by the
    # same bot application while carrying a retired custom_id. Binding today's
    # View to that message ID would look healthy at startup but Discord would
    # never route the old button to today's (component_type, custom_id) key.
    if (
        persisted_mid > 0
        and saved_application_id > 0
        and saved_application_id == current_application_id
        and saved_component_id == BASIC_VERIFY_CUSTOM_ID
        and _safe_int(_cfg_value(cfg, _BASIC_VERIFY_PANEL_EMBED_VERSION_KEY, 0)) >= _BASIC_VERIFY_PANEL_EMBED_VERSION
    ):
        return (
            "bound"
            if _bind_basic_verify_panel_message(bot, persisted_mid)
            else "bind_failed"
        )

    channel = _reconcile_verify_channel(guild, cfg)
    if not isinstance(channel, discord.TextChannel):
        return "no_channel"
    channel_id = int(channel.id)

    if persisted_mid > 0:
        if not allow_legacy_rest:
            return "legacy_deferred"
        try:
            message = await fetch_message_with_api_safety(
                channel,
                persisted_mid,
                label=(
                    "basic verify identity "
                    f"guild={int(guild.id)}"
                ),
                recovery=True,
            )
        except discord.NotFound:
            return "missing_message"
        except Exception as exc:
            try:
                print(
                    "⚠️ basic_verify saved panel fetch failed "
                    f"guild={guild.id} channel={channel.id} message={persisted_mid} "
                    f"error={type(exc).__name__}: {exc}"
                )
            except Exception:
                pass
            return "fetch_failed"

        if not _message_looks_like_basic_verify_panel(message):
            return "saved_message_not_basic_verify_panel"

        author_id = _safe_int(
            getattr(getattr(message, "author", None), "id", 0),
            0,
        )
        if author_id == current_application_id and current_application_id > 0:
            custom_ids = _message_custom_ids(message)
            needs_component_repair = BASIC_VERIFY_CUSTOM_ID not in custom_ids
            needs_copy_refresh = (
                _safe_int(_cfg_value(cfg, _BASIC_VERIFY_PANEL_EMBED_VERSION_KEY, 0))
                < _BASIC_VERIFY_PANEL_EMBED_VERSION
            )
            if needs_component_repair or needs_copy_refresh:
                # Refresh the existing bot-owned panel instead of posting another.
                # Preserve the versioned disclosure and matching button label.
                refreshed_view = BasicVerifyView(
                    voice_safety_agreement=bool(_cfg_value(cfg, "voice_safety_enabled", False))
                )
                try:
                    await message.edit(
                        embed=build_basic_verify_embed(guild, cfg),
                        view=refreshed_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except TypeError:
                    try:
                        await message.edit(
                            embed=build_basic_verify_embed(guild, cfg),
                            view=refreshed_view,
                        )
                    except Exception as exc:
                        try:
                            print(
                                "⚠️ basic_verify panel refresh failed "
                                f"guild={guild.id} channel={channel.id} message={message.id} "
                                f"error={type(exc).__name__}: {exc}"
                            )
                        except Exception:
                            pass
                        return "panel_refresh_failed"
                except Exception as exc:
                    try:
                        print(
                            "⚠️ basic_verify panel refresh failed "
                            f"guild={guild.id} channel={channel.id} message={message.id} "
                            f"error={type(exc).__name__}: {exc}"
                        )
                    except Exception:
                        pass
                    return "panel_refresh_failed"

                await _persist_basic_verify_panel_message_id(
                    int(guild.id),
                    int(message.id),
                    application_id=current_application_id,
                    presentation_version=_BASIC_VERIFY_PANEL_EMBED_VERSION,
                )
                bound = _bind_basic_verify_panel_message(bot, int(message.id))
                return (
                    ("repaired_component" if needs_component_repair else "refreshed_copy")
                    if bound else "repair_bind_failed"
                )

            await _persist_basic_verify_panel_message_id(
                int(guild.id),
                int(message.id),
                application_id=current_application_id,
                presentation_version=_BASIC_VERIFY_PANEL_EMBED_VERSION,
            )
            return (
                "migrated_current"
                if _bind_basic_verify_panel_message(bot, int(message.id))
                else "bind_failed"
            )

        if author_id > 0 and author_id != current_application_id:
            # Preserve the stale panel until a current-application replacement
            # is confirmed. A transient send/history failure must never turn a
            # broken interaction into a missing panel.
            result = await post_basic_verify_panel(
                channel,
                bot_instance=bot,
                require_history_scan_for_post=True,
            )
            if result in {"posted", "updated"}:
                deleted = await _delete_stale_foreign_basic_verify_panel(message)
                return (
                    "replaced_foreign_deleted"
                    if deleted
                    else "replaced_foreign"
                )
            return f"foreign_replacement_{result}"

        return "unknown_message_owner"

    # Legacy rows without a saved message ID need one bounded history lookup.
    if not allow_legacy_rest:
        return "legacy_deferred"

    # The panel-posting path scans only current-bot messages. If an old panel
    # belongs to a previous application identity, it will post a fresh panel
    # owned by the currently running bot instead of leaving that as the only
    # usable route.
    if basic_verify_allowed_for_guild(guild, cfg):
        await _reserve_basic_verify_recovery_request(
            label=(
                "basic verify legacy panel "
                f"guild={int(guild.id)} channel={int(channel.id)}"
            )
        )
        return await post_basic_verify_panel(
            channel,
            bot_instance=bot,
            require_history_scan_for_post=True,
        )

    # A disabled-mode legacy panel is still worth locating, but it must obey
    # the same component-identity contract. Otherwise startup would persist
    # today's component proof for a visibly old button and recreate the exact
    # dead-panel failure this reconciler is meant to eliminate.
    try:
        me_id = current_application_id
        await _reserve_basic_verify_recovery_request(
            label=(
                "basic verify disabled legacy history "
                f"guild={int(guild.id)} channel={int(channel.id)}"
            )
        )
        async for msg in channel.history(limit=80):
            if not msg.embeds or not is_basic_verify_panel_embed(msg.embeds[0]):
                continue
            if _safe_int(getattr(getattr(msg, "author", None), "id", 0), 0) != me_id:
                continue

            custom_ids = _message_custom_ids(msg)
            repaired = False
            if BASIC_VERIFY_CUSTOM_ID not in custom_ids:
                try:
                    await msg.edit(
                        view=BasicVerifyView(),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except TypeError:
                    await msg.edit(view=BasicVerifyView())
                repaired = True

            await _persist_basic_verify_panel_message_id(
                int(guild.id),
                int(msg.id),
                application_id=me_id,
            )
            bound = _bind_basic_verify_panel_message(bot, int(msg.id))
            if not bound:
                return "disabled_bind_failed"
            return "repaired_disabled_component" if repaired else "bound_disabled"
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify disabled-panel component repair failed "
                f"guild={guild.id} channel={channel.id} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass
        return "scan_failed"
    return "not_found"


async def _reconcile_basic_verify_panels_after_ready(bot: Any) -> None:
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
        rows = await _discover_basic_verify_panel_rows(sorted(guilds))
        legacy_wave_size = _legacy_panel_backfill_wave_size()
        counts: dict[str, int] = {}
        current_rows: list[tuple[int, Mapping[str, Any]]] = []
        legacy_rows: list[tuple[int, Mapping[str, Any]]] = []

        for gid, cfg in rows.items():
            guild = guilds.get(int(gid))
            if not isinstance(guild, discord.Guild):
                continue

            persisted_mid = _safe_int(
                _cfg_value(cfg, _BASIC_VERIFY_PANEL_MESSAGE_ID_KEY, 0),
                0,
            )
            saved_application_id = _safe_int(
                _cfg_value(cfg, _BASIC_VERIFY_PANEL_APPLICATION_ID_KEY, 0),
                0,
            )
            saved_component_id = str(
                _cfg_value(cfg, _BASIC_VERIFY_PANEL_COMPONENT_ID_KEY, "") or ""
            ).strip()
            current_application_id = _safe_int(
                getattr(getattr(guild, "me", None), "id", 0),
                0,
            )
            proven_current = (
                persisted_mid > 0
                and saved_application_id > 0
                and saved_application_id == current_application_id
                and saved_component_id == BASIC_VERIFY_CUSTOM_ID
                and _safe_int(_cfg_value(cfg, _BASIC_VERIFY_PANEL_EMBED_VERSION_KEY, 0)) >= _BASIC_VERIFY_PANEL_EMBED_VERSION
            )
            target = current_rows if proven_current else legacy_rows
            target.append((int(gid), cfg))

        async def reconcile_row(
            gid: int,
            cfg: Mapping[str, Any],
        ) -> str:
            guild = guilds[gid]
            try:
                return await _reconcile_one_basic_verify_panel(
                    bot,
                    guild,
                    cfg,
                    allow_legacy_rest=True,
                )
            except Exception as exc:
                try:
                    print(
                        "⚠️ basic_verify panel reconciliation isolated failure "
                        f"guild={gid} error={type(exc).__name__}: {exc}"
                    )
                except Exception:
                    pass
                return f"row_error:{type(exc).__name__}"

        # Exact current-app identities bind without Discord REST. Do those first
        # so already-migrated guilds recover immediately even when many legacy
        # guilds still need paced Discord requests.
        for gid, cfg in current_rows:
            result = await reconcile_row(gid, cfg)
            counts[result] = counts.get(result, 0) + 1
            await asyncio.sleep(0)

        # Legacy migration is finite but no longer lossy. Every row is processed
        # in background waves. Each Discord REST operation still reserves from
        # the shared process-wide recovery budget before it executes, and
        # discord.py remains responsible for route-specific Discord rate limits.
        for start in range(0, len(legacy_rows), legacy_wave_size):
            wave = legacy_rows[start : start + legacy_wave_size]
            for gid, cfg in wave:
                result = await reconcile_row(gid, cfg)
                counts[result] = counts.get(result, 0) + 1
            await asyncio.sleep(0)

        print(
            "✅ basic_verify panel reconciliation complete "
            f"guilds={len(rows)} current={len(current_rows)} "
            f"legacy_rest={len(legacy_rows)} wave_size={legacy_wave_size} "
            f"results={counts}"
        )
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify panel reconciliation failed "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


async def _basic_verify_ready_listener(bot: Any) -> None:
    # Register the persistent view first, now that the event loop is
    # running; a view constructed before this point would be born dead.
    _register_persistent_view_on_ready(bot)
    # Never block Discord on_ready. Reconcile in the background after the bot is
    # fully connected so existing interactions remain responsive.
    try:
        asyncio.create_task(
            _reconcile_basic_verify_panels_after_ready(bot),
            name="basic-verify-panel-reconcile",
        )
    except Exception as exc:
        try:
            print(
                "⚠️ basic_verify could not schedule panel reconciliation "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass


async def apply_basic_verification(member: discord.Member) -> tuple[bool, str]:
    guild = member.guild
    cfg = await get_guild_config(guild.id, refresh=True)

    # The persistent Basic Verify view is globally registered so old Discord
    # messages keep dispatching after restart. Authorization therefore belongs
    # here, at the role-mutation boundary, not only in panel posting or callers.
    if not basic_verify_allowed_for_guild(guild, cfg):
        return False, basic_verify_disabled_reason(guild, cfg)

    snap = snapshot_from_config(guild.id, cfg)

    verified = _role(guild, snap.verified_role_id)
    member_access = _role(guild, snap.effective_member_role_id)
    unverified = _role(guild, snap.unverified_role_id)

    roles_to_add = _dedupe_roles([verified, member_access])
    if not roles_to_add:
        return False, "Verified role is not configured. Staff should run `/dank setup` → Use My Existing Server → Roles."

    for role in roles_to_add + ([unverified] if isinstance(unverified, discord.Role) else []):
        if not isinstance(role, discord.Role):
            continue
        ok, why = _bot_can_manage_role(guild, role)
        if not ok:
            return False, why

    async with _lock_for(int(guild.id), int(member.id)):
        from stoney_verify.verification_new.decline_exit import exit_pending
        if exit_pending(int(guild.id), int(member.id)):
            return False, "Exit is pending. Use Agree & Stay on your private grace-period notice."
        try:
            fresh = guild.get_member(member.id) or await guild.fetch_member(member.id)
        except Exception:
            fresh = member
        if not isinstance(fresh, discord.Member):
            return False, "Could not refresh your server member profile. Try again in a moment."

        add_now = [role for role in roles_to_add if role not in fresh.roles]
        remove_now = [unverified] if isinstance(unverified, discord.Role) and unverified in fresh.roles else []

        if not add_now and not remove_now:
            return True, "You are already verified. Welcome back!"

        try:
            final_roles = [role for role in fresh.roles if isinstance(role, discord.Role) and not role.is_default() and role not in remove_now]
            for role in add_now:
                if role not in final_roles:
                    final_roles.append(role)
            await fresh.edit(roles=final_roles, reason="Dank Shield basic button verification")
        except discord.Forbidden:
            return False, "Discord blocked the role update. Staff should move Dank Shield above Verified/Unverified and grant Manage Roles."
        except Exception:
            try:
                if add_now:
                    await fresh.add_roles(*add_now, reason="Dank Shield basic button verification")
                if remove_now:
                    await fresh.remove_roles(*remove_now, reason="Dank Shield basic button verification cleanup")
            except discord.Forbidden:
                return False, "Discord blocked the role update. Staff should move Dank Shield above Verified/Unverified and grant Manage Roles."
            except Exception as exc:
                return False, f"Verification failed: {type(exc).__name__}. Staff should check bot role hierarchy and setup."

        added = ", ".join(role.mention for role in add_now) if add_now else "already had access role"
        removed = f" Removed {unverified.mention}." if remove_now and isinstance(unverified, discord.Role) else ""
        return True, f"You are verified! Added {added}.{removed}"


async def maybe_handle_basic_verify_interaction(interaction: discord.Interaction) -> bool:
    try:
        data = getattr(interaction, "data", None) or {}
        custom_id = str(data.get("custom_id") or "")
        from stoney_verify.verification_new.decline_exit import DECLINE_CUSTOM_ID, decline_and_exit
        if custom_id == DECLINE_CUSTOM_ID:
            if not _claim_basic_verify_interaction(interaction):
                return True
            await decline_and_exit(interaction, from_verify=True)
            return True
        if custom_id != BASIC_VERIFY_CUSTOM_ID:
            return False
        if not _claim_basic_verify_interaction(interaction):
            try:
                print(
                    "ℹ️ basic_verify duplicate dispatcher ignored "
                    f"interaction={getattr(interaction, 'id', 0)} "
                    f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                    f"user={getattr(getattr(interaction, 'user', None), 'id', 0)}"
                )
            except Exception:
                pass
            return True
        try:
            print(
                "✅ basic_verify click "
                f"interaction={getattr(interaction, 'id', 0)} "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"channel={getattr(getattr(interaction, 'channel', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)}"
            )
        except Exception:
            pass
        # Acknowledge before any context checks, database reads, or role work.
        # Discord gives component interactions only a short response window.
        if not await _ack(interaction):
            return True
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await _reply(interaction, "This only works inside the server.", ok=False)
            return True
        from stoney_verify.verification_new.decline_exit import exit_pending
        if exit_pending(int(interaction.guild.id), int(interaction.user.id)):
            await _reply(
                interaction,
                "An exit countdown is active. Use **Agree & Stay** on your private 10-second notice; "
                "the regular Verify button cannot bypass a pending exit.",
                ok=False,
            )
            return True
        # In a server that requires Voice Safety, the role grant cannot come
        # before consent. Previously a storage failure left members verified
        # without an agreement. Never infer permission from membership.
        try:
            config = await get_guild_config(int(interaction.guild.id), refresh=True)
        except Exception:
            await _reply(interaction, "Could not confirm Voice Safety policy; no access was granted. Try again later.", ok=False)
            return True
        required = bool(_cfg_value(config, "voice_safety_enabled", False))
        if required:
            if not verification_message_discloses_voice_safety(getattr(interaction, "message", None)):
                await _reply(interaction, "This is an older Verify panel without the current Voice Safety agreement. Ask staff to refresh it. No access was granted.", ok=False)
                return True
            try:
                from stoney_verify.community_voice_caption_runtime import ensure_community_voice_caption_manager
                manager = ensure_community_voice_caption_manager(interaction.client)
                await manager.set_voice_safety_consent(
                    int(interaction.guild.id), int(interaction.user.id), True,
                    source="basic_verify_v1",
                )
            except Exception:
                await _reply(interaction, "Could not save the disclosed Voice Safety agreement. Verification was not granted; try again later.", ok=False)
                return True
        ok, message = await apply_basic_verification(interaction.user)
        if ok and required:
            message += " Your one-time Voice Safety agreement was saved."
        await _reply(interaction, message, ok=ok)
        return True
    except Exception as exc:
        try:
            print(f"basic_verify interaction failed guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} user={getattr(getattr(interaction, 'user', None), 'id', 0)} error={type(exc).__name__}: {exc}")
        except Exception:
            pass
        try:
            await _reply(interaction, f"Basic verification failed: {type(exc).__name__}. Staff should check setup health.", ok=False)
        except Exception:
            pass
        return True


__all__ = [
    "BasicVerifyView",
    "apply_basic_verification",
    "basic_verify_runtime_status",
    "install_basic_verify_runtime",
    "maybe_handle_basic_verify_interaction",
    "post_basic_verify_panel",
    "register_basic_verify_runtime",
]
