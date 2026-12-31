"""Best-effort export of allowlisted task metadata from a Python worker."""

import os
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

import httpx

_pending = queue.Queue(maxsize=128)
_guard = threading.Lock()
_thread = None


def _send():
    with httpx.Client(timeout=4, follow_redirects=False) as client:
        while True:
            event = _pending.get()
            for attempt in range(3):
                try:
                    response = client.post(
                        "https://agentops-woad.vercel.app/v1/events",
                        headers={
                            "Authorization": "Bearer "
                            + os.environ["AGENTOPS_WRITE_KEY"]
                        },
                        json=[event],
                    )
                    if response.status_code < 500 and response.status_code != 429:
                        break
                except Exception:
                    pass
                time.sleep(0.3 * (2**attempt))
            _pending.task_done()


def observe(project, task):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            global _thread
            if (
                not os.getenv("AGENTOPS_WRITE_KEY")
                or os.getenv("AGENTOPS_ENABLED") != "true"
            ):
                return fn(*args, **kwargs)
            start = time.monotonic()
            failed = True
            skip = False
            decision = "exception"
            try:
                value = fn(*args, **kwargs)
                failed = False
                decision = "completed"
                if project == "ledgerguard" and isinstance(value, dict):
                    skip = not value.get("processed")
                    failed = bool(value.get("error"))
                    outcome = value.get("outcome")
                    if failed:
                        decision = "processing_failed"
                    elif outcome in (
                        "approved",
                        "ready_for_approval",
                        "needs_review",
                        "blocked",
                        "exception_review",
                        "duplicate_hold",
                        "rejected",
                    ):
                        decision = outcome
                return value
            finally:
                if not skip:
                    try:
                        duration = round((time.monotonic() - start) * 1000)
                        event = dict(
                            event_id=str(uuid.uuid4()),
                            trace_id=uuid.uuid4().hex,
                            operation=project + "." + task,
                            occurred_at=datetime.now(timezone.utc).isoformat(),
                            release="vps-1",
                            execution="error" if failed else "ok",
                            decision=decision,
                            duration_ms=duration,
                            attributes={"channel": "worker"},
                        )
                        with _guard:
                            if not _thread or not _thread.is_alive():
                                _thread = threading.Thread(target=_send, daemon=True)
                                _thread.start()
                        _pending.put_nowait(event)
                    except Exception:
                        pass

        return wrapped

    return decorate
