#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
workdir="$(mktemp -d)"

cleanup() {
    chmod -R u+w "$workdir" 2>/dev/null || true
    rm -rf "$workdir"
}
trap cleanup EXIT

fail() {
    echo "[ERROR] $*" >&2
    exit 1
}

copy_runtime() {
    local target="$1"
    mkdir -p "$target"
    cp "$repo_root/run_transparent_singularity.sh" "$target/"
    cp "$repo_root/container_runtime.sh" "$target/"
    cp "$repo_root/ts_render_artifacts.sh" "$target/"
    cp "$repo_root/artifact_renderer.py" "$target/"
    cp "$repo_root/ts_command_metadata.sh" "$target/"
    cp "$repo_root/wrapper_legacy.py" "$target/"
    cp "$repo_root/ts_deactivate_" "$target/"
    cp "$repo_root/ts_binaryFinder.sh" "$target/"
    cp "$repo_root/ts_binaryFinderExcludes.txt" "$target/"
    cp "$repo_root/ts_sanitize_lua_help.sh" "$target/"
    cp "$repo_root/ts_uninstall.sh" "$target/"
}

# Build an isolated bin directory so host apptainer/singularity/curl cannot leak in.
fake_bin="$workdir/fake-bin"
fake_container_bin="$workdir/fake-container-bin"
mkdir -p "$fake_bin" "$fake_container_bin"

for tool in awk basename bash cat chmod cut dirname env find grep head mkdir mv python3 readlink rm rmdir sed sort touch; do
    ln -s "$(command -v "$tool")" "$fake_bin/$tool"
done

cat > "$fake_container_bin/dcm2niix" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$fake_container_bin/dcm2niix_extra" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$fake_container_bin/dcm2niix" "$fake_container_bin/dcm2niix_extra"

cat > "$fake_bin/apptainer" <<EOF
#!/usr/bin/env bash
if [[ "\${1:-}" == --silent ]]; then
    shift
fi
case "\$1" in
    --version)
        echo "apptainer version 1.3.0"
        exit 0
        ;;
    version)
        echo "1.3.0"
        exit 0
        ;;
    pull)
        touch "\$3"
        exit 0
        ;;
    build)
        # build --sandbox <dest> <src>
        mkdir -p "\$3/readonly_dir"
        touch "\$3/readonly_dir/file"
        chmod 555 "\$3/readonly_dir"
        exit 0
        ;;
    exec)
        if [[ "\$*" == *" cat /README.md" ]]; then
            echo "dcm2niix test README"
            exit 0
        fi
        if [[ "\$*" == *"ts_binaryFinder.sh"* ]]; then
            env DEPLOY_PATH="$fake_container_bin" DEPLOY_BINS="" bash ./ts_binaryFinder.sh
            exit \$?
        fi
        exit 0
        ;;
    *)
        exit 0
        ;;
esac
EOF
ln -s "$fake_bin/apptainer" "$fake_bin/singularity"
cat > "$fake_bin/curl" <<'EOF'
#!/usr/bin/env bash
exit 22
EOF
chmod +x "$fake_bin/apptainer" "$fake_bin/curl"

# 1. End-to-end install + idempotent reinstall + uninstall from outside container dir + repeat uninstall
root1="$workdir/case1"
container1="dcm2niix_v1.0.20261029_20261101"
dir1="$root1/containers/$container1"
copy_runtime "$dir1"

(
    cd "$dir1"
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" >/dev/null
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" >/dev/null
)

