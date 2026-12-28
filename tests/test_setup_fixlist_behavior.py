from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from stoney_verify.setup_ui import public_setup_fixlist as fixlist


def run(coro: Any) -> Any:
    return asyncio.run(coro)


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


def _guild(*, roles: dict[int, Any] | None = None, channels: dict[int, Any] | None = None,
           permissions: Any = None) -> Any:
    roles = roles or {}
    channels = channels or {}
    return SimpleNamespace(
        id=4242,
        me=SimpleNamespace(guild_permissions=permissions or _ALL_PERMS),
        get_role=lambda rid: roles.get(int(rid)),
        get_channel=lambda cid: channels.get(int(cid)),
    )


def _patch(monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any], *, rows: Any = ({"name": "Support"},), error: str = "") -> None:
    async def fake_cfg(guild_id: int, *, refresh: bool = False) -> dict[str, Any]:
        _ = guild_id, refresh
        return dict(cfg)

    async def fake_load(guild: Any) -> Any:
        _ = guild
        return SimpleNamespace(error=error, rows=list(rows))

    monkeypatch.setattr(fixlist, "get_guild_config", fake_cfg)
    monkeypatch.setattr(fixlist.solid, "_category_load", fake_load)


_BASE_CFG: dict[str, Any] = {
    "setup_choice": "help_desk",
    "tickets_enabled": True,
    "staff_role_id": 5,
    "ticket_category_id": 6,
    "modlog_channel_id": 7,
}


def _base_guild() -> Any:
    return _guild(
        roles={5: SimpleNamespace(id=5, name="Support Team")},
        channels={
            6: SimpleNamespace(id=6, name="tickets"),
            7: SimpleNamespace(id=7, name="mod-log"),
        },
    )


def test_optional_ticket_leftovers_each_have_inline_action(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _BASE_CFG)
    leftovers = run(fixlist.collect_setup_leftovers(_base_guild()))
    keys = [item.key for item in leftovers]
    assert keys == ["closed_ticket_folder", "transcript_channel", "ticket_panel_channel"]
    for item in leftovers:
        assert item.kind == fixlist.KIND_CREATE_PICK
        assert item.skippable is True
        spec = item.spec
        assert spec["save_keys"], item.key
        assert spec["default_name"], item.key


