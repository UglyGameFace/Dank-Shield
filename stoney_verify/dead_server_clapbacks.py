from __future__ import annotations

"""Dead Server Clapbacks: snippy auto-replies to "dead server" complaints.

A member who calls the server/chat dead gets one short reply, in the spirit
of: people have lives, this community is being built from a small friend
group, and a server cannot stay busy 24/7 if everyone leaves the moment a
voice channel is quiet -- especially when they never pinged the server's
sesh/stoner role first.

Design notes:

- The listener is deliberately cheap. Message text is matched locally first;
  guild config is only loaded after a textual match, so ordinary chat never
  pays a config read for this feature.
- The feature is DEFAULT OFF per guild (``dead_server_clapbacks_enabled``).
- Replies tag the complainer: the text leads with their ``<@id>`` mention
  and ``allowed_mentions`` permits exactly that one user, so the tag
  notifies them. Role mentions never ping -- the ping-role lines render
  the role *name* as plain text (``@Stoners``), and roles/everyone are
  excluded from ``allowed_mentions``.
- Cooldowns are in-process (per channel and per user), matching the other
  lightweight community runtimes. A restart simply resets them.
- A member who joined within the last 24 hours gets the new-joiner lines
  only: "you just got here" is the most specific fact about them, so it
  wins over every other category, including DIDNT_PING.
- Receipts + escalation: every actual fire increments a durable per-user
  complaint count stored in guild config under
  ``dead_server_clapback_stats`` (written with the guild-config
  compare-and-swap, in-memory fallback on any storage failure). The
  count tiers the reply: 1 = normal rotation, 2 = REPEAT, 3+ = CHRONIC.
  Tier lines may state measured receipts -- the complainer's days since
  their last observed non-complaint message, and how many distinct
  people typed in the channel in the last 15 minutes (both tracked
  in-memory by this listener; unknown after a restart, and a template
  needing an unknown fact is skipped, never guessed).
"""

import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional

import discord

from .community_pings_service import parse_community_pings, toke_role_ids
from .guild_config import compare_and_swap_guild_config_key, get_guild_config


ENABLED_KEY = "dead_server_clapbacks_enabled"
PING_ROLE_KEY = "clapback_ping_role_id"
CHANNEL_COOLDOWN_KEY = "dead_server_clapback_channel_cooldown_seconds"
USER_COOLDOWN_KEY = "dead_server_clapback_user_cooldown_seconds"
LINES_KEY = "dead_server_clapback_lines"
STATS_KEY = "dead_server_clapback_stats"
STATS_WRITE_SOURCE = "dead_server_clapbacks_stats"
STATS_MAX_USERS = 200
STATS_CAS_ATTEMPTS = 3

DEFAULT_CHANNEL_COOLDOWN_SECONDS = 10 * 60
DEFAULT_USER_COOLDOWN_SECONDS = 60 * 60
MAX_CHANNEL_COOLDOWN_SECONDS = 24 * 60 * 60
MAX_USER_COOLDOWN_SECONDS = 7 * 24 * 60 * 60

CATEGORY_DIDNT_PING = "didnt_ping"
CATEGORY_LIVES = "lives"
CATEGORY_ORIGINS = "origins"
CATEGORY_VC_PARADOX = "vc_paradox"
CATEGORY_GENERIC = "generic"
CATEGORY_NEW_JOINER = "new_joiner"
CATEGORY_REPEAT = "repeat"
CATEGORY_CHRONIC = "chronic"
CATEGORIES = (
    CATEGORY_DIDNT_PING,
    CATEGORY_LIVES,
    CATEGORY_ORIGINS,
    CATEGORY_VC_PARADOX,
    CATEGORY_GENERIC,
    CATEGORY_NEW_JOINER,
    CATEGORY_REPEAT,
    CATEGORY_CHRONIC,
)

# Receipt windows for the in-memory observations this listener keeps.
RECENT_TYPERS_WINDOW_SECONDS = 15 * 60
# Conversation-context window for the ambiguous-match guard.
RECENT_TEXT_WINDOW_SECONDS = 10 * 60
SAME_AUTHOR_CONTINUATION_SECONDS = 2 * 60
_CHANNEL_TOPIC_RECENT_ENTRIES = 6
_RECENT_TEXTS_PER_CHANNEL_CAP = 20
_RECENT_TEXT_MAX_CHARS = 500
DAYS_AWAY_MIN_SECONDS = 2 * 24 * 60 * 60
_LAST_SEEN_CAP = 2000
_RECENT_CHANNELS_CAP = 500
_RECENT_TYPERS_PER_CHANNEL_CAP = 200

# A member whose join is younger than this is a "new joiner": if they
# immediately call the server dead, only the new-joiner lines are eligible.
NEW_JOINER_WINDOW = timedelta(hours=24)

