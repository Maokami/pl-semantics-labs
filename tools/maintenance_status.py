"""Maintain a factual, $0-AI live repository status comment idempotently."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable

from check_upstream_drift import (
    TRUSTED_ISSUE_BOTS,
    gh_api_call,
    is_trusted_author,
    is_trusted_issue,
)

REPO = "Maokami/pl-semantics-labs"
DASHBOARD_TITLE = "[maintenance] Repository status"
MARKER = "<!-- maintenance-live-status -->"
SNAPSHOT_MARKER_TEMPLATE = "<!-- maintenance-live-snapshot: {digest} -->"
PAGE_SIZE = 100
TRACKED_WORKFLOWS: tuple[tuple[str, str], ...] = (
    ("checks.yml", "Workbook checks"),
    ("upstream-drift.yml", "Upstream textbook drift"),
    ("lab-audit.lock.yml", "Lab reading audit"),
    ("maintenance-triage.lock.yml", "Maintenance triage"),
)


def cell(value: Any) -> str:
    """Escape untrusted display text for Markdown tables without allowing links or mentions."""
    return (
        html.escape(str(value))
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("|", "&#124;")
        .replace("@", "&#64;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace("`", "&#96;")
    )


def snapshot_digest(data: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash over factual status data."""
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def get_paginated(
    path: str,
    api_call: Callable[..., Any],
    *,
    per_page: int = PAGE_SIZE,
) -> list[Any]:
    """Fetch all pages of a GitHub REST list endpoint until an empty or short page."""
    sep = "&" if "?" in path else "?"
    items: list[Any] = []
    page = 1
    while True:
        chunk = api_call("GET", f"{path}{sep}per_page={per_page}&page={page}")
        if not isinstance(chunk, list) or not chunk:
            break
        items.extend(chunk)
        if len(chunk) < per_page:
            break
        page += 1
    return items


def _issue_category(
    title: str,
    *,
    labels: list[str] | tuple[str, ...] = (),
    issue: dict[str, Any] | None = None,
) -> str:
    lowered = title.lower()
    if lowered.startswith("[upstream drift]"):
        return "upstream_drift"
    if lowered.startswith("[lab audit]"):
        return "lab_audit"
    if lowered.startswith("[aw]"):
        return "automation"
    if any(lbl.lower() == "agentic-workflows" for lbl in labels):
        return "automation"
    if issue is not None:
        user = issue.get("user") or {}
        login = str(user.get("login") or "")
        user_type = str(user.get("type") or "")
        if user_type == "Bot" or login.endswith("[bot]"):
            return "automation"
    return "learner"


def _mergeable_label(pr_detail: dict[str, Any]) -> str:
    state = pr_detail.get("mergeable_state")
    if isinstance(state, str) and state.strip():
        return state.strip()
    mergeable = pr_detail.get("mergeable")
    if mergeable is True:
        return "mergeable"
    if mergeable is False:
        return "conflicting"
    return "unknown"


def resolve_dashboard_issue(
    repo: str,
    issue_number_raw: str | None = None,
    *,
    api_call: Callable[..., Any] = gh_api_call,
) -> dict[str, Any] | None:
    """Resolve the trusted '[maintenance] Repository status' dashboard issue or return None."""
    raw = (issue_number_raw or "").strip()
    if raw:
        if not raw.isdecimal():
            raise ValueError(f"Invalid MAINTENANCE_ISSUE_NUMBER: {raw!r}")
        board = api_call("GET", f"repos/{repo}/issues/{int(raw)}")
        if (
            not isinstance(board, dict)
            or not is_trusted_issue(board)
            or board.get("title") != DASHBOARD_TITLE
        ):
            raise ValueError(
                f"Dashboard issue #{raw} does not match trusted '{DASHBOARD_TITLE}' identity"
            )
        return board

    open_issues = get_paginated(f"repos/{repo}/issues?state=open", api_call)
    for issue in open_issues:
        if (
            isinstance(issue, dict)
            and is_trusted_issue(issue)
            and issue.get("title") == DASHBOARD_TITLE
        ):
            return issue
    return None


