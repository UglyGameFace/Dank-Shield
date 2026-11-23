from __future__ import annotations

import asyncio

import pytest

from stoney_verify import share_router_media_resolver as media


@pytest.fixture(autouse=True)
def _reset_media_state():
    media.reset_media_resolver_state_for_tests()
    yield
    media.reset_media_resolver_state_for_tests()


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://medal.tv/games/valorant/clips/jTBFnLKdLy15K", "medal"),
        ("https://kick.com/spreen/clips/clip_01J8RGZRKHXHXXKJEHGRM932A5", "kick"),
        ("https://kick.com/xqc/videos/01a0251f-ef48-702d-9289-d66922da0e84", "kick"),
        ("https://www.dailymotion.com/video/x3o1ff3", "dailymotion"),
        ("https://dai.ly/x3o1ff3", "dailymotion"),
        ("https://9gag.com/gag/ae5Ag7B", "ninegag"),
        ("https://coub.com/view/5u5n1", "coub"),
        ("https://vk.com/video205387401_165548505", "vk"),
        ("https://vkvideo.ru/video-77521_162222515", "vk"),
        ("https://drive.google.com/file/d/0ByeS4oOUV-49Zzh4R1J6R09zazQ/view", "googledrive"),
        ("https://www.dropbox.com/s/nelirfsxnmcfbfh/clip.mp4?dl=0", "dropbox"),
        ("https://www.dropbox.com/sh/2mgpiuq7kv8nqdf/AABy-fW4dkydT4GmWi2mdOUDa?dl=0", "dropbox"),
    ],
)
def test_new_provider_matrix(url: str, provider: str) -> None:
    assert media.provider_for_url(url) == provider
    assert media.provider_label(provider)
    assert media.provider_allowed(provider)


def test_dailymotion_short_link_canonicalizes_to_video_permalink() -> None:
    short = media.canonicalize_media_url("https://dai.ly/x3o1ff3")
    slugged = media.canonicalize_media_url(
        "https://www.dailymotion.com/video/x3o1ff3_some-title-slug?utm_source=copy"
    )
    assert short == "https://www.dailymotion.com/video/x3o1ff3"
    assert slugged == short
    assert media.media_url_identity(short) == "dailymotion:x3o1ff3"
    assert media.media_url_identity("https://dai.ly/x3o1ff3") == "dailymotion:x3o1ff3"
    # Like youtu.be, the canonical form needs no redirect expansion.
    assert not media._short_share_provider(short)


def test_new_provider_identities_ignore_share_decoration() -> None:
    assert media.media_url_identity(
        "https://medal.tv/games/valorant/clips/jTBFnLKdLy15K?invite=1"
    ) == "medal:jTBFnLKdLy15K"
    assert media.media_url_identity(
        "https://kick.com/mxddy?clip=clip_01GYXVB5Y8PWAPWCWMSBCFB05X"
    ) == "kick:clip_01GYXVB5Y8PWAPWCWMSBCFB05X"
    assert media.media_url_identity(
        "https://kick.com/spreen/clips/clip_01GYXVB5Y8PWAPWCWMSBCFB05X"
    ) == "kick:clip_01GYXVB5Y8PWAPWCWMSBCFB05X"
    assert media.media_url_identity(
        "https://vk.com/videos-77521?z=video-77521_162222515%2Fclub77521"
    ) == "vk:-77521_162222515"
    assert media.media_url_identity(
        "https://vkvideo.ru/video-77521_162222515"
    ) == "vk:-77521_162222515"
    drive_forms = {
        media.media_url_identity("https://drive.google.com/file/d/FILEID123/view?usp=sharing"),
        media.media_url_identity("https://drive.google.com/uc?id=FILEID123"),
        media.media_url_identity("https://drive.google.com/open?id=FILEID123"),
    }
    assert drive_forms == {"googledrive:FILEID123"}
    assert media.canonicalize_media_url(
        "https://drive.google.com/uc?id=FILEID123"
    ) == "https://drive.google.com/file/d/FILEID123/view"


@pytest.mark.parametrize(
    "permalink",
    (
        "https://medal.tv/games/valorant/clips/jTBFnLKdLy15K",
        "https://kick.com/spreen/clips/clip_01J8RGZRKHXHXXKJEHGRM932A5",
        "https://www.dailymotion.com/video/x3o1ff3",
        "https://9gag.com/gag/ae5Ag7B",
        "https://coub.com/view/5u5n1",
        "https://vk.com/video205387401_165548505",
        "https://drive.google.com/file/d/0ByeS4oOUV-49Zzh4R1J6R09zazQ/view",
        "https://www.dropbox.com/s/nelirfsxnmcfbfh/clip.mp4?dl=0",
    ),
)
def test_new_provider_permalinks_skip_redirect_resolution(monkeypatch, permalink: str) -> None:
    assert not media._short_share_provider(media.canonicalize_media_url(permalink))

    async def should_not_redirect(_url: str) -> str:
        raise AssertionError("canonical URL must bypass extra shortlink network requests")

    def playable_media(_url: str):
        return {
            "formats": [{
                "url": "https://cdn.example.com/combined.mp4",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
                "filesize": 6_000_000,
            }]
        }

    monkeypatch.setattr(media, "_expand_short_share_url", should_not_redirect)
    monkeypatch.setattr(media, "_extract_info_sync", playable_media)
    result = asyncio.run(media.resolve_media_url(permalink, max_bytes=25_000_000))
    assert result.provider == media.provider_for_url(permalink)
    assert result.source_url == permalink
    assert result.progressive
    assert result.identity == media.media_url_identity(result.canonical_url)


def test_new_provider_can_be_blocked_by_policy(monkeypatch) -> None:
    monkeypatch.setenv("DANK_SHARE_ROUTER_MEDIA_BLOCKED_PROVIDERS", "kick")
    assert not media.provider_allowed("kick")
    assert media.provider_allowed("medal")
