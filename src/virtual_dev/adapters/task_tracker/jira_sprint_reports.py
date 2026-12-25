"""Read-only Jira client for sprint metrics.

Kept separate from :class:`JiraTaskTracker` on purpose: that adapter is
the bot's work queue, this one only reads board sprints, sprint reports
(a Jira Software endpoint the atlassian SDK does not wrap), issue
history and worklogs.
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
from virtual_dev.application.services.sprint_metrics import IssueDetail, SprintRef, Worklog
from virtual_dev.application.services.sprint_metrics_extra import worked_day

_SPRINT_ID_RE = re.compile(r"[\[,]id=(\d+)[,\]]")
_SPRINT_NAME_RE = re.compile(r"[\[,]name=([^,\]]*)[,\]]")
APPROVED_LABEL = "dm-tl-approved"
_THREAD_RE = re.compile(r"mm\.2gis\.one/", re.I)


def dor_text_flags(description: str) -> tuple[str, ...]:
    """Sections of the description the DoR asks for (as in Jira Structure 925, column DoR)."""
    d = description.lower()
    out = []
    if "dod" in d or "как поймём, что готово" in d:
        out.append("dod")
    if "что сломалось" in d:
        out.append("broken")
    if "h3. источник" in d and "h3. данные" in d:
        out.append("source_data")
    return tuple(out)
_TIMEOUT = 60
_IN_PROGRESS = "In Progress"
_RETURN_FROM = {"In Review", "Testing"}


class JiraSprintReportClient:
    def __init__(
        self,
        *,
        url: str,
        token: str = "",
        session: requests.Session | None = None,
        customer_field: str = "customfield_32545",
    ) -> None:
        self._base = url.rstrip("/")
        self._customer_field = customer_field
        if session is None:
            if not token:
                raise ValueError("Jira token must be provided")
            session = requests.Session()
            session.headers["Authorization"] = f"Bearer {token}"
            _install_retry_adapter(session)
        session.headers.setdefault("Accept", "application/json")
        self._session = session
        self._fields: dict[str, str] | None = None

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
    def _field_ids(self) -> dict[str, str]:
        if self._fields is None:
            fields = self._get("/rest/api/2/field")
            ids: dict[str, str] = {}
            for f in fields:
                custom = (f.get("schema") or {}).get("custom") or ""
                if custom == "com.pyxis.greenhopper.jira:gh-sprint":
                    ids["sprint"] = f["id"]
                elif custom == "com.pyxis.greenhopper.jira:gh-epic-link":
                    ids["epic"] = f["id"]
                elif f.get("name") == "Story Points" and "sp" not in ids:
                    ids["sp"] = f["id"]
            ids.setdefault("sprint", "customfield_12142")
            ids.setdefault("epic", "customfield_12143")
            ids.setdefault("sp", "customfield_10080")
            self._fields = ids
        return self._fields

    def _search(self, jql: str, *, limit: int = 100, start: int = 0) -> dict[str, Any]:
        f = self._field_ids()
        return self._get("/rest/api/2/search", {
            "jql": jql,
            "fields": ",".join([
                "labels", "summary", "status", "project", "assignee", "priority",
                "issuetype", "components", "resolutiondate", "worklog",
                "description", "created", "creator", "duedate", "resolution", self._customer_field,
                f["sprint"], f["epic"], f["sp"],
            ]),
            "expand": "changelog",
            "maxResults": limit,
            "startAt": start,
            "validateQuery": "false",
        })

    def issue_details(self, keys: list[str]) -> dict[str, IssueDetail]:
        out: dict[str, IssueDetail] = {}
        for i in range(0, len(keys), 50):
            chunk = keys[i:i + 50]
            data = self._search(f"key in ({','.join(chunk)})", limit=len(chunk))
            for issue in data.get("issues") or []:
                out[issue["key"]] = self._to_detail(issue)
        return out

    def raw_search(self, jql: str, fields: list[str], *, max_issues: int = 5000,
                   changelog: bool = False) -> list[dict[str, Any]]:
        """Issues as Jira returns them, only the given fields (paged; changelog on request)."""
        out: list[dict[str, Any]] = []
        while len(out) < max_issues:
            params = {
                "jql": jql, "fields": ",".join(fields), "maxResults": 100,
                "startAt": len(out), "validateQuery": "false",
            }
            if changelog:
                params["expand"] = "changelog"
            data = self._get("/rest/api/2/search", params)
            issues = data.get("issues") or []
            out.extend(issues)
            if not issues or len(out) >= int(data.get("total") or 0):
                break
        return out

    def add_label(self, key: str, label: str) -> None:
        """Add one label to an issue (keeps the others)."""
        resp = self._session.put(f"{self._base}/rest/api/2/issue/{key}",
                                 json={"update": {"labels": [{"add": label}]}}, timeout=_TIMEOUT)
        resp.raise_for_status()

    def count(self, jql: str) -> int:
        data = self._get("/rest/api/2/search", {
            "jql": jql, "maxResults": 0, "fields": "key", "validateQuery": "false",
        })
        return int(data.get("total") or 0)

    def search_details(self, jql: str, *, max_issues: int = 2000) -> dict[str, IssueDetail]:
        """Every issue a JQL returns, as details (paged)."""
        out: dict[str, IssueDetail] = {}
        offset = 0
        while offset < max_issues:
            data = self._search(jql, limit=50, start=offset)
            issues = data.get("issues") or []
            for issue in issues:
                out[issue["key"]] = self._to_detail(issue)
            offset += len(issues)
            if not issues or offset >= int(data.get("total") or 0):
                break
        return out

    def issues_with_worklogs(self, start: str, end: str, logins: list[str]) -> dict[str, IssueDetail]:
        """Every issue the team logged time on between two dates (inclusive)."""
        who = ",".join(f'"{x}"' for x in logins)
        jql = (
            f'worklogDate >= "{start}" AND worklogDate <= "{end}" '
            f"AND (project in (DM, BOTS) OR assignee in ({who}))"
        )
        out: dict[str, IssueDetail] = {}
        offset = 0
        while True:
            data = self._search(jql, limit=50, start=offset)
            issues = data.get("issues") or []
            for issue in issues:
                out[issue["key"]] = self._to_detail(issue)
            offset += len(issues)
            if not issues or offset >= int(data.get("total") or 0):
                return out

    def _worklogs(self, key: str, field: dict[str, Any] | None) -> tuple[Worklog, ...]:
        field = field or {}
        items = field.get("worklogs") or []
        if int(field.get("total") or 0) > len(items):
            items = self._get(f"/rest/api/2/issue/{key}/worklog").get("worklogs") or []
        return tuple(
            Worklog(
                day=str(w.get("started") or "")[:10],
                hours=round(float(w.get("timeSpentSeconds") or 0) / 3600, 2),
                author=str((w.get("author") or {}).get("name") or ""),
            )
            for w in items
        )

    def _to_detail(self, issue: dict[str, Any]) -> IssueDetail:
        f = issue.get("fields") or {}
        ids = self._field_ids()
        in_progress_at: datetime | None = None
        returns = 0
        last_activity: datetime | None = None
        sprint_added: list[tuple[int, str, str]] = []
        approved_by = approved_at = ""
        status_changes: list[tuple[str, str, str]] = []
        histories = ((issue.get("changelog") or {}).get("histories")) or []
        sp_set_at: datetime | None = None
        for h in sorted(histories, key=lambda x: x.get("created") or ""):
            at = _parse_jira_datetime(h.get("created"))
            who = str((h.get("author") or {}).get("name") or "")
            for item in h.get("items") or []:
                if item.get("field") == "labels":
                    before_l = set(str(item.get("fromString") or "").split())
                    after_l = set(str(item.get("toString") or "").split())
                    if APPROVED_LABEL in after_l - before_l and not approved_by:
                        approved_by, approved_at = who, str(h.get("created") or "")
                    continue
                if item.get("field") == "Sprint":
                    before = set(_id_list(item.get("from")))
                    for sid in _id_list(item.get("to")):
                        if sid not in before:
                            sprint_added.append((sid, who, str(h.get("created") or "")))
                    continue
                if item.get("field") == "Story Points":
                    sp_set_at = at
                    continue
                if item.get("field") != "status":
                    continue
                # Only a status change (or a worklog below) is movement: moving the issue
                # into the next sprint or editing labels is not work on it.
                if at is not None:
                    last_activity = at
                status_changes.append((
                    str(h.get("created") or ""), str(item.get("fromString") or ""),
                    str(item.get("toString") or ""),
                ))
                if item.get("toString") == _IN_PROGRESS:
                    if in_progress_at is None:
                        in_progress_at = _parse_jira_datetime(h.get("created"))
                    if item.get("fromString") in _RETURN_FROM:
                        returns += 1
        assignee = f.get("assignee") or {}
        sp = f.get(ids["sp"])
        worklogs = self._worklogs(issue["key"], f.get("worklog"))
        for w in worklogs:
            # A worklog is dated the day of the daily; the work was the working day before.
            wd = _parse_jira_datetime(worked_day(w.day) + "T23:00:00.000+0000") if w.day else None
            if wd is not None and (last_activity is None or wd > last_activity):
                last_activity = wd
        raw_sprints = f.get(ids["sprint"])
        return IssueDetail(
            key=issue["key"],
            labels=tuple(f.get("labels") or ()),
            sprint_ids=tuple(_sprint_ids(f.get(ids["sprint"]))),
            summary=f.get("summary") or "",
            status=((f.get("status") or {}).get("name") or ""),
            project=((f.get("project") or {}).get("key") or issue["key"].split("-")[0]),
            assignee=str(assignee.get("name") or ""),
            assignee_name=str(assignee.get("displayName") or ""),
            priority=((f.get("priority") or {}).get("name") or ""),
            issuetype=((f.get("issuetype") or {}).get("name") or ""),
            components=tuple(c.get("name") or "" for c in f.get("components") or ()),
            epic=str(f.get(ids["epic"]) or ""),
            story_points=float(sp) if isinstance(sp, (int, float)) else None,
            resolved=_parse_jira_datetime(f.get("resolutiondate")),
            in_progress_at=in_progress_at,
            returns=returns,
            worklogs=worklogs,
            sprint_names=tuple(_sprint_names(raw_sprints)),
            sprint_added=tuple(sprint_added),
            created=_parse_jira_datetime(f.get("created")),
            creator=str((f.get("creator") or {}).get("name") or ""),
            # Set at creation: the changelog has no record of it, the creator put it.
            approved_by=approved_by or (str((f.get("creator") or {}).get("name") or "")
                                        if APPROVED_LABEL in (f.get("labels") or ()) else ""),
            approved_at=approved_at,
            last_activity=last_activity,
            has_thread_link=bool(_THREAD_RE.search(str(f.get("description") or ""))),
            customer=str(f.get(self._customer_field) or "").strip(),
            has_due=bool(f.get("duedate")),
            resolution=str((f.get("resolution") or {}).get("name") or ""),
            dor_text=dor_text_flags(str(f.get("description") or "")),
            status_changes=tuple(status_changes),
            sp_set_at=sp_set_at or _parse_jira_datetime(f.get("created")),
        )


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


def _sprint_names(raw: Any) -> list[str]:
    names: list[str] = []
    for item in raw or []:
        if isinstance(item, dict):
            names.append(str(item.get("name") or ""))
        elif isinstance(item, str):
            m = _SPRINT_NAME_RE.search(item)
            names.append(m.group(1) if m else "")
    return names


def _id_list(raw: Any) -> list[int]:
    """Changelog Sprint values: "123, 456" -> [123, 456]."""
    out: list[int] = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def to_sprint_ref(raw: dict[str, Any]) -> SprintRef:
    start: datetime | None = _parse_jira_datetime(raw.get("startDate"))
    return SprintRef(
        id=int(raw["id"]),
        name=str(raw.get("name") or ""),
        state=str(raw.get("state") or "").lower(),
        start=start,
    )
