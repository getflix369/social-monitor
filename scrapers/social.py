"""Social media (YouTube, Facebook, X, TikTok/IG/LI) and Custom Targets scrapers."""

from __future__ import annotations

import base64
import concurrent.futures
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

try:
    from duckduckgo_search import DDGS
except ImportError:
    DDGS = None

from config.constants import (
    DEFAULT_HEADERS,
    FB_CRAWLER_HEADERS,
    FB_PREVIEW_BOT_HEADERS,
    MOROCCAN_JUDICIAL_AND_PRESS_FB_PAGES,
    GENERIC_SOCIAL_SEGMENTS,
    LIVE_FETCH_HEADERS,
    YT_BYPASS_COOKIES,
)
from core.logging_config import get_logger
from core.runtime import is_stop_requested
from core.security import validate_public_url
from core.text_utils import (
    _is_fb_post_owned_by_target,
    belongs_to_custom_target,
    build_search_queries,
    clean_display_text,
    clean_html_text,
    clean_social_post_url,
    decode_js_escaped_text,
    extract_date_from_url_or_text,
    extract_thumbnail_for_item,
    get_period_config,
    is_direct_social_post_url,
    is_strictly_judicial_and_clean,
    parse_any_date,
    normalize_arabic_for_dedup,
    parse_custom_target_identity,
)
from scrapers.http_client import parse_rss_xml, scrape_article_page_content_and_image

logger = get_logger("al_marsad.social")

