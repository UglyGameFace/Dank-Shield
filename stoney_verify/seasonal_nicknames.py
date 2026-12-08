from __future__ import annotations

"""Seasonal server names for The 420 Lobby.

For the holiday season the bot decorates every human member's server
nickname with a festive style that changes across December, and puts
everyone's original name back on January 2. Members can take their own
seasonal name off (or put it back) at any time from a persistent panel.

State lives in one CAS-backed guild config blob (``seasonal_nicknames_v1``),
the same store pattern as ``community_lfg_now`` — no new tables:

- ``enabled``: bool, the master switch for this guild.
- ``phase``: the phase key most recently applied ("" before the first run).
- ``snapshot``: ``{user_id: {"nick": original nick or None, "base": str}}``
  taken at enable time. ``base`` is the name decorations are computed from
  (the snapshot nick when set, otherwise the member's display name at
  snapshot time), so a decoration is NEVER computed from an already
  decorated name and can never stack across phases or re-applies.
- ``opted_out``: user ids who took their seasonal name off. Phase
  re-applies always skip them.
- ``panel``: ``{"channel_id": int, "message_id": int}`` for the member panel.
- ``last_run``: counts/reasons recorded by the most recent apply or restore.

The feature is enabled for The 420 Lobby only. Other guilds are refused by
``ALLOWED_GUILD_IDS`` no matter what their config says.

Phases (America/New_York local dates):
- Dec 8-14:   "🎄 {base}"
- Dec 15-21:  "❄️ {base} ❄️"
- Dec 22-23:  "{base} 🎁"
- Dec 24-25:  "❄️ 🎄 {base} 🎁 ❄️"
- Dec 26-Jan 1: "❄️ {base}"
- Jan 2: restore every original name exactly, then disable.

Humans only. Bots are never snapshotted or edited, the guild owner is
always skipped (Discord forbids changing the server owner's nickname),
and anyone Discord refuses is recorded in the run result with the reason.
"""

import asyncio
import time
from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import discord

from .guild_config import compare_and_swap_guild_config_key, get_guild_config

STATE_KEY = "seasonal_nicknames_v1"
ALLOWED_GUILD_IDS = frozenset({1514374173517152418})
PANEL_CHANNEL_ID = 1516797399002124359
EASTERN = ZoneInfo("America/New_York")
NICK_LIMIT = 32
MAX_SNAPSHOT_MEMBERS = 1000
EDIT_DELAY_SECONDS = 0.35
WORKER_TICK_SECONDS = 60
WORKER_SWEEP_SECONDS = 1800
_MAX_ATTEMPTS = 3
_TASK: asyncio.Task | None = None
_STARTED_BOTS: set[int] = set()

PHASE_TEMPLATES: dict[str, str] = {
    "tree": "🎄 {base}",
    "snow": "❄️ {base} ❄️",
    "gift": "{base} 🎁",
    "full": "❄️ 🎄 {base} 🎁 ❄️",
    "snow_single": "❄️ {base}",
}
RESTORE_PHASE = "restore"

REMOVE_CUSTOM_ID = "dank:seasonal-names:remove:v1"
BACK_CUSTOM_ID = "dank:seasonal-names:back:v1"


class SeasonalNamesError(RuntimeError):
    pass


def _id(value: Any) -> int:
    try:
        raw = str(value or "").strip()
        return int(raw) if raw.isdecimal() and 0 < len(raw) <= 20 and int(raw) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _is_unavailable(cfg: Any) -> bool:
    return isinstance(cfg, Mapping) and str(cfg.get("source", "")).startswith("unavailable:")


def phase_for_date(day: Any) -> str | None:
    """Phase key for a date/datetime, or None outside the season window.

    Accepts a ``datetime.date`` or ``datetime``; datetimes are converted to
    America/New_York first so the phase flips at Eastern midnight.
    """
    if isinstance(day, datetime):
        day = day.astimezone(EASTERN).date() if day.tzinfo else day.date()
    month, dom = int(day.month), int(day.day)
    md = (month, dom)
    if (12, 8) <= md <= (12, 14):
        return "tree"
    if (12, 15) <= md <= (12, 21):
        return "snow"
    if (12, 22) <= md <= (12, 23):
        return "gift"
    if (12, 24) <= md <= (12, 25):
        return "full"
    if (12, 26) <= md <= (12, 31) or md == (1, 1):
        return "snow_single"
    if md == (1, 2):
        return RESTORE_PHASE
    return None


