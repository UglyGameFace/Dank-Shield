# Repro pack — Slice 2 construction gates (menu spec §4.6 B1–B5)

## 1. Report

Owner's failure history (Dec 2026): standing panels whose presses showed
"Interaction failed" with nothing in the logs. PR #990 root-caused one
class: Verify/Profile/Create Ticket views were constructed before the
event loop ran. In discord.py 2.7.1 such a view is born dead —
`__stopped is None`, `_dispatch_item` returns `None` for every press —
while still registering in the ViewStore, so health checks stayed green.
Slice 1 (PR #994) made every press answer. Slice 2 makes the
construction mistakes behind dead/stale panels fail loudly instead of
shipping silently. Surfaces: all persistent panels + the component
interaction runtime (`interaction_guard`).

## 2. Steps (minimal)

1. Construct any `discord.ui.View` subclass with `timeout=None` outside
   a running event loop; call `_dispatch_item` on one of its buttons.
2. Register two different persistent view classes claiming the same
   `(component_type, custom_id)` and inspect discord.py's ViewStore.
3. Press a same-app panel whose custom_id this build no longer
   registers (stale panel) and watch the fallback wording.
4. Introduce, in a synthetic package: a module-level `FooView()`, a sync
   `register()` that constructs a view and calls `add_view`, a raw
   `discord.ui.Select` subclass outside the picker module, and one
   literal custom_id defined in two files.

## 3. Expected vs actual (pre-fix, at main 487c58da)

- (1) Expected: the press dispatches. Actual: `_dispatch_item` returns
  `None`; no callback, no error, no log. REPRODUCED empirically in this
  environment (discord.py 2.7.1): outside-loop view → `__stopped None`,
  dispatch `None`; inside-loop view → live future, dispatch returns a
  Task. Pinned as `test_born_dead_hazard_is_real`.
- (2) Expected: a loud collision signal. Actual: no check existed; the
  later registration silently shadows the earlier one.
- (3) Expected: plain-words stale-panel recovery. Actual: the Slice 1
  tracker answered with the generic `unanswered` wording; nothing
  distinguished "handler silent" from "this build has no owner for that
  panel at all".
- (4) Expected: a CI gate fires. Actual: no gate existed
  (`stoney_verify/construction_gates.py` absent at 487c58da); panel
  correctness was enforced by construction discipline + 122 runtime
  `startup_guards/` patches (audit R1).

## 4. Evidence

- Hazard probe (this machine, venv discord.py 2.7.1): outside-loop
  construction → `stopped: None`, `dispatch: None`; inside-loop →
  pending future, dispatch Task. Same assertions in
  `tests/test_construction_gates_slice2.py::test_born_dead_hazard_is_real`.
- Static measurement of the real package at 487c58da (AST scans,
  2026-12-26): 0 import-time View constructions; 9 sync functions that
  construct a View + call add_view in their own body, every one measured
  to be called only from async contexts (allow-listed with callers in
  `construction_gates.SYNC_REGISTRAR_ALLOWLIST`); 2 raw-select
  constructions outside the picker module, both documented exceptions
  (modal-internal select in `member_role_browser_actions.build_duration_select`;
  disabled preview placeholder in `embed_studio_ui.StudioReviewView`);
  23 literal custom_ids defined in >1 file, all in the reviewed legacy
  categories (startup-guard replacements, compat shims, recovery
  duplicate, verify duplicates in transcripts.py).
- Post-fix tests: `tests/test_construction_gates_slice2.py` — synthetic
  trees prove each gate fires on a violation and stays silent on the
  clean pattern; the real-package ratchet proves the current tree
  passes with exactly the measured inventories; runtime tests prove
  duplicate detection, the boot self-test, and the stale-panel wording
  split (unowned → `panel_expired`, owned-but-silent → `unanswered`).

## 5. Reproduction result

REPRODUCED (hazard + missing gates at 487c58da). Post-fix: all Slice 2
tests pass; see the PR for the full run.

## 6. Scope note

Same paths shared: every persistent panel family (Verify, Tickets,
Profile, Share, LFG, Cheers, Voice Safety, Seasonal, Spam, Prison,
Stoners, Member notices) registers through the patterns the gates scan;
the boot self-test covers whatever `bot.persistent_views` holds at
ready time, regardless of family. Presses on panels posted by a
DIFFERENT APP COPY never reach this process and are out of scope for
the stale-panel wording (audit R3) — nothing here claims otherwise.
