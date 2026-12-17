import os
import subprocess
from pathlib import Path

from .service.runtime_config import load_runtime_config

FORK_URL = "https://github.com/aiarachne/arachne.git"
UPSTREAM_URL = "https://github.com/jrising/arachne.git"

TARGETS = {
    "autonomy": {
        "repository": "aiarache/arachne",
        "remote": "origin",
        "branch": "master",
    },
    "service": {
        "repository": "jrising/arachne",
        "remote": "upstream",
        "branch": "master",
    },
}


def git(*args: str, cwd: Path) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(cwd)),
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return result.stdout.strip()


def ensure_agent_repo() -> Path:
    """Create/update Layer 3's unprivileged source clone."""
    config = load_runtime_config()
    repo = config.layer3_repo
    repo.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    if not (repo / ".git").is_dir():
        git("clone", "--origin", "origin", FORK_URL, str(repo), cwd=repo.parent)

    # Reset these deterministic remotes in case a prior task changed them.
    git("remote", "set-url", "origin", FORK_URL, cwd=repo)

    remotes = set(git("remote", cwd=repo).splitlines())
    if "upstream" not in remotes:
        git("remote", "add", "upstream", UPSTREAM_URL, cwd=repo)
    else:
        git("remote", "set-url", "upstream", UPSTREAM_URL, cwd=repo)

    git("fetch", "--prune", "origin", "master", cwd=repo)
    git("fetch", "--prune", "upstream", "master", cwd=repo)
    return repo


def patch_target_status() -> dict:
    """Return the exact remote base commits to use in patch proposals."""
    repo = ensure_agent_repo()
    result = {}

    for target, policy in TARGETS.items():
        base_ref = f"{policy['remote']}/{policy['branch']}"
        result[target] = {
            "repository": policy["repository"],
            "base_branch": policy["branch"],
            "base_ref": base_ref,
            "base_sha": git("rev-parse", base_ref, cwd=repo),
        }

    return result
