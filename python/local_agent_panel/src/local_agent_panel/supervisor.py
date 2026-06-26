from __future__ import annotations

import os
import signal
import asyncio
import subprocess
import threading
import uuid
from pathlib import Path

from .adapters import command_for_prompt, detect_cli
from .codex_app_server import CodexAppServerAdapter
from .contracts import AgentEngine
from .events import normalize_exec_json_line
from .file_scope import ScopedWorkspace, diff_scoped_workspace, discard_scoped_workspace, prepare_scoped_workspace
from .redaction import Redactor
from .storage import AgentPanelStore


class RunSupervisor:
    def __init__(self, store: AgentPanelStore) -> None:
        self.store = store
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._adapters: dict[str, CodexAppServerAdapter] = {}
        self._loops: dict[str, asyncio.AbstractEventLoop] = {}

    def start(self, run_id: str) -> None:
        self._start(run_id)

    def continue_scoped_session(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        scoped_workspace = run.get("scopedWorkspace")
        if not scoped_workspace:
            raise ValueError("scoped workspace not found")
        if scoped_workspace.get("status") in {"merged", "discarded"}:
            raise ValueError(f"scoped session already {scoped_workspace['status']}")
        self.store.update_run_scoped_workspace(run_id, status="active")
        self.store.add_event(
            run_id,
            "file_scope.workspace.resumed",
            "Filtered workspace resumed for another turn.",
            {"workspaceCwd": scoped_workspace["workspaceCwd"]},
        )
        self._start(run_id, scoped_workspace)  # type: ignore[arg-type]

    def _start(self, run_id: str, scoped_workspace: ScopedWorkspace | None = None) -> None:
        run = self.store.get_run(run_id)
        engine: AgentEngine = run["engine"]  # type: ignore[assignment]
        detection = detect_cli(engine)
        self.store.set_run_status(run_id, "preflighting", "Checking local Codex capabilities.")
        if engine != "codex":
            self.store.set_run_status(run_id, "blocked", "Claude is future adapter work. v1 execution is Codex-first.")
            self.store.write_manifest(run_id, ["Claude is future adapter work. v1 execution is Codex-first."])
            return
        if detection.get("supportsAppServer"):
            threading.Thread(target=lambda: asyncio.run(self._start_app_server(run_id, scoped_workspace)), daemon=True).start()
            return
        if detection.get("supportsNonInteractive"):
            self.store.add_event(run_id, "run.degraded", "Codex app-server unavailable; falling back to codex exec --json.", detection, source="local_agent_panel")
            self._start_exec_fallback(run_id, detection, scoped_workspace)
            return
        blocker = detection.get("appServerError") or detection.get("error") or "Codex app-server and exec are unavailable."
        self.store.set_run_status(run_id, "blocked", blocker)
        self.store.write_manifest(run_id, [blocker])

    async def _start_app_server(self, run_id: str, existing_scoped_workspace: ScopedWorkspace | None = None) -> None:
        run = self.store.get_run(run_id)
        scoped_workspace: ScopedWorkspace | None = existing_scoped_workspace
        if scoped_workspace is None:
            try:
                scoped_workspace = self._prepare_scoped_workspace(run_id, run)
            except ValueError as exc:
                self.store.set_run_status(run_id, "blocked", str(exc))
                self.store.write_manifest(run_id, [str(exc)])
                self.store.write_diagnostics(run_id)
                return

        execution_cwd = scoped_workspace["workspaceCwd"] if scoped_workspace else run["cwd"]
        adapter = CodexAppServerAdapter(self.store, run_id, cwd=execution_cwd)
        self._adapters[run_id] = adapter
        self._loops[run_id] = asyncio.get_running_loop()
        try:
            self.store.set_run_status(run_id, "preflighting", "Starting Codex app-server.")
            await adapter.start()
            await adapter.initialize()
            config = await adapter.config_read()
            requirements = await adapter.config_requirements_read()
            self.store.add_event(run_id, "codex.config.resolved", "Resolved effective Codex config.", {"config": config, "requirements": requirements}, source="codex.app_server")
            thread_id = await adapter.start_thread(execution_cwd, model=run.get("model"), permissions=run.get("permissions"))
            turn_id = await adapter.start_turn(
                thread_id,
                run["request"],
                execution_cwd,
                run.get("sourceFiles", []),
                model=run.get("model"),
                reasoning_effort=run.get("reasoningEffort"),
            )
            self.store.set_run_status(run_id, "running", "Codex app-server turn started.")

            async for event in adapter.events():
                if event["type"] == "turn.completed":
                    if scoped_workspace:
                        self._finalize_scoped_workspace_after_turn(run_id, scoped_workspace)
                    self.store.set_run_status(run_id, "ready", "Codex turn completed.")
                    self.store.write_manifest(run_id, [])
                    self.store.write_diagnostics(run_id, {"effectiveConfig": config, "configRequirements": requirements, "scopedWorkspace": self.store.get_run(run_id).get("scopedWorkspace")})
                    break
                if event["type"] == "turn.failed":
                    self.store.set_run_status(run_id, "failed", "Codex turn failed.")
                    self.store.write_manifest(run_id, ["Codex turn failed."])
                    self.store.write_diagnostics(run_id)
                    break
                if event["type"] == "turn.interrupted":
                    self.store.set_run_status(run_id, "interrupted", "Codex turn interrupted.")
                    self.store.write_manifest(run_id, ["Codex turn interrupted."])
                    self.store.write_diagnostics(run_id)
                    break
        except Exception as exc:
            self.store.set_run_status(run_id, "failed", str(exc))
            self.store.write_manifest(run_id, [str(exc)])
            self.store.write_diagnostics(run_id)
        finally:
            self._adapters.pop(run_id, None)
            self._loops.pop(run_id, None)
            await adapter.close()

    def approve(self, approval_id: str, decision: str) -> dict:
        record = self.store.resolve_approval(approval_id, decision)
        run_id = record["runId"]
        adapter = self._adapters.get(run_id)
        loop = self._loops.get(run_id)
        if adapter and loop:
            future = asyncio.run_coroutine_threadsafe(adapter.respond_to_approval(record.get("payload", {}), decision), loop)
            try:
                future.result(timeout=10)
                self.store.add_event(run_id, "approval.sent", f"Approval {decision} sent to Codex.", {"approvalId": approval_id})
                if self.store.get_run(run_id)["status"] == "waiting_for_approval":
                    self.store.set_run_status(run_id, "running", "Approval decision sent to Codex.")
            except Exception as exc:
                self.store.add_event(run_id, "approval.send_failed", str(exc), {"approvalId": approval_id})
        return record

    def _start_exec_fallback(self, run_id: str, detection: dict, existing_scoped_workspace: ScopedWorkspace | None = None) -> None:
        run = self.store.get_run(run_id)
        scoped_workspace = existing_scoped_workspace
        if scoped_workspace is None:
            try:
                scoped_workspace = self._prepare_scoped_workspace(run_id, run)
            except ValueError as exc:
                self.store.set_run_status(run_id, "blocked", str(exc))
                self.store.write_manifest(run_id, [str(exc)])
                self.store.write_diagnostics(run_id)
                return

        execution_cwd = scoped_workspace["workspaceCwd"] if scoped_workspace else run["cwd"]
        engine: AgentEngine = run["engine"]  # type: ignore[assignment]
        prompt = _prompt_for_run(run)
        argv = command_for_prompt(
            engine,
            prompt,
            str(uuid.uuid4()),
            model=run.get("model"),
            reasoning_effort=run.get("reasoningEffort"),
            permissions=run.get("permissions"),
        )
        self.store.set_run_status(run_id, "running", f"Started {engine}.")
        transcript_path = Path(run["outputs"][0]["path"])
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        transcript = transcript_path.open("w", encoding="utf-8")
        process = subprocess.Popen(
            argv,
            cwd=execution_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            env=_safe_env(),
        )
        self._processes[run_id] = process
        self.store.record_process(run_id, process.pid or -1, "codex.exec", argv)

        def pump() -> None:
            assert process.stdout is not None
            redactor = Redactor()
            with transcript:
                for line in process.stdout:
                    transcript.write(line)
                    transcript.flush()
                    raw_ref = self.store.append_raw(run_id, "codex.exec.raw.jsonl", line.rstrip("\n"), redactor)
                    self.store.add_normalized_event(normalize_exec_json_line(line, run_id, raw_ref))
            code = process.wait()
            self._processes.pop(run_id, None)
            self.store.finish_process(run_id, "exited", code)
            if self.store.get_run(run_id)["status"] == "cancelled":
                return
            if code == 0:
                if scoped_workspace:
                    try:
                        self._finalize_scoped_workspace_after_turn(run_id, scoped_workspace)
                    except ValueError as exc:
                        self.store.set_run_status(run_id, "failed", str(exc))
                        self.store.write_manifest(run_id, [str(exc)])
                        self.store.write_diagnostics(run_id)
                        return
                self.store.set_run_status(run_id, "ready", "Process exited 0 and transcript was captured.")
                self.store.write_manifest(run_id, [])
                self.store.write_diagnostics(run_id, {"scopedWorkspace": self.store.get_run(run_id).get("scopedWorkspace")})
            else:
                message = f"exit_code={code}"
                self.store.set_run_status(run_id, "failed", message)
                self.store.write_manifest(run_id, [message])
                self.store.write_diagnostics(run_id)

        threading.Thread(target=pump, daemon=True).start()

    def _prepare_scoped_workspace(self, run_id: str, run: dict) -> ScopedWorkspace | None:
        scoped_workspace = prepare_scoped_workspace(
            run["cwd"],
            self.store.root / "runs" / run_id,
            run.get("fileScope"),
        )
        if scoped_workspace:
            self.store.set_run_scoped_workspace(run_id, dict(scoped_workspace))
            self.store.add_event(
                run_id,
                "file_scope.workspace.created",
                "Filtered workspace created.",
                {
                    "workspaceCwd": scoped_workspace["workspaceCwd"],
                    "allowedCount": len(scoped_workspace["allowedPaths"]),
                    "copyMode": scoped_workspace["copyMode"],
                },
            )
        return scoped_workspace

    def _finalize_scoped_workspace_after_turn(self, run_id: str, scoped_workspace: ScopedWorkspace) -> None:
        diff = diff_scoped_workspace(scoped_workspace)
        has_changes = any(diff[key] for key in ("changed", "deleted", "created"))
        if not has_changes:
            discard_scoped_workspace(scoped_workspace)
            self.store.update_run_scoped_workspace(run_id, status="discarded", lastDiff=diff)
            self.store.add_event(
                run_id,
                "file_scope.workspace.cleaned",
                "Filtered workspace had no changes and was deleted.",
                diff,
            )
            return

        self.store.update_run_scoped_workspace(run_id, status="ready_to_merge", lastDiff=diff)
        self.store.add_event(
            run_id,
            "file_scope.workspace.ready_to_merge",
            "Filtered workspace is ready to merge.",
            diff,
        )

    def stop(self, run_id: str) -> None:
        process = self._processes.get(run_id)
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.store.set_run_status(run_id, "cancelled", "Run cancelled by user.")
        self.store.write_manifest(run_id, ["Run cancelled by user."])


def _prompt_for_run(run: dict) -> str:
    files = "\n".join(
        f"- {source['originalName']}: {source['storedPath']} sha256={source['sha256']}"
        for source in run.get("sourceFiles", [])
    )
    return f"{run['request']}\n\nAttached local source files:\n{files or '(none)'}"


def _safe_env() -> dict[str, str]:
    allowed = {"PATH", "HOME", "USER", "SHELL", "TMPDIR", "LANG", "LC_ALL", "TERM", "CLAUDE_CONFIG_DIR", "CODEX_HOME"}
    return {key: value for key, value in os.environ.items() if key in allowed}
