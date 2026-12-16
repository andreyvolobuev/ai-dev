"""Requests to the team and alerts in Mattermost: reaction times and statuses.

Pure computation over raw Mattermost posts (``/channels/{id}/posts``), no I/O.
Rules come from the DM process «Работа с алертами и ответственность за
источники» (Confluence, DM › Соглашения) and its metrics page:

* **requests** — a root post in ~team-data-mining from someone outside the
  team. Answer = the first reply of a team member in that thread in
  ~team-data-mining. Emoji and the team's internal discussion in
  data-mining-help are not an answer to the customer. Norm: 4 working hours.
* **alerts** — every root post in the duty channels (bot alerts and
  @dm-help threads; a channel may keep only some posts, see ``ChannelRule``).
  From ``STATUS_RULE_SINCE`` the reaction is a status emoji of a person on the
  root post: 👀 eyes (taken; who put it leads the alert), ✅ (closed) or 🚧
  (waiting for a Jira task); a reply in the thread or another emoji is not a
  reaction. Before that date any reply or emoji of a person counted.
  Deadline: the channel's norm (4 working hours, 1 for high-SLA and for the
  urgent kinds of data-mining-alerts, see ``_urgent_dm_alert``); an alert that
  came outside working hours — 2 working hours of the next working day.
  An alert without ✅/🚧 is «не взят» (no 👀; an alert Alertilka marked
  :done: before anyone took it is closed), «в работе» (👀 not older than one
  working day) or «взят и висит».

Working hours: 10:00-19:00 (``set_work_hours``) on working days of the Russian
calendar, in the time zone of the person on duty at that moment: the assignee
of the newest dm-duty issue created before it (``DutySchedule``). No shift or
no time zone - Moscow.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from virtual_dev.application.services.work_calendar import is_working_day

MSK = timezone(timedelta(hours=3))
WORK_START_H, WORK_END_H = 10, 19
REQUEST_NORM_WH = 4.0
ALERT_NORM_WH = 4.0
ALERT_OFF_HOURS_NORM_WH = 2.0
STALE_DAYS = 7
STATUS_EMOJI = ("white_check_mark", "heavy_check_mark", "construction")
TAKEN_EMOJI = "eyes"
REACTION_EMOJI = (TAKEN_EMOJI, *STATUS_EMOJI)
# The reaction rule of the duty process (status emoji only) applies to alerts from this moment.
STATUS_RULE_SINCE = datetime(2026, 12, 14, tzinfo=timezone(timedelta(hours=3)))
HANG_AFTER_DAYS = 1.0  # taken (👀) and no final status for more than a working day: «взят и висит»
STATE_ORDER = {"не взят": 0, "взят и висит": 1, "в работе": 2}
CONSTRUCTION = "construction"


def _greeder_error(p: dict[str, Any]) -> bool:
    msg = str(p.get("message") or "")
    return msg.startswith(":x:") and "завершилась c ошибкой" in msg


# Playbook of the person on duty: urgent kinds of alerts in data-mining-alerts (1 working hour).
URGENT_NORM_WH = 1.0
_DOWN_RE = re.compile(r"Web application ([\w-]+)\.[\w-]+\.svc:\d+\S* is down")
_PROD_RE = re.compile(r"environment\s*:\s*production")
DOWN_URGENT_SERVICES = ("rapid", "bellingshausen", "krusenstern", "greeder", "pts-production", "alertilka")
_FEATURE_STAND_RE = re.compile(r"^(dm-?\d+|ai-dev-|tns-|stats-|colors-)")
_SCHEDULE_RE = re.compile(r"Расписание `[^`]+` \(ID \d+\)")
_RAINBOW_RE = re.compile(r"source\s*:\s*Rainbow")


def _urgent_dm_alert(p: dict[str, Any]) -> bool:
    """A DM service is down on prod, or a regular Rainbow collection is stopped."""
    msg = str(p.get("message") or "")
    head = msg.split("\n", 1)[0]
    down = _DOWN_RE.search(head)
    if down:
        svc = down.group(1)
        return (bool(_PROD_RE.search(msg)) and any(k in svc for k in DOWN_URGENT_SERVICES)
                and not _FEATURE_STAND_RE.match(svc))
    return bool(_SCHEDULE_RE.search(head)) and "расписание остановлено" in msg and bool(_RAINBOW_RE.search(msg))


@dataclass(frozen=True)
class ChannelRule:
    """A duty channel: which root posts are alerts and the reaction deadline."""

    name: str
    norm_wh: float = 4.0
    keep: Callable[[dict[str, Any]], bool] | None = None
    recent_only: bool = False  # a huge channel: read only the sprint being computed
    urgent: Callable[[dict[str, Any]], bool] | None = None  # these alerts get URGENT_NORM_WH

    def norm_for(self, p: dict[str, Any]) -> float:
        return URGENT_NORM_WH if self.urgent is not None and self.urgent(p) else self.norm_wh


# The one place to add a duty channel.
DUTY_CHANNEL_RULES: tuple[ChannelRule, ...] = (
    ChannelRule("data-mining-alerts", urgent=_urgent_dm_alert),
    ChannelRule("dm-sources-alerts"),
    ChannelRule("pts-alerts"),
    ChannelRule("sd-bots-alerts"),
    ChannelRule("krusenstern-high-sla-alerts", norm_wh=1.0),
    ChannelRule("krusenstern-prod-alerts", recent_only=True),
    ChannelRule("greeder-notifier", keep=_greeder_error),
)
RULES = {r.name: r for r in DUTY_CHANNEL_RULES}


def set_work_hours(start_h: int, end_h: int) -> None:
    """Working day of the person on duty, local time (setting, default 10-19)."""
    global WORK_START_H, WORK_END_H
    WORK_START_H, WORK_END_H = start_h, end_h


@dataclass
class DutySchedule:
    """Who is on duty when: a shift starts when its dm-duty issue is created and lasts
    until the next one. ``zones``: login -> IANA time zone from the Mattermost profile."""

    shifts: list[tuple[datetime, str]] = field(default_factory=list)
    zones: dict[str, str] = field(default_factory=dict)

    def who(self, t: datetime) -> str | None:
        login = None
        for start, person in sorted(self.shifts):
            if start <= t:
                login = person
            else:
                break
        return login

    def tz(self, t: datetime) -> tzinfo:
        login = self.who(t)
        name = self.zones.get(login or "")
        if name:
            try:
                return ZoneInfo(name)
            except Exception:  # unknown zone name: Moscow
                return MSK
        return MSK
_TASK_RE = re.compile(r"\b(?:DM|BOTS)-\d+\b")


def _dt(ms: int | float) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def work_hours_between(a: datetime, b: datetime, tz: tzinfo = MSK) -> float:
    """Working hours (10-19 local time of ``tz``, working days) between two moments."""
    if b <= a:
        return 0.0
    a, b = a.astimezone(tz), b.astimezone(tz)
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


def in_working_hours(t: datetime, tz: tzinfo = MSK) -> bool:
    m = t.astimezone(tz)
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
    base_url: str, team_name: str, schedule: DutySchedule | None = None,
) -> dict[str, Any]:
    """Requests to the team from outside, over every request channel: time to the team's first answer.

    Working hours are those of the person on duty when the request came."""
    schedule = schedule or DutySchedule()
    by_duty: dict[str, dict[str, int]] = {}
    waits: list[float] = []
    in_time = with_task = n = pending = answered = 0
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
            tz = schedule.tz(at)
            wh = (work_hours_between(at, first, tz) if first
                  else work_hours_between(at, min(now, end + timedelta(days=30)), tz))
            ok = first is not None and wh <= REQUEST_NORM_WH
            if first is None and wh <= REQUEST_NORM_WH:
                # Not answered yet, but the 4 hours have not run out: not judged yet.
                n -= 1
                stat["total"] -= 1
                pending += 1
                continue
            # Unanswered past the norm: its wait so far is a lower bound of the first answer.
            waits.append(wh)
            answered += first is not None
            in_time += ok
            stat["in_time"] += ok
            on_duty = schedule.who(at)
            if on_duty:
                d = by_duty.setdefault(on_duty, {"total": 0, "in_time": 0})
                d["total"] += 1
                d["in_time"] += ok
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
        "answered": answered,
        "first_answer_n": len(waits),
        "in_time": in_time,
        "in_time_pct": round(100.0 * in_time / n, 1) if n else None,
        "first_answer_wh_median": _median(waits),
        "with_task": with_task,
        "with_task_pct": round(100.0 * with_task / n, 1) if n else None,
        "per_channel": per_channel,
        "by_duty": by_duty,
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
def _emoji_by_person(p: dict[str, Any], names: tuple[str, ...], is_person: Callable[[str], bool]
                     ) -> tuple[datetime | None, str]:
    """Earliest of these emoji on the post by a person: (when, user id)."""
    best: tuple[int, str] | None = None
    for rc in _reactions(p):
        uid = str(rc.get("user_id") or "")
        if rc.get("emoji_name") in names and uid and is_person(uid):
            at = int(rc.get("create_at") or 0)
            if best is None or at < best[0]:
                best = (at, uid)
    return (_dt(best[0]), best[1]) if best else (None, "")


def alert_stats(
    channels: dict[str, dict[str, dict[str, Any]]], *, start: datetime, end: datetime, now: datetime,
    bot_ids: set[str], usernames: dict[str, str], base_url: str, team_name: str,
    schedule: DutySchedule | None = None, rules: dict[str, ChannelRule] | None = None,
    status_since: datetime = STATUS_RULE_SINCE, task_closed: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Alerts in the duty channels: reaction in time, states of unfinished ones, noise.

    ``task_closed``: issue key -> closed, for keys found in the alerts' threads: an alert
    under 🚧 whose thread has no task or only closed ones is «алерт 🚧 без задачи»."""
    task_closed = task_closed or {}
    no_task_list: list[dict[str, Any]] = []
    schedule = schedule or DutySchedule()
    rules = rules if rules is not None else RULES
    waits: list[float] = []
    total = in_time = no_status = not_taken = hanging = in_work = 0
    per_channel: dict[str, int] = {}
    late: list[dict[str, Any]] = []
    unhandled: list[dict[str, Any]] = []
    open_list: list[dict[str, Any]] = []
    by_duty: dict[str, dict[str, int]] = {}
    taken_by: dict[str, int] = {}
    reacted = pending = 0
    horizon = min(now, end)
    day_h = float(WORK_END_H - WORK_START_H)

    def is_person(uid: str) -> bool:
        return uid not in bot_ids

    for name, posts in channels.items():
        rule = rules.get(name) or ChannelRule(name)
        replies = _replies(posts)
        roots = [p for p in _roots(posts, start, end) if rule.keep is None or rule.keep(p)]
        per_channel[name] = len(roots)
        for p in roots:
            total += 1
            at = _dt(int(p["create_at"]))
            tz = schedule.tz(at)
            on_duty = schedule.who(at)
            thread = replies.get(str(p["id"]), [])
            if at >= status_since:
                first, _who = _emoji_by_person(p, REACTION_EMOJI, is_person)
            else:
                first, _who = _first_reaction(p, thread, is_person)
            norm = rule.norm_for(p) if in_working_hours(at, tz) else ALERT_OFF_HOURS_NORM_WH
            wh = work_hours_between(at, first, tz) if first else work_hours_between(at, horizon, tz)
            if first is not None:
                waits.append(wh)
                reacted += 1
            ok = first is not None and wh <= norm
            due_passed = wh > norm
            if first is None and not due_passed:
                pending += 1  # the deadline has not passed yet: not judged yet
            in_time += ok
            final, _f = _emoji_by_person(p, STATUS_EMOJI, is_person)
            checked, _c = _emoji_by_person(p, ("white_check_mark", "heavy_check_mark"), is_person)
            built, _b = _emoji_by_person(p, (CONSTRUCTION,), is_person)
            eyes, taker = _emoji_by_person(p, (TAKEN_EMOJI,), is_person)
            gone = ":done:" in str(p.get("message") or "")
            if taker:
                login = usernames.get(taker, "")
                taken_by[login] = taken_by.get(login, 0) + 1
            row = {
                "channel": name, "created": at.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
                "title": _title(p), "url": _link(base_url, team_name, str(p["id"])),
                "reaction_wh": round(wh, 2) if first else None,
                "reaction": fmt_wh(wh) if first else "нет реакции",
                "duty": on_duty or "",
            }
            if not ok and due_passed:
                late.append(row)
            if built is not None and checked is None:
                keys = sorted({k for x in [p, *thread] for k in _TASK_RE.findall(str(x.get("message") or ""))})
                known = [k for k in keys if k in task_closed]
                if not keys or (known and all(task_closed[k] for k in known) and len(known) == len(keys)):
                    no_task_list.append({**row, "tasks": ", ".join(keys),
                                         "why": "задачи закрыты" if keys else "нет задачи в треде"})
            state = ""
            hang_days: float | None = None
            if final is None and eyes is not None:
                hang_days = round(work_hours_between(eyes, now, tz) / day_h, 1)
                state = "взят и висит" if hang_days > HANG_AFTER_DAYS else "в работе"
            elif final is None and not gone:
                state = "не взят"
            # The queue is about now: how long the alert waits without 👀 (an old reply in the
            # thread, counted as a reaction before STATUS_RULE_SINCE, does not take it).
            waited = work_hours_between(at, now, tz) if state == "не взят" else 0.0
            counted_not_taken = state == "не взят" and waited > norm  # a fresh alert is not late yet
            if on_duty:
                d = by_duty.setdefault(on_duty, {"alerts": 0, "judged": 0, "in_time": 0,
                                                 "not_taken": 0, "hanging": 0})
                d["alerts"] += 1
                d["judged"] += not (first is None and not due_passed)
                d["in_time"] += ok
                d["not_taken"] += counted_not_taken
                d["hanging"] += state == "взят и висит"
            if final is None:
                no_status += 1
            if not state:
                continue
            not_taken += counted_not_taken
            hanging += state == "взят и висит"
            in_work += state == "в работе"
            task = any(_TASK_RE.search(str(x.get("message") or "")) for x in [p, *thread])
            age = (now - at).total_seconds() / 86400
            stale = age > STALE_DAYS and not task
            if stale:
                unhandled.append({**row, "age_days": round(age, 1)})
            due_wh = round(norm - waited, 2) if state == "не взят" else None
            open_list.append({
                **row, "state": state, "due_wh": due_wh,
                "due": "" if due_wh is None else (
                    f"осталось {fmt_wh(due_wh)}" if due_wh >= 0 else f"просрочен на {fmt_wh(-due_wh)}"), "age_days": round(age, 1), "task": "да" if task else "нет",
                "taken_by": usernames.get(taker, "") if taker else "",
                "taken_at": eyes.astimezone(MSK).strftime("%Y-%m-%d %H:%M") if eyes else "",
                "hang_days": hang_days, "gone": "да" if gone else "нет",
                "stale": "старше 7 дн. без задачи" if stale else "",
            })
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
        "not_taken": not_taken,
        "hanging": hanging,
        "in_work": in_work,
        "stale": len(unhandled),
        "by_duty": by_duty,
        "taken_by": taken_by,
        "late_list": sorted(late, key=lambda r: r["created"], reverse=True)[:2000],
        "stale_list": sorted(unhandled, key=lambda r: -r["age_days"])[:2000],
        "no_status_list": sorted(open_list, key=lambda r: (
            STATE_ORDER[r["state"]], r["due_wh"] if r["due_wh"] is not None else 0, -r["age_days"]))[:2000],
        "construction_no_task": len(no_task_list),
        "construction_no_task_list": sorted(no_task_list, key=lambda r: r["created"])[:2000],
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


