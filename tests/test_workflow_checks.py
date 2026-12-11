"""Unit tests for tools/check_workflow_locks.py and tools/check_workflow_policy.py."""

from decimal import Decimal
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

try:
    from hypothesis import given, settings, strategies as st

    HAS_HYPOTHESIS = True
except ImportError:
    HAS_HYPOTHESIS = False


def _valid_agentic_md(extra_frontmatter: str = "", tools_block: str | None = None,
                      permissions_block: str | None = None,
                      on_permissions_block: str | None = None,
                      concurrency_block: str | None = None,
                      engine_block: str | None = None,
                      limits_block: str | None = None) -> str:
    on_perms = on_permissions_block if on_permissions_block is not None else """  permissions:
    actions: read
    contents: read
    issues: read"""
    perms = permissions_block if permissions_block is not None else """permissions:
  contents: read
  issues: read"""
    conc = concurrency_block if concurrency_block is not None else """concurrency:
  group: lab-audit
  job-discriminator: ${{ github.run_id }}
  cancel-in-progress: false"""
    eng = engine_block if engine_block is not None else """engine:
  id: claude
  model: haiku
  args: ["--max-budget-usd", "0.50"]"""
    limits = limits_block if limits_block is not None else """max-turns: 16
max-ai-credits: 25
timeout-minutes: 12"""
    tools = tools_block if tools_block is not None else """tools:
  bash: false
  cli-proxy: false
  edit: false
  github:
    read-only: true
    toolsets: [repos, issues]"""
    return f"""---
name: Lab reading audit
description: Audit one session.
on:
{on_perms}
  workflow_dispatch:
{perms}
{conc}
{eng}
{limits}
{tools}
{extra_frontmatter}
safe-outputs:
  staged: true
  noop:
    report-as-issue: false
---

Prompt body.
"""


