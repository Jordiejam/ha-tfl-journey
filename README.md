# TfL Journey

A Home Assistant integration that answers "when do I need to leave to be there by this time?" for any number of saved London journeys.

It asks TfL's Journey Planner for trips that arrive on time. As leaving time gets close, it checks the lines on your route and moves the leave time earlier if they're disrupted.

Needs Home Assistant 2026.12 or later.

## Install

**From the Marketplace:** use this button, or add this repository as a custom repository. Download TfL Journey, then restart Home Assistant.

[![Open this repository in your Home Assistant's Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Jordiejam&repository=ha-tfl-journey&category=integration)

**By hand:** copy `custom_components/tfl_journey` to `/config/custom_components/tfl_journey`, then restart Home Assistant.

## Set up

Once it's installed and Home Assistant has restarted, use this button or follow step 1:

[![Add TfL Journey to your Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tfl_journey)

1. Go to **Settings > Devices & services > Add integration** and choose **TfL Journey**. An API key is optional. TfL allows more requests with one, and it's free from [TfL's API portal](https://api-portal.tfl.gov.uk).
2. Choose **Add journey**. Pick a zone or type a station, postcode or place, and set when you need to arrive.
3. If TfL isn't sure which place you mean, pick from its list.
4. Check the route it shows before saving. TfL will plan a believable route for a place it has misunderstood, so make sure the start and end are right.

### Backup transport and short bus rides

TfL only returns about three trips per search, so a good fallback may never appear. These advanced settings help:

- **Backup transport** runs a second search using only the types you pick, and compares its trips with the usual ones. For example, search by Tube normally, with bus and Elizabeth line as the backup.
- **Shortest bus ride** skips trips with a shorter bus ride, such as a hop to a station you'd rather walk to. When it skips any, it searches again without buses. If there's still nothing else, they're kept.

To change a journey later, open its menu and choose **Change journey**.

## Entities

Each journey is a device with these entities:

| Entity | What it tells you |
| --- | --- |
| Leave by | The latest time to leave, with spare and disruption time taken off |
| Journey time | How long the trip takes |
| Arrival | When you'd get there |
| Route | For example, "Walk 5 min > Stratford > Jubilee > Waterloo > Walk 13 min" |
| Status | The worst status on your route |
| Disruption reason | TfL's explanation, or "None". Long ones are cut short, with the full text in Status's `reason` attribute |
| Disrupted | On if there's disruption or no service |
| Arrive by | When you need to be there. You can change it |
| Spare time | Minutes to always allow. You can change it |
| Extra if minor, Extra if severe | Minutes to add when the route is disrupted. You can change them |
| Refresh | Checks TfL now |

Automations can change the editable ones. The new value is saved and is the same one you see in the journey's settings.

### Attributes

- **Leave by:** `planned_leave_by` is when you'd leave if nothing was disrupted. `disruption_minutes` is how much earlier disruption makes you leave. That can be less than the extra time you set, if another route avoids the problem.
- **Route:** `legs` and `alternatives`.
- **Status:** `reason` and `lines`.

To see these, open the entity, then choose **Details** from its menu.

### Status values

| State | Meaning |
| --- | --- |
| `good_service` | No problems on the route's lines |
| `minor_disruption` | For example, minor delays |
| `severe_disruption` | For example, severe delays, or a line that's closed or suspended |
| `no_service` | No trip arrives within 90 minutes before your time |
| `unknown` | The status couldn't be checked |

## How "Leave by" is worked out

1. The target is the next time "Arrive by" comes round. It moves to the next day once that time passes, not once you've missed the leave time.
2. Trips that arrive late, or more than 90 minutes early, are dropped.
3. For each trip, the spare time comes off the start. If a line on it is disrupted, so does the extra time for the worst line. Extra time isn't added up per line.
4. The trip with the latest leave time wins, so the route can change to avoid a problem.

Live status only counts from two hours before the planned leave time, which you can change. Before that it isn't useful, because every Tube line shows as closed overnight. Until then, Status shows any closures TfL has planned for the time of your trip, but adds no extra time for them.

Closures that TfL says will end before you leave are ignored. If a line reopens late, Leave by changes once TfL updates the end time.

A part closure is ignored if your trip doesn't use that part of the line, going by the stations TfL lists. If TfL doesn't list them, it counts. Delays and suspensions always count, wherever they are on the line.

TfL says how serious a problem is, not how many minutes late trains are. That's why the extra time is yours to set.

## If something goes wrong

- **TfL is down:** the last result stays for 30 minutes, then the sensors become unavailable. It keeps trying.
- **Only the line status is down:** the planned time still shows, and the status is unknown.
- **TfL refuses your API key:** Home Assistant asks for a new one.

Diagnostics leave out your API key, places and coordinates.

## Development

```shell
uv venv --python 3.14 .venv
uv pip install --python .venv -r requirements_test.txt
.venv/bin/pytest
```

The tests never contact TfL.

### Releasing a version

The Marketplace shows version numbers from GitHub releases. For each one, raise `version` in `manifest.json`, then publish a release on `main` with a matching tag, such as `v0.3.1`.

## Credits

Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and Geomni UK Map data © and database rights [2019].

This project isn't made or endorsed by Transport for London.
