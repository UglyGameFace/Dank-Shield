from __future__ import annotations

"""Surface Community Hub sessions in the guild's LFG forum.

One design, stated plainly: the Community Hub session is the system of
record (the LFG board's Find Players, My Groups and the board embed all
read it). When a guild configures an LFG forum under the
``community_lfg_forum_v1`` key, a newly created public session ALSO gets a
forum post there — because the forum is where members browse — with the
forum's own tags derived from the session's structured fields and, for
the 12 known game titles, a ping of that game's mentionable role.

Platform and region are not session fields, so no tag claims them: the
post says to ask the host. Mentions are locked to the one game role (and
never @everyone / @here); a forum failure never fails session creation.
"""

from typing import Any, Iterable

import discord

from .guild_config import get_guild_config

CONFIG_KEY = "community_lfg_forum_v1"

# The pingable game-title roles from the personalization program: the
# original 12 plus GTA VI and MW4 (added 2026-11-23 at Felix's request —
# upcoming titles, so zero holders at creation is expected; they are NOT
# cleanup candidates), with the COD entries refreshed the same day to the
# current lineup (Warzone, DMZ, Black Ops 7, MW4). Keys are normalized with the discovery module's
# game_search_key so member spellings ("Call of Duty", "GTA V") resolve.
GAME_TITLES = (
    "Minecraft", "Warzone", "DMZ", "Black Ops 7", "MW4", "Fortnite",
    "GTA Online", "GTA VI", "Apex", "Valorant", "Overwatch 2",
    "Rocket League", "Roblox", "Helldivers 2", "Marvel Rivals",
    "Madden/2K",
)

_GAME_ALIASES = {
    # COD entries reflect the current lineup (Felix, 2026-11-23): the
    # current Warzone, DMZ, the current mainline (Black Ops 7) and the
    # upcoming MW4. The legacy "COD/Warzone" spelling resolves to Warzone;
    # its role was renamed in place to "Game: Warzone" (same role ID).
    "call of duty": "Warzone",
    "call of duty warzone": "Warzone",
    "cod warzone": "Warzone",
    "cod": "Warzone",
    "black ops": "Black Ops 7",
    "bo7": "Black Ops 7",
    "call of duty black ops 7": "Black Ops 7",
    "modern warfare 4": "MW4",
    "call of duty modern warfare 4": "MW4",
    "cod mw4": "MW4",
    "gta": "GTA Online",
    "gta v": "GTA Online",
    "gta 5": "GTA Online",
    "grand theft auto v": "GTA Online",
    "grand theft auto online": "GTA Online",
    "gta 6": "GTA VI",
    "gta vi": "GTA VI",
    "grand theft auto 6": "GTA VI",
    "grand theft auto vi": "GTA VI",
    "apex legends": "Apex",
    "overwatch": "Overwatch 2",
    "madden": "Madden/2K",
    "nba 2k": "Madden/2K",
    "2k": "Madden/2K",
}


def game_title_for(game_name: Any) -> str:
    """Resolve a free-text game name to one of the 12 titles, or ''."""
    from .community_lfg_discovery import game_search_key

    key = game_search_key(str(game_name or ""))
    if not key:
        return ""
    for title in GAME_TITLES:
        if game_search_key(title) == key:
            return title
    return _GAME_ALIASES.get(key, "")


def game_role_for(guild: Any, game_name: Any) -> discord.Role | None:
    """The mentionable ``Game: <Title>`` role for a known title, else None."""
    title = game_title_for(game_name)
    if not title or guild is None:
        return None
    for role in getattr(guild, "roles", []) or []:
        if getattr(role, "name", "") == f"Game: {title}":
            return role
    return None


def forum_tag_names(session: dict[str, Any], *, member_count: int = 1) -> list[str]:
    """Forum tag names derivable from a session's structured fields only."""
    names = ["Game"]
    mic = str(session.get("mic_preference") or "")
    if mic in {"required", "preferred"}:
        names.append("Mic")
    elif mic == "no_mic":
        names.append("No Mic")
    style = str(session.get("play_style") or "")
    if style == "competitive":
        names.append("Ranked")
    elif style in {"casual", "beginner", "any"}:
        names.append("Casual")
    try:
        capacity = int(session.get("capacity") or 0)
    except (TypeError, ValueError):
        capacity = 0
    if capacity > 0:
        names.append("Spots Full" if member_count >= capacity else "Spots Open")
    return names


