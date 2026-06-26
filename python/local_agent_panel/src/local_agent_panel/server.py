from __future__ import annotations

import json
import time

from .config import AgentPanelConfig
from .doctor import run_doctor
from .file_scope import ScopedWorkspaceConflict, diff_scoped_workspace, discard_scoped_workspace, merge_scoped_workspace
from .storage import AgentPanelStore
from .supervisor import RunSupervisor

try:
    from pydantic import BaseModel
except ImportError:  # pragma: no cover - importing this module without server extras
    BaseModel = object  # type: ignore[assignment,misc]


class FileUpload(BaseModel):
    name: str
    contentBase64: str
    mimeType: str = "application/octet-stream"


class RunCreate(BaseModel):
    request: str
    engine: str = "codex"
    cwd: str | None = None
    sourceFileIds: list[str] = []
    model: str | None = None
    reasoningEffort: str | None = None
    permissions: str | None = None
    fileScope: dict | None = None
    dryRun: bool = False


class ThreadCreate(BaseModel):
    cwd: str | None = None
    title: str | None = None


class TurnCreate(BaseModel):
    request: str
    engine: str = "codex"
    sourceFileIds: list[str] = []
    model: str | None = None
    reasoningEffort: str | None = None
    permissions: str | None = None
    fileScope: dict | None = None
    dryRun: bool = False


class ApprovalDecision(BaseModel):
    decision: str


