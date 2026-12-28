from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import time

import pytest

from cvmfs import check_lmod_cache, lmod_cache
from test.support.module_engines import lmod_major_version, module_init

ROOT = Path(__file__).resolve().parents[1]
ENV_SCRIPT = ROOT / "docker" / "environment_variables.sh"


def _make_sample_repo(root: Path) -> Path:
    modules = root / "neurodesk-modules"
    cat_a = modules / "functional_imaging" / "demo"
    cat_b = modules / "structural_imaging" / "demo"
    empty_cat = modules / "connectomics"
    cat_a.mkdir(parents=True)
    cat_b.mkdir(parents=True)
    empty_cat.mkdir(parents=True)
    lua_mod = '-- -*- lua -*-\nwhatis("demo/1.0")\nhelp("demo help")\n'
    tcl_mod = '#%Module1.0\nmodule-whatis "legacy/0.9"\n'
    (cat_a / "1.0.lua").write_text(lua_mod, encoding="utf-8")
    (cat_b / "1.0.lua").write_text(lua_mod, encoding="utf-8")
    legacy_dir = modules / "functional_imaging" / "legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "0.9").write_text(tcl_mod, encoding="utf-8")
    return root


def _sample_families() -> tuple[lmod_cache.CacheFamily, ...]:
    _, families = lmod_cache.load_families()
    return families


def test_load_families_validates_checked_in_manifest():
    cache_dir_name, families = lmod_cache.load_families()
    assert cache_dir_name == "lmod-cache"
    names = [fam.name for fam in families]
    assert names == ["lmod-6.6", "lmod-8.6.19", "lmod-8.7.60"]
    for fam in families:
        assert fam.filename == f"{fam.table}.lua"


def test_tree_fingerprint_stability_and_sensitivity(tmp_path):
    repo = _make_sample_repo(tmp_path)
    modules = repo / "neurodesk-modules"
    canonical = PurePosixPath("/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules")

    fp1, mp1 = lmod_cache.compute_tree_fingerprint(modules, canonical)
    fp2, mp2 = lmod_cache.compute_tree_fingerprint(modules, canonical)
    assert fp1 == fp2
    assert mp1 == mp2
    assert str(canonical / "connectomics") in mp1

    # Adding an empty category changes both modulepath and fingerprint.
    (modules / "tractography").mkdir()
    fp3, mp3 = lmod_cache.compute_tree_fingerprint(modules, canonical)
    assert fp3 != fp1
    assert str(canonical / "tractography") in mp3

    # Editing module content changes fingerprint.
    (modules / "functional_imaging" / "demo" / "1.0.lua").write_text(
        '-- -*- lua -*-\nwhatis("demo/1.0 edited")\n', encoding="utf-8"
    )
    fp4, _ = lmod_cache.compute_tree_fingerprint(modules, canonical)
    assert fp4 != fp3


def test_render_lmodrc_checks_versions_and_files():
    families = _sample_families()
    rc = lmod_cache.render_lmodrc("/cvmfs/neurodesk.ardc.edu.au/lmod-cache", families)
    assert 'pcall(require, "Version")' in rc
    assert "scDescriptT = {}" in rc
    assert '"lmod-6.6", "moduleT.lua"' in rc
    assert '"lmod-8.6.19", "spiderT.lua"' in rc
    assert '"lmod-8.7.60", "spiderT.lua"' in rc
    assert 'io.open(cache_fn, "r")' in rc


