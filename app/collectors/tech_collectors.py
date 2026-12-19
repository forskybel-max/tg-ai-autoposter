from datetime import datetime, timedelta, timezone
import logging
import re

import aiohttp
from bs4 import BeautifulSoup

from app.collectors.base import DEFAULT_HEADERS, RawItem, normalize_url

logger = logging.getLogger(__name__)

_AI_TECH_KEYWORDS_RE = re.compile(
    r"\b("
    r"ai|llm|gpt|claude|gemini|deepseek|qwen|llama|mistral|openai|anthropic|deepmind|grok|"
    r"cursor|windsurf|copilot|vibe\s*cod|coding\s*agent|agentic|mcp|model\s*context\s*protocol|"
    r"neural|transformer|diffusion|rag|fine-?tun|lora|vllm|ollama|gguf|hugging\s*face|"
    r"inference|reasoning|benchmark|open-?weights|multimodal|whisper|sora|veo|midjourney|"
    r"langchain|langgraph|autogen|crewai|devin|aider|cline|codex|sonnet|opus"
    r")\b",
    flags=re.IGNORECASE,
)


async def fetch_hackernews_items(
    source_title: str,
    web_source_id: int,
    min_score: int = 120,
    max_items: int = 6,
) -> list[RawItem]:
    """Опрашивает Algolia Hacker News API (свежие топовые AI / Dev / Vibe Coding истории)."""
    since_ts = int((datetime.now(timezone.utc) - timedelta(hours=36)).timestamp())
    api_url = (
        "https://hn.algolia.com/api/v1/search_by_date"
        f"?tags=story&numericFilters=points>={max(30, min_score)},created_at_i>{since_ts}&hitsPerPage=40"
    )
    timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)
    try:
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            async with session.get(api_url) as resp:
                if resp.status != 200:
                    logger.warning("HN Algolia HTTP %d", resp.status)
                    return []
                data = await resp.json()
    except Exception as exc:
        logger.warning("Ошибка опроса Hacker News: %s", exc)
        return []

    items: list[RawItem] = []
    for hit in data.get("hits") or []:
        if len(items) >= max_items:
            break
        title = (hit.get("title") or "").strip()
        story_url = (hit.get("url") or "").strip()
        story_text = (hit.get("story_text") or "").strip()
        points = int(hit.get("points") or 0)
        comments = int(hit.get("num_comments") or 0)
        oid = str(hit.get("objectID") or "")
        hn_link = f"https://news.ycombinator.com/item?id={oid}" if oid else ""

        # Первичный keyword-фильтр по AI / LLM / DevTools, чтобы не тратить ИИ на оффтоп HN
        if not _AI_TECH_KEYWORDS_RE.search(f"{title} {story_text[:400]}"):
            continue

        primary_url = story_url or hn_link
        if not primary_url:
            continue

        body = f"Hacker News (🔥 {points} points, 💬 {comments} комментариев)\nЗаголовок: {title}"
        if story_text:
            body += f"\n\n{story_text[:3000]}"
        if hn_link and hn_link != primary_url:
            body += f"\n\nОбсуждение на HN: {hn_link}"

        items.append(
            RawItem(
                source_type="hackernews",
                source_title=source_title,
                item_id=normalize_url(primary_url),
                url=primary_url,
                title=title,
                text=body,
                image_urls=[],
                engagement=points,
                web_source_id=web_source_id,
                needs_article_fetch=bool(story_url.startswith("http")),
            )
        )
    return items


