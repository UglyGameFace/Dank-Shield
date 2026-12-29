from __future__ import annotations

"""Provider-neutral Share Router media resolver.

This module owns URL/provider recognition, canonical media identity, bounded
yt-dlp metadata extraction, progressive-format selection, manifest detection,
provider policy, cache/coalescing, and lightweight health diagnostics.

It deliberately does not send Discord messages or download media bytes. The
existing Share Router runtime remains the single route/upload owner.

YouTube extraction can optionally egress through a residential proxy via
DANK_SHARE_ROUTER_YOUTUBE_PROXY (see _youtube_proxy_url). The proxy applies
to YouTube only, fails open to a direct attempt on transport errors, and its
value (which may embed credentials) is never logged or surfaced in failure
categories.
"""

import asyncio
from html.parser import HTMLParser
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, replace

import aiohttp
from typing import Any, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from stoney_verify.share_router_media_titles import title_from_extraction
from stoney_verify.share_router_media_network import (
    is_public_address,
    is_safe_media_download_url,
    public_get,
    public_tcp_connector,
)


MEDIA_URL_RE = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
_VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".gif"}
_MANIFEST_EXTENSIONS = {".m3u8", ".mpd"}
_PROGRESSIVE_EXTENSIONS = {"mp4", "webm", "mov", "gif"}
_AUDIO_EXTENSIONS = {"m4a", "mp4", "webm", "aac", "mp3", "opus", "ogg"}
_PROGRESSIVE_PROTOCOLS = {"http", "https"}
_MANIFEST_PROTOCOLS = {"m3u8", "m3u8_native", "http_dash_segments", "dash"}
_TRACKING_QUERY_KEYS = {
    "fbclid",
    "feature",
    "igsh",
    "igshid",
    "ref",
    "ref_src",
    "si",
    "source",
}
_X_STATUS_PATH_RE = re.compile(r"^/([^/]+)/status/(\d+)(?:/.*)?$", re.IGNORECASE)
_TIKTOK_VIDEO_RE = re.compile(r"/video/(\d+)(?:/|$)", re.IGNORECASE)
_INSTAGRAM_MEDIA_RE = re.compile(r"/(?:reel|reels|p|tv)/([^/?#]+)", re.IGNORECASE)
_THREADS_POST_PATH_RE = re.compile(r"^/@[A-Za-z0-9._]+/post/([A-Za-z0-9_-]+)(?:/media)?/?$", re.IGNORECASE)
_THREADS_SHORT_PATH_RE = re.compile(r"^/(?:t|share)/[A-Za-z0-9_-]+/?$", re.IGNORECASE)
_REDDIT_POST_RE = re.compile(r"/comments/([^/?#]+)", re.IGNORECASE)
_MEDAL_CLIP_RE = re.compile(r"/clips/([A-Za-z0-9_-]+)", re.IGNORECASE)
_KICK_CLIP_RE = re.compile(r"clip_([A-Za-z0-9]+)", re.IGNORECASE)
_VK_VIDEO_RE = re.compile(r"video(-?\d+_\d+)", re.IGNORECASE)
_GOOGLE_DRIVE_FILE_RE = re.compile(r"/file/d/([^/?#]+)", re.IGNORECASE)


@dataclass(frozen=True)
class ExtractionFailure:
    """Safe, stable failure category. Never expose provider error text or URLs."""
    reason: str


def _classify_extraction_failure(error: BaseException) -> str:
    # yt-dlp errors can embed raw signed URLs, cookies or provider responses.
    # Only return one of these fixed categories, never raw exception text.
    detail = str(error).casefold()
    # Recent Facebook public Reels have hit parser regressions in the pinned
    # yt-dlp release. Report that distinct category instead of blaming file
    # size, a blocked DM or an allegedly unconfigured HTTPS host.
    if "cannot parse data" in detail:
        return "provider_extractor_incompatible"
    if "no video formats found" in detail or "no downloadable video" in detail or "no videos (images" in detail:
        return "provider_no_downloadable_formats"
    if "not a bot" in detail or "bot detection" in detail or "captcha" in detail:
        return "provider_bot_verification"
    if "private video" in detail or "members-only" in detail or "members only" in detail:
        return "provider_private_or_restricted"
    if "age-restricted" in detail or "age restricted" in detail or "login required" in detail:
        return "provider_login_required"
    if "sign in" in detail or "log in" in detail or "authentication" in detail:
        return "provider_login_required"
    if "http error 429" in detail or "too many requests" in detail or "rate limit" in detail:
        return "provider_rate_limited"
    if "http error 403" in detail or "forbidden" in detail:
        return "provider_forbidden"
    if "video unavailable" in detail or "not available" in detail or "removed" in detail:
        return "provider_video_unavailable"
    if "timed out" in detail or "timeout" in detail:
        return "provider_extract_timeout"
    return "extract_failed"


@dataclass(frozen=True)
class MediaProvider:
    key: str
    label: str
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class MediaResolution:
    source_url: str
    canonical_url: str
    identity: str
    provider: str
    delivery: str
    media_url: str = ""
    audio_url: str = ""
    protocol: str = ""
    audio_protocol: str = ""
    ext: str = ""
    audio_ext: str = ""
    known_size: int = 0
    audio_known_size: int = 0
    request_headers: tuple[tuple[str, str], ...] = ()
    audio_request_headers: tuple[tuple[str, str], ...] = ()
    # Anonymous extractor-session cookies (e.g. TikTok's ttwid), already
    # filtered to the media URL's host. Some provider CDNs bind their signed
    # URLs to the extraction session and refuse cookie-less transfers (403),
    # so the downloader must replay these for that host only. Never logged,
    # never stored persistently, never sent to another host.
    request_cookies: tuple[tuple[str, str], ...] = ()
    audio_request_cookies: tuple[tuple[str, str], ...] = ()
    reason: str = ""
    # Provider metadata can include one safer/lower-quality progressive option.
    # Keep at most one same-container candidate if the first CDN transfer fails.
    # This requires no second extractor request and is byte/time-capped.
    alternate_progressive: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()
    # Session cookies for each alternate_progressive entry, same order.
    alternate_request_cookies: tuple[tuple[tuple[str, str], ...], ...] = ()
    title: str = ""

    @property
    def progressive(self) -> bool:
        return self.delivery == "progressive" and bool(self.media_url)

    @property
    def manifest(self) -> bool:
        return self.delivery == "manifest"


