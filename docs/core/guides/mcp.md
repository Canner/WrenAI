---
sidebar_label: Serve an MCP server
---

# Serve an MCP server

`wren serve mcp` exposes a Wren project's query, schema, and business-knowledge
tools to any MCP client — Claude Desktop, Claude Code, Cursor, or another IDE.
The server runs in-process against the compiled MDL and the active connection
profile: no ibis-server, no separate backend, just the CLI you already have
installed.

## Before you start

- A Wren project with `target/mdl.json` built (`wren context build`).
- A connection profile bound (`wren profile add` / `wren context set-profile`),
  unless you only need the schema/transpile tools (`--no-connect`).
- The `mcp` extra: `pip install 'wrenai[mcp]'` (working from a `core/wren`
  checkout: `just install-extra mcp`).

## Start the server

```bash
cd my-project
wren serve mcp
```

Runs `stdio` by default — the mode a client that spawns `wren` as a child
process expects. Use `--transport http` for a local server other tools
connect to instead:

```bash
wren serve mcp --transport http --host 127.0.0.1 --port 8080
```

Add `--allow-write` to enable `store_query` (off by default — the server is
otherwise read-only), or `--no-connect` for a transpile-only server that never
touches the database (`run_sql` / `dry_run` / `query_cube` are disabled).

### What a query may read

The SQL an MCP client sends is written by an agent, and an agent can be steered
by text in the data it reads. So the server limits what a query can reach:

- **Always:** writes and DDL are refused, and so are file and network readers —
  `read_csv`, `read_text`, `pg_read_file`, `dblink` and the like — along with
  table names that are a file path or URL (`FROM 'data.csv'`).
- **Default:** a query may still name a table in the connected database that the
  MDL does not define.
- **With `--strict`:** every table must be an MDL model or view, named
  without a schema or catalog.

```bash
wren serve mcp --strict
```

`"strict_mode": true` in `~/.wren/config.json` has the same effect, and also
applies to `wren query`. Function names are matched against a list, so treat
this as one layer: connect with a database account that can read only what the
agent should see.

### Apply access rules with session properties

If your MDL has row- or column-level access rules that read a session property, set it when you
start the server:

```bash
wren serve mcp --strict --session-property "session_region='EMEA'"
```

`run_sql`, `dry_run`, `dry_plan` and `query_cube` then all apply the rules with that value. No tool
takes it as an argument, so the agent cannot choose or change it. The value is a SQL literal, so
text keeps its single quotes. A negative number works in a column-level rule; a row-level rule
refuses it. With `sql_only`, `query_cube` returns SQL on your models without the rules in it. They
apply when that SQL runs through Wren.

- **One identity per server.** Everyone who uses the server gets the same rows. Start one server
  per identity. With several projects, each project gets the same properties.
- **Use `--strict` with it.** The rules belong to the models. Without `--strict`, a query can name
  the database table directly and skip them.
- **Required and optional properties.** A rule with a required property refuses queries until you
  set it. A rule whose optional property has no value and no default is skipped. The server warns
  at startup about a name that no rule uses.

On startup the server prints ready-to-copy registration commands for exactly the
invocation you ran — a `claude mcp add` / `codex mcp add` line for HTTP, and those
plus a JSON `mcpServers` block for stdio. Pass `--quiet` to silence it.

## Wire it into a client

The startup banner already prints the commands below filled in for your project;
this section explains them. Most desktop/IDE MCP clients take a JSON config that
spawns the server over stdio:

```json
{
  "mcpServers": {
    "wren": {
      "command": "wren",
      "args": ["serve", "mcp"],
      "cwd": "/path/to/your/project"
    }
  }
}
```

`cwd` must be inside the project (or pass `--project /path/to/project` in
`args` instead). Restart the client after adding the config.

For a server other machines/processes connect to, run
`wren serve mcp --transport http --port 8080` and point the client at the
Streamable HTTP endpoint on that host/port instead of spawning a process.
HTTP binds to `127.0.0.1` by default and ships no bearer-token auth in this
version — keep it local.

## Multiple projects over stdio

For a local stdio client trusted to access all configured projects, repeat
`--project NAME=PATH`. Each name must be a unique Python identifier.
For example, `sales_eu` is valid and `sales-eu` is rejected.
Build each project and pin a read-only
connection profile in its `wren_project.yml` before starting the server.

```bash
wren serve mcp --project sales=./sales --project finance=./finance
```

Call `list_projects` to discover names. Every other tool requires an explicit
`project` on every call. For example, call `get_instructions` and `list_cubes`
with `{"project":"finance"}` before passing the same name to `query_cube`.
There is no default. Missing or unknown names return the available names.
Check for `list_projects` after reconnecting because older servers may ignore
a selector. Never retry a scoped call without its selector.

This mode exposes query tools, schema tools, `get_instructions` and
`list_projects`. Other knowledge tools, writes, resources and prompts are
unavailable. Project names route calls and grant no additional isolation.
Use at most one Spark project. HTTP, governed mode, `--profile`, `--allow-write`
and `--no-connect` are incompatible with this mode. Schema discovery and cube
queries use the startup manifest. Rebuild and restart after schema edits.
Business rules are read from the selected project on each call.

## What the client gets in single-project mode

- **Query tools** — `run_sql`, `dry_run`, `dry_plan`, `query_cube`
- **Schema tools** — `get_mdl`, `list_models`, `describe_model`,
  `get_data_source`, `list_cubes`, `describe_cube`, `list_functions`
- **Knowledge tools** — `get_instructions`, `recall_queries`, `get_context`,
  `describe_schema`, `list_stored_queries`, `list_knowledge`, and
  (behind `--allow-write`) `store_query`
- **Resources** — `wren://mdl`, `wren://instructions`, `wren://project`,
  `wren://agents`, `wren://knowledge/{path}`
- **Prompt** — `wren_workflow`, a ready-made SOP for schema → instructions →
  recall → dry-run → run → store

`get_context` and `list_stored_queries` prefer the `memory` extra (embedding
search, full query history) but fall back to dependency-free reads over
`knowledge/` when it isn't installed — the same degradation `recall_queries`
already does. `describe_schema` needs no extra at all: it's the plain-text
counterpart to `get_mdl`, sized for pasting into an LLM prompt.

See the [CLI reference](../reference/cli.md#wren-serve--mcp-server) for every
flag and tool signature.

## Security notes

Connection credentials are resolved from the profile once at startup and stay
server-side — only SQL text, query results, and metadata cross the MCP
boundary. The server never auto-builds the MDL; if project source files are
newer than `target/mdl.json` it logs a staleness warning but keeps serving the
existing manifest, so re-run `wren context build` after model changes.

The `wren://knowledge/{path}` resource resolves the requested path and
verifies it stays inside the project's `knowledge/` directory before reading
it — a path that would escape (e.g. `../wren_project.yml`) is rejected.

## See also

- [CLI reference — `wren serve`](../reference/cli.md#wren-serve--mcp-server)
- [Manage project](manage_project.md) — project layout and `target/mdl.json`
- [Connect your database](connect.md) — set up the profile the server queries through
