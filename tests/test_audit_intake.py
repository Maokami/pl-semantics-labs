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

            # Duplicate in existing trusted [lab audit] issue comment marker
            def api_with_issue(path):
                if "/issues?" in path:
                    return [
                        {
                            "number": 9,
                            "title": "[lab audit] Session 01",
                            "user": {"login": "github-actions[bot]"},
                            "author_association": "NONE",
                            "body": f"Details\n<!-- lab-audit-key: {key} -->",
                        }
                    ]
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

    def test_schedule_rotates_all_sessions_after_textbook_release_change_then_skips(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        old_rel = "1" * 40
        new_rel = "2" * 40

        def make_api(audited_runs):
            # audited_runs: list of (run_id, session, rel_sha, created_at)
            def fake_api(path):
                if "/issues?" in path:
                    return []
                if "/runs?" in path:
                    return {
                        "workflow_runs": [
                            {
                                "id": run_id,
                                "status": "completed",
                                "conclusion": "success",
                                "created_at": created_at,
                            }
                            for run_id, _, _, created_at in audited_runs
                        ]
                    }
                for run_id, session, rel_sha, _ in audited_runs:
                    if f"/runs/{run_id}/artifacts" in path:
                        key = hashlib.sha256(f"{labs_sha}:{rel_sha}:{session}".encode()).hexdigest()
                        return {
                            "artifacts": [
                                {"name": f"lab-audit-s{session}-rel-{rel_sha[:12]}-key-{key}", "expired": False}
                            ]
                        }
                    if f"/runs/{run_id}/jobs" in path:
                        return {"jobs": [{"name": "agent", "conclusion": "success"}]}
                raise AssertionError(f"Unexpected path: {path}")

            return fake_api

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)

            # All three sessions audited for old_rel -> neither labs nor textbook changed -> skip ($0)
            all_old = [
                (603, "03", old_rel, "2026-11-16T02:20:00Z"),
                (602, "02", old_rel, "2026-11-01T02:20:00Z"),
                (601, "01", old_rel, "2026-10-16T02:20:00Z"),
            ]
            no_change = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=old_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=make_api(all_old),
            )
            self.assertFalse(no_change["run"])
            self.assertIn("neither", no_change["reason"].lower())

            # Textbook release changed to new_rel, no local commits -> picks least-recent session 01
            rel_step1 = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=new_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=make_api(all_old),
            )
            self.assertTrue(rel_step1["run"])
            self.assertEqual(rel_step1["session"], "01")
            self.assertIn("textbook", rel_step1["trigger_reason"].lower())

            # After Session 01 finishes for new_rel, next biweekly run MUST pick Session 02 (not skip!)
            after_s01 = [(604, "01", new_rel, "2026-12-01T02:20:00Z"), *all_old]
            rel_step2 = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=new_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=make_api(after_s01),
            )
            self.assertTrue(rel_step2["run"])
            self.assertEqual(rel_step2["session"], "02")

            # Even if labs HEAD moved via non-workbook commit (labs_changed=False) and 01 is oldest,
            # 01 is already audited for new_rel so 02 (still on old_rel) must be selected.
            non_wb_sha = "c" * 40
            mixed_order = [
                (612, "03", old_rel, "2026-12-03T02:20:00Z"),
                (611, "02", old_rel, "2026-12-02T02:20:00Z"),
                (610, "01", new_rel, "2026-12-01T02:20:00Z"),
            ]
            rel_non_wb = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=non_wb_sha,
                textbook_release_sha=new_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=make_api(mixed_order),
            )
            self.assertTrue(rel_non_wb["run"])
            self.assertEqual(rel_non_wb["session"], "02")

            # After Sessions 01, 02, 03 all finish for new_rel, next biweekly run skips ($0)
            after_all_new = [
                (606, "03", new_rel, "2026-12-16T02:20:00Z"),
                (605, "02", new_rel, "2026-12-08T02:20:00Z"),
                *after_s01,
            ]
            rel_done = ai.select_audit_work(
                root=root,
                requested_session="",
                force=False,
                event_name="schedule",
                labs_head_sha=labs_sha,
                textbook_release_sha=new_rel,
                now=NOW,
                has_recent_labs_commits=lambda start: False,
                api_read=make_api(after_all_new),
            )
            self.assertFalse(rel_done["run"])
            self.assertIn("neither", rel_done["reason"].lower())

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
                        {
                            "title": "[lab audit] S1",
                            "user": {"login": "github-actions[bot]"},
                            "author_association": "NONE",
                            "body": f"Audit key: `{key1}`",
                        },
                        {
                            "title": "[lab audit] S2",
                            "user": {"login": "Maokami"},
                            "author_association": "OWNER",
                            "body": f"Audit key: `{key2}`",
                        },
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

    def test_artifact_with_skipped_agent_job_does_not_suppress_audit(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        key1 = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()

        def api_skipped_agent_only(path):
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 750,
                            "status": "completed",
                            "conclusion": "success",
                            "created_at": "2026-12-10T01:00:00Z",
                        }
                    ]
                }
            if "/runs/750/artifacts" in path:
                return {"artifacts": [{"name": f"lab-audit-s01-rel-{rel_sha[:12]}-key-{key1}"}]}
            if "/runs/750/jobs" in path:
                return {"jobs": [{"name": "agent", "conclusion": "skipped"}]}
            raise AssertionError(f"Unexpected path: {path}")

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
                api_read=api_skipped_agent_only,
            )
            self.assertTrue(decision["run"])
            self.assertEqual(decision["session"], "01")

    def test_ignores_untrusted_spoofed_lab_audit_issues_and_prs(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        key1 = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()

        def api_spoofed(path):
            if "/issues?" in path:
                return [
                    {
                        "number": 81,
                        "title": "[lab audit] Spoofed by external user",
                        "user": {"login": "external-user"},
                        "author_association": "NONE",
                        "body": f"<!-- lab-audit-key: {key1} -->",
                    },
                    {
                        "number": 82,
                        "title": "[lab audit] PR masquerading as issue",
                        "user": {"login": "Maokami"},
                        "author_association": "OWNER",
                        "pull_request": {"url": "https://api.github.com/repos/x/y/pulls/82"},
                        "body": f"<!-- lab-audit-key: {key1} -->",
                    },
                ]
            return {"workflow_runs": [], "artifacts": [], "jobs": []}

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
                api_read=api_spoofed,
            )
            self.assertTrue(decision["run"])
            self.assertEqual(decision["session"], "01")

            # Trusted app bot issue IS respected
            def api_trusted_app_bot(path):
                if "/issues?" in path:
                    return [
                        {
                            "number": 83,
                            "title": "[lab audit] Trusted app bot",
                            "user": {"login": "maokami-pl-textbook[bot]"},
                            "author_association": "NONE",
                            "body": f"<!-- lab-audit-key: {key1} -->",
                        }
                    ]
                return {"workflow_runs": [], "artifacts": [], "jobs": []}

            trusted = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                api_read=api_trusted_app_bot,
            )
            self.assertFalse(trusted["run"])

    def test_paginates_run_history_within_30_day_retention_window(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        key = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()
        seen_paths: list[str] = []

        page1_skipped = [
            {
                "id": 2000 - i,
                "status": "completed",
                "conclusion": "skipped",
                "created_at": f"2026-12-{(i % 10) + 1:02d}T02:20:00Z",
            }
            for i in range(100)
        ]
        page2_noop_audit = [
            {
                "id": 1500,
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-11-20T02:20:00Z",
            }
        ]

        def api_paginated(path):
            seen_paths.append(path)
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                if path.endswith("&page=2"):
                    return {"workflow_runs": page2_noop_audit}
                return {"workflow_runs": page1_skipped}
            if "/runs/1500/artifacts" in path:
                return {
                    "artifacts": [
                        {
                            "name": f"lab-audit-s01-rel-{rel_sha[:12]}-key-{key}",
                            "expired": False,
                        }
                    ]
                }
            if "/runs/1500/jobs" in path:
                return {"jobs": [{"name": "agent", "conclusion": "success"}]}
            raise AssertionError(f"Unexpected path: {path}")

        history = ai.collect_audit_history(api_read=api_paginated, now=NOW)
        self.assertIn(key, history["audited_keys"])
        self.assertTrue(
            any("/runs?" in p and "per_page=100" in p and "page=2" in p for p in seen_paths),
            seen_paths,
        )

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
                api_read=api_paginated,
            )
            self.assertFalse(decision["run"])
            self.assertIn("already audited", decision["reason"].lower())

    def test_run_history_pagination_stops_past_31_day_cutoff_and_caps_pages(self):
        import audit_intake as ai

        # Case 1: Page 1 reaches runs older than 31 days -> stops before requesting page 2.
        pages_past_cutoff: list[str] = []
        page1_with_old = [
            {
                "id": 3000 - i,
                "status": "completed",
                "conclusion": "skipped",
                "created_at": "2026-12-01T00:00:00Z" if i < 99 else "2026-11-09T00:00:00Z",
            }
            for i in range(100)
        ]

        def api_past_cutoff(path):
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                pages_past_cutoff.append(path)
                return {"workflow_runs": page1_with_old}
            raise AssertionError(f"Unexpected path: {path}")

        ai.collect_audit_history(api_read=api_past_cutoff, now=NOW)
        self.assertEqual(len(pages_past_cutoff), 1)

        # Case 2: Exact 100 runs on page 1 + empty page 2 + malformed/missing created_at + duplicate shifted id.
        shifted = {
            "id": 4001,
            "status": "completed",
            "conclusion": "skipped",
            "created_at": "not-a-timestamp",
        }
        empty_p2_pages: list[str] = []

        def api_empty_p2(path):
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                empty_p2_pages.append(path)
                if path.endswith("&page=1"):
                    return {
                        "workflow_runs": [
                            {
                                "id": 4100 - i,
                                "status": "completed",
                                "conclusion": "skipped",
                                "created_at": "" if i == 0 else "2026-12-05T00:00:00Z",
                            }
                            for i in range(99)
                        ]
                        + [shifted]
                    }
                if path.endswith("&page=2"):
                    return {"workflow_runs": [shifted] + [{"id": 3999 - i, "status": "completed", "conclusion": "skipped", "created_at": "2026-12-04T00:00:00Z"} for i in range(99)]}
                return {"workflow_runs": []}
            raise AssertionError(f"Unexpected path: {path}")

        ai.collect_audit_history(api_read=api_empty_p2, now=NOW)
        self.assertEqual(len(empty_p2_pages), 3)

        # Case 3: Safety cap stops after 10 pages even when all runs stay within 30 days.
        capped_pages: list[str] = []

        def api_infinite(path):
            if "/issues?" in path:
                return []
            if "/runs?" in path:
                capped_pages.append(path)
                page_num = int(path.rsplit("page=", 1)[1])
                base_id = 50000 - page_num * 100
                return {
                    "workflow_runs": [
                        {
                            "id": base_id - i,
                            "status": "completed",
                            "conclusion": "skipped",
                            "created_at": "2026-12-10T00:00:00Z",
                        }
                        for i in range(100)
                    ]
                }
            raise AssertionError(f"Unexpected path: {path}")

        ai.collect_audit_history(api_read=api_infinite, now=NOW)
        self.assertEqual(len(capped_pages), 10)

    def test_non_html_audit_key_marker_only_suppresses_duplicate(self):
        import audit_intake as ai

        labs_sha = "a" * 40
        rel_sha = "b" * 40
        key_s01 = hashlib.sha256(f"{labs_sha}:{rel_sha}:01".encode()).hexdigest()

        issue_body = (
            "Found wording mismatch in `Exercises/Session01.lean`.\n\n"
            f"Audit key: `{key_s01}`\n"
        )
        self.assertNotIn("<!--", issue_body)

        def api_non_html_only(path):
            if "/issues?" in path:
                return [
                    {
                        "number": 42,
                        "title": "[lab audit] Session 01 wording mismatch",
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": issue_body,
                    }
                ]
            return {"workflow_runs": [], "artifacts": [], "jobs": []}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _create_sessions(root)

            skipped = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                api_read=api_non_html_only,
            )
            self.assertFalse(skipped["run"])
            self.assertIn("already audited", skipped["reason"].lower())

            other = ai.select_audit_work(
                root=root,
                requested_session="02",
                force=False,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                api_read=api_non_html_only,
            )
            self.assertTrue(other["run"])
            self.assertEqual(other["session"], "02")

            forced = ai.select_audit_work(
                root=root,
                requested_session="01",
                force=True,
                event_name="workflow_dispatch",
                labs_head_sha=labs_sha,
                textbook_release_sha=rel_sha,
                now=NOW,
                api_read=api_non_html_only,
            )
            self.assertTrue(forced["run"])
            self.assertEqual(forced["session"], "01")


if __name__ == "__main__":
    unittest.main()
