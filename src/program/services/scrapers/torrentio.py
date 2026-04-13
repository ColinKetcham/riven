"""Torrentio scraper module"""

import urllib.parse

from loguru import logger
from pydantic import BaseModel, Field
from requests import HTTPError

from program.media.item import Episode, MediaItem, Movie, Season, Show
from program.services.scrapers.base import ScraperService
from program.settings import settings_manager
from program.settings.models import TorrentioConfig
from program.utils.request import SmartSession


class TorrentioScrapeResponse(BaseModel):
    """Model for Torrentio scrape response"""

    class Stream(BaseModel):
        title: str
        info_hash: str | None = Field(default=None, alias="infoHash")
        url: str | None = None

        def get_info_hash(self) -> str | None:
            """Return infoHash directly, or extract it from a Torrentio resolve URL."""
            if self.info_hash:
                return self.info_hash
            # RD-filtered streams have no infoHash but embed it in the resolve URL:
            # /resolve/realdebrid/{key}/{infohash}/null/...
            if self.url:
                parts = self.url.rstrip("/").split("/")
                try:
                    rd_idx = parts.index("realdebrid")
                    candidate = parts[rd_idx + 2]  # skip the RD API key
                    if len(candidate) == 40 and all(c in "0123456789abcdef" for c in candidate):
                        return candidate
                except (ValueError, IndexError):
                    pass
            return None

    streams: list[Stream]


