"""Al-Marsad Al-Qadai — Executive Modular Streamlit Application (Phase 4 UI/UX Overhaul)."""

from __future__ import annotations

import html
import json
import os
import concurrent.futures
import threading
import time

import streamlit as st

from config.constants import (
    ARCHIVE_JSON_FILE,
    DEFAULT_OSIRIS_TELEGRAM_CHANNELS,
    INTERVAL_MAP,
    SEARCH_PERIOD_MAP,
)
from config.settings import (
    load_credentials,
    load_custom_targets,
    load_monitor_state,
    save_credentials,
    save_custom_targets,
)
from core.archive_sync import push_archive_snapshot_to_data_branch, sync_from_github_data_branch
from core.database import (
    init_db,
    invalidate_articles_cache,
    purge_invalid_articles_from_db,
    search_articles_fts5,
)
from core.logging_config import get_logger
from core.runtime import (
    clear_stop_scan,
    get_shared_runtime,
    is_stop_requested,
    request_stop_scan,
)
from core.security import (
    hash_admin_secret,
    validate_backup_payload,
    validate_public_url,
    verify_admin_secret,
)
from core.text_utils import (
    belongs_to_any_custom_target,
    clean_display_text,
    detect_article_country_and_topic,
    format_relative_arabic,
    normalize_press_platform_and_source,
    smart_search_articles,
)
from scrapers.osint import (
    inspect_domain_recon,
    scrape_gdelt_live_events,
    scrape_telegram_osint_channels,
    search_opensanctions_entities,
)
from scrapers.press import (
    scrape_international_press,
    scrape_moroccan_press,
    scrape_open_web_keyword,
)
from scrapers.social import (
    scrape_custom_targets,
    scrape_facebook_platform,
    scrape_other_platforms,
    scrape_x_platform,
    scrape_youtube_platform,
)
from scrapers.youtube_tracker import run_fast_youtube_rss_cycle
from services.ai_analyzer import _ensure_arabic_title_and_summary
from services.pipeline import (
    ensure_background_daemon,
    quick_process_and_save,
    run_headless_background_cycle,
)
from services.reports import (
    _get_morocco_now,
    build_daily_report_data,
    generate_report_docx_bytes,
    generate_report_pdf_bytes,
    generate_selected_articles_docx_bytes,
)
from services.telegram_bot import send_telegram_daily_press_review
from ui.components import (
    get_article_selection_key,
    get_cached_articles,
    inject_app_styles,
    render_article_cards,
    render_html,
)

logger = get_logger("al_marsad.app")

if os.environ.get("CRON_MODE") == "1":
    from workers.monitor_runner import main as run_worker_main
    raise SystemExit(run_worker_main())

st.set_page_config(
    page_title="المرصد القضائي",
    page_icon="⚖️",
    layout="wide",
    initial_sidebar_state="expanded",
)

init_db()
sync_from_github_data_branch(force=False)
ensure_background_daemon()
inject_app_styles()

# ---------------------------------------------------------------------
# 1. تحميل البيانات المخزنة مؤقتاً وتجهيز التصنيفات
# ---------------------------------------------------------------------
cfg = load_credentials()
custom_targets = load_custom_targets()
monitor_state = load_monitor_state()
rt_state = get_shared_runtime()

cache_bust = float(st.session_state.get("_ui_cache_bust", 0.0))
all_articles = get_cached_articles(cache_bust)
now_ts = time.time()

live_articles = []
archive_articles = []
for a in all_articles:
    pub_t = float(a.get("pub_timestamp", 0))
    mon_t = float(a.get("created_at") or pub_t)
    if (now_ts - mon_t) < 86400:
        live_articles.append(a)
    else:
        archive_articles.append(a)

live_articles.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
archive_articles.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)

for _a_live in live_articles:
    normalize_press_platform_and_source(_a_live)
    if _a_live.get("platform") == "صحافة دولية" and "_intl_country" not in _a_live:
        _c_tag, _t_tag = detect_article_country_and_topic(
            _a_live.get("title", ""),
            _a_live.get("raw_snippet", ""),
            _a_live.get("url", ""),
            _a_live.get("source_name", ""),
            "صحافة دولية",
        )
        _a_live["_intl_country"] = _c_tag
        _a_live["_intl_topic"] = _t_tag

press_live = [a for a in live_articles if a.get("platform") == "الصحف"]
intl_live = [a for a in live_articles if a.get("platform") == "صحافة دولية"]
fb_live = [a for a in live_articles if a.get("platform") == "فيسبوك"]
x_live = [a for a in live_articles if a.get("platform") == "إكس"]
yt_live = [a for a in live_articles if a.get("platform") == "يوتيوب"]
tg_osint_live = [a for a in live_articles if a.get("platform") == "تلغرام OSINT"]
other_live = [a for a in live_articles if a.get("platform") == "أخرى"]
_sel_period_key = st.session_state.get("session_search_period", cfg.get("search_period", "آخر 7 أيام"))
_target_max_age = float(SEARCH_PERIOD_MAP.get(_sel_period_key, {}).get("sec", 7 * 86400) or (7 * 86400))
target_live = [
    a for a in all_articles
    if int(a.get("is_custom_target", 0)) == 1
    and belongs_to_any_custom_target(a, custom_targets)
    and (
        _target_max_age <= 0
        or (now_ts - float(a.get("pub_timestamp") or a.get("created_at") or now_ts)) <= _target_max_age
        or (now_ts - float(a.get("created_at") or a.get("pub_timestamp") or now_ts)) < 86400
    )
]
target_live.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)

