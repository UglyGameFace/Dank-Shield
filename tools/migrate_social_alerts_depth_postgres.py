from __future__ import annotations

"""Explicit one-shot operator tool for the social alerts depth columns.

Never called on bot startup. Run via an approved private-network deployment
command after explicit operator approval. Applies
``postgres/migrations/202612310001_social_alerts_depth.sql`` — additive
``ADD COLUMN IF NOT EXISTS`` only, so re-running it is idempotent — then
verifies the columns exist on ``public.dank_social_follows``.

Rollback: see the migration file header (DROP COLUMN IF EXISTS list).
"""

import argparse
from pathlib import Path

from stoney_verify.verification_reminder_postgres import _connect

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "postgres/migrations/202612310001_social_alerts_depth.sql"
)

EXPECTED_COLUMNS = (
    "alert_template", "ping_role_id", "keywords", "twitch_end_mode",
    "live_message_id", "live_channel_id", "live_stream_id", "live_title",
)


def columns_present() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "select column_name from information_schema.columns "
                "where table_schema='public' and table_name='dank_social_follows'"
            )
            present = {str(row[0]) for row in cursor.fetchall()}
    return all(name in present for name in EXPECTED_COLUMNS)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the Dank Shield social alerts depth columns migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the additive social alerts depth schema (requires explicit operator approval)",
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
        ready = columns_present()
    except Exception as exc:
        print(f"Social alerts depth migration failed ({type(exc).__name__}).")
        return 1

    if not ready:
        print("Social alerts depth columns could not be verified.")
        return 1

    print("Social alerts depth columns exist and are verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
