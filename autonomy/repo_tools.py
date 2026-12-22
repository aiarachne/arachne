"""Bounded, read-only repository tools for Layer 3."""

from __future__ import annotations

import ast, os, subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

MAX_DIR_ENTRIES = 100
MAX_READ_LINES = 400
MAX_READ_CHARS = 80_000
MAX_FILE_BYTES = 256_000
MAX_FILES = 500

DENY_DIRS = {
    ".git", ".venv", "venv", "env", "__pycache__", "node_modules",
    ".mypy_cache", ".pytest_cache", "dist", "build",
}
DENY_FILENAMES = {
    ".env", "secrets.env", "credentials.json", "token.json",
}
DENY_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}

SKIP_DIRS = {
    ".git", ".venv", "venv", "env", "__pycache__", "node_modules",
    ".mypy_cache", ".pytest_cache", "dist", "build", "logs", "venv2024", "venv2026"
}

SKIP_FILENAMES = {
    ".env", "secrets.env", "credentials.json", "token.json",
}

INTERESTING_TOP_LEVEL = {
    "README.md", "README.rst", "pyproject.toml", "setup.py",
    "requirements.txt", "docker-compose.yml", "Dockerfile",
}


class RepoToolError(ValueError):
    pass


def _safe_path(repo: Path, relative_path: str) -> Path:
    if not isinstance(relative_path, str) or not relative_path:
        raise RepoToolError("Path must be a nonempty repository-relative string.")

    candidate = repo / relative_path
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(repo.resolve())
    except ValueError as exc:
        raise RepoToolError("Path escapes repository.") from exc

    relative = resolved.relative_to(repo.resolve())
    if any(part in DENY_DIRS for part in relative.parts):
        raise RepoToolError("Path is in a denied directory.")
    if resolved.name in DENY_FILENAMES or resolved.suffix.lower() in DENY_SUFFIXES:
        raise RepoToolError("Path is denied.")

    return resolved


def list_dir(repo: Path, path: str = ".", max_entries: int = MAX_DIR_ENTRIES) -> dict[str, Any]:
    target = _safe_path(repo, path)
    if not target.is_dir() or target.is_symlink():
        raise RepoToolError("Requested path is not a permitted directory.")

    max_entries = min(max(1, int(max_entries)), MAX_DIR_ENTRIES)
    entries = []
    all_entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))

    for item in all_entries:
        if item.name in DENY_DIRS or item.name in DENY_FILENAMES:
            continue
        if item.is_symlink():
            continue
        try:
            relative = str(item.relative_to(repo))
            entries.append({
                "path": relative,
                "type": "directory" if item.is_dir() else "file",
                "size_bytes": item.stat().st_size if item.is_file() else None,
            })
        except OSError:
            continue
        if len(entries) >= max_entries:
            break

    return {
        "path": str(target.relative_to(repo)),
        "entries": entries,
        "truncated": len(all_entries) > len(entries),
    }

def safe_repo_inventory(repo: Path, path: str = ".") -> Dict[str, Any]:
    target = _safe_path(repo, path)

    files = []
    top_level_documents = {}

    for path in sorted(target.rglob("*")):
        try:
            relative = path.relative_to(target)
        except ValueError:
            continue

        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if path.name in SKIP_FILENAMES or path.name.endswith((".pem", ".key")):
            continue
        if not path.is_file():
            continue

        if len(files) < MAX_FILES:
            files.append(str(relative))

        if len(relative.parts) == 1 and path.name in INTERESTING_TOP_LEVEL:
            try:
                top_level_documents[path.name] = path.read_text(
                    "utf-8", errors="replace"
                )[:MAX_READ_CHARS]
            except OSError:
                pass

    return {
        "repo_name": target.name,
        "file_count_observed": len(files),
        "files_truncated_at": MAX_FILES,
        "files": files,
        "top_level_documents": top_level_documents,
        "git": git_summary(target),
    }

