"""Soundboard segment editor (2026-12-31).

The owner used the PR #1059 Upload modal live and said its only
edit control — a single "Trim start" number — "doesn't let a user
really edit the part of the audio clip they want." And on follow-up:
"will they be able to hear the audio first to know when to cut?"
— yes, in both directions:

* BEFORE cutting, the review offers **Listen to source**: up to
  ``SOURCE_PREVIEW_SECONDS`` (30s, stated in the panel copy) of the
  recording from the current start point, converted with the same
  encoder — find the cut by ear.
* The review stage is a real segment editor: Start/Length steppers
  (±1s, ±0.1s) plus an exact-numbers modal. Every adjustment re-cuts
  from the kept source bytes and posts a FRESH preview of the new
  segment, so the last thing heard is exactly what publishes.
* Up-front numbers live at staging level (the /dank upload
  command's trim parameter). The panel Upload modal briefly had
  Trim/Length fields; the owner made it files-only on 2027-01-01
  ("why would you have trim options before the upload?") — from
  the modal, staging starts at 0 with the default length and the
  segment is chosen in the review, by ear.

Bounds are the real ones from the pipeline: start ≥ 0, length ≥
0.1s, end ≤ probed source duration, length ≤ MAX_CLIP_SECONDS
(5.0s — the code's Discord soundboard ceiling). Crossings clamp or
refuse with the bound stated, never a silent no-op.

Press tests follow the PR #1019 pattern: REAL buttons/modals and
the REAL staging/recut functions — only Discord I/O and the
ffmpeg/ffprobe seams (``_convert_bytes`` / ``probe_duration_seconds``)
are stubbed.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from stoney_verify import soundboard_audio as audio
from stoney_verify.commands_ext import public_soundboard_studio as studio

GUILD_ID = 1514374173517152418
DURATION = 37.5


# ---------------------------------------------------------------------------
# Fakes (same shapes as the PR #1059 suite)
# ---------------------------------------------------------------------------

def _perms(*, administrator=False, create=False, manage=False):
    return SimpleNamespace(
        administrator=administrator,
        create_expressions=create,
        manage_expressions=manage,
    )


class FakeAttachment:
    def __init__(self, filename: str = "long_recording.mp3", size: int = 512) -> None:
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


def _btn(view, label: str):
    for item in view.children:
        if getattr(item, "label", None) == label:
            return item
    raise AssertionError(f"button not found: {label}")


def _notice_text(interaction) -> str:
    sent = interaction.response.sent
    if sent:
        args = sent[-1]["args"]
        return str(args[0]) if args else str(sent[-1]["kwargs"].get("content") or "")
    sent = interaction.followup.sent
    assert sent, "expected a notice"
    args = sent[-1]["args"]
    return str(args[0]) if args else str(sent[-1]["kwargs"].get("content") or "")


@pytest.fixture
def fake_convert(monkeypatch):
    """Records (source_size, start, length); each cut's bytes differ."""
    calls: list[tuple[int, float, float]] = []
    produced: list[bytes] = []

    async def _convert(source: bytes, *, start: float, length: float = audio.MAX_CLIP_SECONDS) -> bytes:
        calls.append((len(source), start, length))
        data = bytes([65 + len(produced)]) * 4096
        produced.append(data)
        return data

    monkeypatch.setattr(audio, "_convert_bytes", _convert)
    return SimpleNamespace(calls=calls, produced=produced)


@pytest.fixture
def fake_probe(monkeypatch):
    async def _probe(source: bytes):
        return DURATION

    monkeypatch.setattr(audio, "probe_duration_seconds", _probe)
    return _probe


def _staged_sound(*, start: float = 2.0, length: float = 3.0, duration=DURATION):
    return audio.PreparedSound(
        filename="long_recording.mp3", name="long recording",
        data=b"x" * 4096, source=b"s" * 512,
        start=start, length=length, source_duration=duration,
    )


