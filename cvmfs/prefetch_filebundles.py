#!/usr/bin/env python3
"""Publish data-driven CVMFS startup file bundles for declared container builds."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "neurodesk/transparent-singularity")
)
import artifact_renderer as _artifact_renderer
from artifact_renderer import (
    CVMFS_STARTUP_MODULE,
    CVMFS_STARTUP_TRIGGER,
    PREFETCH_DEFAULT_QUEUE_BYTES,
    PREFETCH_MANIFEST_RELPATH,
    PREFETCH_MAX_BUNDLE_BYTES,
    ContainerSpec,
    ModuleId,
    PrefetchProfile,
    PrefetchSpec,
    read_container_inventory,
    read_prefetch_spec,
    resolve_image_path,
    write_artifact,
)
from cvmfs.reconcile_module_files import ContainerEntry, parse_log


MAX_BUNDLE_BYTES = PREFETCH_MAX_BUNDLE_BYTES
DEFAULT_MAX_QUEUE_BYTES = PREFETCH_DEFAULT_QUEUE_BYTES
# CVMFS 2.14.2 cvmfs/bundle_mgr.cc (TrySendPath, lines 439-467) writes a 4-byte
# enum Command + 8-byte size_t length prefix before each UTF-8 path on 64-bit
# Linux into a shared 64 KiB non-blocking pipe.
QUEUE_ENTRY_OVERHEAD_BYTES = 12
DEFAULT_RETRY_MINUTES = 360
EXIT_PARTIAL = 3
EXIT_SKIPPED_ERRORS = 4
BUNDLE_SCHEMA = {"name": "CVMFS_BUNDLE", "version": "1.0.0", "encoding": "UTF-8"}

image_path = resolve_image_path


class PublisherEnvironmentError(ValueError):
    """Fatal publisher-host prerequisite error (not a container defect)."""


@dataclass(frozen=True)
class PublishResult:
    changed: bool
    published_images: tuple[str, ...]
    errors: tuple[tuple[str, str], ...]
    skipped_failed: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleTarget:
    name: str
    trigger: Path
    manifest: Path
    trigger_content: bytes | None
    profiles: tuple[PrefetchProfile, ...]
    max_bytes: int
    max_queue_bytes: int
    max_files: int | None


def queue_entry_bytes(repo_path: str) -> int:
    return len(repo_path.encode("utf-8")) + QUEUE_ENTRY_OVERHEAD_BYTES


def profiling_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.setdefault("PATH", os.defpath)
    required = ("xvfb-run", "Xvfb", "xauth", "xwininfo")
    if "NEURODESK_PREFETCH_TOOLS" in environment or not all(
        shutil.which(name, path=environment["PATH"]) for name in required
    ):
        prefix = Path(
            environment.get("NEURODESK_PREFETCH_TOOLS", "/opt/neurodesk-prefetch")
        )
        environment["PATH"] = str(prefix / "bin") + os.pathsep + environment["PATH"]
    missing = [
        name for name in required if not shutil.which(name, path=environment["PATH"])
    ]
    if missing:
        raise PublisherEnvironmentError(
            "Missing GUI profiling tools: "
            + ", ".join(missing)
            + "; run sudo bash cvmfs/install_prefetch_tools.sh on the publisher"
        )
    return environment


def container_runtime() -> str:
    runtime = (
        os.environ.get("NEURODESK_CONTAINER_RUNTIME")
        or shutil.which("apptainer")
        or shutil.which("singularity")
    )
    if not runtime:
        raise PublisherEnvironmentError(
            "Install Apptainer or Singularity to profile container startup"
        )
    return runtime


def parse_trace(image: Path, trace: Path, command: str) -> list[Path]:
    """Parse strace -yy output preserving exact first-open order."""
    opened: list[Path] = []
    seen: set[Path] = set()
    image_prefix = str(image) + "/"
    for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
        # -yy annotates successful descriptors with their resolved path.
        match = re.search(r"= \d+<(/[^>]+)>", line) or re.search(
            r'execve\("(/[^\"]+)".*\)\s+= 0', line
        )
        if not match:
            continue
        value = match[1]
        if value.startswith(image_prefix):
            value = value[len(str(image)) :]
        if any(
            part
            in {
                "dev",
                "proc",
                "sys",
                "tmp",
                "run",
                "home",
                "root",
                "neurodesk-prefetch-profile",
            }
            for part in PurePosixPath(value).parts[1:2]
        ):
            continue
        path = resolve_image_path(image, value)
        if path.is_file() and path not in seen:
            seen.add(path)
            opened.append(path)
    if not opened:
        raise ValueError(f"No image files recorded during {command} startup")
    return opened


def trace_dependencies(
    image: Path,
    traces: Path,
    commands: Sequence[str] = ("fsl", "fsleyes"),
) -> dict[str, list[Path]]:
    result: dict[str, list[Path]] = {}
    for command in commands:
        trace = traces / (command + ".trace")
        result[command] = parse_trace(image, trace, command)
    return result


def stop_process(process: subprocess.Popen, *, grace: int = 5) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)


STRACE_TRACE_CANDIDATES = (
    # strace >= 5.2 supports '?' for optional syscalls, which works across both
    # x86_64 (has open) and aarch64 (no open) as well as older strace builds
    # lacking openat2 (e.g. Ubuntu 20.04 strace 5.5).
    "trace=?open,openat,?openat2,execve",
    # Fallbacks for strace < 5.2 (no '?' support), e.g. Ubuntu 18.04 / CentOS 7.
    "trace=open,openat,execve",
    "trace=openat,execve",
    "trace=file",
)


def _is_invalid_strace_syscall_error(output_text: str) -> bool:
    return "invalid system call" in output_text.lower()


def record_gui_profiles(
    image: Path, traces: Path, profiles: Sequence[PrefetchProfile]
) -> None:
    """Run under xvfb-run and require each GUI application window to appear."""
    runtime = container_runtime()
    authority = traces / "Xauthority"
    shutil.copyfile(os.environ["XAUTHORITY"], authority)
    candidate_index = 0
    for profile in profiles:
        command = profile.command
        title = profile.window_title or command
        while True:
            trace_expr = STRACE_TRACE_CANDIDATES[candidate_index]
            with (traces / (command + ".log")).open("w+", encoding="utf-8") as output:
                process = subprocess.Popen(
                    [
                        runtime,
                        "exec",
                        "--cleanenv",
                        "--containall",
                        "--bind",
                        f"{traces}:/neurodesk-prefetch-profile",
                        "--bind",
                        "/tmp/.X11-unix:/tmp/.X11-unix:ro",
                        "--env",
                        "DISPLAY=" + os.environ["DISPLAY"],
                        "--env",
                        "XAUTHORITY=/neurodesk-prefetch-profile/Xauthority",
                        "--env",
                        "LIBGL_ALWAYS_SOFTWARE=1",
                        str(image),
                        "strace",
                        "-f",
                        "-qq",
                        "-yy",
                        "-s",
                        "4096",
                        "-e",
                        trace_expr,
                        "-o",
                        f"/neurodesk-prefetch-profile/{command}.trace",
                        command,
                        *profile.args,
                    ],
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + profile.timeout_seconds
                    title_pattern = re.compile(
                        re.escape(title) + r"(?:$|[ :\-])", re.IGNORECASE
                    )
                    while time.monotonic() < deadline:
                        windows = subprocess.run(
                            ["xwininfo", "-root", "-tree"],
                            capture_output=True,
                            text=True,
                            check=True,
                            timeout=5,
                        ).stdout
                        names = re.findall(
                            r'^\s+0x[0-9a-f]+\s+"([^\"]*)"',
                            windows,
                            re.MULTILINE | re.IGNORECASE,
                        )
                        if any(
                            title_pattern.match(name)
                            and not re.search(
                                r"\b(error|warning|failed)\b", name, re.IGNORECASE
                            )
                            for name in names
                        ):
                            # Allow the initial canvas and widgets to finish loading.
                            if profile.settle_seconds > 0:
                                time.sleep(profile.settle_seconds)
                            if process.poll() is None:
                                break
                        if process.poll() is not None:
                            break
                        time.sleep(0.25)
                    else:
                        output.seek(0)
                        raise ValueError(
                            f"Timed out waiting for the {command} window: {output.read()[-4000:]}"
                        )
                    if process.poll() is not None:
                        output.seek(0)
                        log_tail = output.read()[-4000:]
                        if _is_invalid_strace_syscall_error(
                            log_tail
                        ) and candidate_index + 1 < len(STRACE_TRACE_CANDIDATES):
                            candidate_index += 1
                            continue
                        raise ValueError(
                            f"{command} exited before GUI startup: {log_tail}"
                        )
                    break
                finally:
                    stop_process(process)


def record_cli_profile(image: Path, traces: Path, profile: PrefetchProfile) -> None:
    """Run a CLI profile under strace and require a clean exit."""
    runtime = container_runtime()
    command = profile.command
    for candidate_index, trace_expr in enumerate(STRACE_TRACE_CANDIDATES):
        with (traces / (command + ".log")).open("w+", encoding="utf-8") as output:
            process = subprocess.Popen(
                [
                    runtime,
                    "exec",
                    "--cleanenv",
                    "--containall",
                    "--bind",
                    f"{traces}:/neurodesk-prefetch-profile",
                    str(image),
                    "strace",
                    "-f",
                    "-qq",
                    "-yy",
                    "-s",
                    "4096",
                    "-e",
                    trace_expr,
                    "-o",
                    f"/neurodesk-prefetch-profile/{command}.trace",
                    command,
                    *profile.args,
                ],
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                try:
                    returncode = process.wait(timeout=profile.timeout_seconds)
                except subprocess.TimeoutExpired:
                    output.seek(0)
                    raise ValueError(
                        f"Timed out waiting for CLI profile {command}: {output.read()[-4000:]}"
                    ) from None
                if returncode != 0:
                    output.seek(0)
                    log_tail = output.read()[-4000:]
                    if _is_invalid_strace_syscall_error(
                        log_tail
                    ) and candidate_index + 1 < len(STRACE_TRACE_CANDIDATES):
                        continue
                    raise ValueError(
                        f"CLI profile {command} failed with exit code {returncode}: "
                        f"{log_tail}"
                    )
                return
            finally:
                stop_process(process)


def _serialize_profiles(profiles: Sequence[PrefetchProfile]) -> str:
    return json.dumps(
        [
            {
                "command": p.command,
                "mode": p.mode,
                "window_title": p.window_title,
                "args": list(p.args),
                "triggers": list(p.triggers),
                "timeout_seconds": p.timeout_seconds,
                "settle_seconds": p.settle_seconds,
                "max_files": p.max_files,
                "max_bytes": p.max_bytes,
                "max_queue_bytes": p.max_queue_bytes,
            }
            for p in profiles
        ]
    )


def _deserialize_profiles(raw: str) -> list[PrefetchProfile]:
    items = json.loads(raw)
    return [
        PrefetchProfile(
            command=item["command"],
            mode=item["mode"],
            window_title=item.get("window_title"),
            args=tuple(item.get("args", ())),
            triggers=tuple(item.get("triggers", ("command",))),
            timeout_seconds=item["timeout_seconds"],
            settle_seconds=float(item["settle_seconds"]),
            max_files=item.get("max_files"),
            max_bytes=item.get("max_bytes"),
            max_queue_bytes=item.get("max_queue_bytes"),
        )
        for item in items
    ]


def capture_profiles(
    image: Path, profiles: Sequence[PrefetchProfile]
) -> dict[str, list[Path]]:
    gui_profiles = [profile for profile in profiles if profile.mode == "gui"]
    cli_profiles = [profile for profile in profiles if profile.mode == "cli"]
    results: dict[str, list[Path]] = {}
    with tempfile.TemporaryDirectory(prefix="neurodesk-prefetch-profile-") as temporary:
        traces = Path(temporary)
        if gui_profiles:
            environment = profiling_environment()
            profiles_file = traces / "gui_profiles.json"
            profiles_file.write_text(
                _serialize_profiles(gui_profiles), encoding="utf-8"
            )
            total_timeout = sum(
                profile.timeout_seconds + int(profile.settle_seconds) + 20
                for profile in gui_profiles
            )
            process = subprocess.Popen(
                [
                    "xvfb-run",
                    "--auto-servernum",
                    "--error-file=" + str(traces / "xvfb.log"),
                    # Window probes disconnect before the GUI connects; keep Xvfb
                    # from resetting during those gaps and rejecting new clients.
                    "--server-args=-screen 0 1280x1024x24 +extension GLX -noreset",
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--record-profiles",
                    str(image),
                    str(traces),
                    str(profiles_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                env=environment,
            )
            try:
                stdout, stderr = process.communicate(timeout=max(120, total_timeout))
                if process.returncode:
                    display_log = traces / "xvfb.log"
                    display_error = (
                        display_log.read_text(encoding="utf-8", errors="replace")[
                            -1000:
                        ]
                        if display_log.exists()
                        else ""
                    )
                    raise ValueError(
                        f"GUI profiling failed: {(stdout + stderr)[-4000:]}\n{display_error}"
                    )
            finally:
                stop_process(process, grace=10)
            for profile in gui_profiles:
                results[profile.command] = parse_trace(
                    image, traces / f"{profile.command}.trace", profile.command
                )
        for profile in cli_profiles:
            record_cli_profile(image, traces, profile)
            results[profile.command] = parse_trace(
                image, traces / f"{profile.command}.trace", profile.command
            )
    return results


def capture_startup(image: Path) -> list[Path]:
    """Capture legacy FSL GUI startup traces in first-open order."""
    legacy_profiles = (
        PrefetchProfile(command="fsl", mode="gui", window_title="FSL"),
        PrefetchProfile(command="fsleyes", mode="gui", window_title="FSLeyes"),
    )
    captured = capture_profiles(image, legacy_profiles)
    return _dedupe_ordered(_interleave_lists([captured["fsl"], captured["fsleyes"]]))


def _dedupe_ordered(paths: Iterable[Path]) -> list[Path]:
    ordered: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return ordered


def _interleave_lists(lists: Sequence[Sequence[Path]]) -> list[Path]:
    """Round-robin interleave ordered trace lists so each profile shares the head."""
    merged: list[Path] = []
    max_len = max((len(items) for items in lists), default=0)
    for index in range(max_len):
        for items in lists:
            if index < len(items):
                merged.append(items[index])
    return _dedupe_ordered(merged)


def _shebang_interpreter(path: Path, image: Path) -> Path | None:
    with path.open("rb") as source:
        header = source.readline(4096)
    if not header.startswith(b"#!"):
        return None
    parts = header[2:].decode("utf-8", errors="replace").split()
    if not parts:
        return None
    return resolve_image_path(image, parts[0])


def _expand_with_interpreters(paths: Sequence[Path], image: Path) -> list[Path]:
    expanded: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        if path not in seen:
            seen.add(path)
            expanded.append(path)
        interpreter = _shebang_interpreter(path, image)
        if interpreter is not None and interpreter not in seen:
            seen.add(interpreter)
            expanded.append(interpreter)
    return expanded


def _bootstrap_dependencies(
    directory: Path, image: Path, commands: Sequence[str]
) -> list[Path]:
    ordered: list[Path] = [
        directory / "container_runtime.sh",
        *(directory / name for name in commands),
    ]
    for name in (
        ".singularity.d/actions/exec",
        "lib64/ld-linux-x86-64.so.2",
        "lib/ld-linux-aarch64.so.1",
    ):
        candidate = resolve_image_path(image, name)
        if candidate.is_file():
            ordered.append(candidate)
    # Apptainer reads these before the traced application starts.
    environment = resolve_image_path(image, ".singularity.d/env")
    if environment.is_dir():
        for script in sorted(environment.glob("*.sh")):
            ordered.append(resolve_image_path(image, script.relative_to(image)))
    return _dedupe_ordered(ordered)


def _check_artifact_path(path: Path, *, allow_missing: bool = True) -> bool:
    """Verify an output/trigger path is a regular non-symlink file (never a FIFO)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return False
        raise ValueError(f"Required artifact is missing: {path}") from None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing to use or replace a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing to use or replace a non-regular file: {path}")
    return True