[[ -f "$dir1/${container1}.simg" ]] || fail "Expected .simg image to exist after install."
[[ -f "$dir1/dcm2niix" ]] || fail "Expected wrapper script to exist after install."
[[ -f "$dir1/dcm2niix_extra" ]] || fail "Expected second wrapper script to exist after install."
[[ -f "$dir1/commands.txt" ]] || fail "Expected commands.txt to exist after install."
[[ -f "$dir1/commands_raw.txt" ]] || fail "Expected commands_raw.txt to exist after install."
[[ -f "$dir1/env.txt" ]] || fail "Expected env.txt to exist after install."
[[ -f "$dir1/activate_${container1}.simg.sh" ]] || fail "Expected activate script to exist after install."
[[ -f "$dir1/deactivate_${container1}.simg.sh" ]] || fail "Expected deactivate script to exist after install."
[[ -f "$root1/containers/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected .lua module file to exist after install."
[[ -f "$root1/containers/modules/dcm2niix/v1.0.20261029" ]] || fail "Expected Tcl module file to exist after install."
[[ -x "$dir1/ts_uninstall.sh" ]] || fail "ts_uninstall.sh should remain executable after install."

begin_count="$(grep -c '^# neurodesk-module-uninstall-begin$' "$dir1/ts_uninstall.sh")"
[[ "$begin_count" -eq 1 ]] || fail "Expected 1 module-uninstall block after reinstall, got $begin_count."

# Create an unrelated file in caller's PWD to verify ts_uninstall.sh does not touch caller's PWD.
caller_dir="$workdir/caller"
mkdir -p "$caller_dir"
touch "$caller_dir/activate_unrelated.sh"

uninstall_stderr="$workdir/case1_stderr.txt"
(
    cd "$caller_dir"
    "$dir1/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
)
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr during uninstall: $(cat "$uninstall_stderr")"

for gone in \
    "$dir1/${container1}.simg" \
    "$dir1/dcm2niix" \
    "$dir1/dcm2niix_extra" \
    "$dir1/commands.txt" \
    "$dir1/commands_raw.txt" \
    "$dir1/env.txt" \
    "$dir1/activate_${container1}.simg.sh" \
    "$dir1/deactivate_${container1}.simg.sh" \
    "$root1/containers/modules/dcm2niix/v1.0.20261029.lua" \
    "$root1/containers/modules/dcm2niix/v1.0.20261029" \
    "$root1/containers/modules/dcm2niix"
do
    [[ ! -e "$gone" ]] || fail "Expected $gone to be removed by ts_uninstall.sh."
done

[[ -f "$caller_dir/activate_unrelated.sh" ]] || fail "ts_uninstall.sh modified files in caller's PWD."
[[ -f "$dir1/run_transparent_singularity.sh" ]] || fail "ts_uninstall.sh removed run_transparent_singularity.sh."
[[ -f "$dir1/ts_uninstall.sh" ]] || fail "ts_uninstall.sh removed itself."

# Running ts_uninstall.sh a second time should be clean and idempotent.
(
    cd "$dir1"
    ./ts_uninstall.sh >/dev/null 2>"$uninstall_stderr"
)
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr during repeat uninstall: $(cat "$uninstall_stderr")"

# 2. Full --unpack true install (read-only sandbox dir) + extra .sif file
root2="$workdir/case2"
dir2="$root2/containers/$container1"
copy_runtime "$dir2"
(
    cd "$dir2"
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" --unpack true >/dev/null
)
[[ -d "$dir2/${container1}.simg/readonly_dir" ]] || fail "Expected unpacked sandbox directory to exist."
touch "$dir2/${container1}.sif"

"$dir2/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr removing sandbox/.sif: $(cat "$uninstall_stderr")"
[[ ! -e "$dir2/${container1}.simg" ]] || fail "Expected unpacked sandbox directory to be removed."
[[ ! -e "$dir2/${container1}.sif" ]] || fail "Expected .sif image to be removed."
[[ ! -e "$root2/containers/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected module file to be removed after --unpack true uninstall."

# 3. CVMFS-style symlinked .simg should only remove the symlink, never the target
cvmfs_target="$workdir/cvmfs_target/${container1}.simg"
mkdir -p "$cvmfs_target"
touch "$cvmfs_target/sentinel"
dir3="$workdir/case3/$container1"
copy_runtime "$dir3"
ln -s "$cvmfs_target" "$dir3/${container1}.simg"

"$dir3/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr removing symlinked .simg: $(cat "$uninstall_stderr")"
[[ ! -L "$dir3/${container1}.simg" ]] || fail "Expected .simg symlink to be removed."
[[ -f "$cvmfs_target/sentinel" ]] || fail "Symlink target contents were unexpectedly removed."

# 4. Relocated directory with spaces + sibling module version + preserved old root
root4="$workdir/case4"
dir4="$root4/containers/$container1"
copy_runtime "$dir4"
(
    cd "$dir4"
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" >/dev/null
)

moved_root="$root4/moved containers"
mv "$root4/containers" "$moved_root"
mkdir -p "$root4/containers/modules/dcm2niix"
echo "unrelated" > "$root4/containers/modules/dcm2niix/v1.0.20261029.lua"
echo "sibling" > "$moved_root/modules/dcm2niix/v1.0.20250101.lua"

(
    cd "$root4"
    bash "moved containers/$container1/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
)
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr after relocation: $(cat "$uninstall_stderr")"
[[ ! -e "$moved_root/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected relocated .lua module file to be removed."
[[ -f "$moved_root/modules/dcm2niix/v1.0.20250101.lua" ]] || fail "Sibling module version should be preserved."
[[ "$(cat "$root4/containers/modules/dcm2niix/v1.0.20261029.lua")" == "unrelated" ]] || fail "Old root module file should be preserved."

# 5. Invoking ts_uninstall.sh through a symlink removes the real container's module, not the symlink's parent
root5="$workdir/case5"
dir5="$root5/containers/$container1"
copy_runtime "$dir5"
(
    cd "$dir5"
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" >/dev/null
)
mkdir -p "$root5/elsewhere/bin" "$root5/elsewhere/modules/dcm2niix"
echo "wrong-tree" > "$root5/elsewhere/modules/dcm2niix/v1.0.20261029.lua"
ln -s "$dir5/ts_uninstall.sh" "$root5/elsewhere/bin/uninstall-dcm2niix"

"$root5/elsewhere/bin/uninstall-dcm2niix" >/dev/null 2>"$uninstall_stderr"
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr during symlinked uninstall: $(cat "$uninstall_stderr")"
[[ ! -e "$root5/containers/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected real container module file to be removed via symlinked uninstaller."
[[ "$(cat "$root5/elsewhere/modules/dcm2niix/v1.0.20261029.lua")" == "wrong-tree" ]] || fail "Symlinked uninstaller removed module from the wrong modules tree."

# 6. A single rm failure (directory listed in commands.txt) returns non-zero but still cleans up everything else
root6="$workdir/case6"
dir6="$root6/containers/$container1"
copy_runtime "$dir6"
(
    cd "$dir6"
    PATH="$fake_bin" CVMFS_DISABLE=1 bash ./run_transparent_singularity.sh --container "$container1" >/dev/null
)
mkdir -p "$dir6/unexpected_dir"
printf 'unexpected_dir\n' >> "$dir6/commands.txt"

set +e
"$dir6/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
partial_status=$?
set -e
[[ "$partial_status" -ne 0 ]] || fail "Expected non-zero status when a command removal fails."
[[ ! -e "$dir6/dcm2niix" ]] || fail "Expected valid wrappers to still be removed after a failed rm."
[[ ! -e "$dir6/${container1}.simg" ]] || fail "Expected .simg to still be removed after a failed rm."
[[ ! -e "$dir6/commands.txt" ]] || fail "Expected commands.txt to still be removed after a failed rm."
[[ ! -e "$root6/containers/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected module file to still be removed after a failed rm."
[[ -d "$dir6/unexpected_dir" ]] || fail "Directory listed in commands.txt should not be recursively deleted."

# 7. Sourcing ts_uninstall.sh should fail cleanly without altering shell options or exiting caller
source_check="$(bash -c '
    set +e
    source "$1" >/dev/null 2>&1
    rc=$?
    case "$-" in
        *e*) echo "leaked-errexit" ;;
        *) echo "survived:$rc" ;;
    esac
' _ "$dir1/ts_uninstall.sh")"
[[ "$source_check" == "survived:1" ]] || fail "Sourcing ts_uninstall.sh behaved unexpectedly: $source_check"

# 8. Compatibility with neurocommand artifact_renderer.py's appended module-uninstall block
root8="$workdir/case8"
dir8="$root8/moved containers/$container1"
copy_runtime "$dir8"
mkdir -p "$root8/moved containers/modules/dcm2niix"
touch "$root8/moved containers/modules/dcm2niix/v1.0.20261029.lua"
touch "$root8/moved containers/modules/dcm2niix/v1.0.20261029"
touch "$dir8/${container1}.simg"
cat >> "$dir8/ts_uninstall.sh" <<'EOF'
# neurodesk-module-uninstall-begin
_neurodesk_modules=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)/modules
rm -f "$_neurodesk_modules/"'dcm2niix/v1.0.20261029.lua' "$_neurodesk_modules/"'dcm2niix/v1.0.20261029'
unset _neurodesk_modules
# neurodesk-module-uninstall-end
EOF

(
    cd "$root8"
    bash "moved containers/$container1/ts_uninstall.sh" >/dev/null 2>"$uninstall_stderr"
)
[[ ! -s "$uninstall_stderr" ]] || fail "Unexpected stderr with neurocommand block: $(cat "$uninstall_stderr")"
[[ ! -e "$dir8/${container1}.simg" ]] || fail "Expected .simg removed with neurocommand block."
[[ ! -e "$root8/moved containers/modules/dcm2niix/v1.0.20261029.lua" ]] || fail "Expected .lua module removed with neurocommand block."
[[ ! -e "$root8/moved containers/modules/dcm2niix/v1.0.20261029" ]] || fail "Expected Tcl module removed with neurocommand block."

echo "[INFO] Uninstall tests passed."
