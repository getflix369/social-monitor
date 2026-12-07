"""Telegram Bot alerts, daily press review, and allowlist-protected interactive commands.

Security upgrades:
- Zero hardcoded bot tokens or chat IDs.
- Strict allowlist check (`is_telegram_chat_authorized`) on every incoming message and callback.
- Safe URL sanitization before sending HTML links.
"""

from __future__ import annotations

import html
import json
import os
import time
from datetime import datetime, timezone

import requests

from config.constants import ARCHIVE_JSON_FILE, _TG_CALLBACK_MAP
from config.settings import load_credentials, load_monitor_state, save_monitor_state
from core.database import (
    _open_sqlite_conn,
    fetch_articles_from_db,
    load_telegram_sent_ledger,
    save_telegram_sent_ledger,
)
from core.logging_config import get_logger
from core.runtime import get_db_lock
from core.security import is_telegram_chat_authorized, sanitize_href_url
from core.text_utils import (
    clean_display_text,
    clean_social_post_url,
    compute_article_dedup_keys,
    detect_article_country_and_topic,
    normalize_press_platform_and_source,
    _has_morocco_reference,
    smart_search_articles,
)
from services.ai_analyzer import _ensure_arabic_title_and_summary
from services.reports import _get_morocco_now, build_daily_report_data

logger = get_logger("al_marsad.telegram")

def send_telegram_alert(item: dict, cfg: dict) -> bool:
  """إرسال إشعار تلغرام مرة واحدة فقط لكل خبر جديد بتنسيق HTML آمن وأزرار تصنيف تفاعلية."""
  token = (cfg.get("telegram_bot_token") or "").strip()
  chat_id = (cfg.get("telegram_chat_id") or "").strip()
  if not token or not chat_id:
    return False

  item_keys = compute_article_dedup_keys(item.get("title", ""), item.get("url", ""))
  lock = get_db_lock()
  with lock:
    ledger = load_telegram_sent_ledger()
    if int(item.get("telegram_sent", 0)) == 1 or (item_keys & ledger):
      return False
    ledger.update(item_keys)
    save_telegram_sent_ledger(ledger)

  platform_icons = {
      "الصحف": "📰",
      "صحافة دولية": "🌍",
      "فيسبوك": "🟦",
      "إكس": "⬛",
      "يوتيوب": "🟥",
      "أخرى": "🟪",
  }
  plat_tg = item.get("platform", "الصحف")
  icon = platform_icons.get(plat_tg, "📡")
  target_badge = "🎯 <b>[رصد مخصص]</b>\n" if item.get("is_custom_target") else ""
  monitored_dt = datetime.fromtimestamp(
      float(item.get("created_at") or time.time()), tz=timezone.utc
  ).strftime("%Y-%m-%d %H:%M")
  clean_u = clean_social_post_url(item.get("url", ""))

  country_tag, topic_tag = detect_article_country_and_topic(
      item.get("title", ""), item.get("raw_snippet", ""), clean_u, item.get("source_name", ""), plat_tg
  )
  country_flags = {"المغرب": "🇲🇦", "فرنسا": "🇫🇷", "إسبانيا": "🇪🇸", "الجزائر": "🇩🇿", "دولي": "🌐"}
  c_flag = country_flags.get(country_tag, "🌍")

  ar_title_tg, ar_summary_tg = _ensure_arabic_title_and_summary(item)
  msg_html = (
      f"⚖️ <b>المرصد القضائي</b>\n"
      f"{target_badge}"
      f"{icon} <b>المنصة:</b> {html.escape(plat_tg)} | {c_flag} <b>الدولة:</b> {html.escape(country_tag)}\n"
      f"🗞️ <b>المصدر:</b> {html.escape(str(item.get('source_name', '')))}\n"
      f"📅 <b>تاريخ النشر:</b> {html.escape(str(item.get('pub_date', '')))} | 📡 <b>الرصد:</b> {monitored_dt}\n"
      f"📌 <b>العنوان:</b> {html.escape(ar_title_tg)}\n\n"
      f"📝 <b>الملخص:</b> {html.escape(ar_summary_tg)}\n\n"
      f"🏷️ <b>التصنيف:</b> {html.escape(str(item.get('category', '') or topic_tag))}"
  )

  inline_kb = [
      [
          {"text": "🔗 فتح المصدر الأصلي", "url": clean_u},
          {"text": f"{c_flag} أخبار {country_tag}", "callback_data": {"الولايات المتحدة": "c_us", "فرنسا": "c_fr", "إسبانيا": "c_es", "الجزائر": "c_dz", "دولي": "c_gl"}.get(country_tag, "p_press")}
      ]
  ]

  try:
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": msg_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": {"inline_keyboard": inline_kb},
        },
        timeout=8,
    )
    return resp.status_code == 200
  except Exception:
    return False


