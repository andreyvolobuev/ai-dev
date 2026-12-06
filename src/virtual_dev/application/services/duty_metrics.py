"""Requests to the team and alerts in Mattermost: reaction times and statuses.

Pure computation over raw Mattermost posts (``/channels/{id}/posts``), no I/O.
Rules come from the DM process «Работа с алертами и ответственность за
источники» (Confluence, DM › Соглашения) and its metrics page:

* **requests** — a root post in ~team-data-mining from someone outside the
  team. Answer = the first reply of a team member in that thread in
  ~team-data-mining. Emoji and the team's internal discussion in
  data-mining-help are not an answer to the customer. Norm: 4 working hours.
* **alerts** — every root post in the duty channels (bot alerts and
  @dm-help threads). Reaction = first reply or emoji from a person (not a
  bot). Deadline: 4 working hours (class P2, alerts carry no class yet);
  an alert that came outside working hours — 2 working hours of the next
  working day. Status = ✅ (white_check_mark) or 🏗 (construction) from a
  person: an alert without it is not handled.

Working hours: 10:00-19:00 MSK on working days of the Russian calendar.
"""

from __future__ import annotations

import re
import statistics
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from virtual_dev.application.services.work_calendar import is_working_day

MSK = timezone(timedelta(hours=3))
WORK_START_H, WORK_END_H = 10, 19
REQUEST_NORM_WH = 4.0
ALERT_NORM_WH = 4.0
ALERT_OFF_HOURS_NORM_WH = 2.0
STALE_DAYS = 7
STATUS_EMOJI = ("white_check_mark", "heavy_check_mark", "construction")
_TASK_RE = re.compile(r"\b(?:DM|BOTS)-\d+\b")


def _dt(ms: int | float) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def work_hours_between(a: datetime, b: datetime) -> float:
    """Working hours (10-19 MSK, working days) between two moments."""
    if b <= a:
        return 0.0
    a, b = a.astimezone(MSK), b.astimezone(MSK)
    total = 0.0
    day = a.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < b:
        if is_working_day(day.date()):
            lo = max(a, day.replace(hour=WORK_START_H))
            hi = min(b, day.replace(hour=WORK_END_H))
            if hi > lo:
                total += (hi - lo).total_seconds() / 3600
        day += timedelta(days=1)
    return round(total, 2)


def in_working_hours(t: datetime) -> bool:
    m = t.astimezone(MSK)
    return is_working_day(m.date()) and WORK_START_H <= m.hour < WORK_END_H


def _roots(posts: dict[str, dict[str, Any]], start: datetime, end: datetime) -> list[dict[str, Any]]:
    out = []
    for p in posts.values():
        if p.get("root_id") or p.get("type") or p.get("delete_at"):
            continue  # replies, joins/leaves, deleted
        at = _dt(int(p.get("create_at") or 0))
        if start <= at < end:
            out.append(p)
    return sorted(out, key=lambda p: int(p.get("create_at") or 0))


