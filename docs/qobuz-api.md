# Qobuz API — reference

**Status:** living document. Reflects observation plus limited live
testing.
**Last meaningful update:** 2026-12-03 (new streaming API decrypted
end-to-end; PCM-identical to legacy for a full track).
**Companion documents:** `tools/qobuz_stream_test.py` (working
reference implementation of the new streaming path — the most
valuable artifact from this investigation for future maintenance).

> **Not official Qobuz documentation.** Kabooz is not affiliated with
> Qobuz. This file is the result of observation of one user's
> authenticated traffic and cross-reference with the client-side
> JavaScript bundle served by `play.qobuz.com`. Qobuz changes the API
> without notice; treat all dates here as the boundary of reliability.

---

## 1. Shape of the API

Two generations coexist on the same host (`https://www.qobuz.com`),
distinguished by the response shape of the stream-resolution step:

| Generation | Resolve endpoint | Response |
|---|---|---|
| Legacy (pre-2026) | `track/getFileUrl` | single `url` string |
| New (2026-) | `file/url` | manifest with `url_template`, `n_segments`, `key`, `key_id`, `blob`, `restrictions[]` |

Both share:

- Base path: `/api.json/0.2/`
- Auth parameters: `app_id` (every request) + `user_auth_token`
  (every authenticated request)
- Signature: MD5 over a canonical string + `app_secret`
- Catalog and library endpoints — identical between generations;
  only streaming differs.

---

## 2. Authentication

### 2.1 Credentials

| Name | Where | Lifetime |
|---|---|---|
| `app_id` | Query parameter, **every** request | Static, per-client |
| `app_secret` | Never transmitted; used client-side to compute `request_sig` | Static, per-client |
| `user_auth_token` | Returned by `user/login`; query parameter on every authenticated request | Weeks; expires on inactivity |
| `session_id` | Returned by `session/start`; **`X-Session-Id` header** on `/file/url` | ~1 hour (`expires_at`) |

`app_id` / `app_secret` identify the *client*, not the user. Not
publicly documented by Qobuz. Obtained at login time via
`kabooz login --app-id --app-secret`; stored in
`~/.config/kabooz/config.toml`.

### 2.2 `POST /user/login`

- Request: urlencoded body. **Legacy clients send `email`, `password`,
  `app_id` directly.** Newer web player sends a single `extra` field
  that is a client-side encrypted blob (⚠ scheme unverified; likely
  AES-GCM with a key derived from bundle constants).
- Response: `{ user: {...}, user_auth_token: "..." }`. `user` includes
  `credential` (tier, hire flags), `store_features` (download /
  streaming entitlements), `subscription`, full profile.
- Unsigned.

### 2.3 `POST /session/start` — NEW

Signed over body. Required before `file/url`.

- Query: `app_id`, `user_auth_token`
- Body (urlencoded): `profile`, `request_ts`, `request_sig`
- `profile` accepted values: **`qbz-1` only.** Other values →
  `400 Invalid argument: profile (accepted values are qbz-1)`
- `isQueryStringInSignature: true` per bundle.
- Canonical: `sessionstartprofileqbz-1<request_ts>`
- Response: `{ session_id, profile, infos, expires_at }`. `expires_at`
  is a Unix timestamp, ~1 hour ahead.

### 2.4 `POST /qws/createToken` — NEW, optional

**Not required for `file/url` or segment fetch.** Confirmed
empirically: 401 on this endpoint does not prevent downstream
playback.

- Request: urlencoded body. The `jwt` parameter is the literal string
  `jwt_qws` — a **service identifier**, not a credential. Confirmed
  from the bundle: `t.paramsMapper = e => ({jwt: e.tokenTypes})` with
  the call site `createQWSToken({tokenTypes: ["jwt_qws"]})`.
- Response: `{ jwt_qws: { exp, jwt, endpoint } }`. `jwt` is a JWT for
  the streaming control channel; `endpoint` is its `wss://` URL.
