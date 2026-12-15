from __future__ import annotations

"""Daily Stoner Chat posts: a Question of the Day and a cannabis fun fact.

Opt-in per guild. When enabled, Dank Shield posts into the guild's configured
stoner-chat channel once a day each:

- Question of the Day at 11:00 AM America/New_York
- Cannabis fun fact at 4:20 PM America/New_York

Each post pings only the guild's "Notify: Stoner Chat" role, resolved through
the Community & Pings selector config (``community_pings_v2`` option key
``notify-stoner-chat``). It never pings @everyone. Content comes from fixed
in-code pools (no LLM) and rotates without repeating until a pool is
exhausted. Per-guild state (last posted date + next pool index per post type)
is persisted in guild config, and the state is claimed *before* sending, so a
restart can never double-post the same day's item.
"""

from dataclasses import dataclass
from datetime import datetime, time as dtime
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks

from .community_pings_service import parse_community_pings
from .globals import bot
from .guild_config import get_guild_config, upsert_guild_config

STONER_CHAT_SETTINGS_KEY = "stoner_chat"
STONER_CHAT_STATE_KEY = "stoner_chat_state"
STONER_CHAT_PING_OPTION_KEY = "notify-stoner-chat"

STONER_CHAT_TIMEZONE = ZoneInfo("America/New_York")

POST_TYPE_QOTD = "qotd"
POST_TYPE_FACT = "fact"
POST_TYPES = (POST_TYPE_QOTD, POST_TYPE_FACT)

QOTD_TIME = dtime(11, 0)
FACT_TIME = dtime(16, 20)
_POST_TIMES = {POST_TYPE_QOTD: QOTD_TIME, POST_TYPE_FACT: FACT_TIME}

# ---------------------------------------------------------------------------
# Content pools (fixed, no LLM). Rotated without repeats until exhausted.
# ---------------------------------------------------------------------------

QOTD_POOL: tuple[str, ...] = (
    "What's your all-time favorite munchie snack, and what makes it perfect?",
    "If you could name a strain after a song, what would you call it and why?",
    "What's the best movie to put on during a chill sesh with friends?",
    "What's your go-to sesh ritual — music first, snacks first, or something else?",
    "Would you rather explore a huge grow garden or a cozy little dispensary you've never visited?",
    "What album do you think sounds even better when you're just vibing and listening closely?",
    "What's a classic stoner comedy you can quote from memory?",
    "If your sesh crew were a band, what kind of music would you play?",
    "What's your favorite way to enjoy a lazy Sunday afternoon?",
    "Would you rather have unlimited snacks or unlimited playlists for a sesh?",
    "What's the most underrated munchie combo you've ever discovered?",
    "What strain name always makes you laugh when you see it on a menu?",
    "What's your dream road-trip destination for a scenic smoke-free nature hang (where it's legal to just enjoy the view)?",
    "What's one song that instantly puts you in a good mood?",
    "If you could grow any plant besides cannabis, what would you grow and why?",
    "What's your favorite rolling-paper, glass, or gear story — the piece with the most memories?",
    "Would you rather watch a sunset or a thunderstorm from a comfy porch?",
    "What's a nostalgic snack from your childhood that still hits today?",
    "What's the funniest thing that's ever happened during a sesh (keep it friendly)?",
    "What genre of music is your crew's sesh soundtrack most often?",
    "If you could design your perfect chill room, what's the first thing you'd add?",
    "What's your favorite stoner-friendly board game or video game to play with friends?",
    "Would you rather sesh at the beach, in the mountains, or in a backyard with string lights?",
    "What's a movie you watched once and now rewatch at least once a year?",
    "What's your go-to drink to keep next to the snacks?",
    "What have you learned from watching plants grow, even houseplants or a garden?",
    "What's the best concert or live music memory you have?",
    "If you could share a sesh playlist with the whole server, what's track one?",
    "Would you rather try a brand-new strain or stick with your trusted favorite?",
    "What's your favorite late-night food run order?",
    "What's a hobby you picked up that pairs perfectly with a relaxed evening?",
    "What old-school cartoon or show gives you instant nostalgia?",
    "What's one small thing that always makes a sesh feel more welcoming for new folks?",
    "If your favorite strain were a character in a movie, who would they be?",
    "What's your ideal way to celebrate a Friday night with good friends and good vibes?",
)

