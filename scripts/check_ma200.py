"""3대 지수 200일선 알림 — GitHub Actions에서 매일 미국 장 마감 후 실행.

알림 조건 (지수별, 당일 1회 — 전일 대비 상태 변화로만 발화):
  1. 하향 돌파: 전일 종가 >= 전일 MA200 이고 당일 종가 < 당일 MA200
  2. 상향 돌파: 전일 종가 <= 전일 MA200 이고 당일 종가 > 당일 MA200
  3. 근접 진입: 이격률이 ±BAND_PCT% 밖 → 안으로 진입

발송 수단 (환경변수로 선택, 우선순위 순):
  - ALERT_EMAIL_TO + RESEND_API_KEY        → Resend API (from: onboarding@resend.dev)
  - ALERT_EMAIL_TO + SMTP_USER + SMTP_PASS → Gmail SMTP (앱 비밀번호)
  - (위 둘 다 없으면) GITHUB_TOKEN          → 저장소에 이슈를 만들고 소유자를 담당자로 지정.
    GitHub가 소유자 계정 이메일로 알림 메일을 보내므로 별도 키 없이 동작한다.

기타 환경변수:
  ALERT_STATE_PATH → 지수별로 마지막에 판단한 거래일을 적어 두는 파일. 데이터가 늦거나 실행이
                     빠진 날이 있으면 다음 실행이 그날까지 이어서 판단한다. 휴장일에 돌아도
                     마찬가지다. 없으면 당일만 본다. 비어 있던 거래일은 "recheck"에 적어 두고
                     최근 거래일 안에 채워지면 그 날과 다음 날을 다시 판단한다.
  FORCE_SEND=true  → 이벤트가 없어도 현재 상태 메일 발송 (설정 테스트용)
  DRY_RUN=1        → 메일 대신 stdout 출력 (로컬 테스트용)
"""

import hashlib
import html as html_lib
import json
import os
import re
import smtplib
import sys
import time
from datetime import date, datetime
from math import isfinite
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pandas as pd
import requests
import yfinance as yf

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gemini_client import GeminiError, generate as gemini_generate  # noqa: E402
from market_dates import NY, daily_values, is_session, latest_session, previous_session  # noqa: E402

INDICES = {
    "S&P 500": ("^GSPC", "SPY"),
    "NASDAQ 100": ("^NDX", "QQQ"),
    "Dow Jones": ("^DJI", "DIA"),
}
MA_WINDOW = 200
BAND_PCT = 1.0
RECHECK_SESSIONS = 5  # 빈 거래일이 채워지면 다시 판단하는 범위
ALERT_LABEL = "ma200-alert"

DRY_RUN = os.getenv("DRY_RUN", "") == "1"
FORCE_SEND = os.getenv("FORCE_SEND", "").lower() == "true"


def us_eastern_now():
    return datetime.now(NY)


def latest_session_date():
    """뉴욕 정규장 또는 조기 폐장이 끝난 마지막 거래일."""
    return latest_session(us_eastern_now())


def completed(closes: pd.Series) -> pd.Series:
    """아직 마감하지 않은 날의 값은 종가가 아니므로 뺀다."""
    return daily_values(closes, session=latest_session_date())


def fetch_close_series(primary: str, fallback: str):
    for ticker in (primary, fallback):
        for attempt in range(3):
            try:
                df = yf.Ticker(ticker).history(period="2y", auto_adjust=False)
                closes = completed(df["Close"].dropna())
                if len(closes) >= MA_WINDOW + 1:
                    return closes, ticker
            except Exception:
                pass
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    return None, None


def events_at(closes: pd.Series, ma: pd.Series, i: int) -> list:
    """i번째 거래일에 생긴 이벤트. 바로 앞 거래일과 견준다."""
    if i < 1:
        return []
    c_now, c_prev = float(closes.iloc[i]), float(closes.iloc[i - 1])
    m_now, m_prev = float(ma.iloc[i]), float(ma.iloc[i - 1])
    if not all(isfinite(x) and x > 0 for x in (c_now, c_prev, m_now, m_prev)):
        return []
    gap_now = round((c_now - m_now) / m_now * 100, 10)
    gap_prev = round((c_prev - m_prev) / m_prev * 100, 10)

    events = []
    if c_prev >= m_prev and c_now < m_now:
        events.append("🔴 200일선 하향 돌파")
    if c_prev <= m_prev and c_now > m_now:
        events.append("🟢 200일선 상향 돌파")
    if abs(gap_now) <= BAND_PCT and abs(gap_prev) > BAND_PCT:
        events.append(f"🟡 200일선 ±{BAND_PCT:.0f}% 근접 진입")
    return events


