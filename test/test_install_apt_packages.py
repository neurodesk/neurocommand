import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "workflows" / "scripts" / "install_apt_packages.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "test-neurocommand.yml"

FAKE_APT_GET = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys
import time

state_dir = pathlib.Path(os.environ["FAKE_APT_STATE"])
log_file = state_dir / "calls.jsonl"
plan = json.loads((state_dir / "plan.json").read_text(encoding="utf-8"))

args = sys.argv[1:]
opts = {}
cmd = ""
i = 0
while i < len(args):
    if args[i] == "-o" and i + 1 < len(args):
        key, _, val = args[i + 1].partition("=")
        opts[key] = val
        i += 2
        continue
    cmd = args[i]
    break

sourceparts = opts.get("Dir::Etc::sourceparts")
sourceparts_files = []
if sourceparts and pathlib.Path(sourceparts).is_dir():
    sourceparts_files = sorted(p.name for p in pathlib.Path(sourceparts).iterdir())

counter_file = state_dir / f"count_{cmd}.txt"
count = int(counter_file.read_text(encoding="utf-8")) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count), encoding="utf-8")

entry = {
    "cmd": cmd,
    "args": args,
    "opts": opts,
    "sourceparts_files": sourceparts_files,
    "debian_frontend": os.environ.get("DEBIAN_FRONTEND"),
    "via_sudo": os.environ.get("FAKE_SUDO_CALLED") == "1",
    "attempt": count,
}
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

outcomes = plan.get(cmd, [{"rc": 0, "out": "OK\\n"}])
outcome = outcomes[min(count - 1, len(outcomes) - 1)]

if outcome.get("touch_marker"):
    (state_dir / outcome["touch_marker"]).write_text("ready", encoding="utf-8")

if outcome.get("sleep_seconds"):
    time.sleep(outcome["sleep_seconds"])

if outcome.get("out"):
    sys.stdout.write(outcome["out"])
if outcome.get("err"):
    sys.stderr.write(outcome["err"])
