from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from stoney_verify import dead_server_clapbacks as clap
from stoney_verify import navigation_registry
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.commands_ext import public_dead_server_clapbacks as clapback_panel
from stoney_verify.commands_ext.public_community_tools import (
    CommunityToolsMoreView,
    CommunityToolsView,
)
from stoney_verify.dead_server_clapbacks import (
    BUILTIN_LINES,
    DeadServerClapbackRuntime,
    eligible_categories,
    matches_dead_server_complaint,
    parse_clapback_config,
    pick_clapback_line,
    render_line,
    resolve_ping_role_id,
)
from stoney_verify.commands_ext.public_dead_server_clapbacks import clapback_status_embed


# ---------------------------------------------------------------------------
# Matcher corpus
# ---------------------------------------------------------------------------

POSITIVES = [
    "dead server",
    "server is dead",
    "server's dead",
    "this server is dead",
    "dead chat",
    "chat is dead",
    "dead af",
    "so dead in here",
    "this place is dead",
    "server dead",
    "dead vc",
    "vc is dead",
    # variants
    "this chat is dead",
    "chat's dead",
    "vc dead",
    "it's so dead in here",
    "man this server is dead af",
    "the server is so dead",
    "server is really dead today",
    "dead in here",
    "DEAD SERVER",
    "wow, dead chat again",
    # slang pack (2026-12-18)
    "ts shii dead af",
    "ts shii dead",
    "nah ts dead",
    "ts is ded",
    "this shit dead",
    "this shii is dead",
    "this place dead",
    "dead asf",
    "dead asl",
    "ts dead asl",
    "dead as hell",
    "server ded",
    "chat ded",
    "vc ded rn",
    "ded af",
    "ded in here",
    # pronoun / bare-rn pack (2026-12-29): "It's so fucking dead rn"
    # in #stoner-chat matched nothing -- pronoun subject + intensifiers
    # + bare dead + rn was not covered.
    "it's so fucking dead rn",
    "it's dead",
    "it's so dead rn",
    "this is so dead",
    "that is dead",
    "so fucking dead rn",
    "dead rn",
    "ded rn",
    "fucking dead rn",
    "so dead rn",
    # attributive-guard pack (2026-12-29): pronoun + intensifier with
    # no copula still fires -- the guard only blocks the bare
    # pronoun + dead attributive use (see negatives below).
    "this so dead",
    "that fucking dead",
]

NEGATIVES = [
    "i'm dead tired",
    "deadass that's funny",
    "dead ass, that was hilarious",
    "drop dead gorgeous",
    "the walking dead is a good show",
    "my phone is dead",
    "deadline is tomorrow",
    "i feel dead inside",
    "chat is deadass boring",
    "that song goes hard, i'm dead",
    "dead serious, stop it",
    "the battery died",
    "server is down",
    "this chat is great",
    "",
    "dead",
    # slang pack negatives: the laughing sense and other non-complaints
    "im dead af",
    "i'm dead af rn 😭",
    "that clip got me dead af",
    "he had me dead",
    "that movie was dead af funny",
    "bro fell dead af",
    "my phone ded",
    "dedicated to the grind",
    "whats dead may never die",
    # pronoun / bare-rn pack negatives: intensifier sense + laughing sense
    "this is dead serious",
    "it's dead serious",
    "i'm so dead",
    "that clip got me dead",
    # attributive-guard pack (2026-12-29): pronoun + dead used as an
    # adjective on a thing is NOT a server complaint -- never roast it.
    "this dead battery",
    "that dead plant",
    "this dead phone",
    # a dead thing with a bare-rn standalone shape: vetoed by the
    # device/thing exclusion, not a server complaint.
    "my phone is dead rn",
    "the battery is dead rn",
]


@pytest.mark.parametrize("text", POSITIVES)
def test_matcher_positives(text: str) -> None:
    assert matches_dead_server_complaint(text) is True


@pytest.mark.parametrize("text", NEGATIVES)
def test_matcher_negatives(text: str) -> None:
    assert matches_dead_server_complaint(text) is False


# ---------------------------------------------------------------------------
# Config + ping-role resolution
# ---------------------------------------------------------------------------


def test_config_defaults_off_with_default_cooldowns() -> None:
    config = parse_clapback_config({})
    assert config.enabled is False
    assert config.ping_role_id == 0
    assert config.channel_cooldown_seconds == clap.DEFAULT_CHANNEL_COOLDOWN_SECONDS
    assert config.user_cooldown_seconds == clap.DEFAULT_USER_COOLDOWN_SECONDS


def test_config_overrides_and_clamps() -> None:
    config = parse_clapback_config(
        {
            clap.ENABLED_KEY: True,
            clap.CHANNEL_COOLDOWN_KEY: 120,
            clap.USER_COOLDOWN_KEY: 999999999,
            clap.PING_ROLE_KEY: "42",
        }
    )
    assert config.enabled is True
    assert config.channel_cooldown_seconds == 120
    assert config.user_cooldown_seconds == clap.MAX_USER_COOLDOWN_SECONDS
    assert config.ping_role_id == 42


def test_ping_role_resolution_precedence() -> None:
    # Explicit clapback role wins over everything.
    assert resolve_ping_role_id({clap.PING_ROLE_KEY: 10, "stoner_role_id": 20}) == 10
    # Legacy Stoners role next.
    assert resolve_ping_role_id({"stoner_role_id": 20, "sesh_ping_role_id": 30}) == 20
    # Legacy sesh ping role last.
    assert resolve_ping_role_id({"sesh_ping_role_id": 30}) == 30
    # Nothing configured -> never guessed.
    assert resolve_ping_role_id({}) == 0