- Not required for `/file/url` or segment fetch. Confirmed
  empirically: a 401 on this endpoint does not prevent downstream
  playback.

### 2.5 Credential derivation from the web bundle

`app_id` and `app_secret` are not documented by Qobuz. They are
extracted from the web player's JavaScript bundle by following the
algorithm in the community tool `QobuzDL/Qobuz-AppID-Secret-Tool`:

1. Fetch the login page, find the current bundle URL, download it.
2. Extract `appId` from the literal `production:{api:{appId:"<digits>"...}`.
3. Extract every seed/info/extras triple from the bundle's timezone
   table:
   - `seed`: `[a-z]\.initialSeed\("(\w+=)",window\.utimezone\.(\w+)\)`
   - `info` and `extras`: `name:"\w+/(TZ)",info:"(\w+=)",extras:"(\w+=)"`
4. For each timezone, concatenate `seed + info + extras`,
   base64-decode, strip the last 44 bytes. The result is a candidate
   `app_secret`.
5. Validate by computing a signed `/track/getFileUrl` request for
   `track_id=1, format_id=27` with each candidate as the secret. The
   one whose response is **not** HTTP 400 is the working secret.

The `appSecret` literal visible in the bundle's `production` config is
**not** the working secret — it is a decoy. The reference tool ignores
it; the working secret is reconstructed only via the
seed+info+extras derivation. A naive regex on `appSecret:"..."` will
return the wrong value.

---

## 3. Signature

```
canonical   = <leaf> + <sorted-kv> + <request_ts>
request_sig = md5(canonical + app_secret)
```

- `<leaf>` = endpoint path with `/` removed, case preserved.
  `/api.json/0.2/file/url` → `fileurl`
  `/api.json/0.2/track/getFileUrl` → `trackgetFileUrl`
  `/api.json/0.2/session/start` → `sessionstart`
  `/api.json/0.2/user/tracking` → `usertracking`
- `<sorted-kv>` = signature-relevant params, sorted alphabetically by
  key, concatenated as `key1value1key2value2…`.
  **Excluded:** `request_ts`, `request_sig`, `app_id`,
  `user_auth_token`, `session_id`.
- `<request_ts>` = Unix timestamp appended after `<sorted-kv>`.

### 3.1 Signed endpoints

| Endpoint | Signed | Channel |
|---|---|---|
| `user/login` | — | — |
| `session/start` | **✔** | body |
| `file/url` | **✔** | query |
| `track/getFileUrl` (legacy) | **✔** | query |
| `user/tracking` | **✔** | query |
| everything else | — | — |

Confirmed empirically: `sessionstart` and `fileurl` leaves, sorted-kv
form, and md5-with-secret all match server expectations.

### 3.2 Parameter placement

| Field | Query | Body | Header | Signed |
|---|---|---|---|---|
| `app_id` | ✔ | | | ✗ |
| `user_auth_token` | ✔ | | | ✗ |
| `request_ts` | ✔ (`file/url`) | ✔ (`session/start`) | | ✔ |
| `request_sig` | ✔ (`file/url`) | ✔ (`session/start`) | | ✗ |
| `profile` | | ✔ (`session/start`) | | ✔ |
| `track_id`, `format_id`, `intent` | ✔ (`file/url`) | | | ✔ |
| `session_id` | ✗ | ✗ | ✔ `X-Session-Id` | ✗ |

**`session_id` as a query parameter → `Invalid Request Signature
parameter (request_sig)`.** Confirmed empirically. The header is
mandatory; the query placement breaks the signature because the
server includes it in its canonical string.

---

## 4. Catalog and library (shared, unsigned)

Base prefix `/api.json/0.2/` omitted. All `GET` unless noted.

