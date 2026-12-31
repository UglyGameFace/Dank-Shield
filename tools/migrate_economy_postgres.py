from __future__ import annotations

"""Explicit one-shot operator tool for the economy tables.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612300006_economy.sql`` — which only
creates ``public.dank_economy_balances``,
``public.dank_economy_store_items``, and ``public.dank_economy_audit``
with ``IF NOT EXISTS``, so re-running it is idempotent — then verifies
the tables through the economy service's own readiness check, which
also proves the bot database user holds the needed privileges.

Rollback: ``DROP TABLE public.dank_economy_audit;``
          ``DROP TABLE public.dank_economy_store_items;``
          ``DROP TABLE public.dank_economy_balances;``
"""

import argparse
from pathlib import Path

from stoney_verify.economy_service import economy_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612300006_economy.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield economy tables migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive economy schema (requires explicit operator approval)",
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
        ready = economy_ready_sync()
    except Exception as exc:
        print(f"Economy migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Economy tables could not be verified (missing table or privileges).")
        return 1

    print("Economy tables exist and are verified (balances/items/audit privileges).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
