"""Regression tests for the shuffle-bag concurrency race (2026-12-31).

The stress test's S5 scenario measured the defect: both pack draw
sites did load-snapshot -> draw -> save-whole-payload with no lock,
so concurrent draws in one guild read the same snapshot — 20
simultaneous level-up draws produced only 14 distinct messages and
the bag advanced by 1 instead of 20 (VC callouts: 9 distinct flow
layer, 3 of 26 on the real config layer).

These tests drive the REAL draw functions (leveling_runtime.
draw_announcement_text and vc_callouts_runtime.fire_callout) with
genuinely interleaving store fakes (every read/write yields), and
assert the no-repeat promise now holds under concurrency.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from stoney_verify import leveling_runtime
from stoney_verify import leveling_service as lsvc
from stoney_verify.leveling_announce_packs import ANNOUNCE_PACKS
from stoney_verify import vc_callouts_runtime as vc_runtime
from stoney_verify import vc_callouts_service as vsvc
from stoney_verify.vc_callouts_packs import CALLOUT_MESSAGES


# ---------------------------------------------------------------------------
# Leveling pack draws
# ---------------------------------------------------------------------------

def _leveling_store(settings=None):
    store = {
        "config": {
            lsvc.SETTINGS_KEY: lsvc.settings_payload(settings or lsvc.LevelingSettings()),
        },
    }

    async def fake_get(guild_id, **kwargs):
        await asyncio.sleep(0)  # force interleaving between tasks
        return store["config"]

    async def fake_upsert(guild_id, payload):
        await asyncio.sleep(0)
        store["config"] = {**store["config"], **payload}

    return store, fake_get, fake_upsert


def _stored_leveling_settings(store):
    return lsvc.settings_from_config(store["config"])


def test_20_concurrent_leveling_draws_are_all_distinct():
    async def run():
        gid = 990_001
        store, fake_get, fake_upsert = _leveling_store()
        pack_size = len(ANNOUNCE_PACKS["general"][1])
        with patch.object(leveling_runtime, "get_guild_config", new=fake_get), \
                patch.object(leveling_runtime, "upsert_guild_config", new=fake_upsert):
            results = await asyncio.gather(*(
                leveling_runtime.draw_announcement_text(
                    gid, lsvc.LevelingSettings(),
                    user_mention="<@42>", level=5, server_name="Race Guild",
                )
                for _ in range(20)
            ))
        texts = [text for text, _settings in results]
        assert all(texts), "every concurrent draw must produce a message"
        assert len(set(texts)) == 20, (
            f"no-repeat promise broken under concurrency: "
            f"{len(set(texts))} distinct of 20"
        )
        saved = _stored_leveling_settings(store)
        assert len(saved.announce_pack_bag) == pack_size - 20, (
            "the stored bag must advance by exactly the number of draws"
        )
    asyncio.run(run())


def test_concurrent_leveling_draws_across_two_guilds_do_not_contaminate():
    async def run():
        stores = {}
        fakes = {}
        for gid in (990_002, 990_003):
            store, g, u = _leveling_store()
            stores[gid] = store
            fakes[gid] = (g, u)

        async def fake_get(guild_id, **kwargs):
            return await fakes[int(guild_id)][0](guild_id, **kwargs)

        async def fake_upsert(guild_id, payload):
            return await fakes[int(guild_id)][1](guild_id, payload)

        pack_size = len(ANNOUNCE_PACKS["general"][1])
        with patch.object(leveling_runtime, "get_guild_config", new=fake_get), \
                patch.object(leveling_runtime, "upsert_guild_config", new=fake_upsert):
            tasks = []
            for gid in (990_002, 990_003):
                tasks.extend(
                    leveling_runtime.draw_announcement_text(
                        gid, lsvc.LevelingSettings(),
                        user_mention="<@42>", level=5, server_name="Race Guild",
                    )
                    for _ in range(10)
                )
            results = await asyncio.gather(*tasks)
        for half, gid in ((results[:10], 990_002), (results[10:], 990_003)):
            texts = [text for text, _s in half]
            assert len(set(texts)) == 10, f"guild {gid} drew repeats"
            saved = _stored_leveling_settings(stores[gid])
            assert len(saved.announce_pack_bag) == pack_size - 10
    asyncio.run(run())


# ---------------------------------------------------------------------------
# VC callout draws
# ---------------------------------------------------------------------------

class _FakeTextChannel:
    def __init__(self, channel_id):
        self.id = int(channel_id)
        self.send = AsyncMock()

    def sent_texts(self):
        return [call.args[0] for call in self.send.await_args_list]


class _FakeGuild:
    def __init__(self, guild_id, *, name="Race Guild", text_channel=None):
        self.id = int(guild_id)
        self.name = name
        self._text = text_channel

    def get_channel(self, channel_id):
        if self._text is not None and int(channel_id) == self._text.id:
            return self._text
        return None


def _vc_store(settings):
    store = {"config": {vsvc.SETTINGS_KEY: vsvc.settings_payload(settings)}}

    async def fake_get(guild_id, **kwargs):
        await asyncio.sleep(0)  # force interleaving between tasks
        return store["config"]

    async def fake_upsert(guild_id, payload):
        await asyncio.sleep(0)
        store["config"] = {**store["config"], **payload}

    async def fake_modlog(guild_id):
        return 0

    return store, fake_get, fake_upsert, fake_modlog


def test_10_concurrent_callout_fires_are_all_distinct():
    async def run():
        text_id = 555_001
        channel = _FakeTextChannel(text_id)
        guild = _FakeGuild(990_004, text_channel=channel)
        settings = vsvc.VcCalloutSettings(channel_id=text_id)
        store, fake_get, fake_upsert, fake_modlog = _vc_store(settings)
        with patch.object(vc_runtime, "get_guild_config", new=fake_get), \
                patch.object(vc_runtime, "upsert_guild_config", new=fake_upsert), \
                patch.object(vc_runtime, "get_modlog_channel_id", new=fake_modlog):
            outcomes = await asyncio.gather(*(
                vc_runtime.fire_callout(guild, kind="manual", now=1_700_000_000)
                for _ in range(10)
            ))
        assert outcomes == ["posted"] * 10
        texts = channel.sent_texts()
        assert len(texts) == 10
        assert len(set(texts)) == 10, (
            f"no-repeat promise broken under concurrency: "
            f"{len(set(texts))} distinct of 10"
        )
        saved = vsvc.settings_from_config(store["config"])
        assert len(saved.bag) == len(CALLOUT_MESSAGES) - 10, (
            "the stored bag must advance by exactly the number of fires"
        )
    asyncio.run(run())
