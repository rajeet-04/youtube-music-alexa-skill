"""Versioned warmup/prepare/jobs/audio API and the legacy /audio/ endpoint."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from jukes.app import create_app  # noqa: E402
from jukes.cache import Cache  # noqa: E402
from jukes.config import CacheConfig  # noqa: E402
from jukes.extractor import DownloadResult  # noqa: E402
from jukes.jobs import Jobs  # noqa: E402
from jukes.models import AudioKey  # noqa: E402
from jukes.music import Music  # noqa: E402
from jukes.routes import AUDIO_POLICY, Services, Settings  # noqa: E402

PAYLOAD = b"\x00\x00\x00\x18ftypM4A " + bytes(range(256)) * 4  # 1048 bytes, mp4 magic
VID = "abcdefghijk"
VID2 = "bbbbbbbbbbb"


def test_lyrics_endpoint_validation_and_result(env):
    env.app.extensions['jukes'].lyrics = type('Lyrics', (), {
        'lookup': lambda self, *args: {'source': 'lrclib', 'sync': 'line'},
    })()
    assert env.client.get('/v1/lyrics?title=Song').status_code == 400
    assert env.client.get('/v1/lyrics?title=Song&artist=Band&video_id=invalid').status_code == 400
    assert env.client.get('/v1/lyrics?title=Song&artist=Band&duration_ms=bad').status_code == 400
    response = env.client.get('/v1/lyrics?title=Song&artist=Band&video_id=abcdefghijk')
    assert response.status_code == 200
    assert response.get_json()['sync'] == 'line'


class FakeExtractor:
    def __init__(self):
        self.gate = None
        self.calls = []
        self.loudness = {}

    def loudness_of(self, video_id):
        return self.loudness.get(video_id)

    def download(self, key, destination, snapshot):
        self.calls.append(key.video_id)
        if self.gate is not None:
            assert self.gate.wait(5)
        destination.write(PAYLOAD)
        return DownloadResult(destination.path, len(PAYLOAD), "mp4", "audio/mp4", 10.0, "aac", "default")


class FakeYT:
    def __init__(self):
        self.searches = []
        self.fail = False
        self.items = []

    def get_watch_playlist(self, videoId, limit=1, radio=False):
        if self.fail:
            raise RuntimeError("boom")
        if videoId == "zzzzzzzzzzz":
            raise RuntimeError("No content returned by the server.")
        return {"tracks": [{
            "videoId": videoId, "title": "Song", "artists": [{"name": "Band - Topic"}], "album": None,
            "length": "3:30", "thumbnail": [{"url": "http://img/s"}, {"url": "http://img/l"}]}]}

    def search(self, query, filter=None, limit=None, ignore_spelling=False):
        self.searches.append(query)
        if self.fail:
            raise RuntimeError("boom")
        return self.items


def song(vid, title, artist, seconds, album="Album"):
    return {"videoId": vid, "title": title, "artists": [{"name": artist}], "album": {"name": album} if album else None,
            "duration_seconds": seconds, "thumbnails": [{"url": "http://img/x"}]}


@pytest.fixture
def env(tmp_path):
    config = CacheConfig(
        database_path=tmp_path / "s.sqlite3", audio_dir=tmp_path / "audio",
        requested_limit_bytes=100_000, warmup_limit_bytes=20_000, min_free_disk_bytes=0,
        unknown_size_reservation_bytes=2_048, reservation_increment_bytes=2_048,
    )
    cache = Cache(config)
    extractor = FakeExtractor()
    jobs = Jobs(cache, extractor, worker_count=2)
    yt = FakeYT()
    services = Services(cache=cache, jobs=jobs, music=Music(lambda ctx: yt, negative_ttl=0))
    settings = Settings(legacy_wait_seconds=0.2)
    app = create_app(settings, services)
    class Env:  # noqa: D401
        pass
    e = Env()
    e.app, e.cache, e.jobs, e.yt, e.extractor, e.settings = app, cache, jobs, yt, extractor, settings
    e.client = app.test_client()
    raw_open = e.client.open

    def buffered_open(*args, **kwargs):  # buffered responses are closed like a real WSGI server does
        kwargs.setdefault("buffered", True)
        return raw_open(*args, **kwargs)

    e.client.open = buffered_open
    yield e
    if e.extractor.gate is not None:
        e.extractor.gate.set()
    jobs.shutdown()


def wait_ready(env, job_id):
    return env.jobs.wait(job_id, 3)


def test_progressive_poll_returns_before_completed_and_old_poll_waits(env):
    env.extractor.gate=threading.Event()
    class Streams:
        def request(self,key): pass
        def view(self,key): return {'stream_id':'a'*32,'video_id':key.video_id,'streamable':True,'stream_ready_seconds':.2}
        def complete(self,key,success): pass
        def shutdown(self): pass
    env.jobs.streams=Streams()
    prepared=env.client.post('/v1/audio/prepare?progressive=1',json={'video_id':VID}).get_json()
    assert prepared['stream_url'].endswith('/index.m3u8?video_id='+VID)
    assert 'audio_url' not in prepared
    started=time.monotonic()
    view=env.client.get('/v1/jobs/'+prepared['job_id']+'?wait=1&progressive=1').get_json()
    assert time.monotonic()-started < .3
    assert view['streamable'] is True
    old=env.client.get('/v1/jobs/'+prepared['job_id']).get_json()
    assert 'stream_url' not in old and 'streamable' not in old


def test_unknown_stream_and_traversal_are_not_served(env):
    assert env.client.get('/v1/streams/'+'a'*32+'/index.m3u8').status_code==404
    assert env.client.head('/v1/streams/'+'a'*32+'/index.m3u8').status_code==404


def post(env, path, body, **kw):
    return env.client.post(path, data=json.dumps(body), content_type="application/json", **kw)


def key(vid=VID):
    return AudioKey(vid, AUDIO_POLICY)


def prepared(env, vid=VID):
    r = post(env, "/v1/audio/prepare", {"video_id": vid})
    wait_ready(env, r.get_json()["job_id"])
    return r


# ---- selectors, metadata, warmup/prepare ----

def test_warmup_by_video_id_returns_metadata_shape_and_202_then_ready(env):
    env.extractor.gate = threading.Event()
    r = post(env, "/v1/warmup", {"video_id": VID})
    body = r.get_json()
    assert r.status_code == 202
    assert body["video_id"] == VID and body["title"] == "Song"
    assert body["artists"] == ["Band"] and body["artist"] == "Band"
    assert body["album"] is None and body["duration_ms"] == 210_000
    assert body["artwork_url"] == "http://img/l"
    assert body["status"] in ("queued", "downloading") and body["pool"] == "warmup"
    assert "audio_url" not in body and body["personalization_status"] == "anonymous"
    assert r.headers["Cache-Control"] == "no-store"
    env.extractor.gate.set()
    wait_ready(env, body["job_id"])
    again = post(env, "/v1/warmup", {"video_id": VID})
    assert again.status_code == 200
    assert again.get_json()["audio_url"].endswith(f"/v1/audio/{VID}")
    assert "loudness_lufs" not in again.get_json()
    env.extractor.loudness[VID] = -8.194
    body = post(env, "/v1/warmup", {"video_id": VID}).get_json()
    assert body["loudness_lufs"] == -8.19 and body["loudness_source"] == "youtube"
    assert "loudness_peak" not in body
    # Our own measurement wins over YouTube's and carries the peak.
    from jukes.loudness import Loudness
    env.jobs.loudness = Loudness(env.cache, measurer=lambda path: (-11.234, -0.456))
    env.jobs.loudness.measure_one(AudioKey(VID, AUDIO_POLICY))
    body = post(env, "/v1/warmup", {"video_id": VID}).get_json()
    assert (body["loudness_lufs"], body["loudness_peak"], body["loudness_source"]) == (-11.23, -0.46, "measured")
    other = "bbbbbbbbbbb"
    batch = env.client.get(f"/v1/loudness?ids={VID},{other},not/valid").get_json()
    assert batch == {"loudness": {VID: {"lufs": -11.23, "peak": -0.46}}}


def test_title_artist_selector_picks_matching_song_and_starts_download_immediately(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200)]
    r = post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist", "duration_ms": 201_000})
    body = r.get_json()
    assert r.status_code in (200, 202) and body["video_id"] == VID
    assert body["album"] == "Album" and body["duration_ms"] == 200_000
    wait_ready(env, body["job_id"])
    assert env.extractor.calls == [VID]


def test_wrong_artist_is_no_match_and_version_or_duration_mismatch_is_422(env):
    env.yt.items = [song(VID, "Song Name", "Different Person", 200)]
    assert post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist"}).status_code == 404
    env.yt.items = [song(VID, "Song Name (Live)", "Some Artist", 200)]
    r = post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist"})
    assert r.status_code == 422 and r.get_json()["error"]["code"] == "match_rejected"
    env.yt.items = [song(VID, "Song Name", "Some Artist", 400)]
    r = post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist", "duration_ms": 200_000})
    assert r.status_code == 422
    assert env.extractor.calls == []


def test_duration_tolerance_is_max_8s_or_7_percent(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 207)]  # 7s off a 200s track
    assert post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist", "duration_ms": 200_000}
                ).status_code in (200, 202)
    env.yt.items = [song(VID2, "Long Name", "Some Artist", 1_070)]  # 7% of 1000s = 70s
    assert post(env, "/v1/warmup", {"title": "Long Name", "artist": "Some Artist", "duration_ms": 1_000_000}
                ).status_code in (200, 202)


def test_null_metadata_fields_are_null(env):
    item = song(VID, "Song Name", "Some Artist", 0, album=None)
    item["thumbnails"] = []
    env.yt.items = [item]
    body = post(env, "/v1/warmup", {"title": "Song Name", "artist": "Some Artist"}).get_json()
    assert body["album"] is None and body["duration_ms"] is None and body["artwork_url"] is None


@pytest.mark.parametrize("body", [
    [], {}, {"video_id": "short"}, {"video_id": VID, "title": "x"}, {"title": "x"}, {"artist": "x"},
    {"title": "x", "artist": "y", "duration_ms": 0}, {"title": "x", "artist": "y", "duration_ms": "9"},
    {"title": "x", "artist": "y", "duration_ms": True}, {"title": "x", "artist": "y", "extra": 1},
    {"video_id": 12345678901},
])
def test_invalid_input_is_400_with_error_contract(env, body):
    r = post(env, "/v1/warmup", body)
    assert r.status_code == 400
    error = r.get_json()["error"]
    assert set(error) == {"code", "message", "retryable"} and error["retryable"] is False


def test_oversized_body_413_and_non_json_400(env):
    assert env.client.post("/v1/warmup", data=b"x" * 1_100_000, content_type="application/json").status_code == 413
    assert env.client.post("/v1/warmup", data=b"not json", content_type="application/json").status_code == 400


def test_upstream_errors_are_502_retryable_and_unknown_video_404(env):
    env.yt.fail = True
    r = post(env, "/v1/warmup", {"video_id": VID})
    assert r.status_code == 502 and r.get_json()["error"]["retryable"] and "Retry-After" in r.headers
    env.yt.fail = False
    assert post(env, "/v1/warmup", {"video_id": "zzzzzzzzzzz"}).status_code == 404


def test_invalid_or_unsupported_bearer_token_is_401_not_anonymous(env):
    r = post(env, "/v1/warmup", {"video_id": VID}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.get_json()["error"]["code"] == "invalid_token"
    assert env.extractor.calls == []


def test_duplicate_warmups_share_one_job_and_prepare_promotes(env):
    env.extractor.gate = threading.Event()
    a = post(env, "/v1/warmup", {"video_id": VID}).get_json()
    b = post(env, "/v1/warmup", {"video_id": VID}).get_json()
    c = post(env, "/v1/audio/prepare", {"video_id": VID}).get_json()
    assert a["job_id"] == b["job_id"] == c["job_id"] and c["pool"] == "requested"
    env.extractor.gate.set()
    wait_ready(env, a["job_id"])
    assert env.extractor.calls == [VID]
    assert env.cache.lookup(key()).pool == "requested"


def test_prepare_of_ready_warmup_returns_200_and_promotes_without_new_download(env):
    r = post(env, "/v1/warmup", {"video_id": VID})
    wait_ready(env, r.get_json()["job_id"])
    assert env.cache.lookup(key()).pool == "warmup"
    p = post(env, "/v1/audio/prepare", {"video_id": VID})
    assert p.status_code == 200 and p.get_json()["pool"] == "requested"
    assert env.extractor.calls == [VID]


def test_job_status_is_public_and_excludes_user_metadata(env):
    job_id = prepared(env).get_json()["job_id"]
    r = env.client.get(f"/v1/jobs/{job_id}")
    body = r.get_json()
    assert r.status_code == 200 and body["status"] == "ready" and body["video_id"] == VID
    assert not ({"title", "artists", "artist", "album", "artwork_url", "personalization_status"} & set(body))
    assert env.client.get("/v1/jobs/nonexistent").status_code == 404



def test_job_long_poll_answers_when_the_download_finishes(env):
    env.extractor.gate = threading.Event()
    job_id = post(env, "/v1/audio/prepare", {"video_id": VID}).get_json()["job_id"]
    threading.Timer(0.3, env.extractor.gate.set).start()
    started = time.monotonic()
    body = env.client.get(f"/v1/jobs/{job_id}?wait=5").get_json()
    assert body["status"] == "ready" and body["audio_url"].endswith(f"/v1/audio/{VID}")
    assert time.monotonic() - started < 3


def test_job_long_poll_is_capped_and_plain_poll_does_not_wait(env):
    env.extractor.gate = threading.Event()
    object.__setattr__(env.settings, "max_job_wait_seconds", 0.2)  # frozen dataclass
    job_id = post(env, "/v1/audio/prepare", {"video_id": VID}).get_json()["job_id"]
    started = time.monotonic()
    assert env.client.get(f"/v1/jobs/{job_id}").get_json()["status"] in ("queued", "downloading")
    assert env.client.get(f"/v1/jobs/{job_id}?wait=60").get_json()["status"] in ("queued", "downloading")
    assert time.monotonic() - started < 2
    env.extractor.gate.set()


# ---- completed-audio delivery ----

def test_get_missing_starts_job_and_returns_503_pending_then_serves(env):
    env.extractor.gate = threading.Event()
    r = env.client.get(f"/v1/audio/{VID}")
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "pending" and "Retry-After" in r.headers
    env.extractor.gate.set()
    job = env.jobs.get(env.jobs._by_key[key()])
    wait_ready(env, job.job_id)
    assert env.client.get(f"/v1/audio/{VID}").data == PAYLOAD


def test_head_never_starts_a_job_and_does_not_refresh_lru(env):
    assert env.client.head(f"/v1/audio/{VID}").status_code == 404
    assert env.extractor.calls == [] and key() not in env.jobs._by_key
    prepared(env)
    before = env.cache.store.get_audio(key())["last_used"]
    env.cache.clock = lambda: before + 100
    r = env.client.head(f"/v1/audio/{VID}")
    assert r.status_code == 200 and int(r.headers["Content-Length"]) == len(PAYLOAD)
    assert env.cache.store.get_audio(key())["last_used"] == before
    env.client.get(f"/v1/audio/{VID}")
    assert env.cache.store.get_audio(key())["last_used"] == before + 100


def test_full_get_headers_ranges_and_invalid_range(env):
    prepared(env)
    full = env.client.get(f"/v1/audio/{VID}")
    assert full.status_code == 200 and full.data == PAYLOAD
    assert full.headers["Content-Length"] == str(len(PAYLOAD)) and full.headers["Accept-Ranges"] == "bytes"
    assert full.headers["Content-Type"] == "audio/mp4"
    r = env.client.get(f"/v1/audio/{VID}", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.data == PAYLOAD[10:20]
    assert r.headers["Content-Range"] == f"bytes 10-19/{len(PAYLOAD)}"
    r = env.client.get(f"/v1/audio/{VID}", headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.data == PAYLOAD[1000:]
    r = env.client.get(f"/v1/audio/{VID}", headers={"Range": "bytes=-16"})
    assert r.status_code == 206 and r.data == PAYLOAD[-16:]
    r = env.client.get(f"/v1/audio/{VID}", headers={"Range": f"bytes={len(PAYLOAD) + 10}-"})
    assert r.status_code == 416 and r.headers["Content-Range"] == f"bytes */{len(PAYLOAD)}"
    assert env.cache.store.all_leases() == []


def test_etag_conditional_and_if_range(env):
    prepared(env)
    first = env.client.get(f"/v1/audio/{VID}")
    etag = first.headers["ETag"]
    assert env.client.get(f"/v1/audio/{VID}", headers={"If-None-Match": etag}).status_code == 304
    ok = env.client.get(f"/v1/audio/{VID}", headers={"Range": "bytes=0-9", "If-Range": etag})
    assert ok.status_code == 206
    stale = env.client.get(f"/v1/audio/{VID}", headers={"Range": "bytes=0-9", "If-Range": '"other"'})
    assert stale.status_code == 200 and stale.data == PAYLOAD
    assert env.cache.store.all_leases() == []


def test_lease_is_held_until_response_closes_and_survives_eviction_pressure(env):
    prepared(env)
    response = env.client.get(f"/v1/audio/{VID}", buffered=False)
    assert len(env.cache.store.all_leases()) == 1
    path = env.cache.lookup(key()).path
    env.cache.prune(env.cache.clock() + 10 ** 9)  # requested audio has no TTL
    assert path.exists()
    response.close()  # client disconnect without reading the body
    assert env.cache.store.all_leases() == []


def test_concurrent_segmented_downloads_and_streams(env):
    prepared(env)
    def fetch(i):
        start = (i * 50) % 900
        r = env.client.get(f"/v1/audio/{VID}", headers={"Range": f"bytes={start}-{start + 49}"})
        return r.status_code, r.data == PAYLOAD[start:start + 50]
    with ThreadPoolExecutor(8) as pool:
        assert all(r == (206, True) for r in pool.map(fetch, range(24)))
    assert env.cache.store.all_leases() == []


def test_audio_url_rejects_invalid_ids(env):
    assert env.client.get("/v1/audio/bad").status_code == 400
    assert env.client.get("/v1/audio/..%2f..%2fetc").status_code in (400, 404)


def test_failed_job_is_reported_with_error_code_and_not_cached(env):
    class Boom(FakeExtractor):
        def download(self, *a):
            from jukes.extractor import ExtractionError
            raise ExtractionError("video_unavailable")
    env.jobs.extractor = Boom()
    r = post(env, "/v1/audio/prepare", {"video_id": VID})
    job = env.jobs.wait(r.get_json()["job_id"], 3)
    assert job.status == "failed"
    view = env.client.get(f"/v1/jobs/{job.job_id}").get_json()
    assert view["error"] == {"code": "video_unavailable", "retryable": False}
    assert env.client.get(f"/v1/audio/{VID}").status_code in (404, 503, 502)


# ---- legacy /audio/ ----

def test_legacy_video_id_serves_complete_file_with_range(env):
    r = env.client.get(f"/audio/?video_id={VID}&key=obsolete-secret")
    assert r.status_code == 200 and r.data == PAYLOAD and r.headers["X-Cache"] == "MISS"
    assert "obsolete-secret" not in repr(r.headers)
    hit = env.client.get(f"/audio/?video_id={VID}", headers={"Range": "bytes=0-3"})
    assert hit.status_code == 206 and hit.headers["X-Cache"] == "HIT"


def test_legacy_url_and_invalid_inputs(env):
    r = env.client.get(f"/audio/?url=https://youtu.be/{VID}")
    assert r.status_code == 200
    assert env.client.get("/audio/?url=https://example.com/watch?v=" + VID).status_code == 400
    assert env.client.get("/audio/?url=https://youtube.com/nothing").status_code == 400
    assert env.client.get("/audio/").status_code == 400
    assert env.client.get("/audio/?q=x&duration=abc").status_code == 400


def test_legacy_q_uses_seconds_duration_and_sets_metadata_headers(env):
    env.yt.items = [song(VID2, "Studio", "Artist", 400), song(VID, "Studio", "Artist", 205)]
    r = env.client.get("/audio/?q=studio artist&duration=200")
    assert r.status_code == 200 and r.headers["X-Video-Id"] == VID
    assert r.headers["X-Duration-Ms"] == "205000" and r.headers["X-Title"] == "Studio"


def test_legacy_info_is_side_effect_free(env):
    r = env.client.get(f"/audio/?video_id={VID}&info=1")
    body = r.get_json()
    assert body["video_id"] == VID and body["cached"] is False
    assert body["audio_url"].endswith(f"/audio/?video_id={VID}") and "key" not in body["audio_url"]
    env.yt.items = [song(VID, "Studio", "Artist", 205)]
    q = env.client.get("/audio/?q=studio&duration=200&info=1").get_json()
    assert q["title"] == "Studio" and q["duration_ms"] == 205_000
    assert env.extractor.calls == [] and env.jobs._by_key == {}


def test_legacy_pending_returns_503_after_timeout_and_job_continues(env):
    env.extractor.gate = threading.Event()
    r = env.client.get(f"/audio/?video_id={VID}&wait=1")
    assert r.status_code == 503 and "Retry-After" in r.headers
    env.extractor.gate.set()
    wait_ready(env, env.jobs._by_key[key()])
    assert env.client.get(f"/audio/?video_id={VID}").data == PAYLOAD


def test_legacy_head_inspects_only_completed_files(env):
    assert env.client.head(f"/audio/?video_id={VID}").status_code == 404
    assert env.extractor.calls == []
    prepared(env)
    r = env.client.head(f"/audio/?video_id={VID}")
    assert r.status_code == 200 and r.headers["Content-Length"] == str(len(PAYLOAD))


def test_audio_url_uses_forwarded_scheme_and_host_only_from_trusted_proxy(env):
    from jukes.limits import parse_networks
    prepared(env)
    hdr = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "quick-demo.trycloudflare.com"}
    def url(settings):
        app = create_app(settings, env.app.extensions["jukes"])
        return app.test_client().post("/v1/audio/prepare", json={"video_id": VID}, headers=hdr).get_json()["audio_url"]
    assert url(Settings(trusted_proxies=parse_networks(["127.0.0.0/8"]))) == f"https://quick-demo.trycloudflare.com/v1/audio/{VID}"
    assert url(Settings()).startswith("http://localhost")  # untrusted peer cannot choose the host
    assert url(Settings(public_base_url="https://fixed.example", trusted_proxies=parse_networks(["127.0.0.0/8"]))
               ) == f"https://fixed.example/v1/audio/{VID}"


def test_audio_url_prefers_cloudflare_visitor_scheme_from_trusted_proxy(env):
    from jukes.limits import parse_networks
    prepared(env)
    hdr = {"X-Forwarded-Proto": "http", "X-Forwarded-Host": "ms.example.test", "CF-Visitor": '{"scheme":"https"}'}
    app = create_app(Settings(trusted_proxies=parse_networks(["127.0.0.0/8"])), env.app.extensions["jukes"])
    url = app.test_client().post("/v1/audio/prepare", json={"video_id": VID}, headers=hdr).get_json()["audio_url"]
    assert url == f"https://ms.example.test/v1/audio/{VID}"
    bad = dict(hdr, **{"CF-Visitor": "not json"})
    url = app.test_client().post("/v1/audio/prepare", json={"video_id": VID}, headers=bad).get_json()["audio_url"]
    assert url.startswith("http://ms.example.test")  # falls back to X-Forwarded-Proto


def test_metrics_cold_cached_and_poll_accounting(env):
    prepared(env)
    m = env.app.extensions['jukes_metrics']
    first = m.snapshot()['lifetime']
    assert first['job_completed'] == 1
    assert first['prepare_success'] == 1
    prepared(env)
    before = m.snapshot()['lifetime']
    assert before['cache_hit'] == 1 and before['cache_miss'] == 1
    job = post(env, '/v1/audio/prepare', {'video_id': VID}).get_json()['job_id']
    for _ in range(3):
        env.client.get('/v1/jobs/'+job)
        env.client.head('/v1/audio/'+VID)
    after = m.snapshot()['lifetime']
    assert after['prepare_success'] == 3
    assert after['job_completed'] == 1
    assert after['cache_hit'] == 2


def test_metrics_warmup_first_consumption_not_range_reads(env):
    response = post(env, '/v1/warmup', {'video_id': VID})
    wait_ready(env, response.get_json()['job_id'])
    prepared(env)
    for _ in range(3):
        env.client.get('/v1/audio/'+VID, headers={'Range':'bytes=0-15'})
    m = env.app.extensions['jukes_metrics'].snapshot()
    assert m['lifetime']['warmup_request'] == 1
    assert m['lifetime']['warmup_success'] == 1
    assert m['lifetime']['warmup_consumed'] == 1
    assert m['lifetime']['warmup_hit'] == 1
    assert m['windows']['15m']['warmup_cohort']['usefulness'] == 1


def test_metrics_join_and_inflight_promotion(env):
    env.extractor.gate = threading.Event()
    warm = post(env, '/v1/warmup', {'video_id': VID})
    requested = post(env, '/v1/audio/prepare', {'video_id': VID})
    assert warm.get_json()['job_id'] == requested.get_json()['job_id']
    env.extractor.gate.set()
    wait_ready(env, requested.get_json()['job_id'])
    m = env.app.extensions['jukes_metrics'].snapshot()
    assert m['lifetime']['warmup_inflight'] == 1
    assert m['lifetime']['warmup_consumed'] == 1
    assert m['lifetime'].get('warmup_hit', 0) == 0
    assert m['lifetime']['prepare_success'] == 1
    assert m['windows']['15m']['latency']['promoted']['sample_count'] == 1


def test_warmup_direct_audio_consumption_promotes_once(env):
    response=post(env,'/v1/warmup',{'video_id':VID})
    wait_ready(env,response.get_json()['job_id'])
    assert env.client.get('/v1/audio/'+VID).status_code==200
    assert env.cache.lookup(key()).pool=='requested'
    assert env.app.extensions['jukes_metrics'].snapshot()['lifetime']['warmup_consumed']==1


def test_exact_id_preparation_overlaps_metadata_with_download(env, monkeypatch):
    monkeypatch.setenv('JUKES_PREPARE_OVERLAP', '1')
    started = threading.Event()
    original_download = env.extractor.download
    original_metadata = env.yt.get_watch_playlist
    def download(*args):
        started.set()
        return original_download(*args)
    def metadata(*args, **kwargs):
        assert started.wait(.5), 'metadata blocked extraction admission'
        return original_metadata(*args, **kwargs)
    env.extractor.download = download
    env.yt.get_watch_playlist = metadata
    response = post(env, '/v1/audio/prepare', {'video_id': VID})
    assert response.status_code in (200, 202)
    assert response.get_json()['title'] == 'Song'
    wait_ready(env, response.get_json()['job_id'])
    totals = env.cache.metrics.snapshot()['lifetime']
    assert totals['cache_miss'] == 1
    assert totals.get('joined', 0) == 0
    assert totals['prepare_success'] == 1


def test_overlap_respects_requested_admission_before_starting_extraction(env, monkeypatch):
    monkeypatch.setenv('JUKES_PREPARE_OVERLAP', '1')
    limiter = env.app.extensions['jukes_limiter']
    original = limiter.check
    limiter.check = lambda bucket, *args: 10 if bucket == 'requested' else original(bucket, *args)
    assert post(env, '/v1/audio/prepare', {'video_id': VID}).status_code == 429
    assert env.extractor.calls == []


def test_overlap_metadata_failure_remains_one_failed_preparation(env, monkeypatch):
    monkeypatch.setenv('JUKES_PREPARE_OVERLAP', '1')
    env.yt.fail = True
    assert post(env, '/v1/audio/prepare', {'video_id': VID}).status_code == 502
    totals = env.cache.metrics.snapshot()['lifetime']
    assert totals['prepare_failed'] == 1
    assert totals.get('prepare_success', 0) == 0


def test_resolve_only_warmup_downloads_nothing(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200)]
    r = post(env, "/v1/warmup?resolve_only=1&source=search", {"title": "Song Name", "artist": "Some Artist", "duration_ms": 200_000})
    assert r.status_code == 200 and r.get_json()["video_id"] == VID and r.get_json()["status"] == "resolved"
    assert env.extractor.calls == []
    m = env.app.extensions['jukes_metrics'].snapshot()
    assert m['lifetime']['warmup_resolve'] == 1 and m['lifetime'].get('warmup_request', 0) == 0


def test_resolve_only_warmup_prewarms_resolver_unless_cached(env):
    env.extractor.prewarmed = []
    env.extractor.prewarm = env.extractor.prewarmed.append
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200)]
    body = {"title": "Song Name", "artist": "Some Artist", "duration_ms": 200_000}
    post(env, "/v1/warmup?resolve_only=1", body)
    assert env.extractor.prewarmed == [VID]
    wait_ready(env, post(env, "/v1/audio/prepare", {"video_id": VID}).get_json()["job_id"])
    post(env, "/v1/warmup?resolve_only=1", body)
    assert env.extractor.prewarmed == [VID]  # already downloaded: nothing to warm


def test_music_keepalive_pings_the_client(env):
    pings = []
    original = env.yt.get_watch_playlist
    env.yt.get_watch_playlist = lambda videoId, limit=1, radio=False: (pings.append(videoId), original(videoId))[1]
    stop = env.app.extensions["jukes"].music.start_keepalive(0.01)
    deadline = time.time() + 3
    while len(pings) < 2 and time.time() < deadline:
        time.sleep(0.01)
    stop.set()
    assert len(pings) >= 2


def test_warmup_source_counts_start_and_first_use(env):
    first = post(env, '/v1/warmup?source=queue', {'video_id': VID})
    post(env, '/v1/warmup?source=queue', {'video_id': VID})  # duplicate: not counted again
    post(env, '/v1/warmup?source=bogus', {'video_id': 'abcdefghijk'})  # unknown tag: ignored
    wait_ready(env, first.get_json()['job_id'])
    prepared(env)
    m = env.app.extensions['jukes_metrics'].snapshot()['lifetime']
    assert m['warmup_src_queue'] == 1 and m['warmup_used_queue'] == 1
    assert not any(k.endswith('bogus') for k in m)


def test_cold_get_audio_is_rate_limited(env):
    app = create_app(Settings(requested_per_minute=2), env.app.extensions["jukes"])
    client = app.test_client()
    ids = ["aaaaaaaaaa1", "aaaaaaaaaa2", "aaaaaaaaaa3"]
    codes = [client.get(f"/v1/audio/{v}").status_code for v in ids]
    assert 429 not in codes[:2] and codes[2] == 429  # first two start downloads, third is refused
    assert client.get("/audio/?video_id=aaaaaaaaaa4").status_code == 429  # legacy shares the same bucket


def test_prepare_can_wait_and_answer_ready_in_one_round_trip(env):
    env.extractor.gate = threading.Event()
    slow = post(env, "/v1/audio/prepare?wait=0.2", {"video_id": VID})
    assert slow.status_code == 202 and slow.get_json()["status"] in ("queued", "downloading")  # gave up waiting
    env.extractor.gate.set()
    fast = post(env, "/v1/audio/prepare?wait=3", {"video_id": VID2})
    body = fast.get_json()
    assert fast.status_code == 200 and body["status"] == "ready" and body["audio_url"].endswith(f"/v1/audio/{VID2}")
