"""
Copyscan-AllInOne - run controller (server side of a graphical front-end).

Runs the workflow in a background thread and exposes everything a browser
needs, without knowing anything about HTTP:

    controller.start(options)            launch a run
    controller.cancel()                  ask the run to stop (cooperative)
    controller.answer(question_id, a)    answer a pending question
    controller.snapshot()                full current state (for a page load / F5)
    controller.events_since(seq, t)      incremental updates (long polling / SSE)

State lives here, on the server: closing the tab or reloading the page never
affects the run, and a freshly loaded page rebuilds its display from
snapshot() and then follows events_since(snapshot["seq"]).

Every event describes a "latest value" (a step status, a progress counter,
the run state...), never a delta, so replaying an event twice is harmless.
"""

import logging
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from enum import Enum
from typing import Any, Callable, Deque, Dict, Iterator, Optional, Sequence, Tuple

from ui import (
    Option, ProgressHandle, WorkflowAborted, WorkflowCancelled, WorkflowUI,
)

# Most lines kept per issue report (a huge list would bloat every snapshot).
MAX_ISSUE_LINES = 2000


class RunState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"   # a question is pending
    CANCELLING = "cancelling"         # cancel requested, run not stopped yet
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


ACTIVE_STATES = (RunState.RUNNING, RunState.WAITING_INPUT, RunState.CANCELLING)

# Executes one run: (ui, options) -> None. Raises WorkflowAborted /
# WorkflowCancelled / any exception to end the run abnormally.
Runner = Callable[[WorkflowUI, Dict[str, Any]], None]


class EventLog:
    """Thread-safe, bounded, numbered event journal.

    Sequence numbers only ever increase. When the bounded buffer has already
    dropped events a client asked for, read() reports truncated=True and the
    client must resynchronise from a snapshot.
    """

    def __init__(self, capacity: int = 5000):
        self._events: Deque[dict] = deque(maxlen=capacity)
        self._seq = 0
        self._cond = threading.Condition()

    @property
    def last_seq(self) -> int:
        with self._cond:
            return self._seq

    def append(self, kind: str, **data: Any) -> int:
        """Adds one event and wakes up every waiting reader. Returns its seq."""
        with self._cond:
            self._seq += 1
            self._events.append({"seq": self._seq, "ts": time.time(), "kind": kind, "data": data})
            self._cond.notify_all()
            return self._seq

    def read(self, since: int = 0, timeout: float = 0.0) -> dict:
        """Returns {"events": [...], "last_seq": n, "truncated": bool} for
        every event with seq > since. With timeout > 0, waits up to that many
        seconds for something new when there is nothing yet."""
        with self._cond:
            if timeout > 0 and self._seq <= since:
                self._cond.wait_for(lambda: self._seq > since, timeout)
            first = self._events[0]["seq"] if self._events else self._seq + 1
            return {
                "events": [e for e in self._events if e["seq"] > since],
                "last_seq": self._seq,
                "truncated": since + 1 < first,
            }


class _WebProgressHandle(ProgressHandle):
    """Progress counter of one WorkflowUI.progress() block. Advancing it is
    also where a pending cancellation takes effect, which makes every step
    cancellable without any change to the step itself."""

    MIN_INTERVAL = 0.2  # seconds between two progress events

    def __init__(self, ui: "WebUI", description: str, total: int):
        self._ui = ui
        self._lock = threading.Lock()
        self.description = description
        self.total = total
        self.current = 0
        self._last_emit = 0.0

    def advance(self, amount: int = 1) -> None:
        self._ui.check_cancelled()
        now = time.monotonic()
        with self._lock:
            self.current += amount
            current = self.current
            due = current >= self.total or now - self._last_emit >= self.MIN_INTERVAL
            if due:
                self._last_emit = now
        if due:
            self._ui.emit_progress(self, current, done=False)

    def snapshot(self) -> dict:
        with self._lock:
            return {"description": self.description, "current": self.current, "total": self.total}


