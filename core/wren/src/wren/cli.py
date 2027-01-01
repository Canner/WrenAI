"""Wren CLI — SQL transform and execution via the Wren semantic layer."""

from __future__ import annotations

import codecs
import io
import json
import os
import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from typer.core import TyperGroup

from wren._json_values import normalize_value, unique_column_names
from wren.context_cli import context_app
from wren.session_properties import (
    SessionPropertyOpt,
    engine_kwargs,
    parse_session_properties,
)

app = typer.Typer(name="wren", help="Wren Engine CLI", no_args_is_help=False)

_WREN_HOME = Path(os.environ.get("WREN_HOME", str(Path.home() / ".wren"))).expanduser()
_DEFAULT_CONN = _WREN_HOME / "connection_info.json"


# ── File discovery helpers ─────────────────────────────────────────────────


def _require_mdl(mdl: str | None) -> str:
    """Return mdl path — explicit flag or auto-discovered from project root."""
    if mdl is not None:
        return mdl
    try:
        from wren.context import discover_project_path  # noqa: PLC0415

        project_path = discover_project_path()
        target = project_path / "target" / "mdl.json"
        if target.exists():
            return str(target)
        typer.echo(
            f"Error: project found at {project_path} but target/mdl.json missing.\n"
            "  Hint: run `wren context build` first.",
            err=True,
        )
    except SystemExit as e:
        typer.echo(str(e), err=True)
    except Exception as e:
        typer.echo(f"Error discovering project: {e}", err=True)
    raise typer.Exit(1)


def _load_manifest(mdl: str) -> str:
    """Load MDL from a file path or treat as base64 string directly."""
    path = Path(mdl).expanduser()
    if path.suffix.lower() == ".json" and not path.exists():
        typer.echo(f"Error: MDL file not found: {path}", err=True)
        raise typer.Exit(1)
    if path.exists():
        import base64  # noqa: PLC0415

        content = path.read_bytes()
        if path.suffix.lower() == ".json":
            # Raw JSON file — base64-encode it for WrenEngine
            return base64.b64encode(content).decode()
        # Non-.json file — assume it already contains a base64-encoded MDL string
        return content.decode().strip()
    # Not a file path — treat as a raw base64 string passed directly
    return mdl


def _normalize_conn(conn: dict) -> dict:
    """Flatten the ``{"datasource": ..., "properties": {...}}`` envelope.

    MCP / web connection files wrap connection fields under a ``properties``
    key.  This normalises both formats into ``{"datasource": ..., **fields}``.
    """
    if "properties" in conn and isinstance(conn["properties"], dict):
        props = conn["properties"]
        props["datasource"] = conn.get("datasource", props.get("datasource"))
        return props
    return conn


def _load_conn(
    connection_info: str | None,
    connection_file: str | None,
    *,
    required: bool = True,
) -> dict:
    """Load connection dict from inline JSON or file, with ~/.wren auto-discovery.

    If neither --connection-info nor --connection-file is given, looks for
    connection_info.json in ~/.wren.  Raises typer.Exit(1) if required=True and nothing
    is found.
    """
    if connection_info:
        try:
            conn = json.loads(connection_info)
        except json.JSONDecodeError as e:
            typer.echo(f"Error: invalid JSON in --connection-info: {e}", err=True)
            raise typer.Exit(1)
        if not isinstance(conn, dict):
            typer.echo(
                "Error: --connection-info must decode to a JSON object.", err=True
            )
            raise typer.Exit(1)
        return _normalize_conn(conn)

    path_str = connection_file or (
        str(_DEFAULT_CONN) if _DEFAULT_CONN.exists() else None
    )
    if path_str:
        path = Path(path_str).expanduser()
        if not path.exists():
            typer.echo(f"Error: connection file not found: {path_str}", err=True)
            raise typer.Exit(1)
        try:
            conn = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            typer.echo(f"Error: invalid JSON in {path_str}: {e}", err=True)
            raise typer.Exit(1)
        if not isinstance(conn, dict):
            typer.echo(f"Error: {path_str} must contain a JSON object.", err=True)
            raise typer.Exit(1)
        return _normalize_conn(conn)

    if required:
        typer.echo(
            f"Error: --connection-file not specified and '{_DEFAULT_CONN}' not found.",
            err=True,
        )
        raise typer.Exit(1)
    return {}