async def fetch_github_trending_items(
    source_title: str,
    web_source_id: int,
    since: str = "daily",
    min_score: int = 80,
    max_items: int = 5,
) -> list[RawItem]:
    """
    Собирает трендовые AI / Vibe Coding репозитории с GitHub Trending.
    Автоматически прикрепляет карточку opengraph.githubassets.com и помечает для загрузки README!
    """
    period = since.strip().lower() if since.strip().lower() in ("daily", "weekly", "monthly") else "daily"
    url = f"https://github.com/trending?since={period}"
    timeout = aiohttp.ClientTimeout(total=18.0, connect=8.0)
    html_text = ""
    try:
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    html_text = await resp.text()
    except Exception as exc:
        logger.warning("Ошибка загрузки GitHub Trending: %s", exc)
        return []

    if not html_text:
        return []

    soup = BeautifulSoup(html_text, "html.parser")
    items: list[RawItem] = []

    for art in soup.select("article.Box-row"):
        if len(items) >= max_items:
            break
        h2_a = art.select_one("h2 a")
        if not h2_a or not h2_a.get("href"):
            continue
        repo_path = h2_a["href"].strip().strip("/")
        if "/" not in repo_path:
            continue
        owner, repo = repo_path.split("/", 1)
        desc_el = art.select_one("p")
        desc = desc_el.get_text(" ", strip=True) if desc_el else ""
        lang_el = art.select_one('[itemprop="programmingLanguage"]')
        lang = lang_el.get_text(strip=True) if lang_el else ""

        # Извлекаем прирост звёзд за день
        stars_today = 0
        stars_span = art.select_one("span.d-inline-block.float-sm-right")
        if stars_span:
            m = re.search(r"([\d,]+)\s+stars", stars_span.get_text(" ", strip=True), flags=re.IGNORECASE)
            if m:
                stars_today = int(m.group(1).replace(",", ""))

        if stars_today < min_score:
            continue
        # Оставляем проекты, релевантные ИИ / LLM / агентам / разработке
        if not _AI_TECH_KEYWORDS_RE.search(f"{owner}/{repo} {desc}"):
            continue

        repo_url = f"https://github.com/{owner}/{repo}"
        og_img = f"https://opengraph.githubassets.com/1/{owner}/{repo}"
        body = (
            f"GitHub Trending ({period}): {owner}/{repo}\n"
            f"Прирост: ⭐ +{stars_today:,} звёзд за период | Язык: {lang or 'N/A'}\n"
            f"Описание: {desc}"
        )
        items.append(
            RawItem(
                source_type="github",
                source_title=source_title,
                item_id=normalize_url(repo_url),
                url=repo_url,
                title=f"{owner}/{repo}: {desc[:90]}" if desc else f"{owner}/{repo}",
                text=body,
                image_urls=[og_img],
                engagement=stars_today,
                web_source_id=web_source_id,
                needs_article_fetch=True,  # ArticleFetcher подгрузит README и полную статистику
            )
        )
    return items


async def fetch_hf_papers_items(
    source_title: str,
    web_source_id: int,
    min_score: int = 25,
    max_items: int = 5,
) -> list[RawItem]:
    """Собирает топовые научные работы дня с Hugging Face Daily Papers (официальный бесплатный API)."""
    api_url = "https://huggingface.co/api/daily_papers"
    timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)
    try:
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            async with session.get(api_url) as resp:
                if resp.status != 200:
                    logger.warning("HF Daily Papers HTTP %d", resp.status)
                    return []
                data = await resp.json()
    except Exception as exc:
        logger.warning("Ошибка опроса Hugging Face Daily Papers: %s", exc)
        return []

    if not isinstance(data, list):
        return []

    # Сортируем по количеству апвоутов
    sorted_papers = sorted(
        data,
        key=lambda x: int(((x.get("paper") or {}).get("upvotes")) or 0),
        reverse=True,
    )

    items: list[RawItem] = []
    for entry in sorted_papers:
        if len(items) >= max_items:
            break
        paper = entry.get("paper") or {}
        upvotes = int(paper.get("upvotes") or 0)
        if upvotes < min_score:
            continue
        paper_id = str(paper.get("id") or "").strip()
        title = str(paper.get("title") or entry.get("title") or "").strip()
        summary = str(paper.get("summary") or entry.get("summary") or "").strip()
        ai_summary = str(paper.get("ai_summary") or "").strip()
        thumb = str(entry.get("thumbnail") or "").strip()
        gh_repo = str(paper.get("githubRepo") or "").strip()

        if not paper_id or not title:
            continue

        hf_url = f"https://huggingface.co/papers/{paper_id}"
        arxiv_url = f"https://arxiv.org/abs/{paper_id}"

        parts = [
            f"Hugging Face Daily Paper (⬆️ {upvotes} upvotes)",
            f"Название: {title}",
            f"Страница на HF: {hf_url}",
            f"ArXiv: {arxiv_url}",
        ]
        if gh_repo:
            parts.append(f"GitHub код: {gh_repo}")
        if ai_summary:
            parts.append(f"\nКраткая выжимка:\n{ai_summary}")
        if summary:
            parts.append(f"\nАннотация (Abstract):\n{summary[:3500]}")

        imgs = [thumb] if thumb.startswith("http") else []
        items.append(
            RawItem(
                source_type="hf_papers",
                source_title=source_title,
                item_id=normalize_url(hf_url),
                url=gh_repo if gh_repo.startswith("http") else hf_url,
                title=title,
                text="\n".join(parts),
                image_urls=imgs,
                engagement=upvotes,
                web_source_id=web_source_id,
                needs_article_fetch=False,
            )
        )
    return items
