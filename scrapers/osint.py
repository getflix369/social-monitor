"""OSINT intelligence scrapers: Telegram public channels (t.me/s), GDELT live events,
OpenSanctions / US OFAC SDN index, and SSRF-hardened domain reconnaissance.
"""

from __future__ import annotations

import concurrent.futures
import csv
import io
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.parse

import requests

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

from config.constants import (
    DEFAULT_HEADERS,
    DEFAULT_OSIRIS_TELEGRAM_CHANNELS,
    OPENSANCTIONS_CACHE_FILE,
    OPENSANCTIONS_SDN_URLS,
    SEARCH_PERIOD_MAP,
)
from config.settings import load_credentials
from core.logging_config import get_logger
from core.runtime import get_shared_runtime, is_stop_requested
from core.security import normalize_hostname, validate_public_hostname
from core.text_utils import (
    _has_morocco_reference,
    clean_display_text,
    detect_article_country_and_topic,
    geoparse_article_location,
    get_period_config,
    is_strictly_judicial_and_clean,
    extract_date_from_url_or_text,
    parse_any_date,
)
from scrapers.http_client import _direct_http_get

logger = get_logger("al_marsad.osint")

def _get_configured_osiris_tg_channels(cfg=None) -> list[str]:
  if cfg is None:
    try:
      cfg = load_credentials()
    except Exception:
      cfg = {}
  raw = str(cfg.get("osiris_telegram_channels") or "").strip()
  if not raw:
    return list(DEFAULT_OSIRIS_TELEGRAM_CHANNELS)
  chans = []
  for part in re.split(r"[,;\n\s]+", raw):
    clean = part.strip().lstrip("@").replace("https://t.me/s/", "").replace("https://t.me/", "").strip("/")
    if clean and re.match(r"^[A-Za-z0-9_]{3,64}$", clean):
      chans.append(clean)
  return chans or list(DEFAULT_OSIRIS_TELEGRAM_CHANNELS)


def _fetch_single_telegram_channel_osint(channel_handle: str, max_age_sec: int, keywords: str = "") -> list[dict]:
  """سحب منشورات قناة تلغرام عامة عبر معاينة الويب t.me/s/<channel> بدون Bot Token أو MTProto."""
  url = f"https://t.me/s/{channel_handle}"
  items = []
  try:
    resp = _direct_http_get(url, timeout=12)
    if not resp or getattr(resp, "status_code", 0) != 200:
      return []
    html_txt = resp.text or ""
    if "tgme_widget_message" not in html_txt:
      return []
    soup = BeautifulSoup(html_txt, "html.parser")
    msg_wraps = soup.select(".tgme_widget_message_wrap")
    now_ts = time.time()
    kw_tokens = [k.strip().lower() for k in re.split(r"[,،\s]+", keywords or "") if len(k.strip()) >= 2]

    for wrap in msg_wraps[-25:]:
      msg_el = wrap.select_one(".tgme_widget_message")
      if not msg_el:
        continue
      data_post = (msg_el.get("data-post") or "").strip()
      post_url = f"https://t.me/{data_post}" if data_post else url

      text_el = wrap.select_one(".tgme_widget_message_text")
      raw_text = clean_display_text(text_el.get_text(" ", strip=True) if text_el else "")
      if not raw_text or len(raw_text) < 25:
        continue

      # استخراج التاريخ من time[datetime]
      time_el = wrap.select_one("time[datetime]")
      dt_iso = (time_el.get("datetime") or "").strip() if time_el else ""
      pub_str, pub_ts = extract_date_from_url_or_text(post_url, dt_iso, dt_iso, fallback_offset_sec=1800)
      if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
        continue

      # استخراج صورة المنشور إن وجدت
      img_url = ""
      photo_el = wrap.select_one(".tgme_widget_message_photo_wrap")
      if photo_el and photo_el.get("style"):
        m_bg = re.search(r"url\([\x27\x22]?(https?://[^\x27\x22)]+)[\x27\x22]?\)", photo_el.get("style", ""))
        if m_bg:
          img_url = m_bg.group(1)

      if kw_tokens and not any(kt in raw_text.lower() for kt in kw_tokens):
        continue

      is_intl_ch = channel_handle.lower() in ("aljazeera", "france24_ar", "skynewsarabia", "rtarabic", "bbcnewsarabic")
      if not is_strictly_judicial_and_clean(
          raw_text[:140], raw_text, post_url, keywords, is_target=False, is_international=is_intl_ch
      ):
        continue

      first_line = raw_text.split("\n")[0].strip()
      title_cand = first_line[:140] if len(first_line) > 15 else raw_text[:140]
      geo_reg, geo_cit, geo_cnt = geoparse_article_location(
          title_cand, raw_text, post_url, f"Telegram @{channel_handle}", "تلغرام OSINT"
      )
      items.append({
          "title": title_cand,
          "url": post_url,
          "source_name": f"Telegram @{channel_handle}",
          "platform": "تلغرام OSINT",
          "pub_date": pub_str,
          "pub_timestamp": pub_ts,
          "raw_snippet": raw_text[:900],
          "image_url": img_url,
          "geo_region": geo_reg,
          "geo_city": geo_cit,
          "geo_country": geo_cnt,
      })
  except Exception:
    pass
  return items


