from __future__ import annotations

"""Canonical navigation metadata for the public Dank Shield UI.

The registry owns discoverability, category placement, labels, and search aliases.
Feature modules continue to own authorization, persistence, and business logic.
"""

from dataclasses import dataclass
import re
from typing import Iterable


@dataclass(frozen=True)
class NavigationCategory:
    key: str
    label: str
    emoji: str
    description: str


@dataclass(frozen=True)
class NavigationFeature:
    key: str
    label: str
    emoji: str
    category: str
    description: str
    aliases: tuple[str, ...] = ()
    manager_only: bool = False


CATEGORIES: tuple[NavigationCategory, ...] = (
    NavigationCategory(
        "setup",
        "Setup & Server Settings",
        "⚙️",
        "Start or change server settings, including channels, roles, and who can use them.",
    ),
    NavigationCategory(
        "access",
        "Onboarding & Access",
        "🚪",
        "Help new members join: rules, verification, welcome messages, and access.",
    ),
    NavigationCategory(
        "actions",
        "Actions & Notifications",
        "📋",
        "See your to-dos, send optional reminders, and manage server notifications.",
    ),
    NavigationCategory(
        "safety",
        "Safety & Moderation",
        "🛡️",
        "Stop spam, block unwanted invites, moderate members, and set up AI Voice Safety.",
    ),
    NavigationCategory(
        "people",
        "Members, Roles & Profiles",
        "👥",
        "Manage member roles, profile options, and member information.",
    ),
    NavigationCategory(
        "community",
        "Community & Engagement",
        "🌿",
        "Share Router downloads, /toke sessions, event pings, and games.",
    ),
    NavigationCategory(
        "tickets",
        "Tickets & Support",
        "🎫",
        "Help members with support tickets, forms, and ticket settings.",
    ),
    NavigationCategory(
        "design",
        "Design & Branding",
        "🎨",
        "Make announcement embeds, style server names, and manage welcome artwork.",
    ),
    NavigationCategory(
        "voice",
        "Voice & Accessibility",
        "🔊",
        "Live Captions and optional AI Voice Safety for voice chats.",
    ),
    NavigationCategory(
        "ops",
        "Logs, Stats & Diagnostics",
        "📊",
        "View server activity, member counts, ticket counts, and bot health.",
    ),
    NavigationCategory(
        "my",
        "My Dank Shield",
        "👤",
        "Your profile, optional roles, reminder choices, and Member Setup progress.",
    ),
    NavigationCategory(
        "utilities",
        "Utilities & Help",
        "🧰",
        "Find tools and learn how to use Dank Shield.",
    ),
)


