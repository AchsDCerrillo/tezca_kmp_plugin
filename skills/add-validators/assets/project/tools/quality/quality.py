#!/usr/bin/env python3
"""Tezca quality engine for Kotlin Multiplatform projects (Python 3.10+ standard library only).

Run it through the `./quality` wrapper at the project root:

    ./quality help                      list commands
    ./quality quick [--staged]          lint + format (detekt/ktlint), architecture, dependencies, policy
    ./quality architecture              Konsist rules (KMP-ARCH-xxx)
    ./quality test [--platform P]       unit tests (linux: JVM host tests, apple: iOS simulator tests)
    ./quality coverage                  Kover XML + coverage of changed lines against the merge base
    ./quality mutation                  MutKt mutation testing (where the provider supports the module)
    ./quality snapshots [--record]      Roborazzi verify (app mode); N/A in SDK mode
    ./quality dependencies              version catalog, pinned actions and Dependabot config
    ./quality policy                    changes to protected quality files, new suppressions, deleted tests
    ./quality check                     everything a commit needs locally (no Sonar, no network to the homelab)
    ./quality ci --platform linux|apple the CI pipeline for one runner; never fixes code
    ./quality weekly --platform ...     full suites, global coverage, full mutation and snapshots
    ./quality sonar                     Gradle Sonar analysis + wait for the quality gate (main/weekly only)
    ./quality baseline                  record today's findings so new rules only block new code
    ./quality explain KMP-ARCH-002      what a rule means and how to fix it
    ./quality hook <name>               entry points for agent and Git hooks

Every command writes JSON reports to quality-reports/ (ignored by Git) and exits 0 when all required
checks pass, 1 when a required check fails or is UNAVAILABLE, and 2 on a usage error.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

VERSION = "0.2.0"
SCHEMA_VERSION = 1
PASS, FAIL, NA, UNAVAILABLE = "PASS", "FAIL", "NOT_APPLICABLE", "UNAVAILABLE"
REPORT_DIR = "quality-reports"
TOOLS_DIR = Path("tools/quality")

SECRET_PATTERNS = [
    re.compile(r"(squ|sqp|sqa)_[A-Za-z0-9]{20,}"),                 # SonarQube tokens
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),                      # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*)[^\s\"']+"),
]


def redact(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(lambda m: m.group(1) + "***", text)
        else:
            text = pattern.sub("***", text)
    return text


# ---------------------------------------------------------------------------------------------
# Data model: one Finding per problem, one CheckResult per check, one summary per command.
# ---------------------------------------------------------------------------------------------
@dataclass
class Finding:
    ruleId: str
    message: str
    path: str | None = None
    line: int | None = None
    evidence: str | None = None
    baselined: bool = False

    def key(self) -> str:
        return f"{self.ruleId}|{self.path or ''}|{self.message}"


@dataclass
class CheckResult:
    check: str
    status: str
    required: bool
    tool: str = ""
    toolVersion: str = ""
    scope: str = "full"
    durationMs: int = 0
    findings: list[Finding] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def blocking(self) -> bool:
        return self.required and self.status in (FAIL, UNAVAILABLE)


class Context:
    def __init__(self, root: Path, args: argparse.Namespace):
        self.root = root
        self.args = args
        self.config = json.loads((root / TOOLS_DIR / "config.json").read_text(encoding="utf-8"))
        self.rules = json.loads((root / TOOLS_DIR / "rules.json").read_text(encoding="utf-8"))
        self.reports = root / REPORT_DIR
        self.reports.mkdir(exist_ok=True)
        (self.reports / "logs").mkdir(exist_ok=True)
        self.started = time.time()
        self.platform = getattr(args, "platform", None) or ("apple" if sys.platform == "darwin" and getattr(args, "apple", False) else "linux")
        self.commit = git(root, "rev-parse", "HEAD") or "UNCOMMITTED"
        self.base, self.base_note = resolve_base(root, self.config, getattr(args, "base", None))
        self.scope = scope_name(args)
        self._changed: list[str] | None = None
        self.ci = os.environ.get("TEZCA_QUALITY_CI") == "true" or os.environ.get("CI") == "true"

    # What `git diff` compares for this run. CI compares commits (base...HEAD); a local run compares the
    # base with the working tree in one diff, so committed and uncommitted changes share working-tree line
    # numbers (the ones Kover measures). None means there is nothing to diff against.
    def diff_spec(self) -> list[str] | None:
        a = self.args
        if getattr(a, "staged", False):
            return ["--cached"]
        if getattr(a, "range", None):
            return [a.range]
        if self.ci:
            return [f"{self.base}...HEAD"] if self.base else None
        return [self.base] if self.base else ["HEAD"]

    def includes_untracked(self) -> bool:
        a = self.args
        return not self.ci and not getattr(a, "staged", False) and not getattr(a, "range", None)

    def untracked(self) -> list[str]:
        return lines(git(self.root, "ls-files", "--others", "--exclude-standard")) if self.includes_untracked() else []

    # Files changed in the scope of this run (relative paths, POSIX separators).
    def changed_files(self) -> list[str]:
        if self._changed is not None:
            return self._changed
        files: set[str] = set(self.untracked())
        spec = self.diff_spec()
        if spec is not None:
            files.update(lines(git(self.root, "diff", "-M", "--name-only", "--diff-filter=ACMRD", *spec)))
        self._changed = sorted(f for f in files if f)
        return self._changed

    def deleted_files(self) -> list[str]:
        """Really deleted files: a rename (even with edits, like a moved test) is not a deletion."""
        spec = self.diff_spec()
        if spec is None:
            return []
        out = git(self.root, "diff", "-M", "--name-status", "--diff-filter=D", *spec)
        return [line.split("\t", 1)[1] for line in lines(out) if "\t" in line]

    def diff_text(self, unified: int = 0) -> str:
        spec = self.diff_spec()
        out = (git(self.root, "diff", "-M", f"-U{unified}", *spec) or "") if spec is not None else ""
        for path in self.untracked():
            # New files that were never `git add`ed: git diff ignores them, and --no-index exits 1 on a difference.
            rc, text = git_raw(self.root, "diff", "--no-index", f"-U{unified}", "--", "/dev/null", path)
            if rc in (0, 1) and text:
                out += ("" if out.endswith("\n") or not out else "\n") + text
        return out

    def check_config(self, name: str) -> dict:
        return self.config.get("checks", {}).get(name, {})

    def required(self, name: str) -> bool:
        """A check missing from config.json is required: an unknown name must never turn UNAVAILABLE into a pass."""
        checks = self.config.get("checks", {})
        if name not in checks:
            return True
        return bool(checks[name].get("required", False))

    def timeout(self, name: str) -> int:
        return int(self.check_config(name).get("timeoutSeconds", self.config.get("defaultTimeoutSeconds", 1800)))


def lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def git(root: Path, *args: str) -> str | None:
    """stdout of a git command, or None when it fails (an empty string means success without output)."""
    rc, out = git_raw(root, *args)
    return out.strip() if rc == 0 else None


def git_raw(root: Path, *args: str) -> tuple[int | None, str]:
    """Return code and untouched stdout (no strip: porcelain output starts with significant spaces)."""
    try:
        proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return proc.returncode, proc.stdout


def hidden(rel_path: str) -> bool:
    """Dot directories (.tezca-trusted, .gradle, .git) are never project sources."""
    return any(part.startswith(".") for part in rel_path.split("/")[:-1])


def resolve_base(root: Path, config: dict, explicit: str | None) -> tuple[str | None, str]:
    """The merge base the diff-based checks compare against. None means "no reliable base"."""
    candidates = [explicit, os.environ.get("TEZCA_QUALITY_BASE")]
    for ref in [c for c in candidates if c]:
        sha = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if sha:
            mb = git(root, "merge-base", sha, "HEAD")
            return (mb or sha), f"base from {ref}"
        return None, f"base {ref} is not available in this clone (fetch more history)"
    for ref in [config.get("baseRef", "origin/main"), "origin/main", "main"]:
        sha = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if sha:
            mb = git(root, "merge-base", sha, "HEAD")
            if mb:
                return mb, f"merge-base with {ref}"
    return None, "no reliable base found: diff-scoped checks fall back to whole modules"


def scope_name(args: argparse.Namespace) -> str:
    if getattr(args, "staged", False):
        return "staged"
    if getattr(args, "range", None):
        return f"range {args.range}"
    if getattr(args, "full", False):
        return "full"
    return "changed"


# ---------------------------------------------------------------------------------------------
# Running tools
# ---------------------------------------------------------------------------------------------
class ToolMissing(Exception):
    pass


def run_tool(ctx: Context, name: str, cmd: list[str], timeout: int, env: dict | None = None) -> tuple[int | None, str]:
    """Runs a command, tees a redacted log to quality-reports/logs/<name>.log. rc None = timed out."""
    log = ctx.reports / "logs" / f"{name}.log"
    merged_env = {**os.environ, **(env or {})}
    try:
        proc = subprocess.run(cmd, cwd=ctx.root, capture_output=True, text=True, timeout=timeout, env=merged_env)
        output = (proc.stdout or "") + (proc.stderr or "")
        rc: int | None = proc.returncode
    except FileNotFoundError as exc:
        raise ToolMissing(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        output, rc = out + err + f"\n[quality] timed out after {timeout}s\n", None
    log.write_text(redact(" ".join(cmd) + "\n\n" + output), encoding="utf-8")
    return rc, output


def gradle(ctx: Context, name: str, tasks: list[str], timeout: int, extra: list[str] | None = None) -> tuple[int | None, str]:
    wrapper = ctx.root / ("gradlew.bat" if os.name == "nt" else "gradlew")
    if not wrapper.exists():
        raise ToolMissing("gradlew not found at the project root")
    g = ctx.config.get("gradle", {})
    cmd = [str(wrapper), "--console=plain", "--continue", f"--max-workers={g.get('maxWorkers', 2)}"]
    if ctx.ci:
        cmd.append("--no-daemon")
    cmd += [*memory_args(ctx), *(extra or []), *tasks]
    return run_tool(ctx, name, cmd, timeout)


def memory_args(ctx: Context) -> list[str]:
    """Heap limits for the JVMs that do the work. GRADLE_OPTS only sizes the client: the build runs in the
    daemon (a single-use one with --no-daemon), which takes org.gradle.jvmargs, and Kotlin compiles in its own
    daemon (kotlin.daemon.jvmargs). Command-line values win over gradle.properties; the project's other JVM
    flags (encoding, metaspace, GC) are kept and only its -Xmx is replaced."""
    g = ctx.config.get("gradle", {})
    props = read_properties(ctx.root / "gradle.properties")
    args = []
    if g.get("jvmArgs"):
        keep = [t for t in props.get("org.gradle.jvmargs", "").split() if not t.startswith(("-Xmx", "-Xms"))]
        args.append("-Dorg.gradle.jvmargs=" + " ".join(g["jvmArgs"].split() + keep))
    if g.get("kotlinCompilerStrategy"):
        # in-process: Kotlin compiles inside the (already capped) Gradle daemon, so no second large JVM starts.
        args.append(f"-Pkotlin.compiler.execution.strategy={g['kotlinCompilerStrategy']}")
    if g.get("kotlinDaemonJvmArgs"):
        keep = [t for t in props.get("kotlin.daemon.jvmargs", "").split() if not t.startswith(("-Xmx", "-Xms"))]
        args.append("-Pkotlin.daemon.jvmargs=" + " ".join(g["kotlinDaemonJvmArgs"].split() + keep))
    return args


def read_properties(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def tail(text: str, n: int = 40) -> str:
    return "\n".join(redact(text).splitlines()[-n:])


def modules(ctx: Context) -> list[tuple[str, Path]]:
    """Gradle project paths and directories from settings.gradle.kts (include(...) + projectDir)."""
    settings = ctx.root / "settings.gradle.kts"
    if not settings.exists():
        return []
    text = settings.read_text(encoding="utf-8")
    dirs: dict[str, Path] = {}
    for m in re.finditer(r'include\(\s*"(:[^"]+)"\s*\)', text):
        path = m.group(1)
        dirs[path] = ctx.root / path.strip(":").replace(":", "/")
    for m in re.finditer(r'project\(\s*"(:[^"]+)"\s*\)\.projectDir\s*=\s*file\(\s*"([^"]+)"\s*\)', text):
        dirs[m.group(1)] = ctx.root / m.group(2)
    return sorted(dirs.items())


def module_of(ctx: Context, rel_path: str) -> str | None:
    best: tuple[int, str] | None = None
    for gpath, d in modules(ctx):
        try:
            rel_dir = d.relative_to(ctx.root).as_posix()
        except ValueError:
            continue
        if rel_path == rel_dir or rel_path.startswith(rel_dir + "/"):
            if best is None or len(rel_dir) > best[0]:
                best = (len(rel_dir), gpath)
    return best[1] if best else None


def kotlin_modules(ctx: Context) -> list[tuple[str, Path]]:
    arch = ctx.config.get("architectureModule", ":quality-architecture")
    return [(p, d) for p, d in modules(ctx) if p != arch and (d / "src").is_dir()]


def scoped_module_tasks(ctx: Context, task: str) -> tuple[list[str], str]:
    """`:m:task` for modules touched by the change set, or every module when the scope is full."""
    mods = kotlin_modules(ctx)
    if getattr(ctx.args, "full", False) or ctx.scope == "full":
        return [f"{p}:{task}" for p, _ in mods], "full"
    touched = {module_of(ctx, f) for f in ctx.changed_files()}
    build_files = any(f.endswith((".gradle.kts", ".toml", "detekt.yml")) and not module_of(ctx, f) for f in ctx.changed_files())
    if build_files or (not ctx.base and ctx.scope == "changed"):
        return [f"{p}:{task}" for p, _ in mods], "full (build or policy files changed, or no reliable base)"
    selected = [f"{p}:{task}" for p, _ in mods if p in touched]
    return selected, f"modules touched: {', '.join(sorted(t for t in touched if t)) or 'none'}"


# ---------------------------------------------------------------------------------------------
# Baseline: findings recorded on purpose for existing code; they are reported but never block.
# ---------------------------------------------------------------------------------------------
# Policy findings judge the change itself (protected files, suppressions, deleted tests): a baseline can
# never accept them, or a pull request could approve itself by adding one.
NEVER_BASELINED = {"policy"}


def load_baseline(ctx: Context) -> dict[str, int]:
    """{finding key: accepted occurrences}. Older files list bare keys, which accept one occurrence each."""
    f = ctx.root / TOOLS_DIR / "baseline" / "findings.json"
    if not f.exists():
        return {}
    data = json.loads(f.read_text(encoding="utf-8"))
    counts = {k: 1 for k in data.get("keys", [])}
    counts.update({k: int(v) for k, v in data.get("counts", {}).items()})
    return counts


def apply_baseline(ctx: Context, result: CheckResult, baseline: dict[str, int]) -> None:
    if result.check in NEVER_BASELINED or not baseline:
        return
    used: dict[str, int] = {}
    # Stable order, so the occurrences beyond the recorded count are the ones reported as new.
    for finding in sorted(result.findings, key=lambda f: (f.path or "", f.line or 0, f.message)):
        k = finding.key()
        if used.get(k, 0) < baseline.get(k, 0):
            used[k] = used.get(k, 0) + 1
            finding.baselined = True
    if result.status == FAIL and result.findings and all(f.baselined for f in result.findings):
        result.status = PASS
        result.notes.append("all findings are in the protected baseline (tools/quality/baseline/findings.json)")


# ---------------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------------
def check_lint(ctx: Context) -> CheckResult:
    res = CheckResult("lint", PASS, ctx.required("lint"), "detekt+ktlint", ctx.config["versions"].get("detekt", ""))
    tasks, res.scope = scoped_module_tasks(ctx, "detekt")
    if not tasks:
        res.status, res.notes = NA, ["no Kotlin module touched"]
        return res
    selected = [(gpath, d) for gpath, d in kotlin_modules(ctx) if f"{gpath}:detekt" in tasks]
    for _, d in selected:
        # A stale report from an earlier run must never stand in for this one.
        (d / "build" / "reports" / "detekt" / "detekt.xml").unlink(missing_ok=True)
    rc, out = gradle(ctx, "lint", tasks, ctx.timeout("lint"))
    missing: list[str] = []
    for gpath, d in selected:
        report = d / "build" / "reports" / "detekt" / "detekt.xml"
        if not report.exists():
            if has_kotlin_sources(d):
                missing.append(gpath)
            continue
        res.artifacts.append(report.relative_to(ctx.root).as_posix())
        for file_el in ET.parse(report).getroot().iter("file"):
            path = rel(ctx, file_el.get("name", ""))
            for err in file_el.iter("error"):
                rule = (err.get("source") or "detekt.Unknown").split(".")[-1]
                res.findings.append(Finding(f"KMP-LINT-{rule}", err.get("message", ""), path, to_int(err.get("line"))))
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", f"lint timed out after {ctx.timeout('lint')}s"))
        return res
    for gpath in missing:
        # "Nothing was analyzed" is not "all good": a disabled or skipped detekt task leaves no report.
        res.findings.append(Finding("KMP-RUN-003", f"detekt left no report for {gpath}, which has Kotlin sources "
                                    "(task disabled, skipped or failed before reporting)", evidence=tail(out, 15)))
    if res.findings:
        res.status = FAIL
    elif rc != 0:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-003", "detekt failed without a report", evidence=tail(out)))
    return res


def has_kotlin_sources(module_dir: Path) -> bool:
    return any(module_dir.glob("src/*/kotlin/**/*.kt"))


def check_architecture(ctx: Context) -> CheckResult:
    res = CheckResult("architecture", PASS, ctx.required("architecture"), "konsist", ctx.config["versions"].get("konsist", ""))
    module = ctx.config.get("architectureModule", ":quality-architecture")
    findings_file = ctx.root / TOOLS_DIR / "architecture" / "build" / "quality" / "architecture-findings.json"
    if findings_file.exists():
        findings_file.unlink()
    rc, out = gradle(ctx, "architecture", [f"{module}:test"], ctx.timeout("architecture"), ["--rerun-tasks"] if ctx.ci else [])
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", f"architecture tests timed out after {ctx.timeout('architecture')}s"))
        return res
    if not findings_file.exists():
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-003", "architecture tests did not produce a findings file (compile error?)", evidence=tail(out)))
        return res
    data = json.loads(findings_file.read_text(encoding="utf-8"))
    res.artifacts.append(findings_file.relative_to(ctx.root).as_posix())
    res.metrics["rulesChecked"] = data.get("rulesChecked", [])
    for item in data.get("findings", []):
        res.findings.append(Finding(item["ruleId"], item["message"], item.get("path"), item.get("line"), item.get("evidence")))
    res.status = FAIL if res.findings or rc != 0 else PASS
    if rc != 0 and not res.findings:
        res.findings.append(Finding("KMP-RUN-003", "architecture test task failed", evidence=tail(out)))
    return res


def test_tasks(ctx: Context, platform_name: str) -> list[str]:
    return list(ctx.config.get("platforms", {}).get(platform_name, {}).get("testTasks", []))


def host_supports(platform_name: str) -> bool:
    return platform_name != "apple" or sys.platform == "darwin"


def check_tests(ctx: Context, platform_name: str) -> CheckResult:
    name = "test" if platform_name == "linux" else f"test-{platform_name}"
    res = CheckResult(name, PASS, ctx.required("test"), "gradle", "", "full")
    tasks = test_tasks(ctx, platform_name)
    if not tasks:
        res.status, res.notes = NA, [f"the project has no {platform_name} test targets"]
        return res
    if not host_supports(platform_name):
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-RUN-004", f"{platform_name} tests need a macOS runner (tezca-apple); they are not skipped as a pass"))
        return res
    rc, out = gradle(ctx, name, tasks, ctx.timeout("test"))
    total = failures = 0
    task_dirs = {t.split(":")[-1] for t in tasks}
    for xml_file in ctx.root.glob("**/build/test-results/**/TEST-*.xml"):
        if TOOLS_DIR.as_posix() in xml_file.as_posix() or not task_dirs.intersection(xml_file.relative_to(ctx.root).parts):
            continue
        root = ET.parse(xml_file).getroot()
        for case in root.iter("testcase"):
            total += 1
            failed = case.find("failure") if case.find("failure") is not None else case.find("error")
            if failed is not None:
                failures += 1
                cls = case.get("classname", "")
                res.findings.append(Finding("KMP-TEST-001", f"{cls}.{case.get('name')} failed: {(failed.get('message') or '')[:300]}",
                                            guess_test_path(ctx, cls), evidence=tail(failed.text or "", 15)))
        res.artifacts.append(rel(ctx, str(xml_file)))
    res.metrics = {"tests": total, "failures": failures}
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", f"tests timed out after {ctx.timeout('test')}s"))
    elif failures or rc != 0:
        res.status = FAIL
        if rc != 0 and not failures:
            res.findings.append(Finding("KMP-RUN-003", "test tasks failed before reporting (compile error?)", evidence=tail(out)))
    elif total == 0:
        res.status = FAIL
        res.findings.append(Finding("KMP-TEST-002", "no tests were executed; an empty suite is not a pass"))
    return res


def guess_test_path(ctx: Context, classname: str) -> str | None:
    simple = classname.split(".")[-1]
    for f in ctx.root.glob(f"**/src/*Test/kotlin/**/{simple}.kt"):
        if not hidden(rel(ctx, str(f))):
            return rel(ctx, str(f))
    return None


def check_coverage(ctx: Context) -> CheckResult:
    cfg = ctx.check_config("coverage")
    res = CheckResult("coverage", PASS, ctx.required("coverage"), "kover", ctx.config["versions"].get("kover", ""))
    res.notes.append("Kover measures JVM bytecode only (commonMain/androidMain via host tests); Kotlin/Native is not measured")
    for _, d in kotlin_modules(ctx):
        (d / "build/reports/kover/report.xml").unlink(missing_ok=True)   # never read a stale report
    rc, out = gradle(ctx, "coverage", ["koverXmlReport"], ctx.timeout("coverage"))
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", f"coverage timed out after {ctx.timeout('coverage')}s"))
        return res
    reported = {gpath: d / "build/reports/kover/report.xml" for gpath, d in kotlin_modules(ctx) if (d / "build/reports/kover/report.xml").exists()}
    reports = list(reported.values())
    if not reports:
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-RUN-003", "no Kover XML report was produced", evidence=tail(out)))
        return res
    lines_by_file, totals = parse_jacoco(ctx, reports)
    res.artifacts += [rel(ctx, str(r)) for r in reports]
    res.metrics["globalLineCoverage"] = pct(totals[1], totals[0] + totals[1])
    changed = changed_lines(ctx)
    diff_missed: list[tuple[str, int]] = []
    exec_lines = covered = 0
    unmeasured: list[str] = []
    for path, nums in changed.items():
        if not is_production_kotlin(path):
            continue
        info = lines_by_file.get(path)
        if info is None:
            if "/src/ios" in path or "/src/apple" in path or "/src/native" in path:
                continue
            unmeasured.append(path)
            continue
        for n in nums:
            if n in info:
                exec_lines += 1
                if info[n]:
                    covered += 1
                else:
                    diff_missed.append((path, n))
    res.metrics.update({"changedExecutableLines": exec_lines, "changedCoveredLines": covered,
                        "diffCoverage": pct(covered, exec_lines), "base": ctx.base, "unmeasuredFiles": unmeasured})
    unreported = sorted({m for m in (module_of(ctx, f) for f in unmeasured) if m and m not in reported})
    for m in unreported:
        files = [f for f in unmeasured if module_of(ctx, f) == m]
        res.findings.append(Finding("KMP-RUN-003", f"{m} has changed production code but Kover produced no report for it, "
                                    "so its changed lines were not measured", files[0]))
    if unmeasured:
        # Files absent from a report that exists are usually declarations without executable lines (interfaces).
        res.notes.append(f"changed files without coverage data: {', '.join(unmeasured[:20])}"
                         + (f" (+{len(unmeasured) - 20} more)" if len(unmeasured) > 20 else ""))
    minimum = float(cfg.get("diffMinPercent", 70))
    if ctx.base is None and ctx.scope == "changed":
        res.notes.append(ctx.base_note)
    if unreported:
        res.status = FAIL
    if exec_lines == 0:
        res.notes.append("no changed executable JVM lines: diff coverage is not applicable")
    elif pct(covered, exec_lines) < minimum:
        res.status = FAIL
        by_file: dict[str, list[int]] = {}
        for p, n in diff_missed:
            by_file.setdefault(p, []).append(n)
        for p, ns in by_file.items():
            res.findings.append(Finding("KMP-COV-001", f"changed lines not covered by tests (diff coverage {pct(covered, exec_lines)}% < {minimum}%): lines {compress(ns)}", p, ns[0]))
    global_min = cfg.get("globalMinPercent")
    if global_min is not None and res.metrics["globalLineCoverage"] < float(global_min):
        res.status = FAIL
        res.findings.append(Finding("KMP-COV-002", f"global line coverage {res.metrics['globalLineCoverage']}% < {global_min}%"))
    if rc != 0 and res.status == PASS:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-003", "koverXmlReport failed", evidence=tail(out)))
    return res


def parse_jacoco(ctx: Context, reports: list[Path]) -> tuple[dict[str, dict[int, bool]], list[int]]:
    """{relative source path: {line: covered}} plus [missed, covered] line totals."""
    sources: dict[str, list[str]] = {}
    for f in ctx.root.glob("**/src/*/kotlin/**/*.kt"):
        r = rel(ctx, str(f))
        if "/build/" in r or hidden(r):
            continue
        sources.setdefault(f.name, []).append(r)
    result: dict[str, dict[int, bool]] = {}
    missed = covered = 0
    for report in reports:
        root = ET.parse(report).getroot()
        for counter in root.findall("counter"):
            if counter.get("type") == "LINE":
                missed += int(counter.get("missed", 0))
                covered += int(counter.get("covered", 0))
        for package in root.iter("package"):
            pkg = package.get("name", "")
            for sf in package.iter("sourcefile"):
                candidates = [c for c in sources.get(sf.get("name", ""), []) if f"/{pkg}/" in c or pkg == ""]
                if not candidates:
                    candidates = [c for c in sources.get(sf.get("name", ""), []) if package_of(ctx.root / c) == pkg.replace("/", ".")]
                for path in candidates:
                    entry = result.setdefault(path, {})
                    for line in sf.iter("line"):
                        n = int(line.get("nr", 0))
                        entry[n] = entry.get(n, False) or int(line.get("ci", 0)) > 0
    return result, [missed, covered]


def package_of(path: Path) -> str:
    try:
        m = re.search(r"^\s*package\s+([\w.]+)", path.read_text(encoding="utf-8"), re.M)
    except OSError:
        return ""
    return m.group(1) if m else ""


def changed_lines(ctx: Context) -> dict[str, set[int]]:
    result: dict[str, set[int]] = {}
    current = None
    for line in ctx.diff_text(0).splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                result.setdefault(current, set()).update(range(start, start + count))
    return result


def is_production_kotlin(path: str) -> bool:
    m = re.search(r"/src/([A-Za-z0-9]+)/kotlin/", "/" + path)
    return path.endswith(".kt") and bool(m) and not m.group(1).endswith("Test") and "/core/testing/" not in "/" + path


def pct(a: int, total: int) -> float:
    return round(100.0 * a / total, 2) if total else 100.0


def compress(nums: list[int]) -> str:
    nums = sorted(set(nums))
    out, start = [], None
    for i, n in enumerate(nums):
        if start is None:
            start = n
        if i == len(nums) - 1 or nums[i + 1] != n + 1:
            out.append(str(start) if start == n else f"{start}-{n}")
            start = None
    return ",".join(out)


def check_mutation(ctx: Context) -> CheckResult:
    cfg = ctx.check_config("mutation")
    res = CheckResult("mutation", PASS, ctx.required("mutation"), "mutkt", ctx.config["versions"].get("mutkt", ""))
    eligible = cfg.get("modules", [])
    if not eligible:
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-MUT-002", cfg.get("unavailableReason", "no module is eligible for MutKt")))
        return res
    tasks = [f"{m}:mutkt" for m in eligible]
    extra = []
    if not getattr(ctx.args, "full", False) and ctx.base and cfg.get("incremental", False):
        extra.append(f"-Pmutkt.since={ctx.base}")
        res.scope = f"changed since {ctx.base[:12]}"
    elif not getattr(ctx.args, "full", False):
        res.scope = "affected modules (incremental mutation is not verified for this MutKt version)"
    rc, out = gradle(ctx, "mutation", tasks, ctx.timeout("mutation"), extra)
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", f"mutation testing timed out after {ctx.timeout('mutation')}s"))
        return res
    counts = {"Killed": 0, "Survived": 0, "NoCoverage": 0, "Timeout": 0, "RuntimeError": 0, "CompileError": 0, "Ignored": 0}
    reports = []
    for m in eligible:
        d = ctx.root / m.strip(":").replace(":", "/")
        report = d / "build/reports/mutkt/mutation-report.json"
        if not report.exists():
            continue
        reports.append(report)
        data = json.loads(report.read_text(encoding="utf-8"))
        for fpath, fdata in data.get("files", {}).items():
            for mutant in fdata.get("mutants", []):
                status = mutant.get("status", "")
                counts[status] = counts.get(status, 0) + 1
                if status in ("Survived", "NoCoverage"):
                    loc = mutant.get("location", {}).get("start", {})
                    res.findings.append(Finding("KMP-MUT-001", f"{status} mutant {mutant.get('mutatorName', '')}: {mutant.get('replacement', '')}"[:300],
                                                rel(ctx, fpath) if os.path.isabs(fpath) else fpath, loc.get("line")))
    res.artifacts += [rel(ctx, str(r)) for r in reports]
    if not reports:
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-RUN-003", "MutKt produced no report", evidence=tail(out)))
        return res
    denominator = counts["Killed"] + counts["Survived"] + counts["NoCoverage"]
    res.metrics = {"counts": counts, "formula": "killed/(killed+survived+noCoverage)",
                   "score": pct(counts["Killed"], denominator) if denominator else None}
    if denominator == 0:
        res.status = NA
        res.findings.clear()
        res.notes.append("no mutants were generated for this scope; this is N/A, not 100%")
        return res
    if counts["Timeout"] or counts["RuntimeError"] or counts["CompileError"]:
        res.notes.append(f"incomplete mutants reported separately: timeout={counts['Timeout']}, error={counts['RuntimeError'] + counts['CompileError']}")
    minimum = float(cfg.get("minScore", 60))
    if res.metrics["score"] < minimum:
        res.status = FAIL
        res.notes.append(f"mutation score {res.metrics['score']}% < {minimum}%")
    else:
        res.findings.clear()
    if not cfg.get("enforce", False):
        res.notes.append("mutation results are informative until the thresholds are approved (checks.mutation.enforce)")
    return res


def check_snapshots(ctx: Context) -> CheckResult:
    cfg = ctx.check_config("snapshots")
    res = CheckResult("snapshots", PASS, ctx.required("snapshots"), "roborazzi", ctx.config["versions"].get("roborazzi", ""))
    if ctx.config.get("mode") == "sdk":
        res.status = NA
        res.notes.append("SDK mode has no UI; consumer apps own their snapshot tests")
        return res
    if not cfg.get("enabled", False):
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-SNAP-002", cfg.get("unavailableReason", "snapshot testing is not enabled (checks.snapshots.enabled)")))
        return res
    record = getattr(ctx.args, "record", False)
    task = "recordRoborazziAndroidHostTest" if record else "verifyRoborazziAndroidHostTest"
    rc, out = gradle(ctx, "snapshots", [task], ctx.timeout("snapshots"))
    for img in ctx.root.glob("**/build/outputs/roborazzi/**/*_compare.png"):
        res.artifacts.append(rel(ctx, str(img)))
        res.findings.append(Finding("KMP-SNAP-001", "snapshot differs from the approved reference", rel(ctx, str(img))))
    if rc is None:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002", "snapshot tests timed out"))
    elif rc != 0:
        res.status = FAIL
        if not res.findings:
            res.findings.append(Finding("KMP-RUN-003", "snapshot task failed", evidence=tail(out)))
    if record:
        res.notes.append("references recorded: commit them only after a human approves the images")
    return res


DYNAMIC_VERSION = re.compile(r'=\s*"[^"]*(\+|latest\.|\[|\(|,)[^"]*"')
HARDCODED_DEP = re.compile(r'(implementation|api|compileOnly|runtimeOnly|testImplementation|ksp|add)\(\s*"([\w.\-]+):([\w.\-]+):([\w.\-]+)"')
UNPINNED_ACTION = re.compile(r"^\s*-?\s*uses:\s*([^\s@]+)@([^\s#]+)", re.M)


def check_dependencies(ctx: Context) -> CheckResult:
    res = CheckResult("dependencies", PASS, ctx.required("dependencies"), "quality.py", VERSION)
    catalog = ctx.root / "gradle" / "libs.versions.toml"
    if not catalog.exists():
        res.findings.append(Finding("KMP-DEP-003", "gradle/libs.versions.toml is missing: versions must live in the catalog"))
    else:
        section = ""
        for i, line in enumerate(catalog.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("["):
                section = line.strip()
            if section == "[versions]" and DYNAMIC_VERSION.search(line.split("#")[0]):
                res.findings.append(Finding("KMP-DEP-001", f"dynamic or ranged version: {line.strip()}", "gradle/libs.versions.toml", i))
    for build in ctx.root.glob("**/*.gradle.kts"):
        r = rel(ctx, str(build))
        if "/build/" in "/" + r or hidden(r):
            continue
        for i, line in enumerate(build.read_text(encoding="utf-8").splitlines(), 1):
            if HARDCODED_DEP.search(line):
                res.findings.append(Finding("KMP-DEP-002", "dependency coordinates hardcoded in a build file; add them to libs.versions.toml", r, i))
    dependabot = ctx.root / ".github" / "dependabot.yml"
    if not dependabot.exists():
        res.findings.append(Finding("KMP-DEP-004", ".github/dependabot.yml is missing"))
    else:
        text = dependabot.read_text(encoding="utf-8")
        wanted = ["gradle", "github-actions"] + (["swift"] if (ctx.root / "Package.swift").exists() else [])
        for eco in wanted:
            if not re.search(rf'package-ecosystem:\s*"?{eco}"?', text):
                res.findings.append(Finding("KMP-DEP-004", f"dependabot.yml does not update the {eco} ecosystem", ".github/dependabot.yml"))
    for wf in sorted((ctx.root / ".github" / "workflows").glob("*.y*ml")):
        text = wf.read_text(encoding="utf-8")
        for m in UNPINNED_ACTION.finditer(text):
            action, ref = m.group(1), m.group(2)
            if action.startswith("./") or action.startswith("docker://"):
                continue
            if not re.fullmatch(r"[0-9a-f]{40}", ref):
                line = text[: m.start()].count("\n") + 1
                res.findings.append(Finding("KMP-DEP-005", f"action {action}@{ref} is not pinned to a commit SHA", rel(ctx, str(wf)), line))
    res.status = FAIL if res.findings else PASS
    return res


SUPPRESSION = re.compile(r"@(file:)?Suppress(Warnings|Lint)?\b|@Ignore\b|ktlint-disable|detekt:disable|NOSONAR|@Disabled\b")
# Suppressions the Tezca templates themselves generate. Exact text only; anything else needs a human.
ALLOWED_SUPPRESSIONS = (
    '@Suppress("KotlinNoActualForExpect")',   # Room's expect RoomDatabaseConstructor (make-database, CoreDatabase)
)
WIRING_MARKERS = ("tezca-quality", "kmp.quality", "KmpQualityConventionPlugin")


def new_suppression(line: str) -> bool:
    for allowed in ALLOWED_SUPPRESSIONS:
        line = line.replace(allowed, "")
    return bool(SUPPRESSION.search(line))


def wiring(text: str | None) -> str | None:
    """The validators' wiring in a build file: the tezca-quality:begin/end block, or the lines that mention it."""
    if not text:
        return None
    m = re.search(r"//\s*tezca-quality:begin.*?//\s*tezca-quality:end", text, re.S)
    if m:
        return m.group(0).strip()
    picked = []
    body = text.splitlines()
    for i, line in enumerate(body):
        if any(marker in line for marker in WIRING_MARKERS):
            picked.append(line.strip())
            # register("kmpQuality") { id = ...; implementationClass = ... }: keep the registration body too.
            if "register(" in line and "{" in line:
                for nxt in body[i + 1:i + 4]:
                    picked.append(nxt.strip())
                    if nxt.strip() == "}":
                        break
    return "\n".join(picked) or None


