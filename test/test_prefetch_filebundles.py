import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from artifact_renderer import (
    PREFETCH_MANIFEST_RELPATH,
    read_container_inventory,
    render_module,
)
from cvmfs import prefetch_filebundles as prefetch
from cvmfs import reconcile_module_files as reconcile
from test.support.module_engines import module_init
from test.support.paths import ROOT
from test.support.shell import clean_env


IMAGE = "fsl_6.0.7.23_20261013"
TRIGGER = ".neurodesk-startup"


def _write_prefetch_manifest(image: Path, payload: dict) -> Path:
    manifest = image / PREFETCH_MANIFEST_RELPATH
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return manifest


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repository with spaces"
    directory = repo / "containers" / IMAGE
    image = directory / (IMAGE + ".simg")
    fsl = image / "opt/fsl-6.0.7.23"
    for relative in ("bin", "etc/fslconf", "lib"):
        (fsl / relative).mkdir(parents=True)
    (directory / "commands.txt").write_text("fsl\nfsleyes\n")
    (directory / "env.txt").write_text("DEPLOY_ENV_FSLDIR=BASEPATH/opt/fsl-6.0.7.23\n")
    for name in ("container_runtime.sh", "fsl", "fsleyes"):
        (directory / name).write_text("#!/bin/bash\n")
    for name in ("fsl", "fsleyes"):
        (fsl / "bin" / name).write_text("#!/bin/bash\n")
    (fsl / "etc/fslconf/fsl.sh").write_text("export FSLOUTPUTTYPE=NIFTI_GZ\n")
    (fsl / "lib/zzz-first.so").write_text("first opened\n")
    (fsl / "lib/aaa-second.so").write_text("second opened\n")
    (image / ".singularity.d/env").mkdir(parents=True)
    (image / ".singularity.d/env/90-environment.sh").write_text(
        "export FSLDIR=/opt/fsl-6.0.7.23\n"
    )
    (image / "usr/bin").mkdir(parents=True)
    (image / "usr/bin/bash").write_text("shell\n")
    (image / "bin").symlink_to("/usr/bin")
    (fsl / "data").mkdir()
    (fsl / "data/big-model.nii.gz").write_bytes(b"do not prefetch")
    traces = repo / "traces"
    traces.mkdir()
    (traces / "fsl.trace").write_text(
        '123 execve("/opt/fsl-6.0.7.23/bin/fsl", [], []) = 0\n'
        '123 openat(AT_FDCWD, "/opt/fsl-6.0.7.23/lib/zzz-first.so", O_RDONLY) = 3</opt/fsl-6.0.7.23/lib/zzz-first.so>\n'
        '123 openat(AT_FDCWD, "/opt/fsl-6.0.7.23/etc/fslconf/fsl.sh", O_RDONLY) = 4</opt/fsl-6.0.7.23/etc/fslconf/fsl.sh>\n'
        '123 openat(AT_FDCWD, "/absent", O_RDONLY) = -1 ENOENT\n'
        '123 openat(AT_FDCWD, "/", O_RDONLY|O_DIRECTORY) = 3</>\n'
        '123 openat(AT_FDCWD, "/tmp/runtime", O_RDONLY) = 3</tmp/runtime>\n'
    )
    (traces / "fsleyes.trace").write_text(
        '124 execve("/opt/fsl-6.0.7.23/bin/fsleyes", [], []) = 0\n'
        '124 openat(AT_FDCWD, "/opt/fsl-6.0.7.23/lib/aaa-second.so", O_RDONLY) = 3</opt/fsl-6.0.7.23/lib/aaa-second.so>\n'
        '124 openat(AT_FDCWD, "/opt/fsl-6.0.7.23/etc/fslconf/fsl.sh", O_RDONLY) = 4</opt/fsl-6.0.7.23/etc/fslconf/fsl.sh>\n'
    )
    log = tmp_path / "log.txt"
    log.write_text(f"{IMAGE} categories:structural imaging,\n")
    return repo, directory, image, fsl, log


def cli(repo, log, *args, use_traces=True):
    cmd = [
        sys.executable,
        str(ROOT / "cvmfs/prefetch_filebundles.py"),
        "--repo-root",
        str(repo),
        "--log",
        str(log),
    ]
    if use_traces:
        cmd.extend(["--traces", str(repo / "traces")])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_cli_publishes_first_open_ordered_wrapper_and_module_bundles_and_reuses(
    repository,
):
    repo, directory, image, fsl, log = repository
    assert cli(repo, log, "--check").returncode == 1
    assert not (directory / TRIGGER).exists()
    result = cli(repo, log)
    assert result.returncode == 0, result.stderr
    prefix = f"/containers/{IMAGE}"

    # Dedicated per-command wrapper bundles preserve exact first-open order.
    fsl_bundle = json.loads((directory / ".cvmfsbundle-fsl").read_text())
    assert fsl_bundle == {
        "name": "CVMFS_BUNDLE",
        "version": "1.0.0",
        "encoding": "UTF-8",
        "dependencies": [
            f"{prefix}/container_runtime.sh",
            f"{prefix}/fsl",
            f"{prefix}/{IMAGE}.simg/.singularity.d/env/90-environment.sh",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/bin/fsl",
            f"{prefix}/{IMAGE}.simg/usr/bin/bash",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/zzz-first.so",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/etc/fslconf/fsl.sh",
        ],
    }
    fsleyes_bundle = json.loads((directory / ".cvmfsbundle-fsleyes").read_text())
    assert fsleyes_bundle["dependencies"] == [
        f"{prefix}/container_runtime.sh",
        f"{prefix}/fsleyes",
        f"{prefix}/{IMAGE}.simg/.singularity.d/env/90-environment.sh",
        f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/bin/fsleyes",
        f"{prefix}/{IMAGE}.simg/usr/bin/bash",
        f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/aaa-second.so",
        f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/etc/fslconf/fsl.sh",
    ]

    # Module-load trigger bundle interleaves profiles round-robin in first-open order.
    manifest = directory / (".cvmfsbundle-" + TRIGGER)
    actual = json.loads(manifest.read_text())
    assert actual == {
        "name": "CVMFS_BUNDLE",
        "version": "1.0.0",
        "encoding": "UTF-8",
        "dependencies": [
            f"{prefix}/container_runtime.sh",
            f"{prefix}/fsl",
            f"{prefix}/fsleyes",
            f"{prefix}/{IMAGE}.simg/.singularity.d/env/90-environment.sh",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/bin/fsl",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/bin/fsleyes",
            f"{prefix}/{IMAGE}.simg/usr/bin/bash",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/zzz-first.so",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/aaa-second.so",
            f"{prefix}/{IMAGE}.simg/opt/fsl-6.0.7.23/etc/fslconf/fsl.sh",
        ],
    }
    assert (
        directory / TRIGGER
    ).read_bytes() == f"neurodesk-startup-v2\n{IMAGE}.simg\n".encode()

    before = manifest.stat().st_mtime_ns
    # A valid published profile needs no display, runtime, or previous traces.
    shutil.rmtree(repo / "traces")
    assert cli(repo, log, "--check", use_traces=False).returncode == 0
    assert cli(repo, log, use_traces=False).returncode == 0
    assert manifest.stat().st_mtime_ns == before
    assert cli(repo, log, "--refresh", "--check", use_traces=False).returncode == 1
    (fsl / "etc/fslconf/fsl.sh").unlink()
    assert cli(repo, log, "--check", use_traces=False).returncode == 1
    assert manifest.stat().st_mtime_ns == before


