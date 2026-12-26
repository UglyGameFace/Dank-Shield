from __future__ import annotations

from .role_center_navigation import BackToRoleCenterButton, CloseRolePanelButton

import asyncio
import re
from time import monotonic
from typing import Any, Mapping, Optional

import discord
from discord import app_commands

from .public_setup_group import _require_setup_permission, dank_group
from stoney_verify.panel_lifecycle import public_panel_lifecycle_text
from stoney_verify.ui import cards
from stoney_verify.ui.picker import DankChoice, DankMultiPickerView, DankPersistentSelect, DankPickerView, chunk_choices, make_choice


SELF_ROLE_PREFIX = "dank:selfrole:v1:"
PROFILE_PREFIX = "dank:profile:v1:"

_ATTACHED = False
_LISTENER_ATTACHED = False
_CONTEXT_MENU_ATTACHED = False
_PROFILE_PANEL_VIEW_REGISTERED = False
_PROFILE_PANEL_VIEW_READY_LISTENER_REGISTERED = False
_PROFILE_INTERACTION_RUNTIME_ERROR = ""

_PROFILE_PANEL_HARD_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_PROFILE_PANEL_BLOCK_UNTIL: dict[tuple[int, int], float] = {}
_PROFILE_PANEL_LAST_NOTICE: dict[tuple[int, int], float] = {}
_PROFILE_PANEL_HARD_COOLDOWN_SECONDS = 2.5
_PROFILE_PANEL_NOTICE_SECONDS = 3.0
_PROFILE_PANEL_SESSIONS: dict[tuple[int, int, str], float] = {}
_PROFILE_PANEL_SESSION_TTL_SECONDS = 45.0

_PROFILE_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_PROFILE_LAST_CLICK: dict[tuple[int, int], float] = {}
_PROFILE_COOLDOWN_SECONDS = 1.0


# Pronouns are presented as two picker pages inside the one "pronouns"
# category: page 1 is Pronouns — Core, page 2 is Pronouns — Neopronouns
# (see PROFILE_CATEGORY_PAGE_SIZES / PROFILE_CATEGORY_PAGE_LABELS). The
# page-scoped picker diff means picks on one page never strip the other.
PRONOUN_CORE_ROLE_NAMES: tuple[str, ...] = (
    "Pronouns: he/him",
    "Pronouns: she/her",
    "Pronouns: they/them",
    "Pronouns: it/its",
    "Pronouns: he/they",
    "Pronouns: she/they",
    "Pronouns: they/he",
    "Pronouns: they/she",
    "Pronouns: he/she",
    "Pronouns: she/he",
    "Pronouns: any pronouns",
    "Pronouns: no pronouns",
    "Pronouns: ask me",
    "Pronouns: custom",
)

PRONOUN_NEOPRONOUN_ROLE_NAMES: tuple[str, ...] = (
    "Pronouns: xe/xem",
    "Pronouns: fae/faer",
    "Pronouns: ze/zir",
    "Pronouns: ze/hir",
    "Pronouns: ey/em",
    "Pronouns: e/em",
    "Pronouns: ae/aer",
    "Pronouns: ve/ver",
    "Pronouns: per/pers",
    "Pronouns: star/star",
    "Pronouns: thon/thon",
)

DEFAULT_PRONOUN_ROLE_NAMES: tuple[str, ...] = PRONOUN_CORE_ROLE_NAMES + PRONOUN_NEOPRONOUN_ROLE_NAMES

# Identity is likewise two picker pages: Identity — Core, then
# Identity — More identities. Intersex and Two-Spirit are deliberately
# NOT selectable options (sex characteristic / culturally specific);
# they stay reachable only through the Suggest one staff-review path.
IDENTITY_CORE_ROLE_NAMES: tuple[str, ...] = (
    "Identity: man",
    "Identity: woman",
    "Identity: cisgender",
    "Identity: trans man",
    "Identity: trans woman",
    "Identity: transmasculine",
    "Identity: transfeminine",
    "Identity: trans",
    "Identity: non-binary",
    "Identity: demiboy",
    "Identity: demigirl",
    "Identity: demigender",
    "Identity: bigender",
    "Identity: pangender",
    "Identity: genderqueer",
    "Identity: gender non-conforming",
    "Identity: genderfluid",
    "Identity: genderflux",
    "Identity: agender",
    "Identity: queer (gender)",
    "Identity: questioning",
    "Identity: prefer not to say",
    "Identity: custom / ask staff",
)

IDENTITY_MORE_ROLE_NAMES: tuple[str, ...] = (
    "Identity: neutrois",
    "Identity: maverique",
    "Identity: xenogender",
    "Identity: enby",
)

DEFAULT_IDENTITY_ROLE_NAMES: tuple[str, ...] = IDENTITY_CORE_ROLE_NAMES + IDENTITY_MORE_ROLE_NAMES

DEFAULT_INTEREST_ROLE_NAMES: tuple[str, ...] = (
    "Interest: gaming",
    "Interest: memes",
    "Interest: music",
    "Interest: movies",
    "Interest: anime",
    "Interest: smoke lounge",
    "Interest: late-night chat",
)

# Games: platforms + genres + specific game titles. The game titles are
# the pingable ones (created mentionable by the profile builder).
GAME_PLATFORM_ROLE_NAMES: tuple[str, ...] = (
    "Game: Xbox",
    "Game: PlayStation",
    "Game: PC",
    "Game: Switch",
)

GAME_GENRE_ROLE_NAMES: tuple[str, ...] = (
    "Game: FPS",
    "Game: MMO",
    "Game: Open World/Survival",
    "Game: Racing",
    "Game: Simulation",
)

GAME_TITLE_ROLE_NAMES: tuple[str, ...] = (
    "Game: Minecraft",
    "Game: Warzone",
    "Game: DMZ",
    "Game: Black Ops 7",
    "Game: MW4",
    "Game: Fortnite",
    "Game: GTA Online",
    "Game: GTA VI",
    "Game: Apex",
    "Game: Valorant",
    "Game: Overwatch 2",
    "Game: Rocket League",
    "Game: Roblox",
    "Game: Helldivers 2",
    "Game: Marvel Rivals",
    "Game: Madden/2K",
)

DEFAULT_GAME_ROLE_NAMES: tuple[str, ...] = (
    GAME_PLATFORM_ROLE_NAMES + GAME_GENRE_ROLE_NAMES + GAME_TITLE_ROLE_NAMES
)

PROFILE_PINGABLE_ROLE_NAMES: frozenset[str] = frozenset(GAME_TITLE_ROLE_NAMES)

DEFAULT_SCHEDULE_REGION_ROLE_NAMES: tuple[str, ...] = (
    "Region: NA-East",
    "Region: NA-West",
    "Region: EU",
    "Schedule: Wake & Bake",
    "Schedule: Daytime",
    "Schedule: Night Owl",
    "Schedule: After Midnight",
    "Schedule: Weekend Warrior",
)

# Vibe: the strain trio is single-pick *within itself* (enforced by
# _profile_pick_diff via PROFILE_SINGLE_PICK_SUBGROUPS); the rest of the
# group stays multi-select.
VIBE_STRAIN_ROLE_NAMES: tuple[str, ...] = (
    "Vibe: Indica",
    "Vibe: Sativa",
    "Vibe: Hybrid",
)

DEFAULT_VIBE_ROLE_NAMES: tuple[str, ...] = VIBE_STRAIN_ROLE_NAMES + (
    "Vibe: Grower",
    "Vibe: Sipper",
    "Vibe: Movie Night",
    "Vibe: Music/DJ",
    "Vibe: Anime",
    "Vibe: Munchies/Chef",
    "Vibe: Art",
    "Vibe: Cars",
    "Vibe: Pets",
)

# Colors: single-pick name colors. The hex is applied when the profile
# builder creates the role, and the live pass hoists these roles under
# the Stoners group (PROFILE_COLOR_HOIST_INTENT documents that intent in
# code; role position itself is a live-guild change).
DEFAULT_COLOR_ROLE_NAMES: tuple[str, ...] = (
    "Color: Dank Purple",
    "Color: Midnight Indica",
    "Color: Haze Blue",
    "Color: Deep Ocean",
    "Color: Kush Green",
    "Color: Chronic Lime",
    "Color: Golden Hour",
    "Color: Sunset Sativa",
    "Color: Ember Red",
    "Color: Rose Quartz",
    "Color: Hot Magenta",
    "Color: Silver Haze",
)

PROFILE_COLOR_ROLE_HEX: dict[str, int] = {
    "Color: Dank Purple": 0x7C3AED,
    "Color: Midnight Indica": 0x4F46E5,
    "Color: Haze Blue": 0x38BDF8,
    "Color: Deep Ocean": 0x2563EB,
    "Color: Kush Green": 0x27AE60,
    "Color: Chronic Lime": 0xA3E635,
    "Color: Golden Hour": 0xFACC15,
    "Color: Sunset Sativa": 0xFB923C,
    "Color: Ember Red": 0xEF4444,
    "Color: Rose Quartz": 0xF472B6,
    "Color: Hot Magenta": 0xD946EF,
    "Color: Silver Haze": 0x9CA3AF,
}

PROFILE_COLOR_HOIST_INTENT = "Hoist the Color roles directly under the Stoners roles."

PROFILE_COSMETIC_ROLE_IDS_KEY = "profile_cosmetic_role_ids"
PROFILE_COSMETIC_MAX_ROLES = 25
PROFILE_COSMETIC_DENY_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "kick_members",
    "ban_members",
    "moderate_members",
    "manage_messages",
    "mention_everyone",
    "manage_webhooks",
    "manage_nicknames",
    "view_audit_log",
    "manage_events",
    "manage_threads",
)
PROFILE_COSMETIC_BLOCKED_NAME_PARTS: tuple[str, ...] = (
    "admin",
    "moderator",
    "staff",
    "owner",
    "verified",
    "unverified",
    "resident",
    "muted",
    "timeout",
    "banned",
    "ticket",
    "birthday",
    "bday",
    "🎂",
)

PROFILE_CATEGORIES: dict[str, tuple[str, str, tuple[str, ...], str]] = {
    "pronouns": (
        "🪪",
        "Pronouns",
        DEFAULT_PRONOUN_ROLE_NAMES,
        "Choose the pronoun roles you want shown. You can select more than one. Page 1 is Pronouns — Core, page 2 is Pronouns — Neopronouns; picks on both pages stack. For a set that is not listed, use Suggest one.",
    ),
    "identity": (
        "🌈",
        "Identity",
        DEFAULT_IDENTITY_ROLE_NAMES,
        "Choose optional identity roles. You can select more than one. Page 1 is Identity — Core, page 2 is Identity — More identities; picks on both pages stack. These are cosmetic only and never control access.",
    ),
    "interests": (
        "🎮",
        "Interests",
        DEFAULT_INTEREST_ROLE_NAMES,
        "Choose interests so other members know what you like talking about. These do not ping you or unlock access.",
    ),
    "games": (
        "🕹️",
        "Games",
        DEFAULT_GAME_ROLE_NAMES,
        "Choose your platforms, the genres you play, and the games you want pings for. Game title roles can be pinged.",
    ),
    "schedule_region": (
        "🕒",
        "Schedule & Region",
        DEFAULT_SCHEDULE_REGION_ROLE_NAMES,
        "Choose your region and when you are usually around, so people can find sesh and game partners on your schedule.",
    ),
    "vibe": (
        "🌿",
        "Vibe",
        DEFAULT_VIBE_ROLE_NAMES,
        "Choose your vibe. Indica, Sativa and Hybrid are pick-one; everything else is pick as many as fit.",
    ),
    "colors": (
        "🎨",
        "Colors",
        DEFAULT_COLOR_ROLE_NAMES,
        "Pick one name color. Choosing a new one replaces the old one; pick none to remove it.",
    ),
}

# Selection mode per category. Anything not listed is "multi".
# "single" categories keep at most one role from the whole category.
PROFILE_CATEGORY_MODES: dict[str, str] = {
    "colors": "single",
}

# Exclusive subgroups inside a multi category: at most one selected role
# may come from each subgroup (the Vibe strain trio).
PROFILE_SINGLE_PICK_SUBGROUPS: dict[str, tuple[tuple[str, ...], ...]] = {
    "vibe": (VIBE_STRAIN_ROLE_NAMES,),
}

# Picker page sizes per category. Pronouns page 1 holds exactly the
# Core list and page 2 the Neopronouns; Identity page 1 holds Core and
# page 2 More identities. Other categories use Discord's 25-option cap.
PROFILE_CATEGORY_PAGE_SIZES: dict[str, int] = {
    "pronouns": len(PRONOUN_CORE_ROLE_NAMES),
    "identity": len(IDENTITY_CORE_ROLE_NAMES),
}

PROFILE_CATEGORY_PAGE_LABELS: dict[str, tuple[str, ...]] = {
    "pronouns": ("Pronouns — Core", "Pronouns — Neopronouns"),
    "identity": ("Identity — Core", "Identity — More identities"),
}


def _category_page_size(category_key: str) -> int:
    size = PROFILE_CATEGORY_PAGE_SIZES.get(str(category_key or "").lower(), 25)
    return max(1, min(int(size or 25), 25))


def _category_page_label(category_key: str, page: int) -> str:
    labels = PROFILE_CATEGORY_PAGE_LABELS.get(str(category_key or "").lower())
    if labels and 0 <= int(page) < len(labels):
        return labels[int(page)]
    payload = PROFILE_CATEGORIES.get(str(category_key or "").lower())
    return payload[1] if payload else "Profile Roles"


def _profile_pick_diff(
    category_key: str,
    category_roles: list[discord.Role],
    selected_ids: set[int],
    held_ids: set[int],
    *,
    page: Optional[int] = None,
) -> tuple[list[discord.Role], list[discord.Role]]:
    """Compute the add/remove diff for one profile picker press.

    The diff is scoped to the pressed page when ``page`` is given, so
    picks accumulate across a category's split pages: a role on another
    page is never added or removed by this press. An unpaged (legacy)
    press diffs the whole category, exactly as before.

    Single-pick categories keep only the first selected role in
    category order; exclusive subgroups inside a multi category (the
    Vibe strain trio) likewise keep only their first selected role.
    """
    roles = list(category_roles or [])
    if page is not None:
        size = _category_page_size(category_key)
        start = max(0, int(page)) * size
        roles = roles[start:start + size]

    selected = {int(role.id) for role in roles if int(role.id) in selected_ids}

    if PROFILE_CATEGORY_MODES.get(str(category_key or "").lower()) == "single":
        keep = next((int(role.id) for role in roles if int(role.id) in selected), None)
        selected = {keep} if keep is not None else set()

    for subgroup in PROFILE_SINGLE_PICK_SUBGROUPS.get(str(category_key or "").lower(), ()):
        subgroup_keys = {_role_name_key(name) for name in subgroup}
        picked = [role for role in roles if _role_name_key(role.name) in subgroup_keys and int(role.id) in selected]
        for extra in picked[1:]:
            selected.discard(int(extra.id))

    to_add = [role for role in roles if int(role.id) in selected and int(role.id) not in held_ids]
    to_remove = [role for role in roles if int(role.id) not in selected and int(role.id) in held_ids]
    return to_add, to_remove

profile_group = app_commands.Group(
    name="profile",
    description="Build and use member profile panels.",
)

roles_group = app_commands.Group(
    name="roles",
    description="Advanced role-panel tools.",
)


def _role_name_key(name: str) -> str:
    return str(name or "").strip().casefold()


def _find_role_by_name(guild: discord.Guild, name: str) -> Optional[discord.Role]:
    target = _role_name_key(name)
    for role in list(getattr(guild, "roles", []) or []):
        if isinstance(role, discord.Role) and _role_name_key(role.name) == target:
            return role
    return None


def _can_manage(role: discord.Role, guild: discord.Guild) -> tuple[bool, str]:
    me = guild.me
    if not isinstance(me, discord.Member):
        return False, "Dank Shield could not resolve its bot member."
    try:
        if not (me.guild_permissions.manage_roles or me.guild_permissions.administrator):
            return False, "Dank Shield is missing Manage Roles."
        if role >= me.top_role:
            return False, f"Move Dank Shield's role above {role.mention}."
        if role.is_default() or role.managed:
            return False, f"{role.mention} cannot be member-assigned."
    except Exception:
        return False, "Discord role hierarchy could not be checked."
    return True, ""


