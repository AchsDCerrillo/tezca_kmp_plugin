package tezca.quality

import com.lemonappdev.konsist.api.Konsist
import com.lemonappdev.konsist.api.container.KoScope
import com.lemonappdev.konsist.api.declaration.KoFileDeclaration
import org.junit.AfterClass
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import kotlin.test.fail

/**
 * Tezca KMP architecture rules (KMP-ARCH-xxx, catalog in tools/quality/rules.json).
 *
 * Protected file: change it only in a reviewed policy PR. Run through `./quality architecture`, which reads
 * build/quality/architecture-findings.json. Each test fails with "[RULE] path:line message" lines.
 */
class ArchitectureRulesTest {

    @Test fun kmpArch001_domainIsPure() = check("KMP-ARCH-001") {
        production().filter { it.layer == "domain" }.flatMap { f ->
            f.imports.filter { imp -> DOMAIN_FORBIDDEN.any { imp.name.startsWith(it) } || imp.name.contains(".data.") || imp.name.contains(".presentation.") }
                .map { v(f, it.line, "domain imports ${it.name}") }
        }
    }

    @Test fun kmpArch002_viewModelsUseOnlyUseCases() = check("KMP-ARCH-002", modes = setOf("app")) {
        val vms = scope.classes().filter { it.name.endsWith("ViewModel") && Ctx.isProduction(rel(it.path)) }
        vms.flatMap { vm ->
            val params = vm.primaryConstructor?.parameters.orEmpty().mapNotNull { p -> typeOf(p.text)?.let { p to it } }
            val bad = params.filter { (_, type) -> FORBIDDEN_VM_DEPS.any { type.endsWith(it) } }
                .map { (p, type) -> Violation("", rel(vm.path), lineOf(p.location), "${vm.name} injects $type; inject a use case instead") }
            val file = files.firstOrNull { it.rel == rel(vm.path) }
            val imports = file?.imports.orEmpty().filter { it.name.contains(".data.") }
                .map { Violation("", rel(vm.path), it.line, "${vm.name} imports data layer type ${it.name}") }
            bad + imports
        }
    }

    @Test fun kmpArch003_dtosAndEntitiesStayInData() = check("KMP-ARCH-003") {
        // core/* infrastructure (e.g. core.database.sync.SyncMetadataEntity) is shared plumbing, not a feature's data layer.
        val confined = scope.classes().filter { c ->
            Ctx.isProduction(rel(c.path)) && !Ctx.isCorePackage(c.packagee?.name.orEmpty()) &&
                (c.name.endsWith("Dto") || c.annotations.any { it.name == "Entity" })
        }
        val placement = confined.flatMap { c ->
            val out = mutableListOf<Violation>()
            val pkg = c.packagee?.name.orEmpty()
            if (!pkg.split('.').contains("data")) out += Violation("", rel(c.path), lineOf(c.location), "${c.name} must live in a data package (is in $pkg)")
            if (!c.hasInternalModifier && !c.hasPrivateModifier) out += Violation("", rel(c.path), lineOf(c.location), "${c.name} must be internal")
            out
        }
        val names = confined.map { it.name }.toSet()
        val leaks = production().filter { it.layer != "data" && !it.rel.contains("/core/database/") }.flatMap { f ->
            f.imports.filter { it.name.substringAfterLast('.') in names }.map { v(f, it.line, "imports ${it.name} outside data/") }
        }
        placement + leaks
    }

    @Test fun kmpArch004_featuresAreIsolated() = check("KMP-ARCH-004") {
        val features = Ctx.features
        val sourceLeaks = production().filter { it.feature != null }.flatMap { f ->
            f.imports.mapNotNull { imp ->
                val other = features.firstOrNull { it != f.feature && imp.name.startsWith(Ctx.featurePackage(it) + ".") }
                other?.let { v(f, imp.line, "feature ${f.feature} imports feature $it (${imp.name})") }
            }
        }
        val buildLeaks = if (Ctx.mode != "app") emptyList() else features.flatMap { feature ->
            val build = File(Ctx.root, "feature/$feature/build.gradle.kts")
            if (!build.exists()) return@flatMap emptyList()
            build.readLines().mapIndexedNotNull { i, line ->
                val m = Regex("""(projects\.feature\.([A-Za-z0-9]+)|project\(\s*":feature:([a-z0-9-]+)"\s*\))""").find(line) ?: return@mapIndexedNotNull null
                val target = m.groupValues[2].ifEmpty { m.groupValues[3] }
                val normalized = features.firstOrNull { it == target || camel(it) == target } ?: target
                if (normalized == feature) null else Violation("", "feature/$feature/build.gradle.kts", i + 1, "feature $feature depends on feature $normalized")
            }
        }
        sourceLeaks + buildLeaks
    }