def analyze(name: str, closes: pd.Series, source: str, judged: str = "", recheck: dict = None) -> dict:
    """judged는 지난 실행이 판단한 마지막 거래일(YYYY-MM-DD). 그 뒤 거래일을 본다.

    recheck의 missing은 비어 있던 채 지나간 거래일, sent는 그 뒤에 이미 알린 이벤트다.
    """
    if len(closes) < MA_WINDOW + 1:
        raise ValueError("두 거래일의 이동평균을 계산할 종가가 부족합니다.")
    ma = closes.rolling(MA_WINDOW).mean()
    c_now, m_now = float(closes.iloc[-1]), float(ma.iloc[-1])
    gap_now = (c_now / m_now - 1) * 100

    days, session = [str(d.date()) for d in closes.index], str(latest_session_date())
    events, event_ids = [], []
    # 첫 실행은 마지막 거래일만, 이후에는 두 이동평균을 계산할 수 있는 모든 미처리 날짜를 본다.
    start = len(days) - 1 if not judged else max(MA_WINDOW, closes.index.searchsorted(pd.Timestamp(judged), side="right"))
    if (FORCE_SEND or DRY_RUN) and start == len(days):
        start -= 1
    # 하루가 비었다고 알림을 멈추지 않는다. 달력에 없는 임시 휴장일 수도 있어 바로 앞에 있는 종가와 비교한다.
    for j in range(start, len(days)):
        if closes.index[j - 1].date() != previous_session(closes.index[j].date()):
            print(f"::warning::{name} {days[j]} 직전 거래일 종가가 없어 {days[j - 1]} 종가와 비교합니다.")
    missing, sent = (recheck or {}).get("missing", []), (recheck or {}).get("sent", [])
    filled = set()
    for day in missing:
        if day in days:
            j = days.index(day)
            filled.update(range(j, min(j + 2, len(days))))
    for i in sorted(filled.union(range(start, len(days)))):
        show = i == len(days) - 1 and (FORCE_SEND or DRY_RUN)
        # 이미 판단한 거래일은 다시 알리지 않는다. 시험 발송은 마지막 날 상태를 그대로 보여 준다
        if days[i] <= judged and i not in filled and not show:
            continue
        for e in events_at(closes, ma, i):
            if i in filled and f"{name}|{days[i]}|{e}" in sent and not show:
                continue
            event_ids.append(f"{name}|{days[i]}|{e}")
            # 방금 끝난 장의 일이 아니면 아이콘 다음에 날짜를 넣는다 — 제목은 첫 칸 뒤부터 쓴다
            icon, text = e.split(" ", 1)
            events.append(e if days[i] == session else f"{icon} {days[i]} {text}")

    window = [closes.index[-1].date()]
    while len(window) < RECHECK_SESSIONS:
        window.append(previous_session(window[-1]))
    window = {str(d) for d in window}
    gaps = {day for day in missing if day in window and day not in days}
    # 이번에 처음 판단하는 날 바로 앞의 빈 거래일을 적어 둔다.
    for i in range(start, len(days)):
        day = previous_session(closes.index[i].date())
        while days[i] > judged and str(day) in window and str(day) not in days:
            gaps.add(str(day))
            day = previous_session(day)
    kept = sorted({x for x in sent + event_ids if gaps and x.split("|")[1] > min(gaps)})

    return {
        "recheck": {"missing": sorted(gaps), "sent": kept} if gaps else {},
        "name": name,
        "source": source,
        "close": c_now,
        "ma200": m_now,
        "gap_pct": gap_now,
        "as_of": closes.index[-1].date(),
        "events": events,
        "event_ids": event_ids,
    }


