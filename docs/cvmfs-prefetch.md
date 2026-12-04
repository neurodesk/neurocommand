# Publish CVMFS startup file bundles

Containers can declare CVMFS file-bundle startup profiles via the recipe's
`prefetch` section in NeuroContainers, which bakes a normalized manifest into
the image at `/.neurodesk/prefetch.json`. For backward compatibility, legacy
`fsl/6.0.7.23` builds without `/.neurodesk/prefetch.json` still use the built-in
`fsl` and `fsleyes` GUI profiles.

Each profile supports two trigger modes:

- **Command trigger (`command`, default):** publishes `.cvmfsbundle-<command>`
  beside the existing command wrapper `<command>` in the installed container
  directory. Invoking `<command>` automatically triggers CVMFS prefetching
  without modifying modulefiles or over-prefetching GUI libraries for CLI users.
- **Module trigger (`module`):** publishes `.neurodesk-startup` and
  `.cvmfsbundle-.neurodesk-startup` beside the installed container, and causes
  `artifact_renderer.py` to emit the load-only trigger open hook in Lua and Tcl
  modulefiles. Module load starts prefetching asynchronously and does not wait
  for transfers to complete.

## Ordering and CVMFS 2.14.2 queue budget

CVMFS 2.14.2's bundle dispatcher (`cvmfs/bundle_mgr.cc`, `TrySendPath`) writes
a 12-byte header (4-byte `Command` + 8-byte `size_t` length on 64-bit Linux)
plus each UTF-8 dependency path into a shared non-blocking 64 KiB Linux pipe
and drops paths on `EAGAIN`. To keep published paths inside the queue and avoid
dropping late dependencies:

- Dependencies are recorded and published in **execution and first-open order**
  (host wrappers, Apptainer bootstrap, dynamic loader, then traced files with
  their `#!` interpreters), never re-sorted alphabetically.
- Multi-profile `.neurodesk-startup` bundles interleave profiles round-robin so
  each declared startup command shares the head of the queue.
- Each bundle defaults to a **48 KiB per-bundle pipe queue estimate**
  (`DEFAULT_MAX_QUEUE_BYTES`, accounting for 12 bytes of framing per path) and a
  **1 GiB payload byte cap** (`MAX_BUNDLE_BYTES`). Profiles can tighten or adjust
  `max_files`, `max_bytes`, and `max_queue_bytes` (up to `61440` bytes to keep
  headroom inside the shared 64 KiB pipe) in `/.neurodesk/prefetch.json`.

## Prepare the publisher