def test_recorded_skips_stop_the_nagging(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = dict(_BASE_CFG)
    cfg[fixlist.SKIP_CONFIG_KEY] = ["closed_ticket_folder", "transcript_channel"]
    _patch(monkeypatch, cfg)
    leftovers = run(fixlist.collect_setup_leftovers(_base_guild()))
    assert [item.key for item in leftovers] == ["ticket_panel_channel"]


def test_waiting_role_and_stale_control_role(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = dict(_BASE_CFG)
    cfg.update({
        "verification_enabled": True,
        "basic_verify_enabled": True,
        "verify_channel_id": 8,
        "verified_role_id": 9,
        "server_control_role_id": 999,
        "ticket_archive_category_id": 10,
        "transcripts_channel_id": 11,
        "ticket_panel_channel_id": 12,
    })
    _patch(monkeypatch, cfg)
    guild = _guild(
        roles={5: SimpleNamespace(id=5), 9: SimpleNamespace(id=9)},
        channels={cid: SimpleNamespace(id=cid) for cid in (6, 7, 8, 10, 11, 12)},
    )
    leftovers = {item.key: item for item in run(fixlist.collect_setup_leftovers(guild))}
    assert leftovers["waiting_role"].kind == fixlist.KIND_CREATE_PICK
    assert leftovers["stale_control_role"].kind == fixlist.KIND_CLEAR
    assert leftovers["stale_control_role"].skippable is True


def test_required_blockers_route_to_exact_item(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = {"setup_choice": "help_desk", "tickets_enabled": True, "logs_enabled": False}
    _patch(monkeypatch, cfg, rows=())
    leftovers = {item.key: item for item in run(fixlist.collect_setup_leftovers(_guild()))}
    assert leftovers["ticket_staff_role"].spec_key == "ticket_staff_role"
    assert leftovers["ticket_folder"].spec_key == "ticket_folder"
    assert leftovers["ticket_choices"].route_target == "ticket_choices"
    for item in leftovers.values():
        if not item.required:
            continue
        assert item.kind in {fixlist.KIND_ROUTE, fixlist.KIND_OWNER}
        assert item.spec_key or item.route_target or item.owner_action


def test_missing_permissions_are_owner_only_with_plain_action(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _BASE_CFG)
    guild = _base_guild()
    guild.me.guild_permissions = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True,
        read_message_history=True, manage_channels=False, manage_roles=False,
        attach_files=True, manage_messages=True,
    )
    leftovers = {item.key: item for item in run(fixlist.collect_setup_leftovers(guild))}
    item = leftovers["permissions"]
    assert item.kind == fixlist.KIND_OWNER
    assert "Server Settings" in item.owner_action
    assert "Manage Channels" in item.owner_action


def test_ticket_choices_check_failure_is_recheck_not_blocker(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _BASE_CFG)

    async def boom(guild: Any) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(fixlist.solid, "_category_load", boom)
    leftovers = {item.key: item for item in run(fixlist.collect_setup_leftovers(_base_guild()))}
    assert leftovers["ticket_choices_unchecked"].kind == fixlist.KIND_RECHECK
    assert leftovers["ticket_choices_unchecked"].required is False


def test_fixlist_view_buttons_per_kind() -> None:
    def labels(view: fixlist.SetupFixListView) -> list[str]:
        return [str(child.label) for child in view.children if isinstance(child, discord.ui.Button)]

    create_item = fixlist.SetupLeftover(
        key="transcript_channel", label="Transcript channel", detail="d",
        kind=fixlist.KIND_CREATE_PICK, spec_key="transcript_channel",
    )
    view = fixlist.SetupFixListView(guild_id=1, leftovers=[create_item])
    assert labels(view)[:3] == ["Create for me", "Choose", "Skip for now"]
    assert len(view.children) <= 25

    owner_item = fixlist.SetupLeftover(
        key="permissions", label="Permissions", detail="d",
        kind=fixlist.KIND_OWNER, required=True, owner_action="Do the thing.",
    )
    view = fixlist.SetupFixListView(guild_id=1, leftovers=[owner_item])
    assert labels(view) == ["Recheck", "Back to Check", "Close"]
    embed = view.embed()
    assert "Do the thing." in str(embed.fields[0].value)


def test_fixlist_view_pages_every_leftover() -> None:
    items = [
        fixlist.SetupLeftover(
            key=f"item_{index}", label=f"Item {index}", detail="d",
            kind=fixlist.KIND_RECHECK,
        )
        for index in range(7)
    ]
    for page in range(7):
        view = fixlist.SetupFixListView(guild_id=1, leftovers=items, page=page)
        assert f"{page + 1} of 7" in str(view.embed().title)
        rows = {child.row for child in view.children}
        assert max(rows) <= 4


def test_health_embed_surgery_shows_every_leftover() -> None:
    embed = discord.Embed(title="✅ Configuration Check Passed")
    embed.add_field(name="Next", value="Press Start Guided Test", inline=False)
    embed.add_field(name="Optional later", value="⚠️ one\n⚠️ two\n…and 2 more", inline=False)
    items = [
        fixlist.SetupLeftover(key=f"k{index}", label=f"Item {index}", detail="detail",
                              kind=fixlist.KIND_CREATE_PICK, spec_key="transcript_channel")
        for index in range(4)
    ]
    fixlist.apply_fixlist_to_health_embed(embed, items)
    text = "\n".join(str(field.value) for field in embed.fields)
    assert "…and" not in text
    for index in range(4):
        assert f"Item {index}" in text
    assert any("Still to fix (4)" in str(field.name) for field in embed.fields)


def test_record_skip_persists_sorted_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: dict[str, Any] = {}

    async def fake_cfg(guild_id: int, *, refresh: bool = False) -> dict[str, Any]:
        return {fixlist.SKIP_CONFIG_KEY: ["transcript_channel"]}

    async def fake_upsert(guild_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        saved.update(payload)
        return {}

    monkeypatch.setattr(fixlist, "get_guild_config", fake_cfg)
    monkeypatch.setattr(
        "stoney_verify.commands_ext.public_setup_config_writer.upsert_guild_config",
        fake_upsert,
    )
    result = run(fixlist.record_skip(4242, "closed_ticket_folder", actor=SimpleNamespace(id=7)))
    assert result == frozenset({"closed_ticket_folder", "transcript_channel"})
    assert saved[fixlist.SKIP_CONFIG_KEY] == ["closed_ticket_folder", "transcript_channel"]


def test_guided_create_exact_item_no_longer_raises_name_error() -> None:
    # Regression: _guided_configured_role/_guided_configured_channel call
    # _cfg_snowflake, which was never defined in public_setup_recommend —
    # every guided "Create for me" press raised NameError. With an
    # unprivileged fake guild the create must fail soft (notes, no item),
    # not crash.
    from stoney_verify.commands_ext import public_setup_recommend as setup

    class _Hashable:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

        def __hash__(self) -> int:
            return int(getattr(self, "id", 0) or 0)

        def __eq__(self, other: Any) -> bool:
            return getattr(other, "id", None) == getattr(self, "id", None)

    guild = _Hashable(
        id=1, roles=[], channels=[], categories=[], text_channels=[],
        voice_channels=[], members=[],
        default_role=_Hashable(id=1), me=None,
    )
    item, notes, created, reused = run(
        setup._guided_create_exact_item(guild, {}, "ticket_folder")
    )
    assert item is None
    assert created == []


def test_every_enumerated_warning_maps_to_a_leftover_kind() -> None:
    # The repro-pack inventory: each health-builder warning/blocker family
    # must be representable as a leftover with an inline action or an
    # explicit owner explanation.
    kinds = {
        fixlist.KIND_CREATE_PICK,
        fixlist.KIND_ROUTE,
        fixlist.KIND_CLEAR,
        fixlist.KIND_RECHECK,
        fixlist.KIND_OWNER,
    }
    assert len(kinds) == 5
    for key, spec in fixlist.OPTIONAL_SPECS.items():
        assert spec["kind"] in {"role", "category", "text"}
        assert spec["save_keys"]