class WebUI(WorkflowUI):
    """WorkflowUI for a graphical front-end: instead of printing or
    prompting, everything is written to an EventLog and the current view
    (step statuses, progress, pending question) is kept for snapshots."""

    def __init__(self, log: EventLog, state_hook: Optional[Callable[[RunState], None]] = None,
                 review_hook: Optional[Callable[[Optional[int], Any], None]] = None):
        self._log = log
        self._state_hook = state_hook or (lambda state: None)
        # Called with (port, app) when the Step 2 review starts and with
        # (None, None) when it ends. Without a hook the front-end cannot
        # serve the review pages, so Step 2 falls back to its own browser.
        self._review_hook = review_hook
        self._review_open = False
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._answer_event = threading.Event()
        self._answer: Optional[str] = None
        self._question: Optional[dict] = None
        self._steps: Dict[str, str] = {}
        self._progress: Optional[_WebProgressHandle] = None
        self._issues: Dict[str, dict] = {}   # report title -> latest report

    @property
    def embedded_review(self) -> bool:  # type: ignore[override]
        return self._review_hook is not None

    # ----- WorkflowUI -----
    def message(self, text: str, level: str = "info") -> None:
        self._log.append("message", level=level, text=text)

    @contextmanager
    def progress(self, description: str, total: int) -> Iterator[ProgressHandle]:
        handle = _WebProgressHandle(self, description, total)
        with self._lock:
            self._progress = handle
        self.emit_progress(handle, 0, done=False)
        try:
            yield handle
        finally:
            with self._lock:
                self._progress = None
            self.emit_progress(handle, handle.current, done=True)

    def ask_action(self, title: str, options: Sequence[Option]) -> str:
        question = {
            "id": uuid.uuid4().hex[:8],
            "title": title,
            "options": [{"label": label, "action": action} for label, action in options],
        }
        with self._lock:
            self._answer = None
            self._answer_event.clear()
        # State first, question second: any snapshot or event that shows the
        # question must already say "waiting_input", never "running".
        self._state_hook(RunState.WAITING_INPUT)
        with self._lock:
            self._question = question
        self._log.append("question", **question)
        try:
            # Wake up regularly so that a cancellation also frees a pending question.
            while not self._answer_event.wait(0.2):
                self.check_cancelled()
            return self._answer  # type: ignore[return-value]
        finally:
            with self._lock:
                self._question = None
            self._state_hook(RunState.RUNNING)

    def acknowledge(self, text: str) -> None:
        # Nobody is there to press ENTER: just record the message.
        self.message(text, "dim")

    def step_status(self, step_key: str, status: str) -> None:
        with self._lock:
            self._steps[step_key] = status
        self._log.append("step", key=step_key, status=status)

    def review_started(self, port: int, review_app) -> None:
        with self._lock:
            self._review_open = True
        if self._review_hook:
            self._review_hook(port, review_app)
        self._log.append("review", open=True)

    def review_finished(self) -> None:
        with self._lock:
            was_open, self._review_open = self._review_open, False
        if not was_open:
            return
        if self._review_hook:
            self._review_hook(None, None)
        self._log.append("review", open=False)

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise WorkflowCancelled()

    def report_issues(self, title: str, groups: Sequence[Tuple[str, Sequence[str]]]) -> None:
        """Keeps the latest report per title (a rescan replaces the previous
        list, an empty report removes it). Stays available until the next
        run starts, so the user can read it while deciding and afterwards."""
        remaining = MAX_ISSUE_LINES
        total = 0
        kept = []
        for heading, lines in groups:
            lines = list(lines)
            total += len(lines)
            shown = lines[:max(remaining, 0)]
            remaining -= len(shown)
            if shown:
                kept.append({"heading": heading, "lines": shown})

        report = {"title": title, "count": total, "truncated": total > MAX_ISSUE_LINES, "groups": kept}
        with self._lock:
            if total:
                self._issues[title] = report
            else:
                self._issues.pop(title, None)
        self._log.append("issues", **report)

    # ----- called by RunController / front-end -----
    def emit_progress(self, handle: _WebProgressHandle, current: int, done: bool) -> None:
        self._log.append(
            "progress", description=handle.description, current=current,
            total=handle.total, done=done,
        )

    def answer(self, question_id: str, action: str) -> Optional[str]:
        """Answers the pending question. Returns None on success, otherwise
        a message explaining why the answer was refused (stale question id,
        unknown action...)."""
        with self._lock:
            question = self._question
            if question is None or question["id"] != question_id:
                return "No such pending question (already answered or expired)."
            if action not in {option["action"] for option in question["options"]}:
                return f"Invalid action: {action!r}."
            self._answer = action
            self._question = None
        self._log.append("answered", id=question_id, action=action)
        self._answer_event.set()
        return None

    def request_cancel(self) -> None:
        self._cancel.set()

    def reset(self) -> None:
        """Forgets everything about the previous run."""
        with self._lock:
            self._cancel.clear()
            self._answer_event.clear()
            self._answer = None
            self._question = None
            self._progress = None
            self._steps = {}
            self._issues = {}
            self._review_open = False

    def clear_transient(self) -> None:
        """Drops what only makes sense while a run is active (question,
        progress bar); step statuses stay visible after the run."""
        with self._lock:
            self._question = None
            self._progress = None

    def view(self) -> dict:
        with self._lock:
            progress = self._progress
            question = self._question
            return {
                "steps": dict(self._steps),
                "progress": progress.snapshot() if progress else None,
                "question": dict(question) if question else None,
                "issues": list(self._issues.values()),
                "review_open": self._review_open,
            }


