import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .git_workspace import GitWorkspaceError, TemporaryTargetWorktree, _run_git


class WorkspaceToolError(ValueError):
    pass


MAX_FILE_BYTES = 100_000
MAX_PATCH_BYTES = 200_000
MAX_CHANGED_FILES = 12
MAX_CHANGED_LINES = 2_000


def _safe_path(workspace: TemporaryTargetWorktree, raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path:
        raise WorkspaceToolError("A nonempty relative path is required.")
    if "\\" in raw_path:
        raise WorkspaceToolError("Backslash paths are not permitted.")

    relative = Path(raw_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise WorkspaceToolError("Path traversal or absolute paths are not permitted.")
    if ".git" in relative.parts or relative.name.startswith(".env"):
        raise WorkspaceToolError("Sensitive Git/environment paths are not permitted.")

    root = workspace.path.resolve()
    candidate = (root / relative).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise WorkspaceToolError("Path escapes the worktree.") from exc

    # Existing symlinks are never traversed by Layer 3 tools.
    current = root
    for part in relative.parts:
        current = current / part
        if current.exists() and current.is_symlink():
            raise WorkspaceToolError("Symlink paths are not permitted.")

    return candidate


def read_file(workspace: TemporaryTargetWorktree, path: str,
              start_line: int = 1, end_line: int = 300) -> dict[str, Any]:
    file_path = _safe_path(workspace, path)
    if not file_path.is_file() or file_path.is_symlink():
        raise WorkspaceToolError("Path is not an ordinary readable file.")
    if file_path.stat().st_size > MAX_FILE_BYTES:
        raise WorkspaceToolError("File exceeds read size limit.")
    if start_line < 1 or end_line < start_line or end_line - start_line > 500:
        raise WorkspaceToolError("Invalid line range.")

    lines = file_path.read_text(encoding="utf-8").splitlines()
    return {
        "path": path,
        "start_line": start_line,
        "end_line": min(end_line, len(lines)),
        "content": "\n".join(lines[start_line - 1:end_line]),
    }


def apply_edit(workspace: TemporaryTargetWorktree, path: str,
               old_text: str, new_text: str) -> dict[str, Any]:
    if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
        raise WorkspaceToolError("apply_edit requires nonempty old_text and string new_text.")

    file_path = _safe_path(workspace, path)
    if not file_path.is_file() or file_path.is_symlink():
        raise WorkspaceToolError("apply_edit requires an existing ordinary file.")
    if file_path.stat().st_size > MAX_FILE_BYTES:
        raise WorkspaceToolError("File exceeds edit size limit.")

    content = file_path.read_text(encoding="utf-8")
    occurrences = content.count(old_text)
    if occurrences != 1:
        raise WorkspaceToolError(
            f"old_text must occur exactly once; found {occurrences} occurrences."
        )

    revised = content.replace(old_text, new_text, 1)
    if len(revised.encode("utf-8")) > MAX_FILE_BYTES:
        raise WorkspaceToolError("Edited file exceeds size limit.")

    file_path.write_text(revised, encoding="utf-8")
    return {"path": path, "changed": True}


def show_diff(workspace: TemporaryTargetWorktree) -> dict[str, Any]:
    patch = _run_git(
        ["diff", "--no-ext-diff", "--binary", "--no-color", "--", "."],
        cwd=workspace.path,
    )
    return {"patch": patch, "bytes": len(patch.encode("utf-8"))}


def generate_validated_diff(workspace: TemporaryTargetWorktree) -> str:
    head = _run_git(["rev-parse", "HEAD"], cwd=workspace.path).strip()
    if head != workspace.base_sha:
        raise WorkspaceToolError("Worktree HEAD no longer matches protected base SHA.")

    status = _run_git(["status", "--porcelain=v1"], cwd=workspace.path)
    if not status.strip():
        raise WorkspaceToolError("Cannot finalize an empty diff.")

    changed = [line for line in status.splitlines() if line.strip()]
    if len(changed) > MAX_CHANGED_FILES:
        raise WorkspaceToolError("Too many changed files.")

    summary = _run_git(["diff", "--summary", "--no-ext-diff", "--", "."], cwd=workspace.path)
    if "120000" in summary:
        raise WorkspaceToolError("Symlink modifications are not permitted.")

    _run_git(["diff", "--check", "--no-ext-diff", "--", "."], cwd=workspace.path)
    patch = show_diff(workspace)["patch"]

    if not patch or len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise WorkspaceToolError("Patch is empty or exceeds size limit.")

    # Deterministic same-base applicability check in a fresh detached worktree.
    with __import__("tempfile").TemporaryDirectory(prefix="arachne-apply-") as temp:
        clean = Path(temp) / "clean"
        _run_git(
            ["worktree", "add", "--detach", "--force", str(clean), workspace.base_sha],
            cwd=workspace.source_repo,
        )
        try:
            proc = subprocess.run(
                ["git", "apply", "--check", "--whitespace=error-all", "-"],
                cwd=clean,
                input=patch,
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            if proc.returncode:
                raise WorkspaceToolError(
                    f"Patch does not apply cleanly: {proc.stderr[-4000:]}"
                )
        finally:
            _run_git(
                ["worktree", "remove", "--force", str(clean)],
                cwd=workspace.source_repo,
            )

    return patch
