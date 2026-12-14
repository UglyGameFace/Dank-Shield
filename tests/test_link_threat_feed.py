from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import link_threat_feed, spam_guard


@pytest.fixture(autouse=True)
def clean_feed_state(monkeypatch: pytest.MonkeyPatch):
    link_threat_feed.reset_state_for_tests()
    monkeypatch.delenv(link_threat_feed.VT_ENV_KEY, raising=False)
    monkeypatch.setattr(link_threat_feed, "ensure_started", lambda: None)
    yield
    link_threat_feed.reset_state_for_tests()


def _set_feed(domains) -> None:
    link_threat_feed._DOMAINS = frozenset(domains)


# ---------------------------------------------------------------------------
# Feed parsing + suffix matching
# ---------------------------------------------------------------------------


def test_parse_feed_text_formats() -> None:
    text = "\n".join(
        [
            "# comment line",
            "",
            "evil.example.com",
            "0.0.0.0 hosts-style.example.net",
            "||adblock-style.example.org^",
            "UPPER.example.io",
            "localhost",
            "not a domain line with spaces.example",
        ]
    )
    parsed = link_threat_feed.parse_feed_text(text)
    assert "evil.example.com" in parsed
    assert "hosts-style.example.net" in parsed
    assert "adblock-style.example.org" in parsed
    assert "upper.example.io" in parsed
    assert "localhost" not in parsed


def test_listed_parent_catches_subdomain() -> None:
    _set_feed({"evil.example.com"})
    assert link_threat_feed.is_listed_host("evil.example.com") is True
    assert link_threat_feed.is_listed_host("sub.evil.example.com") is True
    assert link_threat_feed.is_listed_host("deep.sub.evil.example.com") is True
    assert link_threat_feed.is_listed_host("notevil.example.com") is False
    assert link_threat_feed.is_listed_host("evil.example.com.evil.org") is False


def test_listed_subdomain_does_not_condemn_parent() -> None:
    _set_feed({"bad.vercel.app"})
    assert link_threat_feed.is_listed_host("bad.vercel.app") is True
    assert link_threat_feed.is_listed_host("x.bad.vercel.app") is True
    assert link_threat_feed.is_listed_host("vercel.app") is False
    assert link_threat_feed.is_listed_host("other.vercel.app") is False


def test_unloaded_feed_lists_nothing() -> None:
    assert link_threat_feed.is_listed_host("anything.example.com") is False
    status = link_threat_feed.feed_status()
    assert status["loaded"] is False
    assert status["domain_count"] == 0


def test_refresh_once_swaps_set_and_records_status() -> None:
    lines = [f"bad{i}.example.com" for i in range(link_threat_feed.FEED_MIN_ENTRIES)]
    lines.append("listed.evil.example")

    async def fake_fetch(_url: str) -> str:
        return "\n".join(lines)

    ok = asyncio.run(link_threat_feed.refresh_once(fetch=fake_fetch))
    assert ok is True
    assert link_threat_feed.is_listed_host("listed.evil.example") is True
    status = link_threat_feed.feed_status()
    assert status["loaded"] is True
    assert int(status["domain_count"]) >= link_threat_feed.FEED_MIN_ENTRIES


def test_refresh_failure_keeps_old_set() -> None:
    _set_feed({"keep.example.com"})

    async def failing_fetch(_url: str) -> str:
        raise ConnectionError("boom")

    ok = asyncio.run(link_threat_feed.refresh_once(fetch=failing_fetch))
    assert ok is False
    assert link_threat_feed.is_listed_host("keep.example.com") is True
    assert "ConnectionError" in str(link_threat_feed.feed_status()["last_error"])


def test_refresh_rejects_suspiciously_small_feed() -> None:
    _set_feed({"keep.example.com"})

    async def tiny_fetch(_url: str) -> str:
        return "only-one.example.com\n"

    ok = asyncio.run(link_threat_feed.refresh_once(fetch=tiny_fetch))
    assert ok is False
    assert link_threat_feed.is_listed_host("keep.example.com") is True
    assert link_threat_feed.is_listed_host("only-one.example.com") is False


