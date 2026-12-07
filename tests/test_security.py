"""Security unit tests covering Phase 1 hardening controls."""

import json
import unittest

from core.security import (
    AdminRateLimiter,
    hash_admin_secret,
    is_hashed_secret,
    is_telegram_chat_authorized,
    normalize_hostname,
    parse_xml_safely,
    sanitize_href_url,
    validate_backup_payload,
    validate_public_hostname,
    validate_public_url,
    verify_admin_secret,
)


class TestSecurityControls(unittest.TestCase):
    def test_sanitize_href_blocks_javascript_and_data_uris(self):
        self.assertEqual(sanitize_href_url("javascript:alert(1)"), "#")
        self.assertEqual(sanitize_href_url("  JaVaScRiPt:alert(document.cookie)"), "#")
        self.assertEqual(sanitize_href_url("data:text/html,<script>alert(1)</script>"), "#")
        self.assertEqual(sanitize_href_url("vbscript:msgbox(1)"), "#")
        self.assertEqual(sanitize_href_url("https://www.hespress.com/news/123"), "https://www.hespress.com/news/123")

    def test_normalize_hostname_fixes_lstrip_bug(self):
        # Classic lstrip('www.') bug would turn www.wales.com into ales.com
        self.assertEqual(normalize_hostname("https://www.wales.com/path"), "wales.com")
        self.assertEqual(normalize_hostname("www.worldcourt.org:443/case"), "worldcourt.org")

    def test_ssrf_blocks_private_loopback_and_metadata_ips(self):
        for bad_host in [
            "127.0.0.1",
            "localhost",
            "169.254.169.254",
            "10.0.0.1",
            "192.168.1.10",
            "172.16.0.5",
            "metadata.google.internal",
            "service.local",
        ]:
            ok, err, _ = validate_public_hostname(bad_host, resolve_dns=False)
            self.assertFalse(ok, f"Expected {bad_host} to be blocked")
            self.assertTrue(bool(err))

        ok_url, _ = validate_public_url("http://169.254.169.254/latest/meta-data/", resolve_dns=False)
        self.assertFalse(ok_url)

        ok_pub, _ = validate_public_url("https://hespress.com/article", resolve_dns=False)
        self.assertTrue(ok_pub)

    def test_admin_pbkdf2_hashing_and_rate_limit_lockout(self):
        hashed = hash_admin_secret("StrongPass!2026")
        self.assertTrue(is_hashed_secret(hashed))
        self.assertNotIn("StrongPass!2026", hashed)
        self.assertTrue(verify_admin_secret("StrongPass!2026", hashed))
        self.assertFalse(verify_admin_secret("wrong-pass", hashed))

        limiter = AdminRateLimiter(max_attempts=3, lockout_seconds=60)
        self.assertFalse(limiter.is_locked()[0])
        limiter.record_failure()
        limiter.record_failure()
        locked, wait = limiter.record_failure()
        self.assertTrue(locked)
        self.assertGreater(wait, 0)
        self.assertTrue(limiter.is_locked()[0])

    def test_telegram_allowlist_enforcement(self):
        self.assertTrue(is_telegram_chat_authorized("1357905784", "1357905784,999888"))
        self.assertTrue(is_telegram_chat_authorized(999888, "1357905784, 999888"))
        self.assertFalse(is_telegram_chat_authorized("7777777", "1357905784"))
        self.assertFalse(is_telegram_chat_authorized("1357905784", ""))

    def test_xml_bomb_rejected(self):
        xml_bomb = b"""<?xml version="1.0"?>
        <!DOCTYPE lolz [<!ENTITY lol "lol">]>
        <lolz>&lol;</lolz>"""
        with self.assertRaises(Exception):
            parse_xml_safely(xml_bomb)

        valid_xml = b"<rss><channel><title>Test</title></channel></rss>"
        root = parse_xml_safely(valid_xml)
        self.assertEqual(root.tag, "rss")

    def test_backup_payload_validation_sanitizes_malicious_urls(self):
        payload = json.dumps([
            {"url": "javascript:alert(1)", "title": "XSS"},
            {"url": "https://hespress.com/a1", "title": "خبر قضائي", "image_url": "javascript:evil()"},
        ]).encode("utf-8")
        ok, err, records = validate_backup_payload(payload)
        self.assertTrue(ok, err)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["url"], "https://hespress.com/a1")
        self.assertEqual(records[0]["image_url"], "")


if __name__ == "__main__":
    unittest.main()
