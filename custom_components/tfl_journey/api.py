"""Talk to TfL's API.

Error messages never include the URL, because it can hold a home address or API key.
"""

import asyncio
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .parsing import Place, parse_journeys, parse_place_choices, parse_statuses
from .planner import LONDON, LineStatus, Option

BASE_URL = "https://api.tfl.gov.uk"
TIMEOUT = aiohttp.ClientTimeout(total=30)
STATUS_CACHE_SECONDS = 60
FIRST_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 15 * 60


class TflError(Exception):
    """TfL could not be reached, or sent something we can't use."""


class NoJourneyError(TflError):
    """TfL found no journey."""


class KeyRefusedError(TflError):
    """TfL refused the API key."""


class RateLimitedError(TflError):
    """TfL asked us to slow down."""

    def __init__(self, retry_after: float) -> None:
        """Store how many seconds to wait."""
        super().__init__("TfL's request limit was reached")
        self.retry_after = retry_after


class PlaceUnclearError(TflError):
    """TfL needs a place narrowing down. `choices` is keyed start/destination/via."""

    def __init__(self, choices: dict[str, list[Place]]) -> None:
        """Store the suggestions for each unclear place."""
        super().__init__("TfL could not tell which place was meant")
        self.choices = choices


class TflClient:
    """A small TfL client, shared by every journey."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str | None) -> None:
        """Set up the client."""
        self._session = session
        self._api_key = api_key
        self._blocked_until = 0.0
        self._backoff = FIRST_BACKOFF_SECONDS
        self._status_lock = asyncio.Lock()
        self._status_cache: dict[
            tuple[str, str], tuple[float, list[LineStatus] | None]
        ] = {}

    async def check(self) -> None:
        """Make a cheap request, to test the connection and API key."""
        await self._get("/Line/Meta/Severity")

    async def journeys(
        self,
        start: str,
        destination: str,
        target: datetime,
        extra_params: Mapping[str, str],
    ) -> list[Option]:
        """Return the ways to reach the destination by the target time."""
        local = target.astimezone(LONDON)
        params = {
            "date": f"{local:%Y%m%d}",
            "time": f"{local:%H%M}",
            "timeIs": "Arriving",
            **extra_params,
        }
        path = f"/Journey/JourneyResults/{_quote(start)}/to/{_quote(destination)}"
        payload = await self._get(path, params)
        with _checking_reply():
            return parse_journeys(payload, target)

    async def live_statuses(self, lines: Iterable[str]) -> dict[str, list[LineStatus]]:
        """Return what TfL says about each line now. Unknown lines are left out."""
        return await self._statuses(lines, "")

    async def planned_statuses(
        self, lines: Iterable[str], start: datetime, end: datetime
    ) -> dict[str, list[LineStatus]]:
        """Return what TfL has planned for each line between two times."""
        dates = "/to/".join(
            f"{moment.astimezone(LONDON):%Y-%m-%dT%H:%M:%S}" for moment in (start, end)
        )
        return await self._statuses(lines, f"/{dates}")

    async def _statuses(
        self, lines: Iterable[str], dates: str
    ) -> dict[str, list[LineStatus]]:
        """Look up lines, sharing recent answers between journeys."""
        wanted = set(lines)
        # The lock lets journeys that refresh together share one lookup.
        async with self._status_lock:
            oldest = time.monotonic() - STATUS_CACHE_SECONDS
            self._status_cache = {
                key: cached
                for key, cached in self._status_cache.items()
                if cached[0] > oldest
            }
            missing = sorted(
                line for line in wanted if (line, dates) not in self._status_cache
            )
            if missing:
                path = f"/Line/{_quote(','.join(missing))}/Status{dates}"
                # The detail includes which stops a closure affects.
                payload = await self._get(path, {"detail": "true"})
                with _checking_reply():
                    found = parse_statuses(payload)
                fetched = time.monotonic()
                for line in missing:
                    self._status_cache[line, dates] = (fetched, found.get(line))
            replies = {line: self._status_cache[line, dates][1] for line in wanted}
        return {line: reply for line, reply in replies.items() if reply is not None}

    async def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        """Return TfL's decoded reply, or raise the error that explains it."""
        if (wait := self._blocked_until - time.monotonic()) > 0:
            raise RateLimitedError(wait)
        query = dict(params or {})
        if self._api_key:
            query["app_key"] = self._api_key
        payload: Any = None
        try:
            async with self._session.get(
                BASE_URL + path, params=query, timeout=TIMEOUT
            ) as response:
                status = response.status
                retry_after = response.headers.get("Retry-After", "")
                if status in (200, 300):
                    payload = await response.json(content_type=None)
                # TfL also answers 429, in plain text, when a key is wrong.
                elif status == 429 and "Invalid app_key" in await response.text():
                    status = 403
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise TflError(f"Could not reach TfL ({type(err).__name__})") from None

        if status == 429:
            raise self._back_off(retry_after)
        if status == 300:
            with _checking_reply():
                raise PlaceUnclearError(parse_place_choices(payload))
        if status != 200:
            raise self._error_for(status)
        self._backoff = FIRST_BACKOFF_SECONDS
        return payload

    def _back_off(self, retry_after: str) -> RateLimitedError:
        """Stop sending requests for a while, for longer each time."""
        wait = float(retry_after) if retry_after.isdecimal() else self._backoff
        self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
        self._blocked_until = time.monotonic() + wait
        return RateLimitedError(wait)

    def _error_for(self, status: int) -> TflError:
        """Return the error that explains a failed request."""
        if status in (401, 403) and self._api_key:
            return KeyRefusedError("TfL refused the API key")
        if status == 404:
            return NoJourneyError("TfL found no journey")
        return TflError(f"TfL replied with HTTP {status}")


def _quote(text: str) -> str:
    """Make text safe to use in a URL path."""
    # TfL can't find anything with a slash in it, even an escaped one.
    return quote(text.replace("/", " "), safe=",")


@contextmanager
def _checking_reply() -> Iterator[None]:
    """Raise a TflError if a reply isn't in the format we expect."""
    try:
        yield
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise TflError(f"TfL sent an unexpected reply ({type(err).__name__})") from None
