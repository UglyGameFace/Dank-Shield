from __future__ import annotations

"""Native, phone-friendly Discord Soundboard Studio.

Soundboard bytes live only in short-lived, private review views. Discord is the
authoritative store for published sounds; no parallel sound catalog is created.
"""

import io
from typing import Any

import discord

from stoney_verify.panel_lifecycle import PRIVATE_MENU_TTL_SECONDS
from stoney_verify.ui.picker import DankPickerView, make_choice
from stoney_verify.soundboard_audio import (
    MAX_BATCH, MAX_CLIP_SECONDS, MIN_CLIP_SECONDS, SOURCE_PREVIEW_SECONDS,
    PreparedSound, SoundboardInputError, prepare_attachment,
    prepare_source_preview, recut_sound, resolve_segment,
    validate_sound_name, validate_upload,
)

_ALLOWED_MENTIONS = discord.AllowedMentions.none()


def _perms(interaction: discord.Interaction, *, bot: bool = False) -> Any:
    if not bot:
        return getattr(interaction.user, "guild_permissions", None)
    member = interaction.guild.me if interaction.guild else None
    if member is not None:
        return getattr(member, "guild_permissions", None)
    # Discord includes the bot's effective permissions in the interaction even
    # if its own Member is not yet cached after reconnecting.
    return getattr(interaction, "app_permissions", None)


def _allowed(interaction: discord.Interaction, action: str, *, bot: bool = False) -> bool:
    p = _perms(interaction, bot=bot)
    return bool(
        p and (
            getattr(p, "administrator", False)
            or getattr(p, "manage_expressions" if action == "manage" else "create_expressions", False)
        )
    )


async def _notice(interaction: discord.Interaction, message: str) -> None:
    options = dict(ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS)
    if interaction.response.is_done():
        await interaction.followup.send(message, **options)
    else:
        await interaction.response.send_message(message, **options)


async def _require(interaction: discord.Interaction, action: str) -> bool:
    if interaction.guild is None:
        await _notice(interaction, "❌ Use Soundboard Studio inside a server, not in DMs.")
        return False
    if not _allowed(interaction, action):
        permission = "Manage Expressions" if action == "manage" else "Create Expressions"
        await _notice(interaction, f"❌ Your server role needs **{permission}**.")
        return False
    if not _allowed(interaction, action, bot=True):
        permission = "Manage Expressions" if action == "manage" else "Create Expressions"
        await _notice(interaction, f"❌ Dank Shield needs **{permission}** in this server.")
        return False
    return True


class _PrivateView(discord.ui.View):
    def __init__(self, owner_id: int, guild_id: int) -> None:
        super().__init__(timeout=min(600, PRIVATE_MENU_TTL_SECONDS))
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            int(interaction.user.id) == self.owner_id
            and interaction.guild is not None
            and int(interaction.guild.id) == self.guild_id
        ):
            return True
        await _notice(interaction, "❌ This is someone else's private Soundboard Studio.")
        return False


class _ReviewEdit(discord.ui.Modal, title="Edit sound before uploading"):
    name = discord.ui.TextInput(label="Name (2–32 characters)", max_length=32)
    emoji = discord.ui.TextInput(
        label="Emoji (optional)", required=False, max_length=16, placeholder="🔊"
    )
    volume = discord.ui.TextInput(
        label="Playback volume (0–100%)", max_length=3, default="100"
    )

    def __init__(self, parent: "SoundReviewView") -> None:
        super().__init__()
        self.parent = parent
        sound = parent.current
        self.name.default = sound.name
        self.emoji.default = sound.emoji or ""
        self.volume.default = str(round(sound.volume * 100))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            name = validate_sound_name(str(self.name.value))
            percent = int(str(self.volume.value))
            if not 0 <= percent <= 100:
                raise ValueError
            emoji = str(self.emoji.value or "").strip() or None
            if emoji and len(emoji) > 16:
                raise ValueError
        except (ValueError, SoundboardInputError):
            return await _notice(interaction, "❌ Enter a 2–32 character name and volume from 0–100%.")
        if not self.parent.sounds or self.parent.busy:
            return await _notice(interaction, "This preview is no longer available.")
        current = self.parent.current
        current.name, current.volume, current.emoji = name, percent / 100, emoji
        await _notice(interaction, "✅ Updated the staged sound. It has not been published yet.")
        if self.parent.message is not None:
            try:
                await self.parent.message.edit(embed=self.parent.embed(), view=self.parent)
            except discord.HTTPException:
                pass


