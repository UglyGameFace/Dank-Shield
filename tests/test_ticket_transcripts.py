"""Ticket transcript automation (G13) — service + close-runner tests.

Owner clearance (2026-12-31): "Yes — go ahead with processing the
content in ~/workspace/dank-visibility2-20261230/repo despite this
newest flag".

The runner's contract is best-effort: it is called from the canonical
ticket close flow (``mark_ticket_closed``) AFTER a close succeeds and
must never raise or change the close result. These tests pin that
contract, the settings shape (on/off in ``ticket_transcripts_v1``,
log channel read from the existing ``transcripts_channel_id`` — one
source of truth), the in-house save under ``DANK_DATA_DIR``, and the
optional post to the configured log channel.
"""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

import stoney_verify.guild_config as guild_config_module
import stoney_verify.ticket_transcripts_service as tts
import stoney_verify.tickets_new.transcript_service as transcript_service_module


def _fake_guild(*, guild_id: int = 4242, log_channel=None):
    return SimpleNamespace(
        id=guild_id,
        name="Test Guild",
        get_channel=lambda _cid: log_channel,
        fetch_channel=AsyncMock(side_effect=Exception("not found")),
    )


def _fake_channel(guild, *, channel_id: int = 777, name: str = "ticket-0007"):
    return SimpleNamespace(id=channel_id, name=name, guild=guild)


def _fake_files():
    txt = discord.File(io.BytesIO(b"hello transcript"), filename="ticket-0007-777.txt")
    html_file = discord.File(io.BytesIO(b"<html>hi</html>"), filename="ticket-0007-777.html")
    return txt, html_file, 3


def _run(coro):
    return asyncio.run(coro)


# ---------- settings shape ----------

def test_settings_default_off_and_no_log_channel():
    settings = tts.settings_from_config({})
    assert settings.enabled is False
    assert settings.log_channel_id == 0
    assert tts.settings_from_config(None).enabled is False


def test_settings_read_enabled_and_existing_log_channel_field():
    config = {"ticket_transcripts_v1": {"enabled": True}, "transcripts_channel_id": 555}
    settings = tts.settings_from_config(config)
    assert settings.enabled is True
    # One source of truth: the log channel comes from the guild
    # config's existing transcripts_channel_id, not the v1 payload.
    assert settings.log_channel_id == 555


def test_settings_payload_holds_only_the_switch():
    payload = tts.settings_payload(tts.TranscriptSettings(enabled=True, log_channel_id=999))
    assert payload == {"enabled": True}


# ---------- in-house save ----------

def test_save_transcript_files_under_data_dir(tmp_path):
    saved = tts.save_transcript_files(
        guild_id=4242,
        txt_name="ticket-0007-777.txt",
        txt_bytes=b"hello transcript",
        html_name="ticket-0007-777.html",
        html_bytes=b"<html>hi</html>",
        data_dir=tmp_path,
    )
    folder = tmp_path / "ticket_transcripts" / "4242"
    assert Path(saved["txt_path"]) == folder / "ticket-0007-777.txt"
    assert Path(saved["html_path"]) == folder / "ticket-0007-777.html"
    assert (folder / "ticket-0007-777.txt").read_bytes() == b"hello transcript"
    assert (folder / "ticket-0007-777.html").read_bytes() == b"<html>hi</html>"


# ---------- close-time runner ----------

def _patched_runner(*, config, generate=None, log_channel=None):
    guild = _fake_guild(log_channel=log_channel)
    channel = _fake_channel(guild)
    patches = [
        patch.object(guild_config_module, "get_guild_config", new=AsyncMock(return_value=config)),
    ]
    if generate is not None:
        patches.append(patch.object(transcript_service_module, "generate_transcript_files", new=generate))
    return guild, channel, patches


def test_runner_skips_when_disabled(tmp_path):
    generate = AsyncMock(return_value=_fake_files())
    _guild, channel, patches = _patched_runner(config={}, generate=generate)
    with patches[0], patches[1]:
        result = _run(tts.run_close_transcript(channel))
    assert result["skipped"] == "disabled"
    assert result["saved"] is False
    generate.assert_not_awaited()


