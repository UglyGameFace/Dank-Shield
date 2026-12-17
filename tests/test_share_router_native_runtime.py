from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from stoney_verify.share_router_resources import (
    SHARE_ROUTER_CATEGORY_KEY,
    is_share_router_category_name,
    is_share_router_design_resource,
    normalize_share_router_name,
    share_source_key,
)
from stoney_verify.services import server_design_apply_service as design_apply_service
from stoney_verify import share_router_runtime as share_runtime
from stoney_verify.share_router_runtime import (
    _canonical_share_url,
    _configured_share_target_id,
    _dedupe_key,
    _first_x_status_url,
    _message_has_inline_video,
    _relay_direct_memes_video,
    _message_share_text,
    _merged_overwrite,
    _select_progressive_video_url,
    _suppress_url_previews,
    _trusted_video_url,
    _url_identity,
    _video_source_urls,
    ensure_share_router_runtime,
    route_for_source,
    source_age_blocker,
)


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = (ROOT / "stoney_verify/commands_ext/__init__.py").read_text(encoding="utf-8")
PUBLIC_UI = (ROOT / "stoney_verify/commands_ext/public_share_router.py").read_text(encoding="utf-8")
COMMUNITY = (ROOT / "stoney_verify/commands_ext/public_community_tools.py").read_text(encoding="utf-8")
DESIGN = (ROOT / "stoney_verify/commands_ext/public_design_studio.py").read_text(encoding="utf-8")
RUNTIME = (ROOT / "stoney_verify/share_router_runtime.py").read_text(encoding="utf-8")
RESOLVER = (ROOT / "stoney_verify/share_router_media_resolver.py").read_text(encoding="utf-8")
REMUX = (ROOT / "stoney_verify/share_router_media_remux.py").read_text(encoding="utf-8")
NETWORK = (ROOT / "stoney_verify/share_router_media_network.py").read_text(encoding="utf-8")
PROXY = (ROOT / "stoney_verify/share_router_manifest_proxy.py").read_text(encoding="utf-8")
LEGACY = (ROOT / "stoney_verify/startup_guards/share_router_guard.py").read_text(encoding="utf-8")


def test_share_router_name_identity_survives_current_dank_design_wrappers() -> None:
    assert normalize_share_router_name("✦──── 🔗 share-routes ────✦") == SHARE_ROUTER_CATEGORY_KEY
    assert normalize_share_router_name("🔗 SHARE ROUTES") == SHARE_ROUTER_CATEGORY_KEY
    assert is_share_router_category_name("✦──── 🔗 share-routes ────✦")
    assert share_source_key("「📣」share-gaming-news") == "share-gaming-news"
    assert share_source_key("「🏷️」share-deals") == "share-deals"
    assert share_source_key("「🤡」share-memes") == "share-memes"
    assert share_source_key("「🕯️」share-announcements") == "share-announcements"


def test_share_router_design_resource_is_structural_not_global_name_matching() -> None:
    router_category = SimpleNamespace(name="✦──── 🔗 share-routes ────✦")
    router_child = SimpleNamespace(name="「🤡」share-memes", category=router_category)
    unrelated_category = SimpleNamespace(name="community")
    unrelated_same_name = SimpleNamespace(name="share-memes", category=unrelated_category)

    assert is_share_router_design_resource(router_category)
    assert is_share_router_design_resource(router_child)
    assert not is_share_router_design_resource(unrelated_same_name)


def test_x_and_twitter_status_aliases_collapse_to_one_identity() -> None:
    x_url = "https://x.com/AIslop_/status/2105553400381505781"
    twitter_url = "https://twitter.com/AIslop_/status/2105553400381505781"

    assert _canonical_share_url(twitter_url) == x_url
    assert _url_identity(x_url) == "x-status:2105553400381505781"
    assert _url_identity(twitter_url) == _url_identity(x_url)
    assert _dedupe_key(x_url) == _dedupe_key(twitter_url)


def test_share_text_does_not_duplicate_x_alias_or_generated_embed_copy() -> None:
    status_id = "2105553400381505781"
    x_url = f"https://x.com/AIslop_/status/{status_id}"
    twitter_url = f"https://twitter.com/AIslop_/status/{status_id}"
    message = SimpleNamespace(
        content=x_url,
        embeds=[
            SimpleNamespace(
                url=twitter_url,
                title="AI Slop (@AIslop_) on X",
                description="Generated provider preview copy",
            )
        ],
        attachments=[],
    )

    routed = _message_share_text(message)

    assert routed == x_url
    assert routed.count(status_id) == 1
    assert "twitter.com" not in routed
    assert "Generated provider preview copy" not in routed
    assert "AI Slop (@AIslop_) on X" not in routed


def test_share_text_collapses_duplicate_aliases_inside_human_content() -> None:
    status_id = "2105553400381505781"
    message = SimpleNamespace(
        content=(
            f"https://x.com/AIslop_/status/{status_id}\n"
            f"https://twitter.com/AIslop_/status/{status_id}"
        ),
        embeds=[],
        attachments=[],
    )

    routed = _message_share_text(message)
    assert routed.count(status_id) == 1
    assert "twitter.com" not in routed


def test_x_status_url_is_recovered_from_canonical_routed_text() -> None:
    routed = (
        "watch this\n"
        "https://x.com/AIslop_/status/2105553400381505781"
    )
    assert _first_x_status_url(routed) == (
        "https://x.com/AIslop_/status/2105553400381505781"
    )
    assert _first_x_status_url("https://example.com/video/123") == ""


def test_progressive_x_video_selection_prefers_combined_http_media() -> None:
    info = {
        "formats": [
            {
                "url": "https://video.twimg.com/ext_tw_video/id/pu/pl/playlist.m3u8",
                "protocol": "m3u8_native",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
                "height": 1080,
                "tbr": 3500,
            },
            {
                "url": "https://video.twimg.com/ext_tw_video/id/pu/vid/720x1280/a.mp4",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
                "height": 720,
                "tbr": 1800,
                "filesize": 8_000_000,
            },
            {
                "url": "https://video.twimg.com/ext_tw_video/id/pu/vid/1080x1920/b.mp4",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "none",
                "height": 1080,
                "tbr": 3000,
                "filesize": 9_000_000,
            },
        ]
    }

    assert _select_progressive_video_url(info, max_bytes=25_000_000).endswith(
        "/720x1280/a.mp4"
    )


