"""Identify the pull request behind a PR activity run from GitHub records only.

PR activity is an unprivileged pull_request workflow whose definition can be
edited by a fork PR. Consumers never read files or outputs from that run; they
re-resolve the run, pull request, and lifecycle events directly from the GitHub
API and enforce v0.4.1 single-owner state-change semantics.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
from typing import Any
from urllib.parse import quote

REPO = "Maokami/pl-semantics-labs"
BASE = "main"
PRODUCER = ".github/workflows/pr-activity.yml"
STATE_EVENTS = frozenset({"closed", "reopened", "ready_for_review", "convert_to_draft"})
WINDOW = timedelta(minutes=3)
SKEW = timedelta(seconds=5)
EVENT_AFTER_RUN_TOLERANCE = timedelta(seconds=30)


def api(path: str, paginate: bool = False) -> Any:
    """Read JSON from GitHub REST API via gh cli."""
    command = ["gh", "api", path] + (["--paginate", "--slurp"] if paginate else [])
    data = json.loads(subprocess.check_output(command, text=True))
    return [item for page in data for item in page] if paginate else data


def when(value: str) -> datetime:
    """Parse an ISO-8601 UTC GitHub timestamp."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def concurrency_key_for(head_repo_full_name: str, head_branch: str) -> str:
    """Return the v0.4.1 per-PR serialization key ``pr-<head_repo>:<head_branch>``."""
    return f"pr-{head_repo_full_name}:{head_branch}"


def producer_run(repo: str, run: dict[str, Any]) -> bool:
    """Return True if run is a successful PR activity pull_request run of repo."""
    path = run.get("path") or ""
    return (
        (path == PRODUCER or path.startswith(PRODUCER + "@"))
        and run.get("event") == "pull_request"
        and (run.get("repository") or {}).get("full_name") == repo
        and run.get("conclusion") == "success"
    )


def candidates(repo: str, run: dict[str, Any]) -> list[int]:
    """Collect candidate PR numbers linked to the run, head commit, or head branch."""
    numbers = {int(pr["number"]) for pr in run.get("pull_requests") or []}
    try:
        commit_pulls = api(f"repos/{repo}/commits/{run['head_sha']}/pulls")
        numbers |= {int(pr["number"]) for pr in commit_pulls}
    except subprocess.CalledProcessError:
        # Commits living only in a fork may not resolve via the base repo's commit endpoint.
        pass
    owner_login = ((run.get("head_repository") or {}).get("owner") or {}).get("login")
    head_branch = run.get("head_branch")
    if owner_login and head_branch:
        head = quote(f"{owner_login}:{head_branch}", safe="")
        listed = api(
            f"repos/{repo}/pulls?state=all&base={quote(BASE, safe='')}&head={head}&per_page=100",
            paginate=True,
        )
        numbers |= {int(pr["number"]) for pr in listed}
    return sorted(numbers)


def resolve(repo: str, run_id: str) -> tuple[tuple[dict[str, Any], dict[str, Any]] | None, str]:
    """Return ((run, pull_request), '') or (None, reason).

    A candidate must match base repo/ref, head repository ID, head branch ref,
    and head or merge commit SHA so sibling branches sharing a commit are never
    misattributed.
    """
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    if not producer_run(repo, run):
        return None, "not a successful PR activity run of this repository"
    head_repo_obj = run.get("head_repository") or {}
    head_repo_id = head_repo_obj.get("id")
    if head_repo_id is None:
        return None, "the head repository of the run is unavailable"
    matches: list[dict[str, Any]] = []
    for number in candidates(repo, run):
        pr = api(f"repos/{repo}/pulls/{number}")
        if (
            pr["base"]["ref"] == BASE
            and (pr["base"].get("repo") or {}).get("full_name") == repo
            and (pr["head"].get("repo") or {}).get("id") == head_repo_id
            and pr["head"].get("ref") == run.get("head_branch")
            and run["head_sha"] in (pr["head"]["sha"], pr.get("merge_commit_sha"))
        ):
            matches.append(pr)
    if len(matches) != 1:
        return None, f"{len(matches)} pull requests match run {run_id}"
    return (run, matches[0]), ""


