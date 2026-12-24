"""`wren serve mcp` plus one MCP Apps tool, `show_html`.

The agent writes the visual (HTML, SVG, JavaScript) and Wren supplies the
rows: the tool runs the SQL through the semantic layer and the `ui://` frame
injects the result as `window.wren` before the agent's HTML runs. No chart
library is bundled; how the chart looks is up to the agent.

Run with the same arguments as `wren serve mcp`:

    uv run --no-project --with "wrenai[mcp]==0.18.0" python server/wren_apps.py --project <dir>
"""

from __future__ import annotations

import sys
from pathlib import Path

import wren.mcp_server as wren_mcp
from mcp.types import CallToolResult, TextContent, ToolAnnotations

VIEW_URI = "ui://wren/view.html"
VIEW_HTML = Path(__file__).with_name("view.html")
MAX_ROWS = 5000


def _add_apps(mcp, ctx) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True),
        title="Show a Wren query as HTML",
        meta={"ui": {"resourceUri": VIEW_URI}},
    )
    def show_html(
        sql: str, html: str, title: str | None = None, limit: int = 500
    ) -> CallToolResult:
        """Run SQL through the Wren semantic layer and show the rows with HTML you write.

        Use it when a chart or a visual table helps the user more than text.
        Write a self-contained HTML fragment (inline <style>, <svg>, <script>);
        external scripts, styles and network requests are blocked, so draw with
        SVG, canvas or plain DOM. Do not embed numbers: read the rows at run
        time from `window.wren`, which holds `columns` (names), `rows` (objects
        keyed by column), `truncated` and `theme` ("light" or "dark"). Use
        colors that read in both themes; CSS `light-dark()` follows a theme
        change. `limit` caps the rows (default 500, max 5000). When `truncated`
        is true the query has more rows than the view got: aggregate in SQL or
        raise `limit` instead of totalling partial rows.

        For interaction, `window.wren` also has two async functions:
        `wren.ask(text)` sends `text` to the chat as the user's next question
        (for example on a click), and `wren.query(sql, limit)` runs SQL through
        Wren and resolves to `{columns, rows, truncated}` without involving the
        model (for filters and drill-downs). Each rejects if the host does not
        support it; `wren.host.capabilities` lists what the host supports.
        """
        limit = max(1, min(int(limit), MAX_ROWS))
        # The helper behind `run_sql`, so both return the same values and flag.
        result = wren_mcp._query_with_limit_probe(ctx, sql, limit)
        columns, rows, truncated = (
            result[key] for key in ("columns", "rows", "truncated")
        )
        out = {"html": html, "columns": columns, "rows": rows, "truncated": truncated}
        if title:
            out["title"] = title
        summary = (
            f"Showed the view to the user ({len(rows)} rows; columns: "
            f"{', '.join(columns)}). First rows: {rows[:8]}."
        )
        if truncated:
            summary += (
                f" Truncated: the query has more than {limit} rows, so the view"
                " shows partial data."
            )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)], structuredContent=out
        )

    @mcp.resource(
        VIEW_URI,
        name="Wren view",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": True}},
    )
    def view() -> str:
        return VIEW_HTML.read_text()


_build_server = wren_mcp.build_server


def build_server(ctx):
    mcp = _build_server(ctx)
    if not ctx.no_connect:
        _add_apps(mcp, ctx)
    return mcp


def main() -> None:
    # `wren serve mcp` builds the server through wren.mcp_server.build_server;
    # wrapping it keeps every CLI option (profiles, secrets, --no-connect).
    wren_mcp.build_server = build_server
    from wren.cli import app

    app(["serve", "mcp", "--quiet", *sys.argv[1:]], prog_name="wren")


if __name__ == "__main__":
    main()