def test_progressive_x_video_selection_rejects_oversize_and_untrusted_media() -> None:
    info = {
        "formats": [
            {
                "url": "https://video.twimg.com/ext_tw_video/id/pu/vid/720x1280/too-big.mp4",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
                "height": 720,
                "filesize": 30_000_000,
            },
            {
                "url": "http://127.0.0.1/video.mp4",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
                "height": 720,
                "filesize": 5_000_000,
            },
        ]
    }

    assert _select_progressive_video_url(info, max_bytes=25_000_000) == ""


def test_share_router_video_candidates_prefer_trusted_discord_proxy() -> None:
    message = SimpleNamespace(
        attachments=[],
        embeds=[
            SimpleNamespace(
                video=SimpleNamespace(
                    proxy_url="https://media.discordapp.net/external/token/video.mp4",
                    url="https://video.twimg.com/ext_tw_video/example/pu/vid/720x1280/file.mp4",
                )
            )
        ],
    )

    assert _video_source_urls(message) == [
        "https://media.discordapp.net/external/token/video.mp4",
        "https://video.twimg.com/ext_tw_video/example/pu/vid/720x1280/file.mp4",
    ]
    assert _trusted_video_url(_video_source_urls(message)[0])
    assert _trusted_video_url(_video_source_urls(message)[1])
    assert not _trusted_video_url("https://example.com/user-controlled/video.mp4")


def test_native_video_mode_suppresses_provider_unfurl_but_keeps_link_clickable() -> None:
    url = "https://x.com/AIslop_/status/2105553400381505781"
    suppressed = _suppress_url_previews(f"watch {url}")
    assert suppressed == f"watch <{url}>"


def _direct_memes_fixture():
    router_category = SimpleNamespace(name="🔗 SHARE ROUTES")
    source = SimpleNamespace(id=11, name="share-memes", category=router_category)

    class Channel:
        id = 22

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        async def send(self, **kwargs):
            self.sent.append(dict(kwargs))
            return SimpleNamespace(id=999)

    channel = Channel()

    class Guild:
        id = 101

        def get_channel(self, channel_id: int):
            return {11: source, 22: channel}.get(channel_id)

    author = SimpleNamespace(id=202, mention="<@202>", bot=False)
    message = SimpleNamespace(
        id=303,
        guild=Guild(),
        channel=channel,
        author=author,
        content="https://x.com/example/status/123456789",
        embeds=[],
        attachments=[],
        webhook_id=None,
        to_reference=lambda **_kwargs: "message-reference",
    )
    routes = [
        {
            "source_channel_id": "11",
            "target_channel_id": "22",
            "enabled": True,
            "delete_source": True,
        }
    ]
    return message, routes, channel


def test_configured_memes_target_comes_from_canonical_share_memes_route() -> None:
    message, routes, _channel = _direct_memes_fixture()
    assert _configured_share_target_id(message.guild, routes, "share-memes") == 22

    unrelated_source = SimpleNamespace(
        id=33,
        name="share-memes",
        category=SimpleNamespace(name="community"),
    )

    class OtherGuild:
        def get_channel(self, channel_id: int):
            return {33: unrelated_source}.get(channel_id)

    assert (
        _configured_share_target_id(
            OtherGuild(),
            [{"source_channel_id": "33", "target_channel_id": "44", "enabled": True}],
            "share-memes",
        )
        == 0
    )


def test_configured_memes_target_is_guild_local() -> None:
    message, routes, _channel = _direct_memes_fixture()
    assert _configured_share_target_id(message.guild, routes, "share-memes") == 22

    class OtherGuild:
        id = 404

        def get_channel(self, _channel_id: int):
            return None

    assert _configured_share_target_id(OtherGuild(), routes, "share-memes") == 0


def test_direct_memes_detects_existing_inline_video_without_relay() -> None:
    attachment_message = SimpleNamespace(
        attachments=[SimpleNamespace(content_type="video/mp4", filename="clip.mp4")],
        embeds=[],
    )
    embed_message = SimpleNamespace(
        attachments=[],
        embeds=[
            SimpleNamespace(
                video=SimpleNamespace(
                    proxy_url="https://media.discordapp.net/external/token/video.mp4",
                    url=None,
                )
            )
        ],
    )
    static_preview = SimpleNamespace(
        attachments=[],
        embeds=[
            SimpleNamespace(
                video=None,
                thumbnail=SimpleNamespace(url="https://example.com/x.jpg"),
            )
        ],
    )

    assert _message_has_inline_video(attachment_message)
    assert _message_has_inline_video(embed_message)
    assert not _message_has_inline_video(static_preview)


def test_direct_memes_supported_video_uses_canonical_native_relay(monkeypatch) -> None:
    message, routes, channel = _direct_memes_fixture()
    share_runtime._RECENT_ROUTE_KEYS.clear()

    class FakeFile:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    fake_file = FakeFile()

    async def fake_prepare(source_message, target, routed_text):
        assert source_message is message
        assert target is channel
        assert routed_text == message.content
        return SimpleNamespace(file=fake_file, size_bytes=12345)

    monkeypatch.setattr(share_runtime, "_prepare_native_video", fake_prepare)

    assert asyncio.run(_relay_direct_memes_video(message, routes)) is True
    assert len(channel.sent) == 1
    payload = channel.sent[0]
    assert payload["file"] is fake_file
    assert payload["reference"] == "message-reference"
    assert payload["mention_author"] is False
    assert "<@202>" in str(payload["content"])
    assert fake_file.closed is True

    key = (101, 22, _dedupe_key(message.content))
    assert key in share_runtime._RECENT_ROUTE_KEYS



