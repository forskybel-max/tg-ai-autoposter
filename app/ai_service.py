import asyncio
import json
import logging
import re
import time
import urllib.request
from dataclasses import dataclass
import aiohttp

from app.config import Config, FREEBIE_BADGE
from app.database import Database

logger = logging.getLogger(__name__)


@dataclass
class AIResult:
    is_rejected: bool
    reject_reason: str
    rewritten_text: str
    is_freebie: bool = False
    topic_summary: str = ""
    ai_score: int = 0
    ai_category: str = ""
    embedding: list[float] | None = None


class AIService:
    """Универсальный сервис работы с ИИ (Gemini, OpenAI, OpenRouter, DeepSeek, Groq)."""

    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db
        self._discovered_gemini_fallbacks: list[str] | None = None
        self._model_cooldowns: dict[str, float] = {}

    @staticmethod
    def _tokenize_special_tags(
        text: str,
    ) -> tuple[str, dict[str, str], dict[str, str]]:
        """
        Заменяет длинные HTML-теги с кавычками (<tg-emoji emoji-id="..."> и <a href="...">)
        на безопасные безкавычные токены [E1], [E2] и [L1]текст[/L1] ДО отправки в ИИ.
        Это полностью исключает обрыв JSON-строки на неэкранированной кавычке внутри
        structured outputs (баг вида '<tg-emoji emoji-id=') и сохраняет 100% точных ID и URL!
        """
        emoji_tokens: dict[str, str] = {}
        emoji_rev: dict[str, str] = {}
        link_tokens: dict[str, str] = {}
        link_rev: dict[str, str] = {}

        def _repl_emoji(m: re.Match) -> str:
            eid = m.group(1)
            raw_inner = re.sub(r"</?[a-zA-Z0-9_-]+[^>]*>", "", m.group(2)).strip()
            inner = raw_inner or "✨"
            norm_tag = f'<tg-emoji emoji-id="{eid}">{inner}</tg-emoji>'
            if norm_tag not in emoji_rev:
                tok = f"[E{len(emoji_tokens) + 1}]"
                emoji_tokens[tok] = norm_tag
                emoji_rev[norm_tag] = tok
            return emoji_rev[norm_tag]

        out = re.sub(
            r'<tg-emoji\s+(?:emoji-id|document-id)=["\']?(\d+)["\']?[^>]*>(.*?)</tg-emoji>',
            _repl_emoji,
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        def _repl_link(m: re.Match) -> str:
            url = m.group(1).strip()
            inner = m.group(2)
            # Ссылки на чужие Telegram-каналы не токенизируем — удаляем на этапе очистки
            if re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/", url, flags=re.IGNORECASE):
                return ""
            if url not in link_rev:
                tok = f"L{len(link_tokens) + 1}"
                link_tokens[tok] = url
                link_rev[url] = tok
            tok = link_rev[url]
            return f"[{tok}]{inner}[/{tok}]"

        out = re.sub(
            r'<a\s+href=["\']((?:https?://|tg://user\?id=)[^"\']+)["\'][^>]*>(.*?)</a>',
            _repl_link,
            out,
            flags=re.IGNORECASE | re.DOTALL,
        )
        return out, emoji_tokens, link_tokens

    @staticmethod
    def _detokenize_special_tags(
        text: str,
        emoji_tokens: dict[str, str],
        link_tokens: dict[str, str],
    ) -> str:
        """Восстанавливает [E1] -> <tg-emoji ...> и [L1]текст[/L1] -> <a href="...">текст</a>."""
        if not text:
            return ""
        out = text

        # 1. Разворачиваем ссылки [L1]текст[/L1]
        for tok, url in link_tokens.items():
            safe_url = url.replace('"', "%22")
            out = re.sub(
                rf"\[{re.escape(tok)}\](.*?)\[/{re.escape(tok)}\]",
                lambda m, u=safe_url: f'<a href="{u}">{m.group(1)}</a>',
                out,
                flags=re.DOTALL,
            )
            # Если ИИ случайно оставил одиночный [L1] без закрытия
            out = out.replace(f"[{tok}]", "").replace(f"[/{tok}]", "")

        # 2. Разворачиваем анимированные эмодзи [E1], [EB], [EH1], [EP1]
        for tok, full_tag in emoji_tokens.items():
            out = out.replace(tok, full_tag)

        # Чистим любые случайные неопознанные служебные токены вида [E99] / [L99]
        out = re.sub(r"\[/?(?:E\d+|EB|EH\d+|EP\d+|L\d+)\]", "", out)
        return out

    async def process_post(
        self,
        original_text: str,
        has_media: bool = False,
        extra_instruction: str = "",
        source_title: str = "",
        media_hashes: list[str] | None = None,
        force: bool = False,
    ) -> AIResult:
        """
        Проверяет пост на рекламу/дубли, очищает от чужих ссылок/подписей/футеров
        и бережно переписывает с полным сохранением структуры, списков и <tg-emoji>.
        При force=True (ручной парсинг / принудительная перегенерация) пропускает отсев
        рекламы и дублей, гарантированно переписывая и очищая пост через ИИ.
        """
        style_prompt = await self.db.get_setting("style_prompt")
        signature = await self.db.get_setting("channel_signature")
        filter_ads = (await self.db.get_setting("filter_ads", "1")) == "1" and not force
        custom_palette = (await self.db.get_setting("custom_emoji_palette", "")).strip()
        emoji_list_bullet = (await self.db.get_setting("emoji_list_bullet", "")).strip()
        emoji_headline = (await self.db.get_setting("emoji_headline", "")).strip()
        all_sources = await self.db.get_sources(only_enabled=False)
        donor_titles = [str(s.get("title") or "").strip() for s in all_sources if s.get("title")]

        if not original_text or not original_text.strip():
            final_caption = signature.strip() if signature.strip() else ""
            return AIResult(
                is_rejected=False,
                reject_reason="",
                rewritten_text=final_caption,
            )

        # 1. Предварительная очистка исходника от подписей, футеров («иишко | Чат | Бесплатное API»,
        #    «🔥 Виртуальные карты для подписок», «🙂 Не баг, а фича» + их лого-<tg-emoji>)
        #    ДО токенизации и ДО отправки в ИИ!
        precleaned_original = self.strip_donor_watermarks(
            original_text,
            source_title=source_title,
            donor_titles=donor_titles,
        )
        if not precleaned_original.strip():
            return AIResult(
                is_rejected=True,
                reject_reason="Пост состоял только из рекламного футера/подписи чужого канала",
                rewritten_text="",
            )

        # 1.5 Жёсткий программный фильтр очевидного оффтопа (раздачи игр Steam/Epic Games/PS/Xbox и т.п.),
        #     чтобы даже слабая резервная модель (flash-lite) никогда не пропустила раздачу игры как "#халява"!
        if filter_ads and not extra_instruction:
            is_off, off_reason = self.is_programmatic_offtopic(precleaned_original)
            if is_off:
                return AIResult(
                    is_rejected=True,
                    reject_reason=off_reason,
                    rewritten_text="",
                    ai_score=2,
                    ai_category="offtopic",
                )

        # 2. Быстрая программная проверка на дубликаты по последним 150 постам
        #    (dHash картинок + совпадение внешних URL + стемминг слов + 4-граммы)
        if filter_ads and not extra_instruction:
            recent_rows = await self.db.get_recent_posts_for_dedup(limit=150)
            is_dup, dup_reason = self.is_programmatic_duplicate(
                precleaned_original,
                recent_rows,
                candidate_hashes=media_hashes,
            )
            if is_dup:
                return AIResult(
                    is_rejected=True,
                    reject_reason=dup_reason,
                    rewritten_text="",
                )

        # 2.5 Семантический векторный антидубль (pgvector 768-dim, ловит переводы EN/ZH/RU за 14 дней!)
        post_embedding: list[float] | None = None
        if not extra_instruction:
            plain_for_emb = self.strip_html_tags(precleaned_original)[:1800]
            if len(plain_for_emb) >= 35:
                post_embedding = await self.get_embedding(plain_for_emb)
                if filter_ads and post_embedding:
                    is_vdup, vdup_reason, _ = await self.db.find_vector_duplicate(
                        post_embedding, threshold=0.86, days=14
                    )
                    if is_vdup:
                        return AIResult(
                            is_rejected=True,
                            reject_reason=vdup_reason,
                            rewritten_text="",
                            embedding=post_embedding,
                        )

        min_ai_score = int(await self.db.get_setting("min_ai_score", "6") or "6")

        # 3. Компактный реестр 60 последних тем для смысловой проверки кросс-канальных дублей
        recent_context = ""
        if filter_ads and not extra_instruction:
            recent_snippets = await self.db.get_recent_post_snippets(limit=60)
            if recent_snippets:
                formatted = "\n".join(f"{idx + 1}. {s}" for idx, s in enumerate(recent_snippets))
                recent_context = (
                    "\nРеестр последних 60 тем (ЕСЛИ новый пост рассказывает о том же самом событии, "
                    "исследовании, релизе модели, сервисе или раздаче, даже на другом языке или другими словами — "
                    'ОБЯЗАТЕЛЬНО отклони его: "is_rejected": true, "reject_reason": "Дубликат темы #N"):\n'
                    f"{formatted}\n"
                )

        # 4. Безопасная токенизация <tg-emoji> и <a href> (0 кавычек внутри HTML-атрибутов в JSON!)
        tokenized_original, emoji_tokens, link_tokens = self._tokenize_special_tags(
            precleaned_original
        )

        # Добавляем фирменные анимированные эмодзи пользователя в таблицу токенов
        extra_emoji_hints: list[str] = []
        if emoji_tokens:
            legend = ", ".join(
                f"{tok} = {self.strip_html_tags(tag) or '✨'}"
                for tok, tag in emoji_tokens.items()
            )
            extra_emoji_hints.append(
                f"Токены анимированных эмодзи из исходника ({legend}): "
                "сохраняй их ТОЧНО в виде [E1], [E2] на тех же местах (в заголовке и в начале КАЖДОГО пункта списка с новой строки!)."
            )
        if emoji_list_bullet:
            b_tags = self.extract_custom_emoji_tags(emoji_list_bullet)
            if b_tags:
                emoji_tokens["[EB]"] = b_tags[0]
                extra_emoji_hints.append(
                    f"Фирменный маркер списка: [EB] ({self.strip_html_tags(b_tags[0])}) — ставь [EB] в начале каждого пункта списка с новой строки!"
                )
        if emoji_headline:
            h_tags = self.extract_custom_emoji_tags(emoji_headline)
            h_toks = []
            for idx, ht in enumerate(h_tags[:3], start=1):
                tok = f"[EH{idx}]"
                emoji_tokens[tok] = ht
                h_toks.append(f"{tok} ({self.strip_html_tags(ht)})")
            if h_toks:
                extra_emoji_hints.append(
                    f"Фирменные эмодзи для заголовка: {', '.join(h_toks)}."
                )
        if custom_palette:
            p_tags = self.extract_custom_emoji_tags(custom_palette)
            p_toks = []
            for idx, pt in enumerate(p_tags[:8], start=1):
                tok = f"[EP{idx}]"
                emoji_tokens[tok] = pt
                p_toks.append(f"{tok} ({self.strip_html_tags(pt)})")
            if p_toks:
                extra_emoji_hints.append(
                    f"Дополнительные фирменные эмодзи: {', '.join(p_toks)}."
                )

        if link_tokens:
            link_legend = "\n".join(f"  {tok} -> {url}" for tok, url in link_tokens.items())
            extra_emoji_hints.append(
                "Ссылки в исходнике (НИКОГДА не пиши сырой HTML <a href=...>, используй ТОЛЬКО токены [L1]текст[/L1]!):\n"
                f"{link_legend}\n"
                "Сохраняй ТОЛЬКО полезные ссылки на ИИ-сервисы/GitHub/блоги/статьи. "
                "Полностью УДАЛЯЙ рекламные ссылки на магазины, виртуальные карты, VPN, обменники, боты и рефералки!"
            )

        emoji_context = ("\n" + "\n".join(extra_emoji_hints) + "\n") if extra_emoji_hints else ""

        ad_rule = (
            "СТРОГИЙ ШЕФ-ФИЛЬТР ТЕМАТИКИ, ВАЖНОСТИ, РЕКЛАМЫ И ДУБЛИКАТОВ:\n"
            "Пропускай (is_rejected: false, ai_score >= 8) ТОЛЬКО ДЕЙСТВИТЕЛЬНО ВАЖНЫЙ КОНТЕНТ из 3 приоритетных направлений:\n"
            "1) КРУПНЫЕ РЕЛИЗЫ ИИ-ГИГАНТОВ И ТОП-ЛАБОРАТОРИЙ: выход новых моделей, продуктов, фич или крупных обновлений "
            "(OpenAI, Anthropic/Claude, Google/Gemini, DeepSeek, Qwen, Meta/Llama, xAI/Grok, Mistral, Midjourney, Runway, Sora/Veo, ElevenLabs, Perplexity и др.);\n"
            "2) ВАЖНОЕ В ВАЙБКОДИНГЕ (Vibe Coding): мощные релизы, инструменты, MCP, агенты, гайды и популярные GitHub-проекты "
            "для разработки с ИИ (Cursor, Claude Code, Codex, Windsurf, Copilot, Aider, автоматизация);\n"
            "3) РЕАЛЬНАЯ ИИ-ХАЛЯВА: бесплатный доступ к сильным нейросетям/API/кредитам/подпискам, промокоды, гранты, "
            "крутые бесплатные аналоги платных ИИ-сервисов — ставь \"is_freebie\": true.\n\n"
            "СТРОГО ОТКЛОНЯЙ ПОСТ (ставь \"is_rejected\": true, ai_score <= 5 и укажи причину в \"reject_reason\"), если это:\n"
            "- МЕЛОЧЬ И ВОДА НЕ ПЕРВОЙ ВАЖНОСТИ: проходные новости, мелкие патч-апдейты, личные размышления, пустые подборки «5 промптов»;\n"
            "- БИЗНЕС-СПЛЕТНИ, ФИНАНСЫ И ДРАМА: прогнозы Уолл-стрит, раунды инвестиций, оценки капитализации, суды, иски, "
            "увольнения, жалобы бывших сотрудников, интервью инвесторов, споры о лицензиях и политике безопасности (safety/policy);\n"
            "- PR-КЕЙСЫ И АКАДЕМИЧЕСКАЯ УЗКОСТЬ: корпоративные истории «Компания X внедрила OpenAI», отчёты о сотрудничестве с художниками, "
            "узконаучные медицинские/академические статьи без продукта для обычных пользователей;\n"
            "- ОФФТОП И МЕМЫ (СТРОГО ОТКЛОНЯЙ!): ЛЮБЫЕ раздачи компьютерных/мобильных игр (Epic Games Store, Steam, GOG, PlayStation, Xbox, Nintendo, инди-игры, DLC, скидки на игры — ЭТО НЕ ИИ-ХАЛЯВА!), "
            "еда, кино, сериалы, гаджеты без ИИ, политика, криминал, шутки без пользы;\n"
            "- РЕКЛАМА: банки, магазины, виртуальные карты, VPN, курсы, розыгрыши, чужие каналы/боты;\n"
            "- ДУБЛИКАТ: если пост про то же событие/релиз/раздачу, что и любой пункт в реестре последних 60 тем выше!"
            if filter_ads
            else 'Всегда возвращай "is_rejected": false (фильтр рекламы отключен).'
        )

        plain_orig_len = len(self.strip_html_tags(precleaned_original))
        if has_media:
            length_rule = (
                "ВАЖНО ПО ДЛИНЕ (к посту прикреплено медиа): уложи итоговый текст максимум в 900 видимых символов "
                "(чтобы картинка/альбом и текст гарантированно вышли ОДНИМ цельным постом, а не двумя!), "
                "сохранив все ключевые цифры, факты и переносы строк."
            )
        else:
            length_rule = (
                "Если исходный пост большой и подробный — сохрани все важные пункты, списки, детали и абзацы "
                "полностью без урезаний (до 3600 символов)."
            )

        extra_block = (
            f"\nДополнительное пожелание редактора к этому варианту: {extra_instruction}\n"
            if extra_instruction
            else ""
        )

        tech_rules = (
            "Обязательные правила вёрстки, языка, структуры и чистоты:\n"
            "0. БЕЗУПРЕЧНЫЙ ЖИВОЙ РУССКИЙ ЯЗЫК: пиши грамотно и естественно, как живой редактор русскоязычного техно-канала. "
            "НИКОГДА не допускай машинного перевода и кривых инфинитивов в заголовке (вместо «Компания запустить модель» пиши «Компания запустила модель» / «Компания выпустила...»). "
            "Проверяй падежи, род, число и естественность каждого предложения.\n"
            "1. СТРОГО СОХРАНЯЙ АБЗАЦЫ И ПЕРЕНОСЫ СТРОК (\\n и \\n\\n): НИКОГДА не склеивай текст или пункты списка в одну сплошную строку! "
            "Каждый пункт списка ОБЯЗАТЕЛЬНО начинается с новой строки (\\n). Разделяй смысловые абзацы пустой строкой (\\n\\n).\n"
            "2. СОХРАНЯЙ СТРУКТУРУ СПИСКОВ 1-В-1: если в оригинале обычный список пунктов — оставь чистые пункты с новой строки, "
            "НЕ придумывай искусственные жирные ярлыки вроде «• <b>Последствия:</b>».\n"
            "3. ЦИТАТЫ (<blockquote>) — ТОЛЬКО ПО ОРИГИНАЛУ: оборачивай в <blockquote> или <blockquote expandable> "
            "ТОЛЬКО те блоки, которые были цитатой в исходнике. НЕ оборачивай обычный последний абзац в <blockquote>!\n"
            "4. ЧИСТОТА ОТ РЕКЛАМЫ И ФУТЕРОВ ДОНОРОВ: ПОЛНОСТЬЮ УДАЛЯЙ любые подписи чужих каналов, строки с разделителем «|» "
            "(«иишко | Чат | Бесплатное API», «Не баг, а фича»), рекламу виртуальных карт/VPN/магазинов («ЛАЧУГА» и др.) "
            "и общение автора с аудиторией («50 реакций и я делаю...», «Пишите в комментах»).\n"
            "5. БЕЗОПАСНЫЕ ТОКЕНЫ: НЕ пиши сырые HTML-теги <tg-emoji> или <a href=\"...\"> — используй ТОЛЬКО переданные токены "
            "[E1], [E2], [EB], [EH1] и [L1]текст[/L1]! Из HTML-тегов используй только <b>, <i>, <u>, <s>, <code>, <pre>, "
            "<blockquote>, <blockquote expandable>, <tg-spoiler> (без Markdown ** или >).\n"
            "6. РУБРИКА ХАЛЯВА: ставь \"is_freebie\": true ТОЛЬКО если речь про халяву по ИИ или вайбкодингу "
            "(бесплатные API-кредиты, раздача подписок на нейросети, промокоды на ИИ-сервисы, бесплатный доступ к платным LLM). "
            "Игры из Epic Games / Steam — это НЕ халява канала, их нужно ОТКЛОНЯТЬ (is_rejected: true)! Сам хэштег #халява не пиши.\n"
            "7. ПОЛЕ topic_summary: обязательно напиши в 1 короткое предложение на русском (8–15 слов) суть новости "
            "(кто/что выпустил/сделал и главная цифра/факт) — это используется для точной защиты от дубликатов.\n"
            "8. ОЦЕНКА ВАЖНОСТИ (ai_score от 1 до 10 и ai_category):\n"
            "- 9–10 = крупный релиз/продукт ИИ-гиганта (OpenAI, Anthropic, Google, DeepSeek, Qwen, Meta, xAI, Cursor, Antigravity и др.), громкий прорыв в вайбкодинге или жирная ИИ-халява (бесплатные API-кредиты/подписки/безлимитный доступ к топ-моделям);\n"
            "- 7–8 = важный апдейт/фича у ИИ-гиганта или сервиса (например, MCP-серверы, новые агенты, бесплатные тарифы, сильные AI-инструменты и практические гайды по вайбкодингу, полезные ИИ-раздачи);\n"
            "- 5–6 = второстепенная/проходная новость;\n"
            "- 1–4 = бизнес-сплетни, прогнозы Уолл-стрит, суды/штрафы/драмы, PR-кейсы компаний, узкие медицинские статьи, видеоигры, еда, мемы без пользы, реклама. "
            "Категория: ai_news | vibe_coding | freebie | tool | research | offtopic | ad."
        )

        system_prompt = (
            f"{style_prompt}\n\n"
            f"{tech_rules}\n"
            f"{emoji_context}\n"
            f"{length_rule}\n"
            f"{ad_rule}\n"
            f"{recent_context}"
            f"{extra_block}\n"
            "Ответь СТРОГО валидным JSON-объектом без обёрток ```json:\n"
            "{\n"
            '  "is_rejected": false,\n'
            '  "reject_reason": "",\n'
            '  "is_freebie": false,\n'
            '  "ai_score": 8,\n'
            '  "ai_category": "ai_news",\n'
            '  "topic_summary": "Краткая суть новости в 1 предложение на русском",\n'
            '  "rewritten_text": "<b>Заголовок</b>\\n\\nАбзац 1.\\n\\nСписок:\\n[E2] Пункт 1\\n[E2] Пункт 2"\n'
            "}"
        )

        user_payload = f"Исходный текст поста (источник: {source_title or 'канал'}):\n\n{tokenized_original}"
        raw_response = await self._call_llm(
            system_prompt=system_prompt,
            user_text=user_payload,
        )

        parsed = self._parse_json_response(raw_response, fallback_text=tokenized_original)
        parsed.embedding = post_embedding
        if parsed.is_rejected:
            return parsed
        if (
            filter_ads
            and not extra_instruction
            and parsed.ai_score > 0
            and parsed.ai_score < min_ai_score
        ):
            # Реальную ИИ-халяву и вайбкодинг-инструменты с оценкой 7 не режем, если порог стоит 8
            is_priority_cat = parsed.is_freebie or parsed.ai_category in ("freebie", "vibe_coding")
            if not (is_priority_cat and parsed.ai_score >= max(6, min_ai_score - 1)):
                return AIResult(
                    is_rejected=True,
                    reject_reason=f"Низкий рейтинг ИИ (⭐{parsed.ai_score}/10 < порога {min_ai_score})",
                    rewritten_text="",
                    topic_summary=parsed.topic_summary,
                    ai_score=parsed.ai_score,
                    ai_category=parsed.ai_category,
                    embedding=post_embedding,
                )

        # Страховка от оборванного ответа слабой модели (например, <25% длины оригинала или битый обрывок тега)
        cand_vis_len = self.visible_length(parsed.rewritten_text)
        if (
            (plain_orig_len >= 120 and cand_vis_len < max(35, int(plain_orig_len * 0.22)))
            or re.search(r"<tg-emoji\b[^>]*$", parsed.rewritten_text, flags=re.IGNORECASE)
        ):
            logger.warning(
                "Обнаружен подозрительно оборванный ответ ИИ (len=%d при оригинале %d), выполняем повторный запрос...",
                cand_vis_len,
                plain_orig_len,
            )
            try:
                raw_retry = await self._call_llm(
                    system_prompt=system_prompt,
                    user_text=user_payload,
                    skip_primary=True,
                )
                parsed_retry = self._parse_json_response(raw_retry, fallback_text=tokenized_original)
                if parsed_retry.is_rejected:
                    return parsed_retry
                if self.visible_length(parsed_retry.rewritten_text) > cand_vis_len:
                    parsed = parsed_retry
            except Exception as retry_exc:
                logger.warning("Повторный запрос при оборванном ответе не удался: %s", retry_exc)

        # Разворачиваем безопасные токены [E1], [L1]...[/L1] обратно в чистый Telegram HTML
        detokenized = self._detokenize_special_tags(
            parsed.rewritten_text, emoji_tokens, link_tokens
        )

        cleaned_text = self.strip_donor_watermarks(
            detokenized, source_title=source_title, donor_titles=donor_titles
        )
        cleaned_text = self._sanitize_html_and_links(cleaned_text)
        cleaned_text = self.strip_donor_watermarks(
            cleaned_text, source_title=source_title, donor_titles=donor_titles
        )
        cleaned_text = self._restore_dropped_custom_emojis(
            cleaned_text,
            precleaned_original,
            palette=custom_palette,
            emoji_list_bullet=emoji_list_bullet,
            emoji_headline=emoji_headline,
        )
        # Программное восстановление переносов строк в списках и абзацев (против слипшихся простыней!)
        cleaned_text = self._normalize_post_layout(cleaned_text, precleaned_original)

        if parsed.is_freebie or self.has_freebie_tag(cleaned_text):
            cleaned_text = self.set_freebie_tag(cleaned_text, enabled=True)

        if signature and signature.strip():
            cleaned_text = f"{cleaned_text}\n\n{signature.strip()}".strip()

        topic_summary = parsed.topic_summary.strip()
        if not topic_summary:
            first_plain = self.strip_html_tags(cleaned_text).splitlines()[0] if cleaned_text else ""
            topic_summary = first_plain[:180]

        return AIResult(
            is_rejected=False,
            reject_reason="",
            rewritten_text=cleaned_text,
            is_freebie=parsed.is_freebie or self.has_freebie_tag(cleaned_text),
            topic_summary=topic_summary,
            ai_score=parsed.ai_score or 7,
            ai_category=parsed.ai_category or "ai_news",
            embedding=post_embedding,
        )

    # ------------------------------------------------------------------
    # Векторные эмбеддинги (768-dim) для pgvector кросс-языкового антидубля
    # ------------------------------------------------------------------

    async def get_embedding(self, text: str) -> list[float] | None:
        """
        Получает 768-мерный семантический вектор текста через бесплатный Google AI Embedding API
        (gemini-embedding-001 с outputDimensionality=768 -> фоллбэк text-embedding-004).
        """
        clean = (text or "").strip()
        if len(clean) < 15:
            return None
        if self.config.ai_provider != "gemini" or "googleapis.com" not in self.config.ai_base_url:
            return None

        proxy = self._resolve_proxy()
        snippet = clean[:2000]
        timeout = aiohttp.ClientTimeout(total=10.0, connect=5.0)
        models_to_try = ("gemini-embedding-001", "gemini-embedding-2-preview")

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for emb_model in models_to_try:
                    url = (
                        f"https://generativelanguage.googleapis.com/v1beta/models/"
                        f"{emb_model}:embedContent?key={self.config.ai_api_key}"
                    )
                    payload: dict = {
                        "model": f"models/{emb_model}",
                        "content": {"parts": [{"text": snippet}]},
                    }
                    if emb_model == "gemini-embedding-001":
                        payload["outputDimensionality"] = 768
                    try:
                        async with session.post(url, json=payload, proxy=proxy) as resp:
                            if resp.status != 200:
                                continue
                            data = await resp.json()
                            vals = (data.get("embedding") or {}).get("values")
                            if isinstance(vals, list) and len(vals) == 768:
                                return [float(x) for x in vals]
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("Не удалось получить векторный эмбеддинг: %s", exc)
        return None

    # ------------------------------------------------------------------
    # 2-этапный пайплайн и Глубокая Суммаризация для внешних веб-источников
    # ------------------------------------------------------------------

    async def evaluate_web_item(
        self,
        title: str,
        excerpt: str,
        source_label: str,
        min_score: int = 6,
    ) -> tuple[bool, int, str, str]:
        """
        Этап 1 (быстрый скоринг): оценивает важность внешней новости (1–10),
        категорию и отсеивает воду/оффтоп/рекламу до глубокой суммаризации.
        Возвращает (passed, score, category, reject_reason).
        """
        sys_prompt = (
            "Ты — ОЧЕНЬ СТРОГИЙ шеф-редактор топового Telegram-канала про ИИ. Твоя задача — отсеивать 85% инфошума "
            "и пропускать ТОЛЬКО по-настоящему важные события!\n\n"
            "Шкала оценки ai_score (1–10) — оценивай МАКСИМАЛЬНО ЖЁСТКО, НЕ завышай баллы:\n"
            "- 9–10: КРУПНЫЙ РЕЛИЗ/ЗАПУСК от ИИ-гиганта или топ-лаборатории (OpenAI, Anthropic/Claude, Google/Gemini, DeepSeek, Qwen, Meta, xAI/Grok, Mistral, Cursor, Windsurf, Midjourney, Runway, Sora/Veo, Thinking Machines), "
            "либо реально жирная ИИ-халява (бесплатные API-кредиты/подписки/доступ к топ-модели), либо громкий вирусный прорыв в вайбкодинге;\n"
            "- 8: сильный практический ИИ-инструмент или крупный open-source релиз для вайбкодинга/агентов, который можно прямо сейчас пойти и использовать;\n"
            "- 6–7: средняя/второстепенная новость (недостаточно важная для главного канала);\n"
            "- 1–5 (ОБЯЗАТЕЛЬНО ОТКЛОНЯЙ is_rejected: true):\n"
            "  * бизнес-сплетни, инвестиции, доходы, прогнозы Уолл-стрит, капитализация;\n"
            "  * корпоративные драмы, увольнения, обвинения бывших сотрудников, суды, лицензии, интервью инвесторов и мнения/эссе;\n"
            "  * PR-кейсы внедрения («Компания X внедрила модели OpenAI и ускорила...», «Google подвёл итоги с художниками»);\n"
            "  * отчёты о безопасности/этике (safety/policy/governance) и узконаучные/медицинские статьи без готового продукта для пользователей;\n"
            "  * мелкие библиотеки, багфиксы, плагины CLI, SQLite/Datasette/WebAssembly, браузерные расширения против ИИ, оффтоп.\n"
            "Ответь СТРОГО валидным JSON:\n"
            '{"is_rejected": false, "reject_reason": "", "is_freebie": false, '
            '"ai_score": 8, "ai_category": "ai_news", "topic_summary": "Суть новости на русском (8-15 слов)", "rewritten_text": ""}'
        )
        user_msg = f"Источник: {source_label}\nЗаголовок: {title}\n\nФрагмент:\n{excerpt[:1500]}"
        try:
            raw = await self._call_llm(sys_prompt, user_msg)
            parsed = self._parse_json_response(raw, fallback_text="")
            score = parsed.ai_score if parsed.ai_score > 0 else (3 if parsed.is_rejected else 7)
            if parsed.is_rejected or score < min_score:
                reason = parsed.reject_reason or f"Скоринг ИИ ⭐{score}/10 < порога {min_score}"
                return False, score, parsed.ai_category or "offtopic", reason
            return True, score, parsed.ai_category or "ai_news", ""
        except Exception as exc:
            logger.warning("Ошибка этапа 1 скоринга (пропускаем к этапу 2): %s", exc)
            return True, 7, "ai_news", ""

    async def summarize_web_item(
        self,
        title: str,
        raw_text: str,
        source_url: str,
        source_label: str,
        has_media: bool = False,
        media_hashes: list[str] | None = None,
        extra_instruction: str = "",
        force: bool = False,
    ) -> AIResult:
        """
        Этап 2: Глубокий суммаризатор веб-статей, GitHub-репозиториев, Reddit/HN тредов,
        научных статей и YouTube-роликов в журнальный пост для Telegram на русском языке.
        """
        signature = await self.db.get_setting("channel_signature")
        filter_ads = (await self.db.get_setting("filter_ads", "1")) == "1"
        min_ai_score = int(await self.db.get_setting("min_ai_score", "6") or "6")
        emoji_list_bullet = (await self.db.get_setting("emoji_list_bullet", "")).strip()
        emoji_headline = (await self.db.get_setting("emoji_headline", "")).strip()
        custom_palette = (await self.db.get_setting("custom_emoji_palette", "")).strip()

        combined_plain = f"{title}\n\n{raw_text}".strip()

        # 1. Программный и векторный антидубль (если не force)
        post_embedding: list[float] | None = None
        if not force and not extra_instruction:
            recent_rows = await self.db.get_recent_posts_for_dedup(limit=150)
            is_dup, dup_reason = self.is_programmatic_duplicate(
                f"{combined_plain}\n{source_url}",
                recent_rows,
                candidate_hashes=media_hashes,
            )
            if is_dup:
                return AIResult(is_rejected=True, reject_reason=dup_reason, rewritten_text="")

        post_embedding = await self.get_embedding(combined_plain[:1800])
        if filter_ads and not force and not extra_instruction and post_embedding:
            is_vdup, vdup_reason, _ = await self.db.find_vector_duplicate(
                post_embedding, threshold=0.86, days=14
            )
            if is_vdup:
                return AIResult(
                    is_rejected=True,
                    reject_reason=vdup_reason,
                    rewritten_text="",
                    embedding=post_embedding,
                )

        # 2. Этап 1 (быстрый скоринг) для автоматических веб-источников (экономит токены и отсеивает мусор)
        stage1_score = 0
        if filter_ads and not force and not extra_instruction:
            passed, stage1_score, stage1_cat, stage1_reason = await self.evaluate_web_item(
                title=title,
                excerpt=raw_text[:1500],
                source_label=source_label,
                min_score=min_ai_score,
            )
            if not passed:
                return AIResult(
                    is_rejected=True,
                    reject_reason=stage1_reason,
                    rewritten_text="",
                    ai_score=stage1_score,
                    ai_category=stage1_cat,
                    embedding=post_embedding,
                )

        # 3. Подготовка безопасных токенов для ссылки на первоисточник и фирменных эмодзи
        emoji_tokens: dict[str, str] = {}
        link_tokens: dict[str, str] = {}
        if source_url and source_url.startswith("http"):
            link_tokens["L1"] = source_url.strip()

        extra_hints: list[str] = []
        if emoji_list_bullet:
            b_tags = self.extract_custom_emoji_tags(emoji_list_bullet)
            if b_tags:
                emoji_tokens["[EB]"] = b_tags[0]
                extra_hints.append(f"Маркер списков: ставь [EB] в начале каждого пункта списка с новой строки!")
        if emoji_headline:
            h_tags = self.extract_custom_emoji_tags(emoji_headline)
            if h_tags:
                emoji_tokens["[EH1]"] = h_tags[0]
                extra_hints.append("Эмодзи заголовка: начни первую строку с [EH1]!")

        recent_snippets = await self.db.get_recent_post_snippets(limit=50)
        recent_ctx = ""
        if recent_snippets and not force:
            formatted = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(recent_snippets))
            recent_ctx = (
                "\nРеестр последних 50 тем (если новость дублирует любую из них — ставь is_rejected: true):\n"
                f"{formatted}\n"
            )

        length_rule = (
            "СТРОГО ПО ДЛИНЕ (есть обложка/картинка): уложи итоговый пост в 650–880 видимых символов "
            "(чтобы обложка и текст вышли ОДНИМ цельным постом!)."
            if has_media
            else "Оптимальная длина: 700–1300 видимых символов — плотная журнальная выжимка без воды."
        )
        link_rule = (
            f"ОБЯЗАТЕЛЬНО вставь ссылку на первоисточник в конце поста в формате [L1]короткий анкор[/L1] "
            f"(например: [L1]GitHub[/L1], [L1]Подробнее в блоге[/L1], [L1]Читать статью[/L1]). "
            f"НЕ пиши сырой HTML <a href=...>, используй ТОЛЬКО [L1]...[/L1]!"
            if "L1" in link_tokens
            else ""
        )
        bullet_symbol = "[EB]" if "[EB]" in emoji_tokens else "•"
        head_prefix = "[EH1] " if "[EH1]" in emoji_tokens else "⚡️ "

        system_prompt = (
            "Ты — шеф-редактор топового русскоязычного Telegram-канала про ИИ, нейросети, вайбкодинг и IT-халяву.\n"
            "Твоя задача: сделать ГЛУБОКУЮ, ЧЁТКУЮ И ПОЛЕЗНУЮ СУММАРИЗАЦИЮ материала на безупречном, живом русском языке.\n\n"
            "КРИТИЧЕСКОЕ ПРАВИЛО РУССКОГО ЯЗЫКА:\n"
            "- Пиши как живой носитель языка и опытный редактор техно-медиа, а НЕ как машинный переводчик!\n"
            "- НИКОГДА не переводи английские заголовки дословно с инфинитивами («to launch» ≠ «запустить»! Ошибка вида «Thinking Machines запустить модель» строго запрещена — пиши естественно: «Thinking Machines запустила модель...» или «Thinking Machines открыла доступ к...»).\n"
            "- Согласуй все падежи, род, число и время глаголов. Избегай канцелярита и корявых калек с английского.\n\n"
            "Идеальная структура поста (строго соблюдай абзацы и переносы строк \\n\\n):\n"
            f"1. Цепляющий заголовок: {head_prefix}<b>Короткий и конкретный заголовок (без кликбейта)</b>\n"
            "2. Лид (1–2 ёмких предложения): что именно вышло/произошло и почему это важно.\n"
            f"3. Главные факты, цифры и фичи (3–5 пунктов, КАЖДЫЙ с новой строки через «{bullet_symbol} »): без воды, только конкретика, метрики, возможности или цены.\n"
            "4. Практический вывод / как попробовать + ссылка на первоисточник.\n\n"
            "Технические правила:\n"
            "- Используй ТОЛЬКО Telegram HTML: <b>, <i>, <code>, <blockquote> (без Markdown ** и без сырых <a href> / <tg-emoji>).\n"
            "- РУБРИКА #халява (is_freebie): ставь \"is_freebie\": true ТОЛЬКО если речь про реальную халяву для пользователей "
            "(бесплатные API-кредиты, раздача подписок, промокоды, гранты, бесплатный доступ к платной топовой нейросети). "
            "НЕ ставь is_freebie: true просто за то, что это обычный open-source код, библиотека или плагин! Сам хэштег #халява не пиши.\n"
            "- Переводи все термины грамотно (не переводи устоявшиеся названия моделей/инструментов вроде Claude Code, Cursor, MCP, RAG, LoRA, Open Source).\n"
            f"- {length_rule}\n"
            f"- {link_rule}\n"
            + ("\n".join(extra_hints) + "\n" if extra_hints else "")
            + (f"\nДополнительное пожелание редактора: {extra_instruction}\n" if extra_instruction else "")
            + recent_ctx
            + "\nОтветь СТРОГО валидным JSON-объектом:\n"
            "{\n"
            '  "is_rejected": false,\n'
            '  "reject_reason": "",\n'
            '  "is_freebie": false,\n'
            '  "ai_score": 8,\n'
            '  "ai_category": "ai_news",\n'
            '  "topic_summary": "Краткая суть новости в 1 предложение на русском",\n'
            '  "rewritten_text": "<b>Заголовок</b>\\n\\nСуть новости.\\n\\n• Факт 1\\n• Факт 2\\n\\n[L1]Источник[/L1]"\n'
            "}"
        )

        user_payload = (
            f"Источник: {source_label}\n"
            f"Заголовок: {title}\n"
            f"URL: {source_url}\n\n"
            f"Материал для суммаризации:\n{raw_text[:6000]}"
        )
        raw_response = await self._call_llm(system_prompt=system_prompt, user_text=user_payload)
        parsed = self._parse_json_response(raw_response, fallback_text=title)
        parsed.embedding = post_embedding

        final_score = parsed.ai_score or stage1_score or 7
        if parsed.is_rejected and not force:
            return parsed
        if filter_ads and not force and not extra_instruction and final_score < min_ai_score:
            return AIResult(
                is_rejected=True,
                reject_reason=f"Низкий рейтинг ИИ (⭐{final_score}/10 < порога {min_ai_score})",
                rewritten_text="",
                topic_summary=parsed.topic_summary,
                ai_score=final_score,
                ai_category=parsed.ai_category,
                embedding=post_embedding,
            )

        detokenized = self._detokenize_special_tags(parsed.rewritten_text, emoji_tokens, link_tokens)
        cleaned = self._sanitize_html_and_links(detokenized)
        # Если ссылка на первоисточник потерялась — аккуратно добавляем её в конец
        if source_url and source_url.startswith("http") and source_url not in cleaned and "<a href=" not in cleaned:
            safe_u = source_url.replace('"', "%22")
            cleaned = f'{cleaned}\n\n🔗 <a href="{safe_u}">Первоисточник</a>'.strip()

        cleaned = self._restore_dropped_custom_emojis(
            cleaned,
            "",
            palette=custom_palette,
            emoji_list_bullet=emoji_list_bullet,
            emoji_headline=emoji_headline,
        )
        cleaned = self._normalize_post_layout(cleaned)

        if parsed.is_freebie or self.has_freebie_tag(cleaned):
            cleaned = self.set_freebie_tag(cleaned, enabled=True)

        if signature and signature.strip():
            cleaned = f"{cleaned}\n\n{signature.strip()}".strip()

        topic_summary = parsed.topic_summary.strip() or title[:180]
        return AIResult(
            is_rejected=False,
            reject_reason="",
            rewritten_text=cleaned,
            is_freebie=parsed.is_freebie or self.has_freebie_tag(cleaned),
            topic_summary=topic_summary,
            ai_score=final_score,
            ai_category=parsed.ai_category or "ai_news",
            embedding=post_embedding,
        )

    async def generate_daily_digest(self, posts: list[dict]) -> str:
        """Собирает структурированный «Дайджест дня в мире ИИ» из лучших постов за последние 24 часа."""
        signature = await self.db.get_setting("channel_signature")
        emoji_list_bullet = (await self.db.get_setting("emoji_list_bullet", "")).strip()
        emoji_headline = (await self.db.get_setting("emoji_headline", "")).strip()

        items_text: list[str] = []
        link_tokens: dict[str, str] = {}
        for idx, p in enumerate(posts[:10], start=1):
            topic = (p.get("topic_summary") or "").strip()
            body_plain = self.strip_html_tags(p.get("rewritten_text") or "")[:360]
            ext_url = (p.get("external_url") or "").strip()
            link_hint = ""
            if ext_url.startswith("http"):
                tok = f"L{len(link_tokens) + 1}"
                link_tokens[tok] = ext_url
                link_hint = f" (ссылка: [{tok}]источник[/{tok}])"
            items_text.append(
                f"{idx}. [⭐{p.get('ai_score', 7)}/10 | {p.get('source_title', '')}] {topic or body_plain[:160]}{link_hint}\n"
                f"   Детали: {body_plain}"
            )

        emoji_tokens: dict[str, str] = {}
        bullet_sym = "•"
        head_sym = "📰 "
        b_tags = self.extract_custom_emoji_tags(emoji_list_bullet)
        if b_tags:
            emoji_tokens["[EB]"] = b_tags[0]
            bullet_sym = "[EB]"
        h_tags = self.extract_custom_emoji_tags(emoji_headline)
        if h_tags:
            emoji_tokens["[EH1]"] = h_tags[0]
            head_sym = "[EH1] "

        sys_prompt = (
            "Ты — шеф-редактор Telegram-канала про ИИ, нейросети и вайбкодинг.\n"
            "Собери краткий, динамичный и супер-полезный «Дайджест дня» из 5–7 самых важных новостей ниже.\n"
            "Формат:\n"
            f"{head_sym}<b>Главное в мире ИИ за сегодня</b>\n\n"
            f"{bullet_sym} <b>Короткая суть новости 1</b> — 1–2 предложения с цифрами/пользой.\n"
            f"{bullet_sym} <b>Короткая суть новости 2</b> — ...\n\n"
            "Правила:\n"
            "- Убирай дубли, объединяй похожие темы.\n"
            "- Каждый пункт с новой строки, между пунктами пустая строка.\n"
            "- Если для новости дан токен ссылки [L1]...[/L1], аккуратно встрой его в текст пункта.\n"
            "- Используй ТОЛЬКО Telegram HTML (<b>, <i>, <code>), без Markdown. Общая длина до 2200 символов.\n"
            "Ответь СТРОГО валидным JSON:\n"
            '{"is_rejected": false, "reject_reason": "", "is_freebie": false, "ai_score": 9, '
            '"ai_category": "ai_news", "topic_summary": "Ежедневный дайджест главных новостей ИИ", "rewritten_text": "..."}'
        )
        raw = await self._call_llm(sys_prompt, "Новости за последние 24 часа:\n\n" + "\n\n".join(items_text))
        parsed = self._parse_json_response(raw, fallback_text="")
        detok = self._detokenize_special_tags(parsed.rewritten_text, emoji_tokens, link_tokens)
        cleaned = self._sanitize_html_and_links(detok)
        cleaned = self._normalize_post_layout(cleaned)
        if signature and signature.strip():
            cleaned = f"{cleaned}\n\n{signature.strip()}".strip()
        return cleaned

    def _resolve_proxy(self) -> str | None:
        if self.config.ai_proxy:
            return self.config.ai_proxy
        sys_proxies = urllib.request.getproxies()
        proxy = sys_proxies.get("https") or sys_proxies.get("http")
        if proxy and "://" not in proxy:
            proxy = f"http://{proxy}"
        return proxy

    async def _discover_gemini_models(self, session: aiohttp.ClientSession, proxy: str | None) -> list[str]:
        if self._discovered_gemini_fallbacks is not None:
            return self._discovered_gemini_fallbacks
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={self.config.ai_api_key}"
        try:
            async with session.get(url, proxy=proxy, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                data = await resp.json()
                models_raw = data.get("models") or []
                candidates: list[str] = []
                for m in models_raw:
                    methods = m.get("supportedGenerationMethods") or []
                    name = m.get("name", "").removeprefix("models/")
                    if (
                        "generateContent" in methods
                        and "tts" not in name
                        and "image" not in name
                        and "embedding" not in name
                        and "omni" not in name  # у omni-моделей лимит бесплатного тарифа = 0 (вызывают ложный 429)
                        and "2.5" not in name
                        and "2.0" not in name
                    ):
                        if "hydrogen" in name or "flash" in name or ("gemma" in name and ("27b" in name or "31b" in name)):
                            candidates.append(name)
                logger.info("Доступные бесплатные модели Google AI (Hydrogen/Flash/Gemma): %s", candidates)

                # Приоритет качества русского языка и вёрстки:
                # 1) Полноценные умные модели (gemini-4-hydrogen -> gemini-3.5-flash -> gemini-flash-latest -> gemini-3-flash-preview -> gemma-4-31b-it -> 3.6/3.7/3.8-flash)
                # 2) Облегчённые flash-lite — только как последний резерв, чтобы не портить русский язык!
                def _model_rank(name: str) -> tuple[int, str]:
                    if name == "gemini-4-hydrogen" or "hydrogen" in name:
                        return (0, name)
                    if name == "gemini-3.5-flash":
                        return (1, name)
                    if name == "gemini-flash-latest":
                        return (2, name)
                    if name == "gemini-3-flash-preview":
                        return (3, name)
                    if "gemma-4" in name:
                        return (4, name)
                    if name in ("gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash"):
                        return (5, name)
                    if name == "gemini-3.5-flash-lite":
                        return (6, name)
                    if name == "gemini-3.1-flash-lite":
                        return (7, name)
                    if name == "gemini-flash-lite-latest":
                        return (8, name)
                    return (9, name)

                candidates.sort(key=_model_rank)
                self._discovered_gemini_fallbacks = candidates
                return candidates
        except Exception as exc:
            logger.warning("Не удалось получить список моделей Gemini: %s", exc)
            return []

    async def _call_llm(
        self, system_prompt: str, user_text: str, skip_primary: bool = False
    ) -> str:
        if self.config.ai_provider == "gemini" and "googleapis.com" in self.config.ai_base_url:
            return await self._call_gemini_native(
                system_prompt, user_text, skip_primary=skip_primary
            )
        return await self._call_openai_compatible(system_prompt, user_text)

    async def _call_gemini_single(
        self,
        session: aiohttp.ClientSession,
        model: str,
        system_prompt: str,
        user_text: str,
        proxy: str | None,
        use_low_thinking: bool = True,
        use_json_schema: bool = True,
        timeout_sec: float = 20.0,
    ) -> str:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={self.config.ai_api_key}"
        )
        is_gemma = "gemma" in model.lower()
        gen_cfg: dict = {"temperature": 0.25, "maxOutputTokens": 8192}
        if use_json_schema and not is_gemma:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = {
                "type": "OBJECT",
                "properties": {
                    "is_rejected": {"type": "BOOLEAN"},
                    "reject_reason": {"type": "STRING"},
                    "is_freebie": {"type": "BOOLEAN"},
                    "ai_score": {"type": "INTEGER"},
                    "ai_category": {"type": "STRING"},
                    "topic_summary": {"type": "STRING"},
                    "rewritten_text": {"type": "STRING"},
                },
                "required": [
                    "is_rejected",
                    "reject_reason",
                    "is_freebie",
                    "ai_score",
                    "ai_category",
                    "topic_summary",
                    "rewritten_text",
                ],
            }
        if (
            use_low_thinking
            and not is_gemma
            and ("hydrogen" in model or "4" in model or "3.8" in model or "3.7" in model or "3.6" in model)
        ):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "low"}

        if is_gemma:
            payload = {
                "contents": [{"role": "user", "parts": [{"text": f"{system_prompt}\n\n{user_text}"}]}],
                "generationConfig": gen_cfg,
            }
        else:
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                "generationConfig": gen_cfg,
            }

        t0 = time.monotonic()
        async with session.post(
            url,
            json=payload,
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10.0),
        ) as resp:
            body_text = await resp.text()
            elapsed = time.monotonic() - t0
            if resp.status != 200:
                raise RuntimeError(f"Gemini ({model}) HTTP {resp.status} [{elapsed:.1f}s]: {body_text[:350]}")

            data = json.loads(body_text)
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Пустой ответ от Gemini ({model}): {body_text[:250]}")
            parts = candidates[0].get("content", {}).get("parts") or []
            texts = [p["text"] for p in parts if "text" in p and not p.get("thought", False)]
            if not texts:
                texts = [p["text"] for p in parts if "text" in p]
            logger.info("Gemini (%s) ответил за %.2f сек", model, elapsed)
            return "\n".join(texts).strip()

    async def _call_gemini_native(
        self, system_prompt: str, user_text: str, skip_primary: bool = False
    ) -> str:
        """
        Вызов нативного REST API Google Gemini.
        Пробует основную модель (gemini-4-hydrogen) первой с коротким таймаутом,
        а при 503/429 быстро переключается на умные модели (3.8/3.7/3.6/3.5 Flash -> Gemma 4 31B -> flash-lite).
        """
        proxy = self._resolve_proxy()
        primary_model = self.config.ai_model.removeprefix("models/")

        async with aiohttp.ClientSession() as session:
            now = time.monotonic()
            first_err: Exception = RuntimeError("Primary model on cooldown or skipped")
            primary_ready = (not skip_primary) and (self._model_cooldowns.get(primary_model, 0.0) <= now)
            # 2. Если primary и умные модели временно ответили 503/Timeout — ставим короткий кулдаун (90 сек),
            #    чтобы при окончании короткой волны перегрузки Google AI бот сразу вернулся на умные модели!
            if primary_ready:
                try:
                    return await self._call_gemini_single(
                        session, primary_model, system_prompt, user_text, proxy, use_low_thinking=True, use_json_schema=True, timeout_sec=14.0
                    )
                except (asyncio.TimeoutError, Exception) as exc:
                    first_err = exc
                    err_lower = str(first_err).lower()
                    cooldown_sec = 480.0 if "429" in err_lower else 90.0
                    self._model_cooldowns[primary_model] = time.monotonic() + cooldown_sec
                    logger.warning(
                        "Первичная модель %s временно недоступна (%s), кулдаун %.0f сек — переключаемся на резерв...",
                        primary_model,
                        type(first_err).__name__,
                        cooldown_sec,
                    )
                    if "thinking" in err_lower or "schema" in err_lower or "mime" in err_lower:
                        try:
                            return await self._call_gemini_single(
                                session, primary_model, system_prompt, user_text, proxy, use_low_thinking=False, use_json_schema=False, timeout_sec=14.0
                            )
                        except Exception:
                            pass

            fallbacks = await self._discover_gemini_models(session, proxy)
            last_err: Exception = first_err
            # Сначала пробуем модели НЕ на кулдауне; если все на кулдауне — сбрасываем кулдауны и пробуем снова
            active_fbs = [
                m for m in fallbacks
                if m != primary_model and "2.5" not in m and "omni" not in m
                and self._model_cooldowns.get(m, 0.0) <= time.monotonic()
            ]
            if not active_fbs:
                self._model_cooldowns.clear()
                active_fbs = [m for m in fallbacks if m != primary_model and "2.5" not in m and "omni" not in m]

            for fb_model in active_fbs:
                t_sec = 16.0 if ("gemma" in fb_model or "flash" in fb_model and "lite" not in fb_model) else 11.0
                try:
                    return await self._call_gemini_single(
                        session, fb_model, system_prompt, user_text, proxy, use_low_thinking=True, use_json_schema=True, timeout_sec=t_sec
                    )
                except Exception as fb_err:
                    fb_lower = str(fb_err).lower()
                    if "schema" in fb_lower or "mime" in fb_lower or "developer instruction" in fb_lower or "thinking" in fb_lower:
                        try:
                            return await self._call_gemini_single(
                                session, fb_model, system_prompt, user_text, proxy, use_low_thinking=False, use_json_schema=False, timeout_sec=t_sec
                            )
                        except Exception as fb_err2:
                            fb_err = fb_err2
                    cd = 480.0 if "429" in str(fb_err) else 90.0
                    self._model_cooldowns[fb_model] = time.monotonic() + cd
                    logger.warning("Резервная модель %s не сработала (%s), кулдаун %.0f сек", fb_model, type(fb_err).__name__, cd)
                    if "429" not in str(fb_err) or "429" in str(first_err):
                        last_err = fb_err

            raise RuntimeError(f"{type(last_err).__name__}: {last_err}") from last_err

    async def _call_openai_compatible(self, system_prompt: str, user_text: str) -> str:
        url = f"{self.config.ai_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.ai_api_key}",
            "Content-Type": "application/json",
        }
        proxy = self._resolve_proxy()

        models_to_try = [self.config.ai_model]
        if self.config.ai_provider == "openrouter" and (
            self.config.ai_model.endswith(":free")
            or self.config.ai_model == "openrouter/free"
        ):
            for fb in (
                "google/gemma-4-31b-it:free",
                "google/gemma-4-26b-a4b-it:free",
                "nvidia/nemotron-3.5-lightning:free",
                "openrouter/free",
            ):
                if fb not in models_to_try:
                    models_to_try.append(fb)

        last_err = ""
        async with aiohttp.ClientSession() as session:
            for model_name in models_to_try:
                payload = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_text},
                    ],
                    "temperature": 0.3,
                }
                async with session.post(
                    url,
                    headers=headers,
                    json=payload,
                    proxy=proxy,
                    timeout=aiohttp.ClientTimeout(total=40.0, connect=12.0),
                ) as resp:
                    body = await resp.text()
                    if resp.status == 200:
                        data = json.loads(body)
                        choices = data.get("choices") or []
                        if choices and choices[0].get("message", {}).get("content"):
                            return choices[0]["message"]["content"].strip()
                    last_err = f"HTTP {resp.status} ({model_name}): {body[:350]}"
                    logger.warning("Попытка модели %s не удалась: %s", model_name, last_err)
                    if resp.status in (401, 403):
                        break

        raise RuntimeError(last_err)

    @staticmethod
    def _decode_json_string_fragment(raw_fragment: str) -> str:
        """Безопасно декодирует JSON escape-последовательности из фрагмента строки."""
        def _repl_unicode(m: re.Match) -> str:
            try:
                return chr(int(m.group(1), 16))
            except Exception:
                return m.group(0)

        out = raw_fragment
        out = re.sub(r"\\u([0-9a-fA-F]{4})", _repl_unicode, out)
        # Используем плейсхолдер для экранированного обратного слэша \\ перед заменой \n, \t, \"
        out = out.replace("\\\\", "\x00BSLASH\x00")
        out = out.replace('\\"', '"')
        out = out.replace("\\/", "/")
        out = out.replace("\\n", "\n")
        out = out.replace("\\r", "")
        out = out.replace("\\t", "\t")
        out = out.replace("\x00BSLASH\x00", "\\")
        return out.strip()

    @classmethod
    def _parse_json_response(cls, raw: str, fallback_text: str) -> AIResult:
        # Убираем возможные блоки <think>...</think> и маркдаун-обёртки ```json
        cleaned = re.sub(r"<think>.*?</think>", "", raw.strip(), flags=re.IGNORECASE | re.DOTALL)
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned.strip())

        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            cleaned = match.group(0)

        # 1. Стандартный парсинг + strict=False (допускает неэкранированные переносы строк)
        for strict in (True, False):
            try:
                obj = json.loads(cleaned, strict=strict)
                if isinstance(obj, dict):
                    raw_score = obj.get("ai_score", 0)
                    try:
                        score_int = max(0, min(10, int(raw_score)))
                    except Exception:
                        score_int = 0
                    return AIResult(
                        is_rejected=bool(obj.get("is_rejected", False)),
                        reject_reason=str(obj.get("reject_reason", "")),
                        rewritten_text=str(obj.get("rewritten_text", "")).strip(),
                        is_freebie=bool(obj.get("is_freebie", False)),
                        topic_summary=str(obj.get("topic_summary", "")).strip(),
                        ai_score=score_int,
                        ai_category=str(obj.get("ai_category", "")).strip(),
                    )
            except Exception:
                pass

        # 2. Аварийное извлечение полей (если модель оставила неэкранированные кавычки внутри rewritten_text)
        m_rej = re.search(r'"is_rejected"\s*:\s*(true|false)', cleaned, flags=re.IGNORECASE)
        m_free = re.search(r'"is_freebie"\s*:\s*(true|false)', cleaned, flags=re.IGNORECASE)
        m_score = re.search(r'"ai_score"\s*:\s*(\d{1,2})', cleaned, flags=re.IGNORECASE)
        m_cat = re.search(r'"ai_category"\s*:\s*"([^"]*)"', cleaned, flags=re.IGNORECASE)
        m_reason = re.search(r'"reject_reason"\s*:\s*"((?:[^"\\]|\\.)*)"', cleaned, flags=re.DOTALL)
        m_topic = re.search(r'"topic_summary"\s*:\s*"((?:[^"\\]|\\.)*)"', cleaned, flags=re.DOTALL)
        m_rt = re.search(r'"rewritten_text"\s*:\s*"', cleaned)
        score_fallback = max(0, min(10, int(m_score.group(1)))) if m_score else 0
        cat_fallback = m_cat.group(1).strip() if m_cat else ""

        if m_rt:
            tail = cleaned[m_rt.end():]
            next_key = re.search(
                r'"\s*,\s*"(?:is_rejected|reject_reason|is_freebie|ai_score|ai_category|topic_summary)"\s*:',
                tail,
            )
            if next_key:
                raw_text = tail[: next_key.start()]
            else:
                end_brace = tail.rfind("}")
                search_area = tail[:end_brace] if end_brace != -1 else tail
                last_quote = search_area.rfind('"')
                raw_text = search_area[:last_quote] if last_quote != -1 else search_area

            decoded_text = cls._decode_json_string_fragment(raw_text)
            if decoded_text:
                logger.info("JSON от ИИ восстановлен резервным парсером.")
                return AIResult(
                    is_rejected=(m_rej.group(1).lower() == "true") if m_rej else False,
                    reject_reason=cls._decode_json_string_fragment(m_reason.group(1)) if m_reason else "",
                    rewritten_text=decoded_text,
                    is_freebie=(m_free.group(1).lower() == "true") if m_free else False,
                    topic_summary=cls._decode_json_string_fragment(m_topic.group(1)) if m_topic else "",
                    ai_score=score_fallback,
                    ai_category=cat_fallback,
                )

        # 3. Если ИИ вернул вообще не JSON, но там нет обрывков JSON-ключей — берём текст; иначе — оригинал!
        logger.warning("Не удалось распарсить JSON от ИИ, используем безопасный откат.")
        if '"is_rejected"' in cleaned or '"rewritten_text"' in cleaned:
            return AIResult(
                is_rejected=(m_rej.group(1).lower() == "true") if m_rej else False,
                reject_reason=cls._decode_json_string_fragment(m_reason.group(1)) if m_reason else "",
                rewritten_text=fallback_text.strip(),
                is_freebie=(m_free.group(1).lower() == "true") if m_free else False,
                topic_summary=cls._decode_json_string_fragment(m_topic.group(1)) if m_topic else "",
                ai_score=score_fallback,
                ai_category=cat_fallback,
            )

        return AIResult(
            is_rejected=False,
            reject_reason="",
            rewritten_text=cleaned or fallback_text,
            is_freebie=False,
            topic_summary="",
        )

    @staticmethod
    def extract_custom_emoji_tags(text: str) -> list[str]:
        """Извлекает уникальные теги <tg-emoji emoji-id="...">...</tg-emoji> из HTML."""
        if not text:
            return []
        pattern = re.compile(
            r'<tg-emoji\s+(?:emoji-id|document-id)=["\']?(\d+)["\']?\s*>(.*?)</tg-emoji>',
            flags=re.IGNORECASE | re.DOTALL,
        )
        seen: set[str] = set()
        result: list[str] = []
        for m in pattern.finditer(text):
            eid = m.group(1)
            raw_inner = re.sub(r"</?[a-zA-Z0-9_-]+[^>]*>", "", m.group(2)).strip()
            inner = raw_inner or "✨"
            tag = f'<tg-emoji emoji-id="{eid}">{inner}</tg-emoji>'
            if tag not in seen:
                seen.add(tag)
                result.append(tag)
        return result

    @staticmethod
    def count_custom_emojis(text: str) -> int:
        """Считает количество вхождений <tg-emoji emoji-id="..."> в тексте."""
        if not text:
            return 0
        return len(
            re.findall(
                r'<tg-emoji\s+(?:emoji-id|document-id)=["\']?\d+["\']?\s*>',
                text,
                flags=re.IGNORECASE,
            )
        )

    @classmethod
    def _restore_dropped_custom_emojis(
        cls,
        rewritten: str,
        original: str,
        palette: str = "",
        emoji_list_bullet: str = "",
        emoji_headline: str = "",
    ) -> str:
        """
        1. Восстанавливает <tg-emoji emoji-id="ID">, если ИИ написал просто голый смайлик без тега.
        2. Если в оригинале пункты списка начинались с кастомного <tg-emoji> (например, красной точки)
           или у пользователя задан свой фирменный эмодзи для списков (emoji_list_bullet),
           автоматически заменяет простые маркеры списков («• », «- », «▪️ ») в начале строк на этот <tg-emoji>!
        3. Если задан фирменный эмодзи для заголовка (emoji_headline) или он был в начале оригинала,
           гарантирует его наличие в первой строке.
        """
        if not rewritten:
            return rewritten

        all_source_tags = (
            cls.extract_custom_emoji_tags(original)
            + cls.extract_custom_emoji_tags(emoji_list_bullet)
            + cls.extract_custom_emoji_tags(emoji_headline)
            + cls.extract_custom_emoji_tags(palette)
        )

        out = rewritten

        # 1. Определяем кастомный эмодзи-буллет для списков (приоритет: настройка пользователя -> буллет из оригинала)
        user_bullets = cls.extract_custom_emoji_tags(emoji_list_bullet)
        bullet_tag: str | None = user_bullets[0] if user_bullets else None
        if not bullet_tag and original:
            # Проверяем, есть ли в оригинале строки, начинающиеся с <tg-emoji ...>
            line_start_tags = re.findall(
                r"(?:^|\n)[ \t]*(?:<(?:b|strong|i|em)>)?(<tg-emoji\s+(?:emoji-id|document-id)=[\"']?\d+[\"']?\s*>.*?</tg-emoji>)",
                original,
                flags=re.IGNORECASE,
            )
            # Если какой-то <tg-emoji> стоит в начале строки хотя бы 2 раза (список!) или после него идёт текст пункта
            if len(line_start_tags) >= 2:
                # Берём самый частый <tg-emoji> в начале строк (обычно это маркер списка, а не заголовок)
                counts: dict[str, int] = {}
                for raw_t in line_start_tags:
                    norm_list = cls.extract_custom_emoji_tags(raw_t)
                    if norm_list:
                        t_norm = norm_list[0]
                        counts[t_norm] = counts.get(t_norm, 0) + 1
                for t_norm, cnt in counts.items():
                    if cnt >= 2:
                        bullet_tag = t_norm
                        break
                if not bullet_tag and len(line_start_tags) >= 2:
                    norm_second = cls.extract_custom_emoji_tags(line_start_tags[1])
                    if norm_second:
                        bullet_tag = norm_second[0]

        if bullet_tag:
            # Заменяем простые текстовые маркеры списков в начале строк на анимированный <tg-emoji>
            out = re.sub(
                r"(^|\n)([ \t]*)(?:•|▪|▪️|▫|▫️|🔸|🔹|—|-|\*)[ \t]+",
                lambda m: f"{m.group(1)}{m.group(2)}{bullet_tag} ",
                out,
            )

        # 2. Сопоставляем внутренний смайлик -> полный тег <tg-emoji emoji-id="...">смайлик</tg-emoji>
        if all_source_tags:
            emoji_map: dict[str, str] = {}
            for tag in all_source_tags:
                m = re.match(
                    r'^(<tg-emoji\s+emoji-id="\d+">)(.+?)(</tg-emoji>)$',
                    tag,
                    flags=re.DOTALL,
                )
                if m:
                    inner_char = m.group(2).strip()
                    # Не заменяем обычные буквы/цифры и точку • (её уже обработали выше только в начале строк)
                    if (
                        inner_char
                        and inner_char not in ("•", "-", "*")
                        and not any(ch.isalnum() for ch in inner_char)
                        and inner_char not in emoji_map
                    ):
                        emoji_map[inner_char] = tag

            for plain_emoji, full_tag in emoji_map.items():
                escaped = re.escape(plain_emoji)
                out = re.sub(
                    rf'(?<!">){escaped}(?!</tg-emoji>)',
                    full_tag,
                    out,
                )

        # 3. Проверяем заголовок (первую строку): если задан emoji_headline или в первой строке оригинала был <tg-emoji>
        first_line, sep, rest = out.partition("\n")
        if cls.count_custom_emojis(first_line) == 0:
            head_candidates = cls.extract_custom_emoji_tags(emoji_headline)
            if not head_candidates and original:
                orig_first_line = original.splitlines()[0] if original.splitlines() else ""
                head_candidates = cls.extract_custom_emoji_tags(orig_first_line)
            if head_candidates:
                head_tag = head_candidates[0]
                # Если в начале первой строки стоит обычный эмодзи — заменяем его на кастомный, иначе ставим в начало
                first_line_clean = re.sub(
                    r"^((?:<(?:b|strong)>)?)\s*(?:[^\w\s<]{1,3})\s*",
                    rf"\1{head_tag} ",
                    first_line,
                    count=1,
                )
                if cls.count_custom_emojis(first_line_clean) == 0:
                    if first_line.startswith("<b>"):
                        first_line_clean = f"<b>{head_tag} " + first_line[3:]
                    else:
                        first_line_clean = f"{head_tag} {first_line}"
                out = f"{first_line_clean}{sep}{rest}" if sep else first_line_clean

        return cls.balance_telegram_html(out, strip_tg_links=True)

    @staticmethod
    def has_freebie_tag(text: str) -> bool:
        return bool(re.search(r"#халява\b", text, flags=re.IGNORECASE))

    @staticmethod
    def set_freebie_tag(text: str, enabled: bool) -> str:
        # 1. Сначала убираем любые существующие варианты #халява (старую верхнюю плашку или встроенный тег)
        cleaned = re.sub(
            r"^\s*(?:🎁\s*)?(?:<(?:b|strong)>)?#халява(?:</(?:b|strong)>)?[ \t]*\n+",
            "",
            text,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r"[ \t]*(?:🎁\s*)?(?:<(?:b|strong)>)?#халява\b(?:</(?:b|strong)>)?(?=[ \t]*($|\n|[^\w<]))",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"(?:🎁\s*)?(?:<(?:b|strong)>)?#халява\b(?:</(?:b|strong)>)?[ \t]*", "", cleaned, flags=re.IGNORECASE)
        cleaned = "\n".join(line.rstrip() for line in cleaned.splitlines())
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

        if not enabled:
            return cleaned

        if not cleaned:
            return FREEBIE_BADGE

        # 2. Ставим просто #халява сразу после заголовка поста через пробел
        first_line, sep, rest = cleaned.partition("\n")
        if not sep:
            # Если текст в один абзац без переноса строки и начинается с короткого жирного заголовка с точкой/разделителем
            m = re.match(
                r"^((?:(?:<tg-emoji[^>]*>.*?</tg-emoji>|[^\w<\n]){0,6}\s*)?<(?:b|strong)>.*?</(?:b|strong)>(?:[.!?:])?)(?:\s+(.{30,}))$",
                cleaned,
            )
            if m and len(m.group(1)) <= 220:
                return f"{m.group(1).rstrip()} {FREEBIE_BADGE} {m.group(2).lstrip()}"
            return f"{cleaned.rstrip()} {FREEBIE_BADGE}"

        return f"{first_line.rstrip()} {FREEBIE_BADGE}\n{rest}".strip()

    @staticmethod
    def balance_telegram_html(text: str, strip_tg_links: bool = False) -> str:
        """
        Приводит HTML-разметку к строго валидному для Telegram виду:
        - нормализует strong->b, em->i, del/strike->s, ins->u;
        - сохраняет платные анимированные эмодзи <tg-emoji emoji-id="...">...</tg-emoji>;
        - удаляет одиночные закрывающие теги (Unexpected end tag);
        - исправляет перекрёстное закрытие тегов по LIFO-стеку и закрывает незакрытые теги.
        """
        alias = {
            "strong": "b",
            "em": "i",
            "ins": "u",
            "del": "s",
            "strike": "s",
        }
        allowed = {"b", "i", "u", "s", "code", "pre", "blockquote", "tg-spoiler", "a", "tg-emoji"}
        token_re = re.compile(r"<(/?)([a-zA-Z0-9-]+)([^>]*)>")

        out: list[str] = []
        # stack хранит кортежи (norm_tag, open_html_str)
        stack: list[tuple[str, str]] = []
        last_idx = 0

        def _in_stack(tag_name: str) -> bool:
            return any(t == tag_name for t, _ in stack)

        for m in token_re.finditer(text):
            out.append(text[last_idx : m.start()])
            last_idx = m.end()

            is_close = m.group(1) == "/"
            raw_tag = m.group(2).lower()
            norm_tag = alias.get(raw_tag, raw_tag)
            attrs = m.group(3) or ""

            if norm_tag not in allowed:
                continue

            if not is_close:
                if norm_tag in ("a", "blockquote", "pre", "tg-emoji") and _in_stack(norm_tag):
                    continue

                if norm_tag == "a":
                    href_m = re.search(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)')""", attrs, flags=re.IGNORECASE)
                    if not href_m:
                        continue
                    url = (href_m.group(1) or href_m.group(2) or "").strip()
                    if not re.match(r"^(?:https?://|tg://user\?id=)", url, flags=re.IGNORECASE):
                        continue
                    if strip_tg_links and re.match(r"^https?://(?:t\.me|telegram\.me)/", url, flags=re.IGNORECASE):
                        continue
                    safe_url = url.replace('"', "%22")
                    safe_url = re.sub(r"&(?!(?:lt|gt|amp|quot|#\d+);)", "&amp;", safe_url)
                    open_str = f'<a href="{safe_url}">'
                    stack.append(("a", open_str))
                    out.append(open_str)
                elif norm_tag == "tg-emoji":
                    eid_m = re.search(
                        r"""(?:emoji-id|document-id)\s*=\s*(?:"(\d+)"|'(\d+)'|(\d+))""",
                        attrs,
                        flags=re.IGNORECASE,
                    )
                    if not eid_m:
                        continue
                    eid = eid_m.group(1) or eid_m.group(2) or eid_m.group(3)
                    open_str = f'<tg-emoji emoji-id="{eid}">'
                    stack.append(("tg-emoji", open_str))
                    out.append(open_str)
                elif norm_tag == "blockquote":
                    open_str = "<blockquote expandable>" if "expandable" in attrs.lower() else "<blockquote>"
                    stack.append(("blockquote", open_str))
                    out.append(open_str)
                elif norm_tag == "code":
                    lang_m = re.search(r'class\s*=\s*["\']?(language-[a-zA-Z0-9_+-]+)', attrs, flags=re.IGNORECASE)
                    if lang_m and _in_stack("pre"):
                        open_str = f'<code class="{lang_m.group(1)}">'
                    else:
                        open_str = "<code>"
                    stack.append(("code", open_str))
                    out.append(open_str)
                else:
                    open_str = f"<{norm_tag}>"
                    stack.append((norm_tag, open_str))
                    out.append(open_str)
            else:
                if not _in_stack(norm_tag):
                    continue
                reopen: list[tuple[str, str]] = []
                while stack:
                    top_tag, top_open = stack.pop()
                    out.append(f"</{top_tag}>")
                    if top_tag == norm_tag:
                        break
                    if top_tag in ("b", "i", "u", "s", "tg-spoiler", "a"):
                        reopen.append((top_tag, top_open))
                for r_tag, r_open in reversed(reopen):
                    stack.append((r_tag, r_open))
                    out.append(r_open)

        out.append(text[last_idx:])
        while stack:
            top_tag, _ = stack.pop()
            out.append(f"</{top_tag}>")

        return "".join(out)

    @staticmethod
    def strip_html_tags(text: str) -> str:
        """Безопасно убирает HTML-теги (на случай крайнего фоллбэка в plain text)."""
        import html as _html
        # Сохраняем URL из ссылок рядом со словом, чтобы не терять ссылку
        no_links = re.sub(
            r'<a\s+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
            lambda m: m.group(2) if m.group(1) in m.group(2) else f"{m.group(2)} ({m.group(1)})",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        plain = re.sub(r"</?[a-zA-Z0-9_-]+(?:\s+[^>]*)?>", "", no_links)
        return _html.unescape(plain).strip()

    @staticmethod
    def strip_custom_emoji_tags(text: str) -> str:
        """Убирает обёртку <tg-emoji ...>, оставляя внутренний стандартный смайлик (для Bot API фоллбэка)."""
        return re.sub(r"</?tg-emoji\b[^>]*>", "", text, flags=re.IGNORECASE)

    @classmethod
    def visible_length(cls, text: str) -> int:
        """Возвращает видимую длину текста в Telegram (без HTML-тегов)."""
        if not text:
            return 0
        import html as _html

        plain = re.sub(r"</?[a-zA-Z0-9_-]+(?:\s+[^>]*)?>", "", text)
        return len(_html.unescape(plain))

    @staticmethod
    def _is_informative_dhash(h: str) -> bool:
        """
        Отсекает вырожденные/плоские dHash (например 0000000000000000 от чёрных кадров превью видео
        или почти сплошного фона — меньше 6 или больше 58 единичных бит из 64),
        чтобы разные видео с чёрным первым кадром НИКОГДА не считались дубликатами друг друга!
        """
        if not h or len(h) != 16:
            return False
        try:
            ones = int(h, 16).bit_count()
            return 6 <= ones <= 58
        except Exception:
            return False

    @staticmethod
    def _dhash_hamming(h1: str, h2: str) -> int:
        try:
            return (int(h1, 16) ^ int(h2, 16)).bit_count()
        except Exception:
            return 64

    @staticmethod
    def _extract_normalized_urls(text: str) -> set[str]:
        """
        Извлекает внешние URL (не t.me и не ссылки на профили/каналы авторов вроде youtube.com/@channel)
        без utm/ref параметров для точной детекции кросс-канальных дублей.
        """
        urls: set[str] = set()
        raw_urls = re.findall(r"https?://[^\s\"'<>)\]]+", text, flags=re.IGNORECASE)
        for u in raw_urls:
            low = u.lower().rstrip(".,;:!?")
            if "t.me/" in low or "telegram.me/" in low:
                continue
            # Убираем протокол, www., query-мусор (utm_*, ref, fbclid) и хэш
            cleaned = re.sub(r"^https?://(?:www\.)?", "", low)
            base, _, query = cleaned.partition("?")
            base = base.split("#")[0].rstrip("/")
            # Пропускаем слишком общие корневые домены без пути (например, просто github.com или google.com)
            if "/" not in base:
                continue
            # Пропускаем ссылки на профили/соцсети каналов-доноров (youtube.com/@ai4svoi, boosty.to/..., vk.com/..., instagram.com/...)
            # — они повторяются в подписи КАЖДОГО поста одного донора и НЕ являются ссылкой на саму новость!
            if re.match(
                r"^(?:"
                r"(?:m\.)?youtube\.com/(?:@|channel/|c/|user/)[^/?#]+"
                r"|boosty\.to/[^/?#]+"
                r"|vk\.com/[^/?#]+"
                r"|dzen\.ru/[^/?#]+"
                r"|instagram\.com/[^/?#]+"
                r"|tiktok\.com/@[^/?#]+"
                r"|twitch\.tv/[^/?#]+"
                r"|x\.com/[^/?#]+"
                r"|twitter\.com/[^/?#]+"
                r")$",
                base,
                flags=re.IGNORECASE,
            ):
                continue
            if query:
                kept_params = [
                    p
                    for p in query.split("&")
                    if p and not re.match(r"^(?:utm_|ref=|fbclid=|gclid=|yclid=|si=|s=|t=|feature=)", p)
                ]
                if kept_params:
                    base = f"{base}?{'&'.join(sorted(kept_params))}"
            urls.add(base)
        return urls

    @classmethod
    def strip_donor_watermarks(
        cls,
        text: str,
        source_title: str = "",
        donor_titles: list[str] | None = None,
    ) -> str:
        """
        Вырезает:
        1) Подписи и рекламные футеры каналов-доноров в конце поста (включая «иишко | Чат | Бесплатное API»,
           «🔥 Виртуальные карты для подписок», «🙂 Не баг, а фича», «КиберТопор», «Бэкдор» и т.д.)
           вместе с предшествующим им лого-смайликом / <tg-emoji> и гиперссылками;
        2) Встроенную нативную рекламу магазинов (ЛАЧУГА и др.) и выпрашивание реакций («50 реакций и я...»).
        """
        if not text:
            return ""

        out = text

        # 0. Собираем словарь известных названий каналов-доноров
        known_donors = {
            "Не баг, а фича",
            "КиберТопор",
            "Бэкдор",
            "Вайб-кодинг",
            "XOR",
            "CodeCamp",
            "Матрица",
            "AI для своих",
            "НЕЙРО ПРОФИТ",
            "Никита Велс | AI",
            "Никита Велс",
            "Бывший Скамер печатает..",
            "Бывший Скамер печатает",
            "Александр Бубнов [ex. ИИШНЫЙ]",
            "Александр Бубнов",
            "ИИШНЫЙ",
            "иишко",
            "SGX",
            "выф",
        }
        if source_title and len(source_title.strip()) >= 3:
            known_donors.add(source_title.strip())
        if donor_titles:
            for dt in donor_titles:
                if dt and len(dt.strip()) >= 3:
                    known_donors.add(dt.strip())

        # 1. Идём снизу вверх по последним строкам (футер канала) и удаляем строки с подписями/рекламой/навигацией
        footer_ad_re = re.compile(
            r"(?:"
            r"виртуальн\w*\s+карт"
            r"|оплат\w*\s+(?:зарубежн\w*\s+)?подпис"
            r"|купить\s+подпис"
            r"|деш[её]в\w*\s+подпис"
            r"|подписк\w*\s+без\s+наценк"
            r"|наш\s+(?:чат|бот|канал|впн|vpn|сайт|магазин)"
            r"|(?:чат|бот|предложк\w*|реклам\w*|сотрудничеств\w*)\s*\|"
            r"|\|\s*(?:чат|бот|предложк\w*|реклам\w*|сотрудничеств\w*|бесплатн\w*\s+api|канал|резерв|подпис)"
            r"|подписывай(?:тесь|ся)|подпишись\s+на"
            r"|по\s+вопросам\s+реклам"
            r"|реклама\.?\s*(?:ооо|ип|erid)"
            r"|\berid\s*[:=]"
            r"|источник\s*:\s*(?:@|https?://t\.me)"
            r"|читать\s+далее\s+в"
            r"|больше\s+(?:новостей|полезного)\s+в"
            r")",
            flags=re.IGNORECASE,
        )

        lines = out.splitlines()
        checked_non_empty = 0
        while lines and checked_non_empty < 6:
            last_raw = lines[-1]
            if not last_raw.strip():
                lines.pop()
                continue
            # ВАЖНО: считаем ВИДИМУЮ длину строки без подставленных URL из <a href="...">,
            # иначе футер вида «✈️ <a href="t.me/+...">AI для своих</a> | 📹 <a href="youtube.com/@ai4svoi">Youtube</a>»
            # раздувается до 125+ символов и не распознаётся как короткая подпись!
            import html as _html
            vis_line = _html.unescape(re.sub(r"</?[a-zA-Z0-9_-]+(?:\s+[^>]*)?>", "", last_raw)).strip()
            vis_low = vis_line.lower()
            is_footer = False

            # а) Короткая строка с разделителем '|' (навигационный футер вида «💀 иишко | Чат | Бесплатное API» или «AI для своих | Youtube»)
            if "|" in vis_line and len(vis_line) <= 95:
                parts = [p.strip() for p in vis_line.split("|") if p.strip()]
                if len(parts) >= 2 and all(len(p) <= 40 for p in parts):
                    is_footer = True

            # б) Строка содержит стоп-маркеры рекламного футера (виртуальные карты, наш чат, erid и т.п.)
            if not is_footer and len(vis_line) <= 130 and footer_ad_re.search(vis_line):
                is_footer = True

            # в) Строка состоит из ссылки на t.me / telegram.me или упоминания @канала
            if not is_footer and len(vis_line) <= 85 and re.search(
                r'(?:href=["\'](?:https?://)?(?:t\.me|telegram\.me)/|https?://(?:t\.me|telegram\.me)/|@[a-zA-Z0-9_]{4,32})',
                last_raw,
                flags=re.IGNORECASE,
            ):
                is_footer = True

            # г) Короткая строка в хвосте содержит название текущего или известного донора
            if not is_footer and len(vis_line) <= 85:
                for title in known_donors:
                    if title.lower() in vis_low:
                        is_footer = True
                        break

            if is_footer:
                lines.pop()
                checked_non_empty += 1
            else:
                break

        out = "\n".join(lines)

        # 2. Удаляем встроенные связки: (<tg-emoji> или смайлик) + <a href="t.me/...">Название канала</a>
        out = re.sub(
            r'(?:[ \t]*<tg-emoji\b[^>]*>[^<]*?</tg-emoji>|[ \t]*[🙂😉😎💀🔥⚡️👉👇📌•|—\-~])*'
            r'[ \t]*<a\s+href=["\'](?:https?://)?(?:t\.me|telegram\.me)/[^"\']*["\'][^>]*>[^<]*?</a>',
            "",
            out,
            flags=re.IGNORECASE,
        )

        # 3. Удаляем известные названия каналов-доноров в самом конце текста (даже если в конце последнего предложения)
        for title in sorted(known_donors, key=len, reverse=True):
            esc_title = re.escape(title)
            out = re.sub(
                rf"(?:[ \t\n]*(?:<tg-emoji\b[^>]*>[^<]*?</tg-emoji>|[^\w\s<>\"'.,!?;:(){{\}}\[\]]+))?[ \t]*(?:<(?:b|strong|i|em)>)?{esc_title}(?:</(?:b|strong|i|em)>)?(?:[ \t]*\|[^\n]{{0,60}})?[ \t.!]*$",
                "",
                out,
                flags=re.IGNORECASE,
            )

        # 4. Удаляем выпрашивание реакций/комментариев и встроенные рекламные вставки (например, ЛАЧУГА)
        inline_spam_patterns = [
            r"[^\n.!?]*\b\d+\s*(?:реакци[йяи]|лайк(?:ов|а)?|огоньк(?:ов|а)?|буст(?:ов|а)?)\s+и\s+(?:я|мы)\b[^\n.!?]*[.!?]?",
            r"[^\n.!?]*\b(?:набер[её]м|накидайте|ставьте|жду|давайте)\s+\d*\s*(?:реакци[йяи]|лайк(?:ов|а)?|огоньк(?:ов|а)?|🔥|❤️|👍)[^\n.!?]*[.!?]?",
            r"[^\n.!?]*\bпишите\s+в\s+комментар(?:иях|ии)\b[^\n.!?]*[.!?]?",
            r"[^\n.!?]*\b(?:лачуг[аиуе]|lachuga\.shop)\b[^\n.!?]*[.!?]?",
        ]
        for pat in inline_spam_patterns:
            out = re.sub(pat, "", out, flags=re.IGNORECASE)

        out = "\n".join(line.rstrip() for line in out.splitlines())
        out = re.sub(r"\n{3,}", "\n\n", out)
        return out.strip()

    @classmethod
    def _normalize_post_layout(cls, text: str, original_text: str = "") -> str:
        """
        Защита от «слипшихся простыней» текста (как в постах Вайб-кодинга):
        1. Если пункты списка с маркером '—', '•' или <tg-emoji ...>—</tg-emoji> склеились
           в одну строку ('... : — Пункт 1. — Пункт 2. — Пункт 3.'), расставляет переносы строк!
        2. Если в оригинале были абзацы (\n\n), а ИИ склеил длинный пост (>360 симв.) в 1 сплошной блок,
           аккуратно разделяет заголовок/лид и блок списка пустыми строками.
        """
        if not text:
            return ""
        out = text.replace("\r\n", "\n")

        # 1. Если на одной строке стоит 2+ маркера <tg-emoji ...>(—|•|▪|🔹|🔸|-)</tg-emoji> — ставим \n перед каждым
        bullet_emoji_re = re.compile(
            r'(<tg-emoji\s+emoji-id="\d+">\s*(?:—|–|•|▪|▪️|▫|▫️|🔹|🔸|🔻|🔺|-|\*)\s*</tg-emoji>)',
            flags=re.IGNORECASE,
        )
        new_lines: list[str] = []
        for line in out.splitlines():
            # Проверяем склеенные кастомные эмодзи-буллеты на одной строке
            em_matches = list(bullet_emoji_re.finditer(line))
            if len(em_matches) >= 2:
                # Ставим \n перед каждым таким маркером, если перед ним не начало строки
                line = re.sub(
                    r'(?<!^)(?<!\n)[ \t]+(<tg-emoji\s+emoji-id="\d+">\s*(?:—|–|•|▪|▪️|▫|▫️|🔹|🔸|🔻|🔺|-|\*)\s*</tg-emoji>)',
                    r"\n\1",
                    line,
                    flags=re.IGNORECASE,
                )
            elif len(em_matches) == 1 and re.search(r":\s*" + bullet_emoji_re.pattern, line):
                line = re.sub(
                    r":\s*(<tg-emoji\s+emoji-id=\"\d+\">\s*(?:—|–|•|▪|▪️|▫|▫️|🔹|🔸|🔻|🔺|-|\*)\s*</tg-emoji>)",
                    r":\n\1",
                    line,
                    flags=re.IGNORECASE,
                )

            # Проверяем склеенные текстовые маркеры '• ' или ': — ... . — ...'
            if line.count(" • ") >= 2 or re.search(r":\s*•\s+", line):
                line = re.sub(r"(?<!^)[ \t]+•[ \t]+", "\n• ", line)
            # Паттерн как на скринах Вайб-кодинга: «характеристики: — Пункт 1. — Пункт 2. — Пункт 3.»
            if re.search(r"(?:[:.!?])\s+—\s+[A-ZА-ЯЁ0-9]", line) and len(
                re.findall(r"(?:[:.!?])\s+—\s+[A-ZА-ЯЁ0-9]", line)
            ) >= 2:
                line = re.sub(r"([:.!?])[ \t]+(—[ \t]+[A-ZА-ЯЁ0-9])", r"\1\n\2", line)

            new_lines.append(line)

        out = "\n".join(new_lines)

        # Всегда отделяем подводку к списку (например, «... модель Google. Основные характеристики:\n— ...») пустой строкой
        out = re.sub(
            r"([.!?])[ \t]+([^\n.!?]{4,95}:\n(?:<tg-emoji|•|—|-|\d+\.))",
            r"\1\n\n\2",
            out,
        )

        # 2. Если пост длинный (>360 видимых символов), в нём нет НИ ОДНОГО переноса абзаца (\n\n),
        #    и он состоит из 1–2 гигантских абзацев — аккуратно добавляем воздух перед списком и после жирного заголовка
        if cls.visible_length(out) >= 360 and "\n\n" not in out:
            # После строки-заголовка в <b>...</b>
            out = re.sub(
                r"^((?:<tg-emoji[^>]*>.*?</tg-emoji>\s*)?<b>[^<\n]{6,140}</b>)\n(?!\n)",
                r"\1\n\n",
                out,
                count=1,
            )
            # Если всё ещё 0 пустых строк и нет списков — разбиваем сплошную стену текста на 2–3 абзаца по ~280 симв.
            if "\n\n" not in out and "\n" not in out:
                sentences = re.split(r"(?<=[.!?])\s+(?=[A-ZА-ЯЁ«\"<])", out)
                if len(sentences) >= 4:
                    paras: list[str] = []
                    buf: list[str] = []
                    buf_len = 0
                    for s in sentences:
                        buf.append(s)
                        buf_len += cls.visible_length(s)
                        if buf_len >= 260 and len(buf) >= 2:
                            paras.append(" ".join(buf))
                            buf = []
                            buf_len = 0
                    if buf:
                        paras.append(" ".join(buf))
                    if len(paras) >= 2:
                        out = "\n\n".join(paras)

        out = re.sub(r"\n{3,}", "\n\n", out)
        return out.strip()

    @classmethod
    def is_programmatic_offtopic(cls, text: str) -> tuple[bool, str]:
        """
        Быстрый программный блок-лист очевидного оффтопа (раздачи видеоигр, кино, еда, ставки),
        если в посте нет ни одного упоминания ИИ / нейросетей / вайбкодинга.
        Срабатывает ДО обращения к ИИ, страхуя от ошибок лёгких резервных моделей (flash-lite).
        """
        plain = cls.strip_html_tags(text).lower()
        if not plain:
            return False, ""

        # Если пост явно про ИИ / LLM / вайбкодинг — передаём на оценку ИИ, программно не режем
        ai_signal_re = re.compile(
            r"(?:"
            r"\b(?:ai|llm|gpt|chatgpt|claude|gemini|deepseek|qwen|llama|mistral|grok|openai|anthropic|deepmind|"
            r"cursor|windsurf|copilot|midjourney|sora|veo|runway|elevenlabs|perplexity|hugging\s*face|mcp|rag|vllm|ollama|open-?source)\b"
            r"|нейросет|искусственн\w+\s+интеллект|вайбкод|ии-агент|ии-модел|промпт"
            r")",
            flags=re.IGNORECASE,
        )
        if ai_signal_re.search(plain):
            return False, ""

        # Раздачи и новости видеоигр (Epic Games, Steam, PS, Xbox, инди-игры и т.д.)
        gaming_re = re.compile(
            r"(?:"
            r"epic\s+games(?:\s+store)?|в\s+steam|отзывов\s+в\s+steam|раздают\s+[\w\s«»\"'—-]{0,40}игр"
            r"|инди-игр|адвенчур|шутер|экшен-рпг|видеоигр|playstation|ps\s*plus|xbox\s+game\s+pass|nintendo|dota\s*2|cs2|gta\s*(?:5|6|vi|v)"
            r"|в\s+gog\b|забираем\s+игру|халявн\w+\s+игр"
            r")",
            flags=re.IGNORECASE,
        )
        if gaming_re.search(plain):
            return True, "Программный фильтр: оффтоп (видеоигры / раздача игр, не относится к ИИ)"

        # Явный не-ИИ лайфстайл / еда / кино
        non_ai_re = re.compile(
            r"(?:"
            r"\blay'?s\b|чипсы|газировк|бургер|в\s+кинотеатрах|трейлер\s+(?:фильма|сериала)|выходн\w+\s+в\s+госдуме|рабочий\s+календарь"
            r")",
            flags=re.IGNORECASE,
        )
        if non_ai_re.search(plain):
            return True, "Программный фильтр: оффтоп (еда/кино/бытовые новости без ИИ)"

        return False, ""

    @classmethod
    def is_programmatic_duplicate(
        cls,
        candidate_text: str,
        recent_rows: list[tuple],
        candidate_hashes: list[str] | None = None,
    ) -> tuple[bool, str]:
        """
        Трёхуровневая быстрая программная дедупликация против последних 150 постов:
        1) Совпадение перцептивных dHash картинок (расстояние Хэмминга <= 6 из 64 бит);
        2) Совпадение нормализованных внешних URL (без utm/ref);
        3) Совпадение стеммированных слов (русский+английский) и символьных 4-грамм.
        """
        stop_words = {
            "это", "как", "что", "для", "при", "или", "уже", "все", "всё", "еще", "ещё",
            "без", "под", "над", "про", "так", "там", "тут", "вот", "его", "она", "они",
            "был", "была", "были", "будет", "можно", "нужно", "очень", "только", "чтобы",
            "после", "перед", "через", "более", "менее", "также", "теперь", "может", "могут",
            "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have",
        }

        def _tokenize(raw: str) -> tuple[set[str], set[str]]:
            plain = cls.strip_html_tags(raw).lower()
            plain = re.sub(r"https?://\S+", "", plain)
            raw_words = re.findall(r"[a-zа-яё0-9]{3,}", plain)
            stems: set[str] = set()
            for w in raw_words:
                if w in stop_words:
                    continue
                # Простой стемминг: отсекаем окончания длинных русских/английских слов
                stems.add(w[:6] if len(w) >= 7 else (w[:5] if len(w) >= 6 else w))
            compact = re.sub(r"[^a-zа-яё0-9]", "", plain)
            ngrams = {compact[i : i + 4] for i in range(max(0, len(compact) - 3))}
            return stems, ngrams

        cand_urls = cls._extract_normalized_urls(candidate_text)
        cand_words, cand_ngrams = _tokenize(candidate_text)
        cand_hashes = [h for h in (candidate_hashes or []) if cls._is_informative_dhash(h)]

        for row in recent_rows:
            if len(row) >= 4:
                orig_prev, rew_prev, topic_prev, prev_hashes = row[0], row[1], row[2], row[3]
            else:
                orig_prev, rew_prev = row[0], row[1]
                topic_prev, prev_hashes = "", []

            # 1. Проверка визуального совпадения картинок (только для информативных dHash, не чёрных кадров!)
            valid_prev_hashes = [ph for ph in prev_hashes if cls._is_informative_dhash(ph)]
            if cand_hashes and valid_prev_hashes:
                for ch in cand_hashes:
                    for ph in valid_prev_hashes:
                        if cls._dhash_hamming(ch, ph) <= 5:
                            return True, "Программный фильтр: дубликат по изображению (dHash)"

        # 2. Проверка совпадения внешних ссылок (одна и та же статья/GitHub/релиз)
            #    Обязательно чистим футер у старого поста тоже, чтобы ссылки на соцсети донора не давали ложных дублей!
            if cand_urls:
                prev_cleaned = cls.strip_donor_watermarks(orig_prev)
                prev_urls = cls._extract_normalized_urls(f"{prev_cleaned}\n{rew_prev}")
                shared_urls = cand_urls & prev_urls
                if shared_urls:
                    return True, f"Программный фильтр: дубликат по ссылке ({next(iter(shared_urls))[:60]})"

            # 3. Проверка текстового пересечения по стеммам и 4-граммам
            if len(cand_words) < 5 and len(cand_ngrams) < 15:
                continue
            for prev in (orig_prev, rew_prev, topic_prev):
                if not prev:
                    continue
                p_words, p_ngrams = _tokenize(prev)
                if len(p_words) >= 5 and len(cand_words) >= 5:
                    inter_w = len(cand_words & p_words)
                    union_w = len(cand_words | p_words)
                    min_w = min(len(cand_words), len(p_words))
                    if union_w > 0 and (
                        inter_w / union_w >= 0.45
                        or (min_w >= 7 and inter_w / min_w >= 0.65)
                    ):
                        return True, "Программный фильтр: дубликат уже обработанного поста"
                if len(p_ngrams) >= 15 and len(cand_ngrams) >= 15:
                    inter_n = len(cand_ngrams & p_ngrams)
                    union_n = len(cand_ngrams | p_ngrams)
                    if union_n > 0 and (inter_n / union_n >= 0.50):
                        return True, "Программный фильтр: текстовый дубликат уже обработанного поста"

        return False, ""

    @classmethod
    def truncate_telegram_html(cls, text: str, max_len: int) -> str:
        """
        Обрезает HTML-текст так, чтобы его ВИДИМАЯ длина (без учёта HTML-тегов <tg-emoji>, <a> и др.)
        не превышала max_len символов, не ломая теги и сущности.
        """
        balanced = cls.balance_telegram_html(text)
        if cls.visible_length(balanced) <= max_len:
            return balanced

        limit = len(balanced) - 32
        while limit > 0:
            chunk = balanced[:limit]
            # Не режем внутри незакрытого тега '<...' или HTML-сущности '&...;'
            lt = chunk.rfind("<")
            gt = chunk.rfind(">")
            if lt > gt:
                chunk = chunk[:lt]
            amp = chunk.rfind("&")
            semi = chunk.rfind(";")
            if amp > semi:
                chunk = chunk[:amp]

            candidate = cls.balance_telegram_html(chunk.rstrip() + "...")
            vis_len = cls.visible_length(candidate)
            if vis_len <= max_len:
                return candidate
            step = max(24, (vis_len - max_len) + 16)
            limit -= step

        return cls.strip_html_tags(balanced)[:max_len]

    @classmethod
    def _sanitize_html_and_links(cls, text: str) -> str:
        # 1. Если ИИ случайно написал ссылку в Markdown [текст](https://...), конвертируем в HTML <a>
        text = re.sub(
            r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
            r'<a href="\2">\1</a>',
            text,
        )

        # 2. Аккуратно убираем HTML-ссылки, ведущие на чужие t.me / telegram.me каналы
        text = re.sub(
            r'<a\s+href=["\'](?:https?://)?(?:t\.me|telegram\.me)/[^"\']*["\']\s*>.*?</a>',
            "",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 3. Убираем голые ссылки t.me/... и чужие @юзернеймы (но НЕ трогаем email вида user@mail.com)
        text = re.sub(r"https?://(?:t\.me|telegram\.me)/\S+", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(?:t\.me|telegram\.me)/\S+", "", text, flags=re.IGNORECASE)
        text = re.sub(r"(?<![a-zA-Z0-9._%+-])@[a-zA-Z0-9_]{3,32}\b", "", text)

        # 4. Конвертируем частые HTML/Markdown конструкции в поддерживаемые Telegram HTML
        text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<\s*/\s*p\s*>", "\n\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<\s*p(?:\s+[^>]*)?\s*>", "", text, flags=re.IGNORECASE)
        text = re.sub(
            r"</?(?:div|span|h[1-6]|ul|ol|li|section|article|header|footer|font|center|mark|small|sub|sup)\b[^>]*>",
            "",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
        # Если ИИ написал цитату через Markdown '> строка', оборачиваем в <blockquote>
        text = re.sub(
            r"(?:^|\n)((?:>\s?.+(?:\n|$))+)",
            lambda m: "\n<blockquote>"
            + "\n".join(re.sub(r"^>\s?", "", line) for line in m.group(1).strip().splitlines())
            + "</blockquote>\n",
            text,
        )

        allowed_pattern = re.compile(
            r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler)\b[^>]*>"
            r"|<a\s+href=[\"'](?:https?://|tg://user\?id=)[^\"']+[\"'][^>]*>|</a>"
            r"|<tg-emoji\s+(?:emoji-id|document-id)=[\"']?\d+[\"']?[^>]*>|</tg-emoji>",
            flags=re.IGNORECASE,
        )
        preserved: list[str] = []

        def _stash(match: re.Match) -> str:
            tag_str = match.group(0)
            a_match = re.match(
                r'<a\s+href=(["\'](?:https?://|tg://user\?id=)[^"\']+["\'])[^>]*>',
                tag_str,
                flags=re.IGNORECASE,
            )
            if a_match:
                tag_str = f"<a href={a_match.group(1)}>"
            elif re.match(r"<tg-emoji\b", tag_str, flags=re.IGNORECASE):
                eid_m = re.search(r"(?:emoji-id|document-id)=[\"']?(\d+)[\"']?", tag_str, flags=re.IGNORECASE)
                if eid_m:
                    tag_str = f'<tg-emoji emoji-id="{eid_m.group(1)}">'
            elif re.match(r"<blockquote\b", tag_str, flags=re.IGNORECASE):
                tag_str = (
                    "<blockquote expandable>"
                    if "expandable" in tag_str.lower()
                    else "<blockquote>"
                )
            idx = len(preserved)
            preserved.append(tag_str)
            return f"\x00TAG{idx}\x00"

        stashed = allowed_pattern.sub(_stash, text)
        # Убираем битые/неподдержанные <a href="..."> и <tg-emoji> (включая оборванные в конце строки '<tg-emoji emoji-id=')
        stashed = re.sub(r"</?(?:a|tg-emoji)\b[^>]*>", "", stashed, flags=re.IGNORECASE)
        stashed = re.sub(r"<(?:tg-emoji|a)\b[^>]*$", "", stashed, flags=re.IGNORECASE)
        # Оставшиеся угловые скобки (например, <int> в коде или обрывки битых тегов) безопасно экранируем
        stashed = re.sub(r"&(?!(?:lt|gt|amp|quot|#\d+);)", "&amp;", stashed)
        stashed = stashed.replace("<", "&lt;").replace(">", "&gt;")

        for idx, tag in enumerate(preserved):
            stashed = stashed.replace(f"\x00TAG{idx}\x00", tag)

        balanced = cls.balance_telegram_html(stashed, strip_tg_links=True)
        balanced = re.sub(r"\n{3,}", "\n\n", balanced)
        return balanced.strip()