def _resolve_engine_profile(mdl: str | None) -> tuple[str | None, dict]:
    """Resolve the connection profile for project-context CLI commands.

    Project detection is decoupled from ``--mdl`` shape: ``--mdl`` is a pure
    "which MDL artifact to load" override, project context is determined
    independently by walking up from the MDL path (when it's a real file)
    AND from cwd. Active profile is reserved for the case where neither
    discovery finds a project — preventing ``--mdl <base64>`` or
    ``--mdl /external.json`` from silently bypassing cwd's pin.
    """
    return _resolve_profile_for_engine_project(_discover_project_for_engine(mdl))


def _resolve_profile_for_engine_project(
    project_path: Path | None,
) -> tuple[str | None, dict]:
    """Use the project's pinned profile, or the active profile without a project."""
    from wren.profile import (  # noqa: PLC0415
        get_active_profile,
        resolve_profile_for_project,
    )

    if project_path is None:
        return get_active_profile()
    return resolve_profile_for_project(project_path)


def _discover_project_for_engine(mdl: str | None) -> Path | None:
    """Find the project root for engine commands. Returns ``None`` if no
    project context exists anywhere (caller should fall back to active).

    Resolution order:
      1. If ``--mdl`` is a real file, walk up its directory tree looking
         for ``wren_project.yml``. ``<project>/target/mdl.json`` is a build
         default, not a contract — users may keep MDL elsewhere.
      2. Otherwise (``--mdl`` is base64, points outside a project, or is
         absent), discover from cwd.
    """
    if mdl is not None:
        mdl_path = Path(mdl).expanduser()
        if mdl_path.exists() and mdl_path.is_file():
            for parent in mdl_path.resolve().parents:
                if (parent / "wren_project.yml").exists():
                    return parent
                if parent == Path.home() or parent == parent.parent:
                    break

    try:
        from wren.context import discover_project_path  # noqa: PLC0415

        return discover_project_path()
    except SystemExit:
        return None


def _resolve_datasource(conn_dict: dict, explicit: str | None = None) -> str:
    """Return datasource from explicit arg or connection dict.

    Falls back to the 'datasource' key in *conn_dict*.  The explicit arg is
    only used by ``dry-plan`` which may not have a connection file.
    """
    if explicit:
        return explicit
    ds = conn_dict.get("datasource")
    if ds:
        return ds
    typer.echo(
        "Error: 'datasource' key not found in connection info.",
        err=True,
    )
    raise typer.Exit(1)


