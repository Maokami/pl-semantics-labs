"""Deterministically select one lab session for audit and suppress duplicates."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Mapping

from check_upstream_drift import fetch_release_commit, is_trusted_issue

ROOT = Path(__file__).resolve().parents[1]
REPO = "Maokami/pl-semantics-labs"
WORKFLOW_FILE = "lab-audit.lock.yml"
RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 10
RUN_HISTORY_LOOKBACK = timedelta(days=31)
WATCHED_WORKBOOK_PATHS = (
    "Exercises",
    "Solutions",
    "Labs",
    "PLBook",
    "README.md",
    "UPSTREAM.md",
)

ARTIFACT_RE = re.compile(r"^lab-audit-s(\d{2})-rel-([0-9a-f]{12})-key-([0-9a-f]{64})$")
ISSUE_KEY_RE = re.compile(
    r"(?:<!--\s*lab-audit-key:\s*([0-9a-f]{64})\s*-->|Audit key:\s*`([0-9a-f]{64})`)"
)


def gh_api_get(path: str) -> Any:
    """Read a JSON payload from GitHub REST API via gh cli."""
    output = subprocess.check_output(["gh", "api", path], text=True)
    return json.loads(output)


def discover_sessions(root: Path = ROOT) -> list[str]:
    """Return sorted two-digit session IDs that have both Solutions and Exercises sheets."""
    sessions: list[str] = []
    for sol in sorted((root / "Solutions").glob("Session*.lean")):
        match = re.fullmatch(r"Session(\d{2})\.lean", sol.name)
        if not match:
            continue
        session = match.group(1)
        if (root / "Exercises" / sol.name).is_file():
            sessions.append(session)
    return sessions


def compute_audit_key(labs_head_sha: str, textbook_release_sha: str, session: str) -> str:
    """Compute the deterministic SHA-256 fingerprint for a single session audit."""
    raw = f"{labs_head_sha}:{textbook_release_sha}:{session}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def artifact_name_for(session: str, textbook_release_sha: str, audit_key: str) -> str:
    """Build the intake artifact name encoding session, release prefix, and audit_key."""
    return f"lab-audit-s{session}-rel-{textbook_release_sha[:12]}-key-{audit_key}"


def biweekly_period_start(now: datetime) -> str:
    """Return UTC timestamp string for the start of the preceding biweekly audit window."""
    utc_now = now.astimezone(timezone.utc)
    first_of_month = utc_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if utc_now.day < 16:
        prev_month_last_day = first_of_month - timedelta(days=1)
        start = prev_month_last_day.replace(day=16)
    else:
        start = first_of_month
    return start.strftime("%Y-%m-%d 00:00 UTC")


def git_has_recent_workbook_commits(since_utc: str, *, root: Path = ROOT) -> bool:
    """Return True if watched workbook paths have at least one git commit since since_utc."""
    output = subprocess.check_output(
        [
            "git",
            "log",
            "-1",
            "--format=%H",
            f"--since={since_utc}",
            "--",
            *WATCHED_WORKBOOK_PATHS,
        ],
        cwd=root,
        text=True,
    )
    return bool(output.strip())


def git_head_sha(root: Path = ROOT) -> str:
    """Return current git HEAD commit SHA."""
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _agent_job_succeeded(run_id: int, api_read: Callable[[str], Any], repo: str) -> bool:
    jobs = api_read(f"repos/{repo}/actions/runs/{int(run_id)}/jobs?per_page=100").get("jobs", [])
    return any(
        job.get("name") == "agent" and job.get("conclusion") == "success"
        for job in jobs
    )


def _parse_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 UTC GitHub timestamp, returning None if absent or malformed."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _list_workflow_runs(
    *,
    api_read: Callable[[str], Any],
    repo: str,
    now: datetime,
    per_page: int = RUNS_PER_PAGE,
    max_pages: int = MAX_RUN_PAGES,
) -> list[dict[str, Any]]:
    """Fetch paginated lab-audit runs covering the 30-day artifact retention window."""
    cutoff = now.astimezone(timezone.utc) - RUN_HISTORY_LOOKBACK
    collected: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for page in range(1, max_pages + 1):
        payload = api_read(
            f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
            f"?per_page={per_page}&page={page}"
        )
        raw_runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else []
        if not raw_runs:
            break
        reached_cutoff = False
        for run in raw_runs:
            created = _parse_timestamp(str(run.get("created_at") or ""))
            if created is not None and created < cutoff:
                reached_cutoff = True
            run_id = run.get("id")
            if run_id in seen_ids:
                continue
            seen_ids.add(run_id)
            collected.append(run)
        if len(raw_runs) < per_page or reached_cutoff:
            break
    return collected


def collect_audit_history(
    *,
    api_read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect [lab audit] issues and recent successful runs for audited keys and recency."""
    audited_keys: set[str] = set()
    last_audited_by_session: dict[str, str] = {}
    audited_releases_by_session: dict[str, set[str]] = {}
    latest_release_prefix: str | None = None

    issues = api_read(f"repos/{repo}/issues?state=all&per_page=100")
    if isinstance(issues, list):
        for issue in issues:
            if not isinstance(issue, dict) or not is_trusted_issue(issue):
                continue
            title = str(issue.get("title") or "")
            if not title.startswith("[lab audit]"):
                continue
            body = str(issue.get("body") or "")
            for match in ISSUE_KEY_RE.finditer(body):
                key = match.group(1) or match.group(2)
                if key:
                    audited_keys.add(key)

    reference_time = now if now is not None else datetime.now(timezone.utc)
    runs = _list_workflow_runs(api_read=api_read, repo=repo, now=reference_time)
    for run in runs:
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        run_id = int(run["id"])
        artifacts_payload = api_read(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=30")
        artifacts = (
            artifacts_payload.get("artifacts", [])
            if isinstance(artifacts_payload, dict)
            else []
        )
        matched = []
        for artifact in artifacts:
            m = ARTIFACT_RE.match(str(artifact.get("name") or ""))
            if m:
                matched.append((m.group(1), m.group(2), m.group(3)))
        if not matched:
            continue
        if not _agent_job_succeeded(run_id, api_read, repo):
            continue
        created_at = str(run.get("created_at") or "")
        for session, rel_prefix, key in matched:
            audited_keys.add(key)
            audited_releases_by_session.setdefault(session, set()).add(rel_prefix)
            if latest_release_prefix is None:
                latest_release_prefix = rel_prefix
            prev = last_audited_by_session.get(session)
            if prev is None or created_at > prev:
                last_audited_by_session[session] = created_at

    return {
        "audited_keys": audited_keys,
        "last_audited_by_session": last_audited_by_session,
        "audited_releases_by_session": audited_releases_by_session,
        "latest_release_prefix": latest_release_prefix,
    }


def _normalize_session_input(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) == 1 and cleaned.isdigit():
        return f"0{cleaned}"
    return cleaned


def select_audit_work(
    *,
    root: Path = ROOT,
    requested_session: str = "",
    force: bool = False,
    event_name: str = "workflow_dispatch",
    labs_head_sha: str,
    textbook_release_sha: str,
    now: datetime,
    has_recent_labs_commits: Callable[[str], bool] | None = None,
    api_read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
) -> dict[str, Any]:
    """Choose at most one session to audit, enforcing validation, trigger gate, and dedup."""
    sessions = discover_sessions(root)
    if not sessions:
        return {
            "run": False,
            "invalid_input": True,
            "reason": "No valid Solutions/SessionNN.lean + Exercises/SessionNN.lean pairs found.",
        }

    if requested_session.strip():
        session = _normalize_session_input(requested_session)
        if session not in sessions:
            return {
                "run": False,
                "invalid_input": True,
                "reason": (
                    f"Invalid session '{requested_session.strip()}': expected one of "
                    f"{', '.join(sessions)} with matching Exercises/ and Solutions/ files."
                ),
            }
        history = (
            {"audited_keys": set()}
            if force
            else collect_audit_history(api_read=api_read, repo=repo, now=now)
        )
        audit_key = compute_audit_key(labs_head_sha, textbook_release_sha, session)
        if not force and audit_key in history["audited_keys"]:
            return {
                "run": False,
                "invalid_input": False,
                "session": session,
                "audit_key": audit_key,
                "labs_head_sha": labs_head_sha,
                "textbook_release_sha": textbook_release_sha,
                "reason": (
                    f"Audit skipped: session {session} already audited for labs "
                    f"{labs_head_sha[:12]} and textbook {textbook_release_sha[:12]}."
                ),
            }
        return {
            "run": True,
            "invalid_input": False,
            "session": session,
            "audit_key": audit_key,
            "labs_head_sha": labs_head_sha,
            "textbook_release_sha": textbook_release_sha,
            "artifact_name": artifact_name_for(session, textbook_release_sha, audit_key),
            "trigger_reason": "manual session dispatch" + (" (forced)" if force else ""),
        }

    history = collect_audit_history(api_read=api_read, repo=repo, now=now)
    rel_prefix = textbook_release_sha[:12]
    audited_releases = history["audited_releases_by_session"]

    def _audited_for_current_release(session_id: str) -> bool:
        return (
            rel_prefix in audited_releases.get(session_id, set())
            or compute_audit_key(labs_head_sha, textbook_release_sha, session_id)
            in history["audited_keys"]
        )

    textbook_changed = any(not _audited_for_current_release(s) for s in sessions)

    labs_changed = True
    trigger_reason = "manual dispatch (round-robin)"
    if event_name == "schedule" and not force:
        commit_checker = has_recent_labs_commits or (
            lambda since: git_has_recent_workbook_commits(since, root=root)
        )
        labs_changed = commit_checker(biweekly_period_start(now))
        if not labs_changed and not textbook_changed:
            return {
                "run": False,
                "invalid_input": False,
                "labs_head_sha": labs_head_sha,
                "textbook_release_sha": textbook_release_sha,
                "reason": (
                    "Audit skipped: neither pl-semantics-labs workbook files nor "
                    "upstream textbook release.json changed."
                ),
            }
        reasons = []
        if labs_changed:
            reasons.append("workbook commits in current period")
        if textbook_changed:
            reasons.append(f"textbook release changed ({rel_prefix})")
        trigger_reason = "; ".join(reasons)

    last_audited = history["last_audited_by_session"]
    ordered = sorted(
        sessions,
        key=lambda s: (s in last_audited, last_audited.get(s, ""), s),
    )

    selected = ordered[0]
    if not force:
        for candidate in ordered:
            if event_name == "schedule" and not labs_changed and _audited_for_current_release(candidate):
                continue
            candidate_key = compute_audit_key(labs_head_sha, textbook_release_sha, candidate)
            if candidate_key not in history["audited_keys"]:
                selected = candidate
                break

    audit_key = compute_audit_key(labs_head_sha, textbook_release_sha, selected)
    if not force and audit_key in history["audited_keys"]:
        return {
            "run": False,
            "invalid_input": False,
            "session": selected,
            "audit_key": audit_key,
            "labs_head_sha": labs_head_sha,
            "textbook_release_sha": textbook_release_sha,
            "reason": (
                f"Audit skipped: all sessions already audited for labs "
                f"{labs_head_sha[:12]} and textbook {textbook_release_sha[:12]}."
            ),
        }

    return {
        "run": True,
        "invalid_input": False,
        "session": selected,
        "audit_key": audit_key,
        "labs_head_sha": labs_head_sha,
        "textbook_release_sha": textbook_release_sha,
        "artifact_name": artifact_name_for(selected, textbook_release_sha, audit_key),
        "trigger_reason": trigger_reason,
    }


def run_cli(
    argv: list[str] | None = None,
    *,
    root: Path = ROOT,
    env: Mapping[str, str] | None = None,
    fetch_release: Callable[[], str] = fetch_release_commit,
    api_read: Callable[[str], Any] = gh_api_get,
    now: datetime | None = None,
) -> dict[str, Any]:
    """CLI entrypoint supporting dependency injection for unit tests."""
    env_map = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", default=env_map.get("AUDIT_SESSION", ""))
    parser.add_argument(
        "--force",
        action="store_true",
        default=env_map.get("AUDIT_FORCE", "").strip().lower() == "true",
    )
    parser.add_argument("--write-intake", type=Path, help="Write JSON intake payload when run=true")
    args = parser.parse_args(argv)

    labs_head_sha = env_map.get("GITHUB_SHA") or git_head_sha(root)
    textbook_release_sha = fetch_release()
    event_name = env_map.get("GITHUB_EVENT_NAME", "workflow_dispatch")
    repo = env_map.get("GITHUB_REPOSITORY", REPO)

    decision = select_audit_work(
        root=root,
        requested_session=args.session,
        force=args.force,
        event_name=event_name,
        labs_head_sha=labs_head_sha,
        textbook_release_sha=textbook_release_sha,
        now=now or datetime.now(timezone.utc),
        api_read=api_read,
        repo=repo,
    )

    output_path = env_map.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"run={'true' if decision['run'] else 'false'}\n")
            for field in ("session", "audit_key", "labs_head_sha", "textbook_release_sha", "artifact_name"):
                if field in decision:
                    handle.write(f"{field}={decision[field]}\n")

    summary_path = env_map.get("GITHUB_STEP_SUMMARY")
    if not decision["run"]:
        reason = decision["reason"]
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as handle:
                prefix = "**Audit blocked (invalid input, $0 AI cost)**" if decision.get("invalid_input") else "**Audit skipped ($0 AI cost)**"
                handle.write(f"{prefix} · {reason}\n")
        if decision.get("invalid_input"):
            print(f"ERROR: {reason}", file=sys.stderr)
            raise SystemExit(1)
        print(reason)
        return decision

    if args.write_intake:
        args.write_intake.parent.mkdir(parents=True, exist_ok=True)
        args.write_intake.write_text(json.dumps(decision, indent=2) + "\n", encoding="utf-8")

    print(
        f"Selected Session {decision['session']} "
        f"(key={decision['audit_key'][:12]}, trigger={decision['trigger_reason']})"
    )
    return decision


def main() -> None:
    run_cli()


if __name__ == "__main__":
    main()
