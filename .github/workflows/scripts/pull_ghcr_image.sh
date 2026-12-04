#!/usr/bin/env bash
# Pull a container image from GHCR with retries on transient registry and
# network failures.
#
# When GHCR_USERNAME and GHCR_TOKEN are set, authenticates inside an isolated
# temporary DOCKER_CONFIG directory (removed on exit) with native credential
# helpers disabled before pulling. Transient login and pull errors are retried
# with exponential backoff. Unless GHCR_ALLOW_ANONYMOUS_FALLBACK=0, a failed
# login or denied authenticated pull clears credentials and falls back to an
# unauthenticated pull so public images still succeed.
set -euo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
    echo "Usage: $0 <image>" >&2
    exit 2
fi

IMAGE="$1"
REGISTRY="${GHCR_REGISTRY-ghcr.io}"
LOGIN_ATTEMPTS="${DOCKER_LOGIN_ATTEMPTS:-5}"
PULL_ATTEMPTS="${DOCKER_PULL_ATTEMPTS:-5}"
RETRY_DELAY="${DOCKER_RETRY_DELAY:-2}"
MAX_RETRY_DELAY="${DOCKER_RETRY_MAX_DELAY:-30}"
ALLOW_ANONYMOUS_FALLBACK="${GHCR_ALLOW_ANONYMOUS_FALLBACK:-1}"

MAX_ATTEMPTS_LIMIT=100
MAX_DELAY_LIMIT=3600