def _review(*sounds):
    return studio.SoundReviewView(42, GUILD_ID, list(sounds))


def _rows(view) -> dict[int, list[str]]:
    rows: dict[int, list[str]] = {}
    for item in view.children:
        rows.setdefault(item.row, []).append(item.label)
    return rows


async def _open_editor(view) -> None:
    """Press ✂️ Edit segment: the review swaps to its editor section."""
    await _btn(view, "Edit segment").callback(_interaction())
    assert view.section == "segment"


async def _close_editor(view) -> None:
    await _btn(view, "Done").callback(_interaction())
    assert view.section == "review"


# ---------------------------------------------------------------------------
# 1. resolve_segment: the bounds themselves, in plain words
# ---------------------------------------------------------------------------

def test_resolve_segment_clamps_length_to_the_discord_ceiling() -> None:
    start, length, notes = audio.resolve_segment(0, 9.0, DURATION)
    assert (start, length) == (0.0, audio.MAX_CLIP_SECONDS)
    assert any("Discord soundboard clips cap at 5.2 seconds" in n for n in notes)


def test_resolve_segment_accepts_51_and_the_full_52() -> None:
    # Owner decision 2026-12-31: the ceiling is Discord's full 5.2s,
    # no safety margin — 5.1 and 5.2 pass through untouched, 5.3
    # clamps to 5.2 with the bound stated.
    assert audio.MAX_CLIP_SECONDS == 5.2
    assert audio.resolve_segment(0, 5.1, DURATION) == (0.0, 5.1, [])
    assert audio.resolve_segment(0, 5.2, DURATION) == (0.0, 5.2, [])
    start, length, notes = audio.resolve_segment(0, 5.3, DURATION)
    assert (start, length) == (0.0, 5.2)
    assert any("cap at 5.2 seconds" in n for n in notes)


def test_resolve_segment_clamps_end_to_the_recording_end() -> None:
    start, length, notes = audio.resolve_segment(35.0, 5.0, DURATION)
    assert (start, length) == (35.0, 2.5)
    assert any("recording ends at 37.5s" in n for n in notes)


def test_resolve_segment_refuses_hard_invalid_requests() -> None:
    with pytest.raises(audio.SoundboardInputError, match="before 0"):
        audio.resolve_segment(-1, 3.0, DURATION)
    with pytest.raises(audio.SoundboardInputError, match="at least 0.1"):
        audio.resolve_segment(0, 0.05, DURATION)
    with pytest.raises(audio.SoundboardInputError, match="past the end"):
        audio.resolve_segment(40.0, 3.0, DURATION)


# ---------------------------------------------------------------------------
# 2. Staging level (the /dank upload command's level): start +
#    length up front. The panel modal used to ask for these before
#    the member had heard anything; the owner made it files-only
#    (2027-01-01), so up-front numbers live here now — the level
#    the command's trim_start parameter feeds.
# ---------------------------------------------------------------------------

def _files_only_modal(files) -> studio._UploadModal:
    """The panel-path modal as it now is: files, nothing else."""
    modal = studio._UploadModal(browse_message=None, browse_page=0)
    modal.files._values = list(files)
    return modal

def test_staging_start_and_length_both_reach_the_converter(fake_convert, fake_probe) -> None:
    async def run() -> None:
        interaction = _interaction()
        await studio.stage_soundboard_upload(
            interaction, [FakeAttachment()], trim_start=12, length_seconds=3,
        )
        assert fake_convert.calls == [(512, 12.0, 3.0)]
        view = interaction.followup.sent[0]["kwargs"]["view"]
        sound = view.sounds[0]
        assert (sound.start, sound.length) == (12.0, 3.0)
        assert "Start 0:12.0 → End 0:15.0 (3.0s long)" in view.embed().description

    asyncio.run(run())


