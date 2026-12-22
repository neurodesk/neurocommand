#!/usr/bin/env bash
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
   echo "[ERROR] ts_uninstall.sh must be executed, not sourced." >&2
   return 1
fi

set -uo pipefail

_script="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s\n' "${BASH_SOURCE[0]}")"
_base="$(cd -P -- "$(dirname -- "$_script")" && pwd -P)" || exit 1
[[ -n "$_base" ]] || exit 1

_ts_status=0
_ts_exit() {
   local rc=$?
   if [[ $_ts_status -ne 0 ]]; then
      exit "$_ts_status"
   fi
   exit "$rc"
}
trap _ts_exit EXIT

if [[ -f "$_base/commands.txt" ]]; then
   while IFS= read -r executable || [[ -n "$executable" ]]; do
      if [[ -z "$executable" || "$executable" == "." || "$executable" == ".." || "$executable" == */* ]]; then
         continue
      fi
      echo "$executable"
      rm -f -- "$_base/$executable" || _ts_status=1
   done < "$_base/commands.txt"
fi

shopt -s nullglob
for _path in "$_base"/activate* "$_base"/deactivate* "$_base"/*.simg "$_base"/*.sif; do
   if [[ -d "$_path" && ! -L "$_path" ]]; then
      chmod -R u+w -- "$_path" 2>/dev/null || true
   fi
   rm -rf -- "$_path" || _ts_status=1
done
shopt -u nullglob

rm -f -- "$_base/commands.txt" "$_base/commands_raw.txt" "$_base/env.txt" "$_base/ts_uninstall.sh.tmp" || _ts_status=1
