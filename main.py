import asyncio
import html as _html
import logging
import os
import socket
import sys

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage

from app.ai_service import AIService
from app.bot_handlers import setup_router
from app.collectors.manager import CollectorManager
from app.config import MEDIA_DIR, load_config
from app.database import Database
from app.publisher import Publisher
from app.userbot import PremiumPublisherClient, UserbotParser


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.WARNING)


async def start_healthcheck_server(port: int) -> web.AppRunner:
    """
    Легковесный HTTP-сервер для облачных платформ (Render, Koyeb, Railway),
    которые требуют открытый веб-порт для проверки работоспособности (Healthcheck).
    """
    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "tg_ai_autoposter_v2"})

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logging.getLogger("main").info("Healthcheck HTTP-сервер запущен на порту %d", port)
    return runner


async def periodic_media_cleanup() -> None:
    """Каждые 6 часов очищает старые временные медиафайлы (>72 ч) и пингует внешний URL Render."""
    import httpx

    tick = 0
    while True:
        if tick % 36 == 0:
            try:
                removed = Publisher.cleanup_stale_media_dir(MEDIA_DIR, max_age_hours=72)
                if removed:
                    logging.getLogger("main").info(
                        "Очищено устаревших временных медиафайлов: %d", removed
                    )
            except Exception:
                pass

        external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        if external_url:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.get(f"{external_url}/health")
            except Exception:
                pass

        tick += 1
        await asyncio.sleep(600)  # каждые 10 минут


