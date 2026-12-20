#!/usr/bin/env python3
"""Install the Tezca quality validators into a Kotlin Multiplatform project (Python 3 stdlib only).

    python3 -I add_validators.py --project . --dry-run            # plan only, writes nothing
    python3 -I add_validators.py --project . [--hooks claude,codex,git] [--codeowner @team]
    python3 -I add_validators.py --project . --migrate-legacy-ci  # replace start-kmp 0.1's ci.yml (asked first)

Idempotent: a second run reports everything as identical. It never overwrites a file it didn't write
(conflicts are reported for a manual merge), edits only marked blocks of shared build files, keeps
configuration it doesn't own, and never touches secrets. Files it wrote are tracked in
tools/quality/.manifest.json so a newer plugin version can update them while user edits stay safe.

Prints a JSON report: created, updated, identical, edited, conflicts, needs_approval, manual, detected.
Exit codes: 0 ok, 2 usage error, 3 the project needs a mapping before rules can be imposed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
PROJECT_ASSETS = ASSETS / "project"
VALIDATORS_VERSION = "0.2.0"
MANIFEST = Path("tools/quality/.manifest.json")
BEGIN, END = "tezca-quality:begin", "tezca-quality:end"

CATALOG = {
    "versions": {
        "detekt": "1.23.8",
        "kover": "0.9.11",
        "konsist": "0.18.1",
        "roborazzi": "1.81.0",
        "robolectric": "4.18.1",
        "sonarqube": "7.6.0.18749",
        "mutkt": "0.6.1",
    },
    "libraries": {
        "detekt-gradlePlugin": '{ module = "io.gitlab.arturbosch.detekt:detekt-gradle-plugin", version.ref = "detekt" }',
        "detekt-formatting": '{ module = "io.gitlab.arturbosch.detekt:detekt-formatting", version.ref = "detekt" }',
        "kover-gradlePlugin": '{ module = "org.jetbrains.kotlinx:kover-gradle-plugin", version.ref = "kover" }',
        "konsist": '{ module = "com.lemonappdev:konsist", version.ref = "konsist" }',
        "roborazzi": '{ module = "io.github.takahirom.roborazzi:roborazzi", version.ref = "roborazzi" }',
        "roborazzi-compose": '{ module = "io.github.takahirom.roborazzi:roborazzi-compose", version.ref = "roborazzi" }',
        "roborazzi-junit-rule": '{ module = "io.github.takahirom.roborazzi:roborazzi-junit-rule", version.ref = "roborazzi" }',
        "robolectric": '{ module = "org.robolectric:robolectric", version.ref = "robolectric" }',
        "compose-uiTestJunit4": '{ module = "org.jetbrains.compose.ui:ui-test-junit4", version.ref = "composeMultiplatform" }',
    },
    "plugins": {
        "kotlinJvm": '{ id = "org.jetbrains.kotlin.jvm", version.ref = "kotlin" }',
        "detekt": '{ id = "io.gitlab.arturbosch.detekt", version.ref = "detekt" }',
        "kover": '{ id = "org.jetbrains.kotlinx.kover", version.ref = "kover" }',
        "roborazzi": '{ id = "io.github.takahirom.roborazzi", version.ref = "roborazzi" }',
        "sonarqube": '{ id = "org.sonarqube", version.ref = "sonarqube" }',
        "mutkt": '{ id = "io.github.rodrigotimoteo.mutkt", version.ref = "mutkt" }',
        "kmp-quality": '{ id = "kmp.quality" }',
    },
}
ROOT_PLUGINS = [
    ("kotlinJvm", "apply false"), ("detekt", "apply false"), ("kover", "apply false"),
    ("roborazzi", "apply false"), ("kmp.quality", "apply false"), ("sonarqube", "apply false"),
]
GITIGNORE = ["quality-reports/", ".tezca-trusted/"]
MUTATION_UNAVAILABLE = (
    "MutKt 0.6.1 (latest release) registers no task on Kotlin Multiplatform modules, and its unreleased 0.7.0 "
    "only supports a jvm() target, not the com.android.kotlin.multiplatform.library target these modules use. "
    "Adding a jvm() target or switching providers needs explicit approval."
)
SNAPSHOTS_UNAVAILABLE = (
    "Roborazzi on the AGP 9 KMP library host tests is wired (tezca.quality.snapshots=true) but not yet verified on the "
    "tezca-quality runner: renderer, fonts and Robolectric SDK level must be pinned and the first references approved."
)


class Report:
    def __init__(self) -> None:
        self.data: dict[str, list] = {k: [] for k in ("created", "updated", "identical", "edited", "conflicts",
                                                      "needs_approval", "manual", "notes")}
        self.detected: dict = {}

    def add(self, kind: str, item) -> None:
        self.data[kind].append(item)


# ---------------------------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------------------------
def read(p: Path) -> str:
    return p.read_text(encoding="utf-8") if p.exists() else ""


def detect(project: Path, args: argparse.Namespace) -> dict:
    cfg_file = project / ".tezca-kmp.json"
    tezca = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.exists() else None
    props = read(project / "gradle.properties")
    base = (tezca or {}).get("basePackage") or args.base_package
    if not base:
        m = re.search(r"^kmp\.basePackage=(.+)$", props, re.M)
        base = m.group(1).strip() if m else None
    settings = read(project / "settings.gradle.kts")
    includes = re.findall(r'include\(\s*"(:[^"]+)"\s*\)', settings)
    mode = (tezca or {}).get("mode") or args.mode
    if not mode:
        if any(i.startswith(":feature:") for i in includes):
            mode = "app"
        elif any("kmp.sdk" in read(project / i.strip(":").replace(":", "/") / "build.gradle.kts") for i in includes):
            mode = "sdk"
    root_module = (tezca or {}).get("rootModule") or ":shared"
    builds = "\n".join(read(p) for p in project.glob("build-logic/**/src/main/kotlin/*.kt")) + "\n" + \
        "\n".join(read(project / i.strip(":").replace(":", "/") / "build.gradle.kts") for i in includes)
    targets = {
        "android_kmp_library": "com.android.kotlin.multiplatform.library" in builds or "androidLibrary" in builds,
        "android_target_legacy": "androidTarget(" in builds,
        "jvm": bool(re.search(r"\bjvm\(", builds)),
        "ios_simulator_arm64": "iosSimulatorArm64(" in builds,
        "ios_x64": "iosX64(" in builds,
        "compose": "org.jetbrains.compose" in builds or "kmp.compose" in builds,
    }
    catalog = read(project / "gradle/libs.versions.toml")
    existing_tools = {name: (name in catalog or name in builds) for name in ("detekt", "ktlint", "kover", "jacoco", "konsist", "roborazzi", "sonarqube", "spotless")}
    workflows = sorted(p.name for p in (project / ".github/workflows").glob("*.y*ml"))
    remote = git(project, "remote", "get-url", "origin") or ""
    repo_name = re.sub(r"\.git$", "", remote.rstrip("/").split("/")[-1]) if remote else project.name
    return {
        "tezcaProject": tezca is not None,
        "mode": mode,
        "basePackage": base,
        "rootModule": root_module,
        "sdkName": (tezca or {}).get("sdkName"),
        "features": (tezca or {}).get("features", []),
        "includes": includes,
        "targets": targets,
        "existingTools": existing_tools,
        "workflows": workflows,
        "repoName": repo_name,
        "hasGradleWrapper": (project / "gradlew").exists(),
        "hasBuildLogic": (project / "build-logic/convention/build.gradle.kts").exists(),
        "hooksPath": git(project, "config", "--get", "core.hooksPath"),
        "packageSwift": (project / "Package.swift").exists(),
    }


def git(project: Path, *args: str) -> str | None:
    try:
        p = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def needs_mapping(d: dict) -> list[str]:
    missing = []
    if d["mode"] not in ("app", "sdk"):
        missing.append("--mode app|sdk (no .tezca-kmp.json, no :feature:* modules and no kmp.sdk module found)")
    if not d["basePackage"]:
        missing.append("--base-package (no .tezca-kmp.json and no kmp.basePackage in gradle.properties)")
    if not d["includes"]:
        missing.append("settings.gradle.kts with include(...) entries")
    return missing


# ---------------------------------------------------------------------------------------------
# Configuration generated for this project
# ---------------------------------------------------------------------------------------------
def platforms(d: dict) -> dict:
    t = d["targets"]
    linux_tests = []
    if t["android_kmp_library"]:
        linux_tests.append("testAndroidHostTest")
    elif t["android_target_legacy"]:
        linux_tests.append("testDebugUnitTest")
    if t["jvm"]:
        linux_tests.append("jvmTest")
    apple_tests = ["iosSimulatorArm64Test"] if t["ios_simulator_arm64"] else (["iosX64Test"] if t["ios_x64"] else [])
    apple_build: list[str] = []
    if apple_tests:
        if d["mode"] == "app":
            apple_build = [f"{d['rootModule']}:linkDebugFrameworkIosSimulatorArm64"]
        elif d.get("sdkName"):
            apple_build = [f"{d['rootModule']}:assemble{d['sdkName']}DebugXCFramework"]
    return {"linux": {"testTasks": linux_tests}, "apple": {"testTasks": apple_tests, "buildTasks": apple_build}}


def quality_config(d: dict, args: argparse.Namespace) -> dict:
    app = d["mode"] == "app"
    slug = re.sub(r"[^a-z0-9]+", "-", d["repoName"].lower()).strip("-")
    return {
        "schemaVersion": 1,
        "validatorsVersion": VALIDATORS_VERSION,
        "mode": d["mode"],
        "profile": "mobile" if app else "sdk",
        "basePackage": d["basePackage"],
        "baseRef": args.base_ref,
        "architectureModule": ":quality-architecture",
        "architectureExclude": ["build-logic/", "buildSrc/", "tools/", "iosApp/"],
        "versions": dict(CATALOG["versions"]),
        # org.gradle.jvmargs and the Kotlin compiler are capped on the command line (GRADLE_OPTS only sizes the client).
        "gradle": {"maxWorkers": 2, "jvmArgs": "-Xmx3g", "kotlinCompilerStrategy": "in-process", "kotlinDaemonJvmArgs": "-Xmx1536m"},
        "defaultTimeoutSeconds": 1800,
        "platforms": platforms(d),
        "checks": {
            "lint": {"required": True, "timeoutSeconds": 900},
            "architecture": {"required": True, "timeoutSeconds": 900},
            "dependencies": {"required": True},
            "policy": {"required": True},
            "test": {"required": True, "timeoutSeconds": 2700},
            "coverage": {"required": True, "diffMinPercent": 70 if app else 90, "globalMinPercent": None,
                         "scope": "changed executable JVM lines vs the merge base", "timeoutSeconds": 2700},
            "mutation": {"required": False, "enforce": False, "provider": "mutkt", "minScore": 60 if app else 70,
                         "formula": "killed/(killed+survived+noCoverage)", "modules": [], "runOn": "weekly",
                         "incremental": False, "unavailableReason": MUTATION_UNAVAILABLE, "timeoutSeconds": 5400},
            "snapshots": {"required": False, "enabled": False, "tool": "roborazzi", "unavailableReason": SNAPSHOTS_UNAVAILABLE,
                          "pinned": {"os": "linux-x64 (tezca-quality runner)", "renderer": "Robolectric native graphics",
                                     "locale": "en-US", "fontScale": 1.0}, "timeoutSeconds": 1800},
        },
        "sonar": {"projectKey": f"tezca_{slug}", "qualityGate": "Tezca Mobile" if app else "Tezca SDK",
                  "qualityProfile": "Tezca Kotlin", "gateTimeoutSeconds": 600, "prAnalysis": False},
        "hooks": {"stopTimeoutSeconds": 1500, "maxAutoFixRounds": 2, "installed": []},
        "protectedPaths": [
            "quality", "tools/quality/**", ".github/workflows/**", ".github/CODEOWNERS", ".github/dependabot.yml",
            "build-logic/convention/src/main/kotlin/KmpQualityConventionPlugin.kt", ".claude/settings.json",
            ".codex/hooks.json",
        ],
        # Build files that stay editable, except for the block that wires the gates in (KMP-POL-004).
        "protectedBlocks": ["build.gradle.kts", "settings.gradle.kts", "build-logic/convention/build.gradle.kts"],
    }


# ---------------------------------------------------------------------------------------------
# Writing files safely
# ---------------------------------------------------------------------------------------------
def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Writer:
    def __init__(self, project: Path, report: Report, dry_run: bool):
        self.project, self.report, self.dry_run = project, report, dry_run
        mf = project / MANIFEST
        self.manifest: dict = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {"files": {}}
        self.manifest.setdefault("files", {})

    def managed_file(self, rel: str, content: str, executable: bool = False) -> None:
        target = self.project / rel
        if target.exists():
            current = target.read_text(encoding="utf-8")
            if current == content:
                self.report.add("identical", rel)
                self.manifest["files"][rel] = sha(content)
                return
            if self.manifest["files"].get(rel) == sha(current):
                self._write(target, content, executable)
                self.report.add("updated", rel)
                self.manifest["files"][rel] = sha(content)
                return
            self.report.add("conflicts", {"path": rel, "reason": "exists with content add-validators didn't write; merge by hand",
                                          "proposed": content if len(content) < 4000 else None})
            return
        self._write(target, content, executable)
        self.report.add("created", rel)
        self.manifest["files"][rel] = sha(content)

    def edit(self, rel: str, new_text: str, what: str) -> None:
        target = self.project / rel
        old = read(target)
        if old == new_text:
            self.report.add("identical", f"{rel} ({what})")
            return
        self._write(target, new_text, False)
        self.report.add("edited", f"{rel}: {what}")

    def _write(self, target: Path, content: str, executable: bool) -> None:
        if self.dry_run:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if executable:
            target.chmod(0o755)

    def save_manifest(self) -> None:
        self.manifest["validatorsVersion"] = VALIDATORS_VERSION
        text = json.dumps(self.manifest, indent=2, sort_keys=True) + "\n"
        target = self.project / MANIFEST
        if read(target) != text and not self.dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")


def render(text: str, values: dict[str, str]) -> str:
    for k in sorted(values, key=len, reverse=True):
        text = text.replace(k, values[k])
    return text


def cron_for(name: str) -> tuple[int, int]:
    """Sunday 08:00-09:59 UTC (02:00-03:59 CDMX), spread by repository so audits don't overlap."""
    n = int(hashlib.sha256(name.encode()).hexdigest(), 16)
    slot = n % 12            # 12 slots of 10 minutes
    return (slot % 6) * 10, 8 + slot // 6


