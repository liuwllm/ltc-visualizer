"""Fetch LTC's realtime feeds and save each new version as a raw .pb file.

The only process that downloads the realtime feeds for the archive and the
database (backend/live.js separately fetches TripUpdates for the real-time
dashboard). Each feed has its own thread:

* TripUpdates       every TRIP_UPDATES_POLL_INTERVAL_S      (default 60 s)
* VehiclePositions  every VEHICLE_POSITIONS_POLL_INTERVAL_S (default 30 s)

Fetches are aligned to the clock (the next multiple of the interval, in UTC),
so timing doesn't drift and both feeds share timestamps at common marks. Each
request sends If-None-Match: an unchanged feed (304) writes nothing. A 200
with a non-empty body is saved exactly as received (see rawfiles.write_atomic)
to RAW_DIR/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb, timestamped with the poll
time. Anything else is logged and writes nothing.

Failed requests (rate limiting, 5xx, timeouts, network) back off
exponentially per feed: the feed's interval, doubling up to MAX_BACKOFF_S,
honouring Retry-After up to MAX_RETRY_AFTER_S; then fetching resumes on the
next aligned mark.

A third thread warns loudly when free space under RAW_DIR drops below
DISK_WARN_FREE_GB (the laptop's daily pull is what frees it).

Run:  python collector/fetcher.py
"""

from __future__ import annotations

import email.utils
import logging
import math
import os
import shutil
import threading
import time
from datetime import datetime, timezone

import requests

import rawfiles
from shutdown import Shutdown

TRIP_UPDATES_URL = os.getenv(
    "TRIP_UPDATES_URL", "http://gtfs.ltconline.ca/TripUpdate/TripUpdates.pb"
)
VEHICLE_POSITIONS_URL = os.getenv(
    "VEHICLE_POSITIONS_URL", "http://gtfs.ltconline.ca/Vehicle/VehiclePositions.pb"
)
# TripUpdates' default interval (POLL_INTERVAL_S is its older name).
POLL_INTERVAL_S = int(os.getenv("POLL_INTERVAL_S", "60"))
TRIP_UPDATES_POLL_INTERVAL_S = int(
    os.getenv("TRIP_UPDATES_POLL_INTERVAL_S", str(POLL_INTERVAL_S))
)
VEHICLE_POSITIONS_POLL_INTERVAL_S = int(
    os.getenv("VEHICLE_POSITIONS_POLL_INTERVAL_S", "30")
)

# Shorter than the shortest interval, so fetches of a feed never overlap.
HTTP_TIMEOUT_S = float(os.getenv("HTTP_TIMEOUT_S", "20"))
MAX_BACKOFF_S = 600
MAX_RETRY_AFTER_S = 3600

DISK_WARN_FREE_GB = float(os.getenv("DISK_WARN_FREE_GB", "5"))
DISK_CHECK_INTERVAL_S = int(os.getenv("DISK_CHECK_INTERVAL_S", "300"))

log = logging.getLogger("ltc-fetcher")


def retry_after_s(error: requests.RequestException) -> float | None:
    """Seconds to wait from the response's Retry-After header, if any."""
    header = (
        error.response.headers.get("Retry-After") if error.response is not None else None
    )
    if header is None:
        return None
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:  # HTTP-date form
        retry_at = email.utils.parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())


def backoff_s(
    poll_interval_s: int, consecutive_failures: int, error: requests.RequestException
) -> float:
    delay_s = min(poll_interval_s * 2 ** (consecutive_failures - 1), MAX_BACKOFF_S)
    requested_delay_s = retry_after_s(error)
    if requested_delay_s is not None:
        delay_s = max(delay_s, min(requested_delay_s, MAX_RETRY_AFTER_S))
    return delay_s


def next_mark(now: float, interval_s: int) -> float:
    """The next multiple of interval_s strictly after `now` (Unix seconds)."""
    return (math.floor(now / interval_s) + 1) * interval_s


