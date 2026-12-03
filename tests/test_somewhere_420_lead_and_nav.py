from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import somewhere_420_runtime as runtime
from stoney_verify import somewhere_420_schedules as schedules
from stoney_verify.commands_ext import public_somewhere_420_settings as settings
from stoney_verify.commands_ext import public_toke


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ---------------------------------------------------------------- lead math

def test_next_daily_fire_lead_crosses_dst_boundaries() -> None:
    # Fall back 2026: Nov 1 is EST (UTC-5), so 4:20 PM is 21:20 UTC.
    assert schedules.next_daily_fire(
        "America/New_York", now=utc("2026-10-31T22:00:00Z"), reminder_minutes=15,
    ) == utc("2026-11-01T21:05:00Z")
    # Spring forward 2026: Mar 8 is EDT (UTC-4), so 4:20 PM is 20:20 UTC.
    assert schedules.next_daily_fire(
        "America/New_York", now=utc("2026-03-07T22:00:00Z"), reminder_minutes=10,
    ) == utc("2026-03-08T20:10:00Z")
    # A lead already past for today rolls to tomorrow, still lead-adjusted.
    assert schedules.next_daily_fire(
        "UTC", now=utc("2026-07-01T16:10:00Z"), reminder_minutes=15,
    ) == utc("2026-07-02T16:05:00Z")


# ------------------------------------------------------- save/preserve lead

class _FakeTable:
    def __init__(self, rows: dict, payloads: list):
        self._rows = rows
        self._payloads = payloads
        self._mode = ""
        self._filter: tuple[str, object] | None = None
        self._payload: dict | None = None

    def upsert(self, payload, on_conflict):
        self._mode = "upsert"
        self._payload = dict(payload)
        return self

    def select(self, *args):
        self._mode = "select"
        return self

    def eq(self, key, value):
        self._filter = (key, value)
        return self

    def limit(self, count):
        return self

    def execute(self):
        if self._mode == "upsert":
            self._payloads.append(dict(self._payload or {}))
            self._rows[str((self._payload or {}).get("id"))] = dict(self._payload or {})
            return SimpleNamespace(data=[dict(self._payload or {})])
        if self._mode == "select" and self._filter is not None:
            key, value = self._filter
            found = [dict(r) for r in self._rows.values() if str(r.get(key)) == str(value)]
            return SimpleNamespace(data=found)
        return SimpleNamespace(data=[])


@pytest.fixture()
def fake_store(monkeypatch):
    rows: dict[str, dict] = {}
    payloads: list[dict] = []

    async def store(label, operation):
        class DB:
            def table(self, name):
                assert name == schedules.TABLE
                return _FakeTable(rows, payloads)
        return operation(DB())

    monkeypatch.setattr(schedules, "_execute", store)
    return rows, payloads


def test_save_schedule_stores_lead_and_fires_early(fake_store) -> None:
    _rows, payloads = fake_store
    result = asyncio.run(schedules.save_schedule(
        "member", 12, zone_name="UTC", enabled=True, reminder_minutes=10,
    ))
    assert result["reminder_minutes"] == 10
    assert payloads[-1]["reminder_minutes"] == 10
    fire = utc(result["next_fire_at"])
    assert (fire.hour, fire.minute) == (16, 10)  # 4:20 minus the 10-minute lead


def test_save_schedule_without_lead_preserves_saved_lead(fake_store) -> None:
    _rows, payloads = fake_store
    asyncio.run(schedules.save_schedule(
        "member", 12, zone_name="UTC", enabled=True, reminder_minutes=15,
    ))
    # The Stop-DMs path: a save that never mentions the lead.
    result = asyncio.run(schedules.save_schedule(
        "member", 12, zone_name="UTC", enabled=False,
    ))
    assert result["reminder_minutes"] == 15
    assert payloads[-1]["reminder_minutes"] == 15
    fire = utc(result["next_fire_at"])
    assert (fire.hour, fire.minute) == (16, 5)