def test_data_driven_manifest_publishes_any_version_and_arm64_and_cli_only(tmp_path):
    repo = tmp_path / "repo"
    traces = repo / "traces"

    # 1. fsl_arm64 6.0.7.24 with GUI module + command triggers
    arm_image_name = "fsl_arm64_6.0.7.24_20261128"
    arm_dir = repo / "containers" / arm_image_name
    arm_img = arm_dir / f"{arm_image_name}.simg"
    (arm_img / "opt/fsl/bin").mkdir(parents=True)
    (arm_img / "lib").mkdir(parents=True)
    (arm_img / "lib/ld-linux-aarch64.so.1").write_text("loader\n")
    (arm_dir / "commands.txt").write_text("fsl\nfsleyes\n")
    (arm_dir / "env.txt").write_text("DEPLOY_ENV_FSLDIR=BASEPATH/opt/fsl\n")
    for name in ("container_runtime.sh", "fsl", "fsleyes"):
        (arm_dir / name).write_text("#!/bin/bash\n")
    (arm_img / "opt/fsl/bin/fsleyes").write_text("elf\n")
    _write_prefetch_manifest(
        arm_img,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "fsleyes",
                    "mode": "gui",
                    "window_title": "FSLeyes",
                    "triggers": ["command", "module"],
                }
            ],
        },
    )
    (traces / arm_image_name).mkdir(parents=True)
    (traces / arm_image_name / "fsleyes.trace").write_text(
        '10 execve("/opt/fsl/bin/fsleyes", [], []) = 0\n'
    )

    # 2. Custom CLI tool with command-only trigger (no .neurodesk-startup)
    cli_image_name = "mytool_2.0_20261201"
    cli_dir = repo / "containers" / cli_image_name
    cli_img = cli_dir / f"{cli_image_name}.simg"
    (cli_img / "usr/bin").mkdir(parents=True)
    (cli_img / "usr/bin/mytool").write_text("elf\n")
    (cli_dir / "commands.txt").write_text("mytool\n")
    (cli_dir / "env.txt").write_text("")
    for name in ("container_runtime.sh", "mytool"):
        (cli_dir / name).write_text("#!/bin/bash\n")
    _write_prefetch_manifest(
        cli_img,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "mytool",
                    "mode": "cli",
                    "args": ["--version"],
                    "triggers": ["command"],
                }
            ],
        },
    )
    (traces / cli_image_name).mkdir(parents=True)
    (traces / cli_image_name / "mytool.trace").write_text(
        '20 execve("/usr/bin/mytool", [], []) = 0\n'
    )

    log = tmp_path / "log.txt"
    log.write_text(
        f"{arm_image_name} categories:structural imaging,\n"
        f"{cli_image_name} categories:visualization,\n"
    )

    assert prefetch.publish(repo, log, check=True) is True
    assert prefetch.publish(repo, log, traces=traces) is True
    assert prefetch.publish(repo, log, check=True) is False

    # ARM64 FSL got both wrapper bundle and module trigger + modulefile hook.
    assert (arm_dir / ".cvmfsbundle-fsleyes").is_file()
    assert (arm_dir / TRIGGER).is_file()
    assert (arm_dir / (".cvmfsbundle-" + TRIGGER)).is_file()
    arm_bundle = json.loads((arm_dir / ".cvmfsbundle-fsleyes").read_text())
    assert (
        f"/containers/{arm_image_name}/{arm_image_name}.simg/lib/ld-linux-aarch64.so.1"
        in arm_bundle["dependencies"]
    )
    arm_spec = read_container_inventory(arm_dir)
    assert arm_spec.cvmfs_startup_trigger is True
    assert TRIGGER in render_module(arm_spec, format="lua").decode()
    assert TRIGGER in render_module(arm_spec, format="tcl").decode()

    # CLI tool got wrapper bundle ONLY — no .neurodesk-startup and no module hook.
    assert (cli_dir / ".cvmfsbundle-mytool").is_file()
    assert not (cli_dir / TRIGGER).exists()
    assert not (cli_dir / (".cvmfsbundle-" + TRIGGER)).exists()
    cli_spec = read_container_inventory(cli_dir)
    assert cli_spec.cvmfs_startup_trigger is False
    assert TRIGGER not in render_module(cli_spec, format="lua").decode()
    assert TRIGGER not in render_module(cli_spec, format="tcl").decode()


def test_explicit_opt_out_overrides_legacy_fsl_default(repository):
    repo, directory, image, fsl, log = repository
    _write_prefetch_manifest(
        image, {"schema_version": 1, "enabled": False, "profiles": []}
    )
    spec = read_container_inventory(directory)
    assert spec.cvmfs_startup_trigger is False
    assert TRIGGER not in render_module(spec, format="lua").decode()
    assert prefetch.publish(repo, log, check=True) is False
    assert prefetch.publish(repo, log, traces=repo / "traces") is False
    assert not (directory / TRIGGER).exists()
    assert not (directory / ".cvmfsbundle-fsl").exists()


def test_queue_budget_caps_large_traces_in_first_open_order(repository):
    repo, directory, image, fsl, log = repository
    # Create 80 files opened in reverse-alphabetical order (z_000 .. z_079).
    many = fsl / "lib/many"
    many.mkdir(parents=True)
    trace_lines = ['123 execve("/opt/fsl-6.0.7.23/bin/fsl", [], []) = 0']
    for index in range(80):
        # Reverse alphabetical names so alphabetical sorting would invert order.
        name = f"mod_{99 - index:02d}.so"
        (many / name).write_text("payload\n")
        trace_lines.append(
            f'123 openat(AT_FDCWD, "/opt/fsl-6.0.7.23/lib/many/{name}", O_RDONLY) = '
            f"3</opt/fsl-6.0.7.23/lib/many/{name}>"
        )
    (repo / "traces/fsl.trace").write_text("\n".join(trace_lines) + "\n")
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "fsl",
                    "mode": "gui",
                    "window_title": "FSL",
                    "triggers": ["command"],
                    "max_queue_bytes": 2048,
                }
            ],
        },
    )

    assert prefetch.publish(repo, log, traces=repo / "traces") is True
    deps = json.loads((directory / ".cvmfsbundle-fsl").read_text())["dependencies"]
    # Independent CVMFS 2.14.2 pipe accounting: 4-byte Command + 8-byte size_t + UTF-8 path.
    independent_pipe_bytes = sum(12 + len(item.encode("utf-8")) for item in deps)
    assert independent_pipe_bytes <= 2048
    many_deps = [item for item in deps if "/lib/many/" in item]
    assert len(many_deps) >= 1
    assert len(many_deps) < 80
    # Must be the earliest first-opened files (mod_99, mod_98, ...), not mod_20!
    assert many_deps[0].endswith("/mod_99.so")
    if len(many_deps) > 1:
        assert many_deps[1].endswith("/mod_98.so")
    # Verify boundary: adding the very next traced file would exceed the 2048 B pipe cap.
    next_path = (
        f"/containers/{IMAGE}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/many/"
        f"mod_{99 - len(many_deps):02d}.so"
    )
    assert independent_pipe_bytes + 12 + len(next_path.encode("utf-8")) > 2048
    # Existing over-budget manifest is detected as stale by --check.
    oversized = deps + [
        f"/containers/{IMAGE}/{IMAGE}.simg/opt/fsl-6.0.7.23/lib/many/mod_{99 - i:02d}.so"
        for i in range(len(many_deps), 80)
    ]
    (directory / ".cvmfsbundle-fsl").write_text(
        json.dumps({**prefetch.BUNDLE_SCHEMA, "dependencies": oversized}) + "\n"
    )
    assert prefetch.publish(repo, log, check=True) is True


