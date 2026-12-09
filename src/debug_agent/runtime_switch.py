"""Runtime switch: the process-wide on/off gate of the agent (mirrors go-debug-agent runtime_switch.go).

Without the opt-in (``AgentConfig.runtime_toggle`` / ``DEBUG_AGENT_RUNTIME_TOGGLE``)
the gate is always open and the agent behaves exactly as before:
``DEBUG_AGENT_ENABLED=false`` at start-up is a hard-off that nothing can undo while
the process runs.

With the opt-in the gate can be closed and opened while the process runs, from two
sources:

- a switch file (``AgentConfig.enabled_file`` / ``DEBUG_AGENT_ENABLED_FILE``) polled
  once a second by its own daemon thread (independent of the flight recorder, so it
  also runs when sampling is disabled) - content true/false, 1/0, yes/no, on/off,
  enabled/disabled; a missing, unreadable or unparsable file keeps the last state;
- :func:`set_enabled`, for applications that drive the switch from their own admin
  UI or config centre. The result sticks until the file content changes: the poller
  only applies the file when its content differs from the last applied content.

While the gate is closed every agent endpoint answers 404 (before CORS, auth, rate
limiting and body limits, so nothing of the agent is visible) and the flight recorder
pauses. A request that already passed the gate finishes; sessions, history and the
ring buffers are kept for when the gate reopens.

There is deliberately no HTTP endpoint for the switch: a switched-off agent must
offer nothing to probe.
"""

from __future__ import annotations

import logging
import threading

from debug_agent.config import AgentConfig

logger = logging.getLogger("debug_agent")

# How often the switch file is re-read.
SWITCH_POLL_INTERVAL_SECONDS = 1.0
SWITCH_THREAD_NAME = "debug-agent-runtime-switch"

_TRUE_WORDS = frozenset({"true", "1", "yes", "on", "enabled"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off", "disabled"})


# The gate starts open: tools may run without an engine ever being created, and the
# default (no opt-in) must behave exactly as before.
_toggleable = False
_open = True

_lock = threading.Lock()        # guards everything below and the open/closed swap
_file = ""                      # switch file, "" = no file polling
_last_content = ""              # last content applied from the file
_warned = ""                    # kind of the last problem logged (once per kind)
_stop: threading.Event | None = None   # set to end the poller loop
_thread: threading.Thread | None = None


def is_enabled() -> bool:
    """Report whether the agent currently serves requests and samples."""
    return _open


def set_enabled(enabled: bool) -> bool:
    """Open or close the gate and report whether the call had an effect.

    A no-op (``False``) unless ``runtime_toggle`` was opted into - a hard-off agent
    (``DEBUG_AGENT_ENABLED=false``) can then also never be switched on from inside
    the process. ``True`` means the state was applied (also when it did not change).
    """
    global _open
    if not _toggleable:
        return False
    wanted = bool(enabled)
    with _lock:
        changed = _open != wanted
        _open = wanted
    if changed:
        logger.info("[debug-agent] runtime switch: agent %s (API)", _on_off(wanted))
    return True


def configure_runtime_switch(cfg: AgentConfig) -> None:
    """Apply the opt-in and the switch file.

    Runs once per process: the first configuration that opts in wins, like the
    flight recorder. ``DebugEngine`` calls it before the recorder starts, so the
    file's initial state is in place before the first sample.
    """
    global _toggleable, _open, _file, _last_content, _stop, _thread
    with _lock:
        if _toggleable:
            # Already configured: a later mount neither re-reads the file nor
            # reopens a gate that was closed since.
            return
        _open = True
        # enabled=false is a hard-off: nothing is created and no opt-in can undo it.
        _toggleable = bool(cfg.runtime_toggle) and bool(cfg.enabled)
        if not _toggleable or not cfg.enabled_file:
            return
        _file = cfg.enabled_file
        # The file decides the initial state; when it cannot be read or parsed the
        # agent starts open (the operator asked for a toggle, not for "off").
        content = read_switch_file(_file)
        if content is not None:
            wanted = parse_switch_content(content)
            if wanted is not None:
                _last_content = content
                _open = wanted
        _stop = threading.Event()
        _thread = threading.Thread(
            target=_run_switch_poller, args=(_stop,), name=SWITCH_THREAD_NAME, daemon=True
        )
        _thread.start()


def read_switch_file(path: str) -> str | None:
    """The file's trimmed content, or ``None`` when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return data.decode("utf-8", "replace").strip()


def parse_switch_content(content: str) -> bool | None:
    """Map the (trimmed) file content onto True/False; ``None`` when unparsable."""
    lowered = content.strip().lower()
    if lowered in _TRUE_WORDS:
        return True
    if lowered in _FALSE_WORDS:
        return False
    return None


def poll_switch_file() -> None:
    """Apply the switch file only when its content changed since the last
    application, so a programmatic ``set_enabled`` is not overwritten every second."""
    global _open, _last_content, _warned
    with _lock:
        if not _file:
            return
        content = read_switch_file(_file)
        if content is None:
            _warn_once("read", "switch file %s cannot be read; the last state is kept", _file)
            return
        if content == _last_content:
            return
        wanted = parse_switch_content(content)
        if wanted is None:
            _warn_once(
                "parse", "switch file %s holds %r (want true/false); the last state is kept", _file, content
            )
            return
        _last_content = content
        _warned = ""
        if _open != wanted:
            _open = wanted
            logger.info("[debug-agent] runtime switch: agent %s (file %s)", _on_off(wanted), _file)


def _run_switch_poller(stop: threading.Event) -> None:
    while not stop.wait(SWITCH_POLL_INTERVAL_SECONDS):
        poll_switch_file()


def _warn_once(kind: str, message: str, *args) -> None:
    """Log each kind of problem once, until a valid change is applied.

    Called with ``_lock`` held: only touches ``_warned``.
    """
    global _warned
    if _warned == kind:
        return
    _warned = kind
    logger.warning("[debug-agent] runtime switch: " + message, *args)


def _on_off(enabled: bool) -> str:
    return "enabled" if enabled else "disabled"


def _reset_runtime_switch(toggleable: bool = False) -> None:
    """Restore the module state between tests: stop the poller, forget the file, open the gate."""
    global _toggleable, _open, _file, _last_content, _warned, _stop, _thread
    with _lock:
        stop, thread = _stop, _thread
        _stop, _thread = None, None
        _file, _last_content, _warned = "", "", ""
        _toggleable = bool(toggleable)
        _open = True
    if stop is not None:
        stop.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=SWITCH_POLL_INTERVAL_SECONDS * 2)
