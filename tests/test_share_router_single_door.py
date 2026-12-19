from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import share_router_private_downloads as downloads
from stoney_verify import share_router_runtime as runtime
from stoney_verify import share_router_single_door as door


def run(coro):
    return asyncio.run(coro)


class FakeMember:
    def __init__(self, member_id: int = 444) -> None:
        self.id = member_id
        self.mention = f"<@{member_id}>"
        self.bot = False
        self.sent: list[str] = []

    async def send(self, content: str, **_kwargs):
        self.sent.append(content)
        return SimpleNamespace(id=1)


class FakeTextChannel:
    def __init__(self, channel_id: int, name: str = "chan") -> None:
        self.id = channel_id
        self.name = name
        self.mention = f"<#{channel_id}>"
        self.sent: list[str] = []

    def permissions_for(self, _member):
        return SimpleNamespace(
            view_channel=True, send_messages=True, manage_messages=True,
        )

    async def send(self, content: str = "", **_kwargs):
        self.sent.append(content)
        return SimpleNamespace(id=999)


def _destinations():
    return [
        {"target_channel_id": 22, "label": "Gaming Clips", "keywords": "share-gaming-clips gaming-clips"},
        {"target_channel_id": 33, "label": "Memes", "keywords": "share-memes memes"},
        {"target_channel_id": 44, "label": "Video Wallpapers", "keywords": "share-video-wallpapers video-wallpapers"},
    ]


# ---------------------------------------------------------------------------
# State storage
# ---------------------------------------------------------------------------


@pytest.fixture()
def routes_file(tmp_path, monkeypatch):
    path = tmp_path / "routes.json"
    monkeypatch.setattr(runtime, "ROUTES_FILE", path)
    monkeypatch.setattr(runtime, "_ROUTE_STATE_CACHE", None)
    return path


def test_single_door_state_defaults_off_and_roundtrips(routes_file) -> None:
    async def main() -> None:
        state = await runtime.guild_single_door_state(101)
        assert state["enabled"] is False
        assert state["channel_id"] == 0
        assert state["destinations"] == []

        saved = await runtime.save_single_door_state(
            101,
            enabled=True,
            channel_id=11,
            destinations=_destinations(),
        )
        assert saved["enabled"] is True
        again = await runtime.guild_single_door_state(101)
        assert again["channel_id"] == 11
        assert [d["target_channel_id"] for d in again["destinations"]] == [22, 33, 44]
        # Routes/downloads in the same bucket are untouched.
        routes, download_id = await runtime.guild_route_state(101)
        assert routes == []
        assert download_id == 0

    run(main())


def test_single_door_last_pick_persists_per_member(routes_file) -> None:
    async def main() -> None:
        await runtime.save_single_door_state(101, enabled=True, channel_id=11)
        await runtime.save_single_door_last_pick(101, 444, 33)
        await runtime.save_single_door_last_pick(101, 555, 22)
        state = await runtime.guild_single_door_state(101)
        assert state["last_pick"] == {"444": 33, "555": 22}

    run(main())


# ---------------------------------------------------------------------------
# Smart guess
# ---------------------------------------------------------------------------


def test_guess_maps_video_providers_to_clips_destination() -> None:
    names = {22: "gaming-clips", 33: "memes", 44: "video-wallpapers"}
    assert door.guess_destination_id(
        "https://www.youtube.com/watch?v=abc", _destinations(), names,
    ) == 22
    assert door.guess_destination_id(
        "https://www.tiktok.com/@x/video/1", _destinations(), names,
    ) == 22


def test_guess_maps_gif_hosts_to_memes_destination() -> None:
    names = {22: "gaming-clips", 33: "memes", 44: "video-wallpapers"}
    assert door.guess_destination_id(
        "https://media.tenor.com/abc/funny.gif", _destinations(), names,
    ) == 33
    assert door.guess_destination_id(
        "https://example.com/pic.gif", _destinations(), names,
    ) == 33


def test_guess_falls_back_to_last_pick_then_none() -> None:
    names = {22: "gaming-clips", 33: "memes", 44: "video-wallpapers"}
    assert door.guess_destination_id(
        "https://example.com/blog/post", _destinations(), names, last_pick_id=44,
    ) == 44
    assert door.guess_destination_id(
        "https://example.com/blog/post", _destinations(), names,
    ) == 0
    assert door.guess_destination_id("https://youtu.be/x", [], {}) == 0


# ---------------------------------------------------------------------------
# Delivery (canonical pipeline reuse)
# ---------------------------------------------------------------------------


