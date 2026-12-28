#!/usr/bin/env python3
"""Build, validate, and publish pre-built Lmod system spider caches on CVMFS."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "neurodesk/transparent-singularity")
)

from artifact_renderer import write_artifact  # noqa: E402
from cvmfs.check_lmod_cache import ERROR_MARKERS  # noqa: E402
from cvmfs.prefetch_filebundles import (  # noqa: E402
    PublisherEnvironmentError,
    container_runtime,
)

SCHEMA_VERSION = 1
CACHE_DIR_NAME = "lmod-cache"
DEFAULT_REPO_ROOT = Path("/cvmfs/neurodesk.ardc.edu.au")
DEFAULT_FAMILIES_PATH = Path(__file__).with_name("lmod_cache_families.json")
DEFAULT_SIF_CACHE_DIR = Path.home() / ".cache" / "neurodesk-sync" / "lmod-cache"
DEFAULT_RETRY_MINUTES = 30
DEFAULT_PULL_TIMEOUT = 300
DEFAULT_BUILD_TIMEOUT = 180
DEFAULT_OVERALL_TIMEOUT = 480

EXIT_OK = 0
EXIT_CHANGED = 1
EXIT_FATAL = 2
EXIT_PARTIAL = 3
EXIT_BACKOFF = 4

_FORBIDDEN_CACHE_PATTERNS = ("*.luac_*", "*.old.*")
_PINNED_DIGEST_RE = re.compile(r"@sha256:[a-f0-9]{64}$")


@dataclass(frozen=True)
class CacheFamily:
    name: str
    lmod_version: str
    table: str
    filename: str
    base_image: str
    image: str
    readers_lua: str


@dataclass(frozen=True)
class FamilyBuildResult:
    family: CacheFamily
    cache_bytes: bytes | None
    mtime: int | None
    error: str | None = None


@dataclass(frozen=True)
class CheckReport:
    exit_code: int
    reason: str
    tree_fingerprint: str
    generator_fingerprint: str
    modulepath: tuple[str, ...]
    tree_changed: bool
    manifest: dict | None


def load_families(
    path: Path = DEFAULT_FAMILIES_PATH,
) -> tuple[str, tuple[CacheFamily, ...]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported families schema in {path}")
    cache_dir_name = payload.get("cache_dir_name", CACHE_DIR_NAME)
    if (
        not isinstance(cache_dir_name, str)
        or not cache_dir_name
        or "/" in cache_dir_name
        or cache_dir_name in {".", ".."}
    ):
        raise ValueError(f"Invalid cache_dir_name in {path}: {cache_dir_name!r}")
    raw_families = payload.get("families")
    if not isinstance(raw_families, list) or not raw_families:
        raise ValueError(f"No cache families declared in {path}")

    families: list[CacheFamily] = []
    seen: set[str] = set()
    for item in raw_families:
        if not isinstance(item, dict):
            raise ValueError(f"Invalid family entry in {path}")
        name = item.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]*", name
        ):
            raise ValueError(f"Invalid family name: {name!r}")
        if name in seen:
            raise ValueError(f"Duplicate family name: {name}")
        seen.add(name)
        table = item.get("table", "")
        if table not in {"moduleT", "spiderT"}:
            raise ValueError(f"Unsupported Lmod cache table {table!r} for {name}")
        filename = item.get("filename", "")
        if filename != f"{table}.lua":
            raise ValueError(
                f"Family {name} filename {filename!r} must match {table}.lua"
            )
        lmod_version = item.get("lmod_version", "")
        if not isinstance(lmod_version, str) or not re.fullmatch(
            r"\d+\.\d+(?:\.\d+)*", lmod_version
        ):
            raise ValueError(f"Invalid lmod_version for {name}: {lmod_version!r}")
        readers_lua = item.get("readers_lua", "")
        if not isinstance(readers_lua, str) or not readers_lua.strip():
            raise ValueError(f"Missing readers_lua predicate for {name}")
        image = item.get("image", "")
        base_image = item.get("base_image", "")
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"Missing builder image for {name}")
        if not isinstance(base_image, str) or not base_image.strip():
            raise ValueError(f"Missing base_image for {name}")
        families.append(
            CacheFamily(
                name=name,
                lmod_version=lmod_version,
                table=table,
                filename=filename,
                base_image=base_image,
                image=image,
                readers_lua=readers_lua.strip(),
            )
        )
    return cache_dir_name, tuple(families)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_modulepath(
    modules_root: Path, canonical_modules_root: PurePosixPath
) -> tuple[str, ...]:
    if not modules_root.is_dir():
        raise ValueError(f"Public modules root is not a directory: {modules_root}")
    categories = sorted(
        entry.name
        for entry in modules_root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )
    if not categories:
        raise ValueError(f"No category directories found under {modules_root}")
    return tuple(str(canonical_modules_root / name) for name in categories)


def compute_tree_fingerprint(
    modules_root: Path, canonical_modules_root: PurePosixPath
) -> tuple[str, tuple[str, ...]]:
    """Compute a deterministic SHA-256 fingerprint over neurodesk-modules/."""
    modulepath = discover_modulepath(modules_root, canonical_modules_root)
    hasher = hashlib.sha256()
    hasher.update(f"schema:{SCHEMA_VERSION}\n".encode("utf-8"))
    for entry in modulepath:
        hasher.update(f"MPATH\t{entry}\n".encode("utf-8"))

    for dirpath, dirnames, filenames in os.walk(modules_root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(modules_root).as_posix()
        if rel_dir != ".":
            hasher.update(f"D\t{rel_dir}\n".encode("utf-8"))
        for dirname in list(dirnames):
            full = Path(dirpath) / dirname
            if full.is_symlink():
                target = os.readlink(full)
                rel = full.relative_to(modules_root).as_posix()
                hasher.update(f"L\t{rel}\t{target}\n".encode("utf-8"))
                dirnames.remove(dirname)
        for filename in filenames:
            full = Path(dirpath) / filename
            rel = full.relative_to(modules_root).as_posix()
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                hasher.update(f"L\t{rel}\t{target}\n".encode("utf-8"))
            elif stat.S_ISREG(st.st_mode):
                exec_bits = st.st_mode & 0o111
                digest = sha256_file(full)
                hasher.update(f"F\t{rel}\t{digest}\t{exec_bits:o}\n".encode("utf-8"))
            else:
                hasher.update(f"O\t{rel}\t{st.st_mode:o}\n".encode("utf-8"))
    return hasher.hexdigest(), modulepath


def _lua_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_lmodrc(canonical_cache_root: str, families: Sequence[CacheFamily]) -> str:
    lines = [
        "-- Generated by neurocommand cvmfs/lmod_cache.py. Do not edit.",
        f"local root = {_lua_quote(canonical_cache_root)}",
        'local ok, V = pcall(require, "Version")',
        'local tag = (ok and type(V) == "table" and type(V.tag) == "function" and V.tag())',
        '            or os.getenv("LMOD_VERSION") or ""',
        'local a, b, c = tag:match("^(%d+)%.(%d+)%.?(%d*)")',
        "a, b, c = tonumber(a) or 0, tonumber(b) or 0, tonumber(c) or 0",
        "local family, filename",
    ]
    for index, fam in enumerate(families):
        keyword = "if" if index == 0 else "elseif"
        lines.append(f"{keyword} {fam.readers_lua} then")
        lines.append(
            f"    family, filename = {_lua_quote(fam.name)}, {_lua_quote(fam.filename)}"
        )
    lines.extend(
        [
            "end",
            "scDescriptT = {}",
            "if family then",
            '    local dir = root .. "/" .. family',
            '    local cache_fn = dir .. "/" .. filename',
            '    local ts_fn = dir .. "/system.txt"',
            '    local f1 = io.open(cache_fn, "r")',
            '    local f2 = f1 and io.open(ts_fn, "r")',
            "    if f1 then f1:close() end",
            "    if f2 then f2:close() end",
            "    if f1 and f2 then",
            "        scDescriptT = {",
            "            {",
            "                dir = dir,",
            "                timestamp = ts_fn,",
            "            },",
            "        }",
            "    end",
            "end",
            "",
        ]
    )
    return "\n".join(lines)


def compute_family_generator_fingerprint(family: CacheFamily, image: str) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "name": family.name,
        "lmod_version": family.lmod_version,
        "table": family.table,
        "filename": family.filename,
        "base_image": family.base_image,
        "image": image,
        "readers_lua": family.readers_lua,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(encoded)


def compute_generator_fingerprint(
    families: Sequence[CacheFamily], rendered_rc: str
) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "families": [
            {
                "name": fam.name,
                "family_fingerprint": compute_family_generator_fingerprint(
                    fam, fam.image
                ),
            }
            for fam in families
        ],
        "lmodrc_sha256": sha256_bytes(rendered_rc.encode("utf-8")),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(encoded)


def _find_forbidden_files(cache_dir: Path) -> list[Path]:
    found: list[Path] = []
    if not cache_dir.is_dir():
        return found
    for pattern in _FORBIDDEN_CACHE_PATTERNS:
        found.extend(sorted(cache_dir.rglob(pattern)))
    return found


def _failure_state_path(failure_state_dir: Path) -> Path:
    return failure_state_dir / "lmod-cache-failure.json"


def is_in_backoff(
    failure_state_dir: Path | None,
    tree_fingerprint: str,
    generator_fingerprint: str,
    *,
    retry_minutes: int,
    now: float | None = None,
) -> bool:
    if failure_state_dir is None or retry_minutes <= 0:
        return False
    state_file = _failure_state_path(failure_state_dir)
    if not state_file.is_file():
        return False
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (
        data.get("tree_fingerprint") != tree_fingerprint
        or data.get("generator_fingerprint") != generator_fingerprint
    ):
        return False
    failed_at = data.get("failed_at")
    if not isinstance(failed_at, (int, float)):
        return False
    current = time.time() if now is None else now
    return (current - failed_at) < (retry_minutes * 60)


def record_failure_state(
    failure_state_dir: Path | None,
    tree_fingerprint: str,
    generator_fingerprint: str,
    errors: dict[str, str],
    *,
    now: float | None = None,
) -> None:
    if failure_state_dir is None:
        return
    failure_state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tree_fingerprint": tree_fingerprint,
        "generator_fingerprint": generator_fingerprint,
        "failed_at": int(time.time() if now is None else now),
        "errors": errors,
    }
    write_artifact(
        _failure_state_path(failure_state_dir),
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )


def clear_failure_state(failure_state_dir: Path | None) -> None:
    if failure_state_dir is None:
        return
    _failure_state_path(failure_state_dir).unlink(missing_ok=True)


def _all_families_invalidated_cleanly(
    cache_dir: Path, manifest: dict, families: Sequence[CacheFamily]
) -> bool:
    manifest_families = manifest.get("families")
    if not isinstance(manifest_families, dict):
        return False
    for fam in families:
        entry = manifest_families.get(fam.name)
        if not isinstance(entry, dict) or entry.get("state") != "invalidated":
            return False
        if (cache_dir / fam.name / fam.filename).exists():
            return False
    return True


def inspect_published_cache(
    cache_dir: Path,
    *,
    tree_fingerprint: str,
    generator_fingerprint: str,
    modulepath: tuple[str, ...],
    families: Sequence[CacheFamily],
    rendered_rc: str,
    image_overrides: dict[str, str] | None = None,
    failure_state_dir: Path | None = None,
    retry_minutes: int = DEFAULT_RETRY_MINUTES,
    now: float | None = None,
) -> CheckReport:
    overrides = image_overrides or {}
    if cache_dir.is_symlink():
        return CheckReport(
            EXIT_FATAL,
            f"Refusing to manage symlink cache directory: {cache_dir}",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            True,
            None,
        )

    manifest_path = cache_dir / "manifest.json"
    rc_path = cache_dir / "lmodrc.lua"
    manifest: dict | None = None
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            manifest = None

    tree_changed = (
        manifest is None or manifest.get("tree_fingerprint") != tree_fingerprint
    )

    forbidden = _find_forbidden_files(cache_dir)
    if forbidden:
        return CheckReport(
            EXIT_CHANGED,
            f"Unexpected compiled/backup cache file(s) present: {forbidden[0].name}",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            tree_changed,
            manifest,
        )

    if manifest is None:
        return CheckReport(
            EXIT_CHANGED,
            "Missing or unreadable manifest.json",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            True,
            None,
        )

    if (
        manifest.get("schema_version") != SCHEMA_VERSION
        or manifest.get("tree_fingerprint") != tree_fingerprint
        or manifest.get("modulepath") != list(modulepath)
    ):
        if (
            not tree_changed
            and _all_families_invalidated_cleanly(cache_dir, manifest, families)
            and is_in_backoff(
                failure_state_dir,
                tree_fingerprint,
                generator_fingerprint,
                retry_minutes=retry_minutes,
                now=now,
            )
        ):
            return CheckReport(
                EXIT_BACKOFF,
                "Cache invalidated for current tree and in failure backoff",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        return CheckReport(
            EXIT_CHANGED,
            "Module tree or cache schema changed",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            tree_changed,
            manifest,
        )

    if (
        not rc_path.is_file()
        or rc_path.is_symlink()
        or rc_path.read_text(encoding="utf-8") != rendered_rc
    ):
        return CheckReport(
            EXIT_CHANGED,
            "Missing or outdated lmodrc.lua",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            tree_changed,
            manifest,
        )

    manifest_families = manifest.get("families")
    if not isinstance(manifest_families, dict):
        return CheckReport(
            EXIT_CHANGED,
            "Invalid families map in manifest.json",
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            tree_changed,
            manifest,
        )

    stale_or_invalidated = False
    stale_reason = ""
    for fam in families:
        entry = manifest_families.get(fam.name)
        if not isinstance(entry, dict):
            return CheckReport(
                EXIT_CHANGED,
                f"Family {fam.name} missing from manifest.json",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        fam_dir = cache_dir / fam.name
        cache_file = fam_dir / fam.filename
        ts_file = fam_dir / "system.txt"
        state = entry.get("state")
        if state == "invalidated":
            if cache_file.exists() or cache_file.is_symlink():
                return CheckReport(
                    EXIT_CHANGED,
                    f"Invalidated family {fam.name} still has {fam.filename} on disk",
                    tree_fingerprint,
                    generator_fingerprint,
                    modulepath,
                    tree_changed,
                    manifest,
                )
            stale_or_invalidated = True
            stale_reason = f"Family {fam.name} is invalidated"
            continue
        if state != "current":
            return CheckReport(
                EXIT_CHANGED,
                f"Unknown state {state!r} for {fam.name}",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        if (
            not cache_file.is_file()
            or cache_file.is_symlink()
            or not ts_file.is_file()
            or ts_file.is_symlink()
        ):
            return CheckReport(
                EXIT_CHANGED,
                f"Missing cache or timestamp file for {fam.name}",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        if ts_file.stat().st_size != 0:
            return CheckReport(
                EXIT_CHANGED,
                f"Non-empty system.txt for {fam.name}",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        cache_st = cache_file.stat()
        ts_st = ts_file.stat()
        if cache_st.st_mtime < ts_st.st_mtime:
            return CheckReport(
                EXIT_CHANGED,
                f"Timestamp newer than cache for {fam.name}",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        if cache_st.st_size != entry.get("bytes") or sha256_file(
            cache_file
        ) != entry.get("sha256"):
            return CheckReport(
                EXIT_CHANGED,
                f"Hash or size mismatch for {fam.name}",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        expected_fam_gen = compute_family_generator_fingerprint(
            fam, overrides.get(fam.name, fam.image)
        )
        if entry.get("generator_fingerprint") != expected_fam_gen:
            stale_or_invalidated = True
            stale_reason = f"Family {fam.name} generator fingerprint changed"

    if manifest.get("generator_fingerprint") != generator_fingerprint:
        stale_or_invalidated = True
        stale_reason = stale_reason or "Top-level cache generator fingerprint changed"

    if stale_or_invalidated:
        if is_in_backoff(
            failure_state_dir,
            tree_fingerprint,
            generator_fingerprint,
            retry_minutes=retry_minutes,
            now=now,
        ):
            return CheckReport(
                EXIT_BACKOFF,
                f"{stale_reason} (in failure backoff)",
                tree_fingerprint,
                generator_fingerprint,
                modulepath,
                tree_changed,
                manifest,
            )
        return CheckReport(
            EXIT_CHANGED,
            stale_reason,
            tree_fingerprint,
            generator_fingerprint,
            modulepath,
            tree_changed,
            manifest,
        )

    return CheckReport(
        EXIT_OK,
        "Published Lmod system cache is current",
        tree_fingerprint,
        generator_fingerprint,
        modulepath,
        False,
        manifest,
    )


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def _is_lmod_modulefile(path: Path) -> bool:
    name = path.name
    # Spider indexes hidden retirement targets even though avail omits them.
    # The sibling .modulerc defines aliases and is not itself a module.
    if name.startswith(".") and not name.startswith(".retired-"):
        return False
    if name.endswith("~") or name == "default":
        return False
    if name.endswith(".lua"):
        return path.is_file()
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(8) == b"#%Module"
    except OSError:
        return False


def count_selected_modules(modules_root: Path) -> int:
    """Count Lmod-selected modulefiles (preferring .lua when both exist)."""
    total = 0
    for cat in modules_root.iterdir():
        if not cat.is_dir() or cat.name.startswith("."):
            continue
        for dirpath, dirnames, filenames in os.walk(cat, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            bases: set[str] = set()
            for fn in filenames:
                full = Path(dirpath) / fn
                if not _is_lmod_modulefile(full):
                    continue
                bases.add(fn[:-4] if fn.endswith(".lua") else fn)
            total += len(bases)
    return total


def _container_build_script(
    family: CacheFamily,
    modulepath: Sequence[str],
    work_dir_in_container: str,
    *,
    expected_module_count: int,
) -> str:
    """Return bash script executed inside builder to generate and validate one cache."""
    mpath_str = ":".join(modulepath)
    expected_keys_lua = ", ".join(f"[{_lua_quote(p)}] = true" for p in modulepath)
    out_file = f"{work_dir_in_container}/{family.filename}"
    ts_file = f"{work_dir_in_container}/system.txt"
    rc_file = f"{work_dir_in_container}/test_lmodrc.lua"
    markers = "|".join(re.escape(m) for m in ERROR_MARKERS)
    use_tracing_hit_check = _version_tuple(family.lmod_version) >= (8, 7, 50)

    if use_tracing_hit_check:
        hit_check_block = f"""
