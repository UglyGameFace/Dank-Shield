"""VC Callouts (2026-12-31): a rotating pack of ready-made
voice-chat encouragement, a staff Call the Crew button, and two
default-off automatic nudges (dead-VC and alone-in-VC).

Owner-directed, in his words: people are afraid to be the first
one alone in VC, so VC stays dead; the messages should make
members feel at home, encourage them to join and tag others, not
be shy, be the one to start the party — "we're all shy hermit
crabs but we have each other, so we're never alone."

Owner clearance (2026-12-31): "Yes — go ahead with processing the
content in ~/workspace/dank-vc-callouts-20261231/repo despite this
newest flag".

Route tests follow the PR #1019 pattern: invoke the REAL route ->
opener chain (never mock the opener), stubbing only the data
layer. Press tests include a deliberately slow data layer proving
every press acknowledges (defers) before it loads anything — the
panel-trap lesson.
"""
from __future__ import annotations

import asyncio
import random
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import vc_callouts_runtime as runtime
from stoney_verify import vc_callouts_service as svc
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.commands_ext import public_vc_callouts as panel
from stoney_verify.vc_callouts_packs import ALONE_MESSAGES, CALLOUT_MESSAGES

GUILD_ID = 1514374173517152418
TEXT_ID = 555001
VOICE_ID = 555002
NOW = 1_700_000_000
EMOJI_RE = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeMember:
    def __init__(self, member_id, *, bot=False, status="online"):
        self.id = int(member_id)
        self.bot = bot
        self.status = status

    @property
    def mention(self):
        return f"<@{self.id}>"


class FakeVoiceChannel:
    def __init__(self, channel_id, members=(), *, connect=True):
        self.id = int(channel_id)
        self.members = list(members)
        self._connect = connect

    @property
    def mention(self):
        return f"<#{self.id}>"

    def permissions_for(self, role):
        return SimpleNamespace(connect=self._connect, view_channel=True)


class FakeTextChannel:
    def __init__(self, channel_id):
        self.id = int(channel_id)
        self.send = AsyncMock()

    @property
    def mention(self):
        return f"<#{self.id}>"

    def sent_texts(self):
        return [call.args[0] for call in self.send.await_args_list]


class FakeGuild:
    def __init__(self, *, name="The 420 Lobby", text_channels=(), voice_channels=(), members=(), default_role=None):
        self.id = GUILD_ID
        self.name = name
        self.default_role = default_role
        self._channels = {int(c.id): c for c in text_channels}
        self.voice_channels = list(voice_channels)
        self.members = list(members)

    def get_channel(self, channel_id):
        return self._channels.get(int(channel_id))


def _config_store(config=None, *, modlog=0):
    store = {"config": dict(config or {}), "modlog": modlog}

    async def fake_get(guild_id, **kwargs):
        return store["config"]

    async def fake_upsert(guild_id, payload):
        store["config"] = {**store["config"], **payload}

    async def fake_modlog(guild_id):
        return store["modlog"]

    return store, fake_get, fake_upsert, fake_modlog


def _patched(store, fake_get, fake_upsert, fake_modlog):
    return (
        patch.object(panel, "get_guild_config", new=fake_get),
        patch.object(panel, "upsert_guild_config", new=fake_upsert),
        patch.object(panel, "get_modlog_channel_id", new=fake_modlog),
        patch.object(runtime, "get_guild_config", new=fake_get),
        patch.object(runtime, "upsert_guild_config", new=fake_upsert),
        patch.object(runtime, "get_modlog_channel_id", new=fake_modlog),
    )


