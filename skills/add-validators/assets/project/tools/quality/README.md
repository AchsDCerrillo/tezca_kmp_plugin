# Tezca quality validators

Installed by the `add-validators` skill of the tezca-kmp-development plugin. **Everything in this
folder is protected policy**: change it only in a pull request of its own that a code owner reviews
(label `quality-policy-approved`). Agents fix code and tests, never these files.

## Commands

`./quality help` lists them. The ones you use every day:

| Command | What it runs | When |
|---|---|---|
| `./quality quick` | detekt + ktlint, Konsist architecture rules, dependency checks, policy checks | while you iterate; `--staged` in pre-commit |
| `./quality check` | quick + unit tests (JVM host) + coverage of changed lines + snapshots status | before you call a change done; Stop hook and pre-push |
| `./quality ci --platform linux` | the same as check, from the trusted base policy, no fixes | CI on the `tezca-quality` runner |
| `./quality ci --platform apple` | iOS simulator tests + Apple framework build | CI on the `tezca-apple` Mac runner |
| `./quality weekly` | full suites, global coverage, full mutation testing, full snapshots | Sunday workflow |
| `./quality sonar` | Gradle Sonar analysis that waits for the quality gate | main after merge, weekly |
| `./quality explain KMP-ARCH-002` | what a rule means and how to fix it | any time |
| `./quality baseline` | records today's findings as accepted debt | once, for an existing codebase, in a reviewed PR |

`check` needs no Sonar token and no access to the homelab. `ci` never changes code.
Snapshot references are only recorded with the explicit `./quality snapshots --record`, never in CI.

## Reports

Every run writes `quality-reports/` (ignored by Git): `summary.json` plus one JSON per check,
and `logs/`. Each report has the schema version, commit and base SHA, tool and version, scope,
status (`PASS`, `FAIL`, `NOT_APPLICABLE`, `UNAVAILABLE`), findings with rule ID, path, line and
evidence, duration and artifacts. Secrets are redacted. `UNAVAILABLE` fails a required check:
a check that couldn't run is never reported as a pass. `NOT_APPLICABLE` always says why.

## What is enforced today

| Check | Required | Notes |
|---|---|---|
| lint (detekt 1.23.8 + ktlint) | yes | no type resolution; dispatcher and cancellation rules live in Konsist instead |
| architecture (Konsist 0.18.1) | yes | rules KMP-ARCH-001..015, see `rules.json` |
| dependencies | yes | catalog only, no dynamic versions, Dependabot, actions pinned to SHAs |
| policy | yes | protected files, new suppressions, deleted tests |
| test | yes | JVM host tests on Linux; iOS simulator tests on the Mac runner |
| coverage (Kover 0.9.11) | yes | changed executable JVM lines vs the merge base: app 70%, SDK 90%. Global coverage is informative. Kotlin/Native is not measured |
| mutation (MutKt) | no, UNAVAILABLE | MutKt 0.6.1 doesn't support KMP Android library modules; see `config.json` |
| snapshots (Roborazzi) | no, UNAVAILABLE | wired behind `tezca.quality.snapshots=true`; must be verified on the runner first. SDK mode: N/A |
| Sonar | main and weekly | SonarQube Community has no PR analysis; the PR gate is the checks above |

Thresholds and the `required`/`enforce` flags live in `config.json`. Raising enforcement (mutation,
snapshots, global coverage) is a policy change: measure first, then approve.

## Repository setup (once, by a maintainer)

1. **Runners.** Linux jobs use `runs-on: [self-hosted, linux, x64, tezca-quality]` (TezcaCode org
   runner group, one job at a time). The runner needs `git`, `python3` 3.10+ and `jq`; Java comes from
   `actions/setup-java`. Apple jobs use `[self-hosted, macOS, ARM64, tezca-apple]`; until that runner
   exists the Apple checks are UNAVAILABLE and the gate fails, unless a maintainer sets the repository
   variable `TEZCA_APPLE_ALLOW_UNAVAILABLE=true`. Set `TEZCA_APPLE_RUNNER=enabled` once it's registered.
2. **SonarQube** (`https://sonar.home.tezcacode.com`, admin work, not done by agents): create the
   private project with the key in `config.json` (`sonar.projectKey`), assign the quality gate
   (`Tezca Mobile` or `Tezca SDK`) and the `Tezca Kotlin` profile, generate an analysis token for this
   project only. Add it as the secret `SONAR_TOKEN` and the URL as the variable `SONAR_HOST_URL`.
3. **Protection.** Make `Quality gate` a required status check on `main` (and `dev`), require code
   owner review, and protect the paths in `.github/CODEOWNERS`. CODEOWNERS alone blocks nothing:
   it needs branch protection or a ruleset, and private repositories need a plan that supports them.
   Create the label `quality-policy-approved` and let only maintainers apply it.
4. **Release.** `dev.yml` and `release.yml` wait for the `Quality gate` check on the exact commit
   (release: the commit must be on `main`). Protect `v*` tags and the release environments.

## Hooks (opt-in)

Installed only when you ask (`add-validators --hooks claude,codex,git`). Claude Code: SessionStart
adds context, Stop runs `./quality check` when code changed and sends failures back (two automatic
rounds, then it reports), PreToolUse refuses edits to protected files. Codex: SessionStart and Stop,
after each developer trusts `.codex/hooks.json`. Git: `pre-commit` runs `quick --staged`, `pre-push`
runs `check` for the pushed commits; existing hooks are chained, never overwritten, and
`core.hooksPath` is left alone. Hooks are not a sandbox and can be skipped: CI repeats everything.

## Out of scope

Integration tests, Testcontainers, instrumented Android tests, E2E, CodeQL, secret scanning, Docker,
test databases and nightly runs. Existing integration tests stay in the repository, outside the
required CI.
