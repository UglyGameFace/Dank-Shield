from __future__ import annotations

"""Production Share Router runtime.

The router gives a guild private, non-age-restricted proxy channels that remain
usable from mobile share sheets, then forwards the human's post into a configured
destination the same human is normally allowed to view and post in.

This module owns runtime behavior only. It has no import-time bot mutation and
adds no slash commands. Public configuration UI lives in
commands_ext.public_share_router.
"""

import asyncio
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
import discord

from stoney_verify.share_router_media_network import (
    is_safe_media_download_url,
    public_tcp_connector,
)
from stoney_verify.share_router_media_remux import remux_media_for_discord
from stoney_verify.share_router_media_titles import (
    title_from_embeds,
    title_from_filename,
    title_from_matching_attachment,
    title_from_media_url,
    title_prefix,
)
from stoney_verify.share_router_media_resolver import (
    canonicalize_media_url,
    media_url_identity,
    is_threads_post_url,
    provider_for_url,
    provider_label,
    resolve_first_media,
    resolve_media_url,
    select_media_resolution,
)
from stoney_verify.share_router_resources import (
    DEFAULT_SHARE_CHANNELS,
    SHARE_ROUTER_CATEGORY_NAME,
    custom_share_source_name,
    is_share_router_category_name,
    is_share_router_managed_category_name,
    normalize_share_router_name,
    is_share_router_design_resource,
    share_source_key,
)
_DATA_LOCK = asyncio.Lock()
# Route reads are on EVERY Discord message. Avoid JSON parsing all guilds for
# each event; the one immutable read cache is replaced on every route write.
_ROUTE_STATE_CACHE: Optional[tuple[str, int, int, dict[str, Any]]] = None
# Only successfully delivered posts are eligible for automatic cleanup retries.
_SOURCE_CLEANUP_TASK: Optional[asyncio.Task[None]] = None
_RUNTIME_BOT: Any = None
SHARE_ROUTER_FEATURE_BUILD = "custom-sources-v2-prod-reconcile"
_SOURCE_CLEANUP_INTERVAL_SECONDS = 900
_SOURCE_CLEANUP_MAX_PER_PASS = 50
_SOURCE_CLEANUP_CURSOR = 0
_GUILD_SOURCE_LOCKS: dict[int, asyncio.Lock] = {}
# Discord allows 50 channels per category and 500 channels per guild.
_DISCORD_CATEGORY_CHANNEL_LIMIT = 50
_RECENT_ROUTE_KEYS: dict[tuple[int, int, str], float] = {}
URL_RE = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
_X_STATUS_PATH_RE = re.compile(r"^/([^/]+)/status/(\d+)(?:/.*)?$", re.IGNORECASE)
_VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".gif")
_CONTENT_FILTERS = frozenset({"everything", "videos", "images", "links"})
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".heic", ".bmp")
_VIDEO_LINK_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".gifv")

_VIDEO_CONTENT_TYPES = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "image/gif": ".gif",
}
# Discord's baseline upload allowance is 20 MiB as of September 2026.
# discord.py 2.7.1 may still report the obsolete 10 MiB base value.
# Premium tier is updated on the guild object by Discord GUILD_UPDATE events.
_DISCORD_DEFAULT_UPLOAD_BYTES = 20 * 1024 * 1024
_DISCORD_UPLOAD_BYTES_BY_TIER = {
    0: _DISCORD_DEFAULT_UPLOAD_BYTES,
    1: _DISCORD_DEFAULT_UPLOAD_BYTES,
    2: 50 * 1024 * 1024,
    3: 100 * 1024 * 1024,
}
_DEFAULT_VIDEO_TIMEOUT_SECONDS = 120.0
_TRUSTED_VIDEO_HOSTS = {
    "video.twimg.com",
    "media.tenor.com",
    "i.giphy.com",
}
_MEMES_SHARE_SOURCE_KEY = "share-memes"
def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name, str(default)) or default).strip())
    except Exception:
        value = int(default)
    return max(int(minimum), min(value, int(maximum)))


# Keep the historical path so a deployed guild does not have to rebuild routes
# merely because ownership moved out of startup_guards.
ROUTES_FILE = Path(
    os.getenv(
        "DANK_SHARE_ROUTES_FILE",
        str(Path(os.getenv("DANK_DATA_DIR", "data")) / "share_routes.json"),
    )
)


@dataclass(frozen=True)
class RouteHealth:
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.blockers


@dataclass(frozen=True)
class HubRepairResult:
    category_id: int
    created: tuple[str, ...] = ()
    repaired: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutedVideo:
    file: discord.File
    source_url: str
    size_bytes: int
    cleanup_path: Optional[Path] = None
    title: str = ""


def _video_with_title(video: RoutedVideo, title: str) -> RoutedVideo:
    # Preserve the original file/cleanup owner; attach display metadata only.
    return replace(video, title=title) if title and isinstance(video, RoutedVideo) else video


def _log(message: str) -> None:
    try:
        print(f"🔗 share_router {message}")
    except Exception:
        pass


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
        text = str(value).strip().strip("<#@!&>")
        return int(text) if text else int(default)
    except Exception:
        return int(default)