# ---------------------------------------------------------------------------------------------
# Edits of shared build files (marked blocks only)
# ---------------------------------------------------------------------------------------------
def toml_add(text: str, section: str, entries: dict[str, str], report: Report) -> str:
    header = f"[{section}]"
    if header not in text:
        text = text.rstrip("\n") + f"\n\n{header}\n"
    start = text.index(header) + len(header)
    nxt = re.search(r"^\[", text[start:], re.M)
    end = start + nxt.start() if nxt else len(text)
    block = text[start:end]
    missing = []
    for key, value in entries.items():
        m = re.search(rf"^{re.escape(key)}\s*=\s*(.+)$", block, re.M)
        if m:
            if section == "versions" and m.group(1).strip().strip('"') != value:
                report.add("notes", f"libs.versions.toml keeps {key} = {m.group(1).strip()} (validators pin \"{value}\"; check compatibility)")
            continue
        missing.append(f'{key} = "{value}"' if section == "versions" else f"{key} = {value}")
    if not missing:
        return text
    insert = block.rstrip("\n") + "\n# tezca-quality (add-validators)\n" + "\n".join(missing) + "\n\n"
    return text[:start] + insert + text[end:].lstrip("\n")


def edit_catalog(w: Writer, report: Report) -> None:
    rel = "gradle/libs.versions.toml"
    text = read(w.project / rel)
    if not text:
        report.add("manual", "gradle/libs.versions.toml not found: add the validators' versions/libraries/plugins by hand (see references/gradle-wiring.md)")
        return
    new = text
    for section in ("versions", "libraries", "plugins"):
        entries = dict(CATALOG[section])
        for key, value in list(entries.items()):
            ref = re.search(r'version\.ref = "([^"]+)"', value)
            if ref and ref.group(1) not in CATALOG["versions"] and not re.search(rf'^{re.escape(ref.group(1))}\s*=', text, re.M):
                # e.g. compose-uiTestJunit4 needs composeMultiplatform; an unresolved version.ref breaks the catalog.
                report.add("notes", f"libs.versions.toml: skipped {key} because version '{ref.group(1)}' is not declared")
                entries.pop(key)
        new = toml_add(new, section, entries, report)
    w.edit(rel, new, "quality tool versions, libraries and plugins")


