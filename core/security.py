"""Security primitives: SSRF protection, XSS URL sanitization, Admin PBKDF2 auth with lockout,
Telegram allowlist enforcement, safe XML parsing, and JSON backup schema validation.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
import time
import urllib.parse
import xml.etree.ElementTree as stdlib_ET
from typing import Any, Dict, List, Optional, Tuple

from core.logging_config import get_logger

try:
    import defusedxml.ElementTree as safe_ET
except ImportError:
    safe_ET = None

logger = get_logger("al_marsad.security")

# ---------------------------------------------------------------------------
# 1. URL & SSRF Validation
# ---------------------------------------------------------------------------
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.?$"
)
_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
})


def _is_forbidden_ip(ip_str: str) -> bool:
    """Return True if an IP address is private, loopback, link-local, multicast, or reserved."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def sanitize_href_url(url: str, default: str = "#") -> str:
    """Ensure a URL used in <a href> or <img src> has an http/https scheme (blocks javascript:/data:/vbscript:)."""
    raw = str(url or "").strip()
    if not raw or raw == "#":
        return default
    # Strip ASCII control chars that browsers may ignore before scheme parsing
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", raw)
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except Exception:
        return default
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        return default
    if not parsed.netloc:
        return default
    return cleaned


def normalize_hostname(domain_or_url: str) -> str:
    """Extract and safely normalize a hostname (fixes lstrip('www.') bug via removeprefix)."""
    raw = str(domain_or_url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower().strip(".")
    else:
        host = raw.split("/")[0].split(":")[0].lower().strip(".")
    if host.startswith("www.") and host.count(".") > 1:
        host = host.removeprefix("www.")
    return host


def validate_public_hostname(host: str, resolve_dns: bool = True) -> Tuple[bool, str, List[str]]:
    """Validate that a hostname is syntactically valid and resolves only to public IP addresses.

    Returns (is_valid, error_message, resolved_public_ips).
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False, "اسم النطاق فارغ.", []
    if host in _BLOCKED_HOSTNAMES or host.endswith(".local") or host.endswith(".internal"):
        return False, "غير مسموح بفحص النطاقات الداخلية أو المحلية.", []

    # Check if host is a literal IP address
    try:
        ipaddress.ip_address(host)
        if _is_forbidden_ip(host):
            return False, "غير مسموح بالاتصال بعناوين IP خاصة أو محلية (حماية SSRF).", []
        return True, "", [host]
    except ValueError:
        pass

    if not _HOSTNAME_RE.match(host) or "." not in host:
        return False, "صيغة اسم النطاق غير صالحة.", []

    if not resolve_dns:
        return True, "", []

    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        ips = list(dict.fromkeys(info[4][0] for info in infos if info and info[4]))
    except socket.gaierror:
        return False, f"تعذر حل اسم النطاق عبر DNS: {host}", []
    except Exception as exc:
        logger.warning("DNS lookup error for %s: %s", host, exc)
        return False, "تعذر التحقق من عنوان النطاق.", []

    if not ips:
        return False, "لم يُرجع النطاق أي عنوان IP صالح.", []

    for ip in ips:
        if _is_forbidden_ip(ip):
            logger.warning("Blocked SSRF attempt to host=%s resolved_ip=%s", host, ip)
            return False, "تم حظر الطلب لأن النطاق يشير إلى عنوان شبكة داخلي أو محجوز (حماية SSRF).", []

    return True, "", ips[:6]


def validate_public_url(url: str, resolve_dns: bool = True) -> Tuple[bool, str]:
    """Validate a URL is http/https and points strictly to a public host (SSRF protection)."""
    safe_u = sanitize_href_url(url, default="")
    if not safe_u:
        return False, "الرابط يجب أن يبدأ بـ http:// أو https://."
    parsed = urllib.parse.urlparse(safe_u)
    host = (parsed.hostname or "").lower()
    ok, err, _ = validate_public_hostname(host, resolve_dns=resolve_dns)
    return ok, err


# ---------------------------------------------------------------------------
# 2. Safe XML Parsing (XML Bomb / XXE protection)
# ---------------------------------------------------------------------------
def parse_xml_safely(xml_bytes: bytes):
    """Parse XML bytes using defusedxml when available, rejecting DOCTYPE/ENTITY declarations."""
    if not xml_bytes:
        raise ValueError("Empty XML payload")
    # Defense-in-depth: reject DTD/ENTITY declarations even if defusedxml is absent
    head_sample = xml_bytes[:4096].lower()
    if b"<!doctype" in head_sample or b"<!entity" in head_sample:
        raise ValueError("XML payload containing DOCTYPE/ENTITY declarations is rejected for security")
    if safe_ET is not None:
        return safe_ET.fromstring(xml_bytes)
    return stdlib_ET.fromstring(xml_bytes)


# ---------------------------------------------------------------------------
# 3. Admin Authentication (PBKDF2-HMAC-SHA256 + Constant-Time Compare + Lockout)
# ---------------------------------------------------------------------------
_PBKDF2_ITERATIONS = 200_000
_PBKDF2_PREFIX = "pbkdf2_sha256$"


def hash_admin_secret(plaintext: str) -> str:
    """Hash an admin PIN/password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        plaintext.encode("utf-8"),
        salt.encode("utf-8"),
        _PBKDF2_ITERATIONS,
    )
    return f"{_PBKDF2_PREFIX}{_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def is_hashed_secret(stored_value: str) -> bool:
    return isinstance(stored_value, str) and stored_value.startswith(_PBKDF2_PREFIX)