def test_ping_role_resolution_from_community_pings_v2() -> None:
    config = {
        "community_pings_v2": {
            "version": 2,
            "revision": 1,
            "groups": [{"key": "toke-community", "label": "Toke Community"}],
            "options": [
                {
                    "key": "stoners",
                    "role_id": "777",
                    "label": "Stoners",
                    "kind": "community",
                    "group_key": "toke-community",
                    "capabilities": ["toke_start", "toke_notify"],
                }
            ],
        }
    }
    assert resolve_ping_role_id(config) == 777


def test_custom_lines_replace_one_category_only() -> None:
    config = parse_clapback_config(
        {clap.LINES_KEY: {clap.CATEGORY_GENERIC: ["custom line"]}}
    )
    assert config.lines_for(clap.CATEGORY_GENERIC) == ("custom line",)
    assert config.lines_for(clap.CATEGORY_LIVES) == BUILTIN_LINES[clap.CATEGORY_LIVES]


# ---------------------------------------------------------------------------
# Category selection + line picking
# ---------------------------------------------------------------------------


def test_didnt_ping_only_when_role_configured_and_not_used() -> None:
    assert clap.CATEGORY_DIDNT_PING in eligible_categories(ping_role_id=5, did_ping=False)
    assert clap.CATEGORY_DIDNT_PING not in eligible_categories(ping_role_id=5, did_ping=True)
    assert clap.CATEGORY_DIDNT_PING not in eligible_categories(ping_role_id=0, did_ping=False)


def test_pick_never_uses_didnt_ping_without_role() -> None:
    config = parse_clapback_config({clap.ENABLED_KEY: True})
    rng = random.Random(7)
    for _ in range(60):
        picked = pick_clapback_line(config, did_ping=False, rng=rng)
        assert picked is not None
        assert picked[0] != clap.CATEGORY_DIDNT_PING


def test_pick_never_repeats_last_line_per_guild_state() -> None:
    config = parse_clapback_config(
        {clap.ENABLED_KEY: True, clap.LINES_KEY: {c: [f"{c}-a", f"{c}-b"] for c in clap.CATEGORIES}}
    )
    rng = random.Random(3)
    last = ""
    for _ in range(60):
        picked = pick_clapback_line(config, did_ping=True, last_line=last, rng=rng)
        assert picked is not None
        assert picked[1] != last
        last = picked[1]


def test_render_line_uses_configured_role_name_as_plain_text() -> None:
    line = render_line(BUILTIN_LINES[clap.CATEGORY_DIDNT_PING][0], ping_role_name="Sesh Squad")
    assert "@Sesh Squad" in line
    assert "<@&" not in line
    # Default name stays exactly as written.
    assert render_line(BUILTIN_LINES[clap.CATEGORY_DIDNT_PING][0]) == BUILTIN_LINES[clap.CATEGORY_DIDNT_PING][0]


def test_builtin_lines_never_contain_a_real_mention() -> None:
    for lines in BUILTIN_LINES.values():
        for line in lines:
            assert "<@&" not in line
            assert "<@" not in line


# ---------------------------------------------------------------------------
# New joiner category
# ---------------------------------------------------------------------------


def test_builtin_new_joiner_lines_verbatim() -> None:
    assert BUILTIN_LINES[clap.CATEGORY_NEW_JOINER] == (
        "you've been here 4 minutes and you're already leaving a yelp review. incredible",
        "you just joined. you haven't even seen the server yet and it's dead? ok",
        "walked in 2 minutes ago and declared the party over. stay awhile, you ARE the party",
        "brand new and already complaining. at least look around first, damn",
    )
    assert clap.CATEGORY_NEW_JOINER in clap.CATEGORIES
    assert clap.NEW_JOINER_WINDOW == timedelta(hours=24)


def test_is_new_joiner_window() -> None:
    now = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
    recent = SimpleNamespace(joined_at=now - timedelta(minutes=5))
    assert clap.is_new_joiner(recent, now=now) is True
    edge = SimpleNamespace(joined_at=now - timedelta(hours=24))
    assert clap.is_new_joiner(edge, now=now) is True
    old = SimpleNamespace(joined_at=now - timedelta(hours=25))
    assert clap.is_new_joiner(old, now=now) is False
    # Uncached / partial members are never treated as new joiners.
    assert clap.is_new_joiner(SimpleNamespace(joined_at=None), now=now) is False
    assert clap.is_new_joiner(SimpleNamespace(), now=now) is False


def test_new_joiner_eligible_categories_are_exclusive() -> None:
    # Even with a ping role configured and unused, only NEW_JOINER is eligible.
    assert eligible_categories(ping_role_id=5, did_ping=False, new_joiner=True) == (
        clap.CATEGORY_NEW_JOINER,
    )
    assert eligible_categories(ping_role_id=0, did_ping=True, new_joiner=True) == (
        clap.CATEGORY_NEW_JOINER,
    )
    # And it never leaks into the normal rotation.
    assert clap.CATEGORY_NEW_JOINER not in eligible_categories(
        ping_role_id=5, did_ping=False
    )


def test_pick_new_joiner_never_uses_didnt_ping() -> None:
    config = parse_clapback_config(
        {clap.ENABLED_KEY: True, clap.PING_ROLE_KEY: str(400)}
    )
    rng = random.Random(5)
    for _ in range(60):
        picked = pick_clapback_line(config, did_ping=False, new_joiner=True, rng=rng)
        assert picked is not None
        assert picked[0] == clap.CATEGORY_NEW_JOINER
        assert picked[1] in BUILTIN_LINES[clap.CATEGORY_NEW_JOINER]


