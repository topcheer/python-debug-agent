"""Runtime switch: the process-wide on/off gate - mirrors go-debug-agent runtime_switch_test.go.

The gate is process-wide, so every test starts from a fresh switch (open, not
opted in) and stops the switch-file poller when it ends. The HTTP scenarios run
against all four mounts (Flask, FastAPI, Starlette, Django) through one uniform
client; no test calls a real LLM.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import pytest

import debug_agent
from debug_agent import middleware as mw
from debug_agent import runtime_switch as rs
from debug_agent.engine import DebugEngine
from debug_agent.inspectors import metric_history as mh
from tests.conftest import make_config

SWITCH_TIMEOUT = 3.0  # the poller (1 s) must notice a change within ~3 s

# Endpoints that must all disappear when the gate closes, with the status each
# answers while the agent is open.
AGENT_PATHS = [
    ("GET", "/agent", 200),
    ("GET", "/agent/", 200),
    ("GET", "/agent/api/health", 200),
    ("GET", "/agent/api/tools", 200),
    ("POST", "/agent/api/clear", 400),        # empty body is rejected before the LLM is used
    ("POST", "/agent/api/chat", 400),
    ("OPTIONS", "/agent/api/chat", 204),
]


@pytest.fixture(autouse=True)
def switch():
    """A fresh switch per test: open and not opted in, no poller left behind."""
    rs._reset_runtime_switch(False)
    yield rs
    rs._reset_runtime_switch(False)


# ---------- one client API for every mount ----------


def _header(headers, name):
    return headers.get(name)  # case-insensitive on Werkzeug, Starlette and Django


class MountClient:
    """(status, headers, body) for a request, whichever framework answers it."""

    def __init__(self, kind, raw):
        self.kind = kind
        self.raw = raw

    def request(self, method, path, body=None, headers=None):
        headers = headers or {}
        if self.kind == "flask":
            res = self.raw.open(path, method=method, json=body, headers=headers)
        elif self.kind == "django":
            environ = {"HTTP_" + k.upper().replace("-", "_"): v for k, v in headers.items()}
            data = json.dumps(body) if body is not None else None
            res = self.raw.generic(method, path, data=data, content_type="application/json", **environ)
        else:
            res = self.raw.request(method, path, json=body, headers=headers)
        if self.kind == "flask":
            body_bytes = res.data
        elif self.kind == "django" and res.streaming:
            body_bytes = b"".join(res.streaming_content)
        else:
            body_bytes = res.content
        return res.status_code, res.headers, body_bytes


def _flask_client(config):
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(config))
    return MountClient("flask", app.test_client())


def _fastapi_client(config):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    app = fastapi.FastAPI()
    app.include_router(mw.create_fastapi_router(config))
    return MountClient("fastapi", TestClient(app))


def _starlette_client(config):
    starlette = pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    host = Starlette(routes=[Mount(config.base_path, app=mw.create_starlette_app(config))])
    return MountClient("starlette", TestClient(host))


def _django_client(config):
    django = pytest.importorskip("django")

    from django.conf import settings

    if not settings.configured:
        settings.configure(
            ALLOWED_HOSTS=["*"],
            ROOT_URLCONF="tests.django_test_urls",
            MIDDLEWARE=[],
            INSTALLED_APPS=[],
        )
        django.setup()

    import tests.django_test_urls as urlconf
    from django.test import Client
    from django.urls import clear_url_caches

    urlconf.urlpatterns = mw.create_django_urls(config)
    clear_url_caches()
    return MountClient("django", Client())


MOUNTS = {"flask": _flask_client, "fastapi": _fastapi_client, "starlette": _starlette_client, "django": _django_client}


@pytest.fixture(params=list(MOUNTS))
def mount(request):
    """(mount name, client factory)."""
    return request.param, MOUNTS[request.param]


def agent_paths(mount_name):
    """Django mounts the UI at ``/agent/`` only; every other path is identical on all mounts."""
    return [p for p in AGENT_PATHS if not (mount_name == "django" and p[1] == "/agent")]


def _wait_until(condition, message, timeout=SWITCH_TIMEOUT):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(message)
        time.sleep(0.02)


# ---------- parsing ----------


@pytest.mark.parametrize("content,expected", [
    ("true", True), ("TRUE\n", True), (" 1 ", True), ("Yes", True), ("on", True), ("Enabled", True),
    ("false", False), ("0", False), ("No", False), ("OFF", False), ("\tdisabled\n", False),
])
def test_parse_switch_content_accepts_every_documented_spelling(tmp_path, content, expected):
    file = tmp_path / "enabled"
    file.write_text(content)
    assert rs.parse_switch_content(rs.read_switch_file(str(file))) is expected


@pytest.mark.parametrize("content", ["", "  ", "maybe", "true false", "2", "enabled=true"])
def test_parse_switch_content_rejects_anything_else(content):
    assert rs.parse_switch_content(content) is None


def test_unreadable_switch_file_reports_nothing(tmp_path):
    assert rs.read_switch_file(str(tmp_path / "missing")) is None
    assert rs.read_switch_file(str(tmp_path)) is None  # a directory cannot be read as a file


# ---------- 1. no opt-in ----------


def test_switch_needs_opt_in(mount):
    name, build = mount
    c = build(make_config())
    assert debug_agent.set_enabled(False) is False
    assert mw.set_enabled(False) is False
    assert debug_agent.is_enabled() is True
    assert mw.is_enabled() is True
    for method, path, status in agent_paths(name):
        assert c.request(method, path)[0] == status, (method, path)
    assert len(c.request("GET", "/agent/api/tools")[2]) > 0


def test_exports_come_from_the_package_root_and_the_middleware_module():
    assert debug_agent.set_enabled is mw.set_enabled is rs.set_enabled
    assert debug_agent.is_enabled is mw.is_enabled is rs.is_enabled
    assert "set_enabled" in debug_agent.__all__ and "is_enabled" in debug_agent.__all__


# ---------- 2. opt-in, driven through the API ----------


def test_switch_toggles_every_endpoint(mount, chat_calls):
    name, build = mount
    c = build(make_config(runtime_toggle=True))
    before = {(m, p): c.request(m, p)[0] for m, p, _ in agent_paths(name)}
    assert before == {(m, p): s for m, p, s in agent_paths(name)}

    assert debug_agent.set_enabled(False) is True
    assert debug_agent.is_enabled() is False
    for method, path, _ in agent_paths(name):
        status, headers, body = c.request(method, path)
        assert status == 404, (method, path, status)
        if name != "flask":  # Flask's abort(404) renders the host application's not-found page
            assert not body, (method, path)  # a plain 404: nothing of the agent is visible
        assert _header(headers, "Access-Control-Allow-Origin") is None, (method, path)
    assert chat_calls == []

    assert debug_agent.set_enabled(True) is True
    assert debug_agent.is_enabled() is True
    assert {(m, p): c.request(m, p)[0] for m, p, _ in agent_paths(name)} == before


def test_second_mount_keeps_the_closed_gate(mount):
    name, build = mount
    first = build(make_config(runtime_toggle=True))
    assert debug_agent.set_enabled(False) is True

    # A second mount in the same process (another base path, a test, an app that
    # mounts twice) must behave like the first configuration won.
    second = build(make_config(runtime_toggle=True, base_path="/debug"))
    assert debug_agent.is_enabled() is False
    if name != "django":  # Django's test urlconf holds one mount at a time
        assert second.request("GET", "/debug/api/health")[0] == 404
    # Mounting again (a third engine) keeps the closed state as well.
    first = build(make_config(runtime_toggle=True))
    assert debug_agent.is_enabled() is False
    assert first.request("GET", "/agent/api/health")[0] == 404
    assert debug_agent.set_enabled(True) is True
    assert first.request("GET", "/agent/api/health")[0] == 200


def test_a_recreated_engine_keeps_the_closed_gate():
    debug_agent.setup(make_config(runtime_toggle=True))
    assert debug_agent.set_enabled(False) is True
    debug_agent.setup(make_config(runtime_toggle=True))  # engine re-created (reload, second app)
    assert debug_agent.is_enabled() is False


def test_second_mount_does_not_reread_the_switch_file(tmp_path):
    file = tmp_path / "enabled"
    file.write_text("true\n")
    _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert debug_agent.is_enabled() is True

    debug_agent.set_enabled(False)  # programmatic: sticks while the file content is unchanged
    file.write_text("false\n")  # not yet polled
    _fastapi_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert rs._thread is not None and rs._thread.is_alive()  # still the FIRST poller
    assert debug_agent.is_enabled() is False  # a later mount neither re-reads the file nor starts a second poller
    assert [t.name for t in threading.enumerate() if t.name == rs.SWITCH_THREAD_NAME] == [rs.SWITCH_THREAD_NAME]


def test_set_enabled_reports_applied_even_when_the_state_does_not_change(switch):
    switch._reset_runtime_switch(True)
    assert debug_agent.set_enabled(True) is True   # already open: applied, nothing to do
    assert debug_agent.set_enabled(False) is True
    assert debug_agent.set_enabled(False) is True


def test_closed_gate_precedes_auth(mount):
    name, build = mount
    c = build(make_config(runtime_toggle=True, api_key="secret"))
    assert c.request("GET", "/agent/api/health")[0] == 401                      # open, no key
    assert c.request("GET", "/agent/api/health", headers={"X-API-Key": "secret"})[0] == 200
    assert c.request("OPTIONS", "/agent/api/chat")[0] == 204

    debug_agent.set_enabled(False)
    # A closed agent answers 404 with AND without the key: nothing reveals that it exists.
    assert c.request("GET", "/agent/api/health")[0] == 404
    assert c.request("GET", "/agent/api/health", headers={"X-API-Key": "secret"})[0] == 404
    assert c.request("GET", "/agent/api/health?api_key=secret")[0] == 404
    assert c.request("GET", "/agent")[0] == 404
    assert c.request("OPTIONS", "/agent/api/chat")[0] == 404

    debug_agent.set_enabled(True)
    assert c.request("GET", "/agent/api/health")[0] == 401
    assert c.request("GET", "/agent/api/health", headers={"X-API-Key": "secret"})[0] == 200


def test_closed_gate_precedes_rate_limit_and_body_limit(mount, chat_calls):
    name, build = mount
    c = build(make_config(runtime_toggle=True, rate_limit_per_minute=1))
    assert c.request("POST", "/agent/api/chat", body={"message": "hi"})[0] == 200  # first hit: the budget

    debug_agent.set_enabled(False)
    for _ in range(3):  # would be 429 while open: the limiter is not even consulted
        assert c.request("POST", "/agent/api/chat", body={"message": "hi"})[0] == 404
    assert c.request("POST", "/agent/api/clear", body={"sessionId": "x" * 200})[0] == 404  # not 413
    assert len(chat_calls) == 1

    debug_agent.set_enabled(True)
    assert c.request("POST", "/agent/api/chat", body={"message": "hi"})[0] == 429  # the closed hits were not counted


def test_flask_defers_to_the_applications_own_404_handler():
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)

    @app.errorhandler(404)
    def not_found(_error):
        return "the host application's not-found page", 404

    app.register_blueprint(mw.create_flask_blueprint(make_config(runtime_toggle=True)))
    c = app.test_client()
    assert c.get("/agent/api/health").status_code == 200

    debug_agent.set_enabled(False)
    res = c.get("/agent/api/health")
    assert (res.status_code, res.data) == (404, b"the host application's not-found page")
    assert "Access-Control-Allow-Origin" not in res.headers


def test_streaming_answer_that_passed_the_gate_finishes(monkeypatch):
    release = threading.Event()

    def slow_chat(self, message, session_id="default", callback=None):
        callback.on_content("part 1")
        release.wait(SWITCH_TIMEOUT)  # the answer is still streaming while the gate closes
        callback.on_content(" part 2")
        callback.on_complete()

    monkeypatch.setattr(DebugEngine, "chat", slow_chat)
    c = _flask_client(make_config(runtime_toggle=True))
    res = c.raw.post("/agent/api/chat", json={"message": "hi"}, buffered=False)
    time.sleep(0.1)

    assert debug_agent.set_enabled(False) is True
    assert c.request("GET", "/agent/api/health")[0] == 404  # new requests are refused

    release.set()
    data = res.get_data()
    assert res.status_code == 200
    assert b"part 1" in data and b"part 2" in data and b"event: done" in data


# ---------- 3. hard-off ----------


def test_hard_off_ignores_the_switch(mount, tmp_path):
    name, build = mount
    file = tmp_path / "enabled"
    file.write_text("true\n")
    c = build(make_config(enabled=False, runtime_toggle=True, enabled_file=str(file)))
    for method, path, _ in agent_paths(name):
        assert c.request(method, path)[0] == 404, (method, path)
    assert debug_agent.set_enabled(True) is False
    assert debug_agent.set_enabled(False) is False
    for method, path, _ in agent_paths(name):
        assert c.request(method, path)[0] == 404, (method, path)
    assert rs._thread is None  # a hard-off agent starts no poller


def test_hard_off_engine_cannot_be_switched_on_from_inside_the_process():
    debug_agent.setup(make_config(enabled=False, runtime_toggle=True))
    assert debug_agent.set_enabled(True) is False
    assert debug_agent.is_enabled() is True  # the gate itself is open: nothing is simply mounted


# ---------- 4. the switch file ----------


def test_switch_file_is_the_source_of_truth(tmp_path):
    file = tmp_path / "enabled"

    def write(content):
        file.write_text(content)

    # The file decides the initial state: the agent starts closed.
    write("false\n")
    c = _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert debug_agent.is_enabled() is False
    assert c.request("GET", "/agent/api/health")[0] == 404

    # A changed file opens it again.
    write("on")
    rs.poll_switch_file()
    assert debug_agent.is_enabled() is True
    assert c.request("GET", "/agent/api/health")[0] == 200

    # A programmatic change sticks while the file content stays the same.
    debug_agent.set_enabled(False)
    rs.poll_switch_file()
    assert debug_agent.is_enabled() is False
    assert c.request("GET", "/agent/api/health")[0] == 404

    # Missing, empty and unparsable files keep the last state.
    for content in ("", "maybe", "  "):
        write(content)
        rs.poll_switch_file()
        assert debug_agent.is_enabled() is False, content
    file.unlink()
    rs.poll_switch_file()
    assert debug_agent.is_enabled() is False

    write("1")
    rs.poll_switch_file()
    assert debug_agent.is_enabled() is True
    assert c.request("GET", "/agent/api/health")[0] == 200


def test_switch_file_starting_with_no_file_means_open(tmp_path):
    # The operator asked for a toggle, not for "off": no file yet means open.
    c = _flask_client(make_config(runtime_toggle=True, enabled_file=str(tmp_path / "enabled")))
    assert debug_agent.is_enabled() is True
    assert c.request("GET", "/agent/api/health")[0] == 200


def test_switch_file_starting_unparsable_means_open(tmp_path):
    file = tmp_path / "enabled"
    file.write_text("later\n")
    c = _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert debug_agent.is_enabled() is True
    assert c.request("GET", "/agent/api/health")[0] == 200
    file.write_text("disabled\n")  # a later valid content is still applied
    rs.poll_switch_file()
    assert debug_agent.is_enabled() is False


def test_poller_notices_the_file_within_interval(tmp_path):
    file = tmp_path / "enabled"
    _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert rs._thread is not None and rs._thread.is_alive()
    assert rs._thread.daemon and rs._thread.name == rs.SWITCH_THREAD_NAME

    file.write_text("off\n")
    _wait_until(lambda: not debug_agent.is_enabled(), "the poller did not notice the switch file within 3 s")
    file.write_text("yes\n")
    _wait_until(lambda: debug_agent.is_enabled(), "the poller did not notice the switch file turning the agent back on")


def test_poller_runs_independently_of_the_recorder(tmp_path):
    # The poller is its own thread: the file still toggles the agent with sampling disabled (interval 0).
    file = tmp_path / "enabled"
    _flask_client(make_config(runtime_toggle=True, enabled_file=str(file), metrics_interval_seconds=0))
    assert rs._thread is not None and rs._thread.is_alive()
    file.write_text("disabled\n")
    _wait_until(lambda: not debug_agent.is_enabled(), "the poller did not run with sampling disabled")


def test_file_polling_needs_the_opt_in(tmp_path):
    file = tmp_path / "enabled"
    file.write_text("false\n")
    c = _flask_client(make_config(enabled_file=str(file)))  # runtime_toggle defaults to false
    assert debug_agent.is_enabled() is True   # the file is ignored without the opt-in
    assert rs._thread is None
    assert c.request("GET", "/agent/api/health")[0] == 200


def test_reset_stops_the_poller(tmp_path):
    file = tmp_path / "enabled"
    _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    old = rs._thread
    assert old is not None and old.is_alive()
    rs._reset_runtime_switch(False)
    assert rs._thread is None
    assert not old.is_alive()


# ---------- logging ----------


def test_a_state_change_logs_exactly_one_line(tmp_path, caplog):
    file = tmp_path / "enabled"
    file.write_text("true\n")
    with caplog.at_level(logging.INFO, logger="debug_agent"):
        _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
        debug_agent.set_enabled(False)
        debug_agent.set_enabled(False)  # unchanged: no second line
    lines = [r.getMessage() for r in caplog.records if "runtime switch" in r.getMessage()]
    assert lines == ["[debug-agent] runtime switch: agent disabled (API)"]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="debug_agent"):
        file.write_text("disabled\n")
        rs.poll_switch_file()  # new content, same state: no line
        file.write_text("yes\n")
        rs.poll_switch_file()  # opens: one line naming the file
        rs.poll_switch_file()  # unchanged: nothing
    lines = [r.getMessage() for r in caplog.records if "runtime switch" in r.getMessage()]
    assert lines == [f"[debug-agent] runtime switch: agent enabled (file {file})"]


def test_a_problem_with_the_file_is_logged_once_and_keeps_the_last_state(tmp_path, caplog):
    missing = tmp_path / "missing"
    with caplog.at_level(logging.WARNING, logger="debug_agent"):
        _flask_client(make_config(runtime_toggle=True, enabled_file=str(missing)))
        rs.poll_switch_file()
        rs.poll_switch_file()
    warnings = [r for r in caplog.records if "cannot be read" in r.getMessage()]
    assert len(warnings) == 1
    assert debug_agent.is_enabled() is True  # unreadable file: the last state (open) is kept

    caplog.clear()
    missing.write_text("maybe\n")
    with caplog.at_level(logging.WARNING, logger="debug_agent"):
        rs.poll_switch_file()
        rs.poll_switch_file()
    warnings = [r.getMessage() for r in caplog.records if "runtime switch" in r.getMessage()]
    assert warnings == ["[debug-agent] runtime switch: switch file %s holds 'maybe' (want true/false); "
                        "the last state is kept" % missing]
    assert debug_agent.is_enabled() is True


# ---------- 5. the flight recorder ----------


@pytest.fixture
def recorder(monkeypatch):
    """Isolated recorder: a counting collector, no real sampler thread."""
    mh.stop_metric_sampler()
    calls: list[int] = []

    def collector():
        calls.append(1)
        return mh.MetricSample(ts=1)

    monkeypatch.setattr(mh, "_collect", collector)
    with mh._lock:
        mh._started = True  # nothing relaunches the real sampler during the test
    yield calls
    mh.stop_metric_sampler()
    with mh._lock:
        mh._started = False


def test_recorder_pauses_while_the_gate_is_closed(recorder):
    _flask_client(make_config(runtime_toggle=True))  # the engine configures the switch
    mh.sample_metrics()
    assert len(recorder) == 1
    retained = mh.history_snapshot()[0]

    assert debug_agent.set_enabled(False) is True
    mh.sample_metrics()
    mh.sample_metrics()
    assert len(recorder) == 1                        # no sample while closed
    assert mh.history_snapshot()[0] == retained      # and the history is kept

    debug_agent.set_enabled(True)
    mh.sample_metrics()
    assert len(recorder) == 2                        # sampling resumes
    assert len(mh.history_snapshot()[0]) == len(retained) + 1


def test_recorder_takes_no_sample_while_a_switch_file_keeps_it_closed(tmp_path, recorder):
    file = tmp_path / "enabled"
    file.write_text("false\n")
    _flask_client(make_config(runtime_toggle=True, enabled_file=str(file)))
    assert debug_agent.is_enabled() is False

    # The sampler loop itself (first sample at start, then every 20 ms) takes nothing while closed.
    stop = threading.Event()
    thread = threading.Thread(target=mh._run_sampler, args=(0.02, stop), daemon=True)
    thread.start()
    time.sleep(0.1)
    assert recorder == []

    file.write_text("on\n")
    _wait_until(lambda: len(recorder) > 0, "the recorder did not resume after the switch file opened the gate")
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
