import base64
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from streamrip.client.tidal import TidalClient
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError


@pytest.mark.parametrize("fetch_lyrics", [True, False])
async def test_track_lyrics_endpoint_and_opt_out(fetch_lyrics):
    config = Config.defaults()
    config.session.tidal.fetch_lyrics = fetch_lyrics
    client = TidalClient(config)
    client._api_request = AsyncMock(
        side_effect=[{"id": "123"}, {"items": []}, {"subtitles": "synced lyrics"}]
    )

    metadata = await client.get_metadata("123", "track")

    assert metadata["lyrics"] == ("synced lyrics" if fetch_lyrics else "")
    expected_calls = [call("tracks/123"), call("tracks/123/contributors")]
    if fetch_lyrics:
        expected_calls.append(call("tracks/123/lyrics", base="https://tidal.com/v1"))
    assert client._api_request.call_args_list == expected_calls


async def test_unavailable_lyrics_do_not_prevent_track_download():
    config = Config.defaults()
    config.session.tidal.fetch_lyrics = True
    client = TidalClient(config)
    client._api_request = AsyncMock(
        side_effect=[{"id": "123"}, {"items": []}, NonStreamableError("No lyrics")]
    )

    assert await client.get_metadata("123", "track") == {"id": "123", "contributors": [], "lyrics": ""}


async def test_search_keeps_one_result():
    client = TidalClient(Config.defaults())
    client._api_request = AsyncMock(return_value={'items': [{'id': '123'}]})
    assert await client.search('track', 'one result', limit=1) == [{'items': [{'id': '123'}]}]


def manifest_client(audio_format="FLAC", presentation="FULL", fallback=True, codec=None):
    cfg = Config.defaults()
    cfg.session.tidal.lower_quality_if_not_available = fallback
    client = TidalClient(cfg)
    flac = audio_format.startswith("FLAC")
    bit_depth = 24 if audio_format == "FLAC_HIRES" else 16
    rep_id = f"{audio_format},44100,{bit_depth}" if flac else audio_format
    codec = codec or {"HEAACV1": "mp4a.40.5", "AACLC": "mp4a.40.2"}.get(audio_format, "flac")
    xml = f'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
        <Representation id="{rep_id}" codecs="{codec}"
                        bandwidth="800000" audioSamplingRate="44100">
            <SegmentTemplate initialization="init" media="audio-$Number$" startNumber="1" timescale="44100">
                <SegmentTimeline><S d="44100" r="1"/></SegmentTimeline>
            </SegmentTemplate>
        </Representation></AdaptationSet></Period></MPD>'''
    encoded = base64.b64encode(xml.encode()).decode()
    response = MagicMock(status=200)
    response.__aenter__.return_value = response
    response.json = AsyncMock(return_value={"data": {"attributes": {
        "trackPresentation": presentation,
        "formats": [audio_format],
        "uri": f"data:application/dash+xml;base64,{encoded}",
    }}})
    client.session = MagicMock()
    client.session.get = AsyncMock(return_value=response)
    return client


@pytest.mark.parametrize(("quality", "formats", "extension"), [
    (0, ("HEAACV1",), "m4a"),
    (1, ("HEAACV1", "AACLC"), "m4a"),
    (2, ("HEAACV1", "AACLC", "FLAC"), "flac"),
    (3, ("HEAACV1", "AACLC", "FLAC", "FLAC_HIRES"), "flac"),
])
async def test_track_manifest_negotiates_requested_quality(quality, formats, extension):
    client = manifest_client(formats[-1])
    audio = await client.get_downloadable("123", quality)
    request = client.session.get.await_args
    assert request.args == ("https://openapi.tidal.com/v2/trackManifests/123",)
    assert request.kwargs["params"]["formats"] == formats
    assert request.kwargs["params"]["adaptive"] == "false"
    assert audio.quality == quality
    assert audio.extension == extension
    assert audio.bit_depth == (None, None, 16, 24)[quality]
    assert audio.sampling_rate == 44.1
    assert audio.segment_urls == ["init", "audio-1", "audio-2"]
    assert await audio.size() == 200000


@pytest.mark.parametrize("fallback", [True, False])
async def test_actual_quality_is_reported_or_rejected(fallback, caplog):
    client = manifest_client(fallback=fallback)
    message = "LOSSLESS instead of HI_RES_LOSSLESS"
    if fallback:
        audio = await client.get_downloadable("123", 3)
        assert audio.quality == 2
        assert audio.extension == "flac"
        assert message in caplog.text
    else:
        with pytest.raises(NonStreamableError, match=message):
            await client.get_downloadable("123", 3)


async def test_track_manifest_rejects_preview():
    client = manifest_client(presentation="PREVIEW")
    with pytest.raises(NonStreamableError, match="full track"):
        await client.get_downloadable("123", 3)


async def test_track_manifest_rejects_aac_labeled_as_lossless():
    client = manifest_client(codec="mp4a.40.2")
    with pytest.raises(NonStreamableError, match="codec disagrees"):
        await client.get_downloadable("123", 2)


async def test_refresh_persists_rotated_credentials(tmp_path):
    import shutil

    from streamrip.config import BLANK_CONFIG_PATH

    path = tmp_path / 'config.toml'
    shutil.copyfile(BLANK_CONFIG_PATH, path)
    cfg = Config(str(path))
    client = TidalClient(cfg)
    client.refresh_token = 'old'
    client._api_post = AsyncMock(return_value={'access_token': 'new-access', 'refresh_token': 'new-refresh', 'expires_in': 3600})
    await client._refresh_access_token()
    saved = Config(str(path)).file.tidal
    assert saved.access_token == 'new-access'
    assert saved.refresh_token == client.refresh_token == 'new-refresh'
    assert saved.token_expiry == cfg.session.tidal.token_expiry


async def test_dash_chooses_highest_bandwidth_and_includes_initialization():
    client = TidalClient(Config.defaults())
    xml = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
    <Representation bandwidth="100" codecs="flac"><SegmentTemplate initialization="low-init" media="low-$Number$" startNumber="1"><SegmentTimeline><S d="1" r="1"/></SegmentTimeline></SegmentTemplate></Representation>
    <Representation bandwidth="200" codecs="flac"><SegmentTemplate initialization="high-init" media="high-$Number$" startNumber="1"><SegmentTimeline><S d="1" r="1"/></SegmentTimeline></SegmentTemplate></Representation>
    </AdaptationSet></Period></MPD>'''
    manifest = client._parse_dash_manifest(base64.b64encode(xml.encode()).decode(), ["FLAC"])
    assert manifest['urls'] == ['high-init', 'high-1', 'high-2']