def check_policy(ctx: Context) -> CheckResult:
    res = CheckResult("policy", PASS, ctx.required("policy"), "quality.py", VERSION)
    approved = os.environ.get("TEZCA_POLICY_APPROVED", "").lower() in ("1", "true") or getattr(ctx.args, "allow_policy_change", False)
    protected = ctx.config.get("protectedPaths", [])
    changed = ctx.changed_files()
    if not ctx.base and ctx.scope == "changed":
        res.notes.append(ctx.base_note)
    base_has_policy = bool(ctx.base and git(ctx.root, "cat-file", "-e", f"{ctx.base}:{TOOLS_DIR.as_posix()}/config.json") is not None)
    head_has_policy = git(ctx.root, "cat-file", "-e", f"HEAD:{TOOLS_DIR.as_posix()}/config.json") is not None
    bootstrap = not base_has_policy and (ctx.base is not None or not head_has_policy)
    if bootstrap:
        res.notes.append("bootstrap: the base has no quality policy yet, so this change introduces it; "
                         "protected-file changes are not flagged, and the PR needs a code owner's review")
    for f in changed:
        if not bootstrap and any(fnmatch.fnmatch(f, pat) for pat in protected):
            res.findings.append(Finding("KMP-POL-001", "protected quality file changed; it needs a human review (label quality-policy-approved in CI)", f))
    if not bootstrap and ctx.base:
        # Build files stay editable, but the block that wires the gates into the build is policy.
        for f in ctx.config.get("protectedBlocks", ["build.gradle.kts", "settings.gradle.kts", "build-logic/convention/build.gradle.kts"]):
            before = wiring(git(ctx.root, "show", f"{ctx.base}:{f}"))
            if before is None or f not in changed:
                continue
            target = ctx.root / f
            if getattr(ctx.args, "staged", False):
                now_text = git(ctx.root, "show", f":{f}")
            elif ctx.ci or getattr(ctx.args, "range", None):
                now_text = git(ctx.root, "show", f"HEAD:{f}")
            else:
                now_text = target.read_text(encoding="utf-8") if target.exists() else None
            if wiring(now_text) != before:
                res.findings.append(Finding("KMP-POL-004", "the quality wiring in this build file changed (tezca-quality block or "
                                            "kmp.quality registration); it needs a human review", f))
    for deleted in ctx.deleted_files():
        if re.search(r"/src/[A-Za-z0-9]*Test/", "/" + deleted):
            res.findings.append(Finding("KMP-POL-003", "test file deleted", deleted))
    current = None
    for line in ctx.diff_text(0).splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            continue
        if current and line.startswith("+") and not line.startswith("+++") and current.endswith((".kt", ".kts")):
            if new_suppression(line):
                res.findings.append(Finding("KMP-POL-002", f"new suppression or ignored test: {line[1:].strip()[:160]}", current))
    seen = set()
    res.findings = [f for f in res.findings if not (f.key() in seen or seen.add(f.key()))]
    if res.findings and approved:
        res.notes.append("policy changes approved for this run (TEZCA_POLICY_APPROVED or --allow-policy-change)")
        res.status = PASS
    else:
        res.status = FAIL if res.findings else PASS
    return res