def test_native_upload_includes_provider_title_without_duplication(monkeypatch):
    message, _routes, target = _direct_memes_fixture()

    class File:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    file = File()

    async def prepare(_source, _target, _text):
        return SimpleNamespace(
            file=file, size_bytes=400, cleanup_path=None,
            title="Haunted Gameplay *Highlights* @everyone",
        )

    monkeypatch.setattr(share_runtime, "_prepare_native_video", prepare)
    assert asyncio.run(share_runtime._relay_native_video_upload(
        message, target, message.content,
        content="See this\n\nShared by a member",
    ))
    content = target.sent[0]["content"]
    assert content.startswith("🎬 **Haunted Gameplay")
    assert "@everyone" not in content
    assert "@\u200beveryone" in content
    assert content.count("Shared by a member") == 1
    assert target.sent[0]["allowed_mentions"].everyone is False
    assert target.sent[0]["file"] is file
    assert file.closed


def test_prepare_native_video_uses_existing_extraction_title(monkeypatch):
    from stoney_verify.share_router_media_resolver import MediaResolution

    message, _routes, target = _direct_memes_fixture()

    class Member:
        pass

    target.guild = SimpleNamespace(me=Member())
    target.permissions_for = lambda _member: SimpleNamespace(attach_files=True)
    monkeypatch.setattr(share_runtime.discord, "Member", Member)
    monkeypatch.setattr(share_runtime, "_video_source_urls", lambda *_args, **_kwargs: [])
    async def resolve(_text, *, max_bytes):
        return MediaResolution(
            source_url="https://vimeo.com/123",
            canonical_url="https://vimeo.com/123",
            identity="vimeo:123", provider="vimeo", delivery="progressive",
            media_url="https://cdn.example.com/vid.mp4", title="Perfect Match Highlights",
        )
    async def download(_resolution, *, max_bytes):
        return share_runtime.RoutedVideo(
            file=SimpleNamespace(filename="video.mp4", close=lambda: None),
            source_url="https://cdn.example.com/vid.mp4", size_bytes=500,
        )
    monkeypatch.setattr(share_runtime, "resolve_first_media", resolve)
    monkeypatch.setattr(share_runtime, "_download_resolved_progressive", download)
    result = asyncio.run(share_runtime._prepare_native_video(message, target, message.content))
    assert result.title == "Perfect Match Highlights"


def test_native_upload_removes_remux_temp_file_after_send(
    monkeypatch,
    tmp_path: Path,
) -> None:
    message, _routes, channel = _direct_memes_fixture()
    cleanup_path = tmp_path / "remuxed.mp4"
    cleanup_path.write_bytes(b"remuxed")

    class FakeFile:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    fake_file = FakeFile()

    async def fake_prepare(source_message, target, routed_text):
        assert source_message is message
        assert target is channel
        return SimpleNamespace(
            file=fake_file,
            size_bytes=7,
            cleanup_path=cleanup_path,
        )

    monkeypatch.setattr(share_runtime, "_prepare_native_video", fake_prepare)

    sent = asyncio.run(
        share_runtime._relay_native_video_upload(
            message,
            channel,
            message.content,
            content="test",
        )
    )
    assert sent is True
    assert fake_file.closed is True
    assert not cleanup_path.exists()


def test_direct_memes_failure_and_duplicate_are_non_destructive(monkeypatch) -> None:
    message, routes, channel = _direct_memes_fixture()
    share_runtime._RECENT_ROUTE_KEYS.clear()

    async def no_media(*_args, **_kwargs):
        return None

    monkeypatch.setattr(share_runtime, "_prepare_native_video", no_media)
    assert asyncio.run(_relay_direct_memes_video(message, routes)) is True
    assert channel.sent == []
    key = (101, 22, _dedupe_key(message.content))
    assert key not in share_runtime._RECENT_ROUTE_KEYS

    async def rejected_upload(*_args, **_kwargs):
        return False

    monkeypatch.setattr(
        share_runtime,
        "_relay_native_video_upload",
        rejected_upload,
    )
    assert asyncio.run(_relay_direct_memes_video(message, routes)) is True
    assert channel.sent == []
    assert key not in share_runtime._RECENT_ROUTE_KEYS

    share_runtime._RECENT_ROUTE_KEYS[key] = share_runtime.time.monotonic()
    assert asyncio.run(_relay_direct_memes_video(message, routes)) is True
    assert channel.sent == []


def test_direct_memes_already_inline_never_calls_native_relay(monkeypatch) -> None:
    message, routes, channel = _direct_memes_fixture()
    message.attachments = [
        SimpleNamespace(
            content_type="video/mp4",
            filename="already-inline.mp4",
            url="https://cdn.discordapp.com/attachments/1/2/already-inline.mp4",
        )
    ]
    share_runtime._RECENT_ROUTE_KEYS.clear()

    async def should_not_run(*_args, **_kwargs):
        raise AssertionError("already-inline media must not be relayed")

    monkeypatch.setattr(share_runtime, "_prepare_native_video", should_not_run)

    assert asyncio.run(_relay_direct_memes_video(message, routes)) is True
    assert channel.sent == []
    assert (101, 22, _dedupe_key(message.content)) in share_runtime._RECENT_ROUTE_KEYS


def test_direct_memes_runtime_reuses_one_listener_and_canonical_upload_owner() -> None:
    assert "routes, download_channel_id = await guild_route_state(int(guild.id))" in RUNTIME
    assert "await _relay_direct_memes_video(message, routes)" in RUNTIME
    assert RUNTIME.count('bot.add_listener(route_message, "on_message")') == 1
    assert RUNTIME.count("_relay_native_video_upload(") >= 3
    assert "native_sent = await _relay_native_video_upload(" in RUNTIME
    assert "sent = await _relay_native_video_upload(" in RUNTIME


