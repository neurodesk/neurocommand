import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "workflows" / "scripts" / "pull_ghcr_image.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "test-neurocommand.yml"
IMAGE = (
    "ghcr.io/neurodesk/neurocommand-cli"
    "@sha256:289d50126e10887f1ad633c4228e9101130754692593de840f47e5c59d341697"
)

FAKE_DOCKER = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys
import time

state_dir = pathlib.Path(os.environ["FAKE_DOCKER_STATE"])
log_file = state_dir / "calls.jsonl"
plan_file = state_dir / "plan.json"
plan = json.loads(plan_file.read_text())

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
stdin_text = sys.stdin.read() if cmd == "login" else ""
docker_config = os.environ.get("DOCKER_CONFIG", "")
config_json = pathlib.Path(docker_config) / "config.json" if docker_config else None
config_before = (
    json.loads(config_json.read_text(encoding="utf-8"))
    if config_json and config_json.exists()
    else None
)
has_auth = bool(config_before and config_before.get("auths"))

counter_file = state_dir / f"count_{cmd}.txt"
count = int(counter_file.read_text()) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count))

entry = {
    "cmd": cmd,
    "args": sys.argv[1:],
    "stdin": stdin_text,
    "docker_config": docker_config,
    "docker_auth_config": os.environ.get("DOCKER_AUTH_CONFIG"),
    "config_before": config_before,
    "has_auth_before": has_auth,
    "attempt": count,
}
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

outcomes = plan.get(cmd, [{"rc": 0, "out": "OK\\n"}])
outcome = outcomes[min(count - 1, len(outcomes) - 1)]

if outcome.get("write_config") and config_json is not None:
    data = dict(config_before or {})
    auths = dict(data.get("auths") or {})
    auths["ghcr.io"] = {"auth": "dGVzdA=="}
    data["auths"] = auths
    config_json.write_text(json.dumps(data), encoding="utf-8")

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

FAKE_SLEEP = """#!/usr/bin/env bash
echo "$1" >> "${FAKE_DOCKER_STATE}/sleeps.txt"
"""


def _setup_env(tmp_path, plan, extra_env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(FAKE_DOCKER, encoding="utf-8")
    docker_bin.chmod(0o755)

    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(FAKE_SLEEP, encoding="utf-8")
    sleep_bin.chmod(0o755)

    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    caller_config = tmp_path / "caller-docker-config"
    caller_config.mkdir(exist_ok=True)
    caller_config_file = caller_config / "config.json"
    caller_config_file.write_text('{"auths": {"existing": {}}}', encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "FAKE_DOCKER_STATE": str(state_dir),
            "DOCKER_CONFIG": str(caller_config),
            "DOCKER_AUTH_CONFIG": '{"auths":{"ghcr.io":{"auth":"ambient"}}}',
            "GHCR_USERNAME": "neurodesk",
            "GHCR_TOKEN": "ghs_test_secret_token",
            "DOCKER_RETRY_DELAY": "0",
            "DOCKER_LOGIN_ATTEMPTS": "4",
            "DOCKER_PULL_ATTEMPTS": "4",
        }
    )
    if extra_env:
        for key, value in extra_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env, state_dir, caller_config_file