    @Test fun kmpArch005_dispatchersAreInjected() = check("KMP-ARCH-005") {
        production().filter { !it.rel.contains("/core/") && !Ctx.isCorePackage(it.pkg) }.flatMap { f ->
            matches(f, Regex("""\bDispatchers\.(IO|Default|Main|Unconfined)\b""")) { "uses ${it.value}; inject DispatcherProvider" }
        }
    }

    @Test fun kmpArch006_cancellationIsRespected() = check("KMP-ARCH-006") {
        val broad = Regex("""catch\s*\(\s*(\w+)\s*:\s*(Exception|Throwable)\s*\)\s*\{""")
        production().flatMap { f ->
            val text = f.text
            val out = mutableListOf<Violation>()
            for (m in broad.findAll(text)) {
                val before = text.substring(maxOf(0, m.range.first - 1500), m.range.first)
                val tryStart = before.lastIndexOf("try")
                val chain = if (tryStart >= 0) before.substring(tryStart) else before
                val guarded = Regex("""catch\s*\(\s*\w+\s*:\s*(kotlinx\.coroutines\.)?CancellationException\s*\)\s*\{\s*throw\b""").containsMatchIn(chain)
                val body = blockAfter(text, m.range.last)
                val rethrows = Regex("""\bthrow\b|ensureActive\(\)""").containsMatchIn(body)
                if (!guarded && !rethrows) out += Violation("", f.rel, lineAt(text, m.range.first),
                    "catch (${m.groupValues[1]}: ${m.groupValues[2]}) can swallow CancellationException")
            }
            if (f.feature != null) {
                scope.functions().filter { it.hasSuspendModifier && rel(it.path) == f.rel && it.text.contains("runCatching") }.forEach {
                    out += Violation("", f.rel, lineOf(it.location), "runCatching inside suspend fun ${it.name} swallows cancellation")
                }
            }
            out
        }
    }

    @Test fun kmpArch007_commonMainIsPlatformFree() = check("KMP-ARCH-007") {
        files.filter { it.sourceSet == "commonMain" }.flatMap { f ->
            f.imports.filter { imp -> PLATFORM_IMPORTS.any { imp.name.startsWith(it) } }.map { v(f, it.line, "commonMain imports platform API ${it.name}") }
        }
    }

    @Test fun kmpArch008_everyExpectHasActuals() = check("KMP-ARCH-008") {
        val decl = Regex("""\bexpect\s+(?:(?:fun|class|object|val|var|interface|annotation\s+class|enum\s+class)\s+)(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)""")
        val act = Regex("""\bactual\s+(?:[\w\s]*?)(?:fun|class|object|val|var|interface|typealias)\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)""")
        files.filter { it.sourceSet == "commonMain" }.flatMap { f ->
            val moduleSrc = f.rel.substringBefore("/src/") + "/src/"
            val actuals = files.filter { it.rel.startsWith(moduleSrc) && it.sourceSet != "commonMain" && !it.sourceSet.endsWith("Test") }
            val android = actuals.filter { it.sourceSet.startsWith("android") }.flatMap { a -> act.findAll(a.text).map { it.groupValues[1] } }.toSet()
            val apple = actuals.filter { APPLE_SETS.any { s -> it.sourceSet.startsWith(s) } }.flatMap { a -> act.findAll(a.text).map { it.groupValues[1] } }.toSet()
            decl.findAll(f.text).filterNot { m ->
                // Room generates the actuals of @ConstructedBy objects; the template marks them with this suppression.
                val around = f.text.substring(maxOf(0, m.range.first - 200), minOf(f.text.length, m.range.last + 200))
                "KotlinNoActualForExpect" in around || "RoomDatabaseConstructor" in around
            }.flatMap { m ->
                val name = m.groupValues[1]
                listOfNotNull(
                    if (name !in android) Violation("", f.rel, lineAt(f.text, m.range.first), "expect $name has no actual in androidMain") else null,
                    if (name !in apple) Violation("", f.rel, lineAt(f.text, m.range.first), "expect $name has no actual in iosMain/appleMain/nativeMain") else null,
                )
            }.toList()
        }
    }

