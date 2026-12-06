from __future__ import annotations

"""Member-created cosmetic roles for the Profile Role Builder.

Members can create their own cosmetic role (name + color + optional
unicode emoji icon), which becomes a real Discord role with no
permissions. Every created role joins a shared per-server catalog that
any member can equip from the Profile Tags & Cosmetics surface.

Safety shape:
- One equipped member-created cosmetic per member (equipping swaps).
- Global catalog cap and per-member creation cap, plus a guild role
  reserve guard, so member creations can never crowd out staff roles.
- Names are filtered for impersonation, profanity, mentions, and
  badge-faking leading symbols before anything is created.
- Staff can take down any catalog role from the cosmetic manager;
  deleting the Discord role unequips every holder at once.
- Zero-holder catalog roles are logged only — never auto-deleted in
  v1, and a role with holders is never deleted by cleanup logic.

Persistence follows the existing ``profile_cosmetic_role_ids`` pattern:
a guild-config key (``profile_member_cosmetic_catalog``) holding a list
of JSON strings, one per entry. Discord stays the source of truth for
holders.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

import discord

from stoney_verify.ui.picker import DankChoice, DankPagedPickerView, DankPickerView

from .public_self_roles_group import (
    PROFILE_COLOR_ROLE_HEX,
    PROFILE_COSMETIC_BLOCKED_NAME_PARTS,
    PROFILE_PREFIX,
    _bot_can_create_roles,
    _profile_cosmetic_config,
    _reply,
    _role_name_key,
)

logger = logging.getLogger(__name__)

MEMBER_COSMETIC_CATALOG_KEY = "profile_member_cosmetic_catalog"
MEMBER_COSMETIC_MAX_CATALOG = 50
MEMBER_COSMETIC_MAX_PER_MEMBER = 3
MEMBER_COSMETIC_GUILD_ROLE_LIMIT = 250
MEMBER_COSMETIC_GUILD_ROLE_RESERVE = 25
MEMBER_COSMETIC_NAME_MIN = 2
MEMBER_COSMETIC_NAME_MAX = 32
MEMBER_COSMETIC_ZERO_HOLDER_LOG_DAYS = 30

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

# Impersonation parts beyond the shared cosmetic blocklist: anything that
# makes a member role read as staff, the bot, or an official surface.
MEMBER_COSMETIC_BLOCKED_NAME_PARTS: tuple[str, ...] = tuple(
    dict.fromkeys(
        PROFILE_COSMETIC_BLOCKED_NAME_PARTS
        + (
            "mod",
            "administrator",
            "dank shield",
            "dankshield",
            "bot",
            "system",
            "official",
            "support",
            "helper",
            "everyone",
            "here",
        )
    )
)

# Compact profanity / slur blocklist for created names. Substring checks
# run on the normalized (casefolded, whitespace-collapsed) name.
MEMBER_COSMETIC_PROFANITY_PARTS: tuple[str, ...] = (
    "fuck",
    "shit",
    "bitch",
    "whore",
    "slut",
    "nigger",
    "nigga",
    "faggot",
    "retard",
    "tranny",
    "porn",
    "rape",
    "nazi",
    "hitler",
    "kkk",
)


@dataclass
class MemberCosmeticEntry:
    role_id: int
    creator_id: int
    name: str
    color_value: int
    emoji: str = ""
    created_at: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "role_id": int(self.role_id),
                "creator_id": int(self.creator_id),
                "name": str(self.name),
                "color_hex": int(self.color_value),
                "emoji": str(self.emoji or ""),
                "created_at": str(self.created_at or ""),
            },
            separators=(",", ":"),
        )


@dataclass
class MemberCosmeticResult:
    ok: bool
    message: str
    role: Any = None
    entry: Optional[MemberCosmeticEntry] = None
    deduped: bool = False
    positioned: bool = True


def normalize_cosmetic_name(name: str) -> str:
    return " ".join(str(name or "").split()).casefold()


def parse_member_cosmetic_hex(value: str) -> Optional[int]:
    match = _HEX_RE.fullmatch(str(value or "").strip())
    if not match:
        return None
    return int(match.group(1), 16)


def member_cosmetic_name_blocker(name: str) -> str:
    """Return a member-facing reason the name cannot be used, or ""."""
    clean = " ".join(str(name or "").split())
    if len(clean) < MEMBER_COSMETIC_NAME_MIN:
        return f"Names need at least {MEMBER_COSMETIC_NAME_MIN} characters."
    if len(clean) > MEMBER_COSMETIC_NAME_MAX:
        return f"Names can be at most {MEMBER_COSMETIC_NAME_MAX} characters."
    if "@" in clean:
        return "Names cannot contain @ or mention anyone."
    lowered = clean.casefold()
    if "discord.gg" in lowered or "http://" in lowered or "https://" in lowered:
        return "Names cannot contain links."
    if not clean[0].isalnum():
        return "Names must start with a letter or number, not a symbol or emoji."
    key = normalize_cosmetic_name(clean)
    for part in MEMBER_COSMETIC_BLOCKED_NAME_PARTS:
        if part and part in key:
            return "That name reads like a staff, system, or access role. Pick a different name."
    for part in MEMBER_COSMETIC_PROFANITY_PARTS:
        if part and part in key:
            return "That name is not allowed. Pick a different name."
    return ""


def member_cosmetic_emoji_blocker(emoji: str) -> str:
    clean = str(emoji or "").strip()
    if not clean:
        return ""
    if len(clean) > 10:
        return "The icon can be one emoji only."
    if any(ch.isascii() and (ch.isalnum() or ch in "#*@") for ch in clean):
        return "The icon must be a single emoji, not text."
    return ""


def parse_member_cosmetic_catalog(config: Mapping[str, Any]) -> list[MemberCosmeticEntry]:
    raw = (config or {}).get(MEMBER_COSMETIC_CATALOG_KEY)
    values: list[Any]
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    elif isinstance(raw, str) and raw.strip():
        values = [raw]
    else:
        values = []

    entries: list[MemberCosmeticEntry] = []
    seen_role_ids: set[int] = set()
    for value in values:
        payload: Any = value
        if isinstance(value, str):
            try:
                payload = json.loads(value)
            except Exception:
                continue
        if not isinstance(payload, Mapping):
            continue
        try:
            role_id = int(payload.get("role_id") or 0)
            creator_id = int(payload.get("creator_id") or 0)
            color_value = int(payload.get("color_hex") or 0)
        except Exception:
            continue
        name = str(payload.get("name") or "").strip()
        if role_id <= 0 or not name or role_id in seen_role_ids:
            continue
        seen_role_ids.add(role_id)
        entries.append(
            MemberCosmeticEntry(
                role_id=role_id,
                creator_id=creator_id,
                name=name,
                color_value=color_value,
                emoji=str(payload.get("emoji") or ""),
                created_at=str(payload.get("created_at") or ""),
            )
        )
        if len(entries) >= MEMBER_COSMETIC_MAX_CATALOG:
            break
    return entries


async def _save_member_cosmetic_catalog(guild: discord.Guild, entries: Sequence[MemberCosmeticEntry]) -> None:
    from stoney_verify.guild_config import upsert_guild_config

    clean = [entry.to_json() for entry in list(entries)[:MEMBER_COSMETIC_MAX_CATALOG]]
    await upsert_guild_config(int(guild.id), {MEMBER_COSMETIC_CATALOG_KEY: clean})


def _entry_age_days(entry: MemberCosmeticEntry) -> Optional[int]:
    try:
        created = datetime.fromisoformat(str(entry.created_at).replace("Z", "+00:00"))
    except Exception:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - created).days)


async def load_member_cosmetic_catalog(
    guild: discord.Guild,
) -> tuple[list[MemberCosmeticEntry], Mapping[str, Any]]:
    """Load the catalog, pruning entries whose Discord role is gone.

    Zero-holder entries older than the log threshold are logged only —
    v1 never auto-deletes a catalog role.
    """
    config = await _profile_cosmetic_config(guild)
    entries = parse_member_cosmetic_catalog(config)
    live: list[MemberCosmeticEntry] = []
    pruned = False
    for entry in entries:
        role = guild.get_role(int(entry.role_id)) if hasattr(guild, "get_role") else None
        if role is None:
            logger.info(
                "member cosmetic catalog: pruning entry for missing role %s (%s) in guild %s",
                entry.role_id,
                entry.name,
                getattr(guild, "id", 0),
            )
            pruned = True
            continue
        live.append(entry)
        try:
            holders = len(getattr(role, "members", []) or [])
        except Exception:
            holders = -1
        age = _entry_age_days(entry)
        if holders == 0 and age is not None and age >= MEMBER_COSMETIC_ZERO_HOLDER_LOG_DAYS:
            logger.info(
                "member cosmetic catalog: zero-holder role %s (%s, creator %s) is %s days old in guild %s — logged only, not deleted",
                entry.role_id,
                entry.name,
                entry.creator_id,
                age,
                getattr(guild, "id", 0),
            )
    if pruned:
        try:
            await _save_member_cosmetic_catalog(guild, live)
        except Exception:
            logger.exception("member cosmetic catalog: failed to save pruned catalog for guild %s", getattr(guild, "id", 0))
    return live, config


def cosmetic_band_target_position(guild: discord.Guild, config: Mapping[str, Any]) -> Optional[int]:
    """Position for a new cosmetic role: just below the lowest staff role.

    Computed live from the guild's staff anchor (config staff role, or a
    role named Moderator/Admin/Owner) so created colors beat Verified,
    Stoners, and the preset Color band. Returns None when no anchor can
    be resolved — the role then keeps its default position and the
    caller surfaces that instead of guessing.
    """
    candidates: list[int] = []
    staff_role_id = 0
    try:
        staff_role_id = int(str((config or {}).get("staff_role_id") or "0").strip())
    except Exception:
        staff_role_id = 0
    roles = list(getattr(guild, "roles", []) or [])
    for role in roles:
        try:
            if staff_role_id and int(role.id) == staff_role_id:
                candidates.append(int(role.position))
            elif _role_name_key(getattr(role, "name", "")) in {"moderator", "admin", "owner"}:
                candidates.append(int(role.position))
        except Exception:
            continue
    if not candidates:
        return None
    target = min(candidates) - 1
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None)
    if top is not None:
        try:
            target = min(target, int(top.position) - 1)
        except Exception:
            pass
    return target if target >= 1 else None


async def equip_member_cosmetic_role(
    member: discord.Member,
    role: discord.Role,
    entries: Sequence[MemberCosmeticEntry],
) -> tuple[bool, list[Any]]:
    """Equip one catalog role, removing every other catalog role held."""
    catalog_ids = {int(entry.role_id) for entry in entries}
    held = [held_role for held_role in list(getattr(member, "roles", []) or []) if int(getattr(held_role, "id", 0) or 0) in catalog_ids]
    to_remove = [held_role for held_role in held if int(held_role.id) != int(role.id)]
    try:
        if to_remove:
            await member.remove_roles(*to_remove, reason="Dank Shield member cosmetic swap")
        if role not in held:
            await member.add_roles(role, reason="Dank Shield member cosmetic equip")
    except Exception:
        return False, to_remove
    return True, to_remove


async def create_member_cosmetic_role(
    guild: discord.Guild,
    member: discord.Member,
    *,
    name: str,
    color_value: int,
    emoji: str = "",
) -> MemberCosmeticResult:
    clean_name = " ".join(str(name or "").split())
    blocker = member_cosmetic_name_blocker(clean_name)
    if blocker:
        return MemberCosmeticResult(False, blocker)
    emoji_clean = str(emoji or "").strip()
    emoji_blocker = member_cosmetic_emoji_blocker(emoji_clean)
    if emoji_blocker:
        return MemberCosmeticResult(False, emoji_blocker)
    if not color_value:
        return MemberCosmeticResult(False, "Pure black reads as no color in Discord. Pick any other color.")

    can_create, why = _bot_can_create_roles(guild)
    if not can_create:
        return MemberCosmeticResult(False, why)

    entries, config = await load_member_cosmetic_catalog(guild)

    key = normalize_cosmetic_name(clean_name)
    for entry in entries:
        if normalize_cosmetic_name(entry.name) == key:
            role = guild.get_role(int(entry.role_id))
            if role is None:
                continue
            ok, _removed = await equip_member_cosmetic_role(member, role, entries)
            if not ok:
                return MemberCosmeticResult(False, "That cosmetic already exists, but equipping it failed. Try again from the catalog.")
            return MemberCosmeticResult(
                True,
                f"**{entry.name}** already exists in the member catalog, so you are wearing it now instead of making a duplicate.",
                role=role,
                entry=entry,
                deduped=True,
            )

    creator_creations = [entry for entry in entries if int(entry.creator_id) == int(member.id)]
    if len(creator_creations) >= MEMBER_COSMETIC_MAX_PER_MEMBER:
        return MemberCosmeticResult(
            False,
            f"You already have {MEMBER_COSMETIC_MAX_PER_MEMBER} live creations in the catalog. Ask staff to take one down before making another.",
        )
    if len(entries) >= MEMBER_COSMETIC_MAX_CATALOG:
        return MemberCosmeticResult(False, f"The member cosmetic catalog is full ({MEMBER_COSMETIC_MAX_CATALOG}). Staff need to clear space first.")
    guild_role_count = len(list(getattr(guild, "roles", []) or []))
    if guild_role_count >= MEMBER_COSMETIC_GUILD_ROLE_LIMIT - MEMBER_COSMETIC_GUILD_ROLE_RESERVE:
        return MemberCosmeticResult(False, "This server is too close to Discord's role limit to add another cosmetic role right now.")

    create_kwargs: dict[str, Any] = {
        "name": clean_name[:100],
        "colour": discord.Color(int(color_value)),
        "permissions": discord.Permissions.none(),
        "hoist": False,
        "mentionable": False,
        "reason": "Dank Shield member-created cosmetic role",
    }
    features = set(getattr(guild, "features", []) or [])
    if emoji_clean and "ROLE_ICONS" in features:
        create_kwargs["display_icon"] = emoji_clean
    try:
        role = await guild.create_role(**create_kwargs)
    except TypeError:
        create_kwargs.pop("display_icon", None)
        try:
            role = await guild.create_role(**create_kwargs)
        except Exception as exc:
            return MemberCosmeticResult(False, f"Discord refused the new role: {type(exc).__name__}.")
    except Exception as exc:
        return MemberCosmeticResult(False, f"Discord refused the new role: {type(exc).__name__}.")

    positioned = True
    target = cosmetic_band_target_position(guild, config)
    if target is None:
        positioned = False
    else:
        try:
            await role.edit(position=int(target), reason="Dank Shield member cosmetic band")
        except Exception:
            positioned = False
            logger.warning("member cosmetic: could not position role %s at %s in guild %s", getattr(role, "id", 0), target, getattr(guild, "id", 0))

    entry = MemberCosmeticEntry(
        role_id=int(role.id),
        creator_id=int(member.id),
        name=clean_name,
        color_value=int(color_value),
        emoji=emoji_clean,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    entries = [*entries, entry]
    try:
        await _save_member_cosmetic_catalog(guild, entries)
    except Exception:
        logger.exception("member cosmetic: catalog save failed for role %s in guild %s", entry.role_id, getattr(guild, "id", 0))
        return MemberCosmeticResult(False, "The role was created but the catalog save failed. Staff can fix this from the cosmetic manager.", role=role, entry=entry)

    ok, _removed = await equip_member_cosmetic_role(member, role, entries)
    message = f"Created and equipped **{clean_name}**. It is now in the member catalog for anyone to wear."
    if not positioned:
        message += " Heads up: the role could not be moved into the cosmetic band, so your name color may not win until staff adjust the role order."
    if not ok:
        message = f"Created **{clean_name}** and added it to the member catalog, but equipping it failed. Pick it from the catalog to wear it."
    return MemberCosmeticResult(True, message, role=role, entry=entry, positioned=positioned)


async def takedown_member_cosmetic_role(
    guild: discord.Guild,
    role_id: int,
) -> MemberCosmeticResult:
    entries, _config = await load_member_cosmetic_catalog(guild)
    entry = next((item for item in entries if int(item.role_id) == int(role_id)), None)
    if entry is None:
        return MemberCosmeticResult(False, "That role is not in the member cosmetic catalog.")
    role = guild.get_role(int(role_id))
    holders = 0
    if role is not None:
        try:
            holders = len(getattr(role, "members", []) or [])
        except Exception:
            holders = 0
        try:
            await role.delete(reason="Dank Shield member cosmetic takedown")
        except Exception as exc:
            return MemberCosmeticResult(False, f"Could not delete that role: {type(exc).__name__}.", entry=entry)
    remaining = [item for item in entries if int(item.role_id) != int(role_id)]
    await _save_member_cosmetic_catalog(guild, remaining)
    return MemberCosmeticResult(
        True,
        f"Took down **{entry.name}** (by member {entry.creator_id}). The role was deleted and removed from {holders} holder(s).",
        entry=entry,
    )


def member_cosmetic_catalog_choices(
    guild: discord.Guild,
    member: discord.Member,
    entries: Sequence[MemberCosmeticEntry],
) -> list[DankChoice]:
    choices: list[DankChoice] = []
    held_ids = {int(getattr(role, "id", 0) or 0) for role in list(getattr(member, "roles", []) or [])}
    for entry in entries:
        creator = guild.get_member(int(entry.creator_id)) if hasattr(guild, "get_member") else None
        creator_name = str(getattr(creator, "display_name", "") or "a member")
        label = f"{entry.emoji + ' ' if entry.emoji else ''}{entry.name}"[:100]
        description = f"by {creator_name} • #{int(entry.color_value):06X}"
        if int(entry.role_id) in held_ids:
            description += " • wearing now"
        choices.append(
            DankChoice(
                label=label,
                value=str(int(entry.role_id)),
                description=description[:100],
                emoji=entry.emoji or "🎨",
                default=int(entry.role_id) in held_ids,
            )
        )
    return choices


def member_cosmetic_preview_embed(*, name: str, color_value: int, emoji: str, creator_name: str) -> discord.Embed:
    embed = discord.Embed(
        title="🎨 Cosmetic role preview",
        description=(
            f"{(emoji + ' ') if emoji else ''}**{name}**\n\n"
            "This is how your name color and profile card color will look. "
            "Confirm to create the role — it also joins the shared member catalog so anyone can wear it."
        ),
        color=discord.Color(int(color_value)),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Color", value=f"#{int(color_value):06X}", inline=True)
    embed.add_field(name="Created by", value=creator_name[:100] or "You", inline=True)
    embed.set_footer(text="Dank Shield Profile Builder • member cosmetics")
    return embed


# ---------------------------------------------------------------------------
# Interaction flow: palette picker -> details modal -> preview -> confirm.
# All pickers are house pickers; the views are ephemeral builder views, so
# they are not persistent panels and need no boot registration.
# ---------------------------------------------------------------------------


async def _handle_cosmetic_palette_pick(interaction: discord.Interaction, value: str) -> None:
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if member is None or interaction.guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)
    prefill = "" if value == "__custom__" else str(value or "")
    await interaction.response.send_modal(MemberCosmeticDetailsModal(prefill_hex=prefill))


def cosmetic_palette_view(*, author_id: int) -> DankPickerView:
    choices: list[DankChoice] = []
    for role_name, hex_value in PROFILE_COLOR_ROLE_HEX.items():
        short = role_name.removeprefix("Color: ")
        choices.append(
            DankChoice(
                label=short,
                value=f"#{int(hex_value):06X}",
                description=f"#{int(hex_value):06X}",
                emoji="🎨",
            )
        )
    choices.append(DankChoice(label="Custom hex…", value="__custom__", description="Type your own 6-digit hex color", emoji="✏️"))
    return DankPickerView(
        author_id=int(author_id),
        choices=choices,
        on_pick=_handle_cosmetic_palette_pick,
        custom_id=f"{PROFILE_PREFIX}member_cosmetic:palette",
        placeholder="Pick a starting color…",
        allow_anyone=False,
    )


async def open_member_cosmetic_create(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await _reply(interaction, "This only works inside the server.", ok=False)
    embed = discord.Embed(
        title="🎨 Create your own cosmetic role",
        description=(
            "Pick a starting color, then name your role. Your role joins the shared member catalog, "
            "so other members can wear it too. One member cosmetic at a time — wearing a new one swaps the old one off."
        ),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    view = cosmetic_palette_view(author_id=int(interaction.user.id))
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class MemberCosmeticDetailsModal(discord.ui.Modal, title="Create your cosmetic role"):
    name_input = discord.ui.TextInput(label="Role name", min_length=MEMBER_COSMETIC_NAME_MIN, max_length=MEMBER_COSMETIC_NAME_MAX, placeholder="e.g. Midnight Garden")
    hex_input = discord.ui.TextInput(label="Color hex (6 digits)", min_length=6, max_length=7, placeholder="#7C3AED")
    emoji_input = discord.ui.TextInput(label="Icon emoji (optional)", required=False, max_length=10, placeholder="🌿")

    def __init__(self, *, prefill_hex: str = "") -> None:
        super().__init__()
        if prefill_hex:
            self.hex_input.default = str(prefill_hex)

    async def on_submit(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if member is None or interaction.guild is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        name = " ".join(str(self.name_input.value or "").split())
        blocker = member_cosmetic_name_blocker(name)
        if blocker:
            return await _reply(interaction, blocker, ok=False)
        color_value = parse_member_cosmetic_hex(str(self.hex_input.value or ""))
        if color_value is None:
            return await _reply(interaction, "That color is not a 6-digit hex value like #7C3AED.", ok=False)
        if color_value == 0:
            return await _reply(interaction, "Pure black reads as no color in Discord. Pick any other color.", ok=False)
        emoji_clean = str(self.emoji_input.value or "").strip()
        emoji_blocker = member_cosmetic_emoji_blocker(emoji_clean)
        if emoji_blocker:
            return await _reply(interaction, emoji_blocker, ok=False)
        embed = member_cosmetic_preview_embed(
            name=name,
            color_value=int(color_value),
            emoji=emoji_clean,
            creator_name=str(getattr(member, "display_name", "") or ""),
        )
        view = MemberCosmeticConfirmView(
            author_id=int(member.id),
            name=name,
            color_value=int(color_value),
            emoji=emoji_clean,
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class MemberCosmeticConfirmView(discord.ui.View):
    def __init__(self, *, author_id: int, name: str, color_value: int, emoji: str) -> None:
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        self.name = name
        self.color_value = int(color_value)
        self.emoji = emoji

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await _reply(interaction, "Only the member creating this role can confirm it.", ok=False)
            return False
        return True

    @discord.ui.button(label="Create and wear it", emoji="✅", style=discord.ButtonStyle.success, custom_id=f"{PROFILE_PREFIX}member_cosmetic:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await _reply(interaction, "This only works inside the server.", ok=False)
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await create_member_cosmetic_role(
            guild,
            member,
            name=self.name,
            color_value=self.color_value,
            emoji=self.emoji,
        )
        await _reply(interaction, result.message, ok=result.ok)
        self.stop()

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.secondary, custom_id=f"{PROFILE_PREFIX}member_cosmetic:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _reply(interaction, "Canceled — nothing was created.", ok=True)
        self.stop()


async def _handle_catalog_pick(interaction: discord.Interaction, value: str) -> None:
    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if guild is None or member is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)
    try:
        role_id = int(value)
    except Exception:
        return await _reply(interaction, "That catalog entry is not valid anymore.", ok=False)
    entries, _config = await load_member_cosmetic_catalog(guild)
    entry = next((item for item in entries if int(item.role_id) == role_id), None)
    role = guild.get_role(role_id)
    if entry is None or role is None:
        return await _reply(interaction, "That cosmetic is no longer available.", ok=False)
    ok, _removed = await equip_member_cosmetic_role(member, role, entries)
    if not ok:
        return await _reply(interaction, "Could not equip that cosmetic. Try again in a moment.", ok=False)
    creator = guild.get_member(int(entry.creator_id)) if hasattr(guild, "get_member") else None
    creator_name = str(getattr(creator, "display_name", "") or "a member")
    await _reply(interaction, f"You are now wearing **{entry.name}**, created by {creator_name}.", ok=True)


async def open_member_cosmetic_catalog(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if guild is None or member is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)
    entries, _config = await load_member_cosmetic_catalog(guild)
    if not entries:
        return await _reply(interaction, "No member-created cosmetics yet. Be the first to make one.", ok=True)
    choices = member_cosmetic_catalog_choices(guild, member, entries)
    view = DankPagedPickerView(
        author_id=int(member.id),
        choices=choices,
        on_pick=_handle_catalog_pick,
        custom_id=f"{PROFILE_PREFIX}member_cosmetic:catalog",
        placeholder="Wear a member-created cosmetic…",
        allow_anyone=False,
    )
    embed = discord.Embed(
        title="🎭 Member-created cosmetics",
        description="Made by members, open to everyone. Pick one to wear it — wearing a new one swaps your current member cosmetic off.",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def _handle_takedown_pick(interaction: discord.Interaction, value: str) -> None:
    guild = interaction.guild
    if guild is None:
        return await _reply(interaction, "This only works inside the server.", ok=False)
    try:
        role_id = int(value)
    except Exception:
        return await _reply(interaction, "That catalog entry is not valid anymore.", ok=False)
    result = await takedown_member_cosmetic_role(guild, role_id)
    await _reply(interaction, result.message, ok=result.ok)


async def open_member_cosmetic_takedown(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        return await _reply(interaction, "This only works inside the server.", ok=False)
    entries, _config = await load_member_cosmetic_catalog(guild)
    if not entries:
        return await _reply(interaction, "The member cosmetic catalog is empty.", ok=True)
    choices = member_cosmetic_catalog_choices(guild, interaction.user, entries)
    view = DankPagedPickerView(
        author_id=int(interaction.user.id),
        choices=choices,
        on_pick=_handle_takedown_pick,
        custom_id=f"{PROFILE_PREFIX}member_cosmetic:takedown",
        placeholder="Take down a member-created cosmetic…",
        allow_anyone=False,
    )
    await interaction.response.send_message(
        embed=discord.Embed(
            title="🛡️ Take down a member-created cosmetic",
            description="This deletes the Discord role (unequipping every holder) and removes it from the catalog.",
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        ),
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class MemberCosmeticEntryView(discord.ui.View):
    """Buttons offered on the cosmetics surface for member creations."""

    def __init__(self, *, author_id: int, has_catalog: bool) -> None:
        super().__init__(timeout=300)
        self.author_id = int(author_id)
        if has_catalog:
            catalog_button = discord.ui.Button(
                label="Wear a Member Creation",
                emoji="🎭",
                style=discord.ButtonStyle.secondary,
                custom_id=f"{PROFILE_PREFIX}member_cosmetic:open_catalog",
                row=1,
            )
            catalog_button.callback = self._open_catalog  # type: ignore[method-assign]
            self.add_item(catalog_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) != self.author_id:
            await _reply(interaction, "Only the member who opened this panel can use it.", ok=False)
            return False
        return True

    @discord.ui.button(label="Create Your Own Cosmetic Role", emoji="🎨", style=discord.ButtonStyle.primary, custom_id=f"{PROFILE_PREFIX}member_cosmetic:open_create", row=0)
    async def create_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await open_member_cosmetic_create(interaction)

    async def _open_catalog(self, interaction: discord.Interaction) -> None:
        await open_member_cosmetic_catalog(interaction)


__all__ = [
    "MEMBER_COSMETIC_CATALOG_KEY",
    "MEMBER_COSMETIC_MAX_CATALOG",
    "MEMBER_COSMETIC_MAX_PER_MEMBER",
    "MemberCosmeticEntry",
    "MemberCosmeticEntryView",
    "MemberCosmeticResult",
    "cosmetic_band_target_position",
    "create_member_cosmetic_role",
    "equip_member_cosmetic_role",
    "load_member_cosmetic_catalog",
    "member_cosmetic_catalog_choices",
    "member_cosmetic_emoji_blocker",
    "member_cosmetic_name_blocker",
    "normalize_cosmetic_name",
    "open_member_cosmetic_catalog",
    "open_member_cosmetic_create",
    "open_member_cosmetic_takedown",
    "parse_member_cosmetic_catalog",
    "parse_member_cosmetic_hex",
    "takedown_member_cosmetic_role",
]