def _read_calls(state_dir):
    log_file = state_dir / "calls.jsonl"
    if not log_file.exists():
        return []
    return [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_script(tmp_path, plan, extra_env=None, image=IMAGE, args=None):
    env, state_dir, caller_config_file = _setup_env(tmp_path, plan, extra_env)
    cmd = ["bash", str(SCRIPT)]
    if args is not None:
        cmd.extend(args)
    else:
        cmd.append(image)

    result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)

    calls = _read_calls(state_dir)
    sleeps_file = state_dir / "sleeps.txt"
    sleeps = (
        [
            int(line)
            for line in sleeps_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if sleeps_file.exists()
        else []
    )
    return result, calls, sleeps, caller_config_file


def test_happy_path_isolates_and_cleans_docker_config(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [{"rc": 0, "out": f"Status: Downloaded newer image for {IMAGE}\n"}],
    }
    result, calls, sleeps, caller_config_file = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert sleeps == []
    assert [c["cmd"] for c in calls] == ["login", "pull"]
    assert calls[0]["args"] == [
        "login",
        "ghcr.io",
        "--username",
        "neurodesk",
        "--password-stdin",
    ]
    assert calls[0]["stdin"] == "ghs_test_secret_token\n"
    assert calls[0]["docker_auth_config"] is None
    assert calls[0]["config_before"] == {
        "auths": {},
        "credHelpers": {"ghcr.io": ""},
    }
    assert calls[1]["args"] == ["pull", IMAGE]
    assert calls[1]["has_auth_before"] is True
    assert calls[1]["docker_auth_config"] is None

    temp_config = Path(calls[0]["docker_config"])
    assert temp_config != caller_config_file.parent
    assert calls[1]["docker_config"] == str(temp_config)
    assert not temp_config.exists()
    existing_cfg = caller_config_file.read_text(encoding="utf-8")
    assert existing_cfg == '{"auths": {"existing": {}}}'


def test_retries_transient_ghcr_eof_during_login(tmp_path):
    eof_error = 'Error response from daemon: Get "https://ghcr.io/v2/": EOF\n'
    plan = {
        "login": [
            {"rc": 1, "err": eof_error},
            {"rc": 1, "err": eof_error},
            {"rc": 0, "out": "Login Succeeded\n", "write_config": True},
        ],
        "pull": [{"rc": 0, "out": "Pulled\n"}],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "login", "login", "pull"]
    assert calls[-1]["has_auth_before"] is True
    assert "retrying" in result.stderr.lower()


def test_exponential_backoff_respects_max_delay(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 1, "err": "unexpected EOF\n"},
            {"rc": 1, "err": "unexpected EOF\n"},
            {"rc": 1, "err": "unexpected EOF\n"},
            {"rc": 1, "err": "unexpected EOF\n"},
            {"rc": 0, "out": "Pulled\n"},
        ],
    }
    result, calls, sleeps, _ = _run_script(
        tmp_path,
        plan,
        extra_env={
            "DOCKER_PULL_ATTEMPTS": "5",
            "DOCKER_RETRY_DELAY": "2",
            "DOCKER_RETRY_MAX_DELAY": "10",
        },
    )

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == [
        "login",
        "pull",
        "pull",
        "pull",
        "pull",
        "pull",
    ]
    assert sleeps == [2, 4, 8, 10]


def test_zero_max_delay_still_enforces_hard_ceiling(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [{"rc": 1, "err": "unexpected EOF\n"}],
    }
    result, calls, sleeps, _ = _run_script(
        tmp_path,
        plan,
        extra_env={
            "DOCKER_PULL_ATTEMPTS": "15",
            "DOCKER_RETRY_DELAY": "2",
            "DOCKER_RETRY_MAX_DELAY": "0",
        },
    )

    assert result.returncode == 1
    assert len(calls) == 16
    assert sleeps == [
        2,
        4,
        8,
        16,
        32,
        64,
        128,
        256,
        512,
        1024,
        2048,
        3600,
        3600,
        3600,
    ]


def test_retries_transient_error_during_pull(tmp_path):
    err_503 = "received unexpected HTTP status: 503 Service Unavailable\n"
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 1, "err": err_503},
            {"rc": 1, "err": "unexpected EOF\n"},
            {"rc": 0, "out": "Pulled\n"},
        ],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "pull", "pull", "pull"]


def test_exhausted_transient_pull_retries_propagate_exit_code_and_clean_up(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 7, "err": "unexpected EOF\n"},
            {"rc": 7, "err": "unexpected EOF\n"},
            {"rc": 7, "err": "unexpected EOF\n"},
        ],
    }
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={"DOCKER_PULL_ATTEMPTS": "3"},
    )

    assert result.returncode == 7
    assert [c["cmd"] for c in calls] == ["login", "pull", "pull", "pull"]
    assert not Path(calls[0]["docker_config"]).exists()


