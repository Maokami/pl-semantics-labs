"""Unit tests for tools/check_upstream_drift.py."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


SAMPLE_ARITHMETIC = """import PLBook.IMP.Language

namespace PLBook.IMP

/-- The evaluation judgment of Definition 1.5, on the shared IMP syntax. -/
inductive Evaluates (s : store) : aexp → Int → Prop where
  | literal (n) : Evaluates s (.CONST n) n
  | lookup (x) : Evaluates s (.VAR x) (s x)
  | plus : Evaluates s e m → Evaluates s f n → Evaluates s (.PLUS e f) (m + n)
  | minus : Evaluates s e m → Evaluates s f n → Evaluates s (.MINUS e f) (m - n)

/-- Membership in the free-variable set of Definition 1.9. -/
def occurs (x : ident) : aexp → Prop
  | .CONST _ => False
"""

SAMPLE_EVALUATION = """import PLBook.IMP.Language

namespace PLBook.IMP

/-- The evaluation judgment of Definition 1.5, on the shared IMP syntax. -/
inductive Evaluates (s : store) : aexp → Int → Prop where
  | literal (n) : Evaluates s (.CONST n) n
  | lookup (x) : Evaluates s (.VAR x) (s x)
  | plus : Evaluates s e m → Evaluates s f n → Evaluates s (.PLUS e f) (m + n)
  | minus : Evaluates s e m → Evaluates s f n → Evaluates s (.MINUS e f) (m - n)

