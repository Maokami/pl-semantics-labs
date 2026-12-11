"""Unit and property tests for tools/pr_event.py (v0.4.1 single-owner semantics)."""

from __future__ import annotations

import random
import subprocess
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

REPO = "Maokami/pl-semantics-labs"
BASE = "main"
SHA = "a" * 40
OTHER = "b" * 40
MERGE = "c" * 40


def make_run(run_id: int = 7, **changes):
    value = {
        "id": run_id,
        "path": ".github/workflows/pr-activity.yml",
        "event": "pull_request",
        "conclusion": "success",
        "status": "completed",
        "repository": {"full_name": REPO},
        "head_sha": SHA,
        "head_branch": "feat/lab04",
        "head_repository": {"id": 1, "full_name": REPO, "owner": {"login": "Maokami"}},
        "pull_requests": [{"number": 12}],
        "created_at": "2026-12-11T00:01:00Z",
    }
    value.update(changes)
    value.setdefault("updated_at", value["created_at"])
    return value


def make_pull(number: int = 12, **changes):
    value = {
        "number": number,
        "base": {"ref": BASE, "repo": {"full_name": REPO}},
        "head": {"sha": SHA, "ref": "feat/lab04", "repo": {"id": 1, "full_name": REPO}},
        "merge_commit_sha": None,
        "created_at": "2026-12-01T00:00:00Z",
        "closed_at": None,
    }
    value.update(changes)
    value["head"].setdefault("ref", "feat/lab04")
    return value


class FakeApi:
    def __init__(
        self,
        run_value,
        pulls,
        events=(),
        commit_pulls=None,
        head_pulls=None,
        producer_runs=None,
    ):
        self.run = run_value
        self.pulls = {p["number"]: p for p in pulls}
        self.events = list(events)
        self.commit_pulls = commit_pulls
        self.head_pulls = head_pulls
        self.producer_runs = [run_value] if producer_runs is None else list(producer_runs)
        self.paths: list[str] = []

    def __call__(self, path: str, paginate: bool = False):
        self.paths.append(path)
        if path == f"repos/{REPO}/actions/runs/{self.run['id']}":
            return self.run
        if path.startswith(f"repos/{REPO}/actions/workflows/pr-activity.yml/runs?"):
            return {"workflow_runs": self.producer_runs}
        if "/commits/" in path:
            if self.commit_pulls is None:
                raise subprocess.CalledProcessError(1, "gh")
            return [{"number": n} for n in self.commit_pulls]
        if path.startswith(f"repos/{REPO}/pulls?"):
            return [{"number": n} for n in (self.head_pulls or [])]
        if path.startswith(f"repos/{REPO}/pulls/"):
            num = int(path.rsplit("/", 1)[1])
            return self.pulls[num]
        if path.endswith("/events?per_page=100"):
            return self.events
        raise AssertionError(f"Unexpected API path: {path}")


