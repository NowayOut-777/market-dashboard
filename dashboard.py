import hmac
import html
import importlib
import os
import re
import sys
import threading
import time
import traceback

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

st.set_page_config(
    page_title="시장 대시보드",
    page_icon="📊",
    layout="wide",
)


def _log_error(label: str) -> None:
    # 트레이스백은 서버 로그(Manage app → Logs)에만 남기고 화면에는 노출하지 않는다.
    print(f"[dashboard] {label}:\n{traceback.format_exc()}", flush=True)


# 의존 순서 — 앞 모듈이 바뀌면 뒤 모듈도 다시 불러온다
LOCAL_MODULES = ("config", "gemini_client", "market_dates", "data_fetch", "risk_interpreter", "ai_briefing")


@st.cache_resource
def _reload_lock() -> threading.Lock:
    return threading.Lock()


def _reload_changed_local_modules() -> None:
    """Streamlit Cloud는 git push 뒤 이 메인 스크립트만 새로 읽고, import해 둔 로컬 모듈은 옛 버전을
    메모리에 그대로 쓴다. 그러면 새 화면 코드가 옛 모듈에 없는 함수를 불러 섹션이 깨지므로,
    파일이 바뀐 모듈을 다시 불러와 버전이 섞이지 않게 한다."""
    with _reload_lock():
        stale = False
        for name in LOCAL_MODULES:
            mod = sys.modules.get(name)
            path = getattr(mod, "__file__", None) if mod else None
            if not path:
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if stale or getattr(mod, "_loaded_mtime", None) != mtime:
                importlib.reload(mod)
                mod._loaded_mtime = mtime
                stale = True


try:
    _reload_changed_local_modules()
    import ai_briefing
    import config
    import data_fetch as dfetch
    import gemini_client
    import risk_interpreter as risk
    for _name in LOCAL_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is not None and not hasattr(_mod, "_loaded_mtime"):
            _mod._loaded_mtime = os.path.getmtime(_mod.__file__)
except Exception:
    _log_error("모듈 import 실패")
    st.error("⚠️ 앱 초기화 중 오류가 발생했습니다. 잠시 후 새로고침해 주세요.")
    st.stop()


if "dark_mode" not in st.session_state:
    st.session_state.dark_mode = False


def _is_streamlit_control_flow(e: BaseException) -> bool:
    # st.rerun()/st.stop()은 streamlit 내부 예외로 동작한다 — 삼키면 안 된다.
    return type(e).__name__ in ("RerunException", "StopException")


