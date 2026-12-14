"""Logging inspector: logger hierarchy, in-memory ring buffer, and config."""

from __future__ import annotations

import logging
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from typing import Any

from debug_agent.tool_registry import debug_tool, ToolParam, positive_int

LOG_BUFFER_CAPACITY = 1000  # entries kept in the ring buffer (M8: was 100)


# ─── In-memory ring buffer ───────────────────────────────────────────────────

_log_buffer: deque = deque(maxlen=LOG_BUFFER_CAPACITY)


def _exception_text(record: logging.LogRecord) -> str | None:
    """The exception a record carries, as text; None when it carries none."""
    if not record.exc_info:
        return None
    try:
        return "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
    except Exception:
        return None


class _BufferHandler(logging.Handler):
    """Custom handler that captures log records into the ring buffer."""

    def emit(self, record: logging.LogRecord) -> None:
        _log_buffer.append(
            {
                # `created` is the epoch time of the record; `timestamp` the same moment as RFC 3339.
                "created": record.created,
                "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
                "level": record.levelname,
                "levelno": record.levelno,
                "logger": record.name,
                "source": record.name,
                "message": record.getMessage(),
                "exception": _exception_text(record),
                "module": record.module,
                "line": record.lineno,
            }
        )


# Auto-install on root logger so all logs are captured.
_root_handler = _BufferHandler()
_root_handler.setLevel(logging.DEBUG)
logging.getLogger().addHandler(_root_handler)


# ─── Helpers ─────────────────────────────────────────────────────────────────


_LEVEL_NAMES = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
    logging.NOTSET: "NOTSET",
}


def _level_name(level: int) -> str:
    return _LEVEL_NAMES.get(level, logging.getLevelName(level))


def _describe_handler(handler: logging.Handler) -> dict[str, Any]:
    fmt = handler.formatter
    return {
        "type": type(handler).__name__,
        "level": _level_name(handler.level),
        "formatter": type(fmt).__name__ if fmt else None,
        "format": getattr(fmt, "_fmt", None) if fmt else None,
    }


def _logger_dict(logger: logging.Logger) -> dict[str, Any]:
    return {
        "name": logger.name,
        "level": _level_name(logger.level),
        "effective_level": _level_name(logger.getEffectiveLevel()),
        "propagate": logger.propagate,
        "disabled": logger.disabled,
        "parent": logger.parent.name if logger.parent else None,
        "handlers": [_describe_handler(h) for h in logger.handlers],
    }


# ─── Tools ───────────────────────────────────────────────────────────────────


@debug_tool(
    "get_logging_tree",
    "List all registered Python loggers in the logging module hierarchy (name, level, handlers, propagate, parent)",
)
def get_logging_tree() -> dict:
    manager = logging.Logger.manager
    loggers: list[dict[str, Any]] = []

    # Root logger
    root = logging.getLogger()
    loggers.append(_logger_dict(root))

    # All named loggers from the manager's dict
    for name in sorted(manager.loggerDict.keys()):
        obj = manager.loggerDict[name]
        if isinstance(obj, logging.PlaceHolder):
            # PlaceHolder is an internal node — report it but with minimal info.
            loggers.append(
                {
                    "name": name,
                    "type": "placeholder",
                    "parent": None,
                }
            )
        else:
            loggers.append(_logger_dict(obj))

    return {
        "total_loggers": len(loggers),
        "root_level": _level_name(root.level),
        "loggers": loggers,
    }


_LOG_LEVEL_FILTERS = {"debug": 10, "info": 20, "warn": 30, "error": 40, "fatal": 50}  # the lowest level to return
LOG_LIMIT_DEFAULT = 20  # 20 entries keep a typical answer inside the default M6 budget (12,000 characters)
LOG_LIMIT_MAX = 200