def _extract_yt_renderers_from_html(
    html_text: str, default_channel_name: str = "YouTube"
):
  results = []
  seen_vids = set()
  chunks = re.split(
      r'"(?:videoRenderer|gridVideoRenderer|compactVideoRenderer|reelItemRenderer|shortsLockupViewModel|lockupViewModel)"\s*:',
      html_text,
  )[1:]
  for chunk in chunks[:45]:
    vid_m = re.search(
        r'"(?:videoId|contentId)"\s*:\s*"([a-zA-Z0-9_-]{11})"', chunk[:2500]
    )
    if not vid_m:
      continue
    vid = vid_m.group(1)
    if vid in seen_vids:
      continue

    title = ""
    for t_pat in [
        r'"title"\s*:\s*\{[^{}]*"runs"\s*:\s*\[\{"text"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"title"\s*:\s*\{"runs"\s*:\s*\[\{"text"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"title"\s*:\s*\{[^{}]*"simpleText"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"headline"\s*:\s*\{[^{}]*"simpleText"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"primaryText"\s*:\s*\{"content"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"title"\s*:\s*\{"content"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"accessibilityData"\s*:\s*\{"label"\s*:\s*"((?:[^"\\]|\\.)*)"',
    ]:
      m_t = re.search(t_pat, chunk[:3500])
      if m_t:
        cand_t = decode_js_escaped_text(m_t.group(1))
        if len(cand_t) >= 4:
          title = cand_t
          break

    if not title:
      continue

    pub_rel = ""
    for p_pat in [
        r'"publishedTimeText"\s*:\s*\{"simpleText"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"publishedTimeText"\s*:\s*\{"runs"\s*:\s*\[\{"text"\s*:\s*"((?:[^"\\]|\\.)*)"',
    ]:
      pub_m = re.search(p_pat, chunk[:4000])
      if pub_m:
        pub_rel = decode_js_escaped_text(pub_m.group(1))
        break

    owner_m = re.search(
        r'"(?:ownerText|shortBylineText|longBylineText)"\s*:\s*\{"runs"\s*:\s*\[\{"text"\s*:\s*"((?:[^"\\]|\\.)*)"',
        chunk[:4500],
    )
    channel_name = (
        decode_js_escaped_text(owner_m.group(1))
        if owner_m
        else default_channel_name
    )

    owner_id_m = re.search(
        r'"(?:ownerText|shortBylineText|longBylineText)".*?"browseId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
        chunk[:4500],
    )
    owner_id = owner_id_m.group(1) if owner_id_m else ""

    owner_h_m = re.search(
        r'"canonicalBaseUrl"\s*:\s*"/(@?[^"\\]+)"',
        chunk[:4500],
    )
    owner_handle = (
        urllib.parse.unquote(owner_h_m.group(1)).lstrip("@")
        if owner_h_m
        else ""
    )

    desc_runs = re.findall(
        r'"detailedMetadataSnippets".*?"snippetText"\s*:\s*\{"runs"\s*:\s*\[(.*?)\]\s*\}',
        chunk[:5000],
    )
    if not desc_runs:
      desc_runs = re.findall(
          r'"descriptionSnippet"\s*:\s*\{"runs"\s*:\s*\[(.*?)\]\s*\}',
          chunk[:5000],
      )
    desc_text = ""
    if desc_runs:
      parts = re.findall(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', desc_runs[0])
      desc_text = decode_js_escaped_text(" ".join(parts))

    seen_vids.add(vid)
    results.append({
        "vid": vid,
        "title": title,
        "pub_rel": pub_rel,
        "channel_name": channel_name,
        "owner_id": owner_id,
        "owner_handle": owner_handle,
        "desc": desc_text or title,
    })
  return results


def scrape_youtube_platform(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
):
  items = []
  seen_urls = set()
  queries = build_search_queries(keywords_input)[:4]
  p_cfg = get_period_config(search_period)
  max_age = p_cfg["sec"]
  yt_sp = p_cfg["yt"]
  now_ts = time.time()

  for idx, q in enumerate(queries):
    if is_stop_requested():
      break
    if progress_cb:
      progress_cb((idx + 1) / max(1, len(queries)), f"مسح يوتيوب: {q}")
    search_url = (
        "https://www.youtube.com/results?search_query="
        f"{urllib.parse.quote(q)}&sp={yt_sp}"
    )
    try:
      r = requests.get(
          search_url,
          headers=DEFAULT_HEADERS,
          cookies=YT_BYPASS_COOKIES,
          timeout=12,
      )
      if r.status_code == 200:
        for v in _extract_yt_renderers_from_html(r.text):
          v_url = f"https://www.youtube.com/watch?v={v['vid']}"
          if v_url in seen_urls:
            continue
          if not is_strictly_judicial_and_clean(
              v["title"], v["desc"], v_url, keywords_input
          ):
            continue
          pub_str, pub_ts = extract_date_from_url_or_text(
              v_url, v["desc"], v["pub_rel"], fallback_offset_sec=3600
          )
          if max_age > 0 and (now_ts - pub_ts) > max_age:
            continue
          seen_urls.add(v_url)
          items.append({
              "title": v["title"],
              "url": v_url,
              "raw_snippet": v["desc"],
              "source_name": f"قناة {v['channel_name']}",
              "platform": "يوتيوب",
              "pub_date": pub_str,
              "pub_timestamp": pub_ts,
              "image_url": f"https://i.ytimg.com/vi/{v['vid']}/hqdefault.jpg",
          })
    except Exception:
      pass

  return items


def _multi_engine_social_search(
    platform_label: str,
    site_domains: list,
    keywords_input: str,
    search_period: str = "آخر 7 أيام",
    progress_cb=None,
):
  items = []
  seen_urls = set()
  queries = build_search_queries(keywords_input)[:3]
  p_cfg = get_period_config(search_period)
  when_tag = p_cfg["gnews"]
  ddg_tl = p_cfg["ddg"]
  max_age = p_cfg["sec"]
  now_ts = time.time()

  for idx, q in enumerate(queries):
    if is_stop_requested():
      break
    if progress_cb:
      progress_cb(
          (idx + 1) / max(1, len(queries) + 2),
          f"مسح {platform_label}: {q}",
      )

    for d in site_domains[:2]:
      if is_stop_requested():
        break
      site_q = f"site:{d} {q}"
      for bing_base in [
          "https://www.bing.com/search?q=",
          "https://www.bing.com/news/search?q=",
      ]:
        bing_rss = (
            f"{bing_base}{urllib.parse.quote(site_q)}"
            "&format=rss&adlt=strict&cc=MA&setlang=ar"
        )
        try:
          r = requests.get(bing_rss, headers=DEFAULT_HEADERS, timeout=9)
          if r.status_code == 200 and b"<item>" in r.content:
            for entry in parse_rss_xml(
                r.content,
                platform_label,
                default_source=platform_label,
                fallback_offset=3600,
                max_age_sec=max_age,
            ):
              if entry["url"] not in seen_urls and is_strictly_judicial_and_clean(
                  entry["title"],
                  entry["raw_snippet"],
                  entry["url"],
                  keywords_input,
              ):
                seen_urls.add(entry["url"])
                items.append(entry)
        except Exception:
          pass

    if DDGS is not None and not is_stop_requested():
      for d in site_domains[:2]:
        try:
          with DDGS() as ddgs:
            ddg_q = f"site:{d} {q}"
            for res in ddgs.text(
                ddg_q,
                region="xa-ar",
                safesearch="strict",
                timelimit=ddg_tl,
                max_results=10,
            ):
              href = clean_social_post_url(
                  (res.get("href") or res.get("url") or "").strip()
              )
              title = clean_html_text(res.get("title") or "")
              body = clean_html_text(res.get("body") or "")
              if not href or href in seen_urls:
                continue
              if not any(dom in href.lower() for dom in site_domains):
                continue
              if platform_label == "فيسبوك" and not is_direct_social_post_url(
                  href, "فيسبوك", allow_post_search=False
              ):
                href = resolve_direct_facebook_post_url(body, title)
              if not href or href in seen_urls:
                continue
              if not is_strictly_judicial_and_clean(
                  title, body, href, keywords_input
              ):
                continue
              pub_str, pub_ts = extract_date_from_url_or_text(
                  href, body, "", fallback_offset_sec=3600
              )
              if max_age > 0 and (now_ts - pub_ts) > max_age:
                continue
              seen_urls.add(href)
              items.append({
                  "title": title or body[:95],
                  "url": href,
                  "raw_snippet": body or title,
                  "source_name": platform_label,
                  "platform": platform_label,
                  "pub_date": pub_str,
                  "pub_timestamp": pub_ts,
                  "image_url": extract_thumbnail_for_item(
                      href, "", platform_label
                  ),
              })
        except Exception:
          pass

  if not is_stop_requested():
    if progress_cb:
      progress_cb(
          0.88, f"جلب المنشورات القضائية الموثوقة على {platform_label}..."
      )
    platform_simple_queries = {
        "فيسبوك": [
            f"المجلس الأعلى للسلطة القضائية فيسبوك المغرب when:{when_tag}",
            f"رئاسة النيابة العامة فيسبوك المغرب when:{when_tag}",
            f"القضاء بالمغرب فيسبوك when:{when_tag}",
            f"محكمة النقض المغرب فيسبوك when:{when_tag}",
            f"وزارة العدل المغرب فايسبوك when:{when_tag}",
        ],
        "إكس": [
            f"المجلس الأعلى للسلطة القضائية إكس المغرب when:{when_tag}",
            f"القضاء بالمغرب تغريدة when:{when_tag}",
            f"رئاسة النيابة العامة المغرب تويتر when:{when_tag}",
            f"العدالة بالمغرب منصة إكس when:{when_tag}",
            f"محكمة النقض المغرب تويتر when:{when_tag}",
        ],
        "أخرى": [
            f"المجلس الأعلى للسلطة القضائية تيك توك المغرب when:{when_tag}",
            f"القضاء بالمغرب إنستغرام when:{when_tag}",
            f"المجلس الأعلى للسلطة القضائية لينكدإن when:{when_tag}",
            f"رئاسة النيابة العامة المغرب مواقع التواصل when:{when_tag}",
        ],
    }
    social_g_queries = platform_simple_queries.get(platform_label, [])
    if keywords_input.strip():
      kw_clean = keywords_input.strip()
      if platform_label == "فيسبوك":
        social_g_queries = [
            f"{kw_clean} القضاء فيسبوك المغرب when:{when_tag}",
            f"{kw_clean} العدالة فايسبوك المغرب when:{when_tag}",
        ]
      elif platform_label == "إكس":
        social_g_queries = [
            f"{kw_clean} القضاء تغريدة المغرب when:{when_tag}",
            f"{kw_clean} العدالة منصة إكس المغرب when:{when_tag}",
        ]
      else:
        social_g_queries = [
            f"{kw_clean} القضاء تيك توك المغرب when:{when_tag}",
            f"{kw_clean} القضاء إنستغرام المغرب when:{when_tag}",
        ]

    plat_tag_slug = {"فيسبوك": "fb", "إكس": "x", "أخرى": "other"}.get(
        platform_label, "soc"
    )
    for sq in social_g_queries:
      if is_stop_requested():
        break
      sq_clean = re.sub(r"\s+when:\S+", "", sq).strip()
      bing_social_url = (
          "https://www.bing.com/news/search?q="
          f"{urllib.parse.quote(sq_clean)}&format=rss&adlt=strict&qft=sortbydate%3d%221%22"
      )
      try:
        r = requests.get(bing_social_url, headers=LIVE_FETCH_HEADERS, timeout=7)
        if r.status_code == 200:
          for entry in parse_rss_xml(
              r.content,
              platform_label,
              fallback_offset=3600,
              max_age_sec=max_age,
          ):
            tagged_url = f"{entry['url']}#plat={plat_tag_slug}"
            if (
                tagged_url not in seen_urls
                and is_strictly_judicial_and_clean(
                    entry["title"],
                    entry["raw_snippet"],
                    entry["url"],
                    keywords_input,
                )
            ):
              entry["url"] = tagged_url
              entry["platform"] = platform_label
              seen_urls.add(tagged_url)
              items.append(entry)
      except Exception:
        pass

  return items


def _extract_fb_page_label_from_entry(url: str, title: str) -> str:
  """استخراج اسم صفحة فيسبوك الناشرة من العنوان أو الرابط لعرضه بوضوح على البطاقة."""
  t_clean = _clean_social_page_title(title)
  if " - " in t_clean:
    first_part = t_clean.split(" - ")[0].strip()
    if 3 <= len(first_part) <= 42:
      return f"فيسبوك • {first_part}"
  try:
    parsed = urllib.parse.urlparse(clean_social_post_url(url))
    parts = [urllib.parse.unquote(p).strip() for p in parsed.path.strip("/").split("/") if p.strip()]
    if parts and parts[0].lower() not in GENERIC_SOCIAL_SEGMENTS and not parts[0].isdigit():
      return f"فيسبوك • {parts[0]}"
    if len(parts) >= 2 and parts[0].lower() in ("p", "people", "pages"):
      p_lbl = re.sub(r"-\d{8,}$", "", parts[1]).replace("-", " ").strip()
      if p_lbl:
        return f"فيسبوك • {p_lbl[:35]}"
  except Exception:
    pass
  return "فيسبوك"


MOROCCAN_JUDICIAL_AND_PRESS_FB_PAGES = [
    ("pmpmaroc", "فيسبوك • رئاسة النيابة العامة"),
    ("Hespress", "فيسبوك • هسبريس"),
    ("al3omk", "فيسبوك • العمق المغربي"),
    ("alyaoum24", "فيسبوك • اليوم 24"),
    ("madar21com", "فيسبوك • مدار 21"),
    ("alayam24", "فيسبوك • الأيام 24"),
    ("goudmag", "فيسبوك • كود"),
    ("akhbarona.page", "فيسبوك • أخبارنا"),
    ("rue20.ma", "فيسبوك • زنقة 20"),
]


def scrape_facebook_platform(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
):
  """محرك رصد شامل لمنصة فيسبوك يجمع بين الفحص المباشر للخط الزمني لصفحات القضاء والصحافة المغربية على فيسبوك والبحث المتعدد المحركات."""
  items = []
  seen_urls = set()
  p_cfg = get_period_config(search_period)
  max_age = p_cfg["sec"]
  now_ts = time.time()

  chrome_doc_headers = dict(DEFAULT_HEADERS)
  chrome_doc_headers.update({
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "Sec-Fetch-Dest": "document",
      "Sec-Fetch-Mode": "navigate",
      "Sec-Fetch-Site": "none",
      "Upgrade-Insecure-Requests": "1",
  })

  # 1) الفحص المباشر للخط الزمني لصفحات المؤسسات القضائية والصحف المغربية الكبرى على فيسبوك (يعمل حتى لو حجبت محركات البحث site:facebook.com)
  for p_idx, (fb_handle, fb_badge) in enumerate(MOROCCAN_JUDICIAL_AND_PRESS_FB_PAGES):
    if is_stop_requested():
      break
    if progress_cb:
      progress_cb(
          min(0.55, (p_idx + 1) / max(1, len(MOROCCAN_JUDICIAL_AND_PRESS_FB_PAGES) * 2)),
          f"فحص منشورات {fb_badge} الحية...",
      )
    page_u = f"https://www.facebook.com/{fb_handle}"
    is_pure_judicial_page = fb_handle == "pmpmaroc"

    # أ) فحص أداة الخط الزمني لفيسبوك (BigPipe plugin)
    plugin_posts = _scrape_facebook_plugin_timeline(
        page_u,
        {},
        fb_badge,
        "",
        keywords_input,
        handle=fb_handle,
        page_id="",
    )
    # ب) فحص كود Comet SSR JSON المباشر للصفحة
    try:
      rc = requests.get(
          page_u,
          headers=chrome_doc_headers,
          cookies={"locale": "ar_AR"},
          timeout=7,
      )
      if rc.status_code == 200 and rc.text and len(rc.text) > 15000:
        plugin_posts.extend(
            _extract_facebook_posts_from_raw_html(
                rc.text,
                page_u,
                fb_handle,
                "",
                {},
                fb_badge,
                "",
                keywords_input,
                page_official_name=fb_badge.replace("فيسبوك • ", ""),
            )
        )
    except Exception:
      pass

    for p in plugin_posts:
      u_p = clean_social_post_url(p.get("url", ""))
      if not u_p or u_p in seen_urls or not is_direct_social_post_url(u_p, "فيسبوك"):
        continue
      # إذا كانت صفحة صحفية عامة، نشترط أن يكون المنشور قضائياً؛ أما صفحة رئاسة النيابة العامة فجميع منشوراتها قضائية
      if not is_strictly_judicial_and_clean(
          p.get("title", ""),
          p.get("raw_snippet", ""),
          u_p,
          keywords_input,
          is_target=is_pure_judicial_page and not bool(keywords_input.strip()),
      ):
        continue
      seen_urls.add(u_p)
      p["url"] = f"{u_p}#plat=fb"
      p["platform"] = "فيسبوك"
      p["source_name"] = fb_badge
      items.append(p)

  # 2) البحث العميق في منشورات وفيديوهات فيسبوك عبر محركات البحث المتوازية
  if keywords_input and keywords_input.strip():
    custom_kws = [k.strip() for k in re.split(r"[,،\n]+", keywords_input) if k.strip()]
    fb_queries = []
    for kw in custom_kws[:4]:
      fb_queries.append(f'site:facebook.com "{kw}" القضاء المغرب')
      fb_queries.append(f'facebook.com "{kw}" المحكمة OR النيابة العامة المغرب')
  else:
    fb_queries = [
        'site:facebook.com "المجلس الأعلى للسلطة القضائية"',
        'site:facebook.com "رئاسة النيابة العامة" المغرب',
        'site:facebook.com "محكمة النقض" المغرب',
        'site:facebook.com "الوكيل العام للملك" OR "وكيل الملك" المغرب',
        'facebook.com/posts "القضاء" OR "النيابة العامة" المغرب',
        'facebook.com/videos "القضاء" OR "المجلس الأعلى للسلطة القضائية" المغرب',
    ]

  total_q = len(fb_queries)
  for idx, fq in enumerate(fb_queries):
    if is_stop_requested():
      break
    if progress_cb:
      progress_cb(
          min(0.92, 0.55 + 0.37 * ((idx + 1) / max(1, total_q))),
          f"مسح منشورات وفيديوهات فيسبوك القضائية ({idx + 1}/{total_q})...",
      )

    search_results = _multi_engine_web_search(
        fq, platform="فيسبوك", default_source="فيسبوك", max_results=16
    )
    for entry in search_results:
      if is_stop_requested():
        break
      raw_u = clean_social_post_url(entry.get("url", ""))
      if not raw_u or ("facebook.com" not in raw_u.lower() and "fb.watch" not in raw_u.lower()):
        continue

      raw_snip = _strip_fb_sidebar_noise(entry.get("raw_snippet", ""))
      raw_title = _strip_fb_sidebar_noise(entry.get("title", ""))

      if not is_direct_social_post_url(raw_u, "فيسبوك"):
        resolved_u = resolve_direct_facebook_post_url(raw_snip, raw_title)
        if resolved_u and is_direct_social_post_url(resolved_u, "فيسبوك"):
          raw_u = resolved_u
        else:
          continue

      if raw_u in seen_urls:
        continue

      if len(items) < 14:
        is_ok, og_body, og_img, final_u = _verify_and_enrich_fb_post_url(raw_u)
        if not is_ok:
          continue
        if og_body and len(og_body) >= 20:
          raw_snip = og_body
        if og_img and not entry.get("image_url"):
          entry["image_url"] = og_img
        raw_u = final_u

      display_title = raw_snip[:115] + ("..." if len(raw_snip) > 115 else "") if len(raw_snip) >= 25 else _clean_social_page_title(raw_title)
      if not display_title or len(display_title) < 12:
        continue

      if not is_strictly_judicial_and_clean(
          display_title, raw_snip, raw_u, keywords_input, is_target=False
      ):
        continue

      pub_str, pub_ts = extract_date_from_url_or_text(
          raw_u, raw_snip, entry.get("pub_date", ""), fallback_offset_sec=2400
      )
      if max_age > 0 and (now_ts - pub_ts) > max(max_age, 7 * 86400):
        continue

      src_lbl = _extract_fb_page_label_from_entry(raw_u, raw_title)
      seen_urls.add(raw_u)
      items.append({
          "title": display_title,
          "url": f"{raw_u}#plat=fb",
          "raw_snippet": raw_snip or display_title,
          "source_name": src_lbl,
          "platform": "فيسبوك",
          "pub_date": pub_str,
          "pub_timestamp": pub_ts,
          "image_url": entry.get("image_url", ""),
      })

  # 3) استكمال الرصد من التغطيات القضائية الموثوقة لمنشورات فيسبوك
  if len(items) < 8 and not is_stop_requested():
    extra_social = _multi_engine_social_search(
        "فيسبوك", ["facebook.com"], keywords_input, search_period, progress_cb=None
    )
    for ex in extra_social:
      u_ex = clean_social_post_url(ex.get("url", ""))
      if u_ex and u_ex not in seen_urls:
        seen_urls.add(u_ex)
        items.append(ex)

  return items


def scrape_x_platform(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
):
  return _multi_engine_social_search(
      "إكس",
      ["x.com", "twitter.com"],
      keywords_input,
      search_period,
      progress_cb,
  )


def scrape_other_platforms(
    keywords_input: str, search_period: str = "آخر 7 أيام", progress_cb=None
):
  return _multi_engine_social_search(
      "أخرى",
      ["tiktok.com", "instagram.com", "linkedin.com"],
      keywords_input,
      search_period,
      progress_cb,
  )


# =====================================================================
# 9. محرك الرصد المخصص الدقيق والمقيد حصرياً بالقناة أو الصفحة المضافة
# =====================================================================
def _tag_custom_target_item(item: dict, t_info: dict, source_badge: str) -> dict:
  """إلحاق وسم الرابط المخصص بمعرف الرابط المباشر للمنشور لضمان حفظه واسترجاعه في تبويب المخصص بنسبة 100%."""
  u_clean = clean_social_post_url(item.get("url", ""))
  t_tag = t_info.get("target_tag", "")
  item["url"] = f"{u_clean}{t_tag}"
  item["source_name"] = source_badge
  item["platform"] = t_info.get("platform", item.get("platform", "الصحف"))
  item["is_custom_target"] = 1
  item["_verified_target_owner"] = True
  return item


def _multi_engine_web_search(
    query: str,
    platform: str = "فيسبوك",
    default_source: str = "",
    max_results: int = 18,
) -> list:
  """بحث فائق الكفاءة عبر 5 محركات متوازية (Bing HTML, Yahoo HTML, DuckDuckGo POST/Lite, Bing RSS, DDGS) لجلب منشورات فيسبوك والمنصات بدقة."""
  collected = []
  seen_u = set()
  bad_boiler = [
      "قم بتسجيل الدخول إلى فيسبوك",
      "لبدء المشاركة والتواصل مع أصدقائك",
      "log in to facebook to start sharing",
      "log in or sign up to view",
  ]

  def _add_candidate(raw_href: str, raw_title: str, raw_body: str, raw_date: str = ""):
    u = clean_social_post_url(raw_href)
    if not u or u in seen_u or not u.startswith("http"):
      return
    if any(skip_d in u.lower() for skip_d in ["bing.com/ck/", "yahoo.com/search", "duckduckgo.com"]):
      return
    t_txt = _strip_fb_sidebar_noise(raw_title)
    b_txt = _strip_fb_sidebar_noise(raw_body)
    if any(bb in b_txt.lower() for bb in bad_boiler):
      b_txt = ""
    if not t_txt and not b_txt:
      return
    pub_str, pub_ts = extract_date_from_url_or_text(
        u, f"{t_txt} {b_txt}", raw_date, fallback_offset_sec=3600
    )
    seen_u.add(u)
    collected.append({
        "title": t_txt or b_txt[:110],
        "url": u,
        "raw_snippet": b_txt or t_txt,
        "source_name": default_source or platform,
        "platform": platform,
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": extract_thumbnail_for_item(u, "", platform),
    })

  # 1) محرك Bing Web Search HTML المباشر (الأقوى في فهرسة صفحات ومنشورات فيسبوك العربية والمغربية)
  bing_html_url = f"https://www.bing.com/search?q={urllib.parse.quote(query)}&count={max_results}&setlang=ar&cc=MA"
  try:
    rb_html = requests.get(bing_html_url, headers=DEFAULT_HEADERS, timeout=8)
    if rb_html.status_code == 200 and rb_html.text and BeautifulSoup is not None:
      soup_b = BeautifulSoup(rb_html.text, "html.parser")
      for li_el in soup_b.select("li.b_algo, div.b_algo"):
        a_el = li_el.select_one("h2 a[href], a[href]")
        if not a_el:
          continue
        href = a_el.get("href", "").strip()
        title_txt = clean_display_text(a_el.get_text(" ", strip=True))
        snip_el = li_el.select_one("div.b_caption p, p.b_lineclamp2, p.b_lineclamp3, p.b_lineclamp4, .b_caption")
        snip_txt = (
            clean_display_text(snip_el.get_text(" ", strip=True))
            if snip_el
            else ""
        )
        _add_candidate(href, title_txt, snip_txt)
  except Exception:
    pass

  # 2) محرك Yahoo Search HTML (موسع ليدعم جميع قوالب Yahoo الحديثة)
  yahoo_url = f"https://search.yahoo.com/search?p={urllib.parse.quote(query)}&n={max_results}"
  try:
    ry = requests.get(yahoo_url, headers=DEFAULT_HEADERS, timeout=8)
    if ry.status_code == 200 and ry.text and BeautifulSoup is not None:
      soup_y = BeautifulSoup(ry.text, "html.parser")
      for algo in soup_y.select("div.algo, div.dd.algo, li div.algo-sr, div.Sr"):
        a_el = algo.select_one("h3 a[href], div.compTitle a[href], a.ac-algo[href], a[href]")
        if not a_el:
          continue
        href = a_el.get("href", "").strip()
        title_txt = clean_display_text(a_el.get_text(" ", strip=True))
        snip_el = algo.select_one("div.compText, p, span.fc-falcon")
        snip_txt = (
            clean_display_text(snip_el.get_text(" ", strip=True))
            if snip_el
            else ""
        )
        _add_candidate(href, title_txt, snip_txt)
  except Exception:
    pass

  # 3) محرك DuckDuckGo HTML عبر طلب POST (يتجاوز حظر الـ 202 الذي يحدث مع طلبات GET على السحابة)
  ddg_post_headers = dict(DEFAULT_HEADERS)
  ddg_post_headers.update({
      "Referer": "https://html.duckduckgo.com/",
      "Origin": "https://html.duckduckgo.com",
      "Content-Type": "application/x-www-form-urlencoded",
  })
  try:
    rd = requests.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query, "kl": "xa-ar"},
        headers=ddg_post_headers,
        timeout=8,
    )
    if rd.status_code == 200 and rd.text and BeautifulSoup is not None:
      soup_d = BeautifulSoup(rd.text, "html.parser")
      for res_box in soup_d.select("div.result, div.web-result, div.results_links"):
        a_el = res_box.select_one("a.result__a[href], h2 a[href]")
        if not a_el:
          continue
        href = a_el.get("href", "").strip()
        title_txt = clean_display_text(a_el.get_text(" ", strip=True))
        snip_el = res_box.select_one(".result__snippet, a.result__snippet")
        snip_txt = (
            clean_display_text(snip_el.get_text(" ", strip=True))
            if snip_el
            else ""
        )
        _add_candidate(href, title_txt, snip_txt)
  except Exception:
    pass

  # 4) محرك Bing Search RSS & Bing News RSS
  for bing_base in [
      "https://www.bing.com/search?q=",
      "https://www.bing.com/news/search?q=",
  ]:
    bing_u = (
        f"{bing_base}{urllib.parse.quote(query)}"
        "&format=rss&adlt=strict&cc=MA&setlang=ar"
    )
    try:
      rb = requests.get(bing_u, headers=DEFAULT_HEADERS, timeout=7)
      if rb.status_code == 200 and b"<item>" in rb.content:
        for entry in parse_rss_xml(
            rb.content,
            platform,
            default_source=default_source or platform,
            fallback_offset=3600,
            max_age_sec=0,
        ):
          u_e = clean_social_post_url(entry.get("url", ""))
          if u_e and u_e not in seen_u:
            seen_u.add(u_e)
            entry["url"] = u_e
            collected.append(entry)
    except Exception:
      pass

  # 5) مكتبة DDGS الاحتياطية
  if DDGS is not None and len(collected) < max_results:
    try:
      with DDGS() as ddgs:
        for res in ddgs.text(
            query,
            region="wt-wt",
            safesearch="strict",
            timelimit=None,
            max_results=max_results,
        ):
          _add_candidate(
              res.get("href") or res.get("url") or "",
              res.get("title") or "",
              res.get("body") or "",
          )
    except Exception:
      pass

  return collected


