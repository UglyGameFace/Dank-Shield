# Repro Pack — Slice 3: the new home panel (menu spec §4.1)

1. **Report:** The old `/dank home` had two faces: members got a 6-control
   section picker; staff got up to 13 controls (4 task buttons + up to 4
   dynamic "attention" buttons that moved the layout + section picker +
   Find/Directory/Help/New & Updated/Close). Changing one setting took
   4–5 presses (audit REPORT.md §1.3, §3 S1/S4). Spec §4.1 requires ONE
   home, same for everyone, max 10 controls, attention as text.
2. **Steps:** Construct `CompactDankHomeView` for a member and for staff
   (with a status carrying attention items) on pre-slice main
   `65d89e4c` and compare layouts.
3. **Expected vs actual (pre-fix):** Expected — identical layout, ≤10
   controls, attention as text. Actual — member home had 6 controls with
   no Tickets/Verify/Roles buttons; staff home had up to 13 controls and
   its control set changed with the attention list
   (`dank:home:attention:*` buttons). No Check panel existed at all.
4. **Evidence:** `tests/test_home_slice3.py` encodes the spec contract —
   on pre-slice code the layout tests fail by construction (the spec
   labels/ids do not exist); post-fix all 13 pass. Existing home tests
   were updated to the new contract (test_staff_home_runtime,
   test_navigation_registry_runtime, test_command_ux_024_surface,
   test_picker_slice2_migration,
   test_component_lifecycle_runtime_policy).
5. **Reproduction result:** REPRODUCED (structural — the spec panel did
   not exist; the two-face layout is quoted from the pre-slice code in
   §1.3 of the audit report and from the pre-slice tests themselves).
6. **Scope note:** every caller of `CompactDankHomeView` /
   `open_compact_dank_home` shares this path (hub compat entry, lifecycle
   recovery, stale-menu recovery). Centres behind the buttons are
   unchanged in this slice (Slice 4); the setup wizard is Slice 5.

## PR review note (per BUG-REPRO-AND-PR-REVIEWER contract)

- **RISK:** the home is the highest-traffic panel in the bot; a wrong
  route or a dead button here is what members see first. Mitigation:
  every home button has a press-path test; routed keys are asserted
  against the canonical registry; Slice 1's press tracker remains the
  safety net for any path these tests miss.
- **FLAGS:** no raw selects added (house picker untouched); all new
  labels ≤20 chars; no permission/cooldown changes (staff gating reuses
  the existing `_home_viewer_is_staff` + each centre's own checks); no
  env/schema/data writes — the Check panel is read-only over the already
  shipped in-memory status surfaces.
- **Description vs diff:** the diff changes the home view/embed, adds
  the minimal Check panel, updates the tests that pinned the old home,
  and adds this pack. Nothing else.
- **CI:** full suite + PR check runs read directly before merge.
- **Live verify:** in-container HEAD == merge SHA, boot gates
  blockers=0, guilds=10. Rollback = `65d89e4c3fee75978c64b38c755af7be9dde3764`.
- **Owner press still owed:** dispatch replay is NOT the proof. The
  owner must press the new home for real (see completion report).
