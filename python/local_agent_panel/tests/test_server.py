import base64

import pytest

from local_agent_panel.file_scope import prepare_scoped_workspace
from local_agent_panel.server import create_app
from local_agent_panel.storage import AgentPanelStore


def test_fastapi_upload_run_sse_and_approval(tmp_path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    store = AgentPanelStore(tmp_path / ".agent-panel", project_root=tmp_path)
    app = create_app(store, project=str(tmp_path), storage_root=str(tmp_path / ".agent-panel"))
    client = TestClient(app)

    health = client.get("/v1/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True

    upload = client.post(
        "/v1/uploads",
        json={
            "name": "rooms.csv",
            "mimeType": "text/csv",
            "contentBase64": base64.b64encode(b"room,area\nKitchen,180\n").decode(),
        },
    )
    assert upload.status_code == 200
    file_id = upload.json()["file"]["id"]

    run = client.post(
        "/v1/runs",
        json={
            "request": "Summarize attached file",
            "engine": "codex",
            "sourceFileIds": [file_id],
            "model": "gpt-5.4-mini",
            "reasoningEffort": "xhigh",
            "permissions": ":workspace",
            "fileScope": {
                "mode": "filtered_copy",
                "includePaths": ["rooms.csv"],
                "excludePaths": [],
                "copyMode": "only_include",
                "allowNewFiles": False,
            },
            "dryRun": True,
        },
    )
    assert run.status_code == 200
    run_id = run.json()["run"]["id"]
    assert run.json()["run"]["model"] == "gpt-5.4-mini"
    assert run.json()["run"]["reasoningEffort"] == "xhigh"
    assert run.json()["run"]["permissions"] == ":workspace"
    assert run.json()["run"]["fileScope"]["copyMode"] == "only_include"

    sse = client.get(f"/v1/runs/{run_id}/events.sse")
    assert sse.status_code == 200
    assert "run.created" in sse.text

    event = store.add_event(
        run_id,
        "approval.command.requested",
        "Approval requested",
        {"requestId": "approval-server-1", "command": "echo ok"},
        source="codex.app_server",
    )
    store.create_approval_from_event(event)
    approval = client.post("/v1/approvals/approval-server-1", json={"decision": "deny"})
    assert approval.status_code == 200
    assert approval.json()["approval"]["status"] == "denied"

    diagnostics = client.get(f"/v1/runs/{run_id}/diagnostics")
    assert diagnostics.status_code == 200
    assert diagnostics.json()["bundlePath"].endswith("diagnostics-bundle.zip")


def test_scoped_session_diff_merge_and_discard_endpoints(tmp_path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    _write(tmp_path / "src/main.py", "print('old')\n")
    store = AgentPanelStore(tmp_path / ".agent-panel", project_root=tmp_path)
    app = create_app(store, project=str(tmp_path), storage_root=str(tmp_path / ".agent-panel"))
    client = TestClient(app)

    run = store.create_run(
        "Edit scoped file",
        "codex",
        str(tmp_path),
        file_scope={
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
        dry_run=True,
    )
    scoped = prepare_scoped_workspace(str(tmp_path), store.root / "runs" / run["id"], run["fileScope"])
    assert scoped is not None
    workspace = tmp_path / ".agent-panel" / "runs" / run["id"] / "scoped-workspace"
    _write(workspace / "src/main.py", "print('new')\n")
    scoped["status"] = "ready_to_merge"
    store.set_run_scoped_workspace(run["id"], dict(scoped))

    diff = client.get(f"/v1/runs/{run['id']}/file-scope/diff")
    assert diff.status_code == 200
    assert diff.json()["diff"]["changed"] == ["src/main.py"]
    assert (tmp_path / "src/main.py").read_text(encoding="utf-8") == "print('old')\n"

    changed_scope = client.post(
        f"/v1/runs/{run['id']}/file-scope/turns",
        json={
            "request": "Try to change scope",
            "engine": "codex",
            "fileScope": {
                "mode": "filtered_copy",
                "includePaths": ["other.py"],
                "excludePaths": [],
                "copyMode": "only_include",
                "allowNewFiles": False,
            },
            "dryRun": True,
        },
    )
    assert changed_scope.status_code == 409

    merge = client.post(f"/v1/runs/{run['id']}/file-scope/merge")
    assert merge.status_code == 200
    assert merge.json()["result"]["changed"] == ["src/main.py"]
    assert merge.json()["run"]["scopedWorkspace"]["status"] == "merged"
    assert (tmp_path / "src/main.py").read_text(encoding="utf-8") == "print('new')\n"
    assert not workspace.exists()

    discard_run = store.create_run(
        "Discard scoped file",
        "codex",
        str(tmp_path),
        file_scope={
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
        dry_run=True,
    )
    discard_scoped = prepare_scoped_workspace(str(tmp_path), store.root / "runs" / discard_run["id"], discard_run["fileScope"])
    assert discard_scoped is not None
    discard_workspace = tmp_path / ".agent-panel" / "runs" / discard_run["id"] / "scoped-workspace"
    _write(discard_workspace / "src/main.py", "print('discard')\n")
    discard_scoped["status"] = "ready_to_merge"
    store.set_run_scoped_workspace(discard_run["id"], dict(discard_scoped))

    discard = client.post(f"/v1/runs/{discard_run['id']}/file-scope/discard")
    assert discard.status_code == 200
    assert discard.json()["run"]["scopedWorkspace"]["status"] == "discarded"
    assert (tmp_path / "src/main.py").read_text(encoding="utf-8") == "print('new')\n"
    assert not discard_workspace.exists()


def test_scoped_session_merge_endpoint_blocks_hash_conflicts(tmp_path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    _write(tmp_path / "src/main.py", "print('old')\n")
    store = AgentPanelStore(tmp_path / ".agent-panel", project_root=tmp_path)
    app = create_app(store, project=str(tmp_path), storage_root=str(tmp_path / ".agent-panel"))
    client = TestClient(app)
    run = store.create_run(
        "Conflict scoped file",
        "codex",
        str(tmp_path),
        file_scope={
            "mode": "filtered_copy",
            "includePaths": ["src/main.py"],
            "excludePaths": [],
            "copyMode": "only_include",
            "allowNewFiles": False,
        },
        dry_run=True,
    )
    scoped = prepare_scoped_workspace(str(tmp_path), store.root / "runs" / run["id"], run["fileScope"])
    assert scoped is not None
    workspace = tmp_path / ".agent-panel" / "runs" / run["id"] / "scoped-workspace"
    _write(workspace / "src/main.py", "print('scoped')\n")
    _write(tmp_path / "src/main.py", "print('real changed')\n")
    scoped["status"] = "ready_to_merge"
    store.set_run_scoped_workspace(run["id"], dict(scoped))

    merge = client.post(f"/v1/runs/{run['id']}/file-scope/merge")
    assert merge.status_code == 409
    assert merge.json()["detail"]["conflicts"] == ["src/main.py"]
    assert (tmp_path / "src/main.py").read_text(encoding="utf-8") == "print('real changed')\n"
    assert workspace.exists()


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
