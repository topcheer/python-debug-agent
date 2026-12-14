"""Scheduler inspector: scheduled jobs from APScheduler, Celery beat, or custom.

Register custom scheduled jobs at runtime:

    from debug_agent.inspectors.scheduler_inspector import register_scheduled_job
    register_scheduled_job("cleanup", "every 30s")
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from debug_agent.tool_registry import debug_tool, ToolParam, positive_int
from debug_agent.tool_timeout import run_io_with_timeout

JOB_CALLBACK_TIMEOUT_SECONDS = 10.0


# ─── Registration ─────────────────────────────────────────────────────────────

_scheduled_jobs: dict[str, dict[str, Any]] = {}


def register_scheduled_job(name: str, schedule: str, job_fn=None) -> None:
    """Register a scheduled job for introspection.

    *schedule* is a human-readable string (e.g. ``"every 30s"``, ``"*/5 * * * *"``).
    *job_fn* is optional — pass the actual callable for richer introspection.
    """
    _scheduled_jobs[name] = {
        "schedule": schedule,
        "next_run": None,
        "last_run": None,
        "last_status": None,
        "history": [],
        "job_fn": job_fn,
    }


def record_job_run(name: str, status: str, details: Any = None, duration_ms: float | None = None, error: Any = None) -> None:
    """Record an execution for a registered job (call from the scheduler loop).

    *duration_ms* (how long the run took) and *error* (the failure, for a run that failed)
    are optional; without them the job's history reports null for them.
    """
    job = _scheduled_jobs.get(name)
    if job is None:
        return
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    started = now
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        started = (now_dt - timedelta(milliseconds=float(duration_ms))).isoformat()
    job["last_run"] = now
    job["last_status"] = status
    job["history"].append({
        "timestamp": now,
        "started_at": started,
        "duration_ms": float(duration_ms) if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) else None,
        "status": status,
        "details": details,
        "error": error,
    })
    # Cap history to last 100 runs
    if len(job["history"]) > 100:
        job["history"] = job["history"][-100:]


def set_next_run(name: str, next_run: str | None) -> None:
    """Update the *next_run* timestamp for a registered job."""
    job = _scheduled_jobs.get(name)
    if job is not None:
        job["next_run"] = next_run


# ─── Framework auto-detection ─────────────────────────────────────────────────


def _detect_apscheduler() -> list[dict] | None:
    try:
        from apscheduler.schedulers.base import BaseScheduler  # type: ignore

        results: list[dict] = []
        for scheduler in _find_instances(BaseScheduler):
            for job in scheduler.get_jobs():  # type: ignore[attr-defined]
                results.append({
                    "name": str(job.id),
                    "schedule": str(job.trigger),
                    "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                    "func": str(job.func),
                    "source": "APScheduler",
                })
        return results if results else None
    except Exception:
        return None


def _detect_celery_beat() -> list[dict] | None:
    try:
        from celery import Celery  # type: ignore

        results: list[dict] = []
        for app in _find_instances(Celery):
            beat = getattr(app.conf, "beat_schedule", None)
            if not beat:
                continue
            for task_name, entry in beat.items():
                results.append({
                    "name": task_name,
                    "schedule": str(entry.get("schedule", "")),
                    "task": entry.get("task", ""),
                    "source": "Celery Beat",
                })
        return results if results else None
    except Exception:
        return None


def _find_instances(base_cls: type) -> list:
    """Scan gc objects for live instances of *base_cls* (best-effort)."""
    try:
        import gc
        return [obj for obj in gc.get_objects() if isinstance(obj, base_cls)]
    except Exception:
        return []


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_scheduled_jobs",
    "List scheduled jobs from APScheduler, Celery beat, or custom registrations",
)
def get_scheduled_jobs() -> dict:
    jobs: list[dict] = []

    # Registered custom jobs
    for name, job in _scheduled_jobs.items():
        jobs.append({
            "name": name,
            "schedule": job.get("schedule"),
            "next_run": job.get("next_run"),
            "last_run": job.get("last_run"),
            "last_status": job.get("last_status"),
            "source": "custom",
        })

    # APScheduler
    aps = _detect_apscheduler()
    if aps:
        jobs.extend(aps)

    # Celery beat
    beat = _detect_celery_beat()
    if beat:
        jobs.extend(beat)

    if not jobs:
        return {
            "jobs": [],
            "count": 0,
            "message": (
                "No scheduled jobs found. Use register_scheduled_job(name, schedule) "
                "or install APScheduler / configure Celery beat."
            ),
        }

    return {"count": len(jobs), "jobs": jobs}


def _history_entry(entry: dict) -> dict:
    """One run under the contract of get_job_history (M8): the keys the entry had, plus
    started_at, duration_ms and error. A failure recorded with its traceback under
    ``details`` reports that text as its error."""
    out = dict(entry)
    out.setdefault("started_at", entry.get("timestamp"))
    out.setdefault("duration_ms", None)
    out.setdefault("error", None)
    if out["error"] is None and entry.get("status") == "failed":
        out["error"] = entry.get("details")
    return out


@debug_tool(
    "get_job_history",
    "Recent runs of registered scheduled jobs: runs, successes, failures, average duration, last run, newest history entries",
    {
        "job_name": ToolParam("Only this job. Omitted: every registered job.", required=False),
        "limit": ToolParam("History entries to return per job, newest first (default 50, 1 to 500)", required=False),
    },
)
def get_job_history(
    job_name: str | None = None,
    limit: int = ToolParam(
        "History entries to return per job, newest first (default 50, 1 to 500)", required=False, default=50
    ),
) -> dict:
    jobs = dict(_scheduled_jobs)
    wanted = str(job_name) if job_name is not None else None
    if wanted is not None and wanted not in jobs:
        return {
            "error": f"No custom job registered for '{wanted}'",
            "note": "History is only tracked for jobs registered via register_scheduled_job().",
            "available": list(jobs.keys()),
            "job_count": len(jobs),
            "jobs": [],
            "message": (
                f"No job is registered under the name '{wanted}'. "
                "Register it with register_scheduled_job(name, schedule)."
            ),
        }
    if wanted is not None:
        jobs = {wanted: jobs[wanted]}

    if not jobs:
        return {
            "job_count": 0,
            "jobs": [],
            "available": None,
            "message": (
                "No scheduled jobs registered. Register one with register_scheduled_job(name, schedule); "
                "its runs are recorded with record_job_run(name, status)."
            ),
        }

    n = min(500, positive_int(limit, 50))  # 1 to 500; anything else is the default
    reports: list[dict] = []
    for name, job in jobs.items():
        history = job.get("history", [])
        durations = [e["duration_ms"] for e in history if isinstance(e.get("duration_ms"), (int, float))]
        last_failed = next((e for e in reversed(history) if e.get("status") == "failed"), None)
        reports.append({
            "job_name": name,
            "total_runs": len(history),
            "successful": sum(1 for e in history if e.get("status") == "success"),
            "failed": sum(1 for e in history if e.get("status") == "failed"),
            "avg_duration_ms": round(sum(durations) / len(durations), 3) if durations else None,
            "last_run": job.get("last_run"),
            "last_status": job.get("last_status"),
            "last_error": _history_entry(last_failed).get("error") if last_failed else None,
            "history": [_history_entry(e) for e in reversed(history[-n:])],
            "schedule": job.get("schedule"),  # the key the tool had before M8
        })

    result: dict[str, Any] = {"job_count": len(reports), "jobs": reports, "available": None, "message": None}
    if wanted is not None:
        # The keys the tool returned before M8, when one job was asked for.
        (report,) = reports
        result.update({
            "job_name": wanted,
            "schedule": report["schedule"],
            "last_run": report["last_run"],
            "last_status": report["last_status"],
            "total_runs": report["total_runs"],
            "history": report["history"],
        })
    return result


# ─── Convenience: execute + record a job on demand ─────────────────────────────


def run_job(name: str) -> Any:
    """Execute a registered job by name, record the outcome, and return its result."""
    job = _scheduled_jobs.get(name)
    if job is None:
        raise KeyError(f"No scheduled job registered for '{name}'")
    fn = job.get("job_fn")
    if fn is None:
        raise ValueError(f"Job '{name}' has no callable attached")
    started = time.perf_counter()
    try:
        result = fn()
        record_job_run(
            name, "success", details=str(result) if result is not None else None,
            duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
        )
        return result
    except Exception as exc:
        import traceback
        record_job_run(
            name, "failed", details=traceback.format_exc(), error=str(exc),
            duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
        )
        raise


@debug_tool(
    "run_scheduled_job_now",
    "Manually trigger a registered scheduled job and record its result",
    mutating=True,
)
def run_scheduled_job_now(
    job_name: str = ToolParam("Name of the registered scheduled job to trigger"),
) -> dict:
    job_name = str(job_name)
    job = _scheduled_jobs.get(job_name)
    if job is None:
        return {
            "error": f"No scheduled job registered for '{job_name}'",
            "available": list(_scheduled_jobs.keys()),
        }
    if job.get("job_fn") is None:
        return {
            "error": f"Job '{job_name}' has no callable attached (metadata-only registration)",
        }
    try:
        result = run_io_with_timeout(
            lambda: run_job(job_name),
            JOB_CALLBACK_TIMEOUT_SECONDS,
            label=f"scheduled job '{job_name}'",
        )
        return {"job_name": job_name, "status": "success", "result": str(result)}
    except Exception as exc:
        return {"job_name": job_name, "status": "failed", "error": str(exc)}