def test_opt_out_and_profile_removal_clean_up_published_bundles(repository):
    repo, directory, image, fsl, log = repository
    assert prefetch.publish(repo, log, traces=repo / "traces") is True
    assert (directory / ".cvmfsbundle-fsl").is_file()
    assert (directory / ".cvmfsbundle-fsleyes").is_file()
    assert (directory / TRIGGER).is_file()
    assert (directory / (".cvmfsbundle-" + TRIGGER)).is_file()

    # Remove module trigger and fsleyes profile; keep only fsl command bundle.
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "fsl",
                    "mode": "gui",
                    "window_title": "FSL",
                    "triggers": ["command"],
                }
            ],
        },
    )
    assert prefetch.publish(repo, log, check=True) is True
    assert prefetch.publish(repo, log, traces=repo / "traces") is True
    assert (directory / ".cvmfsbundle-fsl").is_file()
    assert not (directory / ".cvmfsbundle-fsleyes").exists()
    assert not (directory / TRIGGER).exists()
    assert not (directory / (".cvmfsbundle-" + TRIGGER)).exists()
    assert prefetch.publish(repo, log, check=True) is False

    # Opt out completely: remaining command bundle must be removed too.
    _write_prefetch_manifest(
        image, {"schema_version": 1, "enabled": False, "profiles": []}
    )
    assert prefetch.publish(repo, log, check=True) is True
    assert prefetch.publish(repo, log) is True
    assert not (directory / ".cvmfsbundle-fsl").exists()
    assert prefetch.publish(repo, log, check=True) is False


def test_broken_container_does_not_block_healthy_container_publication(tmp_path):
    repo = tmp_path / "repo"
    traces = repo / "traces"

    # Container A has an invalid manifest (broken).
    bad_name = "aaa_1.0_20261201"
    bad_dir = repo / "containers" / bad_name
    bad_img = bad_dir / f"{bad_name}.simg"
    bad_img.mkdir(parents=True)
    (bad_dir / "commands.txt").write_text("aaa\n")
    (bad_dir / "env.txt").write_text("")
    for name in ("container_runtime.sh", "aaa"):
        (bad_dir / name).write_text("#!/bin/bash\n")
    _write_prefetch_manifest(bad_img, {"schema_version": 99, "enabled": True})

    # Container B is healthy.
    good_name = "zzz_2.0_20261201"
    good_dir = repo / "containers" / good_name
    good_img = good_dir / f"{good_name}.simg"
    (good_img / "usr/bin").mkdir(parents=True)
    (good_img / "usr/bin/zzz").write_text("elf\n")
    (good_dir / "commands.txt").write_text("zzz\n")
    (good_dir / "env.txt").write_text("")
    for name in ("container_runtime.sh", "zzz"):
        (good_dir / name).write_text("#!/bin/bash\n")
    _write_prefetch_manifest(
        good_img,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "zzz",
                    "mode": "cli",
                    "args": ["--version"],
                    "triggers": ["command"],
                }
            ],
        },
    )
    (traces / good_name).mkdir(parents=True)
    (traces / good_name / "zzz.trace").write_text(
        '1 execve("/usr/bin/zzz", [], []) = 0\n'
    )

    log = tmp_path / "log.txt"
    log.write_text(
        f"{bad_name} categories:visualization,\n{good_name} categories:visualization,\n"
    )

    # --check still reports drift (exit 1) for container B and logs error for A.
    check_res = cli(repo, log, "--check", use_traces=False)
    assert check_res.returncode == 1
    assert bad_name in check_res.stderr

    # Publish publishes B and returns partial exit code 3 (so sync still publishes!).
    pub_res = cli(repo, log)
    assert pub_res.returncode == prefetch.EXIT_PARTIAL, pub_res.stderr
    assert (good_dir / ".cvmfsbundle-zzz").is_file()
    assert bad_name in pub_res.stderr

    # With B now up to date, --check reports the remaining isolated error on A (exit 4).
    after_check = cli(repo, log, "--check", use_traces=False)
    assert after_check.returncode == prefetch.EXIT_SKIPPED_ERRORS
    assert bad_name in after_check.stderr

    # Write mode with no healthy changes and only isolated error on A also exits 4.
    after_pub = cli(repo, log)
    assert after_pub.returncode == prefetch.EXIT_SKIPPED_ERRORS
    assert bad_name in after_pub.stderr

    # --only scopes cleanly to the healthy container (exit 0).
    only_check = cli(repo, log, "--check", "--only", "zzz/2.0", use_traces=False)
    assert only_check.returncode == 0


def test_read_container_inventory_is_nonfatal_on_future_manifest_and_symlinked_parent(
    tmp_path, capsys
):
    real_root = tmp_path / "real-repo"
    link_root = tmp_path / "symlink-repo"
    link_root.symlink_to(real_root)
    image_name = "demo_1.0_20261201"
    directory = real_root / "containers" / image_name
    image = directory / f"{image_name}.simg"
    image.mkdir(parents=True)
    (directory / "commands.txt").write_text("demo\n")
    (directory / "env.txt").write_text("")
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "demo",
                    "mode": "gui",
                    "window_title": "Demo",
                    "triggers": ["module"],
                }
            ],
        },
    )
    # Symlinked parent directory must still load valid manifest cleanly!
    linked_spec = read_container_inventory(link_root / "containers" / image_name)
    assert linked_spec.cvmfs_startup_trigger is True

    # Future schema_version must NOT break module rendering in read_container_inventory.
    _write_prefetch_manifest(
        image, {"schema_version": 2, "enabled": True, "future_field": True}
    )
    future_spec = read_container_inventory(link_root / "containers" / image_name)
    assert future_spec.cvmfs_startup_trigger is False
    assert "Ignoring unusable prefetch manifest" in capsys.readouterr().err


def test_fifo_at_artifact_path_fails_without_hanging(repository):
    repo, directory, image, fsl, log = repository
    os.mkfifo(directory / ".cvmfsbundle-fsl")
    with pytest.raises(ValueError, match="non-regular file"):
        prefetch.publish(repo, log, check=True)
    with pytest.raises(ValueError, match="non-regular file"):
        prefetch.publish(repo, log, refresh=True, traces=repo / "traces")
    assert not (directory / TRIGGER).exists()


def test_rejects_cvmfsbundle_suffix_and_nonzero_cli_settle(repository):
    repo, directory, image, fsl, log = repository
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [{"command": "tool.cvmfsbundle", "mode": "cli"}],
        },
    )
    with pytest.raises(ValueError, match="Unsafe prefetch command"):
        prefetch.publish(repo, log, check=True)

    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [{"command": "fsl", "mode": "cli", "settle_seconds": 1.5}],
        },
    )
    with pytest.raises(ValueError, match="nonzero settle_seconds"):
        prefetch.publish(repo, log, check=True)


