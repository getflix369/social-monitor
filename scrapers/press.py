"""Moroccan national press, international press, WP REST API, and open-web keyword scrapers."""

from __future__ import annotations

import concurrent.futures
import re
import time
import urllib.parse
from datetime import datetime, timezone

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

import requests

from config.constants import (
    DEFAULT_HEADERS,
    DIRECT_SPORTS_AND_SPECIALIZED_FEEDS,
    INTERNATIONAL_PRESS_SITES,
    LIVE_FETCH_HEADERS,
    MOROCCAN_EXTRA_DOMAINS,
    MOROCCAN_PRESS_SITES,
)
from core.runtime import is_stop_requested
from core.text_utils import (
    _has_morocco_reference,
    build_search_queries,
    clean_display_text,
    clean_html_text,
    detect_article_country_and_topic,
    extract_thumbnail_for_item,
    get_period_config,
    is_strictly_judicial_and_clean,
    _unwrap_any_redirect_url,
    clean_social_post_url,
    extract_date_from_url_or_text,
    normalize_press_platform_and_source,
    parse_any_date,
    smart_search_articles,
)
from scrapers.http_client import (
    _direct_http_get,
    _get_site_origin,
    parse_news_sitemap_xml,
    parse_rss_xml,
)

def fetch_wp_rest_posts(
    domain_or_origin: str,
    source_name: str,
    default_platform: str = "الصحف",
    keyword: str = "",
    max_age_sec: int = 0,
    per_page: int = 30,
) -> list:
  """جلب المقالات مباشرة من واجهة WordPress REST API الخاصة بالموقع لحظة نشرها الفعلي مع توقيت GMT الدقيق."""
  results = []
  now_ts = time.time()
  origin = domain_or_origin.rstrip("/") if domain_or_origin.startswith("http") else f"https://{domain_or_origin}"
  params = [f"per_page={per_page}", "orderby=date", "order=desc", "_fields=link,title,excerpt,date_gmt,date,jetpack_featured_media_url"]
  if keyword and keyword.strip():
    params.append(f"search={urllib.parse.quote(keyword.strip())}")
  if max_age_sec > 0:
    after_iso = datetime.fromtimestamp(now_ts - max_age_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    params.append(f"after={urllib.parse.quote(after_iso)}")
  api_url = f"{origin}/wp-json/wp/v2/posts?{'&'.join(params)}"
  try:
    r = _direct_http_get(api_url, timeout=6.0)
    if r is None or r.status_code != 200:
      return results
    data = r.json()
    if not isinstance(data, list):
      return results
    for post in data:
      if not isinstance(post, dict):
        continue
      link = clean_social_post_url(str(post.get("link") or "").strip())
      raw_t = (post.get("title") or {}).get("rendered", "") if isinstance(post.get("title"), dict) else str(post.get("title") or "")
      raw_ex = (post.get("excerpt") or {}).get("rendered", "") if isinstance(post.get("excerpt"), dict) else str(post.get("excerpt") or "")
      title = clean_html_text(raw_t)
      desc = clean_html_text(raw_ex) or title
      if not link or not title:
        continue
      date_raw = str(post.get("date_gmt") or post.get("date") or "").strip()
      pub_str, pub_ts = extract_date_from_url_or_text(link, desc, date_raw, fallback_offset_sec=1800)
      if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
        continue
      img_u = str(post.get("jetpack_featured_media_url") or "").strip()
      results.append({
          "title": title,
          "url": link,
          "raw_snippet": desc[:1800],
          "source_name": source_name,
          "platform": default_platform,
          "pub_date": pub_str,
          "pub_timestamp": pub_ts,
          "image_url": img_u,
      })
  except Exception:
    pass
  return results


def _fetch_single_publisher_live(
    site_info: dict,
    default_platform: str,
    max_age_sec: int,
    keyword: str = "",
) -> list:
  """فحص ناشر واحد مباشرة عبر WP REST API (العام + البحث القضائي المباشر) + RSS الحي + News Sitemap + الصفحة الحية بدون المرور بمحركات الأرشفة."""
  collected = []
  seen_u = set()
  domain = site_info.get("domain", "")
  name = site_info.get("name", domain)
  origin = _get_site_origin(site_info)

  # 1) واجهة WordPress REST API المباشرة على نفس خادم الجريدة (المقالات الأحدث + البحث الداخلي الفوري في الجريدة)
  if site_info.get("wp") and origin:
    search_terms = [keyword.strip()] if (keyword and keyword.strip()) else (["", "القضاء", "المحكمة"] if default_platform == "الصحف" else [""])
    for sterm in search_terms:
      per_p = 35 if not sterm else 12
      for item in fetch_wp_rest_posts(origin, name, default_platform, keyword=sterm, max_age_sec=max_age_sec, per_page=per_p):
        if item["url"] not in seen_u:
          seen_u.add(item["url"])
          collected.append(item)

  # 2) خلاصة RSS / Atom الحية مباشرة من خادم الناشر (+ خلاصة البحث المباشر على الموقع للمواقع المغربية)
  rss_u = site_info.get("rss", "")
  rss_urls_to_try = []
  if rss_u:
    rss_urls_to_try.append(rss_u)
  if origin:
    for candidate_r in (f"{origin}/feed/", f"{origin}/rss.xml"):
      if candidate_r not in rss_urls_to_try and not rss_u:
        rss_urls_to_try.append(candidate_r)
  if default_platform == "الصحف" and site_info.get("wp") and origin:
    q_s = keyword.strip() if (keyword and keyword.strip()) else "القضاء"
    rss_urls_to_try.append(f"{origin}/?s={urllib.parse.quote(q_s)}&feed=rss2")

  if rss_urls_to_try and (not collected or (default_platform == "الصحف" and len(collected) < 12)):
    for r_target in rss_urls_to_try:
      try:
        rf = _direct_http_get(r_target, timeout=6.0)
        if rf is not None and rf.status_code == 200 and (b"<rss" in rf.content or b"<feed" in rf.content or b"<rdf" in rf.content or b"<item" in rf.content):
          for entry in parse_rss_xml(rf.content, default_platform, default_source=name, fallback_offset=1800, max_age_sec=max_age_sec):
            if entry["url"] not in seen_u:
              seen_u.add(entry["url"])
              entry["source_name"] = name
              collected.append(entry)
      except Exception:
        pass

  # 3) خريطة الأخبار الفورية (News Sitemap) مباشرة من خادم الناشر
  sm_candidates = [site_info.get("sitemap", "")] if site_info.get("sitemap") else []
  if not collected and origin and not sm_candidates:
    sm_candidates = [f"{origin}/news-sitemap.xml", f"{origin}/sitemap_news.xml", f"{origin}/post-sitemap.xml"]
  for sm_u in sm_candidates:
    if collected or not sm_u:
      break
    try:
      rs = _direct_http_get(sm_u, timeout=5.0)
      if rs is not None and rs.status_code == 200 and b"<url" in rs.content:
        for entry in parse_news_sitemap_xml(rs.content, default_platform, default_source=name, max_age_sec=max_age_sec):
          if entry["url"] not in seen_u:
            seen_u.add(entry["url"])
            collected.append(entry)
    except Exception:
      pass

  # 4) المسح المباشر للصفحة الرئيسية / صفحة المستجدات الحية للناشر (HTML Live Scrape + JSON-LD + a[title])
  if (not collected or len(collected) < 3) and origin and BeautifulSoup is not None:
    live_page_u = site_info.get("live_url") or f"{origin}/"
    try:
      rh = _direct_http_get(live_page_u, timeout=6.0)
      if rh is not None and rh.status_code == 200 and rh.text:
        soup = BeautifulSoup(rh.text, "html.parser")
        now_ts = time.time()
        # اكتشاف تلقائي لأي رابط RSS بديل في ترويسة الصفحة
        alt_rss = soup.find("link", attrs={"type": re.compile(r"rss|atom", re.I)})
        if alt_rss and alt_rss.get("href") and not collected:
          alt_u = urllib.parse.urljoin(live_page_u, alt_rss["href"])
          try:
            ra = _direct_http_get(alt_u, timeout=5.0)
            if ra is not None and ra.status_code == 200 and (b"<rss" in ra.content or b"<feed" in ra.content):
              for entry in parse_rss_xml(ra.content, default_platform, default_source=name, fallback_offset=1800, max_age_sec=max_age_sec):
                if entry["url"] not in seen_u:
                  seen_u.add(entry["url"])
                  entry["source_name"] = name
                  collected.append(entry)
          except Exception:
            pass
        # استخراج المقالات المباشرة من بنية الصفحة الحية (عناوين h1/h2/h3 وبطاقات article وسمة title)
        for art_node in soup.select("article, .post, .card, .news-item, .entry-title a, h2 a, h3 a, a[title]")[:45]:
          a_el = art_node if art_node.name == "a" else art_node.find("a", href=True)
          if not a_el or not a_el.get("href"):
            continue
          href = urllib.parse.urljoin(live_page_u, a_el["href"].strip())
          if domain not in href or href in seen_u:
            continue
          if any(skip_p in href.lower() for skip_p in ("/category/", "/tag/", "/author/", "/page/", "wp-login", "#")):
            continue
          title_txt = clean_display_text(a_el.get_text(" ", strip=True) or a_el.get("title") or "")
          if len(title_txt) < 18:
            title_txt = clean_display_text(a_el.get("title") or title_txt)
          if len(title_txt) < 18:
            continue
          time_el = art_node.find("time") if art_node.name != "a" else None
          dt_raw = (time_el.get("datetime") or time_el.get_text(" ", strip=True)) if time_el else ""
          pub_str, pub_ts = extract_date_from_url_or_text(href, title_txt, dt_raw, fallback_offset_sec=1800)
          if max_age_sec > 0 and (now_ts - pub_ts) > max_age_sec:
            continue
          seen_u.add(href)
          collected.append({
              "title": title_txt,
              "url": clean_social_post_url(href),
              "raw_snippet": title_txt,
              "source_name": name,
              "platform": default_platform,
              "pub_date": pub_str,
              "pub_timestamp": pub_ts,
              "image_url": "",
          })
    except Exception:
      pass

  return collected


# =====================================================================
# محرك رصد الصحافة الدولية (الفرنسية، الإسبانية، الجزائرية، والدولية)
# =====================================================================
def scrape_international_press(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
) -> list:
  """رصد مباشر وفوري للصحافة الدولية (فرنسا، إسبانيا، الجزائر، أمريكا، والهيئات الدولية)
  عبر الاتصال المتوازي بخوادم الصحف مباشرة (RSS / Atom / WP API) مع فرض صارم لتاريخ النشر الفعلي."""
  items = []
  seen_urls = set()
  p_cfg = get_period_config(search_period)
  max_age = p_cfg["sec"]
  direct_sites = [s for s in INTERNATIONAL_PRESS_SITES if s.get("rss") or s.get("sitemap") or s.get("wp")]
  total_sites = max(1, len(direct_sites))

  if progress_cb:
    progress_cb(0.10, f"اتصال مباشر متوازي بـ {total_sites} صحيفة دولية (رصد فوري في وقت النشر)...")

  done_cnt = 0
  with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    fut_map = {
        pool.submit(_fetch_single_publisher_live, site_info, "صحافة دولية", max_age, keywords_input): site_info
        for site_info in direct_sites
    }
    for fut in concurrent.futures.as_completed(fut_map):
      if is_stop_requested():
        break
      done_cnt += 1
      site_info = fut_map[fut]
      if progress_cb and (done_cnt % 4 == 0 or done_cnt == total_sites):
        progress_cb(
            0.10 + 0.72 * (done_cnt / total_sites),
            f"رصد فوري مباشر للصحافة الدولية ({done_cnt}/{total_sites}): {site_info['name']}...",
        )
      try:
        for entry in fut.result():
          e_url = entry["url"]
          if e_url not in seen_urls and is_strictly_judicial_and_clean(
              entry["title"],
              entry["raw_snippet"],
              e_url,
              keywords_input,
              is_international=True,
          ):
            seen_urls.add(e_url)
            entry["platform"] = "صحافة دولية"
            entry["source_name"] = site_info["name"]
            items.append(entry)
      except Exception:
        pass

  # مسار تكميلي سريع ومضبوط زمنياً فقط للوكالات التي لا تتيح خلاصة RSS مفتوحة (مثل AP/Reuters/WSJ)
  if not is_stop_requested() and len(items) < 12:
    supp_queries = [
        'Morocco justice OR court OR extradition (site:reuters.com OR site:apnews.com OR site:wsj.com)',
        'Maroc justice OR tribunal OR extradition (site:mediapart.fr OR site:afp.com)',
    ]
    for q_idx, q_str in enumerate(supp_queries, 1):
      if is_stop_requested():
        break
      if progress_cb:
        progress_cb(0.84 + 0.06 * q_idx, "فحص تكميلي للوكالات الدولية بدون RSS...")
      try:
        rb = requests.get(
            f"https://www.bing.com/news/search?q={urllib.parse.quote(q_str)}&format=rss&adlt=strict",
            headers=LIVE_FETCH_HEADERS,
            timeout=5.5,
        )
        if rb.status_code == 200 and b"<item>" in rb.content:
          for entry in parse_rss_xml(rb.content, "صحافة دولية", default_source="صحافة دولية", fallback_offset=9999999, max_age_sec=max_age):
            e_url = _unwrap_any_redirect_url(entry["url"])
            entry["url"] = e_url
            u_domain = urllib.parse.urlparse(e_url).netloc.lower().replace("www.", "")
            if u_domain.endswith(".ma") or any(d in u_domain for d in MOROCCAN_EXTRA_DOMAINS):
              continue
            if e_url not in seen_urls and is_strictly_judicial_and_clean(
                entry["title"], entry["raw_snippet"], e_url, keywords_input, is_international=True
            ):
              seen_urls.add(e_url)
              entry["platform"] = "صحافة دولية"
              items.append(entry)
      except Exception:
        pass

  items.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
  return items


def scrape_open_web_keyword(
    keyword_query: str, search_period: str = "آخر 7 أيام", progress_cb=None
) -> list:
  """رصد حر وفوري في الوقت الفعلي لكلمة أو عبارة مفتاحية عبر:
  1) الفحص المباشر المتوازي للصحف الرياضية الدولية والمواقع المتخصصة والصحف العالمية والمغربية (لحظة النشر).
  2) مسح تكميلي لمحركات الأخبار والويب مع احترام صارم لتاريخ النشر الفعلي ضمن الفترة الزمنية المحددة."""
  kw = clean_display_text(keyword_query or "")
  if not kw:
    return []
  items = []
  seen_urls = set()
  p_cfg = get_period_config(search_period)
  when_tag = p_cfg["gnews"]
  max_age = p_cfg["sec"]

  # 1) الرصد المباشر في وقت النشر الفعلي من خوادم الصحف الرياضية والدولية والمغربية بالتوازي
  all_direct_publishers = (
      DIRECT_SPORTS_AND_SPECIALIZED_FEEDS
      + list(MOROCCAN_PRESS_SITES)
      + list(INTERNATIONAL_PRESS_SITES)
  )
  if progress_cb:
    progress_cb(0.12, f"رصد فوري مباشر في {len(all_direct_publishers)} صحيفة رياضية ودولية ووطنية عن: {kw}")

  raw_direct_pool = []
  with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    futs = [
        pool.submit(
            _fetch_single_publisher_live,
            site_info,
            "صحافة دولية" if site_info.get("country", "") not in ("", "المغرب") else "الصحف",
            max_age,
            kw if site_info.get("wp") else "",
        )
        for site_info in all_direct_publishers
    ]
    for fut in concurrent.futures.as_completed(futs):
      if is_stop_requested():
        break
      try:
        raw_direct_pool.extend(fut.result())
      except Exception:
        pass

  # تصفية المقالات الفورية المباشرة وفق الكلمة المفتاحية (تطابق دقيق أو مشابه/مشتق)
  if raw_direct_pool:
    matched_direct = smart_search_articles(raw_direct_pool, kw)
    for entry in matched_direct:
      u = entry.get("url", "")
      if u and u not in seen_urls:
        seen_urls.add(u)
        normalize_press_platform_and_source(entry)
        entry["category"] = "رصد حر بالويب"
        entry["_open_web_kw"] = True
        items.append(entry)

  # 2) مسار تكميلي فوري مرتب بالتاريخ (بدون Google News المؤرشف) مع فرض صارم لتاريخ النشر الفعلي
  if not is_stop_requested():
    if progress_cb:
      progress_cb(0.72, f"فحص التغطيات الحية المرتبة بالوقت ({search_period}): {kw}")
    web_feeds = [
        f"https://www.bing.com/news/search?q={urllib.parse.quote(kw)}&format=rss&qft=sortbydate%3d%221%22",
        f"https://www.bing.com/news/search?q={urllib.parse.quote(kw)}&format=rss&cc=FR&setlang=fr&qft=sortbydate%3d%221%22",
        f"https://www.bing.com/news/search?q={urllib.parse.quote(kw)}&format=rss&cc=ES&setlang=es&qft=sortbydate%3d%221%22",
        f"https://www.bing.com/news/search?q={urllib.parse.quote(kw)}&format=rss&cc=US&setlang=en&qft=sortbydate%3d%221%22",
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
      def _get_feed(u_f):
        try:
          r = requests.get(u_f, headers=LIVE_FETCH_HEADERS, timeout=6.0)
          if r.status_code == 200 and (b"<rss" in r.content or b"<feed" in r.content):
            return parse_rss_xml(r.content, "صحافة دولية", default_source="ويب مفتوح", fallback_offset=9999999, max_age_sec=max_age)
        except Exception:
          pass
        return []
      for fut in concurrent.futures.as_completed([pool.submit(_get_feed, u_f) for u_f in web_feeds]):
        if is_stop_requested():
          break
        for entry in fut.result():
          u = entry.get("url", "")
          if u and u not in seen_urls:
            seen_urls.add(u)
            normalize_press_platform_and_source(entry)
            entry["category"] = "رصد حر بالويب"
            entry["_open_web_kw"] = True
            items.append(entry)

  items.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
  return items


def scrape_moroccan_press(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
):
  """رصد مباشر وفوري للصحف والمواقع المغربية في وقت النشر الفعلي عبر الاتصال المتوازي بخوادم الصحف
  (WordPress REST API + RSS الحي + News Sitemap) دون انتظار أرشفة Google News."""
  items = []
  seen_urls = set()
  p_cfg = get_period_config(search_period)
  max_age = p_cfg["sec"]
  total_sites = max(1, len(MOROCCAN_PRESS_SITES))

  if progress_cb:
    progress_cb(0.10, f"رصد فوري مباشر لـ {total_sites} جريدة وموقع مغربي (وقت النشر الفعلي)...")

  done_cnt = 0
  with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    fut_map = {
        pool.submit(_fetch_single_publisher_live, site_info, "الصحف", max_age, keywords_input): site_info
        for site_info in MOROCCAN_PRESS_SITES
    }
    for fut in concurrent.futures.as_completed(fut_map):
      if is_stop_requested():
        break
      done_cnt += 1
      site_info = fut_map[fut]
      if progress_cb and (done_cnt % 3 == 0 or done_cnt == total_sites):
        progress_cb(
            0.10 + 0.78 * (done_cnt / total_sites),
            f"رصد فوري مباشر للصحافة الوطنية ({done_cnt}/{total_sites}): {site_info['name']}...",
        )
      try:
        for entry in fut.result():
          if entry["url"] not in seen_urls and is_strictly_judicial_and_clean(
              entry["title"],
              entry["raw_snippet"],
              entry["url"],
              keywords_input,
          ):
            seen_urls.add(entry["url"])
            entry["platform"] = "الصحف"
            entry["source_name"] = site_info["name"]
            items.append(entry)
      except Exception:
        pass

  items.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
  return items