| Method | Path | Query | Notes |
|---|---|---|---|
| GET | `album/get` | `album_id`, `offset`, `limit`, `extra=track_ids,albumsFromSameArtist` | `extra` is a comma-list |
| GET | `album/suggest` | `album_id` | Algorithmic similar albums |
| GET | `album/story` | `album_id`, `offset`, `limit` | Editorial; often empty |
| POST | `track/getList` | JSON `{ tracks_id: [int] }` | Batch track fetch |
| POST | `meta/getList` | JSON `{ tracks_id, albums_id, artists_id, playlists_id, labels_id, awards_id }` | Heterogeneous batch resolver |
| GET | `genre/list` | — | Top-level genres |
| GET | `playlist/getTags` | — | Tag vocabulary |
| GET | `user/lastUpdate` | — | Polled for sync |
| GET | `favorite/getUserFavoriteIds` | — | IDs grouped by type |
| GET | `favorite/getUserFavorites` | `type` (`tracks`\|`albums`\|`artists`\|`labels`\|`awards`), `offset`, `limit` | One call per type |
| GET | `purchase/getUserPurchasesIds` | — | — |
| GET | `purchase/getUserPurchases` | `type` (`albums`\|`tracks`), `offset`, `limit` | — |
| GET | `playlist/getUserPlaylists` | `offset`, `limit` | — |

None signed, none require a session — only `app_id` +
`user_auth_token`.

---

## 5. Legacy stream resolution — `track/getFileUrl`

Used by Kabooz today. Still live (2026-12-01).

### 5.1 Request

```
GET /api.json/0.2/track/getFileUrl
  ?app_id=<app_id>
  &user_auth_token=<token>
  &track_id=<int>
  &format_id=<int>
  &intent=stream
  &request_ts=<unix_ts>
  &request_sig=<md5_hex>
```

Signed over: `trackgetFileUrlformat_id<int>intent<str>track_id<int><request_ts>`.

### 5.2 Format IDs

⚠ inferred from community; not formally documented:

| `format_id` | Format |
|---|---|
| 5 | MP3 320 |
| 6 | FLAC 16 / 44.1 |
| 7 | FLAC 24 / 96 |
| 27 | FLAC 24 / 192 (some clients) |

If requested format is unavailable, the server silently downgrades
without announcing it in the response.

### 5.3 Response

```jsonc
{
  "url": "https://.../track.flac?etsp=<unix_ts>&...",
  "format_id": <int>,
  "mime_type": "audio/flac",
  "sampling_rate": <int>,
  "bits_depth": <int>,
  "track_id": <int>,
  "duration": <float>
}
```

Single URL, valid ~24 h via `etsp`.

---

## 6. New stream resolution — `file/url`

### 6.1 Request

```
GET /api.json/0.2/file/url
  ?app_id=<app_id>
  &user_auth_token=<token>
  &track_id=<int>
  &format_id=<int>
  &intent=stream
  &request_ts=<unix_ts>
  &request_sig=<md5_hex>
X-Session-Id: <session_id from session/start>
```

### 6.2 Response — observed 2026-12-01

```jsonc
{
  "file_type": "full",
  "track_id": 424049381,
  "format_id": 6,                      // requested 7, downgraded
  "audio_file_id": 372316710,
  "sampling_rate": 44100,
  "bits_depth": 16,
  "n_channels": 2,
  "duration": 692.97,
  "n_samples": 30560124,
  "mime_type": "audio/mp4; codecs=\"flac\"",
  "url_template": "https://streaming-qobuz-sec.akamaized.net/file?uid=…&eid=…&fmt=6&fid=…&profile=sec-1&s=$SEGMENT$&app_id=…&cid=…&etsp=…&hmac=…",
  "n_segments": 70,
  "key_id": "78a023db-0ba3-dcec-f11c-0bc3888850b6",
  "key": "qbz-1.<b64url 32B>.<b64url 16B>",
  "restrictions": [{ "code": "FormatRestrictedByFormatAvailability" }],
  "blob": "100001.3-<b64url>.<b64url>"
}
```

### 6.3 Segment expansion

Placeholder **`$SEGMENT$`** (literal). For `i` in `0 .. n_segments-1`:

```
segment_url = url_template.replace("$SEGMENT$", str(i))
```

