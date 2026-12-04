"""Absences (vacation, sick leave) from planeta.2gis.ru.

Planeta has no service tokens, so the client rides a team lead's session
cookie (``PLANETA_COOKIE``). When it expires the collector keeps working
and the dashboard shows availability as unknown.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import requests

_TIMEOUT = 60
# Days off that reduce availability. business_trip / remote are working days.
_ABSENT_TYPES = ("vacation", "sick")


class PlanetaClient:
    def __init__(self, *, url: str, cookie: str, session: requests.Session | None = None) -> None:
        self._base = url.rstrip("/")
        if session is None:
            session = requests.Session()
            session.headers["Cookie"] = cookie
        session.headers.setdefault("Accept", "application/json")
        self._session = session

    def _get(self, path_with_query: str) -> Any:
        # Planeta's API expects the query string percent-encoded INTO the
        # path (that is what its own frontend sends).
        path, _, query = path_with_query.partition("?")
        url = f"{self._base}{path}" + (quote("?" + query, safe="%") if query else "")
        resp = self._session.get(url, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def absences(self, start: date, end: date) -> dict[str, set[date]]:
        """login -> set of absent days within [start, end]."""
        users = self._get("/vacations/api/graphic-users?isByFuncManager=false&isByManager=true")
        by_id = {int(u["userId"]): str(u.get("login") or "") for u in users if u.get("userId")}
        if not by_id:
            return {}
        ids = "%2C".join(str(i) for i in by_id)
        types = "%2C".join(_ABSENT_TYPES)
        months = sorted({date(d.year, d.month, 1) for d in _days(start, end)})
        seen: set[int] = set()
        out: dict[str, set[date]] = {}
        for m in months:
            leaves = self._get(
                f"/vacations/api/graphic-leaves?monthYear={m.isoformat()}&types={types}&userIds={ids}"
            )
            for leave in leaves or []:
                if leave.get("id") in seen or leave.get("type") not in _ABSENT_TYPES:
                    continue
                seen.add(leave.get("id"))
                login = by_id.get(int(leave.get("ownerId") or 0))
                if not login:
                    continue
                d_from = date.fromisoformat(str(leave["dateFrom"])[:10])
                d_to = date.fromisoformat(str(leave["dateTo"])[:10])
                for d in _days(max(d_from, start), min(d_to, end)):
                    out.setdefault(login, set()).add(d)
        return out


def _days(a: date, b: date) -> list[date]:
    return [a + timedelta(days=i) for i in range((b - a).days + 1)] if b >= a else []
