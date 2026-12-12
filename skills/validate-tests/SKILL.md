---
name: validate-tests
description: Run and satisfy the test gates of a Tezca Kotlin Multiplatform project - unit tests (./quality test on the JVM host, iOS simulator on the Mac runner), Kover coverage of changed lines against the merge base (app 70%, SDK 90%), MutKt mutation testing and Roborazzi snapshots - by writing meaningful tests for uncovered lines and surviving mutants, never by weakening tests or thresholds, in at most two automatic rounds. Use it when ./quality check, a Stop or pre-push hook, or CI reports KMP-TEST, KMP-COV, KMP-MUT or KMP-SNAP findings, after the make-* skills or add-tests generated code that needs covering, or when the user asks about failing tests, coverage, mutation score or screenshot diffs, even if they only say "the tests are red" or "coverage is too low".
---

# validate-tests: tests, coverage, mutation and snapshots

Coverage and mutation gates exist to show that tests exercise and assert the behavior of new code.
A test that runs a line without checking anything satisfies the number and defeats the purpose.
Write tests that would catch a real bug; `../add-tests/SKILL.md` has the recipes per layer.

If the project has no `tools/quality/config.json`, the validators aren't installed: offer
`add-validators` and stop.

## 1. Run
| Command | What it does |
|---|---|
| `./quality test` | JVM host tests (`testAndroidHostTest`, plus `jvmTest` when there is a jvm target) |
| `./quality test --platform apple` | iOS simulator tests; macOS only, `UNAVAILABLE` elsewhere |
| `./quality coverage` | Kover XML, then coverage of the changed executable lines since the merge base |
| `./quality mutation` | MutKt on eligible modules (`checks.mutation.modules`) |
| `./quality snapshots` | Roborazzi verify (app mode); `NOT_APPLICABLE` in SDK mode |

Results are in `quality-reports/<check>.json`; JUnit XML and Kover XML paths are under `artifacts`.

## 2. Fix by finding
- **KMP-TEST-001 a test failed.** Read the failure and decide which side is wrong.
  - A production bug: fix the code and tell the user what the bug was.
  - A wrong test (an outdated expectation, test setup leaking between tests): fix the test and say why.
  - Never `@Ignore` it, delete it or loosen an assertion until it passes.
- **KMP-TEST-002 no tests ran.** Check that the tests are in `commonTest`/`androidHostTest` of the
  module, and add them (`add-tests`).
- **KMP-COV-001 changed lines not covered.** The finding lists the uncovered lines per file. Add
  tests that execute them *and* assert the result, error or emitted state: the branch you added, the
  `AppError` a failure maps to, the state after an action. Lines in iosMain aren't measured (Kover is
  JVM only), so cover that logic through the common code it calls.
- **KMP-MUT-001 surviving mutant** (when mutation testing runs). Add an assertion that fails for the
  mutated behavior. Typical gaps: boundary conditions (`<` vs `<=`), negated conditions, removed
  calls whose effect nobody checks. Only a human may mark a mutant as equivalent, with a reason.
- **KMP-SNAP-001 snapshot changed.**
  - If the change is unintended, fix the UI.
  - If it's intended, say so and let the user run `./quality snapshots --record` and approve the new
    images in the PR. Recording is never your call, and never happens in CI.

## 3. Statuses to report honestly
- `UNAVAILABLE` is not a pass. Today mutation testing is UNAVAILABLE (MutKt can't run on KMP Android
  library modules) and snapshots are UNAVAILABLE until enabled. On Linux, Apple tests are too.
  Report each with its reason from the finding.
- `NOT_APPLICABLE` always comes with a reason, e.g. no changed executable lines, zero mutants, or SDK
  without UI. It is not 100%.
- `(informative)` checks are reported but don't block until a human makes them required.

## 4. Never
- Lower `diffMinPercent`, `minScore` or any timeout, or flip `required`/`enforce` in `tools/quality/config.json`.
- Add Kover exclusions or `@Suppress`/`@Ignore`, or delete tests (KMP-POL-002/003 catch it).
- Write assertion-free tests, `assertTrue(true)`, or tests that only call code to raise coverage.
- Use real network, sleeps or shared mutable state between tests.

## 5. Two rounds, then report
At most two automatic rounds (run, add or fix tests, rerun). Then report:
- test counts
- diff coverage and its base
- mutation score (or why it's unavailable)
- snapshot status
- what still fails and what you need from the user

Don't call the work done while a required check fails.
