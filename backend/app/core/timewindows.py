"""Booking time windows and queue numbers (team update 2026-12-20).

Patients book a time window, not an exact time:

* morning 08:30-12:00 and afternoon 13:30-17:00, the same for every doctor (Asia/Taipei);
* each regular doctor slot is one whole window (one slot per doctor per window);
* per doctor and window: at most 10 hospital + remote appointments, or 5 home visits;
* a queue number orders the patients of one window. Hospital and remote: booking order.
  Home visits: the route's visit order, so they get a number only once the route is planned.

The database enforces the same limits (`check_window_capacity`, `renumber_window_queue` triggers in
design/model.py); these constants keep the backend's messages and queries in step with it.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MORNING, AFTERNOON = "morning", "afternoon"
WINDOWS: dict[str, tuple[time, time]] = {
    MORNING: (time(8, 30), time(12, 0)),
    AFTERNOON: (time(13, 30), time(17, 0)),
}
WINDOW_ORDER = (MORNING, AFTERNOON)

HOSPITAL_CAPACITY = 10   # hospital + remote appointments per doctor per window
HOME_VISIT_CAPACITY = 5  # home visits per doctor per window
HOME_VISIT_MINUTES = 30  # time the car stays at a home visit (routes, ETAs, GPS simulator)

ACTIVE = ("requested", "confirmed")
QUEUED = ("requested", "confirmed", "done")   # statuses that keep their place (and number) in a window


def capacity(setting: str | None) -> int:
    """Places in one window of a slot with this setting (NULL setting = v2 data: hospital rules)."""
    return HOME_VISIT_CAPACITY if setting == "home_visit" else HOSPITAL_CAPACITY


def window_at(moment: datetime, tz: ZoneInfo) -> str | None:
    """The window that contains `moment` (local time), or None outside both windows."""
    local = moment.astimezone(tz).time()
    for name, (start, end) in WINDOWS.items():
        if start <= local < end:
            return name
    return None


def window_of_start(starts_at: datetime, tz: ZoneInfo) -> str:
    """The window a slot or booking belongs to by its start (same rule as SQL `time_window_of`)."""
    return MORNING if starts_at.astimezone(tz).time() < time(13, 30) else AFTERNOON


def window_bounds(day: date, name: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start, end = WINDOWS[name]
    return datetime.combine(day, start, tzinfo=tz), datetime.combine(day, end, tzinfo=tz)


def visit_duration() -> timedelta:
    return timedelta(minutes=HOME_VISIT_MINUTES)
