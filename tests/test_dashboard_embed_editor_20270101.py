"""Embed Studio dashboard editor (2027-01-01): bot commands.

The dashboard's Embed Studio page queues bot commands because the
Studio library lives behind the bot's own storage helpers (legacy
guild-config CAS or the v2 store). These tests patch the module's
storage wrappers with an in-memory library and prove:

- the snapshot serializes drafts (owner name resolved, project
  validated), templates, themes, media and published rows, plus the
  channels the bot may post to;
- draft save goes through draft_snapshot (per-staff, versioned) and
  verifies on re-read; template/theme/media saves validate through
  embed_studio_core and verify; deletes verify;
- a failed save (a concurrent Studio session won the race) surfaces
  as an error, never a silent overwrite;
- publish refuses role-button and form projects with the reason,
  posts plain projects through the Studio renderer, and records the
  published-history row in the Discord flow's shape;
- the worker dispatch reaches the new actions.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import embed_dashboard as ed
from stoney_verify.embed_studio_core import new_project, validate_project
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
ACTOR = 629459300854661120


def run(coro):
    return asyncio.run(coro)


class FakeChannel:
    def __init__(self, channel_id: int, name: str, *, can_post: bool = True):
        self.id = channel_id
        self.name = name
        self.position = channel_id % 100
        self.category = None
        self._can_post = can_post
        self.sent: list[dict] = []

    def permissions_for(self, _member):
        return SimpleNamespace(
            view_channel=True, send_messages=self._can_post, embed_links=self._can_post
        )

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(
            id=999000111, jump_url=f"https://discord.com/channels/{GID}/{self.id}/999000111"
        )


class FakeGuild:
    def __init__(self):
        self.id = GID
        self.name = "The 420 Lobby"
        self.member_count = 222
        self.me = SimpleNamespace(id=42)
        self._members = {ACTOR: SimpleNamespace(display_name="Owner", name="owner")}
        self.channels = [FakeChannel(555, "announcements")]

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    def get_channel(self, channel_id: int):
        return next((c for c in self.channels if c.id == int(channel_id)), None)


class FakeStore:
    """In-memory stand-in for the Studio storage helpers."""

    def __init__(self, lib: dict | None = None, *, save_ok: bool = True):
        self.lib = lib if lib is not None else {
            "revision": 0, "templates": {}, "themes": {}, "media": {}, "published": {}, "drafts": {}
        }
        self.save_ok = save_ok

    async def load(self, guild_id: int):
        return ({"fake": True}, self.lib)

    async def save(self, guild_id: int, source, lib) -> bool:
        if not self.save_ok:
            return False
        self.lib = lib
        return True


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(ed, "_load", fake.load)
    monkeypatch.setattr(ed, "_save", fake.save)
    monkeypatch.setattr(ed, "_is_text_channel", lambda c: isinstance(c, FakeChannel))
    return fake


def sample_project() -> dict:
    project = new_project()
    project["content"] = "Hello {server.name}"
    project["embeds"][0]["title"] = "Welcome"
    project["embeds"][0]["description"] = "Read the rules."
    return validate_project(project)


def test_snapshot_shape(store):
    guild = FakeGuild()
    out = run(ed.build_embed_snapshot(guild))
    assert out["status"] == "ok"
    assert out["library"]["drafts"] == []
    assert out["channels"] == [{"id": "555", "name": "announcements"}]
    assert out["limits"]["templates"] == 12
    assert any(p["key"] == "evergreen" for p in out["theme_presets"])
    assert any(t["token"] == "{server.name}" for t in out["smart_tokens"])


def test_save_and_read_draft(store):
    guild = FakeGuild()
    project = sample_project()
    out = run(ed.save_embed_draft(guild, {"actor_id": ACTOR, "project": project, "channel_id": 555}))
    assert out["verified"] is True
    drafts = out["snapshot"]["library"]["drafts"]
    assert len(drafts) == 1
    assert drafts[0]["owner_id"] == str(ACTOR)
    assert drafts[0]["owner_name"] == "Owner"
    assert drafts[0]["version"] == 1
    assert drafts[0]["project"]["embeds"][0]["title"] == "Welcome"
    # Second save bumps the version instead of conflicting.
    out2 = run(ed.save_embed_draft(guild, {"actor_id": ACTOR, "project": project}))
    assert out2["snapshot"]["library"]["drafts"][0]["version"] == 2


def test_save_draft_rejects_invalid_project(store):
    guild = FakeGuild()
    bad = new_project()
    bad["embeds"] = []
    with pytest.raises(Exception):
        run(ed.save_embed_draft(guild, {"actor_id": ACTOR, "project": bad}))


def test_delete_draft(store):
    guild = FakeGuild()
    run(ed.save_embed_draft(guild, {"actor_id": ACTOR, "project": sample_project()}))
    out = run(ed.delete_embed_draft(guild, {"actor_id": ACTOR, "owner_id": str(ACTOR)}))
    assert out["snapshot"]["library"]["drafts"] == []


def test_template_theme_media_roundtrip(store):
    guild = FakeGuild()
    project = sample_project()
    out = run(ed.save_embed_template(guild, {"actor_id": ACTOR, "name": "Rules", "project": project}))
    key = out["outcome"]["key"]
    assert out["snapshot"]["library"]["templates"][0]["name"] == "Rules"

    style = {"color": "1F8B4C", "footer": "The 420 Lobby"}
    out = run(ed.save_embed_theme(guild, {"actor_id": ACTOR, "name": "Lobby green", "style": style}))
    assert out["snapshot"]["library"]["themes"][0]["style"]["color"] == "1F8B4C"

    out = run(
        ed.save_embed_media(
            guild, {"actor_id": ACTOR, "name": "Banner", "url": "https://example.com/banner.png"}
        )
    )
    media_key = out["outcome"]["key"]
    out = run(
        ed.delete_embed_item(guild, {"actor_id": ACTOR, "section": "media", "key": media_key})
    )
    assert out["snapshot"]["library"]["media"] == []
    # Template still there; deleting it works too.
    out = run(ed.delete_embed_item(guild, {"actor_id": ACTOR, "section": "templates", "key": key}))
    assert out["snapshot"]["library"]["templates"] == []


def test_media_requires_https(store):
    guild = FakeGuild()
    with pytest.raises(Exception):
        run(ed.save_embed_media(guild, {"actor_id": ACTOR, "name": "X", "url": "http://example.com/a.png"}))


def test_failed_save_surfaces(monkeypatch):
    fake = FakeStore(save_ok=False)
    monkeypatch.setattr(ed, "_load", fake.load)
    monkeypatch.setattr(ed, "_save", fake.save)
    monkeypatch.setattr(ed, "_is_text_channel", lambda c: isinstance(c, FakeChannel))
    guild = FakeGuild()
    with pytest.raises(RuntimeError, match="changed in another Studio session"):
        run(ed.save_embed_draft(guild, {"actor_id": ACTOR, "project": sample_project()}))


def test_publish_plain_project(store):
    guild = FakeGuild()
    out = run(
        ed.publish_embed(guild, {"actor_id": ACTOR, "project": sample_project(), "channel_id": 555})
    )
    assert out["message_id"] == "999000111"
    assert out["tracked"] is True
    channel = guild.channels[0]
    assert len(channel.sent) == 1
    sent = channel.sent[0]
    # Smart text resolved against the guild before sending.
    assert sent["content"] == "Hello The 420 Lobby"
    assert sent["embeds"][0].title == "Welcome"
    published = out["snapshot"]["library"]["published"]
    assert len(published) == 1
    assert published[0]["channel_id"] == "555"
    assert published[0]["has_role_actions"] is False


def test_publish_refuses_role_project(store):
    guild = FakeGuild()
    project = sample_project()
    project["role_actions"] = [{"role_id": "123456", "label": "Events"}]
    project = validate_project(project)
    with pytest.raises(Exception, match="self-role buttons"):
        run(ed.publish_embed(guild, {"actor_id": ACTOR, "project": project, "channel_id": 555}))
    assert guild.channels[0].sent == []


def test_publish_refuses_form_project(store):
    guild = FakeGuild()
    project = sample_project()
    project["form"] = {
        "title": "Apply",
        "button_label": "Apply",
        "questions": [{"label": "Why?", "placeholder": "", "style": "short", "required": True}],
    }
    project = validate_project(project)
    with pytest.raises(Exception, match="form attached"):
        run(ed.publish_embed(guild, {"actor_id": ACTOR, "project": project, "channel_id": 555}))


def _cmd(action: str, payload: dict | None = None) -> dict:
    return {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": action,
        "payload": payload or {},
        "requested_by": str(ACTOR),
    }


def test_dispatch_routes_embed_actions(store, monkeypatch):
    guild = FakeGuild()
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    out = run(worker.execute_command(_cmd("embed_library_snapshot")))
    assert out["status"] == "ok"
    out = run(
        worker.execute_command(
            _cmd("embed_save_draft", {"actor_id": ACTOR, "project": sample_project()})
        )
    )
    assert out["verified"] is True
    out = run(
        worker.execute_command(
            _cmd("embed_publish", {"actor_id": ACTOR, "project": sample_project(), "channel_id": 555})
        )
    )
    assert out["message_id"] == "999000111"