FACT_POOL: tuple[str, ...] = (
    "The scientific name for the cannabis plant is Cannabis sativa L.",
    "Hemp is cannabis bred for fiber, seed, and other industrial uses, with very low THC.",
    "Humans have cultivated hemp for thousands of years for rope, cloth, and paper.",
    "George Washington grew hemp at Mount Vernon in the 1700s.",
    "The word \"canvas\" is derived from the Latin word cannabis, reflecting hemp's historic use in sails and cloth.",
    "THC was isolated and identified in 1964 by chemist Raphael Mechoulam and colleagues in Israel.",
    "CBD was first isolated in 1940 by chemist Roger Adams and his team.",
    "The structure of CBD was fully clarified in 1963 by Raphael Mechoulam and Yuval Shvo.",
    "Anandamide, the first endocannabinoid discovered in the brain, was identified in 1992.",
    "The endocannabinoid system was characterized by researchers in the late 1980s and early 1990s.",
    "Cannabis plants are usually dioecious, meaning individual plants are typically male or female.",
    "The buds commonly harvested come from female cannabis plants.",
    "Terpenes are aromatic compounds found in cannabis and also in plants like lavender, pine, and citrus.",
    "Myrcene is a terpene also found in hops, lemongrass, and mangoes.",
    "Limonene is a terpene also found in lemon and orange peels.",
    "Pinene is a terpene also found in pine needles and rosemary.",
    "The terms indica and sativa originally described plants from different geographic regions.",
    "Colorado and Washington became the first U.S. states to legalize recreational cannabis in 2012.",
    "California became the first U.S. state to legalize medical cannabis with Proposition 215 in 1996.",
    "Uruguay became the first country to fully legalize recreational cannabis nationwide in 2013.",
    "Canada legalized recreational cannabis nationwide on October 17, 2018.",
    "The \"420\" term originated in 1971 with a group of San Rafael, California students nicknamed the Waldos.",
    "Hemp seeds are used as a food ingredient and to make hemp seed oil.",
    "Industrial hemp was made federally legal to grow in the U.S. under the Agriculture Improvement Act of 2018.",
    "The U.S. federal definition of hemp is cannabis with no more than 0.3% THC on a dry-weight basis.",
    "Cannabis is a member of the Cannabaceae family, which also includes hops.",
    "Hops, used in beer, are a close botanical relative of cannabis.",
    "The oldest known evidence of cannabis use by humans dates back thousands of years in Central and East Asia.",
    "The Chinese medical text tradition attributes early hemp descriptions to the legendary emperor Shen Nung around 2700 BCE.",
    "Cannabis pollen and seeds do not look the same: male plants produce pollen, female plants produce seeds when pollinated.",
    "Trichomes are the tiny, crystal-like glands on cannabis buds that produce cannabinoids and terpenes.",
    "Decarboxylation is the process where heat converts THCA in raw cannabis into THC.",
    "Raw cannabis plants mainly contain THCA rather than THC until heated or aged.",
    "Alaska legalized recreational cannabis by ballot measure in 2014, alongside Oregon.",
    "Vermont became the first U.S. state to legalize recreational cannabis through its legislature, in 2018.",
)

_POOLS = {POST_TYPE_QOTD: QOTD_POOL, POST_TYPE_FACT: FACT_POOL}

_POST_HEADERS = {
    POST_TYPE_QOTD: "🌿 **Question of the Day**",
    POST_TYPE_FACT: "🌿 **4:20 Fun Fact**",
}


def pool_for(post_type: str) -> tuple[str, ...]:
    return _POOLS[post_type]