if ! grep -Fq "Using Cache file: {out_file}" {shlex.quote(work_dir_in_container + "/cached_avail.stderr")}; then
    echo "System cache miss: LMOD_TRACING did not report using {out_file}" >&2
    head -n 40 {shlex.quote(work_dir_in_container + "/cached_avail.stderr")} >&2
    exit 1
fi
if grep -Fq "Full spider search on" {shlex.quote(work_dir_in_container + "/cached_avail.stderr")}; then
    echo "System cache miss: LMOD_TRACING reported Full spider search" >&2
    grep -F "Full spider search on" {shlex.quote(work_dir_in_container + "/cached_avail.stderr")} | head -n 20 >&2
    exit 1
fi
"""
    else:
        hit_check_block = """
if find "$HOME_CACHED" "$XDG_CACHED" -type f \\( -name 'moduleT*.lua*' -o -name 'spiderT*.lua*' \\) | grep -q .; then
    echo "System cache miss: Lmod wrote a user cache file during cached avail:" >&2
    find "$HOME_CACHED" "$XDG_CACHED" -type f >&2
    exit 1
fi
"""

    if family.table == "spiderT":
        count_lua = """
        if type(v) == "table" then
            for _, mod_tbl in pairs(v) do
                if type(mod_tbl) == "table" and type(mod_tbl.fileT) == "table" then
                    for _ in pairs(mod_tbl.fileT) do
                        module_count = module_count + 1
                    end
                end
            end
        end
