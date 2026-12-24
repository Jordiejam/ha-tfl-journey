"""Keep one journey up to date."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
import logging
import random
from typing import Any, override

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import KeyRefusedError, NoJourneyError, RateLimitedError, TflClient, TflError
from .const import (
    CONF_ARRIVE_BY,
    CONF_BACKUP_MODES,
    CONF_DESTINATION,
    CONF_EXTRA_MINOR,
    CONF_EXTRA_SEVERE,
    CONF_MAX_WALKING,
    CONF_MODES,
    CONF_NORMAL_REFRESH,
    CONF_PREFERENCE,
    CONF_SHORTEST_BUS,
    CONF_SPARE,
    CONF_START,
    CONF_VIA,
    CONF_WALKING_SPEED,
    CONF_WATCH_REFRESH,
    CONF_WATCH_WINDOW,
    DOMAIN,
    MODES,
    PREFERENCES,
    WALKING_SPEEDS,
)
from .planner import LineStatus, Option, Plan, TimeSettings, Timetable, next_target

_LOGGER = logging.getLogger(__name__)

KEEP_LAST_RESULT = timedelta(minutes=30)


@dataclass
class TflData:
    client: TflClient
    coordinators: dict[str, JourneyCoordinator]


type TflConfigEntry = ConfigEntry[TflData]


def time_settings(data: Mapping[str, Any]) -> TimeSettings:
    return TimeSettings(
        arrive_by=time.fromisoformat(data[CONF_ARRIVE_BY]),
        spare=timedelta(minutes=data[CONF_SPARE]),
        extra_minor=timedelta(minutes=data[CONF_EXTRA_MINOR]),
        extra_severe=timedelta(minutes=data[CONF_EXTRA_SEVERE]),
        watch_window=timedelta(minutes=data[CONF_WATCH_WINDOW]),
        # Journeys saved before 0.3.0 don't have this.
        shortest_bus=timedelta(minutes=data.get(CONF_SHORTEST_BUS, 0)),
    )


def _tfl_place(hass: HomeAssistant, place: str) -> str:
    """Return a place as TfL wants it. Zones are looked up now, in case they moved."""
    if not place.startswith("zone."):
        return place
    if (zone := hass.states.get(place)) is None:
        raise TflError("The zone used by this journey no longer exists")
    return f"{zone.attributes[ATTR_LATITUDE]},{zone.attributes[ATTR_LONGITUDE]}"


async def fetch_timetable(
    hass: HomeAssistant, client: TflClient, data: Mapping[str, Any], now: datetime
) -> Timetable:
    """Ask TfL how to make a journey by its next target. It's empty if you can't."""
    settings = time_settings(data)
    target = next_target(settings.arrive_by, now)
    params = {
        "journeyPreference": PREFERENCES[data[CONF_PREFERENCE]],
        "walkingSpeed": WALKING_SPEEDS[data[CONF_WALKING_SPEED]],
    }
    if max_walking := data.get(CONF_MAX_WALKING):
        params["maxWalkingMinutes"] = str(max_walking)
    if via := data.get(CONF_VIA):
        params["via"] = _tfl_place(hass, via)
    start = _tfl_place(hass, data[CONF_START])
    destination = _tfl_place(hass, data[CONF_DESTINATION])

    async def search(modes: list[str]) -> list[Option]:
        extra = {"mode": ",".join(modes)} if modes else {}
        try:
            return await client.journeys(start, destination, target, params | extra)
        except NoJourneyError:
            return []

    options = await search(data[CONF_MODES])
    more_searches = [data.get(CONF_BACKUP_MODES)]
    # TfL only sends a few trips, so replace any that will be skipped.
    if any(option.has_bus_under(settings.shortest_bus) for option in options):
        allowed = data[CONF_MODES] or MODES
        more_searches.append([mode for mode in allowed if mode != "bus"])
    for modes in filter(None, more_searches):
        try:
            found = await search(modes)
        except TflError as err:
            _LOGGER.debug("Carrying on without an extra search: %s", err)
        else:
            options += [option for option in found if option not in options]
    return Timetable.from_options(options, target, settings)


class JourneyCoordinator(DataUpdateCoordinator[Plan]):
    """Fetch one journey and work out when to leave."""

    config_entry: TflConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TflConfigEntry,
        subentry: ConfigSubentry,
        client: TflClient,
    ) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=subentry.title)
        self.subentry = subentry
        self._client = client
        self._timetable: Timetable | None = None
        self._fetched_at: datetime | None = None

    @property
    def settings(self) -> TimeSettings:
        return time_settings(self.subentry.data)

    async def async_save_setting(self, key: str, value: Any) -> None:
        """Save a setting and refresh this journey, without a reload."""
        self.hass.config_entries.async_update_subentry(
            self.config_entry, self.subentry, data={**self.subentry.data, key: value}
        )
        await self.async_request_refresh()

    @override
    async def _async_update_data(self) -> Plan:
        now = dt_util.utcnow()
        try:
            timetable = await fetch_timetable(
                self.hass, self._client, self.subentry.data, now
            )
        except KeyRefusedError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="key_refused"
            ) from err
        except TflError as err:
            return await self._async_last_result(now, err)

        self._timetable = timetable
        self._fetched_at = now
        plan = await self._async_plan(timetable, now)
        self._schedule_next(now, plan)
        return plan

    async def _async_plan(self, timetable: Timetable, now: datetime) -> Plan:
        statuses: dict[str, list[LineStatus]] | None = {}
        if timetable.lines and timetable.first_leave_by:
            try:
                if timetable.is_watching(now):
                    statuses = await self._client.live_statuses(timetable.lines)
                else:
                    statuses = await self._client.planned_statuses(
                        timetable.lines, timetable.first_leave_by, timetable.target
                    )
            except TflError as err:
                _LOGGER.debug("No line status for %s: %s", self.name, err)
                statuses = None
        return timetable.plan(statuses, now)

    async def _async_last_result(self, now: datetime, err: TflError) -> Plan:
        """Fall back to the last good result for a while, then give up."""
        delay = timedelta(minutes=self.config_entry.data[CONF_WATCH_REFRESH])
        if isinstance(err, RateLimitedError):
            delay = max(delay, timedelta(seconds=err.retry_after))
        failed = UpdateFailed(str(err))

        if self._fetched_at is None or self._timetable is None:
            self._refresh_in(delay)
            raise failed from err

        time_left = self._fetched_at + KEEP_LAST_RESULT - now
        settings = self.settings
        same_target = self._timetable.target == next_target(settings.arrive_by, now)
        # If the target changed before it passed, "arrive by" was edited.
        edited = not same_target and self._timetable.target > now
        if time_left <= timedelta(0) or edited:
            self._refresh_in(delay)
            raise failed from err

        _LOGGER.debug("Keeping the last result for %s: %s", self.name, err)
        self._refresh_in(min(delay, time_left))
        if not same_target:
            return self.data
        return await self._async_plan(replace(self._timetable, settings=settings), now)

    def _schedule_next(self, now: datetime, plan: Plan) -> None:
        """Pick the next refresh: the usual gap, or sooner if something changes."""
        key = CONF_WATCH_REFRESH if plan.watching else CONF_NORMAL_REFRESH
        waits = [timedelta(minutes=self.config_entry.data[key]), plan.target - now]
        if plan.planned_leave_by and not plan.watching:
            window_opens = plan.planned_leave_by - self.settings.watch_window
            waits.append(window_opens - now)
        self._refresh_in(min(waits))

    def _refresh_in(self, delay: timedelta) -> None:
        """Set the next refresh, with a few seconds' spread between journeys."""
        self.update_interval = delay + timedelta(seconds=random.uniform(2, 15))
