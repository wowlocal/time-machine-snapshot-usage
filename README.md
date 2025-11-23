## APFS Time Machine Snapshot Usage

Lightweight macOS helper to see how much space APFS Time Machine local snapshots
("System Data" in Storage) are using.

### Usage

```bash
python3 tm_snapshot_usage.py
```

Options:
- `-v /path` / `--volume /path` to inspect a specific APFS volume (repeatable).
- `--json` for machine-readable output.
- `--debug` to print verbose logging to stderr (useful for troubleshooting).

By default it checks `/` and `/System/Volumes/Data` if they exist.

### What it does

The script wraps `diskutil apfs listVolumeUsage -plist` and extracts the
`CapacityInUseByLocalSnapshots` field plus snapshot count when available. If
your macOS build lacks the `listVolumeUsage` verb, it falls back to parsing
`diskutil apfs list -plist` and, if needed, `diskutil apfs listSnapshots -plist`
to sum snapshot sizes. On some macOS releases `listSnapshots` does not report
sizes; in that case the tool will show a snapshot count and mark the size as
unavailable. When that happens the script now approximates the “System Data”
contribution using container-level space accounting and labels the result as an
estimate. It also breaks down snapshots by type (Time Machine vs. macOS update),
highlights those older than 24 hours (which should normally have been thinned
already), and surfaces whether they are “dataless”. This mirrors the
recommendations in *Why did that macOS upgrade take so much space?* so that you
can quickly see whether lingering snapshots are to blame before hunting down
other large files with tools like DaisyDisk.

The utility still tries to pick the right system/data volume even when mount
points are missing from the plist. Run with `sudo` if `diskutil` refuses to
provide usage data.

If you still see errors, ensure the DiskManagement framework is available (a
common issue in restricted shells/containers). The command must run on macOS
with APFS.

### Example

```
$ python3 tm_snapshot_usage.py
Volume: /
  Local snapshots: 2.3 GB (3 snapshot(s))
  Capacity used by volume: 25.6 GB
  Capacity available:     114.4 GB
  Utilization:             18.3% of 140.0 GB

Note: This utility reads from `diskutil apfs listVolumeUsage -plist`.
If output is empty or missing, try running with sudo on a real macOS host.
```
