from datetime import datetime, timedelta, timezone
import logging

import aiohttp

from app.collectors.base import DEFAULT_HEADERS, RawItem, normalize_url
from app.collectors.rss_collector import fetch_rss_items

logger = logging.getLogger(__name__)


async def fetch_bluesky_items(
    handles_csv: str,
    source_title: str,
    web_source_id: int,
    min_score: int = 25,
    max_items: int = 6,
) -> list[RawItem]:
    """
    Читает ленты ведущих AI-инженеров и компаний в Bluesky через открытый бесплатный ATProto API
    (без ключей и лимитов!).
    """
    handles = [h.strip().lstrip("@") for h in handles_csv.split(",") if h.strip()]
    if not handles:
        return []

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=48)
    items: list[RawItem] = []
    timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
        for handle in handles:
            if len(items) >= max_items:
                break
            api_url = (
                "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
                f"?actor={handle}&limit=12&filter=posts_no_replies"
            )
            try:
                async with session.get(api_url) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
            except Exception as exc:
                logger.debug("Ошибка Bluesky API для %s: %s", handle, exc)
                continue

            for feed_item in data.get("feed") or []:
                if len(items) >= max_items:
                    break
                # Пропускаем чужие репосты без комментария
                if feed_item.get("reason"):
                    continue
                post = feed_item.get("post") or {}
                record = post.get("record") or {}
                author = post.get("author") or {}
                text = (record.get("text") or "").strip()
                if len(text) < 40:
                    continue

                likes = int(post.get("likeCount") or 0)
                reposts = int(post.get("repostCount") or 0)
                engagement = likes + reposts * 2
                if engagement < min_score:
                    continue

                created_str = record.get("createdAt") or ""
                pub_dt = now
                if created_str:
                    try:
                        pub_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                        if pub_dt < cutoff:
                            continue
                    except Exception:
                        pass

                uri = str(post.get("uri") or "")
                rkey = uri.rsplit("/", 1)[-1] if "/" in uri else ""
                author_handle = author.get("handle") or handle
                author_name = author.get("displayName") or author_handle
                post_url = f"https://bsky.app/profile/{author_handle}/post/{rkey}" if rkey else ""

                # Вытаскиваем картинки и прикреплённую внешнюю ссылку из embed
                img_urls: list[str] = []
                ext_link = ""
                embed = post.get("embed") or {}
                for img in embed.get("images") or []:
                    full_u = img.get("fullsize") or img.get("thumb") or ""
                    if full_u.startswith("http"):
                        img_urls.append(full_u)
                ext = embed.get("external") or {}
                if ext.get("uri") and str(ext["uri"]).startswith("http"):
                    ext_link = str(ext["uri"])
                    if ext.get("thumb") and str(ext["thumb"]).startswith("http") and not img_urls:
                        img_urls.append(str(ext["thumb"]))

                primary_url = ext_link or post_url
                body = f"Пост {author_name} (@{author_handle}) в Bluesky (❤️ {likes}, 🔁 {reposts}):\n\n{text}"
                if ext_link:
                    body += f"\n\nПрикреплённая ссылка: {ext_link}"

                items.append(
                    RawItem(
                        source_type="bluesky",
                        source_title=f"Bluesky · {author_name}",
                        item_id=normalize_url(primary_url or uri),
                        url=primary_url,
                        title=text.splitlines()[0][:110],
                        text=body,
                        image_urls=img_urls[:3],
                        engagement=engagement,
                        web_source_id=web_source_id,
                        published_at=pub_dt,
                        needs_article_fetch=bool(ext_link and len(text) < 400),
                    )
                )

    return items