FEATURES: tuple[NavigationFeature, ...] = (
    NavigationFeature(
        "setup_center",
        "Setup & Settings",
        "⚙️",
        "setup",
        "Choose server channels, roles, and settings in one place.",
        ("setup", "configure server", "server settings", "fix access", "permissions", "roles channels"),
        True,
    ),
    NavigationFeature(
        "dank_shield_pro",
        "Dank Shield Pro",
        "⭐",
        "setup",
        "See this server's plan, subscribe to Pro, and choose which servers your Pro covers.",
        ("pro", "premium", "membership", "subscribe", "subscription", "plan", "upgrade"),
        True,
    ),
    NavigationFeature(
        "server_backups",
        "Server Backups",
        "🗂️",
        "setup",
        "Back up the server's categories, channels, roles and permissions, and restore them from a reviewed plan.",
        ("backup", "backups", "restore", "server backup", "structure backup", "recover server", "rebuild server"),
        True,
    ),
    NavigationFeature(
        "verification",
        "Verification",
        "✅",
        "access",
        "Set the rules and steps members complete to join your server.",
        ("verify", "unverified", "verified", "verification setup", "role mapping", "verify panel"),
        True,
    ),
    NavigationFeature(
        "action_reminder_center",
        "Reminders",
        "📋",
        "actions",
        "Everything about reminders in one place: what needs attention, reminder rules and times, the other notification systems, verification reminders, and your own reminder choices. Messages send only when enabled.",
        ("my actions", "action inbox", "reminder center", "action center", "action & reminder center", "actions and notifications", "actions & notifications", "tasks", "pending actions", "required actions", "to do",
         "existing reminders", "notification owners", "notification systems", "notification directory", "reminder systems", "other notification settings",
         "action builder", "reminder builder", "action rules", "draft actions", "preview reminder rules", "who gets reminders",
         "safety schedule", "delivery readiness", "quiet hours reminder", "reminder timing", "reminder times", "automatic setup messages",
         "my reminder preferences", "setup dm opt in", "stop setup dms", "reminder opt out", "my notification preferences",
         "verify reminders", "unverified reminders", "verification notices", "verification database", "check database", "reminder database status", "reminder database problems", "manual reminder history", "pending members", "check scheduled due", "send due now", "send reminder now", "unverified role", "remind all unverified", "verification dm reminders", "custom verification roles", "verification reminder settings", "reminder schedule", "reminder delivery", "verification reminder channel", "preview verification reminders", "automatic verification reminders", "after 3 reminders", "three reminders", "unverified enforcement", "auto kick unverified", "auto ban unverified", "verification grace period", "reminder kick ban"),
    ),
    NavigationFeature(
        "welcome",
        "Welcome, Join & Exit",
        "👋",
        "access",
        "Configure welcome and goodbye cards, static start-here messages, and join/leave operational logs.",
        ("welcome", "join", "leave", "exit", "welcome card", "exit card", "join card",
         "member welcome activity", "join leave logs", "operational log", "static welcome",
         "card assets", "welcome card assets", "background", "join background", "exit background", "font", "custom font"),
        True,
    ),
    NavigationFeature(
        "member_setup_manager",
        "Member Setup Manager",
        "🧭",
        "access",
        "Configure Member Setup, eligibility prerequisites, access role, revisions, and Strict Gate.",
        (
            "member setup manager",
            "access gate",
            "strict gate",
            "member access",
            "eligibility prerequisite",
            "protected categories",
            "setup revision",
        ),
        True,
    ),
    NavigationFeature(
        "protection",
        "Protection",
        "🛡️",
        "safety",
        "Manage Spam Guard, Invite Shield, AntiNuke, filters, and AI Voice Safety.",
        ("spam guard", "spamguard", "invite shield", "antinuke", "anti nuke", "automod", "link shield", "filters", "voice safety protection"),
        True,
    ),
    NavigationFeature(
        "members_moderation",
        "Members & Moderation",
        "👮",
        "safety",
        "One moderation centre: pick a member to act on them, find missing picker entries by Discord user ID, open the Member Command Center for activity and inactive-member cleanup, and use Cleanup Tools for channels and messages (never members).",
        ("members", "moderation", "mod", "ban", "timeout", "cleanup", "purge", "member activity", "member connections", "connection intelligence", "recent ban connections", "alt accounts", "ban evasion", "investigate banned user", "find member by id", "member id lookup", "missing from picker", "live member lookup", "unverified enforcement", "kick after reminders"),
        True,
    ),
    NavigationFeature(
        "roles_profiles",
        "Roles & Profiles",
        "🎭",
        "people",
        "Create and manage server roles and member profiles.",
        ("roles", "role editor", "create role", "role health", "profiles", "server role editor"),
        True,
    ),
    NavigationFeature(
        "profile_builder",
        "Profile Builder",
        "🌿",
        "people",
        "Choose the profile options and badges members can use.",
        ("profile builder", "profile panel", "profile roles", "cosmetic roles", "pronouns", "interests"),
        True,
    ),
    NavigationFeature(
        "birthdays",
        "Birthday Celebrations",
        "🎂",
        "people",
        "Set your birthday privately, manage celebration preferences, and see upcoming birthdays.",
        ("birthday", "birthdays", "birthday setup", "birthday role", "birthday announcements", "upcoming birthdays", "private birth year"),
    ),
    NavigationFeature(
        "community_pings_manager",
        "Community & Pings Manager",
        "🌿",
        "community",
        "Choose optional server roles that members can join for events and notifications.",
        ("community pings", "ping roles", "notification roles", "stoner", "sesh pings", "toke setup"),
        True,
    ),
    NavigationFeature(
        "community_tools",
        "Community Tools",
        "🧰",
        "community",
        "Create a quick native poll, set a quiet-server notice, check permissions, and use handy server tools.",
        (
            "poll",
            "server tools",
            "permission check",
            "weather",
            "wikipedia",
            "wikihow",
            "urban dictionary",
            "dice",
            "coin flip",
        ),
    ),
    NavigationFeature(
        "dead_server_clapbacks",
        "Dead Server Clapbacks",
        "💀",
        "community",
        "Turn on short tagged comebacks when members call the server or chat dead, and choose the ping role members should use first.",
        ("dead server", "dead chat", "server is dead", "chat is dead", "clapbacks", "comebacks", "dead server replies"),
        True,
    ),
    NavigationFeature(
        "share_router",
        "Share Router",
        "🔗",
        "community",
        "Set up sharing, choose request and results channels, and manage forwarding without deleting ordinary posts. Download request channels, results channels and viewing-link settings live here too. Single-Door Mode setup lives here too: one share channel with a Share a Link / Download to DM panel instead of separate share channels.",
        ("share", "share route", "share router", "memes", "share sheet", "proxy channel", "facebook videos", "inline media",
         "single door", "single-door", "share hub", "one share channel", "download to dm", "share panel", "share a link",
         "set up sharing", "where videos go", "video delivery", "manage forwarding", "check my setup", "advanced share tools",
         "choose video channel", "share router channel picker", "requests and results here", "same channel video",
         "downloads", "download channel", "download settings", "watch link", "download link", "facebook download", "video hosting", "download expiry", "share router download", "share router downloads",
         "video download settings", "video request channel", "video results channel", "video destination channel",
         "same request and results channel", "private video channel"),
        True,
    ),
    NavigationFeature(
        "toke_settings",
        "Toke Sesh Settings",
        "🍃",
        "community",
        "Configure meetup cards, live voice presence, session limits, and timing.",
        ("toke", "toke settings", "toke session", "sesh", "sesh card", "cheers", "who's coming", "meetup", "live attendance",
         "start sesh", "my 4:20 reminders", "4:20 reminders"),
        True,
    ),
    NavigationFeature(
        "somewhere_420",
        "It's 4:20 Somewhere",
        "🌎",
        "community",
        "Explore live 4:20 world clocks, share a safe celebration, or start a /toke sesh.",
        ("420", "4:20", "four twenty", "somewhere", "world clock", "worldwide 420", "420 time",
         "reminder time", "minutes before 4:20", "early reminder"),
    ),
    NavigationFeature(
        "community_hub",
        "Community Hub",
        "🎮",
        "community",
        "Help people find friends, games, and other players.",
        ("hub", "lfg", "party", "cross server", "community hub"),
    ),
    NavigationFeature(
        "levels",
        "Levels & XP",
        "⭐",
        "people",
        "Members earn XP for chatting and climb levels. See the leaderboard, rank cards, and level-up role rewards.",
        ("levels", "leveling", "xp", "leaderboard", "rank", "rank card", "level up", "levels and xp"),
    ),
    NavigationFeature(
        "economy",
        "Economy & Store",
        "💰",
        "people",
        "Members earn server currency on the same award that earns XP, claim a daily bonus, pay each other, and buy from the server store.",
        ("economy", "store", "shop", "coins", "currency", "money", "balance", "daily", "pay", "buy"),
    ),
    NavigationFeature(
        "social_alerts",
        "Creator & Stream Alerts",
        "📣",
        "community",
        "Follow creators and get one post when they publish something new or go live on Twitch, YouTube, or a feed.",
        ("alerts", "social alerts", "stream alerts", "creator alerts", "follow creator", "twitch", "youtube", "rss", "go live alerts"),
        True,
    ),
    NavigationFeature(
        "starboard",
        "Starboard",
        "⭐",
        "community",
        "Save the server's best messages in one channel: when a message earns enough star reactions, it is reposted to the starboard.",
        ("starboard", "star", "stars", "star board", "best messages", "top messages", "highlighted messages"),
    ),
    NavigationFeature(
        "giveaways",
        "Giveaways",
        "🎉",
        "community",
        "Run giveaways with one-press entry: post a prize, members press Enter once, and winners are drawn for you when the time runs out.",
        ("giveaways", "giveaway", "prize draw", "raffle", "enter giveaway", "win a prize", "prizes"),
    ),
    NavigationFeature(
        "reaction_roles",
        "Reaction Roles",
        "🎭",
        "people",
        "Bind an emoji on a chosen message to a role: members who add that reaction get the role, and removing the reaction takes it away. Supports one-choice (unique) messages and a lock role a member must already hold.",
        ("reaction roles", "reaction role", "react role", "emoji roles", "self roles", "pick a role", "role menu", "choose role"),
        True,
    ),
    NavigationFeature(
        "tickets",
        "Tickets",
        "🎫",
        "tickets",
        "Open a support ticket for help. Staff also review queues here and choose how people ask for help.",
        ("ticket", "tickets", "support", "ticket panel", "ticket category", "intake", "routing", "forms"),
    ),
    NavigationFeature(
        "ticket_transcripts",
        "Ticket Transcripts",
        "🧾",
        "tickets",
        "When this is on, closing a ticket saves a transcript of it by itself: a readable HTML copy and a plain text copy kept on the bot, plus the files posted in a log channel you pick.",
        ("ticket transcripts", "transcripts", "transcript", "ticket transcript", "ticket log", "transcript log", "save ticket", "closed ticket record", "ticket records", "transcript channel"),
        True,
    ),
    NavigationFeature(
        "embed_studio",
        "Post Builder",
        "📣",
        "design",
        "Build private, preview-first server announcements, gaming promos, movie nights and other community event posts with editable artwork, location and RSVP details.",
        ("embed", "embed builder", "embed studio", "announcement builder", "create announcement", "message designer", "design a message", "embed editor", "custom embed", "json embed", "save embed", "brand themes", "server themes", "branding", "embed color palettes", "media library", "saved images", "image storage", "upload limit", "artwork usage", "smart text", "embed placeholders", "feedback form", "private response inbox", "create form", "questionnaire", "staff review", "private feedback forms", "team review", "scheduled posts", "recurring campaigns", "repeat announcement", "daily announcement", "weekly announcement", "live text", "hourly updates", "dynamic embeds", "auto refresh", "post builder", "sticky post", "make sticky", "sticky message", "keep post visible", "keep post at the bottom", "poll", "sticky poll", "create poll", "vote", "server poll", "movie night", "movie event", "watch party", "trivia night", "karaoke night", "community hangout", "giveaway announcement", "creative contest", "ama event", "game server announcement", "minecraft relaunch", "game night announcement", "event details", "discord events", "event templates", "post templates"),
        True,
    ),
    NavigationFeature(
        "server_design",
        "Server Appearance",
        "🎨",
        "design",
        "Style category/channel names, fix inconsistencies, and review saved appearance exceptions.",
        ("design", "server design", "server appearance", "design studio", "search safe", "search-safe", "channel fonts", "channel names", "category names", "rename channel", "fix names"),
        True,
    ),
    NavigationFeature(
        "seasonal_names",
        "Seasonal Server Names",
        "🎄",
        "design",
        "Decorate everyone's server name for the holiday season, with a member panel to take it off or put it back.",
        ("seasonal names", "holiday names", "christmas names", "festive nicknames", "seasonal nicknames", "nickname decorations"),
        True,
    ),
    NavigationFeature(
        "studio_hub",
        "Studio Hub",
        "🎬",
        "design",
        "Open every studio from one place: Post Builder, Design Studio, Soundboard Studio, Live Captions, and the join and exit card studios.",
        ("studios", "all studios", "studio hub", "card studio", "cards studio"),
    ),
    NavigationFeature(
        "soundboard_studio",
        "Soundboard Studio",
        "🔊",
        "voice",
        "Upload, trim, preview and manage native Discord Soundboard sounds from mobile.",
        ("soundboard", "sound uploader", "upload sounds", "audio clips", "sound effects", "voice soundboard", "soundboard manager", "trim sound", "soundboard upload"),
    ),
    NavigationFeature(
        "live_captions",
        "Live Captions",
        "📝",
        "voice",
        "Show live text captions for voice chat, where enabled.",
        ("captions", "live captions", "voice captions", "transcription", "transcribe"),
    ),
    NavigationFeature(
        "voice_safety",
        "AI Voice Safety",
        "🎙️",
        "voice",
        "Configure voice safety, where monitored chats are listed, and staff alerts.",
        ("voice safety", "voice moderation", "ai voice moderation", "voice patrol", "voicepatrol", "sexual talk in voice", "sexual content", "sexual harassment in voice", "voice harassment", "voice chat protection", "voice protection", "voice monitor", "voice consent", "safety voice", "moderate voice"),
        True,
    ),
    NavigationFeature(
        "temp_voice",
        "Temporary Voice Channels",
        "🔊",
        "voice",
        "Pick one hub voice channel: members who join it get their own temp voice channel, can rename it, set its limit and lock it, and the channel deletes itself when it empties.",
        ("temp voice", "temporary voice", "temporary voice channels", "join to create", "join-to-create", "voice hub", "temp channel", "voice channel creator", "personal voice channel"),
        True,
    ),
    NavigationFeature(
        "vc_callouts",
        "VC Callouts",
        "📣",
        "voice",
        "A rotating pack of ready-made encouragement that gets people into voice chat: post one with Call the Crew, or switch on nudges for a dead voice chat or a member sitting alone in VC.",
        ("vc callouts", "voice callouts", "call the crew", "callout", "callouts", "dead vc", "empty voice", "voice encouragement", "start the party", "vc nudge", "voice nudge"),
        True,
    ),
    NavigationFeature(
        "status",
        "Status, Logs & Stats",
        "📡",
        "ops",
        "See whether Dank Shield is online, run read-only diagnostics, choose where join, leave, and moderation logs appear, and set up member and ticket counters.",
        ("status", "bot status", "online", "uptime", "server health overview", "home status",
         "logs", "modlog", "activity", "member logs", "audit log",
         "stats", "server stats", "counters", "member count", "ticket count",
         "diagnostics", "health", "errors", "troubleshoot", "startup"),
    ),
    NavigationFeature(
        "analytics",
        "Server Analytics",
        "📊",
        "ops",
        "See server history over time: busiest times, top and dead channels, growth, joins and leaves, with a CSV export.",
        ("analytics", "server analytics", "history", "server history", "busiest times", "dead channels", "growth", "activity history", "csv export"),
        True,
    ),
    NavigationFeature(
        "my_member_setup",
        "My Profile, Roles & Pings",
        "🧭",
        "my",
        "Your member home: finish server setup, edit your profile and signature, and choose your community pings, notifications and interest roles.",
        ("my setup", "member setup", "review setup", "account setup", "access setup",
         "my profile", "profile", "signature", "privacy", "platforms", "appearance",
         "my pings", "notifications", "community roles", "ping preferences", "sesh pings"),
    ),
    NavigationFeature(
        "profile_tags",
        "Profile Tags & Cosmetics",
        "🎭",
        "my",
        "Choose optional badges and roles for your profile.",
        ("profile tags", "cosmetics", "pronouns", "identity", "interests"),
    ),
    NavigationFeature(
        "custom_commands",
        "Custom Commands",
        "💬",
        "utilities",
        "Staff save fixed replies members trigger by chatting: post !name for a command, or set an auto-reply that answers when a message contains a saved word or phrase. Replies can use {user}, {server} and {count} and can never ping anyone.",
        ("custom commands", "custom command", "autoresponder", "autoresponders", "auto reply", "auto-reply", "trigger words", "text commands", "chat commands"),
        True,
    ),
    NavigationFeature(
        "automations",
        "Automations",
        "⚙️",
        "utilities",
        "Rules that react when something happens: a message containing a word or phrase, a member joining or leaving, a reaction, a level up, or a schedule — each rule can send a message, give or take a role, give coins, or give XP, with channel/role limits and a cooldown so nothing can spam or loop.",
        ("automations", "automation", "triggers", "trigger", "when this then that", "if this then that", "scheduled messages", "repeating announcements", "welcome actions", "level up actions"),
        True,
    ),
    NavigationFeature(
        "forms",
        "Forms",
        "📋",
        "utilities",
        "Standalone forms members fill in — staff applications, ban appeals, or custom questions — with answers routed to a staff channel or a ticket, and a submissions queue staff decide here.",
        ("forms", "form", "applications", "staff application", "apply for staff", "ban appeal", "appeals", "appeal", "questionnaire", "survey form"),
        True,
    ),
    NavigationFeature(
        "help",
        "Help",
        "❓",
        "utilities",
        "Read step-by-step how-to guides for every feature, search questions, or browse by topic.",
        ("help", "commands", "where is", "how do i", "find feature", "how to use", "how to", "guide", "tutorial", "instructions", "find help", "browse guides", "help topics", "getting started", "where are settings", "help with reminders"),
    ),
)


