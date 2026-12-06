"""DM block of the quarter results («Внутренние итоги Сервиса Данных»).

Pure computation over PLN issues, no I/O. Follows Confluence «Правила
подсчёта итогов Q» (Сервис Данных) for the DataMining part only:

* **base** (база работ Q) — PLN with Teams ∋ DataMining, SD Challenge Ok = да,
  Dev Quarters in the chain Q..Q-3 (or only Q+1: an early start), and a
  «SD Sprint» of a month of Q of any team. SP = «SD DM Dev» (DM's own part).
* **partition** — shipped (Done) / ready on DM side (SD Status = done or DM in
  Teams Done) / testing / development / not started. The SD row «did not plan
  to ship this Q» needs a manual mark and is not split out.
* **commitment** (обязательство) — base minus planned multi-quarter issues
  (Dev Quarters has Q and a later quarter).
* **balance** — plan − dropped + leftovers from past Q + added after the
  challenge + estimate changes = base. Needs the plan frozen after the
  challenge; without it the balance is not shown.
* **slips** — a 😐 in the summary and closed after Q (mild: in the first
  month of the next Q) or not closed at all (strong).
* **Roadmap Delivery Rate** — PLN of the commitment closed entirely (Done).
* **Throughput** — closed on DM side / taken, by count and by SP.
"""

from __future__ import annotations

from datetime import date
from typing import Any

TEAM = "DataMining"
SLIP_MARK = "😐"
DONE_STATUS = "Done"
TEST_STATUSES = ("Testing",)
DEV_STATUSES = ("Development", "In Progress")
PART_ROWS = (
    ("shipped", "Выпущено на бой"),
    ("ready", "Готово на стороне DM, ждёт других команд"),
    ("testing", "В тестировании"),
    ("dev", "В разработке"),
    ("not_started", "Не начато"),
)
# Field names in Jira (ids are resolved at runtime).
FIELDS = {
    "dm_sp": "SD DM Dev",
    "sprint": "SD Sprint",
    "quarters": "Dev Quarters",
    "sd_status": "SD Status",
    "teams_done": "Teams Done",
    "teams": "Teams",
    "challenge": "SD Challenge Ok",
}


# ------------------------------------------------------------ quarters
def quarter_of(d: date) -> tuple[int, int]:
    return d.year, (d.month - 1) // 3 + 1


def label(q: tuple[int, int]) -> str:
    return f"{q[0]} Q{q[1]}"


def shift(q: tuple[int, int], n: int) -> tuple[int, int]:
    idx = q[0] * 4 + (q[1] - 1) + n
    return idx // 4, idx % 4 + 1


def parse_label(text: str) -> tuple[int, int] | None:
    parts = text.strip().split()
    if len(parts) == 2 and parts[0].isdigit() and parts[1][:1] in "Qq" and parts[1][1:].isdigit():
        return int(parts[0]), int(parts[1][1:])
    return None


def months(q: tuple[int, int]) -> list[str]:
    """SD sprint prefixes of a quarter: (2026, 4) -> ["10.26", "11.26", "12.26"]."""
    first = (q[1] - 1) * 3 + 1
    return [f"{m:02d}.{q[0] % 100:02d}" for m in range(first, first + 3)]


def quarter_start(q: tuple[int, int]) -> date:
    return date(q[0], (q[1] - 1) * 3 + 1, 1)


def jql(q: tuple[int, int]) -> str:
    """Every PLN of DM that may belong to Q (filtered in code)."""
    chain = [label(shift(q, -i)) for i in range(4)] + [label(shift(q, 1))]
    quarters = ", ".join(f'"{x}"' for x in chain)
    return (
        f'project = PLN AND Teams = {TEAM} AND "SD Challenge Ok" = да '
        f'AND "Dev Quarters" in ({quarters})'
    )


# ------------------------------------------------------------ issues
def _values(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str((x or {}).get("value") or (x or {}).get("name") or x) if isinstance(x, dict) else str(x)
                for x in raw]
    if isinstance(raw, dict):
        return [str(raw.get("value") or raw.get("name") or "")]
    return [str(raw)]


def _sp(raw: Any) -> float:
    try:
        return max(float(raw), 0.0)
    except (TypeError, ValueError):
        return 0.0


def normalize(issue: dict[str, Any], ids: dict[str, str]) -> dict[str, Any]:
    """Raw Jira PLN issue -> the few fields the quarter needs."""
    f = issue.get("fields") or {}
    return {
        "key": issue["key"],
        "title": str(f.get("summary") or ""),
        "status": str((f.get("status") or {}).get("name") or ""),
        "sp": _sp(f.get(ids.get("dm_sp", ""))),
        "sprints": _values(f.get(ids.get("sprint", ""))),
        "quarters": _values(f.get(ids.get("quarters", ""))),
        "sd_status": " ".join(_values(f.get(ids.get("sd_status", "")))).lower(),
        "teams_done": _values(f.get(ids.get("teams_done", ""))),
    }


def _done_dm(i: dict[str, Any]) -> bool:
    return i["status"] == DONE_STATUS or i["sd_status"] == "done" or TEAM in i["teams_done"]


def _part(i: dict[str, Any]) -> str:
    if i["status"] == DONE_STATUS:
        return "shipped"
    if _done_dm(i):
        return "ready"
    if i["status"] in TEST_STATUSES:
        return "testing"
    if i["status"] in DEV_STATUSES:
        return "dev"
    return "not_started"