def test_staging_default_length_uses_the_full_ceiling(fake_convert, fake_probe) -> None:
    # What the files-only panel modal stages with: start wherever
    # the caller said (0 from the modal), length None → the full
    # Discord ceiling / end of recording.
    async def run() -> None:
        interaction = _interaction()
        await studio.stage_soundboard_upload(
            interaction, [FakeAttachment()], trim_start=12, length_seconds=None,
        )
        assert fake_convert.calls == [(512, 12.0, audio.MAX_CLIP_SECONDS)]

    asyncio.run(run())


def test_staging_bad_length_is_a_clean_refusal(fake_convert, fake_probe) -> None:
    async def run() -> None:
        for bad in (9.0, 0.0, 5.3):
            interaction = _interaction()
            await studio.stage_soundboard_upload(
                interaction, [FakeAttachment()], length_seconds=bad,
            )
            text = _notice_text(interaction)
            assert "Length must be between 0.1 and 5.2 seconds" in text
            assert "Discord soundboard clips cap at 5.2 seconds" in text
            assert not interaction.followup.sent
        assert fake_convert.calls == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Review layout + the listen → adjust → listen → publish flow copy
# ---------------------------------------------------------------------------

def test_review_layout_has_the_full_segment_editor() -> None:
    async def run() -> None:
        view = _review(_staged_sound())
        # Review section: navigation, both listen controls, edit,
        # the editor door, publish — 9 buttons, one focused section.
        rows = _rows(view)
        assert rows[0] == ["◀ Previous", "Next ▶", "Preview audio", "Listen to source", "Edit"]
        assert rows[1] == ["Edit segment", "Publish clip", "Publish all", "Cancel"]
        # Segment section: steppers, presets, exact numbers, Done.
        await _open_editor(view)
        rows = _rows(view)
        assert rows[0] == ["Start −1s", "Start −0.1s", "Start +0.1s", "Start +1s", "Exact…"]
        assert rows[1] == ["Length −1s", "Length −0.1s", "Length +0.1s", "Length +1s"]
        assert rows[2] == ["5.0s", "5.1s", "5.2s", "Done"]
        await _close_editor(view)

    asyncio.run(run())


def test_review_copy_orders_listen_adjust_listen_publish_and_states_the_cap() -> None:
    view = _review(_staged_sound())
    description = view.embed().description
    order = [
        description.index("**1. Listen**"),
        description.index("**2. Adjust**"),
        description.index("**3. Listen again**"),
        description.index("**4. Publish**"),
    ]
    assert order == sorted(order)
    assert "up to 30 seconds of the recording" in description
    assert "Start 0:02.0 → End 0:05.0 (3.0s long)" in description
    assert "Recording:** 0:37.5 long" in description


# ---------------------------------------------------------------------------
# 4. Hear it BEFORE cutting: source listen + segment preview, pre-adjustment
# ---------------------------------------------------------------------------