def check_apple_build(ctx: Context) -> CheckResult:
    res = CheckResult("apple-build", PASS, ctx.required("test"), "gradle")
    tasks = ctx.config.get("platforms", {}).get("apple", {}).get("buildTasks", [])
    if not tasks:
        res.status = NA
        return res
    if not host_supports("apple"):
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-RUN-004", "Apple builds need the tezca-apple macOS runner"))
        return res
    rc, out = gradle(ctx, "apple-build", tasks, ctx.timeout("test"))
    if rc != 0:
        res.status = FAIL
        res.findings.append(Finding("KMP-RUN-002" if rc is None else "KMP-RUN-003", "Apple framework build failed", evidence=tail(out)))
    return res


def check_sonar(ctx: Context) -> CheckResult:
    cfg = ctx.config.get("sonar", {})
    res = CheckResult("sonar", PASS, ctx.required("sonar"), "sonarqube-gradle", ctx.config["versions"].get("sonarqube", ""))
    if os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
        res.status = NA
        res.notes.append("SonarQube Community analyzes main only; there is no Sonar PR gate (see tools/quality/README.md)")
        return res
    host, token = os.environ.get("SONAR_HOST_URL", ""), os.environ.get("SONAR_TOKEN", "")
    if not token or not host:
        res.status = UNAVAILABLE
        res.findings.append(Finding("KMP-RUN-001", "SONAR_TOKEN and SONAR_HOST_URL are required for the Sonar analysis"))
        return res
    if not host.startswith("https://"):
        res.status = FAIL
        res.findings.append(Finding("KMP-SONAR-002", "SONAR_HOST_URL must use HTTPS"))
        return res
    timeout = int(cfg.get("gateTimeoutSeconds", 600))
    rc, out = gradle(ctx, "sonar", ["koverXmlReport", "detekt", "sonar"], ctx.timeout("sonar"),
                     ["-Ptezca.sonar=true", "-Dsonar.qualitygate.wait=true", f"-Dsonar.qualitygate.timeout={timeout}", f"-Dsonar.host.url={host}"])
    res.metrics["projectKey"] = cfg.get("projectKey")
    if rc == 0:
        res.notes.append("quality gate passed (sonar.qualitygate.wait=true)")
    else:
        res.status = FAIL
        msg = "Sonar quality gate failed" if "QUALITY GATE STATUS: FAILED" in out else "Sonar analysis did not finish"
        res.findings.append(Finding("KMP-SONAR-001", msg, evidence=tail(out, 25)))
    return res


