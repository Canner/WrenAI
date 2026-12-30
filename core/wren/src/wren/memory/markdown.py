"""Markdown source-of-truth for NL→SQL memory pairs (``knowledge/sql/<slug>.md``).

Dependency-free: no LanceDB / pyarrow / sentence-transformers. The markdown file
is the source of truth; the LanceDB index (when the ``memory`` extra is
installed) is a derived artifact built from it — mirroring how ``wren context
build`` compiles YAML into ``target/mdl.json``.

File format — YAML frontmatter, optional markdown body for notes::

    ---
    nl: What is the total revenue across all orders?
    sql: |
      SELECT SUM(amount) AS total_revenue FROM orders
    datasource: postgres
    tags:
      - revenue
    source: user
    ---
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_KNOWLEDGE_SQL_SUBDIR = ("knowledge", "sql")
_MAX_SLUG_LEN = 60


def slugify(text: str) -> str:
    """Normalize NL text into a filesystem-safe, deterministic slug."""
    text = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    if len(text) > _MAX_SLUG_LEN:
        text = text[:_MAX_SLUG_LEN].rstrip("-")
    return text or "query"


def knowledge_sql_dir(project_path: Path) -> Path:
    return project_path.joinpath(*_KNOWLEDGE_SQL_SUBDIR)


def parse_query_markdown(path: Path) -> dict:
    """Parse a knowledge/sql/*.md file into its frontmatter dict.

    Returns the frontmatter mapping with an extra ``_body`` key (stripped
    markdown body). Returns {} when the file has no frontmatter.
    """
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}
    # The closing delimiter is a line that is exactly "---" at column 0.
    # Frontmatter values are indented (e.g. block-scalar sql), so a "---" line
    # inside a value is indented and never matches here.
    for i in range(1, len(lines)):
        if lines[i].rstrip("\n") == "---":
            try:
                data = yaml.safe_load("".join(lines[1:i])) or {}
            except yaml.YAMLError:
                return {}  # malformed frontmatter — treat as no pair, don't crash callers
            if not isinstance(data, dict):
                return {}
            data["_body"] = "".join(lines[i + 1 :]).strip()
            return data
    return {}


def load_query_pairs(project_path: Path) -> list[dict]:
    """Load every NL→SQL pair from ``knowledge/sql/*.md`` (the source of truth).

    Returns dicts shaped for ``MemoryStore.load_queries``: ``nl``, ``sql``,
    plus ``datasource`` / ``tags`` / ``source`` when present and ``path`` (the
    source file, relative to the project). Files without a parseable ``nl``+``sql``
    frontmatter are skipped.
    """
    sql_dir = knowledge_sql_dir(project_path)
    if not sql_dir.is_dir():
        return []
    pairs: list[dict] = []
    for md in sorted(sql_dir.glob("*.md")):
        fm = parse_query_markdown(md)
        nl, sql = fm.get("nl"), fm.get("sql")
        if not nl or not sql:
            continue
        pair: dict = {"nl": nl, "sql": sql, "source": fm.get("source", "user")}
        if fm.get("datasource"):
            pair["datasource"] = fm["datasource"]
        if fm.get("tags"):
            pair["tags"] = fm["tags"]
        pair["path"] = str(md.relative_to(project_path))
        pairs.append(pair)
    return pairs


def _resolve_slug(base: str, nl: str, datasource: str | None, sql_dir: Path) -> str:
    """Deterministic slug; reuse the file for the same NL, suffix on collision."""
    # Look at every file before taking a free name: a deleted pair leaves a gap in
    # the numbering, and a file can be renamed by hand. The datasource has to match
    # too, so a file for another datasource is not overwritten. If several files
    # match, the last one is the one recall keeps.
    nls: dict[str, str | None] = {}
    match = None
    for md in sorted(sql_dir.glob("*.md")):
        try:
            fm = parse_query_markdown(md)
        except UnicodeDecodeError:
            continue  # not UTF-8: leave it alone, it can't hold this pair
        nls[md.stem] = fm.get("nl")
        if fm.get("nl") == nl and (fm.get("datasource") or None) == (
            datasource or None
        ):
            match = md.stem
    if match is not None:
        return match
    candidate = base
    n = 1
    # Same NL under its own slug → same logical pair → reuse (update in place).
    while (sql_dir / f"{candidate}.md").exists() and nls.get(candidate) != nl:
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def render_query_markdown(
    nl: str,
    sql: str,
    *,
    datasource: str | None = None,
    tags: list[str] | None = None,
    source: str = "user",
    created_at: str | None = None,
    body: str | None = None,
) -> str:
    """Render the frontmatter document for a NL→SQL pair.

    An optional *body* (user notes below the frontmatter) is preserved verbatim.
    """
    front: dict = {"nl": nl.strip(), "sql": sql.strip(), "source": source}
    if created_at:
        front["created_at"] = created_at
    if datasource:
        front["datasource"] = datasource
    if tags:
        front["tags"] = tags
    front_yaml = yaml.safe_dump(
        front, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    doc = f"---\n{front_yaml}---\n"
    if body:
        doc += f"\n{body.strip()}\n"
    return doc


def write_query_markdown(
    project_path: Path,
    nl: str,
    sql: str,
    *,
    datasource: str | None = None,
    tags: list[str] | None = None,
    source: str = "user",
    created_at: str | None = None,
) -> Path:
    """Write a NL→SQL pair to ``knowledge/sql/<slug>.md``. Returns the path.

    Deterministic: the same NL updates the same file; a different NL that
    slugs to an existing name gets a numeric suffix.
    """
    nl = nl.strip()  # canonical form — stored, slugged, and matched consistently
    sql_dir = knowledge_sql_dir(project_path)
    sql_dir.mkdir(parents=True, exist_ok=True)
    slug = _resolve_slug(slugify(nl), nl, datasource, sql_dir)
    dest = sql_dir / f"{slug}.md"
    # Preserve any user-authored notes below the frontmatter when updating in place.
    existing_body = parse_query_markdown(dest).get("_body") if dest.exists() else None
    dest.write_text(
        render_query_markdown(
            nl,
            sql,
            datasource=datasource,
            tags=tags,
            source=source,
            created_at=created_at,
            body=existing_body or None,
        ),
        encoding="utf-8",
    )
    return dest