def _display_len(text: str) -> int:
    """Length the way Discord counts it: UTF-16 code units.

    A tree emoji is one Python character but two Discord characters, and
    the snowflake plus its variation selector is two of each — counting
    Python characters would let decorated names overflow the 32 limit.
    """
    return len(str(text).encode("utf-16-le")) // 2


def _truncate_to(text: str, room: int) -> str:
    out: list[str] = []
    used = 0
    for char in str(text):
        width = _display_len(char)
        if used + width > room:
            break
        out.append(char)
        used += width
    return "".join(out)


def decorate(base: str, phase: str) -> str:
    """Apply one phase's decoration to an ORIGINAL base name.

    The base is truncated so the finished nickname never exceeds Discord's
    32-character limit. This function only ever receives the snapshot base,
    never a current (possibly already decorated) nickname.
    """
    template = PHASE_TEMPLATES.get(str(phase or ""))
    text = str(base or "").strip()
    if template is None or not text:
        return _truncate_to(text, NICK_LIMIT)
    overhead = _display_len(template) - len("{base}")
    room = max(1, NICK_LIMIT - overhead)
    trimmed = _truncate_to(text, room).rstrip()
    return template.replace("{base}", trimmed)


def build_snapshot(members: Any) -> dict[str, dict[str, Any]]:
    """Snapshot {user_id: {"nick": ..., "base": ...}} for human members."""
    snapshot: dict[str, dict[str, Any]] = {}
    for member in members or []:
        if getattr(member, "bot", False):
            continue
        user_id = _id(getattr(member, "id", 0))
        if not user_id:
            continue
        nick = getattr(member, "nick", None)
        nick = str(nick) if nick else None
        base = nick or str(getattr(member, "display_name", "") or "")
        if not base:
            user = getattr(member, "user", None)
            base = str(getattr(user, "display_name", "") or getattr(member, "name", "") or "")
        snapshot[str(user_id)] = {"nick": nick, "base": base}
        if len(snapshot) >= MAX_SNAPSHOT_MEMBERS:
            break
    return snapshot


def parse_state(cfg: Any) -> dict[str, Any]:
    """Normalize the stored blob; bad rows degrade to a disabled state."""
    row = cfg.get(STATE_KEY) if isinstance(cfg, Mapping) else None
    state: dict[str, Any] = {
        "enabled": False,
        "phase": "",
        "snapshot": {},
        "opted_out": set(),
        "panel": {"channel_id": 0, "message_id": 0},
        "last_run": {},
    }
    if not isinstance(row, Mapping):
        return state
    enabled = row.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    state["enabled"] = bool(enabled)
    state["phase"] = str(row.get("phase") or "")
    raw_snapshot = row.get("snapshot")
    if isinstance(raw_snapshot, Mapping):
        for user_key, entry in raw_snapshot.items():
            user_id = _id(user_key)
            if not user_id or not isinstance(entry, Mapping):
                continue
            nick = entry.get("nick")
            state["snapshot"][str(user_id)] = {
                "nick": str(nick) if nick else None,
                "base": str(entry.get("base") or ""),
            }
    raw_opted = row.get("opted_out")
    if isinstance(raw_opted, (list, tuple, set)):
        state["opted_out"] = {_id(item) for item in raw_opted if _id(item)}
    raw_panel = row.get("panel")
    if isinstance(raw_panel, Mapping):
        state["panel"] = {
            "channel_id": _id(raw_panel.get("channel_id")),
            "message_id": _id(raw_panel.get("message_id")),
        }
    if isinstance(row.get("last_run"), Mapping):
        state["last_run"] = dict(row["last_run"])
    return state


def _state_payload(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(state.get("enabled")),
        "phase": str(state.get("phase") or ""),
        "snapshot": {
            str(user_id): {
                "nick": entry.get("nick"),
                "base": str(entry.get("base") or ""),
            }
            for user_id, entry in sorted((state.get("snapshot") or {}).items())
        },
        "opted_out": [str(user_id) for user_id in sorted(state.get("opted_out") or set())],
        "panel": {
            "channel_id": str((state.get("panel") or {}).get("channel_id") or ""),
            "message_id": str((state.get("panel") or {}).get("message_id") or ""),
        },
        "last_run": dict(state.get("last_run") or {}),
    }


