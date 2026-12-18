import json
from unittest.mock import Mock

import pytest
import requests

from wren import ontology_generation as gen

pytestmark = pytest.mark.unit


def response(status, body=None, after=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(
        body or {"choices": [{"message": {"content": "{}"}}]}
    ).encode()
    if after:
        r.headers["Retry-After"] = after
    return r


@pytest.fixture
def api(monkeypatch):
    post, sleep = Mock(), Mock()
    monkeypatch.setenv("OPENAI_API_KEY", "PRIVATE_SENTINEL")
    monkeypatch.setattr(gen.requests, "post", post)
    monkeypatch.setattr(gen.time, "sleep", sleep)
    monkeypatch.setattr(gen.random, "uniform", lambda a, b: 0)
    return post, sleep


def test_retry_identical_request_with_backoff(api, caplog):
    post, sleep = api
    post.side_effect = [
        response(503),
        response(429, after="8"),
        requests.Timeout(),
        response(200),
    ]
    assert gen.complete("model", "instruction", {"field": "sensitive-input"}) == {}
    assert [c.args[0] for c in sleep.call_args_list] == [1, 8, 4]
    assert post.call_args_list == [post.call_args] * 4
    assert (
        "PRIVATE_SENTINEL" not in caplog.text and "sensitive-input" not in caplog.text
    )


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_exhausted_request_propagates_error(api, status):
    post, sleep = api
    post.return_value = response(status, after="invalid")
    with pytest.raises(requests.HTTPError):
        gen.complete("model", "instruction", {})
    assert post.call_count == 4 and sleep.call_count == 3


@pytest.mark.parametrize(
    "failure",
    [
        response(400),
        response(401),
        response(429, {"error": {"code": "insufficient_quota"}}),
        response(503, after="120"),
        requests.exceptions.SSLError(),
    ],
)
def test_permanent_failures_or_excessive_wait_stop(api, failure):
    post, sleep = api
    post.side_effect = [failure]
    with pytest.raises(requests.RequestException):
        gen.complete("model", "instruction", {})
    sleep.assert_not_called()
    assert post.call_count == 1


def test_transient_connection_error_and_date(api, monkeypatch):
    post, sleep = api
    monkeypatch.setattr(gen.time, "time", lambda: 0)
    post.side_effect = [
        requests.ConnectionError(),
        response(503, after="Thu, 01 Jan 1970 00:00:09 GMT"),
        response(200),
    ]
    assert gen.complete("model", "instruction", {}) == {}
    assert [c.args[0] for c in sleep.call_args_list] == [1, 9]
