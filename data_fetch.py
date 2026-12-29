import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd
import requests
import streamlit as st
import yfinance as yf

import config
from market_dates import daily_values, latest_session, open_session, previous_session

CACHE_TTL = 3600
# 실패는 캐시하지 않는다. 대신 아래 시간 동안만 재시도를 보류해 요청 폭주를 막는다.
FAIL_RETRY_AFTER = 120

CNN_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CNN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

FRED_URL = "https://api.stlouisfed.org/fred/series/observations"

FALLBACK_TICKERS = {
    "^GSPC": "SPY",
    "^NDX": "QQQ",
    "^DJI": "DIA",
}


class FetchError(Exception):
    """캐시 내부에서 발생시켜 실패 결과가 1시간 캐시되는 것을 막는다."""


_fail_memo: dict = {}


def _failed_recently(key) -> bool:
    then = _fail_memo.get(key)
    return then is not None and time.time() - then < FAIL_RETRY_AFTER


def _mark_failed(key) -> None:
    now = time.time()
    # 거래일이 바뀌면 이전 키는 다시 조회되지 않는다. 만료된 부분 자료도 함께 비운다.
    for old, then in _fail_memo.copy().items():
        if old != key and now - then >= FAIL_RETRY_AFTER:
            _fail_memo.pop(old, None)
            _partial_memo.pop(old, None)
    _fail_memo[key] = now


def _fetch_history_with_retry(ticker: str, period: str, retries: int = 3) -> pd.DataFrame:
    for i in range(retries):
        try:
            df = yf.Ticker(ticker).history(period=period, auto_adjust=False)
            if not df.empty:
                return df
        except Exception:
            pass
        if i < retries - 1:
            time.sleep(0.4 * (i + 1))
    return pd.DataFrame()


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cached_index_history(ticker: str, period: str, session):
    df = _fetch_history_with_retry(ticker, period)
    if df.empty or "Close" not in df:
        raise FetchError(ticker)
    # 장이 열려 있으면 오늘의 장중 값도 마지막 줄로 보여 준다. 200일선은 끝난 거래일만으로 계산한다.
    df = daily_values(df["Close"], session=open_session() or session).to_frame("Close")
    if df.empty:
        raise FetchError(ticker)
    done = df["Close"][[d.date() <= session for d in df.index]]
    df["MA200"] = done.rolling(window=config.MA_WINDOW).mean().reindex(df.index)
    if 0 < len(done) < len(df):
        df.loc[df.index[-1], "MA200"] = df["MA200"].iloc[len(done) - 1]
    if df.index[-1].date() < session:
        df.attrs["source_ticker"] = ticker
        raise PartialFetch(df, [ticker])
    return df, ticker


def fetch_index_history(ticker: str, period: str = "2y") -> pd.DataFrame:
    # 대체 ETF의 성공을 지수 자체의 성공으로 1시간 저장하지 않는다.
    session = latest_session()
    for symbol in (ticker, FALLBACK_TICKERS.get(ticker)):
        key = ("hist", symbol, period, session)
        if not symbol:
            break
        if _failed_recently(key):
            partial = _partial_memo.get(key)
            if partial is not None:
                return partial
            continue
        try:
            df, source = _cached_index_history(symbol, period, session)
            _partial_memo.pop(key, None)
            df.attrs["source_ticker"] = source
            return df
        except PartialFetch as e:
            _partial_memo[key] = e.partial
            _mark_failed(key)
            return e.partial
        except Exception:
            _partial_memo.pop(key, None)
            _mark_failed(key)
    return pd.DataFrame()


def previous_close(closes):
    """직전 거래일이 빠졌으면 여러 날의 변화를 하루 변화로 표시하지 않는다."""
    if len(closes) < 2 or closes.index[-2].date() != previous_session(closes.index[-1].date()):
        return None
    prev = float(closes.iloc[-2])
    return prev if prev > 0 else None


def latest_ma(df):
    if df.empty or "MA200" not in df:
        return None
    value = df["MA200"].iloc[-1]
    return float(value) if pd.notna(value) and 0 < value < float("inf") else None


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cached_latest_price(ticker: str) -> dict:
    df = _fetch_history_with_retry(ticker, "5d")
    if "Close" not in df:
        raise FetchError(ticker)
    closes = daily_values(df["Close"], us_stock=ticker not in config.COMMODITIES_FX.values(),
                          positive=not ticker.endswith("=F"))
    if len(closes) < 2 or closes.iloc[-2] <= 0:
        raise FetchError(ticker)
    last = closes.iloc[-1]
    prev = closes.iloc[-2]
    result = {
        "price": float(last),
        "prev_close": float(prev),
        "change_pct": float((last / prev - 1) * 100),
        "as_of": closes.index[-1].strftime("%Y-%m-%d"),
        "source_ticker": ticker,
    }
    # 직전 거래일 값이 비면 어느 날과 견줬는지 남긴다.
    if closes.index[-2].date() < previous_session(closes.index[-1].date()):
        result["compared_to"] = closes.index[-2].strftime("%Y-%m-%d")
    return result


