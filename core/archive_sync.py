"""Automatic bidirectional cloud archive & custom-targets synchronization between GitHub (`data-sync` branch)
and Streamlit Cloud, preserving all manually monitored local articles & custom channels across reboots.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests

from config.constants import ARCHIVE_JSON_FILE, CUSTOM_TARGETS_FILE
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


def _fetch_remote_file_bytes(
    repo_slug: str,
    filename: str,
    branch: str = SYNC_BRANCH,
    token: str = "",
) -> Optional[bytes]:
    """Fetch a JSON file from the `data-sync` branch (supports >1MB files and private repos)."""
    if not repo_slug or "/" not in repo_slug:
        return None

    # 1) raw.githubusercontent.com supports files > 1MB (unlike GitHub Contents API which caps at 1MB)
    raw_url = f"https://raw.githubusercontent.com/{repo_slug}/{branch}/{filename}"
    raw_headers = {"User-Agent": "AlMarsadArchiveSync/1.0", "Cache-Control": "no-cache"}
    if token:
        raw_headers["Authorization"] = f"token {token}"
    try:
        r_raw = requests.get(raw_url, headers=raw_headers, timeout=12)
        if r_raw.status_code == 200 and r_raw.content:
            return r_raw.content
        logger.debug("raw.githubusercontent %s HTTP %s", filename, r_raw.status_code)
    except Exception as exc:
        logger.debug("raw.githubusercontent %s error: %s", filename, exc)

    # 2) Fallback to GitHub Contents API (and Git Blob API if > 1MB)
    if token:
        api_headers = {
            "User-Agent": "AlMarsadArchiveSync/1.0",
            "Accept": "application/vnd.github.raw+json",
            "Authorization": f"Bearer {token}",
        }
        api_url = f"https://api.github.com/repos/{repo_slug}/contents/{filename}?ref={branch}"
        try:
            resp = requests.get(api_url, headers=api_headers, timeout=10)
            if resp.status_code == 200 and resp.content:
                return resp.content
            # If > 1MB (HTTP 403), look up blob SHA from git tree and download via git/blobs
            if resp.status_code == 403:
                tree_r = requests.get(
                    f"https://api.github.com/repos/{repo_slug}/git/trees/{branch}",
                    headers=api_headers,
                    timeout=10,
                )
                if tree_r.status_code == 200:
                    for node in tree_r.json().get("tree", []):
                        if node.get("path") == filename and node.get("sha"):
                            blob_r = requests.get(
                                f"https://api.github.com/repos/{repo_slug}/git/blobs/{node['sha']}",
                                headers=api_headers,
                                timeout=15,
                            )
                            if blob_r.status_code == 200:
                                b_json = blob_r.json()
                                if b_json.get("encoding") == "base64" and b_json.get("content"):
                                    return base64.b64decode(b_json["content"])
        except Exception as exc:
            logger.debug("GitHub API fallback %s error: %s", filename, exc)
    return None


def fetch_remote_archive_bytes(repo_slug: str, branch: str = SYNC_BRANCH, token: str = "") -> Optional[bytes]:
    return _fetch_remote_file_bytes(repo_slug, ARCHIVE_JSON_FILE, branch=branch, token=token)


def _ensure_sync_branch_exists(repo_slug: str, token: str, branch: str = SYNC_BRANCH) -> bool:
    """Ensure `data-sync` branch exists on GitHub; create it from default branch if missing."""
    headers = {
        "User-Agent": "AlMarsadArchiveSync/1.0",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    }
    try:
        ref_r = requests.get(
            f"https://api.github.com/repos/{repo_slug}/git/ref/heads/{branch}",
            headers=headers,
            timeout=8,
        )
        if ref_r.status_code == 200:
            return True
        for base_branch in ("main", "master"):
            base_r = requests.get(
                f"https://api.github.com/repos/{repo_slug}/git/ref/heads/{base_branch}",
                headers=headers,
                timeout=8,
            )
            if base_r.status_code == 200:
                base_sha = base_r.json().get("object", {}).get("sha")
                if base_sha:
                    create_r = requests.post(
                        f"https://api.github.com/repos/{repo_slug}/git/refs",
                        headers=headers,
                        json={"ref": f"refs/heads/{branch}", "sha": base_sha},
                        timeout=8,
                    )
                    return create_r.status_code in (200, 201, 422)
    except Exception as exc:
        logger.debug("Could not ensure sync branch %s: %s", branch, exc)
    return False


def _push_file_to_github_branch(
    repo_slug: str,
    filename: str,
    content_bytes: bytes,
    token: str,
    branch: str = SYNC_BRANCH,
    commit_msg: str = "chore(sync): persist platform state",
) -> bool:
    """Create or update a file on the `data-sync` branch using GitHub Contents API."""
    if not repo_slug or not token or not content_bytes:
        return False

    _ensure_sync_branch_exists(repo_slug, token=token, branch=branch)
    api_url = f"https://api.github.com/repos/{repo_slug}/contents/{filename}"
    headers = {
        "User-Agent": "AlMarsadArchiveSync/1.0",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    }

    sha = None
    try:
        # git/trees works even when the file exceeds 1MB (where /contents returns 403)
        tree_r = requests.get(
            f"https://api.github.com/repos/{repo_slug}/git/trees/{branch}",
            headers=headers,
            timeout=8,
        )
        if tree_r.status_code == 200:
            for node in tree_r.json().get("tree", []):
                if node.get("path") == filename and node.get("sha"):
                    sha = node["sha"]
                    break
        if not sha:
            get_r = requests.get(f"{api_url}?ref={branch}", headers=headers, timeout=8)
            if get_r.status_code == 200:
                sha = get_r.json().get("sha")
    except Exception:
        pass

    payload: Dict[str, Any] = {
        "message": commit_msg,
        "content": base64.b64encode(content_bytes).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    try:
        put_r = requests.put(api_url, headers=headers, json=payload, timeout=12)
        if put_r.status_code in (200, 201):
            return True
        logger.debug("GitHub push %s HTTP %s: %s", filename, put_r.status_code, put_r.text[:200])
    except Exception as exc:
        logger.debug("GitHub push %s error: %s", filename, exc)
    return False


def push_custom_targets_to_data_branch(targets: List[Dict[str, str]]) -> bool:
    """Persist custom targets to `data-sync` branch so Streamlit Cloud reboots never lose them."""
    repo_slug = detect_github_repo()
    token = _get_config_val("GITHUB_SYNC_TOKEN")
    if not repo_slug or not token:
        return False
    raw = json.dumps(targets, ensure_ascii=False, indent=2).encode("utf-8")
    return _push_file_to_github_branch(
        repo_slug,
        CUSTOM_TARGETS_FILE,
        raw,
        token=token,
        commit_msg="chore(sync): persist custom targets from UI",
    )


def push_archive_snapshot_to_data_branch() -> bool:
    """Persist local `articles_archive.json` to `data-sync` branch (requires GITHUB_SYNC_TOKEN)."""
    repo_slug = detect_github_repo()
    token = _get_config_val("GITHUB_SYNC_TOKEN")
    if not repo_slug or not token or not os.path.exists(ARCHIVE_JSON_FILE):
        return False
    try:
        with open(ARCHIVE_JSON_FILE, "rb") as f:
            raw = f.read()
        if len(raw) > 9 * 1024 * 1024:
            return False
        return _push_file_to_github_branch(
            repo_slug,
            ARCHIVE_JSON_FILE,
            raw,
            token=token,
            commit_msg="chore(sync): persist monitored archive from UI",
        )
    except Exception as exc:
        logger.debug("Archive snapshot push skipped: %s", exc)
        return False


def _merge_remote_custom_targets(repo_slug: str, token: str) -> int:
    """Pull `custom_targets.json` from `data-sync` and merge into local file without duplicates."""
    raw = _fetch_remote_file_bytes(repo_slug, CUSTOM_TARGETS_FILE, branch=SYNC_BRANCH, token=token)
    if not raw:
        return 0
    try:
        remote_list = json.loads(raw.decode("utf-8"))
        if not isinstance(remote_list, list):
            return 0
    except Exception:
        return 0

    local_list: List[Dict[str, str]] = []
    if os.path.exists(CUSTOM_TARGETS_FILE):
        try:
            with open(CUSTOM_TARGETS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                local_list = loaded
        except Exception:
            local_list = []

    merged: Dict[str, Dict[str, str]] = {}
    for item in local_list + remote_list:
        if isinstance(item, dict):
            u = str(item.get("url", "")).strip()
            if u and u not in merged:
                merged[u] = {"url": u, "keyword": str(item.get("keyword", "")).strip()}

    added = max(0, len(merged) - len(local_list))
    if added > 0 or not os.path.exists(CUSTOM_TARGETS_FILE):
        tmp = f"{CUSTOM_TARGETS_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(merged.values()), f, ensure_ascii=False, indent=2)
        os.replace(tmp, CUSTOM_TARGETS_FILE)
    return added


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
    """Pull & merge latest GitHub Actions archive + custom targets into local SQLite (throttled every 120s)."""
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

    if db_path is None:
        _merge_remote_custom_targets(repo_slug, token=token)

    raw_bytes = fetch_remote_archive_bytes(repo_slug, branch=SYNC_BRANCH, token=token)
    if not raw_bytes:
        return {
            "synced": False,
            "skipped": False,
            "added": 0,
            "repo": repo_slug,
            "has_token": bool(token),
            "error": "لم يُعثر على articles_archive.json في فرع data-sync بعد (أو التوكن يفتقر لصلاحية القراءة).",
        }

    ok, err, records = validate_backup_payload(raw_bytes)
    if not ok:
        logger.warning("Remote archive rejected by security validator: %s", err)
        return {"synced": False, "skipped": False, "added": 0, "repo": repo_slug, "error": err}

    added = merge_records_into_db(records, db_path=db_path)
    if added > 0:
        logger.info("Merged %d new items from GitHub %s:%s", added, repo_slug, SYNC_BRANCH)
    return {"synced": True, "skipped": False, "added": added, "repo": repo_slug}
