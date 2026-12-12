---
name: add-validators
description: Install or update the Tezca quality gates in a Kotlin Multiplatform project - the ./quality command, Konsist architecture rules (KMP-ARCH-xxx), detekt + ktlint, Kover diff coverage, MutKt and Roborazzi status, dependency and policy checks, Claude Code / Codex / Git hooks, the self-hosted CI workflow with its "Quality gate" check, the weekly audit, Dependabot, CODEOWNERS and the SonarQube settings. It is the entry point for existing KMP repos and start-kmp runs it for new ones. Use it whenever the user wants to add quality checks, validators, linters, architecture tests, coverage or mutation gates, CI quality gates, Sonar, Dependabot or agent hooks to a KMP / Compose Multiplatform project, wants agents forced to follow the architecture and keep the code clean, or asks to update the validators to a newer plugin version, even if they only say "make the agents respect the structure" or "set up CI checks".
---

# add-validators: quality gates for KMP projects

The goal is a project where the structure in `../kmp-architecture/SKILL.md` and clean code are enforced
by tools, not by memory: an agent gets the same verdict locally (`./quality check`, the Stop hook) as CI
(`./quality ci`), and CI is the barrier that can't be skipped. Most of the work is deterministic, so
`scripts/add_validators.py` does it. Your job is to detect, show the plan, get approval for anything
destructive or that changes policy, run the script, finish the manual items and measure the baseline.

## 1. Detect and show the plan
1. Read `.tezca-kmp.json`. Without it the project isn't a Tezca project: the script infers the mode
   and base package, and refuses (exit 3, `needs_mapping`) when it can't. In that case ask the user
   for the mapping (app or SDK, base package, which modules are features) before imposing any rule,
   and pass it with `--mode` / `--base-package`. Rules written for a structure the project doesn't
   have produce noise, and noise teaches people to ignore the gate.
2. Run the plan:
   ```bash
   python3 -I <this-skill>/scripts/add_validators.py --project . --dry-run
   ```
   The JSON report lists `created`, `updated`, `edited` (marked blocks in shared build files),
   `conflicts`, `needs_approval`, `manual` and what it `detected` (mode, targets, existing tools,
   workflows, hooksPath). Show the user a short version: what gets added, what changes, conflicts.
3. Ask, in one round, only what the script can't decide:
   - **Hooks** (opt-in): Claude Code, Codex, Git (`--hooks claude,codex,git`). Explain in a line each.
   - **Code owners** for the policy files (`--codeowner @user` or `@org/team`, repeatable).
   - **Every `needs_approval` item.** Today that's replacing start-kmp 0.1's GitHub-hosted `ci.yml`
     with the self-hosted one (`--migrate-legacy-ci`). Explain that it moves CI to the
     `tezca-quality` runner and adds the aggregate `Quality gate` check.

## 2. Install
```bash
python3 -I <this-skill>/scripts/add_validators.py --project . [--hooks ...] [--codeowner ...] [--migrate-legacy-ci]
```
What the script guarantees, so you don't need to re-check it by hand:
- It never overwrites a file it didn't write. A changed file is a **conflict**: diff it against the
  `proposed` content in the report and merge by hand, keeping the user's additions.
- It edits shared build files only inside `tezca-quality:begin/end` blocks or by adding missing
  catalog keys; an existing catalog version is kept and reported in `notes`.
- A second run reports everything `identical`. Files it wrote are tracked in
  `tools/quality/.manifest.json`, so a newer plugin version updates them and user edits still win.
- `tools/quality/config.json` keeps the approved policy (thresholds, `required`/`enforce` flags,
  eligible mutation modules) across reinstalls.
- It never regenerates the app, reads no secrets and writes no tokens.

What it installs is listed in `references/what-gets-installed.md`. Read it when you need to explain a
file or wire a project that has no `build-logic` (`references/gradle-wiring.md`).

## 3. Finish the manual items
Do the `manual` items you can, and list the rest for the user:
- **dev.yml / release.yml** without the `verify-quality` job: add it from `references/release-gate.md`,
  so only commits whose `Quality gate` passed ship (release: only commits on `main`). These are the
  user's CD files, so merge, don't replace.
- **Repository setup** that needs an admin: runner labels, `SONAR_TOKEN` secret and `SONAR_HOST_URL`
  variable, the required `Quality gate` check, a ruleset with code owner review, the label
  `quality-policy-approved`. `tools/quality/README.md` has the steps. You don't have admin rights on
  SonarQube or the org; don't try.

## 4. Measure before blocking
Run `./quality check` and show the result. On a new project it must pass; if it doesn't, fix the
template or the code, never the thresholds. On an existing codebase, expect findings:
- Show the counts per rule and propose a remediation plan.
- Only with the user's yes, record them with `./quality baseline`. The baseline is protected: commit it in
  its own PR for human review. New code is still held to every rule.
- Never add exclusions, suppressions or lower thresholds to get green. That hides the problem.

Things that can't be verified here are reported, not assumed. On Linux the Apple checks are
`UNAVAILABLE`, which is not a pass. Mutation testing is `UNAVAILABLE` while MutKt can't handle KMP
Android library modules. Snapshots are `UNAVAILABLE` until enabled and verified on the runner. Say so
in your report.

## 5. Report
Tell the user briefly:
- what was installed
- the hooks chosen
- the `./quality check` result, with its baseline numbers
- the conflicts you merged
- what's left for them: the repository setup and any `needs_approval` they declined

The day-to-day skills are `validate-quality` (lint, architecture, dependencies, policy) and `validate-tests`
(tests, coverage, mutation, snapshots).

## Updating to a newer plugin version
Re-run the script. Unmodified files update, modified ones become conflicts, and the policy in
`config.json` is kept. Read the plugin's README for version notes before you tell the user what changed.
