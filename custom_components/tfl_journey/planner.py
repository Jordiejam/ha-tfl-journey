"""Work out when to leave.

Nothing here imports Home Assistant or does any I/O, and no object changes once made.
All datetimes are timezone-aware and in UTC, so clock changes can't skew the sums.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from enum import IntEnum
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")

# TfL can answer with the night before when nothing runs, e.g. on Christmas Day.
MAX_EARLY = timedelta(minutes=90)

GOOD_SERVICE = "good_service"
MINOR = "minor_disruption"
SEVERE = "severe_disruption"
NO_SERVICE = "no_service"
STATUS_OPTIONS = [GOOD_SERVICE, MINOR, SEVERE, NO_SERVICE]


class Level(IntEnum):
    """How bad a line status is."""

    NONE = 0
    MINOR = 1
    SEVERE = 2


STATUS_BY_LEVEL = {
    Level.NONE: GOOD_SERVICE,
    Level.MINOR: MINOR,
    Level.SEVERE: SEVERE,
}

# TfL's severity numbers are not in order of badness, so look them up.
# 20 (Service Closed) is normal overnight, but Timetable only counts it if the line is
# still closed when you leave.
LEVEL_BY_SEVERITY = (
    dict.fromkeys((10, 12, 13, 18, 19), Level.NONE)
    | dict.fromkeys((0, 7, 9, 14, 15, 17), Level.MINOR)
    | dict.fromkeys((1, 2, 3, 4, 5, 6, 8, 11, 16, 20), Level.SEVERE)
)

# Closures that TfL gives a reliable end time for, unlike delays.
CLOSURES = {1, 4, 5, 11, 20}
# The ones that only close some of a line.
PART_CLOSURES = {5, 11}


@dataclass(frozen=True)
class LineStatus:
    """Something TfL says about a line. No periods means it always applies."""

    level: Level
    description: str
    reason: str | None = None
    periods: tuple[tuple[datetime, datetime], ...] = ()
    is_closure: bool = False
    # The stops along a part closure, by ID. Empty if it could be anywhere.
    closed_stops: frozenset[str] = frozenset()

    def applies(self, start: datetime, end: datetime) -> bool:
        """Return whether this overlaps a period.

        TfL also lists problems that are over or haven't started.
        """
        return not self.periods or any(
            begins < end and ends > start for begins, ends in self.periods
        )

    def misses(self, stops: frozenset[str]) -> bool:
        """Return whether this closes a part of the line that a trip doesn't use.

        The part between two stops is what's closed, so using just one of them is
        fine. If we don't know where the closure or the trip goes, assume they meet.
        """
        if len(self.closed_stops) < 2 or not stops:
            return False
        return len(self.closed_stops & stops) < 2


NOTHING_WRONG = LineStatus(Level.NONE, "Good Service")


@dataclass(frozen=True)
class Leg:
    """One part of a trip. `lines` maps line ID to name, and is empty for walking."""

    mode: str
    minutes: int
    depart: datetime
    arrive: datetime
    origin: str
    destination: str
    lines: Mapping[str, str]
    summary: str
    # Every stop it calls at or passes, by ID. Empty if TfL left any out.
    stops: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Option:
    """One way of making the journey."""

    depart: datetime
    arrive: datetime
    minutes: int
    legs: tuple[Leg, ...]

    def has_bus_under(self, length: timedelta) -> bool:
        """Return whether any bus ride is shorter than this."""
        return any(
            leg.mode == "bus" and timedelta(minutes=leg.minutes) < length
            for leg in self.legs
        )

    @property
    def rides(self) -> list[Leg]:
        """Return the legs that use a line."""
        return [leg for leg in self.legs if leg.lines]

    @property
    def lines(self) -> dict[str, str]:
        """Return every line used, as ID to name."""
        return {key: name for leg in self.legs for key, name in leg.lines.items()}

    def stops_on(self, line: str) -> frozenset[str]:
        """Return the stops used on a line, or none if we don't know them all."""
        legs = [leg.stops for leg in self.legs if line in leg.lines]
        return frozenset().union(*legs) if all(legs) else frozenset()

    @property
    def route(self) -> str:
        """Return a short description.

        For example, "Walk 5 min > Stratford > Jubilee > Waterloo > Walk 13 min".
        """
        parts = []
        for leg in self.legs:
            if not leg.lines:
                if leg.minutes:
                    parts.append(f"Walk {leg.minutes} min")
                continue
            if leg is self.rides[0]:
                parts.append(leg.origin)
            parts.append("/".join(leg.lines.values()))
            if leg is self.rides[-1]:
                parts.append(leg.destination)
        return " > ".join(parts)


@dataclass(frozen=True)
class TimeSettings:
    """The settings that affect which trip wins and when to leave."""

    arrive_by: time
    spare: timedelta
    extra_minor: timedelta
    extra_severe: timedelta
    watch_window: timedelta
    shortest_bus: timedelta = timedelta(0)

    def extra_for(self, level: Level) -> timedelta:
        """Return the extra time to allow for a level of disruption."""
        return {
            Level.NONE: timedelta(0),
            Level.MINOR: self.extra_minor,
            Level.SEVERE: self.extra_severe,
        }[level]


