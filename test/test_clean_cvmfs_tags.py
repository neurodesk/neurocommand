import os
from pathlib import Path
import subprocess
import time

import pytest

from test.support.shell import clean_env, write_executable

ROOT = Path(__file__).resolve().parents[1]
REPO = "neurodesk.ardc.edu.au"
OLD = int(time.time()) - 60 * 86400
NEW = int(time.time()) - 86400
TAGS = f"""\
Name Hash Timestamp Revision Description
trunk aaa {OLD} 9 current HEAD
trunk-previous aaa {OLD} 8 default undo target
generic-2026-01-01 aaa {OLD} 7
old-release aaa {OLD} 6 rollback point
old-format aaa stable {OLD} 5 rollback point
new-release aaa {NEW} 4 rollback point
"""


@pytest.fixture
def clean(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    (tmp_path / "tags").write_text(TAGS)
    calls = tmp_path / "calls"
    write_executable(binary / "sudo", '#!/bin/bash\nexec "$@"\n')
    # Like the real command, ask for confirmation on stdin unless given -f.
    write_executable(
        binary / "cvmfs_server",
        """#!/bin/bash
[[ -z "${FAIL_LIST:-}" ]] || exit 4
if [[ "$1 $2" == "tag -l" ]]; then cat "$TAGS"; exit 0; fi
echo "$*" >> "$CALLS"
[[ " $* " == *" -f "* ]] || { read -r reply; [[ "$reply" == y ]] || exit 1; }
[[ -z "${FAIL_REMOVE:-}" || "$*" != *"$FAIL_REMOVE"* ]]
""",
    )

    def run(*args, **overrides):
        result = subprocess.run(
            ["bash", str(ROOT / "cvmfs/clean_cvmfs_tags.sh"), *args],
            env=clean_env(
                PATH=f"{binary}:{os.environ['PATH']}",
                TAGS=str(tmp_path / "tags"),
                CALLS=str(calls),
                **overrides,
            ),
            capture_output=True,
            text=True,
        )
        return result, calls.read_text().splitlines() if calls.exists() else []

    return run


def matches(result):
    return [
        line.split("'")[1]
        for line in result.stdout.splitlines()
        if line.startswith("[MATCH]")
    ]


def test_default_is_a_dry_run(clean):
    result, removals = clean()

    assert result.returncode == 0, result.stderr
    assert matches(result) == ["old-release", "old-format"]
    assert removals == []
    assert "dry run" in result.stdout


def test_delete_removes_only_old_custom_tags(clean):
    result, removals = clean("--delete")

    assert result.returncode == 0, result.stderr
    assert removals == [
        f"tag -f -r old-release {REPO}",
        f"tag -f -r old-format {REPO}",
    ]
    assert "dry run" not in result.stdout


def test_failed_removal_continues_and_is_reported(clean):
    result, removals = clean("--delete", FAIL_REMOVE="old-release")

    assert result.returncode == 1
    assert len(removals) == 2


def test_unknown_argument_changes_nothing(clean):
    result, removals = clean("--delete", "--force")

    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert removals == []


def test_failed_tag_listing_is_reported(clean):
    result, removals = clean("--delete", FAIL_LIST="1")

    assert result.returncode == 1
    assert removals == []