# ---------------------------------------------------------------------------
# Shortener unmasking
# ---------------------------------------------------------------------------


def test_unmask_follows_chain_to_final() -> None:
    chain = {
        "https://bit.ly/abc": (301, "https://t.co/xyz"),
        "https://t.co/xyz": (302, "https://landing.example.net/final"),
        "https://landing.example.net/final": (200, None),
    }

    async def fake_request(url: str, method: str):
        return chain[url]

    final = asyncio.run(
        link_threat_feed.unmask_url("https://bit.ly/abc", request=fake_request)
    )
    assert final == "https://landing.example.net/final"


def test_unmask_relative_redirect_and_head_get_fallback() -> None:
    responses = {
        ("https://bit.ly/rel", "HEAD"): (405, None),
        ("https://bit.ly/rel", "GET"): (301, "/next"),
        ("https://bit.ly/next", "HEAD"): (200, None),
    }

    async def fake_request(url: str, method: str):
        return responses[(url, method)]

    final = asyncio.run(
        link_threat_feed.unmask_url("https://bit.ly/rel", request=fake_request)
    )
    assert final == "https://bit.ly/next"


def test_unmask_hop_cap_and_loop_return_none() -> None:
    async def endless(url: str, method: str):
        return 301, url + "x"

    assert (
        asyncio.run(link_threat_feed.unmask_url("https://bit.ly/a", request=endless))
        is None
    )

    async def loop(url: str, method: str):
        return 301, url

    assert (
        asyncio.run(link_threat_feed.unmask_url("https://bit.ly/a", request=loop))
        is None
    )


def test_unmask_failure_and_bad_scheme_return_none() -> None:
    async def failing(url: str, method: str):
        raise TimeoutError("slow")

    assert (
        asyncio.run(link_threat_feed.unmask_url("https://bit.ly/a", request=failing))
        is None
    )
    assert (
        asyncio.run(
            link_threat_feed.unmask_url("ftp://bit.ly/a", request=failing)
        )
        is None
    )


def test_unmask_cache_via_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_unmask(url: str):
        return "https://resolved.example.com/landing"

    monkeypatch.setattr(link_threat_feed, "unmask_url", fake_unmask)

    async def run() -> None:
        link_threat_feed.schedule_unmask("https://bit.ly/cached")
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert (
        link_threat_feed.cached_unmask("https://bit.ly/cached")
        == "https://resolved.example.com/landing"
    )
    host, unmasked = link_threat_feed.effective_host(
        "https://bit.ly/cached", spam_guard.KNOWN_URL_SHORTENER_DOMAINS
    )
    assert host == "resolved.example.com"
    assert unmasked is True


def test_effective_host_uncached_shortener_uses_shortener_host() -> None:
    host, unmasked = link_threat_feed.effective_host(
        "https://bit.ly/unknown", spam_guard.KNOWN_URL_SHORTENER_DOMAINS
    )
    assert host == "bit.ly"
    assert unmasked is False


# ---------------------------------------------------------------------------
# VirusTotal layer: dormant without a key, rate-capped with one
# ---------------------------------------------------------------------------


def test_vt_fully_dormant_without_key() -> None:
    assert link_threat_feed.vt_enabled() is False
    assert link_threat_feed.vt_cached_malicious("evil.example.com") is None
    assert asyncio.run(link_threat_feed.vt_lookup("evil.example.com")) is None
    link_threat_feed.schedule_vt_lookup("evil.example.com")  # must be a no-op


