"""Admin song overrides: a pinned song-to-video pair wins over search, and falls back when stale."""

from __future__ import annotations

import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from jukes.music import Music, TrackSelector  # noqa: E402
from jukes.store import Store  # noqa: E402


def item(video_id, title, artists, duration):
    return {"videoId": video_id, "title": title, "artists": [{"name": a} for a in artists],
            "duration": duration, "album": None, "thumbnails": []}


class Client:
    def __init__(self, songs=(), watch=None):
        self.songs = list(songs)
        self.watch = dict(watch or {})
        self.searches = []

    def search(self, query, filter=None, limit=None, ignore_spelling=False):
        self.searches.append(query)
        return self.songs if filter == "songs" else []

    def get_watch_playlist(self, videoId=None, limit=None, radio=None):
        entry = self.watch.get(videoId)
        return {"tracks": [entry] if entry else []}


def pinned_music(client, title, artist, video_id):
    pairs = {Music.override_key(title, artist): video_id}
    return Music(lambda _ctx: client, override_lookup=pairs.get)


def test_override_pins_video_and_skips_search():
    pinned = item("Pinned0001A", "Malang (Title Track)", ["Aditya Roy Kapur"], "4:47")
    client = Client(songs=[item("OTHER000000", "Malang (Title Track)", ["Ved Sharma"], "5:10")],
                    watch={"Pinned0001A": pinned})
    music = pinned_music(client, "Malang (Title Track)", "Ved Sharma", "Pinned0001A")
    track = music.resolve(TrackSelector(title="Malang (Title Track)", artist="Ved Sharma", duration_ms=287_000))
    assert track.video_id == "Pinned0001A"
    assert client.searches == []


def test_stale_override_falls_back_to_search():
    client = Client(songs=[item("SEARCH00001", "Malang (Title Track)", ["Ved Sharma"], "4:47")], watch={})
    music = pinned_music(client, "Malang (Title Track)", "Ved Sharma", "GONE0000001")
    track = music.resolve(TrackSelector(title="Malang (Title Track)", artist="Ved Sharma", duration_ms=287_000))
    assert track.video_id == "SEARCH00001"
    assert client.searches


def test_override_key_ignores_featured_artists_and_decoration():
    assert Music.override_key('Humraah (From "Malang - Unleash The Madness")', "Sachet Tandon, Mohit Suri") \
        == Music.override_key("Humraah", "Sachet Tandon")


def test_direct_video_id_request_does_not_consult_overrides():
    seen = []
    client = Client(watch={"DIRECT00001X": item("DIRECT00001X", "Song", ["Artist"], "3:00")})
    music = Music(lambda _ctx: client, override_lookup=lambda key: seen.append(key) or "OTHER000000")
    track = music.resolve(TrackSelector(video_id="DIRECT00001X"))
    assert track.video_id == "DIRECT00001X"
    assert seen == []


def test_store_round_trip(tmp_path):
    store = Store(tmp_path / "jukes.sqlite3")
    key = Music.override_key("Malang (Title Track)", "Ved Sharma")
    assert store.get_override(key) is None
    store.put_override(key, "Pinned0001A", "Malang (Title Track)", "Ved Sharma")
    store.put_override(key, "Pinned0002B", "Malang (Title Track)", "Ved Sharma")  # upsert
    assert store.get_override(key) == "Pinned0002B"
    assert [row["video_id"] for row in store.all_overrides()] == ["Pinned0002B"]
    assert store.delete_override(key) is True
    assert store.delete_override(key) is False
    assert store.get_override(key) is None