    @Test fun kmpArch009_featureKoinModulesAreRegistered() = check("KMP-ARCH-009") {
        val registry = files.firstOrNull { it.rel.endsWith(if (Ctx.mode == "sdk") "/di/SdkKoin.kt" else "/di/KoinInit.kt") && it.sourceSet == "commonMain" }
            ?: return@check listOf(Violation("", "", null, "featureModules registry (${if (Ctx.mode == "sdk") "di/SdkKoin.kt" else "shared di/KoinInit.kt"}) not found"))
        val listed = Regex("""featureModules[^=]*=\s*listOf\(([\s\S]*?)\n\)""").find(registry.text)?.groupValues?.get(1).orEmpty()
        production().filter { it.feature != null && it.pkg.endsWith(".di") }.flatMap { f ->
            matches(f, Regex("""\bval\s+(\w+Module)\b[^=]*=\s*module\s*\{""")) { m ->
                if (Regex("""\b${m.groupValues[1]}\b""").containsMatchIn(listed)) null else "${m.groupValues[1]} is not registered in featureModules (${registry.rel})"
            }
        }
    }

    @Test fun kmpArch010_sdkKoinIsIsolated() = check("KMP-ARCH-010", modes = setOf("sdk")) {
        production().flatMap { f ->
            f.imports.filter { it.name in GLOBAL_KOIN || it.name.startsWith("org.koin.core.context.") || it.name.startsWith("org.koin.mp.KoinPlatform") }
                .map { v(f, it.line, "SDK touches the global Koin context (${it.name})") } +
                matches(f, Regex("""\b(startKoin|stopKoin|loadKoinModules)\s*\{?\(?""")) { "SDK calls ${it.groupValues[1]}; use SdkKoin's isolated koinApplication" }
        }
    }

    @Test fun kmpArch011_sdkPublicSurface() = check("KMP-ARCH-011", modes = setOf("sdk")) {
        val internalNames = Regex("(Dto|Entity|Dao|Api|DataSource|DataSourceImpl|RepositoryImpl|Database)$")
        // Top-level declarations only (AppError.Local.Database is a nested, allowed type). Room's @Database
        // class stays public because the generated constructor needs it.
        val classes = scope.classes(includeNested = false).filter { c -> c.annotations.none { it.name == "Database" } } +
            scope.interfaces(includeNested = false) + scope.objects(includeNested = false).filter { !Regex("""\bexpect\b""").containsMatchIn(it.text.substringBefore(it.name)) }
        classes.filter { Ctx.isProduction(rel(it.path)) && isPublic(it.text, it.name) }.mapNotNull { c ->
            val pkg = (c as? com.lemonappdev.konsist.api.provider.KoPackageProvider)?.packagee?.name.orEmpty()
            val segments = pkg.split('.')
            val loc = (c as? com.lemonappdev.konsist.api.provider.KoLocationProvider)?.location
            when {
                "data" in segments -> Violation("", rel(c.path), lineOf(loc), "public ${c.name} in a data package")
                "di" in segments -> Violation("", rel(c.path), lineOf(loc), "public ${c.name} in a di package")
                internalNames.containsMatchIn(c.name) -> Violation("", rel(c.path), lineOf(loc), "public ${c.name} leaks an implementation type")
                else -> null
            }
        }
    }

    @Test fun kmpArch012_sdkHasNoUi() = check("KMP-ARCH-012", modes = setOf("sdk")) {
        production().flatMap { f ->
            f.imports.filter { it.name.startsWith("androidx.compose.") || it.name.startsWith("org.jetbrains.compose.") || it.name.startsWith("androidx.lifecycle.ViewModel") }
                .map { v(f, it.line, "SDK imports UI API ${it.name}") }
        } + scope.classes().filter { it.name.endsWith("ViewModel") && Ctx.isProduction(rel(it.path)) }
            .map { Violation("", rel(it.path), lineOf(it.location), "SDK declares ${it.name}") }
    }

    @Test fun kmpArch013_useCasesDoOneThing() = check("KMP-ARCH-013") {
        scope.classes().filter { it.name.endsWith("UseCase") && Ctx.isProduction(rel(it.path)) }.flatMap { uc ->
            val exposed = uc.functions(includeNested = false, includeLocal = false).filter { !it.hasPrivateModifier && !it.hasProtectedModifier }
            val invoke = exposed.filter { it.name == "invoke" && it.hasOperatorModifier }
            val extra = exposed.filter { !(it.name == "invoke" && it.hasOperatorModifier) }
            buildList {
                if (invoke.isEmpty()) add(Violation("", rel(uc.path), lineOf(uc.location), "${uc.name} has no `operator fun invoke`"))
                extra.forEach { add(Violation("", rel(uc.path), lineOf(it.location), "${uc.name} exposes ${it.name}(); a use case has one public invoke")) }
            }
        }
    }

