// Tezca architecture rules (Konsist). Protected policy file: see tools/quality/README.md.
// A plain JVM test module, so the KMP modules don't need a jvm() target. It only reads sources.
import groovy.json.JsonSlurper
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    alias(libs.plugins.kotlinJvm)
}

kotlin {
    compilerOptions { jvmTarget.set(JvmTarget.JVM_17) }
}

java {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
}

dependencies {
    testImplementation(libs.konsist)
    testImplementation(libs.kotlin.testJunit)
}

// The project under analysis: the root of this build, unless a harness passes -Ptezca.quality.root.
val analyzedRoot: File = providers.gradleProperty("tezca.quality.root").map { file(it) }.getOrElse(rootDir)
val qualityConfig = JsonSlurper().parse(File(analyzedRoot, "tools/quality/config.json")) as Map<*, *>
// Features: what the project actually has (feature/*/ directories and :feature:* includes) plus .tezca-kmp.json.
// The JSON alone is not enough: existing repos may lack it, and dropping a name from it must not stop the checks.
val tezcaConfig = File(analyzedRoot, ".tezca-kmp.json").takeIf { it.exists() }?.let { JsonSlurper().parse(it) as Map<*, *> }.orEmpty()
val declaredFeatures = (tezcaConfig["features"] as? List<*>).orEmpty().map { it.toString() }
val settingsText = File(analyzedRoot, "settings.gradle.kts").takeIf { it.exists() }?.readText().orEmpty()
val includedFeatures = Regex(""""(:feature:[^":]+)"""").findAll(settingsText).map { it.groupValues[1].removePrefix(":feature:") }.toList()
val featureDirs = File(analyzedRoot, "feature").listFiles().orEmpty()
    .filter { it.isDirectory && (File(it, "build.gradle.kts").exists() || File(it, "src").isDirectory) }.map { it.name }
val features: List<String> =
    if (qualityConfig["mode"] == "app") (declaredFeatures + includedFeatures + featureDirs).distinct().sorted() else declaredFeatures

tasks.test {
    systemProperty("tezca.quality.root", analyzedRoot.absolutePath)
    systemProperty("tezca.quality.mode", qualityConfig["mode"].toString())
    systemProperty("tezca.quality.basePackage", qualityConfig["basePackage"].toString())
    systemProperty("tezca.quality.features", features.joinToString(","))
    systemProperty("tezca.quality.exclude", (qualityConfig["architectureExclude"] as? List<*>).orEmpty().joinToString(","))
    systemProperty("tezca.quality.findings", layout.buildDirectory.file("quality/architecture-findings.json").get().asFile.absolutePath)
    maxHeapSize = "1g"
    // Konsist reads the sources directly: never treat the result as up to date.
    outputs.upToDateWhen { false }
}
