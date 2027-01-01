"""Soundboard Studio Upload button (2026-12-31).

The owner opened Soundboard Studio and asked why the panel offered
no upload button — uploading was pushed out to the separate
``/dank upload`` command ("why didn't the panel offer an upload
button instead of making the user do an extra step").

Platform fact: a plain button press cannot open Discord's file
picker. But the pinned discord.py (2.7.1, requirements.txt) ships
the modal File Upload component (``discord.ui.FileUpload``,
ComponentType 19), and its resolved values are real
``discord.Attachment`` objects — the exact type the command path
hands to ``stage_soundboard_upload``. So the panel's Upload button
opens a modal whose submit lands in the EXISTING
trim/preview/publish pipeline, unchanged.

The modal is FILES-ONLY (owner order, 2027-01-01): it briefly
carried Trim start / Length fields, but the owner killed them —
"why would you have trim options before the upload? how would
they know what parts to keep?" Staging from the modal starts at
0 with the default length; every cut decision happens in the
review, after listening. Up-front trim survives only on the
``/dank upload`` command, the deliberate expert path.

Press tests follow the PR #1019 pattern: REAL buttons, REAL modal,
REAL staging function — only Discord I/O (responses, followups,
guild sound endpoints) and the ffmpeg conversion are stubbed.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from stoney_verify import soundboard_audio as audio
from stoney_verify.commands_ext import public_soundboard_studio as studio

GUILD_ID = 1514374173517152418


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _perms(*, administrator=False, create=False, manage=False):
    return SimpleNamespace(
        administrator=administrator,
        create_expressions=create,
        manage_expressions=manage,
    )


class FakeAttachment:
    def __init__(self, filename: str = "funny_clip.mp3", size: int = 512) -> None:
        self.filename = filename
        self.size = size
        self.reads = 0

    async def read(self) -> bytes:
        self.reads += 1
        return b"a" * self.size


class FakeMessage:
    def __init__(self) -> None:
        self.edits: list[dict] = []

    async def edit(self, **payload):
        self.edits.append(payload)
        return self


class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.modals: list = []
        self.defers: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, *args, **kwargs) -> None:
        self.done = True
        self.sent.append({"args": args, "kwargs": kwargs})

    async def edit_message(self, **kwargs) -> None:
        self.done = True
        self.edits.append(kwargs)

    async def defer(self, **kwargs) -> None:
        self.done = True
        self.defers.append(kwargs)

    async def send_modal(self, modal) -> None:
        self.done = True
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.message = FakeMessage()

    async def send(self, *args, **kwargs):
        self.sent.append({"args": args, "kwargs": kwargs})
        return self.message


class FakeGuild:
    def __init__(self, *, bot_perms=None, sounds=()) -> None:
        self.id = GUILD_ID
        self.me = SimpleNamespace(guild_permissions=bot_perms or _perms(create=True, manage=True))
        self._sounds = list(sounds)
        self.created: list[dict] = []

    async def fetch_soundboard_sounds(self):
        return list(self._sounds)

    async def create_soundboard_sound(self, **kwargs):
        self.created.append(kwargs)
        self._sounds.append(SimpleNamespace(id=9000 + len(self._sounds), name=kwargs["name"]))
        return self._sounds[-1]


def _interaction(*, user_perms=None, guild=None, message=None) -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(id=42, guild_permissions=user_perms or _perms(create=True)),
        guild=guild or FakeGuild(),
        response=FakeResponse(),
        followup=FakeFollowup(),
        message=message,
        edit_original_response=AsyncMock(),
    )


def _fake_sounds(count: int):
    return [SimpleNamespace(id=100 + i, name=f"sound {i:02d}") for i in range(count)]


def _button(view, custom_id: str):
    for item in view.children:
        if str(getattr(item, "custom_id", "") or "") == custom_id:
            return item
    raise AssertionError(f"button not found: {custom_id}")


def _notice_text(interaction) -> str:
    sent = interaction.response.sent
    assert sent, "expected an ephemeral notice"
    args = sent[-1]["args"]
    return str(args[0]) if args else str(sent[-1]["kwargs"].get("content") or "")


@pytest.fixture
def fake_convert(monkeypatch):
    calls: list[tuple[int, float]] = []

    async def _convert(source: bytes, *, start: float, length: float = audio.MAX_CLIP_SECONDS) -> bytes:
        calls.append((len(source), start))
        return b"x" * 4096

    monkeypatch.setattr(audio, "_convert_bytes", _convert)
    return calls


# ---------------------------------------------------------------------------
# 1. The button is on the panel, first-class, and the copy teaches it
# ---------------------------------------------------------------------------

def test_browse_panel_has_first_class_upload_button() -> None:
    view = studio.SoundboardBrowseView(42, GUILD_ID, _fake_sounds(21))
    upload = _button(view, "dank:soundboard:upload_open:v1")
    assert upload.label == "Upload"
    assert upload.row == 0
    # Upload sits before Inspect on row 0.
    row0 = [c for c in view.children if getattr(c, "row", None) == 0]
    assert row0[0] is upload
    description = view.embed().description
    assert "press **Upload** below" in description
    assert "`/dank upload` → **Soundboard Clip** works too" in description


def test_browse_panel_with_no_sounds_still_offers_upload() -> None:
    view = studio.SoundboardBrowseView(42, GUILD_ID, [])
    _button(view, "dank:soundboard:upload_open:v1")


# ---------------------------------------------------------------------------
# 2. Real press chain: panel -> Upload press -> modal
# ---------------------------------------------------------------------------

def test_press_upload_opens_files_only_modal() -> None:
    async def run() -> None:
        panel_message = FakeMessage()
        view = studio.SoundboardBrowseView(42, GUILD_ID, _fake_sounds(3))
        interaction = _interaction(message=panel_message)
        await _button(view, "dank:soundboard:upload_open:v1").callback(interaction)
        assert len(interaction.response.modals) == 1
        modal = interaction.response.modals[0]
        assert isinstance(modal, studio._UploadModal)
        # The modal remembers which panel message to refresh after publish.
        assert modal.browse_message is panel_message
        # Files ONLY (owner order, 2027-01-01): the modal used to ask
        # for Trim start and Length before the member had heard a
        # second of audio — "how would they know what parts to
        # keep?" The pop-up now just chooses the clips; every cut
        # decision lives in the review, after listening.
        assert modal.title == "Choose your clips"
        assert not hasattr(modal, "trim")
        assert not hasattr(modal, "length")
        payload = modal.to_dict()
        component_types = [
            comp.get("component", {}).get("type") for comp in payload["components"]
        ]
        assert component_types == [19]  # the file upload, and nothing else
        file_component = next(
            comp["component"] for comp in payload["components"]
            if comp.get("component", {}).get("type") == 19
        )
        assert file_component["max_values"] == audio.MAX_BATCH == 3
        assert file_component["min_values"] == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Permission parity with the /dank upload command path
# ---------------------------------------------------------------------------

def test_press_upload_refusal_matches_command_path_words() -> None:
    async def run() -> None:
        # Member lacks Create Expressions (bot has it).
        view = studio.SoundboardBrowseView(42, GUILD_ID, _fake_sounds(1))
        press = _interaction(user_perms=_perms(create=False))
        await _button(view, "dank:soundboard:upload_open:v1").callback(press)
        assert not press.response.modals
        button_words = _notice_text(press)

        command = _interaction(user_perms=_perms(create=False))
        await studio.stage_soundboard_upload(command, [FakeAttachment()])
        command_words = _notice_text(command)
        assert button_words == command_words == "❌ Your server role needs **Create Expressions**."

        # Bot lacks Create Expressions (member has it).
        guild = FakeGuild(bot_perms=_perms(create=False, manage=True))
        press2 = _interaction(guild=guild)
        await _button(view, "dank:soundboard:upload_open:v1").callback(press2)
        assert not press2.response.modals
        assert _notice_text(press2) == "❌ Dank Shield needs **Create Expressions** in this server."

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Modal submit lands in the existing pipeline, unchanged
# ---------------------------------------------------------------------------

def _modal_with(files, *, browse_message=None) -> studio._UploadModal:
    modal = studio._UploadModal(browse_message=browse_message, browse_page=0)
    modal.files._values = list(files)
    return modal


def test_modal_submit_valid_mp3_stages_review(fake_convert) -> None:
    async def run() -> None:
        browse_message = FakeMessage()
        modal = _modal_with([FakeAttachment("funny_clip.mp3")], browse_message=browse_message)
        interaction = _interaction()
        await modal.on_submit(interaction)
        assert interaction.response.defers, "staging must defer before converting"
        assert len(interaction.followup.sent) == 1
        payload = interaction.followup.sent[0]["kwargs"]
        view = payload["view"]
        assert isinstance(view, studio.SoundReviewView)
        assert len(view.sounds) == 1
        assert view.sounds[0].name == "funny clip"
        assert view.browse_message is browse_message
        assert fake_convert == [(512, 0.0)]

    asyncio.run(run())


def test_staging_trim_start_reaches_the_pipeline(fake_convert) -> None:
    # Trim start up front now belongs to the /dank upload command
    # (the deliberate expert path) — it reaches the pipeline through
    # stage_soundboard_upload, the function the command calls.
    async def run() -> None:
        interaction = _interaction()
        await studio.stage_soundboard_upload(
            interaction, [FakeAttachment("phone_recording.m4a")], trim_start=12,
        )
        assert fake_convert == [(512, 12.0)]

    asyncio.run(run())


def test_modal_submit_three_files_all_stage(fake_convert) -> None:
    async def run() -> None:
        files = [FakeAttachment(f"clip_{i}.wav") for i in range(3)]
        modal = _modal_with(files)
        interaction = _interaction()
        await modal.on_submit(interaction)
        view = interaction.followup.sent[0]["kwargs"]["view"]
        assert len(view.sounds) == 3

    asyncio.run(run())


def test_modal_submit_invalid_type_matches_command_refusal(fake_convert) -> None:
    async def run() -> None:
        modal = _modal_with([FakeAttachment("notes.txt")])
        via_modal = _interaction()
        await modal.on_submit(via_modal)
        modal_words = _notice_text(via_modal)

        via_command = _interaction()
        await studio.stage_soundboard_upload(via_command, [FakeAttachment("notes.txt")])
        command_words = _notice_text(via_command)

        expected = "❌ Use MP3, OGG, WAV, M4A, AAC, FLAC, OPUS, MP4, MOV, or WEBM."
        assert modal_words == command_words == expected
        assert not via_modal.followup.sent

    asyncio.run(run())


def test_modal_submit_stages_from_the_start_with_default_length(fake_convert) -> None:
    # The files-only modal has no trim to type wrong: submit stages
    # from second 0 with the default length behaviour, and the cut
    # is chosen later, in the review, by ear.
    async def run() -> None:
        modal = _modal_with([FakeAttachment("phone_recording.m4a")])
        interaction = _interaction()
        await modal.on_submit(interaction)
        assert fake_convert == [(512, 0.0)]
        view = interaction.followup.sent[0]["kwargs"]["view"]
        assert view.sounds[0].start == 0.0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Publishing from a panel-started upload refreshes the panel
# ---------------------------------------------------------------------------

def test_publish_refreshes_the_browse_panel_with_the_new_count() -> None:
    async def run() -> None:
        guild = FakeGuild(sounds=_fake_sounds(21))
        browse_message = FakeMessage()
        staged = audio.PreparedSound("fresh.mp3", "fresh", b"x" * 4096)
        view = studio.SoundReviewView(
            42, GUILD_ID, [staged],
            browse_message=browse_message, browse_page=0,
        )
        interaction = _interaction(guild=guild)
        await view._publish(interaction, all_sounds=True)
        assert len(guild.created) == 1
        assert browse_message.edits, "browse panel was not refreshed after publish"
        refreshed = browse_message.edits[-1]
        assert isinstance(refreshed["view"], studio.SoundboardBrowseView)
        assert "**22 sounds**" in refreshed["embed"].description

    asyncio.run(run())


def test_command_path_review_view_has_no_browse_panel_to_refresh() -> None:
    async def run() -> None:
        guild = FakeGuild(sounds=_fake_sounds(2))
        staged = audio.PreparedSound("fresh.mp3", "fresh", b"x" * 4096)
        view = studio.SoundReviewView(42, GUILD_ID, [staged])
        assert view.browse_message is None
        interaction = _interaction(guild=guild)
        await view._publish(interaction, all_sounds=True)
        assert len(guild.created) == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. The hand-off: Submit must SAY the review appeared, and where
#    hearing/editing lives (owner: "at what point and where does the
#    user actually hear and edit the audio?")
#
#    Both upload paths funnel through stage_soundboard_upload, whose
#    first response is a textless defer — so the review followup is
#    the first readable surface, and its content (rendered above the
#    embed) carries the pointer on both paths.
# ---------------------------------------------------------------------------

def _review_followup_kwargs(interaction) -> dict:
    assert len(interaction.followup.sent) == 1
    return interaction.followup.sent[0]["kwargs"]


def test_modal_submit_answer_names_the_review_and_where_editing_lives(fake_convert) -> None:
    async def run() -> None:
        modal = _modal_with([FakeAttachment("funny_clip.mp3")])
        interaction = _interaction()
        await modal.on_submit(interaction)
        content = _review_followup_kwargs(interaction)["content"]
        assert "Your sound review is below" in content
        for label in ("Preview audio", "Listen to source", "Edit segment", "Publish"):
            assert label in content
        # One clip staged: no batch language.
        assert "Previous" not in content

    asyncio.run(run())


def test_modal_submit_batch_pointer_covers_each_clip_in_turn(fake_convert) -> None:
    async def run() -> None:
        files = [FakeAttachment(f"clip_{i}.wav") for i in range(3)]
        modal = _modal_with(files)
        interaction = _interaction()
        await modal.on_submit(interaction)
        content = _review_followup_kwargs(interaction)["content"]
        assert "each of the 3 clips in turn" in content
        assert "Previous" in content and "Next" in content

    asyncio.run(run())


def test_command_path_post_staging_answer_carries_the_same_pointer(fake_convert) -> None:
    async def run() -> None:
        # /dank upload → Soundboard Clip calls stage_soundboard_upload
        # directly; its post-staging answer is the same review message.
        interaction = _interaction()
        await studio.stage_soundboard_upload(
            interaction, [FakeAttachment("voice_note.ogg")], trim_start=0,
        )
        content = _review_followup_kwargs(interaction)["content"]
        assert "Your sound review is below" in content
        for label in ("Preview audio", "Listen to source", "Edit segment", "Publish"):
            assert label in content

    asyncio.run(run())


def test_browse_copy_says_the_private_review_appears_in_this_channel() -> None:
    view = studio.SoundboardBrowseView(42, GUILD_ID, _fake_sounds(3))
    description = view.embed().description
    assert "Your private review then appears right here in this channel" in description
    assert "where you hear and edit" in description


# ---------------------------------------------------------------------------
# Modal Label limits (incident 2027-01-01 06:04 UTC): Discord caps a modal
# Label description AND label text at 100 characters each and rejects the
# whole modal with 400 (50035) past it. discord.py does NOT validate this
# client-side, so the files-only modal shipped with a 134-char description
# and every Upload press died in send_modal — the interaction was never
# acknowledged and the guard posted its "no answer came back" fallback.
# These tests pin the serialized payload (what Discord actually receives)
# for every modal in the soundboard flow.
# ---------------------------------------------------------------------------

_DISCORD_MODAL_LABEL_LIMIT = 100


def _label_strings(node):
    """Every (kind, text) pair Discord's modal limit applies to."""
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("label", "description") and isinstance(value, str):
                found.append((key, value))
            else:
                found.extend(_label_strings(value))
    elif isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_label_strings(item))
    return found