`etsp` and `hmac` are **identical across all segments** — one
manifest produces 70 valid URLs. The CDN validates the URL as a
whole, not the segment index against the HMAC.

### 6.4 `key` / `key_id` / `blob`

- `key` format: `qbz-1.<b64url 32B>.<b64url 16B>`. This is an
  **AES-CBC-wrapped AES-128-CTR key**. The 32-byte middle section is
  16 bytes ciphertext + 16 bytes PKCS#7 padding; the trailing 16-byte
  section is the AES-CBC IV. Unwrapping requires the session key
  derived from `infos` (see §6.8). **Not the media key directly** —
  the unwrapped plaintext is what decrypts frames.
- `key_id`: UUID in hyphenated form, e.g.
  `78a023db-0ba3-dcec-f11c-0bc3888850b6`. Identity only, no key
  material. Cross-checked against the init segment's embedded
  key-id on first use; a mismatch means wrong session key or stale
  manifest.
- `blob` format: `100001.3-<b64url>.<b64url>`. **Never appears in
  the decryption path** (confirmed by bundle grep: only referenced
  inside `prepareReportStreamingData` for analytics). Not needed
  for playback; safe to ignore.

### 6.5 `restrictions[]`

Present when the requested `format_id` was unavailable. Observed
codes:

| Code | Meaning |
|---|---|
| `FormatRestrictedByFormatAvailability` | Requested format downgraded to a lesser one |

Absence of `restrictions` implies the requested format was delivered.

### 6.6 Segments — AES-128-CTR encrypted fMP4

**The audio in `mdat` is AES-128-CTR encrypted.** This section was
corrected 2026-12-03 after the initial analysis wrongly concluded the
opposite — that first conclusion sampled only the init segment
(container headers, no audio) and mistook container-level entropy
for audio-level plaintext.

**Verified by:**
- `ffmpeg -f null -` on the assembled `.m4a` emits `[flac] invalid
  sync code`, `invalid frame header`, `decode_frame() failed` — FLAC
  sync markers absent from the audio bytes
- PCM hashes differ from the legacy-API FLAC at all 12 sampled
  10-second windows (0, 60, …, 660 s); the tail beyond ~655 s decodes
  to empty
- Direct AES-CTR / AES-CBC of `mdat` start with the raw manifest
  `key` bytes produces no FLAC sync — because that value is
  **wrapped**, not the media key

**This is not CENC/CMAF.** No `senc` / `saiz` / `saio` / `pssh`
boxes exist in the `moof`. Qobuz uses a custom per-frame scheme with
its own box structure. Frame-level decryption is confirmed working
end-to-end: decrypted output is PCM-identical to the legacy-API FLAC
for a full track.

The cipher is AES-128-CTR with WebCrypto's `length:64` semantics —
only the low 64 bits of the 128-bit counter block increment. This
is **not** NIST SP 800-38A CTR (which increments the full block).
Standard NIST test vectors do not apply; correctness is confirmed
by FLAC CRC-16 acceptance on decrypted frames.

### 6.7 Segment box structure

Each segment is a standard fMP4 fragment with a Qobuz-specific
`uuid` box carrying encryption metadata. Top-level boxes for a media
segment:

| Box | Role |
|---|---|
| `styp` | Standard fMP4 segment type |
| `uuid` | Qobuz per-frame metadata table |
| `moof` | Standard fMP4 movie fragment |
| `mdat` | AES-128-CTR encrypted FLAC frames |

The init segment (index 0) carries `ftyp` + a `uuid` box + `moov`.
The init `uuid` box holds the track's `key_id` (validated against
the manifest's `key_id` before any frame is decrypted), sample rate,
bit depth, channel count, total sample count, per-segment lengths,
and the plaintext `initial_data_raw` bytes.

The media-segment `uuid` box holds a per-frame table:

- Data-start offset within the block
- Counter length (bytes of the 16-byte AES-CTR counter block used)
- Frame count
- Per-frame `{length, flags, counter-bytes}`

