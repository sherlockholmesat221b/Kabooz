# kabooz/config.py
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

from .exceptions import ConfigError

import tomli_w

_CONFIG_DIR   = Path.home() / ".config" / "qobuz"
_CONFIG_PATH  = _CONFIG_DIR / "config.toml"
_SESSION_PATH = _CONFIG_DIR / "session.json"

# ── Sub-configs ────────────────────────────────────────────────────────────

@dataclass
class CredentialsConfig:
    app_id:     str = ""
    app_secret: str = ""
    pool:       str = ""
    session_cache_path: str = ""   # "" → default under _CONFIG_DIR


@dataclass
class DownloadConfig:
    output_dir:          str   = "."
    quality:             str   = "hi_res"
    max_workers:         int   = 1
    max_retries:         int   = 2
    connections_per_track: int = 1
    chunk_size_mb:         int = 10
    rate_limit_kbps:       int = 0
    fix_flac_md5:        bool  = False
    external_downloader: str   = ""
    read_timeout:        float = 300.0
    connect_timeout:     float = 10.0
    use_stream_v2:       bool  = False


@dataclass
class TaggingConfig:
    enabled:         bool = True
    embed_cover:     bool = True
    save_cover_file: bool = False
    fetch_lyrics:    bool = False

    # Per-tag lyric mapping. Each field controls one output tag.
    # Values: "synced" | "plain" | "best" | "none".
    # See docs/configuration.md for semantics and empirical notes.
    flac_lyrics:          str = "best"
    flac_unsynced_lyrics: str = "none"
    flac_synced_lyrics:   str = "none"
    mp3_uslt:             str = "best"
    mp3_txxx_unsynced:    str = "none"
    mp3_sylt:             str = "none"   # only "synced" or "none"

    # Source selection for lyrics. "auto" tries Qobuz first, then
    # LRCLIB. "qobuz" / "lrclib" pin one provider (no fallback).
    # "none" disables fetching entirely; overrides fetch_lyrics=True.
    lyrics_source: str = "auto"

    # Fail the track if lyrics were requested but no source returned
    # any. For album/playlist downloads the whole run aborts on the
    # first track that fails, matching "all or nothing" semantics.
    lyrics_fail_on_none: bool = False

    # Write <audio_stem>.lrc alongside each audio file when synced
    # lyrics are available.
    save_lrc_file:   bool = False

    # Cover art size tiers. Values match Qobuz's CDN:
    #   "thumbnail" — 50px
    #   "small"     — 230px
    #   "large"     — 600px
    #   "original"  — _org.jpg (unresized)
    embed_cover_size:   str = "large"
    sidecar_cover_size: str = "original"

@dataclass
class NamingConfig:
    album:       str = "{albumartist}/{album} [{quality}] [{year}]/{track:02d}. {title}"
    single:      str = "{artist} - {title}"
    ep:          str = "{albumartist}/{album} [{quality}] [{year}]/{track:02d}. {title}"
    compilation: str = "{album} [{quality}] [{year}]/{track:02d}. {title}"
    playlist:    str = "{playlist} [{quality}]/{index:02d}. {title}"
    # Used by `qobuz artist` — the artist folder itself is injected by the
    # session layer, so this template must NOT start with {albumartist}.
    artist:      str = "{album} [{quality}] [{year}]/{track:02d}. {title}"


@dataclass
class MusicBrainzConfig:
    enabled: bool = False


@dataclass
class LocalDataConfig:
    """
    Configuration for the local user data store.

    The store works in ALL authentication modes, including token pool
    mode where writes to the Qobuz API are disabled. Pool users can
    maintain their own local favorites and playlists here.

    Fields:
        data_dir:            Root directory for the SQLite database,
                             local playlist TOML files, and exports.
        track_history:       Log every download to the history table.
        auto_sync_favorites: On login (personal session only), pull
                             all Qobuz favorites into the local store.
                             Pool mode ignores this setting.
        playlists_subdir:    Subdirectory under data_dir for playlist
                             TOML files. Relative paths are resolved
                             against data_dir.
    """
    data_dir:            str  = str(Path.home() / ".local" / "share" / "qobuz")
    track_history:       bool = True
    auto_sync_favorites: bool = False
    playlists_subdir:    str  = "playlists"

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir).expanduser() / "library.db"

    @property
    def playlists_dir(self) -> Path:
        sub = Path(self.playlists_subdir)
        if sub.is_absolute():
            return sub
        return Path(self.data_dir).expanduser() / sub

    @property
    def exports_dir(self) -> Path:
        return Path(self.data_dir).expanduser() / "exports"


