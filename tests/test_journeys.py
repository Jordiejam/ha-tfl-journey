"""Test journeys running in Home Assistant."""

from datetime import timedelta
import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator

from .conftest import WEDNESDAY, MoveTo, SetUp, journey_data
from .fake_tfl import (
    CLOSED,
    MINOR_DELAYS,
    PART_CLOSURE,
    PLANNED_CLOSURE,
    SEVERE_DELAYS,
    FakeTfl,
    journey,
)

LEAVE = "sensor.work_leave_by"
STATUS = "sensor.work_status"
DISRUPTED = "binary_sensor.work_disrupted"
REASON = "sensor.work_disruption_reason"


def value(hass: HomeAssistant, entity_id: str) -> str:
    """Return an entity's state."""
    state = hass.states.get(entity_id)
    assert state, f"{entity_id} is missing"
    return state.state


def london(hass: HomeAssistant, entity_id: str) -> str:
    """Return a timestamp entity as London day and time."""
    moment = dt_util.parse_datetime(value(hass, entity_id))
    assert moment
    return f"{dt_util.as_local(moment):%d %H:%M}"


async def call(
    hass: HomeAssistant, domain: str, service: str, entity_id: str, **data: Any
) -> None:
    """Call a service on an entity."""
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


async def test_normal_weekday(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Everything is filled in when nothing is wrong."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.trips = [("08:00", "08:50", "c2c"), ("08:20", "08:55", "district", "jubilee")]
    await set_up()

    assert london(hass, LEAVE) == "06 08:20"
    assert value(hass, "sensor.work_journey_time") == "35"
    assert london(hass, "sensor.work_arrival") == "06 08:55"
    assert value(hass, "sensor.work_route") == "Aville > District > Jubilee > Beeton"
    assert value(hass, STATUS) == "good_service"
    assert value(hass, DISRUPTED) == "off"
    assert value(hass, "time.work_arrive_by") == "09:00:00"

    route = hass.states.get("sensor.work_route").attributes
    assert [leg["mode"] for leg in route["legs"]] == ["walking", "tube", "tube"]
    assert route["alternatives"][0]["route"] == "Aville > c2c > Beeton"
    leave = hass.states.get(LEAVE).attributes
    assert leave["spare_minutes"] == 0
    assert leave["disruption_minutes"] == 0

    url = tfl.journey_calls[0]
    assert url.path == "/Journey/JourneyResults/51.111,-0.222/to/940GZZLUAAA"
    assert url.query["date"] == "20270106"
    assert url.query["time"] == "0900"
    assert url.query["timeIs"] == "Arriving"
    assert "app_key" not in url.query


async def test_all_request_settings_are_sent(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Every advanced choice reaches TfL."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    await set_up(
        journey_data(
            via="AB1 2CD",
            modes=["tube", "bus"],
            preference="least_walking",
            walking_speed="fast",
            max_walking_minutes=10,
        ),
        api_key="secret",
    )
    query = tfl.journey_calls[0].query
    assert query["via"] == "AB1 2CD"
    assert query["mode"] == "tube,bus"
    assert query["journeyPreference"] == "LeastWalking"
    assert query["walkingSpeed"] == "Fast"
    assert query["maxWalkingMinutes"] == "10"
    assert query["app_key"] == "secret"


async def test_christmas_day(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Trips from the night before are rejected."""
    freezer.move_to("2026-12-24 12:00")
    tfl.journeys = [journey("2026-12-24T23:00:00", "2026-12-24T23:50:00", "district")]
    await set_up()
    assert value(hass, LEAVE) == "unknown"
    assert value(hass, STATUS) == "no_service"
    assert value(hass, DISRUPTED) == "on"


async def test_404_while_running(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """TfL finding no journey means no service, not a failure."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.journey_status = 404
    await set_up()
    assert value(hass, LEAVE) == "unknown"
    assert value(hass, STATUS) == "no_service"


async def test_overnight_closure_then_watch_window(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """Service Closed is ignored overnight, but severe in the watch window."""
    freezer.move_to(f"{WEDNESDAY} 06:20")
    tfl.severities = {"district": CLOSED}
    tfl.trips = [("08:30", "08:58", "district")]
    await set_up()
    assert london(hass, LEAVE) == "06 08:30"
    assert value(hass, STATUS) == "good_service"
    assert value(hass, DISRUPTED) == "off"
    assert tfl.status_calls[-1].path == (
        "/Line/district/Status/2027-01-06T08:30:00/to/2027-01-06T09:00:00"
    )

    # The window opens at 06:30, sooner than the usual 30 minute refresh.
    await move_to(f"{WEDNESDAY} 06:30:20")
    assert london(hass, LEAVE) == "06 08:15"
    assert value(hass, STATUS) == "severe_disruption"
    assert value(hass, DISRUPTED) == "on"
    attributes = hass.states.get(STATUS).attributes
    assert attributes["reason"] == "Something about district"
    assert attributes["lines"] == {"District": "Described by TfL"}
    assert hass.states.get(LEAVE).attributes["disruption_minutes"] == 15


async def test_planned_closure_shows_early(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """A planned closure shows before the watch window, without extra time."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    tfl.planned = {"district": PLANNED_CLOSURE}
    await set_up()
    assert value(hass, STATUS) == "severe_disruption"
    assert london(hass, LEAVE) == "06 08:10"


@pytest.mark.parametrize(
    ("begins", "ends", "status"),
    [
        ("07:00", "12:00", "severe_disruption"),
        ("08:30", "08:40", "severe_disruption"),
        ("06:00", "07:59", "good_service"),
        ("09:00", "12:00", "good_service"),
    ],
)
async def test_statuses_for_other_times_are_ignored(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    begins: str,
    ends: str,
    status: str,
) -> None:
    """A problem that's over, or starts after you arrive, doesn't count."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.severities = {"district": SEVERE_DELAYS}
    tfl.periods = [(f"{WEDNESDAY}T{begins}:00Z", f"{WEDNESDAY}T{ends}:00Z")]
    await set_up()
    assert value(hass, STATUS) == status


@pytest.mark.parametrize(
    ("severity", "ends", "leave", "status"),
    [
        (CLOSED, "06:32", "08:10", "good_service"),
        (CLOSED, "08:09", "08:10", "good_service"),
        (CLOSED, "08:20", "07:55", "severe_disruption"),
        # TfL's end time for delays is a guess, so those still count.
        (SEVERE_DELAYS, "06:32", "07:55", "severe_disruption"),
    ],
)
async def test_closure_ending_before_you_leave(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    severity: int,
    ends: str,
    leave: str,
    status: str,
) -> None:
    """The overnight closure doesn't cause a false alarm."""
    freezer.move_to(f"{WEDNESDAY} 06:15")
    tfl.severities = {"district": severity}
    tfl.periods = [(f"{WEDNESDAY}T01:00:00Z", f"{WEDNESDAY}T{ends}:00Z")]
    await set_up()
    assert london(hass, LEAVE) == f"06 {leave}"
    assert value(hass, STATUS) == status


async def test_earlier_trip_on_a_line_that_is_still_closed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Each trip is judged by its own leave time, not the latest one."""
    freezer.move_to(f"{WEDNESDAY} 07:30")
    tfl.trips = [("08:40", "08:58", "jubilee"), ("08:30", "08:55", "district")]
    tfl.severities = {"jubilee": SEVERE_DELAYS, "district": CLOSED}
    tfl.line_periods = {
        "district": [(f"{WEDNESDAY}T01:00:00Z", f"{WEDNESDAY}T08:35:00Z")]
    }
    await set_up()
    assert value(hass, "sensor.work_route") == "Aville > Jubilee > Beeton"
    assert london(hass, LEAVE) == "06 08:25"
    alternative = hass.states.get("sensor.work_route").attributes["alternatives"][0]
    assert alternative["status"] == "severe_disruption"


@pytest.mark.parametrize(
    ("severity", "closed", "status"),
    [
        (PART_CLOSURE, ["stop1", "stop8", "stop9"], "good_service"),
        (PART_CLOSURE, ["stop0", "stop1"], "severe_disruption"),
        # Without two stops we can't tell where the closure is.
        (PART_CLOSURE, [], "severe_disruption"),
        (PART_CLOSURE, ["stop8"], "severe_disruption"),
        # Whole-line closures and delays count wherever they are.
        (PLANNED_CLOSURE, ["stop8", "stop9"], "severe_disruption"),
        (SEVERE_DELAYS, ["stop8", "stop9"], "severe_disruption"),
    ],
)
async def test_part_closure(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    severity: int,
    closed: list[str],
    status: str,
) -> None:
    """A closure elsewhere on the line doesn't matter."""
    freezer.move_to(f"{WEDNESDAY} 07:30")
    tfl.severities = {"district": severity}
    tfl.closed_stops = {"district": closed}
    await set_up()
    good = status == "good_service"
    assert value(hass, STATUS) == status
    assert value(hass, DISRUPTED) == ("off" if good else "on")
    assert london(hass, LEAVE) == ("06 08:10" if good else "06 07:55")
    assert value(hass, REASON) == ("none" if good else "Something about district")


async def test_part_closure_when_a_stop_is_unknown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """If TfL leaves out one of the trip's stops, the closure counts."""
    freezer.move_to(f"{WEDNESDAY} 07:30")
    trip = journey(f"{WEDNESDAY}T08:10:00", f"{WEDNESDAY}T08:59:00", "district")
    trip["legs"][1]["path"]["stopPoints"].insert(0, {"name": "No ID"})
    tfl.journeys = [trip]
    tfl.severities = {"district": PART_CLOSURE}
    tfl.closed_stops = {"district": ["stop8", "stop9"]}
    await set_up()
    assert value(hass, STATUS) == "severe_disruption"


async def test_disruption_reason(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """Long reasons are cut to fit, and missing ones fall back to the description."""
    freezer.move_to(f"{WEDNESDAY} 07:30")
    tfl.severities = {"district": SEVERE_DELAYS}
    tfl.reason = "{} " + "x" * 300
    await set_up()
    assert len(value(hass, REASON)) == 255
    assert value(hass, REASON).endswith("x…")
    assert len(hass.states.get(STATUS).attributes["reason"]) > 300

    tfl.reason = ""
    await move_to(f"{WEDNESDAY} 07:36")
    assert value(hass, REASON) == "District: Described by TfL"

    tfl.line_status = 500
    await move_to(f"{WEDNESDAY} 07:42")
    assert value(hass, REASON) == "unknown"

    tfl.trips = []
    await move_to(f"{WEDNESDAY} 07:48")
    assert value(hass, REASON) == "no_service"


BACKUP_MODES = ["bus", "elizabeth-line"]


async def test_backup_wins_when_the_usual_way_is_disrupted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Both searches are compared by leave time."""
    freezer.move_to(f"{WEDNESDAY} 07:30")
    tfl.backup_trips = [("08:00", "08:50", "248", "elizabeth")]
    await set_up(journey_data(modes=["tube"], backup_modes=BACKUP_MODES))
    assert [call.query["mode"] for call in tfl.journey_calls] == [
        "tube",
        "bus,elizabeth-line",
    ]
    assert london(hass, LEAVE) == "06 08:10"
    route = hass.states.get("sensor.work_route").attributes
    assert [trip["route"] for trip in route["alternatives"]] == [
        "Aville > 248 > elizabeth > Beeton"
    ]

    tfl.severities = {"district": SEVERE_DELAYS}
    freezer.tick(timedelta(minutes=2))
    await call(hass, "button", "press", "button.work_refresh")
    assert london(hass, LEAVE) == "06 08:00"
    assert value(hass, STATUS) == "good_service"


async def test_backup_trips(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Repeats are dropped, a failure is ignored, and it works on its own."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    tfl.backup_trips = tfl.trips
    await set_up(journey_data(backup_modes=BACKUP_MODES))
    route = hass.states.get("sensor.work_route").attributes
    assert route["alternatives"] == []

    tfl.backup_down = True
    freezer.tick(timedelta(minutes=2))
    await call(hass, "button", "press", "button.work_refresh")
    assert london(hass, LEAVE) == "06 08:10"


async def test_backup_when_the_usual_way_has_no_trips(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """The backup search is enough."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    tfl.trips = []
    tfl.backup_trips = [("08:00", "08:50", "248", "elizabeth")]
    await set_up(journey_data(backup_modes=BACKUP_MODES))
    assert london(hass, LEAVE) == "06 08:00"


async def test_journey_saved_by_an_older_version(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Settings added since then are treated as off."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    data = journey_data()
    del data["backup_modes"], data["shortest_bus"]
    await set_up(data)
    assert london(hass, LEAVE) == "06 08:10"
    assert len(tfl.journey_calls) == 1


async def test_missed_time_stays_until_target(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """A missed leave time stays until the target, then tomorrow's appears."""
    freezer.move_to(f"{WEDNESDAY} 08:56")
    await set_up(journey_data(arrive_by="09:30:00"))
    assert london(hass, LEAVE) == "06 08:10"
    await move_to(f"{WEDNESDAY} 09:29:30")
    assert london(hass, LEAVE) == "06 08:10"
    await move_to(f"{WEDNESDAY} 09:30:20")
    assert london(hass, LEAVE) == "07 08:10"
    assert value(hass, STATUS) == "good_service"


async def test_arriving_just_after_midnight(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """You can leave the day before you arrive."""
    freezer.move_to(f"{WEDNESDAY} 22:30")
    tfl.journeys = [journey("2027-01-06T23:20:00", "2027-01-07T00:10:00", "district")]
    await set_up(journey_data(arrive_by="00:15:00"))
    assert tfl.journey_calls[0].query["date"] == "20270107"
    assert london(hass, LEAVE) == "06 23:20"
    assert value(hass, STATUS) == "good_service"


async def test_settings_save_without_reloading_and_survive_restart(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """Entity edits refresh one journey and are kept after a restart."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.severities = {"district": MINOR_DELAYS}
    tfl.trips = [("08:20", "08:55", "district")]
    entry = await set_up(journey_data(), journey_data(destination="OTHER"))
    running = entry.runtime_data
    assert london(hass, LEAVE) == "06 08:15"
    calls = len(tfl.journey_calls)

    await call(hass, "number", "set_value", "number.work_spare_time", value=10)
    assert london(hass, LEAVE) == "06 08:05"
    assert hass.states.get(LEAVE).attributes["spare_minutes"] == 10
    assert len(tfl.journey_calls) == calls + 1

    await move_to(f"{WEDNESDAY} 08:00:30")
    minor = "number.work_extra_if_minor"
    await call(hass, "number", "set_value", minor, value=0)
    assert london(hass, LEAVE) == "06 08:10"

    await move_to(f"{WEDNESDAY} 08:01")
    tfl.trips = [("09:30", "09:55", "district")]
    await call(hass, "time", "set_value", "time.work_arrive_by", time="10:00:00")
    assert london(hass, LEAVE) == "06 09:20"
    assert value(hass, "time.work_arrive_by") == "10:00:00"
    assert entry.runtime_data is running

    subentry = next(iter(entry.subentries.values()))
    assert subentry.data["spare_time"] == 10
    assert subentry.data["extra_minor"] == 0
    assert subentry.data["arrive_by"] == "10:00:00"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert value(hass, "number.work_spare_time") == "10"
    assert value(hass, "time.work_arrive_by") == "10:00:00"
    assert value(hass, "number.gym_spare_time") == "0"


async def test_two_journeys_are_independent(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
) -> None:
    """One failing doesn't affect the other, and removing one tidies up."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.failing_place = "BROKEN"
    entry = await set_up(journey_data(), journey_data(destination="BROKEN"))
    assert entry.state is ConfigEntryState.LOADED
    assert london(hass, LEAVE)[:2] == "06"
    assert value(hass, "sensor.gym_leave_by") == "unavailable"
    # Settings still work, so a broken journey can be fixed.
    assert value(hass, "number.gym_spare_time") == "0"

    work, gym = entry.subentries
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert {device.config_subentry_id for device in devices} == {work, gym}

    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "config_entries/subentries/delete",
            "entry_id": entry.entry_id,
            "subentry_id": gym,
        }
    )
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()

    assert set(entry.runtime_data.coordinators) == {work}
    assert hass.states.get("sensor.gym_leave_by") is None
    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert {entity.config_subentry_id for entity in entities} == {work}
    assert all(entity.unique_id.startswith(work) for entity in entities)
    assert london(hass, LEAVE)[:2] == "06"


async def test_status_lookups_are_shared(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """Two journeys on the same line make one status request."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    await set_up(journey_data(), journey_data(destination="OTHER"))
    assert value(hass, "sensor.gym_status") == "good_service"
    assert len(tfl.journey_calls) == 2
    assert len(tfl.status_calls) == 1


async def test_tfl_down_keeps_last_result_for_30_minutes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """A short outage goes unnoticed, and a long one doesn't."""
    freezer.move_to(f"{WEDNESDAY} 07:00")
    await set_up()
    tfl.down = True
    for minute in ("05:20", "10:40", "16", "21:20", "26:40", "29:50"):
        await move_to(f"{WEDNESDAY} 07:{minute}")
        assert london(hass, LEAVE) == "06 08:10"
    # Statuses can't be checked either, so don't claim good service.
    assert value(hass, STATUS) == "unknown"

    await move_to(f"{WEDNESDAY} 07:30:20")
    assert value(hass, LEAVE) == "unavailable"
    assert value(hass, STATUS) == "unavailable"
    assert value(hass, "number.work_spare_time") == "0"

    tfl.down = False
    await move_to(f"{WEDNESDAY} 07:35:40")
    assert london(hass, LEAVE) == "06 08:10"
    assert value(hass, STATUS) == "good_service"


async def test_tfl_down_as_target_passes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
) -> None:
    """The last result is kept past the target if tomorrow's can't be fetched."""
    freezer.move_to(f"{WEDNESDAY} 08:57")
    await set_up()
    tfl.down = True
    await move_to(f"{WEDNESDAY} 09:00:20")
    assert london(hass, LEAVE) == "06 08:10"
    tfl.down = False
    await move_to(f"{WEDNESDAY} 09:05:40")
    assert london(hass, LEAVE) == "07 08:10"


async def test_nonsense_replies_count_as_down(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """A reply in the wrong shape is handled like an outage."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.journeys = [{"unexpected": True}]
    await set_up()
    assert value(hass, LEAVE) == "unavailable"


async def test_editing_arrive_by_while_tfl_is_down(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """The old answer isn't shown for a new time, but other edits still count."""
    freezer.move_to(f"{WEDNESDAY} 07:00")
    entry = await set_up()
    tfl.down = True
    await call(hass, "number", "set_value", "number.work_spare_time", value=10)
    assert london(hass, LEAVE) == "06 08:00"

    (coordinator,) = entry.runtime_data.coordinators.values()
    await call(hass, "time", "set_value", "time.work_arrive_by", time="11:00:00")
    await coordinator.async_refresh()
    assert value(hass, LEAVE) == "unavailable"
    assert value(hass, "time.work_arrive_by") == "11:00:00"


async def test_only_status_down(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """The planned time still shows if only the status lookup fails."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.line_status = 500
    await set_up()
    assert london(hass, LEAVE) == "06 08:10"
    assert value(hass, STATUS) == "unknown"
    assert value(hass, DISRUPTED) == "unknown"


async def test_line_missing_from_status(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """A line TfL leaves out isn't reported as good."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.severities = {"district": -1}
    await set_up()
    assert value(hass, STATUS) == "unknown"


async def test_unknown_severity_is_minor_and_logged_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A new severity number is treated as minor."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.severities = {"district": 99}
    await set_up()
    assert value(hass, STATUS) == "minor_disruption"
    await move_to(f"{WEDNESDAY} 08:06")
    assert len(tfl.status_calls) == 2
    assert caplog.text.count("unknown severity") == 1


@pytest.mark.parametrize(
    ("headers", "waits"),
    [({"Retry-After": "1200"}, [20]), ({}, [1, 2, 4])],
)
async def test_429_backs_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    headers: dict[str, str],
    waits: list[int],
) -> None:
    """No journey asks TfL again until the wait is over, and waits grow."""
    freezer.move_to(f"{WEDNESDAY} 07:00")
    entry = await set_up(journey_data(), journey_data(destination="OTHER"))
    work, gym = entry.runtime_data.coordinators.values()
    tfl.journey_status = 429
    tfl.headers = headers
    for wait in waits:
        calls = len(tfl.journey_calls)
        await work.async_refresh()
        assert len(tfl.journey_calls) == calls + 1
        assert work.update_interval >= timedelta(minutes=max(wait, 5))
        freezer.tick(timedelta(minutes=wait) - timedelta(seconds=1))
        await gym.async_refresh()
        assert len(tfl.journey_calls) == calls + 1
        freezer.tick(2)
    assert london(hass, LEAVE) == "06 08:10"

    tfl.journey_status = 200
    await work.async_refresh()
    assert work.last_update_success


async def test_refused_key_asks_for_a_new_one(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
) -> None:
    """A refused key prompts for a new one, and a good one gets going again."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.bad_keys = {"old", "bad"}
    entry = await set_up(api_key="old")
    assert value(hass, LEAVE) == "unavailable"
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH

    flows = hass.config_entries.flow
    result = await flows.async_configure(flow["flow_id"], {"api_key": "bad"})
    assert result["errors"] == {"base": "key_refused"}
    result = await flows.async_configure(flow["flow_id"], {"api_key": "new"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["api_key"] == "new"
    assert london(hass, LEAVE)[:2] == "06"


async def test_refresh_button(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """The button fetches straight away."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    await set_up()
    tfl.trips = [("08:20", "08:55", "district")]
    await call(hass, "button", "press", "button.work_refresh")
    assert london(hass, LEAVE) == "06 08:20"


async def test_missing_zone(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tfl: FakeTfl, set_up: SetUp
) -> None:
    """A deleted zone makes the journey unavailable."""
    freezer.move_to(f"{WEDNESDAY} 03:00")
    await set_up(journey_data(start="zone.gone"))
    assert value(hass, LEAVE) == "unavailable"


async def test_nothing_private_in_diagnostics_or_logs(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    freezer: FrozenDateTimeFactory,
    tfl: FakeTfl,
    set_up: SetUp,
    move_to: MoveTo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Diagnostics and our logs leave out the key, places and coordinates."""
    freezer.move_to(f"{WEDNESDAY} 08:00")
    tfl.severities = {"district": SEVERE_DELAYS}
    entry = await set_up(
        journey_data(destination="AB1 2CD", destination_name="AB1 2CD", via="ZZ9 9ZZ"),
        api_key="secret-key",
    )
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diagnostics["journeys"][0]["plan"]["status"] == "severe_disruption"
    tfl.down = True
    await move_to(f"{WEDNESDAY} 08:06")
    await move_to(f"{WEDNESDAY} 08:31")

    ours = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.tfl_journey")
    ]
    assert any("Could not reach TfL" in message for message in ours)
    everything = json.dumps(diagnostics) + "\n".join(ours)
    private = ("secret-key", "AB1", "ZZ9", "51.111", "-0.222", "Private Road")
    assert not [text for text in private if text in everything]
