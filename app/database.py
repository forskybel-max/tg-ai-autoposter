import hashlib
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from app.config import DEFAULT_STYLE_PROMPT, DEFAULT_WEB_SOURCES

logger = logging.getLogger(__name__)

DEFAULT_TG_SOURCES: list[dict[str, Any]] = [
    {"chat_id": -1001319248631, "title": "Бэкдор", "username_or_link": "@whackdoor", "is_private": 0, "enabled": 1},
    {"chat_id": -1003469689117, "title": "要 C 一下吗？", "username_or_link": "@pk_fns", "is_private": 0, "enabled": 1},
    {"chat_id": -1004418840629, "title": "老王技术资讯频道", "username_or_link": "@eooce_channel", "is_private": 0, "enabled": 1},
    {"chat_id": -1002546853359, "title": "Никита Велс | AI", "username_or_link": "https://telegram.me/+frtm7Hh88ss1NDBh", "is_private": 1, "enabled": 1},
    {"chat_id": -1002002176741, "title": "Бывший Скамер печатает..", "username_or_link": "https://t.me/+Akjabw9v_cI4Y2Ni", "is_private": 1, "enabled": 1},
    {"chat_id": -1001555418015, "title": "Вайб-кодинг", "username_or_link": "@vibecoding_tg", "is_private": 0, "enabled": 1},
    {"chat_id": -1002824239254, "title": "AI для своих", "username_or_link": "@ai4svoi", "is_private": 0, "enabled": 1},
    {"chat_id": -1002331256012, "title": "Матрица", "username_or_link": "@matrix_media_1", "is_private": 0, "enabled": 1},
    {"chat_id": -1002270345261, "title": "Александр Бубнов [ex. ИИШНЫЙ]", "username_or_link": "@aishnyy", "is_private": 0, "enabled": 1},
    {"chat_id": -1002011947245, "title": "Алексей Орфеев про бизнес и контент с помощью нейросетей и автоматизации", "username_or_link": "@AlekseyOrfeev", "is_private": 0, "enabled": 1},
    {"chat_id": -1002966261035, "title": "Vọc VN", "username_or_link": "@vocvnchanel", "is_private": 0, "enabled": 1},
    {"chat_id": -1002041340502, "title": "SGX", "username_or_link": "@crypto_sgx", "is_private": 0, "enabled": 1},
    {"chat_id": -1003799671340, "title": "выф", "username_or_link": "@wod304", "is_private": 0, "enabled": 1},
    {"chat_id": -1002857314778, "title": "НЕЙРО ПРОФИТ", "username_or_link": "@neuroprft", "is_private": 0, "enabled": 1},
    {"chat_id": -1002671714459, "title": "PK个人频道", "username_or_link": "@pk_oa", "is_private": 0, "enabled": 1},
    {"chat_id": -1001966291562, "title": "КиберТопор", "username_or_link": "https://t.me/cybers", "is_private": 1, "enabled": 1},
    {"chat_id": -1001758234692, "title": "XOR", "username_or_link": "@xor_journal", "is_private": 0, "enabled": 1},
    {"chat_id": -1001333809979, "title": "CodeCamp", "username_or_link": "https://t.me/codecamp", "is_private": 1, "enabled": 1},
    {"chat_id": -1001104344271, "title": "Не баг, а фича", "username_or_link": "@bugnotfeature", "is_private": 0, "enabled": 1},
]


def stable_int64_hash(text: str) -> int:
    """Детерминированный положительный 62-битный целочисленный хэш для веб-постов."""
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 62) - 1)


