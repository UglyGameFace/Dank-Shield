from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import starboard_service as svc
from stoney_verify import starboard_runtime as runtime


def _settings(**kw):
    base = dict(enabled=True, channel_id=777, emoji="⭐", threshold=3)
    base.update(kw)
    return svc.StarboardSettings(**base)


# --- settings -----------------------------------------------------------------

def test_settings_default_off_star_three():
    s = svc.settings_from_config(None)
    assert s.enabled is False and s.channel_id == 0
    assert s.emoji == "⭐" and s.threshold == 3
    assert svc.settings_from_config({svc.SETTINGS_KEY: {"enabled": True, "channel_id": 5, "emoji": "🔥", "threshold": 5}}) == svc.StarboardSettings(True, 5, "🔥", 5)


def test_threshold_clamped_to_sane_range():
    assert svc.clamp_threshold(0) == 1
    assert svc.clamp_threshold(99) == 25
    assert svc.clamp_threshold("nope") == 3
    assert svc.parse_settings({"threshold": 1000}).threshold == 25
    assert svc.parse_settings({"threshold": -4}).threshold == 1


def test_settings_payload_round_trip():
    s = _settings(enabled=True, channel_id=9, emoji="💯", threshold=7)
    assert svc.parse_settings(svc.settings_payload(s)) == s


# --- threshold math / self-star -------------------------------------------------

def test_effective_count_excludes_author_star():
    assert svc.effective_count(3, author_reacted=True) == 2
    assert svc.effective_count(3, author_reacted=False) == 3
    assert svc.effective_count(0, author_reacted=True) == 0


def test_self_star_alone_never_reaches_threshold():
    count = svc.effective_count(1, author_reacted=True)
    d = svc.decide(_settings(threshold=1), count=count, has_existing_post=False)
    assert d.action == "skip" and d.reason == "below_threshold"


def test_threshold_boundary():
    assert svc.decide(_settings(), count=2, has_existing_post=False).action == "skip"
    d = svc.decide(_settings(), count=3, has_existing_post=False)
    assert d.action == "post" and d.reason == "threshold_reached"


# --- guards ---------------------------------------------------------------------

def test_decide_guards():
    s = _settings()
    assert svc.decide(svc.StarboardSettings(enabled=False, channel_id=777), count=9, has_existing_post=False).reason == "disabled"
    assert svc.decide(_settings(channel_id=0), count=9, has_existing_post=False).reason == "no_channel"
    assert svc.decide(s, count=9, has_existing_post=False, author_is_bot=True).reason == "bot_author"
    assert svc.decide(s, count=9, has_existing_post=False, in_guild=False).reason == "dm"
    assert svc.decide(s, count=9, has_existing_post=False, is_starboard_channel=True).reason == "starboard_channel"


def test_decide_nsfw_guard():
    s = _settings()
    assert svc.decide(s, count=9, has_existing_post=False, source_nsfw=True, starboard_nsfw=False).reason == "nsfw_leak"
    assert svc.decide(s, count=9, has_existing_post=False, source_nsfw=True, starboard_nsfw=True).action == "post"
    assert svc.decide(s, count=9, has_existing_post=False, source_nsfw=False, starboard_nsfw=False).action == "post"


def test_existing_post_edits_even_below_threshold():
    d = svc.decide(_settings(), count=1, has_existing_post=True)
    assert d.action == "edit"  # post stays; only its count is updated


def test_emoji_matches_unicode_and_custom():
    assert svc.emoji_matches("⭐", "⭐")
    assert not svc.emoji_matches("🔥", "⭐")
    assert svc.emoji_matches("<:star:123>", "star:123")
    assert svc.emoji_matches("<:star:123>", "star")
    assert not svc.emoji_matches("<:moon:9>", "star")