def _safe_section(label: str, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        if _is_streamlit_control_flow(e):
            raise
        _log_error(f"'{label}' 섹션 오류")
        st.error(f"⚠️ '{label}' 섹션을 불러오지 못했습니다. 잠시 후 새로고침해 주세요.")
        return None


PLOT_CONFIG = {"displayModeBar": False}

RATING_KOR = {
    "extreme fear": "극단적 공포",
    "fear": "공포",
    "neutral": "중립",
    "greed": "탐욕",
    "extreme greed": "극단적 탐욕",
}

LEVEL_LABEL_KOR = {"safe": "안정", "warning": "경계", "danger": "위험"}


LIGHT_VARS = """
    --bg: #f6f7f9;
    --surface: #ffffff;
    --surface-2: #f3f5f8;
    --border: #e5e8ee;
    --border-strong: #cdd2dc;
    --ink-1: #0e131c;
    --ink-2: #2b3140;
    --ink-3: #6b7280;
    --ink-4: #9aa0ad;
    --brand-500: #276EF1;
    --brand-600: #1a59d8;
    --brand-50:  #eaf1fe;
    --accent-500: #e8744f;
    --success: #1a8d4a;
    --warning: #d97706;
    --danger:  #d12d3a;
    --shadow-1: 0 1px 0 rgba(14,19,28,0.03), 0 1px 3px rgba(14,19,28,0.05);
    --shadow-2: 0 8px 24px rgba(14,19,28,0.08);
    --grid: #e5e8ee;
    --line: #276EF1;
    --line-muted: #9aa0ad;
"""

DARK_VARS = """
    --bg: #0d1117;
    --surface: #161b22;
    --surface-2: #1f2630;
    --border: #2b3140;
    --border-strong: #3a4150;
    --ink-1: #f3f5f8;
    --ink-2: #cdd2dc;
    --ink-3: #9aa0ad;
    --ink-4: #6b7280;
    --brand-500: #4d83f4;
    --brand-600: #7ba2f7;
    --brand-50:  rgba(77,131,244,0.16);
    --accent-500: #f4a382;
    --success: #4ade80;
    --warning: #fbbf24;
    --danger:  #f87171;
    --shadow-1: 0 1px 0 rgba(0,0,0,0.4), 0 1px 3px rgba(0,0,0,0.3);
    --shadow-2: 0 8px 24px rgba(0,0,0,0.5);
    --grid: #2b3140;
    --line: #7ba2f7;
    --line-muted: #6b7280;
"""

DARK_EXTRA_CSS = """
[data-testid="stAlert"] {
    background: var(--surface-2) !important;
    border: 1px solid var(--border) !important;
    border-radius: 10px;
}
[data-testid="stAlert"] p, [data-testid="stAlert"] div, [data-testid="stAlert"] span {
    color: var(--ink-1) !important;
}
[data-testid="stHeader"] svg, [data-testid="stToolbar"] svg,
[data-testid="stHeader"] button, [data-testid="stToolbar"] button {
    color: var(--ink-3) !important;
    fill: var(--ink-3) !important;
}
"""


def render_theme_css():
    is_dark = st.session_state.dark_mode
    vars_block = DARK_VARS if is_dark else LIGHT_VARS
    extra = DARK_EXTRA_CSS if is_dark else ""
    css = (
        "<style>"
        "@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable.css');"
        "@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600&display=swap');"
        ":root {" + vars_block + "}"
        """
        html, body, .stApp, [data-testid="stAppViewContainer"], .stMarkdown, .stMarkdown p,
        [data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stSidebar"],
        button, input, select, textarea, label {
            font-family: 'Pretendard Variable', Pretendard, Inter, -apple-system, BlinkMacSystemFont,
                         system-ui, 'Segoe UI', 'Apple SD Gothic Neo', 'Malgun Gothic', sans-serif !important;
            letter-spacing: -0.01em;
            font-feature-settings: 'ss01', 'cv11', 'tnum';
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
        }
        .stApp { background: var(--bg) !important; color: var(--ink-2); }
        [data-testid="stAppViewContainer"] { background: var(--bg); }
        [data-testid="stHeader"] { background: transparent; }
        .block-container { padding-top: 2rem; padding-bottom: 4rem; max-width: 1400px; }

        h1, h2, h3, h4, h5 {
            color: var(--ink-1) !important;
            font-weight: 700 !important;
            letter-spacing: -0.022em !important;
        }
        h1 { font-size: 1.85rem !important; }
        h2 { font-size: 1.32rem !important; }
        h3 { font-size: 1.08rem !important; }
        p, span, div, li { color: var(--ink-2); }

        [data-testid="stMetric"] {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 16px 18px;
            box-shadow: var(--shadow-1);
        }
        [data-testid="stMetricValue"] {
            font-family: 'JetBrains Mono', ui-monospace, monospace !important;
            font-size: 1.4rem !important;
            font-variant-numeric: tabular-nums;
            color: var(--ink-1) !important;
            font-weight: 600 !important;
        }
        [data-testid="stMetricLabel"] p {
            color: var(--ink-3) !important;
            font-size: 13px !important;
            font-weight: 500 !important;
        }
        [data-testid="stMetricDelta"] {
            font-family: 'JetBrains Mono', ui-monospace, monospace !important;
            font-size: 13px !important;
        }

        [data-testid="stCaptionContainer"] p, .stCaption, small {
            color: var(--ink-3) !important;
        }

        .stMarkdown code, .stMarkdown p code, .stMarkdown li code,
        [data-testid="stMarkdownContainer"] code {
            background: var(--brand-50) !important;
            color: var(--brand-500) !important;
            border: none !important;
            border-radius: 6px !important;
            padding: 2px 8px !important;
            font-family: 'JetBrains Mono', ui-monospace, monospace !important;
            font-size: 0.95em !important;
            font-weight: 600 !important;
            font-variant-numeric: tabular-nums;
        }

        .stButton > button {
            background: var(--brand-500);
            color: #ffffff !important;
            border: 1px solid var(--brand-500);
            border-radius: 10px;
            font-weight: 500;
            box-shadow: var(--shadow-1);
            transition: background 0.15s ease;
        }
        .stButton > button * { color: #ffffff !important; }  /* 안쪽 글자까지 희게 — 파란 단추에 검은 글씨로 나오던 것 */
        .stButton > button:hover {
            background: var(--brand-600);
            border-color: var(--brand-600);
            color: #ffffff !important;
        }

        [data-testid="stExpander"] {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;
            box-shadow: var(--shadow-1);
        }
        [data-testid="stExpander"] summary, [data-testid="stExpander"] p {
            color: var(--ink-2) !important;
        }

        [data-testid="stRadio"] label p, [data-testid="stSelectbox"] label p {
            color: var(--ink-2) !important;
            font-weight: 500 !important;
        }
        div[data-testid="stRadio"] > div { gap: 6px; }

        hr, [data-testid="stDivider"] {
            border-color: var(--border) !important;
            margin: 1.6rem 0 !important;
        }

        /* 여백(padding)을 주면 Plotly가 넓이를 잘못 재서 오른쪽이 잘린다 — 여백은 차트 margin으로 준다 */
        div[data-testid="stPlotlyChart"] {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;
            box-shadow: var(--shadow-1);
            overflow: hidden;
        }

        [data-baseweb="tab-list"] {
            background: var(--surface-2) !important;
            border-radius: 10px;
            padding: 4px;
            gap: 4px !important;
            border: 1px solid var(--border);
            flex-wrap: wrap !important;
        }
        [data-baseweb="tab"] {
            background: transparent !important;
            color: var(--ink-3) !important;
            border-radius: 8px !important;
            font-weight: 500 !important;
            padding: 8px 14px !important;
        }
        [data-baseweb="tab"][aria-selected="true"] {
            background: var(--surface) !important;
            color: var(--ink-1) !important;
            box-shadow: var(--shadow-1);
        }
        [data-baseweb="tab-highlight"] { display: none !important; }
        [data-baseweb="tab-border"] { display: none !important; }

        [data-testid="stToggle"] label p { color: var(--ink-2) !important; }

        .kbh-section-title {
            display: flex;
            align-items: center;
            gap: 12px;
            margin: 0 0 14px 0;
        }
        .kbh-section-num {
            background: var(--brand-50);
            color: var(--brand-500);
            border-radius: 999px;
            width: 28px; height: 28px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-weight: 600;
            font-size: 13px;
            font-family: 'JetBrains Mono', ui-monospace, monospace;
            flex-shrink: 0;
        }
        .kbh-section-title h2 { margin: 0 !important; }
        .num { font-family: 'JetBrains Mono', ui-monospace, monospace; font-variant-numeric: tabular-nums; }

        .fg-comps { display: flex; flex-direction: column; gap: 8px; margin: 4px 0 8px; }
        .fg-row { display: grid; grid-template-columns: minmax(150px, 2.2fr) 3fr minmax(110px, 1fr);
                  align-items: center; gap: 12px; }
        .fg-name { font-size: 13px; color: var(--ink-2); }
        .fg-bar { height: 10px; background: var(--surface-2); border: 1px solid var(--border);
                  border-radius: 999px; overflow: hidden; }
        .fg-fill { height: 100%; border-radius: 999px; }
        .fg-val { font-size: 13px; color: var(--ink-1); text-align: right; }
        @media (max-width: 640px) {
            .fg-row { grid-template-columns: 1fr 1fr; }
            .fg-bar { grid-column: 1 / -1; order: 3; }
        }

        [data-testid="stVerticalBlockBorderWrapper"] {
            background: var(--surface);
            border-color: var(--border) !important;
            border-radius: 10px !important;
            box-shadow: var(--shadow-1);
        }
        """
        + extra +
        "</style>"
    )
    st.markdown(css, unsafe_allow_html=True)


try:
    render_theme_css()
except Exception:
    _log_error("테마 CSS 렌더링 실패")


def section_title(num, title: str):
    st.markdown(
        f"<div class='kbh-section-title'>"
        f"<span class='kbh-section-num'>{num}</span>"
        f"<h2>{title}</h2></div>",
        unsafe_allow_html=True,
    )


def plotly_layout():
    is_dark = st.session_state.dark_mode
    return dict(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(
            family="Pretendard Variable, Pretendard, Inter, system-ui, sans-serif",
            color="#cdd2dc" if is_dark else "#2b3140",
            size=12,
        ),
        colorway=["#4d83f4" if is_dark else "#276EF1", "#f4a382" if is_dark else "#e8744f",
                  "#4ade80" if is_dark else "#1a8d4a", "#fbbf24" if is_dark else "#d97706",
                  "#7ba2f7", "#9aa0ad"],
    )


def grid_color() -> str:
    return "#2b3140" if st.session_state.dark_mode else "#e5e8ee"


def line_color() -> str:
    return "#7ba2f7" if st.session_state.dark_mode else "#276EF1"


def muted_color() -> str:
    return "#6b7280" if st.session_state.dark_mode else "#9aa0ad"


MAX_PW_ATTEMPTS = 5


def password_gate() -> bool:
    pw = config.get_app_password()
    if not pw:
        return True
    if st.session_state.get("auth_ok"):
        return True
    fails = st.session_state.get("auth_fails", 0)
    if fails >= MAX_PW_ATTEMPTS:
        st.error("비밀번호 시도 횟수를 초과했습니다. 브라우저 탭을 새로 열어 다시 시도해 주세요.")
        return False
    entered = st.text_input("🔒 비밀번호", type="password")
    if entered:
        # compare_digest는 문자열에 한글이 있으면 TypeError를 낸다 — 바이트로 비교한다
        if hmac.compare_digest(entered.encode("utf-8"), pw.encode("utf-8")):
            st.session_state.auth_ok = True
            st.rerun()
        else:
            st.session_state.auth_fails = fails + 1
            st.error("비밀번호가 일치하지 않습니다.")
    return False


try:
    if not password_gate():
        st.stop()
except Exception as _e:
    if _is_streamlit_control_flow(_e):
        raise
    _log_error("비밀번호 게이트 오류")
    st.error("⚠️ 인증 처리 중 오류가 발생했습니다. 잠시 후 새로고침해 주세요.")
    st.stop()


def fallback_caption(df_or_info, original_ticker: str):
    """지수 조회 실패로 ETF 대체 데이터가 표시될 때 이를 알린다."""
    if isinstance(df_or_info, pd.DataFrame):
        source = df_or_info.attrs.get("source_ticker", original_ticker)
    elif isinstance(df_or_info, dict):
        source = df_or_info.get("source_ticker", original_ticker)
    else:
        return
    if source != original_ticker:
        st.caption(f"⚠️ 지수 조회 실패 — {source}(추종 ETF) 가격으로 대체 표시 중")


def stock_date(day):
    latest = dfetch.latest_session()
    suffix = (" · 최근 거래일 종가가 아직 없습니다." if day.date() < latest
              else " · 장중 값(지연 시세)" if day.date() > latest else "")
    return f"기준일: {day:%Y-%m-%d}{suffix}"


def index_card(name: str, ticker: str):
    df = dfetch.fetch_index_history(ticker)
    closes = df["Close"].dropna() if not df.empty else pd.Series(dtype=float)
    if closes.empty:
        st.warning(f"{name}: 데이터 없음")
        return

    last_close = float(closes.iloc[-1])
    prev_close = dfetch.previous_close(closes)
    change_pct = (last_close / prev_close - 1) * 100 if prev_close else None

    ma_value = dfetch.latest_ma(df)
    vs_ma_pct = ((last_close / ma_value) - 1) * 100 if ma_value else None

    st.metric(
        label=name,
        value=f"{last_close:,.2f}",
        delta=f"{change_pct:+.2f}%" if change_pct is not None else None,
    )
    st.caption(stock_date(closes.index[-1]))
    fallback_caption(df, ticker)
    if vs_ma_pct is not None:
        color = "🟢" if vs_ma_pct >= 0 else "🔴"
        st.caption(f"{color} 200일선 대비 {vs_ma_pct:+.2f}% (MA200: {ma_value:,.2f})")
    else:
        st.caption("200일선 산출에 데이터가 부족합니다.")

    chart_df = df.tail(260).reset_index()
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=chart_df["Date"], y=chart_df["Close"],
        name="Close", line=dict(width=2, color=line_color()),
    ))
    fig.add_trace(go.Scatter(
        x=chart_df["Date"], y=chart_df["MA200"],
        name="MA200", line=dict(width=1.5, dash="dash", color=muted_color()),
    ))
    fig.update_layout(
        **plotly_layout(),
        height=220, margin=dict(l=10, r=10, t=10, b=10),
        showlegend=True, legend=dict(orientation="h", y=-0.2),
        xaxis=dict(showgrid=False),
        yaxis=dict(showgrid=True, gridcolor=grid_color()),
    )
    st.plotly_chart(fig, use_container_width=True, config=PLOT_CONFIG)


