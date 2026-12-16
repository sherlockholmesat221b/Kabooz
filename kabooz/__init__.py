# kabooz/__init__.py
"""
Kabooz — Unofficial Qobuz API client.

Public names are exported lazily via PEP 562 module __getattr__: the
module that defines a name is imported only on first attribute access.
This keeps `import kabooz` cheap for callers that only need e.g. an
exception class or the Quality enum, without pulling httpx, mutagen,
the session stack, or the download pipeline.

`from kabooz import QobuzClient` still works — the first access
imports and caches the attribute in globals().
"""
from __future__ import annotations

from importlib import import_module as _import_module

# (module-relative-name, attribute-name-on-that-module)
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "QobuzClient":             (".client",             "QobuzClient"),
    "QobuzSession":            (".session",            "QobuzSession"),
    "Quality":                 (".quality",            "Quality"),

    "QobuzError":              (".exceptions",         "QobuzError"),
    "AuthError":               (".exceptions",         "AuthError"),
    "InvalidCredentialsError": (".exceptions",         "InvalidCredentialsError"),
    "TokenExpiredError":       (".exceptions",         "TokenExpiredError"),
    "NoAuthError":             (".exceptions",         "NoAuthError"),
    "TokenPoolExhaustedError": (".exceptions",         "TokenPoolExhaustedError"),
    "PoolModeError":           (".exceptions",         "PoolModeError"),
    "CredentialError":         (".exceptions",         "CredentialError"),
    "TokenPoolLoadError":      (".exceptions",         "TokenPoolLoadError"),
    "APIError":                (".exceptions",         "APIError"),
    "NotFoundError":           (".exceptions",         "NotFoundError"),
    "NotStreamableError":      (".exceptions",         "NotStreamableError"),
    "RateLimitError":          (".exceptions",         "RateLimitError"),
    "ConfigError":             (".exceptions",         "ConfigError"),

    "Release":                 (".models.release",     "Release"),
    "ReleasesList":            (".models.release",     "ReleasesList"),
    "UserFavorites":           (".models.favorites",   "UserFavorites"),
    "UserFavoriteIds":         (".models.favorites",   "UserFavoriteIds"),
    "LabelDetail":             (".models.favorites",   "LabelDetail"),
    "UserProfile":             (".models.user",        "UserProfile"),
    "UserCredential":          (".models.user",        "UserCredential"),

    "LocalStore":              (".local",              "LocalStore"),
    "LocalPlaylist":           (".local",              "LocalPlaylist"),
    "LocalPlaylistTrack":      (".local",              "LocalPlaylistTrack"),
    "ImportResult":            (".local",              "ImportResult"),
}


def __getattr__(name: str):
    entry = _LAZY_EXPORTS.get(name)
    if entry is None:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        )
    mod_name, attr_name = entry
    mod = _import_module(mod_name, __name__)
    value = getattr(mod, attr_name)
    globals()[name] = value   # cache — subsequent lookups skip __getattr__
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