def scrape_telegram_osint_channels(keywords="", period="آخر 7 أيام", progress_cb=None, channels=None) -> list[dict]:
  """رصد قنوات تلغرام المفتوحة بالتوازي (بدون مفاتيح API) على غرار طبقة OSIRIS Telegram OSINT."""
  ch_list = channels or _get_configured_osiris_tg_channels()
  max_age_sec = int((SEARCH_PERIOD_MAP.get(period) or {}).get("sec", 7 * 86400))
  collected = []
  if progress_cb:
    progress_cb(0.1, f"جاري رصد {len(ch_list)} قناة تلغرام مفتوحة (t.me/s)...")
  with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(ch_list)))) as ex:
    futs = {ex.submit(_fetch_single_telegram_channel_osint, ch, max_age_sec, keywords): ch for ch in ch_list}
    done_cnt = 0
    for fut in concurrent.futures.as_completed(futs):
      if is_stop_requested():
        break
      done_cnt += 1
      try:
        res = fut.result()
        if res:
          collected.extend(res)
      except Exception:
        pass
      if progress_cb:
        progress_cb(0.1 + 0.85 * (done_cnt / max(1, len(ch_list))), f"تم فحص قناة @{futs[fut]} ({done_cnt}/{len(ch_list)})")
  return collected


def scrape_gdelt_live_events(keywords="", period="آخر 7 أيام", progress_cb=None) -> list[dict]:
  """رصد الأحداث والأخبار العالمية الفورية عبر واجهة GDELT Project 2.0 المجانية (بدون مفتاح API)."""
  if progress_cb:
    progress_cb(0.15, "جاري استعلام بوابة GDELT للأحداث العالمية الفورية...")
  max_age_sec = int((SEARCH_PERIOD_MAP.get(period) or {}).get("sec", 7 * 86400))
  timespan = "24h" if max_age_sec <= 86400 else ("3d" if max_age_sec <= 3 * 86400 else "7d")
  queries = [
      '(Morocco OR Maroc) (justice OR court OR tribunal OR judiciary OR law OR extradition)',
      '("International Court of Justice" OR "Cour internationale de justice" OR "Cour pénale internationale")',
  ]
  if keywords and keywords.strip():
    queries.insert(0, f'({keywords.strip()}) (Morocco OR justice OR court OR law)')

  collected = []
  seen_u = set()
  now_ts = time.time()
  for idx, q in enumerate(queries):
    if is_stop_requested():
      break
    try:
      api_u = (
          "https://api.gdeltproject.org/api/v2/doc/doc?"
          + urllib.parse.urlencode({
              "query": q,
              "mode": "ArtList",
              "format": "json",
              "sort": "DateDesc",
              "maxrecords": "25",
              "timespan": timespan,
          })
      )
      resp = _direct_http_get(api_u, timeout=12)
      if not resp or getattr(resp, "status_code", 0) != 200:
        continue
      data = resp.json()
      for art in data.get("articles") or []:
        u = str(art.get("url") or "").strip()
        t = clean_display_text(art.get("title") or "")
        if not u or not t or u in seen_u:
          continue
        seen_u.add(u)
        domain = clean_display_text(art.get("domain") or "GDELT")
        seen_dt = str(art.get("seendate") or "")
        pub_str, pub_ts = extract_date_from_url_or_text(u, seen_dt, seen_dt, fallback_offset_sec=1800)
        if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
          continue
        if not is_strictly_judicial_and_clean(t, t, u, keywords, is_target=False, is_international=True):
          continue
        geo_reg, geo_cit, geo_cnt = geoparse_article_location(t, str(art.get("sourcecountry") or ""), u, domain, "صحافة دولية")
        collected.append({
            "title": t,
            "url": u,
            "source_name": f"GDELT • {domain}",
            "platform": "صحافة دولية",
            "pub_date": pub_str,
            "pub_timestamp": pub_ts,
            "raw_snippet": f"{t} ({art.get('sourcecountry', '')})",
            "image_url": str(art.get("socialimage") or "").strip(),
            "geo_region": geo_reg,
            "geo_city": geo_cit,
            "geo_country": geo_cnt,
        })
    except Exception:
      pass
    if progress_cb:
      progress_cb(0.2 + 0.7 * ((idx + 1) / len(queries)), f"تم مسح تغذية GDELT ({idx + 1}/{len(queries)})")
  return collected


