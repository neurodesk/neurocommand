import os
from pathlib import Path

import pytest

from cvmfs import check_lmod_cache
from test.support.module_engines import lmod_major_version, module_init


def _lmod_init_path() -> Path:
    module_init("lmod")
    return Path(os.environ.get("LMOD_INIT", "/usr/share/lmod/lmod/init/bash"))


def test_check_lmod_cache_passes_on_valid_tree(tmp_path):
    lmod_init = _lmod_init_path()
    mod = tmp_path / "bids_apps" / "demo" / "1.0.lua"
    mod.parent.mkdir(parents=True)
    mod.write_text('whatis("demo/1.0")\nhelp("demo help")\n')

    summary = check_lmod_cache.check_lmod_cache(
        tmp_path,
        lmod_init=lmod_init,
        expect_lmod_major=lmod_major_version(),
    )
    assert summary["modulepath_entries"] == 1
    assert summary["cache_bytes"] > 0


def test_check_lmod_cache_detects_lmod66_triple_bracket_corruption(tmp_path):
    lmod_init = _lmod_init_path()
    major = lmod_major_version()
    if major is None or major >= 7:
        pytest.skip("Triple-bracket [[...]] cache corruption is specific to Lmod 6.6")

    mod = tmp_path / "bids_apps" / "broken" / "1.0.lua"
    mod.parent.mkdir(parents=True)
    mod.write_text('whatis("broken/1.0")\nhelp("line1\\n[A [B ...]]")')

    with pytest.raises(RuntimeError, match="luac:|stack traceback"):
        check_lmod_cache.check_lmod_cache(tmp_path, lmod_init=lmod_init)


def test_check_lmod_cache_rejects_wrong_expected_major(tmp_path):
    lmod_init = _lmod_init_path()
    mod = tmp_path / "bids_apps" / "demo" / "1.0.lua"
    mod.parent.mkdir(parents=True)
    mod.write_text('whatis("demo/1.0")\n')

    with pytest.raises(RuntimeError, match="Expected Lmod major version 99"):
        check_lmod_cache.check_lmod_cache(
            tmp_path,
            lmod_init=lmod_init,
            expect_lmod_major=99,
        )
