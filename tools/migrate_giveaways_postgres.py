from __future__ import annotations

"""Explicit one-shot operator tool for the giveaway tables.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612300005_giveaways.sql`` — which only
creates ``public.dank_giveaways`` and ``public.dank_giveaway_entries``
with ``IF NOT EXISTS``, so re-running it is idempotent — then verifies
the tables through the giveaway service's own readiness check, which
also proves the bot database user holds SELECT/INSERT/UPDATE on them.

Rollback: ``DROP TABLE public.dank_giveaway_entries;``
          ``DROP TABLE public.dank_giveaways;``
"""

import argparse
from pathlib import Path

from stoney_verify.giveaway_service import giveaways_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612300005_giveaways.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield giveaways tables migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive giveaways schema (requires explicit operator approval)",
    )
    args = parser.parse_args()

    if not args.apply:
        print("No changes made. Pass --apply after explicit operator approval.")
        return 0

    sql = MIGRATION.read_text(encoding="utf-8")
    try:
        with _connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql)
        ready = giveaways_ready_sync()
    except Exception as exc:
        print(f"Giveaways migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Giveaway tables could not be verified (missing table or privileges).")
        return 1

    print("Giveaway tables exist and are verified (SELECT/INSERT/UPDATE).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
