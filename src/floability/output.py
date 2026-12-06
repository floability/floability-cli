"""Console output for a Floability command."""

from __future__ import annotations

import re
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

OutputLevel = Literal["debug", "info", "warning", "error"]


@dataclass
class ConsoleOutput:
    verbose: bool = False
    log_dir: Path | None = None

    def emit(
        self, message: str, *, level: OutputLevel = "info", end: str = "\n"
    ) -> None:
        """Show progress and diagnostics; require verbose mode for debug output."""
        if level == "debug" and not self.verbose:
            return

        print(message, end=end, flush=True)


# Helpers called outside run/execute retain their existing detailed output.
_output: ContextVar[ConsoleOutput] = ContextVar(
    "floability_output", default=ConsoleOutput(verbose=True)
)


def current_output() -> ConsoleOutput:
    return _output.get()


def set_output(output: ConsoleOutput) -> Token[ConsoleOutput]:
    return _output.set(output)


def reset_output(token: Token[ConsoleOutput]) -> None:
    _output.reset(token)


def emit_failure_log(
    path: Path, *, start: int = 0, redact_tokens: bool = False
) -> None:
    """Show the original diagnostics from a failed subprocess."""
    output = current_output()
    output.emit(f"[floability] Failure log: {path}", level="error")

    try:
        with path.open(encoding="utf-8", errors="replace") as log:
            log.seek(start)
            for line in log:
                if redact_tokens:
                    line = re.sub(r"([?&]token=)[^&\s]+", r"\1[redacted]", line)
                output.emit(line, end="", level="error")
    except OSError as error:
        output.emit(f"[floability] Could not read the log: {error}", level="warning")