# Built-in lines, verbatim in Felix's voice. ``@Stoners`` is intentional
# plain text: replies are sent with mentions disabled, and the name is
# swapped for the guild's configured ping-role name at render time.
BUILTIN_LINES: dict[str, tuple[str, ...]] = {
    CATEGORY_DIDNT_PING: (
        "dead? you didn't even ping @Stoners. can't complain about an empty room you never knocked on 💀",
        "the @Stoners role is RIGHT there. you typed 'dead server' instead of using it. interesting choice",
        "nobody got pinged, nobody got invited, but somehow the server's the problem. ok",
        "you had a whole @Stoners role and chose to complain to the void instead. bold strategy",
        "pinging exists. it's free. it's right there. but 'dead server' felt better huh",
        "no ping, no invite, no effort — just vibes and a complaint. noted",
    ),
    CATEGORY_LIVES: (
        "it's called people having jobs. and lives. and sleep schedules. wild concept",
        "people are at work, asleep, or high on their own couch. the server is fine",
        "not everyone can be in VC 24/7. some of us touch grass professionally",
        "it's a weekday. people have shifts. the server isn't dead, it's employed",
        "some people are at work. some are asleep. some are just high and staring at the wall. all valid",
        "adults have bedtimes and bills. the chat will survive a quiet hour",
    ),
    CATEGORY_ORIGINS: (
        "this server started as 6 friends in a group chat. SIX. growth takes a minute, relax",
        "we're building this from a friend group of 6. empires weren't built in a day either",
        "6 friends started this. every big server started somewhere small too",
        "we went from a group chat of 6 to this. that's not dead, that's growing",
        "rome wasn't built in a day and it definitely wasn't built by people typing 'dead' in chat",
    ),
    CATEGORY_VC_PARADOX: (
        "everyone wants a packed VC but nobody wants to be the first one in it. be the first one in it",
        "you sat in VC for 40 seconds, saw it empty, and left. you are the reason it's empty 😭",
        "a server can't be poppin 24/7 if everybody bounces the second it's quiet. that's just math",
        "VC is empty because everyone checks, sees it empty, and leaves. you're everyone in this story",
        "stay in VC for more than a minute and watch what happens. people join people, not empty rooms",
        "you want a full VC? sit in one. you're the content you're waiting for",
    ),
    CATEGORY_GENERIC: (
        "saying 'dead server' while actively typing in the server is crazy work",
        "chat's not dead, it's just not performing on demand. start something",
        "when's the last time YOU started a conversation in here? asking for the server",
        "dead? you're literally talking in it right now. that's called a conversation",
        "chat moves when someone says something worth answering. be that someone",
        "calling the server dead every day isn't helping it live. post something instead",
    ),
    CATEGORY_NEW_JOINER: (
        "you've been here 4 minutes and you're already leaving a yelp review. incredible",
        "you just joined. you haven't even seen the server yet and it's dead? ok",
        "walked in 2 minutes ago and declared the party over. stay awhile, you ARE the party",
        "brand new and already complaining. at least look around first, damn",
    ),
    CATEGORY_REPEAT: (
        "'dead server' count for you: {count}. conversations started by you: still 0",
        "back again with 'dead server'? that's {count} now. starting a conversation is also an option",
        "your last message in here was {days_away} days ago and it's 'dead server'. YOU are the quiet part 💀",
        "{recent_typers} people just typed in here in the last 15 minutes. dead to who, exactly?",
        "second verse, same as the first. say something worth answering and watch it come alive",
    ),
    CATEGORY_CHRONIC: (
        "that's {count} 'dead server' complaints now. it's your whole personality in here at this point",
        "your last message in here was {days_away} days ago, but sure, the SERVER is the inactive one",
        "{recent_typers} people typed in here in the last 15 minutes and you still typed 'dead'. incredible scenes",
        "at {count} complaints the server gets a restraining order. start a conversation instead",
        "you've spent more time declaring this server dead than actually talking in it. {count} declarations and counting",
    ),
}

_RUNTIME_ATTR = "_dank_dead_server_clapback_runtime"

_ALLOWED_CHANNEL_TYPES = frozenset(
    {
        discord.ChannelType.text,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    }
)
_THREAD_TYPES = frozenset(
    {
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    }
)


def _log(message: str) -> None:
    try:
        print(f"dead_server_clapbacks: {message}", flush=True)
    except Exception:
        pass


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


# ---------------------------------------------------------------------------
# Matcher
# ---------------------------------------------------------------------------

_EXPLICIT_SUBJECT_PATTERNS = (
    # "dead server / dead chat / dead vc" (and the "ded" spellings)
    re.compile(r"\b(?:dead|ded)\s+(?:server|chat|vc)\b"),
    # "server dead", "server is dead", "server's dead", "server is so dead",
    # "chat dead", "vc is ded", ...
    re.compile(
        r"\b(?:server|chat|vc)(?:'s|\s+is(?:\s+(?:so|really|super))?|\s+(?:so|really|super))?\s+(?:dead|ded)\b"
    ),
    # "this place is dead" / "place is dead" / "this place dead"
    re.compile(r"\b(?:this\s+)?place\s+(?:is\s+)?(?:so\s+)?(?:dead|ded)\b"),
    # Slang subjects: "ts" (this shit) and "this shit / this shii", with or
    # without "is": "ts dead", "ts shii dead", "this shit is ded", ...
    re.compile(
        r"\bts\s+(?:(?:shii|shit)\s+)?(?:is\s+)?(?:so\s+)?(?:dead|ded)\b"
    ),
    re.compile(
        r"\bthis\s+(?:shit|shii)\s+(?:is\s+)?(?:so\s+)?(?:dead|ded)\b"
    ),
)

# Pronoun subjects: "it's so fucking dead rn", "it's dead",
# "this is so dead", "that is dead". A copula ('s/is/was) or at
# least one intensifier is REQUIRED between the pronoun and
# dead|ded, so the attributive sense ("this dead battery",
# "that dead plant") never fires -- that member is talking about
# a thing, not the server. The trailing lookahead keeps the
# intensifier sense ("this is dead serious") from firing.
# Kept separate from the explicit-subject patterns above: a pronoun
# match is AMBIGUOUS (it can refer to anything in the conversation),
# so the runtime's context guard may suppress it; an explicit
# server/chat/vc subject always fires.
_PRONOUN_SUBJECT_PATTERN = re.compile(
    r"\b(?:it|this|that)(?:'s|\s+is|\s+was|\s+(?:so|really|super|fucking|fuckin|hella))\s+"
    r"(?:(?:so|really|super|fucking|fuckin|hella)\s+)*"
    r"(?:dead|ded)\b"
    r"(?!\s+(?:serious|tired|ass|wrong|right|set)\b)"
)

_SUBJECT_PATTERNS = _EXPLICIT_SUBJECT_PATTERNS + (_PRONOUN_SUBJECT_PATTERN,)

_STANDALONE_PATTERNS = (
    re.compile(r"\b(?:dead|ded)\s+(?:af|asf|asl)\b"),
    re.compile(r"\b(?:dead|ded)\s+as\s+hell\b"),
    re.compile(r"\b(?:dead|ded)\s+in\s+here\b"),
    # "dead rn" / "ded rn" -- a bare right-now complaint.
    re.compile(r"\b(?:dead|ded)\s+rn\b"),
    # Intensifier-led bare complaints: "so fucking dead rn",
    # "fucking dead rn", "so dead rn". Same intensifier-sense guard
    # as the pronoun-subject pattern.
    re.compile(
        r"\b(?:so|fucking|fuckin|really|super)(?:\s+(?:so|fucking|fuckin|really|super))*\s+"
        r"(?:dead|ded)(?:\s+rn)?\b"
        r"(?!\s+(?:serious|tired|ass|wrong|right|set)\b)"
    ),
)

