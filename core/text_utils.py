"""Arabic normalization, deduplication, judicial relevance filtering, date parsing,
geolocation, and rule-based/live translation helpers.
"""

from __future__ import annotations

import base64
import difflib
import html
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from config.constants import (
    ARABIC_MONTHS,
    BLOCKED_INAPPROPRIATE_TERMS,
    COMPREHENSIVE_FR_ES_TRANSLATIONS,
    DEFAULT_HEADERS,
    DEFAULT_JUDICIAL_QUERIES,
    ENGLISH_MONTHS,
    FRENCH_MEDIA_DOMAINS,
    GENERIC_SOCIAL_SEGMENTS,
    GLOBAL_MEDIA_DOMAINS,
    INTERNATIONAL_JUDICIAL_TERMS,
    INTERNATIONAL_PRESS_SITES,
    INTL_GEO_CITIES,
    JUDICIAL_GENERAL_TERMS,
    MOROCCAN_CONTEXT_TERMS,
    MOROCCAN_EXTRA_DOMAINS,
    MOROCCAN_PRESS_SITES,
    MOROCCO_EXPLICIT_AND_IMPLICIT_TERMS,
    MOROCCO_GEO_REGIONS,
    SEARCH_PERIOD_MAP,
    SPANISH_MEDIA_DOMAINS,
    STRICT_JUDICIAL_UNAMBIGUOUS,
    US_MEDIA_DOMAINS,
    _TRANSLATION_CACHE,
    ALGERIAN_MEDIA_DOMAINS,
)

def get_morocco_now() -> datetime:
    """Return current datetime in Africa/Casablanca timezone."""
    try:
        if ZoneInfo is not None:
            return datetime.now(ZoneInfo("Africa/Casablanca"))
    except Exception:
        pass
    return datetime.now(timezone(timedelta(hours=1)))

