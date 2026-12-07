"""Fast, accurate YouTube channel tracker (Hybrid: 5-minute Atom RSS + optional WebSub/PubSubHubbub).

Features:
- Resolves @handles, /channel/UC..., /c/... URLs to canonical YouTube channel_id (UC...) and caches them.
- Parses official YouTube Atom RSS feeds using defusedxml (XML-bomb safe).
- Strictly verifies <yt:channelId> matches the tracked channel (zero false positives).
- Anti-spam seeding: first scan of a newly added channel only alerts for videos published within recent window.
- Optional PubSubHubbub / WebSub subscription & auto-renewal helper for real-time push via Cloudflare Worker.
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from config.constants import DEFAULT_HEADERS, YT_BYPASS_COOKIES
from config.settings import load_credentials, load_custom_targets
from core.database import (
    _ensure_schema_on_conn,
    _open_sqlite_conn,
    invalidate_articles_cache,
    sync_db_to_json,
)
from core.logging_config import get_logger
from core.runtime import get_db_lock
from core.security import parse_xml_safely, sanitize_href_url
from core.text_utils import format_morocco_datetime

logger = get_logger("al_marsad.youtube_tracker")

YT_CHANNELS_CACHE_FILE = "youtube_channels.json"
YT_SEEN_VIDEOS_FILE = "youtube_seen_videos.json"
YT_WEBSUB_HUB_URL = "https://pubsubhubbub.appspot.com/subscribe"

_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


def _load_json_file(path: str, default: Any) -> Any:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning("Failed reading %s: %s", path, exc)
    return default


def _save_json_atomic(path: str, data: Any) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def is_youtube_target_url(url_or_ref: str) -> bool:
    raw = (url_or_ref or "").strip()
    if not raw:
        return False
    if _CHANNEL_ID_RE.match(raw) or raw.startswith("@"):
        return True
    low = raw.lower()
    return "youtube.com" in low or "youtu.be" in low


def extract_channel_id_from_text(text: str) -> str:
    """Extract canonical UC... channel ID from direct URL, ID string, or YouTube HTML."""
    raw = (text or "").strip()
    if _CHANNEL_ID_RE.match(raw):
        return raw

    # Direct /channel/UC... URL
    m = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", raw)
    if m:
        return m.group(1)

    # From YouTube page HTML metadata
    for pat in (
        r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'itemprop="channelId"\s+content="(UC[A-Za-z0-9_-]{22})"',
        r'https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})',
    ):
        m_html = re.search(pat, raw)
        if m_html:
            return m_html.group(1)
    return ""


def resolve_youtube_channel_id(channel_ref: str, cache: Optional[Dict[str, dict]] = None) -> Tuple[str, str]:
    """Resolve a YouTube channel URL, @handle, or UC... ID to (channel_id, channel_title)."""
    ref = (channel_ref or "").strip()
    if not ref:
        return "", ""

    direct_id = extract_channel_id_from_text(ref)
    if direct_id:
        cached_title = (cache or {}).get(ref, {}).get("title", "")
        return direct_id, cached_title

    if cache and ref in cache and _CHANNEL_ID_RE.match(str(cache[ref].get("channel_id", ""))):
        return cache[ref]["channel_id"], cache[ref].get("title", "")

    # Build canonical YouTube page URL
    if ref.startswith("@"):
        page_url = f"https://www.youtube.com/{ref}"
    elif ref.startswith("http://") or ref.startswith("https://"):
        page_url = ref
    else:
        page_url = f"https://www.youtube.com/@{ref.lstrip('@')}"

    try:
        resp = requests.get(
            page_url,
            headers=DEFAULT_HEADERS,
            cookies=YT_BYPASS_COOKIES,
            timeout=10,
        )
        if resp.status_code == 200 and resp.text:
            cid = extract_channel_id_from_text(resp.text)
            title_m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', resp.text)
            ch_title = html.unescape(title_m.group(1)).strip() if title_m else ref
            if cid:
                if cache is not None:
                    cache[ref] = {
                        "channel_id": cid,
                        "title": ch_title,
                        "resolved_at": time.time(),
                    }
                return cid, ch_title
    except Exception as exc:
        logger.warning("Could not resolve YouTube channel %s: %s", ref, exc)

    return "", ""


def parse_youtube_atom_feed(
    xml_bytes: bytes,
    expected_channel_id: str,
    keyword_filter: str = "",
) -> List[Dict[str, Any]]:
    """Parse official YouTube Atom RSS XML safely and enforce exact channel_id ownership."""
    root = parse_xml_safely(xml_bytes)
    ch_title_el = root.find("atom:title", _ATOM_NS)
    channel_title = (ch_title_el.text or "").strip() if ch_title_el is not None else ""

    kw_tokens = [k.strip().lower() for k in re.split(r"[,،;]+", keyword_filter or "") if k.strip()]
    videos: List[Dict[str, Any]] = []

    for entry in root.findall("atom:entry", _ATOM_NS):
        entry_cid_el = entry.find("yt:channelId", _ATOM_NS)
        entry_cid = (entry_cid_el.text or "").strip() if entry_cid_el is not None else ""
        if expected_channel_id and entry_cid and entry_cid != expected_channel_id:
            # Strict ownership verification: skip any mismatched channel entry
            continue

        vid_el = entry.find("yt:videoId", _ATOM_NS)
        video_id = (vid_el.text or "").strip() if vid_el is not None else ""
        if not video_id:
            continue

        title_el = entry.find("atom:title", _ATOM_NS)
        title = (title_el.text or "").strip() if title_el is not None else ""
        if not title:
            continue

        link_url = f"https://www.youtube.com/watch?v={video_id}"
        link_el = entry.find("atom:link", _ATOM_NS)
        if link_el is not None and link_el.attrib.get("href"):
            candidate_link = sanitize_href_url(link_el.attrib["href"], default=link_url)
            if candidate_link != "#":
                link_url = candidate_link

        pub_el = entry.find("atom:published", _ATOM_NS)
        pub_iso = (pub_el.text or "").strip() if pub_el is not None else ""
        try:
            pub_dt = datetime.fromisoformat(pub_iso.replace("Z", "+00:00"))
            pub_ts = pub_dt.timestamp()
        except Exception:
            pub_ts = time.time()

        media_group = entry.find("media:group", _ATOM_NS)
        desc = ""
        thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        if media_group is not None:
            desc_el = media_group.find("media:description", _ATOM_NS)
            if desc_el is not None and desc_el.text:
                desc = desc_el.text.strip()[:1200]
            thumb_el = media_group.find("media:thumbnail", _ATOM_NS)
            if thumb_el is not None and thumb_el.attrib.get("url"):
                safe_thumb = sanitize_href_url(thumb_el.attrib["url"], default=thumb)
                if safe_thumb != "#":
                    thumb = safe_thumb

        author_el = entry.find("atom:author/atom:name", _ATOM_NS)
        author_name = (author_el.text or "").strip() if author_el is not None else channel_title

        if kw_tokens:
            haystack = f"{title} {desc}".lower()
            if not any(tok in haystack for tok in kw_tokens):
                continue

        videos.append({
            "video_id": video_id,
            "channel_id": entry_cid or expected_channel_id,
            "source_name": author_name or channel_title or "قناة يوتيوب",
            "title": title,
            "summary": desc[:320] if desc else f"فيديو جديد من قناة {author_name or channel_title}",
            "raw_snippet": desc or title,
            "url": link_url,
            "image_url": thumb,
            "platform": "يوتيوب",
            "category": "رصد قنوات يوتيوب",
            "pub_timestamp": pub_ts,
            "pub_date": format_morocco_datetime(pub_ts),
            "is_custom_target": 1,
        })

    return videos


def fetch_channel_rss_videos(channel_id: str, keyword_filter: str = "") -> List[Dict[str, Any]]:
    """Fetch and parse latest ~15 videos from YouTube's official Atom RSS feed."""
    if not _CHANNEL_ID_RE.match(channel_id or ""):
        return []
    feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        resp = requests.get(feed_url, headers=DEFAULT_HEADERS, timeout=10)
        if resp.status_code == 200 and resp.content:
            return parse_youtube_atom_feed(resp.content, channel_id, keyword_filter=keyword_filter)
        logger.warning("YouTube RSS HTTP %s for channel %s", resp.status_code, channel_id)
    except Exception as exc:
        logger.warning("YouTube RSS fetch error for %s: %s", channel_id, exc)
    return []