def _latest_workflow_row(
    repo: str,
    workflow_file: str,
    display_name: str,
    *,
    api_call: Callable[..., Any],
) -> dict[str, Any]:
    try:
        payload = api_call(
            "GET",
            f"repos/{repo}/actions/workflows/{workflow_file}/runs?branch=main&per_page=1",
        )
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        return {
            "workflow": workflow_file,
            "name": display_name,
            "id": None,
            "status": "unavailable",
            "conclusion": None,
            "head_sha": "",
            "agent": None,
        }

    runs = payload.get("workflow_runs") or []
    if not runs:
        return {
            "workflow": workflow_file,
            "name": display_name,
            "id": None,
            "status": "none",
            "conclusion": None,
            "head_sha": "",
            "agent": None,
        }

    run = runs[0]
    agent_state: str | None = None
    if workflow_file.endswith(".lock.yml"):
        try:
            jobs = api_call(
                "GET", f"repos/{repo}/actions/runs/{int(run['id'])}/jobs?per_page=100"
            ).get("jobs", [])
            agent_job = next((j for j in jobs if j.get("name") == "agent"), None)
            if agent_job is None:
                agent_state = "not-created"
            else:
                agent_state = str(agent_job.get("conclusion") or agent_job.get("status") or "unknown")
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
            agent_state = "unknown"

    return {
        "workflow": workflow_file,
        "name": display_name,
        "id": int(run["id"]),
        "status": str(run.get("status") or "unknown"),
        "conclusion": run.get("conclusion"),
        "head_sha": str(run.get("head_sha") or "")[:12],
        "agent": agent_state,
    }


def collect_snapshot(
    repo: str,
    *,
    labs_ai_mode: str = "auto",
    dashboard_number: int | None = None,
    api_call: Callable[..., Any] = gh_api_call,
) -> dict[str, Any]:
    """Collect factual repository state from GitHub REST API without AI calls."""
    open_prs_raw = get_paginated(f"repos/{repo}/pulls?state=open", api_call)
    prs: list[dict[str, Any]] = []
    for pr in open_prs_raw:
        number = int(pr["number"])
        detail = pr
        try:
            detail = api_call("GET", f"repos/{repo}/pulls/{number}")
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
            detail = pr
        prs.append(
            {
                "number": number,
                "title": str(pr.get("title") or ""),
                "draft": bool(pr.get("draft", False)),
                "mergeable": _mergeable_label(detail),
                "head_sha": str((pr.get("head") or {}).get("sha") or "")[:12],
                "base_ref": str((pr.get("base") or {}).get("ref") or ""),
            }
        )

    open_issues_raw = get_paginated(f"repos/{repo}/issues?state=open", api_call)
    issues: list[dict[str, Any]] = []
    for issue in open_issues_raw:
        if not isinstance(issue, dict) or not is_trusted_issue(issue):
            continue
        number = int(issue["number"])
        if dashboard_number is not None and number == dashboard_number:
            continue
        title = str(issue.get("title") or "")
        labels = sorted(
            str(label.get("name"))
            for label in issue.get("labels") or []
            if isinstance(label, dict) and label.get("name")
        )
        issues.append(
            {
                "number": number,
                "title": title,
                "category": _issue_category(title, labels=labels, issue=issue),
                "labels": labels,
            }
        )

    workflows = [
        _latest_workflow_row(repo, wf_file, wf_name, api_call=api_call)
        for wf_file, wf_name in TRACKED_WORKFLOWS
    ]

    return {
        "labs_ai_mode": (labs_ai_mode or "auto").strip(),
        "prs": sorted(prs, key=lambda item: item["number"]),
        "issues": sorted(issues, key=lambda item: item["number"]),
        "workflows": workflows,
    }


