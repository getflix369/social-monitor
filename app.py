"""Al-Marsad Al-Qadai — Modular, Hardened, High-Performance Streamlit Application."""

from __future__ import annotations

import html
import json
import os
import sys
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
from scrapers.youtube_tracker import run_fast_youtube_rss_cycle
from scrapers.social import (
    scrape_custom_targets,
    scrape_facebook_platform,
    scrape_other_platforms,
    scrape_x_platform,
    scrape_youtube_platform,
)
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
)
from services.telegram_bot import send_telegram_daily_press_review
from ui.components import (
    get_cached_articles,
    inject_app_styles,
    render_article_cards,
    render_html,
)

logger = get_logger("al_marsad.app")

# Backwards compatibility if invoked with CRON_MODE=1
if os.environ.get("CRON_MODE") == "1":
    from workers.monitor_runner import main as run_worker_main
    raise SystemExit(run_worker_main())

st.set_page_config(
    page_title="المرصد القضائي",
    page_icon="⚖️",
    layout="wide",
    initial_sidebar_state="collapsed",
)

init_db()
ensure_background_daemon()
inject_app_styles()

# ---------------------------------------------------------------------
# 1. تحميل البيانات المخزنة مؤقتاً وتجهيز القوائم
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
target_live = [
    a for a in live_articles
    if int(a.get("is_custom_target", 0)) == 1 and belongs_to_any_custom_target(a, custom_targets)
]