def _bot_can_create_roles(guild: discord.Guild) -> tuple[bool, str]:
    me = guild.me
    if not isinstance(me, discord.Member):
        return False, "Dank Shield could not resolve its bot member."
    try:
        if not (me.guild_permissions.manage_roles or me.guild_permissions.administrator):
            return False, "Dank Shield is missing Manage Roles."
    except Exception:
        return False, "Discord role permissions could not be checked."
    return True, ""


async def _ensure_role(
    guild: discord.Guild,
    name: str,
    *,
    reason: str,
    colour: Optional[discord.Color] = None,
    hoist: bool = False,
    mentionable: bool = False,
) -> discord.Role:
    """Create-or-lookup a self-role by exact name (idempotent).

    An existing role is returned untouched; the display attributes only
    apply when the role is first created.
    """
    existing = _find_role_by_name(guild, name)
    if isinstance(existing, discord.Role):
        return existing
    return await guild.create_role(
        name=name[:100],
        colour=colour if colour is not None else discord.Color.default(),
        hoist=bool(hoist),
        mentionable=bool(mentionable),
        reason=reason,
    )


def _profile_role_create_attrs(name: str) -> dict[str, Any]:
    """Display attributes for a profile role the builder is about to create."""
    attrs: dict[str, Any] = {}
    hex_value = PROFILE_COLOR_ROLE_HEX.get(name)
    if hex_value is not None:
        attrs["colour"] = discord.Color(int(hex_value))
        attrs["hoist"] = True
    if name in PROFILE_PINGABLE_ROLE_NAMES:
        attrs["mentionable"] = True
    return attrs


async def _ack_profile_action(interaction: discord.Interaction) -> None:
    """Acknowledge slow profile/self-role actions before Discord times them out.

    Public panels stay permanent, but role edits/channel fixes can take longer
    than Discord's component response window. Defer before slow work so users do
    not see "interaction failed".
    """
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
    except Exception:
        pass


