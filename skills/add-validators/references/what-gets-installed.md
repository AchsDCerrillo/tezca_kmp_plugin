# What add-validators installs

| Path | Owner | What it is |
|---|---|---|
| `quality` | managed | Bash wrapper: `./quality <command>` runs `tools/quality/quality.py` with `python3 -I` |
| `tools/quality/quality.py` | managed | The engine: runs the native tools, normalizes reports, exit codes, hooks |
| `tools/quality/config.json` | policy (merged) | Mode, platforms and their Gradle tasks, thresholds, `required`/`enforce`, Sonar keys, protected paths |
| `tools/quality/rules.json` | managed | Rule catalog: stable IDs, what each rule means, how to fix it |
| `tools/quality/detekt.yml` | managed | Tezca Kotlin profile for detekt 1.23.8 + ktlint (detekt-formatting) |
| `tools/quality/architecture/` | managed | `:quality-architecture`, a JVM test module with the Konsist rules KMP-ARCH-001..015 |
| `tools/quality/README.md` | managed | Commands, enforcement table, repository setup |
| `tools/quality/.manifest.json` | managed | Hashes of the files the script wrote (safe upgrades) |
| `build-logic/convention/src/main/kotlin/KmpQualityConventionPlugin.kt` | managed | `kmp.quality`: detekt + Kover on every KMP module, Roborazzi behind a flag |
| `.github/workflows/ci.yml` | managed | Linux job on `tezca-quality`, Apple job on `tezca-apple`, Sonar on main, aggregate `Quality gate` |
| `.github/workflows/weekly.yml` | managed | Sunday audit (cron spread per repo, 02:00-03:59 CDMX) |
| `.github/dependabot.yml` | managed | Gradle (root and build-logic), GitHub Actions, Swift when `Package.swift` exists |
| `.github/CODEOWNERS` | managed, with `--codeowner` | Owners of the policy paths |
| `AGENTS.md` (and `CLAUDE.md` if present) | marked block | Short quality instructions for any agent |
| `.claude/settings.json`, `.codex/hooks.json`, `.git/hooks/*` | merged, with `--hooks` | Agent and Git hooks |

Marked edits to files the project owns:
- `gradle/libs.versions.toml`: versions `detekt`, `kover`, `konsist`, `roborazzi`, `robolectric`,
  `sonarqube`, `mutkt`, their libraries and plugins, `kotlinJvm` and `kmp-quality`. Existing keys are
  kept; entries whose `version.ref` is missing are skipped.
- `build.gradle.kts`: the validators' plugins `apply false`, then a `tezca-quality` block that applies
  `kmp.quality` to every module with the Kotlin Multiplatform plugin and configures Sonar only when
  `-Ptezca.sonar=true` (the scanner needs Java 21 and network access).
- `settings.gradle.kts`: `include(":quality-architecture")` pointing at `tools/quality/architecture`.
- `build-logic/convention/build.gradle.kts`: registers `kmp.quality` and adds the detekt and Kover
  Gradle plugins as `compileOnly`.
- `.gitignore`: `quality-reports/` and `.tezca-trusted/` (CI's trusted checkout).
- `.tezca-kmp.json`: a `quality` entry with the validators version and the hooks installed.

## Why these choices
- **Konsist in its own JVM module.** KMP modules have no `jvm()` target, and adding one only for tests
  would change production builds. Konsist reads sources, so a plain JVM module sees every source set.
- **detekt without type resolution.** detekt 1.23.8 is the latest stable and is compiled against an older
  Kotlin; its type-resolved KMP tasks are not reliable for the AGP 9 KMP library target. The
  dispatcher and cancellation rules that need types are Konsist rules (KMP-ARCH-005/006).
- **Kover for coverage.** It supports the `com.android.kotlin.multiplatform.library` host tests since
  0.9.2 and writes JaCoCo-compatible XML that SonarQube imports. Kotlin/Native isn't measured.
- **The trusted base copy in CI.** On a pull request the engine and the protected files come from
  the base branch, so a PR can't relax the rules it is judged by: protected files the base doesn't
  have (a new baseline, for one) are ignored, and a baseline never covers policy findings. A policy
  change shows as KMP-POL-001 (KMP-POL-004 for the wiring in build files) and needs the
  `quality-policy-approved` label from a code owner. A new push removes the label; after the merge,
  the push run on `main`/`dev` reads it from the merged pull request. This only binds with the ruleset
  in tools/quality/README.md (required check + code owner review), because a pull request runs its own
  `ci.yml`.