# Slang / unrelated uses that must veto the *standalone* patterns. Subject
# patterns ("server is dead") still win when both appear in one message.
# The first-person entries are the laughing sense of the slang: "i'm dead
# af" / "that got me dead" means something was funny, not that the server
# is quiet -- roasting that would be a false hit.
_EXCLUSION_PATTERN = re.compile(
    r"\bdeadass\b|\bdead\s+ass\b|\bdrop\s+dead\b|\bdead\s+tired\b"
    r"|\bi'?m\s+(?:so\s+)?(?:dead|ded)\b"
    r"|\b(?:got|had|has|gets)\s+me\s+(?:dead|ded)\b"
    r"|\bf(?:ell|allen)\s+(?:dead|ded)\b"
    r"|\b(?:dead|ded)\s+(?:af|asf|asl)\s+funny\b"
    # A dead *thing*, not a dead server: "my phone is dead rn",
    # "the battery is dead". Vetoes the standalone patterns (e.g.
    # "dead rn") for device/thing subjects; server/chat/vc subjects
    # are not in this list, so real complaints are untouched.
    r"|\b(?:phone|battery|car|plant|laptop|controller|mic|headset|keyboard|mouse)\s+(?:is|'s)\s+(?:so\s+)?(?:dead|ded)\b"
)


def normalize_message_text(content: Any) -> str:
    text = str(content or "").replace("’", "'").replace("‘", "'").lower()
    return " ".join(text.split())


MATCH_EXPLICIT = "explicit"
MATCH_AMBIGUOUS = "ambiguous"


def match_kind(content: Any) -> Optional[str]:
    """Classify a dead-server match: ``explicit``, ``ambiguous`` or None.

    EXPLICIT matches name the server/chat/vc/place (or the ts/this-shit
    slang subjects) in the message itself -- they always fire.
    AMBIGUOUS matches come only from the pronoun pattern ("it's dead")
    or the standalone patterns ("dead rn"): they can just as easily be
    about something else in the conversation, so the runtime's context
    guard may suppress them. Context-free verdicts are unchanged:
    ``matches_dead_server_complaint`` is exactly ``match_kind(...) is
    not None``.
    """
    text = normalize_message_text(content)
    if not text or ("dead" not in text and "ded" not in text):
        return None
    if any(pattern.search(text) for pattern in _EXPLICIT_SUBJECT_PATTERNS):
        return MATCH_EXPLICIT
    if _PRONOUN_SUBJECT_PATTERN.search(text):
        return MATCH_AMBIGUOUS
    if _EXCLUSION_PATTERN.search(text):
        return None
    if any(pattern.search(text) for pattern in _STANDALONE_PATTERNS):
        return MATCH_AMBIGUOUS
    return None


def matches_dead_server_complaint(content: Any) -> bool:
    """Return True when the text is a "this server/chat is dead" complaint."""
    return match_kind(content) is not None


# ---------------------------------------------------------------------------
# Conversation-context guard (ambiguous matches only)
# ---------------------------------------------------------------------------
#
# The guard is organised by REFERENT, not by topic: the question is
# never "is this about a phone?" but "does the conversation establish
# that 'it' points at something other than this server?" The phone in
# the original report was one example of that general rule, not the
# rule itself. Three signals, strongest first:
#
# 1. REPLY REFERENT -- an ambiguous message that is a reply points at
#    the referenced message. Suppress unless that message is itself
#    about the server/chat/vc/community. No topic list involved.
# 2. SAME-AUTHOR CONTINUATION -- if the author's own immediately
#    preceding message(s) (short window) are a substantive statement
#    about a thing/situation that is not the server, their "it's dead"
#    continues their own thought. "Establishes a subject" is detected
#    generally (a substantive statement), not by topic vocabulary.
# 3. CHANNEL TOPIC -- if the last few messages from several people
#    clearly revolve around one non-server topic, an ambiguous match
#    most likely belongs to that conversation. The word lists below
#    are EXAMPLES of topic categories (devices, vehicles, games,
#    people, pets/plants, appliances, body/health, money, work
#    objects, weather, food, ...) -- a broad, extensible signal set,
#    never the definition of what counts as a topic. Rules 1 and 2
#    need no list at all and carry most of the weight.
#
# Empty/unknown context never suppresses, and a server-topic signal
# anywhere relevant vetoes suppression at every level.

_SERVER_TOPIC_PATTERN = re.compile(
    r"\b(?:server|chat|vc|sesh|voice|community|discord|channel|members)\b"
)

_TOPIC_CATEGORY_PATTERNS: dict[str, Any] = {
    "device": re.compile(
        r"\b(?:phone|battery|charging|charger|iphone|android|samsung|pixel"
        r"|screen|laptop|computer|keyboard|mouse|headset|controller|mic"
        r"|wifi|wi-fi|router|tablet|monitor|printer)\b"
    ),
    "vehicle": re.compile(
        r"\b(?:car|truck|alternator|starter|engine|tire|tyre|brake|brakes"
        r"|transmission|motorcycle|motorbike|van|suv|jeep)\b"
    ),
    "game": re.compile(
        r"\b(?:game|lobby|matchmaking|ranked|valorant|minecraft|fortnite"
        r"|xbox|playstation|ps5|steam|boss|raid|quest|level|spawn)\b"
    ),
    "pet_or_plant": re.compile(
        r"\b(?:dog|cat|puppy|kitten|fish|hamster|plant|plants|flower"
        r"|flowers|garden|leaves|soil|tree|grass|lawn)\b"
    ),
    "appliance_or_home": re.compile(
        r"\b(?:fridge|oven|washer|dryer|dishwasher|heater|furnace|sink"
        r"|toilet|doorbell|mower|boiler|freezer|stove)\b"
    ),
    "body_or_health": re.compile(
        r"\b(?:headache|stomach|tooth|dentist|doctor|sick|fever|pain"
        r"|knee|ankle|cold|flu|cough)\b"
    ),
    "money": re.compile(
        r"\b(?:rent|bill|bills|payment|bank|loan|paycheck|price|ticket"
        r"|taxes|budget|invoice)\b"
    ),
    "work": re.compile(
        r"\b(?:shift|boss|meeting|email|report|deadline|project|client"
        r"|manager|office|homework|exam|class)\b"
    ),
    "weather": re.compile(
        r"\b(?:rain|snow|storm|heat|wind|thunder|lightning|hurricane"
        r"|tornado|freezing)\b"
    ),
    "food": re.compile(
        r"\b(?:pizza|burger|cooking|recipe|dinner|lunch|breakfast|coffee"
        r"|beer|bbq|tacos|sushi)\b"
    ),
}

