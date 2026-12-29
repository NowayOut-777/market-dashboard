from dataclasses import dataclass
from math import isfinite
from typing import Optional

import pandas as pd

import config
from market_dates import is_session


@dataclass
class Signal:
    level: str          # "safe" | "neutral" | "watch" | "danger"
    icon: str           # 🟢🟡🟠🔴
    headline: str
    detail: str
    valid_neutral: bool = False  # 자료 부족이 아닌 중립


LEVEL_ICONS = {
    "safe": "🟢",
    "neutral": "🟡",
    "watch": "🟠",
    "danger": "🔴",
}


def _icon(level: str) -> str:
    return LEVEL_ICONS.get(level, "⚪")


def _five_day_change_bp(series: pd.Series) -> Optional[float]:
    if len(series) < 6 or not all(pd.notna(v) and isfinite(v) for v in series.iloc[-6:]):
        return None
    return round(float(series.iloc[-1] - series.iloc[-6]) * 100, 8)


def _missing():
    return Signal("neutral", _icon("neutral"), "데이터 없음", "해석할 수 있는 값이 없습니다.")


def _invalid(value):
    return pd.isna(value) or not isfinite(value)


def interpret_10y(series: pd.Series) -> Signal:
    if series.empty or _invalid(series.iloc[-1]):
        return _missing()
    latest = float(series.iloc[-1])
    change_bp = _five_day_change_bp(series)

    if change_bp is None:
        return Signal(
            "neutral", _icon("neutral"),
            f"{latest:.2f}%",
            "5일 변동을 계산할 데이터가 부족합니다.",
        )

    if change_bp >= config.YIELD_5D_BP_THRESHOLD:
        return Signal(
            "danger", _icon("danger"),
            f"{latest:.2f}% (5일 +{change_bp:.0f}bp 급등)",
            "급격한 금리 상승은 주식의 할인율을 끌어올려 PER 압박과 성장주 매도 압력을 만듭니다.",
        )
    if change_bp <= -config.YIELD_5D_BP_THRESHOLD:
        return Signal(
            "watch", _icon("watch"),
            f"{latest:.2f}% (5일 {change_bp:.0f}bp 급락)",
            "급락은 경기 둔화 전망 또는 안전자산 쏠림을 시사합니다. 침체 우려 신호일 수 있습니다.",
        )
    return Signal(
        "safe", _icon("safe"),
        f"{latest:.2f}% (5일 {change_bp:+.0f}bp)",
        f"최근 5일 변동이 ±{config.YIELD_5D_BP_THRESHOLD}bp 안쪽이라 안정적입니다.",
    )


def interpret_hy_spread(series: pd.Series) -> Signal:
    if series.empty or _invalid(series.iloc[-1]):
        return _missing()
    latest = float(series.iloc[-1])
    change_bp = _five_day_change_bp(series)

    if latest > config.HY_SPREAD_LEVELS["danger"]:
        level = "danger"
        headline = f"{latest:.2f}% — 신용 경색·침체 신호"
        detail = f"{config.HY_SPREAD_LEVELS['danger']:g}%를 넘는 구간은 2008년·2020년 같은 위기 국면에서 나타났습니다."
    elif latest > config.HY_SPREAD_LEVELS["warning"]:
        level = "watch"
        headline = f"{latest:.2f}% — 신용 우려 확산"
        detail = "시장이 기업의 부도 위험을 본격적으로 반영하기 시작하는 구간입니다."
    elif latest >= config.HY_SPREAD_LEVELS["safe"]:
        level = "neutral"
        headline = f"{latest:.2f}% — 중립"
        detail = "장기 평균 부근의 정상 수준입니다."
    else:
        level = "safe"
        headline = f"{latest:.2f}% — 위험선호 강함"
        detail = "스프레드가 좁다는 것은 투자자들이 신용등급이 낮은 채권까지 적극적으로 사고 있다는 뜻입니다."

    if change_bp is not None and change_bp >= config.HY_SPREAD_5D_BP_THRESHOLD:
        level = "danger"
        headline = f"{latest:.2f}% — 5일간 +{change_bp:.0f}bp 확대"
        detail = f"5일 만에 {config.HY_SPREAD_5D_BP_THRESHOLD}bp 이상 벌어졌습니다. 주식 하락보다 먼저 나타날 때가 있어 조기경보로 봅니다."

    return Signal(level, _icon(level), headline, detail)