end PLBook.IMP
"""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class UpstreamDriftTests(unittest.TestCase):
    def _build_workspace(self, root: Path, readme_text: str, upstream_md: str):
        (root / "PLBook" / "IMP").mkdir(parents=True)
        (root / "Labs").mkdir(parents=True)
        (root / "Exercises").mkdir(parents=True)
        (root / "Solutions").mkdir(parents=True)
        (root / "tools").mkdir(parents=True)

        lang = "-- language\n"
        lic = "LGPL 2.1\n"
        tc = "leanprover/lean4:v4.29.0\n"
        (root / "PLBook/IMP/Language.lean").write_text(lang)
        (root / "PLBook/IMP/LICENSE.md").write_text(lic)
        (root / "Labs/Evaluation.lean").write_text(SAMPLE_EVALUATION)
        (root / "lean-toolchain").write_text(tc)
        (root / "tools/upstream.sha256").write_text(
            f"{_sha256(lang)}  PLBook/IMP/Language.lean\n"
            f"{_sha256(lic)}  PLBook/IMP/LICENSE.md\n"
            f"{_sha256(SAMPLE_EVALUATION)}  Labs/Evaluation.lean\n"
            f"{_sha256(tc)}  lean-toolchain\n"
        )
        (root / "README.md").write_text(readme_text)
        (root / "UPSTREAM.md").write_text(upstream_md)
        (root / "Exercises/Session01.lean").write_text("-- Read Theorem 1.7\n")
        (root / "Solutions/Session01.lean").write_text("-- Read Theorem 1.7\n")
        return {
            "verso/PLBook/IMP/Language.lean": lang.encode(),
            "verso/PLBook/IMP/LICENSE.md": lic.encode(),
            "verso/PLBook/IMP/Arithmetic.lean": SAMPLE_ARITHMETIC.encode(),
            "verso/lean-toolchain": tc.encode(),
        }

    def test_extract_evaluation_excerpt_matches_labs_file(self):
        import check_upstream_drift as cud

        extracted = cud.extract_evaluation_excerpt(SAMPLE_ARITHMETIC)
        self.assertEqual(extracted, SAMPLE_EVALUATION)

    def test_clean_report_has_zero_findings_and_stable_hash(self):
        import check_upstream_drift as cud

        sha = "a" * 40
        readme = (
            "| 01 | Q | [§1.3 Evaluation judgments]"
            "(https://maokami.github.io/programming-languages/chapter-01/#ch01-s4) "
            "| [Exercise 01](Exercises/Session01.lean) |\n"
        )
        upstream_md = f"Snapshot `{sha}` verified.\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_files = self._build_workspace(root, readme, upstream_md)

            def fake_fetch(url: str) -> bytes:
                if url.endswith("release.json"):
                    return json.dumps({"source_commit": sha}).encode()
                for rel, data in raw_files.items():
                    if url.endswith(f"/{sha}/{rel}"):
                        return data
                if url == "https://maokami.github.io/programming-languages/chapter-01/":
                    return b'<section><h2 id="ch01-s4">1.3 Evaluation judgments</h2><p>Theorem 1.7</p></section>'
                raise AssertionError(f"Unexpected URL: {url}")

            report1 = cud.collect_drift_report(root, fetch=fake_fetch)
            report2 = cud.collect_drift_report(root, fetch=fake_fetch)
            self.assertEqual(report1["findings"], [])
            self.assertEqual(report1["drift_hash"], report2["drift_hash"])
            md = cud.render_markdown(report1)
            self.assertIn(f"<!-- upstream-drift-hash: {report1['drift_hash']} -->", md)

    def test_detects_pinned_file_sha_drift_legacy_url_and_missing_anchor(self):
        import check_upstream_drift as cud

        sha = "b" * 40
        old_sha = "1" * 40
        readme = (
            "| 01 | Q | [Evaluation judgments]"
            "(https://pl-semantics-textbook.moonlitwhale2.chatgpt.site/chapter-01/#ch01-s99) "
            "| [Exercise 01](Exercises/Session01.lean) |\n"
        )
        upstream_md = f"Snapshot `{old_sha}`.\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_files = self._build_workspace(root, readme, upstream_md)
            raw_files["verso/PLBook/IMP/Language.lean"] = b"-- changed upstream language\n"

            def fake_fetch(url: str) -> bytes:
                if url.endswith("release.json"):
                    return json.dumps({"source_commit": sha}).encode()
                for rel, data in raw_files.items():
                    if url.endswith(f"/{sha}/{rel}"):
                        return data
                if url == "https://maokami.github.io/programming-languages/chapter-01/":
                    return b'<section><h2 id="ch01-s4">1.3 Evaluation judgments</h2></section>'
                raise AssertionError(f"Unexpected URL: {url}")

            report = cud.collect_drift_report(root, fetch=fake_fetch)
            kinds = {f["kind"] for f in report["findings"]}
            self.assertIn("upstream_commit", kinds)
            self.assertIn("pinned_file_sha", kinds)
            self.assertIn("legacy_url", kinds)
            self.assertIn("missing_anchor", kinds)
            self.assertIn("reference_mismatch", kinds)

    def test_detects_reference_mismatch_and_excludes_external_repo_commits(self):
        import check_upstream_drift as cud

        sha = "a" * 40
        external_leroy_sha = "f" * 40
        external_love_sha = "e" * 40
        readme = (
            "| 01 | Q | [§1.3 Evaluation judgments]"
            "(https://maokami.github.io/programming-languages/chapter-01/#ch01-s4) "
            "| [Exercise 01](Exercises/Session01.lean) |\n"
        )
        upstream_md = (
            f"Snapshot `{sha}` verified.\n"
            f"[Leroy](https://github.com/leanprover/LeroyCompilerVerificationCourse/tree/{external_leroy_sha})\n"
            f"[LoVe](https://github.com/lean-forward/logical_verification_2026/blob/{external_love_sha}/lean/LoVe.lean)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_files = self._build_workspace(root, readme, upstream_md)

            def fake_fetch(url: str) -> bytes:
                if url.endswith("release.json"):
                    return json.dumps({"source_commit": sha}).encode()
                for rel, data in raw_files.items():
                    if url.endswith(f"/{sha}/{rel}"):
                        return data
                if url == "https://maokami.github.io/programming-languages/chapter-01/":
                    # Anchor exists, but cited Theorem 1.7 is absent!
                    return b'<section><h2 id="ch01-s4">1.3 Evaluation judgments</h2><p>Theorem 1.9</p></section>'
                raise AssertionError(f"Unexpected URL: {url}")

            report = cud.collect_drift_report(root, fetch=fake_fetch)
            self.assertEqual(report["recorded_commits"], [sha])
            self.assertEqual([f["kind"] for f in report["findings"]], ["reference_mismatch"])
            self.assertIn("Theorem 1.7", report["findings"][0]["detail"])

    def test_issue_sync_idempotency_dry_run_update_and_resolution(self):
        import check_upstream_drift as cud

        report_with_drift = {
            "release_commit": "c" * 40,
            "recorded_commits": ["1" * 40],
            "pinned_files": [],
            "readings": [],
            "findings": [{"kind": "pinned_file_sha", "target": "PLBook/IMP/Language.lean", "detail": "differs"}],
            "drift_hash": "deadbeef" * 8,
        }
        body = cud.render_markdown(report_with_drift)

        # 1) dry_run performs zero writes
        calls = []
        action = cud.sync_drift_issue(
            report_with_drift,
            apply_issue=False,
            api_call=lambda method, path, payload=None: calls.append((method, path, payload)),
        )
        self.assertEqual(action, "dry_run")
        self.assertEqual(calls, [])

        # 2) Same hash on existing open issue -> idempotent no-op
        calls.clear()

        def api_same_hash(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET" and path.startswith("repos/") and "/issues?" in path:
                return [
                    {
                        "number": 12,
                        "title": "[upstream drift] Textbook updates",
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": body,
                    }
                ]
            raise AssertionError(f"Unexpected write: {method} {path}")

        action = cud.sync_drift_issue(report_with_drift, apply_issue=True, api_call=api_same_hash)
        self.assertEqual(action, "unchanged")

        # 3) Different hash on existing open issue -> PATCH update
        calls.clear()

        def api_diff_hash(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET":
                return [
                    {
                        "number": 12,
                        "title": "[upstream drift] Old",
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": "<!-- upstream-drift-hash: old -->",
                    }
                ]
            if method == "PATCH":
                return {"number": 12}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action = cud.sync_drift_issue(report_with_drift, apply_issue=True, api_call=api_diff_hash)
        self.assertEqual(action, "updated")
        self.assertTrue(any(m == "PATCH" and p.endswith("/issues/12") for m, p, _ in calls))

        # 4) No open issue and drift > 0 -> POST create
        calls.clear()

        def api_create(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET":
                return []
            if method == "POST":
                return {"number": 15}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action = cud.sync_drift_issue(report_with_drift, apply_issue=True, api_call=api_create)
        self.assertEqual(action, "created")
        self.assertTrue(any(m == "POST" and p.endswith("/issues") for m, p, _ in calls))

        # 5) Zero drift with open issue -> posts resolution guidance comment once (idempotent)
        clean_report = {**report_with_drift, "findings": [], "drift_hash": "0" * 64}
        calls.clear()

        def api_resolve(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET" and "/comments" not in path:
                return [
                    {
                        "number": 12,
                        "title": "[upstream drift] Old",
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": body,
                    }
                ]
            if method == "GET" and "/comments" in path:
                return []
            if method == "POST" and "/comments" in path:
                return {"id": 99}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action = cud.sync_drift_issue(clean_report, apply_issue=True, api_call=api_resolve)
        self.assertEqual(action, "resolved_comment")
        self.assertTrue(any(m == "POST" and "/issues/12/comments" in p for m, p, _ in calls))

        # 6) Already resolved comment present -> idempotent no-op
        resolved_marker = f"<!-- upstream-drift-resolved: {clean_report['drift_hash']} -->"

        def api_already_resolved(method, path, payload=None):
            if method == "GET" and "/comments" not in path:
                return [
                    {
                        "number": 12,
                        "title": "[upstream drift] Old",
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": body,
                    }
                ]
            if method == "GET" and "/comments" in path:
                return [
                    {
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                        "body": f"Done\n{resolved_marker}",
                    }
                ]
            raise AssertionError(f"Unexpected write: {method} {path}")

        self.assertEqual(
            cud.sync_drift_issue(clean_report, apply_issue=True, api_call=api_already_resolved),
            "already_resolved",
        )

        # 7) Zero drift and no open issue -> clean
        self.assertEqual(
            cud.sync_drift_issue(clean_report, apply_issue=True, api_call=lambda m, p, d=None: []),
            "clean",
        )

    def test_sync_drift_issue_ignores_pull_requests_and_untrusted_spoofed_issues(self):
        import check_upstream_drift as cud

        report_with_drift = {
            "release_commit": "c" * 40,
            "recorded_commits": ["1" * 40],
            "pinned_files": [],
            "readings": [],
            "findings": [{"kind": "pinned_file_sha", "target": "PLBook/IMP/Language.lean", "detail": "differs"}],
            "drift_hash": "deadbeef" * 8,
        }
        body = cud.render_markdown(report_with_drift)
        calls = []

        def api_pr_and_spoof(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET":
                return [
                    {
                        "number": 91,
                        "title": "[upstream drift] PR pretending to be tracking issue",
                        "user": {"login": "Maokami"},
                        "author_association": "OWNER",
                        "pull_request": {"url": "https://api.github.com/repos/x/y/pulls/91"},
                        "body": body,
                    },
                    {
                        "number": 92,
                        "title": "[upstream drift] External spoofed issue",
                        "user": {"login": "outsider"},
                        "author_association": "NONE",
                        "body": body,
                    },
                ]
            if method == "POST":
                return {"number": 93}
            raise AssertionError(f"Unexpected call: {method} {path}")

        action = cud.sync_drift_issue(report_with_drift, apply_issue=True, api_call=api_pr_and_spoof)
        self.assertEqual(action, "created")
        self.assertTrue(any(m == "POST" and p.endswith("/issues") for m, p, _ in calls))

    def test_extract_evaluation_excerpt_raises_without_occurs(self):
        import check_upstream_drift as cud

        with self.assertRaises(ValueError):
            cud.extract_evaluation_excerpt("import PLBook.IMP.Language\n")


if __name__ == "__main__":
    unittest.main()