def fear_greed_gauge(score: float, rating: str):
    rating_kor = RATING_KOR.get((rating or "unknown").lower(), rating or "unknown")

    is_dark = st.session_state.dark_mode
    title_color = "#cdd2dc" if is_dark else "#2b3140"
    number_color = "#f3f5f8" if is_dark else "#0e131c"
    bar_color = "#f3f5f8" if is_dark else "#0e131c"

    fig = go.Figure(go.Indicator(
        mode="gauge+number",
        value=score,
        title={"text": f"공포탐욕지수: {rating_kor}", "font": {"size": 14, "color": title_color}},
        number={"font": {"family": "JetBrains Mono", "size": 36, "color": number_color}},
        gauge={
            "axis": {"range": [0, 100], "tickcolor": muted_color()},
            "bar": {"color": bar_color, "thickness": 0.25},
            "bgcolor": "rgba(0,0,0,0)",
            "borderwidth": 0,
            "steps": [
                {"range": [0, 25], "color": "#d12d3a"},
                {"range": [25, 45], "color": "#e8744f"},
                {"range": [45, 55], "color": "#fbc02d"},
                {"range": [55, 75], "color": "#7ba2f7"},
                {"range": [75, 100], "color": "#1a8d4a"},
            ],
        },
    ))
    fig.update_layout(**plotly_layout(), height=260, margin=dict(l=10, r=10, t=40, b=10))
    return fig


def vol_card(name: str, ticker: str, levels: dict, interpret_fn):
    df = dfetch.fetch_index_history(ticker, period="1y")
    closes = df["Close"].dropna() if not df.empty else pd.Series(dtype=float)
    if closes.empty:
        st.warning(f"{name}: 데이터 없음")
        return
    last = float(closes.iloc[-1])
    prev = dfetch.previous_close(closes)
    sig = interpret_fn(last)

    st.metric(
        label=f"{sig.icon} {name}",
        value=f"{last:.2f}",
        delta=f"{(last - prev):+.2f}" if prev is not None else None,
        delta_color="inverse",
    )
    st.caption(f"{sig.headline} · {stock_date(closes.index[-1])}")

    chart_df = df.tail(180).reset_index()
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=chart_df["Date"], y=chart_df["Close"],
        name=name, line=dict(width=2, color=line_color()),
    ))
    threshold_colors = {"safe": "#1a8d4a", "warning": "#d97706", "danger": "#d12d3a"}
    for level_name, level_val in levels.items():
        fig.add_hline(
            y=level_val, line_dash="dot", line_width=1,
            line_color=threshold_colors.get(level_name, muted_color()),
            annotation_text=f"{LEVEL_LABEL_KOR.get(level_name, level_name)} {level_val:.0f}",
            annotation_position="right",
            opacity=0.55,
        )
    fig.update_layout(
        **plotly_layout(),
        height=200, margin=dict(l=10, r=52, t=10, b=10),  # 오른쪽 경계선 이름이 잘리지 않을 폭
        showlegend=False,
        xaxis=dict(showgrid=False),
        yaxis=dict(showgrid=True, gridcolor=grid_color()),
    )
    st.plotly_chart(fig, use_container_width=True, config=PLOT_CONFIG)


def commodity_metric(name: str, ticker: str):
    info = dfetch.fetch_latest_price(ticker)
    if info is None:
        st.metric(label=name, value="데이터 없음")
        return
    st.metric(
        label=name,
        value=f"{info['price']:,.2f}",
        delta=f"{info['change_pct']:+.2f}%",
    )
    compared = f" · {info['compared_to']} 값과 비교" if "compared_to" in info else ""
    st.caption(f"기준일: {info['as_of']}{compared}")
    if is_possible_futures_roll(ticker, info["change_pct"]):
        st.caption("⚠️ 선물 월물 교체(롤오버) 시기엔 등락률이 과장될 수 있습니다")