@dataclass
class QobuzConfig:
    credentials:  CredentialsConfig  = field(default_factory=CredentialsConfig)
    download:     DownloadConfig     = field(default_factory=DownloadConfig)
    tagging:      TaggingConfig      = field(default_factory=TaggingConfig)
    naming:       NamingConfig       = field(default_factory=NamingConfig)
    musicbrainz:  MusicBrainzConfig  = field(default_factory=MusicBrainzConfig)
    local_data:   LocalDataConfig    = field(default_factory=LocalDataConfig)


# ── Read / write ───────────────────────────────────────────────────────────
_VALID_QUALITIES = {"mp3_320", "flac_16", "flac_24_96", "hi_res"}


def validate_config(cfg: QobuzConfig) -> None:
    """
    Raise ConfigError with a clear message on the first invalid value found.
    """
    d = cfg.download
    t = cfg.tagging
    n = cfg.naming
    ld = cfg.local_data

    if d.quality.lower() not in _VALID_QUALITIES:
        raise ConfigError(
            f"download.quality={d.quality!r} is invalid. "
            f"Valid values: {', '.join(sorted(_VALID_QUALITIES))}"
        )
    if d.max_workers < 1:
        raise ConfigError(f"download.max_workers={d.max_workers} must be >= 1.")
    if not (0 <= d.max_retries <= 10):
        raise ConfigError(f"download.max_retries={d.max_retries} must be between 0 and 10.")
    if not (1 <= d.connections_per_track <= 16):
        raise ConfigError(
            f"download.connections_per_track={d.connections_per_track} must be 1-16."
        )
    if not (1 <= d.chunk_size_mb <= 100):
        raise ConfigError(
            f"download.chunk_size_mb={d.chunk_size_mb} must be 1-100."
        )
    if not (0 <= d.rate_limit_kbps <= 100000):
        raise ConfigError(
            f"download.rate_limit_kbps={d.rate_limit_kbps} must be 0-100000."
        )
    if not isinstance(d.fix_flac_md5, bool):
        raise ConfigError("download.fix_flac_md5 must be true or false.")
    if not isinstance(d.use_stream_v2, bool):
        raise ConfigError("download.use_stream_v2 must be true or false.")
    if d.read_timeout <= 0:
        raise ConfigError(f"download.read_timeout={d.read_timeout} must be > 0.")
    if d.connect_timeout <= 0:
        raise ConfigError(f"download.connect_timeout={d.connect_timeout} must be > 0.")

    for attr in ("enabled", "embed_cover", "save_cover_file", "fetch_lyrics"):
        if not isinstance(getattr(t, attr), bool):
            raise ConfigError(f"tagging.{attr} must be true or false.")

    _LYRIC_MODES = {"synced", "plain", "best", "none"}
    _SYLT_MODES  = {"synced", "none"}

    for attr in (
        "flac_lyrics", "flac_unsynced_lyrics", "flac_synced_lyrics",
        "mp3_uslt", "mp3_txxx_unsynced",
    ):
        val = getattr(t, attr)
        if val not in _LYRIC_MODES:
            raise ConfigError(
                f"tagging.{attr}={val!r} is invalid. "
                f"Valid: {', '.join(sorted(_LYRIC_MODES))}"
            )
    if t.mp3_sylt not in _SYLT_MODES:
        raise ConfigError(
            f"tagging.mp3_sylt={t.mp3_sylt!r} is invalid. "
            f"Valid: {', '.join(sorted(_SYLT_MODES))} — SYLT is a "
            f"binary synced frame and cannot carry plain text."
        )

    _LYRIC_SOURCES = {"auto", "qobuz", "lrclib", "none"}
    if t.lyrics_source not in _LYRIC_SOURCES:
        raise ConfigError(
            f"tagging.lyrics_source={t.lyrics_source!r} is invalid. "
            f"Valid: {', '.join(sorted(_LYRIC_SOURCES))}"
        )
    if not isinstance(t.lyrics_fail_on_none, bool):
        raise ConfigError("tagging.lyrics_fail_on_none must be true or false.")

    if not isinstance(t.save_lrc_file, bool):
        raise ConfigError("tagging.save_lrc_file must be true or false.")

    _COVER_SIZES = {"thumbnail", "small", "large", "original"}
    for attr in ("embed_cover_size", "sidecar_cover_size"):
        val = getattr(t, attr)
        if val not in _COVER_SIZES:
            raise ConfigError(
                f"tagging.{attr}={val!r} is invalid. "
                f"Valid: {', '.join(sorted(_COVER_SIZES))}"
            )

    for attr in ("track_history", "auto_sync_favorites"):
        if not isinstance(getattr(ld, attr), bool):
            raise ConfigError(f"local_data.{attr} must be true or false.")

    _KNOWN_PLACEHOLDERS = {
        "title", "raw_title", "work", "version",
        "artist", "track", "track_all", "disc", "isrc",
        "bit_depth", "sampling_rate", "quality",
        "album", "raw_album", "albumartist", "year", "date",
        "label", "genre", "upc",
        "playlist", "index",
    }

    for tmpl_name, tmpl in {
        "naming.album":       n.album,
        "naming.single":      n.single,
        "naming.ep":          n.ep,
        "naming.compilation": n.compilation,
        "naming.playlist":    n.playlist,
        "naming.artist":      n.artist,
    }.items():
        import string
        used = {
            f.split(":")[0]
            for _, f, _, _ in string.Formatter().parse(tmpl)
            if f is not None
        }
        unknown = used - _KNOWN_PLACEHOLDERS
        if unknown:
            raise ConfigError(
                f"{tmpl_name} uses unknown placeholder(s): "
                f"{', '.join(f'{{{u}}}' for u in sorted(unknown))}"
            )


