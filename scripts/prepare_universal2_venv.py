#!/usr/bin/env python3
"""Fuse single-arch macOS wheels in the current universal2-Python venv into universal2 wheels.

Allows a macOS Intel (`x86_64`) runner with official `universal2` Python 3.12 to cross-build
native Apple Silicon (`arm64`, M1/M2/M3/M4) PyInstaller bundles via `--target-arch arm64`.
"""

from __future__ import annotations

import importlib.metadata as importlib_metadata
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile


_ARM64_PLATFORMS = [
    "macosx_15_0_arm64",
    "macosx_14_0_arm64",
    "macosx_13_0_arm64",
    "macosx_12_0_arm64",
    "macosx_11_0_arm64",
]
_X86_64_PLATFORMS = [
    "macosx_15_0_x86_64",
    "macosx_14_0_x86_64",
    "macosx_13_0_x86_64",
    "macosx_12_0_x86_64",
    "macosx_11_0_x86_64",
    "macosx_10_15_x86_64",
    "macosx_10_14_x86_64",
    "macosx_10_13_x86_64",
    "macosx_10_9_x86_64",
]


def _lipo_archs(path: Path) -> set[str]:
    proc = subprocess.run(
        ["lipo", "-archs", str(path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return set()
    return {tok.strip() for tok in proc.stdout.split() if tok.strip()}


def _is_macho_ext(path: Path) -> bool:
    if not path.is_file():
        return False
    name = path.name.lower()
    return name.endswith(".so") or name.endswith(".dylib") or ".dylib." in name


def _scan_single_arch_files(site_dirs: list[Path]) -> list[tuple[Path, set[str]]]:
    single: list[tuple[Path, set[str]]] = []
    seen: set[Path] = set()
    for base in site_dirs:
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not _is_macho_ext(item):
                continue
            resolved = item.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            archs = _lipo_archs(resolved)
            if archs and not {"x86_64", "arm64"}.issubset(archs):
                single.append((resolved, archs))
    return single


_SKIP_DISTS: frozenset[str] = frozenset(
    {
        "pkm-agent",
        "delocate",
        "pyinstaller",
        "pyinstaller-hooks-contrib",
        "altgraph",
        "macholib",
        "packaging",
        "setuptools",
        "wheel",
        "pip",
    }
)


def _build_file_to_dist_map() -> dict[Path, tuple[str, str]]:
    mapping: dict[Path, tuple[str, str]] = {}
    for dist in importlib_metadata.distributions():
        name = str(dist.metadata.get("Name") or "").strip()
        version = str(dist.version or "").strip()
        if not name or not version or name.lower() in _SKIP_DISTS:
            continue
        files = dist.files or []
        for f in files:
            try:
                loc = Path(dist.locate_file(f)).resolve()
            except Exception:
                continue
            mapping[loc] = (name, version)
    return mapping


def _download_wheel(spec: str, dest_dir: Path, platforms: list[str], py_ver: str) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--only-binary=:all:",
        "--python-version",
        py_ver,
        "--implementation",
        "cp",
        "--abi",
        f"cp{py_ver.replace('.', '')}",
        "--dest",
        str(dest_dir),
    ]
    for plat in platforms:
        cmd.extend(["--platform", plat])
    cmd.append(spec)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        # Retry allowing abi3 / py3-none wheels
        cmd_alt = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--no-deps",
            "--only-binary=:all:",
            "--python-version",
            py_ver,
            "--dest",
            str(dest_dir),
        ]
        for plat in platforms:
            cmd_alt.extend(["--platform", plat])
        cmd_alt.append(spec)
        proc = subprocess.run(cmd_alt, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to download wheel for {spec} ({platforms[0]}..):\n"
                f"stdout={proc.stdout}\nstderr={proc.stderr}"
            )
    whls = sorted(dest_dir.glob("*.whl"))
    if not whls:
        raise RuntimeError(f"No wheel downloaded for {spec} into {dest_dir}")
    return whls[0]


def _delocate_merge_bin() -> str:
    cand = Path(sys.executable).parent / "delocate-merge"
    if cand.is_file():
        return str(cand)
    return "delocate-merge"


def _fuse_distribution(name: str, version: str, py_ver: str, work_root: Path) -> None:
    spec = f"{name}=={version}"
    dist_dir = work_root / f"{name}-{version}"
    x86_dir = dist_dir / "x86_64"
    arm_dir = dist_dir / "arm64"
    fused_dir = dist_dir / "fused"
    fused_dir.mkdir(parents=True, exist_ok=True)

    print(f"[u2] Downloading x86_64 & arm64 wheels for {spec} ...", flush=True)
    arm_whl = _download_wheel(spec, arm_dir, _ARM64_PLATFORMS, py_ver)
    if "universal2" in arm_whl.name or "py3-none-any" in arm_whl.name:
        target_whl = arm_whl
        print(f"[u2] Already universal2 wheel: {target_whl.name}", flush=True)
    else:
        x86_whl = _download_wheel(spec, x86_dir, _X86_64_PLATFORMS, py_ver)
        if x86_whl.name == arm_whl.name:
            target_whl = x86_whl
            print(f"[u2] Already universal wheel: {target_whl.name}", flush=True)
        else:
            merge_cmd = _delocate_merge_bin()
            print(f"[u2] Merging {x86_whl.name} + {arm_whl.name} via {merge_cmd}", flush=True)
            subprocess.run(
                [merge_cmd, "-w", str(fused_dir), str(x86_whl), str(arm_whl)],
                check=True,
            )
            fused_whls = sorted(fused_dir.glob("*.whl"))
            if not fused_whls:
                raise RuntimeError(f"delocate-merge produced no wheel for {spec}")
            target_whl = fused_whls[0]

    print(f"[u2] Installing {target_whl.name} ...", flush=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--force-reinstall", "--no-deps", str(target_whl)],
        check=True,
    )


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("scripts/prepare_universal2_venv.py only runs on macOS.")

    py_archs = _lipo_archs(Path(sys.executable).resolve())
    # venv symlink/wrapper might point to framework binary; check sys._base_executable too
    if not {"x86_64", "arm64"}.issubset(py_archs):
        base_exe = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        py_archs = _lipo_archs(base_exe)
    print(f"[u2] Python archs: {sorted(py_archs)} ({sys.executable})", flush=True)
    if not {"x86_64", "arm64"}.issubset(py_archs):
        raise SystemExit(
            f"Current Python is not universal2 (found archs={sorted(py_archs)}). "
            "Install the official python.org universal2 macOS installer first."
        )

    paths = sysconfig.get_paths()
    site_dirs = list({Path(paths["purelib"]).resolve(), Path(paths["platlib"]).resolve()})
    single_before = _scan_single_arch_files(site_dirs)
    print(f"[u2] Single-arch Mach-O files before fusion: {len(single_before)}", flush=True)
    if not single_before:
        print("[u2] Virtualenv is already universal2!", flush=True)
        return

    file_map = _build_file_to_dist_map()
    targets: dict[tuple[str, str], list[Path]] = {}
    unmapped: list[tuple[Path, set[str]]] = []
    for path, archs in single_before:
        owner = file_map.get(path)
        if owner is None:
            unmapped.append((path, archs))
        else:
            targets.setdefault(owner, []).append(path)

    print(f"[u2] Distributions to fuse: {sorted(targets.keys())}", flush=True)
    if unmapped:
        print(f"[u2] Skipping unmapped/build-only single-arch files ({len(unmapped)}):", flush=True)
        for p, archs in unmapped[:15]:
            print(f"  - {p} {sorted(archs)}", flush=True)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    with tempfile.TemporaryDirectory() as tmp:
        work_root = Path(tmp)
        for name, version in sorted(targets.keys()):
            _fuse_distribution(name, version, py_ver, work_root)

    file_map_after = _build_file_to_dist_map()
    single_after = _scan_single_arch_files(site_dirs)
    missing_arm64_so = [
        (p, archs)
        for p, archs in single_after
        if p in file_map_after and p.name.lower().endswith(".so") and "arm64" not in archs
    ]
    print(f"[u2] Single-arch Mach-O files after fusion: {len(single_after)}", flush=True)
    for p, archs in single_after[:30]:
        print(f"  - {p} {sorted(archs)}", flush=True)

    if missing_arm64_so:
        msg = "\n".join(f"  - {p} {sorted(archs)}" for p, archs in missing_arm64_so)
        raise SystemExit(f"[u2] ERROR: Extension modules still missing arm64 slice:\n{msg}")
    print("[u2] Virtualenv is ready for PyInstaller --target-arch arm64 & x86_64!", flush=True)


if __name__ == "__main__":
    main()
