import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_TOKEN_RE = re.compile(r"[а-яёa-z0-9]+", re.IGNORECASE)
_STOP = {
    "что", "как", "это", "если", "при", "для", "или", "его", "она", "они",
    "мне", "меня", "мой", "моя", "тебя", "тебе", "надо", "можно", "нельзя",
    "ли", "же", "бы", "по", "на", "за", "из", "от", "до", "не", "ни", "а",
    "и", "в", "во", "с", "со", "к", "ко", "у", "о", "об", "про", "чем",
    "кто", "где", "когда", "почему", "какой", "какая", "какие", "такое",
    "такой", "этот", "эта", "эти", "есть", "быть", "был", "была", "были",
    "делат", "делать", "сделать", "он", "она", "оно", "если", "могу",
    "может", "можно", "нужно", "такого", "этом", "этого", "свой", "свои",
    "кто", "что", "чтобы", "так", "там", "тут", "вот", "уже", "еще",
    "the", "and", "for", "with", "what", "how",
}
_ENDINGS = (
    "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "ой",
    "ей", "ий", "ый", "ая", "яя", "ое", "ее", "ые", "ие", "ую", "юю", "ом",
    "ем", "ах", "ях", "ов", "ев", "ей", "ию", "ия", "ие", "ью", "ов", "ам",
    "ям", "ов", "у", "ю", "а", "я", "о", "е", "ы", "и", "ь",
)
# Частые в правилах и вопросах семьи слов: «задерживать», «задержание» и
# «задержан» должны искаться как одно слово (иначе вопросы «как правильно
# задерживать» / «можно ли задерживать адвоката» находили случайные пункты).
_ROOT_PREFIXES = (
    "задерж", "оскорбл", "похищ", "похит", "ограб", "граб", "уби",
    "наказ", "наруш", "арест", "обыск", "допр", "оруж", "ранг",
)


def stem(token: str) -> str:
    base = token
    if len(token) > 5:
        for ending in _ENDINGS:
            if base.endswith(ending) and len(base) - len(ending) >= 3:
                base = base[: -len(ending)]
                break
    for root in _ROOT_PREFIXES:
        if base.startswith(root):
            return root
    return base


def tokenize(text: str) -> list[str]:
    text = text.lower().replace("ё", "е")
    result = []
    for raw in _TOKEN_RE.findall(text):
        if len(raw) < 2 or raw in _STOP:
            continue
        result.append(stem(raw))
    return result


def _load_synonyms() -> dict[str, list[str]]:
    path = Path(__file__).resolve().parent / "synonyms.json"
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, list[str]] = {}
    for key, values in raw.items():
        tokens = tokenize(key)
        if not tokens or not values:
            continue
        out.setdefault(tokens[0], []).extend(stem(v.lower()) for v in values)
    return out


SYNONYMS = _load_synonyms()
_EXPAND_WEIGHT = 0.6

_CODEX_PATTERNS = {
    "uk": (re.compile(r"(?<![а-яёa-z])ук(?![а-яёa-z])"), "уголовн"),
    "ak": (re.compile(r"(?<![а-яёa-z])ак(?![а-яёa-z])"), "административн"),
    "dk": (re.compile(r"(?<![а-яёa-z])дк(?![а-яёa-z])"), "дорожн"),
    "pk": (re.compile(r"(?<![а-яёa-z])пк(?![а-яёa-z])"), "процессуальн"),
    # Правила с форума (без кодексов): номера статей пересекаются с УК/АК/ДК/ПК,
    # поэтому по словам «гос», «похищение», «ограбление» уточняем раздел правил.
    "gos": (re.compile(r"(?<![а-яёa-z])гос(?![а-яёa-z])"), "государственн"),
    "rob": (
        re.compile(r"похищ|похитит|заложник|выкуп|ограбл|грабеж|грабител"),
        "",
    ),
    # Закон об оружии и устав LSPD — отдельные документы со своей нумерацией.
    "oz": (re.compile(r"(?<![а-яёa-z])оруж|боеприпас"), "оруж"),
    "lspd": (re.compile(r"(?<![а-яёa-z])(?:lspd|лспд)(?![а-яёa-z])"), "устав"),
}
_ARTICLE_NUM_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+){0,3})")
_CODEX_ORDER = ("uk", "ak", "dk", "pk", "gos", "rob", "oz", "lspd")


