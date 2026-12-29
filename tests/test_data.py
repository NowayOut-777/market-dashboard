from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

import config
import data_fetch as data
from market_dates import daily_values, is_session, latest_session, open_session


def frame(dates, values):
    return pd.DataFrame({"date": pd.to_datetime(dates), "value": values})


def response(payload):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)


def test_real_trading_days_and_ma(monkeypatch):
    dates = [d for d in pd.bdate_range("2023-01-01", periods=230) if is_session(d.date())][-200:]
    idx = pd.DatetimeIndex(dates + [dates[-1], dates[-1], dates[-1]], tz="America/New_York")
    raw = pd.DataFrame({"Close": list(range(1, 200)) + [999, 200, None, float("inf")]},
                       index=idx.tz_convert("UTC"))
    raw = pd.concat([raw.iloc[50:], raw.iloc[:50]])
    monkeypatch.setattr(data, "_fetch_history_with_retry", lambda *args: raw)
    result = data.fetch_index_history("^GSPC")
    assert len(result) == 200 and result.index.name == "Date"
    assert result.index[-1] == dates[-1]
    assert result["MA200"].iloc[:-1].isna().all()
    assert result["MA200"].iloc[-1] == 100.5


def test_invalid_close_holiday_and_intraday():
    raw = pd.Series([99, 0, -2, 100, 103, 107, 111, 55],
                    index=pd.to_datetime(["2024-11-22", "2024-11-25", "2024-11-26", "2024-11-27",
                                          "2024-11-28", "2024-11-29", "2024-11-30", "2024-12-02"]))
    assert daily_values(raw, session=date(2024, 11, 29)).tolist() == [99, 100, 107]


@pytest.mark.parametrize("now,opened,finished", [
    ("2025-12-22 09:29", None, "2025-12-19"), ("2025-12-22 09:30", "2025-12-22", "2025-12-19"),
    ("2025-12-22 15:59", "2025-12-22", "2025-12-19"), ("2025-12-22 16:00", None, "2025-12-22"),
    ("2025-12-24 12:59", "2025-12-24", "2025-12-23"), ("2025-12-24 13:00", None, "2025-12-24"),
    ("2025-12-25 11:00", None, "2025-12-24"), ("2025-12-27 11:00", None, "2025-12-26")])
def test_open_market_hours(now, opened, finished):
    ny = pd.Timestamp(now, tz="America/New_York").to_pydatetime()
    assert str(open_session(ny)) == str(opened) and str(latest_session(ny)) == finished


def test_running_price_is_shown_but_not_averaged(monkeypatch):
    idx = [d for d in pd.bdate_range("2024-12-01", "2025-12-22") if is_session(d.date())][-201:]
    raw = pd.DataFrame({"Close": [100.] * 200 + [180.]}, index=idx)
    monkeypatch.setattr(data, "_fetch_history_with_retry", lambda *args: raw)
    monkeypatch.setattr(data, "latest_session", lambda: date(2025, 12, 19))
    monkeypatch.setattr(data, "open_session", lambda: date(2025, 12, 22))
    df = data.fetch_index_history("^GSPC")
    assert df["Close"].iloc[-1] == 180 and data.latest_ma(df) == 100
    assert data.previous_close(df["Close"]) == 100
    data._cached_index_history.clear()
    monkeypatch.setattr(data, "open_session", lambda: None)
    assert data.fetch_index_history("^GSPC").index[-1] == pd.Timestamp("2025-12-19")


def test_partial_recovery_without_duplicate_column(monkeypatch):
    idx = pd.to_datetime(["2024-07-02", "2024-07-03"])
    batch = pd.DataFrame({("Adj Close", "XLE"): [100, 101], ("Adj Close", "XLB"): [None, None]}, index=idx)
    monkeypatch.setattr(data.yf, "download", lambda *a, **kw: batch)
    def one(t, period):
        if t == "BAD":
            return pd.DataFrame({"Open": [12]})
        return pd.DataFrame({"Adj Close": [4, 6]}, index=idx.tz_localize("America/New_York"))
    monkeypatch.setattr(data, "_fetch_history_with_retry", one)
    result = data.fetch_multi_close(("XLE", "XLB", "BAD"))
    assert result.to_dict("list") == {"XLE": [100, 101], "XLB": [4, 6]}
    assert result.equals(data.fetch_multi_close(("XLE", "XLB", "BAD")))


