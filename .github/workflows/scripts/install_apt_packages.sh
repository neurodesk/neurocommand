#!/usr/bin/env bash
# Install standard Ubuntu APT packages with isolated Ubuntu archive sources and
# bounded retries on transient mirror or network failures.
#
# GitHub-hosted Ubuntu runners preinstall third-party APT repository files
# (such as /etc/apt/sources.list.d/microsoft-prod.list for
# packages.microsoft.com). When those unused third-party servers transiently
# return 403 Forbidden or signature errors, a plain `apt-get update` fails with
# exit code 100 even though all Ubuntu archive feeds succeed. This script
# scopes `apt-get` to Ubuntu's own archive source files without modifying
# /etc/apt on the host, and retries transient update/install errors with
# exponential backoff.
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <package> [<package>...]" >&2
    exit 2
fi

for pkg in "$@"; do
    if [[ -z "$pkg" || ! "$pkg" =~ ^[a-z0-9][a-z0-9+.:~=-]*$ ]]; then
        echo "[ERROR] Invalid APT package name: ${pkg}" >&2
        exit 2
    fi
done

APT_ATTEMPTS="${APT_ATTEMPTS:-5}"
ACQUIRE_RETRIES="${APT_ACQUIRE_RETRIES:-5}"
LOCK_TIMEOUT="${APT_LOCK_TIMEOUT:-60}"
RETRY_DELAY="${APT_RETRY_DELAY:-2}"
MAX_RETRY_DELAY="${APT_RETRY_MAX_DELAY:-30}"
SOURCES_LIST="${APT_SOURCES_LIST:-/etc/apt/sources.list}"
SOURCES_DIR="${APT_SOURCES_DIR:-/etc/apt/sources.list.d}"

MAX_ATTEMPTS_LIMIT=100
MAX_DELAY_LIMIT=3600

