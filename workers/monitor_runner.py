"""Standalone headless monitoring & daily 21:00 Morocco-time report runner.

Designed for GitHub Actions / cron execution without importing Streamlit UI modules.
"""

from __future__ import annotations

import os
import sys

# Ensure project root is on sys.path when invoked as `python workers/monitor_runner.py`
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.database import init_db
from core.logging_config import get_logger
from services.pipeline import run_headless_background_cycle
from services.telegram_bot import (
    _process_pending_telegram_updates_once,
    check_and_run_scheduled_daily_report,
)

logger = get_logger("al_marsad.worker")


def main() -> int:
    logger.info("Starting headless monitoring cycle...")
    init_db()
    _process_pending_telegram_updates_once()
    added_count = run_headless_background_cycle()
    check_and_run_scheduled_daily_report()
    logger.info("Headless monitoring cycle completed. Added %d new items.", added_count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