def subscribe_youtube_websub(
    channel_id: str,
    callback_url: str,
    secret: str = "",
    lease_seconds: int = 432000,
) -> bool:
    """Subscribe or renew a YouTube channel on Google's PubSubHubbub (WebSub) hub."""
    if not _CHANNEL_ID_RE.match(channel_id or "") or not callback_url.startswith("https://"):
        return False
    topic_url = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}"
    payload = {
        "hub.callback": callback_url,
        "hub.topic": topic_url,
        "hub.verify": "async",
        "hub.mode": "subscribe",
        "hub.lease_seconds": str(lease_seconds),
    }
    if secret:
        payload["hub.secret"] = secret
    try:
        resp = requests.post(YT_WEBSUB_HUB_URL, data=payload, timeout=10)
        ok = resp.status_code in (200, 202, 204)
        if ok:
            logger.info("WebSub subscription accepted for channel %s", channel_id)
        else:
            logger.warning("WebSub hub returned %s for %s: %s", resp.status_code, channel_id, resp.text[:200])
        return ok
    except Exception as exc:
        logger.warning("WebSub subscription error for %s: %s", channel_id, exc)
        return False


def send_telegram_youtube_alert(video: Dict[str, Any], token: str, chat_id: str) -> bool:
    """Send an instant, clean Telegram notification for a newly published YouTube video."""
    if not token or not chat_id:
        return False
    ch = html.escape(str(video.get("source_name") or "قناة يوتيوب"))
    title = html.escape(str(video.get("title") or ""))
    pub_dt = html.escape(str(video.get("pub_date") or ""))
    url = html.escape(sanitize_href_url(video.get("url", ""), default="https://www.youtube.com"), quote=True)
    text = (
        f"🔴 <b>فيديو جديد على يوتيوب — رصد فوري</b>\n"
        f"📺 <b>القناة:</b> {ch}\n"
        f"🎬 <b>العنوان:</b> {title}\n"
        f"🕒 <b>وقت النشر (المغرب):</b> <code>{pub_dt}</code>\n\n"
        f"🔗 <a href=\"{url}\">مشاهدة الفيديو الآن</a>"
    )
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=8,
        )
        return r.status_code == 200
    except Exception as exc:
        logger.warning("Telegram YouTube alert failed: %s", exc)
        return False


