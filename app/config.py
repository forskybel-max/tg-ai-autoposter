import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
MEDIA_DIR = DATA_DIR / "media"
SESSIONS_DIR = DATA_DIR / "sessions"

for directory in (DATA_DIR, MEDIA_DIR, SESSIONS_DIR):
    directory.mkdir(parents=True, exist_ok=True)


FREEBIE_BADGE = "#халява"

DEFAULT_STYLE_PROMPT = (
    "Ты — шеф-редактор профильного Telegram-канала про Искусственный Интеллект (ИИ), нейросети, ИИ-халяву, "
    "вайбкодинг (разработку с ИИ) и важные технологии, связанные с ИИ.\n"
    "Правила работы с текстом:\n"
    "1. СОХРАНЯЙ СТРУКТУРУ ОРИГИНАЛА 1-В-1: не ломай абзацы и списки исходного поста! Если в оригинале обычный список — "
    "сохрани его пункты чистыми, НЕ придумывай от себя жирные подзаголовки в начале пунктов. Не оборачивай концовку в <blockquote>, "
    "если в оригинале не было цитаты.\n"
    "2. ВЫРЕЗАЙ ЛЮБУЮ ВСТРОЕННУЮ РЕКЛАМУ И ПОДПИСИ ДОНОРОВ: полностью удаляй названия чужих каналов в конце поста "
    "(например, «🙂 Не баг, а фича», «КиберТопор», «Бэкдор», «иишко» и их фирменный смайлик перед названием), а также встроенные "
    "рекламные вставки магазинов/спонсоров (например, «а для клиентов ЛАЧУГИ ничего не изменится» и ссылки на магазины).\n"
    "3. ВЫРЕЗАЙ ОБЩЕНИЕ АВТОРА С АУДИТОРИЕЙ: полностью удаляй выпрашивание реакций/комментариев и личные обещания автора донора "
    "(«50 реакций и я делаю подборку», «Ставьте 🔥», «Пишите в комментах», «Завтра выложу 2 часть»).\n"
    "4. КАСТОМНЫЕ ПРЕМИУМ-ЭМОДЗИ (<tg-emoji>): сохраняй смысловые теги <tg-emoji emoji-id=\"ЧИСЛО\">эмодзи</tg-emoji> "
    "в заголовке и маркерах списков (но удаляй смайлик-логотип рядом с подписью чужого канала в конце поста!).\n"
    "5. ССЫЛКИ: сохраняй только полезные ссылки по теме поста (на ИИ-сервисы, GitHub, нейронки, инструменты, статьи) через "
    '<a href="https://...">текст</a>. Удаляй рекламные ссылки на магазины и чужие Telegram-каналы.\n'
    "6. Используй ТОЛЬКО HTML-теги Telegram (<b>, <i>, <u>, <s>, <code>, <pre>, <blockquote>, <blockquote expandable>, "
    "<tg-spoiler>, <a href=\"...\">, <tg-emoji emoji-id=\"...\">), без Markdown."
)