def test_custom_lines_replace_new_joiner_category() -> None:
    config = parse_clapback_config(
        {clap.LINES_KEY: {clap.CATEGORY_NEW_JOINER: ["fresh face, bold take"]}}
    )
    assert config.lines_for(clap.CATEGORY_NEW_JOINER) == ("fresh face, bold take",)
    # Other categories still fall back to the built-ins.
    assert config.lines_for(clap.CATEGORY_LIVES) == BUILTIN_LINES[clap.CATEGORY_LIVES]
    picked = pick_clapback_line(
        config, did_ping=False, new_joiner=True, rng=random.Random(1)
    )
    assert picked == (clap.CATEGORY_NEW_JOINER, "fresh face, bold take")


# ---------------------------------------------------------------------------
# Runtime with fakes
# ---------------------------------------------------------------------------

GUILD_ID = 100
CHANNEL_ID = 200
USER_ID = 300
ROLE_ID = 400


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _member(user_id: int, *, bot: bool = False, manage: bool = False, admin: bool = False, joined_at=None):
    return SimpleNamespace(
        id=user_id,
        bot=bot,
        guild_permissions=SimpleNamespace(manage_messages=manage, administrator=admin),
        joined_at=joined_at,
    )


def _guild(*, owner_id: int = 999, roles: dict | None = None):
    role_map = roles or {}
    return SimpleNamespace(
        id=GUILD_ID,
        owner_id=owner_id,
        owner=None,
        get_role=lambda rid: role_map.get(int(rid)),
        get_channel=lambda cid: None,
    )


def _channel(*, channel_id: int = CHANNEL_ID, type_=discord.ChannelType.text, category_id=None, parent_id=None, parent=None, name="general"):
    return SimpleNamespace(
        id=channel_id,
        type=type_,
        category_id=category_id,
        parent_id=parent_id,
        parent=parent,
        name=name,
        permissions_for=lambda member: SimpleNamespace(manage_messages=False, administrator=False),
    )


_DEFAULT = object()


def _message(content: str, *, author=None, guild=_DEFAULT, channel=None, webhook_id=None, role_mentions=()):
    message = SimpleNamespace(
        guild=_guild() if guild is _DEFAULT else guild,
        author=author if author is not None else _member(USER_ID),
        channel=channel if channel is not None else _channel(),
        content=content,
        webhook_id=webhook_id,
        type=discord.MessageType.default,
        role_mentions=list(role_mentions),
        reply=AsyncMock(),
    )
    return message


def _runtime(config: dict, clock: _Clock | None = None):
    async def loader(_guild_id: int):
        return dict(config)

    return DeadServerClapbackRuntime(
        SimpleNamespace(),
        config_loader=loader,
        rng=random.Random(11),
        clock=clock or _Clock(),
    )


ENABLED = {clap.ENABLED_KEY: True, "source": "supabase:guild_configs"}


def _reply_line(message) -> str:
    """The clapback line with the leading author mention stripped off."""
    content = message.reply.await_args.kwargs["content"]
    prefix = f"<@{message.author.id}> "
    assert content.startswith(prefix)
    return content[len(prefix):]


def test_runtime_fires_and_tags_the_complainer() -> None:
    runtime = _runtime(ENABLED)
    message = _message("dead server")
    assert asyncio.run(runtime.on_message(message)) is True
    message.reply.assert_awaited_once()
    kwargs = message.reply.await_args.kwargs
    # The author is tagged in the text, naturally leading the line.
    assert kwargs["content"].startswith(f"<@{USER_ID}> ")
    assert _reply_line(message) in {
        line for lines in BUILTIN_LINES.values() for line in lines
    }
    # allowed_mentions permits exactly that author -- and no roles/everyone.
    mentions = kwargs["allowed_mentions"]
    assert [int(getattr(user, "id", user)) for user in mentions.users] == [USER_ID]
    assert mentions.roles is False
    assert mentions.everyone is False
    assert mentions.replied_user is False
    assert mentions.to_dict() == {"users": [USER_ID], "parse": []}
    # The role is never pinged: no role-mention syntax anywhere in the text.
    assert "<@&" not in kwargs["content"]


def test_runtime_silent_when_toggle_off() -> None:
    runtime = _runtime({clap.ENABLED_KEY: False})
    message = _message("dead server")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_runtime_silent_for_non_matching_text() -> None:
    runtime = _runtime(ENABLED)
    message = _message("hello everyone, what's up")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


