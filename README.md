# Python Debug Agent

[![debug-agent-py](https://img.shields.io/pypi/v/debug-agent-py.svg)](https://pypi.org/project/debug-agent-py/)
![Tools](https://img.shields.io/badge/tools-120-blue)
![Inspectors](https://img.shields.io/badge/inspectors-42-green)
![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB)
![PyPI](https://img.shields.io/badge/PyPI-debug--agent--py-3776AB)

An AI-powered runtime debugging agent that embeds directly into your Python web application. Add one dependency, configure an LLM key, and chat with your live app at `/agent` to inspect memory, threads, GC, modules, database connections, Redis, Django models/URLs, Celery tasks, Flask extensions, Jinja2 templates, signals, routes, HTTP requests, outbound HTTP client defaults, DNS, metric history and trends, and more — **120 diagnostic tools across 42 inspectors**.

## Version Support

| Python Version | Status |
|----------------|--------|
| 3.8            | Not supported |
| 3.9            | Minimum supported (in CI) |
| 3.10           | Supported (in CI) |
| 3.11           | Supported (in CI) |
| 3.12           | Supported (in CI) |
| 3.13           | Supported (in CI) |
| 3.14           | Tested |

> **Python 3.9 to 3.13 are covered by CI**: the full test suite runs on each of them for every change. Optional dependencies (Flask, SQLAlchemy, Redis, Celery) are not required at install time.
>
> The source uses `from __future__ import annotations` and the `X | Y` spelling of unions. On Python 3.9, where that spelling is not a valid expression, the tool registry rewrites it to `typing.Union` before evaluating an annotation; 0.16.0 and 0.16.1 could not mount the agent on 3.9 for that reason.

## Add it with an AI coding agent

Paste the prompt below into your coding agent (Claude Code, Codex, Cursor, ggcode, Copilot, ...).
It is self-contained: the agent detects your framework, mounts the debug agent, keeps secrets in the
environment, verifies the build and reports back.

```text
Integrate the Python debug agent (PyPI package debug-agent-py) into this repository. Full docs: https://github.com/topcheer/python-debug-agent#quick-start

Steps:
1. Detect the framework: Flask, FastAPI, Django, Starlette (or ASGI/WSGI).
2. Install the latest release: pip install debug-agent-py (and add it to pyproject.toml / requirements).
3. Mount the agent at /agent with the matching helper from debug_agent.middleware: Flask app.register_blueprint(create_flask_blueprint()); FastAPI app.include_router(create_fastapi_router()) (the router already carries the /agent prefix); Starlette app.mount('/agent', create_starlette_app()); Django extend urlpatterns with *create_django_urls().
4. Recommended: wrap request handling with end = begin_request(method, path, client) from debug_agent.inspectors.http_tracker and call end(status) when the response finishes.
5. Document the environment variables without values: LLM_API_KEY (required), LLM_BASE_URL and LLM_MODEL (optional), DEBUG_AGENT_API_KEY for reachable environments, DEBUG_AGENT_METRICS_INTERVAL_SECONDS (optional, flight recorder cadence; 0 disables it), DEBUG_AGENT_RUNTIME_TOGGLE and DEBUG_AGENT_ENABLED_FILE (optional, the runtime on/off switch - only if I ask for it).
Constraints:
- Configuration comes from environment variables only. Never hard-code keys and never commit secrets.
- Do not change application behaviour, existing routes or middleware order beyond mounting the agent.
- The agent has no authentication by default; that is only acceptable on localhost. Document DEBUG_AGENT_API_KEY (required on the UI and every /agent/api/* route) and DEBUG_AGENT_ENABLED=false for any reachable environment and do not weaken either.
- Leave DEBUG_AGENT_ALLOW_MUTATING_TOOLS off: troubleshooting stays read-only unless I opt in.
- Leave the runtime switch alone unless I ask for it: DEBUG_AGENT_RUNTIME_TOGGLE opts into the switch (debug_agent.set_enabled(False) from the application, or a switch file at DEBUG_AGENT_ENABLED_FILE). The switch has no HTTP endpoint - do not add one.
Finish by running the project's build and tests, then report: the files you changed, the environment variables I must set (names only), and the chat UI URL.
```

## Quick Start

### 1. Install

```bash
pip install debug-agent-py
```

The package has no web-framework dependency: install the framework your
application uses next to it (`flask`, `fastapi`, `starlette` or `django`, and
`uvicorn` to serve the ASGI examples).

### 2. Integrate (Flask)

```python
# app.py
from flask import Flask
from debug_agent.middleware import create_flask_blueprint

app = Flask(__name__)

# Mounts the UI at /agent plus /agent/api/{chat,clear,health,tools}
app.register_blueprint(create_flask_blueprint())

if __name__ == "__main__":
    app.run(port=8000)
```

Run with `python app.py`. (Flask's default port is 5000; the line above selects
8000 to match the URL in step 4.)

Or with FastAPI:

```python
# main.py
from fastapi import FastAPI
from debug_agent.middleware import create_fastapi_router

app = FastAPI()

# Router already carries the /agent prefix; do not add it again
app.include_router(create_fastapi_router())
```

Run with `uvicorn main:app --port 8000`.

`create_starlette_app()` returns an ASGI app rather than a router, so it is mounted:

```python
# main.py
from starlette.applications import Starlette
from starlette.routing import Mount
from debug_agent.middleware import create_starlette_app

app = Starlette(routes=[Mount("/agent", app=create_starlette_app())])
```

Run with `uvicorn main:app --port 8000` and open `/agent/` (with the trailing slash).

Django extends `urlpatterns`; nothing else is needed (no `INSTALLED_APPS` or
middleware entry). Add these two lines to the project's `config/urls.py`:

```python
# config/urls.py (existing file: add these two lines)
from debug_agent.middleware import create_django_urls

urlpatterns += create_django_urls()
```

Run with `python manage.py runserver`. With `DEBUG = False`, `ALLOWED_HOSTS`
must list the host, as in any Django project.

### 3. Configure the LLM and access

```bash
export LLM_API_KEY=your-key
export LLM_BASE_URL=https://open.bigmodel.cn/api/coding/paas/v4  # default
export LLM_MODEL=glm-5.2                                          # default

# Required on every agent route once set - see "Security in production"
export DEBUG_AGENT_API_KEY=$(openssl rand -hex 32)
```

Supports any OpenAI-compatible endpoint. All settings come from environment
variables (see [Configuration](#configuration)); nothing else needs to change in your code.

### 4. Run and open

```
http://localhost:8000/agent?api_key=<DEBUG_AGENT_API_KEY>
```

With `DEBUG_AGENT_API_KEY` set, the UI and every `/agent/api/*` request require the
key (`Authorization: Bearer <key>`, `X-API-Key: <key>`, or the `api_key` query
parameter). Without it the agent runs with no auth - only do that on a developer laptop.

## Features

- **Streaming AI responses** with stop generation (button and `Esc`), 15-second SSE heartbeats, server-side disconnect checkpoints with paired tool history, and real-time tool call badges (pending / success / error; collapses after two rows with `+N`)
- **Context compression** — automatically summarizes old conversation when token limit is approached
- **Dark-themed chat UI** with full markdown rendering (tables, code blocks, lists), built-in syntax highlighting (JSON, SQL, shell, logs), and mobile layout support (safe areas, on-screen keyboard follow, 44x44 touch targets, horizontal code scroll)
- **Max tool rounds** (25) with forced final summary when limit is reached
- **120 diagnostic tools** across **42 inspectors** (116 read-only by default; mutating tools need `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)
- Works with Flask, FastAPI, Starlette and Django
- Zero external dependencies (no Datadog, no Grafana, no APM)

## Inspectors & Tools (120)

### Memory Inspector
| Tool | Description |
|------|-------------|
| `get_tracemalloc_stats` | Where the traced memory sits: the sites (`function`, `file`, `line`, `bytes`, `count`) with the most bytes, most first, `limit` at most (default 20, 1 to 200); `available` is false while the host has not switched tracemalloc on (the tool never switches it on itself), and it says how; `window_seconds` and `since` are null (tracemalloc counts everything since it started), `sampled` is false; `traced_memory_mb`, `peak_memory_mb`, `top_allocations`, `total_traced_blocks` stay |
| `get_object_counts` | Count objects by type via gc |
| `get_ref_cycles` | Count reference cycles detected by gc |

### Threads Inspector
| Tool | Description |
|------|-------------|
| `get_thread_info` | List all threads with name, daemon, alive status |
| `get_thread_count` | Active thread count |
| `get_thread_traceback` | Get the Python traceback (stack frames) for a specific thread by name or ID |

### Database Inspector
| Tool | Description |
|------|-------------|
| `get_sqlalchemy_engines` | Find SQLAlchemy engines and pool status |
| `get_db_connections` | Inspect database connection pools |

### Modules Inspector
| Tool | Description |
|------|-------------|
| `get_loaded_modules` | List loaded Python modules (sys.modules) with versions |
| `get_import_stats` | Get module import statistics: total count, largest modules by file size |
| `get_module_detail` | Get detailed information about a specific loaded module |

### Async Tasks Inspector
| Tool | Description |
|------|-------------|
| `get_async_tasks` | List pending asyncio tasks |
| `get_event_loop_info` | Event loop details: type, running state |

### Runtime Inspector
| Tool | Description |
|------|-------------|
| `get_gc_stats` | Garbage collector statistics: `collection_count` and `generation_counts` (collections per generation, `gc.get_stats()`), `garbage_count`, `total_objects`, `allocation_counts` (allocations since the last collection, `gc.get_count()`); under `python` the per-generation collected and uncollectable counts, thresholds and debug flags (`pause_total_ms`, `heap_size_bytes` and `last_gc` are null: Python reports none) |
| `get_memory_summary` | Get process memory usage: RSS, VMS, and Python heap info |
| `trigger_gc` | Force garbage collection *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |
| `get_thread_summary` | The threads of the process: `total_threads`, `daemon_threads`, and up to 100 entries with `name`, `id` and `daemon` (`state`, `thread_states` and `peak_threads` are null: Python reports none) |
| `get_thread_dump` | Get stack traces for all threads |
| `get_runtime_info` | Get Python runtime info: version, platform, uptime |
| `get_memory_allocations` | Get top memory allocations using tracemalloc (if enabled) |
| `get_tracemalloc_status` | Check if tracemalloc is enabled and its configuration |

### System Inspector
| Tool | Description |
|------|-------------|
| `get_system_info` | Hostname, platform, CPU cores, disk |
| `get_disk_usage` | Disk usage for the working directory |
| `get_process_info` | Get process info: PID, CPU usage, memory limits, container detection |
| `get_python_path` | Get Python module search paths |

### Resource Limits Inspector
Answers "is this process starved?" - the first thing to check for latency in Kubernetes.

| Tool | Description |
|------|-------------|
| `get_resource_limits` | CPU/memory/pids limits of this process's cgroup (container quota), CPU throttling, OOM kills, pressure stall info and the open-files rlimit, with headroom warnings |
| `get_tcp_connection_states` | TCP sockets of the host by state (ESTABLISHED, CLOSE_WAIT, TIME_WAIT, ...) and the busiest remote endpoints; CLOSE_WAIT growth signals a connection leak |

`get_resource_limits` reads the Linux cgroup (v2 and v1) files directly; outside a container it reports `available: false` with a reason instead of guessing. The open-files rlimit comes from `resource.getrlimit(RLIMIT_NOFILE)` and is `null` on Windows. `get_tcp_connection_states` reads `/proc/net/tcp{,6}` on Linux and runs a fixed `netstat -an -p tcp` (2 s timeout) on macOS/Windows; if no source yields sockets it reports `available: false` rather than "0 connections".

### Framework Inspector
| Tool | Description |
|------|-------------|
| `get_routes` | Every route the application registered, across FastAPI, Starlette and Flask apps (registered with `register_fastapi_app` or found as a module-level `app`): per route `framework`, `path` as written, `methods` in upper case and the handler `name`; `framework` selects one |
| `get_middleware` | List registered middleware |
| `get_installed_packages` | List installed packages from pip |
| `get_environment_variables` | Environment variables (masked secrets) |

### HTTP Tracker Inspector
| Tool | Description |
|------|-------------|
| `get_recent_requests` | Recent HTTP requests ring buffer |
| `get_active_requests` | HTTP requests in flight right now, oldest first, with age; only requests wrapped with `begin_request` are tracked. Long-lived entries point at stuck handlers or slow downstream calls |
| `get_slow_requests` | Slowest requests by duration |
| `get_error_requests` | Error requests (4xx/5xx) |
| `get_request_stats` | P50/P95/P99 latency, error rate |

The tracker only sees requests your app reports. Call `record_request(method, path, status, duration_ms, client)` yourself, or wrap handlers with `begin_request` (tracks the request while it runs, then records it with its real duration; calling `end` twice is a no-op, and it is thread-safe):

```python
from flask import g, request
from debug_agent.inspectors.http_tracker import begin_request

@app.before_request
def _begin_tracking():
    g.debug_agent_end = begin_request(request.method, request.path, request.remote_addr)

@app.after_request
def _end_tracking(response):
    end = getattr(g, "debug_agent_end", None)
    if end is not None:
        end(response.status_code)  # removes it from the in-flight table, records the real duration
    return response
```

`get_active_requests` reports every in-flight request (`total` is taken before filtering), filtered by `min_duration_ms`, oldest first, and warns when anything has been in flight for more than 30 s.

### Redis Inspector
| Tool | Description |
|------|-------------|
| `get_redis_info` | Redis server info: memory, clients, persistence |
| `get_redis_config` | Redis runtime configuration (CONFIG GET) |
| `get_redis_pool_stats` | Get redis-py ConnectionPool stats (created, in-use, available, max) for each registered client |
| `get_redis_latency` | Measure Redis PING latency over `samples` PINGs (default 10, max 50; min/avg/max in ms, successful and failed pings) for each registered client; `client_name` selects one |

### Django Inspector
| Tool | Description |
|------|-------------|
| `get_django_models` | List Django models with app label, table name, field count |
| `get_django_urls` | List all URL patterns with view names and namespaces |
| `get_django_settings` | Key Django settings (DBs, INSTALLED_APPS, MIDDLEWARE) |
| `get_django_cache` | Inspect Django cache backends: backend type, location, and key info |

### Celery Inspector
| Tool | Description |
|------|-------------|
| `get_celery_tasks` | List registered Celery tasks with routing info |
| `get_celery_workers` | Active Celery workers with pool and concurrency |
| `get_celery_queues` | Queue depth and message stats per queue |

### Flask Extensions Inspector
| Tool | Description |
|------|-------------|
| `get_flask_blueprints` | List Flask blueprints with URL prefixes and routes |
| `get_flask_config` | Flask configuration object values (secrets masked) |
| `get_flask_template_filters` | List registered Jinja2 template filters on the Flask app |

### Jinja2 Inspector
| Tool | Description |
|------|-------------|
| `get_jinja_templates` | List loaded Jinja2 templates with loader paths |
| `get_jinja_env` | Get Jinja2 environment info: loaded templates, filters, tests, and globals |

### Signals Inspector
| Tool | Description |
|------|-------------|
| `get_signal_handlers` | List Python signal handlers registered via signal module |
| `get_recursion_info` | Get the Python recursion limit and the current recursion depth |

### Logging Inspector
| Tool | Description |
|------|-------------|
| `get_logging_tree` | Python logging module logger hierarchy and levels |
| `get_recent_logs` | The most recent log records of the process (ring buffer of 1000), newest first, filtered by `level` (lowest level returned), `source` (a logger and its children), `contains` (text in the message) and `since_seconds`, `limit` (default 20, 1 to 200: 20 entries keep a typical answer inside the result budget); each entry has an RFC 3339 `timestamp`, `level`, `source`, `message` and `exception` (when the record carries one), and `filters` echoes what was applied |
| `get_logging_config` | Current logging configuration (handlers, formatters, levels) |
| `set_log_level` | Dynamically set the log level for a named logger *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |

### Cache Inspector
| Tool | Description |
|------|-------------|
| `get_cache_info` | Stats for registered caches (hit rate, miss count, key count) |
| `get_cache_keys` | List keys from a registered cache with optional prefix filter |
| `clear_cache` | Clear all entries from a registered cache *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |

### Outbound HTTP Inspector
| Tool | Description |
|------|-------------|
| `get_http_pool_stats` | HTTP client connection pool stats (connections, keepalive, timeouts) |
| `get_outbound_summary` | Aggregated outbound HTTP call stats (total, avg latency, error rate) |

### HTTP Client Defaults & DNS Inspector
Answers "can a hung downstream hang this process forever?" by reading the standard library's own defaults. No network I/O apart from the DNS lookup itself; application-specific clients (`requests.Session`, `httpx.Client`) are never inspected.

| Tool | Description |
|------|-------------|
| `get_http_client_config` | Effective defaults of the default outbound HTTP client (`urllib.request` / `http.client`): connect/read/overall timeouts, keep-alive, pool limits, proxy, redirects and TLS, with warnings for missing timeouts |
| `get_dns_info` | Resolve a hostname through the system resolver (lookup only, no connection) with timing, plus nameservers, search domains and options from `/etc/resolv.conf` |

`get_http_client_config` reads `socket.getdefaulttimeout()` (applies to both connect and read; `null` = none), `urllib.request.getproxies()` (mode `env`/`none`; credentials are redacted), `HTTPRedirectHandler.max_redirections` and a fresh `ssl.create_default_context()`; pool fields are `null` because `urllib.request` sends `Connection: close` on every request. The exact warning strings ("No overall request timeout...", "No connect timeout", "No response timeout...", "TLS certificate verification is disabled on the default client") are shared with the other ports. `get_dns_info` bounds the lookup to 5 s and turns a failure into `error`; it warns when resolution takes more than 500 ms or when `ndots` is 3+ with several search domains.

### File Descriptor Inspector
| Tool | Description |
|------|-------------|
| `get_fd_count` | Current number of open file descriptors |
| `get_fd_limit` | File descriptor soft and hard limits (RLIMIT_NOFILE) |
| `get_fd_list` | List open file descriptors with type and details |

### Metrics Inspector
| Tool | Description |
|------|-------------|
| `get_registered_metrics` | List all registered metrics from prometheus_client |
| `get_metric_value` | Get current value of a specific metric by name |

### Metric History Inspector (Flight Recorder)
Every other inspector reports the present; the flight recorder samples a fixed set of process metrics every `DEBUG_AGENT_METRICS_INTERVAL_SECONDS` (default 10 s) from the moment the agent is mounted, keeps the last 720 samples (2 h at the default; `retention_minutes = interval * 720 / 60`) and serves them through two read-only tools, so the model can answer "is it growing", "when did it start" and "is it getting worse".

| Tool | Description |
|------|-------------|
| `get_metric_trends` | Trend of every sampled metric over a window (default 10 minutes): current, min, max, average, change percent and trend (rising/falling at 10%, flat), most changed first; `unavailable_metrics` lists what this runtime cannot measure |
| `get_metric_history` | Time series of one metric: points oldest first (averaged into `max_points` buckets, default 60, max 300) plus a summary with the same trend rule |

The sampler only observes: one daemon thread, a fixed-size buffer, no child process, and a collector that raises has its sample dropped. Rates come from cumulative counters in the HTTP tracker (`record_request` / `begin_request`) and the error recorder, so they do not depend on the 500- and 50-entry ring buffers. If a tool is called before the agent was mounted, the recorder starts lazily with the environment interval.

| Metric | Kind | Unit | Source on Python |
|--------|------|------|------------------|
| `rss_bytes` | gauge | bytes | `/proc/self/statm` on Linux; `psutil` when importable; elsewhere the peak resident set size (`getrusage` `ru_maxrss`, where /proc is absent); `null` if nothing is readable (the agent never installs psutil) |
| `heap_used_bytes` | gauge | bytes | `tracemalloc.get_traced_memory()`; `null` unless the application called `tracemalloc.start()` |
| `cpu_percent` | per_interval | percent_of_one_core | `time.process_time()` deltas (user+system); 100 = one full core, can exceed 100 |
| `thread_count` | gauge | count | `threading.active_count()` (Python threads, the runtime's equivalent of OS threads) |
| `open_fds` | gauge | count | `/proc/self/fd` on Linux; `psutil.Process.num_fds()` when importable; `/dev/fd` on macOS/BSD; `null` elsewhere |
| `active_requests` | gauge | count | in-flight table of `begin_request`; 0 when nothing is wrapped |
| `request_rate` | per_interval | per_second | cumulative `record_request` counter |
| `request_latency_ms` | per_interval | ms | cumulative request duration / requests completed; `null` when none completed |
| `response_5xx_rate` | per_interval | per_second | cumulative 5xx counter of the tracker |
| `response_4xx_rate` | per_interval | per_second | cumulative 4xx counter of the tracker |
| `error_rate` | per_interval | per_second | cumulative `capture_error` counter (not 5xx) |
| `gc_pause_ms` | per_interval | ms | wall time inside `gc.callbacks` start/stop, all generations |
| `gc_count` | gauge | count | collections in `gc.get_stats()` since the agent was mounted (cumulative) |
| `gc_collected_objects` | per_interval | count | Python-specific: objects freed by the collector over the interval |
| `involuntary_ctx_switches` | per_interval | per_second | Python-specific: `resource.getrusage()` preemptions; `null` on Windows |

Gauges are measured at the sample time; `per_interval` values describe the interval that ended at the sample (the first sample has none). **Trend rule:** take the non-null values of the window in order, `k = n / 3` (integer division), and compare the mean of the first `k` with the mean of the last `k` (first and last value when `k` is 0). Both zero is `flat`; a zero start is `rising` with `change_percent: null`; otherwise `change_percent = (last - first) / abs(first) * 100`, `rising` at +10% or more, `falling` at -10% or less, else `flat`; no value is `unknown`. Both tools add notes (joined with `; `) when they apply: `only N sample(s) in the window: trends become meaningful after a few minutes`, `history covers only N s since the agent was mounted: start-up effects can dominate trends` (the oldest retained sample is younger than 120 s), and for `get_metric_history` only, `no value in the window: <description>`.

### FastAPI Inspector
| Tool | Description |
|------|-------------|
| `get_fastapi_openapi` | List FastAPI routes, schemas, and OpenAPI spec details |

### Warnings Inspector
| Tool | Description |
|------|-------------|
| `get_warnings` | The warnings the process emitted and the agent captured, newest last, newest `limit` at most (default 50, 1 to 200), optionally only those whose `category` contains a text: `count`, `total_captured`, each warning with `message`, `category`, `file`, `line` (`timestamp` is null: Python's hook is given no time), and the warning `filters` in force (`action`, `category`, `module`, `message`, `lineno`) |

### Deadlock & Lock Contention Inspector
| Tool | Description |
|------|-------------|
| `get_lock_contention` | Threading lock contention stats (wait time, hold time, acquisition count) |
| `detect_deadlock` | Find threads deadlocked on registered locks (heuristic wait graph built from every thread's stack and the lock ownership recorded with `record_lock_acquire`): `detection`, `blocked_thread_count`, `deadlocked_threads` (name, the lock it waits for, its owner, stack trace), `waiting_threads`, `cycle_count`, `risk_level` and a `recommendation`; a thread blocked in `Lock.acquire`, `RLock.acquire` or `with lock:` is seen from its bytecode, one inside a wrapper named `acquire` from its frame; a thread standing in a call whose callee cannot be read from the bytecode is counted under `python.unreadable_top_frames`, named under `python.unreadable_threads`, and attributed to no lock and no owner |
| `get_thread_locks` | List all registered locks with state (locked/unlocked, owner, wait count) |

### Database Migration Inspector
| Tool | Description |
|------|-------------|
| `get_migration_status` | Current schema version, applied count, last migration applied |
| `get_pending_migrations` | Migrations not yet applied (version, description, dependencies) |
| `get_migration_history` | Applied migration history (version, applied_at, duration_ms) |

### Configuration Inspector
| Tool | Description |
|------|-------------|
| `get_config_snapshot` | All registered config values (sensitive keys masked) |
| `get_config_sources` | Where each key of each registered configuration comes from (`env`, `file`, `default`, `override`): the labels given to `register_config(name, config_dict, sources={key: source})`, a key without one reads `default`; every configuration or one by `config_name` |
| `get_env_vars` | Dump os.environ with optional prefix filter; sensitive values are masked |

### Feature Flags Inspector
| Tool | Description |
|------|-------------|
| `get_feature_flags` | List all registered feature flags with current state |
| `evaluate_flag` | Evaluate a feature flag for a specific user context |

### Endpoint Testing Inspector
| Tool | Description |
|------|-------------|
| `test_endpoint` | Make an HTTP request to own app, return full response (status, headers, body) |
| `batch_test_endpoints` | Test multiple endpoints in one call with aggregated results |
| `get_endpoint_coverage` | Compare registered routes vs tested endpoints (coverage report) |

### Connection Pool Inspector
| Tool | Description |
|------|-------------|
| `get_pool_details` | Detailed DB pool stats (pool size, checked-in, checked-out, overflow) |
| `detect_pool_leaks` | Heuristic leak check per pool: connections held longer than `threshold_seconds` (default 30), a pool at capacity with nothing idle, a growing wait queue; each pool carries `leak_detected`, `risk_level`, `issues`, `long_held_connections` and `stats` |
| `get_pool_wait_stats` | Connection acquire wait stats per pool (samples, avg, min, max, p95 from 20 samples, requests waiting); waits come from `record_pool_wait(pool, ms)` |

### CPU Profiler Inspector
| Tool | Description |
|------|-------------|
| `start_cpu_profile` | Start a sampling CPU profile of every thread and return at once; the profile runs in the background for `duration_seconds` (default 10, 1 to 120) or until `stop_cpu_profile`; `status` is `started` or `already_running` (backend `thread-sampler`: one `sys._current_frames()` sample every 20 ms, no hook on any thread) |
| `stop_cpu_profile` | Stop the running CPU profile, or read the last finished one (`stopped`, `completed`, `not_running`): `elapsed_seconds`, `total_samples` and the top 20 functions by inclusive time (`function`, `file`, `line`, `self_ms`, `total_ms`, `samples`, plus `cumulative_time` and `self_time`, the same two times in seconds; `calls`, `per_call_time` and `total_calls` are null because a sampler counts samples, not calls); threads that wait (sleep, a lock, a queue, a read) are not counted as CPU samples and are listed under `python.idle_samples_per_thread` |
| `get_top_functions` | Top functions of the last CPU profile, `limit` (default 20, 1 to 200) and `sort_by` (`total`, `self` or `samples`) |

### Memory Leak Detector Inspector
| Tool | Description |
|------|-------------|
| `take_heap_snapshot` | Capture a heap snapshot for leak analysis (tracemalloc) |
| `compare_heap_snapshots` | Compare two heap snapshots to identify object growth |
| `get_leak_candidates` | Identify objects likely to be memory leaks |

### Deployment/Build Info Inspector
| Tool | Description |
|------|-------------|
| `get_build_info` | Build version, commit hash, and package metadata |
| `get_deployment_info` | Deployment environment, container, and orchestration metadata |
| `get_runtime_version` | Python interpreter version and implementation details |

### Snapshot & Diff Inspector
| Tool | Description |
|------|-------------|
| `take_snapshot` | Capture a runtime state snapshot |
| `compare_snapshots` | Compare two snapshots to identify state changes |
| `list_snapshots` | List all saved snapshots with timestamps |

### Service Registry Inspector
| Tool | Description |
|------|-------------|
| `get_registered_services` | List all registered application services |
| `get_service_dependencies` | Map service-to-service dependency graph |

### Error Tracking Inspector
| Tool | Description |
|------|-------------|
| `get_recent_errors` | Get recent unhandled exceptions from the in-memory ring buffer (max 50) |
| `get_error_stats` | Get error statistics: total, rate per minute, top error types |
| `get_error_patterns` | Group similar errors by exception type and message pattern |
| `get_exception_hotspots` | Count the exceptions raised in a window of `duration_seconds` (default 3, 1 to 30), **handled or not**, by raise site: `hotspots` (`file`, `line`, `function`, `exception`, `count`, most first, `limit` at most), `total_exceptions`, and `control_flow_exceptions` apart (`StopIteration`, `StopAsyncIteration`, `GeneratorExit`: a loop's end is not a hot spot); an exception is counted once, where it is raised; the agent's own exceptions (raised in its code or in library code it led to, such as its worker pool's queue) are counted under `agent_exceptions` and kept out of `hotspots` unless `include_agent` is true, and a listed hot spot says with `agent` whose it is; `total_exceptions` counts every raise of the window (the host's, the agent's, the control-flow ones); `available` is false before Python 3.12 or when every `sys.monitoring` tool id it may use is taken by a debugger, a coverage tool or a profiler (it never takes one over), and it says so; one window at a time, the tool id is always given back |

### Health Inspector
| Tool | Description |
|------|-------------|
| `get_health_status` | Run all registered health checks and return UP/DOWN/DEGRADED per component |
| `get_health_detail` | Run one registered health check by `component_name`: `status` (`UP`, `DOWN`, `DEGRADED`; any other text is kept under `python.status_text`), `latency_ms`, `details`, `error`, RFC 3339 `timestamp`, or the registered `available` names when there is no such check |

### Scheduler Inspector
| Tool | Description |
|------|-------------|
| `get_scheduled_jobs` | List scheduled jobs from APScheduler, Celery beat, or custom registrations |
| `get_job_history` | Recent runs of registered scheduled jobs, every job or one by `job_name`: runs, successes, failures, average duration, last run and error, newest `limit` history entries (started_at, duration_ms, status, error); durations come from `record_job_run(name, status, details, duration_ms, error)` |
| `run_scheduled_job_now` | Manually trigger a registered scheduled job and record its result *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |

### Security Inspector
| Tool | Description |
|------|-------------|
| `get_auth_config` | List registered authentication configurations (scheme type, token expiry, secret present) |
| `get_active_sessions` | List active user sessions from registered session stores (per store: `active_count`, `sessions`, `error`; session IDs are hashed); `store_name` selects one store |
| `get_cors_config` | Show the CORS policy in effect and where it was read from: `Flask-CORS`, `django-cors-headers`, Starlette's `CORSMiddleware`, a policy registered with `register_auth_config('cors', {...})`, or else the debug agent's own endpoints (`source: debug-agent`) |

### WebSocket Inspector
| Tool | Description |
|------|-------------|
| `get_ws_connections` | List active WebSocket connections (Flask-SocketIO, FastAPI WS, Django Channels) |
| `get_ws_stats` | Get WebSocket statistics: total connections, per-server counts, uptime |
| `get_ws_rooms` | List Socket.IO rooms with member counts |

## Custom Tools

```python
from debug_agent import debug_tool

@debug_tool('check_redis', 'Check Redis connection')
def check_redis():
    return {'connected': True}
```

## Configuration

| Env Var | Default | Description |
|---------|---------|-------------|
| `LLM_BASE_URL` | `https://open.bigmodel.cn/api/coding/paas/v4` | LLM endpoint |
| `LLM_API_KEY` | (required) | API key |
| `LLM_MODEL` | `glm-5.2` | Model name |
| `LLM_MAX_TOOL_ROUNDS` | `25` | Max tool-calling rounds |
| `LLM_CONTEXT_WINDOW_TOKENS` | `100000` | Context window size |
| `DEBUG_AGENT_ENABLED` | `true` | Set `false` to make every `/agent` route answer 404 |
| `DEBUG_AGENT_RUNTIME_TOGGLE` | `false` | Opt in to switching the agent on and off while it runs (`debug_agent.set_enabled(bool)`); see [Switching the agent on and off at runtime](#switching-the-agent-on-and-off-at-runtime) |
| `DEBUG_AGENT_ENABLED_FILE` | *(empty)* | With the toggle on: a file polled once a second whose content (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`, `enabled`/`disabled`) opens or closes the agent; it also decides the initial state |
| `DEBUG_AGENT_BASE_PATH` | `/agent` | Mount path |
| `DEBUG_AGENT_API_KEY` | *(empty = no auth)* | When set, the UI and all `/agent/api/*` require this key |
| `DEBUG_AGENT_CORS_ORIGIN` | `*` | `Access-Control-Allow-Origin`; with an API key set, `*` means same-origin only |
| `DEBUG_AGENT_MAX_SESSIONS` | `200` | In-memory session cap (least-recently-active evicted first) |
| `DEBUG_AGENT_SESSION_TTL_SECONDS` | `3600` | Drop a session's history after this much inactivity |
| `DEBUG_AGENT_MAX_HISTORY` | `100` | Stored messages per session (oldest whole rounds dropped) |
| `DEBUG_AGENT_MAX_BODY_BYTES` | `1048576` | Request body limit for POST endpoints (413 beyond) |
| `DEBUG_AGENT_RATE_LIMIT` | `60` | `POST /agent/api/chat` requests per client IP per minute (429 beyond) |
| `DEBUG_AGENT_TRUSTED_PROXIES` | *(empty)* | Comma-separated extra reverse proxy IPs or CIDRs (e.g. `203.0.113.0/24`). Loopback and private peers (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `::1`, `fc00::/7`, `fe80::/10`) are trusted by default; when deploying behind a public reverse proxy you must add its IP/CIDR here, otherwise `X-Forwarded-For` is ignored and all clients share one rate-limit bucket |
| `DEBUG_AGENT_METRICS_INTERVAL_SECONDS` | `10` | Seconds between flight-recorder samples for `get_metric_trends` / `get_metric_history`; `0` disables sampling, other values outside `1..3600` fall back to `10`; 720 samples are kept |
| `DEBUG_AGENT_ALLOW_MUTATING_TOOLS` | `false` | Opt in to tools with side effects: `trigger_gc`, `set_log_level`, `clear_cache`, `run_scheduled_job_now`, and non-GET/HEAD/OPTIONS requests through `test_endpoint` / `batch_test_endpoints` |
| `DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS` | *(empty)* | Comma-separated extra hosts `test_endpoint` / `batch_test_endpoints` may target (exact host, case-insensitive). Loopback is always allowed; everything else is rejected |
| `DEBUG_AGENT_TOOL_TIMEOUT_SECONDS` | `30` | Default per-tool timeout backstop in seconds; a timed-out call returns `{"error": "tool '<name>' timed out after <N> seconds"}` without blocking the turn or growing threads unboundedly (bounded worker pool). Heavy tools declare higher overrides (e.g. `take_heap_snapshot`: 120 s) |
| `DEBUG_AGENT_TOOL_RESULT_MAX_CHARS` | `12000` | Character budget for each tool result sent to the model, clamped to `1000..100000` (unset or not a number = `12000`). A result that fits is sent unchanged; a larger one is trimmed by shape (long lists, long strings, deep nesting) and marked `"truncated": true` instead of being cut mid-JSON. See [Tool result budget and trimming](#tool-result-budget-and-trimming) |

### Troubleshooting is read-only by default

Only read-only tools are offered to the model. Mutating tools are hidden from the
tool list (and from `/agent/api/tools`) and refused with a `disabled` error until
`DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`. Endpoint testing still works for
`GET`/`HEAD`/`OPTIONS` and only ever targets `http(s)` loopback hosts, plus any
host named in `DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS`; anything else is rejected
before a request is sent. Starting without `DEBUG_AGENT_API_KEY` logs a
one-line warning to the `debug_agent` logger; it does not change behaviour.

> **Upgrade note (breaking):** before this change the mutating tools above were
available by default. After upgrading they are hidden from the model and refused
with a `disabled` error; calls with `POST`/`PUT`/`PATCH`/`DELETE` through the
endpoint-testing tools are refused in the same way. Set
`DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true` to restore the previous behaviour.

### Tool timeouts, parameter caps, and concurrency

- **Registry backstop**: every tool invocation runs on a bounded daemon worker pool (16 workers) with a deadline (`DEBUG_AGENT_TOOL_TIMEOUT_SECONDS`, default 30 s; `take_heap_snapshot` overrides to 120 s). Cooperative tools receive a `ToolContext` cancel event and remaining deadline; un-cancellable stuck tools return a structured timeout error immediately and are rejected cleanly once the worker pool saturates so threads never grow without bound. On ASGI mounts (FastAPI/Starlette), async execution and SSE streaming do not block the event loop.
- **In-tool timeouts & clamped parameters**: `test_endpoint` uses 5 s connect / 10 s read / max 30 s total; `batch_test_endpoints` caps at 20 entries and a 25 s total budget; `get_redis_info` / `get_redis_config` cap at 5 s and `get_redis_latency` clamps `samples` to `1..50` with a 10 s total budget; `get_health_status` / `get_health_detail`, `get_migration_*`, `evaluate_flag`, and `get_active_sessions` host callbacks cap at 5 s; `get_celery_queues` / `get_celery_workers` cap broker inspect calls at 3 s; `start_cpu_profile` clamps `duration_seconds` to `1..120`; `get_top_functions` / `get_object_counts` / `get_tracemalloc_stats` clamp `limit` to `1..200`; `trigger_gc` enforces a 10 s cooldown; `get_dns_info` caps at 5 s and `get_tcp_connection_states` (`netstat`) at 2 s.
- **Concurrency**: when the model emits multiple tool calls in a single turn, contiguous read-only calls run concurrently (up to 4 at a time) with results returned in exact call order, while mutating calls (including non-safe HTTP methods on endpoint tools) run strictly serially.

### Tool result budget and trimming

Every tool result is measured in characters (`len` of the final string, after redaction) against `DEBUG_AGENT_TOOL_RESULT_MAX_CHARS` (default 12000, clamped to 1000..100000; unset or not a number = 12000, below 1000 = 1000, above 100000 = 100000).

- **Within budget nothing changes**: the result is sent exactly as serialized, with no extra keys. A 2 KB list of 60 short rows stays complete.
- **Over budget the data is trimmed by shape, never cut mid-JSON**. Rounds keeping 20, 10, 5, then 2 items per long list are tried in order, each from the original result; the first round that fits wins. In a round: a list with more than 50 items keeps its first K items and its parent object gets a sibling `<field>_truncated` key with the number of omitted items (a list nested directly in a list, or the top-level list, becomes `{"items": [...], "items_truncated": N}`); a string value longer than 2000 characters keeps its first 2000 characters followed by `… [truncated, total N chars]` (keys are never trimmed); a dict or list nested 7 levels deep or deeper (the top level is 1) becomes `[object, depth limit]`.
- **The top level is always marked**: a trimmed object gets `"truncated": true`; a top-level list becomes `{"items": [...], "items_truncated": N, "truncated": true}` when items were omitted and `{"items": [...], "truncated": true}` when only content inside was trimmed; a long top-level string becomes `{"result": "…", "truncated": true}`. When the tool's own result already has a `truncated` or `<field>_truncated` key, the formatter's value wins; an untrimmed result keeps the tool's own keys.
- **Fallback**: if even keeping 2 items does not fit, the model receives `{"error": "result too large", "chars": N, "preview": "…"}` (the preview is the first 2000 characters plus `…`, or `budget - 400` characters when the budget is below 2400). Output is always valid JSON and never splits a character, so CJK text and emoji survive the cut.

The same formatting applies on the sync (WSGI: Flask, Django) and async (ASGI: FastAPI, Starlette) paths, including the concurrent read-only batches. Trimming that tools apply to their own data (endpoint-test response bodies, log counts) and the context compressor are separate mechanisms.

### Switching the agent on and off at runtime

`DEBUG_AGENT_ENABLED` is read once, at start-up. To switch a running process, opt in explicitly:

```bash
export DEBUG_AGENT_RUNTIME_TOGGLE=true
export DEBUG_AGENT_ENABLED_FILE=/etc/myapp/debug-agent.enabled   # optional
```

With the opt-in the agent has a process-wide on/off gate with two sources:

- **Switch file** - polled once a second. Content is `true`/`false` (also `1`/`0`,
  `yes`/`no`, `on`/`off`, `enabled`/`disabled`); a missing or unparsable file keeps the
  last state. The file also decides the initial state, so create it with `false` before
  starting to start switched off. In a container, mount it from a ConfigMap or run
  `kubectl exec <pod> -- sh -c 'echo false > /etc/myapp/debug-agent.enabled'`.
- **From the application** - `debug_agent.set_enabled(False)` / `debug_agent.is_enabled()`
  (also available as `debug_agent.middleware.set_enabled` / `.is_enabled`).
  `set_enabled` reports whether it had an effect; the result stays until the file content
  changes. Use it to wire the switch to your own admin UI or config centre - authentication
  is then the host's job.

While the agent is switched off every `/agent` route answers 404 - before CORS, auth and
rate limiting, so nothing of the agent is visible - and the flight recorder pauses (its
history is kept for when the agent is switched back on). A request that already passed the
gate, such as a streaming answer, finishes. Sessions, history and the ring buffers are kept.
The 404 is the framework's own: Flask runs your application's 404 error handler; FastAPI,
Starlette and Django answer a plain 404. It applies to every mount: Flask
(`create_flask_blueprint`), FastAPI (`create_fastapi_router`), Starlette
(`create_starlette_app`) and Django (`create_django_urls`).

`DEBUG_AGENT_ENABLED=false` stays a hard-off: nothing is created and `set_enabled(True)`
returns `False`. Without `DEBUG_AGENT_RUNTIME_TOGGLE` the switch is inert as well
(`set_enabled` returns `False` and changes nothing). There is deliberately no HTTP endpoint
for the switch: a switched-off agent must offer nothing to probe.

### Security in production

By default the agent has **no authentication** and allows any origin — fine on a
developer laptop, not on a reachable port. Before exposing it:

```bash
export DEBUG_AGENT_API_KEY=$(openssl rand -hex 32)   # required on every agent route
export DEBUG_AGENT_ENABLED=false                     # or switch it off entirely in prod
```

With a key set, present it as `Authorization: Bearer <key>`, `X-API-Key: <key>`,
or open the UI as `/agent?api_key=<key>` (the page then sends it as a Bearer
header on every request). CORS becomes same-origin only unless
`DEBUG_AGENT_CORS_ORIGIN` names an explicit origin. `POST /api/chat` is
rate-limited per client IP: `X-Forwarded-For` is honoured (walked right-to-left,
skipping trusted proxies) only when the direct peer is loopback, private, or
listed in `DEBUG_AGENT_TRUSTED_PROXIES` (when deployed behind a public reverse
proxy, add its IP/CIDR to `DEBUG_AGENT_TRUSTED_PROXIES` or all clients will be
counted as the proxy's address and share one rate-limit bucket). All of this applies to every mount:
Flask (`create_flask_blueprint`), FastAPI (`create_fastapi_router`), Starlette
(`create_starlette_app`) and Django (`create_django_urls`).

All tool results and error messages pass through always-on recursive secret
redaction before reaching the model: sensitive keys and secret value patterns
(JWTs, PEM private keys, common token prefixes, URL/connection-string
credentials, Bearer/Basic auth, sensitive headers) are replaced uniformly with
`[REDACTED]` without exposing length or prefix/suffix characters, and
`get_active_sessions` reports only the first 8 hex characters of each session
ID's SHA-256 hash. Redaction cannot be disabled.

## Run the Demo

The demo uses **Flask** + **redis-py** + **SQLAlchemy** + **Celery**. Start Redis with Docker Compose first:

### Docker Compose

```yaml
# docker-compose.yml
services:
  redis:
    image: redis:7-alpine
    ports:
      - "6379:6379"
    command: redis-server --save 60 1 --loglevel warning
```

```bash
docker compose up -d
```

### Start the app

```bash
export LLM_API_KEY=your-key
cd demo && python app.py
# Open http://localhost:8000/agent
```

## PyPI

[![debug-agent-py](https://img.shields.io/pypi/v/debug-agent-py.svg)](https://pypi.org/project/debug-agent-py/)

## Built With

[![ggcode](https://img.shields.io/badge/built%20with-ggcode-blue)](https://github.com/topcheer/ggcode)

This project was built using [ggcode](https://github.com/topcheer/ggcode) — an AI coding assistant for terminal-based development.

## License

MIT