def git_summary(repo: Path) -> Dict[str, str]:
    def run(*args: str) -> str:
        try:
            return subprocess.check_output(
                ["git", "-C", str(repo), *args],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            ).strip()
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return ""

    return {
        "branch": run("branch", "--show-current"),
        "status": run("status", "--short"),
        "recent_commits": run("log", "--oneline", "-5"),
    }


def read_file(
    repo: Path,
    path: str,
    start_line: int = 1,
    end_line: int = MAX_READ_LINES,
) -> dict[str, Any]:
    target = _safe_path(repo, path)
    if not target.is_file() or target.is_symlink():
        raise RepoToolError("Requested path is not a permitted regular file.")

    try:
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            raise RepoToolError("File exceeds read-size limit.")

        raw = target.read_bytes()
    except OSError as exc:
        raise RepoToolError("Unable to read file.") from exc

    if b"\x00" in raw:
        raise RepoToolError("Binary files cannot be read.")

    start_line = max(1, int(start_line))
    end_line = min(int(end_line), start_line + MAX_READ_LINES - 1)
    if end_line < start_line:
        raise RepoToolError("Invalid line range.")

    lines = raw.decode("utf-8", errors="replace").splitlines()
    selected = lines[start_line - 1:end_line]

    numbered = "\n".join(
        f"{number:>6}: {line}"
        for number, line in enumerate(selected, start=start_line)
    )
    content = numbered[:MAX_READ_CHARS]

    return {
        "path": str(target.relative_to(repo)),
        "start_line": start_line,
        "end_line": min(end_line, len(lines)),
        "total_lines": len(lines),
        "content": content,
        "truncated": len(numbered) > len(content),
    }


def search(repo: Path, query: str, path: str = ".") -> dict[str, Any]:
    """Small deterministic textual search; deliberately not shell-based."""
    if not isinstance(query, str) or not query or len(query) > 200:
        raise RepoToolError("Query must be a nonempty string of at most 200 characters.")

    root = _safe_path(repo, path)
    if not root.is_dir():
        raise RepoToolError("Search path must be a directory.")

    matches = []
    for candidate in sorted(root.rglob("*")):
        try:
            relative = candidate.relative_to(repo)
        except ValueError:
            continue
        if any(part in DENY_DIRS for part in relative.parts):
            continue
        if not candidate.is_file() or candidate.is_symlink():
            continue

        try:
            if candidate.stat().st_size > MAX_FILE_BYTES:
                continue
            raw = candidate.read_bytes()
            if b"\x00" in raw:
                continue
            for line_number, line in enumerate(
                raw.decode("utf-8", errors="replace").splitlines(), start=1
            ):
                if query.lower() in line.lower():
                    matches.append({
                        "path": str(relative),
                        "line": line_number,
                        "text": line[:500],
                    })
                    if len(matches) >= 50:
                        return {"query": query, "matches": matches, "truncated": True}
        except OSError:
            continue

    return {"query": query, "matches": matches, "truncated": False}


def build_module_map(repo: Path, max_files: int = 100, max_chars: int = 6000) -> str:
    """Generate a lightweight AST-based summary of repository Python modules and key entry points."""
    lines = []
    files_found = 0

    for path in sorted(repo.rglob("*.py")):
        try:
            relative = path.relative_to(repo)
        except ValueError:
            continue

        if any(part in SKIP_DIRS or part in DENY_DIRS for part in relative.parts):
            continue
        if relative.name in SKIP_FILENAMES or relative.name in DENY_FILENAMES:
            continue
        if not path.is_file() or path.is_symlink():
            continue

        files_found += 1
        if files_found > max_files:
            lines.append("... (module map truncated due to file count limit)")
            break

        rel_str = str(relative)
        try:
            source = path.read_text("utf-8", errors="replace")
            tree = ast.parse(source, filename=rel_str)
        except Exception:
            lines.append(f"- **{rel_str}**: (unparseable)")
            continue

        classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        functions = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]

        docstring = ast.get_docstring(tree)
        doc_first_line = docstring.splitlines()[0] if docstring else ""

        summary_parts = []
        if doc_first_line:
            summary_parts.append(f"_{doc_first_line[:80]}_")
