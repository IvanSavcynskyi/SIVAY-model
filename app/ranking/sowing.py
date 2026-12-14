"""Calendar defaults for planning when the farm has no sowing date."""
from dataclasses import dataclass
from datetime import date
from calendar import monthrange


DEFAULT_WINDOWS = {
    "spring": ("03-01", "05-31"),
    "summer": ("04-15", "06-30"),
    "winter": ("09-01", "11-15"),
    "rapeseed_winter": ("08-01", "09-20"),
}


@dataclass(frozen=True)
class SowingPlan:
    when: date
    source: str
    year_matches: bool
    window_closed: bool


def _calendar_date(year, month_day):
    month, day = map(int, month_day.split("-"))
    return date(year, month, min(day, monthrange(year, month)[1]))


def sowing_plan(crop, request, snapshot, rules, parent_id):
    year = request.target_season.harvest_year - (crop.season_type == "winter")
    windows = [
        window for window in rules.sowing_windows
        if window.crop_variant == crop.id and window.region in {snapshot.region, "UA"}
        and (window.status == "approved" or (snapshot.demo and window.status == "demo"))
        and window.earliest and window.latest
    ]
    window = max(windows, key=lambda item: item.region == snapshot.region, default=None)
    first, last = (
        (window.earliest, window.latest) if window
        else DEFAULT_WINDOWS.get(crop.id, DEFAULT_WINDOWS[crop.season_type])
    )
    start = _calendar_date(year, first)
    end = _calendar_date(year + (last < first), last)
    dates = snapshot.field_signals.weather.get("sowing_dates", {})
    given = dates.get(crop.id)
    shared = dates.get(parent_id)
    if given is None and shared and year <= date.fromisoformat(shared).year <= end.year:
        given = shared
    if given is not None:
        when = date.fromisoformat(given)
        matches = year <= when.year <= end.year
        closed = request.as_of_date > end and (not matches or when < request.as_of_date)
        return SowingPlan(when, "provided", matches, closed)
    return SowingPlan(max(start, min(request.as_of_date, end)),
                      "approved_window" if window and window.status == "approved" else
                      "demo_window" if window else "season_start", True, request.as_of_date > end)