def _fake_interaction(*, guild, user_id=123456789, manager=True):
    state = {"done": False}

    async def _defer(**kwargs):
        state["done"] = True

    async def _send_message(**kwargs):
        state["done"] = True

    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=user_id),
        permissions=SimpleNamespace(manage_guild=manager, administrator=False),
        response=SimpleNamespace(
            is_done=lambda: state["done"],
            defer=AsyncMock(side_effect=_defer),
            send_message=AsyncMock(side_effect=_send_message),
            send_modal=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def _button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


def _sent(interaction):
    return interaction.response.send_message.await_args.kwargs


def _settings_of(store):
    return svc.settings_from_config(store["config"])


# ---------------------------------------------------------------------------
# 1. The pack itself
# ---------------------------------------------------------------------------

def test_pack_has_at_least_24_distinct_general_messages():
    assert len(CALLOUT_MESSAGES) >= 24
    assert len(set(CALLOUT_MESSAGES)) == len(CALLOUT_MESSAGES)
    assert len(ALONE_MESSAGES) >= 5
    assert len(set(ALONE_MESSAGES)) == len(ALONE_MESSAGES)
    assert not (set(CALLOUT_MESSAGES) & set(ALONE_MESSAGES))


def test_member_variable_lives_only_in_the_alone_subset():
    for template in CALLOUT_MESSAGES:
        assert "{member}" not in template, template
        assert "{server}" in template and "{channel}" in template, template
    for template in ALONE_MESSAGES:
        assert "{member}" in template, template
        assert "{server}" in template and "{channel}" in template, template


def test_every_template_carries_emoji():
    for template in CALLOUT_MESSAGES + ALONE_MESSAGES:
        assert EMOJI_RE.search(template), template


def test_templates_render_cleanly_for_server_name_shapes():
    for server_name in ("The 420 Lobby", "Gaming Hub", "x"):
        for template in CALLOUT_MESSAGES:
            for mention in (f"<#{VOICE_ID}>", None):
                rendered = svc.render_callout(
                    template, server_name=server_name, channel_mention=mention,
                )
                assert "The The" not in rendered, (server_name, template)
                assert "{" not in rendered and "}" not in rendered, rendered
                assert rendered == " ".join(rendered.split()), rendered
        for template in ALONE_MESSAGES:
            rendered = svc.render_callout(
                template, server_name=server_name,
                channel_mention=f"<#{VOICE_ID}>", member_mention="<@42>",
            )
            assert "The The" not in rendered, (server_name, template)
            assert "<@42>" in rendered and "{" not in rendered, rendered
            assert rendered == " ".join(rendered.split()), rendered


# ---------------------------------------------------------------------------
# 2. Settings: defaults, roundtrip, sanitising
# ---------------------------------------------------------------------------

def test_settings_default_to_manual_only():
    settings = svc.parse_settings(None)
    assert settings.channel_id == 0 and settings.ping_role_id == 0
    assert settings.dead_enabled is False and settings.alone_enabled is False
    assert settings.bag == () and settings.alone_bag == ()
    assert svc.settings_from_config({}) == svc.VcCalloutSettings()
    assert svc.settings_from_config({"vc_callouts_v1": {"dead_enabled": True}}).dead_enabled is True


def test_settings_roundtrip_and_sanitising():
    settings = svc.VcCalloutSettings(
        channel_id=TEXT_ID, ping_role_id=777, dead_enabled=True,
        bag=(3, 1), bag_last=9, alone_bag=(2,), alone_bag_last=1,
        last_dead_post_at=NOW, last_alone_post_at=((42, NOW),),
    )
    payload = svc.settings_payload(settings)
    assert svc.parse_settings(payload) == settings
    size = len(CALLOUT_MESSAGES)
    bad = svc.parse_settings({
        "bag": [0, 0, size + 5, -1], "bag_last": 9999,
        "last_alone_post_at": {"nope": 5, "42": "also-nope"},
    })
    assert bad.bag == (0,)
    assert bad.bag_last == -1
    assert bad.last_alone_post_at == ()


# ---------------------------------------------------------------------------
# 3. Shuffle-bag: full cycles, no seam repeat, independent bags
# ---------------------------------------------------------------------------

def test_shuffle_bag_full_cycles_never_repeat_within_or_across():
    for alone, messages in ((False, CALLOUT_MESSAGES), (True, ALONE_MESSAGES)):
        rng = random.Random(1234 + int(alone))
        settings = svc.VcCalloutSettings()
        drawn = []
        for _ in range(len(messages) * 2):
            template, settings = svc.draw_callout(settings, alone=alone, rng=rng)
            drawn.append(template)
        first, second = drawn[: len(messages)], drawn[len(messages):]
        assert sorted(first) == sorted(messages)
        assert sorted(second) == sorted(messages)
        assert first[-1] != second[0], "repeat across the reshuffle seam"


def test_general_and_alone_bags_are_independent():
    settings = svc.VcCalloutSettings()
    _t, after_general = svc.draw_callout(settings, rng=random.Random(1))
    assert len(after_general.bag) == len(CALLOUT_MESSAGES) - 1
    assert after_general.alone_bag == settings.alone_bag
    _t, after_alone = svc.draw_callout(settings, alone=True, rng=random.Random(1))
    assert len(after_alone.alone_bag) == len(ALONE_MESSAGES) - 1
    assert after_alone.bag == settings.bag


def test_preview_samples_render_without_touching_state():
    samples = svc.preview_callouts(server_name="The 420 Lobby", rng=random.Random(7))
    assert len(samples) == 3 and len(set(samples)) == 3
    assert all("The 420 Lobby" in s and "voice chat" in s for s in samples)


# ---------------------------------------------------------------------------
# 4. The two trigger rules, exactly as the panel states them
# ---------------------------------------------------------------------------

def test_dead_vc_rule_matrix():
    on = svc.VcCalloutSettings(dead_enabled=True)
    off = svc.VcCalloutSettings(dead_enabled=False)
    good = dict(empty_for_seconds=svc.DEAD_EMPTY_SECONDS, online_count=svc.DEAD_MIN_ONLINE, now=NOW)
    assert svc.dead_vc_should_post(on, **good) is True
    assert svc.dead_vc_should_post(off, **good) is False
    assert svc.dead_vc_should_post(on, **{**good, "empty_for_seconds": svc.DEAD_EMPTY_SECONDS - 1}) is False
    assert svc.dead_vc_should_post(on, **{**good, "online_count": svc.DEAD_MIN_ONLINE - 1}) is False
    cooling = svc.VcCalloutSettings(dead_enabled=True, last_dead_post_at=NOW - svc.DEAD_COOLDOWN_SECONDS + 1)
    assert svc.dead_vc_should_post(cooling, **good) is False
    cooled = svc.VcCalloutSettings(dead_enabled=True, last_dead_post_at=NOW - svc.DEAD_COOLDOWN_SECONDS)
    assert svc.dead_vc_should_post(cooled, **good) is True


def test_alone_rule_matrix():
    on = svc.VcCalloutSettings(alone_enabled=True)
    off = svc.VcCalloutSettings(alone_enabled=False)
    good = dict(member_id=42, sat_for_seconds=svc.ALONE_SIT_SECONDS, already_nudged=False, now=NOW)
    assert svc.alone_should_post(on, **good) is True
    assert svc.alone_should_post(off, **good) is False
    assert svc.alone_should_post(on, **{**good, "sat_for_seconds": svc.ALONE_SIT_SECONDS - 1}) is False
    assert svc.alone_should_post(on, **{**good, "already_nudged": True}) is False
    cooling = svc.VcCalloutSettings(
        alone_enabled=True, last_alone_post_at=((42, NOW - svc.ALONE_COOLDOWN_SECONDS + 1),),
    )
    assert svc.alone_should_post(cooling, **good) is False
    other_member = svc.VcCalloutSettings(
        alone_enabled=True, last_alone_post_at=((99, NOW),),
    )
    assert svc.alone_should_post(other_member, **good) is True


# ---------------------------------------------------------------------------
# 5. The send path: fire_callout
# ---------------------------------------------------------------------------

def test_fire_manual_posts_to_configured_channel_and_advances_bag():
    async def run():
        text_channel = FakeTextChannel(TEXT_ID)
        guild = FakeGuild(text_channels=[text_channel])
        store, fake_get, fake_upsert, fake_modlog = _config_store(
            {"vc_callouts_v1": svc.settings_payload(svc.VcCalloutSettings(channel_id=TEXT_ID))},
        )
        with patch.object(runtime, "get_guild_config", new=fake_get), \
                patch.object(runtime, "upsert_guild_config", new=fake_upsert), \
                patch.object(runtime, "get_modlog_channel_id", new=fake_modlog):
            outcome = await runtime.fire_callout(guild, kind="manual", now=NOW)
        assert outcome == "posted"
        assert len(text_channel.sent_texts()) == 1
        posted = text_channel.sent_texts()[0]
        rendered = {
            svc.render_callout(t, server_name="The 420 Lobby")
            for t in CALLOUT_MESSAGES
        }
        assert posted in rendered
        mentions = text_channel.send.await_args.kwargs["allowed_mentions"]
        assert mentions.everyone is False and mentions.users is False and mentions.roles is False
        saved = _settings_of(store)
        assert len(saved.bag) == len(CALLOUT_MESSAGES) - 1
    asyncio.run(run())


def test_fire_falls_back_to_modlog_and_reports_no_channel():
    async def run():
        modlog_channel = FakeTextChannel(555009)
        guild = FakeGuild(text_channels=[modlog_channel])
        store, fake_get, fake_upsert, fake_modlog = _config_store({}, modlog=555009)
        with patch.object(runtime, "get_guild_config", new=fake_get), \
                patch.object(runtime, "upsert_guild_config", new=fake_upsert), \
                patch.object(runtime, "get_modlog_channel_id", new=fake_modlog):
            assert await runtime.fire_callout(guild, kind="manual", now=NOW) == "posted"
        assert len(modlog_channel.sent_texts()) == 1
        # Nowhere configured at all: plain no_channel, and no draw burned.
        store2, g2, u2, m2 = _config_store({}, modlog=0)
        empty_guild = FakeGuild()
        with patch.object(runtime, "get_guild_config", new=g2), \
                patch.object(runtime, "upsert_guild_config", new=u2), \
                patch.object(runtime, "get_modlog_channel_id", new=m2):
            assert await runtime.fire_callout(empty_guild, kind="manual", now=NOW) == "no_channel"
        assert _settings_of(store2).bag == ()
    asyncio.run(run())


def test_fire_with_ping_role_prefixes_it_and_allows_only_it():
    async def run():
        text_channel = FakeTextChannel(TEXT_ID)
        guild = FakeGuild(text_channels=[text_channel])
        settings = svc.VcCalloutSettings(channel_id=TEXT_ID, ping_role_id=777)
        store, fake_get, fake_upsert, fake_modlog = _config_store(
            {"vc_callouts_v1": svc.settings_payload(settings)},
        )
        with patch.object(runtime, "get_guild_config", new=fake_get), \
                patch.object(runtime, "upsert_guild_config", new=fake_upsert), \
                patch.object(runtime, "get_modlog_channel_id", new=fake_modlog):
            assert await runtime.fire_callout(guild, kind="manual", now=NOW) == "posted"
        posted = text_channel.sent_texts()[0]
        assert posted.startswith("<@&777> ")
        mentions = text_channel.send.await_args.kwargs["allowed_mentions"]
        assert mentions.everyone is False and mentions.users is False
        assert isinstance(mentions.roles, list) and [r.id for r in mentions.roles] == [777]
    asyncio.run(run())


def test_fire_alone_draws_only_the_member_subset_and_records_cooldown():
    async def run():
        text_channel = FakeTextChannel(TEXT_ID)
        voice = FakeVoiceChannel(VOICE_ID)
        member = FakeMember(42)
        guild = FakeGuild(text_channels=[text_channel], voice_channels=[voice])
        settings = svc.VcCalloutSettings(channel_id=TEXT_ID, alone_enabled=True)
        store, fake_get, fake_upsert, fake_modlog = _config_store(
            {"vc_callouts_v1": svc.settings_payload(settings)},
        )
        with patch.object(runtime, "get_guild_config", new=fake_get), \
                patch.object(runtime, "upsert_guild_config", new=fake_upsert), \
                patch.object(runtime, "get_modlog_channel_id", new=fake_modlog):
            outcome = await runtime.fire_callout(
                guild, kind="alone", member=member, voice_channel=voice, now=NOW,
            )
        assert outcome == "posted"
        posted = text_channel.sent_texts()[0]
        rendered = {
            svc.render_callout(t, server_name="The 420 Lobby",
                               channel_mention=f"<#{VOICE_ID}>", member_mention="<@42>")
            for t in ALONE_MESSAGES
        }
        assert posted in rendered and "<@42>" in posted and f"<#{VOICE_ID}>" in posted
        mentions = text_channel.send.await_args.kwargs["allowed_mentions"]
        assert mentions.users is False  # the named member is shown, never pinged
        saved = _settings_of(store)
        assert len(saved.alone_bag) == len(ALONE_MESSAGES) - 1
        assert saved.bag == ()  # the general bag was not touched
        assert dict(saved.last_alone_post_at) == {42: NOW}
    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. The worker: dead-VC and alone-in-VC passes
# ---------------------------------------------------------------------------

def _guild_with(store_settings, *, voice_channels, members, extra_config=None, default_role=None):
    text_channel = FakeTextChannel(TEXT_ID)
    guild = FakeGuild(text_channels=[text_channel], voice_channels=voice_channels, members=members, default_role=default_role)
    store, fake_get, fake_upsert, fake_modlog = _config_store(
        {"vc_callouts_v1": svc.settings_payload(store_settings), **dict(extra_config or {})},
    )
    return guild, text_channel, store, fake_get, fake_upsert, fake_modlog


def test_worker_dead_vc_fires_after_two_empty_hours():
    async def run():
        runtime._DEAD_SINCE.clear()
        members = [FakeMember(100 + i) for i in range(5)]
        guild, text_channel, _store, g, u, m = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
            voice_channels=[FakeVoiceChannel(VOICE_ID)], members=members,
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch.object(runtime, "get_guild_config", new=g), \
                patch.object(runtime, "upsert_guild_config", new=u), \
                patch.object(runtime, "get_modlog_channel_id", new=m):
            await runtime.run_callout_pass(bot, now=NOW)
            assert text_channel.sent_texts() == []  # clock just started
            await runtime.run_callout_pass(bot, now=NOW + svc.DEAD_EMPTY_SECONDS - 60)
            assert text_channel.sent_texts() == []
            outcomes = await runtime.run_callout_pass(bot, now=NOW + svc.DEAD_EMPTY_SECONDS)
            assert outcomes[GUILD_ID].startswith("dead:posted")
            assert len(text_channel.sent_texts()) == 1
            # Cooldown: still empty hours later, no second post inside 6h.
            await runtime.run_callout_pass(bot, now=NOW + svc.DEAD_EMPTY_SECONDS + 3600)
            assert len(text_channel.sent_texts()) == 1
    asyncio.run(run())


def test_worker_dead_vc_counterexamples_do_not_fire():
    async def run():
        runtime._DEAD_SINCE.clear()
        # Only 4 members online (the 5th is offline, the 6th is a bot).
        members = [FakeMember(100 + i) for i in range(4)] + [
            FakeMember(200, status="offline"), FakeMember(201, bot=True),
        ]
        guild, text_channel, _s, g, u, m = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
            voice_channels=[FakeVoiceChannel(VOICE_ID)], members=members,
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch.object(runtime, "get_guild_config", new=g), \
                patch.object(runtime, "upsert_guild_config", new=u), \
                patch.object(runtime, "get_modlog_channel_id", new=m):
            await runtime.run_callout_pass(bot, now=NOW)
            await runtime.run_callout_pass(bot, now=NOW + svc.DEAD_EMPTY_SECONDS + 60)
            assert text_channel.sent_texts() == []
        # Someone sitting in voice resets the empty clock.
        runtime._DEAD_SINCE.clear()
        members = [FakeMember(100 + i) for i in range(5)]
        occupied = FakeVoiceChannel(VOICE_ID, members=[FakeMember(100)])
        guild2, text2, _s2, g2, u2, m2 = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
            voice_channels=[occupied], members=members,
        )
        bot2 = SimpleNamespace(guilds=[guild2])
        with patch.object(runtime, "get_guild_config", new=g2), \
                patch.object(runtime, "upsert_guild_config", new=u2), \
                patch.object(runtime, "get_modlog_channel_id", new=m2):
            await runtime.run_callout_pass(bot2, now=NOW)
            occupied.members = []
            await runtime.run_callout_pass(bot2, now=NOW + svc.DEAD_EMPTY_SECONDS + 60)
            assert text2.sent_texts() == []  # empty only since the last pass
    asyncio.run(run())


