# Changelog

## Unreleased

### Added

- Stream v2 pipeline: `--stream-v2` on `track` and `album`. Opt-in;
  requires `pip install 'kabooz[stream]'` (adds `cryptography>=41`).
  Segments are downloaded, decrypted, and assembled locally; output
  is PCM-identical to the legacy path. Config:
  `download.use_stream_v2` (default `false`),
  `credentials.session_cache_path` (default
  `~/.config/qobuz/stream_v2_session.json`).
- `kabooz login` derives `app_id`/`app_secret` from the web player
  bundle when neither flag, environment variable, nor config provides
  them. `--refresh-credentials` forces re-derivation.
- `StreamV2Error(APIError)` — distinguishes v2 pipeline failures from
  legacy download errors.
- Qobuz-native lyrics provider via `/track/lyricsUrl`. Two-step:
  signed RPC returns a pre-signed CloudFront URL, then a bare GET
  to that URL returns the document. Handles lsync/wsync (written
  as standard LRC, line-level timing) and plain content types.
- `--lyrics-source {auto,qobuz,lrclib,none}` on `track`, `album`,
  and `playlist`. Default `auto` = Qobuz first, LRCLIB fallback.
- `--lyrics-fail-on-none` — abort if lyrics were requested but
  none were found. `.part` file remains on disk so a retry after
  fixing the cause resumes without re-downloading.
- `LyricsNotFoundError(APIError)` — raised by the above.
- `tagging.lyrics_source`, `tagging.lyrics_fail_on_none` config
  fields.
- Album field expansion: `url`, `popularity`, `sampleable`,
  `displayable`, `purchasable_at`, `streamable_at`,
  `ai_generated`, `description_language`, `area`, `catchline`,
  and `awards` (list of `Award` dataclass). Every field in the
  live `/album/get` response is now parsed.
- Multi-disc albums save `cover.jpg` once at the album root
  instead of one copy per `Disc N/` folder.
- `description.txt` written alongside the audio at the album root
  from `album.description`. HTML stripped, entities decoded,
  paragraph breaks preserved. Idempotent — skipped if the file
  already exists so user edits survive a redownload.
- `kabooz info --full` on albums shows description (HTML
  normalized to plain), awards (name · publication · date), URL,
  popularity, and purchasable/streamable dates. Default view gains
  three compact additions: catchline under the title when present,
  an `★ N awards` badge when awards exist, and an `AI` marker when
  `ai_generated` is true. Track and artist info ignore --full —
  those types have no extended fields.
- `{date}` naming placeholder renders the full
  `release_date_original` (e.g. `2016-03-18`). `{year}` stays at
  `YYYY` for backward compatibility.
- Config file is chmod'd to 0600 after write. The file carries
  `app_secret`; `OSError` is swallowed so Termux paths that reject
  mode changes don't fail login over a permission bit the parent
  directory already gates.

### Fixed

- `auth/bundle.py`: timezone comparison is now case-insensitive, and
  the derivation iterates over every seed, returning the first
  candidate Qobuz accepts. The previous implementation stopped at the
  London seed, whose derived secret Qobuz rejects with "Invalid
  Request Signature parameter (request_sig)".
- `download_album`: `on_track_done` fires per track instead of once
  at album end. The previous placement raised `UnboundLocalError`
  when every track failed.

- Qobuz lyrics parser: content type is in `original.type`, lines
  are in `original.lines`. The pre-fix parser looked for the type
  name as a *key* (`original.get("lsync")`) — every call returned
  found=False and — because `--lyrics-source auto` falls back to
  LRCLIB — silently produced LRCLIB output. Only surfaced when
  `--lyrics-source qobuz` was exercised in isolation.
- `--lyrics-source` and `--lyrics-fail-on-none` silently no-op'd
  when `tagging.fetch_lyrics=false` (default). Now rejected with
  a `ConfigError` naming the flag and the config field to fix.
  Same for contradictions (`--lyrics-source none` +
  `--lyrics-fail-on-none`, `--lyrics-source` + `--no-lyrics`).
- `album` and `playlist` rejected `--lyrics-source` /
  `--lyrics-fail-on-none` with "No such option". Flags are now
  present on all three download commands and their session-config
  mutations are consistent.