def format_morocco_datetime(ts: float) -> str:
    """Format a POSIX timestamp into Africa/Casablanca local time (YYYY-MM-DD HH:MM)."""
    try:
        if ZoneInfo is not None:
            return datetime.fromtimestamp(float(ts), tz=ZoneInfo("Africa/Casablanca")).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return datetime.fromtimestamp(float(ts), tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%d %H:%M")

def clean_display_text(val: str) -> str:
  if not val:
    return ""
  txt = str(val).strip()
  txt = (
      re.sub(r"```(?:json|html)?", "", txt, flags=re.IGNORECASE)
      .replace("```", "")
      .strip()
  )
  if txt.startswith("{") and "summary" in txt:
    try:
      parsed = json.loads(txt)
      if isinstance(parsed, dict) and parsed.get("summary"):
        txt = str(parsed["summary"])
    except Exception:
      m = re.search(r'"summary"\s*:\s*"([^"]+)"', txt)
      if m:
        txt = m.group(1)
  txt = html.unescape(txt)
  txt = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", txt)
  txt = re.sub(r"<[^>]+>", " ", txt)
  txt = re.sub(r"[\r\n\t]+", " ", txt)
  txt = re.sub(r"\s+", " ", txt).strip()
  return txt


def strip_internal_url_fragments(url: str) -> str:
  return re.sub(r"#(?:plat|v4target|v3target|v2target|target)=[^\s#]*", "", str(url or "").strip())


def normalize_arabic_for_dedup(text: str) -> str:
  """تطبيع النص العربي بدقة عالية لكشف الأخبار والمنشورات المكررة حتى مع اختلاف التشكيل أو علامات الترقيم."""
  if not text:
    return ""
  t = clean_display_text(text).lower()
  t = re.sub(r"https?://\S+", " ", t)
  t = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", t)
  t = re.sub(r"[أإآٱ]", "ا", t)
  t = re.sub(r"ة", "ه", t)
  t = re.sub(r"ى", "ي", t)
  t = re.sub(r"ؤ", "و", t)
  t = re.sub(r"ئ", "ي", t)
  t = re.sub(r"[^\u0600-\u06FFa-z0-9\s]", " ", t)
  t = re.sub(r"\s+", " ", t).strip()
  return t



def _arabic_light_stem(word: str) -> str:
  """تجريد خفيف للكلمات العربية (حذف السوابق واللواحق الشائعة) لإيجاد النتائج المشابهة صرفياً."""
  w = word.strip()
  if len(w) <= 3:
    return w
  for pref in ("وال", "بال", "كال", "فال", "لال", "ال"):
    if w.startswith(pref) and len(w) - len(pref) >= 3:
      w = w[len(pref):]
      break
  else:
    if w[0] in ("و", "ب", "ف", "ك", "ل") and len(w) >= 4:
      w = w[1:]
  for suf in ("ات", "ون", "ين", "ية", "ان", "ه", "ها", "هم", "كم"):
    if w.endswith(suf) and len(w) - len(suf) >= 3:
      w = w[:-len(suf)]
      break
  return w


def smart_search_articles(articles_list: list, query_str: str) -> list:
  """محرك بحث ذكي يدعم كلمة واحدة، كلمتين، ثلاث كلمات، أو جملة كاملة،
  ويرتب النتائج من المطابقة التامة إلى المطابقة المشابهة (دلالياً وصرفياً)."""
  q_raw = clean_display_text(query_str or "")
  if not q_raw or not articles_list:
    return list(articles_list or [])

  q_norm = normalize_arabic_for_dedup(q_raw)
  if not q_norm:
    return list(articles_list)

  stop_words = {"في", "من", "على", "عن", "الى", "إلى", "مع", "ان", "أن", "ما", "هو", "هي", "هذا", "هذه", "تم", "بعد", "قبل", "حول", "بشأن", "بين", "او", "أو", "و", "le", "la", "les", "de", "du", "des", "et", "en", "el", "los", "las", "y", "the", "of", "and", "in", "to"}
  raw_tokens = [t for t in q_norm.split() if len(t) >= 2 and t not in stop_words]
  if not raw_tokens:
    raw_tokens = [t for t in q_norm.split() if t]
  if not raw_tokens:
    return list(articles_list)

  q_stems = [_arabic_light_stem(t) for t in raw_tokens]
  scored_results = []

  for item in articles_list:
    t_txt = item.get("title", "") or ""
    s_txt = item.get("summary", "") or ""
    r_txt = item.get("raw_snippet", "") or ""
    src_txt = item.get("source_name", "") or ""
    cat_txt = item.get("category", "") or ""
    plat_txt = item.get("platform", "") or ""

    t_norm = normalize_arabic_for_dedup(t_txt)
    s_norm = normalize_arabic_for_dedup(s_txt)
    r_norm = normalize_arabic_for_dedup(r_txt)
    meta_norm = normalize_arabic_for_dedup(f"{src_txt} {cat_txt} {plat_txt}")
    full_norm = f"{t_norm} {s_norm} {r_norm} {meta_norm}"

    score = 0.0

    # 1) تطابق الجملة أو العبارة كاملة (الأعلى دقة)
    if len(q_norm) >= 3:
      if q_norm in t_norm:
        score += 120.0
      elif q_norm in s_norm:
        score += 85.0
      elif q_norm in full_norm:
        score += 65.0

    # 2) تطابق الكلمات الفردية والجذور المشابهة
    full_words = full_norm.split()
    full_stems = {_arabic_light_stem(w) for w in full_words if len(w) >= 2}

    matched_exact = 0
    matched_stem = 0
    for tok, st_tok in zip(raw_tokens, q_stems):
      if tok in t_norm:
        matched_exact += 1
        score += 30.0
      elif tok in s_norm or tok in meta_norm:
        matched_exact += 1
        score += 20.0
      elif tok in r_norm:
        matched_exact += 1
        score += 14.0
      elif st_tok in full_stems or any(st_tok in w for w in full_words if len(w) >= len(st_tok)):
        matched_stem += 1
        score += 12.0

    total_hits = matched_exact + matched_stem
    n_tok = len(raw_tokens)

    # مكافأة استيفاء جميع كلمات البحث (2 أو 3 كلمات أو جملة)
    if total_hits == n_tok:
      score += 45.0
    elif n_tok >= 2 and total_hits >= max(1, (n_tok + 1) // 2):
      score += 15.0 * (total_hits / n_tok)

    # 3) فحص التشابه التقريبي (Fuzzy Match) إذا لم يتحقق تطابق كافٍ بعد
    if score == 0.0 and len(q_norm) >= 4:
      # مطابقة تقريبية مع كلمات العنوان
      best_sim = 0.0
      for w in t_norm.split():
        if len(w) >= 3:
          sim = difflib.SequenceMatcher(None, q_norm[:30], w).ratio()
          if sim > best_sim:
            best_sim = sim
      if best_sim >= 0.76:
        score += best_sim * 25.0

    if score > 0.0:
      scored_results.append((score, float(item.get("pub_timestamp", 0)), item))

  scored_results.sort(key=lambda x: (x[0], x[1]), reverse=True)
  return [x[2] for x in scored_results]


def extract_canonical_post_or_video_id(url: str) -> str:
  """استخراج المعرف الفريد للفيديو أو المنشور (YouTube / Facebook / X) لمنع تكرار نفس المنشور بصيغ روابط مختلفة."""
  u = clean_social_post_url(url)
  if not u:
    return ""
  m_yt = re.search(
      r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
      u,
  )
  if m_yt:
    return f"yt:{m_yt.group(1)}"

  m_x = re.search(r"(?:x\.com|twitter\.com)/[^/]+/status/(\d{10,22})", u, re.IGNORECASE)
  if m_x:
    return f"x:{m_x.group(1)}"

  if "facebook.com" in u.lower() or "fb.watch" in u.lower():
    parsed = urllib.parse.urlparse(u)
    qs = urllib.parse.parse_qs(parsed.query)
    for k in ("story_fbid", "fbid", "v"):
      if qs.get(k) and len(qs[k][0].strip()) >= 6:
        return f"fb:{qs[k][0].strip()}"
    parts = [p.strip() for p in urllib.parse.unquote(parsed.path).strip("/").split("/") if p.strip()]
    for idx, seg in enumerate(parts):
      if seg.lower() in ("posts", "videos", "reel", "reels", "photos", "permalink") and idx + 1 < len(parts):
        tail = parts[-1].strip()
        if tail.startswith("pfbid") or (tail.isdigit() and len(tail) >= 7):
          return f"fb:{tail}"
  return ""


def canonicalize_url_for_dedup(url: str) -> str:
  """توحيد الرابط الأساسي بدون وسوم داخلية أو معاملات تتبع لضمان عدم جلب أو إرسال نفس الخبر مرتين."""
  u = clean_social_post_url(url)
  if not u:
    return ""
  try:
    p = urllib.parse.urlparse(u)
    netloc = p.netloc.lower().replace("www.", "").replace("m.", "").replace("web.", "")
    path = urllib.parse.unquote(p.path).rstrip("/")
    if netloc in ("youtube.com", "youtu.be", "facebook.com", "x.com", "twitter.com"):
      pid = extract_canonical_post_or_video_id(u)
      if pid:
        return f"{netloc}/{pid}"
    return f"{netloc}{path}".lower()
  except Exception:
    return u.lower()


def compute_article_dedup_keys(title: str, url: str) -> set:
  """توليد مفاتيح البصمة الفريدة للخبر (الرابط الموحد + معرف المنشور + البصمة النصية للعنوان)."""
  keys = set()
  raw_u = strip_internal_url_fragments(url)
  if raw_u:
    keys.add(f"raw_u:{raw_u.lower().rstrip('/')}")
  canon_u = canonicalize_url_for_dedup(url)
  if canon_u and len(canon_u) >= 6:
    keys.add(f"canon_u:{canon_u}")
  pid = extract_canonical_post_or_video_id(url)
  if pid:
    keys.add(f"pid:{pid}")
  norm_t = normalize_arabic_for_dedup(title)
  if len(norm_t) >= 20:
    keys.add(f"title:{norm_t[:85]}")
  return keys


def clean_social_post_url(url: str) -> str:
  """تنظيف وفك تغليف روابط منصات التواصل الاجتماعي مع الحفاظ الكامل على معرفات المنشور (story_fbid, id, fbid, v)."""
  u = strip_internal_url_fragments(url)
  if not u:
    return ""
  u = html.unescape(u).strip()

  # فك تغليف روابط Yahoo Search Redirect (/RU=https%3A%2F%2F.../RK=...)
  m_yahoo = re.search(r"/RU=(https?%3A%2F%2F[^/]+)/RK=", u, re.IGNORECASE)
  if m_yahoo:
    try:
      u = urllib.parse.unquote(m_yahoo.group(1)).strip()
    except Exception:
      pass

  # فك تغليف روابط DuckDuckGo Redirect (//duckduckgo.com/l/?uddg=...)
  if "uddg=" in u:
    try:
      qs_d = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
      if "uddg" in qs_d and qs_d["uddg"]:
        u = qs_d["uddg"][0].strip()
    except Exception:
      pass

  # فك تغليف روابط Bing RSS أو Bing Click
  if "bing.com/" in u.lower() and ("url=" in u or "u=" in u):
    try:
      qs_b = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
      if "url" in qs_b and qs_b["url"]:
        u = qs_b["url"][0].strip()
      elif "u" in qs_b and qs_b["u"]:
        raw_b = qs_b["u"][0].strip()
        if raw_b.startswith("a1"):
          padded = raw_b[2:] + "=" * ((4 - len(raw_b[2:]) % 4) % 4)
          u = base64.urlsafe_b64decode(padded).decode("utf-8", errors="ignore")
    except Exception:
      pass

  # تحويل المسارات النسبية لفيسبوك إلى روابط كاملة
  if u.startswith("/") and not u.startswith("//"):
    u = urllib.parse.urljoin("https://www.facebook.com", u)
  elif u.startswith("//"):
    u = "https:" + u

  # فك تغليف روابط مشاركة أو تحويل فيسبوك (sharer.php, plugins/post.php, plugins/video.php, l.php, login.php)
  for _ in range(2):
    parsed_wrap = urllib.parse.urlparse(u)
    path_low = parsed_wrap.path.lower()
    if any(
        w in path_low
        for w in [
            "/sharer",
            "/plugins/post.php",
            "/plugins/video.php",
            "/l.php",
            "/login",
        ]
    ):
      qs_w = urllib.parse.parse_qs(parsed_wrap.query)
      inner_u = (
          (qs_w.get("u") or [None])[0]
          or (qs_w.get("href") or [None])[0]
          or (qs_w.get("next") or [None])[0]
      )
      if inner_u and inner_u.startswith("http"):
        u = html.unescape(inner_u).strip()
      else:
        break
    else:
      break

  try:
    parsed = urllib.parse.urlparse(u)
    netloc_low = parsed.netloc.lower()
    if netloc_low.endswith("facebook.com") or netloc_low == "fb.com":
      clean_netloc = "www.facebook.com"
      keep_params = {
          "story_fbid",
          "id",
          "fbid",
          "v",
          "set",
          "multi_permalinks",
          "post_id",
          "post_ref",
      }
      filtered_qs = [
          (k, val)
          for k, val in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
          if k.lower() in keep_params
      ]
      new_query = urllib.parse.urlencode(filtered_qs)
      u = urllib.parse.urlunparse(
          ("https", clean_netloc, parsed.path, "", new_query, "")
      )
  except Exception:
    pass

  return u


def is_direct_social_post_url(
    url: str, platform: str = "", allow_post_search: bool = False
) -> bool:
  """التحقق الصارم من أن الرابط يوجه إلى المنشور/الفيديو/التغريدة بعينها وليس إلى الصفحة العامة أو تبويب فرعي."""
  u = clean_social_post_url(url)
  if not u or not u.startswith("http"):
    return False

  parsed = urllib.parse.urlparse(u)
  dom = parsed.netloc.lower()
  path = urllib.parse.unquote(parsed.path).strip("/")
  path_low = path.lower()
  qs = urllib.parse.parse_qs(parsed.query)

  is_fb = (
      platform == "فيسبوك"
      or "facebook.com" in dom
      or "fb.com" in dom
      or "fb.watch" in dom
  )
  is_x = platform == "إكس" or "x.com" in dom or "twitter.com" in dom
  is_yt = platform == "يوتيوب" or "youtube.com" in dom or "youtu.be" in dom

  if is_fb:
    if "fb.watch" in dom and len(path) >= 4:
      return True
    if any(
        bad in path_low
        for bad in [
            "plugins/page.php",
            "login",
            "sharer",
            "hashtag/",
            "public/",
            "pages/category",
            "search/posts",
            "search/top",
            "search/",
        ]
    ):
      return False



    if (qs.get("story_fbid") or [""])[0].strip() or (qs.get("fbid") or [""])[0].strip() or (qs.get("post_id") or [""])[0].strip():
      return True

    if path_low in ("permalink.php", "story.php"):
      s_fbid = (qs.get("story_fbid") or qs.get("id") or [""])[0].strip()
      return bool(s_fbid and len(s_fbid) >= 5)

    if path_low in ("photo.php", "photo", "photos"):
      fbid = (qs.get("fbid") or [""])[0].strip()
      return bool(fbid and len(fbid) >= 5)

    if path_low in ("watch", "watch/live", "video.php"):
      v_id = (qs.get("v") or [""])[0].strip()
      return bool(v_id and len(v_id) >= 5)

    parts = [p.strip() for p in path.split("/") if p.strip()]
    parts_low = [p.lower() for p in parts]

    if len(parts_low) >= 3 and parts_low[0] == "share" and parts_low[1] in ("p", "v", "r"):
      return len(parts[2]) >= 4

    tab_words = {
        "posts",
        "videos",
        "photos",
        "reels",
        "reel",
        "about",
        "community",
        "Featured",
        "featured",
        "live",
        "live_videos",
        "streams",
        "mentions",
        "reviews",
        "followers",
        "following",
        "photos_by",
        "photos_albums",
    }

    for post_kind in ("posts", "permalink", "videos", "reel", "reels", "photos"):
      if post_kind in parts_low:
        idx = parts_low.index(post_kind)
        tail_segs = [s.strip() for s in parts[idx + 1 :] if s.strip() and s.strip().lower() not in tab_words]
        if not tail_segs:
          return False
        for seg_cand in tail_segs:
          if (
              seg_cand.startswith("pfbid")
              or (seg_cand.isdigit() and len(seg_cand) >= 6)
              or ":" in seg_cand
              or len(seg_cand) >= 5
          ):
            return True
        return False

    if "events" in parts_low:
      idx = parts_low.index("events")
      if idx + 1 < len(parts) and parts[idx + 1].isdigit() and len(parts[idx + 1]) >= 7:
        return True
      return False

    return False

  if is_x:
    return bool(re.search(r"/(?:status|statuses)/\d{8,}", u, re.IGNORECASE))

  if is_yt:
    if "youtu.be/" in u.lower():
      m_yb = re.search(r"youtu\.be/([A-Za-z0-9_-]{11})", u)
      return bool(m_yb)
    if "watch" in path_low:
      v_param = (qs.get("v") or [""])[0].strip()
      return bool(re.match(r"^[A-Za-z0-9_-]{11}$", v_param))
    m_short = re.search(r"^shorts/([A-Za-z0-9_-]{11})(?:$|/)", path)
    if m_short:
      return True
    return False

  return True


def _is_fb_post_owned_by_target(
    post_url: str,
    handle: str = "",
    page_id: str = "",
    page_official_name: str = "",
    og_title: str = "",
) -> bool:
  """التحقق من ملكية الصفحة للمنشور مع رفض المنشورات التابعة لصفحات أخرى وعدم حجب منشورات الصفحة بسبب جدار تسجيل الدخول."""
  u = clean_social_post_url(post_url)
  if not u or not is_direct_social_post_url(u, "فيسبوك"):
    return False
  parsed = urllib.parse.urlparse(u)
  path = urllib.parse.unquote(parsed.path).strip("/")
  parts = [p.strip() for p in path.split("/") if p.strip()]
  parts_low = [p.lower() for p in parts]
  qs = urllib.parse.parse_qs(parsed.query)

  clean_handle = (handle or "").strip().lower().lstrip("@")
  if clean_handle.startswith("fb_") or clean_handle.isdigit():
    clean_handle = ""
  clean_cid = (page_id or "").strip().lower()
  valid_owners = {x for x in [clean_handle, clean_cid] if x and len(x) >= 2}

  def _matches_official_name(text_to_check: str) -> bool:
    if not text_to_check or not page_official_name:
      return False
    t_norm = normalize_arabic_for_dedup(text_to_check)
    n_norm = normalize_arabic_for_dedup(page_official_name)
    if n_norm and len(n_norm) >= 3 and n_norm in t_norm:
      return True
    n_words = [w for w in n_norm.split() if len(w) >= 3]
    if len(n_words) >= 2 and all(w in t_norm for w in n_words[:2]):
      return True
    if len(n_words) == 1 and n_words[0] in t_norm:
      return True
    return False

  # 1) إذا كان الرابط منشور مجموعة: facebook.com/groups/{group_id_or_slug}/posts/...
  if len(parts_low) >= 2 and parts_low[0] == "groups":
    grp_owner = parts_low[1]
    if valid_owners:
      return grp_owner in valid_owners
    return _matches_official_name(og_title)

  # 2) إذا كان الرابط بصيغة people/{name}/{id}/... أو pages/{name}/{id}/...
  if len(parts_low) >= 3 and parts_low[0] in ("people", "pages"):
    p_name = parts_low[1].replace("-", " ")
    p_id = parts_low[2]
    if valid_owners:
      if (p_id in valid_owners) or (parts_low[1] in valid_owners) or (p_name in valid_owners):
        return True
      if clean_cid and p_id.isdigit() and p_id != clean_cid:
        return False
    if page_official_name and (_matches_official_name(p_name) or _matches_official_name(og_title)):
      return True
    return not bool(clean_handle)

  # 3) إذا كان الرابط يحتوي على اسم الصفحة الناشرة في المسار: facebook.com/{owner}/(posts|videos|photos|reels)/...
  if len(parts_low) >= 2 and parts_low[1] in ("posts", "videos", "photos", "reels", "permalink"):
    url_owner = parts_low[0]
    if url_owner in valid_owners:
      return True
    # إذا كان لدينا معرف نصي للصفحة (مثل hespress) وكان صاحب الرابط معرفاً نصياً مختلفاً، نرفضه فوراً
    if clean_handle and not url_owner.isdigit() and url_owner != clean_handle:
      return False
    # إذا كان لدينا معرف رقمي للصفحة وكان صاحب الرابط معرفاً رقمياً مختلفاً، نرفضه فوراً
    if clean_cid and clean_cid.isdigit() and url_owner.isdigit() and url_owner != clean_cid:
      return False
    if page_official_name and (_matches_official_name(url_owner.replace(".", " ").replace("-", " ")) or _matches_official_name(og_title)):
      return True
    # إذا كان صاحب الرابط رقمياً ولدينا handle نصي فقط (حيث يحول فيسبوك اسم الصفحة إلى رقمها في بعض الروابط)، نقبله ما لم يتعارض
    if url_owner.isdigit() and clean_handle:
      return True
    return bool(valid_owners or not page_official_name)

  # 4) إذا كان الرابط بصيغة permalink.php?story_fbid=...&id={page_id}
  if parts_low and parts_low[0] in ("permalink.php", "story.php"):
    url_id = ((qs.get("id") or [""])[0]).strip().lower()
    if url_id and clean_cid and clean_cid.isdigit():
      return url_id == clean_cid
    if _matches_official_name(og_title):
      return True
    return True

  # 5) الروابط المختصرة مثل watch/?v= أو reel/ أو photo.php?fbid= أو share/
  if og_title:
    if clean_handle and clean_handle in og_title.lower():
      return True
    if _matches_official_name(og_title):
      return True

  return True


def is_summary_just_title(title: str, summary: str) -> bool:
  t = clean_display_text(title)
  s = clean_display_text(summary)
  if not s or len(s) < 35:
    return True
  if "يتناول موضوع: «" in s or "رصد قضائي:" in s or "رصد إعلامي قضائي:" in s:
    return True
  s_core = re.sub(r"^[^:]+:\s*", "", s).strip()
  t_words = set(re.findall(r"[\u0600-\u06FF]{3,}", t))
  s_words = set(re.findall(r"[\u0600-\u06FF]{3,}", s_core))
  if not s_words:
    return True
  overlap = len(t_words & s_words) / max(1, len(s_words))
  if overlap > 0.82 and len(s_core) <= len(t) + 25:
    return True
  return False


def is_strictly_judicial_and_clean(
    title: str,
    snippet: str = "",
    url: str = "",
    keywords_input: str = "",
    is_target: bool = False,
    is_international: bool = False,
) -> bool:
  """فحص ذكي متعدد اللغات (عربي، فرنسي، إسباني):
  1) التحقق الصارم من البعد القضائي/القانوني (وطني أو دولي).
  2) قبول الأخبار الدولية ذات الطابع القضائي العام (CJUE, CPI, CIJ, المحاكم الدولية).
  3) قبول الأخبار الدولية التي تتطرق للمغرب بشكل مباشر أو تشير إليه ضمنياً (الصحافة الفرنسية، الإسبانية، والجزائرية)."""
  t_clean = clean_display_text(title)
  s_clean = clean_display_text(snippet)
  u_clean = str(url or "").lower()
  combined = f"{t_clean} {s_clean}".lower()
  combined_with_url = f"{combined} {u_clean}"

  for bad_word in BLOCKED_INAPPROPRIATE_TERMS:
    if bad_word in combined_with_url:
      return False

  if len(t_clean) < 3 and len(s_clean) < 3:
    return False

  if url:
    u_unwrapped = clean_social_post_url(url)
    u_dom = urllib.parse.urlparse(u_unwrapped).netloc.lower()
    if any(
        d in u_dom
        for d in [
            "facebook.com",
            "fb.com",
            "fb.watch",
            "x.com",
            "twitter.com",
            "youtube.com",
            "youtu.be",
        ]
    ):
      if not is_direct_social_post_url(u_unwrapped):
        return False

  custom_kws = [
      k.strip().lower()
      for k in re.split(r"[,،\n]+", str(keywords_input or ""))
      if k.strip()
  ]
  if custom_kws:
    if not any(k in combined for k in custom_kws):
      return False

  if is_target:
    return True

  # 1) فحص الطابع القضائي (وطني، دولي، أو متعدد اللغات)
  has_strict_judicial = any(term.lower() in combined for term in STRICT_JUDICIAL_UNAMBIGUOUS)
  has_general_judicial = any(term.lower() in combined for term in JUDICIAL_GENERAL_TERMS)
  has_intl_judicial = any(term.lower() in combined for term in INTERNATIONAL_JUDICIAL_TERMS)

  is_judicial = has_strict_judicial or has_general_judicial or has_intl_judicial

  # 2) فحص البعد المغربي (صريح أو ضمني باللغات الثلاث)
  has_morocco_ctx = (
      any(m.lower() in combined_with_url for m in MOROCCAN_CONTEXT_TERMS)
      or any(m.lower() in combined_with_url for m in MOROCCO_EXPLICIT_AND_IMPLICIT_TERMS)
      or ".ma/" in u_clean
      or any(s["domain"] in u_clean for s in MOROCCAN_PRESS_SITES)
  )

  # أ) إذا كان المصدر صحافة دولية أو أجنبية (فرنسية، إسبانية، جزائرية، دولية):
  is_intl_source = (
      is_international
      or any(s["domain"] in u_clean for s in INTERNATIONAL_PRESS_SITES)
  )

  if is_intl_source:
    if has_morocco_ctx and is_judicial:
      return True
    if has_morocco_ctx:
      implicit_indicators = [
          "صحراء", "sahara", "cjue", "صيد", "pêche", "pesca", "peche", "pegasus",
          "سبتة", "ceuta", "مليلية", "melilla", "كركرات", "guerguerat", "مذكرة", "mandat",
          "تسليم", "extradition", "محكمة", "tribunal", "cour", "قضاء", "justice", "homicidio",
          "drogue", "drogas", "police", "امن", "أمن", "حدود", "frontière", "frontera"
      ]
      if any(ind in combined_with_url for ind in implicit_indicators):
        return True
    if has_intl_judicial and ("cjue" in combined or "عدل دولية" in combined or "جنائية دولية" in combined or "cour internationale" in combined or "cour pénale" in combined):
      return True
    return False

  # ب) بالنسبة للمصادر الوطنية العامة: يلزم حد أدنى من الحروف العربية والبعد القضائي
  arabic_chars = re.findall(r"[\u0600-\u06FF]", f"{t_clean} {s_clean}")
  if len(arabic_chars) < 5:
    return False

  if has_strict_judicial:
    return True

  if has_general_judicial and has_morocco_ctx:
    return True

  return False


def parse_custom_target_identity(target_url: str) -> dict:
  raw_u = str(target_url or "").strip()
  if not raw_u:
    return {}

  # دعم معرفات قنوات يوتيوب المباشرة (UC...) ومعرفات (@handle) فوراً كقنوات يوتيوب رسمية
  if re.match(r"^UC[A-Za-z0-9_-]{22}$", raw_u):
    return {
        "raw_url": f"https://www.youtube.com/channel/{raw_u}",
        "domain": "youtube.com",
        "platform": "يوتيوب",
        "handle": "",
        "channel_id": raw_u,
        "official_name_hint": "",
        "is_name_target": False,
        "display_label": raw_u,
        "target_tag": f"#v4target=yt_{raw_u.lower()}",
    }
  if re.match(r"^@[A-Za-z0-9_.-]{2,}$", raw_u):
    h_clean = raw_u.lstrip("@")
    return {
        "raw_url": f"https://www.youtube.com/@{h_clean}",
        "domain": "youtube.com",
        "platform": "يوتيوب",
        "handle": h_clean,
        "channel_id": "",
        "official_name_hint": h_clean,
        "is_name_target": False,
        "display_label": raw_u,
        "target_tag": f"#v4target=yt_{h_clean.lower()}",
    }

  # دعم البحث المباشر باسم القناة أو الصفحة أو اسم صاحبها (بدون رابط)
  is_url_like = bool(
      "://" in raw_u
      or re.search(
          r"(?:^|\b)(?:youtube\.com|youtu\.be|facebook\.com|fb\.com|fb\.watch|x\.com|twitter\.com|tiktok\.com|instagram\.com|linkedin\.com|[a-zA-Z0-9-]+\.(?:com|ma|net|org|info|tv|me|io))\b",
          raw_u,
          re.IGNORECASE,
      )
  )
  if not is_url_like:
    clean_name = raw_u
    plat_hint = "شامل"
    for prefix_map, p_val in [
        (("يوتيوب:", "youtube:", "قناة يوتيوب", "يوتيوب"), "يوتيوب"),
        (("فيسبوك:", "فايسبوك:", "facebook:", "صفحة فيسبوك", "فيسبوك", "فايسبوك"), "فيسبوك"),
        (("إكس:", "اكس:", "تويتر:", "x:", "twitter:"), "إكس"),
    ]:
      for pref in prefix_map:
        if clean_name.lower().startswith(pref):
          plat_hint = p_val
          clean_name = clean_name[len(pref) :].strip(" :-–—")
          break
    clean_name = clean_name.strip() or raw_u.strip()
    tag_k = urllib.parse.quote(f"name_{clean_name.lower()}", safe="")
    return {
        "raw_url": clean_name,
        "domain": "",
        "platform": plat_hint,
        "handle": clean_name.lstrip("@") if clean_name.startswith("@") else "",
        "channel_id": "",
        "official_name_hint": clean_name.lstrip("@"),
        "is_name_target": True,
        "display_label": clean_name,
        "target_tag": f"#v4target={tag_k}",
    }

  full_u = raw_u if "://" in raw_u else f"https://{raw_u}"
  parsed = urllib.parse.urlparse(full_u)
  domain = (
      parsed.netloc.lower()
      .replace("www.", "")
      .replace("m.", "")
      .replace("web.", "")
      .replace("mbasic.", "")
  )
  path_parts = [
      urllib.parse.unquote(p).strip()
      for p in parsed.path.strip("/").split("/")
      if p.strip()
  ]
  qs = urllib.parse.parse_qs(parsed.query)

  if "youtube.com" in domain or "youtu.be" in domain:
    platform = "يوتيوب"
    base_domain = "youtube.com"
  elif "facebook.com" in domain or "fb.com" in domain or "fb.watch" in domain:
    platform = "فيسبوك"
    base_domain = "facebook.com"
  elif "x.com" in domain or "twitter.com" in domain:
    platform = "إكس"
    base_domain = "x.com"
  elif "tiktok.com" in domain:
    platform = "أخرى"
    base_domain = "tiktok.com"
  elif "instagram.com" in domain:
    platform = "أخرى"
    base_domain = "instagram.com"
  elif "linkedin.com" in domain:
    platform = "أخرى"
    base_domain = "linkedin.com"
  else:
    platform = "الصحف"
    base_domain = domain

  handle = ""
  channel_id = ""
  official_name_hint = ""
  display_label = domain

  if platform == "يوتيوب":
    for idx, seg in enumerate(path_parts):
      if seg.startswith("@"):
        handle = seg.lstrip("@")
        display_label = seg
        break
      if seg == "channel" and idx + 1 < len(path_parts):
        channel_id = path_parts[idx + 1]
        display_label = channel_id
        break
      if seg in ("c", "user") and idx + 1 < len(path_parts):
        handle = path_parts[idx + 1]
        display_label = handle
        break
      if seg.startswith("UC") and len(seg) >= 20:
        channel_id = seg
        display_label = seg
        break
      if seg.lower() not in GENERIC_SOCIAL_SEGMENTS and not handle:
        handle = seg
        display_label = seg
  elif platform in ("فيسبوك", "إكس", "أخرى"):
    if "id" in qs and qs["id"]:
      channel_id = qs["id"][0].strip()
      handle = ""
      display_label = f"fb_{channel_id}"
    elif len(path_parts) >= 2 and path_parts[0].lower() == "p":
      # روابط فيسبوك الحديثة بصيغة: facebook.com/p/Page-Name-100064581234567/
      raw_p_seg = path_parts[1].lstrip("@")
      m_pid_tail = re.search(r"^(.*?)-(\d{8,})$", raw_p_seg)
      if m_pid_tail:
        official_name_hint = m_pid_tail.group(1).replace("-", " ").strip()
        channel_id = m_pid_tail.group(2).strip()
        handle = ""
        display_label = official_name_hint or f"fb_{channel_id}"
      else:
        official_name_hint = raw_p_seg.replace("-", " ").strip()
        handle = raw_p_seg
        display_label = official_name_hint
    elif len(path_parts) >= 2 and path_parts[0].lower() in (
        "people",
        "pages",
        "company",
        "in",
        "groups",
    ):
      raw_seg1 = path_parts[1].lstrip("@")
      m_pid_tail = re.search(r"^(.*?)-(\d{8,})$", raw_seg1)
      if m_pid_tail:
        official_name_hint = m_pid_tail.group(1).replace("-", " ").strip()
        channel_id = m_pid_tail.group(2).strip()
      else:
        official_name_hint = raw_seg1.replace("-", " ")
      display_label = official_name_hint or raw_seg1
      if len(path_parts) >= 3 and path_parts[2].isdigit():
        channel_id = path_parts[2]
      elif path_parts[0].lower() == "groups":
        handle = path_parts[1]
    elif len(path_parts) >= 2 and path_parts[0].lower() == "share":
      # رابط مشاركة فيسبوك (share/...) يحتاج إلى فك التوجيه أولاً لمعرفة اسم ومعرف الصفحة الحقيقي
      handle = ""
      display_label = f"fb_share_{path_parts[-1]}"
    else:
      for seg in path_parts:
        if seg.lower() not in GENERIC_SOCIAL_SEGMENTS:
          m_pid_tail = re.search(r"^(.*?)-(\d{8,})$", seg)
          if seg.isdigit() and len(seg) >= 8:
            channel_id = seg
            display_label = f"fb_{seg}"
          elif m_pid_tail and platform == "فيسبوك":
            official_name_hint = m_pid_tail.group(1).replace("-", " ").strip()
            channel_id = m_pid_tail.group(2).strip()
            handle = ""
            display_label = official_name_hint or f"fb_{channel_id}"
          else:
            handle = seg.lstrip("@")
            display_label = handle
          break
  else:
    display_label = domain
    if path_parts:
      handle = path_parts[0]

  target_tag_key = urllib.parse.quote(
      (display_label or handle or channel_id or base_domain).lower(), safe=""
  )

  return {
      "raw_url": full_u,
      "domain": base_domain,
      "platform": platform,
      "handle": handle,
      "channel_id": channel_id,
      "official_name_hint": official_name_hint,
      "is_name_target": False,
      "display_label": display_label or base_domain,
      "target_tag": f"#v4target={target_tag_key}",
  }


def belongs_to_custom_target(item: dict, target_info: dict) -> bool:
  if not target_info or not item:
    return False

  raw_item_url = str(item.get("url") or "").strip()
  raw_item_url_low = raw_item_url.lower()
  u = clean_social_post_url(raw_item_url)
  item_plat = item.get("platform", "")
  t_plat = target_info.get("platform", "")
  handle = (target_info.get("handle") or "").strip()

  # 1) رفض قاطع لأي رابط على يوتيوب أو فيسبوك أو إكس يوجه إلى الصفحة الرئيسية للقناة/الصفحة بدلاً من الفيديو/المنشور بعينه
  if item_plat in ("يوتيوب", "فيسبوك", "إكس") or t_plat in ("يوتيوب", "فيسبوك", "إكس"):
    check_plat = item_plat if item_plat in ("يوتيوب", "فيسبوك", "إكس") else t_plat
    if not is_direct_social_post_url(u, check_plat):
      return False

  # 2) تطهير أي نتائج قديمة من النسخ السابقة
  if any(old_t in raw_item_url_low for old_t in ("#target=", "#v2target=", "#v3target=")) and "#v4target=" not in raw_item_url_low:
    return False

  # 3) التحقق من وسم الهدف المخصص الموثق #v4target=
  t_tag = (target_info.get("target_tag") or "").lower()
  if t_tag and t_tag in raw_item_url_low:
    return True

  return False


def belongs_to_any_custom_target(item: dict, targets_list: list) -> bool:
  if not targets_list:
    return False
  for t in targets_list:
    t_info = parse_custom_target_identity(t.get("url", ""))
    if t_info and belongs_to_custom_target(item, t_info):
      return True
  return False


def _unwrap_any_redirect_url(url: str) -> str:
  u = clean_social_post_url(url or "")
  if "bing.com/news/apiclick" in u.lower() and "url=" in u.lower():
    try:
      qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
      if qs.get("url"):
        u = qs["url"][0].strip()
    except Exception:
      pass
  return u


def detect_article_country_and_topic(title: str, snippet: str, url: str, source_name: str, platform: str) -> tuple:
  """استنتاج دقيق وحتمي لبلد المصدر (المغرب، فرنسا، إسبانيا، الجزائر، دولي)
  وموضوع الخبر (يتطرق للمغرب، قضاء دولي، قضايا وتسليم واتفاقيات، شؤون قضائية ومحاكم)."""
  t_c = clean_display_text(title).lower()
  s_c = clean_display_text(snippet).lower()
  u_unwrapped = _unwrap_any_redirect_url(url)
  u_c = str(u_unwrapped or "").lower()
  try:
    dom = urllib.parse.urlparse(u_c).netloc.lower().replace("www.", "")
  except Exception:
    dom = ""
  src_c = clean_display_text(source_name).lower()
  combined = f"{t_c} {s_c} {u_c} {src_c}"

  # 1) استنتاج الدولة بدقة عالية (دون افتراض خاطئ لفرنسا)
  country = ""

  # التحقق أولاً من النطاقات الصريحة
  if any(d in dom for d in MOROCCAN_EXTRA_DOMAINS) or dom.endswith(".ma"):
    country = "المغرب"
  elif any(d in dom for d in FRENCH_MEDIA_DOMAINS) or dom.endswith(".fr"):
    country = "فرنسا"
  elif any(d in dom for d in SPANISH_MEDIA_DOMAINS) or dom.endswith(".es"):
    country = "إسبانيا"
  elif any(d in dom for d in ALGERIAN_MEDIA_DOMAINS) or dom.endswith(".dz"):
    country = "الجزائر"
  elif any(d in dom for d in US_MEDIA_DOMAINS):
    country = "الولايات المتحدة"
  elif any(d in dom for d in GLOBAL_MEDIA_DOMAINS):
    country = "دولي"

  # التحقق عبر اسم المصدر في INTERNATIONAL_PRESS_SITES أو الأسماء الشائعة
  if not country:
    for s_info in INTERNATIONAL_PRESS_SITES:
      if (s_info["domain"] in u_c) or (s_info["name"].lower() in src_c):
        country = s_info.get("country", "")
        break

  if not country:
    if any(k in src_c for k in ("فرنسا", "le monde", "figaro", "france 24", "france24", "rfi", "afp", "mediapart", "libération", "liberation", "jeune afrique", "لوموند", "لوفيغارو", "فرانس 24", "فرانس برس")):
      country = "فرنسا"
    elif any(k in src_c for k in ("إسبانيا", "اسبانيا", "el país", "elpais", "el mundo", "abc", "la razón", "lavanguardia", "el confidencial", "efe", "europa press", "eldiario", "إل باييس", "إل موندو", "إيفي")):
      country = "إسبانيا"
    elif any(k in src_c for k in ("الجزائر", "جزائر", "el watan", "tsa", "echorouk", "el khabar", "ennahar", "aps", "الشروق", "الخبر", "النهار", "الإذاعة الجزائرية")):
      country = "الجزائر"
    elif any(k in src_c for k in ("أمريكا", "الولايات المتحدة", "new york times", "nytimes", "washington post", "wall street", "wsj", "ap news", "associated press", "cnn", "politico", "npr", "bloomberg", "al-monitor", "usa today")):
      country = "الولايات المتحدة"
    elif any(k in src_c for k in ("دولي", "الجزيرة", "bbc", "بي بي سي", "رويترز", "reuters", "dw", "دويتشه", "الشرق الأوسط", "إندبندنت", "euronews", "يورونيوز", "العربية", "سكاي نيوز", "cjue", "cij", "cpi", "محكمة العدل")):
      country = "دولي"
    elif any(s["name"].lower() in src_c for s in MOROCCAN_PRESS_SITES):
      country = "المغرب"

  if not country:
    country = "دولي" if platform == "صحافة دولية" else "المغرب"

  # 2) استنتاج الموضوع
  topic = "شؤون قضائية ومحاكم"

  has_major_intl_court = any(term.lower() in combined for term in [
      "محكمة العدل الدولية", "المحكمة الجنائية الدولية", "محكمة العدل الأوروبية", "cjue", "cpi", "cij",
      "cour internationale", "cour pénale", "tribunal internacional", "corte penal", "tjue"
  ])

  morocco_direct_keywords = [
      "المغرب", "مغربي", "مغربية", "مغاربة", "المغاربة", "المملكة المغربية", "الرباط", "الدار البيضاء",
      "مراكش", "طنجة", "فاس", "أكادير", "العيون", "الداخلة", "الناظور", "تطوان", "وجدة",
      "maroc", "marocain", "marocaine", "marocains", "marruecos", "marroquí", "marroqui", "morocco", "moroccan",
      "الصحراء المغربية", "نزاع الصحراء", "sahara occidental", "western sahara", "minurso", "المينورسو",
      "سبتة", "مليلية", "ceuta", "melilla", "كركرات", "guerguerat", "pegasus", "بيغاسوس",
      "اتفاقية الصيد البحري", "الاتفاق الفلاحي", "accord de pêche", "accord agricole", "acuerdo de pesca",
      "تسليم المطلوبين إلى المغرب", "extradition vers le maroc", "extradición a marruecos",
  ]
  has_morocco_direct = any(m.lower() in combined for m in morocco_direct_keywords)

  if has_morocco_direct and (country != "المغرب"):
    topic = "يتطرق للمغرب"
  elif has_major_intl_court:
    topic = "قضاء دولي"
  elif any(term.lower() in combined for term in [
      "تسليم", "extradition", "extradición", "mandat d'arrêt", "orden de detención", "مذكرة توقيف",
      "صيد", "pêche", "pesca", "حدود", "frontière", "frontera", "سبتة", "مليلية", "ceuta", "melilla", "narcotráfico", "drogue"
  ]):
    topic = "قضايا وتسليم واتفاقيات"

  return country, topic


def normalize_press_platform_and_source(entry: dict) -> dict:
  """ضمان عدم اختلاط الصحافة الوطنية المغربية بالصحافة الدولية أبداً بناءً على النطاق واسم المصدر."""
  if not isinstance(entry, dict):
    return entry
  plat = entry.get("platform", "الصحف")
  if plat not in ("الصحف", "صحافة دولية"):
    return entry
  country, _ = detect_article_country_and_topic(
      entry.get("title", ""),
      entry.get("raw_snippet", ""),
      entry.get("url", ""),
      entry.get("source_name", ""),
      plat,
  )
  if country in ("فرنسا", "إسبانيا", "الجزائر", "الولايات المتحدة", "دولي"):
    entry["platform"] = "صحافة دولية"
  elif country == "المغرب":
    entry["platform"] = "الصحف"
  return entry


def _is_predominantly_arabic(text: str) -> bool:
  if not text:
    return False
  ar_count = len(re.findall(r"[\u0600-\u06FF]", text))
  lat_count = len(re.findall(r"[A-Za-zÀ-ÿ]", text))
  if ar_count >= 12 and ar_count >= lat_count * 0.5:
    return True
  if ar_count >= 6 and lat_count < 6:
    return True
  return False


def translate_text_to_arabic_live(text: str, source_lang: str = "auto") -> str:
  """ترجمة فورية ودقيقة للنصوص والعناوين الأجنبية (الفرنسية، الإسبانية، الإنجليزية) إلى العربية الفصحى عبر 4 مسارات متتابعة."""
  txt = clean_display_text(text or "")
  if not txt or len(txt) < 3:
    return txt
  if _is_predominantly_arabic(txt):
    return txt

  cache_k = f"{source_lang}::{txt[:300]}"
  if cache_k in _TRANSLATION_CACHE:
    return _TRANSLATION_CACHE[cache_k]

  # 1) Google Translate POST (يتجاوز قيود طول الرابط GET)
  try:
    r_gt = requests.post(
        f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={urllib.parse.quote(source_lang)}&tl=ar&dt=t",
        data={"q": txt[:2000]},
        headers=DEFAULT_HEADERS,
        timeout=5.0,
    )
    if r_gt.status_code == 200:
      data_gt = r_gt.json()
      if isinstance(data_gt, list) and data_gt and isinstance(data_gt[0], list):
        translated_parts = [str(seg[0]) for seg in data_gt[0] if isinstance(seg, list) and seg and seg[0]]
        joined_ar = clean_display_text("".join(translated_parts))
        if joined_ar and len(re.findall(r"[\u0600-\u06FF]", joined_ar)) >= 4:
          _TRANSLATION_CACHE[cache_k] = joined_ar
          return joined_ar
  except Exception:
    pass

  # 2) Google Translate Chrome-Extension Endpoint (بديل موثوق)
  try:
    r_c5 = requests.get(
        f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={urllib.parse.quote(source_lang)}&tl=ar&q={urllib.parse.quote(txt[:1200])}",
        headers=DEFAULT_HEADERS,
        timeout=4.5,
    )
    if r_c5.status_code == 200:
      d_c5 = r_c5.json()
      joined_c5 = ""
      if isinstance(d_c5, list):
        if d_c5 and isinstance(d_c5[0], list):
          joined_c5 = clean_display_text(str(d_c5[0][0]))
        elif d_c5 and isinstance(d_c5[0], str):
          joined_c5 = clean_display_text(" ".join(str(x) for x in d_c5))
      if joined_c5 and len(re.findall(r"[\u0600-\u06FF]", joined_c5)) >= 4:
        _TRANSLATION_CACHE[cache_k] = joined_c5
        return joined_c5
  except Exception:
    pass

  # 3) Free Translate API (ftapi.pythonanywhere.com)
  try:
    r_ft = requests.get(
        f"https://ftapi.pythonanywhere.com/translate?dl=ar&text={urllib.parse.quote(txt[:1000])}",
        headers=DEFAULT_HEADERS,
        timeout=4.5,
    )
    if r_ft.status_code == 200:
      d_ft = r_ft.json()
      ft_txt = clean_display_text(d_ft.get("destination-text") or "")
      if ft_txt and len(re.findall(r"[\u0600-\u06FF]", ft_txt)) >= 4:
        _TRANSLATION_CACHE[cache_k] = ft_txt
        return ft_txt
  except Exception:
    pass

  # 4) MyMemory Translation API
  try:
    sl_mm = source_lang if source_lang in ("fr", "es", "en") else "fr"
    if source_lang == "auto":
      low_t = txt.lower()
      if any(w in low_t for w in ("tribunal supremo", "audiencia nacional", "marruecos", "españa", "fiscalía", "sentencia", "detención", " del ", " los ", " las ")):
        sl_mm = "es"
      elif any(w in low_t for w in ("the ", "and ", "court ", "morocco", "with ", "from ", "justice ", "supreme ")):
        sl_mm = "en"
    mm_url = f"https://api.mymemory.translated.net/get?q={urllib.parse.quote(txt[:480])}&langpair={sl_mm}|ar"
    r_mm = requests.get(mm_url, headers=DEFAULT_HEADERS, timeout=4.5)
    if r_mm.status_code == 200:
      mm_data = r_mm.json()
      mm_txt = clean_display_text((mm_data.get("responseData") or {}).get("translatedText") or "")
      if mm_txt and "MYMEMORY WARNING" not in mm_txt.upper() and len(re.findall(r"[\u0600-\u06FF]", mm_txt)) >= 4:
        _TRANSLATION_CACHE[cache_k] = mm_txt
        return mm_txt
  except Exception:
    pass

  return ""


def translate_foreign_title_to_arabic_rulebased(foreign_title: str) -> str:
  """ترجمة العنوان الأجنبي إلى العربية عبر محرك الترجمة الحي أولاً، ثم القاموس القضائي عند تعذر الاتصال."""
  if not foreign_title:
    return ""
  txt = clean_display_text(foreign_title)
  if _is_predominantly_arabic(txt):
    return txt

  # تنظيف اسم الجريدة الملحق بالعنوان قبل الترجمة
  txt_clean = re.sub(r"\s*[-|•–—]\s*(?:Le Monde|Le Figaro|El País|El Mundo|Libération|France 24|RFI|ABC|La Razón|El Confidencial|Echorouk|El Watan|Mediapart|Jeune Afrique|EFE|Europa Press).*$", "", txt, flags=re.IGNORECASE).strip()

  live_ar = translate_text_to_arabic_live(txt_clean or txt)
  if live_ar:
    return live_ar

  low = txt_clean.lower()
  matched_terms = []
  for term_raw, ar_term in sorted(COMPREHENSIVE_FR_ES_TRANSLATIONS.items(), key=lambda x: len(x[0]), reverse=True):
    if term_raw in low:
      matched_terms.append(ar_term)
      low = low.replace(term_raw, " ")
      if len(matched_terms) >= 3:
        break

  if matched_terms:
    main_action = matched_terms[0]
    sub_detail = (" بخصوص " + matched_terms[1]) if len(matched_terms) > 1 else ""
    third_detail = (" و" + matched_terms[2]) if len(matched_terms) > 2 else ""
    return f"{main_action}{sub_detail}{third_detail}"

  return txt



def _has_morocco_reference(text: str) -> bool:
  if not text:
    return False
  low = clean_display_text(text).lower()
  return any(
      m.lower() in low
      for m in (
          "المغرب", "مغربي", "مغربية", "مغاربة", "المغاربة", "المملكة المغربية", "الرباط",
          "maroc", "marocain", "marocaine", "marruecos", "marroquí", "morocco", "moroccan",
          "الصحراء", "sahara", "سبتة", "مليلية", "ceuta", "melilla", "كركرات", "guerguerat",
          "بيغاسوس", "pegasus", "المينورسو", "minurso", "اتفاقية الصيد", "accord de pêche",
      )
  )


def _extract_morocco_focused_sentences(raw_text: str) -> str:
  """استخراج الجمل من المتن الأصلي (الأجنبي أو العربي) التي تتحدث عن المغرب أولاً قبل ترجمتها وتلخيصها."""
  if not raw_text:
    return ""
  sents = [
      seg.strip()
      for seg in re.split(r"(?<=[.!؟\n])\s+", raw_text)
      if len(seg.strip()) > 15
  ]
  if not sents:
    return raw_text[:1200]
  ma_sents = [s for s in sents if _has_morocco_reference(s)]
  other_sents = [s for s in sents if s not in ma_sents]
  if ma_sents:
    return " ".join(ma_sents[:3] + other_sents[:1])[:1400]
  return " ".join(sents[:3])[:1200]


def _extract_morocco_focused_sentences_ar(translated_body: str, orig_text: str, is_international: bool = True) -> str:
  """استخلاص الجمل العربية التي تركز على صلة الخبر الدولي بالمغرب وتقديمها في صدارة الملخص."""
  if not translated_body:
    return ""
  sentences = [
      seg.strip()
      for seg in re.split(r"(?<=[.!؟\n])\s+", translated_body)
      if len(seg.strip()) > 16
  ]
  if not sentences:
    return translated_body[:450]

  ma_sents = [
      s for s in sentences
      if any(k in s for k in ("المغرب", "مغربي", "مغربية", "المغاربة", "الرباط", "الدار البيضاء", "الصحراء", "سبتة", "مليلية", "طنجة", "مراكش", "فاس", "أكادير", "العيون", "الداخلة"))
  ]
  other_sents = [s for s in sentences if s not in ma_sents]

  if ma_sents:
    ordered = ma_sents[:2] + other_sents[:1]
    res = " ".join(ordered)
  else:
    res = " ".join(sentences[:3])
    if is_international and _has_morocco_reference(orig_text) and not any(k in res for k in ("المغرب", "مغربي", "مغربية", "المغاربة")):
      res = f"فيما يتعلق بالمغرب: {res}"

  return res[:450] + ("..." if len(res) > 450 else "")


def translate_foreign_snippet_to_arabic_rulebased(snippet: str, title: str, source_name: str, is_international: bool = True) -> str:
  """ترجمة متن الخبر الأجنبي إلى العربية الفصحى مع إعطاء الأولوية للجمل التي تتطرق للمغرب."""
  s_clean = clean_display_text(snippet or "")
  t_clean = clean_display_text(title or "")
  prioritized_source = _extract_morocco_focused_sentences(s_clean) if len(s_clean) > len(t_clean) + 10 else f"{t_clean}. {s_clean}".strip(". ")

  live_body_ar = translate_text_to_arabic_live(prioritized_source[:1500])
  if live_body_ar and len(live_body_ar) >= 20 and _is_predominantly_arabic(live_body_ar):
    return _extract_morocco_focused_sentences_ar(live_body_ar, f"{t_clean} {s_clean}", is_international=is_international)

  t_ar = translate_foreign_title_to_arabic_rulebased(t_clean)
  if t_ar and _is_predominantly_arabic(t_ar):
    if is_international and _has_morocco_reference(f"{t_clean} {s_clean}") and not any(k in t_ar for k in ("المغرب", "مغربي", "مغربية")):
      return f"يتناول الخبر ما يتعلق بالمغرب بخصوص: {t_ar}."
    return f"{t_ar}."
  return t_ar or s_clean[:420] or t_clean


def build_extractive_arabic_summary(
    title: str, snippet: str, platform: str, source_name: str
) -> str:
  t_clean = clean_display_text(title)
  s_clean = clean_display_text(snippet)
  is_intl = (platform == "صحافة دولية")

  # إذا كان المتن بلغة أجنبية، نترجم المتن الفعلي للخبر نفسه مع التركيز على الجمل المتعلقة بالمغرب
  if s_clean and not _is_predominantly_arabic(s_clean):
    translated_body = translate_foreign_snippet_to_arabic_rulebased(s_clean, t_clean, source_name or platform, is_international=is_intl)
    if translated_body and _is_predominantly_arabic(translated_body):
      return translated_body

  if not _is_predominantly_arabic(f"{t_clean} {s_clean}"):
    return translate_foreign_snippet_to_arabic_rulebased(s_clean, t_clean, source_name or platform, is_international=is_intl)

  if s_clean and t_clean:
    if s_clean.startswith(t_clean):
      s_clean = s_clean[len(t_clean) :].lstrip(" -–—:•|.")
    elif len(t_clean) > 25 and t_clean[:25] in s_clean[:40]:
      idx = s_clean.find(t_clean[:25])
      s_clean = s_clean[idx + len(t_clean) :].lstrip(" -–—:•|.")

  s_clean = re.sub(
      r"^(\d{1,2}\s+[^\s]+\s+20\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2}|\d+\s*(?:hours?|days?|minutes?|ساعات|ساعة|يوم|أيام|دقيقة)\s*(?:ago)?)\s*[-–—·•:]\s*",
      "",
      s_clean,
      flags=re.IGNORECASE,
  ).strip()

  if s_clean and len(s_clean) >= 35 and s_clean.lower() != t_clean.lower():
    sentences = [
        seg.strip()
        for seg in re.split(r"(?<=[.!؟\n])\s+", s_clean)
        if len(seg.strip()) > 20 and seg.strip() != t_clean
    ]
    if sentences:
      if is_intl and _has_morocco_reference(f"{t_clean} {s_clean}"):
        return _extract_morocco_focused_sentences_ar(" ".join(sentences), f"{t_clean} {s_clean}", is_international=True)
      summary_txt = " ".join(sentences[:3])
      return summary_txt[:450] + ("..." if len(summary_txt) > 450 else "")
    return s_clean[:450] + ("..." if len(s_clean) > 450 else "")

  return s_clean or t_clean


def get_fallback_thumbnail_data_uri(platform: str, source_name: str = "") -> str:
  themes = {
      "الصحف": ("#064e3b", "#10b981", "PRESS", "⚖️ صحافة قضائية"),
      "صحافة دولية": ("#0c4a6e", "#38bdf8", "INTL PRESS", "🌍 صحافة دولية"),
      "فيسبوك": ("#1e3a8a", "#3b82f6", "FACEBOOK", "🟦 منشور فيسبوك"),
      "إكس": ("#0f172a", "#94a3b8", "X / TWITTER", "⬛ تغريدة إكس"),
      "يوتيوب": ("#7f1d1d", "#ef4444", "YOUTUBE", "🟥 فيديو يوتيوب"),
      "أخرى": ("#4c1d95", "#a855f7", "SOCIAL", "🟪 تواصل اجتماعي"),
  }
  bg1, accent, en_lbl, ar_lbl = themes.get(
      platform, ("#0f172a", "#38bdf8", "JUSTICE", "⚖️ رصد قضائي")
  )
  src_short = html.escape(clean_display_text(source_name or platform)[:18])
  svg = (
      f'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200" viewBox="0 0 320 200">'
      f"<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
      f"<stop offset='0%' stop-color='{bg1}'/><stop offset='100%' stop-color='#090d16'/>"
      f"</linearGradient></defs>"
      f"<rect width='320' height='200' rx='14' fill='url(#g)'/>"
      f"<circle cx='270' cy='40' r='55' fill='{accent}' fill-opacity='0.12'/>"
      f"<circle cx='45' cy='165' r='45' fill='{accent}' fill-opacity='0.1'/>"
      f"<rect x='16' y='16' width='288' height='168' rx='10' fill='none' stroke='{accent}' stroke-opacity='0.35' stroke-width='1.5'/>"
      f"<text x='160' y='78' text-anchor='middle' fill='{accent}' font-family='Cairo, sans-serif' font-size='15' font-weight='800'>{en_lbl}</text>"
      f"<text x='160' y='115' text-anchor='middle' fill='#f8fafc' font-family='Cairo, sans-serif' font-size='20' font-weight='900'>{ar_lbl}</text>"
      f"<text x='160' y='148' text-anchor='middle' fill='#cbd5e1' font-family='Cairo, sans-serif' font-size='14' font-weight='700'>{src_short}</text>"
      f"</svg>"
  )
  b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
  return f"data:image/svg+xml;base64,{b64}"


def extract_thumbnail_for_item(
    url: str, raw_html_desc: str = "", platform: str = "الصحف"
) -> str:
  u = strip_internal_url_fragments(url)
  m_yt = re.search(
      r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([a-zA-Z0-9_-]{11})",
      u,
  )
  if m_yt:
    return f"https://i.ytimg.com/vi/{m_yt.group(1)}/hqdefault.jpg"

  if raw_html_desc:
    m_img = re.search(
        r'<img[^>]+src=["\'](https?://[^"\'>\s]+)["\']',
        str(raw_html_desc),
        re.IGNORECASE,
    )
    if m_img:
      img_u = html.unescape(m_img.group(1).strip())
      if not any(
          skip in img_u.lower()
          for skip in [
              "1x1",
              "pixel",
              "tracker",
              "blank.gif",
              "googleusercontent.com/J6_coFbogxhRI9iM864NL_liGXvsQp2AupsKei7z0cNNfDvGUmWUy20nuUhkREQyrpY4bEeIBuc",
          ]
      ):
        return img_u

  return ""


def extract_date_from_url_or_text(
    url: str,
    text_snippet: str = "",
    raw_date: str = "",
    fallback_offset_sec: int = 3600,
):
  now_ts = time.time()

  if raw_date and str(raw_date).strip():
    d_str, d_ts = parse_any_date(str(raw_date).strip(), fallback_offset_sec=0)
    if d_ts > 0 and abs(now_ts - d_ts) > 5:
      return d_str, d_ts

  if url:
    m_x = re.search(r"(?:x\.com|twitter\.com)/[^/]+/status/(\d{15,20})", url)
    if m_x:
      try:
        snowflake_id = int(m_x.group(1))
        tweet_ts = ((snowflake_id >> 22) + 1288834974657) / 1000.0
        if 1288834974 < tweet_ts <= now_ts + 3600:
          tweet_ts = min(tweet_ts, now_ts)
          return (
              datetime.fromtimestamp(tweet_ts, tz=timezone.utc).strftime(
                  "%Y-%m-%d %H:%M"
              ),
              tweet_ts,
          )
      except Exception:
        pass

    m_tt = re.search(r"tiktok\.com/.*/video/(\d{15,22})", url)
    if m_tt:
      try:
        tt_id = int(m_tt.group(1))
        tt_ts = float(tt_id >> 32)
        if 1450000000 < tt_ts <= now_ts + 3600:
          tt_ts = min(tt_ts, now_ts)
          return (
              datetime.fromtimestamp(tt_ts, tz=timezone.utc).strftime(
                  "%Y-%m-%d %H:%M"
              ),
              tt_ts,
          )
      except Exception:
        pass

    m_url_date = re.search(r"/(20\d{2})/(\d{1,2})/(\d{1,2})/", url)
    if m_url_date:
      try:
        dt = datetime(
            int(m_url_date.group(1)),
            int(m_url_date.group(2)),
            int(m_url_date.group(3)),
            12,
            0,
            tzinfo=timezone.utc,
        )
        ts = min(dt.timestamp(), now_ts)
        return dt.strftime("%Y-%m-%d %H:%M"), ts
      except Exception:
        pass

  if text_snippet:
    return parse_any_date(
        text_snippet[:240], fallback_offset_sec=fallback_offset_sec
    )

  return parse_any_date("", fallback_offset_sec=fallback_offset_sec)


def parse_any_date(date_str: str, fallback_offset_sec: int = 3600):
  now_ts = time.time()
  if not date_str or not str(date_str).strip():
    ts = now_ts - fallback_offset_sec
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M"), ts

  raw = str(date_str).strip()

  # 1) طابع زمني رقمي مباشر (مثل data-utime في فيسبوك)
  if raw.isdigit() and len(raw) >= 9:
    try:
      ts = min(float(raw), now_ts)
      return (
          datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
              "%Y-%m-%d %H:%M"
          ),
          ts,
      )
    except Exception:
      pass

  # 2) صيغ RFC 2822 القياسية لـ RSS
  try:
    dt = parsedate_to_datetime(raw)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    ts = min(dt.timestamp(), now_ts)
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        ts,
    )
  except Exception:
    pass

  # 3) صيغ ISO 8601 (مثل YouTube Atom XML: 2026-10-13T18:30:00+00:00)
  try:
    iso_clean = raw.replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso_clean)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    ts = min(dt.timestamp(), now_ts)
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        ts,
    )
  except Exception:
    pass

  rel_lower = raw.lower()

  # 4) التواريخ الصريحة بالشهور العربية (مثل: 17 يوليوز 2026)
  for ar_m, m_idx in ARABIC_MONTHS.items():
    m_ar = re.search(rf"(\d{{1,2}})\s+{ar_m}\s*,?\s*(20\d{{2}})", raw)
    if m_ar:
      try:
        dt = datetime(
            int(m_ar.group(2)),
            m_idx,
            int(m_ar.group(1)),
            12,
            0,
            tzinfo=timezone.utc,
        )
        ts = min(dt.timestamp(), now_ts)
        return dt.strftime("%Y-%m-%d %H:%M"), ts
      except Exception:
        pass

  # 5) التواريخ الصريحة بالشهور الإنجليزية/الفرنسية (مثل: Oct 2, 2026 أو July 03 2026)
  for en_m, m_idx in ENGLISH_MONTHS.items():
    m_en1 = re.search(
        rf"\b{en_m}[a-z]*\s+(\d{{1,2}}),?\s+(20\d{{2}})", rel_lower
    )
    m_en2 = re.search(
        rf"\b(\d{{1,2}})\s+{en_m}[a-z]*,?\s+(20\d{{2}})", rel_lower
    )
    m_en = m_en1 or m_en2
    if m_en:
      try:
        dt = datetime(
            int(m_en.group(2)),
            m_idx,
            int(m_en.group(1)),
            12,
            0,
            tzinfo=timezone.utc,
        )
        ts = min(dt.timestamp(), now_ts)
        return dt.strftime("%Y-%m-%d %H:%M"), ts
      except Exception:
        pass

  # 6) التواريخ الرقمية الصريحة YYYY-MM-DD أو DD-MM-YYYY
  m_ymd = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", raw)
  if m_ymd:
    try:
      dt = datetime(
          int(m_ymd.group(1)),
          int(m_ymd.group(2)),
          int(m_ymd.group(3)),
          12,
          0,
          tzinfo=timezone.utc,
      )
      ts = min(dt.timestamp(), now_ts)
      return dt.strftime("%Y-%m-%d %H:%M"), ts
    except Exception:
      pass

  m_dmy = re.search(r"\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b", raw)
  if m_dmy:
    try:
      dt = datetime(
          int(m_dmy.group(3)),
          int(m_dmy.group(2)),
          int(m_dmy.group(1)),
          12,
          0,
          tzinfo=timezone.utc,
      )
      ts = min(dt.timestamp(), now_ts)
      return dt.strftime("%Y-%m-%d %H:%M"), ts
    except Exception:
      pass

  # 7) صيغ الوقت النسبي الإنجليزية الصريحة (مثل: 5d · أو 3 days ago أو 18h ago)
  m_short_rel = re.search(
      r"(?:^|\b)(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|month|months|y|yr|yrs|year|years)\b(?:\s*ago|\s*·)?",
      rel_lower,
  )
  if m_short_rel and (
      "ago" in rel_lower
      or "·" in rel_lower[:25]
      or len(raw) <= 28
  ):
    n = int(m_short_rel.group(1))
    u = m_short_rel.group(2)
    if u.startswith("s"):
      ts = now_ts - n
    elif u.startswith("mo"):
      ts = now_ts - n * 30 * 86400
    elif u.startswith("m"):
      ts = now_ts - n * 60
    elif u.startswith("h"):
      ts = now_ts - n * 3600
    elif u.startswith("d"):
      ts = now_ts - n * 86400
    elif u.startswith("w"):
      ts = now_ts - n * 7 * 86400
    else:
      ts = now_ts - n * 365 * 86400
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        ts,
    )

  # 8) صيغ الوقت النسبي العربية الصريحة فقط (مسبوقة بـ "منذ" أو "قبل" أو نص قصير مثل "قبل 3 ساعات" حتى لا تلتبس مع كلمات مثل "النيابة العامة" أو "اليوم")
  m_ar_rel = re.search(
      r"(?:منذ|قبل)\s*(?:حوالي\s*|أكثر من\s*|أقل من\s*)?(?:(\d+)\s*)?(ثانية|ثواني|دقيقة|دقائق|دقيقتين|ساعة|ساعات|ساعتين|يوم|أيام|يومين|أسبوع|أسابيع|اسبوع|أسبوعين|شهر|أشهر|شهور|شهرين|سنة|سنوات|عام|أعوام|سنتين|عامين|لحظات)\b",
      rel_lower,
  )
  if not m_ar_rel and len(raw) <= 26:
    m_ar_rel = re.search(
        r"^(?:(\d+)\s*)?(ثانية|ثواني|دقيقة|دقائق|دقيقتين|ساعة|ساعات|ساعتين|يوم|أيام|يومين|أسبوع|أسابيع|اسبوع|أسبوعين|شهر|أشهر|شهور|شهرين|سنة|سنوات|عام|أعوام|سنتين|عامين|أمس|الآن)\b",
        rel_lower,
    )
  if m_ar_rel:
    num = int(m_ar_rel.group(1)) if m_ar_rel.group(1) else 1
    unit_ar = m_ar_rel.group(2)
    if unit_ar in ("ثانية", "ثواني", "لحظات", "الآن"):
      ts = now_ts - 60
    elif unit_ar in ("دقيقة", "دقائق", "دقيقتين"):
      if unit_ar == "دقيقتين":
        num = 2
      ts = now_ts - (num * 60)
    elif unit_ar in ("ساعة", "ساعات", "ساعتين"):
      if unit_ar == "ساعتين":
        num = 2
      ts = now_ts - (num * 3600)
    elif unit_ar in ("يوم", "أيام", "يومين", "أمس"):
      if unit_ar == "يومين":
        num = 2
      elif unit_ar == "أمس":
        num = 1
      ts = now_ts - (num * 86400)
    elif unit_ar in ("أسبوع", "أسابيع", "اسبوع", "أسبوعين"):
      if unit_ar == "أسبوعين":
        num = 2
      ts = now_ts - (num * 7 * 86400)
    elif unit_ar in ("شهر", "أشهر", "شهور", "شهرين"):
      if unit_ar == "شهرين":
        num = 2
      ts = now_ts - (num * 30 * 86400)
    else:
      if unit_ar in ("سنتين", "عامين"):
        num = 2
      ts = now_ts - (num * 365 * 86400)
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        ts,
    )

  ts = now_ts - fallback_offset_sec
  dt_fmt = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
  return dt_fmt, ts