def test_worker_alone_nudge_timing_cooldown_and_same_sitting():
    async def run():
        runtime._ALONE_SITTINGS.clear()
        member = FakeMember(42)
        voice = FakeVoiceChannel(VOICE_ID, members=[member])
        guild, text_channel, _s, g, u, m = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID, alone_enabled=True),
            voice_channels=[voice], members=[member],
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch.object(runtime, "get_guild_config", new=g), \
                patch.object(runtime, "upsert_guild_config", new=u), \
                patch.object(runtime, "get_modlog_channel_id", new=m):
            await runtime.run_callout_pass(bot, now=NOW)
            await runtime.run_callout_pass(bot, now=NOW + svc.ALONE_SIT_SECONDS - 1)
            assert text_channel.sent_texts() == []  # not five minutes yet
            await runtime.run_callout_pass(bot, now=NOW + svc.ALONE_SIT_SECONDS)
            assert len(text_channel.sent_texts()) == 1
            assert "<@42>" in text_channel.sent_texts()[0]
            # Same sitting: never twice.
            await runtime.run_callout_pass(bot, now=NOW + svc.ALONE_SIT_SECONDS + 600)
            assert len(text_channel.sent_texts()) == 1
            # They leave, come back inside the 3h cooldown: still no post.
            voice.members = []
            await runtime.run_callout_pass(bot, now=NOW + svc.ALONE_SIT_SECONDS + 700)
            voice.members = [member]
            t2 = NOW + svc.ALONE_SIT_SECONDS + 800
            await runtime.run_callout_pass(bot, now=t2)
            await runtime.run_callout_pass(bot, now=t2 + svc.ALONE_SIT_SECONDS)
            assert len(text_channel.sent_texts()) == 1
    asyncio.run(run())