async def _reply(interaction: discord.Interaction, content: str, *, ok: bool = True) -> None:
    prefix = "✅ " if ok else "❌ "
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(
                prefix + content,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.followup.send(
                prefix + content,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except Exception:
        pass


def _profile_press_can_update_in_place(interaction: discord.Interaction) -> bool:
    """True when a press sits on one of our own ephemeral v2 profile surfaces.

    The refreshed profile editor and its category picker are components-v2
    ephemerals owned by the pressing member, so the message behind the
    press may be replaced in place once roles are applied. Presses on the
    legacy posted panels (public messages) or on classic-embed ephemerals
    (the Member Setup interests picker, the cosmetics picker) must never
    be edited in place — they keep the followup-reply flow.
    """

    message = getattr(interaction, "message", None)
    flags = getattr(message, "flags", None)
    return bool(
        message is not None
        and getattr(flags, "ephemeral", False)
        and getattr(flags, "components_v2", False)
    )


async def _ack_profile_update(interaction: discord.Interaction) -> bool:
    """Acknowledge a profile mutation press (pick / clear).

    Returns True when the press can update its own message in place: the
    press is acknowledged with a deferred message update (no ephemeral
    "thinking" response), so :func:`_replace_profile_message_with_editor`
    can later swap that exact message for the refreshed editor. Every
    other press keeps the classic thinking ack from
    :func:`_ack_profile_action` and reports through a followup reply.
    """

    if not _profile_press_can_update_in_place(interaction):
        await _ack_profile_action(interaction)
        return False

    try:
        if not interaction.response.is_done():
            await interaction.response.defer()
    except Exception:
        pass
    return True


async def _replace_profile_message_with_editor(
    interaction: discord.Interaction,
    member: discord.Member,
    notice: str,
) -> bool:
    """Swap the pressed ephemeral message for a freshly built profile editor.

    The editor is rebuilt from the member's roles *after* the mutation was
    applied, so what the member ends up looking at can never be the stale
    pre-pick snapshot. Returns False (leaving the caller to fall back to a
    plain reply) when the edit is unavailable for any reason.
    """

    try:
        setup_review = await _profile_setup_review_notice(member)
        layout = ProfileEditorLayout(member, setup_review=setup_review, notice=notice)
        if interaction.response.is_done():
            await interaction.edit_original_response(
                view=layout,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.edit_message(
                view=layout,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return True
    except Exception:
        return False


def _all_profile_role_names() -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for _key, payload in PROFILE_CATEGORIES.items():
        for name in payload[2]:
            clean = str(name or "").strip()
            if clean and clean.casefold() not in seen:
                seen.add(clean.casefold())
                out.append(clean)
    return tuple(out)


def _category_roles(guild: discord.Guild, category_key: str) -> list[discord.Role]:
    payload = PROFILE_CATEGORIES.get(str(category_key or "").lower())
    if not payload:
        return []
    roles: list[discord.Role] = []
    for name in payload[2]:
        role = _find_role_by_name(guild, name)
        if isinstance(role, discord.Role):
            roles.append(role)
    return roles


def _short_role_label(role_name: str) -> str:
    text = str(role_name or "").strip()
    for prefix in ("Pronouns: ", "Identity: ", "Interest: ", "Game: ", "Region: ", "Schedule: ", "Vibe: ", "Color: "):
        if text.casefold().startswith(prefix.casefold()):
            text = text[len(prefix):]
            break
    return text[:100] or "Role"


def _profile_channel_missing(guild: discord.Guild, channel: discord.TextChannel) -> list[str]:
    me = guild.me
    if not isinstance(me, discord.Member):
        return ["Resolve bot member"]

    perms = channel.permissions_for(me)
    missing: list[str] = []
    if not perms.view_channel:
        missing.append("View Channel")
    if not perms.send_messages:
        missing.append("Send Messages")
    if not perms.embed_links:
        missing.append("Embed Links")
    return missing


def _profile_manual_blockers(guild: discord.Guild) -> list[str]:
    me = guild.me
    if not isinstance(me, discord.Member):
        return ["Dank Shield bot member could not be resolved."]

    blockers: list[str] = []
    if not (me.guild_permissions.manage_roles or me.guild_permissions.administrator):
        blockers.append("Dank Shield is missing Manage Roles.")

    for role_name in _all_profile_role_names():
        role = _find_role_by_name(guild, role_name)
        if isinstance(role, discord.Role):
            ok, why = _can_manage(role, guild)
            if not ok:
                blockers.append(why)
                break

    return blockers


def _profile_can_fix_channel(guild: discord.Guild) -> bool:
    me = guild.me
    if not isinstance(me, discord.Member):
        return False
    return bool(me.guild_permissions.manage_channels or me.guild_permissions.administrator)


def _profile_builder_status(guild: discord.Guild, channel: discord.TextChannel) -> tuple[bool, list[str], list[str]]:
    manual = _profile_manual_blockers(guild)
    channel_missing = _profile_channel_missing(guild, channel)
    fixable = channel_missing if channel_missing and _profile_can_fix_channel(guild) else []

    if channel_missing and not fixable:
        manual.append(f"Missing in {channel.mention}: " + ", ".join(channel_missing))

    ready = not manual and not channel_missing
    return ready, fixable, manual


def _member_profile_roles(member: discord.Member, names: tuple[str, ...]) -> list[discord.Role]:
    keys = {_role_name_key(name) for name in names}
    return [role for role in member.roles if _role_name_key(role.name) in keys]


def _role_labels(roles: list[discord.Role]) -> str:
    if not roles:
        return "Not set"
    return ", ".join(_short_role_label(role.name) for role in roles)[:1024]


def _config_role_ids(config: Mapping[str, Any], key: str) -> list[int]:
    raw = config.get(key)
    values: list[Any]
    if isinstance(raw, (list, tuple, set)):
        values = list(raw)
    elif isinstance(raw, str):
        values = re.findall(r"\d{5,25}", raw)
    else:
        values = []

    seen: set[int] = set()
    out: list[int] = []
    for value in values:
        try:
            role_id = int(str(value).strip())
        except Exception:
            continue
        if role_id <= 0 or role_id in seen:
            continue
        seen.add(role_id)
        out.append(role_id)
    return out[:PROFILE_COSMETIC_MAX_ROLES]


async def _profile_cosmetic_config(guild: discord.Guild):
    from stoney_verify.guild_config import get_guild_config

    return await get_guild_config(int(guild.id), refresh=True)


async def _profile_cosmetic_role_ids(guild: discord.Guild) -> tuple[list[int], Mapping[str, Any]]:
    config = await _profile_cosmetic_config(guild)
    return _config_role_ids(config, PROFILE_COSMETIC_ROLE_IDS_KEY), config


async def _save_profile_cosmetic_role_ids(guild: discord.Guild, role_ids: list[int]):
    from stoney_verify.guild_config import upsert_guild_config

    clean: list[str] = []
    seen: set[int] = set()
    for role_id in role_ids:
        try:
            rid = int(role_id)
        except Exception:
            continue
        if rid <= 0 or rid in seen:
            continue
        seen.add(rid)
        clean.append(str(rid))
        if len(clean) >= PROFILE_COSMETIC_MAX_ROLES:
            break

    return await upsert_guild_config(
        int(guild.id),
        {PROFILE_COSMETIC_ROLE_IDS_KEY: clean},
    )


def _profile_protected_role_ids(config: Mapping[str, Any]) -> set[int]:
    protected: set[int] = set()
    for key in (
        "unverified_role_id",
        "verified_role_id",
        "resident_role_id",
        "staff_role_id",
        "vc_staff_role_id",
    ):
        try:
            role_id = int(str(config.get(key) or "0").strip())
        except Exception:
            role_id = 0
        if role_id > 0:
            protected.add(role_id)
    return protected


def _role_has_sensitive_permissions(role: discord.Role) -> bool:
    perms = getattr(role, "permissions", None)
    if perms is None:
        return False
    for perm_name in PROFILE_COSMETIC_DENY_PERMISSIONS:
        try:
            if bool(getattr(perms, perm_name, False)):
                return True
        except Exception:
            continue
    return False


def _profile_cosmetic_role_blocker(
    guild: discord.Guild,
    role: discord.Role,
    config: Mapping[str, Any],
) -> str:
    ok, why = _can_manage(role, guild)
    if not ok:
        return why

    try:
        if int(role.id) in _profile_protected_role_ids(config):
            return f"{role.mention} is part of this server's access/staff/verification setup and cannot be self-selected."
    except Exception:
        pass

    try:
        if _role_has_sensitive_permissions(role):
            return f"{role.mention} has sensitive permissions and cannot be offered as a cosmetic role."
    except Exception:
        return f"{role.mention} permissions could not be checked safely."

    name_key = _role_name_key(getattr(role, "name", ""))
    if any(part in name_key for part in PROFILE_COSMETIC_BLOCKED_NAME_PARTS):
        return f"{role.mention} looks like a system/access/staff role. Rename it or use a different cosmetic role."

    return ""


async def _profile_configured_cosmetic_roles(
    guild: discord.Guild,
    *,
    validate: bool = True,
) -> list[discord.Role]:
    role_ids, config = await _profile_cosmetic_role_ids(guild)
    roles: list[discord.Role] = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        if not isinstance(role, discord.Role):
            continue
        if validate and _profile_cosmetic_role_blocker(guild, role, config):
            continue
        roles.append(role)
    return roles[:PROFILE_COSMETIC_MAX_ROLES]


def _profile_cosmetic_choices(member: discord.Member, roles: list[discord.Role]) -> list[DankChoice]:
    choices: list[DankChoice] = []
    for role in roles[:PROFILE_COSMETIC_MAX_ROLES]:
        selected = role in member.roles
        choices.append(
            DankChoice(
                label=str(role.name or "Role / Cosmetic")[:100],
                value=str(int(role.id)),
                description="Currently selected" if selected else "Optional role / cosmetic",
                emoji="🎭",
                default=selected,
            )
        )
    return choices


def _profile_cosmetics_embed(
    guild: discord.Guild,
    member: discord.Member,
    roles: list[discord.Role],
) -> discord.Embed:
    selected = [role for role in roles if role in member.roles]
    embed = discord.Embed(
        title="🎭 Profile Tags & Cosmetics",
        description=(
            "Pick the optional cosmetic roles you want shown on your server profile. "
            "These never grant access, staff tools, verification, moderation, or ticket permissions."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="Available cosmetics",
        value="\n".join(f"• {role.mention}" for role in roles)[:1024] if roles else "No server cosmetics are available yet.",
        inline=False,
    )
    embed.add_field(
        name="Currently selected",
        value="\n".join(f"• {role.mention}" for role in selected)[:1024] if selected else "None selected",
        inline=False,
    )
    embed.set_footer(text=f"{guild.name} cosmetics • Dank Shield Profile Builder")
    return embed


async def _profile_cosmetic_manager_embed(guild: discord.Guild) -> discord.Embed:
    role_ids, config = await _profile_cosmetic_role_ids(guild)
    embed = discord.Embed(
        title="🎭 Server Cosmetic Role Manager",
        description=(
            "Add existing server roles that members may self-select from the Profile Panel. "
            "Only safe cosmetic roles should be added here."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )

    if not role_ids:
        embed.add_field(
            name="Configured cosmetic roles",
            value="None yet. Use the role selector below to add one.",
            inline=False,
        )
    else:
        lines: list[str] = []
        for role_id in role_ids:
            role = guild.get_role(int(role_id))
            if not isinstance(role, discord.Role):
                lines.append(f"• Missing role `{role_id}` — remove it from this manager.")
                continue
            blocker = _profile_cosmetic_role_blocker(guild, role, config)
            if blocker:
                lines.append(f"• ⚠️ {role.mention} — blocked: {blocker}")
            else:
                lines.append(f"• ✅ {role.mention}")
        embed.add_field(name="Configured cosmetic roles", value="\n".join(lines)[:1024], inline=False)

    embed.add_field(
        name="Safety rules",
        value=(
            "Blocked automatically: staff/access/verification roles, roles with sensitive permissions, "
            "managed roles, @everyone, and roles above the bot."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield Profile Builder • designated picker flow")
    return embed


async def _handle_profile_cosmetics_pick(interaction: discord.Interaction, values: list[str]) -> None:
    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if guild is None or member is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)

    await _ack_profile_action(interaction)

    roles = await _profile_configured_cosmetic_roles(guild, validate=True)
    allowed = {int(role.id): role for role in roles}
    selected = {int(value) for value in values if str(value).isdigit() and int(value) in allowed}

    to_add = [role for role_id, role in allowed.items() if role_id in selected and role not in member.roles and _can_manage(role, guild)[0]]
    to_remove = [role for role_id, role in allowed.items() if role_id not in selected and role in member.roles and _can_manage(role, guild)[0]]

    try:
        if to_add:
            await member.add_roles(*to_add, reason="Dank Shield profile cosmetics")
        if to_remove:
            await member.remove_roles(*to_remove, reason="Dank Shield profile cosmetics")
    except Exception as exc:
        return await _reply(interaction, f"Could not update cosmetic roles: {type(exc).__name__}.", ok=False)

    changes: list[str] = []
    if to_add:
        changes.append("Added: " + ", ".join(role.mention for role in to_add))
    if to_remove:
        changes.append("Removed: " + ", ".join(role.mention for role in to_remove))

    await _reply(interaction, "\n".join(changes) if changes else "No cosmetic role changes needed.", ok=True)


async def _handle_profile_cosmetics_remove_pick(interaction: discord.Interaction, values: list[str]) -> None:
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)

    await _ack_profile_action(interaction)

    selected = {int(value) for value in values if str(value).isdigit()}
    if not selected:
        return await _reply(interaction, "No cosmetic roles selected for removal.", ok=False)

    role_ids, _config = await _profile_cosmetic_role_ids(guild)
    remaining = [role_id for role_id in role_ids if int(role_id) not in selected]
    await _save_profile_cosmetic_role_ids(guild, remaining)

    removed_labels = []
    for role_id in selected:
        role = guild.get_role(int(role_id))
        removed_labels.append(role.mention if isinstance(role, discord.Role) else f"`{role_id}`")

    await _reply(interaction, "Removed from cosmetic allowlist: " + ", ".join(removed_labels), ok=True)


PROFILE_ROLE_PICKER_PAGE_SIZE = 20


def _profile_role_picker_candidates(guild: discord.Guild) -> list[discord.Role]:
    """Server roles shown in the centralized Profile Role Builder picker.

    We intentionally show all normal roles that are below the bot and not
    managed/default. Sensitive/access roles can still be blocked after selection
    with the normal safety explanation, but staff can browse names instead of
    relying on Discord's native role search UI.
    """

    roles: list[discord.Role] = []
    me = guild.me
    for role in reversed(list(getattr(guild, "roles", []) or [])):
        if not isinstance(role, discord.Role):
            continue
        try:
            if role.is_default() or role.managed:
                continue
            if isinstance(me, discord.Member) and role >= me.top_role and not me.guild_permissions.administrator:
                continue
        except Exception:
            continue
        roles.append(role)
    return roles


def _profile_role_picker_choices(guild: discord.Guild, *, page: int = 0) -> tuple[list[DankChoice], int, int, int]:
    roles = _profile_role_picker_candidates(guild)
    total = len(roles)
    pages = max(1, (total + PROFILE_ROLE_PICKER_PAGE_SIZE - 1) // PROFILE_ROLE_PICKER_PAGE_SIZE)
    page = max(0, min(int(page or 0), pages - 1))
    start = page * PROFILE_ROLE_PICKER_PAGE_SIZE
    chunk = roles[start:start + PROFILE_ROLE_PICKER_PAGE_SIZE]
    choices = [
        DankChoice(
            label=str(role.name or "Role")[:100],
            value=str(int(role.id)),
            description=f"Role {start + index + 1} of {total}",
            emoji="🧩",
        )
        for index, role in enumerate(chunk)
    ]
    return choices, page, pages, total


def _profile_role_picker_embed(guild: discord.Guild, *, page: int = 0) -> discord.Embed:
    choices, page, pages, total = _profile_role_picker_choices(guild, page=page)
    embed = discord.Embed(
        title="🧩 Add Profile Tags & Cosmetics",
        description=(
            "Browse existing server roles with the Dank Shield picker. "
            "No Discord search box needed. Pick one or more safe roles from this page."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    if choices:
        embed.add_field(
            name=f"Roles page {page + 1}/{pages}",
            value="\n".join(f"• `{choice.label}`" for choice in choices)[:1024],
            inline=False,
        )
    else:
        embed.add_field(name="Roles", value="No eligible server roles are visible to the bot.", inline=False)
    embed.add_field(
        name="Safety",
        value="Staff/access/verification/moderation roles are blocked when selected. Only profile-safe roles are saved.",
        inline=False,
    )
    embed.set_footer(text=f"{total} browsable role(s) • centralized Dank picker")
    return embed


async def _handle_profile_role_add_picker(interaction: discord.Interaction, values: list[str]) -> None:
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)

    await _ack_profile_action(interaction)

    role_ids, config = await _profile_cosmetic_role_ids(guild)
    added: list[str] = []
    skipped: list[str] = []

    for value in values:
        if not str(value).isdigit():
            continue
        role = guild.get_role(int(value))
        if not isinstance(role, discord.Role):
            skipped.append(f"`{value}` no longer exists")
            continue
        blocker = _profile_cosmetic_role_blocker(guild, role, config)
        if blocker:
            skipped.append(f"{role.mention}: {blocker}")
            continue
        if int(role.id) in role_ids:
            skipped.append(f"{role.mention}: already added")
            continue
        if len(role_ids) >= PROFILE_COSMETIC_MAX_ROLES:
            skipped.append(f"{role.mention}: profile tag limit reached")
            continue
        role_ids.append(int(role.id))
        added.append(role.mention)

    if added:
        await _save_profile_cosmetic_role_ids(guild, role_ids)

    lines: list[str] = []
    if added:
        lines.append("Added: " + ", ".join(added))
    if skipped:
        lines.append("Skipped:\n" + "\n".join(f"• {item}" for item in skipped[:8]))
    await _reply(interaction, "\n".join(lines) if lines else "No profile tag changes needed.", ok=bool(added))


class ProfileRoleAddPickerView(DankMultiPickerView):
    def __init__(self, *, author_id: int, guild: discord.Guild, page: int = 0) -> None:
        choices, page, pages, _total = _profile_role_picker_choices(guild, page=page)
        super().__init__(
            author_id=author_id,
            choices=choices,
            on_pick=_handle_profile_role_add_picker,
            custom_id=f"{PROFILE_PREFIX}builder:role_add_picker:{page}",
            placeholder=f"Choose roles from page {page + 1}/{pages}…",
            min_values=0,
            max_values=len(choices),
            include_cancel=False,
            allow_anyone=False,
        )
        self.guild_id = int(guild.id)
        self.page = int(page)
        self.pages = int(pages)
        self.add_item(ProfileRolePickerPageButton(delta=-1, disabled=self.page <= 0, row=1))
        self.add_item(ProfileRolePickerPageButton(delta=1, disabled=self.page >= self.pages - 1, row=1))
        self.add_item(ProfileRolePickerBackButton(row=2))
        self.add_item(CloseRolePanelButton(row=2))


class ProfileRolePickerPageButton(discord.ui.Button):
    def __init__(self, *, delta: int, disabled: bool, row: int) -> None:
        self.delta = int(delta)
        super().__init__(
            label="Previous Roles" if self.delta < 0 else "Next Roles",
            emoji="⬅️" if self.delta < 0 else "➡️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{PROFILE_PREFIX}builder:role_picker_page:{'prev' if self.delta < 0 else 'next'}",
            row=row,
            disabled=bool(disabled),
        )

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if not isinstance(view, ProfileRoleAddPickerView):
            return await _reply(interaction, "Picker expired. Reopen Profile Tags & Cosmetics.", ok=False)
        if not await view.interaction_check(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        page = max(0, min(view.page + self.delta, view.pages - 1))
        await interaction.response.edit_message(
            embed=_profile_role_picker_embed(guild, page=page),
            view=ProfileRoleAddPickerView(author_id=view.author_id, guild=guild, page=page),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ProfileRolePickerBackButton(discord.ui.Button):
    def __init__(self, *, row: int) -> None:
        super().__init__(
            label="Back to Roles",
            emoji="↩️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{PROFILE_PREFIX}builder:role_picker_back",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if isinstance(view, ProfileRoleAddPickerView) and not await view.interaction_check(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        if not interaction.response.is_done():
            await interaction.response.defer()
        await interaction.edit_original_response(
            embed=await _profile_cosmetic_manager_embed(guild),
            view=ProfileCosmeticRoleManagerView(author_id=int(interaction.user.id)),
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _open_profile_role_add_picker(interaction: discord.Interaction, *, page: int = 0) -> None:
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)
    await interaction.response.edit_message(
        embed=_profile_role_picker_embed(guild, page=page),
        view=ProfileRoleAddPickerView(author_id=int(interaction.user.id), guild=guild, page=page),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _open_profile_cosmetics(
    interaction: discord.Interaction,
    guild: discord.Guild,
    member: discord.Member,
    *,
    replace_message: bool = False,
) -> None:
    from .public_member_cosmetics import MemberCosmeticEntryView, load_member_cosmetic_catalog

    roles = await _profile_configured_cosmetic_roles(guild, validate=True)
    catalog_entries, _catalog_config = await load_member_cosmetic_catalog(guild)

    if not roles:
        embed = discord.Embed(
            title="🎭 Profile Tags & Cosmetics",
            description=(
                "No staff-added profile tags are available yet, but you can create your own cosmetic role "
                "or wear one another member created. Created roles join the shared member catalog for everyone."
            ),
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        if catalog_entries:
            embed.add_field(
                name="Member-created cosmetics",
                value=f"{len(catalog_entries)} in the catalog — use **Wear a Creation** below.",
                inline=False,
            )
        embed.add_field(
            name="Staff-added tags",
            value="Authorized staff can add more from `/dank home` → **Members, Roles & Profiles** → **Profile Builder** → **Profile Tags & Cosmetics**.",
            inline=False,
        )
        embed.set_footer(text=f"{guild.name} cosmetics • Dank Shield Profile Builder")
        entry_view = MemberCosmeticEntryView(author_id=int(member.id), has_catalog=bool(catalog_entries))
        entry_view.add_item(BackToRoleCenterButton(row=2))
        entry_view.add_item(CloseRolePanelButton(row=2))
        if replace_message and interaction.message is not None:
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    content=None,
                    embed=embed,
                    view=entry_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.response.edit_message(
                    content=None,
                    embed=embed,
                    view=entry_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return
        await interaction.response.send_message(
            embed=embed,
            view=entry_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    embed = _profile_cosmetics_embed(guild, member, roles)
    if catalog_entries:
        worn = next(
            (entry for entry in catalog_entries if int(entry.role_id) in {int(role.id) for role in member.roles}),
            None,
        )
        embed.add_field(
            name="Member-created cosmetics",
            value=(
                f"{len(catalog_entries)} in the shared catalog. "
                + (f"You are wearing **{worn.name}**." if worn else "Use the buttons below to create your own or wear a member creation.")
            ),
            inline=False,
        )
    view = DankMultiPickerView(
        author_id=int(member.id),
        choices=_profile_cosmetic_choices(member, roles),
        on_pick=_handle_profile_cosmetics_pick,
        custom_id=f"{PROFILE_PREFIX}cosmetics_select",
        placeholder="Choose your profile tags/cosmetics…",
        min_values=0,
        max_values=len(roles),
        allow_anyone=False,
    )
    create_button = discord.ui.Button(
        label="Create Cosmetic",
        emoji="🎨",
        style=discord.ButtonStyle.primary,
        custom_id=f"{PROFILE_PREFIX}member_cosmetic:open_create",
        row=1,
    )

    async def _open_create_from_cosmetics(press: discord.Interaction) -> None:
        from .public_member_cosmetics import open_member_cosmetic_create

        await open_member_cosmetic_create(press)

    create_button.callback = _open_create_from_cosmetics  # type: ignore[method-assign]
    view.add_item(create_button)
    if catalog_entries:
        catalog_button = discord.ui.Button(
            label="Wear a Creation",
            emoji="🎭",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{PROFILE_PREFIX}member_cosmetic:open_catalog",
            row=1,
        )

        async def _open_catalog_from_cosmetics(press: discord.Interaction) -> None:
            from .public_member_cosmetics import open_member_cosmetic_catalog

            await open_member_cosmetic_catalog(press)

        catalog_button.callback = _open_catalog_from_cosmetics  # type: ignore[method-assign]
        view.add_item(catalog_button)
    view.add_item(BackToRoleCenterButton(row=2))
    view.add_item(CloseRolePanelButton(row=2))
    if replace_message and interaction.message is not None:
        if interaction.response.is_done():
            await interaction.edit_original_response(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.edit_message(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


PROFILE_CARD_PAGE_SIZE = 8
PROFILE_CARD_FIELD_SOFT_LIMIT = 900


def _profile_role_detail_lines(roles: list[discord.Role]) -> str:
    if not roles:
        return "Not set"
    lines = []
    for role in roles:
        lines.append(f"• {_short_role_label(role.name)}")
    return "\n".join(lines)[:1024]


def _profile_role_entries(member: discord.Member) -> list[tuple[str, str, discord.Role]]:
    entries: list[tuple[str, str, discord.Role]] = []

    for role in _member_profile_roles(member, DEFAULT_PRONOUN_ROLE_NAMES):
        entries.append(("🪪", "Pronouns", role))

    for role in _member_profile_roles(member, DEFAULT_IDENTITY_ROLE_NAMES):
        entries.append(("🌈", "Identity", role))

    try:
        interest_names = DEFAULT_INTEREST_ROLE_NAMES
    except NameError:
        interest_names = tuple()

    for role in _member_profile_roles(member, interest_names):
        entries.append(("🎮", "Interests", role))

    return entries


def _profile_card_needs_pagination(member: discord.Member) -> bool:
    pronouns = _member_profile_roles(member, DEFAULT_PRONOUN_ROLE_NAMES)
    identity = _member_profile_roles(member, DEFAULT_IDENTITY_ROLE_NAMES)

    try:
        interest_names = DEFAULT_INTEREST_ROLE_NAMES
    except NameError:
        interest_names = tuple()

    interests = _member_profile_roles(member, interest_names)
    all_roles = pronouns + identity + interests

    if len(all_roles) > PROFILE_CARD_PAGE_SIZE:
        return True

    for role_group in (pronouns, identity, interests):
        if len(_profile_role_detail_lines(role_group)) > PROFILE_CARD_FIELD_SOFT_LIMIT:
            return True

    return False


def _profile_card_page_count(member: discord.Member) -> int:
    entries = _profile_role_entries(member)
    if not entries:
        return 1
    return max(1, (len(entries) + PROFILE_CARD_PAGE_SIZE - 1) // PROFILE_CARD_PAGE_SIZE)


def _profile_card_color(member: discord.Member) -> discord.Color:
    """Profile card color: the member's top colored role wins.

    Member-created cosmetic roles sit in the cosmetic band above every
    other colored role, so ``member.color`` is the equipped cosmetic's
    color whenever one is worn; otherwise it is the member's highest
    colored role color, falling back to blurple when they have none.
    """
    try:
        color = member.color
    except Exception:
        color = None
    if color is not None and int(getattr(color, "value", 0) or 0) != 0:
        return color  # type: ignore[return-value]
    return discord.Color.blurple()


def _profile_card(member: discord.Member, *, page: int = 0) -> discord.Embed:
    pronouns = _member_profile_roles(member, DEFAULT_PRONOUN_ROLE_NAMES)
    identity = _member_profile_roles(member, DEFAULT_IDENTITY_ROLE_NAMES)

    try:
        interest_names = DEFAULT_INTEREST_ROLE_NAMES
    except NameError:
        interest_names = tuple()

    interests = _member_profile_roles(member, interest_names)
    total_roles = len(pronouns) + len(identity) + len(interests)

    needs_pages = _profile_card_needs_pagination(member)
    page_count = _profile_card_page_count(member)
    page = max(0, min(int(page or 0), page_count - 1))

    embed = discord.Embed(
        title=f"{member.display_name}'s Profile",
        description="These profile labels are cosmetic only.",
        color=_profile_card_color(member),
        timestamp=discord.utils.utcnow(),
    )

    if not needs_pages:
        embed.add_field(name="🪪 Pronouns", value=_profile_role_detail_lines(pronouns), inline=False)
        embed.add_field(name="🌈 Identity", value=_profile_role_detail_lines(identity), inline=False)
        embed.add_field(name="🎮 Interests", value=_profile_role_detail_lines(interests), inline=False)
    else:
        entries = _profile_role_entries(member)
        start = page * PROFILE_CARD_PAGE_SIZE
        shown = entries[start:start + PROFILE_CARD_PAGE_SIZE]

        if shown:
            lines = [
                f"• {emoji} **{section}:** {_short_role_label(role.name)}"
                for emoji, section, role in shown
            ]
            embed.add_field(
                name=f"Profile roles {start + 1}-{start + len(shown)} of {len(entries)}",
                value="\n".join(lines)[:1024],
                inline=False,
            )
        else:
            embed.add_field(name="Profile roles", value="Not set", inline=False)

        embed.add_field(
            name="Pages",
            value=f"Page {page + 1}/{page_count}",
            inline=True,
        )

    embed.add_field(name="Profile roles", value=str(total_roles), inline=True)

    if member.joined_at:
        embed.add_field(name="Joined server", value=discord.utils.format_dt(member.joined_at, style="D"), inline=True)
    embed.add_field(name="Account created", value=discord.utils.format_dt(member.created_at, style="D"), inline=True)

    try:
        embed.set_thumbnail(url=member.display_avatar.url)
    except Exception:
        pass

    embed.set_footer(text="Dank Shield profile")
    return embed


class ProfileCardPageView(discord.ui.View):
    def __init__(self, *, member_id: int, page: int = 0) -> None:
        super().__init__(timeout=300)
        self.member_id = int(member_id)
        self.page = max(0, int(page or 0))

    async def _flip(self, interaction: discord.Interaction, delta: int) -> None:
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        member = guild.get_member(self.member_id)
        if not isinstance(member, discord.Member):
            return await _reply(interaction, "That member is no longer available in this server.", ok=False)

        page_count = _profile_card_page_count(member)
        next_page = max(0, min(self.page + int(delta), page_count - 1))

        await interaction.response.edit_message(
            embed=_profile_card(member, page=next_page),
            view=_profile_card_view(member, page=next_page),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Previous", emoji="⬅️", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:profile_page_prev", row=0)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await self._flip(interaction, -1)

    @discord.ui.button(label="Next", emoji="➡️", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:profile_page_next", row=0)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await self._flip(interaction, 1)


def _profile_card_view(member: discord.Member, *, page: int = 0) -> Optional[discord.ui.View]:
    if not _profile_card_needs_pagination(member):
        return None

    view = ProfileCardPageView(member_id=int(member.id), page=page)
    page_count = _profile_card_page_count(member)

    for child in view.children:
        try:
            if getattr(child, "custom_id", "") == "dank:profile:v1:profile_page_prev":
                child.disabled = int(page or 0) <= 0
            if getattr(child, "custom_id", "") == "dank:profile:v1:profile_page_next":
                child.disabled = int(page or 0) >= page_count - 1
        except Exception:
            pass

    return view


def _profile_card_view_with_actions(member: discord.Member, *, page: int = 0) -> discord.ui.View:
    """Profile view for the requesting user with obvious next actions."""

    view = _profile_card_view(member, page=page)
    if view is None:
        view = discord.ui.View(timeout=300)

    existing_ids = {
        str(getattr(child, "custom_id", "") or "")
        for child in list(getattr(view, "children", []) or [])
    }

    if f"{PROFILE_PREFIX}edit" not in existing_ids:
        view.add_item(
            discord.ui.Button(
                label="Edit My Profile",
                emoji="✏️",
                style=discord.ButtonStyle.primary,
                custom_id=f"{PROFILE_PREFIX}edit",
                row=1,
            )
        )

    if f"{PROFILE_PREFIX}full_roles_self" not in existing_ids:
        view.add_item(
            discord.ui.Button(
                label="All Profile Tags",
                emoji="📋",
                style=discord.ButtonStyle.secondary,
                custom_id=f"{PROFILE_PREFIX}full_roles_self",
                row=1,
            )
        )

    return view


def _profile_panel_embed(guild: discord.Guild, *, title: str = "Member Setup & Profile") -> discord.Embed:
    embed = discord.Embed(
        title=title[:256],
        description=(
            "Use this permanent panel for your server setup, profile roles, community choices, and future setup reviews.\n\n"
            "Press **Setup / Review** first when the server says your setup changed. Your existing valid choices are preserved. "
            "Use **Edit My Profile** for profile labels, **Tags & Cosmetics** for harmless extras, or "
            "**Community Pings** for opt-in community/notification roles."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="Available profile sections",
        value="\n".join(
            f"{emoji} **{label}**"
            for _key, (emoji, label, _names, _desc) in PROFILE_CATEGORIES.items()
        ),
        inline=False,
    )
    embed.add_field(
        name="Missing Identity?",
        value=(
            "Use **Missing Identity?** only when your identity is not listed. "
            "This sends a staff review request and does not create or assign a role automatically."
        ),
        inline=False,
    )
    embed.add_field(
        name="Setup updates",
        value="Dank Shield can ask you to review only the sections changed by a published server setup revision. Critical revisions may temporarily require setup review before Member Access is restored.",
        inline=False,
    )
    embed.add_field(name="Panel lifetime", value=public_panel_lifecycle_text("Member Setup panel", "Private setup/profile menus"), inline=False)
    embed.set_footer(text="Dank Shield Member Setup & Profile")
    return embed


def _profile_terms_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📘 Profile Terms",
        description=(
            "These labels are optional. Pick only what fits you, skip anything you do not want to share, "
            "and use Missing Identity if your label is not listed."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="🪪 Pronouns",
        value=(
            "**Pronouns** are the words people use when referring to you. You can pick more than one set, on both pages.\n"
            "**he/him, she/her, they/them, it/its** — the single sets. Only use it/its for someone who picked it themselves.\n"
            "**he/they, she/they, they/he, they/she** — two sets are fine; the first one listed is usually the favourite.\n"
            "**he/she, she/he** — both binary sets are fine, in either preference order.\n"
            "**any pronouns** — any set works. **no pronouns** — use the person's name instead. **ask me** — ask first.\n"
            "**custom** — your set is not listed; use **Suggest one** and staff can add it. You can also put the exact set in Discord's own profile Pronouns field."
        ),
        inline=False,
    )
    embed.add_field(
        name="✨ Neopronouns (Pronouns page 2)",
        value=(
            "Newer coined gender-neutral sets, ordered most-used first. They work like he/she/they in a sentence.\n"
            "**xe/xem** (zee/zem) — the most widely used neopronoun set.\n"
            "**fae/faer** (fay/fair) — fae/faerie-themed set, in use for over a decade.\n"
            "**ze/zir** and **ze/hir** (zee/zeer, zee/heer) — one old family, two different second words; they are separate roles because the words are not interchangeable.\n"
            "**ey/em** and **e/em** — two similar historic sets made by trimming they/them; both listed so you can point at your exact one.\n"
            "**ae/aer** (ay/air) — an established neutral set that members kept writing in when surveys dropped it.\n"
            "**ve/ver** and **per/pers** — older, quieter sets; per is short for \u201cperson\u201d.\n"
            "**star/star** — a \u201cnounself\u201d set built from a noun; it is the one nounself set popular enough to list. Others go through Suggest one.\n"
            "**thon/thon** — coined in 1858 as a blend of \u201cthat one\u201d, later revived."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield profile help")
    return embed


def _profile_terms_identity_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📘 Profile Terms — Identity",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="🌈 Identity",
        value=(
            "**Man** — someone who identifies as a man. **Woman** — someone who identifies as a woman.\n"
            "**Cisgender** — your gender matches the sex you were assigned at birth. Combine it with man or woman.\n"
            "**Trans man** — a man who was assigned female at birth. **Trans woman** — a woman who was assigned male at birth.\n"
            "**Transmasculine** — umbrella for people assigned female at birth whose gender leans masculine, including many non-binary people.\n"
            "**Transfeminine** — the mirror image: assigned male at birth, gender leans feminine.\n"
            "**Trans** — your gender differs from what you were assigned at birth.\n"
            "**Non-binary** — your gender is not only man or woman.\n"
            "**Prefer not to say** — choose this if you do not want to share."
        ),
        inline=False,
    )
    embed.add_field(
        name="🌈 Identity — more labels",
        value=(
            "**Demiboy / demigirl / demigender** — partly, not wholly, a boy, a girl, or a given gender; demigender is the umbrella word.\n"
            "**Bigender** — two genders, at once or alternating. **Pangender** — many genders, or all of them.\n"
            "**Genderqueer** — a gender that deliberately does not fit the man/woman system, with a proud \u201cqueer on purpose\u201d flavour.\n"
            "**Gender non-conforming** — you do not follow the expectations attached to a gender, whatever your other labels say.\n"
            "**Genderfluid** — your gender changes over time. **Genderflux** — your gender changes in strength, like a dimmer switch.\n"
            "**Agender** — you do not identify with a gender, or have little/no gender connection.\n"
            "**Queer (gender)** — you have figured it out and deliberately choose a broad label. That is the opposite of **questioning**, which means you are still working it out."
        ),
        inline=False,
    )
    embed.add_field(
        name="🌈 Identity — More identities (page 2)",
        value=(
            "**Neutrois** — a neutral gender: a gender that is present but neutral, rather than no gender at all.\n"
            "**Maverique** — a gender that is completely its own thing: not male, female, a mix, neutral, or an absence. Named after \u201cmaverick\u201d.\n"
            "**Xenogender** — an umbrella for genders best described with concepts outside normal gender language, like nature, space, or aesthetics.\n"
            "**Enby** — \u201cNB\u201d (non-binary) said out loud as a word; an extra label alongside non-binary, not a replacement.\n"
            "**Custom / ask staff** — your label is not listed; use **Suggest one**."
        ),
        inline=False,
    )
    embed.add_field(
        name="🚫 Deliberately not listed: intersex & Two-Spirit",
        value=(
            "**Intersex** describes a body (sex characteristics), not a gender — intersex people can be any gender, so it is not a gender role here.\n"
            "**Two-Spirit** is a term created by and for Indigenous North American people for specific traditional roles in their own cultures; a general pick-list would invite misuse.\n"
            "If either describes you, use **Suggest one** and staff can create it for you personally."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield profile help")
    return embed


def _profile_terms_groups_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📘 Profile Terms — Games, Schedule, Vibe & Colors",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="🕹️ Games",
        value=(
            "Platforms (Xbox, PlayStation, PC, Switch), genres (FPS, MMO, Open World/Survival, Racing, Simulation), "
            "and specific games. The game title roles (Minecraft, Fortnite, GTA Online, and the rest) can be pinged, "
            "so only pick titles you actually want pings for."
        ),
        inline=False,
    )
    embed.add_field(
        name="🕒 Schedule & Region",
        value=(
            "Your region (NA-East, NA-West, EU) and when you are usually around (Wake & Bake, Daytime, Night Owl, "
            "After Midnight, Weekend Warrior), so people can find sesh and game partners who are awake when you are."
        ),
        inline=False,
    )
    embed.add_field(
        name="🌿 Vibe",
        value=(
            "**Indica, Sativa, Hybrid** — your strain preference; pick one. "
            "The rest (Grower, Sipper, Movie Night, Music/DJ, Anime, Munchies/Chef, Art, Cars, Pets) are pick-as-many activity vibes."
        ),
        inline=False,
    )
    embed.add_field(
        name="🎨 Colors",
        value=(
            "One name color at a time. Picking a new color replaces the old one, and picking none removes it. "
            "Colors are just for looks and never control access."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield profile help")
    return embed


def _profile_terms_basics_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📘 Profile Terms — Interests & Pings",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="🎮 Interests",
        value=(
            "Interests are conversation tags. They help people find common topics. "
            "They do not ping you, unlock channels, verify you, or give permissions."
        ),
        inline=False,
    )
    embed.add_field(
        name="🌿 Community & Pings",
        value=(
            "Community roles can represent how you participate in this server. Notification roles are separate opt-ins. "
            "For example, **Stoner** can identify community membership while **Sesh Pings** controls /toke notifications."
        ),
        inline=False,
    )
    embed.add_field(
        name="✍️ Missing Identity / ➕ Missing Interest",
        value=(
            "These send a staff review request. They do not create or assign roles automatically."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield profile help")
    return embed


def _profile_terms_embeds() -> list[discord.Embed]:
    """The full What-do-these-mean help, partitioned into focused embeds.

    Each builder stays small enough for mobile (the mobile-panel
    regression guard caps fields per embed builder); Discord renders
    the list as one stacked help message.
    """
    return [
        _profile_terms_embed(),
        _profile_terms_identity_embed(),
        _profile_terms_groups_embed(),
        _profile_terms_basics_embed(),
    ]


def _profile_role_lines(member: discord.Member, names: tuple[str, ...]) -> str:
    roles = _member_profile_roles(member, names)
    if not roles:
        return "None"
    return "\n".join(f"• {_short_role_label(role.name)}" for role in roles)[:1024]


def _profile_full_roles_embed(member: discord.Member) -> discord.Embed:
    embed = discord.Embed(
        title=f"📋 {member.display_name}'s Profile Tags",
        description="Exact Discord roles currently shown on this member's profile.",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="🪪 Pronoun roles", value=_profile_role_lines(member, DEFAULT_PRONOUN_ROLE_NAMES), inline=False)
    embed.add_field(name="🌈 Identity roles", value=_profile_role_lines(member, DEFAULT_IDENTITY_ROLE_NAMES), inline=False)

    try:
        interest_names = DEFAULT_INTEREST_ROLE_NAMES
    except NameError:
        interest_names = tuple()
    if interest_names:
        embed.add_field(name="🎮 Interest roles", value=_profile_role_lines(member, interest_names), inline=False)

    try:
        embed.set_thumbnail(url=member.display_avatar.url)
    except Exception:
        pass

    embed.set_footer(text="Dank Shield profile tags")
    return embed


def _profile_full_roles_groups_embed(member: discord.Member) -> discord.Embed:
    embed = discord.Embed(
        title=f"📋 {member.display_name}'s Games, Schedule, Vibe & Color",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="🕹️ Game roles", value=_profile_role_lines(member, DEFAULT_GAME_ROLE_NAMES), inline=False)
    embed.add_field(name="🕒 Schedule & Region roles", value=_profile_role_lines(member, DEFAULT_SCHEDULE_REGION_ROLE_NAMES), inline=False)
    embed.add_field(name="🌿 Vibe roles", value=_profile_role_lines(member, DEFAULT_VIBE_ROLE_NAMES), inline=False)
    embed.add_field(name="🎨 Color role", value=_profile_role_lines(member, DEFAULT_COLOR_ROLE_NAMES), inline=False)
    embed.set_footer(text="Dank Shield profile tags")
    return embed


def _profile_full_roles_embeds(member: discord.Member) -> list[discord.Embed]:
    """Full profile tags, partitioned into focused embeds for mobile."""
    return [_profile_full_roles_embed(member), _profile_full_roles_groups_embed(member)]


class ProfileCardActionView(discord.ui.View):
    def __init__(self, *, member_id: int) -> None:
        super().__init__(timeout=300)
        self.member_id = int(member_id)

    @discord.ui.button(label="View Full Profile Tags", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:full_roles", row=0)
    async def full_roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        member = guild.get_member(self.member_id)
        if not isinstance(member, discord.Member):
            return await _reply(interaction, "That member is no longer available in this server.", ok=False)

        await interaction.response.send_message(
            embeds=_profile_full_roles_embeds(member),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _profile_human_members(guild: discord.Guild) -> list[discord.Member]:
    members: list[discord.Member] = []
    for member in list(getattr(guild, "members", []) or []):
        if isinstance(member, discord.Member) and not member.bot:
            members.append(member)

    def sort_key(member: discord.Member) -> tuple[str, str]:
        return (
            str(getattr(member, "display_name", "") or "").casefold(),
            str(getattr(member, "name", "") or "").casefold(),
        )

    return sorted(members, key=sort_key)


def _profile_member_label(member: discord.Member) -> str:
    display = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "Member")
    username = str(getattr(member, "name", "") or member)
    label = display if display.casefold() == username.casefold() else f"{display} (@{username})"
    return label[:100]


def _profile_member_description(member: discord.Member) -> str:
    joined = ""
    try:
        if member.joined_at:
            joined = f" • joined {member.joined_at.date().isoformat()}"
    except Exception:
        joined = ""
    return f"Human member • ID {member.id}{joined}"[:100]


def _profile_member_page_embed(guild: discord.Guild, *, page: int, per_page: int = 25) -> discord.Embed:
    members = _profile_human_members(guild)
    total = len(members)
    max_page = max(0, (total - 1) // per_page) if total else 0
    page = max(0, min(int(page or 0), max_page))

    start = page * per_page
    shown = members[start:start + per_page]

    embed = discord.Embed(
        title="👥 View Member Profile",
        description=(
            "Pick a human member from Dank Shield's list. Bots are hidden.\n"
            "Use Next / Previous if the member is not on this page."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )

    if not shown:
        embed.add_field(
            name="No human members found",
            value=(
                "Dank Shield could not see cached human members. "
                "Make sure the bot has Server Members Intent enabled and restart the bot."
            ),
            inline=False,
        )
    else:
        lines = []
        for idx, member in enumerate(shown, start=start + 1):
            lines.append(f"`{idx}.` {member.mention} — `{member.display_name}`")
        embed.add_field(name=f"Members {start + 1}-{start + len(shown)} of {total}", value="\n".join(lines)[:1024], inline=False)

    embed.set_footer(text=f"Page {page + 1}/{max_page + 1} • human members only")
    return embed


async def _apply_profile_member_pick(interaction: discord.Interaction, value: str) -> None:
    """Destination of the old ProfileMemberListSelect callback, unchanged."""
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)

    raw = str(value or "0")
    member = guild.get_member(int(raw)) if raw.isdigit() else None

    if not isinstance(member, discord.Member) or member.bot:
        return await _reply(interaction, "That human member is no longer available.", ok=False)

    from .public_profile_cards import send_privacy_aware_profile

    await send_privacy_aware_profile(interaction, member)


class ProfileMemberListSelect(DankPickerView):
    """House picker for choosing a member whose profile to view.

    Was a raw ``discord.ui.Select`` that silently truncated the list
    it was handed to 25 members. It now pages EVERY member passed in
    with chunk_choices (Prev/Next buttons; the legacy custom_id stays
    verbatim for the single-page case, and pages suffix ``:{page}``
    when there is more than one), so nobody is unreachable. Picking a member sends the
    same privacy-aware profile card the raw select sent, through
    :func:`_apply_profile_member_pick`. The raw select had no owner
    lock, so the picker is ``allow_anyone`` with no author binding.
    """

    def __init__(
        self,
        members: list[discord.Member],
        *,
        page: int = 0,
        guild: Optional[discord.Guild] = None,
    ) -> None:
        self._guild = guild
        self._all_members = [member for member in members if not getattr(member, "bot", False)]
        all_choices = [
            make_choice(
                _profile_member_label(member),
                str(member.id),
                description=_profile_member_description(member),
            )
            for member in self._all_members
        ]
        pages = chunk_choices(all_choices) or [[]]
        page = max(0, min(int(page), len(pages) - 1))
        self.page = page
        self.pages = len(pages)
        self._all_choices = all_choices

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            await _apply_profile_member_pick(interaction, value)

        async def on_home(interaction: discord.Interaction) -> None:
            if self._guild is None:
                return
            await interaction.response.edit_message(
                embed=_profile_member_page_embed(self._guild, page=self.page),
                view=ProfileMemberListView(self._guild, page=self.page),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        super().__init__(
            author_id=0,
            choices=pages[page],
            on_pick=on_pick,
            custom_id=(
                f"dank:profile:v1:member_list_select:{page}"
                if len(pages) > 1 else "dank:profile:v1:member_list_select"
            ),
            placeholder=(
                f"Pick a member from this page… • Page {page + 1}/{len(pages)}"
                if len(pages) > 1 else "Pick a member from this page…"
            ),
            title="View Member Profile",
            timeout=300,
            allow_anyone=True,
            include_cancel=False,
            on_home=on_home if guild is not None else None,
            on_cancel=on_home if guild is not None else None,
            home_label="Back",
        )
        if len(pages) > 1:
            self.add_item(_ProfileMemberListPageButton(delta=-1, disabled=page <= 0))
            self.add_item(_ProfileMemberListPageButton(delta=1, disabled=page >= len(pages) - 1))

    def _for_page(self, page: int) -> "ProfileMemberListSelect":
        return ProfileMemberListSelect(self._all_members, page=page, guild=self._guild)


class _ProfileMemberListPageButton(discord.ui.Button):
    """Prev/Next for the member picker; keeps the page embed in sync."""

    def __init__(self, *, delta: int, disabled: bool) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            emoji="⬅️" if delta < 0 else "➡️",
            style=discord.ButtonStyle.secondary,
            custom_id=(
                "dank:profile:v1:member_list_picker:prev" if delta < 0
                else "dank:profile:v1:member_list_picker:next"
            ),
            row=2,
            disabled=bool(disabled),
        )
        self.delta = int(delta)

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if not isinstance(view, ProfileMemberListSelect):
            return
        page = max(0, min(view.page + self.delta, view.pages - 1))
        if view._guild is not None:
            await interaction.response.edit_message(
                embed=_profile_member_page_embed(view._guild, page=page),
                view=view._for_page(page),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.edit_message(view=view._for_page(page))


class _ProfileMemberListOpenButton(discord.ui.Button):
    """Swaps the member list panel for the house member picker."""

    def __init__(self, *, disabled: bool = False) -> None:
        super().__init__(
            label="Pick a Member",
            emoji="👥",
            style=discord.ButtonStyle.primary,
            custom_id="dank:profile:v1:member_list_open",
            row=0,
            disabled=bool(disabled),
        )

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if not isinstance(view, ProfileMemberListView):
            return
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        await interaction.response.edit_message(
            embed=_profile_member_page_embed(guild, page=view.page, per_page=view.per_page),
            view=ProfileMemberListSelect(view.members, page=view.page, guild=guild),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ProfileMemberListView(discord.ui.View):
    def __init__(self, guild: discord.Guild, *, page: int = 0, per_page: int = 25) -> None:
        super().__init__(timeout=300)
        self.page = max(0, int(page or 0))
        self.per_page = int(per_page or 25)

        members = _profile_human_members(guild)
        self.members = members
        self.total = len(members)
        self.max_page = max(0, (self.total - 1) // self.per_page) if self.total else 0
        self.page = min(self.page, self.max_page)

        start = self.page * self.per_page
        shown = members[start:start + self.per_page]

        # The member select is a house picker view now; the panel
        # carries an opener button that swaps to it for this page.
        self.add_item(_ProfileMemberListOpenButton(disabled=not shown))

    async def _flip(self, interaction: discord.Interaction, delta: int) -> None:
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        next_page = max(0, min(self.page + int(delta), self.max_page))
        await interaction.response.edit_message(
            embed=_profile_member_page_embed(guild, page=next_page, per_page=self.per_page),
            view=ProfileMemberListView(guild, page=next_page, per_page=self.per_page),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Previous", emoji="⬅️", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:member_list_prev", row=1)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await self._flip(interaction, -1)

    @discord.ui.button(label="Next", emoji="➡️", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:member_list_next", row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await self._flip(interaction, 1)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:member_list_refresh", row=1)
    async def refresh_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        await interaction.response.edit_message(
            embed=_profile_member_page_embed(guild, page=self.page, per_page=self.per_page),
            view=ProfileMemberListView(guild, page=self.page, per_page=self.per_page),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ProfileMemberPickView(discord.ui.View):
    """Deprecated compatibility wrapper."""

    def __init__(self) -> None:
        super().__init__(timeout=180)


class ProfilePanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

        # Row 0 is the main workflow. Do not hide editing behind individual
        # category buttons; users expect a direct Edit Profile entrypoint.
        self.add_item(discord.ui.Button(label="Edit My Profile", emoji="✏️", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}edit", row=0))
        self.add_item(discord.ui.Button(label="View My Profile", emoji="👤", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}view", row=0))
        self.add_item(discord.ui.Button(label="Member Profile", emoji="👥", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}pick_member", row=0))
        self.add_item(discord.ui.Button(label="Learn Terms", emoji="📘", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}learn", row=0))

        # Direct section shortcuts stay available for fast users.
        self.add_item(discord.ui.Button(label="Edit Pronouns", emoji="🪪", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:pronouns", row=1))
        self.add_item(discord.ui.Button(label="Edit Identity", emoji="🌈", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:identity", row=1))
        self.add_item(discord.ui.Button(label="Edit Interests", emoji="🎮", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:interests", row=1))
        self.add_item(discord.ui.Button(label="Signature Setup", emoji="🔐", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}privacy", row=1))
        self.add_item(discord.ui.Button(label="My Birthday", emoji="🎂", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}birthday", row=1))
        self.add_item(discord.ui.Button(label="Tags & Cosmetics", emoji="🎭", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}cosmetics", row=2))
        self.add_item(discord.ui.Button(label="Community Pings", emoji="🌿", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}community_pings", row=2))

        self.add_item(discord.ui.Button(label="Suggest Interest", emoji="➕", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}missing_interest", row=2))
        self.add_item(discord.ui.Button(label="Missing Identity", emoji="✍️", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}missing", row=2))
        self.add_item(discord.ui.Button(label="Setup / Review", emoji="🪪", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}member_setup", row=3))
        self.add_item(discord.ui.Button(label="Clear Tags", emoji="🧹", style=discord.ButtonStyle.danger, custom_id=f"{PROFILE_PREFIX}clear", row=3))
        self.add_item(discord.ui.Button(label="Edit Games", emoji="🕹️", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:games", row=4))
        self.add_item(discord.ui.Button(label="Schedule/Region", emoji="🕒", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:schedule_region", row=4))
        self.add_item(discord.ui.Button(label="Edit Vibe", emoji="🌿", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:vibe", row=4))
        self.add_item(discord.ui.Button(label="Name Color", emoji="🎨", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}open:colors", row=4))


def _profile_edit_embed(member: discord.Member) -> discord.Embed:
    embed = discord.Embed(
        title="✏️ Edit Your Profile",
        description=(
            "Choose what you want to update. Changes apply immediately, and every section is optional. "
            "Profile labels/cosmetics never grant protected access. **Community & Pings** is separate and may control "
            "opt-in community behavior such as Stoner identity and sesh notifications."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Current pronouns", value=_profile_role_lines(member, DEFAULT_PRONOUN_ROLE_NAMES), inline=False)
    embed.add_field(name="Current identity", value=_profile_role_lines(member, DEFAULT_IDENTITY_ROLE_NAMES), inline=False)

    try:
        interest_names = DEFAULT_INTEREST_ROLE_NAMES
    except NameError:
        interest_names = tuple()

    if interest_names:
        embed.add_field(name="Current interests", value=_profile_role_lines(member, interest_names), inline=False)

    embed.add_field(
        name="How editing works",
        value=(
            "Use **Edit Pronouns**, **Edit Identity**, or **Edit Interests** for profile labels, "
            "**Edit Games**, **Schedule/Region**, **Edit Vibe**, and **Name Color** for the rest. "
            "Use **Community Pings** for Stoner/sesh choices, and **Clear Tags** only for optional profile labels."
        ),
        inline=False,
    )
    embed.set_footer(text="Dank Shield profile editor")
    return embed


class ProfileEditView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.add_item(discord.ui.Button(label="Edit Pronouns", emoji="🪪", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:pronouns", row=0))
        self.add_item(discord.ui.Button(label="Edit Identity", emoji="🌈", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:identity", row=0))
        self.add_item(discord.ui.Button(label="Edit Interests", emoji="🎮", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:interests", row=0))
        self.add_item(discord.ui.Button(label="View My Profile", emoji="👤", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}view", row=1))
        self.add_item(discord.ui.Button(label="Learn Terms", emoji="📘", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}learn", row=1))
        self.add_item(discord.ui.Button(label="Clear Tags", emoji="🧹", style=discord.ButtonStyle.danger, custom_id=f"{PROFILE_PREFIX}clear", row=1))
        self.add_item(discord.ui.Button(label="Signature Setup", emoji="🔐", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}privacy", row=1))
        self.add_item(discord.ui.Button(label="Missing Identity", emoji="✍️", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}missing", row=2))
        self.add_item(discord.ui.Button(label="Suggest Interest", emoji="➕", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}missing_interest", row=2))
        self.add_item(discord.ui.Button(label="Community Pings", emoji="🌿", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}community_pings", row=2))
        self.add_item(discord.ui.Button(label="Edit Games", emoji="🕹️", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:games", row=3))
        self.add_item(discord.ui.Button(label="Schedule/Region", emoji="🕒", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:schedule_region", row=3))
        self.add_item(discord.ui.Button(label="Edit Vibe", emoji="🌿", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:vibe", row=3))
        self.add_item(discord.ui.Button(label="Name Color", emoji="🎨", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}open:colors", row=3))


# ---------------------------------------------------------------------------
# Refreshed member-facing profile UI (layout cards).
#
# ProfilePanelView / ProfileEditView above stay defined, registered and routed
# so panels already posted in servers keep working. Every button below reuses
# an existing PROFILE_PREFIX action, so _handle_profile_interaction stays the
# single owner of behavior. The only new action is ``suggest``.
# ---------------------------------------------------------------------------

PROFILE_PANEL_HEADING = "Make your profile"
PROFILE_PANEL_BLURB = (
    "Let people know who you are and what you're into. "
    "Everything is optional, and you can change it anytime."
)
PROFILE_SETUP_REVIEW_TIMEOUT_SECONDS = 1.5


def _profile_panel_chip_labels() -> list[str]:
    return [label for _emoji, label, _names, _desc in PROFILE_CATEGORIES.values()] + ["Pings", "Tags"]


def _profile_panel_section_select() -> DankPersistentSelect:
    """The panel's own role selection area.

    The posted panel is the role selector, so the selection area lives
    on the panel itself — not two ephemeral menus deep behind the
    editor. This is the framework's persistent select: it carries no
    callback of its own and is resolved by the canonical profile
    interaction listener under the stable ``jump`` custom_id, exactly
    like Embed Studio's persistent role dropdown. Picking a section
    opens the same category picker the editor's Change/Add buttons
    open (the ``open:`` flow), so there is one apply path either way.
    """
    options = [
        discord.SelectOption(
            label=label,
            value=key,
            emoji=emoji,
            description=cards.clip(desc, 100),
        )
        for key, (emoji, label, _names, desc) in PROFILE_CATEGORIES.items()
    ]
    options.append(
        discord.SelectOption(
            label="Community & Pings",
            value="community_pings",
            emoji="🌿",
            description="Opt-in community and notification roles, like Stoner and sesh pings.",
        )
    )
    options.append(
        discord.SelectOption(
            label="Tags & Cosmetics",
            value="cosmetics",
            emoji="🎭",
            description="Extra profile tags and member-made cosmetic roles.",
        )
    )
    return DankPersistentSelect(
        custom_id=f"{PROFILE_PREFIX}jump",
        placeholder="Pick a role section to edit…",
        options=options,
        min_values=1,
        max_values=1,
    )


class ProfilePanelLayout(discord.ui.LayoutView):
    """Public, persistent Member Setup & Profile panel."""

    def __init__(self, *, notice: str = "") -> None:
        super().__init__(timeout=None)
        items: list[discord.ui.Item] = [
            cards.heading(PROFILE_PANEL_HEADING, PROFILE_PANEL_BLURB),
            cards.chips(_profile_panel_chip_labels()),
        ]
        if notice:
            items += [cards.divider(), cards.note(notice)]
        items += [
            cards.divider(),
            cards.row(_profile_panel_section_select()),
            cards.row(
                cards.button("Set up my profile", f"{PROFILE_PREFIX}edit", style="success", emoji="✏️"),
            ),
            cards.row(
                cards.button("View a profile", f"{PROFILE_PREFIX}pick_member"),
                cards.button("What do these mean?", f"{PROFILE_PREFIX}learn"),
            ),
            cards.line_with_action(
                "-# Don't see yours listed?",
                cards.button("Suggest one", f"{PROFILE_PREFIX}suggest"),
            ),
        ]
        self.add_item(cards.card(*items))


def _profile_section_summary(member: discord.Member, names: tuple[str, ...]) -> tuple[str, bool]:
    labels = [_short_role_label(role.name) for role in _member_profile_roles(member, names)]
    return cards.summarize(labels), bool(labels)


class ProfileEditorLayout(discord.ui.LayoutView):
    """Private profile editor: every section shows its value with the action beside it."""

    def __init__(self, member: discord.Member, *, setup_review: str = "", notice: str = "") -> None:
        super().__init__(timeout=300)
        items: list[discord.ui.Item] = [
            cards.heading("Your profile", "Tap **Change** on anything you want to update."),
        ]
        if notice:
            # What just changed, shown by the refreshed editor that replaced
            # the picker / previous editor after a pick or a clear. The
            # notice takes the divider's slot below the heading: the editor
            # already sits at Discord's 40-component ceiling when a setup
            # review is also shown, so it cannot cost an extra component.
            items.append(cards.text(notice))
        if setup_review:
            items.append(
                cards.line_with_action(
                    setup_review,
                    cards.button("Review", f"{PROFILE_PREFIX}member_setup", style="primary"),
                )
            )
        if not notice:
            items.append(cards.divider())

        for key, (_emoji, label, names, _desc) in PROFILE_CATEGORIES.items():
            value, has_value = _profile_section_summary(member, names)
            items.append(
                cards.setting_row(
                    label,
                    value,
                    cards.button(
                        "Change" if has_value else "Add",
                        f"{PROFILE_PREFIX}open:{key}",
                        style="secondary" if has_value else "success",
                    ),
                )
            )
        items.append(
            cards.setting_row(
                "Pings",
                "Choose what you get pinged for",
                cards.button("Open", f"{PROFILE_PREFIX}community_pings"),
            )
        )
        items.append(
            cards.setting_row(
                "Tags & cosmetics",
                "Extra tags and name colors",
                cards.button("Open", f"{PROFILE_PREFIX}cosmetics"),
            )
        )
        items.append(cards.divider())

        footer = [
            cards.button("Preview my card", f"{PROFILE_PREFIX}view"),
            cards.button("Card settings", f"{PROFILE_PREFIX}privacy"),
        ]
        if not setup_review:
            # Custom IDs must be unique within one message.
            footer.append(cards.button("Server setup", f"{PROFILE_PREFIX}member_setup"))
        items.append(cards.row(*footer))
        items.append(
            cards.line_with_action(
                "-# Want a fresh start? This removes your pronoun, identity and interest picks.",
                cards.button("Clear all", f"{PROFILE_PREFIX}clear", style="danger"),
            )
        )
        self.add_item(cards.card(*items))


class ProfileSuggestLayout(discord.ui.LayoutView):
    """Pick what kind of missing option to suggest; reuses the existing request modals."""

    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.add_item(
            cards.card(
                cards.heading("Suggest something", "Staff review every suggestion before anything is added."),
                cards.row(
                    cards.button("An identity", f"{PROFILE_PREFIX}missing"),
                    cards.button("An interest", f"{PROFILE_PREFIX}missing_interest"),
                ),
            )
        )


async def _profile_setup_review_notice(member: discord.Member) -> str:
    """Return a one-line notice when this member has a pending Member Setup review."""

    try:
        from stoney_verify.action_center_service import _read_member_setup

        item = await asyncio.wait_for(
            _read_member_setup(member),
            timeout=PROFILE_SETUP_REVIEW_TIMEOUT_SECONDS,
        )
    except Exception:
        return ""
    if item is None:
        return ""
    if str(getattr(item, "severity", "")) == "required":
        return "The server changed its setup and needs you to review a few choices."
    return "The server added new options. Take a look?"


def register_profile_panel_runtime(bot: Any) -> bool:
    """Register the public Profile Panel as persistent across bot restarts.

    The views must NOT be constructed here: this registrar runs at import
    time with no running event loop, and a discord.py view built outside
    a loop gets no stopped-future, so ViewStore silently discards every
    press (the 2026-11-23 share-hub panel timeout). Construction is
    deferred to a one-shot on_ready listener, which runs inside the bot's
    loop; the registered flag is set only on a successful add_view, so a
    failed registration is retried on the next on_ready refire
    (reconnect). Returns True when the views are registered or the
    deferred registration is scheduled.
    """

    global _PROFILE_PANEL_VIEW_REGISTERED
    global _PROFILE_PANEL_VIEW_READY_LISTENER_REGISTERED
    if _PROFILE_PANEL_VIEW_REGISTERED:
        return True
    if _PROFILE_PANEL_VIEW_READY_LISTENER_REGISTERED:
        return True

    async def _register_profile_panel_views_on_ready() -> None:
        global _PROFILE_PANEL_VIEW_REGISTERED
        if _PROFILE_PANEL_VIEW_REGISTERED:
            return
        try:
            add_view = getattr(bot, "add_view", None)
            if not callable(add_view):
                raise RuntimeError("Discord client has no callable add_view")
            # Legacy panels already posted in servers, then the refreshed layout.
            add_view(ProfilePanelView())
            add_view(ProfilePanelLayout())
            _PROFILE_PANEL_VIEW_REGISTERED = True
            print("✅ profile_panel: persistent ProfilePanelView registered")
        except Exception as exc:
            # Flag stays unset: the listener remains attached and the
            # next on_ready refire retries the registration.
            try:
                print(f"⚠️ profile_panel: persistent view registration failed: {type(exc).__name__}: {exc}")
            except Exception:
                pass

    try:
        add_listener = getattr(bot, "add_listener", None)
        if not callable(add_listener):
            raise RuntimeError("Discord client has no callable add_listener")
        add_listener(_register_profile_panel_views_on_ready, "on_ready")
        _PROFILE_PANEL_VIEW_READY_LISTENER_REGISTERED = True
        return True
    except Exception as exc:
        try:
            print(f"⚠️ profile_panel: persistent view registration failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass

    return False


def install_profile_interaction_runtime(bot: Any, *, strict: bool = False) -> bool:
    """Install the mandatory Profile/Role component owner.

    Several public Profile and Role surfaces intentionally use semantic raw
    buttons whose business handling lives in the one canonical on_interaction
    listener below. Those controls must never be exposed while that listener is
    absent. The persistent ProfilePanelView and the listener therefore form one
    runtime contract and production startup may require it strictly.
    """
    global _LISTENER_ATTACHED
    global _PROFILE_INTERACTION_RUNTIME_ERROR

    errors: list[str] = []

    persistent_ready = register_profile_panel_runtime(bot)
    if not persistent_ready:
        errors.append("persistent ProfilePanelView registration failed")

    if not _LISTENER_ATTACHED:
        try:
            add_listener = getattr(bot, "add_listener", None)
            if not callable(add_listener):
                raise RuntimeError("Discord client has no callable add_listener")
            add_listener(_interaction_listener, "on_interaction")
            _LISTENER_ATTACHED = True
        except Exception as exc:
            errors.append(f"interaction listener: {type(exc).__name__}: {exc}")

    ready = bool(persistent_ready and _LISTENER_ATTACHED)
    _PROFILE_INTERACTION_RUNTIME_ERROR = " | ".join(errors)

    if ready:
        print(
            "✅ profile_interaction runtime ready "
            "persistent_view=True listener=True"
        )
        return True

    message = (
        "Profile/Role component runtime is incomplete "
        f"persistent_view={persistent_ready} listener={_LISTENER_ATTACHED}"
    )
    if _PROFILE_INTERACTION_RUNTIME_ERROR:
        message += f": {_PROFILE_INTERACTION_RUNTIME_ERROR}"
    print(f"❌ profile_interaction runtime unavailable: {message}")
    if strict:
        raise RuntimeError(message)
    return False


def profile_interaction_runtime_status() -> dict[str, Any]:
    return {
        "persistent_view_registered": bool(_PROFILE_PANEL_VIEW_REGISTERED),
        "listener_registered": bool(_LISTENER_ATTACHED),
        "ready": bool(_PROFILE_PANEL_VIEW_REGISTERED and _LISTENER_ATTACHED),
        "error": str(_PROFILE_INTERACTION_RUNTIME_ERROR or ""),
    }


class ProfileCategorySelectView(DankMultiPickerView):
    """House multi-picker for one self-role profile category.

    Class C fit: this is a member-facing picker in the Profile Panel
    flow — any member may press it (``allow_anyone``), and the member
    whose roles change is always the presser, validated inside the
    canonical handler. The raw view's select had NO callback of its
    own: presses are applied by ``_handle_profile_interaction`` (the
    ``select:`` branch), which is also the stale-press recovery path
    for a press whose temporary view was lost. This picker's
    ``on_pick`` therefore deliberately does not duplicate that apply —
    the listener owns it exactly as before, so a live press and a
    recovered press can never double-apply roles.

    The legacy custom_id ``dank:profile:v1:select:{category_key}`` is
    load-bearing and kept verbatim for page 0 / the single-page case;
    extra pages suffix ``:p{page}``, which the handler parses back out
    (its ``select:`` prefix match still fires) and scopes the
    add/remove diff to that page's roles. The old silent ``[:25]``
    truncation is gone: every role in the category stays reachable
    through chunk_choices paging.
    """

    def __init__(self, guild: discord.Guild, member: discord.Member, category_key: str, *, page: int = 0) -> None:
        self._guild = guild
        self._member = member
        self.category_key = str(category_key)
        self.member_id = int(member.id)
        roles = _category_roles(guild, category_key)
        all_choices = [
            make_choice(_short_role_label(role.name), str(role.id), default=role in member.roles)
            for role in roles
        ]
        pages = chunk_choices(all_choices, size=_category_page_size(category_key)) or [[]]
        page = max(0, min(int(page), len(pages) - 1))
        self.page = page
        self.pages = len(pages)
        self._all_choices = all_choices
        legacy_id = f"{PROFILE_PREFIX}select:{category_key}"
        single_pick = PROFILE_CATEGORY_MODES.get(str(category_key).lower()) == "single"

        async def on_pick(interaction: discord.Interaction, values: list[str]) -> None:
            # Applied by _handle_profile_interaction's ``select:``
            # branch (see the class docstring); nothing to duplicate.
            return None

        super().__init__(
            author_id=self.member_id,
            choices=pages[page],
            on_pick=on_pick,
            custom_id=legacy_id if page == 0 or len(pages) == 1 else f"{legacy_id}:p{page}",
            placeholder=f"{_category_page_label(category_key, page)} — pick your choices…",
            title="Profile Roles",
            timeout=300,
            allow_anyone=True,
            include_cancel=False,
            min_values=0,
            max_values=1 if single_pick else max(1, len(pages[page])),
        )
        if len(pages) > 1:
            self.add_item(_ProfileCategoryPageButton(category_key=self.category_key, delta=-1, disabled=page <= 0))
            self.add_item(_ProfileCategoryPageButton(category_key=self.category_key, delta=1, disabled=page >= len(pages) - 1))

    def _for_page(self, page: int) -> "ProfileCategorySelectView":
        return ProfileCategorySelectView(self._guild, self._member, self.category_key, page=page)


class _ProfileCategoryPageButton(discord.ui.Button):
    """Prev/Next for the profile category picker's own pages."""

    def __init__(self, *, category_key: str, delta: int, disabled: bool) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            emoji="⬅️" if delta < 0 else "➡️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"{PROFILE_PREFIX}select_page:{category_key}:{'prev' if delta < 0 else 'next'}",
            row=1,
            disabled=bool(disabled),
        )
        self.delta = int(delta)

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if isinstance(view, ProfileCategoryPickerLayout):
            page = max(0, min(view.page + self.delta, view.pages - 1))
            await interaction.response.edit_message(view=view._for_page(page))
            return
        if not isinstance(view, ProfileCategorySelectView):
            return
        page = max(0, min(view.page + self.delta, view.pages - 1))
        await interaction.response.edit_message(view=view._for_page(page))


class ProfileCategoryPickerLayout(discord.ui.LayoutView):
    """Components-v2 shell for one profile category picker.

    The category picker used to be a classic embed + ``ProfileCategorySelectView``
    ephemeral. That made it a dead end for the refresh flow: a classic
    message cannot become the components-v2 :class:`ProfileEditorLayout`,
    so after a pick the member was left looking at stale surfaces. This
    layout hosts the *same* house picker — same legacy select custom_id,
    same choices, same page buttons — inside a v2 card, so once
    ``_handle_profile_interaction`` applies a pick it can replace this
    message with the refreshed editor in place.

    The picker's own items are transferred out of a throwaway
    :class:`ProfileCategorySelectView`; the select keeps pointing at that
    instance as its logical owner (its ``on_pick`` stays a deliberate
    no-op — the canonical listener applies picks, exactly as before).
    """

    def __init__(self, guild: discord.Guild, member: discord.Member, category_key: str, *, page: int = 0) -> None:
        super().__init__(timeout=300)
        self._guild = guild
        self._member = member
        self.category_key = str(category_key)
        self.member_id = int(member.id)
        picker = ProfileCategorySelectView(guild, member, category_key, page=page)
        self.picker = picker
        self.page = picker.page
        self.pages = picker.pages

        emoji, label, _names, desc = PROFILE_CATEGORIES.get(
            self.category_key,
            ("🎭", "Profile Roles", (), ""),
        )
        selects: list[discord.ui.Item] = []
        buttons: list[discord.ui.Item] = []
        for child in list(picker.children):
            picker.remove_item(child)
            if isinstance(child, discord.ui.Select):
                selects.append(child)
            else:
                buttons.append(child)

        items: list[discord.ui.Item] = [
            cards.heading(f"{emoji} {label}", desc),
            cards.divider(),
        ]
        items.extend(cards.row(select) for select in selects)
        if buttons:
            items.append(cards.row(*buttons))
        self.add_item(cards.card(*items))

    def _for_page(self, page: int) -> "ProfileCategoryPickerLayout":
        return ProfileCategoryPickerLayout(self._guild, self._member, self.category_key, page=page)


class MissingIdentityModal(discord.ui.Modal, title="Missing Identity?"):
    label = discord.ui.TextInput(
        label="Identity missing from the list",
        placeholder="Example: genderqueer, demigirl, Two-Spirit, questioning, etc.",
        min_length=2,
        max_length=80,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        clean = str(self.label.value or "").replace("@everyone", "everyone").replace("@here", "here").strip()
        clean = " ".join(clean.split())[:80]
        if not clean:
            return await _reply(interaction, "Missing identity label was empty.", ok=False)

        await _ack_profile_action(interaction)
        channel = await _staff_review_channel(guild)
        if not isinstance(channel, discord.TextChannel):
            return await _reply(
                interaction,
                "No staff/modlog channel found for Missing Identity requests. Set a modlog channel first.",
                ok=False,
            )

        embed = discord.Embed(
            title="🪪 Missing Identity Request",
            description="A member says their identity is missing from the profile list. Staff review is required.",
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Member", value=f"{member.mention}\n`{member}` (`{member.id}`)", inline=False)
        embed.add_field(name="Requested label", value=f"`{clean}`", inline=False)
        embed.add_field(
            name="Important",
            value="This request does not create or assign a role automatically. Approve manually only if appropriate for this server.",
            inline=False,
        )
        embed.set_footer(text="Dank Shield profile builder")

        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            await _reply(interaction, f"Missing Identity request sent to staff: `{clean}`", ok=True)
        except Exception as exc:
            await _reply(interaction, f"Could not send Missing Identity request: {type(exc).__name__}.", ok=False)


async def _staff_review_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    try:
        from stoney_verify.guild_config import get_guild_config
        from stoney_verify.commands_ext import public_modlog_group as modlog

        cfg = await get_guild_config(int(guild.id), refresh=True)
        channel = modlog._modlog_channel(guild, cfg)
        if isinstance(channel, discord.TextChannel):
            return channel
    except Exception:
        pass

    for name in ("mod-log", "modlog", "staff-log", "staff", "support"):
        for channel in list(getattr(guild, "text_channels", []) or []):
            raw = str(getattr(channel, "name", "") or "").lower().replace("_", "-").replace(" ", "-")
            if name in raw and isinstance(channel, discord.TextChannel):
                return channel
    return None


BANNED_INTEREST_WORDS: set[str] = {
    "admin", "mod", "moderator", "staff", "owner", "manager",
    "everyone", "here", "discord", "nitro",
}


def _clean_missing_interest(value: Any) -> tuple[str, str | None]:
    raw = str(value or "").strip().lower()
    raw = raw.replace("@everyone", "everyone").replace("@here", "here")
    raw = " ".join(raw.split())
    raw = re.sub(r"[^a-z0-9 #+&/.-]", "", raw).strip(" .-/")
    raw = raw[:32]

    if len(raw) < 2:
        return "", "Interest is too short."
    if "http://" in raw or "https://" in raw or "discord.gg" in raw:
        return "", "Links are not allowed."
    if any(word in raw.split() for word in BANNED_INTEREST_WORDS):
        return "", "That interest name is reserved."
    return raw, None


class MissingInterestModal(discord.ui.Modal, title="Suggest Missing Interest"):
    interest = discord.ui.TextInput(
        label="Interest missing from the list",
        placeholder="Example: cars, art, cooking, sports",
        min_length=2,
        max_length=32,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        clean, error = _clean_missing_interest(str(self.interest.value or ""))
        if error:
            return await _reply(interaction, error, ok=False)

        channel = await _staff_review_channel(guild)
        if not isinstance(channel, discord.TextChannel):
            return await _reply(interaction, "No staff/modlog channel found for missing interest requests.", ok=False)

        embed = discord.Embed(
            title="🎮 Missing Interest Request",
            description=(
                "A member says this interest is missing from the profile list.\n\n"
                "This does not create a role automatically."
            ),
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Member", value=f"{member.mention}\n`{member}` (`{member.id}`)", inline=False)
        embed.add_field(name="Requested interest", value=f"`{clean}`", inline=False)
        embed.add_field(
            name="Safe staff action",
            value=(
                "Approve manually only if appropriate. "
                "Recommended role name if approved: "
                f"`Interest: {clean}`"
            ),
            inline=False,
        )
        embed.set_footer(text="Dank Shield profile builder • staff-reviewed request")

        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await _reply(interaction, f"Missing interest request sent to staff: `{clean}`", ok=True)


class ProfileCosmeticRoleManagerView(discord.ui.View):
    def __init__(self, *, author_id: int) -> None:
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        self.add_item(BackToRoleCenterButton(row=2))
        self.add_item(CloseRolePanelButton(row=2))

    @discord.ui.button(label="Browse / Add Profile Tags", emoji="🧩", style=discord.ButtonStyle.primary, custom_id="dank:profile:v1:builder:cosmetics_add_browser", row=0)
    async def browse_add_roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_profile_role_add_picker(interaction, page=0)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await _reply(interaction, "Only the staff member who opened this manager can use it.", ok=False)
            return False
        return True

    async def _add_role(self, interaction: discord.Interaction, role: discord.Role) -> None:
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        role_ids, config = await _profile_cosmetic_role_ids(guild)
        blocker = _profile_cosmetic_role_blocker(guild, role, config)
        if blocker:
            return await _reply(interaction, blocker, ok=False)

        if int(role.id) in role_ids:
            return await _reply(interaction, f"{role.mention} is already a profile tag/cosmetic.", ok=True)

        if len(role_ids) >= PROFILE_COSMETIC_MAX_ROLES:
            return await _reply(interaction, f"Role/cosmetic limit reached ({PROFILE_COSMETIC_MAX_ROLES}). Remove one first.", ok=False)

        role_ids.append(int(role.id))
        await _save_profile_cosmetic_role_ids(guild, role_ids)
        await _reply(interaction, f"Added {role.mention} as a profile tag/cosmetic.", ok=True)

    @discord.ui.button(label="Remove Tag", emoji="➖", style=discord.ButtonStyle.danger, custom_id="dank:profile:v1:builder:cosmetics_remove", row=1)
    async def remove_role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)

        roles = await _profile_configured_cosmetic_roles(guild, validate=False)
        if not roles:
            return await _reply(interaction, "No profile tags/cosmetics are configured yet.", ok=True)

        choices = [
            DankChoice(
                label=str(role.name or "Role / Cosmetic")[:100],
                value=str(int(role.id)),
                description="Remove from Profile Tags & Cosmetics",
                emoji="➖",
            )
            for role in roles[:PROFILE_COSMETIC_MAX_ROLES]
        ]

        await interaction.response.send_message(
            embed=discord.Embed(
                title="➖ Remove Profile Tags",
                description="Choose one or more roles to remove from the Profile Builder roles/cosmetics allowlist.",
                color=discord.Color.red(),
                timestamp=discord.utils.utcnow(),
            ),
            view=DankMultiPickerView(
                author_id=self.author_id,
                choices=choices,
                on_pick=_handle_profile_cosmetics_remove_pick,
                custom_id=f"{PROFILE_PREFIX}cosmetics_remove_select",
                placeholder="Choose roles / cosmetics to remove…",
                min_values=1,
                max_values=len(choices),
                allow_anyone=False,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Remove Creation", emoji="🛡️", style=discord.ButtonStyle.danger, custom_id="dank:profile:v1:builder:member_cosmetics_takedown", row=1)
    async def takedown_member_creation(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from .public_member_cosmetics import open_member_cosmetic_takedown

        await open_member_cosmetic_takedown(interaction)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="dank:profile:v1:builder:cosmetics_refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        guild = interaction.guild
        if guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        if not interaction.response.is_done():
            await interaction.response.defer()
        await interaction.edit_original_response(
            embed=await _profile_cosmetic_manager_embed(guild),
            view=ProfileCosmeticRoleManagerView(author_id=self.author_id),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ProfileBuilderView(discord.ui.View):
    def __init__(self, *, author_id: int, ready: bool, fixable: bool, title: str) -> None:
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        self.title_text = str(title or "Profile Panel")[:80]

        if ready:
            self.add_item(discord.ui.Button(label="Create / Repair", emoji="🌿", style=discord.ButtonStyle.success, custom_id=f"{PROFILE_PREFIX}builder:post", row=0))
            self.add_item(discord.ui.Button(label="Preview Panel", emoji="👀", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}builder:preview", row=0))
        elif fixable:
            self.add_item(discord.ui.Button(label="Fix Channel Permissions", emoji="🛠️", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}builder:fix", row=0))

        self.add_item(discord.ui.Button(label="Tags & Cosmetics", emoji="🎭", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}builder:cosmetics", row=1))
        self.add_item(discord.ui.Button(label="Community Pings", emoji="🌿", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}builder:community_pings", row=1))
        self.add_item(discord.ui.Button(label="Birthday Setup", emoji="🎂", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}builder:birthday", row=1))
        self.add_item(discord.ui.Button(label="Health", emoji="🩺", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}builder:health", row=1))
        self.add_item(discord.ui.Button(label="Member Setup Manager", emoji="🧭", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}builder:member_setup", row=2))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await _reply(interaction, "Only the staff member who opened this builder can use it.", ok=False)
            return False
        return True


async def _create_profile_roles(interaction: discord.Interaction, guild: discord.Guild) -> tuple[list[discord.Role], list[str], list[str]]:
    roles: list[discord.Role] = []
    created: list[str] = []
    reused: list[str] = []

    for name in _all_profile_role_names():
        before = _find_role_by_name(guild, name)
        role = await _ensure_role(
            guild,
            name,
            reason=f"Dank Shield profile builder setup by {interaction.user} ({interaction.user.id})",
            **_profile_role_create_attrs(name),
        )
        ok, why = _can_manage(role, guild)
        if not ok:
            raise RuntimeError(why)
        roles.append(role)
        (reused if before else created).append(role.name)

    return roles, created, reused


async def _post_profile_builder(
    interaction: discord.Interaction,
    *,
    title: str = "Profile Panel",
    replace_message: bool = False,
) -> None:
    if not await _require_setup_permission(interaction):
        return

    guild = interaction.guild
    channel = interaction.channel

    if guild is None or not isinstance(channel, discord.TextChannel):
        return await _reply(interaction, "Run this inside the text channel where the profile panel should be posted.", ok=False)

    ready, fixable, manual = _profile_builder_status(guild, channel)

    embed = discord.Embed(
        title="🌿 Profile Builder",
        description=(
            "**Nothing has been created or posted yet.**\n\n"
            "This builder uses the current channel as the panel target. "
            "When ready, press **Create / Repair**."
        ),
        color=discord.Color.green() if ready else discord.Color.gold(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Panel target", value=channel.mention, inline=False)
    embed.add_field(name="Default profile sections", value="🪪 Pronouns\n🌈 Identity\n🎮 Interests\n🕹️ Games\n🕒 Schedule & Region\n🌿 Vibe\n🎨 Colors\n🎭 Profile Tags & Cosmetics\n🌿 Community & Pings\n✍️ Missing Identity request\n➕ Missing Interest request", inline=False)
    embed.add_field(name="Status", value="✅ Ready" if ready else "⚠️ Not ready", inline=False)
    embed.add_field(name="Panel lifetime", value=public_panel_lifecycle_text("Profile Builder result panel", "Private builder actions"), inline=False)

    if fixable:
        embed.add_field(name="Bot can fix now", value="\n".join(f"• {x}" for x in fixable), inline=False)
    if manual:
        embed.add_field(name="Needs manual fix", value="\n".join(f"• {x}" for x in manual), inline=False)

    view = ProfileBuilderView(
        author_id=int(interaction.user.id),
        ready=ready,
        fixable=bool(fixable),
        title=title,
    )
    if replace_message and interaction.message is not None:
        if interaction.response.is_done():
            await interaction.edit_original_response(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.edit_message(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _handle_builder_action(interaction: discord.Interaction, action: str) -> bool:
    guild = interaction.guild
    channel = interaction.channel

    if guild is None or not isinstance(channel, discord.TextChannel):
        await _reply(interaction, "Run builder actions inside the panel target channel.", ok=False)
        return True

    ready, fixable, manual = _profile_builder_status(guild, channel)

    if action == "cosmetics":
        await _ack_profile_action(interaction)
        await interaction.followup.send(
            embed=await _profile_cosmetic_manager_embed(guild),
            view=ProfileCosmeticRoleManagerView(author_id=int(interaction.user.id)),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if action == "birthday":
        from .public_birthdays import open_staff_birthday
        await open_staff_birthday(interaction)
        return True

    if action == "community_pings":
        from .public_toke import open_community_ping_setup
        await open_community_ping_setup(interaction)
        return True

    if action == "member_setup":
        from .public_member_setup import open_member_setup_admin
        await open_member_setup_admin(interaction)
        return True

    if action == "health":
        lines: list[str] = []
        if ready:
            lines.append("Ready.")
        if fixable:
            lines.append("Fixable: " + ", ".join(fixable))
        if manual:
            lines.append("Manual: " + " | ".join(manual))
        lines.append(public_panel_lifecycle_text("Profile Panel", "Private profile menus/dropdowns/builders"))
        await _reply(interaction, "\n".join(lines) if lines else "No status found.", ok=ready)
        return True

    if action == "fix":
        await _ack_profile_action(interaction)
        if not fixable:
            await _reply(interaction, "No fixable channel permissions are missing right now.", ok=True)
            return True

        me = guild.me
        if not isinstance(me, discord.Member):
            await _reply(interaction, "Dank Shield bot member could not be resolved.", ok=False)
            return True

        try:
            await channel.set_permissions(
                me,
                view_channel=True,
                send_messages=True,
                embed_links=True,
                reason=f"Dank Shield profile builder permission repair by {interaction.user} ({interaction.user.id})",
            )
            await _reply(interaction, "Fixed channel permissions. Run `/dank profile builder` again.", ok=True)
        except Exception as exc:
            await _reply(interaction, f"Could not fix channel permissions: {type(exc).__name__}.", ok=False)
        return True

    if action == "preview":
        await interaction.response.send_message(
            view=ProfilePanelLayout(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if action == "post":
        if not ready:
            await _reply(interaction, "Builder is not ready. Use Health to see the exact blocker.", ok=False)
            return True

        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
        except Exception:
            pass

        try:
            _roles, created, reused = await _create_profile_roles(interaction, guild)
            sent = await channel.send(
                view=ProfilePanelLayout(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            try:
                from stoney_verify.member_setup_service import configure_guild_setup
                await configure_guild_setup(
                    guild.id,
                    setup_channel_id=channel.id,
                    panel_message_id=sent.id,
                    actor_id=interaction.user.id,
                )
            except Exception as state_exc:
                try:
                    await sent.delete()
                except Exception:
                    pass
                raise RuntimeError(
                    f"Panel posted but durable Member Setup ownership could not be saved: {type(state_exc).__name__}"
                ) from state_exc
            await interaction.followup.send(
                f"✅ Member Setup & Profile panel posted in {channel.mention}. Roles created: {len(created)}. Reused: {len(reused)}.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            await interaction.followup.send(
                f"❌ Could not create/post profile panel: `{type(exc).__name__}: {str(exc)[:250]}`",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return True

    return False


def _profile_custom_id(interaction: discord.Interaction) -> str:
    try:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        return str(data.get("custom_id") or "")
    except Exception:
        return ""


def _is_profile_interaction(custom_id: str) -> bool:
    return custom_id.startswith(PROFILE_PREFIX) or custom_id.startswith(SELF_ROLE_PREFIX)


async def _acquire_profile_gate(interaction: discord.Interaction, custom_id: str) -> Optional[tuple[int, int]]:
    if not _is_profile_interaction(custom_id):
        return None

    guild_id = int(interaction.guild.id) if interaction.guild else 0
    user_id = int(interaction.user.id)
    key = (guild_id, user_id)
    now = monotonic()

    if len(_PROFILE_LAST_CLICK) > 5000:
        stale = [k for k, ts in _PROFILE_LAST_CLICK.items() if now - ts > 120]
        for stale_key in stale[:1000]:
            _PROFILE_LAST_CLICK.pop(stale_key, None)
            lock = _PROFILE_LOCKS.get(stale_key)
            if lock is not None and not lock.locked():
                _PROFILE_LOCKS.pop(stale_key, None)

    lock = _PROFILE_LOCKS.setdefault(key, asyncio.Lock())

    if lock.locked():
        await _reply(interaction, "Already updating your profile. Wait a second.", ok=False)
        return None

    last = _PROFILE_LAST_CLICK.get(key, 0.0)
    if now - last < _PROFILE_COOLDOWN_SECONDS:
        await _reply(interaction, "One profile action at a time. Try again in a second.", ok=False)
        return None

    _PROFILE_LAST_CLICK[key] = now
    await lock.acquire()
    return key


def _release_profile_gate(key: Optional[tuple[int, int]]) -> None:
    if key is None:
        return
    lock = _PROFILE_LOCKS.get(key)
    if lock is not None and lock.locked():
        lock.release()


async def _open_profile_category_picker(
    interaction: discord.Interaction,
    guild: discord.Guild,
    member: discord.Member,
    category: str,
) -> None:
    # The picker is a components-v2 ephemeral so a pick can replace
    # this very message with the refreshed profile editor (see
    # ProfileCategoryPickerLayout); the classic embed picker could
    # never become the v2 editor and left members on stale surfaces.
    await interaction.response.send_message(
        view=ProfileCategoryPickerLayout(guild, member, category),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _handle_profile_interaction(interaction: discord.Interaction) -> bool:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    custom_id = str(data.get("custom_id") or "")

    if not custom_id.startswith(PROFILE_PREFIX):
        return False

    suffix = custom_id[len(PROFILE_PREFIX):]

    if suffix.startswith("builder:"):
        return await _handle_builder_action(interaction, suffix.split(":", 1)[1])

    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None

    if guild is None or member is None:
        await _reply(interaction, "This only works inside the server.", ok=False)
        return True

    if suffix == "edit":
        await _ack_profile_action(interaction)
        setup_review = await _profile_setup_review_notice(member)
        await interaction.followup.send(
            view=ProfileEditorLayout(member, setup_review=setup_review),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if suffix == "suggest":
        await interaction.response.send_message(
            view=ProfileSuggestLayout(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if suffix == "full_roles_self":
        await interaction.response.send_message(
            embeds=_profile_full_roles_embeds(member),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if suffix == "cosmetics":
        await _open_profile_cosmetics(interaction, guild, member)
        return True

    if suffix == "community_pings":
        from .public_toke import open_member_community_pings
        await open_member_community_pings(interaction)
        return True

    if suffix == "member_setup":
        from .public_member_setup import open_member_setup
        await open_member_setup(interaction)
        return True

    if suffix == "pick_member":
        await interaction.response.send_message(
            embed=_profile_member_page_embed(guild, page=0),
            view=ProfileMemberListView(guild, page=0),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if suffix == "birthday":
        from .public_birthdays import open_member_birthday
        await open_member_birthday(interaction)
        return True

    if suffix == "privacy":
        from stoney_verify.profile_signature_studio import open_profile_signature_studio

        await open_profile_signature_studio(interaction)
        return True

    if suffix == "view":
        from .public_profile_cards import send_privacy_aware_profile

        await send_privacy_aware_profile(interaction, member)
        return True

    if suffix == "learn":
        await interaction.response.send_message(
            embeds=_profile_terms_embeds(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    if suffix == "jump":
        # The panel's own role selection area: one pick on the posted
        # panel lands straight on that section's role picker (or the
        # pings / cosmetics surfaces), with no editor detour.
        raw_values = data.get("values") if isinstance(data.get("values"), list) else []
        target = str(raw_values[0]) if raw_values else ""
        if target == "community_pings":
            from .public_toke import open_member_community_pings
            await open_member_community_pings(interaction)
            return True
        if target == "cosmetics":
            await _open_profile_cosmetics(interaction, guild, member)
            return True
        if target not in PROFILE_CATEGORIES:
            await _reply(interaction, "That profile section no longer exists.", ok=False)
            return True
        await _open_profile_category_picker(interaction, guild, member, target)
        return True

    if suffix.startswith("open:"):
        category = suffix.split(":", 1)[1]
        payload = PROFILE_CATEGORIES.get(category)
        if not payload:
            await _reply(interaction, "That profile section no longer exists.", ok=False)
            return True
        await _open_profile_category_picker(interaction, guild, member, category)
        return True

    if suffix.startswith("select:"):
        in_place = await _ack_profile_update(interaction)
        category = suffix.split(":", 1)[1]
        # Paged category pickers suffix extra pages as ``:p{page}`` on
        # the legacy id; the ``select:`` prefix match above is what
        # lets a stale press on an already-posted panel recover here.
        # A paged press diffs only that page's roles (an unselected
        # role on another page is not a removal); a legacy unpaged
        # press keeps the original whole-category diff.
        page: Optional[int] = None
        _head, _sep, _tail = category.rpartition(":p")
        if _sep and _tail.isdigit():
            category, page = _head, int(_tail)
        raw_values = data.get("values") if isinstance(data.get("values"), list) else []
        selected = {int(value) for value in raw_values if str(value).isdigit() and int(value) > 0}
        category_roles = _category_roles(guild, category)
        held_ids = {int(role.id) for role in member.roles}
        diff_add, diff_remove = _profile_pick_diff(
            category,
            category_roles,
            selected,
            held_ids,
            page=page,
        )

        to_add = [role for role in diff_add if _can_manage(role, guild)[0]]
        to_remove = [role for role in diff_remove if _can_manage(role, guild)[0]]

        try:
            if to_add:
                await member.add_roles(*to_add, reason="Dank Shield profile picker")
            if to_remove:
                await member.remove_roles(*to_remove, reason="Dank Shield profile picker")
        except Exception as exc:
            await _reply(interaction, f"Could not update your profile tags: {type(exc).__name__}.", ok=False)
            return True

        changes: list[str] = []
        if to_add:
            changes.append("Added: " + ", ".join(role.mention for role in to_add))
        if to_remove:
            changes.append("Removed: " + ", ".join(role.mention for role in to_remove))

        if changes:
            from .public_profile_cards import invalidate_member_live_cards

            await invalidate_member_live_cards(interaction.client, guild, member.id)
        summary = "\n".join(changes) if changes else "No profile changes needed."
        # When the pick happened on the v2 picker, the member ends up
        # looking at a refreshed editor (built from their post-pick
        # roles) instead of a bare confirmation stacked over the stale
        # editor they started from.
        if in_place and await _replace_profile_message_with_editor(interaction, member, f"✅ {summary}"):
            return True
        await _reply(interaction, summary, ok=True)
        return True

    if suffix == "clear":
        in_place = await _ack_profile_update(interaction)
        roles: list[discord.Role] = []
        for category in PROFILE_CATEGORIES:
            roles.extend(
                role
                for role in _category_roles(guild, category)
                if role in member.roles and _can_manage(role, guild)[0]
            )
        if roles:
            try:
                await member.remove_roles(*roles, reason="Dank Shield profile clear")
                from .public_profile_cards import invalidate_member_live_cards

                await invalidate_member_live_cards(interaction.client, guild, member.id)
            except Exception as exc:
                await _reply(interaction, f"Could not clear your profile tags: {type(exc).__name__}.", ok=False)
                return True
            summary = "Removed your optional profile tags."
        else:
            summary = "You do not have any optional profile tags from this panel."
        if in_place and await _replace_profile_message_with_editor(interaction, member, f"✅ {summary}"):
            return True
        await _reply(interaction, summary, ok=True)
        return True

    if suffix == "missing":
        await interaction.response.send_modal(MissingIdentityModal())
        return True

    if suffix == "missing_interest":
        await interaction.response.send_modal(MissingInterestModal())
        return True

    return True


async def _handle_self_role(interaction: discord.Interaction) -> bool:
    try:
        if interaction.type is not discord.InteractionType.component:
            return False
        data = interaction.data if isinstance(interaction.data, dict) else {}
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith(SELF_ROLE_PREFIX):
            return False
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await _reply(interaction, "This only works inside the server.", ok=False)
            return True

        role_id = int(custom_id[len(SELF_ROLE_PREFIX):].split(":", 1)[0])
        role = interaction.guild.get_role(role_id)
        if not isinstance(role, discord.Role):
            await _reply(interaction, "That role no longer exists.", ok=False)
            return True

        ok, why = _can_manage(role, interaction.guild)
        if not ok:
            await _reply(interaction, why, ok=False)
            return True

        await _ack_profile_action(interaction)

        if role in interaction.user.roles:
            await interaction.user.remove_roles(role, reason="Dank Shield advanced self-role toggle")
            result = f"Removed {role.mention}."
        else:
            await interaction.user.add_roles(role, reason="Dank Shield advanced self-role toggle")
            result = f"Added {role.mention}."
        from .public_profile_cards import invalidate_member_live_cards

        await invalidate_member_live_cards(
            interaction.client,
            interaction.guild,
            interaction.user.id,
        )
        await _reply(interaction, result, ok=True)
        return True
    except Exception as exc:
        await _reply(interaction, f"Self-role failed: {type(exc).__name__}.", ok=False)
        return True


def _panel_guard_custom_id(interaction: discord.Interaction) -> str:
    try:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        return str(data.get("custom_id") or "")
    except Exception:
        return ""


def _panel_guard_is_profile_action(custom_id: str) -> bool:
    text = str(custom_id or "")
    return (
        text.startswith("dank:profile:v1:")
        or text.startswith("dank:rolepicker:v2:")
        or text.startswith("dank:selfrole:v1:")
    )


async def _panel_guard_quiet_reject(interaction: discord.Interaction, key: tuple[int, int]) -> None:
    now = monotonic()
    last_notice = float(_PROFILE_PANEL_LAST_NOTICE.get(key, 0.0) or 0.0)
    _PROFILE_PANEL_LAST_NOTICE[key] = now

    # Show one clear warning, then quietly acknowledge repeat spam so Discord does not stack errors.
    if now - last_notice >= _PROFILE_PANEL_NOTICE_SECONDS:
        await _reply(interaction, "Already updating your profile. Wait a couple seconds.", ok=False)
        return

    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=False)
    except Exception:
        pass


def _profile_action_key_from_custom_id(custom_id: str) -> str:
    text = str(custom_id or "")
    if text.startswith("dank:profile:v1:"):
        suffix = text[len("dank:profile:v1:"):]
        if suffix.startswith("open:"):
            return suffix
        if suffix in {"view", "edit", "jump", "full_roles_self", "cosmetics", "clear", "missing", "missing_interest"}:
            return suffix
    if text.startswith("dank:rolepicker:v2:"):
        suffix = text[len("dank:rolepicker:v2:"):]
        if suffix.startswith("open:"):
            return suffix
        if suffix in {"clear", "custom"}:
            return suffix
    return text[:80]


async def _profile_session_gate(interaction: discord.Interaction, custom_id: str) -> bool:
    """Allow profile actions to reopen after a user dismisses an ephemeral message.

    Discord does not tell the bot when a user dismisses an ephemeral response.
    The old 45-second session suppression caused a button click to silently defer
    instead of reopening the panel. The hard interaction lock/cooldown still
    protects against double-click spam, so this gate should not suppress normal
    repeated clicks.
    """

    _ = interaction
    _ = custom_id
    return True



async def _panel_guard_acquire(interaction: discord.Interaction, custom_id: str) -> Optional[tuple[int, int]]:
    if not _panel_guard_is_profile_action(custom_id):
        return None

    guild_id = int(interaction.guild.id) if interaction.guild else 0
    user_id = int(interaction.user.id)
    key = (guild_id, user_id)
    now = monotonic()

    if len(_PROFILE_PANEL_BLOCK_UNTIL) > 5000:
        stale = [k for k, until in _PROFILE_PANEL_BLOCK_UNTIL.items() if now - float(until or 0.0) > 120]
        for stale_key in stale[:1000]:
            _PROFILE_PANEL_BLOCK_UNTIL.pop(stale_key, None)
            _PROFILE_PANEL_LAST_NOTICE.pop(stale_key, None)
            lock = _PROFILE_PANEL_HARD_LOCKS.get(stale_key)
            if lock is not None and not lock.locked():
                _PROFILE_PANEL_HARD_LOCKS.pop(stale_key, None)

    lock = _PROFILE_PANEL_HARD_LOCKS.setdefault(key, asyncio.Lock())
    blocked_until = float(_PROFILE_PANEL_BLOCK_UNTIL.get(key, 0.0) or 0.0)

    if lock.locked() or now < blocked_until:
        await _panel_guard_quiet_reject(interaction, key)
        return None

    _PROFILE_PANEL_BLOCK_UNTIL[key] = now + _PROFILE_PANEL_HARD_COOLDOWN_SECONDS
    await lock.acquire()
    return key


def _panel_guard_release(key: Optional[tuple[int, int]]) -> None:
    if key is None:
        return
    now = monotonic()
    _PROFILE_PANEL_BLOCK_UNTIL[key] = max(
        float(_PROFILE_PANEL_BLOCK_UNTIL.get(key, 0.0) or 0.0),
        now + _PROFILE_PANEL_HARD_COOLDOWN_SECONDS,
    )
    lock = _PROFILE_PANEL_HARD_LOCKS.get(key)
    if lock is not None and lock.locked():
        lock.release()


async def _interaction_listener(interaction: discord.Interaction) -> None:
    custom_id = _panel_guard_custom_id(interaction)
    gate_key: Optional[tuple[int, int]] = None

    if _panel_guard_is_profile_action(custom_id):
        try:
            print(
                "🌿 profile_interaction "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"channel={getattr(getattr(interaction, 'channel', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)} "
                f"custom_id={custom_id} "
                f"response_done={getattr(interaction.response, 'is_done', lambda: False)()}"
            )
        except Exception:
            pass

        if not await _profile_session_gate(interaction, custom_id):
            return
        gate_key = await _panel_guard_acquire(interaction, custom_id)
        if gate_key is None:
            return

    try:
        if await _handle_profile_interaction(interaction):
            return
        await _handle_self_role(interaction)
    except Exception as exc:
        try:
            print(
                "⚠️ profile_interaction failed "
                f"guild={getattr(getattr(interaction, 'guild', None), 'id', 0)} "
                f"user={getattr(getattr(interaction, 'user', None), 'id', 0)} "
                f"custom_id={custom_id} "
                f"error={type(exc).__name__}: {exc}"
            )
        except Exception:
            pass

        try:
            await _reply(
                interaction,
                "That profile panel action failed safely. If this is an old panel, ask staff to repost the Profile Panel.",
                ok=False,
            )
        except Exception:
            pass
    finally:
        _panel_guard_release(gate_key)

class AdvancedSelfRolePanelView(discord.ui.View):
    def __init__(self, roles: list[discord.Role]) -> None:
        super().__init__(timeout=None)
        for index, role in enumerate(roles[:20]):
            self.add_item(
                discord.ui.Button(
                    label=role.name[:80],
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"{SELF_ROLE_PREFIX}{int(role.id)}",
                    row=min(4, index // 4),
                )
            )


async def _post_advanced_panel(interaction: discord.Interaction, channel: discord.TextChannel, title: str, roles: list[discord.Role]) -> None:
    embed = discord.Embed(
        title=title[:256],
        description="Advanced existing-role panel. Staff picked these roles manually.",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Roles", value="\n".join(f"• {role.mention}" for role in roles)[:1024], inline=False)
    embed.add_field(
        name="Safety note",
        value="Use this only for cosmetic roles. Do not use these buttons for verification, staff access, tickets, moderation, or permissions.",
        inline=False,
    )
    embed.add_field(name="Panel lifetime", value=public_panel_lifecycle_text("Advanced role panel", "Private role confirmation/status messages"), inline=False)
    embed.set_footer(text="Dank Shield advanced role panel")
    try:
        await channel.send(embed=embed, view=AdvancedSelfRolePanelView(roles), allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(f"✅ Advanced role panel posted in {channel.mention}.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    except Exception as exc:
        await interaction.followup.send(f"❌ Could not post advanced role panel: `{type(exc).__name__}: {str(exc)[:250]}`", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@profile_group.command(name="builder", description="Open the complete profile panel builder in this channel.")
@app_commands.describe(title="Optional panel title.")
async def profile_builder(
    interaction: discord.Interaction,
    title: str = "Profile Panel",
) -> None:
    if not await _require_setup_permission(interaction):
        return
    await _post_profile_builder(interaction, title=title)


@profile_group.command(name="view", description="View your profile card or another member's profile.")
@app_commands.describe(member="Member to view. Leave blank to view yourself.")
async def profile_view(
    interaction: discord.Interaction,
    member: Optional[discord.Member] = None,
) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "This command must be used inside a server.", ok=False)

    target = member
    if target is None:
        target = interaction.user if isinstance(interaction.user, discord.Member) else None

    if not isinstance(target, discord.Member):
        return await _reply(interaction, "Could not resolve that member.", ok=False)

    from .public_profile_cards import send_privacy_aware_profile

    await send_privacy_aware_profile(interaction, target)


@roles_group.command(name="panel", description="Advanced: post a custom panel using roles that already exist.")
@app_commands.describe(
    channel="Where to post the advanced role panel.",
    title="Panel title.",
    role1="First existing role.",
    role2="Optional existing role.",
    role3="Optional existing role.",
    role4="Optional existing role.",
    role5="Optional existing role.",
)
async def roles_panel(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    title: str,
    role1: discord.Role,
    role2: Optional[discord.Role] = None,
    role3: Optional[discord.Role] = None,
    role4: Optional[discord.Role] = None,
    role5: Optional[discord.Role] = None,
) -> None:
    if not await _require_setup_permission(interaction):
        return
    if interaction.guild is None:
        return await _reply(interaction, "This command must be used inside a server.", ok=False)

    roles: list[discord.Role] = []
    seen: set[int] = set()
    for role in (role1, role2, role3, role4, role5):
        if not isinstance(role, discord.Role) or int(role.id) in seen:
            continue
        seen.add(int(role.id))
        ok, why = _can_manage(role, interaction.guild)
        if not ok:
            return await _reply(interaction, why, ok=False)
        roles.append(role)

    if not roles:
        return await _reply(interaction, "Pick at least one usable existing role.", ok=False)

    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
    except Exception:
        pass

    await _post_advanced_panel(interaction, channel, title, roles)


@roles_group.command(name="health", description="Advanced: check whether Dank Shield can manage one existing role.")
@app_commands.describe(role="Role to test.")
async def roles_health(interaction: discord.Interaction, role: discord.Role) -> None:
    if not await _require_setup_permission(interaction):
        return
    if interaction.guild is None:
        return await _reply(interaction, "This command must be used inside a server.", ok=False)
    ok, why = _can_manage(role, interaction.guild)
    await _reply(interaction, f"{role.mention} is ready for advanced role panels." if ok else why, ok=ok)


async def _view_dank_profile_context(interaction: discord.Interaction, member: discord.Member) -> None:
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)

    target = member
    if not isinstance(target, discord.Member):
        resolved = guild.get_member(int(getattr(member, "id", 0) or 0))
        if not isinstance(resolved, discord.Member):
            return await _reply(interaction, "Could not resolve that member in this server.", ok=False)
        target = resolved

    from .public_profile_cards import send_privacy_aware_profile

    await send_privacy_aware_profile(interaction, target)


view_dank_profile_context_menu = app_commands.ContextMenu(
    name="View Dank Profile",
    callback=_view_dank_profile_context,
)


def _attach_groups() -> bool:
    global _ATTACHED
    if _ATTACHED:
        return True

    ok = True
    try:
        if dank_group.get_command("profile") is None:
            dank_group.add_command(profile_group)
    except Exception as exc:
        ok = False
        try:
            print(f"⚠️ public_self_roles_group failed attaching /dank profile: {type(exc).__name__}: {exc}")
        except Exception:
            pass

    try:
        if dank_group.get_command("roles") is None:
            dank_group.add_command(roles_group)
    except Exception as exc:
        ok = False
        try:
            print(f"⚠️ public_self_roles_group failed attaching /dank roles: {type(exc).__name__}: {exc}")
        except Exception:
            pass

    _ATTACHED = ok
    return ok


def register_public_self_roles_group_commands(bot: Any, tree: Any) -> None:
    global _LISTENER_ATTACHED, _CONTEXT_MENU_ATTACHED

    if bot is not None:
        register_profile_panel_runtime(bot)

    if tree is not None and not _CONTEXT_MENU_ATTACHED:
        try:
            existing = None
            try:
                existing = tree.get_command("View Dank Profile", type=discord.AppCommandType.user)
            except TypeError:
                existing = tree.get_command("View Dank Profile")
            if existing is None:
                tree.add_command(view_dank_profile_context_menu)
            _CONTEXT_MENU_ATTACHED = True
            print("✅ public_self_roles_group: attached View Dank Profile context menu")
        except Exception as exc:
            try:
                print(f"⚠️ public_self_roles_group context menu failed: {type(exc).__name__}: {exc}")
            except Exception:
                pass

    if bot is not None:
        install_profile_interaction_runtime(bot, strict=False)

    if _attach_groups():
        try:
            print("✅ public_self_roles_group: attached /dank profile and advanced /dank roles commands")
        except Exception:
            pass


_attach_groups()

__all__ = [
    "install_profile_interaction_runtime",
    "profile_interaction_runtime_status",
    "register_profile_panel_runtime",
    "register_public_self_roles_group_commands",
    "profile_group",
    "roles_group",
    "view_dank_profile_context_menu",
]
