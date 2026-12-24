"""Turn TfL's replies into planner objects.

The client turns errors such as KeyError into a TflError.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
import logging
from typing import Any

from .planner import (
    CLOSURES,
    LEVEL_BY_SEVERITY,
    LONDON,
    PART_CLOSURES,
    Leg,
    Level,
    LineStatus,
    Option,
)

_LOGGER = logging.getLogger(__name__)

STATION_SUFFIXES = (
    " Underground Station",
    " DLR Station",
    " Rail Station",
    " Station",
)


@dataclass(frozen=True)
class Place:
    value: str
    name: str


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
            places = {
                option["parameterValue"]: option["place"]["commonName"]
                for option in suggestions
            }
            choices[key] = [Place(value, name) for value, name in places.items()]
    return choices


def parse_journeys(payload: dict[str, Any], target: datetime) -> list[Option]:
    return [_parse_journey(journey, target) for journey in payload["journeys"]]


def parse_statuses(payload: list[dict[str, Any]]) -> dict[str, list[LineStatus]]:
    return {
        line["id"]: [_parse_status(status) for status in line["lineStatuses"]]
        for line in payload
    }


def _parse_status(status: dict[str, Any]) -> LineStatus:
    # Periods also have an "isNow" flag, but it's sometimes wrong.
    severity = status["statusSeverity"]
    return LineStatus(
        level=_level(severity),
        description=status["statusSeverityDescription"],
        reason=status.get("reason"),
        periods=tuple(
            (
                datetime.fromisoformat(period["fromDate"]),
                datetime.fromisoformat(period["toDate"]),
            )
            for period in status.get("validityPeriods") or []
        ),
        is_closure=severity in CLOSURES,
        closed_stops=_closed_stops(status)
        if severity in PART_CLOSURES
        else frozenset(),
    )


def _closed_stops(status: dict[str, Any]) -> frozenset[str]:
    """Return the IDs of the stops along a closure. TfL lists them in two places."""
    disruption = status.get("disruption") or {}
    stops = list(disruption.get("affectedStops") or [])
    for route in disruption.get("affectedRoutes") or []:
        entries = route.get("routeSectionNaptanEntrySequence") or []
        stops += [entry["stopPoint"] for entry in entries]
    return frozenset(stop["naptanId"] for stop in stops)


@cache  # so that an unknown severity is only logged once
def _level(severity: int) -> Level:
    if severity in LEVEL_BY_SEVERITY:
        return LEVEL_BY_SEVERITY[severity]
    _LOGGER.warning("TfL sent an unknown severity, %s; treating it as minor", severity)
    return Level.MINOR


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
        stops=_leg_stops(leg),
    )


def _leg_stops(leg: dict[str, Any]) -> frozenset[str]:
    """Return the IDs of a leg's stops, or none if any are missing."""
    passed = [
        stop.get("id") for stop in (leg.get("path") or {}).get("stopPoints") or []
    ]
    # The path starts after the first stop.
    stops = [leg["departurePoint"].get("naptanId"), *passed]
    return frozenset(stops) if passed and all(stops) else frozenset()


def _short_name(point: dict[str, Any]) -> str:
    name = point.get("commonName") or "?"
    for suffix in STATION_SUFFIXES:
        if name.endswith(suffix):
            return name.removesuffix(suffix)
    return name


def _both_readings(text: str) -> tuple[datetime, datetime]:
    """Return a London time in UTC, read as before and after the clocks go back.

    TfL sends no offset, so times in the repeated hour could be either.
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

    Prefer readings that match the trip's length, then arrive nearest the target.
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