def test_worker_skips_guilds_with_both_nudges_off():
    async def run():
        runtime._DEAD_SINCE.clear()
        runtime._ALONE_SITTINGS.clear()
        member = FakeMember(42)
        voice = FakeVoiceChannel(VOICE_ID, members=[member])
        guild, text_channel, _s, g, u, m = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID),  # both toggles OFF
            voice_channels=[voice], members=[member] * 1 + [FakeMember(i) for i in range(5)],
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch.object(runtime, "get_guild_config", new=g), \
                patch.object(runtime, "upsert_guild_config", new=u), \
                patch.object(runtime, "get_modlog_channel_id", new=m):
            outcomes = await runtime.run_callout_pass(bot, now=NOW + 10 * 3600)
        assert outcomes == {}
        assert text_channel.sent_texts() == []
        assert runtime._ALONE_SITTINGS == {}
    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Real route -> opener chain, presses, defer-first
# ---------------------------------------------------------------------------

def test_real_route_opens_panel_and_preview_costs_nothing():
    async def run():
        guild = FakeGuild()
        store, fake_get, fake_upsert, fake_modlog = _config_store({})
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            opener = _fake_interaction(guild=guild)
            await surface._route_feature(opener, "vc_callouts")
            sent = _sent(opener)
            assert sent["embed"].title == "📣 VC Callouts"
            view = sent["view"]
            assert isinstance(view, panel.VcCalloutsPanelView)
            press = _fake_interaction(guild=guild)
            await _button(view, "Preview a Few").callback(press)
            text = press.response.send_message.await_args.kwargs.get("content") or ""
            assert text.count("• ") == 3 and "does not use up" in text
            assert store["config"] == {}  # preview touched nothing
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_call_the_crew_posts_and_advances_the_bag():
    async def run():
        text_channel = FakeTextChannel(TEXT_ID)
        guild = FakeGuild(text_channels=[text_channel])
        store, fake_get, fake_upsert, fake_modlog = _config_store(
            {"vc_callouts_v1": svc.settings_payload(svc.VcCalloutSettings(channel_id=TEXT_ID))},
        )
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            opener = _fake_interaction(guild=guild)
            await panel.open_vc_callouts_panel(opener)
            view = _sent(opener)["view"]
            press = _fake_interaction(guild=guild)
            await _button(view, "Call the Crew").callback(press)
            press.response.defer.assert_awaited()  # acknowledged FIRST
            assert len(text_channel.sent_texts()) == 1
            note = press.followup.send.await_args.kwargs.get("content") or ""
            assert "Callout posted" in note
            assert len(_settings_of(store).bag) == len(CALLOUT_MESSAGES) - 1
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_call_the_crew_with_nowhere_to_post_refuses_plainly():
    async def run():
        guild = FakeGuild()
        store, fake_get, fake_upsert, fake_modlog = _config_store({}, modlog=0)
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            view = panel.VcCalloutsPanelView(owner_id=123456789, settings=svc.VcCalloutSettings())
            press = _fake_interaction(guild=guild)
            await _button(view, "Call the Crew").callback(press)
            note = press.followup.send.await_args.kwargs.get("content") or ""
            assert "nowhere to post" in note and "nothing was posted" in note
            assert _settings_of(store).bag == ()
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_toggle_press_re_renders_the_same_panel_in_place():
    async def run():
        guild = FakeGuild()
        store, fake_get, fake_upsert, fake_modlog = _config_store({})
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            opener = _fake_interaction(guild=guild)
            await panel.open_vc_callouts_panel(opener)
            view = _sent(opener)["view"]
            press = _fake_interaction(guild=guild)
            await _button(view, "Dead-VC Nudge: Off").callback(press)
            press.response.defer.assert_awaited()
            edited = press.edit_original_response.await_args.kwargs
            assert edited["embed"].title == "📣 VC Callouts"
            new_view = edited["view"]
            assert _button(new_view, "Dead-VC Nudge: On") is not None
            assert _settings_of(store).dead_enabled is True
            # And back again, from the re-rendered panel.
            press2 = _fake_interaction(guild=guild)
            await _button(new_view, "Dead-VC Nudge: On").callback(press2)
            assert _settings_of(store).dead_enabled is False
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_press_defers_before_a_slow_data_layer_loads():
    async def run():
        guild = FakeGuild()
        store, fake_get, fake_upsert, fake_modlog = _config_store({})
        events: list[str] = []

        async def slow_get(guild_id):
            events.append("load_start")
            await asyncio.sleep(0.05)
            events.append("load_end")
            return store["config"]

        opener = _fake_interaction(guild=guild)
        real_defer = opener.response.defer

        async def recording_defer(**kwargs):
            events.append("defer")
            await real_defer(**kwargs)

        opener.response.defer = AsyncMock(side_effect=recording_defer)
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            with patch.object(panel, "get_guild_config", new=slow_get):
                view = panel.VcCalloutsPanelView(owner_id=123456789, settings=svc.VcCalloutSettings())
                await _button(view, "Alone-in-VC Nudge: Off").callback(opener)
            assert events.index("defer") < events.index("load_start"), events
            assert _settings_of(store).alone_enabled is True
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_non_manager_presses_are_refused():
    async def run():
        text_channel = FakeTextChannel(TEXT_ID)
        guild = FakeGuild(text_channels=[text_channel])
        store, fake_get, fake_upsert, fake_modlog = _config_store(
            {"vc_callouts_v1": svc.settings_payload(svc.VcCalloutSettings(channel_id=TEXT_ID))},
        )
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            view = panel.VcCalloutsPanelView(owner_id=42, settings=svc.VcCalloutSettings())
            press = _fake_interaction(guild=guild, user_id=42, manager=False)
            await _button(view, "Call the Crew").callback(press)
            note = press.response.send_message.await_args.kwargs.get("content") or ""
            assert "Only server managers" in note
            assert text_channel.sent_texts() == []
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