def late(r: dict, results: list) -> bool:
    """다른 지수보다 자료가 하루 이상 늦은 지수."""
    return r["as_of"] < max(x["as_of"] for x in results)


def event_lines(r: dict, results: list) -> list:
    delayed = late(r, results) or r["as_of"] < latest_session_date()
    return r["events"] + ([f"자료 지연 ({r['as_of']} 기준)"] if delayed else [])


def display_name(r: dict) -> str:
    primary = INDICES[r["name"]][0]
    return r["name"] if r["source"] == primary else f"{r['name']} ({r['source']} 대체)"


AI_SYSTEM = """너는 미국 증시 지표를 한국 개인투자자에게 쉽게 설명하는 시장 해설가다.
주어진 JSON 숫자만 근거로 쓰고, 데이터에 없는 뉴스·원인·전망은 지어내지 않는다.
매수/매도 추천, 목표가, 가격 예측은 하지 않는다. 한국어 존댓말(~입니다)로 쓴다."""

AI_PROMPT = """3대 지수의 200일 이동평균선 알림 데이터입니다 (이격률 = 종가가 200일선보다 몇 % 위/아래인지).

{data}

다음 내용을 3~4문장의 한 단락으로 써 주세요. 머리말, 목록, 제목 없이 본문만 씁니다.
1) 이벤트가 있다면 무엇이 일어났는지, 없다면 현재 위치가 어떤지
2) 200일선이 시장에서 보통 어떤 의미로 받아들여지는지 한 문장
3) 다음 며칠간 확인하면 좋은 점 (예: 돌파 후 며칠 유지되는지)"""


