"""Unit tests for tools/audit_capacity.py."""

from datetime import datetime, timezone
import subprocess
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _base_env(**overrides):
    env = {
        "HAS_KEY": "true",
        "LABS_AI_MODE": "auto",
        "GITHUB_SHA": "abc123",
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_ACTOR": "github-actions[bot]",
        "GITHUB_RUN_ATTEMPT": "1",
        "AUDIT_FORCE": "false",
    }
    env.update(overrides)
    return env


class AuditCapacityTests(unittest.TestCase):
    def test_manual_killswitch_holds(self):
        import audit_capacity as ac

        reason = ac.hold_reason(_base_env(LABS_AI_MODE="manual"), NOW, read=lambda p: {})
        self.assertIsNotNone(reason)
        self.assertIn("LABS_AI_MODE=manual", reason)

    def test_missing_api_key_holds(self):
        import audit_capacity as ac

        reason = ac.hold_reason(_base_env(HAS_KEY="false"), NOW, read=lambda p: {})
        self.assertIsNotNone(reason)
        self.assertIn("ANTHROPIC_API_KEY", reason)

    def test_recent_24h_failure_on_same_sha_holds(self):
        import audit_capacity as ac

        def fake_read(path):
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 101,
                            "created_at": "2026-12-11T08:00:00Z",
                            "updated_at": "2026-12-11T08:05:00Z",
                            "conclusion": "failure",
                            "status": "completed",
                            "head_sha": "abc123",
                            "html_url": "https://github.com/Maokami/pl-semantics-labs/actions/runs/101",
                            "event": "schedule",
                            "actor": {"login": "github-actions[bot]"},
                            "run_attempt": 1,
                        }
                    ]
                }
            if "/runs/101/jobs" in path:
                return {
                    "jobs": [
                        {
                            "name": "agent",
                            "conclusion": "failure",
                            "steps": [{"name": "Execute Claude Code CLI", "conclusion": "failure"}],
                        }
                    ]
                }
            raise AssertionError(f"Unexpected path: {path}")

        reason = ac.hold_reason(_base_env(), NOW, read=fake_read)
        self.assertIsNotNone(reason)
        self.assertIn("24 hours", reason)

    def test_infra_startup_failure_does_not_hold(self):
        import audit_capacity as ac

        def fake_read(path):
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 102,
                            "created_at": "2026-12-11T08:00:00Z",
                            "updated_at": "2026-12-11T08:02:00Z",
                            "conclusion": "failure",
                            "status": "completed",
                            "head_sha": "abc123",
                            "html_url": "https://github.com/Maokami/pl-semantics-labs/actions/runs/102",
                            "event": "schedule",
                            "actor": {"login": "github-actions[bot]"},
                            "run_attempt": 1,
                        }
                    ]
                }
            if "/runs/102/jobs" in path or "/attempts/1/jobs" in path:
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
            raise AssertionError(f"Unexpected path: {path}")

        self.assertTrue(ac.infra_start_failure(102, read=fake_read))
        reason = ac.hold_reason(_base_env(), NOW, read=fake_read)
        self.assertIsNone(reason)

    def test_force_true_bypasses_24h_failure_hold(self):
        import audit_capacity as ac

        def fail_if_called(path):
            raise AssertionError(f"Should not query history when force=true: {path}")

        reason = ac.hold_reason(
            _base_env(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_ACTOR="Maokami", AUDIT_FORCE="true"),
            NOW,
            read=fail_if_called,
        )
        self.assertIsNone(reason)

    def test_daily_automatic_limit_holds_third_run_and_exempts_manual_dispatch(self):
        import audit_capacity as ac

        def fake_read(path):
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 201,
                            "created_at": "2026-12-11T02:00:00Z",
                            "updated_at": "2026-12-11T02:05:00Z",
                            "conclusion": "success",
                            "status": "completed",
                            "head_sha": "older",
                            "event": "schedule",
                            "actor": {"login": "github-actions[bot]"},
                            "run_attempt": 1,
                        },
                        {
                            "id": 202,
                            "created_at": "2026-12-11T06:00:00Z",
                            "updated_at": "2026-12-11T06:05:00Z",
                            "conclusion": "success",
                            "status": "completed",
                            "head_sha": "older2",
                            "event": "schedule",
                            "actor": {"login": "github-actions[bot]"},
                            "run_attempt": 1,
                        },
                    ]
                }
            if "/jobs" in path:
                return {
                    "jobs": [
                        {
                            "name": "agent",
                            "conclusion": "success",
                            "steps": [
                                {
                                    "name": "Execute Claude Code CLI",
                                    "conclusion": "success",
                                    "started_at": "2026-12-11T02:02:00Z",
                                }
                            ],
                        }
                    ]
                }
            raise AssertionError(f"Unexpected path: {path}")

        # Automatic scheduled run hits limit=2
        reason_auto = ac.hold_reason(_base_env(), NOW, read=fake_read)
        self.assertIsNotNone(reason_auto)
        self.assertIn("daily automatic run limit", reason_auto.lower())

        # Human manual workflow_dispatch is exempt from daily automatic limit
        reason_manual = ac.hold_reason(
            _base_env(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_ACTOR="Maokami", AUDIT_FORCE="false"),
            NOW,
            read=fake_read,
        )
        self.assertIsNone(reason_manual)

    def test_api_failure_fails_safe(self):
        import audit_capacity as ac

        def failing_read(path):
            raise subprocess.CalledProcessError(1, ["gh", "api", path])

        reason = ac.hold_reason(_base_env(), NOW, read=failing_read)
        self.assertEqual(reason, ac.HISTORY_UNAVAILABLE)

    def test_failure_older_than_24h_does_not_hold(self):
        import audit_capacity as ac

        def fake_read(path):
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 301,
                            "created_at": "2026-12-09T10:00:00Z",
                            "updated_at": "2026-12-09T10:05:00Z",
                            "conclusion": "failure",
                            "status": "completed",
                            "head_sha": "abc123",
                            "event": "schedule",
                            "actor": {"login": "github-actions[bot]"},
                            "run_attempt": 1,
                        }
                    ]
                }
            raise AssertionError(f"Unexpected path: {path}")

        self.assertIsNone(ac.hold_reason(_base_env(), NOW, read=fake_read))

    def test_rerun_attempt_uses_attempt_scoped_jobs_and_exempts_human_rerun(self):
        import audit_capacity as ac

        def build_reader(attempt2_actor: str):
            requested_paths: list[str] = []

            def fake_read(path):
                requested_paths.append(path)
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {
                                "id": 401,
                                "created_at": "2026-12-10T23:00:00Z",
                                "updated_at": "2026-12-11T05:00:00Z",
                                "conclusion": "success",
                                "status": "completed",
                                "head_sha": "other",
                                "event": "schedule",
                                "actor": {"login": "github-actions[bot]"},
                                "run_attempt": 2,
                            }
                        ]
                    }
                if path.endswith("/runs/401/attempts/2"):
                    return {"triggering_actor": {"login": attempt2_actor}}
                if "/runs/401/attempts/1/jobs" in path:
                    return {
                        "jobs": [
                            {
                                "name": "agent",
                                "conclusion": "success",
                                "steps": [
                                    {
                                        "name": "Execute Claude Code CLI",
                                        "conclusion": "success",
                                        "started_at": "2026-12-10T23:02:00Z",
                                    }
                                ],
                            }
                        ]
                    }
                if "/runs/401/attempts/2/jobs" in path or "/runs/401/jobs" in path:
                    # /runs/{id}/jobs returns latest attempt (attempt 2, today) per GitHub REST API.
                    return {
                        "jobs": [
                            {
                                "name": "agent",
                                "conclusion": "success",
                                "steps": [
                                    {
                                        "name": "Execute Claude Code CLI",
                                        "conclusion": "success",
                                        "started_at": "2026-12-11T05:00:00Z",
                                    }
                                ],
                            }
                        ]
                    }
                raise AssertionError(f"Unexpected path: {path}")

            return fake_read, requested_paths

        # Human rerun today of yesterday's scheduled run -> 0 automatic runs today
        human_reader, human_paths = build_reader("Maokami")
        self.assertIsNone(ac.hold_reason(_base_env(AUDIT_DAILY_LIMIT="1"), NOW, read=human_reader))
        self.assertFalse(any("/runs/401/jobs" in p for p in human_paths), human_paths)
        self.assertTrue(any("/runs/401/attempts/1/jobs" in p for p in human_paths), human_paths)

        # Bot rerun today of yesterday's scheduled run -> exactly 1 automatic run today (not 2)
        bot_reader, bot_paths = build_reader("github-actions[bot]")
        self.assertIsNone(ac.hold_reason(_base_env(AUDIT_DAILY_LIMIT="2"), NOW, read=bot_reader))
        self.assertFalse(any("/runs/401/jobs" in p for p in bot_paths), bot_paths)
        reason = ac.hold_reason(_base_env(AUDIT_DAILY_LIMIT="1"), NOW, read=bot_reader)
        self.assertIsNotNone(reason)
        self.assertIn("daily automatic run limit", reason.lower())

    def test_pre_activation_select_session_failure_does_not_hold_but_agent_failure_does(self):
        import audit_capacity as ac

        def make_failure_reader(jobs):
            def fake_read(path):
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {
                                "id": 999,
                                "created_at": "2026-12-11T11:30:00Z",
                                "updated_at": "2026-12-11T11:31:00Z",
                                "conclusion": "failure",
                                "status": "completed",
                                "head_sha": "abc123",
                                "html_url": "https://github.com/Maokami/pl-semantics-labs/actions/runs/999",
                                "event": "workflow_dispatch",
                                "actor": {"login": "Maokami"},
                                "run_attempt": 1,
                            }
                        ]
                    }
                if "/runs/999/jobs" in path or "/runs/999/attempts/1/jobs" in path:
                    return {"jobs": jobs}
                raise AssertionError(f"Unexpected path: {path}")

            return fake_read

        # Invalid manual input (session="99") fails only pre_activation/Select audit session
        intake_failure_jobs = [
            {
                "name": "pre_activation",
                "conclusion": "failure",
                "steps": [
                    {"name": "Check audit capacity", "conclusion": "success"},
                    {"name": "Select audit session", "conclusion": "failure"},
                ],
            },
            {"name": "agent", "conclusion": "skipped", "steps": []},
        ]
        manual_env = _base_env(
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_ACTOR="Maokami",
            AUDIT_FORCE="false",
        )
        self.assertIsNone(ac.hold_reason(manual_env, NOW, read=make_failure_reader(intake_failure_jobs)))
        self.assertIsNone(ac.hold_reason(_base_env(), NOW, read=make_failure_reader(intake_failure_jobs)))

        # Agent failure (e.g., Prepare audit context) MUST still trigger 24-hour hold
        agent_prep_failure_jobs = [
            {
                "name": "pre_activation",
                "conclusion": "success",
                "steps": [{"name": "Select audit session", "conclusion": "success"}],
            },
            {
                "name": "agent",
                "conclusion": "failure",
                "steps": [{"name": "Prepare audit context", "conclusion": "failure"}],
            },
        ]
        reason = ac.hold_reason(manual_env, NOW, read=make_failure_reader(agent_prep_failure_jobs))
        self.assertIsNotNone(reason)
        self.assertIn("24 hours", reason)

        # Unexpected failure in another pre_activation step still triggers fail-safe 24-hour hold
        other_pre_failure_jobs = [
            {
                "name": "pre_activation",
                "conclusion": "failure",
                "steps": [{"name": "Upload audit intake artifact", "conclusion": "failure"}],
            }
        ]
        reason_other = ac.hold_reason(manual_env, NOW, read=make_failure_reader(other_pre_failure_jobs))
        self.assertIsNotNone(reason_other)
        self.assertIn("24 hours", reason_other)

    def test_generalized_workflow_file_daily_limit_and_mode_var(self):
        import audit_capacity as ac

        requested_paths: list[str] = []

        def fake_read(path):
            requested_paths.append(path)
            if "/runs?" in path:
                return {"workflow_runs": []}
            raise AssertionError(f"Unexpected path: {path}")

        # Custom mode-var killswitch
        reason_mode = ac.hold_reason(
            _base_env(CUSTOM_AI_MODE="manual"),
            NOW,
            read=fake_read,
            workflow_file="maintenance-triage.lock.yml",
            daily_limit=12,
            mode_var="CUSTOM_AI_MODE",
        )
        self.assertIsNotNone(reason_mode)
        self.assertIn("CUSTOM_AI_MODE=manual", reason_mode)

        # Custom workflow-file queries the specified lock workflow
        reason_ok = ac.hold_reason(
            _base_env(CUSTOM_AI_MODE="auto"),
            NOW,
            read=fake_read,
            workflow_file="maintenance-triage.lock.yml",
            daily_limit=12,
            mode_var="CUSTOM_AI_MODE",
        )
        self.assertIsNone(reason_ok)
        self.assertTrue(
            any("maintenance-triage.lock.yml/runs" in p for p in requested_paths),
            requested_paths,
        )

        # CLI parser accepts --workflow-file, --daily-limit, --mode-var
        args = ac.parse_args(
            [
                "--workflow-file",
                "lab-sync.lock.yml",
                "--daily-limit",
                "4",
                "--mode-var",
                "LABS_AI_MODE",
            ]
        )
        self.assertEqual(args.workflow_file, "lab-sync.lock.yml")
        self.assertEqual(args.daily_limit, 4)
        self.assertEqual(args.mode_var, "LABS_AI_MODE")

        # main() forwards CLI flags and writes GITHUB_OUTPUT + GITHUB_STEP_SUMMARY on hold
        import os
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "out"
            sum_path = Path(td) / "sum"
            with patch.dict(
                os.environ,
                {
                    "CUSTOM_AI_MODE": "manual",
                    "HAS_KEY": "true",
                    "GITHUB_OUTPUT": str(out_path),
                    "GITHUB_STEP_SUMMARY": str(sum_path),
                },
                clear=False,
            ):
                ac.main(
                    [
                        "--workflow-file",
                        "maintenance-triage.lock.yml",
                        "--daily-limit",
                        "12",
                        "--mode-var",
                        "CUSTOM_AI_MODE",
                    ]
                )
            self.assertIn("ready=false\n", out_path.read_text(encoding="utf-8"))
            self.assertIn("CUSTOM_AI_MODE=manual", sum_path.read_text(encoding="utf-8"))

    def test_upstream_drift_job_infra_startup_failure_detection(self):
        import audit_capacity as ac

        drift_setup_fail = [
            {
                "name": "Check upstream textbook drift",
                "conclusion": "failure",
                "steps": [{"name": "Set up job", "conclusion": "failure"}],
            }
        ]
        drift_logic_fail = [
            {
                "name": "Check upstream textbook drift",
                "conclusion": "failure",
                "steps": [{"name": "Run deterministic upstream drift check", "conclusion": "failure"}],
            }
        ]
        self.assertTrue(
            ac.infra_start_failure(10, read=lambda p: {"jobs": drift_setup_fail})
        )
        self.assertFalse(
            ac.infra_start_failure(11, read=lambda p: {"jobs": drift_logic_fail})
        )

    def test_non_blocking_pre_activation_validation_steps_for_sync_and_triage(self):
        import audit_capacity as ac

        def make_reader(step_name: str):
            def fake_read(path: str):
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {
                                "id": 777,
                                "created_at": "2026-12-11T11:30:00Z",
                                "updated_at": "2026-12-11T11:31:00Z",
                                "conclusion": "failure",
                                "status": "completed",
                                "head_sha": "abc123",
                                "html_url": "https://github.com/Maokami/pl-semantics-labs/actions/runs/777",
                                "event": "workflow_dispatch",
                                "actor": {"login": "Maokami"},
                                "run_attempt": 1,
                            }
                        ]
                    }
                if "/runs/777/jobs" in path or "/runs/777/attempts/1/jobs" in path:
                    return {
                        "jobs": [
                            {
                                "name": "pre_activation",
                                "conclusion": "failure",
                                "steps": [{"name": step_name, "conclusion": "failure"}],
                            },
                            {"name": "agent", "conclusion": "skipped", "steps": []},
                        ]
                    }
                raise AssertionError(f"Unexpected path: {path}")

            return fake_read

        manual_env = _base_env(
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_ACTOR="Maokami",
            AUDIT_FORCE="false",
        )
        for wf_file, step_name in (
            ("lab-sync.lock.yml", "Validate sync scope"),
            ("maintenance-triage.lock.yml", "Collect maintenance queue snapshot"),
        ):
            with self.subTest(workflow=wf_file, step=step_name):
                self.assertIsNone(
                    ac.hold_reason(
                        manual_env,
                        NOW,
                        read=make_reader(step_name),
                        workflow_file=wf_file,
                    )
                )

    def test_custom_daily_limit_4_allows_third_run_and_blocks_fourth(self):
        import audit_capacity as ac

        def make_n_runs_reader(count: int):
            runs = [
                {
                    "id": 500 + idx,
                    "created_at": f"2026-12-11T0{idx + 1}:00:00Z",
                    "updated_at": f"2026-12-11T0{idx + 1}:05:00Z",
                    "conclusion": "success",
                    "status": "completed",
                    "head_sha": f"sha-{idx}",
                    "event": "schedule",
                    "actor": {"login": "github-actions[bot]"},
                    "run_attempt": 1,
                }
                for idx in range(count)
            ]

            def fake_read(path: str):
                if "/runs?" in path:
                    return {"workflow_runs": runs}
                if "/jobs" in path:
                    return {
                        "jobs": [
                            {
                                "name": "agent",
                                "conclusion": "success",
                                "steps": [
                                    {
                                        "name": "Execute Claude Code CLI",
                                        "conclusion": "success",
                                        "started_at": "2026-12-11T02:02:00Z",
                                    }
                                ],
                            }
                        ]
                    }
                raise AssertionError(f"Unexpected path: {path}")

            return fake_read

        # With daily_limit=4, 3 automatic runs today must still be allowed (kills hardcoded limit=2)
        self.assertIsNone(
            ac.hold_reason(
                _base_env(),
                NOW,
                read=make_n_runs_reader(3),
                workflow_file="lab-sync.lock.yml",
                daily_limit=4,
            )
        )
        # At 4 automatic runs today, the 5th run is blocked
        reason_4 = ac.hold_reason(
            _base_env(),
            NOW,
            read=make_n_runs_reader(4),
            workflow_file="lab-sync.lock.yml",
            daily_limit=4,
        )
        self.assertIsNotNone(reason_4)
        self.assertIn("(4)", reason_4)


if __name__ == "__main__":
    unittest.main()
