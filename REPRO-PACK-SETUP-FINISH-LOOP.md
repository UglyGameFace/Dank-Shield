# Repro pack — setup-completion dead loop (2026-12-28)

## Report
Owner, The 420 Lobby (guild 1514374173517152418), mod-chat, 2026-12-28
~16:48–16:50 ET, after PR #1000 (merge 3bb7ca35): the home Check panel
says "⚠️ Some things need attention — Setup — Ready for real testing:
Test each enabled feature in Discord, then finish setup." with buttons
Start Guided Test / Home / Close, while the Setup Configuration Check
says PASSED. Owner: "still not correct and won't let me fix it."

## Live state (measured in-container, 2026-12-28 ~22:0xZ)
Lobby service state: choice=custom_setup, completed=False, tickets=True,
simple=False, voice=False, id=True, spam=True, logs=True.
`required_test_keys` for that state = (tickets, id_verify, spam_guard,
logs) — exactly **4** guided-test flows.

## Press history (bot log, measured)
All on setup message 1587225316370288641: 21:46:59 review:next →
21:47:05 guided_test:next → `dank_setup_test:mark` ×4 (21:47:10–21:47:17,
each acknowledged + edit_ok) → 21:47:20 `dank_setup_test:home` →
21:47:25 `dank_setup_home:check`. Feature-test views have no Home
button, so after mark #4 he was on the guided list view — all 4 flows
confirmed in that session, Finish Setup on screen — and pressed Setup
Home instead. No `dank_setup_test:finish` press exists anywhere in the
log, because no other surface ever offered it to him.

## Root cause (code, measured)
1. **Marks are volatile.** Guided-test confirmations live only in
   `public_setup_compact._TEST_SESSIONS`: in-memory, keyed by
   (guild, user, **message id**), 30-minute TTL, never persisted to
   guild config. Leaving that one ephemeral message (the home Check
   panel is a different message), a bot restart, or the TTL wipes them.
   The existing test `test_confirmation_cache_isolated_by_ephemeral_message`
   pins this as intended behaviour.
2. **Finish Setup exists on exactly one panel** — the guided list view
   (`GuidedTestView`/`CompactTestView`, custom_id
   `dank_setup_test:finish`, calling `compact._finish`). Neither the
   home Check setup item, the Setup home, nor the Configuration Check
   offers it.
3. **Home Check's setup route is mislabelled.** The attention item's
   button says "Start Guided Test" (setup_phase's primary action) but
   its feature_key is `setup_center`, so `_CheckFixButton` routes to
   the Setup home — not the guided test, and it never names which
   flows remain.
4. `setup_phase()` itself is correct and stays the single derivation
   (PR #997 rule): config complete + guided test unfinished =
   ready_for_testing. The Configuration Check "Passed" is a
   config/access verdict only; the disagreement is presentational —
   no surface states guided-test progress.

## Steps to reproduce (test-level)
1. Config/access fully passing, `setup_completed=False`, Lobby flow set.
2. Mark all 4 flows on one panel message (session reaches 4/4).
3. Leave the message / reopen the guided test from any other panel.
Expected: progress kept, Finish Setup offered on Check.
Actual (pre-fix): progress 0/4, Check still flags setup with a generic
item whose button routes to Setup home. No reachable resolver.

Reproduction result: **REPRODUCED** in
`tests/test_setup_finish_loop_20261228.py` (all tests fail pre-fix).

## Scope note
Same path serves every guild's guided test; the fix touches the
compact + guided setup layers, the home status loader, and the home
Check fix-button routing. No change to `setup_phase()` vocabulary, no
change to what the Configuration Check validates.