def _resolve_youtube_channel_via_innertube(channel_url: str) -> tuple:
  """استخدام واجهة YouTube InnerTube الرسمية (resolve_url) لتحويل أي رابط قناة (@handle أو /c/) إلى معرف القناة الدقيق UC... فوراً."""
  api_url = "https://www.youtube.com/youtubei/v1/navigation/resolve_url?prettyPrint=false"
  payload = {
      "context": {
          "client": {
              "clientName": "WEB",
              "clientVersion": "2.20240726.00.00",
              "hl": "ar",
              "gl": "MA",
          }
      },
      "url": channel_url,
  }
  headers = dict(DEFAULT_HEADERS)
  headers["Content-Type"] = "application/json"
  try:
    r = requests.post(
        api_url, json=payload, headers=headers, cookies=YT_BYPASS_COOKIES, timeout=8
    )
    if r.status_code == 200 and r.text:
      m_id = re.search(r'"browseId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"', r.text)
      if m_id:
        return m_id.group(1), ""
  except Exception:
    pass
  return "", ""


def _browse_youtube_channel_via_innertube(
    cid: str, channel_title: str = "YouTube"
) -> tuple:
  """جلب أحدث الفيديوهات والـ Shorts مباشرة من واجهة YouTube InnerTube (browse) لتجاوز عدم الأرشفة وجدران الكوكيز."""
  api_url = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
  headers = dict(DEFAULT_HEADERS)
  headers["Content-Type"] = "application/json"
  videos = []
  detected_title = channel_title

  # EgZ2aWRlb3PyBgQKAjoA = تبويب الفيديوهات مرتبة من الأحدث، EgZzaG9ydHPyBgUKA5oBAA%3D%3D = تبويب Shorts
  for tab_params in ["EgZ2aWRlb3PyBgQKAjoA", "EgZzaG9ydHPyBgUKA5oBAA==", "EgdzdHJlYW1z8gYECgJ6AA=="]:
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240726.00.00",
                "hl": "ar",
                "gl": "MA",
            }
        },
        "browseId": cid,
        "params": tab_params,
    }
    try:
      r = requests.post(
          api_url,
          json=payload,
          headers=headers,
          cookies=YT_BYPASS_COOKIES,
          timeout=9,
      )
      if r.status_code == 200 and r.text:
        m_t = re.search(
            r'"channelMetadataRenderer"\s*:\s*\{[^{}]*"title"\s*:\s*"((?:[^"\\]|\\.)*)"',
            r.text,
        )
        if m_t:
          cand_t = decode_js_escaped_text(m_t.group(1))
          if cand_t:
            detected_title = cand_t
        v_list = _extract_yt_renderers_from_html(r.text, detected_title)
        videos.extend(v_list)
    except Exception:
      pass
  return videos, detected_title


def _verify_youtube_video_owner(
    video_url: str, handle: str = "", cid: str = "", channel_title: str = ""
) -> tuple:
  """التحقق عبر YouTube oEmbed الرسمي من أن الفيديو مرفوع فعلياً من القناة المطلوبة وليس من قناة أخرى."""
  oembed_u = f"https://www.youtube.com/oembed?url={urllib.parse.quote(video_url)}&format=json"
  try:
    r = requests.get(oembed_u, headers=DEFAULT_HEADERS, timeout=5)
    if r.status_code == 200:
      data = r.json()
      author_name = clean_display_text(data.get("author_name") or "")
      author_url = urllib.parse.unquote(str(data.get("author_url") or "")).lower()
      v_title = clean_display_text(data.get("title") or "")

      if handle and f"@{handle.lower().lstrip('@')}" in author_url:
        return True, v_title, author_name
      if handle and f"/{handle.lower().lstrip('@')}" in author_url:
        return True, v_title, author_name
      if cid and cid.lower() in author_url:
        return True, v_title, author_name
      if (
          channel_title
          and channel_title.lower() != "youtube"
          and not channel_title.startswith("@")
          and channel_title.lower() in author_name.lower()
      ):
        return True, v_title, author_name
      return False, v_title, author_name
  except Exception:
    pass
  return False, "", ""


def _does_yt_video_belong_to_channel(
    v: dict, handle: str = "", cid: str = "", channel_title: str = ""
) -> bool:
  """التحقق من أن الفيديو المستخرج من بحث يوتيوب الحي يعود للقناة المطلوبة حصراً."""
  v_cid = (v.get("owner_id") or "").strip().lower()
  v_handle = (v.get("owner_handle") or "").strip().lower().lstrip("@")
  v_ch_name = (v.get("channel_name") or "").strip().lower()

  t_cid = (cid or "").strip().lower()
  t_handle = (handle or "").strip().lower().lstrip("@")
  t_title = (channel_title or "").strip().lower().lstrip("@")

  if t_cid and v_cid:
    return v_cid == t_cid
  if t_handle and v_handle:
    if v_handle == t_handle or t_handle in v_handle or v_handle in t_handle:
      return True
  if t_handle and len(t_handle) >= 3 and t_handle in v_ch_name:
    return True
  if t_title and t_title != "youtube" and len(t_title) >= 3:
    if t_title in v_ch_name or v_ch_name in t_title:
      return True
    for part in re.split(r"[-|•–—:/()]+", t_title):
      p_clean = part.strip()
      if len(p_clean) >= 4 and p_clean in v_ch_name:
        return True
  return False