def test_save_schedule_rejects_bad_lead_and_guild_rows_stay_at_420(fake_store) -> None:
    _rows, payloads = fake_store
    with pytest.raises(ValueError):
        asyncio.run(schedules.save_schedule(
            "member", 12, zone_name="UTC", enabled=True, reminder_minutes=7,
        ))
    result = asyncio.run(schedules.save_schedule(
        "guild", 77, zone_name="UTC", enabled=False, reminder_minutes=15,
    ))
    # Guild announcements are always at 4:20 sharp; the lead is member-only.
    assert result["reminder_minutes"] == 0
    fire = utc(result["next_fire_at"])
    assert (fire.hour, fire.minute) == (16, 20)


# ------------------------------------------------------------ modal parsing

def test_personal_modal_lead_parsing_and_prefill() -> None:
    assert settings._parse_lead("0") == 0
    assert settings._parse_lead(" 15 ") == 15
    with pytest.raises(ValueError, match="0, 5, 10 or 15"):
        settings._parse_lead("7")
    with pytest.raises(ValueError, match="0, 5, 10 or 15"):
        settings._parse_lead("soon")
    modal = settings.PersonalSettingsModal(123, {"reminder_minutes": 10, "timezone": "UTC"})
    assert modal.lead.default == "10"
    fresh = settings.PersonalSettingsModal(123, None)
    assert fresh.lead.default == "0"


def test_personal_modal_bad_lead_replies_with_existing_error_style() -> None:
    sent: list[dict] = []

    class Response:
        def is_done(self):
            return False

        async def send_message(self, content=None, **kwargs):
            sent.append({"content": content, **kwargs})

    modal = settings.PersonalSettingsModal(123, {"timezone": "UTC", "enabled": False})
    modal.zone._value = "UTC"
    modal.city._value = ""
    modal.dms._value = "off"
    modal.lead._value = "7"
    interaction = SimpleNamespace(user=SimpleNamespace(id=123), response=Response())
    asyncio.run(modal.on_submit(interaction))
    assert len(sent) == 1
    assert "0, 5, 10 or 15" in sent[0]["content"]


# ------------------------------------------------------------- back origins

def _back_button(view: discord.ui.View) -> discord.ui.Button:
    return next(
        item for item in view.children
        if isinstance(item, discord.ui.Button) and str(item.label).startswith("Back to")
    )


def test_back_button_names_the_menu_the_user_came_from() -> None:
    personal_toke = settings.Personal420View(123, {"enabled": True}, origin="toke")
    assert _back_button(personal_toke).label == "Back to Toke Home"
    personal_world = settings.Personal420View(123, {"enabled": True})
    assert _back_button(personal_world).label == "Back to World Clock"
    staff_toke = settings.Staff420View(123, None, origin="toke")
    assert _back_button(staff_toke).label == "Back to Toke Home"
    staff_world = settings.Staff420View(123, None)
    assert _back_button(staff_world).label == "Back to World Clock"


def test_back_button_returns_to_the_origin_menu(monkeypatch) -> None:
    events: list[str] = []

    async def toke_home(_interaction):
        events.append("toke")

    async def world_clock(_interaction):
        events.append("world")

    monkeypatch.setattr(public_toke, "open_toke_home", toke_home)
    from stoney_verify.commands_ext import public_somewhere_420
    monkeypatch.setattr(public_somewhere_420, "open_somewhere_420", world_clock)
    interaction = SimpleNamespace(user=SimpleNamespace(id=123))

    async def check():
        await _back_button(settings.Personal420View(123, None, origin="toke")).callback(interaction)
        await _back_button(settings.Personal420View(123, None, origin="world")).callback(interaction)
        await _back_button(settings.Staff420View(123, None, origin="toke")).callback(interaction)
        await _back_button(settings.Staff420View(123, None)).callback(interaction)

    asyncio.run(check())
    assert events == ["toke", "world", "toke", "world"]


# ------------------------------------------------------------ literal \n fix

