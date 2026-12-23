#!/usr/bin/env bash
set -e

echo "checking if neurodesk installs and a containers gets downloaded correctly"

echo "python version is ... "
python --version
echo "singularity version is ... "
singularity --version
echo "where am I"
pwd
bash run_transparent_singularity.sh --container itksnap_3.8.0_20201208.simg


# check if container file exists
if [ -f /home/runner/work/transparent-singularity/transparent-singularity/itksnap_3.8.0_20201208.simg ]; then
    echo "[DEBUG]: Container file exists"
else 
    echo "[DEBUG]: Container file does not exist! Something went wrong when downloading."
    exit 1
fi

# check if transparent singularity generated executable output file:
FILE="/home/runner/work/transparent-singularity/transparent-singularity/itksnap"
if [ -f $FILE ];then
    echo "[DEBUG]: $FILE exists."
else
    echo "[DEBUG]: $FILE doesn't exist. Something went wrong with transparent singularity. "
    exit 1
fi

# verify module file exists, then test ts_uninstall.sh end-to-end on the real container
repo_dir="$(pwd -P)"
module_file="${repo_dir}/../modules/itksnap/3.8.0.lua"
if [[ ! -f "$module_file" ]]; then
    echo "[DEBUG]: Expected module file $module_file does not exist."
    exit 1
fi

uninstall_stderr="$(mktemp)"
trap 'rm -f "$uninstall_stderr"' EXIT

./ts_uninstall.sh 2>"$uninstall_stderr"
if [[ -s "$uninstall_stderr" ]]; then
    echo "[DEBUG]: Unexpected stderr from ts_uninstall.sh:"
    cat "$uninstall_stderr" >&2
    exit 1
fi

for removed in \
    "${repo_dir}/itksnap_3.8.0_20201208.simg" \
    "${repo_dir}/itksnap" \
    "${repo_dir}/commands.txt" \
    "${repo_dir}/commands_raw.txt" \
    "${repo_dir}/env.txt" \
    "${repo_dir}/activate_itksnap_3.8.0_20201208.simg.sh" \
    "${repo_dir}/deactivate_itksnap_3.8.0_20201208.simg.sh" \
    "$module_file"
do
    if [[ -e "$removed" || -L "$removed" ]]; then
        echo "[DEBUG]: Expected $removed to be removed by ts_uninstall.sh."
        exit 1
    fi
done

# repeat uninstall should remain clean and idempotent
./ts_uninstall.sh 2>"$uninstall_stderr"
if [[ -s "$uninstall_stderr" ]]; then
    echo "[DEBUG]: Unexpected stderr from repeat ts_uninstall.sh:"
    cat "$uninstall_stderr" >&2
    exit 1
fi
echo "[DEBUG]: ts_uninstall.sh cleanly removed all installed artifacts."
