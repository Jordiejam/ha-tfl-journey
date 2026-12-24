"""Sensors for TfL Journey."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .coordinator import TflConfigEntry
from .entity import JourneyEntity
from .planner import LONDON, NO_SERVICE, STATUS_OPTIONS, Choice, Leg, Plan, TimeSettings

PARALLEL_UPDATES = 0
MAX_STATE_LENGTH = 255


def _minutes(length: timedelta) -> int:
    return round(length.total_seconds() / 60)


def _london(moment: datetime | None) -> str | None:
    """Return a readable London time for an attribute."""
    return moment.astimezone(LONDON).isoformat() if moment else None


def _leave_attributes(plan: Plan, settings: TimeSettings) -> dict[str, Any]:
    return {
        "planned_leave_by": _london(plan.planned_leave_by),
        "spare_minutes": _minutes(settings.spare),
        "disruption_minutes": _minutes(plan.disruption),
    }


def _describe_leg(leg: Leg) -> dict[str, Any]:
    return {
        "mode": leg.mode,
        "lines": list(leg.lines.values()),
        "from": leg.origin,
        "to": leg.destination,
        "depart": _london(leg.depart),
        "arrive": _london(leg.arrive),
        "minutes": leg.minutes,
        "summary": leg.summary,
    }


def _describe_choice(choice: Choice) -> dict[str, Any]:
    return {
        "route": choice.option.route,
        "leave_by": _london(choice.leave_by),
        "arrive": _london(choice.option.arrive),
        "minutes": choice.option.minutes,
        "status": choice.status,
    }


def _route_attributes(plan: Plan, settings: TimeSettings) -> dict[str, Any]:
    return {
        "legs": [_describe_leg(leg) for leg in plan.best.option.legs]
        if plan.best
        else [],
        "alternatives": [_describe_choice(choice) for choice in plan.alternatives],
    }


def _status_attributes(plan: Plan, settings: TimeSettings) -> dict[str, Any]:
    lines = plan.best.option.lines if plan.best else {}
    known = plan.best.line_statuses if plan.best else {}
    reasons = [status.reason for status in plan.problems.values() if status.reason]
    return {
        "reason": "\n".join(reasons) or None,
        "lines": {
            name: known[line].description if line in known else None
            for line, name in lines.items()
        },
    }


def _disruption_reason(plan: Plan) -> str | None:
    """Return TfL's explanation, or a state that has a translation."""
    if plan.problems:
        reasons = [
            (status.reason or f"{line}: {status.description}").strip()
            for line, status in plan.problems.items()
        ]
        return _shorten(" ".join(reasons))
    if plan.status is None:
        return None
    return NO_SERVICE if plan.best is None else "none"


def _shorten(text: str) -> str:
    """Return text that fits in a state."""
    if len(text) <= MAX_STATE_LENGTH:
        return text
    return text[: MAX_STATE_LENGTH - 1].rstrip() + "…"


@dataclass(frozen=True, kw_only=True)
class JourneySensorDescription(SensorEntityDescription):
    """A sensor and how to read it from a plan."""

    value: Callable[[Plan], StateType | datetime]
    attributes: Callable[[Plan, TimeSettings], dict[str, Any]] | None = None


SENSORS = (
    JourneySensorDescription(
        key="leave_by",
        translation_key="leave_by",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda plan: plan.best.leave_by if plan.best else None,
        attributes=_leave_attributes,
    ),
    JourneySensorDescription(
        key="journey_time",
        translation_key="journey_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value=lambda plan: plan.best.option.minutes if plan.best else None,
    ),
    JourneySensorDescription(
        key="arrival",
        translation_key="arrival",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda plan: plan.best.option.arrive if plan.best else None,
    ),
    JourneySensorDescription(
        key="route",
        translation_key="route",
        value=lambda plan: _shorten(plan.best.option.route) if plan.best else None,
        attributes=_route_attributes,
    ),
    JourneySensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        value=lambda plan: plan.status,
        attributes=_status_attributes,
    ),
    JourneySensorDescription(
        key="disruption_reason",
        translation_key="disruption_reason",
        value=_disruption_reason,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors for each journey."""
    for subentry_id, coordinator in entry.runtime_data.coordinators.items():
        async_add_entities(
            [JourneySensor(coordinator, description) for description in SENSORS],
            config_subentry_id=subentry_id,
        )


class JourneySensor(JourneyEntity, SensorEntity):
    """One fact about a journey."""

    entity_description: JourneySensorDescription
    _unrecorded_attributes = frozenset({"legs", "alternatives", "reason", "lines"})

    @property
    @override
    def native_value(self) -> StateType | datetime:
        """Return the sensor's value."""
        return self.entity_description.value(self.coordinator.data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return any extra detail."""
        if self.entity_description.attributes is None:
            return None
        return self.entity_description.attributes(
            self.coordinator.data, self.coordinator.settings
        )
