from datetime import datetime, timedelta, timezone
import html
import logging

import aiohttp

from app.collectors.base import RawItem, normalize_url
from app.collectors.rss_collector import fetch_rss_items

logger = logging.getLogger(__name__)

REDDIT_HEADERS = {
    "User-Agent": "python:tg_ai_autoposter:v2.0 (personal AI news aggregator)",
    "Accept": "application/json",
}


async def fetch_reddit_items(
    subreddit: str,
    source_title: str,
    web_source_id: int,
    min_score: int = 150,
    max_items: int = 6,
) -> list[RawItem]:
    """
    Читает публичную JSON-ленту сабреддита (hot.json) с фильтром по минимальному рейтингу upvotes.
    Если Reddit возвращает 429/403 на JSON — автоматически переключается на официальный .rss сабреддита.
    """
    sub = subreddit.strip().removeprefix("r/").removeprefix("/r/").strip("/")
    if not sub:
        return []

    url = f"https://www.reddit.com/r/{sub}/hot.json?limit=25&raw_json=1"
    timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)
    data = None
    try:
        async with aiohttp.ClientSession(headers=REDDIT_HEADERS, timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json()
                else:
                    logger.info("Reddit JSON r/%s HTTP %d — пробуем RSS-фоллбэк", sub, resp.status)
    except Exception as exc:
        logger.warning("Ошибка Reddit JSON r/%s: %s", sub, exc)

    if not data:
        # Пробуем официальный RSS на old.reddit.com (www.reddit.com иногда отдаёт 404/403 датацентрам)
        rss_items = await fetch_rss_items(
            url=f"https://old.reddit.com/r/{sub}/top/.rss?t=day",
            source_title=source_title,
            web_source_id=web_source_id,
            source_type="reddit",
            max_items=max_items,
        )
        if not rss_items:
            rss_items = await fetch_rss_items(
                url=f"https://www.reddit.com/r/{sub}/.rss",
                source_title=source_title,
                web_source_id=web_source_id,
                source_type="reddit",
                max_items=max_items,
            )
        return rss_items

    children = (data.get("data") or {}).get("children") or []
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=48)
    items: list[RawItem] = []

    for child in children:
        if len(items) >= max_items:
            break
        post = child.get("data") or {}
        if post.get("stickied") or post.get("over_18"):
            continue
        score = int(post.get("score") or 0)
        if score < min_score:
            continue

        created_utc = float(post.get("created_utc") or 0)
        pub_dt = datetime.fromtimestamp(created_utc, tz=timezone.utc) if created_utc else now
        if pub_dt < cutoff:
            continue

        title = html.unescape(str(post.get("title") or "")).strip()
        selftext = html.unescape(str(post.get("selftext") or "")).strip()
        permalink = f"https://www.reddit.com{post.get('permalink', '')}"
        ext_url = str(post.get("url_overridden_by_dest") or "").strip()

        img_urls: list[str] = []
        # Прямая картинка в посте
        if ext_url.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            img_urls.append(ext_url)
        # Галерея Reddit
        media_meta = post.get("media_metadata") or {}
        if isinstance(media_meta, dict):
            for meta in media_meta.values():
                if isinstance(meta, dict) and meta.get("status") == "valid":
                    src_u = (meta.get("s") or {}).get("u") or ""
                    if src_u:
                        img_urls.append(html.unescape(src_u))
        # Preview image
        preview = post.get("preview") or {}
        for img_obj in (preview.get("images") or [])[:2]:
            src_u = (img_obj.get("source") or {}).get("url") or ""
            if src_u:
                clean_u = html.unescape(src_u)
                if clean_u not in img_urls:
                    img_urls.append(clean_u)

        # Определяем целевую ссылку: внешняя статья/GitHub/сайт или сам тред Reddit
        is_external_article = (
            ext_url.startswith("http")
            and "reddit.com" not in ext_url.lower()
            and "redd.it" not in ext_url.lower()
            and not ext_url.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4"))
        )
        primary_url = ext_url if is_external_article else permalink
        comments_cnt = int(post.get("num_comments") or 0)

        body_parts = [f"Reddit r/{sub} (⬆️ {score} upvotes, 💬 {comments_cnt} комментариев)"]
        if selftext:
            body_parts.append(selftext[:4500])
        if is_external_article:
            body_parts.append(f"Внешняя ссылка из поста: {ext_url}")
            body_parts.append(f"Обсуждение на Reddit: {permalink}")

        items.append(
            RawItem(
                source_type="reddit",
                source_title=source_title,
                item_id=normalize_url(primary_url),
                url=primary_url,
                title=title,
                text="\n\n".join(body_parts),
                image_urls=img_urls[:3],
                engagement=score,
                web_source_id=web_source_id,
                published_at=pub_dt,
                needs_article_fetch=is_external_article and len(selftext) < 600,
            )
        )

    return items
