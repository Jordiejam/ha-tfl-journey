"""Talk to TfL's API and turn its replies into planner objects.

Error messages never include the URL, because it can hold a home address or API key.
"""

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .planner import CLOSURES, LEVEL_BY_SEVERITY, LONDON, Leg, Level, LineStatus, Option

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://api.tfl.gov.uk"
TIMEOUT = aiohttp.ClientTimeout(total=30)
STATUS_CACHE_SECONDS = 60
FIRST_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 15 * 60

STATION_SUFFIXES = (
    " Underground Station",
    " DLR Station",
    " Rail Station",
    " Station",
)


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


@dataclass(frozen=True)
class Place:
    """A place TfL suggested."""

    value: str
    name: str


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
            tuple[str, str], tuple[float, list[dict[str, Any]] | None]
        ] = {}
        self._unknown_severities: set[int] = set()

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
        try:
            return parse_journeys(payload, target)
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise _unexpected_reply(err) from None

    async def live_statuses(
        self, lines: Iterable[str], now: datetime, leave: datetime, target: datetime
    ) -> dict[str, LineStatus]:
        """Return each line's status between now and the target.

        Closures that end before you leave don't count, such as the overnight one.
        Lines TfL doesn't know are left out.
        """
        return await self._statuses(lines, "", now, leave, target)

    async def planned_statuses(
        self, lines: Iterable[str], start: datetime, target: datetime
    ) -> dict[str, LineStatus]:
        """Return each line's planned status for a trip later on."""
        dates = "/to/".join(
            f"{moment.astimezone(LONDON):%Y-%m-%dT%H:%M:%S}"
            for moment in (start, target)
        )
        return await self._statuses(lines, f"/{dates}", start, start, target)

    async def _statuses(
        self,
        lines: Iterable[str],
        dates: str,
        start: datetime,
        leave: datetime,
        end: datetime,
    ) -> dict[str, LineStatus]:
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
                payload = await self._get(path)
                try:
                    found = {line["id"]: line["lineStatuses"] for line in payload}
                except (KeyError, TypeError) as err:
                    raise _unexpected_reply(err) from None
                fetched = time.monotonic()
                for line in missing:
                    self._status_cache[line, dates] = (fetched, found.get(line))
            replies = {line: self._status_cache[line, dates][1] for line in wanted}
        try:
            return {
                line: self._worst_status(reply, start, leave, end)
                for line, reply in replies.items()
                if reply is not None
            }
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise _unexpected_reply(err) from None

    async def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        """Make one request and return the decoded reply."""
        if (wait := self._blocked_until - time.monotonic()) > 0:
            raise RateLimitedError(wait)
        query = dict(params or {})
        if self._api_key:
            query["app_key"] = self._api_key
        payload = None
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
            wait = float(retry_after) if retry_after.isdecimal() else self._backoff
            self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
            self._blocked_until = time.monotonic() + wait
            raise RateLimitedError(wait)
        if status in (401, 403) and self._api_key:
            raise KeyRefusedError("TfL refused the API key")
        if status == 404:
            raise NoJourneyError("TfL found no journey")
        if status == 300:
            try:
                raise PlaceUnclearError(parse_place_choices(payload))
            except (AttributeError, KeyError, TypeError) as err:
                raise _unexpected_reply(err) from None
        if status != 200:
            raise TflError(f"TfL replied with HTTP {status}")
        self._backoff = FIRST_BACKOFF_SECONDS
        return payload

    def _worst_status(
        self,
        statuses: list[dict[str, Any]],
        start: datetime,
        leave: datetime,
        end: datetime,
    ) -> LineStatus:
        """Return the worst of a line's statuses that matter for a trip."""
        return max(
            (
                self._parse_status(status)
                for status in statuses
                if _applies(
                    status,
                    max(start, leave)
                    if status["statusSeverity"] in CLOSURES
                    else start,
                    end,
                )
            ),
            key=lambda status: status.level,
            default=LineStatus(Level.NONE, "Good Service"),
        )

    def _parse_status(self, status: dict[str, Any]) -> LineStatus:
        """Turn one of TfL's statuses into ours."""
        severity = status["statusSeverity"]
        level = LEVEL_BY_SEVERITY.get(severity)
        if level is None:
            level = Level.MINOR
            if severity not in self._unknown_severities:
                self._unknown_severities.add(severity)
                _LOGGER.warning(
                    "TfL sent an unknown severity, %s; treating it as minor", severity
                )
        return LineStatus(
            level, status["statusSeverityDescription"], status.get("reason")
        )