def test_multi_container_traces_requires_per_image_subdirectory(tmp_path):
    repo = tmp_path / "repo"
    traces = repo / "traces"
    traces.mkdir(parents=True)
    (traces / "tool.trace").write_text('1 execve("/usr/bin/tool", [], []) = 0\n')
    for image_name in ("one_1.0_20261201", "two_1.0_20261201"):
        directory = repo / "containers" / image_name
        image = directory / f"{image_name}.simg"
        (image / "usr/bin").mkdir(parents=True)
        (image / "usr/bin/tool").write_text("elf\n")
        (directory / "commands.txt").write_text("tool\n")
        (directory / "env.txt").write_text("")
        for name in ("container_runtime.sh", "tool"):
            (directory / name).write_text("#!/bin/bash\n")
        _write_prefetch_manifest(
            image,
            {
                "schema_version": 1,
                "enabled": True,
                "profiles": [
                    {"command": "tool", "mode": "cli", "triggers": ["command"]}
                ],
            },
        )
    log = tmp_path / "log.txt"
    log.write_text(
        "one_1.0_20261201 categories:visualization,\n"
        "two_1.0_20261201 categories:visualization,\n"
    )
    with pytest.raises(ValueError, match="Missing per-image trace directory"):
        prefetch.publish(repo, log, traces=traces)


def test_cli_profile_runs_without_x11_tools(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    image_name = "demo_1.0_20261201"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    (image / "usr/bin").mkdir(parents=True)
    (image / "usr/bin/demo").write_text("elf\n")
    (image / "etc").mkdir(parents=True)
    (image / "etc/demo.cfg").write_text("cfg\n")
    (directory / "commands.txt").write_text("demo\n")
    (directory / "env.txt").write_text("")
    for name in ("container_runtime.sh", "demo"):
        (directory / name).write_text("#!/bin/bash\n")
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "demo",
                    "mode": "cli",
                    "args": ["--version"],
                    "triggers": ["command"],
                }
            ],
        },
    )
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:visualization,\n")

    # Fake container runtime writes a valid strace output and verifies --version.
    runtime = tmp_path / "runtime"
    runtime.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "bind_host = args[args.index('--bind') + 1].split(':')[0]\n"
        "out_idx = args.index('-o') + 1\n"
        "trace_path = pathlib.Path(args[out_idx].replace('/neurodesk-prefetch-profile', bind_host))\n"
        "cmd_args = args[out_idx + 1:]\n"
        "assert cmd_args == ['demo', '--version'], cmd_args\n"
        "trace_path.write_text('1 execve(\"/usr/bin/demo\", [], []) = 0\\n'\n"
        "                      '1 openat(AT_FDCWD, \"/etc/demo.cfg\", O_RDONLY) = 3</etc/demo.cfg>\\n')\n"
    )
    runtime.chmod(0o755)
    # Remove X11 tools from PATH to prove CLI mode does not require Xvfb.
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv("NEURODESK_PREFETCH_TOOLS", str(tmp_path / "missing-toolkit"))
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", str(runtime))

    assert prefetch.publish(repo, log) is True
    deps = json.loads((directory / ".cvmfsbundle-demo").read_text())["dependencies"]
    assert f"/containers/{image_name}/{image_name}.simg/usr/bin/demo" in deps
    assert f"/containers/{image_name}/{image_name}.simg/etc/demo.cfg" in deps


@pytest.mark.parametrize(
    "defect",
    [
        "missing-file",
        "symlink-loop",
        "escape",
        "sif",
        "size",
        "empty-trace",
        "bad-manifest",
        "undeclared-command",
    ],
)
def test_invalid_dependencies_do_not_publish(repository, monkeypatch, defect):
    repo, directory, image, fsl, log = repository
    if defect == "missing-file":
        (directory / "fsleyes").unlink()
    elif defect in {"symlink-loop", "escape"}:
        (fsl / "bin/fsleyes").unlink()
        (fsl / "bin/fsleyes").symlink_to(
            "fsleyes" if defect == "symlink-loop" else "../../../../../../host"
        )
    elif defect == "sif":
        shutil.rmtree(image)
        image.touch()
    elif defect == "empty-trace":
        (repo / "traces/fsleyes.trace").write_text("")
    elif defect == "bad-manifest":
        _write_prefetch_manifest(image, {"schema_version": 99, "enabled": True})
    elif defect == "undeclared-command":
        _write_prefetch_manifest(
            image,
            {
                "schema_version": 1,
                "enabled": True,
                "profiles": [
                    {"command": "missing_cmd", "mode": "cli", "triggers": ["command"]}
                ],
            },
        )
    else:
        monkeypatch.setattr(prefetch, "MAX_BUNDLE_BYTES", 1)
    with pytest.raises((ValueError, OSError)):
        prefetch.publish(repo, log, traces=repo / "traces")
    assert not (directory / TRIGGER).exists()
    assert not (directory / (".cvmfsbundle-" + TRIGGER)).exists()


def test_selects_only_requested_version_and_latest_kept_build(repository):
    repo, directory, image, fsl, log = repository
    newer = directory.with_name("fsl_6.0.7.23_20261014")
    shutil.copytree(directory, newer, symlinks=True)
    (newer / (IMAGE + ".simg")).rename(newer / (newer.name + ".simg"))
    log.write_text(
        f"{IMAGE} categories:x,\n{newer.name} categories:x,\nfsl_6.0.7.22_20260416 categories:x,\n"
    )
    assert prefetch.publish(repo, log, traces=repo / "traces")
    assert (newer / TRIGGER).is_file()
    assert (newer / ".cvmfsbundle-fsl").is_file()
    assert not (directory / TRIGGER).exists()
    log.write_text("fsl_6.0.7.22_20260416 categories:x,\n")
    assert cli(repo, log, "--check").returncode == 0


def test_missing_latest_install_defers_without_falling_back(repository):
    repo, directory, image, fsl, log = repository
    with log.open("a") as stream:
        stream.write("fsl_6.0.7.23_20261014 categories:x,\n")
    result = cli(repo, log)
    assert result.returncode == 0, result.stderr
    assert "deferred" in result.stderr
    assert not (directory / TRIGGER).exists()


def test_missing_profiling_tools_report_the_publisher_repair(repository, tmp_path):
    repo, directory, image, fsl, log = repository
    environment = os.environ.copy()
    environment["PATH"] = str(tmp_path / "empty-bin")
    environment["NEURODESK_PREFETCH_TOOLS"] = str(tmp_path / "missing-toolkit")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "cvmfs/prefetch_filebundles.py"),
            "--repo-root",
            str(repo),
            "--log",
            str(log),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert (
        "Missing GUI profiling tools: xvfb-run, Xvfb, xauth, xwininfo" in result.stderr
    )
    assert "sudo bash cvmfs/install_prefetch_tools.sh" in result.stderr
    assert not (directory / TRIGGER).exists()
    assert not (directory / (".cvmfsbundle-" + TRIGGER)).exists()


