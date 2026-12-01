from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import spam_guard


# ---------------------------------------------------------------------------
# Fakes shared by the unit and handler-level tests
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


# The 420 Lobby's saved per-guild role config from the 2026-12-01 incident.
LOBBY_GUILD_ID = 1514374173517152418
LOBBY_VERIFIED_ROLE_ID = 1514374903938154526
LOBBY_STONER_ROLE_ID = 1517155571063590923

_PER_GUILD_CONFIGS = {
    LOBBY_GUILD_ID: {
        "verified_role_id": LOBBY_VERIFIED_ROLE_ID,
        "resident_role_id": 0,
        "stoner_role_id": LOBBY_STONER_ROLE_ID,
        "drunken_role_id": 0,
    },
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


@pytest.fixture(autouse=True)
def patch_member_and_role_truth(monkeypatch: pytest.MonkeyPatch):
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


# ---------------------------------------------------------------------------
# Verified-ish check: per-guild config is authoritative, env is fallback only
# ---------------------------------------------------------------------------


def test_verifiedish_uses_per_guild_verified_role() -> None:
    member = FakeMember([LOBBY_VERIFIED_ROLE_ID], guild_id=LOBBY_GUILD_ID)
    assert spam_guard._is_verifiedish(member) is True


def test_verifiedish_uses_per_guild_stoner_and_resident_roles() -> None:
    stoner = FakeMember([LOBBY_STONER_ROLE_ID], guild_id=LOBBY_GUILD_ID)
    resident = FakeMember([7102], guild_id=7001)
    drunken = FakeMember([7104], guild_id=7001)
    assert spam_guard._is_verifiedish(stoner) is True
    assert spam_guard._is_verifiedish(resident) is True
    assert spam_guard._is_verifiedish(drunken) is True


def test_verifiedish_genuinely_unverified_member_stays_unverified() -> None:
    member = FakeMember([999999], guild_id=LOBBY_GUILD_ID)
    assert spam_guard._is_verifiedish(member) is False
    assert spam_guard._is_verifiedish(FakeMember([], guild_id=LOBBY_GUILD_ID)) is False


def test_verifiedish_guild_without_config_or_env_stays_unverified() -> None:
    # Same role ID as the Lobby's verified role, but this guild has no
    # per-guild config and no env fallback: fail closed, exactly as before.
    member = FakeMember([LOBBY_VERIFIED_ROLE_ID], guild_id=424242)
    assert spam_guard._is_verifiedish(member) is False


def test_verifiedish_env_role_id_still_counts_as_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spam_guard, "VERIFIED_ROLE_ID", 777001)
    member = FakeMember([777001], guild_id=424242)
    assert spam_guard._is_verifiedish(member) is True


# ---------------------------------------------------------------------------
# Safe-link classification: real-host matching, risky shapes always count
# ---------------------------------------------------------------------------


def _counted(content: str, settings=None) -> list[str]:
    urls = spam_guard._extract_non_invite_urls(content)
    return spam_guard._counted_non_invite_urls(urls, settings or {})


def test_incident_safe_platform_links_do_not_count() -> None:
    content = (
        "new track https://open.spotify.com/track/abc "
        "https://music.apple.com/us/album/xyz https://youtu.be/abc123"
    )
    assert _counted(content) == []


def test_safe_platform_subdomains_count_as_safe() -> None:
    content = (
        "https://music.youtube.com/watch?v=1 https://artistname.bandcamp.com/track/x "
        "https://www.twitch.tv/channel https://store.steampowered.com/app/123"
    )
    assert _counted(content) == []


def test_app_store_links_do_not_count() -> None:
    content = (
        "get the app https://apps.apple.com/us/app/example/id123 "
        "https://play.google.com/store/apps/details?id=com.example "
        "https://apps.microsoft.com/detail/9example https://itunes.apple.com/app/id456"
    )
    assert _counted(content) == []


def test_direct_file_and_apk_mirror_links_count() -> None:
    content = (
        "https://downloads.example/app.apk https://files.example/setup.exe "
        "https://www.apkmirror.com/apk/example/app"
    )
    assert len(_counted(content)) == 3


def test_unknown_domains_count() -> None:
    content = "https://totally-unknown.example/a https://random-links.example/b"
    assert len(_counted(content)) == 2


def test_lookalike_domains_count() -> None:
    content = (
        "https://open.spotify.com.evil.example/x https://notspotify.com/y "
        "https://evil-spotify.com/z"
    )
    assert len(_counted(content)) == 3


def test_shortener_ip_and_punycode_links_count() -> None:
    content = (
        "https://bit.ly/abc https://tinyurl.com/xyz "
        "http://185.220.101.4/payload https://xn--spotify-9we.example/login"
    )
    assert len(_counted(content)) == 4


def test_guild_safe_domain_override_extends_builtin_list() -> None:
    settings = {"safe_link_domains": ["community-videos.example"]}
    content = "https://community-videos.example/watch/1 https://unknown.example/a"
    counted = _counted(content, settings)
    assert counted == ["https://unknown.example/a"]


def test_guild_override_accepts_pasted_url_shapes() -> None:
    settings = {"safe_link_domains": ["https://www.community-videos.example/watch"]}
    assert _counted("https://community-videos.example/watch/1", settings) == []


# ---------------------------------------------------------------------------
# Handler-level regression tests (the incident, replayed through the rule)
# ---------------------------------------------------------------------------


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


def test_incident_replay_verified_member_not_timed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    # The 2026-12-01 incident: VERIFIED + Stoners member, 3 music links.
    # Even with apply_to_verified_users on, the unverified-only URL rule
    # must not fire for him.
    member = FakeMember(
        [LOBBY_VERIFIED_ROLE_ID, LOBBY_STONER_ROLE_ID],
        guild_id=LOBBY_GUILD_ID,
        user_id=904752343290114119,
    )
    content = (
        "Velocious Onslaught new track https://open.spotify.com/track/abc "
        "https://music.apple.com/us/album/xyz https://youtu.be/abc123"
    )
    fired, actions, _logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is False
    assert actions == []


def test_unverified_member_safe_platform_links_not_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    member = FakeMember([], guild_id=LOBBY_GUILD_ID)
    content = (
        "listen https://open.spotify.com/track/abc "
        "https://music.apple.com/us/album/xyz https://youtu.be/abc123"
    )
    fired, actions, _logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is False
    assert actions == []


def test_unverified_member_unknown_links_still_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    member = FakeMember([], guild_id=LOBBY_GUILD_ID)
    content = "free stuff https://totally-unknown.example/a https://random-links.example/b"
    fired, actions, logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is True
    assert actions == ["timeout"]
    assert any("unverified member" in " ".join(entry["reasons"]) for entry in logged)


def test_unverified_member_lookalike_links_still_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    member = FakeMember([], guild_id=LOBBY_GUILD_ID)
    content = "https://open.spotify.com.evil.example/x https://notspotify.com/y"
    fired, actions, _logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is True
    assert actions == ["timeout"]


def test_unverified_member_mixed_safe_and_unknown_links_flagged_on_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = FakeMember([], guild_id=LOBBY_GUILD_ID)
    content = (
        "https://youtu.be/abc123 https://totally-unknown.example/a "
        "https://random-links.example/b"
    )
    fired, actions, _logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is True
    assert actions == ["timeout"]


def test_unverified_member_shortener_and_ip_links_still_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = FakeMember([], guild_id=LOBBY_GUILD_ID)
    content = "https://bit.ly/abc http://185.220.101.4/payload"
    fired, actions, _logged = _run_handler(monkeypatch, member=member, content=content)
    assert fired is True
    assert actions == ["timeout"]
