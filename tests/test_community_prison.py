"""Prison segregation: imprison/release, snapshot restore, timer, rejoin,
voice enforcement, hierarchy guards, channel-create deny, voice-safety
exclusion."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import community_prison as prison
from stoney_verify import voice_safety_coverage as coverage

GID = 1514374173517152418
UID = 555555555555555555
ACTOR_ID = 444444444444444444
PRISON_ROLE_ID = 777777777777777777
PRISON_CHANNEL_ID = 888888888888888888
PRISON_CATEGORY_ID = 999999999999999999
MODLOG_ID = 111111111111111111
VERIFIED_ID = 1514374903938154526
GAME_ROLE_ID = 222222222222222222
NOW = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)


def _perms(**overrides):
    defaults = dict(
        administrator=False, manage_guild=False, manage_roles=False,
        manage_channels=False, manage_messages=False, ban_members=False,
        kick_members=False, moderate_members=False, mention_everyone=False,
        manage_webhooks=False, view_audit_log=False,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class FakeRole:
    def __init__(self, role_id, name="Role", position=5, managed=False, **perms):
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self.permissions = _perms(**perms)

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __le__(self, other):
        return self.position <= other.position

    def __gt__(self, other):
        return self.position > other.position

    def __ge__(self, other):
        return self.position >= other.position

    def __repr__(self):
        return f"<FakeRole {self.name} {self.id}>"


class FakeVoiceChannel:
    def __init__(self, channel_id, name="vc"):
        self.id = channel_id
        self.name = name
        self.members = []

    def __repr__(self):
        return f"<FakeVoiceChannel {self.id}>"


class FakeTextChannel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.sent = []

    async def send(self, embed=None, view=None, allowed_mentions=None):
        message = SimpleNamespace(id=313131313131313131 + len(self.sent), embed=embed, view=view)
        self.sent.append(message)
        return message


class FakeMember:
    def __init__(self, user_id=UID, guild=None, roles=(), voice_channel=None, bot=False):
        self.id = user_id
        self.bot = bot
        self.guild = guild
        self.roles = list(roles)
        self.voice = SimpleNamespace(channel=voice_channel) if voice_channel else None
        self.moves = []
        self.timed_out_until = None
        self.top_role = max(roles, key=lambda r: r.position) if roles else FakeRole(0, "@everyone", position=0)

    async def add_roles(self, *roles, **kwargs):
        for role in roles:
            if role not in self.roles:
                self.roles.append(role)

    async def remove_roles(self, *roles, **kwargs):
        for role in roles:
            if role in self.roles:
                self.roles.remove(role)

    async def move_to(self, channel, **kwargs):
        self.moves.append(channel)
        self.voice = SimpleNamespace(channel=channel)


class FakeNotFound(Exception):
    pass


class FakeGuild:
    def __init__(self):
        self.id = GID
        self.owner_id = 999000111222333
        self.prison_role = FakeRole(PRISON_ROLE_ID, "Prison", position=3)
        self.verified = FakeRole(VERIFIED_ID, "Verified", position=20)
        self.game = FakeRole(GAME_ROLE_ID, "Game: Minecraft", position=10)
        self.roles = [self.prison_role, self.verified, self.game]
        self.prison_channel = FakeVoiceChannel(PRISON_CHANNEL_ID, "prison")
        self.lounge = FakeVoiceChannel(121212121212121212, "lounge")
        self.modlog = FakeTextChannel(MODLOG_ID)
        self.channels = {
            PRISON_CHANNEL_ID: self.prison_channel,
            121212121212121212: self.lounge,
            MODLOG_ID: self.modlog,
        }
        self.members = {}
        top = FakeRole(424242424242424242, "BotTop", position=100)
        self.me = SimpleNamespace(
            id=313131313131313131, top_role=top,
            guild_permissions=SimpleNamespace(manage_roles=True, administrator=False),
        )

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == int(role_id)), None)

    def get_channel(self, channel_id):
        return self.channels.get(int(channel_id))

    def get_member(self, user_id):
        return self.members.get(int(user_id))

    async def fetch_member(self, user_id):
        member = self.members.get(int(user_id))
        if member is None:
            raise FakeNotFound("unknown member")
        return member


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
    store.data[GID] = {
        prison.SETTINGS_KEY: {
            "enabled": True,
            "role_id": str(PRISON_ROLE_ID),
            "channel_id": str(PRISON_CHANNEL_ID),
            "category_id": str(PRISON_CATEGORY_ID),
        }
    }
    monkeypatch.setattr(prison, "get_guild_config", store.get)
    monkeypatch.setattr(prison, "compare_and_swap_guild_config_key", store.cas)

    async def fake_modlog_id(guild_id):
        return MODLOG_ID
    monkeypatch.setattr(prison, "get_modlog_channel_id", fake_modlog_id)

    guild = FakeGuild()
    member = FakeMember(guild=guild, roles=[guild.verified, guild.game], voice_channel=guild.lounge)
    guild.members[UID] = member
    return store, guild, member


def run(coro):
    return asyncio.run(coro)


def role_ids(member):
    return sorted(r.id for r in member.roles)


# ---------------------------------------------------------------------------
# Imprison
# ---------------------------------------------------------------------------

def test_imprison_snapshots_strips_and_moves(wired):
    store, guild, member = wired
    record = run(prison.imprison_member(
        guild, member, actor_id=ACTOR_ID, actor_label="Mod",
        reason="Raid spam", duration_seconds=3600, now=NOW,
    ))
    # Snapshot holds the pre-prison roles, not the stripped set.
    assert sorted(record["role_ids"]) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    assert record["voice_channel_id"] == guild.lounge.id
    assert record["expires_at"] == NOW + timedelta(hours=1)
    # Member now holds ONLY the prison role and sits in the prison channel.
    assert role_ids(member) == [PRISON_ROLE_ID]
    assert member.voice.channel is guild.prison_channel
    # Record persisted in config (restart-safe), not just returned.
    stored = run(prison.member_record(GID, UID))
    assert stored is not None and stored["reason"] == "Raid spam"


def test_imprison_until_lifted_has_no_expiry(wired):
    store, guild, member = wired
    record = run(prison.imprison_member(
        guild, member, actor_label="Mod", reason="Manual", duration_seconds=None, now=NOW,
    ))
    assert record["expires_at"] is None


def test_reimprison_keeps_original_snapshot(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="First",
                               duration_seconds=900, now=NOW))
    assert role_ids(member) == [PRISON_ROLE_ID]
    record = run(prison.imprison_member(
        guild, member, actor_label="Admin", reason="Extended",
        duration_seconds=24 * 3600, now=NOW + timedelta(minutes=5),
    ))
    # The snapshot still names the ORIGINAL roles — release must restore them.
    assert sorted(record["role_ids"]) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    assert record["reason"] == "Extended"
    assert record["expires_at"] == NOW + timedelta(minutes=5) + timedelta(hours=24)
    assert record["imprisoned_at"] == NOW


def test_imprison_posts_modlog_record_with_release_button(wired):
    store, guild, member = wired

    class FakeBot:
        def __init__(self):
            self.views = []

        def add_view(self, view, message_id=None):
            self.views.append((view, message_id))

    bot = FakeBot()
    run(prison.imprison_member(
        guild, member, actor_label="Mod", reason="Spam",
        duration_seconds=3600, bot=bot, now=NOW,
    ))
    assert len(guild.modlog.sent) == 1
    sent = guild.modlog.sent[0]
    assert isinstance(sent.view, prison.PrisonReleaseView)
    assert bot.views and bot.views[0][1] == sent.id
    stored = run(prison.member_record(GID, UID))
    assert stored["modlog_message_id"] == sent.id


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

def _actor(guild, top_position=50, user_id=ACTOR_ID):
    top = FakeRole(606060606060606060, "ModTop", position=top_position)
    return SimpleNamespace(id=user_id, top_role=top)


def test_guard_blocks_bots_owner_self_and_hierarchy(wired):
    store, guild, member = wired
    actor = _actor(guild)
    bot_target = FakeMember(user_id=123, guild=guild, bot=True)
    assert "Bots" in prison.check_imprison_guards(guild, actor, bot_target)
    owner_target = FakeMember(user_id=guild.owner_id, guild=guild)
    assert "owner" in prison.check_imprison_guards(guild, actor, owner_target)
    assert "yourself" in prison.check_imprison_guards(guild, _actor(guild, user_id=UID), member)
    # Equal/higher target blocks a non-owner actor.
    member_with_top = FakeMember(user_id=778, guild=guild, roles=[])
    member_with_top.top_role = FakeRole(626262626262626262, "Top", position=60)
    assert "equal or higher" in prison.check_imprison_guards(guild, actor, member_with_top)
    # A normal target passes.
    assert prison.check_imprison_guards(guild, actor, member) is None


def test_resolve_duration_choices():
    assert prison.resolve_duration("15m") == 900
    assert prison.resolve_duration("1h") == 3600
    assert prison.resolve_duration("6h") == 21600
    assert prison.resolve_duration("24h") == 86400
    assert prison.resolve_duration("until_lifted") is None
    assert prison.resolve_duration("custom", 45) == 2700
    with pytest.raises(prison.PrisonError):
        prison.resolve_duration("custom", 0)
    with pytest.raises(prison.PrisonError):
        prison.resolve_duration("bogus")


# ---------------------------------------------------------------------------
# Release
# ---------------------------------------------------------------------------

def test_release_restores_snapshot_and_clears_record(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    assert role_ids(member) == [PRISON_ROLE_ID]
    summary = run(prison.release_member(guild, UID, actor_label="Admin", reason="Appeal accepted"))
    assert summary is not None
    assert sorted(summary["restored_role_ids"]) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    assert summary["discrepancies"] == []
    assert role_ids(member) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    # Member was sitting in prison; release moves them back to the lounge.
    assert member.voice.channel is guild.lounge
    assert run(prison.member_record(GID, UID)) is None


def test_release_reports_deleted_role_as_discrepancy(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    guild.roles.remove(guild.game)  # role deleted while imprisoned
    summary = run(prison.release_member(guild, UID, actor_label="Admin", reason="Time served"))
    assert summary["restored_role_ids"] == [VERIFIED_ID]
    assert any(str(GAME_ROLE_ID) in line for line in summary["discrepancies"])
    assert run(prison.member_record(GID, UID)) is None


def test_release_without_record_is_none(wired):
    store, guild, member = wired
    assert run(prison.release_member(guild, UID, actor_label="Admin", reason="n/a")) is None


# ---------------------------------------------------------------------------
# Worker reconcile: timer, manual removal, re-strip, away members
# ---------------------------------------------------------------------------

def test_timer_auto_release_restores_roles(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=900, now=NOW))
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=16)))
    assert counts["auto_released"] == 1
    assert role_ids(member) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    assert run(prison.member_record(GID, UID)) is None


def test_unexpired_record_untouched_by_worker(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=3600, now=NOW))
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=30)))
    assert counts["auto_released"] == 0
    assert role_ids(member) == [PRISON_ROLE_ID]
    assert run(prison.member_record(GID, UID)) is not None


def test_manual_role_removal_is_healed_as_release(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    member.roles.remove(guild.prison_role)  # staff removed it by hand
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=5)))
    assert counts["manual_release_healed"] == 1
    assert role_ids(member) == sorted([VERIFIED_ID, GAME_ROLE_ID])
    assert run(prison.member_record(GID, UID)) is None


def test_worker_restrips_roles_regranted_during_sentence(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    member.roles.append(guild.game)  # some other system re-granted a role
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=5)))
    assert counts["restripped"] == 1
    assert role_ids(member) == [PRISON_ROLE_ID]


def test_record_survives_leave_until_expiry_then_clears(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=900, now=NOW))
    del guild.members[UID]  # member left the server
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=5)))
    assert counts["held"] == 1  # unexpired: record kept for rejoin
    assert run(prison.member_record(GID, UID)) is not None
    counts = run(prison.reconcile_guild(None, guild, now=NOW + timedelta(minutes=16)))
    assert counts["expired_away_cleared"] == 1
    assert run(prison.member_record(GID, UID)) is None


# ---------------------------------------------------------------------------
# Rejoin + voice enforcement
# ---------------------------------------------------------------------------

def test_rejoin_reapplies_segregation(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    # Member leaves (roles dropped by Discord) and rejoins with fresh roles.
    rejoined = FakeMember(guild=guild, roles=[guild.verified])
    guild.members[UID] = rejoined
    assert run(prison.handle_member_join(rejoined)) is True
    assert role_ids(rejoined) == [PRISON_ROLE_ID]


def test_rejoin_with_expired_record_clears_without_stripping(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=60, now=NOW - timedelta(hours=2)))
    rejoined = FakeMember(guild=guild, roles=[guild.verified])
    guild.members[UID] = rejoined
    assert run(prison.handle_member_join(rejoined)) is False
    assert role_ids(rejoined) == [VERIFIED_ID]  # normal verification flow untouched
    assert run(prison.member_record(GID, UID)) is None


def test_voice_enforcement_moves_escapee_back(wired):
    store, guild, member = wired
    run(prison.imprison_member(guild, member, actor_label="Mod", reason="Spam",
                               duration_seconds=None, now=NOW))
    # They surface in the lounge (e.g. moved by a glitch or rejoined voice).
    member.voice = SimpleNamespace(channel=guild.lounge)
    before = SimpleNamespace(channel=guild.prison_channel)
    after = SimpleNamespace(channel=guild.lounge)
    assert run(prison.enforce_voice_state(member, before, after)) is True
    assert member.voice.channel is guild.prison_channel
    # Already in prison: no move (loop-safe).
    before = SimpleNamespace(channel=guild.lounge)
    after = SimpleNamespace(channel=guild.prison_channel)
    assert run(prison.enforce_voice_state(member, before, after)) is False
    # Disconnect: nothing to enforce, role still segregates them.
    after = SimpleNamespace(channel=None)
    assert run(prison.enforce_voice_state(member, before, after)) is False


def test_voice_enforcement_ignores_members_without_records(wired):
    store, guild, member = wired
    before = SimpleNamespace(channel=None)
    after = SimpleNamespace(channel=guild.lounge)
    assert run(prison.enforce_voice_state(member, before, after)) is False
    assert member.moves == []


# ---------------------------------------------------------------------------
# Channel-create deny + voice-safety exclusion
# ---------------------------------------------------------------------------

class FakeNewChannel:
    def __init__(self, channel_id, guild):
        self.id = channel_id
        self.guild = guild
        self.permission_calls = []

    async def set_permissions(self, target, **kwargs):
        self.permission_calls.append((target, kwargs))
        return None


def test_channel_create_gets_prison_deny(wired):
    store, guild, member = wired
    new_channel = FakeNewChannel(135135135135135135, guild)
    assert run(prison.handle_channel_create(new_channel)) is True
    assert new_channel.permission_calls
    target, kwargs = new_channel.permission_calls[0]
    assert target is guild.prison_role
    assert kwargs["view_channel"] is False
    # The prison channel and its category are exempt.
    own = FakeNewChannel(PRISON_CHANNEL_ID, guild)
    assert run(prison.handle_channel_create(own)) is False
    assert own.permission_calls == []


def test_voice_safety_scope_excludes_prison_channel():
    guild = FakeGuild()

    class FakeVC(discord.VoiceChannel):
        def permissions_for(self, member):
            return SimpleNamespace(view_channel=True, connect=True)

    def make_vc(channel_id):
        channel = object.__new__(FakeVC)
        channel.id = channel_id
        return channel

    prison_vc = make_vc(PRISON_CHANNEL_ID)
    normal_vc = make_vc(121212121212121212)
    guild.channels[PRISON_CHANNEL_ID] = prison_vc
    guild.channels[121212121212121212] = normal_vc
    guild.get_channel = lambda cid: guild.channels.get(int(cid))

    cfg = {
        "voice_safety_voice_channel_id": PRISON_CHANNEL_ID,
        "community_prison_v1": {"channel_id": str(PRISON_CHANNEL_ID)},
    }
    # Even when prison is the configured safety channel, it is out of scope.
    assert coverage.channel_in_scope(guild, cfg, prison_vc) is False
    cfg["voice_safety_voice_channel_id"] = 121212121212121212
    assert coverage.channel_in_scope(guild, cfg, normal_vc) is True
    assert coverage.channel_in_scope(guild, cfg, prison_vc) is False


# ---------------------------------------------------------------------------
# Panel doorway (/mod Moderation Center -> Prison)
# ---------------------------------------------------------------------------

def test_panel_permission_maps_cover_prison():
    from stoney_verify.commands_ext.member_role_browser_common import (
        _actor_permission, _bot_permission,
    )
    plain_actor = SimpleNamespace(guild_permissions=_perms())
    # Staff gate already passed: actor side follows the verify precedent.
    assert _actor_permission(plain_actor, "prison") is True
    assert _actor_permission(plain_actor, "release") is True
    # The bot itself must hold Manage Roles to strip/restore roles.
    bot_no_roles = SimpleNamespace(guild_permissions=_perms())
    bot_with_roles = SimpleNamespace(guild_permissions=_perms(manage_roles=True))
    assert _bot_permission(bot_no_roles, "prison") is False
    assert _bot_permission(bot_with_roles, "prison") is True
    assert _bot_permission(bot_with_roles, "release") is True


def test_resolve_prison_seconds_presets_and_custom():
    from stoney_verify.commands_ext.public_prison_center import resolve_prison_seconds
    assert resolve_prison_seconds("15m", "") == (True, 900, "")
    assert resolve_prison_seconds("1h", "") == (True, 3600, "")
    assert resolve_prison_seconds("24h", "") == (True, 86400, "")
    assert resolve_prison_seconds("until_lifted", "") == (True, None, "")
    assert resolve_prison_seconds("1h", "45") == (True, 2700, "")  # exact minutes win
    ok, _, error = resolve_prison_seconds("1h", "abc")
    assert ok is False and error
    ok, _, error = resolve_prison_seconds("1h", "0")
    assert ok is False and error


def test_prison_member_view_release_button_state():
    from stoney_verify.commands_ext.public_prison_center import PrisonMemberView
    center = SimpleNamespace(rebuild=lambda: None, render_embed=lambda: None)
    view = PrisonMemberView(owner_id=ACTOR_ID, member_id=UID, center=center, record=None)
    release = next(c for c in view.children if getattr(c, "label", None) == "Release")
    assert release.disabled is True
    record = {"imprisoned_at": NOW, "actor_label": "Mod", "reason": "Spam", "expires_at": None}
    view = PrisonMemberView(owner_id=ACTOR_ID, member_id=UID, center=center, record=record)
    release = next(c for c in view.children if getattr(c, "label", None) == "Release")
    assert release.disabled is False
    buttons = [c for c in view.children if hasattr(c, "label")]
    assert len(buttons) <= 9  # mobile panel density limit


def test_mod_center_has_prison_button_within_density_limit():
    from stoney_verify.commands_ext.public_mod_command_center import ModerationCenterView
    view = ModerationCenterView(ACTOR_ID)
    labels = [getattr(c, "label", None) for c in view.children]
    assert "Prison" in labels
    buttons = [c for c in view.children if getattr(c, "label", None)]
    assert len(buttons) <= 9  # mobile panel density limit (was 7, now 8)
