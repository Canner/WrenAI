# OSS Wren plugin for Google Antigravity

Connects Antigravity to a local Wren project over MCP. The plugin starts the
open-source Wren engine on your machine (`wren serve mcp`, stdio, no network
listener), so queries go through your semantic layer and business rules.

It adds one [MCP Apps](https://github.com/modelcontextprotocol/ext-apps) tool,
`show_html`: Wren runs the SQL, and the agent writes the HTML that draws the
rows inline in the chat. No chart library is bundled.

For Wren AI Cloud or a self-hosted Wren AI install, use the Wren AI plugin in
the Antigravity Marketplace instead.

## Requirements

- Antigravity (app or `agy` CLI)
- [`uv`](https://docs.astral.sh/uv/) on `PATH`; the plugin runs `wrenai` with it
- A Wren project with a built `target/mdl.json` (`wren context build`) and a
  Wren home folder holding a profile for its data source

## Install

```bash
git clone https://github.com/Canner/WrenAI
```

The plugin installs `wrenai[mcp]` only. If your data source needs an extra (for
example `postgres`), first change `wrenai[mcp]==0.18.0` in
`WrenAI/integrations/antigravity/mcp_config.json` to
`wrenai[mcp,postgres]==0.18.0`. Antigravity runs its own copy of the plugin, so
reinstall after any later edit.

```bash
agy plugin install WrenAI/integrations/antigravity
```

Then open Customizations > Plugins > OSS Wren in Antigravity, fill in the two
settings and enable the plugin:

| Setting | Value |
|---|---|
| `WREN_PROJECT_DIR` | Absolute path to the folder with `wren_project.yml` |
| `WREN_HOME_DIR` | Absolute path to the folder holding `profiles.yml` (for example `/Users/you/.wren`; `~` is not expanded) |

After reinstalling, quit Antigravity fully: a running MCP server keeps the old
tool list.

## Test

```bash
uv run --no-project --python 3.12 --with "wrenai[mcp]==0.18.0" --with pytest pytest integrations/antigravity/tests
```

## Layout

| Path | What |
|---|---|
| `.antigravity-plugin/plugin.json` | Plugin manifest |
| `mcp_config.json` | Starts the server with `uv run` and declares the two settings |
| `server/wren_apps.py` | `wren serve mcp` plus `show_html` and its `ui://` resource |
| `server/view.html` | The `ui://` view: MCP Apps handshake, then the agent's HTML rendered in place with the rows as `window.wren` |
| `tests/` | Tests for `show_html` |
| `skills/wren-semantic-analytics/` | Agent skill: how to use the Wren tools |
