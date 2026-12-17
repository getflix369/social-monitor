"""UI rendering components with strict XSS URL sanitization, Morocco timezone display,
and Streamlit data caching.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import time
from typing import Any, Dict, List, Optional

import streamlit as st

from core.database import fetch_articles_from_db
from core.security import sanitize_href_url
from core.text_utils import (
    clean_display_text,
    clean_social_post_url,
    extract_thumbnail_for_item,
    format_morocco_datetime,
    format_relative_arabic,
    get_fallback_thumbnail_data_uri,
)
from services.ai_analyzer import _ensure_arabic_title_and_summary


def compact_html(raw_html: str) -> str:
    return "\n".join(line.strip() for line in raw_html.splitlines() if line.strip())


def render_html(raw_html: str, target=None) -> None:
    cleaned = compact_html(raw_html)
    if target is not None:
        target.markdown(cleaned, unsafe_allow_html=True)
    else:
        st.markdown(cleaned, unsafe_allow_html=True)


def inject_app_styles() -> None:
    css_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "styles.css")
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            css_content = f.read()
        render_html(f"<style>\n{css_content}\n</style>")


@st.cache_data(ttl=25, show_spinner=False)
def get_cached_articles(cache_bust: float = 0.0) -> List[Dict[str, Any]]:
    """Cached article loader to prevent redundant SQLite reads on every Streamlit rerun."""
    return fetch_articles_from_db(use_cache=True)


def get_article_selection_key(item: Dict[str, Any]) -> str:
    """Stable unique selection key for an article across pagination and view switches."""
    u = str(item.get("url") or "").strip()
    if u:
        return u
    return f"id:{item.get('id', '')}|{item.get('title', '')}"


def render_article_cards(
    items_list: List[Dict[str, Any]],
    empty_msg: str = "لا توجد منشورات مرصودة حالياً في هذا القسم.",
    selectable: bool = False,
    selected_keys: Optional[set] = None,
    on_toggle_cb=None,
) -> None:
    if not items_list:
        render_html(
            f"<div dir='rtl' style='direction:rtl;text-align:center;padding:30px;color:#cbd5e1;"
            f"background:rgba(9,28,34,0.75);border-radius:16px;border:1px dashed rgba(212,175,55,0.35);'>"
            f"{html.escape(empty_msg)}</div>"
        )
        return

    plat_css_map = {
        "الصحف": "plat-press",
        "صحافة دولية": "plat-intl",
        "فيسبوك": "plat-fb",
        "إكس": "plat-x",
        "يوتيوب": "plat-yt",
        "أخرى": "plat-other",
    }

    plat_type_label = {
        "الصحف": "📰 صحافة وطنية",
        "صحافة دولية": "🌍 صحافة دولية",
        "تلغرام OSINT": "✈️ تلغرام OSINT",
        "فيسبوك": "🟦 منشور فيسبوك",
        "إكس": "⬛ منشور إكس",
        "يوتيوب": "🟥 فيديو يوتيوب",
        "أخرى": "🟪 منشور رقمي",
    }

    cards_buffer = []
    for item in items_list:
        plat = clean_display_text(item.get("platform") or "الصحف")
        css_cls = plat_css_map.get(plat, "plat-press")
        type_badge_txt = plat_type_label.get(plat, plat)

        raw_src = clean_display_text(item.get("source_name") or plat)
        raw_title, raw_summary = _ensure_arabic_title_and_summary(item, fast_render=True)

        pub_ts = float(item.get("pub_timestamp") or (time.time() - 3600))
        raw_pub_date = clean_display_text(item.get("pub_date") or "") or format_morocco_datetime(pub_ts)
        mon_ts = float(item.get("created_at") or pub_ts)
        mon_date_str = format_morocco_datetime(mon_ts)

        raw_url = str(item.get("url") or "#").strip()
        # Strict protocol validation prevents javascript: XSS
        clean_link_url = sanitize_href_url(clean_social_post_url(raw_url), default="#")

        fallback_svg_uri = get_fallback_thumbnail_data_uri(plat, raw_src)
        raw_img = sanitize_href_url((item.get("image_url") or "").strip(), default="")
        if not raw_img and ("youtube.com" in clean_link_url or "youtu.be" in clean_link_url):
            raw_img = sanitize_href_url(extract_thumbnail_for_item(clean_link_url, "", plat), default="")
        final_img_src = html.escape(raw_img if raw_img else fallback_svg_uri, quote=True)
        fallback_svg_safe = html.escape(fallback_svg_uri, quote=True)

        title_safe = html.escape(raw_title)
        summary_safe = html.escape(raw_summary)
        source_safe = html.escape(raw_src)
        pub_date_safe = html.escape(raw_pub_date)
        mon_date_safe = html.escape(mon_date_str)
        rel_time = html.escape(format_relative_arabic(pub_ts))
        raw_cat_val = clean_display_text(item.get("category") or "شؤون قضائية")
        if plat != "صحافة دولية" and raw_cat_val in ("يتطرق للمغرب", "يهم المغرب", "يتعلق بالمغرب"):
            raw_cat_val = "شؤون قضائية ومحاكم"
        category_safe = html.escape(raw_cat_val)
        url_safe = html.escape(clean_link_url, quote=True)

        target_tag = (
            '<span class="badge-target">🎯 رصد مخصص</span>'
            if int(item.get("is_custom_target", 0)) == 1
            else ""
        )
        _card_geo_r = clean_display_text(item.get("geo_region") or "")
        _card_geo_c = clean_display_text(item.get("geo_city") or "")
        _geo_label = (
            f"{_card_geo_r} — {_card_geo_c}"
            if (_card_geo_r and _card_geo_c and _card_geo_c not in _card_geo_r)
            else (_card_geo_r or _card_geo_c)
        )
        geo_tag_html = (
            f'<span style="background:rgba(20,184,166,0.16);border:1px solid rgba(45,212,191,0.4);'
            f'color:#5eead4;font-size:0.74rem;font-weight:700;padding:2px 8px;border-radius:999px;">'
            f'📍 {html.escape(_geo_label)}</span>'
            if _geo_label and _geo_label != "غير محدد جغرافياً"
            else ""
        )

        sel_key = get_article_selection_key(item)
        is_sel = bool(selectable and selected_keys is not None and sel_key in selected_keys)
        sel_border = "border:1.5px solid #d4af37;box-shadow:0 0 0 1px rgba(212,175,55,0.35);" if is_sel else ""

        card_html = (
            f'<div class="news-card {css_cls}" dir="rtl" style="{sel_border}">'
            '<div class="news-card-layout" dir="rtl">'
            '<div class="news-thumb-box">'
            f'<img class="news-thumb-img" src="{final_img_src}" alt="thumbnail" loading="lazy" '
            f'referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=\'{fallback_svg_safe}\';" />'
            "</div>"
            '<div class="news-body-col" dir="rtl">'
            '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">'
            f'<span class="badge-plat">{html.escape(type_badge_txt)}</span>'
            f"{target_tag}{geo_tag_html}"
            f'<span style="font-weight:800;color:#e2e8f0;font-size:0.86rem;">{source_safe}</span>'
            f'<span style="color:#cbd5e1;font-size:0.82rem;">• {category_safe}</span>'
            "</div>"
            f'<div class="news-title"><a href="{url_safe}" target="_blank" rel="noopener noreferrer" '
            f'style="color:inherit;text-decoration:none;">{title_safe}</a></div>'
            '<div class="news-dates-row">'
            f'<span class="date-chip">📅 النشر: <strong style="color:#f3e5ab;" dir="ltr">{pub_date_safe}</strong> '
            f'<span style="color:#6ee7b7;">({rel_time})</span></span>'
            f'<span class="date-chip">📡 الرصد (توقيت المغرب): <strong style="color:#5eead4;" dir="ltr">{mon_date_safe}</strong></span>'
            "</div>"
            f'<div class="news-summary-box"><strong style="color:#f3e5ab;">📝 ملخص الخبر: </strong>{summary_safe}</div>'
            f'<div><a class="news-link" href="{url_safe}" target="_blank" rel="noopener noreferrer">🔗 فتح المصدر الأصلي</a></div>'
            "</div></div></div>"
        )
        if selectable:
            cb_hash = hashlib.md5(sel_key.encode("utf-8", errors="ignore")).hexdigest()[:12]
            cb_widget_key = f"sel_art_{cb_hash}"
            st.checkbox(
                f"☑️ تحديد للتصدير إلى Word — {raw_src}",
                value=is_sel,
                key=cb_widget_key,
                on_change=on_toggle_cb,
                args=(sel_key, cb_widget_key),
            )
            render_html(card_html)
        else:
            cards_buffer.append(card_html)

    if cards_buffer:
        render_html("\n".join(cards_buffer))