def test_guild_settings_embed_uses_real_newlines() -> None:
    embed = settings._settings_embed("guild", {
        "enabled": True, "timezone": "UTC", "role_reminder_enabled": True,
        "role_reminder_role_id": 42, "channel_id": 7,
    })
    field = next(f for f in embed.fields if "Stoners heads-up" in f.name)
    assert "\\n" not in str(field.value)
    assert "\n" in str(field.value)


def test_member_settings_embed_shows_saved_lead() -> None:
    embed = settings._settings_embed("member", {
        "enabled": True, "timezone": "UTC", "reminder_minutes": 10,
    })
    fields = {f.name: str(f.value) for f in embed.fields}
    assert "Reminder time: **10 minutes before 4:20**" in fields["Next reminder"]
    embed_zero = settings._settings_embed("member", {"enabled": True, "timezone": "UTC"})
    fields_zero = {f.name: str(f.value) for f in embed_zero.fields}
    assert "Reminder time: **At 4:20**" in fields_zero["Next reminder"]


def test_personal_panel_stoners_field_uses_real_newlines(monkeypatch) -> None:
    panels: list[dict] = []

    async def fake_schedule(kind, ident):
        return {"enabled": True, "timezone": "UTC", "reminder_minutes": 5}

    async def fake_optout(guild_id, user_id):
        return False

    class Response:
        def is_done(self):
            return True

        async def defer(self, **kwargs):
            pass

    async def fake_panel(interaction, embed, view):
        panels.append({"embed": embed, "view": view})

    monkeypatch.setattr(settings, "get_schedule", fake_schedule)
    monkeypatch.setattr(settings, "get_role_optout", fake_optout)
    monkeypatch.setattr(settings, "_panel", fake_panel)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=123), guild=SimpleNamespace(id=456),
        response=Response(), message=None,
    )
    asyncio.run(settings.open_personal_420(interaction, origin="toke"))
    embed = panels[0]["embed"]
    field = next(f for f in embed.fields if "heads-up (this server)" in f.name)
    assert "\\n" not in str(field.value)
    assert "\n" in str(field.value)
    assert panels[0]["view"].origin == "toke"


# -------------------------------------------------------------- runtime copy

def test_member_dm_copy_reflects_lead(monkeypatch) -> None:
    sent: list[dict] = []

    class FakeUser:
        bot = False

        async def send(self, **kwargs):
            sent.append(kwargs)

    async def fake_get(kind, ident):
        return {"enabled": True, "updated_at": "same", "timezone": "UTC"}

    monkeypatch.setattr(runtime, "get_schedule", fake_get)
    bot = SimpleNamespace(get_user=lambda _id: FakeUser())
    early = asyncio.run(runtime.deliver_claim(bot, {
        "kind": "member", "user_id": "42", "updated_at": "same", "reminder_minutes": 10,
    }))
    assert early == "dm-sent"
    assert "in 10 minutes" in str(sent[-1]["embed"].title)
    sharp = asyncio.run(runtime.deliver_claim(bot, {
        "kind": "member", "user_id": "42", "updated_at": "same", "reminder_minutes": 0,
    }))
    assert sharp == "dm-sent"
    assert sent[-1]["embed"].title == "🌍💨 It's 4:20 in your timezone!"


# ----------------------------------------------------------------- migration

def test_reminder_minutes_migration_shape() -> None:
    root = Path(__file__).resolve().parents[1]
    path = root / "supabase/migrations/20261203174500_somewhere_420_reminder_minutes.sql"
    sql = path.read_text()
    assert "add column if not exists reminder_minutes" in sql
    assert "reminder_minutes in (0, 5, 10, 15)" in sql
    # Both claim recomputations (skip-late heal + claim advance) apply the lead.
    assert sql.count("make_interval(mins => s.reminder_minutes)") == 2
    assert "dank_420_claim_due" in sql
    # The guild Stoners heads-up RPC keeps its fixed 5 minutes in this slice.
    assert "dank_420_claim_role_waves" not in sql.split("create or replace function")[-1]
