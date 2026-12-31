"""Slice 2 (menu production spec §4.6 B1–B5): construction gates.

Repro background: PR #990 proved a View built with no running event loop
is born dead — ``__stopped is None`` and ``_dispatch_item`` returns None
for every press, silently. Slice 1 made presses answer; Slice 2 makes
the construction mistakes behind dead/stale panels fail loudly:

- B1 static gates: no View construction at import time, and no NEW sync
  function that constructs a View and calls add_view in its own body
  (persistent panels are built in async/on_ready code; the measured
  legacy sync registrars are allow-listed with async-only callers).
- B2: boot-time duplicate custom_id detection over the live persistent
  views, plus a static ratchet on literal custom_ids defined in more
  than one file (reviewed legacy inventory only).
- B3 static gate: raw discord.ui select types only inside the house
  picker module, plus the two measured allow-listed exceptions.
- B4: boot self-test result exposed via component_runtime_status.
- B5: a press on a same-app panel the ViewStore has no owner for gets
  the panel_expired wording from the Slice 1 press tracker, not the
  generic unanswered wording and never a silent timeout.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import construction_gates as gates
from stoney_verify import interaction_guard as guard
from stoney_verify import press_answer


# ---------------------------------------------------------------------------
# The hazard the gates exist for (PR #990 root cause, reproduced)
# ---------------------------------------------------------------------------


class _HazardView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Press", custom_id="dank:test:hazard")
    async def press(self, interaction, button):  # pragma: no cover - dummy
        pass


def test_born_dead_hazard_is_real():
    # Constructed with no running loop: born dead, exactly like PR #990.
    dead = _HazardView()
    assert dead._BaseView__stopped is None
    assert dead._dispatch_item(dead.children[0], SimpleNamespace(data=None)) is None

    async def build_inside_loop():
        live = _HazardView()
        assert live._BaseView__stopped is not None
        task = live._dispatch_item(live.children[0], SimpleNamespace(data=None))
        assert task is not None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(build_inside_loop())


# ---------------------------------------------------------------------------
# Static gates on synthetic trees (each gate must FIRE on a violation)
# ---------------------------------------------------------------------------

_DEFS = """
import discord


class FooView(discord.ui.View):
    pass
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _scan(tmp_path: Path, files: dict[str, str]):
    root = tmp_path / "pkg"
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "defs.py", _DEFS)
    for rel, text in files.items():
        _write(root, rel, text)
    return gates.scan_package(root)


def test_gate_flags_import_time_view_construction(tmp_path):
    scan = _scan(tmp_path, {"bad.py": "from defs import FooView\n\nview = FooView()\n"})
    assert [v.rule for v in scan.import_time_views] == ["import_time_view"]
    assert scan.ok is False


def test_gate_flags_sync_registrar_but_not_async(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "bad.py": (
                "from defs import FooView\n\n\n"
                "def register(bot):\n    bot.add_view(FooView())\n"
            ),
            "good.py": (
                "from defs import FooView\n\n\n"
                "async def register(bot):\n    bot.add_view(FooView())\n"
            ),
        },
    )
    assert [(v.file, v.name) for v in scan.sync_registrars] == [("bad.py", "register")]


def test_gate_flags_raw_selects_outside_picker_module(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "bad.py": (
                "import discord\n\n\n"
                "class MySelect(discord.ui.Select):\n    pass\n\n\n"
                "def make():\n    return discord.ui.ChannelSelect()\n"
            ),
            "ui/picker.py": (
                "import discord\n\n\n"
                "class HouseSelect(discord.ui.Select):\n    pass\n"
            ),
        },
    )
    assert {v.name for v in scan.raw_selects} == {"MySelect", "make"}
    assert all(v.file == "bad.py" for v in scan.raw_selects)


def test_gate_flags_new_multi_file_custom_id(tmp_path):
    body = (
        "import discord\n\n\n"
        "class A:\n"
        "    button = discord.ui.button(custom_id='dank:test:shared')\n"
    )
    scan = _scan(tmp_path, {"one.py": body, "two.py": body})
    assert [v.name for v in scan.multi_file_custom_ids] == ["dank:test:shared"]


