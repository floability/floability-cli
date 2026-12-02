from __future__ import annotations

from argparse import Namespace
from pathlib import Path

import pytest

from floability.backpack_manager import resolve_backpack_args
from floability.ops.run import InstanceContext, _resolve_entrypoint


def _context(workflow_dir: Path) -> InstanceContext:
    return InstanceContext(
        root=workflow_dir.parent,
        paths={},
        metadata_file=workflow_dir.parent / "metadata" / "run.json",
        workflow_dir=workflow_dir,
    )


def _args(entrypoint: str | None = None) -> Namespace:
    return Namespace(
        backpack="test-backpack",
        entrypoint=entrypoint,
    )


@pytest.mark.parametrize("explicit", [False, True])
def test_run_accepts_notebook(tmp_path, explicit):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    entrypoint = workflow / "workflow.ipynb"
    entrypoint.touch()

    selected = _resolve_entrypoint(
        _args(entrypoint.name if explicit else None),
        _context(workflow),
        "run",
    )

    assert selected == str(entrypoint)


@pytest.mark.parametrize("suffix", [".py", ".sh"])
@pytest.mark.parametrize("explicit", [False, True])
def test_run_rejects_scripts_with_execute_guidance(tmp_path, suffix, explicit):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    entrypoint = workflow / f"workflow{suffix}"
    entrypoint.touch()

    with pytest.raises(RuntimeError) as exc_info:
        _resolve_entrypoint(
            _args(entrypoint.name if explicit else None),
            _context(workflow),
            "run",
        )

    message = str(exc_info.value)
    assert "requires a .ipynb entrypoint" in message
    assert "floability execute --backpack test-backpack" in message


@pytest.mark.parametrize("suffix", [".ipynb", ".py", ".sh"])
@pytest.mark.parametrize("explicit", [False, True])
def test_execute_accepts_supported_entrypoints(tmp_path, suffix, explicit):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    entrypoint = workflow / f"workflow{suffix}"
    entrypoint.touch()

    selected = _resolve_entrypoint(
        _args(entrypoint.name if explicit else None),
        _context(workflow),
        "execute",
    )

    assert selected == str(entrypoint)


@pytest.mark.parametrize("mode", ["run", "execute"])
def test_auto_discovery_rejects_ambiguous_entrypoints(tmp_path, mode):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    (workflow / "one.ipynb").touch()
    (workflow / "two.ipynb").touch()

    with pytest.raises(RuntimeError, match="Select one with --entrypoint"):
        _resolve_entrypoint(_args(), _context(workflow), mode)


@pytest.mark.parametrize("mode", ["run", "execute"])
def test_auto_discovery_prefers_unique_backpack_named_entrypoint(tmp_path, mode):
    backpack = tmp_path / "matrix-multiplication"
    workflow = backpack / "workflow"
    workflow.mkdir(parents=True)
    preferred = workflow / "matrix-multiplication.ipynb"
    preferred.touch()
    (workflow / "main.ipynb").touch()
    (workflow / "workflow.ipynb").touch()
    args = _args()
    args.backpack = str(backpack)

    assert _resolve_entrypoint(args, _context(workflow), mode) == str(preferred)


@pytest.mark.parametrize(
    ("mode", "preferred", "other"),
    [
        ("run", "main.ipynb", "workflow.ipynb"),
        ("run", "workflow.ipynb", "main.py"),
        ("execute", "main.py", "workflow.ipynb"),
        ("execute", "workflow.sh", "helper.py"),
    ],
)
def test_auto_discovery_prefers_main_then_workflow(tmp_path, mode, preferred, other):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    for name in (preferred, other, "another.ipynb"):
        (workflow / name).touch()

    assert _resolve_entrypoint(_args(), _context(workflow), mode) == str(
        workflow / preferred
    )


def test_execute_does_not_fall_back_from_ambiguous_main_to_workflow(tmp_path):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    for name in ("main.ipynb", "main.py", "workflow.sh"):
        (workflow / name).touch()

    with pytest.raises(RuntimeError, match="Select one with --entrypoint"):
        _resolve_entrypoint(_args(), _context(workflow), "execute")


def test_run_ignores_same_named_python_file_when_selecting_notebook(tmp_path):
    backpack = tmp_path / "analysis"
    workflow = backpack / "workflow"
    workflow.mkdir(parents=True)
    notebook = workflow / "analysis.ipynb"
    notebook.touch()
    (workflow / "analysis.py").touch()
    args = _args()
    args.backpack = str(backpack)

    assert _resolve_entrypoint(args, _context(workflow), "run") == str(notebook)


def test_execute_rejects_same_named_notebook_and_python_file(tmp_path):
    backpack = tmp_path / "analysis"
    workflow = backpack / "workflow"
    workflow.mkdir(parents=True)
    (workflow / "analysis.ipynb").touch()
    (workflow / "analysis.py").touch()
    args = _args()
    args.backpack = str(backpack)

    with pytest.raises(RuntimeError, match="Select one with --entrypoint"):
        _resolve_entrypoint(args, _context(workflow), "execute")


