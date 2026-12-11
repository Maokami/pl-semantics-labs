"""Validate deterministic security and budget policies across GitHub workflows."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import posixpath
import re
import sys
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_TRIGGERS = frozenset({"pull_request_target"})
MAX_BUDGET_USD = Decimal("2.00")
MAX_TURNS_LIMIT = 50
MAX_AI_CREDITS_LIMIT = 100
ALLOWED_READ_ONLY_PERMISSIONS = frozenset({"read", "none"})
ALLOWED_TOOLS_PR_PATHS = frozenset(
    {
        "tools/readings.py",
        "tools/upstream.sha256",
    }
)
PROTECTED_PR_PROBE_PATHS = (
    ".github/workflows/checks.yml",
    ".github/workflows/lab-sync.md",
    ".github/aw/actions-lock.json",
    ".github/CODEOWNERS",
    "tools/check_workflow_policy.py",
    "tools/check_workflow_locks.py",
    "tools/check_labs.py",
    "tools/check_upstream_drift.py",
    "tools/audit_capacity.py",
    "tools/audit_intake.py",
    "tools/prepare_audit_context.py",
    "tools/starters.py",
    "tools/pr_event.py",
    "tools/maintenance_status.py",
    "tools/maintenance_intake.py",
    "tools/automation_reconcile.py",
    "tools/__protected_probe__.py",
    "tools/sub/__protected_probe__.py",
)


def _extract_triggers(doc: dict[Any, Any]) -> set[str]:
    """Extract workflow trigger event names from a parsed GitHub Actions YAML mapping."""
    # PyYAML 1.1 parses unquoted `on:` as boolean True.
    raw_on = doc["on"] if "on" in doc else doc.get(True)
    if isinstance(raw_on, str):
        return {raw_on}
    if isinstance(raw_on, list):
        return {str(item) for item in raw_on}
    if isinstance(raw_on, dict):
        return {str(key) for key in raw_on}
    return set()


def _parse_frontmatter(path: Path) -> dict[Any, Any]:
    """Parse leading YAML frontmatter from an agentic workflow Markdown file."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("Missing leading YAML frontmatter delimiter '---'")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError("Unterminated YAML frontmatter")
    data = yaml.safe_load("\n".join(lines[1:end_idx]))
    if not isinstance(data, dict):
        raise ValueError("Frontmatter must be a YAML mapping")
    return data


def _extract_budget_values(args: Any) -> list[str]:
    """Collect all --max-budget-usd CLI argument values in order of appearance."""
    if not isinstance(args, list):
        return []
    values: list[str] = []
    idx = 0
    while idx < len(args):
        token = str(args[idx])
        if token == "--max-budget-usd":
            if idx + 1 < len(args):
                values.append(str(args[idx + 1]))
                idx += 2
            else:
                values.append("")
                idx += 1
        elif token.startswith("--max-budget-usd="):
            values.append(token.split("=", 1)[1])
            idx += 1
        else:
            idx += 1
    return values


def _check_permissions_no_write(perms: Any, label: str, prefix: str, errors: list[str]) -> None:
    if perms is None:
        return
    if isinstance(perms, str):
        if perms not in ALLOWED_READ_ONLY_PERMISSIONS and perms != "read-all":
            errors.append(f"{prefix}: {label} must not grant write permissions (found {perms!r})")
        return
    if not isinstance(perms, dict):
        errors.append(f"{prefix}: {label} must be a mapping")
        return
    for scope, level in perms.items():
        if str(level) not in ALLOWED_READ_ONLY_PERMISSIONS:
            errors.append(
                f"{prefix}: {label}.{scope} must be read/none (found {level!r}); "
                "isolate writes via safe-outputs"
            )