DEFAULT_WEB_SOURCES: list[dict] = [
    # Официальные блоги AI-гигантов (RSS/Atom) — строгий фильтр на реальные релизы
    {
        "source_type": "rss",
        "title": "OpenAI News",
        "url_or_handle": "https://openai.com/news/rss.xml",
        "min_score": 0,
        "poll_interval_min": 45,
        "enabled": True,
    },
    {
        "source_type": "rss",
        "title": "Google AI Blog",
        "url_or_handle": "https://blog.google/technology/ai/rss/",
        "min_score": 0,
        "poll_interval_min": 45,
        "enabled": True,
    },
    {
        "source_type": "rss",
        "title": "Hugging Face Blog",
        "url_or_handle": "https://huggingface.co/blog/feed.xml",
        "min_score": 0,
        "poll_interval_min": 60,
        "enabled": True,
    },
    {
        "source_type": "rss",
        "title": "TechCrunch AI",
        "url_or_handle": "https://techcrunch.com/category/artificial-intelligence/feed/",
        "min_score": 0,
        "poll_interval_min": 60,
        "enabled": False,  # Много бизнес-сплетен — можно включить вручную в меню
    },
    # Reddit (высокий порог upvotes — только реально громкие релизы и вайбкодинг)
    {
        "source_type": "reddit",
        "title": "Reddit r/LocalLLaMA",
        "url_or_handle": "LocalLLaMA",
        "min_score": 300,
        "poll_interval_min": 45,
        "enabled": True,
    },
    {
        "source_type": "reddit",
        "title": "Reddit r/ClaudeAI",
        "url_or_handle": "ClaudeAI",
        "min_score": 300,
        "poll_interval_min": 45,
        "enabled": True,
    },
    {
        "source_type": "reddit",
        "title": "Reddit r/cursor",
        "url_or_handle": "cursor",
        "min_score": 200,
        "poll_interval_min": 60,
        "enabled": True,
    },
    {
        "source_type": "reddit",
        "title": "Reddit r/singularity",
        "url_or_handle": "singularity",
        "min_score": 500,
        "poll_interval_min": 60,
        "enabled": False,  # Слишком много спекуляций — на паузе по умолчанию
    },
    # Hacker News (на паузе по умолчанию — много эссе и драм)
    {
        "source_type": "hackernews",
        "title": "Hacker News (AI & Dev)",
        "url_or_handle": "ai_frontpage",
        "min_score": 250,
        "poll_interval_min": 60,
        "enabled": False,
    },
    # GitHub Trending (только быстрорастущие вирусные AI / Vibe Coding репозитории)
    {
        "source_type": "github",
        "title": "GitHub Trending (AI)",
        "url_or_handle": "daily",
        "min_score": 250,
        "poll_interval_min": 90,
        "enabled": True,
    },
    # Hugging Face Daily Papers (на паузе по умолчанию — слишком академические статьи)
    {
        "source_type": "hf_papers",
        "title": "Hugging Face Papers",
        "url_or_handle": "daily_papers",
        "min_score": 60,
        "poll_interval_min": 120,
        "enabled": False,
    },
    # Bluesky (только вирусные анонсы топ AI-лидеров)
    {
        "source_type": "bluesky",
        "title": "Bluesky AI Leaders",
        "url_or_handle": "huggingface.bsky.social,karpathy.bsky.social,anthropic.bsky.social",
        "min_score": 80,
        "poll_interval_min": 60,
        "enabled": True,
    },
]


@dataclass
class Config:
    # Telegram Userbot (Telethon) — с сайта https://my.telegram.org
    tg_api_id: int
    tg_api_hash: str
    tg_session_name: str

    # Telegram Bot (Aiogram) — от @BotFather
    bot_token: str
    admin_ids: list[int]
    target_channel: str | int  # @username канала или ID вида -1001234567890

    # Настройки ИИ (универсальные)
    ai_provider: str           # gemini | openai | openrouter | deepseek | groq | custom
    ai_api_key: str
    ai_model: str
    ai_base_url: str
    ai_proxy: str = ""         # Опциональный HTTP/SOCKS прокси для запросов к ИИ
    tg_string_session: str = ""  # Опциональная строковая сессия Telethon-парсера (твинка) для облака
    tg_publisher_session_name: str = ""  # Сессия аккаунта с Premium (основы) только для публикации в канал
    tg_publisher_string_session: str = ""  # Опциональная строковая сессия Premium-публикатора для облака

    # База данных (Supabase Postgres URL; если не задан — локальная SQLite)
    database_url: str = ""
    # Опциональный X/Twitter Bearer Token для официального API
    x_bearer_token: str = ""

    # Лимиты медиа (Bot API позволяет отправлять файлы до 50 МБ)
    max_media_size_mb: int = 45
    db_path: Path = field(default_factory=lambda: DATA_DIR / "autoposter.db")


def _parse_target_channel(raw: str) -> str | int:
    raw = raw.strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw


def _parse_admin_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if item.isdigit():
            ids.append(int(item))
    return ids


PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-4-hydrogen",
    ),
    "openai": (
        "https://api.openai.com/v1",
        "gpt-4o-mini",
    ),
    "openrouter": (
        "https://openrouter.ai/api/v1",
        "google/gemma-4-31b-it:free",
    ),
    "deepseek": (
        "https://api.deepseek.com/v1",
        "deepseek-chat",
    ),
    "groq": (
        "https://api.groq.com/openai/v1",
        "llama-3.3-70b-versatile",
    ),
}


def load_config() -> Config:
    api_id_raw = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    admin_ids_raw = os.getenv("ADMIN_IDS", "").strip()
    target_channel_raw = os.getenv("TARGET_CHANNEL", "").strip()

    missing = []
    if not api_id_raw or not api_id_raw.isdigit() or api_id_raw == "12345678":
        missing.append("TG_API_ID (укажите ваш реальный api_id с https://my.telegram.org)")
    if not api_hash or "your_api_hash" in api_hash:
        missing.append("TG_API_HASH (укажите ваш реальный api_hash с https://my.telegram.org)")
    if not bot_token or "your_bot_token" in bot_token:
        missing.append("BOT_TOKEN (укажите токен вашего бота от @BotFather)")
    if not admin_ids_raw or admin_ids_raw == "123456789":
        missing.append("ADMIN_IDS (укажите ваш реальный числовой Telegram ID от @userinfobot)")
    if not target_channel_raw or target_channel_raw == "@my_awesome_channel":
        missing.append("TARGET_CHANNEL (укажите @username вашего канала или его ID -100...)")

    ai_provider = os.getenv("AI_PROVIDER", "gemini").strip().lower()
    ai_api_key = os.getenv("AI_API_KEY", "").strip()
    if not ai_api_key or "your_ai_api_key" in ai_api_key:
        missing.append("AI_API_KEY (укажите API-ключ выбранной нейросети, например с https://aistudio.google.com/apikey)")

    if missing:
        joined = "\n  - ".join(missing)
        raise ValueError(
            f"Не заполнены обязательные переменные в файле .env:\n  - {joined}\n"
            f"Скопируйте .env.example в .env и укажите ваши данные."
        )

    default_url, default_model = PROVIDER_DEFAULTS.get(
        ai_provider, ("https://api.openai.com/v1", "gpt-4o-mini")
    )
    ai_base_url = os.getenv("AI_BASE_URL", "").strip() or default_url
    ai_model = os.getenv("AI_MODEL", "").strip() or default_model

    max_media_raw = os.getenv("MAX_MEDIA_SIZE_MB", "45").strip()
    max_media_mb = int(max_media_raw) if max_media_raw.isdigit() else 45

    return Config(
        tg_api_id=int(api_id_raw),
        tg_api_hash=api_hash,
        tg_session_name=str(SESSIONS_DIR / os.getenv("TG_SESSION_NAME", "userbot_reader")),
        tg_string_session=os.getenv("TG_STRING_SESSION", "").strip(),
        tg_publisher_session_name=str(
            SESSIONS_DIR / os.getenv("TG_PUBLISHER_SESSION_NAME", "userbot_publisher")
        ),
        tg_publisher_string_session=os.getenv("TG_PUBLISHER_STRING_SESSION", "").strip(),
        bot_token=bot_token,
        admin_ids=_parse_admin_ids(admin_ids_raw),
        target_channel=_parse_target_channel(target_channel_raw),
        ai_provider=ai_provider,
        ai_api_key=ai_api_key,
        ai_model=ai_model,
        ai_base_url=ai_base_url.rstrip("/"),
        ai_proxy=os.getenv("AI_PROXY", "").strip(),
        database_url=os.getenv("DATABASE_URL", "").strip(),
        x_bearer_token=os.getenv("X_BEARER_TOKEN", "").strip(),
        max_media_size_mb=max_media_mb,
    )
