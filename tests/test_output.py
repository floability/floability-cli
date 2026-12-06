import subprocess
import sys

import pytest

from floability import cli, jupyter_runner, sites
from floability.environment_manager import _run_streaming_command
from floability.ops import run as run_ops
from floability.output import ConsoleOutput, reset_output, set_output


@pytest.mark.parametrize("verbose", [False, True])
def test_output_only_filters_debug_messages(capsys, verbose):
    output = ConsoleOutput(verbose=verbose)
    output.emit("Starting workflow")
    output.emit("Working directory details", level="debug")
    output.emit("Warning: fallback used", level="warning")
    output.emit("Error: failed\nOriginal failure details", level="error")

    printed = capsys.readouterr().out
    assert "Starting workflow" in printed
    assert ("Working directory details" in printed) is verbose
    assert "Warning: fallback used" in printed
    assert "Error: failed\nOriginal failure details" in printed


@pytest.mark.parametrize("command", ["run", "execute"])
@pytest.mark.parametrize("verbose", [False, True])
def test_workflow_verbose_is_separate_from_version_flag(monkeypatch, command, verbose):
    calls = []

    def run_workflow(args, cleanup_manager, mode="run"):
        calls.append((mode, args.workflow_verbose, args.verbose))
        return 0

    arguments = ["floability", command]
    if verbose:
        arguments.append("--verbose")

    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(cli, "install_signal_handlers", lambda _: None)
    monkeypatch.setattr(sites, "apply_site_defaults", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_ops, "run_workflow", run_workflow)

    assert cli.main() == 0
    assert calls == [(command, verbose, False)]


def test_version_verbose_remains_available(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["floability", "--version", "--verbose"])
    monkeypatch.setattr(cli, "verbose_version", lambda: "Detailed version information")

    assert cli.main() == 0
    assert capsys.readouterr().out == "Detailed version information\n"


@pytest.mark.parametrize("verbose", [False, True])
def test_environment_info_stays_visible(capsys, verbose):
    run_ops._display_env_info(None, {}, ConsoleOutput(verbose=verbose))

    printed = capsys.readouterr().out
    assert "Instance Environment Info" in printed
    assert "using system Python" in printed


@pytest.mark.parametrize("verbose", [False, True])
def test_execute_shows_script_failure_and_log_in_both_modes(tmp_path, capsys, verbose):
    script = tmp_path / "main.sh"
    script.write_text("printf 'Actual shell error\\n' >&2\nexit 7\n")

    result = run_ops.execute_shell_script(
        str(script), str(tmp_path), output=ConsoleOutput(verbose=verbose)
    )

    assert result is False
    printed = capsys.readouterr().out
    assert "Actual shell error" in printed
    assert "Shell script exited with code 7" in printed
    assert "workflow.log" in printed
    assert ("Working directory:" in printed) is verbose
    assert ("Running: /bin/bash main.sh" in printed) is verbose
    assert "Actual shell error" in (tmp_path / "workflow.log").read_text()


@pytest.mark.parametrize("verbose", [False, True])
def test_environment_command_logs_success_and_shows_failure(tmp_path, capsys, verbose):
    token = set_output(ConsoleOutput(verbose=verbose, log_dir=tmp_path))
    try:
        _run_streaming_command([sys.executable, "-c", "print('successful setup detail')"])
        printed = capsys.readouterr().out
        assert ("successful setup detail" in printed) is verbose

        with pytest.raises(subprocess.CalledProcessError):
            _run_streaming_command(
                [sys.executable, "-c", "raise SystemExit('original package error')"]
            )

        printed = capsys.readouterr().out
        assert "original package error" in printed
        assert "successful setup detail" not in printed
        log = (tmp_path / "environment.log").read_text()
        assert "successful setup detail" in log
        assert "original package error" in log
    finally:
        reset_output(token)


@pytest.mark.parametrize("verbose", [False, True])
def test_notebook_failure_shows_original_error(tmp_path, monkeypatch, capsys, verbose):
    class FailedNotebook:
        returncode = 1

        def wait(self):
            return self.returncode

    def start_notebook(_command, *, stdout, **_kwargs):
        stdout.write("CellExecutionError: deliberate error in a workflow cell\n")
        return FailedNotebook()

    monkeypatch.setattr(jupyter_runner.subprocess, "Popen", start_notebook)
    token = set_output(ConsoleOutput(verbose=verbose))
    try:
        assert not jupyter_runner.execute_notebook(
            "main.ipynb", run_dir=str(tmp_path), working_dir=str(tmp_path)
        )
        printed = capsys.readouterr().out
        assert "CellExecutionError: deliberate error in a workflow cell" in printed
        assert "notebook-execution.log" in printed
        assert ("Working directory:" in printed) is verbose
    finally:
        reset_output(token)
