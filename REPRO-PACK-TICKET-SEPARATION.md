# Repro Pack — Ticket entry-point separation + slow-pick fallback + "nothing left undone"

Date: 2026-12-28. Repo: Dank-Shield at main `1141a528` (PR #999 merge).
Owner go-ahead to work in this fresh clone is on record (2026-12-28 ~15:47 ET).

## 1. Report

Owner, The 420 Lobby (guild 1514374173517152418), mod-chat, 2026-12-28
~15:19–15:20 ET, pressing the new PR #999 Fix It Here flow:

- Picking the "create ticket channel" is confusing: he has a normal support
  channel for tickets AND the verification channel also carries a
  create-ticket button. Nothing in the picker separates the two doors.
- Two of his picks produced the red fallback "❌ That press reached Dank
  Shield but nothing answered it. Nothing was changed." — both picks had
  in fact saved seconds later.
- After the fix list finished, the panel said "Last Step Finished: That
  was the last leftover. Nothing is left undone." on the same panel that
  listed two Access blockers and a "Next: Press Start Guided Test…" line
  contradicting its own "Do not start guided feature testing until the
  access check below is clean."

## 2. Steps (minimal)

1. /dank setup → Check Configuration → Fix It Here → Choose (closed-ticket
   folder) → pick a category; then Choose (ticket panel channel) → pick a
   channel.
2. Finish the fix list so `_open_health_check(saved_message="That was the
   last leftover…")` renders while configured targets still miss bot
   permissions.

## 3. Expected vs actual

- Expected: pickers label the 🎫 Support Ticket Panel slot and the ✅
  Verification slot as different doors, recommend the channel that already
  hosts each panel, demote the other door's channel, and never silently
  assign one channel to both. Picks acknowledge before the slow save.
  "Nothing left undone" only renders when access blockers are also empty.
- Actual: one generic "Ticket Panel Channel" pick with only name-based
  relevance; the pick handler saves config (slow) before ever
  acknowledging the interaction; the completion message is rendered
  verbatim alongside Access blockers and a Guided-Test Next line.

## 4. Evidence (live bot log, 2026-12-28 20:19Z, pulled by parent chat)

- `20:19:19Z` select `dank_setup_fix:pick:closed_ticket_folder:pick` →
  `CONFIG_DB_SLOW operation=upsert work_ms=1520` → `component remained
  unacknowledged after 2.5s` (DANK-A4992517) → `edit_ok 20:19:22Z`,
  press outcome `answered via late_race`. Pick DID save.
- `20:19:43Z` select `dank_setup_fix:pick:ticket_panel_channel:pick` →
  same pattern (DANK-DC117EBC), `press_answer outcome=fallback_sent`
  (the false "Nothing was changed" message) → `edit_ok 20:19:47Z`.
  Pick DID save.
- Owner screenshots 1–3 (15:19–15:20 ET) show the fallback text and the
  "Nothing is left undone" + Access blockers panel.

Code evidence at 1141a528:

- `setup_ui/public_setup_fixlist.py::SetupFixListView._choose.on_pick`
  calls `solid._save_config` (the slow upsert) and
  `collect_setup_leftovers` with NO prior defer/ack. The fast guided path
  (`public_setup_recommend._guided_save_existing_item`) defers first via
  `solid._safe_defer_update` — the pattern the fix list missed.
- `press_answer.PRESS_ERROR_TABLE["unanswered"]` asserts "Nothing was
  changed" even when the handler is merely late (late_race completions
  prove the assertion can be false).
- `public_contextual_permission_repair._contextual_open_health_check`
  computes access blockers from a SEPARATE audit
  (`contextual.audit_context`) that `collect_setup_leftovers` never sees,
  appends the caller's `saved_message` verbatim, and leaves the compact
  health embed's "Next: Press Start Guided Test…" field in place while
  its own description says not to start testing.
- Modelling audit: config keys are already distinct —
  `ticket_panel_channel_id`/`support_channel_id` (support panel, with
  `ticket_panel_message_id` persisted when the panel posts) vs
  `verify_channel_id`/`verification_channel_id` (verification channel,
  `basic_verify_panel_message_id` persisted). Downstream ticket creation
  routes off the panel that was pressed, so NO config migration is
  needed; the conflation lives in the setup/picker layer (generic label,
  no panel-location detection, `_configured_ticket_panel_channel` even
  falls back to `verify_channel_id`).

## 5. Reproduction result

REPRODUCED in tests (see `tests/test_ticket_entry_separation.py`, written
before the fix): browser candidates have no annotation/demote support,
slot signals do not exist, the fix-list pick records save-before-defer,
a same-channel pick saves silently, and the access-attention correction
helper does not exist.

## 6. Scope note

Same paths shared by: every `dank_setup_fix:pick:*` select (all
create_pick leftovers), the guided verification-channel browser, the
Setup Check render (contextual layer), and the press-answer fallback
table (all panels — wording only).