"""
    else:
        count_lua = """
        if type(v) == "table" then
            for _ in pairs(v) do
                module_count = module_count + 1
            end
        end
"""

    return f"""set -euo pipefail
unset LMOD_RC LMOD_IGNORE_CACHE LMOD_CACHED_LOADS LMOD_SYSTEM_DEFAULT_MODULES
unset LOADEDMODULES _LMFILES_ _ModuleTable001_ _ModuleTable_Sz_ NEURODESK_CVMFS_ROOT
export LMOD_PAGER=none
export LMOD_COLORIZE=no
export LMOD_TERM_WIDTH=120
export HOME={shlex.quote(work_dir_in_container + "/home_init")}
export XDG_CACHE_HOME={shlex.quote(work_dir_in_container + "/xdg_init")}
mkdir -p "$HOME" "$XDG_CACHE_HOME"

set +u
source /usr/share/lmod/lmod/init/bash
set -u
if [ "${{LMOD_VERSION:-}}" != {shlex.quote(family.lmod_version)} ]; then
    echo "Expected LMOD_VERSION={family.lmod_version}, got ${{LMOD_VERSION:-<unset>}}" >&2
    exit 1
fi

SPIDER=/usr/share/lmod/lmod/libexec/spider
if [ ! -x "$SPIDER" ]; then
    echo "Missing Lmod spider executable: $SPIDER" >&2
    exit 1
