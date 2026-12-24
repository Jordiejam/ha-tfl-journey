"""Diagnostics for TfL Journey.

These get pasted into public bug reports, so places are redacted, and trips are
described without stop names because the first one can be a home address.
"""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant

from .const import PLACE_KEYS, name_key
from .coordinator import JourneyCoordinator, TflConfigEntry
from .planner import Choice, Plan

TO_REDACT = {CONF_API_KEY, *PLACE_KEYS, *map(name_key, PLACE_KEYS)}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TflConfigEntry
) -> dict[str, Any]:
    """Return the settings and current plans, without anything private."""
    return {
        "shared": async_redact_data(entry.data, TO_REDACT),
        "journeys": [
            _describe_journey(coordinator)
            for coordinator in entry.runtime_data.coordinators.values()
        ],
    }


def _describe_journey(coordinator: JourneyCoordinator) -> dict[str, Any]:
    plan = coordinator.data_or_none
    return {
        "settings": async_redact_data(coordinator.subentry.data, TO_REDACT),
        "last_update_success": coordinator.last_update_success,
        "refresh_seconds": coordinator.update_interval.total_seconds()
        if coordinator.update_interval
        else None,
        "plan": _describe_plan(plan) if plan else None,
    }


def _describe_plan(plan: Plan) -> dict[str, Any]:
    return {
        "target": plan.target.isoformat(),
        "watching": plan.watching,
        "status": plan.status,
        "best": _describe_choice(plan.best) if plan.best else None,
        "alternatives": [_describe_choice(choice) for choice in plan.alternatives],
    }


def _describe_choice(choice: Choice) -> dict[str, Any]:
    return {
        "leave_by": choice.leave_by.isoformat(),
        "depart": choice.option.depart.isoformat(),
        "arrive": choice.option.arrive.isoformat(),
        "status": choice.status,
        "line_statuses": {
            line: status.description for line, status in choice.line_statuses.items()
        },
        "legs": [
            {"mode": leg.mode, "minutes": leg.minutes, "lines": list(leg.lines)}
            for leg in choice.option.legs
        ],
    }