def test_login_exhausted_clears_credentials_and_falls_back_to_anonymous_pull(tmp_path):
    eof_error = 'Error response from daemon: Get "https://ghcr.io/v2/": EOF\n'
    plan = {
        "login": [
            {"rc": 1, "err": eof_error, "write_config": True},
            {"rc": 1, "err": eof_error, "write_config": True},
            {"rc": 1, "err": eof_error, "write_config": True},
        ],
        "pull": [{"rc": 0, "out": "Pulled anonymously\n"}],
    }
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={"DOCKER_LOGIN_ATTEMPTS": "3", "GITHUB_ACTIONS": "true"},
    )

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "login", "login", "pull"]
    assert calls[-1]["has_auth_before"] is False
    assert calls[-1]["config_before"] == {
        "auths": {},
        "credHelpers": {"ghcr.io": ""},
    }
    assert "::warning::" in result.stdout


def test_non_retryable_login_auth_error_skips_retries_and_falls_back(tmp_path):
    unauth_err = 'Error response from daemon: Get "https://ghcr.io/v2/": unauthorized\n'
    plan = {
        "login": [{"rc": 1, "err": unauth_err}],
        "pull": [{"rc": 0, "out": "Pulled anonymously\n"}],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "pull"]
    assert calls[1]["has_auth_before"] is False


def test_login_failure_is_fatal_when_anonymous_fallback_disabled(tmp_path):
    plan = {
        "login": [{"rc": 1, "err": "Get https://ghcr.io/v2/: EOF\n"}],
        "pull": [{"rc": 0, "out": "Should not run\n"}],
    }
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={
            "DOCKER_LOGIN_ATTEMPTS": "2",
            "GHCR_ALLOW_ANONYMOUS_FALLBACK": "0",
        },
    )

    assert result.returncode == 1
    assert [c["cmd"] for c in calls] == ["login", "login"]
    assert not Path(calls[0]["docker_config"]).exists()


def test_authenticated_pull_denied_clears_credentials_and_retries_anonymously(tmp_path):
    denied_err = (
        'Error response from daemon: Head "https://ghcr.io/v2/neurodesk/'
        'neurocommand-cli/manifests/sha256:abc": denied\n'
    )
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 1, "err": denied_err},
            {"rc": 0, "out": "Pulled anonymously\n"},
        ],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "pull", "pull"]
    assert calls[1]["has_auth_before"] is True
    assert calls[2]["has_auth_before"] is False
    assert calls[2]["config_before"] == {
        "auths": {},
        "credHelpers": {"ghcr.io": ""},
    }


def test_authenticated_and_anonymous_pull_both_denied_fail_fast(tmp_path):
    denied_err = (
        'Error response from daemon: Head "https://ghcr.io/v2/org/private/'
        'manifests/latest": denied\n'
    )
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 1, "err": denied_err},
            {"rc": 1, "err": denied_err},
        ],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 1
    assert [c["cmd"] for c in calls] == ["login", "pull", "pull"]
    assert calls[1]["has_auth_before"] is True
    assert calls[2]["has_auth_before"] is False
    assert not Path(calls[0]["docker_config"]).exists()


def test_anonymous_pull_access_denied_fails_fast(tmp_path):
    denied_err = (
        "Error response from daemon: pull access denied for ghcr.io/org/private, "
        "repository does not exist or may require 'docker login'\n"
    )
    plan = {"pull": [{"rc": 1, "err": denied_err}]}
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={"GHCR_USERNAME": "", "GHCR_TOKEN": ""},
    )

    assert result.returncode == 1
    assert [c["cmd"] for c in calls] == ["pull"]


@pytest.mark.parametrize(
    "error_text",
    [
        "Error response from daemon: manifest unknown\n",
        "invalid reference format\n",
        "write /var/lib/docker/tmp: no space left on device\n",
    ],
)
def test_permanent_pull_errors_do_not_retry(tmp_path, error_text):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [{"rc": 1, "err": error_text}],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 1
    assert [c["cmd"] for c in calls] == ["login", "pull"]
    assert not Path(calls[0]["docker_config"]).exists()


def test_daemon_unreachable_aborts_immediately_without_fallback(tmp_path):
    daemon_err = (
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?\n"
    )
    plan = {
        "login": [{"rc": 1, "err": daemon_err}],
        "pull": [{"rc": 0, "out": "Should not run\n"}],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 1
    assert [c["cmd"] for c in calls] == ["login"]


def test_local_permission_denied_is_not_misclassified_as_auth_error(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {"rc": 1, "err": "open /tmp/cache: permission denied\n"},
            {"rc": 0, "out": "Pulled after retry\n"},
        ],
    }
    result, calls, _, _ = _run_script(tmp_path, plan)

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["login", "pull", "pull"]
    # Retried while keeping credentials (not treated as registry auth denial).
    assert calls[1]["has_auth_before"] is True
    assert calls[2]["has_auth_before"] is True