@pytest.mark.parametrize("use_toolkit", [False, True])
def test_profiles_real_gui_windows_and_records_their_opened_files(
    repository, monkeypatch, tmp_path, use_toolkit
):
    for program in ("xvfb-run", "xauth", "xwininfo", "xprop", "xmessage", "strace"):
        if not shutil.which(program):
            pytest.skip(f"GUI profiling test requires {program}")
    tool_calls = tmp_path / "tool-calls"
    if use_toolkit:
        toolkit = tmp_path / "profile toolkit"
        (toolkit / "bin").mkdir(parents=True)
        for name in ("xvfb-run", "Xvfb", "xauth", "xwininfo"):
            target = toolkit / "bin" / name
            target.write_text(
                "#!/bin/sh\n"
                + f"echo {name} >> {shlex.quote(str(tool_calls))}\n"
                + f'exec {shlex.quote(shutil.which(name))} "$@"\n'
            )
            target.chmod(0o755)
        monkeypatch.setenv("NEURODESK_PREFETCH_TOOLS", str(toolkit))
    repo, directory, image, fsl, log = repository
    for name in ("fsl", "fsleyes"):
        (fsl / (name + ".conf")).write_text(f"{name} startup resource\n")
    # Use real X11 windows and strace, with a runtime adapter for the test image.
    runtime = tmp_path / "runtime"
    runtime.write_text("""#!/usr/bin/env python3
import os, pathlib, subprocess, sys
# The display must survive gaps between the window probe and GUI clients.
subprocess.run(['xprop', '-root', '-f', 'NEURODESK_PROFILE_READY', '8s',
                '-set', 'NEURODESK_PROFILE_READY', 'ready'], check=True)
state = subprocess.check_output(['xprop', '-root', 'NEURODESK_PROFILE_READY'], text=True)
assert state.strip() == 'NEURODESK_PROFILE_READY(STRING) = "ready"', state
args = sys.argv[1:]
binding = args[args.index('--bind') + 1].split(':')[0]
index = args.index('strace')
image = pathlib.Path(args[index - 1])
trace_args = [item.replace('/neurodesk-prefetch-profile', binding) for item in args[index + 1:-1]]
command = args[-1]
title = 'FSLeyes' if command == 'fsleyes' else 'FSL'
resource = image / 'opt/fsl-6.0.7.23' / (command + '.conf')
os.execvp('strace', ['strace', *trace_args, 'xmessage', '-title', title, '-file', str(resource)])
""")
    runtime.chmod(0o755)
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", str(runtime))
    assert prefetch.capture_startup(image) == [fsl / "fsl.conf", fsl / "fsleyes.conf"]
    if use_toolkit:
        assert set(tool_calls.read_text().splitlines()) == {
            "xvfb-run",
            "Xvfb",
            "xauth",
            "xwininfo",
        }
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", "/bin/false")
    with pytest.raises(ValueError, match="exited before GUI startup"):
        prefetch.capture_startup(image)
    assert not (directory / TRIGGER).exists()


@pytest.mark.parametrize(
    "status,write_status,expected,expected_rc",
    [
        (0, 0, "", 0),
        (1, 0, "open\nwrite\npublish\n", 0),
        (1, 3, "open\nwrite\npublish\n", 0),
        (1, 4, "open\nwrite\nabort\n", 0),
        (1, 2, "open\nwrite\nabort\n", 2),
        (4, 0, "", 0),
        (2, 0, "", 2),
    ],
)
def test_sync_publishes_only_successful_startup_bundles(
    tmp_path, status, write_status, expected, expected_rc
):
    source = (ROOT / "cvmfs/sync_containers_to_cvmfs.sh").read_text()
    block = source[source.index("# Reconcile startup bundles") :]
    calls = tmp_path / "calls"
    argv_log = tmp_path / "argv"
    home = tmp_path / "home"
    home.mkdir()
    (home / "cronjob.log").write_text("", encoding="utf-8")
    setup = f"""
HOME={shlex.quote(str(home))}
NEUROCOMMAND_LOCAL_REPO={shlex.quote(str(ROOT))}
INSTALL_FAILED=0
INSTALL_DEFERRED=0
open_cvmfs_transaction() {{ echo open >> {shlex.quote(str(calls))}; }}
publish_cvmfs_transaction() {{ echo publish >> {shlex.quote(str(calls))}; }}
abort_cvmfs_transaction() {{ echo abort >> {shlex.quote(str(calls))}; }}
neurocommand_has_upstream_updates() {{ echo menu >> {shlex.quote(str(calls))}; return 1; }}
cleanup_lockfile() {{ return 0; }}
python3() {{
    printf '%s\\n' "$*" >> {shlex.quote(str(argv_log))}
    if [[ ${{@: -1}} == --check ]]; then return {status}; fi
    echo write >> {shlex.quote(str(calls))}
    return {write_status}
}}
"""
    result = subprocess.run(
        ["bash", "-c", setup + block], capture_output=True, text=True
    )
    assert result.returncode == expected_rc, result.stderr
    assert (calls.read_text() if calls.exists() else "") == expected + "menu\n"
    if expected_rc == 2:
        assert (home / "cronjob_failed_run.log").exists()
    else:
        assert (home / "cronjob_previous_run.log").exists()
    invocations = argv_log.read_text().splitlines()
    assert invocations
    for line in invocations:
        assert "--failure-state-dir " in line
        state_arg = line.split("--failure-state-dir ", 1)[1].split()[0]
        assert not state_arg.startswith("/cvmfs")


@pytest.mark.parametrize("engine", ["modules", "lmod-tcl", "lmod-lua"])
@pytest.mark.parametrize("public", [False, True])
def test_real_module_opens_trigger_only_on_load(repository, engine, public):
    init = module_init(engine)
    repo, directory, image, fsl, log = repository
    if engine == "lmod-tcl":
        # Lmod 6.6's Tcl converter splits module filenames on spaces.
        destination = repo.with_name("repository")
        repo.rename(destination)
        directory, image, fsl = (
            destination / path.relative_to(repo) for path in (directory, image, fsl)
        )
        repo = destination
    spec = read_container_inventory(directory)
    suffix = ".lua" if engine == "lmod-lua" else ""
    module_root = (
        repo / "containers/modules"
        if not public
        else repo / "neurodesk-modules/structural_imaging"
    )
    module = module_root / "fsl" / ("6.0.7.23" + suffix)
    module.parent.mkdir(parents=True)
    module.write_bytes(render_module(spec, format="lua" if suffix else "tcl"))
    os.mkfifo(directory / TRIGGER)
    prefix = f"set -e\n{init}\nmodule use {shlex.quote(str(module_root))}\n"

    def run(actions):
        return subprocess.run(
            ["bash", "-c", prefix + actions],
            env=clean_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )

    # With no FIFO writer, any accidental open during inspection would block.
    inspect = "module help fsl/6.0.7.23\nmodule show fsl/6.0.7.23\nmodule avail\n"
    if engine.startswith("lmod"):
        inspect += "module spider fsl/6.0.7.23\n"
    result = run(inspect)
    assert result.returncode == 0, result.stderr
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os,sys; fd=os.open(sys.argv[1],os.O_WRONLY); print('opened',flush=True); os.close(fd)",
            str(directory / TRIGGER),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        result = run(
            "module load fsl/6.0.7.23\nprintf '%s\\n' \"$FSLDIR\"\nmodule unload fsl/6.0.7.23\n"
        )
        assert result.returncode == 0, result.stderr
        assert writer.communicate(timeout=5)[0] == "opened\n"
        assert result.stdout.strip() == str(fsl)
    finally:
        writer.kill() if writer.poll() is None else None
        writer.wait()
    (directory / TRIGGER).unlink()
    result = run(
        "module load fsl/6.0.7.23\nprintf '%s\\n' \"$FSLDIR\"\nmodule unload fsl/6.0.7.23\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(fsl)


def test_reconciler_refreshes_existing_fsl_modules_and_category_copies(repository):
    repo, directory, image, fsl, log = repository
    spec = read_container_inventory(directory)
    module = repo / "containers/modules/fsl/6.0.7.23.lua"
    module.parent.mkdir(parents=True)
    # Recognize a historical module without a startup hook.
    from artifact_renderer import legacy_module_content

    module.write_text(legacy_module_content(spec, directory, format="lua"))
    reconcile.apply_changes(reconcile.plan_module_reconciliation(repo, log))
    expected = render_module(spec, format="lua")
    assert module.read_bytes() == expected
    assert (
        repo / "neurodesk-modules/structural_imaging/fsl/6.0.7.23.lua"
    ).read_bytes() == expected
    assert (repo / "containers/modules/fsl/6.0.7.23").read_bytes() == render_module(
        spec, format="tcl"
    )


def test_reconciler_adds_startup_hook_for_manifest_declared_module_trigger(tmp_path):
    repo = tmp_path / "repo"
    image_name = "fsl_6.0.7.24_20261128"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    (image / "opt/fsl").mkdir(parents=True)
    (directory / "commands.txt").write_text("fsl\nfsleyes\n")
    (directory / "env.txt").write_text("DEPLOY_ENV_FSLDIR=BASEPATH/opt/fsl\n")
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "fsleyes",
                    "mode": "gui",
                    "window_title": "FSLeyes",
                    "triggers": ["command", "module"],
                }
            ],
        },
    )
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:structural imaging,\n")

    from artifact_renderer import legacy_module_content

    spec = read_container_inventory(directory)
    module = repo / "containers/modules/fsl/6.0.7.24.lua"
    module.parent.mkdir(parents=True)
    module.write_text(legacy_module_content(spec, directory, format="lua"))

    reconcile.apply_changes(reconcile.plan_module_reconciliation(repo, log))
    lua_text = module.read_text()
    tcl_text = (repo / "containers/modules/fsl/6.0.7.24").read_text()
    assert TRIGGER in lua_text
    assert TRIGGER in tcl_text