class RunController:
    """Owns the run thread and the run state machine:

        idle -> running <-> waiting_input -> done | error | cancelled
                    \\-> cancelling -> cancelled   (cancel requested)

    A new run can start from idle or from any finished state.
    """

    def __init__(self, runner: Runner, history: int = 5000,
                 review_hook: Optional[Callable[[Optional[int], Any], None]] = None):
        self._runner = runner
        self._log = EventLog(history)
        self._lock = threading.RLock()
        self._state = RunState.IDLE
        self._error: Optional[str] = None
        self._run_id = 0
        self._run_seq = 0
        self._started_at: Optional[float] = None
        self._finished_at: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        self._ui = WebUI(self._log, state_hook=self._on_ui_state, review_hook=review_hook)

    # ----- public API -----
    @property
    def state(self) -> RunState:
        with self._lock:
            return self._state

    def start(self, options: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        """Starts a run in a background thread. Returns (started, message)."""
        options = dict(options or {})
        with self._lock:
            if self._state in ACTIVE_STATES:
                return False, "A run is already in progress."
            self._run_id += 1
            self._error = None
            self._started_at = time.time()
            self._finished_at = None
            self._ui.reset()
            self._run_seq = self._log.append("run_started", run_id=self._run_id, options=options)
            self._set_state_locked(RunState.RUNNING)
            self._thread = threading.Thread(
                target=self._run, args=(options,), name=f"copyscan-run-{self._run_id}", daemon=True
            )
            self._thread.start()
        return True, ""

    def cancel(self) -> bool:
        """Asks the active run to stop at its next opportunity (the next
        progress step, the next workflow step, or immediately if it is
        waiting for an answer). Returns False when no run is active."""
        with self._lock:
            if self._state not in (RunState.RUNNING, RunState.WAITING_INPUT):
                return False
            self._set_state_locked(RunState.CANCELLING)
        self._ui.request_cancel()
        return True

    def answer(self, question_id: str, action: str) -> Optional[str]:
        """Answers the pending question; None on success, else the reason."""
        return self._ui.answer(question_id, action)

    def snapshot(self) -> dict:
        """Everything needed to draw the page from scratch. The returned
        "seq" is the point to continue from with events_since()."""
        seq = self._log.last_seq  # read first: later events are replayed harmlessly
        with self._lock:
            snap = {
                "state": self._state.value,
                "error": self._error,
                "run_id": self._run_id,
                "run_seq": self._run_seq,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
            }
        snap.update(self._ui.view())
        snap["seq"] = seq
        return snap

    def events_since(self, since: int = 0, timeout: float = 0.0) -> dict:
        """Events newer than `since`; waits up to `timeout` seconds when
        there are none yet. See EventLog.read()."""
        return self._log.read(since, timeout)

    def join(self, timeout: Optional[float] = None) -> None:
        """Waits for the run thread to end (mostly useful in tests)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # ----- internals -----
    def _set_state_locked(self, state: RunState, error: Optional[str] = None) -> None:
        self._state = state
        data: Dict[str, Any] = {"state": state.value}
        if error:
            data["error"] = error
        self._log.append("state", **data)

    def _on_ui_state(self, state: RunState) -> None:
        """WebUI reports that a question started/ended. Never overrides a
        cancellation or a finished run."""
        with self._lock:
            if state is RunState.WAITING_INPUT and self._state is RunState.RUNNING:
                self._set_state_locked(state)
            elif state is RunState.RUNNING and self._state is RunState.WAITING_INPUT:
                self._set_state_locked(state)

    def _run(self, options: Dict[str, Any]) -> None:
        final = RunState.DONE
        error: Optional[str] = None
        try:
            self._runner(self._ui, options)
        except WorkflowCancelled:
            final = RunState.CANCELLED
        except WorkflowAborted as aborted:
            if aborted.exit_code == 0:
                final, error = RunState.CANCELLED, aborted.message
            else:
                final = RunState.ERROR
                error = aborted.message or f"Workflow stopped (exit code {aborted.exit_code})."
        except SystemExit as exit_request:
            final, error = RunState.ERROR, f"Run exited unexpectedly (code {exit_request.code})."
        except Exception as exc:
            logging.exception("Unexpected error during a run")
            final, error = RunState.ERROR, f"{type(exc).__name__}: {exc}"
        finally:
            self._ui.review_finished()   # never leave a review proxied to a dead server
            self._ui.clear_transient()
            with self._lock:
                self._error = error
                self._finished_at = time.time()
                self._set_state_locked(final, error)