def _send_telegram_batch_digest_bulletin(newly_added: list, cfg: dict):
  """إرسال بطاقة ملخص مصنفة بأزرار تفاعلية لكل وسيلة ودولة فور رصد أخبار جديدة."""
  if not newly_added:
    return
  token = (cfg.get("telegram_bot_token") or "").strip()
  chat_id = (cfg.get("telegram_chat_id") or "").strip()
  if not token or not chat_id:
    return

  c_press = len([x for x in newly_added if x.get("platform") == "الصحف"])
  c_intl = len([x for x in newly_added if x.get("platform") == "صحافة دولية"])
  c_fb = len([x for x in newly_added if x.get("platform") == "فيسبوك"])
  c_x = len([x for x in newly_added if x.get("platform") == "إكس"])
  c_yt = len([x for x in newly_added if x.get("platform") == "يوتيوب"])

  bulletin_lines = [
      "⚖️ *المرصد القضائي — موجز المستجدات الجديد*",
      f"📡 تم رصد وتوثيق *{len(newly_added)}* خبر ومستجد قضائي جديد:",
  ]
  if c_press:
    bulletin_lines.append(f"• 📰 *الصحافة المغربية:* {c_press} مقال")
  if c_intl:
    bulletin_lines.append(f"• 🌍 *الصحافة الدولية:* {c_intl} مقال")
  if c_fb:
    bulletin_lines.append(f"• 🟦 *فيسبوك:* {c_fb} منشور")
  if c_x:
    bulletin_lines.append(f"• ⬛ *إكس (تويتر):* {c_x} تغريدة")
  if c_yt:
    bulletin_lines.append(f"• 🟥 *يوتيوب:* {c_yt} فيديو")

  bulletin_lines.append("\n👇 *تصفح الأخبار مصنفة حسب الوسيلة والدولة عبر الأزرار أدناه:*")

  inline_kb = [
      [
          {"text": f"📰 الصحف ({c_press})", "callback_data": "p_press"},
          {"text": f"🌍 القائمة الفرعية للدولية ({c_intl})", "callback_data": "menu_intl"}
      ],
      [
          {"text": "🇺🇸 أمريكا", "callback_data": "c_us"},
          {"text": "🇫🇷 فرنسا", "callback_data": "c_fr"},
          {"text": "🇪🇸 إسبانيا", "callback_data": "c_es"},
          {"text": "🇩🇿 الجزائر", "callback_data": "c_dz"}
      ],
      [
          {"text": f"🟦 فيسبوك ({c_fb})", "callback_data": "p_fb"},
          {"text": f"⬛ إكس ({c_x})", "callback_data": "p_x"},
          {"text": f"🟥 يوتيوب ({c_yt})", "callback_data": "p_yt"}
      ],
      [
          {"text": "⚡ تشغيل رصد فوري الآن", "callback_data": "action_run_scan"},
          {"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"}
      ]
  ]

  try:
    requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": "\n".join(bulletin_lines),
            "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": inline_kb},
        },
        timeout=8,
    )
  except Exception:
    pass