def edit_root_build(w: Writer, d: dict, cfg: dict, report: Report) -> None:
    rel = "build.gradle.kts"
    text = read(w.project / rel)
    if not text or "plugins {" not in text:
        report.add("manual", "root build.gradle.kts has no plugins {} block: add the validators' plugins and the tezca-quality block by hand")
        return
    lines = []
    for alias, suffix in ROOT_PLUGINS:
        accessor = "libs.plugins." + alias.replace("-", ".")
        if accessor in text:
            continue
        lines.append(f"    alias({accessor}) {suffix}".rstrip())
    if lines:
        text = text.replace("plugins {\n", "plugins {\n    // tezca-quality (add-validators)\n" + "\n".join(lines) + "\n", 1)
    block = f"""// {BEGIN} (managed by add-validators; protected. Quality gates for every KMP module.)
subprojects {{
    pluginManager.withPlugin("org.jetbrains.kotlin.multiplatform") {{
        pluginManager.apply("kmp.quality")
    }}
}}

// Sonar runs only through `./quality sonar` (-Ptezca.sonar=true): the scanner needs Java 21 and the network.
if (providers.gradleProperty("tezca.sonar").orNull == "true") {{
    apply(plugin = "org.sonarqube")
    configure<org.sonarqube.gradle.SonarExtension> {{
        properties {{
            property("sonar.projectKey", "{cfg['sonar']['projectKey']}")
            property("sonar.projectName", "{d['repoName']}")
            property("sonar.qualitygate.wait", "true")
            property("sonar.qualitygate.timeout", "{cfg['sonar']['gateTimeoutSeconds']}")
            property("sonar.coverage.jacoco.xmlReportPaths", "**/build/reports/kover/report.xml")
            property("sonar.kotlin.detekt.reportPaths", "**/build/reports/detekt/detekt.xml")
            property("sonar.exclusions", "**/build/**,tools/quality/**,**/generated/**")
        }}
    }}
}}
// {END}
"""
    text = replace_block(text, block)
    w.edit(rel, text, "validators plugins + tezca-quality block (kmp.quality on KMP modules, Sonar settings)")