PROVIDERS: tuple[MediaProvider, ...] = (
    MediaProvider("x", "X / Twitter", ("x.com", "twitter.com")),
    MediaProvider("tiktok", "TikTok", ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com")),
    MediaProvider("instagram", "Instagram / Reels", ("instagram.com",)),
    MediaProvider("threads", "Threads", ("threads.com", "threads.net")),
    MediaProvider("youtube", "YouTube / Shorts", ("youtube.com", "youtu.be")),
    MediaProvider("reddit", "Reddit", ("reddit.com", "redd.it", "v.redd.it")),
    MediaProvider("twitch", "Twitch", ("twitch.tv", "clips.twitch.tv")),
    MediaProvider("facebook", "Facebook", ("facebook.com", "fb.watch")),
    MediaProvider("vimeo", "Vimeo", ("vimeo.com",)),
    MediaProvider("streamable", "Streamable", ("streamable.com",)),
    MediaProvider("imgur", "Imgur", ("imgur.com", "i.imgur.com")),
    MediaProvider("tumblr", "Tumblr", ("tumblr.com",)),
    MediaProvider("bluesky", "Bluesky", ("bsky.app",)),
    MediaProvider("pinterest", "Pinterest", ("pinterest.com", "pin.it")),
    MediaProvider("medal", "Medal.tv", ("medal.tv",)),
    MediaProvider("kick", "Kick", ("kick.com",)),
    MediaProvider("ninegag", "9GAG", ("9gag.com",)),
    MediaProvider("coub", "Coub", ("coub.com",)),
    MediaProvider("vk", "VK Video", ("vk.com", "vkvideo.ru")),
    MediaProvider("googledrive", "Google Drive", ("drive.google.com",)),
    MediaProvider("dropbox", "Dropbox", ("dropbox.com",)),
)
_PROVIDER_KEYS = frozenset(item.key for item in PROVIDERS)
_ALL_POLICY_KEYS = frozenset((*_PROVIDER_KEYS, "direct"))

_DEFAULT_EXTRACT_CONCURRENCY = 2
_MAX_INFLIGHT_EXTRACT_REQUESTS = 12
_DEFAULT_EXTRACT_TIMEOUT_SECONDS = 12.0
_DEFAULT_CACHE_MAX = 256
_POSITIVE_CACHE_TTL_SECONDS = 15 * 60.0
_NEGATIVE_CACHE_TTL_SECONDS = 90.0

_RESOLVER_LOOP: asyncio.AbstractEventLoop | None = None
_RESOLVER_SEMAPHORE: asyncio.Semaphore | None = None
_RESOLVER_INFLIGHT: dict[tuple[str, int], asyncio.Task[MediaResolution]] = {}
_RESOLUTION_CACHE: dict[tuple[str, int], tuple[float, MediaResolution]] = {}
_PROVIDER_HEALTH: dict[str, dict[str, Any]] = {}


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else default
    except Exception:
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(value)
    except Exception:
        return int(default)


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name, str(default)) or default).strip())
    except Exception:
        value = int(default)
    return max(int(minimum), min(int(maximum), value))


def _extract_concurrency() -> int:
    return _env_int(
        "DANK_SHARE_ROUTER_MEDIA_EXTRACT_CONCURRENCY",
        _DEFAULT_EXTRACT_CONCURRENCY,
        minimum=1,
        maximum=4,
    )


def _cache_max() -> int:
    return _env_int(
        "DANK_SHARE_ROUTER_MEDIA_CACHE_MAX",
        _DEFAULT_CACHE_MAX,
        minimum=32,
        maximum=2048,
    )


# Protect real threads even after asyncio.wait_for times out. Unlike the
# async semaphore, this is not released until yt-dlp actually returns.
_EXTRACT_THREAD_SLOTS = threading.BoundedSemaphore(_extract_concurrency())


def _extract_timeout_seconds() -> float:
    try:
        raw = float(
            str(
                os.getenv(
                    "DANK_SHARE_ROUTER_MEDIA_EXTRACT_TIMEOUT_SECONDS",
                    str(_DEFAULT_EXTRACT_TIMEOUT_SECONDS),
                )
                or _DEFAULT_EXTRACT_TIMEOUT_SECONDS
            ).strip()
        )
    except Exception:
        raw = _DEFAULT_EXTRACT_TIMEOUT_SECONDS
    return max(4.0, min(raw, 30.0))


def _host_matches(host: str, root: str) -> bool:
    host = str(host or "").lower().strip(".")
    root = str(root or "").lower().strip(".")
    return bool(host and root and (host == root or host.endswith("." + root)))


def _youtube_proxy_url() -> str:
    """Optional residential egress for YouTube extraction.

    Set DANK_SHARE_ROUTER_YOUTUBE_PROXY to an http(s) proxy URL (credentials
    may be embedded, e.g. http://user:pass@100.64.0.5:8888). The value is only
    ever handed to yt-dlp; it is never logged and never appears in failure
    categories. Empty or non-http(s) values are ignored.
    """
    raw = _safe_str(os.getenv("DANK_SHARE_ROUTER_YOUTUBE_PROXY"))
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except Exception:
        return ""
    if str(parsed.scheme or "").lower() not in {"http", "https"}:
        return ""
    if not parsed.hostname:
        return ""
    return raw


# Failure categories where the proxy demonstrably transported the request and
# the provider rendered a verdict: a direct retry cannot change the answer.
_PROXY_VERDICT_REASONS = frozenset(
    {
        "provider_bot_verification",
        "provider_login_required",
        "provider_private_or_restricted",
        "provider_video_unavailable",
        "provider_no_downloadable_formats",
        "provider_rate_limited",
        "provider_forbidden",
        "provider_extractor_incompatible",
    }
)


def _clean_input_url(value: str) -> str:
    return _safe_str(value).rstrip(".,)]}")


def _parsed_http_url(value: str):
    raw = _clean_input_url(value)
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except Exception:
        return None
    if str(parsed.scheme or "").lower() not in {"http", "https"}:
        return None
    if not parsed.hostname:
        return None
    # Avoid even classifying private/LAN media as a supported provider.
    # The actual outbound media fetch uses a separate public-only DNS resolver.
    if not is_safe_media_download_url(raw):
        return None
    # Never hand credential-bearing or nonstandard-port links to yt-dlp.
    if parsed.username or parsed.password:
        return None
    try:
        if parsed.port not in {None, 80, 443}:
            return None
    except ValueError:
        return None
    return parsed


def _path_extension(parsed: Any) -> str:
    path = str(getattr(parsed, "path", "") or "").lower()
    for ext in _VIDEO_EXTENSIONS:
        if path.endswith(ext):
            return ext
    return ""


def provider_for_url(value: str) -> str:
    parsed = _parsed_http_url(value)
    if parsed is None:
        return ""
    host = str(parsed.hostname or "").lower().strip(".")
    # Dropbox share pages carry the file name (and its video extension) in
    # the path, so the extension shortcut would misroute them to the direct
    # lane, which cannot pass the share-page interstitial. Dropbox's own
    # extractor rewrites the share link into a real download.
    if _host_matches(host, "dropbox.com"):
        return "dropbox"
    if _path_extension(parsed) or str(parsed.path or "").lower().endswith(tuple(_MANIFEST_EXTENSIONS)):
        return "direct"
    for provider in PROVIDERS:
        if any(_host_matches(host, root) for root in provider.hosts):
            return provider.key
    return ""


def is_threads_post_url(value: str) -> bool:
    """Only a Threads post or share permalink, never a profile/feed URL."""
    if provider_for_url(value) != "threads":
        return False
    parsed = _parsed_http_url(value)
    return bool(parsed and (
        _THREADS_POST_PATH_RE.fullmatch(parsed.path or "")
        or _THREADS_SHORT_PATH_RE.fullmatch(parsed.path or "")
    ))


