"""Songs without lyrics: the list, the worker's claim, and who gets to see the result."""
import json

import pytest

from jukes.lyrics import Lyrics
from jukes.lyrics_store import LyricsStore
from jukes.models import AudioKey
from jukes.routes import AUDIO_POLICY
from jukes.store import Store
from jukes.stt import LEASE_SECONDS, BadResult, Stt
from tests.test_jukes_api import PAYLOAD, VID, VID2, env  # noqa: F401

TOKEN = 't' * 32


def good(**change):
    return {'language': 'hi', 'audio_ms': 100_000, 'state': 'draft', 'trust': 0.8,
            'lines': [{'text': f'पंक्ति {i}', 'start_ms': i * 1000} for i in range(6)], **change}


class World:
    def __init__(self, path):
        self.now = 1000.0
        self.store = Store(path / 'db.sqlite3')
        self.cache = LyricsStore(self.store, clock=lambda: self.now)
        self.stt = Stt(self.store, clock=lambda: self.now)

    def audio(self, *videos):
        with self.store.transaction() as c:
            for v in videos:
                c.execute("INSERT INTO jukes_audio (video_id, policy, path, pool, size_bytes, completed_at, last_used) "
                          "VALUES (?, ?, 'x', 'requested', 1, 0, 0)", (v, AUDIO_POLICY))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_newest_wanted_song_with_cached_audio_is_claimed_once(world):
    world.stt.want(VID); world.now += 1; world.stt.want(VID2); world.now += 1; world.stt.want('noaudio0000')
    world.audio(VID, VID2)
    assert [world.stt.claim()[0] for _ in range(2)] == [VID2, VID]
    assert world.stt.claim() is None


def test_song_with_real_lyrics_is_not_claimed(world):
    world.stt.want(VID); world.audio(VID)
    world.cache.put('v:' + VID, {'source': 'lrclib', 'sync': 'line'}, 3600)
    assert world.stt.claim() is None


def test_song_with_only_plain_lyrics_is_claimed_with_its_text(world):
    world.stt.want(VID, {'title': 'T', 'lyrics': 'words'}); world.audio(VID)
    world.cache.put('v:' + VID, {'source': 'lrclib', 'sync': 'none'}, 3600)
    world.stt.want(VID)  # asked again without details: they are kept
    assert world.stt.claim()[2] == {'title': 'T', 'lyrics': 'words'}


def test_a_sleeping_worker_loses_its_claim_and_three_losses_end_it(world):
    world.stt.want(VID); world.audio(VID)
    old = world.stt.claim()[1]
    for _ in range(2):
        world.now += LEASE_SECONDS + 1
        assert world.stt.claim()[1] != old
    assert world.stt.finish(VID, old, good()) is None  # the first worker wakes up too late
    world.now += LEASE_SECONDS + 1
    assert world.stt.claim() is None and world.stt.counts() == {'failed': 1}


def test_reported_error_frees_the_song_at_once(world):
    world.stt.want(VID); world.audio(VID)
    assert world.stt.finish(VID, world.stt.claim()[1], {'error': 'decode'}) == 'waiting'
    assert world.stt.claim()[0] == VID


ALIGNED = {'state': 'aligned', 'gain': 0.3, 'missing': 0.01}


@pytest.mark.parametrize('change,state', [({}, 'draft'), ({'trust': 0.59}, 'rejected'), ({'state': 'none'}, 'rejected'), ({'lines': []}, 'rejected'),
                                          (ALIGNED, 'aligned'), ({**ALIGNED, 'gain': 0.19}, 'rejected'), ({**ALIGNED, 'missing': 0.09}, 'rejected'),
                                          ({**ALIGNED, 'lines': []}, 'rejected')])
def test_doubtful_results_are_kept_but_not_served(world, change, state):
    world.stt.want(VID); world.audio(VID)
    world.cache.put('v:' + VID, {'source': 'lrclib', 'sync': 'none'}, 3600)
    assert world.stt.finish(VID, world.stt.claim()[1], good(**change)) == state
    assert (world.stt.lyrics(VID) is not None) == (state == 'draft')
    assert world.cache.get('v:' + VID)['source'] == ('jukes_aligned' if state == 'aligned' else 'lrclib')
    assert world.cache.counts() == {}  # never queued for LRCLIB


@pytest.mark.parametrize('change', [{'language': 'fr'}, {'trust': True}, {'trust': float('nan')}, {'state': 'x'}, {**ALIGNED, 'gain': None}, {'audio_ms': 0},
    {'lines': [{'text': 'a', 'start_ms': 5}, {'text': 'b', 'start_ms': 4}]}, {'lines': [{'text': 'a\nb', 'start_ms': 0}]},
    {'lines': [{'text': 'a', 'start_ms': 100_001}]}, {'lines': ['a']}, {'lines': None}])
def test_malformed_results_are_refused(world, change):
    world.stt.want(VID); world.audio(VID)
    lease = world.stt.claim()[1]
    with pytest.raises(BadResult):
        world.stt.finish(VID, lease, good(**change))
    assert world.stt.holds(VID, lease)


