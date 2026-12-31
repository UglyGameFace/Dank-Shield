from __future__ import annotations

"""VC Callout message pack: ready-made voice-chat encouragement.

Owner-directed (2026-12-31), in his words: people are afraid to be
the first one alone in VC, so VC stays dead; the messages should
make members feel at home, encourage them to join and tag others,
not be shy, be the one to start the party — "we're all shy hermit
crabs but we have each other, so we're never alone."

So Dank ships the words. Two sets:

* ``CALLOUT_MESSAGES`` — general callouts ("the voice chat is open,
  come start something"). They use ``{server}`` and ``{channel}``
  only, so they render safely with no member context: ``{channel}``
  becomes a voice-channel mention when the caller has one, and the
  plain words "voice chat" when it does not.
* ``ALONE_MESSAGES`` — the alone-in-VC subset. These are the ONLY
  templates that use ``{member}``, and they are drawn ONLY by the
  alone-in-VC nudge, which always has a member to name. Nothing else
  may draw from this set.

Every template is genuinely distinct — different wording, structure
and tone. No template puts an article or fixed word directly before
``{server}``, so names like "The 420 Lobby", "Gaming Hub" and
one-word names all render cleanly (no "The The", no dangling
article).

The non-repetition rule lives in
:mod:`stoney_verify.vc_callouts_service` (the shuffle-bag: every
message is used once before any can repeat). This module is only
the words.
"""

# General callouts — {server} and {channel} only, never {member}.
CALLOUT_MESSAGES: tuple[str, ...] = (
    "🎤 The floor is open in {server}! First one into {channel} starts the party — everyone else is just waiting for someone brave enough to go first. 💚",
    "🦀 Hermit crabs of {server}: your shell is cozy, but {channel} is cozier with you in it. Come sit with us — mic on or off, both are welcome.",
    "🔊 An empty voice chat isn't awkward — it's an invitation. Be the first one in {channel} and watch how fast {server} shows up.",
    "🌿 Nobody in {server} is a stranger — just a friend you haven't talked to in {channel} yet. Come say hi.",
    "🎮 Game night doesn't start itself. Hop into {channel}, tag a friend, and let's get {server} moving!",
    "💚 Feeling shy? Same. Half of {server} is shy too — that's exactly why nobody here judges. {channel} is a safe place to land.",
    "🎉 Every great night in {server} started with ONE person joining voice. Tonight that person could be you — {channel} is open.",
    "🛋️ Lurking counts. Seriously. You don't have to talk — just being in {channel} makes {server} feel alive. Come hang.",
    "📣 This is your sign. {channel} is open, {server} is home, and there's a seat saved for you.",
    "🌙 Quiet night in {server}? Not for long. One join is all it takes — be the spark in {channel} tonight.",
    "🤝 You don't need the perfect thing to say. Join {channel}, say 'hey', and let {server} do the rest.",
    "🎧 Mic off is fine. Camera off is fine. Just you, present, in {channel} — that's enough for {server}.",
    "💨 The first person in voice is never alone for long in {server}. Hop into {channel} and give it five minutes.",
    "🏠 {server} is a home, not a stage. No performing, no pressure — just your people in {channel} whenever you're ready.",
    "⭐ Confidence is built one join at a time. Click {channel}. That's the whole pep talk — {server} has the rest.",
    "🎲 Roll the dice and join {channel} — worst case, it's chill; best case, it's the best part of your day in {server}.",
    "🌊 Don't wait for the wave — be the wave. {channel} fills up fast once the first person from {server} dives in.",
    "🫶 To whoever is hovering over the join button right now: we see you, we want you here, and {channel} in {server} has room.",
    "🔥 Parties in {server} don't start at a scheduled time. They start the second someone joins {channel}. That's you. Go.",
    "🍕 Voice chat is better with snacks and friends. Grab both and meet {server} in {channel}.",
    "🎵 Even if you just want background company while you do your thing, {channel} is that place in {server}. No talking required.",
    "🌱 New here? Shy here? Been here forever? Doesn't matter — {channel} is for every member of {server}. Pull up a chair.",
    "💬 Text is nice, but voices are where {server} becomes a family. {channel} is open whenever you're ready to hear ours.",
    "🚀 Three, two, one… join {channel}. {server} is counting on its bravest hermit crab to start the party tonight. 🦀",
    "🌈 Somewhere in {server} right now, someone else is also waiting for someone else to join first. Break the tie — {channel}.",
    "☕ Cozy hours in {server}: low lights, good people, zero pressure. {channel} is open — come be cozy with us.",
)

# Alone-in-VC subset — the ONLY templates that use {member}. Drawn
# only by the alone-in-VC nudge, which always names a real member.
ALONE_MESSAGES: tuple[str, ...] = (
    "🎤 {member} is holding down {channel} in {server} all alone — and honestly? Respect. That's the hardest join there is. Go keep them company! 💚",
    "🦀 {member} came out of their shell and is chilling in {channel}. Hermit crabs of {server}, you know what to do — pile in!",
    "🔊 Party status in {server}: STARTED. {member} is in {channel} waiting for the rest of you. Don't leave them hanging!",
    "🌿 {member} started something in {channel} — the first voice of the night in {server}. Join them before they get too comfortable talking to themselves. 😄",
    "⭐ Look at {member}, braver than all of us, sitting in {channel} in {server}. Reward that courage — join them!",
    "🎉 {member} is in {channel} and the door is wide open. {server}, this is how the best nights start — one person, then everyone.",
    "💚 {member} showed up to {channel} in {server}. Showing up is the whole battle — meet them there.",
)


__all__ = ["ALONE_MESSAGES", "CALLOUT_MESSAGES"]
