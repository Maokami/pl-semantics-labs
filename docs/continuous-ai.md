# Continuous AI Operations Guide

This repository uses a layered Continuous AI architecture modeled on
`Maokami/programming-languages` and `Maokami/textbook-template` (`v0.4.1`), tailored for the
Lean 4 IMP semantics workbook. Deterministic checks and status reporting run at `$0` AI cost;
agentic workflows compiled with `gh-aw v1.2.2` remain strictly bounded by capacity gates,
deduplication fingerprints, read-only agent permissions, and `safe-outputs` isolation.

## 1. Workflow Inventory

The repository runs **8 workflows** (5 deterministic `.yml` workflows and 3 `gh-aw v1.2.2`
agentic `.md`/`.lock.yml` workflows):

| Workflow | File | Type | Triggers (Phase 3 Active) | Model / Budget / Turns / Credits | Permissions & Write Boundary | Concurrency (`cancel-in-progress`) |
|---|---|---|---|---|---|---|
| **Workbook checks** | `checks.yml` | Deterministic | `push`, `pull_request` | `$0` (Lean build, `starters.py`, `check_labs.py`, `readings.py`, lock + policy + unit tests) | `contents: read` | `checks-<pr\|ref>` (`true`) |
| **Upstream textbook drift** | `upstream-drift.yml` | Deterministic | `schedule` (`23 1 * * 1`), `workflow_dispatch` (`dry_run: true`) | `$0` (`tools/check_upstream_drift.py`) | `contents: read`, `issues: write` (single idempotent `[upstream drift]` issue) | `upstream-drift` (`false`) |
| **PR activity** | `pr-activity.yml` | Deterministic | `pull_request` (`main`, 7 lifecycle/sync types) | `$0` (unprivileged wake-up signal only) | `{}` (zero permissions, no secrets, no artifacts) | None (2m no-op) |
| **Maintenance status** | `maintenance-status.yml` | Deterministic | `schedule` (`43 * * * *`), `issues`, `issue_comment`, `workflow_dispatch` (`dry_run: true`, `reconcile_dry_run: true`) | `$0` (`tools/maintenance_status.py` + `tools/automation_reconcile.py`) | Top-level `{}`; `refresh`: `issues: write`; `reconcile`: `actions: write` (human/schedule only; `RECONCILE_DRY_RUN=true` during week-1 observation) | `maintenance-status` (`false`) |
| **Maintenance dispatch** | `maintenance-dispatch.yml` | Deterministic | `workflow_run` (`PR activity`, `base=main` verified by `pr_event.py`), `workflow_dispatch` (`dry_run: true`) | `$0` (`tools/pr_event.py` `v0.4.1` single-owner resolution + App dispatch) | Top-level `{}`; `pr_event` read-only; `dispatch` `actions: write` | `maintenance-dispatch-<head_repo>-<head_branch>` (`false`) |
| **Lab reading audit** | `lab-audit.md` / `.lock.yml` | `gh-aw v1.2.2` | `schedule` (`17 2 1,16 * *`), `workflow_dispatch` (`session`, `force`) | `haiku` / `$0.50` / `16` / `25` / `12m` | `agent`: `contents: read`, `issues: read`; `safe-outputs`: **`staged: false`**, `create-issue` (`max: 1`) | `lab-audit` (`false`) |
| **Maintenance triage** | `maintenance-triage.md` / `.lock.yml` | `gh-aw v1.2.2` | `schedule` (`17 1 * * *`), `issues`, `issue_comment`, `workflow_dispatch` (`force`, `issue_number`) | `sonnet` / `$1.00` / `24` / `60` / `12m` | `agent`: read-only (`checkout: false`, `bash: false`, `edit: false`); `safe-outputs`: **`staged: false`**, `update-issue` (`max: 1`, `create-issue: false`) | `maintenance-triage` (`false`) |
| **Lab upstream sync** | `lab-sync.md` / `.lock.yml` | `gh-aw v1.2.2` | `workflow_dispatch` (`scope`, `force`) **manual only** (no schedule) | `sonnet` / `$2.00` / `30` / `100` / `20m` | `agent`: `contents/issues/pull-requests: read`; `safe-outputs`: **`staged: false`**, `create-pull-request` (`github-app` via `maokami-pl-textbook`, `draft: true`, `max: 1`, `allowed-files` excludes `.github/**` & policy scripts) | `lab-sync` (`false`) |

## 2. Security, Reliability, and Cost Boundaries

1. **No `pull_request_target`**: Enforced by `tools/check_workflow_policy.py` across every `.yml`,
   `.yaml`, and `.md` workflow. PR events use the zero-permission `PR activity` wake-up signal and
   `tools/pr_event.py` to re-identify PRs strictly from GitHub REST API records.