def test_listen_to_source_posts_playable_audio_before_any_adjustment(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        interaction = _interaction()
        await _btn(view, "Listen to source").callback(interaction)
        # The source listen converts from the current start point for
        # the stated 30s cap — and it is NOT a segment re-cut.
        assert fake_convert.calls == [(512, 2.0, audio.SOURCE_PREVIEW_SECONDS)]
        assert len(interaction.followup.sent) == 1
        payload = interaction.followup.sent[0]
        assert "file" in payload["kwargs"]
        assert "up to 30 seconds" in payload["args"][0]
        # The staged segment itself is untouched by listening.
        assert (view.current.start, view.current.length) == (2.0, 3.0)

    asyncio.run(run())


def test_listen_to_source_follows_the_start_point_after_adjustment(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        await _btn(view, "Start +1s").callback(_interaction())
        await _close_editor(view)
        interaction = _interaction()
        await _btn(view, "Listen to source").callback(interaction)
        assert fake_convert.calls[-1] == (512, 3.0, audio.SOURCE_PREVIEW_SECONDS)

    asyncio.run(run())


def test_preview_audio_posts_the_current_segment(fake_convert) -> None:
    async def run() -> None:
        sound = _staged_sound()
        view = _review(sound)
        interaction = _interaction()
        await _btn(view, "Preview audio").callback(interaction)
        payload = interaction.response.sent[0]
        assert "file" in payload["kwargs"]
        assert "Start 0:02.0 → End 0:05.0 (3.0s long)" in payload["args"][0]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Steppers re-cut, re-post the preview, and update the review message
# ---------------------------------------------------------------------------

def test_start_stepper_recuts_and_posts_a_fresh_preview(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Start +1s").callback(interaction)
        assert fake_convert.calls == [(512, 3.0, 3.0)]
        assert (view.current.start, view.current.length) == (3.0, 3.0)
        # Fresh preview of the NEW segment was posted…
        previews = [s for s in interaction.followup.sent if "file" in s["kwargs"]]
        assert len(previews) == 1
        assert "Start 0:03.0 → End 0:06.0 (3.0s long)" in previews[0]["args"][0]
        # …and the review message itself was edited to the new segment.
        edit = interaction.edit_original_response.call_args
        assert "Start 0:03.0 → End 0:06.0 (3.0s long)" in edit.kwargs["embed"].description

    asyncio.run(run())


def test_length_stepper_recuts_with_the_new_length(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Length −1s").callback(interaction)
        assert fake_convert.calls == [(512, 2.0, 2.0)]
        assert view.current.length == 2.0

    asyncio.run(run())


def test_fine_steppers_move_by_a_tenth(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        await _btn(view, "Start +0.1s").callback(_interaction())
        await _btn(view, "Length +0.1s").callback(_interaction())
        assert fake_convert.calls == [(512, 2.1, 3.0), (512, 2.1, 3.1)]
        assert (view.current.start, view.current.length) == (2.1, 3.1)

    asyncio.run(run())


def test_press_during_a_recut_is_queued_off_with_a_visible_state(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound())
        await _open_editor(view)
        view.busy = True  # a re-cut (or publish) is already in flight
        interaction = _interaction()
        await _btn(view, "Start +1s").callback(interaction)
        assert "⏳ Cutting the new preview" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Bounds at press time: stated, never silent
# ---------------------------------------------------------------------------

def test_start_cannot_step_before_zero(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=0.0, length=3.0))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Start −1s").callback(interaction)
        assert "Start is already at 0:00.0" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


def test_length_cannot_step_past_the_discord_ceiling(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=0.0, length=audio.MAX_CLIP_SECONDS))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Length +1s").callback(interaction)
        assert "Discord soundboard cap of 5.2 seconds" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


def test_length_cannot_step_past_the_end_of_the_recording(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=35.0, length=2.5))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Length +1s").callback(interaction)
        assert "already runs to the end of the recording (0:37.5)" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


def test_length_cannot_step_below_the_minimum(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=0.0, length=audio.MIN_CLIP_SECONDS))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "Length −0.1s").callback(interaction)
        assert "Length must be at least 0.1 seconds" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Exact-numbers modal: precision, clamps stated, hard bounds refused
# ---------------------------------------------------------------------------

def _segment_modal(view, *, start: str, length: str) -> studio._SegmentModal:
    modal = studio._SegmentModal(view)
    modal.start._value = start
    modal.length._value = length
    return modal


