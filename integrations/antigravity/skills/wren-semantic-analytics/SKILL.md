---
name: wren-semantic-analytics
description: Answer data questions through the Wren MCP server (semantic layer, business rules, knowledge). Use for any question about metrics, trends, comparisons or breakdowns that needs numbers from the connected Wren project.
---

# Wren semantic analytics

1. Call `get_instructions` first and follow every rule it returns. These are
   the organization's definitions, thresholds and report format; they win over
   general habits.
2. Find the right objects with `list_models`, `describe_model`, `list_cubes`
   and `describe_cube`. Check `list_knowledge` and `recall_queries` for curated
   examples before writing new SQL.
3. Query only through `run_sql`, `query_cube` or `show_html`. Never read raw files or the
   database directly.
4. Prefer cube measures for rates; never average rates.
5. In the answer, give the sample size and date window behind every number,
   and say "not enough data" when a sample is below the rules' minimum.
6. When a chart or visual table would help, call `show_html` with the final
   SQL and an HTML fragment you design (SVG, canvas or DOM with inline
   `<script>`). Read the rows from `window.wren.rows` at run time instead of
   copying numbers into the HTML, and label axes and units. External scripts
   and network requests are blocked. For interaction, `wren.query(sql)`
   re-queries Wren from the view (filters, drill-downs) and `wren.ask(text)`
   turns a click into the user's next question; catch their errors, since
   not every host supports them.
7. If the result says it is truncated, aggregate in SQL or raise `limit`; never
   total partial rows.
8. Views render inline only in hosts that support MCP Apps, such as the
   Antigravity app. There, keep the text answer short and refer to the view.
   Elsewhere, such as the `agy` CLI, or when unsure, give the numbers as text
   or a table too.