def test_save_channel_and_ping_role_paths():
    async def run():
        guild = FakeGuild()
        store, fake_get, fake_upsert, fake_modlog = _config_store({})
        patches = _patched(store, fake_get, fake_upsert, fake_modlog)
        for p in patches:
            p.start()
        try:
            press = _fake_interaction(guild=guild)
            await panel._save_channel(press, TEXT_ID)
            assert _settings_of(store).channel_id == TEXT_ID
            press2 = _fake_interaction(guild=guild)
            await panel._save_ping_role(press2, 777)
            assert _settings_of(store).ping_role_id == 777
            press3 = _fake_interaction(guild=guild)
            await panel._save_ping_role(press3, 0)
            assert _settings_of(store).ping_role_id == 0
        finally:
            for p in patches:
                p.stop()
    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Callouts never point at display boards or locked rooms
#    (owner report 2027-01-02: the dead-VC nudge took
#    voice_channels[0] blindly, which in The 420 Lobby is the
#    first server-stats board — "be the spark in SpamGuard:
#    ONLINE", a view-only channel nobody can join)
# ---------------------------------------------------------------------------

STAT_ID = 555_000_000_000_000_001
LOUNGE_ID = 555_000_000_000_000_002


def _run_dead(bot, text_channel, passes):
    async def run():
        runtime._DEAD_SINCE.clear()
        for now in passes:
            await runtime.run_callout_pass(bot, now=now)
    asyncio.run(run())