OPENSANCTIONS_CACHE_FILE = os.path.join(tempfile.gettempdir(), "osiris_opensanctions_sdn.csv")
OPENSANCTIONS_SDN_URLS = [
    "https://data.opensanctions.org/datasets/latest/us_ofac_sdn/targets.simple.csv",
    "https://www.treasury.gov/ofac/downloads/sdn.csv",
]


def load_opensanctions_sdn_index(force_refresh: bool = False) -> tuple[list[dict], str]:
  """تحميل وتخزين قائمة العقوبات الدولية (OpenSanctions / US OFAC SDN) مجاناً لمدة 24 ساعة."""
  rt = get_shared_runtime()
  cached = rt.get("_opensanctions_rows")
  cached_ts = float(rt.get("_opensanctions_ts", 0))
  if not force_refresh and isinstance(cached, list) and cached and (time.time() - cached_ts) < 86400:
    return cached, str(rt.get("_opensanctions_src", "OpenSanctions OFAC SDN"))

  csv_text = ""
  src_label = "OpenSanctions OFAC SDN (ذاكرة مؤقتة)"
  if (
      not force_refresh
      and os.path.exists(OPENSANCTIONS_CACHE_FILE)
      and (time.time() - os.path.getmtime(OPENSANCTIONS_CACHE_FILE)) < 86400
  ):
    try:
      with open(OPENSANCTIONS_CACHE_FILE, "r", encoding="utf-8", errors="ignore") as f:
        csv_text = f.read()
    except Exception:
      csv_text = ""

  if not csv_text:
    for ds_url in OPENSANCTIONS_SDN_URLS:
      try:
        r = _direct_http_get(ds_url, timeout=25)
        if r and getattr(r, "status_code", 0) == 200 and len(r.text or "") > 10000:
          csv_text = r.text
          src_label = "OpenSanctions OFAC SDN" if "opensanctions" in ds_url else "US Treasury OFAC SDN"
          try:
            with open(OPENSANCTIONS_CACHE_FILE, "w", encoding="utf-8") as f:
              f.write(csv_text)
          except Exception:
            pass
          break
      except Exception:
        continue

  rows = []
  if csv_text:
    try:
      reader = csv.reader(io.StringIO(csv_text))
      header = next(reader, None)
      is_opensanctions_fmt = bool(header and "schema" in [h.lower() for h in header])
      if is_opensanctions_fmt:
        col_idx = {h.lower(): i for i, h in enumerate(header)}
        for row in reader:
          if len(row) < 3:
            continue
          name_val = row[col_idx.get("name", 2)].strip() if col_idx.get("name", 2) < len(row) else ""
          if not name_val:
            continue
          schema_val = row[col_idx.get("schema", 1)].strip() if col_idx.get("schema", 1) < len(row) else "Entity"
          countries_val = row[col_idx.get("countries", 5)].strip() if col_idx.get("countries", 5) < len(row) else ""
          aliases_val = row[col_idx.get("aliases", 3)].strip() if col_idx.get("aliases", 3) < len(row) else ""
          id_val = row[col_idx.get("id", 0)].strip()
          rows.append({
              "id": id_val,
              "name": name_val,
              "schema": schema_val,
              "countries": countries_val,
              "aliases": aliases_val,
              "dataset": src_label,
              "search_blob": f"{name_val} {aliases_val} {countries_val} {id_val}".lower(),
          })
      else:
        # تنسيق sdn.csv الكلاسيكي
        if header and len(header) >= 3:
          rows.append({
              "id": header[0].strip(),
              "name": header[1].strip(),
              "schema": header[2].strip() or "Entity",
              "countries": "",
              "aliases": header[11].strip() if len(header) > 11 else "",
              "dataset": src_label,
              "search_blob": f"{header[1]} {header[2]}".lower(),
          })
        for row in reader:
          if len(row) < 3:
            continue
          nm = row[1].strip()
          if not nm:
            continue
          rows.append({
              "id": row[0].strip(),
              "name": nm,
              "schema": row[2].strip() or "Entity",
              "countries": "",
              "aliases": row[11].strip() if len(row) > 11 else "",
              "dataset": src_label,
              "search_blob": f"{nm} {row[2]} {row[11] if len(row) > 11 else ''}".lower(),
          })
    except Exception:
      pass

  if rows:
    rt["_opensanctions_rows"] = rows
    rt["_opensanctions_ts"] = time.time()
    rt["_opensanctions_src"] = src_label
  return rows, src_label