def _format_pgvector(vec: list[float] | None) -> str | None:
    if not vec:
        return None
    return "[" + ",".join(f"{float(v):.6f}" for v in vec) + "]"


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class Database:
    """
    Универсальный слой хранения данных:
    - При наличии DATABASE_URL использует Supabase Postgres (asyncpg + pgvector) — таблицы ap_*
      с вечным хранением настроек, каналов, истории и 768-мерным векторным антидублем.
    - Без DATABASE_URL автоматически использует локальную SQLite (aiosqlite).
    """

    def __init__(self, db_path: Path, database_url: str = ""):
        self.db_path = db_path
        self.database_url = (database_url or "").strip()
        self._use_pg = self.database_url.startswith(("postgres://", "postgresql://"))
        self._pool: Any = None

    @property
    def backend_name(self) -> str:
        return "Supabase Postgres + pgvector" if self._use_pg else f"SQLite ({self.db_path.name})"

    async def init(self) -> None:
        if self._use_pg:
            await self._init_pg()
        else:
            await self._init_sqlite()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _default_settings_dict(self) -> dict[str, str]:
        default_sig = os.getenv("DEFAULT_CHANNEL_SIGNATURE", "").strip()
        return {
            "style_prompt": DEFAULT_STYLE_PROMPT,
            "channel_signature": default_sig,
            "filter_ads": "1",
            "auto_publish": "0",
            "custom_emoji_palette": "",
            "emoji_list_bullet": "",
            "emoji_headline": "",
            "publisher_string_session": "",
            "min_ai_score": "7",
            "schedule_interval_hours": "2",
            "schedule_start_hour": "9",
            "schedule_end_hour": "23",
            "web_collectors_enabled": "1",
        }

    def _combined_tg_sources(self) -> list[dict[str, Any]]:
        combined = list(DEFAULT_TG_SOURCES)
        initial_sources_raw = os.getenv("INITIAL_SOURCES_JSON", "").strip()
        if initial_sources_raw:
            try:
                initial_list = json.loads(initial_sources_raw)
                if isinstance(initial_list, list):
                    combined.extend(initial_list)
            except Exception:
                pass
        return combined

    # ------------------------------------------------------------------
    # Инициализация Postgres (Supabase)
    # ------------------------------------------------------------------
    async def _init_pg(self) -> None:
        import asyncpg

        self._pool = await asyncpg.create_pool(
            dsn=self.database_url,
            min_size=1,
            max_size=5,
            command_timeout=20.0,
            statement_cache_size=0,  # Обязательно для Supavisor Transaction Pooler (порт 6543)
        )
        logger.info("Подключено к постоянной БД: Supabase Postgres (pgvector)")

        async with self._pool.acquire() as conn:
            # Сидинг настроек (ON CONFLICT DO NOTHING, чтобы не перезатирать настройки пользователя!)
            for k, v in self._default_settings_dict().items():
                await conn.execute(
                    "INSERT INTO public.ap_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
                    k,
                    v,
                )

            # Обновление устаревшего дефолтного промпта
            cur_prompt = await conn.fetchval(
                "SELECT value FROM public.ap_settings WHERE key = 'style_prompt'"
            )
            if cur_prompt and any(
                marker in cur_prompt
                for marker in (
                    "опытный главный редактор",
                    "БЕРЕЖНАЯ редактура, а не тотальное переписывание",
                    "шеф-редактор современного Telegram-канала",
                    "СТРОГО СОХРАНЯЯ оригинальную структуру, абзацы, списки и форматирование исходного поста",
                )
            ):
                await conn.execute(
                    "UPDATE public.ap_settings SET value = $1 WHERE key = 'style_prompt'",
                    DEFAULT_STYLE_PROMPT,
                )

            # Сидинг Telegram-доноров (только при отсутствии)
            for src in self._combined_tg_sources():
                try:
                    await conn.execute(
                        """
                        INSERT INTO public.ap_sources (chat_id, title, username_or_link, is_private, enabled)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (chat_id) DO NOTHING
                        """,
                        int(src["chat_id"]),
                        str(src["title"]),
                        str(src["username_or_link"]),
                        bool(int(src.get("is_private", 0))),
                        bool(int(src.get("enabled", 1))),
                    )
                except Exception:
                    pass

            # Сидинг веб-источников (если таблица пустая — чтобы пользователь мог свободно удалять ненужные)
            web_cnt = await conn.fetchval("SELECT COUNT(*) FROM public.ap_web_sources")
            if int(web_cnt or 0) == 0:
                for ws in DEFAULT_WEB_SOURCES:
                    await conn.execute(
                        """
                        INSERT INTO public.ap_web_sources
                            (source_type, title, url_or_handle, min_score, poll_interval_min, enabled)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (url_or_handle) DO NOTHING
                        """,
                        ws["source_type"],
                        ws["title"],
                        ws["url_or_handle"],
                        int(ws.get("min_score", 0)),
                        int(ws.get("poll_interval_min", 30)),
                        bool(ws.get("enabled", True)),
                    )

    # ------------------------------------------------------------------
    # Инициализация SQLite (локальный фоллбэк)
    # ------------------------------------------------------------------
    async def _init_sqlite(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    chat_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    username_or_link TEXT NOT NULL,
                    is_private INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS web_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url_or_handle TEXT NOT NULL UNIQUE,
                    min_score INTEGER NOT NULL DEFAULT 0,
                    poll_interval_min INTEGER NOT NULL DEFAULT 30,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_polled_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL DEFAULT 'telegram',
                    source_chat_id INTEGER NOT NULL,
                    source_msg_id INTEGER NOT NULL,
                    source_title TEXT NOT NULL,
                    external_url TEXT NOT NULL DEFAULT '',
                    original_text TEXT NOT NULL,
                    rewritten_text TEXT NOT NULL,
                    media_json TEXT NOT NULL DEFAULT '[]',
                    use_media INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    topic_summary TEXT NOT NULL DEFAULT '',
                    media_hashes TEXT NOT NULL DEFAULT '[]',
                    ai_score INTEGER NOT NULL DEFAULT 0,
                    ai_category TEXT NOT NULL DEFAULT '',
                    embedding_json TEXT NOT NULL DEFAULT '',
                    scheduled_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(source_chat_id, source_msg_id)
                )
                """
            )
            async with db.execute("PRAGMA table_info(posts)") as cur:
                existing_cols = {row[1] for row in await cur.fetchall()}
            migrations = [
                ("source_type", "TEXT NOT NULL DEFAULT 'telegram'"),
                ("external_url", "TEXT NOT NULL DEFAULT ''"),
                ("topic_summary", "TEXT NOT NULL DEFAULT ''"),
                ("media_hashes", "TEXT NOT NULL DEFAULT '[]'"),
                ("ai_score", "INTEGER NOT NULL DEFAULT 0"),
                ("ai_category", "TEXT NOT NULL DEFAULT ''"),
                ("embedding_json", "TEXT NOT NULL DEFAULT ''"),
                ("scheduled_at", "TIMESTAMP"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    await db.execute(f"ALTER TABLE posts ADD COLUMN {col_name} {col_def}")

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

            for k, v in self._default_settings_dict().items():
                await db.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

            async with db.execute("SELECT value FROM settings WHERE key = 'style_prompt'") as cur:
                row = await cur.fetchone()
                if row and any(
                    marker in row[0]
                    for marker in (
                        "опытный главный редактор",
                        "БЕРЕЖНАЯ редактура, а не тотальное переписывание",
                        "шеф-редактор современного Telegram-канала",
                        "СТРОГО СОХРАНЯЯ оригинальную структуру, абзацы, списки и форматирование исходного поста",
                    )
                ):
                    await db.execute(
                        "UPDATE settings SET value = ? WHERE key = 'style_prompt'",
                        (DEFAULT_STYLE_PROMPT,),
                    )

            for src in self._combined_tg_sources():
                try:
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO sources (chat_id, title, username_or_link, is_private, enabled)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            int(src["chat_id"]),
                            str(src["title"]),
                            str(src["username_or_link"]),
                            int(src.get("is_private", 0)),
                            int(src.get("enabled", 1)),
                        ),
                    )
                except Exception:
                    pass

            async with db.execute("SELECT COUNT(*) FROM web_sources") as cur:
                cnt_row = await cur.fetchone()
            if not cnt_row or int(cnt_row[0]) == 0:
                for ws in DEFAULT_WEB_SOURCES:
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO web_sources
                            (source_type, title, url_or_handle, min_score, poll_interval_min, enabled)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ws["source_type"],
                            ws["title"],
                            ws["url_or_handle"],
                            int(ws.get("min_score", 0)),
                            int(ws.get("poll_interval_min", 30)),
                            int(bool(ws.get("enabled", True))),
                        ),
                    )

            await db.commit()

    # ==================================================================
    # Telegram каналы-доноры (ap_sources / sources)
    # ==================================================================

    async def add_source(
        self,
        chat_id: int,
        title: str,
        username_or_link: str,
        is_private: bool = False,
    ) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO public.ap_sources (chat_id, title, username_or_link, is_private, enabled)
                    VALUES ($1, $2, $3, $4, TRUE)
                    ON CONFLICT (chat_id) DO UPDATE SET
                        title = EXCLUDED.title,
                        username_or_link = EXCLUDED.username_or_link,
                        is_private = EXCLUDED.is_private,
                        enabled = TRUE
                    """,
                    int(chat_id),
                    title,
                    username_or_link,
                    bool(is_private),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO sources (chat_id, title, username_or_link, is_private, enabled)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title = excluded.title,
                    username_or_link = excluded.username_or_link,
                    is_private = excluded.is_private,
                    enabled = 1
                """,
                (chat_id, title, username_or_link, int(is_private)),
            )
            await db.commit()

    async def get_sources(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        if self._use_pg:
            query = "SELECT chat_id, title, username_or_link, is_private, enabled FROM public.ap_sources"
            if only_enabled:
                query += " WHERE enabled = TRUE"
            query += " ORDER BY created_at DESC"
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query)
                return [
                    {
                        "chat_id": int(r["chat_id"]),
                        "title": r["title"],
                        "username_or_link": r["username_or_link"],
                        "is_private": int(bool(r["is_private"])),
                        "enabled": int(bool(r["enabled"])),
                    }
                    for r in rows
                ]

        query = "SELECT chat_id, title, username_or_link, is_private, enabled FROM sources"
        if only_enabled:
            query += " WHERE enabled = 1"
        query += " ORDER BY created_at DESC"
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(query) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def get_source(self, chat_id: int) -> dict[str, Any] | None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                r = await conn.fetchrow(
                    "SELECT chat_id, title, username_or_link, is_private, enabled FROM public.ap_sources WHERE chat_id = $1",
                    int(chat_id),
                )
                if not r:
                    return None
                return {
                    "chat_id": int(r["chat_id"]),
                    "title": r["title"],
                    "username_or_link": r["username_or_link"],
                    "is_private": int(bool(r["is_private"])),
                    "enabled": int(bool(r["enabled"])),
                }

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT chat_id, title, username_or_link, is_private, enabled FROM sources WHERE chat_id = ?",
                (chat_id,),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def toggle_source(self, chat_id: int) -> bool:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "UPDATE public.ap_sources SET enabled = NOT enabled WHERE chat_id = $1 RETURNING enabled",
                    int(chat_id),
                )
                return bool(val)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE sources SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE chat_id = ?",
                (chat_id,),
            )
            await db.commit()
            async with db.execute(
                "SELECT enabled FROM sources WHERE chat_id = ?", (chat_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return bool(row[0]) if row else False

    async def delete_source(self, chat_id: int) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("DELETE FROM public.ap_sources WHERE chat_id = $1", int(chat_id))
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM sources WHERE chat_id = ?", (chat_id,))
            await db.commit()

    # ==================================================================
    # Внешние веб-источники (RSS, X/Twitter, Reddit, HN, GitHub, HF, Bluesky)
    # ==================================================================

    async def add_web_source(
        self,
        source_type: str,
        title: str,
        url_or_handle: str,
        min_score: int = 0,
        poll_interval_min: int = 30,
        enabled: bool = True,
    ) -> int:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                row_id = await conn.fetchval(
                    """
                    INSERT INTO public.ap_web_sources
                        (source_type, title, url_or_handle, min_score, poll_interval_min, enabled)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (url_or_handle) DO UPDATE SET
                        source_type = EXCLUDED.source_type,
                        title = EXCLUDED.title,
                        min_score = EXCLUDED.min_score,
                        poll_interval_min = EXCLUDED.poll_interval_min,
                        enabled = TRUE
                    RETURNING id
                    """,
                    source_type.strip().lower(),
                    title.strip(),
                    url_or_handle.strip(),
                    int(min_score),
                    max(5, int(poll_interval_min)),
                    bool(enabled),
                )
                return int(row_id)

        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO web_sources
                    (source_type, title, url_or_handle, min_score, poll_interval_min, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(url_or_handle) DO UPDATE SET
                    source_type = excluded.source_type,
                    title = excluded.title,
                    min_score = excluded.min_score,
                    poll_interval_min = excluded.poll_interval_min,
                    enabled = 1
                RETURNING id
                """,
                (
                    source_type.strip().lower(),
                    title.strip(),
                    url_or_handle.strip(),
                    int(min_score),
                    max(5, int(poll_interval_min)),
                    int(bool(enabled)),
                ),
            )
            row = await cur.fetchone()
            await db.commit()
            return int(row[0])

    async def get_web_sources(
        self, only_enabled: bool = False, source_type: str | None = None
    ) -> list[dict[str, Any]]:
        if self._use_pg:
            clauses: list[str] = []
            params: list[Any] = []
            if only_enabled:
                clauses.append("enabled = TRUE")
            if source_type:
                params.append(source_type)
                clauses.append(f"source_type = ${len(params)}")
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            query = (
                "SELECT id, source_type, title, url_or_handle, min_score, poll_interval_min, enabled, last_polled_at "
                f"FROM public.ap_web_sources{where} ORDER BY source_type, id ASC"
            )
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query, *params)
                return [
                    {
                        "id": int(r["id"]),
                        "source_type": r["source_type"],
                        "title": r["title"],
                        "url_or_handle": r["url_or_handle"],
                        "min_score": int(r["min_score"]),
                        "poll_interval_min": int(r["poll_interval_min"]),
                        "enabled": int(bool(r["enabled"])),
                        "last_polled_at": r["last_polled_at"],
                    }
                    for r in rows
                ]

        clauses_sq: list[str] = []
        params_sq: list[Any] = []
        if only_enabled:
            clauses_sq.append("enabled = 1")
        if source_type:
            clauses_sq.append("source_type = ?")
            params_sq.append(source_type)
        where_sq = (" WHERE " + " AND ".join(clauses_sq)) if clauses_sq else ""
        query = (
            "SELECT id, source_type, title, url_or_handle, min_score, poll_interval_min, enabled, last_polled_at "
            f"FROM web_sources{where_sq} ORDER BY source_type, id ASC"
        )
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(query, params_sq) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def get_web_source(self, web_source_id: int) -> dict[str, Any] | None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                r = await conn.fetchrow(
                    """
                    SELECT id, source_type, title, url_or_handle, min_score, poll_interval_min, enabled, last_polled_at
                    FROM public.ap_web_sources WHERE id = $1
                    """,
                    int(web_source_id),
                )
                if not r:
                    return None
                return {
                    "id": int(r["id"]),
                    "source_type": r["source_type"],
                    "title": r["title"],
                    "url_or_handle": r["url_or_handle"],
                    "min_score": int(r["min_score"]),
                    "poll_interval_min": int(r["poll_interval_min"]),
                    "enabled": int(bool(r["enabled"])),
                    "last_polled_at": r["last_polled_at"],
                }

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, source_type, title, url_or_handle, min_score, poll_interval_min, enabled, last_polled_at "
                "FROM web_sources WHERE id = ?",
                (int(web_source_id),),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def toggle_web_source(self, web_source_id: int) -> bool:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "UPDATE public.ap_web_sources SET enabled = NOT enabled WHERE id = $1 RETURNING enabled",
                    int(web_source_id),
                )
                return bool(val)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE web_sources SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (int(web_source_id),),
            )
            await db.commit()
            async with db.execute(
                "SELECT enabled FROM web_sources WHERE id = ?", (int(web_source_id),)
            ) as cur:
                row = await cur.fetchone()
                return bool(row[0]) if row else False

    async def delete_web_source(self, web_source_id: int) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute("DELETE FROM public.ap_web_sources WHERE id = $1", int(web_source_id))
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM web_sources WHERE id = ?", (int(web_source_id),))
            await db.commit()

    async def touch_web_source_polled(self, web_source_id: int) -> None:
        now = datetime.now(timezone.utc)
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "UPDATE public.ap_web_sources SET last_polled_at = $1 WHERE id = $2",
                    now,
                    int(web_source_id),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE web_sources SET last_polled_at = ? WHERE id = ?",
                (now.isoformat(), int(web_source_id)),
            )
            await db.commit()

    # ==================================================================
    # Посты, векторный антидубль и расписание (ap_posts / posts)
    # ==================================================================

    async def is_post_processed(self, source_chat_id: int, source_msg_id: int) -> bool:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "SELECT 1 FROM public.ap_posts WHERE source_chat_id = $1 AND source_msg_id = $2 LIMIT 1",
                    int(source_chat_id),
                    int(source_msg_id),
                )
                return val is not None

        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT 1 FROM posts WHERE source_chat_id = ? AND source_msg_id = ?",
                (source_chat_id, source_msg_id),
            ) as cursor:
                return await cursor.fetchone() is not None

    async def are_any_posts_processed(
        self, source_chat_id: int, msg_ids: list[int]
    ) -> bool:
        if not msg_ids:
            return False
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "SELECT 1 FROM public.ap_posts WHERE source_chat_id = $1 AND source_msg_id = ANY($2::bigint[]) LIMIT 1",
                    int(source_chat_id),
                    [int(m) for m in msg_ids],
                )
                return val is not None

        placeholders = ",".join("?" for _ in msg_ids)
        query = (
            f"SELECT 1 FROM posts WHERE source_chat_id = ? "
            f"AND source_msg_id IN ({placeholders}) LIMIT 1"
        )
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(query, (source_chat_id, *msg_ids)) as cursor:
                return await cursor.fetchone() is not None

    async def is_external_url_processed(self, normalized_url: str) -> bool:
        norm = (normalized_url or "").strip().lower()
        if not norm:
            return False
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "SELECT 1 FROM public.ap_posts WHERE external_url = $1 LIMIT 1",
                    norm,
                )
                return val is not None

        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT 1 FROM posts WHERE external_url = ? LIMIT 1", (norm,)
            ) as cur:
                return await cur.fetchone() is not None

    async def find_vector_duplicate(
        self,
        embedding: list[float] | None,
        threshold: float = 0.86,
        days: int = 14,
    ) -> tuple[bool, str, float]:
        """
        Ищет ближайший по косинусному сходству пост за последние N дней.
        Ловит переводы и пересказы одной и той же новости на EN / ZH / RU!
        """
        if not embedding:
            return False, "", 0.0

        if self._use_pg:
            vec_literal = _format_pgvector(embedding)
            try:
                async with self._pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        SELECT id, source_title, topic_summary,
                               (1.0 - (embedding OPERATOR(extensions.<=>) $1::extensions.vector)) AS sim
                        FROM public.ap_posts
                        WHERE embedding IS NOT NULL
                          AND created_at >= NOW() - make_interval(days => $2)
                        ORDER BY embedding OPERATOR(extensions.<=>) $1::extensions.vector ASC
                        LIMIT 1
                        """,
                        vec_literal,
                        int(days),
                    )
                if row and row["sim"] is not None:
                    sim = float(row["sim"])
                    if sim >= threshold:
                        topic = (row["topic_summary"] or row["source_title"] or f"#{row['id']}")[:90]
                        return (
                            True,
                            f"Векторный антидубль ({sim:.2f}): похоже на пост #{row['id']} («{topic}»)",
                            sim,
                        )
                    return False, "", sim
            except Exception as exc:
                logger.warning("Ошибка векторного поиска pgvector: %s", exc)
            return False, "", 0.0

        # SQLite fallback: локальный расчёт косинусного сходства
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        best_sim = 0.0
        best_info = ""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                """
                SELECT id, source_title, topic_summary, embedding_json
                FROM posts
                WHERE embedding_json != '' AND created_at >= ?
                ORDER BY id DESC LIMIT 300
                """,
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()
        for r in rows:
            try:
                vec = json.loads(r[3])
                if not isinstance(vec, list):
                    continue
                sim = _cosine_similarity(embedding, vec)
                if sim > best_sim:
                    best_sim = sim
                    topic = (r[2] or r[1] or f"#{r[0]}")[:90]
                    best_info = f"Векторный антидубль ({sim:.2f}): похоже на пост #{r[0]} («{topic}»)"
            except Exception:
                continue
        if best_sim >= threshold:
            return True, best_info, best_sim
        return False, "", best_sim

    async def get_recent_post_snippets(self, limit: int = 60) -> list[str]:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT topic_summary, COALESCE(NULLIF(rewritten_text, ''), original_text) AS body
                    FROM public.ap_posts
                    WHERE status IN ('pending', 'scheduled', 'published', 'rejected')
                      AND (topic_summary <> '' OR rewritten_text <> '' OR original_text <> '')
                    ORDER BY id DESC LIMIT $1
                    """,
                    int(limit),
                )
                raw_pairs = [(r["topic_summary"], r["body"]) for r in rows]
        else:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    """
                    SELECT topic_summary, COALESCE(NULLIF(rewritten_text, ''), original_text)
                    FROM posts
                    WHERE status IN ('pending', 'scheduled', 'published', 'rejected')
                      AND (topic_summary != '' OR rewritten_text != '' OR original_text != '')
                    ORDER BY id DESC LIMIT ?
                    """,
                    (limit,),
                ) as cursor:
                    raw_pairs = [(r[0], r[1]) for r in await cursor.fetchall()]

        snippets: list[str] = []
        for topic_raw, body_raw in raw_pairs:
            topic = str(topic_raw or "").strip()
            if topic:
                snippets.append(topic[:180])
                continue
            plain = re.sub(r"</?[a-zA-Z0-9_-]+(?:\s+[^>]*)?>", "", str(body_raw or ""))
            plain = re.sub(r"\s+", " ", plain).strip()
            if plain:
                snippets.append(plain[:170])
        return snippets

    async def get_recent_posts_for_dedup(
        self, limit: int = 150
    ) -> list[tuple[str, str, str, list[str]]]:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT original_text, rewritten_text, topic_summary, media_hashes
                    FROM public.ap_posts
                    WHERE (original_text <> '' OR rewritten_text <> '' OR media_hashes <> '[]')
                    ORDER BY id DESC LIMIT $1
                    """,
                    int(limit),
                )
                raw_rows = [
                    (r["original_text"], r["rewritten_text"], r["topic_summary"], r["media_hashes"])
                    for r in rows
                ]
        else:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    """
                    SELECT original_text, rewritten_text, topic_summary, media_hashes
                    FROM posts
                    WHERE (original_text != '' OR rewritten_text != '' OR media_hashes != '[]')
                    ORDER BY id DESC LIMIT ?
                    """,
                    (limit,),
                ) as cursor:
                    raw_rows = list(await cursor.fetchall())

        result: list[tuple[str, str, str, list[str]]] = []
        for r in raw_rows:
            try:
                hashes = json.loads(r[3] or "[]")
                if not isinstance(hashes, list):
                    hashes = []
            except Exception:
                hashes = []
            result.append(
                (
                    str(r[0] or ""),
                    str(r[1] or ""),
                    str(r[2] or ""),
                    [str(h) for h in hashes if h],
                )
            )
        return result

    async def create_post(
        self,
        source_chat_id: int,
        source_msg_id: int,
        source_title: str,
        original_text: str,
        rewritten_text: str,
        media_items: list[dict[str, Any]],
        status: str = "pending",
        topic_summary: str = "",
        media_hashes: list[str] | None = None,
        source_type: str = "telegram",
        external_url: str = "",
        ai_score: int = 0,
        ai_category: str = "",
        embedding: list[float] | None = None,
        scheduled_at: datetime | None = None,
    ) -> int:
        media_json = json.dumps(media_items, ensure_ascii=False)
        hashes_json = json.dumps(media_hashes or [], ensure_ascii=False)
        use_media_bool = bool(media_items)
        norm_ext_url = (external_url or "").strip().lower()[:600]
        clean_topic = (topic_summary or "").strip()[:240]

        if self._use_pg:
            vec_literal = _format_pgvector(embedding)
            async with self._pool.acquire() as conn:
                post_id = await conn.fetchval(
                    """
                    INSERT INTO public.ap_posts (
                        source_type, source_chat_id, source_msg_id, source_title,
                        external_url, original_text, rewritten_text, media_json, use_media,
                        status, topic_summary, media_hashes, ai_score, ai_category,
                        embedding, scheduled_at
                    )
                    VALUES (
                        $1, $2, $3, $4,
                        $5, $6, $7, $8, $9,
                        $10, $11, $12, $13, $14,
                        $15::extensions.vector, $16
                    )
                    ON CONFLICT (source_chat_id, source_msg_id) DO UPDATE SET
                        rewritten_text = EXCLUDED.rewritten_text,
                        media_json = EXCLUDED.media_json,
                        status = EXCLUDED.status,
                        ai_score = CASE WHEN EXCLUDED.ai_score > 0 THEN EXCLUDED.ai_score ELSE public.ap_posts.ai_score END,
                        ai_category = CASE WHEN EXCLUDED.ai_category <> '' THEN EXCLUDED.ai_category ELSE public.ap_posts.ai_category END,
                        topic_summary = CASE WHEN EXCLUDED.topic_summary <> '' THEN EXCLUDED.topic_summary ELSE public.ap_posts.topic_summary END,
                        media_hashes = CASE WHEN EXCLUDED.media_hashes <> '[]' THEN EXCLUDED.media_hashes ELSE public.ap_posts.media_hashes END,
                        embedding = COALESCE(EXCLUDED.embedding, public.ap_posts.embedding)
                    RETURNING id
                    """,
                    source_type or "telegram",
                    int(source_chat_id),
                    int(source_msg_id),
                    source_title,
                    norm_ext_url,
                    original_text,
                    rewritten_text,
                    media_json,
                    use_media_bool,
                    status,
                    clean_topic,
                    hashes_json,
                    int(ai_score),
                    (ai_category or "")[:64],
                    vec_literal,
                    scheduled_at,
                )
                return int(post_id)

        emb_json = json.dumps(embedding) if embedding else ""
        sched_iso = scheduled_at.isoformat() if scheduled_at else None
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                INSERT INTO posts (
                    source_type, source_chat_id, source_msg_id, source_title,
                    external_url, original_text, rewritten_text, media_json, use_media,
                    status, topic_summary, media_hashes, ai_score, ai_category,
                    embedding_json, scheduled_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_chat_id, source_msg_id) DO UPDATE SET
                    rewritten_text = excluded.rewritten_text,
                    media_json = excluded.media_json,
                    status = excluded.status,
                    ai_score = CASE WHEN excluded.ai_score > 0 THEN excluded.ai_score ELSE posts.ai_score END,
                    ai_category = CASE WHEN excluded.ai_category != '' THEN excluded.ai_category ELSE posts.ai_category END,
                    topic_summary = CASE WHEN excluded.topic_summary != '' THEN excluded.topic_summary ELSE posts.topic_summary END,
                    media_hashes = CASE WHEN excluded.media_hashes != '[]' THEN excluded.media_hashes ELSE posts.media_hashes END,
                    embedding_json = CASE WHEN excluded.embedding_json != '' THEN excluded.embedding_json ELSE posts.embedding_json END
                RETURNING id
                """,
                (
                    source_type or "telegram",
                    source_chat_id,
                    source_msg_id,
                    source_title,
                    norm_ext_url,
                    original_text,
                    rewritten_text,
                    media_json,
                    int(use_media_bool),
                    status,
                    clean_topic,
                    hashes_json,
                    int(ai_score),
                    (ai_category or "")[:64],
                    emb_json,
                    sched_iso,
                ),
            )
            row = await cursor.fetchone()
            await db.commit()
            return int(row[0])

    @staticmethod
    def _row_to_post_dict(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["media_items"] = json.loads(data.get("media_json") or "[]")
        data["use_media"] = int(bool(data.get("use_media", 1)))
        data["ai_score"] = int(data.get("ai_score") or 0)
        data["source_type"] = str(data.get("source_type") or "telegram")
        data["external_url"] = str(data.get("external_url") or "")
        return data

    async def get_post(self, post_id: int) -> dict[str, Any] | None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT id, source_type, source_chat_id, source_msg_id, source_title,
                           external_url, original_text, rewritten_text, media_json, use_media,
                           status, topic_summary, media_hashes, ai_score, ai_category,
                           scheduled_at, created_at
                    FROM public.ap_posts WHERE id = $1
                    """,
                    int(post_id),
                )
                return self._row_to_post_dict(row) if row else None

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)) as cursor:
                row = await cursor.fetchone()
                return self._row_to_post_dict(row) if row else None

    async def update_post_text(self, post_id: int, new_text: str) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "UPDATE public.ap_posts SET rewritten_text = $1 WHERE id = $2",
                    new_text,
                    int(post_id),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE posts SET rewritten_text = ? WHERE id = ?",
                (new_text, post_id),
            )
            await db.commit()

    async def toggle_post_media(self, post_id: int) -> bool:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "UPDATE public.ap_posts SET use_media = NOT use_media WHERE id = $1 RETURNING use_media",
                    int(post_id),
                )
                return bool(val)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE posts SET use_media = CASE WHEN use_media = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (post_id,),
            )
            await db.commit()
            async with db.execute(
                "SELECT use_media FROM posts WHERE id = ?", (post_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return bool(row[0]) if row else False

    async def update_post_status(self, post_id: int, status: str) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "UPDATE public.ap_posts SET status = $1 WHERE id = $2",
                    status,
                    int(post_id),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE posts SET status = ? WHERE id = ?",
                (status, post_id),
            )
            await db.commit()

    # ------------------------------------------------------------------
    # Очередь отложенного постинга и Дайджест
    # ------------------------------------------------------------------

    async def schedule_post(self, post_id: int, scheduled_at: datetime) -> None:
        dt_utc = scheduled_at.astimezone(timezone.utc) if scheduled_at.tzinfo else scheduled_at.replace(tzinfo=timezone.utc)
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "UPDATE public.ap_posts SET status = 'scheduled', scheduled_at = $1 WHERE id = $2",
                    dt_utc,
                    int(post_id),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE posts SET status = 'scheduled', scheduled_at = ? WHERE id = ?",
                (dt_utc.isoformat(), int(post_id)),
            )
            await db.commit()

    async def get_scheduled_posts(self) -> list[dict[str, Any]]:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id, source_type, source_chat_id, source_msg_id, source_title,
                           external_url, original_text, rewritten_text, media_json, use_media,
                           status, topic_summary, media_hashes, ai_score, ai_category,
                           scheduled_at, created_at
                    FROM public.ap_posts
                    WHERE status = 'scheduled'
                    ORDER BY scheduled_at ASC NULLS LAST
                    """
                )
                return [self._row_to_post_dict(r) for r in rows]

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM posts WHERE status = 'scheduled' ORDER BY scheduled_at ASC"
            ) as cur:
                return [self._row_to_post_dict(r) for r in await cur.fetchall()]

    async def get_due_scheduled_posts(self) -> list[dict[str, Any]]:
        now_utc = datetime.now(timezone.utc)
        if self._use_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id, source_type, source_chat_id, source_msg_id, source_title,
                           external_url, original_text, rewritten_text, media_json, use_media,
                           status, topic_summary, media_hashes, ai_score, ai_category,
                           scheduled_at, created_at
                    FROM public.ap_posts
                    WHERE status = 'scheduled' AND scheduled_at IS NOT NULL AND scheduled_at <= $1
                    ORDER BY scheduled_at ASC
                    LIMIT 5
                    """,
                    now_utc,
                )
                return [self._row_to_post_dict(r) for r in rows]

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM posts WHERE status = 'scheduled' AND scheduled_at IS NOT NULL AND scheduled_at <= ? "
                "ORDER BY scheduled_at ASC LIMIT 5",
                (now_utc.isoformat(),),
            ) as cur:
                return [self._row_to_post_dict(r) for r in await cur.fetchall()]

    async def get_next_schedule_slot(
        self,
        interval_hours: int | None = None,
        start_hour: int | None = None,
        end_hour: int | None = None,
        tz_offset_hours: int = 3,
    ) -> datetime:
        """Вычисляет ближайший свободный слот публикации в окне [start_hour..end_hour] МСК."""
        if interval_hours is None:
            interval_hours = max(1, int(await self.get_setting("schedule_interval_hours", "2") or "2"))
        if start_hour is None:
            start_hour = int(await self.get_setting("schedule_start_hour", "9") or "9")
        if end_hour is None:
            end_hour = int(await self.get_setting("schedule_end_hour", "23") or "23")

        tz = timezone(timedelta(hours=tz_offset_hours))
        now_local = datetime.now(tz)

        scheduled = await self.get_scheduled_posts()
        last_dt_local: datetime | None = None
        for p in scheduled:
            raw_dt = p.get("scheduled_at")
            if not raw_dt:
                continue
            if isinstance(raw_dt, str):
                try:
                    dt = datetime.fromisoformat(raw_dt)
                except Exception:
                    continue
            else:
                dt = raw_dt
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_loc = dt.astimezone(tz)
            if last_dt_local is None or dt_loc > last_dt_local:
                last_dt_local = dt_loc

        if last_dt_local and last_dt_local > now_local:
            candidate = last_dt_local + timedelta(hours=interval_hours)
        else:
            # Округляем ближайшее время к следующему получасу/часу (+20 мин минимум)
            base = now_local + timedelta(minutes=25)
            candidate = base.replace(minute=0 if base.minute < 30 else 30, second=0, microsecond=0)
            if candidate <= now_local + timedelta(minutes=10):
                candidate += timedelta(minutes=30)

        # Проверяем рабочее окно [start_hour..end_hour]
        if candidate.hour < start_hour:
            candidate = candidate.replace(hour=start_hour, minute=0, second=0, microsecond=0)
        elif candidate.hour > end_hour or (candidate.hour == end_hour and candidate.minute > 0):
            next_day = candidate + timedelta(days=1)
            candidate = next_day.replace(hour=start_hour, minute=0, second=0, microsecond=0)

        return candidate.astimezone(timezone.utc)

    async def get_posts_for_digest(self, hours: int = 24, limit: int = 12) -> list[dict[str, Any]]:
        """Возвращает лучшие посты за последние 24 часа для генерации Дайджеста дня."""
        since_utc = datetime.now(timezone.utc) - timedelta(hours=hours)
        if self._use_pg:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id, source_type, source_title, external_url, topic_summary,
                           rewritten_text, ai_score, ai_category, status, created_at
                    FROM public.ap_posts
                    WHERE status IN ('pending', 'scheduled', 'published')
                      AND created_at >= $1
                      AND rewritten_text <> ''
                    ORDER BY ai_score DESC, id DESC
                    LIMIT $2
                    """,
                    since_utc,
                    int(limit),
                )
                return [dict(r) for r in rows]

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT id, source_type, source_title, external_url, topic_summary,
                       rewritten_text, ai_score, ai_category, status, created_at
                FROM posts
                WHERE status IN ('pending', 'scheduled', 'published')
                  AND created_at >= ?
                  AND rewritten_text != ''
                ORDER BY ai_score DESC, id DESC
                LIMIT ?
                """,
                (since_utc.isoformat(), int(limit)),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    # ==================================================================
    # Настройки (ap_settings / settings)
    # ==================================================================

    async def get_setting(self, key: str, default: str = "") -> str:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval(
                    "SELECT value FROM public.ap_settings WHERE key = $1", key
                )
                return str(val) if val is not None else default

        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ) as cursor:
                row = await cursor.fetchone()
                return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        if self._use_pg:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO public.ap_settings (key, value) VALUES ($1, $2)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """,
                    key,
                    str(value),
                )
            return

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            await db.commit()