def test_joiners_in_hindi_and_urdu_spelling_are_accepted(world):
    world.stt.want(VID); world.audio(VID)
    lines = [{'text': 'क्\u200dया می\u200cخواهم', 'start_ms': i} for i in range(5)]
    assert world.stt.finish(VID, world.stt.claim()[1], good(lines=lines)) == 'draft'
    assert world.stt.lyrics(VID)['lines'] == lines


def test_known_misses_are_listed_on_first_start(tmp_path):
    store = Store(tmp_path / 'db.sqlite3')
    cache = LyricsStore(store)
    cache.put('v:' + VID, None, 3600); cache.put('v:' + VID2, {'source': 'lrclib'}, 3600); cache.put('m:a|b||', None, 3600)
    assert Stt(store).counts() == {'waiting': 1}


def _service(world, monkeypatch, captions=lambda *a: None):
    service = Lyrics(store=world.cache, contributions=world.cache, stt=world.stt)
    for name in ('_lrclib', '_music', '_youtube'):
        monkeypatch.setattr(service, name, lambda *a: None)
    monkeypatch.setattr(service, '_auto_captions', captions)
    return service


def test_lookup_lists_the_song_then_serves_it_only_to_apps_that_label_it(world, monkeypatch):
    service, ask = _service(world, monkeypatch), dict(duration=100_000, video_id=VID)
    assert service.lookup('T', 'A', accept_stt=True, **ask) is None
    world.audio(VID)
    world.stt.finish(VID, world.stt.claim()[1], good())
    made = service.lookup('T', 'A', accept_stt=True, **ask)
    assert made['source'] == 'jukes_stt' and made['auto_generated'] is True and len(made['lines']) == 6
    assert service.lookup('T', 'A', **ask) is None                                             # older app
    assert service.lookup('T', 'A', accept_stt=True, duration=110_000, video_id=VID) is None    # another recording
    assert world.cache.get('v:' + VID) is None and world.cache.counts() == {}  # not cached, not queued for LRCLIB


def test_plain_lyrics_are_served_and_the_song_is_listed_with_them(world, monkeypatch):
    service = _service(world, monkeypatch); world.audio(VID)
    monkeypatch.setattr(service, '_lrclib', lambda *a: {'source': 'lrclib', 'sync': 'none', 'plain_lyrics': 'a\nb'})
    for _ in range(2):  # looked up, then from the cache
        assert service.lookup('T', 'A', duration=100_000, video_id=VID)['plain_lyrics'] == 'a\nb'
    _, lease, song = world.stt.claim()
    assert song == {'title': 'T', 'artist': 'A', 'duration_ms': 100_000, 'lyrics': 'a\nb'}
    world.stt.finish(VID, lease, good(**ALIGNED))
    assert service.lookup('T', 'A', duration=100_000, video_id=VID)['source'] == 'jukes_aligned'


def test_captions_come_first_and_a_failed_check_lists_nothing(world, monkeypatch):
    captions = {'source': 'youtube_auto_captions', 'sync': 'none', 'auto_generated': True, 'plain_lyrics': 'x'}
    assert _service(world, monkeypatch, lambda *a: captions).lookup('T', 'A', duration=1, video_id=VID) == captions
    def broken(*a): raise OSError
    _service(world, monkeypatch, broken).lookup('T', 'A', duration=1, video_id=VID)
    assert world.stt.counts() == {}


@pytest.fixture
def worker(env):  # noqa: F811
    from jukes.app import create_app
    from jukes.routes import Settings
    services = env.app.extensions['jukes']
    LyricsStore(services.cache.store)
    services.stt = Stt(services.cache.store)
    env.client = create_app(services=services, config=Settings(stt_token=TOKEN)).test_client()
    env.auth = {'Authorization': 'Bearer ' + TOKEN}
    return env


def test_worker_routes_need_the_token_and_are_absent_without_one(env, worker):  # noqa: F811
    assert worker.client.post('/v1/stt/claim').status_code == 401
    assert worker.client.post('/v1/stt/claim', headers={'Authorization': 'Bearer nope'}).status_code == 401
    assert worker.client.post('/v1/stt/result', json={}).status_code == 401
    assert worker.client.get(f'/v1/stt/audio/{VID}').status_code == 401
    assert worker.client.post('/v1/stt/claim', headers=worker.auth).status_code == 204
    assert env.app.test_client().post('/v1/stt/claim', headers=worker.auth).status_code == 404


def test_worker_claims_downloads_and_uploads(worker):
    services = worker.app.extensions['jukes']
    services.jobs.submit(AudioKey(VID, AUDIO_POLICY), requested=True)
    for _ in range(200):
        if services.cache.lookup(AudioKey(VID, AUDIO_POLICY)):
            break
        __import__('time').sleep(0.02)
    services.stt.want(VID)
    job = worker.client.post('/v1/stt/claim', headers=worker.auth).get_json()
    assert job['video_id'] == VID
    audio = f'/v1/stt/audio/{VID}?lease='
    assert worker.client.get(audio + job['lease'], headers=worker.auth).data == PAYLOAD
    assert worker.client.get(audio + 'x', headers=worker.auth).status_code == 409
    post = lambda body: worker.client.post('/v1/stt/result', json=body, headers=worker.auth)
    assert post({**job, **good(language='xx')}).status_code == 400
    assert post({**job, **good()}).get_json() == {'state': 'draft'}
    assert post({**job, **good()}).status_code == 409