def create_app(store: AgentPanelStore | None = None, project: str | None = None, storage_root: str | None = None):
    try:
        from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
        from fastapi.responses import StreamingResponse
    except ImportError as exc:  # pragma: no cover - exercised by CLI error path
        raise RuntimeError("Install cumuluse-backend[server] to use the FastAPI app.") from exc

    config = AgentPanelConfig.load(project, storage_root)
    config.ensure_written()
    app = FastAPI(title="cumuluse-backend")
    store = store or AgentPanelStore(config.storage_root, project_root=config.project_root)
    supervisor = RunSupervisor(store)

    def scoped_workspace_for(run_id: str) -> dict:
        try:
            run = store.get_run(run_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")
        scoped_workspace = run.get("scopedWorkspace")
        if not scoped_workspace:
            raise HTTPException(status_code=404, detail="scoped workspace not found")
        return scoped_workspace

    def ensure_scoped_session_not_running(run_id: str) -> dict:
        try:
            run = store.get_run(run_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")
        if run["status"] in {"queued", "preflighting", "running", "waiting_for_approval"}:
            raise HTTPException(status_code=409, detail="scoped session is still running")
        scoped_workspace = run.get("scopedWorkspace")
        if not scoped_workspace:
            raise HTTPException(status_code=404, detail="scoped workspace not found")
        if scoped_workspace.get("status") in {"merged", "discarded"}:
            raise HTTPException(status_code=409, detail=f"scoped session already {scoped_workspace['status']}")
        return scoped_workspace

    @app.get("/v1/health")
    def health():
        return {"ok": True}

    @app.get("/v1/capabilities")
    async def capabilities(cwd: str | None = None):
        return await run_doctor(cwd or str(config.project_root), str(config.storage_root), initialize_app_server=False)

    @app.get("/v1/projects/current")
    def current_project():
        return {"projectRoot": str(config.project_root), "storageRoot": str(config.storage_root)}

    @app.post("/v1/uploads")
    def upload(body: FileUpload):
        return {"file": store.upload_file_base64(body.name, body.contentBase64, body.mimeType)}

    @app.post("/v1/files")
    def upload_file(body: FileUpload):
        return {"file": store.upload_file_base64(body.name, body.contentBase64, body.mimeType)}

    @app.post("/v1/threads")
    def create_thread(body: ThreadCreate):
        run = store.create_run(body.title or "New local Codex thread", "codex", body.cwd or str(config.project_root), dry_run=True)
        return {"thread": {"id": run["id"], "runId": run["id"], "cwd": run["cwd"]}}

    @app.post("/v1/threads/{thread_id}/turns")
    def create_turn(thread_id: str, body: TurnCreate):
        if body.engine != "codex":
            raise HTTPException(status_code=400, detail="v1 execution is Codex-first")
        run = store.create_run(
            body.request,
            "codex",
            str(config.project_root),
            body.sourceFileIds,
            model=body.model,
            reasoning_effort=body.reasoningEffort,
            permissions=body.permissions,
            file_scope=body.fileScope,
            dry_run=body.dryRun,
        )
        store.record_thread(run["id"], thread_id, {"id": thread_id, "externalThreadRef": thread_id})
        if not body.dryRun:
            supervisor.start(run["id"])
        return {"run": run, "eventsUrl": f"/v1/runs/{run['id']}/events.sse", "manifestPath": run["outputs"][1]["path"]}

    @app.post("/v1/runs")
    def create_run(body: RunCreate):
        if body.engine != "codex":
            raise HTTPException(status_code=400, detail="v1 execution is Codex-first")
        run = store.create_run(
            body.request,
            body.engine,  # type: ignore[arg-type]
            body.cwd,
            body.sourceFileIds,
            model=body.model,
            reasoning_effort=body.reasoningEffort,
            permissions=body.permissions,
            file_scope=body.fileScope,
            dry_run=body.dryRun,
        )
        if not body.dryRun:
            supervisor.start(run["id"])
        return {"run": run, "eventsUrl": f"/v1/runs/{run['id']}/events.sse", "manifestPath": run["outputs"][1]["path"]}

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: str):
        try:
            return {"run": store.get_run(run_id), "events": store.events(run_id), "approvals": store.approvals(run_id)}
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")

    @app.post("/v1/runs/{run_id}/cancel")
    def cancel_run(run_id: str):
        try:
            supervisor.stop(run_id)
            return {"run": store.get_run(run_id)}
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")

    @app.post("/v1/runs/{run_id}/file-scope/turns")
    def create_scoped_turn(run_id: str, body: TurnCreate):
        if body.engine != "codex":
            raise HTTPException(status_code=400, detail="v1 execution is Codex-first")
        if body.fileScope:
            raise HTTPException(status_code=409, detail="scoped session file scope is locked")
        scoped_workspace = ensure_scoped_session_not_running(run_id)
        if scoped_workspace.get("status") not in {"active", "ready_to_merge"}:
            raise HTTPException(status_code=409, detail="scoped session is not active")
        store.update_run_request(run_id, body.request)
        store.update_run_codex_options(
            run_id,
            model=body.model,
            reasoning_effort=body.reasoningEffort,
            permissions=body.permissions,
        )
        store.update_run_scoped_workspace(run_id, status="active")
        if not body.dryRun:
            try:
                supervisor.continue_scoped_session(run_id)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
        return {"run": store.get_run(run_id), "eventsUrl": f"/v1/runs/{run_id}/events.sse", "manifestPath": store.get_run(run_id)["outputs"][1]["path"]}

    @app.get("/v1/runs/{run_id}/file-scope/diff")
    def file_scope_diff(run_id: str):
        scoped_workspace = scoped_workspace_for(run_id)
        try:
            diff = diff_scoped_workspace(scoped_workspace)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"diff": diff}

    @app.post("/v1/runs/{run_id}/file-scope/merge")
    def merge_file_scope(run_id: str):
        scoped_workspace = ensure_scoped_session_not_running(run_id)
        try:
            result = merge_scoped_workspace(scoped_workspace)
        except ScopedWorkspaceConflict as exc:
            store.add_event(
                run_id,
                "file_scope.workspace.merge_conflict",
                "Filtered workspace merge has conflicts.",
                exc.diff,
            )
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "conflicts": exc.conflicts, "diff": exc.diff},
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        stored_workspace = dict(scoped_workspace)
        stored_workspace.update({"status": "merged", "workspaceDeleted": True, "lastDiff": result})
        store.set_run_scoped_workspace(run_id, stored_workspace)
        store.add_event(
            run_id,
            "file_scope.workspace.merged",
            "Filtered workspace merged and deleted.",
            result,
        )
        return {"run": store.get_run(run_id), "result": result}

    @app.post("/v1/runs/{run_id}/file-scope/discard")
    def discard_file_scope(run_id: str):
        scoped_workspace = ensure_scoped_session_not_running(run_id)
        try:
            result = diff_scoped_workspace(scoped_workspace)
        except ValueError:
            result = {"changed": [], "deleted": [], "created": [], "conflicts": []}
        discard_scoped_workspace(scoped_workspace)
        stored_workspace = dict(scoped_workspace)
        stored_workspace.update({"status": "discarded", "workspaceDeleted": True, "lastDiff": result})
        store.set_run_scoped_workspace(run_id, stored_workspace)
        store.add_event(
            run_id,
            "file_scope.workspace.discarded",
            "Filtered workspace discarded.",
            result,
        )
        return {"run": store.get_run(run_id), "result": result}

    @app.get("/v1/runs/{run_id}/events")
    @app.get("/v1/runs/{run_id}/events.sse")
    def events(run_id: str):
        def stream():
            seen: set[str] = set()
            while True:
                run = store.get_run(run_id)
                for event in store.events(run_id):
                    if event["event_id"] in seen:
                        continue
                    seen.add(event["event_id"])
                    yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                if run["status"] in {"ready", "failed", "blocked", "cancelled", "interrupted"}:
                    break
                time.sleep(0.5)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/runs/{run_id}/diagnostics")
    def diagnostics(run_id: str):
        try:
            return {"path": str(store.write_diagnostics(run_id)), "bundlePath": str(store.create_bundle(run_id))}
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")

    @app.post("/v1/approvals/{approval_id}")
    def approval_decision(approval_id: str, body: ApprovalDecision):
        if body.decision not in {"allow_once", "deny", "cancel"}:
            raise HTTPException(status_code=400, detail="decision must be allow_once, deny, or cancel")
        try:
            return {"approval": supervisor.approve(approval_id, body.decision)}
        except KeyError:
            raise HTTPException(status_code=404, detail="approval not found")

    @app.websocket("/v1/ws")
    async def websocket(websocket: WebSocket):
        await websocket.accept()
        try:
            while True:
                message = await websocket.receive_json()
                kind = message.get("type")
                if kind == "ping":
                    await websocket.send_json({"type": "pong"})
                elif kind == "approval.decide":
                    approval = supervisor.approve(str(message["approvalId"]), str(message["decision"]))
                    await websocket.send_json({"type": "approval.decided", "approval": approval})
                elif kind == "run.cancel":
                    supervisor.stop(str(message["runId"]))
                    await websocket.send_json({"type": "run.cancelled", "runId": message["runId"]})
                elif kind == "run.events":
                    run_id = str(message["runId"])
                    for event in store.events(run_id):
                        await websocket.send_json(event)
                else:
                    await websocket.send_json({"type": "error", "message": f"unknown message type: {kind}"})
        except WebSocketDisconnect:
            return

    return app
