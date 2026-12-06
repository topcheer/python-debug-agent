"""HTTP tracker in-flight tracking: begin_request() lifecycle and get_active_requests.

Module state (ring buffer and in-flight table) is replaced per test with monkeypatch
so the tests are isolated and parallel-safe. Mirrors the Go lifecycle tests.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.inspectors import http_tracker as ht
from debug_agent.tool_registry import registry


@pytest.fixture
def tracker(monkeypatch):
    monkeypatch.setattr(ht, "_active_by_id", {})
    monkeypatch.setattr(ht, "_request_buffer", deque(maxlen=500))
    return ht


def run_tool(args: dict | None = None) -> dict:
    result = registry.execute("get_active_requests", args or {})
    assert "error" not in result, result
    return result


def test_active_requests_lifecycle(tracker):
    end_a = tracker.begin_request("GET", "/slow", "10.0.0.1")
    end_b = tracker.begin_request("POST", "/fast", "10.0.0.2")
    time.sleep(0.015)
    end_b(200)  # the finished request must be gone from the in-flight table

    res = run_tool()
    assert res["total"] == 1
    assert res["tracking_hint"].endswith("http_tracker.begin_request")
    assert res["warnings"] == []
    assert len(res["requests"]) == 1
    req = res["requests"][0]
    assert (req["method"], req["path"], req["client"]) == ("GET", "/slow", "10.0.0.1")
    assert req["age_ms"] >= 10 and res["oldest_age_ms"] >= 10
    started_at = datetime.fromisoformat(req["started_at"])
    assert started_at.tzinfo is not None and abs(started_at.timestamp() - time.time()) < 5

    # min_duration_ms filters the list but keeps the real total.
    filtered = run_tool({"min_duration_ms": 3600000})
    assert filtered["requests"] == [] and filtered["total"] == 1
    young = run_tool({"min_duration_ms": 5})
    assert len(young["requests"]) == 1

    # Ending twice records once; the ring buffer receives the real duration
    # (before already holds /fast, recorded by end_b).
    before = len(tracker._get_all())
    end_a(500)
    end_a(500)
    after = tracker._get_all()
    assert len(after) == before + 1
    last = after[-1]
    assert last["path"] == "/slow" and last["status"] == 500 and last["client"] == "10.0.0.1"
    assert last["duration_ms"] >= 10
    assert after[0]["path"] == "/fast" and after[0]["status"] == 200

    empty = run_tool()
    assert empty["total"] == 0 and empty["requests"] == [] and empty["warnings"] == []
    assert empty["oldest_age_ms"] == 0


def test_active_requests_oldest_first_and_limit(tracker):
    now = time.time()
    tracker._active_by_id.update({
        1: {"method": "GET", "path": "/young", "client": "a", "started": now - 5},
        2: {"method": "GET", "path": "/oldest", "client": "b", "started": now - 45},
        3: {"method": "GET", "path": "/middle", "client": "c", "started": now - 20},
    })
    res = run_tool({"limit": 2})
    assert res["total"] == 3
    assert [r["path"] for r in res["requests"]] == ["/oldest", "/middle"]
    assert 45000 <= res["oldest_age_ms"] < 60000
    assert 45000 <= res["requests"][0]["age_ms"] < 46000
    assert len(run_tool()["requests"]) == 3  # default limit 20
    assert run_tool({"limit": 0})["total"] == 3 and len(run_tool({"limit": 0})["requests"]) == 3


def test_active_requests_stuck_warning(tracker):
    tracker._active_by_id[999] = {
        "method": "GET", "path": "/hung", "client": "", "started": time.time() - 45,
    }
    res = run_tool()
    assert res["warnings"] == ["1 request(s) in flight for more than 30 s"]
    assert res["total"] == 1 and res["requests"][0]["path"] == "/hung"


def test_active_requests_counts_every_stuck_request(tracker):
    now = time.time()
    tracker._active_by_id.update({
        1: {"method": "GET", "path": "/a", "client": "", "started": now - 31},
        2: {"method": "GET", "path": "/b", "client": "", "started": now - 90},
        3: {"method": "GET", "path": "/c", "client": "", "started": now - 29},
    })
    res = run_tool({"min_duration_ms": 60000})
    assert [r["path"] for r in res["requests"]] == ["/b"]  # filter applies to the list only
    assert res["total"] == 3
    assert res["warnings"] == ["2 request(s) in flight for more than 30 s"]


def test_begin_request_ignores_garbage_limits(tracker):
    end = tracker.begin_request("GET", "/x")
    assert run_tool({"limit": "3", "min_duration_ms": None})["total"] == 1
    assert run_tool({"limit": -1})["requests"][0]["path"] == "/x"
    end(204)
    assert run_tool()["total"] == 0


def test_begin_request_is_thread_safe(tracker):
    started = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(n: int):
        try:
            started.wait(timeout=5)
            for i in range(25):
                end = tracker.begin_request("GET", f"/t{n}/{i}", "10.0.0.1")
                # A concurrent double end: exactly one call records the request.
                end(200)
                end(500)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    before = len(tracker._get_all())
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert tracker._active_by_id == {}
    assert run_tool()["total"] == 0
    buffer = tracker._get_all()
    assert len(buffer) == before + 200
    assert {r["status"] for r in buffer} == {200}
    assert len({r["path"] for r in buffer}) == 200


def test_active_requests_registered_read_only_with_optional_params():
    tool = registry.get("get_active_requests")
    assert tool is not None and not tool.mutating
    assert "get_active_requests" not in registry.mutating_names()
    params = tool.schema()["function"]["parameters"]
    assert params["required"] == []
    assert params["properties"]["limit"]["type"] == "integer"
    assert params["properties"]["min_duration_ms"]["type"] == "number"