def rel(ctx: Context, path: str) -> str:
    try:
        return Path(path).resolve().relative_to(ctx.root.resolve()).as_posix()
    except ValueError:
        return path


def to_int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------------------
Step = tuple  # (report name, config.json key that decides "required", function)


def pipeline(ctx: Context, command: str) -> list[Step]:
    p = ctx.platform
    tests = ("test" if p == "linux" else f"test-{p}", "test", lambda c: check_tests(c, p))
    fast = [("lint", "lint", check_lint), ("architecture", "architecture", check_architecture),
            ("dependencies", "dependencies", check_dependencies), ("policy", "policy", check_policy)]
    if p == "apple" and command in ("check", "ci", "weekly"):
        return [tests, ("apple-build", "test", check_apple_build)]
    if command == "quick":
        return fast
    if command in ("check", "ci"):
        slow = [tests, ("coverage", "coverage", check_coverage), ("snapshots", "snapshots", check_snapshots)]
        if ctx.check_config("mutation").get("runOn", "weekly") in ("ci", "check") or ctx.required("mutation"):
            slow.append(("mutation", "mutation", check_mutation))
        return fast + slow
    if command == "weekly":
        return fast + [tests, ("coverage", "coverage", check_coverage), ("mutation", "mutation", check_mutation),
                       ("snapshots", "snapshots", check_snapshots)]
    single = {
        "architecture": fast[1], "lint": fast[0], "dependencies": fast[2], "policy": fast[3],
        "coverage": ("coverage", "coverage", check_coverage), "mutation": ("mutation", "mutation", check_mutation),
        "snapshots": ("snapshots", "snapshots", check_snapshots), "sonar": ("sonar", "sonar", check_sonar), "test": tests,
    }
    return [single[command]]


