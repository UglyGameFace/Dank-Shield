from __future__ import annotations

"""Explicit one-shot operator tool for the historical analytics tables.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612300003_historical_analytics.sql`` — which only
creates ``public.dank_analytics_events``, ``public.dank_analytics_daily``
and ``public.dank_analytics_hourly`` with ``IF NOT EXISTS``, so re-running
it is idempotent — then verifies the tables through the analytics
service's own readiness check, which also proves the bot database user
holds SELECT/INSERT/UPDATE/DELETE on them.

Rollback: ``DROP TABLE public.dank_analytics_hourly;``
          ``DROP TABLE public.dank_analytics_daily;``
          ``DROP TABLE public.dank_analytics_events;``
"""

import argparse
from pathlib import Path

from stoney_verify.analytics_service import analytics_ready_sync
from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612300003_historical_analytics.sql"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield historical analytics tables migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive historical analytics schema (requires explicit operator approval)",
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
        ready = analytics_ready_sync()
    except Exception as exc:
        print(f"Historical analytics migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Historical analytics tables could not be verified (missing tables or privileges).")
        return 1

    print("Historical analytics tables exist and are verified (SELECT/INSERT/UPDATE/DELETE).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