FUTURES_ROLL_ALERT_PCT = 5.0


def is_possible_futures_roll(ticker: str, change_pct: float) -> bool:
    # 연속 선물(=F)은 만기 때 다음 월물로 바뀌며 가격이 점프해, 실제 시장 움직임보다 큰 등락이 찍힐 수 있다
    return ticker.endswith("=F") and abs(change_pct) >= FUTURES_ROLL_ALERT_PCT


def fred_caption(api_key: str) -> str:
    return "FRED API 키를 확인해 주세요" if not api_key else "FRED 응답 일시 지연 — 잠시 후 새로고침"


# =========================
# Header
# =========================
REFRESH_COOLDOWN = 120


def render_header():
    st.title("미국 시장 대시보드")
    hcol1, hcol2, hcol3 = st.columns([4, 1.2, 1])
    with hcol1:
        st.caption(f"화면 표시 시각: {dfetch.now_kst_str()}  •  조회 결과를 최대 1시간 재사용합니다. 자료 기준일은 지표마다 다릅니다.")
    with hcol2:
        new_dark = st.toggle(
            "🌙 다크 모드",
            value=st.session_state.dark_mode,
            key="dark_toggle",
        )
        if new_dark != st.session_state.dark_mode:
            st.session_state.dark_mode = new_dark
            st.rerun()
    with hcol3:
        if st.button("🔄 새로고침"):
            # 캐시는 모든 방문자가 공유하므로 쿨다운도 방문자 전체 기준으로 건다
            if dfetch.try_global_refresh(REFRESH_COOLDOWN):
                st.cache_data.clear()
                st.rerun()
            else:
                st.toast("방금 갱신됐습니다 — 2분 후 다시 시도해 주세요.")


# =========================
# 1. Indices vs 200MA
# =========================
def render_section_indices():
    section_title(1, "미국 3대 지수 — 최근 종가 & 200일 이동평균")
    cols = st.columns(3)
    for col, (name, ticker) in zip(cols, config.INDICES.items()):
        with col:
            _safe_section(name, index_card, name, ticker)


# =========================
# 2. Fear & Greed
# =========================
def render_section_fear_greed():
    section_title(2, "CNN 공포탐욕지수")
    fg = dfetch.fetch_fear_greed()
    if fg and "error" not in fg:
        rating_kor = RATING_KOR.get((fg["rating"] or "").lower(), fg["rating"])
        cga, cgb = st.columns([1, 1])
        with cga:
            st.plotly_chart(
                fear_greed_gauge(fg["score"], fg["rating"]),
                use_container_width=True, config=PLOT_CONFIG,
            )
        with cgb:
            st.markdown(f"**발표값**: `{fg['score']:.1f}` ({rating_kor})")
            if fg.get("previous_close") is not None:
                st.markdown(f"- 전일: `{float(fg['previous_close']):.1f}`")
            if fg.get("previous_1_week") is not None:
                st.markdown(f"- 1주 전: `{float(fg['previous_1_week']):.1f}`")
            if fg.get("previous_1_month") is not None:
                st.markdown(f"- 1개월 전: `{float(fg['previous_1_month']):.1f}`")
            if fg.get("previous_1_year") is not None:
                st.markdown(f"- 1년 전: `{float(fg['previous_1_year']):.1f}`")
            published = kst_time(fg.get("timestamp"))
            st.caption(f"CNN 기준 시각: {published or '확인할 수 없습니다.'}")
            st.caption("25 미만은 극단적 공포, 25부터 공포, 45부터 중립, 55부터 탐욕, 75부터 극단적 탐욕입니다.")
        comps = fg.get("components") or {}
        if comps:
            st.markdown(f"**구성 지표 {len(comps)}개** (0 극단적 공포 ↔ 100 극단적 탐욕)")
            st.markdown(fear_greed_components_html(comps), unsafe_allow_html=True)
            dates = {}
            for key, comp in comps.items():
                dates.setdefault(kst_time(comp.get("timestamp")) or "기준 시각 미제공", []).append(config.FEAR_GREED_COMPONENTS[key])
            for stamp, labels in dates.items():
                st.caption(f"{'구성 지표' if len(dates) == 1 else ', '.join(labels)} · {stamp}")
    else:
        # 원문 오류(주소 포함 영어 메시지)는 서버 로그에만 남긴다
        # !a: Windows 콘솔(cp949)에서 못 찍는 글자가 섞여도 섹션이 깨지지 않게 한다
        print(f"[dashboard] 공포탐욕지수 조회 실패: {(fg or {}).get('error')!a}", flush=True)
        st.warning("공포탐욕지수를 불러오지 못했습니다 — 잠시 후 자동으로 다시 시도합니다.")


def kst_time(iso) -> str:
    """CNN의 ISO 시각 → 'YYYY-MM-DD HH:MM KST'. 읽을 수 없으면 빈 문자열."""
    try:
        ts = pd.Timestamp(iso)
        if ts.tzinfo is None:
            return ""
        return ts.tz_convert("Asia/Seoul").strftime("%Y-%m-%d %H:%M KST")
    except (ValueError, TypeError, OverflowError):
        return ""


def fear_greed_color(score: float) -> str:
    for upper, color in ((25, "#d12d3a"), (45, "#e8744f"), (55, "#fbc02d"), (75, "#7ba2f7")):
        if score < upper:
            return color
    return "#1a8d4a"


def fear_greed_components_html(comps: dict) -> str:
    rows = []
    for key, label in config.FEAR_GREED_COMPONENTS.items():
        comp = comps.get(key)
        if not comp:
            continue
        score = max(0.0, min(100.0, comp["score"]))
        rating = RATING_KOR.get(comp["rating"].lower(), comp["rating"])
        rows.append(
            "<div class='fg-row'>"
            f"<div class='fg-name'>{html.escape(label)}</div>"
            f"<div class='fg-bar'><div class='fg-fill' style='width:{score:.0f}%;background:{fear_greed_color(score)}'></div></div>"
            f"<div class='fg-val num'>{score:.0f} · {html.escape(rating)}</div>"
            "</div>"
        )
    return "<div class='fg-comps'>" + "".join(rows) + "</div>"


# =========================
# 3. Volatility Indices (VIX, MOVE)
# =========================
def render_section_volatility():
    section_title(3, "변동성 지수 — VIX (주식) · MOVE (채권)")
    vcols = st.columns(2)
    with vcols[0]:
        _safe_section("VIX", vol_card, "VIX", "^VIX", config.VIX_LEVELS, risk.interpret_vix)
    with vcols[1]:
        _safe_section("MOVE", vol_card, "MOVE", "^MOVE", config.MOVE_LEVELS, risk.interpret_move)


