import asyncio
import logging
import os
import shutil
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from .. import converter, progress
from ..client import Client
from ..config import Config
from ..console import console
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filename, clean_filepath
from ..metadata import AlbumMetadata
from .artwork import artwork_tempdir, download_artwork
from .media import Media, Pending
from .track import ALBUM_FORMAT_SOURCES, PendingTrack, audio_properties

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class Album(Media):
    meta: AlbumMetadata
    tracks: list[PendingTrack]
    config: Config
    # folder where the tracks will be downloaded
    folder: str
    db: Database
    saved_cover: str | None = None

    async def preprocess(self):
        progress.add_title(self.meta.album)
        if self.config.session.cli.dry_run:
            await self._print_dry_run_info()

    async def download(self):
        """No-op: Track downloads are now handled by Main's queue system."""
        logger.debug("Album.download() called - tracks are handled by Main's queue system")
        # Note: Individual tracks are queued by Main, not by Album

    async def _print_dry_run_info(self):
        """Print album information for dry run mode."""
        console.print(f"[green]Would download album:[/green] [bold]{self.meta.album}[/bold]")
        console.print(f"  Artist: {self.meta.albumartist}")
        if hasattr(self.meta, 'year') and self.meta.year:
            console.print(f"  Year: {self.meta.year}")
        console.print(f"  Tracks: {len(self.tracks)}")
        if self.meta.disctotal > 1:
            console.print(f"  Discs: {self.meta.disctotal}")
        if self.tracks and hasattr(self.tracks[0], 'client') and hasattr(self.tracks[0].client, 'source'):
            console.print(f"  Source: {self.tracks[0].client.source}")
        console.print(f"  Folder: [dim]{self.folder}[/dim]")
        console.print("")

    def _finish_album_folder(self, all_downloaded: bool):
        # Only the finished files reflect track-level fallbacks and conversions.
        staging = Path(self.folder)
        files = [
            path
            for pattern in ("*", "Disc [0-9]*/*")
            for path in staging.glob(pattern)
            if path.suffix.lower() in {".flac", ".m4a", ".mp3", ".ogg", ".opus"}
            and path.is_file()
            and not path.is_symlink()
            and not path.parent.is_symlink()
        ]
        if not files:
            return
        if not all_downloaded and len(files) < len(self.tracks):
            logger.warning("Keeping partial album in %s for the next run", staging)
            return

        config = self.config.session
        name = self.meta.format_folder_path(
            config.filepaths.folder_format,
            audio_formats=[audio_properties(str(path)) for path in files],
        )
        target = staging.parent / clean_filepath(name, config.filepaths.restrict_characters)
        if self.saved_cover:
            shutil.copyfile(self.saved_cover, staging / "cover.jpg")
            files.append(staging / "cover.jpg")

        if not target.exists():
            # Publish the entire release in one rename, including disc subfolders.
            target.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(target)
        elif target != staging:
            # A custom template can put several releases in the same folder.
            for path in files:
                destination = target / path.relative_to(staging)
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, destination)
            for directory in {path.parent for path in files} - {staging}:
                with suppress(OSError):
                    directory.rmdir()
            with suppress(OSError):
                staging.rmdir()
        self.folder = str(target)
        for track in self.tracks:
            track.folder = self.folder

    async def postprocess(self):
        progress.remove_title(self.meta.album)

        if self.config.session.cli.dry_run:
            return

        try:
            os.rmdir(self.folder)
        except OSError:
            pass  # Keep directories that still contain files.

        # Check if all tracks in album were successfully downloaded
        source = self.tracks[0].client.source if self.tracks else "unknown"
        track_ids = [track.id for track in self.tracks]
        downloaded_tracks = sum(1 for track_id in track_ids if self.db.downloaded(track_id, source))
        total_tracks = len(track_ids)

        if source in ALBUM_FORMAT_SOURCES:
            await asyncio.to_thread(self._finish_album_folder, downloaded_tracks == total_tracks)

        # Only mark complete if ALL tracks succeeded
        if downloaded_tracks == total_tracks and total_tracks > 0:
            # Get album ID from meta or first track's album info
            album_id = self.meta.info.id
            if album_id:
                # Get source from tracks' client
                source = getattr(self.tracks[0].client, 'source', 'unknown') if self.tracks else 'unknown'
                self.db.set_release_downloaded(album_id, "album", source, total_tracks)
                logger.info(f"Album {album_id} fully downloaded ({total_tracks} tracks) - marked as complete")
            else:
                logger.debug("Album completed but no ID available for tracking")


