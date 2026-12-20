"""CLI entrypoint for Garmin sync jobs.

Usage:
    python -m app.sync backfill                  # workouts (+ strength exercises)
    python -m app.sync backfill-sleep
    python -m app.sync backfill-daily-health
    python -m app.sync backfill-body-composition
    python -m app.sync backfill-longevity        # VO2max, fitness age, acute load
    python -m app.sync backfill-all              # every domain, workouts first

Authenticates with the Personal API key in ``GARMIN_PERSONAL_API_KEY``. If the
key is missing, expired or revoked, prints how to create a new one and
exits non-zero.
"""

import argparse
import sys

from app.db import SessionLocal
from app.garmin import NotAuthenticated, get_client
from app.sync.body_composition import backfill_body_composition
from app.sync.daily_health import backfill_daily_health
from app.sync.longevity import backfill_longevity
from app.sync.sleep import backfill_sleep
from app.sync.workouts import backfill_workouts

# command -> [(backfill function, label for the summary line)], run in order.
# Workouts precede longevity: the acute load is computed from them.
_COMMANDS = {
    "backfill": ("Full-history backfill of workouts and their strength exercises", [(backfill_workouts, "workouts")]),
    "backfill-sleep": ("Full-history backfill of sleep & recovery", [(backfill_sleep, "sleep days")]),
    "backfill-daily-health": ("Full-history backfill of all-day health", [(backfill_daily_health, "daily-health days")]),
    "backfill-body-composition": (
        "Full-history backfill of weigh-ins / body composition",
        [(backfill_body_composition, "weigh-in events")],
    ),
    "backfill-longevity": (
        "VO2max history, recent fitness age, and acute load recomputed from workouts",
        [(backfill_longevity, "longevity-marker days")],
    ),
    "backfill-all": (
        "Every domain, in scheduler order",
        [
            (backfill_workouts, "workouts"),
            (backfill_daily_health, "daily-health days"),
            (backfill_sleep, "sleep days"),
            (backfill_body_composition, "weigh-in events"),
            (backfill_longevity, "longevity-marker days"),
        ],
    ),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.sync")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, (help_text, _) in _COMMANDS.items():
        subparsers.add_parser(name, help=help_text)
    args = parser.parse_args(argv)

    try:
        client = get_client()
        client.check_auth()
    except NotAuthenticated as exc:
        print(str(exc), file=sys.stderr)
        return 1

    session = SessionLocal()
    try:
        for backfill_fn, label in _COMMANDS[args.command][1]:
            count = backfill_fn(session, client)
            print(f"Synced {count} {label}.")
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
