from __future__ import annotations

"""Embed Studio library + editor backend for the dashboard.

The Studio library (drafts / templates / themes / media / published)
lives behind the bot's own storage helpers — the legacy guild-config
CAS or the v2 store, whichever the Studio itself is using (v2 is the
live backend; the flag is on in production). The dashboard can read
neither store, so — like every other revamp slice — the page queues
bot commands and this module does the work with the guild in hand,
through the SAME load/save path the Discord Studio uses
(``embed_studio_ui._load_library`` / ``_save_library``) and the SAME
validation (``embed_studio_core.validate_project`` and friends). A
project the Discord Studio would reject is rejected here with the
Studio's own message, and every write is re-read and verified before
the dashboard may call it saved.

Publishing from the dashboard covers plain projects (message text,
embeds, link buttons): the message is rendered by the Studio's own
``render_embeds`` / ``link_view``, smart-text tokens are resolved by
the Studio's own resolver, and the post is recorded in the published
history in the same shape the Discord publish flow writes. Projects
carrying self-role controls or a form are refused with a plain
explanation: those controls are live, persistent bot views whose
authorization records are created inside the Discord publish flow,
so those projects keep publishing from Discord — the editor loads,
edits and saves them without dropping the controls.
"""

import time
import uuid
from copy import deepcopy
from typing import Any, Mapping

import discord

from .embed_studio_core import (
    MAX_DRAFTS,
    MAX_MEDIA_ITEMS,
    MAX_TEMPLATES,
    MAX_THEMES,
    SMART_TEXT_TOKENS,
    STUDIO_KEY,
    StudioValidationError,
    THEME_PRESETS,
    apply_theme,
    draft_snapshot,
    link_view,
    new_project,
    parse_library,
    render_embeds,
    resolve_smart_text,
    theme_name,
    trim_published_history,
    validate_media_item,
    validate_project,
    validate_theme,
)

__all__ = [
    "build_embed_snapshot",
    "save_embed_draft",
    "delete_embed_draft",
    "save_embed_template",
    "save_embed_theme",
    "save_embed_media",
    "delete_embed_item",
    "publish_embed",
]


# ---------------------------------------------------------------------
# Storage — the Studio's own load/save path, imported lazily so tests
# can patch these two wrappers and no import cycle can form.
# ---------------------------------------------------------------------


async def _load(guild_id: int):
    from .embed_studio_ui import _load_library

    return await _load_library(int(guild_id))


async def _save(guild_id: int, source: Any, lib: Mapping[str, Any]) -> bool:
    from .embed_studio_ui import _save_library

    return await _save_library(int(guild_id), source, dict(lib))


def _actor_id(payload: Mapping[str, Any]) -> int:
    try:
        actor = int(payload.get("actor_id") or 0)
    except (TypeError, ValueError):
        actor = 0
    if actor <= 0:
        raise RuntimeError("embed command requires payload.actor_id (the signed-in staff member)")
    return actor


# ---------------------------------------------------------------------
# Serialization — library rows the editor renders. Projects go through
# the Studio validator on the way out: a stored item that no longer
# validates is reported as invalid instead of crashing the snapshot,
# so one corrupt save can't take the whole library down with it.
# ---------------------------------------------------------------------


