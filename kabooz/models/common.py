# kabooz/models/common.py

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Optional, Type, TypeVar

T = TypeVar("T")


def _parse(cls: Type[T], data: Any) -> Optional[T]:
    if not isinstance(data, dict):
        return None
    return cls.from_dict(data)


def _parse_list(cls: Type[T], data: Any) -> list[T]:
    if not isinstance(data, list):
        return []
    return [cls.from_dict(item) for item in data if isinstance(item, dict)]


@dataclass
class Performer:
    id: int
    name: str

    @classmethod
    def from_dict(cls, data: dict) -> Performer:
        return cls(id=data["id"], name=data["name"])


@dataclass
class Composer:
    id: int
    name: str
    slug: Optional[str] = None
    albums_count: Optional[int] = None

    @classmethod
    def from_dict(cls, data: dict) -> Composer:
        return cls(
            id=data["id"],
            name=data["name"],
            slug=data.get("slug"),
            albums_count=data.get("albums_count"),
        )


@dataclass
class Label:
    id: int
    name: str
    slug: Optional[str] = None
    supplier_id: Optional[int] = None

    @classmethod
    def from_dict(cls, data: dict) -> Label:
        return cls(
            id=data["id"],
            name=data["name"],
            slug=data.get("slug"),
            supplier_id=data.get("supplier_id"),
        )


@dataclass
class Genre:
    id: int
    name: str
    # FIX: slug is absent on genre objects returned by /artist/getReleasesList
    # for some releases (particularly classical). Using data["slug"] caused a
    # KeyError that surfaced as 'Failed: slug' when downloading a discography.
    # Changed to data.get("slug", "") so partial genre objects parse cleanly.
    slug: str = ""
    path: list[Any] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> Genre:
        return cls(
            id=data["id"],
            name=data["name"],
            slug=data.get("slug", ""),
            path=data.get("path", []),
        )


@dataclass
class Image:
    large: Optional[str] = None
    small: Optional[str] = None
    thumbnail: Optional[str] = None
    back: Optional[str] = None

    @property
    def original(self) -> Optional[str]:
        """
        Full-resolution original cover art URL.

        Qobuz CDN URLs have a size suffix before the extension:
            https://static.qobuz.com/images/covers/ab/cd/abcd_600.jpg
        Stripping the suffix and appending _org.jpg gives the
        unresized original, which can be considerably larger.
        """
        url = self.large or self.small
        if not url:
            return None
        base = url.rsplit("_", 1)[0]
        return f"{base}_org.jpg"

    def url_for_size(self, size: str) -> Optional[str]:
        """
        Return the URL at the given size tier.

        Tiers: "thumbnail" | "small" | "large" | "original"

        Falls back to large, then small, when the specific tier is
        absent from the API response. Returns None only if no size
        URL exists at all.
        """
        tiers = {
            "thumbnail": self.thumbnail,
            "small":     self.small,
            "large":     self.large,
            "original":  self.original,
        }
        return tiers.get(size) or self.large or self.small

    @classmethod
    def from_dict(cls, data: dict) -> Image:
        return cls(
            large=data.get("large"),
            small=data.get("small"),
            thumbnail=data.get("thumbnail"),
            back=data.get("back"),
        )


@dataclass
class Article:
    id: int
    price: float
    currency: str
    type: str
    label: str
    description: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> Article:
        return cls(
            id=data["id"],
            price=data["price"],
            currency=data["currency"],
            type=data["type"],
            label=data["label"],
            description=data.get("description"),
        )


@dataclass
class Award:
    """A critical or editorial award attributed to an album."""
    name: str = ""
    slug: str = ""
    award_slug: str = ""
    awarded_at: Optional[int] = None
    award_id: Optional[str] = None
    publication_id: Optional[str] = None
    publication_name: Optional[str] = None
    publication_slug: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "Award":
        return cls(
            name=data.get("name", ""),
            slug=data.get("slug", ""),
            award_slug=data.get("award_slug", ""),
            awarded_at=data.get("awarded_at"),
            award_id=data.get("award_id"),
            publication_id=data.get("publication_id"),
            publication_name=data.get("publication_name"),
            publication_slug=data.get("publication_slug"),
        )

@dataclass
class AudioInfo:
    replaygain_track_gain: float = 0.0
    replaygain_track_peak: float = 0.0

    @classmethod
    def from_dict(cls, data: dict) -> AudioInfo:
        return cls(
            replaygain_track_gain=data.get("replaygain_track_gain", 0.0),
            replaygain_track_peak=data.get("replaygain_track_peak", 0.0),
        )


@dataclass
class AlbumArtist:
    id: int
    name: str
    slug: Optional[str] = None
    albums_count: Optional[int] = None

    @classmethod
    def from_dict(cls, data: dict) -> AlbumArtist:
        return cls(
            id=data["id"],
            name=data["name"],
            slug=data.get("slug"),
            albums_count=data.get("albums_count"),
        )


@dataclass
class AlbumArtistWithRoles:
    id: int
    name: str
    roles: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> AlbumArtistWithRoles:
        return cls(
            id=data["id"],
            name=data["name"],
            roles=data.get("roles", []),
        )
