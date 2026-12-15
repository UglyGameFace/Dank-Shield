from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from stoney_verify import stoner_chat

ET = ZoneInfo("America/New_York")
ROLE_ID = 1582429739325325714
CHANNEL_ID = 1514374174666133675


def _selector_config(role_id: int = ROLE_ID, *, enabled: bool = True) -> dict:
    return {
        "community_pings_v2": {
            "version": 2,
            "revision": 16,
            "groups": [
                {"key": "notifications", "label": "Notifications", "emoji": "🔔", "max_selections": 0, "order": 0},
            ],
            "options": [
                {
                    "key": "notify-stoner-chat",
                    "role_id": str(role_id),
                    "label": "Stoner Chat",
                    "emoji": "🌿",
                    "description": "",
                    "kind": "community",
                    "group_key": "notifications",
                    "prerequisite_role_id": "",
                    "exclusive_key": "",
                    "removable": True,
                    "enabled": enabled,
                    "order": 0,
                    "capabilities": [],
                },
            ],
        }
    }


def _enabled_config() -> dict:
    config = _selector_config()
    config["stoner_chat"] = {"enabled": True, "channel_id": str(CHANNEL_ID)}
    return config


def _at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# Role resolution from the selector config
# ---------------------------------------------------------------------------


def test_role_resolution_reads_selector_option() -> None:
    assert stoner_chat.resolve_stoner_chat_role_id(_selector_config()) == ROLE_ID


def test_role_resolution_missing_option_returns_zero() -> None:
    assert stoner_chat.resolve_stoner_chat_role_id({}) == 0
    assert stoner_chat.resolve_stoner_chat_role_id({"community_pings_v2": {"options": []}}) == 0


def test_role_resolution_disabled_option_returns_zero() -> None:
    assert stoner_chat.resolve_stoner_chat_role_id(_selector_config(enabled=False)) == 0


def test_role_resolution_uses_config_value_not_a_constant() -> None:
    assert stoner_chat.resolve_stoner_chat_role_id(_selector_config(role_id=424242)) == 424242


# ---------------------------------------------------------------------------
# Settings parsing / disabled default
# ---------------------------------------------------------------------------


def test_settings_default_disabled() -> None:
    settings = stoner_chat.parse_stoner_chat_settings({})
    assert settings.enabled is False
    assert settings.channel_id == 0


def test_settings_parse_blob() -> None:
    settings = stoner_chat.parse_stoner_chat_settings(
        {"stoner_chat": {"enabled": True, "channel_id": str(CHANNEL_ID)}}
    )
    assert settings.enabled is True
    assert settings.channel_id == CHANNEL_ID


# ---------------------------------------------------------------------------
# Rotation: no repeats until the pool is exhausted
# ---------------------------------------------------------------------------


def test_rotation_cycles_pool_without_repeats() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    day = datetime(2026, 12, 15, tzinfo=ET)
    seen: list[int] = []
    pool_size = len(stoner_chat.QOTD_POOL)
    for offset in range(pool_size):
        now = _at(day + timedelta(days=offset), 11, 30)
        index = stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, now)
        assert index is not None
        seen.append(index)
        state = stoner_chat.advance_state(
            state, stoner_chat.POST_TYPE_QOTD, index, now.date().isoformat()
        )
    assert sorted(seen) == list(range(pool_size))
    # Pool exhausted -> rotation wraps back to the start.
    now = _at(day + timedelta(days=pool_size), 11, 30)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, now) == 0


def test_fact_rotation_is_independent_of_qotd() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    day = datetime(2026, 12, 15, tzinfo=ET)
    state = stoner_chat.advance_state(state, stoner_chat.POST_TYPE_QOTD, 0, "2026-12-15")
    now = _at(day, 16, 30)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_FACT, state, now) == 0


# ---------------------------------------------------------------------------
# Same-day idempotency
# ---------------------------------------------------------------------------


def test_same_day_second_check_is_not_due() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    day = datetime(2026, 12, 15, tzinfo=ET)
    now = _at(day, 11, 5)
    index = stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, now)
    assert index == 0
    state = stoner_chat.advance_state(
        state, stoner_chat.POST_TYPE_QOTD, index, now.date().isoformat()
    )
    # A restart later the same day must not repost.
    later = _at(day, 18, 45)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, later) is None
    # The next day it is due again, at the next pool index.
    tomorrow = _at(day + timedelta(days=1), 11, 5)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, tomorrow) == 1


