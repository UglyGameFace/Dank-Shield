"""Dispatch regression tests for persistent views registered at import time.

discord.py's BaseView only creates its stopped-future when a loop is
running at construction; ViewStore.add_view never creates it for a
timeout=None view, and _dispatch_item silently returns None when it is
missing — every press on such a panel times out (the 2026-11-23 share-hub
panel defect, fixed for SingleDoorPanelView in PR #917). Any persistent
view whose production registration is sync (import time) must therefore
be constructed inside an on_ready listener instead. Each test below
registers the production way, fires the ready path inside a loop, and
asserts the registered view actually dispatches. Each fails on the old
sync-construction code: the view was added immediately with
``__stopped is None`` and _dispatch_item returned None.
"""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import discord
from discord.ui.view import ViewStore

from stoney_verify import toke_live_ui as live
from stoney_verify import toke_sessions
from stoney_verify.commands_ext import public_cheers_owner as cheers
from stoney_verify.commands_ext import public_members_group as members
from stoney_verify.commands_ext import public_voice_safety as voice_safety


class FakeReadyBot:
    """Bot double whose add_view feeds a real discord.py ViewStore."""

    def __init__(self) -> None:
        self.store = ViewStore(SimpleNamespace())
        self.views: list = []
        self.listeners: dict[str, list] = {}

    def add_view(self, view, message_id=None) -> None:
        self.views.append(view)
        self.store.add_view(view, message_id=message_id)

    def add_listener(self, coro_fn, name: str) -> None:
        self.listeners.setdefault(name, []).append(coro_fn)

    async def wait_until_ready(self) -> None:
        return None

    def is_closed(self) -> bool:
        return False


async def _fire_ready(bot: FakeReadyBot) -> None:
    for listener in list(bot.listeners.get("on_ready", [])):
        await listener()


def _assert_dispatches(bot: FakeReadyBot, view, custom_id: str):
    """The registered view must have a live stopped-future and dispatch."""
    stopped = view._BaseView__stopped
    assert stopped is not None
    assert not stopped.done()
    key = (discord.ComponentType.button.value, custom_id)
    item = bot.store._views[None][key]
    task = view._dispatch_item(item, SimpleNamespace(data=None))
    assert task is not None
    return task


async def _cancel(task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def test_cheers_call_view_dispatches_after_ready(monkeypatch) -> None:
    monkeypatch.setattr(cheers, "_registered", False)
    fresh_group = discord.app_commands.Group(
        name="dank", description="test root group"
    )
    monkeypatch.setattr(cheers, "dank_group", fresh_group)
    bot = FakeReadyBot()
    cheers.register_public_cheers_owner_commands(bot, None)
    # Sync registration must not construct the view — only attach the
    # one-shot on_ready listener.
    assert bot.views == []
    assert len(bot.listeners.get("on_ready", [])) == 1

    async def main() -> None:
        await _fire_ready(bot)
        await _fire_ready(bot)  # reconnect refire: still exactly one view
        assert len(bot.views) == 1
        view = bot.views[0]
        assert isinstance(view, cheers.CheersCallView)
        task = _assert_dispatches(bot, view, "dank_shield:cheers:call_crew:v1")
        await _cancel(task)

    asyncio.run(main())


def test_voice_safety_consent_view_dispatches_after_ready(monkeypatch) -> None:
    monkeypatch.setattr(voice_safety, "_REGISTERED", False)

    async def _no_restore(_bot) -> None:
        return None

    monkeypatch.setattr(
        voice_safety, "_restore_voice_safety_when_ready", _no_restore
    )
    bot = FakeReadyBot()
    voice_safety.register_voice_safety_consent(bot)
    assert bot.views == []
    assert len(bot.listeners.get("on_ready", [])) == 1

    async def main() -> None:
        await _fire_ready(bot)
        await _fire_ready(bot)  # reconnect refire: still exactly one view
        assert len(bot.views) == 1
        view = bot.views[0]
        assert isinstance(view, voice_safety.VoiceSafetyConsentView)
        task = _assert_dispatches(
            bot, view, "dank:voice_safety:consent_off:v1"
        )
        await _cancel(task)

    asyncio.run(main())


def test_member_notice_dm_view_dispatches_after_ready(monkeypatch) -> None:
    monkeypatch.setattr(members, "_NOTICE_DM_VIEW_REGISTERED", False)
    monkeypatch.setattr(members, "_NOTICE_WORKER_LISTENER_ATTACHED", False)

    async def _no_process(_bot, **_kwargs) -> None:
        return None

    monkeypatch.setattr(members, "_process_due_member_notices", _no_process)
    bot = FakeReadyBot()
    members._start_member_notice_worker(bot)
    # The sync start must NOT register the view (that was the defect: it
    # built an undispatchable view and set the flag, defeating the
    # on_ready re-registration).
    assert bot.views == []
    assert members._NOTICE_DM_VIEW_REGISTERED is False
    assert len(bot.listeners.get("on_ready", [])) == 1

    async def main() -> None:
        await _fire_ready(bot)
        await _fire_ready(bot)  # reconnect refire: still exactly one view
        assert members._NOTICE_DM_VIEW_REGISTERED is True
        assert len(bot.views) == 1
        view = bot.views[0]
        assert isinstance(view, members.MemberActivityNoticeDMView)
        task = _assert_dispatches(
            bot, view, "dank_member_notice_still_active"
        )
        await _cancel(task)

    asyncio.run(main())


def test_toke_catchall_view_dispatches_after_ready(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        toke_sessions, "SESSIONS_FILE", tmp_path / "toke_sessions.json"
    )
    live._STARTED_BOTS.clear()
    live._REGISTERED.clear()
    monkeypatch.setattr(live, "_LOOP_TASK", None)
    bot = FakeReadyBot()
    live.register_toke_runtime(bot)
    live.register_toke_runtime(bot)
    # Sync registration must not construct the catch-all view.
    assert bot.views == []
    assert len(bot.listeners.get("on_ready", [])) == 1

    async def main() -> None:
        await _fire_ready(bot)
        await _fire_ready(bot)  # reconnect refire: still exactly one view
        assert len(bot.views) == 1
        view = bot.views[0]
        assert isinstance(view, live.TokeCheersView)
        assert view.starter_id == 0
        task = _assert_dispatches(bot, view, "dank:toke:v2:cheers")
        await _cancel(task)
        loop_task = live._LOOP_TASK
        if loop_task is not None:
            await _cancel(loop_task)
            live._LOOP_TASK = None

    asyncio.run(main())