def _check_positive_int_limit(
    data: dict[Any, Any],
    field: str,
    maximum: int | None,
    prefix: str,
    errors: list[str],
) -> None:
    value = data.get(field)
    if type(value) is not int or value < 1:
        errors.append(f"{prefix}: {field} must be a positive integer")
        return
    if maximum is not None and value > maximum:
        errors.append(f"{prefix}: {field}={value} exceeds policy maximum {maximum}")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob pattern into a regex matching gh-aw glob semantics (** vs *)."""
    parts: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        ch = pattern[idx]
        if ch == "*":
            if idx + 1 < length and pattern[idx + 1] == "*":
                if idx + 2 < length and pattern[idx + 2] == "/":
                    parts.append("(?:.*/)?")
                    idx += 3
                else:
                    parts.append(".*")
                    idx += 2
            else:
                parts.append("[^/]*")
                idx += 1
        elif ch == "?":
            parts.append("[^/]")
            idx += 1
        elif ch == "[":
            end = idx + 1
            if end < length and pattern[end] in {"!", "^"}:
                end += 1
            if end < length and pattern[end] == "]":
                end += 1
            while end < length and pattern[end] != "]":
                end += 1
            if end >= length:
                parts.append(r"\[")
                idx += 1
            else:
                body = pattern[idx + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                idx = end + 1
        else:
            parts.append(re.escape(ch))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def _normalize_allowed_pattern(pattern: str) -> str | None:
    """Normalize an allowed-files pattern or return None if syntactically unsafe."""
    raw = pattern.strip().replace("\\", "/")
    if not raw or "{" in raw or "}" in raw:
        return None
    if any(seg == ".." for seg in raw.split("/")):
        return None
    norm = posixpath.normpath(raw).lstrip("/")
    if not norm or norm == ".":
        return None
    return norm


def _pattern_matches_protected_path(pattern: str, probe: str) -> bool:
    """Return True if a glob/path pattern is unsafe or could match a protected file."""
    norm = _normalize_allowed_pattern(pattern)
    if norm is None:
        return True
    if norm in ALLOWED_TOOLS_PR_PATHS:
        return False

    stripped = norm
    while stripped.startswith("**/"):
        stripped = stripped[3:]
    if stripped in {"", "*", "**", ".*", ".**"}:
        return True
    if stripped == ".github" or stripped.startswith(".github/"):
        return True
    if stripped == "tools" or stripped.startswith("tools/"):
        return True

    regex = _glob_to_regex(norm)
    if regex.match(probe):
        return True
    if "/" not in norm and (regex.match(".github") or regex.match("tools")):
        return True
    return False


def _check_safe_outputs_pr_files(fm: dict[Any, Any], prefix: str, errors: list[str]) -> None:
    """Ensure PR-creating safe-outputs restrict allowed-files away from .github/ and tools/."""
    safe_outputs = fm.get("safe-outputs")
    if not isinstance(safe_outputs, dict):
        return
    for key in ("create-pull-request", "push-to-pull-request-branch"):
        if key not in safe_outputs:
            continue
        cfg = safe_outputs[key]
        if cfg is False:
            continue
        if not isinstance(cfg, dict):
            errors.append(
                f"{prefix}: safe-outputs.{key} must be a mapping with non-empty allowed-files "
                f"(found {cfg!r})"
            )
            continue
        allowed = cfg.get("allowed-files")
        if not isinstance(allowed, list) or not allowed:
            errors.append(f"{prefix}: safe-outputs.{key}.allowed-files must be a non-empty list")
            continue
        for entry in allowed:
            if not isinstance(entry, str) or not entry.strip():
                errors.append(
                    f"{prefix}: safe-outputs.{key}.allowed-files entries must be non-empty strings"
                )
                continue
            for probe in PROTECTED_PR_PROBE_PATHS:
                if _pattern_matches_protected_path(entry, probe):
                    errors.append(
                        f"{prefix}: safe-outputs.{key}.allowed-files entry {entry!r} "
                        f"must not match protected path {probe!r}"
                    )
                    break


def check_yaml_workflow(path: Path) -> list[str]:
    """Validate a compiled or deterministic GitHub Actions YAML workflow."""
    errors: list[str] = []
    prefix = path.name
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"{prefix}: invalid YAML ({exc})"]
    if not isinstance(doc, dict):
        return [f"{prefix}: workflow root must be a YAML mapping"]

    triggers = _extract_triggers(doc)
    forbidden = sorted(triggers & FORBIDDEN_TRIGGERS)
    for trigger in forbidden:
        errors.append(f"{prefix}: forbidden trigger '{trigger}' is not allowed")

    if path.name == "pr-activity.yml":
        perms = doc.get("permissions")
        if perms != {}:
            errors.append(
                f"{prefix}: pr-activity.yml must declare empty permissions ({{}}) "
                f"(found {perms!r})"
            )
    return errors


def check_agentic_workflow(path: Path) -> list[str]:
    """Validate an agentic gh-aw Markdown workflow's security and cost invariants."""
    errors: list[str] = []
    prefix = path.name
    try:
        fm = _parse_frontmatter(path)
    except (ValueError, yaml.YAMLError) as exc:
        return [f"{prefix}: {exc}"]

    triggers = _extract_triggers(fm)
    for trigger in sorted(triggers & FORBIDDEN_TRIGGERS):
        errors.append(f"{prefix}: forbidden trigger '{trigger}' is not allowed")

    engine = fm.get("engine")
    if not isinstance(engine, dict):
        errors.append(f"{prefix}: engine mapping is required")
    else:
        if engine.get("id") != "claude":
            errors.append(f"{prefix}: engine.id must be 'claude' (found {engine.get('id')!r})")
        model = engine.get("model")
        if not isinstance(model, str) or not model.strip():
            errors.append(f"{prefix}: engine.model must be explicitly set")
        raw_budgets = _extract_budget_values(engine.get("args"))
        if not raw_budgets:
            errors.append(f"{prefix}: engine.args must specify --max-budget-usd")
        elif len(raw_budgets) > 1:
            errors.append(
                f"{prefix}: engine.args must specify --max-budget-usd only once "
                f"(found {len(raw_budgets)})"
            )
        else:
            raw_value = raw_budgets[0]
            try:
                budget = Decimal(raw_value)
            except InvalidOperation:
                budget = None
            if budget is None or not budget.is_finite():
                errors.append(
                    f"{prefix}: --max-budget-usd={raw_value!r} must be a finite decimal "
                    f"within (0, {MAX_BUDGET_USD}]"
                )
            elif budget <= Decimal("0") or budget > MAX_BUDGET_USD:
                errors.append(
                    f"{prefix}: --max-budget-usd={budget} must be within (0, {MAX_BUDGET_USD}]"
                )

    _check_positive_int_limit(fm, "max-turns", MAX_TURNS_LIMIT, prefix, errors)
    _check_positive_int_limit(fm, "max-ai-credits", MAX_AI_CREDITS_LIMIT, prefix, errors)
    _check_positive_int_limit(fm, "timeout-minutes", None, prefix, errors)

    concurrency = fm.get("concurrency")
    if not isinstance(concurrency, dict):
        errors.append(f"{prefix}: concurrency mapping is required")
    else:
        group = concurrency.get("group")
        if not isinstance(group, str) or not group.strip():
            errors.append(f"{prefix}: concurrency.group must be a non-empty string")
        if concurrency.get("cancel-in-progress") is not False:
            errors.append(f"{prefix}: concurrency.cancel-in-progress must be false")

    tools = fm.get("tools")
    if isinstance(tools, dict) and "web-fetch" in tools and tools["web-fetch"] is not False:
        errors.append(f"{prefix}: tools.web-fetch is disallowed; fetch external content in a pre-step")

    _check_permissions_no_write(fm.get("permissions"), "permissions", prefix, errors)
    raw_on = fm["on"] if "on" in fm else fm.get(True)
    if isinstance(raw_on, dict):
        _check_permissions_no_write(raw_on.get("permissions"), "on.permissions", prefix, errors)
    _check_safe_outputs_pr_files(fm, prefix, errors)

    return errors


def check_repository(root: Path = ROOT) -> list[str]:
    """Check all YAML and Markdown workflows under .github/workflows."""
    workflows_dir = root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return ["Missing .github/workflows directory"]

    errors: list[str] = []
    for path in sorted(workflows_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix in {".yml", ".yaml"}:
            errors.extend(check_yaml_workflow(path))
        elif path.suffix == ".md":
            errors.extend(check_agentic_workflow(path))
    return errors


def main() -> None:
    errors = check_repository()
    if errors:
        for err in errors:
            print(f"POLICY ERROR: {err}", file=sys.stderr)
        raise SystemExit(1)
    print("Workflow policy checks passed.")


if __name__ == "__main__":
    main()