@pytest.mark.parametrize(
    "message",
    [
        _message("dead server", author=_member(USER_ID, bot=True)),
        _message("dead server", author=_member(999), guild=_guild(owner_id=999)),
        _message("dead server", author=_member(USER_ID, manage=True)),
        _message("dead server", author=_member(USER_ID, admin=True)),
        _message("dead server", webhook_id=12345),
        _message("dead server", guild=None),
        _message("dead server", channel=_channel(type_=discord.ChannelType.news)),
        _message("dead server", channel=_channel(type_=discord.ChannelType.forum)),
    ],
    ids=["bot", "owner", "manage-messages", "admin", "webhook", "dm", "news-channel", "forum-channel"],
)
def test_runtime_exemptions(message) -> None:
    runtime = _runtime(ENABLED)
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_runtime_skips_ticket_thread() -> None:
    parent = _channel(channel_id=201, category_id=555, name="ticket-42")
    thread = _channel(
        channel_id=202,
        type_=discord.ChannelType.public_thread,
        parent_id=201,
        parent=parent,
        name="ticket-42",
    )
    runtime = _runtime({**ENABLED, "ticket_category_id": "555"})
    message = _message("dead server", channel=thread)
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_runtime_channel_and_user_cooldowns() -> None:
    clock = _Clock()
    runtime = _runtime(ENABLED, clock=clock)
    first = _message("dead server")
    assert asyncio.run(runtime.on_message(first)) is True

    # Same channel, different user: channel cooldown blocks.
    second = _message("chat is dead", author=_member(301))
    assert asyncio.run(runtime.on_message(second)) is False

    # Different channel, same user: user cooldown blocks.
    third = _message("chat is dead", channel=_channel(channel_id=201))
    assert asyncio.run(runtime.on_message(third)) is False

    # After both cooldowns pass, it fires again -- with a different line.
    clock.now += clap.DEFAULT_USER_COOLDOWN_SECONDS + 1
    fourth = _message("chat is dead", channel=_channel(channel_id=201))
    assert asyncio.run(runtime.on_message(fourth)) is True
    assert fourth.reply.await_args.kwargs["content"] != first.reply.await_args.kwargs["content"]


def test_runtime_didnt_ping_lines_only_without_role_mention() -> None:
    config = {**ENABLED, clap.PING_ROLE_KEY: str(ROLE_ID)}
    guild = _guild(roles={ROLE_ID: SimpleNamespace(id=ROLE_ID, name="Stoners")})

    runtime = _runtime(config)
    seen_categories = set()
    clock = _Clock()
    runtime._clock = clock
    for index in range(40):
        clock.now += 7200
        message = _message(
            "dead server",
            author=_member(1000 + index),
            guild=guild,
            channel=_channel(channel_id=500 + index),
        )
        assert asyncio.run(runtime.on_message(message)) is True
        assert "<@&" not in message.reply.await_args.kwargs["content"]
        if _reply_line(message) in BUILTIN_LINES[clap.CATEGORY_DIDNT_PING]:
            seen_categories.add(clap.CATEGORY_DIDNT_PING)
    assert clap.CATEGORY_DIDNT_PING in seen_categories

    # When the complainer DID ping the role, those lines never appear.
    runtime2 = _runtime(config)
    runtime2._clock = clock
    role = SimpleNamespace(id=ROLE_ID, name="Stoners")
    for index in range(40):
        clock.now += 7200
        message = _message(
            "dead server",
            author=_member(2000 + index),
            guild=guild,
            channel=_channel(channel_id=900 + index),
            role_mentions=[role],
        )
        assert asyncio.run(runtime2.on_message(message)) is True
        assert _reply_line(message) not in BUILTIN_LINES[clap.CATEGORY_DIDNT_PING]


def test_runtime_new_joiner_gets_only_new_joiner_lines() -> None:
    # Ping role configured and NOT used: DIDNT_PING would normally be
    # eligible, but a brand-new member must draw only new-joiner lines.
    config = {**ENABLED, clap.PING_ROLE_KEY: str(ROLE_ID)}
    guild = _guild(roles={ROLE_ID: SimpleNamespace(id=ROLE_ID, name="Stoners")})
    runtime = _runtime(config)
    clock = _Clock()
    runtime._clock = clock
    joined = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index in range(30):
        clock.now += 7200
        message = _message(
            "dead server",
            author=_member(3000 + index, joined_at=joined),
            guild=guild,
            channel=_channel(channel_id=700 + index),
        )
        assert asyncio.run(runtime.on_message(message)) is True
        line = _reply_line(message)
        assert line in BUILTIN_LINES[clap.CATEGORY_NEW_JOINER]
        assert line not in BUILTIN_LINES[clap.CATEGORY_DIDNT_PING]


def test_runtime_joined_25h_ago_uses_normal_rotation() -> None:
    runtime = _runtime(ENABLED)
    joined = datetime.now(timezone.utc) - timedelta(hours=25)
    message = _message("dead server", author=_member(USER_ID, joined_at=joined))
    assert asyncio.run(runtime.on_message(message)) is True
    line = _reply_line(message)
    assert line not in BUILTIN_LINES[clap.CATEGORY_NEW_JOINER]
    normal = {
        text
        for category, lines in BUILTIN_LINES.items()
        if category != clap.CATEGORY_NEW_JOINER
        for text in lines
    }
    assert line in normal


def test_runtime_joined_at_none_uses_normal_rotation() -> None:
    runtime = _runtime(ENABLED)
    message = _message("dead server", author=_member(USER_ID, joined_at=None))
    assert asyncio.run(runtime.on_message(message)) is True
    assert _reply_line(message) not in BUILTIN_LINES[clap.CATEGORY_NEW_JOINER]


def test_runtime_unavailable_config_is_silent() -> None:
    runtime = _runtime({**ENABLED, "source": "unavailable:db_read_failed"})
    message = _message("dead server")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_ensure_runtime_registers_one_listener() -> None:
    calls: list = []
    bot = SimpleNamespace(add_listener=lambda func, event: calls.append((func, event)))
    first = clap.ensure_dead_server_clapback_runtime(bot)
    second = clap.ensure_dead_server_clapback_runtime(bot)
    assert first is second
    assert len(calls) == 1
    assert calls[0][1] == "on_message"


# ---------------------------------------------------------------------------
# Panel surface
# ---------------------------------------------------------------------------


