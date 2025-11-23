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
- `--no-color` to disable ANSI colors in the text UI (handy when piping output).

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

### Ghostty extras

When the tool is launched inside [Ghostty](https://ghostty.org/) (detected via
`TERM=xterm-ghostty`, `TERM_PROGRAM=Ghostty`, or the `GHOSTTY_*` environment
variables), the text UI takes advantage of its VT features:

- Announces the working directory via `OSC 7` so tab proxies and quick-terminal
  jump targets stay accurate.
- Updates the window/tab title with the total snapshot size using `OSC 2`.
- Turns recipe tips (Disk Utility, `tmutil`) into clickable hyperlinks through
  `OSC 8`.
- Shows a native Ghostty progress bar via the ConEmu-compatible `OSC 9;4`
  sequence while volumes are being scanned.
- Rings a `BEL` alert when stale Time Machine snapshots are detected so the
  Ghostty tab badge/notification draws attention.

All sequences follow the [control sequence reference](https://ghostty.org/docs/vt/reference)
and fall back silently in other terminals.

### Example

```
$ python3 tm_snapshot_usage.py
Volumes overview
----------------
Volume                 Local snapshots      Capacity used  Available     Utilization  Flags
------------------------------------------------------------------------------------------
/                      2.3 GiB (3)          25.6 GiB       114.4 GiB     18.3%        —
/System/Volumes/Data   1.1 GiB (2)          128.8 GiB      81.2 GiB      61.3%        STALE×1

Totals
------
  Snapshot space: 3.4 GiB (2 volume(s)); Snapshots: 5 (2 volume(s))

Snapshot details
----------------
/
  Snapshot breakdown:
    - Time Machine: 3 snapshot(s) (2025-11-22 to 2025-11-23)
    ! 1 Time Machine snapshot(s) older than 24h
      Tip: Delete old snapshots with Disk Utility or `tmutil thinlocalsnapshots /System/Volumes/Data`.

Note: This utility reads from `diskutil apfs listVolumeUsage -plist`.
If output is empty or missing, try running with sudo on a real macOS host.
```
