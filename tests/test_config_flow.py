"""Test setting up through the UI."""

from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigSubentryFlowManager,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry, get_schema_suggested_value

from custom_components.tfl_journey.const import DOMAIN

from .conftest import WEDNESDAY, SetUp, journey_data
from .fake_tfl import FakeTfl, journey

ADVANCED = {
    "spare_time": 0,
    "extra_minor": 5,
    "extra_severe": 15,
    "watch_window": 120,
    "modes": [],
    "backup_modes": [],
    "shortest_bus": 0,
    "preference": "least_time",
    "walking_speed": "average",
}


def details(**changes: Any) -> dict[str, Any]:
    """Return a filled-in journey form."""
    advanced = ADVANCED | changes.pop("advanced", {})
    return {
        "name": "Work",
        "start": "Home",
        "destination": "Beeton",
        "arrive_by": "09:00:00",
        "advanced": advanced,
        **changes,
    }


@pytest.fixture(autouse=True)
def morning(freezer: FrozenDateTimeFactory) -> None:
    """Start early on a weekday."""
    freezer.move_to(f"{WEDNESDAY} 03:00")


@pytest.fixture
def subentries(hass: HomeAssistant) -> ConfigSubentryFlowManager:
    """Return the subentry flows."""
    return hass.config_entries.subentries


async def start(
    subentries: ConfigSubentryFlowManager, entry: MockConfigEntry, **context: Any
) -> str:
    """Open the journey form and return its flow ID."""
    context = context or {"source": SOURCE_USER}
    result = await subentries.async_init((entry.entry_id, "journey"), context=context)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "details"
    return result["flow_id"]


async def test_shared_settings(hass: HomeAssistant, tfl: FakeTfl) -> None:
    """The integration is added once, and its settings can be changed."""
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(result["flow_id"], {"api_key": "key"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.data == {"api_key": "key", "normal_refresh": 30, "watch_refresh": 5}
    await hass.async_block_till_done()

    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["reason"] == "single_instance_allowed"

    context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    result = await flows.async_init(DOMAIN, context=context)
    assert result["step_id"] == "shared"
    new = {"normal_refresh": 20, "watch_refresh": 2}
    result = await flows.async_configure(result["flow_id"], new)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == new
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("status", "error"),
    [(403, "key_refused"), (429, "rate_limited"), (500, "cannot_connect")],
)
async def test_shared_settings_errors(
    hass: HomeAssistant, tfl: FakeTfl, status: int, error: str
) -> None:
    """Problems with the key or connection are explained."""
    tfl.journey_status = status
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(result["flow_id"], {"api_key": "key"})
    assert result["errors"] == {"base": error}


async def test_add_journey(
    hass: HomeAssistant,
    tfl: FakeTfl,
    set_up: SetUp,
    subentries: ConfigSubentryFlowManager,
) -> None:
    """A journey is confirmed with its real route, then starts working."""
    entry = await set_up()
    flow = await start(subentries, entry)
    result = await subentries.async_configure(flow, details(name="Gym"))
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "start": "1 Private Road",
        "destination": "Beeton",
        "route": "Aville > District > Beeton",
        "minutes": "49",
        "leave": "08:10",
        "arrive": "08:59",
        "date": "Wed 6 Jan",
    }
    assert len(entry.subentries) == 1

    tfl.journey_calls.clear()
    result = await subentries.async_configure(flow, {"next_step_id": "save"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert len(tfl.journey_calls) == 2, "should reload once, fetching each journey once"
    assert len(entry.subentries) == 2
    saved = list(entry.subentries.values())[-1].data
    assert (saved["start"], saved["start_name"]) == ("zone.home", "Home")
    assert hass.states.get("sensor.gym_leave_by").state == "2027-01-06T08:10:00+00:00"
    assert hass.states.get("sensor.work_leave_by").state != "unavailable"


async def test_unclear_place(
    tfl: FakeTfl, set_up: SetUp, subentries: ConfigSubentryFlowManager
) -> None:
    """An unclear place gives a pick list, then a confirmation."""

    def option(value: str, name: str, quality: int) -> dict[str, Any]:
        place = {"commonName": name}
        return {"parameterValue": value, "place": place, "matchQuality": quality}

    tfl.unclear = {
        "toLocationDisambiguation": {
            "matchStatus": "list",
            "disambiguationOptions": [
                option("1", "Unlikely", 100),
                option("2", "Likely", 900),
            ],
        },
        "fromLocationDisambiguation": {"matchStatus": "identified"},
        "viaLocationDisambiguation": {"matchStatus": "empty"},
    }
    entry = await set_up()
    flow = await start(subentries, entry)
    result = await subentries.async_configure(flow, details(destination="Unclear"))
    assert result["step_id"] == "pick"
    ((key, selector),) = result["data_schema"].schema.items()
    assert key == "destination"
    assert [choice["label"] for choice in selector.config["options"]] == [
        "Likely",
        "Unlikely",
    ]
    result = await subentries.async_configure(flow, {"destination": "2"})
    assert result["step_id"] == "confirm"
    await subentries.async_configure(flow, {"next_step_id": "save"})
    saved = list(entry.subentries.values())[-1].data
    assert saved["destination"] == "2"
    assert saved["destination_name"] == "Likely"


async def test_place_not_recognised(
    tfl: FakeTfl, set_up: SetUp, subentries: ConfigSubentryFlowManager
) -> None:
    """A place with no suggestions gets an error beside it."""
    tfl.unclear = {"toLocationDisambiguation": {"matchStatus": "notidentified"}}
    flow = await start(subentries, await set_up())
    result = await subentries.async_configure(flow, details(destination="Unclear"))
    assert result["step_id"] == "details"
    assert result["errors"] == {"destination": "place_not_found"}


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, "no_route"), (500, "cannot_connect"), (429, "rate_limited")],
)
async def test_journey_errors_can_be_fixed(
    tfl: FakeTfl,
    set_up: SetUp,
    subentries: ConfigSubentryFlowManager,
    status: int,
    error: str,
) -> None:
    """Errors are explained and the form keeps what was typed."""
    flow = await start(subentries, await set_up())
    tfl.journey_status = status
    result = await subentries.async_configure(flow, details(destination="Typed"))
    assert result["errors"] == {"base": error}
    schema = result["data_schema"].schema
    assert get_schema_suggested_value(schema, "destination") == "Typed"