def test_check_and_invalidate_lifecycle_with_mock_builder(tmp_path, monkeypatch):
    repo = _make_sample_repo(tmp_path / "repo")
    failure_dir = tmp_path / "failures"
    families = _sample_families()

    def fake_build(family, **_kwargs):
        return lmod_cache.FamilyBuildResult(
            family=family,
            cache_bytes=f"-- fake {family.name}\n{family.table} = {{}}\n".encode(),
            mtime=int(time.time()),
            error=None,
        )

    monkeypatch.setattr(lmod_cache, "build_family_cache", fake_build)

    # Initial check reports stale (exit 1).
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--check"])
        == lmod_cache.EXIT_CHANGED
    )

    # Build succeeds and writes all families + manifest + lmodrc.lua.
    rc = lmod_cache.main(
        [
            "--repo-root",
            str(repo),
            "--failure-state-dir",
            str(failure_dir),
        ]
    )
    assert rc == lmod_cache.EXIT_OK
    cache_dir = repo / "lmod-cache"
    assert (cache_dir / "lmodrc.lua").is_file()
    assert (cache_dir / "manifest.json").is_file()
    for fam in families:
        cache_file = cache_dir / fam.name / fam.filename
        ts_file = cache_dir / fam.name / "system.txt"
        assert cache_file.is_file()
        assert ts_file.is_file()
        assert ts_file.stat().st_size == 0
        assert cache_file.stat().st_mtime >= ts_file.stat().st_mtime

    # Subsequent --check returns 0 without invoking builder.
    monkeypatch.setattr(
        lmod_cache,
        "build_family_cache",
        lambda *_a, **_kw: pytest.fail("builder must not run during --check"),
    )
    assert lmod_cache.main(["--repo-root", str(repo), "--check"]) == lmod_cache.EXIT_OK

    # Stray compiled .luac file triggers drift.
    stray = cache_dir / "lmod-6.6" / "moduleT.luac_5.2"
    stray.write_bytes(b"stale bytecode")
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--check"])
        == lmod_cache.EXIT_CHANGED
    )
    stray.unlink()
    assert lmod_cache.main(["--repo-root", str(repo), "--check"]) == lmod_cache.EXIT_OK

    # Newer system.txt mtime triggers drift.
    ts_66 = cache_dir / "lmod-6.6" / "system.txt"
    future = time.time() + 120
    os.utime(ts_66, (future, future))
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--check"])
        == lmod_cache.EXIT_CHANGED
    )

    # --invalidate removes cache files and marks all families invalidated.
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--invalidate"])
        == lmod_cache.EXIT_OK
    )
    manifest = json.loads((cache_dir / "manifest.json").read_text(encoding="utf-8"))
    for fam in families:
        assert not (cache_dir / fam.name / fam.filename).exists()
        assert manifest["families"][fam.name]["state"] == "invalidated"


def test_tree_drift_failure_invalidates_and_backs_off(tmp_path, monkeypatch):
    repo = _make_sample_repo(tmp_path / "repo")
    failure_dir = tmp_path / "failures"

    monkeypatch.setattr(
        lmod_cache,
        "build_family_cache",
        lambda family, **_kw: lmod_cache.FamilyBuildResult(
            family=family,
            cache_bytes=f"{family.table} = {{}}\n".encode(),
            mtime=int(time.time()),
            error=None,
        ),
    )
    assert (
        lmod_cache.main(
            ["--repo-root", str(repo), "--failure-state-dir", str(failure_dir)]
        )
        == lmod_cache.EXIT_OK
    )

    # Mutate module tree, then simulate builder failure.
    (repo / "neurodesk-modules" / "functional_imaging" / "demo" / "2.0.lua").write_text(
        'whatis("demo/2.0")\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        lmod_cache,
        "build_family_cache",
        lambda family, **_kw: lmod_cache.FamilyBuildResult(
            family=family,
            cache_bytes=None,
            mtime=None,
            error="simulated pull outage",
        ),
    )
    rc = lmod_cache.main(
        ["--repo-root", str(repo), "--failure-state-dir", str(failure_dir)]
    )
    assert rc == lmod_cache.EXIT_BACKOFF
    # Stale cache files MUST be removed so Lmod does not trust outdated data forever.
    for fam in _sample_families():
        assert not (repo / "lmod-cache" / fam.name / fam.filename).exists()

    # Subsequent --check sees backoff (exit 4) until retry window expires or tree changes.
    assert (
        lmod_cache.main(
            [
                "--repo-root",
                str(repo),
                "--failure-state-dir",
                str(failure_dir),
                "--check",
            ]
        )
        == lmod_cache.EXIT_BACKOFF
    )

    # Another tree change breaks backoff immediately (exit 1).
    (repo / "neurodesk-modules" / "functional_imaging" / "demo" / "3.0.lua").write_text(
        'whatis("demo/3.0")\n', encoding="utf-8"
    )
    assert (
        lmod_cache.main(
            [
                "--repo-root",
                str(repo),
                "--failure-state-dir",
                str(failure_dir),
                "--check",
            ]
        )
        == lmod_cache.EXIT_CHANGED
    )