def search_opensanctions_entities(query: str, schema_filter: str = "الكل", limit: int = 30) -> tuple[list[dict], int, str]:
  """البحث الفوري عن الأشخاص والشركات والسفن والطائرات في قوائم العقوبات الدولية."""
  q = (query or "").strip().lower()
  rows, src_label = load_opensanctions_sdn_index()
  if not q:
    return [], len(rows), src_label
  tokens = [t for t in re.split(r"\s+", q) if len(t) >= 2]
  schema_map = {
      "أشخاص (Person)": "person",
      "شركات ومنظمات (Company / Organization)": ("company", "organization", "legalentity"),
      "سفن وطائرات (Vessel / Aircraft)": ("vessel", "aircraft"),
  }
  allowed_schema = schema_map.get(schema_filter)
  matches = []
  for r in rows:
    if allowed_schema:
      sc_l = r["schema"].lower()
      if isinstance(allowed_schema, tuple):
        if not any(a in sc_l for a in allowed_schema):
          continue
      elif allowed_schema not in sc_l:
        continue
    blob = r["search_blob"]
    if all(tok in blob for tok in tokens):
      matches.append(r)
      if len(matches) >= limit:
        break
  return matches, len(rows), src_label




def inspect_domain_recon(domain_or_url: str) -> dict:
    """SSRF-hardened technical domain check (DNS + SSL + RDAP + OFAC SDN matching)."""
    host = normalize_hostname(domain_or_url)
    if not host:
        return {"error": "يرجى إدخال اسم نطاق أو رابط موقع صحيح."}

    ok, err_msg, resolved_ips = validate_public_hostname(host, resolve_dns=True)
    if not ok:
        return {"error": err_msg}

    res = {
        "host": host,
        "ips": resolved_ips,
        "ssl_issuer": "غير متاح",
        "ssl_expires": "غير متاح",
        "rdap_registrar": "غير متاح",
        "rdap_country": "غير محدد",
        "sanctions_hits": [],
    }

    # Connect strictly to the validated public IP (prevents DNS rebinding SSRF)
    target_ip = resolved_ips[0]
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(socket.socket(socket.AF_INET), server_hostname=host) as s:
            s.settimeout(5.0)
            s.connect((target_ip, 443))
            cert = s.getpeercert() or {}
            issuer_parts = [
                v for tup in cert.get("issuer", ())
                for k, v in tup
                if k in ("organizationName", "commonName")
            ]
            res["ssl_issuer"] = " / ".join(issuer_parts) if issuer_parts else "شهادة SSL صالحة"
            res["ssl_expires"] = str(cert.get("notAfter") or "غير محدد")
    except Exception as exc:
        logger.debug("SSL check failed for %s: %s", host, exc)

    try:
        safe_host_q = urllib.parse.quote(host, safe=".")
        r = _direct_http_get(f"https://rdap.org/domain/{safe_host_q}", timeout=8)
        if r and getattr(r, "status_code", 0) == 200:
            rd = r.json()
            for ent in rd.get("entities") or []:
                roles = ent.get("roles") or []
                vcard = ent.get("vcardArray") or []
                fn_val = ""
                if len(vcard) >= 2 and isinstance(vcard[1], list):
                    for item in vcard[1]:
                        if isinstance(item, list) and len(item) >= 4 and item[0] in ("fn", "org"):
                            fn_val = str(item[3]).strip()
                            break
                if fn_val and ("registrar" in roles or "registrant" in roles):
                    res["rdap_registrar"] = fn_val
                    hits, _, _ = search_opensanctions_entities(fn_val, limit=5)
                    if hits:
                        res["sanctions_hits"].extend(hits)
                    break
    except Exception as exc:
        logger.debug("RDAP lookup failed for %s: %s", host, exc)

    return res