def _deliver_setup(monkeypatch):
    monkeypatch.setattr(runtime.discord, "Member", FakeMember)
    monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)
    member = FakeMember()
    source = FakeTextChannel(11, "share-hub")
    target = FakeTextChannel(22, "gaming-clips")
    guild = SimpleNamespace(
        id=101, me=member,
        get_channel=lambda cid: {11: source, 22: target}.get(cid),
    )
    deleted: list[int] = []

    async def delete(**_kwargs):
        deleted.append(1)

    message = SimpleNamespace(
        id=7, guild=guild, channel=source, author=member,
        content="https://www.youtube.com/watch?v=abc",
        attachments=[], embeds=[], webhook_id=None, delete=delete,
    )

    async def link_only(*_args, **_kwargs):
        return False

    async def no_modlog(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime, "_relay_native_video_upload", link_only)
    monkeypatch.setattr(runtime, "_send_modlog", no_modlog)
    monkeypatch.setattr(runtime, "route_source_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(runtime, "route_permission_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(runtime, "_RECENT_ROUTE_KEYS", {})
    return member, source, target, message, deleted


def test_deliver_routed_share_sends_and_cleans_source(monkeypatch) -> None:
    member, _source, target, message, deleted = _deliver_setup(monkeypatch)
    sent, reason = run(runtime.deliver_routed_share(
        message, target, author=member, cleanup_source=True,
    ))
    assert sent is True
    assert reason == "sent"
    assert len(target.sent) == 1
    assert "youtube.com" in target.sent[0]
    assert "Shared by <@444>" in target.sent[0]
    assert deleted == [1]


def test_deliver_routed_share_keep_original_when_no_cleanup(monkeypatch) -> None:
    member, _source, target, message, deleted = _deliver_setup(monkeypatch)
    sent, _reason = run(runtime.deliver_routed_share(
        message, target, author=member, cleanup_source=False,
    ))
    assert sent is True
    assert deleted == []


def test_deliver_routed_share_blocks_without_target_permission(monkeypatch) -> None:
    member, _source, target, message, deleted = _deliver_setup(monkeypatch)
    target.permissions_for = lambda _m: SimpleNamespace(
        view_channel=False, send_messages=False, manage_messages=False,
    )

    async def no_rejection(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime, "_route_rejection_log", no_rejection)
    sent, reason = run(runtime.deliver_routed_share(
        message, target, author=member, cleanup_source=True,
    ))
    assert sent is False
    assert reason == "author_permission"
    assert target.sent == []
    assert deleted == []


# ---------------------------------------------------------------------------
# Door intake prompt
# ---------------------------------------------------------------------------


def _door_message(content: str = "https://www.youtube.com/watch?v=abc"):
    member = FakeMember()
    channel = FakeTextChannel(11, "share-hub")
    guild = SimpleNamespace(
        id=101, me=member,
        get_channel=lambda cid: {11: channel, 22: FakeTextChannel(22, "gaming-clips"),
                                 33: FakeTextChannel(33, "memes"),
                                 44: FakeTextChannel(44, "video-wallpapers")}.get(cid),
    )
    channel.guild = guild
    replies: list[dict] = []

    async def reply(**kwargs):
        replies.append(kwargs)
        return SimpleNamespace(id=555)

    message = SimpleNamespace(
        id=7, guild=guild, channel=channel, author=member, content=content,
        attachments=[], embeds=[], webhook_id=None, reply=reply,
    )
    return member, channel, message, replies


def _enable_door(monkeypatch, *, enabled: bool = True) -> None:
    async def state(_guild_id: int):
        return {
            "enabled": enabled, "channel_id": 11, "panel_message_id": 0,
            "destinations": _destinations(), "last_pick": {},
        }

    monkeypatch.setattr(door, "guild_single_door_state", state)
    monkeypatch.setattr(door.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(door.discord, "Member", FakeMember)


def test_door_message_prompts_author_with_guess_default(monkeypatch) -> None:
    _enable_door(monkeypatch)
    _member, _channel, message, replies = _door_message()
    run(door.handle_single_door_message(message))
    assert len(replies) == 1
    view = replies[0]["view"]
    values = [(c.value, c.default) for c in view.choices]
    assert ("22", True) in values  # YouTube guessed to Gaming Clips
    assert (door.DM_VALUE, False) in values
    assert "33" in [v for v, _d in values]


def test_door_message_ignores_plain_conversation(monkeypatch) -> None:
    _enable_door(monkeypatch)
    _member, _channel, message, replies = _door_message("hello everyone")
    run(door.handle_single_door_message(message))
    assert replies == []


def test_route_message_mode_off_never_prompts(monkeypatch) -> None:
    """Mode-off regression: a post in the would-be door channel is untouched."""
    calls: list[int] = []

    async def fake_door(message):
        calls.append(int(message.id))

    async def off_state(_guild_id: int):
        return {"enabled": False, "channel_id": 11, "panel_message_id": 0,
                "destinations": [], "last_pick": {}}

    async def empty_state(_guild_id: int):
        return [], 0

    monkeypatch.setattr(door, "handle_single_door_message", fake_door)
    monkeypatch.setattr(runtime, "guild_single_door_state", off_state)
    monkeypatch.setattr(runtime, "guild_route_state", empty_state)
    monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)

    member = FakeMember()
    channel = FakeTextChannel(11, "share-hub")
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: channel)
    message = SimpleNamespace(
        id=7, guild=guild, channel=channel, author=member,
        content="https://www.youtube.com/watch?v=abc",
        attachments=[], embeds=[], webhook_id=None,
    )
    run(runtime.route_message(message))
    assert calls == []