def replace_block(text: str, block: str) -> str:
    pattern = re.compile(rf"// {re.escape(BEGIN)}.*?// {re.escape(END)}\n?", re.S)
    if pattern.search(text):
        return pattern.sub(block.replace("\\", "\\\\"), text)
    return text.rstrip("\n") + "\n\n" + block


def edit_settings(w: Writer, report: Report) -> None:
    rel = "settings.gradle.kts"
    text = read(w.project / rel)
    if not text:
        report.add("manual", "settings.gradle.kts not found")
        return
    block = f"""// {BEGIN} (managed by add-validators; protected)
include(":quality-architecture")
project(":quality-architecture").projectDir = file("tools/quality/architecture")
// {END}
"""
    w.edit(rel, replace_block(text, block), "include the :quality-architecture Konsist module")


def edit_build_logic(w: Writer, report: Report) -> None:
    rel = "build-logic/convention/build.gradle.kts"
    text = read(w.project / rel)
    if not text:
        report.add("manual", "build-logic/convention/build.gradle.kts not found: this project has no Tezca convention plugins. "
                             "Register KmpQualityConventionPlugin in your build logic by hand (references/gradle-wiring.md).")
        return
    new = text
    if "libs.detekt.gradlePlugin" not in new:
        new, n = re.subn(r"(\ndependencies\s*\{\n)", r"\1    compileOnly(libs.detekt.gradlePlugin) // tezca-quality\n    compileOnly(libs.kover.gradlePlugin) // tezca-quality\n", new, count=1)
        if not n:
            report.add("manual", f"{rel}: add compileOnly(libs.detekt.gradlePlugin) and compileOnly(libs.kover.gradlePlugin)")
    if '"kmp.quality"' not in new:
        new, n = re.subn(r"(gradlePlugin\s*\{\s*\n\s*plugins\s*\{\n)",
                         r'\1        register("kmpQuality") { // tezca-quality\n            id = "kmp.quality"\n            implementationClass = "KmpQualityConventionPlugin"\n        }\n',
                         new, count=1)
        if not n:
            report.add("manual", f'{rel}: register the plugin id "kmp.quality" -> KmpQualityConventionPlugin')
    w.edit(rel, new, "register kmp.quality and its compileOnly plugin dependencies")