def _validate_regular_file(directory: Path, path: Path) -> int:
    path.relative_to(directory)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Bundle dependency is not a regular file: {path}")
    if not path.resolve().is_relative_to(directory.resolve()):
        raise ValueError(f"Bundle dependency escapes container directory: {path}")
    return st.st_size


def validate_dependencies(
    repo: Path,
    directory: Path,
    dependencies: Sequence[Path],
    *,
    max_bytes: int | None = None,
    max_queue_bytes: int | None = None,
    max_files: int | None = None,
) -> list[str]:
    byte_cap = MAX_BUNDLE_BYTES if max_bytes is None else max_bytes
    queue_cap = DEFAULT_MAX_QUEUE_BYTES if max_queue_bytes is None else max_queue_bytes
    ordered = _dedupe_ordered(dependencies)
    if max_files is not None and len(ordered) > max_files:
        raise ValueError(f"Startup bundle exceeds {max_files} files: {len(ordered)}")
    total_bytes = 0
    total_queue_bytes = 0
    repo_paths: list[str] = []
    for path in ordered:
        size = _validate_regular_file(directory, path)
        repo_path = "/" + path.relative_to(repo).as_posix()
        total_bytes += size
        total_queue_bytes += queue_entry_bytes(repo_path)
        repo_paths.append(repo_path)
    if total_bytes > byte_cap:
        raise ValueError(f"Startup bundle exceeds {byte_cap} bytes: {total_bytes}")
    if total_queue_bytes > queue_cap:
        raise ValueError(
            f"Startup bundle exceeds {queue_cap} queue bytes: {total_queue_bytes}"
        )
    return repo_paths