def run_command(ctx: Context, command: str) -> int:
    if command == "weekly":
        ctx.args.full = True
        ctx.scope = "full"
    baseline = load_baseline(ctx)
    results: list[CheckResult] = []
    for name, config_key, check in pipeline(ctx, command):
        t0 = time.time()
        try:
            result = check(ctx)
        except ToolMissing as exc:
            result = CheckResult(name, UNAVAILABLE, ctx.required(config_key), notes=[str(exc)],
                                 findings=[Finding("KMP-RUN-001", f"required tool missing: {exc}")])
        result.durationMs = int((time.time() - t0) * 1000)
        if result.scope == "full" and ctx.scope != "full" and result.check in ("policy",):
            result.scope = ctx.scope
        if command != "baseline":
            apply_baseline(ctx, result, baseline)
        results.append(result)
        write_json(ctx.reports / f"{result.check}.json", envelope(ctx, command, [result]))
        print_result(result)
        if getattr(ctx.args, "fail_fast", False) and result.blocking():
            break
    summary = envelope(ctx, command, results)
    write_json(ctx.reports / "summary.json", summary)
    print(f"\n[quality] {summary['status']}: {command} on {ctx.commit[:12]} (base {str(ctx.base)[:12]}). Reports: {REPORT_DIR}/summary.json")
    return 0 if summary["status"] == PASS else 1