def edit_lines_file(w: Writer, rel: str, wanted: list[str], what: str) -> None:
    text = read(w.project / rel)
    have = set(text.splitlines())
    missing = [l for l in wanted if l not in have]
    if not missing:
        w.report.add("identical", f"{rel} ({what})")
        return
    new = text.rstrip("\n") + ("\n\n" if text.strip() else "") + "# tezca-quality (add-validators)\n" + "\n".join(missing) + "\n"
    w.edit(rel, new, what)


def edit_tezca_json(w: Writer, d: dict, hooks: list[str]) -> None:
    rel = ".tezca-kmp.json"
    path = w.project / rel
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    wanted = {"version": VALIDATORS_VERSION, "config": "tools/quality/config.json", "hooks": hooks}
    if data.get("quality") == wanted:
        w.report.add("identical", f"{rel} (quality)")
        return
    data["quality"] = wanted
    w.edit(rel, json.dumps(data, indent=2) + "\n", "record the validators version and hooks")


def edit_agents_doc(w: Writer, d: dict) -> None:
    block = f"""<!-- {BEGIN} (managed by add-validators) -->
## Quality gates (Tezca validators)
- Rules: `tools/quality/rules.json` (KMP-ARCH-xxx and friends). `./quality explain <ID>` explains one.
- While you work: `./quality quick`. Before you say a change is done: `./quality check` must pass.
- Fix code and tests, never the policy: `tools/quality/**`, `detekt.yml`, baselines, thresholds, workflows,
  CODEOWNERS and new `@Suppress`/`@Ignore` need a human. At most two automatic fix rounds, then report.
- CI (`./quality ci`) is the final barrier: local hooks can be skipped, CI can't.
<!-- {END} -->
"""
    for rel in ("AGENTS.md", "CLAUDE.md"):
        path = w.project / rel
        if rel == "CLAUDE.md" and not path.exists():
            continue
        text = read(path)
        pattern = re.compile(rf"<!-- {re.escape(BEGIN)}.*?<!-- {re.escape(END)} -->\n?", re.S)
        new = pattern.sub(block, text) if pattern.search(text) else (text.rstrip("\n") + ("\n\n" if text else "") + block)
        w.edit(rel, new, "quality instructions for agents")


