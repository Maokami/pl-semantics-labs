"""Recover transient infrastructure-start workflow failures from trusted wakeups.

Enforces v0.4.1 invariants:
- Recovery actions run ONLY on ``schedule`` or ``workflow_dispatch`` events.
- At most ``MAX_REQUESTS = 3`` rerun requests per commit SHA.
- Only automated runs on ``main`` failing in runner/container startup within
  6 hours (and on ``run_attempt == 1``) are retried once.
- ``RECONCILE_DRY_RUN`` defaults to ``true`` so pilot runs preview safely.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
from typing import Any, Callable, Iterator, Mapping

from audit_capacity import actions_timestamp, gh_api_get, human_actor, infra_start_failure
from check_upstream_drift import TRUSTED_ISSUE_BOTS, gh_api_call

REPO = "Maokami/pl-semantics-labs"
BASE = "main"
MAX_REQUESTS = 3
RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 10
INFRA_RERUN_WINDOW = timedelta(hours=6)
TRUSTED_WAKEUP_EVENTS = frozenset({"schedule", "workflow_dispatch"})
AUTOMATED_EVENTS = frozenset({"push", "schedule", "issues", "issue_comment", "workflow_run"})
RECONCILABLE_WORKFLOWS: tuple[str, ...] = (
    "lab-audit.lock.yml",
    "maintenance-triage.lock.yml",
    "upstream-drift.yml",
)


def trusted_wakeup(env: Mapping[str, str] = os.environ) -> bool:
    """Return True iff the trigger event is schedule or human workflow_dispatch (v0.4.1)."""
    event = env.get("GITHUB_EVENT_NAME")
    if event == "schedule":
        return True
    if event == "workflow_dispatch":
        return human_actor(env.get("GITHUB_ACTOR", ""))
    return False


def is_dry_run(env: Mapping[str, str] = os.environ) -> bool:
    """Return True unless RECONCILE_DRY_RUN is explicitly set to 'false'."""
    raw = (env.get("RECONCILE_DRY_RUN") or "").strip().lower()
    if not raw:
        return True
    return raw != "false"


def is_automated_run(run: dict[str, Any]) -> bool:
    """Return True if a workflow run was initiated automatically (not by a human dispatch)."""
    event = str(run.get("event") or "")
    if event in AUTOMATED_EVENTS:
        return True
    actor = str((run.get("actor") or {}).get("login") or "")
    return event == "workflow_dispatch" and actor in TRUSTED_ISSUE_BOTS


def report(message: str, *, summary_path: str | None = None) -> None:
    """Print reconciliation line and append it to GITHUB_STEP_SUMMARY when set."""
    print(message, flush=True)
    target = summary_path if summary_path is not None else os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with Path(target).open("a", encoding="utf-8") as handle:
            print(message, file=handle)


@contextmanager
def isolate(label: str, errors: list[str], *, summary_path: str | None = None) -> Iterator[None]:
    """Isolate per-workflow API failures so other workflows still reconcile."""
    try:
        yield
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        errors.append(label)
        report(
            f"{label} · {type(exc).__name__}; check API access and retry.",
            summary_path=summary_path,
        )


def _same_repo_main_runs(runs: list[dict[str, Any]], repo: str) -> list[dict[str, Any]]:
    return [
        run
        for run in runs
        if run.get("head_branch") == BASE
        and (run.get("head_repository") or {}).get("full_name") == repo
    ]


def _prior_reruns_for_sha(runs: list[dict[str, Any]], head_sha: str) -> int:
    return sum(
        max(0, int(run.get("run_attempt", 1)) - 1)
        for run in runs
        if run.get("head_sha") == head_sha
    )


def _list_workflow_runs(
    workflow: str,
    *,
    api_get: Callable[[str], Any],
    repo: str,
    per_page: int = RUNS_PER_PAGE,
    max_pages: int = MAX_RUN_PAGES,
) -> list[dict[str, Any]]:
    """Fetch paginated main-branch workflow runs up to max_pages."""
    collected: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for page in range(1, max_pages + 1):
        payload = api_get(
            f"repos/{repo}/actions/workflows/{workflow}/runs"
            f"?branch={BASE}&per_page={per_page}&page={page}"
        )
        raw_runs = payload.get("workflow_runs") or []
        if not raw_runs:
            break
        for run in raw_runs:
            run_id = run.get("id")
            if run_id in seen_ids:
                continue
            seen_ids.add(run_id)
            collected.append(run)
        if len(raw_runs) < per_page:
            break
    return collected


def plan_reruns(
    head_sha: str,
    now: datetime,
    *,
    env: Mapping[str, str] = os.environ,
    api_get: Callable[[str], Any] = gh_api_get,
    repo: str = REPO,
    workflows: tuple[str, ...] = RECONCILABLE_WORKFLOWS,
    errors: list[str] | None = None,
) -> list[tuple[str, int, str]]:
    """Return planned ('rerun', run_id, workflow_file) actions obeying v0.4.1 invariants."""
    if not trusted_wakeup(env):
        return []

    error_list = [] if errors is None else errors
    ai_mode = (env.get("LABS_AI_MODE") or "auto").strip()
    summary_path = env.get("GITHUB_STEP_SUMMARY")

    # Pass 1: collect same-repo main runs and sum prior reruns on head_sha across all workflows.
    runs_by_workflow: dict[str, list[dict[str, Any]]] = {}
    total_prior = 0
    for workflow in workflows:
        with isolate(workflow, error_list, summary_path=summary_path):
            raw_runs = _list_workflow_runs(workflow, api_get=api_get, repo=repo)
            runs = _same_repo_main_runs(raw_runs, repo)
            runs_by_workflow[workflow] = runs
            total_prior += _prior_reruns_for_sha(runs, head_sha)

    # Pass 2: plan eligible reruns without exceeding cross-workflow MAX_REQUESTS per SHA.
    planned: list[tuple[str, int, str]] = []
    for workflow in workflows:
        if total_prior + len(planned) >= MAX_REQUESTS:
            break
        if workflow.endswith(".lock.yml") and ai_mode != "auto":
            continue
        runs = runs_by_workflow.get(workflow)
        if not runs:
            continue

        with isolate(workflow, error_list, summary_path=summary_path):
            latest = runs[0]
            created = actions_timestamp(latest["created_at"])
            age = now - created
            if (
                is_automated_run(latest)
                and latest.get("head_sha") == head_sha
                and latest.get("status") == "completed"
                and latest.get("conclusion") == "failure"
                and int(latest.get("run_attempt", 1)) == 1
                and timedelta(0) <= age <= INFRA_RERUN_WINDOW
                and infra_start_failure(int(latest["id"]), read=api_get, repo=repo)
            ):
                planned.append(("rerun", int(latest["id"]), workflow))

    return planned


def execute_rerun(
    run_id: int,
    *,
    repo: str = REPO,
    api_call: Callable[..., Any] = gh_api_call,
) -> None:
    """Trigger a GitHub Actions rerun for an infrastructure-failed run."""
    api_call("POST", f"repos/{repo}/actions/runs/{int(run_id)}/rerun", {})


def main(
    *,
    env: Mapping[str, str] = os.environ,
    api_get: Callable[[str], Any] = gh_api_get,
    api_call: Callable[..., Any] = gh_api_call,
    now: datetime | None = None,
) -> None:
    repo = env.get("GITHUB_REPOSITORY", REPO)
    dry = is_dry_run(env)
    summary_path = env.get("GITHUB_STEP_SUMMARY")

    if not trusted_wakeup(env):
        event = env.get("GITHUB_EVENT_NAME") or "unknown"
        report(
            f"Reconcile skipped · untrusted wakeup event '{event}' (requires schedule or workflow_dispatch).",
            summary_path=summary_path,
        )
        return

    head_sha = api_get(f"repos/{repo}/commits/{BASE}")["sha"]
    current_time = now or datetime.now(timezone.utc)
    errors: list[str] = []
    actions = plan_reruns(
        head_sha,
        current_time,
        env=env,
        api_get=api_get,
        repo=repo,
        errors=errors,
    )
    if not actions and not errors:
        report(
            "Dry run · No reconciliation action." if dry else "No reconciliation action.",
            summary_path=summary_path,
        )
    for action, run_id, workflow in actions:
        with isolate(f"{workflow}#{run_id}", errors, summary_path=summary_path):
            if not dry:
                execute_rerun(run_id, repo=repo, api_call=api_call)
            prefix = "Dry run" if dry else "Requested"
            report(
                f"{prefix} · {action} run {run_id} ({workflow})",
                summary_path=summary_path,
            )
    if errors:
        raise RuntimeError("Incomplete reconciliation: " + ", ".join(errors))


if __name__ == "__main__":
    main()