- Chunked download layout depended on `-x N` (concurrency).
  Changing `-x` between runs (e.g. SIGINT with `-x 3`, resume
  with `-x 2`) treated old chunk files as partial data for a
  different layout and appended bytes at wrong offsets — silent
  corruption that passed FLAC framing. Layout is now
  `chunk_size_mb`-based (`_plan_chunks(total, chunk_size_bytes)`);
  `-x` is pure concurrency control. A `.part.meta` JSON sidecar
  records `{chunk_size_bytes, total}` and detects/clears stale
  chunks when `chunk_size_mb` changes between runs.
- Ctrl+C on `-x 3` required three signals. `with
  ThreadPoolExecutor() as pool:` blocks in `__exit__` on
  `shutdown(wait=True)` while workers finish their in-flight HTTP
  read — up to `read_timeout` per worker. Fixed with a shared
  `threading.Event`: workers check it at every `iter_bytes`
  yield; the main thread sets it on `BaseException` and calls
  `pool.shutdown(wait=False, cancel_futures=True)`. One SIGINT
  ends the process in ~1s.
- `DATE` / `TDRC` tags truncated `release_date_original` to `YYYY`
  (`1965-12-03` → `1965`). Full date now written; both Vorbis
  `DATE` and ID3v2.4 `TDRC` accept `YYYY-MM-DD`.
- Sampling-rate unit mismatch in folder names: `/album/get`
  returns kHz (`96`) while `/track/getFileUrl` returns Hz
  (`96000`). Hi-res folders were `[FLAC 24bit 96000kHz]` instead
  of `[FLAC 24bit 96kHz]` depending on which source won.
  Normalized in `quality_tag`: values above 1000 are Hz and
  divided by 1000.

### Internal

- Ported from `tools/qobuz_stream_test.py` with typed signatures:
  `kabooz/download/crypto.py` (HKDF, AES-CBC unwrap, AES-128-CTR
  with WebCrypto `length:64` counter semantics),
  `kabooz/download/segments.py` (pipelined download → decrypt →
  assemble), `kabooz/models/stream_v2.py` (`StreamV2Manifest`).
- `kabooz/client.py`: `start_session`, `get_file_url_v2`,
  `refresh_credentials`. Signed v2 endpoints use
  `request_ts`/`request_sig` in the query string — the server
  validates timestamp presence before reading the form body.
- `kabooz/session/streaming.py`: `resolve_stream_v2` caches session
  state on disk, fingerprinted by `app_secret`, retrying once with a
  fresh session on `InvalidCredentialsError`. The retry refreshes the
  session only — app credentials are untouched.
- New tests: `tests/test_crypto.py` (crypto KATs including the
  non-NIST CTR-64 overflow case), `tests/test_stream_v2_dispatch.py`
  (v2 never touches legacy URL resolver; legacy never touches v2
  helper), additions to `tests/test_session_streaming.py` (session
  cache miss / hit / stale retry) and `tests/test_session_downloads.py`
  (per-track isolation, per-track `on_track_done`).
- `tests/test_lyrics_qobuz.py` (7): parser tests against the live
  response shape, including a regression guard that a document
  with `original.lsync` as a key returns found=False.
- `tests/test_lyrics_dispatch.py` (6): provider-selection
  dispatch per `source` value.
- `tests/test_chunked_live.py` (3): `@live`, subprocess-based —
  SIGINT requires a real process. Verifies PCM-equality across
  `-x` values, SIGINT responsiveness, resume across `-x` change.
- Three `@live` lyrics tests appended to
  `tests/test_stream_v2_live.py`.
- `tests/test_chunked_download.py`: three `_plan_chunks` tests
  updated to the new `(total, chunk_size_bytes)` signature; three
  more added covering truncated last chunk, chunk_size > total,
  min chunk size, zero total.
- `tests/test_tagger.py`: two assertions updated from `2001` to
  `2001-03-07` — the full release date is now written.

## 0.2.0

### Breaking changes

- **`-j` / `--workers` removed.** Documented as a concurrency control
  but was silently a no-op in every download command since v0.1.0.
  Passing `-j` now errors with "no such option". Use `-x N` /
  `--connections N` for byte-range parallelism within one file, or
  `download.connections_per_track` in config.
- **Synced lyrics moved to `LYRICS` (FLAC) / `USLT` (MP3).** Most
  players read those tags; `SYNCEDLYRICS` / `SYLT` were largely
  ignored by players in practice. To restore v0.1.0 behaviour, set
  `tagging.flac_synced_lyrics = "synced"` and/or
  `tagging.mp3_sylt = "synced"` in config.