def provider_label(provider: str) -> str:
    key = _safe_str(provider).lower()
    if key == "direct":
        return "Direct media"
    for item in PROVIDERS:
        if item.key == key:
            return item.label
    return key or "Unknown"


def _filtered_query(parsed: Any, provider: str) -> str:
    if provider == "direct":
        return str(parsed.query or "")
    kept: list[tuple[str, str]] = []
    for key, value in parse_qsl(str(parsed.query or ""), keep_blank_values=True):
        lowered = str(key or "").lower()
        if lowered.startswith("utm_") or lowered in _TRACKING_QUERY_KEYS:
            continue
        kept.append((key, value))
    return urlencode(kept, doseq=True)


def _youtube_video_id(parsed: Any) -> str:
    host = str(parsed.hostname or "").lower().strip(".")
    path_parts = [part for part in str(parsed.path or "").split("/") if part]
    if _host_matches(host, "youtu.be") and path_parts:
        return path_parts[0]
    if _host_matches(host, "youtube.com"):
        if str(parsed.path or "").rstrip("/") == "/watch":
            for key, value in parse_qsl(str(parsed.query or ""), keep_blank_values=True):
                if key == "v" and value:
                    return value
        if len(path_parts) >= 2 and path_parts[0].lower() in {"shorts", "live", "embed"}:
            return path_parts[1]
    return ""


def _google_drive_file_id(parsed: Any) -> str:
    match = _GOOGLE_DRIVE_FILE_RE.search(str(parsed.path or ""))
    if match:
        return match.group(1)
    for key, value in parse_qsl(str(parsed.query or ""), keep_blank_values=True):
        if key == "id" and value:
            return value
    return ""


def canonicalize_media_url(value: str) -> str:
    parsed = _parsed_http_url(value)
    if parsed is None:
        return _clean_input_url(value)

    provider = provider_for_url(value)
    host = str(parsed.hostname or "").lower().strip(".")
    scheme = str(parsed.scheme or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return _clean_input_url(value)
    netloc = host if not port else f"{host}:{port}"
    path = str(parsed.path or "") or "/"

    if provider == "threads":
        # Older .net links and newer .com links refer to the same post.
        netloc = "www.threads.com"

    if provider == "x":
        match = _X_STATUS_PATH_RE.match(path)
        if match:
            handle, status_id = match.groups()
            return f"https://x.com/{handle}/status/{status_id}"

    if provider == "youtube":
        video_id = _youtube_video_id(parsed)
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"

    if provider == "googledrive":
        file_id = _google_drive_file_id(parsed)
        if file_id:
            return f"https://drive.google.com/file/d/{file_id}/view"

    query = _filtered_query(parsed, provider)
    return urlunsplit((scheme, netloc, path, query, ""))


def media_url_identity(value: str) -> str:
    canonical = canonicalize_media_url(value)
    parsed = _parsed_http_url(canonical)
    if parsed is None:
        return canonical
    provider = provider_for_url(canonical)

    if provider == "x":
        match = _X_STATUS_PATH_RE.match(str(parsed.path or ""))
        if match:
            return f"x-status:{match.group(2)}"

    if provider == "youtube":
        video_id = _youtube_video_id(parsed)
        if video_id:
            return f"youtube:{video_id}"

    if provider == "tiktok":
        match = _TIKTOK_VIDEO_RE.search(str(parsed.path or ""))
        if match:
            return f"tiktok:{match.group(1)}"

    if provider == "instagram":
        match = _INSTAGRAM_MEDIA_RE.search(str(parsed.path or ""))
        if match:
            return f"instagram:{match.group(1)}"

    if provider == "threads":
        path = str(parsed.path or "")
        match = _THREADS_POST_PATH_RE.fullmatch(path)
        if match:
            return f"threads:{match.group(1)}"
        # /t/ contains the actual post shortcode, unlike /share/ tokens.
        match = re.fullmatch(r"/t/([A-Za-z0-9_-]+)/?", path, re.IGNORECASE)
        if match:
            return f"threads:{match.group(1)}"

    if provider == "reddit":
        match = _REDDIT_POST_RE.search(str(parsed.path or ""))
        if match:
            return f"reddit:{match.group(1)}"

    if provider == "medal":
        match = _MEDAL_CLIP_RE.search(str(parsed.path or ""))
        if match:
            return f"medal:{match.group(1)}"

    if provider == "kick":
        match = _KICK_CLIP_RE.search(canonical)
        if match:
            return f"kick:clip_{match.group(1)}"

    if provider == "vk":
        # Share URLs may carry the video id only in the ?z= query parameter.
        match = _VK_VIDEO_RE.search(canonical)
        if match:
            return f"vk:{match.group(1)}"

    if provider == "googledrive":
        file_id = _google_drive_file_id(parsed)
        if file_id:
            return f"googledrive:{file_id}"

    if provider:
        return f"{provider}:{canonical}"
    return canonical




# Redirect-only share URLs from recognized providers. Full video permalinks
# (including youtu.be -> watch and ordinary social posts) remain on the
# existing canonicalizer/extractor path without extra network requests.
_TIKTOK_SHORT_PATH_RE = re.compile(r"^/t/[A-Za-z0-9_-]+/?$", re.IGNORECASE)
_SHARE_TOKEN_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]+/?$")
_SHARE_PATH_RE = re.compile(r"^/share/(?:r|v|p|reel|video|post)/[A-Za-z0-9_-]+/?$", re.IGNORECASE)
# Facebook also issues generic share links with a single opaque token and no
# type segment (e.g. /share/1AbC2dEfG/). A lone type segment (/share/r/) is an
# incomplete typed link, not a token, so the reserved names are excluded.
_FACEBOOK_GENERIC_SHARE_PATH_RE = re.compile(
    r"^/share/(?!(?:r|v|p|reel|video|post)/?$)[A-Za-z0-9_-]+/?$", re.IGNORECASE
)
_REDDIT_SHARE_PATH_RE = re.compile(r"^/r/[^/]+/s/[A-Za-z0-9_-]+/?$", re.IGNORECASE)
_SHORT_SHARE_TIMEOUT_SECONDS = 6.0


def _short_share_provider(value: str) -> str:
    parsed = _parsed_http_url(value)
    if parsed is None:
        return ""
    provider = provider_for_url(value)
    host = str(parsed.hostname or "").lower().strip(".")
    path = str(parsed.path or "")
    if provider == "tiktok":
        if _TIKTOK_SHORT_PATH_RE.fullmatch(path):
            return provider
        if host in {"vm.tiktok.com", "vt.tiktok.com"} and _SHARE_TOKEN_PATH_RE.fullmatch(path):
            return provider
    elif provider == "facebook":
        if host == "fb.watch" and _SHARE_TOKEN_PATH_RE.fullmatch(path):
            return provider
        if _host_matches(host, "facebook.com") and (
            _SHARE_PATH_RE.fullmatch(path) or _FACEBOOK_GENERIC_SHARE_PATH_RE.fullmatch(path)
        ):
            return provider
    elif provider == "reddit":
        if host == "redd.it" and _SHARE_TOKEN_PATH_RE.fullmatch(path):
            return provider
        if _host_matches(host, "reddit.com") and _REDDIT_SHARE_PATH_RE.fullmatch(path):
            return provider
    elif provider == "instagram":
        if _host_matches(host, "instagram.com") and _SHARE_PATH_RE.fullmatch(path):
            return provider
    elif provider == "pinterest":
        if host == "pin.it" and _SHARE_TOKEN_PATH_RE.fullmatch(path):
            return provider
    elif provider == "threads":
        if _THREADS_SHORT_PATH_RE.fullmatch(path):
            return provider
    return ""


