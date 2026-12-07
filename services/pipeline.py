"""Article processing pipeline, enrichment, persistence, and background monitoring daemon."""

from __future__ import annotations

import os
import sqlite3
import threading
import time

import requests

from config.constants import INTERVAL_MAP
from config.settings import (
    load_credentials,
    load_custom_targets,
    load_monitor_state,
    save_monitor_state,
)
from core.database import (
    _ensure_schema_on_conn,
    _open_sqlite_conn,
    invalidate_articles_cache,
    load_telegram_sent_ledger,
    save_telegram_sent_ledger,
    sync_db_to_json,
)
from core.logging_config import get_logger
from core.runtime import get_db_lock, get_scan_lock, get_shared_runtime
from core.security import sanitize_href_url
from core.text_utils import (
    _is_predominantly_arabic,
    belongs_to_any_custom_target,
    clean_display_text,
    clean_social_post_url,
    compute_article_dedup_keys,
    detect_article_country_and_topic,
    extract_thumbnail_for_item,
    geoparse_article_location,
    is_strictly_judicial_and_clean,
    is_summary_just_title,
)
from scrapers.http_client import enrich_item_content_and_image
from scrapers.osint import scrape_gdelt_live_events, scrape_telegram_osint_channels
from scrapers.press import scrape_international_press, scrape_moroccan_press
from scrapers.social import (
    scrape_custom_targets,
    scrape_facebook_platform,
    scrape_other_platforms,
    scrape_x_platform,
    scrape_youtube_platform,
)
from services.ai_analyzer import _ensure_arabic_title_and_summary, analyze_with_gemini
from services.telegram_bot import (
    _send_telegram_batch_digest_bulletin,
    _telegram_bot_updates_listener,
    check_and_run_scheduled_daily_report,
    send_telegram_alert,
)

logger = get_logger("al_marsad.pipeline")

def upgrade_incomplete_existing_articles(cfg: dict, max_upgrades: int = 12):
  lock = get_db_lock()
  to_upgrade = []
  generic_markers = (
      "أفادت تقارير صادرة عن",
      "تفيد المعطيات الواردة عبر",
      "متابعة إعلامية وقضائية دولية",
      "متابعة قضائية دولية: مستجدات",
      "تقرير قضائي دولي:",
      "تقرير قضائي:",
  )
  with lock:
    try:
      conn = _open_sqlite_conn()
      _ensure_schema_on_conn(conn)
      conn.row_factory = sqlite3.Row
      c = conn.cursor()
      c.execute(
          "SELECT id, title, summary, source_name, platform, url, raw_snippet, image_url, category "
          "FROM articles ORDER BY pub_timestamp DESC LIMIT 60"
      )
      for r in c.fetchall():
        d = dict(r)
        t_cur = d.get("title", "")
        s_cur = d.get("summary", "")
        missing_img = not (d.get("image_url") or "").strip()
        bad_sum = is_summary_just_title(t_cur, s_cur) or any(gm in s_cur for gm in generic_markers) or (not _is_predominantly_arabic(s_cur))
        foreign_title = not _is_predominantly_arabic(t_cur)
        if missing_img or bad_sum or foreign_title:
          to_upgrade.append(d)
          if len(to_upgrade) >= max_upgrades:
            break
      conn.close()
    except Exception:
      pass

  if not to_upgrade:
    return

  api_key = (cfg.get("gemini_api_key") or "").strip()
  upgraded_records = []
  for item in to_upgrade:
    if is_stop_requested():
      break
    enrich_item_content_and_image(item)
    ai_res = analyze_with_gemini(item, api_key)
    new_t = clean_display_text(ai_res.get("translated_title") or item.get("title", ""))
    new_s = clean_display_text(ai_res.get("summary") or item.get("summary", ""))
    if new_t:
      item["title"] = new_t
    if new_s:
      item["summary"] = new_s
    if ai_res.get("category"):
      item["category"] = ai_res["category"]
    upgraded_records.append(item)

  if upgraded_records:
    with lock:
      try:
        conn = _open_sqlite_conn()
        c = conn.cursor()
        for rec in upgraded_records:
          c.execute(
              "UPDATE articles SET title = ?, summary = ?, category = ?, image_url = ?, raw_snippet = ?, url = ? WHERE id = ?",
              (
                  rec["title"],
                  rec["summary"],
                  rec.get("category", "شؤون قضائية"),
                  rec.get("image_url", ""),
                  rec.get("raw_snippet", ""),
                  rec.get("url", ""),
                  rec["id"],
              ),
          )
        conn.commit()
        conn.close()
      except Exception:
        pass
    sync_db_to_json()