    @Test fun kmpArch014_globalKoinOnlyInShared() = check("KMP-ARCH-014", modes = setOf("app")) {
        production().filter { !(it.rel.startsWith("shared/") && it.rel.endsWith("/di/KoinInit.kt")) }.flatMap { f ->
            matches(f, Regex("""\bstartKoin\s*[({]""")) { "startKoin outside shared di/KoinInit.kt" }
        }
    }

    @Test fun kmpArch015_noHardcodedText() = check("KMP-ARCH-015", modes = setOf("app")) {
        // Features and core/ui own user-facing text. :shared's placeholder WelcomeDestination is replaced by the first feature.
        scope.functions().filter { fn ->
            val path = rel(fn.path)
            Ctx.isProduction(path) && (path.startsWith("feature/") || path.startsWith("core/ui/")) &&
                fn.annotations.any { it.name == "Composable" } && fn.annotations.none { it.name.endsWith("Preview") }
        }.flatMap { fn ->
            Regex("""\bText\(\s*(text\s*=\s*)?"(?:[^"\\]|\\.)*[A-Za-z][^"]*"""").findAll(fn.text).map {
                Violation("", rel(fn.path), lineOf(fn.location)?.plus(lineAt(fn.text, it.range.first) - 1), "${fn.name} passes a string literal to Text(); use stringResource")
            }.toList()
        }
    }

    // -----------------------------------------------------------------------------------------
    private fun check(ruleId: String, modes: Set<String> = setOf("app", "sdk"), rule: () -> List<Violation>) {
        assumeTrue("$ruleId does not apply in ${Ctx.mode} mode", Ctx.mode in modes)
        val found = rule().map { it.copy(ruleId = ruleId) }.distinct()
        Findings.record(ruleId, found)
        if (found.isNotEmpty()) fail(found.joinToString("\n") { "[$ruleId] ${it.path}:${it.line ?: 0} ${it.message}" })
    }

    private fun v(f: SourceFile, line: Int?, message: String) = Violation("", f.rel, line, message)

    private fun matches(f: SourceFile, regex: Regex, message: (MatchResult) -> String?): List<Violation> =
        regex.findAll(stripComments(f.text)).mapNotNull { m -> message(m)?.let { Violation("", f.rel, lineAt(f.text, m.range.first), it) } }.toList()

    companion object {
        private val DOMAIN_FORBIDDEN = listOf("io.ktor.", "androidx.room", "androidx.sqlite", "androidx.datastore", "androidx.compose.",
            "org.jetbrains.compose.", "org.koin.", "kotlinx.serialization.json")
        private val FORBIDDEN_VM_DEPS = listOf("Repository", "RepositoryImpl", "DataSource", "DataSourceImpl", "Api", "Dao", "Database", "HttpClient")
        private val PLATFORM_IMPORTS = listOf("android.", "java.", "javax.", "platform.", "kotlinx.cinterop.", "okhttp3.",
            "io.ktor.client.engine.okhttp", "io.ktor.client.engine.darwin", "androidx.activity.", "androidx.core.content")
        private val APPLE_SETS = listOf("ios", "apple", "native", "macos", "tvos", "watchos")
        private val GLOBAL_KOIN = setOf("org.koin.core.context.startKoin", "org.koin.core.context.stopKoin", "org.koin.core.context.GlobalContext")

        val scope: KoScope by lazy { Konsist.scopeFromExternalDirectory(Ctx.root.absolutePath) }
        val files: List<SourceFile> by lazy { scope.files.filter { Ctx.inScope(rel(it.path)) }.map { SourceFile.of(it) } }
        fun production() = files.filter { Ctx.isProduction(it.rel) }

        @JvmStatic @AfterClass fun writeFindings() = Findings.write()
    }
}

data class Violation(val ruleId: String, val path: String, val line: Int?, val message: String)

class SourceFile(val rel: String, val text: String, val pkg: String, val imports: List<Import>) {
    data class Import(val name: String, val line: Int?)

    val sourceSet: String = Regex("/src/([^/]+)/kotlin/").find("/$rel")?.groupValues?.get(1).orEmpty()
    val layer: String? = pkg.split('.').firstOrNull { it in setOf("data", "domain", "presentation") }
    val feature: String? = Ctx.featureOf(rel, pkg)

    companion object {
        fun of(f: KoFileDeclaration) = SourceFile(rel(f.path), f.text, f.packagee?.name.orEmpty(), f.imports.map { Import(it.name, lineOf(it.location)) })
    }
}

