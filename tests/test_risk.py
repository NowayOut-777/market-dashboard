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
