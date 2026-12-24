"""A stand-in for TfL, replying in the format the real API uses."""

from datetime import datetime, timedelta
import re
from typing import Any

import aiohttp
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

GOOD, MINOR_DELAYS, SEVERE_DELAYS, CLOSED = 10, 9, 6, 20
PLANNED_CLOSURE, PART_CLOSURE = 4, 5
BACKUP = "bus,elizabeth-line"
NAMES = {"district": "District", "jubilee": "Jubilee", "c2c": "c2c"}


def line(line_id: str) -> dict[str, Any]:
    return {"lineIdentifier": {"id": line_id, "name": NAMES.get(line_id, line_id)}}


def journey(start: str, end: str, *lines: str) -> dict[str, Any]:
    """Return a short walk, then a leg per line. Stops are stop0, stop1 and so on."""
    begin, finish = datetime.fromisoformat(start), datetime.fromisoformat(end)
    minutes = int((finish - begin) / timedelta(minutes=1))
    ride = (finish - begin) / (len(lines) or 1)
    legs = []
    for number, line_id in enumerate(lines):
        depart, arrive = begin + ride * number, begin + ride * (number + 1)
        legs.append(
            {
                "mode": {"id": "bus" if line_id.isdigit() else "tube"},
                "duration": round(ride / timedelta(minutes=1)),
                "departureTime": depart.isoformat(timespec="seconds"),
                "arrivalTime": arrive.isoformat(timespec="seconds"),
                "departurePoint": {
                    "naptanId": f"stop{number}",
                    "commonName": "Aville Underground Station"
                    if number == 0
                    else f"Change {number} Underground Station",
                },
                "arrivalPoint": {
                    "commonName": "Beeton Underground Station"
                    if number == len(lines) - 1
                    else f"Change {number + 1} Underground Station"
                },
                "path": {"stopPoints": [{"id": f"stop{number + 1}"}]},
                "instruction": {"summary": f"{NAMES.get(line_id, line_id)} line"},
                "routeOptions": [line(line_id)],
            }
        )
    legs.insert(
        0,
        {
            "mode": {"id": "walking"},
            "duration": 0,
            "departureTime": start,
            "arrivalTime": start,
            "departurePoint": {"commonName": "1 Private Road"},
            "arrivalPoint": {"commonName": "Aville Underground Station"},
            "instruction": {"summary": "Walk"},
            "routeOptions": [],
        },
    )
    return {
        "startDateTime": start,
        "arrivalDateTime": end,
        "duration": minutes,
        "legs": legs,
    }


class FakeTfl:
    """Answers TfL requests. Tests change its attributes to change the answers."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        self.trips = [("08:10", "08:59", "district")]
        self.backup_trips: list[tuple[str, ...]] = []
        self.backup_down = False
        self.no_bus_trips: list[tuple[str, ...]] = []
        self.journeys: list[dict[str, Any]] | None = None
        self.severities: dict[str, int] = {}
        self.planned: dict[str, int] = {}
        self.periods: list[tuple[str, str]] = []
        self.line_periods: dict[str, list[tuple[str, str]]] = {}
        self.closed_stops: dict[str, list[str]] = {}
        self.reason = "Something about {}"
        self.bad_keys: set[str] = set()
        self.journey_status = 200
        self.line_status = 200
        self.headers: dict[str, str] = {}
        self.down = False
        self.failing_place: str | None = None
        self.unclear: dict[str, Any] | None = None
        self.journey_calls: list[URL] = []
        self.status_calls: list[URL] = []
        mocker.get(
            re.compile(r"^https://api\.tfl\.gov\.uk/"),
            side_effect=self._answer,
        )

    async def _answer(self, method: str, url: URL, data: Any) -> Any:
        if self.down:
            raise aiohttp.ClientConnectionError("down")
        if url.query.get("app_key") in self.bad_keys:
            return AiohttpClientMockResponse(
                "get", url, status=429, text="Invalid app_key is provided."
            )
        if url.path.startswith("/Line/Meta"):
            return self._reply(url, self.journey_status, [])
        if url.path.startswith("/Line/"):
            self.status_calls.append(url)
            return self._reply(url, self.line_status, self._statuses(url))
        self.journey_calls.append(url)
        if self.backup_down and url.query.get("mode") == BACKUP:
            return self._reply(url, 500, {})
        if self.failing_place and self.failing_place in url.path:
            return self._reply(url, 500, {})
        if self.unclear and "Unclear" in url.path:
            return self._reply(url, 300, self.unclear)
        return self._reply(url, self.journey_status, {"journeys": self._trips(url)})

    def _reply(self, url: URL, status: int, payload: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            "get", url, status=status, json=payload, headers=self.headers
        )

    def _trips(self, url: URL) -> list[dict[str, Any]]:
        if self.journeys is not None:
            return self.journeys
        day = datetime.strptime(url.query["date"], "%Y%m%d").date().isoformat()
        mode = url.query.get("mode", "bus")
        trips = self.trips
        if mode == BACKUP:
            trips = self.backup_trips
        elif "bus" not in mode.split(","):
            trips = self.no_bus_trips or self.trips
        return [
            journey(f"{day}T{start}:00", f"{day}T{end}:00", *lines)
            for start, end, *lines in trips
        ]

    def _statuses(self, url: URL) -> list[dict[str, Any]]:
        severities = self.planned if "/to/" in url.path else self.severities
        return [
            {
                "id": line_id,
                "lineStatuses": [
                    {
                        "validityPeriods": [
                            {"fromDate": begin, "toDate": end, "isNow": False}
                            for begin, end in self.line_periods.get(
                                line_id, self.periods
                            )
                        ],
                        "statusSeverity": severities.get(line_id, GOOD),
                        "statusSeverityDescription": "Described by TfL",
                        "reason": self.reason.format(line_id),
                        "disruption": {
                            "affectedStops": [
                                {"naptanId": stop}
                                for stop in self.closed_stops.get(line_id, [])
                            ]
                        },
                    }
                ],
            }
            for line_id in url.path.split("/")[2].split(",")
            if severities.get(line_id) != -1
        ]
