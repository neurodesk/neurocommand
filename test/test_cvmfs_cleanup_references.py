import subprocess
import sys

from cvmfs import reconcile_module_files
from test.support.paths import MODULE_RECONCILIATION_SCRIPT as SCRIPT

OLD = "freesurfer_8.2.0_20260818"
OTHER = "unused_1.0_20260101"


def container(root, name):
    path = root / "containers" / name
    path.mkdir(parents=True)
    (path / "commands.txt").write_text("recon-all\n")
    wrapper = path / "recon-all"
    wrapper.write_text("#!/bin/bash\necho original\n")
    wrapper.chmod(0o755)
    (path / (name + ".simg")).write_bytes(b"image")
    return path


def module(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_reference_inventory_exact_tokens_undated_and_aliases(tmp_path):
    names = [OLD, OTHER, "legacy_1.0"]
    for name in names:
        container(tmp_path, name)
    path = module(
        tmp_path,
        "containers/modules/tool/version",
        f'"{OLD}.simg" "legacy_1.0" "{OTHER}0" "prefix{OTHER}" "{OTHER}.backup"',
    )
    alias = tmp_path / "neurodesk-modules/custom/retired/old.lua"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(path)
    refs = reconcile_module_files.referenced_containers(tmp_path)
    assert refs == {name: (path, alias) for name in (OLD, "legacy_1.0")}
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo-root",
            str(tmp_path),
            "--referenced-containers",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [OLD, "legacy_1.0"]