def render_status(data: dict[str, Any], now: datetime, *, repo: str = REPO) -> str:
    """Render the factual status snapshot as safe Markdown."""
    digest = snapshot_digest(data)
    observed = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    base_url = f"https://github.com/{repo}"
    lines = [
        MARKER,
        SNAPSHOT_MARKER_TEMPLATE.format(digest=digest),
        "## Live Repository Status (No AI)",
        "",
        f"- **Observed at**: `{observed}`",
        f"- **`LABS_AI_MODE`**: `{cell(data['labs_ai_mode'])}`",
        f"- **Open pull requests**: `{len(data['prs'])}` · **Open trusted issues**: `{len(data['issues'])}`",
        "",
        "### Open Pull Requests",
        "",
        "| PR | State | Mergeable | Head |",
        "| --- | --- | --- | --- |",
    ]
    if data["prs"]:
        for pr in data["prs"]:
            state = "Draft" if pr["draft"] else "Ready"
            lines.append(
                f"| [#{pr['number']}]({base_url}/pull/{pr['number']}) {cell(pr['title'])} "
                f"| {state} | `{cell(pr['mergeable'])}` | `{cell(pr['head_sha'][:7])}` |"
            )
    else:
        lines.append("| None | — | — | — |")

    lines.extend(
        [
            "",
            "### Open Trusted Issues",
            "",
            "| Issue | Category | Labels |",
            "| --- | --- | --- |",
        ]
    )
    if data["issues"]:
        for issue in data["issues"]:
            labels = ", ".join(f"`{cell(lbl)}`" for lbl in issue["labels"]) if issue["labels"] else "—"
            lines.append(
                f"| [#{issue['number']}]({base_url}/issues/{issue['number']}) {cell(issue['title'])} "
                f"| `{cell(issue['category'])}` | {labels} |"
            )
    else:
        lines.append("| None | — | — |")

    lines.extend(
        [
            "",
            "### Recent Workflow Runs (`main`)",
            "",
            "| Workflow | Run | Result | Agent |",
            "| --- | --- | --- | --- |",
        ]
    )
    for wf in data["workflows"]:
        result = wf["conclusion"] or wf["status"]
        run_link = (
            f"[#{wf['id']}]({base_url}/actions/runs/{wf['id']})"
            if wf["id"] is not None
            else "—"
        )
        agent_col = f"`{cell(wf['agent'])}`" if wf["agent"] is not None else "n/a"
        lines.append(
            f"| {cell(wf['name'])} | {run_link} | `{cell(result)}` | {agent_col} |"
        )

    lines.extend(
        [
            "",
            "_Generated deterministically from GitHub REST API ($0 AI cost). "
            "Human maintainers decide merges and issue closures._",
        ]
    )
    return "\n".join(lines) + "\n"


def _is_trusted_status_bot_comment(comment: dict[str, Any]) -> bool:
    login = str((comment.get("user") or {}).get("login") or "")
    body = str(comment.get("body") or "")
    return (
        login in TRUSTED_ISSUE_BOTS
        and is_trusted_author(comment)
        and body.startswith(MARKER)
    )


def sync_status(
    *,
    repo: str = REPO,
    dry_run: bool = True,
    labs_ai_mode: str = "auto",
    issue_number_raw: str | None = None,
    now: datetime | None = None,
    api_call: Callable[..., Any] = gh_api_call,
) -> tuple[str, str]:
    """Collect status, render Markdown, and idempotently sync the dashboard comment."""
    current_time = now or datetime.now(timezone.utc)
    board = resolve_dashboard_issue(repo, issue_number_raw, api_call=api_call)
    dashboard_number = int(board["number"]) if board is not None else None
    snap = collect_snapshot(
        repo,
        labs_ai_mode=labs_ai_mode,
        dashboard_number=dashboard_number,
        api_call=api_call,
    )
    body = render_status(snap, current_time, repo=repo)

    if dry_run:
        return "dry_run", body
    if board is None:
        return "no_dashboard", body
    if board.get("state") != "open":
        return "dashboard_closed", body

    comments = get_paginated(f"repos/{repo}/issues/{dashboard_number}/comments", api_call)
    existing = next(
        (c for c in comments if isinstance(c, dict) and _is_trusted_status_bot_comment(c)),
        None,
    )
    expected_marker = SNAPSHOT_MARKER_TEMPLATE.format(digest=snapshot_digest(snap))
    if existing is not None and expected_marker in (existing.get("body") or ""):
        return "unchanged", body

    if existing is not None:
        api_call("PATCH", f"repos/{repo}/issues/comments/{int(existing['id'])}", {"body": body})
        return "updated", body

    api_call("POST", f"repos/{repo}/issues/{dashboard_number}/comments", {"body": body})
    return "created", body


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Render to Step Summary only (default)")
    mode.add_argument("--apply", action="store_true", help="Update dashboard comment idempotently")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", REPO))
    parser.add_argument(
        "--issue-number",
        default=os.environ.get("MAINTENANCE_ISSUE_NUMBER", ""),
    )
    args = parser.parse_args(argv)

    dry_run = not args.apply
    action, body = sync_status(
        repo=args.repo,
        dry_run=dry_run,
        labs_ai_mode=os.environ.get("LABS_AI_MODE", "auto"),
        issue_number_raw=args.issue_number,
    )
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(body)
            handle.write(f"\n_Maintenance status sync result: `{action}`._\n")
    else:
        print(body)
        print(f"Maintenance status sync result: {action}")


if __name__ == "__main__":
    main()
