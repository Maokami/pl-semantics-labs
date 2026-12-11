"""Gate AI workflow execution on kill switch, credentials, failure hold, and daily cap."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable, Mapping

REPO = "Maokami/pl-semantics-labs"
WORKFLOW_FILE = "lab-audit.lock.yml"
DEFAULT_MODE_VAR = "LABS_AI_MODE"
DEFAULT_FORCE_VAR = "AUDIT_FORCE"
FAILURE_HOLD_WINDOW = timedelta(hours=24)
DAILY_HISTORY_LOOKBACK = timedelta(days=1)
DEFAULT_DAILY_AUTOMATIC_LIMIT = 2
CLAUDE_EXECUTION_STEP = "Execute Claude Code CLI"
INFRA_STARTUP_JOBS = frozenset({"agent", "Check upstream textbook drift"})
INFRA_STARTUP_STEPS = frozenset({"Download container images", "Set up job"})
INTAKE_VALIDATION_STEP = ("pre_activation", "Select audit session")
INTAKE_VALIDATION_STEPS = frozenset(
    {
        ("pre_activation", "Select audit session"),
        ("pre_activation", "Validate sync scope"),
        ("pre_activation", "Collect maintenance queue snapshot"),
    }
)
HISTORY_UNAVAILABLE = (
    "Actions run history is unavailable. "
    "Check GitHub status, API rate limits, and actions:read access."
)


def actions_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 GitHub Actions UTC timestamp."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def gh_api_get(path: str) -> Any:
    """Read a JSON payload from GitHub REST API via gh cli."""
    output = subprocess.check_output(["gh", "api", path], text=True)
    return json.loads(output)


def human_actor(actor: str) -> bool:
    """Return True for a non-empty non-bot GitHub actor login."""
    return bool(actor) and not actor.endswith("[bot]")


def human_dispatch(event: str | None, actor: str) -> bool:
    """Return True when triggered manually by a human via workflow_dispatch."""
    return event == "workflow_dispatch" and human_actor(actor)


def _failed_jobs_and_steps(
    jobs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    failed_jobs = [job for job in jobs if job.get("conclusion") == "failure"]
    failures = [
        (job["name"], step["name"])
        for job in failed_jobs
        for step in job.get("steps", [])
        if step.get("conclusion") == "failure"
    ]
    return failed_jobs, failures


def _is_infra_start_failure(
    jobs: list[dict[str, Any]],
    *,
    startup_jobs: frozenset[str] = INFRA_STARTUP_JOBS,
) -> bool:
    failed_jobs, failures = _failed_jobs_and_steps(jobs)
    startup_steps = {
        (job_name, step_name)
        for job_name in startup_jobs
        for step_name in INFRA_STARTUP_STEPS
    }
    allowed_failed_jobs = startup_jobs | {"conclusion"}
    return (
        any(failure in startup_steps for failure in failures)
        and all(
            failure in startup_steps or failure == ("conclusion", "Handle agent failure")
            for failure in failures
        )
        and all(job["name"] in allowed_failed_jobs for job in failed_jobs)
    )


def _is_pre_activation_input_failure(jobs: list[dict[str, Any]]) -> bool:
    """Return True if failure occurred solely in pre_activation intake before agent started."""
    failed_jobs, failures = _failed_jobs_and_steps(jobs)
    agent_started = any(
        job.get("name") == "agent" and job.get("conclusion") not in {None, "skipped"}
        for job in jobs
    )
    return (
        not agent_started
        and bool(failed_jobs)
        and all(job["name"] == "pre_activation" for job in failed_jobs)
        and bool(failures)
        and all(failure in INTAKE_VALIDATION_STEPS for failure in failures)
    )


def infra_start_failure(
    run_id: int,
    *,
    read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    startup_jobs: frozenset[str] = INFRA_STARTUP_JOBS,
) -> bool:
    """Return True if a failed run failed only in container/runner startup steps."""
    jobs = read(f"repos/{repo}/actions/runs/{int(run_id)}/jobs?per_page=100")["jobs"]
    return _is_infra_start_failure(jobs, startup_jobs=startup_jobs)


def non_blocking_failure(
    run_id: int,
    *,
    read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
) -> bool:
    """Return True if a failed run should not trigger the 24-hour revision failure hold."""
    jobs = read(f"repos/{repo}/actions/runs/{int(run_id)}/jobs?per_page=100")["jobs"]
    return _is_infra_start_failure(jobs) or _is_pre_activation_input_failure(jobs)


def recent_failure_hold(
    head_sha: str,
    now: datetime,
    *,
    read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    workflow_file: str = WORKFLOW_FILE,
) -> tuple[dict[str, Any], datetime] | None:
    """Return (failed_run, hold_until) if head_sha failed non-infra within 24 hours."""
    since = now - FAILURE_HOLD_WINDOW
    page = 1
    while True:
        payload = read(
            f"repos/{repo}/actions/workflows/{workflow_file}/runs?per_page=50&page={page}"
        )
        runs = payload["workflow_runs"]
        for run in runs:
            created = actions_timestamp(run["created_at"])
            if created < since:
                return None
            if (
                run.get("conclusion") == "failure"
                and run.get("head_sha") == head_sha
                and not non_blocking_failure(int(run["id"]), read=read, repo=repo)
            ):
                return run, created + FAILURE_HOLD_WINDOW
        if len(runs) < 50:
            return None
        page += 1


def _count_automatic_agent_attempts_today(
    run: dict[str, Any],
    midnight: datetime,
    *,
    read: Callable[[str], Any],
    repo: str,
) -> int:
    run_id = int(run["id"])
    last_attempt = int(run.get("run_attempt", 1))
    completed_attempts = last_attempt if run.get("status") == "completed" else last_attempt - 1
    count = 0
    for attempt in range(1, completed_attempts + 1):
        if attempt == 1:
            actor_login = (run.get("actor") or {}).get("login", "")
            if human_dispatch(run.get("event"), actor_login):
                continue
        else:
            attempt_record = read(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")
            actor_login = (attempt_record.get("triggering_actor") or {}).get("login", "")
            if human_actor(actor_login):
                continue

        jobs_path = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
        jobs = read(jobs_path)["jobs"]
        executed_today = any(
            step.get("name") == CLAUDE_EXECUTION_STEP
            and step.get("conclusion") != "skipped"
            and step.get("started_at")
            and actions_timestamp(step["started_at"]) >= midnight
            for job in jobs
            if job.get("name") == "agent"
            for step in job.get("steps", [])
        )
        if executed_today:
            count += 1
    return count


def daily_limit_reached(
    midnight: datetime,
    limit: int,
    *,
    read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    workflow_file: str = WORKFLOW_FILE,
) -> bool:
    """Return True if UTC automatic agent runs have reached limit since midnight."""
    oldest = midnight - DAILY_HISTORY_LOOKBACK
    seen_runs: set[int] = set()
    count = 0
    page = 1
    while True:
        payload = read(
            f"repos/{repo}/actions/workflows/{workflow_file}/runs?per_page=50&page={page}"
        )
        runs = payload["workflow_runs"]
        reached_oldest = False
        for run in runs:
            if actions_timestamp(run["created_at"]) < oldest:
                reached_oldest = True
                break
            updated = run.get("updated_at") or run["created_at"]
            if actions_timestamp(updated) < midnight:
                continue
            run_id = int(run["id"])
            if run_id in seen_runs:
                continue
            seen_runs.add(run_id)
            count += _count_automatic_agent_attempts_today(
                run, midnight, read=read, repo=repo
            )
            if count >= limit:
                return True
        if reached_oldest or len(runs) < 50:
            return False
        page += 1


def hold_reason(
    env: Mapping[str, str],
    now: datetime,
    *,
    read: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    workflow_file: str = WORKFLOW_FILE,
    daily_limit: int | None = None,
    mode_var: str = DEFAULT_MODE_VAR,
    force_var: str = DEFAULT_FORCE_VAR,
) -> str | None:
    """Return a human-readable hold reason, or None if the workflow may proceed."""
    mode = (env.get(mode_var) or "auto").strip()
    if mode != "auto":
        return f"{mode_var}={mode}. AI workflow ({workflow_file}) is paused; run manual checks instead."

    if env.get("HAS_KEY") != "true":
        return "ANTHROPIC_API_KEY is not configured; skipping AI workflow."

    force = env.get(force_var, "").strip().lower() == "true"
    if force:
        return None

    head_sha = env.get("GITHUB_SHA", "")
    is_manual_dispatch = human_dispatch(
        env.get("GITHUB_EVENT_NAME"),
        env.get("GITHUB_ACTOR", ""),
    )
    raw_limit = env.get("AUDIT_DAILY_LIMIT", "").strip()
    if raw_limit.isdigit():
        effective_limit = int(raw_limit)
    elif daily_limit is not None:
        effective_limit = daily_limit
    else:
        effective_limit = DEFAULT_DAILY_AUTOMATIC_LIMIT

    try:
        if head_sha:
            failure = recent_failure_hold(
                head_sha,
                now,
                read=read,
                repo=repo,
                workflow_file=workflow_file,
            )
            if failure is not None:
                run, _ = failure
                return (
                    f"{workflow_file} failed on this revision during the past 24 hours "
                    f"({run.get('html_url', run.get('id'))}). Set force=true to override."
                )

        if not is_manual_dispatch and effective_limit > 0:
            midnight = now.astimezone(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            if daily_limit_reached(
                midnight,
                effective_limit,
                read=read,
                repo=repo,
                workflow_file=workflow_file,
            ):
                return (
                    f"UTC daily automatic run limit ({effective_limit}) reached for {workflow_file}. "
                    "Automatic runs resume after 00:00 UTC."
                )
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        return HISTORY_UNAVAILABLE

    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for generalized per-workflow capacity gating."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow-file", default=WORKFLOW_FILE)
    parser.add_argument("--daily-limit", type=int, default=DEFAULT_DAILY_AUTOMATIC_LIMIT)
    parser.add_argument("--mode-var", default=DEFAULT_MODE_VAR)
    parser.add_argument("--force-var", default=DEFAULT_FORCE_VAR)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", REPO))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    reason = hold_reason(
        os.environ,
        datetime.now(timezone.utc),
        repo=args.repo,
        workflow_file=args.workflow_file,
        daily_limit=args.daily_limit,
        mode_var=args.mode_var,
        force_var=args.force_var,
    )
    ready = reason is None

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"ready={'true' if ready else 'false'}\n")
            if reason:
                handle.write(f"hold_reason={reason}\n")

    if reason:
        print(reason)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as handle:
                handle.write(
                    f"**AI workflow held ($0 AI cost)** · {reason}\n\n"
                    "Deterministic workbook checks (`lake build`, `tools/starters.py`, "
                    "`tools/check_labs.py`, `tools/readings.py`, `tools/check_upstream_drift.py`) "
                    "remain available without AI capacity.\n"
                )


if __name__ == "__main__":
    main()
