from __future__ import annotations

"""Explicit one-shot operator tool for the backups depth storage.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310006_backups_depth.sql`` — an additive
``ADD COLUMN IF NOT EXISTS`` plus a ``CREATE TABLE IF NOT EXISTS``, so
re-running it is idempotent — then verifies the column and table exist
and the backups service readiness check passes.

Rollback: see the migration file header.
"""

import argparse
from pathlib import Path

from stoney_verify.services.server_backup_service import backups_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310006_backups_depth.sql"
)


def storage_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select count(*) from information_schema.columns "
                "where table_schema='public' and table_name='dank_server_backups' "
                "and column_name='pinned'"
            )
            column = int(cursor.fetchone()[0] or 0)
            cursor.execute(
                "select count(*) from information_schema.tables "
                "where table_schema='public' and table_name='dank_member_role_snapshots'"
            )
            table = int(cursor.fetchone()[0] or 0)
    return column == 1 and table == 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield backups depth migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive backups depth schema (requires explicit operator approval)",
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
        verified = storage_present() and backups_ready_sync()
    except Exception as exc:
        print(f"Backups depth migration failed ({type(exc).__name__}).")
        return 1

    if not verified:
        print("Backups depth storage could not be verified.")
        return 1

    print("Backups depth storage exists and is verified (pinned column + role snapshots table).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