fi

LUA_BIN=""
for candidate in lua lua5.4 lua5.3 lua5.2 lua5.1; do
    if command -v "$candidate" >/dev/null 2>&1; then
        LUA_BIN="$candidate"
        break
    fi
done
if [ -z "$LUA_BIN" ]; then
    echo "No lua interpreter found in builder image" >&2
    exit 1
fi

export MODULEPATH={shlex.quote(mpath_str)}
: > {shlex.quote(ts_file)}
"$SPIDER" -o {shlex.quote(family.table)} --timestampFn {shlex.quote(ts_file)} "$MODULEPATH" \
    > {shlex.quote(out_file)} 2> {shlex.quote(work_dir_in_container + "/spider.stderr")}

if [ ! -s {shlex.quote(out_file)} ]; then
    echo "Spider produced empty cache file" >&2
    cat {shlex.quote(work_dir_in_container + "/spider.stderr")} >&2
    exit 1
fi
if grep -Eiq {shlex.quote(markers)} {shlex.quote(work_dir_in_container + "/spider.stderr")}; then
    echo "Spider stderr contained error markers:" >&2
    cat {shlex.quote(work_dir_in_container + "/spider.stderr")} >&2
    exit 1
fi

# Ensure cache mtime >= timestamp mtime for the validation run.
touch -r {shlex.quote(out_file)} {shlex.quote(ts_file)}

# Parse raw Lua, verify exact top-level MODULEPATH keys, and verify non-zero modules.
"$LUA_BIN" -e '
local expected = {{ {expected_keys_lua} }}
assert(loadfile({_lua_quote(out_file)}))()
local tbl = _G[{_lua_quote(family.table)}]
assert(type(tbl) == "table", "missing global table {family.table}")
local seen = {{}}
local module_count = 0
for k, v in pairs(tbl) do
    if type(k) == "string" and k:sub(1, 1) == "/" then
        assert(expected[k], "unexpected MODULEPATH key in cache: " .. k)
        seen[k] = true
        {count_lua}
    end
end
for k, _ in pairs(expected) do
    assert(seen[k], "missing MODULEPATH key in cache: " .. k)
end
assert(module_count == {expected_module_count}, "expected {expected_module_count} modules in cache, got " .. tostring(module_count))
'

cat > {shlex.quote(rc_file)} <<'RC_EOF'
scDescriptT = {{
    {{
        dir = {_lua_quote(work_dir_in_container)},
        timestamp = {_lua_quote(ts_file)},
    }},
}}
RC_EOF

# 1) Plain `module avail` hit proof (unlike `--terse avail`, plain `avail` uses the cache).
HOME_CACHED={shlex.quote(work_dir_in_container + "/home_cached")}
XDG_CACHED={shlex.quote(work_dir_in_container + "/xdg_cached")}
mkdir -p "$HOME_CACHED" "$XDG_CACHED"
(
    export HOME="$HOME_CACHED" XDG_CACHE_HOME="$XDG_CACHED"
    export LMOD_RC={shlex.quote(rc_file)} LMOD_SHORT_TIME=0 LMOD_PAGER=none
    export LMOD_COLORIZE=no LMOD_TERM_WIDTH=120
    {"export LMOD_TRACING=yes" if use_tracing_hit_check else "unset LMOD_TRACING"}
    unset LMOD_IGNORE_CACHE
    module avail
) > {shlex.quote(work_dir_in_container + "/cached_avail.stdout")} 2> {shlex.quote(work_dir_in_container + "/cached_avail.stderr")}

if grep -Eiq {shlex.quote(markers)} {shlex.quote(work_dir_in_container + "/cached_avail.stderr")}; then
    echo "Cached module avail produced error markers:" >&2
    cat {shlex.quote(work_dir_in_container + "/cached_avail.stderr")} >&2
    exit 1
fi
{hit_check_block}

# 2) Cached vs uncached `module --quiet --terse spider` parity (reads the spider cache
#    directly; catches gutted/empty caches that `--terse avail` would mask).
HOME_SPIDER={shlex.quote(work_dir_in_container + "/home_spider")}
XDG_SPIDER={shlex.quote(work_dir_in_container + "/xdg_spider")}
mkdir -p "$HOME_SPIDER" "$XDG_SPIDER"
(
    export HOME="$HOME_SPIDER" XDG_CACHE_HOME="$XDG_SPIDER"
    export LMOD_RC={shlex.quote(rc_file)} LMOD_SHORT_TIME=0 LMOD_PAGER=none
    unset LMOD_IGNORE_CACHE LMOD_TRACING
    module --quiet --terse spider
) > {shlex.quote(work_dir_in_container + "/cached_spider.stdout")} 2> {shlex.quote(work_dir_in_container + "/cached_spider.stderr")}