def envelope(ctx: Context, command: str, results: list[CheckResult]) -> dict:
    blocking = [r for r in results if r.blocking()]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "engineVersion": VERSION,
        "command": command,
        "platform": ctx.platform,
        "status": FAIL if blocking else PASS,
        "commit": ctx.commit,
        "baseSha": ctx.base,
        "baseNote": ctx.base_note,
        "scope": ctx.scope,
        "mode": ctx.config.get("mode"),
        "generatedAt": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "host": f"{platform.system()} {platform.machine()}",
        "checks": [asdict(r) for r in results],
    }


def redact_obj(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    return value


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(redact_obj(data), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def print_result(r: CheckResult) -> None:
    flag = {PASS: "PASS", FAIL: "FAIL", NA: "N/A ", UNAVAILABLE: "UNAV"}[r.status]
    req = "" if r.required else " (informative)"
    print(f"[{flag}] {r.check}{req} - {r.scope} - {r.durationMs / 1000:.1f}s")
    for f in [f for f in r.findings if not f.baselined][:40]:
        loc = f"{f.path}:{f.line}" if f.path and f.line else (f.path or "")
        print(f"   {f.ruleId} {loc} {f.message}")
    for n in r.notes:
        print(f"   note: {n}")


def cmd_baseline(ctx: Context) -> int:
    """Records current findings of lint/architecture/dependencies as accepted debt (needs human approval)."""
    results = [check_architecture(ctx), check_dependencies(ctx)]
    counts: dict[str, int] = {}
    for f in (f for r in results for f in r.findings if not f.ruleId.startswith("KMP-RUN-")):
        counts[f.key()] = counts.get(f.key(), 0) + 1
    out = ctx.root / TOOLS_DIR / "baseline" / "findings.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, {"schemaVersion": 2, "commit": ctx.commit, "createdAt": _dt.date.today().isoformat(),
                     "note": "Accepted debt: occurrences per finding. Shrink it with a remediation plan; never grow it to make a check pass.",
                     "counts": dict(sorted(counts.items()))})
    rc, _ = gradle(ctx, "baseline", ["detektBaseline"], ctx.timeout("lint"))
    print(f"[quality] baseline written: {sum(counts.values())} architecture/dependency findings; detekt baseline rc={rc}")
    print("[quality] tools/quality/baseline/ is protected: commit it in its own PR for human review.")
    return 0


