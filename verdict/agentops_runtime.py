"""Best-effort export of allowlisted task metadata from a Python worker.

Nothing here may change the application's result, raise into it, or export content.
Only labels, durations, counts and token usage leave the process.
"""

import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

import httpx

DEFAULT_ENDPOINT = "https://agentops-woad.vercel.app/v1/events"
TRAFFIC = ("customer", "demo", "check", "unknown")
MAX_STEPS = 96
MAX_SPOOLED = 500
SWEEP_SECONDS = 60

# USD per million tokens (input, cached input, output). Costs derived from these are
# estimates: they exclude billing adjustments. A model missing here has no known cost.
PRICE_VERSION = "openai-2026-12"
PRICES = {"gpt-4.1-mini": (0.40, 0.10, 1.60)}

# What went wrong, as one label. AgentOps explains each of these to the owner.
CAUSES = (
    "provider_timeout",
    "provider_error",
    "rate_limited",
    "auth_failed",
    "credit_exhausted",
    "spend_cap",
    "database_unavailable",
    "bad_request",
    "bad_output",
    "code_error",
    "unknown",
)

_log = logging.getLogger("agentops")
_pending = queue.Queue(maxsize=128)
_guard = threading.Lock()
_thread = None
_task = ContextVar("agentops_task", default=None)

# Delivery counters for this process. Failures are otherwise invisible by design.
stats = {"queued": 0, "delivered": 0, "dropped": 0, "failed": 0, "rejected": 0}


def _count(name):
    with _guard:
        stats[name] += 1


