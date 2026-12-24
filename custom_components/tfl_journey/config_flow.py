"""Set up TfL Journey: shared settings, then one subentry per journey."""

from collections import Counter
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, override

from homeassistant.components.zone import DOMAIN as ZONE_DOMAIN
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_API_KEY, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)
from homeassistant.util import dt as dt_util
import probatio

from .api import (
    KeyRefusedError,
    NoJourneyError,
    PlaceUnclearError,
    RateLimitedError,
    TflClient,
    TflError,
)
from .const import (
    CONF_ARRIVE_BY,
    CONF_BACKUP_MODES,
    CONF_DESTINATION,
    CONF_MAX_WALKING,
    CONF_MODES,
    CONF_NORMAL_REFRESH,
    CONF_PREFERENCE,
    CONF_SHORTEST_BUS,
    CONF_START,
    CONF_VIA,
    CONF_WALKING_SPEED,
    CONF_WATCH_REFRESH,
    CONF_WATCH_WINDOW,
    DEFAULT_NORMAL_REFRESH,
    DEFAULT_START,
    DEFAULT_WATCH_REFRESH,
    DOMAIN,
    EXTRA_TIME_KEYS,
    JOURNEY_DEFAULTS,
    MAX_EXTRA_MINUTES,
    MIN_WATCH_REFRESH,
    MODES,
    PLACE_KEYS,
    PREFERENCES,
    SUBENTRY_JOURNEY,
    WALKING_SPEEDS,
    name_key,
)
from .coordinator import fetch_timetable
from .parsing import Place
from .planner import LONDON, Plan

ADVANCED = "advanced"

# How many days to try when checking a route, so that a journey can still be added
# when nothing runs tomorrow, e.g. on Christmas Eve.
DAYS_TO_TRY = 5


def _minutes_selector(low: int, high: int) -> probatio.All:
    """Return a box for whole minutes."""
    return probatio.All(
        NumberSelector(
            NumberSelectorConfig(
                min=low,
                max=high,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="min",
            )
        ),
        probatio.Coerce(int),
    )


