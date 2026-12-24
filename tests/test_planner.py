"""Test the sums, without Home Assistant."""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from custom_components.tfl_journey.parsing import parse_journeys
from custom_components.tfl_journey.planner import (
    LONDON,
    Level,
    LineStatus,
    Plan,
    TimeSettings,
    Timetable,
    next_target,
)

from .fake_tfl import journey

DAY = "2027-01-06"
TARGET = datetime(2027, 1, 6, 9, 30, tzinfo=UTC)
STATUS = {level: LineStatus(level, level.name) for level in Level}


def settings(spare: int = 0, minor: int = 5, severe: int = 15) -> TimeSettings:
    """Return time settings in minutes."""
    return TimeSettings(
        time(9, 30),
        *(timedelta(minutes=value) for value in (spare, minor, severe, 120)),
    )


def plan(
    trips: list[tuple[str, ...]],
    levels: dict[str, Level] | None,
    chosen: TimeSettings | None = None,
    watching: bool = True,
) -> Plan:
    """Plan from (start, end, *lines) trips."""
    payload = {
        "journeys": [
            journey(f"{DAY}T{start}:00", f"{DAY}T{end}:00", *lines)
            for start, end, *lines in trips
        ]
    }
    statuses = (
        None
        if levels is None
        else {line: [STATUS[level]] for line, level in levels.items()}
    )
    timetable = Timetable.from_options(
        parse_journeys(payload, TARGET), TARGET, chosen or settings()
    )
    now = TARGET - (timedelta(hours=2) if watching else timedelta(hours=12))
    return timetable.plan(statuses, now)


def leave(result: Plan) -> str:
    """Return the leave time as text."""
    assert result.best
    return f"{result.best.leave_by.astimezone(LONDON):%H:%M}"


SAMPLE = [
    ("08:31", "09:20", "district"),
    ("08:37", "09:22", "district", "jubilee"),
    ("08:41", "09:29", "district", "jubilee"),
]
ALL_GOOD = {"district": Level.NONE, "jubilee": Level.NONE}


def test_picks_latest_leave_time() -> None:
    """The latest trip wins when nothing is wrong."""
    result = plan(SAMPLE, ALL_GOOD)
    assert leave(result) == "08:41"
    assert result.status == "good_service"
    assert result.best.option.route == "Aville > District > Jubilee > Beeton"
    assert len(result.alternatives) == 2


def test_route_includes_walks() -> None:
    """Walks show at either end and between lines, but not if they take no time."""
    trip = journey(f"{DAY}T08:30:00", f"{DAY}T09:20:00", "district", "jubilee")
    walk = trip["legs"][0]
    trip["legs"].insert(2, walk | {"duration": 3})
    trip["legs"].append(walk | {"duration": 13})
    (option,) = parse_journeys({"journeys": [trip]}, TARGET)
    assert option.route == (
        "Aville > District > Walk 3 min > Jubilee > Beeton > Walk 13 min"
    )
    trip["legs"] = [walk | {"duration": 20}]
    (option,) = parse_journeys({"journeys": [trip]}, TARGET)
    assert option.route == "Walk 20 min"


@pytest.mark.parametrize(
    ("shortest", "leaves"), [(0, "08:41"), (24, "08:41"), (25, "08:31")]
)
def test_short_bus_rides(shortest: int, leaves: str) -> None:
    """A trip with a 24 minute bus ride is skipped if that's too short."""
    trips = [("08:31", "09:20", "district"), ("08:41", "09:29", "165", "district")]
    chosen = replace(settings(), shortest_bus=timedelta(minutes=shortest))
    assert leave(plan(trips, None, chosen)) == leaves
    # It's still better than nothing.
    assert leave(plan(trips[1:], None, chosen)) == "08:41"


def test_switches_route_to_avoid_disruption() -> None:
    """An earlier trip wins if the later one needs more extra time."""
    result = plan(SAMPLE, {"district": Level.NONE, "jubilee": Level.SEVERE})
    assert leave(result) == "08:31"
    assert result.status == "good_service"
    assert result.disruption == timedelta(minutes=10)


@pytest.mark.parametrize(
    ("district", "jubilee", "expected"),
    [
        (Level.MINOR, Level.NONE, "08:36"),
        (Level.SEVERE, Level.NONE, "08:26"),
        (Level.MINOR, Level.MINOR, "08:36"),
        (Level.SEVERE, Level.SEVERE, "08:26"),
        (Level.MINOR, Level.SEVERE, "08:26"),
    ],
)
def test_worst_line_counts_once(district: Level, jubilee: Level, expected: str) -> None:
    """Extra time comes from the worst line, and isn't added up."""
    result = plan(SAMPLE[2:], {"district": district, "jubilee": jubilee})
    assert leave(result) == expected