if grep -Eiq {shlex.quote(markers)} {shlex.quote(work_dir_in_container + "/cached_spider.stderr")}; then
    echo "Cached module --terse spider produced error markers:" >&2
    cat {shlex.quote(work_dir_in_container + "/cached_spider.stderr")} >&2
    exit 1
fi
if [ ! -s {shlex.quote(work_dir_in_container + "/cached_spider.stderr")} ]; then
    echo "Cached module --terse spider returned zero modules!" >&2
    exit 1
fi

HOME_RAW={shlex.quote(work_dir_in_container + "/home_raw")}
XDG_RAW={shlex.quote(work_dir_in_container + "/xdg_raw")}
mkdir -p "$HOME_RAW" "$XDG_RAW"
(
    export HOME="$HOME_RAW" XDG_CACHE_HOME="$XDG_RAW"
    export LMOD_IGNORE_CACHE=1 LMOD_PAGER=none
    unset LMOD_RC LMOD_TRACING
    module --quiet --terse spider
) > {shlex.quote(work_dir_in_container + "/raw_spider.stdout")} 2> {shlex.quote(work_dir_in_container + "/raw_spider.stderr")}

if grep -Eiq {shlex.quote(markers)} {shlex.quote(work_dir_in_container + "/raw_spider.stderr")}; then
    echo "Uncached module --terse spider produced error markers:" >&2
    cat {shlex.quote(work_dir_in_container + "/raw_spider.stderr")} >&2
    exit 1
fi

