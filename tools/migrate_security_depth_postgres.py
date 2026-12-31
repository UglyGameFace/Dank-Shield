from __future__ import annotations

"""Explicit one-shot operator tool for the security depth storage.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310007_security_depth.sql`` — a single
``CREATE TABLE IF NOT EXISTS``, so re-running it is idempotent — then
verifies the table exists and the quarantine readiness check passes.

Rollback: drop table public.dank_quarantine_role_saves;
"""

import argparse
from pathlib import Path

from stoney_verify.services.security_depth_service import quarantine_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310007_security_depth.sql"
)


def storage_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select count(*) from information_schema.tables "
                "where table_schema='public' and table_name='dank_quarantine_role_saves'"
            )
            return int(cursor.fetchone()[0] or 0) == 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify only; do not apply")
    args = parser.parse_args()
    if not args.check:
        sql = MIGRATION.read_text(encoding="utf-8")
        with _connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql)
            connection.commit()
    present = storage_present()
    ready = quarantine_ready_sync()
    print(f"table present: {present}; quarantine_ready_sync: {ready}")
    return 0 if present and ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