Frames with `flags != 0` are encrypted; frames with `flags == 0` are
plaintext. Counter bytes are copied into a zeroed 16-byte block; the
remaining bytes are zero. This determines the starting CTR block for
that frame.

#### 6.7.1 UUID identifiers

Qobuz's box handlers dispatch on the `uuid` box's 16-byte identifier.
Two identifiers are known, both present as named constants in the
web-player bundle:

| Constant | Value | Used for |
|---|---|---|
| Init UUID | `c7c75df0fdd951e98fc22971e4acf8d2` | Init segment box |
| Segment UUID | `3b42129256f35f75923663b69a1f52b2` | Media segment box |

Neither matches CENC, PIFF, Widevine, PlayReady, or FairPlay
identifiers. This is Qobuz's own format.

### 6.8 Session key derivation

The media key unwrap (§6.4) requires a **session key** that is not
delivered by any endpoint — it is derived client-side from three
inputs, two of which come from the `/session/start` response:

| Input | Source |
|---|---|
| Salt | First field of `infos`, base64url-decoded |
| Info | Second field of `infos`, base64url-decoded |
| IKM  | `bytes.fromhex(app_secret)` — the app secret itself, decoded as hex |

`infos` is a string of the form `<b64url_salt>.<b64url_info>`. Derive
the session key as:
```
_sessionKey = HKDF(
    algorithm = SHA-256,
    length    = 16,          # AES-128-CBC unwrap key
    salt      = b64url(infos.split(".")[0]),
    info      = b64url(infos.split(".")[1]),
).derive(bytes.fromhex(app_secret))

This is why `app_secret` is load-bearing twice: MD5 signing (§3) and
HKDF IKM (this section). Rotating `app_secret` breaks both.

The `_sessionKey` is then used as the AES-CBC unwrap key to derive
the AES-128-CTR media key from the manifest's `key` field (§6.4).

**Critical implication:** anyone who can read `bundle.js` can extract
the current `app_id` and derive the current `app_secret` (§2.5). No
additional authentication gate exists on the decryption path — the
media key is protected only by the same secret that signs every
signed API request.

### 6.9 Frame decryption

Once the media key is derived, each encrypted frame is decrypted with
AES-128-CTR using the frame's counter bytes from the segment UUID box:
```
for each frame in segment.uuid.frames:
    if frame.flags == 0:
        output += segment.mdat[frame.start : frame.start + frame.length]
        continue
    counter = bytearray(16)
    counter[:frame.counter_len] = segment.uuid.counter_bytes[frame.i]
    output += aes_ctr_64(media_key, bytes(counter),
    segment.mdat[frame.start : frame.start + frame.length])
