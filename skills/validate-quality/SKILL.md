---
name: validate-quality
description: Run the Tezca quality gates of a Kotlin Multiplatform project (./quality quick, architecture, dependencies, policy, check) and fix what they report - detekt/ktlint findings, Konsist architecture violations (KMP-ARCH-xxx such as a ViewModel injecting a repository, a feature importing another feature, Dispatchers.IO in feature code, platform imports in commonMain, DTOs leaking out of data/), unpinned or dynamic dependencies - in at most two automatic rounds, without ever relaxing the policy. Use it after writing or changing code in a project that has tools/quality/ or a ./quality script, before saying a change is done, when a Stop hook, pre-push hook or CI "Quality gate" failed, or when the user asks to lint, validate, check the architecture or "make CI green", even if they don't name the skill.
---

# validate-quality: run the gates and fix the code

The gates exist so the architecture in `../kmp-architecture/SKILL.md` holds without anyone
remembering it. Your job is to get them green by changing code. The policy stays as the humans set it.

If the project has no `tools/quality/config.json`, the validators aren't installed: offer
`add-validators` and stop.

## 1. Run
| Situation | Command |
|---|---|
| iterating on a change | `./quality quick` (lint, architecture, dependencies, policy) |
| one area | `./quality architecture`, `./quality lint`, `./quality dependencies`, `./quality policy` |
| before you say the change is done | `./quality check` (adds tests, coverage and snapshots; see validate-tests) |
| reproducing CI | `./quality ci --platform linux` (never fixes anything) |

Each run prints `[PASS|FAIL|N/A|UNAV] check` lines with findings as `RULE path:line message`.
`quality-reports/summary.json` has the same data with evidence and log paths
(`quality-reports/logs/<check>.log`). `./quality explain <RULE>` explains a rule and its fix.

## 2. Fix by rule
Read each finding, open the file at the line, and fix the cause:

| Rule | Usual fix |
|---|---|
| KMP-ARCH-001 domain imports a framework | move it behind a domain interface implemented in data/, or map to a domain model |
| KMP-ARCH-002 ViewModel injects a repository/data source/API | add a use case (`make-usecase`) and inject that |
| KMP-ARCH-003 DTO/entity outside data/ or not internal | make it `internal`, map it in `data/mapper/`, expose the domain model |
| KMP-ARCH-004 feature depends on feature | move the shared part to `:core:*` (often `:core:session`), or navigate through callbacks in `:shared` |
| KMP-ARCH-005 `Dispatchers.*` in feature code | inject `DispatcherProvider` and use `dispatchers.io/default/main` |
| KMP-ARCH-006 broad catch or `runCatching` swallows cancellation | add `catch (e: CancellationException) { throw e }` first, or catch specific exceptions |
| KMP-ARCH-007 platform import in commonMain | expect/actual or a Koin-injected platform implementation |
| KMP-ARCH-008 expect without actual | add the actual in androidMain and iosMain |
| KMP-ARCH-009 feature Koin module not registered | add it below `// tezca-kmp:feature-modules` |
| KMP-ARCH-010/011/012 SDK isolation, public surface, UI | use `SdkKoin`, make it `internal`, remove the UI |
| KMP-ARCH-013 use case with extra public functions | one public `operator fun invoke`; split the rest |
| KMP-ARCH-014 `startKoin` outside `:shared` | declare a module instead |
| KMP-ARCH-015 string literal in `Text()` | string resource + `stringResource(Res.string.x)` |
| KMP-LINT-* | follow the detekt/ktlint message; formatting can be autocorrected only if the user asks (`./gradlew detekt -PautoCorrect=true`) |
| KMP-DEP-001/002/005 | exact version in the catalog / `libs.<alias>` / pin the action to a commit SHA |
| KMP-RUN-003 tool failed without a report | read the log tail in `evidence`; usually a compile or configuration error to fix. A module with sources that left no detekt or Kover report is not "clean": find why the task didn't run |
| KMP-POL-004 quality wiring changed in a build file | restore the `tezca-quality` block or the `kmp.quality` registration; the rest of the build file is yours to edit |

Rerun the narrowest command that covers what you changed, then `./quality check`.

## 3. What you never do
These all make a check pass without making the code better. They are also detected: KMP-POL-001/002/003/004
fails, a baseline never covers policy findings, and CI uses the base branch's policy anyway.
- Don't edit `tools/quality/**`, `quality`, `detekt.yml`, `config.json` thresholds or `required`/`enforce`
  flags, baselines, workflows, `CODEOWNERS`, or the hook files.
- Don't add `@Suppress`, `@file:Suppress`, `@Ignore`, `ktlint-disable`, `detekt:disable` or `NOSONAR`. The one
  exception is the exact `@Suppress("KotlinNoActualForExpect")` that `make-database` puts on Room's expect constructor.
- Don't disable or skip a Gradle task (detekt, Kover, tests) or edit the `tezca-quality` block in build files.
- Don't delete or weaken tests.
- Don't record snapshot references to make a diff go away.

If a rule looks wrong for a real case, stop and tell the user. Name the rule, the code, and why you
think it's a false positive; changing the policy is their call, in its own reviewed PR.

## 4. Two rounds, then report
Make at most two automatic fix rounds (run, fix, rerun). If checks still fail after the second round,
or a check is `UNAVAILABLE` (a tool missing, Apple checks on Linux, no Sonar token), stop and report:
- which checks fail and the first findings with rule, file and line
- what you tried
- what you need from the user

Never call a change done while a required check fails or is `UNAVAILABLE`. `UNAVAILABLE` is not a pass,
and an informative check (`(informative)` in the output) is reported but doesn't block.
