rootProject.name = "arch-harness"
dependencyResolutionManagement { repositories { mavenCentral() } }
pluginManagement { repositories { mavenCentral(); gradlePluginPortal() } }
include(":quality-architecture")
project(":quality-architecture").projectDir = file(providers.gradleProperty("archDir").get())
