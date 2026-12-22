"""Pluggable NL→SQL recall backends over ``knowledge/sql/*.md``.

The markdown files are the source of truth. A backend is just a query interface
over them:

- ``GrepIndex`` — dependency-free token/substring search. The default when the
  ``memory`` extra is absent; ``knowledge/sql/`` *is* the index (nothing to build).
- ``LanceDBIndex`` — semantic search via the ``memory`` extra (lancedb +
  sentence-transformers) or ``memory-onnx`` (lancedb + onnxruntime), with
  LanceDB as a derived index.

Backend selection: ``WREN_MEMORY_BACKEND=grep|lancedb`` forces a choice;
otherwise LanceDB is used when its extra is importable, else Grep.
"""

from __future__ import annotations

import os
import re
import unicodedata
from abc import ABC, abstractmethod
from importlib.util import find_spec
from pathlib import Path

from wren.memory.markdown import load_query_pairs

_LATIN = r"0-9a-z\u00c0-\u024f\u1e00-\u1eff"
# Thai, Lao, Burmese, Khmer, Japanese and Chinese have no spaces between words, and
# Korean attaches particles to them, so these are matched by character pairs.
_UNSEGMENTED = (
    r"\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005\u3040-\u30ff"
    r"\u3400-\u9fff\uac00-\ud7a3\U00020000-\U0003ffff"
)
# Latin text, unsegmented text and everything else are separate tokens even when
# they touch, so "SQL은" and "2025年" still yield "sql" and "2025".
_TOKEN_RE = re.compile(
    rf"[{_LATIN}][{_LATIN}\u0300-\u036f]*"
    rf"|(?P<unsegmented>[{_UNSEGMENTED}]+)"
    rf"|[^\s{_LATIN}{_UNSEGMENTED}]+"
)
# Arabic short vowels and tatweel are optional in writing.
_ARABIC_OPTIONAL_RE = re.compile(r"[\u0640\u064b-\u0652\u0670]")


def _tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFC", text or "").lower()
    text = _ARABIC_OPTIONAL_RE.sub("", text)
    # Combining marks are part of the word (Hindi vowel signs, for example).
    text = "".join(
        c if c.isalnum() or unicodedata.category(c)[0] == "M" else " " for c in text
    )
    tokens: set[str] = set()
    for match in _TOKEN_RE.finditer(text):
        token = match.group()
        if match["unsegmented"]:
            tokens.update(token[i : i + 2] for i in range(len(token) - 1))
        elif len(token) >= 2:
            tokens.add(token)
    return tokens


def _pair_to_result(pair: dict, *, score: int | None = None) -> dict:
    """Shape a knowledge/sql pair like a recall row (parity with LanceDB)."""
    tags = pair.get("tags")
    row = {
        "nl_query": pair["nl"],
        "sql_query": pair["sql"],
        "datasource": pair.get("datasource", ""),
        "tags": ",".join(tags) if isinstance(tags, list) else (tags or ""),
        "path": pair.get("path"),
    }
    if score is not None:
        row["score"] = score
    return row


class MemoryIndex(ABC):
    """Recall interface over knowledge/sql/. Implementations never persist the
    markdown — they only build/search a (possibly derived) index over it."""

    name: str

    @abstractmethod
    def rebuild(self) -> dict:
        """(Re)build the index from knowledge/sql/. Returns a small summary."""

    @abstractmethod
    def search(
        self, query: str, *, limit: int = 3, datasource: str | None = None
    ) -> list[dict]:
        """Return up to *limit* NL→SQL pairs relevant to *query*."""

    @abstractmethod
    def reset(self) -> None:
        """Drop any derived index. The markdown source is never touched."""

    @abstractmethod
    def status(self) -> dict:
        """Return backend + size info."""


class GrepIndex(MemoryIndex):
    """Dependency-free recall: token-overlap + substring over knowledge/sql/."""

    name = "grep"

    def __init__(self, project_path: Path):
        self._project = project_path

    def rebuild(self) -> dict:
        # The markdown is the index — nothing to build.
        return {"backend": self.name, "pairs": len(load_query_pairs(self._project))}

    def reset(self) -> None:
        return  # no derived index to drop

    def status(self) -> dict:
        return {"backend": self.name, "pairs": len(load_query_pairs(self._project))}

    def search(
        self, query: str, *, limit: int = 3, datasource: str | None = None
    ) -> list[dict]:
        q_tokens = _tokens(query)
        q_lower = query.strip().lower()
        scored: list[tuple[int, dict]] = []
        for pair in load_query_pairs(self._project):
            if datasource and pair.get("datasource") != datasource:
                continue
            score = len(q_tokens & (_tokens(pair["nl"]) | _tokens(pair["sql"])))
            if q_lower and q_lower in pair["nl"].lower():
                score += 5  # whole-query substring match in the NL ranks highest
            if score > 0:
                scored.append((score, pair))
        # Highest score first; stable tie-break by NL for determinism.
        scored.sort(key=lambda s: (-s[0], s[1]["nl"]))
        return [_pair_to_result(p, score=score) for score, p in scored[:limit]]


class LanceDBIndex(MemoryIndex):
    """Semantic recall via the ``memory`` extra; LanceDB is a derived index."""

    name = "lancedb"

    def __init__(self, project_path: Path, path: str):
        from wren.memory.store import MemoryStore  # noqa: PLC0415

        self._project = project_path
        self._store = MemoryStore(path=path)

    @property
    def store(self):
        return self._store

    def rebuild(self) -> dict:
        pairs = load_query_pairs(self._project)
        res = self._store.sync_markdown_queries(pairs)
        return {"backend": self.name, **res}

    def reset(self) -> None:
        self._store.reset()

    def status(self) -> dict:
        return {"backend": self.name, **self._store.status()}

    def search(
        self, query: str, *, limit: int = 3, datasource: str | None = None
    ) -> list[dict]:
        return self._store.recall_queries(query, limit=limit, datasource=datasource)


def _extra_available() -> bool:
    """True when LanceDB and some embedding backend are both importable.

    Either embedding extra qualifies — pinning this to sentence-transformers
    would silently downgrade a ``memory-onnx`` install to Grep.
    """
    from wren.memory.embeddings import embedding_backend_available  # noqa: PLC0415

    return bool(find_spec("lancedb")) and embedding_backend_available()


def resolve_backend(env: str | None = None) -> str:
    """Return the backend that will actually be used.

    Honors an explicit ``WREN_MEMORY_BACKEND=grep|lancedb`` (or *env*) override,
    else auto-detects. ``lancedb`` is downgraded to ``grep`` whenever its extra
    is unavailable — so the result always reflects what ``get_index`` will build.
    """
    choice = (
        (env if env is not None else os.environ.get("WREN_MEMORY_BACKEND", ""))
        .strip()
        .lower()
    )
    if choice == "grep":
        return "grep"
    # explicit "lancedb", an unrecognized value, or empty → prefer lancedb when
    # its extra is importable, otherwise grep.
    return "lancedb" if _extra_available() else "grep"


def get_index(
    project_path: Path, path: str, *, backend: str | None = None
) -> MemoryIndex:
    """Construct the resolved MemoryIndex for *project_path*.

    An explicit *backend* is normalized (``" LanceDB "`` → ``lancedb``); an
    unrecognized value falls back to auto-detection. LanceDB downgrades to
    GrepIndex when its extra is missing.
    """
    name = (backend or "").strip().lower()
    if name not in {"grep", "lancedb"}:
        name = resolve_backend()
    if name == "lancedb" and _extra_available():
        return LanceDBIndex(project_path, path)
    return GrepIndex(project_path)