def _quote(text: str) -> str:
    """Make text safe to use in a URL path."""
    # TfL can't find anything with a slash in it, even an escaped one.
    return quote(text.replace("/", " "), safe=",")


def _applies(status: dict[str, Any], start: datetime, end: datetime) -> bool:
    """Return whether a status overlaps a period.

    TfL also lists problems that are over or haven't started. Its "isNow" flag is
    sometimes wrong, so compare the dates. Most statuses with no problem have none.
    """
    periods = status.get("validityPeriods") or []
    return not periods or any(
        datetime.fromisoformat(period["fromDate"]) < end
        and datetime.fromisoformat(period["toDate"]) > start
        for period in periods
    )


def _unexpected_reply(err: Exception) -> TflError:
    """Return an error for a reply that doesn't look as expected."""
    return TflError(f"TfL sent an unexpected reply ({type(err).__name__})")


def parse_place_choices(payload: dict[str, Any]) -> dict[str, list[Place]]:
    """Return TfL's suggestions for each unclear place, best first.

    A place TfL didn't recognise at all gets an empty list.
    """
    choices = {}
    for key, field in (
        ("start", "fromLocationDisambiguation"),
        ("destination", "toLocationDisambiguation"),
        ("via", "viaLocationDisambiguation"),
    ):
        result = payload.get(field) or {}
        suggestions = sorted(
            result.get("disambiguationOptions") or [],
            key=lambda option: option.get("matchQuality", 0),
            reverse=True,
        )
        if suggestions or result.get("matchStatus") == "notidentified":
            # A dict drops repeats and keeps the order.
            places = {
                option["parameterValue"]: option["place"]["commonName"]
                for option in suggestions
            }
            choices[key] = [Place(value, name) for value, name in places.items()]
    return choices


def parse_journeys(payload: dict[str, Any], target: datetime) -> list[Option]:
    """Turn a Journey Planner reply into options."""
    return [_parse_journey(journey, target) for journey in payload["journeys"]]


def _parse_journey(journey: dict[str, Any], target: datetime) -> Option:
    depart, arrive = _trip_times(
        journey["startDateTime"],
        journey["arrivalDateTime"],
        journey["duration"],
        target,
    )
    legs = []
    earliest = depart
    for leg in journey["legs"]:
        legs.append(_parse_leg(leg, earliest))
        earliest = legs[-1].arrive
    return Option(depart, arrive, journey["duration"], tuple(legs))


def _parse_leg(leg: dict[str, Any], earliest: datetime) -> Leg:
    lines = {
        line["id"]: line.get("name") or line["id"]
        for option in leg.get("routeOptions") or []
        if (line := option.get("lineIdentifier"))
    }
    depart = _first_after(leg["departureTime"], earliest)
    return Leg(
        mode=leg["mode"]["id"],
        minutes=leg["duration"],
        depart=depart,
        arrive=_first_after(leg["arrivalTime"], depart),
        origin=_short_name(leg["departurePoint"]),
        destination=_short_name(leg["arrivalPoint"]),
        lines=lines,
        summary=(leg.get("instruction") or {}).get("summary") or "",
    )


def _short_name(point: dict[str, Any]) -> str:
    """Return a stop's name without "Underground Station" and the like."""
    name = point.get("commonName") or "?"
    for suffix in STATION_SUFFIXES:
        if name.endswith(suffix):
            return name.removesuffix(suffix)
    return name


def _both_readings(text: str) -> tuple[datetime, datetime]:
    """Return a TfL time in UTC, read as before and after an autumn clock change.

    TfL sends London time with no offset. The two only differ for times in the hour
    that happens twice, when the clocks go back.
    """
    local = datetime.fromisoformat(text).replace(tzinfo=LONDON)
    return local.astimezone(UTC), local.replace(fold=1).astimezone(UTC)


def _first_after(text: str, earliest: datetime) -> datetime:
    """Return the first reading of a time that isn't before `earliest`."""
    first, second = _both_readings(text)
    return first if first >= earliest else second


def _trip_times(
    start: str, end: str, minutes: int, target: datetime
) -> tuple[datetime, datetime]:
    """Return a trip's start and end in UTC.

    When the clocks go back, pick the reading that matches the trip's length, then
    the one that arrives nearest the target without being late.
    """
    length = timedelta(minutes=minutes)
    return min(
        (
            (depart, arrive)
            for depart in _both_readings(start)
            for arrive in _both_readings(end)
        ),
        key=lambda trip: (
            abs(trip[1] - trip[0] - length),
            trip[1] > target,
            abs(target - trip[1]),
        ),
    )
