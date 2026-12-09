"""Automatic cloud archive synchronization between GitHub Actions (`data-sync` branch)
and Streamlit Cloud, preserving all manually monitored local articles via INSERT OR IGNORE.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, Optional

import requests

from config.constants import ARCHIVE_JSON_FILE, INSERT_COLUMN_NAMES
from core.database import (
    _ensure_schema_on_conn,
    _open_sqlite_conn,
    invalidate_articles_cache,
)
from core.logging_config import get_logger
from core.runtime import get_db_lock, get_shared_runtime
from core.security import validate_backup_payload

try:
    import streamlit as st
except ImportError:
    st = None

logger = get_logger("al_marsad.archive_sync")

SYNC_BRANCH = "data-sync"
SYNC_TTL_SECONDS = 120.0


def _get_config_val(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    try:
        if st is not None and hasattr(st, "secrets") and key in st.secrets:
            return str(st.secrets[key] or "").strip()
    except Exception:
        pass
    return ""


def detect_github_repo(repo_root: Optional[str] = None) -> str:
    """Detect `owner/repo` from GITHUB_SYNC_REPO secret/env or local `.git/config`."""
    explicit = _get_config_val("GITHUB_SYNC_REPO")
    if explicit and "/" in explicit:
        return explicit.strip("/")

    gh_env = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if gh_env and "/" in gh_env:
        return gh_env.strip("/")

    base = repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    git_cfg = os.path.join(base, ".git", "config")
    if os.path.exists(git_cfg):
        try:
            with open(git_cfg, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\s*$", txt, re.MULTILINE)
            if m:
                return m.group(1)
        except Exception as exc:
            logger.debug("Could not parse .git/config: %s", exc)
    return ""


def fetch_remote_archive_bytes(repo_slug: str, branch: str = SYNC_BRANCH, token: str = "") -> Optional[bytes]:
    """Fetch `articles_archive.json` from the `data-sync` branch (supports public & private repos)."""
    if not repo_slug or "/" not in repo_slug:
        return None

    headers = {
        "User-Agent": "AlMarsadArchiveSync/1.0",
        "Accept": "application/vnd.github.raw+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        url = f"https://api.github.com/repos/{repo_slug}/contents/{ARCHIVE_JSON_FILE}?ref={branch}"
    else:
        url = f"https://raw.githubusercontent.com/{repo_slug}/{branch}/{ARCHIVE_JSON_FILE}"

    try:
        resp = requests.get(url, headers=headers, timeout=8)
        if resp.status_code == 200 and resp.content:
            return resp.content
        logger.debug("Remote archive sync HTTP %s from %s", resp.status_code, url)
    except Exception as exc:
        logger.debug("Remote archive sync fetch error: %s", exc)
    return None


def merge_records_into_db(records: list[dict], db_path: Optional[str] = None) -> int:
    """Merge remote archive records into SQLite without overwriting existing manual/local rows."""
    if not records:
        return 0
    lock = get_db_lock()
    added = 0
    now = time.time()
    explicit_cols = (
        "url", "title", "platform", "source_name", "category", "summary", "raw_snippet",
        "sentiment", "relevance_score", "pub_date", "pub_timestamp", "created_at",
        "is_custom_target", "image_url", "telegram_sent", "geo_region", "geo_city", "geo_country",
    )
    cols_csv = ", ".join(explicit_cols)
    placeholders = ", ".join(["?"] * len(explicit_cols))

    with lock:
        conn = _open_sqlite_conn(db_path)
        _ensure_schema_on_conn(conn)
        c = conn.cursor()
        for item in records:
            vals = [
                item.get("url"),
                item.get("title", ""),
                item.get("platform", "الصحف"),
                item.get("source_name", ""),
                item.get("category", "شؤون قضائية"),
                item.get("summary", ""),
                item.get("raw_snippet", ""),
                item.get("sentiment", "محايد"),
                int(item.get("relevance_score", 85)),
                item.get("pub_date", ""),
                float(item.get("pub_timestamp", now)),
                float(item.get("created_at", now)),
                int(item.get("is_custom_target", 0)),
                item.get("image_url", ""),
                int(item.get("telegram_sent", 1)),
                item.get("geo_region", ""),
                item.get("geo_city", ""),
                item.get("geo_country", ""),
            ]
            try:
                c.execute(
                    f"INSERT OR IGNORE INTO articles ({cols_csv}) VALUES ({placeholders})",
                    vals,
                )
                if c.rowcount and c.rowcount > 0:
                    added += 1
            except Exception as exc:
                logger.debug("Skipping record during archive merge: %s", exc)
        conn.commit()
        conn.close()

    if added > 0 and db_path is None:
        invalidate_articles_cache()
    return added


def sync_from_github_data_branch(
    force: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Pull & merge latest GitHub Actions archive into local SQLite (throttled every 120s)."""
    rt = get_shared_runtime()
    now = time.time()
    last_ts = float(rt.get("_last_remote_sync_ts", 0.0))

    if not force and (now - last_ts) < SYNC_TTL_SECONDS:
        return {"synced": False, "skipped": True, "added": 0, "repo": rt.get("_last_sync_repo", "")}

    repo_slug = detect_github_repo()
    if not repo_slug:
        return {"synced": False, "skipped": True, "added": 0, "repo": ""}

    rt["_last_remote_sync_ts"] = now
    rt["_last_sync_repo"] = repo_slug
    token = _get_config_val("GITHUB_SYNC_TOKEN")

    raw_bytes = fetch_remote_archive_bytes(repo_slug, branch=SYNC_BRANCH, token=token)
    if not raw_bytes:
        return {"synced": False, "skipped": False, "added": 0, "repo": repo_slug}

    ok, err, records = validate_backup_payload(raw_bytes)
    if not ok:
        logger.warning("Remote archive rejected by security validator: %s", err)
        return {"synced": False, "skipped": False, "added": 0, "repo": repo_slug, "error": err}

    added = merge_records_into_db(records, db_path=db_path)
    if added > 0:
        logger.info("Merged %d new items from GitHub %s:%s", added, repo_slug, SYNC_BRANCH)
    return {"synced": True, "skipped": False, "added": added, "repo": repo_slug}