def test_status_embed_reflects_state_and_role() -> None:
    off = clapback_status_embed(parse_clapback_config({}))
    assert "Off" in off.description
    on = clapback_status_embed(
        parse_clapback_config({clap.ENABLED_KEY: True, clap.PING_ROLE_KEY: "5"}),
        ping_role_name="Stoners",
    )
    assert "On" in on.description
    joined = "\n".join(str(field.value) for field in on.fields)
    assert "@Stoners" in joined
    assert "<@&" not in joined


def test_community_tools_view_contains_clapback_button() -> None:
    # Menu Phase 0 (2026-11-21): the registry groups Clapbacks under
    # Community Tools' "Server tools", so the tools menu links it again.
    # CI repair: the flat home view hit the mobile dense-panel limit, so
    # the Clapbacks button now lives in the Fun, Links & More section.
    home = CommunityToolsView(123)
    home_labels = {
        str(getattr(item, "label", "") or "")
        for item in home.children
        if str(getattr(item, "label", "") or "")
    }
    assert "Fun & Links" in home_labels
    assert sum(isinstance(item, discord.ui.Button) for item in home.children) == 6
    view = CommunityToolsMoreView(123)
    labels = {
        str(getattr(item, "label", "") or "")
        for item in view.children
        if str(getattr(item, "label", "") or "")
    }
    assert "Clapbacks" in labels
    assert sum(isinstance(item, discord.ui.Button) for item in view.children) == 5


def test_clapback_destination_is_registered_with_community_server_tools() -> None:
    feature = navigation_registry.feature_by_key("dead_server_clapbacks")
    assert feature is not None
    assert feature.label == "Dead Server Clapbacks"
    assert feature.category == "community"
    assert feature.manager_only is True
    assert navigation_registry.FEATURE_GROUPS[feature.key] == "Server tools"
    assert feature.key in surface._FEATURE_ROUTE_KEYS
    grouped = dict(navigation_registry.grouped_features("community"))
    assert feature in grouped["Server tools"]
    assert navigation_registry.search_features("dead server clapbacks")[0].key == feature.key


def test_clapback_destination_routes_to_existing_panel(monkeypatch) -> None:
    fake_open = AsyncMock()
    monkeypatch.setattr(clapback_panel, "open_dead_server_clapbacks", fake_open)
    interaction = SimpleNamespace(user=SimpleNamespace(id=42))

    asyncio.run(surface._route_feature(interaction, "dead_server_clapbacks"))

    fake_open.assert_awaited_once_with(interaction)


# ---------------------------------------------------------------------------
# Receipts + escalation: stats blob, tiers, receipts
# ---------------------------------------------------------------------------

NO_COOLDOWNS = {
    clap.CHANNEL_COOLDOWN_KEY: 0,
    clap.USER_COOLDOWN_KEY: 0,
}
ENABLED_NO_CD = {**ENABLED, **NO_COOLDOWNS}


class _StatsStore:
    """Fake durable stats store shared by a CAS writer and a loader."""

    def __init__(self, initial=None, *, fail: bool = False, contention_once: bool = False):
        self.blob = initial
        self.fail = fail
        self.contention_once = contention_once
        self.writes: list = []

    async def cas(self, guild_id, key, *, expected, value, source):
        assert key == clap.STATS_KEY
        if self.fail:
            raise RuntimeError("supabase is down")
        if self.contention_once:
            self.contention_once = False
            # Another process fires first: blob moves, this CAS loses.
            other, _ = clap.build_updated_stats(
                clap.parse_clapback_stats(self.blob), 4242, last_at="2026-12-18T00:00:00+00:00"
            )
            self.blob = other
            return False, {}
        if self.blob != expected:
            return False, {}
        self.blob = value
        self.writes.append(value)
        return True, {}

    def loader(self, base: dict):
        store = self

        async def load(_guild_id: int):
            config = dict(base)
            if store.blob is not None:
                config[clap.STATS_KEY] = store.blob
            return config

        return load


def _runtime_with_store(store: _StatsStore, config: dict, clock=None):
    return DeadServerClapbackRuntime(
        SimpleNamespace(),
        config_loader=store.loader(config),
        rng=random.Random(11),
        clock=clock or _Clock(),
        stats_writer=store.cas,
    )


def test_stats_blob_shape_and_parse() -> None:
    blob, count = clap.build_updated_stats({}, USER_ID, last_at="2026-12-18T00:00:00+00:00")
    assert count == 1
    assert blob == {
        "users": {str(USER_ID): {"count": 1, "last_at": "2026-12-18T00:00:00+00:00"}},
        "total": 1,
    }
    blob2, count2 = clap.build_updated_stats(blob, USER_ID, last_at="2026-12-18T01:00:00+00:00")
    assert count2 == 2
    assert blob2["total"] == 2
    # Malformed blobs read as empty, never crash.
    assert clap.parse_clapback_stats(None) == {"users": {}, "total": 0}
    assert clap.parse_clapback_stats({"users": {"x": {"count": "no"}}, "total": -5}) == {
        "users": {},
        "total": 0,
    }
    config = parse_clapback_config({clap.STATS_KEY: blob2})
    assert config.stats_total == 2
    assert clap.stats_user_count(config.stats, USER_ID) == 2


