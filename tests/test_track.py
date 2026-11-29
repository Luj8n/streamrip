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