2. **`v0.4.1` Single-Owner Dispatch & Serialization**:
   - `tools/pr_event.py` requires head repository ID, head branch ref, base repo/ref, and head/merge
     SHA agreement (blocking sibling branches that share a commit).
   - Each lifecycle event (`opened`, `closed`, `reopened`, `ready_for_review`, `convert_to_draft`)
     is owned by at most one `PR activity` run, handing off once only if an earlier run failed or
     was superseded by a push before finishing. Duplicate/non-lifecycle runs do not trigger triage,
     preventing concurrency pending-queue cancellations.
   - Per-PR concurrency key format is `pr-<head_repo>:<head_branch>`.
3. **`v0.4.1` Trusted-Wakeup Reconciliation**:
   - `tools/automation_reconcile.py` executes rerun planning **only** on `schedule` or a human
     `workflow_dispatch` (non-`[bot]` `GITHUB_ACTOR`), preventing bot-relayed fork PR events from
     triggering reruns.
   - At most `MAX_REQUESTS = 3` rerun requests per commit SHA across all reconcilable workflows,
     restricted to automated `main` runs failing in runner/container startup within 6 hours
     (`run_attempt == 1`).
   - `RECONCILE_DRY_RUN` defaults to `true` when unset.
4. **No `WebFetch` in Agent Containers**:
   - `tools/check_workflow_policy.py` forbids `tools.web-fetch`.
   - External textbook or drift inputs are fetched deterministically in trusted `agent` pre-steps
     (`tools/prepare_audit_context.py` for `lab-audit`, `tools/check_upstream_drift.py` for
     `lab-sync`) before the `awf` firewall starts.
5. **Protected File Boundaries for Draft Sync PRs**:
   - `lab-sync.md` restricts `safe-outputs.create-pull-request.allowed-files` to workbook/upstream
     files (`README.md`, `UPSTREAM.md`, `tools/readings.py`, `tools/upstream.sha256`, `PLBook/**`,
     `Labs/Evaluation.lean`, `Solutions/**`, `Exercises/**`) with `max-patch-files: 12` and
     `max-patch-size: 128` KB.
   - `tools/check_workflow_policy.py` rejects any `create-pull-request` or
     `push-to-pull-request-branch` entry without an explicit `allowed-files` list, as well as any
     pattern that matches `.github/**`, any `tools/**` path outside the explicit allowlist
     (`tools/readings.py`, `tools/upstream.sha256`), parent-directory traversal (`..`), or brace
     expansion (`{...}`).
6. **Capacity & Cost Controls**:
   - All three agentic workflows share `tools/audit_capacity.py` in `pre_activation`: kill switch
     (`LABS_AI_MODE=manual`), missing `ANTHROPIC_API_KEY` skip, 24-hour same-SHA failure hold
     (excluding startup/input validation failures), and UTC daily automatic run caps (`lab-audit`: 2,
     `maintenance-triage`: 12, `lab-sync`: 4; manual human dispatches are exempt from the daily cap).
   - Every agentic workflow declares `threat-detection` on `claude`/`haiku`, explicit
     `--max-budget-usd <= 2.00`, `max-turns <= 50`, `max-ai-credits <= 100`, and live
     `safe-outputs` (`staged: false`) in Phase 3 after Phase 2 pilot sign-off.
   - `tools/check_workflow_locks.py` verifies `gh aw version v1.2.2` and byte-exact compilation
     of all `.lock.yml` files and `.github/aw/actions-lock.json` on every PR.

## 3. Repository Variables, Secrets, and Existing `maokami-pl-textbook` App Setup

Do **not** create a new GitHub App or Cloudflare Worker for `pl-semantics-labs`. Reuse the
existing `maokami-pl-textbook` GitHub App already operating on `Maokami/programming-languages`.

### 3.1 Attach `maokami-pl-textbook` to `Maokami/pl-semantics-labs`

1. Open GitHub Settings -> **Applications** -> **Installed GitHub Apps** -> **`maokami-pl-textbook`** -> **Configure**.
2. Under **Repository access**, select **Only select repositories** and add **`Maokami/pl-semantics-labs`** alongside `Maokami/programming-languages`.
3. Confirm the App's repository permissions remain minimal:
   - `Actions`: Read and write (required to dispatch workflows that chain downstream `workflow_run` events)
   - `Contents`: Read and write (required for Phase 3 draft PR creation in `lab-sync`)
   - `Pull requests`: Read and write (required for Phase 3 draft PR creation in `lab-sync`)
   - `Workflows`: **No access** (App can never modify `.github/workflows/**`)
