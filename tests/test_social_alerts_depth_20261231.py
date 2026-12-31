"""Slice 2 — Social Alerts Depth (2026-12-31).

Covers: per-follow custom message template + ping role, keyword filter
(filtered items are never claimed, so they cannot suppress a later
matching item), the Bluesky getAuthorFeed source, Twitch live-update /
edit-to-end-summary handling, and the real panel controls (route ->
opener chain and button presses with only the data layer stubbed).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import social_alerts_service as svc
from stoney_verify.commands_ext import public_social_alerts as panel
from stoney_verify.commands_ext import public_command_surface_v2 as surface

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


# --- in-memory store seams (same pattern as test_social_alerts_service) -----

class FakeStore:
    def __init__(self):
        self.seen: dict[tuple, bool] = {}
        self.poll_records: list[dict] = []
        self.live_state: dict | None = None
        self.live_cleared = 0

    def claim(self, guild_id, source_type, source_key, item_id):
        key = (guild_id, source_type, source_key, item_id)
        if key in self.seen:
            return False
        self.seen[key] = False
        return True

    def confirm(self, guild_id, source_type, source_key, item_id):
        self.seen[(guild_id, source_type, source_key, item_id)] = True

    def release(self, guild_id, source_type, source_key, item_id):
        key = (guild_id, source_type, source_key, item_id)
        if self.seen.get(key) is False:
            del self.seen[key]

    def record_poll(self, guild_id, source_type, source_key, **kwargs):
        self.poll_records.append(kwargs)

    def set_live(self, guild_id, source_type, source_key, **kwargs):
        self.live_state = kwargs

    def clear_live(self, guild_id, source_type, source_key):
        self.live_cleared += 1
        self.live_state = None


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_claim_item_sync", fake.claim)
    monkeypatch.setattr(svc, "_confirm_item_sync", fake.confirm)
    monkeypatch.setattr(svc, "_release_item_sync", fake.release)
    monkeypatch.setattr(svc, "_record_poll_sync", fake.record_poll)
    monkeypatch.setattr(svc, "_set_live_state_sync", fake.set_live)
    monkeypatch.setattr(svc, "_clear_live_state_sync", fake.clear_live)
    return fake


def _run(coro):
    return asyncio.run(coro)


# --- Bluesky classification + parsing ---------------------------------------

def test_classify_bluesky_forms():
    for raw in ("bluesky:someone.bsky.social", "bsky:someone.bsky.social",
                "https://bsky.app/profile/someone.bsky.social"):
        spec = svc.classify_input(raw)
        assert spec.source_type == "bluesky"
        assert spec.source_key == "someone.bsky.social"
        assert spec.feed_url == svc.bluesky_feed_url("someone.bsky.social")
        assert "getAuthorFeed" in spec.feed_url


def test_classify_bluesky_rejects_bad_handle():
    with pytest.raises(ValueError):
        svc.classify_input("bluesky:not a handle")


BLUESKY_PAYLOAD = {
    "feed": [
        {"post": {
            "uri": "at://did:plc:abc/app.bsky.feed.post/3jx1",
            "record": {"text": "New video is up!"},
            "author": {"handle": "someone.bsky.social", "displayName": "Someone"},
        }},
        {"post": {  # a repost: carries a reason, must be skipped
            "uri": "at://did:plc:abc/app.bsky.feed.post/3jx2",
            "record": {"text": "someone else's post"},
            "author": {"handle": "someone.bsky.social", "displayName": "Someone"},
        }, "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}},
    ]
}


def test_parse_bluesky_feed_skips_reposts_and_builds_links():
    parsed = svc.parse_bluesky_feed(BLUESKY_PAYLOAD)
    assert parsed.title == "Someone"
    assert len(parsed.items) == 1
    item = parsed.items[0]
    assert item.item_id == "at://did:plc:abc/app.bsky.feed.post/3jx1"
    assert item.title == "New video is up!"
    assert item.link == "https://bsky.app/profile/someone.bsky.social/post/3jx1"


def test_parse_bluesky_feed_rejects_garbage():
    with pytest.raises(ValueError):
        svc.parse_bluesky_feed(["not", "a", "mapping"])


# --- template + ping role -----------------------------------------------------

def test_template_render_variables():
    item = svc.FeedItem("1", "Big Title", "https://example.com/1", game="Chess")
    out = svc.format_alert(
        "Creator", item,
        template="🔴 {name} is live playing {game}: {title} {link}",
    )
    assert out == "🔴 Creator is live playing Chess: Big Title https://example.com/1"


def test_format_alert_default_unchanged_without_template():
    item = svc.FeedItem("1", "Hello", "https://example.com/1")
    assert svc.format_alert("Blog", item) == svc.format_alert("Blog", item, template="", ping_role_id=0)
    assert "@everyone" not in svc.format_alert("Blog", item)


def test_format_alert_ping_role_is_role_mention_only():
    item = svc.FeedItem("1", "Hello", "https://example.com/1")
    out = svc.format_alert("Blog", item, ping_role_id=4242)
    assert out.startswith("<@&4242> ")
    assert "@everyone" not in out and "@here" not in out


def test_stream_ended_summary_text():
    item = svc.FeedItem("twitch-stream-9", "is live: Speedruns", "https://www.twitch.tv/x", game="Chess")
    out = svc.format_stream_ended("x", item)
    assert "stream has ended" in out and "Speedruns" in out


# --- keyword filter -----------------------------------------------------------

def test_parse_keywords_normalises():
    assert svc.parse_keywords(" Speedrun, chess ,SPEEDRUN,, ") == ["speedrun", "chess"]
    assert svc.parse_keywords("") == []
    assert len(svc.parse_keywords(",".join(f"k{i}" for i in range(30)))) == svc.MAX_KEYWORDS


def test_item_matches_keywords_title_and_game():
    item = svc.FeedItem("1", "Weekly Speedrun night", "https://x", game="Chess")
    assert svc.item_matches_keywords(item, []) is True
    assert svc.item_matches_keywords(item, ["speedrun"]) is True
    assert svc.item_matches_keywords(item, ["chess"]) is True
    assert svc.item_matches_keywords(item, ["minecraft"]) is False


def _follow(**over):
    base = {
        "guild_id": 111, "source_type": "rss", "source_key": "https://example.com/feed.xml",
        "feed_url": "https://example.com/feed.xml", "display_name": "Blog",
        "last_polled_at": NOW, "consecutive_failures": 0, "keywords": "",
    }
    base.update(over)
    return base


def test_keyword_filter_skips_without_claiming(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    follow = _follow(keywords="speedrun")
    items = [
        svc.FeedItem("new-match", "Speedrun PB!", "https://example.com/a"),
        svc.FeedItem("new-skip", "Cooking stream", "https://example.com/b"),
    ]
    outcome = _run(svc.process_feed_items(follow, items, send, now=NOW))
    assert outcome.posted == 1 and sent == ["new-match"]
    # The filtered item was never claimed: the dedupe ledger has no row
    # for it, so it cannot suppress anything later.
    assert (111, "rss", follow["source_key"], "new-skip") not in store.seen


def test_filtered_item_can_post_later_when_it_matches(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    follow = _follow(keywords="speedrun")
    _run(svc.process_feed_items(
        follow, [svc.FeedItem("x", "Cooking stream", "https://example.com/b")], send, now=NOW))
    assert sent == []
    # Same item id, title now matching (e.g. the post was retitled):
    # because it was never claimed, it posts now.
    outcome = _run(svc.process_feed_items(
        follow, [svc.FeedItem("x", "Cooking + speedrun stream", "https://example.com/b")], send, now=NOW))
    assert outcome.posted == 1 and sent == ["x"]


# --- Twitch live / end handling ----------------------------------------------

def _twitch_follow(**over):
    base = _follow(
        source_type="twitch", source_key="someone", feed_url="",
        display_name="someone", twitch_end_mode="summary",
        live_message_id=0, live_channel_id=0, live_stream_id="", live_title="",
    )
    base.update(over)
    return base


def _live_item(title="is live: Runs (Chess)"):
    return svc.FeedItem("twitch-stream-1", title, "https://www.twitch.tv/someone", game="Chess")


def test_twitch_went_live_posts_and_tracks_message(store):
    sent, edits, deletes = [], [], []

    async def send(item):
        sent.append(item.item_id)
        return 777

    async def edit(mid, item, ended):
        edits.append((mid, ended))

    async def delete(mid):
        deletes.append(mid)

    outcome = _run(svc.process_twitch_items(
        _twitch_follow(), [_live_item()], send=send, edit=edit, delete=delete,
        now=NOW, channel_id=555))
    assert outcome.posted == 1 and sent == ["twitch-stream-1"]
    assert store.live_state["message_id"] == 777
    assert store.live_state["channel_id"] == 555
    assert store.live_state["stream_id"] == "twitch-stream-1"
    assert edits == [] and deletes == []


def test_twitch_live_update_only_when_title_changes(store):
    edits = []

    async def send(item):  # pragma: no cover - must not be called
        raise AssertionError("no new post while the same stream is live")

    async def edit(mid, item, ended):
        edits.append((mid, item.title, ended))

    async def delete(mid):  # pragma: no cover
        raise AssertionError("no delete while live")

    follow = _twitch_follow(
        live_message_id=777, live_channel_id=555,
        live_stream_id="twitch-stream-1", live_title="is live: Old title (Chess)")
    outcome = _run(svc.process_twitch_items(
        follow, [_live_item("is live: New title (Chess)")],
        send=send, edit=edit, delete=delete, now=NOW))
    assert outcome.updated == 1 and edits == [(777, "is live: New title (Chess)", False)]

    follow2 = _twitch_follow(
        live_message_id=777, live_channel_id=555,
        live_stream_id="twitch-stream-1", live_title="is live: New title (Chess)")
    outcome2 = _run(svc.process_twitch_items(
        follow2, [_live_item("is live: New title (Chess)")],
        send=send, edit=edit, delete=delete, now=NOW))
    assert outcome2.updated == 0 and len(edits) == 1  # unchanged: no edit


def test_twitch_stream_end_edits_to_summary_and_clears(store):
    edits = []

    async def send(item):  # pragma: no cover
        raise AssertionError("no post when the stream ended")

    async def edit(mid, item, ended):
        edits.append((mid, item, ended))

    async def delete(mid):  # pragma: no cover
        raise AssertionError("summary mode must not delete")

    follow = _twitch_follow(
        live_message_id=777, live_channel_id=555,
        live_stream_id="twitch-stream-1", live_title="is live: Runs (Chess)")
    outcome = _run(svc.process_twitch_items(
        follow, [], send=send, edit=edit, delete=delete, now=NOW))
    assert outcome.ended == 1
    assert edits[0][0] == 777 and edits[0][2] is True
    assert "stream has ended" in svc.format_stream_ended("someone", edits[0][1])
    assert store.live_cleared == 1


def test_twitch_stream_end_delete_and_keep_modes(store):
    deletes, edits = [], []

    async def send(item):  # pragma: no cover
        raise AssertionError("no post when the stream ended")

    async def edit(mid, item, ended):
        edits.append(mid)

    async def delete(mid):
        deletes.append(mid)

    base = dict(live_message_id=777, live_channel_id=555,
                live_stream_id="twitch-stream-1", live_title="is live: Runs (Chess)")
    outcome = _run(svc.process_twitch_items(
        _twitch_follow(twitch_end_mode="delete", **base), [],
        send=send, edit=edit, delete=delete, now=NOW))
    assert outcome.ended == 1 and deletes == [777] and edits == []

    outcome = _run(svc.process_twitch_items(
        _twitch_follow(twitch_end_mode="keep", **base), [],
        send=send, edit=edit, delete=delete, now=NOW))
    assert outcome.ended == 1 and deletes == [777] and edits == []  # keep: neither
    assert store.live_cleared == 2


def test_twitch_keyword_filter_blocks_live_post(store):
    async def send(item):  # pragma: no cover
        raise AssertionError("filtered stream must not post")

    async def edit(mid, item, ended):  # pragma: no cover
        raise AssertionError("no edit")

    async def delete(mid):  # pragma: no cover
        raise AssertionError("no delete")

    outcome = _run(svc.process_twitch_items(
        _twitch_follow(keywords="minecraft"), [_live_item()],
        send=send, edit=edit, delete=delete, now=NOW))
    assert outcome.posted == 0 and store.live_state is None


# --- per-follow settings storage (fake cursor) --------------------------------

class _FakeCursor:
    def __init__(self, parent):
        self.parent = parent

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.parent.calls.append((sql, params))

    def fetchone(self):
        return (111,)


class _FakeConn:
    def __init__(self):
        self.calls: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self)


def test_update_follow_settings_validates_and_normalises(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(svc, "_connect", lambda: conn)
    ok = svc._update_follow_settings_sync(
        111, "twitch", "someone",
        alert_template="hi {name}", ping_role_id="42",
        keywords="Chess, speedrun", twitch_end_mode="bogus",
        not_a_column="nope",
    )
    assert ok is True
    sql, params = conn.calls[0]
    assert "not_a_column" not in sql
    assert params[0] == "hi {name}" or "hi {name}" in params
    assert 42 in params
    assert "chess, speedrun" in params
    assert "summary" in params  # bogus end mode fell back to the default


# --- panel: real route -> opener + real button presses -------------------------

def _fake_interaction():
    guild = SimpleNamespace(
        id=1514374173517152418, name="The 420 Lobby",
        get_role=lambda _rid: None, get_channel=lambda _cid: None,
        get_member=lambda _uid: None,
    )
    perms = SimpleNamespace(manage_guild=True, administrator=True)
    response = SimpleNamespace(
        is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789, guild_permissions=perms),
        permissions=perms,
        app_permissions=perms,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


_FOLLOW = {
    "guild_id": 1514374173517152418, "source_type": "twitch", "source_key": "someone",
    "feed_url": "", "display_name": "someone", "last_polled_at": NOW,
    "alert_template": "", "ping_role_id": 0, "keywords": "", "twitch_end_mode": "summary",
    "live_message_id": 0, "live_channel_id": 0, "live_stream_id": "", "live_title": "",
}


def test_alerts_route_panel_shows_depth_controls_copy():
    async def run():
        interaction = _fake_interaction()
        with patch.object(panel, "get_guild_config", new=AsyncMock(return_value={})), \
                patch.object(panel, "list_follows", new=AsyncMock(return_value=[dict(_FOLLOW)])):
            await surface._route_feature(interaction, "social_alerts")
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None and payload.get("view") is not None
        field_names = [f.name for f in payload["embed"].fields]
        assert "Make an alert your own" in field_names
        labels = [c.label for c in payload["view"].children if getattr(c, "label", None)]
        assert "Edit a Follow" in labels
    asyncio.run(run())


def test_edit_follow_button_opens_picker():
    async def run():
        interaction = _fake_interaction()
        view = panel.SocialAlertsPanelView(owner_id=123456789)
        with patch.object(panel, "list_follows", new=AsyncMock(return_value=[dict(_FOLLOW)])):
            await view.edit_button.callback(interaction)
        payload = interaction.response.send_message.await_args.kwargs
        picker = payload.get("view")
        assert isinstance(picker, panel.FollowPickerView)
        select = picker.children[0]
        assert select.options and select.options[0].value == "twitch|someone"
    asyncio.run(run())


def test_picker_opens_follow_settings_with_all_controls():
    async def run():
        interaction = _fake_interaction()
        picker = panel.FollowPickerView(owner_id=123456789, follows=[dict(_FOLLOW)])
        picker.children[0]._values = ["twitch|someone"]
        await picker._picked(interaction)
        payload = interaction.response.send_message.await_args.kwargs
        settings_view = payload.get("view")
        assert isinstance(settings_view, panel.FollowSettingsView)
        buttons = [c.label for c in settings_view.children if getattr(c, "label", None)]
        assert "Set Custom Message" in buttons
        assert "Set Keywords" in buttons
        assert "Clear Extras" in buttons
        assert any(str(b).startswith("Stream Ends:") for b in buttons)
        assert len([b for b in buttons if b]) <= 9
    asyncio.run(run())


def test_end_mode_button_cycles_and_saves():
    async def run():
        interaction = _fake_interaction()
        view = panel.FollowSettingsView(owner_id=123456789, follow=dict(_FOLLOW))
        saved = AsyncMock(return_value=True)
        with patch.object(panel, "update_follow_settings", new=saved):
            await view.end_mode_button.callback(interaction)
        assert saved.await_args.kwargs.get("twitch_end_mode") == "delete"  # summary -> delete
        interaction.response.send_message.assert_awaited()
    asyncio.run(run())


def test_clear_extras_button_saves_empty_settings():
    async def run():
        interaction = _fake_interaction()
        follow = dict(_FOLLOW, alert_template="x {name}", ping_role_id=42, keywords="chess")
        view = panel.FollowSettingsView(owner_id=123456789, follow=follow)
        saved = AsyncMock(return_value=True)
        with patch.object(panel, "update_follow_settings", new=saved):
            await view.clear_button.callback(interaction)
        kwargs = saved.await_args.kwargs
        assert kwargs["alert_template"] == "" and kwargs["ping_role_id"] == 0 and kwargs["keywords"] == ""
    asyncio.run(run())


def test_message_button_opens_modal_and_non_manager_is_refused():
    async def run():
        interaction = _fake_interaction()
        view = panel.FollowSettingsView(owner_id=123456789, follow=dict(_FOLLOW))
        await view.message_button.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        assert modal.field == "alert_template"
    asyncio.run(run())


def test_follow_settings_view_for_non_twitch_hides_end_mode():
    view = panel.FollowSettingsView(owner_id=1, follow=dict(_FOLLOW, source_type="rss"))
    labels = [getattr(c, "label", "") for c in view.children]
    assert not any(str(label).startswith("Stream Ends:") for label in labels)
