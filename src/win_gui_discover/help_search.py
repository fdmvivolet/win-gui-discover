"""Local HTML/Markdown help search (BM25) and EN/RU semantic command routing.

Pure-stdlib implementation (Ideas #93 and DISCOVER_IDEAS §5 D3).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

from .schema import MATCH_TIER_NAMES, rank_match

SUPPORTED_HELP_EXTENSIONS: frozenset[str] = frozenset({".html", ".htm", ".md", ".txt"})

_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0400-\u04FF]+")
_MENU_PATH_RE = re.compile(
    r"(?:[A-Za-z\u0400-\u04FF][A-Za-z0-9\u0400-\u04FF .&-]{0,28}\s*(?:>|->|→|»)\s*)+"
    r"[A-Za-z\u0400-\u04FF][A-Za-z0-9\u0400-\u04FF .&-]{0,32}"
)
_MENU_LEADING_PROSE: frozenset[str] = frozenset(
    {
        "use", "open", "select", "click", "choose", "via", "from", "in", "go", "to", "menu", "see", "the",
        "откройте", "открыть", "выберите", "выбрать", "нажмите", "через", "меню", "в", "см",
    }
)
_MENU_TRAILING_PROSE: frozenset[str] = frozenset(
    {
        "or", "and", "to", "for", "with", "from", "then", "press", "click", "use", "open", "which", "that", "is", "in", "on", "by",
        "или", "и", "для", "чтобы", "нажмите", "при", "в", "на", "где", "из", "по",
    }
)
_HOTKEY_RE = re.compile(
    r"\b(?:(?:Ctrl|Control|Alt|Shift|Win|Super|Cmd)(?:\+(?:Ctrl|Control|Alt|Shift|Win|Super|Cmd))*"
    r"\+(?:[A-Za-z0-9]|F(?:1[0-2]|[1-9])|Enter|Return|Esc|Escape|Tab|Space|Backspace|Delete|Del|Insert|Home|End|PgUp|PgDn|Up|Down|Left|Right)|"
    r"F(?:1[0-2]|[1-9]))\b",
    flags=re.IGNORECASE,
)

# Bidirectional EN/RU action synonym groups used by route_command().
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("export", "экспорт", "экспортировать", "экспорта", "выгрузить", "выгрузка"),
    ("import", "импорт", "импортировать", "импорта", "загрузить"),
    ("save", "сохранить", "сохранение", "сохрани"),
    ("open", "открыть", "открытие", "открой"),
    ("close", "закрыть", "закрытие", "выйти", "exit", "quit"),
    ("new", "create", "создать", "новый", "новая"),
    ("undo", "отменить", "отмена", "назад"),
    ("redo", "повторить", "повтор", "вернуть"),
    ("noise", "шум", "шума", "шумоподавление", "denoise"),
    ("tone", "тон", "тона", "сигнал", "generator", "генератор"),
    ("amplify", "усилить", "усиление", "громкость", "gain", "volume"),
    ("effect", "эффект", "эффекты", "filter", "фильтр"),
    ("settings", "preferences", "options", "настройки", "параметры"),
    ("find", "search", "поиск", "найти", "искать"),
    ("copy", "копировать", "копия"),
    ("cut", "вырезать"),
    ("paste", "вставить", "вставка"),
    ("select", "выделить", "выбрать"),
    ("delete", "remove", "удалить", "удаление"),
    ("print", "печать", "распечатать"),
    ("record", "записать", "запись"),
    ("play", "воспроизвести", "пуск", "старт"),
    ("stop", "стоп", "остановить"),
    ("help", "справка", "помощь"),
    ("audio", "аудио", "звук"),
)

ACTION_SYNONYMS: dict[str, tuple[str, ...]] = {}
for _group in _SYNONYM_GROUPS:
    for _term in _group:
        merged = ACTION_SYNONYMS.get(_term, ())
        ACTION_SYNONYMS[_term] = tuple(dict.fromkeys((*merged, *(t for t in _group if t != _term))))

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "into", "that", "this", "how", "can",
        "как", "для", "или", "при", "что", "это", "все", "где", "через", "на", "по", "в", "и", "с", "к",
    }
)


class _HtmlTextExtractor(HTMLParser):
    """Strip HTML tags while ignoring <script>/<style>/<noscript>/<svg> content."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})
    _BLOCK_TAGS = frozenset(
        {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "pre"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def strip_html(html_text: str) -> str:
    """Convert HTML to plain text while stripping script/style tags."""
    parser = _HtmlTextExtractor()
    parser.feed(html_text or "")
    parser.close()
    return parser.get_text()


def strip_markdown(md_text: str) -> str:
    """Lightly strip Markdown syntax while keeping menu paths and hotkeys intact."""
    text = md_text or ""
    text = re.sub(r"```.*?```", lambda m: "\n" + m.group(0).strip("`") + "\n", text, flags=re.DOTALL)
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def tokenize(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Tokenize English/Russian text into lowercase alphanumeric terms."""
    tokens = _TOKEN_RE.findall((text or "").lower())
    if not drop_stopwords:
        return tokens
    filtered = [t for t in tokens if len(t) > 1 and t not in _STOPWORDS]
    return filtered or [t for t in tokens if t]


def expand_query_terms(query: str) -> list[str]:
    """Expand query tokens with EN/RU action synonyms (preserving original terms first)."""
    base = tokenize(query)
    expanded: list[str] = list(base)
    seen = set(base)
    for tok in base:
        for syn in ACTION_SYNONYMS.get(tok, ()):
            if syn not in seen:
                seen.add(syn)
                expanded.append(syn)
    return expanded


def _clean_menu_segment(seg: str, *, is_first: bool = False, is_last: bool = False) -> str:
    words = [w for w in re.sub(r"\s+", " ", seg.strip(" .,;:")).split(" ") if w]
    if is_first:
        # Walk backward if prose verb precedes the menu name (e.g. 'Use File').
        for i in range(len(words) - 1, -1, -1):
            if words[i].lower() in _MENU_LEADING_PROSE:
                words = words[i + 1 :]
                break
        if len(words) > 3:
            words = words[-3:]
    if is_last:
        for i, w in enumerate(words):
            if w.lower() in _MENU_TRAILING_PROSE:
                words = words[:i]
                break
        if len(words) > 4:
            words = words[:4]
    return " ".join(words).strip()


def extract_menu_paths(text: str) -> list[str]:
    """Extract compact menu paths such as 'File > Export > Audio' from text."""
    found: list[str] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        for match in _MENU_PATH_RE.findall(line):
            raw_parts = re.split(r"\s*(?:>|->|→|»)\s*", match.strip())
            parts: list[str] = []
            for idx, part in enumerate(raw_parts):
                cleaned_seg = _clean_menu_segment(
                    part,
                    is_first=(idx == 0),
                    is_last=(idx == len(raw_parts) - 1),
                )
                if cleaned_seg:
                    parts.append(cleaned_seg)
            if len(parts) < 2:
                continue
            cleaned = " > ".join(parts)
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                found.append(cleaned)
    return found


def extract_hotkeys(text: str) -> list[str]:
    """Extract hotkey combinations such as 'Ctrl+Shift+E' or 'F3' from text."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _HOTKEY_RE.findall(text or ""):
        norm = match.strip()
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            found.append(norm)
    return found


def _chunk_text(text: str, *, max_chunk_chars: int = 420) -> list[str]:
    """Split document text into compact paragraph-aligned chunks for BM25 indexing."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if current and current_len + len(line) + 1 > max_chunk_chars:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line) + (1 if current_len else 0)
    if current:
        chunks.append("\n".join(current))
    return chunks or ([text.strip()] if (text or "").strip() else [])


def _make_snippet(text: str, query_tokens: set[str], max_chars: int = 120) -> str:
    """Return a compact snippet centered around the first matching token."""
    compact = re.sub(r"\s+", " ", (text or "").strip())
    if len(compact) <= max_chars:
        return compact
    low = compact.lower()
    pos = -1
    for tok in query_tokens:
        idx = low.find(tok)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        start = 0
    else:
        start = max(0, pos - max_chars // 3)
    end = min(len(compact), start + max_chars)
    if end == len(compact):
        start = max(0, end - max_chars)
    if start > 0:
        sp = compact.find(" ", start)
        if sp != -1 and sp < start + 18 and sp < end:
            start = sp + 1
    if end < len(compact):
        sp = compact.rfind(" ", start, end)
        if sp > start + max_chars // 2:
            end = sp
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    return f"{prefix}{compact[start:end].strip()}{suffix}"


def _read_help_file(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    ext = path.suffix.lower()
    if ext in (".html", ".htm"):
        return strip_html(raw)
    if ext == ".md":
        return strip_markdown(raw)
    return raw


class HelpIndex:
    """Lightweight Okapi BM25 index over local help documentation chunks."""

    def __init__(self, documents: list[dict[str, Any]] | None = None, *, k1: float = 1.5, b: float = 0.75) -> None:
        self._k1 = k1
        self._b = b
        self._docs: list[dict[str, Any]] = []
        self._tf: list[Counter[str]] = []
        self._df: Counter[str] = Counter()
        self._doc_lens: list[int] = []
        self._avgdl = 0.0
        for doc in documents or []:
            self.add_document(str(doc.get("source", "")), str(doc.get("text", "")))

    def add_document(self, source: str, text: str) -> None:
        for chunk in _chunk_text(text):
            tokens = tokenize(chunk)
            if not tokens:
                continue
            tf = Counter(tokens)
            self._docs.append(
                {
                    "source": source,
                    "text": chunk,
                    "menu_paths": extract_menu_paths(chunk),
                    "hotkeys": extract_hotkeys(chunk),
                }
            )
            self._tf.append(tf)
            self._doc_lens.append(len(tokens))
            for tok in tf:
                self._df[tok] += 1
        if self._doc_lens:
            self._avgdl = sum(self._doc_lens) / len(self._doc_lens)

    @classmethod
    def from_paths(cls, paths: str | Path | Iterable[str | Path]) -> "HelpIndex":
        index = cls()
        if isinstance(paths, (str, Path)):
            path_list = [Path(paths)]
        else:
            path_list = [Path(p) for p in paths]
        seen_files: set[Path] = set()
        for p in path_list:
            if not p.exists():
                continue
            files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file())
            for f in files:
                if f.suffix.lower() not in SUPPORTED_HELP_EXTENSIONS:
                    continue
                resolved = f.resolve()
                if resolved in seen_files:
                    continue
                seen_files.add(resolved)
                try:
                    text = _read_help_file(f)
                except OSError:
                    continue
                if text.strip():
                    index.add_document(str(f), text)
        return index

    def _score_doc(self, doc_idx: int, query_tokens: list[str]) -> float:
        n_docs = len(self._docs)
        if n_docs == 0 or not query_tokens:
            return 0.0
        tf = self._tf[doc_idx]
        dl = self._doc_lens[doc_idx]
        avgdl = self._avgdl or 1.0
        score = 0.0
        for tok in query_tokens:
            freq = tf.get(tok, 0)
            if freq == 0:
                continue
            df = self._df.get(tok, 0)
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            denom = freq + self._k1 * (1.0 - self._b + self._b * (dl / avgdl))
            score += idf * ((freq * (self._k1 + 1.0)) / denom)
        return score

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        max_chars_per_snippet: int = 120,
    ) -> list[dict[str, Any]]:
        q_tokens = list(dict.fromkeys(expand_query_terms(query)))
        if not q_tokens or not self._docs or top_k <= 0:
            return []
        q_set = set(q_tokens)
        scored: list[tuple[float, int]] = []
        for idx in range(len(self._docs)):
            s = self._score_doc(idx, q_tokens)
            if s > 0.0:
                scored.append((s, idx))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        results: list[dict[str, Any]] = []
        for score, idx in scored[:top_k]:
            doc = self._docs[idx]
            results.append(
                {
                    "source": doc["source"],
                    "score": round(score, 4),
                    "snippet": _make_snippet(doc["text"], q_set, max_chars=max_chars_per_snippet),
                    "menu_paths": list(doc["menu_paths"]),
                    "hotkeys": list(doc["hotkeys"]),
                }
            )
        return results


def search_help(
    paths: str | Path | Iterable[str | Path],
    query: str,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Index local HTML/MD/TXT help files and return compact BM25 snippets with menu/hotkey hints."""
    index = HelpIndex.from_paths(paths)
    return index.search(query, top_k=top_k)


def _collect_profile_candidates(profile: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    def _walk_menus(items: list[dict[str, Any]], parent_path: tuple[str, ...]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            label = str(item.get("clean_name") or item.get("name") or "").strip()
            path = (*parent_path, label) if label else parent_path
            shortcut = str(item.get("shortcut") or item.get("accelerator_key") or "").strip()
            entry_kind = "menu_item" if parent_path else "menu"
            text_parts = [label, str(item.get("name", "")), str(item.get("automation_id", "")), " ".join(path), shortcut]
            candidates.append(
                {
                    "kind": entry_kind,
                    "name": label or str(item.get("name", "")),
                    "labels": [label, str(item.get("name", "")), str(item.get("automation_id", ""))],
                    "text": " ".join(p for p in text_parts if p),
                    "menu_path": list(path),
                    "shortcut": shortcut,
                    "entry": {k: v for k, v in item.items() if k != "items"},
                }
            )
            children = item.get("items")
            if isinstance(children, list) and children:
                _walk_menus(children, path)

    _walk_menus(list(profile.get("menus") or []), ())

    for hk_key, hk_val in (profile.get("hotkeys") or {}).items():
        combo = hk_val if isinstance(hk_val, str) else str((hk_val or {}).get("combo", ""))
        desc = str(hk_val.get("description", "")) if isinstance(hk_val, dict) else ""
        candidates.append(
            {
                "kind": "hotkey",
                "name": str(hk_key),
                "labels": [str(hk_key), desc],
                "text": " ".join(p for p in (str(hk_key).replace("_", " "), desc, combo) if p),
                "menu_path": list(hk_val.get("menu_path") or []) if isinstance(hk_val, dict) else [],
                "shortcut": combo,
                "entry": hk_val,
            }
        )

    for m_key, m_val in (profile.get("macros") or {}).items():
        desc = str((m_val or {}).get("description", "")) if isinstance(m_val, dict) else ""
        candidates.append(
            {
                "kind": "macro",
                "name": str(m_key),
                "labels": [str(m_key), desc],
                "text": " ".join(p for p in (str(m_key).replace("_", " "), desc) if p),
                "menu_path": [],
                "shortcut": "",
                "entry": m_val,
            }
        )

    for ctrl in profile.get("controls") or []:
        if not isinstance(ctrl, dict):
            continue
        label = str(ctrl.get("name") or ctrl.get("automation_id") or ctrl.get("id") or "").strip()
        shortcut = str(ctrl.get("shortcut") or ctrl.get("accelerator_key") or "").strip()
        candidates.append(
            {
                "kind": "control",
                "name": label,
                "labels": [str(ctrl.get("name", "")), str(ctrl.get("automation_id", "")), str(ctrl.get("id", ""))],
                "text": " ".join(
                    p
                    for p in (
                        str(ctrl.get("name", "")),
                        str(ctrl.get("automation_id", "")),
                        str(ctrl.get("id", "")),
                        str(ctrl.get("role", "")),
                        str(ctrl.get("help_text", "")),
                        shortcut,
                    )
                    if p
                ),
                "menu_path": [],
                "shortcut": shortcut,
                "entry": ctrl,
            }
        )
    return candidates


_RANK_BONUS: dict[int, float] = {
    1: 10.0,
    2: 6.0,
    3: 4.0,
    4: 1.5,
}


def route_command(
    profile: dict[str, Any],
    query: str,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """Route a natural-language EN/RU query to top profile menus, hotkeys, macros, or controls."""
    raw_query = (query or "").strip()
    if not raw_query or top_k <= 0:
        return []
    candidates = _collect_profile_candidates(profile)
    if not candidates:
        return []

    base_tokens = tokenize(raw_query)
    expanded_tokens = expand_query_terms(raw_query)
    base_set = set(base_tokens)
    match_terms = list(dict.fromkeys([raw_query, *base_tokens, *expanded_tokens]))

    # Build tiny BM25 index over candidate texts.
    bm25 = HelpIndex()
    for idx, cand in enumerate(candidates):
        tokens = tokenize(cand["text"]) or [cand["name"].lower()]
        tf = Counter(tokens)
        bm25._docs.append({"idx": idx})
        bm25._tf.append(tf)
        bm25._doc_lens.append(len(tokens))
        for tok in tf:
            bm25._df[tok] += 1
    bm25._avgdl = (sum(bm25._doc_lens) / len(bm25._doc_lens)) if bm25._doc_lens else 1.0

    scored: list[tuple[float, int, int, dict[str, Any]]] = []
    for idx, cand in enumerate(candidates):
        bm25_score = bm25._score_doc(idx, expanded_tokens)
        best_tier: int | None = None
        rank_bonus = 0.0
        for term in match_terms:
            is_orig = term == raw_query or term.lower() in base_set
            weight = 1.0 if is_orig else 0.85
            for label in cand["labels"]:
                if not label:
                    continue
                tier = rank_match(term, label)
                if tier is not None:
                    if best_tier is None or tier < best_tier:
                        best_tier = tier
                    bonus = _RANK_BONUS[tier] * weight
                    if term == raw_query and tier == 1:
                        bonus += 2.0
                    if bonus > rank_bonus:
                        rank_bonus = bonus
        total = bm25_score + rank_bonus
        if total <= 0.0:
            continue
        # Slight preference for exact actionable macros/hotkeys on ties.
        kind_tie = {"macro": 0, "hotkey": 1, "menu_item": 2, "control": 3, "menu": 4}.get(cand["kind"], 5)
        scored.append((total, best_tier or 99, kind_tie, cand))

    scored.sort(key=lambda entry: (-entry[0], entry[1], entry[2], entry[3]["name"].lower()))
    out: list[dict[str, Any]] = []
    for score, tier, _, cand in scored[:top_k]:
        rec: dict[str, Any] = {
            "kind": cand["kind"],
            "name": cand["name"],
            "score": round(score, 4),
            "match_tier": MATCH_TIER_NAMES.get(tier, "semantic"),
            "entry": cand["entry"],
        }
        if cand["menu_path"]:
            rec["menu_path"] = cand["menu_path"]
        if cand["shortcut"]:
            rec["shortcut"] = cand["shortcut"]
        out.append(rec)
    return out