4. Copy the App's **Client ID** and existing PEM **Private Key** (the same credentials used by `programming-languages`).

> **Graceful fallback**: If `TEXTBOOK_APP_CLIENT_ID` or `TEXTBOOK_APP_PRIVATE_KEY` are not yet set,
> `maintenance-dispatch.yml` writes a setup notice to the Actions Step Summary and falls back
> gracefully to `GITHUB_TOKEN` without failing. Note that runs dispatched by `GITHUB_TOKEN` do not
> emit downstream `workflow_run` events (`v0.4.1` behavior). When the App credentials *are* set,
> `maintenance-dispatch.yml` verifies `steps.app.outputs.app-slug == 'maokami-pl-textbook'` before
> using the minted token.

### 3.2 Required Repository Variables and Secrets

| Name | Kind | Recommended Pilot Value | Purpose |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | Secret | *(existing Anthropic key)* | Enables Claude inference in `lab-audit`, `maintenance-triage`, and `lab-sync` |
| `TEXTBOOK_APP_CLIENT_ID` | Variable | *(Client ID of `maokami-pl-textbook`)* | Identifies the shared GitHub App for `maintenance-dispatch` and `lab-sync` draft PR creation |
| `TEXTBOOK_APP_PRIVATE_KEY` | Secret | *(PEM key of `maokami-pl-textbook`)* | Mints short-lived installation tokens scoped to `Maokami/pl-semantics-labs` |
| `GH_AW_DEFAULT_MAX_DAILY_AI_CREDITS` | Variable | `150` | Repository-wide daily `gh-aw` AI credit budget cap (`1 credit = $0.01`, `150 = $1.50/day`) |
| `LABS_AI_MODE` | Variable | `auto` (or `manual` to pause AI) | Global kill switch checked by `audit_capacity.py`, `maintenance-dispatch.yml`, and `automation_reconcile.py` |
| `RECONCILE_DRY_RUN` | Variable | `true` | Keeps `automation_reconcile.py` in preview mode during week-1 Phase 3 scheduled observation |
| `MAINTENANCE_ISSUE_NUMBER` | Variable | `<issue number>` | Pins the trusted `[maintenance] Repository status` issue number (optional if uniquely titled) |

Example CLI configuration (run by repository owner after Phase 1B merges):

```sh
gh variable set LABS_AI_MODE --repo Maokami/pl-semantics-labs --body "auto"
gh variable set RECONCILE_DRY_RUN --repo Maokami/pl-semantics-labs --body "true"
gh variable set GH_AW_DEFAULT_MAX_DAILY_AI_CREDITS --repo Maokami/pl-semantics-labs --body "150"
gh variable set TEXTBOOK_APP_CLIENT_ID --repo Maokami/pl-semantics-labs --body "<CLIENT_ID>"
gh secret set TEXTBOOK_APP_PRIVATE_KEY --repo Maokami/pl-semantics-labs < maokami-pl-textbook.pem
```

Create the single maintainer dashboard issue (authored by owner) and pin its number:

```sh
gh issue create --repo Maokami/pl-semantics-labs \
  --title "[maintenance] Repository status" \
  --body "Maintainer dashboard for live deterministic status and advisory AI triage."
gh variable set MAINTENANCE_ISSUE_NUMBER --repo Maokami/pl-semantics-labs --body "<ISSUE_NUMBER>"
```

## 4. Phase 2 Manual Pilot Checklist

Run every pilot check manually on `main` while all agentic workflows keep `staged: true` and
all schedules remain commented out:

- [ ] **1. Deterministic upstream drift (`$0`)**:
  - Run `gh workflow run upstream-drift.yml --repo Maokami/pl-semantics-labs -f dry_run=true`.
  - Verify Step Summary shows textbook release SHA, pinned file SHA-256 checks, and zero issue writes.
- [ ] **2. Deterministic live status & reconciliation preview (`$0`)**:
  - Run `gh workflow run maintenance-status.yml --repo Maokami/pl-semantics-labs -f dry_run=true -f reconcile_dry_run=true`.
  - Verify Step Summary renders open PRs, trusted open issues, 4 tracked workflows, and `Dry run · No reconciliation action.` (or previewed infra rerun).
  - Run once with `-f dry_run=false -f reconcile_dry_run=true` against the pinned `[maintenance] Repository status` issue; verify comment creation (`created`), then re-run immediately and verify `unchanged` (0 writes).
