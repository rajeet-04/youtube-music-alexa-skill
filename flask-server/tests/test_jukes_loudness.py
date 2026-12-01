"""Server-side loudness worker: parsing, ordering, persistence and CPU throttling."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from jukes.cache import Cache  # noqa: E402
from jukes.config import CacheConfig  # noqa: E402
from jukes.loudness import Loudness, measure, parse  # noqa: E402
from jukes.models import AudioKey  # noqa: E402

SUMMARY = """
[Parsed_ebur128_0 @ 0x1] t: 2.9 TARGET:-23 LUFS M: -9.1 S: -9.4 I: -9.0 LUFS LRA: 3.0 LU FTPK: 0.5 dBFS TPK: 0.5 dBFS
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:          -8.2 LUFS
    Threshold: -18.4 LUFS

  Loudness range:
    LRA:         4.1 LU

  True peak:
    Peak:        1.3 dBFS
"""


def test_parse_reads_the_summary_figures():
    assert parse(SUMMARY) == (-8.2, 1.3)


def test_parse_drops_silence_and_infinite_peak():
    assert parse("    I:         -70.0 LUFS\n    Peak:       -inf dBFS\n") == (None, None)
    assert parse("garbage") == (None, None)


@pytest.fixture
def cache(tmp_path: Path) -> Cache:
    return Cache(CacheConfig(
        database_path=tmp_path / "state" / "jukes.sqlite3", audio_dir=tmp_path / "audio",
        requested_limit_bytes=1 << 20, warmup_limit_bytes=1 << 20, warmup_ttl_seconds=7_200,
        min_free_disk_bytes=0, unknown_size_reservation_bytes=4, reservation_increment_bytes=4))


def add(cache: Cache, video_id: str) -> AudioKey:
    key = AudioKey(video_id, "m4a-v1")
    path = cache.staging_dir / f"{video_id}.m4a"
    path.write_bytes(b"audio")
    cache.complete(key, path, requested=True)
    return key


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_newest_first_stored_by_video_and_not_listed_again(cache):
    old = add(cache, "aaaaaaaaaaa")
    cache.clock = lambda: 2_000_000_000.0
    new = add(cache, "bbbbbbbbbbb")
    seen = []
    worker = Loudness(cache, measurer=lambda path: (seen.append(path.name), (-9.5, -0.4))[1])
    assert worker.pending() == [new, old] and worker.remaining() == 2
    worker.measure_one(new)
    assert worker.get("bbbbbbbbbbb") == (-9.5, -0.4)
    assert worker.pending() == [old]


def test_unusable_result_is_stored_so_it_is_not_retried_but_not_served(cache):
    key = add(cache, "aaaaaaaaaaa")
    worker = Loudness(cache, measurer=lambda path: (None, None))
    worker.measure_one(key)
    assert worker.get(key.video_id) is None and worker.pending() == []


def test_ffmpeg_failure_is_recorded_not_raised(cache):
    key = add(cache, "aaaaaaaaaaa")

    def boom(path):
        raise subprocess.TimeoutExpired("ffmpeg", 1)

    Loudness(cache, measurer=boom).measure_one(key)
    assert Loudness(cache).pending() == []


def test_rests_so_the_worker_averages_its_duty_and_waits_while_busy(cache):
    add(cache, "aaaaaaaaaaa")
    clock = Clock()
    loads = [(3.0, 0, 0), (0.2, 0, 0)]
    waits = []

    def slow(path):
        clock.now += 2.0  # 2 s wall = 2.5 s CPU taken
        return (-10.0, -1.0)

    worker = Loudness(cache, duty=0.2, max_load=1.0, measurer=slow,
                      load=lambda: loads.pop(0) if loads else (0.2, 0, 0), clock=clock)

    def wait(seconds):
        waits.append(seconds)
        if len(waits) >= 2:
            worker._stop.set()
        return worker._stop.is_set()

    worker._stop.wait = wait
    worker.run()
    assert waits[0] == 60  # busy machine: back off before measuring
    assert waits[1] == pytest.approx(2.5 * 4)  # 20% duty: rest 4x the CPU used
    assert worker.get("aaaaaaaaaaa") == (-10.0, -1.0)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_measures_a_tone(tmp_path):
    tone = tmp_path / "tone.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                    "-i", "aevalsrc=0.5*sin(1000*2*PI*t):s=48000:d=5", "-c:a", "aac", "-b:a", "192k", str(tone)], check=True)
    lufs, peak = measure(tone)
    # A mono 1 kHz sine at half scale: -3.01 - 6.02 = about -9 LUFS, true peak about -6 dBTP.
    assert lufs == pytest.approx(-9.0, abs=1.0)
    assert peak == pytest.approx(-6.0, abs=1.0)