def verify_admin_secret(candidate: str, stored_value: str) -> bool:
    """Verify candidate password/PIN in constant time against hashed or legacy plaintext value."""
    if not candidate or not stored_value:
        return False
    if is_hashed_secret(stored_value):
        try:
            _, iter_str, salt, expected_hex = stored_value.split("$", 3)
            iterations = int(iter_str)
            dk = hashlib.pbkdf2_hmac(
                "sha256",
                candidate.encode("utf-8"),
                salt.encode("utf-8"),
                iterations,
            )
            return hmac.compare_digest(dk.hex(), expected_hex)
        except Exception as exc:
            logger.warning("Malformed admin password hash: %s", exc)
            return False
    return hmac.compare_digest(candidate.strip(), stored_value.strip())


class AdminRateLimiter:
    """In-memory brute-force protection for admin authentication."""

    def __init__(self, max_attempts: int = 5, lockout_seconds: int = 300):
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds
        self._failed_attempts: int = 0
        self._locked_until: float = 0.0

    def is_locked(self) -> Tuple[bool, int]:
        now = time.time()
        if self._locked_until > now:
            return True, int(self._locked_until - now)
        if self._locked_until > 0 and now >= self._locked_until:
            self._failed_attempts = 0
            self._locked_until = 0.0
        return False, 0

    def record_failure(self) -> Tuple[bool, int]:
        self._failed_attempts += 1
        if self._failed_attempts >= self.max_attempts:
            self._locked_until = time.time() + self.lockout_seconds
            logger.warning("Admin login locked out for %ss after %s failed attempts.", self.lockout_seconds, self._failed_attempts)
            return True, self.lockout_seconds
        return False, self.max_attempts - self._failed_attempts

    def record_success(self) -> None:
        self._failed_attempts = 0
        self._locked_until = 0.0


# ---------------------------------------------------------------------------
# 4. Telegram Bot Authorization Allowlist
# ---------------------------------------------------------------------------
def parse_allowed_chat_ids(chat_ids_raw: str) -> set[str]:
    """Parse a comma-separated list of authorized Telegram chat IDs."""
    if not chat_ids_raw:
        return set()
    return {
        part.strip()
        for part in str(chat_ids_raw).split(",")
        if part.strip()
    }


def is_telegram_chat_authorized(incoming_chat_id: Any, allowed_chat_ids_raw: str) -> bool:
    """Strictly verify that an incoming Telegram message/callback originates from an authorized chat_id."""
    if incoming_chat_id is None:
        return False
    allowed = parse_allowed_chat_ids(allowed_chat_ids_raw)
    if not allowed:
        # Fail closed when no authorized chat ID is configured
        return False
    candidate = str(incoming_chat_id).strip()
    return any(hmac.compare_digest(candidate, ok_id) for ok_id in allowed)


# ---------------------------------------------------------------------------
# 5. JSON Backup Validation (Size + Schema + URL Sanitization)
# ---------------------------------------------------------------------------
MAX_BACKUP_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_BACKUP_RECORDS = 5000
_ALLOWED_ARTICLE_FIELDS = frozenset({
    "url", "title", "platform", "source_name", "category", "summary",
    "raw_snippet", "sentiment", "relevance_score", "pub_date", "pub_timestamp",
    "created_at", "is_custom_target", "image_url", "telegram_sent",
    "geo_region", "geo_city", "geo_country",
})


def validate_backup_payload(raw_bytes: bytes) -> Tuple[bool, str, List[Dict[str, Any]]]:
    """Validate uploaded JSON archive backup for size, structure, and safe URLs."""
    import json

    if not raw_bytes:
        return False, "الملف فارغ.", []
    if len(raw_bytes) > MAX_BACKUP_BYTES:
        return False, f"حجم الملف يتجاوز الحد الأقصى المسموح ({MAX_BACKUP_BYTES // (1024 * 1024)} MB).", []
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return False, "ملف JSON غير صالح أو تالف.", []

    if not isinstance(data, list):
        return False, "يجب أن يحتوي الملف على قائمة JSON من المقالات.", []
    if len(data) > MAX_BACKUP_RECORDS:
        return False, f"عدد السجلات يتجاوز الحد الأقصى ({MAX_BACKUP_RECORDS}).", []

    cleaned_records: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        safe_url = sanitize_href_url(item.get("url", ""), default="")
        title = str(item.get("title") or "").strip()
        if not safe_url or not title:
            continue
        rec: Dict[str, Any] = {k: item[k] for k in _ALLOWED_ARTICLE_FIELDS if k in item}
        rec["url"] = safe_url
        rec["title"] = title[:500]
        if rec.get("image_url"):
            rec["image_url"] = sanitize_href_url(rec["image_url"], default="")
        cleaned_records.append(rec)

    if not cleaned_records:
        return False, "لم يتم العثور على أي سجلات صالحة داخل الملف.", []
    return True, "", cleaned_records
