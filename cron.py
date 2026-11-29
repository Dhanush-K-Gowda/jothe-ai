"""
Tiny 5-field cron parser (stdlib only), evaluated in LOCAL time.

    ┌──────── minute       0-59
    │ ┌────── hour         0-23
    │ │ ┌──── day of month 1-31
    │ │ │ ┌── month        1-12
    │ │ │ │ ┌ day of week  0-6 (0 = Sunday, 7 also = Sunday)
    0 9 * * 1-5            -> weekdays at 09:00

Each field: *  |  5  |  1,15  |  1-5  |  */15  |  1-30/2
Not supported: names (MON, JAN), L, W, #, @daily.

Like classic cron: if BOTH day-of-month and day-of-week are restricted, a day matches
when EITHER matches ("0 9 1 * 1" = the 1st of the month AND every Monday).
"""

from __future__ import annotations

from datetime import datetime, timedelta

FIELDS = [("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31),
          ("month", 1, 12), ("day of week", 0, 7)]


class CronError(ValueError):
    pass


def _parse_field(text: str, name: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in text.split(","):
        rng, _, step_s = part.partition("/")
        try:
            step = int(step_s) if step_s else 1
            if rng == "*":
                start, end = lo, hi
            elif "-" in rng:
                a, b = rng.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = int(rng)
                end = hi if step_s else start  # "5/10" = from 5 every 10
        except ValueError:
            raise CronError(f"bad {name} field: {text!r}")
        if step < 1 or not (lo <= start <= end <= hi):
            raise CronError(f"{name} field {text!r} out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    return values


class Cron:
    def __init__(self, expr: str):
        parts = expr.split()
        if len(parts) != 5:
            raise CronError(f"need 5 fields (minute hour day month weekday), got {len(parts)}: {expr!r}")
        self.expr = expr
        sets = [_parse_field(p, *f) for p, f in zip(parts, FIELDS)]
        self.minutes, self.hours, self.days, self.months, dow = sets
        self.weekdays = {d % 7 for d in dow}             # 7 -> 0 (Sunday)
        self.any_day = parts[2] == "*"
        self.any_weekday = parts[4] == "*"

    def _day_ok(self, t: datetime) -> bool:
        dom = t.day in self.days
        dow = (t.isoweekday() % 7) in self.weekdays      # isoweekday: Mon=1..Sun=7
        if self.any_day or self.any_weekday:
            return dom and dow                           # one of them is "*" (always true)
        return dom or dow

    def next_after(self, after: datetime) -> datetime:
        """First matching minute strictly after `after` (naive local datetime)."""
        t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = after + timedelta(days=366 * 5)
        # Jump a month/day/hour at a time instead of checking every minute.
        while t < limit:
            if t.month not in self.months:
                t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            elif not self._day_ok(t):
                t = t.replace(hour=0, minute=0) + timedelta(days=1)
            elif t.hour not in self.hours:
                t = t.replace(minute=0) + timedelta(hours=1)
            elif t.minute not in self.minutes:
                t += timedelta(minutes=1)
            else:
                return t
        raise CronError(f"{self.expr!r} never fires (e.g. Feb 30)")
