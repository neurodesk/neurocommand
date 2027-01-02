import re
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "workflows" / "upload_containers_simg.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "update-neurocontainers.yml"
TEST_WORKFLOW = ROOT / ".github" / "workflows" / "test-neurocommand.yml"
APPSJSON_QUEUE_WORKFLOW = ROOT / ".github" / "workflows" / "appsjson-queue.yml"
SYNC_ICONS_WORKFLOW = ROOT / ".github" / "workflows" / "sync-icons.yml"
SYNC_MENU_CATEGORIES_WORKFLOW = (
    ROOT / ".github" / "workflows" / "sync-menu-categories.yml"
)
RUNTIME_REQUIREMENTS = ROOT / "neurodesk" / "requirements.txt"
TOOLCHAIN_REQUIREMENTS = ROOT / "test" / "requirements.txt"


def requirement_names(path):
    names = set()
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("-r "):
            names |= requirement_names(path.parent / line[3:].strip())
        elif line and not line.startswith("#"):
            names.add(line.split("==")[0].lower())
    return names


def run_bash(script):
    return subprocess.run(
        ["bash", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_update_neurocontainers_has_explicit_timeouts():
    workflow = WORKFLOW.read_text()
    assert ".github/workflows/upload_containers_simg.sh" in workflow
    assert "timeout-minutes: 360" in workflow
    assert "timeout-minutes: 330" in workflow


def test_update_neurocontainers_installs_the_swift_client():
    workflow = WORKFLOW.read_text()
    assert "python -m pip install -r maintenance/upload-requirements.txt" in workflow
    assert "'maintenance/upload-requirements.txt'" in workflow


def test_publish_needs_no_revision_from_the_upload_job():
    workflow = WORKFLOW.read_text()
    jobs = workflow[workflow.index("\njobs:") :]
    upload = jobs[: jobs.index("  publish_metadata:")]

    # Job outputs are dropped when they contain a masked secret value.
    assert "outputs:" not in upload
    assert "needs.upload_containers_simg.outputs" not in workflow
    assert "ref: main" in upload


def test_publish_rerun_cannot_cancel_a_newer_upload():
    workflow = WORKFLOW.read_text()
    jobs = workflow[workflow.index("\njobs:") :]
    publish = jobs[jobs.index("  publish_metadata:") :]

    assert "concurrency:" not in workflow[: workflow.index("\njobs:")]
    assert "concurrency:" not in publish


def test_workflows_install_the_pinned_toolchain_on_python_3_12():
    for workflow in (
        TEST_WORKFLOW,
        APPSJSON_QUEUE_WORKFLOW,
        SYNC_ICONS_WORKFLOW,
        SYNC_MENU_CATEGORIES_WORKFLOW,
    ):
        text = workflow.read_text()
        assert 'python-version: "3.12"' in text, workflow
        assert "python -m pip install -r test/requirements.txt" in text, workflow


def test_runtime_requirements_carry_the_distutils_provider():
    assert requirement_names(RUNTIME_REQUIREMENTS) == {"setuptools"}


def test_toolchain_requirements_extend_the_runtime_set_with_ci_tools():
    runtime = requirement_names(RUNTIME_REQUIREMENTS)
    toolchain = requirement_names(TOOLCHAIN_REQUIREMENTS)

    assert runtime < toolchain
    assert toolchain - runtime == {
        "cairosvg",
        "pytest",
        "pyyaml",
        "python-swiftclient",
        "python-keystoneclient",
        "keystoneauth1",
    }


def test_unit_test_workflow_builds_the_slim_image():
    assert "docker build -f singularity/Dockerfile-slim ." in TEST_WORKFLOW.read_text()


def test_appsjson_queue_does_not_run_on_pr_close_events():
    workflow = APPSJSON_QUEUE_WORKFLOW.read_text()

    assert "- closed" not in workflow


def test_appsjson_queue_does_not_use_pull_request_target():
    workflow = yaml.safe_load(APPSJSON_QUEUE_WORKFLOW.read_text())
    triggers = workflow.get(True) or workflow.get("on") or {}

    assert "pull_request_target" not in triggers


def test_neurocommand_image_test_asserts_configured_container_root():
    workflow = TEST_WORKFLOW.read_text()
    assert (
        'container_root="${NEURODESKTOP_LOCAL_CONTAINERS:-local/containers}"'
        in workflow
    )
    assert "bash local/fetch_containers.sh niimath 1.0.0 20250617 niimath" in workflow
    assert (
        'image="${container_root}/niimath_1.0.0_20250617/niimath_1.0.0_20250617.simg"'
        in workflow
    )
    assert 'test -f "$image"' in workflow
    assert 'test -f "${container_root}/niimath_1.0.0_20250617/niimath"' in workflow


def test_singularity_build_retries_with_temp_output(tmp_path):
    image_home = tmp_path / "images"
    image_home.mkdir()
    calls = tmp_path / "calls.log"
    first_failure = tmp_path / "first_failure"
    target = image_home / "qsmxt_8.3.2_20260421.simg"
    temp_glob = str(image_home / "qsmxt_8.3.2_20260421.simg.tmp.*")

    script = f"""
set -euo pipefail
source {shlex.quote(str(SCRIPT))}
IMAGE_HOME={shlex.quote(str(image_home))}
SINGULARITY_BUILD_RETRIES=2
SINGULARITY_BUILD_RETRY_DELAY=0
SINGULARITY_BUILD_TIMEOUT=

df() {{
    printf 'Avail\\n99999999\\n'
}}

singularity() {{
    case "$1" in
        build)
            echo "build:$2:$3" >> {shlex.quote(str(calls))}
            if [[ ! -f {shlex.quote(str(first_failure))} ]]; then
                touch {shlex.quote(str(first_failure))}
                echo partial > "$2"
                return 42
            fi
            echo final > "$2"
            return 0
            ;;
        sif)
            [[ "$3" == --help ]] && return 0
            echo "validate:$3" >> {shlex.quote(str(calls))}
            grep -q '^final$' "$3" || return 1
            echo "1    |1       |NONE    |0-6                       |FS"
            ;;
        *)
            return 1
            ;;
    esac
}}

build_singularity_image qsmxt_8.3.2_20260421 qsmxt_8.3.2 20260421
test "$(cat {shlex.quote(str(target))})" = final
! compgen -G {shlex.quote(temp_glob)} > /dev/null
"""

    result = run_bash(script)

    assert result.returncode == 0, result.stderr + result.stdout
    call_log = calls.read_text()
    assert call_log.count("build:") == 2
    assert call_log.count("validate:") == 2


ARM64_SIF_LISTING = """\
------------------------------------------------------------------------------
ID   |GROUP   |LINK    |SIF POSITION (start-end)  |TYPE
------------------------------------------------------------------------------
1    |1       |NONE    |32176-32271               |Def.FILE
4    |1       |NONE    |40960-177324032           |FS (Squashfs/*System/arm64)
"""
# An FSL image's data ends beyond 2 GiB.
LARGE_SIF_LISTING = """\
1    |1       |NONE    |32176-32271               |Def.FILE
4    |1       |NONE    |40960-8260636672          |FS (Squashfs/*System/amd64)
"""


def _validate(tmp_path, size, listing_status=0, listing=ARM64_SIF_LISTING):
    image = tmp_path / "image.simg"
    with image.open("wb") as handle:
        handle.truncate(size)
    script = f"""
source {shlex.quote(str(SCRIPT))}
apptainer() {{
    # inspect would refuse this arm64 image on an amd64 host.
    [[ "$1 $2" == "sif list" ]] || return 255
    printf '%s' {shlex.quote(listing)}
    return {listing_status}
}}
container_runtime() {{ echo apptainer; }}
validate_singularity_image {shlex.quote(str(image))}
"""
    return run_bash(script)


def test_foreign_architecture_image_validates_from_its_sif_descriptors(tmp_path):
    result = _validate(tmp_path, 177324032)
    assert result.returncode == 0, result.stderr + result.stdout


def test_truncated_or_unparseable_sif_image_is_rejected(tmp_path):
    assert _validate(tmp_path, 100000000).returncode == 1
    assert _validate(tmp_path, 177324032, listing_status=1).returncode == 1


def test_truncated_image_beyond_2_gib_is_rejected(tmp_path):
    truncated = _validate(tmp_path, 100000000, listing=LARGE_SIF_LISTING)
    complete = _validate(tmp_path, 8260636672, listing=LARGE_SIF_LISTING)

    assert truncated.returncode == 1, truncated.stderr + truncated.stdout
    assert complete.returncode == 0, complete.stderr + complete.stdout


def test_runtime_without_sif_list_is_not_selected(tmp_path):
    script = f"""
source {shlex.quote(str(SCRIPT))}
singularity() {{ return 1; }}  # Singularity < 3.3 has no "sif list".
apptainer() {{ return 0; }}
container_runtime
"""

    result = run_bash(script)

    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "apptainer"


def test_named_arm64_rebuild_uses_full_image_name_and_last_build_date(tmp_path):
    calls = tmp_path / "build.log"

    script = f"""
set -euo pipefail
source {shlex.quote(str(SCRIPT))}
IMAGE_HOME={shlex.quote(str(tmp_path))}

url_exists() {{
    return 1
}}
url_size() {{ return 1; }}

ensure_valid_local_image() {{
    return 1
}}

build_singularity_image() {{
    printf '%s\\n' "$*" > {shlex.quote(str(calls))}
}}

ensure_released() {{
    return 0
}}

process_container_line "neurodesktop-lite_arm64_20260428_20260808 categories:programming,"
"""

    result = run_bash(script)

    assert result.returncode == 0, result.stderr + result.stdout
    assert calls.read_text().strip() == (
        "neurodesktop-lite_arm64_20260428_20260808 "
        "neurodesktop-lite_arm64_20260428 20260808"
    )


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_broken_public_get_is_repaired_from_aws(tmp_path, repair_succeeds):
    payload = b"complete image"
    uploaded = tmp_path / "uploaded"
    validated = tmp_path / "validated"
    image = tmp_path / "mrtrix3src_latest_20261017.simg"
    downloads = []

    class ObjectHandler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/nectar/") and not (
                repair_succeeds and uploaded.exists()
            ):
                self.send_response(409)
                self.end_headers()
                return
            if self.headers.get("Range") == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                body = payload[:1]
            else:
                downloads.append(self.path)
                self.send_response(200)
                body = payload
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), ObjectHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    script = f"""
source {shlex.quote(str(SCRIPT))}
IMAGE_HOME={shlex.quote(str(tmp_path))}
NECTAR_BASE_URL={shlex.quote(base + "/nectar")}
AWS_BASE_URL={shlex.quote(base + "/aws")}
URL_CHECK_RETRIES=1
DOWNLOAD_RETRIES=1
SWIFT_UPLOAD_RETRIES=1
singularity() {{
    [[ "$*" == 'sif list --help' ]] && return 0
    [[ "$1 $2" == 'sif list' ]] || return 99
    [[ "$(cat "$3")" == 'complete image' ]] || return 98
    touch {shlex.quote(str(validated))}
    echo '1 | 1 | NONE | 0-{len(payload)} | FS'
}}
swift() {{
    [[ -f {shlex.quote(str(validated))} ]] || return 97
    cmp {shlex.quote(str(image))} <(printf 'complete image') || return 96
    touch {shlex.quote(str(uploaded))}
}}
rclone() {{ return 95; }}
process_container_line "{image.stem} categories:imaging,"
"""
    try:
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=10
        )
        assert uploaded.exists(), result.stdout + result.stderr
        assert downloads == ["/aws/" + image.name]
        if repair_succeeds:
            assert result.returncode == 0, result.stdout + result.stderr
            with urlopen(base + "/nectar/" + image.name) as response:
                assert response.read() == payload
            assert not image.exists()
        else:
            assert result.returncode != 0, result.stdout + result.stderr
            assert image.read_bytes() == payload
            assert "is released" not in result.stdout
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_transient_get_failure_does_not_trigger_large_recovery_download(tmp_path):
    class TransientGetHandler(BaseHTTPRequestHandler):
        nectar_attempts = 0
        missing_attempts = 0
        ranges = []

        def do_GET(self):
            type(self).ranges.append(self.headers.get("Range"))
            if self.path.startswith("/empty/"):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/missing/"):
                type(self).missing_attempts += 1
                self.send_response(404)
                self.end_headers()
                return

            if self.path.startswith("/nectar/"):
                type(self).nectar_attempts += 1
                if type(self).nectar_attempts == 1:
                    self.send_response(503)
                    self.send_header("Content-Length", "23")
                    self.end_headers()
                    self.wfile.write(b"temporarily unavailable")
                    return

            self.send_response(206)
            self.send_header("Content-Range", "bytes 0-0/123")
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), TransientGetHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    recovery_calls = tmp_path / "recovery.log"

    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        script = f"""
set -euo pipefail
source {shlex.quote(str(SCRIPT))}
IMAGE_HOME={shlex.quote(str(tmp_path))}
NECTAR_BASE_URL={shlex.quote(base_url + "/nectar")}
AWS_BASE_URL={shlex.quote(base_url + "/aws")}
URL_CHECK_RETRIES=2
URL_CHECK_RETRY_DELAY=0

ensure_valid_local_image() {{
    return 1
}}

download_image() {{
    printf 'download:%s\n' "$1" >> {shlex.quote(str(recovery_calls))}
    return 0
}}

build_singularity_image() {{
    printf 'build:%s\n' "$*" >> {shlex.quote(str(recovery_calls))}
    return 0
}}

ensure_released() {{
    return 0
}}

if url_exists {shlex.quote(base_url + "/missing/image.simg")}; then
    exit 91
fi
if url_exists {shlex.quote(base_url + "/empty/image.simg")}; then
    exit 92
fi

process_container_line "neurodesktop-lite_arm64_20260428_20260808 categories:programming,"
"""

        result = run_bash(script)
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join()

    assert result.returncode == 0, result.stderr + result.stdout
    assert TransientGetHandler.missing_attempts == 1
    assert TransientGetHandler.nectar_attempts == 2
    assert TransientGetHandler.ranges == ["bytes=0-0"] * 5
    assert not recovery_calls.exists()


