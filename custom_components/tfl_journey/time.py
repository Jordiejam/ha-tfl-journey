"""The editable "arrive by" time."""

from datetime import time
from typing import override

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_ARRIVE_BY
from .coordinator import TflConfigEntry
from .entity import JourneyControl

PARALLEL_UPDATES = 0

ARRIVE_BY = TimeEntityDescription(key=CONF_ARRIVE_BY, translation_key=CONF_ARRIVE_BY)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the arrive by time for each journey."""
    for subentry_id, coordinator in entry.runtime_data.coordinators.items():
        async_add_entities(
            [ArriveByTime(coordinator, ARRIVE_BY)], config_subentry_id=subentry_id
        )


class ArriveByTime(JourneyControl, TimeEntity):
    """When you want to be there."""

    @property
    @override
    def native_value(self) -> time:
        """Return the saved time."""
        return self.coordinator.settings.arrive_by

    @override
    async def async_set_value(self, value: time) -> None:
        """Save a new time."""
        await self._async_save(value.isoformat())