def _project_or_none(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return validate_project(raw or {}), None
    except StudioValidationError as exc:
        return None, str(exc)
    except Exception as exc:  # a malformed stored shape, not a user error
        return None, f"Stored project could not be read ({type(exc).__name__})."


def _project_title(project: Mapping[str, Any] | None) -> str:
    if not project:
        return ""
    content = str(project.get("content") or "").strip()
    if content:
        return content.splitlines()[0][:80]
    embeds = project.get("embeds") or []
    if embeds and isinstance(embeds[0], Mapping):
        return str(embeds[0].get("title") or "").strip()[:80]
    return ""


def _serialize_library(guild: discord.Guild, lib: Mapping[str, Any]) -> dict[str, Any]:
    drafts: list[dict[str, Any]] = []
    for owner_id, item in (lib.get("drafts") or {}).items():
        if not isinstance(item, Mapping):
            continue
        project, problem = _project_or_none(item.get("project"))
        owner_name = ""
        try:
            member = guild.get_member(int(owner_id))
        except (TypeError, ValueError):
            member = None
        if member is not None:
            owner_name = member.display_name or member.name
        drafts.append(
            {
                "owner_id": str(owner_id),
                "owner_name": owner_name,
                "version": int(item.get("version") or 0),
                "updated_at": int(item.get("updated_at") or 0),
                "channel_id": str(item.get("channel_id") or ""),
                "post_key": str(item.get("post_key") or ""),
                "title": _project_title(project),
                "project": project,
                "problem": problem,
            }
        )
    drafts.sort(key=lambda row: -row["updated_at"])

    templates: list[dict[str, Any]] = []
    for key, item in (lib.get("templates") or {}).items():
        if not isinstance(item, Mapping):
            continue
        project, problem = _project_or_none(item.get("project"))
        templates.append(
            {
                "key": str(key),
                "name": str(item.get("name") or ""),
                "title": _project_title(project),
                "project": project,
                "problem": problem,
            }
        )

    themes: list[dict[str, Any]] = []
    for key, item in (lib.get("themes") or {}).items():
        if not isinstance(item, Mapping):
            continue
        themes.append(
            {"key": str(key), "name": str(item.get("name") or ""), "style": dict(item.get("style") or {})}
        )

    media: list[dict[str, Any]] = []
    for key, item in (lib.get("media") or {}).items():
        if not isinstance(item, Mapping):
            continue
        media.append({"key": str(key), "name": str(item.get("name") or ""), "url": str(item.get("url") or "")})

    published: list[dict[str, Any]] = []
    for key, item in (lib.get("published") or {}).items():
        if not isinstance(item, Mapping):
            continue
        channel_id = str(item.get("channel_id") or "")
        message_id = str(item.get("message_id") or "")
        source_project, _ = _project_or_none(item.get("repost_source"))
        published.append(
            {
                "key": str(key),
                "channel_id": channel_id,
                "message_id": message_id,
                "by": str(item.get("by") or ""),
                "title": _project_title(source_project),
                "has_role_actions": bool(item.get("role_actions")),
                "has_form": bool(item.get("form")),
                "jump_url": (
                    f"https://discord.com/channels/{guild.id}/{channel_id}/{message_id}"
                    if channel_id and message_id
                    else ""
                ),
            }
        )

    return {
        "revision": int(lib.get("revision") or 0),
        "drafts": drafts,
        "templates": templates,
        "themes": themes,
        "media": media,
        "published": published,
    }


def _is_text_channel(channel: Any) -> bool:
    # Seam for tests (a real TextChannel needs gateway state to build).
    return isinstance(channel, discord.TextChannel)


def _postable_channels(guild: discord.Guild) -> list[dict[str, Any]]:
    me = guild.me
    rows: list[dict[str, Any]] = []
    channels = [c for c in guild.channels if _is_text_channel(c)]
    for channel in sorted(channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
        if me is not None:
            perms = channel.permissions_for(me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                continue
        rows.append({"id": str(channel.id), "name": channel.name})
    return rows


async def build_embed_snapshot(guild: discord.Guild) -> dict[str, Any]:
    _source, lib = await _load(guild.id)
    return {
        "status": "ok",
        "library": _serialize_library(guild, lib),
        "channels": _postable_channels(guild),
        "limits": {
            "templates": MAX_TEMPLATES,
            "themes": MAX_THEMES,
            "media": MAX_MEDIA_ITEMS,
            "drafts": MAX_DRAFTS,
        },
        "theme_presets": [
            {"key": key, "label": label, "style": dict(style)} for key, label, style in THEME_PRESETS
        ],
        "smart_tokens": [{"token": token, "label": label} for token, label in SMART_TEXT_TOKENS],
        "blank_project": new_project(),
    }


async def _fresh_snapshot(guild: discord.Guild) -> dict[str, Any]:
    return await build_embed_snapshot(guild)


# ---------------------------------------------------------------------
# Writes — load, mutate through the Studio's own rules, save, then
# RE-READ and verify the change is really there before reporting it.
# A save that reports failure (a concurrent Studio session won the
# race) is an error the dashboard shows, never a silent retry that
# could overwrite the other session's work.
# ---------------------------------------------------------------------


async def _mutate(guild: discord.Guild, change) -> dict[str, Any]:
    source, lib = await _load(guild.id)
    lib = deepcopy(dict(lib))
    outcome = change(lib)
    if not await _save(guild.id, source, lib):
        raise RuntimeError(
            "The library changed in another Studio session while you were saving. "
            "Nothing was overwritten — reload the library and try again."
        )
    snapshot = await _fresh_snapshot(guild)
    return {"status": "ok", "verified": True, "outcome": outcome, "snapshot": snapshot}


async def save_embed_draft(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    actor = _actor_id(payload)
    project = validate_project(payload.get("project") or {})
    try:
        channel_id = int(payload.get("channel_id") or 0)
    except (TypeError, ValueError):
        channel_id = 0

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        drafts = lib.get("drafts") or {}
        current = drafts.get(str(actor)) if isinstance(drafts, Mapping) else None
        expected = int(current.get("version") or 0) if isinstance(current, Mapping) else 0
        keep_channel = channel_id or (
            int(current.get("channel_id") or 0) if isinstance(current, Mapping) else 0
        )
        keep_post = str(current.get("post_key") or "") if isinstance(current, Mapping) else ""
        version = draft_snapshot(
            lib,
            owner_id=actor,
            expected_version=expected,
            project=project,
            channel_id=keep_channel,
            active=0,
            post_key=keep_post,
            now=int(time.time()),
        )
        return {"version": version}

    result = await _mutate(guild, change)
    mine = next(
        (d for d in result["snapshot"]["library"]["drafts"] if d["owner_id"] == str(actor)), None
    )
    if mine is None or mine.get("project") != project:
        raise RuntimeError("The draft save could not be verified on re-read. Reload the library before trusting it.")
    return result


async def delete_embed_draft(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    _actor_id(payload)
    owner = str(payload.get("owner_id") or "").strip()
    if not owner:
        raise RuntimeError("embed_delete_draft requires payload.owner_id")

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        drafts = lib.get("drafts")
        if not isinstance(drafts, dict) or owner not in drafts:
            raise RuntimeError("That draft is no longer saved.")
        drafts.pop(owner, None)
        return {"owner_id": owner}

    result = await _mutate(guild, change)
    if any(d["owner_id"] == owner for d in result["snapshot"]["library"]["drafts"]):
        raise RuntimeError("The draft delete could not be verified on re-read.")
    return result


def _item_name(raw: Any, *, label: str) -> str:
    name = str(raw or "").strip()
    if not name or len(name) > 60 or not name.isprintable():
        raise StudioValidationError(f"{label} must be 1–60 visible characters.")
    return name


def _new_key(existing: Mapping[str, Any]) -> str:
    key = uuid.uuid4().hex[:16]
    while key in existing:
        key = uuid.uuid4().hex[:16]
    return key


async def save_embed_template(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    _actor_id(payload)
    name = _item_name(payload.get("name"), label="Template name")
    project = validate_project(payload.get("project") or {})
    wanted_key = str(payload.get("key") or "").strip()

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        templates = lib.setdefault("templates", {})
        if not isinstance(templates, dict):
            raise RuntimeError("The saved templates need repair in the Discord Studio.")
        key = wanted_key if wanted_key in templates else ""
        if not key:
            if len(templates) >= MAX_TEMPLATES:
                raise StudioValidationError(
                    f"{MAX_TEMPLATES} templates are saved. Remove an unused one first."
                )
            key = _new_key(templates)
        templates[key] = {"name": name, "project": project}
        return {"key": key}

    result = await _mutate(guild, change)
    key = result["outcome"]["key"]
    saved = next((t for t in result["snapshot"]["library"]["templates"] if t["key"] == key), None)
    if saved is None or saved.get("project") != project:
        raise RuntimeError("The template save could not be verified on re-read.")
    return result


async def save_embed_theme(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    _actor_id(payload)
    name = theme_name(payload.get("name"))
    style = validate_theme(payload.get("style") or {})
    wanted_key = str(payload.get("key") or "").strip()

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        themes = lib.setdefault("themes", {})
        if not isinstance(themes, dict):
            raise RuntimeError("The saved themes need repair in the Discord Studio.")
        key = wanted_key if wanted_key in themes else ""
        if not key:
            if len(themes) >= MAX_THEMES:
                raise StudioValidationError(f"{MAX_THEMES} themes are saved. Remove an unused one first.")
            key = _new_key(themes)
        themes[key] = {"name": name, "style": style}
        return {"key": key}

    result = await _mutate(guild, change)
    key = result["outcome"]["key"]
    saved = next((t for t in result["snapshot"]["library"]["themes"] if t["key"] == key), None)
    if saved is None or saved.get("style") != style:
        raise RuntimeError("The theme save could not be verified on re-read.")
    return result


async def save_embed_media(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    _actor_id(payload)
    item = validate_media_item({"name": payload.get("name"), "url": payload.get("url")})
    wanted_key = str(payload.get("key") or "").strip()

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        media = lib.setdefault("media", {})
        if not isinstance(media, dict):
            raise RuntimeError("The saved media list needs repair in the Discord Studio.")
        key = wanted_key if wanted_key in media else ""
        if not key:
            if len(media) >= MAX_MEDIA_ITEMS:
                raise StudioValidationError(
                    f"{MAX_MEDIA_ITEMS} images are saved. Remove an unused one first."
                )
            key = _new_key(media)
        media[key] = item
        return {"key": key}

    result = await _mutate(guild, change)
    key = result["outcome"]["key"]
    saved = next((m for m in result["snapshot"]["library"]["media"] if m["key"] == key), None)
    if saved is None or saved.get("url") != item["url"]:
        raise RuntimeError("The media save could not be verified on re-read.")
    return result


async def delete_embed_item(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    _actor_id(payload)
    section = str(payload.get("section") or "").strip()
    key = str(payload.get("key") or "").strip()
    if section not in {"templates", "themes", "media"} or not key:
        raise RuntimeError("embed_delete_item requires payload.section (templates/themes/media) and payload.key")

    def change(lib: dict[str, Any]) -> dict[str, Any]:
        bucket = lib.get(section)
        if not isinstance(bucket, dict) or key not in bucket:
            raise RuntimeError("That saved item is no longer there.")
        bucket.pop(key, None)
        return {"section": section, "key": key}

    result = await _mutate(guild, change)
    if any(row["key"] == key for row in result["snapshot"]["library"][section]):
        raise RuntimeError("The delete could not be verified on re-read.")
    return result


# ---------------------------------------------------------------------
# Publish — plain projects only (see the module docstring). The send
# mirrors the Discord publish flow for this class of post: smart text
# resolved, the Studio's renderer, link buttons only, no pings, and
# the same published-history record shape.
# ---------------------------------------------------------------------


async def publish_embed(guild: discord.Guild, payload: Mapping[str, Any]) -> dict[str, Any]:
    actor = _actor_id(payload)
    project = validate_project(payload.get("project") or {})
    if project.get("role_actions"):
        raise StudioValidationError(
            "This project has self-role buttons. Those controls are wired live when a post is "
            "published from the Discord Studio, so publish this one there — the dashboard "
            "won't post a version whose buttons can't work."
        )
    if project.get("form"):
        raise StudioValidationError(
            "This project has a form attached. Forms are wired live when a post is published "
            "from the Discord Studio, so publish this one there."
        )
    try:
        channel_id = int(payload.get("channel_id") or 0)
    except (TypeError, ValueError):
        channel_id = 0
    channel = guild.get_channel(channel_id) if channel_id > 0 else None
    if not _is_text_channel(channel):
        raise RuntimeError("Pick a text channel in this server to post to.")
    me = guild.me
    if me is not None:
        perms = channel.permissions_for(me)
        missing = [
            label
            for ok, label in (
                (perms.view_channel, "view the channel"),
                (perms.send_messages, "send messages"),
                (perms.embed_links, "embed links"),
            )
            if not ok
        ]
        if missing:
            raise RuntimeError(f"Dank Shield can't post in #{channel.name}: it needs to " + ", ".join(missing) + ".")

    resolved = resolve_smart_text(
        project,
        guild_name=guild.name,
        channel_name=channel.name,
        member_count=guild.member_count,
    )
    message = await channel.send(
        content=resolved["content"] or None,
        embeds=render_embeds(resolved),
        view=link_view(resolved),
        allowed_mentions=discord.AllowedMentions.none(),
    )

    post_key = f"{channel.id}:{message.id}"
    tracked = False
    try:
        source, lib = await _load(guild.id)
        lib = deepcopy(dict(lib))
        record: dict[str, Any] = {
            "channel_id": str(channel.id),
            "message_id": str(message.id),
            "by": str(actor),
            "role_token": "",
            "role_mode": resolved["role_mode"],
            "role_actions": [],
            "form": None,
            "form_token": "",
        }
        try:
            from .embed_studio_storage_v2 import storage_v2_enabled

            if storage_v2_enabled():
                record["repost_source"] = validate_project(deepcopy(resolved))
        except Exception:
            pass
        published = lib.setdefault("published", {})
        if isinstance(published, dict):
            published[post_key] = record
            lib["published"] = trim_published_history(published, max_posts=20)
            tracked = post_key in lib["published"] and await _save(guild.id, source, lib)
    except Exception:
        tracked = False

    return {
        "status": "ok",
        "message_id": str(message.id),
        "channel_id": str(channel.id),
        "channel_name": channel.name,
        "jump_url": message.jump_url,
        "tracked": bool(tracked),
        "snapshot": await _fresh_snapshot(guild),
    }