def test_exact_modal_opens_from_the_review_and_sets_both_numbers(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        opener = _interaction()
        await _btn(view, "Exact…").callback(opener)
        assert len(opener.response.modals) == 1
        modal = opener.response.modals[0]
        assert isinstance(modal, studio._SegmentModal)
        assert modal.start.default == "2" and modal.length.default == "3"

        modal.start._value = "4.5"
        modal.length._value = "2.5"
        interaction = _interaction()
        await modal.on_submit(interaction)
        assert fake_convert.calls == [(512, 4.5, 2.5)]
        assert (view.current.start, view.current.length) == (4.5, 2.5)

    asyncio.run(run())


def test_exact_modal_clamps_to_the_recording_end_and_says_so(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        modal = _segment_modal(view, start="35", length="5")
        interaction = _interaction()
        await modal.on_submit(interaction)
        assert fake_convert.calls == [(512, 35.0, 2.5)]
        previews = [s for s in interaction.followup.sent if "file" in s["kwargs"]]
        assert "The recording ends at 37.5s" in previews[0]["args"][0]

    asyncio.run(run())


def test_exact_modal_start_past_the_end_is_refused_with_the_bound(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound())
        modal = _segment_modal(view, start="40", length="3")
        interaction = _interaction()
        await modal.on_submit(interaction)
        text = _notice_text(interaction)
        assert "past the end of the recording (37.5s long)" in text
        assert fake_convert.calls == []

    asyncio.run(run())


def test_exact_modal_non_numeric_input_is_a_clean_refusal(fake_convert) -> None:
    async def run() -> None:
        view = _review(_staged_sound())
        modal = _segment_modal(view, start="soon", length="3")
        interaction = _interaction()
        await modal.on_submit(interaction)
        assert "Enter numbers for the start and length" in _notice_text(interaction)
        assert fake_convert.calls == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. Publish uses the FINAL segment — the one last previewed
# ---------------------------------------------------------------------------

def test_publish_uses_the_final_adjusted_segment_not_the_staged_one(fake_convert, fake_probe) -> None:
    async def run() -> None:
        modal = _files_only_modal([FakeAttachment()])
        stage_interaction = _interaction()
        await modal.on_submit(stage_interaction)
        view = stage_interaction.followup.sent[0]["kwargs"]["view"]
        staged_bytes = view.current.data

        await _open_editor(view)
        await _btn(view, "Start +1s").callback(_interaction())
        await _btn(view, "Start +1s").callback(_interaction())
        await _close_editor(view)
        assert view.current.start == 2.0
        final_bytes = view.current.data
        assert final_bytes != staged_bytes

        guild = stage_interaction.guild
        publish_interaction = _interaction(guild=guild)
        await _btn(view, "Publish clip").callback(publish_interaction)
        assert len(guild.created) == 1
        assert guild.created[0]["sound"] == final_bytes
        # The converter's last cut is the published segment: start 2, length 5.
        assert fake_convert.calls[-1] == (512, 2.0, audio.MAX_CLIP_SECONDS)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. One-tap length presets: 5.0s / 5.1s / 5.2s, same bound rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label,expected", [("5.0s", 5.0), ("5.1s", 5.1), ("5.2s", 5.2)])
def test_length_presets_quickset_and_recut(fake_convert, label, expected) -> None:
    async def run() -> None:
        view = _review(_staged_sound(start=2.0, length=3.0))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, label).callback(interaction)
        # Keeping the current start, the preset length re-cuts…
        assert fake_convert.calls == [(512, 2.0, expected)]
        assert (view.current.start, view.current.length) == (2.0, expected)
        # …and posts the fresh preview of the new segment.
        previews = [s for s in interaction.followup.sent if "file" in s["kwargs"]]
        assert len(previews) == 1
        assert f"({expected:.1f}s long)" in previews[0]["args"][0]

    asyncio.run(run())


def test_length_preset_clamps_to_what_remains_of_a_short_source(fake_convert) -> None:
    async def run() -> None:
        # Start 35.0 in a 37.5s recording: only 2.5s remains, so the
        # 5.2s preset follows the editor's one bound rule — clamp to
        # what remains and state the bound in the preview post.
        view = _review(_staged_sound(start=35.0, length=1.0))
        await _open_editor(view)
        interaction = _interaction()
        await _btn(view, "5.2s").callback(interaction)
        assert fake_convert.calls == [(512, 35.0, 2.5)]
        assert view.current.length == 2.5
        previews = [s for s in interaction.followup.sent if "file" in s["kwargs"]]
        assert "The recording ends at 37.5s" in previews[0]["args"][0]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 10. Real ffmpeg: the probe reads real durations; a 5.2s cut stays ≤ 5.2s
# ---------------------------------------------------------------------------

def _sine_wav(tmp_path, *, seconds: float = 9.0, codec: str = "pcm_s16le", name: str = "src.wav"):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed on this test runner")
    path = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:a", codec, str(path),
        ],
        check=True, timeout=20,
    )
    return path.read_bytes()