def _scrape_youtube_custom_channel(
    t_info: dict, t_kw: str, max_age_sec: int, seen_urls: set
) -> list:
  results = []
  all_channel_videos = []
  raw_u = t_info["raw_url"]
  cid = t_info.get("channel_id", "")
  handle = t_info.get("handle", "")
  name_hint = t_info.get("official_name_hint", "")
  is_name_target = bool(t_info.get("is_name_target", False))
  channel_title = name_hint or t_info.get("display_label", "YouTube")

  # إذا كان الرابط المضاف رابط فيديو يوتيوب مباشر، نرصده فوراً
  if not is_name_target:
    m_direct_v = re.search(
        r"(?:watch\?v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})", raw_u
    )
    if m_direct_v:
      vid_id = m_direct_v.group(1)
      v_url = f"https://www.youtube.com/watch?v={vid_id}"
      _, v_oembed_title, v_author = _verify_youtube_video_owner(v_url)
      _, p_body, _ = scrape_article_page_content_and_image(v_url)
      v_title = v_oembed_title or (
          p_body[:105] if p_body else f"فيديو يوتيوب ({vid_id})"
      )
      badge_lbl = f"🎯 {v_author or channel_title}"
      pub_str, pub_ts = extract_date_from_url_or_text(
          v_url, p_body, "", fallback_offset_sec=1800
      )
      entry = {
          "title": v_title,
          "url": v_url,
          "raw_snippet": p_body or v_title,
          "source_name": badge_lbl,
          "platform": "يوتيوب",
          "pub_date": pub_str,
          "pub_timestamp": pub_ts,
          "image_url": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
      }
      _tag_custom_target_item(entry, t_info, badge_lbl)
      return [entry]

  # مسار سريع أولي: إذا توفر معرف UC أو أمكن استخراجه بسرعة، نجلب خلاصة Atom RSS الرسمية فوراً (<0.5 ثانية)
  if not is_name_target:
    fast_cid = cid
    if not fast_cid:
      try:
        from scrapers.youtube_tracker import resolve_youtube_channel_id
        fast_cid, resolved_title = resolve_youtube_channel_id(raw_u)
        if fast_cid:
          cid = fast_cid
          if resolved_title and resolved_title.lower() != "youtube":
            channel_title = resolved_title
      except Exception:
        pass
    if fast_cid:
      try:
        from scrapers.youtube_tracker import fetch_channel_rss_videos
        rss_vids = fetch_channel_rss_videos(fast_cid, keyword_filter=t_kw)
        if rss_vids:
          fast_results = []
          for rv in rss_vids[:12]:
            u_rv = clean_social_post_url(rv.get("url", ""))
            if not u_rv or u_rv in seen_urls:
              continue
            seen_urls.add(u_rv)
            ch_lbl = rv.get("source_name") or channel_title
            badge = f"🎯 {ch_lbl}"
            entry = {
                "title": rv.get("title", ""),
                "url": u_rv,
                "raw_snippet": rv.get("raw_snippet", rv.get("title", "")),
                "summary": rv.get("summary", ""),
                "source_name": badge,
                "platform": "يوتيوب",
                "pub_date": rv.get("pub_date", ""),
                "pub_timestamp": float(rv.get("pub_timestamp", time.time())),
                "image_url": rv.get("image_url", ""),
                "is_custom_target": 1,
            }
            _tag_custom_target_item(entry, t_info, badge)
            fast_results.append(entry)
          if fast_results:
            return fast_results
      except Exception:
        pass

  page_html = ""
  if not is_name_target:
    parsed_u = urllib.parse.urlparse(raw_u)
    clean_base_u = urllib.parse.urlunparse(
        ("https", "www.youtube.com", parsed_u.path.rstrip("/"), "", "", "")
    )
    if cid and not handle:
      videos_tab_url = f"https://www.youtube.com/channel/{cid}/videos"
    elif handle:
      h_prefix = (
          f"@{handle}"
          if not handle.startswith("@")
          and "/c/" not in clean_base_u
          and "/user/" not in clean_base_u
          else handle
      )
      if "/c/" in clean_base_u or "/user/" in clean_base_u:
        videos_tab_url = f"{clean_base_u}/videos"
      else:
        videos_tab_url = f"https://www.youtube.com/{h_prefix}/videos"
    else:
      videos_tab_url = (
          clean_base_u
          if any(
              clean_base_u.endswith(x)
              for x in ["/videos", "/streams", "/shorts"]
          )
          else f"{clean_base_u}/videos"
      )

    # 1) استخراج معرف القناة الدقيق UC عبر ترويسة facebookexternalhit المسموحة دائماً على خوادم السحابة
    if not cid:
      try:
        r_crawler = requests.get(
            clean_base_u, headers=FB_CRAWLER_HEADERS, timeout=8
        )
        if r_crawler.status_code == 200 and r_crawler.text:
          for c_pat in [
              r"feeds/videos\.xml\?channel_id=(UC[a-zA-Z0-9_-]{20,})",
              r"https://www\.youtube\.com/channel/(UC[a-zA-Z0-9_-]{20,})",
              r'"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
          ]:
            m_cid = re.search(c_pat, r_crawler.text[:45000])
            if m_cid:
              cid = m_cid.group(1)
              break
          m_og_t = re.search(
              r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
              r_crawler.text[:35000],
              re.IGNORECASE,
          )
          if m_og_t and m_og_t.group(1).strip():
            c_title = clean_display_text(m_og_t.group(1).strip())
            c_title = re.sub(
                r"\s*-\s*YouTube.*$", "", c_title, flags=re.IGNORECASE
            ).strip()
            if c_title and c_title.lower() != "youtube":
              channel_title = c_title
      except Exception:
        pass

    if not cid:
      cid, _ = _resolve_youtube_channel_via_innertube(clean_base_u)

    # 2) جلب صفحة فيديوهات القناة المباشرة
    for candidate_yt_url in [videos_tab_url, clean_base_u]:
      try:
        r = requests.get(
            candidate_yt_url,
            headers=DEFAULT_HEADERS,
            cookies=YT_BYPASS_COOKIES,
            timeout=10,
        )
        if r.status_code == 200 and r.text:
          page_html = r.text
          og_t = re.search(
              r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']',
              page_html,
              re.IGNORECASE,
          )
          if og_t and og_t.group(1).strip():
            cand_name = clean_display_text(og_t.group(1).strip())
            cand_name = re.sub(
                r"\s*-\s*YouTube.*$", "", cand_name, flags=re.IGNORECASE
            ).strip()
            if cand_name and cand_name.lower() != "youtube":
              channel_title = cand_name

          if not cid:
            for pat in [
                r"feeds/videos\.xml\?channel_id=(UC[a-zA-Z0-9_-]{20,})",
                r'"channelMetadataRenderer"\s*:\s*\{[^{}]*"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
                r'"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
                r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']https://www\.youtube\.com/channel/(UC[a-zA-Z0-9_-]{20,})["\']',
                r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']https://www\.youtube\.com/channel/(UC[a-zA-Z0-9_-]{20,})["\']',
                r'<meta[^>]+itemprop=["\']channelId["\'][^>]+content=["\'](UC[a-zA-Z0-9_-]{20,})["\']',
            ]:
              m_c = re.search(pat, page_html)
              if m_c:
                cid = m_c.group(1)
                break
          if (
              cid
              or '"videoRenderer"' in page_html
              or '"gridVideoRenderer"' in page_html
          ):
            break
      except Exception:
        pass

  # 3) البحث المباشر داخل يوتيوب باسم القناة أو معرفها لاستخراج معرف UC والفيديوهات الحية غير المؤرشفة
  live_search_videos = []
  search_ident = (
      name_hint
      or (f"@{handle}" if handle else "")
      or (channel_title if channel_title.lower() != "youtube" else "")
  )
  if search_ident and (not cid or is_name_target or not page_html):
    for sp_param in ["", "&sp=CAI%253D"]:
      q_yt_live = f"{search_ident} {t_kw}".strip() if sp_param else search_ident
      yt_search_u = (
          "https://www.youtube.com/results?search_query="
          f"{urllib.parse.quote(q_yt_live)}{sp_param}"
      )
      try:
        rs_yt = requests.get(
            yt_search_u,
            headers=DEFAULT_HEADERS,
            cookies=YT_BYPASS_COOKIES,
            timeout=10,
        )
        if rs_yt.status_code == 200 and rs_yt.text:
          if not cid:
            # استخراج معرف القناة من بطاقة القناة الرسمية channelRenderer في نتائج البحث
            m_ch_card = re.search(
                r'"channelRenderer"\s*:\s*\{.*?"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})".*?"title"\s*:\s*\{"simpleText"\s*:\s*"((?:[^"\\]|\\.)*)"',
                rs_yt.text[:60000],
            )
            if m_ch_card:
              cid = m_ch_card.group(1)
              det_t = decode_js_escaped_text(m_ch_card.group(2))
              if det_t:
                channel_title = det_t
            else:
              m_ch_simple = re.search(
                  r'"channelRenderer"\s*:\s*\{[^{}]*"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,})"',
                  rs_yt.text[:60000],
              )
              if m_ch_simple:
                cid = m_ch_simple.group(1)

          extracted_from_search = _extract_yt_renderers_from_html(
              rs_yt.text, channel_title
          )
          for v_cand in extracted_from_search:
            if _does_yt_video_belong_to_channel(
                v_cand, handle=handle, cid=cid, channel_title=channel_title
            ):
              if not cid and v_cand.get("owner_id"):
                cid = v_cand["owner_id"]
              if (
                  v_cand.get("channel_name")
                  and channel_title.lower() == "youtube"
              ):
                channel_title = v_cand["channel_name"]
              live_search_videos.append(v_cand)
      except Exception:
        pass

  now_ts = time.time()
  seen_channel_vids = set()

  # 4) الجلب الفوري من واجهة YouTube InnerTube Browse API الخاصة بالقناة
  if cid:
    innertube_vids, it_title = _browse_youtube_channel_via_innertube(
        cid, channel_title
    )
    if it_title and it_title.lower() != "youtube":
      channel_title = it_title
  else:
    innertube_vids = []

  source_badge = f"🎯 {channel_title}"

  # 5) الجلب من خلاصة XML الرسمية للقناة (تتحدث بالثانية فور رفع أي فيديو جديد دون انتظار أرشفة محركات البحث)
  if cid:
    xml_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
    try:
      rx = requests.get(xml_url, headers=DEFAULT_HEADERS, timeout=10)
      if rx.status_code == 200:
        for entry in parse_rss_xml(
            rx.content,
            "يوتيوب",
            default_source=source_badge,
            max_age_sec=0,
        ):
          u_clean_v = clean_social_post_url(entry.get("url", ""))
          if not is_direct_social_post_url(u_clean_v, "يوتيوب"):
            continue
          if not is_strictly_judicial_and_clean(
              entry["title"],
              entry["raw_snippet"],
              u_clean_v,
              t_kw,
              is_target=True,
          ):
            continue
          if u_clean_v not in seen_channel_vids:
            seen_channel_vids.add(u_clean_v)
            entry["url"] = u_clean_v
            _tag_custom_target_item(entry, t_info, source_badge)
            all_channel_videos.append(entry)
    except Exception:
      pass

  # 6) دمج الفيديوهات المستخرجة من InnerTube Browse ومن تبويب /videos ومن بحث يوتيوب الحي المفلتر بملكية القناة
  direct_renderers = list(innertube_vids)
  if page_html:
    direct_renderers.extend(
        _extract_yt_renderers_from_html(page_html, channel_title)
    )
  direct_renderers.extend(live_search_videos)

  for v in direct_renderers:
    v_url = f"https://www.youtube.com/watch?v={v['vid']}"
    if v_url in seen_channel_vids or not is_direct_social_post_url(
        v_url, "يوتيوب"
    ):
      continue
    if not is_strictly_judicial_and_clean(
        v["title"], v["desc"], v_url, t_kw, is_target=True
    ):
      continue
    pub_str, pub_ts = extract_date_from_url_or_text(
        v_url, v["desc"], v["pub_rel"], fallback_offset_sec=3600
    )
    v_badge = (
        f"🎯 {v['channel_name']}"
        if v.get("channel_name") and v["channel_name"] != "YouTube"
        else source_badge
    )
    entry = {
        "title": v["title"],
        "url": v_url,
        "raw_snippet": v["desc"],
        "source_name": v_badge,
        "platform": "يوتيوب",
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": f"https://i.ytimg.com/vi/{v['vid']}/hqdefault.jpg",
    }
    seen_channel_vids.add(v_url)
    _tag_custom_target_item(entry, t_info, v_badge)
    all_channel_videos.append(entry)

  # 6-ب) إذا حجب يوتيوب صفحة القناة على السحابة ولم يظهر معرف UC بعد، نستخرجه من أول فيديو موثق للقناة عبر oEmbed ثم نسحب خلاصة XML الرسمية الفورية
  if not cid and (handle or name_hint):
    yt_ident_probe = f"@{handle.lstrip('@')}" if handle else name_hint
    for probe_q in [f'site:youtube.com/watch "{yt_ident_probe}"', f'site:youtube.com "{yt_ident_probe}"']:
      if cid:
        break
      for cand_v in _multi_engine_web_search(probe_q, platform="يوتيوب", max_results=8):
        u_probe = clean_social_post_url(cand_v.get("url", ""))
        if not is_direct_social_post_url(u_probe, "يوتيوب"):
          continue
        is_own, _, real_auth = _verify_youtube_video_owner(
            u_probe, handle=handle, cid="", channel_title=channel_title
        )
        if is_own:
          if real_auth and real_auth.lower() != "youtube":
            channel_title = real_auth
            source_badge = f"🎯 {channel_title}"
          try:
            rv_page = requests.get(u_probe, headers=FB_CRAWLER_HEADERS, timeout=6)
            if rv_page.status_code == 200 and rv_page.text:
              m_vcid = re.search(
                  r'(?:itemprop=["\']channelId["\'][^>]+content=["\']|"channelId"\s*:\s*"|"externalChannelId"\s*:\s*")(UC[a-zA-Z0-9_-]{20,})',
                  rv_page.text[:65000],
              )
              if m_vcid:
                cid = m_vcid.group(1)
                break
          except Exception:
            pass
    if cid:
      xml_url_retry = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
      try:
        rx2 = requests.get(xml_url_retry, headers=DEFAULT_HEADERS, timeout=10)
        if rx2.status_code == 200:
          for entry in parse_rss_xml(
              rx2.content,
              "يوتيوب",
              default_source=source_badge,
              max_age_sec=0,
          ):
            u_clean_v = clean_social_post_url(entry.get("url", ""))
            if not is_direct_social_post_url(u_clean_v, "يوتيوب"):
              continue
            if not is_strictly_judicial_and_clean(
                entry["title"], entry["raw_snippet"], u_clean_v, t_kw, is_target=True
            ):
              continue
            if u_clean_v not in seen_channel_vids:
              seen_channel_vids.add(u_clean_v)
              entry["url"] = u_clean_v
              _tag_custom_target_item(entry, t_info, source_badge)
              all_channel_videos.append(entry)
      except Exception:
        pass

  # 7) احتياطي أخير عبر محركات البحث مقيد بتحقق oEmbed
  if not all_channel_videos and (handle or cid or name_hint):
    yt_ident = name_hint or (f"@{handle.lstrip('@')}" if handle else cid)
    q_web_yt = f'site:youtube.com "{yt_ident}" {t_kw}'.strip()
    for item_w in _multi_engine_web_search(
        q_web_yt,
        platform="يوتيوب",
        default_source=source_badge,
        max_results=10,
    ):
      u_w = clean_social_post_url(item_w.get("url", ""))
      if u_w in seen_channel_vids or not is_direct_social_post_url(
          u_w, "يوتيوب"
      ):
        continue
      is_owner, real_v_title, real_author = _verify_youtube_video_owner(
          u_w, handle=handle, cid=cid, channel_title=channel_title
      )
      if not is_owner:
        continue
      if real_v_title:
        item_w["title"] = real_v_title
      if not is_strictly_judicial_and_clean(
          item_w["title"], item_w["raw_snippet"], u_w, t_kw, is_target=True
      ):
        continue
      seen_channel_vids.add(u_w)
      _tag_custom_target_item(
          item_w, t_info, f"🎯 {real_author or channel_title}"
      )
      all_channel_videos.append(item_w)

  all_channel_videos.sort(
      key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True
  )

  in_window = [
      e
      for e in all_channel_videos
      if max_age_sec <= 0
      or (now_ts - float(e.get("pub_timestamp", 0))) <= max_age_sec
  ]
  chosen_list = in_window if in_window else all_channel_videos[:12]
  for entry in chosen_list:
    if entry["url"] not in seen_urls:
      seen_urls.add(entry["url"])
      results.append(entry)

  return results


