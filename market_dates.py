"""미국 주식 정규장 달력. 일봉 날짜는 뉴욕 현지 거래일이다."""
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
from dateutil.easter import easter

NY = ZoneInfo("America/New_York")
DAY = timedelta(days=1)


def _observed(d):
    if d.weekday() == 5:
        return d - DAY
    return d + DAY if d.weekday() == 6 else d


def _weekday(year, month, weekday, week):
    first = date(year, month, 1)
    return first + DAY * ((weekday - first.weekday()) % 7 + 7 * (week - 1))


@lru_cache(maxsize=32)
def _holidays(year):
    jan = date(year, 1, 1)
    may_end = date(year, 5, 31)
    days = {
        jan + DAY if jan.weekday() == 6 else jan,  # 토요일인 새해 첫날은 전년 말에 대체하지 않는다.
        _weekday(year, 2, 0, 3), easter(year) - DAY * 2,
        may_end - DAY * may_end.weekday(), _observed(date(year, 7, 4)),
        _weekday(year, 9, 0, 1), _weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    }
    if year >= 1998:
        days.add(_weekday(year, 1, 0, 3))
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))
    return days


_SPECIAL = {date(2001, 9, n) for n in range(11, 15)} | {
    date(2004, 6, 11), date(2007, 1, 2), date(2012, 10, 29), date(2012, 10, 30),
    date(2018, 12, 5), date(2025, 1, 9),
}


def is_session(day):
    return day.weekday() < 5 and day not in _holidays(day.year) and day not in _SPECIAL


def previous_session(day):
    day -= DAY
    while not is_session(day):
        day -= DAY
    return day


def _close_hour(day):
    early = (day.month, day.day) in {(7, 3), (12, 24)} or day == _weekday(day.year, 11, 3, 4) + DAY
    return 13 if early else 16


def _in_ny(now):
    now = now or datetime.now(NY)
    return now.astimezone(NY) if now.tzinfo is not None else now


def latest_session(now=None):
    now = _in_ny(now)
    day = now.date()
    return day if is_session(day) and now.hour >= _close_hour(day) else previous_session(day)


def open_session(now=None):
    """정규장이 열려 있으면 오늘 날짜, 아니면 None."""
    now = _in_ny(now)
    day = now.date()
    return day if is_session(day) and (now.hour, now.minute) >= (9, 30) and now.hour < _close_hour(day) else None


def daily_values(series, *, us_stock=True, session=None, positive=True):
    """중복 일봉은 마지막 유효값 한 개만 남긴다. 다른 시장은 현지 날짜를 유지한다."""
    s = pd.to_numeric(series, errors="coerce").replace([float("inf"), -float("inf")], float("nan")).dropna()
    if positive:
        s = s[s > 0]
    # 서머타임 전후의 오프셋이 섞인 문자열은 한 번에 변환하면 날짜가 빠질 수 있다.
    if isinstance(s.index, pd.DatetimeIndex):
        index = s.index
    else:
        def local_date(value):
            try:
                ts = pd.Timestamp(value)
                if ts.tzinfo is not None:
                    ts = ts.tz_convert(NY) if us_stock else ts
                    ts = ts.tz_localize(None)
                return ts
            except (TypeError, ValueError, OverflowError):
                return pd.NaT
        index = pd.DatetimeIndex([local_date(v) for v in s.index])
    if index.tz is not None:
        if us_stock:
            index = index.tz_convert(NY)
        index = index.tz_localize(None)
    s.index = index.normalize().rename("Date")
    s = s[~s.index.isna() & ~s.index.duplicated(keep="last")].sort_index()
    if us_stock:
        end = session or latest_session()
        s = s.loc[[d.date() <= end and is_session(d.date()) for d in s.index]]
    return s