@pytest.mark.parametrize(
    ("status", "content_range", "content_length", "body"),
    [
        (206, None, "1", b"x"),
        (206, "bytes 1-1/123", "1", b"x"),
        (206, "bytes 0-1/123", "1", b"x"),
        (206, "bytes 0-0/0", "1", b"x"),
        (206, "bytes 0-0/*", "1", b"x"),
        (206, "bytes 0-0/123", None, b""),
        (206, "bytes 0-0/123", "1", b""),
        (206, "bytes 0-0/123", "2", b"xx"),
        (200, "bytes 0-0/123", "1", b"x"),
        (200, None, "8589934592", None),
        (200, None, None, None),
    ],
)
def test_readiness_rejects_invalid_or_unbounded_get(
    status, content_range, content_length, body
):
    sent = 0
    stream_size = 8 * 1024 * 1024

    class InvalidRangeHandler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "123")
            self.end_headers()

        def do_GET(self):
            nonlocal sent
            self.send_response(status)
            if content_range is not None:
                self.send_header("Content-Range", content_range)
            if content_length is not None:
                self.send_header("Content-Length", content_length)
            self.end_headers()
            try:
                if body is not None:
                    self.wfile.write(body)
                else:
                    while sent < stream_size:
                        self.wfile.write(b"x" * 65536)
                        sent += 65536
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), InvalidRangeHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    script = f"""
source {shlex.quote(str(SCRIPT))}
URL_CHECK_RETRIES=1
url_size http://127.0.0.1:{server.server_port}/image.simg
"""
    try:
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=5
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert not result.stdout
        assert sent < stream_size
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_rclone_copy_uses_retry_flags_and_retries_failures(tmp_path):
    image = tmp_path / "image.simg"
    image.write_text("image")
    calls = tmp_path / "rclone.log"
    first_failure = tmp_path / "first_failure"

    script = f"""
set -euo pipefail
source {shlex.quote(str(SCRIPT))}
RCLONE_COPY_RETRIES=2
RCLONE_COPY_RETRY_DELAY=0
RCLONE_LOW_LEVEL_RETRIES=7

rclone() {{
    echo "$*" >> {shlex.quote(str(calls))}
    if [[ ! -f {shlex.quote(str(first_failure))} ]]; then
        touch {shlex.quote(str(first_failure))}
        return 19
    fi
    return 0
}}

rclone_copy_image {shlex.quote(str(image))} nectar:/neurodesk/ "upload test image"
"""

    result = run_bash(script)

    assert result.returncode == 0, result.stderr + result.stdout
    call_log = calls.read_text()
    assert call_log.count("copy ") == 2
    assert "--retries 2" in call_log
    assert "--low-level-retries 7" in call_log
    assert "--checksum" in call_log