def test_direct_memes_webhook_ignore_does_not_disable_proxy_webhook_routes() -> None:
    route_lookup = RUNTIME.index(
        "route = route_for_source(routes, int(message.channel.id))"
    )
    direct_webhook_guard = RUNTIME.index(
        'if getattr(message, "webhook_id", None) is not None:'
    )
    direct_relay = RUNTIME.index(
        "await _relay_direct_memes_video(message, routes)"
    )
    assert route_lookup < direct_webhook_guard < direct_relay


def test_route_lookup_preserves_existing_enabled_semantics() -> None:
    routes = [
        {"source_channel_id": "11", "target_channel_id": "21", "enabled": False},
        {"source_channel_id": "12", "target_channel_id": "22", "enabled": True},
    ]
    assert route_for_source(routes, 11) is None
    assert route_for_source(routes, 12) == routes[1]


class _FakeBot:
    def __init__(self) -> None:
        self.extra_events: dict[str, list[object]] = {}

    def add_listener(self, callback, event_name: str) -> None:
        self.extra_events.setdefault(event_name, []).append(callback)




def test_proxy_overwrite_merge_preserves_unrelated_fields() -> None:
    import discord

    existing = discord.PermissionOverwrite(
        add_reactions=True,
        manage_threads=False,
    )
    merged = _merged_overwrite(existing, view_channel=False, send_messages=True)

    assert merged.add_reactions is True
    assert merged.manage_threads is False
    assert merged.view_channel is False
    assert merged.send_messages is True


def test_age_restricted_proxy_source_is_rejected() -> None:
    source = SimpleNamespace(is_nsfw=lambda: True)
    assert "age-restricted" in source_age_blocker(source)

    normal_source = SimpleNamespace(is_nsfw=lambda: False)
    assert source_age_blocker(normal_source) == ""


def test_runtime_listener_install_is_explicit_and_idempotent() -> None:
    bot = _FakeBot()
    assert ensure_share_router_runtime(bot) is True
    assert ensure_share_router_runtime(bot) is True
    assert len(bot.extra_events.get("on_message", [])) == 1
    assert len(bot.extra_events.get("on_ready", [])) == 1


def test_share_router_is_a_public_core_runtime_without_new_slash_child() -> None:
    assert '("public_share_router", "register_public_share_router"' in REGISTRY
    assert REGISTRY.count('"public_share_router"') >= 2
    assert "app_commands" not in PUBLIC_UI
    assert "register_public_share_router" in PUBLIC_UI
    assert "ensure_share_router_runtime(bot)" in PUBLIC_UI


def test_share_router_is_reachable_from_community_tools_with_dank_browser() -> None:
    assert 'label="Share Router"' in COMMUNITY
    assert "open_share_router" in COMMUNITY
    assert "DankGuildResourceBrowserView" in PUBLIC_UI
    assert "discord.ui.ChannelSelect" not in PUBLIC_UI
    assert 'resource_kinds=("text",)' in PUBLIC_UI


def test_share_router_destination_selection_is_search_first_on_mobile() -> None:
    target_region = PUBLIC_UI.split("async def _open_target_browser", 1)[1].split(
        "async def _open_remove_picker", 1
    )[0]

    assert "class ShareRouterTargetLandingView(_OwnedView)" in PUBLIC_UI
    assert 'label="Search Destination"' in PUBLIC_UI
    assert 'label="Browse Channels"' in PUBLIC_UI
    assert 'label="Back to Share Channels"' in PUBLIC_UI
    assert 'label="Close"' in PUBLIC_UI

    assert "DankGuildResourceBrowserView(" in target_region
    assert 'title=f"Browse Destinations for #{source.name}"' in target_region
    assert 'placeholder="Choose a destination channel…"' in target_region
    assert 'home_label="Destination options"' in target_region

    assert "embed=_target_options_embed(" in target_region
    assert "content_filter=content_filter" in target_region
    assert "view=ShareRouterTargetLandingView(" in target_region
    assert "await _open_target_browser(" in target_region
    assert "back_interaction, source," in target_region

    final_replace = target_region.rsplit("await _replace(", 1)[1]
    assert "view=browser" not in final_replace


def test_share_router_search_first_copy_explains_search_vs_browse() -> None:
    assert "Search is the fastest way to find the real destination on mobile." in PUBLIC_UI
    assert "current/styled name, a saved previous name, Discord ID, or mention" in PUBLIC_UI
    assert "type the channel name instead of scrolling through the server" in PUBLIC_UI
    assert "open the paged destination list when you want to look manually" in PUBLIC_UI


def test_transaction_preflight_skips_reserved_share_router_resources() -> None:
    category = SimpleNamespace(id=101, name="✦──── 🔗 share-routes ────✦", category=None)
    proxy = SimpleNamespace(id=102, name="「🤡」share-memes", category=category)
    ordinary_category = SimpleNamespace(id=201, name="community", category=None)
    ordinary = SimpleNamespace(id=202, name="share-memes", category=ordinary_category)

    class Guild:
        channels = [proxy, ordinary]
        categories = [category, ordinary_category]

        async def fetch_channels(self):
            return [category, proxy, ordinary_category, ordinary]

        def get_channel(self, channel_id: int):
            return {101: category, 102: proxy, 201: ordinary_category, 202: ordinary}.get(channel_id)

    items = [
        {"channel_id": "102", "status": "changed", "before": proxy.name, "after": "styled-proxy"},
        {"channel_id": "202", "status": "changed", "before": ordinary.name, "after": "styled-normal-channel"},
    ]
    ready, skipped, errors = asyncio.run(
        design_apply_service.preflight_plan(Guild(), items, name_limit=100)
    )

    assert errors == []
    assert skipped == 1
    assert [prepared.channel_id for prepared in ready] == [202]


