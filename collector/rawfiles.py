"""Raw GTFS-realtime files on disk: naming, listing and atomic writes.

The fetcher saves every new version of each realtime feed, byte for byte, as

    <root>/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb

where the timestamp is the UTC poll time and <feed> is `trip_updates` or
`vehicle_positions`. Names sort chronologically and are valid on NTFS/exFAT.

A file only appears under its final name once it is complete: it is written as
`<name>.tmp` in the same directory, fsynced, renamed, and the directory is
fsynced. Readers ignore `*.tmp`.

convert_legacy.py uses the same layout under data/reconstructed, timestamped
by the feed timestamp instead (the poll time of old data is unknown).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

TRIP_UPDATES = "trip_updates"
VEHICLE_POSITIONS = "vehicle_positions"
FEEDS = (TRIP_UPDATES, VEHICLE_POSITIONS)

RAW_DIR = Path(os.getenv("RAW_DIR", "/data/raw"))
RECONSTRUCTED_DIR = Path(os.getenv("RECONSTRUCTED_DIR", "/data/reconstructed"))

_NAME = re.compile(r"^(\d{8}T\d{6}Z)_(trip_updates|vehicle_positions)\.pb$")
_TIME_FORMAT = "%Y%m%dT%H%M%SZ"


@dataclass(frozen=True, order=True)
class RawFile:
    time: datetime  # UTC poll time (feed time for reconstructed files)
    feed: str
    path: Path


def file_name(time: datetime, feed: str) -> str:
    if feed not in FEEDS:
        raise ValueError(f"unknown feed {feed!r}")
    return f"{time.astimezone(timezone.utc).strftime(_TIME_FORMAT)}_{feed}.pb"


def file_path(root: Path, time: datetime, feed: str) -> Path:
    utc = time.astimezone(timezone.utc)
    return root / f"{utc:%Y}" / f"{utc:%m}" / f"{utc:%d}" / file_name(utc, feed)


def parse_name(name: str) -> tuple[datetime, str] | None:
    """(time, feed) for a completed file's name, or None for anything else
    (including *.tmp)."""
    match = _NAME.match(name)
    if match is None:
        return None
    time = datetime.strptime(match.group(1), _TIME_FORMAT).replace(tzinfo=timezone.utc)
    return time, match.group(2)


def _numbered_dirs(directory: Path, digits: int) -> list[Path]:
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    return sorted(
        entry for entry in entries
        if entry.is_dir() and len(entry.name) == digits and entry.name.isdigit()
    )


def list_files(root: Path, feed: str, after: datetime | None = None) -> list[RawFile]:
    """Completed files of one feed with time > `after`, oldest first.

    Only day folders that can hold such files are read.
    """
    after_day = (after.year, after.month, after.day) if after is not None else None
    found = []
    for year in _numbered_dirs(root, 4):
        if after_day and int(year.name) < after_day[0]:
            continue
        for month in _numbered_dirs(year, 2):
            if after_day and (int(year.name), int(month.name)) < after_day[:2]:
                continue
            for day in _numbered_dirs(month, 2):
                if after_day and (int(year.name), int(month.name), int(day.name)) < after_day:
                    continue
                found.extend(_files_in(day, feed, after))
    found.sort()
    return found


def _files_in(day: Path, feed: str, after: datetime | None) -> Iterator[RawFile]:
    try:
        names = os.listdir(day)
    except FileNotFoundError:  # deleted by the laptop's pull in the meantime
        return
    for name in names:
        parsed = parse_name(name)
        if parsed is None or parsed[1] != feed:
            continue
        if after is not None and parsed[0] <= after:
            continue
        yield RawFile(parsed[0], feed, day / name)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_dirs(directory: Path) -> None:
    """mkdir -p, fsyncing each parent whose entries changed."""
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        try:
            path.mkdir()
        except FileExistsError:
            continue
        _fsync_dir(path.parent)


def write_atomic(path: Path, data: bytes) -> bool:
    """Write `data` to `path` durably and atomically.

    Writes `<path>.tmp` in the same directory, fsyncs it, renames it to `path`
    and fsyncs the directory. Never replaces an existing file: returns False
    (and writes nothing) if `path` already exists.
    """
    _make_dirs(path.parent)
    if path.exists():
        return False
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if path.exists():  # single writer per name, but never overwrite
            tmp.unlink()
            return False
        os.rename(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)
    return True
