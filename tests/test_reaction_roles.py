"""Unit tests for Reaction Roles (G9): service parsing/decisions and
the raw-reaction runtime's grant/remove behaviour.

The runtime tests use plain fakes for guild/member/role and stub only
the data layer (``get_guild_config``), the same seam the panel tests
use — the decision and hierarchy code under test is the real code.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from stoney_verify import reaction_roles_runtime as runtime
from stoney_verify.reaction_roles_service import (
    MAX_BINDINGS_PER_GUILD,
    ReactionRoleBinding,
    add_binding,
    bindings_from_config,
    bindings_payload,
    emoji_key,
    find_binding,
    hierarchy_block_reason,
    lock_satisfied,
    parse_message_ref,
    parse_role_id,
    remove_binding,
)

GUILD_ID = 1514374173517152418
MESSAGE_ID = 123456789012345678


def _binding(**kwargs) -> ReactionRoleBinding:
    base = dict(message_id=MESSAGE_ID, channel_id=555, emoji="✅", role_id=10)
    base.update(kwargs)
    return ReactionRoleBinding(**base)


# ---------------------------------------------------------------------------
# Service: parsing
# ---------------------------------------------------------------------------

def test_parse_message_ref_link_and_bare_id():
    link = f"https://discord.com/channels/{GUILD_ID}/555/{MESSAGE_ID}"
    assert parse_message_ref(link) == (MESSAGE_ID, 555)
    assert parse_message_ref(str(MESSAGE_ID)) == (MESSAGE_ID, 0)
    assert parse_message_ref("not a link") == (0, 0)
    assert parse_message_ref("") == (0, 0)


def test_parse_role_id_forms():
    assert parse_role_id("123") == 123
    assert parse_role_id("<@&123>") == 123
    assert parse_role_id("") == 0
    assert parse_role_id("abc") is None


def test_emoji_key_unicode_and_custom():
    assert emoji_key("✅") == "✅"
    assert emoji_key("<:wave:987654321>") == "custom:987654321"
    assert emoji_key("<a:wave:987654321>") == "custom:987654321"
    assert emoji_key(SimpleNamespace(id=987654321)) == "custom:987654321"
    assert emoji_key("") == ""


def test_config_roundtrip_and_find():
    bindings = [_binding(), _binding(emoji="🔥", role_id=11)]
    config = {"reaction_roles_v1": bindings_payload(bindings)}
    loaded = bindings_from_config(config)
    assert loaded == bindings
    assert find_binding(loaded, MESSAGE_ID, "🔥").role_id == 11
    assert find_binding(loaded, MESSAGE_ID, "⭐") is None
    assert bindings_from_config({}) == []
    assert bindings_from_config(None) == []


def test_add_binding_replaces_same_message_and_emoji():
    bindings = [_binding(role_id=10)]
    updated, error = add_binding(bindings, _binding(role_id=42))
    assert error == ""
    assert len(updated) == 1 and updated[0].role_id == 42


def test_add_binding_cap_and_replace_at_cap():
    bindings = [
        _binding(message_id=MESSAGE_ID + i, emoji="✅", role_id=10 + i)
        for i in range(MAX_BINDINGS_PER_GUILD)
    ]
    updated, error = add_binding(bindings, _binding(message_id=999999999999999999, role_id=1))
    assert error == "cap" and len(updated) == MAX_BINDINGS_PER_GUILD
    # Replacing an existing binding at the cap is still allowed.
    updated, error = add_binding(bindings, _binding(message_id=MESSAGE_ID, role_id=77))
    assert error == "" and len(updated) == MAX_BINDINGS_PER_GUILD
    replaced = [b for b in updated if b.message_id == MESSAGE_ID]
    assert len(replaced) == 1 and replaced[0].role_id == 77


def test_add_binding_propagates_message_options():
    bindings = [_binding(emoji="✅", role_id=10)]
    updated, error = add_binding(
        bindings, _binding(emoji="🔥", role_id=11, unique=True, lock_role_id=99)
    )
    assert error == ""
    assert all(b.unique and b.lock_role_id == 99 for b in updated)


def test_remove_binding():
    bindings = [_binding(), _binding(emoji="🔥", role_id=11)]
    updated, removed = remove_binding(bindings, MESSAGE_ID, "✅")
    assert removed and len(updated) == 1
    updated, removed = remove_binding(bindings, MESSAGE_ID, "⭐")
    assert not removed and len(updated) == 2


def test_hierarchy_block_reason_is_strict():
    assert hierarchy_block_reason(role_managed=True, role_position=1, bot_top_position=10) == "managed"
    assert hierarchy_block_reason(role_managed=False, role_position=10, bot_top_position=10) == "hierarchy"
    assert hierarchy_block_reason(role_managed=False, role_position=11, bot_top_position=10) == "hierarchy"
    assert hierarchy_block_reason(role_managed=False, role_position=9, bot_top_position=10) == ""


def test_lock_satisfied():
    assert lock_satisfied(set(), _binding(lock_role_id=0))
    assert lock_satisfied({99}, _binding(lock_role_id=99))
    assert not lock_satisfied({1, 2}, _binding(lock_role_id=99))


# ---------------------------------------------------------------------------
# Runtime: grant / remove decisions with fakes
# ---------------------------------------------------------------------------

class _Member:
    def __init__(self, role_ids=(), *, bot=False):
        self.id = 777
        self.bot = bot
        self.roles = [SimpleNamespace(id=r) for r in role_ids]
        self.added: list[int] = []
        self.removed: list[int] = []

    async def add_roles(self, role, reason=None):
        self.added.append(int(role.id))
        self.roles.append(SimpleNamespace(id=int(role.id)))

    async def remove_roles(self, role, reason=None):
        self.removed.append(int(role.id))
        self.roles = [r for r in self.roles if int(r.id) != int(role.id)]


def _setup(bindings, *, member, role_positions=None, bot_top=10):
    roles = {}
    for binding in bindings:
        position, managed = (role_positions or {}).get(
            int(binding.role_id), (1, False)
        )
        roles[int(binding.role_id)] = SimpleNamespace(
            id=int(binding.role_id), position=position, managed=managed,
            name=f"role{binding.role_id}", mention=f"<@&{binding.role_id}>",
        )
    guild = SimpleNamespace(
        id=GUILD_ID,
        me=SimpleNamespace(top_role=SimpleNamespace(position=bot_top)),
        get_role=lambda role_id: roles.get(int(role_id)),
        get_member=lambda user_id: member,
    )
    bot = SimpleNamespace(get_guild=lambda guild_id: guild)
    config = {"reaction_roles_v1": bindings_payload(bindings)}
    payload = SimpleNamespace(
        guild_id=GUILD_ID, message_id=MESSAGE_ID, channel_id=555,
        user_id=777, emoji="✅", member=member,
    )
    return bot, payload, config


def _run(bot, payload, config, *, added):
    async def go():
        with patch.object(runtime, "get_guild_config", new=AsyncMock(return_value=config)):
            return await runtime.apply_reaction_role(bot, payload, added=added)
    return asyncio.run(go())


def test_react_add_grants_role():
    member = _Member()
    bot, payload, config = _setup([_binding()], member=member)
    assert _run(bot, payload, config, added=True) == "grant"
    assert member.added == [10]


def test_react_remove_removes_role():
    member = _Member(role_ids=(10,))
    bot, payload, config = _setup([_binding()], member=member)
    assert _run(bot, payload, config, added=False) == "remove"
    assert member.removed == [10]


def test_react_add_when_already_held_is_noop():
    member = _Member(role_ids=(10,))
    bot, payload, config = _setup([_binding()], member=member)
    assert _run(bot, payload, config, added=True) == "skip:already_has"
    assert member.added == []


def test_unique_mode_removes_other_roles_from_same_message():
    bindings = [
        _binding(emoji="✅", role_id=10, unique=True),
        _binding(emoji="🔥", role_id=11, unique=True),
    ]
    member = _Member(role_ids=(11,))
    bot, payload, config = _setup(bindings, member=member)
    assert _run(bot, payload, config, added=True) == "grant"
    assert member.removed == [11] and member.added == [10]


def test_lock_role_blocks_and_allows():
    bindings = [_binding(lock_role_id=99)]
    member = _Member()
    bot, payload, config = _setup(bindings, member=member)
    assert _run(bot, payload, config, added=True) == "skip:locked"
    assert member.added == []
    member2 = _Member(role_ids=(99,))
    bot, payload, config = _setup(bindings, member=member2)
    payload.member = member2
    assert _run(bot, payload, config, added=True) == "grant"


def test_lock_role_does_not_block_giving_role_back():
    bindings = [_binding(lock_role_id=99)]
    member = _Member(role_ids=(10,))  # holds the role, not the lock role
    bot, payload, config = _setup(bindings, member=member)
    assert _run(bot, payload, config, added=False) == "remove"


def test_hierarchy_refusal_at_and_above_bot_top():
    member = _Member()
    bot, payload, config = _setup([_binding()], member=member, role_positions={10: (10, False)})
    assert _run(bot, payload, config, added=True) == "skip:hierarchy"
    assert member.added == []


def test_managed_role_refusal():
    member = _Member()
    bot, payload, config = _setup([_binding()], member=member, role_positions={10: (1, True)})
    assert _run(bot, payload, config, added=True) == "skip:managed"
    assert member.added == []


def test_bot_member_ignored():
    member = _Member(bot=True)
    bot, payload, config = _setup([_binding()], member=member)
    assert _run(bot, payload, config, added=True) == "skip:bot"
    assert member.added == []


def test_dm_ignored():
    member = _Member()
    bot, payload, config = _setup([_binding()], member=member)
    payload.guild_id = None
    assert _run(bot, payload, config, added=True) == "skip:dm"


def test_unbound_emoji_and_deleted_role_are_inert():
    member = _Member()
    bot, payload, config = _setup([_binding()], member=member)
    payload.emoji = "⭐"
    assert _run(bot, payload, config, added=True) == "skip:no_binding"
    payload.emoji = "✅"
    bot2, payload2, config2 = _setup([_binding(role_id=4242)], member=member)
    # role 4242 exists in the fake map; simulate deletion by emptying it
    bot2.get_guild(GUILD_ID).get_role = lambda role_id: None
    assert _run(bot2, payload2, config2, added=True) == "skip:role_gone"