@pytest.mark.parametrize(("count", "track_count"), [(101, 101), (200, 200), (201, 200)])
async def test_album_pagination_stops_after_last_page(count, track_count):
    client = TidalClient(Config.defaults())
    pages = [
        {"items": [{"item": {"id": i}} for i in range(offset, min(offset + 100, count))]}
        for offset in range(0, count, 100)
    ]
    pages[0]["totalNumberOfItems"] = count
    client._api_request = AsyncMock(side_effect=[{"numberOfTracks": track_count}, *pages])
    album = await client.get_metadata("123", "album")
    assert [track["id"] for track in album["tracks"]] == list(range(count))
    assert client._api_request.call_args_list == [
        call("albums/123"),
        call("albums/123/items"),
        *(call("albums/123/items", {"offset": i}) for i in range(100, count, 100)),
    ]


async def test_token_is_scoped_to_api_calls():
    client = manifest_client()
    client.session.headers = {}
    login_response = MagicMock()
    login_response.json = AsyncMock(return_value={"userId": 1, "countryCode": "NL"})
    with pytest.MonkeyPatch.context() as patch:
        get = MagicMock()
        get.return_value.__aenter__.return_value = login_response
        patch.setattr(client.session, "get", get)
        await client._login_by_access_token("test-token", "1")
    await client._api_request("tracks/123")
    await client.get_downloadable("123", 2)
    for request in client.session.get.await_args_list:
        assert request.kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert not client.session.headers


def encoded_timeline(timeline, timescale="1"):
    xml = f'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
      <Representation id="FLAC,44100,16" codecs="flac" bandwidth="100">
        <SegmentTemplate initialization="init" media="segment-$Number$" timescale="{timescale}">
          <SegmentTimeline>{timeline}</SegmentTimeline>
        </SegmentTemplate>
      </Representation></AdaptationSet></Period></MPD>'''
    return base64.b64encode(xml.encode()).decode()


async def test_dash_default_first_segment():
    client = manifest_client()
    audio = client._parse_dash_manifest(encoded_timeline('<S d="1" r="1"/>'), ["FLAC"])
    assert audio["urls"] == ["init", "segment-1", "segment-2"]


@pytest.mark.parametrize("manifest", [
    "broken base64!",
    encoded_timeline(""),
    encoded_timeline('<S d="0"/>'),
    encoded_timeline('<S d="1"/>', timescale="0"),
])
async def test_invalid_dash_is_handled_as_unstreamable(manifest):
    with pytest.raises(NonStreamableError):
        TidalClient._parse_dash_manifest(manifest, ["FLAC"])


async def test_empty_segment_is_a_retryable_download_failure(tmp_path):
    client = manifest_client()
    audio = await client.get_downloadable("123", 2)
    response = MagicMock()
    response.content.iter_chunked.return_value.__aiter__.return_value = []
    client.session.get = MagicMock()
    client.session.get.return_value.__aenter__.return_value = response
    with pytest.raises(OSError, match="empty audio segment"):
        await audio.download(str(tmp_path / "track.flac"), lambda _: None)
    assert list(tmp_path.iterdir()) == []


def test_dash_prefers_lossless_even_if_aac_has_higher_bitrate():
    xml = base64.b64decode(encoded_timeline('<S d="1"/>')).decode()
    xml = xml.replace("</AdaptationSet>", '''
        <Representation id="AACLC" codecs="mp4a.40.2" bandwidth="320000"/>
        </AdaptationSet>''')
    manifest = base64.b64encode(xml.encode()).decode()
    audio = TidalClient._parse_dash_manifest(manifest, ["AACLC", "FLAC"])
    assert audio["format"] == "FLAC"
    assert audio["codecs"] == "flac"