def _build_engine(
    mdl: str | None,
    connection_info: str | None,
    connection_file: str | None,
    *,
    conn_required: bool = True,
    datasource: str | None = None,
):
    """Build an engine using explicit connections or the selected project's profile.

    Reuse the discovered project for profile selection and secret expansion so
    an external MDL cannot inherit another project's connection environment.
    """
    from wren.config import load_config  # noqa: PLC0415
    from wren.engine import WrenEngine  # noqa: PLC0415
    from wren.model.data_source import DataSource  # noqa: PLC0415
    from wren.model.error import WrenError  # noqa: PLC0415

    manifest_str = _load_manifest(_require_mdl(mdl))

    # Try project-pinned profile (or fall back to active) when no explicit
    # connection flags given.
    if not connection_info and not connection_file:
        from wren.profile import (  # noqa: PLC0415
            MissingSecretError,
            expand_profile_secrets,
        )

        project_path = _discover_project_for_engine(mdl)
        prof_name, prof_dict = _resolve_profile_for_engine_project(project_path)
        if prof_dict:
            prof_ds = prof_dict.pop("datasource", None)
            ds_str = datasource or prof_ds
            if ds_str is None:
                typer.echo("Error: no datasource in profile or --datasource.", err=True)
                raise typer.Exit(1)
            try:
                ds = DataSource(ds_str.lower())
            except ValueError:
                typer.echo(f"Error: unknown datasource '{ds_str}'", err=True)
                raise typer.Exit(1)
            # Resolve ${VAR} references right before handing the connection
            # info to the engine.  Keep the stored profile untouched so
            # debug output never leaks real secrets.
            try:
                prof_dict = expand_profile_secrets(prof_dict, project_path=project_path)
            except MissingSecretError as e:
                typer.echo(f"Error: {e}", err=True)
                raise typer.Exit(1)
            from pydantic import ValidationError  # noqa: PLC0415

            try:
                config = load_config(_WREN_HOME)
            except (WrenError, OSError) as e:
                typer.echo(f"Error: {e}", err=True)
                raise typer.Exit(1) from e
            try:
                return WrenEngine(
                    manifest_str=manifest_str,
                    data_source=ds,
                    connection_info=prof_dict,
                    config=config,
                )
            except ValidationError as e:
                typer.echo(f"Error: invalid profile connection info: {e}", err=True)
                raise typer.Exit(1)

    # Existing path: explicit flags / legacy connection_info.json
    conn_dict = _load_conn(connection_info, connection_file, required=conn_required)
    ds_str = _resolve_datasource(conn_dict, explicit=datasource)

    try:
        ds = DataSource(ds_str.lower())
    except ValueError:
        typer.echo(f"Error: unknown datasource '{ds_str}'", err=True)
        raise typer.Exit(1)

    try:
        config = load_config(_WREN_HOME)
        return WrenEngine(
            manifest_str=manifest_str,
            data_source=ds,
            connection_info=conn_dict,
            config=config,
        )
    except (WrenError, OSError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e


# ── Shared option types ────────────────────────────────────────────────────

MdlOpt = Annotated[
    Optional[str],
    typer.Option(
        "--mdl",
        "-m",
        help="Path to MDL JSON file or base64 string. Defaults to <project>/target/mdl.json.",
    ),
]
ConnInfoOpt = Annotated[
    Optional[str],
    typer.Option("--connection-info", help="Inline JSON connection string"),
]
ConnFileOpt = Annotated[
    Optional[str],
    typer.Option(
        "--connection-file",
        help=f"Path to JSON connection file. Defaults to {_DEFAULT_CONN}.",
    ),
]
LimitOpt = Annotated[
    Optional[int], typer.Option("--limit", "-l", help="Max rows to return")
]
OutputOpt = Annotated[
    str, typer.Option("--output", "-o", help="Output format: json|csv|table")
]
QuietOpt = Annotated[
    bool,
    typer.Option(
        "--quiet",
        "-q",
        help="Suppress informational tips (e.g. store hints after query).",
    ),
]
ReadOnlyOpt = Annotated[
    bool,
    typer.Option(
        "--read-only", help="Require one governed read-only analytical query."
    ),
]


def _print_store_tip(sql: str) -> None:
    """Print a memory store hint to stderr."""
    escaped = sql.replace("'", "'\\''")
    typer.echo(
        f"\n# To save this query:\n"
        f"# wren memory store --nl '<natural language question>' "
        f"--sql '{escaped}'",
        err=True,
    )


def _maybe_print_store_tip(sql: str, quiet: bool) -> None:
    if quiet:
        return
    from wren.sql_classify import is_exploratory  # noqa: PLC0415

    if not is_exploratory(sql):
        _print_store_tip(sql)


# ── Default command (no subcommand = query) ────────────────────────────────


def _version_callback(value: bool) -> None:
    """Handle ``wren --version`` the idiomatic Typer way.

    ``wren version`` remains for scripts that already use it; ``--version``
    is what most CLI tools expose and what new users try first.
    """
    if not value:
        return
    from wren import __version__  # noqa: PLC0415

    typer.echo(f"wrenai {__version__}")
    raise typer.Exit()


def _use_utf8_stdio() -> None:
    """Switch stdin, stdout and stderr to UTF-8 when they use another encoding.

    On Windows, a piped or redirected stream gets the ANSI code page (e.g.
    cp1252). It can't encode the ``→`` and ``⚠`` in our messages, or CJK text
    from a project or a query result, so writing them to stdout raises
    UnicodeEncodeError partway through a command. stdin is switched too, so
    text piped in (``genbi build --prompt -``) isn't garbled on its way back
    out. Each stream keeps its error handler, which ``reconfigure()`` would
    otherwise reset to ``strict``, and an encoding named in PYTHONIOENCODING
    is left alone, as in Python's UTF-8 mode.
    """
    if os.environ.get("PYTHONIOENCODING", "").partition(":")[0]:
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        reconfigure = getattr(stream, "reconfigure", None)
        if encoding and reconfigure and codecs.lookup(encoding).name != "utf-8":
            try:
                reconfigure(encoding="utf-8", errors=stream.errors)
            except io.UnsupportedOperation:
                pass  # already read from by a program embedding the CLI; leave it


class _Utf8StdioGroup(TyperGroup):
    """Switch the console streams before Click parses the root options.

    ``wren --help`` and ``wren --version`` are printed during that parse,
    before the root callback runs.
    """

    def main(self, *args, **kwargs):
        _use_utf8_stdio()
        return super().main(*args, **kwargs)


@app.callback(cls=_Utf8StdioGroup, invoke_without_command=True)
def main(
    ctx: typer.Context,
    sql: Annotated[
        Optional[str],
        typer.Option(
            "--sql", "-s", help="SQL query to execute (runs query by default)"
        ),
    ] = None,
    mdl: MdlOpt = None,
    connection_info: ConnInfoOpt = None,
    connection_file: ConnFileOpt = None,
    limit: LimitOpt = None,
    output: OutputOpt = "table",
    quiet: QuietOpt = False,
    read_only: ReadOnlyOpt = False,
    session_property: SessionPropertyOpt = None,
    version: Annotated[
        Optional[bool],
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Print the wrenai version and exit.",
        ),
    ] = None,
) -> None:
    """Wren Engine CLI.

    Run with --sql to execute a query using mdl.json and connection_info.json from
    ~/.wren.  Use a subcommand (query / dry-run / dry-plan)
    for explicit control.

    The data source is always read from the 'datasource' field in
    connection_info.json (or the --connection-info / --connection-file value).

    connection_info.json format (flat):

    \b
      {
        "datasource": "mysql",
        "host": "localhost",
        "port": 3306,
        "database": "mydb",
        "user": "root",
        "password": "secret"
      }

    MCP/web envelope format is also accepted:

    \b
      {
        "datasource": "duckdb",
        "properties": { "url": "/path/to/dir", "format": "duckdb" }
      }
    """
    if ctx.invoked_subcommand is not None:
        if read_only:
            typer.echo(
                "Error: place --read-only after the subcommand, e.g. 'wren query --read-only'.",
                err=True,
            )
            raise typer.Exit(2)
        if session_property:
            typer.echo(
                "Error: place --session-property after the subcommand, e.g. 'wren query --session-property ...'.",
                err=True,
            )
            raise typer.Exit(2)
        return
    if sql is None:
        typer.echo(ctx.get_help())
        return
    properties = parse_session_properties(session_property)
    with _build_engine(mdl, connection_info, connection_file) as engine:
        try:
            result = engine.query(
                sql,
                limit=limit,
                **engine_kwargs(properties),
                **({"read_only": True} if read_only else {}),
            )
        except Exception as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)
    _print_result(result, output)
    _maybe_print_store_tip(sql, quiet)