def test_route_message_door_on_diverts_to_prompt(monkeypatch) -> None:
    calls: list[int] = []

    async def fake_door(message):
        calls.append(int(message.id))

    async def on_state(_guild_id: int):
        return {"enabled": True, "channel_id": 11, "panel_message_id": 0,
                "destinations": [], "last_pick": {}}

    async def empty_state(_guild_id: int):
        return [], 0

    monkeypatch.setattr(door, "handle_single_door_message", fake_door)
    monkeypatch.setattr(runtime, "guild_single_door_state", on_state)
    monkeypatch.setattr(runtime, "guild_route_state", empty_state)
    monkeypatch.setattr(runtime.discord, "TextChannel", FakeTextChannel)

    member = FakeMember()
    channel = FakeTextChannel(11, "share-hub")
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: channel)
    message = SimpleNamespace(
        id=9, guild=guild, channel=channel, author=member,
        content="https://www.youtube.com/watch?v=abc",
        attachments=[], embeds=[], webhook_id=None,
    )
    run(runtime.route_message(message))
    assert calls == [9]


# ---------------------------------------------------------------------------
# Picker actions
# ---------------------------------------------------------------------------


class FakeInteraction:
    def __init__(self, guild, member) -> None:
        self.guild = guild
        self.user = member
        self.client = None
        self.followups: list[str] = []
        self.response_sends: list[str] = []
        self.response_edits: list[str] = []
        self.response = SimpleNamespace(
            defer=self._defer, is_done=lambda: True,
            send_message=self._response_send, edit_message=self._response_edit,
        )
        self.followup = SimpleNamespace(send=self._followup)

    async def _defer(self, **_kwargs):
        return None

    async def _response_send(self, content: str = "", **_kwargs):
        self.response_sends.append(content)
        return SimpleNamespace(id=1)

    async def _response_edit(self, content: str = "", **_kwargs):
        self.response_edits.append(content)
        return SimpleNamespace(id=1)

    async def _followup(self, content: str = "", **_kwargs):
        self.followups.append(content)
        return SimpleNamespace(id=1)


