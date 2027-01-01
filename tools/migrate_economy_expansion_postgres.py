from __future__ import annotations

"""Explicit one-shot operator tool for the economy expansion columns.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202701010001_economy_expansion.sql`` — which only
ADDs ``last_weekly_day`` / ``last_work_at`` to
``public.dank_economy_balances`` and ``description`` / ``stock`` to
``public.dank_economy_store_items``, all ``IF NOT EXISTS`` with defaults
that preserve existing rows, so re-running it is idempotent — then
verifies the columns exist.

Rollback: ALTER TABLE public.dank_economy_balances
            DROP COLUMN IF EXISTS last_weekly_day,
            DROP COLUMN IF EXISTS last_work_at;
          ALTER TABLE public.dank_economy_store_items
            DROP COLUMN IF EXISTS description,
            DROP COLUMN IF EXISTS stock;
"""

import argparse
from pathlib import Path

from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202701010001_economy_expansion.sql"
)

EXPECTED = {
    "dank_economy_balances": {"last_weekly_day", "last_work_at"},
    "dank_economy_store_items": {"description", "stock"},
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield economy expansion columns"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive economy expansion (requires explicit operator approval)",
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
                cursor.execute(
                    "select table_name, column_name from information_schema.columns "
                    "where table_schema='public' and table_name = any(%s)",
                    (list(EXPECTED),),
                )
                found: dict[str, set[str]] = {}
                for table_name, column_name in cursor.fetchall():
                    found.setdefault(str(table_name), set()).add(str(column_name))
    except Exception as exc:
        print(f"Economy expansion migration failed ({type(exc).__name__}).")
        return 1

    missing = {
        table: sorted(cols - found.get(table, set()))
        for table, cols in EXPECTED.items()
        if not cols <= found.get(table, set())
    }
    if missing:
        print(f"Economy expansion columns could not be verified: {missing}.")
        return 1

    print("Economy expansion columns exist and are verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
