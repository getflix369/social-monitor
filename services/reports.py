"""Daily judicial report synthesis and export (HTML, PDF via WeasyPrint, Word .docx)."""

from __future__ import annotations

import html
import io
import re
import time
import zipfile
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from core.logging_config import get_logger
from core.security import sanitize_href_url
from core.text_utils import (
    clean_display_text,
    clean_social_post_url,
    detect_article_country_and_topic,
    _has_morocco_reference,
    _is_predominantly_arabic,
    normalize_press_platform_and_source,
)
from services.ai_analyzer import _call_gemini_rest_or_sdk, _ensure_arabic_title_and_summary

logger = get_logger("al_marsad.reports")

def _get_morocco_now() -> datetime:
  """إرجاع التوقيت المحلي الحالي بالمغرب (Africa/Casablanca أو UTC+1)."""
  try:
    if ZoneInfo is not None:
      return datetime.now(ZoneInfo("Africa/Casablanca"))
  except Exception:
    pass
  return datetime.now(timezone(timedelta(hours=1)))


def _select_daily_composite_articles(all_arts: list, max_hours: int = 24) -> list:
  """انتقاء أهم الأخبار الوطنية والدولية (القضاء والعدالة وما يتطرق للمغرب) خلال آخر 24 ساعة."""
  now_ts = time.time()
  recent = []
  for a in all_arts:
    if not isinstance(a, dict):
      continue
    if a.get("category") == "رصد حر بالويب":
      continue
    pub_t = float(a.get("pub_timestamp") or a.get("created_at") or 0)
    mon_t = float(a.get("created_at") or pub_t)
    if (now_ts - min(pub_t, mon_t)) <= max_hours * 3600 or (now_ts - mon_t) <= max_hours * 3600:
      recent.append(a)
  # في حال كان عدد أخبار آخر 24 ساعة قليلاً جداً، نأخذ أحدث 20 خبراً متاحاً في القاعدة
  pool = recent if len(recent) >= 3 else [a for a in all_arts if isinstance(a, dict) and a.get("category") != "رصد حر بالويب"][:25]
  pool.sort(key=lambda x: float(x.get("pub_timestamp") or x.get("created_at") or 0), reverse=True)
  return pool


def _generate_executive_synthesis_ar(national_items: list, intl_items: list, morocco_intl_items: list, cfg: dict, report_mode_label: str) -> str:
  """توليد خلاصة تركيبية مهنية باللغة العربية الفصحى عبر Gemini AI مع بديل تركيبي حتمي."""
  sample_lines = []
  for it in (national_items[:8] + morocco_intl_items[:6] + intl_items[:6]):
    t_ar, s_ar = _ensure_arabic_title_and_summary(it, fast_render=True)
    sample_lines.append(f"- [{it.get('platform', '')} | {it.get('source_name', '')}] {t_ar}: {s_ar[:180]}")

  api_key = (cfg.get("gemini_api_key") or "").strip() if isinstance(cfg, dict) else ""
  if api_key and sample_lines:
    prompt = (
        "أنت محرر صحفي وقضائي محترف في «المرصد القضائي».\n"
        f"صُغ خلاصة تركيبية مهنية وموجزة (فقرتان إلى ثلاث فقرات بالعربية الفصحى السليمة، بدون رموز ماركداون مثل * أو #) "
        f"بمثابة جولة في الصحافة لـ ({report_mode_label})، تجمع أبرز المستجدات القضائية الوطنية في المغرب "
        "وأهم ما تناولته الصحافة الدولية حول القضاء أو ما يتطرق للمغرب، مع إبراز القضايا والمحاكم والاتجاهات المشتركة:\n\n"
        + "\n".join(sample_lines[:18])
    )
    ai_txt = _call_gemini_rest_or_sdk(prompt, api_key)
    if ai_txt and _is_predominantly_arabic(ai_txt) and len(ai_txt) >= 60:
      cleaned_ai = re.sub(r"[*#`]+", "", ai_txt).strip()
      return cleaned_ai

  # بديل تركيبي حتمي ومنظم عند عدم توفر Gemini
  parts = []
  if national_items:
    top_nat_titles = "، و".join(_ensure_arabic_title_and_summary(x, fast_render=True)[0][:90] for x in national_items[:3])
    parts.append(
        f"على الصعيد الوطني، رصدت المنصة {len(national_items)} مستجداً قضائياً عبر الصحافة والمواقع المغربية، "
        f"تصدرتها مواضيع: {top_nat_titles}."
    )
  if morocco_intl_items:
    top_ma_intl = "، و".join(_ensure_arabic_title_and_summary(x, fast_render=True)[0][:90] for x in morocco_intl_items[:3])
    parts.append(
        f"وفي الصحافة الدولية المتطرقة للمغرب، تم توثيق {len(morocco_intl_items)} تغطية إعلامية بارزة، "
        f"من أبرزها: {top_ma_intl}."
    )
  elif intl_items:
    top_intl = "، و".join(_ensure_arabic_title_and_summary(x, fast_render=True)[0][:90] for x in intl_items[:3])
    parts.append(
        f"وعلى مستوى القضاء الدولي والصحافة الأجنبية، جرى رصد {len(intl_items)} مقالاً وتقريراً، "
        f"أبرزها: {top_intl}."
    )
  if not parts:
    return "تم إعداد هذا التقرير بناءً على المعطيات المتاحة حالياً في قاعدة بيانات المرصد القضائي."
  return " ".join(parts)