def test_refuses_symlink_cache_dir(tmp_path):
    repo = _make_sample_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "lmod-cache").symlink_to(outside)
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--check"]) == lmod_cache.EXIT_FATAL
    )
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--invalidate"])
        == lmod_cache.EXIT_FATAL
    )


def test_host_lmod_end_to_end_system_cache_hit_and_trust(tmp_path):
    module_init("lmod")
    lmod_init = Path(os.environ.get("LMOD_INIT", "/usr/share/lmod/lmod/init/bash"))
    host_ver = lmod_cache._probe_host_lmod_version()
    known_versions = {fam.lmod_version for fam in _sample_families()}
    if host_ver not in known_versions:
        pytest.skip(f"Host Lmod {host_ver!r} not in configured builder families")

    repo = _make_sample_repo(tmp_path / "repo")
    rc = lmod_cache.main(
        [
            "--repo-root",
            str(repo),
            "--builder",
            "host",
        ]
    )
    assert rc == lmod_cache.EXIT_OK

    lmodrc = repo / "lmod-cache" / "lmodrc.lua"
    modules_root = repo / "neurodesk-modules"
    summary = check_lmod_cache.check_system_cache(
        modules_root,
        system_cache_rc=lmodrc,
        lmod_init=lmod_init,
        expect_lmod_major=lmod_major_version(),
        verify_parity=True,
    )
    assert summary["mode"] == "system-cache"
    assert summary["modulepath_entries"] == 3

    # Trust proof: adding a new module AFTER cache generation must NOT appear
    # in cached `module spider` (proving Lmod truly read the system cache).
    late_mod = modules_root / "functional_imaging" / "lateadded" / "9.9.lua"
    late_mod.parent.mkdir(parents=True)
    late_mod.write_text('whatis("lateadded/9.9")\n', encoding="utf-8")

    home = tmp_path / "trust-home"
    xdg = tmp_path / "trust-xdg"
    home.mkdir()
    mpath = ":".join(str(p) for p in sorted(modules_root.iterdir()) if p.is_dir())
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CACHE_HOME": str(xdg),
        "MODULEPATH": mpath,
        "LMOD_RC": str(lmodrc),
        "LMOD_PAGER": "none",
        "LMOD_SHORT_TIME": "0",
    }
    _, _, spider_stderr = check_lmod_cache._run_lmod(lmod_init, "spider", env, 60)
    assert "lateadded" not in spider_stderr
    assert not check_lmod_cache._find_user_caches(
        [home / ".lmod.d" / ".cache", xdg / "lmod"]
    )

    # Trailing slash MODULEPATH must still hit the cache without writing a user cache.
    env_slash = dict(env)
    env_slash["MODULEPATH"] = ":".join(f"{p}/" for p in mpath.split(":"))
    check_lmod_cache._run_lmod(lmod_init, "--terse avail", env_slash, 60)
    assert not check_lmod_cache._find_user_caches(
        [home / ".lmod.d" / ".cache", xdg / "lmod"]
    )


def _run_env_script(
    tmp_path: Path, *, with_cvmfs: bool, with_rc: bool, extra_env: dict[str, str]
):
    patched = ENV_SCRIPT.read_text(encoding="utf-8").replace(
        "/cvmfs/neurodesk.ardc.edu.au", str(tmp_path / "cvmfs")
    )
    script = tmp_path / "env.sh"
    script.write_text(patched, encoding="utf-8")
    if with_cvmfs:
        (tmp_path / "cvmfs" / "neurodesk-modules" / "functional_imaging").mkdir(
            parents=True, exist_ok=True
        )
    if with_rc:
        rc_path = tmp_path / "cvmfs" / "lmod-cache" / "lmodrc.lua"
        rc_path.parent.mkdir(parents=True, exist_ok=True)
        rc_path.write_text("scDescriptT = {}\n", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "USER": "tester",
        "NEURODESKTOP_LOCAL_CONTAINERS": str(tmp_path / "local"),
        **extra_env,
    }
    res = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{script}" && printf "LMOD_RC=%s\\nMODULEPATH=%s\\nCVMFS_DISABLE=%s\\n" '
            '"${LMOD_RC:-}" "${MODULEPATH:-}" "${CVMFS_DISABLE:-}"',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)


