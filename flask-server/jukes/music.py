"""Track metadata resolution against YouTube Music (anonymous by default).

``Music.resolve`` turns either a video id or a title/artist (optional duration)
into a verified ``Track``. Candidate matching is strict: wrong artists,
unrequested renditions (live, remix, karaoke...) and out-of-tolerance durations
are rejected instead of silently substituted.
"""

from __future__ import annotations

import difflib
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Callable

log = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{11}\Z")

_MODIFIER_TOKENS = {
    "cover", "covers", "karaoke", "remix", "remixes", "instrumental", "acoustic", "unplugged",
    "live", "lofi", "slowed", "reverb", "mashup", "megamix", "medley", "remake", "parody",
    "8d", "nightcore", "tribute", "reprise", "sped",
    # Instrument renditions ("Flute Version: Haule Haule") are instrumentals by another name.
    "flute", "piano", "guitar", "violin", "sitar", "sax", "saxophone", "tabla", "harmonium", "santoor",
    "shehnai", "veena", "ukulele", "cello", "drum", "drums", "orchestral", "symphony", "ringtone", "bgm",
}
_PROMO_TOKENS = {"teaser", "trailer", "promo", "preview", "snippet", "announcement"}


class MusicError(Exception):
    code = "music_error"
    retryable = False


class NoMatch(MusicError):
    code = "no_match"


class RejectedMatch(MusicError):
    code = "match_rejected"


class UpstreamError(MusicError):
    code = "upstream_error"
    retryable = True


@dataclass(frozen=True)
class TrackSelector:
    video_id: str | None = None
    title: str | None = None
    artist: str | None = None
    duration_ms: int | None = None
    query: str | None = None  # legacy free-text lookup (/audio/?q=)

    @property
    def cache_key(self) -> tuple:
        return (self.video_id, self.title, self.artist, self.duration_ms, self.query)


@dataclass(frozen=True)
class UserContext:
    installation_id: str | None = None
    generation: int = 0
    locale: str = "en-IN"
    region: str = "IN"
    personalization_status: str = "anonymous"

    @property
    def cache_key(self) -> tuple:
        return (self.installation_id, self.generation, self.locale, self.region)


ANONYMOUS = UserContext()
KEEPALIVE_VIDEO_ID = "dQw4w9WgXcQ"


@dataclass(frozen=True)
class Track:
    video_id: str
    title: str
    artists: tuple[str, ...] = ()
    album: str | None = None
    duration_ms: int | None = None
    artwork_url: str | None = None
    # Exact title and artist, but the length is outside the usual tolerance (music videos carry intros).
    length_relaxed: bool = False
    # Exact title and length, but the credited artists differ from the request (often a composer
    # was requested and the singer is credited). The app should verify before trusting it.
    artist_relaxed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "artists": list(self.artists),
            "artist": " and ".join(self.artists),
            "album": self.album,
            "duration_ms": self.duration_ms,
            "artwork_url": self.artwork_url,
            **({"length_relaxed": True} if self.length_relaxed else {}),
            **({"artist_relaxed": True} if self.artist_relaxed else {}),
        }


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower().replace("&", " and "))


def _score(query: str, text: str) -> float:
    """0..1 share of the query's tokens present (fuzzily) in ``text``."""
    result = set(_tokens(text))
    wanted = [t for t in _tokens(query) if t != "by"]
    if not result or not wanted:
        return 0.0
    hit = 0.0
    for token in wanted:
        if token in result:
            hit += 1
        else:
            close = difflib.get_close_matches(token, result, n=1, cutoff=0.8)
            if close:
                hit += difflib.SequenceMatcher(None, token, close[0]).ratio()
    return hit / len(wanted)


def _squash(text: str) -> str:
    return "".join(_tokens(text))


def _artist_score(wanted: str, credited: tuple[str, ...]) -> float:
    """0..1 agreement of any requested artist ("A, B") with the credits."""
    return max(_one_artist_score(name, credited) for name in [wanted, *_requested_artists(wanted)])


def _requested_artists(artist: str) -> list[str]:
    """The app sends every credited artist as "A, B"; Bollywood lists the composer first."""
    return [a.strip() for a in (artist or "").split(", ") if a.strip()]