class WorkflowLocksTests(unittest.TestCase):
    def _make_repo(self, root: Path, md_names=("lab-audit.md",),
                   lock_contents=None, actions_lock=b'{"entries":{}}\n'):
        wf = root / ".github" / "workflows"
        aw = root / ".github" / "aw"
        wf.mkdir(parents=True)
        aw.mkdir(parents=True)
        (aw / "actions-lock.json").write_bytes(actions_lock)
        for name in md_names:
            (wf / name).write_text("---\nname: Test\n---\nBody\n")
        for name, data in (lock_contents or {}).items():
            (wf / name).write_bytes(data)

    def test_rejects_wrong_gh_aw_version(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(root, lock_contents={"lab-audit.lock.yml": b"ok\n"})
            with self.assertRaises(SystemExit) as ctx:
                cwl.check_locks(
                    root=root,
                    check_output=lambda cmd, **kw: "gh aw version v1.2.1\n",
                )
            self.assertIn("v1.2.2", str(ctx.exception))

    def test_passes_when_recompiled_bytes_match(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(root, lock_contents={"lab-audit.lock.yml": b"compiled-lock\n"})

            def fake_run(cmd, cwd=None, check=False, **kw):
                return subprocess.CompletedProcess(cmd, 0)

            cwl.check_locks(
                root=root,
                check_output=lambda cmd, **kw: "gh aw version v1.2.2\n",
                runner=fake_run,
            )

    def test_fails_when_lock_bytes_drift(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(root, lock_contents={"lab-audit.lock.yml": b"stale-lock\n"})

            def fake_run(cmd, cwd=None, check=False, **kw):
                if cmd[:3] == ["gh", "aw", "compile"]:
                    (Path(cwd) / ".github/workflows/lab-audit.lock.yml").write_bytes(b"fresh-lock\n")
                return subprocess.CompletedProcess(cmd, 0)

            with self.assertRaises(SystemExit) as ctx:
                cwl.check_locks(
                    root=root,
                    check_output=lambda cmd, **kw: "gh aw version v1.2.2\n",
                    runner=fake_run,
                )
            self.assertIn("differ", str(ctx.exception).lower())

    def test_fails_when_lock_missing_for_markdown(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(root, md_names=("lab-audit.md", "extra.md"),
                            lock_contents={"lab-audit.lock.yml": b"ok\n"})

            def fake_run(cmd, cwd=None, check=False, **kw):
                return subprocess.CompletedProcess(cmd, 0)

            with self.assertRaises(SystemExit) as ctx:
                cwl.check_locks(
                    root=root,
                    check_output=lambda cmd, **kw: "gh aw version v1.2.2\n",
                    runner=fake_run,
                )
            self.assertIn("extra.lock.yml", str(ctx.exception))

    def test_fails_when_orphan_lock_exists(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(
                root,
                md_names=("lab-audit.md",),
                lock_contents={
                    "lab-audit.lock.yml": b"ok\n",
                    "orphan.lock.yml": b"stale\n",
                },
            )

            def fake_run(cmd, cwd=None, check=False, **kw):
                return subprocess.CompletedProcess(cmd, 0)

            with self.assertRaises(SystemExit) as ctx:
                cwl.check_locks(
                    root=root,
                    check_output=lambda cmd, **kw: "gh aw version v1.2.2\n",
                    runner=fake_run,
                )
            self.assertIn("orphan.lock.yml", str(ctx.exception))

    def test_fails_when_actions_lock_differs(self):
        import check_workflow_locks as cwl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_repo(root, lock_contents={"lab-audit.lock.yml": b"ok\n"})

            def fake_run(cmd, cwd=None, check=False, **kw):
                if cmd[:3] == ["gh", "aw", "compile"]:
                    (Path(cwd) / ".github/aw/actions-lock.json").write_bytes(b'{"entries":{"x":{}}}\n')
                return subprocess.CompletedProcess(cmd, 0)

            with self.assertRaises(SystemExit) as ctx:
                cwl.check_locks(
                    root=root,
                    check_output=lambda cmd, **kw: "gh aw version v1.2.2\n",
                    runner=fake_run,
                )
            self.assertIn("actions-lock.json", str(ctx.exception))


class WorkflowPolicyTests(unittest.TestCase):
    def _write_workflows(self, root: Path, files: dict[str, str]):
        wf = root / ".github" / "workflows"
        wf.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (wf / name).write_text(content)

    def test_valid_workflows_pass(self):
        import check_workflow_policy as cwp

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_workflows(
                root,
                {
                    "checks.yml": "name: Checks\non: [push, pull_request]\njobs: {}\n",
                    "lab-audit.md": _valid_agentic_md(),
                },
            )
            self.assertEqual(cwp.check_repository(root), [])

    def test_rejects_pull_request_target_in_mapping_list_and_string(self):
        import check_workflow_policy as cwp

        samples = [
            "name: Bad1\non:\n  pull_request_target:\n    types: [opened]\njobs: {}\n",
            "name: Bad2\non: [push, pull_request_target]\njobs: {}\n",
            "name: Bad3\non: pull_request_target\njobs: {}\n",
            "name: Bad4\n'on':\n  pull_request_target: {}\njobs: {}\n",
        ]
        for idx, content in enumerate(samples):
            with self.subTest(sample=idx):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"bad.yml": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(any("pull_request_target" in e for e in errors), errors)

    def test_rejects_budget_above_two_dollars_and_invalid_engine(self):
        import check_workflow_policy as cwp

        cases = [
            ("wrong engine id", _valid_agentic_md(engine_block="engine:\n  id: codex\n  model: haiku\n  args: ['--max-budget-usd', '0.50']")),
            ("missing model", _valid_agentic_md(engine_block="engine:\n  id: claude\n  args: ['--max-budget-usd', '0.50']")),
            ("budget too high", _valid_agentic_md(engine_block="engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', '2.01']")),
            ("budget equals syntax too high", _valid_agentic_md(engine_block="engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd=2.50']")),
            ("missing budget", _valid_agentic_md(engine_block="engine:\n  id: claude\n  model: haiku")),
            ("max-turns too high", _valid_agentic_md(limits_block="max-turns: 51\nmax-ai-credits: 25\ntimeout-minutes: 12")),
            ("max-ai-credits too high", _valid_agentic_md(limits_block="max-turns: 16\nmax-ai-credits: 101\ntimeout-minutes: 12")),
            ("missing timeout", _valid_agentic_md(limits_block="max-turns: 16\nmax-ai-credits: 25")),
            ("cancel-in-progress true", _valid_agentic_md(concurrency_block="concurrency:\n  group: lab-audit\n  cancel-in-progress: true")),
            ("missing concurrency", _valid_agentic_md(concurrency_block="")),
            ("web-fetch enabled", _valid_agentic_md(tools_block="tools:\n  bash: false\n  web-fetch:")),
            ("top-level write permission", _valid_agentic_md(permissions_block="permissions:\n  contents: read\n  issues: write")),
            ("on.permissions write", _valid_agentic_md(on_permissions_block="  permissions:\n    contents: write")),
        ]
        for label, content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-audit.md": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy failure for {label}")

    def test_allows_budget_at_exact_upper_bound_and_equals_form(self):
        import check_workflow_policy as cwp

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_workflows(
                root,
                {
                    "lab-audit.md": _valid_agentic_md(
                        engine_block="engine:\n  id: claude\n  model: sonnet\n  args: ['--verbose', '--max-budget-usd=2.00']",
                        limits_block="max-turns: 50\nmax-ai-credits: 100\ntimeout-minutes: 30",
                    )
                },
            )
            self.assertEqual(cwp.check_repository(root), [])

    def test_rejects_malformed_yaml_frontmatter_and_string_write_permissions(self):
        import check_workflow_policy as cwp

        cases = [
            ("bad.yml", ":\n  - [\n"),
            ("bad.md", "no frontmatter here\n"),
            ("unterminated.md", "---\nname: Oops\n"),
            (
                "write_all.md",
                _valid_agentic_md(permissions_block="permissions: write-all"),
            ),
            (
                "bad_budget.md",
                _valid_agentic_md(engine_block="engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', 'abc']"),
            ),
        ]
        for filename, content in cases:
            with self.subTest(file=filename):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {filename: content})
                    self.assertTrue(cwp.check_repository(root))

    def test_actual_repository_passes_policy(self):
        import check_workflow_policy as cwp

        self.assertEqual(cwp.check_repository(ROOT), [])

    def test_rejects_duplicate_and_non_finite_budget_flags(self):
        import check_workflow_policy as cwp

        cases = [
            (
                "duplicate budget flags",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', '0.50', '--max-budget-usd', '999.00']",
            ),
            (
                "duplicate equals budget flags",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd=0.50', '--max-budget-usd=0.50']",
            ),
            (
                "NaN budget",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', 'NaN']",
            ),
            (
                "sNaN budget",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', 'sNaN']",
            ),
            (
                "Infinity budget",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', 'Infinity']",
            ),
            (
                "negative Infinity budget",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', '-Infinity']",
            ),
            (
                "dangling budget flag without value",
                "engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd']",
            ),
        ]
        for label, engine_block in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-audit.md": _valid_agentic_md(engine_block=engine_block)})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy error for {label}")

    def test_budget_turns_credits_boundary_sweep(self):
        import check_workflow_policy as cwp

        def check_combo(budget_str: str, turns: int, credits: int) -> None:
            content = _valid_agentic_md(
                engine_block=f"engine:\n  id: claude\n  model: haiku\n  args: ['--max-budget-usd', '{budget_str}']",
                limits_block=f"max-turns: {turns}\nmax-ai-credits: {credits}\ntimeout-minutes: 12",
            )
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                self._write_workflows(root, {"lab-audit.md": content})
                errors = cwp.check_repository(root)
                budget_dec = Decimal(budget_str)
                expected_ok = (
                    budget_dec.is_finite()
                    and Decimal("0") < budget_dec <= Decimal("2.00")
                    and 1 <= turns <= 50
                    and 1 <= credits <= 100
                )
                self.assertEqual(
                    len(errors) == 0,
                    expected_ok,
                    f"budget={budget_str}, turns={turns}, credits={credits}, errors={errors}",
                )

        # Deterministic critical boundary grid (always runs without optional deps)
        for budget_str in ("-1.00", "0", "0.00", "0.01", "1.99", "2.00", "2.01", "5.00"):
            check_combo(budget_str, 16, 25)
        for turns in (0, 1, 50, 51):
            check_combo("0.50", turns, 25)
        for credits in (0, 1, 100, 101):
            check_combo("0.50", 16, credits)

        # Seeded pseudo-random property sweep (seed=20261211)
        rng = random.Random(20261211)
        for _ in range(50):
            cents = rng.randint(0, 500)
            budget_str = f"{cents // 100}.{cents % 100:02d}"
            turns = rng.randint(0, 80)
            credits = rng.randint(0, 150)
            check_combo(budget_str, turns, credits)

        if HAS_HYPOTHESIS:
            @settings(max_examples=50, derandomize=True, deadline=None)
            @given(
                budget=st.decimals(min_value="0.01", max_value="5.00", places=2),
                turns=st.integers(min_value=1, max_value=80),
                credits=st.integers(min_value=1, max_value=150),
            )
            def prop(budget, turns, credits):
                check_combo(str(budget), turns, credits)

            prop()

    def test_upstream_drift_workflow_applies_issues_on_schedule(self):
        wf_text = (ROOT / ".github" / "workflows" / "upstream-drift.yml").read_text(encoding="utf-8")
        self.assertIn('"$GITHUB_EVENT_NAME" = "schedule"', wf_text)

    def test_rejects_unsafe_create_pull_request_allowed_files(self):
        import check_workflow_policy as cwp

        unsafe_cases = [
            ("dot-github prefix", [".github/workflows/checks.yml"]),
            ("dot-github arbitrary file", [".github/CODEOWNERS"]),
            ("dot-github relative prefix", ["./.github/workflows/checks.yml"]),
            ("dot-github glob", [".github/**"]),
            ("dot-git prefix glob", [".git*"]),
            ("recursive check glob", ["**/check_*.py"]),
            ("root wildcard", ["**"]),
            ("root star", ["*"]),
            ("hidden dot wildcard", [".*"]),
            ("tools policy wildcard", ["tools/**"]),
            ("tools check script", ["tools/check_workflow_policy.py"]),
            ("blank string entry", ["   "]),
            ("empty allowed-files", []),
        ]
        for label, allowed_files in unsafe_cases:
            with self.subTest(case=label):
                files_yaml = "\n".join(f"      - '{item}'" for item in allowed_files)
                safe_out = (
                    "safe-outputs:\n"
                    "  staged: true\n"
                    "  create-pull-request:\n"
                    "    draft: true\n"
                    "    max: 1\n"
                    + (f"    allowed-files:\n{files_yaml}\n" if allowed_files else "    allowed-files: []\n")
                )
                content = _valid_agentic_md().replace(
                    "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
                    safe_out,
                )
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-sync.md": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy error for {label}")

    def test_allows_safe_lab_sync_allowed_files_and_rejects_pr_activity_permissions(self):
        import check_workflow_policy as cwp

        safe_out = (
            "safe-outputs:\n"
            "  staged: true\n"
            "  create-pull-request:\n"
            "    draft: true\n"
            "    max: 1\n"
            "    allowed-files:\n"
            "      - README.md\n"
            "      - UPSTREAM.md\n"
            "      - tools/readings.py\n"
            "      - tools/upstream.sha256\n"
            "      - PLBook/**\n"
            "      - Labs/Evaluation.lean\n"
            "      - Solutions/**\n"
            "      - Exercises/**\n"
        )
        content = _valid_agentic_md().replace(
            "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
            safe_out,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_workflows(
                root,
                {
                    "lab-sync.md": content,
                    "pr-activity.yml": "name: PR activity\non:\n  pull_request:\n    branches: [main]\npermissions: {}\njobs: {}\n",
                },
            )
            self.assertEqual(cwp.check_repository(root), [])

        # Non-empty permissions on pr-activity.yml must fail policy
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_workflows(
                root,
                {
                    "pr-activity.yml": "name: PR activity\non:\n  pull_request:\n    branches: [main]\npermissions:\n  contents: read\njobs: {}\n",
                },
            )
            errors = cwp.check_repository(root)
            self.assertTrue(any("pr-activity.yml" in e and "permissions" in e for e in errors), errors)

    def test_phase1b_repository_workflows_present_and_compliant(self):
        wf_dir = ROOT / ".github" / "workflows"
        expected_files = (
            "checks.yml",
            "upstream-drift.yml",
            "pr-activity.yml",
            "maintenance-status.yml",
            "maintenance-dispatch.yml",
            "lab-audit.md",
            "lab-audit.lock.yml",
            "maintenance-triage.md",
            "maintenance-triage.lock.yml",
            "lab-sync.md",
            "lab-sync.lock.yml",
        )
        for name in expected_files:
            with self.subTest(workflow=name):
                self.assertTrue((wf_dir / name).is_file(), f"Missing workflow file: {name}")

        # Verify maintenance-dispatch enforces maokami-pl-textbook slug and LABS_AI_MODE=manual skip
        dispatch_text = (wf_dir / "maintenance-dispatch.yml").read_text(encoding="utf-8")
        self.assertIn("maokami-pl-textbook", dispatch_text)
        self.assertIn('"$ai_mode" = "manual"', dispatch_text)
        self.assertIn("needs.pr_event.outputs.state_change == 'true'", dispatch_text)
        self.assertIn("-f inputs[dry_run]=false", dispatch_text)

        # Must 1: maintenance-dispatch workflow_run must not filter on branches (head_branch != base)
        import yaml

        dispatch_doc = yaml.safe_load(dispatch_text)
        dispatch_on = dispatch_doc["on"] if "on" in dispatch_doc else dispatch_doc[True]
        self.assertNotIn("branches", dispatch_on["workflow_run"])

        # Must 2 & Should 8: maintenance-triage declares on.roles: all, no GH_AW_REQUIRED_ROLES gate,
        # title-prefix "[maintenance] ", and operation: "replace"
        import json

        triage_md_text = (wf_dir / "maintenance-triage.md").read_text(encoding="utf-8")
        triage_lock_text = (wf_dir / "maintenance-triage.lock.yml").read_text(encoding="utf-8")
        self.assertNotIn("GH_AW_REQUIRED_ROLES", triage_lock_text)
        self.assertIn('title-prefix: "[maintenance] "', triage_md_text)
        self.assertIn('operation: "replace"', triage_md_text)
        triage_lock_doc = yaml.safe_load(triage_lock_text)
        safe_steps = triage_lock_doc["jobs"]["safe_outputs"]["steps"]
        process_step = next(s for s in safe_steps if s.get("id") == "process_safe_outputs")
        handler_cfg = json.loads(process_step["env"]["GH_AW_SAFE_OUTPUTS_HANDLER_CONFIG"])
        self.assertEqual(handler_cfg["update_issue"]["title_prefix"], "[maintenance] ")

        # Must 3a & Should 10: maintenance-status top-level permissions: {} and reconcile blocks [bot]
        status_text = (wf_dir / "maintenance-status.yml").read_text(encoding="utf-8")
        status_doc = yaml.safe_load(status_text)
        self.assertEqual(status_doc.get("permissions"), {})
        reconcile_if = str(status_doc["jobs"]["reconcile"].get("if") or "")
        self.assertIn("!endsWith(github.actor, '[bot]')", reconcile_if)
        self.assertIn("reconcile_dry_run:", status_text)
        self.assertIn("cancel-in-progress: false", status_text)

    def test_rejects_null_bool_pr_safe_outputs_and_glob_bypass_probes(self):
        import check_workflow_policy as cwp

        # Must 4 (a): null, true, or non-dict create-pull-request / push-to-pull-request-branch
        non_dict_cases = [
            ("create-pull-request null", "safe-outputs:\n  staged: true\n  create-pull-request:\n"),
            ("create-pull-request true", "safe-outputs:\n  staged: true\n  create-pull-request: true\n"),
            ("push-to-pull-request-branch null", "safe-outputs:\n  staged: true\n  push-to-pull-request-branch:\n"),
            ("push-to-pull-request-branch true", "safe-outputs:\n  staged: true\n  push-to-pull-request-branch: true\n"),
        ]
        for label, safe_out in non_dict_cases:
            with self.subTest(case=label):
                content = _valid_agentic_md().replace(
                    "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
                    safe_out,
                )
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-sync.md": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy error for {label}")

        # Explicitly false create-pull-request / push-to-pull-request-branch remains allowed
        disabled_out = (
            "safe-outputs:\n"
            "  staged: true\n"
            "  create-pull-request: false\n"
            "  push-to-pull-request-branch: false\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_workflows(
                root,
                {
                    "disabled.md": _valid_agentic_md().replace(
                        "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
                        disabled_out,
                    )
                },
            )
            self.assertEqual(cwp.check_repository(root), [])

        # Must 4 (b): glob, traversal, brace, backslash, and arbitrary tools/** bypass probes
        bypass_probes = [
            ("double-star dot-github dir", "**/.github/**"),
            ("double-star dot-github workflows star", "**/.github/workflows/*"),
            ("double-star tools policy", "**/tools/check_workflow_policy.py"),
            ("double-star tools dir", "**/tools/**"),
            ("parent traversal to github", "a/../.github/workflows/checks.yml"),
            ("parent traversal to tools", "Solutions/../tools/starters.py"),
            ("parent traversal to readme", "Solutions/../README.md"),
            ("leading parent traversal", "../README.md"),
            ("tools starters", "tools/starters.py"),
            ("tools prepare_audit_context", "tools/prepare_audit_context.py"),
            ("tools audit_intake", "tools/audit_intake.py"),
            ("tools arbitrary new script", "tools/unlisted_helper.py"),
            ("brace expansion", "{README.md,.github/workflows/checks.yml}"),
            ("backslash separator", r".github\workflows\checks.yml"),
            ("backslash tools", r"tools\starters.py"),
            ("question-mark glob on github", ".git?ub/workflows/checks.yml"),
            ("bracket char-class on tools", "[t]ools/starters.py"),
            ("negated bracket char-class on tools", "[!x]ools/starters.py"),
            ("dot directory", "."),
            ("unclosed bracket on dot-github", ".github/workflows/[checks.yml"),
        ]
        for label, entry in bypass_probes:
            with self.subTest(probe=label, entry=entry):
                safe_out = (
                    "safe-outputs:\n"
                    "  staged: true\n"
                    "  create-pull-request:\n"
                    "    draft: true\n"
                    "    max: 1\n"
                    f"    allowed-files:\n      - '{entry}'\n"
                )
                content = _valid_agentic_md().replace(
                    "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
                    safe_out,
                )
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-sync.md": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy error for probe {label}: {entry!r}")

    def test_rejects_first_segment_wildcard_unlisted_filenames_and_backslash_paths(self):
        import check_workflow_policy as cwp

        cases = [
            ("dot-git wildcard unlisted workflow", ".git*/workflows/backdoor.yml"),
            ("tools wildcard unlisted script", "t*s/backdoor.py"),
            ("bracket tools unlisted script", "[t]ools/backdoor.py"),
            ("backslash allowlisted filename", r"tools\readings.py"),
            ("double-star bracket tools unlisted", "**/[t]ools/backdoor.py"),
            ("double-star dot-git wildcard unlisted", "**/.git*/workflows/backdoor.yml"),
        ]
        for label, entry in cases:
            with self.subTest(case=label, entry=entry):
                safe_out = (
                    "safe-outputs:\n"
                    "  staged: true\n"
                    "  create-pull-request:\n"
                    "    draft: true\n"
                    "    max: 1\n"
                    f"    allowed-files:\n      - '{entry}'\n"
                )
                content = _valid_agentic_md().replace(
                    "safe-outputs:\n  staged: true\n  noop:\n    report-as-issue: false\n",
                    safe_out,
                )
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    self._write_workflows(root, {"lab-sync.md": content})
                    errors = cwp.check_repository(root)
                    self.assertTrue(errors, f"Expected policy error for {label}: {entry!r}")

    def test_phase3_scheduled_triggers_and_lab_sync_manual_only(self):
        import check_workflow_policy as cwp
        import yaml

        wf_dir = ROOT / ".github" / "workflows"

        def load_on(filename: str) -> dict:
            path = wf_dir / filename
            doc = cwp._parse_frontmatter(path) if path.suffix == ".md" else yaml.safe_load(path.read_text(encoding="utf-8"))
            raw_on = doc["on"] if "on" in doc else doc[True]
            self.assertIsInstance(raw_on, dict, f"{filename}: expected mapping under 'on'")
            return raw_on

        expected_crons = {
            "upstream-drift.yml": "23 1 * * 1",
            "maintenance-status.yml": "43 * * * *",
            "lab-audit.md": "17 2 1,16 * *",
            "lab-audit.lock.yml": "17 2 1,16 * *",
            "maintenance-triage.md": "17 1 * * *",
            "maintenance-triage.lock.yml": "17 1 * * *",
        }
        for filename, cron in expected_crons.items():
            with self.subTest(workflow=filename):
                on_cfg = load_on(filename)
                self.assertIn("workflow_dispatch", on_cfg)
                self.assertIn("schedule", on_cfg)
                crons = [entry["cron"] for entry in on_cfg["schedule"]]
                self.assertEqual(crons, [cron])

        for filename in ("maintenance-status.yml", "maintenance-triage.md", "maintenance-triage.lock.yml"):
            with self.subTest(event_triggers=filename):
                on_cfg = load_on(filename)
                self.assertIn("issues", on_cfg)
                self.assertIn("issue_comment", on_cfg)

        for filename in ("lab-sync.md", "lab-sync.lock.yml"):
            with self.subTest(manual_only=filename):
                on_cfg = load_on(filename)
                self.assertIn("workflow_dispatch", on_cfg)
                self.assertNotIn("schedule", on_cfg)
                self.assertNotIn("issues", on_cfg)
                self.assertNotIn("issue_comment", on_cfg)

    def test_phase3_agentic_workflows_live_and_lab_sync_github_app(self):
        import check_workflow_policy as cwp
        import yaml

        wf_dir = ROOT / ".github" / "workflows"
        for stem in ("lab-audit", "maintenance-triage", "lab-sync"):
            with self.subTest(workflow=stem):
                fm = cwp._parse_frontmatter(wf_dir / f"{stem}.md")
                safe_outputs = fm.get("safe-outputs") or {}
                self.assertIs(safe_outputs.get("staged"), False)

                lock_doc = yaml.safe_load((wf_dir / f"{stem}.lock.yml").read_text(encoding="utf-8"))
                safe_job = lock_doc["jobs"]["safe_outputs"]
                for step in safe_job.get("steps", []):
                    env = step.get("env") or {}
                    self.assertNotEqual(str(env.get("GH_AW_SAFE_OUTPUTS_STAGED", "")).lower(), "true")

        sync_fm = cwp._parse_frontmatter(wf_dir / "lab-sync.md")
        app_cfg = sync_fm["safe-outputs"]["create-pull-request"].get("github-app")
        self.assertIsInstance(app_cfg, dict)
        self.assertEqual(app_cfg.get("client-id"), "${{ vars.TEXTBOOK_APP_CLIENT_ID }}")
        self.assertEqual(app_cfg.get("private-key"), "${{ secrets.TEXTBOOK_APP_PRIVATE_KEY }}")
        self.assertIs(app_cfg.get("ignore-if-missing"), True)

        sync_lock_doc = yaml.safe_load((wf_dir / "lab-sync.lock.yml").read_text(encoding="utf-8"))
        safe_job_yaml = yaml.safe_dump(sync_lock_doc["jobs"]["safe_outputs"])
        agent_job_yaml = yaml.safe_dump(sync_lock_doc["jobs"]["agent"])
        self.assertIn("TEXTBOOK_APP_CLIENT_ID", safe_job_yaml)
        self.assertIn("TEXTBOOK_APP_PRIVATE_KEY", safe_job_yaml)
        self.assertIn("create-github-app-token", safe_job_yaml)
        self.assertNotIn("TEXTBOOK_APP_PRIVATE_KEY", agent_job_yaml)

    def test_phase3_prompt_markers_have_no_html_comments_or_empty_backticks(self):
        import re

        wf_dir = ROOT / ".github" / "workflows"
        empty_backticks_re = re.compile(r"(?m)(?:^|[ \t])``(?:[ \t]|$)")

        def prompt_body(path: Path) -> str:
            text = path.read_text(encoding="utf-8")
            parts = text.split("---\n", 2)
            self.assertEqual(len(parts), 3, f"{path.name}: expected YAML frontmatter + body")
            return parts[2]

        audit_body = prompt_body(wf_dir / "lab-audit.md")
        self.assertNotIn("<!--", audit_body)
        self.assertNotIn("-->", audit_body)
        self.assertNotIn("``", audit_body)
        self.assertIsNone(empty_backticks_re.search(audit_body))
        self.assertIn("Audit key: `${{ needs.pre_activation.outputs.audit_key }}`", audit_body)

        triage_body = prompt_body(wf_dir / "maintenance-triage.md")
        self.assertNotIn("<!--", triage_body)
        self.assertNotIn("-->", triage_body)
        self.assertNotIn("``", triage_body)
        self.assertIsNone(empty_backticks_re.search(triage_body))
        self.assertIn("#maintenance-snapshot-${{ needs.pre_activation.outputs.key }}", triage_body)

        for lock_name in ("lab-audit.lock.yml", "maintenance-triage.lock.yml", "lab-sync.lock.yml"):
            with self.subTest(lock=lock_name):
                lock_text = (wf_dir / lock_name).read_text(encoding="utf-8")
                self.assertIsNone(
                    empty_backticks_re.search(lock_text),
                    f"{lock_name}: found empty backtick remnant",
                )
                self.assertNotIn("<!-- lab-audit-key:", lock_text)
                self.assertNotIn("<!-- maintenance-snapshot:", lock_text)


if __name__ == "__main__":
    unittest.main()
