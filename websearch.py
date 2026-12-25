"""Веб-поиск для бота: ищет ответы про Majestic RP Orlando в интернете.

Используется как дополнение к локальной базе правил: когда в базе точного ответа
нет (или вопрос явно просит поискать в интернете), бот спрашивает поисковики
(SearXNG → DuckDuckGo HTML → DuckDuckGo Lite → Bing) и присылает ссылки с описаниями.
"""

from __future__ import annotations

import base64
import html as _html
import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
}
_TIMEOUT = 6.0
_CACHE_TTL = 900.0
_CACHE: dict[str, tuple[float, list["WebResult"]]] = {}

# «Majestic»/«Orlando» разные игроки пишут по-разному — все варианты считаем признаком
# того, что запрос уже про Majestic RP и бренд дописывать не нужно.
_SITE_WORDS = ("majestic", "маджестик", "мейджестик", "меджестик", "орландо", "orlando")
# Слова-просьбы в начале вопроса («погугли…», «найди…»), которые только портят запрос.
_CLEAN_PREFIXES = (
    "пожалуйста", "пожалуй", "помоги", "подскажи", "можешь", "не мог бы",
    "погугли", "загугли", "найди", "поищи", "глянь", "посмотри",
    "в интернете", "в гугле", "в google", "в сети", "онлайн", "мне",
)
# Публичные SearXNG-инстансы (отдают JSON с результатами агрегаторов).
_SEARX_INSTANCES = (
    "https://searxng.world",
    "https://searx.be",
    "https://priv.au",
    "https://opnxng.com",
)


@dataclass
class WebResult:
    title: str
    url: str
    snippet: str


def build_query(question: str) -> str:
    q = " ".join(question.split())
    changed = True
    while changed and q:
        changed = False
        low = q.lower()
        for prefix in _CLEAN_PREFIXES:
            if low == prefix or low.startswith(prefix + " "):
                q = q[len(prefix):].strip(" ,:;—-")
                changed = True
                break
    low = q.lower()
    if any(word in low for word in _SITE_WORDS):
        return q
    return f"Majestic RP Orlando {q}".strip()


def _fetch(url: str, timeout: float = _TIMEOUT) -> str:
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return raw.decode("utf-8", "replace")


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment)
    return " ".join(_html.unescape(text).split())


def _unwrap(url: str) -> str:
    """Раскрывает редиректы поисковиков (DuckDuckGo /l/?uddg=…, Bing /ck/a?…)."""
    url = _html.unescape(url)
    if url.startswith("//"):
        url = "https:" + url
    if "uddg=" in url:
        match = re.search(r"[?&]uddg=([^&]+)", url)
        if match:
            return urllib.parse.unquote(match.group(1))
    if "bing.com/ck/a" in url:
        query = urllib.parse.urlparse(url).query
        u_value = urllib.parse.parse_qs(query).get("u", [""])[0]
        if u_value.startswith("a1"):
            payload = u_value[2:]
            payload += "=" * (-len(payload) % 4)
            try:
                return base64.urlsafe_b64decode(payload).decode("utf-8", "replace")
            except Exception:
                return url
    return url


def _searx(query: str) -> list[WebResult]:
    for base in _SEARX_INSTANCES:
        try:
            url = base + "/search?q=" + urllib.parse.quote(query) + "&format=json"
            data = json.loads(_fetch(url))
        except Exception:
            continue
        out: list[WebResult] = []
        for item in data.get("results") or []:
            url_ = str(item.get("url") or "")
            if not url_.startswith("http"):
                continue
            out.append(
                WebResult(
                    _strip_tags(str(item.get("title") or "")),
                    url_,
                    _strip_tags(str(item.get("content") or ""))[:600],
                )
            )
        if out:
            return out
    return []


