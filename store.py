import json
import re
from pathlib import Path

from search import Index, Rule

BASE_DIR = Path(__file__).resolve().parent
CORPUS_DIR = BASE_DIR / "corpus"
STORE_PATH = BASE_DIR / "data" / "rules.jsonl"
MAX_RULES = 20000


def _new_id(title: str, taken: set[str]) -> str:
    slug = re.sub(r"[^a-zа-я0-9]+", "-", title.lower().replace("ё", "е")).strip("-")[:40] or "rule"
    candidate, n = slug, 2
    while candidate in taken:
        candidate = f"{slug}-{n}"
        n += 1
    return candidate


def load_rules() -> list[Rule]:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    rules: list[Rule] = []
    seen: set[str] = set()
    if STORE_PATH.exists():
        for line in STORE_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            rule = Rule(
                id=str(item.get("id") or _new_id(item.get("title", ""), seen)),
                title=str(item.get("title", "Без названия")),
                url=str(item.get("url", "")),
                text=str(item.get("text", "")).strip(),
            )
            if rule.id in seen:
                rule.id = _new_id(rule.id, seen)
            seen.add(rule.id)
            rules.append(rule)
    return rules


def save_rules(rules: list[Rule]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rule in rules:
            fh.write(json.dumps(rule.__dict__, ensure_ascii=False) + "\n")
    tmp.replace(STORE_PATH)


def add_rule(rules: list[Rule], title: str, url: str, text: str) -> Rule:
    if len(rules) >= MAX_RULES:
        raise ValueError(f"Достигнут лимит {MAX_RULES} правил")
    taken = {r.id for r in rules}
    rule = Rule(id=_new_id(title, taken), title=title.strip()[:200], url=url.strip(), text=text.strip())
    if not rule.title or not rule.text:
        raise ValueError("Нужны название и текст правила")
    rules.append(rule)
    save_rules(rules)
    return rule


def delete_rule(rules: list[Rule], rule_id: str) -> bool:
    remaining = [r for r in rules if r.id != rule_id]
    if len(remaining) == len(rules):
        return False
    rules[:] = remaining
    save_rules(rules)
    return True


def parse_markdown(text: str, source_url: str = "") -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    current_title, current_url, buf = "", source_url, []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if current_title and body:
            entries.append((current_title, current_url, body))

    for line in text.splitlines():
        if line.startswith("# "):
            flush()
            current_title, current_url, buf = line[2:].strip(), source_url, []
        elif line.startswith("URL:") and not current_title:
            pass
        else:
            buf.append(line)
    flush()
    return entries


def import_markdown(rules: list[Rule], text: str, source_url: str = "") -> int:
    entries = parse_markdown(text, source_url)
    for title, url, body in entries:
        add_rule(rules, title, url, body)
    return len(entries)


def build_index(rules: list[Rule]) -> Index:
    return Index(rules)
