"""Secure settings, credentials, custom targets, and monitor state management.

Secrets are loaded strictly from environment variables or Streamlit secrets (never hardcoded).
Admin credentials are stored only as PBKDF2-HMAC-SHA256 hashes.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

from config.constants import (
    CREDENTIALS_FILE,
    CUSTOM_TARGETS_FILE,
    DEFAULT_OSIRIS_TELEGRAM_CHANNELS,
    INTERVAL_MAP,
    MONITOR_STATE_FILE,
    SEARCH_PERIOD_MAP,
)
from core.logging_config import get_logger
from core.security import hash_admin_secret, is_hashed_secret

try:
    import streamlit as st
except ImportError:
    st = None

logger = get_logger("al_marsad.settings")


def _get_secret(key: str) -> str:
    """Read a secret with precedence: Environment Variable > Streamlit Secrets > empty string."""
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    try:
        if st is not None and hasattr(st, "secrets") and key in st.secrets:
            val = str(st.secrets[key] or "").strip()
            if val:
                return val
    except Exception:
        pass
    return ""


def _write_json_atomic(path: str, payload: Any, restricted: bool = False) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
    if restricted:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def load_credentials() -> Dict[str, Any]:
    """Load runtime configuration and secrets without any hardcoded production credentials."""
    cfg: Dict[str, Any] = {
        "gemini_api_key": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "telegram_allowed_chat_ids": "",
        "keywords_input": "",
        "search_period": "آخر 7 أيام",
        "auto_monitor": True,
        "monitor_interval": "كل ساعة",
        "admin_pin_hash": "",
        "daily_report_enabled": True,
        "daily_report_hour": 21,
        "osiris_telegram_channels": ",".join(DEFAULT_OSIRIS_TELEGRAM_CHANNELS),
        "enable_gdelt": True,
    }

    if os.path.exists(CREDENTIALS_FILE):
        try:
            with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception as exc:
            logger.warning("Failed to read %s: %s", CREDENTIALS_FILE, exc)

    # Migrate legacy plaintext admin_pin to PBKDF2 hash automatically
    legacy_pin = str(cfg.pop("admin_pin", "") or "").strip()
    if legacy_pin and not cfg.get("admin_pin_hash"):
        cfg["admin_pin_hash"] = (
            legacy_pin if is_hashed_secret(legacy_pin) else hash_admin_secret(legacy_pin)
        )

    # Overlay secrets from st.secrets / environment (highest precedence)
    for cfg_key, secret_key in (
        ("gemini_api_key", "GEMINI_API_KEY"),
        ("telegram_bot_token", "TELEGRAM_BOT_TOKEN"),
        ("telegram_chat_id", "TELEGRAM_CHAT_ID"),
        ("telegram_allowed_chat_ids", "TELEGRAM_ALLOWED_CHAT_IDS"),
    ):
        val = _get_secret(secret_key)
        if val:
            cfg[cfg_key] = val

    # Admin PIN/password from environment or secrets
    env_admin_pin = _get_secret("ADMIN_PIN")
    if env_admin_pin:
        cfg["admin_pin_hash"] = (
            env_admin_pin if is_hashed_secret(env_admin_pin) else hash_admin_secret(env_admin_pin)
        )

    # Default allowed_chat_ids to telegram_chat_id if not explicitly set
    if not str(cfg.get("telegram_allowed_chat_ids") or "").strip() and cfg.get("telegram_chat_id"):
        cfg["telegram_allowed_chat_ids"] = str(cfg["telegram_chat_id"]).strip()

    if cfg.get("monitor_interval") not in INTERVAL_MAP:
        cfg["monitor_interval"] = "كل ساعة"
    if cfg.get("search_period") not in SEARCH_PERIOD_MAP:
        cfg["search_period"] = "آخر 7 أيام"

    return cfg


def save_credentials(cfg: Dict[str, Any]) -> None:
    """Persist settings safely with restricted file permissions and hashed admin secret."""
    to_save = dict(cfg)
    raw_pin = str(to_save.pop("admin_pin", "") or "").strip()
    if raw_pin:
        to_save["admin_pin_hash"] = (
            raw_pin if is_hashed_secret(raw_pin) else hash_admin_secret(raw_pin)
        )
    try:
        _write_json_atomic(CREDENTIALS_FILE, to_save, restricted=True)
    except Exception as exc:
        logger.error("Failed to save credentials file: %s", exc)


def load_custom_targets() -> List[Dict[str, str]]:
    targets: List[Dict[str, str]] = []
    seen_urls: set[str] = set()
    if os.path.exists(CUSTOM_TARGETS_FILE):
        try:
            with open(CUSTOM_TARGETS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        u = str(item.get("url", "")).strip()
                        if u and u not in seen_urls:
                            seen_urls.add(u)
                            targets.append({"url": u, "keyword": str(item.get("keyword", "")).strip()})
        except Exception as exc:
            logger.warning("Failed to load custom targets: %s", exc)

    # Also merge any channels defined in Secrets / env (YOUTUBE_TRACKED_CHANNELS) so they persist across reboots
    yt_secret = _get_secret("YOUTUBE_TRACKED_CHANNELS")
    if yt_secret:
        import re as _re
        for raw_entry in _re.split(r"[\n,;]+", yt_secret):
            u = raw_entry.strip()
            if u and u not in seen_urls:
                seen_urls.add(u)
                targets.append({"url": u, "keyword": ""})

    return targets


def save_custom_targets(targets: List[Dict[str, str]], purge_callback=None) -> None:
    try:
        cleaned = [
            {
                "url": str(t.get("url", "")).strip(),
                "keyword": str(t.get("keyword", "")).strip(),
            }
            for t in targets
            if isinstance(t, dict) and str(t.get("url", "")).strip()
        ]
        _write_json_atomic(CUSTOM_TARGETS_FILE, cleaned)
        try:
            from core.archive_sync import push_custom_targets_to_data_branch
            push_custom_targets_to_data_branch(cleaned)
        except Exception:
            pass
        if callable(purge_callback):
            purge_callback()
    except Exception as exc:
        logger.error("Failed to save custom targets: %s", exc)


def load_monitor_state() -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "last_auto_run": 0.0,
        "last_auto_added": 0,
        "total_auto_cycles": 0,
    }
    if os.path.exists(MONITOR_STATE_FILE):
        try:
            with open(MONITOR_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state.update(data)
        except Exception as exc:
            logger.warning("Failed to load monitor state: %s", exc)
    return state


def save_monitor_state(state: Dict[str, Any]) -> None:
    try:
        _write_json_atomic(MONITOR_STATE_FILE, state)
    except Exception as exc:
        logger.error("Failed to save monitor state: %s", exc)