_FILLER_TEXTS = frozenset(
    {
        "lol", "lmao", "lmfao", "yeah", "yea", "yes", "no", "ok", "okay",
        "nice", "damn", "wow", "bruh", "fr", "true", "same", "this",
        "that", "it", "haha", "hahaha", "gg", "rip", "oof", "hmm",
    }
)


def message_is_server_topic(content: Any) -> bool:
    """True when a text is about the server/chat/vc/community itself."""
    text = normalize_message_text(content)
    return bool(text and _SERVER_TOPIC_PATTERN.search(text))


def establishes_subject(content: Any) -> bool:
    """True when a text is a substantive statement about something.

    Deliberately topic-free: a real sentence (a few words, some
    substance, not a filler reaction like "lol" or "yeah") establishes
    that its author was talking about *something*. Combined with the
    absence of a server-topic signal, that is enough for the
    same-author continuation rule.
    """
    text = normalize_message_text(content)
    if not text or text in _FILLER_TEXTS:
        return False
    words = [word for word in text.split() if any(ch.isalpha() for ch in word)]
    if len(words) < 3:
        return False
    return sum(ch.isalpha() for ch in text) >= 10


def topic_categories(content: Any) -> frozenset:
    """Example-category signals present in one text (signal set only)."""
    text = normalize_message_text(content)
    if not text:
        return frozenset()
    return frozenset(
        name
        for name, pattern in _TOPIC_CATEGORY_PATTERNS.items()
        if pattern.search(text)
    )


def shared_non_server_topic(entries: Any) -> bool:
    """True when (author_id, text) entries revolve around one topic.

    One example-category must appear in at least two entries from at
    least two different authors, and no entry may carry a server-topic
    signal. Empty input is False -- unknown context never suppresses.
    """
    rows = [(int(author or 0), str(text or "")) for author, text in (entries or ())]
    if len(rows) < 2:
        return False
    if any(message_is_server_topic(text) for _author, text in rows):
        return False
    counts: dict[str, int] = {}
    authors: dict[str, set] = {}
    for author, text in rows:
        for category in topic_categories(text):
            counts[category] = counts.get(category, 0) + 1
            authors.setdefault(category, set()).add(author)
    return any(
        counts[category] >= 2 and len(authors[category]) >= 2 for category in counts
    )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def resolve_ping_role_id(config: Mapping[str, Any]) -> int:
    """Resolve the guild's stoner/sesh ping role without ever guessing.

    Precedence: the clapback-specific override, the legacy Stoners role,
    the Community & Pings toke roles, then the legacy sesh ping role.
    Returns 0 when nothing is configured -- DIDNT_PING lines are then
    skipped entirely.
    """
    explicit = _safe_int(config.get(PING_ROLE_KEY), 0)
    if explicit > 0:
        return explicit
    stoner = _safe_int(config.get("stoner_role_id"), 0)
    if stoner > 0:
        return stoner
    try:
        parsed = parse_community_pings(config)
        starter, notify = toke_role_ids(parsed, config)
        if starter > 0:
            return int(starter)
        if notify > 0:
            return int(notify)
    except Exception:
        pass
    return _safe_int(config.get("sesh_ping_role_id"), 0)


def _custom_lines(raw: Any) -> dict[str, tuple[str, ...]]:
    """Parse the optional guild override for reply lines.

    Accepts ``{category: [lines]}`` or a flat list (treated as GENERIC).
    A non-empty custom list replaces the built-ins for that category only.
    """
    out: dict[str, tuple[str, ...]] = {}

    def clean(items: Any) -> tuple[str, ...]:
        if not isinstance(items, (list, tuple)):
            return ()
        lines = []
        for item in items:
            text = " ".join(str(item or "").split()).strip()
            if text:
                lines.append(text[:500])
            if len(lines) >= 25:
                break
        return tuple(lines)

    if isinstance(raw, Mapping):
        for category in CATEGORIES:
            lines = clean(raw.get(category))
            if lines:
                out[category] = lines
    elif isinstance(raw, (list, tuple)):
        lines = clean(raw)
        if lines:
            out[CATEGORY_GENERIC] = lines
    return out


def parse_clapback_stats(raw: Any) -> dict[str, Any]:
    """Normalize the durable stats blob: {"users": {uid: {...}}, "total": int}.

    Tolerant by design -- a malformed blob reads as empty rather than
    breaking the runtime; the next successful CAS write replaces it.
    """
    users: dict[str, dict[str, Any]] = {}
    total = 0
    if isinstance(raw, Mapping):
        total = max(0, _safe_int(raw.get("total"), 0))
        raw_users = raw.get("users")
        if isinstance(raw_users, Mapping):
            for key, entry in raw_users.items():
                uid = _safe_int(key, 0)
                if uid <= 0 or not isinstance(entry, Mapping):
                    continue
                users[str(uid)] = {
                    "count": max(0, _safe_int(entry.get("count"), 0)),
                    "last_at": str(entry.get("last_at") or ""),
                }
    return {"users": users, "total": total}


def stats_user_count(stats: Mapping[str, Any], user_id: int) -> int:
    users = stats.get("users") if isinstance(stats, Mapping) else None
    if isinstance(users, Mapping):
        entry = users.get(str(int(user_id)))
        if isinstance(entry, Mapping):
            return max(0, _safe_int(entry.get("count"), 0))
    return 0


def build_updated_stats(
    stats: Mapping[str, Any], user_id: int, *, last_at: str
) -> tuple[dict[str, Any], int]:
    """Return (new blob, this user's new count) with one fire added.

    Prunes to at most ``STATS_MAX_USERS`` users, dropping the lowest
    counts first and, among equals, the oldest ``last_at``.
    """
    normalized = parse_clapback_stats(stats)
    users: dict[str, dict[str, Any]] = dict(normalized["users"])
    uid = str(int(user_id))
    new_count = stats_user_count(normalized, user_id) + 1
    users[uid] = {"count": new_count, "last_at": str(last_at or "")}
    if len(users) > STATS_MAX_USERS:
        def prune_rank(item: tuple[str, dict[str, Any]]) -> tuple[int, str, str]:
            entry = item[1]
            return (
                _safe_int(entry.get("count"), 0),
                str(entry.get("last_at") or ""),
                item[0],
            )

        keep = sorted(users.items(), key=prune_rank, reverse=True)[:STATS_MAX_USERS]
        users = dict(keep)
    return {"users": users, "total": int(normalized["total"]) + 1}, new_count