def _scrape_website_custom_target(
    t_info: dict, t_kw: str, when_tag: str, max_age_sec: int, seen_urls: set
) -> list:
  results = []
  all_site_items = []
  raw_u = t_info["raw_url"]
  domain = t_info["domain"]
  parsed = urllib.parse.urlparse(raw_u)
  base_origin = f"{parsed.scheme}://{parsed.netloc}"
  source_badge = f"🎯 {domain}"
  now_ts = time.time()

  candidate_feeds = [
      f"{raw_u.rstrip('/')}/feed",
      f"{base_origin}/feed",
      f"{base_origin}/rss",
      f"{base_origin}/rss.xml",
      f"{base_origin}/?feed=rss2",
  ]
  if t_kw:
    candidate_feeds.insert(
        0, f"{base_origin}/?s={urllib.parse.quote(t_kw)}&feed=rss2"
    )

  for feed_url in candidate_feeds:
    if is_stop_requested():
      break
    try:
      rf = requests.get(feed_url, headers=DEFAULT_HEADERS, timeout=8)
      if rf.status_code == 200 and (
          b"<rss" in rf.content or b"<feed" in rf.content
      ):
        for entry in parse_rss_xml(
            rf.content,
            "الصحف",
            default_source=source_badge,
            max_age_sec=0,
        ):
          if domain not in entry["url"].lower():
            continue
          if entry["url"].rstrip("/") == raw_u.rstrip("/"):
            continue
          if not is_strictly_judicial_and_clean(
              entry["title"],
              entry["raw_snippet"],
              entry["url"],
              t_kw,
              is_target=True,
          ):
            continue
          _tag_custom_target_item(entry, t_info, source_badge)
          all_site_items.append(entry)
        if all_site_items:
          break
    except Exception:
      pass

  if BeautifulSoup is not None and len(all_site_items) < 5:
    try:
      rp = requests.get(raw_u, headers=DEFAULT_HEADERS, timeout=9)
      if rp is not None and rp.status_code == 200 and rp.text:
        soup = BeautifulSoup(rp.text, "html.parser")
        for a_tag in soup.select(
            "article a, h2 a, h3 a, .post-title a, .entry-title a, a"
        ):
          href = (a_tag.get("href") or "").strip()
          if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
          full_href = urllib.parse.urljoin(raw_u, href)
          if domain not in full_href.lower():
            continue
          if full_href.rstrip("/") == raw_u.rstrip("/"):
            continue
          title_txt = clean_display_text(a_tag.get_text(" ", strip=True))
          if len(title_txt) < 22:
            continue
          if not is_strictly_judicial_and_clean(
              title_txt, "", full_href, t_kw, is_target=True
          ):
            continue
          pub_str, pub_ts = extract_date_from_url_or_text(
              full_href, title_txt, "", fallback_offset_sec=3600
          )
          entry = {
              "title": title_txt,
              "url": full_href,
              "raw_snippet": title_txt,
              "source_name": source_badge,
              "platform": "الصحف",
              "pub_date": pub_str,
              "pub_timestamp": pub_ts,
              "image_url": "",
          }
          _tag_custom_target_item(entry, t_info, source_badge)
          all_site_items.append(entry)
          if len(all_site_items) >= 15:
            break
    except Exception:
      pass

  all_site_items.sort(
      key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True
  )
  in_window = [
      e
      for e in all_site_items
      if max_age_sec <= 0
      or (now_ts - float(e.get("pub_timestamp", 0))) <= max_age_sec
  ]
  chosen_list = in_window if in_window else all_site_items[:10]
  for entry in chosen_list:
    if entry["url"] not in seen_urls:
      seen_urls.add(entry["url"])
      results.append(entry)

  return results


def _unwrap_facebook_bigpipe_html(raw_html: str) -> str:
  """فك تعليقات BigPipe (<!-- ... -->) وسلاسل ServerJS (__html) في صفحات وأدوات فيسبوك لإظهار المنشورات الحية غير المؤرشفة."""
  if not raw_html:
    return ""
  expanded = raw_html.replace("<!--", "").replace("-->", "")
  extra_chunks = []
  for m_js in re.finditer(
      r'"__html"\s*:\s*"((?:[^"\\]|\\.)*)"', raw_html
  ):
    chunk_raw = m_js.group(1)
    try:
      decoded = json.loads(f'"{chunk_raw}"')
    except Exception:
      decoded = decode_js_escaped_text(chunk_raw)
    if decoded and ("_5pcr" in decoded or "userContent" in decoded or "story_fbid" in decoded or "/posts/" in decoded):
      extra_chunks.append(decoded)
  if extra_chunks:
    expanded = expanded + "\n" + "\n".join(extra_chunks)
  return expanded


def _extract_post_permalink_from_fb_box(
    box, canonical_fb_url: str, handle: str = "", page_id: str = ""
) -> str:
  """استخراج الرابط المباشر للمنشور بعينه من حاوية المنشور في فيسبوك دون توجيه المستخدم إلى الصفحة العامة."""
  for sel in ["a._5pcq[href]", "span.fsm a[href]", "a[href]"]:
    for a_el in box.select(sel):
      raw_h = (a_el.get("href") or "").strip()
      if not raw_h or raw_h.startswith("#") or raw_h.startswith("javascript:"):
        continue
      cand_u = clean_social_post_url(raw_h)
      if is_direct_social_post_url(cand_u, "فيسبوك") and _is_fb_post_owned_by_target(
          cand_u, handle=handle, page_id=page_id
      ):
        return cand_u

  ft_nodes = [box] + list(box.select("[data-ft]"))
  for node in ft_nodes:
    raw_ft = node.get("data-ft") if hasattr(node, "get") else None
    if not raw_ft:
      continue
    try:
      ft_json = json.loads(html.unescape(str(raw_ft)))
      post_id = str(
          ft_json.get("top_level_post_id")
          or ft_json.get("tl_objid")
          or ft_json.get("mf_story_key")
          or ""
      ).strip()
      owner_id = str(
          ft_json.get("page_id")
          or ft_json.get("content_owner_id_new")
          or page_id
          or ""
      ).strip()
      if post_id and len(post_id) >= 8:
        if handle and not handle.startswith("fb_") and not handle.isdigit():
          cand_u = f"https://www.facebook.com/{handle}/posts/{post_id}"
          if is_direct_social_post_url(cand_u, "فيسبوك"):
            return cand_u
        if owner_id:
          return f"https://www.facebook.com/permalink.php?story_fbid={post_id}&id={owner_id}"
    except Exception:
      m_pid = re.search(
          r'"(?:top_level_post_id|tl_objid|mf_story_key)"\s*:\s*"([^"]+)"',
          str(raw_ft),
      )
      m_oid = re.search(
          r'"(?:page_id|content_owner_id_new)"\s*:\s*"?(\d{6,})"?',
          str(raw_ft),
      )
      if m_pid:
        pid_val = m_pid.group(1).strip()
        oid_val = m_oid.group(1).strip() if m_oid else page_id
        if handle and not handle.startswith("fb_") and not handle.isdigit():
          return f"https://www.facebook.com/{handle}/posts/{pid_val}"
        if oid_val:
          return f"https://www.facebook.com/permalink.php?story_fbid={pid_val}&id={oid_val}"

  return ""


def _scrape_facebook_plugin_timeline(
    canonical_fb_url: str,
    t_info: dict,
    source_badge: str,
    page_avatar: str,
    t_kw: str,
    handle: str = "",
    page_id: str = "",
) -> list:
  """استخراج المنشورات الفورية غير المؤرشفة مباشرة من أداة الخط الزمني لفيسبوك (plugins/page.php) بعد فك تعليقات BigPipe."""
  posts = []
  seen_post_urls = set()

  candidate_hrefs = [canonical_fb_url]
  if handle and not handle.startswith("fb_") and not handle.isdigit():
    u_h = f"https://www.facebook.com/{handle}"
    if u_h not in candidate_hrefs:
      candidate_hrefs.append(u_h)
  if page_id and page_id.isdigit():
    u_pid = f"https://www.facebook.com/profile.php?id={page_id}"
    if u_pid not in candidate_hrefs:
      candidate_hrefs.append(u_pid)

  iframe_headers = dict(DEFAULT_HEADERS)
  iframe_headers.update({
      "Referer": "https://www.facebook.com/",
      "Sec-Fetch-Dest": "iframe",
      "Sec-Fetch-Mode": "navigate",
      "Sec-Fetch-Site": "same-origin",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
  })

  for target_href in candidate_hrefs[:2]:
    plugin_url = (
        "https://www.facebook.com/plugins/page.php?"
        f"href={urllib.parse.quote(target_href)}"
        "&tabs=timeline&width=500&height=800&small_header=false"
        "&adapt_container_width=true&hide_cover=false&show_facepile=false"
    )
    for hdr in (iframe_headers, FB_CRAWLER_HEADERS):
      try:
        r = requests.get(plugin_url, headers=hdr, timeout=10)
        if r.status_code != 200 or not r.text:
          continue

        unwrapped_doc = _unwrap_facebook_bigpipe_html(r.text)

        if BeautifulSoup is not None:
          soup = BeautifulSoup(unwrapped_doc, "html.parser")
          post_containers = soup.select("div._5pcr, div.userContentWrapper")
          if not post_containers:
            post_containers = soup.select(
                "div[data-ft*='top_level_post_id'], div[role='article']"
            )

          for idx, box in enumerate(post_containers[:15]):
            post_link = _extract_post_permalink_from_fb_box(
                box, target_href, handle=handle, page_id=page_id
            )
            if not post_link or not is_direct_social_post_url(post_link, "فيسبوك"):
              continue
            if not _is_fb_post_owned_by_target(
                post_link, handle=handle, page_id=page_id
            ):
              continue
            if post_link in seen_post_urls:
              continue

            text_el = box.select_one(
                "div._5pbx, div.userContent, div[data-ad-preview='message']"
            )
            if text_el:
              post_text = clean_display_text(text_el.get_text(" ", strip=True))
            else:
              p_tags = [
                  clean_display_text(p.get_text(" ", strip=True))
                  for p in box.select("p")
                  if len(clean_display_text(p.get_text(" ", strip=True))) >= 10
              ]
              post_text = (
                  " ".join(p_tags)
                  if p_tags
                  else clean_display_text(box.get_text(" ", strip=True))
              )

            post_text = re.sub(
                r"\b(?:عرض المزيد|See More|See more|عرض الترجمة)\b",
                "",
                post_text,
                flags=re.IGNORECASE,
            ).strip()

            if not post_text or len(post_text) < 12:
              continue
            if not is_strictly_judicial_and_clean(
                post_text, post_text, post_link, t_kw, is_target=True
            ):
              continue

            utime_el = box.select_one("abbr[data-utime], span[data-utime]")
            raw_utime = utime_el.get("data-utime", "") if utime_el else ""
            if not raw_utime and utime_el:
              raw_utime = clean_display_text(utime_el.get_text(" ", strip=True))

            post_img = page_avatar
            for img_el in box.select("img[src]"):
              s_img = html.unescape(img_el.get("src", "").strip())
              if (
                  s_img.startswith("http")
                  and "scontent" in s_img
                  and "p50x50" not in s_img
                  and "s50x50" not in s_img
              ):
                post_img = s_img
                break

            pub_str, pub_ts = extract_date_from_url_or_text(
                post_link,
                post_text,
                str(raw_utime),
                fallback_offset_sec=1800 + (idx * 600),
            )
            title_short = post_text[:110] + ("..." if len(post_text) > 110 else "")
            entry = {
                "title": title_short,
                "url": post_link,
                "raw_snippet": post_text,
                "source_name": source_badge,
                "platform": "فيسبوك",
                "pub_date": pub_str,
                "pub_timestamp": pub_ts,
                "image_url": post_img,
            }
            _tag_custom_target_item(entry, t_info, source_badge)
            seen_post_urls.add(post_link)
            posts.append(entry)

        if not posts:
          extra_posts = _extract_facebook_posts_from_raw_html(
              unwrapped_doc,
              target_href,
              handle,
              page_id,
              t_info,
              source_badge,
              page_avatar,
              t_kw,
          )
          for ep in extra_posts:
            u_ep = clean_social_post_url(ep["url"])
            if u_ep not in seen_post_urls:
              seen_post_urls.add(u_ep)
              posts.append(ep)

        if posts:
          return posts
      except Exception:
        pass
  return posts


def _strip_fb_sidebar_noise(text: str) -> str:
  """إزالة نصوص الشريط الجانبي لفيسبوك (مثل: More videos you may like / فيديوهات أخرى قد تعجبك) من الملخصات."""
  if not text:
    return ""
  t = clean_display_text(text)
  for marker in [
      "More videos you may like",
      "فيديوهات أخرى قد تعجبك",
      "مقاطع فيديو أخرى قد تعجبك",
      "Related Pages",
      "صفحات ذات صلة",
      "See more from",
      "عرض المزيد من",
  ]:
    pos = t.lower().find(marker.lower())
    if pos != -1:
      t = t[:pos].strip(" -–—·•|.")
  return t


