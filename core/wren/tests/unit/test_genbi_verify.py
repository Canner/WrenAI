"""Behavior tests for `wren genbi verify` and `wren genbi open`."""

from __future__ import annotations

import http.client
import http.server
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from wren.cli import app
from wren.genbi.cli import _make_preview_server
from wren.genbi.verify import verify_app

runner = CliRunner()

pytestmark = pytest.mark.unit


def _make_project_with_app(
    tmp_path: Path,
    *,
    register: bool = True,
    data_mode: str = "snapshot",
    index_html: bool = True,
    mdl_json: bool = True,
    data_asset: bool = True,
) -> Path:
    (tmp_path / "wren_project.yml").write_text(
        'schema_version: 2\nname: test_proj\nversion: "1.0"\n'
        "catalog: wren\nschema: public\ndata_source: duckdb\n"
    )
    app_dir = tmp_path / "apps" / "myapp"
    app_dir.mkdir(parents=True)
    if index_html:
        (app_dir / "index.html").write_text("<html><body>GenBI</body></html>")
    if mdl_json:
        (app_dir / "mdl.json").write_text(
            json.dumps({"catalog": "wren", "schema": "public", "models": [{}]})
        )
    if data_asset:
        (app_dir / "data").mkdir()
        (app_dir / "data" / "orders.parquet").write_bytes(b"PAR1fake")
    if register:
        result = runner.invoke(
            app,
            [
                "genbi",
                "register",
                "myapp",
                "--data-mode",
                data_mode,
                "-p",
                str(tmp_path),
            ],
        )
        assert result.exit_code == 0, result.output
    return tmp_path


def _status(project: Path) -> str:
    index = yaml.safe_load((project / ".wren" / "apps.yml").read_text())
    return index["apps"]["myapp"]["status"]


# ── Tracer bullet ──────────────────────────────────────────────────────────


def test_verify_passes_and_flips_status_to_built(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path)

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code == 0, result.output
    assert _status(project) == "built"


def test_verify_fails_on_missing_index_html(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, index_html=False)

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "index.html" in result.output
    assert _status(project) == "scaffolded"  # not flipped


def test_verify_fails_on_invalid_mdl_json(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, mdl_json=False)
    (project / "apps" / "myapp" / "mdl.json").write_text("{not json")

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "mdl.json" in result.output
    assert _status(project) == "scaffolded"


def test_verify_snapshot_requires_data_asset(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, data_asset=False)

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "data asset" in result.output
    assert _status(project) == "scaffolded"


def test_verify_unregistered_app_errors(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, register=False)

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "not registered" in result.output


