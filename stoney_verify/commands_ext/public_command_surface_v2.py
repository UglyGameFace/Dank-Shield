from __future__ import annotations

"""Final Discord-visible public command surface.

All implementation modules are registered first so their services, listeners,
persistent views, safety checks, and compatibility shims remain loaded. This
module then compacts only the *application-command tree* into a few stable
doorways backed by action-complete UI centers.
"""

from typing import Any, Callable, Optional

import discord
from discord import app_commands

from ..navigation_registry import (
    CATEGORIES,
    FEATURES,
    NavigationCategory,
    NavigationFeature,
    category_by_key,
    feature_by_key,
    features_for_category,
    grouped_features,
    RECENT_UPDATES,
    recent_features,
    search_features,
)
from ..help_guides import HELP_GUIDES
from ..panel_lifecycle import PRIVATE_MENU_TTL_SECONDS
from ..ui import DankChoice, DankPickerView, chunk_choices
from .public_setup_group import dank_group

_INSTALLED = False

_UPLOAD_CHOICES = [
    app_commands.Choice(name="Join Card Background", value="join_background"),
    app_commands.Choice(name="Exit Card Background", value="exit_background"),
    app_commands.Choice(name="Custom Card Font", value="custom_font"),
    app_commands.Choice(name="Soundboard Clip", value="soundboard_clip"),
]


