import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

from pydantic import SecretStr

_MODEL_DIR = Path(__file__).resolve().parents[2] / "src" / "wren" / "model"
_SECRET = "UNIT_TEST_SECRET_DO_NOT_USE"
_OTHER_SECRET = "UNIT_TEST_OTHER_SECRET_DO_NOT_USE"
_NESTED_SECRET = "UNIT_TEST_NESTED_SECRET_DO_NOT_USE"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_model_module():
    wren_pkg = types.ModuleType("wren")
    wren_pkg.__path__ = []
    model_pkg = types.ModuleType("wren.model")
    model_pkg.__path__ = [str(_MODEL_DIR)]
    loaded_names = []
    with patch.dict(sys.modules, {"wren": wren_pkg, "wren.model": model_pkg}):
        _load_module("wren.model.error", _MODEL_DIR / "error.py")
        loaded_names.append("wren.model.error")
        target = "wren.model._connection_key_test"
        module = _load_module(target, _MODEL_DIR / "__init__.py")
        loaded_names.append(target)
    for name in loaded_names:
        sys.modules.pop(name, None)
    return module


_model = _load_model_module()
BaseConnectionInfo = _model.BaseConnectionInfo
PostgresConnectionInfo = _model.PostgresConnectionInfo


class NestedSecretConnectionInfo(BaseConnectionInfo):
    kwargs: dict[str, SecretStr]


def _assert_no_secret(key: str, secret: str) -> None:
    if secret in key:
        raise AssertionError("plaintext secret leaked into connection key")


def _postgres(password: str) -> PostgresConnectionInfo:
    return PostgresConnectionInfo(
        host="db.internal",
        port="5432",
        user="analyst",
        password=SecretStr(password),
        database="analytics",
    )


def test_to_key_string_fingerprints_secret_without_revealing_it():
    key = _postgres(_SECRET).to_key_string()

    _assert_no_secret(key, _SECRET)
    decoded = json.loads(key)
    assert decoded["password"].startswith("sha256:")
    assert decoded["host"] == "db.internal"
    assert decoded["port"] == "5432"
    assert decoded["user"] == "analyst"
    assert decoded["database"] == "analytics"


def test_to_key_string_is_stable_but_secret_specific():
    first = _postgres(_SECRET).to_key_string()
    second = _postgres(_SECRET).to_key_string()
    different = _postgres(_OTHER_SECRET).to_key_string()

    assert first == second
    assert first != different
    _assert_no_secret(different, _OTHER_SECRET)


def test_to_key_string_fingerprints_nested_secrets():
    key = NestedSecretConnectionInfo(
        kwargs={"token": SecretStr(_NESTED_SECRET)}
    ).to_key_string()

    _assert_no_secret(key, _NESTED_SECRET)
    assert json.loads(key)["kwargs"]["token"].startswith("sha256:")
