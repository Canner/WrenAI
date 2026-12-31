---
sidebar_label: Connect your database
---

# Connect your database

Wren AI talks to your database through a **profile** — credentials and connection details stored in `~/.wren/profiles.yml`. Once a profile is bound to a project, every CLI command and SDK call uses it.

The flow is the same regardless of which database you use:

1. **Install the connector extra** for your data source.
2. **Create a profile** with `wren profile add` (or let the `onboarding` guide do it).
3. **Bind the profile** to your project with `wren context set-profile`.
4. **Generate the MDL** with the `generate-mdl` guide (or manually).
5. **Start querying.**

If you have an AI coding agent installed, the `/wren` skill drives the whole thing — see [Installation](/oss/get_started/installation).

## Supported data sources

| Data source | Connector extra |
|---|---|
| DuckDB | _(included)_ |
| PostgreSQL | `postgres` |
| MySQL | `mysql` |
| Doris | `mysql` |
| StarRocks | `mysql` |
| BigQuery | `bigquery` |
| Snowflake | `snowflake` |
| ClickHouse | `clickhouse` |
| Trino / Presto | `trino` |
| SQL Server | `mssql` |
| Databricks | `databricks` |
| Redshift | `redshift` |
| Oracle | `oracle` |
| Apache Pinot | `pinot` |
| Athena | `athena` |
| Spark | `spark` |

Install one or more extras together:

```bash
pip install "wrenai[postgres,bigquery,main]"
```

### MySQL, Doris and StarRocks drivers

These connectors use [PyMySQL](https://github.com/PyMySQL/PyMySQL) by default, which needs no system packages. To use [mysqlclient](https://github.com/PyMySQL/mysqlclient) instead, install the `mysqlclient` extra and select it in the profile:

```bash
pip install "wrenai[mysqlclient]"
```

```yaml
driver: mysqlclient
```

With a connection URL, use the `mysql+mysqldb://` scheme. mysqlclient is GPL-licensed and, on Linux and macOS, is compiled against the MySQL client library, so that library and `pkg-config` must be installed first. It is not part of the `all` extra.

## Inspecting connection fields

To see the exact fields required and accepted by a connector, run:

```bash
wren docs connection-info <ds>
```

The output is generated directly from the engine's connection schema, so it always matches the version of `wrenai` you have installed. Examples:

```bash
wren docs connection-info postgres
wren docs connection-info bigquery
wren docs connection-info snowflake
```

Use this instead of memorizing field names — the CLI is the source of truth.

## Creating a profile

The browser UI is the easiest way:

```bash
wren profile add my-db --ui
```

Or use the interactive flow:

```bash
wren profile add my-db --interactive
```

Or import from a YAML file (recommended for agent-driven setups so secrets live in `.env`):

```bash
wren profile add my-db --from-file connection.yml
```

## Verifying the connection

```bash
wren profile debug   # show resolved config (secrets masked)
wren --sql "SELECT 1"
```

If the connection fails, check credentials, network reachability, SSL settings, and IP allowlists on the cloud-database side.

## Binding the profile to a project

```bash
cd ~/my-project
wren context set-profile my-db
```

This writes `profile: my-db` and `data_source: <ds>` into `wren_project.yml`. Future commands in this project always use this profile, regardless of which profile is globally active.

## Next steps

- [Model your business](/oss/guides/model) — let the agent scaffold MDL from your schema
- [Refine answer quality](/oss/guides/refine) — close the loop with memory and instructions
- [Manage project](/oss/guides/manage_project) — multi-environment profile workflow
