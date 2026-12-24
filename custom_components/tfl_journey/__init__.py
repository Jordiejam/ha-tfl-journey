"""TfL Journey: work out when to leave to arrive on time."""

import asyncio

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .api import TflClient
from .const import PLATFORMS, SUBENTRY_JOURNEY
from .coordinator import JourneyCoordinator, TflConfigEntry, TflData


async def async_setup_entry(hass: HomeAssistant, entry: TflConfigEntry) -> None:
    """Set up every saved journey."""
    client = TflClient(async_get_clientsession(hass), entry.data.get(CONF_API_KEY))
    coordinators = {
        subentry.subentry_id: JourneyCoordinator(hass, entry, subentry, client)
        for subentry in entry.get_subentries_of_type(SUBENTRY_JOURNEY)
    }
    # A plain refresh doesn't raise, so one failing journey can't stop the others.
    await asyncio.gather(
        *(coordinator.async_refresh() for coordinator in coordinators.values())
    )
    entry.runtime_data = TflData(client, coordinators)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _reload_when_journeys_change(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: TflConfigEntry) -> None:
    """Unload the integration."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


def _reload_when_journeys_change(hass: HomeAssistant, entry: TflConfigEntry) -> None:
    """Reload when a journey is added or removed, but not when a setting changes.

    An update listener would be the usual way, but it can't be combined with
    `async_update_reload_and_abort`, and it would also fire for every setting change.
    """
    journeys = set(entry.subentries)

    @callback
    def entry_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        if (
            change is ConfigEntryChange.UPDATED
            and changed.entry_id == entry.entry_id
            # Unloading sends this signal too, so without this we'd reload twice.
            and changed.state is ConfigEntryState.LOADED
            and set(changed.subentries) != journeys
        ):
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, entry_changed)
    )
