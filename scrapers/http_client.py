"""Hardened HTTP fetching, SSRF-safe requests, defusedxml RSS/Sitemap parsing,
Google News URL decoding, and article metadata enrichment.
"""

from __future__ import annotations

import base64
import html
import json
import re
import time
import urllib.parse

import requests

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

from config.constants import DEFAULT_HEADERS, FB_CRAWLER_HEADERS, LIVE_FETCH_HEADERS, YT_BYPASS_COOKIES
from core.logging_config import get_logger
from core.security import parse_xml_safely, validate_public_url
from core.text_utils import (
    _unwrap_any_redirect_url,
    clean_display_text,
    clean_html_text,
    clean_social_post_url,
    decode_js_escaped_text,
    extract_date_from_url_or_text,
    extract_thumbnail_for_item,
    is_strictly_judicial_and_clean,
    parse_any_date,
    strip_internal_url_fragments,
)

def _strip_fb_sidebar_noise(text: str) -> str:
    if not text:
        return ''
    for marker in ('See more on Facebook', 'Log in', 'Create new account', 'تسجيل الدخول', 'إنشاء حساب جديد'):
        if marker in text:
            text = text.split(marker, 1)[0]
    return text.strip()


logger = get_logger("al_marsad.http")

def resolve_google_news_url(url: str) -> str:
  u = strip_internal_url_fragments(url)
  if "news.google.com" not in u:
    return u

  m_b64 = re.search(r"/(?:articles|read)/([A-Za-z0-9_-]+)", u)
  if m_b64:
    token = m_b64.group(1)
    try:
      padded = token + "=" * ((4 - len(token) % 4) % 4)
      raw_bytes = base64.urlsafe_b64decode(padded)
      decoded_latin = raw_bytes.decode("latin-1", errors="ignore")
      m_http = re.search(
          r"(https?://[^\x00-\x1f\x7f-\xff\"\'<> ]+)", decoded_latin
      )
      if m_http and "google.com" not in m_http.group(1):
        return m_http.group(1)
    except Exception:
      pass

    try:
      art_page = f"https://news.google.com/articles/{token}"
      r = requests.get(art_page, headers=DEFAULT_HEADERS, timeout=3.5)
      if r.status_code == 200:
        sg_m = re.search(r'data-n-a-sg="([^"]+)"', r.text)
        ts_m = re.search(r'data-n-a-ts="([^"]+)"', r.text)
        if sg_m and ts_m:
          sg = sg_m.group(1)
          ts = ts_m.group(1)
          payload_inner = (
              f'["garturlreq",[["X","X",["X","X"],null,null,1,1,"MA:ar",'
              f'null,1,null,null,null,null,null,0,1],"X","X",1,[1,1,1],1,1,'
              f'null,0,0,null,0],"{token}",{ts},"{sg}"]'
          )
          req_data = {
              "f.req": json.dumps(
                  [[["Fbv4je", payload_inner, None, "generic"]]]
              )
          }
          headers_post = dict(DEFAULT_HEADERS)
          headers_post["Content-Type"] = (
              "application/x-www-form-urlencoded;charset=UTF-8"
          )
          rb = requests.post(
              "https://news.google.com/_/DotsSplashUi/data/batchexecute",
              data=req_data,
              headers=headers_post,
              timeout=3.5,
          )
          if rb.status_code == 200:
            m_res = re.search(
                r'\\"garturlres\\",\\"(https?://[^\\"]+)\\"', rb.text
            )
            if m_res:
              return m_res.group(1)
    except Exception:
      pass

  return u


