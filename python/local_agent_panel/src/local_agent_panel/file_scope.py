from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, TypedDict


EXCLUDED_DIRECTORY_NAMES = {
    ".cache",
    ".agent-panel",
    ".git",
    ".venv",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "out",
    "target",
    "third_party",
    "vendor",
}


class ScopedWorkspace(TypedDict):
    originalCwd: str
    workspaceCwd: str
    allowedPaths: list[str]
    excludePaths: list[str]
    copyMode: str
    allowNewFiles: bool
    beforeHashes: dict[str, str]
    status: str


class ScopedWorkspaceConflict(ValueError):
    def __init__(self, conflicts: list[str], diff: dict[str, list[str]]) -> None:
        super().__init__("scoped workspace merge conflict")
        self.conflicts = conflicts
        self.diff = diff


def prepare_scoped_workspace(cwd: str, run_dir: Path, file_scope: dict[str, Any] | None) -> ScopedWorkspace | None:
    if not file_scope:
        return None
    if file_scope.get("mode") != "filtered_copy":
        raise ValueError("unsupported file scope mode")

    original_cwd = Path(cwd).expanduser().resolve()
    workspace_cwd = run_dir / "scoped-workspace"
    if workspace_cwd.exists():
        shutil.rmtree(workspace_cwd)
    workspace_cwd.mkdir(parents=True)

    include_paths = _normalized_paths(file_scope.get("includePaths", []), field="includePaths")
    exclude_paths = set(_normalized_paths(file_scope.get("excludePaths", []), field="excludePaths"))
    copy_mode = str(file_scope.get("copyMode") or "")
    allow_new_files = bool(file_scope.get("allowNewFiles"))

    if copy_mode == "only_include":
        candidates = include_paths
    elif copy_mode == "all_except_exclude":
        candidates = _inventory(original_cwd)
    else:
        raise ValueError("unsupported file scope copyMode")

    allowed_paths = [path for path in _deduped(candidates) if path not in exclude_paths]
    before_hashes: dict[str, str] = {}
    for relative_path in allowed_paths:
        source = _safe_join(original_cwd, relative_path)
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"scoped file is not a regular file: {relative_path}")
        destination = _safe_join(workspace_cwd, relative_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        before_hashes[relative_path] = _sha256(source)

    return {
        "originalCwd": str(original_cwd),
        "workspaceCwd": str(workspace_cwd),
        "allowedPaths": allowed_paths,
        "excludePaths": sorted(exclude_paths),
        "copyMode": copy_mode,
        "allowNewFiles": allow_new_files,
        "beforeHashes": before_hashes,
        "status": "active",
    }


def diff_scoped_workspace(scoped: ScopedWorkspace) -> dict[str, list[str]]:
    original_cwd = Path(scoped["originalCwd"]).resolve()
    workspace_cwd = Path(scoped["workspaceCwd"]).resolve()
    if not workspace_cwd.is_dir():
        raise ValueError("scoped workspace is missing")
    allowed_paths = set(scoped["allowedPaths"])
    exclude_paths = set(scoped.get("excludePaths", []))
    before_hashes = scoped["beforeHashes"]
    allow_new_files = scoped["allowNewFiles"]
    workspace_paths = set(_inventory(workspace_cwd))
    changed: list[str] = []
    deleted: list[str] = []
    created: list[str] = []
    conflicts: list[str] = []

    for relative_path in sorted(allowed_paths):
        original = _safe_join(original_cwd, relative_path)
        scoped_file = _safe_join(workspace_cwd, relative_path)
        if not scoped_file.exists():
            deleted.append(relative_path)
            if _current_hash(original) != before_hashes.get(relative_path):
                conflicts.append(relative_path)
            continue

        if not scoped_file.is_file() or scoped_file.is_symlink():
            raise ValueError(f"scoped output is not a regular file: {relative_path}")

        next_hash = _sha256(scoped_file)
        if next_hash != before_hashes.get(relative_path):
            changed.append(relative_path)
            if _current_hash(original) != before_hashes.get(relative_path):
                conflicts.append(relative_path)

    if allow_new_files:
        for relative_path in sorted(workspace_paths - allowed_paths - exclude_paths):
            scoped_file = _safe_join(workspace_cwd, relative_path)
            if not scoped_file.is_file() or scoped_file.is_symlink():
                continue
            created.append(relative_path)
            if _safe_join(original_cwd, relative_path).exists():
                conflicts.append(relative_path)

    return {"changed": changed, "deleted": deleted, "created": created, "conflicts": sorted(set(conflicts))}


def merge_scoped_workspace(scoped: ScopedWorkspace) -> dict[str, list[str]]:
    diff = diff_scoped_workspace(scoped)
    conflicts = diff.get("conflicts", [])
    if conflicts:
        raise ScopedWorkspaceConflict(conflicts, diff)

    original_cwd = Path(scoped["originalCwd"]).resolve()
    workspace_cwd = Path(scoped["workspaceCwd"]).resolve()

    for relative_path in diff["changed"]:
        scoped_file = _safe_join(workspace_cwd, relative_path)
        if not scoped_file.is_file() or scoped_file.is_symlink():
            raise ValueError(f"scoped output is not a regular file: {relative_path}")
        original = _safe_join(original_cwd, relative_path)
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(scoped_file, original)

    for relative_path in diff["deleted"]:
        original = _safe_join(original_cwd, relative_path)
        if original.exists():
            if not original.is_file() or original.is_symlink():
                raise ValueError(f"scoped output target is not a regular file: {relative_path}")
            original.unlink()

    for relative_path in diff["created"]:
        scoped_file = _safe_join(workspace_cwd, relative_path)
        if not scoped_file.is_file() or scoped_file.is_symlink():
            raise ValueError(f"scoped output is not a regular file: {relative_path}")
        original = _safe_join(original_cwd, relative_path)
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(scoped_file, original)

    discard_scoped_workspace(scoped)
    return diff


def discard_scoped_workspace(scoped: ScopedWorkspace) -> None:
    workspace_cwd = Path(scoped["workspaceCwd"]).resolve()
    if workspace_cwd.exists():
        shutil.rmtree(workspace_cwd)


def sync_scoped_workspace(scoped: ScopedWorkspace) -> dict[str, list[str]]:
    return merge_scoped_workspace(scoped)


def _normalized_paths(paths: Any, *, field: str) -> list[str]:
    if not isinstance(paths, list):
        raise ValueError(f"{field} must be a list")
    normalized: list[str] = []
    for value in paths:
        if not isinstance(value, str):
            raise ValueError(f"{field} must contain strings")
        normalized.append(_normalize_relative_path(value))
    return _deduped(normalized)


def _normalize_relative_path(path: str) -> str:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts = [part for part in path.split("/") if part and part != "."]
    if not parts or path.startswith("/") or ".." in parts:
        raise ValueError(f"invalid scoped path: {path}")
    return "/".join(parts)


def _safe_join(root: Path, relative_path: str) -> Path:
    target = (root / relative_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"scoped path escapes root: {relative_path}") from exc
    return target


def _inventory(root: Path) -> list[str]:
    files: list[str] = []
    for current_root, directory_names, file_names in os.walk(root):
        current = Path(current_root)
        directory_names[:] = [
            name for name in directory_names
            if not _should_exclude_directory(name) and not (current / name).is_symlink()
        ]
        for file_name in file_names:
            path = current / file_name
            if path.is_symlink() or not path.is_file():
                continue
            relative_path = path.relative_to(root).as_posix()
            if any(_should_exclude_directory(part) for part in relative_path.split("/")[:-1]):
                continue
            files.append(relative_path)
    return sorted(files)


def _should_exclude_directory(name: str) -> bool:
    return name in EXCLUDED_DIRECTORY_NAMES or name.startswith("bazel-")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _current_hash(path: Path) -> str | None:
    if not path.exists() or not path.is_file() or path.is_symlink():
        return None
    return _sha256(path)


def _deduped(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result
