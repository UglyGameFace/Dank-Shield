from __future__ import annotations

import asyncio

from stoney_verify import anti_nuke


EXPECTED_PRESETS = {
    "Balanced": {
        "antinuke_window_seconds": 15,
        "antinuke_channel_delete_threshold": 2,
        "antinuke_role_delete_threshold": 2,
        "antinuke_ban_threshold": 3,
        "antinuke_kick_threshold": 3,
        "antinuke_webhook_create_threshold": 2,
    },
    "Relaxed": {
        "antinuke_window_seconds": 30,
        "antinuke_channel_delete_threshold": 5,
        "antinuke_role_delete_threshold": 5,
        "antinuke_ban_threshold": 10,
        "antinuke_kick_threshold": 10,
        "antinuke_webhook_create_threshold": 5,
    },
    "Strict": {
        "antinuke_window_seconds": 15,
        "antinuke_channel_delete_threshold": 2,
        "antinuke_role_delete_threshold": 2,
        "antinuke_ban_threshold": 2,
        "antinuke_kick_threshold": 2,
        "antinuke_webhook_create_threshold": 2,
    },
}


def test_preset_values_match_spec():
    assert anti_nuke.ANTINUKE_PRESETS == EXPECTED_PRESETS


def test_balanced_preset_equals_antinuke_defaults():
    balanced = anti_nuke.ANTINUKE_PRESETS["Balanced"]
    for key, value in balanced.items():
        assert anti_nuke.ANTINUKE_DEFAULTS[key] == value


def test_preset_keys_are_only_existing_flat_threshold_keys():
    for preset in anti_nuke.ANTINUKE_PRESETS.values():
        assert set(preset) == set(anti_nuke.ANTINUKE_PRESET_KEYS)
        assert set(preset) <= set(anti_nuke.ANTINUKE_DEFAULTS)


def test_preset_name_returns_each_preset_name():
    for name, preset in EXPECTED_PRESETS.items():
        settings = {**anti_nuke.ANTINUKE_DEFAULTS, **preset}
        assert anti_nuke.antinuke_preset_name(settings) == name


def test_preset_name_returns_none_for_mixed_settings():
    mixed = {
        **anti_nuke.ANTINUKE_DEFAULTS,
        **EXPECTED_PRESETS["Relaxed"],
        "antinuke_ban_threshold": 3,
    }
    assert anti_nuke.antinuke_preset_name(mixed) is None


def test_applying_preset_writes_only_flat_threshold_keys(monkeypatch):
    captured = {}

    async def fake_upsert(guild_id, patch):
        captured["guild_id"] = guild_id
        captured["patch"] = dict(patch)
        return {**anti_nuke.ANTINUKE_DEFAULTS, **patch}

    monkeypatch.setattr(anti_nuke, "upsert_guild_config", fake_upsert)

    saved = asyncio.run(
        anti_nuke.save_antinuke_settings(123, dict(anti_nuke.ANTINUKE_PRESETS["Strict"]))
    )

    assert captured["guild_id"] == 123
    assert captured["patch"] == EXPECTED_PRESETS["Strict"]
    assert set(captured["patch"]) <= set(anti_nuke.ANTINUKE_DEFAULTS)
    assert not any("preset" in key for key in captured["patch"])
    assert anti_nuke.antinuke_preset_name(saved) == "Strict"
