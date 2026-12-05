"""Russian production calendar: which days are working days.

Same data planeta.2gis.ru draws in its vacation schedule (it is hardcoded
in planeta's frontend, there is no API): fixed public holidays, the
government's yearly transfers, and working Saturdays. Extend ``_EXTRA_OFF``
and ``_WORKING_WEEKENDS`` every year when the new calendar is published.
"""

from __future__ import annotations

from datetime import date

# (month, day) — every year.
_FIXED_OFF = {
    *((1, d) for d in range(1, 9)),
    (2, 23), (3, 8), (5, 1), (5, 9), (6, 12), (11, 4),
}
# Transferred days off, per year.
_EXTRA_OFF: dict[int, set[tuple[int, int]]] = {
    2025: {(5, 2), (5, 8), (6, 13), (11, 3), (12, 31)},
    2026: {(1, 9), (3, 9), (5, 11), (12, 31)},
    2027: {(2, 22), (5, 3), (5, 10), (6, 14), (11, 5), (12, 31)},
}
# Saturdays/Sundays that are working days.
_WORKING_WEEKENDS: dict[int, set[tuple[int, int]]] = {
    2025: {(11, 1)},
    2027: {(2, 20)},
}

KNOWN_YEARS = frozenset(_EXTRA_OFF)


def is_working_day(d: date) -> bool:
    md = (d.month, d.day)
    if md in _WORKING_WEEKENDS.get(d.year, set()):
        return True
    if d.weekday() >= 5:
        return False
    return md not in _FIXED_OFF and md not in _EXTRA_OFF.get(d.year, set())