- **Cover art embed and sidecar swapped.** Embedded art is now
  600x600 (~150 KB) instead of up to 3+ MB. `cover.jpg` now holds
  the full-resolution image. Configurable via
  `tagging.embed_cover_size` / `tagging.sidecar_cover_size`.

### Added

- `kabooz url <id>` — resolve a track to its CDN stream URL.
  `--json` for JSON output, `--field NAME[,NAME...]` for selected
  fields, `--report` to opt in to Qobuz reporting. Off by default
  so `kabooz url | xargs curl` in scripts does not create false
  play events in Qobuz analytics.
- Ranged download: `--start`, `--end`, `--disc` on `album`,
  `playlist`, and `artist`. 1-based inclusive indices. See
  `kabooz album --help`.
- Chunked (byte-range parallel) downloads: `-x N` on all download
  commands, or `download.connections_per_track` in config. Parallel
  chunks within one file (aria2c / yt-dlp semantics), not parallel
  files. Falls back to single-connection if the server does not
  support HTTP Range.
- Rate limiting: `download.rate_limit_kbps` (kilobits/sec,
  0 = unlimited). 8000 kbps = 1 MB/s = 8 Mbps.
- `{track_all}` template placeholder — continuous track number
  across all discs (1..N). Useful for flat folder layouts without
  `{disc}/` on multidisc albums.
- Qobuz internal IDs in tags: `QOBUZ_TRACK_ID`, `QOBUZ_ALBUM_ID`,
  `QOBUZ_ARTIST_ID` on both FLAC and MP3. `UPC` written to MP3
  (FLAC already had it). Not added to the QOBUZ_* namespace — UPC
  is a product barcode, not a Qobuz identifier.
- Optional FLAC MD5 fix: `download.fix_flac_md5` (default off).
  Recomputes the STREAMINFO MD5 after tagging by decoding audio
  and hashing the PCM stream. Requires `flac >= 1.4.0`.
- Configurable cover art size tiers: `tagging.embed_cover_size`,
  `tagging.sidecar_cover_size`. Values: thumbnail | small | large
  | original.
- Per-tag lyrics control. Six independent fields:
  `tagging.flac_lyrics`, `tagging.flac_unsynced_lyrics`,
  `tagging.flac_synced_lyrics`, `tagging.mp3_uslt`,
  `tagging.mp3_txxx_unsynced`, `tagging.mp3_sylt`.
  Values: synced | plain | best | none.
- `tagging.save_lrc_file` — write a .lrc sidecar alongside each
  audio file when synced lyrics are available.

### Fixed

- `download.max_retries` was silently ignored. The field existed in
  `DownloadConfig` and `validate_config` but `load_config` never
  read it from the TOML file — every download used the hardcoded
  default of 2. Now respected.
- `{disc}` template segment no longer creates a pointless `Disc 1/`
  folder for monodisc albums. The segment is dropped entirely when
  `media_count <= 1`.
- Classical track titles no longer duplicate the work prefix
  ("Symphony No. 6 in A Minor - Mahler: Symphony No. 6 in A
  Minor: ..." now correctly rendered once).
- MusicBrainz User-Agent corrected; WAF-rejected requests no
  longer fail silently.
- MusicBrainz total-failure now surfaces a warning instead of
  remaining silent outside --dev mode.
- TUI crash on classical albums ('TrackSummary' object has no
  attribute 'performer').
- TUI search was broken (called `.get()` on a dataclass).
- Invalid Request Signature errors now raise a specific
  `SignatureError` with an actionable message.

### Internal

- `kabooz/session.py` (1,500 lines) split into 10 focused mixin
  modules under `kabooz/session/`. Public API unchanged.
- `kabooz/cli.py` (1,000 lines) split into 12 focused modules
  under `kabooz/cli/`. Public API unchanged.
- `pytest` integration test marker added. Opt in with
  `pytest -m integration`. Default `pytest` stays fast and hermetic.
- Lazy imports for tagger, musicbrainz, lyrics; lazy LocalStore
  construction. Small startup win for commands that do not touch
  the tagging pipeline or local database.
- CI publishes to PyPI and creates a GitHub release on tag push.