def quick_process_and_save(
    items: list, cfg: dict, is_target_run: bool = False, open_web_keyword: bool = False
) -> int:
  if not items:
    upgrade_incomplete_existing_articles(cfg, max_upgrades=6)
    return 0

  existing_dedup_keys = set()
  non_target_url_map = {}
  current_targets = load_custom_targets()
  lock = get_db_lock()
  with lock:
    try:
      conn = _open_sqlite_conn()
      _ensure_schema_on_conn(conn)
      c = conn.cursor()
      c.execute("SELECT id, url, title, platform, is_custom_target FROM articles")
      for r_id, r_url, r_title, r_plat, r_tgt in c.fetchall():
        base_keys = compute_article_dedup_keys(r_title or "", r_url or "")
        plat_scope = r_plat or "الصحف"
        tgt_scope = int(r_tgt or 0)
        for bk in base_keys:
          existing_dedup_keys.add(f"{plat_scope}::{tgt_scope}::{bk}")
          if bk.startswith("raw_u:") or bk.startswith("pid:"):
            existing_dedup_keys.add(f"global::{tgt_scope}::{bk}")
            if tgt_scope == 0:
              non_target_url_map[bk] = r_id
      conn.close()
    except Exception:
      pass

  kw_filter = cfg.get("keywords_input", "")
  candidates = []
  seen_batch_keys = set()
  for it in sorted(
      items, key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True
  ):
    u = (it.get("url") or "").strip()
    t = clean_display_text(it.get("title") or "")
    s_raw = clean_display_text(it.get("raw_snippet") or "")
    is_tgt = bool(is_target_run or it.get("is_custom_target"))
    if not u or not t:
      continue
    if not open_web_keyword and not is_strictly_judicial_and_clean(
        t, s_raw, u, kw_filter if not is_tgt else "", is_target=is_tgt
    ):
      continue
    if is_tgt and not belongs_to_any_custom_target(it, current_targets):
      continue

    p_scope = it.get("platform", "الصحف")
    t_scope = 1 if is_tgt else 0
    base_pre_keys = compute_article_dedup_keys(t, u)
    # إذا كان الرصد مخصصاً وكان المنشور موجوداً مسبقاً كمنشور عام غير مخصص، نقوم بترقيته ليظهر في تبويب المخصص أيضاً
    if is_tgt:
      for bpk in base_pre_keys:
        if bpk in non_target_url_map:
          with lock:
            try:
              conn_up = _open_sqlite_conn()
              conn_up.execute(
                  "UPDATE articles SET is_custom_target = 1, url = ?, source_name = ? WHERE id = ?",
                  (u, clean_display_text(it.get("source_name") or p_scope), non_target_url_map[bpk]),
              )
              conn_up.commit()
              conn_up.close()
            except Exception:
              pass
    pre_keys = {f"{p_scope}::{t_scope}::{k}" for k in base_pre_keys} | {
        f"global::{t_scope}::{k}" for k in base_pre_keys if k.startswith("raw_u:") or k.startswith("pid:")
    }
    # الفحص الأول قبل فك الروابط: إذا كان الخبر مرصوداً سابقاً في نفس القسم نتخطاه فوراً ليبقى 24 ساعة من وقت رصده الأول ثم يحال للأرشيف
    if (pre_keys & existing_dedup_keys) or (pre_keys & seen_batch_keys):
      continue

    seen_batch_keys.update(pre_keys)
    it["title"] = t
    candidates.append(it)

  if not candidates:
    upgrade_incomplete_existing_articles(cfg, max_upgrades=6)
    return 0

  api_key = (cfg.get("gemini_api_key") or "").strip()
  prepared_rows = []
  post_enrich_seen_keys = set()
  ai_calls = 0
  enrichment_calls = 0

  for it in candidates:
    if is_stop_requested():
      break
    normalize_press_platform_and_source(it)
    plat = it.get("platform", "الصحف")
    src = clean_display_text(it.get("source_name") or plat)

    is_foreign_it = not _is_predominantly_arabic(it.get("title", "")) or (plat == "صحافة دولية")
    if enrichment_calls < 18 or (is_foreign_it and len(clean_display_text(it.get("raw_snippet") or "")) < 140 and enrichment_calls < 35):
      enrichment_calls += 1
      enrich_item_content_and_image(it)

    # الفحص الثاني بعد فك روابط Google News وتحديث العنوان والرابط النهائي: يمنع دخول أي خبر مكرر بعد فك التوجيه
    t_scope_post = 1 if (is_target_run or it.get("is_custom_target")) else 0
    base_post_keys = compute_article_dedup_keys(it.get("title", ""), it.get("url", ""))
    post_keys = {f"{plat}::{t_scope_post}::{k}" for k in base_post_keys} | {
        f"global::{t_scope_post}::{k}" for k in base_post_keys if k.startswith("raw_u:") or k.startswith("pid:")
    }
    if (post_keys & existing_dedup_keys) or (post_keys & post_enrich_seen_keys):
      continue
    post_enrich_seen_keys.update(post_keys)

    raw_snip = clean_display_text(it.get("raw_snippet") or "")
    img_url = (it.get("image_url") or "").strip()

    if open_web_keyword:
      ar_t_kw, ar_s_kw = _ensure_arabic_title_and_summary(it, fast_render=False)
      ai_res = {
          "translated_title": ar_t_kw or it.get("title", ""),
          "summary": ar_s_kw or raw_snip,
          "sentiment": "محايد",
          "category": "رصد حر بالويب",
          "relevance_score": 95,
      }
    elif ai_calls < 20 and api_key:
      ai_res = analyze_with_gemini(it, api_key)
      ai_calls += 1
    else:
      det_country, det_topic = detect_article_country_and_topic(
          it.get("title", ""), raw_snip, it.get("url", ""), src, plat
      )
      is_for_t = not _is_predominantly_arabic(it.get("title", ""))
      ar_t_fall = translate_foreign_title_to_arabic_rulebased(it.get("title", "")) if is_for_t else it["title"]
      ai_res = {
          "translated_title": ar_t_fall,
          "summary": build_extractive_arabic_summary(
              ar_t_fall, raw_snip, plat, src
          ),
          "sentiment": "محايد",
          "category": det_topic,
          "relevance_score": 86,
      }

    pub_str = it.get("pub_date") or ""
    pub_ts = float(it.get("pub_timestamp") or 0)
    if pub_ts <= 0 or not pub_str:
      pub_str, pub_ts = extract_date_from_url_or_text(
          it.get("url", ""), raw_snip, pub_str, fallback_offset_sec=3600
      )

    final_display_title = clean_display_text(ai_res.get("translated_title") or it["title"])
    _geo_r = clean_display_text(it.get("geo_region") or "")
    _geo_c = clean_display_text(it.get("geo_city") or "")
    _geo_cn = clean_display_text(it.get("geo_country") or "")
    if not _geo_r or not _geo_cn:
      _geo_r, _geo_c, _geo_cn = geoparse_article_location(
          final_display_title,
          f"{ai_res.get('summary', '')} {raw_snip}",
          it.get("url", ""),
          src,
          plat,
      )

    record = {
        "title": final_display_title,
        "summary": clean_display_text(ai_res["summary"]),
        "source_name": src,
        "platform": plat,
        "url": (it.get("url") or "").strip(),
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "sentiment": clean_display_text(ai_res["sentiment"]),
        "category": clean_display_text(ai_res["category"]),
        "relevance_score": int(ai_res["relevance_score"]),
        "is_custom_target": (
            1 if (is_target_run or it.get("is_custom_target")) else 0
        ),
        "raw_snippet": raw_snip[:1200],
        "image_url": img_url,
        "geo_region": _geo_r,
        "geo_city": _geo_c,
        "geo_country": _geo_cn,
        "created_at": time.time(),
        "telegram_sent": 0,
    }
    _ar_t_final, _ar_s_final = _ensure_arabic_title_and_summary(record)
    if _ar_t_final:
      record["title"] = _ar_t_final
    if _ar_s_final:
      record["summary"] = _ar_s_final
    prepared_rows.append(record)

  if not prepared_rows:
    return 0

  added_items = []
  with lock:
    for attempt in range(3):
      conn = None
      try:
        conn = _open_sqlite_conn()
        if attempt == 0:
          _ensure_schema_on_conn(conn)
        elif attempt == 1:
          _rebuild_articles_table_safely(conn)
        c = conn.cursor()
        for rec in prepared_rows:
          base_rec_keys = compute_article_dedup_keys(rec["title"], rec["url"])
          rec_keys = {f"{rec['platform']}::{rec['is_custom_target']}::{k}" for k in base_rec_keys}
          if rec_keys & existing_dedup_keys:
            continue
          c.execute(
              """
                        INSERT OR IGNORE INTO articles (
                            title, summary, source_name, platform, url,
                            pub_date, pub_timestamp, sentiment, category,
                            relevance_score, is_custom_target, raw_snippet,
                            image_url, geo_region, geo_city, geo_country, created_at, telegram_sent
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
              (
                  rec["title"],
                  rec["summary"],
                  rec["source_name"],
                  rec["platform"],
                  rec["url"],
                  rec["pub_date"],
                  rec["pub_timestamp"],
                  rec["sentiment"],
                  rec["category"],
                  rec["relevance_score"],
                  rec["is_custom_target"],
                  rec["raw_snippet"],
                  rec["image_url"],
                  rec.get("geo_region", ""),
                  rec.get("geo_city", ""),
                  rec.get("geo_country", ""),
                  rec["created_at"],
                  0,
              ),
          )
          if c.rowcount and c.rowcount > 0:
            existing_dedup_keys.update(rec_keys)
            added_items.append(rec)
        conn.commit()
        conn.close()
        break
      except Exception:
        if conn is not None:
          try:
            conn.close()
          except Exception:
            pass
        time.sleep(0.25)

  upgrade_incomplete_existing_articles(cfg, max_upgrades=4)

  if added_items:
    # إرسال بطاقة موجز مجمعة ومصنفة بأزرار الدول والوسائل أولاً
    if len(added_items) >= 2:
      _send_telegram_batch_digest_bulletin(added_items, cfg)
    for rec in added_items[:8]:
      sent_ok = send_telegram_alert(rec, cfg)
      rec["telegram_sent"] = 1
      # حتى لو تجاوز العدد 10 في دفعة واحدة، نسجل البقية في السجل حتى لا ترسل في الدورات التلقائية اللاحقة كأخبار قديمة
    with lock:
      ledger_now = load_telegram_sent_ledger()
      for rec in added_items:
        rec["telegram_sent"] = 1
        ledger_now.update(compute_article_dedup_keys(rec["title"], rec["url"]))
      save_telegram_sent_ledger(ledger_now)
      try:
        conn = _open_sqlite_conn()
        c = conn.cursor()
        c.executemany(
            "UPDATE articles SET telegram_sent = 1 WHERE url = ?",
            [(r["url"],) for r in added_items],
        )
        conn.commit()
        conn.close()
      except Exception:
        pass
    sync_db_to_json(extra_items=added_items)

  return len(added_items)


# =====================================================================
# 11. محرك الرصد الدوري الأوتوماتيكي (خلفية السيرفر + GitHub Actions)
# =====================================================================
def run_headless_background_cycle() -> int:
  scan_lock = get_scan_lock()
  if not scan_lock.acquire(blocking=False):
    return 0

  try:
    rt = get_shared_runtime()
    rt["bg_scanning"] = True
  except Exception:
    rt = None

  try:
    init_db()
    cfg = load_credentials()
    targets = load_custom_targets()
    kw = cfg.get("keywords_input", "")
    s_period = cfg.get("search_period", "آخر 7 أيام")

    m_state = load_monitor_state()
    m_state["last_auto_run"] = time.time()
    save_monitor_state(m_state)

    raw_items = []
    raw_items.extend(scrape_moroccan_press(kw, s_period))
    raw_items.extend(scrape_international_press(kw, s_period))
    raw_items.extend(scrape_telegram_osint_channels(kw, s_period, channels=_get_configured_osiris_tg_channels(cfg)))
    if cfg.get("enable_gdelt", True):
      raw_items.extend(scrape_gdelt_live_events(kw, s_period))
    raw_items.extend(scrape_youtube_platform(kw, s_period))
    raw_items.extend(scrape_facebook_platform(kw, s_period))
    raw_items.extend(scrape_x_platform(kw, s_period))
    raw_items.extend(scrape_other_platforms(kw, s_period))

    added_general = quick_process_and_save(raw_items, cfg, is_target_run=False)

    added_targets = 0
    if targets:
      t_items = scrape_custom_targets(targets, kw, s_period)
      added_targets = quick_process_and_save(t_items, cfg, is_target_run=True)

    total_added = added_general + added_targets
    m_state = load_monitor_state()
    m_state["last_auto_run"] = time.time()
    m_state["last_auto_added"] = total_added
    m_state["total_auto_cycles"] = int(m_state.get("total_auto_cycles", 0)) + 1
    save_monitor_state(m_state)
    return total_added
  except Exception:
    return 0
  finally:
    if rt is not None:
      rt["bg_scanning"] = False
    try:
      scan_lock.release()
    except Exception:
      pass



# =====================================================================
# محرك منع السبات التلقائي (Active Keep-Alive & Self-Ping Engine)
# =====================================================================
def _detect_public_app_url() -> str:
  """اكتشاف الرابط العام للمنصة تلقائياً لمنع دخولها في وضع السبات."""
  try:
    cfg_u = str(load_credentials().get("app_public_url") or "").strip()
    if cfg_u.startswith("http"):
      return cfg_u.rstrip("/")
  except Exception:
    pass
  for env_k in ("STREAMLIT_APP_URL", "APP_PUBLIC_URL", "RENDER_EXTERNAL_URL", "PUBLIC_URL"):
    ev = os.environ.get(env_k, "").strip()
    if ev.startswith("http"):
      return ev.rstrip("/")
  if st is not None:
    try:
      hdrs = getattr(st, "context", None) and getattr(st.context, "headers", None)
      if hdrs:
        host = (hdrs.get("X-Forwarded-Host") or hdrs.get("Host") or "").strip()
        proto = (hdrs.get("X-Forwarded-Proto") or "https").strip()
        if host and "localhost" not in host and "127.0.0.1" not in host:
          detected = f"{proto}://{host}".rstrip("/")
          try:
            c_curr = load_credentials()
            if not c_curr.get("app_public_url"):
              c_curr["app_public_url"] = detected
              save_credentials(c_curr)
          except Exception:
            pass
          return detected
    except Exception:
      pass
  return ""


def _ping_keep_alive_endpoints():
  """إرسال نبضات دورية (Self-Ping كل 90 ثانية) للخادم المحلي والرابط العام لمنع السبات نهائياً."""
  rt = get_shared_runtime()
  port = os.environ.get("PORT") or os.environ.get("STREAMLIT_SERVER_PORT") or "8501"
  targets_to_ping = [
      f"http://127.0.0.1:{port}/_stcore/health",
      f"http://127.0.0.1:{port}/_stcore/stream",
      f"http://127.0.0.1:{port}/",
  ]
  pub_u = _detect_public_app_url()
  if pub_u and pub_u.startswith("http"):
    targets_to_ping.insert(0, f"{pub_u}/_stcore/health")
    targets_to_ping.insert(1, f"{pub_u}/")

  ping_headers = dict(DEFAULT_HEADERS)
  ping_headers.update({
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AlMarsadKeepAlive/3.0",
      "Cache-Control": "no-cache",
  })
  for ping_u in targets_to_ping:
    try:
      requests.get(ping_u, headers=ping_headers, timeout=4.0)
    except Exception:
      pass
  rt["last_keepalive_ping_ts"] = time.time()
def ensure_background_daemon():
  rt = get_shared_runtime()
  # التحقق الدائم من أن خادم استماع بوت تلغرام يعمل فعلياً في الخلفية
  if os.environ.get("DISABLE_EMBEDDED_BOT_LISTENER", "0") != "1" and not any(th.name == "TelegramBotListener_v3" and th.is_alive() for th in threading.enumerate()):
    try:
      threading.Thread(
          target=_telegram_bot_updates_listener,
          daemon=True,
          name="TelegramBotListener_v3",
      ).start()
    except Exception:
      pass

  if rt.get("daemon_started", False):
    return
  rt["daemon_started"] = True

  def _daemon_loop():
    time.sleep(5)
    last_keepalive = 0.0
    while True:
      now_t = time.time()
      # إرسال نبضة منع السبات كل 90 ثانية لضمان بقاء السيرفر نشطاً
      if now_t - last_keepalive >= 90:
        last_keepalive = now_t
        try:
          _ping_keep_alive_endpoints()
        except Exception:
          pass
      try:
        cfg = load_credentials()
        if cfg.get("auto_monitor", True):
          interval_sec = INTERVAL_MAP.get(
              cfg.get("monitor_interval", "كل ساعة"), 3600
          )
          state = load_monitor_state()
          last_run = float(state.get("last_auto_run", 0))
          if time.time() - last_run >= interval_sec:
            run_headless_background_cycle()
        check_and_run_scheduled_daily_report()
      except Exception:
        pass
      time.sleep(15)

  t = threading.Thread(
      target=_daemon_loop, daemon=True, name="JusticeAutoMonitor"
  )
  t.start()


