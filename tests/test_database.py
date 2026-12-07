"""Database unit tests covering Phase 3 SQLite WAL, FTS5 search, and SQL pagination."""

import os
import tempfile
import time
import unittest

from core.database import (
    _ensure_schema_on_conn,
    _open_sqlite_conn,
    fetch_articles_paginated,
    search_articles_fts5,
)


class TestDatabasePerformanceAndFTS5(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_marsad.db")
        conn = _open_sqlite_conn(self.db_path)
        _ensure_schema_on_conn(conn)
        now = time.time()
        rows = [
            (
                "https://hespress.com/qada-1",
                "المجلس الأعلى للسلطة القضائية يصدر قراراً جديداً بالرباط",
                "الصحف",
                "هسبريس",
                "شؤون قضائية ومحاكم",
                "أصدر المجلس الأعلى للسلطة القضائية بالرباط مذكرة تنظيمية جديدة.",
                "نص الخبر الأول",
                "محايد",
                95,
                "2026-12-07 10:00",
                now - 100,
                now - 50,
                0,
                "",
                1,
                "جهة الرباط سلا القنيطرة",
                "الرباط",
                "المغرب",
            ),
            (
                "https://le360.ma/qada-2",
                "محكمة النقض تبت في ملف قانوني بارز بالدار البيضاء",
                "الصحف",
                "le360",
                "شؤون قضائية ومحاكم",
                "أصدرت محكمة النقض قراراً مبدئياً يهم المحاكم التجارية.",
                "نص الخبر الثاني",
                "محايد",
                92,
                "2026-12-07 09:00",
                now - 500,
                now - 400,
                0,
                "",
                1,
                "جهة الدار البيضاء سطات",
                "الدار البيضاء",
                "المغرب",
            ),
        ]
        conn.executemany(
            """
            INSERT INTO articles (
                url, title, platform, source_name, category, summary, raw_snippet,
                sentiment, relevance_score, pub_date, pub_timestamp, created_at,
                is_custom_target, image_url, telegram_sent, geo_region, geo_city, geo_country
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_wal_mode_enabled(self):
        conn = _open_sqlite_conn(self.db_path)
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        conn.close()
        self.assertEqual(mode.lower(), "wal")

    def test_fts5_search_matches_arabic_judicial_terms(self):
        hits = search_articles_fts5("محكمة النقض", db_path=self.db_path)
        self.assertEqual(len(hits), 1)
        self.assertIn("محكمة النقض", hits[0]["title"])

        hits_rabat = search_articles_fts5("الرباط", db_path=self.db_path)
        self.assertEqual(len(hits_rabat), 1)
        self.assertEqual(hits_rabat[0]["geo_city"], "الرباط")

    def test_sql_pagination(self):
        page1, total = fetch_articles_paginated(limit=1, offset=0, db_path=self.db_path)
        page2, total2 = fetch_articles_paginated(limit=1, offset=1, db_path=self.db_path)
        self.assertEqual(total, 2)
        self.assertEqual(total2, 2)
        self.assertEqual(len(page1), 1)
        self.assertEqual(len(page2), 1)
        self.assertNotEqual(page1[0]["url"], page2[0]["url"])


if __name__ == "__main__":
    unittest.main()