def _verify_and_enrich_fb_post_url(
    post_u: str,
    page_avatar: str = "",
    handle: str = "",
    page_id: str = "",
    page_official_name: str = "",
) -> tuple:
  """فحص رابط المنشور عبر ترويسة facebookexternalhit مع التعامل الذكي مع جدار تسجيل الدخول على السحابة دون إسقاط المنشور."""
  try:
    rp = requests.get(post_u, headers=FB_CRAWLER_HEADERS, timeout=6)
    if rp.status_code != 200 or not rp.text:
      is_owned = _is_fb_post_owned_by_target(
          post_u, handle=handle, page_id=page_id, page_official_name=page_official_name
      )
      return is_owned, "", page_avatar, post_u
    p_html = rp.text[:45000]

    post_title_og = ""
    for t_pat in [
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
        r"<title>(.*?)</title>",
    ]:
      m_t = re.search(t_pat, p_html, re.IGNORECASE | re.DOTALL)
      if m_t:
        post_title_og = _strip_fb_sidebar_noise(m_t.group(1))
        break

    # نرفض فقط الروابط المعطوبة فعلياً (Page Not Found)، أما جدار تسجيل الدخول فيعني أن الرابط سليم ولكن فيسبوك يطلب الدخول من السيرفر
    not_found_titles = [
        "page not found",
        "الصفحة غير موجودة",
    ]
    if post_title_og and any(bt in post_title_og.lower() for bt in not_found_titles):
      return False, "", "", post_u

    is_login_wall = bool(
        (rp.url and "login" in rp.url.lower())
        or (
            post_title_og
            and any(
                lw in post_title_og.lower()
                for lw in [
                    "log in",
                    "login",
                    "تسجيل الدخول",
                    "قم بتسجيل الدخول",
                    "content isn't available",
                    "this content isn't available",
                    "المحتوى غير متوفر",
                ]
            )
        )
    )
    if is_login_wall:
      is_owned = _is_fb_post_owned_by_target(
          post_u, handle=handle, page_id=page_id, page_official_name=page_official_name
      )
      return is_owned, "", page_avatar, post_u

    m_og_u = re.search(
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
        p_html,
        re.IGNORECASE,
    )
    resolved_u = post_u
    if m_og_u:
      cand_og_u = clean_social_post_url(m_og_u.group(1))
      if cand_og_u and "login" not in cand_og_u.lower() and is_direct_social_post_url(cand_og_u, "فيسبوك"):
        resolved_u = cand_og_u

    if not _is_fb_post_owned_by_target(
        resolved_u,
        handle=handle,
        page_id=page_id,
        page_official_name=page_official_name,
        og_title=post_title_og,
    ):
      return False, "", "", resolved_u

    post_desc = ""
    for d_pat in [
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:description["\']',
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
    ]:
      m_d = re.search(d_pat, p_html, re.IGNORECASE)
      if m_d:
        d_txt = _strip_fb_sidebar_noise(m_d.group(1))
        if len(d_txt) >= 10:
          post_desc = d_txt
          break

    post_img = page_avatar
    for i_pat in [
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
    ]:
      m_i = re.search(i_pat, p_html, re.IGNORECASE)
      if m_i:
        post_img = html.unescape(m_i.group(1).strip())
        break

    final_body = post_desc or post_title_og
    if final_body and any(
        lw in final_body.lower()
        for lw in [
            "قم بتسجيل الدخول",
            "log in to facebook",
            "تسجيل الدخول إلى فيسبوك",
            "log in or sign up",
        ]
    ):
      final_body = ""

    return True, final_body, post_img, resolved_u
  except Exception:
    is_owned = _is_fb_post_owned_by_target(
        post_u, handle=handle, page_id=page_id, page_official_name=page_official_name
    )
    return is_owned, "", page_avatar, post_u


def _walk_comet_json_for_stories(node, collected_stories: list, depth: int = 0):
  """تجول عودي ذكي داخل شجرة JSON الخاصة بـ Facebook Comet SSR لاستخراج كائنات المنشورات والفيديوهات الحية بدقة 100%."""
  if depth > 28 or node is None:
    return
  if isinstance(node, list):
    for item in node:
      _walk_comet_json_for_stories(item, collected_stories, depth + 1)
    return
  if not isinstance(node, dict):
    return

  # التحقق مما إذا كانت العقدة الحالية تمثل منشوراً أو قصة (Story) في فيسبوك
  has_msg = isinstance(node.get("message"), dict) and bool(node["message"].get("text"))
  has_comet_sec = isinstance(node.get("comet_sections"), dict)
  has_story_urls = any(k in node for k in ("permalink_url", "wwwURL", "shareable_url"))
  if has_msg or has_comet_sec or has_story_urls:
    collected_stories.append(node)

  for k, val in node.items():
    if isinstance(val, (dict, list)):
      _walk_comet_json_for_stories(val, collected_stories, depth + 1)


def _extract_fields_from_story_dict(story_node: dict, handle: str = "", page_id: str = "") -> dict:
  """استخراج نص المنشور، الرابط المباشر، وقت النشر، والصورة المصغرة من عقدة Story في Comet JSON."""
  texts = []
  urls = []
  timestamps = []
  images = []
  post_ids = []

  def _scan_story(sub, d=0):
    if d > 14 or sub is None:
      return
    if isinstance(sub, list):
      for x in sub:
        _scan_story(x, d + 1)
      return
    if not isinstance(sub, dict):
      return

    for k, v in sub.items():
      if k in ("message", "savable_description", "title") and isinstance(v, dict):
        t_val = v.get("text")
        if isinstance(t_val, str) and len(t_val.strip()) >= 12:
          texts.append(clean_display_text(t_val))
      elif k in ("permalink_url", "wwwURL", "url", "shareable_url") and isinstance(v, str):
        u_cand = clean_social_post_url(v)
        if is_direct_social_post_url(u_cand, "فيسبوك"):
          urls.append(u_cand)
      elif k in ("creation_time", "publish_time") and isinstance(v, (int, float)):
        if 1500000000 < v < 2100000000:
          timestamps.append(int(v))
      elif k in ("post_id", "story_fbid", "top_level_post_id") and isinstance(v, (str, int)):
        s_v = str(v).strip()
        if s_v.startswith("pfbid") or (s_v.isdigit() and len(s_v) >= 8):
          post_ids.append(s_v)
      elif k == "id" and isinstance(v, str) and v.startswith("UzpfS"):
        try:
          dec = base64.b64decode(v + "===").decode("utf-8", errors="ignore")
          m_sp = re.search(r"S:_I(\d{6,}):(\d{8,}|pfbid[A-Za-z0-9]+)", dec)
          if m_sp:
            post_ids.append(m_sp.group(2))
        except Exception:
          pass
      elif k == "uri" and isinstance(v, str) and "scontent" in v:
        if not any(sz in v for sz in ("p50x50", "s50x50", "p32x32", "s32x32", "p40x40")):
          images.append(v)

      if isinstance(v, (dict, list)):
        _scan_story(v, d + 1)

  _scan_story(story_node)

  best_text = ""
  for t_cand in texts:
    if len(t_cand) > len(best_text):
      best_text = t_cand

  best_url = ""
  for u_cand in urls:
    if _is_fb_post_owned_by_target(u_cand, handle=handle, page_id=page_id):
      best_url = u_cand
      break

  if not best_url and post_ids:
    pid = post_ids[0]
    if handle and not handle.startswith("fb_") and not handle.isdigit():
      best_url = f"https://www.facebook.com/{handle}/posts/{pid}"
    elif page_id:
      best_url = f"https://www.facebook.com/permalink.php?story_fbid={pid}&id={page_id}"

  return {
      "text": best_text,
      "url": best_url,
      "timestamp": timestamps[0] if timestamps else 0,
      "image": images[0] if images else "",
  }


def _extract_comet_relay_posts_from_html(
    raw_html: str,
    handle: str,
    page_id: str,
    page_official_name: str,
    t_info: dict,
    source_badge: str,
    page_avatar: str,
    t_kw: str,
) -> list:
  """تحليل بيانات Comet Relay JSON المضمنة في كود صفحة فيسبوك الحديث (عبر تحليل شجرة JSON + التعبير النمطي المرن) لاستخراج المنشورات الحية."""
  if not raw_html:
    return []

  posts = []
  seen_u = set()

  # 1) التحليل الشجري الكامل لجميع كتل <script type="application/json"> في الصفحة
  for m_script in re.finditer(
      r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
      raw_html,
      re.DOTALL | re.IGNORECASE,
  ):
    s_txt = m_script.group(1).strip()
    if len(s_txt) < 100 or not any(
        k in s_txt for k in ("message", "comet_sections", "pfbid", "story_fbid", "creation_time", "UzpfS")
    ):
      continue
    try:
      data_json = json.loads(s_txt)
      story_nodes = []
      _walk_comet_json_for_stories(data_json, story_nodes)
      for s_node in story_nodes:
        info = _extract_fields_from_story_dict(s_node, handle=handle, page_id=page_id)
        p_txt = _strip_fb_sidebar_noise(info["text"])
        p_url = clean_social_post_url(info["url"])
        if not p_txt or len(p_txt) < 14 or not p_url or p_url in seen_u:
          continue
        if not is_direct_social_post_url(p_url, "فيسبوك"):
          continue
        if not _is_fb_post_owned_by_target(
            p_url, handle=handle, page_id=page_id, page_official_name=page_official_name
        ):
          continue
        if not is_strictly_judicial_and_clean(
            p_txt, p_txt, p_url, t_kw, is_target=bool(t_info)
        ):
          continue
        raw_ts = str(info["timestamp"]) if info["timestamp"] else ""
        pub_str, pub_ts = extract_date_from_url_or_text(
            p_url, p_txt, raw_ts, fallback_offset_sec=1800
        )
        entry = {
            "title": p_txt[:115] + ("..." if len(p_txt) > 115 else ""),
            "url": p_url,
            "raw_snippet": p_txt,
            "source_name": source_badge,
            "platform": "فيسبوك",
            "pub_date": pub_str,
            "pub_timestamp": pub_ts,
            "image_url": info["image"] or page_avatar,
        }
        if t_info:
          _tag_custom_target_item(entry, t_info, source_badge)
        seen_u.add(p_url)
        posts.append(entry)
    except Exception:
      pass

  # 2) مسح احتياطي مرن يدعم الكائنات المتداخلة داخل "message" (مثل ranges/entity) في النصوص الخام
  unescaped = raw_html.replace("\\/", "/")
  for m_msg in re.finditer(
      r'"(?:message|savable_description)"\s*:\s*\{[\s\S]{0,2500}?"text"\s*:\s*"((?:[^"\\]|\\.){15,})"',
      raw_html,
  ):
    msg_txt = _strip_fb_sidebar_noise(decode_js_escaped_text(m_msg.group(1)))
    if not msg_txt or len(msg_txt) < 15:
      continue
    start_pos = max(0, m_msg.start() - 4000)
    end_pos = min(len(raw_html), m_msg.end() + 5000)
    window = raw_html[start_pos:end_pos].replace("\\/", "/")

    post_u = ""
    for u_pat in [
        r'"(?:permalink_url|wwwURL|url)"\s*:\s*"(https://www\.facebook\.com/[^"]+?/(?:posts|videos|photos|reel)/[^"]+)"',
        r'"(?:permalink_url|wwwURL|url)"\s*:\s*"(https://www\.facebook\.com/(?:permalink\.php|story\.php|reel/|watch/\?v=)[^"]+)"',
        r'(https://www\.facebook\.com/[^"\s<>\\]+/posts/pfbid[A-Za-z0-9]+)',
    ]:
      m_u = re.search(u_pat, window)
      if m_u:
        cand_u = clean_social_post_url(decode_js_escaped_text(m_u.group(1)))
        if is_direct_social_post_url(cand_u, "فيسبوك") and _is_fb_post_owned_by_target(
            cand_u, handle=handle, page_id=page_id, page_official_name=page_official_name
        ):
          post_u = cand_u
          break

    if not post_u:
      m_fid = re.search(
          r'(?:"(?:post_id|top_level_post_id|story_fbid)"\s*:\s*"|(pfbid[A-Za-z0-9]{16,}))(pfbid[A-Za-z0-9]+|\d{11,})?',
          window,
      )
      if m_fid:
        fid = (m_fid.group(1) or m_fid.group(2) or "").strip()
        if fid and len(fid) >= 10:
          if handle and not handle.startswith("fb_") and not handle.isdigit():
            post_u = f"https://www.facebook.com/{handle}/posts/{fid}"
          elif page_id:
            post_u = f"https://www.facebook.com/permalink.php?story_fbid={fid}&id={page_id}"

    if not post_u or post_u in seen_u:
      continue
    if not is_strictly_judicial_and_clean(
        msg_txt, msg_txt, post_u, t_kw, is_target=bool(t_info)
    ):
      continue

    m_ctime = re.search(r'"(?:creation_time|publish_time)"\s*:\s*(\d{10})', window)
    raw_ts_str = m_ctime.group(1) if m_ctime else ""

    post_img = page_avatar
    m_img = re.search(r'"uri"\s*:\s*"(https://scontent[^"]+)"', window)
    if m_img:
      cand_img = decode_js_escaped_text(m_img.group(1))
      if "p50x50" not in cand_img and "s50x50" not in cand_img:
        post_img = cand_img

    pub_str, pub_ts = extract_date_from_url_or_text(
        post_u, msg_txt, raw_ts_str, fallback_offset_sec=1800
    )
    entry = {
        "title": msg_txt[:115] + ("..." if len(msg_txt) > 115 else ""),
        "url": post_u,
        "raw_snippet": msg_txt,
        "source_name": source_badge,
        "platform": "فيسبوك",
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": post_img,
    }
    if t_info:
      _tag_custom_target_item(entry, t_info, source_badge)
    seen_u.add(post_u)
    posts.append(entry)

  return posts


def _extract_facebook_posts_from_raw_html(
    raw_html: str,
    canonical_fb_url: str,
    handle: str,
    page_id: str,
    t_info: dict,
    source_badge: str,
    page_avatar: str,
    t_kw: str,
    page_official_name: str = "",
) -> list:
  """استخراج روابط المنشورات المباشرة (pfbid, story_fbid, posts, videos, reel) المضمنة في كود صفحة فيسبوك."""
  if not raw_html:
    return []

  extracted_posts = _extract_comet_relay_posts_from_html(
      raw_html,
      handle,
      page_id,
      page_official_name,
      t_info,
      source_badge,
      page_avatar,
      t_kw,
  )
  seen_cand = {clean_social_post_url(p["url"]) for p in extracted_posts}

  discovered_links = []
  unescaped_html = raw_html.replace("\\/", "/")

  patterns = [
      r'https?://(?:www\.|m\.|web\.)?facebook\.com/[^"\'\s<>\\]+/(?:posts|videos|photos)/[^"\'\s<>\\]+',
      r'https?://(?:www\.|m\.|web\.)?facebook\.com/(?:permalink\.php|story\.php|photo\.php|photo/|watch/|reel/|share/[pvr]/)[^"\'\s<>\\]+',
      r'href=["\'](/(?:[^"\'\s<>]+/(?:posts|videos|photos)/[^"\'\s<>]+|(?:permalink\.php|story\.php|photo\.php|photo/|watch/|reel/|share/[pvr]/)[^"\'\s<>]+))["\']',
  ]
  for pat in patterns:
    for m in re.finditer(pat, unescaped_html, re.IGNORECASE):
      raw_cand = m.group(1) if m.lastindex else m.group(0)
      clean_u = clean_social_post_url(raw_cand)
      if (
          clean_u
          and clean_u not in seen_cand
          and is_direct_social_post_url(clean_u, "فيسبوك")
          and _is_fb_post_owned_by_target(clean_u, handle=handle, page_id=page_id, page_official_name=page_official_name)
      ):
        seen_cand.add(clean_u)
        discovered_links.append(clean_u)

  # استخراج أي معرف pfbid0 مباشر داخل الصفحة وبناء رابط المنشور منه
  for m_pfb in re.finditer(r"\b(pfbid0[A-Za-z0-9]{15,})\b", unescaped_html):
    pfb_id = m_pfb.group(1)
    if handle and not handle.startswith("fb_") and not handle.isdigit():
      cand_u = f"https://www.facebook.com/{handle}/posts/{pfb_id}"
    elif page_id:
      cand_u = f"https://www.facebook.com/permalink.php?story_fbid={pfb_id}&id={page_id}"
    else:
      continue
    clean_u = clean_social_post_url(cand_u)
    if clean_u not in seen_cand:
      seen_cand.add(clean_u)
      discovered_links.append(clean_u)

  for m_fbid in re.finditer(
      r'"(?:story_fbid|top_level_post_id|post_id)"\s*:\s*"(pfbid[A-Za-z0-9]+|\d{11,})"',
      unescaped_html,
  ):
    fid = m_fbid.group(1).strip()
    if handle and not handle.startswith("fb_") and not handle.isdigit():
      cand_u = f"https://www.facebook.com/{handle}/posts/{fid}"
    elif page_id:
      cand_u = f"https://www.facebook.com/permalink.php?story_fbid={fid}&id={page_id}"
    else:
      continue
    clean_u = clean_social_post_url(cand_u)
    if clean_u not in seen_cand and is_direct_social_post_url(clean_u, "فيسبوك"):
      seen_cand.add(clean_u)
      discovered_links.append(clean_u)

  for idx, post_u in enumerate(discovered_links[:10]):
    if is_stop_requested():
      break
    is_valid, final_text, post_img, resolved_u = _verify_and_enrich_fb_post_url(
        post_u,
        page_avatar=page_avatar,
        handle=handle,
        page_id=page_id,
        page_official_name=page_official_name,
    )
    if not is_valid or not final_text or len(final_text) < 15:
      continue
    if not is_strictly_judicial_and_clean(
        final_text, final_text, resolved_u, t_kw, is_target=bool(t_info)
    ):
      continue

    pub_str, pub_ts = extract_date_from_url_or_text(
        resolved_u, final_text, "", fallback_offset_sec=1800 + (idx * 600)
    )
    entry = {
        "title": final_text[:115] + ("..." if len(final_text) > 115 else ""),
        "url": resolved_u,
        "raw_snippet": final_text,
        "source_name": source_badge,
        "platform": "فيسبوك",
        "pub_date": pub_str,
        "pub_timestamp": pub_ts,
        "image_url": post_img,
    }
    if t_info:
      _tag_custom_target_item(entry, t_info, source_badge)
    extracted_posts.append(entry)

  return extracted_posts


def resolve_direct_facebook_post_url(
    snippet_text: str,
    title_text: str,
    handle: str = "",
    page_official_name: str = "",
    page_id: str = "",
) -> str:
  """البحث عن الرابط المباشر الحقيقي للمنشور والتأكد الصارم من ملكيته للصفحة المخصصة حصراً."""
  clean_snip = clean_display_text(snippet_text or title_text)
  if page_official_name:
    clean_snip = clean_snip.replace(page_official_name, "").strip(" -–—:|•.")

  if re.search(
      r"(?:يتابعها|تسجيل إعجاب|يتحدث عن هذا|likes\s*·|talking about this)",
      clean_snip,
      re.IGNORECASE,
  ) and len(clean_snip) < 110:
    return ""

  words = [
      w
      for w in re.findall(r"[\u0600-\u06FFa-zA-Z0-9]{2,}", clean_snip)
      if w.lower() not in {"facebook", "فيسبوك", "فايسبوك", "منشور", "صفحة"}
  ]
  if len(words) < 4:
    return ""

  quote_phrase = " ".join(words[:7])
  owner_tok = (
      handle
      if (handle and not handle.startswith("fb_"))
      else page_official_name
  )
  sq = f'site:facebook.com "{owner_tok}" "{quote_phrase}"'.strip()

  for item_res in _multi_engine_web_search(sq, platform="فيسبوك", max_results=6):
    cand_u = clean_social_post_url(item_res.get("url", ""))
    if is_direct_social_post_url(cand_u, "فيسبوك") and _is_fb_post_owned_by_target(
        cand_u, handle=handle, page_id=page_id
    ):
      return cand_u

  return ""


def _clean_social_page_title(raw_title: str) -> str:
  """تنظيف اسم الصفحة الرسمي المستخرج من og:title من اللواحق مثل | Facebook أو | Rabat أو - الصفحة الرئيسية."""
  t = clean_display_text(raw_title)
  if not t:
    return ""
  t = re.sub(
      r"\s*[-|•–—]\s*(?:Facebook|فيسبوك|فايسبوك|X|Twitter|TikTok|Instagram|LinkedIn|YouTube).*$",
      "",
      t,
      flags=re.IGNORECASE,
  ).strip()
  t = re.sub(
      r"\s+on\s+(?:Facebook|Reels|X|Twitter).*$", "", t, flags=re.IGNORECASE
  ).strip()
  if "|" in t:
    parts_pipe = [p.strip() for p in t.split("|") if p.strip()]
    if parts_pipe:
      t = parts_pipe[0]
  t = re.sub(
      r"\s*[-–—]\s*(?:الصفحة الرسمية|الصفحة الرئيسية|Home|Official Page|Officiel)\s*$",
      "",
      t,
      flags=re.IGNORECASE,
  ).strip()
  return t


def _scrape_social_custom_target(
    t_info: dict,
    t_kw: str,
    when_tag: str,
    ddg_tl: str,
    max_age_sec: int,
    seen_urls: set,
) -> list:
  results = []
  all_target_posts = []
  seen_target_urls = set()
  raw_u = t_info["raw_url"]
  domain = t_info["domain"] or "facebook.com"
  platform = t_info["platform"] if t_info["platform"] != "شامل" else "فيسبوك"
  handle = t_info.get("handle", "")
  cid = t_info.get("channel_id", "")
  name_hint = t_info.get("official_name_hint", "")
  is_name_target = bool(t_info.get("is_name_target", False))
  disp = t_info.get("display_label", domain)
  now_ts = time.time()

  # إذا كان الرابط المضاف أصلاً رابط منشور مباشر بعينه، نرصده مباشرة
  if not is_name_target and is_direct_social_post_url(raw_u, platform):
    clean_direct_u = clean_social_post_url(raw_u)
    p_img, p_body, _ = scrape_article_page_content_and_image(clean_direct_u)
    if p_body:
      pub_str, pub_ts = extract_date_from_url_or_text(
          clean_direct_u, p_body, "", fallback_offset_sec=900
      )
      direct_entry = {
          "title": p_body[:110] + ("..." if len(p_body) > 110 else ""),
          "url": clean_direct_u,
          "raw_snippet": p_body,
          "source_name": f"🎯 {disp}",
          "platform": platform,
          "pub_date": pub_str,
          "pub_timestamp": pub_ts,
          "image_url": p_img,
      }
      _tag_custom_target_item(direct_entry, t_info, f"🎯 {disp}")
      return [direct_entry]

  # 1) جلب بيانات الصفحة العامة عبر ترويسة facebookexternalhit الموثوقة
  page_official_name = name_hint
  page_description = ""
  page_avatar = ""
  page_raw_html = ""
  canonical_url = raw_u
  req_hdrs = FB_CRAWLER_HEADERS if platform == "فيسبوك" else DEFAULT_HEADERS

  if not is_name_target:
    try:
      rp = None
      hdr_list = FB_PREVIEW_BOT_HEADERS if platform == "فيسبوك" else [DEFAULT_HEADERS]
      for cand_h in hdr_list:
        try:
          r_try = requests.get(raw_u, headers=cand_h, timeout=7, allow_redirects=True)
          if r_try.status_code == 200 and r_try.text:
            rp = r_try
            # إذا وجدنا وسم meta refresh في صفحة فيسبوك نفك التوجيه منه فوراً
            m_ref = re.search(
                r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+content=["\'][^"\']*url=([^"\'>\s]+)',
                r_try.text[:15000],
                re.IGNORECASE,
            )
            if m_ref:
              ref_u = clean_social_post_url(html.unescape(m_ref.group(1)))
              if ref_u and "login" not in ref_u.lower() and ref_u != raw_u:
                r_try2 = requests.get(ref_u, headers=cand_h, timeout=7, allow_redirects=True)
                if r_try2.status_code == 200 and r_try2.text:
                  rp = r_try2
                  canonical_url = ref_u
            if "og:title" in rp.text[:30000] and "log in" not in rp.text[:5000].lower():
              break
        except Exception:
          pass
      if rp.status_code == 200 and rp.text:
        page_raw_html = rp.text
        if rp.url:
          unwrapped_rp_u = clean_social_post_url(rp.url)
          if unwrapped_rp_u and "login" not in unwrapped_rp_u.lower():
            canonical_url = unwrapped_rp_u

        m_og_u = re.search(
            r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
            rp.text[:35000],
            re.IGNORECASE,
        )
        if m_og_u:
          cand_og = clean_social_post_url(m_og_u.group(1))
          if cand_og and "login" not in cand_og.lower():
            canonical_url = cand_og

        re_parsed = parse_custom_target_identity(canonical_url)
        if re_parsed.get("handle") and not re_parsed["handle"].isdigit():
          handle = re_parsed["handle"]
        if re_parsed.get("channel_id") and not cid:
          cid = re_parsed["channel_id"]
        if re_parsed.get("official_name_hint") and not page_official_name:
          page_official_name = re_parsed["official_name_hint"]

        if not cid and platform == "فيسبوك":
          for id_pat in [
              r"fb://(?:page|profile)/(\d{6,})",
              r'"(?:page_id|delegate_page_id|entity_id|userID)"\s*:\s*"(\d{6,})"',
          ]:
            m_pid = re.search(id_pat, rp.text[:60000])
            if m_pid:
              cid = m_pid.group(1)
              break

        for t_pat in [
            r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
            r"<title>(.*?)</title>",
        ]:
          m_og_t = re.search(t_pat, rp.text[:35000], re.IGNORECASE | re.DOTALL)
          if m_og_t:
            cleaned_t = _clean_social_page_title(m_og_t.group(1))
            if (
                len(cleaned_t) >= 2
                and not any(
                    w in cleaned_t.lower()
                    for w in [
                        "log in",
                        "login",
                        "تسجيل الدخول",
                        "قم بتسجيل الدخول",
                        "not found",
                        "غير متوفر",
                    ]
                )
                and cleaned_t.lower() not in {"facebook", "فيسبوك", "فايسبوك"}
            ):
              page_official_name = cleaned_t
              break

        for d_pat in [
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:description["\']',
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
        ]:
          m_og_d = re.search(d_pat, rp.text[:35000], re.IGNORECASE)
          if m_og_d:
            d_cand = clean_display_text(m_og_d.group(1))
            if len(d_cand) > 15:
              page_description = d_cand
              break

        for i_pat in [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        ]:
          m_og_img = re.search(i_pat, rp.text[:35000], re.IGNORECASE)
          if m_og_img:
            page_avatar = html.unescape(m_og_img.group(1).strip())
            break
    except Exception:
      pass

  source_badge = f"🎯 {page_official_name or handle or disp}"

  # 2) لصفحات فيسبوك: جلب المنشورات الحية غير المؤرشفة عبر أداة الخط الزمني (BigPipe) وعبر كود Comet Relay JSON المباشر
  if platform == "فيسبوك" and not is_name_target:
    fb_plugin_posts = _scrape_facebook_plugin_timeline(
        canonical_url,
        t_info,
        source_badge,
        page_avatar,
        t_kw,
        handle=handle,
        page_id=cid,
    )
    for p in fb_plugin_posts:
      u_p = clean_social_post_url(p["url"])
      if u_p not in seen_target_urls:
        seen_target_urls.add(u_p)
        all_target_posts.append(p)

    chrome_doc_headers = dict(DEFAULT_HEADERS)
    chrome_doc_headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    })
    applebot_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 "
            "Safari/605.1.15 (Applebot/0.1; +http://www.apple.com/go/applebot)"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ar-MA,ar;q=0.9,fr;q=0.8,en;q=0.7",
    }
    raw_html_candidates = [page_raw_html] if page_raw_html else []
    fb_candidate_urls = [canonical_url]
    if handle and not handle.startswith("fb_") and not handle.isdigit():
      for u_var in [
          f"https://www.facebook.com/{handle}",
          f"https://web.facebook.com/{handle}?_rdc=1&_rdr",
      ]:
        if u_var not in fb_candidate_urls:
          fb_candidate_urls.append(u_var)
    elif cid:
      u_cid_var = f"https://www.facebook.com/profile.php?id={cid}"
      if u_cid_var not in fb_candidate_urls:
        fb_candidate_urls.append(u_cid_var)

    for target_fb_u in fb_candidate_urls[:2]:
      if len(raw_html_candidates) >= 3:
        break
      for cand_hdr in (chrome_doc_headers, applebot_headers):
        try:
          rc = requests.get(
              target_fb_u,
              headers=cand_hdr,
              cookies={"locale": "ar_AR"},
              timeout=9,
          )
          if rc.status_code == 200 and rc.text and len(rc.text) > 18000:
            raw_html_candidates.append(rc.text)
            if "comet_sections" in rc.text or "pfbid" in rc.text or "creation_time" in rc.text:
              break
        except Exception:
          pass

    for html_blob in raw_html_candidates:
      if not html_blob:
        continue
      html_direct_posts = _extract_facebook_posts_from_raw_html(
          html_blob,
          canonical_url,
          handle,
          cid,
          t_info,
          source_badge,
          page_avatar,
          t_kw,
          page_official_name=page_official_name,
      )
      for p in html_direct_posts:
        u_p = clean_social_post_url(p["url"])
        if u_p not in seen_target_urls:
          seen_target_urls.add(u_p)
          all_target_posts.append(p)

  # 3) لمنصة إكس (X/Twitter): فحص نقطة Syndication الرسمية الخاصة بالحساب نفسه (تعمل بالوقت الفعلي دون انتظار الأرشفة)
  if platform == "إكس" and handle and not is_name_target:
    synd_url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{urllib.parse.quote(handle)}"
    try:
      rs = requests.get(synd_url, headers=DEFAULT_HEADERS, timeout=9)
      if rs.status_code == 200 and rs.text:
        m_next = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
            rs.text,
            re.DOTALL,
        )
        if m_next:
          next_data = json.loads(m_next.group(1))
          entries = (
              next_data.get("props", {})
              .get("pageProps", {})
              .get("timeline", {})
              .get("entries", [])
          )
          for ent in entries[:20]:
            tweet = ent.get("content", {}).get("tweet", {})
            if not tweet:
              continue
            t_id = str(tweet.get("id_str") or "").strip()
            full_txt = clean_display_text(
                tweet.get("full_text") or tweet.get("text") or ""
            )
            created_raw = tweet.get("created_at") or ""
            if not t_id or not full_txt:
              continue
            t_link = f"https://x.com/{handle}/status/{t_id}"
            if not is_strictly_judicial_and_clean(
                full_txt, full_txt, t_link, t_kw, is_target=True
            ):
              continue
            pub_str, pub_ts = extract_date_from_url_or_text(
                t_link, full_txt, created_raw, fallback_offset_sec=3600
            )
            t_img = page_avatar
            media_list = tweet.get("entities", {}).get("media", [])
            if media_list and isinstance(media_list, list):
              t_img = media_list[0].get("media_url_https") or t_img
            entry = {
                "title": full_txt[:115] + ("..." if len(full_txt) > 115 else ""),
                "url": t_link,
                "raw_snippet": full_txt,
                "source_name": source_badge,
                "platform": "إكس",
                "pub_date": pub_str,
                "pub_timestamp": pub_ts,
                "image_url": t_img,
            }
            _tag_custom_target_item(entry, t_info, source_badge)
            seen_target_urls.add(t_link)
            all_target_posts.append(entry)
    except Exception:
      pass

  # 3-ب) إذا حجب فيسبوك صفحة الهدف على خادم السحابة ولم نستخرج الاسم الرسمي للصفحة بعد، نستخرجه من نتائج البحث عن الرابط
  if platform == "فيسبوك" and not page_official_name and (handle or cid):
    probe_ident = handle if (handle and not handle.startswith("fb_")) else cid
    for p_res in _multi_engine_web_search(f'site:facebook.com "{probe_ident}"', platform="فيسبوك", max_results=5):
      cand_t = _clean_social_page_title(p_res.get("title", ""))
      if (
          cand_t
          and len(cand_t) >= 3
          and cand_t.lower() not in {"facebook", "فيسبوك", "فايسبوك", "log in", "login"}
      ):
        page_official_name = cand_t
        source_badge = f"🎯 {page_official_name}"
        break

  # 4) مسح شامل بالمعرف والاسم الرسمي معاً عبر عدة صيغ استعلام نظيفة متوافقة مع Bing وYahoo وDuckDuckGo
  target_queries = []
  if platform == "فيسبوك":
    if handle and not handle.startswith("fb_") and not handle.isdigit():
      target_queries.append(f'site:facebook.com "{handle}" {t_kw}'.strip())
      target_queries.append(f'"facebook.com/{handle}" {t_kw}'.strip())
      target_queries.append(f'site:facebook.com/{handle} {t_kw}'.strip())
    if page_official_name:
      target_queries.append(
          f'site:facebook.com "{page_official_name}" {t_kw}'.strip()
      )
      target_queries.append(
          f'facebook.com "{page_official_name}" {t_kw}'.strip()
      )
    if cid:
      target_queries.append(f'site:facebook.com "{cid}" {t_kw}'.strip())
      target_queries.append(f'facebook.com "{cid}" {t_kw}'.strip())
  else:
    if handle and not handle.startswith("fb_"):
      target_queries.append(f'site:{domain} "{handle}" {t_kw}'.strip())
      if platform == "إكس":
        target_queries.append(f'site:twitter.com "{handle}" {t_kw}'.strip())
    if page_official_name:
      target_queries.append(f'site:{domain} "{page_official_name}" {t_kw}'.strip())

  page_level_fallback_candidates = []

  for tq in target_queries[:6]:
    if is_stop_requested():
      break
    for entry in _multi_engine_web_search(
        tq, platform=platform, default_source=source_badge, max_results=18
    ):
      raw_entry_u = clean_social_post_url(entry.get("url", ""))
      if not raw_entry_u or raw_entry_u in seen_target_urls:
        continue

      entry["raw_snippet"] = _strip_fb_sidebar_noise(entry.get("raw_snippet", ""))
      entry["title"] = _strip_fb_sidebar_noise(entry.get("title", ""))

      if not is_direct_social_post_url(raw_entry_u, platform):
        if platform == "فيسبوك":
          resolved_u = resolve_direct_facebook_post_url(
              entry.get("raw_snippet", ""),
              entry.get("title", ""),
              handle=handle,
              page_official_name=page_official_name,
              page_id=cid,
          )
          if resolved_u and is_direct_social_post_url(resolved_u, "فيسبوك"):
            raw_entry_u = resolved_u
          else:
            # نحتفظ بالمنشورات المقتطفة من الخط الزمني للصفحة نفسها كخيار احتياطي إذا أخفى فيسبوك روابط pfbid الفردية عن محركات البحث
            u_low_check = raw_entry_u.lower()
            belongs_to_page_path = bool(
                (handle and not handle.startswith("fb_") and handle.lower() in u_low_check)
                or (cid and cid in u_low_check)
                or (page_official_name and normalize_arabic_for_dedup(page_official_name) in normalize_arabic_for_dedup(f"{entry.get('title', '')} {entry.get('raw_snippet', '')}"))
            )
            snip_cand = clean_display_text(entry.get("raw_snippet", ""))
            # إزالة ديباجة عدد المتابعين والإعجابات إن وجدت في بداية المقتطف
            snip_cand = re.sub(
                r"^.*?(?:talking about this|يتحدث عن هذا|تسجيل إعجاب|likes?\s*·)[^.]*[.·•-]?\s*",
                "",
                snip_cand,
                flags=re.IGNORECASE,
            ).strip()
            if belongs_to_page_path and len(snip_cand) >= 28:
              page_level_fallback_candidates.append((entry, snip_cand))
            continue
        else:
          continue

      if (
          platform == "إكس"
          and handle
          and not is_name_target
          and f"/{handle.lower()}/status/" not in raw_entry_u.lower()
      ):
        continue

      if raw_entry_u in seen_target_urls:
        continue

      if platform == "فيسبوك":
        is_ok, og_body, og_img, final_u = _verify_and_enrich_fb_post_url(
            raw_entry_u,
            page_avatar=page_avatar,
            handle=handle,
            page_id=cid,
            page_official_name=page_official_name,
        )
        if not is_ok:
          continue
        if og_body and len(og_body) >= 12:
          entry["raw_snippet"] = og_body
          entry["title"] = og_body[:115] + (
              "..." if len(og_body) > 115 else ""
          )
        else:
          # إذا واجه السيرفر جدار تسجيل الدخول في فيسبوك، ننظف عنوان البحث ونستخدم المقتطف المستخرج من محرك البحث
          cleaned_search_t = _clean_social_page_title(entry.get("title", ""))
          if entry["raw_snippet"] and len(entry["raw_snippet"]) >= 15:
            if not cleaned_search_t or len(cleaned_search_t) < 15 or cleaned_search_t == page_official_name:
              entry["title"] = entry["raw_snippet"][:115] + ("..." if len(entry["raw_snippet"]) > 115 else "")
            else:
              entry["title"] = cleaned_search_t
          elif cleaned_search_t and len(cleaned_search_t) >= 12:
            entry["title"] = cleaned_search_t
            entry["raw_snippet"] = cleaned_search_t
          else:
            continue
        if og_img:
          entry["image_url"] = og_img
        raw_entry_u = final_u

      entry["url"] = raw_entry_u
      if not is_strictly_judicial_and_clean(
          entry["title"],
          entry["raw_snippet"],
          entry["url"],
          t_kw,
          is_target=True,
      ):
        continue
      if not entry.get("image_url") and page_avatar:
        entry["image_url"] = page_avatar

      pub_str, pub_ts = extract_date_from_url_or_text(
          entry["url"],
          entry["raw_snippet"],
          entry.get("pub_date", ""),
          fallback_offset_sec=1800,
      )
      entry["pub_date"] = pub_str
      entry["pub_timestamp"] = pub_ts

      seen_target_urls.add(raw_entry_u)
      _tag_custom_target_item(entry, t_info, source_badge)
      all_target_posts.append(entry)

  all_target_posts.sort(
      key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True
  )

  in_window = [
      e
      for e in all_target_posts
      if max_age_sec <= 0
      or (now_ts - float(e.get("pub_timestamp", 0))) <= max_age_sec
  ]
  chosen_list = in_window if in_window else all_target_posts[:12]
  for entry in chosen_list:
    if entry["url"] not in seen_urls:
      seen_urls.add(entry["url"])
      results.append(entry)

  return results