Use CVMFS publisher and client version `2.14.1` or later (the 64 KiB pipe queue
budget specifically targets CVMFS `2.14.2`'s non-blocking dispatcher). The
publisher needs Python 3 and Apptainer or Singularity. Containers with `gui`
profiles also need `xvfb-run`, `Xvfb`, `xauth`, and `xwininfo`; `cli`-only
profiles do not require X11 tools. Target images must include `strace`.
`NEURODESK_CONTAINER_RUNTIME` can select an explicit runtime executable.

On publishers without the X11 tools, including the Rocky Linux 10 publisher,
install the isolated profiling toolkit before running sync:

```bash
sudo bash cvmfs/install_prefetch_tools.sh
```

The installer builds a small Apptainer image from `cvmfs/prefetch_x11.def`,
using a Debian base pinned by digest and packages from the dated Debian snapshot
in the definition. It installs and tests Xvfb, X11 utilities, and software
OpenGL under `/opt/neurodesk-prefetch`. Host packages are unchanged. The
publisher automatically uses this toolkit when native tools are missing.
`NEURODESK_PREFETCH_TOOLS` can select another toolkit prefix.

Installed images must be unpacked directories with `commands.txt`, `env.txt`,
`container_runtime.sh`, and wrappers for every declared profile command. For
each `(tool, version)` pair in `cvmfs/log.txt`, the publisher considers only
the newest `builddate` and never falls back to an older build if the latest
installation is missing.

## Publish bundles

Stratum 0 runs `cvmfs/sync_containers_to_cvmfs.sh` from
`NeuroDesk/neurocontainers`, which invokes this repository's authoritative
`cvmfs/prefetch_filebundles.py`. After installing containers and reconciling
modules and wrappers, it checks all declared startup bundles across the merged
domain catalog. If any bundle is missing or stale, it opens a transaction,
records the needed profiles, and publishes the manifests and any module
triggers.

- **GUI profiles** run on a private virtual display with software OpenGL, wait
  up to `timeout_seconds` (default `45`) for `window_title` to appear, settle
  for `settle_seconds` (default `2.0`), and then stop the process group.
- **CLI profiles** run `[command, *args]` under `strace` with no X display and
  require exit code `0` within `timeout_seconds`.

Temporary, virtual filesystem, and home-directory paths are excluded. Every
referenced path must resolve to a regular non-symlink file inside the container
directory. Output paths are validated before any capture or write, and obsolete
`.cvmfsbundle-*` or `.neurodesk-startup` artifacts are removed automatically
when a build opts out (`enabled: false`) or removes a profile or trigger.

Failures are isolated per container: if one container has an invalid manifest,
missing `strace`, or failed capture, it is logged and skipped while healthy
containers still publish. With `--failure-state-dir DIRECTORY` (outside CVMFS)
and `--retry-minutes N` (default `360`), a failed container is recorded with a
fingerprint of its `/.neurodesk/prefetch.json` and the publisher scripts so
later sync runs skip all work for that image (including obsolete artifact
cleanup) until the retry window expires, the manifest or publisher scripts
change, or `--refresh` / `--retry-minutes 0` is passed. Fatal host, CLI,
repository, or artifact write/unlink errors are never recorded in per-image
backoff.

Exit codes in publish mode:

- `0`: all healthy containers succeeded with no errors (including when failed
  containers were skipped via backoff).
- `3`: healthy bundles were published and at least one other container failed
  (`sync_containers_to_cvmfs.sh` publishes the healthy transaction).
- `4`: isolated per-container failures occurred with no healthy updates written
  (`sync_containers_to_cvmfs.sh` aborts the empty transaction and continues).
- `2`: fatal CLI, repository, host prerequisite, or artifact write/unlink error
  (`sync_containers_to_cvmfs.sh` aborts the transaction, finishes LXDE menus,
  and exits `2` at the end of the run).

A published profile is reused for its immutable container build. To record
startup again for a specific build (or all builds without `--only`), run these
commands from the Neurocommand checkout with exclusive access to the publisher
transaction:

```bash
cvmfs_server transaction neurodesk.ardc.edu.au
python3 cvmfs/prefetch_filebundles.py \
  --repo-root /cvmfs/neurodesk.ardc.edu.au \
  --log cvmfs/log.txt --only fsl/6.0.7.24 --refresh
cvmfs_server publish neurodesk.ardc.edu.au
```

Publish only after the Python command succeeds (exit `0` or `3`). If it exits
`4` or `2`, run `cvmfs_server abort -f neurodesk.ardc.edu.au`.

For diagnosis and read-only testing:

- `--output-root DIRECTORY` reads unpacked images from `--repo-root` without
  mutating it, computes `/containers/<image>/...` dependency paths against
  `--repo-root`, and stages `.cvmfsbundle-*` / `.neurodesk-startup` under
  `DIRECTORY/containers/<image>/` (obsolete artifacts already present in
  `--repo-root` are never modified or removed under `--output-root`).
- `--traces DIRECTORY` imports existing `<command>.trace` files for a single
  container or `<image_dir>/<command>.trace` directories when publishing
  multiple containers, recorded with
  `strace -f -qq -yy -s 4096 -e trace=?open,openat,?openat2,execve`.
- `--check` performs no writes to `--repo-root`, launches no containers, and
  scans every latest log entry. Its exit codes are `0` for no pending change,
  `1` when at least one healthy bundle needs publication or cleanup, `4` for
  isolated per-container inspection errors with no healthy pending work, and
  `2` for a fatal CLI, repository, or host error.

## Enable the client before mounting

The Neurocommand Docker image installs
[`docker/cvmfs/neurodesk.ardc.edu.au.local`](../docker/cvmfs/neurodesk.ardc.edu.au.local)
as `/etc/cvmfs/config.d/neurodesk.ardc.edu.au.local`. This repository override
enables `CVMFS_PREFETCH_FILEBUNDLES=yes` without changing the downloaded
Neurodesktop defaults or the generated server ranking.

For other clients, set `CVMFS_PREFETCH_FILEBUNDLES=yes` in
`/etc/cvmfs/default.local` or the repository's `.local` configuration before
mounting. An existing mount needs an unmount and fresh mount to read the option.

## Verify a published trigger

After publication reaches a client, check either a wrapper trigger or a module
trigger on that mount:

```bash
attr -g bundle_trigger \
  /cvmfs/neurodesk.ardc.edu.au/containers/fsl_6.0.7.23_20261013/fsleyes
attr -g bundle_trigger \
  /cvmfs/neurodesk.ardc.edu.au/containers/fsl_6.0.7.23_20261013/.neurodesk-startup
```

The attribute must report `1`. Lua and Tcl modulefiles open `.neurodesk-startup`
only while loading; help, show, spider, and unload do not start prefetching. A
missing trigger leaves ordinary module loading available, including on local
SIF deployments and older clients.

See the [CVMFS file-bundle documentation](https://cvmfs.readthedocs.io/en/2.14/cpt-file-bundles/)
and [2.14.1 release notes](https://cvmfs.readthedocs.io/en/2.14/cpt-releasenotes/).
