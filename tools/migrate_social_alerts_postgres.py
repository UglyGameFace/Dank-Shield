from __future__ import annotations

"""Explicit one-shot operator tool for the social / stream alerts tables.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612300002_social_alerts.sql`` — which only creates
``public.dank_social_follows`` and ``public.dank_social_seen_items`` with
``IF NOT EXISTS``, so re-running it is idempotent — then verifies the tables
through the social alerts service's own readiness check, which also proves
the bot database user holds SELECT/INSERT/UPDATE/DELETE on them.

Rollback: ``DROP TABLE public.dank_social_seen_items;``
          ``DROP TABLE public.dank_social_follows;``
"""

import argparse
from pathlib import Path

from stoney_verify.social_alerts_service import social_alerts_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612300002_social_alerts.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield social alerts tables migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive social alerts schema (requires explicit operator approval)",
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
        ready = social_alerts_ready_sync()
    except Exception as exc:
        print(f"Social alerts migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Social alerts tables could not be verified (missing tables or privileges).")
        return 1

    print("Social alerts tables exist and are verified (SELECT/INSERT/UPDATE/DELETE).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