# =========================
# 4. Bonds & Commodities
# =========================
def render_section_bonds():
    section_title(4, "채권 · 원자재 · 환율")
    fred_key = config.get_fred_api_key()
    yield_df = dfetch.fetch_fred_series(config.FRED_SERIES["us_10y"], fred_key)
    hy_df = dfetch.fetch_fred_series(config.FRED_SERIES["hy_spread"], fred_key)

    slots = st.columns(4) + st.columns(4)

    with slots[0]:
        if not yield_df.empty:
            latest_y = float(yield_df["value"].iloc[-1])
            prev_y = float(yield_df["value"].iloc[-2]) if len(yield_df) >= 2 else latest_y
            delta, _ = format_delta((latest_y - prev_y) * 100, "bp")
            st.metric("10Y 금리", f"{latest_y:.2f}%", delta=delta if len(yield_df) >= 2 else None, delta_color="off")
            st.caption(f"기준일: {yield_df['date'].iloc[-1].strftime('%Y-%m-%d')}")
        else:
            st.metric("10Y 금리", "데이터 없음")
            st.caption(fred_caption(fred_key))

    with slots[1]:
        if not hy_df.empty:
            latest_h = float(hy_df["value"].iloc[-1])
            prev_h = float(hy_df["value"].iloc[-2]) if len(hy_df) >= 2 else latest_h
            delta, flat = format_delta((latest_h - prev_h) * 100, "bp")
            st.metric("HY 스프레드", f"{latest_h:.2f}%", delta=delta if len(hy_df) >= 2 else None, delta_color="off" if flat else "inverse")
            st.caption(f"기준일: {hy_df['date'].iloc[-1].strftime('%Y-%m-%d')}")
        else:
            st.metric("HY 스프레드", "데이터 없음")
            st.caption(fred_caption(fred_key))

    for i, (name, ticker) in enumerate(config.COMMODITIES_FX.items()):
        with slots[i + 2]:
            _safe_section(name, commodity_metric, name, ticker)


# =========================
# 5. Macro & Yield Curve
# =========================
def format_delta(change: float, unit: str) -> tuple:
    """(델타 문자열, 변화 없음 여부). 0을 '+0.00'으로 쓰면 streamlit이 상승 화살표를 그린다."""
    text = f"{change:+.0f}{unit}" if unit == "bp" else f"{change:+.2f}{unit}"
    flat = (round(change) == 0) if unit == "bp" else (round(change, 2) == 0)
    return ("0" + unit if unit == "bp" else "0.00" + unit) if flat else text, flat


def macro_metric(label: str, df: pd.DataFrame, unit: str, fred_key: str,
                 delta_scale: float = 100, delta_unit: str = "bp", delta_color: str = "off",
                 note: str = "", monthly: bool = False):
    """df: date/value 열. 변화량은 행 개수가 아니라 날짜 기준 1개월 전 값과 비교한다
    (일별 계열은 주말 행이 섞여 있고, 월별 계열은 발표가 빠진 달이 있다)."""
    if df.empty or df["value"].dropna().empty:
        st.metric(label, "데이터 없음")
        st.caption(fred_caption(fred_key))
        return
    last = float(df["value"].dropna().iloc[-1])
    prev = dfetch.value_months_ago(df["value"], df["date"], months=1)
    if prev is None and monthly:
        # 발표가 빠진 달이 끼면(예: 2025년 10월 CPI) 전월 값이 없다. 바로 앞의 값과 비교하고 어느 달인지 적는다.
        before = df.dropna(subset=["value"]).iloc[:-1]
        if not before.empty:
            prev = float(before["value"].iloc[-1])
            note = f"{pd.Timestamp(before['date'].iloc[-1]):%Y-%m} 값과 비교 (그 뒤 달은 자료 없음)"
    delta, flat = (None, False)
    if prev is not None:
        delta, flat = format_delta((last - prev) * delta_scale, delta_unit)
    st.metric(label, f"{last:+.2f}{unit}" if unit == "%p" else f"{last:.2f}{unit}",
              delta=delta, delta_color="off" if flat else delta_color)
    st.caption(" · ".join(x for x in (f"기준일: {pd.Timestamp(df['date'].iloc[-1]).strftime('%Y-%m-%d')}", note) if x))


def fed_target_metric(m: dict, fred_key: str):
    up, lo, eff = m["fed_upper"], m["fed_lower"], m["fed_funds"]
    if not dfetch.same_date(up, lo):
        macro_metric("실효 연방기금금리 (EFFR)", eff, "%", fred_key, note="1개월 변화")
        return
    upper, lower = float(up["value"].iloc[-1]), float(lo["value"].iloc[-1])
    prev = dfetch.value_months_ago(up["value"], up["date"], months=1)
    delta, flat = (None, False)
    if prev is not None:
        delta, flat = format_delta((upper - prev) * 100, "bp")
    st.metric("연준 기준금리 (목표 범위)", f"{lower:.2f}–{upper:.2f}%", delta=delta, delta_color="off")
    parts = [f"기준일: {pd.Timestamp(up['date'].iloc[-1]).strftime('%Y-%m-%d')}", "1개월 변화"]
    if not eff.empty:
        parts.append(f"실효금리 {float(eff['value'].iloc[-1]):.2f}% ({eff['date'].iloc[-1]:%Y-%m-%d})")
    st.caption(" · ".join(parts))


def render_section_macro():
    section_title(5, "경기 & 금리 곡선 — 침체 선행 지표")
    fred_key = config.get_fred_api_key()
    m = dfetch.fetch_macro(fred_key)

    row1 = st.columns(3)
    with row1[0]:
        macro_metric("장단기 금리차 10Y-2Y", m["t10y2y"], "%p", fred_key, note="1개월 변화 · 음수=역전")
    with row1[1]:
        macro_metric("장단기 금리차 10Y-3M", m["t10y3m"], "%p", fred_key, note="1개월 변화 · 음수=역전")
    with row1[2]:
        fed_target_metric(m, fred_key)

    row2 = st.columns(3)
    with row2[0]:
        yoy = dfetch.cpi_yoy(m["cpi"])
        yoy_df = pd.DataFrame({"date": yoy.index, "value": yoy.values})
        macro_metric("소비자물가 CPI (전년비)", yoy_df, "%", fred_key, delta_scale=1, delta_unit="%p",
                     delta_color="inverse", note="전월 대비 상승률 변화", monthly=True)
    with row2[1]:
        macro_metric("실업률", m["unemployment"], "%", fred_key, delta_scale=1, delta_unit="%p",
                     delta_color="inverse", note="전월 대비 변화", monthly=True)
    with row2[2]:
        macro_metric("삼의 법칙 (침체 지표)", m["sahm"], "%p", fred_key, delta_scale=1, delta_unit="%p",
                     delta_color="inverse", note=("실업률로 계산 · " if m["sahm"].attrs.get("calculated") else "")
                     + "0.5%p 이상이면 침체 신호", monthly=True)

    s2, s3 = m["t10y2y"], m["t10y3m"]
    if not s2.empty or not s3.empty:
        fig = go.Figure()
        for df, name, color in ((s2, "10Y-2Y", line_color()), (s3, "10Y-3M", "#e8744f")):
            if not df.empty:
                fig.add_trace(go.Scatter(x=df["date"], y=df["value"], name=name, line=dict(width=2, color=color)))
        fig.add_hline(y=0, line_dash="dot", line_width=1, line_color="#d12d3a",
                      annotation_text="0 아래 = 역전", annotation_position="bottom right", opacity=0.7)
        fig.update_layout(
            **plotly_layout(),
            height=240, margin=dict(l=10, r=10, t=10, b=10),
            showlegend=True, legend=dict(orientation="h", y=-0.2),
            xaxis=dict(showgrid=False),
            yaxis=dict(showgrid=True, gridcolor=grid_color(), ticksuffix="%p"),
        )
        st.plotly_chart(fig, use_container_width=True, config=PLOT_CONFIG)
    st.caption("장단기 금리차가 음수(역전)가 되면 채권시장이 경기 둔화를 예상한다는 뜻으로, 과거 미국 경기침체에 "
               "약 6–24개월 앞서 나타났습니다(2022–2024년 역전 뒤엔 침체가 오지 않은 예외도 있음). "
               "삼의 법칙은 실업률이 빠르게 오를 때 켜지는 침체 초기 신호입니다. "
               "CPI는 뉴스 헤드라인과 같은 계절조정 전 지수 기준입니다.")