def test_dank_design_excludes_share_router_from_batch_and_exact_edit_paths() -> None:
    assert "from stoney_verify.share_router_resources import is_share_router_design_resource" in DESIGN

    start = DESIGN.index("def _editable_channels")
    end = DESIGN.index("def _can_user_design", start)
    block = DESIGN[start:end]
    assert "is_share_router_design_resource(channel)" in block
    assert block.index("is_share_router_design_resource(channel)") < block.index('if _kind(channel) != "other"')

    assert "def _designable_editor_categories" in DESIGN
    assert "def _reject_reserved_design_target" in DESIGN
    assert "design.direct_rename.reserved" in DESIGN
    assert "design.exact.open_reserved" in DESIGN
    assert "design.format_lock.reserved_category" in DESIGN
    assert "design.format_lock.reserved_channel" in DESIGN
    assert "design.protection.reserved" in DESIGN


def test_facebook_embed_direct_cdn_can_relay_as_native_video() -> None:
    # Discord occasionally exposes the real Facebook CDN media URL instead of
    # an attachment proxy. This should reach the already bounded downloader.
    fbcdn = "https://video.xx.fbcdn.net/v/t42.1790-2/demo.mp4?oh=signed"
    facebook_embed = SimpleNamespace(
        video=SimpleNamespace(url=fbcdn, proxy_url=None),
    )
    message = SimpleNamespace(attachments=[], embeds=[facebook_embed])
    assert _trusted_video_url(fbcdn)
    assert _video_source_urls(message) == [fbcdn]
    assert not _trusted_video_url("https://video.xx.fbcdn.net.attacker.com/video.mp4")
    assert not _trusted_video_url("https://evil-fbcdn.net/video.mp4")
    assert not _trusted_video_url("https://www.facebook.com/plugins/video.php?href=x")


def test_facebook_embedded_cdn_uses_existing_bounded_fetch(monkeypatch) -> None:
    # No Facebook scraper, new proxy or unrestricted host fetch is installed.
    # The canonical native-video source path tries actual media before falling
    # back to yt-dlp Facebook extraction.
    fbcdn = "https://video.xx.fbcdn.net/o1/v/t2/demo.mp4?oh=short-lived"
    message, routes, target = _direct_memes_fixture()
    message.embeds = [SimpleNamespace(video=SimpleNamespace(url=fbcdn, proxy_url=None))]
    class FakeMember:
        pass
    target.guild = SimpleNamespace(me=FakeMember())
    target.permissions_for = lambda _member: SimpleNamespace(attach_files=True)
    monkeypatch.setattr(share_runtime.discord, "Member", FakeMember)
    tried = []

    async def fetch_candidate(url: str, *, max_bytes: int, request_headers=None):
        tried.append((url, max_bytes))
        return SimpleNamespace(file=SimpleNamespace(close=lambda: None),
                               size_bytes=16, cleanup_path=None, source_url=url)

    async def must_not_extract(*_args, **_kwargs):
        raise AssertionError("valid embedded Facebook video must be checked before yt-dlp")

    monkeypatch.setattr(share_runtime, "_download_trusted_video", fetch_candidate)
    monkeypatch.setattr(share_runtime, "resolve_first_media", must_not_extract)
    result = asyncio.run(
        share_runtime._prepare_native_video(message, target, message.content)
    )
    assert result is not None
    assert tried[0][0] == fbcdn
    assert 0 < tried[0][1] <= 100 * 1024 * 1024


def test_facebook_failed_hd_tries_one_sd_before_link_fallback(monkeypatch) -> None:
    from stoney_verify.share_router_media_resolver import MediaResolution

    hd = "https://video.xx.fbcdn.net/hd.mp4?token=short"
    sd = "https://video.xx.fbcdn.net/sd.mp4?token=short"
    resolution = MediaResolution(
        source_url="https://www.facebook.com/reel/1001",
        canonical_url="https://www.facebook.com/reel/1001",
        identity="facebook:1001",
        provider="facebook", delivery="progressive",
        media_url=hd, ext="mp4",
        alternate_progressive=((sd, (("Referer", "https://www.facebook.com/"),)),),
    )
    attempts = []

    async def fake_download(url, *, max_bytes, request_headers=None, request_cookies=None):
        attempts.append((url, max_bytes, request_headers))
        if url == sd:
            return SimpleNamespace(source_url=url, size_bytes=10, file="video")
        return None

    monkeypatch.setattr(share_runtime, "_download_trusted_video", fake_download)
    result = asyncio.run(
        share_runtime._download_resolved_progressive(resolution, max_bytes=19 * 1024 * 1024)
    )
    assert result.source_url == sd
    assert len(attempts) == 2
    assert all(a[1] == 19 * 1024 * 1024 for a in attempts)
    assert attempts[1][2] == {"Referer": "https://www.facebook.com/"}


def test_other_providers_retry_one_safe_lower_quality_candidate(monkeypatch) -> None:
    from stoney_verify.share_router_media_resolver import MediaResolution

    primary = "https://cdn.example.com/hd.mp4"
    fallback = "https://cdn.example.com/sd.mp4"
    resolution = MediaResolution(
        source_url="https://www.youtube.com/watch?v=sample",
        canonical_url="https://www.youtube.com/watch?v=sample",
        identity="youtube:sample",
        provider="youtube", delivery="progressive",
        media_url=primary, ext="mp4",
        alternate_progressive=((fallback, ()),),
    )
    calls = []

    async def guarded_download(url, *, max_bytes, request_headers=None, request_cookies=None):
        calls.append((url, max_bytes))
        if url == fallback:
            return SimpleNamespace(source_url=url, size_bytes=256, file="video")
        return None

    monkeypatch.setattr(share_runtime, "_download_trusted_video", guarded_download)
    result = asyncio.run(
        share_runtime._download_resolved_progressive(resolution, max_bytes=4 * 1024 * 1024)
    )
    assert result.source_url == fallback
    assert calls == [(primary, 4 * 1024 * 1024), (fallback, 4 * 1024 * 1024)]