# ------------------------------------------------------------ open requests (core-dino cards)
CARD_BOT = "core-dino"
_CARD_RE = re.compile(r"^\[([^\]]+?) - ([^\]]*)\]\((https?://\S+?/pl/([a-z0-9]+))\)")
_EXECUTOR_RE = re.compile(r"Исполнитель:\s*(.+)")
REQUEST_STATE_ORDER = {"не взято": 1, "висит": 2}


def card_status(post: dict[str, Any]) -> tuple[str, str]:
    """(status, executor) from the attachments of a core-dino card: "new", "taken",
    "closed", or the status text as is when it is none of these."""
    texts, actions = [], []
    for a in ((post.get("props") or {}).get("attachments")) or []:
        text = " ".join(str(a.get(k) or "") for k in ("title", "text")).strip()
        if text and not text.startswith("Приоритет:"):
            texts.append(text)
        actions += [str(x.get("name") or "") for x in a.get("actions") or []]
    text = "\n".join(texts)
    executor = m.group(1).strip() if (m := _EXECUTOR_RE.search(text)) else ""
    if text.startswith(("Решено", "Закрыто")):
        return "closed", executor
    if text.startswith("В работе"):
        return "taken", executor
    if not text and "Взять в работу" in actions:
        return "new", ""
    return text.split("\n")[0] or "new", executor