def runs_after(repo: str, run: dict[str, Any], moment: datetime) -> list[dict[str, Any]]:
    """Return PR activity runs of this run's head repo+branch at or after moment, oldest first."""
    since = (moment - SKEW).strftime("%Y-%m-%dT%H:%M:%SZ")
    workflow_name = PRODUCER.rsplit("/", 1)[1]
    branch_q = quote(str(run["head_branch"]), safe="")
    listed = api(
        f"repos/{repo}/actions/workflows/{workflow_name}/runs?event=pull_request"
        f"&branch={branch_q}&created=%3E%3D{since}&per_page=100"
    )
    head_repo_id = (run.get("head_repository") or {}).get("id")
    same = [
        item
        for item in listed.get("workflow_runs", [])
        if (item.get("head_repository") or {}).get("id") == head_repo_id
        and when(item["created_at"]) >= moment - SKEW
    ]
    return sorted(same, key=lambda item: (when(item["created_at"]), int(item["id"])))


def superseded(candidate: dict[str, Any], later: list[dict[str, Any]], pr: dict[str, Any]) -> bool:
    """Return True if a push to a new commit superseded candidate before it finished."""
    done = when(candidate["updated_at"])
    return any(
        when(item["created_at"]) <= done
        and item["head_sha"] not in (candidate["head_sha"], pr.get("merge_commit_sha"))
        for item in later
    )


def owner(
    runs: list[dict[str, Any]],
    run: dict[str, Any],
    pr: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the unique PR activity run that owns a lifecycle event (v0.4.1 rule).

    A failed run or a run superseded by a push hands off ownership once to the
    next run of the same head. An unfinished earlier run on the same head SHA
    keeps ownership undecided so later runs never carry the event twice, while
    an unfinished earlier run on a stale SHA does not block a newer head SHA.
    """
    for index, candidate in enumerate(runs):
        if candidate["id"] == run["id"]:
            return candidate
        if candidate.get("status") != "completed":
            if candidate.get("head_sha") == run.get("head_sha"):
                return None
            continue
        if candidate.get("conclusion") == "success" and not superseded(
            candidate, runs[index + 1 :], pr
        ):
            return candidate
    return None


def state_change(repo: str, run: dict[str, Any], pr: dict[str, Any]) -> bool:
    """Return True iff this run is the unique owner of a PR lifecycle state change."""
    start = when(run["created_at"])
    times = [pr["created_at"]] + ([pr["closed_at"]] if pr.get("closed_at") else [])
    events = api(f"repos/{repo}/issues/{pr['number']}/events?per_page=100", paginate=True)
    times += [
        event["created_at"]
        for event in events
        if event.get("event") in STATE_EVENTS and event.get("created_at")
    ]
    for moment in sorted({when(t) for t in times}):
        if start - WINDOW <= moment <= start + EVENT_AFTER_RUN_TOLERANCE:
            chosen = owner(runs_after(repo, run, moment), run, pr)
            if chosen is not None and chosen["id"] == run["id"]:
                return True
    return False


def outputs(repo: str, run_id: str) -> dict[str, str]:
    """Resolve run_id into GitHub Actions step outputs."""
    if not str(run_id).isdecimal():
        raise ValueError("RUN_ID must be a workflow run id")
    resolved, reason = resolve(repo, str(run_id))
    if not resolved:
        print(f"::notice::{reason}. Scheduled reconciliation covers missed updates.")
        return {
            "valid": "false",
            "number": "",
            "same_repo": "false",
            "state_change": "false",
            "concurrency_key": "",
            "head_repo": "",
            "head_branch": "",
        }
    run, pr = resolved
    head_repo_full = str((pr["head"].get("repo") or {}).get("full_name") or "")
    head_branch = str(pr["head"].get("ref") or "")
    return {
        "valid": "true",
        "number": str(pr["number"]),
        "same_repo": str(head_repo_full == repo).lower(),
        "state_change": str(state_change(repo, run, pr)).lower(),
        "concurrency_key": concurrency_key_for(head_repo_full, head_branch),
        "head_repo": head_repo_full,
        "head_branch": head_branch,
    }


def main() -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", REPO)
    result = outputs(repo, os.environ["RUN_ID"])
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            for key, value in result.items():
                handle.write(f"{key}={value}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