def test_record_cli_profile_falls_back_on_invalid_strace_syscall(tmp_path, monkeypatch):
    image = tmp_path / "demo.simg"
    image.mkdir()
    traces = tmp_path / "traces"
    traces.mkdir()
    seen_log = tmp_path / "seen.txt"
    runtime = tmp_path / "runtime"
    runtime.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "expr = args[args.index('-e') + 1]\n"
        f"with open({str(seen_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(expr + '\\n')\n"
        "# Simulate strace < 5.2 on aarch64 (no '?' and no 'open').\n"
        "if '?' in expr or 'open,' in expr:\n"
        "    sys.stderr.write('/usr/bin/strace: invalid system call\\n')\n"
        "    sys.exit(1)\n"
        "bind_host = args[args.index('--bind') + 1].split(':')[0]\n"
        "out_idx = args.index('-o') + 1\n"
        "trace_path = pathlib.Path(args[out_idx].replace('/neurodesk-prefetch-profile', bind_host))\n"
        "trace_path.write_text('1 execve(\"/usr/bin/demo\", [], []) = 0\\n')\n"
    )
    runtime.chmod(0o755)
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", str(runtime))

    profile = prefetch.PrefetchProfile(command="demo", mode="cli", args=("--version",))
    prefetch.record_cli_profile(image, traces, profile)
    assert seen_log.read_text().splitlines() == [
        "trace=?open,openat,?openat2,execve",
        "trace=open,openat,execve",
        "trace=openat,execve",
    ]
    assert (traces / "demo.trace").is_file()


def test_record_cli_profile_does_not_retry_non_strace_failure(tmp_path, monkeypatch):
    image = tmp_path / "demo.simg"
    image.mkdir()
    traces = tmp_path / "traces"
    traces.mkdir()
    seen_log = tmp_path / "seen.txt"
    runtime = tmp_path / "runtime"
    runtime.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "expr = args[args.index('-e') + 1]\n"
        f"with open({str(seen_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(expr + '\\n')\n"
        "sys.stderr.write('exec: strace: executable file not found\\n')\n"
        "sys.exit(127)\n"
    )
    runtime.chmod(0o755)
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", str(runtime))

    profile = prefetch.PrefetchProfile(command="demo", mode="cli")
    with pytest.raises(ValueError, match="executable file not found"):
        prefetch.record_cli_profile(image, traces, profile)
    assert seen_log.read_text().splitlines() == ["trace=?open,openat,?openat2,execve"]


def test_historical_container_without_env_txt_or_manifest_is_not_an_error(tmp_path):
    repo = tmp_path / "repo"
    image_name = "afni_22.3.07_20221206"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    image.mkdir(parents=True)
    # Historical pre-2024 containers have commands.txt but no env.txt or prefetch.json.
    (directory / "commands.txt").write_text("afni\n")
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:functional imaging,\n")

    result = prefetch.reconcile_all(repo, log, check=True)
    assert result.changed is False
    assert result.errors == ()
    assert cli(repo, log, "--check", use_traces=False).returncode == 0


def test_foreign_arch_container_skips_live_capture_without_failing(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    image_name = "fsl_arm64_6.0.7.24_20261202"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    (image / "opt/fsl/bin").mkdir(parents=True)
    (directory / "commands.txt").write_text("fsl\n")
    (directory / "env.txt").write_text("")
    (directory / "container_runtime.sh").write_text("#!/bin/bash\n")
    (directory / "fsl").write_text("#!/bin/bash\n")
    _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "fsl",
                    "mode": "gui",
                    "window_title": "FSL",
                    "triggers": ["command", "module"],
                }
            ],
        },
    )
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:structural imaging,\n")
    monkeypatch.setattr(prefetch.platform, "machine", lambda: "x86_64")

    check_res = prefetch.reconcile_all(repo, log, check=True)
    assert check_res.changed is False
    assert check_res.errors == ()

    pub_res = prefetch.reconcile_all(repo, log, check=False)
    assert pub_res.changed is False
    assert pub_res.errors == ()