def _one_artist_score(wanted: str, credited: tuple[str, ...]) -> float:
    """0..1 artist agreement; "Lash Curry" equals the credit "Lashcurry" (spacing is not identity)."""
    flat = _squash(wanted)
    if not flat:
        return 1.0
    names = [_squash(a) for a in credited if a]
    if any(flat == n or (len(flat) >= 4 and (flat in n or n in flat) and min(len(flat), len(n)) >= 4) for n in names):
        return 1.0
    return _score(wanted, " ".join(credited))


_NOISE_TOKENS = {"feat", "ft", "featuring", "with", "from", "official", "audio", "video", "lyrics", "lyric",
                 "hd", "hq", "song", "music", "edit", "remastered", "remaster"}


def _title_precision(query: str, candidate: str, artists: tuple[str, ...]) -> float:
    """1.0 when the candidate adds nothing beyond the query (and its own artists).

    Search ranking is popularity-driven, so "Enchanted (Taylor's Version)" can outrank the
    plain "Enchanted"; recall alone cannot tell them apart, precision can.
    """
    wanted = set(_tokens(query))
    own = set(_tokens(" ".join(artists)))
    extra = [t for t in _tokens(candidate) if t not in wanted and t not in own and t not in _NOISE_TOKENS]
    # Spelling variants of a requested token are not "extra".
    extra = [t for t in extra if not difflib.get_close_matches(t, wanted, n=1, cutoff=0.8)]
    total = len(_tokens(candidate)) or 1
    return max(0.0, 1.0 - len(extra) / total)


_CREDIT_BRACKET = re.compile(
    r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with|from|(?:\d{4}\s+)?(?:digital\s+)?re-?master(?:ed)?)\b[^)\]]*[)\]]", re.I)
_PLAIN_SUFFIX = re.compile(
    r"\s+-\s+(?:from\b.*|(?:\d{4}\s+)?(?:digital\s+)?re-?master(?:ed)?\b.*|(?:mono|stereo|radio edit|studio version|"
    r"album version|single version|original version|original mix|explicit|deluxe(?: edition)?|bonus track)\s*$)", re.I)


def _core_title(title: str) -> str:
    """Spotify-style title without credits/provenance: ``X - From "Film"`` / ``X (feat. Y)`` -> ``X``."""
    core = _PLAIN_SUFFIX.sub("", _CREDIT_BRACKET.sub("", title or "")).strip()
    return core or (title or "").strip()


def _clean_artist(name: str | None) -> str:
    name = (name or "").strip()
    return re.sub(r"\s*-\s*topic$", "", name, flags=re.I).strip()


def _artists(item: dict[str, Any]) -> tuple[str, ...]:
    names = [_clean_artist(a.get("name")) for a in item.get("artists") or [] if isinstance(a, dict)]
    return tuple(n for n in names if n)


def _artwork(thumbnails: Any) -> str | None:
    if isinstance(thumbnails, list) and thumbnails and isinstance(thumbnails[-1], dict):
        return thumbnails[-1].get("url") or None
    return None


def _duration_ms(item: dict[str, Any]) -> int | None:
    for key in ("duration_seconds", "lengthSeconds"):
        try:
            seconds = int(float(item.get(key)))
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds * 1000
    text = item.get("duration") or item.get("length")
    if isinstance(text, str):
        try:
            seconds = 0
            for part in text.strip().split(":"):
                seconds = seconds * 60 + int(part)
        except ValueError:
            return None
        return seconds * 1000 if seconds > 0 else None
    return None


# An intro/outro is seconds, not minutes: a 5:41 video is not a 4:32 song. Fixed cap, never a share of the length.
LOOSE_LENGTH_MAX_MS = 30_000.0


def duration_tolerance_ms(target_ms: int) -> float:
    return max(8_000.0, target_ms * 0.07)


@dataclass(frozen=True)
class RadioResult:
    tracks: tuple[Track, ...]
    personalization_status: str


def _is_auth_error(error: BaseException) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return any(token in text for token in (
        "401", "403", "unauthor", "forbidden", "authenticat", "logged out", "login", "sign in", "cookie"))