def test_gate_flags_multi_file_custom_id_defined_by_attribute_assignment(tmp_path):
    # Hardening audit F6: a definition made by attribute assignment
    # (``self.select.custom_id = "..."``) was invisible to the gate,
    # which only counted keyword-argument definitions. Both plain and
    # annotated assignment must count, against keyword definitions too.
    keyword_body = (
        "import discord\n\n\n"
        "class A:\n"
        "    button = discord.ui.button(custom_id='dank:test:attr-shared')\n"
    )
    assign_body = (
        "import discord\n\n\n"
        "class B:\n"
        "    def __init__(self, select):\n"
        "        self.select = select\n"
        "        self.select.custom_id = 'dank:test:attr-shared'\n"
    )
    ann_assign_body = (
        "import discord\n\n\n"
        "def make(button):\n"
        "    button.custom_id: str = 'dank:test:attr-shared'\n"
        "    return button\n"
    )
    scan = _scan(
        tmp_path,
        {"one.py": keyword_body, "two.py": assign_body, "three.py": ann_assign_body},
    )
    assert [v.name for v in scan.multi_file_custom_ids] == ["dank:test:attr-shared"]


def test_gate_ignores_non_literal_attribute_custom_id_assignment(tmp_path):
    # Dynamic assignments are not literal definitions; the gate must not
    # invent a collision (or crash) on them.
    body = (
        "import discord\n\n\n"
        "def make(button, dynamic_id):\n"
        "    button.custom_id = dynamic_id\n"
        "    return button\n"
    )
    scan = _scan(tmp_path, {"one.py": body, "two.py": body})
    assert scan.multi_file_custom_ids == []
    assert scan.ok, [str(v) for v in scan.violations]


def test_permission_repair_target_duplicate_is_reviewed_intentional():
    # The one multi-file duplicate the attribute-assignment scan newly
    # surfaces in the real package is registered as intentional: one
    # logical Fix Access "target" slot rendered by mutually exclusive
    # views (see the inventory note in construction_gates.py).
    assert "dank_permission_repair:target" in gates.REVIEWED_MULTI_FILE_CUSTOM_IDS
    scan = gates.scan_package()
    assert scan.multi_file_custom_ids_reviewed["dank_permission_repair:target"] == [
        "permission_repair_core.py",
        "permission_repair_ui.py",
    ]
    assert all(
        v.name != "dank_permission_repair:target" for v in scan.multi_file_custom_ids
    )


def test_clean_synthetic_package_passes(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "good.py": (
                "from defs import FooView\n\n\n"
                "async def register(bot):\n    bot.add_view(FooView())\n"
            )
        },
    )
    assert scan.ok, [str(v) for v in scan.violations]


# ---------------------------------------------------------------------------
# Ratchets over the real package (measured 2026-12-26 at 487c58da)
# ---------------------------------------------------------------------------


def test_real_package_passes_all_static_gates():
    scan = gates.scan_package()
    assert scan.ok, [str(v) for v in scan.violations]
    # The allow-listed/reviewed inventories are the measured legacy set:
    # 10 sync registrars with async-only callers (the 10th is Slice 8's
    # quarantine view re-bind, called only from the async worker tick),
    # 2 raw-select exceptions (modal-internal select, disabled preview
    # placeholder), and the reviewed multi-file custom_id inventory.
    assert len(scan.sync_registrars_allowed) == len(gates.SYNC_REGISTRAR_ALLOWLIST) == 10
    assert len(scan.raw_selects_allowed) == len(gates.RAW_SELECT_ALLOWLIST) == 2
    assert set(scan.multi_file_custom_ids_reviewed) == set(
        gates.REVIEWED_MULTI_FILE_CUSTOM_IDS
    )


# ---------------------------------------------------------------------------
# B2 runtime duplicate detection + B4 boot self-test
# ---------------------------------------------------------------------------


def _child(custom_id: str, ctype: int = 2):
    return SimpleNamespace(custom_id=custom_id, type=SimpleNamespace(value=ctype))


class _ViewA:
    def __init__(self, *custom_ids: str) -> None:
        self.children = [_child(cid) for cid in custom_ids]


class _ViewB:
    def __init__(self, *custom_ids: str) -> None:
        self.children = [_child(cid) for cid in custom_ids]


def test_runtime_duplicate_detection():
    assert gates.find_custom_id_duplicates([_ViewA("a:1"), _ViewB("b:1")]) == []
    dups = gates.find_custom_id_duplicates([_ViewA("a:1"), _ViewB("a:1")])
    assert len(dups) == 1
    assert dups[0]["custom_id"] == "a:1"
    assert dups[0]["view_types"] == ["_ViewA", "_ViewB"]
    # Two instances of the SAME view class (message-scoped panels) are
    # normal and must not be reported as a collision.
    assert gates.find_custom_id_duplicates([_ViewA("a:1"), _ViewA("a:1")]) == []


