"""Constants for TfL Journey."""

from homeassistant.const import Platform

DOMAIN = "tfl_journey"
SUBENTRY_JOURNEY = "journey"
ATTRIBUTION = "Powered by TfL Open Data"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.TIME,
]

# Shared settings, stored on the parent entry.
CONF_NORMAL_REFRESH = "normal_refresh"
CONF_WATCH_REFRESH = "watch_refresh"
DEFAULT_NORMAL_REFRESH = 30
DEFAULT_WATCH_REFRESH = 5
MIN_WATCH_REFRESH = 2

# Journey settings, stored on each subentry. A place is a TfL value or zone entity ID,
# with a readable name stored under name_key().
CONF_START = "start"
CONF_DESTINATION = "destination"
CONF_VIA = "via"
CONF_ARRIVE_BY = "arrive_by"
CONF_SPARE = "spare_time"
CONF_EXTRA_MINOR = "extra_minor"
CONF_EXTRA_SEVERE = "extra_severe"
CONF_WATCH_WINDOW = "watch_window"
CONF_MODES = "modes"
CONF_BACKUP_MODES = "backup_modes"
CONF_SHORTEST_BUS = "shortest_bus"
CONF_PREFERENCE = "preference"
CONF_WALKING_SPEED = "walking_speed"
CONF_MAX_WALKING = "max_walking_minutes"

EXTRA_TIME_KEYS = (CONF_SPARE, CONF_EXTRA_MINOR, CONF_EXTRA_SEVERE)
MAX_EXTRA_MINUTES = 180

PLACE_KEYS = (CONF_START, CONF_DESTINATION, CONF_VIA)


def name_key(place_key: str) -> str:
    return f"{place_key}_name"


DEFAULT_START = "zone.home"
JOURNEY_DEFAULTS = {
    CONF_ARRIVE_BY: "09:00:00",
    CONF_SPARE: 0,
    CONF_EXTRA_MINOR: 5,
    CONF_EXTRA_SEVERE: 15,
    CONF_WATCH_WINDOW: 120,
    CONF_MODES: [],
    CONF_BACKUP_MODES: [],
    CONF_SHORTEST_BUS: 0,
    CONF_PREFERENCE: "least_time",
    CONF_WALKING_SPEED: "average",
}

# Home Assistant needs lower case option names.
PREFERENCES = {
    "least_time": "LeastTime",
    "least_interchange": "LeastInterchange",
    "least_walking": "LeastWalking",
}
WALKING_SPEEDS = {"slow": "Slow", "average": "Average", "fast": "Fast"}
MODES = [
    "tube",
    "elizabeth-line",
    "overground",
    "dlr",
    "national-rail",
    "bus",
    "tram",
    "river-bus",
    "cable-car",
]
