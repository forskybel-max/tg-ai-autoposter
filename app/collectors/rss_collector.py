import asyncio
import calendar
from datetime import datetime, timedelta, timezone
import logging
import re

import aiohttp
from bs4 import BeautifulSoup
import feedparser

from app.collectors.base import DEFAULT_HEADERS, RawItem, normalize_url

logger = logging.getLogger(__name__)


async def fetch_rss_items(
    url: str,
    source_title: str,
    web_source_id: int,
    source_type: str = "rss",
    max_items: int = 8,
    max_age_hours: int = 72,
) -> list[RawItem]:
    """Парсит RSS / Atom фид и возвращает свежие RawItem."""
    timeout = aiohttp.ClientTimeout(total=18.0, connect=8.0)
    raw_xml = ""
    try:
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status != 200:
                    logger.warning("RSS '%s' вернул HTTP %d", source_title, resp.status)
                    return []
                raw_bytes = await resp.content.read(2_500_000)
                raw_xml = raw_bytes.decode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Ошибка загрузки RSS '%s' (%s): %s", source_title, url, exc)
        return []

    feed = await asyncio.to_thread(feedparser.parse, raw_xml)
    entries = getattr(feed, "entries", None) or []
    if not entries:
        return []

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    items: list[RawItem] = []

    for entry in entries[: max_items * 2]:
        if len(items) >= max_items:
            break
        link = (entry.get("link") or "").strip()
        title = (entry.get("title") or "").strip()
        if not link and not title:
            continue

        # Проверка свежести записи
        pub_dt = now
        parsed_tm = entry.get("published_parsed") or entry.get("updated_parsed")
        if parsed_tm:
            try:
                ts = calendar.timegm(parsed_tm)
                pub_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                if pub_dt < cutoff:
                    continue
            except Exception:
                pass

        # Достаём текст из content / summary
        html_body = ""
        content_list = entry.get("content") or []
        if content_list and isinstance(content_list, list):
            html_body = str(content_list[0].get("value") or "")
        if not html_body:
            html_body = str(entry.get("summary") or entry.get("description") or "")

        soup = BeautifulSoup(html_body, "html.parser")
        plain_text = soup.get_text("\n", strip=True)
        plain_text = re.sub(r"\n{3,}", "\n\n", plain_text).strip()

        # Извлекаем картинки из media_content / media_thumbnail / enclosures / <img src>
        img_urls: list[str] = []
        for media_key in ("media_content", "media_thumbnail"):
            for m in entry.get(media_key) or []:
                u = (m.get("url") or "").strip()
                if u.startswith("http") and u not in img_urls:
                    img_urls.append(u)
        for enc in entry.get("enclosures") or []:
            u = (enc.get("href") or enc.get("url") or "").strip()
            etype = (enc.get("type") or "").lower()
            if u.startswith("http") and ("image" in etype or u.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
                if u not in img_urls:
                    img_urls.append(u)
        for img_tag in soup.find_all("img"):
            src = (img_tag.get("src") or "").strip()
            if src.startswith("http") and src not in img_urls:
                img_urls.append(src)

        norm_link = normalize_url(link) if link else f"rss:{web_source_id}:{title[:80]}"
        needs_fetch = bool(link.startswith("http")) and (len(plain_text) < 850 or not img_urls)

        items.append(
            RawItem(
                source_type=source_type,
                source_title=source_title,
                item_id=norm_link,
                url=link,
                title=title or source_title,
                text=plain_text[:5000],
                image_urls=img_urls[:3],
                engagement=0,
                web_source_id=web_source_id,
                published_at=pub_dt,
                needs_article_fetch=needs_fetch,
            )
        )

    return items
