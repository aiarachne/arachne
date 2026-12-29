import base64, re, hashlib, os
import subprocess
import tempfile
from pathlib import Path
from . import superego_github as github
from .runtime_config import load_runtime_config

CONFIG = load_runtime_config()
MIRROR_ROOT = CONFIG.git_mirror_root
WORKTREE_ROOT = CONFIG.git_worktree_root
MAX_PATCH_BYTES = 256 * 1024
MAX_CUMULATIVE_PATCH_BYTES = 256 * 1024

PATCH_TARGETS = {
    "autonomy": {
        "fork_repository": "aiarachne/arachne",
        "base_repository": "aiarachne/arachne",
        "base_branch": "master",
        "head_owner": "aiarachne",
        "git_base_remote": "origin",
        "pr_repositories": ["aiarachne/arachne"],
    },
    "service": {
        "fork_repository": "aiarachne/arachne",
        "base_repository": "jrising/arachne",
        "base_branch": "master",
        "head_owner": "aiarachne",
        "git_base_remote": "upstream",
        "pr_repositories": ["jrising/arachne"],
    },
    "chatwrap": {
        "fork_repository": "aiarachne/chatwrap",
        "upstream_repository": "jrising/chatwrap",
        "base_repository": "aiarachne/chatwrap",
        "base_branch": "main",
        "head_owner": "aiarachne",
        "git_base_remote": "origin",
        "required_matching_refs": (
            "refs/heads/main",
            "refs/remotes/upstream/main",
        ),
        "pr_repositories": [
            "aiarachne/chatwrap",
            "jrising/chatwrap",
        ],
    },
}


class MaterializationError(RuntimeError):
    pass

class InvalidPatchError(MaterializationError):
    """The supplied patch cannot cleanly apply to its claimed base."""

class StaleBaseError(MaterializationError):
    """The target branch no longer equals the proposal's claimed base."""

def _safe_git_apply_diagnostic(exc: Exception) -> str:
    # Do not return arbitrary Git/subprocess output to Layer 3.
    text = str(exc).lower()

    if "patch does not apply" in text:
        return "Patch context does not match the verified base revision."
    if "corrupt patch" in text or "malformed patch" in text:
        return "Patch is malformed."
    if "does not exist in index" in text:
        return "Patch refers to a file absent from the verified base revision."
    if "already exists in working directory" in text:
        return "Patch attempts to add a path already present in the verified base."
    return "Patch failed Git applicability validation: " + text

def _apply_patch_checked(worktree: Path, patch_path: Path) -> None:
    try:
        _git(
            "apply",
            "--index",
            "--whitespace=error",
            str(patch_path),
            cwd=worktree,
        )
        _git("diff", "--cached", "--check", cwd=worktree)
    except MaterializationError as exc:
        raise InvalidPatchError(
            _safe_git_apply_diagnostic(exc)
        ) from exc

def _run(args, *, cwd=None, env=None):
    safe_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/var/lib/arachne-kernel",
        "GIT_TERMINAL_PROMPT": "0",
        **(env or {}),
    }
    try:
        return subprocess.run(
            args, cwd=cwd, env=safe_env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=90, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise MaterializationError(exc.stderr[-4000:]) from exc
    except subprocess.TimeoutExpired as exc:
        raise MaterializationError("Protected Git operation timed out.") from exc


def _git_env() -> dict:
    token = github.TOKEN
    if not isinstance(token, str) or not token.strip():
        raise MaterializationError(
            "SUPEREGO_GITHUB_TOKEN is unavailable to the kernel service."
        )

    basic = base64.b64encode(
        f"x-access-token:{token.strip()}".encode("utf-8")
    ).decode("ascii")

    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _git(*args, cwd=None):
    return _run(
        ["git", "-c", "core.hooksPath=/dev/null",
         "-c", "protocol.file.allow=never", *args],
        cwd=cwd, env=_git_env(),
    )


def _mirror_path(policy: dict) -> Path:
    owner, name = policy["fork_repository"].split("/", 1)
    return MIRROR_ROOT / f"{owner}-{name}.git"


def ensure_mirror(policy: dict) -> Path:
    mirror = _mirror_path(policy)
    fork = policy["fork_repository"]

    if not mirror.exists():
        _git("clone", "--mirror", f"https://github.com/{fork}.git", str(mirror))
        if policy["git_base_remote"] == "upstream":
            upstream = (
                "jrising/chatwrap"
                if fork == "aiarachne/chatwrap"
                else "jrising/arachne"
            )
            _git("remote", "add", "upstream",
                 f"https://github.com/{upstream}.git", cwd=mirror)

    _git("fetch", "--prune", "origin", cwd=mirror)
    if policy["git_base_remote"] == "upstream":
        _git("fetch", "--prune", "upstream", cwd=mirror)
    return mirror


def _branch_name(proposal_id: str, patch_sha256: str) -> str:
    return "autonomy/proposal-%s-%s" % (
        proposal_id[:8], patch_sha256[:12]
    )

def get_cumulative_pr_diff(
    base_sha: str,
    head_sha: str,
) -> str:
    """Return the cumulative Git diff for a verified PR snapshot."""

    for sha in (base_sha, head_sha):
        if not isinstance(sha, str) or not re.fullmatch(
            r"[0-9a-f]{40}", sha
        ):
            raise MaterializationError(
                "Invalid commit SHA for PR diff."
            )

    mirror = ensure_mirror()

    for sha in (base_sha, head_sha):
        _git(
            "cat-file",
            "-e",
            f"{sha}^{{commit}}",
            cwd=mirror,
        )

    result = _git(
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--full-index",
        "--binary",
        f"{base_sha}...{head_sha}",
        "--",
        cwd=mirror,
    )

    patch = result.stdout

    if not patch:
        raise MaterializationError(
            "PR contains no cumulative changes."
        )

    if len(patch.encode("utf-8")) > MAX_CUMULATIVE_PATCH_BYTES:
        raise MaterializationError(
            "Cumulative PR diff exceeds protected size limit."
        )

    return patch


def validate_patch_against_base(proposal: dict) -> None:
    policy = PATCH_TARGETS[proposal["target"]]
    mirror = ensure_mirror(policy)
    for ref in policy.get("required_matching_refs", ()):
        sha = _git("rev-parse", ref, cwd=mirror).stdout.strip()
        if sha != actual_base:
            raise StaleBaseError(
                "Fork and upstream target branches differ; reconcile them before "
                "submitting a chatwrap proposal."
            )

    expected_ref = (
        f"refs/heads/{policy['base_branch']}"
        if policy["git_base_remote"] == "origin"
        else f"refs/remotes/{policy['git_base_remote']}/{policy['base_branch']}"
    )
    actual_base = _git("rev-parse", expected_ref, cwd=mirror).stdout.strip()

    if actual_base != proposal["base_sha"]:
        raise StaleBaseError(
            "The target branch changed after this patch was generated."
        )

    WORKTREE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(WORKTREE_ROOT)) as tmp:
        worktree = Path(tmp) / "repo"
        patch_path = Path(tmp) / ".arachne-approved.patch"
        patch_path.write_text(proposal["patch"], encoding="utf-8")

        _git("worktree", "add", "--detach", str(worktree), actual_base, cwd=mirror)
        try:
            _apply_patch_checked(worktree, patch_path)
        finally:
            _git("worktree", "remove", "--force", str(worktree), cwd=mirror)