def test_environment_variables_lmod_rc_wiring(tmp_path):
    rc_file = str(tmp_path / "cvmfs" / "lmod-cache" / "lmodrc.lua")

    # Unset LMOD_RC -> exports managed RC on any Lmod version.
    out = _run_env_script(tmp_path, with_cvmfs=True, with_rc=True, extra_env={})
    assert out["LMOD_RC"] == rc_file
    assert out["CVMFS_DISABLE"] == "false"

    # Pre-set LMOD_RC on Lmod 8.x -> appended with colon.
    out8 = _run_env_script(
        tmp_path,
        with_cvmfs=True,
        with_rc=True,
        extra_env={"LMOD_RC": "/etc/site-lmodrc.lua", "LMOD_VERSION": "8.6.19"},
    )
    assert out8["LMOD_RC"] == f"/etc/site-lmodrc.lua:{rc_file}"

    # Pre-set LMOD_RC on Lmod 6.6 -> preserved (Lmod 6 reads a single filename).
    out6 = _run_env_script(
        tmp_path,
        with_cvmfs=True,
        with_rc=True,
        extra_env={"LMOD_RC": "/etc/site-lmodrc.lua", "LMOD_VERSION": "6.6"},
    )
    assert out6["LMOD_RC"] == "/etc/site-lmodrc.lua"

    # Opt-out flag removes only Neurodesk's entry.
    optout = _run_env_script(
        tmp_path,
        with_cvmfs=True,
        with_rc=True,
        extra_env={
            "LMOD_RC": f"/etc/site-lmodrc.lua:{rc_file}",
            "NEURODESK_LMOD_SYSTEM_CACHE": "0",
        },
    )
    assert optout["LMOD_RC"] == "/etc/site-lmodrc.lua"

    # CVMFS unavailable removes Neurodesk's entry cleanly.
    offline_root = tmp_path / "offline"
    offline_root.mkdir()
    offline = _run_env_script(
        offline_root,
        with_cvmfs=False,
        with_rc=False,
        extra_env={
            "LMOD_RC": str(offline_root / "cvmfs" / "lmod-cache" / "lmodrc.lua"),
        },
    )
    assert offline["LMOD_RC"] == ""
    assert offline["CVMFS_DISABLE"] == "true"