def test_sector_comparison_dates_and_breadth(monkeypatch):
    idx = [d for d in pd.bdate_range("2024-01-02", "2025-01-21") if is_session(d.date())]
    close = pd.DataFrame(100., index=idx, columns=["XLE", "XLK", "XLF", "XLC"])
    close.loc[["2025-01-21", "2025-01-17", "2025-01-13", "2024-12-17", "2024-10-17"], "XLE"] = [120, 100, 80, 60, 40]
    close.loc["2025-01-13", "XLK"] = None
    close.loc["2025-01-21", "XLF"] = None
    close.loc[:"2025-01-15", "XLC"] = None
    monkeypatch.setattr(data, "fetch_multi_close", lambda *a, **kw: close)
    out = data.sector_returns((("1일", 1), ("1주", 5), ("1개월", 21), ("3개월", 63)))
    assert out.attrs["lagging"] == ["금융(2025-01-17)"]
    rows = out.set_index("티커")
    assert rows.loc["XLE", ["1일", "1주", "1개월", "3개월"]].tolist() == pytest.approx([20, 50, 100, 200])
    assert pd.isna(rows.loc["XLK", "1주"])
    assert rows.loc["XLC", "1일"] == 0 and pd.isna(rows.loc["XLC", "1개월"])
    ma = rows["200일선 대비"].dropna()
    assert len(ma) == 2 and (ma > 0).sum() == 1 and ma["XLK"] == 0


def test_cpi_calendar_and_missing_month():
    df = frame(["2024-03-31", "2023-01-01", "2023-03-01", "2023-03-01", "2024-02-01",
                "2024-01-01", "2023-04-01", "2024-04-01", "2023-05-01", "2024-05-01"],
               [110, 200, 80, 100, 70, 190, 0, 200, -20, 4])
    result = data.cpi_yoy(df)
    assert list(result.index.strftime("%Y-%m")) == ["2024-01", "2024-03"]
    assert result.tolist() == pytest.approx([-5, 10])
    assert data.value_months_ago(result, result.index) is None
    assert data.value_months_ago(pd.Series([7, 8]), pd.to_datetime(["2024-03-29", "2024-04-30"])) == 7


def test_sahm_prior_twelve_and_unavailable_month(monkeypatch):
    dates = pd.date_range("2023-01-01", periods=15, freq="MS")
    unrate = frame(dates, [3.] * 14 + [4.5])
    assert data.sahm_rule(unrate).tolist() == [0.5]
    assert data.sahm_rule(unrate.drop(index=6)).empty
    assert data.sahm_rule(frame(dates, [4.] * 14 + [3.4])).iloc[-1] == pytest.approx(-0.2)
    series = {"UNRATE": unrate, "SAHMREALTIME": frame([dates[-2]], [0.1])}
    monkeypatch.setattr(data, "fetch_fred_series", lambda sid, *a, **kw: series.get(sid, pd.DataFrame()))
    m = data.fetch_macro("fake")
    assert m["sahm"].attrs["calculated"] and m["sahm"].iloc[-1]["value"] == 0.5
    series["SAHMREALTIME"] = frame([dates[-1]], [0.48])
    assert data.fetch_macro("fake")["sahm"].iloc[-1]["value"] == 0.48


def test_fred_valid_number_zero_negative_duplicate(monkeypatch):
    obs = [{"date": d, "value": v} for d, v in [("2024-01-03", "."), ("2024-01-02", "0"),
           ("bad", "4"), ("2024-01-02", "6"), ("2024-01-01", "-0.2"), ("2024-01-04", "inf")]]
    monkeypatch.setattr(data.requests, "get", lambda *a, **kw: response({"observations": obs}))
    assert data.fetch_fred_series("T10Y2Y", "fake")["value"].tolist() == [-0.2, 0]
    assert (config.FRED_SERIES["t10y2y"], config.FRED_SERIES["t10y3m"]) == ("T10Y2Y", "T10Y3M")


@pytest.mark.parametrize("score,rating", [(0, "extreme fear"), (24.99, "extreme fear"), (25, "fear"),
    (45, "neutral"), (55, "greed"), (75, "extreme greed"), (100, "extreme greed"),
    (-1, None), (101, None), (float("nan"), None), (False, None), (None, None)])