async def test_destination_starts_empty(
    set_up: SetUp, subentries: ConfigSubentryFlowManager
) -> None:
    """Leaving the destination out is explained."""
    flow = await start(subentries, await set_up())
    form = details()
    del form["destination"]
    result = await subentries.async_configure(flow, form)
    assert result["errors"] == {"destination": "destination_missing"}


async def test_zones_with_the_same_name(
    hass: HomeAssistant,
    tfl: FakeTfl,
    set_up: SetUp,
    subentries: ConfigSubentryFlowManager,
) -> None:
    """Zones that share a name can be told apart."""
    for number, latitude in ((1, 51.5), (2, 51.6)):
        hass.states.async_set(
            f"zone.gym_{number}",
            "0",
            {"latitude": latitude, "longitude": 0.1, "friendly_name": "Gym"},
        )
    entry = await set_up()
    flow = await start(subentries, entry)
    form = details(destination="Gym (zone.gym_1)")
    result = await subentries.async_configure(flow, form)
    assert result["step_id"] == "confirm"
    assert "51.5,0.1" in tfl.journey_calls[-1].path
    await subentries.async_configure(flow, {"next_step_id": "save"})
    assert list(entry.subentries.values())[-1].data["destination"] == "zone.gym_1"


async def test_same_start_and_end(
    set_up: SetUp, subentries: ConfigSubentryFlowManager
) -> None:
    """The same place twice is caught without asking TfL."""
    flow = await start(subentries, await set_up())
    result = await subentries.async_configure(flow, details(destination="Home"))
    assert result["errors"] == {"destination": "same_place"}


async def test_adding_when_nothing_runs_tomorrow(
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    subentries: ConfigSubentryFlowManager,
) -> None:
    """On Christmas Eve, the confirmation uses the next day with trains."""
    freezer.move_to("2026-12-24 12:00")
    entry = await set_up()
    tfl.journeys = [journey("2026-12-26T08:00:00", "2026-12-26T08:50:00", "district")]
    flow = await start(subentries, entry)
    result = await subentries.async_configure(flow, details())
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["date"] == "Sat 26 Dec"


async def test_change_journey(
    hass: HomeAssistant,
    tfl: FakeTfl,
    set_up: SetUp,
    subentries: ConfigSubentryFlowManager,
) -> None:
    """A journey can be changed, going back once from the confirmation."""
    entry = await set_up(
        journey_data(max_walking_minutes=20, via="Ceeham", via_name="Ceeham")
    )
    (subentry,) = entry.subentries.values()
    context = {"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id}
    flow = await start(subentries, entry, **context)
    form = details(name="Office")
    result = await subentries.async_configure(flow, form)
    result = await subentries.async_configure(flow, {"next_step_id": "details"})
    assert result["step_id"] == "details"
    form["advanced"] |= {
        "spare_time": 7,
        "backup_modes": ["bus"],
        "shortest_bus": 10,
    }
    await subentries.async_configure(flow, form)
    result = await subentries.async_configure(flow, {"next_step_id": "save"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert subentry.title == "Office"
    assert subentry.data["spare_time"] == 7
    assert subentry.data["backup_modes"] == ["bus"]
    assert subentry.data["shortest_bus"] == 10
    # The form shows names, but an unchanged place keeps its TfL code.
    assert subentry.data["destination"] == "940GZZLUAAA"
    # Emptied boxes are cleared.
    assert subentry.data["destination_name"] == "Beeton"
    assert "via" not in subentry.data
    assert "max_walking_minutes" not in subentry.data
    assert hass.states.get("number.work_spare_time").state == "7"
