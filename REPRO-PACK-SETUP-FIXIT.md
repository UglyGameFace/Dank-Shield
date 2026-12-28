# Repro pack — Setup/Check leftovers have no inline fix + picker paging pain (2026-12-28)

1. Report: owner, 2026-12-28 ~14:01 ET, screenshot from The 420 Lobby
   #mod-chat (1:56 PM): "✅ Configuration Check Passed" panel whose
   "Optional later" field shows 2 items plus "…and 2 more", with NO button
   that fixes any of them; the only forward action is "Start Guided Test".
   Owner: setup "still leaves things undone without the user being able to
   fix it right then and there with a button" and pickers should "always
   choose the most relevant options first" instead of paging 6–7 pages.
2. Steps: /dank setup → Check Configuration on a guild with Tickets +
   Simple Verify on and the optional ticket items unset.
3. Expected: every named leftover is visible with a button on the same
   panel that fixes it there (auto-create with a safe default, or an
   in-place picker for exactly that item), or an explicit recorded
   "Skip for now"; owner-only items say exactly that. Pickers open with
   the current value / best match first.
   Actual (code audit, all measured in source at f8b6e57a):
   - `setup_ui/public_setup_compact.py::_health_embed` copies the original
     health embed's "Optional Later" field through `_trim_lines(warnings, 2)`
     → 2 lines + "…and N more"; the review view on that panel
     (CompactReviewView/GuidedReviewView + contextual repair button) has no
     control for any optional item.
   - `setup_ui/public_setup_compact.py::_main_payload` does the same to
     "Needs attention" (`_trim_lines(issues, 2)`).
   - The contextual health check truncates access blockers to 4 lines.
4. Evidence: enumerated leftover inventory below — every warning/blocker
   string the health builder can emit, with its current inline action.
   New tests in tests/test_setup_fixlist_behavior.py +
   tests/test_picker_relevance_order.py fail pre-fix (see run log in the
   PR body).
5. Result: REPRODUCED (code-level; owner's screenshot is the live proof).
6. Scope: Setup Home / Setup Check / Setup Review surfaces and the house
   picker framework (DankPickerView / DankMultiPickerView /
   DankPagedPickerView / guild resource browser / setup wizard pickers).
   Native Discord entity selects (DankChannelSelect/DankRoleSelect) are
   ordered by Discord itself and cannot be reordered — documented, not
   changed.

## Enumerated leftovers (health builder, public_setup_recommend.py)

Warnings ("Optional Later"):
- W1 closed_ticket_folder — tickets on, no ticket_archive_category_id
- W2 transcript_channel — tickets on, no transcripts_channel_id
- W3 ticket_panel_channel — tickets on, no ticket_panel_channel_id/support_channel_id
- W4 ticket_choices_unchecked — ticket category load raised (transient)
- W5 waiting_role — verify on, no unverified_role_id
- W6 stale_control_role — saved setup-admin role id no longer resolves

Blockers ("Fix These First") — previously reachable only one-at-a-time
through the guided "Fix Next Required Item" route:
- B1 setup_type (no setup_choice), B2 services (no feature on),
  B3 permissions (bot missing guild permissions — owner-only),
  B4 ticket_staff_role, B5 ticket_folder, B6 ticket_choices (none/error),
  B7 verification_channel, B8 verified_role, B9 voice_verify_channel,
  B10 voice_verify_staff_channel, B11 id_not_entitled (plan change),
  B12 modlog_channel

Access blockers (contextual repair layer): configured-target permission
failures already have the same-screen repair button; server-level
Manage Roles/Channels/Messages prerequisites are owner-only and were
only named in text.

## Bonus defect found during the audit (same surface, in scope)

`public_setup_recommend._guided_configured_role/_guided_configured_channel`
call `_cfg_snowflake`, which was never defined or imported in that module
(verified: hasattr == False after the full runtime import, and a direct
call raised `NameError: name '_cfg_snowflake' is not defined`). Every
guided "Create for me" press — the existing auto-fix path — crashed the
same way. Fixed by defining `_cfg_snowflake` in the module with the same
semantics as public_setup_group's; pinned by
test_guided_create_exact_item_no_longer_raises_name_error.