# =========================
# 6. Risk Interpretation
# =========================
def render_section_risk():
    section_title(6, "시장 위험 해석 (금리 · 신용 · 변동성 · 경기)")
    fred_key = config.get_fred_api_key()
    yield_df = dfetch.fetch_fred_series(config.FRED_SERIES["us_10y"], fred_key)
    hy_df = dfetch.fetch_fred_series(config.FRED_SERIES["hy_spread"], fred_key)

    # 한 출처가 실패해도 받은 지표의 해석은 보여준다
    no_data = pd.Series(dtype=float)
    yield_sig = risk.interpret_10y(yield_df.get("value", no_data))
    hy_sig = risk.interpret_hy_spread(hy_df.get("value", no_data))
    combined = None
    if not yield_df.empty and not hy_df.empty:
        combined = risk.combine_rates(yield_df, hy_df)
    else:
        st.info(fred_caption(fred_key))

    # 섹션 3과 같은 기간을 써서 캐시를 공유한다
    vix_df = dfetch.fetch_index_history("^VIX", period="1y")
    move_df = dfetch.fetch_index_history("^MOVE", period="1y")
    vix_closes = vix_df["Close"].dropna() if not vix_df.empty else pd.Series(dtype=float)
    move_closes = move_df["Close"].dropna() if not move_df.empty else pd.Series(dtype=float)
    vix_sig = risk.interpret_vix(float(vix_closes.iloc[-1])) if not vix_closes.empty else None
    move_sig = risk.interpret_move(float(move_closes.iloc[-1])) if not move_closes.empty else None

    rcols = st.columns(2)
    with rcols[0]:
        st.markdown(f"#### {yield_sig.icon} 10Y 금리")
        st.markdown(f"**{yield_sig.headline}**")
        st.write(yield_sig.detail)
        if not yield_df.empty:
            st.caption(f"기준일: {yield_df['date'].iloc[-1]:%Y-%m-%d}")
        st.markdown(f"#### {hy_sig.icon} HY 스프레드")
        st.markdown(f"**{hy_sig.headline}**")
        st.write(hy_sig.detail)
        if not hy_df.empty:
            st.caption(f"기준일: {hy_df['date'].iloc[-1]:%Y-%m-%d}")
    with rcols[1]:
        if vix_sig:
            st.markdown(f"#### {vix_sig.icon} VIX (주식 변동성)")
            st.markdown(f"**{vix_sig.headline}**")
            st.write(vix_sig.detail)
            st.caption(stock_date(vix_closes.index[-1]))
        else:
            st.caption("VIX 데이터 없음")
        if move_sig:
            st.markdown(f"#### {move_sig.icon} MOVE (채권 변동성)")
            st.markdown(f"**{move_sig.headline}**")
            st.write(move_sig.detail)
            st.caption(stock_date(move_closes.index[-1]))
        else:
            st.caption("MOVE 데이터 없음")

    m = dfetch.fetch_macro(fred_key)
    curve_sig = risk.curve_from_frames(m["t10y2y"], m["t10y3m"])
    sahm_sig = risk.interpret_sahm(m["sahm"].get("value", no_data))
    cycle = risk.combine_cycle(curve_sig, sahm_sig)
    ccols = st.columns(2)
    with ccols[0]:
        st.markdown(f"#### {curve_sig.icon} 장단기 금리차")
        st.markdown(f"**{curve_sig.headline}**")
        st.write(curve_sig.detail)
        dates = [f"{label} {m[key]['date'].iloc[-1]:%Y-%m-%d}"
                 for key, label in (("t10y2y", "10Y-2Y"), ("t10y3m", "10Y-3M")) if not m[key].empty]
        used = risk.curve_date(m["t10y2y"], m["t10y3m"]) if len(dates) == 2 else None
        if used is not None:
            st.caption(f"기준일: {used:%Y-%m-%d}")
        elif dates:
            st.caption("기준일: " + " · ".join(dates))
    with ccols[1]:
        st.markdown(f"#### {sahm_sig.icon} 삼의 법칙 (고용)")
        st.markdown(f"**{sahm_sig.headline}**")
        st.write(sahm_sig.detail)
        if not m["sahm"].empty:
            source = " · 실업률로 계산" if m["sahm"].attrs.get("calculated") else ""
            st.caption(f"기준일: {m['sahm']['date'].iloc[-1]:%Y-%m-%d}{source}")

    st.markdown("---")
    jcols = st.columns(2)
    with jcols[0]:
        if combined:
            st.markdown(f"### {combined.icon} 금융시장 판단 (10Y + HY)")
            st.markdown(f"**{combined.headline}**")
            st.write(combined.detail)
        else:
            st.markdown("### 금융시장 판단 (10Y + HY)")
            st.write("10년물 금리와 HY 스프레드를 모두 받아야 판단합니다.")
    with jcols[1]:
        st.markdown(f"### {cycle.icon} 경기 사이클 판단")
        st.markdown(f"**{cycle.headline}**")
        st.write(cycle.detail)

    with st.expander("🧭 해석 임계치 가이드"):
        st.markdown(f"""
**10년물 금리 (5일 변동 기준)**
- 🟢 변동 폭이 {config.YIELD_5D_BP_THRESHOLD}bp 미만: 안정
- 🟠 {config.YIELD_5D_BP_THRESHOLD}bp 이상 하락: 경기 둔화 / 안전자산 쏠림
- 🔴 {config.YIELD_5D_BP_THRESHOLD}bp 이상 상승: 주식 PER 압박, 성장주 매도 위험

**하이일드 스프레드 (절대 수준 기준, FRED BAMLH0A0HYM2)**
- 🟢 {config.HY_SPREAD_LEVELS["safe"]:g}% 미만: 위험선호 강함, 시장 안정
- 🟡 {config.HY_SPREAD_LEVELS["safe"]:g}% 이상 {config.HY_SPREAD_LEVELS["warning"]:g}% 이하: 정상 범위 (장기 평균 부근)
- 🟠 {config.HY_SPREAD_LEVELS["warning"]:g}% 초과 {config.HY_SPREAD_LEVELS["danger"]:g}% 이하: 신용 우려 확산
- 🔴 {config.HY_SPREAD_LEVELS["danger"]:g}% 초과: 신용 경색·침체 신호 (2008·2020 수준)
- 🔴 5일간 {config.HY_SPREAD_5D_BP_THRESHOLD}bp 이상 확대: 조기경보 (주식 하락보다 먼저 나타날 때가 있음)

**조합 신호**
- 🔴 같은 기간에 금리 급등 + 스프레드 확대: 긴축/스태그플레이션 위험
- 🔴 같은 기간에 금리 급락 + 스프레드 확대: 침체기에 자주 보이는 모습

**VIX (S&P 500 옵션 내재변동성, 절대 수준)**
- 🟢 {config.VIX_LEVELS["safe"]:g} 미만: 매우 낮음 (방심 — 분위기가 바뀌는 때 주의)
- 🟡 {config.VIX_LEVELS["safe"]:g} 이상 {config.VIX_LEVELS["warning"]:g} 미만: 정상 (장기 평균 부근)
- 🟠 {config.VIX_LEVELS["warning"]:g} 이상 {config.VIX_LEVELS["danger"]:g} 미만: 경계 (하락에 대비하는 비용 상승)
- 🔴 {config.VIX_LEVELS["danger"]:g} 이상: 공포 · 40 이상: 패닉 (2008·2020 위기 수준)

**MOVE (미 국채 옵션 내재변동성, 절대 수준)**
- 🟢 {config.MOVE_LEVELS["safe"]:g} 미만: 채권시장 안정
- 🟡 {config.MOVE_LEVELS["safe"]:g} 이상 {config.MOVE_LEVELS["warning"]:g} 미만: 정상
- 🟠 {config.MOVE_LEVELS["warning"]:g} 이상 {config.MOVE_LEVELS["danger"]:g} 미만: 경계 (통화정책 불확실성·물가 우려)
- 🔴 {config.MOVE_LEVELS["danger"]:g} 이상: 채권시장 스트레스 (2022–2023 SVB 사태급)

**장단기 금리차 (10Y-2Y, 10Y-3M)**
- 🟢 둘 다 양수: 정상 (우상향 곡선)
- 🟠 하나라도 음수: 역전 — 과거 침체에 약 6–24개월 선행 (2022–2024년 역전 뒤엔 침체 없음)
- 🟠 지금은 음수가 아니지만 최근 1년 안에 20일 이상 음수였음: 과거 침체가 자주 시작된 시점

**삼의 법칙 (실업률 3개월 평균 − 직전 12개월 동안의 3개월 평균 최저치)**
- 🟢 {config.SAHM_LEVELS["watch"]:g}%p 미만
- 🟠 {config.SAHM_LEVELS["watch"]:g}%p 이상 {config.SAHM_LEVELS["danger"]:g}%p 미만
- 🔴 {config.SAHM_LEVELS["danger"]:g}%p 이상이면 침체 신호입니다.
""")