# ── Subcommands ────────────────────────────────────────────────────────────


@app.command(name="governed-stdio", hidden=True)
def governed_stdio(
    project: Annotated[Path, typer.Option("--project")],
):
    """Serve typed, read-only operations for a host-selected project."""
    from wren.declared_defaults import DeclarationError  # noqa: PLC0415
    from wren.governed_stdio import LegacyUnsupported, serve  # noqa: PLC0415

    try:
        serve(project)
    except LegacyUnsupported as refusal:
        typer.echo(f"Governed Wren access is unavailable: {refusal}", err=True)
        raise typer.Exit(1)
    except DeclarationError:
        typer.echo(
            "Governed Wren access is unavailable: the bound project's declared "
            "default rules are invalid; run `wren context validate`.",
            err=True,
        )
        raise typer.Exit(1)
    except Exception:
        typer.echo("Governed Wren access is unavailable.", err=True)
        raise typer.Exit(1)


@app.command()
def query(
    sql: Annotated[str, typer.Option("--sql", "-s", help="SQL query to execute")],
    mdl: MdlOpt = None,
    connection_info: ConnInfoOpt = None,
    connection_file: ConnFileOpt = None,
    limit: LimitOpt = None,
    output: OutputOpt = "table",
    quiet: QuietOpt = False,
    read_only: ReadOnlyOpt = False,
    session_property: SessionPropertyOpt = None,
):
    """Execute a SQL query through the Wren semantic layer."""
    properties = parse_session_properties(session_property)
    with _build_engine(mdl, connection_info, connection_file) as engine:
        try:
            result = engine.query(
                sql,
                limit=limit,
                **engine_kwargs(properties),
                **({"read_only": True} if read_only else {}),
            )
        except Exception as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)
    _print_result(result, output)
    _maybe_print_store_tip(sql, quiet)