@dataclass(frozen=True)
class ClapbackConfig:
    enabled: bool = False
    ping_role_id: int = 0
    channel_cooldown_seconds: int = DEFAULT_CHANNEL_COOLDOWN_SECONDS
    user_cooldown_seconds: int = DEFAULT_USER_COOLDOWN_SECONDS
    lines: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    stats: Mapping[str, Any] = field(default_factory=dict)

    def lines_for(self, category: str) -> tuple[str, ...]:
        return tuple(self.lines.get(category) or BUILTIN_LINES.get(category) or ())

    @property
    def stats_total(self) -> int:
        return max(0, _safe_int(self.stats.get("total"), 0)) if self.stats else 0


def parse_clapback_config(config: Optional[Mapping[str, Any]]) -> ClapbackConfig:
    source: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    channel_cooldown = _safe_int(
        source.get(CHANNEL_COOLDOWN_KEY), DEFAULT_CHANNEL_COOLDOWN_SECONDS
    )
    user_cooldown = _safe_int(source.get(USER_COOLDOWN_KEY), DEFAULT_USER_COOLDOWN_SECONDS)
    return ClapbackConfig(
        enabled=_safe_bool(source.get(ENABLED_KEY), False),
        ping_role_id=resolve_ping_role_id(source),
        channel_cooldown_seconds=max(
            0, min(int(channel_cooldown), MAX_CHANNEL_COOLDOWN_SECONDS)
        ),
        user_cooldown_seconds=max(0, min(int(user_cooldown), MAX_USER_COOLDOWN_SECONDS)),
        lines=_custom_lines(source.get(LINES_KEY)),
        stats=parse_clapback_stats(source.get(STATS_KEY)),
    )


# ---------------------------------------------------------------------------
# Line selection
# ---------------------------------------------------------------------------


def message_mentions_ping_role(message: Any, role_id: int) -> bool:
    rid = int(role_id or 0)
    if rid <= 0:
        return False
    for role in getattr(message, "role_mentions", None) or ():
        if _safe_int(getattr(role, "id", 0), 0) == rid:
            return True
    content = str(getattr(message, "content", "") or "")
    return f"<@&{rid}>" in content


