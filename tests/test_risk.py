import pandas as pd
import pytest

import risk_interpreter as risk


def rates(first, last):
    return pd.DataFrame({"date": pd.bdate_range("2024-06-03", periods=6), "value": [first] * 5 + [last]})


@pytest.mark.parametrize("end,level", [(4.30, "danger"), (3.70, "watch"), (4.29, "safe"), (3.71, "safe")])
def test_rate_boundary(end, level):
    assert risk.interpret_10y(rates(4., end)["value"]).level == level


@pytest.mark.parametrize("v,level", [(3.49, "safe"), (3.5, "neutral"), (5, "neutral"),
                                    (5.01, "watch"), (7, "watch"), (7.01, "danger")])
def test_hy_levels_no_advice(v, level):
    sig = risk.interpret_hy_spread(pd.Series([v]))
    assert sig.level == level
    assert not any(word in sig.detail for word in ("매수", "매도", "노출 축소"))


def test_hy_jump_and_combo_same_period():
    h, y = rates(2.6, 3.1), rates(4, 4.3)
    sig = risk.interpret_hy_spread(h["value"])
    assert sig.level == "danger" and "+50bp" in sig.headline
    assert "동시 상승" in risk.combine_rates(y, h).headline
    assert "금리 하락" in risk.combine_rates(rates(4, 3.7), h).headline
    for i in (0, 5):
        other = h.copy()
        other.loc[i, "date"] += pd.Timedelta(days=1)
        assert risk.combine_rates(y, other).headline == "판단 보류"
    assert risk.combine_rates(y.iloc[1:], h).headline == "판단 보류"


def test_one_day_publication_lag_uses_common_dates():
    def series(values):
        return pd.DataFrame({"date": pd.bdate_range("2024-06-03", periods=len(values)), "value": values})
    y, h = series([4, 4, 4, 4, 4, 4.3, 3.9]), series([2.6] * 5 + [3.1])
    sig = risk.combine_rates(y, h)  # 10년물만 하루 먼저 나온 날
    assert "동시 상승" in sig.headline and "30bp" in sig.detail and "50bp" in sig.detail
    late = h.assign(date=h["date"] - pd.Timedelta(days=14))
    assert risk.combine_rates(series([4] * 16), late).headline == "판단 보류"


@pytest.mark.parametrize("interpret,levels", [(risk.interpret_vix, [15, 20, 30]), (risk.interpret_move, [80, 110, 140])])
def test_volatility(interpret, levels):
    assert [interpret(x).level for x in [levels[0]-0.01] + levels] == ["safe", "neutral", "watch", "danger"]
    for bad in (-1, None, float("nan"), float("inf")):
        assert interpret(bad).headline == "데이터 없음"


def test_missing_not_zero():
    for fn in (risk.interpret_10y, risk.interpret_hy_spread, risk.interpret_sahm):
        for v in (pd.Series(dtype=float), pd.Series([2, float("nan")]), pd.Series([float("inf")])):
            assert fn(v).headline == "데이터 없음"
    assert risk._five_day_change_bp(pd.Series([3, 3, None, 3, 3, 4])) is None


def test_yield_curve_zero_one_or_both_inverted_and_date_mismatch():
    def curve(a, b):
        return risk.interpret_yield_curve(pd.Series([a]), pd.Series([b]))
    assert curve(0, 1).level == "neutral" and "같습니다" in curve(0, 1).detail
    assert "10Y-2Y만" in curve(-1, 0).headline
    assert "10Y-3M만" in curve(0, -1).headline
    assert "장단기 금리 역전" in curve(-1, -2).headline
    assert curve(1, 2).level == "safe"
    # 하루 늦게 나온 쪽이 있으면 둘 다 나온 마지막 날로 판단하고, 7일 넘게 벌어지면 보류한다.
    lag = risk.curve_from_frames(rates(1, -1), rates(2, -1).iloc[:-1])
    assert lag.level == "safe" and "+1.00%p" in lag.headline and "+2.00%p" in lag.headline
    old = rates(2, 2).assign(date=lambda d: d["date"] - pd.Timedelta(days=30))
    assert risk.curve_from_frames(rates(1, 1), old).headline == "판단 보류"


def test_scattered_inversion_days_with_duplicates():
    s = pd.Series([-1, 1] * 19)
    assert risk.interpret_yield_curve(pd.concat([s, s]), s).level == "safe"
    sig = risk.interpret_yield_curve(pd.Series([-1, 1] * 20), s)
    assert sig.level == "watch" and "20일" in sig.detail and "직후" not in sig.headline
    assert risk.interpret_yield_curve(pd.Series([-1] * 20 + [1] * 252), s).level == "safe"


def test_sahm_boundaries_do_not_claim_trend():
    assert risk.interpret_sahm(pd.Series([0.29])).level == "safe"
    watch = risk.interpret_sahm(pd.Series([0.49, 0.3]))
    assert watch.level == "watch" and "상승" not in watch.headline
    sig = risk.interpret_sahm(pd.Series([0.5]))
    assert sig.level == "danger" and "이상" in sig.detail


def frame(days, values):
    return pd.DataFrame({"date": pd.to_datetime(days), "value": values})


def test_combined_change_uses_the_real_fifth_session_back():
    days = [f"2024-06-{d:02d}" for d in (3, 4, 5, 6, 7, 10, 11, 12)]
    y = frame(days, [4.0] + [4.31] * 7).drop(index=3)
    h = frame(days, [2.6] + [3.11] * 7).drop(index=4)
    sig = risk.combine_rates(y, h)
    assert "동시 상승" not in sig.headline and sig.headline != "판단 보류"
    # 월말 주말 값은 거래일로 세지 않는다.
    weekend = pd.concat([h, frame(["2024-06-08"], [3.11])]).sort_values("date")
    assert risk.combine_rates(y, weekend).headline == sig.headline


def test_bond_holiday_five_sessions_back_uses_the_day_before():
    days = [f"2024-06-{d:02d}" for d in (3, 4, 5, 6, 7, 10, 11, 12)]
    h = frame(days, [2.6] * 2 + [3.2] * 6)
    # 10년물이 쉰 5일(기준일 12일의 5거래일 전) 대신 4일과 견준다.
    sig = risk.combine_rates(frame(days, [4.0] * 2 + [4.4] * 6).drop(index=2), h)
    assert "동시 상승" in sig.headline
    # 앞의 공통된 날이 너무 멀면 판단하지 않는다.
    far = frame(["2024-05-20"] + days, [4.0] + [4.4] * 8).drop(index=[1, 2, 3])
    assert risk.combine_rates(far, pd.concat([frame(["2024-05-20"], [2.6]), h])).headline == "판단 보류"


def test_inversion_days_are_counted_per_series():
    days = pd.bdate_range("2024-06-03", periods=21)
    two = frame(days, [-0.1] * 20 + [0.1])
    three = frame(days, [0.2] * 21).iloc[1:]
    assert "풀림" in risk.curve_from_frames(two, three).headline


def test_curve_date_is_the_day_used():
    two, three = frame(["2024-06-07", "2024-06-10"], [1, -1]), frame(["2024-06-07"], [2])
    assert risk.curve_date(two, three) == pd.Timestamp("2024-06-07")


def test_zero_spread_is_a_valid_neutral():
    zero = risk.interpret_yield_curve(pd.Series([0.0]), pd.Series([0.2]))
    assert "데이터 부족" not in risk.combine_cycle(zero, risk.interpret_sahm(pd.Series([0.1]))).headline
    assert "데이터 부족" in risk.combine_cycle(zero, risk.interpret_sahm(pd.Series(dtype=float))).headline