def test_missing_credentials_pulls_anonymously(tmp_path):
    plan = {"pull": [{"rc": 0, "out": "Pulled\n"}]}
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={"GHCR_USERNAME": "", "GHCR_TOKEN": ""},
    )

    assert result.returncode == 0, result.stderr
    assert [c["cmd"] for c in calls] == ["pull"]
    assert calls[0]["has_auth_before"] is False


def test_missing_credentials_fails_when_anonymous_fallback_disabled(tmp_path):
    plan = {"pull": [{"rc": 0, "out": "Should not run\n"}]}
    result, calls, _, _ = _run_script(
        tmp_path,
        plan,
        extra_env={
            "GHCR_USERNAME": "neurodesk",
            "GHCR_TOKEN": "",
            "GHCR_ALLOW_ANONYMOUS_FALLBACK": "0",
        },
    )

    assert result.returncode == 1
    assert calls == []


def test_sigterm_after_login_cleans_up_temp_docker_config(tmp_path):
    plan = {
        "login": [{"rc": 0, "out": "Login Succeeded\n", "write_config": True}],
        "pull": [
            {
                "rc": 0,
                "touch_marker": "pull_started",
                "sleep_seconds": 0.2,
                "out": "Pulled\n",
            }
        ],
    }
    env, state_dir, _ = _setup_env(tmp_path, plan)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), IMAGE],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    marker = state_dir / "pull_started"
    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.exists(), "pull did not start before timeout"

    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=5)

    calls = _read_calls(state_dir)
    assert len(calls) >= 2
    assert proc.returncode in (143, -signal.SIGTERM)
    assert not Path(calls[0]["docker_config"]).exists()


@pytest.mark.parametrize(
    ("args", "extra_env"),
    [
        ([], {}),
        ([""], {}),
        ([IMAGE], {"DOCKER_LOGIN_ATTEMPTS": "0"}),
        ([IMAGE], {"DOCKER_LOGIN_ATTEMPTS": "08"}),
        ([IMAGE], {"DOCKER_LOGIN_ATTEMPTS": "101"}),
        ([IMAGE], {"DOCKER_LOGIN_ATTEMPTS": "99999999999999999999999999999"}),
        ([IMAGE], {"DOCKER_PULL_ATTEMPTS": "abc"}),
        ([IMAGE], {"DOCKER_RETRY_DELAY": "-1"}),
        ([IMAGE], {"DOCKER_RETRY_DELAY": "08"}),
        ([IMAGE], {"DOCKER_RETRY_DELAY": "3601"}),
        ([IMAGE], {"DOCKER_RETRY_MAX_DELAY": "bad"}),
        ([IMAGE], {"DOCKER_RETRY_MAX_DELAY": "09"}),
        ([IMAGE], {"GHCR_ALLOW_ANONYMOUS_FALLBACK": "2"}),
        ([IMAGE], {"GHCR_REGISTRY": ""}),
        ([IMAGE], {"GHCR_REGISTRY": 'ghcr.io"bad'}),
    ],
)
def test_argument_and_env_validation(tmp_path, args, extra_env):
    result, calls, _, _ = _run_script(tmp_path, {}, extra_env=extra_env, args=args)

    assert result.returncode == 2
    assert calls == []


def test_workflow_uses_hardened_ghcr_pull_script():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["test_neurocommand"]["steps"]
    assert all("docker/login-action" not in step.get("uses", "") for step in steps)

    pull_steps = [
        step
        for step in steps
        if ".github/workflows/scripts/pull_ghcr_image.sh" in step.get("run", "")
    ]
    assert len(pull_steps) == 1
    pull_step = pull_steps[0]
    assert pull_step["env"] == {
        "GHCR_USERNAME": "${{ github.repository_owner }}",
        "GHCR_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
    }
    assert '"$NEUROCOMMAND_IMAGE"' in pull_step["run"]