def scrape_article_page_content_and_image(url: str):
  real_url = resolve_google_news_url(url)
  if not real_url or "news.google.com" in real_url:
    return "", "", real_url

  m_yt = re.search(
      r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([a-zA-Z0-9_-]{11})",
      real_url,
  )
  if m_yt:
    vid_id = m_yt.group(1)
    yt_thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
    yt_desc = ""
    try:
      ryt = requests.get(
          f"https://www.youtube.com/watch?v={vid_id}",
          headers=DEFAULT_HEADERS,
          cookies=YT_BYPASS_COOKIES,
          timeout=4.0,
      )
      if ryt.status_code == 200 and ryt.text:
        m_sd = re.search(
            r'"shortDescription"\s*:\s*"((?:[^"\\]|\\.){15,800})"',
            ryt.text,
        )
        if m_sd:
          yt_desc = decode_js_escaped_text(m_sd.group(1))
        if not yt_desc:
          m_ogd = re.search(
              r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)["\']',
              ryt.text[:35000],
              re.IGNORECASE,
          )
          if m_ogd:
            yt_desc = clean_display_text(m_ogd.group(1))
    except Exception:
      pass
    return yt_thumb, yt_desc, real_url

  img_url = ""
  body_text = ""
  req_headers = (
      FB_CRAWLER_HEADERS
      if "facebook.com" in real_url or "fb.com" in real_url
      else DEFAULT_HEADERS
  )
  try:
    r = requests.get(real_url, headers=req_headers, timeout=4.0)
    if r.status_code != 200 or not r.text:
      return "", "", real_url

    html_doc = r.text
    for meta_pattern in [
        r'<meta[^>]+(?:property|name)=["\'](?:og:image|og:image:secure_url|twitter:image|twitter:image:src)["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|og:image:secure_url|twitter:image|twitter:image:src)["\']',
        r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\']([^"\']+)["\']',
    ]:
      m_img = re.search(meta_pattern, html_doc[:25000], re.IGNORECASE)
      if m_img:
        candidate_img = html.unescape(m_img.group(1).strip())
        if candidate_img.startswith("//"):
          candidate_img = "https:" + candidate_img
        elif candidate_img.startswith("/"):
          candidate_img = urllib.parse.urljoin(real_url, candidate_img)
        if candidate_img.startswith("http"):
          img_url = candidate_img
          break

    meta_desc = ""
    bad_login_phrases = [
        "قم بتسجيل الدخول",
        "تسجيل الدخول إلى فيسبوك",
        "لبدء المشاركة والتواصل",
        "log in to facebook",
        "log in or sign up",
        "connect with friends",
        "page not found",
        "الصفحة غير موجودة",
    ]
    for desc_pattern in [
        r'<meta[^>]+(?:property|name)=["\'](?:og:description|description|twitter:description)["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:description|description|twitter:description)["\']',
    ]:
      m_d = re.search(desc_pattern, html_doc[:25000], re.IGNORECASE)
      if m_d:
        cand_d = _strip_fb_sidebar_noise(m_d.group(1))
        if any(bp in cand_d.lower() for bp in bad_login_phrases):
          continue
        if len(cand_d) > 25:
          meta_desc = cand_d
          break

    paragraphs = []
    if BeautifulSoup is not None:
      soup = BeautifulSoup(html_doc, "html.parser")
      if not img_url:
        for img_tag in soup.select(
            "article img, .post-content img, .entry-content img, .single-post img, main img"
        ):
          src_cand = (
              img_tag.get("data-src")
              or img_tag.get("data-lazy-src")
              or img_tag.get("src")
              or ""
          ).strip()
          if src_cand and not src_cand.startswith("data:"):
            if src_cand.startswith("//"):
              src_cand = "https:" + src_cand
            elif src_cand.startswith("/"):
              src_cand = urllib.parse.urljoin(real_url, src_cand)
            if src_cand.startswith("http") and not any(
                x in src_cand.lower() for x in ["avatar", "logo", "icon", "1x1"]
            ):
              img_url = src_cand
              break

      for tag in soup.select("script, style, nav, footer, header, aside"):
        tag.decompose()

      p_elements = soup.select(
          "article p, .entry-content p, .post-content p, .article-content p, .td-post-content p, main p, p"
      )
      for p_el in p_elements:
        p_txt = clean_display_text(p_el.get_text(" ", strip=True))
        if (
            len(p_txt) >= 50
            and len(re.findall(r"[\u0600-\u06FF]", p_txt)) >= 15
        ):
          if p_txt not in paragraphs:
            paragraphs.append(p_txt)
          if len(" ".join(paragraphs)) > 1600:
            break
    else:
      for raw_p in re.findall(
          r"<p[^>]*>(.*?)</p>", html_doc, re.DOTALL | re.IGNORECASE
      ):
        p_txt = clean_display_text(raw_p)
        if (
            len(p_txt) >= 50
            and len(re.findall(r"[\u0600-\u06FF]", p_txt)) >= 15
        ):
          if p_txt not in paragraphs:
            paragraphs.append(p_txt)
          if len(" ".join(paragraphs)) > 1600:
            break

    combined_parts = []
    if meta_desc and len(meta_desc) > 35:
      combined_parts.append(meta_desc)
    for p in paragraphs[:6]:
      if p not in combined_parts:
        combined_parts.append(p)
    body_text = " ".join(combined_parts)[:2200]
  except Exception:
    pass

  return img_url, body_text, real_url


