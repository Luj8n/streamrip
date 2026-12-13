import os
import shutil

import pytest
from util import arun

import streamrip.db as db
from streamrip.client.downloadable import Downloadable
from streamrip.client.qobuz import QobuzClient
from streamrip.media.track import PendingSingle, Track


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_pending_resolve(qobuz_client: QobuzClient):
    qobuz_client.config.session.downloads.folder = "tests"
    qobuz_client.config.session.filepaths.add_singles_to_folder = True
    p = PendingSingle(
        "19512574",
        qobuz_client,
        qobuz_client.config,
        db.Database(db.Dummy(), db.Dummy(), db.Dummy()),
    )
    t = arun(p.resolve())
    dir = "tests/Fleetwood Mac - Rumours (1977) [FLAC] [24B-96kHz]"
    assert os.path.isdir(dir)
    assert os.path.isfile(os.path.join(dir, "cover.jpg"))
    assert os.path.isfile(t.cover_path)
    assert isinstance(t, Track)
    assert isinstance(t.downloadable, Downloadable)
    assert t.cover_path is not None
    shutil.rmtree(dir)


async def test_qobuz_cd_track_stays_in_hires_album(tmp_path, caplog):
    import json
    from pathlib import Path
    from unittest.mock import AsyncMock, MagicMock

    from mutagen.flac import FLAC

    from streamrip.config import Config
    from streamrip.media.album import PendingAlbum

    response = json.loads(Path("tests/qobuz_track_resp.json").read_text())
    track_response = dict(response, maximum_bit_depth=16, maximum_sampling_rate=44.1)
    album_response = dict(response["album"], tracks=[track_response])
    config = Config.defaults()
    config.session.downloads.folder = str(tmp_path)
    config.session.qobuz.quality = 3
    config.session.qobuz.lower_quality_if_not_available = True
    config.session.artwork.save_artwork = config.session.artwork.embed = False
    config.session.conversion.enabled = False
    config.session.cli.progress_bars = False
    config.session.downloads.validate_audio = True
    config.session.filepaths.folder_format = "{title} [{bit_depth}B-{sampling_rate}kHz]"
    client = MagicMock(source="qobuz")
    client.get_metadata = AsyncMock(side_effect=[album_response, track_response])
    source = Path("tests/silence.flac")
    downloadable = MagicMock(source="qobuz", extension="flac", quality=3)
    downloadable.size = AsyncMock(return_value=source.stat().st_size)
    downloadable.download = AsyncMock(side_effect=lambda path, callback: shutil.copyfile(source, path))
    client.get_downloadable = AsyncMock(return_value=downloadable)
    database = db.Database(db.Dummy(), db.Dummy(), db.Dummy())
    album = await PendingAlbum(album_response["id"], client, config, database).resolve()
    track = await album.tracks[0].resolve()
    client.get_downloadable.assert_awaited_once_with(track_response["id"], 2)

    await track.rip()

    assert Path(track.download_path).parent == Path(album.folder)
    assert Path(album.folder).name.endswith("[24B-96kHz]")
    info = FLAC(source).info
    assert f"[FLAC {info.bits_per_sample}-bit/{info.sample_rate / 1000:g}kHz]" in caplog.text


