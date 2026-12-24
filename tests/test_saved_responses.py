"""Test against real TfL replies, saved on 24 December 2026 and trimmed."""

from datetime import UTC, datetime, time, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant.common import load_json_value_fixture
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tfl_journey.api import TflClient
from custom_components.tfl_journey.parsing import (
    parse_journeys,
    parse_place_choices,
    parse_statuses,
)
from custom_components.tfl_journey.planner import Level, Option, TimeSettings, Timetable

WEEKDAY = datetime(2027, 1, 6, 9, 30, tzinfo=UTC)
CHRISTMAS = datetime(2026, 12, 25, 9, 30, tzinfo=UTC)


def usable_options(options: list[Option], target: datetime) -> list[Option]:
    """Return the trips a timetable keeps."""
    settings = TimeSettings(time(9, 30), *[timedelta(0)] * 4)
    return list(Timetable.from_options(options, target, settings).options)


async def test_weekday() -> None:
    """A normal reply gives usable options."""
    options = parse_journeys(load_json_value_fixture("weekday.json"), WEEKDAY)
    assert usable_options(options, WEEKDAY) == options
    assert [f"{option.depart:%H:%M}" for option in options] == [
        "09:05",
        "09:08",
        "09:10",
    ]
    assert options[0].route == "Stratford > Jubilee > Waterloo"
    assert options[0].lines == {"jubilee": "Jubilee"}


async def test_christmas_day() -> None:
    """TfL offers trips from the night before, and none are usable."""
    options = parse_journeys(load_json_value_fixture("christmas.json"), CHRISTMAS)
    assert len(options) == 3
    assert usable_options(options, CHRISTMAS) == []


async def test_unclear_place() -> None:
    """Only the unclear place is asked about, best match first."""
    choices = parse_place_choices(load_json_value_fixture("unclear.json"))
    assert list(choices) == ["destination"]
    assert choices["destination"][0].value == "1000254"
    assert choices["destination"][0].name == "Waterloo (London), London Waterloo"


async def test_overnight_closure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Closed lines are severe only if you leave before they reopen."""
    aioclient_mock.get(
        "https://api.tfl.gov.uk/Line/district,jubilee,notaline/Status?detail=true",
        json=load_json_value_fixture("overnight.json"),
    )
    client = TflClient(async_get_clientsession(hass), None)
    statuses = await client.live_statuses(["jubilee", "district", "notaline"])
    assert set(statuses) == {"jubilee", "district"}
    (closure,) = [
        status for status in statuses["jubilee"] if status.level is Level.SEVERE
    ]
    assert closure.description == "Service Closed"
    assert closure.is_closure

    target = datetime(2026, 12, 24, 9, tzinfo=UTC)

    assert closure.applies(datetime(2026, 12, 24, 4, tzinfo=UTC), target)
    assert not closure.applies(datetime(2026, 12, 24, 8, tzinfo=UTC), target)


async def test_planned_closure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The dated lookup shows Christmas Day's closure."""
    aioclient_mock.get(
        "https://api.tfl.gov.uk/Line/central,jubilee/Status"
        "/2026-12-25T08:00:00/to/2026-12-25T09:30:00?detail=true",
        json=load_json_value_fixture("planned.json"),
    )
    client = TflClient(async_get_clientsession(hass), None)
    start = datetime(2026, 12, 25, 8, tzinfo=UTC)
    statuses = await client.planned_statuses(["central", "jubilee"], start, CHRISTMAS)
    assert [
        status.description
        for status in statuses["jubilee"]
        if status.level is Level.SEVERE and status.applies(start, CHRISTMAS)
    ] == ["Planned Closure"]


async def test_part_closure() -> None:
    """A closed branch matters only to trips along it, not past the end of it."""
    saved = load_json_value_fixture("part_closure.json")
    (closure,) = parse_statuses(saved["statuses"])["district"]
    assert closure.level is Level.SEVERE
    (through,) = parse_journeys(saved["through"], WEEKDAY)
    (olympia,) = parse_journeys(saved["olympia"], WEEKDAY)
    # Both use Earl's Court, where the closure starts.
    assert closure.closed_stops & through.stops_on("district") == {"940GZZLUECT"}
    assert closure.misses(through.stops_on("district"))
    assert not closure.misses(olympia.stops_on("district"))
