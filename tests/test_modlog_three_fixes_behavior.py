from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from stoney_verify import events, modlog

ROOT = Path(__file__).resolve().parents[1]
EVENTS_SRC = (ROOT / "stoney_verify/events.py").read_text(encoding="utf-8")
MODLOG_SRC = (ROOT / "stoney_verify/modlog.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Fix 1: a routine join has exactly one staff home (the lifecycle log).
# ---------------------------------------------------------------------------


def test_join_modlog_decision_truth_table() -> None:
    # Routine join + lifecycle log running -> no duplicate modlog post.
    assert (
        events._should_post_join_to_modlog(
            review_alert=False,
            lifecycle_log_configured=True,
        )
        is False
    )
    # Security-review join -> still posts (alert carries risk assessment
    # and staff review controls the lifecycle record does not have).
    assert (
        events._should_post_join_to_modlog(
            review_alert=True,
            lifecycle_log_configured=True,
        )
        is True
    )
    # No lifecycle log -> old behavior preserved either way.
    assert (
        events._should_post_join_to_modlog(
            review_alert=False,
            lifecycle_log_configured=False,
        )
        is True
    )
    assert (
        events._should_post_join_to_modlog(
            review_alert=True,
            lifecycle_log_configured=False,
        )
        is True
    )


def test_lifecycle_join_log_detection(monkeypatch) -> None:
    async def fake_cfg_with_lifecycle(_guild_id, **_kwargs):
        return {"joinlog_channel_id": "1514374919251693610"}

    async def fake_cfg_empty(_guild_id, **_kwargs):
        return {}

    async def fake_cfg_card_key_only(_guild_id, **_kwargs):
        # The welcome/exit *card* keys point at the public card channel;
        # they must not count as a staff lifecycle log.
        return {"welcome_exit_channel_id": "1574461237201477773"}

    async def fake_cfg_zero(_guild_id, **_kwargs):
        return {"join_leave_log_channel_id": 0}

    monkeypatch.setattr(events, "get_guild_config", fake_cfg_with_lifecycle)
    assert asyncio.run(events._lifecycle_join_log_configured(777)) is True

    monkeypatch.setattr(events, "get_guild_config", fake_cfg_empty)
    assert asyncio.run(events._lifecycle_join_log_configured(777)) is False

    monkeypatch.setattr(events, "get_guild_config", fake_cfg_card_key_only)
    assert asyncio.run(events._lifecycle_join_log_configured(777)) is False

    monkeypatch.setattr(events, "get_guild_config", fake_cfg_zero)
    assert asyncio.run(events._lifecycle_join_log_configured(777)) is False

    monkeypatch.setattr(events, "get_guild_config", None)
    assert asyncio.run(events._lifecycle_join_log_configured(777)) is False


def test_join_handler_wires_the_single_home_gate() -> None:
    assert "_should_post_join_to_modlog(" in EVENTS_SRC
    assert "lifecycle_log_configured=await _lifecycle_join_log_configured(gid)" in EVENTS_SRC
    assert 'event_key=f"member_join:{member.id}"' in EVENTS_SRC
    assert "Skipped duplicate modlog join post" in EVENTS_SRC


# ---------------------------------------------------------------------------
# Fix 3: routine voice-state events no longer post to the mod log; staff
# voice actions (which leave audit entries) still do.
# ---------------------------------------------------------------------------


class FakeVoiceMember:
    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.mention = f"<@{user_id}>"

    def __str__(self) -> str:
        return f"member-{self.id}"


def _voice_state(channel=None, **flags):
    state = SimpleNamespace(
        channel=channel,
        mute=False,
        deaf=False,
        self_mute=False,
        self_deaf=False,
        self_stream=False,
        self_video=False,
    )
    for key, value in flags.items():
        setattr(state, key, value)
    return state


def _run_voice_case(monkeypatch, *, before, after, audit_entry):
    posts: list = []

    async def fake_audit(_guild, _target_id):
        return audit_entry

    async def fake_post(_guild, embed, **_kwargs):
        posts.append(embed)
        return object()

    monkeypatch.setattr(modlog, "_audit_find_recent_voice_action", fake_audit)
    monkeypatch.setattr(modlog, "_post_modlog", fake_post)

    guild = SimpleNamespace(id=777)
    member = FakeVoiceMember(101)
    result = asyncio.run(
        modlog.maybe_log_voice_state_update(guild, member, before, after)
    )
    return result, posts


def test_routine_voice_join_is_not_logged(monkeypatch) -> None:
    channel = SimpleNamespace(id=10, name="Lobby")
    result, posts = _run_voice_case(
        monkeypatch,
        before=_voice_state(None),
        after=_voice_state(channel),
        audit_entry=None,
    )
    assert result is False
    assert posts == []


def test_routine_self_mute_toggle_is_not_logged(monkeypatch) -> None:
    channel = SimpleNamespace(id=10, name="Lobby")
    result, posts = _run_voice_case(
        monkeypatch,
        before=_voice_state(channel, self_mute=False),
        after=_voice_state(channel, self_mute=True),
        audit_entry=None,
    )
    assert result is False
    assert posts == []


def test_routine_voice_move_is_not_logged(monkeypatch) -> None:
    first = SimpleNamespace(id=10, name="Lobby")
    second = SimpleNamespace(id=11, name="Sesh")
    result, posts = _run_voice_case(
        monkeypatch,
        before=_voice_state(first),
        after=_voice_state(second),
        audit_entry=None,
    )
    assert result is False
    assert posts == []


def test_staff_server_mute_is_still_logged(monkeypatch) -> None:
    channel = SimpleNamespace(id=10, name="Lobby")
    entry = SimpleNamespace(
        user=SimpleNamespace(global_name="Mod Mary", name="mary", id=999),
        reason="Too loud",
    )
    result, posts = _run_voice_case(
        monkeypatch,
        before=_voice_state(channel, mute=False),
        after=_voice_state(channel, mute=True),
        audit_entry=entry,
    )
    assert result is True
    assert len(posts) == 1
    embed = posts[0]
    assert embed.title == "🎙️ Voice State Updated"
    field_names = [field.name for field in embed.fields]
    assert "By" in field_names
    assert "Changes" in field_names


def test_voice_gate_lives_in_the_modlog_helper() -> None:
    start = MODLOG_SRC.index("async def maybe_log_voice_state_update")
    end = MODLOG_SRC.index("# ==========================================================\n# Compatibility wrappers", start)
    body = MODLOG_SRC[start:end]
    assert "if entry is None:" in body
    assert body.index("if entry is None:") < body.index("await _post_modlog(guild, embed)")
