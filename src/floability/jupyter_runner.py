# jupyter_runner.py

import subprocess
import threading
import os
import time
import re
from pathlib import Path

from .environment_toolchain import build_prefix_run_command
from .output import ConsoleOutput, current_output, emit_failure_log
from .utils import get_system_information


def print_instructions_for_accessing_jupyter(
    port, token, stdout_file, output: ConsoleOutput | None = None
):
    output = output or current_output()
    system_info = get_system_information()
    ip_address = system_info.get("access_address", "remote.yourdomain.edu")
    username = system_info.get("username", "user")
    
    instructions = f"""[jupyter] JupyterLab is running on port {port} on {ip_address}.
    
    You can access it using one of the following URLs:
    local:  http://localhost:{port}/lab/?token={token}
    remote: http://{ip_address}:{port}/lab/?token={token}
    
    If you are on a remote machine and it doesn't allow direct access to the port, you can create an SSH tunnel:
    
    1. Open a terminal and run the following command:
       ssh -L localhost:{port}:localhost:{port} {username}@{ip_address}
       
    2. Open a web browser and enter the following URL:
       http://localhost:{port}/lab/?token={token}
    """

    if stdout_file:
        instructions += (
            f"\n[jupyter] You can access full jupyterlab log at {stdout_file}\n"
        )

    output.emit(f"\n{instructions}")


def monitor_stdout(stdout_file, output: ConsoleOutput):
    with open(stdout_file, "r") as f:
        while True:
            line = f.readline()
            if "http://" in line or "https://" in line:
                url = line.strip()
                port_match = re.search(r":(\d+)/", url)
                port = port_match.group(1) if port_match else "N/A"
                token_match = re.search(r"token=([a-zA-Z0-9]+)", url)
                token = token_match.group(1) if token_match else "N/A"

                # todo: verify this approach of getting port and token

                print_instructions_for_accessing_jupyter(port, token, stdout_file, output)

                break
            else:
                time.sleep(1)


def start_jupyterlab(
    notebook_path: str = None,
    port: int = 8888,
    jupyter_ip: str = "0.0.0.0",
    run_dir: str = "/tmp",
    conda_env_dir: str = None,
    working_dir: str = None,
    extra_env: dict = None,
):

    jupyterlab_args = [
        "--no-browser",
        "--port",
        str(port),
        "--ip",
        jupyter_ip,
        "--allow-root",
    ]
    if notebook_path:
        jupyterlab_args.append(notebook_path)

    output = current_output()
    output.emit(
        f"[jupyter] Preferred port: {port}; notebook: {notebook_path or '(none)'}",
        level="debug",
    )

    if working_dir:
        output.emit(f"[jupyter] Working directory: {working_dir}", level="debug")

    if conda_env_dir:
        jupyterlab_path = os.path.join(conda_env_dir, "bin", "jupyter-lab")
        cmd = build_prefix_run_command(
            conda_env_dir,
            [jupyterlab_path, *jupyterlab_args],
        )
    else:
        cmd = ["jupyter", "lab", *jupyterlab_args]

    try:
        stdout_file = os.path.join(run_dir, "jupyterlab.stdout")
        output.emit(
            f"[jupyter] JupyterLab stdout: {os.path.abspath(stdout_file)}",
            level="debug",
        )

        # A new process group lets cleanup.py stop conda run and its children.
        with open(stdout_file, "w") as stdout:
            proc = subprocess.Popen(
                cmd,
                env=extra_env,
                stdout=stdout,
                stderr=stdout,
                text=True,
                cwd=working_dir,
                start_new_session=True,
            )

            if output.verbose:
                try:
                    pgid = os.getpgid(proc.pid)
                except ProcessLookupError:
                    pgid = "unavailable"
                output.emit(
                    f"[jupyter] JupyterLab process started with PID {proc.pid} "
                    f"and PGID {pgid}",
                    level="debug",
                )

            monitor_thread = threading.Thread(
                target=monitor_stdout,
                args=(stdout_file, output),
                daemon=True,
            )
            monitor_thread.start()

            return proc
    except FileNotFoundError:
        raise RuntimeError(
            "JupyterLab could not be started because 'jupyter' was not found. "
            "Check software/environment.yml and the prepared environment."
        ) from None
    except Exception as e:
        raise RuntimeError(f"Failed to start JupyterLab: {e}") from e


def execute_notebook(
    notebook_path: str = None,
    run_dir: str = "/tmp",
    conda_env_dir: str = None,
    working_dir: str = None,
    extra_env: dict = None,
    cleanup_manager=None,
):

    nbconvert_args = [
        "--to",
        "notebook",
        "--execute",
        "--inplace",
        notebook_path,
    ]

    if conda_env_dir:
        nbconvert_path = os.path.join(conda_env_dir, "bin", "jupyter-nbconvert")
        cmd = build_prefix_run_command(
            conda_env_dir,
            [nbconvert_path, *nbconvert_args],
        )
    else:
        cmd = ["jupyter", "nbconvert", *nbconvert_args]

    try:
        stdout_file = os.path.join(run_dir, "notebook-execution.log")

        output = current_output()
        output.emit(f"[jupyter] Notebook execution log: {os.path.abspath(stdout_file)}")

        if working_dir:
            output.emit(f"[jupyter] Working directory: {working_dir}", level="debug")

        with open(stdout_file, "w") as stdout:
            proc = subprocess.Popen(
                cmd,
                env=extra_env,
                stdout=stdout,
                stderr=stdout,
                text=True,
                cwd=working_dir,
                start_new_session=True,
            )
            if cleanup_manager is not None:
                cleanup_manager.register_subprocess(proc)

            proc.wait()  # Wait for the process to complete

        if proc.returncode == 0:
            message = "[jupyter] Notebook executed successfully"
            output.emit(f"{message}: {notebook_path}" if output.verbose else f"{message}.")
            return True

        emit_failure_log(Path(stdout_file), redact_tokens=True)
        return False
    except FileNotFoundError:
        raise RuntimeError(
            "Notebook execution could not start because 'jupyter' was not "
            "found. Check software/environment.yml and the prepared environment."
        ) from None
    except Exception as e:
        raise RuntimeError(f"Failed to execute notebook: {e}") from e
