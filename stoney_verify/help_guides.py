from __future__ import annotations

"""Practical, read-only instructions for the canonical Dank Shield feature owners.

Help explains what a person should do; the real feature screens continue to
own permissions, state, validation, previews and saves. Keep all registry keys
covered rather than introducing a second, stale slash-command directory.
"""

from dataclasses import dataclass

from .navigation_registry import FEATURES


@dataclass(frozen=True)
class HelpGuide:
    purpose: str
    steps: tuple[str, ...]
    outcome: str
    caution: str = ""


HELP_GUIDES: dict[str, HelpGuide] = {
    "setup_center": HelpGuide(
        "Configure the server without memorizing separate commands.",
        ("Open Setup & Settings and choose the area you want to change.",
         "Select the roles or channels the setup screen asks for. Use This Channel when available, or search for another.",
         "Read any permission or readiness warnings, save the selected settings, and reopen the panel to check them."),
        "Only the settings you confirm are changed; other server features stay in their own menus.",
        "Requires server management permissions."),
    "dank_shield_pro": HelpGuide(
        "See whether this server is covered by Dank Shield Pro and manage your covered servers.",
        ("Open Dank Shield Pro to see this server's plan status.",
         "If you hold Pro, link this server or unlink one of your covered servers (up to 3 per account).",
         "If you don't hold Pro yet, use the subscribe button to start a Discord app subscription."),
        "Covered servers unlock Pro features; everything else keeps working on the free plan.",
        "Linking is per subscribing account: only the account that holds Pro can choose its covered servers."),
    "server_backups": HelpGuide(
        "Save the server's structure — categories, channels, roles and permission overwrites — and restore it later from a plan you review first.",
        ("Open Server Backups and press Create Backup; give it a label like \"Before the redesign\" if you want.",
         "To restore, choose the backup, pick Everything or Missing only, and read the plan: creates, updates, blocked items and any extra items are listed before anything changes.",
         "Run the safety check, then confirm. Extra items that are not in the backup are kept unless you separately arm their deletion on the confirm screen."),
        "A fresh safety backup of the server as it is right now is saved before the first change, and a stopped restore can be resumed from the backup list.",
        "Restores change real channels and roles. Deletions are permanent and cannot be rolled back, and a backup holds structure only — never messages or member-specific permissions."),
    "economy": HelpGuide(
        "Members earn server currency while they chat, claim a daily bonus, pay each other, and buy items from the server store.",
        ("Open Economy & Store to see your balance, today's daily bonus, and what's for sale. Every press updates the same panel in place.",
         "Members: press Claim Daily once a day, Claim Weekly once every 7 days, and Work on its cooldown to earn; Pay a Member to send currency, and Buy an Item to spend it in the store. Leaderboard shows the richest members and History shows your money movements.",
         "Server managers: turn the economy on in the panel, set the currency name and amounts in Settings, manage store items in Store Manager, and use Adjust Balance when a balance needs fixing — every adjust is recorded."),
        "Chatting earns currency on the very same award that earns XP — same once-a-minute limit. Coinflip and Slots are gambling: the coinflip pays 2x and the slots paytable is printed on the panel before anyone bets.",
        "The economy is off until a server manager turns it on for the server. A store buy whose role can't be given charges nothing."),
    "levels": HelpGuide(
        "Members earn XP for chatting, climb levels, and appear on the server leaderboard.",
        ("Open Levels & XP to see whether leveling is on, the leaderboard, and any level-up role rewards.",
         "Members: use My Rank Card in the panel, or check the leaderboard to see where you stand. You can opt out any time.",
         "Server managers: turn leveling on or off in the panel, and set role rewards so members get a role when they reach a level."),
        "XP is earned at most once a minute per member, so the board rewards real conversation, not spam.",
        "Leveling is off until a server manager turns it on for the server."),
    "social_alerts": HelpGuide(
        "Follow creators once and the server gets one post when they publish something new or go live.",
        ("Open Creator & Stream Alerts and press Follow, then paste a feed link, a YouTube channel link or ID, or a Twitch name written as twitch:NAME.",
         "Set the alert channel in the panel so alerts have somewhere to go, then turn alerts on.",
         "Use the panel's list to check who the server follows, and Unfollow to stop a creator."),
        "Each new post or stream is announced once — never twice — starting with the next new post after the follow.",
        "Twitch alerts need the bot to have Twitch credentials configured; the panel says so in plain words when they are missing."),
    "starboard": HelpGuide(
        "Messages that earn enough star reactions are saved to one channel, so the server's best posts are easy to find again.",
        ("Open Starboard to see whether the starboard is on, which channel it posts to, and how many stars a message needs.",
         "Members: react to a message with the star emoji — when it reaches the star count, it is posted to the starboard channel.",
         "Server managers: turn the starboard on or off in the panel, pick the channel, set the emoji and star count, ignore channels that should never be starred, and choose whether a post is removed when its stars drop.",
         "Anyone can press Stats in the panel for the most-starred posts and the members with the most stars, or Random Post to see a saved post again."),
        "One message is posted to the starboard once, when it first reaches the star count — extra stars don't post it again.",
        "The starboard does nothing until a server manager picks a channel for it; the panel says what is missing in plain words."),
    "giveaways": HelpGuide(
        "Post a prize, members enter with one press, and winners are drawn for you when the time runs out.",
        ("Open Giveaways to see what is running now and what finished lately.",
         "Members: press Enter once on the giveaway message in the channel — one entry each, and bots can't enter.",
         "Server managers: create a giveaway in the panel with a prize, a length of time, and a winner count; before posting you can add bonus entries for a role, block roles from entering, set a winner role or a minimum level, schedule the start, and choose whether winners get a DM. You can also end one early or reroll a finished one."),
        "A reroll picks new winners from the same entries and leaves the last winners out when there are enough other entries to fill every winner slot; if there are not, the last winners stay in the draw.",
        "Creating a giveaway posts its entry message in the channel the panel was opened in, so open the panel in the channel where the giveaway should run."),
    "reaction_roles": HelpGuide(
        "Bind an emoji on a chosen message to a role, so members can give themselves a role by reacting — and take it back by removing the reaction.",
        ("Open Reaction Roles from /dank home or search to see every binding in this server.",
         "Server managers: press Add a Binding and paste the message link (right-click a message → Copy Link), the emoji, and the role's ID. The panel puts the reaction on the message for you when it can.",
         "Members: add that reaction to the message to get the role; remove the reaction to give the role back.",
         "Optional per message: type YES for one-choice mode (reacting for one role removes the member's other roles from that message), and set a lock role ID when members must already hold a role before the message's reactions give them anything."),
        "Bindings work on messages posted before the bot restarted, too — they are followed from the reaction itself, not from a posted panel.",
        "Roles at or above Dank Shield's own top role, and managed roles from bots or integrations, can never be given this way; the panel says so plainly when you try. A server can hold up to 50 bindings."),
    "custom_commands": HelpGuide(
        "Staff save fixed replies that members trigger by chatting: a command name posted as !name, or an auto-reply when a message contains a saved word or phrase.",
        ("Open Custom Commands from /dank home or search to see every command and auto-reply in this server, with use counts and cooldowns.",
         "Server managers: press Add a Command and give it a name and the reply text — members post !name to get the reply. Press Add an Auto-Reply and give it a word or phrase and the reply text — any message containing the phrase gets the reply.",
         "Replies can use three fill-ins: {user} is the member's display name as plain text (never a ping), {server} is the server name, and {count} is how many times that item has been used in this server. Any other fill-in is refused when saving.",
         "To change an item, remove it and add it again. Cooldowns: commands wait 10 seconds per member and auto-replies wait 60 seconds per channel unless staff set another number when adding."),
        "A message that fires a command never also fires an auto-reply, the bot never answers itself or other bots, and saved replies can never ping @everyone, @here, roles or members — mentions typed into a reply are switched off.",
        "A server can hold up to 25 commands and 25 auto-replies. Only server managers can add or remove them."),
    "automations": HelpGuide(
        "Rules that react when something happens: a message containing a word or phrase, a member joins or leaves, a reaction, a member levelling up, or every N minutes on a schedule — each rule can send a message, give or take a role, give coins, or give XP.",
        ("Open Automations from /dank home or search to see every rule in this server in plain words, with fire counts.",
         "Server managers: press Add a Rule and give it a name, what sets it off (keyword, join, leave, reaction, schedule or level), the detail (the word or phrase, the emoji, or the minutes between schedule posts), and at least a message to send or a role ID to give. Schedule rules made in the panel post in the channel you opened the panel in; join and leave messages post in the server's system channel unless the rule names a channel.",
         "Messages can use three fill-ins: {user} is the member's display name as plain text (never a ping), {server} is the server name, and {count} is how many times the rule has fired here. Any other fill-in is refused when saving.",
         "To change a rule, remove it and add it again. Use Turn On/Off to pause every rule at once."),
        "A rule waits 60 seconds between fires for the same member, the bot never acts on its own messages or other bots, and a rule's own post can never set off another rule — so automations cannot spam or loop. Roles at or above Dank Shield's own top role, and managed roles, can never be given or taken this way.",
        "A server can hold up to 25 rules, each doing up to 3 things. Only server managers can add, remove or switch rules."),
    "forms": HelpGuide(
        "Standalone forms members fill in — staff applications, ban appeals, or custom questions — decided by staff from a submissions queue.",
        ("Open Forms from /dank home or search to see every form in this server, how its answers are routed, and how many submissions are waiting.",
         "Members: press Fill Out a Form and pick one. Pick-from-a-list questions are answered on a dropdown step first, then the rest opens in a form window — a Discord form window holds at most five questions and has no dropdown control, so a form holds at most five questions and labels cap at 45 characters. You can hold one open submission per form, and each form has a wait between submissions.",
         "Server managers: press Add a Form, pick custom, staff, or ban (staff and ban start from ready-made templates), name where answers go — a staff channel ID, opening a ticket, or both — and for custom forms write one question per line: Label | short, Label | paragraph, or Label | choice | A, B, C, adding | optional to make a question skippable. Press Submissions to mark a submission reviewed, approved, or denied.",
         "Approving a ban appeal in the panel lifts the ban through the normal unban checks and writes the usual moderation record — it never bypasses them. A member banned from this server cannot open a panel inside it, so ban appeals are filled in wherever the member can reach the bot (for example an appeal server running Dank Shield)."),
        "Forms and submissions live in the server's bot config; at most 200 submissions are kept per server, oldest decided ones cleared first.",
        "A server can hold up to 10 forms. Only server managers can add or remove forms or decide submissions."),
    "analytics": HelpGuide(
        "See how the server has been doing over time instead of only right now.",
        ("Open Server Analytics to see activity, growth, joins and leaves for the last 30 days.",
         "Use the panel buttons for busiest times, top channels, and dead channels.",
         "Press Export CSV if you want the daily numbers as a file."),
        "Analytics are built from daily totals the bot records as the server is used, so history starts from when the bot is in the server.",
        "Requires server management permissions."),
    "verification": HelpGuide(
        "Let members complete the server's verification steps and receive the right access.",
        ("Open Verification and review the server's current Unverified and access-role mappings.",
         "Choose the verification method and where members should see the verification instructions or panel.",
         "Check visibility and permissions from an unverified member's perspective, then test the verification flow."),
        "Members who complete the configured checks can receive their intended access.",
        "Verification roles and private-channel permissions must agree; a bot cannot bypass Discord's channel permissions."),
    "action_reminder_center": HelpGuide(
        "See member setup tasks and every reminder setting in one place.",
        ("Open Reminders. Choose Review Setup or Find Verify to see what needs attention, or My Preferences for your own reminder choices.",
         "Staff: open Staff Tools for Verification Reminder Settings (audience, destination and schedule for unverified members; preview before any manual send, Check Scheduled Due for automatic eligibility, Check Database if sending is blocked), Reminder Rules (Preview) to see who a rule would affect, and Reminder Times & Limits for timing, rate limits and send readiness.",
         "Use Notification Systems inside Staff Tools to find the owner of another kind of server message — verification, tickets, member activity and more each keep their own settings, channels and opt-ins."),
        "This is a directory and status screen. Opening it does not send any messages; previews and drafts never deliver anything by themselves.",
        "Automated sends require the appropriate owner settings and healthy delivery storage. Never treat an unhealthy PostgreSQL delivery ledger as permission to send; it deliberately blocks delivery."),
    "welcome": HelpGuide(
        "Choose what members see when they join or leave.",
        ("Open Welcome, Join & Exit and choose the join or exit message section.",
         "Pick a destination channel and adjust the message or card layout.",
         "For card artwork or a custom font, use Uploads & Advanced on the Welcome panel (or /dank upload) and choose Join Card Background, Exit Card Background or Custom Card Font, then attach a compatible file.",
         "Preview the result, then save or post only through the supplied confirmation controls."),
        "Saved welcome or exit settings determine future messages; previews are not live join events. Uploaded assets change card appearance only when the relevant card uses them.",
        "Ensure the bot can see and post in the selected channels. Discord buttons cannot open an attachment picker, so uploads require the /dank upload command."),
    "member_setup_manager": HelpGuide(
        "Set the prerequisites members must complete to receive access.",
        ("Open Member Setup Manager and review the existing access role and eligibility rules.",
         "Choose the prerequisites and any Strict Gate protections needed for the server.",
         "Review the impact on currently unverified members before saving or enabling the gate."),
        "The access gate uses the server's configured roles and prerequisites.",
        "Changing access rules can affect channel visibility. Review permissions before publishing."),
    "protection": HelpGuide(
        "Configure safeguards against spam, harmful links, invitations and destructive actions.",
        ("Open Protection and choose Spam Guard, Invite Shield, AntiNuke or another protection area.",
         "Review which actions are monitored and what happens when a rule triggers.",
         "Configure exceptions and staff alerts, then test the rule on a safe example before relying on it."),
        "Only enabled safeguards with valid permissions can enforce or alert.",
        "Review exceptions for approved advertising bots; knowing another member is not proof of misconduct."),
    "members_moderation": HelpGuide(
        "Review members, activity, account history and moderation tools.",
        ("Open Members & Moderation, then Member Command Center. Choose Live Members for a current account.",
         "For banned users, open Intelligence → Recent Bans and select the account. Connect by ID covers historical accounts.",
         "Read connection evidence and Stored History before taking any staff action; confirm destructive moderation separately."),
        "Relationship and identity records are staff review leads, not proof of ban evasion or leaked messages.",
        "Ban and cleanup controls require staff authority and must never be tested on real members casually."),
    "roles_profiles": HelpGuide(
        "Create and maintain Discord roles and member profile options.",
        ("Open Roles & Profiles.",
         "Choose whether you need a server role, role assignment, or member-facing profile control.",
         "Use the role picker, review the role hierarchy and permissions, then confirm changes."),
        "Role changes take effect according to Discord's role hierarchy and the bot's permissions.",
        "Avoid granting administrator or sensitive permissions to self-assignable roles."),
    "profile_builder": HelpGuide(
        "Choose which badges, profile tags and optional roles members can pick.",
        ("Open Profile Builder and review the choices currently offered to members.",
         "Select approved profile options or cosmetics and the roles allowed for those choices.",
         "Preview the member-facing panel and publish only when the choices are correct."),
        "Members can choose from the approved options made available to them.",
        "Keep staff and protected roles out of self-service cosmetic options."),
    "birthdays": HelpGuide(
        "Privately save a full birthday and choose which celebrations you want.",
        ("Open Birthday Celebrations from Dank Shield Home or use /dank birthdays me.",
         "Choose Set Birthday and enter the full date as MM-DD-YYYY. Review your saved date privately.",
         "Turn public wishes, a temporary birthday role, or private DMs on only if you want them. Server managers can use /dank birthdays setup."),
        "Only opted-in month/day birthdays appear in public celebrations or upcoming lists; the birth year stays private.",
        "A self-reported birth date does not verify age or identity. Birthday storage must be configured before saving."),
    "community_pings_manager": HelpGuide(
        "Organize opt-in roles for events, sessions and server announcements.",
        ("Open Community & Pings Manager.",
         "Choose a role group or notification topic and set allowed opt-in choices.",
         "Review any prerequisites or conflicting role choices, then save and test the member picker."),
        "Members manage optional community pings through their own preference screens.",
        "Do not use this to bypass Discord's role hierarchy or ping people who opted out."),
    "community_tools": HelpGuide(
        "Create a quick poll, set a quiet-server notice, or use the server's utility tools.",
        ("Open Community Tools and select the utility you want. Sticky posts and long-running polls live in Post Builder.",
         "For a posted item, choose the channel and review the content or permissions.",
         "Preview or confirm the action, then check the result in that channel."),
        "Utilities that only answer questions do not change the server; posting tools need an explicit action.",
        "Staff-only tools keep their existing permission checks."),
    "dead_server_clapbacks": HelpGuide(
        "Answer complaints that the server or chat is dead with a short tagged comeback.",
        ("Open Dead Server Clapbacks and review whether the feature is on or off.",
         "Choose the ping role members should use before complaining, usually the server's Stoners or sesh role.",
         "Turn the feature on only when ready, then preview a line to check how a reply will look."),
        "When the feature is on, eligible complaints receive one rotating reply that tags the complainer; the named ping role is never pinged by the bot.",
        "Requires Manage Server. Bots, the server owner, and members with Manage Messages are never targeted."),
    "share_router": HelpGuide(
        "Choose which member posts are shared and where media goes.",
        ("Open Share Router → Where Videos Go. For one-channel setup, open the desired text channel and choose Requests+Results.",
         "Confirm Save Both Here for channel-only delivery with no DMs, or choose separate request and delivery channels, Private DM or Both.",
         "For downloads, open Download Options inside Share Router to choose the request channel, review source tests and set viewing-link expiry controls.",
         "Test with one supported public video link and check the chosen results destination."),
        "Regular source posts remain in their channels unless an independent moderation rule removes them. Downloads and viewing links are controlled separately from ordinary forwarding.",
        "DM delivery is a destination choice, not a reason to message every member automatically. A provider may fail or block a particular video even when the bot is healthy."),
    "toke_settings": HelpGuide(
        "Configure community sesh cards, timing and attendance.",
        ("Open Toke Sesh Settings.",
         "Review meetup timing, session limits, and voice-presence options.",
         "Save the chosen settings and test with a regular /toke session."),
        "The session's live attendance is separate from permanent role or notification settings.",
        "Only ping members through their configured opt-in community roles."),
    "somewhere_420": HelpGuide(
        "See where it is 4:20 and join or start a session.",
        ("Open It's 4:20 Somewhere and use Refresh Clock if needed.",
         "Choose Start /toke to celebrate; Post No Media makes a text-only sesh.",
         "Use My 4:20 Preferences to manage your participation and notification choices."),
        "World-clock viewing alone does not start or send a session.",
        "Use the staff-only server settings for server-wide posting behavior."),
    "community_hub": HelpGuide(
        "Find gaming groups and arrange sessions with other players.",
        ("Open Community Hub and select Find Players, My Groups, or Start Gaming Session.",
         "For discovery, choose your game and filters; for hosting, review the group's visibility settings.",
         "Confirm a group or session, then use its posted controls to manage participants."),
        "Public discovery depends on host and server opt-in; private groups are not automatically made public.",
        "Use Match Safety and report tools when dealing with unfamiliar players."),
    "tickets": HelpGuide(
        "Open a support ticket, and (for staff) set up tickets and review open requests.",
        ("Open Tickets. Members land on Open a Ticket — the same category picker as the posted panel — and confirm to create a private ticket channel.",
         "Staff land on Ticket Operations: choose Public Panel to configure where members create tickets, then post or update the public panel.",
         "Use Categories, Intake & Routing or Staff Alerts to organize requests and notifications. Category settings pick the category from a list instead of typing its slug."),
        "Members use the posted ticket panel or the Tickets menu; staff use the private ticket controls.",
        "Choose staff roles and privacy carefully before posting a ticket panel."),
    "embed_studio": HelpGuide(
        "Build an announcement or styled Discord post in a few steps.",
        ("Open Post Builder and choose a layout.",
         "Use Write Message, Look & Images and optionally Add Buttons to design it.",
         "Use Preview & Post, inspect the draft and select its destination before publishing."),
        "Saved Designs and Edit Existing Post can be used without starting over.",
        "Previewing does not publish a message; confirm its channel and mention settings before posting."),
    "server_design": HelpGuide(
        "Style category/channel names and repair their appearance without changing channel permissions.",
        ("Open Server Appearance and choose Style All Names, Edit One Item, or Check & Fix.",
         "Choose your theme or the exact category/channel, then inspect the reviewed preview. Individual Rename applies immediately.",
         "Find saved style exceptions, Searchable Names, and Undo under Advanced."),
        "Only reviewed name changes are applied; permissions, channel order, roles, tickets and setup are not modified.",
        "If Discord's native search cannot find decorated role/channel names, use Advanced → Searchable Names."),
    "seasonal_names": HelpGuide(
        "Decorate everyone's server name for the holiday season, and put every original name back when it ends.",
        ("Open Seasonal Server Names (staff) and press Apply now. The bot first saves everyone's current server name, then applies today's festive style.",
         "Press Post Panel so members can take their own seasonal name off, put it back, or arrange the current week's decorations themselves with Make my own, whenever they like.",
         "The style changes on its own through December. On January 2 every saved original name is restored and the feature turns off; Restore All does the same thing early."),
        "Only human members are decorated. Members who took their name off are left alone for the rest of the season.",
        "Discord does not let the bot change the server owner's nickname, so the owner's name is never touched."),
    "studio_hub": HelpGuide(
        "Open every Dank Shield studio from one place.",
        ("Open Studio Hub.",
         "Choose Post Builder, Design Studio, Soundboard Studio or Live Captions to open that studio directly.",
         "Choose Join/Exit Cards, then Join Card Studio or Exit Card Studio, to design the member join and exit cards."),
        "Each studio opens with its own settings and permission checks, exactly as when opened from its own menu entry.",
        "Staff studios still require the same permissions as before; the hub only gathers the doors in one place."),
    "soundboard_studio": HelpGuide(
        "Create native Discord Soundboard clips from phone recordings or audio files.",
        ("Open Soundboard Studio from Voice & Accessibility and press Upload, then attach up to three audio or video files in the pop-up — the pop-up only asks for the files. Your private review then appears in the channel: that is where you hear and edit each clip before publishing. (/dank upload → Soundboard Clip works too, and keeps its trim start parameter for anyone who already knows their numbers.)",
         "In the review, listen first: Listen to Source plays up to 30 seconds of the recording from your start point so you can find your cut by ear. Then move the segment start/length with the stepper buttons or type exact numbers — every change re-cuts the clip and posts a fresh preview of the new segment.",
         "Preview the exact segment, change its name, emoji or playback volume, then choose Publish Clip or Publish All; the Studio panel refreshes with the new sounds counted."),
        "Only sounds you explicitly publish are added to this server's native Soundboard.",
        "Upload requires Create Expressions. Editing and deleting server sounds require Manage Expressions. Discord limits each sound to 5.2 seconds and 512 KB."),
    "live_captions": HelpGuide(
        "Show speech as text in supported Discord voice sessions.",
        ("Open Live Captions and review whether captions are available on your server.",
         "Follow the displayed consent and channel selection steps to start a session.",
         "Check the live text output and use the session controls to stop when finished."),
        "Caption quality depends on voice audio and configured services.",
        "Follow the feature's consent requirements and do not assume captions are private DMs."),
    "voice_safety": HelpGuide(
        "Review optional consent-based voice moderation and its alerts.",
        ("Open AI Voice Safety and inspect its server status and monitored-chat settings.",
         "Set authorized channels, consent choices and where staff alerts should appear.",
         "Use the built-in diagnostic or controlled test path before depending on alerts."),
        "Voice monitoring applies only when configured and permitted.",
        "Do not assume it is recording or detecting voice until the live receiver is verified."),
    "temp_voice": HelpGuide(
        "Members who join one hub voice channel get their own temporary voice channel, which deletes itself when it empties.",
        ("Open Temporary Voice Channels from /dank home or search to see the hub and every temp channel live right now.",
         "Server managers: press Set Hub Channel and pick the voice channel members should join to create their channel.",
         "Members: join the hub and you are moved into your own channel. Its owner can rename it, set its user limit, and lock or unlock it from the panel; if the owner has left, someone still in the channel can claim it."),
        "Temp channels are tracked in the server settings, so a restart cleans up empty leftovers instead of stranding them; channels with people in them are kept.",
        "Only server managers can set the hub. Channel controls belong to each channel's owner (managers can help)."),
    "vc_callouts": HelpGuide(
        "A rotating pack of ready-made encouragement that gets people into voice chat, so nobody has to be the brave first join alone.",
        ("Open VC Callouts from /dank home or search to see the pack, where callouts post, and the two automatic nudges.",
         "Server managers: press Call the Crew to post the next callout right away, or pick a callout channel first with Set Callout Channel. Preview a Few shows samples without using any up.",
         "Server managers: switch on the Dead-VC nudge (posts when every voice channel has been empty for 2 hours straight while at least 5 members are online, at most once every 6 hours) or the Alone-in-VC nudge (a warm shout-out when someone has sat alone in voice for 5 minutes, at most once per person every 3 hours). Both start off."),
        "The pack rotates like a shuffled deck: every message is used once before any repeats. Callouts post in the picked channel, or the mod-log channel until one is picked.",
        "Callouts never ping @everyone or any member. A manager may pick ONE role that gets pinged; that is the only ping a callout can ever make. Only server managers can post callouts or change these settings."),
    "ticket_transcripts": HelpGuide(
        "Closing a ticket can save a transcript of it automatically — an HTML copy and a text copy kept on the bot, plus the files posted in a log channel you pick.",
        ("Open Ticket Transcripts from /dank home or search to see whether automatic transcripts are on and which log channel is picked.",
         "Server managers: press Turn On or Off to switch automatic transcripts on or off.",
         "Press Set Log Channel and pick the text channel transcripts should be posted in. This is the same transcript channel ticket setup uses. Clear Log Channel stops the posting — transcripts are still saved on the bot."),
        "Transcripts are saved when a ticket closes, using the same generator as the ticket delete flow. Saving is best-effort: a transcript problem never blocks a ticket from closing.",
        "Only server managers can change these settings. Transcripts hold the ticket's full message history, so pick a log channel only staff can read."),
    "status": HelpGuide(
        "See whether the bot is responding, run read-only health checks, set log destinations, and manage server counters.",
        ("Open Status, Logs & Stats and choose Bot Status to review the service state, runtime information and any warnings.",
         "Choose Diagnostics for read-only checks when a service is failing; diagnostics never change settings, and /dank diagnostics still opens it directly.",
         "Choose Logs & Activity to pick where join, leave and moderation records appear, and Server Stats to set up or repair member and ticket counters. /dank logs and /dank stats still open their section directly."),
        "A healthy gateway connection does not guarantee that every database or provider works, and counters reflect the bot's latest supported server data.",
        "Avoid routing sensitive moderation information to public channels, and never paste database passwords, tokens, or private URLs into Discord."),
    "my_member_setup": HelpGuide(
        "Your member home: finish server setup and manage your profile, pings and interest roles.",
        ("Open My Profile, Roles & Pings.",
         "Finish any setup sections still listed, then choose Confirm Choices so the checklist stays current.",
         "Choose Profile & Sig to edit how your profile appears, and Community/Pings to choose which activity and alert groups reach you."),
        "Your saved choices affect your member profile and only the optional notification roles you picked.",
        "Only server staff can change what counts as a required prerequisite, and mandatory server messages stay separate from optional pings."),
    "profile_tags": HelpGuide(
        "Choose from the server's available cosmetic or profile role options.",
        ("Open Profile Tags & Cosmetics.",
         "Select a category and the optional tags or roles you want.",
         "Confirm your choices and return to My Profile, Roles & Pings to see the result."),
        "Only server-approved options are offered.",
        "Protected and staff roles cannot be assigned through cosmetic selection."),
    "help": HelpGuide(
        "Learn how to use features without memorizing slash commands.",
        ("Choose a topic and tap a feature's Guide button.",
         "Read its steps, expected result and any important warning, then choose Open Feature.",
         "Use Find Help for specific questions or Browse Guides to find every supported tool."),
        "Help only explains features; actions happen inside their normal authorized screens."),
}


def validate_help_guides() -> tuple[str, ...]:
    known = {feature.key for feature in FEATURES}
    errors = []
    for key in sorted(known - HELP_GUIDES.keys()):
        errors.append(f"missing help guide: {key}")
    for key in sorted(HELP_GUIDES.keys() - known):
        errors.append(f"retired help destination: {key}")
    for key, guide in HELP_GUIDES.items():
        if not guide.purpose.strip() or not guide.outcome.strip():
            errors.append(f"{key}: explanation/outcome missing")
        if not (2 <= len(guide.steps) <= 4) or any(not step.strip() for step in guide.steps):
            errors.append(f"{key}: expected 2-4 actionable steps")
    return tuple(errors)


HELP_GUIDE_ERRORS = validate_help_guides()
if HELP_GUIDE_ERRORS:
    raise RuntimeError("Invalid Dank Shield help: " + "; ".join(HELP_GUIDE_ERRORS))


__all__ = ["HelpGuide", "HELP_GUIDES", "HELP_GUIDE_ERRORS", "validate_help_guides"]
