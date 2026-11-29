from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from .album import AlbumMetadata
from .util import get_quality_id, safe_get, typed

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class TrackInfo:
    id: str
    quality: int

    streamable: bool = True  # Whether the track is available for streaming
    bit_depth: Optional[int] = None
    explicit: bool = False
    sampling_rate: Optional[int | float] = None
    work: Optional[str] = None
    container: Optional[str] = None


@dataclass(slots=True)
class TrackMetadata:
    info: TrackInfo
    title: str
    album: AlbumMetadata
    artist: str  # Display credit; individual names are preserved in artists.
    tracknumber: int
    discnumber: int
    composer: str | list[str] | None
    author: str | list[str] | None  # Songwriter/lyricist
    # Fields with defaults must come after non-default fields
    artists: list[str] | None = None  # All contributing artists (MusicBrainz standard)
    isrc: str | None = None
    lyrics: str | None = ""
    # Additional Deezer tags
    bpm: int | None = None
    # New standard tags
    track_artist_credit: str | None = None  # Different from track artist
    media_type: str | None = None  # "WEB" for streaming sources
    credits: str | list[str] | None = None

    @classmethod
    def from_qobuz(cls, album: AlbumMetadata, resp: dict) -> TrackMetadata:
        title = typed(resp["title"].strip(), str)
        isrc = typed(resp["isrc"], str)
        streamable = typed(resp.get("streamable", False), bool)

        version = typed(resp.get("version"), str | None)
        work = typed(resp.get("work"), str | None)
        if version is not None and version not in title:
            title = f"{title} ({version})"

        # Get base composer from API response
        base_composer = typed(safe_get(resp, "composer", "name"), str | None)
        
        tracknumber = typed(resp.get("track_number", 1), int)
        discnumber = typed(resp.get("media_number", 1), int)
        artist = typed(
            safe_get(
                resp,
                "performer",
                "name",
            ),
            str,
        )
        artists = [artist]
        track_id = str(resp["id"])
        bit_depth = typed(resp.get("maximum_bit_depth"), int | None)
        sampling_rate = typed(resp.get("maximum_sampling_rate"), int | float | None)
        
        # Use pre-parsed performer roles from client
        parsed_roles = resp.get("_parsed_performer_roles", {})
        
        # Extract composers and authors from parsed roles
        composers_from_roles = parsed_roles.get("Composer", []) + parsed_roles.get("ComposerLyricist", [])
        authors_from_roles = parsed_roles.get("Author", []) + parsed_roles.get("Lyricist", []) + parsed_roles.get("ComposerLyricist", [])
        
        composer = list(dict.fromkeys(([base_composer] if base_composer else []) + composers_from_roles)) or None
        author = list(dict.fromkeys(authors_from_roles + parsed_roles.get("Writer", []))) or None
        credited_artists = parsed_roles.get("MainArtist", []) + parsed_roles.get("FeaturedArtist", [])
        if credited_artists:
            artists = list(dict.fromkeys(credited_artists))
            artist = ", ".join(artists)

        # Additional Qobuz metadata
        media_type = "Digital Media"  # MusicBrainz standard for digital/streaming sources
        
        # Is the info included?
        explicit = resp.get("parental_warning", False)

        info = TrackInfo(
            id=track_id,
            quality=get_quality_id(bit_depth, sampling_rate) if bit_depth and sampling_rate else album.info.quality,
            streamable=streamable,
            bit_depth=bit_depth,
            explicit=explicit,
            sampling_rate=sampling_rate,
            work=work,
        )
        return cls(
            info=info,
            title=title,
            album=album,
            artist=artist,
            tracknumber=tracknumber,
            discnumber=discnumber,
            composer=composer,
            author=author,
            artists=artists,
            isrc=isrc,
            media_type=media_type,
            credits=resp.get("performers"),
        )

    @classmethod
    def from_deezer(cls, album: AlbumMetadata, resp) -> TrackMetadata:
        track_id = str(resp["id"])
        # Get first artist ID from contributors list
        isrc = typed(resp["isrc"], str)
        
        # Process Deezer qualities into standardized format
        # resp.qualities is already an array: [MP3_128 or None, MP3_320 or None, FLAC or None]
        qualities = resp.get("qualities", [None, None, None])
        
        # Find highest available quality (max index where quality is not None)
        available_indices = [i for i, q in enumerate(qualities) if q is not None]
        available_quality = max(available_indices) if available_indices else None
        
        # Check if track is streamable based on available qualities
        # Note: Even if readable=False (geo-restriction), if qualities exist, we'll try anyway
        # because the actual download might still work (Deezer API is often overly restrictive)
        readable = resp.get("readable", True)
        has_qualities = available_quality is not None
        streamable = has_qualities  # Try if qualities exist, regardless of readable flag
        
        # Log more details if marked as not readable
        if not readable and has_qualities:
            logger.debug(f"Track {track_id}: readable=False but qualities available - will attempt download anyway")
        elif not streamable:
            logger.debug(f"Track {track_id} not streamable: readable={readable}, qualities={qualities}, available_quality={available_quality}")
        
        # Set default if no quality found
        if available_quality is None:
            available_quality = 0
        
        # Extract track-level metadata  
        bpm = resp.get("bpm")
        if bpm == 0:
            bpm = None
        bit_depth = 16
        sampling_rate = 44.1
        explicit = typed(resp["explicit_lyrics"], bool)
        work = None
        title = typed(resp["title"], str)
        # Artist handling following MusicBrainz standard
        contributors = resp.get("contributors", [])
        if contributors:
            all_artists = [contributor["name"] for contributor in contributors]
            artist = ", ".join(all_artists)
            artists = all_artists  # All artists
        else:
            # Fallback to single artist if no contributors
            artist = typed(resp.get("artist", {}).get("name", "Unknown Artist"), str)
            artists = [artist]  # Single artist list
        
        # Additional metadata
        track_artist_credit = resp.get("artist_credit")
        media_type = "Digital Media"  # MusicBrainz standard for digital/streaming sources
        tracknumber = typed(resp["track_position"], int)
        discnumber = typed(resp["disk_number"], int)
        
        # Extract composer and author from detailed track info if available
        composer = None
        author = None
        if "composer" in resp:
            composers = resp["composer"]
            if isinstance(composers, list) and composers:
                composer = composers
            elif isinstance(composers, str):
                composer = composers
        if "author" in resp:
            authors = resp["author"] 
            if isinstance(authors, list) and authors:
                author = authors
            elif isinstance(authors, str):
                author = authors
        info = TrackInfo(
            id=track_id,
            quality=available_quality,
            streamable=streamable,
            bit_depth=bit_depth,
            explicit=explicit,
            sampling_rate=sampling_rate,
            work=work,
        )
        return cls(
            info=info,
            title=title,
            album=album,
            artist=artist,
            tracknumber=tracknumber,
            discnumber=discnumber,
            composer=composer,
            author=author,
            artists=artists,
            isrc=isrc,
            bpm=bpm,
            track_artist_credit=track_artist_credit,
            media_type=media_type,
            credits=resp.get("credits"),
        )

    @classmethod
    def from_soundcloud(cls, album: AlbumMetadata, resp: dict) -> TrackMetadata:
        track = resp
        track_id = track["id"]
        isrc = typed(safe_get(track, "publisher_metadata", "isrc"), str | None)
        bit_depth, sampling_rate = None, None
        explicit = typed(
            safe_get(track, "publisher_metadata", "explicit", default=False),
            bool,
        )

        title = typed(track["title"].strip(), str)
        artist = typed(track["user"]["username"], str)
        artists = [artist]  # Soundcloud has single artist
        tracknumber = 1

        info = TrackInfo(
            id=track_id,
            quality=album.info.quality,
            streamable=True,  # SoundCloud tracks are streamable by default
            bit_depth=bit_depth,
            explicit=explicit,
            sampling_rate=sampling_rate,
            work=None,
        )
        return cls(
            info=info,
            title=title,
            album=album,
            artist=artist,
            tracknumber=tracknumber,
            discnumber=0,
            composer=None,
            author=None,
            artists=artists,
            isrc=isrc,
        )

    @classmethod
    def from_tidal(cls, album: AlbumMetadata, track) -> TrackMetadata:
        title = typed(track["title"], str).strip()
        item_id = str(track["id"])
        isrc = typed(track["isrc"], str)
        version = track.get("version")
        explicit = track.get("explicit", False)
        if version and version not in title:
            title = f"{title} ({version})"

        tracknumber = typed(track.get("trackNumber", 1), int)
        discnumber = typed(track.get("volumeNumber", 1), int)

        tidal_artists = track.get("artists") or []
        if len(tidal_artists) > 0:
            all_artist_names = [a["name"] for a in tidal_artists]
            artist = ", ".join(all_artist_names)
            artists = all_artist_names  # All artists
        else:
            artist = track["artist"]["name"]
            artists = [artist]  # Single artist list

        # Check if track is streamable from Tidal API
        allow_streaming = track.get("allowStreaming", True)
        streamable = allow_streaming

        contributors = track.get("contributors") or []
        composers = list(dict.fromkeys(c["name"] for c in contributors if c.get("role") == "Composer"))
        authors = list(dict.fromkeys(c["name"] for c in contributors if c.get("role") in {"Lyricist", "Writer", "Author"}))
        credits = [f"{c['name']} ({c['role']})" for c in contributors if c.get("name") and c.get("role")]

        lyrics = track.get("lyrics", "")
        
        # Extract additional Tidal metadata
        bpm = track.get("bpm")
        if bpm == 0:
            bpm = None
        
        # Standard streaming source metadata
        media_type = "Digital Media"  # MusicBrainz standard for digital/streaming sources

        # Tidal returns single quality based on request, not all available qualities
        # Use the album's quality which comes from config
        quality = album.info.quality
        
        # Set bit depth and sampling rate based on quality
        if quality >= 2:
            sampling_rate = album.info.sampling_rate
            if quality == 3:
                bit_depth = 24
            else:
                bit_depth = 16
        else:
            sampling_rate = bit_depth = None

        info = TrackInfo(
            id=item_id,
            quality=quality,
            streamable=streamable,
            bit_depth=bit_depth,
            explicit=explicit,
            sampling_rate=sampling_rate,
            work=None,
        )
        return cls(
            info=info,
            title=title,
            album=album,
            artist=artist,
            tracknumber=tracknumber,
            discnumber=discnumber,
            composer=composers or None,
            author=authors or None,
            artists=artists,
            isrc=isrc,
            lyrics=lyrics,
            bpm=bpm,
            media_type=media_type,
            credits=credits or None,
        )

    @classmethod
    def from_resp(cls, album: AlbumMetadata, source, resp) -> TrackMetadata:
        if source == "qobuz":
            return cls.from_qobuz(album, resp)
        if source == "tidal":
            return cls.from_tidal(album, resp)
        if source == "soundcloud":
            return cls.from_soundcloud(album, resp)
        if source == "deezer":
            return cls.from_deezer(album, resp)
        raise Exception

    def format_track_path(self, format_string: str) -> str:
        # Available keys: "tracknumber", "artist", "artists", "albumartist", "composer", "title",
        # "explicit", "albumcomposer", "album", "container"
        none_text = "Unknown"
        artists_str = ", ".join(self.artists) if self.artists else self.artist
        
        info = {
            "id": self.info.id,
            "title": self.title,
            "tracknumber": self.tracknumber,
            "discnumber": self.discnumber,
            "artist": self.artist,
            "artists": artists_str,  # All artists comma-separated
            "albumartist": self.album.albumartist,
            "albumcomposer": self.album.albumcomposer or none_text,
            "composer": (", ".join(self.composer) if isinstance(self.composer, list) else self.composer) or none_text,
            "explicit": " (Explicit)" if self.info.explicit else "",
            "album": self.album.album,
            "container": self.info.container or none_text,
        }
        return format_string.format(**info)
