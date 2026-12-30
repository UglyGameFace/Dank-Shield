from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from stoney_verify import social_alerts_service as svc

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
UC_ID = "UC1234567890abcdefghijkl"  # 24 chars: UC + 22

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Example Blog</title><link>https://example.com/</link>
<item><title>Second post</title><link>https://example.com/2</link><guid>post-2</guid></item>
<item><title>First post</title><link>https://example.com/1</link><guid>post-1</guid></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Chan</title>
<entry><id>yt:video:abc</id><title>New video</title>
<link rel="alternate" href="https://youtube.com/watch?v=abc"/></entry>
<entry><id>yt:video:def</id><title>Old video</title>
<link rel="alternate" href="https://youtube.com/watch?v=def"/></entry>
</feed>"""


# --- feed parsing ------------------------------------------------------------

def test_parse_rss_fixture():
    parsed = svc.parse_feed(RSS)
    assert parsed.title == "Example Blog"
    assert [(i.item_id, i.title, i.link) for i in parsed.items] == [
        ("post-2", "Second post", "https://example.com/2"),
        ("post-1", "First post", "https://example.com/1"),
    ]


def test_parse_atom_fixture():
    parsed = svc.parse_feed(ATOM)
    assert parsed.title == "Chan"
    assert [i.item_id for i in parsed.items] == ["yt:video:abc", "yt:video:def"]
    assert parsed.items[0].link == "https://youtube.com/watch?v=abc"


def test_parse_feed_rejects_garbage():
    with pytest.raises(ValueError):
        svc.parse_feed("this is not xml")
    with pytest.raises(ValueError):
        svc.parse_feed("<html><body>nope</body></html>")


def test_parse_feed_fallback_id_is_stable():
    xml = ("<rss version='2.0'><channel><title>B</title>"
           "<item><title>T</title></item>"
           "</channel></rss>")
    first = svc.parse_feed(xml).items[0].item_id
    assert first == svc.parse_feed(xml).items[0].item_id and first.startswith("sha1:")


# --- input classification ------------------------------------------------------

def test_classify_plain_feed_url():
    spec = svc.classify_input("https://example.com/feed.xml")
    assert spec.source_type == "rss" and spec.feed_url == "https://example.com/feed.xml"


def test_classify_youtube_channel_id_and_urls():
    for raw in (
        UC_ID,
        f"https://www.youtube.com/channel/{UC_ID}",
        f"https://www.youtube.com/feeds/videos.xml?channel_id={UC_ID}",
    ):
        spec = svc.classify_input(raw)
        assert spec.source_type == "youtube" and spec.source_key == UC_ID
        assert spec.feed_url == svc.youtube_feed_url(UC_ID)


def test_classify_youtube_legacy_user():
    spec = svc.classify_input("https://www.youtube.com/user/SomeName")
    assert spec.source_type == "youtube" and "user=SomeName" in spec.feed_url


def test_classify_youtube_handle_needs_api_key_plainly():
    with pytest.raises(ValueError, match="API key"):
        svc.classify_input("https://www.youtube.com/@SomeHandle")


def test_classify_twitch_forms():
    for raw in ("twitch:Some_One", "https://www.twitch.tv/Some_One", "twitch.tv/some_one"):
        spec = svc.classify_input(raw)
        assert spec.source_type == "twitch" and spec.source_key == "some_one"


def test_classify_rejects_junk():
    for raw in ("", "hello world", "twitch:bad name!"):
        with pytest.raises(ValueError):
            svc.classify_input(raw)


def test_twitch_configured_env_check():
    assert svc.twitch_configured({}) is False
    assert svc.twitch_configured({"TWITCH_CLIENT_ID": "x"}) is False
    assert svc.twitch_configured({"TWITCH_CLIENT_ID": "x", "TWITCH_CLIENT_SECRET": "y"}) is True


# --- settings + backoff + format ----------------------------------------------

def test_settings_defaults_off_and_roundtrip():
    assert svc.settings_from_config({}).enabled is False
    assert svc.settings_from_config(None).channel_id == 0
    parsed = svc.parse_settings({"enabled": True, "channel_id": "42"})
    assert parsed.enabled is True and parsed.channel_id == 42
    assert svc.parse_settings(svc.settings_payload(parsed)) == parsed


def test_backoff_grows_and_caps():
    assert svc.backoff_seconds(1) == 60
    assert svc.backoff_seconds(2) == 120
    assert svc.backoff_seconds(3) == 240
    assert svc.backoff_seconds(30) == 3600


def test_alert_format_plain_no_everyone():
    text = svc.format_alert("Example Blog", svc.FeedItem("1", "Hello", "https://example.com/1"))
    assert "Example Blog" in text and "Hello" in text and "https://example.com/1" in text
    assert "@everyone" not in text and "@here" not in text


# --- dedupe core (in-memory store seams) ---------------------------------------

class FakeStore:
    """In-memory stand-in for the two Postgres tables."""

    def __init__(self):
        self.seen: dict[tuple, bool] = {}  # key -> delivered
        self.follows: dict[tuple, dict] = {}
        self.poll_records: list[dict] = []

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


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_claim_item_sync", fake.claim)
    monkeypatch.setattr(svc, "_confirm_item_sync", fake.confirm)
    monkeypatch.setattr(svc, "_release_item_sync", fake.release)
    monkeypatch.setattr(svc, "_record_poll_sync", fake.record_poll)
    return fake


def _follow(*, polled: bool):
    return {
        "guild_id": 111, "source_type": "rss", "source_key": "https://example.com/feed.xml",
        "feed_url": "https://example.com/feed.xml", "display_name": "Example Blog",
        "last_polled_at": NOW if polled else None, "consecutive_failures": 0,
    }


def _items(*ids):
    return [svc.FeedItem(i, f"Title {i}", f"https://example.com/{i}") for i in ids]


def _run(coro):
    return asyncio.run(coro)


def test_first_poll_baselines_without_posting(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    outcome = _run(svc.process_feed_items(_follow(polled=False), _items("a", "b"), send, now=NOW))
    assert outcome.baselined == 2 and outcome.posted == 0 and sent == []
    assert all(store.seen.values())


def test_same_item_polled_twice_posts_once(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    follow = _follow(polled=True)
    first = _run(svc.process_feed_items(follow, _items("a"), send, now=NOW))
    second = _run(svc.process_feed_items(follow, _items("a"), send, now=NOW + timedelta(minutes=10)))
    assert first.posted == 1 and second.posted == 0 and sent == ["a"]


def test_restart_with_persisted_state_no_repost(store):
    """A brand-new poller run (fresh follow row read, same store) must
    not repost what the persisted ledger already delivered."""
    sent = []

    async def send(item):
        sent.append(item.item_id)

    _run(svc.process_feed_items(_follow(polled=False), _items("a", "b"), send, now=NOW))
    restarted_follow = _follow(polled=True)  # as re-read from Postgres after restart
    outcome = _run(svc.process_feed_items(restarted_follow, _items("a", "b"), send, now=NOW))
    assert outcome.posted == 0 and sent == []


def test_new_item_posts_exactly_once_oldest_first(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    follow = _follow(polled=True)
    _run(svc.process_feed_items(follow, _items("old"), send, now=NOW))
    sent.clear()
    outcome = _run(svc.process_feed_items(follow, _items("new2", "new1", "old"), send, now=NOW))
    assert outcome.posted == 2 and sent == ["new1", "new2"]  # oldest first


def test_failed_send_releases_claim_and_retries(store):
    attempts = []

    async def flaky_send(item):
        attempts.append(item.item_id)
        if len(attempts) == 1:
            raise RuntimeError("channel gone")

    follow = _follow(polled=True)
    first = _run(svc.process_feed_items(follow, _items("a"), flaky_send, now=NOW))
    assert first.send_failed and first.posted == 0
    assert (111, "rss", follow["source_key"], "a") not in store.seen  # not marked seen
    second = _run(svc.process_feed_items(follow, _items("a"), flaky_send, now=NOW))
    assert second.posted == 1 and attempts == ["a", "a"]


def test_poll_cap_marks_overflow_seen_without_flooding(store):
    sent = []

    async def send(item):
        sent.append(item.item_id)

    follow = _follow(polled=True)
    ids = [f"i{n}" for n in range(svc.MAX_ALERTS_PER_POLL + 3)]
    outcome = _run(svc.process_feed_items(follow, _items(*ids), send, now=NOW))
    assert outcome.posted == svc.MAX_ALERTS_PER_POLL
    assert outcome.skipped_cap == 3
    again = _run(svc.process_feed_items(follow, _items(*ids), send, now=NOW))
    assert again.posted == 0


# --- follow cap -----------------------------------------------------------------

def test_follow_cap_enforced(monkeypatch):
    monkeypatch.setattr(svc, "_count_follows_sync", lambda guild_id: svc.MAX_FOLLOWS_PER_GUILD)
    monkeypatch.setattr(svc, "_insert_follow_sync", lambda *a: pytest.fail("must not insert past cap"))
    with pytest.raises(svc.FollowCapReached):
        svc.add_follow_sync(111, svc.classify_input("https://example.com/f.xml"), 999)


def test_add_follow_below_cap(monkeypatch):
    monkeypatch.setattr(svc, "_count_follows_sync", lambda guild_id: 3)
    inserted = []
    monkeypatch.setattr(svc, "_insert_follow_sync", lambda g, spec, by: inserted.append(spec) or True)
    assert svc.add_follow_sync(111, svc.classify_input("https://example.com/f.xml"), 999) is True
    assert inserted and inserted[0].source_type == "rss"


def test_record_feed_failure_backs_off(store):
    follow = _follow(polled=True)
    failures = svc.record_feed_failure_sync(follow, "HTTP 500", now=NOW)
    assert failures == 1
    record = store.poll_records[-1]
    assert record["failures"] == 1
    assert record["next_poll_after"] == NOW + timedelta(seconds=60)
    assert "HTTP 500" in record["error"]


# --- runtime: disabled guild + per-feed error isolation -------------------------

def _fake_bot_and_guild(monkeypatch, *, channel_id=555):
    import discord

    from stoney_verify import social_alerts_runtime as runtime

    guild = object.__new__(discord.Guild)
    channel = object.__new__(discord.TextChannel)
    sent = []

    async def fake_send(self, content, **kwargs):
        sent.append(content)

    monkeypatch.setattr(discord.TextChannel, "send", fake_send)
    monkeypatch.setattr(discord.Guild, "get_channel", lambda self, cid: channel if cid == channel_id else None)

    class FakeBot:
        def get_guild(self, guild_id):
            return guild

    return runtime, FakeBot(), sent


def test_disabled_guild_is_not_polled(monkeypatch):
    runtime, bot, sent = _fake_bot_and_guild(monkeypatch)

    async def disabled_config(guild_id):
        return {svc.SETTINGS_KEY: {"enabled": False, "channel_id": 555}}

    async def forbidden_fetch(url):
        raise AssertionError("disabled guild must not be fetched")

    monkeypatch.setattr(runtime, "get_guild_config", disabled_config)
    monkeypatch.setattr(runtime, "fetch_feed_items", forbidden_fetch)
    _run(runtime._poll_one(bot, _follow(polled=True)))
    assert sent == []


def test_enabled_guild_posts_new_item_once(monkeypatch):
    runtime, bot, sent = _fake_bot_and_guild(monkeypatch)

    async def enabled_config(guild_id):
        return {svc.SETTINGS_KEY: {"enabled": True, "channel_id": 555}}

    async def fake_fetch(url):
        return "Example Blog", _items("fresh")

    monkeypatch.setattr(runtime, "get_guild_config", enabled_config)
    monkeypatch.setattr(runtime, "fetch_feed_items", fake_fetch)
    # process_feed_items uses the service store seams; stub them here too
    store = FakeStore()
    monkeypatch.setattr(svc, "_claim_item_sync", store.claim)
    monkeypatch.setattr(svc, "_confirm_item_sync", store.confirm)
    monkeypatch.setattr(svc, "_release_item_sync", store.release)
    monkeypatch.setattr(svc, "_record_poll_sync", store.record_poll)
    _run(runtime._poll_one(bot, _follow(polled=True)))
    assert len(sent) == 1 and "fresh" in sent[0]


def test_loop_isolates_one_feeds_failure(monkeypatch):
    from stoney_verify import social_alerts_runtime as runtime

    calls = []

    async def fake_poll(bot, follow):
        calls.append(follow["source_key"])
        if follow["source_key"] == "bad":
            raise RuntimeError("boom")

    monkeypatch.setattr(runtime, "_poll_one", fake_poll)
    monkeypatch.setattr(
        runtime, "_due_follows_sync",
        lambda now, limit=50: [
            {"guild_id": 1, "source_key": "bad"},
            {"guild_id": 2, "source_key": "good"},
        ],
    )

    class FakeBot:
        def is_closed(self):
            return False

        async def wait_until_ready(self):
            return None

    async def run_one_tick():
        task = asyncio.create_task(runtime._loop(FakeBot()))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(run_one_tick())
    assert calls == ["bad", "good"]  # the bad feed did not block the good one
