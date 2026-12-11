"""Unit tests for tools/automation_reconcile.py (v0.4.1 wakeup & cap invariants)."""

from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

REPO = "Maokami/pl-semantics-labs"
HEAD = "1b9102ca3d798c7e3fece497d34ad74057f1151e"
NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _infra_jobs():
    return {
        "jobs": [
            {
                "name": "agent",
                "conclusion": "failure",
                "steps": [{"name": "Download container images", "conclusion": "failure"}],
            },
            {
                "name": "conclusion",
                "conclusion": "failure",
                "steps": [{"name": "Handle agent failure", "conclusion": "failure"}],
            },
        ]
    }


def _drift_infra_jobs():
    return {
        "jobs": [
            {
                "name": "Check upstream textbook drift",
                "conclusion": "failure",
                "steps": [{"name": "Set up job", "conclusion": "failure"}],
            }
        ]
    }


def _agent_logic_failure_jobs():
    return {
        "jobs": [
            {
                "name": "agent",
                "conclusion": "failure",
                "steps": [{"name": "Execute Claude Code CLI", "conclusion": "failure"}],
            }
        ]
    }


def _run(run_id=101, **overrides):
    data = {
        "id": run_id,
        "head_branch": "main",
        "head_repository": {"full_name": REPO},
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "failure",
        "event": "schedule",
        "actor": {"login": "github-actions[bot]"},
        "run_attempt": 1,
        "created_at": "2026-12-11T09:00:00Z",
    }
    data.update(overrides)
    return data