def ai_commentary(results: list) -> str:
    """GEMINI_API_KEY가 있으면 AI 해설 한 단락을 만든다. 없거나 실패하면 빈 문자열.

    알림 발송이 AI 때문에 멈추면 안 되므로 어떤 예외도 밖으로 내보내지 않는다.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return ""
    try:
        data = [
            {"지수": display_name(r), "종가": round(r["close"], 2), "200일선": round(r["ma200"], 2),
             "이격률_%": round(r["gap_pct"], 2), "기준일": str(r["as_of"]),
             "이벤트": [e.split(" ", 1)[1] for e in r["events"]]
                      or (f"자료가 늦어 판단하지 않음 ({r['as_of']} 기준)" if late(r, results) else "없음")}
            for r in results
        ]
        return gemini_generate(
            AI_PROMPT.format(data=json.dumps(data, ensure_ascii=False, indent=1)),
            api_key, os.getenv("GEMINI_MODEL", "").strip(), system=AI_SYSTEM,
        )
    except GeminiError as e:
        print(f"::warning::AI 해설 생략 — {e}")
    except Exception as e:
        print(f"::warning::AI 해설 생략 — 예기치 못한 오류 ({type(e).__name__})")
    return ""


def commentary_html(text: str) -> str:
    if not text:
        return ""
    body = html_lib.escape(text)
    body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", body).replace("\n", "<br>")
    return (
        "<div style='margin-top:16px;padding:12px 14px;background:#f3f5f8;border-radius:10px'>"
        "<div style='font-weight:600;margin-bottom:6px'>🤖 AI 해설 (Gemini)</div>"
        f"<div style='color:#2b3140;line-height:1.6'>{body}</div>"
        "<div style='color:#6b7280;font-size:12px;margin-top:6px'>AI가 생성한 해설로 틀릴 수 있으며 투자 권유가 아닙니다.</div>"
        "</div>"
    )


def build_email(results: list, triggered: list, commentary: str = "") -> tuple:
    if triggered:
        headline = " / ".join(
            f"{r['name']}: {', '.join(e.split(' ', 1)[1] for e in r['events'])}"
            for r in triggered
        )
        subject = f"[시장 알림] {headline}"
    else:
        subject = "[시장 알림] 테스트 — 3대 지수 200일선 현황"

    rows = []
    for r in results:
        ev = "<br>".join(event_lines(r, results)) or "—"
        rows.append(
            f"<tr>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e8ee'><b>{display_name(r)}</b></td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e8ee;text-align:right'>{r['close']:,.2f}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e8ee;text-align:right'>{r['ma200']:,.2f}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e8ee;text-align:right'>{r['gap_pct']:+.2f}%</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e8ee'>{ev}</td>"
            f"</tr>"
        )
    as_of = max((r["as_of"] for r in results), default="")
    html = f"""
    <div style="font-family:-apple-system,'Segoe UI','Malgun Gothic',sans-serif;max-width:640px">
      <h2 style="color:#0e131c">📊 3대 지수 200일선 체크 <span style="font-size:14px;color:#6b7280">(기준일 {as_of})</span></h2>
      <table style="border-collapse:collapse;width:100%">
        <tr style="background:#f3f5f8">
          <th style="padding:8px 12px;text-align:left">지수</th>
          <th style="padding:8px 12px;text-align:right">종가</th>
          <th style="padding:8px 12px;text-align:right">MA200</th>
          <th style="padding:8px 12px;text-align:right">이격률</th>
          <th style="padding:8px 12px;text-align:left">이벤트</th>
        </tr>
        {''.join(rows)}
      </table>
      {commentary_html(commentary)}
      <p style="color:#6b7280;font-size:13px">
        돌파/±{BAND_PCT:.0f}% 진입 시에만 발송됩니다 · 정보 제공용, 투자 권유 아님<br>
        대시보드: https://market-dashboard-ver1.streamlit.app
      </p>
    </div>
    """
    return subject, html


def build_markdown(results: list, commentary: str = "") -> str:
    as_of = max((r["as_of"] for r in results), default="")
    lines = [
        f"### 📊 3대 지수 200일선 체크 (기준일 {as_of})",
        "",
        "| 지수 | 종가 | MA200 | 이격률 | 이벤트 |",
        "|---|---:|---:|---:|---|",
    ]
    for r in results:
        ev = "<br>".join(event_lines(r, results)) or "—"
        lines.append(
            f"| **{display_name(r)}** | {r['close']:,.2f} | {r['ma200']:,.2f} "
            f"| {r['gap_pct']:+.2f}% | {ev} |"
        )
    if commentary:
        lines += [
            "",
            "#### 🤖 AI 해설 (Gemini)",
            # GitHub 마크다운도 $...$는 수식, ~...~는 취소선으로 렌더링한다
            commentary.replace("$", "\\$").replace("~", "\\~"),
            "",
            "_AI가 생성한 해설로 틀릴 수 있으며 투자 권유가 아닙니다._",
        ]
    lines += [
        "",
        f"돌파/±{BAND_PCT:.0f}% 진입 시에만 발송됩니다 · 정보 제공용, 투자 권유 아님",
        "대시보드: https://market-dashboard-ver1.streamlit.app",
    ]
    return "\n".join(lines)


def already_sent(api: str, headers: dict, title: str, body: str) -> bool:
    """제목과 기준일이 같은 알림이 이미 있는지. 기록 파일을 못 읽은 실행이 같은 알림을 되풀이하지 않게 한다."""
    head = body.split("\n", 1)[0]  # 기준일이 든 첫 줄
    try:
        r = requests.get(f"{api}/issues", headers=headers, timeout=20,
                         params={"labels": ALERT_LABEL, "state": "all", "per_page": 20})
        if r.status_code != 200:
            raise ValueError("이슈 조회 실패")
        issues = r.json()
        if not isinstance(issues, list):
            raise ValueError("이슈 목록이 아닙니다.")
        marker = next((line for line in body.splitlines() if line.startswith("<!-- ma200:")), "")
        for issue in issues:
            old = issue.get("body") or ""
            if marker and marker in old:
                return True
            if issue.get("title") == title and old.startswith(head):
                return True
        return False
    except (requests.RequestException, ValueError):
        sys.exit("이전 이슈를 확인하지 못했습니다. 다음 실행에서 다시 시도합니다.")


def create_github_issue(title: str, body: str) -> None:
    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    owner = os.getenv("GITHUB_REPOSITORY_OWNER", "") or repo.split("/")[0]
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    api = f"https://api.github.com/repos/{repo}"
    if not FORCE_SEND and already_sent(api, headers, title, body):
        print("같은 알림이 이미 있습니다 — 새로 만들지 않음.")
        return
    try:
        # 라벨이 이미 있으면 422 — 무시해도 된다
        requests.post(
            f"{api}/labels", headers=headers, timeout=20,
            json={"name": ALERT_LABEL, "color": "d12d3a", "description": "200일선 알림"},
        )
    except requests.RequestException as e:
        print(f"::warning::라벨 생성 건너뜀: {e}")
    try:
        r = requests.post(
            f"{api}/issues", headers=headers, timeout=20,
            json={
                "title": title,
                # 소유자 알림 메일은 이 @멘션으로 발생한다 (실측: 알림 사유 reason=mention)
                "body": f"{body}\n\ncc @{owner}",
                "assignees": [owner],
                "labels": [ALERT_LABEL],
            },
        )
    except requests.RequestException as e:
        print(f"::error::GitHub 이슈 생성 실패: {e}")
        sys.exit(1)
    if r.status_code >= 300:
        print(f"::error::GitHub 이슈 생성 실패 ({r.status_code}): {r.text}")
        sys.exit(1)
    print(f"GitHub 이슈 알림 발송 완료 → {r.json().get('html_url')} "
          f"(@{owner} 멘션 — GitHub 알림 메일로 전달, 수 분 지연 가능)")


def write_step_summary(markdown: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")


def send_alert(results: list, triggered: list) -> None:
    commentary = "" if DRY_RUN else ai_commentary(results)
    subject, html = build_email(results, triggered, commentary)
    markdown = build_markdown(results, commentary)

    if DRY_RUN:
        print("=== DRY RUN — 알림 내용 ===")
        print("Subject:", subject)
        print(markdown)
        return

    write_step_summary(markdown)

    # 늦은 지수가 따라오거나 재시도가 다음 날로 넘어가도 실제 이벤트 날짜는 같다.
    ids = sorted(event for row in triggered for event in row.get("event_ids", []))
    same_as = "\n".join(ids) or f"{subject}|{max(str(r['as_of']) for r in results)}"
    if ids and not FORCE_SEND:
        markdown += f"\n\n<!-- ma200:{hashlib.sha256(same_as.encode()).hexdigest()} -->"

    to_addr = os.getenv("ALERT_EMAIL_TO", "")
    has_email_sender = bool(os.getenv("RESEND_API_KEY")) or bool(
        os.getenv("SMTP_USER") and os.getenv("SMTP_PASS"))

    if to_addr and has_email_sender:
        send_email(subject, html, to_addr, "" if FORCE_SEND else same_as)
    elif os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPOSITORY"):
        create_github_issue(subject, markdown)
    else:
        print("::error::발송 수단이 없습니다. GitHub Actions에서 실행하거나 "
              "ALERT_EMAIL_TO + RESEND_API_KEY(또는 SMTP_USER/SMTP_PASS)를 설정하세요.")
        sys.exit(1)


def send_email(subject: str, html: str, to_addr: str, same_as: str = "") -> None:
    """same_as가 같은 메일은 하루 안에 한 번만 나간다 (Resend만)."""
    resend_key = os.getenv("RESEND_API_KEY", "")
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_pass = os.getenv("SMTP_PASS", "")

    if resend_key:
        r = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}",
                     **({"Idempotency-Key": hashlib.sha256(same_as.encode()).hexdigest()} if same_as else {})},
            json={
                "from": "Market Alert <onboarding@resend.dev>",
                "to": [to_addr],
                "subject": subject,
                "html": html,
            },
            timeout=20,
        )
        # 같은 키로 하루 안에 이미 보냈는데 AI 해설 문장만 달라졌을 때 이 오류가 온다. 다시 보내지 않는다.
        if r.status_code == 409 and same_as and "invalid_idempotent_request" in r.text:
            print("같은 메일을 이미 보냈습니다 — 다시 보내지 않음.")
            return
        if not 200 <= r.status_code < 300:
            print(f"::error::Resend 발송 실패 ({r.status_code}): {r.text}")
            sys.exit(1)
        print(f"Resend로 발송 완료 → {to_addr}")
    elif smtp_user and smtp_pass:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = smtp_user
        msg["To"] = to_addr
        msg.attach(MIMEText(html, "html", "utf-8"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
            server.login(smtp_user, smtp_pass)
            if server.sendmail(smtp_user, [to_addr], msg.as_string()):
                sys.exit("메일 수신이 거절됐습니다. 다음 실행에서 다시 시도합니다.")
        print(f"Gmail SMTP로 발송 완료 → {to_addr}")


def load_state() -> dict:
    path = os.getenv("ALERT_STATE_PATH", "")
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        valid = {}
        session = latest_session_date()
        if isinstance(state, dict):
            for name, value in state.items():
                if name not in INDICES or not isinstance(value, str):
                    continue
                try:
                    day = date.fromisoformat(value)
                except ValueError:
                    continue
                if str(day) == value and day <= session and is_session(day):
                    valid[name] = value
            # 옛 기록 파일에는 recheck가 없다.
            saved = state.get("recheck")
            if isinstance(saved, dict):
                recheck = {
                    name: {key: [x for x in value.get(key, []) if isinstance(x, str) and (key != "sent" or x.count("|") == 2)]
                           for key in ("missing", "sent")}
                    for name, value in saved.items() if name in INDICES and isinstance(value, dict)
                    and all(isinstance(value.get(key, []), list) for key in ("missing", "sent"))
                }
                if recheck:
                    valid["recheck"] = recheck
        return valid
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    path = os.getenv("ALERT_STATE_PATH", "")
    if path and not DRY_RUN:
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(temp, path)


def main() -> None:
    state = load_state()
    session = str(latest_session_date())
    # 첫 실행에서 전송이 실패해도 다음 날 다시 확인할 수 있도록 시작점만 먼저 남긴다.
    if any(name not in state for name in INDICES):
        baseline = str(previous_session(date.fromisoformat(session)))
        for name in INDICES:
            state.setdefault(name, baseline)
        save_state(state)
    results = []
    failed = []
    recheck = state.get("recheck", {})
    for name, (primary, fallback) in INDICES.items():
        closes, source = fetch_close_series(primary, fallback)
        if closes is None:
            failed.append(name)
            continue
        # 기록이 없으면 방금 끝난 장부터 본다. 늦게 도착한 이전 종가는 새 소식으로 알리지 않는다.
        as_of = str(closes.index[-1].date())
        judged = state[name]
        try:
            results.append(analyze(name, closes, source, judged, recheck.get(name)))
        except ValueError as exc:
            print(f"::warning::{name} 판단 보류 — {exc}")
            failed.append(name)
            continue
        state[name] = max(judged, as_of)
        if results[-1]["recheck"]:
            state.setdefault("recheck", recheck)[name] = results[-1]["recheck"]
        else:
            recheck.pop(name, None)
            if not recheck:
                state.pop("recheck", None)

    if failed:
        print(f"::warning::데이터 조회 실패: {', '.join(failed)}")
    if not results:
        print("::error::모든 지수 조회 실패 — 알림을 판단할 수 없습니다.")
        sys.exit(1)

    for r in results:
        ev = ", ".join(r["events"]) if r["events"] else "이벤트 없음"
        print(f"{r['name']} ({r['source']}): close={r['close']:,.2f} "
              f"MA200={r['ma200']:,.2f} gap={r['gap_pct']:+.2f}% as_of={r['as_of']} → {ev}")

    stale = [r["name"] for r in results if str(r["as_of"]) < session]
    if len(stale) == len(results):
        print(f"{session} 종가가 없습니다 (휴장일이거나 자료가 늦음). 그 전 거래일까지만 판단합니다.")
    elif stale:
        print(f"::warning::{session} 종가가 아직 없는 지수: {', '.join(stale)}. 다음 실행이 이어서 판단합니다.")

    triggered = [r for r in results if r["events"]]
    if triggered or FORCE_SEND:
        send_alert(results, triggered)
    else:
        print("새로 알릴 내용이 없습니다 — 메일 없음.")

    save_state(state)  # 발송까지 끝난 뒤에 적는다. 실패하면 다음 실행이 다시 알린다


if __name__ == "__main__":
    main()