# ---------------------------------------------------------------------------
# Time-slot due logic
# ---------------------------------------------------------------------------


def test_qotd_not_due_before_11am() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    day = datetime(2026, 12, 15, tzinfo=ET)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, _at(day, 10, 59)) is None
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, _at(day, 11, 0)) == 0


def test_fact_not_due_before_420pm() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    day = datetime(2026, 12, 15, tzinfo=ET)
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_FACT, state, _at(day, 16, 19)) is None
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_FACT, state, _at(day, 16, 20)) == 0


def test_due_logic_uses_eastern_time() -> None:
    state = stoner_chat.parse_stoner_chat_state({})
    # 15:30 UTC == 10:30 EST -> QOTD not due yet even though UTC passed 11:00.
    now_utc = datetime(2026, 12, 15, 15, 30, tzinfo=ZoneInfo("UTC"))
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, now_utc) is None
    # 16:30 UTC == 11:30 EST -> due.
    now_utc = datetime(2026, 12, 15, 16, 30, tzinfo=ZoneInfo("UTC"))
    assert stoner_chat.due_pool_index(stoner_chat.POST_TYPE_QOTD, state, now_utc) == 0


# ---------------------------------------------------------------------------
# Disabled guild is a no-op (async posting path)
# ---------------------------------------------------------------------------


class _FakeChannel:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, content, *, allowed_mentions=None):  # noqa: ANN001
        self.sent.append(content)
        return SimpleNamespace(id=999)


def _fake_guild(channel: _FakeChannel) -> SimpleNamespace:
    return SimpleNamespace(id=1514374173517152418, get_channel=lambda cid: channel)


def test_disabled_guild_posts_nothing(monkeypatch) -> None:
    channel = _FakeChannel()
    guild = _fake_guild(channel)

    async def fake_config(_gid, refresh=False):  # noqa: ANN001
        return _selector_config()  # selector present, but feature not enabled

    monkeypatch.setattr(stoner_chat, "get_guild_config", fake_config)
    result = asyncio.run(
        stoner_chat.post_stoner_chat_post(
            guild, stoner_chat.POST_TYPE_QOTD, now=_at(datetime(2026, 12, 15, tzinfo=ET), 12, 0)
        )
    )
    assert result is None
    assert channel.sent == []


def test_enabled_guild_posts_once_and_claims_state(monkeypatch) -> None:
    channel = _FakeChannel()
    guild = _fake_guild(channel)
    config = _enabled_config()
    writes: list[dict] = []

    async def fake_config(_gid, refresh=False):  # noqa: ANN001
        return config

    async def fake_upsert(_gid, patch):  # noqa: ANN001
        writes.append(patch)
        config.update(patch)
        return config

    monkeypatch.setattr(stoner_chat, "get_guild_config", fake_config)
    monkeypatch.setattr(stoner_chat, "upsert_guild_config", fake_upsert)

    now = _at(datetime(2026, 12, 15, tzinfo=ET), 12, 0)
    message_id = asyncio.run(stoner_chat.post_stoner_chat_post(guild, stoner_chat.POST_TYPE_QOTD, now=now))
    assert message_id == 999
    assert len(channel.sent) == 1
    assert f"<@&{ROLE_ID}>" in channel.sent[0]
    assert "@everyone" not in channel.sent[0]
    assert stoner_chat.QOTD_POOL[0] in channel.sent[0]
    # State was claimed for today at the next index.
    assert writes and writes[0][stoner_chat.STONER_CHAT_STATE_KEY]["qotd"] == {
        "date": "2026-12-15",
        "next_index": 1,
    }
    # A second run the same day (e.g. after a restart) posts nothing more.
    again = asyncio.run(stoner_chat.post_stoner_chat_post(guild, stoner_chat.POST_TYPE_QOTD, now=now))
    assert again is None
    assert len(channel.sent) == 1


def test_pools_have_expected_sizes() -> None:
    assert len(stoner_chat.QOTD_POOL) == 35
    assert len(stoner_chat.FACT_POOL) == 35
    assert len(set(stoner_chat.QOTD_POOL)) == 35
    assert len(set(stoner_chat.FACT_POOL)) == 35