def interpret_vix(latest: float) -> Signal:
    if _invalid(latest) or latest < 0:
        return _missing()
    if latest < config.VIX_LEVELS["safe"]:
        return Signal("safe", _icon("safe"), f"{latest:.2f} — 매우 낮음",
                      "변동성이 매우 낮은 구간입니다. 시장이 방심한 상태일 수 있어 오히려 분위기가 바뀌는 때를 조심해서 봅니다.")
    if latest < config.VIX_LEVELS["warning"]:
        return Signal("neutral", _icon("neutral"), f"{latest:.2f} — 정상",
                      "장기 평균(약 19–20) 부근의 정상적인 변동성 수준입니다.")
    if latest < config.VIX_LEVELS["danger"]:
        return Signal("watch", _icon("watch"), f"{latest:.2f} — 경계",
                      "투자자들이 하락에 대비하는 비용을 높게 내기 시작한 구간입니다. 우려가 형성되는 단계입니다.")
    if latest < 40:
        return Signal("danger", _icon("danger"), f"{latest:.2f} — 공포",
                      "공포 영역입니다. 주식시장의 단기 급락이나 큰 경제 충격이 진행 중일 수 있습니다.")
    return Signal("danger", _icon("danger"), f"{latest:.2f} — 패닉",
                  "패닉 영역(40 이상)입니다. 과거 2008년·2020년 같은 위기 국면에서 나타났습니다.")


def interpret_move(latest: float) -> Signal:
    if _invalid(latest) or latest < 0:
        return _missing()
    if latest < config.MOVE_LEVELS["safe"]:
        return Signal("safe", _icon("safe"), f"{latest:.2f} — 낮음",
                      "채권시장 변동성이 낮습니다. 금리 경로에 대한 시장의 생각이 안정적입니다.")
    if latest < config.MOVE_LEVELS["warning"]:
        return Signal("neutral", _icon("neutral"), f"{latest:.2f} — 정상",
                      "정상 범위. 금리 변동성이 평균 수준입니다.")
    if latest < config.MOVE_LEVELS["danger"]:
        return Signal("watch", _icon("watch"), f"{latest:.2f} — 경계",
                      "채권시장 불안이 커지고 있습니다. 통화정책의 불확실성이나 물가 우려가 반영되는 구간입니다.")
    return Signal("danger", _icon("danger"), f"{latest:.2f} — 채권시장 스트레스",
                  f"{config.MOVE_LEVELS['danger']:g} 이상은 2022–2023년 SVB 사태 때처럼 채권시장 스트레스가 심한 구간입니다. "
                  "금리 충격이 주식과 신용시장으로 번질 위험이 있습니다.")


def on_same_dates(a: pd.DataFrame, b: pd.DataFrame, rows: int = 1):
    """두 계열에 모두 값이 있는 날만 남긴다. 발표가 하루씩 어긋나도 같은 기간끼리 비교하기 위해서다.

    겹치는 날이 rows보다 적거나 한쪽이 7일 넘게 뒤처졌으면 None.
    """
    if a.empty or b.empty:
        return None
    a, b = (df[["date", "value"]].dropna().drop_duplicates("date", keep="last") for df in (a, b))
    if a.empty or b.empty:
        return None
    both = a.merge(b, on="date", suffixes=("_a", "_b")).sort_values("date")
    latest = max(a["date"].max(), b["date"].max())
    if len(both) < rows or latest - both["date"].iloc[-1] > pd.Timedelta(days=7):
        return None
    return both.set_index("date")


def combine_rates(y, h):
    """10년물과 HY 스프레드를 두 지표가 모두 나온 날끼리 맞춰 종합한다."""
    both = on_same_dates(y, h)
    days = []
    if both is not None:
        # 어느 한쪽에라도 자료가 있는 거래일로 5거래일 전을 센다. 월말 주말 값은 거래일이 아니다.
        days = sorted(d for d in set(y["date"]) | set(h["date"])
                      if d <= both.index[-1] and is_session(d.date()))[-6:]
    # 5거래일 전이 채권시장만 쉰 날(콜럼버스 데이 등)이면 바로 앞의 공통된 날과 견준다.
    start = [d for d in both.index if d <= days[0]][-1:] if len(days) == 6 else []
    if not start or days[0] - start[0] > pd.Timedelta(days=4):
        return Signal("neutral", _icon("neutral"), "판단 보류", "두 지표의 같은 기간 자료가 필요합니다.")
    # 그날 값과 기준일 값만으로 변동을 낸다. 그 사이의 빈칸은 상관없다.
    ten, hy = (both[c].loc[start * 5 + [both.index[-1]]] for c in ("value_a", "value_b"))
    return combine(interpret_10y(ten), interpret_hy_spread(hy),
                   _five_day_change_bp(ten), _five_day_change_bp(hy))


