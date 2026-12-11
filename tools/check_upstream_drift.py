"""Detect deterministic drift against Maokami/programming-languages ($0 AI cost)."""

from __future__ import annotations

import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPO = "Maokami/pl-semantics-labs"
UPSTREAM_REPO = "Maokami/programming-languages"
TEXTBOOK_BASE_URL = "https://maokami.github.io/programming-languages"
LEGACY_TEXTBOOK_BASE_URL = "https://pl-semantics-textbook.moonlitwhale2.chatgpt.site"
RELEASE_JSON_URL = f"{TEXTBOOK_BASE_URL}/release.json"
RAW_UPSTREAM_BASE = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}"
ISSUE_TITLE_PREFIX = "[upstream drift]"
HTTP_TIMEOUT_SECONDS = 20
HTTP_RETRIES = 2

PINNED_UPSTREAM_MAP: dict[str, tuple[str, str]] = {
    "PLBook/IMP/Language.lean": ("verso/PLBook/IMP/Language.lean", "verbatim"),
    "PLBook/IMP/LICENSE.md": ("verso/PLBook/IMP/LICENSE.md", "verbatim"),
    "Labs/Evaluation.lean": ("verso/PLBook/IMP/Arithmetic.lean", "evaluation_excerpt"),
    "lean-toolchain": ("verso/lean-toolchain", "verbatim"),
}

COMMIT_RE = re.compile(r"\b[0-9a-f]{40}\b")
URL_RE = re.compile(r"https?://[^\s)\]>]+")
THEOREM_REF_RE = re.compile(r"\b(Theorem|Lemma|Proposition|Corollary|Definition)\s+(\d+\.\d+)\b")
TRUSTED_ISSUE_BOTS = frozenset({"github-actions[bot]", "maokami-pl-textbook[bot]"})
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def is_trusted_author(item: dict[str, Any]) -> bool:
    """Return True if a GitHub issue or comment was authored by a trusted bot or maintainer."""
    login = str((item.get("user") or {}).get("login") or "")
    if login in TRUSTED_ISSUE_BOTS:
        return True
    association = str(item.get("author_association") or "").upper()
    return association in TRUSTED_AUTHOR_ASSOCIATIONS


def is_trusted_issue(issue: dict[str, Any]) -> bool:
    """Return True if an issue (excluding pull requests) is from a trusted bot or maintainer."""
    return "pull_request" not in issue and is_trusted_author(issue)


def extract_recorded_textbook_commits(upstream_md: str) -> list[str]:
    """Extract textbook commit SHAs from UPSTREAM.md while ignoring external reference repo URLs."""
    sanitized = URL_RE.sub(
        lambda m: m.group(0) if UPSTREAM_REPO.lower() in m.group(0).lower() else "",
        upstream_md,
    )
    return sorted(set(COMMIT_RE.findall(sanitized)))


def fetch_url_bytes(url: str, *, retries: int = HTTP_RETRIES, timeout: int = HTTP_TIMEOUT_SECONDS) -> bytes:
    """Fetch a URL with bounded retries and timeout."""
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pl-semantics-labs-drift-check/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def fetch_release_commit(fetch: Callable[[str], bytes] = fetch_url_bytes) -> str:
    """Fetch published textbook release.json and return validated 40-char source_commit."""
    payload = json.loads(fetch(RELEASE_JSON_URL).decode("utf-8"))
    commit = payload.get("source_commit", "")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"Invalid source_commit in release.json: {commit!r}")
    return commit


def extract_evaluation_excerpt(arithmetic_text: str) -> str:
    """Extract Labs/Evaluation.lean from verso/PLBook/IMP/Arithmetic.lean (ending before occurs)."""
    lines = arithmetic_text.splitlines(keepends=True)
    cut: int | None = None
    for idx, line in enumerate(lines):
        if re.match(r"^def\s+occurs\b", line):
            cut = idx
            while cut > 0 and (
                lines[cut - 1].strip() == ""
                or lines[cut - 1].lstrip().startswith("/--")
                or lines[cut - 1].lstrip().startswith("--")
            ):
                cut -= 1
            break
    if cut is None:
        raise ValueError("Could not find 'def occurs' boundary in Arithmetic.lean")
    return "".join(lines[:cut]).rstrip() + "\n\nend PLBook.IMP\n"