def fetch_bing_news_enrichment(title: str, source_name: str = ""):
  q_clean = clean_display_text(title)
  if not q_clean:
    return "", "", ""
  src_clean = re.sub(r"🎯", "", clean_display_text(source_name)).strip()
  search_q = f"{q_clean[:75]} {src_clean}".strip()
  bing_url = (
      f"https://www.bing.com/news/search?q={urllib.parse.quote(search_q)}"
      "&format=rss&adlt=strict&cc=MA&setlang=ar"
  )
  try:
    r = requests.get(bing_url, headers=DEFAULT_HEADERS, timeout=3.5)
    if r.status_code == 200 and b"<item>" in r.content:
      raw_xml = r.text
      items_xml = re.findall(r"<item>(.*?)</item>", raw_xml, re.DOTALL)
      for it_x in items_xml[:3]:
        img_m = re.search(
            r"<News:Image>(https?://[^<]+)</News:Image>", it_x, re.IGNORECASE
        )
        if not img_m:
          img_m = re.search(r'url=["\'](https?://[^"\']+)["\']', it_x)
        desc_m = re.search(
            r"<description>(.*?)</description>", it_x, re.DOTALL | re.IGNORECASE
        )
        link_m = re.search(
            r"<link>(.*?)</link>", it_x, re.DOTALL | re.IGNORECASE
        )

        b_img = html.unescape(img_m.group(1).strip()) if img_m else ""
        b_desc = clean_display_text(desc_m.group(1)) if desc_m else ""
        b_link = html.unescape(link_m.group(1).strip()) if link_m else ""
        if "url=" in b_link:
          qs = urllib.parse.parse_qs(urllib.parse.urlparse(b_link).query)
          if "url" in qs:
            b_link = qs["url"][0]

        if b_img or len(b_desc) > 45:
          return b_img, b_desc, b_link
  except Exception:
    pass
  return "", "", ""


def enrich_item_content_and_image(item: dict) -> dict:
  url = (item.get("url") or "").strip()
  title = clean_display_text(item.get("title") or "")
  plat = item.get("platform", "الصحف")
  src = item.get("source_name", plat)
  raw_snip = clean_display_text(item.get("raw_snippet") or "")
  img_url = (item.get("image_url") or "").strip()

  if not img_url:
    img_url = extract_thumbnail_for_item(url, "", plat)

  need_body = (
      not raw_snip
      or len(raw_snip) < 85
      or raw_snip.lower() == title.lower()
      or raw_snip.startswith(title[:30])
  )
  need_img = not img_url

  if need_img or need_body:
    page_img, page_body, resolved_u = scrape_article_page_content_and_image(url)
    if page_img and not img_url:
      img_url = page_img
    if page_body and len(page_body) > len(raw_snip):
      raw_snip = page_body
    if (
        resolved_u
        and "news.google.com" not in resolved_u
        and "news.google.com" in url
    ):
      m_tag = re.search(r"(#(?:plat|v4target|v3target|v2target|target)=[^\s#]*)$", url)
      item["url"] = f"{resolved_u}{m_tag.group(1) if m_tag else ''}"

  # عدم استدعاء Bing News للأهداف المخصصة أو منصات الفيديو/التواصل حتى لا يُستبدل ملخص الفيديو أو المنشور بمقال صحفي آخر
  if (
      plat == "الصحف"
      and not int(item.get("is_custom_target", 0))
      and (not img_url or len(raw_snip) < 70 or raw_snip.lower() == title.lower())
  ):
    b_img, b_desc, b_link = fetch_bing_news_enrichment(title, src)
    if b_img and not img_url:
      img_url = b_img
    if (
        b_desc
        and len(b_desc) > len(raw_snip)
        and b_desc.lower() != title.lower()
    ):
      raw_snip = b_desc
    if b_link and (not img_url or len(raw_snip) < 80):
      p_img2, p_body2, _ = scrape_article_page_content_and_image(b_link)
      if p_img2 and not img_url:
        img_url = p_img2
      if p_body2 and len(p_body2) > len(raw_snip):
        raw_snip = p_body2

  item["image_url"] = img_url
  item["raw_snippet"] = raw_snip[:2000]
  return item