def fetch_latest_price(ticker: str) -> Optional[dict]:
    for symbol in (ticker, FALLBACK_TICKERS.get(ticker)):
        key = ("price", symbol)
        if not symbol or _failed_recently(key):
            continue
        try:
            return _cached_latest_price(symbol)
        except Exception:
            _mark_failed(key)
    return None


def fear_greed_rating(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not 0 <= value <= 100:
        return None
    for upper, rating in ((25, "extreme fear"), (45, "fear"), (55, "neutral"), (75, "greed")):
        if value < upper:
            return rating
    return "extreme greed"


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cached_fear_greed() -> dict:
    last_err = "응답 없음"
    for attempt in range(3):
        try:
            r = requests.get(CNN_URL, headers=CNN_HEADERS, timeout=(3.05, 10))
            r.raise_for_status()
            data = r.json()
            fg = data.get("fear_and_greed") if isinstance(data, dict) else None
            if not isinstance(fg, dict) or not fear_greed_rating(fg.get("score")):
                raise ValueError("CNN 응답 형식 불완전")
            components = {}
            for comp_key in config.FEAR_GREED_COMPONENTS:
                comp = data.get(comp_key)
                if isinstance(comp, dict) and fear_greed_rating(comp.get("score")):
                    components[comp_key] = {
                        "score": float(comp["score"]),
                        "rating": fear_greed_rating(comp["score"]),
                        "timestamp": comp.get("timestamp"),
                    }
            return {
                "components": components,
                "score": float(fg["score"]),
                "rating": fear_greed_rating(fg["score"]),
                **{k: float(fg[k]) if fear_greed_rating(fg.get(k)) else None
                   for k in ("previous_close", "previous_1_week", "previous_1_month", "previous_1_year")},
                "timestamp": fg.get("timestamp"),
            }
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    raise FetchError(last_err)


def fetch_fear_greed() -> Optional[dict]:
    key = ("fear_greed",)
    if _failed_recently(key):
        return {"error": "일시적 조회 실패 — 잠시 후 자동 재시도됩니다"}
    try:
        return _cached_fear_greed()
    except Exception as e:
        _mark_failed(key)
        return {"error": str(e)}


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cached_fred_series(series_id: str, api_key: str, days: int) -> pd.DataFrame:
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": days,
    }
    obs = []
    last_err = ""
    for attempt in range(3):
        try:
            r = requests.get(FRED_URL, params=params, timeout=(3.05, 10))
            r.raise_for_status()
            obs = r.json().get("observations", [])
            if obs:
                break
        except Exception as e:
            last_err = str(e)
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    if not obs:
        raise FetchError(last_err or "관측치 없음")
    df = pd.DataFrame(obs)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["value"] = pd.to_numeric(df["value"], errors="coerce").replace([float("inf"), -float("inf")], None)
    df = df.dropna(subset=["date", "value"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    df["value"] = df["value"].astype(float)
    if df.empty:
        raise FetchError("숫자 관측치 없음")
    return df[["date", "value"]]


def fetch_fred_series(series_id: str, api_key: str, days: int = 120) -> pd.DataFrame:
    if not api_key:
        return pd.DataFrame()
    key = ("fred", series_id, days)
    if _failed_recently(key):
        return pd.DataFrame()
    try:
        return _cached_fred_series(series_id, api_key, days)
    except Exception:
        _mark_failed(key)
        return pd.DataFrame()


class PartialFetch(FetchError):
    """일부 티커만 받아진 결과 — 캐시하지 않고 잠시만 보여준 뒤 다시 시도한다."""

    def __init__(self, partial: pd.DataFrame, missing: list):
        super().__init__(f"누락: {', '.join(missing)}")
        self.partial = partial
        self.missing = missing


def _adjusted(df: pd.DataFrame) -> pd.DataFrame:
    # 배당락일마다 가짜 하락이 생기지 않게 수익률은 배당 조정 종가로 계산한다
    col = "Adj Close" if "Adj Close" in df else "Close"
    out = df[col] if col in df else pd.DataFrame()
    return out


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cached_multi_close(tickers: tuple, period: str, session) -> pd.DataFrame:
    closes = pd.DataFrame()
    try:
        # yf.download 한 번으로 묶어 부른다 (내부적으로는 티커별로 순차 요청)
        df = yf.download(list(tickers), period=period, auto_adjust=False,
                         progress=False, threads=False)
        closes = _adjusted(df)
        if isinstance(closes, pd.Series):
            closes = closes.to_frame(tickers[0])
    except Exception:
        closes = pd.DataFrame()

    # yf.download는 일부 티커가 실패해도 예외 없이 빈 열만 남긴다 — 빠진 티커는 개별로 다시 받는다
    until = open_session() or session
    series_by_ticker = {}
    for t in tickers:
        try:
            series = daily_values(closes[t], session=until) if t in closes else pd.Series(dtype=float)
            if series.empty:
                one = _adjusted(_fetch_history_with_retry(t, period))
                if not isinstance(one, pd.Series):
                    continue
                series = daily_values(one, session=until)
            if not series.empty:
                series_by_ticker[t] = series
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    closes = pd.DataFrame(series_by_ticker).sort_index()
    missing = [t for t in tickers if t not in closes or not closes[t].notna().any()]
    if closes.empty:
        raise FetchError("일괄 조회 결과 없음")
    missing.extend(t for t, s in series_by_ticker.items() if s.index[-1].date() < session)
    if missing:
        raise PartialFetch(closes, missing)
    return closes


_partial_memo: dict = {}


def fetch_multi_close(tickers: tuple, period: str = "1y") -> pd.DataFrame:
    """여러 티커의 종가(배당 조정)를 열(column)=티커 형태로 돌려준다. 실패하면 빈 DataFrame.
    일부만 받아졌으면 그 부분을 돌려주되 캐시하지 않아 2분 뒤 다시 시도한다."""
    session = latest_session()
    key = ("multi", tickers, period, session)
    if _failed_recently(key):
        return _partial_memo.get(key, pd.DataFrame())
    try:
        result = _cached_multi_close(tickers, period, session)
        _partial_memo.pop(key, None)
        return result
    except PartialFetch as e:
        _mark_failed(key)
        _partial_memo[key] = e.partial
        return e.partial
    except Exception:
        _mark_failed(key)
        _partial_memo.pop(key, None)
        return pd.DataFrame()


def now_kst_str() -> str:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Seoul")
    except Exception:
        tz = timezone(timedelta(hours=9))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M KST")


def fetch_macro(fred_key: str) -> dict:
    """경기·금리 곡선 지표. 대시보드와 AI 브리핑이 같은 캐시를 공유한다.

    FRED 8개 계열을 순서대로 받으면 콜드 스타트가 수십 초로 늘어나 병렬로 받는다.
    """
    fs = config.FRED_SERIES
    # 금리차는 '최근 1년 내 역전 여부'까지 보려고 길게 받는다
    plan = {
        "t10y2y": (fs["t10y2y"], 400),
        "t10y3m": (fs["t10y3m"], 400),
        "fed_funds": (fs["fed_funds"], 120),
        "fed_upper": (fs["fed_target_upper"], 120),
        "fed_lower": (fs["fed_target_lower"], 120),
        "cpi": (fs["cpi"], 30),
        "unemployment": (fs["unemployment"], 30),
        "sahm": (fs["sahm"], 30),
    }
    try:
        from concurrent.futures import ThreadPoolExecutor
        from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
        ctx = get_script_run_ctx()

        def run(item):
            name, (sid, days) = item
            if ctx is not None:
                add_script_run_ctx(threading.current_thread(), ctx)
            return name, fetch_fred_series(sid, fred_key, days=days)

        with ThreadPoolExecutor(max_workers=4) as pool:
            result = dict(pool.map(run, plan.items()))
    except Exception:
        result = {name: fetch_fred_series(sid, fred_key, days=days) for name, (sid, days) in plan.items()}
    # 공표된 실시간 지표가 우선이다. 지연 시 수정된 실업률로 계산한 값은 따로 표시한다.
    official = result["sahm"]
    computed = sahm_rule(result["unemployment"])
    if not computed.empty and (official.empty or computed.index[-1] > official["date"].iloc[-1]):
        result["sahm"] = computed.rename("value").rename_axis("date").reset_index()
        result["sahm"].attrs["calculated"] = True
    return result


def _monthly(df):
    if df.empty:
        return pd.Series(dtype=float)
    s = daily_values(df.set_index("date")["value"], us_stock=False, positive=False)
    if s.empty:
        return s
    s.index = s.index.to_period("M").to_timestamp()
    return s[~s.index.duplicated(keep="last")]


def sahm_rule(unemployment):
    """이번 달 3개월 평균에서 직전 12개월의 3개월 평균 최저치를 뺀다."""
    s = _monthly(unemployment)
    if s.empty:
        return s
    avg = s.where(s >= 0).asfreq("MS").rolling(3).mean()
    return (avg - avg.shift(1).rolling(12).min()).round(10).dropna()


def cpi_yoy(cpi_df: pd.DataFrame) -> pd.Series:
    """월별 CPI 지수 → 전년 동월 대비 상승률(%) 시계열.

    발표가 빠진 달(예: 2025년 10월 셧다운)이 있어도 12개월 전과 비교하도록 날짜로 맞춘다.
    행 기준으로 12칸 밀면 빠진 달 이후로는 13개월 전과 비교하게 된다.
    """
    s = _monthly(cpi_df)
    if s.empty:
        return s
    s = s.where(s > 0)
    return ((s / s.shift(12, freq="MS") - 1) * 100).dropna()


def value_months_ago(series: pd.Series, dates: pd.Series, months: int = 1):
    """날짜 기준으로 N개월 전(또는 그 직전) 값. 없으면 None."""
    s = daily_values(pd.Series(series.to_numpy(), index=dates), us_stock=False, positive=False)
    if s.empty:
        return None
    target = s.index[-1] - pd.DateOffset(months=months)
    if target < s.index[0]:
        return None
    prior = s.loc[:target]
    if prior.empty or target - prior.index[-1] > pd.Timedelta(days=7):
        return None
    return float(prior.iloc[-1])


def same_date(a, b):
    return not a.empty and not b.empty and a["date"].iloc[-1] == b["date"].iloc[-1]


def sector_returns(periods) -> pd.DataFrame:
    """섹터 ETF별 기간 수익률(%)과 200일선 대비(%). periods = ((라벨, 거래일 수), ...)
    받지 못한 섹터는 결과의 attrs["missing"]에 이름으로 남긴다."""
    tickers = tuple(config.SECTOR_ETFS.values())
    names = {t: n for n, t in config.SECTOR_ETFS.items()}
    closes = fetch_multi_close(tickers, period="1y")
    if closes.empty:
        return pd.DataFrame()
    # 비교일은 모든 섹터에 공통이다. 한 종목의 빈칸을 휴장일로 세지 않는다.
    sessions = [closes.index.max().date()]
    for _ in range(max(n for _, n in periods)):
        sessions.append(previous_session(sessions[-1]))
    rows = []
    last_dates = {}
    session = latest_session()
    for t in tickers:
        if closes.empty or t not in closes:
            continue
        s = closes[t].dropna()
        if s.empty:
            continue
        last_dates[names[t]] = s.index[-1]
        if s.index[-1].date() != sessions[0]:
            continue
        row = {"섹터": names[t], "티커": t}
        for label, n in periods:
            prev = s.get(pd.Timestamp(sessions[n]))
            row[label] = (float(s.iloc[-1]) / prev - 1) * 100 if pd.notna(prev) and prev > 0 else float("nan")
        # 200일선은 트래커처럼 마감한 날만으로 낸다.
        done = s[[d.date() <= session for d in s.index]]
        if len(done) >= config.MA_WINDOW:
            ma = float(done.rolling(config.MA_WINDOW).mean().iloc[-1])
            if ma > 0:
                row["200일선 대비"] = (float(s.iloc[-1]) / ma - 1) * 100
        rows.append(row)
    out = pd.DataFrame(rows)
    out.attrs["missing"] = [names[t] for t in tickers if names[t] not in last_dates]
    if last_dates:
        latest = max(last_dates.values())
        out.attrs["as_of"] = latest.strftime("%Y-%m-%d")
        out.attrs["lagging"] = [f"{n}({d:%Y-%m-%d})" for n, d in last_dates.items() if d < latest]
    return out


_refresh = {"ts": 0.0}
_refresh_lock = threading.Lock()


def try_global_refresh(cooldown: float) -> bool:
    """모든 방문자를 통틀어 cooldown초에 한 번만 전체 캐시 초기화를 허용한다."""
    with _refresh_lock:
        now = time.time()
        if now - _refresh["ts"] < cooldown:
            return False
        _refresh["ts"] = now
        return True