def _x_status_parts(value: str) -> Optional[tuple[str, str]]:
    raw = _safe_str(value)
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except Exception:
        return None
    host = str(parsed.hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if host == "mobile.twitter.com":
        host = "twitter.com"
    if host not in {"x.com", "twitter.com"}:
        return None
    match = _X_STATUS_PATH_RE.match(str(parsed.path or ""))
    if not match:
        return None
    handle, status_id = match.groups()
    return handle, status_id


def _canonical_share_url(value: str) -> str:
    return canonicalize_media_url(value)


def _url_identity(value: str) -> str:
    return media_url_identity(value)


def _normalize_share_text_urls(text: str, seen_urls: set[str]) -> str:
    raw_text = _safe_str(text)
    if not raw_text:
        return ""

    chunks: list[str] = []
    cursor = 0
    for match in URL_RE.finditer(raw_text):
        chunks.append(raw_text[cursor : match.start()])
        original = match.group(0)
        canonical = _canonical_share_url(original)
        identity = _url_identity(canonical)
        if identity and identity not in seen_urls:
            seen_urls.add(identity)
            chunks.append(canonical)
        cursor = match.end()
    chunks.append(raw_text[cursor:])

    cleaned = "".join(chunks)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _suppress_url_previews(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        canonical = _canonical_share_url(match.group(0))
        return f"<{canonical}>" if canonical else match.group(0)

    return URL_RE.sub(replace, text or "")


def _trusted_video_url(value: str) -> bool:
    raw = _safe_str(value)
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
    except Exception:
        return False
    if str(parsed.scheme or "").lower() != "https":
        return False
    host = str(parsed.hostname or "").lower().strip(".")
    if not host:
        return False
    if host in _TRUSTED_VIDEO_HOSTS:
        return True
    # Facebook sometimes supplies an actual video CDN URL to Discord's embed
    # rather than a Discord-hosted proxy. Only accept the Meta-owned fbcdn.net
    # hostname boundary, never facebook.com HTML player pages or lookalikes.
    # _download_trusted_video still validates public DNS, redirects, media
    # content-type, byte cap and timeout before forwarding to Discord.
    if host == "fbcdn.net" or host.endswith(".fbcdn.net"):
        return True
    if host.endswith(".discordapp.net") or host.endswith(".discordapp.com"):
        return True
    if host.endswith(".giphy.com"):
        return True
    return False


def validate_route_content_filter(value: Any) -> str:
    """Stored routes default to Everything; explicit invalid input is rejected."""
    if value is None:
        return "everything"
    if type(value) is not str or value not in _CONTENT_FILTERS:
        raise ValueError("Choose Everything, Videos Only, Images Only, or Links Only.")
    return value


def _message_explicit_urls(message: discord.Message) -> list[str]:
    """Use human-authored URLs and embed canonical links, not attachment URLs."""
    values: list[str] = []
    values.extend(URL_RE.findall(_safe_str(getattr(message, "content", ""))))
    for embed in list(getattr(message, "embeds", []) or [])[:10]:
        link = _safe_str(getattr(embed, "url", ""))
        if link.startswith(("https://", "http://")):
            values.append(link)
    return values[:30]


async def _threads_video_only_match(message: discord.Message, *, max_bytes: int) -> bool:
    """Inspect only plausible Threads posts before admitting a Videos Only route.

    Threads posts can be text/images; the URL shape alone is not video proof.
    Reuse the bounded extractor cache for the subsequent native upload. Failed
    or restricted extraction keeps the source message intact.
    """
    candidates = [url for url in _message_explicit_urls(message) if is_threads_post_url(url)]
    for url in candidates[:3]:
        resolution = await resolve_media_url(url, max_bytes=max_bytes)
        if resolution.delivery in {"progressive", "merge", "manifest"}:
            return True
    return False


def _path_ext(value: str) -> str:
    try:
        return urlsplit(value).path.casefold()
    except (ValueError, TypeError):
        return ""


def _is_video_provider_link(value: str) -> bool:
    """No network/extraction. Avoid treating photo/status pages as videos."""
    try:
        key = provider_for_url(value)
        parsed = urlsplit(value)
        path = parsed.path.casefold()
        host = (parsed.hostname or "").casefold()
    except (TypeError, ValueError):
        return False
    if path.endswith(_VIDEO_LINK_EXTENSIONS):
        return True
    if key == "youtube":
        return bool(path.strip("/") or parsed.query) and (
            host == "youtu.be"
            or path.startswith(("/watch", "/shorts/", "/live/", "/embed/", "/clip/"))
        )
    if key == "tiktok":
        return (
            host in {"vm.tiktok.com", "vt.tiktok.com"}
            or "/video/" in path or path.startswith("/t/")
        )
    if key == "vimeo":
        return bool(re.fullmatch(r"/[0-9]+(?:/.*)?", path))
    if key == "streamable":
        slug = path.strip("/")
        return slug not in {"login", "signup", "privacy", "about", "terms", "settings", "profile"} and bool(
            re.fullmatch(r"[a-z0-9]{4,20}", slug)
        )
    if key == "instagram":
        return any(path.startswith(prefix) for prefix in ("/reel/", "/reels/", "/tv/"))
    if key == "facebook":
        # Facebook's mobile share-sheet produces /share/v/ and /share/r/
        # URLs whose media nature is known before any redirect. The previous
        # Videos Only matcher silently dropped those links before yt-dlp ran.
        # /share/p/ is usually a photo/post and must not be assumed video.
        if re.match(r"^/share/(?:v|r|video|reel)/[a-z0-9_-]+/?$", path):
            return True
        return host == "fb.watch" or any(
            part in path for part in ("/watch", "/videos/", "/reel/", "/video.php")
        )
    if key == "twitch":
        return "clips.twitch.tv" in host or "/clip/" in path or "/videos/" in path
    if key == "reddit":
        return host == "v.redd.it"
    # x.com/tweet, Instagram /p, Pinterest, Reddit comments and Imgur albums
    # can be still images or text. Only explicit playable embeds count below.
    return False


def route_content_matches(message: discord.Message, content_filter: Any) -> bool:
    """Pure, cheap, fail-closed filtering before any relay/REST/media work.

    This is a content-presence rule, not media inspection or expensive
    provider detection. Attachments are authoritative. An unrelated link
    with a thumbnail does not qualify as an image or video automatically.
    """
    try:
        mode = validate_route_content_filter(content_filter)
    except ValueError:
        return False
    if mode == "everything":
        return True
    attachments = list(getattr(message, "attachments", []) or [])[:30]
    urls = _message_explicit_urls(message)
    if mode == "links":
        return bool(urls)
    for attachment in attachments:
        name = _safe_str(getattr(attachment, "filename", "")).casefold()
        kind = _safe_str(getattr(attachment, "content_type", "")).casefold()
        if mode == "images" and (
            kind.startswith("image/") or name.endswith(_IMAGE_EXTENSIONS)
        ):
            return True
        if mode == "videos" and (
            kind.startswith("video/") or name.endswith(_VIDEO_LINK_EXTENSIONS)
        ):
            return True
    embeds = list(getattr(message, "embeds", []) or [])[:10]
    if mode == "videos":
        for embed in embeds:
            video = getattr(embed, "video", None)
            if video is not None and (
                _safe_str(getattr(video, "url", ""))
                or _safe_str(getattr(video, "proxy_url", ""))
            ):
                return True
        return any(_is_video_provider_link(url) for url in urls)
    if mode == "images":
        for embed in embeds:
            # Only standalone image embeds. Link-preview thumbnails are not
            # evidence the human actually posted an image.
            if getattr(embed, "type", None) == "image":
                image = getattr(embed, "image", None)
                if image and _safe_str(getattr(image, "url", "")):
                    return True
        return any(_path_ext(url).endswith(_IMAGE_EXTENSIONS) for url in urls)
    return False


def _video_source_urls(message: discord.Message, *, embeds_only: bool = False) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        url = _safe_str(value)
        if not url or not _trusted_video_url(url):
            return
        key = _canonical_share_url(url)
        if key and key not in seen:
            seen.add(key)
            urls.append(url)

    if not embeds_only:
        try:
            for attachment in list(getattr(message, "attachments", []) or []):
                content_type = _safe_str(getattr(attachment, "content_type", "")).lower()
                filename = _safe_str(getattr(attachment, "filename", "")).lower()
                if content_type.startswith("video/") or filename.endswith(_VIDEO_EXTENSIONS):
                    add(getattr(attachment, "proxy_url", None))
                    add(getattr(attachment, "url", None))
        except Exception:
            pass

    try:
        for embed in list(getattr(message, "embeds", []) or []):
            video = getattr(embed, "video", None)
            if video is None:
                continue
            # Prefer Discord's proxy when available; it avoids re-fetching the
            # provider directly and keeps the relay on an explicitly trusted host.
            add(getattr(video, "proxy_url", None))
            add(getattr(video, "url", None))
    except Exception:
        pass

    return urls


def _share_video_limit_bytes(guild: discord.Guild) -> int:
    """Use the guild's CURRENT boost tier for each share, never a saved tier.

    discord.py 2.7.1 has a stale 10 MiB base allowance, so calculate the
    documented 20/50/100 MiB limits from the live premium_tier field. This is
    read on every message, including after Discord's GUILD_UPDATE downgrade.
    Unknown tiers fail closed to the 20 MiB base; Discord remains authoritative
    and may still reject an upload if its state changed before our send.

    An explicitly set DANK_SHARE_ROUTER_MAX_VIDEO_BYTES can only LOWER the
    allowance. Leaving it unset automatically allows the tier maximum.
    """
    try:
        tier = int(getattr(guild, "premium_tier", 0))
    except (TypeError, ValueError, OverflowError):
        tier = 0
    permitted = _DISCORD_UPLOAD_BYTES_BY_TIER.get(tier, _DISCORD_DEFAULT_UPLOAD_BYTES)

    raw_cap = str(os.getenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", "") or "").strip()
    if raw_cap:
        try:
            requested = int(raw_cap)
        except ValueError:
            requested = 0
        if requested > 0:
            # Preserve the historical 1 MiB minimum for explicit caps.
            return min(permitted, max(1024 * 1024, requested))
    return permitted


def _first_x_status_url(text: str) -> str:
    for raw in URL_RE.findall(text or ""):
        canonical = _canonical_share_url(raw)
        if _x_status_parts(canonical) is not None:
            return canonical
    return ""


def _iter_extracted_video_entries(info: Any) -> list[Mapping[str, Any]]:
    if not isinstance(info, Mapping):
        return []
    entries = info.get("entries")
    if isinstance(entries, (list, tuple)):
        flattened: list[Mapping[str, Any]] = []
        for entry in entries:
            flattened.extend(_iter_extracted_video_entries(entry))
        return flattened
    return [info]


def _select_progressive_video_url(
    info: Any,
    *,
    max_bytes: int,
) -> str:
    """Compatibility wrapper around the canonical provider-neutral selector."""

    resolved = select_media_resolution(
        info,
        source_url="https://x.com/i/status/1",
        provider="x",
        max_bytes=max_bytes,
    )
    return resolved.media_url if resolved.progressive else ""


def _share_video_timeout_seconds() -> float:
    try:
        raw = float(
            str(
                os.getenv(
                    "DANK_SHARE_ROUTER_VIDEO_TIMEOUT_SECONDS",
                    str(_DEFAULT_VIDEO_TIMEOUT_SECONDS),
                )
                or _DEFAULT_VIDEO_TIMEOUT_SECONDS
            ).strip()
        )
    except Exception:
        raw = _DEFAULT_VIDEO_TIMEOUT_SECONDS
    # Larger boosted uploads need time to transfer without giving up after
    # twelve seconds; retain an operator-configurable bounded timeout.
    return max(12.0, min(raw, 180.0))


def _video_filename(url: str, content_type: str) -> str:
    extension = _VIDEO_CONTENT_TYPES.get(str(content_type or "").split(";", 1)[0].strip().lower(), "")
    if not extension:
        try:
            path = str(urlsplit(url).path or "").lower()
            extension = next((item for item in _VIDEO_EXTENSIONS if path.endswith(item)), "")
        except Exception:
            extension = ""
    return f"share-router-video{extension or '.mp4'}"


def _session_cookie_header(
    request_cookies: Optional[Mapping[str, str]],
    host: str,
    origin_host: str,
) -> str:
    """Build a Cookie header for one request, scoped to the origin host.

    Extractor-session cookies are replayed only while the transfer stays on
    the exact host they were captured for; a redirect to any other host drops
    them. Names/values are sanitized so they can never break header framing,
    and the result is never logged.
    """
    if not request_cookies or not host or host != origin_host:
        return ""
    parts: list[str] = []
    for name, value in dict(request_cookies).items():
        safe_name = _safe_str(name)
        safe_value = _safe_str(value)
        if not safe_name or not safe_value:
            continue
        if any(char in safe_name for char in "=; \t\r\n"):
            continue
        if any(char in safe_value for char in "; \t\r\n"):
            continue
        parts.append(f"{safe_name[:200]}={safe_value[:2000]}")
    return "; ".join(parts)


async def _download_trusted_video(
    url: str,
    *,
    max_bytes: int,
    request_headers: Optional[Mapping[str, str]] = None,
    request_cookies: Optional[Mapping[str, str]] = None,
) -> Optional[RoutedVideo]:
    if not is_safe_media_download_url(url):
        return None

    timeout = aiohttp.ClientTimeout(
        total=_share_video_timeout_seconds(),
        connect=4.0,
        sock_read=8.0,
    )
    spool = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode="w+b")
    current = url
    try:
        headers = {"User-Agent": "DankShield-ShareRouter/1.0"}
        for name, value in dict(request_headers or {}).items():
            safe_name = _safe_str(name)
            safe_value = _safe_str(value)
            if safe_name and safe_value:
                headers[safe_name] = safe_value[:1000]

        origin_host = str(urlsplit(url).hostname or "").lower()

        connector = public_tcp_connector(ttl_dns_cache=60)
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers=headers,
            connector=connector,
        ) as session:
            for _ in range(4):
                if not is_safe_media_download_url(current):
                    return None
                current_host = str(urlsplit(current).hostname or "").lower()
                cookie_header = _session_cookie_header(
                    request_cookies, current_host, origin_host,
                )
                request_overrides = (
                    {"Cookie": cookie_header} if cookie_header else None
                )
                async with session.get(
                    current, allow_redirects=False, headers=request_overrides,
                ) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = _safe_str(response.headers.get("Location"))
                        if not location:
                            return None
                        current = urljoin(current, location)
                        continue
                    if response.status != 200:
                        # Log only status + host so a CDN refusal (e.g. a
                        # session-bound 403) is diagnosable server-side.
                        # Never the URL query, headers or cookies.
                        _log(
                            "media transfer rejected "
                            f"status={response.status} host={current_host or 'unknown'}"
                        )
                        return None
                    if not is_safe_media_download_url(str(response.url)):
                        return None

                    content_type = _safe_str(response.headers.get("Content-Type")).lower()
                    media_type = content_type.split(";", 1)[0].strip()
                    path = str(urlsplit(str(response.url)).path or "").lower()
                    if not (
                        media_type.startswith("video/")
                        or media_type == "image/gif"
                        or (
                            media_type in {"", "application/octet-stream"}
                            and path.endswith(_VIDEO_EXTENSIONS)
                        )
                    ):
                        return None

                    content_length = _safe_int(response.headers.get("Content-Length"), 0)
                    if content_length > max_bytes > 0:
                        return None

                    total = 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        spool.write(chunk)

                    if total <= 0:
                        return None
                    spool.seek(0)
                    file = discord.File(
                        spool,
                        filename=_video_filename(str(response.url), media_type),
                    )
                    spool = None
                    return RoutedVideo(file=file, source_url=str(response.url), size_bytes=total)
            return None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        return None
    finally:
        if spool is not None:
            try:
                spool.close()
            except Exception:
                pass


async def _download_resolved_progressive(
    resolution: Any,
    *,
    max_bytes: int,
) -> Optional[RoutedVideo]:
    """Try one safe metadata-declared alternate if the first transfer fails.

    This works for all supported extractors. Both candidate URLs use the
    existing byte cap, public-only DNS and bounded timeout. No new extraction,
    arbitrary page scraping or unbounded transfer retries.
    """
    candidates = [(
        resolution.media_url,
        resolution.request_headers,
        tuple(getattr(resolution, "request_cookies", ()) or ()),
    )]
    alternate_cookies = tuple(
        getattr(resolution, "alternate_request_cookies", ()) or ()
    )
    for index, (alt_url, alt_headers) in enumerate(
        tuple(resolution.alternate_progressive)[:1]
    ):
        alt_cookies = alternate_cookies[index] if index < len(alternate_cookies) else ()
        candidates.append((alt_url, alt_headers, tuple(alt_cookies or ())))
    attempted: set[str] = set()
    for candidate, headers, cookies in candidates:
        if not candidate or candidate in attempted or not is_safe_media_download_url(candidate):
            continue
        attempted.add(candidate)
        result = await _download_trusted_video(
            candidate,
            max_bytes=max_bytes,
            request_headers=dict(headers),
            **({"request_cookies": dict(cookies)} if cookies else {}),
        )
        if result is not None:
            return result
    return None


async def _prepare_native_video(
    message: discord.Message,
    target: discord.TextChannel,
    routed_text: str,
) -> Optional[RoutedVideo]:
    try:
        me = target.guild.me
        if not isinstance(me, discord.Member):
            return None
        if not target.permissions_for(me).attach_files:
            return None
    except Exception:
        return None

    max_bytes = _share_video_limit_bytes(message.guild)

    # Fast path: use a real video/GIF URL Discord already supplied. This path
    # remains intentionally stricter because embed URLs are not extractor output.
    for candidate in _video_source_urls(message):
        routed = await _download_trusted_video(candidate, max_bytes=max_bytes)
        if routed is not None:
            source = next(iter(URL_RE.findall(getattr(message, "content", "") or "")), candidate)
            title = (title_from_embeds(message, source)
                     or title_from_matching_attachment(message, candidate)
                     or (title_from_media_url(source) if provider_for_url(source) == "direct" else "")
                     or title_from_filename(getattr(routed.file, "filename", "")))
            return _video_with_title(routed, title)

    # Provider-neutral path: one resolver owns social/direct URL recognition,
    # canonical identity, yt-dlp extraction, cache/concurrency and manifest
    # classification. The runtime still owns the bounded byte download + upload.
    resolution = await resolve_first_media(routed_text, max_bytes=max_bytes)
    if resolution is None:
        return None

    if resolution.progressive:
        routed = await _download_resolved_progressive(
            resolution,
            max_bytes=max_bytes,
        )
        if routed is not None:
            _log(
                "media resolved "
                f"provider={provider_label(resolution.provider)} "
                f"delivery=progressive protocol={resolution.protocol or 'unknown'}"
            )
            title = (resolution.title
                     or title_from_embeds(message, resolution.canonical_url)
                     or (title_from_media_url(resolution.source_url) if resolution.provider == "direct" else "")
                     or title_from_filename(getattr(routed.file, "filename", "")))
            return _video_with_title(routed, title)
        _log(
            "media fallback "
            f"provider={provider_label(resolution.provider)} "
            "reason=bounded_download_rejected"
        )
        return None

    if resolution.delivery in {"manifest", "merge"}:
        staged = await remux_media_for_discord(
            resolution,
            max_bytes=max_bytes,
        )
        if staged is not None:
            try:
                routed_file = discord.File(
                    str(staged.path),
                    filename=staged.filename,
                )
            except Exception:
                staged.cleanup()
            else:
                _log(
                    "media resolved "
                    f"provider={provider_label(resolution.provider)} "
                    f"delivery={resolution.delivery} remux=stream_copy "
                    f"bytes={staged.size_bytes}"
                )
                return RoutedVideo(
                    file=routed_file,
                    source_url=resolution.canonical_url or resolution.source_url,
                    size_bytes=staged.size_bytes,
                    cleanup_path=staged.path,
                    title=(resolution.title or title_from_embeds(message, resolution.canonical_url)
                           or (title_from_media_url(resolution.source_url) if resolution.provider == "direct" else "")
                           or title_from_filename(staged.filename)),
                )

    _log(
        "media fallback "
        f"provider={provider_label(resolution.provider)} "
        f"delivery={resolution.delivery or 'link'} "
        f"reason={resolution.reason or 'unavailable'}"
    )
    return None


async def _relay_native_video_upload(
    message: discord.Message,
    target: discord.TextChannel,
    routed_text: str,
    *,
    content: str,
    reply_to_source: bool = False,
) -> bool:
    """Use the canonical native-video preparation + upload path.

    Returns True only when a native video attachment was actually sent. Callers
    decide whether a normal link-only fallback should be sent when this returns
    False.
    """

    native_video = await _prepare_native_video(message, target, routed_text)
    if native_video is None:
        return False

    send_payload: dict[str, Any] = {
        "content": (title_prefix(getattr(native_video, "title", "")) + content)[:2000],
        "file": native_video.file,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if reply_to_source:
        send_payload["mention_author"] = False
        try:
            send_payload["reference"] = message.to_reference(fail_if_not_exists=False)
        except Exception:
            pass

    try:
        # A boost may disappear while a large video is being downloaded or
        # remuxed. Re-check the CURRENT tier immediately before sending, not
        # only when preparing the file. The caller keeps the source-link
        # fallback if the server no longer permits this attachment.
        current_limit = _share_video_limit_bytes(message.guild)
        if native_video.size_bytes > current_limit:
            _log(
                f"native video fallback guild={message.guild.id} "
                f"source={message.channel.id} target={target.id} "
                f"reason=boost_tier_changed bytes={native_video.size_bytes} "
                f"current_limit={current_limit}"
            )
            return False
        await target.send(**send_payload)
    except (discord.Forbidden, discord.HTTPException) as exc:
        _log(
            f"native video send failed guild={message.guild.id} "
            f"source={message.channel.id} target={target.id} "
            f"error={type(exc).__name__}"
        )
        return False
    finally:
        try:
            native_video.file.close()
        except Exception:
            pass
        cleanup_path = getattr(native_video, "cleanup_path", None)
        if cleanup_path is not None:
            try:
                Path(cleanup_path).unlink(missing_ok=True)
            except Exception:
                pass

    _log(
        f"native video relayed guild={message.guild.id} source={message.channel.id} "
        f"target={target.id} bytes={native_video.size_bytes}"
    )
    return True


def _utc_iso() -> str:
    try:
        return discord.utils.utcnow().isoformat()
    except Exception:
        return ""


def _load_all_unlocked() -> dict[str, Any]:
    if not ROUTES_FILE.exists():
        return {}
    # Do not silently overwrite other guilds' routes when storage is unreadable.
    data = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Share Router configuration must contain a JSON object.")
    return data


def _read_route_state_unlocked() -> dict[str, Any]:
    """Read-only cache for the high-volume Discord gateway path.

    No caller mutates this index. All admin writes retain _load_all_unlocked's
    fresh standalone dict and invalidate this cache after an atomic save.
    """
    global _ROUTE_STATE_CACHE
    path = ROUTES_FILE
    try:
        stat = path.stat()
    except FileNotFoundError:
        _ROUTE_STATE_CACHE = None
        return {}
    fingerprint = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    previous = _ROUTE_STATE_CACHE
    if previous is not None and previous[:3] == fingerprint:
        return previous[3]
    data = _load_all_unlocked()
    _ROUTE_STATE_CACHE = (*fingerprint, data)
    return data


def _save_all_unlocked(data: Mapping[str, Any]) -> None:
    global _ROUTE_STATE_CACHE
    ROUTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ROUTES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(data), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(ROUTES_FILE)
    _ROUTE_STATE_CACHE = None


async def guild_route_state(guild_id: int) -> tuple[list[dict[str, Any]], int]:
    """Read one guild's routes from the invalidated-on-write cached snapshot."""
    async with _DATA_LOCK:
        data = _read_route_state_unlocked()
        bucket = data.get(str(int(guild_id))) or {}
        download_id = _safe_int(bucket.get("download_channel_id"), 0) if isinstance(bucket, dict) else 0
        routes = bucket.get("routes") if isinstance(bucket, dict) else []
        if not isinstance(routes, list):
            routes = []

        clean: list[dict[str, Any]] = []
        for raw in routes:
            if not isinstance(raw, dict):
                continue
            source_id = _safe_int(raw.get("source_channel_id"), 0)
            target_id = _safe_int(raw.get("target_channel_id"), 0)
            if source_id <= 0 or target_id <= 0:
                continue
            item = dict(raw)
            item["source_channel_id"] = str(source_id)
            item["target_channel_id"] = str(target_id)
            item["enabled"] = bool(item.get("enabled", True))
            item["delete_source"] = bool(item.get("delete_source", True))
            clean.append(item)
        return clean, download_id


async def guild_routes(guild_id: int) -> list[dict[str, Any]]:
    routes, _ = await guild_route_state(guild_id)
    return routes


async def guild_download_channel_id(guild_id: int) -> int:
    _, channel_id = await guild_route_state(guild_id)
    return channel_id


DOWNLOAD_DELIVERY_MODES = frozenset({"off", "dm", "channel", "both"})

# Dank Shield Pro gate for downloads (Phase 3 Slice 6, spec §2.4). Route
# state predates the tier regime and carries no timestamps, so the
# configure path records this marker whenever it saves a non-grandfathered
# setup while membership is configured. At submission time, an active
# setup with no marker is a pre-arming setup and stays grandfathered; a
# marker-carrying setup is checked against the gate normally.
DOWNLOADS_TIER_MARKER_KEY = "downloads_tier_checked_at"
DOWNLOADS_PREMIUM_FEATURE = "share_router_downloads"


class DownloadsProRequiredError(ValueError):
    """A download setup save was denied by the Dank Shield Pro gate.

    Carries the guard decision so UI callers can render the standard Pro
    denial embed instead of a generic settings error. Subclasses ValueError
    so any unconverted caller still fails closed with no state written.
    """

    def __init__(self, decision: Any) -> None:
        super().__init__("Downloads are a Dank Shield Pro feature for this server.")
        self.decision = decision


def _download_bucket_state(bucket: Any) -> tuple[str, int, str]:
    """Resolve (delivery_mode, destination_id, tier_marker) from a raw bucket.

    Single authority for delivery semantics: a guild counts as downloading
    only with a request channel set, a recognized mode, and (for channel
    modes) a destination. The tier marker is returned verbatim ("" when the
    bucket predates the tier regime or was never checked under it).
    """
    if not isinstance(bucket, dict) or _safe_int(bucket.get("download_channel_id"), 0) <= 0:
        return "off", 0, ""
    mode = bucket.get("download_delivery_mode", "dm")
    target = _safe_int(bucket.get("download_destination_channel_id"), 0)
    marker = bucket.get(DOWNLOADS_TIER_MARKER_KEY)
    marker = marker if isinstance(marker, str) else ""
    if mode not in DOWNLOAD_DELIVERY_MODES:
        return "off", 0, marker
    if mode in {"channel", "both"}:
        return (mode, target, marker) if target > 0 else ("off", 0, marker)
    return mode, 0, marker


async def guild_download_delivery(guild_id: int) -> tuple[str, int]:
    """One per-guild delivery authority; existing configured channels retain DM mode.

    A corrupt or incomplete explicit setting is disabled, never downgraded
    into an unexpected DM or cross-channel send.
    """
    async with _DATA_LOCK:
        bucket = _read_route_state_unlocked().get(str(int(guild_id))) or {}
        mode, target, _marker = _download_bucket_state(bucket)
        return mode, target


async def guild_download_tier_state(guild_id: int) -> tuple[bool, str]:
    """(downloads_active, tier_marker) for the Dank Shield Pro download gate.

    downloads_active is the grandfather evidence from spec §2.4: a request
    channel is set and the resolved delivery mode is not "off". The marker
    is the downloads_tier_checked_at timestamp written by the configure
    path while membership is configured ("" when absent).
    """
    async with _DATA_LOCK:
        bucket = _read_route_state_unlocked().get(str(int(guild_id))) or {}
        mode, _target, marker = _download_bucket_state(bucket)
        return mode != "off", marker


async def configure_guild_download(
    guild_id: int, *, channel_id: int, mode: str, destination_id: int = 0,
    client: Any = None,
) -> None:
    """Atomically save an explicitly selected download mode and channel.

    Shares the existing route file and lock; never alters forwarding routes.

    Pro gate (Phase 3 Slice 6): when ``client`` is supplied (interaction
    callers) and membership is configured, saving an *active* mode requires
    Pro unless the guild's existing setup is grandfathered (already
    downloading). Pausing (mode="off") is never gated, and callers without
    a client keep the historical behavior — entitlement resolution needs
    one. A denied save raises DownloadsProRequiredError before any write.
    """
    if int(guild_id) <= 0 or int(channel_id) <= 0 or mode not in DOWNLOAD_DELIVERY_MODES:
        raise ValueError("Invalid Share Router download settings")
    if mode in {"channel", "both"}:
        if int(destination_id) <= 0:
            raise ValueError("Choose a text channel for the video results.")
    elif destination_id:
        raise ValueError("This delivery mode does not use a destination channel")
    tier_checked_at = ""
    if client is not None and mode != "off":
        # Lazy imports: this module is imported by gateway listeners and
        # must not pull the membership/guard stack at import time.
        from stoney_verify.services import membership, membership_gate

        # Grandfather evidence is the pre-save state: already downloading.
        downloads_active, _marker = await guild_download_tier_state(guild_id)
        decision = await membership_gate.premium_decision(
            guild_id=int(guild_id),
            client=client,
            action="set up Share Router downloads",
            premium_feature=DOWNLOADS_PREMIUM_FEATURE,
            grandfathered=downloads_active,
        )
        if decision is not None:
            raise DownloadsProRequiredError(decision)
        if not downloads_active and membership.membership_configured():
            # Record that this setup was tier-checked (spec §2.4) — but
            # only for a setup that is not itself grandfathered, so a
            # pre-arming setup keeps its markerless identity (and its
            # submission grandfathering) even when re-saved under the
            # tier regime.
            tier_checked_at = datetime.now(timezone.utc).isoformat()
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            bucket = {}
        bucket["download_channel_id"] = str(int(channel_id))
        bucket["download_delivery_mode"] = mode
        bucket["download_destination_channel_id"] = (
            str(int(destination_id)) if mode in {"channel", "both"} else ""
        )
        if tier_checked_at:
            bucket[DOWNLOADS_TIER_MARKER_KEY] = tier_checked_at
        data[key] = bucket
        _save_all_unlocked(data)


async def guild_download_expiry_seconds(guild_id: int) -> int:
    # Reuse the existing Share Router per-guild file, with safe defaults.
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        bucket = data.get(str(int(guild_id))) or {}
        stored = _safe_int(bucket.get("download_expiry_seconds"), 7 * 86400) if isinstance(bucket, dict) else 7 * 86400
    return stored if stored in {3600, 86400, 7 * 86400, 30 * 86400} else 7 * 86400


async def save_guild_download_expiry_seconds(guild_id: int, expiry_seconds: int) -> None:
    if int(guild_id) <= 0 or int(expiry_seconds) not in {3600, 86400, 7 * 86400, 30 * 86400}:
        raise ValueError("Download expiry must be one hour, one day, seven days, or thirty days")
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            bucket = {}
        bucket["download_expiry_seconds"] = int(expiry_seconds)
        data[key] = bucket
        _save_all_unlocked(data)


async def save_guild_download_channel(guild_id: int, channel_id: int) -> None:
    """One opt-in channel per guild, stored with the existing Share Router routes."""
    if guild_id <= 0 or channel_id < 0:
        raise ValueError("Invalid Share Router download channel scope")
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            bucket = {}
        bucket["download_channel_id"] = str(int(channel_id)) if channel_id else ""
        data[key] = bucket
        _save_all_unlocked(data)


async def guild_custom_share_sources(guild_id: int) -> list[int]:
    """Explicit custom proxy IDs scoped to one guild, using the existing route file."""
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        bucket = data.get(str(int(guild_id))) or {}
        raw = bucket.get("custom_sources", []) if isinstance(bucket, dict) else []
        if not isinstance(raw, list):
            return []
        return list(dict.fromkeys(
            source_id for item in raw if (source_id := _safe_int(item, 0)) > 0
        ))


def _guild_source_lock(guild_id: int) -> asyncio.Lock:
    return _GUILD_SOURCE_LOCKS.setdefault(int(guild_id), asyncio.Lock())


async def available_share_source_ids(guild: discord.Guild) -> set[int]:
    """One authority for visible defaults, registered custom IDs and legacy routes."""
    category = find_share_router_category(guild)
    ids: set[int] = set(await guild_custom_share_sources(int(guild.id)))
    if category is not None:
        ids.update(
            int(source.id) for name in DEFAULT_SHARE_CHANNELS
            if (source := find_share_source_channel(category, name)) is not None
        )
    ids.update(
        _safe_int(route.get("source_channel_id"), 0)
        for route in await guild_routes(int(guild.id))
    )
    return {
        source_id for source_id in ids
        if isinstance(guild.get_channel(source_id), discord.TextChannel)
    }


async def save_managed_share_route(
    guild: discord.Guild,
    *,
    source_channel_id: int,
    target_channel_id: int,
    created_by_id: int,
    content_filter: str = "everything",
) -> None:
    """Revalidate selection under the same per-guild lock as proxy deletion."""
    async with _guild_source_lock(int(guild.id)):
        if int(source_channel_id) not in await available_share_source_ids(guild):
            raise ValueError("The proxy source no longer exists or is no longer configured.")
        await save_route(
            int(guild.id),
            source_channel_id=int(source_channel_id),
            target_channel_id=int(target_channel_id),
            delete_source=True,
            content_filter=content_filter,
            created_by_id=int(created_by_id),
        )


async def save_existing_share_route(
    guild: discord.Guild,
    *,
    source_channel_id: int,
    target_channel_id: int,
    created_by_id: int,
    content_filter: str = "videos",
) -> None:
    """Save a non-destructive route from an existing ordinary text channel.

    Unlike proxy routes, never make an ordinary channel temporary. Recheck all
    selection facts under the existing per-guild deletion/configuration lock.
    """
    async with _guild_source_lock(int(guild.id)):
        source = guild.get_channel(int(source_channel_id))
        target = guild.get_channel(int(target_channel_id))
        if not isinstance(source, discord.TextChannel) or not isinstance(target, discord.TextChannel):
            raise ValueError("Source or destination no longer exists in this server.")
        if source.guild.id != guild.id or target.guild.id != guild.id:
            raise ValueError("Channels must belong to this server.")
        if is_share_router_design_resource(source):
            raise ValueError("Use Add / Change Route for managed Share Router proxies.")
        if is_share_router_design_resource(target):
            raise ValueError("Share Router proxy hubs cannot be forwarding destinations.")
        if int(source.id) == int(target.id):
            raise ValueError("Source and destination must be different channels.")
        blockers = route_source_blockers(source, target, delete_source=False)
        blockers.extend(route_permission_blockers(source, target, delete_source=False))
        if blockers:
            raise ValueError(blockers[0])
        await save_route(
            int(guild.id),
            source_channel_id=int(source.id),
            target_channel_id=int(target.id),
            delete_source=False,
            content_filter=content_filter,
            created_by_id=int(created_by_id),
        )


async def prune_missing_custom_share_sources(guild: discord.Guild) -> int:
    """Admin-triggered cleanup, using Discord's live channel listing as authority."""
    async with _guild_source_lock(int(guild.id)):
        # Never infer deletion solely from an incomplete gateway channel cache.
        live_ids = {
            int(channel.id) for channel in await guild.fetch_channels()
        }
        async with _DATA_LOCK:
            data = _load_all_unlocked()
            key = str(int(guild.id))
            bucket = data.get(key)
            if not isinstance(bucket, dict):
                return 0
            raw = bucket.get("custom_sources", [])
            if not isinstance(raw, list):
                return 0
            stale = {
                source_id for item in raw
                if (source_id := _safe_int(item, 0)) > 0 and source_id not in live_ids
            }
            if not stale:
                return 0
            bucket["custom_sources"] = [
                item for item in raw if _safe_int(item, 0) not in stale
            ]
            bucket["routes"] = [
                route for route in bucket.get("routes", [])
                if not (
                    isinstance(route, dict)
                    and _safe_int(route.get("source_channel_id"), 0) in stale
                )
            ]
            data[key] = bucket
            _save_all_unlocked(data)
            return len(stale)


async def create_custom_share_source(
    guild: discord.Guild,
    actor: discord.abc.User,
    requested_name: str,
) -> discord.TextChannel:
    """Create a private, non-NSFW proxy and persist its identity within this guild."""
    name = custom_share_source_name(requested_name)
    async with _guild_source_lock(int(guild.id)):
        hub = find_share_router_category(guild)
        if hub is None:
            raise ValueError("Run Create / Repair Hub before creating a custom proxy.")

        managed = [
            category for category in guild.categories
            if is_share_router_managed_category_name(category.name)
        ]
        # Never reuse a name already present in a managed hub: duplicates make
        # Android share-sheet selection ambiguous.
        if any(
            channel.name == name
            for category in managed for channel in category.text_channels
        ):
            raise ValueError(f"#{name} already exists. Choose a different name.")

        category = next(
            (item for item in [hub, *[c for c in managed if c.id != hub.id]]
             if len(item.channels) < _DISCORD_CATEGORY_CHANNEL_LIMIT),
            None,
        )
        created_overflow_category = None
        if category is None:
            indices = {
                int(key.split("-")[-1])
                for item in managed
                if (key := normalize_share_router_name(item.name)).rsplit("-", 1)[-1].isdigit()
            }
            index = next(n for n in range(2, 1000) if n not in indices)
            category_name = f"🔗 SHARE ROUTES {index}"
            overwrites = _permission_overwrite_map(guild, actor)
            overwrites = await _add_configured_staff_overwrites(guild, overwrites)
            category = await guild.create_category(
                category_name, overwrites=overwrites,
                reason="Dank Shield Share Router additional proxy hub",
            )
            created_overflow_category = category

        overwrites = _permission_overwrite_map(guild, actor)
        overwrites = await _add_configured_staff_overwrites(guild, overwrites)
        try:
            source = await guild.create_text_channel(
                name, category=category, nsfw=False, overwrites=overwrites,
                reason="Dank Shield custom Share Router proxy",
            )
        except Exception:
            # Creating an overflow category must not leave an empty orphan when
            # the channel API rejects a guild at its server-wide channel limit.
            if created_overflow_category is not None:
                try:
                    await created_overflow_category.delete(reason="Share Router proxy creation failed")
                except Exception:
                    _log(f"overflow category cleanup failed guild={guild.id} category={category.id}")
            raise
        try:
            async with _DATA_LOCK:
                data = _load_all_unlocked()
                key = str(int(guild.id))
                bucket = data.get(key)
                if not isinstance(bucket, dict):
                    bucket = {}
                sources = [
                    _safe_int(value, 0)
                    for value in bucket.get("custom_sources", [])
                ]
                bucket["custom_sources"] = [
                    str(value) for value in dict.fromkeys([*sources, int(source.id)])
                    if value > 0
                ]
                data[key] = bucket
                _save_all_unlocked(data)
        except Exception:
            # An unregistered proxy would accept posts without routing them.
            try:
                await source.delete(reason="Share Router registration failed; rollback")
            except Exception:
                _log(f"CRITICAL: failed to rollback unregistered source guild={guild.id} source={source.id}")
            if created_overflow_category is not None and not any(
                int(getattr(child, "id", 0)) != int(source.id)
                for child in created_overflow_category.channels
            ):
                try:
                    await created_overflow_category.delete(reason="Share Router registration failed")
                except Exception:
                    _log(f"overflow category cleanup failed guild={guild.id} category={category.id}")
            raise
        return source


async def delete_custom_share_source(guild: discord.Guild, source_id: int) -> None:
    """Delete only an explicitly registered custom proxy, then its saved route."""
    async with _guild_source_lock(int(guild.id)):
        async with _DATA_LOCK:
            data = _load_all_unlocked()
            bucket = data.get(str(int(guild.id)))
            sources = bucket.get("custom_sources", []) if isinstance(bucket, dict) else []
            if not isinstance(sources, list) or int(source_id) not in {
                _safe_int(value, 0) for value in sources
            }:
                raise ValueError("This is not a registered custom proxy in this server.")

        source = guild.get_channel(int(source_id))
        overflow_category = None
        if source is not None:
            if (
                not isinstance(source, discord.TextChannel)
                or source.category is None
                or not is_share_router_managed_category_name(source.category.name)
            ):
                raise ValueError("Proxy was moved outside Share Routes; restore it before deleting.")
            if not is_share_router_category_name(source.category.name):
                overflow_category = source.category
            await source.delete(reason="Dank Shield custom Share Router proxy removed")

        async with _DATA_LOCK:
            data = _load_all_unlocked()
            key = str(int(guild.id))
            bucket = data.get(key)
            if not isinstance(bucket, dict):
                return
            bucket["custom_sources"] = [
                value for value in bucket.get("custom_sources", [])
                if _safe_int(value, 0) != int(source_id)
            ]
            bucket["routes"] = [
                route for route in bucket.get("routes", [])
                if not (
                    isinstance(route, dict)
                    and _safe_int(route.get("source_channel_id"), 0) == int(source_id)
                )
            ]
            data[key] = bucket
            _save_all_unlocked(data)

        if overflow_category is not None and not any(
            int(getattr(child, "id", 0)) != int(source_id)
            for child in overflow_category.channels
        ):
            try:
                await overflow_category.delete(reason="Dank Shield empty overflow proxy hub cleanup")
            except Exception:
                _log(f"overflow category cleanup failed guild={guild.id} category={overflow_category.id}")


async def guild_custom_share_sources(guild_id: int) -> list[int]:
    """Explicit custom proxy IDs scoped to one guild, using the existing route file."""
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        bucket = data.get(str(int(guild_id))) or {}
        raw = bucket.get("custom_sources", []) if isinstance(bucket, dict) else []
        if not isinstance(raw, list):
            return []
        return list(dict.fromkeys(
            source_id for item in raw if (source_id := _safe_int(item, 0)) > 0
        ))


def _guild_source_lock(guild_id: int) -> asyncio.Lock:
    return _GUILD_SOURCE_LOCKS.setdefault(int(guild_id), asyncio.Lock())


async def available_share_source_ids(guild: discord.Guild) -> set[int]:
    """One authority for visible defaults, registered custom IDs and legacy routes."""
    category = find_share_router_category(guild)
    ids: set[int] = set(await guild_custom_share_sources(int(guild.id)))
    if category is not None:
        ids.update(
            int(source.id) for name in DEFAULT_SHARE_CHANNELS
            if (source := find_share_source_channel(category, name)) is not None
        )
    ids.update(
        _safe_int(route.get("source_channel_id"), 0)
        for route in await guild_routes(int(guild.id))
    )
    return {
        source_id for source_id in ids
        if isinstance(guild.get_channel(source_id), discord.TextChannel)
    }


async def save_managed_share_route(
    guild: discord.Guild,
    *,
    source_channel_id: int,
    target_channel_id: int,
    created_by_id: int,
    content_filter: str = "everything",
) -> None:
    """Revalidate selection under the same per-guild lock as proxy deletion."""
    async with _guild_source_lock(int(guild.id)):
        if int(source_channel_id) not in await available_share_source_ids(guild):
            raise ValueError("The proxy source no longer exists or is no longer configured.")
        await save_route(
            int(guild.id),
            source_channel_id=int(source_channel_id),
            target_channel_id=int(target_channel_id),
            delete_source=True,
            content_filter=content_filter,
            created_by_id=int(created_by_id),
        )


async def prune_missing_custom_share_sources(guild: discord.Guild) -> int:
    """Admin-triggered cleanup, using Discord's live channel listing as authority."""
    async with _guild_source_lock(int(guild.id)):
        # Never infer deletion solely from an incomplete gateway channel cache.
        live_ids = {
            int(channel.id) for channel in await guild.fetch_channels()
        }
        async with _DATA_LOCK:
            data = _load_all_unlocked()
            key = str(int(guild.id))
            bucket = data.get(key)
            if not isinstance(bucket, dict):
                return 0
            raw = bucket.get("custom_sources", [])
            if not isinstance(raw, list):
                return 0
            stale = {
                source_id for item in raw
                if (source_id := _safe_int(item, 0)) > 0 and source_id not in live_ids
            }
            if not stale:
                return 0
            bucket["custom_sources"] = [
                item for item in raw if _safe_int(item, 0) not in stale
            ]
            bucket["routes"] = [
                route for route in bucket.get("routes", [])
                if not (
                    isinstance(route, dict)
                    and _safe_int(route.get("source_channel_id"), 0) in stale
                )
            ]
            data[key] = bucket
            _save_all_unlocked(data)
            return len(stale)


async def create_custom_share_source(
    guild: discord.Guild,
    actor: discord.abc.User,
    requested_name: str,
) -> discord.TextChannel:
    """Create a private, non-NSFW proxy and persist its identity within this guild."""
    name = custom_share_source_name(requested_name)
    async with _guild_source_lock(int(guild.id)):
        hub = find_share_router_category(guild)
        if hub is None:
            raise ValueError("Run Create / Repair Hub before creating a custom proxy.")

        managed = [
            category for category in guild.categories
            if is_share_router_managed_category_name(category.name)
        ]
        # Never reuse a name already present in a managed hub: duplicates make
        # Android share-sheet selection ambiguous.
        if any(
            channel.name == name
            for category in managed for channel in category.text_channels
        ):
            raise ValueError(f"#{name} already exists. Choose a different name.")

        category = next(
            (item for item in [hub, *[c for c in managed if c.id != hub.id]]
             if len(item.channels) < _DISCORD_CATEGORY_CHANNEL_LIMIT),
            None,
        )
        created_overflow_category = None
        if category is None:
            indices = {
                int(key.split("-")[-1])
                for item in managed
                if (key := normalize_share_router_name(item.name)).rsplit("-", 1)[-1].isdigit()
            }
            index = next(n for n in range(2, 1000) if n not in indices)
            category_name = f"🔗 SHARE ROUTES {index}"
            overwrites = _permission_overwrite_map(guild, actor)
            overwrites = await _add_configured_staff_overwrites(guild, overwrites)
            category = await guild.create_category(
                category_name, overwrites=overwrites,
                reason="Dank Shield Share Router additional proxy hub",
            )
            created_overflow_category = category

        overwrites = _permission_overwrite_map(guild, actor)
        overwrites = await _add_configured_staff_overwrites(guild, overwrites)
        try:
            source = await guild.create_text_channel(
                name, category=category, nsfw=False, overwrites=overwrites,
                reason="Dank Shield custom Share Router proxy",
            )
        except Exception:
            # Creating an overflow category must not leave an empty orphan when
            # the channel API rejects a guild at its server-wide channel limit.
            if created_overflow_category is not None:
                try:
                    await created_overflow_category.delete(reason="Share Router proxy creation failed")
                except Exception:
                    _log(f"overflow category cleanup failed guild={guild.id} category={category.id}")
            raise
        try:
            async with _DATA_LOCK:
                data = _load_all_unlocked()
                key = str(int(guild.id))
                bucket = data.get(key)
                if not isinstance(bucket, dict):
                    bucket = {}
                sources = [
                    _safe_int(value, 0)
                    for value in bucket.get("custom_sources", [])
                ]
                bucket["custom_sources"] = [
                    str(value) for value in dict.fromkeys([*sources, int(source.id)])
                    if value > 0
                ]
                data[key] = bucket
                _save_all_unlocked(data)
        except Exception:
            # An unregistered proxy would accept posts without routing them.
            try:
                await source.delete(reason="Share Router registration failed; rollback")
            except Exception:
                _log(f"CRITICAL: failed to rollback unregistered source guild={guild.id} source={source.id}")
            if created_overflow_category is not None and not any(
                int(getattr(child, "id", 0)) != int(source.id)
                for child in created_overflow_category.channels
            ):
                try:
                    await created_overflow_category.delete(reason="Share Router registration failed")
                except Exception:
                    _log(f"overflow category cleanup failed guild={guild.id} category={category.id}")
            raise
        return source


async def delete_custom_share_source(guild: discord.Guild, source_id: int) -> None:
    """Delete only an explicitly registered custom proxy, then its saved route."""
    async with _guild_source_lock(int(guild.id)):
        async with _DATA_LOCK:
            data = _load_all_unlocked()
            bucket = data.get(str(int(guild.id)))
            sources = bucket.get("custom_sources", []) if isinstance(bucket, dict) else []
            if not isinstance(sources, list) or int(source_id) not in {
                _safe_int(value, 0) for value in sources
            }:
                raise ValueError("This is not a registered custom proxy in this server.")

        source = guild.get_channel(int(source_id))
        overflow_category = None
        if source is not None:
            if (
                not isinstance(source, discord.TextChannel)
                or source.category is None
                or not is_share_router_managed_category_name(source.category.name)
            ):
                raise ValueError("Proxy was moved outside Share Routes; restore it before deleting.")
            if not is_share_router_category_name(source.category.name):
                overflow_category = source.category
            await source.delete(reason="Dank Shield custom Share Router proxy removed")

        async with _DATA_LOCK:
            data = _load_all_unlocked()
            key = str(int(guild.id))
            bucket = data.get(key)
            if not isinstance(bucket, dict):
                return
            bucket["custom_sources"] = [
                value for value in bucket.get("custom_sources", [])
                if _safe_int(value, 0) != int(source_id)
            ]
            bucket["routes"] = [
                route for route in bucket.get("routes", [])
                if not (
                    isinstance(route, dict)
                    and _safe_int(route.get("source_channel_id"), 0) == int(source_id)
                )
            ]
            data[key] = bucket
            _save_all_unlocked(data)

        if overflow_category is not None and not any(
            int(getattr(child, "id", 0)) != int(source_id)
            for child in overflow_category.channels
        ):
            try:
                await overflow_category.delete(reason="Dank Shield empty overflow proxy hub cleanup")
            except Exception:
                _log(f"overflow category cleanup failed guild={guild.id} category={overflow_category.id}")


async def save_route(
    guild_id: int,
    *,
    source_channel_id: int,
    target_channel_id: int,
    delete_source: bool = True,
    created_by_id: int = 0,
    content_filter: str = "everything",
) -> None:
    content_filter = validate_route_content_filter(content_filter)
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            bucket = {}
        routes = bucket.get("routes")
        if not isinstance(routes, list):
            routes = []

        source_text = str(int(source_channel_id))
        next_routes = [
            dict(raw)
            for raw in routes
            if isinstance(raw, dict) and str(raw.get("source_channel_id")) != source_text
        ]
        now = _utc_iso()
        next_routes.append(
            {
                "source_channel_id": source_text,
                "target_channel_id": str(int(target_channel_id)),
                "enabled": True,
                "delete_source": bool(delete_source),
                "content_filter": content_filter,
                "created_by_id": str(int(created_by_id or 0)),
                "created_at": now,
                "updated_at": now,
            }
        )
        bucket["routes"] = next_routes
        data[key] = bucket
        _save_all_unlocked(data)


async def remove_route(guild_id: int, source_channel_id: int) -> bool:
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            return False
        routes = bucket.get("routes")
        if not isinstance(routes, list):
            return False

        before = len(routes)
        source_text = str(int(source_channel_id))
        bucket["routes"] = [
            raw
            for raw in routes
            if not (isinstance(raw, dict) and str(raw.get("source_channel_id")) == source_text)
        ]
        data[key] = bucket
        _save_all_unlocked(data)
        return len(bucket["routes"]) != before


def route_for_source(routes: list[dict[str, Any]], source_channel_id: int) -> Optional[dict[str, Any]]:
    source_text = str(int(source_channel_id))
    for route in routes:
        if not route.get("enabled", True):
            continue
        if str(route.get("source_channel_id")) == source_text:
            return route
    return None


def source_privacy_blocker(source: discord.TextChannel) -> str:
    try:
        everyone_perms = source.permissions_for(source.guild.default_role)
        if everyone_perms.view_channel:
            return "@everyone can view the proxy source. Hide it and grant only the intended role(s) access."
    except Exception:
        return "Could not verify @everyone visibility for the proxy source."
    return ""


def source_age_blocker(source: discord.TextChannel) -> str:
    try:
        if bool(source.is_nsfw()):
            return "The proxy source itself is age-restricted. Keep the proxy non-age-restricted or it cannot solve the mobile share-sheet problem."
    except Exception:
        return "Could not verify whether the proxy source is age-restricted."
    return ""


def route_permission_blockers(
    source: discord.TextChannel,
    target: discord.TextChannel,
    *,
    delete_source: bool,
) -> list[str]:
    blockers: list[str] = []
    if int(getattr(source, "id", 0) or 0) == int(getattr(target, "id", 0) or 0):
        blockers.append("The proxy source and real destination must be different channels.")
    me = source.guild.me
    if not isinstance(me, discord.Member):
        return ["Dank Shield's server member could not be resolved."]

    source_perms = source.permissions_for(me)
    target_perms = target.permissions_for(me)

    if not source_perms.view_channel:
        blockers.append(f"Dank Shield cannot view source {source.mention}.")
    if not source_perms.read_message_history:
        blockers.append(f"Dank Shield cannot read source history in {source.mention}.")
    if bool(delete_source) and not source_perms.manage_messages:
        blockers.append(f"Dank Shield needs Manage Messages in {source.mention} to clean routed posts.")
    if not target_perms.view_channel:
        blockers.append(f"Dank Shield cannot view target {target.mention}.")
    if not target_perms.send_messages:
        blockers.append(f"Dank Shield cannot send messages in target {target.mention}.")
    return blockers


def route_source_blockers(
    source: discord.TextChannel,
    target: discord.TextChannel,
    *,
    delete_source: bool,
) -> list[str]:
    """Proxy privacy rules or safe non-destructive ordinary-channel rules."""
    if delete_source:
        return [problem for problem in (
            source_age_blocker(source), source_privacy_blocker(source),
        ) if problem]
    if is_share_router_design_resource(source):
        return ["Share Router proxy channels must use temporary proxy forwarding."]
    try:
        if source.is_nsfw() and not target.is_nsfw():
            return ["An age-restricted source cannot forward into a non-age-restricted destination."]
    except Exception:
        return ["Could not verify source and destination age restrictions."]
    return []


def route_deletes_source(source: discord.TextChannel, route: Mapping[str, Any]) -> bool:
    """Managed proxy hubs are always temporary; keep legacy external routes compatible."""
    return bool(route.get("delete_source", True)) or is_share_router_design_resource(source)


def route_health(guild: discord.Guild, route: Mapping[str, Any]) -> RouteHealth:
    blockers: list[str] = []
    warnings: list[str] = []
    try:
        validate_route_content_filter(route.get("content_filter"))
    except ValueError:
        blockers.append("Invalid saved content filter. Reconfigure this route.")
    if not bool(route.get("enabled", True)):
        blockers.append("Route is disabled. Use Add / Change Route to enable it again.")
    source_id = _safe_int(route.get("source_channel_id"), 0)
    target_id = _safe_int(route.get("target_channel_id"), 0)
    source = guild.get_channel(source_id)
    target = guild.get_channel(target_id)

    if not isinstance(source, discord.TextChannel):
        blockers.append(f"Source channel {source_id or 'unknown'} is missing.")
    if not isinstance(target, discord.TextChannel):
        blockers.append(f"Target channel {target_id or 'unknown'} is missing.")
    if blockers:
        return RouteHealth(tuple(blockers), tuple(warnings))

    delete_source = route_deletes_source(source, route)
    blockers.extend(route_source_blockers(source, target, delete_source=delete_source))
    blockers.extend(
        route_permission_blockers(
            source, target, delete_source=delete_source,
        )
    )

    try:
        me = guild.me
        if isinstance(me, discord.Member):
            target_perms = target.permissions_for(me)
            if not target_perms.embed_links:
                warnings.append(f"Dank Shield lacks Embed Links in {target.mention}; URLs can route but previews may be reduced.")
            if not target_perms.attach_files:
                warnings.append(
                    f"Dank Shield lacks Attach Files in {target.mention}; routed videos will fall back to provider links instead of native inline playback."
                )
    except Exception:
        warnings.append("Could not verify destination Embed Links / Attach Files permissions.")

    if not is_share_router_design_resource(source) and delete_source:
        warnings.append("This is a legacy temporary proxy outside the canonical Share Routes hub.")

    return RouteHealth(tuple(dict.fromkeys(blockers)), tuple(dict.fromkeys(warnings)))


def _message_share_text(message: discord.Message) -> str:
    parts: list[str] = []
    seen_urls: set[str] = set()

    content = _normalize_share_text_urls(
        _safe_str(getattr(message, "content", "")),
        seen_urls,
    )
    if content:
        parts.append(content)

    # Discord's generated embed title/description are derived preview copy, not
    # human-authored share text. Re-forwarding them caused X shares to include
    # both the x.com URL and Discord's twitter.com alias plus duplicated titles.
    try:
        for embed in list(getattr(message, "embeds", []) or []):
            text = _normalize_share_text_urls(
                _safe_str(getattr(embed, "url", None)),
                seen_urls,
            )
            if text:
                parts.append(text)
    except Exception:
        pass

    try:
        for attachment in list(getattr(message, "attachments", []) or []):
            text = _normalize_share_text_urls(
                _safe_str(getattr(attachment, "url", "")),
                seen_urls,
            )
            if text:
                parts.append(text)
    except Exception:
        pass

    return "\n".join(part for part in parts if part).strip()


def _configured_share_target_id(
    guild: discord.Guild,
    routes: list[dict[str, Any]],
    source_key: str,
) -> int:
    wanted = share_source_key(source_key)
    if wanted is None:
        return 0

    for route in routes:
        if not bool(route.get("enabled", True)):
            continue
        source_id = _safe_int(route.get("source_channel_id"), 0)
        target_id = _safe_int(route.get("target_channel_id"), 0)
        if source_id <= 0 or target_id <= 0:
            continue
        source = guild.get_channel(source_id)
        if source is None:
            continue
        if share_source_key(getattr(source, "name", "")) != wanted:
            continue
        if not is_share_router_design_resource(source):
            continue
        return target_id
    return 0


def _message_has_inline_video(message: discord.Message) -> bool:
    try:
        for attachment in list(getattr(message, "attachments", []) or []):
            content_type = _safe_str(getattr(attachment, "content_type", "")).lower()
            filename = _safe_str(getattr(attachment, "filename", "")).lower()
            if content_type.startswith("video/") or filename.endswith(_VIDEO_EXTENSIONS):
                return True
    except Exception:
        pass

    try:
        for embed in list(getattr(message, "embeds", []) or []):
            video = getattr(embed, "video", None)
            if video is None:
                continue
            if _safe_str(getattr(video, "proxy_url", None)) or _safe_str(
                getattr(video, "url", None)
            ):
                return True
    except Exception:
        pass
    return False


def _dedupe_key(text: str) -> str:
    urls = URL_RE.findall(text or "")
    if urls:
        return _url_identity(urls[0])
    return re.sub(r"\s+", " ", (text or "").strip().lower())[:180]


def _prune_recent(now: float) -> None:
    stale = [key for key, saved in _RECENT_ROUTE_KEYS.items() if now - float(saved or 0.0) > 3600.0]
    for key in stale:
        _RECENT_ROUTE_KEYS.pop(key, None)


async def _send_modlog(guild: discord.Guild, embed: discord.Embed) -> None:
    try:
        from stoney_verify import spam_guard

        sender = getattr(spam_guard, "_send_modlog_embed", None)
        if callable(sender):
            await sender(guild, embed)
    except Exception:
        pass


async def _route_rejection_log(
    message: discord.Message,
    *,
    target: Optional[discord.TextChannel],
    reason: str,
) -> None:
    try:
        embed = discord.Embed(
            title="⚠️ Share Router Blocked a Route",
            description=reason[:4000],
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Source", value=f"{message.channel.mention} ({message.channel.id})", inline=False)
        if target is not None:
            embed.add_field(name="Target", value=f"{target.mention} ({target.id})", inline=False)
        embed.add_field(name="Author", value=f"{message.author.mention} ({message.author.id})", inline=False)
        await _send_modlog(message.guild, embed)
        # The source must survive failed delivery so the sender can retry. Give
        # that sender a private actionable explanation instead of leaving a
        # mysterious message in the drop-off channel.
        jump_url = str(getattr(message, "jump_url", "") or "").strip()
        notice = (
            f"⚠️ Share Router could not deliver your post in **{getattr(message.guild, 'name', 'this server')}**.\n"
            f"Reason: {reason[:600]}\n"
            "Your original post was kept in the proxy channel so you can retry. "
            "Ask a server admin to review Share Router setup if needed."
        )
        if jump_url:
            notice += f"\nOriginal: {jump_url}"
        try:
            await message.author.send(
                notice[:1900], allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            pass
    except Exception:
        pass


async def _relay_direct_memes_video(
    message: discord.Message,
    routes: list[dict[str, Any]],
) -> bool:
    """Relay one supported direct memes-channel video without touching the source post."""

    guild = message.guild
    channel = message.channel
    if guild is None:
        return False

    memes_target_id = _configured_share_target_id(
        guild,
        routes,
        _MEMES_SHARE_SOURCE_KEY,
    )
    if memes_target_id <= 0 or int(getattr(channel, "id", 0) or 0) != memes_target_id:
        return False

    text = _message_share_text(message)
    if not text:
        return True

    now = time.monotonic()
    _prune_recent(now)
    key_text = _dedupe_key(text)
    dedupe = (int(guild.id), int(memes_target_id), key_text)
    if key_text and dedupe in _RECENT_ROUTE_KEYS:
        _RECENT_ROUTE_KEYS[dedupe] = now
        return True

    # Native video attachments or Discord video embeds are already playable in
    # place. Count them as handled so the equivalent Share Router source does
    # not create a second copy in the same configured memes destination.
    if _message_has_inline_video(message):
        if key_text:
            _RECENT_ROUTE_KEYS[dedupe] = now
        return True

    sent = await _relay_native_video_upload(
        message,
        channel,
        text,
        content=f"🎬 Inline video relay for {message.author.mention}'s post",
        reply_to_source=True,
    )
    if sent and key_text:
        _RECENT_ROUTE_KEYS[dedupe] = now
    # Unsupported/extraction-failed/send-rejected media remains exactly as the
    # member posted it. Do not mark it routed; a later proxy share may still work.
    return True


async def guild_pending_source_cleanup_count(guild_id: int) -> int:
    """Number of previously delivered posts awaiting Discord deletion."""
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        bucket = data.get(str(int(guild_id)))
        pending = bucket.get("pending_source_cleanup", []) if isinstance(bucket, dict) else []
        return len(pending) if isinstance(pending, list) else 0


async def _record_undelivered_cleanup(guild_id: int, source_id: int, message_id: int) -> None:
    """Persist a known-delivered post only after Discord could not remove its source."""
    if guild_id <= 0 or source_id <= 0 or message_id <= 0:
        return
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        guild_key = str(int(guild_id))
        bucket = data.get(guild_key)
        if not isinstance(bucket, dict):
            bucket = {}
        pending = bucket.get("pending_source_cleanup", [])
        if not isinstance(pending, list):
            pending = []
        key = (int(source_id), int(message_id))
        if not any(
            isinstance(item, dict)
            and (_safe_int(item.get("source_channel_id"), 0), _safe_int(item.get("message_id"), 0)) == key
            for item in pending
        ):
            pending.append({
                "source_channel_id": str(int(source_id)),
                "message_id": str(int(message_id)),
            })
            bucket["pending_source_cleanup"] = pending
            data[guild_key] = bucket
            _save_all_unlocked(data)


async def _remove_delivered_cleanup_entries(completed: set[tuple[int, int, int]]) -> None:
    """Clear only IDs verified deleted (or already absent), preserving concurrent additions."""
    if not completed:
        return
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        changed = False
        for guild_id in {entry[0] for entry in completed}:
            bucket = data.get(str(guild_id))
            if not isinstance(bucket, dict):
                continue
            pending = bucket.get("pending_source_cleanup")
            if not isinstance(pending, list) or not pending:
                continue
            retained = [
                item for item in pending
                if not (
                    isinstance(item, dict)
                    and (guild_id, _safe_int(item.get("source_channel_id"), 0), _safe_int(item.get("message_id"), 0))
                    in completed
                )
            ]
            if len(retained) != len(pending):
                bucket["pending_source_cleanup"] = retained
                changed = True
        if changed:
            _save_all_unlocked(data)


async def _cleanup_delivered_proxy_post(message: discord.Message, *, enabled: bool) -> None:
    """Never discard failed sends. Successful sends clean their source or queue retry."""
    if not enabled:
        return
    if not is_share_router_design_resource(message.channel):
        # An ordinary legacy source can be switched from destructive to Keep
        # Original while the previous relay is still finishing. Re-check the
        # CURRENT persisted route before any DELETE, never the stale event copy.
        # Fail closed if route state is unavailable.
        try:
            current_routes = await guild_routes(int(message.guild.id))
            active = route_for_source(current_routes, int(message.channel.id))
            if active is None or not route_deletes_source(message.channel, active):
                return
        except Exception:
            return
    try:
        await message.delete()
        return
    except discord.NotFound:
        return
    except Exception as exc:
        _log(
            f"delivered source cleanup blocked guild={message.guild.id} "
            f"source={message.channel.id} message={message.id} error={type(exc).__name__}"
        )
    try:
        await _record_undelivered_cleanup(
            int(message.guild.id), int(message.channel.id), int(message.id)
        )
    except Exception as exc:
        # Never claim the source is clean if both immediate deletion and durable
        # retry registration fail. The original source post is still present.
        _log(
            f"CRITICAL: delivered cleanup retry could not be persisted "
            f"guild={message.guild.id} source={message.channel.id} "
            f"message={message.id} error={type(exc).__name__}"
        )


async def _sweep_delivered_cleanup_once(bot: Any) -> int:
    """Pace REST deletes and rotate fairly across guilds with blocked entries."""
    global _SOURCE_CLEANUP_CURSOR
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        pending: list[tuple[int, int, int]] = []
        for guild_id, bucket in data.items():
            if not isinstance(bucket, dict):
                continue
            stored = bucket.get("pending_source_cleanup", [])
            if not isinstance(stored, list):
                continue
            for item in stored:
                if not isinstance(item, dict):
                    continue
                entry = (
                    _safe_int(guild_id, 0),
                    _safe_int(item.get("source_channel_id"), 0),
                    _safe_int(item.get("message_id"), 0),
                )
                if all(entry):
                    pending.append(entry)
        if not pending:
            return 0
        start = _SOURCE_CLEANUP_CURSOR % len(pending)
        count = min(len(pending), _SOURCE_CLEANUP_MAX_PER_PASS)
        selected = [pending[(start + n) % len(pending)] for n in range(count)]
        _SOURCE_CLEANUP_CURSOR = (start + count) % len(pending)

    completed: set[tuple[int, int, int]] = set()
    for guild_id, source_id, message_id in selected:
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        source = guild.get_channel(source_id)
        if not isinstance(source, discord.TextChannel):
            # Cache gaps/permission changes must never be interpreted as deletion.
            continue
        # Never delete from a channel repurposed after it was used as a proxy.
        routes = await guild_routes(guild_id)
        is_live_proxy = is_share_router_design_resource(source) or any(
            _safe_int(route.get("source_channel_id"), 0) == source_id
            and bool(route.get("delete_source", True))
            for route in routes
        )
        if not is_live_proxy:
            continue
        me = getattr(guild, "me", None)
        if me is None or not source.permissions_for(me).manage_messages:
            continue
        try:
            await source.get_partial_message(message_id).delete()
        except discord.NotFound:
            completed.add((guild_id, source_id, message_id))
        except (discord.Forbidden, discord.HTTPException):
            continue
        except Exception as exc:
            _log(f"cleanup retry failed guild={guild_id} source={source_id} error={type(exc).__name__}")
        else:
            completed.add((guild_id, source_id, message_id))

    await _remove_delivered_cleanup_entries(completed)
    return len(completed)


async def _share_router_cleanup_loop(bot: Any) -> None:
    while not bot.is_closed():
        try:
            await _sweep_delivered_cleanup_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log(f"delivered cleanup sweep failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(_SOURCE_CLEANUP_INTERVAL_SECONDS)


async def route_message(message: discord.Message) -> None:
    """Route one human message when its channel is a configured proxy source."""

    try:
        guild = message.guild
        if guild is None or not isinstance(message.channel, discord.TextChannel):
            return
        if getattr(message.author, "bot", False):
            return

        routes, download_channel_id = await guild_route_state(int(guild.id))
        # Single-door mode takes precedence over both the download channel
        # and per-source routes for its one intake channel: the author picks
        # the destination (or Download to DM) from a prompt instead.
        door_state = await guild_single_door_state(int(guild.id))
        if (
            door_state["enabled"]
            and door_state["channel_id"]
            and int(message.channel.id) == door_state["channel_id"]
        ):
            from .share_router_single_door import handle_single_door_message

            await handle_single_door_message(message)
            return
        if download_channel_id and int(message.channel.id) == download_channel_id:
            mode, _ = await guild_download_delivery(int(guild.id))
            if mode == "off":
                return
            # Discord gateway listener stays non-blocking while download workers
            # process a bounded durable queue. Never create another listener.
            from .share_router_download_queue import enqueue_download_request
            await enqueue_download_request(message, client=_RUNTIME_BOT)
            return
        route = route_for_source(routes, int(message.channel.id))
        # Filter out ordinary conversation before target permissions, media
        # resolution, torrents, destination sending, or proxy cleanup.
        # A miss leaves the original source message untouched.
        threads_video_probe = False
        if route is not None and not route_content_matches(
            message, route.get("content_filter"),
        ):
            # Threads posts are not intrinsically videos. A Videos Only route
            # may admit them only after safe metadata proves actual video.
            threads_video_probe = (
                route.get("content_filter") == "videos"
                and any(is_threads_post_url(url) for url in _message_explicit_urls(message))
            )
            if not threads_video_probe:
                return
        # An ordinary existing channel may receive webhooks from other bots.
        # Do not relay those to a second channel, creating recursive copies.
        # Temporary proxy sources keep the original webhook share semantics.
        if (
            route is not None
            and not route_deletes_source(message.channel, route)
            and getattr(message, "webhook_id", None) is not None
        ):
            return
        if route is None:
            if is_share_router_design_resource(message.channel):
                await _route_rejection_log(
                    message,
                    target=None,
                    reason="This Share Router proxy has no destination configured. Use Add / Change Route.",
                )
                return
            # Direct-destination enhancement ignores webhooks so a webhook or
            # relay cannot recursively manufacture another inline-video reply.
            # Existing proxy-source webhook behavior remains unchanged.
            if getattr(message, "webhook_id", None) is not None:
                return
            await _relay_direct_memes_video(message, routes)
            return

        target_id = _safe_int(route.get("target_channel_id"), 0)
        target = guild.get_channel(target_id)
        if not isinstance(target, discord.TextChannel):
            await _route_rejection_log(message, target=None, reason="The saved destination channel no longer exists.")
            return

        author = message.author
        if not isinstance(author, discord.Member):
            await _route_rejection_log(message, target=target, reason="The sender could not be resolved as a server member.")
            return

        # Never use the bot to bypass normal Discord channel permissions. This
        # does not attempt to infer account age; Discord still controls viewing
        # of age-restricted destinations on the client/account side.
        author_perms = target.permissions_for(author)
        if not author_perms.view_channel or not author_perms.send_messages:
            await _route_rejection_log(
                message,
                target=target,
                reason="The sender does not have normal View Channel + Send Messages permission in the destination.",
            )
            return

        me = guild.me
        if not isinstance(me, discord.Member):
            return
        cleanup_source = route_deletes_source(message.channel, route)
        # Proxy-only age/privacy rules cannot be applied to normal channels.
        # Never let an age-restricted existing source publish to a public one.
        source_blockers = route_source_blockers(
            message.channel, target, delete_source=cleanup_source,
        )
        if source_blockers:
            await _route_rejection_log(message, target=target, reason=source_blockers[0])
            return
        # Existing-channel routes are non-destructive, including after relay
        # failures and repeated-content deduplication.
        permission_blockers = route_permission_blockers(
            message.channel,
            target,
            delete_source=cleanup_source,
        )
        if permission_blockers:
            await _route_rejection_log(
                message,
                target=target,
                reason=permission_blockers[0],
            )
            return

        if threads_video_probe and not await _threads_video_only_match(
            message, max_bytes=_share_video_limit_bytes(guild),
        ):
            # No verified video: leave the original intact and send nothing.
            return

        text = _message_share_text(message)
        if not text:
            await _route_rejection_log(
                message,
                target=target,
                reason="No forwardable text, link, or attachment was found in this share.",
            )
            return

        now = time.monotonic()
        _prune_recent(now)
        key_text = _dedupe_key(text)
        dedupe = (int(guild.id), int(target.id), key_text)
        duplicate = bool(key_text and dedupe in _RECENT_ROUTE_KEYS)

        if not duplicate:
            attribution = (
                f"↪️ Shared by {message.author.mention} via Dank Shield Share Router"
            )
            native_content = (
                f"{_suppress_url_previews(text)}\n\n{attribution}"
            )
            try:
                native_sent = await _relay_native_video_upload(
                    message,
                    target,
                    text,
                    content=native_content,
                )
                if not native_sent:
                    # Preserve existing provider-link fallback for unsupported
                    # videos. A failed send must leave its source intact.
                    await target.send(
                        f"{text}\n\n{attribution}"[:2000],
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except Exception as exc:
                await _route_rejection_log(
                    message,
                    target=target,
                    reason=f"Destination delivery failed: {type(exc).__name__}: {exc}",
                )
                return

        # Only a successfully delivered post may suppress later repeats.
        # Failed sends keep the proxy source and remain retryable.
        if key_text:
            _RECENT_ROUTE_KEYS[dedupe] = time.monotonic()

        await _cleanup_delivered_proxy_post(message, enabled=cleanup_source)

        embed = discord.Embed(
            title="🔗 Share Router Routed Message" if not duplicate else "🔁 Share Router Duplicate Cleaned",
            color=discord.Color.green() if not duplicate else discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Source", value=f"{message.channel.mention} ({message.channel.id})", inline=False)
        embed.add_field(name="Target", value=f"{target.mention} ({target.id})", inline=False)
        embed.add_field(name="Author", value=f"{message.author.mention} ({message.author.id})", inline=False)
        if duplicate:
            embed.add_field(name="Duplicate", value="Already routed recently, so it was not reposted.", inline=False)
        await _send_modlog(guild, embed)

    except Exception as exc:
        _log(f"route failed: {type(exc).__name__}: {exc}")


def _merged_overwrite(
    existing: Optional[discord.PermissionOverwrite],
    **updates: Optional[bool],
) -> discord.PermissionOverwrite:
    try:
        allow, deny = existing.pair() if existing is not None else (discord.Permissions.none(), discord.Permissions.none())
        merged = discord.PermissionOverwrite.from_pair(allow, deny)
    except Exception:
        merged = discord.PermissionOverwrite()

    for name, value in updates.items():
        try:
            setattr(merged, name, value)
        except Exception:
            pass
    return merged


def _permission_overwrite_map(
    guild: discord.Guild,
    user: discord.abc.User,
    *,
    current: Optional[Mapping[Any, discord.PermissionOverwrite]] = None,
) -> dict[Any, discord.PermissionOverwrite]:
    overwrites: dict[Any, discord.PermissionOverwrite] = dict(current or {})
    overwrites[guild.default_role] = _merged_overwrite(
        overwrites.get(guild.default_role),
        view_channel=False,
    )

    me = guild.me
    if isinstance(me, discord.Member):
        overwrites[me] = _merged_overwrite(
            overwrites.get(me),
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_messages=True,
            embed_links=True,
        )

    if isinstance(user, discord.Member):
        overwrites[user] = _merged_overwrite(
            overwrites.get(user),
            view_channel=True,
            send_messages=True,
            read_message_history=True,
        )
    return overwrites


async def _add_configured_staff_overwrites(
    guild: discord.Guild,
    overwrites: dict[Any, discord.PermissionOverwrite],
) -> dict[Any, discord.PermissionOverwrite]:
    try:
        from stoney_verify.guild_config import get_guild_config

        cfg = await get_guild_config(int(guild.id), refresh=False)
    except Exception:
        cfg = None

    role_ids: set[int] = set()
    for key in ("staff_role_id", "server_control_role_id", "control_role_id", "perm_role_id", "vc_staff_role_id"):
        try:
            raw = cfg.get(key) if hasattr(cfg, "get") else getattr(cfg, key, None)
            rid = _safe_int(raw, 0)
            if rid > 0:
                role_ids.add(rid)
        except Exception:
            pass

    for rid in role_ids:
        role = guild.get_role(rid)
        if role is not None and not role.is_default():
            overwrites[role] = _merged_overwrite(
                overwrites.get(role),
                view_channel=True,
                send_messages=True,
                read_message_history=True,
            )
    return overwrites


def find_share_router_categories(guild: discord.Guild) -> list[discord.CategoryChannel]:
    return [
        category
        for category in list(getattr(guild, "categories", []) or [])
        if isinstance(category, discord.CategoryChannel)
        and is_share_router_category_name(getattr(category, "name", ""))
    ]


def find_share_router_category(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    categories = find_share_router_categories(guild)
    if not categories:
        return None

    def score(category: discord.CategoryChannel) -> tuple[int, int]:
        canonical_children = sum(
            1
            for channel in list(getattr(category, "channels", []) or [])
            if isinstance(channel, discord.TextChannel)
            and share_source_key(getattr(channel, "name", "")) is not None
        )
        exact_name = 1 if str(getattr(category, "name", "")) == SHARE_ROUTER_CATEGORY_NAME else 0
        return canonical_children, exact_name

    # Prefer the hub that already owns the proxy children. This avoids choosing
    # an empty duplicate merely because its category name happens to be exact.
    return max(categories, key=score)


def find_share_source_channel(
    category: discord.CategoryChannel,
    source_name: str,
) -> Optional[discord.TextChannel]:
    wanted = share_source_key(source_name)
    if wanted is None:
        return None

    matches = [
        channel
        for channel in list(getattr(category, "channels", []) or [])
        if isinstance(channel, discord.TextChannel) and share_source_key(getattr(channel, "name", "")) == wanted
    ]
    if not matches:
        return None
    exact = next((channel for channel in matches if str(channel.name) == wanted), None)
    return exact or matches[0]


async def create_or_repair_hidden_share_hub(
    guild: discord.Guild,
    actor: discord.abc.User,
) -> HubRepairResult:
    """Create or repair one canonical hub without deleting duplicate resources."""

    created: list[str] = []
    repaired: list[str] = []
    warnings: list[str] = []

    categories = find_share_router_categories(guild)
    category = find_share_router_category(guild)

    if category is None:
        overwrites = _permission_overwrite_map(guild, actor)
        overwrites = await _add_configured_staff_overwrites(guild, overwrites)
        category = await guild.create_category(
            SHARE_ROUTER_CATEGORY_NAME,
            overwrites=overwrites,
            reason="Dank Shield Share Router proxy hub",
        )
        created.append(SHARE_ROUTER_CATEGORY_NAME)
    else:
        current_overwrites = dict(getattr(category, "overwrites", {}) or {})
        overwrites = _permission_overwrite_map(guild, actor, current=current_overwrites)
        overwrites = await _add_configured_staff_overwrites(guild, overwrites)
        changes: dict[str, Any] = {"overwrites": overwrites}
        if str(category.name) != SHARE_ROUTER_CATEGORY_NAME:
            changes["name"] = SHARE_ROUTER_CATEGORY_NAME
            repaired.append(f"category -> {SHARE_ROUTER_CATEGORY_NAME}")
        await category.edit(
            **changes,
            reason="Dank Shield Share Router privacy/name repair",
        )

    if len(categories) > 1:
        extras = [str(item.name) for item in categories if int(item.id) != int(category.id)]
        warnings.append(
            "Multiple Share Router-like categories exist. Nothing was deleted automatically: "
            + ", ".join(extras[:5])
        )

    for canonical in DEFAULT_SHARE_CHANNELS:
        matches = [
            channel
            for channel in list(getattr(category, "channels", []) or [])
            if isinstance(channel, discord.TextChannel)
            and share_source_key(getattr(channel, "name", "")) == canonical
        ]
        channel = find_share_source_channel(category, canonical)

        if channel is None:
            source_overwrites = _permission_overwrite_map(guild, actor)
            source_overwrites = await _add_configured_staff_overwrites(guild, source_overwrites)
            channel = await guild.create_text_channel(
                canonical,
                category=category,
                nsfw=False,
                overwrites=source_overwrites,
                reason="Dank Shield Share Router proxy source",
            )
            created.append(canonical)
        else:
            current_source_overwrites = dict(getattr(channel, "overwrites", {}) or {})
            source_overwrites = _permission_overwrite_map(
                guild,
                actor,
                current=current_source_overwrites,
            )
            source_overwrites = await _add_configured_staff_overwrites(guild, source_overwrites)
            edits: dict[str, Any] = {"overwrites": source_overwrites}
            old_name = str(channel.name)
            if old_name != canonical:
                edits["name"] = canonical
                repaired.append(f"{old_name} -> {canonical}")
            try:
                if bool(channel.is_nsfw()):
                    edits["nsfw"] = False
                    repaired.append(f"{canonical} -> non-age-restricted proxy")
            except Exception:
                warnings.append(f"Could not verify age-restriction state for {canonical}.")
            await channel.edit(
                **edits,
                reason="Dank Shield Share Router canonical proxy privacy/name repair",
            )

        if len(matches) > 1:
            extras = [str(item.name) for item in matches if int(item.id) != int(channel.id)]
            warnings.append(
                f"Multiple channels match {canonical}. Nothing was deleted automatically: "
                + ", ".join(extras[:5])
            )

    return HubRepairResult(
        category_id=int(category.id),
        created=tuple(created),
        repaired=tuple(repaired),
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Single-door mode (one intake channel + destination prompt)
#
# Stored in the same per-guild route bucket:
#   bucket["single_door"] = {
#       "enabled": bool,
#       "channel_id": str,
#       "panel_message_id": str,
#       "destinations": [{"target_channel_id": str, "label": str,
#                          "keywords": str}],
#       "last_pick": {member_id_str: target_channel_id_str},
#   }
# Guilds without this key (or with enabled=False) behave exactly as before.
# ---------------------------------------------------------------------------


def _single_door_bucket_state(bucket: Any) -> dict[str, Any]:
    raw = bucket.get("single_door") if isinstance(bucket, dict) else None
    if not isinstance(raw, dict):
        return {
            "enabled": False,
            "channel_id": 0,
            "panel_message_id": 0,
            "destinations": [],
            "last_pick": {},
        }
    destinations: list[dict[str, Any]] = []
    raw_destinations = raw.get("destinations")
    if isinstance(raw_destinations, list):
        for item in raw_destinations:
            if not isinstance(item, dict):
                continue
            target_id = _safe_int(item.get("target_channel_id"), 0)
            if target_id <= 0:
                continue
            destinations.append({
                "target_channel_id": target_id,
                "label": _safe_str(item.get("label"), "")[:80],
                "keywords": _safe_str(item.get("keywords"), "")[:200],
            })
    last_pick: dict[str, int] = {}
    raw_last = raw.get("last_pick")
    if isinstance(raw_last, dict):
        for member_key, target_value in raw_last.items():
            member_id = _safe_int(member_key, 0)
            target_id = _safe_int(target_value, 0)
            if member_id > 0 and target_id > 0:
                last_pick[str(member_id)] = target_id
    return {
        "enabled": bool(raw.get("enabled", False)),
        "channel_id": _safe_int(raw.get("channel_id"), 0),
        "panel_message_id": _safe_int(raw.get("panel_message_id"), 0),
        "destinations": destinations,
        "last_pick": last_pick,
    }


async def guild_single_door_state(guild_id: int) -> dict[str, Any]:
    """Read one guild's single-door configuration (mode-off by default)."""
    async with _DATA_LOCK:
        bucket = _read_route_state_unlocked().get(str(int(guild_id))) or {}
        return _single_door_bucket_state(bucket)


def guild_single_door_state_snapshot(guild_id: int) -> dict[str, Any]:
    """Sync, lock-free snapshot of one guild's single-door configuration.

    For the interaction paths that must answer Discord inside its ~3s ack
    window (a panel view's ``interaction_check`` before a modal response, a
    modal's ``on_submit``): awaiting :func:`guild_single_door_state` there
    queues behind ``_DATA_LOCK`` and any loop stall burns the whole window.
    This reads only the existing read-only route-state cache via
    :func:`_read_route_state_unlocked` and never acquires ``_DATA_LOCK``.
    The returned shape is identical to :func:`guild_single_door_state`.
    """
    bucket = _read_route_state_unlocked().get(str(int(guild_id))) or {}
    return _single_door_bucket_state(bucket)


async def save_single_door_state(
    guild_id: int,
    *,
    enabled: Optional[bool] = None,
    channel_id: Optional[int] = None,
    panel_message_id: Optional[int] = None,
    destinations: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Merge-save single-door fields; never alters routes or downloads."""
    if int(guild_id) <= 0:
        raise ValueError("Invalid guild for single-door settings")
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            bucket = {}
        state = _single_door_bucket_state(bucket)
        if enabled is not None:
            state["enabled"] = bool(enabled)
        if channel_id is not None:
            state["channel_id"] = int(channel_id)
        if panel_message_id is not None:
            state["panel_message_id"] = int(panel_message_id)
        if destinations is not None:
            state["destinations"] = [
                {
                    "target_channel_id": int(item["target_channel_id"]),
                    "label": _safe_str(item.get("label"), "")[:80],
                    "keywords": _safe_str(item.get("keywords"), "")[:200],
                }
                for item in destinations
                if isinstance(item, dict)
                and _safe_int(item.get("target_channel_id"), 0) > 0
            ]
        bucket["single_door"] = {
            "enabled": state["enabled"],
            "channel_id": str(state["channel_id"]) if state["channel_id"] else "",
            "panel_message_id": (
                str(state["panel_message_id"]) if state["panel_message_id"] else ""
            ),
            "destinations": [
                {
                    "target_channel_id": str(item["target_channel_id"]),
                    "label": item["label"],
                    "keywords": item["keywords"],
                }
                for item in state["destinations"]
            ],
            "last_pick": {
                member: str(target)
                for member, target in state["last_pick"].items()
            },
        }
        data[key] = bucket
        _save_all_unlocked(data)
        return state


async def save_single_door_last_pick(
    guild_id: int, member_id: int, target_channel_id: int,
) -> None:
    """Remember one member's last single-door destination in this guild."""
    if int(guild_id) <= 0 or int(member_id) <= 0 or int(target_channel_id) <= 0:
        return
    async with _DATA_LOCK:
        data = _load_all_unlocked()
        key = str(int(guild_id))
        bucket = data.get(key)
        if not isinstance(bucket, dict):
            return
        state = _single_door_bucket_state(bucket)
        if not state["enabled"]:
            return
        last_pick = dict(state["last_pick"])
        last_pick[str(int(member_id))] = int(target_channel_id)
        # Bound the map so a large guild cannot grow the route file forever.
        if len(last_pick) > 2048:
            last_pick = dict(list(last_pick.items())[-2048:])
        raw = bucket.get("single_door")
        if not isinstance(raw, dict):
            return
        raw["last_pick"] = {member: str(target) for member, target in last_pick.items()}
        bucket["single_door"] = raw
        data[key] = bucket
        _save_all_unlocked(data)


async def deliver_routed_share(
    message: Any,
    target: discord.TextChannel,
    *,
    author: discord.Member,
    cleanup_source: bool,
) -> tuple[bool, str]:
    """Deliver one share to a chosen destination (single-door/context flows).

    Reuses the canonical native-video relay, dedupe, source cleanup and
    modlog behavior of route_message, but the destination is chosen by the
    member instead of a saved per-source route. ``message`` only needs the
    getattr surface the runtime already uses (guild, channel, author,
    content, embeds, attachments), so modal/context flows can pass a light
    stub carrying the pasted link. Returns (sent, reason).
    """
    guild = message.guild
    if guild is None:
        return False, "no_guild"
    author_perms = target.permissions_for(author)
    if not author_perms.view_channel or not author_perms.send_messages:
        await _route_rejection_log(
            message,
            target=target,
            reason="The sender does not have normal View Channel + Send Messages permission in the destination.",
        )
        return False, "author_permission"
    me = guild.me
    if not isinstance(me, discord.Member):
        return False, "bot_member_unavailable"
    source_channel = message.channel
    if isinstance(source_channel, discord.TextChannel):
        blockers = route_source_blockers(
            source_channel, target, delete_source=cleanup_source,
        )
        blockers.extend(route_permission_blockers(
            source_channel, target, delete_source=cleanup_source,
        ))
        if blockers:
            await _route_rejection_log(message, target=target, reason=blockers[0])
            return False, "blocked"
    text = _message_share_text(message)
    if not text:
        await _route_rejection_log(
            message,
            target=target,
            reason="No forwardable text, link, or attachment was found in this share.",
        )
        return False, "empty"
    now = time.monotonic()
    _prune_recent(now)
    key_text = _dedupe_key(text)
    dedupe = (int(guild.id), int(target.id), key_text)
    duplicate = bool(key_text and dedupe in _RECENT_ROUTE_KEYS)
    if not duplicate:
        attribution = f"↪️ Shared by {author.mention} via Dank Shield Share Router"
        native_content = f"{_suppress_url_previews(text)}\n\n{attribution}"
        try:
            native_sent = await _relay_native_video_upload(
                message, target, text, content=native_content,
            )
            if not native_sent:
                await target.send(
                    f"{text}\n\n{attribution}"[:2000],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception as exc:
            await _route_rejection_log(
                message,
                target=target,
                reason=f"Destination delivery failed: {type(exc).__name__}: {exc}",
            )
            return False, "delivery_failed"
    if key_text:
        _RECENT_ROUTE_KEYS[dedupe] = time.monotonic()
    if cleanup_source:
        try:
            await message.delete()
        except Exception:
            await _cleanup_delivered_proxy_post(message, enabled=True)
    embed = discord.Embed(
        title="🔗 Share Router Routed Message" if not duplicate else "🔁 Share Router Duplicate Cleaned",
        color=discord.Color.green() if not duplicate else discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Source", value=f"{source_channel.mention} ({source_channel.id})", inline=False)
    embed.add_field(name="Target", value=f"{target.mention} ({target.id})", inline=False)
    embed.add_field(name="Author", value=f"{author.mention} ({author.id})", inline=False)
    if duplicate:
        embed.add_field(name="Duplicate", value="Already routed recently, so it was not reposted.", inline=False)
    await _send_modlog(guild, embed)
    return True, "duplicate" if duplicate else "sent"



def ensure_share_router_runtime(bot: Any) -> bool:
    """Install the one production on_message listener idempotently."""

    global _RUNTIME_BOT
    _RUNTIME_BOT = bot
    try:
        existing = list((getattr(bot, "extra_events", {}) or {}).get("on_message") or [])
        for fn in existing:
            if (
                getattr(fn, "__name__", "") == "route_message"
                and getattr(fn, "__module__", "") == __name__
            ):
                return True
        bot.add_listener(route_message, "on_message")

        async def start_cleanup_worker() -> None:
            global _SOURCE_CLEANUP_TASK
            if _SOURCE_CLEANUP_TASK is None or _SOURCE_CLEANUP_TASK.done():
                _SOURCE_CLEANUP_TASK = asyncio.create_task(_share_router_cleanup_loop(bot))
            from .share_router_download_queue import start_download_workers
            await start_download_workers(bot)

        bot.add_listener(start_cleanup_worker, "on_ready")
        _log(f"active; private share proxies can route into configured destinations build={SHARE_ROUTER_FEATURE_BUILD}")
        return True
    except Exception as exc:
        _log(f"runtime install failed: {type(exc).__name__}: {exc}")
        return False


__all__ = [
    "DOWNLOADS_PREMIUM_FEATURE",
    "DOWNLOADS_TIER_MARKER_KEY",
    "DownloadsProRequiredError",
    "HubRepairResult",
    "ROUTES_FILE",
    "RouteHealth",
    "configure_guild_download",
    "guild_download_tier_state",
    "create_or_repair_hidden_share_hub",
    "ensure_share_router_runtime",
    "find_share_router_categories",
    "find_share_router_category",
    "find_share_source_channel",
    "guild_routes",
    "remove_route",
    "route_for_source",
    "route_health",
    "route_message",
    "deliver_routed_share",
    "guild_single_door_state",
    "save_single_door_state",
    "save_single_door_last_pick",
    "route_source_blockers",
    "route_content_matches",
    "validate_route_content_filter",
    "save_existing_share_route",
    "route_permission_blockers",
    "save_route",
    "source_age_blocker",
    "source_privacy_blocker",
]
