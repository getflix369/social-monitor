"""SQLite storage layer with WAL mode, FTS5 full-text search, SQL pagination,
safe migrations, JSON archive backup/restore, and Telegram sent ledger.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from config.constants import (
    ARCHIVE_JSON_FILE,
    DB_FILE,
    INSERT_COLUMN_NAMES,
    REPO_DB_FILE,
    REQUIRED_COLUMNS,
    TELEGRAM_LEDGER_FILE,
)
from config.settings import load_custom_targets
from core.logging_config import get_logger
from core.runtime import get_db_lock, get_shared_runtime
from core.text_utils import (
    belongs_to_any_custom_target,
    canonicalize_url_for_dedup,
    compute_article_dedup_keys,
    geoparse_article_location,
    is_strictly_judicial_and_clean,
)

logger = get_logger("al_marsad.database")

_ALLOWED_MIGRATION_COLS = frozenset(REQUIRED_COLUMNS.keys()) if isinstance(REQUIRED_COLUMNS, dict) else frozenset(col for col, _ in REQUIRED_COLUMNS)


def _open_sqlite_conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    target = db_path or DB_FILE
    conn = sqlite3.connect(target, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode=DELETE;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-4000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _create_fresh_articles_table(c: sqlite3.Cursor) -> None:
    c.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE,
            title TEXT,
            platform TEXT,
            source_name TEXT,
            category TEXT,
            summary TEXT,
            raw_snippet TEXT,
            sentiment TEXT,
            relevance_score INTEGER,
            pub_date TEXT,
            pub_timestamp REAL,
            created_at REAL,
            is_custom_target INTEGER DEFAULT 0,
            image_url TEXT,
            telegram_sent INTEGER DEFAULT 0,
            geo_region TEXT DEFAULT '',
            geo_city TEXT DEFAULT '',
            geo_country TEXT DEFAULT ''
        )
    """)


