"""LFG Now: 4-hour role lease — grant, expiry, restart survival, manual removal."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import community_lfg_now as lfg

GID = 1514374173517152418
UID = 555555555555555555
RID = 666666666666666666
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)


class FakeRole:
    def __init__(self, role_id=RID, name="LFG Now", position=5, **perms):
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = False
        defaults = dict(
            administrator=False, manage_guild=False, manage_roles=False,
            manage_channels=False, manage_messages=False, ban_members=False,
            kick_members=False, moderate_members=False, mention_everyone=False,
            manage_webhooks=False, view_audit_log=False,
        )
        defaults.update(perms)
        self.permissions = SimpleNamespace(**defaults)

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position


class FakeMember:
    def __init__(self, user_id=UID):
        self.id = user_id
        self.bot = False
        self.roles = []

    async def add_roles(self, role, **kwargs):
        if role not in self.roles:
            self.roles.append(role)

    async def remove_roles(self, role, **kwargs):
        if role in self.roles:
            self.roles.remove(role)


class FakeNotFound(Exception):
    pass


class FakeGuild:
    def __init__(self, role):
        self.id = GID
        self.roles = [role] if role else []
        self.members = {}
        top = FakeRole(role_id=999, name="BotTop", position=50)
        self.me = SimpleNamespace(
            id=444444444444444444, top_role=top,
            guild_permissions=SimpleNamespace(manage_roles=True, administrator=False),
        )

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == role_id), None)

    def get_member(self, user_id):
        return self.members.get(user_id)

    async def fetch_member(self, user_id):
        raise FakeNotFound("unknown member")


class Store:
    """In-memory guild-config store with the real CAS semantics."""

    def __init__(self):
        self.data: dict[int, dict] = {}

    async def get(self, guild_id, **kwargs):
        return copy.deepcopy(self.data.get(int(guild_id), {}))

    async def cas(self, guild_id, key, *, expected, value, source=""):
        cfg = self.data.setdefault(int(guild_id), {})
        if cfg.get(key) != expected:
            return False, copy.deepcopy(cfg)
        if value is None:
            cfg.pop(key, None)
        else:
            cfg[key] = copy.deepcopy(value)
        return True, copy.deepcopy(cfg)


@pytest.fixture()
def wired(monkeypatch):
    store = Store()
    monkeypatch.setattr(lfg, "get_guild_config", store.get)
    monkeypatch.setattr(lfg, "compare_and_swap_guild_config_key", store.cas)
    monkeypatch.setattr(lfg, "discord", SimpleNamespace(
        Role=FakeRole, Forbidden=discord.Forbidden,
        HTTPException=discord.HTTPException, NotFound=FakeNotFound,
    ))
    role = FakeRole()
    guild = FakeGuild(role)
    member = FakeMember()
    guild.members[UID] = member
    return store, guild, member, role


def run(coro):
    return asyncio.run(coro)


def test_grant_saves_lease_then_role_with_4h_expiry(wired):
    store, guild, member, role = wired
    expires = run(lfg.grant_lfg_now(guild, member, now=NOW))
    assert expires == NOW + timedelta(hours=4)
    assert role in member.roles
    lease = run(lfg.member_lease(GID, UID))
    assert lease == {"role_id": RID, "expires_at": NOW + timedelta(hours=4)}


def test_restart_survival_lease_lives_in_config_not_memory(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    # A restarted bot has no in-process state: the lease is read back purely
    # from the persisted guild config, and reconcile still removes the role.
    counts = run(lfg.reconcile_guild(None, guild, now=NOW + timedelta(hours=4, seconds=1)))
    assert counts["expired_removed"] == 1
    assert role not in member.roles
    assert run(lfg.member_lease(GID, UID)) is None


def test_not_yet_expired_lease_is_untouched(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    counts = run(lfg.reconcile_guild(None, guild, now=NOW + timedelta(hours=3, minutes=59)))
    assert counts == {"expired_removed": 0, "stale_cleared": 0, "held": 0}
    assert role in member.roles
    assert run(lfg.member_lease(GID, UID)) is not None


def test_manual_removal_cancels_expiry(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    member.roles.remove(role)  # staff/member removed it by hand
    counts = run(lfg.reconcile_guild(None, guild, now=NOW + timedelta(hours=1)))
    assert counts["stale_cleared"] == 1
    assert run(lfg.member_lease(GID, UID)) is None
    # And a later pass never re-grants or errors.
    counts = run(lfg.reconcile_guild(None, guild, now=NOW + timedelta(hours=5)))
    assert counts == {"expired_removed": 0, "stale_cleared": 0, "held": 0}
    assert role not in member.roles


def test_revoke_removes_role_and_lease(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    assert run(lfg.revoke_lfg_now(guild, member)) is True
    assert role not in member.roles
    assert run(lfg.member_lease(GID, UID)) is None


def test_regrant_extends_expiry(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    later = NOW + timedelta(hours=2)
    expires = run(lfg.grant_lfg_now(guild, member, now=later))
    assert expires == later + timedelta(hours=4)


def test_configured_role_id_wins_over_name(wired):
    store, guild, member, role = wired
    other = FakeRole(role_id=RID + 1, name="Something Else")
    guild.roles.append(other)
    store.data[GID] = {lfg.SETTINGS_KEY: {"role_id": str(RID + 1), "enabled": True}}
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    assert other in member.roles and role not in member.roles


def test_disabled_setting_blocks_grant(wired):
    store, guild, member, role = wired
    store.data[GID] = {lfg.SETTINGS_KEY: {"enabled": False}}
    with pytest.raises(lfg.LFGNowError):
        run(lfg.grant_lfg_now(guild, member, now=NOW))
    assert role not in member.roles


def test_dangerous_role_is_refused(wired):
    store, guild, member, role = wired
    role.permissions.administrator = True
    with pytest.raises(lfg.LFGNowError):
        run(lfg.grant_lfg_now(guild, member, now=NOW))
    assert run(lfg.member_lease(GID, UID)) is None


def test_missing_role_is_a_clean_error(wired):
    store, guild, member, role = wired
    guild.roles = []
    with pytest.raises(lfg.LFGNowError):
        run(lfg.grant_lfg_now(guild, member, now=NOW))


def test_member_who_left_clears_lease(wired):
    store, guild, member, role = wired
    run(lfg.grant_lfg_now(guild, member, now=NOW))
    guild.members = {}
    counts = run(lfg.reconcile_guild(None, guild, now=NOW + timedelta(hours=1)))
    assert counts["stale_cleared"] == 1
    assert run(lfg.member_lease(GID, UID)) is None


def test_parse_leases_drops_malformed_rows():
    cfg = {lfg.LEASES_KEY: {"leases": {
        str(UID): {"role_id": str(RID), "expires_at": NOW.isoformat()},
        "junk": {"role_id": "x", "expires_at": "not-a-date"},
        "123": "nope",
    }}}
    leases = lfg.parse_leases(cfg)
    assert list(leases) == [UID]
    assert lfg.due_user_ids(leases, NOW) == [UID]
    assert lfg.due_user_ids(leases, NOW - timedelta(seconds=1)) == []
