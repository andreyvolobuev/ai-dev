"""Read-only GitLab client: merge requests opened by team members.

Used by sprint metrics to see code work that has no planned Jira task
behind it (MR without a ticket, MR on a ticket outside the sprint, MR
in another team's repository).
"""

from __future__ import annotations

import re
from typing import Any

import requests

from virtual_dev.adapters.task_tracker.jira import _install_retry_adapter
from virtual_dev.application.services.sprint_metrics import MergeRequestInfo

_TIMEOUT = 60


# Not written by hand: lock files, generated code, DB migrations. Left out of the MR size.
_NOT_CODE_RE = re.compile(
    r"(?:^|/)(?:[^/]*\.lock|package-lock\.json|go\.sum|uv\.lock)$|_pb2(?:_grpc)?\.pyi?$|\.pb\.go$"
    r"|generated|(?:^|/)migrations?/|alembic/versions/",
    re.IGNORECASE,
)

def open_at(m: MergeRequestInfo, at: str) -> bool:
    """Was the MR open at ``at`` (ISO prefix): created before, merged and closed after."""
    if not m.created_at or m.created_at[:23] > at:
        return False
    if m.merged_at and m.merged_at[:23] <= at:
        return False
    return not (m.closed_at and m.closed_at[:23] <= at)


def as_of(m: MergeRequestInfo, at: str) -> MergeRequestInfo:
    """The MR as it was at ``at``: open (Draft is today's flag, the past one is unknown)."""
    from dataclasses import replace
    return replace(m, state="opened", merged_at="", closed_at="")


class GitlabActivityClient:
    def __init__(self, *, url: str, token: str = "", session: requests.Session | None = None) -> None:
        self._base = url.rstrip("/")
        if session is None:
            session = requests.Session()
            session.headers["PRIVATE-TOKEN"] = token
            _install_retry_adapter(session)
        self._session = session

    def merge_requests(self, authors: list[str], start: str, end: str,
                       include_open: bool = False) -> list[MergeRequestInfo]:
        """MRs of ``authors`` (any repo) that belong to the window [start, end] (dates):
        merged in it, or closed unmerged after being created in it. With ``include_open``
        (the running sprint) every MR still open too, whenever it was created."""
        lo, hi = f"{start}T00:00:00", f"{end}T23:59:59.999"
        seen: dict[str, MergeRequestInfo] = {}
        for author in authors:
            for m in self._list({"author_username": author, "state": "all",
                                 "updated_after": f"{start}T00:00:00Z"}):
                merged_in = bool(m.merged_at) and lo <= m.merged_at[:23] <= hi
                closed_in = m.state == "closed" and lo <= m.created_at[:23] <= hi
                if not include_open and open_at(m, hi):
                    # Open at the sprint's end first: closed or merged later, it still waited then.
                    seen[m.url] = as_of(m, hi)
                elif merged_in or closed_in or (include_open and m.state == "opened"):
                    seen[m.url] = m
            for m in self._list({"author_username": author, "state": "opened"}):
                if include_open:
                    seen[m.url] = m
                elif m.url not in seen and m.created_at[:23] <= hi:
                    seen[m.url] = m  # still open now: it was open at the sprint's end too
        return list(seen.values())

    def open_in_groups(self, groups: tuple[str, ...] | list[str]) -> list[MergeRequestInfo]:
        """Every open MR in the team's GitLab groups (subgroups too), whoever opened it:
        people who left the team leave MRs behind as well."""
        from urllib.parse import quote

        out: list[MergeRequestInfo] = []
        for g in groups:
            out.extend(self._list({"state": "opened", "include_subgroups": "true"},
                                  path=f"/api/v4/groups/{quote(g, safe='')}/merge_requests"))
        return out

    def _list(self, params: dict[str, Any], path: str = "/api/v4/merge_requests") -> list[MergeRequestInfo]:
        out: list[MergeRequestInfo] = []
        page = 1
        extra = {"scope": "all"} if path == "/api/v4/merge_requests" else {}
        while True:
            resp = self._session.get(
                f"{self._base}{path}",
                params={**extra, "per_page": 100, "page": page, **params},
                timeout=_TIMEOUT,
            )
            resp.raise_for_status()
            items: list[dict[str, Any]] = resp.json()
            for m in items:
                ref = str((m.get("references") or {}).get("full") or "")
                out.append(MergeRequestInfo(
                    author=str((m.get("author") or {}).get("username") or ""),
                    repo=ref.split("!")[0],
                    iid=int(m.get("iid") or 0),
                    title=str(m.get("title") or ""),
                    source_branch=str(m.get("source_branch") or ""),
                    description=str(m.get("description") or ""),
                    created_at=str(m.get("created_at") or ""),
                    state=str(m.get("state") or ""),
                    url=str(m.get("web_url") or ""),
                    merged_at=str(m.get("merged_at") or ""),
                    project_id=int(m.get("project_id") or 0),
                    draft=bool(m.get("draft") or m.get("work_in_progress")),
                    updated_at=str(m.get("updated_at") or ""),
                    closed_at=str(m.get("closed_at") or "") if m.get("state") == "closed" else "",
                ))
            if len(items) < 100:
                return out
            page += 1

    def discussions(self, project_id: int, iid: int) -> list[dict[str, Any]]:
        """All discussions of one MR (system notes included: approvals live there)."""
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self._session.get(
                f"{self._base}/api/v4/projects/{project_id}/merge_requests/{iid}/discussions",
                params={"per_page": 100, "page": page},
                timeout=_TIMEOUT,
            )
            resp.raise_for_status()
            items: list[dict[str, Any]] = resp.json()
            out.extend(items)
            if len(items) < 100:
                return out
            page += 1

    def diff_lines(self, project_id: int, iid: int) -> int:
        """Added + removed lines of an MR (from its changes)."""
        resp = self._session.get(
            f"{self._base}/api/v4/projects/{project_id}/merge_requests/{iid}/changes",
            params={"access_raw_diffs": "true"}, timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        total = 0
        for ch in resp.json().get("changes") or []:
            if _NOT_CODE_RE.search(str(ch.get("new_path") or ch.get("old_path") or "")):
                continue
            for line in str(ch.get("diff") or "").splitlines():
                if (line.startswith("+") and not line.startswith("+++")) or (
                        line.startswith("-") and not line.startswith("---")):
                    total += 1
        return total
