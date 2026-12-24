"""Editable spare and extra minutes."""

from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_EXTRA_MINOR, CONF_EXTRA_SEVERE, CONF_SPARE, MAX_EXTRA_MINUTES
from .coordinator import TflConfigEntry
from .entity import JourneyControl

PARALLEL_UPDATES = 0

NUMBERS = [
    NumberEntityDescription(
        key=key,
        translation_key=key,
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0,
        native_max_value=MAX_EXTRA_MINUTES,
        native_step=1,
        mode=NumberMode.BOX,
    )
    for key in (CONF_SPARE, CONF_EXTRA_MINOR, CONF_EXTRA_SEVERE)
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the minute settings for each journey."""
    for subentry_id, coordinator in entry.runtime_data.coordinators.items():
        async_add_entities(
            [MinutesNumber(coordinator, description) for description in NUMBERS],
            config_subentry_id=subentry_id,
        )


class MinutesNumber(JourneyControl, NumberEntity):
    """A number of minutes."""

    @property
    @override
    def native_value(self) -> int:
        """Return the saved minutes."""
        return self.coordinator.subentry.data[self.entity_description.key]

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Save new minutes."""
        await self._async_save(int(value))