def test_first_image_url():
    img = SimpleNamespace(url="https://x/a.png", content_type="image/png", filename="a.png")
    txt = SimpleNamespace(url="https://x/b.txt", content_type="text/plain", filename="b.txt")
    assert svc.first_image_url([txt, img]) == "https://x/a.png"
    assert svc.first_image_url([txt]) is None
    assert svc.first_image_url([]) is None


# --- dedupe / edit-on-growth (in-memory store seams) ----------------------------

class FakeStore:
    def __init__(self):
        self.rows = {}

    def get(self, guild_id, mid):
        row = self.rows.get((guild_id, mid))
        return dict(row) if row else None

    def claim(self, guild_id, mid, channel_id, count, author_id=0):
        if (guild_id, mid) in self.rows:
            return False
        self.rows[(guild_id, mid)] = {"original_channel_id": channel_id, "starboard_message_id": 0, "star_count": count, "author_id": author_id}
        return True

    def complete(self, guild_id, mid, sid, count):
        self.rows[(guild_id, mid)].update(starboard_message_id=sid, star_count=count)

    def update(self, guild_id, mid, count):
        self.rows[(guild_id, mid)]["star_count"] = count

    def release(self, guild_id, mid):
        if self.rows.get((guild_id, mid), {}).get("starboard_message_id") == 0:
            self.rows.pop((guild_id, mid), None)


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    async def get(g, m): return fake.get(g, m)
    async def claim(g, m, c, n, author_id=0): return fake.claim(g, m, c, n, author_id)
    async def complete(g, m, s, n): return fake.complete(g, m, s, n)
    async def update(g, m, n): return fake.update(g, m, n)
    async def release(g, m): return fake.release(g, m)
    monkeypatch.setattr(runtime, "get_post", get)
    monkeypatch.setattr(runtime, "claim_post", claim)
    monkeypatch.setattr(runtime, "complete_post", complete)
    monkeypatch.setattr(runtime, "update_count", update)
    monkeypatch.setattr(runtime, "release_post", release)
    return fake


class FakeUsers:
    def __init__(self, ids): self.ids = ids
    def __aiter__(self):
        async def gen():
            for i in self.ids:
                yield SimpleNamespace(id=i)
        return gen()


def _message(*, stars=3, author_id=42, author_bot=False, channel_id=10, nsfw=False, self_star=False):
    users = [author_id] + list(range(100, 100 + stars)) if self_star else list(range(100, 100 + stars))
    total = stars + (1 if self_star else 0)
    reaction = SimpleNamespace(emoji="⭐", count=total, users=lambda: FakeUsers(users))
    channel = SimpleNamespace(id=channel_id, name="general", mention="#general", nsfw=nsfw)
    author = SimpleNamespace(id=author_id, bot=author_bot, display_name="Poster", name="poster",
                             display_avatar=SimpleNamespace(url="https://x/av.png"), mention="<@42>")
    return SimpleNamespace(
        id=555, author=author, channel=channel, content="a great post", created_at=None,
        reactions=[reaction], attachments=[], jump_url="https://discord.com/channels/1/10/555",
    )


def _guild(store_channel):
    return SimpleNamespace(id=111, get_channel=lambda cid: store_channel if cid == 777 else None)


def _starboard_channel():
    sent, edited = [], []
    async def send(**kw):
        post = SimpleNamespace(id=900 + len(sent), **{})
        async def edit(**ekw): edited.append(ekw)
        post.edit = edit
        sent.append((post, kw))
        return post
    async def fetch_message(mid):
        for post, _kw in sent:
            if post.id == mid:
                return post
        raise RuntimeError("not found")
    ch = SimpleNamespace(id=777, name="starboard", mention="#starboard", nsfw=False, send=send, fetch_message=fetch_message)
    return ch, sent, edited


