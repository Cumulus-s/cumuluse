import sys
import time
from pathlib import Path

from local_agent_panel.storage import AgentPanelStore
from local_agent_panel.supervisor import RunSupervisor


def test_completed_scoped_turn_does_not_mutate_real_repo_before_merge(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    _write(project / "src/main.py", "print('old')\n")
    fake_codex = tmp_path / "fake_codex.py"
    fake_codex.write_text(
        """
from pathlib import Path
Path("src/main.py").write_text("print('scoped')\\n", encoding="utf-8")
print('done')
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "local_agent_panel.supervisor.detect_cli",
        lambda engine: {"supportsAppServer": False, "supportsNonInteractive": True},
    )
    monkeypatch.setattr(
        "local_agent_panel.supervisor.command_for_prompt",
        lambda engine, prompt, run_id, **kwargs: [sys.executable, str(fake_codex)],
    )

    store = AgentPanelStore(tmp_path / ".agent-panel", project_root=project)
    run = store.create_run(
        "Edit main",
        "codex",
        str(project),
        file_scope={
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
        dry_run=False,
    )

    RunSupervisor(store).start(run["id"])
    status = _wait_for_status(store, run["id"], {"ready", "failed", "blocked", "cancelled", "interrupted"})

    assert status == "ready"
    assert (project / "src/main.py").read_text(encoding="utf-8") == "print('old')\n"
    scoped_workspace = store.get_run(run["id"])["scopedWorkspace"]
    assert scoped_workspace["status"] == "ready_to_merge"
    workspace = Path(scoped_workspace["workspaceCwd"])
    assert (workspace / "src/main.py").read_text(encoding="utf-8") == "print('scoped')\n"
    assert "file_scope.workspace.ready_to_merge" in [event["type"] for event in store.events(run["id"])]


def _wait_for_status(store: AgentPanelStore, run_id: str, statuses: set[str]) -> str:
    deadline = time.time() + 5
    while time.time() < deadline:
        status = store.get_run(run_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    return store.get_run(run_id)["status"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
