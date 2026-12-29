# Repro Pack — Server Stats Members counter off by one, Repair cannot fix it

## 1. Report
Owner, 2026-12-28 ~21:07 ET, The 420 Lobby (guild 1514374173517152418): pressed
**Repair Display** on the Server Stats display; the Members counter did not
change. Screenshot shows the stats channel reading "Members: 215" while the
Discord app header for the same server says 216 Members.

## 2. Steps
1. Open The 420 Lobby channel list; read the dank-shield-stats Members counter.
2. Compare with the server header member total.
3. Press Repair Display in the Server Stats center; re-read the counter.

## 3. Expected vs actual
- Expected: counter = real member total (216); Repair corrects a stale counter.
- Actual: counter stays 215 after Repair.

## 4. Evidence (measured live 2026-12-28 ~21:10 ET, parent chat, Discord REST with bot token)
- Member objects listed via GET /guilds/{id}/members pagination: **216**
- GET /guilds/{id}?with_counts=true → approximate_member_count: **215**
- Stats channel 1528831059905740860 name reads: **Members: 215**
- Code: `security_stats._guild_member_count()` returns `guild.member_count`
  whenever it is not None; the chunked member list is consulted only when
  `member_count` is None. discord.py maintains `member_count` incrementally
  from gateway events, so it can drift from the real list (a join/leave during
  one of today's many deploy restarts is the likely drift moment — INFERRED).
- Repair path: `ensure_security_stats_display()` rebuilds names from the same
  `_guild_member_count` source, so the computed name equals the existing name
  and the rename no-ops. The periodic refresh (9-minute throttle) uses the
  same source, so time cannot heal it either.

## 5. Reproduction result
REPRODUCED in tests: `test_member_count_uses_chunked_member_list_over_drifted_total`
in tests/test_security_stats_channels.py — a chunked guild fake with
member_count=215 and 216 member objects returns 215 pre-fix (expected 216);
the drift-the-other-way case (member_count=217, 216 objects) also returns the
drifted total pre-fix. Both pass post-fix.

## 6. Scope note
`_guild_member_count` is the single source for every member-count consumer in
security_stats.py (periodic refresh, ensure/Repair, join/leave refresh at
`_refresh_member_join_stats` via the shared live-count builder at line ~1038),
so fixing it there fixes all of them. No other counter uses this source.
