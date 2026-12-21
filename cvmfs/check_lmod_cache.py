#!/usr/bin/env python3
"""Verify that Lmod builds, compiles, reloads, and spiders a module tree cleanly."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

DEFAULT_MODULES_ROOT = Path("/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules")
DEFAULT_LMOD_INIT = Path("/usr/share/lmod/lmod/init/bash")
ERROR_MARKERS = (
    "stack traceback",
    "luac:",
    "lmod has detected the following error",
    "function or expression too complex",
)


def _find_error_lines(stderr: str) -> list[str]:
    matches = []
    for line in stderr.splitlines():
        lowered = line.lower()
        if any(marker in lowered for marker in ERROR_MARKERS):
            matches.append(line)
    return matches


def _probe_lmod_version(lmod_init: Path, env: dict[str, str], timeout: int) -> str:
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'source {shlex.quote(str(lmod_init))}\nprintf "%s\\n" "${{LMOD_VERSION:-}}"',
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to initialize Lmod from {lmod_init}:\n{result.stdout}{result.stderr}"
        )
    return result.stdout.strip()


def _run_lmod(
    lmod_init: Path,
    action: str,
    env: dict[str, str],
    timeout: int,
) -> tuple[float, str, str]:
    start = time.monotonic()
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"set -e\nsource {shlex.quote(str(lmod_init))}\nmodule {action}\n",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    elapsed = time.monotonic() - start
    errors = _find_error_lines(result.stderr)
    if result.returncode != 0 or errors:
        detail = "\n".join(errors) if errors else (result.stderr or result.stdout)
        raise RuntimeError(
            f"module {action} failed (rc={result.returncode}, {elapsed:.2f}s):\n{detail}"
        )
    return elapsed, result.stdout, result.stderr


def resolve_modulepath_entries(modules_root: Path, *, flat: bool = False) -> list[Path]:
    if not modules_root.is_dir():
        raise RuntimeError(
            f"Modules root does not exist or is not a directory: {modules_root}"
        )
    if flat:
        return [modules_root]
    entries = sorted(path for path in modules_root.iterdir() if path.is_dir())
    if not entries:
        raise RuntimeError(f"No category subdirectories found under {modules_root}")
    return entries


def check_lmod_cache(
    modules_root: Path,
    *,
    lmod_init: Path = DEFAULT_LMOD_INIT,
    expect_lmod_major: int | None = None,
    flat: bool = False,
    timeout: int = 180,
) -> dict[str, object]:
    if not lmod_init.is_file():
        raise RuntimeError(f"Lmod init script not found: {lmod_init}")
    entries = resolve_modulepath_entries(modules_root, flat=flat)

    with tempfile.TemporaryDirectory(prefix="lmod-cache-check-") as temp_dir:
        temp_root = Path(temp_dir)
        home = temp_root / "home"
        xdg_cache = temp_root / "xdg-cache"
        home.mkdir()
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "XDG_CACHE_HOME": str(xdg_cache),
            "MODULEPATH": ":".join(str(path) for path in entries),
            "LMOD_PAGER": "none",
            "LMOD_SHORT_TIME": "0",
        }
        version = _probe_lmod_version(lmod_init, env, timeout)
        if expect_lmod_major is not None:
            major = version.split(".", 1)[0]
            if not major.isdigit() or int(major) != expect_lmod_major:
                raise RuntimeError(
                    f"Expected Lmod major version {expect_lmod_major}, got {version!r}"
                )

        t_build, _, _ = _run_lmod(lmod_init, "avail", env, timeout)

        cache_dirs = [home / ".lmod.d" / ".cache", xdg_cache / "lmod"]
        lua_caches = [
            path
            for cache_dir in cache_dirs
            if cache_dir.is_dir()
            for pattern in ("moduleT.*.lua", "spiderT.*.lua")
            for path in cache_dir.glob(pattern)
        ]
        if not lua_caches:
            raise RuntimeError(
                "Lmod did not write a user spider cache file under "
                + ", ".join(str(path) for path in cache_dirs)
            )

        t_compiled, _, _ = _run_lmod(lmod_init, "avail", env, timeout)

        for cache_dir in cache_dirs:
            if cache_dir.is_dir():
                for compiled in cache_dir.glob("*.luac_*"):
                    compiled.unlink()

        t_raw, _, _ = _run_lmod(lmod_init, "avail", env, timeout)
        t_spider, _, _ = _run_lmod(lmod_init, "spider", env, timeout)

        return {
            "lmod_version": version,
            "modulepath_entries": len(entries),
            "cache_bytes": sum(path.stat().st_size for path in lua_caches),
            "build_seconds": round(t_build, 2),
            "compiled_read_seconds": round(t_compiled, 2),
            "raw_read_seconds": round(t_raw, 2),
            "spider_seconds": round(t_spider, 2),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--modules-root",
        type=Path,
        default=DEFAULT_MODULES_ROOT,
        help=f"Module root directory (default: {DEFAULT_MODULES_ROOT}).",
    )
    parser.add_argument(
        "--lmod-init",
        type=Path,
        default=DEFAULT_LMOD_INIT,
        help=f"Path to Lmod bash init script (default: {DEFAULT_LMOD_INIT}).",
    )
    parser.add_argument(
        "--expect-lmod-major",
        type=int,
        default=None,
        help="Fail unless the initialized Lmod major version matches this integer.",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Put --modules-root directly on MODULEPATH instead of expanding category subdirs.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Per-command timeout in seconds (default: 180).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        summary = check_lmod_cache(
            args.modules_root,
            lmod_init=args.lmod_init,
            expect_lmod_major=args.expect_lmod_major,
            flat=args.flat,
            timeout=args.timeout,
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(
        "[OK] Lmod {lmod_version} cache check passed ({modulepath_entries} MODULEPATH entries, "
        "{cache_bytes} bytes): build={build_seconds}s compiled={compiled_read_seconds}s "
        "raw={raw_read_seconds}s spider={spider_seconds}s".format(**summary)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