def combine(yield_sig: Signal, hy_sig: Signal,
            yield_change_bp: Optional[float],
            hy_change_bp: Optional[float]) -> Signal:
    if _invalid(yield_change_bp) or _invalid(hy_change_bp):
        return _missing()
    yc = round(yield_change_bp, 8)
    hc = round(hy_change_bp, 8)

    if yc >= config.YIELD_5D_BP_THRESHOLD and hc >= config.HY_SPREAD_5D_BP_THRESHOLD:
        return Signal(
            "danger", _icon("danger"),
            "강한 위험 — 금리·스프레드 동시 상승",
            f"5일 동안 금리는 {yc:.0f}bp, 신용 스프레드는 {hc:.0f}bp 올랐습니다. "
            "긴축이나 스태그플레이션 우려가 함께 작동할 때의 모습으로, 주식과 신용 양쪽에 좋지 않습니다.",
        )
    if yc <= -config.YIELD_5D_BP_THRESHOLD and hc >= config.HY_SPREAD_5D_BP_THRESHOLD:
        return Signal(
            "danger", _icon("danger"),
            "침체 우려 — 금리 하락 + 스프레드 상승",
            f"5일 동안 금리는 {abs(yc):.0f}bp 내리고 신용 스프레드는 {hc:.0f}bp 올랐습니다. "
            "국채 쏠림과 신용 악화가 함께 나타나는, 경기 침체기에 자주 보이는 모습입니다.",
        )

    levels = ["safe", "neutral", "watch", "danger"]
    rank = max(levels.index(yield_sig.level), levels.index(hy_sig.level))
    worst = levels[rank]
    headlines = {
        "safe": "안전 — 시장 안정",
        "neutral": "보통 — 중립적 시장 상황",
        "watch": "경계 — 신용/금리 일부 불안",
        "danger": "위험 — 명확한 경고 신호",
    }
    return Signal(worst, _icon(worst), headlines[worst], "10년물과 HY 스프레드 신호를 종합한 결과입니다.")


CURVE_CAVEAT = ("과거 미국 경기침체에 약 6–24개월 앞서 나타났지만, 2022–2024년의 역대 최장 역전 뒤에는 "
                "침체가 오지 않아 시점을 맞히는 도구로는 한계가 있습니다.")


def curve_date(two, three):
    """두 금리차를 함께 계산하는 날. 계산할 수 없으면 None."""
    both = on_same_dates(two, three)
    return None if both is None else both.index[-1]


def curve_from_frames(two, three):
    if two.empty or three.empty:
        return interpret_yield_curve(pd.Series(dtype=float), pd.Series(dtype=float))
    end = curve_date(two, three)
    if end is None:
        return Signal("neutral", _icon("neutral"), "판단 보류", "두 금리차의 기준일이 크게 다릅니다.")
    # 역전 일수는 각 금리차의 관측 이력으로 따로 센다.
    return interpret_yield_curve(*(df[df["date"] <= end].set_index("date")["value"] for df in (two, three)))


