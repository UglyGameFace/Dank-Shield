"""Clickable usernames in member lists (owner follow-up, 2026-12-31).

The owner's screenshot of "This Week's XP Race" showed every row as
"Member 629459300854661120 — 100 XP" — raw IDs, because the board
fell back to the ID whenever the member was not in cache. His order:
"need to be clickable usernames."

The fix: member lists name people with mention markup (<@id>),
which Discord renders as the username, tappable to the profile,
cache or no cache. Every surface that posts or shows these lists
sends with user pings suppressed, so people are named, never pinged.

Audit of the programme's member-facing lists (2026-12-31):
- Weekly XP race + last week's winners (levels panel) — FIXED here.
- All-time levels leaderboard (levels panel) — FIXED here.
- Weekly winners channel post (voice runtime) — FIXED here; its
  send already used AllowedMentions.none().
- Analytics Top Members / voice top member — already <@id>.
- Starboard per-member stats — already <@id>.
- Giveaway winners — already <@id> (verified, unchanged).
- Economy — has no member leaderboard/balance list to fix.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import leveling_service as svc
from stoney_verify import voice_activity_runtime as var
from stoney_verify.commands_ext import public_leveling as lpanel

GUILD_ID = 1514374173517152418
ROWS_WEEK = [
    {"user_id": 629459300854661120, "xp_gained": 100, "rank": 1},
    {"user_id": 1006376700818509844, "xp_gained": 68, "rank": 2},
]


def _guild_no_cache():
    # The screenshot's condition: nobody resolves from cache.
    return SimpleNamespace(name="The 420 Lobby", get_member=lambda _uid: None)


def test_weekly_race_rows_are_mentions_never_member_ids():
    embed = lpanel._weekly_embed(_guild_no_cache(), ROWS_WEEK, ROWS_WEEK[:1])
    assert "<@629459300854661120>" in embed.description
    assert "<@1006376700818509844>" in embed.description
    assert "Member 629459300854661120" not in embed.description
    assert "Member " not in embed.description
    winners = embed.fields[0].value
    assert "<@629459300854661120>" in winners and "Member " not in winners


def test_levels_leaderboard_rows_are_mentions_never_member_ids():
    rows = [
        {"user_id": 629459300854661120, "level": 12, "xp": 4321, "rank": 1},
        {"user_id": 42, "level": 3, "xp": 90, "rank": 2},
    ]
    embed = lpanel._leaderboard_embed(_guild_no_cache(), rows)
    assert "<@629459300854661120>" in embed.description
    assert "<@42>" in embed.description
    assert "Member " not in embed.description


def test_levels_panel_reply_suppresses_user_pings():
    async def run():
        interaction = SimpleNamespace(
            response=SimpleNamespace(
                is_done=lambda: False, send_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await lpanel._reply(interaction, None, embed=lpanel._weekly_embed(_guild_no_cache(), ROWS_WEEK, []))
        payload = interaction.response.send_message.await_args.kwargs
        mentions = payload["allowed_mentions"]
        assert mentions.everyone is False and mentions.users is False and mentions.roles is False
        assert payload["ephemeral"] is True
    asyncio.run(run())


def test_weekly_winners_post_uses_mentions_and_suppresses_pings():
    async def run():
        channel = SimpleNamespace(id=555, send=AsyncMock())
        guild = SimpleNamespace(
            id=GUILD_ID, name="The 420 Lobby",
            get_channel=lambda _cid: channel, get_member=lambda _uid: None,
        )
        bot = SimpleNamespace(get_guild=lambda _gid: guild)
        settings = svc.LevelingSettings(enabled=True, announce_mode="custom", announce_channel_id=555)
        with patch.object(var, "weekly_post_guilds", new=AsyncMock(return_value=[GUILD_ID])), \
                patch.object(var, "get_guild_config", new=AsyncMock(return_value={})), \
                patch.object(var, "settings_from_config", new=lambda _cfg: settings), \
                patch.object(var, "weekly_leaderboard", new=AsyncMock(return_value=ROWS_WEEK)), \
                patch.object(var, "claim_weekly_post", new=AsyncMock(return_value=True)):
            await var._post_weekly_winners(bot)
        channel.send.assert_awaited_once()
        content = channel.send.await_args.args[0]
        mentions = channel.send.await_args.kwargs["allowed_mentions"]
        assert "<@629459300854661120>" in content
        assert "Member " not in content
        assert isinstance(mentions, discord.AllowedMentions)
        assert mentions.everyone is False and mentions.users is False and mentions.roles is False
    asyncio.run(run())