def test_probe_reads_real_durations_from_a_temp_file(tmp_path) -> None:
    wav = _sine_wav(tmp_path)
    mp3 = _sine_wav(tmp_path, codec="libmp3lame", name="src.mp3")
    assert asyncio.run(audio.probe_duration_seconds(wav)) == pytest.approx(9.0, abs=0.1)
    assert asyncio.run(audio.probe_duration_seconds(mp3)) == pytest.approx(9.0, abs=0.1)
    assert asyncio.run(audio.probe_duration_seconds(b"not audio")) is None


def test_real_ffmpeg_full_52_cut_does_not_run_over(tmp_path) -> None:
    source = _sine_wav(tmp_path)
    for requested in (5.0, 5.1, 5.2):
        out = asyncio.run(audio._convert_bytes(source, start=1.0, length=requested))
        duration = asyncio.run(audio.probe_duration_seconds(out))
        assert duration is not None
        # Measured exactly 5.0/5.1/5.2 on the reference toolchain;
        # the small allowance covers one MP3 frame of probe jitter.
        assert requested - 0.1 <= duration <= 5.2 + 0.05


# ---------------------------------------------------------------------------
# 11. Batches stay one clip at a time; edits touch only the current clip
# ---------------------------------------------------------------------------

def test_batch_editor_edits_only_the_clip_on_screen(fake_convert, fake_probe) -> None:
    async def run() -> None:
        files = [FakeAttachment(f"clip_{i}.mp3") for i in range(3)]
        interaction = _interaction()
        # Staged with known segments at staging level (where
        # up-front numbers live now) so the isolation assertions
        # below read exactly as before.
        await studio.stage_soundboard_upload(
            interaction, files, trim_start=1, length_seconds=3,
        )
        view = interaction.followup.sent[0]["kwargs"]["view"]
        assert len(view.sounds) == 3

        await _btn(view, "Next ▶").callback(_interaction())
        assert view.index == 1
        await _open_editor(view)
        await _btn(view, "Start +1s").callback(_interaction())
        assert (view.sounds[0].start, view.sounds[0].length) == (1.0, 3.0)
        assert (view.sounds[1].start, view.sounds[1].length) == (2.0, 3.0)
        assert (view.sounds[2].start, view.sounds[2].length) == (1.0, 3.0)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 12. The hand-off header: the review announces itself at the top,
#     the numbered flow is stated exactly once, and the segment
#     section names itself as the same review's cutter
# ---------------------------------------------------------------------------

def test_review_embed_opens_with_the_handoff_header_and_states_the_flow_once() -> None:
    view = _review(_staged_sound())
    description = view.embed().description
    assert description.startswith(
        "🎧 **Your sound review — this is where you hear and edit your clip.**"
    )
    for marker in ("**1. Listen**", "**2. Adjust**", "**3. Listen again**", "**4. Publish**"):
        assert description.count(marker) == 1, marker
    # Header + flow come before the clip details.
    assert description.index("**1. Listen**") < description.index("ready to publish")


def test_segment_section_embed_is_the_cutter_for_the_same_review() -> None:
    async def run() -> None:
        view = _review(_staged_sound())
        await _open_editor(view)
        description = view.embed().description
        assert description.startswith("✂️ **Segment cutter**")
        assert "the cutter for your sound review" in description
        # The numbered flow belongs to the review section only.
        assert "**1. Listen**" not in description
        await _close_editor(view)
        # Back in the review section, the hand-off header is restored.
        assert view.embed().description.startswith("🎧 **Your sound review")

    asyncio.run(run())
