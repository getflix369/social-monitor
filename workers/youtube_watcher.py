"""Ultra-lightweight 5-minute YouTube RSS watcher & WebSub lease renewer.

Runs in ~2-4 seconds without importing Streamlit or heavy scrapers.
"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.database import init_db
from core.logging_config import get_logger
from scrapers.youtube_tracker import run_fast_youtube_rss_cycle

logger = get_logger("al_marsad.youtube_watcher")


def main() -> int:
    init_db()
    stats = run_fast_youtube_rss_cycle(send_alerts=True)
    logger.info(
        "YouTube fast RSS watch done | channels=%d | new=%d | saved=%d | alerted=%d | websub_renewed=%d",
        stats["channels_checked"],
        stats["new_videos"],
        stats["saved_db"],
        stats["alerted"],
        stats["websub_renewed"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