def test_cnn_thresholds(score, rating):
    assert data.fear_greed_rating(score) == rating


def test_cnn_bad_component_does_not_hide_total(monkeypatch):
    key, bad = list(config.FEAR_GREED_COMPONENTS)[:2]
    payload = {"fear_and_greed": {"score": 45, "rating": "fear", "previous_close": "bad"},
               key: {"score": 75, "rating": "fear"}, bad: {"score": float("nan")}}
    monkeypatch.setattr(data.requests, "get", lambda *a, **kw: response(payload))
    fg = data.fetch_fear_greed()
    assert fg["rating"] == "neutral" and fg["previous_close"] is None
    assert bad not in fg["components"] and fg["components"][key]["rating"] == "extreme greed"


def test_index_retry_after_etf_fallback(monkeypatch):
    now = [500.]
    calls = []
    def get(t, period):
        calls.append(t)
        if t == "^GSPC" and now[0] < 620:
            return pd.DataFrame()
        return pd.DataFrame({"Close": [10, 11]}, index=pd.to_datetime(["2024-02-01", "2024-02-02"]))
    monkeypatch.setattr(data, "_fetch_history_with_retry", get)
    monkeypatch.setattr(data.time, "time", lambda: now[0])
    for _ in range(2):
        assert data.fetch_index_history("^GSPC").attrs["source_ticker"] == "SPY"
    assert calls == ["^GSPC", "SPY"]
    now[0] = 620
    assert data.fetch_index_history("^GSPC").attrs["source_ticker"] == "^GSPC"


def test_futures_nonpositive_base(monkeypatch):
    raw = pd.DataFrame({"Close": [0, -2]}, index=pd.to_datetime(["2024-02-01", "2024-02-02"]))
    monkeypatch.setattr(data, "_fetch_history_with_retry", lambda *args: raw)
    assert data.fetch_latest_price("CL=F") is None


def test_mixed_dst_offsets_and_local_midnight():
    s = pd.Series([12, 15, 19, 21], index=["2025-03-07T16:00:00-05:00",
                  "2025-03-10T16:00:00-04:00", "2025-03-11T00:30:00+00:00", "bad"])
    result = daily_values(s, session=date(2025, 3, 10))
    assert result.index.strftime("%Y-%m-%d").tolist() == ["2025-03-07", "2025-03-10"]
    assert result.tolist() == [12, 19]


def test_expired_partial_data_is_released(monkeypatch):
    now = [0.]
    monkeypatch.setattr(data.time, "time", lambda: now[0])
    assert not data._failed_recently("old")
    data._mark_failed("old")
    data._partial_memo["old"] = pd.DataFrame({"Close": [10]})
    now[0] = 119
    data._mark_failed("recent")
    assert data._failed_recently("old")
    now[0] = 120
    data._mark_failed("new")
    assert "old" not in data._partial_memo and "old" not in data._fail_memo
    assert data._failed_recently("recent")


def test_sector_ma_uses_only_finished_days(monkeypatch):
    idx = [d for d in pd.bdate_range("2024-12-01", "2025-12-22") if is_session(d.date())][-201:]
    close = pd.DataFrame({"XLK": [200.] + [100.] * 199 + [100.2]}, index=idx)
    monkeypatch.setattr(data, "fetch_multi_close", lambda *a, **kw: close)
    monkeypatch.setattr(data, "latest_session", lambda: date(2025, 12, 19))
    out = data.sector_returns((("1일", 1),))
    assert out["200일선 대비"].iloc[0] == pytest.approx((100.2 / 100.5 - 1) * 100)


def test_price_change_across_a_gap_names_the_compared_day(monkeypatch):
    days = ["2024-06-03", "2024-06-05"]
    monkeypatch.setattr(data, "_fetch_history_with_retry",
                        lambda *args: pd.DataFrame({"Close": [1300, 1326]}, index=pd.to_datetime(days)))
    assert data.fetch_latest_price("KRW=X")["compared_to"] == "2024-06-03"
    days[1] = "2024-06-04"
    data._cached_latest_price.clear()
    assert "compared_to" not in data.fetch_latest_price("KRW=X")