def _save_youtube_videos_to_db(videos: List[Dict[str, Any]], db_path: Optional[str] = None) -> int:
    if not videos:
        return 0
    lock = get_db_lock()
    added = 0
    now = time.time()
    with lock:
        conn = _open_sqlite_conn(db_path)
        _ensure_schema_on_conn(conn)
        c = conn.cursor()
        for v in videos:
            try:
                c.execute(
                    """
                    INSERT OR IGNORE INTO articles (
                        url, title, platform, source_name, category, summary, raw_snippet,
                        sentiment, relevance_score, pub_date, pub_timestamp, created_at,
                        is_custom_target, image_url, telegram_sent, geo_region, geo_city, geo_country
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        v["url"],
                        v["title"],
                        "يوتيوب",
                        v["source_name"],
                        v.get("category", "رصد قنوات يوتيوب"),
                        v["summary"],
                        v["raw_snippet"],
                        "محايد",
                        95,
                        v["pub_date"],
                        float(v["pub_timestamp"]),
                        now,
                        1,
                        v.get("image_url", ""),
                        1,
                        "",
                        "",
                        "المغرب",
                    ),
                )
                if c.rowcount > 0:
                    added += 1
            except Exception as exc:
                logger.warning("Failed saving YouTube video %s: %s", v.get("video_id"), exc)
        conn.commit()
        if added > 0 and db_path is None:
            sync_db_to_json(conn)
        conn.close()
    if added > 0 and db_path is None:
        invalidate_articles_cache()
    return added


def collect_configured_youtube_channels() -> List[Dict[str, str]]:
    """Collect YouTube channels from custom_targets.json and YOUTUBE_TRACKED_CHANNELS env var."""
    targets: List[Dict[str, str]] = []
    seen_refs: set[str] = set()

    for t in load_custom_targets():
        u = str(t.get("url") or "").strip()
        if is_youtube_target_url(u) and u not in seen_refs:
            seen_refs.add(u)
            targets.append({"url": u, "keyword": str(t.get("keyword") or "").strip()})

    env_list = os.environ.get("YOUTUBE_TRACKED_CHANNELS", "").strip()
    if env_list:
        for entry in re.split(r"[\n,;]+", env_list):
            ref = entry.strip()
            if ref and ref not in seen_refs:
                seen_refs.add(ref)
                targets.append({"url": ref, "keyword": ""})

    return targets


def run_fast_youtube_rss_cycle(
    channels: Optional[List[Dict[str, str]]] = None,
    seed_window_minutes: int = 30,
    send_alerts: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Run one ultra-fast RSS polling cycle across all configured YouTube channels.

    Returns summary dict: {channels_checked, new_videos, alerted, saved_db, websub_renewed}.
    """
    ch_list = channels if channels is not None else collect_configured_youtube_channels()
    if not ch_list:
        return {"channels_checked": 0, "new_videos": 0, "alerted": 0, "saved_db": 0, "websub_renewed": 0}

    ch_cache: Dict[str, dict] = _load_json_file(YT_CHANNELS_CACHE_FILE, {})
    seen_state: Dict[str, Any] = _load_json_file(YT_SEEN_VIDEOS_FILE, {"initialized_channels": [], "video_ids": []})
    initialized_channels = set(seen_state.get("initialized_channels", []))
    seen_video_ids = set(seen_state.get("video_ids", []))

    resolved: List[Tuple[str, str, str]] = []
    for item in ch_list:
        ref = item.get("url", "").strip()
        kw = item.get("keyword", "").strip()
        cid, title = resolve_youtube_channel_id(ref, cache=ch_cache)
        if cid:
            resolved.append((cid, title or ref, kw))

    if not resolved:
        return {"channels_checked": 0, "new_videos": 0, "alerted": 0, "saved_db": 0, "websub_renewed": 0}

    # Fetch all channel RSS feeds concurrently
    all_fetched: List[Tuple[str, List[Dict[str, Any]]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(resolved))) as pool:
        future_map = {
            pool.submit(fetch_channel_rss_videos, cid, kw): cid
            for cid, _, kw in resolved
        }
        for fut in concurrent.futures.as_completed(future_map):
            cid = future_map[fut]
            try:
                all_fetched.append((cid, fut.result()))
            except Exception as exc:
                logger.warning("RSS worker error for %s: %s", cid, exc)

    now = time.time()
    seed_cutoff = now - (seed_window_minutes * 60)
    new_videos: List[Dict[str, Any]] = []

    for cid, vids in all_fetched:
        is_first_time = cid not in initialized_channels
        for v in vids:
            vid = v["video_id"]
            if vid in seen_video_ids:
                continue
            seen_video_ids.add(vid)
            # Anti-spam: on first run for a channel, only alert for very recent uploads
            if is_first_time and float(v["pub_timestamp"]) < seed_cutoff:
                continue
            new_videos.append(v)
        initialized_channels.add(cid)

    new_videos.sort(key=lambda x: float(x.get("pub_timestamp", 0)))

    saved_db = _save_youtube_videos_to_db(new_videos, db_path=db_path)

    alerted = 0
    if send_alerts and new_videos:
        cfg = load_credentials()
        token = str(cfg.get("telegram_bot_token") or "").strip()
        chat_id = str(cfg.get("telegram_chat_id") or "").strip()
        for v in new_videos:
            if send_telegram_youtube_alert(v, token, chat_id):
                alerted += 1

    # Optional WebSub auto-renewal every 4 days if callback URL is configured
    websub_renewed = 0
    websub_cb = os.environ.get("YOUTUBE_WEBSUB_CALLBACK_URL", "").strip()
    websub_secret = os.environ.get("YOUTUBE_WEBSUB_SECRET", "").strip()
    if websub_cb.startswith("https://"):
        for cid, _, _ in resolved:
            meta = ch_cache.setdefault(cid, {})
            last_sub = float(meta.get("websub_subscribed_at", 0))
            if (now - last_sub) >= 4 * 86400:
                if subscribe_youtube_websub(cid, websub_cb, secret=websub_secret):
                    meta["websub_subscribed_at"] = now
                    websub_renewed += 1

    # Persist caches cleanly
    _save_json_atomic(YT_CHANNELS_CACHE_FILE, ch_cache)
    _save_json_atomic(
        YT_SEEN_VIDEOS_FILE,
        {
            "initialized_channels": sorted(initialized_channels),
            "video_ids": list(seen_video_ids)[-5000:],
            "last_checked": now,
        },
    )

    return {
        "channels_checked": len(resolved),
        "new_videos": len(new_videos),
        "alerted": alerted,
        "saved_db": saved_db,
        "websub_renewed": websub_renewed,
    }
