"""Threads Share Router regression tests: identity, eligibility, extraction and fallback.

Public Threads pages can contain unrelated recommended videos. Never infer video
from a Threads URL alone and never forward media from a different post.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from stoney_verify import share_router_media_resolver as media
from stoney_verify import share_router_private_downloads as downloads
from stoney_verify import share_router_runtime as router


@pytest.fixture(autouse=True)
def reset_media_cache():
    media.reset_media_resolver_state_for_tests()
    yield
    media.reset_media_resolver_state_for_tests()


@pytest.mark.parametrize("url", [
    "https://www.threads.com/@creator/post/POST123",
    "https://threads.net/@creator/post/POST123?xmt=1",
    "https://threads.com/@creator/post/POST123/media",
    "https://www.threads.com/t/Short123",
    "https://threads.net/share/Short123/",
])
def test_both_threads_domains_and_post_share_shapes(url):
    assert media.provider_for_url(url) == "threads"
    assert media.is_threads_post_url(url)
    assert downloads._valid_request_url(url)


@pytest.mark.parametrize("url", [
    "https://threads.com/@creator",
    "https://threads.com/search?q=video",
    "https://threads.com/",
    "https://threads.com.evil.example/@creator/post/POST123",
    "https://example.org/share/POST123",
])
def test_non_post_urls_are_not_threads_video_posts(url):
    assert not media.is_threads_post_url(url)


def test_threads_identity_is_shared_across_domains_not_profiles():
    a = media.canonicalize_media_url("https://threads.net/@creator/post/POST123")
    b = media.canonicalize_media_url("https://www.threads.com/@creator/post/POST123")
    assert a == b
    assert media.media_url_identity(a) == "threads:POST123"
    assert media.media_url_identity(a) == media.media_url_identity(b)
    assert media.provider_for_url("https://threads.com/@creator") == "threads"


def test_threads_shortlinks_require_verified_target_metadata():
    assert media._short_share_provider("https://threads.net/t/tokenABC") == "threads"
    assert media._short_share_provider("https://threads.com/share/tokenABC/") == "threads"
    payload = b'<meta content="https://threads.net/@creator/post/POST123" property="og:url">'
    assert media._threads_post_from_html(payload) == (
        "https://www.threads.com/@creator/post/POST123"
    )
    assert media._threads_post_from_html(
        b'<meta property="og:url" content="https://threads.com/@creator">'
    ) == ""
    assert media._threads_post_from_html(
        b'<meta property="og:url" content="https://threads.com.evil.example/@creator/post/POST123">'
    ) == ""


def test_public_threads_shortlink_uses_bounded_crawler_metadata(monkeypatch):
    class Content:
        async def read(self, limit):
            assert limit == 131073
            return b'<meta property="og:url" content="https://threads.com/@creator/post/REALCODE">'

    class Response:
        content = Content()
        def release(self):
            pass

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            return None

    async def fake_public_get(_session, url, **kwargs):
        assert url == "https://threads.net/share/shr123/"
        assert "Googlebot" in kwargs["headers"]["User-Agent"]
        assert kwargs["max_redirects"] == 4
        return Response(), url

    monkeypatch.setattr(media.aiohttp, "ClientSession", lambda **kwargs: Session())
    monkeypatch.setattr(media, "public_tcp_connector", lambda **kwargs: None)
    monkeypatch.setattr(media, "public_get", fake_public_get)
    result = asyncio.run(media._expand_short_share_url(
        "https://threads.net/share/shr123/"
    ))
    assert result == "https://www.threads.com/@creator/post/REALCODE"


def test_videos_only_never_assumes_any_threads_post_contains_video(monkeypatch):
    msg = SimpleNamespace(
        content="https://threads.com/@creator/post/POST123",
        attachments=[],
        embeds=[],
    )
    assert not router.route_content_matches(msg, "videos")
    assert router.route_content_matches(msg, "links")
    assert router.route_content_matches(msg, "everything")

    def video(_url):
        return {"id": "POST123", "title": "Some real video", "formats": [
            {"url": "https://scontent.cdninstagram.com/video.mp4", "ext": "mp4",
             "protocol": "https", "vcodec": "h264", "acodec": "aac",
             "filesize": 1_000_000}
        ]}

    monkeypatch.setattr(media, "_extract_info_sync", video)
    assert asyncio.run(router._threads_video_only_match(msg, max_bytes=20_000_000))

    media.reset_media_resolver_state_for_tests()
    monkeypatch.setattr(media, "_extract_info_sync", lambda _url: media.ExtractionFailure(
        "provider_no_downloadable_formats"
    ))
    assert not asyncio.run(router._threads_video_only_match(msg, max_bytes=20_000_000))


def test_threads_shortlink_expansion_preserves_original_link_and_size_cap(monkeypatch):
    source = "https://threads.net/share/shortABC/"
    post = "https://www.threads.com/@owner/post/REALCODE123"
    calls = []
    async def expand(_url):
        return post
    def extract(url):
        calls.append(url)
        return {"id": "REALCODE123", "formats": [
            {"url": "https://scontent.cdninstagram.com/v.mp4", "ext": "mp4",
             "protocol": "https", "vcodec": "h264", "acodec": "aac",
             "filesize": 3_000_000}
        ]}
    monkeypatch.setattr(media, "_expand_short_share_url", expand)
    monkeypatch.setattr(media, "_extract_info_sync", extract)

    result = asyncio.run(media.resolve_media_url(source, max_bytes=4_000_000))
    assert result.progressive
    assert result.identity == "threads:REALCODE123"
    assert result.source_url == source  # Preserve the member’s original share URL.
    assert calls == [post]

    media.reset_media_resolver_state_for_tests()
    too_large = asyncio.run(media.resolve_media_url(source, max_bytes=1_000_000))
    assert not too_large.progressive


def test_unresolved_threads_share_reaches_extractor_and_delivers_verified_post(monkeypatch):
    # Redirect expansion fails, but the extractor verifies the post itself
    # (via the page og:url): the share link must now deliver that post.
    source = "https://threads.com/share/abcTOKEN/"
    calls = []
    async def no_redirect(_url):
        return ""
    def extract(url):
        calls.append(url)
        return {"id": "REALCODE123",
                "webpage_url": "https://www.threads.com/@owner/post/REALCODE123",
                "formats": [{
                    "url": "https://scontent.cdninstagram.com/REALCODE123.mp4",
                    "protocol": "https", "ext": "mp4", "vcodec": "h264",
                    "acodec": "aac", "filesize": 1_000_000,
                }]}
    monkeypatch.setattr(media, "_expand_short_share_url", no_redirect)
    monkeypatch.setattr(media, "_extract_info_sync", extract)
    outcome = asyncio.run(media.resolve_media_url(source, max_bytes=20_000_000))
    assert outcome.progressive
    assert outcome.identity == "threads:REALCODE123"
    assert outcome.source_url == source  # Member's original link preserved.
    assert calls == ["https://www.threads.com/share/abcTOKEN/"]


def test_unresolved_threads_share_without_verified_target_falls_back_to_link(monkeypatch):
    # The extractor could not verify a target post (its unverified fallback
    # is turned into this failure inside _extract_info_sync): the member
    # keeps their link and nobody gets a different post's video.
    async def no_redirect(_url):
        return ""
    def unverified(_url):
        return media.ExtractionFailure("short_share_unresolved")
    monkeypatch.setattr(media, "_expand_short_share_url", no_redirect)
    monkeypatch.setattr(media, "_extract_info_sync", unverified)
    outcome = asyncio.run(media.resolve_media_url(
        "https://threads.com/share/noTarget/", max_bytes=20_000_000,
    ))
    assert outcome.delivery == "link"
    assert outcome.reason == "short_share_unresolved"
    assert not outcome.media_url


def test_threads_share_verdict_rejects_only_the_unverified_fallback_warning():
    info = {"id": "WHATEVER", "formats": []}
    warned = media._threads_share_verdict(info, [
        "[threads] Could not determine which post this link points to; "
        "using the first video on the page."
    ])
    assert isinstance(warned, media.ExtractionFailure)
    assert warned.reason == "short_share_unresolved"
    assert media._threads_share_verdict(info, []) is info
    assert media._threads_share_verdict(info, ["some unrelated warning"]) is info
    assert media._is_threads_share_url("https://threads.com/share/abcTOKEN/")
    assert media._is_threads_share_url("https://threads.net/share/abcTOKEN")
    assert not media._is_threads_share_url("https://threads.com/t/CODE123")
    assert not media._is_threads_share_url("https://threads.com/@owner/post/CODE123")


def test_t_shortcode_can_extract_exact_post_when_redirect_is_unavailable(monkeypatch):
    async def no_redirect(_url):
        return ""

    extracted = []
    def extract(url):
        extracted.append(url)
        return {"id": "CODE123", "formats": [{
            "url": "https://scontent.cdninstagram.com/CODE123.mp4",
            "protocol": "https", "ext": "mp4", "vcodec": "h264",
            "acodec": "aac", "filesize": 1_000_000,
        }]}

    monkeypatch.setattr(media, "_expand_short_share_url", no_redirect)
    monkeypatch.setattr(media, "_extract_info_sync", extract)
    outcome = asyncio.run(media.resolve_media_url(
        "https://threads.net/t/CODE123", max_bytes=20_000_000,
    ))
    assert outcome.progressive
    assert outcome.identity == "threads:CODE123"
    assert extracted == ["https://www.threads.com/t/CODE123"]


def _threads_page(posts, *, og_url=None):
    head = f'<meta property="og:url" content="{og_url}">' if og_url else ""
    payload = {"require": [{"thread_items": [{"post": post} for post in posts]}]}
    return (
        f"<html><head>{head}</head><body>"
        f'<script type="application/json" data-sjs>{json.dumps(payload)}</script>'
        "</body></html>"
    )


def _post(code, *, video=False):
    item = {
        "code": code,
        "user": {"username": "creator"},
        "caption": {"text": "Real post"},
        "image_versions2": {"candidates": []},
    }
    if video:
        item["video_versions"] = [{
            "type": 101,
            "url": f"https://scontent.cdninstagram.com/{code}.mp4",
        }]
    return item


def _extract_threads_page(monkeypatch, url, html, logger=None):
    # These are the actual pinned plugin entry points, with the HTTP request
    # replaced by synthetic Threads HTML. The parser is not mocked.
    from yt_dlp import YoutubeDL
    from yt_dlp_plugins.extractor.threads import ThreadsIE
    params = {"quiet": True, "skip_download": True}
    if logger is not None:
        params["logger"] = logger
    ie = ThreadsIE(YoutubeDL(params))
    monkeypatch.setattr(ie, "_download_webpage", lambda *_a, **_kw: html)
    return ie._real_extract(url)


class _WarningCapture:
    def __init__(self):
        self.warnings = []

    def debug(self, message, *args, **kwargs):
        pass

    def info(self, message, *args, **kwargs):
        pass

    def warning(self, message, *args, **kwargs):
        self.warnings.append(str(message))

    def error(self, message, *args, **kwargs):
        pass


def test_pinned_threads_extractor_targets_requested_post_not_recommendation(monkeypatch):
    html = _threads_page([_post("WRONG", video=True), _post("RIGHT", video=True)])
    info = _extract_threads_page(
        monkeypatch, "https://threads.com/@creator/post/RIGHT", html
    )
    assert info["id"] == "RIGHT"
    assert info["formats"][0]["url"].endswith("RIGHT.mp4")


def test_pinned_threads_extractor_rejects_image_only_and_missing_post(monkeypatch):
    from yt_dlp.utils import ExtractorError
    html = _threads_page([_post("WRONG", video=True), _post("IMAGE")])
    with pytest.raises(ExtractorError):
        _extract_threads_page(monkeypatch, "https://threads.com/@creator/post/IMAGE", html)
    with pytest.raises(ExtractorError):
        _extract_threads_page(monkeypatch, "https://threads.com/@creator/post/MISSING", html)


def test_pinned_threads_extractor_matches_t_shortcode_not_unrelated_video(monkeypatch):
    html = _threads_page([_post("WRONG", video=True), _post("CODE123", video=True)])
    info = _extract_threads_page(
        monkeypatch, "https://threads.com/t/CODE123", html
    )
    assert info["id"] == "CODE123"
    assert info["formats"][0]["url"].endswith("CODE123.mp4")


def test_pinned_threads_extractor_accepts_verified_short_share_og_url(monkeypatch):
    html = _threads_page(
        [_post("RIGHT", video=True), _post("WRONG", video=True)],
        og_url="https://threads.com/@creator/post/RIGHT",
    )
    info = _extract_threads_page(
        monkeypatch, "https://threads.com/share/something/", html
    )
    assert info["id"] == "RIGHT"
    assert info["formats"][0]["url"].endswith("RIGHT.mp4")


def test_pinned_threads_share_gate_accepts_og_verified_and_rejects_unverified(monkeypatch):
    # The safety gate the resolver relies on, proven against the real pinned
    # extractor: with og:url it exact-matches that post and stays silent
    # (verdict passes the info through); without og:url the extractor falls
    # back to the first video on the page and warns — and the verdict turns
    # exactly that result into short_share_unresolved, so the wrong video
    # can never be delivered.
    capture = _WarningCapture()
    html = _threads_page(
        [_post("WRONG", video=True), _post("RIGHT", video=True)],
        og_url="https://threads.com/@creator/post/RIGHT",
    )
    info = _extract_threads_page(
        monkeypatch, "https://threads.com/share/something/", html, logger=capture
    )
    assert info["id"] == "RIGHT"
    assert capture.warnings == []
    assert media._threads_share_verdict(info, capture.warnings) is info

    capture = _WarningCapture()
    html = _threads_page([_post("WRONG", video=True), _post("RIGHT", video=True)])
    info = _extract_threads_page(
        monkeypatch, "https://threads.com/share/something/", html, logger=capture
    )
    assert info["id"] == "WRONG"  # The plugin's fallback really is unsafe alone.
    verdict = media._threads_share_verdict(info, capture.warnings)
    assert isinstance(verdict, media.ExtractionFailure)
    assert verdict.reason == "short_share_unresolved"
