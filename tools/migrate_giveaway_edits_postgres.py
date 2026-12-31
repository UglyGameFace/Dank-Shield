from __future__ import annotations

"""Explicit one-shot operator tool for the giveaway edit-history column.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310008_giveaway_edits.sql`` — additive
``ADD COLUMN IF NOT EXISTS`` only, so re-running it is idempotent — then
verifies the column exists on ``public.dank_giveaways`` and the giveaway
service readiness check still passes.

Rollback: see the migration file header (DROP COLUMN IF EXISTS).
"""

import argparse
from pathlib import Path

from stoney_verify.giveaway_service import giveaways_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310008_giveaway_edits.sql"
)

EXPECTED_COLUMNS = ("edit_history",)


def columns_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select column_name from information_schema.columns "
                "where table_schema='public' and table_name='dank_giveaways'"
            )
            present = {str(row[0]) for row in cursor.fetchall()}
    return all(name in present for name in EXPECTED_COLUMNS)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield giveaway edit-history column migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive giveaway edit-history schema (requires explicit operator approval)",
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
        verified = columns_present() and giveaways_ready_sync()
    except Exception as exc:
        print(f"Giveaway edit-history migration failed ({type(exc).__name__}).")
        return 1

    if not verified:
        print("Giveaway edit-history column could not be verified.")
        return 1

    print("Giveaway edit-history column exists and is verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
