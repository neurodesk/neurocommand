#!/usr/bin/env bash
set -euo pipefail

# Lmod 6.6 serializes cached help text as a Lua [[...]] long string. Break up
# every consecutive `]]` run (including `]]]`, etc.) so `ml av` can parse the cache.
sed -e ':loop' -e 's/]]/] ]/g' -e 't loop' "$@"