def test_open_unregistered_app_errors(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, register=False)

    result = runner.invoke(app, ["genbi", "open", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "not registered" in result.output


def test_verify_live_app_does_not_require_data_asset(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, data_mode="live", data_asset=False)

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code == 0, result.output
    assert _status(project) == "built"


def test_verify_fails_on_inlined_connection_credentials(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, data_mode="live", data_asset=False)
    (project / "apps" / "myapp" / "config.js").write_text(
        'const DB = "postgres://admin:s3cretpw@db.internal:5432/prod";'
    )

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "secret" in result.output.lower() or "credential" in result.output.lower()
    assert "config.js" in result.output
    assert _status(project) == "scaffolded"


def test_verify_fails_on_inlined_password_assignment(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path, data_mode="live", data_asset=False)
    (project / "apps" / "myapp" / "settings.json").write_text(
        '{"host": "db.internal", "password": "hunter2hunter2"}'
    )

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "settings.json" in result.output
    assert _status(project) == "scaffolded"


def test_verify_snapshot_app_with_secret_also_fails(tmp_path: Path) -> None:
    project = _make_project_with_app(tmp_path)  # snapshot, complete
    (project / "apps" / "myapp" / "index.html").write_text(
        '<script>const k = "AKIAIOSFODNN7EXAMPLE";</script>'
    )

    result = runner.invoke(app, ["genbi", "verify", "myapp", "-p", str(project)])

    assert result.exit_code != 0
    assert "index.html" in result.output


def test_verify_fails_closed_on_unknown_data_mode(tmp_path: Path) -> None:
    # a typo'd mode must NOT silently skip the snapshot data-asset check
    result = verify_app(tmp_path, data_mode="snapsho")
    assert not result.passed
    assert any("unknown data_mode" in f for f in result.failures)


def _otherwise_valid_snapshot_app(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "mdl.json").write_text('{"models": []}')
    (tmp_path / "data.parquet").write_bytes(b"PAR1")  # snapshot asset
    return tmp_path


@pytest.mark.parametrize(
    "filename, contents",
    [
        # .ts / .yaml are NOT in any web allowlist but are scanned (default-deny)
        ("config.ts", 'export const DB = "postgres://user:p4ssword@host/db";\n'),
        ("settings.yaml", 'password: "s3cretValue123"\n'),
    ],
)
def test_verify_scans_non_weblike_files_for_secrets(
    tmp_path: Path, filename: str, contents: str
) -> None:
    app = _otherwise_valid_snapshot_app(tmp_path)
    (app / filename).write_text(contents)

    result = verify_app(app, data_mode="snapshot")

    assert not result.passed
    assert any(filename in f for f in result.failures), result.failures


def test_verify_rejects_dotenv_by_presence(tmp_path: Path) -> None:
    # a .env file must fail the gate on presence alone — even content the
    # narrow patterns wouldn't recognize, and even though wrangler would
    # otherwise ship the whole folder.
    app = _otherwise_valid_snapshot_app(tmp_path)
    (app / ".env").write_text("API_KEY=plain_unquoted_value\n")

    result = verify_app(app, data_mode="snapshot")

    assert not result.passed
    assert any(".env" in f for f in result.failures), result.failures


def test_verify_does_not_scan_binary_data_assets(tmp_path: Path) -> None:
    # a parquet whose bytes happen to contain a secret-like run must not be
    # read/flagged — binary/data formats are skipped to avoid false positives.
    app = _otherwise_valid_snapshot_app(tmp_path)
    (app / "data.parquet").write_bytes(b'password="s3cretValue123"\x00PAR1')

    result = verify_app(app, data_mode="snapshot")

    assert result.passed, result.failures


def test_verify_scans_utf8_files_for_secrets_with_non_utf8_default_encoding(
    tmp_path: Path, cp1252_default_encoding
) -> None:
    # "à" is C3 A0 in UTF-8; read as cp1252 the A0 becomes a no-break space,
    # which splits the password so the connection-string pattern misses it.
    app = _otherwise_valid_snapshot_app(tmp_path)
    (app / "config.js").write_bytes(
        'const DB = "postgres://admin:pàssw0rd@db.internal/prod";\n'.encode("utf-8")
    )

    result = verify_app(app, data_mode="snapshot")

    assert not result.passed
    assert any("config.js" in f for f in result.failures), result.failures


def _serve_in_thread(app_dir: Path, host: str = "127.0.0.1"):
    @contextmanager
    def _ctx():
        server = _make_preview_server(app_dir, host=host, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    return _ctx()


def test_open_preview_server_supports_byte_ranges(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEF"
    (tmp_path / "index.html").write_text("<html>ok</html>")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "orders.parquet").write_bytes(payload)

    with _serve_in_thread(tmp_path) as (host, port):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/data/orders.parquet")
            full = conn.getresponse()
            assert full.status == 200
            assert full.getheader("Accept-Ranges") == "bytes"
            assert full.read() == payload

            conn.request("GET", "/data/orders.parquet", headers={"Range": "bytes=4-9"})
            partial = conn.getresponse()
            assert partial.status == 206
            assert partial.getheader("Content-Range") == "bytes 4-9/16"
            assert partial.getheader("Content-Length") == "6"
            assert partial.getheader("Accept-Ranges") == "bytes"
            assert partial.read() == b"456789"

            conn.request("GET", "/data/orders.parquet", headers={"Range": "bytes=-4"})
            suffix = conn.getresponse()
            assert suffix.status == 206
            assert suffix.getheader("Content-Range") == "bytes 12-15/16"
            assert suffix.read() == b"CDEF"

            conn.request(
                "GET", "/data/orders.parquet", headers={"Range": "bytes=12-999"}
            )
            clamped = conn.getresponse()
            assert clamped.status == 206
            assert clamped.getheader("Content-Range") == "bytes 12-15/16"
            assert clamped.read() == b"CDEF"

            conn.request("HEAD", "/data/orders.parquet", headers={"Range": "bytes=0-3"})
            head = conn.getresponse()
            assert head.status == 206
            assert head.getheader("Content-Range") == "bytes 0-3/16"
            assert head.getheader("Content-Length") == "4"
            assert head.read() == b""

            conn.request(
                "GET", "/data/orders.parquet", headers={"Range": "bytes=100-105"}
            )
            oob = conn.getresponse()
            assert oob.status == 416
            assert oob.getheader("Content-Range") == "bytes */16"
            oob.read()
        finally:
            conn.close()


def test_open_preview_server_handles_huge_byte_range_bounds(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEF"
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "orders.parquet").write_bytes(payload)
    huge_nines = "9" * 4305
    huge_zeros = "0" * 4305

    with _serve_in_thread(tmp_path) as (host, port):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": f"bytes=0-{huge_nines}"},
            )
            clamped_end = conn.getresponse()
            assert clamped_end.status == 206
            assert clamped_end.getheader("Content-Range") == "bytes 0-15/16"
            assert clamped_end.read() == payload

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": f"bytes={huge_zeros}-3"},
            )
            zero_padded = conn.getresponse()
            assert zero_padded.status == 206
            assert zero_padded.getheader("Content-Range") == "bytes 0-3/16"
            assert zero_padded.read() == b"0123"

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": f"bytes=-{huge_nines}"},
            )
            huge_suffix = conn.getresponse()
            assert huge_suffix.status == 206
            assert huge_suffix.getheader("Content-Range") == "bytes 0-15/16"
            assert huge_suffix.read() == payload

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": f"bytes={huge_nines}-"},
            )
            huge_start = conn.getresponse()
            assert huge_start.status == 416
            assert huge_start.getheader("Content-Range") == "bytes */16"
            huge_start.read()

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": f"bytes=-{huge_zeros}"},
            )
            zero_suffix = conn.getresponse()
            assert zero_suffix.status == 416
            assert zero_suffix.getheader("Content-Range") == "bytes */16"
            zero_suffix.read()
        finally:
            conn.close()