def load_config(path: Path = _CONFIG_PATH) -> QobuzConfig:
    """
    Read the TOML config file and return a QobuzConfig.
    Missing keys fall back to dataclass defaults.

    Environment variables override config file values for credentials:
        QOBUZ_APP_ID, QOBUZ_APP_SECRET
    """
    cfg = QobuzConfig()

    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)

        c = raw.get("credentials", {})
        cfg.credentials = CredentialsConfig(
            app_id     = c.get("app_id",     cfg.credentials.app_id),
            app_secret = c.get("app_secret", cfg.credentials.app_secret),
            pool       = c.get("pool",       cfg.credentials.pool),
            session_cache_path = c.get(
                "session_cache_path", cfg.credentials.session_cache_path,
            ),
        )

        d = raw.get("download", {})

        cfg.download = DownloadConfig(
            output_dir          = d.get("output_dir",          cfg.download.output_dir),
            quality             = d.get("quality",             cfg.download.quality),
            max_workers         = d.get("max_workers",         cfg.download.max_workers),
            max_retries         = d.get("max_retries",         cfg.download.max_retries),
            connections_per_track = d.get("connections_per_track", cfg.download.connections_per_track),
            chunk_size_mb       = d.get("chunk_size_mb",       cfg.download.chunk_size_mb),
            rate_limit_kbps     = d.get("rate_limit_kbps",     cfg.download.rate_limit_kbps),
            fix_flac_md5        = d.get("fix_flac_md5",        cfg.download.fix_flac_md5),
            external_downloader = d.get("external_downloader", cfg.download.external_downloader),
            read_timeout        = d.get("read_timeout",        cfg.download.read_timeout),
            connect_timeout     = d.get("connect_timeout",     cfg.download.connect_timeout),
            use_stream_v2       = d.get("use_stream_v2",       cfg.download.use_stream_v2),
        )

        t = raw.get("tagging", {})
        cfg.tagging = TaggingConfig(
            enabled              = t.get("enabled",              cfg.tagging.enabled),
            embed_cover          = t.get("embed_cover",          cfg.tagging.embed_cover),
            save_cover_file      = t.get("save_cover_file",      cfg.tagging.save_cover_file),
            flac_lyrics          = t.get("flac_lyrics",          cfg.tagging.flac_lyrics),
            flac_unsynced_lyrics = t.get("flac_unsynced_lyrics", cfg.tagging.flac_unsynced_lyrics),
            flac_synced_lyrics   = t.get("flac_synced_lyrics",   cfg.tagging.flac_synced_lyrics),
            mp3_uslt             = t.get("mp3_uslt",             cfg.tagging.mp3_uslt),
            mp3_txxx_unsynced    = t.get("mp3_txxx_unsynced",    cfg.tagging.mp3_txxx_unsynced),
            mp3_sylt             = t.get("mp3_sylt",             cfg.tagging.mp3_sylt),
            fetch_lyrics         = t.get("fetch_lyrics",         cfg.tagging.fetch_lyrics),
            lyrics_source        = t.get("lyrics_source",        cfg.tagging.lyrics_source),
            lyrics_fail_on_none  = t.get("lyrics_fail_on_none",  cfg.tagging.lyrics_fail_on_none),
            save_lrc_file        = t.get("save_lrc_file",        cfg.tagging.save_lrc_file),
            embed_cover_size     = t.get("embed_cover_size",     cfg.tagging.embed_cover_size),
            sidecar_cover_size   = t.get("sidecar_cover_size",   cfg.tagging.sidecar_cover_size),
        )

        n = raw.get("naming", {})
        cfg.naming = NamingConfig(
            album       = n.get("album",       cfg.naming.album),
            single      = n.get("single",      cfg.naming.single),
            ep          = n.get("ep",          cfg.naming.ep),
            compilation = n.get("compilation", cfg.naming.compilation),
            playlist    = n.get("playlist",    cfg.naming.playlist),
            artist      = n.get("artist",      cfg.naming.artist),
        )

        m = raw.get("musicbrainz", {})
        cfg.musicbrainz = MusicBrainzConfig(
            enabled = m.get("enabled", cfg.musicbrainz.enabled),
        )

        ld = raw.get("local_data", {})
        cfg.local_data = LocalDataConfig(
            data_dir            = ld.get("data_dir",            cfg.local_data.data_dir),
            track_history       = ld.get("track_history",       cfg.local_data.track_history),
            auto_sync_favorites = ld.get("auto_sync_favorites", cfg.local_data.auto_sync_favorites),
            playlists_subdir    = ld.get("playlists_subdir",    cfg.local_data.playlists_subdir),
        )

    env_id     = os.environ.get("QOBUZ_APP_ID")
    env_secret = os.environ.get("QOBUZ_APP_SECRET")
    if env_id:
        cfg.credentials.app_id = env_id
    if env_secret:
        cfg.credentials.app_secret = env_secret

    validate_config(cfg)
    return cfg

