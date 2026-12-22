#!/usr/bin/env bash
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
cd "$workdir"
mkdir bin install
cp "$repo"/{run_transparent_singularity.sh,container_runtime.sh,ts_render_artifacts.sh,artifact_renderer.py,ts_command_metadata.sh,wrapper_legacy.py,ts_deactivate_,ts_sanitize_lua_help.sh,ts_uninstall.sh} install/
base="$(cd install && pwd -P)"

# Isolate runtime detection even on hosts with Apptainer's singularity symlink.
for tool in bash cat chmod cut dirname mkdir mv python3 readlink rm sed sort touch; do
    ln -s "$(command -v "$tool")" "bin/$tool"
done
printf '#!/bin/sh\nexit 22\n' > bin/curl
cat > runtime <<'RUNTIME'
#!/usr/bin/env bash
if [[ "${1:-}" == --silent ]]; then
    shift
fi
case "$1" in
    --version) echo "${PRODUCT} version 4.3.1" ;;
    version) echo "4.3.1" ;;
    pull) touch "$3" ;;
    exec)
        if [[ "${*: -1}" == "example" ]]; then
            echo "${0##*/}"
            exit 0
        fi
        echo "${0##*/}|${APPTAINER_BINDPATH-unset}|${SINGULARITY_BINDPATH-unset}" >> calls
        if [[ "$*" == *ts_binaryFinder.sh ]]; then
            echo example > commands.txt
            : > env.txt
        fi ;;
    *) exit 1 ;;
esac
RUNTIME
chmod +x runtime bin/curl

check_install() {
    local runtime="$1" expected="$2" hint="${3:-}"
    : > install/calls
    if ! PATH="$base/../bin" bash install/run_transparent_singularity.sh test_1_20260101 > output 2>&1; then
        cat output
        exit 1
    fi
    if [[ "$(cat install/calls)" != "$runtime|$expected"$'\n'"$runtime|$expected"$'\n'"$runtime|$expected" ]]; then
        cat install/calls
        echo "Expected all exec calls to use $runtime|$expected" >&2
        exit 1
    fi
    if [[ -n "$hint" ]]; then
        grep -Fq "export $hint=" output
    elif grep -q 'export .*BINDPATH=' output; then
        echo "Unexpected bind path setup instructions for a configured runtime" >&2
        exit 1
    fi
    [[ "$(PATH="$base/../bin" install/example)" == "$runtime" ]]
}

unset SINGULARITY_BINDPATH APPTAINER_BINDPATH
export CVMFS_DISABLE=1 PRODUCT=apptainer
ln -s ../runtime bin/apptainer
check_install apptainer "$base|unset" APPTAINER_BINDPATH
export APPTAINER_BINDPATH="/data:/mnt:ro,/scratch"
check_install apptainer "/data:/mnt:ro,/scratch,$base|unset"
export SINGULARITY_BINDPATH=/legacy
check_install apptainer "/data:/mnt:ro,/scratch,$base|unset"
unset APPTAINER_BINDPATH
check_install apptainer "/legacy,$base|unset"

ln -s ../runtime bin/singularity
check_install apptainer "/legacy,$base|unset"
rm bin/apptainer
check_install singularity "/legacy,$base|unset"
export PRODUCT=singularity-ce
unset SINGULARITY_BINDPATH
check_install singularity "unset|$base" SINGULARITY_BINDPATH
export SINGULARITY_BINDPATH=/scratch
check_install singularity "unset|/scratch,$base"
export SINGULARITY_BINDPATH="/scratch,$base"
check_install singularity "unset|/scratch,$base"
echo "[INFO] Bind path tests passed."