/** Project facts passed by tools/quality/architecture/build.gradle.kts from tools/quality/config.json. */
object Ctx {
    val root: File = File(System.getProperty("tezca.quality.root") ?: error("tezca.quality.root is not set")).canonicalFile
    val mode: String = System.getProperty("tezca.quality.mode", "app")
    val basePackage: String = System.getProperty("tezca.quality.basePackage", "")
    val features: List<String> = System.getProperty("tezca.quality.features", "").split(',').map { it.trim() }.filter { it.isNotEmpty() }
    private val excluded: List<String> = (System.getProperty("tezca.quality.exclude")?.takeIf { it.isNotBlank() } ?: "build-logic/,buildSrc/,tools/,iosApp/")
        .split(',').map { it.trim() }.filter { it.isNotEmpty() }

    // Dot directories are never sources: CI keeps the trusted policy copy in .tezca-trusted/.
    fun inScope(rel: String) = rel.endsWith(".kt") && rel.split('/').dropLast(1).none { it.startsWith(".") } &&
        excluded.none { rel.startsWith(it) } && !rel.contains("/build/") && "/src/" in "/$rel"
    fun isProduction(rel: String): Boolean {
        val set = Regex("/src/([^/]+)/kotlin/").find("/$rel")?.groupValues?.get(1) ?: return false
        val testSet = set == "test" || set.endsWith("Test") || set.contains("Test")   // src/test is the plain JVM test set
        return !testSet && !rel.contains("core/testing/") && inScope(rel)
    }
    fun featurePackage(feature: String) =
        if (mode == "app") "$basePackage.feature.${feature.replace("-", "")}" else "$basePackage.${feature.replace("-", "")}"
    fun featureOf(rel: String, pkg: String): String? {
        if (mode == "app") Regex("^feature/([^/]+)/").find(rel)?.let { return it.groupValues[1] }
        return features.firstOrNull { pkg == featurePackage(it) || pkg.startsWith(featurePackage(it) + ".") }
    }
    fun isCorePackage(pkg: String) = pkg.startsWith("$basePackage.core.") || pkg == "$basePackage.core"
}

object Findings {
    private val all = linkedMapOf<String, List<Violation>>()
    @Synchronized fun record(ruleId: String, found: List<Violation>) { all[ruleId] = found; write() }
    @Synchronized fun write() {
        val out = File(System.getProperty("tezca.quality.findings") ?: "build/quality/architecture-findings.json")
        out.parentFile.mkdirs()
        val items = all.values.flatten().joinToString(",\n    ") { v ->
            """{"ruleId": ${json(v.ruleId)}, "path": ${json(v.path)}, "line": ${v.line ?: "null"}, "message": ${json(v.message)}}"""
        }
        val checked = all.keys.joinToString(", ") { json(it) }
        out.writeText("{\n  \"tool\": \"konsist\",\n  \"mode\": ${json(Ctx.mode)},\n  \"rulesChecked\": [$checked],\n  \"findings\": [\n    $items\n  ]\n}\n")
    }
    private fun json(s: String) = "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n") + "\""
}

fun rel(path: String): String = File(path).canonicalFile.relativeTo(Ctx.root).invariantSeparatorsPath
fun lineOf(location: String?): Int? = location?.let { Regex(""":(\d+):(\d+)$""").find(it)?.groupValues?.get(1)?.toIntOrNull() }
fun lineAt(text: String, offset: Int): Int = text.substring(0, offset.coerceAtMost(text.length)).count { it == '\n' } + 1
fun typeOf(paramText: String): String? = Regex(""":\s*([\w.]+)""").find(paramText)?.groupValues?.get(1)?.substringAfterLast('.')
fun camel(name: String) = name.split('-').mapIndexed { i, s -> if (i == 0) s else s.replaceFirstChar { it.uppercase() } }.joinToString("")
fun isPublic(text: String, name: String): Boolean {
    val header = text.substringBefore(name)
    return !Regex("""\b(internal|private|protected)\b""").containsMatchIn(header)
}

/** Keeps offsets: comment characters become spaces so line numbers stay right. */
fun stripComments(text: String): String = Regex("""//[^\n]*|/\*[\s\S]*?\*/""").replace(text) { m -> m.value.replace(Regex("[^\n]"), " ") }

fun blockAfter(text: String, openBraceIndex: Int): String {
    var depth = 0
    for (i in openBraceIndex until text.length) {
        when (text[i]) {
            '{' -> depth++
            '}' -> { depth--; if (depth == 0) return text.substring(openBraceIndex, i + 1) }
        }
    }
    return text.substring(openBraceIndex)
}