def test_exhausted_retries_return_the_command_failure():
    script = f"""
source {shlex.quote(str(SCRIPT))}
run_with_retries "always fails" 2 0 bash -c 'exit 7'
"""

    result = run_bash(script)

    assert result.returncode == 7, result.stderr + result.stdout
    assert result.stdout.count("failed with exit code 7") == 2


def test_main_processes_generated_inventory_without_writing_published_metadata(
    tmp_path,
):
    processed = tmp_path / "processed.txt"
    published = [ROOT / "cvmfs" / "log.txt", ROOT / "cvmfs" / "applist.json"]
    before = [path.read_bytes() for path in published]

    script = f"""
set -euo pipefail
source {shlex.quote(str(SCRIPT))}
IMAGE_HOME={shlex.quote(str(tmp_path / "images"))}
swift_client() {{ return 0; }}
container_is_released() {{ return 1; }}
process_container_line() {{
    echo "$1" >> {shlex.quote(str(processed))}
}}
main
"""

    result = run_bash(script)

    assert result.returncode == 0, result.stderr + result.stdout
    expected = subprocess.run(
        [
            sys.executable,
            str(ROOT / "cvmfs" / "generate_metadata.py"),
            "--log",
            "/dev/stdout",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert processed.read_text() == expected
    assert [path.read_bytes() for path in published] == before
    assert not (ROOT / "log.txt").exists()


@pytest.fixture
def object_stores():
    """Serve one-byte ranges from per-path sizes; anything else is a 404."""

    class RangeHandler(BaseHTTPRequestHandler):
        sizes = {}
        requests = []
        active = 0
        peak = 0
        lock = threading.Lock()

        def do_HEAD(self):
            # HEAD succeeds even for objects whose public download fails.
            self.requests.append(("HEAD", self.path, None))
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            cls = type(self)
            with cls.lock:
                cls.requests.append(("GET", self.path, self.headers.get("Range")))
                cls.active += 1
                cls.peak = max(cls.peak, cls.active)
            time.sleep(0.05)
            with cls.lock:
                cls.active -= 1
            size = cls.sizes.get(self.path)
            if size is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-0/{size}")
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield RangeHandler, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    worker.join()


def _run_main(tmp_path, base, names, body="", jobs="16"):
    inventory = tmp_path / "inventory.txt"
    inventory.write_text("".join(f"{name} categories:a b,\n" for name in names))
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    script = f"""
source {shlex.quote(str(SCRIPT))}
export TMPDIR={shlex.quote(str(scratch))}
IMAGE_HOME={shlex.quote(str(tmp_path / "images"))}
NECTAR_BASE_URL={base}/nectar
AWS_BASE_URL={base}/aws
URL_CHECK_RETRIES=1
CONTAINER_PROBE_JOBS={jobs}
swift_client() {{ return 0; }}
python3() {{ cp {shlex.quote(str(inventory))} "$3"; }}  # generate_metadata.py --log
ensure_valid_local_image() {{ return 1; }}
download_image() {{ echo "RECOVER download $1"; }}
build_singularity_image() {{ echo "RECOVER build $1"; }}
ensure_released() {{ echo "RECOVER release $1"; }}
{body}
main
"""
    result = run_bash(script)
    assert not list(scratch.iterdir())
    return result


def test_main_probes_in_parallel_and_repairs_only_missing_containers(
    tmp_path, object_stores
):
    handler, base = object_stores
    names = [f"tool{i}_1.0_20260101" for i in range(60)]
    for name in names:
        for store in ("nectar", "aws"):
            handler.sizes[f"/{store}/{name}.simg"] = 123
    only_aws, only_nectar, absent, mismatch = (names[i] for i in (3, 17, 30, 59))
    del handler.sizes[f"/nectar/{only_aws}.simg"]
    del handler.sizes[f"/aws/{only_nectar}.simg"]
    del handler.sizes[f"/nectar/{absent}.simg"], handler.sizes[f"/aws/{absent}.simg"]
    handler.sizes[f"/aws/{mismatch}.simg"] = 124

    result = _run_main(tmp_path, base, names)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [
        line for line in result.stdout.splitlines() if line.startswith("RECOVER")
    ] == [
        f"RECOVER download {base}/aws/{only_aws}.simg",
        f"RECOVER release {only_aws}",
        f"RECOVER download {base}/nectar/{only_nectar}.simg",
        f"RECOVER release {only_nectar}",
        f"RECOVER build {absent}",
        f"RECOVER release {absent}",
        f"RECOVER download {base}/aws/{mismatch}.simg",
        f"RECOVER release {mismatch}",
    ]
    # Every container keeps its log lines, in inventory order.
    assert [
        line for line in result.stdout.splitlines() if line.startswith("LINE: ")
    ] == [f"LINE: {name} categories:a b," for name in names]
    assert result.stdout.count("exists in Nectar and AWS") == 56
    assert "60 containers checked; 4 needed the serial path" in result.stdout
    assert {(method, span) for method, _, span in handler.requests} == {
        ("GET", "bytes=0-0")
    }
    assert 1 < handler.peak <= 16


def test_probe_failure_falls_back_to_a_second_serial_probe(tmp_path, object_stores):
    handler, base = object_stores
    name = "tool_1.0_20260101"
    handler.sizes = {f"/{store}/{name}.simg": 5 for store in ("nectar", "aws")}

    # Only the parallel probes run in a subshell of main.
    result = _run_main(
        tmp_path,
        base,
        [name],
        """
eval "probe_$(declare -f container_is_released)"
container_is_released() {
    [[ $BASHPID == "$$" ]] || exit 1
    probe_container_is_released "$@"
}
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "RECOVER" not in result.stdout
    assert "exists in Nectar and AWS" in result.stdout
    assert "1 containers checked; 1 needed the serial path" in result.stdout


def test_failed_repair_stops_main_with_its_exit_code(tmp_path, object_stores):
    _, base = object_stores
    names = ["first_1.0_20260101", "second_1.0_20260101"]

    result = _run_main(
        tmp_path, base, names, "build_singularity_image() { echo RECOVER; return 7; }"
    )

    assert result.returncode == 7, result.stdout + result.stderr
    assert result.stdout.count("RECOVER") == 1
    assert "second_1.0_20260101 categories" not in result.stdout.split("Probing")[1]


@pytest.mark.parametrize("jobs", ["0", "many", "''"])
def test_invalid_probe_job_count_is_rejected(tmp_path, jobs):
    result = _run_main(tmp_path, "http://127.0.0.1:1", ["a_1_20260101"], jobs=jobs)

    assert result.returncode == 1
    assert "CONTAINER_PROBE_JOBS must be a positive integer" in result.stdout


def test_space_cleanup_removes_only_named_temporary_directories():
    cleanup = (ROOT / ".github/workflows/free-up-space.sh").read_text()
    targets = re.findall(r"(?<!\S)/tmp/\S*", cleanup)
    assert targets == ["/tmp/build-temp-*", "/tmp/bundle-temp-*"]


def test_upload_job_does_not_persist_checkout_credentials():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    checkout = {
        name: next(
            step["with"]
            for step in job["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        )
        for name, job in jobs.items()
    }
    assert checkout["upload_containers_simg"]["persist-credentials"] is False
    # The publisher pushes its metadata branch.
    assert "persist-credentials" not in checkout["publish_metadata"]


def test_scheduled_metadata_retry_skips_upload_and_installs_signed_client():
    workflow_text = WORKFLOW.read_text(encoding="utf-8")
    assert "cron: '17 */6 * * *'" in workflow_text
    assert "if: github.event_name != 'schedule'" in workflow_text
    assert (
        "if: always() && (github.event_name == 'schedule' || needs.upload_containers_simg.result == 'success')"
        in workflow_text
    )
    assert (
        "TRIGGER_SHA: ${{ github.event_name != 'schedule' && github.sha || '' }}"
        in workflow_text
    )

    workflow = yaml.safe_load(workflow_text)
    cvmfs_steps = [
        step
        for step in workflow["jobs"]["publish_metadata"]["steps"]
        if step.get("uses", "").startswith("cvmfs-contrib/github-action-cvmfs@")
    ]
    assert len(cvmfs_steps) == 1
    cvmfs_step = cvmfs_steps[0]
    assert (
        cvmfs_step["if"]
        == "github.event_name != 'schedule' || steps.check_pending.outputs.needs_publish == 'true'"
    )
    assert re.fullmatch(
        r"cvmfs-contrib/github-action-cvmfs@[0-9a-f]{40}",
        cvmfs_step["uses"],
    )
    assert (
        cvmfs_step["with"]["cvmfs_public_key"]
        == "${{ github.workspace }}/cvmfs/neurodesk.ardc.edu.au.pub"
    )
    assert cvmfs_step["with"]["cvmfs_auto_update"] == "no"