UNIFIED_MONITOR_OPTIONS = [
    ("all", "🌐 جميع الأخبار النشطة (الرصد الشامل)", "الرصد الشامل", len(live_articles)),
    ("press", "📰 الصحف والمواقع الوطنية المغربية", "الصحف المغربية", len(press_live)),
    ("intl", "🌍 الصحافة الدولية (جميع الدول)", "الصحافة الدولية", len(intl_live)),
    ("intl_ma", "🇲🇦 أخبار دولية تتطرق للمغرب", "صحافة دولية عن المغرب", len([a for a in intl_live if a.get("_intl_topic") == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب"])),
    ("intl_us", "🇺🇸 الصحافة الأمريكية (USA)", "الصحافة الأمريكية", len([a for a in intl_live if a.get("_intl_country") == "الولايات المتحدة"])),
    ("intl_fr", "🇫🇷 الصحافة الفرنسية (France)", "الصحافة الفرنسية", len([a for a in intl_live if a.get("_intl_country") == "فرنسا"])),
    ("intl_es", "🇪🇸 الصحافة الإسبانية (Spain)", "الصحافة الإسبانية", len([a for a in intl_live if a.get("_intl_country") == "إسبانيا"])),
    ("intl_dz", "🇩🇿 الصحافة الجزائرية (Algeria)", "الصحافة الجزائرية", len([a for a in intl_live if a.get("_intl_country") == "الجزائر"])),
    ("intl_gl", "🏛️ المحاكم والهيئات الدولية (CIJ / CPI / CJUE)", "الهيئات الدولية", len([a for a in intl_live if a.get("_intl_country") == "دولي"])),
    ("tg_osint", "✈️ قنوات تلغرام المفتوحة (OSINT t.me/s)", "تلغرام OSINT", len(tg_osint_live)),
    ("fb", "🟦 منصة فيسبوك (Facebook)", "منصة فيسبوك", len(fb_live)),
    ("x", "⬛ منصة إكس (X / Twitter)", "منصة إكس", len(x_live)),
    ("yt", "🟥 منصة يوتيوب (YouTube)", "منصة يوتيوب", len(yt_live)),
    ("other", "🟪 منصات رقمية أخرى (تيك توك • إنستغرام • لينكدإن)", "منصات أخرى", len(other_live)),
    ("target", f"🎯 الرصد المخصص للقنوات والروابط ({len(custom_targets)})", "الرصد المخصص", len(target_live)),
    ("archive", "🗄️ الأرشيف الشامل للأخبار السابقة (+24 ساعة)", "الأرشيف العام", len(archive_articles)),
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
    st.session_state["_ui_cache_bust"] = time.time()


# ---------------------------------------------------------------------
# 2. الهيدر المؤسساتي وشريط التصنيفات السريعة
# ---------------------------------------------------------------------
last_auto_ts = float(monitor_state.get("last_auto_run", 0))
last_auto_label = format_relative_arabic(last_auto_ts) if last_auto_ts > 0 else "قيد الانطلاق"
auto_badge_text = (
    f"الرصد التلقائي نشط ({cfg.get('monitor_interval', 'كل ساعة')}) • آخر تحديث: {last_auto_label}"
    if cfg.get("auto_monitor", True)
    else "وضع الرصد اليدوي"
)

render_html(f"""
<div class="hero-glass" dir="rtl">
    <div>
        <h1 class="hero-title">⚖️ المرصد القضائي</h1>
        <div style="font-size:0.84rem;color:#cbd5e1;font-weight:700;margin-top:2px;">منظومة الرصد الإعلامي والقضائي الوطني والدولي</div>
    </div>
    <div class="status-pill" dir="rtl">
        <span class="pulse-dot"></span>
        <span>{html.escape(auto_badge_text)}</span>
    </div>
</div>
""")

QUICK_NAV_CARDS = [
    ("all", "🌐 الكل", len(live_articles)),
    ("press", "📰 الصحف الوطنية", len(press_live)),
    ("intl", "🌍 الصحافة الدولية", len(intl_live)),
    ("intl_ma", "🇲🇦 دولية عن المغرب", len([a for a in intl_live if a.get("_intl_topic") == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب"])),
    ("tg_osint", "✈️ تلغرام OSINT", len(tg_osint_live)),
    ("target", "🎯 الرصد المخصص", len(target_live)),
    ("archive", "🗄️ الأرشيف", len(archive_articles)),
]

nav_cols = st.columns(len(QUICK_NAV_CARDS), gap="small")
for idx_nc, (nc_key, nc_label, nc_count) in enumerate(QUICK_NAV_CARDS):
    with nav_cols[idx_nc]:
        is_active_nc = st.session_state["selected_nav_mode"] == nc_key
        if st.button(
            f"{nc_label} ({nc_count})",
            key=f"quick_nav_card_{nc_key}",
            type="primary" if is_active_nc else "secondary",
            use_container_width=True,
        ):
            _switch_active_view(nc_key)
            st.rerun()

# ---------------------------------------------------------------------
# 3. التخطيط الرئيسي: لوحة التحكم (25%) + منصة العرض (75%)
# ---------------------------------------------------------------------
col_side_panel, col_main_feed = st.columns([1, 3], gap="large")

with col_side_panel:
    render_html("""
    <div class="sidebar-section-card" dir="rtl">
        <div class="sidebar-section-title">📡 القائمة الموحدة لوظائف الرصد</div>
        <div class="sidebar-section-sub">اختر نوع الرصد أو المنصة أو الدولة لعرض أخبارها أو تشغيل الفحص المباشر</div>
    </div>
    """)

    def _on_dropdown_change():
        sel_val = st.session_state.get("sidebar_mode_selector", "all")
        st.session_state["selected_nav_mode"] = sel_val
        st.session_state["feed_page_limit"] = 15

    selected_mode_key = st.selectbox(
        "📂 قائمة الرصد الموحدة (اختر نوع الرصد):",
        options=UNIFIED_KEYS_LIST,
        index=UNIFIED_KEYS_LIST.index(st.session_state["selected_nav_mode"]),
        format_func=lambda k: f"{UNIFIED_KEY_TO_INFO[k][1]} — [{UNIFIED_KEY_TO_INFO[k][3]}]",
        key="sidebar_mode_selector",
        on_change=_on_dropdown_change,
    )
    st.session_state["selected_nav_mode"] = selected_mode_key

    scan_target_key = "intl" if selected_mode_key.startswith("intl") else ("all" if selected_mode_key == "archive" else selected_mode_key)
    scan_target_short = UNIFIED_KEY_TO_INFO[selected_mode_key][2]

    if st.button(f"▶ تشغيل رصد ({scan_target_short})", key="sidebar_start_scan_btn", type="primary", use_container_width=True):
        clear_stop_scan()
        triggered_mode = scan_target_key

    if st.button("⏹ إيقاف عملية الرصد", key="sidebar_stop_scan_btn", type="secondary", use_container_width=True):
        request_stop_scan()

    # إدارة قنوات الرصد المخصص (محمية بصلاحية المشرف وفحص SSRF)
    if selected_mode_key == "target":
        render_html("""
        <div class="sidebar-section-card" dir="rtl" style="margin-top:10px;">
            <div class="sidebar-section-title">🎯 إدارة قنوات وروابط الرصد المخصص</div>
            <div class="sidebar-section-sub">تعديل القنوات والروابط المخصصة متاح للمشرف فقط لحماية المنصة</div>
        </div>
        """)
        if not is_admin:
            st.info("🔒 افتح قفل «إعدادات المشرف» أدناه لإضافة أو حذف روابط الرصد المخصص.")
        else:
            with st.form("add_custom_target_form", clear_on_submit=True):
                new_t_url = st.text_input("الرابط أو اسم القناة/الصفحة", placeholder="https://youtube.com/@channel أو اسم قناة...")
                new_t_kw = st.text_input("كلمة فلترة داخل القناة (اختياري)", placeholder="مثال: المجلس الأعلى، محكمة...")
                add_t_btn = st.form_submit_button("➕ إضافة إلى قائمة الرصد المخصص")
                if add_t_btn and new_t_url.strip():
                    candidate_url = new_t_url.strip()
                    if "://" in candidate_url:
                        ok_u, err_u = validate_public_url(candidate_url, resolve_dns=True)
                        if not ok_u:
                            st.error(f"🛡️ تم رفض الرابط: {err_u}")
                            candidate_url = ""
                    if candidate_url:
                        custom_targets.append({"url": candidate_url, "keyword": new_t_kw.strip()})
                        save_custom_targets(custom_targets, purge_callback=purge_invalid_articles_from_db)
                        _bump_ui_cache()
                        st.rerun()

        if st.button("🔴 فحص فوري لقنوات يوتيوب (RSS)", key="btn_fast_yt_rss_now", use_container_width=True):
            with st.spinner("جاري فحص خلاصات RSS الرسمية لقنوات يوتيوب المضافة..."):
                yt_stats = run_fast_youtube_rss_cycle(send_alerts=is_admin)
            _bump_ui_cache()
            st.success(
                f"✅ تم فحص {yt_stats['channels_checked']} قناة يوتيوب — فيديوهات جديدة: {yt_stats['new_videos']} (حُفظ: {yt_stats['saved_db']})"
            )

        for idx, t_item in enumerate(list(custom_targets)):
            kw_tag = f" ({t_item['keyword']})" if t_item.get("keyword") else ""
            render_html(
                f"<div style='font-size:0.82rem;color:#f8fafc;direction:ltr;text-align:left;word-break:break-all;"
                f"background:rgba(9,28,34,0.85);border:1px solid rgba(212,175,55,0.3);padding:6px 8px;border-radius:8px;margin-top:6px;'>"
                f"🔗 {html.escape(t_item['url'])}{html.escape(kw_tag)}</div>"
            )
            if is_admin and st.button(f"🗑️ حذف الرابط #{idx + 1}", key=f"del_target_{idx}", use_container_width=True):
                custom_targets.pop(idx)
                save_custom_targets(custom_targets, purge_callback=purge_invalid_articles_from_db)
                _bump_ui_cache()
                st.rerun()

    render_html('<div style="margin-top:10px;margin-bottom:4px;font-size:0.88rem;font-weight:800;color:#f3e5ab;">🎯 رصد الويب بكلمة مفتاحية والفترة الزمنية:</div>')
    kw_input_side = st.text_input(
        "كلمة مفتاحية للرصد في الويب (اختياري):",
        value=st.session_state.get("session_kw_input", cfg.get("keywords_input", "")),
        placeholder="اكتب كلمة أو جملة لرصدها في الويب...",
        key="sidebar_kw_direct_input",
    )
    period_options = list(SEARCH_PERIOD_MAP.keys())
    curr_period = st.session_state.get("session_search_period", cfg.get("search_period", "آخر 7 أيام"))
    selected_period = st.selectbox(
        "⏱️ الفترة الزمنية للرصد:",
        options=period_options,
        index=period_options.index(curr_period) if curr_period in period_options else 2,
        key="sidebar_period_direct_select",
    )
    st.session_state["session_kw_input"] = kw_input_side.strip()
    st.session_state["session_search_period"] = selected_period

    # Persist default keyword/period to server config ONLY when admin is unlocked
    if is_admin and (kw_input_side.strip() != cfg.get("keywords_input", "") or selected_period != cfg.get("search_period", "")):
        cfg["keywords_input"] = kw_input_side.strip()
        cfg["search_period"] = selected_period
        save_credentials(cfg)

    if st.button("📡 رصد الكلمة المفتاحية في الويب الآن", key="sidebar_kw_launch_scan_btn", use_container_width=True):
        if kw_input_side.strip():
            st.session_state["global_site_search"] = kw_input_side.strip()
            clear_stop_scan()
            triggered_mode = "web_keyword"
        else:
            clear_stop_scan()
            triggered_mode = scan_target_key

    # -----------------------------------------------------------------
    # قسم إعدادات المشرف (مصادقة PBKDF2 + قفل بعد 5 محاولات)
    # -----------------------------------------------------------------
    with st.expander("🔒 إعدادات المشرف والمفاتيح (محمي)", expanded=False):
        stored_pin_hash = str(cfg.get("admin_pin_hash") or "").strip()
        limiter = rt_state["admin_rate_limiter"]

        if not is_admin:
            if not stored_pin_hash:
                st.warning("⚠️ لم يتم إعداد رمز مشرف بعد. عيّن `ADMIN_PIN` في Secrets أو أنشئ رمزاً قوياً الآن (8 أحرف على الأقل).")
                init_pin = st.text_input("🔑 إنشاء رمز مشرف جديد", type="password", key="init_admin_pin")
                init_pin_conf = st.text_input("تأكيد رمز المشرف", type="password", key="init_admin_pin_conf")
                if st.button("🛡️ حفظ وتفعيل قفل المشرف", key="btn_init_admin_pin", use_container_width=True):
                    if len(init_pin.strip()) < 8:
                        st.error("❌ يجب أن يتكون الرمز من 8 أحرف/أرقام على الأقل.")
                    elif init_pin.strip() != init_pin_conf.strip():
                        st.error("❌ الرمزان غير متطابقين.")
                    else:
                        cfg["admin_pin_hash"] = hash_admin_secret(init_pin.strip())
                        save_credentials(cfg)
                        st.session_state["admin_settings_unlocked"] = True
                        st.success("✅ تم تفعيل حماية المشرف بنجاح.")
                        st.rerun()
            else:
                locked, wait_sec = limiter.is_locked()
                if locked:
                    st.error(f"🚫 تم قفل المحاولات مؤقتاً لحماية النظام. حاول بعد {wait_sec} ثانية.")
                else:
                    pin_input = st.text_input("🔑 الرمز السري للمشرف", type="password", key="admin_pin_login_input", placeholder="أدخل رمز المشرف...")
                    if st.button("🔓 فتح قفل الإعدادات", key="btn_unlock_admin", use_container_width=True):
                        if verify_admin_secret(pin_input, stored_pin_hash):
                            limiter.record_success()
                            st.session_state["admin_settings_unlocked"] = True
                            st.rerun()
                        else:
                            now_locked, rem = limiter.record_failure()
                            if now_locked:
                                st.error(f"🚫 تجاوزت الحد المسموح. تم القفل لمدة {rem} ثانية.")
                            else:
                                st.error(f"❌ الرمز السري غير صحيح (المحاولات المتبقية: {rem})")
        else:
            if st.button("🔒 قفل الإعدادات وإخفاء المفاتيح", key="btn_lock_admin", use_container_width=True):
                st.session_state["admin_settings_unlocked"] = False
                st.rerun()

            st.markdown("##### ⚙️ مفاتيح الربط والرصد التلقائي")
            gemini_key_in = st.text_input("مفتاح Gemini API", value=cfg.get("gemini_api_key", ""), type="password")
            tg_token_in = st.text_input("Telegram Bot Token", value=cfg.get("telegram_bot_token", ""), type="password")
            tg_chat_in = st.text_input("Telegram Chat ID", value=cfg.get("telegram_chat_id", ""), type="password")
            tg_allowed_in = st.text_input(
                "معرفات تلغرام المصرح لها (مفصولة بفاصلة)",
                value=cfg.get("telegram_allowed_chat_ids", cfg.get("telegram_chat_id", "")),
            )
            auto_mon_in = st.toggle("تفعيل الرصد الدوري التلقائي", value=bool(cfg.get("auto_monitor", True)))
            interval_options = list(INTERVAL_MAP.keys())
            curr_interval = cfg.get("monitor_interval", "كل ساعة")
            interval_in = st.selectbox(
                "فترة الرصد التلقائي",
                options=interval_options,
                index=interval_options.index(curr_interval) if curr_interval in interval_options else 0,
            )
            osiris_tg_in = st.text_area(
                "قنوات تلغرام المفتوحة للرصد (t.me/s) مفصولة بفاصلة",
                value=cfg.get("osiris_telegram_channels", ",".join(DEFAULT_OSIRIS_TELEGRAM_CHANNELS)),
                height=72,
            )
            enable_gdelt_in = st.toggle("تفعيل رصد GDELT العالمي الفوري", value=bool(cfg.get("enable_gdelt", True)))

            st.markdown("##### 🛡️ تغيير الرمز السري للمشرف")
            new_pin_in = st.text_input("الرمز السري الجديد (8 رموز على الأقل، اتركه فارغاً للإبقاء على الحالي)", type="password", key="new_admin_pin_input")
            confirm_pin_in = st.text_input("تأكيد الرمز السري الجديد", type="password", key="confirm_admin_pin_input")

            if st.button("💾 حفظ جميع الإعدادات", key="btn_save_admin_cfg", use_container_width=True):
                pin_ok = True
                if new_pin_in.strip():
                    if new_pin_in.strip() != confirm_pin_in.strip():
                        st.error("❌ الرمز السري الجديد وتأكيده غير متطابقين")
                        pin_ok = False
                    elif len(new_pin_in.strip()) < 8:
                        st.error("❌ يجب أن يتكون الرمز السري من 8 رموز على الأقل")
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
                    st.success("✅ تم حفظ الإعدادات بنجاح")

            st.markdown("##### 🗄️ النسخ الاحتياطي للأرشيف (عند الطلب)")
            if st.button("📦 تجهيز ملف النسخة الاحتياطية (JSON)", key="btn_prep_backup", use_container_width=True):
                st.session_state["_backup_json_bytes"] = json.dumps(all_articles, ensure_ascii=False, indent=2).encode("utf-8")
            if st.session_state.get("_backup_json_bytes"):
                st.download_button(
                    "⬇️ تحميل أرشيف البيانات (JSON)",
                    data=st.session_state["_backup_json_bytes"],
                    file_name="justice_monitor_backup.json",
                    mime="application/json",
                    use_container_width=True,
                )

            uploaded_backup = st.file_uploader("⬆️ استعادة أرشيف JSON (حد أقصى 10MB)", type=["json"])
            if uploaded_backup is not None:
                ok_b, err_b, cleaned_records = validate_backup_payload(uploaded_backup.read())
                if not ok_b:
                    st.error(f"❌ {err_b}")
                else:
                    with open(ARCHIVE_JSON_FILE, "w", encoding="utf-8") as f:
                        json.dump(cleaned_records, f, ensure_ascii=False, indent=2)
                    init_db(force=True)
                    _bump_ui_cache()
                    st.success(f"✅ تمت استعادة {len(cleaned_records)} سجل بنجاح بعد التحقق الأمني.")
                    st.rerun()

# ---------------------------------------------------------------------
# 4. القسم الرئيسي: البحث والفلاتر والأدوات الاستخباراتية والتقارير
# ---------------------------------------------------------------------
with col_main_feed:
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
                f"""
                <div class="radar-panel" dir="rtl">
                    <div class="radar-scanner"></div>
                    <div style="flex:1;direction:rtl;text-align:right;">
                        <div style="font-size:1rem;font-weight:800;color:#f3e5ab;margin-bottom:3px;">
                            📡 {html.escape(clean_display_text(status_msg))}
                        </div>
                        <div style="font-size:0.82rem;color:#cbd5e1;">
                            مسح ذكي بزاوية 360° ({html.escape(s_period)})... ({pct_int}%)
                        </div>
                    </div>
                </div>
                """,
                target=radar_placeholder,
            )
            progress_placeholder.progress(pct_int / 100.0)

        kw = st.session_state.get("session_kw_input", cfg.get("keywords_input", ""))
        collected = []
        is_target_mode = mode_key == "target"

        if mode_key == "all":
            steps = [
                ("الصحف المغربية", lambda cb: scrape_moroccan_press(kw, s_period, cb)),
                ("الصحافة الدولية", lambda cb: scrape_international_press(kw, s_period, cb)),
                ("قنوات تلغرام المفتوحة (OSINT)", lambda cb: scrape_telegram_osint_channels(kw, s_period, cb)),
                ("بوابة GDELT العالمية", lambda cb: scrape_gdelt_live_events(kw, s_period, cb) if cfg.get("enable_gdelt", True) else []),
                ("يوتيوب", lambda cb: scrape_youtube_platform(kw, s_period, cb)),
                ("فيسبوك", lambda cb: scrape_facebook_platform(kw, s_period, cb)),
                ("منصة إكس", lambda cb: scrape_x_platform(kw, s_period, cb)),
                ("تيك توك وإنستغرام ولينكدإن", lambda cb: scrape_other_platforms(kw, s_period, cb)),
                ("الروابط والقنوات المخصصة", lambda cb: scrape_custom_targets(custom_targets, kw, s_period, cb)),
            ]
            for s_idx, (_, s_fn) in enumerate(steps):
                if is_stop_requested():
                    break
                base_p = s_idx / len(steps)
                span_p = 1.0 / len(steps)
                collected.extend(s_fn(lambda sub_p, msg, bp=base_p, sp=span_p: update_ui_progress(bp + sub_p * sp, msg)))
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
            collected = scrape_youtube_platform(kw, s_period, update_ui_progress)
        elif mode_key == "other":
            collected = scrape_other_platforms(kw, s_period, update_ui_progress)
        elif mode_key == "target":
            collected = scrape_custom_targets(custom_targets, kw, s_period, update_ui_progress)
        elif mode_key == "web_keyword":
            active_kw_q = (st.session_state.get("global_site_search") or kw or "").strip()
            collected = scrape_open_web_keyword(active_kw_q, s_period, update_ui_progress)

        if not is_stop_requested():
            update_ui_progress(0.94, "استخراج صور المقالات ومتونها وتلخيصها عبر Gemini AI...")
            is_web_kw = mode_key == "web_keyword"
            added_count = quick_process_and_save(collected, cfg, is_target_run=is_target_mode, open_web_keyword=is_web_kw)
            if is_web_kw:
                translated_kw_list = []
                for _wk_item in collected[:30]:
                    _ar_t, _ar_s = _ensure_arabic_title_and_summary(_wk_item, fast_render=False)
                    _wk_item["title"] = _ar_t
                    _wk_item["summary"] = _ar_s
                    _wk_item["category"] = "رصد حر بالويب"
                    translated_kw_list.append(_wk_item)
                st.session_state["last_web_keyword_results"] = translated_kw_list
                st.session_state["last_web_keyword_query"] = (st.session_state.get("global_site_search") or kw or "").strip()
                st.session_state["last_web_keyword_period"] = s_period
            _bump_ui_cache()
            update_ui_progress(1.0, "اكتملت عملية الرصد بنجاح")
            time.sleep(0.2)
            rt_state["last_done_mode"] = mode_key
            rt_state["last_done_count"] = added_count
            rt_state["last_done_ts"] = time.time()
        else:
            rt_state["last_done_mode"] = "stopped"
            rt_state["last_done_count"] = 0
            rt_state["last_done_ts"] = time.time()

        rt_state["active_scan"] = None
        radar_placeholder.empty()
        progress_placeholder.empty()

    if triggered_mode:
        execute_interactive_scan(triggered_mode)
        st.rerun()

    if time.time() - float(rt_state.get("last_done_ts", 0)) < 25:
        if rt_state.get("last_done_mode") == "stopped":
            render_html('<div class="done-banner" dir="rtl" style="background:rgba(127,29,29,0.85);border-color:#f87171;"><span>🛑 تم إيقاف عملية الرصد بطلب من المستخدم</span><span>STOPPED</span></div>', target=done_placeholder)
        elif rt_state.get("last_done_mode"):
            c_new = int(rt_state.get("last_done_count", 0))
            render_html(f'<div class="done-banner" dir="rtl"><span>✨ تـم بنجاح / DONE — تم رصد وتحديث القاعدة ({c_new} منشور/خبر جديد)</span><span>100% DONE ✅</span></div>', target=done_placeholder)

    mode_feeds_map = {
        "all": (live_articles, "جميع الأخبار النشطة (الرصد الشامل)"),
        "press": (press_live, "الصحف والمواقع الوطنية المغربية"),
        "intl": (intl_live, "الصحافة الدولية — جميع الدول"),
        "intl_ma": ([a for a in intl_live if a.get("_intl_topic") == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب"], "الصحافة الدولية — أخبار تتطرق للمغرب"),
        "intl_us": ([a for a in intl_live if a.get("_intl_country") == "الولايات المتحدة"], "الصحافة الأمريكية (USA)"),
        "intl_fr": ([a for a in intl_live if a.get("_intl_country") == "فرنسا"], "الصحافة الفرنسية (France)"),
        "intl_es": ([a for a in intl_live if a.get("_intl_country") == "إسبانيا"], "الصحافة الإسبانية (Spain)"),
        "intl_dz": ([a for a in intl_live if a.get("_intl_country") == "الجزائر"], "الصحافة الجزائرية (Algeria)"),
        "intl_gl": ([a for a in intl_live if a.get("_intl_country") == "دولي"], "المحاكم والهيئات الدولية (CIJ / CPI / CJUE)"),
        "tg_osint": (tg_osint_live, "قنوات تلغرام المفتوحة (OSINT — t.me/s)"),
        "fb": (fb_live, "منصة فيسبوك — الصفحات والمنشورات القضائية"),
        "x": (x_live, "منصة إكس (X) — التغريدات والحسابات"),
        "yt": (yt_live, "منصة يوتيوب — القنوات والفيديوهات"),
        "other": (other_live, "منصات رقمية أخرى — تيك توك • إنستغرام • لينكدإن"),
        "target": (target_live, "الرصد المخصص — القنوات والصفحات المحددة"),
        "archive": (archive_articles, "الأرشيف الشامل للأخبار السابقة (+24 ساعة)"),
    }
    active_feed_list, active_feed_title = mode_feeds_map.get(selected_mode_key, (live_articles, "جميع الأخبار النشطة"))
    displayed_articles = list(active_feed_list)

    if "global_site_search" not in st.session_state:
        st.session_state["global_site_search"] = ""

    with st.form("main_keyword_hub_form", clear_on_submit=False):
        col_kw_box, col_btn_search, col_btn_webscan, col_btn_reset = st.columns([2.7, 1.15, 1.35, 0.7])
        with col_kw_box:
            kw_form_val = st.text_input(
                "أدخل الكلمة أو الكلمات المفتاحية للبحث أو الرصد:",
                value=st.session_state.get("global_site_search", ""),
                placeholder="✍️ اكتب الكلمة المفتاحية (مثال: المجلس الأعلى، محكمة النقض، المغرب)...",
                label_visibility="collapsed",
            )
        with col_btn_search:
            search_clicked = st.form_submit_button("🔎 بحث في المرصد", type="primary", use_container_width=True)
        with col_btn_webscan:
            webscan_clicked = st.form_submit_button("📡 رصد في الويب", type="primary", use_container_width=True)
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

    col_gs_scope, col_gs_sort = st.columns(2)
    with col_gs_scope:
        search_scope = st.selectbox("📂 نطاق البحث:", options=["في جميع الأخبار النشطة والأرشيف", "في القسم المعروض حالياً", "في الأخبار النشطة فقط", "في الأرشيف فقط"], key="global_search_scope")
    with col_gs_sort:
        sort_order = st.selectbox("↕️ ترتيب النتائج:", options=["الأحدث نشراً أولاً", "الأحدث رصداً أولاً", "الأقدم أولاً"], key="global_sort_order")

    available_sources = sorted({clean_display_text(a.get("source_name") or "") for a in displayed_articles if clean_display_text(a.get("source_name") or "")})
    available_geos = sorted({clean_display_text(a.get("geo_region") or "") for a in displayed_articles if clean_display_text(a.get("geo_region") or "") and clean_display_text(a.get("geo_region") or "") != "غير محدد جغرافياً"})

    col_af_country, col_af_geo, col_af_topic, col_af_source, col_af_time = st.columns(5)
    with col_af_country:
        adv_country = st.selectbox("🌍 الدولة:", options=["الكل", "المغرب", "الولايات المتحدة", "فرنسا", "إسبانيا", "الجزائر", "دولي"], key="adv_filter_country")
    with col_af_geo:
        adv_geo = st.selectbox("📍 الجهة / المنطقة:", options=["الكل"] + available_geos, key="adv_filter_geo")
    with col_af_topic:
        adv_topic = st.selectbox("⚖️ الموضوع:", options=["الكل", "شؤون قضائية ومحاكم", "يتطرق للمغرب", "قضاء دولي", "قضايا وتسليم واتفاقيات"], key="adv_filter_topic")
    with col_af_source:
        adv_source = st.selectbox("🗞️ المصدر:", options=["الكل"] + available_sources[:80], key="adv_filter_source")
    with col_af_time:
        adv_time = st.selectbox("⏱️ وقت النشر:", options=["كل الأوقات", "آخر 6 ساعات", "آخر 24 ساعة", "آخر 3 أيام", "آخر 7 أيام", "آخر 30 يوماً"], key="adv_filter_time")

    if global_search_q.strip():
        q_gs = global_search_q.strip()
        # Use SQLite FTS5 first when searching across all articles for sub-millisecond performance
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

    # الأدوات الاستخباراتية وفحص العقوبات (مع حماية SSRF في inspect_domain_recon)
    with st.expander("🛡️ فحص الكيانات والعقوبات الدولية (OpenSanctions / OFAC SDN) والتحقق من المواقع", expanded=False):
        tab_sanctions, tab_recon = st.tabs(["⚖️ فحص قوائم العقوبات (OFAC)", "🌐 فحص النطاقات وموثوقية المواقع (RECON)"])
        with tab_sanctions:
            with st.form("opensanctions_search_form", clear_on_submit=False):
                col_os_q, col_os_type, col_os_btn = st.columns([2.2, 1.4, 1.0])
                with col_os_q:
                    os_query = st.text_input("اسم الشخص أو الشركة أو الكيان أو السفينة:", key="os_sanctions_query_in")
                with col_os_type:
                    os_schema = st.selectbox("نوع الكيان:", options=["الكل", "أشخاص (Person)", "شركات ومنظمات (Company / Organization)", "سفن وطائرات (Vessel / Aircraft)"], key="os_sanctions_schema_in")
                with col_os_btn:
                    st.markdown("<div style='height:26px;'></div>", unsafe_allow_html=True)
                    os_submitted = st.form_submit_button("🔎 فحص فوري", type="primary", use_container_width=True)
            if os_submitted and os_query.strip():
                with st.spinner("جاري مطابقة الكيان مع قاعدة بيانات OpenSanctions / OFAC SDN..."):
                    os_hits, os_total, os_src = search_opensanctions_entities(os_query.strip(), schema_filter=os_schema, limit=25)
                if os_hits:
                    st.warning(f"⚠️ تم العثور على {len(os_hits)} تطابق(ات) ضمن {os_total:,} سجل في {os_src}:")
                    for h_item in os_hits:
                        render_html(
                            f'<div style="background:rgba(127,29,29,0.28);border:1px solid rgba(248,113,113,0.55);border-right:4px solid #ef4444;border-radius:10px;padding:10px 14px;margin-bottom:8px;" dir="rtl">'
                            f'<strong style="color:#fecaca;">🚨 {html.escape(h_item["name"])}</strong> '
                            f'<span style="background:#991b1b;color:#fff;font-size:0.74rem;padding:2px 8px;border-radius:999px;">OFAC SDN ({html.escape(h_item["schema"])})</span>'
                            f'<div style="font-size:0.8rem;color:#e2e8f0;margin-top:4px;">الدول: {html.escape(h_item.get("countries") or "غير محدد")} • بدائل: {html.escape((h_item.get("aliases") or "لا يوجد")[:180])}</div></div>'
                        )
                else:
                    st.success(f"✅ لا يوجد تطابق مسجل لـ «{os_query.strip()}» ضمن {os_total:,} سجل في {os_src}.")

        with tab_recon:
            with st.form("recon_domain_form", clear_on_submit=False):
                col_rc_d, col_rc_b = st.columns([3.0, 1.0])
                with col_rc_d:
                    rc_domain_in = st.text_input("أدخل اسم النطاق أو رابط الموقع للتحقق التقني:", placeholder="hespress.com", key="rc_domain_input")
                with col_rc_b:
                    st.markdown("<div style='height:26px;'></div>", unsafe_allow_html=True)
                    rc_submitted = st.form_submit_button("🛰️ فحص النطاق", type="primary", use_container_width=True)
            if rc_submitted and rc_domain_in.strip():
                with st.spinner("جاري فحص DNS وشهادة SSL وبيانات RDAP (مع حماية SSRF)..."):
                    rc_res = inspect_domain_recon(rc_domain_in.strip())
                if rc_res.get("error"):
                    st.error(rc_res["error"])
                else:
                    ips_txt = ", ".join(rc_res.get("ips") or []) or "غير متاح"
                    render_html(
                        f'<div style="background:rgba(9,28,34,0.9);border:1px solid rgba(45,212,191,0.4);border-radius:10px;padding:12px 14px;" dir="rtl">'
                        f'<div style="font-size:0.95rem;font-weight:900;color:#f3e5ab;margin-bottom:6px;">🌐 نتائج الفحص التقني: <span dir="ltr">{html.escape(rc_res["host"])}</span></div>'
                        f'<div style="font-size:0.84rem;color:#e2e8f0;line-height:1.8;">'
                        f'• <b>عناوين IP:</b> <span dir="ltr">{html.escape(ips_txt)}</span><br/>'
                        f'• <b>شهادة SSL:</b> {html.escape(rc_res["ssl_issuer"])} (تنتهي: <span dir="ltr">{html.escape(rc_res["ssl_expires"])}</span>)<br/>'
                        f'• <b>الجهة المسجلة (RDAP):</b> {html.escape(rc_res["rdap_registrar"])}</div></div>'
                    )

    # استوديو التقرير اليومي (توليد PDF/Word عند الطلب فقط + حماية إرسال تلغرام بصلاحية المشرف)
    with st.expander("📑 التقرير اليومي (21:00) — تصدير PDF / Word وإرسال «جولة في الصحافة» لتلغرام", expanded=False):
        ma_clock_now = _get_morocco_now()
        last_rep_dt = monitor_state.get("last_daily_report_date") or "لم يُرسل بعد"
        render_html(
            f'<div style="background:rgba(7,25,32,0.85);border:1px solid rgba(212,175,55,0.4);border-right:4px solid #d4af37;border-radius:12px;padding:10px 14px;margin-bottom:10px;" dir="rtl">'
            f'<div style="font-size:0.94rem;font-weight:900;color:#f3e5ab;">🕘 جدولة التقرير اليومي الآلي: الساعة 21:00 مساءً (توقيت المغرب)</div>'
            f'<div style="font-size:0.8rem;color:#cbd5e1;margin-top:2px;">التوقيت الحالي بالمغرب: <strong style="color:#6ee7b7;" dir="ltr">{ma_clock_now.strftime("%Y-%m-%d %H:%M")}</strong> • آخر إرسال لتلغرام: <strong style="color:#f3e5ab;" dir="ltr">{html.escape(str(last_rep_dt))}</strong></div></div>'
        )
        rep_mode_choice = st.selectbox(
            "📋 نوع التقرير المطلوب:",
            options=[
                "تقرير يومي تركيبي شامل (أهم أخبار القضاء الوطني والدولي والمغرب)",
                "تقرير مخصص بناءً على الفلاتر والنتائج المعروضة حالياً",
            ],
            key="daily_report_mode_select",
        )
        is_custom_rep = "مخصص" in rep_mode_choice
        active_filters_desc = f"القسم: {active_feed_title} | الدولة: {adv_country} | الجهة: {adv_geo} | الموضوع: {adv_topic} | المصدر: {adv_source} | الوقت: {adv_time}"
        rep_source_pool = displayed_articles if is_custom_rep else all_articles

        col_gen_btn, col_tg_btn = st.columns(2)
        with col_gen_btn:
            if st.button("✨ توليد ومعاينة التقرير الآن", key="btn_build_daily_report_now", type="primary", use_container_width=True):
                rep_obj = build_daily_report_data(rep_source_pool, cfg, report_type="custom" if is_custom_rep else "composite", filter_summary=active_filters_desc if is_custom_rep else "")
                st.session_state["generated_report_obj"] = rep_obj
                st.session_state.pop("_cached_pdf_tuple", None)
                st.session_state.pop("_cached_docx_bytes", None)
        with col_tg_btn:
            if st.button("✈️ إرسال «جولة في الصحافة» إلى تلغرام الآن", key="btn_send_tg_press_review_now", use_container_width=True):
                if not is_admin:
                    st.warning("🔒 إرسال التقرير يدوياً إلى تلغرام مخصص للمشرف فقط. افتح قفل الإعدادات أولاً.")
                else:
                    tok_r = str(cfg.get("telegram_bot_token") or "").strip()
                    cid_r = str(cfg.get("telegram_chat_id") or "").strip()
                    if not tok_r or not cid_r:
                        st.error("❌ يرجى ضبط Telegram Bot Token و Chat ID في إعدادات المشرف أو Secrets.")
                    elif send_telegram_daily_press_review(cid_r, tok_r, articles_pool=rep_source_pool, cfg=cfg, report_type="custom" if is_custom_rep else "composite", filter_summary=active_filters_desc if is_custom_rep else ""):
                        st.success("✅ تم إرسال التقرير اليومي إلى تلغرام بنجاح")
                    else:
                        st.error("❌ تعذر إرسال التقرير إلى تلغرام؛ تحقق من الإعدادات")

        gen_rep = st.session_state.get("generated_report_obj")
        if isinstance(gen_rep, dict):
            render_html(
                f'<div style="background:rgba(11,36,44,0.92);border:1px solid rgba(20,184,166,0.45);border-radius:12px;padding:12px 15px;margin:10px 0;" dir="rtl">'
                f'<div style="font-size:1rem;font-weight:900;color:#f3e5ab;margin-bottom:4px;">{html.escape(gen_rep["title"])}</div>'
                f'<div style="font-size:0.88rem;color:#f1f5f9;line-height:1.75;"><strong>📌 الخلاصة التركيبية:</strong><br/>{html.escape(gen_rep["synthesis"])}</div></div>'
            )
            col_dl_pdf, col_dl_docx = st.columns(2)
            with col_dl_pdf:
                if "_cached_pdf_tuple" not in st.session_state:
                    if st.button("⚙️ تجهيز ملف PDF للتحميل", key="btn_prep_pdf", use_container_width=True):
                        with st.spinner("جاري توليد ملف PDF..."):
                            st.session_state["_cached_pdf_tuple"] = generate_report_pdf_bytes(gen_rep)
                            st.rerun()
                else:
                    pdf_bytes, pdf_mime, pdf_fname = st.session_state["_cached_pdf_tuple"]
                    st.download_button("📄 تحميل التقرير (PDF)", data=pdf_bytes, file_name=pdf_fname, mime=pdf_mime, key="dl_daily_report_pdf", use_container_width=True)
            with col_dl_docx:
                if "_cached_docx_bytes" not in st.session_state:
                    if st.button("⚙️ تجهيز ملف Word (.docx) للتحميل", key="btn_prep_docx", use_container_width=True):
                        with st.spinner("جاري توليد ملف Word..."):
                            st.session_state["_cached_docx_bytes"] = generate_report_docx_bytes(gen_rep)
                            st.rerun()
                else:
                    st.download_button(
                        "📝 تحميل التقرير (Word .docx)",
                        data=st.session_state["_cached_docx_bytes"],
                        file_name=f"marsad_report_{gen_rep['date_str']}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        key="dl_daily_report_docx",
                        use_container_width=True,
                    )

    total_matching = len(displayed_articles)
    page_limit = int(st.session_state.get("feed_page_limit", 15))
    paginated_articles = displayed_articles[:page_limit]

    render_html(
        f'<div class="active-feed-banner" dir="rtl">'
        f'<div style="font-size:1.02rem;font-weight:900;color:#f8fafc;">📌 القسم المعروض: <span style="color:#f3e5ab;">{html.escape(active_feed_title)}</span></div>'
        f'<div style="font-size:0.84rem;font-weight:800;color:#6ee7b7;background:rgba(16,185,129,0.16);border:1px solid rgba(52,211,153,0.4);padding:4px 14px;border-radius:999px;">إجمالي النتائج: {total_matching} (المعروض: {len(paginated_articles)})</div></div>'
    )

    render_article_cards(paginated_articles, empty_msg="لا توجد منشورات تطابق معايير الفلترة الحالية.")

    if total_matching > page_limit:
        if st.button(f"⬇️ عرض المزيد من الأخبار ({total_matching - page_limit} خبر إضافي)", key="btn_load_more_articles", use_container_width=True):
            st.session_state["feed_page_limit"] = page_limit + 20
            st.rerun()

# ---------------------------------------------------------------------
# 5. فحص الرصد الدوري غير المتزامن
# ---------------------------------------------------------------------
if os.environ.get("ENABLE_IN_APP_BG_MONITOR", "0") == "1" and cfg.get("auto_monitor", True):
    interval_sec = INTERVAL_MAP.get(cfg.get("monitor_interval", "كل ساعة"), 3600)
    last_run_ts = float(monitor_state.get("last_auto_run", 0))
    if time.time() - last_run_ts >= interval_sec and not rt_state.get("bg_scanning", False) and rt_state.get("active_scan") is None:
        threading.Thread(target=run_headless_background_cycle, daemon=True, name="OnLoadAsyncCycle").start()