class AutomationReconcileTests(unittest.TestCase):
    def test_v041_trusted_wakeup_only_schedule_and_workflow_dispatch(self):
        import automation_reconcile as ar

        self.assertTrue(ar.trusted_wakeup({"GITHUB_EVENT_NAME": "schedule"}))
        self.assertTrue(
            ar.trusted_wakeup({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_ACTOR": "Maokami"})
        )

        # Must 3a: bot-dispatched or actor-less workflow_dispatch must NOT be trusted
        for bot_actor in ("maokami-pl-textbook[bot]", "github-actions[bot]", ""):
            with self.subTest(bot_actor=bot_actor):
                self.assertFalse(
                    ar.trusted_wakeup(
                        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_ACTOR": bot_actor}
                    )
                )
        self.assertFalse(ar.trusted_wakeup({"GITHUB_EVENT_NAME": "workflow_dispatch"}))

        for event in ("workflow_run", "issues", "issue_comment", "pull_request", "push", ""):
            with self.subTest(untrusted=event):
                self.assertFalse(
                    ar.trusted_wakeup({"GITHUB_EVENT_NAME": event, "GITHUB_ACTOR": "Maokami"})
                )
        self.assertFalse(ar.trusted_wakeup({}))

    def test_reconcile_dry_run_defaults_to_true(self):
        import automation_reconcile as ar

        self.assertTrue(ar.is_dry_run({}))
        self.assertTrue(ar.is_dry_run({"RECONCILE_DRY_RUN": ""}))
        self.assertTrue(ar.is_dry_run({"RECONCILE_DRY_RUN": "true"}))
        self.assertTrue(ar.is_dry_run({"RECONCILE_DRY_RUN": "1"}))
        self.assertFalse(ar.is_dry_run({"RECONCILE_DRY_RUN": "false"}))
        self.assertFalse(ar.is_dry_run({"RECONCILE_DRY_RUN": "FALSE"}))

    def test_plans_infra_rerun_only_on_trusted_wakeup(self):
        import automation_reconcile as ar

        def fake_get(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": [_run(101)]}
            if "/runs/101/jobs" in path:
                return _infra_jobs()
            if "/runs?" in path:
                return {"workflow_runs": []}
            raise AssertionError(f"Unexpected path: {path}")

        # Untrusted wakeup plans nothing even if infra failure exists
        untrusted_actions = ar.plan_reruns(
            HEAD, NOW, env={"GITHUB_EVENT_NAME": "workflow_run", "LABS_AI_MODE": "auto"}, api_get=fake_get
        )
        self.assertEqual(untrusted_actions, [])

        # Trusted schedule plans 1 rerun
        trusted_actions = ar.plan_reruns(
            HEAD, NOW, env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"}, api_get=fake_get
        )
        self.assertEqual(trusted_actions, [("rerun", 101, "lab-audit.lock.yml")])

    def test_skips_non_infra_old_human_or_already_retried_runs(self):
        import automation_reconcile as ar

        cases = [
            ("non-infra failure", [_run(201)], _agent_logic_failure_jobs()),
            ("older than 6h", [_run(202, created_at="2026-12-11T05:59:59Z")], _infra_jobs()),
            ("already attempt 2", [_run(203, run_attempt=2)], _infra_jobs()),
            ("human workflow_dispatch", [_run(204, event="workflow_dispatch", actor={"login": "Maokami"})], _infra_jobs()),
            ("different head sha", [_run(205, head_sha="0" * 40)], _infra_jobs()),
            ("in progress", [_run(206, status="in_progress", conclusion=None)], _infra_jobs()),
        ]
        for label, runs, jobs in cases:
            with self.subTest(case=label):
                def fake_get(path: str, _runs=runs, _jobs=jobs):
                    if "lab-audit.lock.yml/runs" in path:
                        return {"workflow_runs": _runs}
                    if "/jobs" in path:
                        return _jobs
                    return {"workflow_runs": []}

                actions = ar.plan_reruns(
                    HEAD,
                    NOW,
                    env={
                        "GITHUB_EVENT_NAME": "workflow_dispatch",
                        "GITHUB_ACTOR": "Maokami",
                        "LABS_AI_MODE": "auto",
                    },
                    api_get=fake_get,
                )
                self.assertEqual(actions, [])

    def test_enforces_max_requests_per_sha_cap(self):
        import automation_reconcile as ar

        # 3 prior rerun attempts on the same SHA -> cap reached (MAX_REQUESTS = 3)
        runs = [
            _run(304, run_attempt=1),
            _run(303, run_attempt=2),
            _run(302, run_attempt=2),
            _run(301, run_attempt=2),
        ]

        def fake_get(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": runs}
            if "/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        actions = ar.plan_reruns(
            HEAD, NOW, env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"}, api_get=fake_get
        )
        self.assertEqual(actions, [])

    def test_paginates_run_history_for_max_requests_cap(self):
        import automation_reconcile as ar

        page1_runs = [_run(9000, run_attempt=1)] + [
            _run(9000 - i, conclusion="success", run_attempt=1) for i in range(1, 100)
        ]
        page2_runs = [
            _run(8003, conclusion="success", run_attempt=2),
            _run(8002, conclusion="success", run_attempt=2),
            _run(8001, conclusion="success", run_attempt=2),
        ]
        seen_paths: list[str] = []

        def fake_get(path: str):
            seen_paths.append(path)
            if "lab-audit.lock.yml/runs" in path:
                if path.endswith("&page=2"):
                    return {"workflow_runs": page2_runs}
                return {"workflow_runs": page1_runs}
            if "/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        actions = ar.plan_reruns(
            HEAD,
            NOW,
            env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
            api_get=fake_get,
        )
        self.assertEqual(actions, [])
        self.assertTrue(
            any("lab-audit.lock.yml/runs" in p and "per_page=100" in p and "page=2" in p for p in seen_paths),
            seen_paths,
        )

    def test_pagination_stops_on_empty_page_deduplicates_and_caps_pages(self):
        import automation_reconcile as ar

        # Case 1: Page 1 has 100 runs (last shifted to page 2 too), page 2 has only the duplicate
        # and 1 prior rerun -> duplicate must not double-count, so 2 total prior reruns leaves budget 1.
        shifted = _run(9101, conclusion="success", run_attempt=2)
        page1 = [_run(9200, run_attempt=1)] + [
            _run(9200 - i, conclusion="success", run_attempt=1) for i in range(1, 99)
        ] + [shifted]
        page2 = [shifted, _run(9100, conclusion="success", run_attempt=2)]

        def fake_get_shifted(path: str):
            if "lab-audit.lock.yml/runs" in path:
                if path.endswith("&page=2"):
                    return {"workflow_runs": page2}
                return {"workflow_runs": page1}
            if "/runs/9200/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        actions = ar.plan_reruns(
            HEAD,
            NOW,
            env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
            api_get=fake_get_shifted,
        )
        self.assertEqual(actions, [("rerun", 9200, "lab-audit.lock.yml")])

        # Case 2: Exact 100 runs on page 1 followed by empty page 2 terminates cleanly.
        empty_pages_seen: list[str] = []

        def fake_get_empty_p2(path: str):
            if "lab-audit.lock.yml/runs" in path:
                empty_pages_seen.append(path)
                if path.endswith("&page=2"):
                    return {"workflow_runs": []}
                return {
                    "workflow_runs": [_run(9300, run_attempt=1)]
                    + [_run(9300 - i, conclusion="success", run_attempt=1) for i in range(1, 100)]
                }
            if "/runs/9300/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        self.assertEqual(
            ar.plan_reruns(
                HEAD,
                NOW,
                env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
                api_get=fake_get_empty_p2,
            ),
            [("rerun", 9300, "lab-audit.lock.yml")],
        )
        self.assertEqual(len(empty_pages_seen), 2)

        # Case 3: Safety cap stops after MAX_RUN_PAGES (10) even if every page returns 100 runs.
        capped_pages: list[str] = []

        def fake_get_infinite(path: str):
            if "lab-audit.lock.yml/runs" in path:
                capped_pages.append(path)
                page_num = int(path.rsplit("page=", 1)[1])
                base_id = 100000 - page_num * 100
                return {
                    "workflow_runs": [
                        _run(base_id - i, conclusion="success", run_attempt=1)
                        for i in range(100)
                    ]
                }
            return {"workflow_runs": []}

        self.assertEqual(
            ar.plan_reruns(
                HEAD,
                NOW,
                env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
                api_get=fake_get_infinite,
            ),
            [],
        )
        self.assertEqual(len(capped_pages), 10)

    def test_enforces_cross_workflow_max_requests_cap_on_same_sha(self):
        import automation_reconcile as ar

        # Case 1 (Must 5a & Should 9): lab-audit already has 3 prior reruns (latest succeeded),
        # so maintenance-triage and upstream-drift must plan 0 reruns on the same SHA.
        prior_3_runs = [
            _run(604, conclusion="success", run_attempt=2),
            _run(603, conclusion="success", run_attempt=2),
            _run(602, conclusion="success", run_attempt=2),
        ]

        def fake_get_exhausted(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": prior_3_runs}
            if "maintenance-triage.lock.yml/runs" in path:
                return {"workflow_runs": [_run(610)]}
            if "upstream-drift.yml/runs" in path:
                return {"workflow_runs": [_run(620)]}
            if "/runs/610/jobs" in path:
                return _infra_jobs()
            if "/runs/620/jobs" in path:
                return _drift_infra_jobs()
            raise AssertionError(f"Unexpected path: {path}")

        self.assertEqual(
            ar.plan_reruns(
                HEAD,
                NOW,
                env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
                api_get=fake_get_exhausted,
            ),
            [],
        )

        # Case 2: 2 prior reruns across workflows -> at most 1 more rerun planned across remaining workflows.
        def fake_get_two_prior(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {
                    "workflow_runs": [
                        _run(701, conclusion="success", run_attempt=2),
                        _run(700, conclusion="success", run_attempt=2),
                    ]
                }
            if "maintenance-triage.lock.yml/runs" in path:
                return {"workflow_runs": [_run(710)]}
            if "upstream-drift.yml/runs" in path:
                return {"workflow_runs": [_run(720)]}
            if "/runs/710/jobs" in path:
                return _infra_jobs()
            if "/runs/720/jobs" in path:
                return _drift_infra_jobs()
            raise AssertionError(f"Unexpected path: {path}")

        self.assertEqual(
            ar.plan_reruns(
                HEAD,
                NOW,
                env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
                api_get=fake_get_two_prior,
            ),
            [("rerun", 710, "maintenance-triage.lock.yml")],
        )

        # Case 3: later workflow (upstream-drift.yml) holds 3 prior reruns -> first pass counts it
        # before lab-audit can plan a rerun.
        def fake_get_later_exhausted(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": [_run(801)]}
            if "upstream-drift.yml/runs" in path:
                return {
                    "workflow_runs": [
                        _run(820, conclusion="success", run_attempt=4),
                    ]
                }
            if "/runs/801/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        self.assertEqual(
            ar.plan_reruns(
                HEAD,
                NOW,
                env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "auto"},
                api_get=fake_get_later_exhausted,
            ),
            [],
        )

    def test_manual_ai_mode_skips_ai_workflow_reruns(self):
        import automation_reconcile as ar

        def fake_get(path: str):
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": [_run(401)]}
            if "upstream-drift.yml/runs" in path:
                return {"workflow_runs": [_run(402)]}
            if "/runs/401/jobs" in path:
                return _infra_jobs()
            if "/runs/402/jobs" in path:
                return _drift_infra_jobs()
            return {"workflow_runs": []}

        actions = ar.plan_reruns(
            HEAD, NOW, env={"GITHUB_EVENT_NAME": "schedule", "LABS_AI_MODE": "manual"}, api_get=fake_get
        )
        # AI workflow lab-audit.lock.yml skipped; non-AI upstream-drift.yml with real job name allowed
        self.assertEqual(actions, [("rerun", 402, "upstream-drift.yml")])

    def test_main_dry_run_live_rerun_untrusted_skip_and_error_isolation(self):
        import subprocess
        import tempfile
        import automation_reconcile as ar

        posted: list[tuple[str, str, object]] = []

        def fake_get(path: str):
            if path.endswith("/commits/main"):
                return {"sha": HEAD}
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": [_run(501)]}
            if "/runs/501/jobs" in path:
                return _infra_jobs()
            return {"workflow_runs": []}

        def fake_call(method: str, path: str, payload=None):
            posted.append((method, path, payload))
            return {}

        with tempfile.TemporaryDirectory() as td:
            summary = Path(td) / "summary.md"
            # Untrusted wakeup skips immediately
            ar.main(
                env={"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_STEP_SUMMARY": str(summary)},
                api_get=fake_get,
                api_call=fake_call,
                now=NOW,
            )
            self.assertEqual(posted, [])
            self.assertIn("untrusted wakeup", summary.read_text(encoding="utf-8"))

            # Trusted schedule with default dry-run previews without POST
            ar.main(
                env={"GITHUB_EVENT_NAME": "schedule", "GITHUB_STEP_SUMMARY": str(summary)},
                api_get=fake_get,
                api_call=fake_call,
                now=NOW,
            )
            self.assertEqual(posted, [])
            self.assertIn("Dry run · rerun run 501", summary.read_text(encoding="utf-8"))

            # Trusted schedule with RECONCILE_DRY_RUN=false posts rerun
            ar.main(
                env={
                    "GITHUB_EVENT_NAME": "schedule",
                    "RECONCILE_DRY_RUN": "false",
                    "GITHUB_STEP_SUMMARY": str(summary),
                },
                api_get=fake_get,
                api_call=fake_call,
                now=NOW,
            )
            self.assertEqual(posted, [("POST", f"repos/{REPO}/actions/runs/501/rerun", {})])

            # No-action path
            ar.main(
                env={"GITHUB_EVENT_NAME": "schedule", "GITHUB_STEP_SUMMARY": str(summary)},
                api_get=lambda p: {"sha": HEAD} if p.endswith("/commits/main") else {"workflow_runs": []},
                api_call=fake_call,
                now=NOW,
            )
            self.assertIn("No reconciliation action", summary.read_text(encoding="utf-8"))

            # Isolated API error raises RuntimeError after processing remaining workflows
            def broken_get(path: str):
                if path.endswith("/commits/main"):
                    return {"sha": HEAD}
                if "lab-audit.lock.yml/runs" in path:
                    raise subprocess.CalledProcessError(1, "gh")
                return {"workflow_runs": []}

            with self.assertRaises(RuntimeError):
                ar.main(
                    env={"GITHUB_EVENT_NAME": "schedule", "GITHUB_STEP_SUMMARY": str(summary)},
                    api_get=broken_get,
                    api_call=fake_call,
                    now=NOW,
                )


if __name__ == "__main__":
    unittest.main()