def _ddg_html(query: str) -> list[WebResult]:
    html = _fetch("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query))
    anchors = list(re.finditer(r'<a\b[^>]*class="result__a"[^>]*>(.*?)</a>', html, re.S))
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', html, re.S)
    out: list[WebResult] = []
    for i, match in enumerate(anchors):
        href = re.search(r'href="([^"]+)"', match.group(0))
        if not href:
            continue
        url = _unwrap(href.group(1))
        if "duckduckgo.com/y.js" in url or "ad_domain=" in match.group(0):
            continue
        if not url.startswith("http"):
            continue
        snippet = _strip_tags(snippets[i]) if i < len(snippets) else ""
        out.append(WebResult(_strip_tags(match.group(1)), url, snippet[:600]))
    return out


def _ddg_lite(query: str) -> list[WebResult]:
    html = _fetch("https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote(query))
    anchors = list(
        re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*class=[\'"]result-link[\'"][^>]*>(.*?)</a>', html, re.S)
    )
    snippets = re.findall(r"<td[^>]*class=['\"]result-snippet['\"][^>]*>(.*?)</td>", html, re.S)
    out: list[WebResult] = []
    for i, match in enumerate(anchors):
        url = _unwrap(match.group(1))
        if not url.startswith("http"):
            continue
        snippet = _strip_tags(snippets[i]) if i < len(snippets) else ""
        out.append(WebResult(_strip_tags(match.group(2)), url, snippet[:600]))
    return out


def _bing(query: str) -> list[WebResult]:
    html = _fetch(
        "https://www.bing.com/search?q=" + urllib.parse.quote(query) + "&setlang=ru&cc=ru"
    )
    out: list[WebResult] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', html, re.S):
        head = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not head:
            continue
        url = _unwrap(head.group(1))
        if not url.startswith("http"):
            continue
        para = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        snippet = _strip_tags(para.group(1)) if para else ""
        out.append(WebResult(_strip_tags(head.group(2)), url, snippet[:600]))
    return out


def _rank(results: list[WebResult]) -> list[WebResult]:
    seen: set[str] = set()
    unique: list[WebResult] = []
    for item in results:
        key = item.url.split("#")[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    def score(item: WebResult) -> int:
        host = urllib.parse.urlparse(item.url).netloc.lower()
        text = (item.title + " " + item.snippet).lower()
        value = 0
        if "majestic" in host:
            value += 3
        if any(word in text for word in _SITE_WORDS):
            value += 2
        if host.endswith(".ru") or host.endswith(".рф"):
            value += 1
        return value

    ordered = sorted(enumerate(unique), key=lambda pair: (-score(pair[1]), pair[0]))
    return [item for _, item in ordered]


def _mentions_site(results: list[WebResult]) -> bool:
    """Есть ли в верхнем результате признаки Majestic RP (иначе поисковик отдал мусор)."""
    if not results:
        return False
    top = results[0]
    host = urllib.parse.urlparse(top.url).netloc.lower()
    if "majestic" in host:
        return True
    text = (top.title + " " + top.snippet).lower()
    return any(word in text for word in _SITE_WORDS)


def search_web(question: str, limit: int = 3) -> list[WebResult]:
    """Ищет question в интернете (с припиской «Majestic RP Orlando»). Возвращает ссылки."""
    query = build_query(question)
    if not query:
        return []
    now = time.time()
    cached = _CACHE.get(query)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1][:limit]
    best: list[WebResult] = []
    for engine in (_searx, _ddg_html, _ddg_lite, _bing):
        try:
            raw = engine(query)
        except Exception:
            raw = []
        if not raw:
            continue
        ranked = _rank(raw)
        if _mentions_site(ranked):
            best = ranked
            break
        if not best:
            best = ranked
    results = best
    _CACHE[query] = (now, results)
    if len(_CACHE) > 200:
        oldest = sorted(_CACHE.items(), key=lambda kv: kv[1][0])[:50]
        for key, _ in oldest:
            _CACHE.pop(key, None)
    return results[:limit]