class Music:
    """``client_factory(context)`` returns an object with ``search`` and ``get_song``."""

    def __init__(
        self,
        client_factory: Callable[[UserContext], Any],
        *,
        clock: Callable[[], float] = time.time,
        cache_size: int = 5_000,
        cache_ttl: float = 600.0,
        negative_ttl: float = 300.0,
        override_lookup: Callable[[str], str | None] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._override_lookup = override_lookup
        self._clock = clock
        self._cache_size = cache_size
        self._cache_ttl = cache_ttl
        self._negative_ttl = negative_ttl
        self._cache: OrderedDict[tuple, tuple[float, Track]] = OrderedDict()
        self._negative: OrderedDict[tuple, tuple[float, type[MusicError], str]] = OrderedDict()
        self._inflight: dict[tuple, list] = {}  # key -> [lock, waiters]
        self._lock = threading.Lock()

    def start_keepalive(self, interval: float) -> threading.Event:
        """Keep the anonymous YouTube Music connection warm: a cold one costs ~3.5 s on the first tap."""
        def loop() -> None:
            while True:
                try:
                    self._client_factory(ANONYMOUS).get_watch_playlist(videoId=KEEPALIVE_VIDEO_ID, limit=1)
                except Exception:  # noqa: BLE001 - best effort; real requests report their own errors
                    pass
                if stop.wait(interval):
                    return
        stop = threading.Event()
        threading.Thread(target=loop, name="jukes-music-keepalive", daemon=True).start()
        return stop

    # -- cache ---------------------------------------------------------
    def _cached(self, key: tuple) -> Track | None:
        with self._lock:
            hit = self._cache.get(key)
            if hit is None:
                return None
            if self._clock() - hit[0] > self._cache_ttl:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return hit[1]

    def _store(self, key: tuple, track: Track) -> None:
        with self._lock:
            self._cache[key] = (self._clock(), track)
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    # -- personalisation -----------------------------------------------
    def invalidate_installation(self, installation_id: str) -> None:
        invalidate = getattr(self._client_factory, "invalidate", None)
        if invalidate is not None:
            invalidate(installation_id)
        with self._lock:
            for cache in (self._cache, self._negative):
                for key in list(cache):
                    if isinstance(key[1], tuple) and key[1][0] == installation_id:
                        del cache[key]


    @staticmethod
    def context(installation_id: str | None, status: Any = None) -> UserContext:
        """UserContext for an installation; ``status`` is a ``ConnectionStatus``."""
        if installation_id is None:
            return ANONYMOUS
        connected = bool(status is not None and status.connected)
        return UserContext(
            installation_id=installation_id,
            generation=int(getattr(status, "credential_generation", 0) or 0),
            personalization_status="connected" if connected else "anonymous",
        )

    def radio(self, video_id: str, limit: int, context: UserContext = ANONYMOUS) -> RadioResult:
        """Ordered radio for ``video_id``; expired sessions fall back to anonymous.

        Filtering, dedup and queue reseeding stay in the app's own engine.
        """
        status = context.personalization_status
        attempts = [context] if context.personalization_status == "connected" else []
        attempts.append(ANONYMOUS)
        last: BaseException | None = None
        for attempt in attempts:
            try:
                client = self._client_factory(attempt)
                seed = self._audio_seed(client, video_id)
                data = client.get_watch_playlist(videoId=seed, radio=True, limit=limit)
            except Exception as error:  # noqa: BLE001
                last = error
                if attempt is not ANONYMOUS:
                    status = "reconnect_required" if _is_auth_error(error) else "personalization_unavailable"
                continue
            tracks = []
            for item in (data or {}).get("tracks") or []:
                if isinstance(item, dict) and VIDEO_ID_RE.match(str(item.get("videoId") or "")):
                    tracks.append(self._track(item))
            if attempt is ANONYMOUS and status == "connected":
                status = "anonymous"
            return RadioResult(tuple(tracks[:limit]), status)
        raise UpstreamError("radio lookup failed") from last

    # A song's radio depends on which upload seeds it. YouTube Music seeds with the album-track
    # (audio) upload; a music-video upload gives a noticeably different radio (about half the
    # picks for the same song). So a video seed is swapped for its audio upload when one matches.
    _VIDEO_TYPES = {"MUSIC_VIDEO_TYPE_OMV", "MUSIC_VIDEO_TYPE_UGC"}

    def _audio_seed(self, client: Any, video_id: str) -> str:
        """The album-track upload of ``video_id``'s song, or ``video_id`` itself when unsure."""
        key = ("audio-seed", video_id)
        if (hit := self._cached(key)) is not None:
            return hit.video_id
        seed = video_id
        try:
            data = client.get_watch_playlist(videoId=video_id, limit=1)
            first = ((data or {}).get("tracks") or [None])[0]
            if isinstance(first, dict) and first.get("videoId") == video_id \
                    and first.get("videoType") in self._VIDEO_TYPES:
                track = self._track(first)
                selector = TrackSelector(title=track.title, artist=" ".join(track.artists),
                                         duration_ms=track.duration_ms)
                seed = self._by_title(client, selector).video_id
        except Exception:  # noqa: BLE001  # no audio twin found: keep the requested id
            seed = video_id
        self._store(key, Track(video_id=seed, title=""))
        return seed

    # -- resolution ----------------------------------------------------
    @staticmethod
    def title_key(title: str) -> str:
        """Normalised core title: the part of a title that identifies the song."""
        return " ".join(_tokens(_core_title(title)))

    @classmethod
    def override_key(cls, title: str, artist: str) -> str:
        """Key for an admin override: core title plus the main requested artist."""
        main = (_requested_artists(artist) or [""])[0]
        return f"{cls.title_key(title)}|{' '.join(_tokens(main))}"

    def search_songs(self, query: str, limit: int = 8) -> list[Track]:
        """YouTube Music song hits for a free-text query, best first (anonymous search, no ranking)."""
        return [self._track(i) for i in self._search(None, query)[:limit]]

    def verify_video(self, video_id: str) -> Track:
        """Metadata for a video id, used before an admin override is stored (raises MusicError)."""
        return self._by_video_id(self._client_factory(ANONYMOUS), video_id)

    def _override_track(self, client: Any, selector: TrackSelector) -> Track | None:
        """The admin-pinned video for this song, when it still resolves; None otherwise."""
        if self._override_lookup is None or selector.video_id or not selector.title:
            return None
        video_id = self._override_lookup(self.override_key(selector.title, selector.artist or ""))
        if not video_id:
            return None
        try:
            return self._by_video_id(client, video_id)
        except (NoMatch, UpstreamError):
            return None

    def resolve(self, selector: TrackSelector, context: UserContext = ANONYMOUS) -> Track:
        key = (selector.cache_key, context.cache_key)
        if (track := self._cached(key)) is not None:
            return track
        self._raise_if_known_miss(key)
        # Single flight: a warmup and the tap that follows it share one search, not two.
        with self._lock:
            slot = self._inflight.setdefault(key, [threading.Lock(), 0])
            slot[1] += 1
        try:
            with slot[0]:
                if (track := self._cached(key)) is not None:
                    return track
                self._raise_if_known_miss(key)
                client = self._client_factory(context)
                if (pinned := self._override_track(client, selector)) is not None:
                    self._store(key, pinned)
                    return pinned
                try:
                    if selector.video_id:
                        track = self._by_video_id(client, selector.video_id)
                    elif selector.query:
                        track = self._by_query(client, selector)
                    elif selector.title:
                        track = self._by_title(client, selector)
                    else:
                        raise NoMatch("empty selector")
                except (NoMatch, RejectedMatch) as miss:
                    if selector.title:
                        log.warning("resolve %s: %r by %r (%s ms)", miss.code, selector.title, selector.artist,
                                 selector.duration_ms)
                    if selector.title and self._negative_ttl > 0:
                        self._store_miss(key, miss)
                    raise
                self._store(key, track)
                return track
        finally:
            with self._lock:
                slot[1] -= 1
                if slot[1] == 0:
                    self._inflight.pop(key, None)

    def _raise_if_known_miss(self, key: tuple) -> None:
        with self._lock:
            hit = self._negative.get(key)
            if hit is None:
                return
            if self._clock() - hit[0] > self._negative_ttl:
                del self._negative[key]
                return
        raise hit[1](hit[2])

    def _store_miss(self, key: tuple, error: MusicError) -> None:
        with self._lock:
            self._negative[key] = (self._clock(), type(error), str(error))
            while len(self._negative) > 1_000:
                self._negative.popitem(last=False)

    def _by_video_id(self, client: Any, video_id: str) -> Track:
        # The watch ("next") endpoint returns music metadata including the album and
        # is not bot-challenged like the player endpoint that get_song uses.
        try:
            data = client.get_watch_playlist(videoId=video_id, limit=1)
        except Exception as error:  # noqa: BLE001
            if "no content" in str(error).lower():
                raise NoMatch("video not found") from None
            raise UpstreamError("metadata lookup failed") from error
        tracks = (data or {}).get("tracks") if isinstance(data, dict) else None
        item = tracks[0] if tracks and isinstance(tracks[0], dict) else None
        if item is None or item.get("videoId") != video_id:
            raise NoMatch("video not found")
        return self._track(item)

    def _search(self, client: Any, query: str, filter: str = "songs") -> list[dict[str, Any]]:
        # Never search with the signed-in client: authenticated searches are written to the
        # account's YouTube Music search history. Only radio uses the personalised client.
        client = self._client_factory(ANONYMOUS)
        try:
            results = client.search(query, filter=filter, limit=8, ignore_spelling=True)
        except Exception as error:  # noqa: BLE001
            raise UpstreamError("search failed") from error
        return [r for r in results or [] if isinstance(r, dict) and VIDEO_ID_RE.match(str(r.get("videoId") or ""))]

    @staticmethod
    def _track(item: dict[str, Any]) -> Track:
        album = item.get("album")
        return Track(
            video_id=item["videoId"],
            title=str(item.get("title") or ""),
            artists=_artists(item),
            album=(album.get("name") or None) if isinstance(album, dict) else None,
            duration_ms=_duration_ms(item),
            artwork_url=_artwork(item.get("thumbnails") or item.get("thumbnail")),
        )

    def _by_query(self, client: Any, selector: TrackSelector) -> Track:
        """Legacy lookup: best song, nudged by an expected duration (never rejected)."""
        items = self._search(client, selector.query or "")[:5]
        if not items:
            raise NoMatch("no matching song")
        tracks = [self._track(i) for i in items]
        best = tracks[0]
        if selector.duration_ms:
            tolerance = duration_tolerance_ms(selector.duration_ms)
            timed = [t for t in tracks if t.duration_ms]
            within = [t for t in timed if abs(t.duration_ms - selector.duration_ms) <= tolerance]
            if within:
                best = within[0]
            elif timed:
                best = min(timed, key=lambda t: abs(t.duration_ms - selector.duration_ms))
        return best

    def _by_title(self, client: Any, selector: TrackSelector) -> Track:
        title, artist = selector.title or "", selector.artist or ""
        # Main artist only: every extra artist in the query pulls in their other songs.
        query = f"{_core_title(title)} {(_requested_artists(artist) or [''])[0]}".strip()
        songs = self._search(client, query)
        miss: MusicError
        try:
            return self._pick(songs, selector, strict_artist=False)
        except (NoMatch, RejectedMatch) as error:
            miss = error  # the more informative miss: songs existed but were the wrong version
        # YT Music's search is not stable: the right song is sometimes missing from one result list.
        # Ask once more, naming every artist, before falling back to videos.
        names = _requested_artists(artist)
        retry = f"{_core_title(title)} {' '.join(names[:3])}".strip()
        try:
            more = self._search(client, retry) if retry != query else []  # same query: nothing new to ask
        except UpstreamError:
            more = []
        seen = {i.get("videoId") for i in songs}
        extra = [i for i in more if i.get("videoId") not in seen]
        if extra:
            songs = songs + extra
            try:
                return self._pick(songs, selector, strict_artist=False)
            except RejectedMatch as error:
                miss = error
            except NoMatch:
                pass
        # Some releases (e.g. artist-channel uploads) are YouTube videos, not "songs", so the
        # songs filter never lists them. Same checks, but the artist must then be credited.
        videos = self._search(client, query, "videos")
        try:
            return self._pick(videos, selector, strict_artist=True)
        except NoMatch:
            pass
        except RejectedMatch as error:
            miss = error
        # The requested artist is not credited (a composer was requested, the singer is credited):
        # accept only an exact title with an in-tolerance length that no other song shares.
        try:
            return self._pick(songs, selector, strict_artist=False, any_artist=True)
        except NoMatch:
            pass
        # Last: an upload that names the artist in its title instead of crediting it.
        try:
            return self._pick(videos, selector, strict_artist=True, title_credit=True)
        except (NoMatch, RejectedMatch):
            raise miss from None

    def _pick(self, items: list[dict[str, Any]], selector: TrackSelector, *, strict_artist: bool,
              any_artist: bool = False, title_credit: bool = False) -> Track:
        title, artist = selector.title or "", selector.artist or ""
        if not items:
            raise NoMatch("no matching song")
        forms = [title] + ([core] if (core := _core_title(title)) != title else [])
        requested = set(_tokens(title)) | set(_tokens(artist))
        ranked: list[tuple[int, float, float, int, Track]] = []
        considered = 0
        for rank, item in enumerate(items):
            track = self._track(item)
            title_score = max(_score(form, track.title) for form in forms)
            artist_score = _artist_score(artist, track.artists) if artist else 1.0
            if title_credit and artist and artist_score < 0.9:
                artist_score = max(artist_score, *(_score(a, track.title) for a in _requested_artists(artist)))
            if any_artist:
                if title_score < 1.0 or not selector.duration_ms:
                    continue
            elif title_score < 0.8 or artist_score < (0.9 if strict_artist else 0.6):
                continue  # a different song entirely: no match, not a rejection
            considered += 1
            tokens = set(_tokens(track.title)) | set(_tokens(" ".join(track.artists + ((track.album or ""),))))
            if (_MODIFIER_TOKENS & tokens) - requested or (_PROMO_TOKENS & tokens) - requested:
                continue
            # Precision keeps "Enchanted" from resolving to "Enchanted (Taylor's Version)".
            precision = max(_title_precision(form, track.title, track.artists) for form in forms)
            if any_artist and precision < 1.0:
                continue
            gap, loose = 0.0, 0
            if selector.duration_ms and track.duration_ms:
                gap = abs(track.duration_ms - selector.duration_ms)
                # A fan upload that only names the artist in its title must agree to within 8 s.
                limit = min(duration_tolerance_ms(selector.duration_ms), 8_000.0) if title_credit else duration_tolerance_ms(selector.duration_ms)
                if gap > limit:
                    # Music videos often carry an intro/outro the studio cut lacks. An exact title and
                    # artist may still win with a wider gap, but never over an in-tolerance candidate.
                    exact = title_score >= 1.0 and artist_score >= 0.9 and precision >= 1.0
                    if any_artist or not (exact and gap <= LOOSE_LENGTH_MAX_MS):
                        continue
                    loose = 1
            elif (strict_artist or any_artist) and selector.duration_ms:
                continue  # an unlisted-length video cannot be verified
            ranked.append((loose, -(title_score + artist_score + precision), gap, rank, track))
        if any_artist:
            ranked.sort(key=lambda r: r[2])  # nearest length first
            # Several songs sharing the title only resolve when one is clearly the same recording
            # (within 3 s) and the next is 5 s or more further away, or 3 s when the nearest is also
            # the top search hit (the query names the requested artist); otherwise do not guess.
            if not ranked or (len(ranked) > 1 and not (ranked[0][2] <= 3_000 and (
                    ranked[1][2] - ranked[0][2] >= 5_000
                    or (ranked[0][3] == min(r[3] for r in ranked) and ranked[1][2] - ranked[0][2] >= 3_000)))):
                raise NoMatch("no matching song")
            return replace(ranked[0][4], artist_relaxed=True)
        if not ranked:
            if considered:
                raise RejectedMatch("candidates differ in version or duration")
            raise NoMatch("no matching song")
        ranked.sort(key=lambda r: r[:4])
        best = ranked[0]
        return replace(best[4], length_relaxed=True) if best[0] else best[4]