def test_extra_time_of_zero_is_off_but_status_still_shows() -> None:
    """Zero extra minutes means disruption doesn't move the leave time."""
    result = plan(SAMPLE[2:], {"district": Level.SEVERE}, settings(0, 0, 0))
    assert leave(result) == "08:41"
    assert result.status == "severe_disruption"


def test_spare_time() -> None:
    """Spare time always comes off, and isn't called disruption."""
    result = plan(SAMPLE, ALL_GOOD, settings(spare=10))
    assert leave(result) == "08:31"
    assert result.disruption == timedelta(0)


def test_no_extra_time_outside_watch_window() -> None:
    """Planned closures show in the status, but add no time."""
    result = plan(SAMPLE, {"district": Level.SEVERE}, watching=False)
    assert leave(result) == "08:41"
    assert result.status == "severe_disruption"
    assert result.disruption == timedelta(0)


@pytest.mark.parametrize("levels", [None, {}, {"district": Level.NONE}])
def test_missing_status_is_never_good(levels: dict[str, Level] | None) -> None:
    """A failed lookup or missing line gives an unknown status."""
    result = plan(SAMPLE[2:], levels)
    assert leave(result) == "08:41"
    assert result.status is None


def test_ties_prefer_fewer_changes_then_shorter() -> None:
    """Equal leave times go to the simpler, then quicker, trip."""
    trips = [
        ("08:40", "09:10", "district", "jubilee"),
        ("08:40", "09:25", "district"),
        ("08:40", "09:20", "c2c"),
    ]
    result = plan(trips, None)
    assert result.best.option.route == "Aville > c2c > Beeton"


@pytest.mark.parametrize(
    ("arrives", "usable"),
    [("09:30", True), ("09:31", False), ("08:00", True), ("07:59", False)],
)
def test_rejects_late_and_far_too_early(arrives: str, usable: bool) -> None:
    """Trips must arrive within 90 minutes before the target."""
    result = plan([("07:00", arrives, "district")], {})
    assert (result.best is not None) is usable
    assert (result.status == "no_service") is not usable


def test_target_rolls_over_only_once_reached() -> None:
    """The target is today's until it passes."""
    before = next_target(time(9, 30), TARGET - timedelta(seconds=1))
    assert before == TARGET
    assert next_target(time(9, 30), TARGET) == TARGET + timedelta(days=1)


def test_target_just_after_midnight() -> None:
    """An evening looks ahead to a target after midnight."""
    now = datetime(2027, 1, 6, 22, tzinfo=UTC)
    assert next_target(time(0, 15), now) == datetime(2027, 1, 7, 0, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Clocks go forward on 28 March 2027: 09:00 moves from 09:00 to 08:00 UTC.
        (datetime(2027, 3, 27, 12, tzinfo=UTC), datetime(2027, 3, 28, 8, tzinfo=UTC)),
        # Clocks go back on 31 October 2027.
        (datetime(2027, 10, 30, 12, tzinfo=UTC), datetime(2027, 10, 31, 9, tzinfo=UTC)),
    ],
)
def test_target_across_clock_changes(now: datetime, expected: datetime) -> None:
    """Arrive by means London time on either side of a clock change."""
    assert next_target(time(9), now) == expected


def test_trip_across_clocks_going_forward() -> None:
    """00:30 to 02:30 is one hour when 01:00 to 02:00 doesn't happen."""
    trip = journey("2027-03-28T00:30:00", "2027-03-28T02:30:00", "district")
    trip["duration"] = 60
    target = datetime(2027, 3, 28, 1, 45, tzinfo=UTC)
    (option,) = parse_journeys({"journeys": [trip]}, target)
    assert option.depart == datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    assert option.arrive == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("start", "end", "minutes", "depart", "arrive"),
    [
        # Arrives in the second 01:xx, judging by the trip's length.
        ("00:50", "01:20", 90, (30, 23, 50), (31, 1, 20)),
        # Leaves in the first 01:xx and arrives after the change.
        ("01:30", "02:10", 100, (31, 0, 30), (31, 2, 10)),
        # Leaves in the second 01:xx.
        ("01:30", "02:10", 40, (31, 1, 30), (31, 2, 10)),
        # Wholly inside the repeated hour: use the one nearest the target.
        ("01:20", "01:50", 30, (31, 1, 20), (31, 1, 50)),
    ],
)
def test_trip_across_clocks_going_back(
    start: str,
    end: str,
    minutes: int,
    depart: tuple[int, int, int],
    arrive: tuple[int, int, int],
) -> None:
    """Times in the hour that happens twice are read the right way."""
    trip = journey(f"2027-10-31T{start}:00", f"2027-10-31T{end}:00", "district")
    trip["duration"] = minutes
    target = datetime(2027, 10, 31, 2, 15, tzinfo=UTC)
    (option,) = parse_journeys({"journeys": [trip]}, target)
    assert option.depart == datetime(2027, 10, *depart, tzinfo=UTC)
    assert option.arrive == datetime(2027, 10, *arrive, tzinfo=UTC)