def cause(error):
    """Reduce an exception to one label. Its text is inspected here and never exported."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        found = _cause(error)
        if found != "unknown":
            return found
        error = error.__cause__ or error.__context__
    return "unknown"


def _cause(error):
    kind = type(error).__name__
    module = type(error).__module__ or ""
    text = str(error)[:2000].lower()
    response = getattr(error, "response", None) if "httpx" in module else None
    status = getattr(response, "status_code", None) or getattr(error, "status_code", None)
    if status in (401, 403):
        return "auth_failed"
    if status == 429:
        try:
            body = response.text[:2000].lower()
        except Exception:
            body = ""
        return "credit_exhausted" if "insufficient_quota" in body + text else "rate_limited"
    if isinstance(status, int) and status >= 500:
        return "provider_error"
    if isinstance(status, int) and status >= 400:
        return "bad_request"
    if module.startswith(("psycopg", "sqlalchemy", "sqlite3")):
        return "database_unavailable" if "OperationalError" in kind else "code_error"
    if "Timeout" in kind:
        return "provider_timeout"
    if "httpx" in module or isinstance(error, ConnectionError):
        return "provider_error"
    if "spend cap" in text:
        return "spend_cap"
    if kind in ("ValidationError", "JSONDecodeError"):
        return "bad_output"
    if isinstance(
        error,
        (TypeError, AttributeError, LookupError, NameError, ArithmeticError, ImportError),
    ):
        return "code_error"
    return "unknown"


def _label(value):
    text = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(value or ""))[:48]
    return text or "unknown"


def _endpoint():
    url = os.getenv("AGENTOPS_ENDPOINT") or DEFAULT_ENDPOINT
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    # The writer key travels with the event, so plain HTTP is for this machine only.
    if parts.scheme == "https" or (parts.scheme == "http" and local):
        return url
    return None


def _enabled():
    return bool(
        os.getenv("AGENTOPS_WRITE_KEY")
        and os.getenv("AGENTOPS_ENABLED") == "true"
        and _endpoint()
    )


def _spool():
    """Folder that keeps undelivered events across restarts. Optional."""
    folder = os.getenv("AGENTOPS_SPOOL")
    return Path(folder) if folder else None


def _keep(event):
    folder = _spool()
    if not folder:
        return
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in folder.glob("*.json")) >= MAX_SPOOLED:
            _log.warning("AgentOps spool full, event kept in memory only")
            return
        # Write then rename, so a crash cannot leave half an event behind.
        part = folder / (event["event_id"] + ".part")
        part.write_text(json.dumps(event), encoding="utf-8")
        part.replace(folder / (event["event_id"] + ".json"))
    except OSError:
        _log.warning("AgentOps could not write its spool")


def _forget(event):
    folder = _spool()
    if folder:
        try:
            (folder / (event["event_id"] + ".json")).unlink(missing_ok=True)
        except OSError:
            pass


def _sweep(client):
    """Retry what an earlier crash or outage left. The collector ignores duplicates."""
    folder = _spool()
    if not folder:
        return
    for path in sorted(folder.glob("*.json")):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
            outcome = _deliver(client, event)
        except (OSError, ValueError):
            continue
        if outcome == "failed":
            return  # Still offline. Try again on the next sweep.
        _count(outcome)
        _forget(event)


def _deliver(client, event):
    for attempt in range(3):
        try:
            response = client.post(
                _endpoint(),
                headers={"Authorization": "Bearer " + os.environ["AGENTOPS_WRITE_KEY"]},
                json=[event],
            )
            if response.status_code == 200:
                result = response.json()["results"][0]
                return (
                    "delivered" if result in ("accepted", "duplicate") else "rejected"
                )
            if response.status_code < 500 and response.status_code != 429:
                return "rejected"
        except Exception:
            pass
        time.sleep(0.3 * (2**attempt))
    return "failed"


def _send():
    with httpx.Client(timeout=4, follow_redirects=False) as client:
        _sweep(client)
        while True:
            try:
                event = _pending.get(timeout=SWEEP_SECONDS)
            except queue.Empty:
                _sweep(client)
                continue
            try:
                outcome = _deliver(client, event)
                _count(outcome)
                if outcome != "failed":
                    _forget(event)
                if outcome != "delivered":
                    # The event ID is random. Never log the event itself.
                    _log.warning("AgentOps event %s %s", event["event_id"], outcome)
            finally:
                _pending.task_done()


def _enqueue(event):
    global _thread
    _keep(event)
    with _guard:
        if not _thread or not _thread.is_alive():
            _thread = threading.Thread(target=_send, daemon=True)
            _thread.start()
    try:
        _pending.put_nowait(event)
    except queue.Full:
        _count("dropped")
        _log.warning("AgentOps queue full, event dropped")
    else:
        _count("queued")


@contextmanager
def step(name):
    """Time one stage of the current task. Does nothing outside a task."""
    task = _task.get()
    if task is None or len(task["spans"]) >= MAX_STEPS:
        yield
        return
    began = time.monotonic()
    span = dict(
        name=_label(name),
        span_id=uuid.uuid4().hex[:16],
        offset_ms=round((began - task["start"]) * 1000),
        duration_ms=0,
        status="ok",
    )
    if task["parent"]:
        span["parent_span_id"] = task["parent"]
    task["spans"].append(span)
    outer, task["parent"] = task["parent"], span["span_id"]
    try:
        yield
    except BaseException:
        span["status"] = "error"
        raise
    finally:
        span["duration_ms"] = round((time.monotonic() - began) * 1000)
        task["parent"] = outer


def record_usage(model, usage):
    """Add one provider call, given an OpenAI chat-completions `usage` object."""
    task = _task.get()
    if task is None:
        return
    try:
        total = task["usage"]
        total["models"].add(_label(model))
        total["calls"] += 1
        spent, out = int(usage["prompt_tokens"]), int(usage["completion_tokens"])
        cached = int(
            (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        )
        total["input"] += spent
        total["cached"] += cached
        total["output"] += out
        total["measured"] += 1
        if model in PRICES:
            fresh_price, cached_price, output_price = PRICES[model]
            total["cost"] += (
                (spent - cached) * fresh_price
                + cached * cached_price
                + out * output_price
            ) / 1_000_000
            total["priced"] += 1
    except Exception:
        # The call still counts, so an unreadable usage object makes the total unknown.
        pass


def annotate(decision=None, traffic=None, error=None):
    """Set the business decision, traffic type or caught error of the current task."""
    task = _task.get()
    if task is None:
        return
    if decision:
        task["decision"] = _label(decision)
    if traffic in TRAFFIC:
        task["traffic"] = traffic
    if error is not None:
        task["cause"] = cause(error)


def _usage(total):
    """Report totals only when every call was measured. A partial sum would mislead."""
    calls = total["calls"]
    if not calls or total["measured"] != calls:
        return {"source": "unknown"}
    usage = dict(
        input_tokens=total["input"],
        cached_tokens=total["cached"],
        output_tokens=total["output"],
        source="reported",
    )
    if total["priced"] == calls:
        usage.update(
            cost_usd=round(total["cost"], 8),
            source="estimated",
            price_version=PRICE_VERSION,
        )
    return usage


def _event(project, name, task, duration, failed, decision):
    reason = {"reason": task["cause"] or "unknown"} if failed else {}
    attributes = {"channel": "worker"}
    models = task["usage"]["models"]
    if models:
        attributes["model"] = models.copy().pop() if len(models) == 1 else "multiple"
    # An operator probe overrides whatever the application says about its input.
    forced = os.getenv("AGENTOPS_TRAFFIC")
    return dict(
        event_id=str(uuid.uuid4()),
        trace_id=uuid.uuid4().hex,
        operation=project + "." + name,
        occurred_at=datetime.now(UTC).isoformat(),
        release=_label(os.getenv("AGENTOPS_RELEASE")),
        execution="error" if failed else "ok",
        decision=decision,
        **reason,
        traffic=forced if forced in TRAFFIC else task["traffic"],
        duration_ms=duration,
        attributes=attributes,
        usage=_usage(task["usage"]),
        spans=task["spans"],
    )


def observe(project, name, summarize=None):
    """Report one event per call. `summarize(value)` may return `skip`, `failed`
    and `decision`. A decision set with `annotate` is used when it returns none."""

    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not _enabled():
                return fn(*args, **kwargs)
            task = dict(
                start=time.monotonic(),
                spans=[],
                parent=None,
                decision=None,
                cause=None,
                traffic="unknown",
                usage=dict(
                    calls=0,
                    measured=0,
                    priced=0,
                    input=0,
                    cached=0,
                    output=0,
                    cost=0.0,
                    models=set(),
                ),
            )
            token = _task.set(task)
            returned, value = False, None
            try:
                value = fn(*args, **kwargs)
                returned = True
                return value
            except Exception as error:
                try:
                    task["cause"] = cause(error)
                except Exception:
                    pass
                raise
            finally:
                _task.reset(token)
                try:
                    duration = round((time.monotonic() - task["start"]) * 1000)
                    summary = (summarize(value) if summarize and returned else None) or {}
                    if not summary.get("skip"):
                        if returned:
                            decision = _label(
                                summary.get("decision") or task["decision"] or "completed"
                            )
                        else:
                            decision = "exception"
                        failed = not returned or bool(summary.get("failed"))
                        _enqueue(_event(project, name, task, duration, failed, decision))
                except Exception:
                    _log.warning("AgentOps could not record a task")

        return wrapped

    return decorate


def flush(timeout=10):
    """Wait for queued events. For scripts and tests, not for request handlers."""
    limit = time.monotonic() + timeout
    while _pending.unfinished_tasks and time.monotonic() < limit:
        time.sleep(0.02)
    return not _pending.unfinished_tasks