def parse_upstream_sha256(path: Path) -> list[tuple[str, str]]:
    """Parse tools/upstream.sha256 into [(relative_path, expected_sha256), ...]."""
    entries: list[tuple[str, str]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise ValueError(f"Malformed sha256 line: {raw_line!r}")
        entries.append((parts[1].strip(), parts[0]))
    return entries


def parse_readme_reading_link(readme_text: str, session: str) -> dict[str, Any] | None:
    """Find the assigned textbook chapter URL and anchor for a two-digit session."""
    canonical_pattern = re.compile(
        rf"({re.escape(TEXTBOOK_BASE_URL)}/chapter-{session}/)#(ch{session}-[a-z0-9-]+)"
    )
    match = canonical_pattern.search(readme_text)
    if match:
        return {
            "url": match.group(1),
            "canonical_url": match.group(1),
            "anchor": match.group(2),
            "is_legacy": False,
        }
    legacy_pattern = re.compile(
        rf"({re.escape(LEGACY_TEXTBOOK_BASE_URL)}/chapter-{session}/)#(ch{session}-[a-z0-9-]+)"
    )
    match = legacy_pattern.search(readme_text)
    if match:
        return {
            "url": match.group(1),
            "canonical_url": f"{TEXTBOOK_BASE_URL}/chapter-{session}/",
            "anchor": match.group(2),
            "is_legacy": True,
        }
    return None


class _ChapterParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.headings: dict[str, str] = {}
        self._active_heading_id: str | None = None
        self._active_heading_tag: str | None = None
        self._heading_chunks: list[str] = []
        self._ignore_stack: list[str] = []
        self._text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if self._ignore_stack:
            if tag == self._ignore_stack[-1]:
                self._ignore_stack.append(tag)
            return
        if tag in {"script", "style"}:
            self._ignore_stack.append(tag)
            return
        elem_id = attr_map.get("id")
        if elem_id:
            self.ids.add(elem_id)
            if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                self._active_heading_id = elem_id
                self._active_heading_tag = tag
                self._heading_chunks = []
        if tag == "span" and "permalink-widget" in (attr_map.get("class") or ""):
            self._ignore_stack.append("span")

    def handle_endtag(self, tag: str) -> None:
        if self._ignore_stack:
            if tag == self._ignore_stack[-1]:
                self._ignore_stack.pop()
            return
        if self._active_heading_tag == tag and self._active_heading_id is not None:
            self.headings[self._active_heading_id] = " ".join("".join(self._heading_chunks).split())
            self._active_heading_id = None
            self._active_heading_tag = None
            self._heading_chunks = []

    def handle_data(self, data: str) -> None:
        if self._ignore_stack:
            return
        self._text_chunks.append(data)
        if self._active_heading_id is not None:
            self._heading_chunks.append(data)

    @property
    def plain_text(self) -> str:
        return " ".join("".join(self._text_chunks).split())


def compare_pinned_files(
    root: Path,
    release_commit: str,
    *,
    fetch: Callable[[str], bytes] = fetch_url_bytes,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare tools/upstream.sha256 entries against local files and upstream release_commit."""
    entries = parse_upstream_sha256(root / "tools" / "upstream.sha256")
    pinned_results: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    for local_rel, pinned_sha in entries:
        local_path = root / local_rel
        local_sha = (
            hashlib.sha256(local_path.read_bytes()).hexdigest()
            if local_path.is_file()
            else None
        )
        mapping = PINNED_UPSTREAM_MAP.get(local_rel)
        if mapping is None:
            pinned_results.append(
                {
                    "local_path": local_rel,
                    "pinned_sha256": pinned_sha,
                    "local_sha256": local_sha,
                    "upstream_path": None,
                    "upstream_sha256": None,
                    "status": "unmapped",
                }
            )
            findings.append(
                {
                    "kind": "unmapped_pinned_file",
                    "target": local_rel,
                    "detail": "File in tools/upstream.sha256 has no upstream path mapping.",
                }
            )
            continue

        upstream_rel, mode = mapping
        raw_url = f"{RAW_UPSTREAM_BASE}/{release_commit}/{upstream_rel}"
        raw_bytes = fetch(raw_url)
        if mode == "evaluation_excerpt":
            excerpt = extract_evaluation_excerpt(raw_bytes.decode("utf-8"))
            upstream_sha = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        else:
            upstream_sha = hashlib.sha256(raw_bytes).hexdigest()

        matches_upstream = upstream_sha == pinned_sha and local_sha == pinned_sha
        status = "clean" if matches_upstream else "drift"
        pinned_results.append(
            {
                "local_path": local_rel,
                "pinned_sha256": pinned_sha,
                "local_sha256": local_sha,
                "upstream_path": upstream_rel,
                "upstream_sha256": upstream_sha,
                "mode": mode,
                "status": status,
            }
        )
        if local_sha != pinned_sha:
            findings.append(
                {
                    "kind": "local_pinned_mismatch",
                    "target": local_rel,
                    "detail": f"Local SHA {local_sha} differs from tools/upstream.sha256 ({pinned_sha}).",
                }
            )
        if upstream_sha != pinned_sha:
            findings.append(
                {
                    "kind": "pinned_file_sha",
                    "target": local_rel,
                    "detail": (
                        f"Upstream {upstream_rel}@{release_commit[:12]} SHA {upstream_sha[:12]} "
                        f"differs from pinned {pinned_sha[:12]}."
                    ),
                }
            )
    return pinned_results, findings


def collect_drift_report(
    root: Path = ROOT,
    *,
    fetch: Callable[[str], bytes] = fetch_url_bytes,
) -> dict[str, Any]:
    """Run all deterministic upstream drift checks and compute a stable content hash."""
    release_commit = fetch_release_commit(fetch)
    upstream_md = (root / "UPSTREAM.md").read_text(encoding="utf-8")
    recorded_commits = extract_recorded_textbook_commits(upstream_md)

    pinned_files, findings = compare_pinned_files(root, release_commit, fetch=fetch)

    if release_commit not in recorded_commits:
        findings.append(
            {
                "kind": "upstream_commit",
                "target": "UPSTREAM.md",
                "detail": (
                    f"Published textbook release.json commit {release_commit[:12]} "
                    f"is not recorded in UPSTREAM.md ({', '.join(c[:12] for c in recorded_commits) or 'none'})."
                ),
            }
        )

    readme_text = (root / "README.md").read_text(encoding="utf-8")
    readings: list[dict[str, Any]] = []
    chapter_cache: dict[str, _ChapterParser] = {}

    for sheet in sorted((root / "Exercises").glob("Session*.lean")):
        session = sheet.stem.removeprefix("Session")
        link = parse_readme_reading_link(readme_text, session)
        if link is None:
            readings.append({"session": session, "status": "missing_link"})
            findings.append(
                {
                    "kind": "missing_reading_link",
                    "target": f"README.md (Session {session})",
                    "detail": f"No textbook reading link found for Session {session}.",
                }
            )
            continue

        if link["is_legacy"]:
            findings.append(
                {
                    "kind": "legacy_url",
                    "target": f"README.md (Session {session})",
                    "detail": (
                        f"Uses legacy textbook host {link['url']} instead of {link['canonical_url']}."
                    ),
                }
            )

        canonical_url = link["canonical_url"]
        if canonical_url not in chapter_cache:
            parser = _ChapterParser()
            parser.feed(fetch(canonical_url).decode("utf-8"))
            chapter_cache[canonical_url] = parser
        parser = chapter_cache[canonical_url]

        anchor = link["anchor"]
        anchor_found = anchor in parser.ids
        heading = parser.headings.get(anchor, "")
        if not anchor_found:
            findings.append(
                {
                    "kind": "missing_anchor",
                    "target": f"{canonical_url}#{anchor}",
                    "detail": f"Assigned anchor #{anchor} for Session {session} is absent on canonical chapter page.",
                }
            )

        # Check cited theorem/lemma/proposition numbers in exercise & solution comments.
        cited_refs: set[str] = set()
        for rel_sheet in (root / "Exercises" / sheet.name, root / "Solutions" / sheet.name):
            if rel_sheet.is_file():
                for match in THEOREM_REF_RE.finditer(rel_sheet.read_text(encoding="utf-8")):
                    cited_refs.add(f"{match.group(1)} {match.group(2)}")
        missing_refs = sorted(ref for ref in cited_refs if ref not in parser.plain_text)
        for ref in missing_refs:
            findings.append(
                {
                    "kind": "reference_mismatch",
                    "target": f"Session {session}",
                    "detail": f"Cited textbook reference '{ref}' not found in {canonical_url}.",
                }
            )

        readings.append(
            {
                "session": session,
                "url": link["url"],
                "canonical_url": canonical_url,
                "anchor": anchor,
                "is_legacy": link["is_legacy"],
                "anchor_found": anchor_found,
                "heading": heading,
                "cited_references": sorted(cited_refs),
                "missing_references": missing_refs,
            }
        )

    findings.sort(key=lambda item: (item["kind"], item["target"], item["detail"]))
    stable_payload = {
        "release_commit": release_commit,
        "recorded_commits": recorded_commits,
        "pinned_files": pinned_files,
        "readings": readings,
        "findings": findings,
    }
    drift_hash = hashlib.sha256(
        json.dumps(stable_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {**stable_payload, "drift_hash": drift_hash}


def render_markdown(report: dict[str, Any]) -> str:
    """Render a deterministic Markdown summary with embedded idempotency hash marker."""
    findings = report["findings"]
    lines = [
        "## Upstream Textbook Drift Report",
        "",
        f"- **Published textbook commit (`release.json`)**: `{report['release_commit']}`",
        f"- **Commits recorded in `UPSTREAM.md`**: "
        + (", ".join(f"`{c[:12]}`" for c in report["recorded_commits"]) or "_none_"),
        f"- **Drift findings**: **{len(findings)}**",
        "",
    ]

    if report["pinned_files"]:
        lines.extend([
            "### Pinned upstream files (`tools/upstream.sha256`)",
            "",
            "| Local file | Upstream path | Status |",
            "| --- | --- | --- |",
        ])
        for item in report["pinned_files"]:
            lines.append(
                f"| `{item['local_path']}` | `{item.get('upstream_path') or '-'}` | `{item['status']}` |"
            )
        lines.append("")

    if report["readings"]:
        lines.extend([
            "### Assigned textbook readings (`README.md`)",
            "",
            "| Session | Anchor | Heading | Legacy URL | Anchor OK |",
            "| --- | --- | --- | --- | --- |",
        ])
        for item in report["readings"]:
            lines.append(
                f"| {item['session']} | `{item.get('anchor', '-')}` | "
                f"{item.get('heading') or '-'} | {item.get('is_legacy', '-')} | "
                f"{item.get('anchor_found', False)} |"
            )
        lines.append("")

    if findings:
        lines.extend(["### Findings", ""])
        for item in findings:
            lines.append(f"- **`{item['kind']}`** (`{item['target']}`): {item['detail']}")
        lines.append("")
    else:
        lines.append("No upstream drift detected.")
        lines.append("")

    lines.append(f"<!-- upstream-drift-hash: {report['drift_hash']} -->")
    return "\n".join(lines) + "\n"


def gh_api_call(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """Call GitHub REST API via gh cli."""
    cmd = ["gh", "api", "-X", method, path]
    input_data = None
    if payload is not None:
        cmd.extend(["--input", "-"])
        input_data = json.dumps(payload)
    output = subprocess.check_output(cmd, input=input_data, text=True)
    return json.loads(output) if output.strip() else {}


def sync_drift_issue(
    report: dict[str, Any],
    *,
    apply_issue: bool,
    repo: str = REPO,
    api_call: Callable[..., Any] = gh_api_call,
) -> str:
    """Create or update a single idempotent [upstream drift] issue when apply_issue is True."""
    if not apply_issue:
        return "dry_run"

    open_issues = api_call("GET", f"repos/{repo}/issues?state=open&per_page=100")
    existing = next(
        (
            issue
            for issue in open_issues
            if isinstance(issue, dict)
            and is_trusted_issue(issue)
            and str(issue.get("title", "")).startswith(ISSUE_TITLE_PREFIX)
        ),
        None,
    )

    drift_hash = report["drift_hash"]
    hash_marker = f"<!-- upstream-drift-hash: {drift_hash} -->"
    findings = report["findings"]

    if findings:
        title = f"{ISSUE_TITLE_PREFIX} Textbook updates detected ({report['release_commit'][:12]})"
        body = render_markdown(report)
        if existing is not None:
            if hash_marker in (existing.get("body") or ""):
                return "unchanged"
            api_call(
                "PATCH",
                f"repos/{repo}/issues/{int(existing['number'])}",
                {"title": title, "body": body},
            )
            return "updated"
        api_call("POST", f"repos/{repo}/issues", {"title": title, "body": body})
        return "created"

    if existing is None:
        return "clean"

    resolved_marker = f"<!-- upstream-drift-resolved: {drift_hash} -->"
    comments = api_call("GET", f"repos/{repo}/issues/{int(existing['number'])}/comments?per_page=100")
    if any(
        isinstance(comment, dict)
        and is_trusted_author(comment)
        and resolved_marker in (comment.get("body") or "")
        for comment in comments
    ):
        return "already_resolved"

    comment_body = (
        f"Upstream drift is now **0 findings** as of textbook release "
        f"`{report['release_commit']}`. Maintainers can review and close this issue.\n\n"
        f"{resolved_marker}\n"
    )
    api_call(
        "POST",
        f"repos/{repo}/issues/{int(existing['number'])}/comments",
        {"body": comment_body},
    )
    return "resolved_comment"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Do not write GitHub issues (default)")
    mode.add_argument("--apply-issue", action="store_true", help="Sync [upstream drift] issue idempotently")
    parser.add_argument("--json-out", type=Path, help="Optional path to write JSON report")
    parser.add_argument("--markdown-out", type=Path, help="Optional path to write Markdown report")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", REPO))
    args = parser.parse_args(argv)

    report = collect_drift_report(ROOT)
    markdown = render_markdown(report)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(markdown, encoding="utf-8")

    action = sync_drift_issue(report, apply_issue=args.apply_issue, repo=args.repo)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(markdown)
            handle.write(f"\n_Issue sync mode result: `{action}`._\n")
    else:
        print(markdown)
        print(f"Issue sync action: {action}")


if __name__ == "__main__":
    main()
