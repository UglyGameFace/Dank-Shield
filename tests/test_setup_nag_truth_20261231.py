"""Setup nag truth (2026-12-31) — see the owner report from The 420 Lobby.

The Lobby's home announced "1 thing needs you" and "Setup — Ready for
real testing ... Guided test: 0 of 4 flows confirmed" even though
tickets, ID verify, SpamGuard and logs were all configured and live.
Root cause, measured against the live record: completion was gated on
the guided test's attestation chain (``setup_guided_test_confirmed``
marks + the ``setup_completed`` flag), never on the configuration
itself — and the Lobby's record held ``setup_completed_at`` set with
``setup_completed`` false and an empty confirmation list.

Contracts pinned here (owner order 2026-12-31):
- Completion derives from verified configuration (the same
  ``_setup_progress`` checks the Setup panel runs): a fully configured
  server is complete with zero guided-test confirmations and no
  finish press, and home shows no setup attention item for it.
- Genuine gaps still nag, naming the exact missing piece: a feature
  enabled but missing a required role/channel stays in progress, and
  no attestation flag can complete an unconfigured server.
- The guided test remains an optional walkthrough inside Setup: the
  Setup home for a configured server leads with the summary, and the
  Check Configuration route to the test stays wired.
- The Finish press still persists through the config writer and the
  record reads back complete after a fresh load (restart round-trip).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from stoney_verify import guild_config
from stoney_verify.commands_ext import public_home_status as home_status
from stoney_verify.commands_ext import public_protection_center as protection
from stoney_verify.commands_ext import public_setup_recommend as recommend
from stoney_verify.setup_service_state import (
    mark_setup_completed,
    service_state_from_config,
    setup_phase,
)
from stoney_verify.setup_ui import public_setup_compact as compact
from stoney_verify.tickets_new import repository as tickets_repo

# The Lobby's live shape (guild 1514374173517152418, read 2026-12-31):
# everything configured, attestation record empty, finish flag false.
LOBBY_CFG: dict[str, Any] = {
    "setup_choice": "custom_setup",
    "setup_completed": False,
    "setup_completed_at": "2026-12-31T19:51:23+00:00",
    "setup_guided_test_confirmed": [],
    "tickets_enabled": True,
    "ticket_service_enabled": True,
    "id_verify_enabled": True,
    "web_verify_enabled": True,
    "spam_guard_enabled": True,
    "logs_enabled": True,
    "moderation_enabled": True,
    "modlog_channel_id": "1514374917594808392",
    "verify_channel_id": "1560134803494281246",
    "verification_channel_id": "1514374911206883529",
    "staff_role_id": "1514374902294118471",
    "ticket_category_id": "1514374906928959560",
    "verified_role_id": "1514374903938154526",
    "unverified_role_id": "0",
}

_ALL_PERMS = SimpleNamespace(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    read_message_history=True,
    manage_channels=True,
    manage_roles=True,
    attach_files=True,
    manage_messages=True,
)


def _guild(cfg: dict[str, Any], *, missing: frozenset[str] = frozenset()) -> Any:
    """A guild whose roles/channels resolve exactly the ids in cfg."""

    role_ids = {
        int(cfg[key])
        for key in ("staff_role_id", "verified_role_id")
        if cfg.get(key) and key not in missing
    }
    channel_ids = {
        int(cfg[key])
        for key in (
            "modlog_channel_id",
            "verify_channel_id",
            "verification_channel_id",
            "ticket_category_id",
        )
        if cfg.get(key) and key not in missing
    }
    return SimpleNamespace(
        id=1514374173517152418,
        name="The 420 Lobby",
        member_count=215,
        me=SimpleNamespace(guild_permissions=_ALL_PERMS),
        get_role=lambda role_id: object() if role_id in role_ids else None,
        get_channel=lambda channel_id: (
            object() if channel_id in channel_ids else None
        ),
    )


def _stub_progress_sources(monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any]) -> None:
    async def fake_config(_guild_id: int, **_kwargs: Any) -> dict[str, Any]:
        return dict(cfg)

    async def fake_category_load(_guild: Any) -> Any:
        return SimpleNamespace(error=None, rows=[{"name": "Support"}])

    monkeypatch.setattr(recommend, "get_guild_config", fake_config)
    monkeypatch.setattr(recommend.solid, "_category_load", fake_category_load)
    monkeypatch.setattr(recommend, "id_verify_allowed_for_guild", lambda _g: True)


# --- configuration truth: fully configured means complete ---------------------


def test_real_progress_for_lobby_shape_is_fully_done(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_progress_sources(monkeypatch, LOBBY_CFG)

    _text, done, total, _next = asyncio.run(
        recommend._setup_progress(_guild(LOBBY_CFG))
    )

    assert total > 0
    assert done == total
    phase = setup_phase(
        started=True,
        done=done,
        total=total,
        completed=False,  # the Lobby's actual flag: never finished
    )
    assert phase.is_complete is True
    assert phase.status_label == "Setup complete"


def test_configured_phase_is_complete_with_or_without_finish_record() -> None:
    for flag in (False, True):
        phase = setup_phase(started=True, done=10, total=10, completed=flag)
        assert phase.is_complete is True
        assert phase.status_label == "Setup complete"
        assert phase.primary_action_label == "View Setup Summary"


def test_lobby_home_render_has_no_setup_nag(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_config(_guild_id: int, **_kwargs: Any) -> dict[str, Any]:
        return dict(LOBBY_CFG)

    async def fake_spam(_guild_id: int) -> tuple[dict[str, Any], str]:
        return {"enabled": True}, "loaded"

    async def fake_tickets(*, guild_id: int, **_kwargs: Any) -> list:
        return []

    async def fake_progress(_guild: Any) -> tuple[str, int, int, str]:
        return "✅ all required", 10, 10, "unused"

    monkeypatch.setattr(guild_config, "get_guild_config", fake_config)
    monkeypatch.setattr(protection, "_load_spam_settings", fake_spam)
    monkeypatch.setattr(protection, "_protection_state", lambda cfg, spam: "custom")
    monkeypatch.setattr(tickets_repo, "list_open_tickets_for_guild", fake_tickets)
    monkeypatch.setattr(recommend, "_setup_progress", fake_progress)

    status = asyncio.run(home_status.load_home_status(_guild(LOBBY_CFG)))

    assert status.setup_done is True
    assert status.setup_label == "Setup complete"
    assert [
        item for item in status.attention if str(item.text).startswith("Setup —")
    ] == []
    assert status.attention == []
    assert status.headline == "Everything looks good"


# --- genuine gaps still nag, naming the exact missing piece -------------------


def test_missing_log_channel_still_nags_with_exact_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = dict(LOBBY_CFG)
    cfg.pop("modlog_channel_id")
    _stub_progress_sources(monkeypatch, cfg)

    _text, done, total, next_step = asyncio.run(
        recommend._setup_progress(_guild(cfg))
    )

    assert done == total - 1
    assert next_step == (
        "Press **Continue Setup** to choose where logs should be posted."
    )
    phase = setup_phase(
        started=True, done=done, total=total, completed=False, next_step=next_step
    )
    assert phase.is_complete is False
    status = home_status.HomeStatus(guild_name="The 420 Lobby", setup=phase)
    items = [
        item for item in status.attention if str(item.text).startswith("Setup —")
    ]
    assert len(items) == 1
    assert "choose where logs should be posted" in items[0].text
    assert items[0].feature_key == "setup_center"
    assert items[0].button_label == "Continue Setup"
    assert status.headline == "1 thing needs you"


@pytest.mark.parametrize(
    "hint",
    [
        "Press **Continue Setup** to choose the role for people who answer tickets.",
        "Press **Continue Setup** to choose where members press Verify.",
        "Press **Continue Setup** to choose where logs should be posted.",
    ],
)
def test_each_missing_piece_is_named_on_home(hint: str) -> None:
    phase = setup_phase(
        started=True, done=9, total=10, completed=False, next_step=hint
    )
    status = home_status.HomeStatus(guild_name="X", setup=phase)
    items = [
        item for item in status.attention if str(item.text).startswith("Setup —")
    ]
    assert len(items) == 1
    assert hint in items[0].text
    assert items[0].button_label == "Continue Setup"


def test_finish_record_cannot_complete_an_unconfigured_server() -> None:
    phase = setup_phase(started=True, done=9, total=10, completed=True)
    assert phase.is_complete is False
    assert phase.status_label == "1 required item left"


# --- the walkthrough stays available; the panel press path is real ------------


def test_setup_home_for_lobby_state_leads_with_summary_and_keeps_test_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_config(_guild_id: int, **_kwargs: Any) -> dict[str, Any]:
        return dict(LOBBY_CFG)

    async def fake_progress(_guild: Any) -> tuple[str, int, int, str]:
        return "✅ all required", 10, 10, "unused"

    monkeypatch.setattr(compact, "get_guild_config", fake_config)
    monkeypatch.setattr(compact, "_ORIGINAL_PROGRESS", fake_progress)

    embed, view = asyncio.run(compact._main_payload(_guild(LOBBY_CFG)))
    assert embed.description is not None
    assert "Setup complete" in embed.description

    labels = {
        str(getattr(child, "custom_id", "")): str(getattr(child, "label", "") or "")
        for child in view.children
    }
    assert labels["dank_setup_home:continue"] == "View Setup Summary"
    # The optional guided test stays one route away, not deleted.
    assert labels["dank_setup_home:check"] == "Check Configuration"

    opened: list[str] = []

    async def fake_summary(_interaction: Any) -> None:
        opened.append("summary")

    async def fake_health(_interaction: Any, **_kwargs: Any) -> None:
        opened.append("health")

    monkeypatch.setattr(compact.setup, "_open_completed_summary", fake_summary)
    monkeypatch.setattr(compact.setup, "_open_health_check", fake_health)

    async def press(custom_id: str) -> None:
        button = next(
            child
            for child in view.children
            if str(getattr(child, "custom_id", "")) == custom_id
        )
        await button.callback(SimpleNamespace())

    asyncio.run(press("dank_setup_home:continue"))
    asyncio.run(press("dank_setup_home:check"))
    assert opened == ["summary", "health"]


# --- the Finish press persists and reads back after a fresh load --------------


def test_finish_press_persists_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, Any] = dict(LOBBY_CFG)
    invalidated: list[int] = []

    async def fake_upsert(guild_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        clean = {
            key: value
            for key, value in payload.items()
            if not key.startswith("__config_")
        }
        store.update(clean)
        return dict(store)

    import stoney_verify.commands_ext.public_setup_config_writer as writer
    import stoney_verify.setup_service_state as state_module

    monkeypatch.setattr(writer, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(
        state_module,
        "invalidate_guild_config",
        lambda guild_id: invalidated.append(int(guild_id)),
    )

    actor = SimpleNamespace(id=42, __str__=lambda self: "owner")
    state = asyncio.run(mark_setup_completed(1514374173517152418, actor=actor))

    assert state.completed is True
    assert invalidated == [1514374173517152418]
    # A fresh load (restart) reads the same record back as finished.
    reloaded = service_state_from_config(dict(store))
    assert reloaded.completed is True
    assert reloaded.completed_at != ""