def detect_codexes(query: str) -> list[str]:
    q = query.lower().replace("ё", "е")
    found = []
    for code, (short_re, stem) in _CODEX_PATTERNS.items():
        if short_re.search(q) or (stem and stem in q):
            found.append(code)
    return found


@dataclass
class Rule:
    id: str
    title: str
    url: str
    text: str

    @property
    def tokens(self) -> list[str]:
        return tokenize(self.title) * 3 + tokenize(self.text)


class Index:
    def __init__(self, rules: list[Rule]):
        self.rules = rules
        self._by_id = {rule.id: rule for rule in rules}
        self._doc_tokens = [rule.tokens for rule in rules]
        self._doc_freq: Counter[str] = Counter()
        self._docs: list[Counter[str]] = []
        for tokens in self._doc_tokens:
            counts = Counter(tokens)
            self._docs.append(counts)
            self._doc_freq.update(counts.keys())
        self._avg_len = (
            sum(len(t) for t in self._doc_tokens) / len(self._doc_tokens)
            if self._doc_tokens else 1.0
        ) or 1.0

    def _query_terms(self, query: str) -> dict[str, float]:
        base = list(dict.fromkeys(tokenize(query)))
        weights: dict[str, float] = {t: 1.0 for t in base}
        for t in base:
            for extra in SYNONYMS.get(t, []):
                if extra not in weights:
                    weights[extra] = _EXPAND_WEIGHT
        return weights

    def lookup_exact(self, query: str) -> list[Rule]:
        q = query.lower().replace("ё", "е")
        # «1 звезда» — это не статья 1, а звёзды розыска (гос. правила п. 1.21)
        literal = re.sub(r"(?<![\d.])\d+\s*-?\s*зв[её]зд", " ", q)
        m = re.search(r"(?:п\.?|пункт|раздел|р\.|статья|ст\.?)\s*(\d+(?:\.\d+){1,3})", literal)
        if not m:
            m = _ARTICLE_NUM_RE.search(literal)
        if not m:
            if re.search(r"зв[её]зд", q):
                rule = self._by_id.get("gos-1.21")
                if rule is not None:
                    return [rule]
            return []
        num = m.group(1).rstrip(".")
        if not num:
            return []
        codexes = detect_codexes(q)
        if codexes:
            result = []
            for code in codexes:
                rule = self._by_id.get(f"{code}-{num}")
                if rule is not None:
                    result.append(rule)
            return result
        result = []
        for code in _CODEX_ORDER:
            rule = self._by_id.get(f"{code}-{num}")
            if rule is not None:
                result.append(rule)
        return result

    def search(self, query: str, limit: int = 3, context: list[Rule] | None = None) -> list[tuple[Rule, float]]:
        exact = self.lookup_exact(query)
        if exact:
            return [(rule, 10.0) for rule in exact[:limit]]
        if context:
            return [(rule, 6.0) for rule in context[:limit]]
        terms = self._query_terms(query)
        if not terms or not self.rules:
            return []
        n = len(self.rules)
        k1, b = 1.5, 0.5
        scored: list[tuple[Rule, float]] = []
        for i, doc in enumerate(self._docs):
            if not doc:
                continue
            dl = min(len(self._doc_tokens[i]), 2 * self._avg_len)
            score = 0.0
            for term, weight in terms.items():
                tf = doc.get(term, 0)
                if not tf:
                    continue
                df = self._doc_freq.get(term, 0)
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                score += weight * idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / self._avg_len))
            if score > 0:
                scored.append((self.rules[i], score))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]


def excerpt(text: str, query: str, width: int = 320) -> str:
    q_tokens = set(tokenize(query))
    for extra in list(q_tokens):
        q_tokens.update(SYNONYMS.get(extra, []))
    words = text.split()
    best_pos, best_hits = 0, 0
    for i in range(0, max(1, len(words)), 15):
        window = words[i : i + 60]
        hits = sum(1 for w in window if set(tokenize(w)) & q_tokens)
        if hits > best_hits:
            best_hits, best_pos = hits, i
    chunk = " ".join(words[best_pos : best_pos + 60])
    if len(chunk) > width:
        chunk = chunk[: width - 1].rstrip() + "…"
    if best_pos > 0:
        chunk = "…" + chunk
    return chunk