def budget_dependencies(
    repo: Path,
    directory: Path,
    required: Sequence[Path],
    optional: Sequence[Path],
    *,
    max_bytes: int,
    max_queue_bytes: int,
    max_files: int | None = None,
) -> tuple[list[str], int]:
    """Validate all dependencies and cap first-open list to pipe and byte budgets."""
    required_ordered = _dedupe_ordered(required)
    required_set = set(required_ordered)
    optional_ordered = [p for p in _dedupe_ordered(optional) if p not in required_set]

    # Validate every path up front so symlink escapes or missing files never hide
    # behind queue truncation.
    sizes: dict[Path, int] = {}
    for path in (*required_ordered, *optional_ordered):
        sizes[path] = _validate_regular_file(directory, path)

    selected: list[str] = []
    total_bytes = 0
    total_queue_bytes = 0
    for path in required_ordered:
        repo_path = "/" + path.relative_to(repo).as_posix()
        size = sizes[path]
        entry_queue = queue_entry_bytes(repo_path)
        total_bytes += size
        total_queue_bytes += entry_queue
        selected.append(repo_path)
    if total_bytes > max_bytes:
        raise ValueError(f"Startup bundle exceeds {max_bytes} bytes: {total_bytes}")
    if total_queue_bytes > max_queue_bytes:
        raise ValueError(
            f"Required startup files exceed {max_queue_bytes} queue bytes: "
            f"{total_queue_bytes}"
        )
    if max_files is not None and len(selected) > max_files:
        raise ValueError(
            f"Required startup files exceed {max_files} files: {len(selected)}"
        )

    added_optional = 0
    for path in optional_ordered:
        if max_files is not None and len(selected) >= max_files:
            break
        repo_path = "/" + path.relative_to(repo).as_posix()
        size = sizes[path]
        entry_queue = queue_entry_bytes(repo_path)
        if total_queue_bytes + entry_queue > max_queue_bytes:
            break
        if total_bytes + size > max_bytes:
            continue
        selected.append(repo_path)
        total_bytes += size
        total_queue_bytes += entry_queue
        added_optional += 1

    if optional_ordered and added_optional == 0:
        raise ValueError(
            f"No traced startup files fit within budget "
            f"(max_bytes={max_bytes}, max_queue_bytes={max_queue_bytes})"
        )
    dropped = len(optional_ordered) - added_optional
    return selected, dropped


