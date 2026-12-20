#!/usr/bin/env python3
"""End-to-end check of the Konsist rules and the detekt profile (needs JDK 17+, Gradle 8+ and Maven Central).

    python3 -I tests/quality/run_architecture_fixtures.py [--gradle gradle]

1. Renders a fresh app project and SDK project with start-kmp's scaffold.py + new-feature.
2. Runs tools/quality/architecture against each: a clean project must have zero findings, also with
   CI's trusted policy copy in .tezca-trusted/ (dot directories are never sources).
3. Copies tests/quality/fixtures/violations/<mode> over the projects: every rule listed in
   expected.json must fire, also once .tezca-kmp.json lists no features (they come from feature/*/ and
   settings.gradle.kts too). Prints a table and exits 1 on any mismatch.
4. Runs detekt with tools/quality/detekt.yml on the fresh projects (must be clean) and on a file
   with a wildcard import and a magic number (must report both).
The harness build (tests/quality/harness) only contains the architecture module, so no Android SDK
is needed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILLS = REPO / "skills"
HERE = Path(__file__).resolve().parent
ARCH = SKILLS / "add-validators" / "assets" / "project" / "tools" / "quality" / "architecture"


def render(work: Path, mode: str) -> Path:
    dest = work / mode
    (dest / "iosApp" / "Configuration").mkdir(parents=True)
    (dest / "iosApp" / "Configuration" / "Config.xcconfig").touch()
    (dest / "gradle.properties").touch()
    base = "com.acme.gym" if mode == "app" else "com.acme.fit"
    name = "KratosGym" if mode == "app" else "FitCore"
    run([sys.executable, "-I", str(SKILLS / "start-kmp/scripts/scaffold.py"), "--mode", mode, "--dest", str(dest),
         "--base-package", base, "--app-name", name, "--sdk-module", "shared"])
    cfg = {"mode": mode, "basePackage": base, "rootModule": ":shared", "sdkName": None if mode == "app" else "FitCoreSdk",
           "sdkFacade": None if mode == "app" else "FitCore", "features": [], "pluginVersion": "0.2.0"}
    (dest / ".tezca-kmp.json").write_text(json.dumps(cfg), encoding="utf-8")
    features = ["user-profile", "payments"] if mode == "app" else ["workouts"]
    for feature in features:
        run([sys.executable, "-I", str(SKILLS / "new-feature/scripts/new_feature.py"), "--project", str(dest), "--name", feature])
    (dest / "tools/quality").mkdir(parents=True)
    (dest / "tools/quality/config.json").write_text(json.dumps({"mode": mode, "basePackage": base, "features": features}), encoding="utf-8")
    return dest


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if proc.returncode != 0 and kw.get("check", True):
        raise SystemExit(f"command failed: {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}")
    return proc


def architecture(gradle: str, harness: Path, project: Path) -> list[dict]:
    findings = harness / "arch" / "build" / "quality" / "architecture-findings.json"
    findings.unlink(missing_ok=True)
    subprocess.run([gradle, "--console=plain", "-q", "-ParchDir=arch", f"-Ptezca.quality.root={project}", ":quality-architecture:test"],
                   cwd=harness, capture_output=True, text=True, timeout=1800)
    if not findings.exists():
        raise SystemExit("architecture tests produced no findings file (compile error?)")
    return json.loads(findings.read_text(encoding="utf-8"))["findings"]


def detekt(gradle: str, harness: Path, project: Path) -> set[str]:
    report = harness / "build" / "reports" / "detekt" / "detekt.xml"
    report.unlink(missing_ok=True)
    config = SKILLS / "add-validators/assets/project/tools/quality/detekt.yml"
    subprocess.run([gradle, "--console=plain", "-q", f"-Ptarget={project}", f"-Pconfig={config}", "detekt"],
                   cwd=harness, capture_output=True, text=True, timeout=1800)
    if not report.exists():
        raise SystemExit("detekt produced no report (invalid config?)")
    import xml.etree.ElementTree as ET
    return {e.get("source", "").split(".")[-1] for e in ET.parse(report).iter("error")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gradle", default="gradle")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="tezca-arch-"))
    harness = work / "harness"
    shutil.copytree(HERE / "harness", harness)
    shutil.copytree(ARCH, harness / "arch", ignore=shutil.ignore_patterns("build", ".gradle"))
    expected = json.loads((HERE / "fixtures/violations/expected.json").read_text(encoding="utf-8"))
    ok = True
    detekt_harness = work / "detekt-harness"
    shutil.copytree(HERE / "detekt-harness", detekt_harness)
    for mode in ("app", "sdk"):
        project = render(work, mode)
        # CI checks out the base branch's tools/quality into .tezca-trusted/ inside the project.
        shutil.copytree(ARCH.parent, project / ".tezca-trusted/tools/quality", ignore=shutil.ignore_patterns("build", ".gradle"))
        lint = detekt(args.gradle, detekt_harness, project)
        print(f"{mode} detekt clean: {sorted(lint) or 'no findings'}")
        ok &= not lint
        clean = architecture(args.gradle, harness, project)
        print(f"{mode} clean: {len(clean)} findings")
        for f in clean:
            print(f"   UNEXPECTED {f['ruleId']} {f['path']}:{f['line']} {f['message']}")
        ok &= not clean
        shutil.copytree(HERE / "fixtures/violations" / mode, project, dirs_exist_ok=True)
        append = HERE / "fixtures/violations" / mode / "payments-build.append"
        if append.exists():
            build = project / "feature/payments/build.gradle.kts"
            build.write_text(build.read_text(encoding="utf-8") + append.read_text(encoding="utf-8"), encoding="utf-8")
        dirty = architecture(args.gradle, harness, project)
        fired = {f["ruleId"] for f in dirty}
        for rule in expected[mode]:
            status = "ok " if rule in fired else "MISSING"
            ok &= rule in fired
            print(f"{mode} violations: {status} {rule}")
        for f in dirty:
            print(f"   {f['ruleId']} {f['path']}:{f['line']} {f['message']}")
        if mode == "app":
            meta = project / ".tezca-kmp.json"
            data = json.loads(meta.read_text(encoding="utf-8"))
            data["features"] = []
            meta.write_text(json.dumps(data), encoding="utf-8")
            undeclared = {f["ruleId"] for f in architecture(args.gradle, harness, project)}
            status = "ok " if "KMP-ARCH-004" in undeclared else "MISSING"
            ok &= "KMP-ARCH-004" in undeclared
            print(f"{mode} without features in .tezca-kmp.json: {status} KMP-ARCH-004")
    bad = work / "lint-violation"
    (bad / "m/src/commonMain/kotlin/x").mkdir(parents=True)
    (bad / "m/src/commonMain/kotlin/x/Bad.kt").write_text("package x\n\nimport kotlin.collections.*\n\nfun area(r: Int) = r * 37\n")
    fired = detekt(args.gradle, detekt_harness, bad)
    for rule in ("NoWildcardImports", "WildcardImport", "MagicNumber"):
        print(f"detekt violations: {'ok ' if rule in fired else 'MISSING'} {rule}")
        ok &= rule in fired
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
