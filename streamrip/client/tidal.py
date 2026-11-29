import asyncio
import base64
import json
import logging
import re
import time
from uuid import uuid4
from xml.etree import ElementTree as ET

import aiohttp

from ..config import Config
from ..exceptions import NonStreamableError
from .client import Client
from .downloadable import TidalDownloadable

logger = logging.getLogger("streamrip")

BASE = "https://api.tidalhifi.com/v1"
TRACK_MANIFESTS_URL = "https://openapi.tidal.com/v2/trackManifests"
AUDIO_FORMATS = ("HEAACV1", "AACLC", "FLAC", "FLAC_HIRES")
QUALITY_NAMES = ("LOW", "HIGH", "LOSSLESS", "HI_RES_LOSSLESS")
AUTH_URL = "https://auth.tidal.com/v1/oauth2"

CLIENT_ID = base64.b64decode("ZlgySnhkbW50WldLMGl4VA==").decode("iso-8859-1")
CLIENT_SECRET = base64.b64decode(
    "MU5tNUFmREFqeHJnSkZKYktOV0xlQXlLR1ZHbUlOdVhQUExIVlhBdnhBZz0=",
).decode("iso-8859-1")
AUTH = aiohttp.BasicAuth(login=CLIENT_ID, password=CLIENT_SECRET)
STREAM_URL_REGEX = re.compile(
    r"#EXT-X-STREAM-INF:BANDWIDTH=\d+,AVERAGE-BANDWIDTH=\d+,CODECS=\"(?!jpeg)[^\"]+\",RESOLUTION=\d+x\d+\n(.+)"
)



