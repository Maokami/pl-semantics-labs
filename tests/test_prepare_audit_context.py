"""Unit tests for tools/prepare_audit_context.py."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


SAMPLE_HTML = """<!doctype html>
<html>
<head><style>.hidden { display: none; }</style><script>alert("xss")</script></head>
<body>
<nav><input type="checkbox" id="toc-toggle"><label>Skip navigation</label></nav>
<section>
  <h2 id="ch01-s4">1.3. Evaluation judgments<span class="permalink-widget inline"><a href="find/?name=ch01-s4">🔗</a></span></h2>
  <p>An inference rule derives new claims from established premises.</p>
  <script>console.log("ignore me")</script>
  <p>For x = 3, x + 4 evaluates to 7.</p>
</section>
<section>
  <h2 id="ch01-s5">1.4. Next section</h2>
  <p>Should not leak into ch01-s4 excerpt.</p>
</section>
</body>
</html>
"""


class PrepareAuditContextTests(unittest.TestCase):
    def test_extract_section_strips_scripts_styles_and_adds_boundary_header(self):
        import prepare_audit_context as pac

        excerpt = pac.extract_section_text(SAMPLE_HTML, "ch01-s4")
        self.assertTrue(excerpt.startswith("[UNTRUSTED TEXTBOOK HTML EXCERPT"))
        self.assertIn("1.3. Evaluation judgments", excerpt)
        self.assertIn("An inference rule derives new claims", excerpt)
        self.assertIn("x + 4 evaluates to 7", excerpt)
        self.assertNotIn("alert", excerpt)
        self.assertNotIn("console.log", excerpt)
        self.assertNotIn("display: none", excerpt)
        self.assertNotIn("Should not leak", excerpt)
        self.assertNotIn("🔗", excerpt)

    def test_extract_section_enforces_24kb_limit(self):
        import prepare_audit_context as pac

        huge_para = "Evaluates rule premise conclusion. " * 2000
        html = f'<section><h2 id="ch01-s4">Title</h2><p>{huge_para}</p></section>'
        excerpt = pac.extract_section_text(html, "ch01-s4")
        self.assertLessEqual(len(excerpt.encode("utf-8")), pac.MAX_EXCERPT_BYTES)
        self.assertIn("[TRUNCATED", excerpt)

    def test_extract_section_strips_nav_inside_section(self):
        import prepare_audit_context as pac

        html = (
            '<section>'
            '<h2 id="ch01-s4">1.3. Evaluation judgments</h2>'
            '<nav><a href="#prev">Previous chapter nav</a></nav>'
            '<p>Real section body.</p>'
            '</section>'
        )
        excerpt = pac.extract_section_text(html, "ch01-s4")
        self.assertIn("Real section body.", excerpt)
        self.assertNotIn("Previous chapter nav", excerpt)

    def test_extract_section_truncates_multibyte_utf8_cleanly_at_24kb(self):
        import prepare_audit_context as pac

        unit = "가나다라⊢⇓😀 "
        for pad in range(8):
            with self.subTest(pad=pad):
                huge_para = ("x" * pad) + (unit * 1800)
                html = f'<section><h2 id="ch01-s4">Title</h2><p>{huge_para}</p></section>'
                excerpt = pac.extract_section_text(html, "ch01-s4")
                raw = excerpt.encode("utf-8")
                self.assertLessEqual(len(raw), pac.MAX_EXCERPT_BYTES)
                self.assertEqual(raw.decode("utf-8"), excerpt)
                self.assertIn("[TRUNCATED", excerpt)

    def test_extract_section_raises_when_anchor_missing(self):
        import prepare_audit_context as pac

        with self.assertRaises(ValueError):
            pac.extract_section_text(SAMPLE_HTML, "ch01-s99")

    def test_extract_section_heading_fallback_without_section_wrapper(self):
        import prepare_audit_context as pac

        html = (
            '<body><h2 id="ch02-s3">2.3. Sequencing</h2>'
            '<p>First command updates the state.</p>'
            '<h2 id="ch02-s4">2.4. Conditionals</h2>'
            '<p>Must not appear.</p></body>'
        )
        excerpt = pac.extract_section_text(html, "ch02-s3")
        self.assertIn("2.3. Sequencing", excerpt)
        self.assertIn("First command updates the state.", excerpt)
        self.assertNotIn("Must not appear", excerpt)

    def test_prepare_context_rejects_missing_files_and_release_mismatch(self):
        import prepare_audit_context as pac

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Exercises").mkdir()
            (root / "Solutions").mkdir()
            with self.assertRaises(FileNotFoundError):
                pac.prepare_context(
                    root=root,
                    intake={"session": "99", "audit_key": "0" * 64},
                    output_dir=root / "out",
                    fetch=lambda u: b"",
                )
            (root / "Exercises/Session01.lean").write_text("namespace Lab01\nend Lab01\n")
            (root / "Solutions/Session01.lean").write_text("namespace Lab01\nend Lab01\n")
            with self.assertRaises(RuntimeError):
                pac.prepare_context(
                    root=root,
                    intake={
                        "session": "01",
                        "audit_key": "0" * 64,
                        "textbook_release_sha": "a" * 40,
                    },
                    output_dir=root / "out",
                    fetch=lambda u: json.dumps({"source_commit": "b" * 40}).encode(),
                )

    def test_prepare_context_writes_expected_files_and_fails_on_network_error(self):
        import prepare_audit_context as pac

        sha = "f" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Exercises").mkdir()
            (root / "Solutions").mkdir()
            (root / "PLBook" / "IMP").mkdir(parents=True)
            (root / "Labs").mkdir()
            (root / "tools").mkdir()
            out_dir = root / "out"

            (root / "README.md").write_text(
                "| 01 | Q | [§1.3 Evaluation judgments]"
                "(https://maokami.github.io/programming-languages/chapter-01/#ch01-s4) "
                "| [Exercise 01](Exercises/Session01.lean) | [Solution 01](Solutions/Session01.lean) |\n"
            )
            (root / "UPSTREAM.md").write_text(f"Snapshot `{sha}`.\n")
            (root / "Exercises/Session01.lean").write_text("namespace Lab01\ntheorem plusTwo : True := by sorry\nend Lab01\n")
            (root / "Solutions/Session01.lean").write_text("namespace Lab01\ntheorem plusTwo : True := by trivial\nend Lab01\n")

            lang = "-- lang\n"
            lic = "lic\n"
            ev = "import PLBook.IMP.Language\n\nnamespace PLBook.IMP\n\nend PLBook.IMP\n"
            tc = "leanprover/lean4:v4.29.0\n"
            (root / "PLBook/IMP/Language.lean").write_text(lang)
            (root / "PLBook/IMP/LICENSE.md").write_text(lic)
            (root / "Labs/Evaluation.lean").write_text(ev)
            (root / "lean-toolchain").write_text(tc)
            (root / "tools/upstream.sha256").write_text(
                f"{hashlib.sha256(lang.encode()).hexdigest()}  PLBook/IMP/Language.lean\n"
                f"{hashlib.sha256(lic.encode()).hexdigest()}  PLBook/IMP/LICENSE.md\n"
                f"{hashlib.sha256(ev.encode()).hexdigest()}  Labs/Evaluation.lean\n"
                f"{hashlib.sha256(tc.encode()).hexdigest()}  lean-toolchain\n"
            )

            def fake_fetch(url: str) -> bytes:
                if url.endswith("release.json"):
                    return json.dumps({"source_commit": sha}).encode()
                if url == "https://maokami.github.io/programming-languages/chapter-01/":
                    return SAMPLE_HTML.encode()
                if url.endswith("verso/PLBook/IMP/Language.lean"):
                    return lang.encode()
                if url.endswith("verso/PLBook/IMP/LICENSE.md"):
                    return lic.encode()
                if url.endswith("verso/PLBook/IMP/Arithmetic.lean"):
                    return b"import PLBook.IMP.Language\n\nnamespace PLBook.IMP\n\ndef occurs := 0\n"
                if url.endswith("verso/lean-toolchain"):
                    return tc.encode()
                raise AssertionError(f"Unexpected URL: {url}")

            intake = {
                "session": "01",
                "audit_key": "e" * 64,
                "labs_head_sha": "d" * 40,
                "textbook_release_sha": sha,
            }
            ctx = pac.prepare_context(root=root, intake=intake, output_dir=out_dir, fetch=fake_fetch)
            self.assertEqual(ctx["session"], "01")
            self.assertEqual(ctx["named_theorems"], ["Lab01.plusTwo"])
            self.assertTrue((out_dir / "release.json").exists())
            self.assertTrue((out_dir / "textbook-section-ch01-s4.txt").exists())
            self.assertTrue((out_dir / "upstream-summary.json").exists())
            self.assertTrue((out_dir / "audit-context.json").exists())
            self.assertTrue((out_dir / "audit-summary.md").exists())

            # Network failure raises non-zero error
            with self.assertRaises(RuntimeError):
                pac.prepare_context(
                    root=root,
                    intake=intake,
                    output_dir=root / "out_fail",
                    fetch=lambda url: (_ for _ in ()).throw(RuntimeError("HTTP 503")),
                )


if __name__ == "__main__":
    unittest.main()
