from __future__ import annotations

"""Starboard depth (deepening Slice 3, 2026-12-31).

Covers: the channel ignore list (settings parse/payload + decide guard
+ runtime skip), the delete-below-threshold toggle (default KEEP =
the starboard's long-standing behaviour; opt-in deletes the saved
post and its mapping row), author capture on claim, the stats/random
storage queries against a fake connection, and real panel presses
through the route -> opener chain with only the data layer stubbed
(the PR #1019 pattern — the opener is never mocked).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import starboard_service as svc
from stoney_verify import starboard_runtime as runtime
from stoney_verify.commands_ext import public_starboard as panel
from stoney_verify.commands_ext import public_command_surface_v2 as surface


def _settings(**kw):
    base = dict(enabled=True, channel_id=777, emoji="⭐", threshold=3)
    base.update(kw)
    return svc.StarboardSettings(**base)


# --- settings: ignore list + drop toggle ---------------------------------------

def test_depth_settings_default_to_current_behaviour():
    s = svc.settings_from_config({svc.SETTINGS_KEY: {"enabled": True, "channel_id": 5}})
    assert s.ignored_channel_ids == ()
    assert s.delete_below_threshold is False  # keep = how it has always behaved


def test_depth_settings_round_trip():
    s = _settings(ignored_channel_ids=(10, 20), delete_below_threshold=True)
    assert svc.parse_settings(svc.settings_payload(s)) == s


def test_clean_channel_ids_dedupes_and_drops_junk():
    assert svc.clean_channel_ids([5, "6", 5, -1, 0, "nope", None]) == (5, 6)
    assert svc.clean_channel_ids("not-a-list") == ()
    assert svc.clean_channel_ids(None) == ()
    assert len(svc.clean_channel_ids(list(range(1, 200)))) == svc.MAX_IGNORED_CHANNELS


# --- decide: ignore list + delete toggle ----------------------------------------

def test_decide_ignored_channel_skips_even_above_threshold():
    s = _settings(ignored_channel_ids=(10,))
    d = svc.decide(s, count=9, has_existing_post=False, source_channel_id=10)
    assert d.action == "skip" and d.reason == "ignored_channel"
    # an ignored channel never edits or deletes an existing post either
    d2 = svc.decide(s, count=1, has_existing_post=True, source_channel_id=10)
    assert d2.action == "skip" and d2.reason == "ignored_channel"
    # other channels are unaffected
    assert svc.decide(s, count=9, has_existing_post=False, source_channel_id=11).action == "post"


def test_decide_delete_toggle_only_when_opted_in():
    keep = _settings()
    d = svc.decide(keep, count=1, has_existing_post=True)
    assert d.action == "edit"  # default: post stays, count updates
    drop = _settings(delete_below_threshold=True)
    d2 = svc.decide(drop, count=1, has_existing_post=True)
    assert d2.action == "delete" and d2.reason == "below_threshold_delete"
    # still at/above the threshold: normal edit, never a delete
    assert svc.decide(drop, count=3, has_existing_post=True).action == "edit"
    assert svc.decide(drop, count=5, has_existing_post=True).action == "edit"
    # no existing post + below threshold: plain skip either way
    assert svc.decide(drop, count=1, has_existing_post=False).action == "skip"


# --- runtime: ignore skip, author capture, delete path ---------------------------

class FakeStore:
    def __init__(self):
        self.rows = {}

    def get(self, guild_id, mid):
        row = self.rows.get((guild_id, mid))
        return dict(row) if row else None

    def claim(self, guild_id, mid, channel_id, count, author_id=0):
        if (guild_id, mid) in self.rows:
            return False
        self.rows[(guild_id, mid)] = {
            "original_channel_id": channel_id, "starboard_message_id": 0,
            "star_count": count, "author_id": author_id,
        }
        return True

    def complete(self, guild_id, mid, sid, count):
        self.rows[(guild_id, mid)].update(starboard_message_id=sid, star_count=count)

    def update(self, guild_id, mid, count):
        self.rows[(guild_id, mid)]["star_count"] = count

    def release(self, guild_id, mid):
        if self.rows.get((guild_id, mid), {}).get("starboard_message_id") == 0:
            self.rows.pop((guild_id, mid), None)

    def delete(self, guild_id, mid):
        self.rows.pop((guild_id, mid), None)


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()

    async def get(g, m): return fake.get(g, m)
    async def claim(g, m, c, n, author_id=0): return fake.claim(g, m, c, n, author_id)
    async def complete(g, m, s, n): return fake.complete(g, m, s, n)
    async def update(g, m, n): return fake.update(g, m, n)
    async def release(g, m): return fake.release(g, m)
    async def delete(g, m): return fake.delete(g, m)

    monkeypatch.setattr(runtime, "get_post", get)
    monkeypatch.setattr(runtime, "claim_post", claim)
    monkeypatch.setattr(runtime, "complete_post", complete)
    monkeypatch.setattr(runtime, "update_count", update)
    monkeypatch.setattr(runtime, "release_post", release)
    monkeypatch.setattr(runtime, "delete_post_mapping", delete)
    return fake


class FakeUsers:
    def __init__(self, ids): self.ids = ids

    def __aiter__(self):
        async def gen():
            for i in self.ids:
                yield SimpleNamespace(id=i)
        return gen()


def _message(*, stars=3, author_id=42, channel_id=10):
    users = list(range(100, 100 + stars))
    reaction = SimpleNamespace(emoji="⭐", count=stars, users=lambda: FakeUsers(users))
    channel = SimpleNamespace(id=channel_id, name="general", mention="#general", nsfw=False)
    author = SimpleNamespace(
        id=author_id, bot=False, display_name="Poster", name="poster",
        display_avatar=SimpleNamespace(url="https://x/av.png"), mention="<@42>",
    )
    return SimpleNamespace(
        id=555, author=author, channel=channel, content="a great post", created_at=None,
        reactions=[reaction], attachments=[], jump_url="https://discord.com/channels/1/10/555",
    )


def _starboard_channel():
    sent, edited, deleted = [], [], []

    async def send(**kw):
        post = SimpleNamespace(id=900 + len(sent))

        async def edit(**ekw): edited.append(ekw)
        async def delete(): deleted.append(post.id)
        post.edit = edit
        post.delete = delete
        sent.append((post, kw))
        return post

    async def fetch_message(mid):
        for post, _kw in sent:
            if post.id == mid:
                return post
        raise RuntimeError("not found")

    ch = SimpleNamespace(id=777, name="starboard", mention="#starboard", nsfw=False, send=send, fetch_message=fetch_message)
    return ch, sent, edited, deleted


def _guild(store_channel):
    return SimpleNamespace(id=111, get_channel=lambda cid: store_channel if cid == 777 else None)


def test_sync_ignored_channel_never_posts(store):
    sb, sent, _e, _d = _starboard_channel()
    msg = _message(stars=9, channel_id=10)
    settings = _settings(ignored_channel_ids=(10,))
    assert asyncio.run(runtime.sync_starboard(None, _guild(sb), msg.channel, msg, settings)) == "skip"
    assert sent == [] and store.rows == {}


def test_sync_claim_records_author(store):
    sb, sent, _e, _d = _starboard_channel()
    msg = _message(stars=3, author_id=42)
    assert asyncio.run(runtime.sync_starboard(None, _guild(sb), msg.channel, msg, _settings())) == "post"
    assert store.rows[(111, 555)]["author_id"] == 42


def test_sync_delete_mode_removes_post_and_mapping(store):
    sb, sent, _edited, deleted = _starboard_channel()
    guild = _guild(sb)
    settings = _settings(delete_below_threshold=True)
    first = _message(stars=4)
    assert asyncio.run(runtime.sync_starboard(None, guild, first.channel, first, settings)) == "post"
    dropped = _message(stars=1)
    assert asyncio.run(runtime.sync_starboard(None, guild, dropped.channel, dropped, settings)) == "delete"
    assert deleted == [900]
    assert (111, 555) not in store.rows


def test_sync_keep_mode_still_keeps_post(store):
    sb, sent, edited, deleted = _starboard_channel()
    guild = _guild(sb)
    first = _message(stars=4)
    asyncio.run(runtime.sync_starboard(None, guild, first.channel, first, _settings()))
    dropped = _message(stars=1)
    assert asyncio.run(runtime.sync_starboard(None, guild, dropped.channel, dropped, _settings())) == "edit"
    assert deleted == [] and store.rows[(111, 555)]["star_count"] == 1


# --- storage queries (fake connection) -------------------------------------------

class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self): return self

    def __exit__(self, *exc): return False

    def execute(self, sql, params=()):
        self.conn.calls.append((sql, params))

    def fetchall(self):
        return self.conn.rows

    def fetchone(self):
        return self.conn.rows[0] if self.conn.rows else None


class _FakeConn:
    def __init__(self, rows=()):
        self.calls = []
        self.rows = list(rows)

    def __enter__(self): return self

    def __exit__(self, *exc): return False

    def cursor(self): return _FakeCursor(self)


def test_top_posts_query_shape(monkeypatch):
    conn = _FakeConn(rows=[(555, 10, 900, 7, 42)])
    monkeypatch.setattr(svc, "_connect", lambda: conn)
    rows = svc._top_posts_sync(111, 10)
    assert rows == [{
        "original_message_id": 555, "original_channel_id": 10,
        "starboard_message_id": 900, "star_count": 7, "author_id": 42,
    }]
    sql = conn.calls[0][0]
    assert "starboard_message_id > 0" in sql and "order by star_count desc" in sql


def test_member_stats_excludes_unknown_authors(monkeypatch):
    conn = _FakeConn(rows=[(42, 3, 21)])
    monkeypatch.setattr(svc, "_connect", lambda: conn)
    rows = svc._member_stats_sync(111, 10)
    assert rows == [{"author_id": 42, "posts": 3, "stars": 21}]
    assert "author_id > 0" in conn.calls[0][0]


def test_random_post_none_when_empty(monkeypatch):
    conn = _FakeConn(rows=[])
    monkeypatch.setattr(svc, "_connect", lambda: conn)
    assert svc._random_post_sync(111) is None


def test_delete_mapping_removes_any_row(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(svc, "_connect", lambda: conn)
    svc._delete_post_sync(111, 555)
    sql, params = conn.calls[0]
    assert sql.startswith("delete from") and params == (111, 555)


# --- panel: real route -> opener, real presses -----------------------------------

def _fake_interaction():
    guild = SimpleNamespace(
        id=1514374173517152418, name="The 420 Lobby",
        get_channel=lambda _cid: None, get_role=lambda _rid: None,
        get_member=lambda _uid: None,
    )
    perms = SimpleNamespace(manage_guild=True, administrator=True)
    response = SimpleNamespace(
        is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
        defer=AsyncMock(),
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789, guild_permissions=perms),
        permissions=perms,
        app_permissions=perms,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_route_opener_panel_has_depth_controls():
    async def run():
        interaction = _fake_interaction()
        with patch.object(panel, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "starboard")
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None and payload.get("view") is not None
        view = payload["view"]
        assert 0 < len(view.children) <= 9
        labels = [c.label for c in view.children if getattr(c, "label", None)]
        for expected in ("Ignore a Channel", "Stop Ignoring", "When Stars Drop", "Stats", "Random Post"):
            assert expected in labels
        field_names = [f.name for f in payload["embed"].fields]
        assert "Ignored channels" in field_names
        assert "When stars drop below the count" in field_names
    asyncio.run(run())


def test_drop_toggle_press_flips_and_saves():
    saved = {}

    async def fake_get(guild_id):
        return dict(saved)

    async def fake_upsert(guild_id, payload):
        saved.update(payload)

    async def run():
        interaction = _fake_interaction()
        view = panel.StarboardPanelView(owner_id=123456789)
        with patch.object(panel, "get_guild_config", new=AsyncMock(side_effect=fake_get)), \
                patch.object(panel, "upsert_guild_config", new=AsyncMock(side_effect=fake_upsert)):
            await view.drop_button.callback(interaction)
        assert saved[svc.SETTINGS_KEY]["delete_below_threshold"] is True
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "removed" in content
    asyncio.run(run())


def test_stats_press_renders_top_posts_and_members():
    posts = [{
        "original_message_id": 555, "original_channel_id": 10,
        "starboard_message_id": 900, "star_count": 7, "author_id": 42,
    }]
    members = [{"author_id": 42, "posts": 1, "stars": 7}]

    async def run():
        interaction = _fake_interaction()
        view = panel.StarboardPanelView(owner_id=123456789)
        with patch.object(panel, "get_guild_config", new=AsyncMock(return_value={})), \
                patch.object(panel, "top_posts", new=AsyncMock(return_value=posts)), \
                patch.object(panel, "member_stats", new=AsyncMock(return_value=members)):
            await view.stats_button.callback(interaction)
        payload = interaction.response.send_message.await_args.kwargs
        embed = payload.get("embed")
        assert embed is not None
        text = " ".join(f.value for f in embed.fields)
        assert "Most-starred posts" in [f.name for f in embed.fields]
        assert "7" in text and "<@42>" in text
    asyncio.run(run())


def test_random_press_with_no_posts_answers_plainly():
    async def run():
        interaction = _fake_interaction()
        view = panel.StarboardPanelView(owner_id=123456789)
        with patch.object(panel, "get_guild_config", new=AsyncMock(return_value={})), \
                patch.object(panel, "random_post", new=AsyncMock(return_value=None)):
            await view.random_button.callback(interaction)
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "Nothing has reached the starboard yet" in content
    asyncio.run(run())


def test_panel_views_within_mobile_button_limit():
    view = panel.StarboardPanelView(owner_id=1)
    assert 0 < len(view.children) <= 9
    add = panel.IgnoreAddView(owner_id=1)
    assert 0 < len(add.children) <= 9
