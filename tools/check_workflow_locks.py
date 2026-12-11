"""Compile checked-in gh-aw workflow Markdown sources in isolation and verify locks."""

from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_GH_AW_VERSION = "gh aw version v1.2.2"
ORIGIN_URL = "https://github.com/Maokami/pl-semantics-labs"


def generated(root: Path) -> dict[Path, bytes]:
    """Return relative paths under .github mapped to raw bytes for all lock artifacts."""
    github = root / ".github"
    files = [github / "aw/actions-lock.json", *sorted((github / "workflows").glob("*.lock.yml"))]
    result: dict[Path, bytes] = {}
    for path in files:
        if path.exists():
            result[path.relative_to(github)] = path.read_bytes()
    return result


def check_locks(
    root: Path = ROOT,
    *,
    runner=subprocess.run,
    check_output=subprocess.check_output,
) -> None:
    """Verify gh-aw version, 1:1 .md/.lock.yml mapping, and byte-exact recompilation."""
    version = check_output(["gh", "aw", "version"], text=True).strip()
    if version != EXPECTED_GH_AW_VERSION:
        raise SystemExit(f"Expected {EXPECTED_GH_AW_VERSION}, found {version}")

    before = generated(root)
    with tempfile.TemporaryDirectory() as work:
        tmp_root = Path(work)
        shutil.copytree(root / ".github", tmp_root / ".github")
        runner(["git", "init", "-q"], cwd=tmp_root, check=True)
        runner(["git", "remote", "add", "origin", ORIGIN_URL], cwd=tmp_root, check=True)
        runner(["gh", "aw", "compile", "--no-check-update"], cwd=tmp_root, check=True)

        after = generated(tmp_root)
        workflows_dir = tmp_root / ".github" / "workflows"
        expected_locks = {p.name[:-3] + ".lock.yml" for p in workflows_dir.glob("*.md")}
        actual_locks = {p.name for p in after if p.name.endswith(".lock.yml")}

        missing = sorted(expected_locks - actual_locks)
        if missing:
            raise SystemExit(f"Missing compiled lock files: {', '.join(missing)}")
        orphan = sorted(actual_locks - expected_locks)
        if orphan:
            raise SystemExit(f"Orphan lock files without Markdown source: {', '.join(orphan)}")

        actions_lock_key = Path("aw/actions-lock.json")
        if before.get(actions_lock_key) != after.get(actions_lock_key):
            raise SystemExit("Workflow actions-lock.json differs from gh aw compile output.")

        changed = sorted(
            str(key)
            for key in (set(before) | set(after))
            if before.get(key) != after.get(key)
        )
        if changed:
            raise SystemExit(
                "Workflow locks differ from the Markdown sources "
                f"({', '.join(changed)}). Run gh aw compile."
            )


def main() -> None:
    check_locks()


if __name__ == "__main__":
    main()