def _target_budgets(
    profiles: Sequence[PrefetchProfile],
) -> tuple[int, int, int | None]:
    byte_caps = [p.max_bytes for p in profiles if p.max_bytes is not None]
    queue_caps = [p.max_queue_bytes for p in profiles if p.max_queue_bytes is not None]
    file_caps = [p.max_files for p in profiles if p.max_files is not None]
    return (
        min(byte_caps) if byte_caps else MAX_BUNDLE_BYTES,
        min(queue_caps) if queue_caps else DEFAULT_MAX_QUEUE_BYTES,
        min(file_caps) if file_caps else None,
    )


def plan_targets(
    directory: Path,
    image_basename: str,
    prefetch_spec: PrefetchSpec,
    *,
    output_directory: Path | None = None,
) -> list[BundleTarget]:
    out_dir = directory if output_directory is None else output_directory
    targets: list[BundleTarget] = []
    for profile in prefetch_spec.profiles:
        if "command" in profile.triggers:
            max_bytes, max_queue_bytes, max_files = _target_budgets((profile,))
            targets.append(
                BundleTarget(
                    name=profile.command,
                    trigger=directory / profile.command,
                    manifest=out_dir / f".cvmfsbundle-{profile.command}",
                    trigger_content=None,
                    profiles=(profile,),
                    max_bytes=max_bytes,
                    max_queue_bytes=max_queue_bytes,
                    max_files=max_files,
                )
            )
    module_profiles = tuple(
        profile for profile in prefetch_spec.profiles if "module" in profile.triggers
    )
    if module_profiles:
        max_bytes, max_queue_bytes, max_files = _target_budgets(module_profiles)
        targets.append(
            BundleTarget(
                name=CVMFS_STARTUP_TRIGGER,
                trigger=out_dir / CVMFS_STARTUP_TRIGGER,
                manifest=out_dir / (".cvmfsbundle-" + CVMFS_STARTUP_TRIGGER),
                trigger_content=f"neurodesk-startup-v2\n{image_basename}\n".encode(),
                profiles=module_profiles,
                max_bytes=max_bytes,
                max_queue_bytes=max_queue_bytes,
                max_files=max_files,
            )
        )
    return targets