validate_bounded_int() {
    local name="$1"
    local value="$2"
    local min="$3"
    local max="$4"

    if [[ ! "$value" =~ ^(0|[1-9][0-9]*)$ ]] \
        || (( ${#value} > ${#max} )) \
        || (( value < min || value > max )); then
        echo "[ERROR] Invalid ${name}: ${value} (expected integer in ${min}..${max})" >&2
        exit 2
    fi
}

validate_bounded_int APT_ATTEMPTS "$APT_ATTEMPTS" 1 "$MAX_ATTEMPTS_LIMIT"
validate_bounded_int APT_ACQUIRE_RETRIES "$ACQUIRE_RETRIES" 0 "$MAX_ATTEMPTS_LIMIT"
validate_bounded_int APT_LOCK_TIMEOUT "$LOCK_TIMEOUT" 0 "$MAX_DELAY_LIMIT"
validate_bounded_int APT_RETRY_DELAY "$RETRY_DELAY" 0 "$MAX_DELAY_LIMIT"
validate_bounded_int APT_RETRY_MAX_DELAY "$MAX_RETRY_DELAY" 0 "$MAX_DELAY_LIMIT"

if ! command -v apt-get >/dev/null 2>&1; then
    echo "[ERROR] apt-get not found in PATH" >&2
    exit 127
fi

if (( EUID != 0 )) && ! command -v sudo >/dev/null 2>&1; then
    echo "[ERROR] sudo not found in PATH" >&2
    exit 127
fi

work_dir="$(mktemp -d)"
sourceparts_dir="${work_dir}/sources.list.d"
output_file="${work_dir}/apt.out"
mkdir -p "$sourceparts_dir"
# Allow APT's unprivileged _apt user to traverse and read copied source files.
chmod 755 "$work_dir" "$sourceparts_dir"

trap 'rm -rf -- "$work_dir"' EXIT
trap 'rm -rf -- "$work_dir"; exit 130' INT
trap 'rm -rf -- "$work_dir"; exit 143' TERM

effective_max_delay="$MAX_RETRY_DELAY"
if (( effective_max_delay == 0 )); then
    effective_max_delay="$MAX_DELAY_LIMIT"
elif (( RETRY_DELAY > effective_max_delay )); then
    effective_max_delay="$RETRY_DELAY"
fi

next_delay() {
    local current="$1"
    local doubled=$((current * 2))
    if (( doubled > effective_max_delay )); then
        echo "$effective_max_delay"
    else
        echo "$doubled"
    fi
}

warn() {
    local message="$1"
    echo "[WARNING] ${message}" >&2
    if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
        echo "::warning::${message}"
    fi
}

has_ubuntu_sourcepart=0
copied_sources=()
for name in ubuntu.sources ubuntu.list; do
    candidate="${SOURCES_DIR}/${name}"
    if [[ -f "$candidate" && -r "$candidate" ]] \
        && grep -Eq '^[[:space:]]*[^#[:space:]]' "$candidate"; then
        cp -L "$candidate" "${sourceparts_dir}/${name}"
        chmod 644 "${sourceparts_dir}/${name}"
        copied_sources+=("$name")
        has_ubuntu_sourcepart=1
    fi
done

has_main_sources_list=0
if [[ -f "$SOURCES_LIST" && -r "$SOURCES_LIST" ]] \
    && grep -Eq '^[[:space:]]*deb([[:space:]]|\[)' "$SOURCES_LIST"; then
    has_main_sources_list=1
fi

apt_source_opts=()
if (( has_ubuntu_sourcepart == 1 || has_main_sources_list == 1 )); then
    if (( has_main_sources_list == 1 )); then
        sourcelist_target="$SOURCES_LIST"
    else
        sourcelist_target="/dev/null"
    fi
    apt_source_opts=(
        -o "Dir::Etc::sourcelist=${sourcelist_target}"
        -o "Dir::Etc::sourceparts=${sourceparts_dir}"
        -o "APT::Get::List-Cleanup=false"
    )
    if (( ${#copied_sources[@]} > 0 )); then
        echo "[INFO] Isolating APT to Ubuntu sources (sourcelist=${sourcelist_target}, sourceparts=${copied_sources[*]})."
    else
        echo "[INFO] Isolating APT to Ubuntu sources (sourcelist=${sourcelist_target}, sourceparts=none)."
    fi
else
    warn "Could not identify standard Ubuntu APT source files in ${SOURCES_LIST} or ${SOURCES_DIR}; using default APT sources."
fi

apt_common_opts=()
if (( ${#apt_source_opts[@]} > 0 )); then
    apt_common_opts+=("${apt_source_opts[@]}")
fi
apt_common_opts+=(
    -o "Acquire::Retries=${ACQUIRE_RETRIES}"
    -o "DPkg::Lock::Timeout=${LOCK_TIMEOUT}"
)

run_apt() {
    if (( EUID == 0 )); then
        env DEBIAN_FRONTEND=noninteractive apt-get "${apt_common_opts[@]}" "$@"
    else
        sudo env DEBIAN_FRONTEND=noninteractive apt-get "${apt_common_opts[@]}" "$@"
    fi
}

is_out_of_space() {
    grep -Eiq 'no space left on device' "$1"
}

is_permanent_install_error() {
    grep -Eiq \
        'no space left on device|unable to locate package|has no installation candidate|unmet dependencies|broken packages|dpkg was interrupted|sub-process /usr/bin/dpkg returned an error code' \
        "$1"
}

sleep_seconds="$RETRY_DELAY"
last_exit_code=0

for ((attempt = 1; attempt <= APT_ATTEMPTS; attempt++)); do
    echo "[INFO] Updating APT package lists (attempt ${attempt}/${APT_ATTEMPTS})..."
    if run_apt update >"$output_file" 2>&1; then
        cat "$output_file"
    else
        last_exit_code=$?
        cat "$output_file" >&2
        if is_out_of_space "$output_file"; then
            echo "[ERROR] APT update failed due to lack of disk space (exit ${last_exit_code})." >&2
            exit "$last_exit_code"
        fi
        if (( attempt < APT_ATTEMPTS )); then
            echo "[WARNING] APT update failed (attempt ${attempt}/${APT_ATTEMPTS}, exit ${last_exit_code}); retrying in ${sleep_seconds}s..." >&2
            if (( sleep_seconds > 0 )); then
                sleep "$sleep_seconds"
            fi
            sleep_seconds="$(next_delay "$sleep_seconds")"
            continue
        fi
        echo "[ERROR] Failed to update APT package lists after ${APT_ATTEMPTS} attempts (last exit ${last_exit_code})." >&2
        exit "$last_exit_code"
    fi

    echo "[INFO] Installing APT packages (attempt ${attempt}/${APT_ATTEMPTS}): $*"
    if run_apt install -y -- "$@" >"$output_file" 2>&1; then
        cat "$output_file"
        exit 0
    else
        last_exit_code=$?
        cat "$output_file" >&2
        if is_permanent_install_error "$output_file"; then
            echo "[ERROR] APT install failed with a non-retryable error (exit ${last_exit_code})." >&2
            exit "$last_exit_code"
        fi
        if (( attempt < APT_ATTEMPTS )); then
            echo "[WARNING] APT install failed (attempt ${attempt}/${APT_ATTEMPTS}, exit ${last_exit_code}); retrying in ${sleep_seconds}s..." >&2
            if (( sleep_seconds > 0 )); then
                sleep "$sleep_seconds"
            fi
            sleep_seconds="$(next_delay "$sleep_seconds")"
            continue
        fi
        echo "[ERROR] Failed to install APT packages after ${APT_ATTEMPTS} attempts (last exit ${last_exit_code})." >&2
        exit "$last_exit_code"
    fi
done

exit "$last_exit_code"