# ---------------------------------------------------------------------------------------------
# Hooks (explicit opt-in)
# ---------------------------------------------------------------------------------------------
def merge_hook_json(w: Writer, rel: str, entries: dict[str, dict], what: str) -> None:
    path = w.project / rel
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except json.JSONDecodeError:
        w.report.add("manual", f"{rel} is not valid JSON: add the quality hooks by hand (references/hooks.md)")
        return
    hooks = data.setdefault("hooks", {})
    changed = False
    for event, entry in entries.items():
        groups = hooks.setdefault(event, [])
        if any("quality hook" in h.get("command", "") for g in groups for h in g.get("hooks", [])):
            continue
        groups.append(entry)
        changed = True
    if changed:
        w.edit(rel, json.dumps(data, indent=2) + "\n", what)
    else:
        w.report.add("identical", f"{rel} ({what})")


def install_hooks(w: Writer, d: dict, hooks: list[str]) -> None:
    if "claude" in hooks:
        cmd = '"$CLAUDE_PROJECT_DIR"/quality hook'
        merge_hook_json(w, ".claude/settings.json", {
            "SessionStart": {"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": f"{cmd} session-start", "timeout": 30}]},
            "Stop": {"hooks": [{"type": "command", "command": f"{cmd} stop --agent claude", "timeout": 1800}]},
            "PreToolUse": {"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": f"{cmd} pre-tool", "timeout": 15}]},
        }, "Claude Code hooks: SessionStart context, Stop runs ./quality check, PreToolUse guards policy files")
    if "codex" in hooks:
        cmd = '"$(git rev-parse --show-toplevel)"/quality hook'
        merge_hook_json(w, ".codex/hooks.json", {
            "SessionStart": {"hooks": [{"type": "command", "command": f"{cmd} session-start", "timeout": 30}]},
            "Stop": {"hooks": [{"type": "command", "command": f"{cmd} stop --agent codex", "timeout": 1800}]},
            "PreToolUse": {"matcher": "apply_patch|Edit|Write", "hooks": [{"type": "command", "command": f"{cmd} pre-tool", "timeout": 15}]},
        }, "Codex hooks (each developer reviews and trusts them in Codex)")
        w.report.add("manual", "Codex asks every developer to review and trust .codex/hooks.json once; nothing runs before that.")
    if "git" in hooks:
        install_git_hooks(w, d)


GIT_HOOK = """#!/bin/sh
# tezca-quality {name} hook (add-validators). Local first, CI enforced: CI repeats every check.
ROOT="$(git rev-parse --show-toplevel)"
HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
INPUT="$(cat)"
if [ -x "$HOOK_DIR/{name}.tezca-chained" ]; then
  printf '%s\\n' "$INPUT" | "$HOOK_DIR/{name}.tezca-chained" "$@" || exit $?
fi
printf '%s\\n' "$INPUT" | "$ROOT/quality" hook {command}
"""


