from __future__ import annotations

"""Bounded, private audio preparation for native Discord Soundboard sounds."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import tempfile

import discord

MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_SOUND_BYTES = 512 * 1024
MAX_CLIP_SECONDS = 5.2  # Discord's full soundboard limit (owner decision 2026-12-31: use all of it, no safety margin).
MIN_CLIP_SECONDS = 0.1
MAX_START_SECONDS = 300
MAX_BATCH = 3
# How much of the source recording the review stage's "Listen to
# source" preview plays from the current start point, so a member
# can find their cut points by ear before (and while) editing the
# segment. Stated in the review panel copy.
SOURCE_PREVIEW_SECONDS = 30.0
_CONVERSION_SLOTS = asyncio.Semaphore(2)
_ALLOWED_EXTENSIONS = {
    ".mp3", ".ogg", ".wav", ".m4a", ".aac", ".flac", ".opus",
    ".mp4", ".mov", ".webm",
}


class SoundboardInputError(ValueError):
    """Expected, actionable user upload error."""


@dataclass(eq=False)
class PreparedSound:
    filename: str
    name: str
    data: bytes
    emoji: str | None = None
    volume: float = 1.0
    # Segment-editing state: the kept source bytes plus the segment
    # (start + length, seconds) the current ``data`` was cut from, so
    # the review stage can re-cut a different part of the recording
    # without a re-upload. ``source_duration`` is None when the
    # source could not be probed.
    source: bytes = b""
    start: float = 0.0
    length: float = MAX_CLIP_SECONDS
    source_duration: float | None = None


def clean_sound_name(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[\x00-\x1f\x7f]", "", stem)
    stem = re.sub(r"\s+", " ", stem.replace("_", " ").replace("-", " ")).strip()
    return (stem or "New sound")[:32].strip() or "New sound"


def validate_sound_name(name: str) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).strip()
    if not 2 <= len(value) <= 32:
        raise SoundboardInputError("Sound names must be 2–32 characters.")
    return value


def validate_upload(attachment: discord.Attachment) -> None:
    filename = str(getattr(attachment, "filename", "") or "")
    if Path(filename).suffix.lower() not in _ALLOWED_EXTENSIONS:
        raise SoundboardInputError(
            "Use MP3, OGG, WAV, M4A, AAC, FLAC, OPUS, MP4, MOV, or WEBM."
        )
    size = int(getattr(attachment, "size", 0) or 0)
    if not 0 < size <= MAX_SOURCE_BYTES:
        raise SoundboardInputError("Each original file must be under 8 MB.")


async def probe_duration_seconds(source: bytes) -> float | None:
    """Best-effort duration (seconds) of in-memory audio/video bytes.

    The bytes are probed from a temp file, not a pipe: ffprobe
    cannot seek a pipe, and unseekable input makes it report the
    duration as N/A for the common formats. Uses ffprobe from the
    same ffmpeg install the converter uses, falling back to parsing
    ffmpeg's own ``Duration:`` line. Returns None when the duration
    cannot be determined — callers treat an unknown duration as
    "no end bound known", never as an error.
    """
    with tempfile.TemporaryDirectory(prefix="dank_probe_") as temporary:
        path = Path(temporary) / "source.bin"
        await asyncio.to_thread(path.write_bytes, source)
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            try:
                proc = await asyncio.create_subprocess_exec(
                    ffprobe, "-hide_banner", "-loglevel", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
                value = float((out or b"").decode("utf-8", "replace").strip())
                if value > 0:
                    return value
            except (asyncio.TimeoutError, ValueError, OSError):
                pass
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-i", str(path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=10)
        except (asyncio.TimeoutError, OSError):
            return None
        match = re.search(rb"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err or b"")
        if not match:
            return None
        hours, minutes, seconds = (float(part) for part in match.groups())
        total = hours * 3600 + minutes * 60 + seconds
        return total if total > 0 else None


def resolve_segment(
    start: float,
    length: float,
    source_duration: float | None = None,
) -> tuple[float, float, list[str]]:
    """Validate/clamp a requested segment against every real bound.

    Returns ``(start, length, notes)`` — notes explain, in plain
    words, each clamp that was applied. Raises
    :class:`SoundboardInputError` with the exact bound stated for
    requests no clamping can save (start before 0, length under
    0.1 seconds, start at/past the end of the recording).
    """
    try:
        start = float(start)
        length = float(length)
    except (TypeError, ValueError) as exc:
        raise SoundboardInputError(
            "Start and length must be numbers of seconds."
        ) from exc
    notes: list[str] = []
    if start < 0:
        raise SoundboardInputError("Start can't be before 0 seconds into the clip.")
    if start > MAX_START_SECONDS:
        raise SoundboardInputError(
            f"Start must be between 0 and {MAX_START_SECONDS} seconds."
        )
    if length < MIN_CLIP_SECONDS:
        raise SoundboardInputError(
            f"Length must be at least {MIN_CLIP_SECONDS} seconds."
        )
    if length > MAX_CLIP_SECONDS:
        length = MAX_CLIP_SECONDS
        notes.append(
            f"Discord soundboard clips cap at {MAX_CLIP_SECONDS:g} seconds, "
            f"so the length was set to {MAX_CLIP_SECONDS:g} seconds."
        )
    if source_duration is not None:
        duration = float(source_duration)
        if start >= duration:
            raise SoundboardInputError(
                f"Start {start:g}s is past the end of the recording "
                f"({duration:.1f}s long). Pick a start before {duration:.1f}s."
            )
        remaining = round(duration - start, 3)
        if length > remaining:
            if remaining < MIN_CLIP_SECONDS:
                raise SoundboardInputError(
                    f"Only {remaining:.1f}s is left after {start:g}s in this "
                    f"recording — too short for a clip (minimum "
                    f"{MIN_CLIP_SECONDS} seconds)."
                )
            length = remaining
            notes.append(
                f"The recording ends at {duration:.1f}s, so the length "
                f"was set to {length:.1f}s."
            )
    return round(start, 3), round(length, 3), notes


async def _convert_bytes(
    source: bytes, *, start: float, length: float = MAX_CLIP_SECONDS
) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SoundboardInputError("Audio converter unavailable on the bot host.")
    async with _CONVERSION_SLOTS:
        with tempfile.TemporaryDirectory(prefix="dank_sound_") as temporary:
            dst = Path(temporary) / "clip.mp3"
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-y", "-protocol_whitelist", "pipe",
                "-i", "pipe:0", "-ss", str(start),
                "-t", str(length), "-vn", "-sn", "-dn",
                "-threads", "1", "-ac", "1", "-ar", "32000",
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-c:a", "libmp3lame", "-b:a", "64k", "-f", "mp3",
                str(dst),
            ]
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.communicate(input=source), timeout=20)
            except asyncio.TimeoutError as exc:
                proc.kill()
                await proc.communicate()
                raise SoundboardInputError("Audio processing timed out. Try a smaller file.") from exc
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.communicate()
                raise
            if proc.returncode != 0:
                raise SoundboardInputError(
                    "This file has no usable audio at the chosen trim point."
                )
            output = await asyncio.to_thread(dst.read_bytes) if dst.exists() else b""
            if not 100 < len(output) <= MAX_SOUND_BYTES:
                raise SoundboardInputError(
                    "The sound is empty or exceeds Discord's 512 KB limit."
                )
            return output


async def prepare_attachment(
    attachment: discord.Attachment,
    *,
    start_seconds: float = 0,
    length_seconds: float | None = None,
) -> PreparedSound:
    validate_upload(attachment)
    try:
        start = float(start_seconds)
    except (ValueError, TypeError) as exc:
        raise SoundboardInputError("Trim start must be a number of seconds.") from exc
    if not 0 <= start <= MAX_START_SECONDS:
        raise SoundboardInputError("Trim start must be between 0 and 300 seconds.")
    if length_seconds is not None:
        try:
            requested_length = float(length_seconds)
        except (ValueError, TypeError) as exc:
            raise SoundboardInputError("Length must be a number of seconds.") from exc
        if not MIN_CLIP_SECONDS <= requested_length <= MAX_CLIP_SECONDS:
            raise SoundboardInputError(
                f"Length must be between {MIN_CLIP_SECONDS} and "
                f"{MAX_CLIP_SECONDS:g} seconds — Discord soundboard clips "
                f"cap at {MAX_CLIP_SECONDS:g} seconds."
            )
    else:
        requested_length = MAX_CLIP_SECONDS
    try:
        data = await asyncio.wait_for(attachment.read(), timeout=30)
    except asyncio.TimeoutError as exc:
        raise SoundboardInputError("File download timed out. Try a smaller clip.") from exc
    if not 0 < len(data) <= MAX_SOURCE_BYTES:
        raise SoundboardInputError("File download exceeded the 8 MB input limit.")
    duration = await probe_duration_seconds(data)
    start, length, _notes = resolve_segment(start, requested_length, duration)
    encoded = await _convert_bytes(data, start=start, length=length)
    name = validate_sound_name(clean_sound_name(attachment.filename))
    return PreparedSound(
        filename=attachment.filename, name=name, data=encoded,
        source=data, start=start, length=length, source_duration=duration,
    )


async def prepare_source_preview(sound: PreparedSound) -> bytes:
    """Convert up to ``SOURCE_PREVIEW_SECONDS`` of the kept source,
    starting at the sound's current start point, for by-ear cutting.

    This is a listening aid only — it is never published. It reuses
    the publishing converter (same encoding), just with a longer
    window than the soundboard segment itself.
    """
    if not sound.source:
        raise SoundboardInputError(
            "This staged clip can't play its source — the source audio "
            "wasn't kept. Upload it again to listen before cutting."
        )
    return await _convert_bytes(
        sound.source, start=sound.start, length=SOURCE_PREVIEW_SECONDS
    )


async def recut_sound(
    sound: PreparedSound, *, start: float, length: float
) -> list[str]:
    """Re-cut a staged sound to a new segment from its kept source.

    Returns the plain-words clamp notes from :func:`resolve_segment`.
    The published bytes are whatever this leaves in ``sound.data`` —
    publish and preview both read that field, so the segment last
    previewed is the segment that publishes.
    """
    if not sound.source:
        raise SoundboardInputError(
            "This staged clip can't be re-cut — its source audio wasn't "
            "kept. Upload it again to edit the segment."
        )
    new_start, new_length, notes = resolve_segment(
        start, length, sound.source_duration
    )
    encoded = await _convert_bytes(
        sound.source, start=new_start, length=new_length
    )
    sound.data = encoded
    sound.start = new_start
    sound.length = new_length
    return notes