def test_facebook_backup_never_bypasses_host_security(monkeypatch) -> None:
    from stoney_verify.share_router_media_resolver import MediaResolution
    alt = "http://127.0.0.1/private.mp4"
    resolution = MediaResolution(
        source_url="https://www.facebook.com/reel/1002",
        canonical_url="https://www.facebook.com/reel/1002", identity="fb:1002",
        provider="facebook", delivery="progressive",
        media_url="https://video.xx.fbcdn.net/video.mp4",
        alternate_progressive=((alt, ()),),
    )
    calls = []

    async def fake_download(url, *, max_bytes, request_headers=None, request_cookies=None):
        calls.append(url)
        # The production guarded downloader validates each URL separately.
        return None

    monkeypatch.setattr(share_runtime, "_download_trusted_video", fake_download)
    assert asyncio.run(
        share_runtime._download_resolved_progressive(resolution, max_bytes=1024)
    ) is None
    assert calls == [resolution.media_url]  # Unsafe alternates are never fetched.


def test_runtime_native_video_relay_is_bounded_and_fail_open() -> None:
    assert "DANK_SHARE_ROUTER_MAX_VIDEO_BYTES" in RUNTIME
    assert "DANK_SHARE_ROUTER_VIDEO_TIMEOUT_SECONDS" in RUNTIME
    assert "tempfile.SpooledTemporaryFile" in RUNTIME
    assert "aiohttp.ClientTimeout" in RUNTIME
    assert "allow_redirects=False" in RUNTIME
    assert "_trusted_video_url" in RUNTIME
    assert "target.permissions_for(me).attach_files" in RUNTIME
    assert '"file": native_video.file' in RUNTIME
    assert "_suppress_url_previews(text)" in RUNTIME
    assert "native video send failed" in RUNTIME
    assert "if not native_sent:" in RUNTIME
    assert "await target.send(" in RUNTIME
    assert "resolve_first_media" in RUNTIME
    assert "if not is_safe_media_download_url(url):" in RUNTIME
    assert "if not is_safe_media_download_url(current):" in RUNTIME
    assert "_PublicOnlyDNSResolver" not in RUNTIME
    assert "public_tcp_connector(ttl_dns_cache=60)" in RUNTIME
    assert "class PublicOnlyDNSResolver" in NETWORK
    assert "PublicOnlyDNSResolver()" in NETWORK
    assert "request_headers=dict(headers)" in RUNTIME
    assert "_download_resolved_progressive(" in RUNTIME
    assert "_extract_x_video_url" not in RUNTIME
    assert "asyncio.to_thread" in RESOLVER
    assert "yt_dlp.YoutubeDL" in RESOLVER
    assert "_RESOLVER_INFLIGHT" in RESOLVER
    assert "_RESOLUTION_CACHE" in RESOLVER
    assert "DANK_SHARE_ROUTER_MEDIA_EXTRACT_CONCURRENCY" in RESOLVER
    assert "remux_media_for_discord(" in RUNTIME
    assert 'resolution.delivery in {"manifest", "merge"}' in RUNTIME
    assert 'cleanup_path = getattr(native_video, "cleanup_path", None)' in RUNTIME
    assert "asyncio.create_subprocess_exec(" in REMUX
    assert "create_subprocess_shell" not in REMUX
    assert '"-c:v",\n            "copy"' in REMUX
    assert "DANK_SHARE_ROUTER_MEDIA_REMUX_CONCURRENCY" in REMUX
    assert "ManifestProxy(" in REMUX
    assert "manifest_via_proxy=proxy is not None" in REMUX
    assert 'web.TCPSite(self._runner, "127.0.0.1", 0)' in PROXY
    assert "public_get(" in PROXY


def test_runtime_keeps_legacy_route_storage_and_sender_permission_boundary() -> None:
    assert "DANK_SHARE_ROUTES_FILE" in RUNTIME
    assert '"share_routes.json"' in RUNTIME
    assert "author_perms = target.permissions_for(author)" in RUNTIME
    assert "author_perms.view_channel" in RUNTIME
    assert "author_perms.send_messages" in RUNTIME
    assert "route_source_blockers(" in RUNTIME
    assert "source_age_blocker(source), source_privacy_blocker(source)" in RUNTIME
    assert "if source.is_nsfw() and not target.is_nsfw()" in RUNTIME
    assert "allowed_mentions=discord.AllowedMentions.none()" in RUNTIME


def test_legacy_startup_guard_is_side_effect_free_compatibility_only() -> None:
    assert "Historical Share Router compatibility shim" in LEGACY
    assert "ensure_share_router_runtime" in LEGACY
    assert "app_commands" not in LEGACY
    assert "dank_group" not in LEGACY
    assert "\ninstall()\n" not in LEGACY


def test_plain_proxy_message_has_no_torrent_engine_or_route() -> None:
    # Share Router must not be able to construct Cinema sessions through
    # hidden compatibility imports, even if users submit magnet text.
    assert not hasattr(share_runtime, "get_torrent_manager")
    assert not hasattr(share_runtime, "_route_torrent_media")
    assert not hasattr(share_runtime, "_torrent_attachment_bytes")