def _get_all_articles_for_bot() -> list:
  """جلب كافة المقالات من قاعدة البيانات والأرشيف مع التطبيع لضمان عدم فراغ أي تصنيف في البوت."""
  try:
    arts = fetch_articles_from_db()
    if arts:
      for a in arts:
        normalize_press_platform_and_source(a)
      return arts
  except Exception:
    pass
  # احتياطي مباشر من ملف الأرشيف JSON
  if os.path.exists(ARCHIVE_JSON_FILE):
    try:
      with open(ARCHIVE_JSON_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
      if isinstance(data, list):
        for a in data:
          if isinstance(a, dict):
            normalize_press_platform_and_source(a)
        return [a for a in data if isinstance(a, dict)]
    except Exception:
      pass
  return []


def send_telegram_daily_press_review(
    chat_id: str,
    token: str,
    articles_pool: list = None,
    cfg: dict = None,
    report_type: str = "composite",
    filter_summary: str = "",
) -> bool:
  """إرسال التقرير اليومي «جولة في الصحافة» إلى بوت التلغرام بتنسيق منظم ومقسم بذكاء دون تجاوز حد تلغرام."""
  if not token or not chat_id:
    return False
  cfg = cfg if isinstance(cfg, dict) else load_credentials()
  pool = articles_pool if articles_pool is not None else _get_all_articles_for_bot()
  rep = build_daily_report_data(pool, cfg, report_type=report_type, filter_summary=filter_summary)

  header = (
      f"🗞️ <b>جولة في الصحافة — المرصد القضائي</b>\n"
      f"📅 <b>التاريخ:</b> {html.escape(rep['date_str'])} | 🕘 <b>الساعة:</b> {html.escape(rep['time_str'])}\n"
      f"📊 <b>الإحصائيات:</b> {rep['total_count']} خبر "
      f"(وطنية: {len(rep['national_items'])} • دولية عن المغرب: {len(rep['morocco_intl_items'])} • دولية أخرى: {len(rep['other_intl_items'])})\n"
      f"━━━━━━━━━━━━━━━━━━\n"
      f"📌 <b>الخلاصة التركيبية:</b>\n{html.escape(rep['synthesis'][:950])}"
  )

  chunks = [header]

  def _append_section_chunks(sec_header: str, items_list: list, limit: int = 6):
    if not items_list:
      return
    cur = f"<b>{html.escape(sec_header)}</b>"
    for idx, it in enumerate(items_list[:limit], 1):
      t_ar = html.escape((it.get("_ar_title") or it.get("title") or "")[:140])
      s_ar = html.escape((it.get("_ar_summary") or it.get("summary") or "")[:170])
      src_n = html.escape(clean_display_text(it.get("source_name") or it.get("platform") or ""))
      u_c = html.escape(clean_social_post_url(it.get("url") or "#"), quote=True)
      block = f'\n\n<b>{idx}.</b> <a href="{u_c}">{t_ar}</a>\n📝 {s_ar}\n🗞️ <i>{src_n}</i>'
      if len(cur) + len(block) > 3600:
        chunks.append(cur)
        cur = f"<b>{html.escape(sec_header)} (تتمة)</b>" + block
      else:
        cur += block
    if cur:
      chunks.append(cur)

  _append_section_chunks("📰 أولاً: أبرز عناوين الصحافة الوطنية المغربية", rep["national_items"], limit=6)
  _append_section_chunks("🇲🇦 ثانياً: الصحافة الدولية — ما يتطرق للمغرب", rep["morocco_intl_items"], limit=6)
  _append_section_chunks("🌍 ثالثاً: القضاء الدولي والصحافة الأجنبية", rep["other_intl_items"], limit=4)

  ok_any = False
  total_chunks = len(chunks)
  for c_idx, ch_txt in enumerate(chunks, 1):
    payload = {
        "chat_id": chat_id,
        "text": ch_txt[:3950],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if c_idx == total_chunks:
      payload["reply_markup"] = {
          "inline_keyboard": [
              [
                  {"text": "📰 الصحف الوطنية", "callback_data": "p_press"},
                  {"text": "🇲🇦 دولية عن المغرب", "callback_data": "t_ma"},
              ],
              [
                  {"text": "🔄 تحديث الجولة الصحفية", "callback_data": "action_daily_report"},
                  {"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"},
              ],
          ]
      }
    try:
      resp = requests.post(
          f"https://api.telegram.org/bot{token}/sendMessage",
          json=payload,
          timeout=8,
      )
      if resp.status_code == 200:
        ok_any = True
    except Exception:
      pass
  return ok_any


def check_and_run_scheduled_daily_report() -> bool:
  """التحقق من بلوغ الساعة التاسعة مساءً (21:00 بتوقيت المغرب) وإرسال التقرير اليومي «جولة في الصحافة» تلقائياً مرة واحدة يومياً."""
  try:
    cfg = load_credentials()
    if not cfg.get("daily_report_enabled", True):
      return False
    target_hour = int(cfg.get("daily_report_hour", 21))
    ma_now = _get_morocco_now()
    today_str = ma_now.strftime("%Y-%m-%d")
    if ma_now.hour < target_hour:
      return False
    m_state = load_monitor_state()
    if m_state.get("last_daily_report_date") == today_str:
      return False
    token = (cfg.get("telegram_bot_token") or "").strip()
    chat_id = (cfg.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
      return False
    sent_ok = send_telegram_daily_press_review(chat_id, token, cfg=cfg, report_type="composite")
    if sent_ok:
      m_state["last_daily_report_date"] = today_str
      m_state["last_daily_report_ts"] = time.time()
      save_monitor_state(m_state)
      return True
  except Exception:
    pass
  return False


def _telegram_send_main_menu(chat_id: str, token: str):
  """إرسال القائمة الرئيسية لبوت تلغرام بشكل سلس وواضح في رسالة واحدة."""
  if not token or not chat_id:
    return
  welcome_msg = (
      "⚖️ <b>المرصد القضائي — القائمة الرئيسية</b>\n\n"
      "اختر نوع الأخبار أو التصنيف الذي تريد الاطلاع عليه الآن:"
  )
  inline_main = [
      [{"text": "📰 الصحف المغربية", "callback_data": "p_press"}, {"text": "🌍 الصحافة الدولية (حسب الدولة ▾)", "callback_data": "menu_intl"}],
      [{"text": "🇲🇦 أخبار دولية عن المغرب", "callback_data": "t_ma"}, {"text": "🏛️ قضاء دولي", "callback_data": "t_intl_court"}],
      [{"text": "🟦 فيسبوك", "callback_data": "p_fb"}, {"text": "⬛ إكس", "callback_data": "p_x"}, {"text": "🟥 يوتيوب", "callback_data": "p_yt"}],
      [{"text": "🗞️ التقرير اليومي (جولة في الصحافة)", "callback_data": "action_daily_report"}],
      [{"text": "🌐 جميع الأخبار", "callback_data": "p_all"}, {"text": "⚡ تشغيل رصد فوري", "callback_data": "action_run_scan"}],
  ]
  try:
    requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": welcome_msg, "parse_mode": "HTML", "reply_markup": {"inline_keyboard": inline_main}},
        timeout=6,
    )
  except Exception:
    pass


def _telegram_send_international_submenu(chat_id: str, token: str):
  """القائمة الفرعية للصحافة الدولية في تلغرام بأسماء الدول وأعداد الأخبار المتوفرة."""
  if not token or not chat_id:
    return

  counts = {"الولايات المتحدة": 0, "فرنسا": 0, "إسبانيا": 0, "الجزائر": 0, "دولي": 0, "يتطرق للمغرب": 0, "total": 0}
  for d in _get_all_articles_for_bot():
    if d.get("platform") == "صحافة دولية":
      counts["total"] += 1
      c_tag, t_tag = detect_article_country_and_topic(
          d.get("title", ""), d.get("raw_snippet", ""), d.get("url", ""), d.get("source_name", ""), "صحافة دولية"
      )
      if c_tag in counts:
        counts[c_tag] += 1
      if t_tag == "يتطرق للمغرب" or d.get("category") == "يتطرق للمغرب" or _has_morocco_reference(f"{d.get('title', '')} {d.get('raw_snippet', '')}"):
        counts["يتطرق للمغرب"] += 1

  sub_msg = (
      "🌍 <b>الصحافة الدولية — اختر الدولة أو الموضوع:</b>\n\n"
      "انقر على أي دولة لعرض أحدث أخبارها القضائية والمتطرقة للمغرب مترجمة للعربية:"
  )

  inline_intl = [
      [
          {"text": f"🇺🇸 أمريكا ({counts['الولايات المتحدة']})", "callback_data": "c_us"},
          {"text": f"🇫🇷 فرنسا ({counts['فرنسا']})", "callback_data": "c_fr"}
      ],
      [
          {"text": f"🇪🇸 إسبانيا ({counts['إسبانيا']})", "callback_data": "c_es"},
          {"text": f"🇩🇿 الجزائر ({counts['الجزائر']})", "callback_data": "c_dz"}
      ],
      [
          {"text": f"🏛️ هيئات دولية ({counts['دولي']})", "callback_data": "c_gl"},
          {"text": f"🇲🇦 عن المغرب ({counts['يتطرق للمغرب']})", "callback_data": "t_ma"}
      ],
      [
          {"text": f"🌍 كل الدولية ({counts['total']})", "callback_data": "p_intl"},
          {"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"}
      ]
  ]

  try:
    requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": sub_msg, "parse_mode": "HTML", "reply_markup": {"inline_keyboard": inline_intl}},
        timeout=6,
    )
  except Exception:
    pass


def _format_bot_article_card_html(item: dict) -> tuple:
  """تنسيق الخبر في بوت التلغرام بنفس البطاقة التفصيلية الافتراضية للمنصة والبوت (المنصة، الدولة، المصدر، التاريخ، العنوان بالعربية، الملخص الكامل بالعربية، والتصنيف)."""
  platform_icons = {
      "الصحف": "📰",
      "صحافة دولية": "🌍",
      "فيسبوك": "🟦",
      "إكس": "⬛",
      "يوتيوب": "🟥",
      "أخرى": "🟪",
  }
  plat_tg = item.get("platform", "الصحف")
  icon = platform_icons.get(plat_tg, "📡")
  clean_u = clean_social_post_url(item.get("url", ""))

  country_tag, topic_tag = detect_article_country_and_topic(
      item.get("title", ""), item.get("raw_snippet", ""), clean_u, item.get("source_name", ""), plat_tg
  )
  country_flags = {
      "المغرب": "🇲🇦",
      "الولايات المتحدة": "🇺🇸",
      "فرنسا": "🇫🇷",
      "إسبانيا": "🇪🇸",
      "الجزائر": "🇩🇿",
      "دولي": "🏛️",
  }
  c_flag = country_flags.get(country_tag, "🌍")

  ar_title_tg, ar_summary_tg = _ensure_arabic_title_and_summary(item)
  monitored_dt = datetime.fromtimestamp(
      float(item.get("created_at") or item.get("pub_timestamp") or time.time()), tz=timezone.utc
  ).strftime("%Y-%m-%d %H:%M")
  pub_dt_str = clean_display_text(str(item.get("pub_date") or monitored_dt))

  cat_label = clean_display_text(str(item.get("category") or topic_tag or "شؤون قضائية"))
  if plat_tg != "صحافة دولية" and cat_label in ("يتطرق للمغرب", "يهم المغرب"):
    cat_label = "شؤون قضائية ومحاكم"

  card_lines = [
      "⚖️ <b>المرصد القضائي</b>",
      f"{icon} <b>المنصة:</b> {html.escape(plat_tg)} | {c_flag} <b>الدولة:</b> {html.escape(country_tag)}",
      f"🗞️ <b>المصدر:</b> {html.escape(str(item.get('source_name') or plat_tg))}",
      f"📅 <b>تاريخ النشر:</b> {html.escape(pub_dt_str)} | 📡 <b>الرصد:</b> {monitored_dt}",
      f"📌 <b>العنوان:</b> {html.escape(ar_title_tg)}",
      "",
      f"📝 <b>الملخص:</b> {html.escape(ar_summary_tg)}",
      "",
      f"🏷️ <b>التصنيف:</b> {html.escape(cat_label)}",
  ]
  return "\n".join(card_lines), clean_u


def _telegram_bot_send_filtered_response(filter_key: str, filter_type: str, chat_id: str, token: str):
  """عرض الأخبار المطابقة للزر المختار في البوت على شكل بطاقات إخبارية كاملة مع وضع أزرار التنقل في آخر بطاقة كي تظهر مباشرة أمام المستخدم دون الحاجة للتمرير (Scrolling)."""
  if not token or not chat_id:
    return

  titles_map = {
      "الولايات المتحدة": "🇺🇸 الصحافة الأمريكية",
      "فرنسا": "🇫🇷 الصحافة الفرنسية",
      "إسبانيا": "🇪🇸 الصحافة الإسبانية",
      "الجزائر": "🇩🇿 الصحافة الجزائرية",
      "دولي": "🏛️ الهيئات والمحاكم الدولية",
      "الصحف": "📰 الصحف المغربية الوطنية",
      "صحافة دولية": "🌍 كل الصحافة الدولية",
      "فيسبوك": "🟦 منشورات فيسبوك",
      "إكس": "⬛ منشورات منصة إكس",
      "يوتيوب": "🟥 فيديوهات يوتيوب",
      "يتطرق للمغرب": "🇲🇦 أخبار دولية تتطرق للمغرب",
      "قضاء دولي": "🏛️ قرارات القضاء الدولي",
      "all": "🌐 جميع المستجدات القضائية",
  }
  label = titles_map.get(filter_key, f"تصنيف: {filter_key}")

  all_articles = _get_all_articles_for_bot()
  rows = []
  for r in all_articles:
    r_plat = r.get("platform", "الصحف")
    r_country, r_topic = detect_article_country_and_topic(
        r.get("title", ""), r.get("raw_snippet", ""), r.get("url", ""), r.get("source_name", ""), r_plat
    )
    if filter_type == "country":
      if r_plat == "صحافة دولية" and r_country == filter_key:
        rows.append(r)
    elif filter_type == "topic":
      if filter_key == "يتطرق للمغرب":
        if r_plat == "صحافة دولية" and (
            r_topic == "يتطرق للمغرب"
            or r.get("category") == "يتطرق للمغرب"
            or _has_morocco_reference(f"{r.get('title', '')} {r.get('raw_snippet', '')} {r.get('summary', '')}")
        ):
          rows.append(r)
      elif filter_key == "قضاء دولي":
        if r_plat == "صحافة دولية" and (r_topic == "قضاء دولي" or "قضاء دولي" in str(r.get("category", ""))):
          rows.append(r)
    elif filter_type == "platform":
      if filter_key == "all" or r_plat == filter_key:
        rows.append(r)
    if len(rows) >= 4:
      break

  inline_nav = [
      [
          {"text": "📰 الصحف الوطنية", "callback_data": "p_press"},
          {"text": "🌍 دولية (حسب الدولة)", "callback_data": "menu_intl"},
      ],
      [
          {"text": "🇲🇦 دولية عن المغرب", "callback_data": "t_ma"},
          {"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"},
      ],
  ]

  if not rows:
    msg_empty = "\n".join([
        f"⚖️ <b>{html.escape(label)}</b>",
        "",
        "لا توجد أخبار مسجلة حالياً ضمن هذا التصنيف.",
        "💡 يمكنك النقر على <b>⚡ تشغيل رصد فوري</b> لجلب أحدث المستجدات.",
    ])
    try:
      requests.post(
          f"https://api.telegram.org/bot{token}/sendMessage",
          json={
              "chat_id": chat_id,
              "text": msg_empty,
              "parse_mode": "HTML",
              "reply_markup": {"inline_keyboard": [[{"text": "⚡ تشغيل رصد فوري", "callback_data": "action_run_scan"}, {"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"}]]},
          },
          timeout=6,
      )
    except Exception:
      pass
    return

  # إرسال كل خبر في بطاقة كاملة بنفس الشكل الافتراضي للبوت والمنصة حتى تظهر مباشرة في أسفل الشاشة أمام المستخدم
  total_r = len(rows)
  for idx, r in enumerate(rows, 1):
    card_html, clean_u = _format_bot_article_card_html(r)
    header_line = f"📂 <b>{html.escape(label)} ({idx}/{total_r})</b>\n━━━━━━━━━━━━━━━━━━\n"
    full_card_text = (header_line + card_html)[:3900]

    kb_rows = []
    if clean_u and clean_u.startswith("http"):
      kb_rows.append([{"text": "🔗 فتح المصدر الأصلي للخبر", "url": clean_u}])
    # في البطاقة الأخيرة نضيف أزرار التنقل السريع حتى تبقى في أسفل الشاشة أمام عين المستخدم مباشرة
    if idx == total_r:
      kb_rows.extend(inline_nav)

    try:
      requests.post(
          f"https://api.telegram.org/bot{token}/sendMessage",
          json={
              "chat_id": chat_id,
              "text": full_card_text,
              "parse_mode": "HTML",
              "disable_web_page_preview": True,
              "reply_markup": {"inline_keyboard": kb_rows},
          },
          timeout=8,
      )
    except Exception:
      pass


def _handle_single_telegram_update(upd: dict, token_curr: str, chat_curr: str):
  """معالجة تحديث واحد من تلغرام (ضغط زر inline أو رسالة/أمر نصي)."""
  cb = upd.get("callback_query")
  if cb:
    cb_id = cb.get("id")
    cb_data = str(cb.get("data") or "").strip()
    cb_chat_id = str(cb.get("message", {}).get("chat", {}).get("id") or "")
    allowed_ids = load_credentials().get("telegram_allowed_chat_ids") or chat_curr
    if not is_telegram_chat_authorized(cb_chat_id, allowed_ids):
      logger.warning("Rejected unauthorized Telegram callback from chat_id=%s", cb_chat_id)
      return
    try:
      requests.post(
          f"https://api.telegram.org/bot{token_curr}/answerCallbackQuery",
          json={"callback_query_id": cb_id},
          timeout=4,
      )
    except Exception:
      pass

    if cb_data == "menu_main":
      _telegram_send_main_menu(cb_chat_id, token_curr)
    elif cb_data == "menu_intl":
      _telegram_send_international_submenu(cb_chat_id, token_curr)
    elif cb_data in _TG_CALLBACK_MAP:
      f_type, f_key = _TG_CALLBACK_MAP[cb_data]
      _telegram_bot_send_filtered_response(f_key, f_type, cb_chat_id, token_curr)
    elif cb_data.startswith("country_"):
      _telegram_bot_send_filtered_response(cb_data.replace("country_", ""), "country", cb_chat_id, token_curr)
    elif cb_data.startswith("topic_"):
      _telegram_bot_send_filtered_response(cb_data.replace("topic_", ""), "topic", cb_chat_id, token_curr)
    elif cb_data.startswith("cat_"):
      _telegram_bot_send_filtered_response(cb_data.replace("cat_", ""), "platform", cb_chat_id, token_curr)
    elif cb_data == "action_daily_report":
      send_telegram_daily_press_review(cb_chat_id, token_curr, cfg=load_credentials(), report_type="composite")
    elif cb_data == "action_run_scan":
      try:
        requests.post(
            f"https://api.telegram.org/bot{token_curr}/sendMessage",
            json={"chat_id": cb_chat_id, "text": "⏳ <b>بدأت الآن عملية الرصد الشامل من تلغرام...</b> جاري فحص الصحف الوطنية والدولية وشبكات التواصل.", "parse_mode": "HTML"},
            timeout=5,
        )
      except Exception:
        pass
      from services.pipeline import run_headless_background_cycle
      added = run_headless_background_cycle()
      try:
        requests.post(
            f"https://api.telegram.org/bot{token_curr}/sendMessage",
            json={"chat_id": cb_chat_id, "text": f"✅ <b>اكتمل الرصد الشامل بنجاح!</b> تم توثيق وحفظ {added} مستجد جديد.", "parse_mode": "HTML", "reply_markup": {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"}]]}},
            timeout=5,
        )
      except Exception:
        pass
    return

  msg = upd.get("message") or upd.get("channel_post")
  if msg:
    text_in = str(msg.get("text") or "").strip().lower()
    m_chat_id = str(msg.get("chat", {}).get("id") or "")
    allowed_ids = load_credentials().get("telegram_allowed_chat_ids") or chat_curr
    if not is_telegram_chat_authorized(m_chat_id, allowed_ids):
      logger.warning("Rejected unauthorized Telegram message from chat_id=%s", m_chat_id)
      return
    if not text_in:
      return

    if text_in in ("/scan", "رصد", "تحديث", "رصد الان", "رصد الآن", "⚡ تشغيل رصد فوري", "تشغيل رصد فوري"):
      try:
        requests.post(
            f"https://api.telegram.org/bot{token_curr}/sendMessage",
            json={"chat_id": m_chat_id, "text": "⏳ <b>بدأت عملية الرصد الشامل مباشرة من تلغرام...</b>", "parse_mode": "HTML"},
            timeout=5,
        )
      except Exception:
        pass
      from services.pipeline import run_headless_background_cycle
      added = run_headless_background_cycle()
      try:
        requests.post(
            f"https://api.telegram.org/bot{token_curr}/sendMessage",
            json={"chat_id": m_chat_id, "text": f"✅ <b>اكتمل الرصد بنجاح!</b> تم جلب وتوثيق {added} خبر جديد.", "parse_mode": "HTML", "reply_markup": {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu_main"}]]}},
            timeout=5,
        )
      except Exception:
        pass
    elif text_in in ("/intl", "🌍 الصحافة الدولية", "الصحافة الدولية", "الدولية", "دولية"):
      _telegram_send_international_submenu(m_chat_id, token_curr)
    elif text_in in ("/usa", "/us", "أمريكا", "امريكا", "الولايات المتحدة", "🇺🇸 الولايات المتحدة"):
      _telegram_bot_send_filtered_response("الولايات المتحدة", "country", m_chat_id, token_curr)
    elif text_in in ("/france", "فرنسا", "🇫🇷 فرنسا"):
      _telegram_bot_send_filtered_response("فرنسا", "country", m_chat_id, token_curr)
    elif text_in in ("/spain", "إسبانيا", "اسبانيا", "🇪🇸 إسبانيا"):
      _telegram_bot_send_filtered_response("إسبانيا", "country", m_chat_id, token_curr)
    elif text_in in ("/algeria", "الجزائر", "🇩🇿 الجزائر"):
      _telegram_bot_send_filtered_response("الجزائر", "country", m_chat_id, token_curr)
    elif text_in in ("/global", "هيئات دولية", "🏛️ هيئات دولية"):
      _telegram_bot_send_filtered_response("دولي", "country", m_chat_id, token_curr)
    elif text_in in ("/morocco_intl", "يتطرق للمغرب", "🇲🇦 يتطرق للمغرب"):
      _telegram_bot_send_filtered_response("يتطرق للمغرب", "topic", m_chat_id, token_curr)
    elif text_in in ("كل الدولية", "🌍 كل الدولية"):
      _telegram_bot_send_filtered_response("صحافة دولية", "platform", m_chat_id, token_curr)
    elif text_in in ("/press", "الصحف", "صحف", "📰 الصحف", "📰 الصحف الوطنية", "الصحف الوطنية"):
      _telegram_bot_send_filtered_response("الصحف", "platform", m_chat_id, token_curr)
    elif text_in in ("/x", "إكس", "تويتر", "⬛ إكس"):
      _telegram_bot_send_filtered_response("إكس", "platform", m_chat_id, token_curr)
    elif text_in in ("/fb", "فيسبوك", "فايسبوك", "🟦 فيسبوك"):
      _telegram_bot_send_filtered_response("فيسبوك", "platform", m_chat_id, token_curr)
    elif text_in in ("/yt", "يوتيوب", "🟥 يوتيوب"):
      _telegram_bot_send_filtered_response("يوتيوب", "platform", m_chat_id, token_curr)
    elif text_in in ("/report", "التقرير اليومي", "جولة في الصحافة", "تقرير اليوم", "🗞️ التقرير اليومي"):
      send_telegram_daily_press_review(m_chat_id, token_curr, cfg=load_credentials(), report_type="composite")
    elif text_in in ("/all", "الكل", "جميع", "🌐 الكل"):
      _telegram_bot_send_filtered_response("all", "platform", m_chat_id, token_curr)
    elif text_in.startswith("/search ") or text_in.startswith("بحث "):
      q_tg = text_in.split(" ", 1)[1].strip() if " " in text_in else ""
      if q_tg:
        hits_tg = smart_search_articles(_get_all_articles_for_bot(), q_tg)[:5]
        if hits_tg:
          lines_s = [f"🔎 <b>نتائج البحث في المرصد عن:</b> {html.escape(q_tg)}"]
          for idx_s, r_s in enumerate(hits_tg, 1):
            ar_t_s, ar_s_s = _ensure_arabic_title_and_summary(r_s)
            t_s = html.escape(ar_t_s)
            u_s = html.escape(clean_social_post_url(r_s.get("url") or ""))
            src_s = html.escape(clean_display_text(r_s.get("source_name") or r_s.get("platform") or ""))
            lines_s.append(f"\n<b>{idx_s}.</b> <a href=\"{u_s}\">{t_s}</a>\n    📝 {html.escape(ar_s_s[:120])}...\n    🏷️ {src_s}")
          requests.post(
              f"https://api.telegram.org/bot{token_curr}/sendMessage",
              json={"chat_id": m_chat_id, "text": "\n".join(lines_s), "parse_mode": "HTML", "disable_web_page_preview": True},
              timeout=8,
          )
        else:
          requests.post(
              f"https://api.telegram.org/bot{token_curr}/sendMessage",
              json={"chat_id": m_chat_id, "text": f"🔎 لم يتم العثور على أخبار مطابقة لعبارة: <b>{html.escape(q_tg)}</b>", "parse_mode": "HTML"},
              timeout=6,
          )
    elif text_in in ("/start", "/help", "/menu", "مساعدة", "القائمة الرئيسية", "🔙 القائمة الرئيسية"):
      _telegram_send_main_menu(m_chat_id, token_curr)


def _setup_telegram_bot_commands_and_webhook(token: str):
  """حذف أي Webhook عالق لتفعيل getUpdates وتسجيل قائمة الأوامر الرسمية للبوت."""
  if not token:
    return
  try:
    requests.post(
        f"https://api.telegram.org/bot{token}/deleteWebhook",
        json={"drop_pending_updates": False},
        timeout=5,
    )
  except Exception:
    pass
  try:
    cmds = [
        {"command": "start", "description": "🏠 القائمة الرئيسية للبوت"},
        {"command": "intl", "description": "🌍 القائمة الفرعية للدول (أمريكا، فرنسا، إسبانيا، الجزائر)"},
        {"command": "usa", "description": "🇺🇸 الصحافة الأمريكية"},
        {"command": "france", "description": "🇫🇷 الصحافة الفرنسية"},
        {"command": "spain", "description": "🇪🇸 الصحافة الإسبانية"},
        {"command": "algeria", "description": "🇩🇿 الصحافة الجزائرية"},
        {"command": "press", "description": "📰 الصحف المغربية الوطنية"},
        {"command": "report", "description": "🗞️ التقرير اليومي (جولة في الصحافة)"},
        {"command": "scan", "description": "⚡ تشغيل رصد فوري الآن"},
        {"command": "all", "description": "🌐 جميع المستجدات"},
    ]
    requests.post(f"https://api.telegram.org/bot{token}/setMyCommands", json={"commands": cmds}, timeout=5)
  except Exception:
    pass


def _process_pending_telegram_updates_once():
  """معالجة أي نقرات أزرار أو أوامر منتظرة في تلغرام مرة واحدة (مفيد أثناء تشغيل CRON_MODE)."""
  try:
    cfg = load_credentials()
    token_curr = cfg.get("telegram_bot_token") or ""
    chat_curr = cfg.get("telegram_chat_id") or ""
    if not token_curr:
      return
    _setup_telegram_bot_commands_and_webhook(token_curr)
    r = requests.post(
        f"https://api.telegram.org/bot{token_curr}/getUpdates",
        json={"timeout": 0, "allowed_updates": ["message", "callback_query", "channel_post"]},
        timeout=8,
    )
    if r.status_code == 200:
      updates = r.json().get("result", [])
      max_id = 0
      for upd in updates:
        max_id = max(max_id, int(upd.get("update_id", 0)))
        _handle_single_telegram_update(upd, token_curr, chat_curr)
      if max_id > 0:
        requests.post(
            f"https://api.telegram.org/bot{token_curr}/getUpdates",
            json={"offset": max_id + 1, "timeout": 0},
            timeout=5,
        )
  except Exception:
    pass


def _telegram_bot_updates_listener():
  """خادم استماع غير مانع لبوت تلغرام يعالج نقرات الأزرار والأوامر فوراً."""
  offset = 0
  setup_done_for_token = ""
  time.sleep(2.0)
  while True:
    try:
      cfg = load_credentials()
      token_curr = cfg.get("telegram_bot_token") or ""
      chat_curr = cfg.get("telegram_chat_id") or ""
      if not token_curr:
        time.sleep(15)
        continue
      if token_curr != setup_done_for_token:
        _setup_telegram_bot_commands_and_webhook(token_curr)
        setup_done_for_token = token_curr
      resp = requests.post(
          f"https://api.telegram.org/bot{token_curr}/getUpdates",
          json={"offset": offset, "timeout": 20, "allowed_updates": ["message", "callback_query", "channel_post"]},
          timeout=25,
      )
      if resp.status_code == 200:
        data = resp.json()
        updates = data.get("result", [])
        for upd in updates:
          offset = max(offset, int(upd.get("update_id", 0)) + 1)
          _handle_single_telegram_update(upd, token_curr, chat_curr)
      elif resp.status_code == 409:
        # إذا كان هناك Webhook عالق نحذفه فوراً
        _setup_telegram_bot_commands_and_webhook(token_curr)
        time.sleep(2)
    except Exception:
      time.sleep(4)
    time.sleep(0.5)