_CATEGORY_BY_KEY = {item.key: item for item in CATEGORIES}
_FEATURE_BY_KEY = {item.key: item for item in FEATURES}



# Ship notes describe *merged* public improvements, not unmerged pull requests.
# Keep New & Updated entries limited to *already merged* public improvements.
# PR #855 only updates discoverability aliases/grouping here. The new event
# layouts must not be advertised as live until integration and deploy are verified.
# This remains metadata only: every button uses the canonical feature owner.
# Update this list whenever a visible feature changes, and keep its claim true.
@dataclass(frozen=True)
class RecentFeatureUpdate:
    key: str
    headline: str
    detail: str
    merged_date: str


RECENT_UPDATES: tuple[RecentFeatureUpdate, ...] = (
    # 2026-12-31 (backups depth, deepening Slice 7): Server Backups
    # gained scheduled automatic backups (daily/weekly), backup
    # pinning (pinned backups never rotate out), a 500-per-channel
    # message-history cap, and Member Recovery role re-apply on
    # rejoin — all inside the existing server_backups destination
    # (Pin & Automatic section; no destination added, removed or
    # renamed, no new /dank slash child). public_command_surface_v2.py
    # changed only to install the member-recovery runtime in the
    # compact-surface bootstrap. The feature is not in RECENT_UPDATES
    # yet — What's New entries describe merged improvements, and this
    # note is written in the same change that ships the feature, so
    # the entry can be added once the merge is live (server_backups
    # also already has an entry below; destinations are unique).
    RecentFeatureUpdate(
        "protection", "Trusted advertising bots work with Invite Shield",
        "Approve a real bot and its advertising channel without letting ordinary "
        "members bypass invite protection. Staff can also collapse approved ad previews "
        "while keeping the original posts and retention settings.",
        "2026-10-26",
    ),
    RecentFeatureUpdate(
        "community_hub", "Find Players can recruit beyond your Discord server",
        "Host-approved public group listings for opted-in servers, free multi-game "
        "discovery, host-consented Atlas ads and a persistent public LFG panel. "
        "Private group details remain private; hosts can stop sharing anytime.",
        "2026-10-26",
    ),
    RecentFeatureUpdate(
        "verification", "Use This Channel in channel setup",
        "Choose the current channel with one tap in Reminders and other setup menus, "
        "or search for another channel. Existing permission checks still apply.", "2026-10-25",
    ),
    # 2026-12-27 (state-consistency fix): public_command_surface_v2.py
    # changed only inside the Check panel's embed builder — it now notes
    # the opening press through the press tracker before reading the
    # press counters, so Check never reports "0 received" for the press
    # that opened it. No destination was added, removed or renamed, no
    # button or route changed — so no new entry here.
    # 2026-12-28 (setup-completion loop fix): public_command_surface_v2.py
    # changed only in the Check panel's fix-button routing — the setup
    # item's button now opens the guided test (or Finish Setup) it names
    # instead of routing to the Setup home. Guided-test marks also
    # persist across panels now. No destination was added, removed or
    # renamed, and no advertised feature changed — this repairs the
    # already-advertised setup flow, so no new entry here.
    # 2026-12-26 (Slice 3, menu production spec): /dank home is now ONE
    # panel for everyone — Tickets, Verify, Roles, Safety (staff),
    # Members (staff), Setup, Check, Help, All Features, Close — and
    # staff attention items are text on that panel pointing at the new
    # Check health panel instead of extra buttons that moved the layout.
    # The full catalogue moved behind the single All Features button;
    # Help opens the guides. No destination was added, removed or
    # renamed — every button routes to the same canonical feature owner
    # as before — so no new entry here.
    # 2026-12-30 (levels/alerts/analytics route fix): public_command_
    # surface_v2.py changed only in _route_feature — the levels,
    # social_alerts, and analytics routes now call the modules' plain
    # open_*_panel coroutines instead of their group-decorated
    # panel_command objects (discord.py Command objects are not callable;
    # calling one raised TypeError before any response, so /dank levels,
    # /dank alerts, and /dank analytics showed "The application did not
    # respond"). No destination was added, removed or renamed, and no
    # advertised feature changed — this repairs the already-advertised
    # panels, so no new entry here.
    # 2026-12-31 (reaction roles G9): reaction roles are a NEW
    # destination in the Members, Roles & Profiles section (the
    # Community help topic is already at its 10-guide mobile cap),
    # registered here with a help
    # guide and a home/search route to the plain
    # open_reaction_roles_panel coroutine. No new /dank slash child was
    # added (the contract stays at 24 of 25, one slot in reserve) and
    # the feature is not in RECENT_UPDATES yet — What's New entries
    # describe merged improvements, and this note is written in the
    # same change that ships the feature, so the entry can be added
    # once the merge is live.
    # 2026-12-31 (custom commands G10): custom commands + autoresponders
    # are a NEW destination in the Utilities & Help section (the
    # Community category is already at its 10-feature mobile cap, the
    # same cap that placed reaction roles outside Community in G9),
    # registered here with a help guide and a home/search route to the
    # plain open_custom_commands_panel coroutine. No new /dank slash
    # child was added (the contract stays at 24 of 25, one slot in
    # reserve) and the feature is not in RECENT_UPDATES yet — What's
    # New entries describe merged improvements, and this note is
    # written in the same change that ships the feature, so the entry
    # can be added once the merge is live.
    # 2026-12-31 (ticket transcripts G13): ticket transcript
    # automation is a NEW destination in the Tickets & Support
    # section, registered here with a help guide and a home/search
    # route to the plain open_ticket_transcripts_panel coroutine.
    # No new /dank slash child was added (the contract stays at 24
    # of 25, one slot in reserve) and the feature is not in
    # RECENT_UPDATES yet — What's New entries describe merged
    # improvements, and this note is written in the same change that
    # ships the feature, so the entry can be added once the merge
    # is live. Owner clearance for this slice (2026-12-31): "Yes —
    # go ahead with processing the content in
    # ~/workspace/dank-visibility2-20261230/repo despite this newest
    # flag".
    # 2026-12-31 (temp voice G12): temporary voice channels are a NEW
    # destination in the Voice & Accessibility section, registered
    # here with a help guide and a home/search route to the plain
    # open_temp_voice_panel coroutine. No new /dank slash child was
    # added (the contract stays at 24 of 25, one slot in reserve) and
    # the feature is not in RECENT_UPDATES yet — What's New entries
    # describe merged improvements, and this note is written in the
    # same change that ships the feature, so the entry can be added
    # once the merge is live.
    # 2026-12-31 (VC callouts): VC callouts are a NEW destination in
    # the Voice & Accessibility section, registered here with a help
    # guide and a home/search route to the plain
    # open_vc_callouts_panel coroutine. Owner-directed: a rotating
    # pack of ready-made voice-chat encouragement (Call the Crew
    # plus two default-off automatic nudges), because members are
    # afraid to be the first one alone in VC. No new /dank slash
    # child was added (the contract stays at 24 of 25, one slot in
    # reserve) and the feature is not in RECENT_UPDATES yet — the
    # same reasoning as the temp voice note above. Owner clearance
    # (2026-12-31): "Yes — go ahead with processing the content in
    # ~/workspace/dank-vc-callouts-20261231/repo despite this newest
    # flag".
    # 2026-12-31 (home Voice entry): the owner opened /dank home and
    # reported "voice isn't on the home page" — the Voice &
    # Accessibility section existed, but only behind All Features ->
    # Choose a Section (a dropdown). public_command_surface_v2.py now
    # puts a Voice button on the home panel itself, opening this
    # registry's "voice" category view in one press. To hold the
    # home's 10-control cap, the Roles task button moved into its
    # section (All Features -> Choose a Section -> Members, Roles &
    # Profiles); no destination was added, removed or renamed, and
    # the roles_profiles route is unchanged. No new /dank slash
    # child (the contract stays at 24 of 25). Like the
    # starboard/giveaways fix below, this makes already-shipped
    # features findable, so no new entry here.
    # 2026-12-31 (starboard/giveaways visibility): the starboard (G6) and
    # giveaways (G7) panels already shipped as /dank groups but had no
    # navigation-registry feature, help guide, or home/search route, so
    # they were invisible from /dank home. They are now registered
    # destinations in the Community section with guides and routes to
    # their plain open_*_panel coroutines. No new /dank slash child was
    # added (the contract stays at 24 of 25, one slot in reserve), and
    # the panels themselves are unchanged — this makes already-shipped
    # features findable, so no new entry here.
    # 2026-11-28: unverified reminders, manual reminder sends, and the
    # after-final-reminder kick/ban were silently skipped for every server
    # using ID verification, because all four paths gated on Simple Verify.
    # They now run for any working verification path (Simple Verify, or ID
    # verification on the allowlist). This restores the already-advertised
    # reminder feature for ID-mode servers, so no new entry here.
    # PR #857 (2026-11-17) fixed the Write Message modal: the Description input
    # used max_length=4096 but Discord caps modal text inputs at 4000, so the
    # modal never opened. Repair of this already-advertised flow, not a new
    # feature, so no new entry here.
    # 2026-11-19: editing a tracked post whose Discord message was deleted
    # used to strand the user on a raw "Publish failed: NotFound" and keep
    # the ghost entry in Edit Posted forever. Post Builder now explains it
    # plainly, clears the stale entry, and lets the draft publish fresh.
    # Same day: every studio picker moved to the house picker framework
    # (Felix's standing rule) — picker coverage is noted in the "help"
    # entry below, which tracks the whole migration.
    # Same day: Post Builder posts can be made sticky (one per channel).
    # Same day: polls moved into Post Builder — create, vote, pause, and
    # end them under Edit Posted → Polls; sticky polls keep their votes
    # when they move.
    # Same day: published-post pickers stopped labelling posts with raw
    # channel IDs — they now show each post's title with its channel
    # name and posted date, and say "message deleted" for posts whose
    # message is gone. Published posts gained Delete Post (message and
    # tracking removed together; the draft is kept) and one-tap Repost:
    # a deleted post is kept, marked deleted, and Repost brings it back
    # (stickiness restored; polls restart at zero votes) — so the
    # deleted-post wording in the entry below says "bring it back"
    # instead of the earlier "clears the stale entry".
    RecentFeatureUpdate(
        "embed_studio", "Scheduled and recurring posts are in Post Builder",
        "Announcements in 4 steps: schedule for later, repeat daily or "
        "weekly, run a campaign, add a form or a live-updating post, "
        "plus JSON backups. Any published post can be made sticky — "
        "re-posted at the bottom of its channel as people chat. Polls "
        "live here too: create, vote, pause or end anytime. Pickers "
        "name each post by title, channel and date. A deleted post can "
        "be brought back with one tap on Repost; Delete Post removes "
        "it for good, keeping your draft.", "2026-11-19",
    ),
    # 2026-12-18: Post Builder (Embed Studio) button labels shortened to
    # the mobile-first standard (long labels truncated with "..." on
    # phones when they share a row): Edit Post, Reuse Style, Game Server,
    # Pick Roles, Saved Layouts, Text Sections, More Post Cards, Server
    # Details, Scheduled Posts, Repeat Campaigns, Remove Form, Delete
    # Link, Buttons/Dropdown, Save Style, Delete Theme, Remove Theme,
    # Save Draft, Saved Templates, Delete Template, Approve & Edit,
    # Submit Draft, Cancel Post, Schedule Later, Repeat Post, Live Text.
    # Same buttons, same actions — display repair of already-advertised
    # flows, so no new entry here.
    # 2026-12-18: Share Router button labels shortened to the mobile-first
    # standard (long labels truncated with "..." on phones): Share From a
    # Channel, Create Private Channel, Delete Private Channel, Create /
    # Repair Channels, Use Channel, Keep Paused, Save Requests + Results,
    # Use My Destinations. Same buttons, same actions — display repair of
    # already-advertised flows, so no new entry here.
    # 2026-12-18: Share Router button labels shortened again for the
    # shared-row mobile band (19–28 visible chars sharing a row): Find
    # Destination, Back to Channels, Delete Channel, Test HTTPS, Test
    # Video, Router Home, Share a Channel, Create Private, Clean Up
    # Missing, Delete Private, Download Options, Create / Repair, Add
    # Route, Remove Route, Video Status, Use, Keep Paused, Save Both
    # Here, Post in Channel, DM + Channel, Requests+Results, Choose
    # Requests, Manage Routes, Choose Door, My Destinations, Post /
    # Refresh. Same buttons, same actions — display repair of
    # already-advertised flows, so no new entry here.
    # 2026-12-18: Member Setup and 4:20 Settings button labels shortened
    # again for the shared-row mobile band (19–28 visible chars sharing
    # a row): Community/Pings, Profile & Sig, Confirm Choices, Access
    # Role, Create Access, Prerequisite, Clear Prereq, Add Category,
    # Clear Categories, Publish Rec., Publish Gated, Refresh Panel,
    # Activate Gate, Suspend Gate, Edit Preferences, Stop Daily DMs,
    # Announce Channel, TZ, Hours & Role. Same buttons, same actions —
    # display repair of already-advertised flows, so no new entry here.
    # 2026-12-18: Self Roles / Profile button labels shortened for the
    # shared-row mobile band (19–28 visible chars sharing a row): Create
    # Cosmetic, Wear a Creation, All Profile Tags, Member Profile,
    # Signature Setup, Tags & Cosmetics, Community Pings, Suggest
    # Interest, Missing Identity, Setup / Review, Clear Tags,
    # Schedule/Region, Remove Tag, Remove Creation, Create / Repair.
    # Same buttons, same actions — display repair of already-advertised
    # flows, so no new entry here.
    # 2026-12-18: Member Command Center button labels shortened again
    # for the shared-row mobile band (19–28 visible chars sharing a
    # row): Activity/Cleanup, Ops & Safety, Find by ID, Kick Eligible,
    # History by ID, Recent Bans, Connect by ID, Link Controls, Intel
    # Review, Back to Intel, Intel Menu, Check Domain, Evidence Stats,
    # View Settings, Edit Settings, Full Panel. Back to Relationship
    # moved to its own row instead of shortening. Same buttons, same
    # actions — display repair of already-advertised flows, so no new
    # entry here.
    # 2026-12-18: Setup Start, Role Center, Setup Cleanup, and Verify
    # Reminder button labels shortened for the shared-row mobile band
    # (19–28 visible chars sharing a row): Auto-Fix Missing, Customize
    # Names, Choose Existing, Ticket Category, Use for Status, Tags &
    # Cosmetics, My Community, Role Manager, Setup Manager, Pings
    # Manager, Role Editor, Rename Role, Another Role, Add/Remove Role,
    # Remove Channels, Remove Roles, Remove Folders, Full Start Over,
    # Clear Mappings, Clear Tickets, Restore Reset, Confirm Check,
    # Confirm Send, Next Group, Schedule/Message, After 3 Sends, Other
    # Channel, Check Due, Send Reminder, Verification. Same buttons,
    # same actions — display repair of already-advertised flows, so no
    # new entry here.
    # 2026-12-18: Welcome, Verification Center, Community Tools, ticket
    # and seasonal-name button labels shortened for the shared-row
    # mobile band (19–28 visible chars sharing a row): Edit Text,
    # Preview Message, Post Static, Preview Join, Enable Cards, Preview
    # Exit, Announcements, Uploads/Advanced, Back to Features, Repair
    # Roles, Refresh Panel, Verify Setup, Pending + Clear, Pending
    # List, Member/Resident, Confirm Close, Quiet Notice, Fun & Links,
    # Member Info, Clapbacks, Clear Prereq, Movie Night, Clear Toke,
    # Community Tools, Remove Notice, Post Panel, Restore All, Update
    # Panel, Old Topics, Clean Topics, Ghost Ticket, Ghost + Reason,
    # Request Resubmit, Join Verify VC. Same buttons, same actions —
    # 2026-12-18: Live Captions, Voice Safety, Action Center, cleanup
    # and moderation button labels shortened for the shared-row mobile
    # band (19–28 visible chars sharing a row): Captions On/Off,
    # Auto-Caption, Output Channel, #live-captions, Toggle All, Add
    # Category, Language, Clear Rules, Monitored VC, VC Coverage, Staff
    # Alerts, Enable/Disable, Start/Stop, Reaction Mode, I Understand,
    # Find Verify, Review Setup, Verify Reminders, Setup Manager,
    # Action Builder, Notifications, My Preferences, Verify Rule, Setup
    # Rule, Conditions, Confirm One DM, Saved Status, Action Center,
    # Future Setup DMs, Setup DM Status, Action Inbox, Auto Setup DMs,
    # Timing & Limits, Readiness Check, Opted-in Members, Canary
    # Console, Run Cleanup, Purge by User, Blocked Invites, Mod Center,
    # Invite Options, Purge Messages, Delete Matched, Member Center,
    # Find by ID, Ban/Unban ID, Enforcement, Add Channel, Protect
    # Channel, Restore View, Intelligence. Same buttons, same actions —
    # display repair of already-advertised flows, so no new entry here.
    # 2026-12-18: font tools, service modes, studios, toke, birthdays,
    # search-safe naming and the misc tail button labels shortened for
    # the shared-row mobile band (19–28 visible chars sharing a row):
    # Refresh Panel, Edit First, Remove Birthday, Announce Channel,
    # Birthday Role, Welcome Studio, Clear Font, Create & Wear,
    # Purge-Safe, Correct/Withdraw, Preview Repair, Keep Full Style,
    # Repair Next 25, Search-Safe, Refresh Clock, My Reminders, 4:20
    # Setup, Edit Name/Emoji, Soundboard, Join/Exit Cards, Collapse,
    # Invite Shield, Ask for Upload, Stop Sends, Hourly Updates,
    # Sticky Posts, Use This Channel, Remove Name, Restore Name, Apply
    # Renames, Font Settings, Undo Rename, Apply Next Batch, Preview
    # Renames, Auto-Fix Font, Style Name, Text Only, Enable Guard,
    # Disable Guard, Own Invites, Advanced Panel, Add Choice, Default
    # VC, Community & Pings, Post No Media, Owner Emergency, Suggest
    # Tag, Import Join Look, Reset Defaults. Same buttons, same
    # actions — display repair of already-advertised flows, so no new
    # entry here.
    # 2026-12-19: button-label mop-up for the Button-subclass sites the
    # ctor/decorator scan missed: over-length solo-row openers shortened
    # to the solo mobile limit (Pick setup item to remove, Choose a
    # report to amend, Pick this server's preset, Preview & Apply
    # Renames, Choose Built-in Tickets, Choose this server's needs) and
    # shared-row subclass labels shortened to the shared mobile limit
    # (Preview Compact, Server Defaults, Tags & Cosmetics, Back to
    # Features, Profile Tags, Privacy Settings, Preview Card, Create
    # for me, Back to Setup, Ticket Channel, Ticket Action, Alert
    # Channel, Fix Bot Access, Apply Safe Only, Missing Icons, Edit
    # Category, Back to Roles, Decline & Exit, Saved: Style Name,
    # Saved: Text Only). Same buttons, same actions — display repair
    # of already-advertised flows, so no new entry here.
    # 2026-11-23: the share_router entry was rewritten in place for
    # Single-Door Mode (one entry per destination, per the convention
    # above). The headline stays pinned by the What's New embed test.
    # 2026-12-12: rewritten in place for the yt-dlp 2026.12.6 extractor
    # bump: Facebook posts that need sign-in now say so instead of failing
    # with a generic parse error, and Download Settings names the current
    # public hosting variable. Headline stays pinned by the What's New test.
    # 2026-12-19: rewritten in place again for DM to a Friend on the
    # Single-Door panel and picker, and the staged download-link default
    # expiry moving from 7 days to 24 hours (servers that saved their own
    # expiry keep it). Headline stays pinned by the What's New test.
    RecentFeatureUpdate(
        "share_router", "Share videos from regular channels",
        "Keep original posts and choose videos, images, links, or everything. "
        "Servers can also turn on Single-Door Mode: one share channel with a "
        "Share a Link / Download to DM panel — drop a link, tap the "
        "destination Dank Shield suggests, and it routes there or lands in "
        "your DMs, without a row of separate share channels. The panel also "
        "has DM to a Friend: pick a member of the server and the video "
        "lands in their DMs instead. Staged download links now expire "
        "after 24 hours by default unless the server saved its own "
        "expiry. Downloads use "
        "the current video extractor, so Facebook posts that need sign-in "
        "now say that plainly instead of failing with a parse error.", "2026-12-19",
    ),
    RecentFeatureUpdate(
        "welcome", "Welcome setup shows when cards are off",
        "The Welcome panel now says plainly when welcome cards are off and "
        "offers a one-tap button to turn them on, instead of opening a "
        "studio that quietly does nothing.",
        "2026-11-18",
    ),
    RecentFeatureUpdate(
        "action_reminder_center", "Member Setup reminders can send automatically",
        "Member Setup reminders now send on their own schedule to members "
        "who opted in, instead of staff sending each one by hand. Previews "
        "and per-member choices are unchanged.", "2026-11-18",
    ),
    # 2026-12-03: this entry was rewritten in place (one entry per
    # destination) for the /toke navigation repair: Back now returns to the
    # menu each panel was opened from, Toke Home and the World Clock use the
    # same destination names, and personal reminders gained a lead time.
    RecentFeatureUpdate(
        "somewhere_420", "See where it's 4:20",
        "Browse the world clock and jump into a sesh with the existing /toke flow. "
        "Personal reminders can now arrive at 4:20 or 5, 10 or 15 minutes before "
        "it in your own timezone.", "2026-12-03",
    ),
    RecentFeatureUpdate(
        "community_tools", "Dead Server Clapbacks",
        "Snippy auto-replies when someone calls the server dead.", "2026-11-18",
    ),
    RecentFeatureUpdate(
        "server_backups", "Back up your whole server structure",
        "Save categories, channels, roles and permissions, then restore from a reviewed plan.",
        "2026-11-18",
    ),
    # Picker migration (2026-11-19, slices 1–9 complete): every
    # picker in Dank Shield moved to the house picker framework —
    # the studios (slice 1), /dank home, Help and section pickers
    # (slice 2), setup flows (slice 3), tickets (slice 4), members
    # and moderation (slice 5), Protection, SpamGuard, Safety
    # Network and Clapbacks (slice 6), Design Studio (slice 7),
    # Community and member-facing panels (slice 8), and finally
    # server backups, config history, cleanup, verification,
    # captions, modlog, roles, welcome and the reminder recipient
    # picker (slice 9). Only two internal non-panel selects stay
    # raw by design (a modal-internal duration select and a
    # disabled preview replica); neither is a user-facing picker.
    RecentFeatureUpdate(
        "help", "Every Dank Shield picker now uses the standard picker",
        "Every picker in Dank Shield now uses the standard picker "
        "— the one Post Builder uses — with fixed IDs that survive "
        "restarts and paging for long lists: /dank home, Help, the "
        "studios, setup, tickets, members, Design, Protection, "
        "SpamGuard, Safety Network, Action Center, Clapbacks, the "
        "Community Hub, profiles, Share Router, server backups, "
        "settings history, cleanup, verification, captions, modlog, "
        "roles and welcome.",
        "2026-11-19",
    ),
    # Menu Phase 0 (2026-11-21): quick label/link fixes from the menu
    # grouping audit — Community Tools gained the Clapbacks link its
    # grouping already claimed and was split into focused sections for
    # the mobile dense-panel limit, /dank pings stopped routing members
    # into the staff manager, and the Protection / Voice Safety /
    # Cleanup / Setup Search screens that dead-ended gained Back and
    # Dank Shield Home buttons. Keys below are the destinations those
    # changes belong to; each key stays unique in this list.
    RecentFeatureUpdate(
        "dead_server_clapbacks", "Clapbacks are linked from Community Tools, in focused sections",
        "Community Tools now opens with just polls and quiet notices; "
        "Dead Server Clapbacks, Fun & Lookup, Embed Studio and Share Router "
        "live under Fun, Links & More, and the info tools under Info & Checks.",
        "2026-11-21",
    ),
    RecentFeatureUpdate(
        "voice_safety", "Back and Home buttons on safety, cleanup and search screens",
        "Protection, AI Voice Safety, Cleanup and Setup Search screens "
        "that used to dead-end now carry Back and Dank Shield Home "
        "buttons, so you can always get back without reopening /dank.",
        "2026-11-21",
    ),
    # Menu Phase 3 (2026-11-21): one Moderation centre, one Tickets
    # centre, and the Ops fold. A single entry covers the phase: the
    # 2026-11-21 What's New field is nearly full, and each destination
    # keeps exactly one entry in this list.
    RecentFeatureUpdate(
        "tickets", "Open tickets right from the Tickets menu",
        "Members land on Open a Ticket; staff keep Ticket Operations. "
        "Moderation is one centre; status, logs, stats and diagnostics "
        "share one destination.",
        "2026-11-21",
    ),
    # Menu Phase 4 (2026-11-21): Studio Hub, Help rebuilt on the home
    # categories, and the member surfaces merged into one destination.
    # A single entry covers the phase, keyed to the merged member home.
    RecentFeatureUpdate(
        "my_member_setup", "One member home, one Studio Hub, Help by category",
        "Your profile, setup, pings and interest roles share one "
        "destination; every studio opens from the Studio Hub; Help "
        "topics now follow the home categories.",
        "2026-11-21",
    ),
)
RECENT_FEATURE_KEYS: tuple[str, ...] = tuple(item.key for item in RECENT_UPDATES)