def test_stats_pruning_drops_lowest_count_then_oldest() -> None:
    users = {
        str(1000 + i): {"count": 1, "last_at": f"2026-12-{(i % 28) + 1:02d}T00:00:00+00:00"}
        for i in range(200)
    }
    # The brand-new user makes 201; one of the count-1 users must go.
    blob, count = clap.build_updated_stats(
        {"users": users, "total": 200}, 9999, last_at="2026-12-18T00:00:00+00:00"
    )
    assert count == 1
    assert len(blob["users"]) == clap.STATS_MAX_USERS == 200
    assert "9999" in blob["users"]
    assert blob["total"] == 201
    # A high-count user is never pruned over a low-count one.
    users2 = {str(2000 + i): {"count": 1, "last_at": "2026-12-01T00:00:00+00:00"} for i in range(199)}
    users2["7"] = {"count": 50, "last_at": "2026-01-01T00:00:00+00:00"}
    blob2, _ = clap.build_updated_stats(
        {"users": users2, "total": 248}, 9999, last_at="2026-12-18T00:00:00+00:00"
    )
    assert len(blob2["users"]) == 200
    assert blob2["users"]["7"]["count"] == 50


def test_count_increments_only_on_actual_fire() -> None:
    store = _StatsStore()
    runtime = _runtime_with_store(store, ENABLED)  # default cooldowns on
    first = _message("dead server")
    assert asyncio.run(runtime.on_message(first)) is True
    assert clap.stats_user_count(store.blob, USER_ID) == 1
    assert store.blob["total"] == 1

    # Cooldown-blocked attempt: no increment.
    blocked = _message("dead server")
    assert asyncio.run(runtime.on_message(blocked)) is False
    assert clap.stats_user_count(store.blob, USER_ID) == 1

    # Exempt attempt (bot author): no increment.
    exempt = _message("dead server", author=_member(777, bot=True))
    assert asyncio.run(runtime.on_message(exempt)) is False
    assert store.blob["total"] == 1

    # Non-complaint: no increment.
    plain = _message("hello everyone")
    assert asyncio.run(runtime.on_message(plain)) is False
    assert store.blob["total"] == 1


def test_cas_contention_retries_and_counts_both_fires() -> None:
    store = _StatsStore(contention_once=True)
    runtime = _runtime_with_store(store, ENABLED_NO_CD)
    message = _message("dead server")
    assert asyncio.run(runtime.on_message(message)) is True
    # The competing fire landed (user 4242) AND ours did too.
    assert clap.stats_user_count(store.blob, 4242) == 1
    assert clap.stats_user_count(store.blob, USER_ID) == 1
    assert store.blob["total"] == 2


def test_cas_failure_still_fires_with_in_memory_count() -> None:
    store = _StatsStore(fail=True)
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {clap.CATEGORY_REPEAT: ["repeat fire number {count}"]},
    }
    runtime = _runtime_with_store(store, config)
    first = _message("dead server")
    assert asyncio.run(runtime.on_message(first)) is True
    second = _message("dead server")
    assert asyncio.run(runtime.on_message(second)) is True
    # Second fire is tier 2 purely from the in-memory fallback count.
    assert _reply_line(second) == "repeat fire number 2"
    assert store.blob is None


def test_tier_selection_at_counts_1_2_3() -> None:
    config = parse_clapback_config(
        {
            clap.ENABLED_KEY: True,
            clap.LINES_KEY: {
                clap.CATEGORY_REPEAT: ["tier two, complaint {count}"],
                clap.CATEGORY_CHRONIC: ["tier three, complaint {count}"],
            },
        }
    )
    picked = pick_clapback_line(config, did_ping=True, count=2, rng=random.Random(1))
    assert picked == (clap.CATEGORY_REPEAT, "tier two, complaint 2")
    picked = pick_clapback_line(config, did_ping=True, count=3, rng=random.Random(1))
    assert picked == (clap.CATEGORY_CHRONIC, "tier three, complaint 3")
    picked = pick_clapback_line(config, did_ping=True, count=9, rng=random.Random(1))
    assert picked == (clap.CATEGORY_CHRONIC, "tier three, complaint 9")
    # Count 1 never touches the tier categories.
    for seed in range(30):
        picked = pick_clapback_line(config, did_ping=True, count=1, rng=random.Random(seed))
        assert picked is not None
        assert picked[0] not in (clap.CATEGORY_REPEAT, clap.CATEGORY_CHRONIC)
    assert clap.tier_category(1) is None
    assert clap.tier_category(2) == clap.CATEGORY_REPEAT
    assert clap.tier_category(3) == clap.CATEGORY_CHRONIC


def test_runtime_escalates_across_fires() -> None:
    store = _StatsStore()
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {
            clap.CATEGORY_REPEAT: ["second time, {count} complaints"],
            clap.CATEGORY_CHRONIC: ["chronic, {count} complaints"],
        },
    }
    runtime = _runtime_with_store(store, config)
    lines = []
    for _ in range(3):
        message = _message("dead server")
        assert asyncio.run(runtime.on_message(message)) is True
        lines.append(_reply_line(message))
    assert lines[1] == "second time, 2 complaints"
    assert lines[2] == "chronic, 3 complaints"
    assert clap.stats_user_count(store.blob, USER_ID) == 3


def test_new_joiner_beats_tier_3() -> None:
    store = _StatsStore()
    runtime = _runtime_with_store(store, ENABLED_NO_CD)
    joined = datetime.now(timezone.utc) - timedelta(minutes=10)
    for _ in range(3):
        message = _message("dead server", author=_member(USER_ID, joined_at=joined))
        assert asyncio.run(runtime.on_message(message)) is True
        assert _reply_line(message) in BUILTIN_LINES[clap.CATEGORY_NEW_JOINER]
    # The fires still counted -- escalation was outranked, not skipped.
    assert clap.stats_user_count(store.blob, USER_ID) == 3


