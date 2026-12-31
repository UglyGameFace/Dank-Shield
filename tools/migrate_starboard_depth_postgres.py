from __future__ import annotations

"""Explicit one-shot operator tool for the starboard depth column.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310002_starboard_depth.sql`` — an additive
``ADD COLUMN IF NOT EXISTS`` only, so re-running it is idempotent — then
verifies the column exists on ``public.dank_starboard_posts`` and the
starboard service readiness check still passes.

Rollback: ``ALTER TABLE public.dank_starboard_posts DROP COLUMN IF EXISTS author_id;``
"""

import argparse
from pathlib import Path

from stoney_verify.starboard_service import starboard_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310002_starboard_depth.sql"
)

EXPECTED_COLUMNS = ("author_id",)


def columns_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select column_name from information_schema.columns "
                "where table_schema='public' and table_name='dank_starboard_posts'"
            )
            present = {str(row[0]) for row in cursor.fetchall()}
    return all(name in present for name in EXPECTED_COLUMNS)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield starboard depth column migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive starboard depth schema (requires explicit operator approval)",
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
        verified = columns_present() and starboard_ready_sync()
    except Exception as exc:
        print(f"Starboard depth migration failed ({type(exc).__name__}).")
        return 1

    if not verified:
        print("Starboard depth column could not be verified.")
        return 1

    print("Starboard depth column exists and is verified (author_id).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
