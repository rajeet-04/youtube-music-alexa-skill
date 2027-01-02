"""Songs without timed lyrics, handed to an outside worker that makes them from the audio.

A lookup that finds nothing, or only plain text, puts the song on the list. A worker (the Mac, in a container) claims one
song at a time, downloads the cached audio and posts timed lines back. A claim is a lease: when the
Mac sleeps mid-song, the song is free again once it runs out. The server never connects to the worker.

Two kinds come back. "aligned" is text a person wrote, timed by the worker: it goes into `jukes_lyrics`. "draft" is
machine-made: it stays in this table and is served only after every other source has failed, to apps that say they
can label it. Neither is offered to LRCLIB.
"""

from __future__ import annotations

import json
import time
import unicodedata
import uuid

from .lyrics import LENGTH_TOLERANCE_MS
from .routes import AUDIO_POLICY

LEASE_SECONDS = 900
MAX_ATTEMPTS = 3
LANGUAGES = ('hi', 'ur', 'pa', 'en')
MAX_LINES, MAX_TEXT, MIN_LINES = 600, 300, 4
# The worker applies the same limits (tools/lyrics-stt: sync.ENOUGH, auto.MISSING, draft.TRUST); these are checked
# again here, because an aligned result is served as real lyrics.
MIN_GAIN, MAX_MISSING, MIN_TRUST = 0.2, 0.08, 0.6
ALIGNED_TTL = 365 * 86400


class BadResult(ValueError):
    pass