def _choice_selector(
    options: list[str], translation_key: str, *, multiple: bool = False
) -> SelectSelector:
    """Return a drop-down with translated labels."""
    return SelectSelector(
        SelectSelectorConfig(
            options=options,
            translation_key=translation_key,
            multiple=multiple,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _error_key(err: TflError) -> str:
    """Return the message to show for a TfL error."""
    if isinstance(err, KeyRefusedError):
        return "key_refused"
    if isinstance(err, NoJourneyError):
        return "no_route"
    if isinstance(err, RateLimitedError):
        return "rate_limited"
    return "cannot_connect"


API_KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

SHARED_SCHEMA = probatio.Schema(
    {
        probatio.Optional(probatio.Secret(CONF_API_KEY)): API_KEY_SELECTOR,
        probatio.Required(
            CONF_NORMAL_REFRESH, default=DEFAULT_NORMAL_REFRESH
        ): _minutes_selector(5, 120),
        probatio.Required(
            CONF_WATCH_REFRESH, default=DEFAULT_WATCH_REFRESH
        ): _minutes_selector(MIN_WATCH_REFRESH, 30),
    }
)
REAUTH_SCHEMA = probatio.Schema(
    {probatio.Optional(probatio.Secret(CONF_API_KEY)): API_KEY_SELECTOR}
)


class TflJourneyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the settings every journey shares."""

    VERSION = 1

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the kinds of subentry: just journeys."""
        return {SUBENTRY_JOURNEY: JourneySubentryFlow}

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start adding the integration."""
        return await self.async_step_shared()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start changing the shared settings."""
        return await self.async_step_shared()

    async def async_step_shared(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the shared settings."""
        adding = self.source == SOURCE_USER
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (errors := await self._async_check_key(user_input)):
                if adding:
                    return self.async_create_entry(title="TfL Journey", data=user_input)
                return self.async_update_reload_and_abort(
                    self._get_reconfigure_entry(), data=user_input
                )
        elif not adding:
            user_input = dict(self._get_reconfigure_entry().data)
        return self.async_show_form(
            step_id="shared",
            data_schema=self.add_suggested_values_to_schema(SHARED_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start replacing an API key that TfL refused."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API key, or none."""
        errors: dict[str, str] = {}
        if user_input is not None and not (
            errors := await self._async_check_key(user_input)
        ):
            entry = self._get_reauth_entry()
            data = {**entry.data, CONF_API_KEY: user_input.get(CONF_API_KEY)}
            return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=REAUTH_SCHEMA, errors=errors
        )

    async def _async_check_key(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Return an error if TfL can't be reached or refuses the key."""
        session = async_get_clientsession(self.hass)
        try:
            await TflClient(session, user_input.get(CONF_API_KEY)).check()
        except TflError as err:
            return {"base": _error_key(err)}
        return {}


class JourneySubentryFlow(ConfigSubentryFlow):
    """Add or change one journey."""

    def __init__(self) -> None:
        """Start with the default settings."""
        self._name = ""
        self._data: dict[str, Any] = dict(JOURNEY_DEFAULTS)
        self._choices: dict[str, list[Place]] = {}
        self._plan: Plan | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Start adding a journey, from home unless told otherwise."""
        if home := self.hass.states.get(DEFAULT_START):
            self._data[CONF_START] = DEFAULT_START
            self._data[name_key(CONF_START)] = home.name
        return await self.async_step_details()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Start changing a journey."""
        subentry = self._get_reconfigure_subentry()
        self._name = subentry.title
        self._data = {**JOURNEY_DEFAULTS, **subentry.data}
        return await self.async_step_details()

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask for the journey's settings."""
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        if user_input is None:
            return self._show_details()
        self._read_details(user_input)
        if CONF_DESTINATION not in self._data:
            return self._show_details({CONF_DESTINATION: "destination_missing"})
        if self._data[CONF_START] == self._data[CONF_DESTINATION]:
            return self._show_details({CONF_DESTINATION: "same_place"})
        return await self._async_find_route()

    async def async_step_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask which place was meant, when TfL isn't sure."""
        if user_input is None:
            return self.async_show_form(
                step_id="pick",
                data_schema=probatio.Schema(
                    {
                        probatio.Required(key): SelectSelector(
                            SelectSelectorConfig(
                                options=[
                                    SelectOptionDict(
                                        value=place.value, label=place.name
                                    )
                                    for place in places
                                ],
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        )
                        for key, places in self._choices.items()
                    }
                ),
            )
        for key, value in user_input.items():
            names = {place.value: place.name for place in self._choices[key]}
            self._data[key] = value
            self._data[name_key(key)] = names[value]
        return await self._async_find_route()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Show the real route. TfL guesses at nonsense, so always ask."""
        return self.async_show_menu(
            step_id="confirm",
            menu_options=["save", "details"],
            description_placeholders=self._describe_plan(),
        )

    async def async_step_save(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Save the journey."""
        if self.source == SOURCE_USER:
            return self.async_create_entry(title=self._name, data=self._data)
        return self.async_update_reload_and_abort(
            self._get_entry(),
            self._get_reconfigure_subentry(),
            title=self._name,
            data=self._data,
        )

    async def _async_find_route(self) -> SubentryFlowResult:
        """Look the journey up, then confirm it or explain what went wrong."""
        try:
            self._plan = await self._async_plan()
        except PlaceUnclearError as err:
            unknown = [key for key, places in err.choices.items() if not places]
            if unknown or not err.choices:
                return self._show_details(
                    dict.fromkeys(unknown or ["base"], "place_not_found")
                )
            self._choices = err.choices
            return await self.async_step_pick()
        except TflError as err:
            return self._show_details({"base": _error_key(err)})
        return await self.async_step_confirm()

    async def _async_plan(self) -> Plan:
        """Return a plan for the next day that has a usable trip."""
        client = self._get_entry().runtime_data.client
        now = dt_util.utcnow()
        for days in range(DAYS_TO_TRY):
            timetable = await fetch_timetable(
                self.hass, client, self._data, now + timedelta(days=days)
            )
            if timetable.options:
                return timetable.plan(None, now)
        raise NoJourneyError("No usable trip in the next few days")

    def _describe_plan(self) -> dict[str, str]:
        """Return the text for the confirmation step."""
        assert self._plan and self._plan.best
        best = self._plan.best
        leave = best.leave_by.astimezone(LONDON)
        arrive = best.option.arrive.astimezone(LONDON)
        return {
            "start": best.option.legs[0].origin,
            "destination": best.option.legs[-1].destination,
            "route": best.option.route,
            "minutes": str(best.option.minutes),
            "leave": f"{leave:%H:%M}",
            "arrive": f"{arrive:%H:%M}",
            "date": f"{arrive:%a} {arrive.day} {arrive:%b}",
        }

    def _read_details(self, user_input: dict[str, Any]) -> None:
        """Copy the form into the data we save."""
        details = dict(user_input)
        details |= details.pop(ADVANCED)
        self._name = details.pop(CONF_NAME).strip()
        data = {key: details[key] for key in JOURNEY_DEFAULTS}
        if max_walking := details.get(CONF_MAX_WALKING):
            data[CONF_MAX_WALKING] = max_walking
        for key in PLACE_KEYS:
            if name := details.get(key, "").strip():
                data[key] = self._known_places(key).get(name, name)
                data[name_key(key)] = name
        self._data = data

    def _show_details(self, errors: dict[str, str] | None = None) -> SubentryFlowResult:
        """Show the settings form, filled in with what we have so far."""
        shown = {
            **self._data,
            **{key: self._data.get(name_key(key)) for key in PLACE_KEYS},
        }
        values = {CONF_NAME: self._name, **shown, ADVANCED: shown}
        return self.async_show_form(
            step_id="details",
            data_schema=self.add_suggested_values_to_schema(
                self._details_schema(), values
            ),
            errors=errors,
        )

    def _details_schema(self) -> probatio.Schema:
        """Return the settings form."""
        advanced = probatio.Schema(
            {
                **{
                    probatio.Required(key): _minutes_selector(0, MAX_EXTRA_MINUTES)
                    for key in EXTRA_TIME_KEYS
                },
                probatio.Required(CONF_WATCH_WINDOW): _minutes_selector(0, 720),
                probatio.Optional(CONF_MODES, default=[]): _choice_selector(
                    MODES, CONF_MODES, multiple=True
                ),
                probatio.Optional(CONF_BACKUP_MODES, default=[]): _choice_selector(
                    MODES, CONF_MODES, multiple=True
                ),
                probatio.Required(CONF_SHORTEST_BUS): _minutes_selector(0, 60),
                probatio.Required(CONF_PREFERENCE): _choice_selector(
                    list(PREFERENCES), CONF_PREFERENCE
                ),
                probatio.Required(CONF_WALKING_SPEED): _choice_selector(
                    list(WALKING_SPEEDS), CONF_WALKING_SPEED
                ),
                probatio.Optional(CONF_MAX_WALKING): _minutes_selector(1, 240),
                probatio.Optional(CONF_VIA): self._place_selector(CONF_VIA),
            }
        )
        return probatio.Schema(
            {
                probatio.Required(CONF_NAME): TextSelector(),
                probatio.Required(CONF_START): self._place_selector(CONF_START),
                # Optional only because HA fills in required lists by itself.
                probatio.Optional(CONF_DESTINATION): self._place_selector(
                    CONF_DESTINATION
                ),
                probatio.Required(CONF_ARRIVE_BY): TimeSelector(),
                probatio.Required(ADVANCED): section(advanced, {"collapsed": True}),
            }
        )

    def _known_places(self, key: str) -> dict[str, str]:
        """Return the places we can offer, as name to what we save.

        The form uses names throughout, because a list that accepts typed text shows
        its values rather than its labels. Zones that share a name show their ID too.
        """
        zones = self.hass.states.async_all(ZONE_DOMAIN)
        uses = Counter(zone.name for zone in zones)
        places = {
            zone.name
            if uses[zone.name] == 1
            else f"{zone.name} ({zone.entity_id})": zone.entity_id
            for zone in zones
        }
        if key in self._data:
            places[self._data[name_key(key)]] = self._data[key]
        return places

    def _place_selector(self, key: str) -> SelectSelector:
        """Return a list of zones that also accepts typed text."""
        return SelectSelector(
            SelectSelectorConfig(
                options=list(self._known_places(key)),
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