def save_config(cfg: QobuzConfig, path: Path = _CONFIG_PATH) -> None:
    """Serialise a QobuzConfig to TOML and write it to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ld = asdict(cfg.local_data)
    data = {
        "credentials": asdict(cfg.credentials),
        "download":    asdict(cfg.download),
        "tagging":     asdict(cfg.tagging),
        "naming":      asdict(cfg.naming),
        "musicbrainz": asdict(cfg.musicbrainz),
        "local_data":  ld,
    }
    path.write_bytes(tomli_w.dumps(data).encode())
    # The file holds app_secret. 0600 is the correct default for a
    # long-lived credential. On Termux chmod can raise EPERM on some
    # app-private paths, where the parent directory's permissions
    # already gate access — swallow the error rather than failing login
    # over a permission bit that would be redundant.
    try:
        path.chmod(0o600)
    except OSError:
        pass

def update_config(updates: dict, path: Path = _CONFIG_PATH) -> QobuzConfig:
    """
    Load the current config, apply a dict of nested updates, save, and
    return the updated config.
    """
    cfg = load_config(path)
    for section, values in updates.items():
        obj = getattr(cfg, section, None)
        if obj is None:
            continue
        for key, val in values.items():
            if hasattr(obj, key):
                setattr(obj, key, val)
    validate_config(cfg)
    save_config(cfg, path)
    return cfg