class _UploadModal(discord.ui.Modal, title="Upload soundboard clips"):
    """Panel-first upload intake.

    A plain button press cannot open Discord's file picker, but the
    pinned discord.py (2.7.1) ships the modal File Upload component
    (``discord.ui.FileUpload``, ComponentType 19), whose resolved
    values are real ``discord.Attachment`` objects — the exact type
    the ``/dank upload`` command path hands to
    :func:`stage_soundboard_upload`. So the Studio panel's Upload
    button opens this modal and the submit lands in the same
    trim/preview/publish pipeline, unchanged.
    """

    def __init__(
        self,
        *,
        browse_message: Any = None,
        browse_page: int = 0,
    ) -> None:
        super().__init__(timeout=300)
        self.browse_message = browse_message
        self.browse_page = int(browse_page)
        self.files = discord.ui.FileUpload(
            min_values=1, max_values=MAX_BATCH, required=True
        )
        self.add_item(discord.ui.Label(
            text=f"Clips (up to {MAX_BATCH} files)",
            description=(
                "MP3, WAV, OGG, M4A, FLAC and common video clips, "
                "up to 8 MB each."
            ),
            component=self.files,
        ))
        self.trim = discord.ui.TextInput(
            label="Trim start (seconds into each clip, 0–300)",
            required=False, default="0", max_length=3,
        )
        self.add_item(self.trim)
        self.length = discord.ui.TextInput(
            label=f"Length (seconds, blank = up to the {MAX_CLIP_SECONDS:g}s max)",
            required=False, max_length=4,
            placeholder=f"{MIN_CLIP_SECONDS}–{MAX_CLIP_SECONDS:g}",
        )
        self.add_item(self.length)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            start = float(str(self.trim.value or "0").strip() or 0)
        except ValueError:
            return await _notice(
                interaction,
                "❌ Trim start must be a number of seconds between 0 and 300.",
            )
        raw_length = str(self.length.value or "").strip()
        length: float | None = None
        if raw_length:
            try:
                length = float(raw_length)
            except ValueError:
                length = None
            if length is None or not MIN_CLIP_SECONDS <= length <= MAX_CLIP_SECONDS:
                return await _notice(
                    interaction,
                    f"❌ Length must be a number of seconds between "
                    f"{MIN_CLIP_SECONDS} and {MAX_CLIP_SECONDS:g} — Discord "
                    f"soundboard clips cap at {MAX_CLIP_SECONDS:g} seconds. "
                    "Leave it blank to use the full length.",
                )
        await stage_soundboard_upload(
            interaction,
            list(self.files.values),
            trim_start=start,
            length_seconds=length,
            browse_message=self.browse_message,
            browse_page=self.browse_page,
        )