def test_boot_self_test_reports_ok_and_blockers():
    bot = SimpleNamespace(persistent_views=[_ViewA("a:1"), _ViewB("b:1")])
    status = gates.boot_self_test(bot)
    assert status["ok"] is True
    assert status["persistent_view_count"] == 2
    assert status["blockers"] == []

    bad_bot = SimpleNamespace(persistent_views=[_ViewA("a:1"), _ViewB("a:1")])
    bad = gates.boot_self_test(bad_bot)
    assert bad["ok"] is False
    assert bad["blockers"] and "a:1" in bad["blockers"][0]


# ---------------------------------------------------------------------------
# B5 stale-panel wording + B4 status wiring through the component runtime
# ---------------------------------------------------------------------------


class Obj:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)


class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def defer(self, *, ephemeral: bool = True, thinking: bool = False) -> None:
        self.done = True

    async def send_message(self, **payload) -> None:
        self.done = True
        self.sent.append(payload)

    async def edit_message(self, **payload) -> None:
        self.done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **payload) -> None:
        self.sent.append(payload)


class FakeInteraction:
    def __init__(self, *, custom_id: str, ephemeral: bool = False) -> None:
        self.id = 223456789012345678
        self.guild = Obj(id=111)
        self.channel = Obj(id=222)
        self.user = Obj(id=333)
        self.message = Obj(id=444, author=Obj(id=999), flags=Obj(ephemeral=ephemeral))
        self.data = {"custom_id": custom_id, "component_type": 2}
        self.type = guard.discord.InteractionType.component
        self.application_id = 999
        self.created_at = datetime.now(timezone.utc)
        self.response = FakeResponse()
        self.followup = FakeFollowup()


class FakeBot:
    def __init__(self, *, owned_custom_id: str | None) -> None:
        self.listeners: dict[str, object] = {}
        views: dict = {}
        if owned_custom_id:
            views = {444: {(2, owned_custom_id): object()}}
        self._connection = Obj(_view_store=Obj(_views=views, _dynamic_items={}))
        self.user = Obj(id=999)
        self.application_id = 999
        self.persistent_views = [_ViewA("a:1"), _ViewB("b:1")]

    def add_listener(self, callback, name: str) -> None:
        self.listeners.setdefault(name, []).append(callback)


def _install(bot: FakeBot, monkeypatch):
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_INSTALLED", False)
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_READY_LOGGED", False)
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(guard, "_CONSTRUCTION_GATE_STATUS", {})
    monkeypatch.setattr(press_answer, "PRESS_ANSWER_GRACE_SECONDS", 0.05)
    press_answer.clear_press_answer_records()
    assert guard.install_component_interaction_runtime(bot) is True
    return bot.listeners["on_interaction"][0], bot.listeners["on_ready"][0]


def test_stale_unowned_panel_gets_panel_expired_wording(monkeypatch):
    async def run() -> None:
        bot = FakeBot(owned_custom_id=None)
        listener, _ready = _install(bot, monkeypatch)
        interaction = FakeInteraction(custom_id="dank:test:stale-panel")

        await listener(interaction)
        await asyncio.sleep(0.3)

        assert len(interaction.response.sent) == 1
        assert (
            interaction.response.sent[0]["content"]
            == press_answer.PRESS_ERROR_TABLE["panel_expired"]
        )
        records = press_answer.recent_press_answers()
        assert any(
            r.custom_id == "dank:test:stale-panel"
            and r.outcome == "fallback_sent"
            and r.detail.get("error_key") == "panel_expired"
            for r in records
        )

    asyncio.run(run())


def test_owned_silent_panel_keeps_unanswered_wording(monkeypatch):
    async def run() -> None:
        bot = FakeBot(owned_custom_id="dank:test:owned-silent")
        listener, _ready = _install(bot, monkeypatch)
        interaction = FakeInteraction(custom_id="dank:test:owned-silent")

        await listener(interaction)
        await asyncio.sleep(0.3)

        assert len(interaction.response.sent) == 1
        assert (
            interaction.response.sent[0]["content"]
            == press_answer.PRESS_ERROR_TABLE["unanswered"]
        )

    asyncio.run(run())


def test_ready_listener_runs_boot_self_test_into_status(monkeypatch):
    async def run() -> None:
        bot = FakeBot(owned_custom_id=None)
        _listener, ready = _install(bot, monkeypatch)

        await ready()

        status = guard.component_runtime_status(bot)
        gates_status = status["construction_gates"]
        assert gates_status["ok"] is True
        assert gates_status["persistent_view_count"] == 2
        assert gates_status["duplicate_custom_ids"] == []
        assert gates_status["blockers"] == []

    asyncio.run(run())