async def publish_scheduler_loop(
    db: Database,
    publisher: Publisher,
    bot: Bot,
    admin_ids: list[int],
) -> None:
    """Фоновый планировщик отложенной публикации постов из очереди (проверка каждые 30 сек)."""
    logger = logging.getLogger("scheduler")
    await asyncio.sleep(15)
    while True:
        try:
            due_posts = await db.get_due_scheduled_posts()
            for post in due_posts:
                post_id = int(post["id"])
                logger.info("Публикую запланированный пост #%d по расписанию...", post_id)
                ok = await publisher.publish_to_channel(post_id)
                if ok:
                    snippet = (post.get("topic_summary") or post.get("source_title") or "")[:90]
                    for adm_id in admin_ids:
                        try:
                            await bot.send_message(
                                chat_id=adm_id,
                                text=f"⏰✅ Пост <b>#{post_id}</b> вышел в канал по расписанию!\n<i>{_html.escape(snippet)}</i>",
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass
                else:
                    # Чтобы не зацикливаться на битом посте — возвращаем в pending и уведомляем
                    await db.update_post_status(post_id, "pending")
                    logger.warning("Не удалось опубликовать запланированный пост #%d", post_id)
                await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Ошибка планировщика очереди: %s", exc)

        await asyncio.sleep(30)


class ResilientAiohttpSession(AiohttpSession):
    """
    Устойчивая сессия Telegram Bot API для облачных платформ (Render):
    - принудительно использует IPv4 (socket.AF_INET), исключая обрывы IPv6;
    - отключает залипание протухших keep-alive соединений (force_close=True);
    - автоматически делает до 2 быстрых повторов при TelegramNetworkError (Connection reset by peer).
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._connector_init["family"] = socket.AF_INET
        self._connector_init["force_close"] = True

    async def make_request(self, bot, method, timeout=None):
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return await super().make_request(bot, method, timeout=timeout)
            except TelegramNetworkError as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc


async def main() -> None:
    setup_logging()
    logger = logging.getLogger("main")

    try:
        config = load_config()
    except ValueError as err:
        logger.error("\n%s", err)
        return

    db = Database(config.db_path, database_url=config.database_url)
    await db.init()

    bot = Bot(token=config.bot_token, session=ResilientAiohttpSession())
    dp = Dispatcher(storage=MemoryStorage())

    ai_service = AIService(config=config, db=db)
    premium_publisher = PremiumPublisherClient(config=config, db=db)
    publisher = Publisher(
        bot=bot,
        config=config,
        db=db,
        premium_publisher=premium_publisher,
    )
    userbot = UserbotParser(
        config=config,
        db=db,
        ai_service=ai_service,
        publisher=publisher,
    )
    collectors = CollectorManager(
        config=config,
        db=db,
        ai=ai_service,
        publisher=publisher,
    )

    router = setup_router(
        config=config,
        db=db,
        ai=ai_service,
        publisher=publisher,
        userbot=userbot,
        premium_publisher=premium_publisher,
        collectors=collectors,
    )
    dp.include_router(router)

    # Запуск HTTP Healthcheck, если задана переменная PORT (облачный деплой)
    health_runner: web.AppRunner | None = None
    port_env = os.getenv("PORT", "").strip()
    if port_env.isdigit():
        health_runner = await start_healthcheck_server(int(port_env))

    cleanup_task = asyncio.create_task(periodic_media_cleanup())
    scheduler_task = asyncio.create_task(
        publish_scheduler_loop(db=db, publisher=publisher, bot=bot, admin_ids=config.admin_ids)
    )

    logger.info("Подключение к Telegram...")
    ub_ready = await userbot.start()
    pub_ready = await premium_publisher.start()
    await collectors.start()

    bot_info = await bot.get_me()
    logger.info("=========================================================")
    logger.info("AI MEDIA ENGINE 2.0 ЗАПУЩЕН: @%s", bot_info.username)
    logger.info("База данных: %s", db.backend_name)
    if not ub_ready:
        logger.info("Откройте @%s в Telegram, нажмите /start и кнопку 'Войти в Userbot'!", bot_info.username)
    else:
        logger.info("Userbot авторизован и слушает каналы-доноры!")
    if pub_ready:
        logger.info("Premium-публикатор авторизован и готов публиковать посты с <tg-emoji>!")
    logger.info("Мульти-источниковый веб-сборщик и планировщик очереди активны!")
    logger.info("=========================================================")

    active_sources = await db.get_sources(only_enabled=True)
    active_web = await db.get_web_sources(only_enabled=True)
    source_titles = ", ".join(s["title"] for s in active_sources) if active_sources else "нет"

    pub_status_line = (
        "💎 <b>Premium-публикатор:</b> подключен (анимации активны)\n"
        if pub_ready
        else "💎 <b>Premium-публикатор:</b> не подключен (можно подключить в /start)\n"
    )
    for admin_id in config.admin_ids:
        try:
            hint = (
                "Нажмите /start и кнопку <b>«🔑 Войти в Userbot»</b>, чтобы подключить чтение каналов."
                if not ub_ready
                else (
                    f"🗄 <b>БД:</b> <code>{db.backend_name}</code>\n"
                    f"📢 <b>ТГ-доноры ({len(active_sources)}):</b> <i>{_html.escape(source_titles)}</i>\n"
                    f"🌐 <b>Веб-источники:</b> {len(active_web)} активных (RSS, Reddit, HN, GitHub, HF, Bluesky/X)\n"
                    f"{pub_status_line}\n"
                    "💡 Просто отправьте боту любую ссылку (статья, GitHub, X, YouTube) для мгновенной суммаризации, или нажмите /start."
                )
            )
            await bot.send_message(
                chat_id=admin_id,
                text=f"🟢 <b>AI Media Engine 2.0 запущен!</b>\n{hint}",
                parse_mode="HTML",
            )
        except Exception:
            pass

    async def _startup_ai_probe() -> None:
        try:
            res = await ai_service.process_post("Вышла новая open-source LLM модель для вайбкодинга.")
            logger.info(
                "STARTUP_AI_OK (model=%s, score=%s, emb_dim=%s): %s",
                config.ai_model,
                res.ai_score,
                len(res.embedding) if res.embedding else 0,
                res.rewritten_text[:120],
            )
        except Exception as exc:
            logger.error("STARTUP_AI_FAIL: %s", exc)

    asyncio.create_task(_startup_ai_probe())

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        logger.info("Остановка сервисов...")
        cleanup_task.cancel()
        scheduler_task.cancel()
        await collectors.stop()
        if health_runner:
            await health_runner.cleanup()
        await premium_publisher.stop()
        await userbot.stop()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
