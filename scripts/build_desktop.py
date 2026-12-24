#!/usr/bin/env python3
"""Cross-platform PyInstaller desktop builder & smoke tester for pkm-agent.

Builds a fast-starting `--onedir` bundle (includes optional `.[all]` dependencies:
pypdf, python-docx, python-pptx, reportlab, lark-oapi) and archives it into:
  - Windows: `<output-dir>/pkm-agent-v<version>-<target>.zip`
  - macOS / Linux: `<output-dir>/pkm-agent-v<version>-<target>.tar.gz`

Supports macOS `--target-arch arm64|x86_64|universal2` with strict Mach-O slice
and `codesign --verify` checks for cross-architecture Apple Silicon (M1+) builds.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

_MACHO_MAGICS = (
    b"\xca\xfe\xba\xbe",  # fat / universal Mach-O (big-endian)
    b"\xfe\xed\xfa\xcf",  # 64-bit Mach-O (big-endian)
    b"\xcf\xfa\xed\xfe",  # 64-bit Mach-O (little-endian)
)

HIDDEN_IMPORTS: list[str] = [
    "pkm_agent.cli",
    "pkm_agent.web_ui",
    "pkm_agent.feishu_bot",
    "pkm_agent.feishu_setup",
    "pkm_agent.mcp_server.pkm_server",
    "pkm_agent.mcp_server.feishu_server",
    "pkm_agent.mcp_server.parser",
    "pkm_agent.mcp_server.exporter",
    "pkm_agent.memory",
    "pypdf",
    "docx",
    "pptx",
    "reportlab.pdfbase.cidfonts",
    "reportlab.platypus",
    "reportlab.lib.styles",
    "reportlab.lib.pagesizes",
    "reportlab.lib.colors",
    "reportlab.lib.units",
    "lark_oapi",
]


def _read_version() -> str:
    sys.path.insert(0, str(SRC_DIR))
    try:
        from pkm_agent import __version__

        return str(__version__)
    finally:
        sys.path.pop(0)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _lipo_archs(path: Path) -> set[str]:
    proc = subprocess.run(["lipo", "-archs", str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        return set()
    return {tok.strip() for tok in proc.stdout.split() if tok.strip()}


def _has_macho_magic(path: Path) -> bool:
    if path.suffix.lower() == ".class":
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return head in _MACHO_MAGICS


def _verify_macos_bundle_arch(bundle_root: Path, target_arch: str) -> None:
    exe = _locate_executable(bundle_root)
    if target_arch == "universal2":
        required = {"x86_64", "arm64"}
    else:
        required = {target_arch}

    exe_archs = _lipo_archs(exe)
    if not required.issubset(exe_archs):
        raise RuntimeError(
            f"Main executable {exe} arch mismatch: expected {sorted(required)}, got {sorted(exe_archs)}"
        )

    checked = 0
    bad_arch: list[str] = []
    unsigned: list[str] = []
    for item in sorted(bundle_root.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        if not _has_macho_magic(item):
            continue
        archs = _lipo_archs(item)
        if not archs:
            continue
        checked += 1
        if not required.issubset(archs):
            bad_arch.append(f"{item.relative_to(bundle_root)} -> {sorted(archs)}")
        cs_proc = subprocess.run(
            ["codesign", "--verify", "--strict", str(item)],
            capture_output=True,
            text=True,
        )
        if cs_proc.returncode != 0:
            unsigned.append(f"{item.relative_to(bundle_root)}: {cs_proc.stderr.strip()}")

    if bad_arch:
        raise RuntimeError(
            f"Mach-O files missing required arch {sorted(required)}:\n" + "\n".join(bad_arch[:40])
        )
    if unsigned:
        raise RuntimeError(
            "Mach-O files failed codesign verification:\n" + "\n".join(unsigned[:40])
        )

    print(
        f"[smoke] macOS Mach-O & codesign OK: {checked} binaries verified for {sorted(required)} "
        f"(main exe: {sorted(exe_archs)})",
        flush=True,
    )


def _resign_macos_bundle_if_needed(bundle_root: Path) -> None:
    """Re-sign Mach-O binaries whose original signature fails strict verification (e.g. stripped frameworks)."""
    resigned = 0
    for item in sorted(bundle_root.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        if not _has_macho_magic(item) or not _lipo_archs(item):
            continue
        cs_proc = subprocess.run(
            ["codesign", "--verify", "--strict", str(item)],
            capture_output=True,
            text=True,
        )
        if cs_proc.returncode == 0:
            continue
        subprocess.run(
            ["codesign", "--force", "--sign", "-", "--timestamp=none", str(item)],
            check=True,
        )
        resigned += 1
        print(f"[build] Re-signed Mach-O (ad-hoc): {item.relative_to(bundle_root)}", flush=True)
    if resigned:
        print(f"[build] Re-signed {resigned} Mach-O binary(ies) with ad-hoc signature", flush=True)


def _build_bundle(dist_dir: Path, work_dir: Path, target_arch: str | None = None) -> Path:
    sep = os.pathsep
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        "pkm-agent",
        "--paths",
        str(SRC_DIR),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(work_dir),
        "--add-data",
        f"{REPO_ROOT / 'skills'}{sep}skills",
        "--add-data",
        f"{REPO_ROOT / 'prompts'}{sep}prompts",
        "--add-data",
        f"{REPO_ROOT / 'templates'}{sep}templates",
        "--add-data",
        f"{SRC_DIR / 'pkm_agent' / 'web_assets'}{sep}pkm_agent/web_assets",
        "--collect-data",
        "docx",
        "--collect-data",
        "pptx",
        "--collect-data",
        "reportlab",
        "--collect-submodules",
        "lark_oapi",
    ]
    if sys.platform == "darwin" and target_arch:
        cmd.extend(["--target-arch", target_arch])
    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])
    cmd.append(str(REPO_ROOT / "packaging" / "entry.py"))

    print("[build] Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)

    bundle_root = dist_dir / "pkm-agent"
    if not bundle_root.is_dir():
        raise RuntimeError(f"Expected PyInstaller output directory missing: {bundle_root}")
    if sys.platform == "darwin":
        _resign_macos_bundle_if_needed(bundle_root)
    return bundle_root


def _locate_executable(bundle_root: Path) -> Path:
    for name in ("pkm-agent.exe", "pkm-agent"):
        cand = bundle_root / name
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Built executable not found in {bundle_root}")


def _run_smoke_tests(bundle_root: Path, version: str, target_arch: str | None = None) -> None:
    exe = _locate_executable(bundle_root)
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    # 1. Bundled templates, skills, and prompts present
    for tpl_name in ("reference.docx", "slides_master.pptx"):
        if not list(bundle_root.rglob(tpl_name)):
            raise RuntimeError(f"Bundled template missing in {bundle_root}: {tpl_name}")
    for marker_name in ("SKILL.md", "curate.md", "index.html"):
        if not list(bundle_root.rglob(marker_name)):
            raise RuntimeError(f"Bundled resource missing in {bundle_root}: {marker_name}")
    print("[smoke] Bundled templates/skills/prompts OK", flush=True)

    # 2. macOS Mach-O slice & ad-hoc codesign verification
    if sys.platform == "darwin" and target_arch:
        _verify_macos_bundle_arch(bundle_root, target_arch)

    # Skip native execution only when cross-building arm64 on an Intel macOS host
    host_machine = platform.machine().lower()
    if sys.platform == "darwin" and target_arch == "arm64" and host_machine == "x86_64":
        print(
            "[smoke] Cross-build arm64 on x86_64: skipping CPU execution; Mach-O & codesign verification passed",
            flush=True,
        )
        return

    # 3. Version check
    ver_proc = subprocess.run(
        [str(exe), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )
    if ver_proc.returncode != 0 or f"pkm-agent {version}" not in ver_proc.stdout:
        raise RuntimeError(
            f"Version smoke test failed (rc={ver_proc.returncode}): "
            f"stdout={ver_proc.stdout!r} stderr={ver_proc.stderr!r}"
        )
    print(f"[smoke] Version OK: {ver_proc.stdout.strip()}", flush=True)

    # 4. Full CLI demo loop (proves frozen executable spawns _mcp-pkm, loads skills, indexes SQLite)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        tmp_vault = tmp_root / "vault"
        tmp_state = tmp_root / "state"
        shutil.copytree(REPO_ROOT / "sample_vault", tmp_vault)
        cli_proc = subprocess.run(
            [
                str(exe),
                "cli",
                "--vault",
                str(tmp_vault),
                "--state-dir",
                str(tmp_state),
                "--demo",
                "--auto-approve",
                "--query",
                "请汇总上下文工程要点",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        if cli_proc.returncode != 0:
            raise RuntimeError(
                f"CLI demo smoke test failed (rc={cli_proc.returncode}): "
                f"stdout={cli_proc.stdout!r} stderr={cli_proc.stderr!r}"
            )
        if "research/context_engineering.md" not in cli_proc.stdout:
            raise RuntimeError(
                f"CLI demo output missing expected citation. stdout={cli_proc.stdout!r} stderr={cli_proc.stderr!r}"
            )
        db_file = tmp_state / "knowledge.db"
        if not db_file.is_file():
            raise RuntimeError(f"CLI demo did not create persistent knowledge.db at {db_file}")
    print("[smoke] Frozen CLI + _mcp-pkm + SQLite knowledge.db OK", flush=True)


def _archive_bundle(bundle_root: Path, version: str, target: str, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"pkm-agent-v{version}-{target}"

    if target.startswith("windows"):
        archive_path = output_dir / f"{stem}.zip"
        if archive_path.exists():
            archive_path.unlink()
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(bundle_root.rglob("*")):
                if item.is_file():
                    arcname = Path("pkm-agent") / item.relative_to(bundle_root)
                    zf.write(item, arcname.as_posix())
        return archive_path

    archive_path = output_dir / f"{stem}.tar.gz"
    if archive_path.exists():
        archive_path.unlink()
    with tarfile.open(archive_path, "w:gz") as tf:
        tf.add(bundle_root, arcname="pkm-agent")
    return archive_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and smoke-test pkm-agent desktop executable bundle")
    parser.add_argument("--target", required=True, help="Target label (e.g. macos-arm64, linux-x64, windows-x64)")
    parser.add_argument(
        "--target-arch",
        choices=["x86_64", "arm64", "universal2"],
        default=None,
        help="Optional macOS PyInstaller target architecture (requires universal2 Python)",
    )
    parser.add_argument("--output-dir", default="release-assets", help="Directory for output archive")
    parser.add_argument("--skip-smoke", action="store_true", help="Skip native binary smoke tests")
    args = parser.parse_args()

    version = _read_version()
    build_root = REPO_ROOT / "build" / "desktop" / args.target
    dist_dir = build_root / "dist"
    work_dir = build_root / "work"
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = REPO_ROOT / output_dir

    if build_root.exists():
        shutil.rmtree(build_root)

    bundle_root = _build_bundle(dist_dir=dist_dir, work_dir=work_dir, target_arch=args.target_arch)
    if not args.skip_smoke:
        _run_smoke_tests(bundle_root, version=version, target_arch=args.target_arch)

    archive_path = _archive_bundle(bundle_root, version=version, target=args.target, output_dir=output_dir)
    digest = _sha256(archive_path)
    size_mb = archive_path.stat().st_size / (1024 * 1024)
    print(f"[done] Archive: {archive_path} ({size_mb:.1f} MB) sha256={digest}", flush=True)


if __name__ == "__main__":
    main()