def test_picker_destination_pick_delivers_and_saves_last_pick(monkeypatch) -> None:
    member = FakeMember()
    target = FakeTextChannel(22, "gaming-clips")
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: target)
    monkeypatch.setattr(door.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    delivered: list[tuple] = []
    saved: list[tuple] = []

    async def fake_deliver(message, target_channel, *, author, cleanup_source):
        delivered.append((target_channel.id, cleanup_source))
        return True, "sent"

    async def fake_save(guild_id, member_id, target_id):
        saved.append((guild_id, member_id, target_id))

    monkeypatch.setattr(door, "deliver_routed_share", fake_deliver)
    monkeypatch.setattr(door, "save_single_door_last_pick", fake_save)
    interaction = FakeInteraction(guild, member)
    ctx = {"message": SimpleNamespace(id=7), "url": "https://youtu.be/x",
           "cleanup_source": True, "prompt_message": None}
    run(door._picker_pick(interaction, "22", ctx=ctx))
    assert delivered == [(22, True)]
    assert saved == [(101, 444, 22)]
    assert any("Shared to" in text for text in interaction.followups)


def test_picker_dm_pick_runs_gated_download_core(monkeypatch) -> None:
    member = FakeMember()
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: None)
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    calls: list[dict] = []

    async def fake_dm(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(downloads, "handle_download_dm_request", fake_dm)
    interaction = FakeInteraction(guild, member)
    ctx = {"message": SimpleNamespace(id=7), "url": "https://youtu.be/x",
           "cleanup_source": True, "prompt_message": None}
    run(door._picker_pick(interaction, door.DM_VALUE, ctx=ctx))
    assert len(calls) == 1
    assert calls[0]["url"] == "https://youtu.be/x"
    assert calls[0]["member"] is member


# ---------------------------------------------------------------------------
# Picker cleanup: the door channel must stay clean
# ---------------------------------------------------------------------------


class FakeDeletableMessage:
    def __init__(self, message_id: int = 555, author=None) -> None:
        self.id = message_id
        self.author = author
        self.deleted = False
        self.edits: list[dict] = []

    async def delete(self):
        self.deleted = True

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self


class FailDM(FakeMember):
    async def send(self, content: str, **_kwargs):
        raise RuntimeError("Cannot send messages to this user")


def _picker_destinations():
    return [{
        "target_channel_id": 22, "label": "Gaming Clips", "keywords": "",
        "target": FakeTextChannel(22, "gaming-clips"),
    }]


def _patch_download_core(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def fake_dm(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(downloads, "handle_download_dm_request", fake_dm)
    return calls


def test_picker_destination_pick_deletes_prompt_instead_of_thanks_edit(monkeypatch) -> None:
    member = FakeMember()
    target = FakeTextChannel(22, "gaming-clips")
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: target)
    monkeypatch.setattr(door.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(door.discord, "Member", FakeMember)

    async def fake_deliver(message, target_channel, *, author, cleanup_source):
        return True, "sent"

    async def fake_save(guild_id, member_id, target_id):
        return None

    monkeypatch.setattr(door, "deliver_routed_share", fake_deliver)
    monkeypatch.setattr(door, "save_single_door_last_pick", fake_save)
    prompt = FakeDeletableMessage()
    interaction = FakeInteraction(guild, member)
    ctx = {"message": SimpleNamespace(id=7), "url": "https://youtu.be/x",
           "cleanup_source": True, "prompt_message": prompt}
    run(door._picker_pick(interaction, "22", ctx=ctx))
    assert prompt.deleted is True
    assert prompt.edits == []  # No leftover "Shared — thanks!" message.
    assert any("Shared to" in text for text in interaction.followups)


def test_picker_dm_pick_deletes_source_and_prompt(monkeypatch) -> None:
    member = FakeMember()
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: None)
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    calls = _patch_download_core(monkeypatch)
    source = FakeDeletableMessage(message_id=7)
    prompt = FakeDeletableMessage()
    interaction = FakeInteraction(guild, member)
    ctx = {"message": source, "url": "https://youtu.be/x",
           "cleanup_source": True, "prompt_message": prompt}
    run(door._picker_pick(interaction, door.DM_VALUE, ctx=ctx))
    assert len(calls) == 1
    assert source.deleted is True
    assert prompt.deleted is True


def test_picker_dm_pick_without_cleanup_keeps_messages(monkeypatch) -> None:
    """Modal/context flows pass a stub (cleanup_source=False): never delete."""
    member = FakeMember()
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: None)
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    _patch_download_core(monkeypatch)
    source = FakeDeletableMessage(message_id=7)
    prompt = FakeDeletableMessage()
    interaction = FakeInteraction(guild, member)
    ctx = {"message": source, "url": "https://youtu.be/x",
           "cleanup_source": False, "prompt_message": prompt}
    run(door._picker_pick(interaction, door.DM_VALUE, ctx=ctx))
    assert source.deleted is False
    assert prompt.deleted is False


def _cancel_ctx(member, *, dm_member=None):
    source = FakeDeletableMessage(message_id=7, author=dm_member or member)
    prompt = FakeDeletableMessage()
    ctx = {"message": source, "url": "https://youtu.be/x",
           "cleanup_source": True, "prompt_message": prompt}
    view = door.build_picker_view(
        author_id=int(member.id), destinations=_picker_destinations(),
        default_target_id=22, ctx=ctx,
    )
    return view, source, prompt


def test_picker_cancel_dms_link_back_then_deletes_both() -> None:
    member = FakeMember()
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: None)
    view, source, prompt = _cancel_ctx(member)
    interaction = FakeInteraction(guild, member)
    run(view.on_cancel(interaction))
    assert member.sent and "https://youtu.be/x" in member.sent[0]
    assert source.deleted is True
    assert prompt.deleted is True


def test_picker_cancel_dm_failure_keeps_original() -> None:
    member = FailDM()
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: None)
    view, source, prompt = _cancel_ctx(member)
    interaction = FakeInteraction(guild, member)
    run(view.on_cancel(interaction))
    assert source.deleted is False  # No data loss when the DM can't land.
    assert prompt.deleted is False
    told = prompt.edits + [
        {"content": c} for c in interaction.response_edits + interaction.response_sends
    ]
    assert any("kept" in str(edit.get("content", "")) for edit in told)


