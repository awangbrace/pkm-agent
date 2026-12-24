#!/usr/bin/env python3
"""Cross-platform PyInstaller desktop builder & smoke tester for pkm-agent.

Builds a fast-starting `--onedir` bundle (includes optional `.[all]` dependencies:
pypdf, python-docx, python-pptx, reportlab, lark-oapi) and archives it into:
  - Windows: `<output-dir>/pkm-agent-v<version>-<target>.zip`
  - macOS / Linux: `<output-dir>/pkm-agent-v<version>-<target>.tar.gz`
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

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


def _build_bundle(dist_dir: Path, work_dir: Path) -> Path:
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
        "--collect-data",
        "docx",
        "--collect-data",
        "pptx",
        "--collect-data",
        "reportlab",
        "--collect-submodules",
        "lark_oapi",
    ]
    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])
    cmd.append(str(REPO_ROOT / "packaging" / "entry.py"))

    print("[build] Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)

    bundle_root = dist_dir / "pkm-agent"
    if not bundle_root.is_dir():
        raise RuntimeError(f"Expected PyInstaller output directory missing: {bundle_root}")
    return bundle_root


def _locate_executable(bundle_root: Path) -> Path:
    for name in ("pkm-agent.exe", "pkm-agent"):
        cand = bundle_root / name
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Built executable not found in {bundle_root}")


def _run_smoke_tests(bundle_root: Path, version: str) -> None:
    exe = _locate_executable(bundle_root)
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    # 1. Version check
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

    # 2. Bundled templates present
    for tpl_name in ("reference.docx", "slides_master.pptx"):
        matches = list(bundle_root.rglob(tpl_name))
        if not matches:
            raise RuntimeError(f"Bundled template missing in {bundle_root}: {tpl_name}")
    print("[smoke] Bundled templates OK", flush=True)

    # 3. Full CLI demo loop (proves frozen executable spawns _mcp-pkm, loads skills, indexes SQLite)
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

    bundle_root = _build_bundle(dist_dir=dist_dir, work_dir=work_dir)
    if not args.skip_smoke:
        _run_smoke_tests(bundle_root, version=version)

    archive_path = _archive_bundle(bundle_root, version=version, target=args.target, output_dir=output_dir)
    digest = _sha256(archive_path)
    size_mb = archive_path.stat().st_size / (1024 * 1024)
    print(f"[done] Archive: {archive_path} ({size_mb:.1f} MB) sha256={digest}", flush=True)


if __name__ == "__main__":
    main()