def cmd_explain(ctx: Context, rule_id: str) -> int:
    for rule in ctx.rules.get("rules", []):
        if rule["id"] == rule_id or (rule["id"].endswith("*") and rule_id.startswith(rule["id"][:-1])):
            print(f"{rule['id']}: {rule['title']}\n\n{rule['description']}\n\nFix: {rule['fix']}")
            return 0
    print(f"Unknown rule {rule_id}. Rules live in tools/quality/rules.json.")
    return 2


# ---------------------------------------------------------------------------------------------
# Hooks: agents (Claude Code, Codex) and Git
# ---------------------------------------------------------------------------------------------
RELEVANT = re.compile(r"(\.kt|\.kts|\.toml|\.xml|\.properties|\.json|\.ya?ml|\.swift)$")


def state_dir(root: Path) -> Path:
    git_dir = git(root, "rev-parse", "--git-dir") or ".git"
    d = (root / git_dir) / "tezca-quality"   # per worktree: each worktree has its own git dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    h.update((git(root, "rev-parse", "HEAD") or "").encode())
    _, status = git_raw(root, "status", "--porcelain", "-z", "--untracked-files=all")
    entries, fields, i = [], status.split("\0"), 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC":
            i += 1   # -z puts a rename's original path in the next field
        entries.append(entry)
    for entry in sorted(entries):
        path = entry[3:]
        if RELEVANT.search(path) and not path.startswith(REPORT_DIR):
            h.update(entry.encode())
            f = root / path
            if f.is_file():
                h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


def read_hook_input() -> dict:
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        return json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, OSError):
        return {}


def hook_session_start(root: Path) -> int:
    data = read_hook_input()
    sd = state_dir(root)
    session = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id", "default")))[:64] or "default"
    (sd / f"session-{session}.json").write_text(json.dumps({"fingerprint": fingerprint(root), "rounds": 0}), encoding="utf-8")
    cfg = json.loads((root / TOOLS_DIR / "config.json").read_text(encoding="utf-8"))
    print(
        f"Tezca quality gates are active in this {cfg.get('mode')} project.\n"
        "- Rules: tools/quality/rules.json (KMP-ARCH-xxx etc.); `./quality explain <ID>` explains one.\n"
        "- Before you finish a change: `./quality quick` while iterating, `./quality check` at the end.\n"
        "- When you stop after changing code, a hook runs `./quality check` and sends you the failures.\n"
        "- Fix code or tests, never the policy: tools/quality/**, detekt.yml, baselines, thresholds, workflows and\n"
        "  suppressions (@Suppress, @Ignore) need a human. Two automatic fix rounds max, then report what's left."
    )
    return 0


def hook_stop(root: Path, agent: str) -> int:
    data = read_hook_input()
    sd = state_dir(root)
    session = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id", "default")))[:64] or "default"
    state_file = sd / f"session-{session}.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"fingerprint": None, "rounds": 0}
    fp = fingerprint(root)
    cache = sd / "last-pass.txt"
    if fp == state.get("fingerprint") or (cache.exists() and cache.read_text().strip() == fp):
        return 0  # nothing relevant changed, or this exact tree already passed
    lock = sd / "lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        if time.time() - lock.stat().st_mtime < 3600:
            return 0  # another check runs in this worktree; CI still enforces
        lock.unlink(missing_ok=True)
        return hook_stop(root, agent)
    try:
        cfg = json.loads((root / TOOLS_DIR / "config.json").read_text(encoding="utf-8"))
        budget = int(cfg.get("hooks", {}).get("stopTimeoutSeconds", 1500))
        proc = subprocess.run([sys.executable, "-I", str(root / TOOLS_DIR / "quality.py"), "--root", str(root), "check", "--fail-fast"],
                              cwd=root, capture_output=True, text=True, timeout=budget)
        rc, output = proc.returncode, proc.stdout + proc.stderr
    except subprocess.TimeoutExpired:
        rc, output = 1, f"./quality check exceeded the hook budget ({budget}s). Run it yourself and report the result."
    finally:
        lock.unlink(missing_ok=True)
    if rc == 0:
        cache.write_text(fp)
        state.update({"fingerprint": fp, "rounds": 0})
        state_file.write_text(json.dumps(state), encoding="utf-8")
        return 0
    rounds = int(state.get("rounds", 0))
    max_rounds = int(cfg.get("hooks", {}).get("maxAutoFixRounds", 2))
    failures = "\n".join(l for l in output.splitlines() if l.startswith(("[FAIL]", "[UNAV]", "   KMP-", "[quality]")))[:6000]
    if rounds >= max_rounds:
        msg = (f"./quality check still fails after {max_rounds} automatic fix rounds. Do not claim success: "
               f"report the remaining failures to the user.\n{failures}")
        if agent == "claude":
            print(json.dumps({"systemMessage": msg[:2000]}))
        else:
            print(msg, file=sys.stderr)
        return 0
    state["rounds"] = rounds + 1
    state_file.write_text(json.dumps(state), encoding="utf-8")
    reason = (f"Quality gate failed (round {rounds + 1}/{max_rounds}). Fix the code or the tests, not the policy "
              f"(no @Suppress/@Ignore, no edits under tools/quality/, no lower thresholds). Use the validate-quality "
              f"and validate-tests skills; details in quality-reports/summary.json.\n{failures}")
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def hook_pre_tool(root: Path) -> int:
    """Claude/Codex PreToolUse guard: edits to protected quality files need a human (not a sandbox)."""
    data = read_hook_input()
    cfg = json.loads((root / TOOLS_DIR / "config.json").read_text(encoding="utf-8"))
    for target in edit_targets(data.get("tool_input", {})):
        path = Path(target) if os.path.isabs(target) else Path(data.get("cwd") or root) / target
        try:
            relp = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
        if any(fnmatch.fnmatch(relp, pat) for pat in cfg.get("protectedPaths", [])):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": f"{relp} is a protected quality policy file. Fix the code instead, or ask the user to change the policy."}}))
            return 0
    return 0


