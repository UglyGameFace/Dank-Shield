# Repro Pack — Server Stats "not working for other servers" (2026-12-28)

## 1. Report
Owner: Dank Shield server stats work in The 420 Lobby but not in his other
servers (bot in 10 guilds). Surface: `stoney_verify/security_stats.py` display
(category of counter voice channels) + `commands_ext/public_server_stats.py`.

## 2. Live evidence (MEASURED, in-container read-only probes, 2026-12-28 ~20:20Z)
- The 420 Lobby (1514374173517152418): `security_stats_display_enabled=true`,
  category + 9 channel IDs saved; all 9 channels exist; names current —
  Members 216 = real member_count 216, Invites Blocked 7.49K = 7,491 stored,
  Spam Blocked 5 = 5 stored, Timeouts 4 = 4 stored. HEALTHY.
- The Loud House (1555682077276508300): a stats display EXISTS in Discord —
  category 1561805942788726834 (created 2026-10-19) with 9 counter voice
  channels — but guild config holds ONLY `security_stats_counts`
  (invites_blocked=1760). No enabled flag, no category ID, no channel IDs.
  Display is FROZEN at creation-era values: "members-29" vs real 48 members,
  "invites-blocked-0" vs 1,760 stored, ticket counters "n-a".
- Production code run in-container against that live state:
  `_find_owned_category(...) -> None`,
  `_looks_like_cached_stats_category(...) -> False`.
  The display's names are design-styled
  ("✦──── 🛡️ dank-shield-stats ────✦", "🛡️ | spamguard-online", …) and match
  none of the exact names/prefixes the ownership matcher accepts.
- Vibers Paradise: counts stored, never enabled, no display. Remaining 7
  guilds: no stats config keys, no display — never enabled (feature is opt-in;
  setup wizard has no stats step; enable lives in the Server Stats center).

## 3. Steps to reproduce
1. Guild with a design-styled stats display present in Discord but no saved
   stats IDs/enabled flag in config (Loud House state).
2. Call `_find_owned_category` / `_looks_like_cached_stats_category`, or press
   Enable Stats (which calls `ensure_security_stats_display`).
3. Expected: existing display is recognised, adopted, refreshed.
   Actual: matcher returns None/False; refresh refuses (not enabled);
   Enable would create a SECOND category and leave the frozen one orphaned.

## 4. Reproduction result
REPRODUCED — live (above) and in `tests/test_security_stats_orphan_adoption.py`
(fake guild using the exact live Loud House names + empty config).

## 5. Scope note
Same exact-name fragility exists in three places: `_find_owned_category`,
`_find_existing_stat_channel`, `_category_has_stats_evidence`, and
`_looks_like_cached_stats_category` (restart discovery). The fix adds one
tolerant (NFKC-folded, decoration-insensitive) matcher used by all of them.
Guilds that never enabled stats are out of scope for auto-adoption: adoption
happens on the owner's Enable Stats press, never silently.