def recent_features() -> tuple[NavigationFeature, ...]:
    return tuple(_FEATURE_BY_KEY[key] for key in RECENT_FEATURE_KEYS)


# Short task-based headings, not backend module names. All feature keys retain
# their original route, access checks, and persisted configuration.
FEATURE_GROUPS: dict[str, str] = {
    "birthdays": "Profiles & celebrations",
    "action_reminder_center": "Your reminders",
    "members_moderation": "Member lookup & moderation",
    "community_pings_manager": "Roles & notifications",
    "community_tools": "Server tools",
    "dead_server_clapbacks": "Server tools",
    "share_router": "Share photos & videos",
    "toke_settings": "Events & meetups",
    "somewhere_420": "Events & meetups",
    "community_hub": "Events & meetups",
    "embed_studio": "Announcements & events",
    "server_design": "Server appearance",
    "seasonal_names": "Server appearance",
    "studio_hub": "Studios",
    "my_member_setup": "Your profile, roles & pings",
    "status": "Status, logs & stats",
    "analytics": "Status, logs & stats",
    "server_backups": "Backups & recovery",
    "levels": "Profiles & celebrations",
    "economy": "Economy & store",
    "social_alerts": "Creator alerts",
    "starboard": "Starboard & giveaways",
    "giveaways": "Starboard & giveaways",
    "reaction_roles": "Roles & notifications",
    "custom_commands": "Server tools",
    "automations": "Server tools",
    "forms": "Server tools",
    "temp_voice": "Voice channels",
    "vc_callouts": "Voice channels",
    "ticket_transcripts": "Tickets & support",
}