def _ensure_fts5_index(conn: sqlite3.Connection) -> None:
    """Create FTS5 virtual table and sync triggers for fast full-text search."""
    try:
        c = conn.cursor()
        c.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
                title,
                summary,
                raw_snippet,
                source_name,
                category,
                geo_region,
                geo_city,
                content='articles',
                content_rowid='id',
                tokenize='unicode61'
            )
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
                INSERT INTO articles_fts(rowid, title, summary, raw_snippet, source_name, category, geo_region, geo_city)
                VALUES (new.id, new.title, new.summary, new.raw_snippet, new.source_name, new.category, new.geo_region, new.geo_city);
            END;
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
                INSERT INTO articles_fts(articles_fts, rowid, title, summary, raw_snippet, source_name, category, geo_region, geo_city)
                VALUES ('delete', old.id, old.title, old.summary, old.raw_snippet, old.source_name, old.category, old.geo_region, old.geo_city);
            END;
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE ON articles BEGIN
                INSERT INTO articles_fts(articles_fts, rowid, title, summary, raw_snippet, source_name, category, geo_region, geo_city)
                VALUES ('delete', old.id, old.title, old.summary, old.raw_snippet, old.source_name, old.category, old.geo_region, old.geo_city);
                INSERT INTO articles_fts(rowid, title, summary, raw_snippet, source_name, category, geo_region, geo_city)
                VALUES (new.id, new.title, new.summary, new.raw_snippet, new.source_name, new.category, new.geo_region, new.geo_city);
            END;
        """)
        # Populate FTS5 index if empty while articles has rows
        c.execute("SELECT COUNT(*) FROM articles")
        art_count = c.fetchone()[0]
        c.execute("SELECT COUNT(*) FROM articles_fts")
        fts_count = c.fetchone()[0]
        if art_count > 0 and fts_count == 0:
            c.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild')")
    except Exception as exc:
        logger.warning("FTS5 setup skipped: %s", exc)


def _rebuild_articles_table_safely(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    c.execute("PRAGMA table_info(articles)")
    existing_cols = [row[1] for row in c.fetchall()]
    common_cols = [col for col in INSERT_COLUMN_NAMES if col in existing_cols]

    if not common_cols:
        c.execute("DROP TABLE IF EXISTS articles")
        _create_fresh_articles_table(c)
        return

    c.execute("DROP TABLE IF EXISTS articles_migration_tmp")
    c.execute("ALTER TABLE articles RENAME TO articles_migration_tmp")
    _create_fresh_articles_table(c)
    cols_csv = ", ".join(common_cols)
    c.execute(f"INSERT OR IGNORE INTO articles ({cols_csv}) SELECT {cols_csv} FROM articles_migration_tmp")
    c.execute("DROP TABLE IF EXISTS articles_migration_tmp")


def _ensure_schema_on_conn(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    c.execute("PRAGMA table_info(articles)")
    existing_cols = {row[1] for row in c.fetchall()}
    if not existing_cols:
        _create_fresh_articles_table(c)
    else:
        for col_name, col_def in (REQUIRED_COLUMNS.items() if isinstance(REQUIRED_COLUMNS, dict) else REQUIRED_COLUMNS):
            if col_name not in existing_cols and col_name in _ALLOWED_MIGRATION_COLS:
                col_def_clean = col_def.replace(" UNIQUE", "")
                try:
                    c.execute(f"ALTER TABLE articles ADD COLUMN {col_name} {col_def_clean}")
                except sqlite3.OperationalError:
                    _rebuild_articles_table_safely(conn)
                    break

    c.execute("CREATE INDEX IF NOT EXISTS idx_pub_ts ON articles(pub_timestamp DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_created_at ON articles(created_at DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_platform ON articles(platform)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_geo_region ON articles(geo_region)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_geo_country ON articles(geo_country)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_custom_target ON articles(is_custom_target)")
    _ensure_fts5_index(conn)
    conn.commit()


def load_telegram_sent_ledger() -> set[str]:
    if os.path.exists(TELEGRAM_LEDGER_FILE):
        try:
            with open(TELEGRAM_LEDGER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return set(str(x) for x in data if x)
        except Exception as exc:
            logger.warning("Failed to load Telegram ledger: %s", exc)
    return set()


def save_telegram_sent_ledger(keys_set: set[str]) -> None:
    try:
        trimmed = list(keys_set)[-6000:]
        tmp_p = TELEGRAM_LEDGER_FILE + ".tmp"
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, ensure_ascii=False)
        os.replace(tmp_p, TELEGRAM_LEDGER_FILE)
    except Exception as exc:
        logger.error("Failed to save Telegram ledger: %s", exc)


def invalidate_articles_cache() -> None:
    try:
        rt = get_shared_runtime()
        rt["_articles_cache_ts"] = 0
        rt["_articles_cache_data"] = None
    except Exception:
        pass


def purge_invalid_articles_from_db(db_path: Optional[str] = None) -> None:
    lock = get_db_lock()
    current_targets = load_custom_targets()
    with lock:
        try:
            conn = _open_sqlite_conn(db_path)
            _ensure_schema_on_conn(conn)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute(
                "SELECT id, url, title, summary, raw_snippet, platform, source_name, is_custom_target, category FROM articles"
            )
            bad_ids = []
            for r in c.fetchall():
                d = dict(r)
                is_tgt = bool(d.get("is_custom_target", 0))
                if d.get("category") != "رصد حر بالويب" and not is_strictly_judicial_and_clean(
                    d.get("title", ""),
                    f"{d.get('summary', '')} {d.get('raw_snippet', '')}",
                    d.get("url", ""),
                    "",
                    is_target=is_tgt,
                    is_international=(d.get("platform") == "صحافة دولية"),
                ):
                    bad_ids.append((d["id"],))
                elif is_tgt and not belongs_to_any_custom_target(d, current_targets):
                    bad_ids.append((d["id"],))
            if bad_ids:
                c.executemany("DELETE FROM articles WHERE id = ?", bad_ids)
                conn.commit()
            conn.close()
        except Exception as exc:
            logger.warning("Error purging invalid articles: %s", exc)


def deduplicate_and_seed_telegram_ledger(db_path: Optional[str] = None) -> None:
    lock = get_db_lock()
    with lock:
        ledger = load_telegram_sent_ledger()
        ledger_changed = False
        try:
            conn = _open_sqlite_conn(db_path)
            _ensure_schema_on_conn(conn)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("SELECT * FROM articles ORDER BY created_at ASC, id ASC")
            rows = [dict(r) for r in c.fetchall()]
            seen_keys: set[str] = set()
            dup_ids = []
            for row in rows:
                dkeys = compute_article_dedup_keys(row.get("title", ""), row.get("url", ""))
                if dkeys & seen_keys:
                    dup_ids.append((row["id"],))
                else:
                    seen_keys.update(dkeys)
                if dkeys - ledger:
                    ledger.update(dkeys)
                    ledger_changed = True
            if dup_ids:
                c.executemany("DELETE FROM articles WHERE id = ?", dup_ids)
            c.execute("UPDATE articles SET telegram_sent = 1 WHERE telegram_sent IS NULL OR telegram_sent = 0")
            conn.commit()
            conn.close()
        except Exception as exc:
            logger.warning("Deduplication error: %s", exc)

        if ledger_changed:
            save_telegram_sent_ledger(ledger)


def sync_db_to_json(conn=None, db_path: Optional[str] = None) -> None:
    lock = get_db_lock()
    with lock:
        try:
            existing_map: Dict[str, dict] = {}
            if os.path.exists(ARCHIVE_JSON_FILE):
                try:
                    with open(ARCHIVE_JSON_FILE, "r", encoding="utf-8") as f:
                        old_data = json.load(f)
                    if isinstance(old_data, list):
                        for item in old_data:
                            if isinstance(item, dict) and item.get("url"):
                                existing_map[item["url"]] = item
                except Exception as exc:
                    logger.warning("Failed reading existing archive JSON: %s", exc)

            own_conn = conn is None
            if own_conn:
                conn = _open_sqlite_conn(db_path)
            _ensure_schema_on_conn(conn)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("""
                SELECT url, title, platform, source_name, category, summary, raw_snippet,
                       sentiment, relevance_score, pub_date, pub_timestamp, created_at,
                       is_custom_target, image_url, telegram_sent,
                       geo_region, geo_city, geo_country
                FROM articles
                ORDER BY pub_timestamp DESC
                LIMIT 2000
            """)
            for r in c.fetchall():
                d = dict(r)
                if d.get("url"):
                    existing_map[d["url"]] = d
            if own_conn:
                conn.close()

            merged_list = sorted(
                existing_map.values(),
                key=lambda x: float(x.get("pub_timestamp", 0)),
                reverse=True,
            )[:2000]
            tmp_file = ARCHIVE_JSON_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(merged_list, f, ensure_ascii=False, indent=2)
            os.replace(tmp_file, ARCHIVE_JSON_FILE)

            # Mirror runtime DB back to REPO_DB_FILE so GitHub Actions cache stays fresh
            active_db = db_path or DB_FILE
            if os.path.abspath(active_db) != os.path.abspath(REPO_DB_FILE) and os.path.exists(active_db):
                try:
                    shutil.copyfile(active_db, REPO_DB_FILE)
                except OSError:
                    pass
        except Exception as exc:
            logger.error("Failed syncing DB to JSON: %s", exc)


def restore_db_from_json_if_needed(db_path: Optional[str] = None) -> None:
    lock = get_db_lock()
    with lock:
        try:
            conn = _open_sqlite_conn(db_path)
            _ensure_schema_on_conn(conn)
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM articles")
            count = c.fetchone()[0]
            if count == 0 and os.path.exists(ARCHIVE_JSON_FILE):
                with open(ARCHIVE_JSON_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list) and data:
                    explicit_cols = (
                        "url", "title", "platform", "source_name", "category", "summary", "raw_snippet",
                        "sentiment", "relevance_score", "pub_date", "pub_timestamp", "created_at",
                        "is_custom_target", "image_url", "telegram_sent", "geo_region", "geo_city", "geo_country",
                    )
                    placeholders = ", ".join(["?"] * len(explicit_cols))
                    cols_csv = ", ".join(explicit_cols)
                    for item in data:
                        if not isinstance(item, dict) or not item.get("url"):
                            continue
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
                            float(item.get("pub_timestamp", time.time())),
                            float(item.get("created_at", time.time())),
                            int(item.get("is_custom_target", 0)),
                            item.get("image_url", ""),
                            int(item.get("telegram_sent", 1)),
                            item.get("geo_region", ""),
                            item.get("geo_city", ""),
                            item.get("geo_country", ""),
                        ]
                        c.execute(
                            f"INSERT OR IGNORE INTO articles ({cols_csv}) VALUES ({placeholders})",
                            vals,
                        )
                    conn.commit()
            conn.close()
        except Exception as exc:
            logger.warning("Failed restoring DB from JSON: %s", exc)


def init_db(force: bool = False, db_path: Optional[str] = None) -> None:
    rt = get_shared_runtime()
    if rt.get("_db_initialized") and not force and db_path is None:
        return
    lock = get_db_lock()
    with lock:
        target_db = db_path or DB_FILE
        if db_path is None and os.path.exists(REPO_DB_FILE) and not os.path.exists(target_db):
            try:
                shutil.copyfile(REPO_DB_FILE, target_db)
            except OSError as exc:
                logger.warning("Could not copy repo DB to runtime path: %s", exc)
        conn = _open_sqlite_conn(target_db)
        _ensure_schema_on_conn(conn)
        conn.close()
        restore_db_from_json_if_needed(target_db)
        purge_invalid_articles_from_db(target_db)
        deduplicate_and_seed_telegram_ledger(target_db)
        if db_path is None:
            rt["_db_initialized"] = True


def search_articles_fts5(
    query: str,
    limit: int = 50,
    offset: int = 0,
    platform: Optional[str] = None,
    geo_region: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fast SQLite FTS5 search with SQL-level pagination and optional platform/region filters."""
    q = re.sub(r'["\'*():^~+-]+', " ", (query or "").strip())
    tokens = [t for t in q.split() if len(t) >= 2]
    if not tokens:
        return []
    fts_expr = " AND ".join(f'"{t}"*' for t in tokens[:8])

    lock = get_db_lock()
    with lock:
        conn = _open_sqlite_conn(db_path)
        _ensure_schema_on_conn(conn)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        where_clauses = ["articles_fts MATCH ?"]
        params: List[Any] = [fts_expr]
        if platform and platform != "الكل":
            where_clauses.append("a.platform = ?")
            params.append(platform)
        if geo_region and geo_region != "الكل":
            where_clauses.append("(a.geo_region = ? OR a.geo_city = ?)")
            params.extend([geo_region, geo_region])

        sql = f"""
            SELECT a.*
            FROM articles a
            JOIN articles_fts ON a.id = articles_fts.rowid
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25(articles_fts), a.pub_timestamp DESC
            LIMIT ? OFFSET ?
        """
        params.extend([int(limit), int(offset)])
        try:
            c.execute(sql, params)
            rows = [dict(r) for r in c.fetchall()]
        except sqlite3.OperationalError as exc:
            logger.warning("FTS5 query fallback due to error: %s", exc)
            rows = []
        finally:
            conn.close()
        return rows


