#!/usr/bin/env python3
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from service.runtime_config import load_runtime_config
from service.superego import PATCH_TARGETS


def run(*args, cwd=None):
    return subprocess.run(
        args, cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def main(target: str) -> None:
    config = load_runtime_config()
    policy = PATCH_TARGETS[target]

    run("git", "fetch", "--prune", policy["git_base_remote"],
        cwd=config.repo_root)

    base_ref = f'{policy["git_base_remote"]}/{policy["base_branch"]}'
    base_sha = run(
        "git", "rev-parse", base_ref, cwd=config.repo_root
    ).stdout.strip()

    root = config.layer3_state / "task-worktrees"
    root.mkdir(parents=True, exist_ok=True)
    worktree = Path(tempfile.mkdtemp(dir=root)) / "repo"

    run(
        "git", "worktree", "add", "--detach", str(worktree), base_sha,
        cwd=config.repo_root,
    )

    print(json.dumps({
        "target": target,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "worktree": str(worktree),
    }))


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PATCH_TARGETS:
        raise SystemExit("Usage: prepare_patch_worktree.py autonomy|service")
    main(sys.argv[1])
