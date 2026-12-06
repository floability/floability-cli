"""Workers manager module.

Manages worker lifecycle for Floability instances.
Supports ``vine_factory`` as the default worker backend;
additional backends can be added via the ``worker_type`` parameter.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

import yaml

from .cleanup import CleanupManager
from .output import ConsoleOutput, current_output, emit_failure_log
from .instance_lock_manager import (
    IDENTITY_GONE,
    IDENTITY_OWNED,
    acquire_workers_lock,
    capture_process_identity,
    is_process_alive,
    is_process_group_alive,
    process_group_identity_status,
    promote_workers_lock,
    read_workers_lock,
    release_workers_lock,
)
from .utils import (
    normalize_manager_ports,
    normalize_worker_transfer_ports,
)
from .environment_toolchain import (
    build_prefix_run_command,
    conda_run_environment,
    format_prefix_run_command,
)

FACTORY_STARTUP_GRACE_SECONDS = 2


class WorkerStartupCleanupError(RuntimeError):
    """Raised when failed factory startup cannot be safely cleaned up."""


# -----------------------------------------------------------------------------
# Public API
# -----------------------------------------------------------------------------


def start_workers_for_instance(
    instance_path: Path,
    cli_args=None,
    env_dir: Optional[str] = None,
    instance_env: Optional[Dict] = None,
    worker_provider: str = "vine_factory",
    detached: bool = False,
) -> Optional[object]:
    """Start workers for an existing instance.

    Args:
        instance_path: Path to the instance directory.
        cli_args:      argparse.Namespace or dict with optional CLI overrides:
                       batch_type, workers, cores_per_worker, batch_options,
                       compute_spec, debug_workers.  Metadata fills any missing fields.
        env_dir:       Path to extracted manager conda env.  When provided,
                       vine_factory runs inside this env via ``conda run``.
        instance_env:  Prepared subprocess environment for the factory.
        worker_provider:   Worker backend.  Currently only ``"vine_factory"``.
        detached:      Write factory stderr to a durable log instead of a
                       daemon console-streaming thread.

    Returns:
        Popen handle if started successfully, None otherwise.

    Raises:
        ValueError: If metadata is missing or worker_provider is unknown.
    """
    metadata = _read_instance_metadata(instance_path)
    if not metadata:
        raise ValueError("Could not read instance metadata.")
    manager_name = metadata.get("manager_name")
    if not manager_name:
        raise ValueError("No manager_name found in instance metadata.")

    worker_pack = metadata.get("worker_environment_pack")
    output = current_output()
    if not worker_pack:
        output.emit(
            "[workers] Warning: no worker environment pack in metadata — "
            "workers will use system Python.",
            level="warning",
        )

    logs_dir = str(instance_path / "logs")

    # Normalize worker settings from all sources (defaults, metadata, compute spec, CLI)
    cfg = _normalize_compute_specs(cli_args, metadata, worker_pack)

    output.emit(
        f"[workers] Starting {worker_provider} ({cfg['batch_type']}, "
        f"up to {cfg['max_workers']} workers, {cfg['cores']} cores/worker)…"
    )
    output.emit(f"[workers] Instance: {instance_path}; manager: {manager_name}", level="debug")
    if worker_pack:
        output.emit(f"[workers]   Worker env : {worker_pack}", level="debug")

    if not acquire_workers_lock(instance_path):
        raise RuntimeError("Workers are already starting or running for this instance.")

    proc = None
    factory_pgid = None
    factory_identity = None
    lock_promoted = False
    try:
        factory_scratch_dir = _reset_factory_scratch_directory(instance_path)
        if worker_provider == "vine_factory":
            proc = _start_vine_factory(
                manager_name=manager_name,
                cfg=cfg,
                run_dir=logs_dir,
                scratch_dir=str(factory_scratch_dir),
                manager_env_dir=env_dir,
                instance_env=instance_env,
                detached=detached,
            )
            # _start_vine_factory launches in a new session, so its PID is the
            # process-group ID. Record it before the startup-grace wait so an
            # immediately exiting wrapper cannot orphan children unnoticed.
            factory_pgid = proc.pid
        else:
            raise ValueError(
                f"Unknown worker_provider: {worker_provider!r}. "
                "Currently only 'vine_factory' is supported."
            )

        try:
            returncode = proc.wait(timeout=FACTORY_STARTUP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            returncode = None
        if returncode is not None:
            log_names = ["vine_factory.stdout"]
            if detached:
                log_names.append("vine_factory.stderr")
            for name in log_names:
                log_path = Path(logs_dir) / name
                if log_path.is_file() and log_path.stat().st_size:
                    emit_failure_log(log_path, redact_tokens=True)

            raise RuntimeError(
                f"vine_factory exited immediately with status {returncode}."
            )

        factory_identity = capture_process_identity(proc.pid)
        if factory_identity is None:
            raise RuntimeError("Could not capture vine_factory process identity.")
        if not promote_workers_lock(
            instance_path,
            factory_pid=proc.pid,
            factory_pgid=factory_pgid,
            manager_name=manager_name,
            factory_identity=factory_identity,
        ):
            raise RuntimeError("Could not record vine_factory lock ownership.")
        lock_promoted = True

        started_at = time.time()
        if not _write_worker_metadata(
            instance_path,
            {
                "factory_pid": proc.pid,
                "factory_pgid": factory_pgid,
                "factory_owner": factory_identity,
                "manager_name": manager_name,
                "batch_type": cfg["batch_type"],
                "workers": cfg["max_workers"],
                "cores_per_worker": cfg["cores"],
                "status": "running",
                "started_at": started_at,
            },
        ):
            raise RuntimeError("Could not record vine_factory metadata.")
    except BaseException as startup_error:
        cleanup_succeeded = True
        if proc is not None:
            cleanup_succeeded = _terminate_failed_factory(proc, factory_pgid)
        if lock_promoted and cleanup_succeeded:
            cleanup_succeeded = release_workers_lock(
                instance_path,
                expected_factory_pid=proc.pid,
                expected_factory_pgid=factory_pgid,
                expected_factory_owner=factory_identity,
            )
        elif cleanup_succeeded:
            cleanup_succeeded = release_workers_lock(
                instance_path,
                expected_launcher_pid=os.getpid(),
            )
        if not cleanup_succeeded:
            raise WorkerStartupCleanupError(
                "vine_factory startup failed and cleanup could not be verified. "
                f"Worker ownership was retained for instance {instance_path}."
            ) from startup_error
        raise

    output.emit("[workers] Worker factory started.")
    output.emit(f"[workers] Factory PID: {proc.pid}", level="debug")
    proc.floability_identity = factory_identity

    return proc


def resolve_instance_worker_runtime(instance_path: Path) -> Tuple[str, Dict]:
    """Restore and validate the runtime needed by standalone worker startup."""
    metadata = _read_instance_metadata(instance_path)
    if not metadata:
        raise RuntimeError("Could not read instance metadata.")

    env_dir_value = metadata.get("env_dir")
    if not env_dir_value:
        raise RuntimeError(
            "No prepared manager environment is recorded. Start the instance "
            "with 'floability run' or 'floability execute' to prepare its runtime."
        )

    env_dir = Path(env_dir_value)
    if not env_dir.is_dir():
        raise RuntimeError(f"Recorded manager environment does not exist: {env_dir}")

    vine_factory_path = env_dir / "bin" / "vine_factory"
    if not vine_factory_path.is_file() or not os.access(vine_factory_path, os.X_OK):
        raise RuntimeError(
            "Prepared manager environment does not contain an executable "
            f"vine_factory: {vine_factory_path}"
        )

    worker_pack = metadata.get("worker_environment_pack")
    if worker_pack and not Path(worker_pack).is_file():
        raise RuntimeError(
            f"Recorded worker environment pack does not exist: {worker_pack}"
        )

    manager_name = metadata.get("manager_name")
    if not manager_name:
        raise RuntimeError("No manager_name found in instance metadata.")

    saved_args = metadata.get("cli_args") or {}
    manager_ports = metadata.get("manager_ports") or saved_args.get("manager_ports")
    instance_env = conda_run_environment()

    instance_env["PATH"] = (
        str(env_dir / "bin") + os.pathsep + instance_env.get("PATH", "")
    )
    instance_env["VINE_MANAGER_NAME"] = str(manager_name)
    instance_env["VINE_MANAGER_PORTS"] = normalize_manager_ports(
        manager_ports or "9123:9150"
    )
    instance_env["FLOABILITY_WORKERS_ENABLED"] = "1"

    saved_env_vars = saved_args.get("env_vars")
    if saved_env_vars and saved_env_vars != "None":
        for pair in str(saved_env_vars).split(","):
            if "=" in pair:
                key, value = pair.split("=", 1)
                instance_env[key.strip()] = value.strip()

    return str(env_dir), instance_env


def reconcile_workers_after_cleanup(
    instance_path: Path,
    *,
    cleanup_succeeded: bool,
    expected_factory_pid: int,
    expected_factory_owner: dict | None = None,
    reason: str = "run_cleanup",
) -> bool:
    """Reconcile worker metadata and lock after a run cleanup attempt.

    State is changed only when ``workers.json`` still belongs to the factory
    registered by this run. A successful process cleanup records a terminal
    state before releasing the matching lock. An incomplete process cleanup
    records the failure but deliberately retains ownership for a later retry.
    """
    worker_data = _read_worker_metadata(instance_path)
    if not worker_data:
        current_output().emit(
            "[workers] Warning: cannot reconcile cleanup without "
            "workers.json."
        )
        return False

    recorded_factory_pid = worker_data.get("factory_pid")
    if recorded_factory_pid != expected_factory_pid:
        current_output().emit(
            "[workers] Skipping cleanup reconciliation because worker state "
            "belongs to a different factory."
        )
        return True

    if (
        expected_factory_owner is not None
        and worker_data.get("factory_owner") != expected_factory_owner
    ):
        current_output().emit(
            "[workers] Skipping cleanup reconciliation because worker "
            "process identity changed."
        )
        return False

    reconciled_data = dict(worker_data)
    if cleanup_succeeded:
        reconciled_data.update(
            {
                "status": "stopped",
                "stopped_at": time.time(),
                "stop_reason": reason,
            }
        )
        reconciled_data.pop("cleanup_attempted_at", None)
        reconciled_data.pop("cleanup_error", None)
    else:
        reconciled_data.update(
            {
                "status": "cleanup_incomplete",
                "cleanup_attempted_at": time.time(),
                "cleanup_error": "Factory process group remained alive after cleanup.",
            }
        )

    if not _write_worker_metadata(instance_path, reconciled_data):
        return False

    if not cleanup_succeeded:
        return True

    factory_pgid = worker_data.get("factory_pgid")
    if not factory_pgid:
        current_output().emit(
            "[workers] Warning: cannot release workers.lock without the "
            "recorded factory process group."
        )
        return False

    if not release_workers_lock(
        instance_path,
        expected_factory_pid=expected_factory_pid,
        expected_factory_pgid=factory_pgid,
        expected_factory_owner=expected_factory_owner,
    ):
        current_output().emit("[workers] Warning: could not release the matching workers.lock.")
        return False

    return True


def stop_workers_for_instance(instance_path: Path) -> bool:
    """Stop the owned factory process group and reconcile terminal state."""
    data = _read_worker_metadata(instance_path)
    if not data:
        current_output().emit("[workers] No worker metadata found. Workers may not be running.")
        return False

    lock_data = read_workers_lock(instance_path)
    if data.get("status") == "stopped" and not lock_data:
        current_output().emit(f"[workers] Workers are already stopped for instance {instance_path}.")
        return True

    factory_pid = data.get("factory_pid")
    factory_pgid = data.get("factory_pgid")
    factory_owner = data.get("factory_owner")
    if not factory_pid or not factory_pgid:
        current_output().emit("[workers] Worker metadata has no verifiable factory PID/PGID.")
        return False

    if not lock_data:
        current_output().emit(
            "[workers] Cannot safely stop workers because workers.lock is "
            "missing or unreadable."
        )
        return False

    if (
        lock_data.get("state") != "running"
        or lock_data.get("factory_pid") != factory_pid
        or lock_data.get("factory_pgid") != factory_pgid
        or lock_data.get("factory_owner") != factory_owner
    ):
        current_output().emit(
            "[workers] Worker lock and metadata ownership do not match; "
            "refusing to signal."
        )
        return False
    if not factory_owner:
        if is_process_group_alive(factory_pgid):
            current_output().emit(
                "[workers] Worker ownership predates process-identity "
                "tracking; refusing to signal a live legacy process group."
            )
            return False
    else:
        ownership_state = process_group_identity_status(factory_owner)
        if ownership_state not in {IDENTITY_OWNED, IDENTITY_GONE}:
            current_output().emit(
                "[workers] Worker process-group ownership is "
                f"{ownership_state}; refusing to signal."
            )
            return False

    stopping_data = dict(data)
    stopping_data.update(
        {
            "status": "stopping",
            "stop_requested_at": time.time(),
        }
    )
    if not _write_worker_metadata(instance_path, stopping_data):
        return False

    current_output().emit(
        f"[workers] Stopping workers for instance {instance_path} "
        f"(PID={factory_pid}, PGID={factory_pgid})"
    )
    cleanup_manager = CleanupManager()
    if factory_owner:
        cleanup_manager.register_verified_process_group(
            factory_pgid,
            lambda: process_group_identity_status(factory_owner),
        )
    else:
        cleanup_manager.register_process_group(factory_pgid)
    cleanup_manager.register_cleanup_callback(
        lambda cleanup_succeeded: reconcile_workers_after_cleanup(
            instance_path,
            cleanup_succeeded=cleanup_succeeded,
            expected_factory_pid=factory_pid,
            expected_factory_owner=factory_owner,
            reason="workers_stop",
        )
    )
    return cleanup_manager.cleanup()


def get_worker_status(instance_path: Path) -> Dict:
    """Derive and safely reconcile worker status from metadata and ownership."""
    workers_file = _workers_metadata_file(instance_path)
    lock_file = instance_path / "metadata" / "workers.lock"
    worker_data = _read_worker_metadata(instance_path)
    lock_data = read_workers_lock(instance_path)
    status = {
        "metadata": _read_instance_metadata(instance_path),
        "worker_data": worker_data,
        "lock_data": lock_data,
        "lifecycle_state": "not_started",
        "process_running": False,
        "liveness_source": "none",
        "consistent": True,
        "diagnostics": [],
    }

    def inconsistent(message: str) -> Dict:
        status["lifecycle_state"] = "unknown/inconsistent"
        status["consistent"] = False
        status["diagnostics"].append(message)
        return status

    if worker_data is not None and not isinstance(worker_data, dict):
        return inconsistent("workers.json must contain a JSON object.")
    if lock_data is not None and not isinstance(lock_data, dict):
        return inconsistent("workers.lock must contain a JSON object.")
    if workers_file.exists() and worker_data is None:
        return inconsistent("workers.json exists but is unreadable or malformed.")
    if lock_file.exists() and lock_data is None:
        return inconsistent("workers.lock exists but is unreadable or malformed.")

    if lock_data is None:
        if worker_data is None:
            return status
        recorded_state = worker_data.get("status", "unknown")
        if recorded_state in {"stopped", "failed", "stale"}:
            status["lifecycle_state"] = recorded_state
            return status
        return inconsistent(
            f"workers.json records '{recorded_state}' but workers.lock is absent."
        )

    lock_state = lock_data.get("state")
    if lock_state == "starting":
        launcher_pid = lock_data.get("launcher_pid")
        if not isinstance(launcher_pid, int) or launcher_pid <= 0:
            return inconsistent("Starting worker lock has no valid launcher PID.")
        status["liveness_source"] = "launcher_pid"
        status["process_running"] = is_process_alive(launcher_pid)
        if status["process_running"]:
            status["lifecycle_state"] = "starting"
            return status
        if not release_workers_lock(
            instance_path,
            expected_launcher_pid=launcher_pid,
        ):
            return inconsistent(
                "Dead startup reservation could not be released safely."
            )
        status["lock_data"] = None
        status["lifecycle_state"] = "stale"
        status["diagnostics"].append("Removed a dead worker startup reservation.")
        return status

    if lock_state == "running":
        factory_pid = lock_data.get("factory_pid")
        factory_pgid = lock_data.get("factory_pgid")
        if not all(
            isinstance(identifier, int) and identifier > 0
            for identifier in (factory_pid, factory_pgid)
        ):
            return inconsistent("Running worker lock has no valid factory PID/PGID.")
        if worker_data is None:
            return inconsistent("Running workers.lock has no matching workers.json.")
        if (
            worker_data.get("factory_pid") != factory_pid
            or worker_data.get("factory_pgid") != factory_pgid
        ):
            return inconsistent("workers.lock and workers.json ownership do not match.")

        lock_owner = lock_data.get("factory_owner")
        worker_owner = worker_data.get("factory_owner")
        if lock_owner != worker_owner:
            return inconsistent(
                "workers.lock and workers.json process identities do not match."
            )

        recorded_state = worker_data.get("status", "unknown")
        status["liveness_source"] = "process_group"
        if lock_owner:
            ownership_state = process_group_identity_status(lock_owner)
            if ownership_state not in {IDENTITY_OWNED, IDENTITY_GONE}:
                return inconsistent(
                    "Factory process-group ownership is "
                    f"{ownership_state}; refusing reconciliation."
                )
            status["process_running"] = ownership_state == IDENTITY_OWNED
        else:
            status["process_running"] = is_process_group_alive(factory_pgid)
            if status["process_running"]:
                return inconsistent(
                    "Live worker ownership predates process-identity tracking; "
                    "refusing automatic reconciliation."
                )
        if status["process_running"]:
            if recorded_state in {"running", "stopping", "cleanup_incomplete"}:
                status["lifecycle_state"] = recorded_state
                return status
            return inconsistent(
                f"Factory group is live but workers.json records '{recorded_state}'."
            )

        if recorded_state in {"stopped", "failed", "stale"}:
            if not release_workers_lock(
                instance_path,
                expected_factory_pid=factory_pid,
                expected_factory_pgid=factory_pgid,
                expected_factory_owner=lock_owner,
            ):
                return inconsistent(
                    "Dead terminal worker lock could not be released safely."
                )
            status["lock_data"] = None
            status["lifecycle_state"] = recorded_state
            return status

        stale_data = dict(worker_data)
        stale_data.update(
            {
                "status": "stale",
                "stale_detected_at": time.time(),
                "stale_reason": "Recorded factory process group is not running.",
            }
        )
        if not _write_worker_metadata(instance_path, stale_data):
            return inconsistent("Dead worker group could not be recorded as stale.")
        status["worker_data"] = stale_data
        status["lifecycle_state"] = "stale"
        if not release_workers_lock(
            instance_path,
            expected_factory_pid=factory_pid,
            expected_factory_pgid=factory_pgid,
            expected_factory_owner=lock_owner,
        ):
            return inconsistent("Stale worker lock could not be released safely.")
        status["lock_data"] = None
        status["diagnostics"].append(
            "Recorded the dead factory group as stale and removed its matching lock."
        )
        return status

    # Backward compatibility with the original generic worker lock format.
    if lock_state is None and "pid" in lock_data:
        legacy_pid = lock_data.get("pid")
        if not isinstance(legacy_pid, int) or legacy_pid <= 0:
            return inconsistent("Legacy worker lock has no valid PID.")
        if worker_data and worker_data.get("factory_pid") not in (None, legacy_pid):
            return inconsistent(
                "Legacy lock PID and workers.json ownership do not match."
            )
        status["liveness_source"] = "legacy_pid"
        status["process_running"] = is_process_alive(legacy_pid)
        recorded_state = (
            worker_data.get("status", "running") if worker_data else "running"
        )
        if status["process_running"]:
            if recorded_state in {
                "running",
                "starting",
                "stopping",
                "cleanup_incomplete",
            }:
                status["lifecycle_state"] = recorded_state
                return status
            return inconsistent(
                "Legacy worker PID is live but workers.json records "
                f"'{recorded_state}'."
            )

        if worker_data and recorded_state not in {"stopped", "failed", "stale"}:
            stale_data = dict(worker_data)
            stale_data.update(
                {
                    "status": "stale",
                    "stale_detected_at": time.time(),
                    "stale_reason": "Recorded legacy factory process is not running.",
                }
            )
            if not _write_worker_metadata(instance_path, stale_data):
                return inconsistent(
                    "Dead legacy worker could not be recorded as stale."
                )
            status["worker_data"] = stale_data
        if not release_workers_lock(
            instance_path,
            expected_legacy_pid=legacy_pid,
        ):
            return inconsistent("Dead legacy worker lock could not be released safely.")
        status["lock_data"] = None
        status["lifecycle_state"] = (
            recorded_state
            if recorded_state in {"stopped", "failed", "stale"}
            else "stale"
        )
        status["diagnostics"].append("Removed a dead legacy worker lock.")
        return status

    return inconsistent(f"Unsupported workers.lock state: {lock_state!r}.")


def print_worker_status(instance_path: Path) -> bool:
    """Print a human-readable worker status summary to stdout."""
    sep = "=" * 70
    current_output().emit(f"[workers] Status for instance: {instance_path}")
    current_output().emit(sep)
    status = get_worker_status(instance_path)

    meta = status["metadata"]
    if meta:
        current_output().emit(f"  Manager name    : {meta.get('manager_name', 'N/A')}")
        current_output().emit(f"  Instance created: {meta.get('created_at', 'N/A')}")

    wd = status["worker_data"]
    if wd:
        current_output().emit("\n  Worker configuration:")
        current_output().emit(f"    Factory PID    : {wd.get('factory_pid', 'N/A')}")
        current_output().emit(f"    Factory PGID   : {wd.get('factory_pgid', 'N/A')}")
        current_output().emit(f"    Recorded status: {wd.get('status', 'unknown')}")
        current_output().emit(f"    Batch type     : {wd.get('batch_type', 'N/A')}")
        current_output().emit(f"    Workers        : {wd.get('workers', 'N/A')}")
        current_output().emit(f"    Cores/worker   : {wd.get('cores_per_worker', 'N/A')}")
    else:
        current_output().emit("\n  No worker metadata found.")

    current_output().emit(f"\n  Lifecycle state : {status['lifecycle_state']}")
    current_output().emit(f"  Liveness source : {status['liveness_source']}")
    current_output().emit(f"  Process/group alive: {'Yes' if status['process_running'] else 'No'}")
    current_output().emit(f"  State consistent: {'Yes' if status['consistent'] else 'No'}")
    for diagnostic in status["diagnostics"]:
        current_output().emit(f"  Note             : {diagnostic}")

    log_file = instance_path / "logs" / "vine_factory.stdout"
    if log_file.exists():
        current_output().emit("\n" + sep)
        current_output().emit("  Last 20 lines of vine_factory.stdout:")
        current_output().emit(sep)
        try:
            out = subprocess.run(
                ["tail", "-n", "20", str(log_file)],
                capture_output=True,
                text=True,
                check=True,
            )
            current_output().emit(out.stdout)
        except Exception as e:
            current_output().emit(f"  [error] Could not read log: {e}")
    else:
        current_output().emit(f"\n  Log file not found: {log_file}")
    current_output().emit(sep)
    return status["consistent"]


# -----------------------------------------------------------------------------
# Private Helpers
# -----------------------------------------------------------------------------


def _reset_factory_scratch_directory(instance_path: Path) -> Path:
    """Create an empty scratch directory for one vine_factory start.

    TaskVine copies read-only worker wrappers into its scratch directory. A
    second factory start cannot overwrite those files, so a reusable instance
    must begin with a fresh factory-owned scratch directory.
    """

    scratch_dir = instance_path / "logs" / "vine_factory_scratch"
    if scratch_dir.is_symlink() or (
        scratch_dir.exists() and not scratch_dir.is_dir()
    ):
        scratch_dir.unlink()
    elif scratch_dir.exists():
        for current_root, directory_names, file_names in os.walk(
            scratch_dir,
            topdown=False,
            followlinks=False,
        ):
            current_path = Path(current_root)
            for name in file_names:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o200)
            for name in directory_names:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o700)
        scratch_dir.chmod(scratch_dir.stat().st_mode | 0o700)
        shutil.rmtree(scratch_dir)

    scratch_dir.mkdir(parents=True, mode=0o755)
    return scratch_dir


def _normalize_compute_specs(
    cli_args,
    metadata: Dict,
    worker_pack: Optional[str] = None,
) -> Dict:
    """Resolve worker settings from all sources into one flat dict.

    Precedence (lowest → highest): defaults → saved metadata → compute spec YAML → CLI.
    """
    cfg: Dict = {
        "batch_type": "local",
        "min_workers": 1,
        "max_workers": 5,
        "cores": 1,
        "disk": None,
        "memory": None,
        "foremen_name": None,
        "workers_per_cycle": None,
        "tasks_per_worker": None,
        "timeout": None,
        "worker_extra_options": None,
        "condor_requirements": None,
        "poncho_env": worker_pack,
        "batch_options": None,
        "debug_workers": False,
    }

    saved = metadata.get("cli_args", {})
    _merge(
        cfg,
        {
            "batch_type": saved.get("batch_type"),
            "max_workers": saved.get("workers"),
            "cores": saved.get("cores_per_worker"),
            "batch_options": saved.get("batch_options"),
        },
    )

    compute_spec = _attr(cli_args, "compute_spec") or saved.get("compute_spec")
    if compute_spec:
        try:
            with open(compute_spec) as f:
                vf = (yaml.safe_load(f) or {}).get("vine_factory_config", {})
            _merge(
                cfg,
                {
                    "min_workers": vf.get("min-workers"),
                    "max_workers": vf.get("max-workers"),
                    "cores": vf.get("cores"),
                    "disk": vf.get("disk"),
                    "memory": vf.get("memory"),
                    "foremen_name": vf.get("foremen-name"),
                    "workers_per_cycle": vf.get("workers-per-cycle"),
                    "tasks_per_worker": vf.get("tasks-per-worker"),
                    "timeout": vf.get("timeout"),
                    "worker_extra_options": vf.get("worker-extra-options"),
                    "condor_requirements": vf.get("condor-requirements"),
                },
            )
        except FileNotFoundError:
            current_output().emit(f"[workers] Error: compute spec '{compute_spec}' not found.")
            sys.exit(1)
        except Exception as e:
            current_output().emit(f"[workers] Error reading compute spec: {e}")
            sys.exit(1)

    _merge(
        cfg,
        {
            "batch_type": _attr(cli_args, "batch_type"),
            "max_workers": _attr(cli_args, "workers"),
            "cores": _attr(cli_args, "cores_per_worker"),
            "batch_options": _attr(cli_args, "batch_options"),
            "debug_workers": _attr(cli_args, "debug_workers"),
            "transfer_port": (
                normalize_worker_transfer_ports(
                    _attr(cli_args, "worker_transfer_ports")
                )
                if _attr(cli_args, "worker_transfer_ports")
                else None
            ),
        },
    )

    return cfg


def _merge(cfg: Dict, overrides: Dict) -> None:
    """Update cfg in-place with non-None values from overrides."""
    for k, v in overrides.items():
        if v is not None:
            cfg[k] = v


def _attr(obj, key):
    """Get key from a dict or attribute from a Namespace; None if absent."""
    if obj is None:
        return None
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _start_vine_factory(
    manager_name: str,
    cfg: Dict,
    run_dir: str = "/tmp/",
    scratch_dir: str = "/tmp/",
    manager_env_dir: Optional[str] = None,
    instance_env: Optional[Dict] = None,
    detached: bool = False,
) -> object:
    """Launch vine_factory with settings from cfg. Returns a Popen handle."""
    vine_factory_args = [
        f"-T{cfg['batch_type']}",
        f"--scratch-dir={scratch_dir}",
        f"--manager-name={manager_name}",
        f"--min-workers={cfg['min_workers']}",
        f"--max-workers={cfg['max_workers']}",
        f"--cores={cfg['cores']}",
    ]

    for flag, key in [
        ("--disk", "disk"),
        ("--memory", "memory"),
        ("--foremen-name", "foremen_name"),
        ("--workers-per-cycle", "workers_per_cycle"),
        ("--tasks-per-worker", "tasks_per_worker"),
        ("--timeout", "timeout"),
        ("--worker-extra-options", "worker_extra_options"),
        ("--condor-requirements", "condor_requirements"),
        ("--transfer-port", "transfer_port"),
    ]:
        if cfg.get(key):
            vine_factory_args.append(f"{flag}={cfg[key]}")

    if cfg.get("poncho_env"):
        vine_factory_args.append(f"--poncho-env={cfg['poncho_env']}")
    if cfg.get("batch_options"):
        vine_factory_args.append(f"--batch-options={cfg['batch_options']}")
    if cfg.get("debug_workers"):
        vine_factory_args.append("--debug-workers")

    output = current_output()
    if manager_env_dir:
        vine_factory_path = os.path.join(manager_env_dir, "bin", "vine_factory")
        factory_command = [vine_factory_path, *vine_factory_args]
        cmd = build_prefix_run_command(
            manager_env_dir,
            factory_command,
        )
        displayed_command = format_prefix_run_command(
            manager_env_dir,
            factory_command,
        )
        output.emit(
            f"[workers] Using manager env for vine_factory: {manager_env_dir}",
            level="debug",
        )
    else:
        cmd = ["vine_factory", *vine_factory_args]
        displayed_command = " ".join(cmd)

    stdout_file = os.path.join(run_dir, "vine_factory.stdout")
    stderr_file = os.path.join(run_dir, "vine_factory.stderr")
    output.emit(f"[workers] Launching: {displayed_command}", level="debug")
    output.emit(f"[workers] Factory logs: {stdout_file} and {stderr_file}")

    try:
        stdout_fh = open(stdout_file, "w")
    except OSError as e:
        raise RuntimeError(f"Could not open vine_factory log file: {e}") from e

    stderr_fh = None
    try:
        if detached:
            stderr_fh = open(stderr_file, "w")
        proc = subprocess.Popen(
            cmd,
            stdout=stdout_fh,
            stderr=stderr_fh if stderr_fh is not None else subprocess.PIPE,
            text=True,
            preexec_fn=os.setsid,
            env=instance_env or os.environ.copy(),
        )
    except FileNotFoundError:
        stdout_fh.close()
        if stderr_fh is not None:
            stderr_fh.close()
        raise RuntimeError("'vine_factory' not found in PATH.")
    except Exception as e:
        stdout_fh.close()
        if stderr_fh is not None:
            stderr_fh.close()
        raise RuntimeError(f"Unexpected error launching vine_factory: {e}") from e

    stdout_fh.close()
    if stderr_fh is not None:
        stderr_fh.close()

    if not detached:
        threading.Thread(
            target=_stream_stderr, args=(proc, Path(stderr_file), output), daemon=True
        ).start()
    return proc


def _stream_stderr(proc, log_path: Path, output: ConsoleOutput) -> None:
    log = None
    try:
        try:
            log = log_path.open("w", encoding="utf-8", buffering=1)
        except OSError as error:
            output.emit(f"[workers] Could not open {log_path}: {error}", level="warning")

        for line in proc.stderr:
            if log is not None:
                try:
                    log.write(line)
                except OSError as error:
                    output.emit(f"[workers] Could not write {log_path}: {error}", level="warning")
                    log.close()
                    log = None

            # The factory can report failed worker launches without exiting.
            if line.strip():
                output.emit(f"[workers] vine_factory: {line.rstrip()}")
    finally:
        if log is not None:
            log.close()


def _terminate_failed_factory(proc, factory_pgid: Optional[int]) -> bool:
    """Stop and verify a factory whose startup could not be committed."""
    try:
        cleanup = CleanupManager()
        if factory_pgid is not None:
            if factory_pgid == os.getpgrp():
                current_output().emit(
                    "[workers] Refusing failed-factory group cleanup because "
                    "it matches the Floability process group."
                )
                return False
            cleanup.register_process_group(factory_pgid)
        else:
            cleanup.register_subprocess(proc)
        return cleanup.cleanup()
    except ProcessLookupError:
        return True
    except Exception as error:
        current_output().emit(f"[workers] Warning: could not stop failed factory launch: {error}")
        return False


def _instance_metadata_file(instance_path: Path) -> Path:
    return instance_path / "metadata" / "run.json"


def _workers_metadata_file(instance_path: Path) -> Path:
    return instance_path / "metadata" / "workers.json"


def _read_instance_metadata(instance_path: Path) -> Optional[Dict]:
    mf = _instance_metadata_file(instance_path)
    if not mf.exists():
        current_output().emit(f"[workers] Error: no metadata found at {mf}")
        return None
    try:
        with open(mf) as f:
            return json.load(f)
    except Exception as e:
        current_output().emit(f"[workers] Error reading metadata: {e}")
        return None


def _write_worker_metadata(instance_path: Path, worker_data: Dict) -> bool:
    mf = _workers_metadata_file(instance_path)
    temporary_path = None
    try:
        mf.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_path = tempfile.mkstemp(
            prefix=f".{mf.name}.",
            suffix=".tmp",
            dir=mf.parent,
        )
        with os.fdopen(fd, "w") as stream:
            json.dump(worker_data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, mf)
        temporary_path = None
        return True
    except Exception as e:
        current_output().emit(f"[workers] Warning: could not write worker metadata: {e}")
        return False
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def _read_worker_metadata(instance_path: Path) -> Optional[Dict]:
    mf = _workers_metadata_file(instance_path)
    if not mf.exists():
        return None
    try:
        with open(mf) as f:
            return json.load(f)
    except Exception as e:
        current_output().emit(f"[workers] Warning: could not read worker metadata: {e}")
        return None
