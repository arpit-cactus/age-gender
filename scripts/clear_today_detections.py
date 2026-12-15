#!/usr/bin/env python3
"""
Removes all detection / count events recorded today (local date) from the database.

Usage:
    PYTHONPATH=. backend/.venv/bin/python scripts/clear_today_detections.py
    PYTHONPATH=. backend/.venv/bin/python scripts/clear_today_detections.py --dry-run
    PYTHONPATH=. backend/.venv/bin/python scripts/clear_today_detections.py --camera-id 2
"""

import argparse
import os
import sys
from datetime import datetime, time as dt_time, timedelta, timezone

# Ensure repo root is on sys.path when invoked directly
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from backend.app.database import SessionLocal
from backend.app.models import CountEvent


def get_today_utc_range() -> tuple[datetime, datetime]:
    """Returns [start_utc, end_utc) corresponding to today's local calendar date."""
    local_tz = datetime.now().astimezone().tzinfo
    today_local = datetime.now(local_tz).date()
    start_local = datetime.combine(today_local, dt_time.min, tzinfo=local_tz)
    end_local = start_local + timedelta(days=1)
    # CountEvent.event_time is stored as naive UTC DateTime
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def clear_today_detections(camera_id: int | None = None, dry_run: bool = False) -> int:
    """Deletes today's CountEvent rows (optionally filtered by camera_id) and returns count."""
    start_utc, end_utc = get_today_utc_range()
    db = SessionLocal()
    try:
        query = db.query(CountEvent).filter(
            CountEvent.event_time >= start_utc,
            CountEvent.event_time < end_utc,
        )
        if camera_id is not None:
            query = query.filter(CountEvent.camera_id == camera_id)

        count = query.count()
        if dry_run:
            print(f"[DRY RUN] Found {count} detection(s) for today ({start_utc} to {end_utc} UTC).")
            return count

        deleted = query.delete(synchronize_session=False)
        db.commit()
        print(f"Deleted {deleted} detection(s) for today ({start_utc} to {end_utc} UTC).")
        return deleted
    except Exception as exc:
        db.rollback()
        print(f"Failed to delete today's detections: {exc}", file=sys.stderr)
        raise
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description="Remove today's detections from the database.")
    parser.add_argument("--camera-id", type=int, default=None, help="Only delete detections for this camera ID")
    parser.add_argument("--dry-run", action="store_true", help="Show how many rows would be deleted without deleting")
    args = parser.parse_args()

    clear_today_detections(camera_id=args.camera_id, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
