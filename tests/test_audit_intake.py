"""Unit tests for tools/audit_intake.py."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _create_sessions(root: Path, sessions=("01", "02", "03")):
    (root / "Exercises").mkdir(parents=True)
    (root / "Solutions").mkdir(parents=True)
    for s in sessions:
        (root / "Exercises" / f"Session{s}.lean").write_text(f"namespace Lab{s}\nend Lab{s}\n")
        (root / "Solutions" / f"Session{s}.lean").write_text(f"namespace Lab{s}\nend Lab{s}\n")


class AuditIntakeTests(unittest.TestCase):
    def test_invalid_session_99_blocks_before_agent(self):
        import audit_intake as ai

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)
            decision = ai.select_audit_work(
                root=root,
                requested_session="99",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha="a" * 40,
                textbook_release_sha="b" * 40,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=lambda path: {"workflow_runs": [], "issues": [], "artifacts": []},
            )
            self.assertFalse(decision["run"])
            self.assertTrue(decision["invalid_input"])
            self.assertIn("99", decision["reason"])

    def test_valid_manual_session_computes_exact_audit_key(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        expected_key = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)
            decision = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=lambda path: [] if "/issues?" in path else {"workflow_runs": [], "artifacts": [], "jobs": []},
            )
            self.assertTrue(decision["run"])
            self.assertEqual(decision["session"], "01")
            self.assertEqual(decision["audit_key"], expected_key)

    def test_duplicate_key_in_issue_or_successful_run_skips_unless_forced(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        key = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)

            # Duplicate in existing [lab audit] issue comment marker
            def api_with_issue(path):
                if "/issues?" in path:
                    return [{"number": 9, "title": "[lab audit] Session 01", "body": f"Details\n<!-- lab-audit-key: {key} -->"}]
                return {"workflow_runs": [], "artifacts": [], "jobs": []}

            skipped = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=api_with_issue,
            )
            self.assertFalse(skipped["run"])
            self.assertFalse(skipped["invalid_input"])
            self.assertIn("already audited", skipped["reason"].lower())

            # force=true bypasses duplicate suppression
            forced = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=True,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=api_with_issue,
            )
            self.assertTrue(forced["run"])
            self.assertEqual(forced["session"], "01")

            # Duplicate in successful run artifact (staged: true mode)
            def api_with_artifact(path):
                if "/issues?" in path:
                    return []
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {
                                "id": 500,
                                "status": "completed",
                                "conclusion": "success",
                                "created_at": "2026-12-11T09:00:00Z",
                            }
                        ]
                    }
                if "/runs/500/artifacts" in path:
                    return {
                        "artifacts": [
                            {"name": f"lab-audit-s01-rel-{rel_sha[:12]}-key-{key}", "expired": False}
                        ]
                    }
                if "/runs/500/jobs" in path:
                    return {"jobs": [{"name": "agent", "conclusion": "success"}]}
                raise AssertionError(f"Unexpected path: {path}")

            skipped_staged = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=api_with_artifact,
            )
            self.assertFalse(skipped_staged["run"])
            self.assertIn("already audited", skipped_staged["reason"].lower())

    def test_schedule_runs_on_textbook_release_change_and_skips_when_neither_changed(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        old_rel = "1" * 40
        new_rel = "2" * 40
        old_key = hashlib.sha256(f"{labs_sha}:{old_rel}:01".encode()).hexdigest()

        def api_prev_run(path):
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 600,
                            "status": "completed",
                            "conclusion": "success",
                            "created_at": "2026-12-01T02:20:00Z",
                        }
                    ]
                }
            if "/runs/600/artifacts" in path:
                return {
                    "artifacts": [
                        {"name": f"lab-audit-s01-rel-{old_rel[:12]}-key-{old_key}", "expired": False}
                    ]
                }
            if "/runs/600/jobs" in path:
                return {"jobs": [{"name": "agent", "conclusion": "success"}]}
            raise AssertionError(f"Unexpected path: {path}")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)

            # Neither labs commits nor textbook release changed -> skip ($0)
            no_change = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=old_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=api_prev_run,
            )
            self.assertFalse(no_change["run"])
            self.assertIn("neither", no_change["reason"].lower())

            # Textbook release changed (no local commits) -> runs and picks round-robin session 02!
            rel_changed = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=new_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=api_prev_run,
            )
            self.assertTrue(rel_changed["run"])
            self.assertEqual(rel_changed["session"], "02")
            self.assertIn("textbook", rel_changed["trigger_reason"].lower())

    def test_cli_exits_nonzero_on_invalid_session(self):
        import audit_intake as ai

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)
            out_file = root / "gh_output.txt"
            summary_file = root / "gh_summary.md"
            with self.assertRaises(SystemExit) as ctx:
                ai.run_cli(
                    argv=["--session", "99"],
                    root=root,
                    env={
                        "GITHUB_OUTPUT": str(out_file),
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                        "GITHUB_SHA": "a" * 40,
                        "GITHUB_EVENT_NAME": "workflow_dispatch",
                    },
                    fetch_release=lambda: "b" * 40,
                    api_read=lambda p: {"workflow_runs": [], "artifacts": [], "jobs": []},
                )
            self.assertNotEqual(ctx.exception.code, 0)
            self.assertIn("run=false", out_file.read_text())
            self.assertIn("99", summary_file.read_text())

    def test_biweekly_period_start_boundaries(self):
        import audit_intake as ai

        self.assertEqual(
            ai.biweekly_period_start(datetime(2026, 1, 5, 2, 0, tzinfo=timezone.utc)),
            "2025-12-16 00:00 UTC",
        )
        self.assertEqual(
            ai.biweekly_period_start(datetime(2026, 12, 16, 2, 17, tzinfo=timezone.utc)),
            "2026-12-01 00:00 UTC",
        )

    def test_single_digit_normalization_and_write_intake_and_all_audited_skip(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root, sessions=("01", "02"))
            out_file = root / "gh_output.txt"
            intake_file = root / "intake.json"

            decision = ai.run_cli(
                argv=["--session", "1", "--write-intake", str(intake_file)],
                root=root,
                env={
                    "GITHUB_OUTPUT": str(out_file),
                    "GITHUB_SHA": labs_sha,
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                },
                fetch_release=lambda: rel_sha,
                api_read=lambda p: [] if "/issues?" in p else {"workflow_runs": [], "artifacts": [], "jobs": []},
                now=NOW,
            )
            self.assertTrue(decision["run"])
            self.assertEqual(decision["session"], "01")
            written = json.loads(intake_file.read_text())
            self.assertEqual(written["session"], "01")

            # Schedule triggered by workbook commits even when textbook unchanged
            key1 = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()
            key2 = hashlib.sha256(f"{labs_sha}:{rel_sha}:02".encode()).hexdigest()

            def api_all_audited(path):
                if "/issues?" in path:
                    return [
                        {"title": "[lab audit] S1", "body": f"Audit key: `{key1}`"},
                        {"title": "[lab audit] S2", "body": f"Audit key: `{key2}`"},
                    ]
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {"id": 700, "status": "completed", "conclusion": "success", "created_at": "2026-12-10T01:00:00Z"},
                            {"id": 701, "status": "completed", "conclusion": "failure", "created_at": "2026-12-10T02:00:00Z"},
                        ]
                    }
                if "/runs/700/artifacts" in path:
                    return {"artifacts": [{"name": f"lab-audit-s01-rel-{rel_sha[:12]}-key-{key1}"}]}
                if "/runs/700/jobs" in path:
                    return {"jobs": [{"name": "agent", "conclusion": "skipped"}]}
                raise AssertionError(f"Unexpected path: {path}")

            all_done = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                has_recent_labs_commits=lambda since: True,
                api_read=api_all_audited,
            )
            self.assertFalse(all_done["run"])
            self.assertIn("all sessions already audited", all_done["reason"].lower())


if __name__ == "__main__":
    unittest.main()
