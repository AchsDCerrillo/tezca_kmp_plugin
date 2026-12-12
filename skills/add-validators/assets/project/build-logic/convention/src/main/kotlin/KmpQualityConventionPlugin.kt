import io.gitlab.arturbosch.detekt.Detekt
import io.gitlab.arturbosch.detekt.extensions.DetektExtension
import kotlinx.kover.gradle.plugin.dsl.KoverProjectExtension
import org.gradle.api.Plugin
import org.gradle.api.Project
import org.gradle.kotlin.dsl.configure
import org.gradle.kotlin.dsl.withType
import org.jetbrains.kotlin.gradle.dsl.KotlinMultiplatformExtension

/**
 * Tezca quality gates for every Kotlin Multiplatform module. The root build applies it to each module
 * that uses the Kotlin Multiplatform plugin (block `tezca-quality` in build.gradle.kts), so the existing
 * convention plugins stay untouched. Protected policy file: change it in a reviewed policy PR.
 *
 * - detekt 1.23.8 + ktlint (detekt-formatting) over every source set, without type resolution, with the
 *   Tezca profile tools/quality/detekt.yml and an optional per-module baseline.
 * - Kover on the JVM host tests (testAndroidHostTest). Kotlin/Native is not measured.
 * - Roborazzi snapshots for Compose modules, only when gradle.properties sets tezca.quality.snapshots=true.
 */
class KmpQualityConventionPlugin : Plugin<Project> {
    override fun apply(target: Project) = with(target) {
        pluginManager.apply("io.gitlab.arturbosch.detekt")
        pluginManager.apply("org.jetbrains.kotlinx.kover")

        val qualityDir = rootProject.layout.projectDirectory.dir("tools/quality")
        val baselineFile = qualityDir.file("baseline/detekt/${path.trim(':').replace(':', '-')}.xml").asFile

        extensions.configure<DetektExtension> {
            buildUponDefaultConfig = true
            config.setFrom(qualityDir.file("detekt.yml"))
            parallel = true
            // KMP source sets (commonMain, androidMain, iosMain, commonTest, androidHostTest, ...).
            source.setFrom(fileTree("src") { include("*/kotlin/**/*.kt") })
            baseline = baselineFile
            autoCorrect = providers.gradleProperty("autoCorrect").map { it.toBoolean() }.getOrElse(false)
        }
        // detekt is compiled against its own Kotlin version; keep the project's Kotlin off its classpath.
        configurations.matching { it.name == "detekt" }.configureEach {
            resolutionStrategy.eachDependency {
                if (requested.group == "org.jetbrains.kotlin") {
                    useVersion(io.gitlab.arturbosch.detekt.getSupportedKotlinVersion())
                }
            }
        }
        dependencies.add("detektPlugins", libs.lib("detekt-formatting"))
        tasks.withType<Detekt>().configureEach {
            jvmTarget = "17"
            reports {
                xml.required.set(true)   // checkstyle: read by ./quality and SonarQube
                sarif.required.set(true)
                html.required.set(true)
                md.required.set(false)
                txt.required.set(false)
            }
        }

        extensions.configure<KoverProjectExtension> {
            reports {
                filters {
                    excludes {
                        classes(
                            "*.generated.resources.*",   // Compose resources accessors
                            "*_Impl", "*_Impl\$*",       // Room generated code
                            "*ComposableSingletons*",
                            "*.BuildConfig",
                        )
                        annotatedBy(
                            "androidx.compose.ui.tooling.preview.Preview",
                            "org.jetbrains.compose.ui.tooling.preview.Preview",
                        )
                    }
                }
            }
        }

        if (providers.gradleProperty("tezca.quality.snapshots").orNull == "true") {
            pluginManager.withPlugin("org.jetbrains.compose") {
                pluginManager.apply("io.github.takahirom.roborazzi")
                extensions.configure<KotlinMultiplatformExtension> {
                    sourceSets.getByName("androidHostTest").dependencies {
                        implementation(libs.lib("roborazzi"))
                        implementation(libs.lib("roborazzi-compose"))
                        implementation(libs.lib("roborazzi-junit-rule"))
                        implementation(libs.lib("robolectric"))
                        implementation(libs.lib("compose-uiTestJunit4"))
                    }
                }
            }
        }
    }
}
