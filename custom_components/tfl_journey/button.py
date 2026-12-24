"""Refresh button for TfL Journey."""

from typing import override

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import TflConfigEntry
from .entity import JourneyControl

PARALLEL_UPDATES = 0

REFRESH = ButtonEntityDescription(
    key="refresh", translation_key="refresh", entity_category=EntityCategory.CONFIG
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the refresh button for each journey."""
    for subentry_id, coordinator in entry.runtime_data.coordinators.items():
        async_add_entities(
            [RefreshButton(coordinator, REFRESH)], config_subentry_id=subentry_id
        )


class RefreshButton(JourneyControl, ButtonEntity):
    """Fetch this journey now."""

    @override
    async def async_press(self) -> None:
        """Refresh this journey."""
        await self.coordinator.async_request_refresh()