# =========================
# 7. Sector Heatmap & Breadth
# =========================
SECTOR_PERIODS = (("1일", 1), ("1주", 5), ("1개월", 21), ("3개월", 63))


def render_section_sectors():
    section_title(7, "섹터 히트맵 & 시장 폭")
    df = dfetch.sector_returns(SECTOR_PERIODS)
    if df.empty:
        st.warning("섹터 데이터를 불러오지 못했습니다 — 잠시 후 새로고침해 주세요.")
        return
    missing = df.attrs.get("missing", [])
    as_of, lagging = df.attrs.get("as_of", ""), df.attrs.get("lagging", [])
    df = df.sort_values("1개월", ascending=False).reset_index(drop=True)

    has_ma = "200일선 대비" in df and df["200일선 대비"].notna().any()
    kcols = st.columns(3)
    with kcols[0]:
        if has_ma:
            valid = df["200일선 대비"].dropna()
            above = int((valid > 0).sum())
            total = int(len(valid))
            st.metric("200일선 위 섹터", f"{above} / {total}")
            ratio = above / total if total else 0
            st.caption("🟢 상승이 넓게 퍼짐 (건강)" if ratio >= 0.7
                       else "🟡 혼조 — 일부 섹터만 강세" if ratio >= 0.4
                       else "🔴 약세가 넓게 퍼짐")
    ranked = df.dropna(subset=["1개월"])
    if len(ranked) >= 2:
        with kcols[1]:
            top = ranked.iloc[0]
            st.metric("1개월 주도 섹터", top["섹터"], delta=f"{top['1개월']:+.2f}%")
        with kcols[2]:
            bottom = ranked.iloc[-1]
            st.metric("1개월 부진 섹터", bottom["섹터"], delta=f"{bottom['1개월']:+.2f}%")
    if missing:
        st.caption(f"⚠️ 일부 섹터 데이터를 받지 못했습니다: {', '.join(missing)} — 잠시 후 자동으로 다시 시도합니다")

    if lagging:
        st.caption(f"기준일 종가가 없어 제외한 섹터: {', '.join(lagging)}")

    periods = [label for label, _ in SECTOR_PERIODS]
    cols = periods + (["200일선 대비"] if has_ma else [])
    values = df[cols]
    # 기간마다 수익률 크기가 달라(1일 ±1%, 3개월 ±15%) 색은 열별로 정규화하고 글자는 실제 값을 보여준다
    scale = values.abs().max().replace(0, 1)
    z = (values / scale).fillna(0).values
    # 폭이 좁은 휴대폰에서도 칸 안에 들어가도록 큰 값(3개월·200일선)은 정수로 쓴다
    wide = {"3개월", "200일선 대비"}
    text = values.apply(lambda col: col.map(
        lambda v: "" if pd.isna(v) else (f"{v:+.0f}%" if col.name in wide else f"{v:+.1f}%"))).values
    is_dark = st.session_state.dark_mode
    if is_dark:
        colorscale = [[0, "#d12d3a"], [0.5, "#1f2630"], [1, "#1a8d4a"]]
        text_color = "#f3f5f8"
    else:
        # 라이트 모드는 중간 진하기 칸에서도 글자가 읽히도록 끝 색을 옅게 한다
        colorscale = [[0, "#f19aa2"], [0.5, "#f3f5f8"], [1, "#8fd0a8"]]
        text_color = "#0e131c"
    fig = go.Figure(go.Heatmap(
        z=z, x=[c.replace(" 대비", "") for c in cols], y=df["섹터"], text=text, texttemplate="%{text}",
        textfont=dict(family="JetBrains Mono", size=11, color=text_color),
        colorscale=colorscale, zmin=-1, zmax=1,
        showscale=False, hoverinfo="skip", xgap=3, ygap=3,
    ))
    fig.update_layout(
        **plotly_layout(),
        height=36 * len(df) + 60, margin=dict(l=10, r=10, t=30, b=10),
        xaxis=dict(side="top", showgrid=False, fixedrange=True),
        yaxis=dict(autorange="reversed", showgrid=False, fixedrange=True),
    )
    st.plotly_chart(fig, use_container_width=True, config={**PLOT_CONFIG, "staticPlot": True})
    st.caption("1개월 수익률 순으로 정렬 · 색 진하기는 같은 열 안에서 비교한 상대 강도 · "
               f"섹터 ETF(SPDR) 배당 조정 종가 기준 · {stock_date(pd.Timestamp(as_of))}")
    st.caption("1일·1주·1개월·3개월은 각각 1·5·21·63거래일 전과 비교합니다. 빈칸은 비교 자료가 없습니다.")