def test_environment_variables_is_valid_posix_sh(tmp_path):
    """Ensure /etc/profile.d/neurodesk.sh never breaks `sh -l` (dash)."""
    sh_bin = "/bin/dash" if Path("/bin/dash").is_file() else "/bin/sh"
    syntax = subprocess.run(
        [sh_bin, "-n", str(ENV_SCRIPT)], capture_output=True, text=True
    )
    assert syntax.returncode == 0, syntax.stderr

    patched = ENV_SCRIPT.read_text(encoding="utf-8").replace(
        "/cvmfs/neurodesk.ardc.edu.au", str(tmp_path / "cvmfs")
    )
    script = tmp_path / "env.sh"
    script.write_text(patched, encoding="utf-8")
    (tmp_path / "cvmfs" / "neurodesk-modules" / "functional_imaging").mkdir(
        parents=True
    )
    rc_path = tmp_path / "cvmfs" / "lmod-cache" / "lmodrc.lua"
    rc_path.parent.mkdir(parents=True)
    rc_path.write_text("scDescriptT = {}\n", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "USER": "tester",
        "NEURODESKTOP_LOCAL_CONTAINERS": str(tmp_path / "local"),
    }
    res = subprocess.run(
        [
            sh_bin,
            "-c",
            f'. "{script}" && printf "LMOD_RC=%s\\nMODULEPATH=%s\\n" "${{LMOD_RC:-}}" "${{MODULEPATH:-}}"',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    values = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    assert values["LMOD_RC"] == str(rc_path)
    assert (
        str(tmp_path / "cvmfs" / "neurodesk-modules" / "functional_imaging")
        in values["MODULEPATH"]
    )


def test_apptainer_rejects_unpinned_image_digest(tmp_path):
    repo = _make_sample_repo(tmp_path / "repo")
    rc = lmod_cache.main(
        [
            "--repo-root",
            str(repo),
            "--builder",
            "apptainer",
            "--image-override",
            "lmod-6.6=docker://ghcr.io/neurodesk/lmod-cache-builder:lmod-6.6",
            "--only",
            "lmod-6.6",
        ]
    )
    assert rc == lmod_cache.EXIT_FATAL


def test_single_family_pull_failure_preserves_other_families(tmp_path, monkeypatch):
    repo = _make_sample_repo(tmp_path / "repo")
    failure_dir = tmp_path / "failures"
    digest = "sha256:" + "a" * 64
    pinned_overrides = [
        arg
        for fam in _sample_families()
        for arg in (
            "--image-override",
            f"{fam.name}=docker://example.invalid/{fam.name}@{digest}",
        )
    ]

    monkeypatch.setattr(
        lmod_cache, "container_runtime", lambda: "/usr/bin/fake-apptainer"
    )

    def fake_ensure_sif(image, _cache_dir, **_kwargs):
        if "lmod-8.6.19" in image:
            raise RuntimeError("simulated transient pull failure")
        return tmp_path / "dummy.sif"

    def fake_run(cmd, **_kwargs):
        # Populate the staged cache file in the bind-mounted /work directory.
        bind_idx = [i for i, tok in enumerate(cmd) if tok == "--bind"]
        work_bind = cmd[bind_idx[-1] + 1].split(":", 1)[0]
        script = cmd[-1]
        filename = "moduleT.lua" if "moduleT.lua" in script else "spiderT.lua"
        (Path(work_bind) / filename).write_text(
            f"{filename[:-4]} = {{}}\n", encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(lmod_cache, "ensure_sif", fake_ensure_sif)
    monkeypatch.setattr(lmod_cache.subprocess, "run", fake_run)

    rc = lmod_cache.main(
        [
            "--repo-root",
            str(repo),
            "--builder",
            "apptainer",
            "--failure-state-dir",
            str(failure_dir),
            *pinned_overrides,
        ]
    )
    assert rc == lmod_cache.EXIT_PARTIAL
    assert (repo / "lmod-cache" / "lmod-6.6" / "moduleT.lua").is_file()
    assert (repo / "lmod-cache" / "lmod-8.7.60" / "spiderT.lua").is_file()
    assert not (repo / "lmod-cache" / "lmod-8.6.19" / "spiderT.lua").exists()
    assert (failure_dir / "lmod-cache-failure.json").is_file()


def test_failed_digest_bump_preserves_old_cache_and_retries_after_backoff(
    tmp_path, monkeypatch
):
    repo = _make_sample_repo(tmp_path / "repo")
    failure_dir = tmp_path / "failures"

    monkeypatch.setattr(
        lmod_cache,
        "build_family_cache",
        lambda family, **_kw: lmod_cache.FamilyBuildResult(
            family=family,
            cache_bytes=f"-- v1 {family.name}\n{family.table} = {{}}\n".encode(),
            mtime=int(time.time()),
            error=None,
        ),
    )
    assert (
        lmod_cache.main(
            ["--repo-root", str(repo), "--failure-state-dir", str(failure_dir)]
        )
        == lmod_cache.EXIT_OK
    )

    # Bump digest on lmod-8.6.19 and fail its rebuild while tree is unchanged.
    bumped_img = "docker://ghcr.io/neurodesk/lmod-cache-builder@" + "sha256:" + "b" * 64

    def fail_bumped(family, **_kw):
        if family.name == "lmod-8.6.19":
            return lmod_cache.FamilyBuildResult(family, None, None, "simulated outage")
        return lmod_cache.FamilyBuildResult(
            family,
            f"-- v2 {family.name}\n{family.table} = {{}}\n".encode(),
            int(time.time()),
            None,
        )

    monkeypatch.setattr(lmod_cache, "build_family_cache", fail_bumped)
    rc = lmod_cache.main(
        [
            "--repo-root",
            str(repo),
            "--failure-state-dir",
            str(failure_dir),
            "--image-override",
            f"lmod-8.6.19={bumped_img}",
        ]
    )
    assert rc == lmod_cache.EXIT_PARTIAL
    # Old cache is preserved (tree unchanged), NOT deleted!
    assert (repo / "lmod-cache" / "lmod-8.6.19" / "spiderT.lua").is_file()

    # Inside backoff window, --check returns EXIT_BACKOFF (NOT EXIT_OK!).
    assert (
        lmod_cache.main(
            [
                "--repo-root",
                str(repo),
                "--failure-state-dir",
                str(failure_dir),
                "--image-override",
                f"lmod-8.6.19={bumped_img}",
                "--check",
            ]
        )
        == lmod_cache.EXIT_BACKOFF
    )

    # Once retry window expires (--retry-minutes 0), --check reports EXIT_CHANGED to retry!
    assert (
        lmod_cache.main(
            [
                "--repo-root",
                str(repo),
                "--failure-state-dir",
                str(failure_dir),
                "--image-override",
                f"lmod-8.6.19={bumped_img}",
                "--retry-minutes",
                "0",
                "--check",
            ]
        )
        == lmod_cache.EXIT_CHANGED
    )


def test_gutted_cache_detected_by_system_cache_checker(tmp_path):
    """Regression test for B1: a cache with right keys but zero modules MUST fail."""
    module_init("lmod")
    lmod_init = Path(os.environ.get("LMOD_INIT", "/usr/share/lmod/lmod/init/bash"))
    host_ver = lmod_cache._probe_host_lmod_version()
    known = {fam.lmod_version: fam for fam in _sample_families()}
    if host_ver not in known:
        pytest.skip(f"Host Lmod {host_ver!r} not in configured builder families")
    fam = known[host_ver]

    repo = _make_sample_repo(tmp_path / "repo")
    assert (
        lmod_cache.main(["--repo-root", str(repo), "--builder", "host"])
        == lmod_cache.EXIT_OK
    )

    # Gut the cache so it has valid headers/keys (including mrcT/mrcMpathT on 8.x)
    # and zero modules.
    modules_root = repo / "neurodesk-modules"
    keys = [str(p) for p in sorted(modules_root.iterdir()) if p.is_dir()]
    cache_file = repo / "lmod-cache" / fam.name / fam.filename
    ts_file = repo / "lmod-cache" / fam.name / "system.txt"
    original = cache_file.read_text(encoding="utf-8")
    # Preserve mrcT/mrcMpathT/version blocks from the real generated cache while
    # replacing the module table with empty category entries.
    gutted_table = (
        f"{fam.table} = {{\n"
        f"  version = {3 if fam.table == 'moduleT' else 5},\n"
        + "".join(f'  ["{k}"] = {{}},\n' for k in keys)
        + "}\n"
    )
    cache_file.write_text(original + "\n" + gutted_table, encoding="utf-8")
    now = int(time.time()) + 5
    os.utime(ts_file, (now, now))
    os.utime(cache_file, (now, now))

    with pytest.raises(RuntimeError, match="zero modules|differs"):
        check_lmod_cache.check_system_cache(
            modules_root,
            system_cache_rc=repo / "lmod-cache" / "lmodrc.lua",
            lmod_init=lmod_init,
            verify_parity=True,
        )


def test_normalize_terse_spider_canonicalizes_multi_zero_and_v_versions():
    assert check_lmod_cache._normalize_terse_spider(
        "noddi/1.0.0\nnoddi/1.0\nnoddi/1\ndcm2niix/v1.2.0\ndcm2niix/v1.2\n"
    ) == ["dcm2niix/v1.2", "dcm2niix/v1.2", "noddi/1", "noddi/1", "noddi/1"]


def test_count_selected_modules_skips_non_module_files(tmp_path):
    repo = _make_sample_repo(tmp_path / "repo")
    tool_dir = repo / "neurodesk-modules" / "functional_imaging" / "demo"
    (tool_dir / "README").write_text("not a module\n", encoding="utf-8")
    (tool_dir / "1.0.lua~").write_text("-- backup\n", encoding="utf-8")
    (tool_dir / "default").symlink_to("1.0.lua")
    assert lmod_cache.count_selected_modules(repo / "neurodesk-modules") == 3


def test_cache_counts_hidden_retirement_targets_without_counting_aliases(tmp_path):
    modules = _make_sample_repo(tmp_path) / "neurodesk-modules"
    tool = modules / "functional_imaging" / "demo"
    (tool / ".modulerc").write_text(
        "#%Module1.0\nmodule-version demo/.retired-0.8 0.8\n"
    )
    (tool / ".retired-0.8").write_text('#%Module1.0\nerror "Retired"\n')
    assert lmod_cache.count_selected_modules(modules) == 4