def test_picker_timeout_dms_link_back_and_deletes_both() -> None:
    member = FakeMember()
    view, source, prompt = _cancel_ctx(member)
    run(view.on_timeout())
    assert member.sent and "https://youtu.be/x" in member.sent[0]
    assert source.deleted is True
    assert prompt.deleted is True


def test_picker_timeout_dm_failure_keeps_original_deletes_prompt() -> None:
    member = FailDM()
    view, source, prompt = _cancel_ctx(member)
    run(view.on_timeout())
    assert source.deleted is False
    assert prompt.deleted is True


# ---------------------------------------------------------------------------
# Panel + context menu surfaces
# ---------------------------------------------------------------------------


def test_panel_view_has_fixed_button_ids() -> None:
    view = door.SingleDoorPanelView()
    ids = {child.custom_id for child in view.children}
    assert door.PANEL_SHARE_CUSTOM_ID in ids
    assert door.PANEL_DM_CUSTOM_ID in ids
    assert view.timeout is None


def test_panel_embed_lists_destinations() -> None:
    state = {"destinations": _destinations()}
    embed = door.single_door_panel_embed(state)
    text = " ".join(
        [embed.description or ""] + [f.value or "" for f in embed.fields]
    )
    assert "Download to DM" in text
    assert "Gaming Clips" in text


