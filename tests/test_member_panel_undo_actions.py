"""Member panel undo actions: Remove Timeout + Unban.

The single-member moderation panel only had one-way actions (Timeout /
Kick / Ban). These tests pin the two reverse actions:

* Remove Timeout clears an active timeout through the same guard, lock
  and audit machinery as the other panel actions, records the bulk
  tool's existing ``clear_timeout`` action name, and treats "not timed
  out" as an honest no-op (bulk semantics: ok with changed=False).
* Unban works from the stored user ID only — a banned user is no longer
  a member, so it must never depend on member resolution — re-checks
  Ban Members permission for actor and bot at click time, and treats
  "not banned" as an honest no-op.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord

from stoney_verify.commands_ext import member_role_browser_actions as actions
from stoney_verify.commands_ext import member_role_browser_common as common


class _FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.defer_calls: list[dict] = []
        self.messages: list[str] = []

    def is_done(self) -> bool:
        return self.done

    async def defer(self, **kwargs) -> None:
        self.defer_calls.append(kwargs)
        self.done = True

    async def send_message(self, content: str = "", **kwargs) -> None:
        self.messages.append(content)
        self.done = True


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, content: str = "", **kwargs) -> None:
        self.messages.append(content)


def _interaction(guild) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=7, guild_permissions=discord.Permissions()),
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def _target(*, timed_out: bool) -> SimpleNamespace:
    calls: list = []

    async def _timeout(until, *, reason=None) -> None:
        calls.append((until, reason))

    return SimpleNamespace(
        id=42,
        mention="<@42>",
        is_timed_out=lambda: timed_out,
        timeout=_timeout,
        timeout_calls=calls,
    )


def _view(target_id: int = 42) -> actions.MemberActionView:
    member = SimpleNamespace(id=target_id)
    return actions.MemberActionView(
        owner_id=7, member=member, browser=SimpleNamespace(role=None)
    )


def _install_common_fakes(monkeypatch, *, blockers=()):
    records: list[dict] = []

    async def fake_blockers(guild, actor, target, action, **kwargs):
        return list(blockers)

    async def fake_record(**kwargs):
        records.append(kwargs)
        return True

    monkeypatch.setattr(actions, "action_blockers", fake_blockers)
    monkeypatch.setattr(actions, "record_member_action", fake_record)
    return records


def _button(view, label: str):
    return next(
        item for item in view.children if getattr(item, "label", "") == label
    )


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def _rows(view) -> dict[int, list[str]]:
    rows: dict[int, list[str]] = {}
    for item in view.children:
        if isinstance(item, discord.ui.Button):
            rows.setdefault(int(item.row or 0), []).append(str(item.label))
    return rows


def test_undo_buttons_share_the_action_row_within_discord_limits() -> None:
    view = _view()
    rows = _rows(view)
    assert rows[0] == ["Timeout", "Kick", "Ban", "Remove Timeout", "Unban"]
    assert all(len(labels) <= 5 for labels in rows.values())
    assert all(0 <= row <= 4 for row in rows)


def test_panel_is_partitioned_into_moderation_and_roles_sections() -> None:
    view = _view()
    assert view.section == "main"
    main_labels = {label for labels in _rows(view).values() for label in labels}
    assert "Add Role" not in main_labels and "Remove Role" not in main_labels
    assert "Roles" in main_labels and "Back" in main_labels

    view._show_section("roles")
    assert view.section == "roles"
    role_rows = _rows(view)
    role_labels = {label for labels in role_rows.values() for label in labels}
    assert role_labels == {"Add Role", "Remove Role", "Refresh", "Back", "Moderation"}
    assert all(len(labels) <= 5 for labels in role_rows.values())

    view._show_section("main")
    assert {label for labels in _rows(view).values() for label in labels} == main_labels


# ---------------------------------------------------------------------------
# Remove Timeout
# ---------------------------------------------------------------------------


def test_remove_timeout_clears_active_timeout_and_records(monkeypatch) -> None:
    records = _install_common_fakes(monkeypatch)
    view = _view()
    target = _target(timed_out=True)

    async def fake_fresh(interaction):
        return target

    view._fresh_target = fake_fresh
    interaction = _interaction(SimpleNamespace(id=777))
    asyncio.run(_button(view, "Remove Timeout").callback(interaction))

    assert len(target.timeout_calls) == 1
    until, reason = target.timeout_calls[0]
    assert until is None
    assert "member panel" in reason
    assert records and records[0]["action"] == "clear_timeout"
    assert records[0]["metadata"] == {"ok": True, "changed": True}
    assert any("Timeout removed" in m for m in interaction.followup.messages)


def test_remove_timeout_noop_when_not_timed_out(monkeypatch) -> None:
    records = _install_common_fakes(monkeypatch)
    view = _view()
    target = _target(timed_out=False)

    async def fake_fresh(interaction):
        return target

    view._fresh_target = fake_fresh
    interaction = _interaction(SimpleNamespace(id=777))
    asyncio.run(_button(view, "Remove Timeout").callback(interaction))

    assert target.timeout_calls == []
    assert records and records[0]["action"] == "clear_timeout"
    assert records[0]["metadata"] == {"ok": True, "changed": False}
    assert any(
        "does not have an active timeout" in m
        for m in interaction.followup.messages
    )


def test_remove_timeout_refused_when_blocked(monkeypatch) -> None:
    records = _install_common_fakes(
        monkeypatch, blockers=["The target is above or equal to your highest role."]
    )
    view = _view()
    target = _target(timed_out=True)

    async def fake_fresh(interaction):
        return target

    view._fresh_target = fake_fresh
    interaction = _interaction(SimpleNamespace(id=777))
    asyncio.run(_button(view, "Remove Timeout").callback(interaction))

    assert target.timeout_calls == []
    assert records == []
    sent = interaction.response.messages + interaction.followup.messages
    assert any("Remove Timeout blocked" in m for m in sent)


def test_clear_timeout_requires_moderate_members_permission() -> None:
    no_perm = SimpleNamespace(guild_permissions=discord.Permissions())
    mod = SimpleNamespace(
        guild_permissions=discord.Permissions(moderate_members=True)
    )
    admin = SimpleNamespace(
        guild_permissions=discord.Permissions(administrator=True)
    )
    assert common._actor_permission(no_perm, "clear_timeout") is False
    assert common._actor_permission(mod, "clear_timeout") is True
    assert common._actor_permission(admin, "clear_timeout") is True
    assert common._bot_permission(no_perm, "clear_timeout") is False
    assert common._bot_permission(mod, "clear_timeout") is True


# ---------------------------------------------------------------------------
# Unban
# ---------------------------------------------------------------------------


def _not_found() -> discord.NotFound:
    exc = discord.NotFound.__new__(discord.NotFound)
    Exception.__init__(exc, "Unknown Ban")
    exc.code = 10026
    return exc


def _ban_guild(*, banned: bool):
    unbans: list = []

    async def fetch_ban(user):
        if not banned:
            raise _not_found()
        return SimpleNamespace(
            user=SimpleNamespace(id=int(user.id), display_name="mellowjay", name="mellowjay"),
            reason="spam",
        )

    async def unban(user, *, reason=None) -> None:
        unbans.append((int(user.id), reason))

    guild = SimpleNamespace(id=777, fetch_ban=fetch_ban, unban=unban)
    return guild, unbans


def _install_unban_fakes(monkeypatch, *, blockers=()):
    records: list[dict] = []

    def fake_blockers(guild, actor, target_id):
        return list(blockers)

    async def fake_record(**kwargs):
        records.append(kwargs)
        return True

    monkeypatch.setattr(actions, "unban_blockers", fake_blockers)
    monkeypatch.setattr(actions, "record_member_action", fake_record)
    return records


def test_unban_unbans_by_id_without_member_resolution(monkeypatch) -> None:
    records = _install_unban_fakes(monkeypatch)
    view = _view()
    guild, unbans = _ban_guild(banned=True)

    async def forbidden_fresh(interaction):  # must never be consulted
        raise AssertionError("_fresh_target must not be used for unban")

    view._fresh_target = forbidden_fresh
    interaction = _interaction(guild)
    asyncio.run(_button(view, "Unban").callback(interaction))

    assert len(unbans) == 1
    assert unbans[0][0] == 42
    assert "member panel" in unbans[0][1]
    assert records and records[0]["action"] == "unban"
    assert records[0]["target_id"] == 42
    assert records[0]["metadata"] == {"ok": True, "changed": True}
    assert any("was unbanned" in m for m in interaction.followup.messages)


def test_unban_noop_when_not_banned(monkeypatch) -> None:
    records = _install_unban_fakes(monkeypatch)
    view = _view()
    guild, unbans = _ban_guild(banned=False)
    interaction = _interaction(guild)
    asyncio.run(_button(view, "Unban").callback(interaction))

    assert unbans == []
    assert records and records[0]["action"] == "unban"
    assert records[0]["metadata"] == {"ok": True, "changed": False}
    assert any(
        "not currently banned" in m for m in interaction.followup.messages
    )


def test_unban_refused_when_blocked(monkeypatch) -> None:
    records = _install_unban_fakes(
        monkeypatch,
        blockers=["You do not have the Discord permission required for unban."],
    )
    view = _view()
    guild, unbans = _ban_guild(banned=True)
    interaction = _interaction(guild)
    asyncio.run(_button(view, "Unban").callback(interaction))

    assert unbans == []
    assert records == []
    sent = interaction.response.messages + interaction.followup.messages
    assert any("Unban blocked" in m for m in sent)


def test_unban_blockers_check_ban_permission_for_actor_and_bot() -> None:
    guild = SimpleNamespace(
        id=777,
        owner_id=999,
        me=SimpleNamespace(
            id=555, guild_permissions=discord.Permissions(ban_members=True)
        ),
    )
    staff = SimpleNamespace(
        id=7, guild_permissions=discord.Permissions(ban_members=True)
    )
    plain = SimpleNamespace(id=8, guild_permissions=discord.Permissions())

    assert common.unban_blockers(guild, staff, 42) == []
    actor_blockers = common.unban_blockers(guild, plain, 42)
    assert any("permission required for unban" in b for b in actor_blockers)

    guild.me = SimpleNamespace(id=555, guild_permissions=discord.Permissions())
    bot_blockers = common.unban_blockers(guild, staff, 42)
    assert any("Dank Shield is missing" in b for b in bot_blockers)

    assert common.unban_blockers(guild, staff, 999) != []  # server owner
    guild.me = None
    assert common.unban_blockers(guild, staff, 42) != []