def _manifest_is_current(repo: Path, directory: Path, target: BundleTarget) -> bool:
    trigger_exists = _check_artifact_path(target.trigger, allow_missing=True)
    manifest_exists = _check_artifact_path(target.manifest, allow_missing=True)
    if not trigger_exists or not manifest_exists:
        return False
    if (
        target.trigger_content is not None
        and target.trigger.read_bytes() != target.trigger_content
    ):
        return False
    try:
        previous = json.loads(target.manifest.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            return False
        values = previous.get("dependencies")
        if not isinstance(values, list) or not values:
            return False
        if any(
            not isinstance(value, str)
            or not value.startswith("/")
            or ".." in PurePosixPath(value).parts
            for value in values
        ):
            return False
        if len(set(values)) != len(values):
            return False
        paths = [repo / value.lstrip("/") for value in values]
        expected = {
            **BUNDLE_SCHEMA,
            "dependencies": validate_dependencies(
                repo,
                directory,
                paths,
                max_bytes=target.max_bytes,
                max_queue_bytes=target.max_queue_bytes,
                max_files=target.max_files,
            ),
        }
        required_names = ("container_runtime.sh", *(p.command for p in target.profiles))
        required = {
            "/" + (directory / name).relative_to(repo).as_posix()
            for name in required_names
        }
        return previous == expected and required.issubset(values)
    except (ValueError, KeyError, TypeError, OSError):
        return False


def _obsolete_artifacts(directory: Path, targets: Sequence[BundleTarget]) -> list[Path]:
    """Find published .cvmfsbundle-* or .neurodesk-startup files no longer declared."""
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Artifact output directory is not a directory: {directory}")
    desired_manifests = {target.manifest.name for target in targets}
    wants_module_trigger = any(
        target.trigger.name == CVMFS_STARTUP_TRIGGER for target in targets
    )
    obsolete: list[Path] = []
    for child in sorted(directory.iterdir()):
        name = child.name
        if name.startswith(".cvmfsbundle-") and name not in desired_manifests:
            obsolete.append(child)
        elif name == CVMFS_STARTUP_TRIGGER and not wants_module_trigger:
            obsolete.append(child)
    for path in obsolete:
        _check_artifact_path(path, allow_missing=False)
    return obsolete


def _resolve_trace_dir(
    traces: Path, image_dir_name: str, *, multi_container: bool = False
) -> Path:
    per_image = traces / image_dir_name
    if per_image.is_dir():
        return per_image
    if multi_container:
        raise ValueError(
            f"Missing per-image trace directory {per_image} when publishing "
            "multiple containers with --traces"
        )
    return traces


def _validate_declared_commands(
    directory: Path, spec: ContainerSpec, prefetch_spec: PrefetchSpec
) -> None:
    deployed = set(spec.commands)
    for profile in prefetch_spec.profiles:
        if profile.command not in deployed:
            raise ValueError(
                f"Prefetch profile command '{profile.command}' is not listed in "
                f"{directory / 'commands.txt'}"
            )
        wrapper = directory / profile.command
        _check_artifact_path(wrapper, allow_missing=False)


def latest_entries(
    log: Path, *, only: Sequence[str] | None = None
) -> list[ContainerEntry]:
    latest: dict[tuple[str, str], ContainerEntry] = {}
    for entry in parse_log(log):
        key = (entry.tool, entry.version)
        previous = latest.get(key)
        if previous is None or entry.builddate > previous.builddate:
            latest[key] = entry
    entries = [latest[key] for key in sorted(latest)]
    if only:
        requested = set(only)
        filtered = [
            entry
            for entry in entries
            if entry.image in requested or f"{entry.tool}/{entry.version}" in requested
        ]
        if not filtered:
            raise ValueError(
                f"No log entries matched --only filter: {', '.join(sorted(requested))}"
            )
        return filtered
    return entries


def _normalize_arch(machine: str) -> str:
    lowered = machine.strip().lower()
    if lowered in ("x86_64", "amd64"):
        return "x86_64"
    if lowered in ("aarch64", "arm64"):
        return "aarch64"
    return lowered


def _entry_arch(entry: ContainerEntry) -> str:
    return "aarch64" if entry.tool.endswith("_arm64") else "x86_64"


def _can_live_capture_arch(entry: ContainerEntry) -> bool:
    return _entry_arch(entry) == _normalize_arch(platform.machine())


def _script_fingerprint() -> str:
    digest = hashlib.sha256()
    for source_path in (
        Path(__file__).resolve(),
        Path(_artifact_renderer.__file__).resolve(),
    ):
        digest.update(source_path.name.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(source_path.read_bytes())
        digest.update(b"\x00")
    return digest.hexdigest()


def _failure_fingerprint(
    directory: Path, image_basename: str, *, script_hash: str
) -> str:
    digest = hashlib.sha256()
    digest.update(script_hash.encode("ascii"))
    digest.update(b"\x00")
    digest.update(image_basename.encode("utf-8"))
    digest.update(b"\x00")
    image = directory / image_basename
    if image.is_dir() and not image.is_symlink():
        try:
            manifest = resolve_image_path(image, PREFETCH_MANIFEST_RELPATH)
            try:
                manifest_stat = os.lstat(manifest)
            except FileNotFoundError:
                digest.update(b"manifest:absent")
            else:
                if not stat.S_ISREG(manifest_stat.st_mode):
                    digest.update(b"manifest:nonreg")
                elif not manifest.resolve().is_relative_to(image.resolve()):
                    digest.update(b"manifest:escape")
                else:
                    digest.update(b"manifest:file:")
                    digest.update(manifest.read_bytes())
        except (OSError, ValueError) as error:
            digest.update(f"manifest:error:{type(error).__name__}:{error}".encode())
    else:
        digest.update(b"image:not-unpacked")
    return digest.hexdigest()


def _failure_state_path(failure_state_dir: Path, image_name: str) -> Path:
    if (
        not image_name
        or image_name in {".", ".."}
        or "/" in image_name
        or "\\" in image_name
    ):
        raise ValueError(f"Unsafe image name for failure state: {image_name!r}")
    return failure_state_dir / f"{image_name}.json"


def _paths_overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _validate_host_directory(
    root: Path,
    relative_parts: Sequence[str] = (),
    *,
    forbidden_root: Path | None = None,
    label: str = "Output",
) -> Path:
    """Reject symlinks/non-directories along a writable root and prevent repo aliasing."""
    try:
        root_stat = os.lstat(root)
    except FileNotFoundError:
        root_stat = None
    if root_stat is not None and (
        stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode)
    ):
        raise PublisherEnvironmentError(f"{label} root is not a real directory: {root}")

    resolved_root = root.resolve()
    resolved_forbidden = (
        forbidden_root.resolve() if forbidden_root is not None else None
    )
    if resolved_forbidden is not None and _paths_overlap(
        resolved_root, resolved_forbidden
    ):
        raise PublisherEnvironmentError(
            f"{label} root must not alias or overlap --repo-root: {root}"
        )

    current = root
    for part in relative_parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            st = None
        if st is not None and (
            stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode)
        ):
            raise PublisherEnvironmentError(
                f"{label} directory component is not a real directory: {current}"
            )
        resolved_current = current.resolve()
        if not resolved_current.is_relative_to(resolved_root):
            raise PublisherEnvironmentError(
                f"{label} directory escapes {label.lower()} root: {current}"
            )
        if resolved_forbidden is not None and _paths_overlap(
            resolved_current, resolved_forbidden
        ):
            raise PublisherEnvironmentError(
                f"{label} directory overlaps --repo-root: {current}"
            )
    return current