class TidalClient(Client):
    """TidalClient."""

    source = "tidal"
    max_quality = 3

    def __init__(self, config: Config):
        self.logged_in = False
        self._login_lock = asyncio.Lock()
        self.global_config = config
        self.config = config.session.tidal
        self.rate_limiter = self.get_rate_limiter(
            config.session.downloads.requests_per_minute,
        )

    async def login(self):
        self.session = await self.get_session(
            verify_ssl=self.global_config.session.downloads.verify_ssl
        )
        c = self.config
        if not c.access_token:
            raise Exception("Access token not found in config.")

        self.token_expiry = float(c.token_expiry)
        self.refresh_token = c.refresh_token

        if self.token_expiry - time.time() < 86400:  # 1 day
            await self._refresh_access_token()
        else:
            await self._login_by_access_token(c.access_token, c.user_id)

        self.logged_in = True

    async def get_metadata(self, item_id: str, media_type: str) -> dict:
        """Send a request to the api for information.

        :param item_id:
        :type item_id: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :rtype: dict
        """
        assert media_type in (
            "track",
            "album",
            "playlist",
            "video",
            "artist",
        ), media_type

        url = f"{media_type}s/{item_id}"
        item = await self._api_request(url)
        if media_type in ("playlist", "album"):
            # TODO: move into new method and make concurrent
            resp = await self._api_request(f"{url}/items")
            total_items = resp.get("totalNumberOfItems")
            if total_items is None:
                total_items = item["numberOfTracks"]
            for offset in range(100, total_items, 100):
                items_resp = await self._api_request(f"{url}/items", {"offset": offset})
                resp["items"].extend(items_resp["items"])

            item["tracks"] = [item["item"] for item in resp["items"]]
        elif media_type == "artist":
            logger.debug("filtering eps")
            album_resp, ep_resp = await asyncio.gather(
                self._api_request(f"{url}/albums"),
                self._api_request(f"{url}/albums", params={"filter": "EPSANDSINGLES"}),
            )

            item["albums"] = album_resp["items"]
            item["albums"].extend(ep_resp["items"])
        elif media_type == "track":
            try:
                credits = await self._api_request(f"tracks/{item_id}/contributors")
                item["contributors"] = credits.get("items", [])
            except NonStreamableError as e:
                logger.warning("Tidal credits unavailable for track %s: %s", item_id, e)
                item["contributors"] = []
            if self.config.fetch_lyrics:
                try:
                    resp = await self._api_request(
                        f"tracks/{item_id!s}/lyrics", base="https://tidal.com/v1"
                    )

                    # Use unsynced lyrics for MP3, synced for others (FLAC, OPUS, etc)
                    if (
                        self.global_config.session.conversion.enabled
                        and self.global_config.session.conversion.codec.upper() == "MP3"
                    ):
                        item["lyrics"] = resp.get("lyrics") or ""
                    else:
                        item["lyrics"] = resp.get("subtitles") or resp.get("lyrics") or ""
                except (TypeError, NonStreamableError) as e:
                    logger.debug(f"No lyrics available for track {item_id}: {e}")
                    item["lyrics"] = ""
            else:
                item["lyrics"] = ""

        logger.debug(item)
        return item

    async def get_user_favorites(self, media_type: str, user_id: str = None) -> dict:
        """Get user favorites from Tidal API."""
        # Use authenticated user's ID if none provided
        if user_id is None:
            user_id = getattr(self.config, 'user_id', None)
            if not user_id:
                raise Exception("Tidal user not authenticated - cannot access favorites")
        
        if media_type == "tracks":
            resp = await self._api_request(f"users/{user_id}/favorites/tracks")
        elif media_type == "albums":
            resp = await self._api_request(f"users/{user_id}/favorites/albums")
        elif media_type == "artists":
            resp = await self._api_request(f"users/{user_id}/favorites/artists")
        elif media_type == "playlists":
            resp = await self._api_request(f"users/{user_id}/playlists")
        else:
            raise ValueError(f"Unsupported media type: {media_type}")
        
        # Standardize response format - extract items and convert Tidal's nested structure
        if "items" in resp and resp["items"]:
            # Extract the actual item from Tidal's {item: {...}} wrapper
            items = []
            for item in resp["items"]:
                if "item" in item:
                    # Add metadata from wrapper level if needed
                    actual_item = item["item"].copy()
                    if "created" in item:
                        actual_item["_favorited_at"] = item["created"]
                    items.append(actual_item)
                else:
                    items.append(item)
            return {"items": items}
        else:
            return {"items": []}

    async def search(self, media_type: str, query: str, limit: int = 100) -> list[dict]:
        """Search for a query.

        :param query:
        :type query: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :param limit: max is 100
        :type limit: int
        :rtype: dict
        """
        params = {
            "query": query,
            "limit": limit,
        }
        assert media_type in ("album", "track", "playlist", "video", "artist")
        resp = await self._api_request(f"search/{media_type}s", params=params)
        if resp["items"]:
            return [resp]
        return []

    async def get_downloadable(self, track_id: str, quality: int):
        # A non-adaptive manifest contains the best available requested format.
        quality = min(quality, self.max_quality)
        path = f"{TRACK_MANIFESTS_URL}/{track_id}"
        params = {
            "formats": AUDIO_FORMATS[:quality + 1],
            "usage": "PLAYBACK",
            "manifestType": "MPEG_DASH",
            "uriScheme": "DATA",
            "adaptive": "false",
        }
        headers = {
            **self._api_headers(),
            "Accept": "application/vnd.api+json",
            "x-playback-session-id": str(uuid4()),
        }
        resp = await self._request_with_retry(
            lambda: self.session.get(path, params=params, headers=headers), path
        )
        attrs = (resp.get("data") or {}).get("attributes") or {}
        if attrs.get("trackPresentation") != "FULL":
            raise NonStreamableError(f"Tidal did not offer the full track {track_id}")

        prefix, _, manifest = (attrs.get("uri") or "").partition(",")
        if prefix != "data:application/dash+xml;base64" or not manifest:
            raise NonStreamableError(f"Tidal returned an unsupported manifest for track {track_id}")

        formats = [fmt for fmt in params["formats"] if fmt in (attrs.get("formats") or [])]
        if not formats:
            raise NonStreamableError(f"No requested Tidal audio format returned for track {track_id}")
        audio = self._parse_dash_manifest(manifest, formats)
        audio_format = audio["format"]
        actual_quality = AUDIO_FORMATS.index(audio_format)
        codec = audio["codecs"].lower()
        valid_codec = codec == "flac" if actual_quality >= 2 else codec.startswith("mp4a.40.")
        if not valid_codec:
            raise NonStreamableError(f"Tidal manifest codec disagrees with {audio_format} for track {track_id}")
        if actual_quality < quality:
            message = (
                f"Tidal returned {QUALITY_NAMES[actual_quality]} instead of "
                f"{QUALITY_NAMES[quality]} for track {track_id}."
            )
            if not self.config.lower_quality_if_not_available:
                raise NonStreamableError(message)
            logger.warning(message)

        downloadable = TidalDownloadable(
            self.session,
            url=audio["urls"],
            codec=audio["codecs"],
            restrictions=None,
            quality=actual_quality,
        )
        downloadable.bit_depth = audio["bit_depth"]
        downloadable.sampling_rate = audio["sample_rate"] / 1000 if audio["sample_rate"] else None
        downloadable._size = audio["estimated_size"]
        return downloadable

    async def get_video_file_url(self, video_id: str) -> str:
        """Get the HLS video stream url.

        The stream is downloaded using ffmpeg for now.

        :param video_id:
        :type video_id: str
        :rtype: str
        """
        params = {
            "videoquality": "HIGH",
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        resp = await self._api_request(
            f"videos/{video_id}/playbackinfo", params=params
        )
        manifest = json.loads(base64.b64decode(resp["manifest"]).decode("utf-8"))
        async with self.session.get(manifest["urls"][0]) as resp:
            available_urls = await resp.json()
        available_urls.encoding = "utf-8"

        # Highest resolution is last
        *_, last_match = STREAM_URL_REGEX.finditer(available_urls.text)

        return last_match.group(1)

    @staticmethod
    def _parse_dash_manifest(manifest_b64: str, formats: list[str]) -> dict:
        """Read the selected audio representation and expand its segment timeline."""
        try:
            manifest_xml = base64.b64decode(manifest_b64, validate=True)
            root = ET.fromstring(manifest_xml)

            # Define XML namespace for DASH
            ns = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}

            if root.find(".//mpd:ContentProtection", ns) is not None:
                raise NonStreamableError("Tidal returned an unsupported encrypted DASH stream")
            if len(root.findall("mpd:Period", ns)) != 1:
                raise NonStreamableError("Expected one period in Tidal DASH manifest")
            # A quiet FLAC recording can have a lower bitrate than an AAC encode.
            # Rank the requested tiers first, then compare bitrate within a tier.
            candidates = []
            for rep in root.findall(".//mpd:Representation", ns):
                fmt = rep.get("id", "").split(",")[0]
                if fmt not in AUDIO_FORMATS and len(formats) == 1:
                    fmt = formats[0]
                if fmt in formats:
                    candidates.append((fmt, rep))
            if not candidates:
                raise NonStreamableError("No matching audio representation in Tidal DASH manifest")
            audio_format, representation = max(
                candidates,
                key=lambda pair: (AUDIO_FORMATS.index(pair[0]), int(pair[1].get("bandwidth", "0"))),
            )

            # Extract codec info
            codecs = representation.get("codecs")
            if not codecs:
                raise NonStreamableError("Tidal DASH representation is missing its codec")
            representation_id = representation.get("id", "")
            # TIDAL labels FLAC representations as format,sampleRate,bitDepth.
            fields = representation_id.split(",")
            bit_depth = int(fields[2]) if len(fields) == 3 and fields[2].isdigit() else None

            # Find SegmentTemplate
            segment_template = representation.find(".//mpd:SegmentTemplate", ns)
            if segment_template is None:
                raise NonStreamableError("No SegmentTemplate found in DASH manifest")

            # Get media URL template and initialization URL
            media_template = segment_template.get("media")
            initialization = segment_template.get("initialization")
            if not media_template or not initialization:
                raise NonStreamableError("Tidal DASH manifest is missing segment URLs.")
            start_number = int(segment_template.get("startNumber", "1"))

            # Get SegmentTimeline to determine number of segments
            timeline = segment_template.find("mpd:SegmentTimeline", ns)
            if timeline is None:
                raise NonStreamableError("No SegmentTimeline found in DASH manifest")

            segments = timeline.findall("mpd:S", ns)

            if not segments:
                raise NonStreamableError("Tidal DASH timeline contains no media segments")

            # Calculate total number of segments from timeline
            segment_urls = [initialization]
            segment_number = start_number

            duration_ticks = 0
            for seg in segments:
                repeat = int(seg.get("r", "0"))
                if repeat < 0:
                    raise NonStreamableError("Unsupported open-ended Tidal DASH timeline")
                num_segments = repeat + 1
                duration = int(seg.get("d", "0"))
                if duration <= 0:
                    raise NonStreamableError("Invalid Tidal DASH segment duration")
                duration_ticks += duration * num_segments

                for _ in range(num_segments):
                    # Replace $Number$ placeholder with actual segment number
                    url = media_template.replace("$Number$", str(segment_number))
                    segment_urls.append(url)
                    segment_number += 1

            if any("$" in url for url in segment_urls):
                raise NonStreamableError("Unsupported Tidal DASH URL template")
            # HEAD on the initialization segment only measures the MP4 header.
            timescale = int(segment_template.get("timescale", "1"))
            if timescale <= 0:
                raise NonStreamableError("Invalid Tidal DASH timescale")
            bandwidth = int(representation.get("bandwidth", "0"))
            return {
                "format": audio_format,
                "bit_depth": bit_depth,
                "sample_rate": int(representation.get("audioSamplingRate", "0")),
                "estimated_size": duration_ticks * bandwidth // (timescale * 8),
                "urls": segment_urls,
                "codecs": codecs,
            }

        except (ET.ParseError, ValueError) as e:
            raise NonStreamableError("Invalid Tidal DASH manifest") from e

    # ---------- Login Utilities ---------------

    async def _login_by_access_token(self, token: str, user_id: str):
        """Login using the access token.

        Used after the initial authorization.

        :param token: access token
        :param user_id: To verify that the user is correct
        """
        headers = {"authorization": f"Bearer {token}"}  # temporary
        async with self.session.get(
            "https://api.tidal.com/v1/sessions",
            headers=headers,
        ) as _resp:
            resp = await _resp.json()

        if resp.get("status", 200) != 200:
            raise Exception(f"Login failed {resp}")

        if str(resp.get("userId")) != str(user_id):
            raise Exception(f"User id mismatch {resp['userId']} v {user_id}")

        c = self.config
        c.user_id = resp["userId"]
        c.country_code = resp["countryCode"]
        c.access_token = token

    async def _get_login_link(self) -> str:
        data = {
            "client_id": CLIENT_ID,
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/device_authorization", data)

        if resp.get("status", 200) != 200:
            raise Exception(f"Device authorization failed {resp}")

        device_code = resp["deviceCode"]
        return f"https://{device_code}"

    def _api_headers(self):
        # The shared session also downloads media and artwork from CDN URLs.
        return {"Authorization": f"Bearer {self.config.access_token}"}

    async def _get_auth_status(self, device_code) -> tuple[int, dict[str, int | str]]:
        """Check if the user has logged in inside the browser.

        returns (status, authentication info)
        """
        data = {
            "client_id": CLIENT_ID,
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/token", data, AUTH, allow_http_errors=True)

        # Handle Tidal's response format
        if "status" in resp and resp["status"] != 200:
            if resp["status"] == 400 and resp.get("sub_status") == 1002:
                return 2, {}  # Authorization pending
            else:
                return 1, {}  # Error

        # Check if we got an error in standard OAuth error format
        if "error" in resp:
            if resp["error"] == "authorization_pending":
                return 2, {}  # Authorization pending (standard OAuth2 format)
            else:
                return 1, {}  # Other error

        # Success - extract token data
        ret = {}
        ret["user_id"] = resp["user"]["userId"]
        ret["country_code"] = resp["user"]["countryCode"]
        ret["access_token"] = resp["access_token"]
        ret["refresh_token"] = resp["refresh_token"]
        ret["token_expiry"] = resp["expires_in"] + time.time()
        return 0, ret

    async def _refresh_access_token(self):
        """Refresh the access token given a refresh token.

        The access token expires in a week, so it must be refreshed.
        Requires a refresh token.
        """
        data = {
            "client_id": CLIENT_ID,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/token", data, AUTH)

        if resp.get("status", 200) != 200:
            raise Exception("Refresh failed")

        c = self.config
        c.access_token = resp["access_token"]
        c.token_expiry = resp["expires_in"] + time.time()
        c.refresh_token = resp.get("refresh_token", c.refresh_token)
        self.refresh_token = c.refresh_token
        saved = self.global_config.file.tidal
        saved.access_token = c.access_token
        saved.refresh_token = c.refresh_token
        saved.token_expiry = c.token_expiry
        self.global_config.file.set_modified()
        self.global_config.save_file()

    async def _get_device_code(self) -> tuple[str, str]:
        """Get the device code that will be used to log in on the browser."""
        if not hasattr(self, "session"):
            self.session = await self.get_session()

        data = {
            "client_id": CLIENT_ID,
            "scope": "r_usr+w_usr+w_sub",
        }
        resp = await self._api_post(f"{AUTH_URL}/device_authorization", data)

        if resp.get("status", 200) != 200:
            raise Exception(f"Device authorization failed {resp}")

        return resp["deviceCode"], resp["verificationUriComplete"]

    # ---------- API Request Utilities ---------------

    async def _api_post(self, url, data, auth: aiohttp.BasicAuth | None = None, allow_http_errors: bool = False) -> dict:
        """Post to the Tidal API with retry logic for rate limiting."""
        return await self._request_with_retry(
            lambda: self.session.post(url, data=data, auth=auth),
            f"POST {url}",
            allow_http_errors=allow_http_errors
        )

    async def _api_request(self, path: str, params=None, base: str = BASE) -> dict:
        """Handle Tidal API requests with retry logic for rate limiting."""
        if params is None:
            params = {}

        params["countryCode"] = self.config.country_code
        params.setdefault("limit", 100)

        return await self._request_with_retry(
            lambda: self.session.get(f"{base}/{path}", params=params, headers=self._api_headers()),
            path
        )

    async def _request_with_retry(self, request_func, name: str, max_retries: int = 3, allow_http_errors: bool = False) -> dict:
        """Generic retry logic for API requests.

        Args:
            request_func: Function that returns an aiohttp request
            name: Name of the request for logging
            max_retries: Maximum number of retries
            allow_http_errors: If True, don't raise on HTTP errors (for OAuth polling)
        """
        for attempt in range(max_retries + 1):
            async with self.rate_limiter:
                async with await request_func() as resp:
                    # Handle error responses (unless OAuth polling where errors are expected)
                    if not allow_http_errors:
                        if resp.status == 404:
                            raise NonStreamableError("TIDAL: Not found")

                        if resp.status == 401:
                            raise NonStreamableError("TIDAL: Unauthorized - may be due to geo restrictions or quality not available with current subscription")

                        if resp.status == 429:
                            # Rate limiting - retry with backoff
                            if attempt == max_retries:
                                resp.raise_for_status()

                            retry_after = resp.headers.get('Retry-After', '2')
                            try:
                                wait_time = min(int(retry_after), 60)
                            except ValueError:
                                wait_time = min(2 ** attempt, 60)

                            logger.warning(f"Rate limited on {name}, waiting {wait_time}s")
                            await asyncio.sleep(wait_time)
                            continue

                        # Catch any other HTTP errors (500, 403, etc.)
                        resp.raise_for_status()

                    json_data = await resp.json()
                    return json_data

        raise Exception(f"Failed request after {max_retries} retries")