```

The CTR stream advances internally per 16-byte cipher block within a
single frame but resets between frames — each frame is independently
decryptable. This is what allows pipelined decryption: any segment
can be decrypted the moment it finishes downloading, without waiting
for any other segment.

**Verified.** Decryption of a full 70-segment track produced PCM
samples identical to the legacy `/track/getFileUrl` FLAC.

### 6.10 Extracting native `.flac`

Once segments are decrypted, two extraction modes exist:

| Mode | Output | Notes |
|---|---|---|
| Wrapper | `.m4a` (fMP4 with decrypted `mdat`) | Original container preserved |
| Non-wrapper | `.flac` (raw FLAC bitstream) | Init UUID's `initial_data_raw` + decrypted `mdat` payloads concatenated |

Both produce identical PCM. The non-wrapper path is leaner (no
container overhead in the output, no ffmpeg pass required).

**`ffmpeg -c:a copy` does not work** on the *wrapped* output:
FLAC-in-MP4 uses container-level framing that `-c:a copy` cannot
re-frame cleanly, silently truncating the tail. If the wrapper path
is used, extract with `ffmpeg -i in.m4a -c:a flac out.flac` (decode
+ re-encode; PCM is preserved exactly). The non-wrapper path avoids
this entirely.

### 6.11 Client download pipeline

The client downloads segments with two concurrent HTTP workers and one
concurrent decryption worker, with a bounded work queue between them.
These are rationale choices, not benchmarked optima:

- **2 downloaders.** CDN latency dominates; 2 connections saturate the
  per-edge TCP window without opening enough parallel connections to
  draw attention from CDN rate-limit heuristics.
- **1 decrypter.** AES-128-CTR over `mdat` payloads is CPU-bound but
  fast relative to HTTP round-trips. A second decrypter would idle.
- **Queue depth 3.** One segment being downloaded, one queued, one
  being decrypted — the pipeline stays full with at most 3 segments
  in flight. Peak disk usage is ~4 segments (queue + in-flight
  download + in-flight decryption + init).

Resumability is file-existence based. `seg_NNN.dec` exists → skip;
`seg_NNN.raw` exists → decrypt only; neither → download from scratch.
A `.partial` file left by an interrupted write is deleted on next run.
Assembly concatenates `.dec` files in order and is not itself
resumable — a crash during assembly reruns assembly from the
already-decrypted segments.

A future `stream-manifest` command may expose the raw `/file/url`
response as JSON. `url --stream-v2` was considered and rejected: v2
produces a `url_template` plus N encrypted segments, not a single CDN
URL, and `url`'s contract (one line, directly fetchable by
`curl`/`wget`) cannot be honestly fulfilled.

---

## 7. Reporting

### 7.1 `POST /track/reportStreamingStart`

- Body: urlencoded `{ events: "<json>" }`
- Response: `{ transUId, status }`, HTTP 201
- Schema of `events` items unverified.
- Kabooz does **not** call this by default. Opt-in via
  `kabooz url --report` so scripts do not create false play events.

### 7.2 `POST /event/reportTrackContext`

- Body: JSON `{ version, events:[{track_context_uuid, data}] }`
- Response: `{ status }`, HTTP 201
- Web-player analytics; not on the playback path.

---

## 8. Session flow (new API, observed)

```
POST /user/login
    ↓ { user, user_auth_token }

GET  /album/get, /playlist/getTags, … (unsigned)

POST /session/start (signed body)
    ↓ { session_id, expires_at }

GET  /file/url (signed query, X-Session-Id header)
    ↓ manifest

[for each segment 0..n-1]
GET  https://streaming-qobuz-sec.akamaized.net/file?…&s=$SEGMENT$…
    ↓ fMP4 fragment

POST /track/reportStreamingStart   (optional)
```

`qws/createToken` is called by the web player at bootstrap but is
**not required** for playback.

---

## 9. Open questions

- Accepted `profile` values beyond `qbz-1`. Word suggests client tier;
  higher tiers may accept others.
- Whether `file_type` can be `"preview"` (never observed).
- Whether legacy `track/getFileUrl` will be retired.
- Full list of `restrictions[].code` values.
- `events` JSON schema for `reportStreamingStart`.
- Cross-track validity of the init-box parser's
  `channels_count = read1-skip2` (verified only on stereo tracks;
  mono or multi-channel untested).
- Whether `format_id` 27 (192/24) uses the same scheme when the
  account supports it.
- Rate-limiting behaviour of concurrent segment fetch against the
  CDN (worker count, per-token limits).

---

## 10. Version history

| Date | Change |
|---|---|
| 2026-12-01 | New streaming API exercised end-to-end; `$SEGMENT$` placeholder, `X-Session-Id` header, `qbz-1` profile confirmed. Document created. |
| 2026-12-03 | **Correction:** §6.6 previously claimed segments are "plain fMP4, not encrypted". Wrong. Rewrote §6.4, §6.6, §6.7; added §6.8 (session-key derivation), §6.9 (frame decryption), §6.10 (extraction). Decryption is AES-128-CTR with WebCrypto length:64 counter semantics. Verified PCM-identical to legacy for a full track. Also resolved §9 open questions for `jwt` and `blob`. |