# =========================
# 8. Sector / Stock Tracker
# =========================
def render_picker_chart(group: dict, default_idx: int = 0, key_prefix: str = ""):
    cols = st.columns([1, 2.4])
    with cols[0]:
        choice = st.radio(
            "선택",
            list(group.keys()),
            index=default_idx,
            label_visibility="collapsed",
            key=f"{key_prefix}_radio",
        )
        ticker = group[choice]
        df = dfetch.fetch_index_history(ticker, period="2y")
        closes = df["Close"].dropna() if not df.empty else pd.Series(dtype=float)
        if not closes.empty:
            prev = dfetch.previous_close(closes)
            last_close = float(closes.iloc[-1])
            st.metric(
                label=f"{choice}",
                value=f"${last_close:,.2f}",
                delta=f"{(last_close / prev - 1) * 100:+.2f}%" if prev else None,
            )
            st.caption(stock_date(closes.index[-1]))

    with cols[1]:
        if closes.empty:
            st.warning("데이터 없음")
            return
        ma_value = dfetch.latest_ma(df)
        vs_ma_pct = ((last_close / ma_value) - 1) * 100 if ma_value else None

        if vs_ma_pct is not None:
            badge = "🟢" if vs_ma_pct >= 0 else "🔴"
            st.markdown(
                f"**{choice} ({ticker})** · {badge} 200일선 대비 "
                f"<span class='num'>{vs_ma_pct:+.2f}%</span> "
                f"(MA200: <span class='num'>${ma_value:,.2f}</span>)",
                unsafe_allow_html=True,
            )
        fallback_caption(df, ticker)

        chart_df = df.tail(260).reset_index()
        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=chart_df["Date"], y=chart_df["Close"],
            name="Close", line=dict(width=2.5, color=line_color()),
        ))
        fig.add_trace(go.Scatter(
            x=chart_df["Date"], y=chart_df["MA200"],
            name="MA200", line=dict(width=1.5, dash="dash", color=muted_color()),
        ))
        fig.update_layout(
            **plotly_layout(),
            height=320, margin=dict(l=10, r=10, t=10, b=10),
            showlegend=True, legend=dict(orientation="h", y=-0.15),
            xaxis=dict(showgrid=False),
            yaxis=dict(showgrid=True, gridcolor=grid_color()),
        )
        st.plotly_chart(fig, use_container_width=True, config=PLOT_CONFIG)


def render_section_tracker():
    section_title(8, "섹터 · 종목 트래커")
    tabs = st.tabs(["섹터 ETF", "Magnificent 7", "반도체", "섹터별 대형주"])
    with tabs[0]:
        render_picker_chart(config.SECTOR_ETFS, default_idx=7, key_prefix="sec")
    with tabs[1]:
        render_picker_chart(config.MAG7, default_idx=6, key_prefix="m7")
    with tabs[2]:
        render_picker_chart(config.SEMICONDUCTORS, default_idx=0, key_prefix="semi")
    with tabs[3]:
        sector_pick = st.selectbox(
            "섹터 선택",
            list(config.SECTOR_LEADERS.keys()),
            index=0,
            key="leaders_sector",
        )
        render_picker_chart(
            config.SECTOR_LEADERS[sector_pick],
            default_idx=0,
            key_prefix=f"lead_{sector_pick}",
        )


# =========================
# AI Market Briefing (Gemini)
# =========================
def render_ai_briefing():
    api_key = config.get_gemini_api_key()
    if not api_key:
        return
    section_title("AI", "AI 시장 브리핑")
    brief = None
    with st.container(border=True):
        try:
            with st.spinner("Gemini가 지표를 요약하는 중…"):
                brief = ai_briefing.get_briefing(api_key, config.get_gemini_model())
            st.markdown(brief["text"])
        except Exception as e:
            if _is_streamlit_control_flow(e):
                raise
            brief = None
            # 모듈 재로딩 뒤엔 클래스 객체가 달라 isinstance가 빗나갈 수 있어 이름으로도 확인한다
            if type(e).__name__ == "GeminiError":
                st.info(f"AI 브리핑을 불러오지 못했습니다 — {e}")
            else:
                _log_error("AI 브리핑 오류")
                detail = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "***", str(e))[:160]
                st.info(f"AI 브리핑을 불러오지 못했습니다 — 일시 오류 ({type(e).__name__}: {detail})")
    if brief:
        mins = int((time.time() - brief["at"]) // 60)
        age = "방금" if mins < 1 else (f"{mins}분 전" if mins < 60 else f"{mins // 60}시간 {mins % 60}분 전")
        if brief["stale"]:
            st.caption(f"⚠️ 최신 요약을 만들지 못해 {age}에 만든 이전 요약을 보여주고 있습니다.")
        st.caption(f"Gemini가 이 페이지의 지표로 작성한 요약입니다. 틀릴 수 있으며 투자 권유가 아닙니다 · {age} 생성 · 새 요약은 15분 이상 간격으로 요청합니다.")
    st.divider()


# =========================
# Page assembly — 각 섹션은 독립적으로 실패한다
# =========================
_safe_section("헤더", render_header)
st.divider()
# 브리핑은 맨 위 자리만 잡아두고 마지막에 채운다 — AI 응답을 기다리느라 나머지 섹션이 늦게 뜨지 않게
briefing_slot = st.container()
_safe_section("미국 3대 지수", render_section_indices)
st.divider()
_safe_section("공포탐욕지수", render_section_fear_greed)
st.divider()
_safe_section("변동성 지수", render_section_volatility)
st.divider()
_safe_section("채권 · 원자재 · 환율", render_section_bonds)
st.divider()
_safe_section("경기 & 금리 곡선", render_section_macro)
st.divider()
_safe_section("시장 위험 해석", render_section_risk)
st.divider()
_safe_section("섹터 히트맵 & 시장 폭", render_section_sectors)
st.divider()
_safe_section("섹터 · 종목 트래커", render_section_tracker)

st.divider()
st.caption("본 대시보드는 정보 제공용이며 투자 권유가 아닙니다.")

with briefing_slot:
    _safe_section("AI 시장 브리핑", render_ai_briefing)
