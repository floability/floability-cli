"""
Shared argument groups for Floability commands.

These functions add commonly-used argument groups to parsers.
"""

import argparse
from pathlib import Path

from ..utils import normalize_manager_ports, normalize_worker_transfer_ports


def _workflow_relative_path(value: str) -> str:
    """Validate a path that must remain relative to workflow/."""
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts:
        raise argparse.ArgumentTypeError(
            "must be a relative path inside the workflow directory"
        )
    return value


def add_execution_args(parser: argparse.ArgumentParser) -> None:
    """
    Add execution-related arguments (used by run/execute commands).

    Args:
        parser: ArgumentParser to add arguments to
    """
    parser.add_argument(
        "--verbose",
        dest="workflow_verbose",
        action="store_true",
        help="Show additional workflow setup and execution details.",
    )
    parser.add_argument(
        "--backpack",
        required=False,
        help="Backpack directory, HTTPS GitHub repository URL, or hub:NAME.",
    )
    parser.add_argument(
        "--clone-to",
        metavar="PATH",
        help=(
            "Exact checkout path for a GitHub backpack. Defaults to "
            "<base-dir>/backpacks/<owner>/<repo>."
        ),
    )
    parser.add_argument(
        "--force-checkout",
        action="store_true",
        help=(
            "Back up and replace a matching GitHub checkout with a fresh clone "
            "without prompting."
        ),
    )
    parser.add_argument(
        "--instance",
        required=False,
        help="Path to an existing Floability instance directory (reuses its environment; mutually exclusive with --backpack).",
    )
    parser.add_argument(
        "--environment",
        help="Path to environment.yml. Required for new instances unless auto-resolved from backpack's software/environment.yml.",
    )
    parser.add_argument(
        "--worker-environment",
        help="Path to worker-environment.yml (optional).",
    )
    parser.add_argument(
        "--environment-creator",
        choices=["auto", "conda", "pixi"],
        default="auto",
        help=(
            "Tool used to create the Python environment: auto selects Conda "
            "(default: auto). Conda is still required to launch the environment."
        ),
    )

    parser.add_argument(
        "--jupyter-port",
        type=int,
        default=8888,
        help="Port on which JupyterLab will listen (default=8888).",
    )

    parser.add_argument(
        "--manager-ports",
        required=False,
        default="9123:9150",
        type=normalize_manager_ports,
        help=(
            "Port range for the TaskVine manager (START:END; legacy "
            "START,END is accepted; default=9123:9150)."
        ),
    )

    parser.add_argument(
        "--base-dir",
        default=None,
        help="Base directory for floability run directory files (default: create ~/floability-base-dir if omitted).",
    )
    parser.add_argument(
        "--instance-prefix",
        default=None,
        help=(
            "Optional readable prefix for the instance directory name. It is "
            "normalized and limited to 20 characters; generated names always "
            "start with 'fi_'."
        ),
    )
    parser.add_argument(
        "--data-spec",
        help="Path to data.yml file specifying data to be fetched.",
    )
    parser.add_argument(
        "--data-profile",
        help="Override the profile name in the data spec (useful to select a profile other than default).",
    )
    parser.add_argument(
        "--backpack-root",
        default=".",
        help="Path to the root of the backpack (default='.').",
    )

    parser.add_argument(
        "--continue-on-data-failure",
        action="store_true",
        help="Continue workflow execution even if data operations fail (default: abort on data failure).",
    )

    parser.add_argument(
        "--no-update-backpack",
        action="store_true",
        help=(
            "Disable syncing workflow files from instance back to backpack "
            "(default: sync enabled)."
        ),
    )

    parser.add_argument(
        "--sync-path",
        action="append",
        default=[],
        type=_workflow_relative_path,
        metavar="PATH",
        help=(
            "Also copy a generated file or directory from the instance workflow "
            "back to the backpack; relative to workflow/ and repeatable."
        ),
    )

    parser.add_argument(
        "--data-cache-mode",
        default="symlink",
        choices=["off", "symlink", "hardlink", "copy"],
        help="Data caching mode: off (no cache), symlink (default, read-only), hardlink (shared inode), copy (independent copy).",
    )
    parser.add_argument(
        "--data-cache-dir",
        default=None,
        help="Path to data cache directory (overrides default <base-dir>/floability-data-cache).",
    )

    parser.add_argument(
        "--force-data-cache",
        action="store_true",
        help="Force rebuild of cache entries even if they already exist.",
    )

    parser.add_argument(
        "--fingerprint-mode",
        default="meta",
        choices=["meta", "sample", "strict"],
        help="Fingerprint mode for filesystem source validation: meta (fast, metadata only), sample (first N bytes), strict (full content hash).",
    )
    
    parser.add_argument(
        "--cache-lookup-mode",
        default="strict",
        choices=["strict", "local"], #strict mode will check both data specs and source fingerprints
        help="Cache lookup mode for data operations: strict (default, match both specs and source fingerprints), local (match only data specs).",
    )

    parser.add_argument(
        "--no-worker",
        action="store_true",
        help="Skip starting workers (optional).",
    )

    parser.add_argument(
        "--entrypoint",
        default=None,
        metavar="PATH",
        help=(
            "Path relative to workflow/. For example, with execute, pass "
            "'main.py' for workflow/main.py or 'ana/main.py' for "
            "workflow/ana/main.py. Without --entrypoint, Floability searches "
            "only the top level of workflow/."
        ),
    )
    parser.add_argument(
        "--measure-performance",
        action="store_true",
        help="Enable performance measurements and generate a report.",
    )

    parser.add_argument(
        "--env-vars",
        required=False,
        help="Comma-separated KEY=VALUE pairs to set in workflow processes.",
    )
    
    parser.add_argument(
        "--per-instance-env",
        action="store_true",
        help="Use a separate Python environment for each instance (default: use shared environment).",
    )

    # vine_factory specific arguments
    vf_group = parser.add_argument_group(
        "vine_factory",
        "Options for starting the vine_factory",
    )

    vf_group.add_argument(
        "--batch-type",
        default=None,
        choices=["local", "condor", "uge", "slurm"],
        help="Batch system for vine_factory. If omitted, vine_factory uses 'local'.",
    )

    vf_group.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Maximum number of workers for vine_factory. If omitted, vine_factory uses 5.",
    )

    vf_group.add_argument(
        "--cores-per-worker",
        type=int,
        default=None,
        help="Cores requested per worker. If omitted, vine_factory uses 1.",
    )

    vf_group.add_argument(
        "--manager-name", help="TaskVine manager name. Used for factory"
    )

    vf_group.add_argument(
        "--batch-options",
        help="Generic batch system options. This will be passed to the factory as is.",
    )

    vf_group.add_argument(
        "--compute-spec",
        help="Path to compute.yml file specifying resource requirements. CLI args will override the options from this file.",
    )

    vf_group.add_argument(
        "--debug-workers",
        action="store_true",
        help="Enable debug mode for workers",
    )
    
    vf_group.add_argument(
        "--worker-transfer-ports",
        required=False,
        type=normalize_worker_transfer_ports,
        help=(
            "Port range for worker-worker transfers (START:END; legacy "
            "START,END is accepted). Passed as --transfer-port to vine_factory."
        ),
    )
