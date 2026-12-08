"""Read-only Mattermost client for the flow metrics (requests and alerts).

Separate from :class:`MattermostChat` (the bot's conversation adapter): it
only pages channel history back to a date, with reactions, and resolves
users. Plain ``requests`` with the bot token, like the GitLab/Jira readers.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import requests

from virtual_dev.adapters.task_tracker.jira import _install_retry_adapter

_TIMEOUT = 60
_PAGE = 200


class ChannelUnavailableError(RuntimeError):
    """The channel does not exist or the bot may not read it."""


class MattermostActivityClient:
    def __init__(
        self, *, url: str, token: str, team: str = "2gis-rd",
        session: requests.Session | None = None, verify: bool | str = True,
    ) -> None:
        self._base = url.rstrip("/")
        self.team = team
        if session is None:
            if not token:
                raise ValueError("Mattermost token must be provided")
            session = requests.Session()
            session.headers["Authorization"] = f"Bearer {token}"
            session.verify = verify
            _install_retry_adapter(session)
        self._session = session
        self._team_id = ""
        self._channel_ids: dict[str, str] = {}

    @property
    def base_url(self) -> str:
        return self._base

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._session.get(f"{self._base}/api/v4{path}", params=params, timeout=_TIMEOUT)
        if resp.status_code in (403, 404):
            raise ChannelUnavailableError(f"{path}: {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, body: Any) -> Any:
        resp = self._session.post(f"{self._base}/api/v4{path}", json=body, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def channel_id(self, name: str) -> str:
        if name not in self._channel_ids:
            if not self._team_id:
                self._team_id = str(self._get(f"/teams/name/{self.team}")["id"])
            self._channel_ids[name] = str(self._get(f"/teams/{self._team_id}/channels/name/{name}")["id"])
        return self._channel_ids[name]

    def posts_since(self, channel: str, since: datetime, *, max_pages: int = 100) -> dict[str, dict[str, Any]]:
        """Every post (roots and replies, with reactions) created at or after ``since``.

        Pages go newest first; stops on the first page that reaches past ``since``.
        Replies to roots older than ``since`` come too: harmless, roots are filtered later.
        """
        cid = self.channel_id(channel)
        since_ms = int(since.timestamp() * 1000)
        out: dict[str, dict[str, Any]] = {}
        for page in range(max_pages):
            data = self._get(f"/channels/{cid}/posts", {"page": page, "per_page": _PAGE})
            order = data.get("order") or []
            posts = data.get("posts") or {}
            for pid in order:
                p = posts.get(pid)
                if p and int(p.get("create_at") or 0) >= since_ms:
                    out[pid] = p
            if len(order) < _PAGE:
                break
            oldest = posts.get(order[-1]) or {}
            if int(oldest.get("create_at") or 0) < since_ms:
                break
        return out

    def thread(self, post_id: str) -> dict[str, dict[str, Any]]:
        """Every post of the thread a post belongs to (root and replies, with reactions)."""
        return dict(self._get(f"/posts/{post_id}/thread").get("posts") or {})

    def pinned_count(self, channel: str) -> int:
        """Pinned posts in a channel: open alerts (Alertilka pins an alert until it is resolved).

        ``/pinned``, not ``/stats``: stats need channel membership, and the bot is
        not a member of every alert channel; pinned posts of a public channel are open.
        """
        cid = self.channel_id(channel)
        return len(self._get(f"/channels/{cid}/pinned").get("order") or [])

    def user_ids(self, usernames: list[str]) -> dict[str, str]:
        """username -> id (unknown names are skipped)."""
        if not usernames:
            return {}
        users = self._post("/users/usernames", usernames)
        return {str(u["username"]): str(u["id"]) for u in users or []}

    def users(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """id -> {"username", "is_bot", "timezone"} (IANA name from the profile, "" if unset)."""
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), 200):
            for u in self._post("/users/ids", ids[i:i + 200]) or []:
                tz = u.get("timezone") or {}
                zone = tz.get("automaticTimezone") if str(tz.get("useAutomaticTimezone")) == "true" \
                    else tz.get("manualTimezone")
                out[str(u["id"])] = {"username": str(u.get("username") or ""),
                                     "is_bot": bool(u.get("is_bot")), "timezone": str(zone or "")}
        return out