def interpret_yield_curve(t10y2y: pd.Series, t10y3m: pd.Series) -> Signal:
    def valid(series):
        s = series.replace([float("inf"), -float("inf")], float("nan")).dropna()
        return s[~s.index.duplicated(keep="last")].sort_index()
    s2, s3 = valid(t10y2y), valid(t10y3m)
    if s2.empty or s3.empty:
        return Signal("neutral", _icon("neutral"), "데이터 없음", "FRED 응답을 받지 못했습니다.")
    if isinstance(s2.index, pd.DatetimeIndex) and isinstance(s3.index, pd.DatetimeIndex) and s2.index[-1] != s3.index[-1]:
        return Signal("neutral", _icon("neutral"), "판단 보류", "두 금리차의 기준일이 다릅니다.")
    now2, now3 = float(s2.iloc[-1]), float(s3.iloc[-1])
    values = f"10Y-2Y {now2:+.2f}%p · 10Y-3M {now3:+.2f}%p"

    if now2 < 0 and now3 < 0:
        return Signal("watch", _icon("watch"), f"장단기 금리 역전 ({values})",
                      "단기 금리가 장기 금리보다 높은 상태입니다. " + CURVE_CAVEAT)
    if now2 < 0 or now3 < 0:
        leg = "10Y-2Y" if now2 < 0 else "10Y-3M"
        note = " 10Y-3M은 뉴욕 연은 침체 확률 모델이 쓰는 지표입니다." if leg == "10Y-3M" else ""
        return Signal("watch", _icon("watch"), f"{leg}만 역전 ({values})",
                      f"두 금리차 중 {leg}만 음수입니다.{note} " + CURVE_CAVEAT)

    # 음수인 날의 수를 세므로 연속 기간이나 해소 시점은 단정하지 않는다.
    lookback = config.YIELD_CURVE_LOOKBACK_DAYS
    recently = [name for name, s in (("10Y-2Y", s2), ("10Y-3M", s3)) if int((s.tail(lookback) < 0).sum()) >= 20]
    if recently:
        return Signal("watch", _icon("watch"), f"최근 1년 안에 역전됐다가 풀림 ({values})",
                      f"최근 1년 동안 {'·'.join(recently)} 금리차가 음수인 날이 20일 이상이었고 지금은 음수가 아닙니다. "
                      "과거 경기침체는 역전 자체보다 역전이 풀린 시점 전후에 시작된 경우가 많아 주의가 필요합니다.")
    if now2 == 0 or now3 == 0:
        return Signal("neutral", _icon("neutral"), f"금리차 0 포함 ({values})",
                      "금리차가 0이면 두 금리가 같습니다. 음수일 때만 역전입니다.", valid_neutral=True)
    return Signal("safe", _icon("safe"), f"정상 — 우상향 곡선 ({values})",
                  "장기 금리가 단기 금리보다 높은 정상적인 모양입니다. 채권시장이 경기 침체를 가격에 반영하지 않고 있습니다.")


SAHM_DEFINITION = "실업률 3개월 평균이 직전 12개월 동안의 3개월 평균 최저치보다 얼마나 올랐는지"


def interpret_sahm(series: pd.Series) -> Signal:
    if series.empty or _invalid(series.iloc[-1]):
        return _missing()
    v = float(series.iloc[-1])
    limit = config.SAHM_LEVELS["danger"]
    if v >= config.SAHM_LEVELS["danger"]:
        return Signal("danger", _icon("danger"), f"{v:.2f}%p — 침체 신호 발동",
                      f"{SAHM_DEFINITION}가 {limit:g}%p 이상입니다. 1970년 이후 거의 모든 미국 경기침체 초기에 나타난 "
                      "신호지만, 2024년 7–9월에는 침체 없이 발동한 적이 있어 다른 지표와 함께 봐야 합니다.")
    if v >= config.SAHM_LEVELS["watch"]:
        return Signal("watch", _icon("watch"), f"{v:.2f}%p — 경계",
                      f"{SAHM_DEFINITION}가 경계 구간에 있습니다. {limit:g}%p에 닿으면 경기침체 신호로 봅니다.")
    return Signal("safe", _icon("safe"), f"{v:.2f}%p — 안정",
                  f"실업률 급등 신호가 없습니다 ({SAHM_DEFINITION}; {limit:g}%p 이상이면 침체 신호).")


def combine_cycle(curve_sig: Signal, sahm_sig: Signal) -> Signal:
    levels = ["safe", "neutral", "watch", "danger"]
    worst = levels[max(levels.index(curve_sig.level), levels.index(sahm_sig.level))]
    headlines = {
        "safe": "침체 신호 없음",
        "neutral": "판단 보류 — 데이터 부족",
        "watch": "둔화 조짐 — 주의",
        "danger": "경기침체 신호",
    }
    if worst == "neutral" and all(s.valid_neutral for s in (curve_sig, sahm_sig) if s.level == "neutral"):
        headlines["neutral"] = "중립 — 금리차 0 포함"
    return Signal(worst, _icon(worst), headlines[worst],
                  "장단기 금리차(채권시장의 경기 전망)와 삼의 법칙(고용 악화 속도)을 종합한 결과입니다.")
