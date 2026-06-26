from pathlib import Path

import pytest

from local_agent_panel.file_scope import (
    ScopedWorkspaceConflict,
    diff_scoped_workspace,
    discard_scoped_workspace,
    merge_scoped_workspace,
    prepare_scoped_workspace,
)


def test_filtered_workspace_only_include_diffs_then_manually_merges_existing_files(tmp_path: Path) -> None:
    project = tmp_path / "project"
    run_dir = tmp_path / ".agent-panel" / "runs" / "run-1"
    _write(project / "src/main.py", "print('old')\n")
    _write(project / ".code-notes/src/main.py.md", "Source: src/main.py\n")
    _write(project / "secret.txt", "secret\n")

    scoped = prepare_scoped_workspace(
        str(project),
        run_dir,
        {
            "mode": "filtered_copy",
            "includePaths": ["src/main.py", ".code-notes/src/main.py.md", "secret.txt"],
            "excludePaths": ["secret.txt"],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
    )

    assert scoped is not None
    workspace = Path(scoped["workspaceCwd"])
    assert (workspace / "src/main.py").exists()
    assert (workspace / ".code-notes/src/main.py.md").exists()
    assert not (workspace / "secret.txt").exists()

    _write(workspace / "src/main.py", "print('new')\n")
    (workspace / ".code-notes/src/main.py.md").unlink()
    _write(workspace / "created.py", "print('ignored')\n")

    result = diff_scoped_workspace(scoped)

    assert result == {
        "changed": ["src/main.py"],
        "deleted": [".code-notes/src/main.py.md"],
        "created": [],
        "conflicts": [],
    }
    assert (project / "src/main.py").read_text() == "print('old')\n"
    assert (project / ".code-notes/src/main.py.md").exists()

    merged = merge_scoped_workspace(scoped)

    assert merged == result
    assert (project / "src/main.py").read_text() == "print('new')\n"
    assert not (project / ".code-notes/src/main.py.md").exists()
    assert not (project / "created.py").exists()
    assert (project / "secret.txt").read_text() == "secret\n"
    assert not workspace.exists()


def test_filtered_workspace_all_except_exclude_merges_new_non_excluded_files(tmp_path: Path) -> None:
    project = tmp_path / "project"
    run_dir = tmp_path / ".agent-panel" / "runs" / "run-2"
    _write(project / "src/main.py", "print('old')\n")
    _write(project / ".code-notes/src/main.py.md", "Source: src/main.py\n")
    _write(project / "secret.txt", "secret\n")

    scoped = prepare_scoped_workspace(
        str(project),
        run_dir,
        {
            "mode": "filtered_copy",
            "includePaths": [],
            "excludePaths": ["secret.txt"],
            "copyMode": "all_except_exclude",
            "allowNewFiles": True,
        },
    )

    assert scoped is not None
    workspace = Path(scoped["workspaceCwd"])
    assert (workspace / "src/main.py").exists()
    assert not (workspace / "secret.txt").exists()
    _write(workspace / "src/new.py", "print('created')\n")
    _write(workspace / "secret.txt", "not allowed\n")

    result = merge_scoped_workspace(scoped)

    assert result["created"] == ["src/new.py"]
    assert (project / "src/new.py").read_text() == "print('created')\n"
    assert (project / "secret.txt").read_text() == "secret\n"
    assert not workspace.exists()


def test_filtered_workspace_discard_deletes_scoped_workspace_without_repo_changes(tmp_path: Path) -> None:
    project = tmp_path / "project"
    run_dir = tmp_path / ".agent-panel" / "runs" / "run-discard"
    _write(project / "src/main.py", "print('old')\n")

    scoped = prepare_scoped_workspace(
        str(project),
        run_dir,
        {
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
    )

    assert scoped is not None
    workspace = Path(scoped["workspaceCwd"])
    _write(workspace / "src/main.py", "print('discard me')\n")

    discard_scoped_workspace(scoped)

    assert not workspace.exists()
    assert (project / "src/main.py").read_text() == "print('old')\n"


def test_filtered_workspace_merge_blocks_on_real_repo_hash_conflict(tmp_path: Path) -> None:
    project = tmp_path / "project"
    run_dir = tmp_path / ".agent-panel" / "runs" / "run-conflict"
    _write(project / "src/main.py", "print('old')\n")

    scoped = prepare_scoped_workspace(
        str(project),
        run_dir,
        {
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
    )

    assert scoped is not None
    workspace = Path(scoped["workspaceCwd"])
    _write(workspace / "src/main.py", "print('scoped')\n")
    _write(project / "src/main.py", "print('real repo changed')\n")

    with pytest.raises(ScopedWorkspaceConflict) as conflict:
        merge_scoped_workspace(scoped)

    assert conflict.value.conflicts == ["src/main.py"]
    assert (project / "src/main.py").read_text() == "print('real repo changed')\n"
    assert workspace.exists()


def test_filtered_workspace_rejects_unsafe_paths(tmp_path: Path) -> None:
    project = tmp_path / "project"
    run_dir = tmp_path / ".agent-panel" / "runs" / "run-3"
    project.mkdir()

    with pytest.raises(ValueError, match="invalid scoped path"):
        prepare_scoped_workspace(
            str(project),
            run_dir,
            {
                "mode": "filtered_copy",
                "includePaths": ["../escape.py"],
                "excludePaths": [],
                "copyMode": "only_include",
                "allowNewFiles": False,
            },
        )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