def _is_recently_failed(
    failure_state_dir: Path,
    image_name: str,
    fingerprint: str,
    retry_minutes: int,
    *,
    now: float | None = None,
) -> tuple[bool, float | None]:
    if retry_minutes <= 0:
        return False, None
    path = _failure_state_path(failure_state_dir, image_name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PublisherEnvironmentError(
            f"Refusing to read non-regular failure state file: {path}"
        )
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, None
    if not isinstance(record, dict):
        return False, None
    if record.get("fingerprint") != fingerprint:
        return False, None
    failed_at = record.get("failed_at")
    if isinstance(failed_at, bool) or not isinstance(failed_at, (int, float)):
        return False, None
    try:
        failed_at_float = float(failed_at)
    except OverflowError:
        return False, None
    if not math.isfinite(failed_at_float):
        return False, None
    current_time = time.time() if now is None else now
    age_seconds = current_time - failed_at_float
    if age_seconds < 0:
        # Future timestamps (clock jump or hand-edited record) must not block retries indefinitely.
        return False, None
    if age_seconds < retry_minutes * 60:
        return True, age_seconds / 60.0
    return False, None


def _record_failure(
    failure_state_dir: Path,
    image_name: str,
    fingerprint: str,
    error: str,
    *,
    now: float | None = None,
) -> None:
    path = _failure_state_path(failure_state_dir, image_name)
    try:
        _check_artifact_path(path, allow_missing=True)
    except ValueError as state_error:
        raise PublisherEnvironmentError(str(state_error)) from state_error
    payload = {
        "image": image_name,
        "fingerprint": fingerprint,
        "failed_at": time.time() if now is None else now,
        "error": error[:4000],
    }
    try:
        write_artifact(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    except OSError as state_error:
        raise PublisherEnvironmentError(
            f"Failed writing failure state file {path}: {state_error}"
        ) from state_error


def _clear_failure(failure_state_dir: Path, image_name: str) -> None:
    path = _failure_state_path(failure_state_dir, image_name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PublisherEnvironmentError(
            f"Refusing to remove non-regular failure state file: {path}"
        )
    try:
        path.unlink(missing_ok=True)
    except OSError as state_error:
        raise PublisherEnvironmentError(
            f"Failed removing failure state file {path}: {state_error}"
        ) from state_error


def publish_container(
    repo: Path,
    entry: ContainerEntry,
    *,
    check: bool = False,
    refresh: bool = False,
    traces: Path | None = None,
    multi_container: bool = False,
    output_root: Path | None = None,
) -> bool:
    directory = repo / "containers" / entry.image
    if output_root is not None:
        output_directory = _validate_host_directory(
            output_root,
            ("containers", entry.image),
            forbidden_root=repo,
            label="Output",
        )
    else:
        output_directory = directory
    if not (directory / "commands.txt").is_file():
        if (entry.tool, entry.version) == (
            CVMFS_STARTUP_MODULE.name,
            CVMFS_STARTUP_MODULE.version,
        ):
            print(
                f"[WARN] Startup bundle deferred until {entry.image} is installed",
                file=sys.stderr,
            )
        return False

    image_basename = f"{entry.image}.simg"
    module = ModuleId(entry.tool, entry.version)
    prefetch_spec = read_prefetch_spec(directory, image_basename, module, strict=True)
    targets: list[BundleTarget] = []
    if prefetch_spec is not None and prefetch_spec.enabled:
        spec = read_container_inventory(directory)
        _validate_declared_commands(directory, spec, prefetch_spec)
        targets = plan_targets(
            directory,
            spec.image_basename,
            prefetch_spec,
            output_directory=output_directory,
        )

    # Always validate output paths and obsolete artifacts before any capture or
    # write (including under --refresh) so FIFOs/symlinks fail fast.
    obsolete = _obsolete_artifacts(output_directory, targets)
    for target in targets:
        _check_artifact_path(
            target.trigger, allow_missing=(target.trigger_content is not None)
        )
        _check_artifact_path(target.manifest, allow_missing=True)

    stale = [
        target
        for target in targets
        if refresh or not _manifest_is_current(repo, directory, target)
    ]
    if stale and traces is None and not _can_live_capture_arch(entry):
        if not check:
            print(
                f"[INFO] Skipping live prefetch capture for {entry.image}: "
                f"{_entry_arch(entry)} image on {_normalize_arch(platform.machine())} host",
                file=sys.stderr,
            )
        stale = []
    if not stale and not obsolete:
        return False
    if check:
        return True

    planned_writes: list[tuple[BundleTarget, list[str], int]] = []
    if stale:
        image = directory / spec.image_basename
        if not image.is_dir() or image.is_symlink():
            raise ValueError(f"Startup bundles require an unpacked image: {image}")

        needed_profiles: list[PrefetchProfile] = []
        seen_commands: set[str] = set()
        for target in stale:
            for profile in target.profiles:
                if profile.command not in seen_commands:
                    seen_commands.add(profile.command)
                    needed_profiles.append(profile)

        if traces is not None:
            trace_root = _resolve_trace_dir(
                traces, entry.image, multi_container=multi_container
            )
            captured = trace_dependencies(
                image, trace_root, [profile.command for profile in needed_profiles]
            )
        else:
            captured = capture_profiles(image, needed_profiles)

        # Validate and budget every target in memory before writing any artifact.
        for target in stale:
            commands = [profile.command for profile in target.profiles]
            required = _bootstrap_dependencies(directory, image, commands)
            per_profile_traced = [
                _expand_with_interpreters(captured[profile.command], image)
                for profile in target.profiles
            ]
            optional = (
                per_profile_traced[0]
                if len(per_profile_traced) == 1
                else _interleave_lists(per_profile_traced)
            )
            dependencies, dropped = budget_dependencies(
                repo,
                directory,
                required,
                optional,
                max_bytes=target.max_bytes,
                max_queue_bytes=target.max_queue_bytes,
                max_files=target.max_files,
            )
            planned_writes.append((target, dependencies, dropped))

    for target, dependencies, dropped in planned_writes:
        try:
            write_artifact(
                target.manifest,
                (
                    json.dumps(
                        {**BUNDLE_SCHEMA, "dependencies": dependencies}, indent=2
                    )
                    + "\n"
                ).encode(),
            )
            if target.trigger_content is not None:
                write_artifact(target.trigger, target.trigger_content)
        except OSError as error:
            raise PublisherEnvironmentError(
                f"Failed writing prefetch artifact for {entry.image}: {error}"
            ) from error
        queue_bytes = sum(queue_entry_bytes(dep) for dep in dependencies)
        suffix = f" ({dropped} capped by queue/byte budget)" if dropped else ""
        print(
            f"[INFO] Published {entry.image} {target.name} bundle with "
            f"{len(dependencies)} files "
            f"({queue_bytes}/{target.max_queue_bytes} queue bytes){suffix}"
        )

    for path in obsolete:
        try:
            path.unlink()
        except OSError as error:
            raise PublisherEnvironmentError(
                f"Failed removing obsolete prefetch artifact {path}: {error}"
            ) from error
        print(
            f"[INFO] Removed obsolete prefetch artifact {path.name} from {entry.image}"
        )
    return True


def reconcile_all(
    repo: Path,
    log: Path,
    *,
    check: bool = False,
    refresh: bool = False,
    traces: Path | None = None,
    only: Sequence[str] | None = None,
    output_root: Path | None = None,
    failure_state_dir: Path | None = None,
    retry_minutes: int = DEFAULT_RETRY_MINUTES,
) -> PublishResult:
    if retry_minutes < 0:
        raise ValueError(f"--retry-minutes must be non-negative: {retry_minutes}")
    if not repo.is_dir():
        raise ValueError(f"Repository root is not a directory: {repo}")
    if output_root is not None:
        _validate_host_directory(
            output_root, ("containers",), forbidden_root=repo, label="Output"
        )
    if failure_state_dir is not None:
        _validate_host_directory(
            failure_state_dir,
            (),
            forbidden_root=repo,
            label="Failure state",
        )

    entries = latest_entries(log, only=only)
    multi_container = False
    if traces is not None and not check:
        active_prefetch = 0
        for entry in entries:
            directory = repo / "containers" / entry.image
            if not (directory / "commands.txt").is_file():
                continue
            try:
                prefetch_spec = read_prefetch_spec(
                    directory,
                    f"{entry.image}.simg",
                    ModuleId(entry.tool, entry.version),
                    strict=False,
                )
            except (OSError, ValueError):
                continue
            if prefetch_spec is not None and prefetch_spec.enabled:
                active_prefetch += 1
        multi_container = active_prefetch > 1

    script_hash = _script_fingerprint() if failure_state_dir is not None else ""
    published: list[str] = []
    errors: list[tuple[str, str]] = []
    skipped_failed: list[str] = []
    for entry in entries:
        directory = repo / "containers" / entry.image
        fingerprint = ""
        if failure_state_dir is not None and (directory / "commands.txt").is_file():
            fingerprint = _failure_fingerprint(
                directory, f"{entry.image}.simg", script_hash=script_hash
            )
            if not refresh:
                recently_failed, age_minutes = _is_recently_failed(
                    failure_state_dir,
                    entry.image,
                    fingerprint,
                    retry_minutes,
                )
                if recently_failed:
                    print(
                        f"[WARN] Skipping {entry.image}: prefetch failed "
                        f"{age_minutes:.1f} minutes ago with the same manifest and "
                        f"publisher script (retry after {retry_minutes} minutes)",
                        file=sys.stderr,
                    )
                    skipped_failed.append(entry.image)
                    continue
        try:
            changed = publish_container(
                repo,
                entry,
                check=check,
                refresh=refresh,
                traces=traces,
                multi_container=multi_container,
                output_root=output_root,
            )
            if changed:
                published.append(entry.image)
            if failure_state_dir is not None and (not check or not changed):
                _clear_failure(failure_state_dir, entry.image)
        except PublisherEnvironmentError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(
                f"[ERROR] Skipping startup bundle for {entry.image}: {error}",
                file=sys.stderr,
            )
            if failure_state_dir is not None and fingerprint:
                _record_failure(failure_state_dir, entry.image, fingerprint, str(error))
            errors.append((entry.image, str(error)))
    return PublishResult(
        changed=bool(published),
        published_images=tuple(published),
        errors=tuple(errors),
        skipped_failed=tuple(skipped_failed),
    )


def publish(
    repo: Path,
    log: Path,
    *,
    check: bool = False,
    refresh: bool = False,
    traces: Path | None = None,
    only: Sequence[str] | None = None,
    output_root: Path | None = None,
    failure_state_dir: Path | None = None,
    retry_minutes: int = DEFAULT_RETRY_MINUTES,
) -> bool:
    result = reconcile_all(
        repo,
        log,
        check=check,
        refresh=refresh,
        traces=traces,
        only=only,
        output_root=output_root,
        failure_state_dir=failure_state_dir,
        retry_minutes=retry_minutes,
    )
    if result.errors and not result.changed:
        image, message = result.errors[0]
        raise ValueError(f"{image}: {message}")
    return result.changed


def main() -> int:
    if sys.argv[1:2] in (["--record-profiles"], ["--record-guis"]):

        def interrupted(signum, frame):
            raise SystemExit(2)

        signal.signal(signal.SIGTERM, interrupted)
        try:
            if sys.argv[1] == "--record-profiles":
                profiles = _deserialize_profiles(
                    Path(sys.argv[4]).read_text(encoding="utf-8")
                )
            else:
                profiles = [
                    PrefetchProfile(command="fsl", mode="gui", window_title="FSL"),
                    PrefetchProfile(
                        command="fsleyes", mode="gui", window_title="FSLeyes"
                    ),
                ]
            record_gui_profiles(Path(sys.argv[2]), Path(sys.argv[3]), profiles)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(error, file=sys.stderr)
            return 2
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Record startup traces again for declared container builds",
    )
    parser.add_argument(
        "--traces",
        type=Path,
        help="Use existing strace -yy traces instead of launching containers",
    )
    parser.add_argument(
        "--only",
        action="append",
        help="Restrict check/publish/refresh to a specific image name or tool/version (repeatable)",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Write .cvmfsbundle-* and .neurodesk-startup artifacts under this root instead of --repo-root",
    )
    parser.add_argument(
        "--failure-state-dir",
        type=Path,
        default=None,
        help="Directory outside CVMFS to record per-image failure backoff state",
    )
    parser.add_argument(
        "--retry-minutes",
        type=int,
        default=DEFAULT_RETRY_MINUTES,
        help=f"Minutes to back off retrying a failed image with unchanged manifest/script (default: {DEFAULT_RETRY_MINUTES})",
    )
    args = parser.parse_args()
    if args.retry_minutes < 0:
        parser.error("--retry-minutes must be non-negative")
    try:
        result = reconcile_all(
            args.repo_root.resolve(),
            args.log,
            check=args.check,
            refresh=args.refresh,
            traces=args.traces,
            only=args.only,
            output_root=args.output_root,
            failure_state_dir=args.failure_state_dir,
            retry_minutes=args.retry_minutes,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"[ERROR] Cannot publish startup bundle: {error}", file=sys.stderr)
        return 2
    if args.check:
        if result.changed:
            return 1
        return EXIT_SKIPPED_ERRORS if result.errors else 0
    if result.errors:
        return EXIT_PARTIAL if result.changed else EXIT_SKIPPED_ERRORS
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
