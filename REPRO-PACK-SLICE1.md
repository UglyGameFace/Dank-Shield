# Repro pack — Slice 1: silent press gets no answer (menu spec §4.6 B6/B7)

1. **Report:** Owner, 2026-12-26: make Dank Shield's menu/button system
   production-ready and boringly simple; Slice 1 of the approved spec
   (~/workspace/dank-menu-audit-20261226/REPORT.md §4.8) is the safety
   net: press wrapper + plain-words error table + press→answer logging,
   no visual change. Historical instances of the failure class: born-dead
   panels (PR #990), presses that "did nothing" (Dec 18 Member Setup).
2. **Steps:** Drive a component interaction through the installed
   component runtime listener (`install_component_interaction_runtime`)
   with a view owner present in the store but a callback that never
   answers — exactly a silent handler / swallowed exception in
   production. Test: `tests/test_press_answer_slice1.py::
   test_silent_press_gets_plain_words_fallback_and_log_pair`.
3. **Expected vs actual (pre-fix):** Expected — the press visibly answers
   and a press→answer pair is logged. Actual on main `25fa3487` — the
   existing observer only wrote a rate-limited failure record; the
   interaction stayed unanswered (`response.done is False` — asserted
   failure in the pre-fix run), so the user saw Discord's failure banner
   or nothing.
4. **Evidence:** Pre-fix run of the new test file: 4 failed; the silent
   press test failed at `assert interaction.response.done is True`
   (`False is True`). Post-fix: the same file passes 4/4; the press is
   answered once, ephemerally, with the central table's `unanswered`
   text, and the pair is recorded (`outcome=fallback_sent`).
5. **Reproduction result:** REPRODUCED (pre-fix) / fixed (post-fix).
6. **Scope note:** The tracker sits in the one bot-level component
   runtime installed critically at startup (`stoney_verify/app.py`), so
   it covers every component/modal press that reaches this process —
   all View subclasses, the house picker, raw selects, dynamic items,
   and raw `on_interaction` listeners alike. Presses on panels posted by
   a *different* app copy never reach this process and remain out of
   reach of any in-process wrapper (audit finding R3; Slice 2 territory).
   Slash-command interactions are not tracked here; guarded commands
   already route through `run_guarded_interaction`, whose default
   wordings now come from the same error table.