# ---------------------------------------------------------------------------
# Config parsing (pure)
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        clean = value.strip().lower()
        if clean in {"1", "true", "yes", "on"}:
            return True
        if clean in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


@dataclass(frozen=True)
class StonerChatSettings:
    enabled: bool = False
    channel_id: int = 0


def parse_stoner_chat_settings(config: Mapping[str, Any]) -> StonerChatSettings:
    """Read the per-guild ``stoner_chat`` settings blob. Default: disabled."""
    raw = config.get(STONER_CHAT_SETTINGS_KEY) if isinstance(config, Mapping) else None
    if not isinstance(raw, Mapping):
        return StonerChatSettings()
    return StonerChatSettings(
        enabled=_safe_bool(raw.get("enabled"), False),
        channel_id=_safe_int(raw.get("channel_id"), 0),
    )


def resolve_stoner_chat_role_id(config: Mapping[str, Any]) -> int:
    """Resolve the Notify: Stoner Chat role from the selector config.

    Reads the ``community_pings_v2`` option keyed ``notify-stoner-chat``.
    Returns 0 when the option is absent or disabled -- callers must treat 0
    as "not configured" and skip posting rather than guessing a role.
    """
    try:
        parsed = parse_community_pings(config)
    except Exception:
        return 0
    for option in parsed.options:
        if option.key == STONER_CHAT_PING_OPTION_KEY and option.enabled:
            return int(option.role_id)
    return 0


# ---------------------------------------------------------------------------
# State + scheduling (pure)
# ---------------------------------------------------------------------------


