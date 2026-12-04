"""Read-only Jira client for sprint metrics.

Kept separate from :class:`JiraTaskTracker` on purpose: that adapter is
the bot's work queue, this one only reads board sprints and sprint
reports (a Jira Software endpoint the atlassian SDK does not wrap).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import requests

from virtual_dev.adapters.task_tracker.jira import (
    _install_retry_adapter,
    _parse_jira_datetime,
)
from virtual_dev.application.services.sprint_metrics import IssueDetail, SprintRef

_SPRINT_ID_RE = re.compile(r"[\[,]id=(\d+)[,\]]")
_TIMEOUT = 60


class JiraSprintReportClient:
    def __init__(
        self,
        *,
        url: str,
        token: str = "",
        session: requests.Session | None = None,
    ) -> None:
        self._base = url.rstrip("/")
        if session is None:
            if not token:
                raise ValueError("Jira token must be provided")
            session = requests.Session()
            session.headers["Authorization"] = f"Bearer {token}"
            _install_retry_adapter(session)
        session.headers.setdefault("Accept", "application/json")
        self._session = session
        self._sprint_field: str | None = None

    # -- low level ---------------------------------------------------
    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._session.get(f"{self._base}{path}", params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    # -- board / sprints ---------------------------------------------
    def board_sprints(self, board_id: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            page = self._get(
                f"/rest/agile/1.0/board/{board_id}/sprint",
                {"state": "active,closed,future", "startAt": start, "maxResults": 50},
            )
            values = page.get("values") or []
            out.extend(values)
            if page.get("isLast", True) or not values:
                return out
            start += len(values)

    def sprint_report(self, board_id: int, sprint_id: int) -> dict[str, Any]:
        data = self._get(
            "/rest/greenhopper/1.0/rapid/charts/sprintreport",
            {"rapidViewId": board_id, "sprintId": sprint_id},
        )
        return data.get("contents") or {}

    # -- issues ------------------------------------------------------
    def _sprint_field_id(self) -> str:
        if self._sprint_field is None:
            fields = self._get("/rest/api/2/field")
            for f in fields:
                schema = f.get("schema") or {}
                if schema.get("custom") == "com.pyxis.greenhopper.jira:gh-sprint":
                    self._sprint_field = f["id"]
                    break
            else:
                self._sprint_field = next(
                    (f["id"] for f in fields if f.get("name") == "Sprint"), "customfield_sprint",
                )
        return self._sprint_field

    def issue_details(self, keys: list[str]) -> dict[str, IssueDetail]:
        sprint_field = self._sprint_field_id()
        out: dict[str, IssueDetail] = {}
        for i in range(0, len(keys), 100):
            chunk = keys[i:i + 100]
            data = self._get("/rest/api/2/search", {
                "jql": f"key in ({','.join(chunk)})",
                "fields": f"labels,summary,status,{sprint_field}",
                "maxResults": len(chunk),
                "validateQuery": "false",
            })
            for issue in data.get("issues") or []:
                f = issue.get("fields") or {}
                out[issue["key"]] = IssueDetail(
                    key=issue["key"],
                    labels=tuple(f.get("labels") or ()),
                    sprint_ids=tuple(_sprint_ids(f.get(sprint_field))),
                    summary=f.get("summary") or "",
                    status=((f.get("status") or {}).get("name") or ""),
                )
        return out


def _sprint_ids(raw: Any) -> list[int]:
    """Sprint field comes as legacy toString blobs or as objects."""
    ids: list[int] = []
    for item in raw or []:
        if isinstance(item, dict) and "id" in item:
            ids.append(int(item["id"]))
        elif isinstance(item, str):
            m = _SPRINT_ID_RE.search(item)
            if m:
                ids.append(int(m.group(1)))
    return ids


def to_sprint_ref(raw: dict[str, Any]) -> SprintRef:
    start: datetime | None = _parse_jira_datetime(raw.get("startDate"))
    return SprintRef(
        id=int(raw["id"]),
        name=str(raw.get("name") or ""),
        state=str(raw.get("state") or "").lower(),
        start=start,
    )
