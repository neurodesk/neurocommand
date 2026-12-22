#!/bin/sh
# Sourced from /etc/profile.d/ in interactive login shells (including POSIX sh /
# dash), and from /etc/bash.bashrc so non-login bash invocations (jupyter
# kernels, `bash -c ...`) also see it. Keep this file strictly POSIX-sh clean.
# Re-runs MODULEPATH/CVMFS detection on every source so new shells pick up
# CVMFS after a deferred mount completes.

if [ -z "${NEURODESK_ENV_SOURCED:-}" ]; then
    export NEURODESK_ENV_SOURCED=1
    : "${NB_USER:=${USER:-}}"
    : "${USER:=${NB_USER:-}}"
    export NB_USER USER
fi

export NEURODESKTOP_LOCAL_CONTAINERS="${NEURODESKTOP_LOCAL_CONTAINERS:-/neurodesktop-storage/containers}"
export OFFLINE_MODULES="${NEURODESKTOP_LOCAL_CONTAINERS}/modules/"
export CVMFS_MODULES=/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules/
NEURODESK_LMOD_RC=/cvmfs/neurodesk.ardc.edu.au/lmod-cache/lmodrc.lua

_neurodesk_remove_lmod_rc() {
    _nd_target="$1"
    [ -n "${LMOD_RC:-}" ] || return 0
    _nd_filtered=""
    _nd_rest="${LMOD_RC}:"
    while [ -n "$_nd_rest" ]; do
        _nd_entry="${_nd_rest%%:*}"
        _nd_rest="${_nd_rest#*:}"
        [ -n "$_nd_entry" ] || continue
        if [ "$_nd_entry" != "$_nd_target" ]; then
            _nd_filtered="${_nd_filtered:+${_nd_filtered}:}${_nd_entry}"
        fi
    done
    if [ -n "$_nd_filtered" ]; then
        export LMOD_RC="$_nd_filtered"
    else
        unset LMOD_RC
    fi
    unset _nd_target _nd_filtered _nd_rest _nd_entry
}

_neurodesk_configure_lmod_rc() {
    _nd_cfg_target="$1"
    if [ "${NEURODESK_LMOD_SYSTEM_CACHE:-1}" = "0" ] || [ ! -r "$_nd_cfg_target" ]; then
        _neurodesk_remove_lmod_rc "$_nd_cfg_target"
        unset _nd_cfg_target
        return 0
    fi
    case ":${LMOD_RC:-}:" in
        *":${_nd_cfg_target}:"*)
            ;;
        "::")
            export LMOD_RC="$_nd_cfg_target"
            ;;
        *)
            # Lmod 6 reads LMOD_RC as a single filename, whereas Lmod 8+ splits on ':'.
            # Only append when Lmod 8+ is confirmed; otherwise preserve the existing value.
            case "${LMOD_VERSION:-}" in
                [89].*|[1-9][0-9].*)
                    export LMOD_RC="${LMOD_RC}:${_nd_cfg_target}"
                    ;;
            esac
            ;;
    esac
    unset _nd_cfg_target
}

# Nudge autofs so a lazily-mounted CVMFS becomes visible to the `-d` check.
ls "$CVMFS_MODULES" >/dev/null 2>&1 || true

# Each <category> subdir of CVMFS_MODULES becomes its own MODULEPATH entry so
# Lmod presents modules as `<tool>/<version>` (transparent-singularity layout).
if [ -d "$CVMFS_MODULES" ]; then
    cvmfs_expanded=""
    for _neurodesk_dir in "${CVMFS_MODULES}"*/; do
        [ -d "$_neurodesk_dir" ] || continue
        _neurodesk_trimmed="${_neurodesk_dir%/}"
        cvmfs_expanded="${cvmfs_expanded:+${cvmfs_expanded}:}${_neurodesk_trimmed}"
    done
    unset _neurodesk_dir _neurodesk_trimmed
    if [ -n "$cvmfs_expanded" ]; then
        if [ -d "$OFFLINE_MODULES" ]; then
            export MODULEPATH="${OFFLINE_MODULES}:${cvmfs_expanded}"
        else
            export MODULEPATH="${cvmfs_expanded}"
        fi
        export CVMFS_DISABLE=false
        _neurodesk_configure_lmod_rc "$NEURODESK_LMOD_RC"
    else
        export MODULEPATH="${OFFLINE_MODULES}"
        export CVMFS_DISABLE=true
        _neurodesk_remove_lmod_rc "$NEURODESK_LMOD_RC"
    fi
    unset cvmfs_expanded
else
    export MODULEPATH="${OFFLINE_MODULES}"
    export CVMFS_DISABLE=true
    _neurodesk_remove_lmod_rc "$NEURODESK_LMOD_RC"
fi
unset -f _neurodesk_configure_lmod_rc _neurodesk_remove_lmod_rc
unset NEURODESK_LMOD_RC

# Apptainer needs to see host-side dirs that contain user data and the CVMFS tree.
export APPTAINER_BINDPATH=/data,/mnt,/neurodesktop-storage,/tmp,/cvmfs
export APPTAINERENV_SUBJECTS_DIR="${HOME}/freesurfer-subjects-dir"
export MPLCONFIGDIR="${HOME}/.config/matplotlib-mpldir"

# One-time interactive banner.
_neurodesk_interactive=0
case "$-" in
    *i*) _neurodesk_interactive=1 ;;
    *) [ -t 1 ] && _neurodesk_interactive=1 ;;
esac
if [ -z "${NEURODESK_MSG_SHOWN:-}" ] && [ -f '/usr/share/module.sh' ] && [ "$_neurodesk_interactive" -eq 1 ]; then
    export NEURODESK_MSG_SHOWN=1
    if [ -d "${OFFLINE_MODULES}" ] && [ -d "${CVMFS_MODULES}" ]; then
        echo "Local containers in $OFFLINE_MODULES take priority over CVMFS."
    fi
    echo 'Run "ml av" to list available modules, then "ml <tool>/<version>" to load one.'
    if [ "$CVMFS_DISABLE" = "true" ]; then
        echo "CVMFS not yet available. Falling back to ${OFFLINE_MODULES} (CVMFS picked up automatically once mounted)."
        [ ! -d "${OFFLINE_MODULES}" ] && echo "No local containers downloaded yet."
    fi
fi
unset _neurodesk_interactive