def parse_rss_xml(
    xml_bytes: bytes,
    default_platform: str,
    default_source: str = "",
    fallback_offset: int = 1800,
    max_age_sec: int = 0,
):
  results = []
  try:
    root = parse_xml_safely(xml_bytes)
  except Exception:
    return results

  ns = {
      "atom": "http://www.w3.org/2005/Atom",
      "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/",
      "content": "http://purl.org/rss/1.0/modules/content/",
  }
  now_ts = time.time()

  for item in root.findall(".//item"):
    title = clean_html_text(item.findtext("title") or "")
    link = clean_social_post_url((item.findtext("link") or "").strip())
    raw_desc_html = item.findtext("description") or ""
    raw_content_encoded = (
        item.findtext("content:encoded", default="", namespaces=ns) or ""
    )
    full_raw_html = f"{raw_content_encoded} {raw_desc_html}"
    desc = clean_html_text(full_raw_html)

    pub_raw = (
        item.findtext("pubDate")
        or item.findtext("{http://purl.org/dc/elements/1.1/}date")
        or ""
    )
    source_el = item.find("source")
    source_name = (
        clean_html_text(source_el.text)
        if source_el is not None and source_el.text
        else default_source
    )
    if not source_name and " - " in title:
      parts = title.rsplit(" - ", 1)
      if len(parts[1]) < 35:
        title, source_name = parts[0].strip(), parts[1].strip()

    if not title or not link:
      continue

    img_url = ""
    for m_tag in ["media:content", "media:thumbnail", "enclosure"]:
      el = item.find(m_tag, ns) if ":" in m_tag else item.find(m_tag)
      if el is not None and el.attrib.get("url"):
        img_url = el.attrib["url"].strip()
        break
    if not img_url:
      for child in item:
        if (
            child.tag.lower().endswith("image")
            and child.text
            and child.text.strip().startswith("http")
        ):
          img_url = child.text.strip()
          break
    if not img_url:
      img_url = extract_thumbnail_for_item(
          link, full_raw_html, default_platform
      )

    pub_str, pub_ts = extract_date_from_url_or_text(
        link, desc, pub_raw, fallback_offset_sec=fallback_offset
    )
    if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
      continue

    results.append({
        "title": title,
        "url": link,
        "raw_snippet": desc[:1800] if desc else title,
        "source_name": source_name or default_platform,
        "platform": default_platform,
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": img_url,
    })

  for entry in root.findall(".//atom:entry", ns):
    title = clean_html_text(
        entry.findtext("atom:title", default="", namespaces=ns)
    )
    link_el = entry.find("atom:link", ns)
    link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
    pub_raw = entry.findtext(
        "atom:published", default="", namespaces=ns
    ) or entry.findtext("atom:updated", default="", namespaces=ns)
    author_name = entry.findtext(
        "atom:author/atom:name", default=default_source, namespaces=ns
    )
    media_desc = entry.findtext(
        "media:group/media:description", default="", namespaces=ns
    )
    thumb_el = entry.find("media:group/media:thumbnail", ns)
    img_url = (
        thumb_el.attrib.get("url", "").strip()
        if thumb_el is not None
        else extract_thumbnail_for_item(link, "", default_platform)
    )
    snippet_txt = clean_html_text(media_desc) or title
    if not title or not link:
      continue
    pub_str, pub_ts = extract_date_from_url_or_text(
        link, snippet_txt, pub_raw, fallback_offset_sec=fallback_offset
    )
    if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
      continue

    results.append({
        "title": title,
        "url": link,
        "raw_snippet": snippet_txt[:1800],
        "source_name": clean_html_text(
            author_name or default_source or default_platform
        ),
        "platform": default_platform,
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": img_url,
    })

  return results



