from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import logging
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import aiohttp
from PIL import Image

from app.config import MEDIA_DIR

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

SOURCE_TYPE_ICONS: dict[str, str] = {
    "telegram": "📢",
    "rss": "📰",
    "reddit": "🟠",
    "hackernews": "🟧",
    "github": "🐙",
    "hf_papers": "🤗",
    "bluesky": "🦋",
    "twitter": "🐦",
    "manual_url": "🔗",
}

_TRACKING_PARAMS_RE = re.compile(
    r"^(?:utm_|ref$|fbclid$|gclid$|yclid$|si$|s$|t$|feature$|mc_cid$|mc_eid$|igshid$)",
    flags=re.IGNORECASE,
)


def normalize_url(url: str) -> str:
    """Нормализует URL для дедупликации (убирает utm/ref, www, фрагменты и лишние слэши)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw.lower().rstrip("/")
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = parsed.path.rstrip("/") or "/"
        kept_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not _TRACKING_PARAMS_RE.match(k)
        ]
        kept_qs.sort()
        query = urlencode(kept_qs)
        cleaned = urlunparse(("https", netloc, path, "", query, ""))
        return cleaned
    except Exception:
        return raw.lower().rstrip("/")


def compute_image_dhash(image_path: str | Path | None) -> str | None:
    """
    Вычисляет 64-битный перцептивный dHash изображения.
    Отбрасывает плоские/чёрные кадры (<6 или >58 единичных бит), чтобы не было ложных дублей.
    """
    if not image_path or not Path(image_path).exists():
        return None
    try:
        with Image.open(image_path) as img:
            gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(gray.getdata())
            bits = 0
            for row in range(8):
                row_start = row * 9
                for col in range(8):
                    bits = (bits << 1) | (
                        1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0
                    )
            ones = bits.bit_count()
            if ones < 6 or ones > 58:
                return None
            return f"{bits:016x}"
    except Exception:
        return None


@dataclass
class RawItem:
    """Единая структура входящего материала из любого источника (Web / RSS / Reddit / HN / GH / X / URL)."""

    source_type: str
    source_title: str
    item_id: str
    url: str
    title: str
    text: str
    image_urls: list[str] = field(default_factory=list)
    engagement: int = 0
    web_source_id: int = 0
    published_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    needs_article_fetch: bool = False
    extra_meta: dict[str, Any] = field(default_factory=dict)


async def download_web_images(
    image_urls: list[str],
    prefix: str = "web",
    max_images: int = 2,
) -> tuple[list[dict[str, str]], list[str]]:
    """
    Скачивает валидные обложки/картинки (не мелкие иконки/пиксели),
    конвертирует в JPEG в MEDIA_DIR и возвращает (media_items, dhashes).
    """
    if not image_urls:
        return [], []

    media_items: list[dict[str, str]] = []
    hashes: list[str] = []
    seen_urls: set[str] = set()

    timeout = aiohttp.ClientTimeout(total=15.0, connect=7.0)
    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout) as session:
        for raw_url in image_urls:
            if len(media_items) >= max_images:
                break
            url = (raw_url or "").strip()
            if not url or not url.startswith(("http://", "https://")) or url in seen_urls:
                continue
            seen_urls.add(url)
            low = url.lower()
            if any(bad in low for bad in (".svg", "favicon", "avatar", "sprite", "1x1", "emoji", "badge")):
                continue
            try:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        continue
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if ctype and "image/" not in ctype and "octet-stream" not in ctype:
                        continue
                    data = await resp.read()
                    if len(data) < 6_000 or len(data) > 12 * 1024 * 1024:
                        continue

                # Проверяем dHash ДО сохранения в список — исключаем дубликаты одной и той же картинки с разных CDN!
                uid = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
                out_path = MEDIA_DIR / f"{prefix}_{uid}.jpg"
                with Image.open(io.BytesIO(data)) as img:
                    w, h = img.size
                    if w < 220 or h < 140:
                        continue
                    # Отбрасываем слишком узкие рекламные баннеры (например 1200x80)
                    ratio = max(w / max(h, 1), h / max(w, 1))
                    if ratio > 4.2:
                        continue
                    rgb = img.convert("RGB")
                    if max(w, h) > 1920:
                        rgb.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
                    rgb.save(out_path, format="JPEG", quality=88, optimize=True)

                dh = compute_image_dhash(out_path)
                is_visual_dup = False
                if dh:
                    for existing_h in hashes:
                        try:
                            if (int(dh, 16) ^ int(existing_h, 16)).bit_count() <= 8:
                                is_visual_dup = True
                                break
                        except Exception:
                            pass
                if is_visual_dup:
                    try:
                        out_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue

                media_items.append({"path": str(out_path), "type": "photo"})
                if dh:
                    hashes.append(dh)
            except Exception as exc:
                logger.debug("Не удалось скачать веб-картинку %s: %s", url[:80], exc)

    return media_items, hashes
