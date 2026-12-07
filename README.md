# Python Debug Agent

[![debug-agent-py](https://img.shields.io/pypi/v/debug-agent-py.svg)](https://pypi.org/project/debug-agent-py/)
![Tools](https://img.shields.io/badge/tools-117-blue)
![Inspectors](https://img.shields.io/badge/inspectors-40-green)
![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB)
![PyPI](https://img.shields.io/badge/PyPI-debug--agent--py-3776AB)

An AI-powered runtime debugging agent that embeds directly into your Python web application. Add one dependency, configure an LLM key, and chat with your live app at `/agent` to inspect memory, threads, GC, modules, database connections, Redis, Django models/URLs, Celery tasks, Flask extensions, Jinja2 templates, signals, routes, HTTP requests, outbound HTTP client defaults, DNS, and more — **117 diagnostic tools across 40 inspectors**.

## Version Support

| Python Version | Status |
|----------------|--------|
| 3.8            | Not supported |
| 3.9            | Minimum supported |
| 3.10           | Supported |
| 3.11           | Supported |
| 3.12           | Supported |
| 3.13           | Supported |
| 3.14           | Tested |

> Uses `from __future__ import annotations` so `X | Y` union types work on Python 3.9+. Optional dependencies (Flask, SQLAlchemy, Redis, Celery) are not required at install time.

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
5. Document the environment variables without values: LLM_API_KEY (required), LLM_BASE_URL and LLM_MODEL (optional), DEBUG_AGENT_API_KEY for reachable environments.
Constraints:
- Configuration comes from environment variables only. Never hard-code keys and never commit secrets.
- Do not change application behaviour, existing routes or middleware order beyond mounting the agent.
- The agent has no authentication by default; that is only acceptable on localhost. Document DEBUG_AGENT_API_KEY (required on the UI and every /agent/api/* route) and DEBUG_AGENT_ENABLED=false for any reachable environment and do not weaken either.
- Leave DEBUG_AGENT_ALLOW_MUTATING_TOOLS off: troubleshooting stays read-only unless I opt in.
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

- **Streaming AI responses** with real-time tool call badges (pending / success / error)
- **Context compression** — automatically summarizes old conversation when token limit is approached
- **Dark-themed chat UI** with full markdown rendering (tables, code blocks, lists)
- **Max tool rounds** (25) with forced final summary when limit is reached
- **117 diagnostic tools** across **40 inspectors** (113 read-only by default; mutating tools need `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)
- Works with Flask, FastAPI, Starlette and Django
- Zero external dependencies (no Datadog, no Grafana, no APM)

## Inspectors & Tools (117)

### Memory Inspector
| Tool | Description |
|------|-------------|
| `get_tracemalloc_stats` | Python tracemalloc top allocations by file/line |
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
| `get_gc_stats` | gc.get_stats() generation details |
| `get_memory_summary` | Get process memory usage: RSS, VMS, and Python heap info |
| `trigger_gc` | Force garbage collection *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |
| `get_thread_summary` | Thread state distribution |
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
| `get_routes` | List all registered web routes/endpoints |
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
| `get_redis_latency` | Measure Redis PING latency over 10 samples (min/avg/max in ms) for each registered client |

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
| `get_recent_logs` | Recent log entries from the built-in ring buffer |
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

### FastAPI Inspector
| Tool | Description |
|------|-------------|
| `get_fastapi_openapi` | List FastAPI routes, schemas, and OpenAPI spec details |

### Warnings Inspector
| Tool | Description |
|------|-------------|
| `get_warnings` | List captured Python warnings with category, message, and location |

### Deadlock & Lock Contention Inspector
| Tool | Description |
|------|-------------|
| `get_lock_contention` | Threading lock contention stats (wait time, hold time, acquisition count) |
| `detect_deadlock` | Analyze all threads for deadlock patterns (circular wait detection) |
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
| `get_config_sources` | Config source hierarchy (env, file, defaults) with effective values |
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
| `detect_pool_leaks` | Heuristic leak detection (growing pool, high wait ratio, saturation) |
| `get_pool_wait_stats` | Connection acquire wait stats (avg, P95, max wait, timeout count) |

### CPU Profiler Inspector
| Tool | Description |
|------|-------------|
| `start_cpu_profile` | Start a CPU profiling session (cProfile/yappi) |
| `stop_cpu_profile` | Stop CPU profiling and return collected profile data |
| `get_top_functions` | Get top CPU-consuming functions from the current profile |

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

### Health Inspector
| Tool | Description |
|------|-------------|
| `get_health_status` | Run all registered health checks and return UP/DOWN/DEGRADED per component |
| `get_health_detail` | Deep-dive into a specific health check component |

### Scheduler Inspector
| Tool | Description |
|------|-------------|
| `get_scheduled_jobs` | List scheduled jobs from APScheduler, Celery beat, or custom registrations |
| `get_job_history` | Get execution history for a specific scheduled job |
| `run_scheduled_job_now` | Manually trigger a registered scheduled job and record its result *(mutating: hidden unless `DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true`)* |

### Security Inspector
| Tool | Description |
|------|-------------|
| `get_auth_config` | List registered authentication configurations (scheme type, token expiry, secret present) |
| `get_active_sessions` | List active user sessions from registered session backends |
| `get_cors_config` | Show CORS configuration: allowed origins, methods, headers, credentials |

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
| `DEBUG_AGENT_BASE_PATH` | `/agent` | Mount path |
| `DEBUG_AGENT_API_KEY` | *(empty = no auth)* | When set, the UI and all `/agent/api/*` require this key |
| `DEBUG_AGENT_CORS_ORIGIN` | `*` | `Access-Control-Allow-Origin`; with an API key set, `*` means same-origin only |
| `DEBUG_AGENT_MAX_SESSIONS` | `200` | In-memory session cap (least-recently-active evicted first) |
| `DEBUG_AGENT_SESSION_TTL_SECONDS` | `3600` | Drop a session's history after this much inactivity |
| `DEBUG_AGENT_MAX_HISTORY` | `100` | Stored messages per session (oldest whole rounds dropped) |
| `DEBUG_AGENT_MAX_BODY_BYTES` | `1048576` | Request body limit for POST endpoints (413 beyond) |
| `DEBUG_AGENT_RATE_LIMIT` | `60` | `POST /agent/api/chat` requests per client IP per minute (429 beyond) |
| `DEBUG_AGENT_ALLOW_MUTATING_TOOLS` | `false` | Opt in to tools with side effects: `trigger_gc`, `set_log_level`, `clear_cache`, `run_scheduled_job_now`, and non-GET/HEAD/OPTIONS requests through `test_endpoint` / `batch_test_endpoints` |
| `DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS` | *(empty)* | Comma-separated extra hosts `test_endpoint` / `batch_test_endpoints` may target (exact host, case-insensitive). Loopback is always allowed; everything else is rejected |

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
rate-limited per client IP (first `X-Forwarded-For` hop when behind a proxy —
only trust it behind one you control). All of this applies to every mount:
Flask (`create_flask_blueprint`), FastAPI (`create_fastapi_router`), Starlette
(`create_starlette_app`) and Django (`create_django_urls`).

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
