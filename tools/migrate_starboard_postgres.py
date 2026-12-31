from __future__ import annotations

"""Explicit one-shot operator tool for the starboard mapping table.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612300004_starboard.sql`` — which only
creates ``public.dank_starboard_posts`` with ``IF NOT EXISTS``, so
re-running it is idempotent — then verifies the table through the
starboard service's own readiness check, which also proves the bot
database user holds SELECT/INSERT/UPDATE/DELETE on it.

Rollback: ``DROP TABLE public.dank_starboard_posts;``
"""

import argparse
from pathlib import Path

from stoney_verify.starboard_service import starboard_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612300004_starboard.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield starboard tables migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive starboard schema (requires explicit operator approval)",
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
        ready = starboard_ready_sync()
    except Exception as exc:
        print(f"Starboard migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Starboard table could not be verified (missing table or privileges).")
        return 1

    print("Starboard table exists and is verified (SELECT/INSERT/UPDATE/DELETE).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
