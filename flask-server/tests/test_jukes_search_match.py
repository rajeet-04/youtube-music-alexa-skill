"""POST /v1/search and POST /v1/match."""

from __future__ import annotations

import pytest

from tests.test_jukes_api import VID, VID2, env, key, post, song  # noqa: F401


def test_search_returns_songs_and_warms_requested_count(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200), song(VID2, "Other", "Some Artist", 180)]
    r = post(env, "/v1/search", {"query": "song name", "warm": 1})
    assert r.status_code == 200
    body = r.get_json()
    assert [t["video_id"] for t in body["results"]] == [VID, VID2]
    assert body["warmed"] == 1
    assert env.cache.lookup(key(VID2)) is None and not env.jobs.has_active(key(VID2))


def test_search_without_warm_starts_no_download(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200)]
    body = post(env, "/v1/search", {"query": "song name"}).get_json()
    assert body["warmed"] == 0
    assert not env.jobs.has_active(key())


@pytest.mark.parametrize("body", [{}, {"query": ""}, {"query": "x", "warm": 4}, {"query": "x", "warm": True},
                                  {"query": "x", "other": 1}, {"query": "x" * 301}])
def test_search_rejects_bad_input(env, body):
    assert post(env, "/v1/search", body).status_code == 400


def test_search_upstream_failure_is_502(env):
    env.yt.fail = True
    assert post(env, "/v1/search", {"query": "x"}).status_code == 502


def test_match_resolves_each_track_and_reports_misses(env):
    env.yt.items = [song(VID, "Song Name", "Some Artist", 200)]
    r = post(env, "/v1/match", {"tracks": [
        {"title": "Song Name", "artist": "Some Artist", "duration_ms": 200_000},
        {"title": "Unknown Tune", "artist": "Nobody", "duration_ms": 200_000}]})
    assert r.status_code == 200
    first, second = r.get_json()["matches"]
    assert first["match"]["video_id"] == VID
    assert second == {"match": None, "error": "no_match"}
    assert not env.jobs.has_active(key())  # matching never downloads


@pytest.mark.parametrize("body", [{}, {"tracks": []}, {"tracks": [{"title": "a"}]},
                                  {"tracks": [{"video_id": VID}]}, {"tracks": [{"title": "a", "artist": "b"}] * 11}])
def test_match_rejects_bad_input(env, body):
    assert post(env, "/v1/match", body).status_code == 400