def test_runner_saves_and_posts_when_enabled(tmp_path):
    log_channel = SimpleNamespace(id=555, send=AsyncMock())
    config = {"ticket_transcripts_v1": {"enabled": True}, "transcripts_channel_id": 555}
    _guild, channel, patches = _patched_runner(
        config=config, generate=AsyncMock(return_value=_fake_files()), log_channel=log_channel,
    )
    with patch.dict(os.environ, {"DANK_DATA_DIR": str(tmp_path)}), \
            patches[0], patches[1], \
            patch.object(tts, "_resolve_log_channel", new=AsyncMock(return_value=log_channel)):
        result = _run(tts.run_close_transcript(channel, closed_by=SimpleNamespace(id=1), reason="done"))
    assert result["saved"] is True
    assert result["posted"] is True
    assert result["message_count"] == 3
    saved_html = Path(result["html_path"])
    assert saved_html.read_bytes() == b"<html>hi</html>"
    assert saved_html.parent == tmp_path / "ticket_transcripts" / "4242"
    log_channel.send.assert_awaited_once()
    sent_files = log_channel.send.await_args.kwargs["files"]
    assert [f.filename for f in sent_files] == ["ticket-0007-777.txt", "ticket-0007-777.html"]


def test_runner_saves_without_log_channel(tmp_path):
    config = {"ticket_transcripts_v1": {"enabled": True}}
    _guild, channel, patches = _patched_runner(config=config, generate=AsyncMock(return_value=_fake_files()))
    with patch.dict(os.environ, {"DANK_DATA_DIR": str(tmp_path)}), patches[0], patches[1]:
        result = _run(tts.run_close_transcript(channel))
    assert result["saved"] is True
    assert result["posted"] is False
    assert result["post_skipped"] == "no-log-channel"


def test_runner_never_raises_when_generate_fails(tmp_path):
    config = {"ticket_transcripts_v1": {"enabled": True}}
    _guild, channel, patches = _patched_runner(
        config=config, generate=AsyncMock(side_effect=RuntimeError("boom")),
    )
    with patches[0], patches[1]:
        result = _run(tts.run_close_transcript(channel))
    assert result["skipped"] == "generate-failed"
    assert result["saved"] is False


def test_runner_never_raises_when_config_fails():
    channel = _fake_channel(_fake_guild())
    with patch.object(guild_config_module, "get_guild_config", new=AsyncMock(side_effect=RuntimeError("db down"))):
        result = _run(tts.run_close_transcript(channel))
    assert result["skipped"] == "error"
    assert result["saved"] is False


def test_runner_post_failure_still_saves(tmp_path):
    log_channel = SimpleNamespace(id=555, send=AsyncMock(side_effect=RuntimeError("no perms")))
    config = {"ticket_transcripts_v1": {"enabled": True}, "transcripts_channel_id": 555}
    _guild, channel, patches = _patched_runner(
        config=config, generate=AsyncMock(return_value=_fake_files()), log_channel=log_channel,
    )
    with patch.dict(os.environ, {"DANK_DATA_DIR": str(tmp_path)}), \
            patches[0], patches[1], \
            patch.object(tts, "_resolve_log_channel", new=AsyncMock(return_value=log_channel)):
        result = _run(tts.run_close_transcript(channel))
    assert result["saved"] is True
    assert result["posted"] is False
    assert result["post_skipped"] == "post-failed"


# ---------- log channel resolution guard ----------

def test_resolve_log_channel_rejects_foreign_guild():
    async def run():
        guild = _fake_guild(guild_id=4242)
        foreign = object.__new__(discord.TextChannel)
        foreign.guild = SimpleNamespace(id=9999)
        guild.get_channel = lambda _cid: foreign
        assert await tts._resolve_log_channel(guild, 555) is None

        own = object.__new__(discord.TextChannel)
        own.guild = SimpleNamespace(id=4242)
        guild.get_channel = lambda _cid: own
        assert await tts._resolve_log_channel(guild, 555) is own

    _run(run())