def _make_audio(path, bits, rate):
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    codec = (
        ["libmp3lame"]
        if bits is None
        else ["flac", "-sample_fmt", "s32" if bits == 24 else "s16"]
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=duration=0.1:sample_rate={rate}",
            "-c:a",
            *codec,
            str(path),
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("service", "formats", "expected", "discs", "resume"),
    [
        ("tidal", [(24, 44100), (16, 44100)], "[FLAC] [16-24B-44.1kHz]", False, False),
        (
            "tidal",
            [(16, 44100), (24, 96000)],
            "[FLAC] [16-24B-44.1-96kHz]",
            True,
            False,
        ),
        ("tidal", [(24, 96000), (24, 96000)], "[FLAC] [24B-96kHz]", False, False),
        ("tidal", [(16, 44100), (24, 44100)], "[FLAC] [16-24B-44.1kHz]", False, True),
        (
            "deezer",
            [(16, 44100), (None, 44100)],
            "[FLAC-MP3] [16B-44.1kHz]",
            False,
            False,
        ),
        ("deezer", [(16, 44100), (16, 48000)], "[FLAC] [16B-44.1-48kHz]", True, True),
        ("deezer", [(16, 44100), (16, 44100)], "[FLAC] [16B-44.1kHz]", False, False),
        (
            "deezer",
            [(None, 44100), (None, 44100)],
            "[MP3] [UnknownB-44.1kHz]",
            False,
            False,
        ),
    ],
)
async def test_album_uses_one_output_folder(
    tmp_path, service, formats, expected, discs, resume
):
    from unittest.mock import AsyncMock, MagicMock, patch

    from click import ClickException
    from mutagen import File

    from streamrip.config import Config
    from streamrip.exceptions import NonStreamableError
    from streamrip.media.album import PendingAlbum
    from streamrip.rip.main import Main

    config = Config.defaults()
    cfg = config.session
    cfg.deezer.quality = 2
    cfg.deezer.lower_quality_if_not_available = True
    cfg.database.downloads_enabled = resume
    cfg.database.downloads_path = str(tmp_path / "downloads.db")
    cfg.database.failed_downloads_enabled = False
    cfg.downloads.folder = str(tmp_path / "music")
    cfg.downloads.source_subdirectories = True
    cfg.downloads.disc_subdirectories = discs
    cfg.downloads.validate_audio = False
    cfg.conversion.enabled = cfg.cli.progress_bars = False
    cfg.filepaths.folder_format = (
        "{title} [{container}] [{bit_depth}B-{sampling_rate}kHz]"
    )
    cfg.filepaths.track_format = "{tracknumber:02}. {title}"
    cfg.artwork.save_artwork = True
    main = Main(config)
    tracks = {}
    downloads = {}
    for number, (bits, rate) in enumerate(formats, 1):
        extension = "flac" if bits else "mp3"
        source = tmp_path / f"{number}.{extension}"
        _make_audio(source, bits, rate)
        tracks[number] = {
            "id": number,
            "title": f"Track {number}",
            "artist": {"name": "Artist"},
            "isrc": str(number),
        }
        disc = number if discs else 1
        if service == "deezer":
            tracks[number].update(
                track_position=number,
                disk_number=disc,
                explicit_lyrics=False,
                qualities=[
                    "FILESIZE_MP3_128",
                    "FILESIZE_MP3_320",
                    "FILESIZE_FLAC" if bits else None,
                ],
            )
        else:
            tracks[number].update(trackNumber=number, volumeNumber=disc)
        audio = MagicMock(
            source=service,
            extension=extension,
            quality={None: 1, 16: 2, 24: 3}[bits],
            bit_depth=bits,
            sampling_rate=rate / 1000,
        )
        audio.size = AsyncMock(return_value=source.stat().st_size)
        audio.download = AsyncMock(
            side_effect=lambda path, callback, src=source: shutil.copyfile(src, path)
        )
        downloads[number] = audio

    response = {
        "id": 123,
        "title": "Mixed",
        "artist": {"name": "Artist"},
        "tracks": list(tracks.values()),
    }
    if service == "deezer":
        response.update(
            release_date="2021-01-01",
            track_total=len(tracks),
            genres={"data": []},
            cover_xl=None,
            cover_big=None,
            cover_medium=None,
            cover_small=None,
        )
    else:
        response.update(
            releaseDate="2021-01-01",
            numberOfTracks=len(tracks),
            numberOfVolumes=2 if discs else 1,
            cover=None,
            mediaMetadata={"tags": ["HIRES_LOSSLESS"]},
        )
    client = MagicMock(source=service)
    client.get_metadata = AsyncMock(
        side_effect=lambda id, kind: response if kind == "album" else tracks[id]
    )
    parent = tmp_path / "music" / service.capitalize()
    folder = parent / f"Mixed {expected}"
    pending = PendingAlbum("123", client, config, main.database)
    with patch(
        "streamrip.media.album.download_artwork",
        return_value=(None, "tests/1x1_pixel.jpg"),
    ):
        if resume:
            # Only the second track should be fetched again on the next run.
            def first_attempt(track_id, quality):
                if track_id == 2:
                    raise NonStreamableError("unavailable")
                return downloads[track_id]

            client.get_downloadable = AsyncMock(side_effect=first_attempt)
            main.pending = [pending]
            with pytest.raises(ClickException, match="1 item"):
                await main.stream_process_pending()
            assert not main.database.release_downloaded("123", "album", service)
            assert len(list(parent.rglob("*.flac"))) == 1
            folder.mkdir()
            (folder / "notes.txt").touch()

        client.get_downloadable = AsyncMock(
            side_effect=lambda track_id, quality: downloads[track_id]
        )
        main.pending = [pending]
        await main.stream_process_pending()

    if resume:
        assert main.database.release_downloaded("123", "album", service)
        assert (folder / "notes.txt").is_file()
    assert list(parent.iterdir()) == [folder]
    assert (folder / "cover.jpg").is_file()
    assert len(list(folder.rglob("cover.jpg"))) == 1
    for number, (bits, rate) in enumerate(formats, 1):
        destination = folder / f"Disc {number}" if discs else folder
        extension = downloads[number].extension
        info = File(destination / f"{number:02}. Track {number}.{extension}").info
        assert (getattr(info, "bits_per_sample", None), info.sample_rate) == (
            bits,
            rate,
        )
        if service == "deezer" and (not resume or number == 2):
            client.get_downloadable.assert_any_await(number, 2 if bits else 1)
    assert client.get_downloadable.await_count == (1 if resume else len(tracks))