class Torrentio(ScraperService[TorrentioConfig]):
    """Scraper for `Torrentio`"""

    requires_imdb_id = True

    def __init__(self):
        super().__init__()

        self.settings = settings_manager.settings.scraping.torrentio
        self.timeout = self.settings.timeout or 15
        self._kitsu_id_cache: dict[str, str | None] = {}

        self.session = SmartSession(
            rate_limits=(
                {
                    "torrentio.strem.fun": {
                        "rate": 150 / 60,
                        "capacity": 150,
                    }  # 150 calls per minute
                }
                if self.settings.ratelimit
                else None
            ),
            retries=self.settings.retries,
            backoff_factor=0.3,
        )
        self.headers = {"User-Agent": "Mozilla/5.0"}
        self.proxies = (
            {"http": self.settings.proxy_url, "https": self.settings.proxy_url}
            if self.settings.proxy_url
            else None
        )

        self._initialize()

    def _get_kitsu_id(self, title: str, year: int | None) -> str | None:
        """Query the Kitsu API to find the anime entry matching title (and optionally year).

        Results are cached per (title, year) pair for the lifetime of the scraper instance.
        Returns the Kitsu string ID, or None if the lookup fails or finds no match.
        """
        cache_key = f"{title}:{year}"
        if cache_key in self._kitsu_id_cache:
            return self._kitsu_id_cache[cache_key]

        try:
            url = (
                f"https://kitsu.io/api/edge/anime"
                f"?filter[text]={urllib.parse.quote(title)}&page[limit]=5"
            )
            response = self.session.get(
                url, timeout=10, headers={"Accept": "application/vnd.api+json"}
            )
            if not response.ok:
                logger.debug(f"Kitsu lookup failed for '{title}': HTTP {response.status_code}")
                self._kitsu_id_cache[cache_key] = None
                return None

            entries = response.json().get("data", [])
            if not entries:
                logger.debug(f"Kitsu returned no results for '{title}'")
                self._kitsu_id_cache[cache_key] = None
                return None

            # Prefer an entry whose startDate matches the target year
            if year:
                for entry in entries:
                    start_date = entry.get("attributes", {}).get("startDate") or ""
                    if start_date.startswith(str(year)):
                        kitsu_id = entry["id"]
                        logger.debug(f"Kitsu match (year={year}) for '{title}': {kitsu_id}")
                        self._kitsu_id_cache[cache_key] = kitsu_id
                        return kitsu_id

            # Fall back to the first result
            kitsu_id = entries[0]["id"]
            logger.debug(f"Kitsu first-result match for '{title}': {kitsu_id}")
            self._kitsu_id_cache[cache_key] = kitsu_id
            return kitsu_id

        except Exception as e:
            logger.debug(f"Kitsu ID lookup exception for '{title}': {e}")
            self._kitsu_id_cache[cache_key] = None
            return None

    def _build_filter(self) -> str:
        """Return the filter string, appending the RD API key if configured and not already present."""
        filter_str = self.settings.filter
        rd = settings_manager.settings.downloaders.real_debrid
        if rd.enabled and rd.api_key and "realdebrid=" not in filter_str:
            filter_str = f"{filter_str}|realdebrid={rd.api_key}"
        return filter_str

    def validate(self) -> bool:
        """Validate the Torrentio settings."""

        if not self.settings.enabled:
            return False

        if not self.settings.url:
            logger.error("Torrentio URL is not configured and will not be used.")
            return False

        try:
            url = f"{self.settings.url}/{self._build_filter()}/manifest.json"

            response = self.session.get(
                url, timeout=10, headers=self.headers, proxies=self.proxies
            )

            return response.ok
        except Exception as e:
            logger.error(f"Torrentio failed to initialize: {e}")

            return False

    def run(self, item: MediaItem) -> dict[str, str]:
        """Scrape Torrentio with the given media item for streams"""

        try:
            return self.scrape(item)
        except HTTPError as http_err:
            if http_err.response.status_code == 429:
                logger.debug(
                    f"Torrentio rate limit exceeded for item: {item.log_string}"
                )
            else:
                logger.error(
                    f"Torrentio HTTP error for {item.log_string}: {str(http_err)}"
                )
        except Exception as e:
            logger.exception(f"Torrentio exception thrown: {str(e)}")

        return {}

    def scrape(self, item: MediaItem) -> dict[str, str]:
        """Wrapper for `Torrentio` scrape method"""

        identifier, scrape_type, imdb_id = self.get_stremio_identifier(item)

        if not imdb_id:
            return {}

        # For anime, use the Kitsu ID path which returns Nyaa/SubsPlease releases.
        # The regular series/tt:IMDBID path returns only a handful of results for anime.
        if item.is_anime:
            show = item.top_parent if isinstance(item, (Season, Episode)) else item
            # Determine the year of this particular season to pick the right Kitsu entry
            season_year: int | None = None
            if isinstance(item, Episode) and item.parent.aired_at:
                season_year = item.parent.aired_at.year
            elif isinstance(item, Season) and item.aired_at:
                season_year = item.aired_at.year
            elif hasattr(show, "aired_at") and show.aired_at:
                season_year = show.aired_at.year

            kitsu_id = self._get_kitsu_id(item.top_title, season_year)
            if kitsu_id:
                scrape_type = "anime"
                imdb_id = f"kitsu:{kitsu_id}"
                # Kitsu episode identifier is just ":EPISODE" (no season prefix)
                if isinstance(item, Episode):
                    identifier = f":{item.number}"
                elif not isinstance(item, Movie):
                    # Show or Season: use episode 1 as entry point
                    identifier = ":1"
                # Movie: leave identifier as None (no episode suffix for anime movies)
                logger.debug(
                    f"Using Kitsu path for {item.log_string}: kitsu:{kitsu_id}{identifier or ''}"
                )
            else:
                logger.debug(
                    f"Kitsu lookup failed for {item.log_string}, falling back to IMDB path"
                )

        url = (
            f"{self.settings.url}/{self._build_filter()}/stream/{scrape_type}/{imdb_id}"
        )

        if identifier:
            url += identifier

        response = self.session.get(
            f"{url}.json",
            timeout=self.timeout,
            headers=self.headers,
            proxies=self.proxies,
        )

        if not response.ok:
            logger.error(
                f"Torrentio request failed for {item.log_string} - Status Code: {response.status_code}"
            )
            response.raise_for_status()

        data = TorrentioScrapeResponse.model_validate(response.json())

        if not data.streams:
            logger.log("NOT_FOUND", f"No streams found for {item.log_string}")
            return {}

        torrents = dict[str, str]()

        for stream in data.streams:
            info_hash = stream.get_info_hash()
            if not info_hash:
                continue

            stream_title = stream.title.split("\n👤")[0]
            raw_title = stream_title.split("\n")[0]
            torrents[info_hash] = raw_title

        if torrents:
            logger.log(
                "SCRAPER", f"Found {len(torrents)} streams for {item.log_string}"
            )
        else:
            logger.log("NOT_FOUND", f"No streams found for {item.log_string}")

        return torrents