@app.command(name="dry-plan")
def dry_plan(
    sql: Annotated[str, typer.Option("--sql", "-s", help="SQL query to plan")],
    datasource: Annotated[
        Optional[str],
        typer.Option(
            "--datasource",
            "-d",
            help="Data source dialect (e.g. duckdb, postgres). Falls back to active profile or connection_info.json.",
        ),
    ] = None,
    mdl: MdlOpt = None,
    connection_file: ConnFileOpt = None,
    session_property: SessionPropertyOpt = None,
):
    """Plan SQL through MDL and print the expanded SQL (no DB required)."""
    from wren.config import load_config  # noqa: PLC0415
    from wren.engine import WrenEngine  # noqa: PLC0415
    from wren.model.data_source import DataSource  # noqa: PLC0415
    from wren.model.error import WrenError  # noqa: PLC0415

    properties = parse_session_properties(session_property)
    manifest_str = _load_manifest(_require_mdl(mdl))

    # Try project-pinned profile (or fall back to active) when no explicit
    # connection flags given.
    if datasource is None and connection_file is None:
        _prof_name, prof_dict = _resolve_engine_profile(mdl)
        if prof_dict:
            prof_ds = prof_dict.pop("datasource", None)
            if prof_ds is None:
                typer.echo(
                    "Error: no datasource in resolved profile "
                    "(project-pinned or active).",
                    err=True,
                )
                raise typer.Exit(1)
            try:
                ds = DataSource(prof_ds.lower())
            except ValueError:
                typer.echo(f"Error: unknown datasource '{prof_ds}'", err=True)
                raise typer.Exit(1)
            try:
                config = load_config(_WREN_HOME)
            except (WrenError, OSError) as e:
                typer.echo(f"Error: {e}", err=True)
                raise typer.Exit(1) from e
            with WrenEngine(
                manifest_str=manifest_str,
                data_source=ds,
                connection_info={},
                config=config,
            ) as engine:
                try:
                    result = engine.dry_plan(sql, **engine_kwargs(properties))
                    typer.echo(result)
                except Exception as e:
                    typer.echo(f"Error: {e}", err=True)
                    raise typer.Exit(1)
            return

    conn_dict = (
        _load_conn(None, connection_file, required=False) if datasource is None else {}
    )
    ds_str = _resolve_datasource(conn_dict, explicit=datasource)

    try:
        ds = DataSource(ds_str.lower())
    except ValueError:
        typer.echo(f"Error: unknown datasource '{ds_str}'", err=True)
        raise typer.Exit(1)

    try:
        config = load_config(_WREN_HOME)
    except (WrenError, OSError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e

    with WrenEngine(
        manifest_str=manifest_str, data_source=ds, connection_info={}, config=config
    ) as engine:
        try:
            result = engine.dry_plan(sql, **engine_kwargs(properties))
            typer.echo(result)
        except Exception as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)