def build_daily_report_data(
    articles: list,
    cfg: dict,
    report_type: str = "composite",
    filter_summary: str = "",
) -> dict:
  """بناء البنية الكاملة للتقرير اليومي (تركيبي شامل أو مخصص حسب الفلاتر)."""
  ma_now = _get_morocco_now()
  date_str = ma_now.strftime("%Y-%m-%d")
  time_str = ma_now.strftime("%H:%M")

  if report_type == "composite":
    working = _select_daily_composite_articles(articles, max_hours=24)
    title = f"التقرير اليومي التركيبي — جولة في الصحافة ({date_str})"
    subtitle = "تقرير مركب لأهم المستجدات القضائية الوطنية والدولية وما يتطرق للمغرب (إصدار الساعة 21:00)"
  else:
    working = list(articles or [])
    title = f"تقرير رصد مخصص — المرصد القضائي ({date_str})"
    subtitle = filter_summary or "تقرير مخصص بناءً على معايير الفلترة المختارة في المنصة"

  national_items = []
  morocco_intl_items = []
  other_intl_items = []
  social_items = []

  for raw_a in working:
    a = dict(raw_a)
    normalize_press_platform_and_source(a)
    plat = a.get("platform", "الصحف")
    ar_t, ar_s = _ensure_arabic_title_and_summary(a, fast_render=True)
    a["_ar_title"] = ar_t
    a["_ar_summary"] = ar_s
    c_tag, t_tag = detect_article_country_and_topic(
        a.get("title", ""), a.get("raw_snippet", ""), a.get("url", ""), a.get("source_name", ""), plat
    )
    a["_country"] = c_tag
    a["_topic"] = t_tag

    if plat == "الصحف":
      national_items.append(a)
    elif plat == "صحافة دولية":
      if t_tag == "يتطرق للمغرب" or a.get("category") == "يتطرق للمغرب" or _has_morocco_reference(f"{ar_t} {ar_s}"):
        morocco_intl_items.append(a)
      else:
        other_intl_items.append(a)
    else:
      social_items.append(a)

  synthesis = _generate_executive_synthesis_ar(
      national_items, other_intl_items, morocco_intl_items, cfg, title
  )

  return {
      "title": title,
      "subtitle": subtitle,
      "report_type": report_type,
      "date_str": date_str,
      "time_str": time_str,
      "filter_summary": filter_summary,
      "synthesis": synthesis,
      "total_count": len(working),
      "national_items": national_items[:25],
      "morocco_intl_items": morocco_intl_items[:20],
      "other_intl_items": other_intl_items[:15],
      "social_items": social_items[:15],
  }