if [[ ! "$REGISTRY" =~ ^[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
    echo "[ERROR] Invalid GHCR_REGISTRY: ${REGISTRY}" >&2
    exit 2
fi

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

validate_bounded_int DOCKER_LOGIN_ATTEMPTS "$LOGIN_ATTEMPTS" 1 "$MAX_ATTEMPTS_LIMIT"
validate_bounded_int DOCKER_PULL_ATTEMPTS "$PULL_ATTEMPTS" 1 "$MAX_ATTEMPTS_LIMIT"
validate_bounded_int DOCKER_RETRY_DELAY "$RETRY_DELAY" 0 "$MAX_DELAY_LIMIT"
validate_bounded_int DOCKER_RETRY_MAX_DELAY "$MAX_RETRY_DELAY" 0 "$MAX_DELAY_LIMIT"

if [[ "$ALLOW_ANONYMOUS_FALLBACK" != "0" && "$ALLOW_ANONYMOUS_FALLBACK" != "1" ]]; then
    echo "[ERROR] Invalid GHCR_ALLOW_ANONYMOUS_FALLBACK: ${ALLOW_ANONYMOUS_FALLBACK} (expected 0 or 1)" >&2
    exit 2
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "[ERROR] docker CLI not found in PATH" >&2
    exit 127
fi

work_dir="$(mktemp -d)"
chmod 700 "$work_dir"
docker_config_dir="${work_dir}/docker-config"
mkdir -m 700 "$docker_config_dir"
output_file="${work_dir}/docker.out"

trap 'rm -rf -- "$work_dir"' EXIT
trap 'rm -rf -- "$work_dir"; exit 130' INT
trap 'rm -rf -- "$work_dir"; exit 143' TERM

# Force file-backed storage inside our isolated DOCKER_CONFIG so Docker never
# auto-detects a host native credential helper (keychain/secretservice/pass)
# and never inherits ambient DOCKER_AUTH_CONFIG credentials.
reset_docker_config() {
    printf '{"auths":{},"credHelpers":{"%s":""}}\n' "$REGISTRY" > "${docker_config_dir}/config.json"
    chmod 600 "${docker_config_dir}/config.json"
}

unset DOCKER_AUTH_CONFIG
export DOCKER_CONFIG="$docker_config_dir"
reset_docker_config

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

is_daemon_unreachable() {
    grep -Eiq \
        'cannot connect to the docker daemon|is the docker daemon running|permission denied while trying to connect to the docker daemon' \
        "$1"
}

is_auth_error() {
    grep -Eiq \
        'unauthorized|authentication required|pull access denied|(^|:[[:space:]]*)denied([^[:alnum:]_]|$)|401 unauthorized|403 forbidden|must provide --username|cannot perform an interactive login' \
        "$1"
}

is_permanent_pull_error() {
    grep -Eiq \
        'invalid reference format|manifest unknown|name unknown|no space left on device' \
        "$1"
}

login_fatal=0
login_exit_code=0

login_ghcr() {
    local attempt sleep_seconds="$RETRY_DELAY"
    login_fatal=0
    login_exit_code=0

    for ((attempt = 1; attempt <= LOGIN_ATTEMPTS; attempt++)); do
        echo "[INFO] Logging into ${REGISTRY} (attempt ${attempt}/${LOGIN_ATTEMPTS})..."
        if docker login "$REGISTRY" --username "$ghcr_username" --password-stdin <<<"$ghcr_token" >"$output_file" 2>&1; then
            cat "$output_file"
            return 0
        else
            login_exit_code=$?
        fi

        cat "$output_file" >&2
        if is_daemon_unreachable "$output_file"; then
            echo "[ERROR] Docker daemon is unreachable; aborting." >&2
            login_fatal=1
            return "$login_exit_code"
        fi
        if is_auth_error "$output_file"; then
            echo "[WARNING] ${REGISTRY} login failed with a non-retryable auth error (exit ${login_exit_code})." >&2
            return "$login_exit_code"
        fi
        if (( attempt < LOGIN_ATTEMPTS )); then
            echo "[WARNING] ${REGISTRY} login failed (attempt ${attempt}/${LOGIN_ATTEMPTS}, exit ${login_exit_code}); retrying in ${sleep_seconds}s..." >&2
            if (( sleep_seconds > 0 )); then
                sleep "$sleep_seconds"
            fi
            sleep_seconds="$(next_delay "$sleep_seconds")"
        fi
    done

    echo "[WARNING] ${REGISTRY} login failed after ${LOGIN_ATTEMPTS} attempts (last exit ${login_exit_code})." >&2
    return "$login_exit_code"
}

pull_exit_code=0
pull_needs_anonymous_fallback=0

pull_image() {
    local mode="$1"
    local attempt sleep_seconds="$RETRY_DELAY"
    pull_exit_code=0
    pull_needs_anonymous_fallback=0

    for ((attempt = 1; attempt <= PULL_ATTEMPTS; attempt++)); do
        echo "[INFO] Pulling ${IMAGE} (${mode}, attempt ${attempt}/${PULL_ATTEMPTS})..."
        if docker pull "$IMAGE" >"$output_file" 2>&1; then
            cat "$output_file"
            return 0
        else
            pull_exit_code=$?
        fi

        cat "$output_file" >&2
        if is_daemon_unreachable "$output_file"; then
            echo "[ERROR] Docker daemon is unreachable; aborting." >&2
            return "$pull_exit_code"
        fi
        if is_permanent_pull_error "$output_file"; then
            echo "[ERROR] Pull failed with a non-retryable error (exit ${pull_exit_code})." >&2
            return "$pull_exit_code"
        fi
        if is_auth_error "$output_file"; then
            if [[ "$mode" == "authenticated" && "$ALLOW_ANONYMOUS_FALLBACK" == "1" ]]; then
                pull_needs_anonymous_fallback=1
                return "$pull_exit_code"
            fi
            echo "[ERROR] Pull failed with an authorization error (exit ${pull_exit_code})." >&2
            return "$pull_exit_code"
        fi
        if (( attempt < PULL_ATTEMPTS )); then
            echo "[WARNING] Pull failed (attempt ${attempt}/${PULL_ATTEMPTS}, exit ${pull_exit_code}); retrying in ${sleep_seconds}s..." >&2
            if (( sleep_seconds > 0 )); then
                sleep "$sleep_seconds"
            fi
            sleep_seconds="$(next_delay "$sleep_seconds")"
        fi
    done

    echo "[ERROR] Failed to pull ${IMAGE} after ${PULL_ATTEMPTS} attempts (last exit ${pull_exit_code})." >&2
    return "$pull_exit_code"
}

authenticated=0
ghcr_username="${GHCR_USERNAME:-}"
ghcr_token="${GHCR_TOKEN:-}"

if [[ -n "$ghcr_username" && -n "$ghcr_token" ]]; then
    if login_ghcr; then
        authenticated=1
    elif [[ "$login_fatal" == "1" || "$ALLOW_ANONYMOUS_FALLBACK" == "0" ]]; then
        exit "$login_exit_code"
    else
        warn "GHCR login failed; clearing credentials and falling back to unauthenticated pull for ${IMAGE}."
        reset_docker_config
    fi
elif [[ -n "$ghcr_username" || -n "$ghcr_token" ]]; then
    if [[ "$ALLOW_ANONYMOUS_FALLBACK" == "0" ]]; then
        echo "[ERROR] Both GHCR_USERNAME and GHCR_TOKEN are required when GHCR_ALLOW_ANONYMOUS_FALLBACK=0." >&2
        exit 1
    fi
    warn "Incomplete GHCR credentials (both GHCR_USERNAME and GHCR_TOKEN are required); pulling ${IMAGE} anonymously."
else
    if [[ "$ALLOW_ANONYMOUS_FALLBACK" == "0" ]]; then
        echo "[ERROR] GHCR_USERNAME and GHCR_TOKEN are required when GHCR_ALLOW_ANONYMOUS_FALLBACK=0." >&2
        exit 1
    fi
    echo "[INFO] GHCR credentials not provided; pulling ${IMAGE} anonymously."
fi

if [[ "$authenticated" == "1" ]]; then
    if pull_image "authenticated"; then
        exit 0
    fi
    if [[ "$pull_needs_anonymous_fallback" == "1" ]]; then
        warn "Authenticated pull of ${IMAGE} was denied; clearing credentials and retrying anonymously."
        reset_docker_config
        if pull_image "anonymous"; then
            exit 0
        fi
    fi
    exit "$pull_exit_code"
else
    if pull_image "anonymous"; then
        exit 0
    fi
    exit "$pull_exit_code"
fi