def install_git_hooks(w: Writer, d: dict) -> None:
    if d.get("hooksPath"):
        w.report.add("manual", f"core.hooksPath is set to {d['hooksPath']}: add `./quality hook git-pre-commit` and "
                               "`./quality hook git-pre-push` to those hooks yourself (add-validators doesn't change hooksPath).")
        return
    hooks_dir_rel = git(w.project, "rev-parse", "--git-path", "hooks")
    if not hooks_dir_rel:
        w.report.add("manual", "not a git repository: git hooks not installed")
        return
    hooks_dir = (w.project / hooks_dir_rel).resolve()
    for name, command in (("pre-commit", "git-pre-commit"), ("pre-push", "git-pre-push")):
        target = hooks_dir / name
        content = GIT_HOOK.format(name=name, command=command)
        if target.exists():
            current = target.read_text(encoding="utf-8", errors="replace")
            if current == content:
                w.report.add("identical", f"git hook {name}")
                continue
            if "tezca-quality" not in current:
                chained = hooks_dir / f"{name}.tezca-chained"
                if not w.dry_run:
                    shutil.move(str(target), str(chained))
                w.report.add("edited", f"git hook {name}: existing hook kept as {name}.tezca-chained and run first")
        if not w.dry_run:
            hooks_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            target.chmod(0o755)
        w.report.add("created", f"git hook {name} ({hooks_dir_rel}/{name})")


# ---------------------------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------------------------
def legacy_ci(d: dict) -> list[str]:
    values = {"__SDK_MODULE__": d["rootModule"].strip(":"), "__SDK_NAME__": d.get("sdkName") or ""}
    return [render(read(p), values) for p in (ASSETS / "legacy").glob("ci-*.yml")]


def install_workflows(w: Writer, d: dict, args: argparse.Namespace) -> None:
    has_apple = bool(platforms(d)["apple"]["testTasks"])
    minute, hour = cron_for(d["repoName"])
    values = {
        "__APPLE_JOB_CONDITION__": "vars.TEZCA_APPLE_RUNNER == 'enabled'" if has_apple else "false",
        "__HAS_APPLE__": "true" if has_apple else "false",
        "__CRON_MINUTE__": str(minute), "__CRON_HOUR__": str(hour),
        "__SWIFT_ECOSYSTEM__": ('  - package-ecosystem: swift\n    directory: "/"\n    schedule:\n      interval: weekly\n'
                                if d.get("packageSwift") else ""),
    }
    for name in ("ci.yml", "weekly.yml"):
        rel = f".github/workflows/{name}"
        content = render(read(PROJECT_ASSETS / rel), values)
        target = w.project / rel
        if name == "ci.yml" and target.exists() and rel not in w.manifest["files"]:
            current = target.read_text(encoding="utf-8")
            if current != content and any(norm(current) == norm(l) for l in legacy_ci(d)):
                if args.migrate_legacy_ci:
                    w._write(target, content, False)
                    w.manifest["files"][rel] = sha(content)
                    w.report.add("updated", f"{rel} (start-kmp 0.1 CI replaced by the validators CI, as approved)")
                else:
                    w.report.add("needs_approval", {"path": rel, "reason": "this is start-kmp 0.1's GitHub-hosted CI; the validators CI runs on the "
                                                                    "tezca-quality runner. Re-run with --migrate-legacy-ci once the user approves."})
                continue
        w.managed_file(rel, content)
    dep = render(read(PROJECT_ASSETS / ".github/dependabot.yml"), values).replace("\n\n", "\n").rstrip("\n") + "\n"
    w.managed_file(".github/dependabot.yml", dep)
    for wf in ("dev.yml", "release.yml"):
        text = read(w.project / ".github/workflows" / wf)
        if text and "Quality gate" not in text:
            w.report.add("manual", f".github/workflows/{wf}: add the verify-quality job (references/release-gate.md) so it only ships "
                                   "commits whose Quality gate passed (release: only commits on main).")
    if args.codeowner:
        owners = " ".join(args.codeowner)
        content = (f"# Quality policy owners (managed by add-validators). CODEOWNERS only blocks with branch protection or a\n"
                   f"# ruleset that requires code owner review; see tools/quality/README.md.\n"
                   + "".join(f"/{p.replace('**', '')} {owners}\n".replace("//", "/") for p in [
                       "quality", "tools/quality/", ".github/", ".claude/", ".codex/",
                       "build-logic/convention/src/main/kotlin/KmpQualityConventionPlugin.kt", "gradle/libs.versions.toml",
                       # Files that wire the gates into the build (policy also checks their tezca-quality block).
                       "build.gradle.kts", "settings.gradle.kts", "gradle.properties", ".tezca-kmp.json",
                       "build-logic/convention/build.gradle.kts"]))
        w.managed_file(".github/CODEOWNERS", content)
    else:
        w.report.add("manual", "No --codeowner given: create .github/CODEOWNERS for the quality policy paths (ask who reviews policy changes).")