# Canonicalize trailing `.0` numeric segments (e.g. `glmsingle/1.2.0` vs
# `glmsingle/1.2`) where Lmod's parseVersion() deduplicates equal versions in
# non-deterministic Lua pairs() order.
normalize_spider() {{
    "$LUA_BIN" -e '
local lines = {{}}
for line in io.lines() do
    if line ~= "" and not line:find("^Rebuilding cache, please wait") then
        line = line:gsub("(/[vV]?[0-9%.]+)$", function(v)
            local norm = v
            while norm:sub(-2) == ".0" and #norm > 3 do
                norm = norm:sub(1, -3)
            end
            return norm
        end)
        lines[#lines + 1] = line
    end
end
table.sort(lines)
for i = 1, #lines do io.write(lines[i], "\\n") end
' < "$1"
}}
normalize_spider {shlex.quote(work_dir_in_container + "/raw_spider.stderr")} > {shlex.quote(work_dir_in_container + "/raw_spider.norm")}
normalize_spider {shlex.quote(work_dir_in_container + "/cached_spider.stderr")} > {shlex.quote(work_dir_in_container + "/cached_spider.norm")}
if ! diff -u {shlex.quote(work_dir_in_container + "/raw_spider.norm")} {shlex.quote(work_dir_in_container + "/cached_spider.norm")}; then
    echo "Cached vs uncached module --terse spider output mismatch!" >&2
    exit 1
fi
"""


def _sif_filename_for_image(image: str) -> str:
    digest = sha256_bytes(image.encode("utf-8"))[:24]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", image.removeprefix("docker://"))[:48]
    return f"{slug}-{digest}.sif"


def _require_pinned_digest(image: str, family_name: str) -> None:
    if not _PINNED_DIGEST_RE.search(image):
        raise PublisherEnvironmentError(
            f"Builder image for {family_name} must be pinned by @sha256: digest, "
            f"got {image!r} (pass --allow-unpinned-images to override)"
        )


def ensure_sif(
    image: str,
    sif_cache_dir: Path,
    *,
    runtime: str,
    pull_timeout: int = DEFAULT_PULL_TIMEOUT,
) -> Path:
    sif_cache_dir.mkdir(parents=True, exist_ok=True)
    target = sif_cache_dir / _sif_filename_for_image(image)
    if target.is_file() and target.stat().st_size > 0:
        return target
    with tempfile.NamedTemporaryFile(
        dir=sif_cache_dir, prefix=".pull-", suffix=".sif", delete=False
    ) as tmp:
        tmp_path = Path(tmp.name)
    tmp_path.unlink(missing_ok=True)
    try:
        subprocess.run(
            [runtime, "pull", "--force", str(tmp_path), image],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=pull_timeout,
        )
        os.replace(tmp_path, target)
    except subprocess.CalledProcessError as exc:
        tmp_path.unlink(missing_ok=True)
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"Failed to pull builder image {image}: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Timed out pulling builder image {image}") from exc
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _docker_image_ref(image: str) -> str:
    return image.removeprefix("docker://")


def _probe_host_lmod_version() -> str | None:
    lmod_init = Path("/usr/share/lmod/lmod/init/bash")
    if not lmod_init.is_file():
        return None
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source /usr/share/lmod/lmod/init/bash && printf "%s" "${LMOD_VERSION:-}"',
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def build_family_cache(
    family: CacheFamily,
    *,
    repo_root: Path,
    canonical_root: PurePosixPath,
    modulepath: Sequence[str],
    builder: str,
    sif_cache_dir: Path,
    image_override: str | None = None,
    allow_unpinned_images: bool = False,
    pull_timeout: int = DEFAULT_PULL_TIMEOUT,
    build_timeout: int = DEFAULT_BUILD_TIMEOUT,
    deadline: float | None = None,
) -> FamilyBuildResult:
    image = image_override or family.image
    if builder == "apptainer" and not allow_unpinned_images:
        _require_pinned_digest(image, family.name)

    expected_module_count = count_selected_modules(repo_root / "neurodesk-modules")
    with tempfile.TemporaryDirectory(prefix=f"lmod-cache-{family.name}-") as work_tmp:
        work_dir = Path(work_tmp)
        os.chmod(work_dir, 0o755)
        try:
            if builder == "host":
                script = _container_build_script(
                    family,
                    modulepath,
                    str(work_dir),
                    expected_module_count=expected_module_count,
                )
                cmd = ["bash", "-c", script]
            elif builder == "docker":
                docker = shutil.which("docker")
                if not docker:
                    raise PublisherEnvironmentError("docker executable not found")
                script = _container_build_script(
                    family,
                    modulepath,
                    "/work",
                    expected_module_count=expected_module_count,
                )
                cmd = [
                    docker,
                    "run",
                    "--rm",
                    "--network=none",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,size=256m",
                    "-u",
                    f"{os.getuid()}:{os.getgid()}",
                    "-v",
                    f"{repo_root}:{canonical_root}:ro",
                    "-v",
                    f"{work_dir}:/work",
                    _docker_image_ref(image),
                    "bash",
                    "-c",
                    script,
                ]
            elif builder == "apptainer":
                runtime = container_runtime()
                sif = ensure_sif(
                    image, sif_cache_dir, runtime=runtime, pull_timeout=pull_timeout
                )
                script = _container_build_script(
                    family,
                    modulepath,
                    "/work",
                    expected_module_count=expected_module_count,
                )
                cmd = [
                    runtime,
                    "exec",
                    "--cleanenv",
                    "--containall",
                    "--bind",
                    f"{repo_root}:{canonical_root}:ro",
                    "--bind",
                    f"{work_dir}:/work",
                    str(sif),
                    "bash",
                    "-c",
                    script,
                ]
            else:
                raise ValueError(f"Unsupported builder mode: {builder!r}")

            effective_build_timeout = build_timeout
            if deadline is not None:
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, 0)
                effective_build_timeout = min(build_timeout, remaining)

            result = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=effective_build_timeout,
            )
        except (PublisherEnvironmentError, ValueError):
            raise
        except subprocess.TimeoutExpired:
            return FamilyBuildResult(
                family=family,
                cache_bytes=None,
                mtime=None,
                error=f"Timed out building {family.name} after {build_timeout}s",
            )
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return FamilyBuildResult(
                family=family,
                cache_bytes=None,
                mtime=None,
                error=str(exc),
            )

        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return FamilyBuildResult(
                family=family,
                cache_bytes=None,
                mtime=None,
                error=f"Builder exited {result.returncode} for {family.name}: {detail[-1000:]}",
            )

        out_path = work_dir / family.filename
        if not out_path.is_file() or out_path.stat().st_size == 0:
            return FamilyBuildResult(
                family=family,
                cache_bytes=None,
                mtime=None,
                error=f"Builder did not produce {family.filename} for {family.name}",
            )
        return FamilyBuildResult(
            family=family,
            cache_bytes=out_path.read_bytes(),
            mtime=int(time.time()),
            error=None,
        )


def _remove_forbidden_files(cache_dir: Path) -> None:
    for path in _find_forbidden_files(cache_dir):
        if path.is_file() or path.is_symlink():
            path.unlink()


def invalidate_cache(
    *,
    repo_root: Path,
    output_dir: Path | None,
    canonical_root: PurePosixPath,
    cache_dir_name: str,
    families: Sequence[CacheFamily],
    reason: str = "manual invalidation",
) -> None:
    modules_root = repo_root / "neurodesk-modules"
    canonical_modules_root = canonical_root / "neurodesk-modules"
    canonical_cache_root = str(canonical_root / cache_dir_name)
    target_dir = output_dir if output_dir is not None else (repo_root / cache_dir_name)
    if target_dir.is_symlink():
        raise ValueError(f"Refusing to modify symlink cache directory: {target_dir}")

    tree_fp, modulepath = compute_tree_fingerprint(modules_root, canonical_modules_root)
    rendered_rc = render_lmodrc(canonical_cache_root, families)
    gen_fp = compute_generator_fingerprint(families, rendered_rc)

    target_dir.mkdir(parents=True, exist_ok=True)
    _remove_forbidden_files(target_dir)

    families_manifest: dict[str, dict] = {}
    for fam in families:
        fam_dir = target_dir / fam.name
        cache_file = fam_dir / fam.filename
        if cache_file.is_symlink():
            raise ValueError(f"Refusing to unlink symlink cache file: {cache_file}")
        cache_file.unlink(missing_ok=True)
        families_manifest[fam.name] = {
            "state": "invalidated",
            "reason": reason,
            "image": fam.image,
            "generator_fingerprint": compute_family_generator_fingerprint(
                fam, fam.image
            ),
            "lmod_version": fam.lmod_version,
            "table": fam.table,
            "filename": fam.filename,
        }

    write_artifact(target_dir / "lmodrc.lua", rendered_rc.encode("utf-8"))
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "tree_fingerprint": tree_fp,
        "generator_fingerprint": gen_fp,
        "modulepath": list(modulepath),
        "families": families_manifest,
    }
    write_artifact(
        target_dir / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )


def publish_cache(
    *,
    repo_root: Path,
    output_dir: Path | None,
    canonical_root: PurePosixPath,
    cache_dir_name: str,
    families: Sequence[CacheFamily],
    selected_names: set[str] | None,
    builder: str,
    sif_cache_dir: Path,
    image_overrides: dict[str, str],
    allow_unpinned_images: bool,
    failure_state_dir: Path | None,
    retry_minutes: int,
    refresh: bool,
    pull_timeout: int,
    build_timeout: int,
    overall_timeout: int = DEFAULT_OVERALL_TIMEOUT,
) -> int:
    modules_root = repo_root / "neurodesk-modules"
    canonical_modules_root = canonical_root / "neurodesk-modules"
    canonical_cache_root = str(canonical_root / cache_dir_name)
    target_dir = output_dir if output_dir is not None else (repo_root / cache_dir_name)
    if target_dir.is_symlink():
        raise PublisherEnvironmentError(
            f"Refusing to write into symlink cache directory: {target_dir}"
        )

    active_families = tuple(
        fam for fam in families if selected_names is None or fam.name in selected_names
    )
    if not active_families:
        raise ValueError("No matching cache families selected")

    if builder == "host" and selected_names is None:
        host_version = _probe_host_lmod_version()
        if not host_version:
            raise PublisherEnvironmentError(
                "Host Lmod not found at /usr/share/lmod/lmod/init/bash"
            )
        matching = tuple(f for f in families if f.lmod_version == host_version)
        if not matching:
            raise PublisherEnvironmentError(
                f"Host Lmod version {host_version!r} does not match any configured family"
            )
        active_families = matching

    tree_fp, modulepath = compute_tree_fingerprint(modules_root, canonical_modules_root)
    rendered_rc = render_lmodrc(canonical_cache_root, families)
    gen_fp = compute_generator_fingerprint(families, rendered_rc)

    report = inspect_published_cache(
        target_dir,
        tree_fingerprint=tree_fp,
        generator_fingerprint=gen_fp,
        modulepath=modulepath,
        families=active_families,
        rendered_rc=rendered_rc,
        image_overrides=image_overrides,
        failure_state_dir=failure_state_dir,
        retry_minutes=retry_minutes,
    )
    if not refresh and report.exit_code == EXIT_OK:
        print(f"[INFO] {report.reason}")
        return EXIT_OK
    if not refresh and report.exit_code == EXIT_BACKOFF:
        print(f"[WARNING] {report.reason}", file=sys.stderr)
        return EXIT_BACKOFF
    if report.exit_code == EXIT_FATAL:
        print(f"[ERROR] {report.reason}", file=sys.stderr)
        return EXIT_FATAL

    # Build all selected families into memory/staging BEFORE touching target_dir,
    # enforcing a single overall deadline so backoff is recorded cleanly.
    deadline = time.monotonic() + overall_timeout if overall_timeout > 0 else None
    results: dict[str, FamilyBuildResult] = {}
    for fam in active_families:
        eff_pull_timeout = pull_timeout
        eff_build_timeout = build_timeout
        if deadline is not None:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                results[fam.name] = FamilyBuildResult(
                    family=fam,
                    cache_bytes=None,
                    mtime=None,
                    error=f"Overall Lmod cache build timeout ({overall_timeout}s) exceeded before {fam.name}",
                )
                print(f"[ERROR] {results[fam.name].error}", file=sys.stderr)
                continue
            eff_pull_timeout = min(pull_timeout, remaining)
            eff_build_timeout = min(build_timeout, remaining)
        print(f"[INFO] Building Lmod cache for {fam.name} (Lmod {fam.lmod_version})...")
        results[fam.name] = build_family_cache(
            fam,
            repo_root=repo_root,
            canonical_root=canonical_root,
            modulepath=modulepath,
            builder=builder,
            sif_cache_dir=sif_cache_dir,
            image_override=image_overrides.get(fam.name),
            allow_unpinned_images=allow_unpinned_images,
            pull_timeout=eff_pull_timeout,
            build_timeout=eff_build_timeout,
            deadline=deadline,
        )
        if results[fam.name].error:
            print(f"[ERROR] {results[fam.name].error}", file=sys.stderr)

    # Re-verify module tree did not mutate while building.
    after_tree_fp, after_modulepath = compute_tree_fingerprint(
        modules_root, canonical_modules_root
    )
    if after_tree_fp != tree_fp or after_modulepath != modulepath:
        print(
            "[ERROR] neurodesk-modules/ changed while building Lmod cache; discarding staged output.",
            file=sys.stderr,
        )
        return EXIT_FATAL

    target_dir.mkdir(parents=True, exist_ok=True)
    _remove_forbidden_files(target_dir)

    existing_manifest_families = (
        report.manifest.get("families", {})
        if isinstance(report.manifest, dict)
        and isinstance(report.manifest.get("families"), dict)
        else {}
    )
    new_families_manifest: dict[str, dict] = {}
    errors: dict[str, str] = {}
    succeeded = 0

    for fam in families:
        fam_dir = target_dir / fam.name
        cache_file = fam_dir / fam.filename
        ts_file = fam_dir / "system.txt"
        effective_image = image_overrides.get(fam.name, fam.image)
        fam_gen_fp = compute_family_generator_fingerprint(fam, effective_image)

        if fam.name not in results:
            # Unselected family (e.g. --only or --builder host): keep valid existing
            # entry with its ORIGINAL generator_fingerprint so drift stays visible.
            existing = existing_manifest_families.get(fam.name)
            if (
                not report.tree_changed
                and isinstance(existing, dict)
                and existing.get("state") == "current"
                and cache_file.is_file()
                and ts_file.is_file()
            ):
                new_families_manifest[fam.name] = existing
            else:
                cache_file.unlink(missing_ok=True)
                new_families_manifest[fam.name] = {
                    "state": "invalidated",
                    "reason": "not built in partial run",
                    "image": effective_image,
                    "generator_fingerprint": fam_gen_fp,
                    "lmod_version": fam.lmod_version,
                    "table": fam.table,
                    "filename": fam.filename,
                }
            continue

        res = results[fam.name]
        if res.error is None and res.cache_bytes is not None and res.mtime is not None:
            fam_dir.mkdir(parents=True, exist_ok=True)
            cache_digest = sha256_bytes(res.cache_bytes)
            existing_valid = (
                cache_file.is_file()
                and not cache_file.is_symlink()
                and ts_file.is_file()
                and not ts_file.is_symlink()
                and ts_file.stat().st_size == 0
                and sha256_file(cache_file) == cache_digest
                and cache_file.stat().st_mtime >= ts_file.stat().st_mtime
            )
            if existing_valid and not refresh:
                installed_mtime = int(cache_file.stat().st_mtime)
            else:
                write_artifact(cache_file, res.cache_bytes)
                write_artifact(ts_file, b"")
                installed_mtime = res.mtime
                os.utime(ts_file, (installed_mtime, installed_mtime))
                os.utime(cache_file, (installed_mtime, installed_mtime))
            new_families_manifest[fam.name] = {
                "state": "current",
                "image": effective_image,
                "generator_fingerprint": fam_gen_fp,
                "lmod_version": fam.lmod_version,
                "table": fam.table,
                "filename": fam.filename,
                "sha256": cache_digest,
                "bytes": len(res.cache_bytes),
                "mtime": installed_mtime,
            }
            succeeded += 1
        else:
            errors[fam.name] = res.error or "unknown build failure"
            existing = existing_manifest_families.get(fam.name)
            if (
                not report.tree_changed
                and isinstance(existing, dict)
                and existing.get("state") == "current"
                and cache_file.is_file()
                and ts_file.is_file()
                and sha256_file(cache_file) == existing.get("sha256")
                and cache_file.stat().st_mtime >= ts_file.stat().st_mtime
            ):
                # Tree did not change: preserve valid existing cache AND its OLD
                # generator_fingerprint so --check knows it still needs retry after backoff.
                new_families_manifest[fam.name] = existing
                succeeded += 1
            else:
                if cache_file.is_symlink():
                    raise PublisherEnvironmentError(
                        f"Refusing to remove symlink cache file: {cache_file}"
                    )
                cache_file.unlink(missing_ok=True)
                new_families_manifest[fam.name] = {
                    "state": "invalidated",
                    "reason": errors[fam.name],
                    "image": effective_image,
                    "generator_fingerprint": fam_gen_fp,
                    "lmod_version": fam.lmod_version,
                    "table": fam.table,
                    "filename": fam.filename,
                }

    write_artifact(target_dir / "lmodrc.lua", rendered_rc.encode("utf-8"))
    # Only record the new top-level generator_fingerprint when every active family
    # succeeded; otherwise keep the prior top-level fingerprint so drift stays visible.
    recorded_gen_fp = (
        gen_fp
        if not errors
        else (
            report.manifest.get("generator_fingerprint", "")
            if isinstance(report.manifest, dict)
            else ""
        )
    )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "tree_fingerprint": tree_fp,
        "generator_fingerprint": recorded_gen_fp,
        "modulepath": list(modulepath),
        "families": new_families_manifest,
    }
    write_artifact(
        target_dir / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )

    if errors:
        record_failure_state(failure_state_dir, tree_fp, gen_fp, errors)
        if succeeded > 0:
            return EXIT_PARTIAL
        return EXIT_BACKOFF

    clear_failure_state(failure_state_dir)
    verify = inspect_published_cache(
        target_dir,
        tree_fingerprint=tree_fp,
        generator_fingerprint=gen_fp,
        modulepath=modulepath,
        families=active_families,
        rendered_rc=rendered_rc,
        image_overrides=image_overrides,
    )
    if verify.exit_code != EXIT_OK:
        print(
            f"[ERROR] Post-install verification failed: {verify.reason}",
            file=sys.stderr,
        )
        return EXIT_FATAL

    print(
        f"[OK] Published Lmod system cache ({succeeded} family/families, "
        f"{len(modulepath)} categories, tree={tree_fp[:12]})"
    )
    return EXIT_OK


def _parse_image_overrides(values: Sequence[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise ValueError(f"--image-override must be NAME=IMAGE, got {item!r}")
        name, image = item.split("=", 1)
        overrides[name.strip()] = image.strip()
    return overrides


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help=f"CVMFS repository root (default: {DEFAULT_REPO_ROOT}).",
    )
    parser.add_argument(
        "--canonical-root",
        type=PurePosixPath,
        default=None,
        help="Canonical mount path baked into MODULEPATH keys and lmodrc.lua (default: --repo-root).",
    )
    parser.add_argument(
        "--families",
        type=Path,
        default=DEFAULT_FAMILIES_PATH,
        help=f"Path to families JSON manifest (default: {DEFAULT_FAMILIES_PATH}).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Write lmod-cache artifacts to this directory instead of <repo-root>/lmod-cache.",
    )
    parser.add_argument(
        "--builder",
        choices=("apptainer", "docker", "host"),
        default="apptainer",
        help="Builder runtime (default: apptainer).",
    )
    parser.add_argument(
        "--sif-cache-dir",
        type=Path,
        default=DEFAULT_SIF_CACHE_DIR,
        help=f"Directory for cached builder SIF images (default: {DEFAULT_SIF_CACHE_DIR}).",
    )
    parser.add_argument(
        "--image-override",
        action="append",
        default=[],
        help="Override builder image for a family (NAME=IMAGE), repeatable.",
    )
    parser.add_argument(
        "--allow-unpinned-images",
        action="store_true",
        help="Allow non-@sha256: builder image references with --builder apptainer.",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        help="Limit operation to specific family name(s), repeatable.",
    )
    parser.add_argument(
        "--failure-state-dir",
        type=Path,
        default=None,
        help="Directory outside CVMFS for failure backoff state.",
    )
    parser.add_argument(
        "--retry-minutes",
        type=int,
        default=DEFAULT_RETRY_MINUTES,
        help=f"Backoff window in minutes after failed builds (default: {DEFAULT_RETRY_MINUTES}).",
    )
    parser.add_argument(
        "--pull-timeout",
        type=int,
        default=DEFAULT_PULL_TIMEOUT,
        help=f"Timeout in seconds for pulling a builder SIF (default: {DEFAULT_PULL_TIMEOUT}).",
    )
    parser.add_argument(
        "--build-timeout",
        type=int,
        default=DEFAULT_BUILD_TIMEOUT,
        help=f"Timeout in seconds per family build+validation (default: {DEFAULT_BUILD_TIMEOUT}).",
    )
    parser.add_argument(
        "--overall-timeout",
        type=int,
        default=DEFAULT_OVERALL_TIMEOUT,
        help=f"Overall timeout in seconds across all families (default: {DEFAULT_OVERALL_TIMEOUT}).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Force rebuild even when published cache matches current fingerprints.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Check whether published cache is current without modifying files (0=current, 1=stale, 4=backoff, 2=error).",
    )
    mode.add_argument(
        "--invalidate",
        action="store_true",
        help="Remove published cache files and mark families invalidated.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cache_dir_name, families = load_families(args.families)
        canonical_root = (
            args.canonical_root
            if args.canonical_root is not None
            else PurePosixPath(args.repo_root.resolve().as_posix())
        )
        image_overrides = _parse_image_overrides(args.image_override)
        selected_names = set(args.only) if args.only else None

        if args.check:
            modules_root = args.repo_root / "neurodesk-modules"
            canonical_modules_root = canonical_root / "neurodesk-modules"
            canonical_cache_root = str(canonical_root / cache_dir_name)
            target_dir = (
                args.output_dir
                if args.output_dir is not None
                else (args.repo_root / cache_dir_name)
            )
            tree_fp, modulepath = compute_tree_fingerprint(
                modules_root, canonical_modules_root
            )
            rendered_rc = render_lmodrc(canonical_cache_root, families)
            gen_fp = compute_generator_fingerprint(families, rendered_rc)
            active = tuple(
                fam
                for fam in families
                if selected_names is None or fam.name in selected_names
            )
            report = inspect_published_cache(
                target_dir,
                tree_fingerprint=tree_fp,
                generator_fingerprint=gen_fp,
                modulepath=modulepath,
                families=active,
                rendered_rc=rendered_rc,
                image_overrides=image_overrides,
                failure_state_dir=args.failure_state_dir,
                retry_minutes=args.retry_minutes,
            )
            stream = sys.stdout if report.exit_code == EXIT_OK else sys.stderr
            print(f"[INFO] {report.reason}", file=stream)
            return report.exit_code

        if args.invalidate:
            invalidate_cache(
                repo_root=args.repo_root,
                output_dir=args.output_dir,
                canonical_root=canonical_root,
                cache_dir_name=cache_dir_name,
                families=families,
            )
            print("[INFO] Invalidated Lmod system cache.")
            return EXIT_OK

        return publish_cache(
            repo_root=args.repo_root,
            output_dir=args.output_dir,
            canonical_root=canonical_root,
            cache_dir_name=cache_dir_name,
            families=families,
            selected_names=selected_names,
            builder=args.builder,
            sif_cache_dir=args.sif_cache_dir,
            image_overrides=image_overrides,
            allow_unpinned_images=args.allow_unpinned_images,
            failure_state_dir=args.failure_state_dir,
            retry_minutes=args.retry_minutes,
            refresh=args.refresh,
            pull_timeout=args.pull_timeout,
            build_timeout=args.build_timeout,
            overall_timeout=args.overall_timeout,
        )
    except (OSError, ValueError, PublisherEnvironmentError, RuntimeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_FATAL


if __name__ == "__main__":
    raise SystemExit(main())
