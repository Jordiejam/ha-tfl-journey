"""What every TfL Journey entity shares."""

from typing import Any, override

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DOMAIN
from .coordinator import JourneyCoordinator


class JourneyEntity(CoordinatorEntity[JourneyCoordinator]):
    """An entity belonging to one journey."""

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION

    def __init__(
        self, coordinator: JourneyCoordinator, description: EntityDescription
    ) -> None:
        """Set the unique ID and device from the journey's subentry."""
        super().__init__(coordinator)
        self.entity_description = description
        subentry = coordinator.subentry
        self._attr_unique_id = f"{subentry.subentry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Transport for London",
            entry_type=DeviceEntryType.SERVICE,
        )


class JourneyControl(JourneyEntity):
    """A setting or button. These keep working while TfL is down."""

    @property
    @override
    def available(self) -> bool:
        """Return True, because this doesn't depend on TfL."""
        return True

    async def _async_save(self, value: Any) -> None:
        """Save this entity's setting, which has the same name as its key."""
        await self.coordinator.async_save_setting(self.entity_description.key, value)
        self.async_write_ha_state()
