# syntax=docker/dockerfile:1.7
#
# Minimal builder image for generating pre-built Lmod system spider caches for CVMFS.
# Each distro release ships a different Lmod version whose spider cache schema must
# match its consumers (Lmod 6.6 -> moduleT.lua; Lmod 8.6.19 -> spiderT.lua with mrcT;
# Lmod 8.7.60 -> spiderT.lua with mrcMpathT).

ARG BASE_IMAGE=ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
FROM ${BASE_IMAGE}

ARG EXPECTED_LMOD_VERSION
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install --yes --no-install-recommends lmod tcl ca-certificates \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && bash -c 'set -eo pipefail; \
        source /usr/share/lmod/lmod/init/bash; \
        set -u; \
        echo "Installed LMOD_VERSION=${LMOD_VERSION:-<unset>}"; \
        test -n "${EXPECTED_LMOD_VERSION:-}"; \
        test "${LMOD_VERSION:-}" = "$EXPECTED_LMOD_VERSION"; \
        test -x /usr/share/lmod/lmod/libexec/spider; \
        test -f /usr/share/lmod/lmod/init/bash; \
        command -v tclsh >/dev/null; \
        command -v lua >/dev/null || command -v lua5.4 >/dev/null || command -v lua5.3 >/dev/null || command -v lua5.2 >/dev/null'
