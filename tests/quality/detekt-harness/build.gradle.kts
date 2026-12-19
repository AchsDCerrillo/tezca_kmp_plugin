// Runs detekt 1.23.8 + detekt-formatting with the validators' profile over another project's sources.
plugins { id("io.gitlab.arturbosch.detekt") version "1.23.8" }
val target = file(providers.gradleProperty("target").get())
detekt {
    buildUponDefaultConfig = true
    config.setFrom(providers.gradleProperty("config").get())
    source.setFrom(fileTree(target) { include("**/src/*/kotlin/**/*.kt"); exclude("**/build/**", "build-logic/**", "tools/**", ".*/**") })
    parallel = true
}
dependencies { detektPlugins("io.gitlab.arturbosch.detekt:detekt-formatting:1.23.8") }
tasks.withType<io.gitlab.arturbosch.detekt.Detekt>().configureEach {
    reports { xml.required.set(true); html.required.set(false); sarif.required.set(false); md.required.set(false); txt.required.set(false) }
}
