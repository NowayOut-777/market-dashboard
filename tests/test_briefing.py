from datetime import date
import json
from unittest.mock import Mock

import pandas as pd
import pytest

import ai_briefing as brief
import config
import data_fetch as data
import gemini_client


def row(value, day="2024-07-05"):
    return pd.DataFrame({"value": [value], "date": [pd.Timestamp(day)]})


def test_snapshot_dates_no_false_comparisons(monkeypatch):
    prices = pd.DataFrame({"Close": [0, 20], "MA200": [19, None]},
                          index=pd.to_datetime(["2024-07-02", "2024-07-05"]))
    monkeypatch.setattr(data, "fetch_index_history", lambda *a, **kw: prices)
    monkeypatch.setattr(data, "latest_session", lambda: date(2024, 7, 8))
    monkeypatch.setattr(data, "fetch_latest_price", lambda t: {"price": 9, "change_pct": -1, "as_of": "2024-07-01"})
    monkeypatch.setattr(data, "fetch_fred_series", lambda sid, key: row(4))
    macro = {k: row(0.2) for k in ("fed_funds", "fed_upper", "unemployment", "t10y2y", "sahm")}
    macro.update(t10y3m=row(-0.1, "2024-07-03"), fed_lower=row(0.1, "2024-07-02"), cpi=pd.DataFrame())
    macro["sahm"].attrs["calculated"] = True
    monkeypatch.setattr(data, "fetch_macro", lambda key: macro)
    key = next(iter(config.FEAR_GREED_COMPONENTS))
    monkeypatch.setattr(data, "fetch_fear_greed", lambda: {"score": 45, "rating": "neutral",
                        "timestamp": "2024-07-03T12:00:00Z", "components": {key: {"score": 25}}})
    sectors = pd.DataFrame({"섹터": ["가", "나", "다"], "티커": ["A", "B", "C"],
                            "1개월": [None, 5, -3], "200일선 대비": [0, 1, None]})
    sectors.attrs.update(as_of="2024-07-03", lagging=["라"])
    monkeypatch.setattr(data, "sector_returns", lambda periods: sectors)
    snap = brief.build_snapshot()
    idx = snap["3대 지수"]["S&P 500"]
    assert "주의" in idx and "200일선대비_%" not in idx and "전일대비_%" not in idx
    assert snap["변동성 지수"]["VIX"]["기준일"] == "2024-07-05"
    assert "전일대비" not in snap["변동성 지수"]["VIX"]
    assert snap["원자재·달러·환율"]["WTI"]["기준일"] == "2024-07-01"
    assert "연준 기준금리 목표 범위(%)" not in snap["경기·금리곡선"]
    assert "실업률로 계산" in str(snap["경기·금리곡선"])
    assert snap["대시보드 규칙 판단"]["장단기 금리차"] == "판단 보류"
    assert snap["대시보드 규칙 판단"]["종합(금리+신용)"] == "판단 보류"
    sector = next(v for k, v in snap.items() if k.startswith("섹터("))
    assert sector["200일선 위 섹터 수"] == "1/2" and sector["기준일"] == "2024-07-03"
    assert sector["데이터 누락 섹터"] == ["라"]
    assert "nan%" not in json.dumps(snap, ensure_ascii=False, allow_nan=False)
    assert "2024-07-03T12:00:00Z" in str(snap)


def test_watch_point_equalities():
    snap = {"3대 지수": {"지수": {"200일선대비_%": 0}},
            "변동성 지수": {"VIX": {"현재": 40}, "MOVE": {"현재": 140}}}
    m = {k: pd.DataFrame() for k in ("sahm", "t10y2y", "t10y3m")}
    y = pd.DataFrame({"value": [4] * 5 + [4.30]})
    result = " ".join(brief._watch_points(snap, y, row(7), m, limit=10))
    assert "초과" not in result and "200일선 아래" not in result
    assert "30bp 이상" in result and "140 이상" in result


@pytest.fixture
def fake_clock(monkeypatch):
    now = [1000.]
    monkeypatch.setattr(brief.time, "time", lambda: now[0])
    monkeypatch.setattr(brief, "_last", {"at": 0., "text": ""})
    monkeypatch.setattr(brief, "_fail", {"until": 0., "msg": "", "transient": True})
    monkeypatch.setattr(data, "latest_session", lambda: date(2024, 7, 5))
    monkeypatch.setattr(brief, "build_snapshot", lambda: {"3대 지수": {"A": {"기준일": "2024-07-05"}}})
    brief._cached_briefing.clear()
    return now


def test_cached_time_and_stale_snapshot(monkeypatch, fake_clock):
    generate = Mock(return_value="가짜 요약")
    monkeypatch.setattr(gemini_client, "generate", generate)
    assert brief.get_briefing("")["at"] == 1000
    fake_clock[0] += 901
    assert brief.get_briefing("")["at"] == 1000
    monkeypatch.setattr(data, "latest_session", lambda: date(2024, 7, 8))
    assert brief.get_briefing("")["stale"]
    fake_clock[0] += brief.STALE_MAX
    with pytest.raises(gemini_client.GeminiError):
        brief.get_briefing("")
    assert generate.call_count == 1


def test_empty_summary_not_cached(monkeypatch, fake_clock):
    generate = Mock(side_effect=[" ", "복구"])
    monkeypatch.setattr(gemini_client, "generate", generate)
    for _ in range(2):
        with pytest.raises(gemini_client.GeminiError):
            brief.get_briefing("")
    assert generate.call_count == 1
    fake_clock[0] += brief.FAIL_BACKOFF
    assert brief.get_briefing("")["text"] == "복구"
    assert generate.call_count == 2


def test_watch_point_keeps_the_sign_after_rounding():
    snap = {"3대 지수": {"지수": {"200일선대비_%": round((9999.8 / 10000 - 1) * 100, 2)}}}
    m = {k: pd.DataFrame() for k in ("sahm", "t10y2y", "t10y3m")}
    result = " ".join(brief._watch_points(snap, pd.DataFrame(), pd.DataFrame(), m))
    assert "200일선 아래" in result and "회복" in result