def format_relative_arabic(pub_ts: float) -> str:
  diff = max(0, int(time.time() - float(pub_ts or 0)))
  if diff < 90:
    return "منذ لحظات"
  if diff < 3600:
    return f"منذ {diff // 60} دقيقة"
  if diff < 86400:
    return f"منذ {diff // 3600} ساعة"
  return f"منذ {diff // 86400} يوم"


# =====================================================================
# 8. محركات الرصد الذكي المفلترة بدقة (الصحف، فيسبوك، إكس، يوتيوب، أخرى)
# =====================================================================
def get_period_config(period_label: str = ""):
  return SEARCH_PERIOD_MAP.get(
      period_label, SEARCH_PERIOD_MAP["آخر 7 أيام"]
  )


def build_search_queries(keywords_input: str):
  custom_kws = [
      k.strip()
      for k in re.split(r"[,،\n]+", str(keywords_input or ""))
      if k.strip()
  ]
  if custom_kws:
    queries = []
    for kw in custom_kws:
      if "المغرب" not in kw:
        queries.append(f"{kw} القضاء المغرب")
      else:
        queries.append(kw)
    return queries
  return list(DEFAULT_JUDICIAL_QUERIES)


def clean_html_text(raw_html: str) -> str:
  return clean_display_text(raw_html)


