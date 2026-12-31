import os
import subprocess
from pathlib import Path
import contextlib
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass
from typing import Iterator

from .service.runtime_config import load_runtime_config

WORKTREE_TIMEOUT_SECONDS = 45

FORK_URL = "https://github.com/aiarachne/arachne.git"
UPSTREAM_URL = "https://github.com/jrising/arachne.git"

CHATWRAP_FORK_URL = "https://github.com/aiarachne/chatwrap.git"
CHATWRAP_UPSTREAM_URL = "https://github.com/jrising/chatwrap.git"
CHATWRAP_PATH = "chatwrap"

TARGETS = {
    "autonomy": {
        "repository": "aiarachne/arachne",
        "remote": "origin",
        "branch": "master",
    },
    "service": {
        "repository": "jrising/arachne",
        "remote": "upstream",
        "branch": "master",
    },
    "chatwrap": {
        "repository": "aiarachne/chatwrap",
        "remote": "origin",
        "branch": "main",
    },
}

class GitWorkspaceError(RuntimeError):
    pass


def git(*args: str, cwd: Path) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(cwd)),
        "GIT_TERMINAL_PROMPT": "0",
    }

    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=180,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()[-4_000:]
        raise GitWorkspaceError(
            "Git workspace command failed: git {}\n{}"
            .format(" ".join(args), stderr or "(no Git stderr)")
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise GitWorkspaceError(
            "Git workspace command timed out: git {}"
            .format(" ".join(args))
        ) from exc

    return result.stdout.strip()


def ensure_agent_repo() -> Path:
    config = load_runtime_config()
    repo = config.layer3_repo
    repo.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    if not (repo / ".git").is_dir():
        git("clone", "--origin", "origin", FORK_URL, str(repo), cwd=repo.parent)

    git("remote", "set-url", "origin", FORK_URL, cwd=repo)

    remotes = set(git("remote", cwd=repo).splitlines())
    if "upstream" not in remotes:
        git("remote", "add", "upstream", UPSTREAM_URL, cwd=repo)
    else:
        git("remote", "set-url", "upstream", UPSTREAM_URL, cwd=repo)

    git("fetch", "--prune", "origin", "master", cwd=repo)
    git("fetch", "--prune", "upstream", "master", cwd=repo)
    return repo


def ensure_chatwrap_repo(parent_repo: Path) -> Path:
    """
    Initialize the chatwrap submodule inside the separate Layer-3 target
    workspace and fetch the fixed protected remotes.

    This workspace is not Layer 3's live cwd. It is used only to determine
    the base SHA to bind into a chatwrap proposal. Layer 2 independently
    validates that SHA and applies the patch in its own protected worktree.
    """
    chatwrap = parent_repo / "chatwrap"

    # Initialize precisely the declared submodule at the parent workspace's
    # gitlink. This is just enough to establish its local Git metadata.
    git(
        "-c", "protocol.file.allow=never",
        "submodule", "update", "--init", "--checkout", "--", "chatwrap",
        cwd=parent_repo,
    )

    if not chatwrap.is_dir():
        raise RuntimeError("chatwrap submodule was not initialized.")

    # The submodule's .git is normally a gitfile, rather than a directory.
    if not (chatwrap / ".git").exists():
        raise RuntimeError("chatwrap submodule has no Git metadata.")

    # Reset mutable remote configuration to fixed, protected identities.
    git("remote", "set-url", "origin", CHATWRAP_FORK_URL, cwd=chatwrap)

    remotes = set(git("remote", cwd=chatwrap).splitlines())
    if "upstream" not in remotes:
        git("remote", "add", "upstream", CHATWRAP_UPSTREAM_URL, cwd=chatwrap)
    else:
        git("remote", "set-url", "upstream", CHATWRAP_UPSTREAM_URL, cwd=chatwrap)

    git("fetch", "--prune", "origin", "main", cwd=chatwrap)
    git("fetch", "--prune", "upstream", "main", cwd=chatwrap)

    return chatwrap

def patch_target_status() -> dict:
    workspace = ensure_agent_repo()
    chatwrap_workspace = ensure_chatwrap_repo(workspace)

    result = {}
    for target, policy in TARGETS.items():
        target_repo = (
            chatwrap_workspace if target == "chatwrap" else workspace
        )
        base_ref = f"{policy['remote']}/{policy['branch']}"
        result[target] = {
            "repository": policy["repository"],
            "base_branch": policy["branch"],
            "base_ref": base_ref,
            "base_sha": git("rev-parse", base_ref, cwd=target_repo),
        }
    return result

def _run_git(args: list[str], *, cwd: Path, timeout: int = WORKTREE_TIMEOUT_SECONDS) -> str:
    """Run a fixed Git command with no user-controlled shell."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),  # Do not load a user's global Git config.
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    try:
        completed = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            env=env,
            text=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or ""
        raise GitWorkspaceError(
            f"Git command failed: git {' '.join(args)}: {detail[-4000:]}"
        ) from exc
    return completed.stdout


@dataclass(frozen=True)
class TemporaryTargetWorktree:
    target: str
    base_sha: str
    source_repo: Path
    path: Path


def target_repo_for(target: str) -> Path:
    """Return the persistent repository from which a detached worktree is made."""
    if target not in TARGETS:
        raise GitWorkspaceError(f"Unknown patch target: {target}")

    parent = ensure_agent_repo()
    return ensure_chatwrap_repo(parent) if target == "chatwrap" else parent


@contextlib.contextmanager
def temporary_target_worktree(
    *,
    target: str,
    base_sha: str,
    task_id: str,
) -> Iterator[TemporaryTargetWorktree]:
    """
    Create an isolated detached worktree at exactly base_sha.

    Git necessarily creates temporary administrative worktree metadata in the
    source repository's common Git directory. `worktree remove --force` removes
    it again; no branch, checkout, commit, remote, or source file is modified.
    """
    source_repo = target_repo_for(target)

    actual_sha = _run_git(["rev-parse", f"{base_sha}^{{commit}}"], cwd=source_repo).strip()
    if actual_sha != base_sha:
        raise GitWorkspaceError("base_sha must resolve to one exact commit SHA.")

    config = load_runtime_config()
    root = config.layer3_home / "worktrees"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)

    safe_task_id = "".join(
        c if c.isalnum() or c in {"-", "_"} else "_"
        for c in task_id
    )[:80] or "task"
    path = root / f"{safe_task_id}-{secrets.token_hex(8)}"

    try:
        _run_git(
            ["worktree", "add", "--detach", "--force", str(path), base_sha],
            cwd=source_repo,
        )
        os.chmod(path, 0o700)

        head = _run_git(["rev-parse", "HEAD"], cwd=path).strip()
        if head != base_sha:
            raise GitWorkspaceError(
                f"Detached worktree HEAD mismatch: expected {base_sha}, got {head}"
            )

        yield TemporaryTargetWorktree(
            target=target,
            base_sha=base_sha,
            source_repo=source_repo,
            path=path,
        )
    finally:
        # `remove` is preferred because it cleans common-dir worktree metadata.
        try:
            if path.exists():
                _run_git(["worktree", "remove", "--force", str(path)], cwd=source_repo)
        finally:
            # Defensive cleanup if Git itself failed partway through creation/removal.
            shutil.rmtree(path, ignore_errors=True)
            _run_git(["worktree", "prune"], cwd=source_repo)
