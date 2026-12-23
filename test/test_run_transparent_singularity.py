from pathlib import Path
import os
import shutil
import subprocess

import pytest

from test.support.shell import write_executable
from test.support.wrappers import assert_gpu_environment

ROOT = Path(__file__).resolve().parents[1]
TRANSPARENT_SINGULARITY = ROOT / "neurodesk" / "transparent-singularity"


@pytest.mark.parametrize(
    "fallback_source",
    ["nectar", "aws-temporary", "aws-final", "registry-rejected", None],
)
def test_oras_pull_failure_falls_back_to_object_storage(tmp_path, fallback_source):
    workdir = tmp_path / "demo_arm64_1.0_20260629"
    shutil.copytree(TRANSPARENT_SINGULARITY, workdir)
    (workdir / "manual_module_files/demo_arm64").write_text(
        'setenv("CUSTOM_VERSION", "toolVersion")'
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    container = "demo_arm64_1.0_20260629.simg"

    write_executable(
        bin_dir / "apptainer",
        f"""
        #!/usr/bin/env bash
        if [[ "$1" == --silent ]]; then shift; fi
        echo "apptainer $*" >> {calls}
        if [[ "$1" = "pull" ]]; then
            if [[ $FALLBACK_SOURCE == registry-rejected ]]; then
                echo "invalid" > "$3"
                exit 0
            fi
            exit 42
        fi
        singularity "$@"
        exit $?
        """,
    )
    write_executable(
        bin_dir / "curl",
        f"""
        #!/usr/bin/env bash
        echo "curl $*" >> {calls}
        args=" $* "

        if [[ "$args" == *"ghcr.io/token"* ]]; then
            echo '{{"token":"token"}}'
            exit 0
        fi

        if [[ "$args" == *"ghcr.io/v2/neurodesk/demo_arm64/manifests/1.0_20260629"* && "$args" == *"-sIL"* ]]; then
            printf 'HTTP/1.1 200 OK\\r\\nDocker-Content-Digest: sha256:docker\\r\\n\\r\\n'
            exit 0
        fi

        if [[ "$args" == *"ghcr.io/v2/neurodesk/demo_arm64/manifests/sha256-docker"* ]]; then
            echo '{{"manifests":[{{"artifactType":"application/vnd.sylabs.sif.layer.v1.sif","digest":"sha256:sif"}}]}}'
            exit 0
        fi

        if [[ "$args" == *"object-store.rc.nectar.org.au"* && "$args" == *"--head"* ]]; then
            exit 0
        fi

        if [[ "$args" == *"neurocontainers.s3.us-east-2.amazonaws.com"* && "$args" == *"--head"* ]]; then
            if [[ "$FALLBACK_SOURCE" == aws-temporary && "$args" == *"temporary-builds-new"* ]] ||
               [[ "$FALLBACK_SOURCE" == aws-final && "$args" != *"temporary-builds-new"* ]]; then
                exit 0
            fi
            exit 22
        fi

        if [[ "$args" == *"object-store.rc.nectar.org.au"* || "$args" == *"neurocontainers.s3.us-east-2.amazonaws.com"* ]]; then
            output=""
            previous=""
            for arg in "$@"; do
                if [[ "$previous" = "--output" ]]; then
                    output="$arg"
                fi
                previous="$arg"
            done
            if [[ -z "$output" ]]; then
                exit 1
            fi
            if [[ "$args" == *"object-store.rc.nectar.org.au"* && "$FALLBACK_SOURCE" != nectar ]]; then
                echo "partial download" > "$output"
                echo 'curl: (22) The requested URL returned error: 409' >&2
                exit 22
            fi
            echo "object-download $output ${{@: -1}}" >> {calls}
            echo "sif" > "$output"
            exit 0
        fi

        exit 1
        """,
    )
    write_executable(
        bin_dir / "jq",
        """
        #!/usr/bin/env bash
        cat >/dev/null
        if [[ "$*" == *".token"* ]]; then
            echo token
            exit 0
        fi
        if [[ "$*" == *".manifests"* ]]; then
            echo sha256:sif
            exit 0
        fi
        exit 1
        """,
    )
    write_executable(
        bin_dir / "singularity",
        f"""
        #!/usr/bin/env bash
        if [[ "$1" == --silent ]]; then shift; fi
        echo "singularity $*" >> {calls}

        if [[ "$1" = "version" ]]; then
            echo "3.10.0"
            exit 0
        fi

        if [[ "$1" = "build" ]]; then
            [[ $(cat "$4") == sif ]] || exit 99
            mkdir -p "$3"
            exit 0
        fi

        if [[ "$1" = "exec" ]]; then
            if [[ " $* " == *" cat /README.md "* ]]; then
                echo "demo readme"
                exit 0
            fi

            for arg in "$@"; do
                case "$arg" in
                    */ts_binaryFinder.sh)
                        base="$(dirname "$arg")"
                        printf 'demo\\n' > "$base/commands.txt"
                        : > "$base/env.txt"
                        exit 0
                        ;;
                esac
            done
        fi

        exit 0
        """,
    )

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["FALLBACK_SOURCE"] = fallback_source or "unavailable"
    verifier = tmp_path / "verifier"
    write_executable(
        verifier,
        f"""#!/bin/bash
        echo "verify $1 $2" >> {calls}
        [[ $(cat "$2") == sif ]]
        """,
    )

    result = subprocess.run(
        [
            "bash",
            str(workdir / "run_transparent_singularity.sh"),
            "--verify-sif",
            str(verifier),
            container.removesuffix(".simg"),
            "--unpack",
            "true",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    call_log = calls.read_text()
    if fallback_source == "registry-rejected":
        assert result.returncode != 0
        assert "SIF verification failed" in result.stderr
        assert "object-download" not in call_log
        assert "apptainer build" not in call_log
        assert "apptainer exec" not in call_log
        return
    if fallback_source is None:
        assert result.returncode != 0
        assert not (workdir / container).exists()
        assert "singularity build" not in call_log
        assert "Failed to retrieve container" in result.stderr
        return

    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "apptainer pull --name demo_arm64_1.0_20260629.simg "
        "oras://ghcr.io/neurodesk/demo_arm64@sha256:sif"
    ) in call_log
    fallback_url = {
        "nectar": "https://object-store.rc.nectar.org.au/v1/",
        "aws-temporary": "https://neurocontainers.s3.us-east-2.amazonaws.com/temporary-builds-new/",
        "aws-final": "https://neurocontainers.s3.us-east-2.amazonaws.com/",
    }[fallback_source]
    verified = (
        f"verify {container.removesuffix('.simg')} {(workdir / container).resolve()}"
    )
    assert call_log.index(
        f"object-download {container} {fallback_url}"
    ) < call_log.index(verified)
    assert call_log.index(verified) < call_log.index("singularity build")
    assert (workdir / "demo_arm64_1.0_20260629.simg").is_dir()
    assert "singularity exec demo_arm64_1.0_20260629.simg /bin/true" in call_log
    wrapper = workdir / "demo"
    wrapper_text = wrapper.read_text()
    assert "container_runtime.sh" in wrapper_text
    assert_gpu_environment(wrapper)

    xauthority = tmp_path / "Xauthority"
    xauthority.touch()
    wrapper_result = subprocess.run(
        [str(wrapper), "argument"],
        cwd=tmp_path,
        env={**env, "XAUTHORITY": str(xauthority)},
        capture_output=True,
        text=True,
    )
    assert wrapper_result.returncode == 0, wrapper_result.stdout + wrapper_result.stderr
    wrapper_call = calls.read_text().splitlines()[-1]
    assert f"--bind {xauthority}:{xauthority}:ro" in wrapper_call
    assert f"--env XAUTHORITY={xauthority}" in wrapper_call

    module_file = tmp_path / "modules" / "demo_arm64" / "1.0.lua"
    assert module_file.is_file()
    module_text = module_file.read_text()
    assert "-- neurodesk-exposed-commands" in module_text
    assert 'whatis("Commands: demo")' in module_text
    assert "extensions(" not in module_text
    assert 'setenv("CUSTOM_VERSION", "1.0")\n' in module_text
    assert "-- neurodesk-manual-module-begin\n" in module_text
    assert "-- neurodesk-manual-module-end\n" in module_text


def test_cached_cvmfs_image_handles_spaces_without_download(tmp_path):
    workdir = tmp_path / "demo_1.0_20260629"
    shutil.copytree(TRANSPARENT_SINGULARITY, workdir)
    cache = tmp_path / "cache root with 'quote'"
    cached_image = cache / "containers/demo_1.0_20260629/demo_1.0_20260629.simg"
    cached_image.parent.mkdir(parents=True)
    cached_image.touch()
    runtime = tmp_path / "runtime"
    write_executable(
        runtime,
        """#!/bin/bash
if [[ $1 == --silent ]]; then shift; fi
case $1 in
  version) echo 1.5.4;;
  pull|build) echo unexpected-download >&2; exit 91;;
  exec)
    if [[ ${*: -1} == *ts_binaryFinder.sh ]]; then
      printf 'demo\\n' > commands.txt
      : > env.txt
    fi;;
esac
""",
    )
    result = subprocess.run(
        [
            "bash",
            str(workdir / "run_transparent_singularity.sh"),
            "--container",
            cached_image.name,
        ],
        cwd=workdir,
        env={
            **os.environ,
            "NEURODESK_CVMFS_ROOT": str(cache),
            "CVMFS_DISABLE": "false",
            "NEURODESK_CONTAINER_RUNTIME": str(runtime),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (workdir / cached_image.name).is_symlink()
    assert (workdir / cached_image.name).resolve() == cached_image
    assert "unexpected-download" not in result.stderr


@pytest.mark.parametrize(
    "cached", ["valid", "rejected", "symlink", "sandbox", "no-hook"]
)
def test_publisher_verifies_cached_file_before_use(tmp_path, cached):
    name = "demo_1.0_20260629"
    workdir = tmp_path / name
    shutil.copytree(TRANSPARENT_SINGULARITY, workdir)
    image = workdir / f"{name}.simg"
    if cached == "sandbox":
        image.mkdir()
    elif cached == "symlink":
        image.symlink_to(tmp_path / "missing")
    else:
        image.write_text("sif")
    calls = tmp_path / "calls"
    runtime = tmp_path / "runtime"
    write_executable(
        runtime,
        f"""#!/bin/bash
        if [[ $1 == --silent ]]; then shift; fi
        if [[ $1 == version ]]; then exit 0; fi
        echo "$1" >> "{calls}"
        exit 1
        """,
    )
    verifier = tmp_path / "verify image"
    write_executable(
        verifier,
        f"""#!/bin/bash
        echo "verify $1 $2" >> "{calls}"
        [[ $(cat "$2") == sif && {cached} == valid ]]
        """,
    )
    options = [] if cached == "no-hook" else ["--verify-sif", str(verifier)]
    result = subprocess.run(
        ["bash", "run_transparent_singularity.sh", *options, name, "--unpack", "true"],
        cwd=workdir,
        env={
            **os.environ,
            "CVMFS_VERIFY_SIGNATURES": "true",
            "NEURODESK_CONTAINER_RUNTIME": str(runtime),
        },
        capture_output=True,
        text=True,
    )
    # The stub stops at the first build, which only the accepted SIF can reach.
    assert result.returncode != 0
    expected = []
    if cached in ("valid", "rejected"):
        expected.append(f"verify {name} {image.resolve()}")
    if cached == "valid":
        expected.append("build")
    assert (calls.read_text().splitlines() if calls.exists() else []) == expected