def _fmt_time(seconds: float) -> str:
    """Seconds as ``m:ss.t`` — e.g. 65.3 -> ``1:05.3``."""
    total = max(0.0, float(seconds))
    minutes = int(total // 60)
    rest = total - minutes * 60
    return f"{minutes}:{rest:04.1f}"


def _segment_unchanged_reason(
    requested_start: float,
    requested_length: float,
    current: PreparedSound,
    new_start: float,
    new_length: float,
) -> str:
    """Plain-words bound for a segment press that changed nothing."""
    duration = current.source_duration
    if requested_start < current.start and current.start <= 0:
        return "Start is already at 0:00.0 — it can't go any earlier."
    if requested_length > current.length:
        if current.length >= MAX_CLIP_SECONDS:
            return (
                f"Length is already at the Discord soundboard cap of "
                f"{MAX_CLIP_SECONDS:g} seconds."
            )
        if duration is not None and current.start + current.length >= duration - 1e-9:
            return (
                f"The clip already runs to the end of the recording "
                f"({_fmt_time(duration)})."
            )
    if requested_length < current.length and current.length <= MIN_CLIP_SECONDS:
        return f"Length is already at the {MIN_CLIP_SECONDS} second minimum."
    return "That is already the current segment — nothing changed."


class _SegmentModal(discord.ui.Modal, title="Set exact segment"):
    start = discord.ui.TextInput(label="Start (seconds into the recording)", max_length=8)
    length = discord.ui.TextInput(label="Length (seconds)", max_length=8)

    def __init__(self, parent: "SoundReviewView") -> None:
        super().__init__()
        self.parent = parent
        sound = parent.current
        self.start.default = f"{sound.start:g}"
        self.length.default = f"{sound.length:g}"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            start = float(str(self.start.value).strip())
            length = float(str(self.length.value).strip())
        except (TypeError, ValueError):
            return await _notice(
                interaction, "❌ Enter numbers for the start and length, in seconds."
            )
        await self.parent._apply_segment(interaction, start=start, length=length)


class SoundReviewView(_PrivateView):
    """Staged-upload review, partitioned into focused sections.

    The Mobile Panel UX guardrail caps an unpartitioned view at 9
    buttons; the review surface outgrew that once the segment
    editor landed, so the view is split the house way (one section
    visible at a time, rebuilt via ``clear_items``):

    * **Review section** (9 buttons): clip navigation, both listen
      controls, name/emoji/volume edit, the door to the segment
      editor, publish, cancel.
    * **Segment section** (13 buttons): start steppers + exact
      numbers, length steppers, the 5.0/5.1/5.2s presets, Done.
    """

    def __init__(
        self,
        owner_id: int,
        guild_id: int,
        sounds: list[PreparedSound],
        *,
        browse_message: Any = None,
        browse_page: int = 0,
    ) -> None:
        super().__init__(owner_id, guild_id)
        self.sounds = sounds
        self.index = 0
        self.busy = False
        self.message: Any = None
        self.section = "review"
        # When the upload started from the Studio browse panel, this is
        # that panel's message; publishing refreshes it in place so the
        # sound list/count the member is looking at stays truthful.
        self.browse_message = browse_message
        self.browse_page = int(browse_page)
        self._rebuild()

    @property
    def current(self) -> PreparedSound:
        return self.sounds[self.index]

    # -- Section construction -------------------------------------------

    def _make_button(self, label: str, handler: Any, *, style: Any, row: int, emoji: str | None = None) -> discord.ui.Button:
        button = discord.ui.Button(label=label, style=style, row=row, emoji=emoji)

        async def _callback(interaction: discord.Interaction, _handler: Any = handler) -> None:
            await _handler(interaction)

        button.callback = _callback  # type: ignore[method-assign]
        return button

    def _rebuild(self, section: str | None = None) -> None:
        if section is not None:
            self.section = section
        self.clear_items()
        primary = discord.ButtonStyle.primary
        secondary = discord.ButtonStyle.secondary
        success = discord.ButtonStyle.success
        danger = discord.ButtonStyle.danger
        if self.section == "segment":
            self.add_item(self._make_button("Start −1s", self._start_back_coarse, style=secondary, row=0))
            self.add_item(self._make_button("Start −0.1s", self._start_back_fine, style=secondary, row=0))
            self.add_item(self._make_button("Start +0.1s", self._start_fwd_fine, style=secondary, row=0))
            self.add_item(self._make_button("Start +1s", self._start_fwd_coarse, style=secondary, row=0))
            self.add_item(self._make_button("Exact…", self._exact_segment, style=primary, row=0, emoji="✂️"))
            self.add_item(self._make_button("Length −1s", self._length_back_coarse, style=secondary, row=1))
            self.add_item(self._make_button("Length −0.1s", self._length_back_fine, style=secondary, row=1))
            self.add_item(self._make_button("Length +0.1s", self._length_fwd_fine, style=secondary, row=1))
            self.add_item(self._make_button("Length +1s", self._length_fwd_coarse, style=secondary, row=1))
            self.add_item(self._make_button("5.0s", self._preset_50, style=secondary, row=2))
            self.add_item(self._make_button("5.1s", self._preset_51, style=secondary, row=2))
            self.add_item(self._make_button("5.2s", self._preset_52, style=secondary, row=2))
            self.add_item(self._make_button("Done", self._close_segment_section, style=primary, row=2, emoji="✔️"))
            return
        self.add_item(self._make_button("◀ Previous", self._previous, style=secondary, row=0))
        self.add_item(self._make_button("Next ▶", self._next_sound, style=secondary, row=0))
        self.add_item(self._make_button("Preview audio", self._preview, style=primary, row=0, emoji="🔉"))
        self.add_item(self._make_button("Listen to source", self._listen_source, style=primary, row=0, emoji="▶️"))
        self.add_item(self._make_button("Edit", self._edit_sound, style=secondary, row=0, emoji="✏️"))
        self.add_item(self._make_button("Edit segment", self._open_segment_section, style=primary, row=1, emoji="✂️"))
        self.add_item(self._make_button("Publish clip", self._publish_one, style=success, row=1, emoji="✅"))
        self.add_item(self._make_button("Publish all", self._publish_all, style=success, row=1, emoji="📤"))
        self.add_item(self._make_button("Cancel", self._cancel, style=danger, row=1, emoji="✖️"))

    async def _open_segment_section(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        self._rebuild("segment")
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _close_segment_section(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        self._rebuild("review")
        await interaction.response.edit_message(embed=self.embed(), view=self)

    # -- Embed ------------------------------------------------------------

    def _segment_line(self) -> str:
        item = self.current
        return (
            f"Start {_fmt_time(item.start)} → End "
            f"{_fmt_time(item.start + item.length)} ({item.length:.1f}s long)"
        )

    def embed(self) -> discord.Embed:
        if not self.sounds:
            return discord.Embed(title="✅ Soundboard uploads finished", color=discord.Color.green())
        item = self.current
        if item.source_duration is not None:
            bounds = (
                f"**Recording:** {_fmt_time(item.source_duration)} long · "
                f"Discord soundboard clips cap at {MAX_CLIP_SECONDS:g} seconds\n"
            )
        else:
            bounds = (
                f"**Recording:** length unknown · Discord soundboard clips "
                f"cap at {MAX_CLIP_SECONDS:g} seconds\n"
            )
        details = (
            f"**{self.index + 1} of {len(self.sounds)}** ready to publish\n"
            f"**Name:** {discord.utils.escape_markdown(item.name)}\n"
            f"**File:** {discord.utils.escape_markdown(item.filename[:80])}\n"
            f"**Segment:** {self._segment_line()}\n"
            f"{bounds}"
            f"**MP3:** {len(item.data) // 1024} KB\n"
            f"**Emoji:** {item.emoji or 'none'} · **Volume:** {round(item.volume * 100)}%"
        )
        if self.section == "segment":
            # The cutter is one section of the same review message,
            # not a new place: say so at the top, and don't repeat
            # the review's numbered flow here.
            description = (
                "✂️ **Segment cutter** — the cutter for your sound "
                "review. Move the start or change the length here, "
                "then press **✔️ Done** to go back, listen again, "
                "and publish.\n\n"
                f"{details}"
            )
        else:
            # The header + numbered flow come FIRST, exactly once:
            # this message has to announce itself as the place where
            # hearing and editing happen (the owner asked where they
            # live). The paragraph after the clip details only adds
            # the specifics — it does not restate the flow.
            description = (
                "🎧 **Your sound review — this is where you hear "
                "and edit your clip.**\n"
                "**1. Listen** (**Preview audio** = your cut · "
                "**Listen to source** = the original) → "
                "**2. Adjust** (**✂️ Edit segment**) → "
                "**3. Listen again** → **4. Publish**\n\n"
                f"{details}\n\n"
                "**Listen to source** plays up to "
                f"{SOURCE_PREVIEW_SECONDS:g} seconds of the recording "
                "from your start point, so you can find your cut by "
                "ear. In **✂️ Edit segment**, move the start or "
                "change the length with the steppers, tap a 5.0s / "
                "5.1s / 5.2s preset for a one-tap length, or type "
                "exact numbers. Every change re-cuts the clip and "
                "posts a fresh preview of the new segment — nothing "
                "goes live until you press **Publish**."
            )
        e = discord.Embed(
            title="🔊 Review Soundboard Upload",
            description=description,
            color=discord.Color.blurple(),
        )
        e.set_footer(text="Segment too fiddly with buttons? In Edit segment, press ✂️ Exact… and type the numbers.")
        return e

    async def on_timeout(self) -> None:
        self.sounds.clear()
        self.message = None

    # -- Review section handlers -------------------------------------------

    async def _previous(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "That upload is already being processed.")
        self.index = (self.index - 1) % len(self.sounds)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _next_sound(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "That upload is already being processed.")
        self.index = (self.index + 1) % len(self.sounds)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _preview(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        await interaction.response.send_message(
            f"🔉 This is the actual clip Discord will receive — {self._segment_line()}.",
            file=discord.File(io.BytesIO(self.current.data), filename="soundboard-preview.mp3"),
            ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS,
        )

    async def _edit_sound(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        await interaction.response.send_modal(_ReviewEdit(self))

    async def _listen_source(self, interaction: discord.Interaction) -> None:
        if not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        if self.busy:
            return await _notice(
                interaction, "⏳ Cutting the new preview — one moment."
            )
        current = self.current
        self.busy = True
        await interaction.response.defer(ephemeral=True)
        try:
            data = await prepare_source_preview(current)
        except (SoundboardInputError, OSError) as exc:
            return await _notice(interaction, f"❌ {exc}")
        finally:
            self.busy = False
        await interaction.followup.send(
            f"▶ Source from {_fmt_time(current.start)} — up to "
            f"{SOURCE_PREVIEW_SECONDS:g} seconds of the recording from "
            "your start point, before the segment cut. Find your cut "
            "by ear, then adjust the segment below.",
            file=discord.File(
                io.BytesIO(data), filename="soundboard-source-preview.mp3"
            ),
            ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS,
        )

    # -- Segment editor -----------------------------------------------------
    # Start steppers + exact-numbers modal, length steppers, and the
    # one-tap length presets. Every adjustment re-cuts the preview
    # from the kept source, so the audio the member hears is the
    # segment that will publish.

    async def _apply_segment(
        self, interaction: discord.Interaction, *, start: float, length: float
    ) -> None:
        if not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        if self.busy:
            return await _notice(
                interaction, "⏳ Cutting the new preview — one moment."
            )
        current = self.current
        requested_start, requested_length = start, length
        clamp_notes: list[str] = []
        if start < 0:
            # A stepper/modal crossing zero clamps to zero with the
            # bound stated, instead of dying on a negative start.
            start = 0.0
            clamp_notes.append(
                "Start can't be before 0 seconds into the clip, so "
                "the start was set to 0:00.0."
            )
        try:
            new_start, new_length, notes = resolve_segment(
                start, length, current.source_duration
            )
        except SoundboardInputError as exc:
            return await _notice(interaction, f"❌ {exc}")
        notes = clamp_notes + notes
        if (new_start, new_length) == (current.start, current.length):
            reason = _segment_unchanged_reason(
                requested_start, requested_length, current, new_start, new_length
            )
            return await _notice(interaction, f"❌ {reason}")
        self.busy = True
        await interaction.response.defer()
        try:
            recut_notes = await recut_sound(
                current, start=new_start, length=new_length
            )
        except (SoundboardInputError, OSError) as exc:
            return await _notice(interaction, f"❌ {exc}")
        finally:
            self.busy = False
        notes = notes + [n for n in recut_notes if n not in notes]
        try:
            await interaction.edit_original_response(embed=self.embed(), view=self)
        except discord.HTTPException:
            if self.message is not None:
                try:
                    await self.message.edit(embed=self.embed(), view=self)
                except discord.HTTPException:
                    pass
        content = f"🔉 New preview — {self._segment_line()}."
        if notes:
            content += "\n" + " ".join(notes)
        await interaction.followup.send(
            content,
            file=discord.File(
                io.BytesIO(current.data), filename="soundboard-preview.mp3"
            ),
            ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS,
        )

    async def _nudge(
        self,
        interaction: discord.Interaction,
        *,
        start_delta: float = 0.0,
        length_delta: float = 0.0,
    ) -> None:
        if not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        current = self.current
        await self._apply_segment(
            interaction,
            start=current.start + start_delta,
            length=current.length + length_delta,
        )

    async def _start_back_coarse(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, start_delta=-1.0)

    async def _start_back_fine(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, start_delta=-0.1)

    async def _start_fwd_fine(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, start_delta=0.1)

    async def _start_fwd_coarse(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, start_delta=1.0)

    async def _exact_segment(self, interaction: discord.Interaction) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        await interaction.response.send_modal(_SegmentModal(self))

    async def _length_back_coarse(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, length_delta=-1.0)

    async def _length_back_fine(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, length_delta=-0.1)

    async def _length_fwd_fine(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, length_delta=0.1)

    async def _length_fwd_coarse(self, interaction: discord.Interaction) -> None:
        await self._nudge(interaction, length_delta=1.0)

    # One-tap length presets: quick-set the length, keeping the
    # current start. A preset press is an ordinary segment
    # adjustment — same resolver, same bounds (a preset longer than
    # what remains of the recording clamps to the end with the bound
    # stated), same re-cut + fresh preview.

    async def _preset_length(self, interaction: discord.Interaction, length: float) -> None:
        if not self.sounds:
            return await _notice(interaction, "The preview is no longer available.")
        await self._apply_segment(
            interaction, start=self.current.start, length=length
        )

    async def _preset_50(self, interaction: discord.Interaction) -> None:
        await self._preset_length(interaction, 5.0)

    async def _preset_51(self, interaction: discord.Interaction) -> None:
        await self._preset_length(interaction, 5.1)

    async def _preset_52(self, interaction: discord.Interaction) -> None:
        await self._preset_length(interaction, 5.2)

    # -- Publish ------------------------------------------------------------

    async def _publish(self, interaction: discord.Interaction, *, all_sounds: bool) -> None:
        if self.busy or not self.sounds:
            return await _notice(interaction, "There are no pending sounds.")
        if not await _require(interaction, "create"):
            return
        self.busy = True
        await interaction.response.defer()
        selected = list(self.sounds) if all_sounds else [self.current]
        success: list[str] = []
        failure: list[str] = []
        try:
            for item in selected:
                try:
                    await interaction.guild.create_soundboard_sound(
                        name=validate_sound_name(item.name),
                        sound=item.data,
                        volume=item.volume,
                        emoji=item.emoji,
                        reason=f"Dank Shield Soundboard Studio upload by {interaction.user.id}",
                    )
                except discord.Forbidden:
                    failure.append(f"{item.name}: Discord denied Create Expressions")
                except discord.HTTPException as exc:
                    failure.append(f"{item.name}: Discord rejected the sound ({exc.status})")
                else:
                    success.append(item.name)
                    self.sounds.remove(item)
            self.index = min(self.index, max(0, len(self.sounds) - 1))
        finally:
            self.busy = False
        if self.sounds:
            await interaction.edit_original_response(embed=self.embed(), view=self)
        else:
            self.stop()
            await interaction.edit_original_response(
                content="✅ All staged sounds have been published.",
                embed=None, view=None,
            )
        summary = f"✅ Published {len(success)} sound(s)." if success else "No sounds were published."
        if failure:
            summary += "\n❌ " + "\n❌ ".join(failure)[:1200]
        if success:
            await self._refresh_browse(interaction)
        await interaction.followup.send(summary, ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS)

    async def _refresh_browse(self, interaction: discord.Interaction) -> None:
        """Re-render the Studio browse panel this upload came from.

        Best-effort only: a failed refresh must never mask a completed
        publish. The fresh view is rebuilt from Discord's own sound
        list, so the count includes the sounds just published.
        """
        if self.browse_message is None:
            return
        try:
            sounds = await interaction.guild.fetch_soundboard_sounds()
        except discord.HTTPException:
            return
        view = SoundboardBrowseView(
            self.owner_id, self.guild_id, sounds, self.browse_page
        )
        try:
            await self.browse_message.edit(embed=view.embed(), view=view)
        except discord.HTTPException:
            pass

    async def _publish_one(self, interaction: discord.Interaction) -> None:
        await self._publish(interaction, all_sounds=False)

    async def _publish_all(self, interaction: discord.Interaction) -> None:
        await self._publish(interaction, all_sounds=True)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        if self.busy:
            return await _notice(interaction, "Publishing is already in progress.")
        self.sounds.clear()
        self.stop()
        await interaction.response.edit_message(
            content="Canceled. No remaining clips were uploaded.", embed=None, view=None
        )


def _review_handoff_pointer(staged_count: int) -> str:
    """The hand-off line that rides on top of the review message.

    Both upload paths (the Studio panel's Upload modal and
    ``/dank upload``) funnel through :func:`stage_soundboard_upload`,
    whose first interaction response is a textless defer — so the
    review followup is the first thing the member actually reads.
    Its ``content`` renders above the embed, which makes it the
    pointer: it says what just appeared and where hearing/editing
    lives, in the same instant the review lands. The owner hit the
    gap live: nothing at the Submit moment said the review had
    appeared or that Preview/Listen/Edit segment were inside it.
    """
    pointer = (
        "🎧 **Your sound review is below** — this private message is "
        "where you hear and edit your clip before anything is posted. "
        "**Preview audio** plays your cut · **Listen to source** plays "
        "the original · **✂️ Edit segment** is the cutter · "
        "**Publish** posts it."
    )
    if staged_count > 1:
        pointer += (
            f" It covers each of the {staged_count} clips in turn — "
            "use **◀ Previous** / **Next ▶** to move between them and "
            "edit each one here."
        )
    return pointer


async def stage_soundboard_upload(
    interaction: discord.Interaction,
    attachments: list[discord.Attachment],
    *,
    trim_start: float = 0,
    length_seconds: float | None = None,
    browse_message: Any = None,
    browse_page: int = 0,
) -> None:
    if not await _require(interaction, "create"):
        return
    files = [attachment for attachment in attachments if attachment is not None]
    if not files or len(files) > MAX_BATCH:
        return await _notice(interaction, "Attach 1–3 audio/video files.")
    try:
        for attachment in files:
            validate_upload(attachment)
        start = float(trim_start)
        if not 0 <= start <= 300:
            raise SoundboardInputError("Trim start must be between 0 and 300 seconds.")
        length: float | None = None
        if length_seconds is not None:
            length = float(length_seconds)
            if not MIN_CLIP_SECONDS <= length <= MAX_CLIP_SECONDS:
                raise SoundboardInputError(
                    f"Length must be between {MIN_CLIP_SECONDS} and "
                    f"{MAX_CLIP_SECONDS:g} seconds — Discord soundboard "
                    f"clips cap at {MAX_CLIP_SECONDS:g} seconds."
                )
    except (ValueError, SoundboardInputError) as exc:
        return await _notice(interaction, f"❌ {exc}")
    await interaction.response.defer(ephemeral=True, thinking=True)
    staged: list[PreparedSound] = []
    errors: list[str] = []
    for attachment in files:
        try:
            staged.append(await prepare_attachment(
                attachment, start_seconds=start, length_seconds=length,
            ))
        except (SoundboardInputError, discord.HTTPException) as exc:
            errors.append(f"{attachment.filename}: {exc}")
        except OSError:
            errors.append(f"{attachment.filename}: audio conversion unavailable")
    if not staged:
        return await interaction.followup.send(
            "❌ No clips could be prepared.\n" + "\n".join(errors)[:1500],
            ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS,
        )
    view = SoundReviewView(
        interaction.user.id, interaction.guild.id, staged,
        browse_message=browse_message, browse_page=browse_page,
    )
    content = _review_handoff_pointer(len(staged))
    if errors:
        content += "\n\n⚠️ Some files failed:\n" + "\n".join(errors)[:900]
    message = await interaction.followup.send(
        content=content,
        embed=view.embed(), view=view, ephemeral=True,
        allowed_mentions=_ALLOWED_MENTIONS, wait=True,
    )
    view.message = message


class _SoundSelect(DankPickerView):
    """House picker for inspecting one sound on the current browse page.

    Was a raw ``discord.ui.Select`` inside SoundboardBrowseView. The
    host keeps its 20-per-page subset pager, so this picker is opened
    for the current subset only (never more than Discord's 25-option
    limit) and picking fetches and shows the same sound detail view
    the raw select showed. Back/Close returns to the browse page the
    picker was opened from.
    """

    def __init__(
        self,
        sounds: list[discord.SoundboardSound],
        *,
        owner_id: int = 0,
        guild_id: int = 0,
        all_sounds: list[discord.SoundboardSound] | None = None,
        page: int = 0,
    ) -> None:
        self.sound_ids = {str(s.id) for s in sounds}
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)
        self._all_sounds = list(all_sounds) if all_sounds is not None else list(sounds)
        self._page = int(page)

        async def on_pick(interaction: discord.Interaction, value: str) -> None:
            if value not in self.sound_ids:
                return await _notice(interaction, "That sound is no longer on this page.")
            sound = await interaction.guild.fetch_soundboard_sound(int(value))
            view = SoundDetailView(interaction.user.id, interaction.guild.id, int(value))
            await interaction.response.send_message(
                embed=_detail_embed(sound), view=view, ephemeral=True,
                allowed_mentions=_ALLOWED_MENTIONS,
            )

        async def on_home(interaction: discord.Interaction) -> None:
            view = SoundboardBrowseView(self.owner_id, self.guild_id, self._all_sounds, self._page)
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    embed=view.embed(), view=view, allowed_mentions=_ALLOWED_MENTIONS,
                )
            else:
                await interaction.response.edit_message(
                    embed=view.embed(), view=view, allowed_mentions=_ALLOWED_MENTIONS,
                )

        super().__init__(
            author_id=self.owner_id,
            choices=[make_choice(s.name[:100], str(s.id)) for s in sounds],
            on_pick=on_pick,
            custom_id="dank:soundboard:browse_select:v1",
            placeholder="Choose a sound to inspect",
            title="Soundboard Studio",
            timeout=min(600, PRIVATE_MENU_TTL_SECONDS),
            on_home=on_home,
            on_cancel=on_home,
            home_label="Back",
        )


class _SoundInspectOpenButton(discord.ui.Button):
    """Swaps the browse panel for the sound picker on the same message."""

    def __init__(self) -> None:
        super().__init__(
            label="Inspect a Sound", emoji="🔎",
            style=discord.ButtonStyle.primary,
            custom_id="dank:soundboard:inspect_open:v1", row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        view = self.view
        if not isinstance(view, SoundboardBrowseView) or not await view.interaction_check(interaction):
            return
        subset = view.sounds[view.page * 20 : view.page * 20 + 20]
        picker = _SoundSelect(
            subset,
            owner_id=view.owner_id, guild_id=view.guild_id,
            all_sounds=view.sounds, page=view.page,
        )
        await interaction.response.edit_message(embed=view.embed(), view=picker)


def _detail_embed(sound: discord.SoundboardSound) -> discord.Embed:
    return discord.Embed(
        title=f"🔊 {sound.name}",
        description=(
            f"**Sound ID:** `{sound.id}`\n"
            f"**Volume:** {round(sound.volume * 100)}%\n"
            f"**Emoji:** {sound.emoji or 'none'}\n\n"
            "Manage Expressions is required to edit or remove existing sounds."
        ),
        color=discord.Color.blurple(),
    )


class SoundboardBrowseView(_PrivateView):
    def __init__(self, owner_id: int, guild_id: int, sounds: list[discord.SoundboardSound], page: int = 0) -> None:
        super().__init__(owner_id, guild_id)
        self.sounds = sorted(sounds, key=lambda item: item.name.casefold())
        self.page = max(0, min(page, max(0, (len(self.sounds) - 1) // 20)))
        subset = self.sounds[self.page * 20 : self.page * 20 + 20]
        if subset:
            # The sound select is a house picker view now; the browse
            # panel carries an opener button that swaps to it.
            self.add_item(_SoundInspectOpenButton())

    def embed(self) -> discord.Embed:
        e = discord.Embed(
            title="🔊 Soundboard Studio",
            description=(
                f"**{len(self.sounds)} sounds** on this server · page {self.page + 1}\n\n"
                "📤 **Upload:** press **Upload** below and attach up to 3 files "
                "in the pop-up — set an optional trim start and length, then "
                "press Submit. **Your private review then appears right "
                "here in this channel — that's where you hear and edit "
                "your clip before publishing.** MP3, WAV, OGG, M4A, FLAC and common video clips are "
                "supported. (`/dank upload` → **Soundboard Clip** works too.)\n\n"
                "📚 **Manage:** pick an existing sound below to rename, set its emoji/volume, "
                "or remove it. No separate file library or subscription required."
            ),
            color=discord.Color.blurple(),
        )
        return e

    @discord.ui.button(
        label="Upload", emoji="📤", style=discord.ButtonStyle.primary,
        row=0, custom_id="dank:soundboard:upload_open:v1",
    )
    async def upload(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Same gate, same words as the /dank upload command path:
        # stage_soundboard_upload re-checks _require("create") on
        # submit, and the press checks first so a member without the
        # permission never fills in a form that can only refuse them.
        if not await _require(interaction, "create"):
            return
        await interaction.response.send_modal(
            _UploadModal(
                browse_message=getattr(interaction, "message", None),
                browse_page=self.page,
            )
        )

    @discord.ui.button(label="Previous page", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = SoundboardBrowseView(self.owner_id, self.guild_id, self.sounds, self.page - 1)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    @discord.ui.button(label="Next page", style=discord.ButtonStyle.secondary, row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = SoundboardBrowseView(self.owner_id, self.guild_id, self.sounds, self.page + 1)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary, row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        try:
            sounds = await interaction.guild.fetch_soundboard_sounds()
        except discord.HTTPException:
            return await _notice(interaction, "❌ Could not refresh this server's sounds.")
        view = SoundboardBrowseView(self.owner_id, self.guild_id, sounds, self.page)
        await interaction.edit_original_response(embed=view.embed(), view=view)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, row=1)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Soundboard Studio closed.", embed=None, view=None)


class _EditExisting(discord.ui.Modal, title="Edit server sound"):
    name = discord.ui.TextInput(label="Sound name", max_length=32)
    emoji = discord.ui.TextInput(label="Emoji (optional)", required=False, max_length=16)
    volume = discord.ui.TextInput(label="Volume 0–100%", max_length=3)

    def __init__(self, guild_id: int, sound: discord.SoundboardSound) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.sound_id = sound.id
        self.name.default = sound.name
        self.emoji.default = str(sound.emoji or "")
        self.volume.default = str(round(sound.volume * 100))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild.id != self.guild_id:
            return await _notice(interaction, "❌ Incorrect server.")
        if not await _require(interaction, "manage"):
            return
        try:
            name = validate_sound_name(str(self.name.value))
            percent = int(str(self.volume.value))
            if not 0 <= percent <= 100:
                raise ValueError
        except (ValueError, SoundboardInputError):
            return await _notice(interaction, "❌ Name must be 2–32 characters; volume 0–100%.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            sound = await interaction.guild.fetch_soundboard_sound(self.sound_id)
            await sound.edit(
                name=name, volume=percent / 100,
                emoji=str(self.emoji.value or "").strip() or None,
                reason=f"Dank Shield Soundboard Studio edit by {interaction.user.id}",
            )
        except discord.HTTPException as exc:
            return await _notice(interaction, f"❌ Discord rejected that change ({exc.status}).")
        await _notice(interaction, "✅ Sound updated. Refresh Studio to see the new details.")


class SoundDetailView(_PrivateView):
    def __init__(self, owner_id: int, guild_id: int, sound_id: int) -> None:
        super().__init__(owner_id, guild_id)
        self.sound_id = sound_id

    @discord.ui.button(label="Edit Name/Emoji", emoji="✏️", style=discord.ButtonStyle.primary)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require(interaction, "manage"):
            return
        try:
            sound = await interaction.guild.fetch_soundboard_sound(self.sound_id)
        except discord.HTTPException:
            return await _notice(interaction, "❌ This sound is no longer available.")
        await interaction.response.send_modal(_EditExisting(self.guild_id, sound))

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require(interaction, "manage"):
            return
        await interaction.response.edit_message(
            content="⚠️ Delete this sound from the entire server? This cannot be undone.",
            embed=None,
            view=SoundDeleteConfirmView(self.owner_id, self.guild_id, self.sound_id),
        )


class SoundDeleteConfirmView(_PrivateView):
    def __init__(self, owner_id: int, guild_id: int, sound_id: int) -> None:
        super().__init__(owner_id, guild_id)
        self.sound_id = sound_id

    @discord.ui.button(label="Yes, delete sound", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _require(interaction, "manage"):
            return
        await interaction.response.defer()
        try:
            sound = await interaction.guild.fetch_soundboard_sound(self.sound_id)
            await sound.delete(reason=f"Dank Shield Soundboard Studio delete by {interaction.user.id}")
        except discord.HTTPException as exc:
            return await _notice(interaction, f"❌ Could not delete sound ({exc.status}).")
        self.stop()
        await interaction.edit_original_response(
            content="✅ Sound removed from this server's native Soundboard.",
            embed=None, view=None,
        )

    @discord.ui.button(label="Keep sound", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Sound kept.", embed=None, view=None)


async def open_soundboard_studio(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        return await _notice(interaction, "❌ Soundboard Studio works inside servers only.")
    if not (_allowed(interaction, "create") or _allowed(interaction, "manage")):
        return await _notice(interaction, "❌ You need Create Expressions or Manage Expressions.")
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        sounds = await interaction.guild.fetch_soundboard_sounds()
    except discord.HTTPException as exc:
        return await _notice(interaction, f"❌ Can't read server sounds ({exc.status}).")
    view = SoundboardBrowseView(interaction.user.id, interaction.guild.id, sounds)
    await interaction.followup.send(
        embed=view.embed(), view=view, ephemeral=True, allowed_mentions=_ALLOWED_MENTIONS,
    )
