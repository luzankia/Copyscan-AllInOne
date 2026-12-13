"""
Copyscan-AllInOne - UI abstraction for the workflow.

Workflow steps never print or prompt directly: they talk to a WorkflowUI.
ConsoleUI reproduces the historical rich-based console behaviour. Another
front-end (e.g. a web dashboard) only has to implement the same interface
to drive the very same steps.

Messages are plain text with a semantic level (not rich markup), so a
folder named "[Group] Ch.1" is displayed as-is by every front-end.
"""

from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import ContextManager, Iterator, Optional, Sequence, Tuple

from rich.markup import escape
from rich.progress import (
    BarColumn, Progress, ProgressColumn, TaskID, TaskProgressColumn,
    TextColumn, TimeRemainingColumn,
)
from rich.prompt import Prompt
from rich.text import Text

from utils import console

# (label shown to the user, action value returned to the calling step)
Option = Tuple[str, str]


class WorkflowAborted(Exception):
    """Raised to stop the workflow from anywhere (user quit, missing
    prerequisite...). The entry point turns it into a clean process exit.

    `message` (optional) is displayed as an error before exiting;
    `exit_code` becomes the process exit status.
    """

    def __init__(self, message: Optional[str] = None, exit_code: int = 0):
        super().__init__(message or "")
        self.message = message
        self.exit_code = exit_code


class WorkflowCancelled(WorkflowAborted):
    """Raised by a front-end (via WorkflowUI.check_cancelled or a progress
    update) when the user asked to stop the run. It is a clean stop, not an
    error: exit code 0, nothing to report."""

    def __init__(self, message: Optional[str] = "Workflow cancelled."):
        super().__init__(message, exit_code=0)


class ProgressHandle:
    """What a step receives from WorkflowUI.progress(). Must be safe to
    advance from several threads (Step 1 does)."""

    def advance(self, amount: int = 1) -> None:
        """Moves the progress forward by `amount` units."""


class WorkflowUI(ABC):
    """Everything a workflow step is allowed to ask of the user interface."""

    # Message levels understood by message(): title, step, info, success,
    # warning, error, detail, dim.

    @abstractmethod
    def message(self, text: str, level: str = "info") -> None:
        """Displays one message. `text` is plain text, never markup."""

    @abstractmethod
    def progress(self, description: str, total: int) -> ContextManager[ProgressHandle]:
        """Context manager showing a progress indicator for the duration
        of the `with` block, yielding a ProgressHandle."""

    @abstractmethod
    def ask_action(self, title: str, options: Sequence[Option]) -> str:
        """Asks the user to pick one of `options` (an ordered list of
        (label, action) pairs) and returns the chosen action. Blocks until
        the user answers."""

    @abstractmethod
    def acknowledge(self, text: str) -> None:
        """Shows `text` and blocks until the user acknowledges it."""

    # True for a front-end that serves the Step 2 review pages itself (the
    # dashboard, through its own port and PIN). Step 2 then keeps its
    # internal server on loopback and opens no browser on the machine that
    # runs the workflow. The console front-end leaves it False.
    embedded_review = False

    # Optional hooks: no-ops by default (the console front-end needs neither).
    def review_started(self, port: int, review_app) -> None:
        """Step 2 is ready: its internal server listens on 127.0.0.1:`port`
        (`review_app` is its Flask app). Only called when embedded_review is True."""

    def review_finished(self) -> None:
        """Step 2 is over (validated, cancelled or failed): the internal
        server is about to stop."""

    def step_status(self, step_key: str, status: str) -> None:
        """Announces a step's lifecycle: "running", "done", "skipped",
        "error" or "cancelled". `step_key` is the STEPS_MAP key (step_5_1...)."""

    def check_cancelled(self) -> None:
        """Raises WorkflowCancelled when the user asked to stop the run.
        Called between steps, and by progress handles on every advance()."""

    def report_issues(self, title: str, groups: Sequence[Tuple[str, Sequence[str]]]) -> None:
        """Publishes what a step found wrong (corrupted files, failed
        archives...) as a list that stays readable while the user decides
        what to do: `groups` is an ordered list of (heading, lines) pairs,
        the heading being "" for a flat list. An empty `groups` means the
        step has nothing left to report, which clears an earlier report with
        the same `title`. The console already printed these problems as
        error lines, so it ignores this hook."""

    # Shortcuts, one per message level.
    def title(self, text: str) -> None:
        self.message(text, "title")

    def step(self, text: str) -> None:
        self.message(text, "step")

    def info(self, text: str) -> None:
        self.message(text, "info")

    def success(self, text: str) -> None:
        self.message(text, "success")

    def warning(self, text: str) -> None:
        self.message(text, "warning")

    def error(self, text: str) -> None:
        self.message(text, "error")

    def detail(self, text: str) -> None:
        self.message(text, "detail")

    def dim(self, text: str) -> None:
        self.message(text, "dim")


class _RichProgressHandle(ProgressHandle):
    def __init__(self, progress: Progress, task: TaskID):
        self._progress = progress
        self._task = task

    def advance(self, amount: int = 1) -> None:
        self._progress.advance(self._task, amount)


class _CountColumn(ProgressColumn):
    """Renders "(54/202)" like the dashboard's progress label. The current
    value is right-aligned to the width of the total, so the bar next to it
    doesn't shift as the digits change."""

    def render(self, task) -> Text:
        total = int(task.total or 0)
        width = len(str(total))
        return Text(f"({int(task.completed):>{width}}/{total})", style="progress.percentage")


class ConsoleUI(WorkflowUI):
    """Terminal front-end: same look and behaviour as the original
    console.print / rich.Progress / Prompt.ask calls, plus a "(n/total)"
    counter after the description."""

    STYLES = {
        "title": "bold magenta",
        "step": "cyan",
        "info": "blue",
        "success": "bold green",
        "warning": "yellow",
        "error": "bold red",
        "detail": "red",
        "dim": "dim",
    }

    def message(self, text: str, level: str = "info") -> None:
        console.print(text, style=self.STYLES.get(level, ""), markup=False)

    @contextmanager
    def progress(self, description: str, total: int) -> Iterator[ProgressHandle]:
        # Rich's default columns, with the counter inserted after the description.
        columns = (
            TextColumn("[progress.description]{task.description}"),
            _CountColumn(),
            BarColumn(),
            TaskProgressColumn(),
            TimeRemainingColumn(),
        )
        with Progress(*columns, console=console) as progress:
            task = progress.add_task(f"[cyan]{escape(description)}", total=total)
            yield _RichProgressHandle(progress, task)

    def ask_action(self, title: str, options: Sequence[Option]) -> str:
        console.print(f"[bold yellow]Action required for {escape(title)}:[/bold yellow]")
        for number, (label, _) in enumerate(options, start=1):
            console.print(f"  [{number}] {escape(label)}")

        choices = [str(number) for number in range(1, len(options) + 1)]
        choice = Prompt.ask("Your choice", choices=choices)
        return options[int(choice) - 1][1]

    def acknowledge(self, text: str) -> None:
        self.message(text, "dim")
        input()