class FeedFetcher(threading.Thread):
    """Fetches one feed on aligned marks and saves each new version."""

    def __init__(self, feed: str, url: str, interval_s: int, shutdown: Shutdown):
        super().__init__(name=feed)
        self.feed = feed
        self.url = url
        self.interval_s = interval_s
        self.shutdown = shutdown
        self.session = requests.Session()
        self.etag: str | None = None

    def fetch_once(self, poll_time: datetime) -> None:
        headers = {"If-None-Match": self.etag} if self.etag else {}
        response = self.session.get(self.url, headers=headers, timeout=HTTP_TIMEOUT_S)
        if response.status_code == 304:
            log.info("%s unchanged since last fetch; no file", self.feed)
            return
        response.raise_for_status()
        if response.status_code != 200:
            log.warning(
                "%s fetch at %s returned HTTP %d; no file",
                self.feed, poll_time.isoformat(), response.status_code,
            )
            return
        body = response.content
        if not body:
            log.warning("%s fetch at %s returned an empty body; no file",
                        self.feed, poll_time.isoformat())
            return
        path = rawfiles.file_path(rawfiles.RAW_DIR, poll_time, self.feed)
        if rawfiles.write_atomic(path, body):
            log.info("saved %s (%d B)", path, len(body))
        else:
            log.warning("%s already exists; not overwritten", path)
        # Only once the file is safely on disk, so a failed write isn't 304'd.
        self.etag = response.headers.get("ETag")

    def run(self) -> None:
        consecutive_failures = 0
        last_mark: float | None = None
        while not self.shutdown.stopping:
            mark = next_mark(time.time(), self.interval_s)
            if last_mark is not None and mark <= last_mark:
                mark = last_mark + self.interval_s  # never the same mark twice
            # Sleeps can end early by the wall clock (it can be slewed against
            # the monotonic clock sleeps use), so wait until it reaches the mark.
            while (remaining := mark - time.time()) > 0 and not self.shutdown.stopping:
                self.shutdown.sleep(remaining)
            if self.shutdown.stopping:
                break
            last_mark = mark
            poll_time = datetime.fromtimestamp(mark, tz=timezone.utc)
            try:
                self.fetch_once(poll_time)
            except requests.RequestException as error:
                consecutive_failures += 1
                delay_s = backoff_s(self.interval_s, consecutive_failures, error)
                log.warning(
                    "%s fetch at %s failed (%d in a row): %s; retrying in %.0fs, "
                    "then on the next %ds mark",
                    self.feed, poll_time.isoformat(), consecutive_failures, error,
                    delay_s, self.interval_s,
                )
                self.shutdown.sleep(delay_s)
                continue
            except OSError:
                log.exception("%s fetch at %s: could not write the file",
                              self.feed, poll_time.isoformat())
                continue
            except Exception:
                log.exception("%s fetch at %s failed", self.feed, poll_time.isoformat())
                continue
            if consecutive_failures:
                log.info("%s recovered after %d failed fetches",
                         self.feed, consecutive_failures)
                consecutive_failures = 0


class DiskCheck(threading.Thread):
    def __init__(self, shutdown: Shutdown):
        super().__init__(name="disk-check")
        self.shutdown = shutdown

    def run(self) -> None:
        while not self.shutdown.stopping:
            try:
                usage = shutil.disk_usage(rawfiles.RAW_DIR)
            except OSError:
                log.exception("disk check of %s failed", rawfiles.RAW_DIR)
            else:
                free_gb = usage.free / 1e9
                if free_gb < DISK_WARN_FREE_GB:
                    log.error(
                        "!!!!! LOW DISK SPACE: %.1f GB free under %s (warning below "
                        "%.1f GB). Has the laptop's daily pull been running? !!!!!",
                        free_gb, rawfiles.RAW_DIR, DISK_WARN_FREE_GB,
                    )
            self.shutdown.sleep(DISK_CHECK_INTERVAL_S)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s",
    )
    shutdown = Shutdown()
    rawfiles.RAW_DIR.mkdir(parents=True, exist_ok=True)
    threads = [
        FeedFetcher(rawfiles.VEHICLE_POSITIONS, VEHICLE_POSITIONS_URL,
                    VEHICLE_POSITIONS_POLL_INTERVAL_S, shutdown),
        FeedFetcher(rawfiles.TRIP_UPDATES, TRIP_UPDATES_URL,
                    TRIP_UPDATES_POLL_INTERVAL_S, shutdown),
        DiskCheck(shutdown),
    ]
    log.info(
        "Fetching TripUpdates every %ds and VehiclePositions every %ds into %s",
        TRIP_UPDATES_POLL_INTERVAL_S, VEHICLE_POSITIONS_POLL_INTERVAL_S,
        rawfiles.RAW_DIR,
    )
    for thread in threads:
        thread.start()
    # Join with a timeout so the main thread keeps handling signals.
    while any(thread.is_alive() for thread in threads):
        for thread in threads:
            thread.join(timeout=1)


if __name__ == "__main__":
    main()