def _number(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise BadResult(f'invalid {name}')
    return value


def _clean(body):
    """The worker's result, checked field by field; raises BadResult."""
    if body.get('language') not in LANGUAGES:
        raise BadResult('invalid language')
    audio_ms = int(_number(body.get('audio_ms'), 1, 86_400_000, 'audio_ms'))
    lines, last = body.get('lines'), 0
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise BadResult('invalid lines')
    out = []
    for line in lines:
        text = line.get('text') if isinstance(line, dict) else None
        # Not str.isprintable(): it refuses the joiners (U+200C, U+200D) that Hindi and Urdu spelling uses.
        if (not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT
                or any(unicodedata.category(c) in ('Cc', 'Cs', 'Zl', 'Zp') for c in text)):
            raise BadResult('invalid line text')
        start = int(_number(line.get('start_ms'), last, audio_ms, 'start_ms'))
        out.append({'text': text.strip(), 'start_ms': start})
        last = start
    return {'language': body['language'], 'audio_ms': audio_ms, 'lines': out}


class Stt:
    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        with store.transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS jukes_stt (
                    video_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL CHECK (state IN ('waiting', 'aligned', 'draft', 'rejected', 'failed')),
                    lease TEXT, lease_until REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    song TEXT, result TEXT, detail TEXT, wanted_at REAL NOT NULL, updated_at REAL NOT NULL)""")
            # Songs already known to have nothing, from before this list existed (LyricsStore's table).
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'jukes_lyrics'").fetchone():
                now = self.clock()
                connection.execute("INSERT OR IGNORE INTO jukes_stt (video_id, state, wanted_at, updated_at) "
                                   "SELECT substr(key, 3), 'waiting', ?, ? FROM jukes_lyrics "
                                   "WHERE key LIKE 'v:%' AND result IS NULL", (now, now))

    def want(self, video_id, song=None):
        """A listener asked for this song and there was nothing timed. `song`: title, artist, duration_ms, lyrics."""
        now = self.clock()
        song = json.dumps(song, ensure_ascii=False) if song else None
        with self.store.transaction() as connection:
            connection.execute("INSERT INTO jukes_stt (video_id, state, song, wanted_at, updated_at) VALUES (?, 'waiting', ?, ?, ?) "
                               "ON CONFLICT(video_id) DO UPDATE SET wanted_at = excluded.wanted_at, song = COALESCE(excluded.song, song)",
                               (video_id, song, now, now))

    def claim(self):
        """The most recently wanted song whose audio is cached: (video_id, lease, song), or None."""
        now, lease = self.clock(), uuid.uuid4().hex
        with self.store.transaction() as connection:
            connection.execute("UPDATE jukes_stt SET state = 'failed', lease = NULL, detail = 'lease_expired', updated_at = ? "
                               "WHERE state = 'waiting' AND attempts >= ? AND lease_until < ?", (now, MAX_ATTEMPTS, now))
            # Songs that got timed lyrics in the meantime are left alone.
            row = connection.execute(
                "SELECT s.video_id, s.song FROM jukes_stt s JOIN jukes_audio a ON a.video_id = s.video_id AND a.policy = ? "
                "LEFT JOIN jukes_lyrics l ON l.key = 'v:' || s.video_id AND l.result IS NOT NULL AND l.expires_at > ? "
                "AND COALESCE(json_extract(l.result, '$.sync'), '') != 'none' "
                "WHERE s.state = 'waiting' AND s.lease_until < ? AND l.key IS NULL "
                "ORDER BY s.wanted_at DESC LIMIT 1", (AUDIO_POLICY, now, now)).fetchone()
            if row is None:
                return None
            connection.execute('UPDATE jukes_stt SET lease = ?, lease_until = ?, attempts = attempts + 1, updated_at = ? '
                               'WHERE video_id = ?', (lease, now + LEASE_SECONDS, now, row['video_id']))
        return row['video_id'], lease, json.loads(row['song'] or '{}')

    def holds(self, video_id, lease):
        with self.store.connection() as connection:
            return bool(lease) and connection.execute(
                "SELECT 1 FROM jukes_stt WHERE video_id = ? AND lease = ? AND state = 'waiting'",
                (video_id, lease)).fetchone() is not None

    def finish(self, video_id, lease, body):
        """Store a claimed song's result; returns its state, or None when the claim is no longer held."""
        if body.get('error') is not None:
            state, result, detail = None, None, str(body['error'])[:200]
        else:
            result, kind = _clean(body), body.get('state')
            if kind == 'aligned':
                good = (_number(body.get('gain'), -1, 1, 'gain') >= MIN_GAIN
                        and _number(body.get('missing'), 0, 1, 'missing') <= MAX_MISSING)
            elif kind in ('draft', 'none'):
                good = _number(body.get('trust'), 0, 1, 'trust') >= MIN_TRUST and kind == 'draft'
            else:
                raise BadResult('invalid state')
            good = good and len(result['lines']) >= MIN_LINES
            state, detail = (kind if good else 'rejected'), (None if good else 'low_confidence')
        with self.store.transaction() as connection:
            row = connection.execute("SELECT attempts FROM jukes_stt WHERE video_id = ? AND lease = ? AND state = 'waiting'",
                                     (video_id, lease)).fetchone()
            if row is None:
                return None
            state = state or ('failed' if row['attempts'] >= MAX_ATTEMPTS else 'waiting')
            connection.execute('UPDATE jukes_stt SET state = ?, result = ?, detail = ?, lease = NULL, lease_until = 0, '
                               'updated_at = ? WHERE video_id = ?',
                               (state, json.dumps(result, ensure_ascii=False) if result else None, detail,
                                self.clock(), video_id))
            if state == 'aligned':
                timed = {'source': 'jukes_aligned', 'sync': 'line', 'verified': False, 'video_id': video_id,
                         'lines': result['lines'], 'plain_lyrics': '\n'.join(line['text'] for line in result['lines'])}
                connection.execute('INSERT OR REPLACE INTO jukes_lyrics VALUES (?, ?, ?)',
                                   ('v:' + video_id, json.dumps(timed, ensure_ascii=False), self.clock() + ALIGNED_TTL))
        return state

    def lyrics(self, video_id, duration=None):
        """The draft for the song as a lookup result, or None."""
        with self.store.connection() as connection:
            row = connection.execute("SELECT result FROM jukes_stt WHERE video_id = ? AND state = 'draft'",
                                     (video_id,)).fetchone()
        if row is None:
            return None
        found = json.loads(row['result'])
        if duration and abs(found['audio_ms'] - duration) > LENGTH_TOLERANCE_MS:
            return None  # not the same recording: the timing would be off
        return {'source': 'jukes_stt', 'sync': 'line', 'auto_generated': True, 'verified': False,
                'video_id': video_id, 'language': found['language'], 'lines': found['lines'],
                'plain_lyrics': '\n'.join(line['text'] for line in found['lines'])}

    def counts(self):
        with self.store.connection() as connection:
            return dict(connection.execute('SELECT state, COUNT(*) FROM jukes_stt GROUP BY state').fetchall())