async def fetch_twitter_items(
    url_or_handle: str,
    source_title: str,
    web_source_id: int,
    min_score: int = 50,
    x_bearer_token: str = "",
    max_items: int = 6,
) -> list[RawItem]:
    """
    Парсинг X (Twitter):
    1) Если указан URL RSS-моста (RSS.app / RSSHub / Nitter RSS) — читает фид напрямую;
    2) Если указан @handle и задан X_BEARER_TOKEN — использует официальный X API v2;
    3) Если указан @handle без ключа — пробует публичные RSS-мосты (RSSHub) с корректной обработкой недоступности.
    """
    raw = (url_or_handle or "").strip()
    if not raw:
        return []

    # Режим 1: Готовый RSS-мост (например, https://rss.app/feeds/xxx.xml или свой RSSHub)
    if raw.startswith(("http://", "https://")):
        return await fetch_rss_items(
            url=raw,
            source_title=source_title,
            web_source_id=web_source_id,
            source_type="twitter",
            max_items=max_items,
        )

    handle = raw.lstrip("@").strip()
    if not handle:
        return []

    # Режим 2: Официальный X API v2 (при наличии X_BEARER_TOKEN)
    if x_bearer_token:
        headers = {
            "Authorization": f"Bearer {x_bearer_token}",
            "User-Agent": "tg_ai_autoposter/2.0",
        }
        timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)
        try:
            async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
                async with session.get(
                    f"https://api.x.com/2/users/by/username/{handle}"
                ) as u_resp:
                    if u_resp.status != 200:
                        logger.warning("X API v2 user lookup @%s HTTP %d", handle, u_resp.status)
                        return []
                    u_data = await u_resp.json()
                    uid = (u_data.get("data") or {}).get("id")
                    uname = (u_data.get("data") or {}).get("name") or handle
                    if not uid:
                        return []

                tweets_url = (
                    f"https://api.x.com/2/users/{uid}/tweets"
                    "?max_results=10&exclude=retweets,replies"
                    "&tweet.fields=created_at,public_metrics,entities"
                    "&expansions=attachments.media_keys&media.fields=url,preview_image_url"
                )
                async with session.get(tweets_url) as t_resp:
                    if t_resp.status != 200:
                        logger.warning("X API v2 tweets @%s HTTP %d", handle, t_resp.status)
                        return []
                    t_data = await t_resp.json()

                media_map = {
                    m["media_key"]: (m.get("url") or m.get("preview_image_url") or "")
                    for m in (t_data.get("includes") or {}).get("media") or []
                    if m.get("media_key")
                }
                items: list[RawItem] = []
                for tw in (t_data.get("data") or [])[:max_items]:
                    metrics = tw.get("public_metrics") or {}
                    likes = int(metrics.get("like_count") or 0)
                    rts = int(metrics.get("retweet_count") or 0)
                    if likes + rts * 2 < min_score:
                        continue
                    tid = str(tw.get("id") or "")
                    text = (tw.get("text") or "").strip()
                    tw_url = f"https://x.com/{handle}/status/{tid}"
                    imgs = [
                        media_map[k]
                        for k in (tw.get("attachments") or {}).get("media_keys") or []
                        if k in media_map and media_map[k]
                    ]
                    items.append(
                        RawItem(
                            source_type="twitter",
                            source_title=f"X · {uname}",
                            item_id=normalize_url(tw_url),
                            url=tw_url,
                            title=text.splitlines()[0][:110],
                            text=f"Пост {uname} (@{handle}) в X (❤️ {likes}, 🔁 {rts}):\n\n{text}",
                            image_urls=imgs[:3],
                            engagement=likes + rts * 2,
                            web_source_id=web_source_id,
                            needs_article_fetch=False,
                        )
                    )
                return items
        except Exception as exc:
            logger.warning("Ошибка X API v2 для @%s: %s", handle, exc)
            return []

    # Режим 3: Публичный RSS-мост (RSSHub) для @handle без ключа
    bridge_url = f"https://rsshub.app/twitter/user/{handle}"
    return await fetch_rss_items(
        url=bridge_url,
        source_title=source_title,
        web_source_id=web_source_id,
        source_type="twitter",
        max_items=max_items,
    )