def norm(text: str) -> str:
    return "\n".join(l.rstrip() for l in text.strip().splitlines())


# ---------------------------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", type=Path, default=Path("."))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--mode", choices=["app", "sdk"], help="only for projects without .tezca-kmp.json")
    parser.add_argument("--base-package", help="only for projects without .tezca-kmp.json")
    parser.add_argument("--base-ref", default="origin/main")
    parser.add_argument("--hooks", default="", help="comma separated: claude,codex,git (explicit opt-in)")
    parser.add_argument("--codeowner", action="append", help="@user or @org/team that owns the quality policy (repeatable)")
    parser.add_argument("--migrate-legacy-ci", action="store_true", help="replace start-kmp 0.1's ci.yml (only after the user approves)")
    args = parser.parse_args()

    project = args.project.expanduser().resolve()
    if not project.is_dir():
        parser.error(f"--project {project} is not a directory")
    report = Report()
    d = detect(project, args)
    report.detected = d
    missing = needs_mapping(d)
    if missing:
        print(json.dumps({"status": "needs_mapping", "missing": missing, "detected": d}, indent=2))
        return 3
    if not d["tezcaProject"]:
        report.add("notes", "No .tezca-kmp.json: the mapping was inferred or given on the command line; confirm it with the user.")
    hooks = [h for h in (x.strip() for x in args.hooks.split(",")) if h]
    for h in hooks:
        if h not in ("claude", "codex", "git"):
            parser.error(f"unknown hook {h}")

    w = Writer(project, report, args.dry_run)
    cfg = quality_config(d, args)
    existing_cfg = project / "tools/quality/config.json"
    if existing_cfg.exists():
        # Keep approved policy (thresholds, enforce flags, eligible modules) from an earlier install.
        old = json.loads(existing_cfg.read_text(encoding="utf-8"))
        for key in ("checks", "sonar", "protectedPaths", "protectedBlocks", "gradle", "baseRef"):
            if key in old:
                cfg[key] = old[key]
        cfg["hooks"] = {**cfg["hooks"], **old.get("hooks", {})}
    cfg["hooks"]["installed"] = sorted(set(cfg["hooks"].get("installed", [])) | set(hooks))
    config_text = json.dumps(cfg, indent=2) + "\n"
    if existing_cfg.exists():
        # Merged with the approved policy above, so rewriting it never loses a human decision.
        w.edit("tools/quality/config.json", config_text, "merge validators config with the approved policy")
        w.manifest["files"]["tools/quality/config.json"] = sha(config_text)
    else:
        w.managed_file("tools/quality/config.json", config_text)

    for src in sorted(p for p in PROJECT_ASSETS.rglob("*") if p.is_file()):
        rel = src.relative_to(PROJECT_ASSETS).as_posix()
        if rel.startswith(".github/") or "/build/" in rel or rel.endswith(".pyc"):
            continue
        if rel.startswith("build-logic/") and not d["hasBuildLogic"]:
            report.add("manual", f"{rel}: no build-logic in this project; wire the plugin by hand (references/gradle-wiring.md)")
            continue
        w.managed_file(rel, src.read_text(encoding="utf-8"), executable=bool(src.stat().st_mode & 0o111))

    install_workflows(w, d, args)
    edit_catalog(w, report)
    edit_root_build(w, d, cfg, report)
    edit_settings(w, report)
    if d["hasBuildLogic"]:
        edit_build_logic(w, report)
    edit_lines_file(w, ".gitignore", GITIGNORE, "ignore quality reports and the CI trusted checkout")
    edit_tezca_json(w, d, cfg["hooks"]["installed"])
    edit_agents_doc(w, d)
    install_hooks(w, d, hooks)
    w.save_manifest()

    report.add("manual", "Run `./quality check` once to measure the baseline before CI blocks; for an existing codebase, "
                         "`./quality baseline` records today's findings (commit it in its own reviewed PR).")
    report.add("manual", "Repository setup (tools/quality/README.md): runner labels, SONAR_TOKEN secret + SONAR_HOST_URL variable, "
                         "required check 'Quality gate', ruleset with code owner review, label quality-policy-approved.")
    changed = any(report.data[k] for k in ("created", "updated", "edited"))
    print(json.dumps({"status": "ok", "dry_run": args.dry_run, "changed": changed, **report.data, "detected": d}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
