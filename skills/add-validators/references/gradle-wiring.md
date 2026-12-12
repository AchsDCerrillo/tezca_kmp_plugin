# Wiring the validators without Tezca build-logic

`add_validators.py` registers `kmp.quality` in `build-logic/convention`. A project without that
included build (a plain KMP project, `buildSrc`, or another convention setup) needs the same result
by hand:

1. Copy `assets/project/build-logic/convention/src/main/kotlin/KmpQualityConventionPlugin.kt` into the
   project's convention plugins. It uses two helpers from Tezca's `ProjectExtensions.kt`:
   `libs.lib(alias)` (`findLibrary(alias).get()`) and the `libs` catalog accessor. Add equivalents.
2. Register it with id `kmp.quality` and add `compileOnly` dependencies on
   `io.gitlab.arturbosch.detekt:detekt-gradle-plugin` and `org.jetbrains.kotlinx:kover-gradle-plugin`
   (catalog keys `detekt-gradlePlugin`, `kover-gradlePlugin`).
3. Keep the root `tezca-quality` block the script wrote: it applies `kmp.quality` to every module
   that uses `org.jetbrains.kotlin.multiplatform`.
4. Without a version catalog, the dependency check (KMP-DEP-003) fails on purpose: versions belong in
   `gradle/libs.versions.toml`.

The test tasks per platform live in `tools/quality/config.json` (`platforms.linux.testTasks`,
`platforms.apple.testTasks`, `platforms.apple.buildTasks`). The script fills them from the targets
it finds (`testAndroidHostTest` for the AGP 9 KMP library, `testDebugUnitTest` for the legacy
`androidTarget()`, `jvmTest` when a `jvm()` target exists, `iosSimulatorArm64Test` for iOS). Correct
them there if the project differs; that file is policy, so the change goes through review.
