from __future__ import annotations

"""One-step /toke form modal + standard GIF-capture Start Sesh (owner orders, 2027-01-01).

Originally pressing Start Sesh on the /toke home called the sesh
starter with no message at all, and — with no upload — dropped the
member into a 90-second "send a GIF in chat" capture draft. Any words
typed in the same chat message as that GIF were silently discarded:
the publisher only ever read the draft note, which the button path
never set.

The one-step modal (message + optional GIF/image link + optional
upload) was added so a sesh can carry a message in a single form, and
the capture path now recovers text typed alongside the GIF when the
draft note is empty. The owner's final word the same night: the OLD
way stays the standard — Start Sesh starts the GIF-capture draft (the
only route to Discord's built-in GIF picker), and the modal lives on
the secondary "Use the form instead" button for anyone who prefers it.

Modal serialization is pinned the same way as the Soundboard upload
modal (PR #1066 incident): Discord caps every modal Label text and
description at 100 characters and rejects the whole modal (400/50035)
past it, and discord.py does not validate that client-side — so the
tests assert on the serialized payload Discord actually receives.
"""

import asyncio
from types import SimpleNamespace

import discord

from stoney_verify.commands_ext import public_toke as toke


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeMember:
    def __init__(self, user_id: int = 7839, role_ids=(776,)):
        self.id = user_id
        self.display_name = "Sesh Host"
        self.roles = [SimpleNamespace(id=rid) for rid in role_ids]


class FakeRole:
    def __init__(self, role_id: int):
        self.id = role_id
        self.mention = f"<@&{role_id}>"
        self.mentionable = True


class FakeTextChannel:
    def __init__(self, channel_id: int = 99981):
        self.id = channel_id
        self.mention = f"<#{channel_id}>"

    def permissions_for(self, _member):
        return SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=True,
            attach_files=True, mention_everyone=False,
            read_message_history=True, manage_messages=True,
        )


class FakeFollowup:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})


def _impl_harness(monkeypatch):
    """Wire _open_toke_command_impl to fakes; returns (interaction, calls)."""
    calls: dict[str, object] = {"publish": [], "capture": [], "replies": []}
    roles = {776: FakeRole(776), 555: FakeRole(555)}
    channel = FakeTextChannel()
    member = FakeMember()
    guild = SimpleNamespace(
        id=55378, me=FakeMember(user_id=1, role_ids=()),
        get_role=lambda rid: roles.get(rid),
        get_channel=lambda cid: None,
    )
    interaction = SimpleNamespace(
        guild=guild, user=member, channel=channel,
        client=SimpleNamespace(intents=SimpleNamespace(message_content=True)),
        followup=FakeFollowup(),
    )

    monkeypatch.setattr(discord, "Member", FakeMember)
    monkeypatch.setattr(discord, "Role", FakeRole)
    monkeypatch.setattr(discord, "TextChannel", FakeTextChannel)

    async def fake_config(_guild):
        return {}

    async def fake_defer(_interaction):
        return None

    async def fake_cooldown(*_args, **_kwargs):
        return 0.0, ""

    async def fake_publish(**kwargs):
        calls["publish"].append(kwargs)
        return SimpleNamespace(id=42, jump_url="https://example.invalid/jump")

    async def fake_reply(_interaction, content, *, ok=False):
        calls["replies"].append(content)

    def fake_capture(*args, **kwargs):
        calls["capture"].append((args, kwargs))
        return object()

    monkeypatch.setattr(toke, "_config", fake_config)
    monkeypatch.setattr(toke, "parse_community_pings", lambda cfg: object())
    monkeypatch.setattr(toke, "toke_role_ids", lambda model, cfg: (776, 555))
    monkeypatch.setattr(toke, "settings_from_config", lambda cfg: {"session_minutes": 60})
    monkeypatch.setattr(toke, "_persistent_cooldown_remaining", fake_cooldown)
    monkeypatch.setattr(toke, "_defer_private", fake_defer)
    monkeypatch.setattr(toke, "_publish_toke", fake_publish)
    monkeypatch.setattr(toke, "_reply", fake_reply)
    monkeypatch.setattr(toke, "begin_capture", fake_capture)
    monkeypatch.setattr(toke, "pending_for", lambda gid, uid: None)
    return interaction, calls