UNIFIED_MONITOR_OPTIONS = [
    ("all", "🌐 جميع الأخبار النشطة", "الرصد الشامل", len(live_articles)),
    ("press", "📰 الصحف الوطنية المغربية", "الصحف المغربية", len(press_live)),
    ("intl", "🌍 الصحافة الدولية (الكل)", "الصحافة الدولية", len(intl_live)),
    ("intl_ma", "🇲🇦 دولية تتطرق للمغرب", "دولية عن المغرب", len([a for a in intl_live if a.get("_intl_topic") == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب"])),
    ("intl_us", "🇺🇸 الصحافة الأمريكية", "الصحافة الأمريكية", len([a for a in intl_live if a.get("_intl_country") == "الولايات المتحدة"])),
    ("intl_fr", "🇫🇷 الصحافة الفرنسية", "الصحافة الفرنسية", len([a for a in intl_live if a.get("_intl_country") == "فرنسا"])),
    ("intl_es", "🇪🇸 الصحافة الإسبانية", "الصحافة الإسبانية", len([a for a in intl_live if a.get("_intl_country") == "إسبانيا"])),
    ("intl_dz", "🇩🇿 الصحافة الجزائرية", "الصحافة الجزائرية", len([a for a in intl_live if a.get("_intl_country") == "الجزائر"])),
    ("intl_gl", "🏛️ الهيئات والمحاكم الدولية", "الهيئات الدولية", len([a for a in intl_live if a.get("_intl_country") == "دولي"])),
    ("tg_osint", "✈️ قنوات تلغرام OSINT", "تلغرام OSINT", len(tg_osint_live)),
    ("yt", "🟥 منصة يوتيوب", "منصة يوتيوب", len(yt_live)),
    ("fb", "🟦 منصة فيسبوك", "منصة فيسبوك", len(fb_live)),
    ("x", "⬛ منصة إكس (X)", "منصة إكس", len(x_live)),
    ("other", "🟪 منصات رقمية أخرى", "منصات أخرى", len(other_live)),
    ("target", f"🎯 الرصد المخصص ({len(custom_targets)})", "الرصد المخصص", len(target_live)),
    ("archive", "🗄️ الأرشيف العام (+24 ساعة)", "الأرشيف العام", len(archive_articles)),
]
UNIFIED_KEY_TO_INFO = {m[0]: m for m in UNIFIED_MONITOR_OPTIONS}
UNIFIED_KEYS_LIST = [m[0] for m in UNIFIED_MONITOR_OPTIONS]

if "selected_nav_mode" not in st.session_state or st.session_state["selected_nav_mode"] not in UNIFIED_KEY_TO_INFO:
    st.session_state["selected_nav_mode"] = "all"
if "admin_settings_unlocked" not in st.session_state:
    st.session_state["admin_settings_unlocked"] = False
if "feed_page_limit" not in st.session_state:
    st.session_state["feed_page_limit"] = 15

is_admin = bool(st.session_state.get("admin_settings_unlocked", False))
triggered_mode = None


def _switch_active_view(mode_k: str) -> None:
    if mode_k in UNIFIED_KEY_TO_INFO:
        st.session_state["selected_nav_mode"] = mode_k
        st.session_state["sidebar_mode_selector"] = mode_k
        st.session_state["feed_page_limit"] = 15


def _bump_ui_cache() -> None:
    invalidate_articles_cache()
    try:
        get_cached_articles.clear()
    except Exception:
        pass
    st.session_state["_ui_cache_bust"] = time.time()


# ---------------------------------------------------------------------
# 2. الشريط الجانبي الأصلي القابل للطي (st.sidebar) — تصميم مؤسساتي نظيف
# ---------------------------------------------------------------------
with st.sidebar:
    render_html("""
    <div class="sidebar-brand-box" dir="rtl">
        <div class="sidebar-brand-title">⚖️ مركز التحكم والرصد</div>
        <div class="sidebar-brand-sub">إدارة مصادر الرصد اليدوي والمزامنة السحابية وإعدادات المشرف</div>
    </div>
    """)

    render_html('<div class="sidebar-group-label">📡 نطاق الرصد والتصفح</div>')

    def _on_dropdown_change():
        sel_val = st.session_state.get("sidebar_mode_selector", "all")
        st.session_state["selected_nav_mode"] = sel_val
        st.session_state["feed_page_limit"] = 15

    selected_mode_key = st.selectbox(
        "اختر القسم أو المنصة:",
        options=UNIFIED_KEYS_LIST,
        index=UNIFIED_KEYS_LIST.index(st.session_state["selected_nav_mode"]),
        format_func=lambda k: f"{UNIFIED_KEY_TO_INFO[k][1]} ({UNIFIED_KEY_TO_INFO[k][3]})",
        key="sidebar_mode_selector",
        on_change=_on_dropdown_change,
    )
    st.session_state["selected_nav_mode"] = selected_mode_key

    scan_target_key = "intl" if selected_mode_key.startswith("intl") else ("all" if selected_mode_key == "archive" else selected_mode_key)
    scan_target_short = UNIFIED_KEY_TO_INFO[selected_mode_key][2]

    if st.button(f"▶ تشغيل رصد ({scan_target_short})", key="sidebar_start_scan_btn", type="primary", use_container_width=True):
        clear_stop_scan()
        triggered_mode = scan_target_key

    c_sync, c_stop = st.columns(2, gap="small")
    with c_sync:
        if st.button("🔄 مزامنة", key="sidebar_cloud_sync_btn", use_container_width=True):
            with st.spinner("مزامنة الأرشيف..."):
                s_res = sync_from_github_data_branch(force=True)
            _bump_ui_cache()
            if s_res.get("synced"):
                st.success(f"+{s_res.get('added', 0)} جديد")
                st.rerun()
            elif not s_res.get("repo"):
                st.warning("أضف GITHUB_SYNC_REPO في Secrets")
            elif s_res.get("error"):
                st.error(s_res["error"])
            else:
                st.info("الأرشيف محدث (أو المستودع خاص ويحتاج GITHUB_SYNC_TOKEN)")
    with c_stop:
        if st.button("⏹ إيقاف", key="sidebar_stop_scan_btn", type="secondary", use_container_width=True):
            request_stop_scan()

    # رصد الويب بكلمة مفتاحية والفترة الزمنية
    render_html('<div class="sidebar-group-label">🎯 رصد الويب والفترة الزمنية</div>')
    kw_input_side = st.text_input(
        "كلمة مفتاحية للرصد (اختياري):",
        value=st.session_state.get("session_kw_input", cfg.get("keywords_input", "")),
        placeholder="مثال: محكمة النقض...",
        key="sidebar_kw_direct_input",
    )
    period_options = list(SEARCH_PERIOD_MAP.keys())
    curr_period = st.session_state.get("session_search_period", cfg.get("search_period", "آخر 7 أيام"))
    selected_period = st.selectbox(
        "الفترة الزمنية:",
        options=period_options,
        index=period_options.index(curr_period) if curr_period in period_options else 2,
        key="sidebar_period_direct_select",
    )
    st.session_state["session_kw_input"] = kw_input_side.strip()
    st.session_state["session_search_period"] = selected_period

    if is_admin and (kw_input_side.strip() != cfg.get("keywords_input", "") or selected_period != cfg.get("search_period", "")):
        cfg["keywords_input"] = kw_input_side.strip()
        cfg["search_period"] = selected_period
        save_credentials(cfg)

    if st.button("📡 رصد الكلمة في الويب", key="sidebar_kw_launch_scan_btn", use_container_width=True):
        if kw_input_side.strip():
            st.session_state["global_site_search"] = kw_input_side.strip()
            clear_stop_scan()
            triggered_mode = "web_keyword"
        else:
            clear_stop_scan()
            triggered_mode = scan_target_key

    # إدارة قنوات الرصد المخصص ويوتيوب
    render_html('<div class="sidebar-group-label">📺 قنوات يوتيوب والرصد المخصص</div>')
    if st.button("🔴 فحص فوري لقنوات يوتيوب (RSS)", key="btn_fast_yt_rss_now", use_container_width=True):
        with st.spinner("جاري فحص خلاصات RSS الرسمية..."):
            yt_stats = run_fast_youtube_rss_cycle(
                seed_window_minutes=7 * 24 * 60,
                send_alerts=is_admin,
            )
        if yt_stats.get("saved_db", 0) > 0 or yt_stats.get("updated_db", 0) > 0:
            push_archive_snapshot_to_data_branch()
        _bump_ui_cache()
        _err_part = f" | ⚠️ أخطاء: {yt_stats['db_errors']}" if yt_stats.get("db_errors", 0) > 0 else ""
        st.session_state["_yt_rss_notice"] = (
            f"✅ فحص {yt_stats['channels_checked']} قناة | جُلب: {yt_stats.get('fetched_total', 0)} فيديو | "
            f"جديد: {yt_stats['new_videos']} | حُفظ: {yt_stats['saved_db']} | "
            f"محدّث: {yt_stats.get('updated_db', 0)} | موجود مسبقاً: {yt_stats.get('already_in_db', 0)}{_err_part}"
        )
        st.rerun()
    if st.session_state.get("_yt_rss_notice"):
        st.success(st.session_state.pop("_yt_rss_notice"))

    with st.expander(f"🎯 إدارة القنوات المخصصة ({len(custom_targets)})", expanded=(selected_mode_key == "target")):
        if not is_admin:
            st.info("🔒 افتح قفل المشرف أدناه لإضافة أو حذف القنوات المخصصة.")
        else:
            with st.form("add_custom_target_form", clear_on_submit=True):
                new_t_url = st.text_input("رابط أو @معرف القناة", placeholder="https://youtube.com/@channel")
                new_t_kw = st.text_input("كلمة فلترة (اختياري)", placeholder="المجلس الأعلى...")
                if st.form_submit_button("➕ إضافة القناة", use_container_width=True) and new_t_url.strip():
                    candidate_url = new_t_url.strip()
                    if "://" in candidate_url:
                        ok_u, err_u = validate_public_url(candidate_url, resolve_dns=True)
                        if not ok_u:
                            st.error(f"🛡️ {err_u}")
                            candidate_url = ""
                    if candidate_url:
                        custom_targets.append({"url": candidate_url, "keyword": new_t_kw.strip()})
                        save_custom_targets(custom_targets, purge_callback=purge_invalid_articles_from_db)
                        _bump_ui_cache()
                        st.rerun()

        for idx, t_item in enumerate(list(custom_targets)):
            kw_tag = f" ({t_item['keyword']})" if t_item.get("keyword") else ""
            render_html(
                f"<div style='font-size:0.78rem;color:#e2e8f0;direction:ltr;text-align:left;word-break:break-all;"
                f"background:#0c212b;border:1px solid rgba(212,175,55,0.28);padding:5px 8px;border-radius:8px;margin-top:6px;'>"
                f"🔗 {html.escape(t_item['url'])}{html.escape(kw_tag)}</div>"
            )
            if is_admin and st.button(f"🗑️ حذف #{idx + 1}", key=f"del_target_{idx}", use_container_width=True):
                custom_targets.pop(idx)
                save_custom_targets(custom_targets, purge_callback=purge_invalid_articles_from_db)
                _bump_ui_cache()
                st.rerun()
        if is_admin and st.button("🧹 تنظيف نتائج المخصص القديمة", key="btn_purge_stale_targets", use_container_width=True):
            purge_invalid_articles_from_db()
            _bump_ui_cache()
            st.rerun()

    # قسم إعدادات المشرف
    render_html('<div class="sidebar-group-label">🛡️ الإدارة والأمان</div>')
    with st.expander("🔒 إعدادات المشرف والمفاتيح", expanded=False):
        stored_pin_hash = str(cfg.get("admin_pin_hash") or "").strip()
        limiter = rt_state["admin_rate_limiter"]

        if not is_admin:
            if not stored_pin_hash:
                st.warning("⚠️ أنشئ رمز مشرف قوي (8 أحرف على الأقل).")
                init_pin = st.text_input("رمز المشرف الجديد", type="password", key="init_admin_pin")
                init_pin_conf = st.text_input("تأكيد الرمز", type="password", key="init_admin_pin_conf")
                if st.button("🛡️ تفعيل قفل المشرف", key="btn_init_admin_pin", use_container_width=True):
                    if len(init_pin.strip()) < 8:
                        st.error("❌ 8 أحرف على الأقل.")
                    elif init_pin.strip() != init_pin_conf.strip():
                        st.error("❌ الرمزان غير متطابقين.")
                    else:
                        cfg["admin_pin_hash"] = hash_admin_secret(init_pin.strip())
                        save_credentials(cfg)
                        st.session_state["admin_settings_unlocked"] = True
                        st.rerun()
            else:
                locked, wait_sec = limiter.is_locked()
                if locked:
                    st.error(f"🚫 مقفل مؤقتاً ({wait_sec}ث).")
                else:
                    pin_input = st.text_input("🔑 الرمز السري للمشرف", type="password", key="admin_pin_login_input", placeholder="••••••••")
                    if st.button("🔓 فتح القفل", key="btn_unlock_admin", use_container_width=True):
                        if verify_admin_secret(pin_input, stored_pin_hash):
                            limiter.record_success()
                            st.session_state["admin_settings_unlocked"] = True
                            st.rerun()
                        else:
                            now_locked, rem = limiter.record_failure()
                            st.error(f"🚫 مقفل ({rem}ث)" if now_locked else f"❌ رمز خاطئ (متبقي: {rem})")
        else:
            if st.button("🔒 قفل الإعدادات", key="btn_lock_admin", use_container_width=True):
                st.session_state["admin_settings_unlocked"] = False
                st.rerun()

            gemini_key_in = st.text_input("Gemini API Key", value=cfg.get("gemini_api_key", ""), type="password")
            tg_token_in = st.text_input("Telegram Bot Token", value=cfg.get("telegram_bot_token", ""), type="password")
            tg_chat_in = st.text_input("Telegram Chat ID", value=cfg.get("telegram_chat_id", ""), type="password")
            tg_allowed_in = st.text_input("Allowed Chat IDs", value=cfg.get("telegram_allowed_chat_ids", cfg.get("telegram_chat_id", "")))
            auto_mon_in = st.toggle("تفعيل الرصد الدوري", value=bool(cfg.get("auto_monitor", True)))
            interval_options = list(INTERVAL_MAP.keys())
            curr_interval = cfg.get("monitor_interval", "كل ساعة")
            interval_in = st.selectbox("فترة الرصد", options=interval_options, index=interval_options.index(curr_interval) if curr_interval in interval_options else 0)
            osiris_tg_in = st.text_area("قنوات تلغرام OSINT", value=cfg.get("osiris_telegram_channels", ",".join(DEFAULT_OSIRIS_TELEGRAM_CHANNELS)), height=68)
            enable_gdelt_in = st.toggle("تفعيل GDELT", value=bool(cfg.get("enable_gdelt", True)))

            new_pin_in = st.text_input("تغيير رمز المشرف (اختياري)", type="password", key="new_admin_pin_input")
            confirm_pin_in = st.text_input("تأكيد الرمز الجديد", type="password", key="confirm_admin_pin_input")

            if st.button("💾 حفظ الإعدادات", key="btn_save_admin_cfg", use_container_width=True):
                pin_ok = True
                if new_pin_in.strip():
                    if new_pin_in.strip() != confirm_pin_in.strip() or len(new_pin_in.strip()) < 8:
                        st.error("❌ تحقق من تطابق وطول الرمز الجديد (8+).")
                        pin_ok = False
                    else:
                        cfg["admin_pin_hash"] = hash_admin_secret(new_pin_in.strip())
                if pin_ok:
                    cfg["gemini_api_key"] = gemini_key_in.strip()
                    cfg["telegram_bot_token"] = tg_token_in.strip()
                    cfg["telegram_chat_id"] = tg_chat_in.strip()
                    cfg["telegram_allowed_chat_ids"] = tg_allowed_in.strip() or tg_chat_in.strip()
                    cfg["auto_monitor"] = bool(auto_mon_in)
                    cfg["monitor_interval"] = interval_in
                    cfg["osiris_telegram_channels"] = osiris_tg_in.strip()
                    cfg["enable_gdelt"] = bool(enable_gdelt_in)
                    save_credentials(cfg)
                    st.success("✅ تم الحفظ بنجاح")

            if st.button("📦 تجهيز نسخة احتياطية JSON", key="btn_prep_backup", use_container_width=True):
                st.session_state["_backup_json_bytes"] = json.dumps(all_articles, ensure_ascii=False, indent=2).encode("utf-8")
            if st.session_state.get("_backup_json_bytes"):
                st.download_button("⬇️ تحميل JSON", data=st.session_state["_backup_json_bytes"], file_name="justice_monitor_backup.json", mime="application/json", use_container_width=True)

            uploaded_backup = st.file_uploader("⬆️ استعادة JSON (حد 10MB)", type=["json"])
            if uploaded_backup is not None:
                ok_b, err_b, cleaned_records = validate_backup_payload(uploaded_backup.read())
                if not ok_b:
                    st.error(f"❌ {err_b}")
                else:
                    with open(ARCHIVE_JSON_FILE, "w", encoding="utf-8") as f:
                        json.dump(cleaned_records, f, ensure_ascii=False, indent=2)
                    init_db(force=True)
                    _bump_ui_cache()
                    st.success(f"✅ استُعيد {len(cleaned_records)} سجل.")
                    st.rerun()

# ---------------------------------------------------------------------
# 3. الهيدر المؤسساتي وشريط التصنيفات العلوية الأنيق (5 فئات رئيسية)
# ---------------------------------------------------------------------
last_auto_ts = float(monitor_state.get("last_auto_run", 0))
last_auto_label = format_relative_arabic(last_auto_ts) if last_auto_ts > 0 else "مزامنة سحابية نشطة"
ma_clock_hdr = _get_morocco_now().strftime("%Y-%m-%d • %H:%M")

render_html(f"""
<div class="hero-glass" dir="rtl">
    <div>
        <h1 class="hero-title">⚖️ المرصد القضائي والإعلامي</h1>
        <div style="font-size:0.82rem;color:#94a3b8;font-weight:600;margin-top:2px;">
            منظومة الرصد القضائي الوطني والدولي وتتبع قنوات يوتيوب • توقيت المغرب: <span dir="ltr" style="color:#f3e5ab;">{ma_clock_hdr}</span>
        </div>
    </div>
    <div class="status-pill" dir="rtl">
        <span class="pulse-dot"></span>
        <span>{html.escape(last_auto_label)}</span>
    </div>
</div>
""")

# شريط ملاحة علوي نظيف وموحد (5 فئات رئيسية فقط بدون تكدس أو التفاف)
QUICK_NAV_CARDS = [
    ("all", f"🌐 الكل ({len(live_articles)})"),
    ("press", f"📰 الوطنية ({len(press_live)})"),
    ("intl", f"🌍 الدولية ({len(intl_live)})"),
    ("yt", f"🟥 يوتيوب ({len(yt_live)})"),
    ("target", f"🎯 المخصص ({len(target_live)})"),
    ("archive", f"🗄️ الأرشيف ({len(archive_articles)})"),
]

nav_cols = st.columns(len(QUICK_NAV_CARDS), gap="small")
for idx_nc, (nc_key, nc_label) in enumerate(QUICK_NAV_CARDS):
    with nav_cols[idx_nc]:
        is_active_nc = st.session_state["selected_nav_mode"] == nc_key
        st.button(
            nc_label,
            key=f"quick_nav_card_{nc_key}",
            type="primary" if is_active_nc else "secondary",
            use_container_width=True,
            on_click=_switch_active_view,
            args=(nc_key,),
        )

# ---------------------------------------------------------------------
# 4. منطقة العرض الرئيسية (عرض كامل 100% بعد تفعيل st.sidebar الأصلي)
# ---------------------------------------------------------------------
radar_placeholder = st.empty()
progress_placeholder = st.empty()
done_placeholder = st.empty()


def execute_interactive_scan(mode_key: str) -> None:
    clear_stop_scan()
    rt_state["active_scan"] = mode_key
    s_period = st.session_state.get("session_search_period", cfg.get("search_period", "آخر 7 أيام"))

    def update_ui_progress(pct: float, status_msg: str) -> None:
        pct_int = max(5, min(100, int(pct * 100)))
        render_html(
            f'<div class="radar-panel" dir="rtl"><div class="radar-scanner"></div>'
            f'<div style="flex:1;"><div style="font-size:0.95rem;font-weight:800;color:#f3e5ab;">📡 {html.escape(clean_display_text(status_msg))}</div>'
            f'<div style="font-size:0.78rem;color:#cbd5e1;">مسح ذكي ({html.escape(s_period)})... ({pct_int}%)</div></div></div>',
            target=radar_placeholder,
        )
        progress_placeholder.progress(pct_int / 100.0)

    kw = st.session_state.get("session_kw_input", cfg.get("keywords_input", ""))
    collected = []
    is_target_mode = mode_key == "target"

    def _run_step_bounded(step_label: str, fn_no_cb, timeout_sec: int = 25) -> list:
        """Run a scraper step with a strict timeout so slow sites never hang Streamlit WebSocket."""
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(fn_no_cb)
        try:
            res = fut.result(timeout=timeout_sec)
            return res if isinstance(res, list) else []
        except concurrent.futures.TimeoutError:
            logger.warning("Interactive scan step timed out after %ds: %s", timeout_sec, step_label)
            return []
        except Exception as exc:
            logger.warning("Interactive scan step error (%s): %s", step_label, exc)
            return []
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    incremental_added = 0
    if mode_key == "all":
        steps = [
            ("الصحف المغربية", lambda: scrape_moroccan_press(kw, s_period, None), False),
            ("الصحافة الدولية", lambda: scrape_international_press(kw, s_period, None), False),
            ("قنوات تلغرام OSINT", lambda: scrape_telegram_osint_channels(kw, s_period, None), False),
            ("بوابة GDELT", lambda: scrape_gdelt_live_events(kw, s_period, None) if cfg.get("enable_gdelt", True) else [], False),
            ("يوتيوب", lambda: scrape_youtube_platform(kw, s_period, None), False),
            ("فيسبوك", lambda: scrape_facebook_platform(kw, s_period, None), False),
            ("منصة إكس", lambda: scrape_x_platform(kw, s_period, None), False),
            ("منصات أخرى", lambda: scrape_other_platforms(kw, s_period, None), False),
            ("الروابط المخصصة", lambda: scrape_custom_targets(custom_targets, kw, s_period, None), True),
        ]
        scan_started_at = time.time()
        for s_idx, (s_label, s_fn, s_is_target) in enumerate(steps):
            if is_stop_requested() or (time.time() - scan_started_at) > 110:
                break
            update_ui_progress(max(0.06, s_idx / len(steps)), f"جاري رصد: {s_label}...")
            step_items = _run_step_bounded(s_label, s_fn, timeout_sec=25)
            if step_items:
                incremental_added += quick_process_and_save(step_items, cfg, is_target_run=s_is_target, open_web_keyword=False)
    elif mode_key == "press":
        collected = scrape_moroccan_press(kw, s_period, update_ui_progress)
    elif mode_key == "intl":
        collected = scrape_international_press(kw, s_period, update_ui_progress)
        if cfg.get("enable_gdelt", True) and not is_stop_requested():
            collected.extend(scrape_gdelt_live_events(kw, s_period, update_ui_progress))
    elif mode_key == "tg_osint":
        collected = scrape_telegram_osint_channels(kw, s_period, update_ui_progress)
    elif mode_key == "fb":
        collected = scrape_facebook_platform(kw, s_period, update_ui_progress)
    elif mode_key == "x":
        collected = scrape_x_platform(kw, s_period, update_ui_progress)
    elif mode_key == "yt":
        update_ui_progress(0.15, "فحص خلاصات RSS الرسمية لقنوات يوتيوب المتتبعة...")
        run_fast_youtube_rss_cycle(seed_window_minutes=7 * 24 * 60, send_alerts=False, enrich_with_ai=True)
        collected = scrape_youtube_platform(kw, s_period, update_ui_progress)
    elif mode_key == "other":
        collected = scrape_other_platforms(kw, s_period, update_ui_progress)
    elif mode_key == "target":
        collected = scrape_custom_targets(custom_targets, kw, s_period, update_ui_progress)
    elif mode_key == "web_keyword":
        active_kw_q = (st.session_state.get("global_site_search") or kw or "").strip()
        collected = scrape_open_web_keyword(active_kw_q, s_period, update_ui_progress)

    if not is_stop_requested():
        update_ui_progress(0.94, "تحديث الأرشيف والمزامنة السحابية...")
        is_web_kw = mode_key == "web_keyword"
        saved_now = (
            quick_process_and_save(collected, cfg, is_target_run=is_target_mode, open_web_keyword=is_web_kw)
            if collected
            else 0
        )
        added_count = incremental_added + saved_now
        if is_target_mode:
            rt_state["last_custom_pipeline_stats"] = {
                "collected": len(collected),
                "saved_new": saved_now,
            }
        if is_web_kw:
            translated_kw_list = []
            for _wk_item in collected[:30]:
                _ar_t, _ar_s = _ensure_arabic_title_and_summary(_wk_item, fast_render=False)
                _wk_item["title"], _wk_item["summary"], _wk_item["category"] = _ar_t, _ar_s, "رصد حر بالويب"
                translated_kw_list.append(_wk_item)
            st.session_state["last_web_keyword_results"] = translated_kw_list
            st.session_state["last_web_keyword_query"] = (st.session_state.get("global_site_search") or kw or "").strip()
            st.session_state["last_web_keyword_period"] = s_period
        if added_count > 0:
            push_archive_snapshot_to_data_branch()
        _bump_ui_cache()
        rt_state["last_done_mode"], rt_state["last_done_count"], rt_state["last_done_ts"] = mode_key, added_count, time.time()
    else:
        rt_state["last_done_mode"], rt_state["last_done_count"], rt_state["last_done_ts"] = "stopped", 0, time.time()

    rt_state["active_scan"] = None
    radar_placeholder.empty()
    progress_placeholder.empty()


if triggered_mode:
    execute_interactive_scan(triggered_mode)
    st.rerun()

if time.time() - float(rt_state.get("last_done_ts", 0)) < 25:
    if rt_state.get("last_done_mode") == "stopped":
        render_html('<div class="done-banner" dir="rtl" style="background:rgba(127,29,29,0.85);border-color:#f87171;"><span>🛑 تم إيقاف عملية الرصد</span><span>STOPPED</span></div>', target=done_placeholder)
    elif rt_state.get("last_done_mode"):
        render_html(f'<div class="done-banner" dir="rtl"><span>✨ اكتمل الرصد — أُضيف {int(rt_state.get("last_done_count", 0))} عنصر جديد</span><span>DONE ✅</span></div>', target=done_placeholder)

mode_feeds_map = {
    "all": (live_articles, "جميع الأخبار النشطة (الرصد الشامل)"),
    "press": (press_live, "الصحف والمواقع الوطنية المغربية"),
    "intl": (intl_live, "الصحافة الدولية — جميع الدول"),
    "intl_ma": ([a for a in intl_live if a.get("_intl_topic") == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب"], "الصحافة الدولية — أخبار تتطرق للمغرب"),
    "intl_us": ([a for a in intl_live if a.get("_intl_country") == "الولايات المتحدة"], "الصحافة الأمريكية"),
    "intl_fr": ([a for a in intl_live if a.get("_intl_country") == "فرنسا"], "الصحافة الفرنسية"),
    "intl_es": ([a for a in intl_live if a.get("_intl_country") == "إسبانيا"], "الصحافة الإسبانية"),
    "intl_dz": ([a for a in intl_live if a.get("_intl_country") == "الجزائر"], "الصحافة الجزائرية"),
    "intl_gl": ([a for a in intl_live if a.get("_intl_country") == "دولي"], "المحاكم والهيئات الدولية"),
    "tg_osint": (tg_osint_live, "قنوات تلغرام المفتوحة (OSINT)"),
    "fb": (fb_live, "منصة فيسبوك"),
    "x": (x_live, "منصة إكس (X)"),
    "yt": (yt_live, "منصة يوتيوب — القنوات والفيديوهات"),
    "other": (other_live, "منصات رقمية أخرى"),
    "target": (target_live, "الرصد المخصص — القنوات والصفحات المحددة"),
    "archive": (archive_articles, "الأرشيف الشامل (+24 ساعة)"),
}
active_feed_list, active_feed_title = mode_feeds_map.get(selected_mode_key, (live_articles, "جميع الأخبار النشطة"))
displayed_articles = list(active_feed_list)

if "global_site_search" not in st.session_state:
    st.session_state["global_site_search"] = ""

with st.form("main_keyword_hub_form", clear_on_submit=False):
    col_kw_box, col_btn_search, col_btn_webscan, col_btn_reset = st.columns([3.2, 1.0, 1.15, 0.65], gap="small")
    with col_kw_box:
        kw_form_val = st.text_input(
            "بحث أو رصد:",
            value=st.session_state.get("global_site_search", ""),
            placeholder="🔎 ابحث في المرصد أو ارصد كلمة في الويب (مثال: المجلس الأعلى، محكمة النقض)...",
            label_visibility="collapsed",
        )
    with col_btn_search:
        search_clicked = st.form_submit_button("🔎 بحث", type="primary", use_container_width=True)
    with col_btn_webscan:
        webscan_clicked = st.form_submit_button("📡 رصد بالويب", use_container_width=True)
    with col_btn_reset:
        reset_clicked = st.form_submit_button("🔄 مسح", use_container_width=True)

if reset_clicked:
    st.session_state["global_site_search"] = ""
    st.session_state.pop("last_web_keyword_results", None)
    st.session_state.pop("last_web_keyword_query", None)
    for k_f, v_f in [("adv_filter_country", "الكل"), ("adv_filter_geo", "الكل"), ("adv_filter_topic", "الكل"), ("adv_filter_source", "الكل"), ("adv_filter_time", "كل الأوقات")]:
        st.session_state[k_f] = v_f
    st.session_state["feed_page_limit"] = 15
    st.rerun()
elif search_clicked:
    st.session_state["global_site_search"] = (kw_form_val or "").strip()
    st.session_state["feed_page_limit"] = 20
elif webscan_clicked:
    entered_kw = (kw_form_val or "").strip()
    st.session_state["global_site_search"] = entered_kw
    st.session_state["session_kw_input"] = entered_kw
    clear_stop_scan()
    execute_interactive_scan("web_keyword" if entered_kw else scan_target_key)
    st.rerun()

global_search_q = st.session_state.get("global_site_search", "")

available_sources = sorted({clean_display_text(a.get("source_name") or "") for a in displayed_articles if clean_display_text(a.get("source_name") or "")})
available_geos = sorted({clean_display_text(a.get("geo_region") or "") for a in displayed_articles if clean_display_text(a.get("geo_region") or "") and clean_display_text(a.get("geo_region") or "") != "غير محدد جغرافياً"})

with st.expander("🎛️ الفلاتر المتقدمة وخيارات الترتيب", expanded=False):
    c_f1, c_f2, c_f3 = st.columns(3, gap="small")
    with c_f1:
        search_scope = st.selectbox("📂 نطاق البحث:", options=["في جميع الأخبار النشطة والأرشيف", "في القسم المعروض حالياً", "في الأخبار النشطة فقط", "في الأرشيف فقط"], key="global_search_scope")
    with c_f2:
        sort_order = st.selectbox("↕️ الترتيب:", options=["الأحدث نشراً أولاً", "الأحدث رصداً أولاً", "الأقدم أولاً"], key="global_sort_order")
    with c_f3:
        adv_time = st.selectbox("⏱️ وقت النشر:", options=["كل الأوقات", "آخر 6 ساعات", "آخر 24 ساعة", "آخر 3 أيام", "آخر 7 أيام", "آخر 30 يوماً"], key="adv_filter_time")

    c_a1, c_a2, c_a3, c_a4 = st.columns(4, gap="small")
    with c_a1:
        adv_country = st.selectbox("🌍 الدولة:", options=["الكل", "المغرب", "الولايات المتحدة", "فرنسا", "إسبانيا", "الجزائر", "دولي"], key="adv_filter_country")
    with c_a2:
        adv_geo = st.selectbox("📍 الجهة:", options=["الكل"] + available_geos, key="adv_filter_geo")
    with c_a3:
        adv_topic = st.selectbox("⚖️ الموضوع:", options=["الكل", "شؤون قضائية ومحاكم", "يتطرق للمغرب", "قضاء دولي", "قضايا وتسليم واتفاقيات"], key="adv_filter_topic")
    with c_a4:
        adv_source = st.selectbox("🗞️ المصدر:", options=["الكل"] + available_sources[:80], key="adv_filter_source")

if global_search_q.strip():
    q_gs = global_search_q.strip()
    if search_scope == "في جميع الأخبار النشطة والأرشيف":
        fts_hits = search_articles_fts5(q_gs, limit=150)
        displayed_articles = fts_hits if fts_hits else smart_search_articles(all_articles, q_gs)
    elif search_scope == "في القسم المعروض حالياً":
        displayed_articles = smart_search_articles(displayed_articles, q_gs)
    elif search_scope == "في الأخبار النشطة فقط":
        displayed_articles = smart_search_articles(live_articles, q_gs)
    else:
        displayed_articles = smart_search_articles(archive_articles, q_gs)

if adv_geo != "الكل":
    displayed_articles = [a for a in displayed_articles if clean_display_text(a.get("geo_region") or "") == adv_geo or clean_display_text(a.get("geo_city") or "") == adv_geo]
if adv_country != "الكل":
    displayed_articles = [a for a in displayed_articles if (a.get("_intl_country") or detect_article_country_and_topic(a.get("title", ""), a.get("raw_snippet", ""), a.get("url", ""), a.get("source_name", ""), a.get("platform", ""))[0]) == adv_country]
if adv_topic != "الكل":
    displayed_articles = [a for a in displayed_articles if adv_topic in str(a.get("category", "")) or (a.get("_intl_topic") or detect_article_country_and_topic(a.get("title", ""), a.get("raw_snippet", ""), a.get("url", ""), a.get("source_name", ""), a.get("platform", ""))[1]) == adv_topic]
if adv_source != "الكل":
    displayed_articles = [a for a in displayed_articles if clean_display_text(a.get("source_name") or "") == adv_source]
if adv_time != "كل الأوقات":
    time_win_map = {"آخر 6 ساعات": 6 * 3600, "آخر 24 ساعة": 24 * 3600, "آخر 3 أيام": 3 * 86400, "آخر 7 أيام": 7 * 86400, "آخر 30 يوماً": 30 * 86400}
    max_age_sec = time_win_map.get(adv_time, 0)
    if max_age_sec > 0:
        displayed_articles = [a for a in displayed_articles if (now_ts - float(a.get("pub_timestamp") or a.get("created_at") or now_ts)) <= max_age_sec]

if not global_search_q.strip():
    if sort_order == "الأحدث رصداً أولاً":
        displayed_articles.sort(key=lambda x: float(x.get("created_at") or x.get("pub_timestamp") or 0), reverse=True)
    elif sort_order == "الأقدم أولاً":
        displayed_articles.sort(key=lambda x: float(x.get("pub_timestamp") or 0), reverse=False)
    else:
        displayed_articles.sort(key=lambda x: float(x.get("pub_timestamp") or 0), reverse=True)

# أدوات الاستقصاء والتقارير اليومية في صف منظّم
col_tools_1, col_tools_2 = st.columns(2, gap="small")
with col_tools_1:
    with st.expander("🛡️ فحص العقوبات (OFAC) والنطاقات (RECON)", expanded=False):
        tab_sanctions, tab_recon = st.tabs(["⚖️ قوائم العقوبات", "🌐 فحص النطاقات"])
        with tab_sanctions:
            with st.form("opensanctions_search_form", clear_on_submit=False):
                os_query = st.text_input("اسم الشخص أو الكيان:", key="os_sanctions_query_in")
                os_schema = st.selectbox("النوع:", options=["الكل", "أشخاص (Person)", "شركات ومنظمات (Company / Organization)", "سفن وطائرات (Vessel / Aircraft)"], key="os_sanctions_schema_in")
                os_submitted = st.form_submit_button("🔎 فحص فوري", type="primary", use_container_width=True)
            if os_submitted and os_query.strip():
                with st.spinner("جاري المطابقة..."):
                    os_hits, os_total, os_src = search_opensanctions_entities(os_query.strip(), schema_filter=os_schema, limit=25)
                if os_hits:
                    st.warning(f"⚠️ {len(os_hits)} تطابق ضمن {os_total:,} سجل:")
                    for h_item in os_hits[:10]:
                        render_html(f'<div style="background:rgba(127,29,29,0.28);border-right:3px solid #ef4444;border-radius:8px;padding:8px 12px;margin-bottom:6px;" dir="rtl"><strong style="color:#fecaca;">🚨 {html.escape(h_item["name"])}</strong> ({html.escape(h_item["schema"])})</div>')
                else:
                    st.success(f"✅ لا يوجد تطابق لـ «{os_query.strip()}».")

        with tab_recon:
            with st.form("recon_domain_form", clear_on_submit=False):
                rc_domain_in = st.text_input("اسم النطاق أو الرابط:", placeholder="hespress.com", key="rc_domain_input")
                rc_submitted = st.form_submit_button("🛰️ فحص النطاق", type="primary", use_container_width=True)
            if rc_submitted and rc_domain_in.strip():
                with st.spinner("جاري فحص DNS/SSL/RDAP..."):
                    rc_res = inspect_domain_recon(rc_domain_in.strip())
                if rc_res.get("error"):
                    st.error(rc_res["error"])
                else:
                    ips_txt = ", ".join(rc_res.get("ips") or []) or "غير متاح"
                    render_html(
                        f'<div style="background:#0c212b;border:1px solid rgba(45,212,191,0.35);border-radius:10px;padding:10px 12px;font-size:0.83rem;line-height:1.8;" dir="rtl">'
                        f'<b>النطاق:</b> <span dir="ltr">{html.escape(rc_res["host"])}</span><br/>'
                        f'<b>IP:</b> <span dir="ltr">{html.escape(ips_txt)}</span><br/>'
                        f'<b>SSL:</b> {html.escape(rc_res["ssl_issuer"])} ({html.escape(rc_res["ssl_expires"])})<br/>'
                        f'<b>RDAP:</b> {html.escape(rc_res["rdap_registrar"])}</div>'
                    )

with col_tools_2:
    with st.expander("📑 التقرير اليومي — تصدير PDF / Word وتلغرام", expanded=False):
        rep_mode_choice = st.selectbox(
            "نوع التقرير:",
            options=["تقرير يومي تركيبي شامل", "تقرير مخصص للنتائج المعروضة حالياً"],
            key="daily_report_mode_select",
        )
        is_custom_rep = "مخصص" in rep_mode_choice
        active_filters_desc = f"القسم: {active_feed_title} | الدولة: {adv_country} | الموضوع: {adv_topic}"
        rep_source_pool = displayed_articles if is_custom_rep else all_articles

        col_gen_btn, col_tg_btn = st.columns(2, gap="small")
        with col_gen_btn:
            if st.button("✨ توليد التقرير", key="btn_build_daily_report_now", type="primary", use_container_width=True):
                st.session_state["generated_report_obj"] = build_daily_report_data(rep_source_pool, cfg, report_type="custom" if is_custom_rep else "composite", filter_summary=active_filters_desc if is_custom_rep else "")
                st.session_state.pop("_cached_pdf_tuple", None)
                st.session_state.pop("_cached_docx_bytes", None)
        with col_tg_btn:
            if st.button("✈️ إرسال لتلغرام", key="btn_send_tg_press_review_now", use_container_width=True):
                if not is_admin:
                    st.warning("🔒 مخصص للمشرف فقط.")
                else:
                    tok_r, cid_r = str(cfg.get("telegram_bot_token") or "").strip(), str(cfg.get("telegram_chat_id") or "").strip()
                    if tok_r and cid_r and send_telegram_daily_press_review(cid_r, tok_r, articles_pool=rep_source_pool, cfg=cfg, report_type="custom" if is_custom_rep else "composite", filter_summary=active_filters_desc if is_custom_rep else ""):
                        st.success("✅ تم الإرسال لتلغرام")
                    else:
                        st.error("❌ تحقق من إعدادات تلغرام")

        gen_rep = st.session_state.get("generated_report_obj")
        if isinstance(gen_rep, dict):
            render_html(f'<div style="background:#0c212b;border-right:3px solid #d4af37;border-radius:8px;padding:10px 12px;margin:8px 0;font-size:0.84rem;" dir="rtl"><strong style="color:#f3e5ab;">{html.escape(gen_rep["title"])}</strong><br/>{html.escape(gen_rep["synthesis"])}</div>')
            c_pdf, c_doc = st.columns(2, gap="small")
            with c_pdf:
                if "_cached_pdf_tuple" not in st.session_state:
                    if st.button("⚙️ تجهيز PDF", key="btn_prep_pdf", use_container_width=True):
                        st.session_state["_cached_pdf_tuple"] = generate_report_pdf_bytes(gen_rep)
                        st.rerun()
                else:
                    pb, pm, pf = st.session_state["_cached_pdf_tuple"]
                    st.download_button("📄 تحميل PDF", data=pb, file_name=pf, mime=pm, key="dl_daily_report_pdf", use_container_width=True)
            with c_doc:
                if "_cached_docx_bytes" not in st.session_state:
                    if st.button("⚙️ تجهيز Word", key="btn_prep_docx", use_container_width=True):
                        st.session_state["_cached_docx_bytes"] = generate_report_docx_bytes(gen_rep)
                        st.rerun()
                else:
                    st.download_button("📝 تحميل Word", data=st.session_state["_cached_docx_bytes"], file_name=f"marsad_report_{gen_rep['date_str']}.docx", mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document", key="dl_daily_report_docx", use_container_width=True)

total_matching = len(displayed_articles)
page_limit = int(st.session_state.get("feed_page_limit", 15))
paginated_articles = displayed_articles[:page_limit]

render_html(
    f'<div class="active-feed-banner" dir="rtl">'
    f'<div style="font-size:0.96rem;font-weight:800;color:#f8fafc;">📌 القسم: <span style="color:#f3e5ab;">{html.escape(active_feed_title)}</span></div>'
    f'<div style="font-size:0.8rem;font-weight:800;color:#6ee7b7;background:rgba(16,185,129,0.14);border:1px solid rgba(52,211,153,0.35);padding:3px 12px;border-radius:999px;">النتائج: {total_matching} (المعروض: {len(paginated_articles)})</div></div>'
)

if selected_mode_key == "target":
    if len(displayed_articles) < len(target_live):
        st.warning(f"⚠️ توجد فلاتر بحث نشطة تخفي {len(target_live) - len(displayed_articles)} نتيجة من القنوات المخصصة. اضغط **🔄 مسح** لإظهار كل الفيديوهات.")
    if rt_state.get("last_custom_scan_diag"):
        with st.expander("🔍 تشخيص فحص القنوات المخصصة (نتيجة كل قناة)", expanded=True):
            p_stats = rt_state.get("last_custom_pipeline_stats") or {}
            if p_stats:
                st.caption(f"إجمالي المجلوب من القنوات: {p_stats.get('collected', 0)} | حُفظ كجديد في القاعدة: {p_stats.get('saved_new', 0)} | المعروض حالياً في المخصص: {len(target_live)}")
            for d_row in rt_state["last_custom_scan_diag"]:
                cid_txt = f" | `UC`: `{d_row['cid']}`" if d_row.get("cid") else ""
                st.markdown(f"- `{d_row['target']}`{cid_txt} — {d_row['status']}")

# شريط تحديد الأخبار وتصديرها إلى ملف Word وفق النموذج الرسمي
if "selected_export_keys" not in st.session_state or not isinstance(st.session_state["selected_export_keys"], set):
    st.session_state["selected_export_keys"] = set()
selected_export_keys: set = st.session_state["selected_export_keys"]


def _toggle_article_export_selection(art_key: str, widget_key: str) -> None:
    if st.session_state.get(widget_key, False):
        st.session_state["selected_export_keys"].add(art_key)
    else:
        st.session_state["selected_export_keys"].discard(art_key)
    st.session_state.pop("_selected_docx_payload", None)


all_by_sel_key = {get_article_selection_key(a): a for a in all_articles}
selected_export_items = [
    all_by_sel_key[k] for k in selected_export_keys if k in all_by_sel_key
]
selected_export_items.sort(key=lambda x: float(x.get("pub_timestamp") or x.get("created_at") or 0), reverse=True)
sel_count = len(selected_export_items)

with st.container():
    col_sel_info, col_sel_page, col_sel_all, col_sel_clear, col_sel_exp = st.columns(
        [1.55, 1.0, 1.05, 0.85, 1.35], gap="small"
    )
    with col_sel_info:
        render_html(
            f'<div dir="rtl" style="background:rgba(12,33,43,0.85);border:1px solid rgba(212,175,55,0.35);'
            f'border-radius:10px;padding:7px 12px;font-size:0.84rem;font-weight:700;color:#f3e5ab;text-align:center;">'
            f'☑️ الأخبار المحددة للتصدير: <span style="color:#6ee7b7;">{sel_count}</span></div>'
        )
    with col_sel_page:
        if st.button("☑️ تحديد المعروض", key="btn_sel_visible_page", use_container_width=True):
            for _pa in paginated_articles:
                selected_export_keys.add(get_article_selection_key(_pa))
            st.session_state.pop("_selected_docx_payload", None)
            st.rerun()
    with col_sel_all:
        if st.button("☑️ تحديد كل القسم", key="btn_sel_all_displayed", use_container_width=True):
            for _da in displayed_articles:
                selected_export_keys.add(get_article_selection_key(_da))
            st.session_state.pop("_selected_docx_payload", None)
            st.rerun()
    with col_sel_clear:
        if st.button("✖️ مسح", key="btn_clear_sel_export", use_container_width=True, disabled=(sel_count == 0)):
            selected_export_keys.clear()
            st.session_state.pop("_selected_docx_payload", None)
            st.rerun()
    with col_sel_exp:
        cached_sel_doc = st.session_state.get("_selected_docx_payload")
        if isinstance(cached_sel_doc, dict) and cached_sel_doc.get("count") == sel_count and sel_count > 0:
            st.download_button(
                f"⬇️ تحميل Word ({sel_count})",
                data=cached_sel_doc["bytes"],
                file_name=cached_sel_doc["filename"],
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key="dl_selected_articles_docx",
                type="primary",
                use_container_width=True,
            )
        else:
            if st.button(
                f"📝 تصدير Word ({sel_count})",
                key="btn_build_selected_docx",
                type="primary" if sel_count > 0 else "secondary",
                use_container_width=True,
                disabled=(sel_count == 0),
            ):
                with st.spinner(f"جاري تجهيز ملف Word لـ {sel_count} خبر مع الصور والنصوص..."):
                    docx_bytes = generate_selected_articles_docx_bytes(selected_export_items, fetch_full_text=True)
                ma_stamp = _get_morocco_now().strftime("%Y-%m-%d_%H%M")
                st.session_state["_selected_docx_payload"] = {
                    "count": sel_count,
                    "bytes": docx_bytes,
                    "filename": f"dashboard_export_{ma_stamp}.docx",
                }
                st.rerun()

render_article_cards(
    paginated_articles,
    empty_msg="لا توجد منشورات تطابق معايير الفلترة الحالية.",
    selectable=True,
    selected_keys=selected_export_keys,
    on_toggle_cb=_toggle_article_export_selection,
)

if total_matching > page_limit:
    if st.button(f"⬇️ عرض المزيد ({total_matching - page_limit} خبر إضافي)", key="btn_load_more_articles", use_container_width=True):
        st.session_state["feed_page_limit"] = page_limit + 20
        st.rerun()

if os.environ.get("ENABLE_IN_APP_BG_MONITOR", "0") == "1" and cfg.get("auto_monitor", True):
    interval_sec = INTERVAL_MAP.get(cfg.get("monitor_interval", "كل ساعة"), 3600)
    last_run_ts = float(monitor_state.get("last_auto_run", 0))
    if time.time() - last_run_ts >= interval_sec and not rt_state.get("bg_scanning", False) and rt_state.get("active_scan") is None:
        threading.Thread(target=run_headless_background_cycle, daemon=True, name="OnLoadAsyncCycle").start()