def fetch_articles_paginated(
    limit: int = 20,
    offset: int = 0,
    platform: Optional[str] = None,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    sort_by: str = "pub_timestamp",
    ascending: bool = False,
    db_path: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """SQL-level filtered & paginated article fetch returning (rows, total_count)."""
    order_col = "created_at" if sort_by == "created_at" else "pub_timestamp"
    direction = "ASC" if ascending else "DESC"

    where_clauses: List[str] = []
    params: List[Any] = []
    if platform:
        where_clauses.append("platform = ?")
        params.append(platform)
    if since_ts is not None:
        where_clauses.append("pub_timestamp >= ?")
        params.append(float(since_ts))
    if until_ts is not None:
        where_clauses.append("pub_timestamp < ?")
        params.append(float(until_ts))

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    lock = get_db_lock()
    with lock:
        conn = _open_sqlite_conn(db_path)
        _ensure_schema_on_conn(conn)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM articles {where_sql}", params)
        total = int(c.fetchone()[0])
        c.execute(
            f"SELECT * FROM articles {where_sql} ORDER BY {order_col} {direction}, id DESC LIMIT ? OFFSET ?",
            params + [int(limit), int(offset)],
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
    return rows, total


def fetch_articles_from_db(use_cache: bool = True, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetch deduplicated articles with 20s runtime caching."""
    rt = None
    if db_path is None:
        try:
            rt = get_shared_runtime()
            if (
                use_cache
                and rt.get("_articles_cache_data") is not None
                and (time.time() - float(rt.get("_articles_cache_ts", 0))) < 20.0
            ):
                return list(rt["_articles_cache_data"])
        except Exception:
            rt = None

    lock = get_db_lock()
    current_targets = load_custom_targets()
    with lock:
        db_rows: List[Dict[str, Any]] = []
        try:
            conn = _open_sqlite_conn(db_path)
            _ensure_schema_on_conn(conn)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("SELECT * FROM articles ORDER BY pub_timestamp DESC, id DESC LIMIT 1500")
            for r in c.fetchall():
                d = dict(r)
                is_tgt = bool(d.get("is_custom_target", 0))
                if d.get("category") != "رصد حر بالويب" and not is_strictly_judicial_and_clean(
                    d.get("title", ""),
                    f"{d.get('summary', '')} {d.get('raw_snippet', '')}",
                    d.get("url", ""),
                    "",
                    is_target=is_tgt,
                    is_international=(d.get("platform") == "صحافة دولية"),
                ):
                    continue
                if is_tgt and not belongs_to_any_custom_target(d, current_targets):
                    continue
                if not d.get("geo_region") or not d.get("geo_country"):
                    _gr, _gc, _gcn = geoparse_article_location(
                        d.get("title", ""),
                        f"{d.get('summary', '')} {d.get('raw_snippet', '')}",
                        d.get("url", ""),
                        d.get("source_name", ""),
                        d.get("platform", ""),
                    )
                    d["geo_region"] = d.get("geo_region") or _gr
                    d["geo_city"] = d.get("geo_city") or _gc
                    d["geo_country"] = d.get("geo_country") or _gcn
                db_rows.append(d)
            conn.close()
        except Exception as exc:
            logger.error("Error fetching articles from DB: %s", exc)

        if db_rows:
            unique_rows = []
            seen_display_keys: set[str] = set()
            for r in db_rows:
                dk = compute_article_dedup_keys(r.get("title", ""), r.get("url", ""))
                if dk & seen_display_keys:
                    continue
                seen_display_keys.update(dk)
                unique_rows.append(r)
            if rt is not None:
                rt["_articles_cache_data"] = unique_rows
                rt["_articles_cache_ts"] = time.time()
            return list(unique_rows)

        return []