def decode_js_escaped_text(raw_str: str) -> str:
  if not raw_str:
    return ""
  s = re.sub(
      r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), str(raw_str)
  )
  s = s.replace('\\"', '"').replace("\\/", "/").replace("\\n", " ")
  return clean_display_text(s)


def geoparse_article_location(
    title: str,
    summary_or_snippet: str = "",
    url: str = "",
    source_name: str = "",
    platform: str = "",
) -> tuple[str, str, str]:
  """استخراج الجهة والمدينة المغربية أو الدولة المعنية من النص متعدد اللغات (على غرار OSIRIS Geoparser)."""
  blob = f"{title} {summary_or_snippet} {source_name}".lower()

  # 1. البحث أولاً عن المدن والجهات المغربية الـ 12
  for region_name, cities in MOROCCO_GEO_REGIONS:
    for city_ar, patterns in cities:
      for pat in patterns:
        if pat.lower() in blob:
          return region_name, city_ar, "المغرب"

  # 2. إذا كان المصدر وطنياً مغربياً أو يذكر المغرب صراحة بدون مدينة محددة
  if platform == "الصحف" or any(k in blob for k in ("المغرب", "المملكة المغربية", "morocco", "maroc", "marruecos", "الصحراء المغربية")):
    if platform == "الصحف":
      return "المغرب (وطني عام)", "المغرب", "المغرب"

  # 3. التحقق من الدول والمدن الدولية
  if platform == "صحافة دولية":
    c_tag, _ = detect_article_country_and_topic(title, summary_or_snippet, url, source_name, platform)
    for cnt_name, city_label, pats in INTL_GEO_CITIES:
      if any(p.lower() in blob for p in pats):
        return f"دولي — {cnt_name}", city_label, cnt_name
    if c_tag and c_tag != "المغرب":
      return f"دولي — {c_tag}", c_tag, c_tag

  for cnt_name, city_label, pats in INTL_GEO_CITIES:
    if any(p.lower() in blob for p in pats):
      return f"دولي — {cnt_name}", city_label, cnt_name

  if platform in ("تلغرام OSINT", "فيسبوك", "إكس", "يوتيوب", "أخرى"):
    if any(k in blob for k in ("المغرب", "المغربي", "الرباط", "القضاء المغربي", "maroc", "morocco")):
      return "المغرب (وطني عام)", "المغرب", "المغرب"

  return "غير محدد جغرافياً", "", ("المغرب" if platform == "الصحف" else "دولي")