def test_failure_backoff_skips_in_check_and_publish_and_invalidates_and_clears(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    state_dir = tmp_path / "failure-state"
    fail_flag = tmp_path / "should_fail"
    fail_flag.write_text("1")
    runtime_calls = tmp_path / "runtime_calls"

    def _make_cli_container(image_name: str, cmd: str, timeout: int = 45) -> Path:
        directory = repo / "containers" / image_name
        image = directory / f"{image_name}.simg"
        (image / "usr/bin").mkdir(parents=True)
        (image / "usr/bin" / cmd).write_text("elf\n")
        (directory / "commands.txt").write_text(f"{cmd}\n")
        (directory / "env.txt").write_text("")
        for name in ("container_runtime.sh", cmd):
            (directory / name).write_text("#!/bin/bash\n")
        _write_prefetch_manifest(
            image,
            {
                "schema_version": 1,
                "enabled": True,
                "profiles": [
                    {
                        "command": cmd,
                        "mode": "cli",
                        "args": ["--version"],
                        "triggers": ["command"],
                        "timeout_seconds": timeout,
                    }
                ],
            },
        )
        return image

    flaky_name = "flaky_1.0_20261202"
    good_name = "good_1.0_20261202"
    flaky_img = _make_cli_container(flaky_name, "flaky")
    good_img = _make_cli_container(good_name, "good")
    assert good_img.is_dir()

    log = tmp_path / "log.txt"
    log.write_text(
        f"{flaky_name} categories:visualization,\n"
        f"{good_name} categories:visualization,\n"
    )

    runtime = tmp_path / "runtime"
    runtime.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "bind_host = args[args.index('--bind') + 1].split(':')[0]\n"
        "out_idx = args.index('-o') + 1\n"
        "cmd = args[out_idx + 1]\n"
        f"with open({str(runtime_calls)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(cmd + '\\n')\n"
        f"if cmd == 'flaky' and pathlib.Path({str(fail_flag)!r}).exists():\n"
        "    sys.stderr.write('simulated capture failure\\n')\n"
        "    sys.exit(1)\n"
        "trace_path = pathlib.Path(args[out_idx].replace('/neurodesk-prefetch-profile', bind_host))\n"
        "trace_path.write_text(f'1 execve(\"/usr/bin/{cmd}\", [], []) = 0\\n')\n"
    )
    runtime.chmod(0o755)
    monkeypatch.setenv("NEURODESK_CONTAINER_RUNTIME", str(runtime))

    # 1. Initial --check sees drift (exit 1).
    res = cli(
        repo,
        log,
        "--check",
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert res.returncode == 1

    # 2. First publish succeeds on good, fails on flaky -> exit 3 (EXIT_PARTIAL) and records failure.
    pub = cli(
        repo,
        log,
        "--failure-state-dir",
        str(state_dir),
        "--retry-minutes",
        "360",
        use_traces=False,
    )
    assert pub.returncode == prefetch.EXIT_PARTIAL, pub.stderr
    assert (repo / "containers" / good_name / ".cvmfsbundle-good").is_file()
    state_file = state_dir / f"{flaky_name}.json"
    assert state_file.is_file()
    assert not (state_dir / f"{good_name}.json").exists()
    assert runtime_calls.read_text().splitlines() == ["flaky", "good"]

    # 3. Within backoff window: --check skips flaky with [WARN] and exits 0.
    chk_backed_off = cli(
        repo,
        log,
        "--check",
        "--failure-state-dir",
        str(state_dir),
        "--retry-minutes",
        "360",
        use_traces=False,
    )
    assert chk_backed_off.returncode == 0, chk_backed_off.stderr
    assert "[WARN]" in chk_backed_off.stderr
    assert flaky_name in chk_backed_off.stderr

    # 4. Publish mode also skips flaky without invoking runtime and exits 0.
    pub_backed_off = cli(
        repo,
        log,
        "--failure-state-dir",
        str(state_dir),
        "--retry-minutes",
        "360",
        use_traces=False,
    )
    assert pub_backed_off.returncode == 0, pub_backed_off.stderr
    assert "[WARN]" in pub_backed_off.stderr
    assert runtime_calls.read_text().splitlines() == ["flaky", "good"]

    # 5. Backoff expiry triggers retry (still failing -> exit 4, EXIT_SKIPPED_ERRORS).
    record = json.loads(state_file.read_text(encoding="utf-8"))
    record["failed_at"] -= 361 * 60
    state_file.write_text(json.dumps(record), encoding="utf-8")
    assert (
        cli(
            repo,
            log,
            "--check",
            "--failure-state-dir",
            str(state_dir),
            use_traces=False,
        ).returncode
        == 1
    )
    pub_retry_fail = cli(
        repo,
        log,
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert pub_retry_fail.returncode == prefetch.EXIT_SKIPPED_ERRORS, (
        pub_retry_fail.stderr
    )
    assert runtime_calls.read_text().splitlines() == ["flaky", "good", "flaky"]

    # 6. Script change invalidates backoff immediately without waiting 360 min.
    orig_script_fp = prefetch._script_fingerprint()
    monkeypatch.setattr(
        prefetch, "_script_fingerprint", lambda: orig_script_fp + "-updated"
    )
    script_changed_res = prefetch.reconcile_all(
        repo, log, check=True, failure_state_dir=state_dir, retry_minutes=360
    )
    assert script_changed_res.changed is True
    assert script_changed_res.skipped_failed == ()
    monkeypatch.setattr(prefetch, "_script_fingerprint", lambda: orig_script_fp)

    # Confirm still skipped when script fingerprint is unchanged.
    still_skipped = prefetch.reconcile_all(
        repo, log, check=True, failure_state_dir=state_dir, retry_minutes=360
    )
    assert still_skipped.changed is False
    assert still_skipped.skipped_failed == (flaky_name,)

    # 7. Manifest change invalidates backoff immediately without waiting 360 min.
    _write_prefetch_manifest(
        flaky_img,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "flaky",
                    "mode": "cli",
                    "args": ["--version"],
                    "triggers": ["command"],
                    "timeout_seconds": 60,
                }
            ],
        },
    )
    assert (
        cli(
            repo,
            log,
            "--check",
            "--failure-state-dir",
            str(state_dir),
            use_traces=False,
        ).returncode
        == 1
    )

    # 8. Once fixed, publish succeeds (exit 0) and clears the failure record.
    fail_flag.unlink()
    pub_fixed = cli(
        repo,
        log,
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert pub_fixed.returncode == 0, pub_fixed.stderr
    assert (repo / "containers" / flaky_name / ".cvmfsbundle-flaky").is_file()
    assert not state_file.exists()

    post_check = cli(
        repo,
        log,
        "--check",
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert post_check.returncode == 0
    assert "[WARN]" not in post_check.stderr


def test_failure_backoff_records_validation_errors_in_check_and_refresh_bypasses(
    tmp_path,
):
    repo = tmp_path / "repo"
    state_dir = tmp_path / "failure-state"
    bad_name = "broken_1.0_20261202"
    bad_dir = repo / "containers" / bad_name
    bad_img = bad_dir / f"{bad_name}.simg"
    bad_img.mkdir(parents=True)
    (bad_dir / "commands.txt").write_text("broken\n")
    (bad_dir / "env.txt").write_text("")
    for name in ("container_runtime.sh", "broken"):
        (bad_dir / name).write_text("#!/bin/bash\n")
    _write_prefetch_manifest(bad_img, {"schema_version": 99, "enabled": True})

    log = tmp_path / "log.txt"
    log.write_text(f"{bad_name} categories:visualization,\n")

    # First --check records the validation failure and exits 4 (isolated error).
    first = cli(
        repo,
        log,
        "--check",
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert first.returncode == prefetch.EXIT_SKIPPED_ERRORS
    assert (state_dir / f"{bad_name}.json").is_file()

    # Subsequent --check skips the backed-off image and returns 0.
    second = cli(
        repo,
        log,
        "--check",
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert second.returncode == 0
    assert "[WARN]" in second.stderr

    # --refresh bypasses backoff so operators can force an immediate re-check.
    forced = cli(
        repo,
        log,
        "--check",
        "--refresh",
        "--failure-state-dir",
        str(state_dir),
        use_traces=False,
    )
    assert forced.returncode == prefetch.EXIT_SKIPPED_ERRORS


def test_fatal_errors_exit_2_without_recording_backoff(repository, tmp_path):
    repo, directory, image, fsl, log = repository
    state_dir = tmp_path / "failure-state"

    # Missing log file -> fatal exit 2.
    assert (
        cli(repo, tmp_path / "missing.txt", "--check", use_traces=False).returncode == 2
    )
    # Unmatched --only -> fatal exit 2.
    assert (
        cli(
            repo, log, "--check", "--only", "nonexistent/1.0", use_traces=False
        ).returncode
        == 2
    )
    # Negative --retry-minutes -> fatal exit 2.
    assert (
        cli(repo, log, "--check", "--retry-minutes", "-1", use_traces=False).returncode
        == 2
    )
    # Missing host profiling tools -> fatal exit 2 and does NOT poison failure-state-dir.
    environment = os.environ.copy()
    environment["PATH"] = str(tmp_path / "empty-bin")
    environment["NEURODESK_PREFETCH_TOOLS"] = str(tmp_path / "missing-toolkit")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "cvmfs/prefetch_filebundles.py"),
            "--repo-root",
            str(repo),
            "--log",
            str(log),
            "--failure-state-dir",
            str(state_dir),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert not state_dir.exists()


def test_output_root_stages_bundles_from_readonly_repo(repository, tmp_path):
    repo, directory, image, fsl, log = repository
    stage = tmp_path / "staged-output"
    staged_dir = stage / "containers" / IMAGE
    containers_dir = repo / "containers"

    # Make source container directory read-only to prove --output-root never writes to --repo-root.
    directory.chmod(0o555)
    containers_dir.chmod(0o555)
    try:
        assert (
            cli(
                repo,
                log,
                "--check",
                "--output-root",
                str(stage),
                use_traces=False,
            ).returncode
            == 1
        )
        pub = cli(repo, log, "--output-root", str(stage))
        assert pub.returncode == 0, pub.stderr

        # Artifacts exist in --output-root and NOT in read-only --repo-root.
        for name in (
            ".cvmfsbundle-fsl",
            ".cvmfsbundle-fsleyes",
            TRIGGER,
            ".cvmfsbundle-" + TRIGGER,
        ):
            assert (staged_dir / name).is_file()
            assert not (directory / name).exists()

        # Dependency paths are still rooted at /containers/<image>/... relative to --repo-root.
        deps = json.loads((staged_dir / ".cvmfsbundle-fsl").read_text())["dependencies"]
        assert f"/containers/{IMAGE}/container_runtime.sh" in deps
        assert f"/containers/{IMAGE}/fsl" in deps
        assert f"/containers/{IMAGE}/{IMAGE}.simg/opt/fsl-6.0.7.23/bin/fsl" in deps

        # Second --check against the same --output-root reports up to date (exit 0).
        assert (
            cli(
                repo,
                log,
                "--check",
                "--output-root",
                str(stage),
                use_traces=False,
            ).returncode
            == 0
        )

        # Obsolete artifacts in --output-root are detected and cleaned up without touching --repo-root.
        obsolete = staged_dir / ".cvmfsbundle-obsolete"
        obsolete.write_text("{}\n", encoding="utf-8")
        assert (
            cli(
                repo,
                log,
                "--check",
                "--output-root",
                str(stage),
                use_traces=False,
            ).returncode
            == 1
        )
        assert (
            cli(
                repo,
                log,
                "--output-root",
                str(stage),
                use_traces=False,
            ).returncode
            == 0
        )
        assert not obsolete.exists()
        assert (
            cli(
                repo,
                log,
                "--check",
                "--output-root",
                str(stage),
                use_traces=False,
            ).returncode
            == 0
        )
    finally:
        containers_dir.chmod(0o755)
        directory.chmod(0o755)


def test_output_root_rejects_symlink_redirect_to_repo_and_preserves_source(tmp_path):
    repo = tmp_path / "repo"
    image_name = "demo_1.0_20261201"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    (image / "usr/bin").mkdir(parents=True)
    (directory / "commands.txt").write_text("demo\n")
    (directory / "env.txt").write_text("")
    source_obsolete = directory / ".cvmfsbundle-obsolete"
    source_obsolete.write_text("{}\n", encoding="utf-8")
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:visualization,\n")

    # Symlink stage/containers -> repo/containers must be rejected as fatal exit 2.
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "containers").symlink_to(repo / "containers")
    res = cli(repo, log, "--output-root", str(stage), use_traces=False)
    assert res.returncode == 2
    assert source_obsolete.exists()

    # Direct aliasing of --repo-root must also be rejected.
    alias_res = cli(repo, log, "--output-root", str(repo), use_traces=False)
    assert alias_res.returncode == 2
    assert source_obsolete.exists()

    # Failure-state dir inside --repo-root must be rejected.
    bad_state = repo / "state"
    bad_state.mkdir()
    state_res = cli(repo, log, "--failure-state-dir", str(bad_state), use_traces=False)
    assert state_res.returncode == 2


def test_artifact_write_oserror_is_fatal_and_not_recorded_in_backoff(
    repository, tmp_path, monkeypatch
):
    repo, _directory, _image, _fsl, log = repository
    state_dir = tmp_path / "state"

    def fail_write(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(prefetch, "write_artifact", fail_write)
    with pytest.raises(prefetch.PublisherEnvironmentError, match="No space left"):
        prefetch.reconcile_all(
            repo,
            log,
            traces=repo / "traces",
            failure_state_dir=state_dir,
        )
    assert not (state_dir / f"{IMAGE}.json").exists()


def test_backoff_edge_cases_timestamps_corrupt_symlink_retry_zero_and_removed_manifest(
    tmp_path,
):
    repo = tmp_path / "repo"
    image_name = "edge_1.0_20261201"
    directory = repo / "containers" / image_name
    image = directory / f"{image_name}.simg"
    (image / "usr/bin").mkdir(parents=True)
    (directory / "commands.txt").write_text("edge\n")
    (directory / "env.txt").write_text("")
    manifest = _write_prefetch_manifest(
        image,
        {
            "schema_version": 1,
            "enabled": True,
            "profiles": [
                {
                    "command": "missing_cmd",
                    "mode": "cli",
                    "triggers": ["command"],
                }
            ],
        },
    )
    log = tmp_path / "log.txt"
    log.write_text(f"{image_name} categories:visualization,\n")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    script_hash = prefetch._script_fingerprint()
    fp = prefetch._failure_fingerprint(
        directory, f"{image_name}.simg", script_hash=script_hash
    )
    state_file = state_dir / f"{image_name}.json"

    # 1. Extreme integer failed_at (10**400 -> OverflowError in float()) retries cleanly.
    state_file.write_text(
        '{"fingerprint": ' + json.dumps(fp) + ', "failed_at": 1' + "0" * 400 + "}\n",
        encoding="utf-8",
    )
    assert prefetch._is_recently_failed(state_dir, image_name, fp, 360) == (
        False,
        None,
    )

    # 2. Future failed_at timestamp must not block retries indefinitely.
    state_file.write_text(
        json.dumps({"fingerprint": fp, "failed_at": 4_102_444_800.0}),
        encoding="utf-8",
    )
    assert prefetch._is_recently_failed(state_dir, image_name, fp, 360) == (
        False,
        None,
    )

    # 3. Corrupt JSON state file is treated as expired/retryable.
    state_file.write_text("{not-json", encoding="utf-8")
    assert prefetch._is_recently_failed(state_dir, image_name, fp, 360) == (
        False,
        None,
    )

    # 4. --retry-minutes 0 disables backoff even with a fresh valid failure record.
    prefetch._record_failure(state_dir, image_name, fp, "boom")
    assert prefetch._is_recently_failed(state_dir, image_name, fp, 0) == (False, None)
    assert prefetch._is_recently_failed(state_dir, image_name, fp, 360)[0] is True

    # 5. Disappearing prefetch.json changes fingerprint and invalidates active backoff.
    manifest.unlink()
    fp_after_remove = prefetch._failure_fingerprint(
        directory, f"{image_name}.simg", script_hash=script_hash
    )
    assert fp_after_remove != fp
    assert prefetch._is_recently_failed(
        state_dir, image_name, fp_after_remove, 360
    ) == (False, None)

    # 6. Symlinked failure state file is a fatal exit 2.
    state_file.unlink()
    target_file = tmp_path / "other.json"
    target_file.write_text("{}\n", encoding="utf-8")
    state_file.symlink_to(target_file)
    res = cli(
        repo, log, "--check", "--failure-state-dir", str(state_dir), use_traces=False
    )
    assert res.returncode == 2
