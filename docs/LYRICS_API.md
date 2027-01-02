# Lyrics lookup

`GET /v1/lyrics?title=Rangeen&artist=Hasan%20Raheem&duration_ms=222000&video_id=J78lINC__HE`

`title` and `artist` are required. `album`, `duration_ms` and `video_id` are optional. Send the video ID that is actually playing and its length: most rules below need both.

## Order

The first trustworthy timed result is returned:

1. **LRCLIB.** An exact lookup is tried first, then a search. A search result is accepted when its title starts with the requested title (or the reverse), for example "Rangeen | Coke Studio Nu.WAV", and its length is within 5 s.
2. **YouTube Music timed lyrics** for the same video. These are timed to the song itself.
3. **Hand-made captions on the same video**, accepted only when its length is within 3 s. YouTube's automatic (speech-recognition) captions are never used: on songs they come out as fragments. Hold Out (`P_PX7zL2eTk`) came out as "Give me / the / Yeah. / person. / Rockar.".
4. **Plain text**, from LRCLIB and then YouTube Music.

When the result is plain text, or there is no result, the response is returned at once. A background job then looks for **hand-made subtitles on another upload of the same recording**, such as an official video. It proves that the upload contains the same recording by audio alignment and shifts the subtitles onto the song. The result is cached, so the next request gets it.

## Trust rules

| Rule | Found on |
|---|---|
| LRCLIB timing with only whole-second stamps (six or more lines) is rejected; the words are kept. | Rangeen: four copies, up to 57 s off. |
| Timing that runs more than 5 s past the song or record length is rejected. | A Rangeen copy claiming 167 s with stamps to 3:32. |
| Timing that goes backwards is rejected. | |
| Captions: `♪` is removed, wrapped lines are joined, and lines that are only a sound label (`[Music]`, `[RINGING SOUND]`) are dropped. | Shape of You music video |
| Bilingual subtitles (a lyric line plus a translation line) keep only the lyric line. | Coke Studio's official Rangeen video |
| Another upload is used only if audio alignment finds one constant offset: at least 6 of 8 song excerpts within 0.1 s, searched only where the whole song fits inside the video. | The repeated Rangeen chorus matched its other repeats until the search range was limited. |
| A video of a different length is never used without that alignment. | Blinding Lights: 263 s video vs 202 s song |
| LRCLIB records JUKES published from automatic captions are ignored while their text is unchanged (`jukes_lyrics_distrust`). | Hold Out, LRCLIB 40282478, and 648 others published between 2026-11-16 and 2026-11-27 |

Rejected timing is reported as `timing_rejected` (`whole_seconds`, `past_end` or `out_of_order`), and that result is returned as text only.

## Response

Every response contains `source`, `sync` and `verified`. The possible values are:

- `source`: `lrclib`, `youtube_music`, `youtube_captions` or `youtube_subtitles`.
- `sync`: `word`, `segment`, `line`, `none` or `instrumental`.
- `verified`: always `false`. No human has reviewed the result.

Other fields depend on the source:

- **LRCLIB:** `plain_lyrics`, `synced_lyrics` (LRC), `lyricsfile`, `lrclib_id` and `track`.
- **YouTube results:** `video_id`, `plain_lyrics` and, when timed, `lines` (each with `text`, `start_ms` and an optional `end_ms`).
- **Aligned subtitles:** additionally `subtitle_video_id`, `offset_ms` and `language`.

`upgrading: true` means a better version may be available on a later request.

## Status codes

| Status | Meaning |
|---|---|
| 200 | A result |
| 404 `lyrics_not_found` | Nothing found. If the background search is running, the error is `retryable` with `Retry-After: 60`. |
| 502 `lyrics_upstream_error` | A source failed and nothing usable was found. Retryable. |
| 503 `lyrics_busy` | Three lookups are already running. Retryable. |
| 429 | More than 20 lookups a minute from one client |

Results are cached in the server database: hits for 30 days, misses for 1 day, and a placeholder for 15 minutes while an upgrade runs. At most 30 upgrades start per hour.

## Contributions to LRCLIB

Aligned official-subtitle results, hand-made captions and YouTube Music lyrics (including Musixmatch or LyricFind results) are queued in `jukes_lyrics_contrib`, keyed by YouTube Music's own title, artists, album and length. Source attribution is retained in the queue. Both timed and plain lyrics are eligible. The publisher runs only with `JUKES_LYRICS_CONTRIBUTE=1`, at most one item every `JUKES_LYRICS_CONTRIBUTE_SECONDS` (default 600). Before publishing, it checks LRCLIB again:

- If LRCLIB already has trustworthy timing under that signature, the item is skipped.
- A plain-only candidate is also skipped if LRCLIB already has a record; otherwise it is published as plain lyrics without invented timing.
- If LRCLIB has no record, or only untrustworthy timing, the lyrics are published. Publishing to an existing signature replaces that record's lyrics.

The proof-of-work challenge runs in a child process. An item is marked `failed` after 3 failed attempts.

Only `youtube_music`, `youtube_subtitles` and hand-made `youtube_captions` results can be queued. Anything flagged `auto_generated`, and any other source, is refused both when it is offered and again by the publisher, so automatic captions and speech-to-text lyrics never reach LRCLIB. When real lyrics are later found for a song whose machine captions we published, its queue item goes back to `pending` (`detail: replaces_asr`), and the publisher replaces our record, which it treats as missing.

After deploying, list the earlier uploads once (about one LRCLIB request a second):

    docker exec ytmusic python -m jukes.lyrics_store distrust-captions

## Lyrics from the audio (transcription worker)

Off unless `JUKES_STT_TOKEN` (32 characters or more) is set. When a lookup with a `video_id` finds only plain lyrics, or nothing (automatic captions included), the song goes on a list (`jukes_stt`) with its title, artist, length and plain text. A worker outside the server (`tools/lyrics-stt` in the app repo) takes songs from it. The server does no transcription and never connects to the worker.

All three routes need `Authorization: Bearer <JUKES_STT_TOKEN>` and answer 404 when the feature is off:

- `POST /v1/stt/claim`: `{"video_id", "lease", "song"}`, or 204 when there is nothing to do. Only songs whose audio is already cached are offered, most recently asked for first. A claim lasts 15 minutes; after three claims without a result the song is marked `failed`. `song` has `title`, `artist`, `duration_ms` and `lyrics` (plain text), and is empty for songs listed before they were kept.
- `GET /v1/stt/audio/<video_id>?lease=`: the cached audio. Never starts a download and does not count as a play.
- `POST /v1/stt/result`: `video_id`, `lease` and `error`, or `state`, `language`, `audio_ms` and `lines` (`text`, `start_ms`). `state` is `aligned` (with `gain` and `missing`), `draft` or `none` (both with `trust`). Answers the song's new state. 409 when the claim has run out.

The server checks the limits at the top of `jukes/stt.py` again and keeps anything below them as `rejected`, not served.

- `aligned` is text found on LRCLIB or YouTube Music, or the plain text we had, timed by the worker. It is written to `jukes_lyrics` for a year as `"source": "jukes_aligned"` and every app version gets it.
- `draft` is machine-made. `/v1/lyrics` serves it as `"source": "jukes_stt"`, `"auto_generated": true`, only when every other source has nothing, only within 3 s of the requested length, and only for requests with `auto=1`. App versions that send it label these lyrics in the lyrics view (not yet in the mini player); older versions get the usual 404.

Neither is ever offered to LRCLIB.
