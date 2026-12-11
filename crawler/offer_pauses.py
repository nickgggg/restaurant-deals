"""Parse temporary offer exclusions without confusing them with expiry dates."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

MONTHS = "January February March April May June July August September October November December".split()
MONTH_NUMBERS = {name.casefold(): index for index, name in enumerate(MONTHS, 1)}
MONTH_NUMBERS.update({name[:3].casefold(): index for index, name in enumerate(MONTHS, 1)})
_MONTH = "|".join(f"{name}|{name[:3]}" for name in MONTHS)
_DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|(?:{_MONTH})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?)"
_RANGE = re.compile(rf"\b(?P<start>{_DATE})[\s,]*(?:through|thru|to|until|[-–—])\s*(?P<end>{_DATE})\b", re.I)
_PAUSE = re.compile(
    r"\b(?:paus(?:ed|es)|suspend(?:ed|s)|excluded|blackout|unavailable|"
    r"not\s+(?:available|offered|valid|running)|will\s+not\s+(?:run|be offered|be available))\b", re.I
)


def pause_dates(notice: str) -> tuple[str, str] | None:
    """Accept one explicit date range, with at least one explicit year."""
    if not _PAUSE.search(notice) or re.search(r"\b(?:may|might|could)\s+be\s+(?:paused|suspended|excluded|unavailable)\b", notice, re.I):
        return None
    ranges = list(_RANGE.finditer(notice))
    if len(ranges) != 1:
        return None

    def parts(value: str) -> tuple[int | None, int, int]:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            year, month, day = map(int, value.split("-"))
            return year, month, day
        name, day, *year = re.findall(r"[A-Za-z]+|\d+", value)
        if year and len(year[0]) != 4:
            year = year[1:]
        return int(year[0]) if year else None, MONTH_NUMBERS[name.casefold()], int(day)

    sy, sm, sd = parts(ranges[0]["start"])
    ey, em, ed = parts(ranges[0]["end"])
    if sy is None and ey is None:
        return None
    wraps_year = (em, ed) < (sm, sd)
    try:
        start = date(sy if sy is not None else ey - wraps_year, sm, sd)
        end = date(ey if ey is not None else sy + wraps_year, em, ed)
    except ValueError:
        return None
    return (start.isoformat(), end.isoformat()) if start <= end else None


def named_pause_windows(title: str, notices: list[tuple[str, tuple[str, str]]]) -> list[dict[str, str]]:
    """Conservative fallback: require the complete named heading in the notice."""
    heading = re.split(r"\s+[–—|]\s+|:", title, maxsplit=1)[0]
    heading = re.sub(r"\b(?:all day|specials?|deals?)\s*[!?]?\s*$", "", heading, flags=re.I)
    words = re.findall(r"\w+", heading.casefold())
    if len(words) < 2 or any(word.isdigit() for word in words):
        return []
    normalized = " " + " ".join(words) + " "
    return [
        {"start": bounds[0], "end": bounds[1]}
        for notice, bounds in notices
        if normalized in " " + " ".join(re.findall(r"\w+", notice.casefold())) + " "
    ]


def pause_windows(pauses: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Keep validated date windows through duplicate merging and feed export."""
    windows: set[tuple[str, str]] = set()
    for window in pauses:
        if not isinstance(window, dict):
            continue
        start, end = window.get("start"), window.get("end")
        if not isinstance(start, str) or not isinstance(end, str):
            continue
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            continue
        if first.isoformat() == start and last.isoformat() == end and first <= last:
            windows.add((start, end))
    return [{"start": start, "end": end} for start, end in sorted(windows)]