def test_receipt_template_needs_its_fact_pick_level() -> None:
    config = parse_clapback_config(
        {
            clap.ENABLED_KEY: True,
            clap.LINES_KEY: {
                clap.CATEGORY_REPEAT: ["your last message was {days_away} days ago"],
            },
        }
    )
    # Fact unknown: the only repeat line is ineligible -> normal fallback.
    picked = pick_clapback_line(config, did_ping=True, count=2, rng=random.Random(1))
    assert picked is not None
    assert picked[0] != clap.CATEGORY_REPEAT
    # Fact known: the receipt line renders with the real number.
    picked = pick_clapback_line(
        config, did_ping=True, count=2, days_away=9, rng=random.Random(1)
    )
    assert picked == (clap.CATEGORY_REPEAT, "your last message was 9 days ago")


def test_days_away_receipt_at_runtime() -> None:
    store = _StatsStore()
    clock = _Clock()
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {
            clap.CATEGORY_REPEAT: ["{days_away} days away, then 'dead server'"],
        },
    }
    runtime = _runtime_with_store(store, config, clock=clock)
    # A real message, then 9 days of silence.
    assert asyncio.run(runtime.on_message(_message("hello everyone"))) is False
    clock.now += 9 * 24 * 60 * 60
    first = _message("dead server")
    assert asyncio.run(runtime.on_message(first)) is True
    second = _message("dead server")
    assert asyncio.run(runtime.on_message(second)) is True
    assert _reply_line(second) == "9 days away, then 'dead server'"


def test_days_away_receipt_needs_two_full_days() -> None:
    store = _StatsStore()
    clock = _Clock()
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {
            clap.CATEGORY_REPEAT: ["{days_away} days away"],
        },
    }
    runtime = _runtime_with_store(store, config, clock=clock)
    assert asyncio.run(runtime.on_message(_message("hello everyone"))) is False
    clock.now += int(1.5 * 24 * 60 * 60)  # 1.5 days: below the 2-day floor
    assert asyncio.run(runtime.on_message(_message("dead server"))) is True
    second = _message("dead server")
    assert asyncio.run(runtime.on_message(second)) is True
    # Tier-2 line was ineligible, so a normal line fired instead.
    assert _reply_line(second) != "1 days away"
    assert "{" not in _reply_line(second)


def test_recent_typers_receipt_at_runtime() -> None:
    store = _StatsStore()
    clock = _Clock()
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {
            clap.CATEGORY_REPEAT: ["{recent_typers} people just typed in here"],
        },
    }
    runtime = _runtime_with_store(store, config, clock=clock)
    first = _message("dead server")
    assert asyncio.run(runtime.on_message(first)) is True
    # Only 2 other typers: below the >=3 threshold, tier line ineligible.
    for uid in (401, 402):
        assert asyncio.run(runtime.on_message(_message("hi", author=_member(uid)))) is False
    second = _message("dead server")
    assert asyncio.run(runtime.on_message(second)) is True
    assert _reply_line(second) != "2 people just typed in here"
    # A third distinct typer inside the window makes the receipt true.
    assert asyncio.run(runtime.on_message(_message("hi", author=_member(403)))) is False
    third = _message("dead server")
    assert asyncio.run(runtime.on_message(third)) is True
    # Third fire is tier 3; chronic has no override, but the repeat
    # receipt line must not leak into it -- chronic built-ins render
    # only with facts they can fill, and {recent_typers} IS known, so a
    # chronic receipt line is acceptable; anything else must be a plain
    # chronic/normal line with no unfilled placeholders.
    assert "{" not in _reply_line(third)


def test_recent_typers_receipt_line_at_repeat_tier() -> None:
    store = _StatsStore()
    clock = _Clock()
    config = {
        **ENABLED_NO_CD,
        clap.LINES_KEY: {
            clap.CATEGORY_REPEAT: ["{recent_typers} people just typed in here"],
        },
    }
    runtime = _runtime_with_store(store, config, clock=clock)
    for uid in (401, 402, 403):
        assert asyncio.run(runtime.on_message(_message("hi", author=_member(uid)))) is False
    assert asyncio.run(runtime.on_message(_message("dead server"))) is True
    second = _message("dead server")
    assert asyncio.run(runtime.on_message(second)) is True
    assert _reply_line(second) == "3 people just typed in here"


def test_custom_lines_replace_repeat_and_chronic_categories() -> None:
    config = parse_clapback_config(
        {
            clap.LINES_KEY: {
                clap.CATEGORY_REPEAT: ["custom repeat"],
                clap.CATEGORY_CHRONIC: ["custom chronic"],
            }
        }
    )
    assert config.lines_for(clap.CATEGORY_REPEAT) == ("custom repeat",)
    assert config.lines_for(clap.CATEGORY_CHRONIC) == ("custom chronic",)
    assert config.lines_for(clap.CATEGORY_LIVES) == BUILTIN_LINES[clap.CATEGORY_LIVES]
    assert clap.CATEGORY_REPEAT in clap.CATEGORIES
    assert clap.CATEGORY_CHRONIC in clap.CATEGORIES


def test_builtin_receipt_lines_have_only_known_placeholders() -> None:
    import re as _re

    allowed = {"{count}", "{days_away}", "{recent_typers}"}
    for category in (clap.CATEGORY_REPEAT, clap.CATEGORY_CHRONIC):
        assert len(BUILTIN_LINES[category]) == 5
        for line in BUILTIN_LINES[category]:
            assert set(_re.findall(r"\{[^}]+\}", line)) <= allowed
            assert line.count("💀") + line.count("😭") <= 1


