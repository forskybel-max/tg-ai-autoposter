import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from app.ai_service import AIService
from app.collectors.article_fetcher import ArticleFetcher
from app.collectors.base import (
    RawItem,
    SOURCE_TYPE_ICONS,
    download_web_images,
    normalize_url,
)
from app.collectors.reddit_collector import fetch_reddit_items
from app.collectors.rss_collector import fetch_rss_items
from app.collectors.tech_collectors import (
    fetch_github_trending_items,
    fetch_hackernews_items,
    fetch_hf_papers_items,
)
from app.collectors.twitter_collector import fetch_bluesky_items, fetch_twitter_items
from app.config import Config
from app.database import Database, stable_int64_hash
from app.publisher import Publisher

logger = logging.getLogger(__name__)


class CollectorManager:
    """
    Управляет всеми внешними источниками (RSS, Reddit, Hacker News, GitHub, HF Papers, Bluesky, X)
    и ручным режимом «Кинь ссылку -> получи готовый пост».
    """

    def __init__(
        self,
        config: Config,
        db: Database,
        ai: AIService,
        publisher: Publisher,
    ):
        self.config = config
        self.db = db
        self.ai = ai
        self.publisher = publisher
        self._task: asyncio.Task | None = None
        self._ai_semaphore = asyncio.Semaphore(1)
        self._last_polled_mem: dict[int, datetime] = {}

    async def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._poll_loop())
            logger.info("CollectorManager запущен (мульти-источниковый сборщик).")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _fetch_from_source(self, ws: dict[str, Any]) -> list[RawItem]:
        stype = str(ws.get("source_type") or "").lower()
        title = str(ws.get("title") or stype)
        ref = str(ws.get("url_or_handle") or "").strip()
        min_score = int(ws.get("min_score") or 0)
        ws_id = int(ws["id"])

        if stype == "rss":
            return await fetch_rss_items(ref, title, ws_id)
        if stype == "reddit":
            return await fetch_reddit_items(ref, title, ws_id, min_score=min_score)
        if stype == "hackernews":
            return await fetch_hackernews_items(title, ws_id, min_score=min_score or 120)
        if stype == "github":
            return await fetch_github_trending_items(title, ws_id, since=ref or "daily", min_score=min_score or 80)
        if stype == "hf_papers":
            return await fetch_hf_papers_items(title, ws_id, min_score=min_score or 25)
        if stype == "bluesky":
            return await fetch_bluesky_items(ref, title, ws_id, min_score=min_score or 25)
        if stype == "twitter":
            return await fetch_twitter_items(
                ref,
                title,
                ws_id,
                min_score=min_score,
                x_bearer_token=self.config.x_bearer_token,
            )
        return []

    async def _poll_loop(self) -> None:
        """Фоновый цикл опроса активных веб-источников с учётом их poll_interval_min."""
        await asyncio.sleep(40)  # даём Telegram-боту и Userbot спокойно стартовать
        while True:
            try:
                enabled_global = (await self.db.get_setting("web_collectors_enabled", "1")) == "1"
                if enabled_global:
                    sources = await self.db.get_web_sources(only_enabled=True)
                    now = datetime.now(timezone.utc)
                    for ws in sources:
                        ws_id = int(ws["id"])
                        interval_min = max(10, int(ws.get("poll_interval_min") or 30))
                        last_dt = self._last_polled_mem.get(ws_id)
                        if last_dt is None and ws.get("last_polled_at"):
                            raw_lp = ws["last_polled_at"]
                            if isinstance(raw_lp, str):
                                try:
                                    last_dt = datetime.fromisoformat(raw_lp)
                                except Exception:
                                    last_dt = None
                            elif isinstance(raw_lp, datetime):
                                last_dt = raw_lp
                            if last_dt and last_dt.tzinfo is None:
                                last_dt = last_dt.replace(tzinfo=timezone.utc)

                        if last_dt and (now - last_dt) < timedelta(minutes=interval_min):
                            continue

                        self._last_polled_mem[ws_id] = now
                        await self.db.touch_web_source_polled(ws_id)
                        try:
                            items = await self._fetch_from_source(ws)
                            processed_new = 0
                            for item in items:
                                # Максимум 1 топовый пост за один цикл опроса источника (без спама в предложку!)
                                if processed_new >= 1:
                                    break
                                added = await self.process_raw_item(item, force=False)
                                if added:
                                    processed_new += 1
                                    await asyncio.sleep(2.0)
                        except Exception as exc:
                            logger.warning("Ошибка опроса веб-источника '%s': %s", ws.get("title"), exc)

                        await asyncio.sleep(1.5)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Сбой в цикле CollectorManager: %s", exc)

            await asyncio.sleep(90)

    async def poll_single_source(
        self,
        web_source_id: int,
        target_admin_id: int | None = None,
    ) -> tuple[bool, str]:
        """Ручной тестовый прогон одного веб-источника (кнопка «📥 Спарсить сейчас»)."""
        ws = await self.db.get_web_source(web_source_id)
        if not ws:
            return False, "Веб-источник не найден."

        items = await self._fetch_from_source(ws)
        await self.db.touch_web_source_polled(web_source_id)
        self._last_polled_mem[web_source_id] = datetime.now(timezone.utc)
        if not items:
            if ws["source_type"] == "twitter" and not str(ws["url_or_handle"]).startswith(("http://", "https://")) and not self.config.x_bearer_token:
                return (
                    False,
                    f"X (Twitter) заблокировал анонимное чтение ленты «{ws['title']}» без ключа.\n\n"
                    "Чтобы парсить этот аккаунт бесплатно и стабильно:\n"
                    "1) Создайте бесплатный RSS-фид на rss.app (или FetchRSS / свой RSSHub) для этого X-аккаунта;\n"
                    "2) Удалите старую запись и добавьте в «🌐 Веб-источники» полученную ссылку вида https://rss.app/feeds/....xml\n"
                    "(либо задайте X_BEARER_TOKEN в настройках Render).",
                )
            return False, f"Из «{ws['title']}» сейчас не удалось получить свежих записей (или фильтр рейтинга отсёк все посты)."

        # Берём самую первую необработанную запись, или самую свежую с force=True
        target_item = items[0]
        for cand in items:
            norm_u = normalize_url(cand.url or cand.item_id)
            if not await self.db.is_external_url_processed(norm_u):
                target_item = cand
                break

        ok, info = await self.process_raw_item(
            target_item,
            force=True,
            target_admin_id=target_admin_id,
            return_info=True,
        )
        return ok, info

    async def process_manual_url(
        self,
        url: str,
        admin_id: int,
    ) -> tuple[bool, str]:
        """Режим «Кинь любую ссылку → получи готовый пост с суммаризацией и картинкой»."""
        article = await ArticleFetcher.fetch(url)
        if not article.text or len(article.text.strip()) < 30:
            return False, "Не удалось извлечь текст со страницы (возможно, сайт закрыт авторизацией или пустой)."

        item = RawItem(
            source_type="manual_url",
            source_title=article.source_label or "Ссылка",
            item_id=f"manual:{normalize_url(article.url)}:{int(datetime.now(timezone.utc).timestamp())}",
            url=article.url,
            title=article.title,
            text=article.text,
            image_urls=article.image_urls,
            web_source_id=900000,
            needs_article_fetch=False,
        )
        return await self.process_raw_item(
            item,
            force=True,
            target_admin_id=admin_id,
            return_info=True,
        )

    async def process_raw_item(
        self,
        item: RawItem,
        force: bool = False,
        target_admin_id: int | None = None,
        return_info: bool = False,
    ) -> Any:
        """Единая точка обработки внешнего RawItem: дедубль → ArticleFetcher → картинки → 2-этапный ИИ → предложка."""
        norm_url = normalize_url(item.url or item.item_id)
        src_chat_id = -abs(item.web_source_id or 900000)
        msg_hash = stable_int64_hash(item.item_id or norm_url)

        if not force:
            if await self.db.is_post_processed(src_chat_id, msg_hash):
                return (False, "Уже обработано") if return_info else False
            if norm_url and await self.db.is_external_url_processed(norm_url):
                return (False, "Эта ссылка уже была обработана ранее") if return_info else False

        # Догружаем полный текст и og:image при необходимости
        enriched_title = item.title
        enriched_text = item.text
        image_urls = list(item.image_urls)
        if item.needs_article_fetch and item.url.startswith("http"):
            try:
                art = await ArticleFetcher.fetch(item.url)
                if art.text and len(art.text) > len(enriched_text):
                    enriched_text = f"{enriched_text}\n\n---\n{art.text}".strip()
                if art.title and (not enriched_title or len(enriched_title) < 12):
                    enriched_title = art.title
                for u in art.image_urls:
                    if u not in image_urls:
                        image_urls.append(u)
            except Exception as exc:
                logger.debug("ArticleFetcher догрузка не удалась для %s: %s", item.url[:80], exc)

        # Для статей/RSS/HN/GitHub/HF/Bluesky берём 1 лучшую обложку (чтобы пост всегда был единым без альбома),
        # для Reddit/X — до 2 уникальных фото (с дедупликацией по dHash!)
        max_imgs = 2 if item.source_type in ("reddit", "twitter") else 1
        media_items, media_hashes = await download_web_images(
            image_urls,
            prefix=f"web_{item.source_type}",
            max_images=max_imgs,
        )

        display_source = item.source_title.strip()

        async with self._ai_semaphore:
            if not force and norm_url and await self.db.is_external_url_processed(norm_url):
                self._cleanup_media(media_items)
                return (False, "Дубликат по URL") if return_info else False

            try:
                ai_res = await self.ai.summarize_web_item(
                    title=enriched_title,
                    raw_text=enriched_text,
                    source_url=item.url,
                    source_label=item.source_title,
                    has_media=len(media_items) > 0,
                    media_hashes=media_hashes,
                    force=force,
                )
            except Exception as exc:
                self._cleanup_media(media_items)
                logger.warning("Сбой ИИ при суммаризации веб-материала '%s': %s", enriched_title[:60], exc)
                return (False, f"Ошибка ИИ: {exc}") if return_info else False

            if ai_res.is_rejected and not force:
                logger.info(
                    "Веб-пост '%s' (%s) отклонён: %s",
                    enriched_title[:60],
                    item.source_title,
                    ai_res.reject_reason,
                )
                await self.db.create_post(
                    source_chat_id=src_chat_id,
                    source_msg_id=msg_hash,
                    source_title=display_source,
                    original_text=enriched_text[:6000],
                    rewritten_text="",
                    media_items=[],
                    status="filtered_ad",
                    topic_summary=ai_res.topic_summary,
                    media_hashes=media_hashes,
                    source_type=item.source_type,
                    external_url=norm_url,
                    ai_score=ai_res.ai_score,
                    ai_category=ai_res.ai_category,
                    embedding=ai_res.embedding,
                )
                self._cleanup_media(media_items)
                return (False, ai_res.reject_reason) if return_info else False

            post_id = await self.db.create_post(
                source_chat_id=src_chat_id,
                source_msg_id=msg_hash,
                source_title=display_source,
                original_text=enriched_text[:6000],
                rewritten_text=ai_res.rewritten_text,
                media_items=media_items,
                status="pending",
                topic_summary=ai_res.topic_summary,
                media_hashes=media_hashes,
                source_type=item.source_type,
                external_url=norm_url,
                ai_score=ai_res.ai_score,
                ai_category=ai_res.ai_category,
                embedding=ai_res.embedding,
            )

        auto_publish = (await self.db.get_setting("auto_publish", "0")) == "1"
        if auto_publish and not force:
            await self.publisher.publish_to_channel(post_id)
        else:
            await self.publisher.send_to_moderation(post_id, target_admin_id=target_admin_id)

        return (True, f"Пост #{post_id} готов и отправлен в предложку!") if return_info else True

    @staticmethod
    def _cleanup_media(media_items: list[dict[str, Any]]) -> None:
        Publisher.cleanup_post_media({"media_items": media_items})