def _clean(value: Any, *, limit: int) -> str:
    text = " ".join(
        "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
        .replace("@", "＠").split()
    )
    return discord.utils.escape_markdown(text)[:limit]


def forum_post_content(
    session: dict[str, Any], *, host_id: int, role: discord.Role | None,
    member_count: int = 1,
) -> str:
    game = _clean(session.get("game_name"), limit=80) or "Gaming"
    try:
        capacity = int(session.get("capacity") or 0)
    except (TypeError, ValueError):
        capacity = 0
    mic_label = {
        "required": "Mic required", "preferred": "Mic preferred",
        "no_mic": "No mic needed", "optional": "Mic optional",
    }.get(str(session.get("mic_preference") or ""), "Mic optional")
    style_label = {
        "competitive": "Ranked / competitive", "casual": "Casual",
        "beginner": "Beginner friendly", "any": "Any play style",
    }.get(str(session.get("play_style") or ""), "Casual")
    lines = []
    if role is not None:
        lines.append(f"<@&{int(role.id)}> — a new **{game}** group just opened up!")
    else:
        lines.append(f"🎮 A new **{game}** group just opened up!")
    lines.append(f"Host: <@{int(host_id)}> • {style_label} • {mic_label}")
    if capacity > 0:
        lines.append(f"Spots: {max(0, capacity - max(1, member_count))} of {capacity} still open")
    lines.append("Platform and region: ask the host in this post.")
    notes = _clean(session.get("notes"), limit=300)
    if notes:
        lines.append(notes)
    panel_channel = session.get("panel_channel_id")
    panel_message = session.get("panel_message_id")
    guild_id = session.get("guild_id")
    if panel_channel and panel_message and guild_id:
        lines.append(
            "Join from the group card: "
            f"https://discord.com/channels/{guild_id}/{panel_channel}/{panel_message}"
        )
    lines.append("Or tap **Find Players** on the LFG board in #find-players and pick **This Server**.")
    return "\n".join(lines)[:2000]


async def configured_forum(guild: Any) -> discord.ForumChannel | None:
    """The guild's configured LFG forum, or None when not set / not a forum."""
    if guild is None:
        return None
    try:
        cfg = await get_guild_config(int(guild.id))
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    settings = cfg.get("settings")
    row = cfg.get(CONFIG_KEY)
    if not isinstance(row, dict) and isinstance(settings, dict):
        row = settings.get(CONFIG_KEY)
    if not isinstance(row, dict):
        return None
    try:
        channel_id = int(str(row.get("channel_id") or "0"))
    except ValueError:
        return None
    if not channel_id:
        return None
    channel = guild.get_channel(channel_id)
    return channel if isinstance(channel, discord.ForumChannel) else None


async def publish_session_to_forum(
    guild: Any, session: dict[str, Any], *, host_id: int, member_count: int = 1,
) -> int | None:
    """Create the forum post for a session. Returns the thread ID or None.

    None means "not configured or could not post" — the caller turns that
    into a warning, never a failed session.
    """
    if not isinstance(session, dict) or session.get("privacy") != "public":
        return None
    forum = await configured_forum(guild)
    if forum is None:
        return None
    me = getattr(guild, "me", None)
    if me is None:
        return None
    perms = forum.permissions_for(me)
    if not (perms.view_channel and perms.send_messages_in_threads
            and perms.create_public_threads):
        return None
    role = game_role_for(guild, session.get("game_name"))
    wanted = forum_tag_names(session, member_count=member_count)
    available = {tag.name: tag for tag in forum.available_tags}
    applied = [available[name] for name in wanted if name in available][:5]
    game = _clean(session.get("game_name"), limit=60) or "Gaming"
    title = f"[{game}] — looking for players"[:100]
    content = forum_post_content(
        session, host_id=host_id, role=role, member_count=member_count,
    )
    mentions = discord.AllowedMentions(
        everyone=False, roles=[role] if role is not None else False,
        users=[discord.Object(id=int(host_id))], replied_user=False,
    )
    try:
        thread = await forum.create_thread(
            name=title, content=content, applied_tags=applied,
            allowed_mentions=mentions,
            reason="Community Hub session LFG forum post",
        )
    except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
        return None
    return int(thread.id)


def known_game_titles() -> Iterable[str]:
    return GAME_TITLES