def _assert_modal_within_limits(modal) -> None:
    pairs = _label_strings(modal.to_components())
    assert pairs, "modal serialized with no label/description strings at all"
    for kind, text in pairs:
        assert len(text) <= _DISCORD_MODAL_LABEL_LIMIT, (
            f"modal {kind} is {len(text)} chars (Discord limit "
            f"{_DISCORD_MODAL_LABEL_LIMIT}): {text!r}"
        )


def test_upload_modal_serialized_label_within_discord_limit() -> None:
    modal = studio._UploadModal()
    _assert_modal_within_limits(modal)
    descriptions = [
        text for kind, text in _label_strings(modal.to_components())
        if kind == "description"
    ]
    assert descriptions, "the upload Label lost its description entirely"
    # Both facts survive the shortening: formats/size + trim-in-review.
    assert "8 MB" in descriptions[0]
    assert "trim" in descriptions[0] and "review" in descriptions[0]


def test_sibling_soundboard_modals_serialized_labels_within_limit() -> None:
    fake_sound = SimpleNamespace(id=1, name="Airhorn", emoji=None, volume=1.0)
    _assert_modal_within_limits(studio._EditExisting(42, fake_sound))
    # _ReviewEdit / _SegmentModal need a live review parent to build;
    # pin their declared TextInput labels directly.
    for modal_cls in (studio._ReviewEdit, studio._SegmentModal):
        for item in modal_cls.__dict__.values():
            label = getattr(item, "label", None)
            if isinstance(label, str):
                assert len(label) <= _DISCORD_MODAL_LABEL_LIMIT, (
                    f"{modal_cls.__name__} label is {len(label)} chars: {label!r}"
                )