def request_queue(
    cards: dict[str, dict[str, dict[str, Any]]], sources: dict[str, dict[str, Any]],
    requests: dict[str, dict[str, dict[str, Any]]], *, since: datetime, now: datetime,
    team_ids: set[str], bot_ids: set[str], usernames: dict[str, str], base_url: str, team_name: str,
    schedule: DutySchedule | None = None, taken_seen: dict[str, str] | None = None,
    task_closed: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Open requests: core-dino cards (``cards``: card channel -> posts) not solved or closed,
    and requests without a card (``requests``: request channel -> posts) not answered yet.

    ``sources``: source post id -> its thread (posts), for the first answer of the team.
    ``taken_seen``: card id -> when the collector first saw it «В работе» (updated here).
    States: «не взято», «в работе», «ждёт задачи» (an open Jira task in a thread), «висит»
    (no open task and taken, or not taken, more than a working day ago), «без карточки»."""
    schedule = schedule or DutySchedule()
    taken_seen = taken_seen if taken_seen is not None else {}
    task_closed = task_closed or {}
    day_h = float(WORK_END_H - WORK_START_H)
    rows: list[dict[str, Any]] = []
    carded: set[str] = set()
    for chan, posts in cards.items():
        replies = _replies(posts)
        for p in _roots(posts, since, now + timedelta(days=1)):
            if usernames.get(str(p.get("user_id")), "") != CARD_BOT:
                continue
            m = _CARD_RE.match(str(p.get("message") or ""))
            src_id = m.group(4) if m else ""
            carded.add(src_id)
            status, executor = card_status(p)
            if status == "closed":
                taken_seen.pop(str(p["id"]), None)
                continue
            thread = sources.get(src_id) or {}
            src = thread.get(src_id) or {}
            # «@dm-help» written as a reply inside a thread: the request is the whole thread.
            root_id = str(src.get("root_id") or src_id)
            carded.add(root_id)
            head = thread.get(root_id) or src
            at = _dt(int(src.get("create_at") or p.get("create_at") or 0))
            tz = schedule.tz(at)
            after = [x for x in thread.values() if str(x.get("id")) not in (src_id, root_id)
                     and int(x.get("create_at") or 0) > int(src.get("create_at") or 0)]
            answer, _who = _first_reaction(src or p, after, lambda uid: uid in team_ids, emoji=False)
            keys = sorted({k for x in [*thread.values(), p, *replies.get(str(p["id"]), [])]
                           for k in _TASK_RE.findall(str(x.get("message") or ""))})
            open_task = any(task_closed.get(k) is False for k in keys)
            if status == "taken":
                taken_at = taken_seen.setdefault(str(p["id"]), now.isoformat())
                since_taken = work_hours_between(datetime.fromisoformat(taken_at), now, tz)
            else:
                taken_at, since_taken = "", work_hours_between(at, now, tz)
            if status not in ("new", "taken"):
                state = status  # an unknown status: shown as is
            elif open_task:
                state = "ждёт задачи"
            elif since_taken > day_h:
                state = "висит"
            else:
                state = "в работе" if status == "taken" else "не взято"
            rows.append(_request_row(
                state, src_id and m.group(3), m.group(1) if m else chan, at, now, tz, answer,
                executor, since_taken / day_h, keys, _link(base_url, team_name, str(p["id"])),
                taken_at, _title(head) if head else _card_text(p)))
    for chan, posts in requests.items():
        replies = _replies(posts)
        for p in _roots(posts, since, now + timedelta(days=1)):
            uid = str(p.get("user_id"))
            if uid in team_ids or uid in bot_ids or (p.get("props") or {}).get("from_bot") or str(p["id"]) in carded:
                continue
            answer, _w = _first_reaction(p, replies.get(str(p["id"]), []), lambda u: u in team_ids, emoji=False)
            if answer is not None:
                continue
            at = _dt(int(p["create_at"]))
            tz = schedule.tz(at)
            rows.append(_request_row("без карточки", _link(base_url, team_name, str(p["id"])), chan, at, now, tz,
                                     None, "", work_hours_between(at, now, tz) / day_h, [], "", "", _title(p)))
    # Hanging: taken or lying without an owner for more than a working day, no open task.
    hanging = len([r for r in rows if r["state"] == "висит"
                   or (r["state"] == "без карточки" and r["hang_days"] > HANG_AFTER_DAYS)])
    rows.sort(key=lambda r: (
        0 if r["due_wh"] is not None and r["due_wh"] < 0 else REQUEST_STATE_ORDER.get(r["state"], 3),
        r["due_wh"] if r["due_wh"] is not None and (r["due_wh"] < 0 or r["state"] == "не взято") else 0,
        -(r["hang_days"] or 0)))
    return {"open": len(rows), "hanging": hanging, "list": rows[:2000], "taken_seen": taken_seen}


def _request_row(state: str, url: str, channel: str, at: datetime, now: datetime, tz: tzinfo,
                 answer: datetime | None, executor: str, hang_days: float, keys: list[str], card: str,
                 taken_at: str, title: str) -> dict[str, Any]:
    due_wh = None if answer is not None else round(REQUEST_NORM_WH - work_hours_between(at, now, tz), 2)
    return {
        "state": state, "url": url, "title": title, "channel": channel,
        "created": at.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
        "taken_by": executor, "taken_at": taken_at,
        "due_wh": due_wh,
        "due": "" if due_wh is None else (
            f"осталось {fmt_wh(due_wh)}" if due_wh >= 0 else f"просрочен на {fmt_wh(-due_wh)}"),
        "hang_days": round(hang_days, 1),
        "answer": fmt_wh(work_hours_between(at, answer, tz)) if answer is not None else "",
        "tasks": ", ".join(keys), "card": card,
    }


# ------------------------------------------------------------ noisy alerts (weekly review)
_NEW_RE = re.compile(r"^#+\s*~*\s*NEW:\s*(.+?)(?:~~|\u2063|$)", re.M)
_ID_RE = re.compile(r"\s*\((?:channel )?ID:? ?\d+\)\s*$")
# A pod's replica set hash (has a digit) and pod hash: «yellow-hole-agent-6d85dd4bb9-9mdf8».
_POD_RE = re.compile(r"-(?=[a-z0-9]*\d)[a-z0-9]{6,10}-[a-z0-9]{5}\b")
_REMINDER_RE = re.compile(r"^#+\s*~*\s*REMINDER:")
_NUM_RE = re.compile(r"\d+")
NOISE_DAYS = 7


def alert_name(post: dict[str, Any], rule: ChannelRule | None = None) -> str | None:
    """Alert name of an Alertilka post, without «(ID n)» and pod hashes; None if not a firing.
    A post a channel rule keeps (e.g. greeder errors) is named by its first line, numbers as N."""
    msg = str(post.get("message") or "")
    m = _NEW_RE.match(msg)
    if m:
        name = _ID_RE.sub("", m.group(1).strip().rstrip(".").strip())
        return _POD_RE.sub("", name).strip()
    if rule is not None and rule.keep is not None and rule.keep(post):
        return _NUM_RE.sub("N", msg.split("\n")[0]).strip()
    return None


def noisy_alerts(
    channels: dict[str, dict[str, dict[str, Any]]], *, now: datetime, bot_ids: set[str],
    base_url: str, team_name: str, rules: dict[str, ChannelRule] | None = None,
    open_alert_tasks: set[str] | None = None, days: int = NOISE_DAYS,
) -> list[dict[str, Any]]:
    """One row per alert and channel over the last ``days`` days: firings (new roots and
    PROBLEM repeats in an open thread), the days before, gone by itself, with a status,
    the last firings in a row with nothing done, reminders, an open dm-alert task."""
    rules = rules if rules is not None else RULES
    open_alert_tasks = open_alert_tasks or set()
    week, prev = now - timedelta(days=days), now - timedelta(days=2 * days)

    def is_person(uid: str) -> bool:
        return uid not in bot_ids

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for chan, posts in channels.items():
        rule = rules.get(chan)
        replies = _replies(posts)
        for root in posts.values():
            if root.get("root_id") or root.get("delete_at"):
                continue
            name = alert_name(root, rule)
            if name is None:
                continue
            thread = sorted(replies.get(str(root["id"]), []), key=lambda x: int(x.get("create_at") or 0))
            times = [_dt(int(root["create_at"]))] + [
                _dt(int(x["create_at"])) for x in thread
                if alert_name(x) and "PROBLEM" in str(x.get("message") or "") and not is_person(str(x.get("user_id")))]
            reminders = [x for x in thread if _REMINDER_RE.match(str(x.get("message") or ""))
                         and _dt(int(x["create_at"])) >= week]
            status, _u = _emoji_by_person(root, REACTION_EMOJI, is_person)
            checked, _c = _emoji_by_person(root, ("white_check_mark", "heavy_check_mark"), is_person)
            gone = ":done:" in str(root.get("message") or "")
            keys = {k for x in [root, *thread] for k in _TASK_RE.findall(str(x.get("message") or ""))}
            idle = (gone and status is None) or (checked is not None and not keys)
            r = rows.setdefault((chan, name), {
                "title": name, "channel": chan, "fired": 0, "before": 0, "gone": 0, "status": 0,
                "reminders": 0, "tasks": set(), "_events": [], "_last": None, "url": ""})
            r["reminders"] += len(reminders)
            r["tasks"] |= keys & open_alert_tasks
            for t in times:
                if t >= week:
                    r["fired"] += 1
                    r["gone"] += gone and status is None
                    r["status"] += status is not None
                    r["_events"].append((t, idle, gone or status is not None))
                    if r["_last"] is None or t > r["_last"]:
                        r["_last"], r["url"] = t, _link(base_url, team_name, str(root["id"]))
                elif t >= prev:
                    r["before"] += 1
    out = []
    for r in rows.values():
        if not r["fired"] and not r["reminders"]:
            continue
        streak = 0
        for _t, idle, decided in sorted(r["_events"], reverse=True):
            if not decided:
                continue  # still open and untouched: not decided yet
            if not idle:
                break
            streak += 1
        if not r["fired"] and r["reminders"]:
            r["url"] = r["url"] or ""
        out.append({k: v for k, v in r.items() if not k.startswith("_")} | {
            "idle_streak": streak, "tasks": ", ".join(sorted(r["tasks"]))})
    return sorted(out, key=lambda x: (-x["fired"], -x["idle_streak"]))


# ------------------------------------------------------------ who is on duty now
_PERIOD_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})")
_HANDOVER_RE = re.compile(r"^\s*Передаю дежурство", re.I)
_TOOK_RE = re.compile(r"(?<![а-яё])взял(?![а-яё])", re.I)
_MENTION_RE = re.compile(r"@([\w.\-]+)")


def duty_now(
    tasks: list[dict[str, Any]], handover: dict[str, dict[str, Any]], group: list[str] | None, *,
    now: datetime, usernames: dict[str, str], jira_url: str, base_url: str, team_name: str,
    group_error: str = "",
) -> dict[str, Any]:
    """The tile «Дежурный»: who is on duty by the open dm-duty issue, and whether the three
    records agree (the issue, the core-dino group dm-duty, «взял» in the handover thread).

    ``tasks``: dm-duty issues as Jira returns them (key, fields: summary, assignee,
    created, resolutiondate). ``handover``: posts of the handover channel. ``group``: logins
    of the group, None if it could not be read (``group_error`` says why)."""
    if not tasks:  # the group is still shown: it tells whether the bot can read it
        return {"login": None, "status": None, "reason": "дежурство не начато", "rows": [
            {"place": "группа", "who": ", ".join(group) if group is not None else (group_error or "нет данных"),
             "since": "", "url": ""}]}
    open_tasks = [t for t in tasks if not (t.get("fields") or {}).get("resolutiondate")]
    task = max(open_tasks, key=lambda t: str((t.get("fields") or {}).get("created") or ""), default=None)
    f = (task or {}).get("fields") or {}
    login = ((f.get("assignee") or {}).get("name")) if task else None
    end = None
    if task and (m := _PERIOD_RE.search(str(f.get("summary") or ""))):
        end = datetime.strptime(m.group(2), "%d.%m.%Y").replace(tzinfo=MSK) + timedelta(days=1)
    roots = [p for p in handover.values() if not p.get("root_id") and _HANDOVER_RE.match(str(p.get("message") or ""))]
    root = max(roots, key=lambda p: int(p.get("create_at") or 0), default=None)
    took, took_at = None, None
    if root is not None:
        replies = sorted(_replies(handover).get(str(root["id"]), []), key=lambda x: int(x.get("create_at") or 0))
        hit = next((x for x in replies if _TOOK_RE.search(str(x.get("message") or ""))), None)
        if hit is not None:
            took, took_at = usernames.get(str(hit.get("user_id")), ""), _dt(int(hit["create_at"]))
    reasons = []
    if not open_tasks:
        reasons.append("нет задачи смены")
    elif len(open_tasks) > 1:
        reasons.append("задач смены " + ("две" if len(open_tasks) == 2 else str(len(open_tasks))))
    if end is not None and now >= end:
        reasons.append(f"смена закончилась {(end - timedelta(days=1)).strftime('%d.%m')}, не передана")
    if group is not None and len(group) == 1 and login and group[0] != login:
        reasons.append(f"в группе {group[0]}, задача на {login}")
    if group is not None and len(group) != 1:
        reasons.append(f"в группе {len(group)} человек")
    if took and login and took != login:
        reasons.append(f"взял {took}, задача на {login}")
    if not took:
        reasons.append("нет ответа взял")
    if group is None:
        reasons.append("группа dm-duty не читается")
    rows = [
        {"place": "тред", "who": took or "", "since": took_at.astimezone(MSK).strftime("%Y-%m-%d %H:%M") if took_at else "",
         "url": _link(base_url, team_name, str(root["id"])) if root is not None else ""},
        {"place": "группа", "who": ", ".join(group) if group is not None else (group_error or "нет данных"),
         "since": "", "url": ""},
        {"place": "задача", "who": login or "", "url": f"{jira_url}/browse/{task.get('key')}" if task else "",
         "since": _parse_iso(f.get("created")).astimezone(MSK).strftime("%Y-%m-%d %H:%M") if task and f.get("created") else ""},
    ]
    return {"login": login, "status": 2 if reasons else 0, "reason": reasons[0] if reasons else "", "rows": rows}


def _parse_iso(ts: str) -> datetime:
    """Jira time «2026-12-08T10:00:00.000+0300»."""
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(ts, fmt)
        except ValueError:
            pass
    return datetime.fromisoformat(ts)


def _card_text(card: dict[str, Any]) -> str:
    """The request's text from a card whose source message cannot be read: the card
    repeats it under the first line «[<channel> - <name>](link)»."""
    body = str(card.get("message") or "").split("\n", 1)
    return _title({"message": body[1] if len(body) > 1 else ""}) or _title(card)