@dataclass(frozen=True)
class Choice:
    """An option with its leave time and status worked out."""

    option: Option
    leave_by: datetime
    status: str | None  # None means we could not find out
    # The worst status of each line that matters for this trip, by line ID.
    line_statuses: Mapping[str, LineStatus]


@dataclass(frozen=True)
class Plan:
    """The answer for one journey."""

    target: datetime
    best: Choice | None
    alternatives: tuple[Choice, ...]
    # When you would leave if nothing was disrupted.
    planned_leave_by: datetime | None
    watching: bool

    @property
    def status(self) -> str | None:
        """Return the worst status on the route, or None if unknown."""
        return self.best.status if self.best else NO_SERVICE

    @property
    def problems(self) -> dict[str, LineStatus]:
        """Return what's wrong on the route, by line name."""
        if self.best is None:
            return {}
        return {
            self.best.option.lines[line]: status
            for line, status in self.best.line_statuses.items()
            if status.level > Level.NONE
        }

    @property
    def disruption(self) -> timedelta:
        """Return how much earlier disruption makes you leave."""
        if self.best is None or self.planned_leave_by is None:
            return timedelta(0)
        return self.planned_leave_by - self.best.leave_by


def next_target(arrive_by: time, now: datetime) -> datetime:
    """Return the next time "arrive by" comes round in London."""
    today = now.astimezone(LONDON).date()
    target = datetime.combine(today, arrive_by, LONDON).astimezone(UTC)
    if target > now:
        return target
    tomorrow = today + timedelta(days=1)
    return datetime.combine(tomorrow, arrive_by, LONDON).astimezone(UTC)


@dataclass(frozen=True)
class Timetable:
    """The trips that get you there on time, and how to choose between them."""

    options: tuple[Option, ...]
    target: datetime
    settings: TimeSettings

    @classmethod
    def from_options(
        cls, options: Iterable[Option], target: datetime, settings: TimeSettings
    ) -> Timetable:
        """Keep the trips that arrive by the target, and not far too early.

        Skip short bus rides too, unless that leaves nothing.
        """
        usable = tuple(
            option
            for option in options
            if timedelta(0) <= target - option.arrive <= MAX_EARLY
        )
        wanted = tuple(
            option
            for option in usable
            if not option.has_bus_under(settings.shortest_bus)
        )
        return cls(wanted or usable, target, settings)

    @property
    def lines(self) -> set[str]:
        """Return the ID of every line used."""
        return {line for option in self.options for line in option.lines}

    @property
    def first_leave_by(self) -> datetime | None:
        """Return the earliest leave time if nothing is disrupted."""
        return min(map(self._undisrupted_leave_by, self.options), default=None)

    @property
    def planned_leave_by(self) -> datetime | None:
        """Return the latest leave time if nothing is disrupted."""
        return max(map(self._undisrupted_leave_by, self.options), default=None)

    def is_watching(self, now: datetime) -> bool:
        """Return True once live status should count."""
        planned = self.planned_leave_by
        if planned is None:
            return False
        return planned - self.settings.watch_window <= now < self.target

    def plan(
        self, statuses: Mapping[str, Iterable[LineStatus]] | None, now: datetime
    ) -> Plan:
        """Pick the option that lets you leave latest.

        `statuses` holds everything TfL says about each line, or is None if the lookup
        failed. Outside the watch window they are only planned closures, which show in
        the status but add no extra time.
        """
        choices = sorted(
            (self._choose(option, statuses or {}, now) for option in self.options),
            key=lambda choice: (
                -choice.leave_by.timestamp(),
                len(choice.option.rides),
                choice.option.minutes,
            ),
        )
        return Plan(
            target=self.target,
            best=choices[0] if choices else None,
            alternatives=tuple(choices[1:]),
            planned_leave_by=self.planned_leave_by,
            watching=self.is_watching(now),
        )

    def _undisrupted_leave_by(self, option: Option) -> datetime:
        return option.depart - self.settings.spare

    def _choose(
        self,
        option: Option,
        statuses: Mapping[str, Iterable[LineStatus]],
        now: datetime,
    ) -> Choice:
        """Work out one option's status and leave time."""
        leave_by = self._undisrupted_leave_by(option)
        known = {
            line: self._worst(statuses[line], option.stops_on(line), leave_by, now)
            for line in option.lines
            if line in statuses
        }
        worst = max((status.level for status in known.values()), default=Level.NONE)
        if worst is Level.NONE and len(known) < len(option.lines):
            status = None  # a line is missing, so we can't call it good
        else:
            status = STATUS_BY_LEVEL[worst]
        if self.is_watching(now):
            leave_by -= self.settings.extra_for(worst)
        return Choice(option, leave_by, status, known)

    def _worst(
        self,
        statuses: Iterable[LineStatus],
        stops: frozenset[str],
        leave_by: datetime,
        now: datetime,
    ) -> LineStatus:
        """Return the worst of a line's statuses that matter for a trip.

        A live delay counts from now, because TfL can only guess when it will end.
        A closure only counts if it lasts until you leave and is on your way.
        """
        when_leaving = max(leave_by, now)
        watching = self.is_watching(now)
        return max(
            (
                status
                for status in statuses
                if not status.misses(stops)
                and status.applies(
                    now if watching and not status.is_closure else when_leaving,
                    self.target,
                )
            ),
            key=lambda status: status.level,
            default=NOTHING_WRONG,
        )