def test_vt_lookup_caches_and_respects_rate_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(link_threat_feed.VT_ENV_KEY, "test-key-not-real")
    calls: list[str] = []

    async def fake_request(host: str) -> bool:
        calls.append(host)
        return host.startswith("bad")

    async def run() -> None:
        assert await link_threat_feed.vt_lookup("bad1.example.com", request=fake_request) is True
        # Cached: no second request, no second token.
        assert await link_threat_feed.vt_lookup("bad1.example.com", request=fake_request) is True
        assert await link_threat_feed.vt_lookup("ok1.example.com", request=fake_request) is False
        assert await link_threat_feed.vt_lookup("ok2.example.com", request=fake_request) is False
        # Bucket (capacity 3) is now empty: the next lookup cannot run.
        assert await link_threat_feed.vt_lookup("bad2.example.com", request=fake_request) is None

    asyncio.run(run())
    assert calls == ["bad1.example.com", "ok1.example.com", "ok2.example.com"]
    assert link_threat_feed.vt_cached_malicious("bad1.example.com") is True
    assert link_threat_feed.vt_cached_malicious("ok1.example.com") is False


# ---------------------------------------------------------------------------
# SpamGuard threat-hit selection (unit level)
# ---------------------------------------------------------------------------


def test_threat_hits_feed_listed_and_subdomain() -> None:
    _set_feed({"evil.example.com"})
    hits = spam_guard._threat_feed_hits(
        [
            "https://evil.example.com/login",
            "https://sub.evil.example.com/x",
            "https://fine.example.com/page",
        ],
        {},
    )
    assert hits == [
        "https://evil.example.com/login",
        "https://sub.evil.example.com/x",
    ]


def test_threat_hits_safe_list_always_wins() -> None:
    # Even if a safe domain somehow lands on the feed, it is never a hit.
    _set_feed({"spotify.com", "community-videos.example"})
    settings = {"safe_link_domains": ["community-videos.example"]}
    hits = spam_guard._threat_feed_hits(
        [
            "https://open.spotify.com/track/1",
            "https://community-videos.example/watch/1",
        ],
        settings,
    )
    assert hits == []


def test_threat_hits_unmasked_shortener_destination() -> None:
    _set_feed({"evil.example.com"})
    url = "https://bit.ly/trap"
    link_threat_feed._UNMASK_CACHE[url] = (
        "https://evil.example.com/landing",
        time.monotonic() + 60,
    )
    assert spam_guard._threat_feed_hits([url], {}) == [url]


def test_threat_hits_empty_when_feed_unloaded() -> None:
    assert spam_guard._threat_feed_hits(["https://evil.example.com/x"], {}) == []


# ---------------------------------------------------------------------------
# Handler-level integration (pattern copied from the safe-links test file)
# ---------------------------------------------------------------------------


class FakeRole:
    def __init__(self, role_id: int):
        self.id = role_id


class FakeMember:
    bot = False

    def __init__(self, role_ids=(), guild_id: int = 7001, user_id: int = 8001):
        self.id = user_id
        self.roles = [FakeRole(int(r)) for r in role_ids]
        self.guild = SimpleNamespace(id=int(guild_id))
        self.joined_at = datetime.now(timezone.utc) - timedelta(days=90)
        self.created_at = datetime.now(timezone.utc) - timedelta(days=900)


class FakeTextChannel:
    id = 7002


_PER_GUILD_CONFIGS = {
    7001: {
        "verified_role_id": 7101,
        "resident_role_id": 7102,
        "stoner_role_id": 7103,
        "drunken_role_id": 7104,
    },
}


def _fake_configured_role_ids(guild_id, keys):
    cfg = _PER_GUILD_CONFIGS.get(int(guild_id), {})
    return {int(cfg[k]) for k in keys if int(cfg.get(k) or 0) > 0}


