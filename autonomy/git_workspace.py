import os
import subprocess
from pathlib import Path

from .service.runtime_config import load_runtime_config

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
        "branch": "master",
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

    git("fetch", "--prune", "origin", "master", cwd=chatwrap)
    git("fetch", "--prune", "upstream", "master", cwd=chatwrap)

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
