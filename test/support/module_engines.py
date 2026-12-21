"""Initialization commands for the module engines used by integration tests."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from test.support.shell import clean_env


def module_init(engine):
    if engine.startswith("lmod"):
        init = Path(os.environ.get("LMOD_INIT", "/usr/share/lmod/lmod/init/bash"))
        if not init.is_file():
            pytest.skip("Lmod is not installed")
        return f"source {shlex.quote(str(init))}"
    cmd = os.environ.get("MODULES_CMD") or shutil.which("modulecmd")
    if not cmd:
        for path in (
            "/usr/lib/x86_64-linux-gnu/modulecmd.tcl",
            "/usr/share/modules/libexec/modulecmd.tcl",
        ):
            if Path(path).is_file():
                cmd = path
                break
    if not cmd:
        pytest.skip("Environment Modules is not installed; set MODULES_CMD")
    launcher = f"tclsh {shlex.quote(cmd)}" if cmd.endswith(".tcl") else shlex.quote(cmd)
    return f'eval "$({launcher} bash autoinit)"'


def lmod_major_version(init=None):
    init = init or module_init("lmod")
    probe = subprocess.run(
        ["bash", "-c", init + '; echo "$LMOD_VERSION"'],
        env=clean_env(),
        capture_output=True,
        text=True,
    )
    version = probe.stdout.strip().split(".")
    if version and version[0].isdigit():
        return int(version[0])
    return None