def test_status_embed_shows_total_only_when_positive() -> None:
    with_total = clapback_status_embed(
        parse_clapback_config(
            {clap.ENABLED_KEY: True, clap.STATS_KEY: {"users": {}, "total": 7}}
        )
    )
    # The total rides in the description: the mobile panel enforcer caps
    # this embed's field count, so it must not add a field.
    assert "7" in str(with_total.description or "")

    zero = clapback_status_embed(parse_clapback_config({clap.ENABLED_KEY: True}))
    assert "fired so far" not in str(zero.description or "")
    assert len(with_total.fields) == len(zero.fields)


# ---------------------------------------------------------------------------
# Conversation-context guard: classification + pure helpers
# ---------------------------------------------------------------------------


def test_match_kind_explicit_subjects() -> None:
    for text in ("server is dead", "chat dead", "ts dead", "dead server",
                 "this place is dead", "this shit is ded"):
        assert clap.match_kind(text) == clap.MATCH_EXPLICIT, text


def test_match_kind_ambiguous_forms() -> None:
    for text in ("it's dead", "dead rn", "so fucking dead rn",
                 "it's so fucking dead rn", "this is so dead"):
        assert clap.match_kind(text) == clap.MATCH_AMBIGUOUS, text


def test_match_kind_none() -> None:
    for text in ("this dead battery", "hello everyone", "i'm dead af",
                 "my phone is dead", ""):
        assert clap.match_kind(text) is None, text


def test_establishes_subject_is_topic_free() -> None:
    assert clap.establishes_subject(
        "my tomato plant is wilting and the leaves are yellow"
    )
    assert clap.establishes_subject("the alternator gave out on the highway")
    assert not clap.establishes_subject("lol")
    assert not clap.establishes_subject("yeah")
    assert not clap.establishes_subject("ok")


def test_shared_non_server_topic_needs_two_people_and_no_server_signal() -> None:
    assert clap.shared_non_server_topic(
        [(1, "my car won't start"), (2, "sounds like the starter motor")]
    )
    assert not clap.shared_non_server_topic([(1, "my car won't start")])
    assert not clap.shared_non_server_topic(
        [(1, "my car won't start"), (2, "server is busy tonight")]
    )
    assert not clap.shared_non_server_topic([])


# ---------------------------------------------------------------------------
# Conversation-context guard: runtime behaviour
# ---------------------------------------------------------------------------


def _feed(runtime, content: str, author_id: int):
    message = _message(content, author=_member(author_id))
    assert asyncio.run(runtime.on_message(message)) is False
    return message


def _reply_trigger(content: str, referenced: str):
    message = _message(content)
    message.reference = SimpleNamespace(
        resolved=SimpleNamespace(content=referenced)
    )
    return message


def test_context_phone_conversation_suppresses_its_dead() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "my phone won't charge at all today", 401)
    _feed(runtime, "battery is draining fast and the screen keeps flickering", 402)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()
    # Suppression is not a complaint: no count, no cooldown recorded.
    assert runtime._fallback_counts == {}
    assert runtime._user_last == {}
    assert runtime._channel_last == {}


def test_context_reply_to_phone_message_suppresses() -> None:
    runtime = _runtime(ENABLED)
    message = _reply_trigger(
        "it's dead", "my phone battery is dying and the charger won't work"
    )
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_context_reply_to_car_message_suppresses() -> None:
    runtime = _runtime(ENABLED)
    message = _reply_trigger(
        "it's dead", "my car won't start, it just clicks when i turn the key"
    )
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_context_reply_to_server_message_still_fires() -> None:
    runtime = _runtime(ENABLED)
    message = _reply_trigger("it's dead", "is the server back up yet")
    assert asyncio.run(runtime.on_message(message)) is True
    message.reply.assert_awaited_once()


def test_context_phone_conversation_explicit_subject_still_fires() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "my phone won't charge at all today", 401)
    _feed(runtime, "battery is draining fast and the screen keeps flickering", 402)
    message = _message("server is dead")
    assert asyncio.run(runtime.on_message(message)) is True


def test_context_no_context_its_dead_still_fires() -> None:
    runtime = _runtime(ENABLED)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is True


def test_context_server_conversation_its_dead_still_fires() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "anyone hopping in vc for a sesh tonight", 401)
    _feed(runtime, "server was packed earlier, chat was moving", 402)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is True


def test_context_same_author_continuation_car() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "my truck won't start, think the alternator is gone", USER_ID)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_context_same_author_continuation_plant() -> None:
    runtime = _runtime(ENABLED)
    _feed(
        runtime,
        "my tomato plant is wilting and all the leaves turned yellow",
        USER_ID,
    )
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_context_same_author_server_statement_still_fires() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "the server was busy earlier tonight honestly", USER_ID)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is True


def test_context_same_author_continuation_window_expires() -> None:
    clock = _Clock()
    runtime = _runtime(ENABLED, clock=clock)
    _feed(runtime, "my truck won't start, think the alternator is gone", USER_ID)
    clock.now += 300.0  # past the 2-minute continuation window
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is True


def test_context_channel_topic_car_conversation() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "my car won't start this morning", 401)
    _feed(runtime, "sounds like the starter motor to me", 402)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()


def test_context_channel_topic_game_conversation() -> None:
    runtime = _runtime(ENABLED)
    _feed(runtime, "this valorant lobby keeps kicking me out", 401)
    _feed(runtime, "matchmaking in that game is broken today", 402)
    message = _message("it's dead")
    assert asyncio.run(runtime.on_message(message)) is False
    message.reply.assert_not_awaited()
