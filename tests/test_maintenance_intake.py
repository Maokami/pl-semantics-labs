"""Unit tests for tools/maintenance_intake.py."""

from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

REPO = "Maokami/pl-semantics-labs"
NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _make_fake_api(*, board, open_prs=(), open_issues=(), comments_by_num=None, reviews_by_pr=None, runs_by_wf=None):
    comments_by_num = dict(comments_by_num or {})
    reviews_by_pr = dict(reviews_by_pr or {})
    runs_by_wf = dict(runs_by_wf or {})
    all_open_issues = ([board] if board is not None else []) + list(open_issues)

    def api_call(method: str, path: str, payload=None):
        assert method == "GET", f"Intake must be read-only, got {method} {path}"
        if path.startswith(f"repos/{REPO}/pulls?state=open"):
            return list(open_prs)
        if path.startswith(f"repos/{REPO}/issues?state=open"):
            return all_open_issues
        if path.startswith(f"repos/{REPO}/issues/") and "/comments" in path:
            num = int(path.split("/issues/", 1)[1].split("/comments", 1)[0])
            return comments_by_num.get(num, [])
        if path.startswith(f"repos/{REPO}/pulls/") and "/reviews" in path:
            num = int(path.split("/pulls/", 1)[1].split("/reviews", 1)[0])
            return reviews_by_pr.get(num, [])
        if path.startswith(f"repos/{REPO}/issues/"):
            num = int(path.rsplit("/", 1)[1])
            for item in all_open_issues:
                if item["number"] == num:
                    return item
            raise ValueError(f"Issue {num} not found")
        if "/actions/workflows/" in path:
            wf = path.split("/actions/workflows/", 1)[1].split("/runs", 1)[0]
            return {"workflow_runs": runs_by_wf.get(wf, [])}
        raise AssertionError(f"Unexpected path: {path}")

    return api_call


