"""Server-side loudness: one ffmpeg EBU R128 pass (integrated LUFS + true peak) per cached song.

Every client gets the same figures for a video from prepare/job responses, so a phone can
normalize (and boost a quiet song) on its first play instead of after measuring it itself.

The VM is a burstable B-series machine: CPU above its baseline spends credits. The worker is
built to stay far below it: one song at a time, ffmpeg single-threaded at nice 19, a sleep after
each song so the average stays at ``duty`` of one core, and a pause while the machine is busy.
Newest songs are measured first, so a fresh download is usually measured within a minute.
"""

import logging
import math
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from .models import AudioKey

log = logging.getLogger(__name__)

_INTEGRATED = re.compile(r"^\s*I:\s+(-?\d+(?:\.\d+)?) LUFS", re.M)
_PEAK = re.compile(r"^\s*Peak:\s+(-?(?:\d+(?:\.\d+)?|inf)) dBFS", re.M)
# ffmpeg with -threads 1 still runs a decoder thread next to the filter: CPU was 1.2x wall time.
_CPU_PER_WALL = 1.25


def measure(path: Path, timeout: float = 600) -> tuple[float | None, float | None]:
    """(integrated LUFS, true peak dBTP) of a file; either is None if ffmpeg gave none."""
    result = subprocess.run(
        ["nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-threads", "1",
         "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-"],
        capture_output=True, text=True, timeout=timeout,
    )
    return parse(result.stderr)


def parse(output: str) -> tuple[float | None, float | None]:
    """The summary's figures (the last match: the summary comes after any per-frame lines)."""
    lufs = [float(m) for m in _INTEGRATED.findall(output)]
    peaks = [float(m) for m in _PEAK.findall(output)]
    loudness = lufs[-1] if lufs and -70.0 < lufs[-1] < 5.0 else None
    peak = peaks[-1] if peaks and math.isfinite(peaks[-1]) else None
    return loudness, peak


class Loudness:
    def __init__(self, cache, *, duty: float = 0.2, max_load: float = 1.0, idle_seconds: float = 30,
                 measurer=measure, load=os.getloadavg, clock=time.monotonic) -> None:
        self.cache = cache
        self.store = cache.store
        self.duty = min(max(duty, 0.01), 1.0)
        self.max_load = max_load
        self.idle_seconds = idle_seconds
        self._measure = measurer
        self._load = load
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.measured = 0
        with self.store.transaction() as connection:
            # Keyed by video only and kept after the file is evicted: a re-download is the same song.
            # lufs NULL = measured but unusable (silence, ffmpeg error), so it is not retried forever.
            connection.execute(
                "CREATE TABLE IF NOT EXISTS jukes_loudness(video_id TEXT PRIMARY KEY, lufs REAL, "
                "peak REAL, measured_at REAL NOT NULL)")

    def get(self, video_id: str) -> tuple[float, float | None] | None:
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT lufs, peak FROM jukes_loudness WHERE video_id = ? AND lufs IS NOT NULL",
                (video_id,)).fetchone()
        return (row["lufs"], row["peak"]) if row else None

    def get_many(self, video_ids: list[str]) -> dict[str, tuple[float, float | None]]:
        if not video_ids:
            return {}
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT video_id, lufs, peak FROM jukes_loudness WHERE lufs IS NOT NULL AND video_id IN (%s)"
                % ",".join("?" * len(video_ids)), video_ids).fetchall()
        return {row["video_id"]: (row["lufs"], row["peak"]) for row in rows}

    def pending(self, limit: int = 20) -> list[AudioKey]:
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT a.video_id, a.policy FROM jukes_audio a LEFT JOIN jukes_loudness l "
                "ON l.video_id = a.video_id WHERE l.video_id IS NULL "
                "ORDER BY a.completed_at DESC LIMIT ?", (limit,)).fetchall()
        return [AudioKey(row["video_id"], row["policy"]) for row in rows]

    def remaining(self) -> int:
        with self.store.connection() as connection:
            return connection.execute(
                "SELECT COUNT(DISTINCT a.video_id) FROM jukes_audio a LEFT JOIN jukes_loudness l "
                "ON l.video_id = a.video_id WHERE l.video_id IS NULL").fetchone()[0]

    def measure_one(self, key: AudioKey) -> float:
        """Measure one cached song; returns the CPU seconds it is taken to have used."""
        with self.cache.lease(key, touch=False) as entry:
            if entry is None:  # evicted since it was listed
                return 0.0
            started = self._clock()
            try:
                lufs, peak = self._measure(entry.path)
            except (OSError, subprocess.SubprocessError) as error:
                log.warning("loudness failed video=%s: %s", key.video_id, error)
                lufs = peak = None
            cpu = (self._clock() - started) * _CPU_PER_WALL
        with self.store.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO jukes_loudness(video_id, lufs, peak, measured_at) VALUES (?, ?, ?, ?)",
                (key.video_id, lufs, peak, time.time()))
        self.measured += 1
        log.info("loudness video=%s lufs=%s peak=%s cpu=%.1fs", key.video_id, lufs, peak, cpu)
        return cpu

    def _wait_for_quiet(self) -> None:
        # Back off while the machine is busy with real work (downloads, streams, other containers).
        while not self._stop.is_set() and self._load()[0] > self.max_load:
            self._stop.wait(60)

    def run(self) -> None:
        while not self._stop.is_set():
            self._wait_for_quiet()
            if self._stop.is_set():
                return
            # One at a time, newest first, so a song downloaded during the backfill goes next.
            try:
                batch = self.pending(1)
            except Exception:  # noqa: BLE001 - keep the worker alive through a locked/busy database
                log.exception("loudness: listing failed")
                batch = []
            if not batch:
                self._stop.wait(self.idle_seconds)
                continue
            try:
                cpu = self.measure_one(batch[0])
            except Exception:  # noqa: BLE001
                log.exception("loudness: video=%s", batch[0].video_id)
                cpu = 1.0
            # Rest long enough that this worker averages `duty` of one core.
            self._stop.wait(cpu * (1 / self.duty - 1))

    def start(self) -> "Loudness":
        self._thread = threading.Thread(target=self.run, name="jukes-loudness", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
