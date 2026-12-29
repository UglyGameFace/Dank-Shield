# Repro Pack — SpamGuard duplicate-only burst gets a full timeout

## 1. Report
- **Who/what:** Member `jason / supermossad` (1466969074524360767), The 420 Lobby,
  SpamGuard incident in #mod-log, 2026-12-29 03:21 EST.
- **Where:** `stoney_verify/spam_guard.py` — `handle_incoming_spam_message`
  burst decision → `_apply_mode_action` (configured mode `timeout`).
- **Owner verdict:** a link-free duplicate burst drawing a 60-minute timeout
  (plus the automatic voice disconnect a timeout causes) is too harsh.
  Owner-approved new behaviour (his tap, verbatim): "Soften it: duplicates
  alone = delete + warn; 60m timeout only on a repeat burst or links/invites".

## 2. Steps (minimal, replayed in tests)
1. Guild SpamGuard settings: mode=`timeout`, timeout_minutes=60,
   duplicate_threshold=2, window_seconds=10, cooldown_seconds=0 for the replay.
2. One member sends the same plain-text message 3 times in ONE channel
   (2 duplicates inside the window). No links, no invites, no @everyone.
3. Observe the action SpamGuard applies.

## 3. Expected vs actual
- **Expected (owner-approved):** first offence → burst messages deleted +
  a warn recorded (mod-log + member's warn record), NO timeout, NO voice
  disconnect. Configured timeout only on (a) a repeat duplicate burst by the
  same member inside 24h, or (b) any burst carrying invite links / blocked
  invites / URLs.
- **Actual (pre-fix):** trigger "same message repeated `2` times inside
  `10s`" → `_apply_mode_action` with configured mode → `timeout:60m`.
  Live evidence (mod-log embeds, owner screenshots 2026-12-29):
  Burst Stats messages=3, duplicates=2, invite_msgs=0, blocked_invites=0,
  url_msgs=0, channels=1; Action Taken `timeout:60m`; Deleted 3; the timeout
  also produced an audit `member_disconnect` (anti-nuke safety hold correctly
  blocked self-ejection on the unmatched marker — that part worked and is
  out of scope).

## 4. Evidence
- Live mod-log embeds quoted in the parent chat handoff (2026-12-29 03:21 EST
  incident; timeout until 04:21 EST, reason "Spam guard: probable spam burst").
- Code: duplicate rule at `spam_guard.py` ("same message repeated …") sets
  `fired_duplicate_rule`; enforcement goes straight to `_apply_mode_action`
  with the configured mode. No warn mode exists in `VALID_MODES`
  (log_only/delete_only/timeout/quarantine/kick/ban) and no first-offence
  softening exists for the duplicate rule (the only softening precedent is
  `single_message_enforcement_mode` for the single-message content rule).
- Tests: `tests/test_spam_guard_duplicate_burst_soften.py`
  - (i) jason replay → expects delete + `warn`, no timeout call.
  - (ii) same member, second duplicate burst inside 24h → expects timeout.
  - (iii) burst carrying an invite link, first offence → expects timeout
    immediately (no-regression guard; passes pre- and post-fix).

## 5. Reproduction result
REPRODUCED in tests pre-fix: (i) and (ii) fail — the handler applies
`timeout:60m` on the first duplicate-only burst. (iii) passes pre-fix
(invite bursts already time out; the fix must not change that).

## 6. Scope note
- Only the duplicate-only burst action selection changes. Every other
  trigger, threshold, risk-scoring input, cleanup selection, and the stats
  recording (`record_spam_guard_action`) keep their current behaviour; a
  softened burst still deletes and still counts toward Spam Blocked via the
  deleted-message count.
- `record_invite_shield_block` (invite-evidence path, duplicate_count=0)
  shares `_apply_mode_action` but never produces a duplicate-only burst;
  untouched.
- The escalation marker is the existing durable `warns` table (the same
  table mod-log history reads as "Prior warnings"), plus an in-process
  memory fallback so a database hiccup cannot lose a warn that was issued.
  Window: 24h — long enough to catch same-day repeat spam behaviour, short
  enough that a regular who goofed once is not on a hair trigger all week.
