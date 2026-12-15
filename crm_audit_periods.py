"""Calendar and coverage rules shared by control runs and future auditor interfaces."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from crm_leads import CRMError


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    def __post_init__(self):
        if self.start > self.end:
            raise CRMError("Начало периода не может быть позже окончания.")

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def as_dict(self):
        return {"date_from": self.start.isoformat(), "date_to": self.end.isoformat()}

    def contains(self, other):
        return self.start <= other.start <= other.end <= self.end


def month_period(year, month):
    return Period(date(year, month, 1), date(year, month, monthrange(year, month)[1]))


def rolling_period(days, reference_day):
    if days not in {7, 14, 30}:
        raise CRMError("Доступны последние 7, 14 или 30 завершённых дней.")
    return Period(reference_day - timedelta(days=days), reference_day - timedelta(days=1))


def previous_period(period, *, calendar_month=False):
    if calendar_month:
        if period != month_period(period.start.year, period.start.month):
            raise CRMError("Для сравнения календарных месяцев нужен полный календарный месяц.")
        previous = period.start - timedelta(days=1)
        return month_period(previous.year, previous.month)
    return Period(period.start - timedelta(days=period.days), period.start - timedelta(days=1))


def period_buckets(period, unit):
    if unit not in {"week", "month"}:
        raise CRMError("Выберите недельную или месячную динамику.")
    cursor, buckets = period.start, []
    while cursor <= period.end:
        if unit == "week":
            boundary = cursor + timedelta(days=6 - cursor.weekday())
            full_start = cursor - timedelta(days=cursor.weekday())
        else:
            month = month_period(cursor.year, cursor.month)
            full_start, boundary = month.start, month.end
        last = min(period.end, boundary)
        buckets.append({"period": Period(cursor, last).as_dict(), "partial": cursor != full_start or last != boundary})
        if last == period.end:
            break
        cursor = last + timedelta(days=1)
    return buckets


def seasonal_baseline(period):
    def year_earlier(day):
        year = day.year - 1
        return day.replace(year=year, day=min(day.day, monthrange(year, day.month)[1]))

    baseline = Period(year_earlier(period.start), year_earlier(period.end))
    return {"period": baseline.as_dict(), "same_day_count": baseline.days == period.days}


def audit_periods(period, *, comparison=None, previous=False, calendar_month=False, dynamics=None, seasonal=False):
    if previous and comparison is not None:
        raise CRMError("Выберите один режим сравнения за один запуск.")
    other = previous_period(period, calendar_month=calendar_month) if previous else comparison
    return {"period": period.as_dict(), "comparison": other.as_dict() if other else None,
            "comparison_same_day_count": other.days == period.days if other else None,
            "dynamics": period_buckets(period, dynamics) if dynamics else [],
            "seasonal_baseline": seasonal_baseline(period) if seasonal else None}


def snapshot_coverage(period, source_start, source_end, exported, reference_day):
    available = Period(source_start, source_end)
    export_day = exported.date() if isinstance(exported, datetime) else exported
    return {"period": period.as_dict(), "source_period": available.as_dict(),
            "complete": available.contains(period), "snapshot_age_days": (reference_day - export_day).days,
            "days_between_requested_end_and_snapshot": (export_day - period.end).days}