async def _private(
    interaction: discord.Interaction,
    content: str = "",
    *,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
) -> None:
    payload: dict[str, Any] = {
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if content:
        payload["content"] = content
    if embed is not None:
        payload["embed"] = embed
    if view is not None:
        payload["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


async def _replace_panel(
    interaction: discord.Interaction,
    *,
    content: str = "",
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
) -> None:
    payload: dict[str, Any] = {
        "content": content or None,
        "embed": embed,
        "view": view,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if interaction.response.is_done():
        await interaction.edit_original_response(**payload)
    elif interaction.message is not None:
        await interaction.response.edit_message(**payload)
    else:
        await interaction.response.send_message(**payload, ephemeral=True)


class _OwnedView(discord.ui.View):
    def __init__(self, owner_id: int, *, timeout: float = PRIVATE_MENU_TTL_SECONDS) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) == self.owner_id:
            return True
        await _private(interaction, "❌ Open your own `/dank home` panel to use these controls.")
        return False


def _home_embed(status: Any = None) -> discord.Embed:
    if status is not None:
        return _status_home_embed(status)
    embed = discord.Embed(
        title="🛡️ DANK SHIELD",
        description=(
            "**HOME**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🎫 **Tickets** — open or manage support tickets\n"
            "✅ **Verify** — check verification status\n"
            "⚙️ **Setup** — set up and change server settings\n"
            "🔊 **Voice** — temporary voice channels, VC callouts, captions, and voice safety\n"
            "🩺 **Check** — see whether everything is working\n"
            "❓ **Help** — plain how-to guides\n"
            "🧭 **All Features** — every tool, grouped by section\n\n"
            "Press a button below. Every button opens on this same panel."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Private controls • about 15 minutes")
    return embed


# Help is a small guided doorway, not a second handwritten command directory.
# Destinations and visible labels are always resolved from the canonical registry.
# Menu Phase 4 rebuilt the topics on the home categories: each topic is a
# union of whole registry categories and its destinations are resolved from
# the registry at import, so a new destination joins its category's topic
# automatically and every destination appears in exactly one topic. Tiny
# categories share a topic so the topic picker stays short.
_HELP_TOPIC_DEFS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("setup", "Setup & Server Settings",
     "Set up the server, Pro coverage, and backups.", ("setup",)),
    ("access", "Onboarding & Access",
     "Verification, welcome messages, and member setup.", ("access",)),
    ("safety", "Safety & Moderation",
     "Protection, member review, and moderation tools.", ("safety",)),
    ("people", "Members, Roles & Profiles",
     "Roles, profile building, and birthday celebrations.", ("people",)),
    ("community", "Community & Engagement",
     "Pings, tools, sharing, events, and the community hub.", ("community",)),
    ("design", "Design, Voice & Studios",
     "Posts, appearance, every studio, soundboard, captions, and voice safety.",
     ("design", "voice")),
    ("reminders", "Reminders & Tickets",
     "Reminder rules and preferences, plus support tickets.", ("actions", "tickets")),
    ("my", "My Dank Shield & Bot Health",
     "Your profile and pings, bot status, logs and stats, and help itself.",
     ("my", "ops", "utilities")),
)


def _topic_feature_keys(category_keys: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        feature.key
        for category_key in category_keys
        for feature in features_for_category(category_key)
    )


_HELP_TOPICS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = tuple(
    (key, label, summary, _topic_feature_keys(category_keys))
    for key, label, summary, category_keys in _HELP_TOPIC_DEFS
)


def _help_topic(topic_key: str) -> tuple[str, str, str, tuple[str, ...]]:
    for item in _HELP_TOPICS:
        if item[0] == topic_key:
            return item
    raise ValueError("Unknown Dank Shield help topic")


def _help_embed() -> discord.Embed:
    embed = discord.Embed(
        title="❓ Learn Dank Shield",
        description=(
            "Pick a topic, then choose **How to use** for a feature.\n"
            "Each guide explains what to do, what happens, and what to check.\n\n"
            "**Find Help** searches for a task in your own words. "
            "**Browse Guides** covers every tool, not just popular ones."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Private help • Reading a guide never changes server settings")
    return embed


def _help_topic_embed(topic_key: str) -> discord.Embed:
    _, label, summary, feature_keys = _help_topic(topic_key)
    embed = discord.Embed(
        title=f"❓ {label}",
        description=f"{summary}\n\nChoose a **How to use** button below to get the full instructions.",
        color=discord.Color.blurple(),
    )
    for key in feature_keys:
        feature = feature_by_key(key)
        if feature is None:
            raise RuntimeError(f"Help destination {key!r} has no canonical feature")
        guide = HELP_GUIDES[key]
        embed.add_field(
            name=f"{feature.emoji} {feature.label}" + (" • Staff" if feature.manager_only else ""),
            value=f"{guide.purpose}\n**Start:** {guide.steps[0]}",
            inline=False,
        )
    embed.set_footer(text="Short overview here • Full steps under How to use")
    return embed


def _help_guide_embed(feature_key: str) -> discord.Embed:
    feature = feature_by_key(feature_key)
    if feature is None:
        raise ValueError("Unknown help destination")
    guide = HELP_GUIDES[feature_key]
    lines = [guide.purpose, "", "**How to use**"]
    lines.extend(f"**{i}.** {step}" for i, step in enumerate(guide.steps, 1))
    lines.extend(("", "**What to expect**", guide.outcome))
    if guide.caution:
        lines.extend(("", "**Important**", guide.caution))
    embed = discord.Embed(
        title=f"{feature.emoji} How to use {feature.label}",
        description="\n".join(lines),
        color=discord.Color.blurple(),
    )
    embed.set_footer(
        text="Staff permissions required" if feature.manager_only
        else "Member-accessible feature • Server choices may vary"
    )
    return embed


def _help_category_embed(category_key: str) -> discord.Embed:
    category = category_by_key(category_key)
    if category is None:
        raise ValueError("Unknown help category")
    features = features_for_category(category_key)
    embed = discord.Embed(
        title=f"📖 Guides: {category.label}",
        description=(
            f"{category.description}\n\n"
            "Choose a feature below to read its steps. "
            f"**{len(features)} guide(s)** in this section."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Browse Guides includes every registered feature")
    return embed


def _help_search_embed(query: str, results: list[NavigationFeature]) -> discord.Embed:
    embed = discord.Embed(
        title="🔎 Help search",
        description=(
            (f"Found **{len(results)}** guide(s) for your question. "
             "Choose one to learn how to use it.")
            if results else
            "No direct match. Try a feature or task word such as "
            "**verification**, **ticket**, **invite**, or **video**. "
            "You can also browse by section."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Search results open instructions, not live actions")
    return embed


def _search_help_guides(query: str) -> list[NavigationFeature]:
    # Questions often include filler that registry aliases do not contain.
    # Trim conversational introductions but retain the actual feature words.
    import re

    cleaned = re.sub(
        r"^(?:please\s+)?(?:how\s+(?:do|can|should)\s+i\s+|"
        r"how\s+to\s+|i\s+(?:need|want)\s+to\s+|"
        r"show\s+me\s+how\s+to\s+|help\s+me\s+(?:with|use)\s+)",
        "",
        str(query or "").strip().lower(),
    )
    cleaned = re.sub(r"^(?:use|set\s+up|configure|open|find|the)\s+", "", cleaned)
    cleaned = re.sub(r"[?.!]+$", "", cleaned).strip()
    matches = search_features(cleaned or query, limit=20)
    if matches:
        return matches

    # A natural sentence may have filler words in the middle ("send a
    # reminder now"). Remove those without discarding the useful task words.
    stopwords = {"a", "an", "the", "my", "to", "for", "on", "in", "with",
                 "please", "that", "i", "me", "do", "can", "how", "some"}
    words = [word for word in re.findall(r"[a-z0-9]+", cleaned)
             if word not in stopwords]
    if not words:
        return []

    compact = " ".join(words)
    matches = search_features(compact, limit=20)
    if matches:
        return matches

    # Last resort: rank words against registered names/aliases, never against
    # invented capabilities. Require every meaningful word to be represented.
    def rank(feature: NavigationFeature) -> int:
        sources = [
            feature.label.lower(), feature.key.replace("_", " "),
            *(alias.lower() for alias in feature.aliases),
        ]
        combined = " ".join(sources)
        if not all(any(word in source for source in sources) for word in words):
            return 0
        return sum(4 if word in feature.label.lower() else 2 for word in words) + (
            6 if compact in combined else 0
        )

    scored = [(rank(feature), index, feature)
              for index, feature in enumerate(FEATURES)]
    scored = [entry for entry in scored if entry[0] > 0]
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [feature for _score, _index, feature in scored[:15]]


def _asset_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📎 Card Assets",
        description=(
            "Discord cannot open an attachment picker from a button, so **card asset** uploads use the compact "
            "`/dank upload` command. Member-facing `/toke upload:` is a separate optional media attachment on the Toke post."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Upload choices",
        value=(
            "• **Join Card Background** — PNG/JPG/WEBP artwork\n"
            "• **Exit Card Background** — PNG/JPG/WEBP artwork\n"
            "• **Custom Card Font** — validated supported font file"
        ),
        inline=False,
    )
    embed.add_field(
        name="Remove uploaded font",
        value="Use **Clear Font** below. No extra slash command is needed.",
        inline=False,
    )
    return embed


_FEATURE_ROUTE_KEYS = frozenset(
    {
        "setup_center",
        "dank_shield_pro",
        "server_backups",
        "levels",
        "social_alerts",
        "analytics",
        "economy",
        "starboard",
        "giveaways",
        "reaction_roles",
        "custom_commands",
        "automations",
        "forms",
        "temp_voice",
        "vc_callouts",
        "ticket_transcripts",
        "verification",
        "action_reminder_center",
        "welcome",
        "member_setup_manager",
        "protection",
        "members_moderation",
        "roles_profiles",
        "profile_builder",
        "birthdays",
        "community_pings_manager",
        "community_tools",
        "dead_server_clapbacks",
        "embed_studio",
        "share_router",
        "toke_settings",
        "somewhere_420",
        "community_hub",
        "tickets",
        "server_design",
        "seasonal_names",
        "studio_hub",
        "soundboard_studio",
        "live_captions",
        "voice_safety",
        "status",
        "my_member_setup",
        "profile_tags",
        "help",
    }
)

_REGISTRY_ROUTE_KEYS = frozenset(item.key for item in FEATURES)
if _FEATURE_ROUTE_KEYS != _REGISTRY_ROUTE_KEYS:
    missing = sorted(_REGISTRY_ROUTE_KEYS - _FEATURE_ROUTE_KEYS)
    extra = sorted(_FEATURE_ROUTE_KEYS - _REGISTRY_ROUTE_KEYS)
    raise RuntimeError(
        f"Dank Shield navigation registry routing mismatch missing={missing} extra={extra}"
    )


def _category_embed(category: NavigationCategory) -> discord.Embed:
    embed = discord.Embed(
        title=f"{category.emoji} {category.label}",
        description=(
            f"**Home › {category.label}**\n{category.description}\n\n"
            "Choose a button below. 🔒 means server staff must open it."
        ),
        color=discord.Color.blurple(),
    )
    for group_name, features in grouped_features(category.key):
        lines = []
        for feature in features:
            lock = " 🔒" if feature.manager_only else ""
            lines.append(
                f"{feature.emoji} **{feature.label}**{lock}\n"
                f"  {feature.description}"
            )
        embed.add_field(
            name=group_name,
            value="\n\n".join(lines)[:1024],
            inline=False,
        )
    embed.set_footer(text="Blue = main tool • Grey = browse • Green = confirm • Red = delete")
    return embed


def _directory_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📚 All Dank Shield Features",
        description=(
            "Every available tool, grouped by what it helps you do. "
            "Choose a section below or use **Find Feature** on Home."
        ),
        color=discord.Color.blurple(),
    )
    for category in CATEGORIES:
        features = features_for_category(category.key)
        labels = " • ".join(f"{item.emoji} {item.label}" for item in features)
        embed.add_field(
            name=f"{category.emoji} {category.label}",
            value=labels[:1024] if labels else "No registered features.",
            inline=False,
        )
    embed.set_footer(text=f"Dank Shield • {len(FEATURES)} registered feature destinations")
    return embed


def _search_embed(query: str, results: list[NavigationFeature]) -> discord.Embed:
    embed = discord.Embed(
        title="🔎 Find a Feature",
        description=(
            f"Search: **{query or 'all features'}**\n"
            "Choose a result below. Search understands common names such as "
            "`voice safety`, `download channel`, `sesh`, `captions`, and `share router`."
        ),
        color=discord.Color.blurple(),
    )
    if not results:
        embed.add_field(
            name="No matches",
            value="Try a broader phrase, or open **📚 Directory** from Home.",
            inline=False,
        )
    else:
        lines = []
        for feature in results[:10]:
            category = category_by_key(feature.category)
            category_name = category.label if category is not None else feature.category
            lines.append(f"{feature.emoji} **{feature.label}** — {category_name}")
        embed.add_field(name=f"Matches • {len(results)}", value="\n".join(lines)[:1024], inline=False)
    embed.set_footer(text="Select the tool you want. Each tool checks permissions before making changes.")
    return embed


def _recent_embed() -> discord.Embed:
    embed = discord.Embed(
        title="✨ What's New in Dank Shield",
        description=(
            "**Home › New & Updated**\n"
            "These improvements are merged into the bot's code. "
            "They appear in your server after its bot deployment is updated. "
            "Tap a button to open the feature."
        ),
        color=discord.Color.blurple(),
    )
    grouped: dict[str, list[str]] = {}
    for update in RECENT_UPDATES:
        feature = feature_by_key(update.key)
        if feature is None:
            continue
        grouped.setdefault(update.merged_date, []).append(
            f"{feature.emoji} **{feature.label}: {update.headline}**\n"
            f"  {update.detail}"
        )
    for date, lines in grouped.items():
        embed.add_field(
            name=f"Updated {date}",
            value="\n\n".join(lines)[:1024],
            inline=False,
        )
    embed.set_footer(text="Only merged updates • Features not yet merged are not listed")
    return embed


async def _route_feature(interaction: discord.Interaction, feature_key: str) -> None:
    key = str(feature_key or "").strip()
    if key not in _FEATURE_ROUTE_KEYS:
        return await _private(interaction, "❌ That Dank Shield feature is not registered.")

    if key == "setup_center":
        from .public_command_hub import _invoke_saved
        return await _invoke_saved("setup", interaction)

    if key == "dank_shield_pro":
        from .public_membership import open_membership_panel
        return await open_membership_panel(interaction)

    if key == "server_backups":
        from stoney_verify.server_backup_ui import open_server_backups
        return await open_server_backups(interaction)

    if key == "levels":
        # Plain coroutine, NOT the group-decorated panel_command (a
        # discord.py Command object, which is not callable — that was the
        # 2026-12-30 "/dank levels did not respond" bug).
        from .public_leveling import open_levels_panel
        return await open_levels_panel(interaction)

    if key == "social_alerts":
        from .public_social_alerts import open_social_alerts_panel
        return await open_social_alerts_panel(interaction)

    if key == "analytics":
        from .public_analytics import open_analytics_panel
        return await open_analytics_panel(interaction)

    if key == "economy":
        # Plain coroutine, NOT the group-decorated panel_command (a
        # discord.py Command object, which is not callable — see #1019).
        from .public_economy import open_economy_panel
        return await open_economy_panel(interaction)

    if key == "starboard":
        # Plain coroutine, NOT the group-decorated panel_command (a
        # discord.py Command object, which is not callable — see #1019).
        from .public_starboard import open_starboard_panel
        return await open_starboard_panel(interaction)

    if key == "giveaways":
        # Plain coroutine, NOT the group-decorated panel_command (a
        # discord.py Command object, which is not callable — see #1019).
        from .public_giveaways import open_giveaways_panel
        return await open_giveaways_panel(interaction)

    if key == "reaction_roles":
        # Plain coroutine (see #1019). Reaction roles have no slash
        # command of their own by design — this registry route is the
        # only way in, keeping the /dank contract at 24 of 25.
        from .public_reaction_roles import open_reaction_roles_panel
        return await open_reaction_roles_panel(interaction)

    if key == "custom_commands":
        # Plain coroutine (see #1019). Custom commands have no slash
        # command of their own by design — this registry route is the
        # only way in, keeping the /dank contract at 24 of 25.
        from .public_custom_commands import open_custom_commands_panel
        return await open_custom_commands_panel(interaction)

    if key == "automations":
        # Plain coroutine (see #1019). Automations have no slash
        # command of their own by design — this registry route is the
        # only way in, keeping the /dank contract at 24 of 25.
        from .public_automations import open_automations_panel
        return await open_automations_panel(interaction)

    if key == "forms":
        # Plain coroutine (see #1019). Forms have no slash command
        # of their own by design — this registry route is the only
        # way in, keeping the /dank contract at 24 of 25.
        from .public_forms import open_forms_panel
        return await open_forms_panel(interaction)

    if key == "temp_voice":
        # Plain coroutine (see #1019). Temporary voice channels have
        # no slash command of their own by design — this registry
        # route is the only way in, keeping the /dank contract at
        # 24 of 25.
        from .public_temp_voice import open_temp_voice_panel
        return await open_temp_voice_panel(interaction)

    if key == "vc_callouts":
        # Plain coroutine (see #1019). VC callouts have no slash
        # command of their own by design — this registry route is
        # the only way in, keeping the /dank contract at 24 of 25.
        from .public_vc_callouts import open_vc_callouts_panel
        return await open_vc_callouts_panel(interaction)

    if key == "ticket_transcripts":
        # Plain coroutine (see #1019). Ticket transcripts have no
        # slash command of their own by design — this registry route
        # is the only way in, keeping the /dank contract at 24 of 25.
        from .public_ticket_transcripts import open_ticket_transcripts_panel
        return await open_ticket_transcripts_panel(interaction)

    if key == "verification":
        from .public_verify_command_center import open_verify_command_center
        return await open_verify_command_center(interaction)

    if key == "action_reminder_center":
        from .public_action_center import open_action_center
        return await open_action_center(interaction)

    if key == "welcome":
        from stoney_verify.member_lifecycle_setup_center import open_member_lifecycle_setup
        return await open_member_lifecycle_setup(interaction)

    if key == "member_setup_manager":
        from .public_member_setup import open_member_setup_admin
        return await open_member_setup_admin(interaction)

    if key == "protection":
        from . import public_protection_center
        await public_protection_center._ack_protection_entry(interaction)
        from .public_setup_group import _require_setup_permission
        if not await _require_setup_permission(interaction):
            return
        return await public_protection_center._refresh_panel(
            interaction,
            content="🛡️ Protection Center opened from Dank Shield navigation.",
        )

    if key == "members_moderation":
        from .public_mod_command_center import open_mod_command_center
        return await open_mod_command_center(interaction)

    if key == "roles_profiles":
        from .public_role_center import open_roles_profiles_center
        return await open_roles_profiles_center(interaction)

    if key == "profile_builder":
        from .public_self_roles_group import _post_profile_builder
        return await _post_profile_builder(
            interaction,
            title="Profile Panel",
            replace_message=True,
        )

    if key == "birthdays":
        from .public_birthdays import open_member_birthday
        return await open_member_birthday(interaction)

    if key == "community_pings_manager":
        from .public_toke import open_community_ping_setup
        return await open_community_ping_setup(interaction, replace_message=True)

    if key == "community_tools":
        from .public_community_tools import open_community_tools
        return await open_community_tools(interaction, replace_message=True)

    if key == "dead_server_clapbacks":
        from .public_dead_server_clapbacks import open_dead_server_clapbacks
        return await open_dead_server_clapbacks(interaction)

    if key == "embed_studio":
        from ..embed_studio_ui import open_embed_studio
        return await open_embed_studio(interaction)

    if key == "share_router":
        from .public_share_router import open_share_router
        return await open_share_router(interaction, replace_message=True)

    if key == "toke_settings":
        from stoney_verify.toke_live_ui import open_toke_settings
        return await open_toke_settings(interaction, replace=True)

    if key == "somewhere_420":
        from .public_somewhere_420 import open_somewhere_420
        return await open_somewhere_420(interaction)

    if key == "community_hub":
        from .public_community_hub import open_community_hub
        return await open_community_hub(interaction, replace_message=True)

    if key == "tickets":
        # One Tickets centre, branched by authority (the Phase 0 pings
        # pattern): staff land on Ticket Operations; members land on the
        # member ticket view whose Open a Ticket runs the posted panel's
        # own flow. Operations re-checks staff internally as well.
        from .common import _staff_check
        if _staff_check(interaction):
            from .public_ticket_command_center import open_ticket_operations_center
            return await open_ticket_operations_center(interaction)
        from .public_ticket_command_center import open_member_ticket_center
        return await open_member_ticket_center(interaction)

    if key == "server_design":
        from . import public_design_bridge
        return await public_design_bridge.open_design_studio_from_setup(interaction)

    if key == "seasonal_names":
        from .public_seasonal_names import open_seasonal_names_staff
        return await open_seasonal_names_staff(interaction)

    if key == "soundboard_studio":
        from .public_soundboard_studio import open_soundboard_studio
        return await open_soundboard_studio(interaction)

    if key == "live_captions":
        from .public_live_captions import open_server_live_captions
        return await open_server_live_captions(interaction, replace_message=True)

    if key == "voice_safety":
        # Voice Safety remains owned by Protection Center; navigation must
        # never duplicate guild permissions, consent, or receiver management.
        from .public_voice_safety import open_voice_safety_center
        return await open_voice_safety_center(interaction)

    if key == "status":
        # Menu Phase 3: status is the surviving Ops destination. Logs,
        # Server Stats and Diagnostics are sections inside it; their
        # /dank shortcuts land on the section directly via the shortcut
        # routing below.
        from .public_ops_center import open_ops_center
        return await open_ops_center(interaction)

    if key == "studio_hub":
        # Menu Phase 4: one doorway to every studio. The hub dispatches
        # back through this route for registered studios, so each studio
        # keeps its own opener and permission checks.
        from .public_studio_hub import open_studio_hub
        return await open_studio_hub(interaction)

    if key == "my_member_setup":
        from .public_member_setup import open_member_setup
        return await open_member_setup(interaction, replace_message=True)

    if key == "profile_tags":
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await _private(interaction, "❌ Profile Tags & Cosmetics only works inside a server.")
        from .public_self_roles_group import _open_profile_cosmetics
        return await _open_profile_cosmetics(
            interaction,
            guild,
            member,
            replace_message=True,
        )

    if key == "help":
        return await _replace_panel(
            interaction,
            embed=_help_embed(),
            view=CompactHelpView(int(interaction.user.id)),
        )


def _status_home_embed(status: Any) -> discord.Embed:
    """Staff home: how the server is doing, then what needs a decision."""

    embed = discord.Embed(
        title=f"🛡️ {str(getattr(status, 'guild_name', '') or 'Dank Shield')}"[:256],
        description=(
            f"**{status.headline}**\n"
            "-# Pick a task below, or choose a section for everything else."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Setup", value=status.setup_label, inline=True)
    embed.add_field(name="Protection", value=status.protection_label, inline=True)
    embed.add_field(name="Open tickets", value=status.tickets_label, inline=True)
    attention = list(getattr(status, "attention", []) or [])
    if attention:
        # Spec §4.1: attention is TEXT pointing at Check, never extra
        # buttons that move the home layout around.
        count = len(attention)
        lines = [f"⚠️ **{count} thing{'s' if count != 1 else ''} need attention — press 🩺 Check**"]
        lines.extend(f"• {item.text}" for item in attention)
        embed.add_field(
            name="Needs attention",
            value="\n".join(lines)[:1024],
            inline=False,
        )
    embed.set_footer(text="Private to you • about 15 minutes")
    return embed


def _home_viewer_is_staff(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return False
    try:
        from .public_owner_authority import interaction_has_manage_guild_authority

        if interaction_has_manage_guild_authority(interaction):
            return True
    except Exception:
        pass
    try:
        from .common import _staff_check

        return bool(_staff_check(interaction))
    except Exception:
        return False


async def _ack_before_status(interaction: discord.Interaction) -> None:
    """Status can take a moment to load; acknowledge first so Discord doesn't time out."""

    if interaction.response.is_done():
        return
    try:
        if interaction.message is not None and interaction.type in (
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        ):
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
    except Exception:
        pass


async def _home_payload(interaction: discord.Interaction) -> tuple[discord.Embed, CompactDankHomeView]:
    owner_id = int(interaction.user.id)
    if not _home_viewer_is_staff(interaction):
        return _home_embed(), CompactDankHomeView(owner_id)
    await _ack_before_status(interaction)
    from .public_home_status import load_home_status

    try:
        status = await load_home_status(interaction.guild)
    except Exception:
        # Staff keep the staff controls even when the status load fails;
        # only the status text is missing, never the layout.
        return _home_embed(), CompactDankHomeView(owner_id, is_staff=True)
    return _home_embed(status), CompactDankHomeView(owner_id, status=status, is_staff=True)


async def _open_home(interaction: discord.Interaction) -> None:
    embed, view = await _home_payload(interaction)
    await _replace_panel(interaction, embed=embed, view=view)


async def _open_category(interaction: discord.Interaction, category_key: str) -> None:
    category = category_by_key(category_key)
    if category is None:
        return await _private(interaction, "❌ That Dank Shield category is unavailable.")
    await _replace_panel(
        interaction,
        embed=_category_embed(category),
        view=FeatureCategoryView(int(interaction.user.id), category.key),
    )


async def _open_recent(interaction: discord.Interaction) -> None:
    await _replace_panel(
        interaction,
        embed=_recent_embed(),
        view=RecentFeaturesView(int(interaction.user.id)),
    )


async def _open_directory(interaction: discord.Interaction) -> None:
    await _replace_panel(
        interaction,
        embed=_directory_embed(),
        view=FeatureDirectoryView(int(interaction.user.id)),
    )


class FeatureSearchModal(discord.ui.Modal, title="Find a Dank Shield Feature"):
    query = discord.ui.TextInput(
        label="What are you looking for?",
        placeholder="invite shield, ping roles, member setup, captions…",
        required=True,
        min_length=1,
        max_length=100,
    )

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = str(self.query.value or "").strip()
        results = search_features(text)
        if not results:
            return await _replace_panel(
                interaction,
                embed=_search_embed(text, results),
                view=FeatureSearchEmptyView(self.owner_id),
            )

        choices = [
            DankChoice(
                label=item.label,
                value=item.key,
                description=(
                    f"{category_by_key(item.category).label if category_by_key(item.category) else item.category} • "
                    f"{item.description}"
                ),
                emoji=item.emoji,
            )
            for item in results
        ]

        async def picked(pick_interaction: discord.Interaction, value: str) -> None:
            await _route_feature(pick_interaction, value)

        async def home(home_interaction: discord.Interaction) -> None:
            await _open_home(home_interaction)

        view = DankPickerView(
            author_id=self.owner_id,
            choices=choices,
            on_pick=picked,
            custom_id="dank:navigation:search:results:v1",
            placeholder="Choose a matching feature…",
            title="Find a Feature",
            on_home=home,
            home_label="Dank Shield Home",
        )
        await _replace_panel(interaction, embed=_search_embed(text, results), view=view)


class _NavigationPickerView(DankPickerView):
    """House picker for /dank home and Help panels.

    Mirrors _OwnedView's owner gate, and pages long choice lists with
    chunk_choices so every option stays reachable past Discord's
    25-option select limit instead of being silently cut off.
    """

    def __init__(
        self, owner_id: int, *, choices: Any, on_pick: Any,
        custom_id: str, placeholder: str, title: str = "Dank Shield",
        on_home: Any = None, home_label: str = "Back", page: int = 0,
    ) -> None:
        all_choices = list(choices or [])
        pages = chunk_choices(all_choices) or [[]]
        page = max(0, min(int(page), len(pages) - 1))
        super().__init__(
            author_id=int(owner_id),
            choices=pages[page],
            on_pick=on_pick,
            custom_id=f"{custom_id}:{page}" if len(pages) > 1 else custom_id,
            placeholder=(
                f"{placeholder} • Page {page + 1}/{len(pages)}"
                if len(pages) > 1 else placeholder
            ),
            title=title,
            timeout=PRIVATE_MENU_TTL_SECONDS,
            on_home=on_home,
            home_label=home_label,
        )
        self._all_choices = all_choices
        self._picker_on_pick = on_pick
        self._base_custom_id = custom_id
        self._base_placeholder = placeholder
        self._picker_title = title
        self._picker_on_home = on_home
        self._picker_home_label = home_label
        self.page = page
        self.pages = len(pages)
        if len(pages) > 1:
            self.add_item(_NavigationPickerPageButton(delta=-1, disabled=page <= 0))
            self.add_item(_NavigationPickerPageButton(delta=1, disabled=page >= len(pages) - 1))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(interaction.user.id) == int(self.author_id):
            return True
        await _private(interaction, "❌ Open your own `/dank home` panel to use these controls.")
        return False

    def _for_page(self, page: int) -> "_NavigationPickerView":
        return _NavigationPickerView(
            int(self.author_id), choices=self._all_choices, on_pick=self._picker_on_pick,
            custom_id=self._base_custom_id, placeholder=self._base_placeholder,
            title=self._picker_title, on_home=self._picker_on_home,
            home_label=self._picker_home_label, page=page,
        )


class _NavigationPickerPageButton(discord.ui.Button):
    def __init__(self, *, delta: int, disabled: bool) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            emoji="◀️" if delta < 0 else "▶️",
            style=discord.ButtonStyle.secondary,
            custom_id=(
                "dank:navigation:picker:prev" if delta < 0
                else "dank:navigation:picker:next"
            ),
            row=2, disabled=bool(disabled),
        )
        self.delta = int(delta)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, _NavigationPickerView) or not await view.interaction_check(interaction):
            return
        page = max(0, min(view.page + self.delta, view.pages - 1))
        await interaction.response.edit_message(view=view._for_page(page))


class _NavigationPickerOpenButton(discord.ui.Button):
    """Swaps the current navigation panel for a house picker on the same message."""

    def __init__(
        self, *, label: str, emoji: str | None, custom_id: str, row: int,
        heading: str, description: str,
        build: Callable[[discord.Interaction], _NavigationPickerView],
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style, custom_id=custom_id, row=row)
        self._heading = heading
        self._description = description
        self._build = build

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if isinstance(view, _OwnedView) and not await view.interaction_check(interaction):
            return
        embed = discord.Embed(
            title=self._heading, description=self._description,
            color=discord.Color.blurple(),
        )
        await _replace_panel(interaction, embed=embed, view=self._build(interaction))


def _section_choices() -> list[DankChoice]:
    return [
        DankChoice(
            label=category.label[:100],
            value=category.key,
            emoji=category.emoji,
            description=category.description[:100],
        )
        for category in CATEGORIES
    ]


def _section_picker_view(
    interaction: discord.Interaction, *, back: str,
) -> _NavigationPickerView:
    async def picked(pick_interaction: discord.Interaction, value: str) -> None:
        await _open_category(pick_interaction, value)

    async def home(home_interaction: discord.Interaction) -> None:
        if back == "directory":
            await _open_directory(home_interaction)
        else:
            await _open_home(home_interaction)

    return _NavigationPickerView(
        int(interaction.user.id),
        choices=_section_choices(),
        on_pick=picked,
        custom_id="dank:home:sections:v1",
        placeholder="🧭 Choose a section…",
        title="Choose a Section",
        on_home=home,
        home_label="Back",
    )


def _section_open_button(*, row: int, back: str) -> _NavigationPickerOpenButton:
    return _NavigationPickerOpenButton(
        label="Choose a Section", emoji="🧭",
        custom_id="dank:home:sections:open:v1", row=row,
        heading="🧭 Choose a Section",
        description="Pick a section, then choose what you want to do.",
        build=lambda interaction: _section_picker_view(interaction, back=back),
        style=discord.ButtonStyle.primary,
    )


# Blue marks the main starting point, never a staff-access level.
# Real authorization remains inside each existing feature owner.
_MAIN_FEATURE_KEYS = frozenset({
    "setup_center", "verification", "action_reminder_center", "protection",
    "roles_profiles", "share_router", "tickets", "embed_studio",
    "live_captions", "my_member_setup", "help",
})


class _FeatureButton(discord.ui.Button):
    def __init__(self, feature: NavigationFeature, *, row: int) -> None:
        super().__init__(
            label=feature.label,
            emoji=feature.emoji,
            style=(discord.ButtonStyle.primary if feature.key in _MAIN_FEATURE_KEYS
                   else discord.ButtonStyle.secondary),
            custom_id=f"dank:navigation:feature:{feature.key}:v1"[:100],
            row=row,
        )
        self.feature_key = feature.key

    async def callback(self, interaction: discord.Interaction) -> None:
        await _route_feature(interaction, self.feature_key)


class _FindFeatureButton(discord.ui.Button):
    def __init__(self, *, row: int = 3) -> None:
        super().__init__(
            label="Find Feature",
            emoji="🔎",
            style=discord.ButtonStyle.primary,
            custom_id="dank:navigation:find:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(FeatureSearchModal(int(interaction.user.id)))


class _RecentFeaturesButton(discord.ui.Button):
    def __init__(self, *, row: int = 2) -> None:
        super().__init__(
            label="New & Updated",
            emoji="✨",
            style=discord.ButtonStyle.primary,
            custom_id="dank:navigation:recent:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_recent(interaction)


class _AllFeaturesButton(discord.ui.Button):
    def __init__(self, *, row: int = 3) -> None:
        super().__init__(
            label="All Features",
            emoji="🧭",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:navigation:all:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_directory(interaction)


class _HelpNavigationButton(discord.ui.Button):
    def __init__(self, *, row: int = 1) -> None:
        super().__init__(
            label="Help",
            emoji="❓",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:navigation:help:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _route_feature(interaction, "help")


class _VoiceSectionButton(discord.ui.Button):
    """Direct home entry into the Voice & Accessibility section.

    2026-12-31: the owner opened /dank home and could not find Voice
    at all — the section existed, but only behind All Features ->
    Choose a Section (a dropdown). This button opens the registry's
    "voice" category view in place, one press from home. The label is
    the plain word owners look for; the section it opens keeps the
    registry's full "Voice & Accessibility" name.
    """

    def __init__(self, *, row: int) -> None:
        super().__init__(
            label="Voice",
            emoji="🔊",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:home:voice:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_category(interaction, "voice")


class _HomeButton(discord.ui.Button):
    def __init__(self, *, row: int, label: str = "Home") -> None:
        super().__init__(
            label=label,
            emoji="🏠",
            style=discord.ButtonStyle.secondary,
            custom_id=f"dank:navigation:home:{row}:{label.lower().replace(' ', '_')}:v1"[:100],
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_home(interaction)


class _CloseNavigationButton(discord.ui.Button):
    def __init__(self, *, row: int) -> None:
        super().__init__(
            label="Close",
            emoji="✖️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"dank:navigation:close:{row}:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _replace_panel(interaction, content="Dank Shield navigation closed.", embed=None, view=None)


class _CategoryNavButton(discord.ui.Button):
    def __init__(self, *, category_key: str, action: str, row: int) -> None:
        self.category_key = str(category_key)
        self.action = str(action)
        labels = {
            "back": ("Back", "⬅️"),
            "home": ("Home", "🏠"),
            "refresh": ("Refresh", "🔄"),
        }
        label, emoji = labels[self.action]
        super().__init__(
            label=label,
            emoji=emoji,
            style=discord.ButtonStyle.secondary,
            custom_id=f"dank:navigation:category:{self.category_key}:{self.action}:v1"[:100],
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.action in {"back", "home"}:
            await _open_home(interaction)
        else:
            await _open_category(interaction, self.category_key)


# The home panel's feature buttons, in spec §4.1 order.
# (label, emoji, canonical feature key, staff_only)
# 2026-12-31 (home Voice entry): "Roles" lost its direct home button
# so the staff home stays at the 10-control cap with a Voice section
# entry added (see CompactDankHomeView). Roles & Profiles is NOT
# gone: it stays reachable from home via All Features -> Choose a
# Section -> Members, Roles & Profiles, via Find Feature, and via
# Help — the roles_profiles route itself is unchanged.
HOME_BUTTONS: tuple[tuple[str, str, str, bool], ...] = (
    ("Tickets", "🎫", "tickets", False),
    ("Verify", "✅", "verification", False),
    ("Safety", "🛡️", "protection", True),
    ("Members", "👥", "members_moderation", True),
    ("Setup", "⚙️", "setup_center", False),
)

# Kept for import compatibility: the everyday routed jobs on the home.
HOME_TASKS: tuple[tuple[str, str, str], ...] = tuple(
    (label, emoji, key) for label, emoji, key, _staff in HOME_BUTTONS
)


class _HomeTaskButton(discord.ui.Button):
    def __init__(self, label: str, emoji: str, feature_key: str, *, row: int) -> None:
        super().__init__(
            label=label,
            emoji=emoji,
            style=discord.ButtonStyle.primary,
            custom_id=f"dank:home:task:{feature_key}:v1"[:100],
            row=row,
        )
        self.feature_key = feature_key

    async def callback(self, interaction: discord.Interaction) -> None:
        await _route_feature(interaction, self.feature_key)


class _CheckButton(discord.ui.Button):
    def __init__(self, *, row: int) -> None:
        super().__init__(
            label="Check",
            emoji="🩺",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:home:check:v1",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        attention = list(getattr(view, "attention_items", []) or []) if view is not None else []
        await _open_check(interaction, attention=attention)


class _CheckFixButton(discord.ui.Button):
    """One attention item's route on the Check panel (spec §4.6 B8)."""

    def __init__(self, label: str, feature_key: str, *, row: int) -> None:
        super().__init__(
            label=str(label or "Open")[:20],
            style=discord.ButtonStyle.primary,
            custom_id=f"dank:home:check:fix:{feature_key}:v1"[:100],
            row=row,
        )
        self.feature_key = feature_key

    async def callback(self, interaction: discord.Interaction) -> None:
        # Setup's guided-test routes are actions on the setup flow, not
        # navigation-registry features: they open the exact panel that
        # resolves the Check item (the guided test at the first
        # unconfirmed flow, or the finish step itself). Routing them to
        # the Setup home instead stranded setup completion (2026-12-28).
        if self.feature_key == "setup_guided_test":
            from ..setup_ui import public_setup_recommend as setup_module

            await setup_module._open_test_launch(interaction)
            return
        if self.feature_key == "setup_finish":
            from ..setup_ui import public_setup_recommend as setup_module

            await setup_module._finish_setup(interaction)
            return
        await _route_feature(interaction, self.feature_key)


def _check_embed(interaction: discord.Interaction, *, attention: list[Any]) -> discord.Embed:
    """Minimal truthful Check (Slice 3): reads the shipped status surfaces.

    Sources: Slice 2's boot self-test + persistent-view snapshot and
    Slice 1's press counters, both via component_runtime_status, plus
    guild basics from the interaction itself. Read-only; anything that
    cannot be read shows as "Unknown", never as healthy.
    """

    from .. import press_answer
    from ..interaction_guard import component_runtime_status

    # The press that opened Check is a tracked press, but discord.py
    # gives no ordering guarantee between the runtime listener that
    # records it and this callback — reading the counters cold rendered
    # "0 received" on the very panel a press had just opened. Note the
    # press through the tracker first (idempotent: the listener's own
    # record, if it already landed, is the one that counts), then read.
    current_press = press_answer.is_tracked_press(interaction)
    if current_press:
        press_answer.note_press_received(interaction)

    try:
        runtime = component_runtime_status(getattr(interaction, "client", None))
    except Exception:
        runtime = {}
    gates = runtime.get("construction_gates") or {}
    presses = runtime.get("press_answer") or {}
    blockers = list(gates.get("blockers") or [])
    gate_known = bool(gates)
    gate_ok = gate_known and bool(gates.get("ok")) and not blockers

    received = int(presses.get("received") or 0)
    answered = int(presses.get("answered") or 0)
    if current_press:
        # This panel IS the current press's answer; the tracker's own
        # "answered" record for it lands after its grace window, so the
        # snapshot a user actually sees includes it here. (If this edit
        # fails, the panel is never displayed at all.)
        answered += 1
    fallback = int(presses.get("fallback_sent") or 0)
    failed = int(presses.get("answer_failed") or 0)

    guild = getattr(interaction, "guild", None)
    guild_name = str(getattr(guild, "name", "") or "This server")
    member_count = getattr(guild, "member_count", None)

    problems: list[str] = []
    if gate_known and not gate_ok:
        problems.extend(f"Panel check: {item}" for item in blockers)
    if failed:
        problems.append(f"{failed} press(es) could not be answered since the bot started.")
    if attention:
        problems.extend(str(getattr(item, "text", item)) for item in attention)

    if problems:
        headline = "⚠️ Some things need attention"
        color = discord.Color.gold()
    elif gate_known:
        headline = "✅ Everything checked is working"
        color = discord.Color.green()
    else:
        headline = "❓ Check could not read the bot's status"
        color = discord.Color.blurple()

    lines = [headline, ""]
    lines.append(f"**Server:** {guild_name}" + (f" • **Members:** {member_count}" if member_count else ""))
    client = getattr(interaction, "client", None)
    guilds = getattr(client, "guilds", None)
    if guilds is not None:
        lines.append(f"**Servers the bot is in:** {len(list(guilds))}")
    if gate_known:
        lines.append(
            "**Panels after restart:** "
            f"{'all registered, no duplicates' if gate_ok else 'problems found'} "
            f"({int(gates.get('persistent_view_count') or 0)} panels)"
        )
    else:
        lines.append("**Panels after restart:** Unknown — the boot check has not reported yet.")
    lines.append(
        "**Button presses since the bot started:** "
        f"{received} received • {answered} answered • "
        f"{fallback} answered by the safety fallback • {failed} could not be answered"
    )
    if problems:
        lines.extend(("", "**Needs attention**"))
        lines.extend(f"• {item}" for item in problems[:8])
        lines.append("")
        lines.append("Use the buttons below to open the place that fixes each item.")
    embed = discord.Embed(title="🩺 Check", description="\n".join(lines)[:4000], color=color)
    embed.set_footer(text="Read-only • Check changes nothing")
    return embed


class DankCheckView(_OwnedView):
    """The minimal Check panel: status text + one route button per problem."""

    def __init__(self, owner_id: int, *, attention: list[Any] | None = None) -> None:
        super().__init__(owner_id)
        self.attention_items = list(attention or [])
        for index, item in enumerate(self.attention_items[:4]):
            self.add_item(
                _CheckFixButton(
                    str(getattr(item, "button_label", "Open") or "Open"),
                    str(getattr(item, "feature_key", "") or ""),
                    row=index // 5,
                )
            )
        nav_row = 1 if self.attention_items else 0
        self.add_item(_HomeButton(row=nav_row))
        self.add_item(_CloseNavigationButton(row=nav_row))


async def _open_check(interaction: discord.Interaction, *, attention: list[Any] | None = None) -> None:
    items = list(attention or [])
    await _replace_panel(
        interaction,
        embed=_check_embed(interaction, attention=items),
        view=DankCheckView(int(interaction.user.id), attention=items),
    )


class CompactDankHomeView(_OwnedView):
    """The one Dank Shield home (spec §4.1).

    Same panel for everyone, never more than 10 controls. Staff-only
    controls (Safety, Members) are the only audience difference — same
    layout, same order otherwise. Attention is text in the embed pointing
    at Check, never buttons, so the home's shape never changes.

    2026-12-31 restructure (owner report: "voice isn't on the home
    page"): a Voice button now opens the Voice & Accessibility
    section directly from home. To hold the 10-control cap, the
    Roles task button moved into its section (All Features -> Choose
    a Section -> Members, Roles & Profiles); every feature reachable
    before stays reachable, and the Voice section is one press away.
    """

    def __init__(self, owner_id: int, *, status: Any = None, is_staff: bool | None = None) -> None:
        super().__init__(owner_id)
        self.status = status
        self.is_staff = bool(is_staff) if is_staff is not None else status is not None
        self.attention_items = list(getattr(status, "attention", []) or []) if status is not None else []

        row = 0
        placed_in_row = 0
        for label, emoji, feature_key, staff_only in HOME_BUTTONS:
            if staff_only and not self.is_staff:
                continue
            if placed_in_row >= 4:
                row += 1
                placed_in_row = 0
            self.add_item(_HomeTaskButton(label, emoji, feature_key, row=row))
            placed_in_row += 1
        if placed_in_row >= 4:
            row += 1
            placed_in_row = 0
        self.add_item(_CheckButton(row=row))
        placed_in_row += 1
        if placed_in_row >= 4:
            row += 1
            placed_in_row = 0
        self.add_item(_HelpNavigationButton(row=row))
        placed_in_row += 1
        if placed_in_row >= 4:
            row += 1
            placed_in_row = 0
        self.add_item(_VoiceSectionButton(row=row))
        row += 1
        self.add_item(_AllFeaturesButton(row=row))
        self.add_item(_CloseNavigationButton(row=row))


class FeatureCategoryView(_OwnedView):
    def __init__(self, owner_id: int, category_key: str) -> None:
        super().__init__(owner_id)
        self.category_key = str(category_key)
        groups = grouped_features(self.category_key)
        features = tuple(feature for _label, group in groups for feature in group)
        for index, feature in enumerate(features):
            self.add_item(_FeatureButton(feature, row=index // 5))

        nav_row = max(1, (len(features) + 4) // 5)
        if nav_row > 4:
            raise RuntimeError(
                f"Dank Shield category {self.category_key!r} exceeds the mobile component layout budget"
            )
        self.add_item(_CategoryNavButton(category_key=self.category_key, action="home", row=nav_row))
        self.add_item(_CategoryNavButton(category_key=self.category_key, action="refresh", row=nav_row))
        self.add_item(_CloseNavigationButton(row=nav_row))


class RecentFeaturesView(_OwnedView):
    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id)
        features = recent_features()
        for index, feature in enumerate(features):
            self.add_item(_FeatureButton(feature, row=index // 5))
        row = max(1, (len(features) + 4) // 5)
        if row > 4:
            raise RuntimeError("Recent features exceed mobile Discord component limit")
        self.add_item(_HomeButton(row=row))
        self.add_item(_CloseNavigationButton(row=row))


class FeatureDirectoryView(_OwnedView):
    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id)
        self.add_item(_section_open_button(row=0, back="directory"))
        self.add_item(_FindFeatureButton(row=1))
        self.add_item(_HelpNavigationButton(row=1))
        self.add_item(_HomeButton(row=1))
        self.add_item(_CloseNavigationButton(row=1))


class FeatureSearchEmptyView(_OwnedView):
    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id)
        self.add_item(_FindFeatureButton(row=0))
        self.add_item(_AllFeaturesButton(row=0))
        self.add_item(_HomeButton(row=0))
        self.add_item(_CloseNavigationButton(row=0))


def _help_topic_picker_view(
    interaction: discord.Interaction, *, back: str, topic_key: str = "",
) -> _NavigationPickerView:
    async def picked(pick_interaction: discord.Interaction, value: str) -> None:
        await _replace_panel(
            pick_interaction,
            embed=_help_topic_embed(value),
            view=HelpTopicView(int(pick_interaction.user.id), value),
        )

    async def home(home_interaction: discord.Interaction) -> None:
        if back == "topic" and topic_key:
            return await _replace_panel(
                home_interaction,
                embed=_help_topic_embed(topic_key),
                view=HelpTopicView(int(home_interaction.user.id), topic_key),
            )
        await _show_help_home(home_interaction)

    return _NavigationPickerView(
        int(interaction.user.id),
        choices=[
            DankChoice(label=label, value=key, description=summary[:100])
            for key, label, summary, _features in _HELP_TOPICS
        ],
        on_pick=picked,
        custom_id="dank:help:topics:v2",
        placeholder="Choose what you want to learn",
        title="Help Topics",
        on_home=home,
        home_label="Back",
    )


def _help_topic_open_button(*, back: str, topic_key: str = "") -> _NavigationPickerOpenButton:
    return _NavigationPickerOpenButton(
        label="Choose a Topic", emoji="❓",
        custom_id="dank:help:topics:open:v1", row=0,
        heading="❓ Choose a Topic",
        description="Pick a topic, then choose **How to use** for a feature.",
        build=lambda interaction: _help_topic_picker_view(
            interaction, back=back, topic_key=topic_key),
    )


class _HelpGuideButton(discord.ui.Button):
    def __init__(self, feature: NavigationFeature, topic_key: str, *, row: int = 1) -> None:
        super().__init__(
            label=f"How to use {feature.label}"[:80],
            emoji=feature.emoji,
            style=discord.ButtonStyle.primary,
            custom_id=f"dank:help:guide:{feature.key}:v3",
            row=row,
        )
        self.feature_key = feature.key
        self.topic_key = topic_key

    async def callback(self, interaction: discord.Interaction) -> None:
        await _show_help_guide(interaction, self.feature_key, topic_key=self.topic_key)


class _HelpOpenFeatureButton(discord.ui.Button):
    def __init__(self, feature_key: str) -> None:
        super().__init__(
            label="Open Feature",
            emoji="▶️",
            style=discord.ButtonStyle.primary,
            custom_id=f"dank:help:open:{feature_key}:v3",
            row=0,
        )
        self.feature_key = feature_key

    async def callback(self, interaction: discord.Interaction) -> None:
        # Authoritative feature owners still perform their own permission checks.
        await _route_feature(interaction, self.feature_key)


class _HelpBackButton(discord.ui.Button):
    def __init__(self, topic_key: str = "", category_key: str = "") -> None:
        super().__init__(
            label="Back to Guides",
            emoji="⬅️",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:help:back-guide:v3",
            row=0,
        )
        self.topic_key = topic_key
        self.category_key = category_key

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.topic_key:
            return await _replace_panel(
                interaction,
                embed=_help_topic_embed(self.topic_key),
                view=HelpTopicView(int(interaction.user.id), self.topic_key),
            )
        if self.category_key:
            return await _show_help_category(interaction, self.category_key)
        await _show_help_home(interaction)


class _HelpOverviewButton(discord.ui.Button):
    def __init__(self, *, row: int = 2) -> None:
        super().__init__(
            label="Help Topics",
            emoji="❓",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:help:overview:v2",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _show_help_home(interaction)


class _FindHelpButton(discord.ui.Button):
    def __init__(self, *, row: int = 1) -> None:
        super().__init__(
            label="Find Help",
            emoji="🔎",
            style=discord.ButtonStyle.primary,
            custom_id="dank:help:find:v3",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(HelpSearchModal(int(interaction.user.id)))


class _BrowseHelpButton(discord.ui.Button):
    def __init__(self, *, row: int = 1) -> None:
        super().__init__(
            label="Browse Guides",
            emoji="📖",
            style=discord.ButtonStyle.secondary,
            custom_id="dank:help:browse:v3",
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _show_help_category(interaction, CATEGORIES[0].key)


def _help_category_picker_view(
    interaction: discord.Interaction, category_key: str,
) -> _NavigationPickerView:
    async def picked(pick_interaction: discord.Interaction, value: str) -> None:
        await _show_help_category(pick_interaction, value)

    async def home(home_interaction: discord.Interaction) -> None:
        await _show_help_category(home_interaction, category_key)

    return _NavigationPickerView(
        int(interaction.user.id),
        choices=[
            DankChoice(
                label=cat.label[:100], value=cat.key, emoji=cat.emoji,
                description=cat.description[:100],
            )
            for cat in CATEGORIES
        ],
        on_pick=picked,
        custom_id="dank:help:category:v3",
        placeholder="Choose a section",
        title="Browse Guides",
        on_home=home,
        home_label="Back",
    )


def _help_feature_picker_view(
    interaction: discord.Interaction, category_key: str,
) -> _NavigationPickerView:
    async def picked(pick_interaction: discord.Interaction, value: str) -> None:
        await _show_help_guide(pick_interaction, value, category_key=category_key)

    async def home(home_interaction: discord.Interaction) -> None:
        await _show_help_category(home_interaction, category_key)

    return _NavigationPickerView(
        int(interaction.user.id),
        choices=[
            DankChoice(
                label=feature.label[:100], value=feature.key, emoji=feature.emoji,
                description=HELP_GUIDES[feature.key].purpose[:100],
            )
            for feature in features_for_category(category_key)
        ],
        on_pick=picked,
        custom_id="dank:help:feature-select:v3",
        placeholder="Read how to use a feature",
        title="How-to Guides",
        on_home=home,
        home_label="Back",
    )


class HelpSearchModal(discord.ui.Modal, title="Find a How-to Guide"):
    query = discord.ui.TextInput(
        label="What do you want to learn?",
        placeholder="How do I set up verification reminders?",
        required=True, min_length=2, max_length=100,
    )

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = owner_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if int(interaction.user.id) != self.owner_id:
            return await _private(interaction, "❌ Open your own Help to search.")
        results = _search_help_guides(str(self.query.value))
        if len(results) == 1:
            return await _show_help_guide(interaction, results[0].key)
        await _replace_panel(
            interaction,
            embed=_help_search_embed(str(self.query.value), results),
            view=HelpSearchResultsView(self.owner_id, results, query=str(self.query.value)),
        )


def _help_search_picker_view(
    interaction: discord.Interaction, matches: list[NavigationFeature], query: str,
) -> _NavigationPickerView:
    async def picked(pick_interaction: discord.Interaction, value: str) -> None:
        await _show_help_guide(pick_interaction, value)

    async def home(home_interaction: discord.Interaction) -> None:
        await _replace_panel(
            home_interaction,
            embed=_help_search_embed(query, matches),
            view=HelpSearchResultsView(
                int(home_interaction.user.id), matches, query=query),
        )

    return _NavigationPickerView(
        int(interaction.user.id),
        choices=[
            DankChoice(
                label=feature.label[:100], value=feature.key,
                emoji=feature.emoji,
                description=HELP_GUIDES[feature.key].purpose[:100],
            )
            for feature in matches
        ],
        on_pick=picked,
        custom_id="dank:help:search-results:v3",
        placeholder="Select a how-to guide",
        title="Find a How-to Guide",
        on_home=home,
        home_label="Back",
    )


class HelpSearchResultsView(_OwnedView):
    def __init__(
        self, owner_id: int, matches: list[NavigationFeature], *, query: str = "",
    ) -> None:
        super().__init__(owner_id)
        self.matches = list(matches)
        self.query = str(query)
        if matches:
            self.add_item(_NavigationPickerOpenButton(
                label="Choose a Guide", emoji="🔎",
                custom_id="dank:help:search-results:open:v1", row=0,
                heading="🔎 Choose a Guide",
                description="Pick the guide that matches what you want to learn.",
                build=lambda interaction: _help_search_picker_view(
                    interaction, self.matches, self.query),
            ))
        self.add_item(_FindHelpButton(row=1))
        self.add_item(_BrowseHelpButton(row=1))
        self.add_item(_HelpOverviewButton())
        self.add_item(_HomeButton(row=2))
        self.add_item(_CloseNavigationButton(row=2))


class CompactHelpView(_OwnedView):
    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id)
        self.add_item(_help_topic_open_button(back="help_home"))
        self.add_item(_FindHelpButton(row=1))
        self.add_item(_BrowseHelpButton(row=1))
        self.add_item(_HomeButton(row=1))
        self.add_item(_CloseNavigationButton(row=1))


class HelpTopicView(_OwnedView):
    def __init__(self, owner_id: int, topic_key: str) -> None:
        super().__init__(owner_id)
        self.topic_key = topic_key
        self.add_item(_help_topic_open_button(back="topic", topic_key=topic_key))
        _, _, _, feature_keys = _help_topic(topic_key)
        # Category topics can hold more than one row of guides (Menu
        # Phase 4): guides flow across rows of five and the navigation
        # row follows them, instead of every guide sharing row 1.
        for index, key in enumerate(feature_keys):
            feature = feature_by_key(key)
            if feature is None:
                raise RuntimeError(f"Help destination {key!r} has no canonical feature")
            self.add_item(_HelpGuideButton(feature, topic_key, row=1 + index // 5))
        nav_row = 1 + (len(feature_keys) + 4) // 5
        self.add_item(_FindHelpButton(row=nav_row))
        self.add_item(_BrowseHelpButton(row=nav_row))
        self.add_item(_HelpOverviewButton(row=nav_row))
        self.add_item(_HomeButton(row=nav_row))
        self.add_item(_CloseNavigationButton(row=nav_row))


class HelpCategoryView(_OwnedView):
    def __init__(self, owner_id: int, category_key: str) -> None:
        super().__init__(owner_id)
        self.add_item(_NavigationPickerOpenButton(
            label="Choose a Section", emoji="📖",
            custom_id="dank:help:category:open:v1", row=0,
            heading="📖 Choose a Section",
            description="Pick a section to browse its how-to guides.",
            build=lambda interaction: _help_category_picker_view(
                interaction, category_key),
        ))
        self.add_item(_NavigationPickerOpenButton(
            label="Read a Guide", emoji="📖",
            custom_id="dank:help:feature-select:open:v1", row=1,
            heading="📖 Read a How-to Guide",
            description="Pick a feature to read its full instructions.",
            build=lambda interaction: _help_feature_picker_view(
                interaction, category_key),
        ))
        self.add_item(_FindHelpButton(row=2))
        self.add_item(_HelpOverviewButton())
        self.add_item(_HomeButton(row=2))
        self.add_item(_CloseNavigationButton(row=2))


class HelpGuideView(_OwnedView):
    def __init__(
        self, owner_id: int, feature_key: str, *,
        topic_key: str = "", category_key: str = "",
    ) -> None:
        super().__init__(owner_id)
        self.add_item(_HelpOpenFeatureButton(feature_key))
        self.add_item(_HelpBackButton(topic_key, category_key))
        self.add_item(_FindHelpButton(row=1))
        self.add_item(_BrowseHelpButton(row=1))
        self.add_item(_HelpOverviewButton())
        self.add_item(_HomeButton(row=2))
        self.add_item(_CloseNavigationButton(row=2))


async def _show_help_home(interaction: discord.Interaction) -> None:
    await _replace_panel(
        interaction,
        embed=_help_embed(),
        view=CompactHelpView(int(interaction.user.id)),
    )


async def _show_help_category(interaction: discord.Interaction, category_key: str) -> None:
    await _replace_panel(
        interaction,
        embed=_help_category_embed(category_key),
        view=HelpCategoryView(int(interaction.user.id), category_key),
    )


async def _show_help_guide(
    interaction: discord.Interaction, feature_key: str, *,
    topic_key: str = "", category_key: str = "",
) -> None:
    await _replace_panel(
        interaction,
        embed=_help_guide_embed(feature_key),
        view=HelpGuideView(
            int(interaction.user.id), feature_key,
            topic_key=topic_key, category_key=category_key,
        ),
    )


class CardAssetView(_OwnedView):
    @discord.ui.button(label="Welcome Studio", emoji="👋", style=discord.ButtonStyle.primary, custom_id="dank:assets:studio:v1", row=0)
    async def studio(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from stoney_verify.welcome_setup_ui import open_welcome_setup
        await open_welcome_setup(interaction)

    @discord.ui.button(label="Clear Font", emoji="🧹", style=discord.ButtonStyle.danger, custom_id="dank:assets:clear_font:v1", row=0)
    async def clear_font(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        from .public_welcome_card_studio import welcome_card_font_clear
        await welcome_card_font_clear(interaction)

    @discord.ui.button(label="Control Center", emoji="🏠", style=discord.ButtonStyle.secondary, custom_id="dank:assets:home:v1", row=1)
    async def home(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        _ = button
        await _open_home(interaction)


async def replace_with_compact_dank_home(
    interaction: discord.Interaction,
    *,
    content: str = "",
) -> None:
    """Atomically replace a component message with a fresh canonical home view."""
    await interaction.response.edit_message(
        content=content or None,
        embed=_home_embed(),
        view=CompactDankHomeView(int(interaction.user.id)),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def open_compact_dank_home(
    interaction: discord.Interaction,
    *,
    content: str = "",
) -> None:
    was_done = interaction.response.is_done()
    embed, view = await _home_payload(interaction)
    if not was_done and interaction.response.is_done():
        # _home_payload acknowledged while loading staff status.
        await interaction.edit_original_response(
            content=content or None,
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    await _private(interaction, content=content, embed=embed, view=view)


@app_commands.describe(
    asset="What card asset are you uploading?",
    file="Attach the image, font or sound file.",
    extra_file="Optional second soundboard clip (only for Soundboard Clip).",
    third_file="Optional third soundboard clip (only for Soundboard Clip).",
    trim_start="Start each sound clip this many seconds into its recording (0–300).",
)
@app_commands.choices(asset=_UPLOAD_CHOICES)
async def consolidated_asset_upload(
    interaction: discord.Interaction,
    asset: app_commands.Choice[str],
    file: discord.Attachment,
    extra_file: Optional[discord.Attachment] = None,
    third_file: Optional[discord.Attachment] = None,
    trim_start: app_commands.Range[int, 0, 300] = 0,
) -> None:
    value = str(getattr(asset, "value", asset) or "").strip().lower()
    if value == "soundboard_clip":
        from .public_soundboard_studio import stage_soundboard_upload
        return await stage_soundboard_upload(
            interaction, [file, extra_file, third_file], trim_start=trim_start
        )
    if extra_file is not None or third_file is not None or trim_start != 0:
        return await _private(
            interaction, "❌ Extra files and trim start are only for Soundboard Clip."
        )
    if value == "join_background":
        from .public_welcome_group import welcome_card_upload
        return await welcome_card_upload(interaction, background=file)
    if value == "exit_background":
        from .public_exit_card_studio import exit_card_upload
        return await exit_card_upload(interaction, background=file)
    if value == "custom_font":
        from .public_welcome_card_studio import welcome_card_font_upload
        return await welcome_card_font_upload(interaction, font_file=file)
    await _private(interaction, "❌ That upload type is unavailable.")


def _remove_tree_command(tree: Any, name: str) -> None:
    try:
        tree.remove_command(name, guild=None)
    except Exception:
        try:
            commands = getattr(tree, "_global_commands", None)
            if isinstance(commands, dict):
                commands.pop(name, None)
        except Exception:
            pass


def _standalone(name: str, description: str, callback: Any) -> app_commands.Command:
    resolved = getattr(callback, "callback", callback)
    if not callable(resolved):
        raise TypeError(f"{name} callback is not callable")
    return app_commands.Command(name=name, description=description, callback=resolved)


# A small set of discoverable direct commands, each delegating to its existing
# Home feature owner. Keep this short enough for Discord's 25 subcommand limit,
# with extra payload headroom for future command schema changes.
# The fourth element is an optional section inside the feature: Menu Phase 3
# folded Logs, Server Stats and Diagnostics into the single "status" Ops
# destination, and their shortcuts land on their own section, not the Ops home.
DANK_SHORTCUTS: tuple[tuple[str, str, str, str | None], ...] = (
    ("alerts", "Open creator and stream alerts.", "social_alerts", None),
    ("analytics", "Open server analytics: history, busiest times, dead channels.", "analytics", None),
    ("community", "Open the community hub, LFG and activities.", "community_hub", None),
    ("design", "Open channel naming and server design settings.", "server_design", None),
    ("levels", "Open member levels, XP and the leaderboard.", "levels", None),
    ("economy", "Open the economy and store: balance, daily bonus, pay, and store items.", "economy", None),
    ("diagnostics", "Check setup, startup and operational health.", "status", "diagnostics"),
    ("help", "See the Dank Shield feature guide and navigation.", "help", None),
    ("logs", "Configure logging destinations and activity tracking.", "status", "logs"),
    ("pings", "Manage community and notification ping roles.", "community_pings_manager", None),
    ("profile", "Open your member profile and privacy settings.", "my_member_setup", None),
    ("protection", "Open AntiNuke, Spam Guard, invites and Automod.", "protection", None),
    ("seasonal-names", "Decorate everyone's server name for the season (staff).", "seasonal_names", None),
    ("share", "Open Share Router and inline media settings.", "share_router", None),
    ("stats", "Manage live server stats and accurate counters.", "status", "stats"),
    ("status", "View the bot's service and runtime status.", "status", "status"),
    ("voice-safety", "Configure disclosed AI voice safety and alerts.", "voice_safety", None),
    ("welcome", "Manage welcome, join and exit messages and cards.", "welcome", None),
)


def _shortcut_callback(feature_key: str, section: str | None = None) -> Any:
    """Use the existing owner; do not create alternative command/business logic."""

    async def open_shortcut(interaction: discord.Interaction) -> None:
        if section is not None:
            # Ops sections: land on the exact panel the old destination
            # opened, through the one surviving Ops destination.
            if section == "stats" and not interaction.response.is_done():
                # Canonical stats editor switches to edit_original_response
                # once deferred, instead of edit_message (invalid for slash
                # commands).
                await interaction.response.defer(ephemeral=True, thinking=True)
            from .public_ops_center import open_ops_center
            return await open_ops_center(interaction, section=section)
        # These UI owners use component edit-message when reached through Home.
        # Fresh slash interactions must receive a new private response instead.
        if feature_key == "community_hub":
            from .public_community_hub import open_community_hub
            return await open_community_hub(interaction, replace_message=False)
        if feature_key == "share_router":
            from .public_share_router import open_share_router
            return await open_share_router(interaction, replace_message=False)
        if feature_key == "community_pings_manager":
            # Staff land on the ping-role manager; everyone else lands on
            # their own ping picker. The shortcut is member-discoverable, so
            # it must not route members into a staff-only surface.
            from .public_owner_authority import interaction_has_manage_guild_authority
            if interaction_has_manage_guild_authority(interaction):
                from .public_toke import open_community_ping_setup
                return await open_community_ping_setup(interaction, replace_message=False)
            from .public_toke import open_member_community_pings
            return await open_member_community_pings(interaction, replace_message=False)
        if feature_key == "my_member_setup":
            # /dank profile: the registered owner is the merged member
            # home (Menu Phase 4), but the shortcut has always landed on
            # the profile entry itself — keep that landing exactly.
            from .public_command_hub import open_profile_entry
            return await open_profile_entry(interaction)
        await _route_feature(interaction, feature_key)

    return open_shortcut


def _compact_dank_children(tree: Any) -> int:
    setup_command = dank_group.get_command("setup")
    if not isinstance(setup_command, app_commands.Command):
        raise RuntimeError("canonical /dank setup is unavailable before public compaction")

    for item in list(getattr(dank_group, "commands", []) or []):
        try:
            dank_group.remove_command(str(getattr(item, "name", "")))
        except Exception:
            pass

    dank_group.add_command(_standalone("home", "Open the complete Dank Shield control center.", open_compact_dank_home))
    # Re-add the exact canonical setup command object. This preserves its existing
    # permission checks, callback, and single-owner setup implementation.
    dank_group.add_command(setup_command)
    upload = app_commands.Command(
        name="upload",
        description="Upload card artwork, fonts or native Soundboard clips.",
        callback=consolidated_asset_upload,
    )
    dank_group.add_command(upload)

    for name, description, feature_key, section in DANK_SHORTCUTS:
        if feature_key not in _FEATURE_ROUTE_KEYS:
            raise RuntimeError(f"shortcut {name} has no canonical registered feature owner")
        dank_group.add_command(_standalone(name, description, _shortcut_callback(feature_key, section)))

    from .public_cheers_owner import cheers_group
    dank_group.add_command(cheers_group)
    # Early birthday registration is removed by compaction: restore its
    # canonical group before the final Discord command sync.
    from .public_birthdays import birthday_group
    dank_group.add_command(birthday_group)

    from .public_command_hub import DANK_PAYLOAD_SAFETY_LIMIT, dank_payload_size
    size = dank_payload_size(tree)
    if size > DANK_PAYLOAD_SAFETY_LIMIT:
        raise RuntimeError(
            f"compact v2 /dank payload={size} exceeds safety limit={DANK_PAYLOAD_SAFETY_LIMIT}"
        )
    return size


def install_compact_public_surface_v2(bot: Any, tree: Any) -> dict[str, Any]:
    global _INSTALLED
    from .public_community_tools import ensure_community_tools_runtime
    ensure_community_tools_runtime(bot)
    from ..embed_studio_sticky import ensure_studio_sticky_runtime
    ensure_studio_sticky_runtime(bot)
    from ..community_hub_runtime import ensure_community_hub_runtime
    ensure_community_hub_runtime(bot)
    from ..dead_server_clapbacks import ensure_dead_server_clapback_runtime
    ensure_dead_server_clapback_runtime(bot)
    from ..services.naming_identity import install_naming_identity_runtime
    install_naming_identity_runtime(bot)
    from ..member_recovery_runtime import install_member_recovery_runtime
    install_member_recovery_runtime(bot)

    if _INSTALLED:
        roots = sorted(str(getattr(item, "name", "")) for item in tree.get_commands(guild=None))
        return {"installed": True, "roots": roots}

    from .public_live_captions import open_server_live_captions_command
    from .public_mod_command_center import open_mod_command_center
    from .public_role_center import open_role_command
    from .public_ticket_command_center import (
        open_current_ticket_center,
        open_ticket_operations_center,
    )
    from .public_toke import open_toke_command
    from stoney_verify.toke_live_ui import register_toke_runtime
    register_toke_runtime(bot)
    from stoney_verify.seasonal_nicknames import register_seasonal_nicknames_runtime
    register_seasonal_nicknames_runtime(bot)
    from .public_verify_command_center import open_verify_command_center

    replacements = (
        ("captions", "Open Live Captions for ordinary server voice channels.", open_server_live_captions_command),
        ("mod", "Open the complete moderation and member action center.", open_mod_command_center),
        ("role", "Open Roles & Profiles or jump to a member or role.", open_role_command),
        ("ticket", "Open controls for the current or selected ticket.", open_current_ticket_center),
        ("tickets", "Open ticket queues, lookup, setup, routing, and category tools.", open_ticket_operations_center),
        ("toke", "Open seshes and personal 4:20 reminders.", open_toke_command),
        ("verify", "Open the complete verification status and repair center.", open_verify_command_center),
    )
    for name, description, callback in replacements:
        _remove_tree_command(tree, name)
        tree.add_command(_standalone(name, description, callback))

    # Retire legacy Cinema commands on the next Discord tree sync.
    _remove_tree_command(tree, "cinema")
    _remove_tree_command(tree, "movie")

    for retired_root in ("ticket-intake", "ticket-category", "ticket-panel"):
        _remove_tree_command(tree, retired_root)

    size = _compact_dank_children(tree)
    roots = sorted(str(getattr(item, "name", "")) for item in tree.get_commands(guild=None))
    expected_roots = {"captions", "dank", "mod", "role", "ticket", "tickets", "toke", "verify"}
    command_roots = {name for name in roots if name != "View Dank Profile"}
    if command_roots != expected_roots:
        raise RuntimeError(
            f"compact v2 final roots mismatch expected={sorted(expected_roots)} actual={sorted(command_roots)}"
        )

    dank_children = sorted(str(getattr(item, "name", "")) for item in dank_group.commands)
    expected_children = sorted(["home", "setup", "upload", "cheers", "birthdays"] + [name for name, _, _, _ in DANK_SHORTCUTS])
    if dank_children != expected_children:
        raise RuntimeError(f"compact v2 /dank children mismatch: {dank_children}")

    _INSTALLED = True
    result = {
        "installed": True,
        "roots": roots,
        "dank_children": dank_children,
        "dank_payload": size,
    }
    print(
        "✅ public_command_surface_v2 compact UI installed "
        f"roots={roots} dank_children={dank_children} payload={size}"
    )
    return result


__all__ = [
    "CardAssetView",
    "CompactDankHomeView",
    "DankCheckView",
    "FeatureCategoryView",
    "FeatureDirectoryView",
    "FeatureSearchModal",
    "consolidated_asset_upload",
    "install_compact_public_surface_v2",
    "open_compact_dank_home",
]