@dataclass(slots=True)
class PendingAlbum(Pending):
    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Album | None:
        # Check if this album is already fully downloaded
        if self.db.release_downloaded(self.id, "album", self.client.source):
            logger.info(f"Album {self.id} already fully downloaded - skipping")
            return None
            
        try:
            resp = await self.client.get_metadata(self.id, "album")
        except NonStreamableError as e:
            logger.error(
                f"Album {self.id} not available to stream on {self.client.source} ({e})",
            )
            return None

        try:
            meta = AlbumMetadata.from_album_resp(resp, self.client.source)
            meta.info.id = str(self.id)
        except Exception as e:
            logger.error(f"Error building album metadata for {id=}: {e}")
            return None

        # Check if album is streamable
        if not meta.info.streamable:
            logger.error(f"Album '{meta.album}' by {meta.albumartist} [{self.id}] not available for stream on {self.client.source}")
            return None

        tracklist = [track["id"] for track in resp["tracks"]]
        
        folder = self.config.session.downloads.folder
        album_folder = self._album_folder(folder, meta)
        all_tracks_downloaded = all(
            self.db.downloaded(track_id, self.client.source) for track_id in tracklist
        )
        # A previous run may have stopped after the last track was recorded
        # but before the album was moved into its final folder.
        unfinished = (
            all_tracks_downloaded
            and self.client.source in ALBUM_FORMAT_SOURCES
            and await asyncio.to_thread(os.path.isdir, album_folder)
        )
        if all_tracks_downloaded and tracklist and not unfinished:
            logger.info(f"Album {self.id} has all tracks already downloaded - marking as complete")
            self.db.set_release_downloaded(self.id, "album", self.client.source, len(tracklist))
            return None
        
        embed_cover, saved_cover = await download_artwork(
            self.client.session,
            artwork_tempdir(),
            meta.covers,
            self.config.session.artwork,
            for_playlist=False,
        )
        if self.client.source == "qobuz" and saved_cover and not self.config.session.cli.dry_run:
            os.makedirs(album_folder, exist_ok=True)
            shutil.copyfile(saved_cover, os.path.join(album_folder, "cover.jpg"))
        pending_tracks = [
            PendingTrack(
                id,
                album=meta,
                client=self.client,
                config=self.config,
                folder=album_folder,
                db=self.db,
                cover_path=embed_cover,
            )
            for id in tracklist
        ]
        return Album(meta, pending_tracks, self.config, album_folder, self.db, saved_cover)

    def _album_folder(self, parent: str, meta: AlbumMetadata) -> str:
        config = self.config.session
        if config.downloads.source_subdirectories:
            parent = os.path.join(parent, self.client.source.capitalize())
        if self.client.source in ALBUM_FORMAT_SOURCES and not config.cli.dry_run:
            # Keep completed tracks together across retries without scanning
            # other releases that happen to have the same title.
            pending = clean_filename(
                f"{self.client.source.upper()} {meta.info.id} (incomplete) - {meta.album}",
                config.filepaths.restrict_characters,
            )
            return os.path.join(parent, pending)
        if self.client.source == "qobuz":
            # Name the whole release once, respecting the requested output format.
            info = replace(meta.info)
            quality = config.qobuz.quality
            if quality == 1:
                info.container, info.bit_depth, info.sampling_rate = "MP3", None, None
            elif quality == 2:
                info.bit_depth = 16
                if info.sampling_rate:
                    info.sampling_rate = min(info.sampling_rate, 44.1)
            elif quality == 3 and info.sampling_rate:
                info.sampling_rate = min(info.sampling_rate, 96)
            if config.conversion.enabled:
                codec = converter.get(config.conversion.codec)
                info.container = codec.container.upper()
                if codec.lossless:
                    if info.bit_depth and config.conversion.bit_depth:
                        info.bit_depth = min(info.bit_depth, config.conversion.bit_depth)
                    if info.sampling_rate and config.conversion.sampling_rate:
                        info.sampling_rate = min(info.sampling_rate, config.conversion.sampling_rate / 1000)
                else:
                    info.bit_depth = info.sampling_rate = None
            meta = replace(meta, info=info)
        formatter = config.filepaths.folder_format
        folder = clean_filepath(
            meta.format_folder_path(formatter), config.filepaths.restrict_characters
        )

        return os.path.join(parent, folder)