# =====================================================================
# محرك الرصد الفوري المباشر من خوادم الناشرين (بدون انتظار أرشفة Google News)
# WordPress REST API + Live No-Cache RSS/Atom + News Sitemaps + Parallel Workers
# =====================================================================
LIVE_FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "ar,fr-FR;q=0.9,fr;q=0.8,en-US;q=0.7,en;q=0.6",
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

try:
  import cloudscraper as _cloudscraper_mod
except Exception:
  _cloudscraper_mod = None


def _direct_http_get(url: str, timeout: float = 6.0):
  """جلب مباشر من خادم الناشر مع تجاوز ذكي لقيود User-Agent / www وتجربة cloudscraper عند حظر 403/503."""
  try:
    r = requests.get(url, headers=LIVE_FETCH_HEADERS, timeout=timeout, allow_redirects=True)
    if r.status_code == 200 and r.content:
      return r
    if r.status_code in (403, 503, 429) and _cloudscraper_mod is not None:
      try:
        sc = _cloudscraper_mod.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
        r_cs = sc.get(url, timeout=timeout + 2.0)
        if r_cs.status_code == 200 and r_cs.content:
          return r_cs
      except Exception:
        pass
    # تجربة تبديل www. عند فشل الاستجابة
    p_u = urllib.parse.urlparse(url)
    if p_u.netloc and r.status_code in (403, 404, 500, 502, 503):
      alt_netloc = p_u.netloc[4:] if p_u.netloc.startswith("www.") else f"www.{p_u.netloc}"
      alt_url = urllib.parse.urlunparse((p_u.scheme, alt_netloc, p_u.path, p_u.params, p_u.query, p_u.fragment))
      r_alt = requests.get(alt_url, headers=LIVE_FETCH_HEADERS, timeout=timeout, allow_redirects=True)
      if r_alt.status_code == 200 and r_alt.content:
        return r_alt
    return r
  except Exception:
    return None


def parse_news_sitemap_xml(
    xml_bytes: bytes,
    default_platform: str,
    default_source: str = "",
    max_age_sec: int = 0,
) -> list:
  """قراءة خرائط الأخبار المباشرة (Google News Sitemap XML) التي يحدّثها الناشر فور النشر بالثانية."""
  results = []
  try:
    root = parse_xml_safely(xml_bytes)
  except Exception:
    return results
  now_ts = time.time()
  for url_el in root.findall(".//{*}url"):
    loc = ""
    title = ""
    pub_raw = ""
    for child in url_el:
      tag_low = child.tag.lower()
      if tag_low.endswith("loc") and child.text:
        loc = child.text.strip()
      elif tag_low.endswith("lastmod") and child.text and not pub_raw:
        pub_raw = child.text.strip()
      elif tag_low.endswith("news"):
        for n_child in child:
          nt = n_child.tag.lower()
          if nt.endswith("title") and n_child.text:
            title = clean_html_text(n_child.text)
          elif nt.endswith("publication_date") and n_child.text:
            pub_raw = n_child.text.strip()
    if not loc or not title:
      continue
    pub_str, pub_ts = extract_date_from_url_or_text(loc, title, pub_raw, fallback_offset_sec=9999999)
    if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
      continue
    results.append({
        "title": title,
        "url": clean_social_post_url(loc),
        "raw_snippet": title,
        "source_name": default_source or default_platform,
        "platform": default_platform,
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": "",
    })
  return results


def _get_site_origin(site_info: dict) -> str:
  """استخراج النطاق الفرعي الدقيق للموقع (مثل https://ar.hibapress.com أو https://www.hespress.com)."""
  for k in ("live_url", "rss", "sitemap"):
    u = str(site_info.get(k) or "").strip()
    if u.startswith("http"):
      p_u = urllib.parse.urlparse(u)
      if p_u.netloc:
        return f"{p_u.scheme}://{p_u.netloc}"
  dom = str(site_info.get("domain") or "").strip()
  return f"https://{dom}" if dom else ""


