"""브라우저 없이 화면 함수에 전달된 수치와 문구만 검사한다."""
from contextlib import nullcontext
from datetime import date
import os
import runpy
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import streamlit as st

import ai_briefing
import config
import data_fetch as data
import gemini_client
import market_dates
import risk_interpreter


@pytest.fixture
def screen(monkeypatch):
    for module in (config, gemini_client, market_dates, data, risk_interpreter, ai_briefing):
        monkeypatch.setattr(module, "_loaded_mtime", os.path.getmtime(module.__file__), raising=False)
    calls = {}
    def assign(name, value):
        monkeypatch.setattr(st, name, value, raising=False)
    class Session(dict):
        __getattr__ = dict.__getitem__
        __setattr__ = dict.__setitem__
    assign("session_state", Session())
    assign("cache_resource", lambda fn: fn)
    for name in ("title", "caption", "metric", "markdown", "warning", "info", "error", "write",
                 "plotly_chart", "set_page_config", "divider", "button", "toggle"):
        calls[name] = Mock(return_value=False)
        assign(name, calls[name])
    for name in ("expander", "container", "spinner"):
        assign(name, lambda *a, **kw: nullcontext())
    for name in ("columns", "tabs"):
        assign(name, lambda n: [nullcontext() for _ in range(n if isinstance(n, int) else len(n))])
    for name in ("radio", "selectbox"):
        assign(name, lambda label, choices, index, **kw: choices[index])
    plotly = ModuleType("plotly")
    plotly.graph_objects = Mock()
    monkeypatch.setitem(sys.modules, "plotly", plotly)
    monkeypatch.setitem(sys.modules, "plotly.graph_objects", plotly.graph_objects)
    monkeypatch.setattr(data, "fetch_index_history", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(data, "fetch_fear_greed", lambda: None)
    monkeypatch.setattr(data, "fetch_latest_price", lambda ticker: None)
    monkeypatch.setattr(data, "fetch_multi_close", lambda *a, **kw: pd.DataFrame())
    namespace = runpy.run_path("dashboard.py")
    calls["error"].assert_not_called()
    assert any("섹터 · 종목 트래커" in str(c) for c in calls["markdown"].call_args_list)
    for mock in calls.values():
        mock.reset_mock()
    return SimpleNamespace(**{k: v for k, v in namespace.items() if not k.startswith("_")})


def history(days, prices, ma):
    return pd.DataFrame({"Close": prices, "MA200": ma}, index=pd.DatetimeIndex(days, name="Date"))


def test_missing_prior_and_ma_and_single_tracker_request(monkeypatch, screen):
    get = Mock(return_value=history(["2000-01-03", "2000-01-05"], [10, 11], [8, None]))
    monkeypatch.setattr(data, "fetch_index_history", get)
    monkeypatch.setattr(data, "fetch_latest_price", lambda t: pytest.fail("트래커가 같은 종가를 두 번 요청했습니다."))
    screen.render_picker_chart({"주식": "A"})
    get.assert_called_once_with("A", period="2y")
    assert st.metric.call_args.kwargs["delta"] is None
    assert "2000-01-05" in str(st.caption.call_args_list) and "아직" in str(st.caption.call_args_list)
    assert "200일선 대비" not in str(st.markdown.call_args_list)
    screen.index_card("지수", "A")
    screen.vol_card("VIX", "^VIX", config.VIX_LEVELS, risk_interpreter.interpret_vix)
    assert all(c.kwargs["delta"] is None for c in st.metric.call_args_list)


def test_one_index_failure_keeps_siblings(monkeypatch, screen):
    get = Mock(side_effect=[RuntimeError("가짜 오류")] + [
        history(["2024-07-03", "2024-07-05"], [10, 11], [None, 10])] * 2)
    monkeypatch.setattr(data, "fetch_index_history", get)
    screen.render_section_indices()
    assert st.error.call_count == 1 and st.metric.call_count == 2
    assert st.metric.call_args.kwargs["delta"] == "+10.00%"


def test_distinct_fed_dates_and_single_fred_row(monkeypatch, screen):
    def rate(day, value):
        return pd.DataFrame({"date": [pd.Timestamp(day)], "value": [value]})
    m = {"fed_upper": rate("2025-01-03", 4.5), "fed_lower": rate("2025-01-02", 4.25),
         "fed_funds": rate("2025-01-01", 4.33)}
    screen.fed_target_metric(m, "")
    assert "EFFR" in st.metric.call_args.args[0]
    m["fed_lower"] = rate("2025-01-03", 4.25)
    screen.fed_target_metric(m, "")
    assert "2025-01-03" in str(st.caption.call_args) and "2025-01-01" in str(st.caption.call_args)
    monkeypatch.setattr(data, "fetch_fred_series", lambda *args: m["fed_funds"])
    screen.render_section_bonds()
    assert all(c.kwargs["delta"] is None for c in st.metric.call_args_list[-8:-6])


def test_missing_month_compares_with_last_known(monkeypatch, screen):
    metric, caption = Mock(), Mock()
    monkeypatch.setattr(st, "metric", metric)
    monkeypatch.setattr(st, "caption", caption)
    df = pd.DataFrame({"date": pd.to_datetime(["2026-08-01", "2026-09-01", "2026-11-01"]), "value": [3.5, 3.74, 3.68]})
    kw = dict(delta_scale=1, delta_unit="%p", note="전월 대비 상승률 변화")
    screen.macro_metric("CPI", df, "%", "key", monthly=True, **kw)
    assert metric.call_args.kwargs["delta"] == "-0.06%p" and "2026-09 값과 비교" in caption.call_args.args[0]
    screen.macro_metric("CPI", df, "%", "key", **kw)
    assert metric.call_args.kwargs["delta"] is None
    whole = pd.DataFrame({"date": pd.to_datetime(["2026-10-01", "2026-11-01"]), "value": [3.7, 3.68]})
    screen.macro_metric("CPI", whole, "%", "key", monthly=True, **kw)
    assert metric.call_args.kwargs["delta"] == "-0.02%p" and "전월 대비" in caption.call_args.args[0]


def test_cnn_unknown_and_component_time(monkeypatch, screen):
    key = next(iter(config.FEAR_GREED_COMPONENTS))
    monkeypatch.setattr(data, "fetch_fear_greed", lambda: {
        "score": 45, "rating": "neutral", "components": {
            key: {"score": 55, "rating": "greed", "timestamp": "2024-01-01T23:00:00Z"}}})
    screen.render_section_fear_greed()
    assert "확인할 수 없습니다" in str(st.caption.call_args_list)
    assert "2024-01-02 08:00 KST" in str(st.caption.call_args_list)
    assert "구성 지표 1개" in str(st.markdown.call_args_list)


def test_sector_rank_excludes_nan_and_equal_ma(monkeypatch, screen):
    table = pd.DataFrame({"섹터": ["가", "나", "다"], "1일": [1, 2, None], "1주": [1, 2, None],
                          "1개월": [2, -1, None], "3개월": [0, 0, None], "200일선 대비": [1, 0, None]})
    table.attrs.update(as_of="2020-02-03", lagging=["라(2020-01-31)"])
    monkeypatch.setattr(data, "sector_returns", lambda periods: table)
    screen.render_section_sectors()
    assert [c.args[1] for c in st.metric.call_args_list] == ["1 / 2", "가", "나"]
    assert "제외한 섹터" in str(st.caption.call_args_list)


def test_delayed_data_short_retry_and_session_change(monkeypatch):
    session = [date(2024, 7, 5)]
    now = [600.]
    monkeypatch.setattr(data, "latest_session", lambda: session[0])
    monkeypatch.setattr(data.time, "time", lambda: now[0])
    get = Mock(side_effect=[history(["2024-07-03"], [100], [None]),
                            history(["2024-07-05"], [105], [None]),
                            history(["2024-07-08"], [110], [None])])
    monkeypatch.setattr(data, "_fetch_history_with_retry", get)
    for _ in range(2):
        assert data.fetch_index_history("X")["Close"].iloc[-1] == 100
    now[0] += 120
    for _ in range(2):
        assert data.fetch_index_history("X")["Close"].iloc[-1] == 105
    session[0] = date(2024, 7, 8)
    assert data.fetch_index_history("X")["Close"].iloc[-1] == 110
    assert get.call_count == 3


def test_price_and_curve_show_the_compared_dates(monkeypatch, screen):
    monkeypatch.setattr(data, "fetch_latest_price", lambda t: {
        "price": 1326.0, "change_pct": 2.0, "as_of": "2024-06-05", "compared_to": "2024-06-03"})
    screen.commodity_metric("원/달러", "KRW=X")
    assert "2024-06-03 값과 비교" in str(st.caption.call_args_list)
    def frame(days, values):
        return pd.DataFrame({"date": pd.to_datetime(days), "value": values})
    m = {k: pd.DataFrame() for k in ("fed_funds", "fed_upper", "fed_lower", "sahm")}
    m.update(t10y2y=frame(["2024-06-07", "2024-06-10"], [1, -1]), t10y3m=frame(["2024-06-07"], [2]))
    monkeypatch.setattr(data, "fetch_macro", lambda key: m)
    monkeypatch.setattr(data, "fetch_fred_series", lambda *a, **kw: pd.DataFrame())
    screen.render_section_risk()
    assert "기준일: 2024-06-07" in str(st.caption.call_args_list)
    assert "2024-06-10" not in str(st.caption.call_args_list)
