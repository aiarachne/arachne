"""
Protected GitHub PR supervision for Arachne Layer 2.

This code is root-owned / foundation-owned.  Layer 3 cannot select a
repository, branch, or GitHub API endpoint through its socket protocol.
"""

import json, time, os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

load_dotenv()

GITHUB_API = "https://api.github.com"

# Do not source this from Layer-3-readable configuration.
SUPERVISED_REPOS = {
    # Upstream repository where normal service-side PRs are proposed.
    "jrising/arachne": {
        "fork_owner": "aiarachne",
        "mergeable_base_branches": set(),  # Keep auto-merge disabled initially
    },

    # Layer-3's own fork.  Layer 2 may merge reviewed changes here.
    "aiarachne/arachne": {
        "fork_owner": "aiarachne",
        "mergeable_base_branches": {"master"},
    },

    "aiarachne/chatwrap": {
        "fork_owner": "aiarachne",
        "mergeable_base_branches": {"master"},
    },
    "jrising/chatwrap": {
        "fork_owner": "aiarachne",
        "mergeable_base_branches": set(),
    },
}

TOKEN = os.getenv("SUPEREGO_GITHUB_TOKEN")

HUMAN_MERGE_ONLY_PREFIXES = (
    "autonomy/service/",
)

class GitHubError(Exception):
    pass