class _ThreadsPostMetadata(HTMLParser):
    """Only use an explicitly advertised post permalink, not embedded media."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.canonical = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        fields = dict(attrs)
        if str(fields.get("property") or "").lower() == "og:url":
            self.canonical = fields.get("content") or ""


def _threads_post_from_html(payload: bytes) -> str:
    if len(payload) > 131072:
        return ""
    parser = _ThreadsPostMetadata()
    try:
        parser.feed(payload.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return ""
    canonical = canonicalize_media_url(parser.canonical)
    parsed = _parsed_http_url(canonical)
    if (parsed and provider_for_url(canonical) == "threads"
            and _THREADS_POST_PATH_RE.fullmatch(parsed.path or "")):
        return canonical
    return ""


async def _expand_short_share_url(value: str) -> str:
    """Resolve a known provider's share redirect using the public-only network owner."""
    provider = _short_share_provider(value)
    if not provider or not is_safe_media_download_url(value):
        return ""
    try:
        timeout = aiohttp.ClientTimeout(
            total=_SHORT_SHARE_TIMEOUT_SECONDS,
            connect=3.0,
            sock_read=4.0,
        )
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=public_tcp_connector(limit=2),
        ) as session:
            response, final_url = await public_get(
                session,
                value,
                max_redirects=4,
                headers={"User-Agent": (
                    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
                    if provider == "threads" else "Mozilla/5.0"
                )},
            )
            try:
                canonical = canonicalize_media_url(final_url)
                if provider == "threads" and _short_share_provider(canonical):
                    # Threads /share and /t may expose the canonical post only
                    # in og:url. Read at most 128 KiB of the public response.
                    payload = await response.content.read(131073)
                    canonical = _threads_post_from_html(payload) or canonical
                # Accept only a supported, non-short permalink from the same
                # provider. No off-provider or nested shortlink extraction.
                if (
                    is_safe_media_download_url(canonical)
                    and provider_for_url(canonical) == provider
                    and not _short_share_provider(canonical)
                ):
                    if provider == "threads" and not _THREADS_POST_PATH_RE.fullmatch(
                        str(_parsed_http_url(canonical).path or "")
                    ):
                        return ""
                    if provider == "tiktok":
                        parsed = _parsed_http_url(canonical)
                        if parsed is None or not _TIKTOK_VIDEO_RE.search(str(parsed.path or "")):
                            return ""
                    return canonical
            finally:
                response.release()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        # Ordinary extraction and the source link remain available.
        pass
    return ""



def _parse_policy_list(name: str) -> set[str]:
    raw = _safe_str(os.getenv(name, ""))
    if not raw:
        return set()
    return {
        item.strip().lower()
        for item in raw.split(",")
        if item.strip().lower() in _ALL_POLICY_KEYS
    }


def media_provider_policy() -> dict[str, bool]:
    explicit_allow = _parse_policy_list("DANK_SHARE_ROUTER_MEDIA_PROVIDERS")
    blocked = _parse_policy_list("DANK_SHARE_ROUTER_MEDIA_BLOCKED_PROVIDERS")
    base = explicit_allow if explicit_allow else set(_ALL_POLICY_KEYS)
    return {key: (key in base and key not in blocked) for key in sorted(_ALL_POLICY_KEYS)}


def provider_allowed(provider: str) -> bool:
    key = _safe_str(provider).lower()
    return bool(key and media_provider_policy().get(key, False))


def _iter_entries(info: Any) -> list[Mapping[str, Any]]:
    if not isinstance(info, Mapping):
        return []
    entries = info.get("entries")
    if isinstance(entries, (list, tuple)):
        flattened: list[Mapping[str, Any]] = []
        for entry in entries:
            flattened.extend(_iter_entries(entry))
        return flattened
    return [info]


def _candidate_size(fmt: Mapping[str, Any]) -> int:
    return _safe_int(fmt.get("filesize") or fmt.get("filesize_approx"), 0)


_SAFE_REQUEST_HEADERS = {
    "accept",
    "accept-language",
    "origin",
    "referer",
    "user-agent",
}