def grouped_features(category: str) -> tuple[tuple[str, tuple[NavigationFeature, ...]], ...]:
    groups: dict[str, list[NavigationFeature]] = {}
    for feature in features_for_category(category):
        name = FEATURE_GROUPS.get(feature.key, "Tools & settings")
        groups.setdefault(name, []).append(feature)
    return tuple((name, tuple(features)) for name, features in groups.items())


def _normalized(value: str) -> str:
    text = str(value or "").lower().strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def category_by_key(key: str) -> NavigationCategory | None:
    return _CATEGORY_BY_KEY.get(str(key or "").strip())


def feature_by_key(key: str) -> NavigationFeature | None:
    return _FEATURE_BY_KEY.get(str(key or "").strip())


def features_for_category(category: str) -> tuple[NavigationFeature, ...]:
    wanted = str(category or "").strip()
    return tuple(item for item in FEATURES if item.category == wanted)


def search_features(query: str, *, limit: int = 25) -> list[NavigationFeature]:
    needle = _normalized(query)
    if not needle:
        return list(FEATURES[: max(1, min(int(limit or 25), 25))])

    terms = [part for part in needle.split(" ") if part]
    ranked: list[tuple[int, int, NavigationFeature]] = []
    for index, item in enumerate(FEATURES):
        label = _normalized(item.label)
        category = _normalized(_CATEGORY_BY_KEY[item.category].label)
        aliases = tuple(_normalized(alias) for alias in item.aliases)
        haystacks = (label, category, item.key.replace("_", " "), *aliases)

        score = 0
        if needle == label:
            score = 100
        elif needle in aliases:
            score = 95
        elif any(needle == value for value in haystacks):
            score = 90
        elif any(value.startswith(needle) for value in haystacks):
            score = 80
        elif any(needle in value for value in haystacks):
            score = 70
        elif all(any(term in value for value in haystacks) for term in terms):
            score = 60

        if score > 0:
            ranked.append((-score, index, item))

    ranked.sort(key=lambda value: (value[0], value[1]))
    safe_limit = max(1, min(int(limit or 25), 25))
    return [item for _score, _index, item in ranked[:safe_limit]]


