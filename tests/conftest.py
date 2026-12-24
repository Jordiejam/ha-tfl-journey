"""Shared fixtures."""

from collections.abc import Awaitable, Callable
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tfl_journey.const import (
    DOMAIN,
    JOURNEY_DEFAULTS,
    SUBENTRY_JOURNEY,
)

from .fake_tfl import FakeTfl

# A Wednesday in winter, when London time is UTC.
WEDNESDAY = "2027-01-06"


@pytest.fixture(autouse=True)
async def london(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Use London time, with a made-up home."""
    # Tests set their own time, but login tokens are made before that and last 30 min.
    freezer.move_to(f"{WEDNESDAY} 07:45")
    await hass.config.async_set_time_zone("Europe/London")
    hass.states.async_set(
        "zone.home",
        "0",
        {"latitude": 51.111, "longitude": -0.222, "friendly_name": "Home"},
    )


@pytest.fixture
def tfl(aioclient_mock: AiohttpClientMocker) -> FakeTfl:
    """Replace TfL."""
    return FakeTfl(aioclient_mock)


def journey_data(**changes: Any) -> dict[str, Any]:
    """Return a journey's saved settings."""
    return {
        "start": "zone.home",
        "start_name": "Home",
        "destination": "940GZZLUAAA",
        "destination_name": "Beeton",
        **JOURNEY_DEFAULTS,
        **changes,
    }


def make_entry(*journeys: dict[str, Any], **shared: Any) -> MockConfigEntry:
    """Return an entry with journeys called Work, Gym and so on."""
    names = ("Work", "Gym")
    return MockConfigEntry(
        domain=DOMAIN,
        title="TfL Journey",
        data={"normal_refresh": 30, "watch_refresh": 5, **shared},
        subentries_data=[
            ConfigSubentryData(
                data=data, subentry_type=SUBENTRY_JOURNEY, title=name, unique_id=None
            )
            for name, data in zip(names, journeys, strict=False)
        ],
    )


type SetUp = Callable[..., Awaitable[MockConfigEntry]]


@pytest.fixture
def set_up(hass: HomeAssistant, tfl: FakeTfl) -> SetUp:
    """Return a function that sets up the integration."""

    async def _set_up(*journeys: dict[str, Any], **shared: Any) -> MockConfigEntry:
        entry = make_entry(*(journeys or (journey_data(),)), **shared)
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _set_up


type MoveTo = Callable[[str], Awaitable[None]]


@pytest.fixture
def move_to(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> MoveTo:
    """Return a function that moves the clock and runs whatever was due."""

    async def _move_to(moment: str) -> None:
        freezer.move_to(moment)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    return _move_to