@app.command(name="dry-run")
def dry_run(
    sql: Annotated[str, typer.Option("--sql", "-s", help="SQL query to dry-run")],
    mdl: MdlOpt = None,
    connection_info: ConnInfoOpt = None,
    connection_file: ConnFileOpt = None,
    session_property: SessionPropertyOpt = None,
):
    """Dry-run SQL against the data source (parse + validate, no results returned)."""
    properties = parse_session_properties(session_property)
    with _build_engine(mdl, connection_info, connection_file) as engine:
        try:
            engine.dry_run(sql, **engine_kwargs(properties))
            typer.echo("OK")
        except Exception as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)


# ── Output formatting ──────────────────────────────────────────────────────


def _print_result(table, output: str) -> None:
    output = output.lower()
    if output not in {"json", "csv", "table"}:
        typer.echo(
            f"Error: unsupported output format '{output}'. Use json, csv, or table.",
            err=True,
        )
        raise typer.Exit(1)
    if output == "json":
        table = table.rename_columns(unique_column_names(table.column_names))
        # Serialize from Arrow, not pandas: DataFrame.to_json turns dates and
        # timestamps into epoch numbers and nullable integers into floats.
        typer.echo(
            "\n".join(
                json.dumps(normalize_value(row), default=str)
                for row in table.to_pylist()
            )
        )
    elif output == "csv":
        try:
            df = table.to_pandas()
            typer.echo(df.to_csv(index=False))
        except Exception:
            typer.echo(str(table))
    else:
        try:
            df = table.to_pandas()
            typer.echo(df.to_string(index=False))
        except Exception:
            typer.echo(str(table))


@app.command()
def version():
    """Print the wrenai version."""
    from wren import __version__  # noqa: PLC0415

    typer.echo(f"wrenai {__version__}")


# ── Docs subcommand ───────────────────────────────────────────────────────

from wren.docs_cli import docs_app  # noqa: E402, PLC0415

app.add_typer(docs_app)

from wren.ask_cli import ask as _ask_command  # noqa: E402, PLC0415
from wren.cube_cli import cube_app  # noqa: E402, PLC0415
from wren.skills_cli import skills_app  # noqa: E402, PLC0415
from wren.utils_cli import utils_app  # noqa: E402, PLC0415

app.command(name="ask")(_ask_command)

app.add_typer(context_app)
app.add_typer(cube_app)
app.add_typer(utils_app)
app.add_typer(skills_app)

# The `memory` subcommand group is always registered: `wren memory store`
# writes knowledge/sql/*.md without the optional `memory` extra, and the
# lancedb-backed commands degrade with a clear "install wren[memory]" message.
# Importing memory_app stays light — lancedb / the heavy ML stack are imported
# lazily inside the commands that need them, never at CLI startup.
from wren.memory.cli import memory_app  # noqa: E402

app.add_typer(memory_app)

from wren.genbi.cli import genbi_app  # noqa: PLC0415, E402
from wren.profile_cli import profile_app  # noqa: PLC0415, E402

app.add_typer(genbi_app)
app.add_typer(profile_app)

from wren.serve_cli import serve_app  # noqa: PLC0415, E402

app.add_typer(serve_app)

from wren.cloud_cli import cloud_app  # noqa: PLC0415, E402

app.add_typer(cloud_app)


if __name__ == "__main__":
    app()
