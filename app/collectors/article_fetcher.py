import asyncio
from dataclasses import dataclass, field
import logging
import re
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
import trafilatura

from app.collectors.base import DEFAULT_HEADERS, normalize_url

logger = logging.getLogger(__name__)


@dataclass
class ArticleData:
    url: str
    title: str = ""
    text: str = ""
    image_urls: list[str] = field(default_factory=list)
    source_label: str = ""
    kind: str = "article"  # article | github | youtube | arxiv | tweet


class ArticleFetcher:
    """
    Умный извлекатель чистого текста и обложек по любой внешней ссылке:
    - Веб-статьи и AI-блоги (trafilatura + BeautifulSoup + og:image)
    - GitHub-репозитории (GitHub REST API: описание, звёзды, язык, README + opengraph карточка)
    - YouTube-видео (oEmbed заголовок + транскрипт ролика + превью)
    - X / Twitter посты (публичные метаданные fxtwitter / oembed)
    - ArXiv / Hugging Face научные статьи (аннотация + заголовок)
    """

    @staticmethod
    def _extract_youtube_id(url: str) -> str | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.").removeprefix("m.")
        if host == "youtu.be":
            vid = parsed.path.strip("/").split("/")[0]
            return vid if len(vid) >= 8 else None
        if host in ("youtube.com", "youtube-nocookie.com"):
            if parsed.path == "/watch":
                qs = parse_qs(parsed.query)
                v = qs.get("v", [""])[0]
                return v if len(v) >= 8 else None
            m = re.match(r"^/(?:shorts|live|embed)/([a-zA-Z0-9_-]{8,15})", parsed.path)
            if m:
                return m.group(1)
        return None

    @staticmethod
    def _extract_github_repo(url: str) -> tuple[str, str] | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        if host != "github.com":
            return None
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 2 and parts[0] not in (
            "topics", "trending", "explore", "marketplace", "settings", "orgs", "search"
        ):
            owner, repo = parts[0], parts[1].removesuffix(".git")
            return owner, repo
        return None

    @staticmethod
    def _extract_tweet_ref(url: str) -> tuple[str, str] | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.").removeprefix("mobile.")
        if host not in ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com"):
            return None
        m = re.match(r"^/([A-Za-z0-9_]{1,25})/status/(\d+)", parsed.path)
        if m:
            return m.group(1), m.group(2)
        return None

    @classmethod
    async def fetch(cls, url: str) -> ArticleData:
        clean_url = (url or "").strip()
        if not clean_url.startswith(("http://", "https://")):
            clean_url = "https://" + clean_url

        # 1. GitHub repository
        gh = cls._extract_github_repo(clean_url)
        if gh:
            return await cls._fetch_github(clean_url, gh[0], gh[1])

        # 2. YouTube video
        yt_id = cls._extract_youtube_id(clean_url)
        if yt_id:
            return await cls._fetch_youtube(clean_url, yt_id)

        # 3. X / Twitter post
        tw = cls._extract_tweet_ref(clean_url)
        if tw:
            return await cls._fetch_tweet(clean_url, tw[0], tw[1])

        # 4. General web article / blog / ArXiv
        return await cls._fetch_web_article(clean_url)

    @classmethod
    async def _fetch_github(cls, url: str, owner: str, repo: str) -> ArticleData:
        api_headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/vnd.github+json",
        }
        title = f"GitHub: {owner}/{repo}"
        og_img = f"https://opengraph.githubassets.com/1/{owner}/{repo}"
        lines: list[str] = [f"GitHub репозиторий: {owner}/{repo}", f"Ссылка: https://github.com/{owner}/{repo}"]

        timeout = aiohttp.ClientTimeout(total=14.0, connect=6.0)
        async with aiohttp.ClientSession(headers=api_headers, timeout=timeout) as session:
            try:
                async with session.get(f"https://api.github.com/repos/{owner}/{repo}") as resp:
                    if resp.status == 200:
                        info = await resp.json()
                        stars = info.get("stargazers_count", 0)
                        forks = info.get("forks_count", 0)
                        lang = info.get("language") or ""
                        desc = (info.get("description") or "").strip()
                        topics = info.get("topics") or []
                        homepage = (info.get("homepage") or "").strip()
                        title = f"{owner}/{repo}" + (f" — {desc[:90]}" if desc else "")
                        if desc:
                            lines.append(f"Описание: {desc}")
                        stats_parts = [f"⭐ {stars:,} звёзд", f"🍴 {forks:,} форков"]
                        if lang:
                            stats_parts.append(f"Язык: {lang}")
                        lines.append("Статистика: " + " | ".join(stats_parts))
                        if topics:
                            lines.append("Теги: " + ", ".join(topics[:8]))
                        if homepage and homepage.startswith("http"):
                            lines.append(f"Сайт проекта: {homepage}")
            except Exception as exc:
                logger.debug("GitHub repo API fallback для %s/%s: %s", owner, repo, exc)

            # Читаем README (сырой markdown)
            try:
                readme_headers = {**api_headers, "Accept": "application/vnd.github.raw+json"}
                async with session.get(f"https://api.github.com/repos/{owner}/{repo}/readme", headers=readme_headers) as r_resp:
                    if r_resp.status == 200:
                        raw_md = await r_resp.text()
                        # Убираем HTML-бейджи и лишний markdown-мусор
                        cleaned_md = re.sub(r"<[^>]+>", " ", raw_md)
                        cleaned_md = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", cleaned_md)
                        cleaned_md = re.sub(r"\n{3,}", "\n\n", cleaned_md).strip()
                        if cleaned_md:
                            lines.append("\nФрагмент README:\n" + cleaned_md[:4500])
            except Exception:
                pass

        return ArticleData(
            url=f"https://github.com/{owner}/{repo}",
            title=title,
            text="\n".join(lines),
            image_urls=[og_img],
            source_label="GitHub",
            kind="github",
        )

    @classmethod
    async def _fetch_youtube(cls, url: str, video_id: str) -> ArticleData:
        title = f"YouTube видео ({video_id})"
        author = ""
        thumb_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        canonical = f"https://www.youtube.com/watch?v={video_id}"

        timeout = aiohttp.ClientTimeout(total=12.0, connect=6.0)
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            try:
                oembed_url = f"https://www.youtube.com/oembed?url={canonical}&format=json"
                async with session.get(oembed_url) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        title = data.get("title") or title
                        author = data.get("author_name") or ""
                        if data.get("thumbnail_url"):
                            thumb_url = data["thumbnail_url"]
            except Exception:
                pass

        # Пробуем вытащить транскрипт через youtube-transcript-api (в потоке, чтобы не блокировать loop)
        transcript_text = ""
        try:
            def _load_transcript() -> str:
                from youtube_transcript_api import YouTubeTranscriptApi

                api = YouTubeTranscriptApi()
                if hasattr(api, "fetch"):
                    fetched = api.fetch(video_id, languages=["ru", "en", "en-US"])
                    return " ".join(getattr(sn, "text", "") for sn in fetched)
                # Совместимость со старым API
                chunks = YouTubeTranscriptApi.get_transcript(video_id, languages=["ru", "en"])
                return " ".join(c.get("text", "") for c in chunks)

            transcript_text = await asyncio.to_thread(_load_transcript)
            transcript_text = re.sub(r"\s+", " ", transcript_text).strip()
        except Exception as exc:
            logger.debug("Транскрипт YouTube %s недоступен: %s", video_id, exc)

        parts = [f"YouTube видео: {title}"]
        if author:
            parts.append(f"Автор: {author}")
        parts.append(f"Ссылка: {canonical}")
        if transcript_text:
            parts.append("\nТранскрипт (выдержка):\n" + transcript_text[:5500])
        else:
            parts.append("\n(Субтитры недоступны — суммаризируйте по заголовку и контексту.)")

        return ArticleData(
            url=canonical,
            title=title,
            text="\n".join(parts),
            image_urls=[thumb_url],
            source_label=f"YouTube · {author}" if author else "YouTube",
            kind="youtube",
        )

    @classmethod
    async def _fetch_tweet(cls, url: str, user: str, tweet_id: str) -> ArticleData:
        canonical = f"https://x.com/{user}/status/{tweet_id}"
        timeout = aiohttp.ClientTimeout(total=12.0, connect=6.0)
        text_parts: list[str] = []
        image_urls: list[str] = []
        title = f"X @{user}"

        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
            # 1. Публичный API метаданных fxtwitter (официальный JSON-формат превью без авторизации)
            try:
                async with session.get(f"https://api.fxtwitter.com/{user}/status/{tweet_id}") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        tw = data.get("tweet") or {}
                        author_name = (tw.get("author") or {}).get("name") or user
                        tw_text = (tw.get("text") or "").strip()
                        likes = tw.get("likes", 0)
                        reposts = tw.get("retweets", 0)
                        title = f"X: {author_name} (@{user})"
                        if tw_text:
                            text_parts.append(f"Пост {author_name} (@{user}) в X (Twitter):\n{tw_text}")
                        if likes or reposts:
                            text_parts.append(f"Метрики: ❤️ {likes:,} лайков | 🔁 {reposts:,} репостов")
                        # Извлекаем фото из медиа твита
                        media = tw.get("media") or {}
                        for photo in (media.get("photos") or [])[:3]:
                            p_url = photo.get("url")
                            if p_url:
                                image_urls.append(p_url)
                        # Если есть цитируемый твит — добавляем его контекст
                        quote = tw.get("quote") or {}
                        if quote.get("text"):
                            q_author = (quote.get("author") or {}).get("screen_name") or ""
                            text_parts.append(f"\nЦитата @{q_author}: {quote['text']}")
            except Exception as exc:
                logger.debug("fxtwitter fallback для %s: %s", canonical, exc)

            # 2. Резерв: официальный publish.twitter.com/oembed
            if not text_parts:
                try:
                    async with session.get(f"https://publish.twitter.com/oembed?url={canonical}") as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            raw_html = data.get("html") or ""
                            soup = BeautifulSoup(raw_html, "html.parser")
                            plain = soup.get_text(" ", strip=True)
                            if plain:
                                text_parts.append(plain)
                except Exception:
                    pass

        text_parts.append(f"Ссылка: {canonical}")
        return ArticleData(
            url=canonical,
            title=title,
            text="\n".join(text_parts),
            image_urls=image_urls,
            source_label=f"X (@{user})",
            kind="tweet",
        )

    @classmethod
    async def _fetch_web_article(cls, url: str) -> ArticleData:
        parsed_url = urlparse(url)
        domain = parsed_url.netloc.lower().removeprefix("www.")
        html_text = ""

        timeout = aiohttp.ClientTimeout(total=18.0, connect=8.0)
        try:
            async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status == 200:
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if "text/html" in ctype or "application/xhtml" in ctype or not ctype:
                            raw_bytes = await resp.content.read(2_500_000)
                            html_text = raw_bytes.decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning("Не удалось загрузить страницу %s: %s", url[:100], exc)

        if not html_text:
            return ArticleData(
                url=url,
                title=domain,
                text=f"Ссылка: {url}",
                source_label=domain,
                kind="article",
            )

        def _parse_html(raw_html: str, page_url: str) -> tuple[str, str, list[str]]:
            soup = BeautifulSoup(raw_html, "html.parser")
            title_val = ""
            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                title_val = str(og_title["content"]).strip()
            elif soup.title and soup.title.string:
                title_val = soup.title.string.strip()

            imgs: list[str] = []
            for attr_key, attr_val in (
                ("property", "og:image"),
                ("name", "twitter:image"),
                ("property", "og:image:secure_url"),
            ):
                tag = soup.find("meta", attrs={attr_key: attr_val})
                if tag and tag.get("content"):
                    img_u = urljoin(page_url, str(tag["content"]).strip())
                    if img_u not in imgs:
                        imgs.append(img_u)

            # Чистое извлечение основного текста статьи через trafilatura
            extracted = ""
            try:
                extracted = (
                    trafilatura.extract(
                        raw_html,
                        url=page_url,
                        include_comments=False,
                        include_tables=True,
                        no_fallback=False,
                    )
                    or ""
                ).strip()
            except Exception:
                extracted = ""

            # Резерв через BeautifulSoup (<article> или <p>)
            if len(extracted) < 120:
                meta_desc = soup.find("meta", attrs={"name": "description"}) or soup.find(
                    "meta", attrs={"property": "og:description"}
                )
                desc_str = str(meta_desc["content"]).strip() if meta_desc and meta_desc.get("content") else ""
                container = soup.find("article") or soup.find("main") or soup.body
                paras = [
                    p.get_text(" ", strip=True)
                    for p in (container.find_all("p") if container else [])
                    if len(p.get_text(" ", strip=True)) >= 40
                ]
                bs_text = "\n\n".join(paras[:18])
                extracted = "\n\n".join(x for x in (desc_str, bs_text) if x).strip()

            return title_val, extracted[:6500], imgs

        title, extracted_text, image_urls = await asyncio.to_thread(_parse_html, html_text, url)
        kind = "arxiv" if "arxiv.org" in domain else "article"
        body_parts = []
        if title:
            body_parts.append(f"Заголовок: {title}")
        body_parts.append(f"Источник: {domain} ({normalize_url(url)})")
        if extracted_text:
            body_parts.append("\nТекст материала:\n" + extracted_text)

        return ArticleData(
            url=url,
            title=title or domain,
            text="\n".join(body_parts),
            image_urls=image_urls,
            source_label=domain,
            kind=kind,
        )