def _worked_in(i: dict[str, Any], prefixes: list[str]) -> bool:
    return any(s.startswith(p + " ") for s in i["sprints"] for p in prefixes)


def _qs(i: dict[str, Any]) -> list[tuple[int, int]]:
    return [x for x in (parse_label(s) for s in i["quarters"]) if x]


def _pct(a: float, b: float) -> float | None:
    return round(100.0 * a / b, 1) if b else None


def _cnt_sp(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"count": len(items), "sp": round(sum(i["sp"] for i in items), 1)}


def quarter_report(
    issues: list[dict[str, Any]], q: tuple[int, int], *, today: date,
    plan: dict[str, float] | None = None, jira_url: str = "https://jira.2gis.ru",
) -> dict[str, Any]:
    """DM quarter block from normalized PLN issues; ``plan`` = {key: DM SP} frozen after the challenge."""
    issues = [i for i in issues if not i["title"].lower().startswith("капасити")]
    in_q = months(q)
    nxt = shift(q, 1)
    after = [p for k in range(1, 5) for p in months(shift(q, k))]
    first_next = months(nxt)[0]
    closed_q = today >= quarter_start(nxt)

    base = [i for i in issues if _worked_in(i, in_q)]
    base_keys = {i["key"] for i in base}

    def multi(i: dict[str, Any]) -> bool:
        qs = _qs(i)
        return q in qs and any(x > q for x in qs)

    commitment = [i for i in base if not multi(i)]
    parts = {k: [i for i in base if _part(i) == k] for k, _ in PART_ROWS}
    base_sp = sum(i["sp"] for i in base)
    partition = [
        {"row": title, **_cnt_sp(parts[k]), "pct": _pct(sum(i["sp"] for i in parts[k]), base_sp)}
        for k, title in PART_ROWS
    ]
    not_started_q = [
        i for i in issues if q in _qs(i) and i["key"] not in base_keys and not _done_dm(i)
    ]

    # Slips: 😐 and not closed inside Q.
    mild: list[dict[str, Any]] = []
    strong: list[dict[str, Any]] = []
    marked = [i for i in base if SLIP_MARK in i["title"]]
    if closed_q:
        for i in marked:
            later = [s for s in i["sprints"] if any(s.startswith(p + " ") for p in after)]
            if not later and _done_dm(i):
                continue  # marked, but still closed inside Q
            only_first = later and all(s.startswith(first_next + " ") for s in later)
            (mild if _done_dm(i) and only_first else strong).append(i)

    done_commit = [i for i in commitment if _done_dm(i)]
    closed_commit = [i for i in commitment if i["status"] == DONE_STATUS or i["sd_status"] == "done"]
    shipped_sp = sum(i["sp"] for i in parts["shipped"] + parts["ready"])
    out: dict[str, Any] = {
        "quarter": label(q),
        "closed": closed_q,
        "base": _cnt_sp(base),
        "multi": _cnt_sp([i for i in base if multi(i)]),
        "commitment": _cnt_sp(commitment),
        "partition": partition,
        "not_started_q": _cnt_sp(not_started_q),
        "shipped_dm_pct": _pct(shipped_sp, base_sp),
        "throughput_count_pct": _pct(len(done_commit), len(commitment)),
        "throughput_sp_pct": _pct(sum(i["sp"] for i in done_commit), sum(i["sp"] for i in commitment)),
        "rdr_pct": _pct(len(closed_commit), len(commitment)),
        "slip_marked": len(marked),
        "slip_mild": _cnt_sp(mild),
        "slip_strong": _cnt_sp(strong),
        "plan": None,
        "list": [
            {"key": i["key"], "title": i["title"], "url": f"{jira_url}/browse/{i['key']}",
             "status": i["status"], "sp": i["sp"], "row": dict(PART_ROWS)[_part(i)],
             "multi": "да" if multi(i) else "", "slip": SLIP_MARK if SLIP_MARK in i["title"] else ""}
            for i in sorted(base, key=lambda x: x["key"])
        ],
    }
    if plan is not None:
        earlier = {shift(q, -k) for k in range(1, 5)}
        dropped = [k for k in plan if k not in base_keys]
        rest = [i for i in base if i["key"] not in plan]
        leftover = [i for i in rest if any(x in earlier for x in _qs(i))]
        added = [i for i in rest if i not in leftover]
        plan_sp = sum(plan.values())
        dropped_sp = sum(plan[k] for k in dropped)
        acc = plan_sp - dropped_sp + sum(i["sp"] for i in leftover) + sum(i["sp"] for i in added)
        out["plan"] = {
            "plan": {"count": len(plan), "sp": round(plan_sp, 1)},
            "dropped": {"count": len(dropped), "sp": round(dropped_sp, 1), "keys": sorted(dropped)},
            "leftover": _cnt_sp(leftover),
            "added": _cnt_sp(added),
            "estimate_change_sp": round(base_sp - acc, 1),
            "added_pct": _pct(sum(i["sp"] for i in added), base_sp),
            "scope_change_pct": _pct(sum(i["sp"] for i in added) + dropped_sp, plan_sp),
        }
    return out


def plan_from_issues(issues: list[dict[str, Any]], q: tuple[int, int]) -> dict[str, float]:
    """Plan of Q as Jira shows it now: PLN that passed the challenge with Q in Dev Quarters.

    Valid only right after the challenge (the collector freezes it at the
    start of the quarter); later the live state already holds the facts.
    """
    return {
        i["key"]: i["sp"] for i in issues
        if q in _qs(i) and not i["title"].lower().startswith("капасити")
    }
