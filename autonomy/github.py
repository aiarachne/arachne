"""Local Git and GitHub pull-request helpers for Layer 3."""

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

ALLOWED_REPOSITORY = "aiarachne/arachne"
ALLOWED_BASE = "autonomous"

TEST_PROFILES = {
    "python": ["python3", "-m", "unittest", "discover", "-s", "tests"],
    "none": None,
}


def _run(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
    )
    return result.stdout.strip()


def _safe_branch_name(task_id: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", task_id.lower()).strip("-")
    return "autonomy/{}".format(value[:48] or "task")


def _safe_files(repo: Path, files: List[str]) -> List[str]:
    if not files:
        raise ValueError("A PR must name at least one changed file.")

    safe = []
    repo_root = repo.resolve()
    for filename in files:
        if not isinstance(filename, str) or not filename:
            raise ValueError("Invalid PR filename.")
        candidate = (repo_root / filename).resolve()
        if repo_root not in candidate.parents:
            raise ValueError("PR file escapes repository.")
        if ".git" in candidate.relative_to(repo_root).parts:
            raise ValueError("PR file may not be inside .git.")
        safe.append(str(candidate.relative_to(repo_root)))
    return safe


def create_commit_and_push(
    repo: Path,
    task_id: str,
    summary: str,
    files: List[str],
    test_profile: str,
) -> str:
    if test_profile not in TEST_PROFILES:
        raise ValueError("Unknown fixed test profile.")

    safe_files = _safe_files(repo, files)
    branch = _safe_branch_name(task_id)

    _run(repo, "checkout", ALLOWED_BASE)
    _run(repo, "pull", "--ff-only", "origin", ALLOWED_BASE)
    _run(repo, "checkout", "-B", branch)
    _run(repo, "add", "--", *safe_files)

    staged = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached", "--quiet"],
        timeout=30,
    )
    if staged.returncode == 0:
        raise ValueError("No staged changes; refusing an empty commit.")
    if staged.returncode != 1:
        raise RuntimeError("Could not determine staged Git changes.")

    command = TEST_PROFILES[test_profile]
    if command is not None:
        subprocess.run(command, cwd=str(repo), check=True, timeout=180)

    _run(repo, "commit", "-m", "autonomy: {} — {}".format(task_id, summary))
    _run(repo, "push", "--force-with-lease", "origin", branch)
    return branch


def create_pull_request(branch: str, title: str, body: str) -> Dict[str, Any]:
    token = os.environ.get("AUTONOMY_GITHUB_TOKEN")
    if not token:
        raise RuntimeError("AUTONOMY_GITHUB_TOKEN is unavailable.")

    payload = json.dumps({
        "title": title,
        "head": branch,
        "base": ALLOWED_BASE,
        "body": body,
    }).encode("utf-8")

    request = urllib.request.Request(
        "https://api.github.com/repos/{}/pulls".format(ALLOWED_REPOSITORY),
        data=payload,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer {}".format(token),
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("GitHub PR creation failed (HTTP {}).".format(exc.code))
    except OSError as exc:
        raise RuntimeError("GitHub PR creation failed.") from exc

    return {"kind": "pull_request", "number": result["number"],
            "url": result["html_url"], "branch": branch}