PATCH_HEADER = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$|^(?:\+\+\+|---) [ab]/(.+?)\s*$", re.M)


def edit_targets(tool_input) -> list[str]:
    """Paths a tool call may write: path-like fields (file_path, path, paths, notebook_path...) and the file
    headers of any patch text (Codex apply_patch, unified diffs), wherever the tool puts them."""
    found: list[str] = []

    def walk(value, key: str = "") -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, k)
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif isinstance(value, str):
            if key.endswith("path") or key in ("paths", "file", "files", "filename"):
                found.append(value)
            for m in PATCH_HEADER.finditer(value):
                found.append(next(g for g in m.groups() if g))
    walk(tool_input or {})
    return [f for f in found if f and f != "/dev/null"]


def hook_git(root: Path, which: str) -> int:
    quality = [sys.executable, "-I", str(root / TOOLS_DIR / "quality.py"), "--root", str(root)]
    if which == "pre-commit":
        return subprocess.call(quality + ["quick", "--staged"], cwd=root)
    ranges = []
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) == 4 and not set(parts[1]) == {"0"}:
            local_sha, remote_sha = parts[1], parts[3]
            ranges.append(f"{remote_sha}..{local_sha}" if not set(remote_sha) == {"0"} else None)
    if not ranges:
        return 0
    rc = 0
    for r in dict.fromkeys(ranges):   # every pushed ref; a new branch (None) is checked against the merge base
        rc = max(rc, subprocess.call(quality + ["check"] + (["--range", r] if r else []), cwd=root))
    return rc


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------
def find_root(start: Path) -> Path | None:
    for d in [start, *start.parents]:
        if (d / TOOLS_DIR / "config.json").exists():
            return d
    return None


def overlay_trusted(root: Path, trusted: Path, approved: bool) -> list[str]:
    """CI: protected policy files come from the trusted base checkout, not from the pull request.

    The trusted checkout holds tools/quality/ (sparse). Without approval, every protected file there is
    restored from the base, and protected files under tools/quality/ that the base doesn't have (a baseline
    or detekt baseline added by the pull request) are removed, so the run is judged by the base policy only."""
    changed = []
    cfg = json.loads((trusted / TOOLS_DIR / "config.json").read_text(encoding="utf-8"))
    patterns = [p for p in cfg.get("protectedPaths", []) if not p.startswith(".")]

    def protected(relp: str) -> bool:
        return "/build/" not in "/" + relp and any(fnmatch.fnmatch(relp, pat) for pat in patterns)

    trusted_files = set()
    for src in sorted(p for p in trusted.rglob("*") if p.is_file()):
        relp = src.relative_to(trusted).as_posix()
        if not protected(relp):
            continue
        trusted_files.add(relp)
        dst = root / relp
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            changed.append(relp)
            if not approved:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    scope = TOOLS_DIR.as_posix()
    ours = lines(git(root, "ls-files", "--cached", "--others", "--exclude-standard", "--", scope))
    for relp in ours:
        if relp.startswith(scope + "/") and protected(relp) and relp not in trusted_files and (root / relp).is_file():
            changed.append(relp)
            if not approved:
                (root / relp).unlink()
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quality", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command")
    for name in ["quick", "architecture", "lint", "test", "coverage", "mutation", "snapshots", "dependencies",
                 "policy", "check", "ci", "weekly", "sonar", "baseline"]:
        p = sub.add_parser(name)
        p.add_argument("--platform", choices=["linux", "apple"])
        p.add_argument("--base", help="git ref or SHA to diff against (default: merge-base with config baseRef)")
        p.add_argument("--staged", action="store_true", help="only staged changes (pre-commit)")
        p.add_argument("--range", help="A..B commit range (pre-push)")
        p.add_argument("--full", action="store_true", help="whole project instead of the change set")
        p.add_argument("--fail-fast", action="store_true")
        p.add_argument("--record", action="store_true", help="snapshots: record new references (explicit, never in CI)")
        p.add_argument("--trusted", type=Path, help="CI: trusted checkout of the base branch providing the policy files")
        p.add_argument("--allow-policy-change", action="store_true", help="a human approves the policy changes in this run")
    e = sub.add_parser("explain")
    e.add_argument("rule")
    h = sub.add_parser("hook")
    h.add_argument("name", choices=["session-start", "stop", "pre-tool", "git-pre-commit", "git-pre-push"])
    h.add_argument("--agent", choices=["claude", "codex"], default="claude")
    sub.add_parser("help")
    args = parser.parse_args(argv)

    if args.command in (None, "help"):
        print(__doc__)
        return 0
    root = (args.root or find_root(Path.cwd()) or Path.cwd()).resolve()
    if not (root / TOOLS_DIR / "config.json").exists():
        print("tools/quality/config.json not found: run the add-validators skill first.", file=sys.stderr)
        return 2
    if args.command == "hook":
        return {"session-start": lambda: hook_session_start(root), "stop": lambda: hook_stop(root, args.agent),
                "pre-tool": lambda: hook_pre_tool(root), "git-pre-commit": lambda: hook_git(root, "pre-commit"),
                "git-pre-push": lambda: hook_git(root, "pre-push")}[args.name]()
    if args.command == "ci":
        if getattr(args, "record", False):
            print("--record is never allowed in CI", file=sys.stderr)
            return 2
        os.environ.setdefault("TEZCA_QUALITY_CI", "true")
    if getattr(args, "record", False) and args.command != "snapshots":
        print("--record only applies to `./quality snapshots`", file=sys.stderr)
        return 2
    if getattr(args, "trusted", None):
        approved = os.environ.get("TEZCA_POLICY_APPROVED", "").lower() in ("1", "true")
        replaced = overlay_trusted(root, args.trusted.resolve(), approved)
        if replaced:
            print(f"[quality] protected files differ from the trusted base: {', '.join(replaced)}"
                  + ("" if approved else " (the base versions are used, files the base lacks are ignored; KMP-POL-001 reports the change)"))
    ctx = Context(root, args)
    if args.command == "explain":
        return cmd_explain(ctx, args.rule)
    if args.command == "baseline":
        return cmd_baseline(ctx)
    return run_command(ctx, args.command)


if __name__ == "__main__":
    sys.exit(main())
