"""Unit tests for tools/maintenance_status.py."""

from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

REPO = "Maokami/pl-semantics-labs"
NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _sample_api(
    *,
    prs=None,
    pr_details=None,
    issues=None,
    comments=None,
    runs_by_workflow=None,
    jobs_by_run=None,
):
    prs = list(prs or [])
    pr_details = dict(pr_details or {})
    issues = list(issues or [])
    comments = list(comments or [])
    runs_by_workflow = dict(runs_by_workflow or {})
    jobs_by_run = dict(jobs_by_run or {})
    calls: list[tuple[str, str, object]] = []

    def api_call(method: str, path: str, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            if path.startswith(f"repos/{REPO}/pulls?state=open"):
                return prs
            if path.startswith(f"repos/{REPO}/pulls/"):
                num = int(path.rsplit("/", 1)[1])
                return pr_details.get(num, next(p for p in prs if p["number"] == num))
            if path.startswith(f"repos/{REPO}/issues?state=open"):
                return issues
            if path.startswith(f"repos/{REPO}/issues/") and "/comments" in path:
                return comments
            if path.startswith(f"repos/{REPO}/issues/"):
                num = int(path.rsplit("/", 1)[1])
                return next(i for i in issues if i["number"] == num)
            if "/actions/workflows/" in path:
                wf = path.split("/actions/workflows/", 1)[1].split("/runs", 1)[0]
                return {"workflow_runs": runs_by_workflow.get(wf, [])}
            if "/actions/runs/" in path and "/jobs" in path:
                run_id = int(path.split("/actions/runs/", 1)[1].split("/jobs", 1)[0])
                return {"jobs": jobs_by_run.get(run_id, [])}
        if method in {"POST", "PATCH"}:
            return {"id": 999}
        raise AssertionError(f"Unexpected call: {method} {path}")

    return api_call, calls


class MaintenanceStatusTests(unittest.TestCase):
    def test_collect_snapshot_filters_untrusted_issues_and_renders_safely(self):
        import maintenance_status as ms

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        trusted_drift = {
            "number": 21,
            "title": "[upstream drift] Textbook updates | @all [link](x)",
            "state": "open",
            "labels": [{"name": "upstream"}],
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "html_url": f"https://github.com/{REPO}/issues/21",
        }
        untrusted_spoof = {
            "number": 22,
            "title": "[lab audit] Spoofed issue",
            "state": "open",
            "labels": [],
            "user": {"login": "random-user"},
            "author_association": "NONE",
            "html_url": f"https://github.com/{REPO}/issues/22",
        }
        pr_as_issue = {
            "number": 9,
            "title": "Draft PR",
            "state": "open",
            "pull_request": {"url": "..."},
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        open_pr = {
            "number": 9,
            "title": "feat(continuous-ai): phase 1a",
            "draft": True,
            "state": "open",
            "head": {"sha": "1b9102ca3d798c7e3fece497d34ad74057f1151e"},
            "base": {"ref": "main"},
            "html_url": f"https://github.com/{REPO}/pull/9",
        }
        pr_detail = {**open_pr, "mergeable": True, "mergeable_state": "clean"}
        runs_by_wf = {
            "checks.yml": [{"id": 1001, "name": "Workbook checks", "status": "completed", "conclusion": "success", "head_sha": "1b9102c"}],
            "lab-audit.lock.yml": [{"id": 1002, "name": "Lab reading audit", "status": "completed", "conclusion": "success", "head_sha": "1b9102c"}],
        }
        jobs_by_run = {1002: [{"name": "agent", "status": "completed", "conclusion": "skipped"}]}

        api_call, _ = _sample_api(
            prs=[open_pr],
            pr_details={9: pr_detail},
            issues=[board, trusted_drift, untrusted_spoof, pr_as_issue],
            runs_by_workflow=runs_by_wf,
            jobs_by_run=jobs_by_run,
        )

        snap = ms.collect_snapshot(
            REPO,
            labs_ai_mode="auto",
            dashboard_number=20,
            api_call=api_call,
        )
        self.assertEqual(len(snap["prs"]), 1)
        self.assertEqual(snap["prs"][0]["mergeable"], "clean")
        self.assertEqual([i["number"] for i in snap["issues"]], [21])
        self.assertEqual(snap["issues"][0]["category"], "upstream_drift")
        self.assertEqual(snap["labs_ai_mode"], "auto")

        md = ms.render_status(snap, NOW, repo=REPO)
        self.assertTrue(md.startswith(ms.MARKER))
        self.assertIn(f"<!-- maintenance-live-snapshot: {ms.snapshot_digest(snap)} -->", md)
        self.assertNotIn("@all", md)
        self.assertIn("&#64;all", md)
        self.assertIn("&#124;", md)
        self.assertIn("Draft", md)

    def test_idempotent_sync_dry_run_no_dashboard_create_unchanged_update(self):
        import maintenance_status as ms

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        # 1. Dry run writes nothing
        api_call, calls = _sample_api(issues=[board])
        action, _ = ms.sync_status(repo=REPO, dry_run=True, now=NOW, api_call=api_call)
        self.assertEqual(action, "dry_run")
        self.assertFalse(any(m in {"POST", "PATCH"} for m, _, _ in calls))

        # 2. Missing dashboard writes nothing
        api_call_none, calls_none = _sample_api(issues=[])
        action_none, _ = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=api_call_none)
        self.assertEqual(action_none, "no_dashboard")
        self.assertFalse(any(m in {"POST", "PATCH"} for m, _, _ in calls_none))

        # 3. First live write creates comment
        api_call_create, calls_create = _sample_api(issues=[board], comments=[])
        action_create, body_create = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=api_call_create)
        self.assertEqual(action_create, "created")
        self.assertTrue(any(m == "POST" and "/issues/20/comments" in p for m, p, _ in calls_create))

        # 4. Same snapshot hash skips write
        existing_bot_comment = {
            "id": 501,
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "body": body_create,
        }
        api_call_same, calls_same = _sample_api(issues=[board], comments=[existing_bot_comment])
        action_same, _ = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=api_call_same)
        self.assertEqual(action_same, "unchanged")
        self.assertFalse(any(m in {"POST", "PATCH"} for m, _, _ in calls_same))

        # 5. Changed state PATCHes existing bot comment (and ignores untrusted spoofed comment)
        spoof_comment = {
            "id": 500,
            "user": {"login": "stranger"},
            "author_association": "NONE",
            "body": f"{ms.MARKER}\nspoof",
        }
        stale_bot_comment = {
            "id": 501,
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "body": f"{ms.MARKER}\n<!-- maintenance-live-snapshot: {'0' * 64} -->\nold",
        }
        api_call_upd, calls_upd = _sample_api(issues=[board], comments=[spoof_comment, stale_bot_comment])
        action_upd, _ = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=api_call_upd)
        self.assertEqual(action_upd, "updated")
        self.assertTrue(any(m == "PATCH" and "/issues/comments/501" in p for m, p, _ in calls_upd))

    def test_pinned_dashboard_identity_validation(self):
        import maintenance_status as ms

        untrusted_board = {
            "number": 99,
            "title": "[maintenance] Repository status",
            "state": "open",
            "user": {"login": "stranger"},
            "author_association": "NONE",
        }
        api_call, _ = _sample_api(issues=[untrusted_board])
        with self.assertRaises(ValueError):
            ms.resolve_dashboard_issue(REPO, "99", api_call=api_call)
        with self.assertRaises(ValueError):
            ms.resolve_dashboard_issue(REPO, "not-a-number", api_call=api_call)

    def test_closed_dashboard_workflow_errors_mergeable_fallbacks_and_cli_main(self):
        import os
        import subprocess
        import tempfile
        from unittest.mock import patch
        import maintenance_status as ms

        closed_board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "closed",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        pr_list = [
            {
                "number": 10,
                "title": "Ready PR",
                "draft": False,
                "mergeable": False,
                "head": {"sha": "abcdef1234567"},
                "base": {"ref": "main"},
            },
            {
                "number": 11,
                "title": "Mergeable PR",
                "draft": False,
                "mergeable": True,
                "head": {"sha": "1234567abcdef"},
                "base": {"ref": "main"},
            },
            {
                "number": 12,
                "title": "Unknown PR",
                "draft": True,
                "head": {"sha": "9999999999999"},
                "base": {"ref": "main"},
            },
        ]
        lab_audit_issue = {
            "number": 30,
            "title": "[lab audit] Check session 01",
            "state": "open",
            "labels": [],
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        learner_issue = {
            "number": 31,
            "title": "Question on Session 02",
            "state": "open",
            "labels": [],
            "user": {"login": "Maokami"},
            "author_association": "COLLABORATOR",
        }

        def flaky_api(method: str, path: str, payload=None):
            if path.startswith(f"repos/{REPO}/pulls/"):
                raise subprocess.CalledProcessError(1, "gh")
            if path.startswith(f"repos/{REPO}/pulls?state=open"):
                return pr_list
            if path.startswith(f"repos/{REPO}/issues/20"):
                return closed_board
            if path.startswith(f"repos/{REPO}/issues?state=open"):
                return [lab_audit_issue, learner_issue]
            if "checks.yml/runs" in path:
                raise subprocess.CalledProcessError(1, "gh")
            if "lab-audit.lock.yml/runs" in path:
                return {"workflow_runs": [{"id": 55, "status": "completed", "conclusion": "success", "head_sha": "abc"}]}
            if "/runs/55/jobs" in path:
                raise subprocess.CalledProcessError(1, "gh")
            if "maintenance-triage.lock.yml/runs" in path:
                return {"workflow_runs": [{"id": 56, "status": "completed", "conclusion": "success", "head_sha": "abc"}]}
            if "/runs/56/jobs" in path:
                return {"jobs": []}
            return {"workflow_runs": []}

        action, body = ms.sync_status(
            repo=REPO,
            dry_run=False,
            issue_number_raw="20",
            now=NOW,
            api_call=flaky_api,
        )
        self.assertEqual(action, "dashboard_closed")
        self.assertIn("conflicting", body)
        self.assertIn("mergeable", body)
        self.assertIn("unknown", body)
        self.assertIn("unavailable", body)
        self.assertIn("not-created", body)
        self.assertIn("lab_audit", body)
        self.assertIn("learner", body)

        with tempfile.TemporaryDirectory() as td:
            summary = Path(td) / "summary.md"
            with patch.object(ms, "sync_status", return_value=("dry_run", "## OK\n")), patch.dict(
                os.environ,
                {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_REPOSITORY": REPO},
                clear=False,
            ):
                ms.main(["--dry-run"])
            self.assertIn("Maintenance status sync result: `dry_run`", summary.read_text(encoding="utf-8"))

    def test_issue_category_classifies_aw_agentic_workflows_and_bot_issues_as_automation(self):
        import maintenance_status as ms

        aw_issue = {
            "number": 6,
            "title": "[aw] Lab reading audit: engine driver crashed",
            "state": "open",
            "labels": [{"name": "agentic-workflows"}],
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "author_association": "NONE",
        }
        labeled_issue = {
            "number": 7,
            "title": "Workflow diagnostics",
            "state": "open",
            "labels": [{"name": "agentic-workflows"}],
            "user": {"login": "Maokami", "type": "User"},
            "author_association": "OWNER",
        }
        bot_generic_issue = {
            "number": 8,
            "title": "Scheduled failure summary",
            "state": "open",
            "labels": [],
            "user": {"login": "maokami-pl-textbook[bot]", "type": "Bot"},
            "author_association": "NONE",
        }
        learner_issue = {
            "number": 9,
            "title": "Question on Session 03",
            "state": "open",
            "labels": [],
            "user": {"login": "Maokami", "type": "User"},
            "author_association": "OWNER",
        }
        aw_prefix_only_issue = {
            "number": 10,
            "title": "[aw] Human-filed automation notice",
            "state": "open",
            "labels": [],
            "user": {"login": "Maokami", "type": "User"},
            "author_association": "OWNER",
        }
        api_call, _ = _sample_api(
            issues=[aw_issue, labeled_issue, bot_generic_issue, learner_issue, aw_prefix_only_issue]
        )
        snap = ms.collect_snapshot(REPO, api_call=api_call)
        categories = {item["number"]: item["category"] for item in snap["issues"]}
        self.assertEqual(
            categories,
            {
                6: "automation",
                7: "automation",
                8: "automation",
                9: "learner",
                10: "automation",
            },
        )

    def test_sync_status_paginates_dashboard_comments_beyond_100(self):
        import maintenance_status as ms

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        page1_comments = [
            {
                "id": i,
                "user": {"login": "Maokami"},
                "author_association": "OWNER",
                "body": f"Human comment {i}",
            }
            for i in range(1, 101)
        ]
        page2_bot_comment = {
            "id": 999,
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "body": f"{ms.MARKER}\n<!-- maintenance-live-snapshot: {'0' * 64} -->\nstale",
        }
        calls: list[tuple[str, str, object]] = []

        def paginated_api(method: str, path: str, payload=None):
            calls.append((method, path, payload))
            if method == "GET":
                if path.startswith(f"repos/{REPO}/pulls?state=open"):
                    return []
                if path.startswith(f"repos/{REPO}/issues?state=open"):
                    return [board] if "page=2" not in path else []
                if path.startswith(f"repos/{REPO}/issues/20/comments"):
                    if "page=2" in path:
                        return [page2_bot_comment]
                    return page1_comments
                if "/actions/workflows/" in path:
                    return {"workflow_runs": []}
            if method == "PATCH":
                return {"id": 999}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action, _ = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=paginated_api)
        self.assertEqual(action, "updated")
        self.assertTrue(any(m == "PATCH" and "/issues/comments/999" in p for m, p, _ in calls))
        self.assertFalse(any(m == "POST" for m, _, _ in calls))

        # Exact 100-item page followed by empty page 2 terminates cleanly and creates comment
        calls_exact: list[tuple[str, str, object]] = []

        def exact_100_api(method: str, path: str, payload=None):
            calls_exact.append((method, path, payload))
            if method == "GET":
                if path.startswith(f"repos/{REPO}/pulls?state=open"):
                    return []
                if path.startswith(f"repos/{REPO}/issues?state=open"):
                    return [board]
                if path.startswith(f"repos/{REPO}/issues/20/comments"):
                    return [] if "page=2" in path else page1_comments
                if "/actions/workflows/" in path:
                    return {"workflow_runs": []}
            if method == "POST":
                return {"id": 1000}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action_exact, _ = ms.sync_status(repo=REPO, dry_run=False, now=NOW, api_call=exact_100_api)
        self.assertEqual(action_exact, "created")
        self.assertTrue(any("page=2" in p for _, p, _ in calls_exact))


if __name__ == "__main__":
    unittest.main()
