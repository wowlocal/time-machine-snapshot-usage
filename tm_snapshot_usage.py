#!/usr/bin/env python3
"""
tm_snapshot_usage.py

Utility for macOS to report how much space APFS Time Machine local snapshots
(shown in System Settings as "System Data") are consuming.

It wraps `diskutil apfs listVolumeUsage -plist` to extract the
`CapacityInUseByLocalSnapshots` metric for the root and data volumes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote


DEFAULT_VOLUMES = ["/", "/System/Volumes/Data"]
logger = logging.getLogger("tm_snapshot_usage")
MIN_VALID_SNAPSHOT_BYTES = 4096  # Ignore unrealistically tiny parsed sizes.
SNAPSHOT_TM_PREFIX = "com.apple.TimeMachine."
SNAPSHOT_OS_UPDATE_PREFIX = "com.apple.os.update"
TM_TIMESTAMP_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})-(\d{6})")
DISK_UTILITY_DOC_URL = "https://support.apple.com/guide/disk-utility/welcome/mac"
TMUTIL_DOC_URL = "https://ss64.com/osx/tmutil.html"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_CYAN = "\033[36m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_MAGENTA = "\033[35m"
ANSI_RED = "\033[31m"
SECONDS_IN_DAY = 24 * 3600


@dataclass
class SnapshotDetail:
    name: str
    kind: str  # "time_machine", "os_update", "other"
    timestamp: Optional[datetime]
    dataless: bool = False


@dataclass
class SnapshotUsage:
    volume: str
    snapshot_bytes: Optional[int]
    snapshot_count: Optional[int]
    capacity_bytes: Optional[int]
    available_bytes: Optional[int]
    error: Optional[str] = None
    is_estimate: bool = False  # True if snapshot_bytes is estimated, not exact
    snapshot_details: List[SnapshotDetail] | None = None

    @property
    def total_bytes(self) -> Optional[int]:
        if self.capacity_bytes is not None and self.available_bytes is not None:
            return self.capacity_bytes + self.available_bytes
        return None


class TerminalUX:
    """
    Tiny helper that emits Ghostty-friendly control sequences when available.
    Falls back silently when stdout is not a TTY or when we cannot detect Ghostty.
    """

    ST = "\033\\"
    BEL = "\a"

    def __init__(self, disable_sequences: bool = False) -> None:
        self.term = os.environ.get("TERM", "")
        self.term_program = os.environ.get("TERM_PROGRAM", "")
        self.resources_dir = os.environ.get("GHOSTTY_RESOURCES_DIR")
        self.tmux = os.environ.get("TMUX")
        self.stdout = getattr(sys, "stdout", None)
        stdout_is_tty = bool(self.stdout and self.stdout.isatty())
        self.enabled = stdout_is_tty and not disable_sequences
        self.is_ghostty = (
            self.term == "xterm-ghostty"
            or (self.term_program or "").lower() == "ghostty"
            or bool(self.resources_dir)
        )
        self._ghostty_sequences_enabled = self.enabled and self.is_ghostty

    def _wrap_for_tmux(self, seq: str) -> str:
        if not self.tmux:
            return seq
        return f"\033Ptmux;{seq}\033\\"

    def osc(self, payload: str) -> str:
        if not self._ghostty_sequences_enabled:
            return ""
        seq = f"\033]{payload}{self.ST}"
        return self._wrap_for_tmux(seq)

    def emit(self, data: str) -> None:
        if not data or not self._ghostty_sequences_enabled:
            return
        assert self.stdout is not None
        self.stdout.write(data)
        self.stdout.flush()

    def set_window_title(self, title: str) -> None:
        if not title:
            return
        self.emit(self.osc(f"2;{title}"))

    def announce_working_directory(self, path: Optional[str] = None) -> None:
        if not self.is_ghostty:
            return
        cwd = path or os.getcwd()
        hostname = socket.gethostname()
        encoded = quote(cwd, safe="/")
        self.emit(self.osc(f"7;file://{hostname}{encoded}"))

    def hyperlink(self, url: str, label: str) -> str:
        if not self._ghostty_sequences_enabled or not url:
            return label
        start = self.osc(f"8;;{url}")
        end = self.osc("8;;")
        if not start or not end:
            return label
        return f"{start}{label}{end}"

    def ring_bell(self) -> None:
        if not self._ghostty_sequences_enabled:
            return
        self.emit(self._wrap_for_tmux(self.BEL))

    def update_progress(
        self,
        completed: int,
        total: int,
        state: str = "normal",
    ) -> None:
        """
        Emit ConEmu/Ghostty OSC 9;4 progress sequences.
        state: normal|error|indeterminate|paused
        """
        if not self._ghostty_sequences_enabled or total <= 0:
            return
        fraction = max(0.0, min(1.0, completed / float(total)))
        percent = int(round(fraction * 100))
        state_map = {
            "normal": "1",
            "error": "2",
            "indeterminate": "3",
            "paused": "4",
        }
        state_code = state_map.get(state, "1")
        payload = f"9;4;{state_code};{percent}"
        self.emit(self.osc(payload))

    def clear_progress(self) -> None:
        if not self._ghostty_sequences_enabled:
            return
        self.emit(self.osc("9;4;0"))


def _supports_color(disable: bool = False) -> bool:
    if disable or os.environ.get("NO_COLOR"):
        return False
    stream = getattr(sys, "stdout", None)
    return bool(stream and stream.isatty())


def _colorize(text: str, enabled: bool, *codes: str) -> str:
    if not enabled or not codes:
        return text
    prefix = "".join(codes)
    return f"{prefix}{text}{ANSI_RESET}"


def _visible_len(text: str) -> int:
    return len(ANSI_ESCAPE_RE.sub("", text))


def _pad_cell(text: str, width: int) -> str:
    padding = max(0, width - _visible_len(text))
    return text + (" " * padding)


def _format_row(cells: Iterable[str], widths: List[int]) -> str:
    return "  ".join(_pad_cell(cell, widths[idx]) for idx, cell in enumerate(cells))


def _analyze_snapshot_details(details: Optional[List[SnapshotDetail]]) -> dict[str, object]:
    detail_list = details or []
    tm_details = [d for d in detail_list if d.kind == "time_machine"]
    os_update_details = [d for d in detail_list if d.kind == "os_update"]
    other_details = [d for d in detail_list if d.kind == "other"]
    now = datetime.now()

    def _summarize(items: List[SnapshotDetail]) -> dict[str, object]:
        timestamps = [d.timestamp for d in items if d.timestamp]
        return {
            "count": len(items),
            "oldest": min(timestamps) if timestamps else None,
            "newest": max(timestamps) if timestamps else None,
            "dataless": sum(1 for d in items if d.dataless),
        }

    stale_tm = sum(
        1
        for d in tm_details
        if d.timestamp and (now - d.timestamp).total_seconds() > SECONDS_IN_DAY
    )

    return {
        "groups": {
            "Time Machine": _summarize(tm_details),
            "macOS update": _summarize(os_update_details),
            "Other": _summarize(other_details),
        },
        "has_details": bool(detail_list),
        "stale_tm": stale_tm,
        "dataless_total": sum(1 for d in detail_list if d.dataless),
    }


def human_size(num_bytes: int) -> str:
    # Format bytes using binary units.
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{num_bytes} B"


def run_diskutil(command: Iterable[str]) -> bytes:
    logger.debug("Running command: %s", " ".join(command))
    try:
        result = subprocess.run(
            list(command),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.stderr:
            logger.debug(
                "Command stderr: %s",
                result.stderr.decode("utf-8", "replace").strip(),
            )
        return result.stdout
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", "replace").strip()
        stdout = exc.stdout.decode("utf-8", "replace").strip()
        msg_parts = []
        if stderr:
            msg_parts.append(stderr)
        if stdout:
            msg_parts.append(f"stdout: {stdout}")
        if not msg_parts:
            msg_parts.append(str(exc))
        msg_parts.append(
            "diskutil may require sudo or full DiskManagement access, "
            "or your macOS version may not support this verb."
        )
        raise RuntimeError(" | ".join(msg_parts)) from exc


def extract_usage_block(plist_data: Dict) -> Dict:
    """
    `diskutil apfs listVolumeUsage -plist` returns slightly different shapes
    across macOS releases. This helper finds the inner usage dictionary that
    contains the snapshot metrics.
    """
    if not isinstance(plist_data, dict):
        return {}

    for key in ("APFSVolumeUsage", "VolumeUsage"):
        if key in plist_data and isinstance(plist_data[key], dict):
            return plist_data[key]
    return plist_data


def _normalize_mountpoint(mp: Optional[str]) -> Optional[str]:
    if not mp:
        return None
    mp = mp.rstrip("/") or "/"
    return os.path.realpath(mp)


def calculate_snapshot_overhead(container: Dict) -> Optional[int]:
    """
    Estimate snapshot overhead by analyzing container space accounting.
    This is an approximation since APFS uses copy-on-write.

    The formula is:
    snapshot_overhead ≈ (CapacityCeiling - CapacityFree) - sum(volume CapacityInUse)
    """
    try:
        capacity_ceiling = container.get("CapacityCeiling")
        capacity_free = container.get("CapacityFree")

        if capacity_ceiling is None or capacity_free is None:
            return None

        # Calculate total used space in container
        total_used = capacity_ceiling - capacity_free

        # Sum up all volumes' capacity in use
        volumes_total = 0
        volumes = container.get("Volumes", [])
        for vol in volumes:
            vol_used = vol.get("CapacityInUse")
            if vol_used is not None:
                volumes_total += vol_used

        # The difference is approximately the snapshot overhead
        # (plus some APFS metadata overhead)
        snapshot_overhead = total_used - volumes_total

        # Only return if the overhead is significant (>1MB) and positive
        if snapshot_overhead > 1048576:  # 1 MB
            logger.debug("Calculated snapshot overhead: container_used=%d, volumes_total=%d, overhead=%d",
                        total_used, volumes_total, snapshot_overhead)
            return snapshot_overhead

        return None
    except (TypeError, ValueError) as e:
        logger.debug("Error calculating snapshot overhead: %s", e)
        return None


def find_volume_in_list(plist_data: Dict, volume: str) -> Optional[Tuple[Dict, Dict]]:
    """
    Find volume in the list output and return both the volume dict and its container dict.
    Returns (volume_dict, container_dict) or None if not found.
    """
    if not isinstance(plist_data, dict):
        return None

    target = _normalize_mountpoint(volume)
    system_candidate = None
    data_candidate = None
    snapshot_candidate = None
    system_container = None
    data_container = None
    snapshot_container = None

    containers = plist_data.get("Containers") or []
    for container in containers:
        logger.debug("Container keys: %s", list(container.keys()))
        # Log all capacity-related keys in container
        for key in container.keys():
            if "capacity" in key.lower() or "snapshot" in key.lower():
                logger.debug("  Container[%s] = %s", key, container[key])
        for vol in container.get("Volumes", []):
            mount = _normalize_mountpoint(vol.get("MountPoint"))
            roles = [r.lower() for r in (vol.get("Roles") or [])]
            has_snapshots = "CapacityInUseByLocalSnapshots" in vol

            if mount and target and mount == target:
                logger.debug("Matched volume %s by mountpoint %s", volume, mount)
                return (vol, container)
            if not system_candidate and "system" in roles:
                system_candidate = vol
                system_container = container
            if not data_candidate and "data" in roles:
                data_candidate = vol
                data_container = container
            if not snapshot_candidate and has_snapshots:
                snapshot_candidate = vol
                snapshot_container = container

    if target == "/" and system_candidate:
        return (system_candidate, system_container)
    if target and target.endswith("/System/Volumes/Data") and data_candidate:
        return (data_candidate, data_container)
    if snapshot_candidate:
        return (snapshot_candidate, snapshot_container)
    return None


def read_with_list_volume_usage(volume: str) -> Dict:
    logger.debug("Attempting listVolumeUsage for %s", volume)
    plist_bytes = run_diskutil(["diskutil", "apfs", "listVolumeUsage", "-plist", volume])
    plist_data = plistlib.loads(plist_bytes)
    return extract_usage_block(plist_data)


def read_with_list_fallback(volume: str) -> Dict:
    logger.debug("Falling back to list for %s", volume)
    plist_bytes = run_diskutil(["diskutil", "apfs", "list", "-plist"])
    plist_data = plistlib.loads(plist_bytes)
    result = find_volume_in_list(plist_data, volume)
    if not result:
        raise RuntimeError(f"Volume {volume} not found in `diskutil apfs list` output")
    vol_entry, container = result

    # Merge container-level snapshot info into volume data
    if container:
        logger.debug("Container-level keys: %s", list(container.keys()))
        # Check for snapshot info at container level
        for key in ["CapacityInUseBySnapshots", "CapacityInUseByLocalSnapshots", "CapacityInUseByAllSnapshots"]:
            if key in container and key not in vol_entry:
                logger.debug("Found %s in container: %s", key, container[key])
                vol_entry[key] = container[key]

        # Try to calculate snapshot overhead from container statistics
        snapshot_overhead = calculate_snapshot_overhead(container)
        if snapshot_overhead is not None:
            vol_entry["_CalculatedSnapshotOverhead"] = snapshot_overhead

    return vol_entry


def read_with_list_snapshots(volume: str) -> Dict:
    logger.debug("Reading listSnapshots (plist) for %s", volume)
    plist_bytes = run_diskutil(["diskutil", "apfs", "listSnapshots", "-plist", volume])
    plist_data = plistlib.loads(plist_bytes)
    if not isinstance(plist_data, dict):
        raise RuntimeError("Unexpected response from `diskutil apfs listSnapshots`")
    return plist_data


def read_with_list_snapshots_text(volume: str) -> str:
    # Fallback to text mode; some macOS builds omit sizes from the plist output.
    logger.debug("Reading listSnapshots (text) for %s", volume)
    raw = run_diskutil(["diskutil", "apfs", "listSnapshots", volume])
    return raw.decode("utf-8", "replace")


def read_with_tmutil(volume: str) -> Tuple[Optional[int], Optional[int], List[SnapshotDetail]]:
    """
    Use tmutil to get Time Machine snapshot information and sizes.
    Returns (total_bytes, snapshot_count, details).
    """
    logger.debug("Attempting to read snapshot info via tmutil for %s", volume)

    try:
        logger.debug("Running command: tmutil listlocalsnapshots %s", volume)
        result = subprocess.run(
            ["tmutil", "listlocalsnapshots", volume],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        logger.debug("tmutil listlocalsnapshots failed: %s", exc)
        return None, None, []

    output = result.stdout.decode("utf-8", "replace")
    logger.debug("tmutil listlocalsnapshots output: %s", output)

    details = _parse_tmutil_snapshot_output(output)
    if not details:
        logger.debug("No snapshots found via tmutil for %s", volume)
        return None, 0, []

    logger.debug("Found %d snapshot(s) via tmutil", len(details))

    total_size = 0
    sizes_found = 0
    for detail in details:
        try:
            logger.debug("Running command: tmutil calculatedrift %s", detail.name)
            drift_result = subprocess.run(
                ["tmutil", "calculatedrift", detail.name],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            drift_output = drift_result.stdout.decode("utf-8", "replace")
            logger.debug(
                "tmutil calculatedrift output (first 200 chars): %s",
                drift_output[:200],
            )
            for line in drift_output.splitlines():
                if "bytes" not in line.lower():
                    continue
                m = re.search(r"(\d+(?:,\d+)*)\s*bytes", line, re.IGNORECASE)
                if not m:
                    continue
                bytes_val = int(m.group(1).replace(",", ""))
                if bytes_val >= MIN_VALID_SNAPSHOT_BYTES:
                    total_size += bytes_val
                    sizes_found += 1
                    logger.debug(
                        "Found size: %d bytes for snapshot %s", bytes_val, detail.name
                    )
                    break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.debug("Failed to get drift for %s: %s", detail.name, e)
            continue

    if sizes_found == 0:
        logger.debug("No size information available from tmutil calculatedrift")
        return None, len(details), details

    logger.debug(
        "Total size from tmutil: %d bytes from %d snapshots", total_size, sizes_found
    )
    return total_size, len(details), details


def _parse_size_value(value) -> Optional[int]:
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        parts = value.strip().split()
        if not parts:
            return None
        try:
            amount = float(parts[0].replace(",", ""))
        except ValueError:
            return None
        unit = parts[1].lower() if len(parts) > 1 else "b"
        multipliers = {
            "b": 1,
            "bytes": 1,
            "kb": 1024,
            "kib": 1024,
            "mb": 1024**2,
            "mib": 1024**2,
            "gb": 1024**3,
            "gib": 1024**3,
            "tb": 1024**4,
            "tib": 1024**4,
        }
        factor = multipliers.get(unit)
        if factor is None:
            return None
        return int(amount * factor)
    return None


def sum_snapshots_from_list_snapshots(data: Dict) -> Tuple[Optional[int], Optional[int]]:
    snapshots = data.get("Snapshots")
    if not isinstance(snapshots, list):
        logger.debug("No Snapshots list found in plist data")
        return None, None
    if len(snapshots) == 0:
        return 0, 0
    sizes: List[int] = []
    for i, snap in enumerate(snapshots):
        if not isinstance(snap, dict):
            continue
        logger.debug("Snapshot %d keys: %s", i, list(snap.keys()))
        size_val = (
            snap.get("SizeInBytes")
            or snap.get("SizeBytes")
            or snap.get("Size")
        )
        logger.debug("Snapshot %d size_val: %s", i, size_val)
        parsed = _parse_size_value(size_val)
        if parsed is not None and parsed >= MIN_VALID_SNAPSHOT_BYTES:
            sizes.append(parsed)
            logger.debug("Snapshot %d parsed size: %s bytes", i, parsed)
    total_bytes = sum(sizes) if sizes else None
    logger.debug("Total snapshots found: %d, sizes parsed: %d, total bytes: %s",
                 len(snapshots), len(sizes), total_bytes)
    return total_bytes, len(snapshots)


def sum_snapshots_from_text(text: str) -> Tuple[Optional[int], Optional[int]]:
    """
    Parse `diskutil apfs listSnapshots <vol>` text output, looking for `Size`
    lines. Formats vary by macOS release; we match any line containing "size"
    and a number, with optional unit.
    """
    if not text:
        return None, None
    logger.debug("Text output to parse (first 500 chars): %s", text[:500])
    size_matches: List[int] = []
    count = 0
    for line in text.splitlines():
        if "snapshot" in line.lower() and "com.apple.timemachine" in line.lower():
            count += 1
            logger.debug("Found snapshot line: %s", line.strip())
        if "size" not in line.lower():
            continue
        logger.debug("Found size line: %s", line.strip())
        # Extract the first number (possibly decimal) and optional unit.
        m = re.search(r"size[^0-9]*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)?", line, re.IGNORECASE)
        if m:
            num = m.group(1)
            unit = m.group(2)
            logger.debug("Parsed num=%s, unit=%s", num, unit)
            if not unit:
                continue  # Skip entries without a unit to avoid bogus byte counts.
            parsed = _parse_size_value(f"{num} {unit}")
            if parsed is not None and parsed >= MIN_VALID_SNAPSHOT_BYTES:
                size_matches.append(parsed)
                logger.debug("Added size: %s bytes", parsed)
    total_bytes = sum(size_matches) if size_matches else None
    final_count = count if count > 0 else (len(size_matches) if size_matches else None)
    logger.debug("Text parse result: count=%s, total_bytes=%s", final_count, total_bytes)
    return total_bytes, final_count


def _classify_snapshot_name(name: str) -> str:
    if name.startswith(SNAPSHOT_TM_PREFIX):
        return "time_machine"
    if name.startswith(SNAPSHOT_OS_UPDATE_PREFIX):
        return "os_update"
    return "other"


def _parse_tm_snapshot_timestamp(name: str) -> Optional[datetime]:
    match = TM_TIMESTAMP_RE.search(name)
    if not match:
        return None
    try:
        year, month, day, hhmmss = match.groups()
        hour = int(hhmmss[:2])
        minute = int(hhmmss[2:4])
        second = int(hhmmss[4:6])
        return datetime(
            year=int(year),
            month=int(month),
            day=int(day),
            hour=hour,
            minute=minute,
            second=second,
        )
    except ValueError:
        return None


def _parse_tmutil_snapshot_output(output: str) -> List[SnapshotDetail]:
    details: List[SnapshotDetail] = []
    if not output:
        return details
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Snapshots for"):
            continue
        if not line.startswith("com.apple."):
            continue
        dataless = "(dataless)" in line
        name = line.split()[0]
        detail = SnapshotDetail(
            name=name,
            kind=_classify_snapshot_name(name),
            timestamp=_parse_tm_snapshot_timestamp(name),
            dataless=dataless,
        )
        details.append(detail)
    return details


def read_volume_usage(volume: str) -> SnapshotUsage:
    usage = None
    usage_errors: List[str] = []
    snapshot_details: List[SnapshotDetail] = []

    # Prefer listVolumeUsage; fall back to list; if both fail, try snapshots-only.
    for reader in (
        read_with_list_volume_usage,  # Best: includes snapshot and capacity data.
        read_with_list_fallback,      # Fallback for macOS without listVolumeUsage.
    ):
        try:
            usage = reader(volume)
            usage_errors = []  # Clear previous errors once we have data.
            break
        except Exception as exc:  # noqa: BLE001
            usage_errors.append(str(exc))

    if usage is None:
        try:
            usage = read_with_list_snapshots(volume)
            usage_errors = []
        except Exception as exc:  # noqa: BLE001
            usage_errors.append(str(exc))

    if usage is None:
        return SnapshotUsage(
            volume=volume,
            snapshot_bytes=None,
            snapshot_count=None,
            capacity_bytes=None,
            available_bytes=None,
            error="; ".join(usage_errors),
            is_estimate=False,
        )

    logger.debug("Usage dictionary keys: %s", list(usage.keys()))

    snapshot_bytes = usage.get("CapacityInUseByLocalSnapshots")
    snapshot_count = usage.get("SnapshotCount")
    capacity_bytes = usage.get("CapacityInUseByVolume") or usage.get("CapacityInUse")
    available_bytes = usage.get("CapacityAvailable") or usage.get("CapacityFree")
    is_estimate = False

    logger.debug("Initial values - snapshot_bytes: %s, snapshot_count: %s, capacity_bytes: %s, available_bytes: %s",
                 snapshot_bytes, snapshot_count, capacity_bytes, available_bytes)

    # Fall back to alternate key spellings if present.
    if snapshot_bytes is None:
        for key in ["CapacityInUseByAPFSLocalSnapshots", "CapacityInUseBySnapshots",
                    "CapacityInUseByAllSnapshots", "CapacityInUseByLocalSnapshots",
                    "_CalculatedSnapshotOverhead"]:
            if key in usage:
                logger.debug("Found snapshot capacity under key: %s = %s", key, usage[key])
                snapshot_bytes = usage[key]
                if key == "_CalculatedSnapshotOverhead":
                    is_estimate = True
                break

    if capacity_bytes is None and usage.get("CapacityConsumed") is not None:
        capacity_bytes = usage.get("CapacityConsumed")
    if (
        available_bytes is None
        and usage.get("CapacityCeiling") is not None
        and usage.get("CapacityInUse") is not None
    ):
        available_bytes = usage.get("CapacityCeiling") - usage.get("CapacityInUse")

    # If snapshot usage was not present, try the listSnapshots totals.
    snapshot_errors: List[str] = []
    if snapshot_bytes is None or snapshot_count is None:
        try:
            snap_data = read_with_list_snapshots(volume)
            snap_bytes, snap_count = sum_snapshots_from_list_snapshots(snap_data)
            if snapshot_bytes is None and snap_bytes is not None:
                snapshot_bytes = snap_bytes
            if snapshot_count is None and snap_count is not None:
                snapshot_count = snap_count
        except Exception as exc:  # noqa: BLE001
            snapshot_errors.append(str(exc))

    if snapshot_bytes is None or snapshot_count is None:
        try:
            snap_text = read_with_list_snapshots_text(volume)
            snap_bytes, snap_count = sum_snapshots_from_text(snap_text)
            if snapshot_bytes is None and snap_bytes is not None:
                snapshot_bytes = snap_bytes
            if snapshot_count is None and snap_count is not None:
                snapshot_count = snap_count
        except Exception as exc:  # noqa: BLE001
            snapshot_errors.append(str(exc))

    # If we still don't have snapshot info, try tmutil (Time Machine utility)
    if snapshot_bytes is None or snapshot_count is None or not snapshot_details:
        try:
            snap_bytes, snap_count, details = read_with_tmutil(volume)
            if snapshot_bytes is None and snap_bytes is not None:
                snapshot_bytes = snap_bytes
            if snapshot_count is None and snap_count is not None:
                snapshot_count = snap_count
            if not snapshot_details and details:
                snapshot_details = details
        except Exception as exc:  # noqa: BLE001
            snapshot_errors.append(str(exc))

    return SnapshotUsage(
        volume=volume,
        snapshot_bytes=snapshot_bytes,
        snapshot_count=snapshot_count,
        capacity_bytes=capacity_bytes,
        available_bytes=available_bytes,
        error="; ".join(snapshot_errors or usage_errors)
        if (snapshot_errors or usage_errors) and snapshot_bytes is None and snapshot_count is None
        else None,
        is_estimate=is_estimate,
        snapshot_details=snapshot_details or None,
    )


def resolve_volumes(requested: Optional[Iterable[str]]) -> Iterable[str]:
    if requested:
        return requested
    # Default to root and data volumes that exist on the host.
    return [v for v in DEFAULT_VOLUMES if os.path.exists(v)]


def print_table(
    usages: Iterable[SnapshotUsage],
    use_color: bool = False,
    terminal_caps: Optional[TerminalUX] = None,
) -> dict[str, Optional[int]]:
    headers = [
        "Volume",
        "Local snapshots",
        "Capacity used",
        "Available",
        "Utilization",
        "Flags",
    ]
    rows: List[Tuple[str, str, str, str, str, str]] = []
    per_volume: List[Tuple[SnapshotUsage, dict[str, object]]] = []
    errors: List[SnapshotUsage] = []
    total_snapshot_bytes = 0
    snapshot_bytes_samples = 0
    total_snapshot_count = 0
    snapshot_count_samples = 0
    stale_total = 0

    for usage in usages:
        if usage.error and usage.snapshot_bytes is None and usage.snapshot_count is None:
            errors.append(usage)
            continue

        analysis = _analyze_snapshot_details(usage.snapshot_details)
        per_volume.append((usage, analysis))
        stale_total += int(analysis["stale_tm"])

        snapshot_text = "Unavailable"
        if usage.snapshot_bytes is not None:
            snapshot_text = human_size(usage.snapshot_bytes)
            if usage.snapshot_count is not None:
                snapshot_text += f" ({usage.snapshot_count})"
            total_snapshot_bytes += usage.snapshot_bytes
            snapshot_bytes_samples += 1
        elif usage.snapshot_count is not None:
            snapshot_text = f"{usage.snapshot_count} snapshot(s)"
        if usage.snapshot_count is not None:
            total_snapshot_count += usage.snapshot_count
            snapshot_count_samples += 1

        used_text = (
            human_size(usage.capacity_bytes) if usage.capacity_bytes is not None else "—"
        )
        available_text = (
            human_size(usage.available_bytes)
            if usage.available_bytes is not None
            else "—"
        )

        total_bytes = usage.total_bytes
        if total_bytes and usage.capacity_bytes is not None:
            pct = (usage.capacity_bytes / total_bytes) * 100 if total_bytes else 0
            util_text = f"{pct:5.1f}%"
            if pct >= 80:
                util_text = _colorize(util_text, use_color, ANSI_RED)
            elif pct >= 50:
                util_text = _colorize(util_text, use_color, ANSI_YELLOW)
            else:
                util_text = _colorize(util_text, use_color, ANSI_GREEN)
        else:
            util_text = "—"

        flags: List[str] = []
        if usage.is_estimate:
            flags.append(_colorize("ESTIMATE", use_color, ANSI_YELLOW))
        if analysis["stale_tm"]:
            flags.append(
                _colorize(f"STALE×{analysis['stale_tm']}", use_color, ANSI_RED)
            )
        if analysis["dataless_total"]:
            flags.append(
                _colorize(
                    f"DATALESS×{analysis['dataless_total']}", use_color, ANSI_MAGENTA
                )
            )
        flag_text = ", ".join(flags) if flags else "—"

        rows.append(
            (
                _colorize(usage.volume, use_color, ANSI_BOLD),
                snapshot_text,
                used_text,
                available_text,
                util_text,
                flag_text,
            )
        )

    if not rows and not errors:
        print("No volume usage data available.")
        return {
            "total_snapshot_bytes": None,
            "total_snapshot_count": None,
            "stale_snapshots": 0,
        }
    if not rows:
        heading = _colorize("Volumes with errors", use_color, ANSI_BOLD)
        print(heading)
        print("-" * len("Volumes with errors"))
        for usage in errors:
            vol = _colorize(usage.volume, use_color, ANSI_BOLD)
            err = _colorize(usage.error or "Unknown error", use_color, ANSI_RED)
            print(f"- {vol}: {err}")
        print()
        return {
            "total_snapshot_bytes": None,
            "total_snapshot_count": None,
            "stale_snapshots": 0,
        }

    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], _visible_len(cell))

    heading = _colorize("Volumes overview", use_color, ANSI_BOLD)
    print(heading)
    print("-" * len("Volumes overview"))
    header_cells = [
        _colorize(header, use_color, ANSI_BOLD, ANSI_CYAN) if use_color else header
        for header in headers
    ]
    print(_format_row(header_cells, widths))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print(_format_row(row, widths))
    print()

    summary_parts: List[str] = []
    if snapshot_bytes_samples:
        summary_parts.append(
            f"Snapshot space: {human_size(total_snapshot_bytes)} "
            f"({snapshot_bytes_samples} volume(s))"
        )
    if snapshot_count_samples:
        summary_parts.append(
            f"Snapshots: {total_snapshot_count} ({snapshot_count_samples} volume(s))"
        )
    if summary_parts:
        summary_title = _colorize("Totals", use_color, ANSI_BOLD)
        print(summary_title)
        print("-" * len("Totals"))
        print("  " + "; ".join(summary_parts))
        print()

    if errors:
        error_heading = _colorize("Volumes with errors", use_color, ANSI_BOLD)
        print(error_heading)
        print("-" * len("Volumes with errors"))
        for usage in errors:
            vol = _colorize(usage.volume, use_color, ANSI_BOLD)
            err = _colorize(usage.error or "Unknown error", use_color, ANSI_RED)
            print(f"- {vol}: {err}")
        print()

    if per_volume:
        detail_heading = _colorize("Snapshot details", use_color, ANSI_BOLD)
        print(detail_heading)
        print("-" * len("Snapshot details"))
        for usage, analysis in per_volume:
            print(_colorize(usage.volume, use_color, ANSI_BOLD))
            if not analysis["has_details"]:
                print("  Snapshot detail data not available from this host.")
                print()
                continue
            print("  Snapshot breakdown:")
            groups = analysis["groups"]
            for label in ("Time Machine", "macOS update", "Other"):
                group_info = groups[label]
                count = group_info["count"]
                if not count:
                    continue
                desc = f"    - {label}: {count} snapshot(s)"
                oldest = group_info["oldest"]
                newest = group_info["newest"]
                if oldest and newest:
                    if oldest == newest:
                        desc += f" ({oldest.strftime('%Y-%m-%d')})"
                    else:
                        desc += (
                            f" ({oldest.strftime('%Y-%m-%d')} to "
                            f"{newest.strftime('%Y-%m-%d')})"
                        )
                if group_info["dataless"]:
                    desc += f"; {group_info['dataless']} dataless"
                print(desc)
            stale_tm = analysis["stale_tm"]
            if stale_tm:
                warn_line = (
                    f"    ! {stale_tm} Time Machine snapshot(s) older than 24h"
                )
                print(_colorize(warn_line, use_color, ANSI_YELLOW))
                disk_utility_label = "Disk Utility"
                tmutil_label = "`tmutil thinlocalsnapshots /System/Volumes/Data`"
                if terminal_caps:
                    disk_utility_label = terminal_caps.hyperlink(
                        DISK_UTILITY_DOC_URL, disk_utility_label
                    )
                    tmutil_label = terminal_caps.hyperlink(TMUTIL_DOC_URL, tmutil_label)
                print(
                    f"      Tip: Delete old snapshots with {disk_utility_label} or "
                    f"{tmutil_label}."
                )
            print()

    return {
        "total_snapshot_bytes": total_snapshot_bytes if snapshot_bytes_samples else None,
        "total_snapshot_count": total_snapshot_count if snapshot_count_samples else None,
        "stale_snapshots": stale_total,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Show how much space APFS Time Machine local snapshots consume "
            '(the "System Data" storage category).'
        )
    )
    parser.add_argument(
        "-v",
        "--volume",
        action="append",
        help="APFS volume mount point to inspect (default: root and data volumes if present)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of text",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging to stderr for troubleshooting",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output in the text UI",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(levelname)s %(message)s",
    )

    caps = TerminalUX(disable_sequences=args.json)
    volumes = list(resolve_volumes(args.volume))
    usages: List[SnapshotUsage] = []
    total_volumes = len(volumes)
    try:
        if total_volumes:
            caps.update_progress(0, total_volumes, state="indeterminate")
        for idx, volume in enumerate(volumes, start=1):
            usages.append(read_volume_usage(volume))
            caps.update_progress(idx, total_volumes)
    finally:
        caps.clear_progress()

    if args.json:
        serializable = [
            {
                "volume": u.volume,
                "snapshot_bytes": u.snapshot_bytes,
                "snapshot_count": u.snapshot_count,
                "capacity_bytes": u.capacity_bytes,
                "available_bytes": u.available_bytes,
                "error": u.error,
                "is_estimate": u.is_estimate,
                "snapshot_details": [
                    {
                        "name": detail.name,
                        "kind": detail.kind,
                        "timestamp": detail.timestamp.isoformat()
                        if detail.timestamp
                        else None,
                        "dataless": detail.dataless,
                    }
                    for detail in (u.snapshot_details or [])
                ]
                or None,
            }
            for u in usages
        ]
        json.dump(serializable, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    caps.announce_working_directory()
    color_enabled = _supports_color(disable=args.no_color)

    summary = print_table(usages, use_color=color_enabled, terminal_caps=caps)
    total_bytes = summary.get("total_snapshot_bytes")
    stale_snapshots = summary.get("stale_snapshots") or 0
    title_parts = ["tm_snapshot_usage"]
    if total_bytes is not None:
        title_parts.append(human_size(total_bytes))
    if stale_snapshots:
        title_parts.append(f"{stale_snapshots} stale")
        caps.ring_bell()
    caps.set_window_title(" – ".join(title_parts))

    print(
        "Note: This utility reads from `diskutil apfs listVolumeUsage -plist` and "
        "falls back to `apfs list`/`apfs listSnapshots` when needed."
    )
    print("When exact snapshot sizes are unavailable, estimates are calculated from container overhead.")
    print("If output is empty or missing, try running with sudo on a real macOS host.")


if __name__ == "__main__":
    main()
