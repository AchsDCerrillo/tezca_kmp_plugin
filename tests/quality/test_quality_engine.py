#!/usr/bin/env python3
"""Unit tests for the add-validators installer and the ./quality engine (Python 3.10+ stdlib only).

    python3 -I -m unittest discover -s tests/quality -p 'test_*.py' -v

Gradle is replaced by a fake gradlew driven by a JSON plan, so these tests need no JDK or Android SDK.
They cover report parsing, statuses (PASS / FAIL / NOT_APPLICABLE / UNAVAILABLE), exit codes, policy
checks, diff coverage, mutation scoring, hooks, the trusted-policy overlay and installer idempotency.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALLER = REPO / "skills/add-validators/scripts/add_validators.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

FAKE_GRADLEW = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
root = Path(__file__).resolve().parent
plan = json.loads((root / "fake-gradle-plan.json").read_text())
log = root / "fake-gradle-calls.txt"
args = [a for a in sys.argv[1:] if not a.startswith("-")]
with log.open("a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\n")
rc = 0
for task in args:
    step = plan.get(task) or plan.get(task.split(":")[-1]) or {}
    time.sleep(step.get("sleep", 0))
    for rel, content in step.get("files", {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content.replace("__ROOT__", str(root)))
    print(step.get("stdout", ""))
    rc = max(rc, step.get("rc", 0))
sys.exit(rc)
'''


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip("\n"))
    return p


class Project:
    """A tiny Tezca-like KMP project in a temp git repo with the validators installed."""

    def __init__(self, mode: str = "app"):
        self.dir = Path(tempfile.mkdtemp(prefix="tezca-q-"))
        r = self.dir
        write(r, "settings.gradle.kts", 'rootProject.name = "demo"\ninclude(":shared")\ninclude(":feature:profile")\n')
        write(r, "build.gradle.kts", "plugins {\n    alias(libs.plugins.kotlinMultiplatform) apply false\n}\n")
        write(r, "gradle/libs.versions.toml", '[versions]\nkotlin = "2.4.20"\ncomposeMultiplatform = "1.12.1"\n\n[libraries]\n\n[plugins]\n'
                                              'kotlinMultiplatform = { id = "org.jetbrains.kotlin.multiplatform", version.ref = "kotlin" }\n')
        write(r, ".tezca-kmp.json", json.dumps({"mode": mode, "basePackage": "com.acme", "rootModule": ":shared", "features": ["profile"],
                                                "sdkName": "DemoSdk" if mode == "sdk" else None}))
        write(r, "build-logic/convention/src/main/kotlin/KmpLibraryConventionPlugin.kt",
              'class X { fun a() { apply("com.android.kotlin.multiplatform.library"); iosSimulatorArm64() } }\n')
        write(r, "shared/src/commonMain/kotlin/com/acme/App.kt", "package com.acme\n\nfun app() = 1\n")
        write(r, "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Calc.kt", """
            package com.acme.feature.profile

            fun add(a: Int, b: Int): Int {
                return a + b
            }
            """)
        write(r, "feature/profile/src/commonTest/kotlin/com/acme/feature/profile/CalcTest.kt", "package com.acme.feature.profile\n")
        gradlew = r / "gradlew"
        gradlew.write_text(FAKE_GRADLEW)
        gradlew.chmod(0o755)
        self.plan({})
        git(r, "init", "-q", "-b", "main")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "init")
        out = subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(r), "--codeowner", "@owner"],
                             capture_output=True, text=True)
        assert out.returncode == 0, out.stdout + out.stderr
        self.install_report = json.loads(out.stdout)
        write(r, "fake-gradle-plan.json", "{}")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "validators")
        git(r, "branch", "base")
        self.config_path = r / "tools/quality/config.json"
        # Remote-like ref used as the merge base.
        git(r, "update-ref", "refs/remotes/origin/main", "HEAD")

    def plan(self, plan: dict) -> None:
        (self.dir / "fake-gradle-plan.json").write_text(json.dumps(plan))

    def config(self, **changes) -> None:
        cfg = json.loads(self.config_path.read_text())
        for dotted, value in changes.items():
            node = cfg
            keys = dotted.split("__")
            for k in keys[:-1]:
                node = node[k]
            node[keys[-1]] = value
        self.config_path.write_text(json.dumps(cfg, indent=2))

    def quality(self, *args: str, env: dict | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([str(self.dir / "quality"), *args], cwd=self.dir, capture_output=True, text=True,
                              input=stdin, env={**os.environ, "CI": "", "TEZCA_QUALITY_CI": "", **(env or {})})

    def summary(self) -> dict:
        return json.loads((self.dir / "quality-reports/summary.json").read_text())

    def check(self, name: str) -> dict:
        return next(c for c in self.summary()["checks"] if c["check"] == name)

    def check_after(self, _run, name: str) -> dict:
        """The check's report (for assertion messages and to read a run's findings)."""
        return self.check(name)

    def commit(self, msg: str = "change") -> None:
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-qm", msg)

    def cleanup(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self.p = Project()

    def tearDown(self):
        self.p.cleanup()

    def test_second_run_changes_nothing(self):
        out = subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(self.p.dir), "--codeowner", "@owner"],
                             capture_output=True, text=True)
        report = json.loads(out.stdout)
        self.assertFalse(report["changed"], report)
        self.assertEqual(report["conflicts"], [])

    def test_dry_run_writes_nothing(self):
        fresh = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(self.p.dir, fresh / "p", ignore=shutil.ignore_patterns("tools", "quality", ".github", "AGENTS.md"))
            before = sorted(str(x) for x in (fresh / "p").rglob("*"))
            out = subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(fresh / "p"), "--dry-run"], capture_output=True, text=True)
            self.assertIn('"dry_run": true', out.stdout)
            self.assertEqual(before, sorted(str(x) for x in (fresh / "p").rglob("*")))
        finally:
            shutil.rmtree(fresh, ignore_errors=True)

    def test_user_edit_is_a_conflict_not_an_overwrite(self):
        wf = self.p.dir / ".github/workflows/weekly.yml"
        wf.write_text(wf.read_text() + "# local change\n")
        out = subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(self.p.dir)], capture_output=True, text=True)
        report = json.loads(out.stdout)
        self.assertIn(".github/workflows/weekly.yml", [c["path"] for c in report["conflicts"]])
        self.assertTrue(wf.read_text().endswith("# local change\n"))

    def test_approved_policy_survives_reinstall(self):
        self.p.config(checks__coverage__diffMinPercent=85)
        subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(self.p.dir)], capture_output=True, text=True)
        self.assertEqual(json.loads(self.p.config_path.read_text())["checks"]["coverage"]["diffMinPercent"], 85)

    def test_unknown_project_needs_mapping(self):
        bare = Path(tempfile.mkdtemp())
        try:
            out = subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(bare)], capture_output=True, text=True)
            self.assertEqual(out.returncode, 3)
            self.assertEqual(json.loads(out.stdout)["status"], "needs_mapping")
            self.assertEqual(list(bare.iterdir()), [])
        finally:
            shutil.rmtree(bare, ignore_errors=True)

    def test_git_hooks_chain_existing_hook(self):
        hook = self.p.dir / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\necho mine\n")
        hook.chmod(0o755)
        subprocess.run([sys.executable, "-I", str(INSTALLER), "--project", str(self.p.dir), "--hooks", "git"], capture_output=True, text=True)
        self.assertTrue((self.p.dir / ".git/hooks/pre-commit.tezca-chained").read_text().endswith("echo mine\n"))
        self.assertIn("quality\" hook git-pre-commit", hook.read_text())

    def test_catalog_skips_entries_whose_version_is_missing(self):
        toml = self.p.dir / "gradle/libs.versions.toml"
        self.assertIn('compose-uiTestJunit4 = { module = "org.jetbrains.compose.ui:ui-test-junit4", version.ref = "composeMultiplatform" }', toml.read_text())


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.p = Project()

    def tearDown(self):
        self.p.cleanup()

    def test_dependencies_findings(self):
        toml = self.p.dir / "gradle/libs.versions.toml"
        toml.write_text(toml.read_text().replace('kotlin = "2.4.20"', 'kotlin = "2.4.+"'))
        write(self.p.dir, "feature/profile/build.gradle.kts", 'dependencies {\n    implementation("com.squareup:okio:3.9.0")\n}\n')
        write(self.p.dir, ".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n")
        r = self.p.quality("dependencies")
        self.assertEqual(r.returncode, 1, r.stdout)
        rules = {f["ruleId"] for f in self.p.check("dependencies")["findings"]}
        self.assertEqual(rules, {"KMP-DEP-001", "KMP-DEP-002", "KMP-DEP-005"})

    def test_generated_workflows_are_pinned_and_dependabot_complete(self):
        r = self.p.quality("dependencies")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_policy_protected_suppression_and_deleted_test(self):
        cfg = self.p.dir / "tools/quality/detekt.yml"
        cfg.write_text(cfg.read_text() + "\n# relax\n")
        calc = self.p.dir / "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Calc.kt"
        calc.write_text(calc.read_text().replace("fun add", '@Suppress("MagicNumber")\nfun add'))
        (self.p.dir / "feature/profile/src/commonTest/kotlin/com/acme/feature/profile/CalcTest.kt").unlink()
        self.p.commit()
        r = self.p.quality("policy")
        self.assertEqual(r.returncode, 1, r.stdout)
        rules = {f["ruleId"] for f in self.p.check("policy")["findings"]}
        self.assertEqual(rules, {"KMP-POL-001", "KMP-POL-002", "KMP-POL-003"})
        approved = self.p.quality("policy", env={"TEZCA_POLICY_APPROVED": "true"})
        self.assertEqual(approved.returncode, 0, approved.stdout)

    def test_policy_bootstrap_is_not_flagged(self):
        # The base (first commit) has no tools/quality: the change that introduces the policy isn't a violation.
        r = self.p.quality("policy", "--base", "HEAD~1")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(any("bootstrap" in n for n in self.p.check("policy")["notes"]))

    def test_lint_parses_detekt_checkstyle(self):
        sample = (FIXTURES / "reports/detekt-sample.xml").read_text().replace("__ROOT__/x", "__ROOT__/feature/profile")
        self.p.plan({"detekt": {"rc": 1, "files": {"feature/profile/build/reports/detekt/detekt.xml": sample}}})
        r = self.p.quality("lint", "--full")
        self.assertEqual(r.returncode, 1)
        rules = {f["ruleId"] for f in self.p.check("lint")["findings"]}
        self.assertIn("KMP-LINT-NoWildcardImports", rules)
        self.assertIn("KMP-LINT-MagicNumber", rules)

    def test_architecture_findings_file(self):
        findings = {"findings": [{"ruleId": "KMP-ARCH-002", "path": "feature/profile/X.kt", "line": 3, "message": "injects Repo"}],
                    "rulesChecked": ["KMP-ARCH-002"]}
        self.p.plan({"test": {"rc": 1, "files": {"tools/quality/architecture/build/quality/architecture-findings.json": json.dumps(findings)}}})
        r = self.p.quality("architecture")
        self.assertEqual(r.returncode, 1)
        self.assertIn("KMP-ARCH-002 feature/profile/X.kt:3", r.stdout)

    def test_architecture_without_findings_file_is_a_failure(self):
        self.p.plan({"test": {"rc": 1, "stdout": "e: compilation error"}})
        r = self.p.quality("architecture")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.p.check("architecture")["findings"][0]["ruleId"], "KMP-RUN-003")

    def junit(self, failures: int, tests: int) -> str:
        cases = "".join(f'<testcase classname="com.acme.CalcTest" name="t{i}">' + ('<failure message="expected 3">trace</failure>' if i < failures else "")
                        + "</testcase>" for i in range(tests))
        return f'<testsuite name="CalcTest" tests="{tests}" failures="{failures}">{cases}</testsuite>'

    def test_failing_and_empty_test_suites(self):
        path = "feature/profile/build/test-results/testAndroidHostTest/TEST-com.acme.CalcTest.xml"
        self.p.plan({"testAndroidHostTest": {"rc": 1, "files": {path: self.junit(1, 2)}}})
        self.assertEqual(self.p.quality("test").returncode, 1)
        self.assertEqual(self.p.check("test")["findings"][0]["ruleId"], "KMP-TEST-001")
        (self.p.dir / path).unlink()
        self.p.plan({"testAndroidHostTest": {"rc": 0}})
        self.assertEqual(self.p.quality("test").returncode, 1)
        self.assertEqual(self.p.check("test")["findings"][0]["ruleId"], "KMP-TEST-002")

    def test_timeout_is_reported(self):
        self.p.config(checks__test__timeoutSeconds=1)
        self.p.plan({"testAndroidHostTest": {"sleep": 3}})
        self.assertEqual(self.p.quality("test").returncode, 1)
        self.assertEqual(self.p.check("test")["findings"][0]["ruleId"], "KMP-RUN-002")

    def test_apple_on_linux_is_unavailable_not_skipped(self):
        if sys.platform == "darwin":
            self.skipTest("runs on macOS")
        r = self.p.quality("test", "--platform", "apple")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.p.check("test-apple")["status"], "UNAVAILABLE")

    def test_missing_gradle_is_unavailable(self):
        (self.p.dir / "gradlew").unlink()
        r = self.p.quality("lint", "--full")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.p.summary()["checks"][0]["status"], "UNAVAILABLE")

    def coverage_xml(self, covered_lines: set[int]) -> str:
        lines = "".join(f'<line nr="{n}" mi="{0 if n in covered_lines else 2}" ci="{2 if n in covered_lines else 0}" mb="0" cb="0"/>' for n in (3, 4))
        return (f'<report name="k"><package name="com/acme/feature/profile"><sourcefile name="Calc.kt">{lines}</sourcefile></package>'
                f'<counter type="LINE" missed="{2 - len(covered_lines)}" covered="{len(covered_lines)}"/></report>')

    def test_diff_coverage(self):
        calc = self.p.dir / "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Calc.kt"
        calc.write_text(calc.read_text().replace("return a + b", "val s = a + b\n    return s"))
        self.p.commit()
        report = "feature/profile/build/reports/kover/report.xml"
        self.p.plan({"koverXmlReport": {"files": {report: self.coverage_xml(set())}}})
        self.assertEqual(self.p.quality("coverage").returncode, 1)
        cov = self.p.check("coverage")
        self.assertEqual(cov["findings"][0]["ruleId"], "KMP-COV-001")
        self.assertEqual(cov["metrics"]["diffCoverage"], 0.0)
        self.p.plan({"koverXmlReport": {"files": {report: self.coverage_xml({3, 4})}}})
        self.assertEqual(self.p.quality("coverage").returncode, 0)
        self.assertEqual(self.p.check("coverage")["metrics"]["diffCoverage"], 100.0)

    def test_no_changed_lines_is_not_a_fake_pass(self):
        self.p.plan({"koverXmlReport": {"files": {"feature/profile/build/reports/kover/report.xml": self.coverage_xml(set())}}})
        self.assertEqual(self.p.quality("coverage").returncode, 0)
        self.assertTrue(any("not applicable" in n for n in self.p.check("coverage")["notes"]))

    def test_mutation_unavailable_is_informative_until_required(self):
        r = self.p.quality("mutation")
        self.assertEqual(r.returncode, 0, r.stdout)
        m = self.p.check("mutation")
        self.assertEqual((m["status"], m["required"]), ("UNAVAILABLE", False))
        self.p.config(checks__mutation__required=True)
        self.assertEqual(self.p.quality("mutation").returncode, 1)

    def stryker(self, statuses: list[str]) -> str:
        mutants = [{"id": str(i), "mutatorName": "ConditionalsBoundary", "replacement": "<=", "status": s,
                    "location": {"start": {"line": 4, "column": 1}, "end": {"line": 4, "column": 9}}} for i, s in enumerate(statuses)]
        return json.dumps({"schemaVersion": "2", "thresholds": {"high": 80, "low": 60},
                           "files": {"feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Calc.kt": {"language": "kotlin", "source": "", "mutants": mutants}}})

    def test_mutation_score_formula_and_zero_mutants(self):
        self.p.config(checks__mutation__modules=[":feature:profile"], checks__mutation__minScore=60)
        out = "feature/profile/build/reports/mutkt/mutation-report.json"
        self.p.plan({"mutkt": {"files": {out: self.stryker(["Killed", "Survived", "NoCoverage", "Timeout", "RuntimeError"])}}})
        self.p.quality("mutation")
        m = self.p.check("mutation")
        self.assertEqual(m["metrics"]["score"], 33.33)   # 1 killed / (1 + 1 survived + 1 no coverage)
        self.assertEqual(m["status"], "FAIL")
        self.assertEqual({f["ruleId"] for f in m["findings"]}, {"KMP-MUT-001"})
        self.p.plan({"mutkt": {"files": {out: self.stryker([])}}})
        self.p.quality("mutation")
        self.assertEqual(self.p.check("mutation")["status"], "NOT_APPLICABLE")

    def test_snapshots_disabled_in_app_and_na_in_sdk(self):
        self.p.quality("snapshots")
        self.assertEqual(self.p.check("snapshots")["status"], "UNAVAILABLE")
        sdk = Project("sdk")
        try:
            sdk.quality("snapshots")
            self.assertEqual(sdk.check("snapshots")["status"], "NOT_APPLICABLE")
        finally:
            sdk.cleanup()

    def test_record_is_refused_in_ci(self):
        self.assertEqual(self.p.quality("ci", "--record").returncode, 2)

    def test_reports_carry_schema_and_redact_secrets(self):
        self.p.plan({"testAndroidHostTest": {"rc": 1, "stdout": "token=ghp_abcdefghijklmnopqrstuvwxyz0123"}})
        self.p.quality("test")
        s = self.p.summary()
        for key in ("schemaVersion", "commit", "baseSha", "scope", "status", "checks"):
            self.assertIn(key, s)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz0123", (self.p.dir / "quality-reports/logs/test.log").read_text())

    def test_explain(self):
        r = self.p.quality("explain", "KMP-ARCH-002")
        self.assertEqual(r.returncode, 0)
        self.assertIn("use cases", r.stdout)


class HookTest(unittest.TestCase):
    def setUp(self):
        self.p = Project()

    def tearDown(self):
        self.p.cleanup()

    def test_stop_hook_rounds(self):
        start = self.p.quality("hook", "session-start", stdin=json.dumps({"session_id": "s1"}))
        self.assertIn("quality gates", start.stdout)
        # No relevant change: no check runs, nothing is printed.
        r = self.p.quality("hook", "stop", stdin=json.dumps({"session_id": "s1"}))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))
        self.assertFalse((self.p.dir / "fake-gradle-calls.txt").exists())
        # A code change with a failing check blocks twice, then lets the agent stop with a warning.
        write(self.p.dir, "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/New.kt", "package com.acme.feature.profile\n")
        self.p.plan({"detekt": {"rc": 1, "stdout": "boom"}})
        for _ in range(2):
            out = json.loads(self.p.quality("hook", "stop", stdin=json.dumps({"session_id": "s1"})).stdout)
            self.assertEqual(out["decision"], "block")
            self.assertIn("Quality gate failed", out["reason"])
        last = json.loads(self.p.quality("hook", "stop", stdin=json.dumps({"session_id": "s1", "stop_hook_active": True})).stdout)
        self.assertIn("systemMessage", last)
        self.assertIn("Do not claim success", last["systemMessage"])

    def test_pre_tool_denies_policy_edits(self):
        target = str(self.p.dir / "tools/quality/config.json")
        out = json.loads(self.p.quality("hook", "pre-tool", stdin=json.dumps({"tool_input": {"file_path": target}})).stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        ok = self.p.quality("hook", "pre-tool", stdin=json.dumps({"tool_input": {"file_path": str(self.p.dir / "feature/x.kt")}}))
        self.assertEqual(ok.stdout.strip(), "")


class TrustedPolicyTest(unittest.TestCase):
    def test_pr_cannot_relax_policy(self):
        p = Project()
        try:
            trusted = Path(tempfile.mkdtemp())
            shutil.copytree(p.dir / "tools", trusted / "tools")
            cfg = p.dir / "tools/quality/config.json"
            relaxed = json.loads(cfg.read_text())
            relaxed["checks"]["coverage"]["diffMinPercent"] = 1
            cfg.write_text(json.dumps(relaxed))
            p.commit("relax")
            r = subprocess.run([sys.executable, "-I", str(trusted / "tools/quality/quality.py"), "--root", str(p.dir),
                                "policy", "--trusted", str(trusted)], cwd=p.dir, capture_output=True, text=True,
                               env={**os.environ, "CI": "true"})
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertEqual(json.loads(cfg.read_text())["checks"]["coverage"]["diffMinPercent"], 70)   # base value restored
            self.assertIn("KMP-POL-001", r.stdout)
        finally:
            p.cleanup()



def run_trusted(p: Project, trusted: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(trusted / "tools/quality/quality.py"), "--root", str(p.dir), *args,
                           "--trusted", str(trusted)], cwd=p.dir, capture_output=True, text=True,
                          env={**os.environ, "CI": "true", "TEZCA_POLICY_APPROVED": "", **(env or {})})


class ReviewFixesTest(unittest.TestCase):
    """Cases from the review of PR #1: each one was a false green or a false red."""

    def setUp(self):
        self.p = Project()
        self.calc = self.p.dir / "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Calc.kt"

    def tearDown(self):
        self.p.cleanup()

    def engine(self, code: str) -> str:
        script = f"import sys; from pathlib import Path; sys.path.insert(0, {str(self.p.dir / 'tools/quality')!r}); import quality as q\n{code}"
        return subprocess.run([sys.executable, "-I", "-c", script], cwd=self.p.dir, capture_output=True, text=True, check=True).stdout.strip()

    # critical 1
    def test_pr_cannot_approve_itself_with_a_baseline(self):
        trusted = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(self.p.dir / "tools", trusted / "tools")
            self.calc.write_text(self.calc.read_text().replace("fun add", '@Suppress("MagicNumber")\nfun add'))
            self.p.commit("suppress")
            sup = next(f for f in self.p.check_after(self.p.quality("policy"), "policy")["findings"] if f["ruleId"] == "KMP-POL-002")
            keys = [f"KMP-POL-002|{sup['path']}|{sup['message']}", "KMP-POL-001|tools/quality/baseline/findings.json|"
                    "protected quality file changed; it needs a human review (label quality-policy-approved in CI)"]
            write(self.p.dir, "tools/quality/baseline/findings.json", json.dumps({"keys": keys, "counts": {k: 9 for k in keys}}))
            write(self.p.dir, "tools/quality/baseline/detekt/feature/profile.xml", "<SmellBaseline/>")
            self.p.commit("baseline")
            r = run_trusted(self.p, trusted, "policy")
            self.assertEqual(r.returncode, 1, r.stdout)
            rules = {f["ruleId"] for f in self.p.check("policy")["findings"] if not f["baselined"]}
            self.assertEqual(rules, {"KMP-POL-001", "KMP-POL-002"})
            # The PR's own baseline files are not used: the base has none.
            self.assertFalse((self.p.dir / "tools/quality/baseline/findings.json").exists())
            self.assertFalse((self.p.dir / "tools/quality/baseline/detekt/feature/profile.xml").exists())
        finally:
            shutil.rmtree(trusted, ignore_errors=True)

    def test_baseline_counts_occurrences(self):
        found = [{"ruleId": "KMP-ARCH-005", "path": "feature/profile/X.kt", "line": n, "message": "uses Dispatchers.IO"} for n in (3, 9)]
        self.p.plan({"test": {"files": {"tools/quality/architecture/build/quality/architecture-findings.json":
                                        json.dumps({"findings": found, "rulesChecked": ["KMP-ARCH-005"]})}}})
        key = "KMP-ARCH-005|feature/profile/X.kt|uses Dispatchers.IO"
        write(self.p.dir, "tools/quality/baseline/findings.json", json.dumps({"counts": {key: 1}}))
        self.assertEqual(self.p.quality("architecture").returncode, 1)
        self.assertEqual([f["baselined"] for f in self.p.check("architecture")["findings"]], [True, False])
        write(self.p.dir, "tools/quality/baseline/findings.json", json.dumps({"counts": {key: 2}}))
        self.assertEqual(self.p.quality("architecture").returncode, 0)

    # critical 2 is in ci.yml (push approval from the merged PR); the engine side is the env switch.
    def test_policy_on_push_follows_the_approval_it_is_given(self):
        (self.p.dir / "tools/quality/detekt.yml").write_text("# relaxed\n")
        self.p.commit("policy change")
        env = {"CI": "true"}
        self.assertEqual(self.p.quality("policy", "--base", "HEAD~1", env={**env, "TEZCA_POLICY_APPROVED": "false"}).returncode, 1)
        self.assertEqual(self.p.quality("policy", "--base", "HEAD~1", env={**env, "TEZCA_POLICY_APPROVED": "true"}).returncode, 0)

    # important: lambda names
    def test_checks_without_gradle_are_required_and_unavailable(self):
        (self.p.dir / "gradlew").unlink()
        r = self.p.quality("test")
        self.assertEqual(r.returncode, 1, r.stdout)
        t = self.p.check("test")
        self.assertEqual((t["status"], t["required"]), ("UNAVAILABLE", True))
        r = self.p.quality("ci", "--platform", "apple")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual({c["check"] for c in self.p.summary()["checks"]}, {"test-apple", "apple-build"})

    # important: lint evidence
    def test_lint_without_a_report_is_not_a_pass(self):
        stale = self.p.dir / "feature/profile/build/reports/detekt/detekt.xml"
        write(self.p.dir, stale.relative_to(self.p.dir).as_posix(), '<checkstyle version="4.3"></checkstyle>')
        self.p.plan({"detekt": {"rc": 0}})
        r = self.p.quality("lint", "--full")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual({f["ruleId"] for f in self.p.check("lint")["findings"]}, {"KMP-RUN-003"})
        self.assertFalse(stale.exists())   # the stale report was not read
        clean = '<checkstyle version="4.3"></checkstyle>'
        self.p.plan({"detekt": {"files": {"feature/profile/build/reports/detekt/detekt.xml": clean,
                                          "shared/build/reports/detekt/detekt.xml": clean}}})
        self.assertEqual(self.p.quality("lint", "--full").returncode, 0)

    # important: untracked files and line numbers
    def test_untracked_files_are_checked(self):
        write(self.p.dir, "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/New.kt",
              'package com.acme.feature.profile\n\n@Suppress("MagicNumber")\nfun n() = 7\n')
        self.assertEqual(self.p.quality("policy").returncode, 1)
        self.assertEqual({f["ruleId"] for f in self.p.check("policy")["findings"]}, {"KMP-POL-002"})

    def test_local_diff_uses_working_tree_line_numbers(self):
        self.calc.write_text(self.calc.read_text().replace("return a + b", "val s = a + b\n    return s"))
        self.p.commit()
        self.calc.write_text(self.calc.read_text().replace("package com.acme.feature.profile\n", "package com.acme.feature.profile\n// a\n// b\n"))
        lines = "".join(f'<line nr="{n}" mi="0" ci="1" mb="0" cb="0"/>' for n in (6, 7))
        xml = (f'<report name="k"><package name="com/acme/feature/profile"><sourcefile name="Calc.kt">{lines}</sourcefile></package>'
               '<counter type="LINE" missed="0" covered="2"/></report>')
        self.p.plan({"koverXmlReport": {"files": {"feature/profile/build/reports/kover/report.xml": xml,
                                                  "shared/build/reports/kover/report.xml": '<report name="s"/>'}}})
        self.assertEqual(self.p.quality("coverage").returncode, 0, self.p.check_after(None, "coverage"))
        cov = self.p.check("coverage")["metrics"]
        self.assertEqual((cov["changedExecutableLines"], cov["diffCoverage"]), (2, 100.0))

    # important: unmeasured code
    def test_changed_module_without_coverage_report_fails(self):
        self.calc.write_text(self.calc.read_text().replace("return a + b", "val s = a + b\n    return s"))
        self.p.commit()
        self.p.plan({"koverXmlReport": {"files": {"shared/build/reports/kover/report.xml": '<report name="s"/>'}}})
        self.assertEqual(self.p.quality("coverage").returncode, 1)
        cov = self.p.check("coverage")
        self.assertEqual([f["ruleId"] for f in cov["findings"]], ["KMP-RUN-003"])
        self.assertTrue(any("without coverage data" in n for n in cov["notes"]))

    # important: fingerprint
    def test_fingerprint_sees_every_edit_of_the_first_file(self):
        code = f"print(q.fingerprint(Path({str(self.p.dir)!r})))"
        self.calc.write_text(self.calc.read_text() + "\n// one\n")
        first = self.engine(code)
        self.calc.write_text(self.calc.read_text() + "\n// two\n")
        self.assertNotEqual(first, self.engine(code))
        named = self.p.dir / "feature/profile/src/commonMain/kotlin/com/acme/feature/profile/Ñame with space.kt"
        named.write_text("package x\n")
        before = self.engine(code)
        named.write_text("package y\n")
        self.assertNotEqual(before, self.engine(code))

    # important: template suppression
    def test_room_constructor_suppression_is_allowed(self):
        self.calc.write_text(self.calc.read_text() + '\n@Suppress("KotlinNoActualForExpect")\nexpect object C\n')
        self.assertEqual(self.p.quality("policy").returncode, 0, self.p.check_after(None, "policy"))
        self.calc.write_text(self.calc.read_text() + '\n@Suppress("KotlinNoActualForExpect", "MagicNumber")\nval x = 1\n')
        self.assertEqual(self.p.quality("policy").returncode, 1)

    # important: moved tests
    def test_moving_a_test_is_not_deleting_it(self):
        old = self.p.dir / "feature/profile/src/commonTest/kotlin/com/acme/feature/profile/CalcTest.kt"
        body = "\n".join(f"    @Test fun case{i}() = assertEquals({i}, add({i}, 0))" for i in range(12))
        old.write_text(f"package com.acme.feature.profile\n\nimport kotlin.test.*\n\nclass CalcTest {{\n{body}\n}}\n")
        self.p.commit("tests")
        git(self.p.dir, "update-ref", "refs/remotes/origin/main", "HEAD")
        new = self.p.dir / "feature/profile/src/commonTest/kotlin/com/acme/feature/profile/math/CalcTest.kt"
        new.parent.mkdir(parents=True)
        git(self.p.dir, "mv", str(old), str(new))
        new.write_text(new.read_text().replace("package com.acme.feature.profile\n", "package com.acme.feature.profile.math\n"))
        self.p.commit("move")
        self.assertEqual(self.p.quality("policy").returncode, 0, self.p.check_after(None, "policy"))
        new.unlink()
        self.p.commit("delete")
        self.assertEqual(self.p.quality("policy").returncode, 1)
        self.assertEqual({f["ruleId"] for f in self.p.check("policy")["findings"]}, {"KMP-POL-003"})

    # important: wiring
    def test_quality_wiring_in_build_files_is_policy(self):
        build = self.p.dir / "build.gradle.kts"
        build.write_text(build.read_text() + "\n// an ordinary change\n")
        self.assertEqual(self.p.quality("policy").returncode, 0, self.p.check_after(None, "policy"))
        build.write_text(build.read_text().replace('pluginManager.apply("kmp.quality")', "// off"))
        self.assertEqual(self.p.quality("policy").returncode, 1)
        self.assertEqual({(f["ruleId"], f["path"]) for f in self.p.check("policy")["findings"]}, {("KMP-POL-004", "build.gradle.kts")})

    # important: memory
    def test_gradle_memory_goes_to_the_daemon(self):
        write(self.p.dir, "gradle.properties", "org.gradle.jvmargs=-Xmx6g -Dfile.encoding=UTF-8\nkotlin.daemon.jvmargs=-Xmx4g\n")
        self.p.plan({"detekt": {"rc": 0}})
        self.p.quality("lint", "--full")
        calls = (self.p.dir / "fake-gradle-calls.txt").read_text()
        self.assertIn("-Dorg.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8", calls)
        self.assertIn("-Pkotlin.compiler.execution.strategy=in-process", calls)
        self.assertIn("-Pkotlin.daemon.jvmargs=-Xmx1536m", calls)
        self.assertNotIn("-Xmx6g", calls)

    # extra: Codex apply_patch and relative paths
    def test_pre_tool_reads_patch_headers(self):
        patch = "*** Begin Patch\n*** Update File: tools/quality/config.json\n@@\n-a\n+b\n*** End Patch\n"
        for tool_input in ({"input": patch}, {"command": ["apply_patch", patch]}, {"path": "tools/quality/rules.json"}):
            out = self.p.quality("hook", "pre-tool", stdin=json.dumps({"cwd": str(self.p.dir), "tool_input": tool_input})).stdout
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny", tool_input)
        ok = self.p.quality("hook", "pre-tool", stdin=json.dumps({"tool_input": {"input": patch.replace("tools/quality/config.json", "feature/x.kt")}}))
        self.assertEqual(ok.stdout.strip(), "")

    # extra: pre-push with several refs
    def test_pre_push_checks_every_ref(self):
        (self.p.dir / "tools/quality/detekt.yml").write_text("# relaxed\n")
        self.p.commit("policy change")
        head, parent = git(self.p.dir, "rev-parse", "HEAD"), git(self.p.dir, "rev-parse", "HEAD~1")
        cfg = json.loads(self.p.config_path.read_text())
        for name, check in cfg["checks"].items():
            check["required"] = name == "policy"
        self.p.config_path.write_text(json.dumps(cfg))
        stdin = f"refs/heads/a {head} refs/heads/a {head}\nrefs/heads/b {head} refs/heads/b {parent}\n"
        self.assertEqual(self.p.quality("hook", "git-pre-push", stdin=stdin).returncode, 1)


if __name__ == "__main__":
    unittest.main()