def test_dead_callout_skips_the_stats_board_for_a_real_vc():
    members = [FakeMember(100 + i) for i in range(5)]
    guild, text_channel, _store, g, u, m = _guild_with(
        svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
        voice_channels=[FakeVoiceChannel(STAT_ID), FakeVoiceChannel(LOUNGE_ID)],
        members=members,
        extra_config={"security_stats_channel_ids": [STAT_ID]},
    )
    bot = SimpleNamespace(guilds=[guild])
    with patch.object(runtime, "get_guild_config", new=g), \
            patch.object(runtime, "upsert_guild_config", new=u), \
            patch.object(runtime, "get_modlog_channel_id", new=m):
        _run_dead(bot, text_channel, [NOW, NOW + svc.DEAD_EMPTY_SECONDS])
    texts = text_channel.sent_texts()
    assert len(texts) == 1
    assert f"<#{LOUNGE_ID}>" in texts[0]
    assert f"<#{STAT_ID}>" not in texts[0]


def test_dead_callout_skips_a_connect_locked_channel():
    members = [FakeMember(100 + i) for i in range(5)]
    guild, text_channel, _store, g, u, m = _guild_with(
        svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
        voice_channels=[
            FakeVoiceChannel(STAT_ID, connect=False),
            FakeVoiceChannel(LOUNGE_ID),
        ],
        members=members,
        default_role=object(),
    )
    bot = SimpleNamespace(guilds=[guild])
    with patch.object(runtime, "get_guild_config", new=g), \
            patch.object(runtime, "upsert_guild_config", new=u), \
            patch.object(runtime, "get_modlog_channel_id", new=m):
        _run_dead(bot, text_channel, [NOW, NOW + svc.DEAD_EMPTY_SECONDS])
    texts = text_channel.sent_texts()
    assert len(texts) == 1
    assert f"<#{LOUNGE_ID}>" in texts[0]
    assert f"<#{STAT_ID}>" not in texts[0]