def _safe_request_headers(*sources: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    merged: dict[str, str] = {}
    for source in sources:
        raw = source.get("http_headers")
        if not isinstance(raw, Mapping):
            continue
        for key, value in raw.items():
            name = _safe_str(key)
            text = _safe_str(value)
            if not name or not text or name.lower() not in _SAFE_REQUEST_HEADERS:
                continue
            merged[name] = text[:1000]
    return tuple(sorted(merged.items(), key=lambda item: item[0].lower()))


def _session_cookies_for_url(
    session_cookies: Any,
    url: str,
) -> tuple[tuple[str, str], ...]:
    """Filter extractor-session cookies to one media URL's host.

    ``session_cookies`` carries (domain, name, value) triples captured from
    the extractor's cookie jar. A cookie is kept only when its domain matches
    the URL host (exact host or a parent domain of it), so session state for
    one provider host can never ride along to another host.
    """
    try:
        host = str(urlsplit(url).hostname or "").lower().strip(".")
    except Exception:
        return ()
    if not host or not session_cookies:
        return ()
    merged: dict[str, str] = {}
    for item in session_cookies:
        try:
            domain, name, value = item
        except (TypeError, ValueError):
            continue
        domain = _safe_str(domain).lower().lstrip(".").strip(".")
        name = _safe_str(name)
        value = _safe_str(value)
        if not domain or not name or not value:
            continue
        if host != domain and not host.endswith("." + domain):
            continue
        merged[name[:200]] = value[:2000]
    return tuple(sorted(merged.items()))


def _manifest_candidate(fmt: Mapping[str, Any]) -> tuple[str, str, str]:
    protocol = _safe_str(fmt.get("protocol")).lower()
    url = _safe_str(fmt.get("manifest_url") or fmt.get("url"))
    ext = _safe_str(fmt.get("ext")).lower()
    if protocol in _MANIFEST_PROTOCOLS and is_safe_media_download_url(url):
        return url, protocol, ext
    return "", "", ""


def _playback_format_priority(ext: str, vcodec: str, acodec: str) -> int:
    """Favor broadly playable *existing* media without promising playback.

    Discord accepts several MP4 codecs, but attachment playback still depends
    on the device and client. Prefer MP4 H.264/AAC when the provider offers it.
    This never transcodes or invents a codec from a filename.
    """
    video = (vcodec or "").lower()
    audio = (acodec or "").lower()
    extension = (ext or "").lower()
    if extension == "gif":
        return 6
    avc = video == "h264" or video.startswith("avc1")
    aac = audio == "aac" or audio.startswith("mp4a")
    if extension == "mp4" and avc and aac:
        return 6
    if extension == "mp4" and avc and (not audio or audio == "none"):
        return 5
    if extension == "webm" and video.startswith(("vp8", "vp9")):
        return 4
    if avc:
        return 3
    if video.startswith(("hev1", "hvc1", "hevc", "h265", "av01", "av1", "vvc")):
        return 1
    return 2


def _audio_merge_priority(ext: str, acodec: str) -> int:
    """MP4-compatible audio should beat WebM/Opus when stream-copy merging."""
    audio = (acodec or "").lower()
    if (ext or "").lower() in {"m4a", "mp4", "aac"} and (
        audio == "aac" or audio.startswith("mp4a")
    ):
        return 3
    if audio in {"mp3", "mp4a"}:
        return 2
    return 1


def select_media_resolution(
    info: Any,
    *,
    source_url: str,
    provider: str,
    max_bytes: int,
    session_cookies: Any = (),
) -> MediaResolution:
    canonical = canonicalize_media_url(source_url)
    identity = media_url_identity(canonical)

    entries = _iter_entries(info)
    if any(
        bool(entry.get("is_live"))
        or _safe_str(entry.get("live_status")).lower() == "is_live"
        for entry in entries
    ):
        return MediaResolution(
            source_url=source_url,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="link",
            reason="live_stream_requires_player",
        )
    progressive: list[
        tuple[
            tuple[int, int, int, float, int],
            str,
            str,
            str,
            int,
            tuple[tuple[str, str], ...],
            tuple[tuple[str, str], ...],
        ]
    ] = []
    manifest: tuple[
        str,
        str,
        str,
        tuple[tuple[str, str], ...],
        tuple[tuple[str, str], ...],
    ] | None = None
    video_only: list[
        tuple[
            tuple[int, int, int, float, int],
            str,
            str,
            str,
            int,
            tuple[tuple[str, str], ...],
            tuple[tuple[str, str], ...],
        ]
    ] = []
    audio_only: list[
        tuple[
            tuple[int, float, int],
            str,
            str,
            str,
            int,
            tuple[tuple[str, str], ...],
            tuple[tuple[str, str], ...],
        ]
    ] = []
    saw_separate_video = False
    saw_fragmented = False

    for entry in entries:
        formats = entry.get("formats")
        pool: list[Mapping[str, Any]] = []
        if isinstance(formats, list):
            pool.extend(item for item in formats if isinstance(item, Mapping))
        pool.append(entry)

        for fmt in pool:
            url = _safe_str(fmt.get("url"))
            protocol = _safe_str(fmt.get("protocol")).lower()
            ext = _safe_str(fmt.get("ext")).lower().lstrip(".")
            if not protocol and url:
                try:
                    protocol = str(urlsplit(url).scheme or "").lower()
                except Exception:
                    protocol = ""

            fragments = fmt.get("fragments")
            is_fragmented = isinstance(fragments, (list, tuple)) and bool(fragments)
            if is_fragmented:
                saw_fragmented = True
                if manifest is None and is_safe_media_download_url(
                    _safe_str(fmt.get("manifest_url") or url)
                ):
                    manifest_url = _safe_str(fmt.get("manifest_url") or url)
                    manifest = (
                        manifest_url,
                        protocol or "fragmented",
                        ext,
                        _safe_request_headers(entry, fmt),
                        _session_cookies_for_url(session_cookies, manifest_url),
                    )

            if (
                url
                and not is_fragmented
                and protocol in _PROGRESSIVE_PROTOCOLS
                and is_safe_media_download_url(url)
            ):
                vcodec = _safe_str(fmt.get("vcodec")).lower()
                acodec = _safe_str(fmt.get("acodec")).lower()
                size = _candidate_size(fmt)
                if size > max_bytes > 0:
                    continue
                headers = _safe_request_headers(entry, fmt)

                cookies = _session_cookies_for_url(session_cookies, url)

                if vcodec == "none" and acodec != "none":
                    if not ext or ext in _AUDIO_EXTENSIONS:
                        try:
                            abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
                        except Exception:
                            abr = 0.0
                        size_score = -size if size > 0 else 0
                        audio_only.append(
                            (
                                (_audio_merge_priority(ext, acodec), abr, size_score),
                                url,
                                protocol,
                                ext,
                                size,
                                headers,
                                cookies,
                            )
                        )
                    continue

                if vcodec != "none" or ext == "gif":
                    if ext and ext not in _PROGRESSIVE_EXTENSIONS:
                        continue
                    if acodec == "none" and ext != "gif":
                        saw_separate_video = True
                        height = _safe_int(fmt.get("height"), 0)
                        try:
                            tbr = float(fmt.get("tbr") or 0.0)
                        except Exception:
                            tbr = 0.0
                        size_score = -size if size > 0 else 0
                        video_only.append(
                            (
                                (
                                    _playback_format_priority(ext, vcodec, acodec),
                                    int(size > 0),
                                    height,
                                    tbr,
                                    size_score,
                                ),
                                url,
                                protocol,
                                ext,
                                size,
                                headers,
                                cookies,
                            )
                        )
                    else:
                        height = _safe_int(fmt.get("height"), 0)
                        try:
                            tbr = float(fmt.get("tbr") or 0.0)
                        except Exception:
                            tbr = 0.0
                        size_score = -size if size > 0 else 0
                        progressive.append(
                            (
                                (
                                    _playback_format_priority(ext, vcodec, acodec),
                                    int(size > 0),
                                    height,
                                    tbr,
                                    size_score,
                                ),
                                url,
                                protocol,
                                ext,
                                size,
                                headers,
                                cookies,
                            )
                        )

            if manifest is None:
                candidate = _manifest_candidate(fmt)
                if candidate[0]:
                    manifest = (
                        candidate[0],
                        candidate[1],
                        candidate[2],
                        _safe_request_headers(entry, fmt),
                        _session_cookies_for_url(session_cookies, candidate[0]),
                    )

    if progressive:
        progressive.sort(key=lambda item: item[0], reverse=True)
        _, url, protocol, ext, size, request_headers, request_cookies = progressive[0]
        alternatives: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        alternative_cookies: list[tuple[tuple[str, str], ...]] = []
        # An HD CDN may expire or be larger than its declared size; an SD or
        # alternate format from the SAME metadata response can still work.
        # No new extraction, arbitrary URL or unlimited fallback waterfall.
        for candidate in progressive[1:]:
            if candidate[3] != ext or candidate[1] == url:
                continue
            alternatives.append((candidate[1], candidate[5]))
            alternative_cookies.append(candidate[6])
            break
        return MediaResolution(
            source_url=source_url,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="progressive",
            media_url=url,
            protocol=protocol,
            ext=ext,
            known_size=size,
            request_headers=request_headers,
            request_cookies=request_cookies,
            alternate_progressive=tuple(alternatives),
            alternate_request_cookies=tuple(alternative_cookies),
        )

    if video_only and audio_only:
        video_only.sort(key=lambda item: item[0], reverse=True)
        audio_only.sort(key=lambda item: item[0], reverse=True)
        for video in video_only:
            for audio in audio_only:
                known_total = int(video[4] or 0) + int(audio[4] or 0)
                if known_total > max_bytes > 0:
                    continue
                return MediaResolution(
                    source_url=source_url,
                    canonical_url=canonical,
                    identity=identity,
                    provider=provider,
                    delivery="merge",
                    media_url=video[1],
                    audio_url=audio[1],
                    protocol=video[2],
                    audio_protocol=audio[2],
                    ext=video[3],
                    audio_ext=audio[3],
                    known_size=video[4],
                    audio_known_size=audio[4],
                    request_headers=video[5],
                    audio_request_headers=audio[5],
                    request_cookies=video[6],
                    audio_request_cookies=audio[6],
                    reason="separate_audio_video_requires_merge",
                )

    if manifest is not None:
        url, protocol, ext, request_headers, request_cookies = manifest
        return MediaResolution(
            source_url=source_url,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="manifest",
            media_url=url,
            protocol=protocol,
            ext=ext,
            request_headers=request_headers,
            request_cookies=request_cookies,
            reason="manifest_requires_controlled_transcode_or_player",
        )

    reason = "no_safe_progressive_format"
    if saw_separate_video:
        reason = "separate_audio_video_requires_merge"
    elif saw_fragmented:
        reason = "fragmented_media_requires_controlled_download"
    return MediaResolution(
        source_url=source_url,
        canonical_url=canonical,
        identity=identity,
        provider=provider,
        delivery="link",
        reason=reason,
    )


# The real _extract_info_sync records its yt-dlp session cookies here (same
# worker thread) so the guarded session variant can hand them to the
# resolver without changing _extract_info_sync's long-standing return
# contract. Test doubles that replace _extract_info_sync never set this, so
# they simply yield no cookies.
_EXTRACT_SESSION = threading.local()


def _cookiejar_snapshot(ydl: Any) -> tuple[tuple[str, str, str], ...]:
    """(domain, name, value) triples from a yt-dlp cookie jar. Never logged."""
    jar = getattr(ydl, "cookiejar", None)
    if jar is None:
        return ()
    snapshot: list[tuple[str, str, str]] = []
    try:
        cookies = list(jar)
    except Exception:
        return ()
    for cookie in cookies:
        domain = _safe_str(getattr(cookie, "domain", ""))
        name = _safe_str(getattr(cookie, "name", ""))
        value = _safe_str(getattr(cookie, "value", ""))
        if domain and name and value:
            snapshot.append((domain, name, value))
    return tuple(snapshot)


def _extract_info_with_session_guarded_sync(
    canonical_url: str,
) -> tuple[Any, tuple[tuple[str, str, str], ...]]:
    if not _EXTRACT_THREAD_SLOTS.acquire(blocking=False):
        return ExtractionFailure("extractor_thread_capacity_busy"), ()
    try:
        _EXTRACT_SESSION.cookies = ()
        info = _extract_info_sync(canonical_url)
        cookies = tuple(getattr(_EXTRACT_SESSION, "cookies", ()) or ())
        return info, cookies
    finally:
        _EXTRACT_SESSION.cookies = ()
        _EXTRACT_THREAD_SLOTS.release()


def _extract_info_guarded_sync(canonical_url: str) -> Any:
    info, _cookies = _extract_info_with_session_guarded_sync(canonical_url)
    return info


# The pinned Threads extractor's unverified mode: on a /share/ page whose
# og:url does not identify a post, it falls back to the first video on the
# page and says so through this warning. That fallback must never reach a
# member (the page is full of unrelated recommendations), so for Threads
# /share/ extractions the warning is captured and treated as unresolved.
_THREADS_SHARE_FALLBACK_WARNING = "Could not determine which post this link points to"
_THREADS_SHARE_PATH_RE = re.compile(r"^/share/[A-Za-z0-9_-]+/?$", re.IGNORECASE)


class _WarningLog:
    """Minimal yt-dlp logger that only records warnings for later checks."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, message: Any, *args: Any, **kwargs: Any) -> None:
        pass

    def info(self, message: Any, *args: Any, **kwargs: Any) -> None:
        pass

    def warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(str(message))

    def error(self, message: Any, *args: Any, **kwargs: Any) -> None:
        pass


def _is_threads_share_url(value: str) -> bool:
    if provider_for_url(value) != "threads":
        return False
    parsed = _parsed_http_url(value)
    if parsed is None:
        return False
    return bool(_THREADS_SHARE_PATH_RE.fullmatch(str(parsed.path or "")))


def _threads_share_verdict(info: Any, warnings: list[str]) -> Any:
    """Reject a Threads /share/ extraction the extractor could not verify.

    With a usable og:url the pinned extractor exact-matches that post and
    stays silent; without one it warns and guesses. Only the silent,
    verified result may pass.
    """
    if any(_THREADS_SHARE_FALLBACK_WARNING in warning for warning in warnings):
        return ExtractionFailure("short_share_unresolved")
    return info


def _extract_info_sync(canonical_url: str, provider: str = "") -> Any:
    try:
        import yt_dlp
    except Exception:
        return ExtractionFailure("extractor_unavailable")

    # YouTube's JS challenges require yt-dlp-ejs plus a local runtime.
    # Never fetch untrusted scripts at runtime or assume a JS binary exists
    # on Discloud; if neither is installed the normal link fallback remains.
    js_runtime = "deno" if shutil.which("deno") else (
        "node" if shutil.which("node") else ""
    )
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 6,
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 0,
        "playlistend": 1,
    }
    if js_runtime:
        options["js_runtimes"] = {js_runtime: {}}
    # Threads /share/ extractions carry a warning capture so the unverified
    # first-video fallback can be rejected after the run (see
    # _threads_share_verdict). All other extractions keep the default
    # warning behaviour untouched.
    warning_log = _WarningLog() if _is_threads_share_url(canonical_url) else None
    if warning_log is not None:
        options["logger"] = warning_log

    def _run(extra_options: Optional[Mapping[str, Any]] = None) -> Any:
        merged = dict(options)
        if extra_options:
            merged.update(extra_options)
        with yt_dlp.YoutubeDL(merged) as ydl:
            info = ydl.extract_info(canonical_url, download=False)
            # Capture the anonymous session cookies before the context
            # manager discards the jar: some provider CDNs (TikTok) bind
            # their signed media URLs to this exact session and refuse
            # cookie-less transfers. Values are never logged or persisted.
            _EXTRACT_SESSION.cookies = _cookiejar_snapshot(ydl)
            return info

    # Residential egress for YouTube only. A datacenter IP is the single most
    # bot-walled client shape for the YouTube player API; routing extraction
    # through a residential proxy (e.g. a home connection over Tailscale) is
    # the highest-leverage mitigation. Other providers keep the direct path.
    # The provider is derived from the canonical URL unless a caller passes
    # it explicitly, so the long-standing single-argument call contract (and
    # test doubles that replace this function) keep working unchanged.
    effective_provider = provider or provider_for_url(canonical_url)
    proxy_url = _youtube_proxy_url() if effective_provider == "youtube" else ""
    if proxy_url:
        try:
            return _run({"proxy": proxy_url})
        except Exception as exc:
            reason = _classify_extraction_failure(exc)
            if reason in _PROXY_VERDICT_REASONS:
                # The proxy transported the request and the provider rendered
                # a verdict; a direct retry cannot change it.
                return ExtractionFailure(reason)
            # Transport/proxy failure (proxy host asleep, tunnel down, ...):
            # fail open to a direct attempt so a dead proxy never makes
            # things worse than having no proxy configured at all.
    try:
        info = _run()
    except Exception as exc:
        return ExtractionFailure(_classify_extraction_failure(exc))
    if warning_log is not None:
        return _threads_share_verdict(info, warning_log.warnings)
    return info


def _health_bucket(provider: str) -> dict[str, Any]:
    key = provider or "unknown"
    bucket = _PROVIDER_HEALTH.get(key)
    if bucket is None:
        bucket = {
            "attempts": 0,
            "progressive": 0,
            "manifest": 0,
            "merge": 0,
            "fallback": 0,
            "cache_hits": 0,
            "coalesced": 0,
            "last_reason": "",
        }
        _PROVIDER_HEALTH[key] = bucket
    return bucket


def _record(provider: str, field: str, *, reason: str = "") -> None:
    bucket = _health_bucket(provider)
    bucket[field] = int(bucket.get(field, 0) or 0) + 1
    if reason:
        bucket["last_reason"] = _safe_str(reason)[:120]


def _resolution_cache_ttl(resolution: MediaResolution) -> float:
    """Never cache a recognized expiring signed media URL past its expiry.

    CDN URLs often expire well before the old fixed 15-minute metadata cache.
    Treat common Unix-second expiration parameters as bounds; unknown token
    formats keep the existing TTL and never make authorization claims.
    """
    ttl = (
        _POSITIVE_CACHE_TTL_SECONDS
        if resolution.delivery in {"progressive", "manifest", "merge"}
        else _NEGATIVE_CACHE_TTL_SECONDS
    )
    if resolution.delivery == "link":
        return ttl
    for url in (resolution.media_url, resolution.audio_url):
        if not url:
            continue
        try:
            query = parse_qsl(urlsplit(url).query, keep_blank_values=False)
        except (TypeError, ValueError):
            continue
        for key, value in query:
            if key.lower() not in {"expire", "expires", "exp"}:
                continue
            # Unix seconds only. An arbitrary short number is not an epoch.
            if not str(value).isdigit() or not (10 <= len(str(value)) <= 11):
                continue
            expiration = int(value)
            # Leave room for network fetch/Discord upload after extraction.
            ttl = min(ttl, max(0.0, expiration - time.time() - 30.0))
    return max(0.0, ttl)


def _prune_cache(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else float(now)
    for key, (expires_at, _resolution) in list(_RESOLUTION_CACHE.items()):
        if current >= float(expires_at):
            _RESOLUTION_CACHE.pop(key, None)
    limit = _cache_max()
    if len(_RESOLUTION_CACHE) <= limit:
        return
    ordered = sorted(_RESOLUTION_CACHE.items(), key=lambda item: float(item[1][0]))
    for key, _value in ordered[: max(0, len(_RESOLUTION_CACHE) - limit)]:
        _RESOLUTION_CACHE.pop(key, None)


def _ensure_async_state() -> asyncio.Semaphore:
    global _RESOLVER_LOOP
    global _RESOLVER_SEMAPHORE

    loop = asyncio.get_running_loop()
    if _RESOLVER_LOOP is not loop:
        _RESOLVER_LOOP = loop
        _RESOLVER_SEMAPHORE = asyncio.Semaphore(_extract_concurrency())
        _RESOLVER_INFLIGHT.clear()
    assert _RESOLVER_SEMAPHORE is not None
    return _RESOLVER_SEMAPHORE


async def _resolve_extracted(
    source_url: str,
    canonical: str,
    provider: str,
    max_bytes: int,
) -> MediaResolution:
    semaphore = _ensure_async_state()
    _record(provider, "attempts")
    session_cookies: tuple[tuple[str, str, str], ...] = ()
    async with semaphore:
        try:
            info, session_cookies = await asyncio.wait_for(
                asyncio.to_thread(_extract_info_with_session_guarded_sync, canonical),
                timeout=_extract_timeout_seconds(),
            )
        except asyncio.TimeoutError:
            info = ExtractionFailure("provider_extract_timeout")
        except Exception:
            info = ExtractionFailure("extract_failed")

    if info is None or isinstance(info, ExtractionFailure):
        reason = info.reason if isinstance(info, ExtractionFailure) else "extract_failed"
        resolution = MediaResolution(
            source_url=source_url,
            canonical_url=canonical,
            identity=media_url_identity(canonical),
            provider=provider,
            delivery="link",
            reason=reason,
        )
    else:
        # The extractor consumed the resolved permalink, so metadata identity
        # must use that permalink, not the user's original short share URL.
        resolution = select_media_resolution(
            info,
            source_url=canonical,
            provider=provider,
            max_bytes=max_bytes,
            session_cookies=session_cookies,
        )
        # Keep the real provider title with the already-cached resolution.
        # No second extractor request is needed for Discord presentation.
        resolution = replace(resolution, title=title_from_extraction(info))
        if provider == "threads" and _is_threads_share_url(canonical):
            # The extractor resolved the opaque /share/ token to a verified
            # post. Identity and canonical URL must name that post, not the
            # token, so dedupe/caching match a direct post link.
            extracted_code = _safe_str(info.get("id")) if isinstance(info, Mapping) else ""
            updates: dict[str, str] = {}
            if extracted_code:
                updates["identity"] = f"threads:{extracted_code}"
            webpage = canonicalize_media_url(
                _safe_str(info.get("webpage_url")) if isinstance(info, Mapping) else ""
            )
            webpage_parsed = _parsed_http_url(webpage)
            if (
                provider_for_url(webpage) == "threads"
                and webpage_parsed is not None
                and _THREADS_POST_PATH_RE.fullmatch(str(webpage_parsed.path or ""))
            ):
                updates["canonical_url"] = webpage
            if updates:
                resolution = replace(resolution, **updates)
        if resolution.source_url != source_url:
            resolution = replace(resolution, source_url=source_url)

    if resolution.delivery == "progressive":
        _record(provider, "progressive")
    elif resolution.delivery == "manifest":
        _record(provider, "manifest", reason=resolution.reason)
    elif resolution.delivery == "merge":
        _record(provider, "merge", reason=resolution.reason)
    else:
        _record(provider, "fallback", reason=resolution.reason)
    return resolution


async def resolve_media_url(value: str, *, max_bytes: int) -> MediaResolution:
    source = _clean_input_url(value)
    canonical = canonicalize_media_url(source)
    provider = provider_for_url(canonical)
    identity = media_url_identity(canonical)

    if not provider:
        return MediaResolution(
            source_url=source,
            canonical_url=canonical,
            identity=identity,
            provider="",
            delivery="link",
            reason="unsupported_provider",
        )

    if provider == "threads" and not is_threads_post_url(canonical):
        return MediaResolution(
            source_url=source, canonical_url=canonical, identity=identity,
            provider=provider, delivery="link", reason="unsupported_post_url",
        )

    if not provider_allowed(provider):
        _record(provider, "fallback", reason="provider_disabled")
        return MediaResolution(
            source_url=source,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="link",
            reason="provider_disabled",
        )

    if _short_share_provider(canonical):
        # Limit redirect resolution with the same bounded extraction budget.
        semaphore = _ensure_async_state()
        async with semaphore:
            expanded = await _expand_short_share_url(canonical)
        if expanded:
            canonical = expanded
            identity = media_url_identity(expanded)
        elif provider == "threads" and not re.fullmatch(
            r"/t/[A-Za-z0-9_-]+/?", str(urlsplit(canonical).path or ""), re.IGNORECASE
        ):
            # /share/ tokens do not identify a post, so this used to stop here
            # with short_share_unresolved. The pinned Threads extractor can
            # identify the post itself: it reads the target from the page's
            # og:url and exact-matches that post, failing when the target is
            # absent. Its one unsafe mode — no og:url, where it would fall
            # back to the first video on the page — is rejected inside
            # _extract_info_sync, which turns the extractor's own
            # "could not determine which post" warning into
            # short_share_unresolved. Let extraction run: an unverified
            # result can never reach delivery. /t/<code> links need none of
            # this; the code in the URL is the exact shortcode.
            pass

    if provider == "direct":
        if is_safe_media_download_url(canonical):
            parsed = urlsplit(canonical)
            lower_path = str(parsed.path or "").lower()
            manifest_ext = next(
                (ext for ext in _MANIFEST_EXTENSIONS if lower_path.endswith(ext)),
                "",
            )
            if manifest_ext:
                return MediaResolution(
                    source_url=source,
                    canonical_url=canonical,
                    identity=identity,
                    provider=provider,
                    delivery="manifest",
                    media_url=canonical,
                    protocol="m3u8_native" if manifest_ext == ".m3u8" else "http_dash_segments",
                    ext=manifest_ext.lstrip("."),
                    reason="manifest_requires_controlled_transcode_or_player",
                )
            return MediaResolution(
                source_url=source,
                canonical_url=canonical,
                identity=identity,
                provider=provider,
                delivery="progressive",
                media_url=canonical,
                protocol=str(parsed.scheme or "").lower(),
                ext=_path_extension(parsed).lstrip("."),
            )
        return MediaResolution(
            source_url=source,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="link",
            reason="unsafe_direct_media_url",
        )

    cache_key = (identity, max(0, int(max_bytes or 0)))
    now = time.monotonic()
    _prune_cache(now)
    cached = _RESOLUTION_CACHE.get(cache_key)
    if cached is not None and now < float(cached[0]):
        _record(provider, "cache_hits")
        return cached[1]

    _ensure_async_state()
    existing = _RESOLVER_INFLIGHT.get(cache_key)
    if existing is not None and not existing.done():
        _record(provider, "coalesced")
        return await asyncio.shield(existing)

    if len(_RESOLVER_INFLIGHT) >= _MAX_INFLIGHT_EXTRACT_REQUESTS:
        return MediaResolution(
            source_url=source,
            canonical_url=canonical,
            identity=identity,
            provider=provider,
            delivery="link",
            reason="extractor_queue_full",
        )

    task = asyncio.create_task(
        _resolve_extracted(source, canonical, provider, int(max_bytes or 0)),
        name=f"dank-share-media-{provider}",
    )
    _RESOLVER_INFLIGHT[cache_key] = task

    def _cleanup(finished: asyncio.Task[MediaResolution]) -> None:
        if _RESOLVER_INFLIGHT.get(cache_key) is finished:
            _RESOLVER_INFLIGHT.pop(cache_key, None)

    task.add_done_callback(_cleanup)
    resolution = await asyncio.shield(task)
    ttl = _resolution_cache_ttl(resolution)
    if ttl > 0:
        _RESOLUTION_CACHE[cache_key] = (time.monotonic() + ttl, resolution)
        _prune_cache()
    return resolution


async def resolve_first_media(text: str, *, max_bytes: int) -> Optional[MediaResolution]:
    fallback: Optional[MediaResolution] = None
    remux_candidate: Optional[MediaResolution] = None
    seen: set[str] = set()
    for raw in MEDIA_URL_RE.findall(text or ""):
        canonical = canonicalize_media_url(raw)
        identity = media_url_identity(canonical)
        if not identity or identity in seen:
            continue
        seen.add(identity)
        if not provider_for_url(canonical):
            continue
        resolution = await resolve_media_url(canonical, max_bytes=max_bytes)
        if resolution.progressive:
            return resolution
        if resolution.delivery in {"merge", "manifest"} and remux_candidate is None:
            remux_candidate = resolution
        elif fallback is None and resolution.delivery == "link":
            fallback = resolution
    # Do not let an earlier inaccessible/provider-blocked link prevent a later
    # playable HLS/DASH or separate audio/video candidate from being attempted.
    return remux_candidate or fallback


def media_resolver_snapshot() -> dict[str, Any]:
    _prune_cache()
    return {
        "cache_entries": len(_RESOLUTION_CACHE),
        "inflight": sum(1 for task in _RESOLVER_INFLIGHT.values() if not task.done()),
        "extract_concurrency": _extract_concurrency(),
        "policy": media_provider_policy(),
        "providers": {
            key: {
                "attempts": int(value.get("attempts", 0) or 0),
                "progressive": int(value.get("progressive", 0) or 0),
                "manifest": int(value.get("manifest", 0) or 0),
                "merge": int(value.get("merge", 0) or 0),
                "fallback": int(value.get("fallback", 0) or 0),
                "cache_hits": int(value.get("cache_hits", 0) or 0),
                "coalesced": int(value.get("coalesced", 0) or 0),
                "last_reason": _safe_str(value.get("last_reason"))[:120],
            }
            for key, value in sorted(_PROVIDER_HEALTH.items())
        },
    }


def reset_media_resolver_state_for_tests() -> None:
    global _RESOLVER_LOOP
    global _RESOLVER_SEMAPHORE

    _RESOLVER_LOOP = None
    _RESOLVER_SEMAPHORE = None
    _RESOLVER_INFLIGHT.clear()
    _RESOLUTION_CACHE.clear()
    _PROVIDER_HEALTH.clear()


__all__ = [
    "MEDIA_URL_RE",
    "MediaProvider",
    "MediaResolution",
    "PROVIDERS",
    "canonicalize_media_url",
    "is_public_address",
    "is_safe_media_download_url",
    "media_provider_policy",
    "media_resolver_snapshot",
    "media_url_identity",
    "provider_allowed",
    "provider_for_url",
    "provider_label",
    "reset_media_resolver_state_for_tests",
    "resolve_first_media",
    "resolve_media_url",
    "select_media_resolution",
]