def _replies(posts: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for p in posts.values():
        rid = p.get("root_id")
        if rid and not p.get("delete_at"):
            out.setdefault(str(rid), []).append(p)
    return out


def _reactions(p: dict[str, Any]) -> list[dict[str, Any]]:
    return list(((p.get("metadata") or {}).get("reactions")) or [])


def _first_reaction(
    root: dict[str, Any], replies: list[dict[str, Any]], who_counts: Any, *, emoji: bool = True,
) -> tuple[datetime | None, str]:
    """Earliest reply or emoji by someone ``who_counts(user_id)`` accepts."""
    best: tuple[int, str] | None = None
    for r in replies:
        if (r.get("props") or {}).get("from_bot") or (r.get("props") or {}).get("from_webhook"):
            continue  # webhooks post under a person's id
        uid = str(r.get("user_id") or "")
        if uid and who_counts(uid) and (best is None or int(r["create_at"]) < best[0]):
            best = (int(r["create_at"]), uid)
    for rc in _reactions(root) if emoji else []:
        uid = str(rc.get("user_id") or "")
        if uid and who_counts(uid) and (best is None or int(rc.get("create_at") or 0) < best[0]):
            best = (int(rc.get("create_at") or 0), uid)
    return (_dt(best[0]), best[1]) if best else (None, "")


def _title(p: dict[str, Any], limit: int = 90) -> str:
    text = str(p.get("message") or "")
    if not text:
        att = ((p.get("props") or {}).get("attachments")) or []
        if att:
            text = str(att[0].get("title") or att[0].get("text") or "")
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[#*~`>|]+", "", text).replace(":done:", "").strip()
    text = " ".join(text.split())
    return text[:limit]


def _link(base_url: str, team: str, post_id: str) -> str:
    return f"{base_url.rstrip('/')}/{team}/pl/{post_id}"


# ------------------------------------------------------------ requests
def request_stats(
    channels: dict[str, dict[str, dict[str, Any]]], *, start: datetime, end: datetime, now: datetime,
    team_ids: set[str], bot_ids: set[str], usernames: dict[str, str],
    base_url: str, team_name: str,
) -> dict[str, Any]:
    """Requests to the team from outside, over every request channel: time to the team's first answer."""
    waits: list[float] = []
    in_time = with_task = n = pending = 0
    rows: list[dict[str, Any]] = []
    per_channel: dict[str, dict[str, int]] = {}
    for name, posts in channels.items():
        replies = _replies(posts)
        roots = [
            p for p in _roots(posts, start, end)
            if str(p.get("user_id")) not in team_ids and str(p.get("user_id")) not in bot_ids
            and not ((p.get("props") or {}).get("from_bot"))
        ]
        stat = per_channel.setdefault(name, {"total": 0, "in_time": 0})
        for p in roots:
            n += 1
            stat["total"] += 1
            at = _dt(int(p["create_at"]))
            thread = replies.get(str(p["id"]), [])
            first, who = _first_reaction(p, thread, lambda uid: uid in team_ids, emoji=False)
            wh = work_hours_between(at, first) if first else work_hours_between(at, min(now, end + timedelta(days=30)))
            if first is not None:
                waits.append(wh)
            ok = first is not None and wh <= REQUEST_NORM_WH
            if first is None and wh <= REQUEST_NORM_WH:
                # Not answered yet, but the 4 hours have not run out: not judged yet.
                n -= 1
                stat["total"] -= 1
                pending += 1
                continue
            in_time += ok
            stat["in_time"] += ok
            task = any(_TASK_RE.search(str(x.get("message") or "")) for x in [p, *thread])
            with_task += task
            if not ok:
                rows.append({
                    "channel": name,
                    "author": usernames.get(str(p.get("user_id")), ""),
                    "created": at.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
                    "title": _title(p), "url": _link(base_url, team_name, str(p["id"])),
                    "answer_wh": round(wh, 2) if first else None,
                    "answer": fmt_wh(wh) if first else "нет ответа",
                    "answered_by": usernames.get(who, ""),
                })
    return {
        "total": n,
        "pending": pending,
        "answered": len(waits),
        "in_time": in_time,
        "in_time_pct": round(100.0 * in_time / n, 1) if n else None,
        "first_answer_wh_median": _median(waits),
        "with_task": with_task,
        "with_task_pct": round(100.0 * with_task / n, 1) if n else None,
        "per_channel": per_channel,
        "late_list": sorted(rows, key=lambda r: r["created"], reverse=True),
    }


# ------------------------------------------------------------ planning poker
_RESULT_RE = re.compile(r"Все оценки получены", re.I)
_VOTE_RE = re.compile(r"@([\w.\-]+)\s+(\d+(?:[.,]\d+)?)")
_KEY_RE = re.compile(r"\b((?:DM|BOTS)-\d+)\b")
SPREAD_RATIO = 3.0
SPREAD_FLOOR = 0.5  # a 0 vote counts as 0.5: "0 vs 1" is not an infinite spread


def poker_stats(
    posts: dict[str, dict[str, Any]], *, start: datetime, end: datetime,
    base_url: str, team_name: str, jira_url: str = "https://jira.2gis.ru",
) -> dict[str, Any]:
    """Planning-poker rounds finished in [start, end): how many had a big spread of votes.

    A round is a root post with a task key; the poker bot posts «Все оценки
    получены. Результаты: @login N ...» in its thread (again after a re-vote:
    the last result counts). Big spread = max vote / min vote ≥ 3.
    """
    results: dict[str, dict[str, Any]] = {}
    for p in posts.values():
        root = str(p.get("root_id") or "")
        msg = str(p.get("message") or "")
        if not root or not _RESULT_RE.search(msg):
            continue
        at = _dt(int(p.get("create_at") or 0))
        if not (start <= at < end):
            continue
        votes = {login: float(v.replace(",", ".")) for login, v in _VOTE_RE.findall(msg)}
        if len(votes) < 2:
            continue
        prev = results.get(root)
        if prev is None or at > prev["at"]:
            results[root] = {"at": at, "votes": votes}
    rows: list[dict[str, Any]] = []
    big = 0
    for root, r in results.items():
        vals = list(r["votes"].values())
        ratio = max(vals) / max(min(vals), SPREAD_FLOOR)
        m = _KEY_RE.search(str((posts.get(root) or {}).get("message") or ""))
        key = m.group(1) if m else ""
        flagged = ratio >= SPREAD_RATIO
        big += flagged
        if flagged:
            rows.append({
                "key": key, "url": f"{jira_url}/browse/{key}" if key else _link(base_url, team_name, root),
                "votes": ", ".join(f"@{k} {v:g}" for k, v in sorted(r["votes"].items(), key=lambda kv: kv[1])),
                "ratio": round(ratio, 1), "date": r["at"].astimezone(MSK).strftime("%Y-%m-%d"),
            })
    total = len(results)
    return {
        "rounds": total,
        "big_spread": big,
        "big_spread_pct": round(100.0 * big / total, 1) if total else None,
        "list": sorted(rows, key=lambda x: -x["ratio"]),
    }


def fmt_wh(wh: float | None) -> str:
    """Working hours as «4 ч 01 мин»: tenths hide a miss of a few minutes."""
    if wh is None:
        return ""
    minutes = int(round(wh * 60))
    return f"{minutes // 60} ч {minutes % 60:02d} мин"


# ------------------------------------------------------------ alerts
def alert_stats(
    channels: dict[str, dict[str, dict[str, Any]]], *, start: datetime, end: datetime, now: datetime,
    bot_ids: set[str], usernames: dict[str, str], base_url: str, team_name: str,
) -> dict[str, Any]:
    """Alerts in the duty channels: reaction in time, statuses, noise."""
    waits: list[float] = []
    total = in_time = no_status = 0
    per_channel: dict[str, int] = {}
    late: list[dict[str, Any]] = []
    unhandled: list[dict[str, Any]] = []
    no_status_list: list[dict[str, Any]] = []
    reacted = pending = 0
    horizon = min(now, end)

    def is_person(uid: str) -> bool:
        return uid not in bot_ids

    for name, posts in channels.items():
        replies = _replies(posts)
        roots = _roots(posts, start, end)
        per_channel[name] = len(roots)
        for p in roots:
            total += 1
            at = _dt(int(p["create_at"]))
            thread = replies.get(str(p["id"]), [])
            first, _who = _first_reaction(p, thread, is_person)
            norm = ALERT_NORM_WH if in_working_hours(at) else ALERT_OFF_HOURS_NORM_WH
            wh = work_hours_between(at, first) if first else work_hours_between(at, horizon)
            if first is not None:
                waits.append(wh)
                reacted += 1
            ok = first is not None and wh <= norm
            due_passed = wh > norm
            if first is None and not due_passed:
                pending += 1  # the deadline has not passed yet: not judged yet
            in_time += ok
            status = any(
                rc.get("emoji_name") in STATUS_EMOJI and is_person(str(rc.get("user_id") or ""))
                for rc in _reactions(p)
            )
            row = {
                "channel": name, "created": at.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
                "title": _title(p), "url": _link(base_url, team_name, str(p["id"])),
                "reaction_wh": round(wh, 2) if first else None,
                "reaction": fmt_wh(wh) if first else "нет реакции",
            }
            if not ok and due_passed:
                late.append(row)
            if not status:
                no_status += 1
                task = any(_TASK_RE.search(str(x.get("message") or "")) for x in [p, *thread])
                age = (now - at).total_seconds() / 86400
                stale = age > STALE_DAYS and not task
                if stale:
                    unhandled.append({**row, "age_days": round(age, 1)})
                no_status_list.append({**row, "age_days": round(age, 1), "task": "да" if task else "нет",
                                       "stale": "старше 7 дн. без задачи" if stale else ""})
    weeks = max(work_days_count(start, end) / 5.0, 0.2)
    return {
        "total": total,
        "per_week": round(total / weeks, 1),
        "per_channel": per_channel,
        "in_time": in_time,
        "pending": pending,
        "in_time_pct": round(100.0 * in_time / (total - pending), 1) if total - pending else None,
        "reacted": reacted,
        "reaction_wh_median": _median(waits),
        "no_status": no_status,
        "stale": len(unhandled),
        "late_list": sorted(late, key=lambda r: r["created"], reverse=True)[:300],
        "stale_list": sorted(unhandled, key=lambda r: -r["age_days"])[:300],
        "no_status_list": sorted(no_status_list, key=lambda r: -r["age_days"])[:300],
    }


def open_alerts(posts: dict[str, dict[str, Any]], *, bot_ids: set[str]) -> int:
    """Root alerts in a channel without a status from a person (all loaded posts)."""
    n = 0
    for p in posts.values():
        if p.get("root_id") or p.get("type") or p.get("delete_at"):
            continue
        if not any(rc.get("emoji_name") in STATUS_EMOJI and str(rc.get("user_id")) not in bot_ids
                   for rc in _reactions(p)):
            n += 1
    return n


def work_days_count(start: datetime, end: datetime) -> int:
    """Working days in [start, end)."""
    d = start.astimezone(MSK).date()
    last = (end - timedelta(microseconds=1)).astimezone(MSK).date()
    n = 0
    while d <= last:
        n += is_working_day(d)
        d += timedelta(days=1)
    return n