def github_request(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Any:
    """Make one GitHub REST request against a fixed API origin."""
    url = GITHUB_API + path
    body = None if payload is None else json.dumps(payload).encode("utf-8")

    print(url)
    
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + TOKEN,
            "X-GitHub-Api-Version": "2026-03-10",
            "User-Agent": "arachne-superego",
            **({"Content-Type": "application/json"} if body else {}),
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", errors="replace")
        raise GitHubError(
            "GitHub HTTP %d: %s" % (exc.code, detail)
        ) from exc
    except urllib.error.URLError as exc:
        raise GitHubError("GitHub network failure: %s" % exc) from exc


def list_open_prs(repo: str) -> List[Dict[str, Any]]:
    if repo not in SUPERVISED_REPOS:
        raise GitHubError("Repository is not supervised.")

    return github_request(
        "GET",
        "/repos/%s/pulls?state=open&sort=updated&direction=asc&per_page=50"
        % urllib.parse.quote(repo, safe="/"),
    )


def get_pr(repo: str, number: int) -> Dict[str, Any]:
    return github_request(
        "GET",
        "/repos/%s/pulls/%d" % (urllib.parse.quote(repo, safe="/"), number),
    )


def get_pr_files(repo: str, number: int) -> List[Dict[str, Any]]:
    return github_request(
        "GET",
        "/repos/%s/pulls/%d/files?per_page=100"
        % (urllib.parse.quote(repo, safe="/"), number),
    )

def get_pr_with_mergeability(
    repo: str,
    number: int,
    *,
    attempts: int = 4,
    delay_seconds: float = 2.0,
) -> Dict[str, Any]:
    """Fetch a PR until GitHub resolves its asynchronous mergeability field."""
    pr = get_pr(repo, number)

    for attempt in range(attempts - 1):
        if pr.get("mergeable") is not None:
            return pr
        time.sleep(delay_seconds)
        pr = get_pr(repo, number)

    return pr


def commit_checks_pass(repo: str, sha: str) -> bool:
    """
    Require an explicit completed-and-successful check suite.

    Configure protected branches to require the relevant checks; this is
    defense in depth rather than the only test-policy enforcement.
    """
    result = github_request(
        "GET",
        "/repos/%s/commits/%s/check-runs"
        % (urllib.parse.quote(repo, safe="/"), urllib.parse.quote(sha, safe="")),
    )
    runs = result.get("check_runs", [])

    # No checks is not evidence that tests passed.
    if not runs:
        return False

    for run in runs:
        if run.get("status") != "completed":
            return False
        if run.get("conclusion") not in {"success", "neutral", "skipped"}:
            return False
    return True

def changes_human_merge_only_paths(repo: str, pr: Dict[str, Any]) -> bool:
    changed_files = pr.get("changed_files")

    # Fail closed: current API call retrieves at most 100 files.
    if not isinstance(changed_files, int) or changed_files > 100:
        return True

    number = pr.get("number")
    if not isinstance(number, int):
        return True

    files = get_pr_files(repo, number)
    return any(
        isinstance(item.get("filename"), str)
        and item["filename"].startswith(HUMAN_MERGE_ONLY_PREFIXES)
        for item in files
    )


def eligible_for_auto_merge(pr: Dict[str, Any], repo: str) -> Optional[str]:
    """
    Pure deterministic gate.  An LLM review is an additional gate, not a
    substitute for these conditions.
    """
    policy = SUPERVISED_REPOS[repo]

    if pr.get("state") != "open":
        return "PR is not open."
    if pr.get("draft"):
        return "PR is a draft."
    if pr.get("base", {}).get("ref") not in policy["mergeable_base_branches"]:
        return "Base branch is not auto-mergeable."

    if changes_human_merge_only_paths(repo, pr):
        return (
            "PR changes autonomy/service/**; "
            "this protected path requires James's manual merge."
        )
    
    head = pr.get("head", {})
    head_repo = (head.get("repo") or {}).get("full_name")
    head_owner = (head.get("user") or {}).get("login")

    if head_repo is None or head_owner != policy["fork_owner"]:
        return "Head is not owned by the approved fork owner."

    if pr.get("mergeable") is not True:
        return (
            "GitHub has not confirmed this PR as mergeable "
            f"(mergeable={pr.get('mergeable')!r}, "
            f"mergeable_state={pr.get('mergeable_state')!r})."
        )
    
    sha = head.get("sha")
    if not isinstance(sha, str) or not commit_checks_pass(repo, sha):
        return "Required checks have not passed."

    return None


def submit_review(
    repo: str,
    number: int,
    body: str,
    approve: bool,
    *,
    self_authored: bool = False,
) -> None:
    event = "APPROVE" if approve else "REQUEST_CHANGES"

    if self_authored:
        heading = (
            "✅ Layer 2: Approved"
            if approve else
            "🔄 Layer 2: Changes requested"
        )
        body = heading + "\n\n" + body
        event = "COMMENT"

    github_request(
        "POST",
        "/repos/%s/pulls/%d/reviews"
        % (urllib.parse.quote(repo, safe="/"), number),
        {"body": body[:60000], "event": event},
    )

def merge_pr(repo: str, number: int, expected_head_sha: str) -> Dict[str, Any]:
    """
    Merge only after all deterministic and LLM gates have passed.

    Supplying `sha` prevents merging a new commit that appeared after review.
    """
    return github_request(
        "PUT",
        "/repos/%s/pulls/%d/merge"
        % (urllib.parse.quote(repo, safe="/"), number),
        {
            "commit_title": "Merge supervised PR #%d" % number,
            "merge_method": "squash",
            "sha": expected_head_sha,
        },
    )


def create_repair_issue(repo: str, title: str, body: str) -> Dict[str, Any]:
    """Repairs begin as auditable issues, rather than arbitrary shell actions."""
    if repo not in SUPERVISED_REPOS:
        raise GitHubError("Repository is not supervised.")

    return github_request(
        "POST",
        "/repos/%s/issues" % urllib.parse.quote(repo, safe="/"),
        {
            "title": title[:256],
            "body": body[:60000],
            "labels": ["arachne-repair"],
        },
    )

def create_pull_request(
    repo: str, head: str, base: str, title: str, body: str
) -> Dict[str, Any]:
    if repo not in SUPERVISED_REPOS:
        raise GitHubError("Repository is not supervised.")
    return github_request(
        "POST",
        "/repos/%s/pulls" % urllib.parse.quote(repo, safe="/"),
        {
            "title": title[:256],
            "head": head,
            "base": base,
            "body": body[:60000],
            "maintainer_can_modify": False,
        },
    )


def find_open_pull_request(
    repo: str, head: str, base: str
) -> Optional[Dict[str, Any]]:
    query = urllib.parse.urlencode({
        "state": "open", "head": head, "base": base, "per_page": 1,
    })
    result = github_request(
        "GET",
        "/repos/%s/pulls?%s" % (urllib.parse.quote(repo, safe="/"), query),
    )
    return result[0] if result else None
