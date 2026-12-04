"""Planeta wants the query string percent-encoded into the path."""

from __future__ import annotations

from datetime import date

from virtual_dev.adapters.task_tracker.planeta import PlanetaClient


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _Session:
    def __init__(self):
        self.headers = {}
        self.urls: list[str] = []

    def get(self, url, timeout):
        self.urls.append(url)
        if "graphic-users" in url:
            return _Resp([{"userId": 7, "login": "alice"}])
        return _Resp([
            {"id": 1, "ownerId": 7, "dateFrom": "2026-11-17T00:00:00.000Z",
             "dateTo": "2026-11-18T00:00:00.000Z", "type": "vacation"},
            {"id": 2, "ownerId": 7, "dateFrom": "2026-11-20T00:00:00.000Z",
             "dateTo": "2026-11-20T00:00:00.000Z", "type": "remote"},
        ])


def test_absences_and_url_encoding() -> None:
    s = _Session()
    got = PlanetaClient(url="https://planeta", cookie="", session=s).absences(
        date(2026, 11, 16), date(2026, 11, 29),
    )
    assert got == {"alice": {date(2026, 11, 17), date(2026, 11, 18)}}
    assert "/vacations/api/graphic-leaves%3FmonthYear%3D2026-11-01%26types%3Dvacation%2Csick" in s.urls[1]
