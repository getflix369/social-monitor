"""Thread-safe shared runtime state and locks (works in both Streamlit and headless worker modes)."""

from __future__ import annotations

import threading
from typing import Any, Dict

from core.security import AdminRateLimiter

try:
    import streamlit as st
except ImportError:
    st = None

_MODULE_DB_LOCK = threading.RLock()
_MODULE_SCAN_LOCK = threading.Lock()


def _create_shared_runtime() -> Dict[str, Any]:
    return {
        "db_lock": _MODULE_DB_LOCK,
        "scan_lock": _MODULE_SCAN_LOCK,
        "stop_scan": False,
        "bg_started": False,
        "bg_scanning": False,
        "active_scan": None,
        "last_done_mode": None,
        "last_done_count": 0,
        "last_done_ts": 0.0,
        "admin_rate_limiter": AdminRateLimiter(max_attempts=5, lockout_seconds=300),
    }


if st is not None and hasattr(st, "cache_resource"):
    get_shared_runtime = st.cache_resource(_create_shared_runtime)
else:
    _FALLBACK_RUNTIME = _create_shared_runtime()

    def get_shared_runtime() -> Dict[str, Any]:
        return _FALLBACK_RUNTIME


def get_db_lock() -> threading.RLock:
    try:
        return get_shared_runtime()["db_lock"]
    except Exception:
        return _MODULE_DB_LOCK


def get_scan_lock() -> threading.Lock:
    try:
        return get_shared_runtime()["scan_lock"]
    except Exception:
        return _MODULE_SCAN_LOCK


def request_stop_scan() -> None:
    try:
        get_shared_runtime()["stop_scan"] = True
    except Exception:
        pass
    try:
        if st is not None:
            st.session_state["stop_scan"] = True
    except Exception:
        pass


def clear_stop_scan() -> None:
    try:
        get_shared_runtime()["stop_scan"] = False
    except Exception:
        pass
    try:
        if st is not None:
            st.session_state["stop_scan"] = False
    except Exception:
        pass


def is_stop_requested() -> bool:
    try:
        if get_shared_runtime().get("stop_scan", False):
            return True
    except Exception:
        pass
    try:
        if st is not None:
            return bool(st.session_state.get("stop_scan", False))
    except Exception:
        pass
    return False
