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

    def test_rerun_attempt_counts_bot_and_ignores_human(self):
        import audit_capacity as ac

        def fake_read(path):
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 401,
                            "created_at": "2026-12-11T01:00:00Z",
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
            if path.endswith("/attempts/2"):
                return {"triggering_actor": {"login": "github-actions[bot]"}}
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
                                    "started_at": "2026-12-11T03:00:00Z",
                                }
                            ],
                        }
                    ]
                }
            raise AssertionError(f"Unexpected path: {path}")

        reason = ac.hold_reason(_base_env(AUDIT_DAILY_LIMIT="2"), NOW, read=fake_read)
        self.assertIsNotNone(reason)
        self.assertIn("daily automatic run limit", reason.lower())


if __name__ == "__main__":
    unittest.main()
