"""Numeric five-field cron with IANA timezones and explicit DST semantics."""

import calendar
import os
import re
import stat
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .workspace import open_directory, validated_parts


FIELD = re.compile(r"(\*|[0-9]{1,2}(?:-[0-9]{1,2})?)(?:/([0-9]{1,2}))?\Z")
DAY = timedelta(days=1)
FILE_POLL_SECONDS = 2


def cron_field(expression, low, high):
    values = set()
    for item in expression.split(","):
        match = FIELD.fullmatch(item)
        if match is None:
            raise ValueError(f"Invalid cron field: {expression}.")
        span, step = match.groups()
        increment = int(step) if step is not None else 1
        if span == "*":
            start, end = low, high
        elif "-" in span:
            start, end = map(int, span.split("-"))
        else:
            start = end = int(span)
            if step is not None:
                raise ValueError("Cron increments require a wildcard or range.")
        if not low <= start <= end <= high or increment < 1:
            raise ValueError(f"Cron field must be within {low}–{high}, with a positive increment.")
        values.update(range(start, end + 1, increment))
    return values


class Cron:
    def __init__(self, expression, zone):
        if not isinstance(expression, str) or len(expression) > 256 or len(expression.split()) != 5:
            raise ValueError("Expected five numeric cron fields: minute hour day month weekday.")
        if not isinstance(zone, str) or not zone:
            raise ValueError("Cron requires an IANA timezone name.")
        try:
            self.zone = ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown or unavailable IANA timezone: {zone}.") from exc
        minute, hour, day, month, weekday = expression.split()
        self.minutes = sorted(cron_field(minute, 0, 59))
        self.hours = sorted(cron_field(hour, 0, 23))
        self.days = cron_field(day, 1, 31)
        self.months = cron_field(month, 1, 12)
        self.weekdays = {value % 7 for value in cron_field(weekday, 0, 7)}
        if len(self.weekdays) == 7 and not any(
            min(self.days) <= calendar.monthrange(2000, month)[1] for month in self.months
        ):
            raise ValueError("Cron expression cannot match a calendar date.")

    def matches_day(self, day):
        if day.month not in self.months:
            return False
        month_day = day.day in self.days
        week_day = (day.weekday() + 1) % 7 in self.weekdays
        if len(self.days) == 31 or len(self.weekdays) == 7:
            return month_day and week_day
        return month_day or week_day

    def occurrence(self, timestamp, *, forward):
        """Find the next strictly after, or the latest at or before, a UTC second."""
        utc_day = datetime.fromtimestamp(timestamp, timezone.utc).date()
        # Any valid UTC offset is strictly less than 24 hours in magnitude.
        day = utc_day - DAY if forward else utc_day + DAY
        best = None
        # The maximum gap between Gregorian leap days is eight years.
        # Include extra years for local timezone transitions that skip a wall time.
        for _ in range(12 * 366):
            midnight = int(datetime.combine(day, time(), timezone.utc).timestamp())
            earliest, latest = midnight - 86_400, midnight + 172_800
            if forward and best is not None and earliest >= best:
                return best
            if not forward and best is not None and latest <= best:
                return best
            if self.matches_day(day):
                for hour in self.hours:
                    for minute in self.minutes:
                        wall = datetime.combine(day, time(hour, minute))
                        for fold in (0, 1):
                            aware = wall.replace(tzinfo=self.zone, fold=fold)
                            candidate = int(aware.timestamp())
                            if forward:
                                useful = candidate > timestamp and (best is None or candidate < best)
                            else:
                                useful = candidate <= timestamp and (best is None or candidate > best)
                            if useful and datetime.fromtimestamp(candidate, self.zone).replace(tzinfo=None) == wall:
                                best = candidate
            day += DAY if forward else -DAY
        raise ValueError("Cron has no reachable occurrence within twelve years.")

    def next(self, timestamp):
        return self.occurrence(timestamp, forward=True)

    def latest(self, timestamp):
        return self.occurrence(timestamp, forward=False)


@lru_cache(maxsize=128)
def cron_schedule(expression, zone):
    return Cron(expression, zone)


def file_signature(workspace, relative):
    """Observe bounded metadata for one regular workspace file, including absence."""
    parts = validated_parts(relative)
    if not parts:
        raise ValueError("A watch requires a file path.")
    try:
        with open_directory(workspace, parts[:-1]) as parent:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        # Losing the workspace is an observation error, not a file deletion.
        with open_directory(workspace, ()):
            return "missing"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("A watch can only target a regular file with a single link.")
    return ":".join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)))


def debounce_observation(watch, signature, now):
    baseline = watch["baseline"]
    if signature is None or signature == baseline:
        return baseline, None, None, False
    if signature != watch["candidate"]:
        return baseline, signature, now, False
    if now - watch["changed_at"] >= watch["debounce"]:
        return signature, None, None, True
    return baseline, signature, watch["changed_at"], False