- [ ] **3. Maintenance dispatch dry run (`$0`)**:
  - Run `gh workflow run maintenance-dispatch.yml --repo Maokami/pl-semantics-labs -f dispatch_status=true -f dispatch_triage=false -f dry_run=true`.
  - Verify either `maokami-pl-textbook` slug verification succeeds or graceful fallback notice appears in Step Summary.
  - Set `LABS_AI_MODE=manual` temporarily and confirm `maintenance-triage.lock.yml` dispatch is skipped; restore `LABS_AI_MODE=auto`.
- [ ] **4. `lab-audit` single-session pilot (`staged: true`)**:
  - Run `gh workflow run lab-audit.lock.yml --repo Maokami/pl-semantics-labs -f session=01 -f force=false`.
  - Verify `agent` exits 0, `WebFetch` errors = 0, reads `/tmp/gh-aw/audit-context/*`, and produces staged `noop` or 1 staged `[lab audit]` proposal at `<= $0.05`.
  - Re-run with identical inputs (`session=01`, `force=false`) and verify duplicate skip (`agent` skipped, `$0`).
  - Run with `session=99` and verify fast `pre_activation` failure before `agent` (`$0`), without poisoning subsequent valid runs via the 24-hour failure hold.
- [ ] **5. `maintenance-triage` pilot (`staged: true`)**:
  - Run `gh workflow run maintenance-triage.lock.yml --repo Maokami/pl-semantics-labs -f force=false`.
  - Verify `pre_activation` collects queue snapshot and `agent` produces 1 staged `update-issue` proposal containing the `#maintenance-snapshot-<sha256>` link marker (`gh-aw v1.2.2` strips HTML comments during prompt rendering, so prompts rely solely on non-HTML markers), without mutating the issue.
- [ ] **6. `lab-sync` pilot (`staged: true`)**:
  - Run `gh workflow run lab-sync.lock.yml --repo Maokami/pl-semantics-labs -f scope=upstream-files -f force=false`.
  - Verify pre-step writes `/tmp/gh-aw/sync-context/drift-report.{json,md}`, `agent` reads local context without `WebFetch`, and produces either `noop` (if no drift) or a staged draft PR patch confined strictly to `allowed-files`.

## 5. Phase 3 Activation Status

Phase 2 manual pilot verification passed 6/6 scenarios on `main` (`a2d0f6e0`) with owner sign-off,
and Phase 3 activation applies the following configuration:

1. **Scheduled & event triggers enabled (4 workflows; `lab-sync` stays manual-only)**:
   - `upstream-drift.yml`: weekly `schedule` (`23 1 * * 1`) + `workflow_dispatch`.
   - `maintenance-status.yml`: hourly `schedule` (`43 * * * *`), `issues`, `issue_comment`, and `workflow_dispatch`.
   - `lab-audit.md`: biweekly `schedule` (`17 2 1,16 * *`) + `workflow_dispatch`.
   - `maintenance-triage.md`: daily `schedule` (`17 1 * * *`), `issues`, `issue_comment`, and `workflow_dispatch`.
   - `lab-sync.md`: remains `workflow_dispatch` manual-only with no `schedule`.
2. **Live `safe-outputs` (`staged: false`) and `lab-sync` GitHub App token**:
   - `lab-audit.md`, `maintenance-triage.md`, and `lab-sync.md` set `safe-outputs.staged: false`.
   - `lab-sync.md` enables `safe-outputs.create-pull-request.github-app` (`TEXTBOOK_APP_CLIENT_ID` /
     `TEXTBOOK_APP_PRIVATE_KEY` with `ignore-if-missing: true`) so draft PRs are opened via the
     shared `maokami-pl-textbook` App inside the isolated `safe_outputs` job (never exposed to `agent`).
   - `maintenance-triage.md` retains `title-prefix: "[maintenance] "` and `operation: "replace"`.
3. **Non-HTML deduplication markers (`gh-aw v1.2.2` prompt rendering)**:
   - Because `gh-aw v1.2.2` strips HTML comments (`<!-- ... -->`) when rendering prompts, `lab-audit.md`
     and `maintenance-triage.md` instruct only the surviving non-HTML markers
     (``Audit key: `<sha256>` `` and `#maintenance-snapshot-<sha256>`), which `tools/audit_intake.py`
     and `tools/maintenance_intake.py` already match for duplicate suppression.
4. **Reconciliation dry-run retention (`RECONCILE_DRY_RUN=true`)**:
   - Keep `RECONCILE_DRY_RUN=true` during the first week of scheduled runs to observe hourly
     `maintenance-status` and reconciliation previews before switching to `false` in a separate step.
5. **Recompilation & verification gate**:
   ```sh
   gh aw compile --strict --no-check-update
   python3 tools/check_workflow_locks.py
   python3 tools/check_workflow_policy.py
   python3 -m unittest discover -s tests -v
   ```