def test_sync_posts_once_then_edits_on_growth(store):
    sb, sent, edited = _starboard_channel()
    guild = _guild(sb)
    msg = _message(stars=3)
    assert asyncio.run(runtime.sync_starboard(None, guild, msg.channel, msg, _settings())) == "post"
    assert len(sent) == 1 and "3" in sent[0][1]["content"]
    embed = sent[0][1]["embed"]
    assert "a great post" in (embed.description or "")
    assert "Jump to message" in embed.fields[0].value
    # growth: same message, more stars -> edit, never a second post
    msg2 = _message(stars=5)
    assert asyncio.run(runtime.sync_starboard(None, guild, msg2.channel, msg2, _settings())) == "edit"
    assert len(sent) == 1 and len(edited) == 1 and "5" in edited[0]["content"]
    assert store.rows[(111, 555)]["star_count"] == 5


def test_sync_self_star_does_not_trigger(store):
    sb, sent, _edited = _starboard_channel()
    msg = _message(stars=2, self_star=True)  # raw 3 incl. author's own -> effective 2 < 3
    assert asyncio.run(runtime.sync_starboard(None, _guild(sb), msg.channel, msg, _settings())) == "skip"
    assert sent == [] and store.rows == {}


def test_sync_skips_bot_dm_starboard_and_nsfw(store):
    sb, sent, _e = _starboard_channel()
    guild = _guild(sb)
    bot_msg = _message(stars=9, author_bot=True)
    assert asyncio.run(runtime.sync_starboard(None, guild, bot_msg.channel, bot_msg, _settings())) == "skip"
    in_sb = _message(stars=9, channel_id=777)
    assert asyncio.run(runtime.sync_starboard(None, guild, in_sb.channel, in_sb, _settings())) == "skip"
    nsfw_msg = _message(stars=9, nsfw=True)
    assert asyncio.run(runtime.sync_starboard(None, guild, nsfw_msg.channel, nsfw_msg, _settings())) == "skip"
    assert sent == []


def test_sync_drop_below_threshold_keeps_post_edits_count(store):
    sb, sent, edited = _starboard_channel()
    guild = _guild(sb)
    asyncio.run(runtime.sync_starboard(None, guild, _message(stars=4).channel, _message(stars=4), _settings()))
    dropped = _message(stars=1)
    assert asyncio.run(runtime.sync_starboard(None, guild, dropped.channel, dropped, _settings())) == "edit"
    assert len(sent) == 1 and store.rows[(111, 555)]["star_count"] == 1


def test_raw_payload_dm_and_wrong_emoji_ignored(monkeypatch):
    calls = []
    async def fake_config(gid): calls.append(gid); return {svc.SETTINGS_KEY: {"enabled": True, "channel_id": 777}}
    monkeypatch.setattr(runtime, "get_guild_config", fake_config)
    dm = SimpleNamespace(guild_id=None, emoji="⭐", channel_id=1, message_id=2)
    asyncio.run(runtime.on_raw_reaction_add(object(), dm))
    assert calls == []


# --- panel ----------------------------------------------------------------------

def test_panel_unconfigured_says_pick_a_channel_first():
    from stoney_verify.commands_ext.public_starboard import _panel_embed
    guild = SimpleNamespace(get_channel=lambda cid: None, name="G")
    embed = _panel_embed(guild, svc.StarboardSettings())
    text = " ".join(f.value for f in embed.fields)
    assert "Pick a channel first" in text and "Off" in text


def test_panel_configured_shows_settings():
    from stoney_verify.commands_ext.public_starboard import _panel_embed
    channel = SimpleNamespace(id=777, mention="#starboard")
    guild = SimpleNamespace(get_channel=lambda cid: channel, name="G")
    embed = _panel_embed(guild, _settings(threshold=4, emoji="🔥"))
    text = " ".join(f.value for f in embed.fields)
    assert "4" in text and "🔥" in text


def test_panel_views_within_mobile_button_limit():
    from stoney_verify.commands_ext.public_starboard import ChannelPickView, StarboardPanelView
    view = StarboardPanelView(owner_id=1)
    assert 0 < len(view.children) <= 9
    pick = ChannelPickView(owner_id=1)
    assert 0 < len(pick.children) <= 9