def generate_report_html(report_data: dict) -> str:
  """توليد نسخة HTML احترافية منسقة للطباعة وتصدير PDF بدعم كامل للغة العربية RTL."""
  def _render_sec(sec_title: str, items: list, accent_hex: str) -> str:
    if not items:
      return ""
    blocks = []
    for idx, it in enumerate(items, 1):
      t_safe = html.escape(it.get("_ar_title") or it.get("title") or "")
      s_safe = html.escape(it.get("_ar_summary") or it.get("summary") or "")
      src_safe = html.escape(clean_display_text(it.get("source_name") or it.get("platform") or ""))
      dt_safe = html.escape(clean_display_text(it.get("pub_date") or ""))
      cnt_safe = html.escape(clean_display_text(it.get("_country") or ""))
      u_safe = html.escape(sanitize_href_url(clean_social_post_url(it.get("url") or "#")), quote=True)
      blocks.append(f"""
      <div class="item-card" style="border-right:4px solid {accent_hex};">
        <div class="item-meta">
          <span class="badge">{idx}</span>
          <strong>{src_safe}</strong>
          <span>• {cnt_safe}</span>
          <span dir="ltr">• {dt_safe}</span>
        </div>
        <div class="item-title"><a href="{u_safe}">{t_safe}</a></div>
        <div class="item-summary">{s_safe}</div>
        <div class="item-url"><a href="{u_safe}">{u_safe}</a></div>
      </div>
      """)
    return f"""
    <section class="report-sec">
      <h2 class="sec-title" style="border-right:5px solid {accent_hex};">{html.escape(sec_title)} ({len(items)})</h2>
      {''.join(blocks)}
    </section>
    """

  sec_nat = _render_sec("أولاً: أبرز أخبار القضاء والعدالة في الصحافة الوطنية المغربية", report_data["national_items"], "#059669")
  sec_ma_intl = _render_sec("ثانياً: الصحافة الدولية — الأخبار المتطرقة للمغرب", report_data["morocco_intl_items"], "#b45309")
  sec_intl = _render_sec("ثالثاً: مستجدات القضاء الدولي والصحافة الأجنبية", report_data["other_intl_items"], "#0369a1")
  sec_soc = _render_sec("رابعاً: رصد المنصات الرقمية وشبكات التواصل", report_data["social_items"], "#6d28d9")

  filter_badge = (
      f'<div class="filter-strip"><strong>معايير التصفية المطبقة:</strong> {html.escape(report_data["filter_summary"])}</div>'
      if report_data.get("filter_summary")
      else ""
  )

  return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8" />
