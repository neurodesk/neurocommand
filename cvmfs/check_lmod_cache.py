#!/usr/bin/env python3
"""Verify that Lmod builds, compiles, reloads, and spiders a module tree cleanly."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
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


def _normalize_terse_spider(stderr: str) -> list[str]:
    return sorted(
        re.sub(r"(/[vV]?[0-9]+(?:\.[0-9]+)*?)(?:\.0)+$", r"\1", line)
        for line in stderr.splitlines()
        if line.strip() and not line.startswith("Rebuilding cache, please wait")
    )


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def _find_user_caches(search_roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for pattern in ("moduleT*.lua*", "spiderT*.lua*"):
            found.extend(sorted(root.rglob(pattern)))
    return found


def _read_cvmfs_int_xattr(cvmfs_root: Path, name: str) -> int | None:
    try:
        return int(os.getxattr(cvmfs_root, name).decode("ascii"))
    except (OSError, ValueError):
        return None


def check_system_cache(
    modules_root: Path,
    *,
    system_cache_rc: Path,
    lmod_init: Path = DEFAULT_LMOD_INIT,
    expect_lmod_major: int | None = None,
    flat: bool = False,
    timeout: int = 180,
    verify_parity: bool = False,
    cvmfs_root: Path | None = None,
    max_cvmfs_downloads: int | None = None,
    max_avail_seconds: float | None = None,
) -> dict[str, object]:
    if not lmod_init.is_file():
        raise RuntimeError(f"Lmod init script not found: {lmod_init}")
    if not system_cache_rc.is_file():
        raise RuntimeError(f"System cache LMOD_RC file not found: {system_cache_rc}")
    entries = resolve_modulepath_entries(modules_root, flat=flat)

    with tempfile.TemporaryDirectory(prefix="lmod-syscache-check-") as temp_dir:
        temp_root = Path(temp_dir)
        home = temp_root / "home"
        xdg_cache = temp_root / "xdg-cache"
        home.mkdir()
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "XDG_CACHE_HOME": str(xdg_cache),
            "MODULEPATH": ":".join(str(path) for path in entries),
            "LMOD_RC": str(system_cache_rc),
            "LMOD_PAGER": "none",
            "LMOD_COLORIZE": "no",
            "LMOD_TERM_WIDTH": "120",
            "LMOD_SHORT_TIME": "0",
        }
        version = _probe_lmod_version(lmod_init, env, timeout)
        if expect_lmod_major is not None:
            major = version.split(".", 1)[0]
            if not major.isdigit() or int(major) != expect_lmod_major:
                raise RuntimeError(
                    f"Expected Lmod major version {expect_lmod_major}, got {version!r}"
                )

        use_tracing = _version_tuple(version) >= (8, 7, 50)
        avail_env = dict(env)
        if use_tracing:
            avail_env["LMOD_TRACING"] = "yes"

        # Measure plain `module avail` first (unlike `--terse avail`, plain `avail`
        # consumes the spider cache without walking modulefile bodies).
        dl_before = (
            _read_cvmfs_int_xattr(cvmfs_root, "user.ndownload")
            if cvmfs_root is not None
            else None
        )
        t_first, _, first_stderr = _run_lmod(lmod_init, "avail", avail_env, timeout)
        dl_after = (
            _read_cvmfs_int_xattr(cvmfs_root, "user.ndownload")
            if cvmfs_root is not None
            else None
        )
        dl_delta = (
            dl_after - dl_before
            if dl_before is not None and dl_after is not None
            else None
        )

        if use_tracing:
            if "Using Cache file:" not in first_stderr:
                raise RuntimeError(
                    "System cache miss: LMOD_TRACING did not report Using Cache file"
                )
            if "Full spider search on" in first_stderr:
                raise RuntimeError(
                    "System cache miss: LMOD_TRACING reported Full spider search"
                )
        else:
            user_caches = _find_user_caches([home, xdg_cache])
            if user_caches:
                raise RuntimeError(
                    "System cache miss: Lmod wrote user cache file(s): "
                    + ", ".join(str(path) for path in user_caches)
                )

        if max_cvmfs_downloads is not None:
            if dl_delta is None:
                raise RuntimeError(
                    f"Could not read user.ndownload xattr from {cvmfs_root}"
                )
            if dl_delta > max_cvmfs_downloads:
                raise RuntimeError(
                    f"First cached avail triggered {dl_delta} CVMFS downloads "
                    f"(limit {max_cvmfs_downloads})"
                )
        if max_avail_seconds is not None and t_first > max_avail_seconds:
            raise RuntimeError(
                f"First cached avail took {t_first:.2f}s (limit {max_avail_seconds:.2f}s)"
            )

        t_second, _, _ = _run_lmod(lmod_init, "avail", env, timeout)
        t_spider, _, cached_spider_stderr = _run_lmod(
            lmod_init, "--quiet --terse spider", env, timeout
        )
        cached_spider_lines = _normalize_terse_spider(cached_spider_stderr)
        if not cached_spider_lines:
            raise RuntimeError(
                "System-cached module --terse spider returned zero modules"
            )
        if not use_tracing and _find_user_caches([home, xdg_cache]):
            raise RuntimeError(
                "System cache miss: repeat avail/spider wrote user cache file(s)"
            )

        parity_seconds = None
        if verify_parity:
            raw_env = dict(env)
            raw_env.pop("LMOD_RC", None)
            raw_env["LMOD_IGNORE_CACHE"] = "1"
            t_raw, _, raw_spider_stderr = _run_lmod(
                lmod_init, "--quiet --terse spider", raw_env, timeout
            )
            parity_seconds = round(t_raw, 2)
            raw_spider_lines = _normalize_terse_spider(raw_spider_stderr)
            if cached_spider_lines != raw_spider_lines:
                raise RuntimeError(
                    "System-cached module --terse spider output differs from LMOD_IGNORE_CACHE=1"
                )

        return {
            "mode": "system-cache",
            "lmod_version": version,
            "modulepath_entries": len(entries),
            "spider_entries": len(cached_spider_lines),
            "first_avail_seconds": round(t_first, 2),
            "second_avail_seconds": round(t_second, 2),
            "spider_seconds": round(t_spider, 2),
            "cvmfs_downloads": dl_delta,
            "parity_seconds": parity_seconds,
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
    parser.add_argument(
        "--system-cache-rc",
        type=Path,
        default=None,
        help="Verify system spider cache consumption using this LMOD_RC file instead of user-cache rebuild.",
    )
    parser.add_argument(
        "--verify-parity",
        action="store_true",
        help="In --system-cache-rc mode, also verify terse avail output matches LMOD_IGNORE_CACHE=1.",
    )
    parser.add_argument(
        "--cvmfs-root",
        type=Path,
        default=None,
        help="CVMFS mount root for measuring user.ndownload delta in --system-cache-rc mode.",
    )
    parser.add_argument(
        "--max-cvmfs-downloads",
        type=int,
        default=None,
        help="Fail if first cached avail triggers more than this many CVMFS downloads.",
    )
    parser.add_argument(
        "--max-avail-seconds",
        type=float,
        default=None,
        help="Fail if first cached avail exceeds this many seconds.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.system_cache_rc is not None:
            summary = check_system_cache(
                args.modules_root,
                system_cache_rc=args.system_cache_rc,
                lmod_init=args.lmod_init,
                expect_lmod_major=args.expect_lmod_major,
                flat=args.flat,
                timeout=args.timeout,
                verify_parity=args.verify_parity,
                cvmfs_root=args.cvmfs_root,
                max_cvmfs_downloads=args.max_cvmfs_downloads,
                max_avail_seconds=args.max_avail_seconds,
            )
        else:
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
    if summary.get("mode") == "system-cache":
        extra = ""
        if summary["cvmfs_downloads"] is not None:
            extra += f" cvmfs_downloads={summary['cvmfs_downloads']}"
        if summary["parity_seconds"] is not None:
            extra += f" parity={summary['parity_seconds']}s"
        print(
            "[OK] Lmod {lmod_version} system cache check passed ({modulepath_entries} MODULEPATH entries): "
            "first_avail={first_avail_seconds}s second_avail={second_avail_seconds}s "
            "spider={spider_seconds}s{extra}".format(extra=extra, **summary)
        )
    else:
        print(
            "[OK] Lmod {lmod_version} cache check passed ({modulepath_entries} MODULEPATH entries, "
            "{cache_bytes} bytes): build={build_seconds}s compiled={compiled_read_seconds}s "
            "raw={raw_read_seconds}s spider={spider_seconds}s".format(**summary)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
