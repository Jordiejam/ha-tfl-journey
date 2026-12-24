"""Binary sensor for TfL Journey."""

from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import TflConfigEntry
from .entity import JourneyEntity
from .planner import MINOR, NO_SERVICE, SEVERE

PARALLEL_UPDATES = 0

DISRUPTED = BinarySensorEntityDescription(
    key="disrupted",
    translation_key="disrupted",
    device_class=BinarySensorDeviceClass.PROBLEM,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the disrupted sensor for each journey."""
    for subentry_id, coordinator in entry.runtime_data.coordinators.items():
        async_add_entities(
            [DisruptedSensor(coordinator, DISRUPTED)], config_subentry_id=subentry_id
        )


class DisruptedSensor(JourneyEntity, BinarySensorEntity):
    """On when the route has a problem."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True if disrupted, or None if the status is unknown."""
        status = self.coordinator.data.status
        if status is None:
            return None
        return status in (MINOR, SEVERE, NO_SERVICE)
