"""Read-only GitLab client: merge requests opened by team members.

Used by sprint metrics to see code work that has no planned Jira task
behind it (MR without a ticket, MR on a ticket outside the sprint, MR
in another team's repository).
"""

from __future__ import annotations

from typing import Any

import requests

from virtual_dev.adapters.task_tracker.jira import _install_retry_adapter
from virtual_dev.application.services.sprint_metrics import MergeRequestInfo

_TIMEOUT = 60


class GitlabActivityClient:
    def __init__(self, *, url: str, token: str = "", session: requests.Session | None = None) -> None:
        self._base = url.rstrip("/")
        if session is None:
            session = requests.Session()
            session.headers["PRIVATE-TOKEN"] = token
            _install_retry_adapter(session)
        self._session = session

    def merge_requests(self, authors: list[str], start: str, end: str) -> list[MergeRequestInfo]:
        """MRs created by ``authors`` in [start, end] (dates, inclusive), any repo."""
        out: list[MergeRequestInfo] = []
        for author in authors:
            page = 1
            while True:
                resp = self._session.get(
                    f"{self._base}/api/v4/merge_requests",
                    params={
                        "author_username": author,
                        "scope": "all",
                        "state": "all",
                        "created_after": f"{start}T00:00:00Z",
                        "created_before": f"{end}T23:59:59Z",
                        "per_page": 100,
                        "page": page,
                    },
                    timeout=_TIMEOUT,
                )
                resp.raise_for_status()
                items: list[dict[str, Any]] = resp.json()
                for m in items:
                    ref = str((m.get("references") or {}).get("full") or "")
                    out.append(MergeRequestInfo(
                        author=str((m.get("author") or {}).get("username") or author),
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
                    ))
                if len(items) < 100:
                    break
                page += 1
        return out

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
            for line in str(ch.get("diff") or "").splitlines():
                if (line.startswith("+") and not line.startswith("+++")) or (
                        line.startswith("-") and not line.startswith("---")):
                    total += 1
        return total