def is_new_joiner(author: Any, *, now: Optional[datetime] = None) -> bool:
    """True when the author's guild join is within ``NEW_JOINER_WINDOW``.

    Reads ``joined_at`` off the member object (discord.py ``Member``).
    A missing/None ``joined_at`` (uncached or partial member) is NOT a
    new joiner -- category selection then behaves exactly as before.
    """
    joined_at = getattr(author, "joined_at", None)
    if joined_at is None:
        return False
    moment = now or datetime.now(timezone.utc)
    try:
        if joined_at.tzinfo is None:
            joined_at = joined_at.replace(tzinfo=timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return timedelta(0) <= moment - joined_at <= NEW_JOINER_WINDOW
    except Exception:
        return False


def eligible_categories(
    *,
    ping_role_id: int,
    did_ping: bool,
    new_joiner: bool = False,
) -> tuple[str, ...]:
    """Categories a reply may draw from for this triggering message.

    A new joiner (joined within ``NEW_JOINER_WINDOW``) draws ONLY from
    NEW_JOINER -- being brand new is the most specific fact and wins
    over everything else. Otherwise DIDNT_PING is only eligible when a
    ping role is configured AND the complainer did not use it -- the
    whole point of those lines.
    """
    if new_joiner:
        return (CATEGORY_NEW_JOINER,)
    categories: list[str] = []
    if int(ping_role_id or 0) > 0 and not did_ping:
        categories.append(CATEGORY_DIDNT_PING)
    categories.extend(
        (CATEGORY_LIVES, CATEGORY_ORIGINS, CATEGORY_VC_PARADOX, CATEGORY_GENERIC)
    )
    return tuple(categories)


_PLACEHOLDER_PATTERN = re.compile(r"\{(count|days_away|recent_typers)\}")


def _line_facts(
    *, count: int, days_away: Optional[int], recent_typers: Optional[int]
) -> dict[str, int]:
    facts: dict[str, int] = {"count": int(count)}
    if days_away is not None:
        facts["days_away"] = int(days_away)
    if recent_typers is not None:
        facts["recent_typers"] = int(recent_typers)
    return facts


def _fillable_lines(
    lines: tuple[str, ...], facts: Mapping[str, int]
) -> list[str]:
    """Lines whose placeholders can all be filled from measured facts."""
    return [
        line
        for line in lines
        if all(name in facts for name in _PLACEHOLDER_PATTERN.findall(line))
    ]


def tier_category(count: int) -> Optional[str]:
    """Escalation category for this fire's complaint count (None = tier 1)."""
    if int(count) >= 3:
        return CATEGORY_CHRONIC
    if int(count) == 2:
        return CATEGORY_REPEAT
    return None


def render_line(
    template: str,
    *,
    ping_role_name: str = "",
    count: Optional[int] = None,
    days_away: Optional[int] = None,
    recent_typers: Optional[int] = None,
) -> str:
    name = " ".join(str(ping_role_name or "").split()).strip()
    text = str(template)
    if name and name != "Stoners":
        text = text.replace("Stoners", name)
    facts = _line_facts(
        count=int(count or 0), days_away=days_away, recent_typers=recent_typers
    )
    for key, value in facts.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def pick_clapback_line(
    config: ClapbackConfig,
    *,
    did_ping: bool,
    ping_role_name: str = "",
    last_line: str = "",
    rng: Optional[random.Random] = None,
    new_joiner: bool = False,
    count: int = 1,
    days_away: Optional[int] = None,
    recent_typers: Optional[int] = None,
) -> Optional[tuple[str, str]]:
    """Pick (category, rendered line); never repeats ``last_line`` if avoidable.

    New joiners draw only NEW_JOINER (existing precedence). Otherwise a
    repeat/chronic tier (by this fire's complaint ``count``) wins over
    the normal categories when it has a line whose placeholders can all
    be filled from the measured facts; a tier with no fillable line
    falls back to normal selection.
    """
    picker = rng or random
    facts = _line_facts(count=count, days_away=days_away, recent_typers=recent_typers)

    def render(template: str) -> str:
        return render_line(
            template,
            ping_role_name=ping_role_name,
            count=count,
            days_away=days_away,
            recent_typers=recent_typers,
        )

    if not new_joiner:
        tier = tier_category(count)
        if tier is not None:
            tier_lines = _fillable_lines(config.lines_for(tier), facts)
            if tier_lines:
                rendered = [render(line) for line in tier_lines]
                choices = [line for line in rendered if line != last_line] or rendered
                return tier, picker.choice(choices)

    categories = []
    fillable: dict[str, list[str]] = {}
    for category in eligible_categories(
        ping_role_id=config.ping_role_id, did_ping=did_ping, new_joiner=new_joiner
    ):
        lines = _fillable_lines(config.lines_for(category), facts)
        if lines:
            categories.append(category)
            fillable[category] = lines
    if not categories:
        return None
    category = picker.choice(categories)
    rendered = [render(line) for line in fillable[category]]
    choices = [line for line in rendered if line != last_line] or rendered
    return category, picker.choice(choices)


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------


def _has_manage_messages(message: Any) -> bool:
    author = getattr(message, "author", None)
    guild_perms = getattr(author, "guild_permissions", None)
    if guild_perms is not None and (
        bool(getattr(guild_perms, "manage_messages", False))
        or bool(getattr(guild_perms, "administrator", False))
    ):
        return True
    channel = getattr(message, "channel", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if callable(permissions_for) and author is not None:
        try:
            perms = permissions_for(author)
        except Exception:
            perms = None
        if perms is not None and (
            bool(getattr(perms, "manage_messages", False))
            or bool(getattr(perms, "administrator", False))
        ):
            return True
    return False


def _is_ticket_context(message: Any, config: Mapping[str, Any]) -> bool:
    """Cheap ticket check: configured ticket category, or a ticket parent.

    Covers ticket channels themselves and threads inside them, using only
    ids/names already on the message objects -- no database or API calls.
    """
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None)
    ticket_category_id = _safe_int(config.get("ticket_category_id"), 0)

    def category_matches(category_id: Any) -> bool:
        return bool(
            ticket_category_id > 0 and _safe_int(category_id, 0) == ticket_category_id
        )

    if category_matches(getattr(channel, "category_id", None)):
        return True

    channel_type = getattr(channel, "type", None)
    if channel_type in _THREAD_TYPES:
        parent = getattr(channel, "parent", None)
        if parent is None and guild is not None:
            parent_id = _safe_int(getattr(channel, "parent_id", None), 0)
            if parent_id > 0:
                getter = getattr(guild, "get_channel", None)
                if callable(getter):
                    try:
                        parent = getter(parent_id)
                    except Exception:
                        parent = None
        if parent is not None:
            if category_matches(getattr(parent, "category_id", None)):
                return True
            parent_category = getattr(parent, "category", None)
            names = (
                str(getattr(parent, "name", "") or "").lower(),
                str(getattr(parent_category, "name", "") or "").lower(),
            )
            if any("ticket" in name for name in names):
                return True
    return False


class DeadServerClapbackRuntime:
    """Owns the on_message listener for Dead Server Clapbacks."""

    def __init__(
        self,
        bot: Any,
        *,
        config_loader: Optional[Callable[[int], Awaitable[Mapping[str, Any]]]] = None,
        rng: Optional[random.Random] = None,
        clock: Optional[Callable[[], float]] = None,
        stats_writer: Optional[Callable[..., Awaitable[tuple[bool, Any]]]] = None,
    ) -> None:
        self.bot = bot
        self._config_loader = config_loader
        self._rng = rng or random.Random()
        self._clock = clock or time.monotonic
        self._stats_writer = stats_writer
        self._channel_last: dict[tuple[int, int], float] = {}
        self._user_last: dict[tuple[int, int], float] = {}
        self._last_line: dict[int, str] = {}
        # Receipt observations (in-memory only; unknown after a restart).
        self._last_seen: dict[tuple[int, int], float] = {}
        self._recent_typers: dict[tuple[int, int], dict[int, float]] = {}
        # Recent ordinary-message texts per channel, for the
        # ambiguous-match context guard (in-memory only; unknown
        # after a restart, and unknown context never suppresses).
        self._recent_texts: dict[tuple[int, int], list[tuple[float, int, str]]] = {}
        # In-memory complaint counts, used only when durable stats fail.
        self._fallback_counts: dict[tuple[int, int], int] = {}

    async def _load_config(self, guild_id: int) -> Mapping[str, Any]:
        if self._config_loader is not None:
            return await self._config_loader(int(guild_id))
        return await get_guild_config(int(guild_id))

    # -- receipts ------------------------------------------------------

    def _observe_message(
        self, *, guild_id: int, channel_id: int, user_id: int, text: str = ""
    ) -> None:
        """Remember a NON-complaint message for later receipts."""
        now = float(self._clock())
        clean_text = normalize_message_text(text)[:_RECENT_TEXT_MAX_CHARS]
        if clean_text:
            channel_key = (guild_id, channel_id)
            entries = self._recent_texts.setdefault(channel_key, [])
            entries.append((now, int(user_id), clean_text))
            cutoff = now - RECENT_TEXT_WINDOW_SECONDS
            entries[:] = [
                entry for entry in entries if entry[0] >= cutoff
            ][-_RECENT_TEXTS_PER_CHANNEL_CAP:]
            if len(self._recent_texts) > _RECENT_CHANNELS_CAP:
                active = sorted(
                    self._recent_texts.items(),
                    key=lambda item: max(
                        (ts for ts, _uid, _text in item[1]), default=0.0
                    ),
                )
                for stale_key, _ in active[
                    : len(self._recent_texts) - _RECENT_CHANNELS_CAP
                ]:
                    self._recent_texts.pop(stale_key, None)
        key = (guild_id, user_id)
        self._last_seen[key] = now
        if len(self._last_seen) > _LAST_SEEN_CAP:
            oldest = sorted(self._last_seen.items(), key=lambda item: item[1])
            for stale_key, _ in oldest[: len(self._last_seen) - _LAST_SEEN_CAP]:
                self._last_seen.pop(stale_key, None)
        channel_key = (guild_id, channel_id)
        typers = self._recent_typers.setdefault(channel_key, {})
        typers[user_id] = now
        cutoff = now - RECENT_TYPERS_WINDOW_SECONDS
        for typer_id, seen_at in list(typers.items()):
            if seen_at < cutoff:
                typers.pop(typer_id, None)
        if len(typers) > _RECENT_TYPERS_PER_CHANNEL_CAP:
            oldest = sorted(typers.items(), key=lambda item: item[1])
            for stale_id, _ in oldest[: len(typers) - _RECENT_TYPERS_PER_CHANNEL_CAP]:
                typers.pop(stale_id, None)
        if len(self._recent_typers) > _RECENT_CHANNELS_CAP:
            active = sorted(
                self._recent_typers.items(),
                key=lambda item: max(item[1].values(), default=0.0),
            )
            for stale_key, _ in active[: len(self._recent_typers) - _RECENT_CHANNELS_CAP]:
                self._recent_typers.pop(stale_key, None)

    def _receipts(
        self, *, guild_id: int, channel_id: int, user_id: int
    ) -> tuple[Optional[int], Optional[int]]:
        """(days_away, recent_typers) -- each None when not measured/eligible."""
        now = float(self._clock())
        days_away: Optional[int] = None
        last_seen = self._last_seen.get((guild_id, user_id))
        if last_seen is not None:
            gap = now - last_seen
            if gap >= DAYS_AWAY_MIN_SECONDS:
                days_away = int(gap // (24 * 60 * 60))
        recent_typers: Optional[int] = None
        typers = self._recent_typers.get((guild_id, channel_id)) or {}
        cutoff = now - RECENT_TYPERS_WINDOW_SECONDS
        distinct = {
            typer_id
            for typer_id, seen_at in typers.items()
            if seen_at >= cutoff and typer_id != user_id
        }
        if len(distinct) >= 3:
            recent_typers = len(distinct)
        return days_away, recent_typers

    # -- conversation-context guard (ambiguous matches only) -----------

    def _context_suppresses(
        self, message: Any, *, guild_id: int, channel_id: int, author_id: int
    ) -> bool:
        """True when the conversation establishes a non-server referent.

        By referent, strongest first (see the guard's design notes):
        1. reply referent -- the referenced message is what "it"
           points at; suppress unless it is itself server-topic;
        2. same-author continuation -- the author's own recent
           substantive, non-server statement is what "it" continues;
        3. channel topic -- recent messages from several people
           revolve around one non-server topic.
        Only data already on the message objects and this process's
        in-memory window are used -- no fetches. Empty/unknown
        context never suppresses.
        """
        # 1. Reply referent.
        reference = getattr(message, "reference", None)
        resolved = getattr(reference, "resolved", None) if reference is not None else None
        resolved_content = getattr(resolved, "content", None)
        if resolved_content and str(resolved_content).strip():
            return not message_is_server_topic(resolved_content)

        now = float(self._clock())
        entries = self._recent_texts.get((guild_id, channel_id)) or []

        # 2. Same-author continuation (short window).
        continuation_cutoff = now - SAME_AUTHOR_CONTINUATION_SECONDS
        own_recent = [
            text
            for seen_at, uid, text in entries
            if uid == int(author_id) and seen_at >= continuation_cutoff
        ]
        if own_recent and not any(
            message_is_server_topic(text) for text in own_recent
        ):
            if any(establishes_subject(text) for text in own_recent):
                return True

        # 3. Channel topic (wider window, several people).
        window_cutoff = now - RECENT_TEXT_WINDOW_SECONDS
        window_entries = [
            (uid, text)
            for seen_at, uid, text in entries
            if seen_at >= window_cutoff
        ][-_CHANNEL_TOPIC_RECENT_ENTRIES:]
        return shared_non_server_topic(window_entries)

    # -- durable complaint counts --------------------------------------

    async def _increment_complaint_count(
        self, guild_id: int, user_id: int, raw_config: Mapping[str, Any]
    ) -> int:
        """Add one fire to the durable stats blob; return the user's count.

        CAS loop (up to ``STATS_CAS_ATTEMPTS``): read the current blob,
        build the incremented one, compare-and-swap. Any storage failure
        or exhausted contention falls back to an in-memory count for
        this process -- the clapback still fires either way.
        """
        writer = self._stats_writer or compare_and_swap_guild_config_key
        current_raw: Any = (
            raw_config.get(STATS_KEY) if isinstance(raw_config, Mapping) else None
        )
        known = parse_clapback_stats(current_raw)
        for _attempt in range(STATS_CAS_ATTEMPTS):
            new_blob, new_count = build_updated_stats(
                known,
                user_id,
                last_at=datetime.now(timezone.utc).isoformat(),
            )
            try:
                applied, _saved = await writer(
                    int(guild_id),
                    STATS_KEY,
                    expected=current_raw,
                    value=new_blob,
                    source=STATS_WRITE_SOURCE,
                )
            except Exception as exc:
                _log(
                    f"stats write failed guild={guild_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                break
            if applied:
                self._fallback_counts[(guild_id, user_id)] = new_count
                return new_count
            # Contention: someone else wrote first. Reload and retry
            # from their blob so neither fire is lost.
            try:
                fresh = await self._load_config(guild_id)
            except Exception:
                break
            if not isinstance(fresh, Mapping):
                break
            current_raw = fresh.get(STATS_KEY)
            known = parse_clapback_stats(current_raw)
        fallback_key = (guild_id, user_id)
        count = max(
            self._fallback_counts.get(fallback_key, 0),
            stats_user_count(parse_clapback_stats(raw_config.get(STATS_KEY)), user_id)
            if isinstance(raw_config, Mapping)
            else 0,
        ) + 1
        self._fallback_counts[fallback_key] = count
        return count

    def _cooldown_blocked(
        self, config: ClapbackConfig, *, guild_id: int, channel_id: int, user_id: int
    ) -> bool:
        now = float(self._clock())
        channel_at = self._channel_last.get((guild_id, channel_id))
        if (
            channel_at is not None
            and int(config.channel_cooldown_seconds) > 0
            and now - channel_at < int(config.channel_cooldown_seconds)
        ):
            return True
        user_at = self._user_last.get((guild_id, user_id))
        if (
            user_at is not None
            and int(config.user_cooldown_seconds) > 0
            and now - user_at < int(config.user_cooldown_seconds)
        ):
            return True
        return False

    def _record_fire(self, *, guild_id: int, channel_id: int, user_id: int, line: str) -> None:
        now = float(self._clock())
        self._channel_last[(guild_id, channel_id)] = now
        self._user_last[(guild_id, user_id)] = now
        self._last_line[guild_id] = line

    async def on_message(self, message: Any) -> bool:
        """Return True when a clapback reply was sent."""
        guild = getattr(message, "guild", None)
        if guild is None:
            return False
        author = getattr(message, "author", None)
        if author is None or bool(getattr(author, "bot", False)):
            return False
        if getattr(message, "webhook_id", None):
            return False
        message_type = getattr(message, "type", None)
        if message_type is not None and message_type not in (
            discord.MessageType.default,
            discord.MessageType.reply,
        ):
            return False

        channel = getattr(message, "channel", None)
        channel_type = getattr(channel, "type", None)
        if channel_type is not None:
            if channel_type not in _ALLOWED_CHANNEL_TYPES:
                return False
        elif not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return False

        guild_id = _safe_int(getattr(guild, "id", 0), 0)
        author_id = _safe_int(getattr(author, "id", 0), 0)
        channel_id = _safe_int(getattr(channel, "id", 0), 0)

        content = str(getattr(message, "content", "") or "")
        kind = match_kind(content)
        if kind is None:
            # Ordinary chat: remember it for receipts, nothing more.
            # Complaints never update these maps -- a complainer's
            # "last message" means their last real message.
            if guild_id > 0 and author_id > 0 and channel_id > 0:
                self._observe_message(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    user_id=author_id,
                    text=content,
                )
            return False

        if guild_id <= 0 or author_id <= 0 or channel_id <= 0:
            return False

        if kind == MATCH_AMBIGUOUS and self._context_suppresses(
            message, guild_id=guild_id, channel_id=channel_id, author_id=author_id
        ):
            # "It's dead" about their phone, not the server: not a
            # complaint. No fire, no complaint count, no cooldown --
            # and the message joins the ordinary-chat observations,
            # because that is what it is.
            self._observe_message(
                guild_id=guild_id,
                channel_id=channel_id,
                user_id=author_id,
                text=content,
            )
            return False

        # Exempt the server owner and anyone who can moderate the channel.
        if _safe_int(getattr(guild, "owner_id", 0), 0) == author_id:
            return False
        owner = getattr(guild, "owner", None)
        if owner is not None and _safe_int(getattr(owner, "id", 0), 0) == author_id:
            return False
        if _has_manage_messages(message):
            return False

        try:
            raw_config = await self._load_config(guild_id)
        except Exception as exc:
            _log(f"config load failed guild={guild_id}: {type(exc).__name__}: {exc}")
            return False
        if not isinstance(raw_config, Mapping):
            return False
        if str(raw_config.get("source") or "").startswith("unavailable:"):
            return False

        config = parse_clapback_config(raw_config)
        if not config.enabled:
            return False
        if _is_ticket_context(message, raw_config):
            return False

        did_ping = message_mentions_ping_role(message, config.ping_role_id)
        new_joiner = is_new_joiner(author)
        if self._cooldown_blocked(
            config, guild_id=guild_id, channel_id=channel_id, user_id=author_id
        ):
            return False

        role_name = ""
        if config.ping_role_id > 0:
            get_role = getattr(guild, "get_role", None)
            if callable(get_role):
                try:
                    role = get_role(int(config.ping_role_id))
                except Exception:
                    role = None
                if role is not None:
                    role_name = str(getattr(role, "name", "") or "")

        # This fire counts (guardrails and cooldowns have passed, so
        # blocked/exempt attempts never reach here). The count tiers
        # the reply; receipts come from this process's observations.
        days_away, recent_typers = self._receipts(
            guild_id=guild_id, channel_id=channel_id, user_id=author_id
        )
        complaint_count = await self._increment_complaint_count(
            guild_id, author_id, raw_config
        )

        picked = pick_clapback_line(
            config,
            did_ping=did_ping,
            ping_role_name=role_name,
            last_line=self._last_line.get(guild_id, ""),
            rng=self._rng,
            new_joiner=new_joiner,
            count=complaint_count,
            days_away=days_away,
            recent_typers=recent_typers,
        )
        if picked is None:
            return False
        _category, line = picked

        # Record before sending so a burst of complaints cannot race
        # multiple replies past the cooldowns.
        self._record_fire(
            guild_id=guild_id, channel_id=channel_id, user_id=author_id, line=line
        )
        try:
            await message.reply(
                content=f"<@{author_id}> {line}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    users=[author],
                    roles=False,
                    replied_user=False,
                ),
            )
        except Exception as exc:
            _log(f"reply failed guild={guild_id}: {type(exc).__name__}: {exc}")
            return False
        return True


def ensure_dead_server_clapback_runtime(bot: Any) -> DeadServerClapbackRuntime:
    existing = getattr(bot, _RUNTIME_ATTR, None)
    if isinstance(existing, DeadServerClapbackRuntime):
        return existing
    runtime = DeadServerClapbackRuntime(bot)
    setattr(bot, _RUNTIME_ATTR, runtime)
    bot.add_listener(runtime.on_message, "on_message")
    return runtime


def dead_server_clapback_runtime(bot: Any) -> Optional[DeadServerClapbackRuntime]:
    runtime = getattr(bot, _RUNTIME_ATTR, None)
    return runtime if isinstance(runtime, DeadServerClapbackRuntime) else None


__all__ = [
    "BUILTIN_LINES",
    "CATEGORIES",
    "CATEGORY_CHRONIC",
    "CATEGORY_DIDNT_PING",
    "CATEGORY_GENERIC",
    "CATEGORY_LIVES",
    "CATEGORY_NEW_JOINER",
    "CATEGORY_ORIGINS",
    "CATEGORY_REPEAT",
    "CATEGORY_VC_PARADOX",
    "CHANNEL_COOLDOWN_KEY",
    "ClapbackConfig",
    "DEFAULT_CHANNEL_COOLDOWN_SECONDS",
    "DEFAULT_USER_COOLDOWN_SECONDS",
    "DeadServerClapbackRuntime",
    "ENABLED_KEY",
    "LINES_KEY",
    "NEW_JOINER_WINDOW",
    "PING_ROLE_KEY",
    "STATS_KEY",
    "USER_COOLDOWN_KEY",
    "build_updated_stats",
    "dead_server_clapback_runtime",
    "eligible_categories",
    "ensure_dead_server_clapback_runtime",
    "is_new_joiner",
    "MATCH_AMBIGUOUS",
    "MATCH_EXPLICIT",
    "establishes_subject",
    "match_kind",
    "matches_dead_server_complaint",
    "message_is_server_topic",
    "shared_non_server_topic",
    "topic_categories",
    "message_mentions_ping_role",
    "normalize_message_text",
    "parse_clapback_config",
    "parse_clapback_stats",
    "pick_clapback_line",
    "render_line",
    "resolve_ping_role_id",
    "stats_user_count",
    "tier_category",
]