sys.exit(outcome.get("rc", 0))
"""

FAKE_SUDO = """#!/usr/bin/env bash
export FAKE_SUDO_CALLED=1
exec "$@"
"""

FAKE_SLEEP = """#!/usr/bin/env bash
echo "$1" >> "${FAKE_APT_STATE}/sleeps.txt"
"""


def _write_ubuntu_2404_sources(tmp_path):
    apt_dir = tmp_path / "etc_apt"
    sources_dir = apt_dir / "sources.list.d"
    sources_dir.mkdir(parents=True, exist_ok=True)

    sources_list = apt_dir / "sources.list"
    sources_list.write_text(
        "# Ubuntu sources have moved to /etc/apt/sources.list.d/ubuntu.sources\n",
        encoding="utf-8",
    )
    (sources_dir / "ubuntu.sources").write_text(
        "Types: deb\n"
        "URIs: http://azure.archive.ubuntu.com/ubuntu/\n"
        "Suites: noble noble-updates noble-backports\n"
        "Components: main universe restricted multiverse\n",
        encoding="utf-8",
    )
    (sources_dir / "microsoft-prod.list").write_text(
        "deb [arch=amd64] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n",
        encoding="utf-8",
    )
    return sources_list, sources_dir


def _setup_env(tmp_path, plan, sources_list=None, sources_dir=None, extra_env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)

    for name, content in (
        ("apt-get", FAKE_APT_GET),
        ("sudo", FAKE_SUDO),
        ("sleep", FAKE_SLEEP),
    ):
        path = bin_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    if sources_list is None or sources_dir is None:
        sources_list, sources_dir = _write_ubuntu_2404_sources(tmp_path)

    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_APT_STATE": str(state_dir),
        "APT_SOURCES_LIST": str(sources_list),
        "APT_SOURCES_DIR": str(sources_dir),
    }
    if extra_env:
        env.update(extra_env)
    return env, state_dir, sources_list, sources_dir


def _read_calls(state_dir):
    log_file = state_dir / "calls.jsonl"
    if not log_file.exists():
        return []
    return [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _read_sleeps(state_dir):
    sleeps_file = state_dir / "sleeps.txt"
    if not sleeps_file.exists():
        return []
    return sleeps_file.read_text(encoding="utf-8").splitlines()


def _run_script(
    tmp_path,
    plan,
    *,
    args=("strace", "xvfb"),
    sources_list=None,
    sources_dir=None,
    extra_env=None,
):
    env, state_dir, s_list, s_dir = _setup_env(
        tmp_path,
        plan,
        sources_list=sources_list,
        sources_dir=sources_dir,
        extra_env=extra_env,
    )
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _read_calls(state_dir), _read_sleeps(state_dir), s_list, s_dir


def test_isolates_ubuntu_2404_sources_and_skips_microsoft_repo(tmp_path):
    result, calls, sleeps, _, sources_dir = _run_script(
        tmp_path,
        {
            "update": [{"rc": 0, "out": "Hit:1 http://azure.archive.ubuntu.com\n"}],
            "install": [{"rc": 0, "out": "Setting up strace\n"}],
        },
        args=("strace", "xvfb", "xauth", "x11-utils"),
    )

    assert result.returncode == 0
    assert sleeps == []
    assert [call["cmd"] for call in calls] == ["update", "install"]

    for call in calls:
        assert call["opts"]["Dir::Etc::sourcelist"] == "/dev/null"
        assert call["opts"]["APT::Get::List-Cleanup"] == "false"
        assert call["opts"]["Acquire::Retries"] == "5"
        assert call["opts"]["DPkg::Lock::Timeout"] == "60"
        assert call["sourceparts_files"] == ["ubuntu.sources"]
        assert call["debian_frontend"] == "noninteractive"
        if os.geteuid() != 0:
            assert call["via_sudo"] is True

    assert calls[1]["args"][-6:] == [
        "-y",
        "--",
        "strace",
        "xvfb",
        "xauth",
        "x11-utils",
    ]
    # Temporary sourceparts directory is removed and host repo files remain untouched.
    assert not Path(calls[0]["opts"]["Dir::Etc::sourceparts"]).exists()
    assert (sources_dir / "microsoft-prod.list").exists()


def test_isolates_legacy_sources_list_without_third_party_parts(tmp_path):
    apt_dir = tmp_path / "legacy_apt"
    sources_dir = apt_dir / "sources.list.d"
    sources_dir.mkdir(parents=True)
    sources_list = apt_dir / "sources.list"
    sources_list.write_text(
        "deb http://archive.ubuntu.com/ubuntu jammy main universe\n",
        encoding="utf-8",
    )
    (sources_dir / "microsoft-prod.list").write_text(
        "deb https://packages.microsoft.com/ubuntu/22.04/prod jammy main\n",
        encoding="utf-8",
    )

    result, calls, _, _, _ = _run_script(
        tmp_path,
        {},
        sources_list=sources_list,
        sources_dir=sources_dir,
    )

    assert result.returncode == 0
    assert len(calls) == 2
    assert calls[0]["opts"]["Dir::Etc::sourcelist"] == str(sources_list)
    assert calls[0]["sourceparts_files"] == []


def test_isolates_ubuntu_list_in_sources_dir(tmp_path):
    apt_dir = tmp_path / "cloud_apt"
    sources_dir = apt_dir / "sources.list.d"
    sources_dir.mkdir(parents=True)
    sources_list = apt_dir / "sources.list"
    sources_list.write_text(
        "# Sources are located in /etc/apt/sources.list.d\n",
        encoding="utf-8",
    )
    (sources_dir / "ubuntu.list").write_text(
        "deb http://archive.ubuntu.com/ubuntu jammy main universe\n",
        encoding="utf-8",
    )
    (sources_dir / "third-party.list").write_text(
        "deb https://example.invalid/repo stable main\n",
        encoding="utf-8",
    )

    result, calls, _, _, _ = _run_script(
        tmp_path,
        {},
        sources_list=sources_list,
        sources_dir=sources_dir,
    )

    assert result.returncode == 0
    assert calls[0]["opts"]["Dir::Etc::sourcelist"] == "/dev/null"
    assert calls[0]["sourceparts_files"] == ["ubuntu.list"]


def test_falls_back_to_default_sources_when_ubuntu_files_absent(tmp_path):
    apt_dir = tmp_path / "unknown_apt"
    sources_dir = apt_dir / "sources.list.d"
    sources_dir.mkdir(parents=True)
    sources_list = apt_dir / "sources.list"
    sources_list.write_text("# empty\n", encoding="utf-8")

    result, calls, _, _, _ = _run_script(
        tmp_path,
        {},
        sources_list=sources_list,
        sources_dir=sources_dir,
    )

    assert result.returncode == 0
    assert "using default APT sources" in result.stderr
    assert "Dir::Etc::sourcelist" not in calls[0]["opts"]
    assert "Dir::Etc::sourceparts" not in calls[0]["opts"]


def test_retries_transient_update_failure_with_capped_backoff(tmp_path):
    result, calls, sleeps, _, _ = _run_script(
        tmp_path,
        {
            "update": [
                {"rc": 100, "err": "E: Failed to fetch http://mirror 503\n"},
                {"rc": 100, "err": "E: Hash Sum mismatch\n"},
                {"rc": 0, "out": "Hit:1 http://azure.archive.ubuntu.com\n"},
            ],
            "install": [{"rc": 0, "out": "Installed\n"}],
        },
        extra_env={
            "APT_ATTEMPTS": "4",
            "APT_RETRY_DELAY": "3",
            "APT_RETRY_MAX_DELAY": "5",
        },
    )

    assert result.returncode == 0
    assert [call["cmd"] for call in calls] == ["update", "update", "update", "install"]
    assert sleeps == ["3", "5"]


def test_retries_transient_install_failure_with_fresh_update(tmp_path):
    result, calls, sleeps, _, _ = _run_script(
        tmp_path,
        {
            "update": [{"rc": 0, "out": "Updated\n"}],
            "install": [
                {"rc": 100, "err": "E: Failed to fetch ... 404 Not Found\n"},
                {"rc": 0, "out": "Installed\n"},
            ],
        },
        extra_env={"APT_ATTEMPTS": "3", "APT_RETRY_DELAY": "2"},
    )

    assert result.returncode == 0
    assert [call["cmd"] for call in calls] == [
        "update",
        "install",
        "update",
        "install",
    ]
    assert sleeps == ["2"]


@pytest.mark.parametrize(
    "error_msg",
    [
        "E: Unable to locate package nonexistent-pkg\n",
        "E: Package 'foo' has no installation candidate\n",
        "E: Unmet dependencies. Try 'apt --fix-broken install'.\n",
        "E: dpkg was interrupted, you must manually run 'dpkg --configure -a'\n",
        "E: Write error - write (28: No space left on device)\n",
    ],
)
def test_permanent_install_error_does_not_retry(tmp_path, error_msg):
    result, calls, sleeps, _, _ = _run_script(
        tmp_path,
        {
            "update": [{"rc": 0}],
            "install": [{"rc": 100, "err": error_msg}],
        },
        extra_env={"APT_ATTEMPTS": "5", "APT_RETRY_DELAY": "1"},
    )

    assert result.returncode == 100
    assert [call["cmd"] for call in calls] == ["update", "install"]
    assert sleeps == []


def test_out_of_space_during_update_does_not_retry(tmp_path):
    result, calls, sleeps, _, _ = _run_script(
        tmp_path,
        {
            "update": [
                {
                    "rc": 100,
                    "err": "E: Write error - write (28: No space left on device)\n",
                }
            ],
        },
        extra_env={"APT_ATTEMPTS": "5", "APT_RETRY_DELAY": "1"},
    )

    assert result.returncode == 100
    assert [call["cmd"] for call in calls] == ["update"]
    assert sleeps == []


def test_exhausted_retries_return_last_exit_code(tmp_path):
    result, calls, sleeps, _, _ = _run_script(
        tmp_path,
        {
            "update": [{"rc": 100, "err": "E: Temporary failure resolving mirror\n"}],
        },
        extra_env={"APT_ATTEMPTS": "3", "APT_RETRY_DELAY": "1"},
    )

    assert result.returncode == 100
    assert [call["cmd"] for call in calls] == ["update", "update", "update"]
    assert sleeps == ["1", "2"]


def test_sigterm_cleans_up_temp_sourceparts_dir(tmp_path):
    plan = {
        "update": [
            {
                "rc": 0,
                "touch_marker": "update_started",
                "sleep_seconds": 0.5,
            }
        ],
    }
    env, state_dir, _, _ = _setup_env(tmp_path, plan)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "strace"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    marker = state_dir / "update_started"
    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.exists(), "apt-get update did not start before timeout"

    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=5)

    calls = _read_calls(state_dir)
    assert len(calls) >= 1
    assert proc.returncode in (143, -signal.SIGTERM)
    assert not Path(calls[0]["opts"]["Dir::Etc::sourceparts"]).exists()


@pytest.mark.parametrize(
    ("args", "extra_env"),
    [
        ((), {}),
        (("",), {}),
        (("-y",), {}),
        (("bad;pkg",), {}),
        (("strace",), {"APT_ATTEMPTS": "0"}),
        (("strace",), {"APT_ATTEMPTS": "101"}),
        (("strace",), {"APT_ACQUIRE_RETRIES": "abc"}),
        (("strace",), {"APT_LOCK_TIMEOUT": "-1"}),
        (("strace",), {"APT_RETRY_DELAY": "08"}),
        (("strace",), {"APT_RETRY_MAX_DELAY": "3601"}),
    ],
)
def test_argument_and_env_validation(tmp_path, args, extra_env):
    result, calls, _, _, _ = _run_script(
        tmp_path,
        {},
        args=args,
        extra_env=extra_env,
    )

    assert result.returncode == 2
    assert calls == []


def test_workflow_uses_hardened_apt_install_script():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    unit_steps = workflow["jobs"]["unit_tests"]["steps"]
    unit_apt_steps = [
        step
        for step in unit_steps
        if ".github/workflows/scripts/install_apt_packages.sh" in step.get("run", "")
    ]
    assert len(unit_apt_steps) == 1
    assert "strace xvfb xauth x11-utils" in unit_apt_steps[0]["run"]

    module_steps = workflow["jobs"]["module_engines"]["steps"]
    module_apt_steps = [
        step
        for step in module_steps
        if ".github/workflows/scripts/install_apt_packages.sh" in step.get("run", "")
    ]
    assert len(module_apt_steps) == 1
    assert module_apt_steps[0]["env"] == {
        "MODULE_ENGINE_PACKAGE": "${{ matrix.package }}"
    }
    assert (
        '"$MODULE_ENGINE_PACKAGE" strace xvfb xauth x11-utils'
        in module_apt_steps[0]["run"]
    )

    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            assert "apt-get update" not in step.get("run", "")
