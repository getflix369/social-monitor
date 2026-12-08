"""Ultra-lightweight 5-minute YouTube RSS watcher + instant Gemini video reports
+ automatic 22:00 Morocco-time daily YouTube digest.
"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.database import init_db
from core.logging_config import get_logger
from scrapers.youtube_tracker import (
    check_and_send_youtube_daily_22h_report,
    run_fast_youtube_rss_cycle,
)

logger = get_logger("al_marsad.youtube_watcher")


def main() -> int:
    init_db()
    stats = run_fast_youtube_rss_cycle(send_alerts=True, enrich_with_ai=True)
    force_daily = os.environ.get("FORCE_DAILY_YT_REPORT", "0").strip().lower() in ("1", "true", "yes")
    daily_sent = check_and_send_youtube_daily_22h_report(force=force_daily)
    logger.info(
        "YouTube fast RSS watch done | channels=%d | new=%d | saved=%d | alerted=%d | daily_22h_sent=%s | websub_renewed=%d",
        stats["channels_checked"],
        stats["new_videos"],
        stats["saved_db"],
        stats["alerted"],
        daily_sent,
        stats["websub_renewed"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