@pytest.fixture()
def handler_patches(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(spam_guard.discord, "Member", FakeMember)
    monkeypatch.setattr(spam_guard.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(
        spam_guard, "_role_truth_configured_role_ids", _fake_configured_role_ids
    )
    spam_guard._MESSAGE_WINDOWS.clear()
    spam_guard._LOCKS.clear()
    yield
    spam_guard._MESSAGE_WINDOWS.clear()
    spam_guard._LOCKS.clear()


def _run_handler(monkeypatch: pytest.MonkeyPatch, *, member: FakeMember, content: str):
    guild = SimpleNamespace(id=int(member.guild.id))
    message = SimpleNamespace(
        guild=guild,
        author=member,
        channel=FakeTextChannel(),
        content=content,
        id=8002,
        mention_everyone=False,
    )
    settings = spam_guard._default_settings(guild.id)
    settings["mode"] = "timeout"
    settings["apply_to_verified_users"] = True

    actions: list[str] = []
    logged: list[dict] = []

    async def fake_get_settings(_guild_id):
        return settings

    async def fake_delete(*, guild, refs, reason):
        return len(refs)

    async def fake_action(*, guild, member, settings, reason):
        actions.append(settings["mode"])
        return "timeout:60m", None

    async def fake_log(**kwargs):
        logged.append(kwargs)

    async def fake_risk(*args, **kwargs):
        return None

    monkeypatch.setattr(spam_guard, "_is_staffish", lambda _m: False)
    monkeypatch.setattr(spam_guard, "get_spam_settings", fake_get_settings)
    monkeypatch.setattr(spam_guard, "_delete_recent_messages", fake_delete)
    monkeypatch.setattr(spam_guard, "_apply_mode_action", fake_action)
    monkeypatch.setattr(spam_guard, "_log_trigger", fake_log)
    monkeypatch.setattr(spam_guard, "_record_security_behavior_for_incident", fake_risk)

    fired = asyncio.run(spam_guard.handle_incoming_spam_message(message))
    return fired, actions, logged


def _last_row_evidence(member: FakeMember) -> set:
    state = spam_guard._MESSAGE_WINDOWS.get((int(member.guild.id), int(member.id)))
    assert state is not None
    return set(state["messages"][-1]["evidence"])


def test_handler_verified_member_feed_listed_link_fires(
    handler_patches, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_feed({"evil.example.com"})
    member = FakeMember([7101], guild_id=7001)  # verified role
    fired, actions, logged = _run_handler(
        monkeypatch, member=member, content="free stuff https://evil.example.com/login"
    )
    assert fired is True
    assert actions == ["timeout"]
    reasons = " ".join(str(r) for r in (logged[0]["reasons"] if logged else []))
    assert "threat feed" in reasons
    assert spam_guard.EVIDENCE_THREAT_FEED_LISTED in _last_row_evidence(member)


def test_handler_unverified_single_feed_listed_link_fires(
    handler_patches, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_feed({"evil.example.com"})
    member = FakeMember([], guild_id=7001)
    fired, actions, _logged = _run_handler(
        monkeypatch, member=member, content="https://evil.example.com/only-one"
    )
    assert fired is True
    assert actions == ["timeout"]


def test_handler_safe_link_never_fires_even_if_feed_listed(
    handler_patches, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_feed({"spotify.com"})
    member = FakeMember([7101], guild_id=7001)
    fired, actions, _logged = _run_handler(
        monkeypatch, member=member, content="new track https://open.spotify.com/track/abc"
    )
    assert fired is False
    assert actions == []


def test_handler_feed_unloaded_matches_todays_behavior(
    handler_patches, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No feed loaded: a verified member posting two unknown links does not
    # fire (the URL flood rule is unverified-only), exactly as before.
    member = FakeMember([7101], guild_id=7001)
    fired, actions, _logged = _run_handler(
        monkeypatch,
        member=member,
        content="https://unknown.example/a https://other.example/b",
    )
    assert fired is False
    assert actions == []


def test_handler_unmasked_shortener_to_listed_host_fires(
    handler_patches, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_feed({"evil.example.com"})
    url = "https://bit.ly/trap"
    link_threat_feed._UNMASK_CACHE[url] = (
        "https://evil.example.com/landing",
        time.monotonic() + 60,
    )
    member = FakeMember([7101], guild_id=7001)
    fired, actions, _logged = _run_handler(
        monkeypatch, member=member, content=f"check this {url}"
    )
    assert fired is True
    assert actions == ["timeout"]
    assert spam_guard.EVIDENCE_THREAT_FEED_LISTED in _last_row_evidence(member)
