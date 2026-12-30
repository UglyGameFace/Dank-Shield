from __future__ import annotations

"""Explicit one-shot operator tool for the server structure backups table.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202611180002_server_backups.sql`` — which only creates
``public.dank_server_backups`` (plus its guild/created index) with
``IF NOT EXISTS``, so re-running it is idempotent — then verifies the table
through the backup service's own readiness check, which also proves the bot
database user holds SELECT/INSERT/UPDATE/DELETE on it.

Rollback: ``DROP TABLE public.dank_server_backups``.
"""

import argparse
from pathlib import Path

from stoney_verify.services.server_backup_service import backups_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202611180002_server_backups.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield server structure backups table migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive server backups schema (requires explicit operator approval)",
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
        ready = backups_ready_sync()
    except Exception as exc:
        # Keep credentials and DSN out of logs even when psycopg includes them
        # in its exception details.
        print(f"Server backups migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Server backups table could not be verified (missing table or privileges).")
        return 1

    print("Server backups table exists and is verified (SELECT/INSERT/UPDATE/DELETE).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