@debug_tool(
    "get_recent_logs",
    "Recent log records of the process, newest first, filtered by level, logger, text and age",
    {
        "limit": ToolParam("Entries to return (default 20, 1 to 200)", required=False),
        "level": ToolParam("The lowest level to return: debug, info, warn, error, fatal", required=False),
        "source": ToolParam("Only this logger (its name) and its children", required=False),
        "contains": ToolParam("Only entries whose message holds this text (case-insensitive)", required=False),
        "since_seconds": ToolParam("Only entries newer than this many seconds", required=False),
    },
)
def get_recent_logs(
    limit: int = ToolParam("Entries to return (default 20, 1 to 200)", required=False, default=LOG_LIMIT_DEFAULT),
    level: str | None = None,
    source: str | None = None,
    contains: str | None = None,
    since_seconds: int | None = None,
) -> dict:
    entries = list(_log_buffer)
    total = len(entries)

    level_name = str(level).lower().strip() if level else None
    if level_name not in _LOG_LEVEL_FILTERS:
        level_name = None
    level_no = _LOG_LEVEL_FILTERS[level_name] if level_name else None
    source_name = str(source) if source else None
    needle = str(contains).lower() if contains else None
    try:
        age = float(since_seconds) if since_seconds else None
        if age is not None and age <= 0:
            age = None
    except (TypeError, ValueError):
        age = None
    cutoff = time.time() - age if age is not None else None
    n = min(LOG_LIMIT_MAX, positive_int(limit, LOG_LIMIT_DEFAULT))

    def _keep(entry: dict) -> bool:
        if level_no is not None and entry.get("levelno", logging.CRITICAL + 10) < level_no:
            return False
        if source_name is not None:
            name = entry.get("source") or ""
            if name != source_name and not name.startswith(source_name + "."):
                return False
        if needle is not None and needle not in str(entry.get("message", "")).lower():
            return False
        if cutoff is not None and float(entry.get("created", 0.0)) < cutoff:
            return False
        return True

    selected = [entry for entry in reversed(entries) if _keep(entry)][:n]
    selected = [{k: v for k, v in entry.items() if k != "levelno"} for entry in selected]
    return {
        "total": total,
        "returned": len(selected),
        "entries": selected,
        "filters": {
            "level": level_name,
            "source": source_name,
            "contains": contains if needle is not None else None,
            "since_seconds": since_seconds if cutoff is not None else None,
            "limit": n,
        },
    }


@debug_tool(
    "get_logging_config",
    "Get logging configuration: root logger level, handler types, formatters, filters",
)
def get_logging_config() -> dict:
    root = logging.getLogger()
    handlers = []
    for handler in root.handlers:
        info = _describe_handler(handler)
        filters = []
        for flt in handler.filters:
            filters.append(
                {
                    "type": type(flt).__name__,
                    "name": getattr(flt, "name", None),
                }
            )
        info["filters"] = filters
        handlers.append(info)

    return {
        "root_level": _level_name(root.level),
        "root_handlers": handlers,
        "handler_count": len(handlers),
        "propagate": root.propagate,
        "buffer_size": len(_log_buffer),
        "buffer_capacity": _log_buffer.maxlen,
    }


@debug_tool(
    "set_log_level",
    "Dynamically set a logger's level (DEBUG/INFO/WARNING/ERROR/CRITICAL)",
    mutating=True,
)
def set_log_level(
    level: str = ToolParam("Level name: DEBUG, INFO, WARNING, ERROR, or CRITICAL"),
    logger_name: str = ToolParam("Logger name (default 'root' for the root logger)", required=False, default="root"),
) -> dict:
    level_upper = str(level).upper().strip()
    level_map = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "WARN": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
        "FATAL": logging.CRITICAL,
        "NOTSET": logging.NOTSET,
    }
    if level_upper not in level_map:
        return {
            "error": f"Unknown level '{level}'. Valid: {', '.join(level_map.keys())}"
        }

    resolved_name = "" if logger_name in (None, "root", "") else logger_name
    logger = logging.getLogger(resolved_name)
    old_level = logger.level
    logger.setLevel(level_map[level_upper])

    return {
        "logger": logger.name or "root",
        "old_level": _level_name(old_level),
        "new_level": level_upper,
    }