class PrEventTests(unittest.TestCase):
    def _run_outputs(self, fake: FakeApi, run_id: str | None = None):
        import pr_event

        target_id = str(fake.run["id"]) if run_id is None else run_id
        with patch.object(pr_event, "api", fake):
            return pr_event.outputs(REPO, target_id)

    def test_valid_same_repo_pr_and_concurrency_key(self):
        fake = FakeApi(make_run(), [make_pull()])
        result = self._run_outputs(fake)
        self.assertEqual(result["valid"], "true")
        self.assertEqual(result["number"], "12")
        self.assertEqual(result["same_repo"], "true")
        self.assertEqual(result["state_change"], "false")
        self.assertEqual(result["concurrency_key"], f"pr-{REPO}:feat/lab04")

    def test_fork_found_via_head_label_only(self):
        fork_repo = {"id": 2, "full_name": "learner/pl-semantics-labs", "owner": {"login": "learner"}}
        fake = FakeApi(
            make_run(head_repository=fork_repo, pull_requests=[]),
            [make_pull(head={"sha": SHA, "ref": "feat/lab04", "repo": {"id": 2, "full_name": "learner/pl-semantics-labs"}})],
            head_pulls=[12],
        )
        result = self._run_outputs(fake)
        self.assertEqual(result["valid"], "true")
        self.assertEqual(result["number"], "12")
        self.assertEqual(result["same_repo"], "false")
        self.assertEqual(result["concurrency_key"], "pr-learner/pl-semantics-labs:feat/lab04")
        self.assertTrue(any("head=learner%3Afeat%2Flab04" in p for p in fake.paths))

    def test_rejects_untrusted_mismatched_and_sibling_branch_signals(self):
        fork_repo = {"id": 2, "full_name": "learner/pl-semantics-labs", "owner": {"login": "learner"}}
        sibling = make_pull(13, head={"sha": SHA, "ref": "sibling", "repo": {"id": 1, "full_name": REPO}})
        moved = make_pull(head={"sha": OTHER, "ref": "feat/lab04", "repo": {"id": 1, "full_name": REPO}})
        cases = [
            ("wrong producer path", FakeApi(make_run(path=".github/workflows/other.yml"), [make_pull()])),
            ("wrong repository", FakeApi(make_run(repository={"full_name": "other/repo"}), [make_pull()])),
            ("failed producer", FakeApi(make_run(conclusion="failure"), [make_pull()])),
            ("deleted fork", FakeApi(make_run(head_repository=None), [make_pull()])),
            ("moved head", FakeApi(make_run(), [moved])),
            ("other branch sharing commit", FakeApi(make_run(pull_requests=[]), [sibling], commit_pulls=[13])),
            ("own head moved with sibling", FakeApi(make_run(), [moved, sibling], commit_pulls=[13])),
            ("other base", FakeApi(make_run(), [make_pull(base={"ref": "dev", "repo": {"full_name": REPO}})])),
            ("fork claims base PR", FakeApi(make_run(head_repository=fork_repo, pull_requests=[]), [make_pull()], commit_pulls=[12])),
            ("ambiguous two matches", FakeApi(make_run(pull_requests=[{"number": 12}, {"number": 13}]), [make_pull(), make_pull(13)])),
        ]
        for label, fake in cases:
            with self.subTest(label=label):
                result = self._run_outputs(fake)
                self.assertEqual(result["valid"], "false")
                self.assertEqual(result["state_change"], "false")

    def test_resolves_squash_merge_and_close_alongside_sibling(self):
        sibling = make_pull(13, head={"sha": SHA, "ref": "sibling", "repo": {"id": 1, "full_name": REPO}})
        merged = make_pull(merge_commit_sha=MERGE, closed_at="2026-12-11T00:00:58Z")
        for label, fake in [
            ("squash merge", FakeApi(make_run(head_sha=MERGE, pull_requests=[]), [merged, sibling], commit_pulls=[12, 13])),
            ("plain close", FakeApi(make_run(), [make_pull(closed_at="2026-12-11T00:00:58Z"), sibling], commit_pulls=[12, 13])),
        ]:
            with self.subTest(label=label):
                result = self._run_outputs(fake)
                self.assertEqual((result["valid"], result["number"]), ("true", "12"))

    def test_v041_single_owner_state_change_deduplication(self):
        # Opened at 00:00:40, labeled at 00:01:39. Only opening_run owns the opening.
        opened_pr = make_pull(created_at="2026-12-11T00:00:40Z")
        opening_run = make_run(6, created_at="2026-12-11T00:00:41Z")
        label_run = make_run(7, created_at="2026-12-11T00:01:40Z")
        runs = [label_run, opening_run]

        fake_label = FakeApi(
            label_run,
            [opened_pr],
            events=[{"event": "labeled", "created_at": "2026-12-11T00:01:39Z"}],
            producer_runs=runs,
        )
        self.assertEqual(self._run_outputs(fake_label)["state_change"], "false")

        fake_open = FakeApi(opening_run, [opened_pr], producer_runs=runs)
        self.assertEqual(self._run_outputs(fake_open)["state_change"], "true")

        # Synchronize run right after ready_for_review does not dispatch twice.
        ready_ev = [{"event": "ready_for_review", "created_at": "2026-12-11T00:00:55Z"}]
        ready_run = make_run(6, created_at="2026-12-11T00:00:56Z")
        sync_run = make_run(7, created_at="2026-12-11T00:00:59Z")
        self.assertEqual(
            self._run_outputs(FakeApi(sync_run, [make_pull()], ready_ev, producer_runs=[sync_run, ready_run]))["state_change"],
            "false",
        )

        # Fork run on same branch name does not steal ownership.
        fork_run = make_run(
            5,
            created_at="2026-12-11T00:00:55Z",
            head_repository={"id": 2, "full_name": "learner/pl-semantics-labs", "owner": {"login": "learner"}},
        )
        self.assertEqual(
            self._run_outputs(FakeApi(sync_run, [make_pull()], ready_ev, producer_runs=[sync_run, fork_run]))["state_change"],
            "true",
        )

    def test_v041_push_right_after_opening_hands_over_once(self):
        opened_at = "2026-12-11T00:00:40Z"
        opening = make_run(6, created_at="2026-12-11T00:00:41Z", updated_at="2026-12-11T00:01:20Z")
        push = make_run(7, head_sha=OTHER, created_at="2026-12-11T00:00:50Z", updated_at="2026-12-11T00:01:10Z")
        moved = make_pull(created_at=opened_at, head={"sha": OTHER, "ref": "feat/lab04", "repo": {"id": 1, "full_name": REPO}})

        self.assertEqual(self._run_outputs(FakeApi(push, [moved], producer_runs=[opening, push]))["state_change"], "true")
        self.assertEqual(self._run_outputs(FakeApi(opening, [moved], producer_runs=[opening, push]))["valid"], "false")

        # Unfinished earlier run on the same head SHA keeps undecided; failed earlier run hands over.
        in_prog_same = make_run(
            6,
            head_sha=OTHER,
            created_at="2026-12-11T00:00:41Z",
            updated_at="2026-12-11T00:00:45Z",
            status="in_progress",
            conclusion=None,
        )
        failed = make_run(6, created_at="2026-12-11T00:00:41Z", updated_at="2026-12-11T00:00:45Z", conclusion="failure")
        self.assertEqual(self._run_outputs(FakeApi(push, [moved], producer_runs=[in_prog_same, push]))["state_change"], "false")
        self.assertEqual(self._run_outputs(FakeApi(push, [moved], producer_runs=[failed, push]))["state_change"], "true")

    def test_unfinished_stale_sha_opened_does_not_block_newer_synchronize(self):
        import pr_event

        opened_at = "2026-12-11T00:00:40Z"
        stale_opened = make_run(
            6,
            head_sha=SHA,
            created_at="2026-12-11T00:00:41Z",
            updated_at="2026-12-11T00:00:45Z",
            status="in_progress",
            conclusion=None,
        )
        sync_run = make_run(
            7,
            head_sha=OTHER,
            created_at="2026-12-11T00:00:50Z",
            updated_at="2026-12-11T00:01:05Z",
            status="completed",
            conclusion="success",
        )
        moved = make_pull(
            created_at=opened_at,
            head={"sha": OTHER, "ref": "feat/lab04", "repo": {"id": 1, "full_name": REPO}},
        )

        # Stale-SHA unfinished opened run must NOT block current-SHA completed synchronize run.
        self.assertEqual(pr_event.owner([stale_opened, sync_run], sync_run, moved)["id"], 7)
        result = self._run_outputs(FakeApi(sync_run, [moved], producer_runs=[stale_opened, sync_run]))
        self.assertEqual(result["valid"], "true")
        self.assertEqual(result["state_change"], "true")

        # Same-SHA unfinished earlier run still blocks later completed run on that SHA.
        same_sha_in_prog = make_run(
            8,
            head_sha=OTHER,
            created_at="2026-12-11T00:00:48Z",
            updated_at="2026-12-11T00:00:55Z",
            status="in_progress",
            conclusion=None,
        )
        self.assertIsNone(pr_event.owner([stale_opened, same_sha_in_prog, sync_run], sync_run, moved))
        blocked = self._run_outputs(
            FakeApi(sync_run, [moved], producer_runs=[stale_opened, same_sha_in_prog, sync_run])
        )
        self.assertEqual(blocked["state_change"], "false")

    def test_v041_merge_close_does_not_supersede_opening_run(self):
        import pr_event

        opened_at = "2026-12-11T00:00:40Z"
        merged = make_pull(created_at=opened_at, merge_commit_sha=MERGE, closed_at="2026-12-11T00:00:49Z")
        slow = make_run(6, created_at="2026-12-11T00:00:41Z", updated_at="2026-12-11T00:01:20Z")
        closing = make_run(7, head_sha=MERGE, pull_requests=[], created_at="2026-12-11T00:00:50Z")
        runs = [slow, closing]

        self.assertEqual(self._run_outputs(FakeApi(slow, [merged], producer_runs=runs))["state_change"], "true")
        self.assertEqual(self._run_outputs(FakeApi(closing, [merged], producer_runs=runs, commit_pulls=[12]))["state_change"], "true")
        self.assertEqual(pr_event.owner(runs, closing, merged)["id"], 6)

    def test_state_change_excludes_events_older_than_3_minute_window(self):
        # Run starts at 00:10:00Z; WINDOW is 3 minutes -> cutoff is 00:07:00Z.
        run = make_run(20, created_at="2026-12-11T00:10:00Z")
        at_boundary_ev = [{"event": "ready_for_review", "created_at": "2026-12-11T00:07:00Z"}]
        past_boundary_ev = [{"event": "ready_for_review", "created_at": "2026-12-11T00:06:59Z"}]
        ten_min_old_ev = [{"event": "ready_for_review", "created_at": "2026-12-11T00:00:00Z"}]

        self.assertEqual(
            self._run_outputs(FakeApi(run, [make_pull()], at_boundary_ev, producer_runs=[run]))["state_change"],
            "true",
        )
        self.assertEqual(
            self._run_outputs(FakeApi(run, [make_pull()], past_boundary_ev, producer_runs=[run]))["state_change"],
            "false",
        )
        self.assertEqual(
            self._run_outputs(FakeApi(run, [make_pull()], ten_min_old_ev, producer_runs=[run]))["state_change"],
            "false",
        )

    def test_run_id_must_be_decimal(self):
        import pr_event

        with self.assertRaises(ValueError):
            pr_event.outputs(REPO, "12; rm -rf")

    def test_main_writes_github_output(self):
        import os
        import tempfile
        import pr_event

        fake = FakeApi(make_run(), [make_pull()])
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "github_output"
            with patch.object(pr_event, "api", fake), patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": REPO,
                    "RUN_ID": "7",
                    "GITHUB_OUTPUT": str(out_path),
                },
                clear=False,
            ):
                pr_event.main()
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("valid=true\n", text)
            self.assertIn("number=12\n", text)
            self.assertIn(f"concurrency_key=pr-{REPO}:feat/lab04\n", text)

    def test_owner_single_ownership_property_seeded(self):
        """Property test (seed=20261211): for any sequence of runs, at most one run claims ownership."""
        import pr_event

        rng = random.Random(20261211)
        pr = make_pull(merge_commit_sha=MERGE)
        shas = [SHA, OTHER, MERGE]

        for trial in range(200):
            count = rng.randint(1, 6)
            runs = []
            t = 0
            for idx in range(count):
                t += rng.randint(1, 15)
                done = t + rng.randint(0, 40)
                status = rng.choice(["completed", "completed", "completed", "in_progress"])
                conclusion = None if status != "completed" else rng.choice(["success", "success", "failure"])
                runs.append(
                    make_run(
                        100 + idx,
                        head_sha=rng.choice(shas),
                        status=status,
                        conclusion=conclusion,
                        created_at=f"2026-12-11T00:{t // 60:02d}:{t % 60:02d}Z",
                        updated_at=f"2026-12-11T00:{done // 60:02d}:{done % 60:02d}Z",
                    )
                )
            owners = [
                r["id"]
                for r in runs
                if (chosen := pr_event.owner(runs, r, pr)) is not None and chosen["id"] == r["id"]
            ]
            # At most one completed successful non-superseded run can claim ownership.
            # (If an unfinished run blocks later ones, only runs up to that unfinished run can see themselves.)
            completed_success_owners = [
                r["id"]
                for r in runs
                if r["status"] == "completed"
                and r["conclusion"] == "success"
                and not pr_event.superseded(r, runs[runs.index(r) + 1 :], pr)
                and (chosen := pr_event.owner(runs, r, pr)) is not None
                and chosen["id"] == r["id"]
            ]
            self.assertLessEqual(
                len(completed_success_owners),
                1,
                f"Trial {trial}: multiple completed successful owners {completed_success_owners} in {runs}",
            )


if __name__ == "__main__":
    unittest.main()
