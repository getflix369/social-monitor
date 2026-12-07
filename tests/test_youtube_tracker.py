"""Unit tests for the hybrid YouTube channel tracker (RSS Atom parsing, ownership, anti-spam)."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scrapers import youtube_tracker as yt


def _build_atom_xml(channel_id: str, entries: list[tuple[str, str, str, str]]) -> bytes:
    """Build a YouTube Atom XML feed where each entry is (video_id, entry_channel_id, title, iso_date)."""
    blocks = []
    for vid, ecid, title, pub in entries:
        blocks.append(f"""
        <entry>
            <id>yt:video:{vid}</id>
            <yt:videoId>{vid}</yt:videoId>
            <yt:channelId>{ecid}</yt:channelId>
            <title>{title}</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/>
            <author><name>قناة المرصد الرسمي</name></author>
            <published>{pub}</published>
            <media:group>
                <media:thumbnail url="https://i.ytimg.com/vi/{vid}/hqdefault.jpg"/>
                <media:description>تغطية قضائية رسمية حول {title}</media:description>
            </media:group>
        </entry>
        """)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
          xmlns:media="http://search.yahoo.com/mrss/"
          xmlns="http://www.w3.org/2005/Atom">
        <title>قناة المرصد الرسمي</title>
        {''.join(blocks)}
    </feed>"""
    return xml.encode("utf-8")


class TestYouTubeHybridTracker(unittest.TestCase):
    def test_extract_channel_id_from_url_and_html(self):
        cid = "UC1234567890abcdefghijkl"
        self.assertEqual(yt.extract_channel_id_from_text(cid), cid)
        self.assertEqual(yt.extract_channel_id_from_text(f"https://www.youtube.com/channel/{cid}/videos"), cid)
        self.assertEqual(yt.extract_channel_id_from_text(f'{{"externalId":"{cid}"}}'), cid)

    def test_parse_atom_feed_enforces_exact_channel_ownership_and_keywords(self):
        target_cid = "UC1234567890abcdefghijkl"
        other_cid = "UCzzzzzzzzzzzzzzzzzzzzzz"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        xml_bytes = _build_atom_xml(
            target_cid,
            [
                ("vid_match_1", target_cid, "جلسة محكمة النقض بالرباط", now_iso),
                ("vid_foreign_2", other_cid, "فيديو من قناة أخرى مزيفة", now_iso),
                ("vid_other_topic", target_cid, "ملخص مباراة كرة قدم", now_iso),
            ],
        )

        # Without keyword filter: only target_cid entries accepted (2 of 3)
        vids = yt.parse_youtube_atom_feed(xml_bytes, target_cid)
        self.assertEqual([v["video_id"] for v in vids], ["vid_match_1", "vid_other_topic"])

        # With keyword filter: only judicial match accepted
        filtered = yt.parse_youtube_atom_feed(xml_bytes, target_cid, keyword_filter="محكمة النقض")
        self.assertEqual([v["video_id"] for v in filtered], ["vid_match_1"])

    def test_first_run_antispam_and_second_run_instant_detection(self):
        target_cid = "UC1234567890abcdefghijkl"
        old_iso = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "yt_test.db")
            ch_cache_path = os.path.join(tmpdir, "youtube_channels.json")
            seen_path = os.path.join(tmpdir, "youtube_seen_videos.json")

            feed_run1 = yt.parse_youtube_atom_feed(
                _build_atom_xml(target_cid, [("old_vid_1", target_cid, "فيديو قديم قبل 3 أيام", old_iso)]),
                target_cid,
            )
            feed_run2 = yt.parse_youtube_atom_feed(
                _build_atom_xml(
                    target_cid,
                    [
                        ("fresh_vid_2", target_cid, "بلاغ عاجل من المجلس الأعلى للسلطة القضائية", fresh_iso),
                        ("old_vid_1", target_cid, "فيديو قديم قبل 3 أيام", old_iso),
                    ],
                ),
                target_cid,
            )

            with (
                patch.object(yt, "YT_CHANNELS_CACHE_FILE", ch_cache_path),
                patch.object(yt, "YT_SEEN_VIDEOS_FILE", seen_path),
                patch.object(yt, "fetch_channel_rss_videos", side_effect=[feed_run1, feed_run2]),
            ):
                # Run 1: old video should be seeded silently (0 alerts/new)
                s1 = yt.run_fast_youtube_rss_cycle(
                    channels=[{"url": target_cid, "keyword": ""}],
                    seed_window_minutes=30,
                    send_alerts=False,
                    db_path=db_path,
                )
                self.assertEqual(s1["channels_checked"], 1)
                self.assertEqual(s1["new_videos"], 0)

                # Run 2: brand new video detected & saved immediately!
                s2 = yt.run_fast_youtube_rss_cycle(
                    channels=[{"url": target_cid, "keyword": ""}],
                    seed_window_minutes=30,
                    send_alerts=False,
                    db_path=db_path,
                )
                self.assertEqual(s2["new_videos"], 1)
                self.assertEqual(s2["saved_db"], 1)


if __name__ == "__main__":
    unittest.main()
