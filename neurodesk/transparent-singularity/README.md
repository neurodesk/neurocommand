This project allows to use singularity containers transparently on HPCs, so that an application inside the container can be used without adjusting any scripts or pipelines (e.g. nipype). 

_Information on the **Neurodesk** project is available at [neurodesk.github.io](https://neurodesk.github.io)_

_Information on **Transparent Singularity** is available at [neurodesk.github.io/developers/transparent_singularity](https://neurodesk.github.io/developers/architecture/transparent_singularity)_

See the [Transparent Singularity setup guide](https://neurodesk.org/developers/architecture/transparent-singularity/) for bind path examples for Apptainer and SingularityCE.

## Regenerate wrappers and modulefiles offline

Run the generator copied into an installed container directory:

```bash
bash "/new/container root/fsl_6.0.7.18_20250928/run_transparent_singularity.sh" \
  --container fsl_6.0.7.18_20250928.simg --refresh
```

The image, nonempty `commands.txt`, and `env.txt` must already exist beside the
script. Refresh uses `README.md` when present. It regenerates the wrappers,
activation scripts, Lua modulefile, and extensionless Tcl modulefile without
network access or image execution. It rejects `--unpack true`.

For an installed Neurocommand tree, prefer `fetch_containers.sh NAME VERSION DATE
--refresh` so the current helper scripts and manual snippets are copied first.
Both generated modulefiles expose command metadata and `DEPLOY_ENV_` variables.
Manual Lua snippets remain in `manual_module_files/`; Tcl snippets live in
`manual_module_files/tcl/`. Freesurfer and MATLAB have snippets in both formats.

### Runtime policy and portable deployments

Generated wrappers use the adjacent `container_runtime.sh`. Set
`NEURODESK_CONTAINER_RUNTIME` to an executable name or path to choose a runtime.
Otherwise Neurodesk prefers Apptainer, then Singularity. An invalid explicit
choice fails. `NEURODESK_CONTAINER_LOG_LEVEL` accepts `quiet` (default), `normal`,
or `debug` for all runtime operations.

`NEURODESK_GPU=auto` preserves explicitly set `APPTAINER_NV` and `SINGULARITY_NV`,
including zero or empty values. With neither set, an NVIDIA driver enables GPU
support. `on` enables both namespaces; `off` clears them in the child process,
removes legacy `--nv`, and passes `--no-nv`. The parent environment is unchanged.
DISPLAY, a valid XAUTHORITY file, native binds, custom temporary directories and
command arguments remain available. `neurodesk_singularity_opts` retains its
legacy whitespace splitting; embedded shell quoting is not interpreted.

Wrappers resolve their image beside themselves. Lua and Tcl modulefiles derive
paths from their canonical or category publication location. Move or mount the
complete tree, then `module use /new/root/containers/modules`, or use a category
under `/new/root/neurodesk-modules`. `NEURODESK_CVMFS_ROOT` configures external
CVMFS discovery, default `/cvmfs/neurodesk.ardc.edu.au`; local and copied module
trees retain their own root. Loading and running an existing deployment never
regenerates files or downloads an image.

For `fsl/6.0.7.23`, loading the module also opens an optional startup trigger.
On a client with CVMFS file bundles enabled, this starts asynchronous prefetching
of FSL GUI and FSLeyes startup files. The publisher records and publishes that
bundle separately; see [FSL startup bundle publication](../../docs/cvmfs-prefetch.md).

Offline `--refresh` reads saved inventories and requires no runtime. Recognized
historical wrappers migrate; custom, disabled, symlink and non-executable targets
remain intact. Generated modulefiles carry a content checksum. Custom edits are
preserved and reported; refreshed generated metadata can advance without
mistaking a catalog update for an administrator edit. Activation scripts now
modify the current shell only. Persistent activation is an explicit command in
your own shell startup file, for example `source /new/path/activate_IMAGE.sh`.

### Reconciliation and concurrent writers

Run the modulefile and wrapper reconcilers with exclusive access to their target
files, or coordinate all writers to prevent overlapping edits. Both reconcilers
check the complete plan before writing and recheck each target before its write.
Those snapshot checks detect changes made before the recheck; they are not an
atomic compare-and-swap with the subsequent replacement or deletion. An edit
between the final check and the write can still be lost. If a later check fails,
earlier successful writes remain applied; rerun reconciliation after resolving
the competing edit. The deployment lockfile does not establish this prerequisite
for every writer.

## Publisher verification

Pass `--verify-sif /absolute/path/to/verifier` before the release name to
check the original file after retrieval and before unpacking or execution.
The executable receives the release ID without the extension and the absolute
path to the local SIF. Exit zero to accept it. The publisher sets
`CVMFS_VERIFY_SIGNATURES=true` to reject invocations missing the verifier.
This mode checks local files too, skips unpacked CVMFS caches and refuses
symlinks, refreshes and conversion from Docker images.