def materialize_and_open_pr(proposal: dict, policy: dict) -> dict:
    patch = proposal["patch"]
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise MaterializationError("Patch exceeds protected materialization limit.")

    policy = PATCH_TARGETS[proposal["target"]]
    mirror = ensure_mirror(policy)
    remote = policy["git_base_remote"]
    branch = policy["base_branch"]

    for ref in policy.get("required_matching_refs", ()):
        sha = _git("rev-parse", ref, cwd=mirror).stdout.strip()
        if sha != actual_base:
            raise StaleBaseError(
                "Fork and upstream target branches differ; reconcile them before "
                "submitting a chatwrap proposal."
            )

    expected_ref = (
        f"refs/heads/{branch}"
        if remote == "origin"
        else f"refs/remotes/{remote}/{branch}"
    )

    actual_base = _git("rev-parse", expected_ref, cwd=mirror).stdout.strip()
    if actual_base != proposal["base_sha"]:
        raise StaleBaseError("The target branch changed after this patch was generated.")

    branch = _branch_name(proposal["proposal_id"], proposal["patch_sha256"])
    WORKTREE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

    applied_patch_sha256 = None
    with tempfile.TemporaryDirectory(dir=str(WORKTREE_ROOT)) as tmp:
        worktree = Path(tmp) / "repo"
        _git("worktree", "add", "--detach", str(worktree), actual_base, cwd=mirror)
        try:
            patch_path = Path(tmp) / ".arachne-approved.patch"
            patch_path.write_text(patch, encoding="utf-8")

            _apply_patch_checked(worktree, patch_path)

            changed = _git(
                "diff", "--cached", "--name-only", cwd=worktree
            ).stdout.splitlines()
            
            if not changed:
                raise MaterializationError("Patch makes no changes.")
            if any(
                name == ".git" or name.startswith(".git/")
                or name.startswith("/") or ".." in Path(name).parts
                for name in changed
            ):
                raise MaterializationError("Patch changed a forbidden path.")

            applied_patch = _git(
                "diff", "--cached", "--binary", "--full-index",
                cwd=worktree,
            ).stdout
            print(applied_patch)

            applied_patch_sha256 = hashlib.sha256(
                applied_patch.encode("utf-8")
            ).hexdigest()

            _git(
                "-c", "user.name=Arachne Superego",
                "-c", "user.email=arachne@users.noreply.github.com",
                "commit", "--no-verify",
                "-m", "Arachne proposal: " + proposal["title"][:180],
                cwd=worktree,
            )
            commit_sha = _git("rev-parse", "HEAD", cwd=worktree).stdout.strip()

            _git(
                "-c", "remote.origin.mirror=false",
                "push", "origin",
                "HEAD:refs/heads/" + branch,
                cwd=worktree,
            )
        finally:
            _git("worktree", "remove", "--force", str(worktree), cwd=mirror)

    prs = []
    for repository in policy["pr_repositories"]:
        head = (
            branch if repository == policy["fork_repository"]
            else f"{policy['head_owner']}:{branch}"
        )
        existing = github.find_open_pull_request(
            repository, head, policy["base_branch"]
        )
        pr = existing or github.create_pull_request(
            repository, head, policy["base_branch"],
            proposal["title"],
            proposal["body"] + "\n\n---\n"
            f"Protected patch SHA-256: `{proposal['patch_sha256']}`\n"
            f"Base commit: `{proposal['base_sha']}`\n"
            "Tests: not run by the protected materializer.",
        )
        if pr["head"]["sha"] != commit_sha:
            raise MaterializationError("GitHub PR head differs from materialized commit.")
        prs.append({
            "repository": repository,
            "number": pr["number"],
            "url": pr["html_url"],
            "head_sha": commit_sha,
        })

    return {
        "branch_name": branch,
        "commit_sha": commit_sha,
        "applied_patch_sha256": applied_patch_sha256,
        "prs": prs,
    }
