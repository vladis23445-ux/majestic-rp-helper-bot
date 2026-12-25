"""Маджестик Вики (wiki.majestic-rp.ru): поиск статей/предметов и картинки с них.

Используется ботом, чтобы на вопросы вида «карта маджестика», «покажи автосалон»,
«фото машины» присылать картинку с вики. Карта мира собирается из тайлов вики
(как в её интерактивной карте) и кешируется в data/wiki_cache.
"""

from __future__ import annotations

import io
import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

try:
    from PIL import Image
except Exception:  # Pillow может отсутствовать — тогда картинки просто не готовим
    Image = None

WIKI_SITE = "https://wiki.majestic-rp.ru"
WIKI_API = WIKI_SITE + "/api"
WIKI_MAP_PAGE = WIKI_SITE + "/ru/map"
_MAP_TILE = "https://cdn.majestic-files.net/public/master/wiki/map/black/{z}/{x}/{y}.png"
_MAP_Z = 3
_MAP_X = range(2, 7)
_MAP_Y = range(1, 8)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Referer": WIKI_SITE + "/",
}


def _data_dir() -> Path:
    env = os.getenv("BOT_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if os.name != "nt" and Path("/data").is_dir():
        return Path("/data")
    return Path(__file__).resolve().parent / "data"


CACHE_DIR = _data_dir() / "wiki_cache"
_MAP_IMAGE_FILE = CACHE_DIR / "map_z3.png"


@dataclass
class WikiPhoto:
    title: str
    page_url: str
    image_url: str = ""
    snippet: str = ""
    is_map: bool = False


def _fetch(url: str, timeout: float = 10.0) -> bytes | None:
    try:
        request = urllib.request.Request(url, headers=_HEADERS)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except Exception:
        return None


def _clean_text(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", text or "").split())


# Служебные слова вопроса, которые не нужны поиску по вики («покажи», «фото», «маджестик»…).
_QUESTION_RE = re.compile(
    r"\b(?:покажи|покажите|показать|можно|пожалуйста|мне|найди|найти|что|такое|это|как|выглядит|"
    r"фото|фотку|фотка|фотографи\w*|картинк\w*|скриншот\w*|скрин\w*|из|в|на|по|про|о|от|у|с|со|"
    r"majestic|rp|маджестик\w*|маж|орландо|orlando|вики|wiki|рп|гта|gta5?|gta)\b",
    re.IGNORECASE,
)


def clean_query(question: str) -> str:
    q = _QUESTION_RE.sub(" ", " ".join(question.split()).lower())
    q = re.sub(r"[^\w\s\-]", " ", q)
    return " ".join(q.split())


_MAP_RE = re.compile(r"\b(?:карта|карту|карты|карте|картой|картах|карт|map|мапа|мапу)\b", re.IGNORECASE)


def _is_map_query(question: str) -> bool:
    low = question.lower()
    if re.search(r"вза|айрдроп|airdrop|зон[аыуе]\b", low):
        return False
    return bool(_MAP_RE.search(low))


def _variants(word: str) -> list[str]:
    """Простые словоформы слова (поиск вики не понимает морфологию: «автосалона» → «автосалон»)."""
    if len(word) < 4:
        return []
    out: list[str] = []
    for cut in (1, 2, 3):
        base = word[:-cut]
        if len(base) < 3:
            continue
        for ending in ("", "а", "я", "ы", "и"):
            candidate = base + ending
            if candidate != word and candidate not in out:
                out.append(candidate)
    return out


def _query_variants(clean: str) -> list[str]:
    words = clean.split()
    candidates = [clean]
    if len(words) == 1:
        candidates += _variants(words[0])
    else:
        for variant in _variants(words[-1]):
            candidates.append(" ".join(words[:-1] + [variant]))
        for variant in _variants(words[0]):
            candidates.append(" ".join([variant] + words[1:]))
    seen: list[str] = []
    for candidate in candidates:
        candidate = candidate.strip()
        if candidate and candidate not in seen:
            seen.append(candidate)
    return seen[:7]


def _api_search(query: str) -> dict:
    raw = _fetch(WIKI_API + "/search?search=" + urllib.parse.quote(query), timeout=10.0)
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    if not any(isinstance(value, list) and value for value in data.values()):
        return {}
    return data


def _photos_from_data(data: dict, limit: int) -> list[WikiPhoto]:
    photos: list[WikiPhoto] = []
    for post in data.get("post") or []:
        slug = str(post.get("slug") or "").strip()
        title = _clean_text(str(post.get("title") or "")) or slug
        image_url = str(post.get("previewUrl") or "").strip()
        if not title or not image_url:
            continue
        page_url = f"{WIKI_SITE}/ru/posts/{slug}" if slug else WIKI_SITE
        snippet = _clean_text(str(post.get("plainText") or ""))[:220]
        photos.append(WikiPhoto(title=title, page_url=page_url, image_url=image_url, snippet=snippet))
    for item in data.get("item") or []:
        name = _clean_text(str(item.get("name") or ""))
        image_url = str(item.get("imageUrl") or "").strip()
        item_id = item.get("id") or item.get("gameId")
        if not name or not image_url:
            continue
        page_url = f"{WIKI_SITE}/ru/items/{item_id}" if item_id else WIKI_SITE
        snippet = _clean_text(str(item.get("typeName") or ""))
        photos.append(WikiPhoto(title=name, page_url=page_url, image_url=image_url, snippet=snippet))
    return photos[:limit]


def _post_og_image(slug: str) -> str:
    raw = _fetch(f"{WIKI_SITE}/ru/posts/{slug}", timeout=12.0)
    if not raw:
        return ""
    html = raw.decode("utf-8", "replace")
    match = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html) or re.search(
        r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', html
    )
    if match and not match.group(1).endswith("/og.png"):
        return match.group(1)
    # У поста нет превью — берём первую картинку из содержимого страницы.
    content_img = re.search(
        r"https://cdn\.majestic-files\.net/public/master/wiki/uploads/[A-Za-z0-9_/.\-]+\.(?:webp|png|jpe?g)",
        html,
    )
    return content_img.group(0) if content_img else ""


def _relevant(photo: WikiPhoto, clean: str) -> bool:
    """Отсекает случайные статьи вики: слово из запроса должно встречаться в названии/описании."""
    words = [w for w in clean.split() if len(w) >= 3]
    if not words:
        return True
    text = (photo.title + " " + photo.snippet).lower()
    for word in words:
        prefix = word[: max(3, len(word) - 2)]
        if prefix in text:
            return True
    return False


def find_photos(question: str, limit: int = 2) -> list[WikiPhoto]:
    """Ищет по вопросу статьи/предметы Маджестик Вики с картинками. Для «карты» возвращает карту мира."""
    low = question.lower()
    clean = clean_query(question)
    if _is_map_query(low):
        return [
            WikiPhoto(
                title="Карта Majestic RP — все локации",
                page_url=WIKI_MAP_PAGE,
                snippet="Карта мира со всеми локациями — Маджестик Вики. Интерактивная версия: wiki.majestic-rp.ru/ru/map",
                is_map=True,
            )
        ]
    if not clean:
        return []
    data: dict = {}
    for candidate in _query_variants(clean):
        data = _api_search(candidate)
        if data:
            break
    photos = [p for p in _photos_from_data(data, limit * 3) if _relevant(p, clean)]
    if not photos:
        for post in (data.get("post") or [])[:limit * 3]:
            slug = str(post.get("slug") or "").strip()
            if not slug:
                continue
            candidate = WikiPhoto(
                title=_clean_text(str(post.get("title") or slug)),
                page_url=f"{WIKI_SITE}/ru/posts/{slug}",
                snippet=_clean_text(str(post.get("plainText") or ""))[:220],
            )
            if not _relevant(candidate, clean):
                continue
            image_url = _post_og_image(slug)
            if image_url:
                candidate.image_url = image_url
                photos.append(candidate)
    return photos[:limit]


def _map_image() -> bytes | None:
    """Собирает карту мира из тайлов вики (как в интерактивной карте) и кеширует PNG."""
    if _MAP_IMAGE_FILE.exists() and _MAP_IMAGE_FILE.stat().st_size > 5000:
        try:
            return _MAP_IMAGE_FILE.read_bytes()
        except OSError:
            pass
    if Image is None:
        return None
    tiles: dict[tuple[int, int], "Image.Image"] = {}
    for x in _MAP_X:
        for y in _MAP_Y:
            raw = _fetch(_MAP_TILE.format(z=_MAP_Z, x=x, y=y), timeout=8.0)
            if not raw or len(raw) < 500:
                continue
            try:
                tiles[(x, y)] = Image.open(io.BytesIO(raw)).convert("RGBA")
            except Exception:
                continue
    if not tiles:
        return None
    min_x, max_x = min(k[0] for k in tiles), max(k[0] for k in tiles)
    min_y, max_y = min(k[1] for k in tiles), max(k[1] for k in tiles)
    canvas = Image.new("RGB", ((max_x - min_x + 1) * 256, (max_y - min_y + 1) * 256), (20, 20, 24))
    for (x, y), tile in tiles.items():
        canvas.paste(tile, ((x - min_x) * 256, (y - min_y) * 256), tile)
    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    data = out.getvalue()
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _MAP_IMAGE_FILE.write_bytes(data)
    except OSError:
        pass
    return data


def get_image_bytes(photo: WikiPhoto) -> bytes | None:
    if photo.is_map:
        return _map_image()
    if not photo.image_url:
        return None
    return _fetch(photo.image_url, timeout=12.0)


def prepare_for_discord(data: bytes | None, max_width: int = 1600) -> tuple[bytes, str] | None:
    """Переводит картинку (webp и др.) в JPEG, который Discord показывает в эмбеде."""
    if not data or Image is None:
        return None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:
        return None
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (24, 24, 24))
        background.paste(rgba, mask=rgba.split()[-1])
        image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")
    if image.width > max_width:
        height = max(1, int(image.height * max_width / image.width))
        image = image.resize((max_width, height), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=86)
    return out.getvalue(), "jpg"