@pytest.mark.parametrize("mode", ["run", "execute"])
def test_discovery_ignores_nested_entrypoints_including_duplicate_names(tmp_path, mode):
    workflow = tmp_path / "workflow"
    analysis = workflow / "analysis"
    analysis.mkdir(parents=True)
    main = workflow / "main.ipynb"
    main.touch()
    (analysis / "main.ipynb").touch()
    (analysis / "test-backpack.ipynb").touch()
    (analysis / "helper.py").touch()
    (analysis / "report.sh").touch()
    (workflow / "folder.ipynb").mkdir()

    assert _resolve_entrypoint(_args(), _context(workflow), mode) == str(main)
    assert _resolve_entrypoint(_args("main.ipynb"), _context(workflow), mode) == str(main)


@pytest.mark.parametrize("mode", ["run", "execute"])
def test_nested_only_workflow_requires_an_explicit_path(tmp_path, mode):
    workflow = tmp_path / "workflow"
    analysis = workflow / "analysis"
    analysis.mkdir(parents=True)
    (analysis / "main.ipynb").touch()

    with pytest.raises(RuntimeError, match=r"top level.*--entrypoint"):
        _resolve_entrypoint(_args(), _context(workflow), mode)
    with pytest.raises(RuntimeError, match="was not found"):
        _resolve_entrypoint(_args("main.ipynb"), _context(workflow), mode)


@pytest.mark.parametrize(
    ("mode", "relative_path"),
    [
        ("run", "analysis/main.ipynb"),
        ("execute", "analysis/main.ipynb"),
        ("execute", "analysis/stages/process data.py"),
        ("execute", "analysis/report-results.sh"),
    ],
)
def test_explicit_path_selects_nested_file_despite_same_top_level_name(
    tmp_path, mode, relative_path
):
    workflow = tmp_path / "workflow"
    nested = workflow / relative_path
    nested.parent.mkdir(parents=True)
    nested.touch()
    (workflow / nested.name).touch()

    assert _resolve_entrypoint(_args(relative_path), _context(workflow), mode) == str(
        nested
    )


@pytest.mark.parametrize("relative_path", ["analysis/main.py", "analysis/main.sh"])
def test_run_rejects_nested_scripts_and_suggests_explicit_execute(tmp_path, relative_path):
    workflow = tmp_path / "workflow"
    entrypoint = workflow / relative_path
    entrypoint.parent.mkdir(parents=True)
    entrypoint.touch()

    with pytest.raises(RuntimeError, match=f"execute.*--entrypoint {relative_path}"):
        _resolve_entrypoint(_args(relative_path), _context(workflow), "run")


def test_explicit_unsupported_file_type(tmp_path):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    (workflow / "notes.txt").touch()

    with pytest.raises(RuntimeError, match="Unsupported entrypoint"):
        _resolve_entrypoint(_args("notes.txt"), _context(workflow), "execute")


def test_explicit_entrypoint_must_stay_inside_workflow(tmp_path):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    outside = tmp_path / "outside.ipynb"
    outside.touch()
    (workflow / "linked.ipynb").symlink_to(outside)

    for value in (str(outside), "../outside.ipynb"):
        with pytest.raises(RuntimeError, match="must be a relative path"):
            _resolve_entrypoint(_args(value), _context(workflow), "run")
    with pytest.raises(RuntimeError, match="resolves outside workflow"):
        _resolve_entrypoint(_args("linked.ipynb"), _context(workflow), "run")
    with pytest.raises(RuntimeError, match="No workflow entrypoint found"):
        _resolve_entrypoint(_args(), _context(workflow), "run")


def test_explicit_checkpoint_is_not_a_workflow_entrypoint(tmp_path):
    workflow = tmp_path / "workflow"
    relative_path = "analysis/.ipynb_checkpoints/main.ipynb"
    checkpoint = workflow / relative_path
    checkpoint.parent.mkdir(parents=True)
    checkpoint.touch()

    with pytest.raises(RuntimeError, match="was not found"):
        _resolve_entrypoint(_args(relative_path), _context(workflow), "run")


@pytest.mark.parametrize("mode", ["run", "execute"])
def test_missing_explicit_entrypoint_does_not_fall_back(tmp_path, mode):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    (workflow / "available.ipynb").touch()

    with pytest.raises(RuntimeError, match="was not found"):
        _resolve_entrypoint(_args("missing.ipynb"), _context(workflow), mode)


def test_backpack_resolution_does_not_preselect_an_entrypoint(tmp_path):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    (workflow / "one.ipynb").touch()
    (workflow / "two.ipynb").touch()
    args = _args()
    args.backpack = str(tmp_path)
    args.data_spec = None
    args.compute_spec = None
    args.environment = None
    args.worker_environment = None

    resolve_backpack_args(args)

    assert args.entrypoint is None