def test_proxy_send_failure_preserves_source_and_allows_retry(monkeypatch) -> None:
    class FakeMember:
        id = 444
        mention = "<@444>"
        bot = False

    class FakeTextChannel:
        def __init__(self, channel_id: int) -> None:
            self.id = channel_id
            self.mention = f"<#{channel_id}>"
            self.sent: list[str] = []
            self.fail_send = False

        def permissions_for(self, _member):
            return SimpleNamespace(
                view_channel=True,
                send_messages=True,
                manage_messages=True,
            )

        async def send(self, content: str, **_kwargs):
            if self.fail_send:
                raise RuntimeError("simulated Discord send failure")
            self.sent.append(content)
            return SimpleNamespace(id=999)

    member = FakeMember()
    source = FakeTextChannel(11)
    target = FakeTextChannel(22)
    guild = SimpleNamespace(
        id=101,
        me=member,
        get_channel=lambda channel_id: {11: source, 22: target}.get(channel_id),
    )
    routes = [{"source_channel_id": "11", "target_channel_id": "22", "enabled": True, "delete_source": True}]
    deleted: list[int] = []

    def make_message(message_id: int):
        async def delete(**_kwargs):
            deleted.append(message_id)

        return SimpleNamespace(
            id=message_id,
            guild=guild,
            channel=source,
            author=member,
            content="https://www.facebook.com/watch/?v=123",
            attachments=[],
            embeds=[],
            webhook_id=None,
            delete=delete,
        )

    async def configured_routes(_guild_id: int):
        return routes

    async def link_only(*_args, **_kwargs):
        return False

    async def no_modlog(*_args, **_kwargs):
        return None

    monkeypatch.setattr(share_runtime.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(share_runtime.discord, "Member", FakeMember)
    async def configured_state(guild_id):
        return await configured_routes(guild_id), 0

    monkeypatch.setattr(share_runtime, "guild_route_state", configured_state)
    monkeypatch.setattr(share_runtime, "source_age_blocker", lambda _source: "")
    monkeypatch.setattr(share_runtime, "source_privacy_blocker", lambda _source: "")
    monkeypatch.setattr(share_runtime, "route_permission_blockers", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(share_runtime, "_relay_native_video_upload", link_only)
    monkeypatch.setattr(share_runtime, "_send_modlog", no_modlog)
    monkeypatch.setattr(share_runtime, "_RECENT_ROUTE_KEYS", {})

    target.fail_send = True
    asyncio.run(share_runtime.route_message(make_message(1)))
    assert target.sent == []
    assert deleted == []
    assert share_runtime._RECENT_ROUTE_KEYS == {}

    target.fail_send = False
    asyncio.run(share_runtime.route_message(make_message(2)))
    assert len(target.sent) == 1
    assert "facebook.com/watch/" in target.sent[0]
    assert deleted == [2]
    key = (101, 22, _dedupe_key("https://www.facebook.com/watch/?v=123"))
    assert key in share_runtime._RECENT_ROUTE_KEYS

    # A successful delivery is still deduped using the existing route contract.
    asyncio.run(share_runtime.route_message(make_message(3)))
    assert len(target.sent) == 1
    assert deleted == [2, 3]


def test_share_router_upload_cap_tracks_live_guild_boost_changes(monkeypatch) -> None:
    """Never keep yesterday's 100 MiB after the guild loses Level 3."""
    mib = 1024 * 1024
    monkeypatch.delenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", raising=False)
    guild = SimpleNamespace(premium_tier=3, filesize_limit=10 * mib)

    # Discord.py's stale 10 MiB value must not hide a Level 3 allowance.
    assert share_runtime._share_video_limit_bytes(guild) == 100 * mib

    # A live GUILD_UPDATE can mutate the same guild instance at any time.
    # Even if a library property still reported 100 MiB, it may not override
    # the lower, newly reported premium tier.
    guild.filesize_limit = 100 * mib
    guild.premium_tier = 2
    assert share_runtime._share_video_limit_bytes(guild) == 50 * mib

    guild.premium_tier = 1
    assert share_runtime._share_video_limit_bytes(guild) == 20 * mib
    guild.premium_tier = 0
    assert share_runtime._share_video_limit_bytes(guild) == 20 * mib

    guild.premium_tier = 3
    assert share_runtime._share_video_limit_bytes(guild) == 100 * mib
    guild.premium_tier = None
    assert share_runtime._share_video_limit_bytes(guild) == 20 * mib
    guild.premium_tier = 999
    assert share_runtime._share_video_limit_bytes(guild) == 20 * mib


def test_share_router_optional_operator_cap_never_increases_discord_limit(monkeypatch) -> None:
    mib = 1024 * 1024
    guild = SimpleNamespace(premium_tier=3, filesize_limit=100 * mib)
    monkeypatch.setenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", str(25 * mib))
    assert share_runtime._share_video_limit_bytes(guild) == 25 * mib

    guild.premium_tier = 0
    assert share_runtime._share_video_limit_bytes(guild) == 20 * mib

    # An obsolete 100 MiB override must not force uploads above tier 2.
    guild.premium_tier = 2
    monkeypatch.setenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", str(100 * mib))
    assert share_runtime._share_video_limit_bytes(guild) == 50 * mib

    monkeypatch.setenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", "not-a-number")
    assert share_runtime._share_video_limit_bytes(guild) == 50 * mib
    monkeypatch.setenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", "25")
    assert share_runtime._share_video_limit_bytes(guild) == 1 * mib


def test_share_router_larger_uploads_use_a_bounded_transfer_timeout(monkeypatch) -> None:
    monkeypatch.delenv("DANK_SHARE_ROUTER_VIDEO_TIMEOUT_SECONDS", raising=False)
    assert share_runtime._share_video_timeout_seconds() == 120.0
    monkeypatch.setenv("DANK_SHARE_ROUTER_VIDEO_TIMEOUT_SECONDS", "9999")
    assert share_runtime._share_video_timeout_seconds() == 180.0
    monkeypatch.setenv("DANK_SHARE_ROUTER_VIDEO_TIMEOUT_SECONDS", "1")
    assert share_runtime._share_video_timeout_seconds() == 12.0


def test_boost_downgrade_during_download_skips_oversize_upload(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Avoid sending an attachment after Level 3 drops to Level 2 mid-transfer."""
    message, _routes, target = _direct_memes_fixture()
    monkeypatch.delenv("DANK_SHARE_ROUTER_MAX_VIDEO_BYTES", raising=False)
    mib = 1024 * 1024
    message.guild.premium_tier = 3
    cleanup_path = tmp_path / "large-video.mp4"
    cleanup_path.write_bytes(b"temporary media")

    class FakeFile:
        closed = False

        def close(self):
            self.closed = True

    fake_file = FakeFile()

    async def fake_prepare(_message, _target, _text):
        assert share_runtime._share_video_limit_bytes(message.guild) == 100 * mib
        # A Discord guild update arrives while an 80 MiB upload is staged.
        message.guild.premium_tier = 2
        return SimpleNamespace(
            file=fake_file,
            size_bytes=80 * mib,
            cleanup_path=cleanup_path,
        )

    monkeypatch.setattr(share_runtime, "_prepare_native_video", fake_prepare)
    was_sent = asyncio.run(
        share_runtime._relay_native_video_upload(
            message,
            target,
            message.content,
            content="Share Router native video",
        )
    )
    assert was_sent is False
    assert target.sent == []
    assert fake_file.closed
    assert not cleanup_path.exists()
    assert share_runtime._share_video_limit_bytes(message.guild) == 50 * mib


class _FakeTransferContent:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, _size: int):
        yield self._payload


class _FakeTransferResponse:
    def __init__(self, *, status: int, url: str, headers=None, payload: bytes = b"") -> None:
        self.status = status
        self.url = url
        self.headers = dict(headers or {})
        self.content = _FakeTransferContent(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


def _install_fake_transfer(monkeypatch, handler) -> list:
    """Replace the runtime's HTTP session with a scripted transfer server."""
    calls: list = []

    class FakeSession:
        def __init__(self, *, timeout=None, headers=None, connector=None) -> None:
            self._headers = dict(headers or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get(self, url, *, allow_redirects=True, headers=None):
            merged = dict(self._headers)
            merged.update(dict(headers or {}))
            calls.append((url, merged))
            return handler(url, merged)

    monkeypatch.setattr(share_runtime.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(share_runtime, "public_tcp_connector", lambda **_kw: None)
    return calls


def test_trusted_video_download_requires_and_sends_session_cookies(monkeypatch, capsys) -> None:
    payload = b"\x00\x00\x00\x18ftypmp42" + b"v" * 256
    url = "https://v16-webapp-prime.us.tiktok.com/video.mp4?token=<redacted>"

    def handler(req_url, headers):
        if "ttwid=TTWID-SECRET" in str(headers.get("Cookie") or ""):
            return _FakeTransferResponse(
                status=200, url=req_url,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(payload))},
                payload=payload,
            )
        return _FakeTransferResponse(
            status=403, url=req_url,
            headers={"Content-Type": "text/html"}, payload=b"Access Denied",
        )

    calls = _install_fake_transfer(monkeypatch, handler)

    # Cookie-less transfer is refused, exactly like the live TikTok CDN.
    refused = asyncio.run(
        share_runtime._download_trusted_video(url, max_bytes=19 * 1024 * 1024)
    )
    assert refused is None
    out = capsys.readouterr().out
    # The rejection is diagnosable server-side: status + host only, and the
    # log line never carries the signed URL query or any cookie value.
    assert "status=403" in out
    assert "host=v16-webapp-prime.us.tiktok.com" in out
    assert "token=<redacted>" not in out

    # The same transfer with the extractor-session cookies succeeds.
    delivered = asyncio.run(
        share_runtime._download_trusted_video(
            url, max_bytes=19 * 1024 * 1024,
            request_cookies={"ttwid": "TTWID-SECRET"},
        )
    )
    assert delivered is not None
    assert delivered.size_bytes == len(payload)
    delivered.file.close()
    assert "ttwid=TTWID-SECRET" in str(calls[-1][1].get("Cookie") or "")
    assert "TTWID-SECRET" not in capsys.readouterr().out


def test_session_cookies_are_dropped_on_cross_host_redirect(monkeypatch) -> None:
    payload = b"\x00\x00\x00\x18ftypmp42" + b"v" * 64
    origin = "https://v16-webapp-prime.us.tiktok.com/video.mp4?token=<redacted>"
    other = "https://cdn.other-example.net/video.mp4"

    def handler(req_url, headers):
        if req_url == origin:
            return _FakeTransferResponse(
                status=302, url=req_url, headers={"Location": other},
            )
        return _FakeTransferResponse(
            status=200, url=req_url,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(payload))},
            payload=payload,
        )

    calls = _install_fake_transfer(monkeypatch, handler)
    delivered = asyncio.run(
        share_runtime._download_trusted_video(
            origin, max_bytes=19 * 1024 * 1024,
            request_cookies={"ttwid": "TTWID-SECRET"},
        )
    )
    assert delivered is not None
    delivered.file.close()
    assert "ttwid=TTWID-SECRET" in str(calls[0][1].get("Cookie") or "")
    # The redirected request to a different host must not carry the cookies.
    assert "Cookie" not in calls[1][1]


def test_resolved_progressive_passes_cookies_to_downloader(monkeypatch) -> None:
    from stoney_verify.share_router_media_resolver import MediaResolution

    primary = "https://v16-webapp-prime.us.tiktok.com/hd.mp4?token=<redacted>"
    alternate = "https://v19-webapp-prime.us.tiktok.com/sd.mp4?token=<redacted>"
    resolution = MediaResolution(
        source_url="https://www.tiktok.com/@mega_flicks/video/7718866957616925982",
        canonical_url="https://www.tiktok.com/@mega_flicks/video/7718866957616925982",
        identity="tiktok:7718866957616925982",
        provider="tiktok", delivery="progressive",
        media_url=primary, ext="mp4",
        request_cookies=(("ttwid", "TTWID-SECRET"),),
        alternate_progressive=((alternate, ()),),
        alternate_request_cookies=((("ttwid", "TTWID-SECRET"),),),
    )
    attempts = []

    async def fake_download(url, *, max_bytes, request_headers=None, request_cookies=None):
        attempts.append((url, request_cookies))
        if url == alternate and request_cookies == {"ttwid": "TTWID-SECRET"}:
            return SimpleNamespace(source_url=url, size_bytes=10, file="video")
        return None

    monkeypatch.setattr(share_runtime, "_download_trusted_video", fake_download)
    result = asyncio.run(
        share_runtime._download_resolved_progressive(resolution, max_bytes=19 * 1024 * 1024)
    )
    assert result.source_url == alternate
    assert attempts[0] == (primary, {"ttwid": "TTWID-SECRET"})
    assert attempts[1] == (alternate, {"ttwid": "TTWID-SECRET"})