# ---------------------------------------------------------------------------
# Modal shape + serialization
# ---------------------------------------------------------------------------

def _walk_label_strings(node, out):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"label", "description"} and isinstance(value, str):
                out.append(value)
            _walk_label_strings(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk_label_strings(item, out)


def _walk_components(node, types, out):
    if isinstance(node, dict):
        if node.get("type") in types:
            out.append(node)
        for value in node.values():
            _walk_components(value, types, out)
    elif isinstance(node, list):
        for item in node:
            _walk_components(item, types, out)


def test_start_modal_serialized_labels_within_discord_limit() -> None:
    payload = toke.TokeStartModal().to_dict()
    strings: list[str] = []
    _walk_label_strings(payload, strings)
    assert strings, "modal serialized with no label/description strings at all"
    assert all(len(text) <= 100 for text in strings), strings


def test_start_modal_has_message_link_and_optional_upload() -> None:
    payload = toke.TokeStartModal().to_dict()
    text_inputs: list[dict] = []
    _walk_components(payload, {4}, text_inputs)
    by_label = {item.get("label"): item for item in text_inputs}
    assert by_label["Message (optional)"]["max_length"] == 180
    assert by_label["Message (optional)"]["required"] is False
    assert by_label["GIF / image link (optional)"]["required"] is False

    uploads: list[dict] = []
    _walk_components(payload, {19}, uploads)
    assert len(uploads) == 1, "optional FileUpload did not survive serialization"
    assert uploads[0]["required"] is False
    assert uploads[0]["min_values"] == 0
    assert uploads[0]["max_values"] == 1


# ---------------------------------------------------------------------------
# Start Sesh button = the standard capture route (owner order)
# ---------------------------------------------------------------------------

def test_start_sesh_button_routes_to_capture_impl_without_args(monkeypatch) -> None:
    """Start Sesh is the standard way again: it must start the existing
    capture flow, not the modal — Discord's built-in GIF picker only
    exists in the chat message box, so the button hands the press to
    the canonical impl with no message/upload, exactly the slash path
    that begins the 90-second draft."""
    seen: dict[str, object] = {}

    async def fake_impl(interaction, **kwargs):
        seen["interaction"] = interaction
        seen["kwargs"] = kwargs

    monkeypatch.setattr(toke, "_open_toke_command_impl", fake_impl)
    view = toke.TokeHomeView(123, can_manage=False)
    button = next(item for item in view.children if getattr(item, "label", "") == "Start Sesh")
    interaction = SimpleNamespace(user=SimpleNamespace(id=123))
    asyncio.run(button.callback(interaction))
    assert seen["interaction"] is interaction
    assert seen["kwargs"] == {}, "Start Sesh must not pass modal/direct args"
    # The form button is the secondary route and still sits next to it.
    assert any(getattr(item, "label", "") == "Use the form instead" for item in view.children)


# ---------------------------------------------------------------------------
# Modal submit → one-step publish via the canonical impl
# ---------------------------------------------------------------------------

def _run_modal_submit(monkeypatch, *, message="", link="", uploads=()):
    seen: dict[str, object] = {}

    async def fake_impl(interaction, **kwargs):
        seen["interaction"] = interaction
        seen.update(kwargs)

    monkeypatch.setattr(toke, "_open_toke_command_impl", fake_impl)
    monkeypatch.setattr(
        discord.ui.FileUpload, "values", property(lambda _self: list(uploads))
    )
    modal = toke.TokeStartModal()
    modal.message_input._value = message
    modal.media_input._value = link
    interaction = object()
    asyncio.run(modal.on_submit(interaction))
    assert seen["interaction"] is interaction
    return seen


def test_modal_submit_passes_message_and_link_in_one_step(monkeypatch) -> None:
    seen = _run_modal_submit(
        monkeypatch, message="roof sesh tonight",
        link="https://media.tenor.com/abc/x.gif",
    )
    assert seen["message"] == "roof sesh tonight"
    assert seen["media"] == "https://media.tenor.com/abc/x.gif"
    assert seen["upload"] is None
    assert seen["direct"] is True


def test_modal_submit_passes_upload_in_one_step(monkeypatch) -> None:
    upload = SimpleNamespace(filename="sesh.gif", content_type="image/gif")
    seen = _run_modal_submit(monkeypatch, message="with upload", uploads=(upload,))
    assert seen["upload"] is upload
    assert seen["media"] is None
    assert seen["direct"] is True


def test_modal_submit_blank_fields_become_none(monkeypatch) -> None:
    seen = _run_modal_submit(monkeypatch, message="  ", link="")
    assert seen["message"] is None
    assert seen["media"] is None
    assert seen["upload"] is None
    assert seen["direct"] is True


# ---------------------------------------------------------------------------
# Impl: direct (modal) path publishes immediately — no capture step
# ---------------------------------------------------------------------------

def test_impl_direct_with_message_and_link_publishes_media(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    asyncio.run(toke._open_toke_command_impl(
        interaction, message="roof sesh tonight",
        media="https://media.tenor.com/abc/x.gif", direct=True,
    ))
    assert calls["capture"] == []
    assert len(calls["publish"]) == 1
    published = calls["publish"][0]
    assert published["message_text"] == "roof sesh tonight"
    assert published["clean_media"] == "https://media.tenor.com/abc/x.gif"
    assert published["upload"] is None
    assert interaction.followup.sent, "no confirmation was sent"


def test_impl_direct_blank_publishes_immediately_without_media(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    asyncio.run(toke._open_toke_command_impl(interaction, direct=True))
    assert calls["capture"] == [], "modal path must not enter the GIF-capture step"
    assert len(calls["publish"]) == 1
    published = calls["publish"][0]
    assert published["message_text"] == ""
    assert published["clean_media"] == ""
    assert published["upload"] is None


def test_impl_direct_with_upload_publishes_upload(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    upload = SimpleNamespace(filename="sesh.gif", content_type="image/gif")
    asyncio.run(toke._open_toke_command_impl(
        interaction, message="with upload", upload=upload, direct=True,
    ))
    assert calls["capture"] == []
    assert len(calls["publish"]) == 1
    assert calls["publish"][0]["upload"] is upload
    assert calls["publish"][0]["message_text"] == "with upload"


def test_impl_link_and_upload_conflict_errors_without_publishing(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    upload = SimpleNamespace(filename="sesh.gif", content_type="image/gif")
    asyncio.run(toke._open_toke_command_impl(
        interaction, media="https://media.tenor.com/abc/x.gif",
        upload=upload, direct=True,
    ))
    assert calls["publish"] == []
    assert calls["capture"] == []
    assert any("either a media URL or an upload" in text for text in calls["replies"])


def test_impl_without_direct_still_uses_gif_capture(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    asyncio.run(toke._open_toke_command_impl(interaction, message="via slash"))
    assert len(calls["capture"]) == 1, "slash path lost its GIF composer"
    assert calls["publish"] == []
    assert interaction.followup.sent, "capture instructions were not sent"


# ---------------------------------------------------------------------------
# Capture path: text typed alongside the GIF is no longer discarded
# ---------------------------------------------------------------------------

def _draft_harness(monkeypatch):
    calls: dict[str, object] = {"publish": []}
    roles = {776: FakeRole(776), 555: FakeRole(555)}
    channel = FakeTextChannel()
    guild = SimpleNamespace(
        id=55378,
        get_role=lambda rid: roles.get(rid),
        get_channel=lambda cid: channel if cid == 99981 else None,
    )
    member = FakeMember()

    monkeypatch.setattr(discord, "Member", FakeMember)
    monkeypatch.setattr(discord, "Role", FakeRole)
    monkeypatch.setattr(discord, "TextChannel", FakeTextChannel)

    async def fake_config(_guild):
        return {}

    async def fake_publish(**kwargs):
        calls["publish"].append(kwargs)
        return SimpleNamespace(id=42)

    monkeypatch.setattr(toke, "_config", fake_config)
    monkeypatch.setattr(toke, "parse_community_pings", lambda cfg: object())
    monkeypatch.setattr(toke, "toke_role_ids", lambda model, cfg: (776, 555))
    monkeypatch.setattr(toke, "settings_from_config", lambda cfg: {})
    monkeypatch.setattr(toke, "_publish_toke", fake_publish)
    monkeypatch.setattr(
        toke, "media_url_from_message",
        lambda msg, **_kwargs: "https://media.tenor.com/abc/x.gif",
    )
    return guild, member, calls


def test_capture_fallback_uses_text_typed_with_the_gif(monkeypatch) -> None:
    guild, member, calls = _draft_harness(monkeypatch)
    draft = SimpleNamespace(guild_id=55378, destination_id=99981, note="", voice_channel_id=0)
    media_message = SimpleNamespace(
        content="come to the roof https://media.tenor.com/abc/x.gif",
        attachments=[],
    )
    asyncio.run(toke.publish_toke_from_draft(guild, member, draft, media_message))
    assert len(calls["publish"]) == 1
    published = calls["publish"][0]
    assert published["message_text"] == "come to the roof"
    assert published["clean_media"] == "https://media.tenor.com/abc/x.gif"


# ---------------------------------------------------------------------------
# Use the form instead: the one-step modal route (secondary, owner order)
# ---------------------------------------------------------------------------

def test_form_button_opens_modal() -> None:
    """The form button is the secondary route: it opens the one-step
    modal (message + link + upload); its submit — not the button —
    reaches the canonical send path."""
    view = toke.TokeHomeView(123, can_manage=False)
    button = next(
        item for item in view.children
        if getattr(item, "label", "") == "Use the form instead"
    )
    sent: list[object] = []

    class _Response:
        async def send_modal(self, modal):
            sent.append(modal)

    interaction = SimpleNamespace(user=SimpleNamespace(id=123), response=_Response())
    asyncio.run(button.callback(interaction))
    assert len(sent) == 1
    assert isinstance(sent[0], toke.TokeStartModal)


def test_capture_prompt_explains_gif_button_and_words_on_card(monkeypatch) -> None:
    interaction, calls = _impl_harness(monkeypatch)
    asyncio.run(toke._open_toke_command_impl(interaction))
    assert len(calls["capture"]) == 1
    assert interaction.followup.sent, "capture instructions were not sent"
    prompt = str(interaction.followup.sent[0]["content"])
    assert "GIF button" in prompt
    assert "90 seconds" in prompt
    assert "type your message right here in chat" in prompt
    assert "sesh card" in prompt


def test_capture_fallback_keeps_existing_draft_note(monkeypatch) -> None:
    guild, member, calls = _draft_harness(monkeypatch)
    draft = SimpleNamespace(
        guild_id=55378, destination_id=99981, note="note from the slash field",
        voice_channel_id=0,
    )
    media_message = SimpleNamespace(
        content="different words https://media.tenor.com/abc/x.gif",
        attachments=[],
    )
    asyncio.run(toke.publish_toke_from_draft(guild, member, draft, media_message))
    assert len(calls["publish"]) == 1
    assert calls["publish"][0]["message_text"] == "note from the slash field"
