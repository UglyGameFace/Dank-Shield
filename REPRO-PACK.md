# Repro pack — AntiNuke burst ticket-delete false ejection

## 1. Report
- Who/what: Dank Shield anti-nuke (self-action proof) self-ejected from The 420 Lobby and quarantined the guild.
- When: 2026-12-25 21:24:28 ET (detected_at epoch 1798251868).
- Where: repo UglyGameFace/Dank-Shield @ main ffb8185b (PR #991); surface: `stoney_verify/anti_nuke_self_action_runtime.py` + `anti_nuke_zero_damage_runtime.py`.
- Incident shape (Lobby audit log, read by parent): four DSA-marked staff ticket-channel deletions in 20s — 21:24:08 closed-0091, 21:24:16 closed-0094, 21:24:25 closed-0093, 21:24:28 closed-0088 (target 1585375308138160279). All were the bot's own legitimate ticket cleanup.

## 2. Steps (minimal, unit level)
1. Mint four `channel_delete` authorizations the way the HTTP proof patch does (`_authorize` + `_complete`), one per ticket channel.
2. Deliver each audit entry to `_audit_guard` — all four consume cleanly.
3. Deliver the last audit entry a second time (gateway replay/redelivery), OR deliver an entry whose request was cancelled after send (`_cancel`, the `asyncio.wait_for` timeout path used by the ticket delete flow), OR deliver the entry after the 120s pending TTL pruned the authorization.

## 3. Expected vs actual
- Expected: a genuine marker this process minted is never treated as an unknown actor; no ejection.
- Actual (pre-fix): the nonce has left `_PENDING` (consumed / cancelled / pruned), `_consume` returns False, `_provenance_diagnostics` reports marker_state="unknown", the zero-damage safety gate adds no blocker for "unknown", and the bot self-ejects (`guild.leave()` called) + quarantines.

## 4. Evidence
- Test file: `tests/test_antinuke_spent_marker_burst.py` (6 tests).
- Pre-fix run: 5 failed, 1 passed. The three ejection repros fail with `leave_calls == 1` and the log line "AntiNuke fail-closed self-ejection completed guild=7 action=channel_delete". The passing test is the gate-preservation control (forged, never-minted marker still ejects).
- Code evidence: `_PENDING` is nonce-keyed (no burst overwrite — ruled out); `_AUTH_TTL_SECONDS=120` prune, `_cancel()` on any BaseException in the guarded HTTP request, and one-time pop in `_consume()` are the three exits from `_PENDING`; none of them records that the nonce was ever genuine.

## 5. Reproduction result
REPRODUCED (unit level, deterministic). The exact sub-path that fired live on Dec 25 (replay vs cancel-after-send vs late arrival) cannot be distinguished from rotated-out live logs; all three share the one defect above and one fix.

## 6. Scope note
Same path covers every protected action type, not just channel_delete: any DSA-marked audit entry arriving after its authorization left `_PENDING` hits the same "unknown -> eject" fallthrough. Fix is in the shared self-action runtime; unknown (never-minted) markers keep the exact existing ejection behavior, and a spent marker reused on a different action/guild/target is a safety hold (zero-damage blocker), never trusted.