def test_context_menu_opens_picker_and_keeps_original(monkeypatch) -> None:
    member = FakeMember()
    target = FakeTextChannel(22, "gaming-clips")
    guild = SimpleNamespace(id=101, me=member, get_channel=lambda cid: target)
    monkeypatch.setattr(door.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(door.discord, "Member", FakeMember)

    async def state(_guild_id: int):
        return {"enabled": True, "channel_id": 11, "panel_message_id": 0,
                "destinations": _destinations(), "last_pick": {}}

    monkeypatch.setattr(door, "guild_single_door_state", state)
    sent: list[dict] = []

    async def send_message(content: str = "", **kwargs):
        sent.append({"content": content, **kwargs})

    interaction = SimpleNamespace(
        guild=guild, user=member,
        response=SimpleNamespace(send_message=send_message),
    )
    message = SimpleNamespace(
        id=7, guild=guild, author=FakeMember(999),
        content="check this https://www.youtube.com/watch?v=abc",
        attachments=[], embeds=[],
    )
    run(door._share_or_download_context(interaction, message))
    assert len(sent) == 1
    view = sent[0]["view"]
    assert door.DM_VALUE in [c.value for c in view.choices]
    assert sent[0].get("ephemeral") is True


def test_dm_request_respects_cooldown(monkeypatch) -> None:
    member = FakeMember()
    guild = SimpleNamespace(id=101)
    problems: list[str] = []

    async def problem(text: str) -> None:
        problems.append(text)

    async def main() -> None:
        downloads.reset_download_state_for_tests()
        downloads._gate()  # Bind the state to this event loop before presetting.
        downloads._LAST_REQUEST[(101, 444)] = __import__("time").monotonic()
        result = await downloads.handle_download_dm_request(
            guild=guild, member=member,
            url="https://www.youtube.com/watch?v=abc", problem=problem,
        )
        assert result is True

    run(main())
    assert any("cooldown" in text for text in problems)
    downloads.reset_download_state_for_tests()


# ---------------------------------------------------------------------------
# Lock-free snapshot + panel ack window (2026-11-23 timeout fix)
# ---------------------------------------------------------------------------


def test_snapshot_reads_existing_saved_file_shape(routes_file) -> None:
    """Replay: a share_routes.json written in the current on-disk shape must
    read identically through the new snapshot path and the awaited path."""
    import json

    routes_file.write_text(json.dumps({
        "101": {
            "download_channel_id": "55",
            "routes": [],
            "single_door": {
                "enabled": True,
                "channel_id": "11",
                "panel_message_id": "999",
                "destinations": _destinations(),
                "last_pick": {"444": "33"},
            },
        },
    }), encoding="utf-8")

    snapshot = runtime.guild_single_door_state_snapshot(101)
    assert snapshot["enabled"] is True
    assert snapshot["channel_id"] == 11
    assert snapshot["panel_message_id"] == 999
    assert [d["target_channel_id"] for d in snapshot["destinations"]] == [22, 33, 44]
    assert snapshot["last_pick"] == {"444": 33}
    assert run(runtime.guild_single_door_state(101)) == snapshot


def test_snapshot_returns_while_data_lock_is_held(routes_file) -> None:
    """The snapshot must not queue behind _DATA_LOCK: with the lock held by
    another holder it still returns the saved state, synchronously."""

    async def main() -> None:
        await runtime.save_single_door_state(
            101, enabled=True, channel_id=11, panel_message_id=999,
            destinations=_destinations(),
        )
        await runtime._DATA_LOCK.acquire()
        try:
            snapshot = runtime.guild_single_door_state_snapshot(101)
        finally:
            runtime._DATA_LOCK.release()
        assert snapshot["enabled"] is True
        assert snapshot["panel_message_id"] == 999

    run(main())


class FakePanelInteraction:
    def __init__(self, *, channel_id: int = 11, message_id: int = 999) -> None:
        self.guild = SimpleNamespace(id=101)
        self.user = FakeMember()
        self.channel_id = channel_id
        self.message = SimpleNamespace(id=message_id)
        self.sent: list[str] = []
        self.response = SimpleNamespace(send_message=self._send_message)

    async def _send_message(self, content: str = "", **_kwargs):
        self.sent.append(content)
        return SimpleNamespace(id=1)


def _panel_state(**overrides):
    state = {
        "enabled": True, "channel_id": 11, "panel_message_id": 999,
        "destinations": _destinations(), "last_pick": {},
    }
    state.update(overrides)
    return state


def _forbid_awaited_state(monkeypatch) -> list[int]:
    calls: list[int] = []

    async def forbidden(_guild_id: int):
        calls.append(1)
        raise AssertionError("interaction path awaited the locked state read")

    monkeypatch.setattr(door, "guild_single_door_state", forbidden)
    return calls


def test_panel_interaction_check_ok_from_snapshot(monkeypatch) -> None:
    calls = _forbid_awaited_state(monkeypatch)
    monkeypatch.setattr(
        door, "guild_single_door_state_snapshot", lambda _gid: _panel_state(),
    )
    view = door.SingleDoorPanelView()
    interaction = FakePanelInteraction()
    assert run(view.interaction_check(interaction)) is True
    assert interaction.sent == []
    assert calls == []


def test_panel_interaction_check_rejects_stale_panel(monkeypatch) -> None:
    calls = _forbid_awaited_state(monkeypatch)
    monkeypatch.setattr(
        door, "guild_single_door_state_snapshot", lambda _gid: _panel_state(),
    )
    view = door.SingleDoorPanelView()
    interaction = FakePanelInteraction(message_id=1234)  # not the live panel
    assert run(view.interaction_check(interaction)) is False
    assert any("replaced" in text for text in interaction.sent)
    assert calls == []


def test_panel_interaction_check_rejects_when_disabled(monkeypatch) -> None:
    _forbid_awaited_state(monkeypatch)
    monkeypatch.setattr(
        door, "guild_single_door_state_snapshot",
        lambda _gid: _panel_state(enabled=False),
    )
    view = door.SingleDoorPanelView()
    interaction = FakePanelInteraction()
    assert run(view.interaction_check(interaction)) is False
    assert any("replaced" in text for text in interaction.sent)


def test_share_link_modal_on_submit_uses_snapshot(monkeypatch) -> None:
    calls = _forbid_awaited_state(monkeypatch)
    monkeypatch.setattr(
        door, "guild_single_door_state_snapshot", lambda _gid: _panel_state(),
    )
    monkeypatch.setattr(door.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(door.discord, "Member", FakeMember)

    member = FakeMember()
    door_channel = FakeTextChannel(11, "share-hub")
    targets = {cid: FakeTextChannel(cid, name) for cid, name in (
        (22, "gaming-clips"), (33, "memes"), (44, "video-wallpapers"),
    )}
    guild = SimpleNamespace(
        id=101, me=member, get_channel=lambda cid: targets.get(cid),
    )
    sent: list[dict] = []

    async def send_message(content: str = "", **kwargs):
        sent.append({"content": content, **kwargs})

    interaction = SimpleNamespace(
        guild=guild, user=member,
        response=SimpleNamespace(send_message=send_message),
    )
    modal = door.ShareLinkModal(door_channel=door_channel)
    modal.link._value = "https://www.youtube.com/watch?v=abc"
    run(modal.on_submit(interaction))
    assert calls == []
    assert len(sent) == 1
    assert sent[0]["content"] == "Where should this go?"
    view = sent[0]["view"]
    assert ("22", True) in [(c.value, c.default) for c in view.choices]


class FakeReadyBot:
    """Bot double whose add_view feeds a real discord.py ViewStore."""

    def __init__(self) -> None:
        from discord.ui.view import ViewStore

        self.store = ViewStore(SimpleNamespace())
        self.views: list = []
        self.listeners: dict[str, list] = {}

    def add_view(self, view, message_id=None) -> None:
        self.views.append(view)
        self.store.add_view(view, message_id=message_id)

    def add_listener(self, coro_fn, name: str) -> None:
        self.listeners.setdefault(name, []).append(coro_fn)


class FakeTree:
    def __init__(self) -> None:
        self.added: list = []

    def add_command(self, command) -> None:
        self.added.append(command)

    def get_command(self, *_args, **_kwargs):
        return None


def test_register_single_door_never_touches_command_tree() -> None:
    """The pinned command contract forbids a second context-menu root."""
    tree = FakeTree()
    bot = FakeReadyBot()
    door.register_single_door(bot, tree)
    assert tree.added == []
    # Registration is import-time/sync: the view must NOT be built or added
    # here (see the dispatch regression test below) — only the on_ready
    # listener is attached, exactly once even if registration repeats.
    assert bot.views == []
    assert len(bot.listeners.get("on_ready", [])) == 1
    door.register_single_door(bot, tree)
    assert len(bot.listeners.get("on_ready", [])) == 1


def test_registered_panel_view_actually_dispatches() -> None:
    """Regression: a view constructed with no running loop is undispatchable.

    discord.py's BaseView only creates its stopped-future when a loop is
    running at construction; ViewStore.add_view never creates it for a
    timeout=None view, and _dispatch_item silently returns None when it is
    missing — every panel press timed out (2026-11-23). Production
    registration is sync (import time), so the view must be constructed
    inside the on_ready listener instead.
    """
    bot = FakeReadyBot()
    door.register_single_door(bot, FakeTree())
    assert bot.views == []

    async def main() -> None:
        for listener in bot.listeners["on_ready"]:
            await listener()
        # A reconnect refire must not register a second view.
        for listener in bot.listeners["on_ready"]:
            await listener()
        assert len(bot.views) == 1
        view = bot.views[0]
        assert isinstance(view, door.SingleDoorPanelView)
        stopped = view._BaseView__stopped
        assert stopped is not None
        assert not stopped.done()
        key = (door.discord.ComponentType.button.value, door.PANEL_SHARE_CUSTOM_ID)
        item = bot.store._views[None][key]
        task = view._dispatch_item(item, FakePanelInteraction())
        assert task is not None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    run(main())


# ---------------------------------------------------------------------------
# DM to a Friend
# ---------------------------------------------------------------------------


def test_panel_view_has_friend_button() -> None:
    view = door.SingleDoorPanelView()
    buttons = {child.custom_id: child for child in view.children}
    assert door.PANEL_FRIEND_CUSTOM_ID == "dank:share:door:friend:v1"
    assert door.PANEL_FRIEND_CUSTOM_ID in buttons
    assert buttons[door.PANEL_FRIEND_CUSTOM_ID].label == "DM to a Friend"


def test_panel_embed_mentions_dm_to_a_friend() -> None:
    embed = door.single_door_panel_embed({"destinations": _destinations()})
    assert "DM to a Friend" in (embed.description or "")


def test_picker_offers_friend_choice() -> None:
    ctx = {"message": SimpleNamespace(id=7), "url": "https://youtu.be/x",
           "cleanup_source": False, "prompt_message": None}
    view = door.build_picker_view(
        author_id=444, destinations=_picker_destinations(),
        default_target_id=22, ctx=ctx,
    )
    values = [c.value for c in view.choices]
    assert door.DM_VALUE in values
    assert door.FRIEND_VALUE in values


def _friend_guild(sender, friend=None):
    members = {int(sender.id): sender}
    if friend is not None:
        members[int(friend.id)] = friend
    return SimpleNamespace(
        id=101, me=sender, get_channel=lambda cid: None,
        get_member=lambda mid: members.get(int(mid)),
    )


def _friend_view(guild, url="https://youtu.be/x", ctx=None):
    return door.FriendPickerView(
        author_id=444, guild=guild, url=url,
        ctx=ctx or {"cleanup_source": False, "prompt_message": None},
    )


def test_friend_pick_self_is_rejected_and_nothing_sent(monkeypatch) -> None:
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    sender = FakeMember(444)
    guild = _friend_guild(sender)
    calls = _patch_download_core(monkeypatch)
    view = _friend_view(guild)
    interaction = FakeInteraction(guild, sender)
    run(view._picked(interaction, sender))
    assert calls == []
    assert sender.sent == []
    assert any("That's you" in text for text in interaction.followups)


def test_friend_pick_bot_is_rejected_and_nothing_sent(monkeypatch) -> None:
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    sender = FakeMember(444)
    bot_friend = FakeMember(777)
    bot_friend.bot = True
    guild = _friend_guild(sender, bot_friend)
    calls = _patch_download_core(monkeypatch)
    view = _friend_view(guild)
    interaction = FakeInteraction(guild, sender)
    run(view._picked(interaction, bot_friend))
    assert calls == []
    assert bot_friend.sent == []
    assert any("Bots can't" in text for text in interaction.followups)


def test_friend_pick_non_member_is_rejected_and_nothing_sent(monkeypatch) -> None:
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    sender = FakeMember(444)
    guild = _friend_guild(sender)
    calls = _patch_download_core(monkeypatch)
    view = _friend_view(guild)
    interaction = FakeInteraction(guild, sender)
    outsider = SimpleNamespace(id=999, bot=False)
    run(view._picked(interaction, outsider))
    assert calls == []
    assert any("isn't a member" in text for text in interaction.followups)


def test_friend_pick_valid_delivers_to_friend_not_sender(monkeypatch) -> None:
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    sender = FakeMember(444)
    friend = FakeMember(777)
    guild = _friend_guild(sender, friend)
    calls = _patch_download_core(monkeypatch)
    view = _friend_view(guild)
    interaction = FakeInteraction(guild, sender)
    run(view._picked(interaction, friend))
    assert len(calls) == 1
    assert calls[0]["member"] is sender
    assert calls[0]["recipient"] is friend
    assert calls[0]["url"] == "https://youtu.be/x"


def test_picker_friend_choice_opens_friend_picker(monkeypatch) -> None:
    monkeypatch.setattr(door.discord, "Member", FakeMember)
    sender = FakeMember(444)
    guild = _friend_guild(sender)
    interaction = FakeInteraction(guild, sender)
    captured: list[dict] = []

    async def followup_send(content="", **kwargs):
        captured.append({"content": content, **kwargs})
        return SimpleNamespace(id=1)

    interaction.followup = SimpleNamespace(send=followup_send)
    ctx = {"message": SimpleNamespace(id=7), "url": "https://youtu.be/x",
           "cleanup_source": False, "prompt_message": None}
    run(door._picker_pick(interaction, door.FRIEND_VALUE, ctx=ctx))
    assert len(captured) == 1
    assert isinstance(captured[0]["view"], door.FriendPickerView)


def test_friend_download_core_delivers_to_recipient_with_attribution(monkeypatch) -> None:
    sender = FakeMember(444)
    friend = FakeMember(777)
    guild = SimpleNamespace(id=101)
    problems: list[str] = []

    async def problem(text: str) -> None:
        problems.append(text)

    async def fake_run_download(**kwargs):
        await kwargs["send_delivery"]("🎬 Video shared with Dank Shield:", file=None)
        return True

    monkeypatch.setattr(downloads, "_run_download", fake_run_download)

    async def main() -> None:
        downloads.reset_download_state_for_tests()
        result = await downloads.handle_download_dm_request(
            guild=guild, member=sender, recipient=friend,
            url="https://www.youtube.com/watch?v=abc", problem=problem,
        )
        assert result is True
        # Cooldown/busy state is keyed on the sender, never the recipient.
        assert (101, 444) in downloads._LAST_REQUEST
        assert (101, 777) not in downloads._LAST_REQUEST

    run(main())
    assert sender.sent == []
    assert len(friend.sent) == 1
    assert "sent you this video via Share Hub" in friend.sent[0]
    assert "<@444>" in friend.sent[0]
    downloads.reset_download_state_for_tests()


def test_friend_download_cooldown_is_keyed_on_sender(monkeypatch) -> None:
    sender = FakeMember(444)
    friend = FakeMember(777)
    guild = SimpleNamespace(id=101)
    problems: list[str] = []

    async def problem(text: str) -> None:
        problems.append(text)

    async def main() -> None:
        downloads.reset_download_state_for_tests()
        downloads._gate()  # Bind the state to this event loop before presetting.
        downloads._LAST_REQUEST[(101, 444)] = __import__("time").monotonic()
        result = await downloads.handle_download_dm_request(
            guild=guild, member=sender, recipient=friend,
            url="https://www.youtube.com/watch?v=abc", problem=problem,
        )
        assert result is True

    run(main())
    assert any("cooldown" in text for text in problems)
    assert friend.sent == []
    downloads.reset_download_state_for_tests()
