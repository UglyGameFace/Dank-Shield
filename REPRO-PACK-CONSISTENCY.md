# Repro Pack — State consistency (home / Check / Setup), 2026-12-27

## Report
Owner pressed the new home's **Check** button in The 420 Lobby
(2026-12-27 ~01:44 ET) and screenshotted two panels, seconds apart, same
server, contradicting each other. His order: "we cannot have any
inconsistencies whatsoever!!!!!"

Screenshot evidence (owner's):
1. Check panel: "⚠️ Some things need attention — Needs attention:
   • Setup isn't finished yet." with a route button labelled
   "Finish setup". Also: "Button presses since the bot started:
   0 received • 0 answered • 0 answered by the safety fallback •
   0 could not be answered".
2. Pressing "Finish setup" opened the Setup panel: "🚀 Dank Shield
   Setup — Ready for real testing · 10/10 required — Enabled: Tickets ·
   ID/Web Verify · SpamGuard · Logs — Next: Test each enabled feature
   in Discord, then finish setup." Buttons include "Start Guided Test".
   There is NO "Finish setup" button on it.

## Inconsistencies

### A. State contradiction — two computations of "setup state"
- Check/home: `stoney_verify/commands_ext/public_home_status.py`
  `load_home_status` sets `setup_done = _truthy(cfg["setup_completed"])`
  (raw finished flag only) and `HomeStatus.attention` renders
  "Setup isn't finished yet." whenever the flag is false.
- Setup panel: `stoney_verify/setup_ui/public_setup_compact.py`
  `_main_payload` computes a 4-state machine from required-item
  progress (`_setup_progress` done/total) + the same flag: not started /
  N items left / "Ready for real testing" (all items done, flag false) /
  "Setup complete" (all items done, flag true).
- The Lobby is in "all items done, flag false": Setup says
  "Ready for real testing · 10/10", Check says "isn't finished yet".
  Both derive from the same config; they disagree because home/Check
  never look at progress.

### B. Broken fix-route — route label names a non-existent action
- `public_home_status.py` attention item for setup is hard-coded
  `("Setup isn't finished yet.", "setup_center", "Finish setup")`.
- The destination (Setup home, live presentation
  `GuidedSetupHomeView`) has no "Finish setup" control in this state;
  its primary action is "Start Guided Test" (the "Finish Setup" button
  exists only inside the guided-test panel after every test passes).
  The route label must be generated from the same state source as the
  Setup panel's own primary action.

### C. Press counters read 0 on the panel opened by a press
- Live logs (Discloud stoneyverify, 2026-12-27T06:44Z) prove the
  tracker DID record the owner's Check press:
  `press_answer outcome=received … custom_id='dank:home:check:v1'`
  then `outcome=answered` for the same trace, and the same pair for
  the follow-up `dank:home:check:fix:setup_center:v1` press.
- Yet the rendered Check embed showed 0/0/0/0. The tracker records
  "received" in the `on_interaction` listener
  (`interaction_guard.interaction_listener` → `press_answer.track_press`),
  while the Check embed is rendered inside the view callback
  (`_CheckButton.callback` → `_check_embed`). discord.py schedules the
  listener and the view callback as separate tasks with no ordering
  guarantee; the render won the race and read the counters before the
  listener's increment landed. Single bot process (one
  `python -u main.py` in the container), single module instance —
  ordering is the mechanism, proven by the log pair above.
- Fix direction: the Check render itself notes the press that opened
  it through the tracker (idempotent by trace id, so listener-first
  ordering does not double-count), and presents that press as answered
  — this panel IS its answer.

## Steps to reproduce (tests)
`tests/test_state_consistency_20261227.py`:
- A: `test_home_check_and_setup_panel_agree_for_lobby_state` —
  drives `load_home_status` (Lobby-shaped config + progress stubs) and
  the Setup panel `_main_payload` for the same state; asserts the home
  attention text carries the Setup panel's exact status label and
  next-step text.
- B: `test_check_route_label_names_a_real_setup_home_control` — for
  every non-complete setup phase, the Check route button's label must
  be one of the destination Setup home's real button labels.
- C: `test_check_panel_counts_the_press_that_opened_it` — drives the
  real Check button callback in callback-first order (the live race)
  and in listener-first order; the rendered counts must include the
  opening press exactly once in both orders.

## Expected vs actual (pre-fix)
- Expected: both panels name the same state and next step; the route
  button names the action the Setup panel actually offers; Check's
  counters include the press that opened Check.
- Actual (pre-fix): "isn't finished" vs "Ready for real testing";
  route promises "Finish setup", destination offers "Start Guided
  Test"; counters render 0 received on a panel opened by a press.

## Scope note
Same disease audited across every pair of surfaces stating the same
fact: setup completeness (home field, Check, Setup home, the shadowed
recommend builder, finish-confirmation texts), press counts, panel
counts, guild counts, protection state, feature enabled state,
anti-nuke enabled state, open-ticket counts, pending-verification
counts. Verdicts in the fix report.