def validate_registry() -> list[str]:
    errors: list[str] = []
    category_keys = [item.key for item in CATEGORIES]
    feature_keys = [item.key for item in FEATURES]

    if len(category_keys) != len(set(category_keys)):
        errors.append("duplicate navigation category key")
    if len(feature_keys) != len(set(feature_keys)):
        errors.append("duplicate navigation feature key")

    known_categories = set(category_keys)
    if len(RECENT_FEATURE_KEYS) != len(set(RECENT_FEATURE_KEYS)):
        errors.append("duplicate recent feature destination")
    for key in RECENT_FEATURE_KEYS:
        if key not in set(feature_keys):
            errors.append(f"recent destination not registered: {key}")
    for update in RECENT_UPDATES:
        if not update.headline.strip() or not update.detail.strip() or not update.merged_date:
            errors.append(f"recent update is incomplete: {update.key}")
    for key in FEATURE_GROUPS:
        if key not in set(feature_keys):
            errors.append(f"feature group references missing destination: {key}")
    for feature in FEATURES:
        if feature.category not in known_categories:
            errors.append(f"{feature.key}: unknown category {feature.category}")
        if not feature.label.strip():
            errors.append(f"{feature.key}: empty label")
        if not feature.description.strip():
            errors.append(f"{feature.key}: empty description")

    for category in CATEGORIES:
        if not features_for_category(category.key):
            errors.append(f"{category.key}: category has no features")

    return errors


REGISTRY_ERRORS = tuple(validate_registry())
if REGISTRY_ERRORS:
    raise RuntimeError("Invalid Dank Shield navigation registry: " + "; ".join(REGISTRY_ERRORS))


__all__ = [
    "CATEGORIES",
    "FEATURES",
    "NavigationCategory",
    "NavigationFeature",
    "REGISTRY_ERRORS",
    "RECENT_FEATURE_KEYS",
    "RECENT_UPDATES",
    "FEATURE_GROUPS",
    "RecentFeatureUpdate",
    "grouped_features",
    "recent_features",
    "category_by_key",
    "feature_by_key",
    "features_for_category",
    "search_features",
    "validate_registry",
]