class MaintenanceIntakeTests(unittest.TestCase):
    def test_fingerprint_excludes_updated_at_and_bot_comments(self):
        import maintenance_intake as mi

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "body": "Initial dashboard",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        pr_v1 = {
            "number": 9,
            "title": "Phase 1A",
            "body": "Summary",
            "state": "open",
            "draft": True,
            "updated_at": "2026-12-11T10:00:00Z",
            "base": {"ref": "main"},
            "head": {"sha": "1b9102c"},
            "labels": [],
            "html_url": f"https://github.com/{REPO}/pull/9",
        }
        pr_v2 = {**pr_v1, "updated_at": "2026-12-11T11:59:59Z"}
        issue_v1 = {
            "number": 21,
            "title": "[upstream drift] Update",
            "body": "Drift body",
            "state": "open",
            "updated_at": "2026-12-11T10:00:00Z",
            "labels": [],
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "html_url": f"https://github.com/{REPO}/issues/21",
        }
        human_comment = {
            "id": 1,
            "body": "Please check session 01",
            "updated_at": "2026-12-11T10:05:00Z",
            "user": {"login": "Maokami", "type": "User"},
        }
        bot_comment = {
            "id": 2,
            "body": "Automated status ping",
            "updated_at": "2026-12-11T11:00:00Z",
            "user": {"login": "github-actions[bot]", "type": "Bot"},
        }
        runs = {
            "checks.yml": [{"id": 1, "name": "Workbook checks", "head_sha": "1b9102c", "status": "completed", "conclusion": "success", "updated_at": "2026-12-11T10:01:00Z"}]
        }

        key1, _ = mi.collect_queue_snapshot(
            REPO,
            20,
            api_call=_make_fake_api(
                board=board,
                open_prs=[pr_v1],
                open_issues=[issue_v1],
                comments_by_num={9: [human_comment]},
                runs_by_wf=runs,
            ),
        )
        # Adding a bot comment + changing updated_at MUST yield the exact same fingerprint
        key2, _ = mi.collect_queue_snapshot(
            REPO,
            20,
            api_call=_make_fake_api(
                board=board,
                open_prs=[pr_v2],
                open_issues=[{**issue_v1, "updated_at": "2026-12-11T11:55:00Z"}],
                comments_by_num={9: [{**human_comment, "updated_at": "2026-12-11T11:50:00Z"}, bot_comment]},
                runs_by_wf={
                    "checks.yml": [{**runs["checks.yml"][0], "updated_at": "2026-12-11T11:58:00Z"}]
                },
            ),
        )
        self.assertEqual(key1, key2)

        # Adding a human comment MUST change the fingerprint
        key3, _ = mi.collect_queue_snapshot(
            REPO,
            20,
            api_call=_make_fake_api(
                board=board,
                open_prs=[pr_v2],
                open_issues=[issue_v1],
                comments_by_num={9: [human_comment, {"id": 3, "body": "Ready now", "user": {"login": "Maokami", "type": "User"}}]},
                runs_by_wf=runs,
            ),
        )
        self.assertNotEqual(key1, key3)

    def test_duplicate_suppression_force_override_and_debounce(self):
        import maintenance_intake as mi

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "body": "Initial body",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        slept: list[int] = []

        # First run on workflow_dispatch -> no debounce, run=True
        res1 = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "workflow_dispatch", "MAINTENANCE_DEBOUNCE_SECONDS": "60"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board),
            sleep_fn=slept.append,
        )
        self.assertTrue(res1["run"])
        self.assertEqual(slept, [])
        snap_key = res1["key"]

        # Same state already recorded in dashboard body -> skipped
        board_with_marker = {
            **board,
            "body": f"Triaged.\n\n<!-- maintenance-snapshot: {snap_key} -->\n",
        }
        res_dup = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "workflow_dispatch", "MAINTENANCE_DEBOUNCE_SECONDS": "60"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board_with_marker),
            sleep_fn=slept.append,
        )
        self.assertFalse(res_dup["run"])
        self.assertIn("duplicate", res_dup["skip_reason"].lower())

        # force=true bypasses duplicate suppression
        res_force = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "workflow_dispatch", "MAINTENANCE_FORCE": "true"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board_with_marker),
            sleep_fn=slept.append,
        )
        self.assertTrue(res_force["run"])

        # Non-dispatch event (issues) sleeps 60 seconds debounce
        res_event = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "issues", "MAINTENANCE_DEBOUNCE_SECONDS": "60"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board),
            sleep_fn=slept.append,
        )
        self.assertTrue(res_event["run"])
        self.assertEqual(slept, [60])

    def test_missing_dashboard_skips_gracefully(self):
        import maintenance_intake as mi

        res = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "workflow_dispatch"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=None),
            sleep_fn=lambda _: None,
        )
        self.assertFalse(res["run"])
        self.assertIn("dashboard", res["skip_reason"].lower())

    def test_closed_dashboard_link_marker_and_cli_main_outputs(self):
        import os
        import subprocess
        import tempfile
        from unittest.mock import patch
        import maintenance_intake as mi

        closed_board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "closed",
            "body": "",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        res_closed = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "workflow_dispatch", "MAINTENANCE_ISSUE_NUMBER": "20"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=closed_board),
            sleep_fn=lambda _: None,
        )
        self.assertFalse(res_closed["run"])
        self.assertIn("closed", res_closed["skip_reason"].lower())

        # Markdown link marker also recognized; empty login rejected as non-human
        digest_hex = "a" * 64
        self.assertEqual(
            mi.extract_snapshot_markers(f"[Triage](https://example.com#maintenance-snapshot-{digest_hex})"),
            {digest_hex},
        )
        self.assertFalse(mi.is_human_comment({"user": {}}))

        # Workflow lookup failure degrades cleanly to status="none"
        def flaky_wf_api(method: str, path: str, payload=None):
            if "/actions/workflows/" in path:
                raise subprocess.CalledProcessError(1, "gh")
            return _make_fake_api(board=closed_board)(method, path, payload)

        key_err, _ = mi.collect_queue_snapshot(REPO, 20, api_call=flaky_wf_api)
        self.assertEqual(len(key_err), 64)

        # CLI main writes GITHUB_OUTPUT and Step Summary on skip and on run
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "out"
            sum_file = Path(td) / "sum"
            skip_res = {
                "run": False,
                "key": "",
                "dashboard_number": "",
                "observed_at": "2026-12-11 12:00 UTC",
                "items": [],
                "skip_reason": "No dashboard",
            }
            with patch.object(mi, "evaluate_intake", return_value=skip_res), patch.dict(
                os.environ,
                {"GITHUB_OUTPUT": str(out_file), "GITHUB_STEP_SUMMARY": str(sum_file)},
                clear=False,
            ):
                mi.main()
            self.assertIn("run=false\n", out_file.read_text(encoding="utf-8"))
            self.assertIn("No dashboard", sum_file.read_text(encoding="utf-8"))

            run_res = {**skip_res, "run": True, "key": digest_hex, "dashboard_number": "20", "skip_reason": ""}
            with patch.object(mi, "evaluate_intake", return_value=run_res), patch.dict(
                os.environ,
                {"GITHUB_OUTPUT": str(out_file)},
                clear=False,
            ):
                mi.main()
            self.assertIn("run=true\n", out_file.read_text(encoding="utf-8"))

    def test_fingerprint_ignores_self_maintenance_triage_workflow_status(self):
        import maintenance_intake as mi

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "body": "Initial dashboard",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        queried_paths: list[str] = []

        def make_api(triage_status: str):
            base_api = _make_fake_api(
                board=board,
                runs_by_wf={
                    "checks.yml": [
                        {"id": 1, "head_sha": "1b9102c", "status": "completed", "conclusion": "success"}
                    ],
                    "maintenance-triage.lock.yml": [
                        {"id": 99, "head_sha": "1b9102c", "status": triage_status, "conclusion": None}
                    ],
                },
            )

            def wrapped(method: str, path: str, payload=None):
                queried_paths.append(path)
                return base_api(method, path, payload)

            return wrapped

        k_queued, _ = mi.collect_queue_snapshot(REPO, 20, api_call=make_api("queued"))
        k_inprog, _ = mi.collect_queue_snapshot(REPO, 20, api_call=make_api("in_progress"))
        self.assertEqual(k_queued, k_inprog)
        self.assertFalse(
            any("maintenance-triage.lock.yml" in p for p in queried_paths),
            queried_paths,
        )

    def test_collect_queue_snapshot_paginates_comments_and_issues(self):
        import maintenance_intake as mi

        board = {
            "number": 20,
            "title": "[maintenance] Repository status",
            "state": "open",
            "body": "Dashboard",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }
        pr = {
            "number": 9,
            "title": "PR 9",
            "body": "",
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": "abc1234"},
            "labels": [],
            "html_url": f"https://github.com/{REPO}/pull/9",
        }
        page1_bot_comments = [
            {"id": i, "body": f"bot {i}", "user": {"login": "github-actions[bot]", "type": "Bot"}}
            for i in range(1, 101)
        ]
        page2_human_comment = [
            {"id": 101, "body": "Human on page 2", "user": {"login": "Maokami", "type": "User"}}
        ]

        def make_paginated_api(include_page2_human: bool):
            def api_call(method: str, path: str, payload=None):
                assert method == "GET"
                if path.startswith(f"repos/{REPO}/pulls?state=open"):
                    return [pr] if "page=2" not in path else []
                if path.startswith(f"repos/{REPO}/issues?state=open"):
                    return [board] if "page=2" not in path else []
                if path.startswith(f"repos/{REPO}/issues/9/comments"):
                    if "page=2" in path:
                        return page2_human_comment if include_page2_human else []
                    return page1_bot_comments
                if path.startswith(f"repos/{REPO}/pulls/9/reviews"):
                    return []
                if "/actions/workflows/" in path:
                    return {"workflow_runs": []}
                raise AssertionError(f"Unexpected path: {path}")

            return api_call

        key_without, _ = mi.collect_queue_snapshot(REPO, 20, api_call=make_paginated_api(False))
        key_with, _ = mi.collect_queue_snapshot(REPO, 20, api_call=make_paginated_api(True))
        self.assertNotEqual(key_without, key_with)

    def test_non_html_snapshot_link_marker_only_suppresses_duplicate(self):
        import maintenance_intake as mi

        board = {
            "number": 11,
            "title": "[maintenance] Repository status",
            "state": "open",
            "body": "Initial dashboard",
            "user": {"login": "Maokami"},
            "author_association": "OWNER",
        }

        initial = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "schedule", "MAINTENANCE_ISSUE_NUMBER": "11"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(initial["run"])
        snap_key = initial["key"]

        link_only_body = (
            "## Advisory Triage\n\nNo open blockers.\n\n"
            f"[Triage record](https://github.com/{REPO}/actions/runs/48741200161#maintenance-snapshot-{snap_key})\n"
        )
        self.assertNotIn("<!--", link_only_body)
        board_link_only = {**board, "body": link_only_body}

        for event_name in ("schedule", "workflow_dispatch", "issues"):
            with self.subTest(event_name=event_name):
                res_dup = mi.evaluate_intake(
                    env={
                        "GITHUB_EVENT_NAME": event_name,
                        "MAINTENANCE_ISSUE_NUMBER": "11",
                        "MAINTENANCE_DEBOUNCE_SECONDS": "0",
                    },
                    now=NOW,
                    repo=REPO,
                    api_call=_make_fake_api(board=board_link_only),
                    sleep_fn=lambda _: None,
                )
                self.assertFalse(res_dup["run"])
                self.assertIn("duplicate", res_dup["skip_reason"].lower())

        # Queue change invalidates snapshot key even with link-only marker present
        new_pr = {
            "number": 13,
            "title": "New PR",
            "body": "",
            "state": "open",
            "draft": True,
            "base": {"ref": "main"},
            "head": {"sha": "deadbeef"},
            "labels": [],
            "html_url": f"https://github.com/{REPO}/pull/13",
        }
        res_changed = mi.evaluate_intake(
            env={"GITHUB_EVENT_NAME": "schedule", "MAINTENANCE_ISSUE_NUMBER": "11"},
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board_link_only, open_prs=[new_pr]),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res_changed["run"])
        self.assertNotEqual(res_changed["key"], snap_key)

        # force=true overrides non-HTML link duplicate suppression
        res_force = mi.evaluate_intake(
            env={
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "MAINTENANCE_ISSUE_NUMBER": "11",
                "MAINTENANCE_FORCE": "true",
            },
            now=NOW,
            repo=REPO,
            api_call=_make_fake_api(board=board_link_only),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res_force["run"])


if __name__ == "__main__":
    unittest.main()