async def _mutate_state(guild_id: int, mutate) -> dict[str, Any]:
    """CAS loop: read state, apply ``mutate`` (may raise), write it back."""
    for _ in range(_MAX_ATTEMPTS):
        cfg = await get_guild_config(guild_id, refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        current = cfg.get(STATE_KEY) if isinstance(cfg, Mapping) else None
        state = parse_state(cfg)
        updated = mutate(state)
        if updated is None or _state_payload(updated) == _state_payload(state):
            return state
        won, _ = await compare_and_swap_guild_config_key(
            guild_id, STATE_KEY, expected=current,
            value=_state_payload(updated),
            source="seasonal_nicknames",
        )
        if won:
            return updated
    raise SeasonalNamesError("Seasonal name settings changed repeatedly. Try again shortly.")


def target_nick(state: Mapping[str, Any], user_id: int, phase: str) -> str | None:
    """The nickname a member should carry in ``phase`` (None = no change set)."""
    entry = (state.get("snapshot") or {}).get(str(int(user_id)))
    if not isinstance(entry, Mapping):
        return None
    return decorate(str(entry.get("base") or ""), phase)


def original_nick(state: Mapping[str, Any], user_id: int) -> Any:
    """The exact nickname to restore: the snapshot nick, None clears it."""
    entry = (state.get("snapshot") or {}).get(str(int(user_id)))
    if not isinstance(entry, Mapping):
        return None
    return entry.get("nick")


def _skip_reason(guild: Any, member: Any) -> str | None:
    if member is None:
        return "not_in_guild"
    if getattr(member, "bot", False):
        return "bot"
    if _id(getattr(guild, "owner_id", 0)) and _id(getattr(member, "id", 0)) == _id(guild.owner_id):
        return "guild_owner"
    return None


async def _edit_nick(member: Any, nick: str | None) -> str | None:
    """Edit one nickname; return None on success or a short skip reason."""
    try:
        await member.edit(nick=nick, reason="Seasonal server names")
        return None
    except discord.Forbidden:
        return "forbidden"
    except discord.HTTPException as exc:
        return f"http_{exc.status}"
    except Exception as exc:  # never let one member abort the sweep
        return type(exc).__name__


async def apply_phase(guild: Any, phase: str, *, state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Apply one phase's decoration to every snapshotted human member."""
    if phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError(f"Unknown seasonal phase: {phase!r}")
    if state is None:
        cfg = await get_guild_config(int(guild.id), refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        state = parse_state(cfg)
    result: dict[str, Any] = {
        "action": "apply", "phase": phase, "applied": 0, "already": 0,
        "opted_out": 0, "skipped": [],
    }
    opted_out = state.get("opted_out") or set()
    for user_key, entry in sorted((state.get("snapshot") or {}).items()):
        user_id = _id(user_key)
        if user_id in opted_out:
            result["opted_out"] += 1
            continue
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        reason = _skip_reason(guild, member)
        if reason:
            result["skipped"].append({"user_id": str(user_id), "reason": reason})
            continue
        wanted = decorate(str(entry.get("base") or ""), phase)
        if getattr(member, "nick", None) == wanted:
            result["already"] += 1
            continue
        reason = await _edit_nick(member, wanted)
        if reason:
            result["skipped"].append({"user_id": str(user_id), "reason": reason})
        else:
            result["applied"] += 1
        await asyncio.sleep(EDIT_DELAY_SECONDS)
    return result


async def restore_all(guild: Any, *, state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Restore every snapshot original exactly (None clears the nickname)."""
    if state is None:
        cfg = await get_guild_config(int(guild.id), refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        state = parse_state(cfg)
    result: dict[str, Any] = {
        "action": "restore", "restored": 0, "already": 0, "skipped": [],
    }
    for user_key, entry in sorted((state.get("snapshot") or {}).items()):
        user_id = _id(user_key)
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        reason = _skip_reason(guild, member)
        if reason:
            result["skipped"].append({"user_id": str(user_id), "reason": reason})
            continue
        original = entry.get("nick")
        if getattr(member, "nick", None) == original:
            result["already"] += 1
            continue
        reason = await _edit_nick(member, original)
        if reason:
            result["skipped"].append({"user_id": str(user_id), "reason": reason})
        else:
            result["restored"] += 1
        await asyncio.sleep(EDIT_DELAY_SECONDS)
    return result


async def enable_and_apply(guild: Any) -> dict[str, Any]:
    """Staff action: snapshot everyone live, enable, apply today's phase."""
    if int(guild.id) not in ALLOWED_GUILD_IDS:
        raise SeasonalNamesError("Seasonal server names are only enabled for The 420 Lobby.")
    phase = phase_for_date(datetime.now(EASTERN))
    if phase is None or phase == RESTORE_PHASE:
        raise SeasonalNamesError("Today is outside the seasonal name window (Dec 8 - Jan 1).")
    members = list(getattr(guild, "members", []) or [])
    if not members and hasattr(guild, "fetch_members"):
        members = [member async for member in guild.fetch_members(limit=None)]
    snapshot = build_snapshot(members)
    if not snapshot:
        raise SeasonalNamesError("No human members were found to snapshot.")

    def apply(state):
        state["enabled"] = True
        state["phase"] = phase
        state["snapshot"] = snapshot
        state["opted_out"] = set()
        return state

    state = await _mutate_state(int(guild.id), apply)
    result = await apply_phase(guild, phase, state=state)

    def record(state):
        state["last_run"] = result
        return state

    await _mutate_state(int(guild.id), record)
    return result


async def restore_everyone_now(guild: Any) -> dict[str, Any]:
    """Staff action: restore all originals now and disable the feature."""
    cfg = await get_guild_config(int(guild.id), refresh=True)
    if _is_unavailable(cfg):
        raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
    state = parse_state(cfg)
    if not state.get("snapshot"):
        raise SeasonalNamesError("There is no seasonal name snapshot to restore from.")
    result = await restore_all(guild, state=state)

    def finish(state):
        state["enabled"] = False
        state["phase"] = ""
        state["last_run"] = result
        return state

    await _mutate_state(int(guild.id), finish)
    return result


async def member_opt_out(guild: Any, member: Any) -> str:
    """Panel action: restore this member's original name and remember it."""
    user_id = int(member.id)
    cfg = await get_guild_config(int(guild.id), refresh=True)
    if _is_unavailable(cfg):
        raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
    state = parse_state(cfg)
    entry = (state.get("snapshot") or {}).get(str(user_id))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to take off.")
    reason = _skip_reason(guild, member)
    if reason == "guild_owner":
        raise SeasonalNamesError("Discord does not let the bot change the server owner's name.")
    if reason:
        raise SeasonalNamesError("Your name could not be changed right now. Try again shortly.")
    failure = await _edit_nick(member, entry.get("nick"))
    if failure:
        raise SeasonalNamesError("Discord would not change your name right now. Try again shortly.")

    def apply(state):
        state.setdefault("opted_out", set()).add(user_id)
        return state

    await _mutate_state(int(guild.id), apply)
    return "Your seasonal name is off and your original name is back. It will stay off for the rest of the season."


async def member_opt_in(guild: Any, member: Any) -> str:
    """Panel action: re-apply the current phase style for this member."""
    user_id = int(member.id)
    cfg = await get_guild_config(int(guild.id), refresh=True)
    if _is_unavailable(cfg):
        raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
    state = parse_state(cfg)
    if not state.get("enabled"):
        raise SeasonalNamesError("Seasonal names are not turned on right now.")
    phase = phase_for_date(datetime.now(EASTERN))
    if phase is None or phase == RESTORE_PHASE or phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError("There is no seasonal style to put back today.")
    entry = (state.get("snapshot") or {}).get(str(user_id))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to put back.")
    reason = _skip_reason(guild, member)
    if reason == "guild_owner":
        raise SeasonalNamesError("Discord does not let the bot change the server owner's name.")
    if reason:
        raise SeasonalNamesError("Your name could not be changed right now. Try again shortly.")

    failure = await _edit_nick(member, decorate(str(entry.get("base") or ""), phase))
    if failure:
        raise SeasonalNamesError("Discord would not change your name right now. Try again shortly.")

    def apply(state):
        state.setdefault("opted_out", set()).discard(user_id)
        return state

    await _mutate_state(int(guild.id), apply)
    return "Your seasonal name is back on. Welcome back to the festivities!"


def panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎄 Seasonal Server Names",
        description=(
            "For the holiday season, everyone in the server got a festive "
            "version of their server name. The style changes a few times "
            "through December, and on January 2 every name goes back to "
            "exactly what it was before.\n\n"
            "**Do not love it?** Tap **Take my seasonal name off** and your "
            "original name comes right back — and it stays off for the rest "
            "of the season.\n\n"
            "**Changed your mind?** Tap **Put my seasonal name back** any "
            "time and the current festive style goes right back on."
        ),
        color=discord.Color.green(),
    )
    embed.set_footer(text="Your choice is saved either way — no questions, no hard feelings.")
    return embed


class SeasonalNamesPanelView(discord.ui.View):
    """Persistent member panel: exactly two self-service buttons."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Take my seasonal name off",
        style=discord.ButtonStyle.secondary,
        custom_id=REMOVE_CUSTOM_ID,
        emoji="↩️",
    )
    async def remove_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await _panel_dispatch(interaction, opt_out=True)

    @discord.ui.button(
        label="Put my seasonal name back",
        style=discord.ButtonStyle.success,
        custom_id=BACK_CUSTOM_ID,
        emoji="🎄",
    )
    async def back_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await _panel_dispatch(interaction, opt_out=False)


async def _panel_dispatch(interaction: discord.Interaction, *, opt_out: bool) -> None:
    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if guild is None or member is None:
        await interaction.response.send_message(
            "Use these buttons inside the server, on your own account.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        if int(guild.id) not in ALLOWED_GUILD_IDS:
            raise SeasonalNamesError("Seasonal names are not turned on in this server.")
        cfg = await get_guild_config(int(guild.id), refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        if not parse_state(cfg).get("enabled"):
            raise SeasonalNamesError("Seasonal names are not turned on right now.")
        if opt_out:
            message = await member_opt_out(guild, member)
        else:
            message = await member_opt_in(guild, member)
    except SeasonalNamesError as exc:
        message = str(exc)
    except Exception:
        message = "Something went wrong changing your name. Try again shortly."
    await interaction.followup.send(message, ephemeral=True)


async def post_panel(guild: Any) -> dict[str, Any]:
    """Staff action: post (or repost) the member panel in the panel channel."""
    channel = guild.get_channel(PANEL_CHANNEL_ID) if hasattr(guild, "get_channel") else None
    if channel is None and hasattr(guild, "fetch_channel"):
        channel = await guild.fetch_channel(PANEL_CHANNEL_ID)
    if channel is None:
        raise SeasonalNamesError("The profile role selector channel could not be found.")
    message = await channel.send(embed=panel_embed(), view=SeasonalNamesPanelView())

    def record(state):
        state["panel"] = {"channel_id": int(channel.id), "message_id": int(message.id)}
        return state

    await _mutate_state(int(guild.id), record)
    return {"channel_id": int(channel.id), "message_id": int(message.id)}


async def _daily_check(bot: Any) -> None:
    """One rollover pass: apply a new phase, or restore on Jan 2."""
    for guild_id in sorted(ALLOWED_GUILD_IDS):
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        try:
            cfg = await get_guild_config(guild_id, refresh=True)
            if _is_unavailable(cfg):
                continue
            state = parse_state(cfg)
            if not state.get("enabled") or not state.get("snapshot"):
                continue
            phase = phase_for_date(datetime.now(EASTERN))
            if phase is None or phase == state.get("phase"):
                continue
            if phase == RESTORE_PHASE:
                result = await restore_all(guild, state=state)

                def finish(state, result=result):
                    state["enabled"] = False
                    state["phase"] = ""
                    state["last_run"] = result
                    return state

                await _mutate_state(guild_id, finish)
                print(f"🎄 seasonal_names guild={guild_id} restored={result.get('restored')} season over")
            else:
                result = await apply_phase(guild, phase, state=state)

                def advance(state, result=result, phase=phase):
                    state["phase"] = phase
                    state["last_run"] = result
                    return state

                await _mutate_state(guild_id, advance)
                print(f"🎄 seasonal_names guild={guild_id} phase={phase} applied={result.get('applied')}")
        except Exception as exc:
            print(f"⚠️ seasonal_names guild={guild_id} err={type(exc).__name__}")


async def _worker(bot: Any) -> None:
    await bot.wait_until_ready()
    print("🎄 Seasonal names daily worker started (phase rollover + Jan 2 restore)")
    last_sweep = 0.0
    while not bot.is_closed():
        try:
            now = time.monotonic()
            if now - last_sweep >= WORKER_SWEEP_SECONDS:
                last_sweep = now
                await _daily_check(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ seasonal_names sweep err={type(exc).__name__}")
        await asyncio.sleep(WORKER_TICK_SECONDS)


def register_seasonal_nicknames_runtime(bot: Any) -> None:
    """Register the persistent panel view and the daily worker.

    The view is constructed and added inside a one-shot-ready listener —
    never here at registration time. A view built before the event loop is
    running is silently discarded by discord.py and every press times out
    (the 2026-11-23 share-hub panel failure). The bot-attribute flag keeps
    registration idempotent across reconnects, and a failed add_view is
    retried on the next ready.
    """
    ident = id(bot)
    if ident in _STARTED_BOTS:
        return
    _STARTED_BOTS.add(ident)

    async def on_ready() -> None:
        global _TASK
        if not bool(getattr(bot, "_seasonal_names_view_registered", False)):
            bot.add_view(SeasonalNamesPanelView())
            bot._seasonal_names_view_registered = True
            print("🎄 Seasonal names panel view registered")
        if _TASK is None or _TASK.done():
            _TASK = asyncio.create_task(_worker(bot), name="seasonal_nicknames_daily")

    bot.add_listener(on_ready, "on_ready")