def test_open_preview_server_directory_range_without_index_pages_attr(
    tmp_path: Path, monkeypatch
) -> None:
    # Python 3.11 SimpleHTTPRequestHandler lacks index_pages (added in 3.12).
    (tmp_path / "index.html").write_text("<html>ok</html>")
    monkeypatch.delattr(
        http.server.SimpleHTTPRequestHandler, "index_pages", raising=False
    )

    with _serve_in_thread(tmp_path) as (host, port):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/", headers={"Range": "bytes=0-4"})
            resp = conn.getresponse()
            assert resp.status == 206
            assert resp.getheader("Content-Range") == "bytes 0-4/15"
            assert resp.read() == b"<html"
        finally:
            conn.close()


def test_open_preview_server_if_range_validation(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEF"
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "orders.parquet").write_bytes(payload)

    with _serve_in_thread(tmp_path) as (host, port):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("HEAD", "/data/orders.parquet")
            head = conn.getresponse()
            head.read()
            last_modified = head.getheader("Last-Modified")
            assert last_modified is not None

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": "bytes=0-3", "If-Range": last_modified},
            )
            matched = conn.getresponse()
            assert matched.status == 206
            assert matched.getheader("Content-Range") == "bytes 0-3/16"
            assert matched.read() == b"0123"

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={
                    "Range": "bytes=0-3",
                    "If-Range": "Wed, 21 Oct 2015 07:28:00 GMT",
                },
            )
            stale = conn.getresponse()
            assert stale.status == 200
            assert stale.read() == payload

            conn.request(
                "GET",
                "/data/orders.parquet",
                headers={"Range": "bytes=0-3", "If-Range": '"etag-unsupported"'},
            )
            etag = conn.getresponse()
            assert etag.status == 200
            assert etag.read() == payload
        finally:
            conn.close()


def test_open_cli_forwards_host_and_port(tmp_path: Path, monkeypatch) -> None:
    project = _make_project_with_app(tmp_path)
    recorded: dict[str, object] = {}

    class _FakeServer:
        server_address = ("0.0.0.0", 4321)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def serve_forever(self):
            raise KeyboardInterrupt

    def _fake_make_server(app_dir, *, host: str = "127.0.0.1", port: int = 0):
        recorded["app_dir"] = app_dir
        recorded["host"] = host
        recorded["port"] = port
        return _FakeServer()

    monkeypatch.setattr("wren.genbi.cli._make_preview_server", _fake_make_server)

    result = runner.invoke(
        app,
        [
            "genbi",
            "open",
            "myapp",
            "--host",
            "0.0.0.0",
            "--port",
            "4321",
            "-p",
            str(project),
        ],
    )

    assert result.exit_code == 0, result.output
    assert recorded == {
        "app_dir": project / "apps" / "myapp",
        "host": "0.0.0.0",
        "port": 4321,
    }
    assert "http://0.0.0.0:4321/" in result.output