def parse_stoner_chat_state(config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize the persisted per-guild posting state.

    Shape: ``{post_type: {"date": "YYYY-MM-DD", "next_index": int}}``.
    """
    raw = config.get(STONER_CHAT_STATE_KEY) if isinstance(config, Mapping) else None
    state: dict[str, dict[str, Any]] = {}
    for post_type in POST_TYPES:
        entry = raw.get(post_type) if isinstance(raw, Mapping) else None
        if isinstance(entry, Mapping):
            state[post_type] = {
                "date": str(entry.get("date") or ""),
                "next_index": max(0, _safe_int(entry.get("next_index"), 0)),
            }
        else:
            state[post_type] = {"date": "", "next_index": 0}
    return state


def due_pool_index(
    post_type: str,
    state: Mapping[str, Mapping[str, Any]],
    now: datetime,
) -> Optional[int]:
    """Return the pool index to post for ``post_type`` at ``now``, or None.

    A post is due when the local (America/New_York) time has reached the
    post type's slot and that type has not already been posted today.
    The index rotates via the persisted ``next_index`` so pool items never
    repeat until the pool is exhausted.
    """
    slot = _POST_TIMES[post_type]
    local = now.astimezone(STONER_CHAT_TIMEZONE)
    if local.time() < slot:
        return None
    entry = state.get(post_type) or {}
    if str(entry.get("date") or "") == local.date().isoformat():
        return None
    pool = _POOLS[post_type]
    return max(0, _safe_int(entry.get("next_index"), 0)) % len(pool)


def advance_state(
    state: Mapping[str, Mapping[str, Any]],
    post_type: str,
    index: int,
    today: str,
) -> dict[str, dict[str, Any]]:
    """Return a new state blob with ``post_type`` claimed for ``today``."""
    new_state = {
        key: {"date": str(value.get("date") or ""), "next_index": max(0, _safe_int(value.get("next_index"), 0))}
        for key, value in state.items()
    }
    for post_type_key in POST_TYPES:
        new_state.setdefault(post_type_key, {"date": "", "next_index": 0})
    new_state[post_type] = {"date": today, "next_index": int(index) + 1}
    return new_state


def build_post_content(post_type: str, index: int, role_id: int) -> str:
    pool = _POOLS[post_type]
    body = pool[int(index) % len(pool)]
    return f"<@&{int(role_id)}>\n{_POST_HEADERS[post_type]}\n{body}"


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------


async def post_stoner_chat_post(
    guild: discord.Guild,
    post_type: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[int]:
    """Post one due Stoner Chat item for ``guild``; return the message id.

    Returns None (no-op) when the guild has the feature disabled, has no
    channel configured, has no Notify: Stoner Chat role in its selector
    config, the channel is missing, or the post is not due yet today.
    State is claimed in guild config before sending so a crash or restart
    between claim and send can never produce a duplicate post.
    """
    if post_type not in _POOLS:
        raise ValueError(f"unknown stoner chat post type: {post_type!r}")
    moment = now or datetime.now(STONER_CHAT_TIMEZONE)
    local = moment.astimezone(STONER_CHAT_TIMEZONE)

    config = await get_guild_config(int(guild.id), refresh=True)
    settings = parse_stoner_chat_settings(config)
    if not settings.enabled or settings.channel_id <= 0:
        return None
    role_id = resolve_stoner_chat_role_id(config)
    if role_id <= 0:
        print(
            f"⚠️ stoner_chat: guild={guild.id} has no enabled "
            f"{STONER_CHAT_PING_OPTION_KEY!r} selector option; skipping {post_type}"
        )
        return None

    state = parse_stoner_chat_state(config)
    index = due_pool_index(post_type, state, local)
    if index is None:
        return None

    channel = guild.get_channel(settings.channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(settings.channel_id)
        except Exception as exc:
            print(
                f"⚠️ stoner_chat: guild={guild.id} channel={settings.channel_id} "
                f"unreachable error={type(exc).__name__}"
            )
            return None
    if not hasattr(channel, "send"):
        return None

    # Claim today's slot before sending: restart-safe, never double-posts.
    claimed = advance_state(state, post_type, index, local.date().isoformat())
    await upsert_guild_config(int(guild.id), {STONER_CHAT_STATE_KEY: claimed})

    message = await channel.send(
        build_post_content(post_type, index, role_id),
        allowed_mentions=discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=int(role_id))],
            replied_user=False,
        ),
    )
    print(
        f"✅ stoner_chat: posted {post_type} guild={guild.id} "
        f"channel={settings.channel_id} message={message.id} index={index}"
    )
    return int(message.id)


async def run_stoner_chat_for_guild(guild: discord.Guild) -> list[int]:
    """Post every currently-due Stoner Chat item for one guild."""
    posted: list[int] = []
    for post_type in POST_TYPES:
        try:
            message_id = await post_stoner_chat_post(guild, post_type)
        except Exception as exc:
            print(
                f"⚠️ stoner_chat: {post_type} failed guild={guild.id} "
                f"error={type(exc).__name__}"
            )
            continue
        if message_id is not None:
            posted.append(message_id)
    return posted


@tasks.loop(minutes=5)
async def stoner_chat_daily_loop() -> None:
    for guild in list(bot.guilds):
        await run_stoner_chat_for_guild(guild)


@stoner_chat_daily_loop.before_loop
async def _before_stoner_chat_loop() -> None:
    await bot.wait_until_ready()


@bot.listen("on_ready")
async def _start_stoner_chat_loop() -> None:
    if stoner_chat_daily_loop.is_running():
        return
    try:
        stoner_chat_daily_loop.start()
        print("✅ stoner_chat: daily QOTD / fun-fact loop started")
    except RuntimeError:
        pass


__all__ = [
    "FACT_POOL",
    "FACT_TIME",
    "POST_TYPE_FACT",
    "POST_TYPE_QOTD",
    "QOTD_POOL",
    "QOTD_TIME",
    "STONER_CHAT_PING_OPTION_KEY",
    "STONER_CHAT_SETTINGS_KEY",
    "STONER_CHAT_STATE_KEY",
    "StonerChatSettings",
    "advance_state",
    "build_post_content",
    "due_pool_index",
    "parse_stoner_chat_settings",
    "parse_stoner_chat_state",
    "pool_for",
    "post_stoner_chat_post",
    "resolve_stoner_chat_role_id",
    "run_stoner_chat_for_guild",
    "stoner_chat_daily_loop",
]