def _scrape_name_based_custom_target(
    t_info: dict,
    t_kw: str,
    when_tag: str,
    ddg_tl: str,
    max_age_sec: int,
    seen_urls: set,
) -> list:
  """رصد مخصص دقيق عند إدخال اسم القناة أو الصفحة (يجلب حصرياً فيديوهات القناة على يوتيوب ومنشورات الصفحة على فيسبوك الموثقة الملكية)."""
  results = []
  name_q = t_info.get("official_name_hint") or t_info.get("display_label", "")
  if not name_q:
    return results

  yt_t_info = dict(t_info)
  yt_t_info["platform"] = "يوتيوب"
  yt_items = _scrape_youtube_custom_channel(
      yt_t_info, t_kw, max_age_sec, seen_urls
  )
  results.extend(yt_items)

  fb_t_info = dict(t_info)
  fb_t_info["platform"] = "فيسبوك"
  fb_t_info["domain"] = "facebook.com"
  fb_items = _scrape_social_custom_target(
      fb_t_info, t_kw, when_tag, ddg_tl, max_age_sec, seen_urls
  )
  results.extend(fb_items)

  results.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
  return results


def scrape_custom_targets(
    targets: list,
    global_kw: str = "",
    search_period: str = "آخر 7 أيام",
    progress_cb=None,
):
  items = []
  seen_urls = set()
  valid_targets = [t for t in targets if t.get("url", "").strip()]
  if not valid_targets:
    return items

  p_cfg = get_period_config(search_period)
  when_tag = p_cfg["gnews"]
  ddg_tl = p_cfg["ddg"]
  max_age = p_cfg["sec"]

  for idx, target in enumerate(valid_targets):
    if is_stop_requested():
      break
    t_url = target["url"].strip()
    t_kw = target.get("keyword", "").strip()
    t_info = parse_custom_target_identity(t_url)
    if not t_info:
      continue

    if progress_cb:
      progress_cb(
          (idx + 1) / max(1, len(valid_targets)),
          f"رصد المصدر المخصص: {t_info['display_label']}...",
      )

    platform = t_info["platform"]

    def _run_one_target():
      if t_info.get("is_name_target") and platform == "شامل":
        return _scrape_name_based_custom_target(
            t_info, t_kw, when_tag, ddg_tl, max_age, seen_urls
        )
      if platform == "يوتيوب":
        return _scrape_youtube_custom_channel(t_info, t_kw, max_age, seen_urls)
      if platform == "الصحف":
        return _scrape_website_custom_target(
            t_info, t_kw, when_tag, max_age, seen_urls
        )
      return _scrape_social_custom_target(
          t_info, t_kw, when_tag, ddg_tl, max_age, seen_urls
      )

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_run_one_target)
    try:
      res_t = fut.result(timeout=15)
      if isinstance(res_t, list):
        items.extend(res_t)
    except concurrent.futures.TimeoutError:
      logger.warning("Custom target timed out after 15s: %s", t_url)
    except Exception as exc:
      logger.warning("Custom target error (%s): %s", t_url, exc)
    finally:
      pool.shutdown(wait=False, cancel_futures=True)

  return items


