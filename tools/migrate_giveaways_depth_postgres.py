from __future__ import annotations

"""Explicit one-shot operator tool for the giveaways depth columns.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310003_giveaways_depth.sql`` — additive
``ADD COLUMN IF NOT EXISTS`` only, so re-running it is idempotent — then
verifies the columns exist on ``public.dank_giveaways`` and the giveaway
service readiness check still passes.

Rollback: see the migration file header (DROP COLUMN IF EXISTS list).
"""

import argparse
from pathlib import Path

from stoney_verify.giveaway_service import giveaways_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310003_giveaways_depth.sql"
)

EXPECTED_COLUMNS = (
    "ignored_role_ids", "bonus_entries", "winner_role_id",
    "dm_winners", "starts_at", "min_level",
)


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
        description="Apply the Dank Shield giveaways depth columns migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive giveaways depth schema (requires explicit operator approval)",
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
        print(f"Giveaways depth migration failed ({type(exc).__name__}).")
        return 1

    if not verified:
        print("Giveaways depth columns could not be verified.")
        return 1

    print("Giveaways depth columns exist and are verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