<title>{html.escape(report_data['title'])}</title>
<style>
  @page {{ size: A4; margin: 16mm 14mm; }}
  body {{
    font-family: 'DejaVu Sans', 'Cairo', 'Tahoma', Arial, sans-serif;
    direction: rtl;
    text-align: right;
    color: #0f172a;
    background: #ffffff;
    margin: 0;
    padding: 0;
    line-height: 1.65;
    font-size: 10.5pt;
  }}
  .cover-header {{
    background: #071920;
    color: #ffffff;
    padding: 18px 22px;
    border-radius: 10px;
    border-bottom: 4px solid #d4af37;
    margin-bottom: 14px;
  }}
  .cover-brand {{ font-size: 11pt; color: #f3e5ab; font-weight: 700; margin-bottom: 4px; }}
  .cover-title {{ font-size: 16pt; font-weight: 900; margin: 0 0 6px 0; color: #ffffff; }}
  .cover-sub {{ font-size: 9.5pt; color: #cbd5e1; margin: 0; }}
  .kpi-table {{ width: 100%; border-collapse: separate; border-spacing: 6px; margin-bottom: 14px; }}
  .kpi-cell {{
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    border-top: 3px solid #0b2229;
    border-radius: 8px;
    padding: 8px 6px;
    text-align: center;
    width: 25%;
  }}
  .kpi-num {{ font-size: 15pt; font-weight: 900; color: #071920; }}
  .kpi-lbl {{ font-size: 8.5pt; color: #475569; font-weight: 700; }}
  .filter-strip {{
    background: #fef9c3;
    border: 1px solid #eab308;
    border-radius: 8px;
    padding: 8px 12px;
    font-size: 9pt;
    margin-bottom: 12px;
  }}
  .synthesis-box {{
    background: #f0fdfa;
    border: 1px solid #99f6e4;
    border-right: 5px solid #0d9488;
    border-radius: 8px;
    padding: 12px 15px;
    margin-bottom: 16px;
  }}
  .synthesis-title {{ font-size: 11.5pt; font-weight: 900; color: #0f766e; margin: 0 0 6px 0; }}
  .sec-title {{
    font-size: 12pt;
    font-weight: 900;
    color: #071920;
    background: #f1f5f9;
    padding: 7px 12px;
    border-radius: 6px;
    margin: 14px 0 10px 0;
  }}
  .item-card {{
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    padding: 10px 12px;
    margin-bottom: 9px;
    page-break-inside: avoid;
  }}
  .item-meta {{ font-size: 8.5pt; color: #475569; margin-bottom: 4px; }}
  .badge {{
    display: inline-block;
    background: #071920;
    color: #f3e5ab;
    padding: 1px 7px;
    border-radius: 10px;
    font-weight: 700;
    margin-left: 6px;
  }}
  .item-title {{ font-size: 10.5pt; font-weight: 800; color: #0f172a; margin-bottom: 4px; }}
  .item-title a {{ color: #0f172a; text-decoration: none; }}
  .item-summary {{ font-size: 9.5pt; color: #334155; margin-bottom: 4px; }}
  .item-url {{ font-size: 7.5pt; color: #0284c7; word-break: break-all; direction: ltr; text-align: left; }}
  .item-url a {{ color: #0284c7; text-decoration: none; }}
  .footer {{
    margin-top: 18px;
    padding-top: 8px;
    border-top: 1px solid #cbd5e1;
    font-size: 8.5pt;
    color: #64748b;
    text-align: center;
  }}
</style>
</head>
<body>
  <div class="cover-header">
    <div class="cover-brand">⚖️ المرصد القضائي — التقرير الإعلامي والقضائي</div>
    <h1 class="cover-title">{html.escape(report_data['title'])}</h1>
    <p class="cover-sub">{html.escape(report_data['subtitle'])} • تاريخ الإصدار: {html.escape(report_data['date_str'])} على الساعة {html.escape(report_data['time_str'])}</p>
  </div>

  <table class="kpi-table">
    <tr>
      <td class="kpi-cell"><div class="kpi-num">{report_data['total_count']}</div><div class="kpi-lbl">إجمالي الأخبار المشمولة</div></td>
      <td class="kpi-cell"><div class="kpi-num">{len(report_data['national_items'])}</div><div class="kpi-lbl">الصحافة الوطنية المغربية</div></td>
      <td class="kpi-cell"><div class="kpi-num">{len(report_data['morocco_intl_items'])}</div><div class="kpi-lbl">دولية تتطرق للمغرب</div></td>
      <td class="kpi-cell"><div class="kpi-num">{len(report_data['other_intl_items']) + len(report_data['social_items'])}</div><div class="kpi-lbl">قضاء دولي ومنصات رقمية</div></td>
    </tr>
  </table>

  {filter_badge}

  <div class="synthesis-box">
    <div class="synthesis-title">📌 الخلاصة التركيبية (جولة في الصحافة)</div>
    <div>{html.escape(report_data['synthesis']).replace(chr(10), '<br/>')}</div>
  </div>

  {sec_nat}
  {sec_ma_intl}
  {sec_intl}
  {sec_soc}

  <div class="footer">صدر آلياً عن منصة المرصد القضائي • {html.escape(report_data['date_str'])} {html.escape(report_data['time_str'])}</div>
</body>
</html>"""


def generate_report_pdf_bytes(report_data: dict) -> tuple:
  """توليد ملف PDF احترافي بدعم كامل للعربية عبر WeasyPrint، مع بديل HTML جاهز للطباعة إن لم تكن WeasyPrint مثبتة."""
  report_html = generate_report_html(report_data)
  try:
    import weasyprint
    pdf_bytes = weasyprint.HTML(string=report_html).write_pdf()
    if pdf_bytes and pdf_bytes[:4] == b"%PDF":
      return pdf_bytes, "application/pdf", f"marsad_report_{report_data['date_str']}.pdf"
  except Exception:
    pass
  return report_html.encode("utf-8"), "text/html", f"marsad_report_{report_data['date_str']}_printable.html"


def _xml_escape_docx(text: str) -> str:
  return (
      str(text or "")
      .replace("&", "&amp;")
      .replace("<", "&lt;")
      .replace(">", "&gt;")
      .replace('"', "&quot;")
      .replace("'", "&apos;")
  )


def generate_report_docx_bytes(report_data: dict) -> bytes:
  """توليد ملف Word (.docx) احترافي باتجاه RTL كامل عبر python-docx، مع محرك OOXML مدمج كبديل مضمون بدون مكتبات خارجية."""
  try:
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = docx.Document()

    def _set_rtl_para(p_obj):
      p_obj.alignment = WD_ALIGN_PARAGRAPH.RIGHT
      pPr = p_obj._p.get_or_add_pPr()
      bidi = OxmlElement("w:bidi")
      pPr.append(bidi)

    def _add_ar_para(text: str, bold: bool = False, size_pt: int = 11, color_rgb=(15, 23, 42), space_after: int = 4):
      p_o = doc.add_paragraph()
      _set_rtl_para(p_o)
      p_o.paragraph_format.space_after = Pt(space_after)
      run = p_o.add_run(text)
      run.bold = bold
      run.font.name = "Arial"
      run.font.size = Pt(size_pt)
      run.font.color.rgb = RGBColor(*color_rgb)
      rPr = run._r.get_or_add_rPr()
      rtl_el = OxmlElement("w:rtl")
      rPr.append(rtl_el)
      return p_o

    _add_ar_para("⚖️ المرصد القضائي — التقرير الإعلامي والقضائي", bold=True, size_pt=12, color_rgb=(180, 130, 20), space_after=2)
    _add_ar_para(report_data["title"], bold=True, size_pt=16, color_rgb=(7, 25, 32), space_after=4)
    _add_ar_para(
        f"{report_data['subtitle']} | التاريخ: {report_data['date_str']} — الساعة: {report_data['time_str']}",
        bold=False, size_pt=10, color_rgb=(71, 85, 105), space_after=8
    )

    if report_data.get("filter_summary"):
      _add_ar_para(f"معايير التصفية: {report_data['filter_summary']}", bold=True, size_pt=10, color_rgb=(146, 64, 14), space_after=6)

    # جدول المؤشرات الموجز
    tbl = doc.add_table(rows=2, cols=4)
    tbl.style = "Table Grid"
    headers_k = ["إجمالي الأخبار", "الصحافة الوطنية", "دولية عن المغرب", "قضاء دولي ومنصات"]
    vals_k = [
        str(report_data["total_count"]),
        str(len(report_data["national_items"])),
        str(len(report_data["morocco_intl_items"])),
        str(len(report_data["other_intl_items"]) + len(report_data["social_items"])),
    ]
    for ci in range(4):
      c0 = tbl.rows[0].cells[ci].paragraphs[0]
      _set_rtl_para(c0)
      r0 = c0.add_run(headers_k[ci])
      r0.bold = True
      r0.font.size = Pt(10)
      c1 = tbl.rows[1].cells[ci].paragraphs[0]
      _set_rtl_para(c1)
      r1 = c1.add_run(vals_k[ci])
      r1.bold = True
      r1.font.size = Pt(12)

    _add_ar_para("📌 الخلاصة التركيبية (جولة في الصحافة)", bold=True, size_pt=13, color_rgb=(13, 148, 136), space_after=4)
    _add_ar_para(report_data["synthesis"], bold=False, size_pt=11, color_rgb=(30, 41, 59), space_after=10)

    sections = [
        ("أولاً: أبرز أخبار القضاء والعدالة في الصحافة الوطنية المغربية", report_data["national_items"]),
        ("ثانياً: الصحافة الدولية — الأخبار المتطرقة للمغرب", report_data["morocco_intl_items"]),
        ("ثالثاً: مستجدات القضاء الدولي والصحافة الأجنبية", report_data["other_intl_items"]),
        ("رابعاً: رصد المنصات الرقمية وشبكات التواصل", report_data["social_items"]),
    ]
    for sec_title, items_s in sections:
      if not items_s:
        continue
      _add_ar_para(f"{sec_title} ({len(items_s)})", bold=True, size_pt=13, color_rgb=(7, 25, 32), space_after=5)
      for idx, it in enumerate(items_s, 1):
        t_ar = it.get("_ar_title") or it.get("title") or ""
        s_ar = it.get("_ar_summary") or it.get("summary") or ""
        src_n = clean_display_text(it.get("source_name") or it.get("platform") or "")
        pub_d = clean_display_text(it.get("pub_date") or "")
        u_clean = clean_social_post_url(it.get("url") or "")
        _add_ar_para(f"{idx}. {t_ar}", bold=True, size_pt=11, color_rgb=(15, 23, 42), space_after=2)
        _add_ar_para(f"المصدر: {src_n} | التاريخ: {pub_d}", bold=False, size_pt=9, color_rgb=(100, 116, 139), space_after=2)
        _add_ar_para(f"الملخص: {s_ar}", bold=False, size_pt=10, color_rgb=(51, 65, 85), space_after=2)
        if u_clean:
          _add_ar_para(f"الرابط: {u_clean}", bold=False, size_pt=8, color_rgb=(2, 132, 199), space_after=6)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
  except Exception:
    # بديل OOXML نقي ببايثون القياسية لضمان عمل التصدير إلى Word حتى بدون python-docx
    paras_xml = []
    def _mk_p(txt, bold=False, sz=22):
      b_tag = "<w:b/>" if bold else ""
      return (
          f'<w:p><w:pPr><w:bidi/><w:jc w:val="right"/></w:pPr>'
          f'<w:r><w:rPr><w:rtl/>{b_tag}<w:sz w:val="{sz}"/></w:rPr>'
          f'<w:t xml:space="preserve">{_xml_escape_docx(txt)}</w:t></w:r></w:p>'
      )
    paras_xml.append(_mk_p(report_data["title"], bold=True, sz=32))
    paras_xml.append(_mk_p(f"{report_data['subtitle']} ({report_data['date_str']} {report_data['time_str']})", sz=20))
    paras_xml.append(_mk_p("الخلاصة التركيبية:", bold=True, sz=26))
    paras_xml.append(_mk_p(report_data["synthesis"], sz=22))
    for sec_lbl, lst in [
        ("الصحافة الوطنية المغربية", report_data["national_items"]),
        ("الصحافة الدولية المتطرقة للمغرب", report_data["morocco_intl_items"]),
        ("القضاء الدولي والصحافة الأجنبية", report_data["other_intl_items"]),
        ("المنصات الرقمية", report_data["social_items"]),
    ]:
      if not lst:
        continue
      paras_xml.append(_mk_p(f"{sec_lbl} ({len(lst)})", bold=True, sz=26))
      for i, it in enumerate(lst, 1):
        paras_xml.append(_mk_p(f"{i}. {it.get('_ar_title') or it.get('title', '')}", bold=True, sz=22))
        paras_xml.append(_mk_p(f"الملخص: {it.get('_ar_summary') or it.get('summary', '')}", sz=20))
        paras_xml.append(_mk_p(f"المصدر: {it.get('source_name', '')} | {it.get('url', '')}", sz=18))

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(paras_xml)}<w:sectPr/></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
      zf.writestr("[Content_Types].xml", content_types)
      zf.writestr("_rels/.rels", rels_xml)
      zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Selected Articles Word Export (Exact Dashboard Export Template Layout)
# ---------------------------------------------------------------------------
def _format_export_datetime(item: dict) -> str:
  """Format article date as YYYY-MM-DD HH:MM:SS in Morocco time (Africa/Casablanca)."""
  pub_ts = item.get("pub_timestamp") or item.get("created_at")
  try:
    ts_val = float(pub_ts)
    if ts_val > 0:
      tz_ma = ZoneInfo("Africa/Casablanca") if ZoneInfo is not None else timezone(timedelta(hours=1))
      return datetime.fromtimestamp(ts_val, tz=tz_ma).strftime("%Y-%m-%d %H:%M:%S")
  except Exception:
    pass
  raw_d = clean_display_text(item.get("pub_date") or "")
  if raw_d:
    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", raw_d):
      return f"{raw_d}:00"
    return raw_d
  return _get_morocco_now().strftime("%Y-%m-%d %H:%M:%S")


def _extract_export_domain(item: dict) -> str:
  """Extract clean site domain (e.g. www.hespress.com, madar21.com) matching the template."""
  import urllib.parse

  raw_u = clean_social_post_url(str(item.get("url") or "").strip())
  if raw_u:
    try:
      netloc = (urllib.parse.urlparse(raw_u).netloc or "").strip()
      if netloc:
        return netloc
    except Exception:
      pass
  return clean_display_text(item.get("source_name") or item.get("platform") or "المصدر")


def _download_image_for_docx(image_url: str) -> bytes | None:
  """SSRF-safe image download + Pillow normalization to PNG/JPEG for python-docx."""
  if not image_url or not str(image_url).strip().startswith(("http://", "https://")):
    return None
  try:
    import requests
    from config.constants import DEFAULT_HEADERS
    from core.security import validate_public_url

    ok_u, _ = validate_public_url(image_url, resolve_dns=True)
    if not ok_u:
      return None
    resp = requests.get(
        image_url,
        headers={**DEFAULT_HEADERS, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"},
        timeout=7,
        stream=True,
    )
    if resp.status_code != 200:
      return None
    raw_bytes = resp.content[:6 * 1024 * 1024]
    if not raw_bytes or len(raw_bytes) < 256:
      return None
    # Convert WebP / AVIF / unsupported formats cleanly to PNG/JPEG via Pillow
    try:
      from PIL import Image

      with Image.open(io.BytesIO(raw_bytes)) as im:
        fmt = (im.format or "").upper()
        if fmt in ("JPEG", "PNG"):
          return raw_bytes
        if im.mode in ("RGBA", "LA", "P"):
          out_buf = io.BytesIO()
          im.convert("RGBA").save(out_buf, format="PNG")
          return out_buf.getvalue()
        out_buf = io.BytesIO()
        im.convert("RGB").save(out_buf, format="JPEG", quality=88)
        return out_buf.getvalue()
    except Exception:
      # If Pillow is unavailable, allow raw JPEG/PNG signatures directly
      if raw_bytes[:3] == b"\xff\xd8\xff" or raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return raw_bytes
      return None
  except Exception:
    return None


def _fetch_full_article_body_for_export(item: dict) -> str:
  """Return full article body text (fetching from URL when stored snippet is short)."""
  existing_raw = clean_display_text(item.get("raw_snippet") or "")
  existing_sum = clean_display_text(item.get("summary") or "")
  best_local = existing_raw if len(existing_raw) >= len(existing_sum) else existing_sum

  # If we already have rich text or it's a YouTube/social item, use it directly
  plat = str(item.get("platform") or "")
  url_clean = clean_social_post_url(str(item.get("url") or "").strip())
  if len(best_local) >= 480 or plat == "يوتيوب" or not url_clean.startswith(("http://", "https://")):
    return best_local

  try:
    import requests
    from bs4 import BeautifulSoup
    from config.constants import DEFAULT_HEADERS
    from core.security import validate_public_url

    ok_u, _ = validate_public_url(url_clean, resolve_dns=True)
    if not ok_u:
      return best_local
    resp = requests.get(url_clean, headers=DEFAULT_HEADERS, timeout=6)
    if resp.status_code != 200 or not resp.text:
      return best_local
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside", "form", "iframe"]):
      tag.decompose()
    container = (
        soup.find("article")
        or soup.find(attrs={"class": re.compile(r"(article|entry|post|content|story|body)", re.I)})
        or soup.body
    )
    if not container:
      return best_local
    paras = []
    seen_p = set()
    for p_el in container.find_all("p"):
      txt = re.sub(r"\s+", " ", p_el.get_text(" ", strip=True)).strip()
      if len(txt) < 25 or txt in seen_p:
        continue
      seen_p.add(txt)
      paras.append(txt)
    extracted = "\n".join(paras[:35]).strip()
    if len(extracted) > len(best_local):
      return extracted
  except Exception:
    pass
  return best_local


def _prepare_single_export_item(item: dict, fetch_full_text: bool = True) -> dict:
  """Fetch image bytes + full body text for one selected article."""
  raw_img = sanitize_href_url(str(item.get("image_url") or "").strip(), default="")
  img_bytes = _download_image_for_docx(raw_img) if raw_img else None
  body_txt = (
      _fetch_full_article_body_for_export(item)
      if fetch_full_text
      else (clean_display_text(item.get("raw_snippet") or "") or clean_display_text(item.get("summary") or ""))
  )
  ar_title, ar_summary = _ensure_arabic_title_and_summary(item, fast_render=True)
  title_txt = clean_display_text(item.get("title") or ar_title or "")
  if not body_txt:
    body_txt = ar_summary or ""
  return {
      "date_str": _format_export_datetime(item),
      "domain": _extract_export_domain(item),
      "title": title_txt,
      "img_bytes": img_bytes,
      "body": body_txt,
  }


def generate_selected_articles_docx_bytes(
    articles: list,
    fetch_full_text: bool = True,
) -> bytes:
  """توليد ملف Word (.docx) للأخبار المحددة مطابقاً تماماً لتخطيط وتنسيق النموذج الرسمي المرفق."""
  import concurrent.futures
  from docx import Document
  from docx.oxml import OxmlElement
  from docx.enum.text import WD_BREAK
  from docx.shared import Inches, Pt, RGBColor

  items_list = [a for a in (articles or []) if isinstance(a, dict)]
  prepared: list[dict] = []
  if items_list:
    max_w = min(6, len(items_list))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
      futs = [pool.submit(_prepare_single_export_item, it, fetch_full_text) for it in items_list]
      for fut in futs:
        try:
          prepared.append(fut.result())
        except Exception as exc:
          logger.warning("Export item preparation error: %s", exc)

  doc = Document()

  # Exact page geometry from dashboard_export template (Letter 8.5x11, 1.25in L/R, 1.0in T/B)
  for sec in doc.sections:
    sec.page_width = Inches(8.5)
    sec.page_height = Inches(11.0)
    sec.left_margin = Inches(1.25)
    sec.right_margin = Inches(1.25)
    sec.top_margin = Inches(1.0)
    sec.bottom_margin = Inches(1.0)

  # Exact Normal style: Calibri 14pt
  normal_style = doc.styles["Normal"]
  normal_style.font.name = "Calibri"
  normal_style.font.size = Pt(14)

  def _set_bidi(paragraph) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    bidi = OxmlElement("w:bidi")
    pPr.append(bidi)

  title_color = RGBColor(0x00, 0x67, 0x66)  # Exact #006766 teal from template
  separator_line = "-" * 50  # Exact 50 hyphens from template

  for idx, entry in enumerate(prepared):
    # 1. التاريخ: YYYY-MM-DD HH:MM:SS
    p_date = doc.add_paragraph()
    _set_bidi(p_date)
    r_dlbl = p_date.add_run("التاريخ: ")
    r_dlbl.bold = True
    p_date.add_run(entry["date_str"])

    # 2. الموقع: domain
    p_site = doc.add_paragraph()
    _set_bidi(p_site)
    r_slbl = p_site.add_run("الموقع: ")
    r_slbl.bold = True
    p_site.add_run(entry["domain"])

    # 3. العنوان: title (Bold + #006766)
    p_title = doc.add_paragraph()
    _set_bidi(p_title)
    r_t = p_title.add_run(f"العنوان: {entry['title']}")
    r_t.bold = True
    r_t.font.color.rgb = title_color

    # 4. الصورة:
    p_img_lbl = doc.add_paragraph()
    _set_bidi(p_img_lbl)
    r_ilbl = p_img_lbl.add_run("الصورة: ")
    r_ilbl.bold = True

    # 5. Embedded image (5.00 in width) or [فشل تحميل الصورة]
    if entry.get("img_bytes"):
      p_img = doc.add_paragraph()
      _set_bidi(p_img)
      try:
        p_img.add_run().add_picture(io.BytesIO(entry["img_bytes"]), width=Inches(5.0))
      except Exception:
        p_img.add_run("[فشل تحميل الصورة]")
    else:
      p_img_fail = doc.add_paragraph()
      _set_bidi(p_img_fail)
      p_img_fail.add_run("[فشل تحميل الصورة]")

    # 6. الموضوع:
    p_subj_lbl = doc.add_paragraph()
    _set_bidi(p_subj_lbl)
    r_mlbl = p_subj_lbl.add_run("الموضوع: ")
    r_mlbl.bold = True

    # 7. Body text (lines separated by line breaks inside paragraph, matching template)
    p_body = doc.add_paragraph()
    _set_bidi(p_body)
    body_lines = [ln.strip() for ln in str(entry.get("body") or "").splitlines() if ln.strip()]
    for l_idx, ln in enumerate(body_lines):
      if l_idx > 0:
        p_body.add_run().add_break()
      p_body.add_run(ln)

    # 8. Separator (50 hyphens)
    p_sep = doc.add_paragraph()
    _set_bidi(p_sep)
    p_sep.add_run(separator_line)

    # 9. Page break between articles (not after last)
    if idx < len(prepared) - 1:
      p_pb = doc.add_paragraph()
      _set_bidi(p_pb)
      p_pb.add_run().add_break(WD_BREAK.PAGE)

  buf = io.BytesIO()
  doc.save(buf)
  return buf.getvalue()
