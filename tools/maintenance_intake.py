"""Deterministic maintenance triage intake, SHA-256 deduplication, and debounce."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping

from check_upstream_drift import gh_api_call, is_trusted_issue
from maintenance_status import TRACKED_WORKFLOWS, get_paginated, resolve_dashboard_issue

REPO = "Maokami/pl-semantics-labs"
SELF_WORKFLOW = "maintenance-triage.lock.yml"
INTAKE_WORKFLOWS: tuple[tuple[str, str], ...] = tuple(
    (wf_file, wf_name)
    for wf_file, wf_name in TRACKED_WORKFLOWS
    if wf_file != SELF_WORKFLOW
)
DEFAULT_DEBOUNCE_SECONDS = 60
MAX_DEBOUNCE_SECONDS = 120
SNAPSHOT_MARKER_RE = re.compile(
    r"(?:<!--\s*maintenance-snapshot:\s*([0-9a-f]{64})\s*-->|#maintenance-snapshot-([0-9a-f]{64})\b)"
)


def is_human_comment(item: dict[str, Any]) -> bool:
    """Return True if a GitHub comment or review was authored by a non-bot user."""
    user = item.get("user") or {}
    login = str(user.get("login") or "")
    user_type = str(user.get("type") or "")
    if not login:
        return False
    return user_type != "Bot" and not login.endswith("[bot]")


def extract_snapshot_markers(body: str) -> set[str]:
    """Return all recorded 64-hex maintenance snapshot hashes in a dashboard issue body."""
    markers: set[str] = set()
    for html_match, link_match in SNAPSHOT_MARKER_RE.findall(body or ""):
        value = html_match or link_match
        if value:
            markers.add(value)
    return markers


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _summarize_labels(item: dict[str, Any]) -> list[str]:
    return sorted(
        str(label.get("name"))
        for label in item.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    )


def _human_comments(repo: str, number: int, api_call: Callable[..., Any]) -> list[dict[str, Any]]:
    comments = get_paginated(f"repos/{repo}/issues/{number}/comments", api_call)
    return [
        {"id": int(c["id"]), "body": str(c.get("body") or "")}
        for c in comments
        if isinstance(c, dict) and is_human_comment(c)
    ]


def _human_reviews(repo: str, number: int, api_call: Callable[..., Any]) -> list[dict[str, Any]]:
    reviews = get_paginated(f"repos/{repo}/pulls/{number}/reviews", api_call)
    return [
        {
            "id": int(r["id"]),
            "body": str(r.get("body") or ""),
            "state": str(r.get("state") or ""),
            "commit_id": str(r.get("commit_id") or ""),
        }
        for r in reviews
        if isinstance(r, dict) and is_human_comment(r)
    ]


def _workflow_states(repo: str, api_call: Callable[..., Any]) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    for wf_file, wf_name in INTAKE_WORKFLOWS:
        try:
            payload = api_call(
                "GET",
                f"repos/{repo}/actions/workflows/{wf_file}/runs?branch=main&per_page=1",
            )
            runs = payload.get("workflow_runs") or []
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
            runs = []
        if not runs:
            states.append(
                {
                    "workflow": wf_file,
                    "name": wf_name,
                    "head_sha": "",
                    "status": "none",
                    "conclusion": None,
                }
            )
            continue
        run = runs[0]
        # Exclude updated_at / created_at timestamps from the fingerprint.
        states.append(
            {
                "workflow": wf_file,
                "name": wf_name,
                "head_sha": str(run.get("head_sha") or ""),
                "status": str(run.get("status") or ""),
                "conclusion": run.get("conclusion"),
            }
        )
    return states


def collect_queue_snapshot(
    repo: str,
    dashboard_number: int,
    *,
    api_call: Callable[..., Any] = gh_api_call,
) -> tuple[str, list[dict[str, Any]]]:
    """Build a timestamp-free, bot-comment-free SHA-256 queue fingerprint and compact refs."""
    open_prs: list[dict[str, Any]] = []
    for pr in get_paginated(f"repos/{repo}/pulls?state=open", api_call):
        number = int(pr["number"])
        open_prs.append(
            {
                "kind": "pr",
                "number": number,
                "title": str(pr.get("title") or ""),
                "body": str(pr.get("body") or ""),
                "state": str(pr.get("state") or ""),
                "draft": bool(pr.get("draft", False)),
                "base": str((pr.get("base") or {}).get("ref") or ""),
                "head_sha": str((pr.get("head") or {}).get("sha") or ""),
                "labels": _summarize_labels(pr),
                "html_url": str(pr.get("html_url") or ""),
                "comments": _human_comments(repo, number, api_call),
                "reviews": _human_reviews(repo, number, api_call),
            }
        )

    open_issues: list[dict[str, Any]] = []
    for issue in get_paginated(f"repos/{repo}/issues?state=open", api_call):
        if not isinstance(issue, dict) or not is_trusted_issue(issue):
            continue
        number = int(issue["number"])
        if number == dashboard_number:
            continue
        open_issues.append(
            {
                "kind": "issue",
                "number": number,
                "title": str(issue.get("title") or ""),
                "body": str(issue.get("body") or ""),
                "state": str(issue.get("state") or ""),
                "labels": _summarize_labels(issue),
                "html_url": str(issue.get("html_url") or ""),
                "comments": _human_comments(repo, number, api_call),
            }
        )

    workflows = _workflow_states(repo, api_call)
    canonical = {
        "prs": sorted(open_prs, key=lambda item: item["number"]),
        "issues": sorted(open_issues, key=lambda item: item["number"]),
        "workflows": workflows,
    }
    key = _digest(canonical)

    refs: list[dict[str, Any]] = []
    for pr in canonical["prs"]:
        refs.append(
            {
                "kind": "pr",
                "number": pr["number"],
                "title": pr["title"],
                "draft": pr["draft"],
                "head_sha": pr["head_sha"][:12],
                "html_url": pr["html_url"],
            }
        )
    for issue in canonical["issues"]:
        refs.append(
            {
                "kind": "issue",
                "number": issue["number"],
                "title": issue["title"],
                "html_url": issue["html_url"],
            }
        )
    return key, refs


def evaluate_intake(
    *,
    env: Mapping[str, str] = os.environ,
    now: datetime | None = None,
    repo: str = REPO,
    api_call: Callable[..., Any] = gh_api_call,
    sleep_fn: Callable[[int], Any] = time.sleep,
) -> dict[str, Any]:
    """Evaluate debounce, dashboard availability, and duplicate snapshot suppression."""
    current_time = now or datetime.now(timezone.utc)
    observed_at = current_time.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    event_name = (env.get("GITHUB_EVENT_NAME") or "workflow_dispatch").strip()
    force = (env.get("MAINTENANCE_FORCE") or "").strip().lower() == "true"
    raw_debounce = (env.get("MAINTENANCE_DEBOUNCE_SECONDS") or str(DEFAULT_DEBOUNCE_SECONDS)).strip()
    debounce_seconds = (
        min(MAX_DEBOUNCE_SECONDS, max(0, int(raw_debounce)))
        if raw_debounce.isdigit()
        else DEFAULT_DEBOUNCE_SECONDS
    )

    if event_name not in {"schedule", "workflow_dispatch"} and debounce_seconds > 0:
        sleep_fn(debounce_seconds)

    issue_number_raw = env.get("MAINTENANCE_ISSUE_NUMBER", "")
    board = resolve_dashboard_issue(repo, issue_number_raw, api_call=api_call)
    if board is None:
        return {
            "run": False,
            "key": "",
            "dashboard_number": "",
            "observed_at": observed_at,
            "items": [],
            "skip_reason": (
                "No open '[maintenance] Repository status' dashboard issue found; "
                "create one or set MAINTENANCE_ISSUE_NUMBER before running triage."
            ),
        }
    if board.get("state") != "open":
        return {
            "run": False,
            "key": "",
            "dashboard_number": str(board["number"]),
            "observed_at": observed_at,
            "items": [],
            "skip_reason": f"Dashboard issue #{board['number']} is closed.",
        }

    dashboard_number = int(board["number"])
    key, refs = collect_queue_snapshot(repo, dashboard_number, api_call=api_call)
    recorded = extract_snapshot_markers(str(board.get("body") or ""))
    if not force and key in recorded:
        return {
            "run": False,
            "key": key,
            "dashboard_number": str(dashboard_number),
            "observed_at": observed_at,
            "items": refs,
            "skip_reason": (
                f"Duplicate queue snapshot {key[:12]} already recorded on dashboard "
                f"issue #{dashboard_number}. Set force=true to override."
            ),
        }

    return {
        "run": True,
        "key": key,
        "dashboard_number": str(dashboard_number),
        "observed_at": observed_at,
        "items": refs,
        "skip_reason": "",
    }


def main() -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", REPO)
    result = evaluate_intake(env=os.environ, repo=repo)

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"run={'true' if result['run'] else 'false'}\n")
            handle.write(f"key={result['key']}\n")
            handle.write(f"dashboard_number={result['dashboard_number']}\n")
            handle.write(f"observed_at={result['observed_at']}\n")
            handle.write(f"items={json.dumps(result['items'], ensure_ascii=False)}\n")
            if result["skip_reason"]:
                handle.write(f"skip_reason={result['skip_reason']}\n")

    if not result["run"] and result["skip_reason"]:
        print(result["skip_reason"])
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as handle:
                handle.write(f"**Maintenance triage skipped ($0 AI cost)** · {result['skip_reason']}\n")
    else:
        print(
            json.dumps(
                {
                    "run": result["run"],
                    "dashboard_number": result["dashboard_number"],
                    "key": result["key"][:12],
                    "items_count": len(result["items"]),
                }
            )
        )


if __name__ == "__main__":
    main()
