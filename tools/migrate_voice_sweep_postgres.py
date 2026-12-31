from __future__ import annotations

"""Explicit one-shot operator tool for the voice sweep storage.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310005_voice_sweep.sql`` — three
``CREATE TABLE IF NOT EXISTS`` statements, so re-running it is
idempotent — then verifies all three tables exist and both services'
readiness checks pass.

Rollback: see the migration file header.
"""

import argparse
from pathlib import Path

from stoney_verify.analytics_service import analytics_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310005_voice_sweep.sql"
)

TABLES = (
    "dank_analytics_voice_daily",
    "dank_leveling_weekly",
    "dank_leveling_weekly_posts",
)


def storage_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select table_name from information_schema.tables "
                "where table_schema='public' and table_name = any(%s)",
                (list(TABLES),),
            )
            found = {row[0] for row in cursor.fetchall()}
    return found == set(TABLES)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield voice sweep migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive voice sweep schema (requires explicit operator approval)",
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
        verified = storage_present() and analytics_ready_sync()
    except Exception as exc:
        print(f"Voice sweep migration failed ({type(exc).__name__}).")
        return 1

    if not verified:
        print("Voice sweep storage could not be verified.")
        return 1

    print("Voice sweep storage exists and is verified (voice daily + weekly gains + weekly posts).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