def test_dead_callout_with_only_a_stats_board_names_no_channel():
    members = [FakeMember(100 + i) for i in range(5)]
    guild, text_channel, _store, g, u, m = _guild_with(
        svc.VcCalloutSettings(channel_id=TEXT_ID, dead_enabled=True),
        voice_channels=[FakeVoiceChannel(STAT_ID)],
        members=members,
        extra_config={"security_stats_channel_ids": [STAT_ID]},
    )
    bot = SimpleNamespace(guilds=[guild])
    with patch.object(runtime, "get_guild_config", new=g), \
            patch.object(runtime, "upsert_guild_config", new=u), \
            patch.object(runtime, "get_modlog_channel_id", new=m):
        _run_dead(bot, text_channel, [NOW, NOW + svc.DEAD_EMPTY_SECONDS])
    texts = text_channel.sent_texts()
    assert len(texts) == 1
    assert f"<#{STAT_ID}>" not in texts[0]
    assert "voice chat" in texts[0]


def test_alone_callout_never_points_at_the_stats_board():
    async def run():
        runtime._ALONE_SITTINGS.clear()
        member = FakeMember(100)
        guild, text_channel, _store, g, u, m = _guild_with(
            svc.VcCalloutSettings(channel_id=TEXT_ID, alone_enabled=True),
            voice_channels=[FakeVoiceChannel(STAT_ID, members=[member])],
            members=[member] + [FakeMember(101 + i) for i in range(4)],
            extra_config={"security_stats_channel_ids": [STAT_ID]},
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch.object(runtime, "get_guild_config", new=g), \
                patch.object(runtime, "upsert_guild_config", new=u), \
                patch.object(runtime, "get_modlog_channel_id", new=m):
            await runtime.run_callout_pass(bot, now=NOW)
            outcomes = await runtime.run_callout_pass(bot, now=NOW + svc.ALONE_SIT_SECONDS + 60)
            assert text_channel.sent_texts() == []
            assert "alone:skip:target" in outcomes[GUILD_ID]
    asyncio.run(run())
