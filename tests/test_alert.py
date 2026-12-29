from datetime import date, datetime
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from market_dates import is_session
from scripts import check_ma200 as alert


@pytest.fixture(autouse=True)
def controlled(monkeypatch):
    monkeypatch.setattr(alert, "DRY_RUN", False)
    monkeypatch.setattr(alert, "FORCE_SEND", False)
    monkeypatch.setattr(alert, "us_eastern_now", lambda: datetime(2025, 12, 24, 13))
    monkeypatch.setattr(alert, "ai_commentary", lambda rows: "")
    monkeypatch.setattr(alert, "os", SimpleNamespace(getenv={}.get))


def closes(n=215):
    days = [d for d in pd.bdate_range("2024-12-01", "2025-12-24") if is_session(d.date())]
    return pd.Series(100., index=days[-n:])


@pytest.mark.parametrize("now,day", [
    ("2025-11-27T17:30", "2025-11-26"), ("2025-11-28T12:59", "2025-11-26"),
    ("2025-11-28T13:00", "2025-11-28"), ("2025-12-24T12:59", "2025-12-23"),
    ("2025-12-24T13:00", "2025-12-24"), ("2025-12-25T23:50", "2025-12-24"),
    ("2025-07-03T12:59", "2025-07-02"), ("2025-07-03T13:00", "2025-07-03"),
    ("2026-07-04T23:00", "2026-07-02"), ("2025-04-18T16:00", "2025-04-17"),
    ("2025-06-19T18:00", "2025-06-18"), ("2025-01-09T17:00", "2025-01-08"),
    ("2025-03-07T20:59+00:00", "2025-03-06"), ("2025-03-07T21:00+00:00", "2025-03-07"),
    ("2025-03-10T19:59+00:00", "2025-03-07"), ("2025-03-10T20:00+00:00", "2025-03-10"),
    ("2025-10-31T20:00+00:00", "2025-10-31"), ("2025-11-03T20:59+00:00", "2025-10-31"),
    ("2025-11-03T21:00+00:00", "2025-11-03"), ("2022-01-01T16:00", "2021-12-31")])
def test_market_close(monkeypatch, now, day):
    monkeypatch.setattr(alert, "us_eastern_now", lambda: datetime.fromisoformat(now))
    assert str(alert.latest_session_date()) == day


def test_completed_dates_and_exact_201(monkeypatch):
    s = closes(201)
    s.index = s.index.tz_localize("America/New_York").tz_convert("UTC")
    extra = pd.Series([0, 17, 18, 104], index=pd.to_datetime(["2025-12-23T05:00Z", "2025-12-25T05:00Z",
                       "2025-12-27T05:00Z", "2025-12-24T05:00Z"]))
    raw = pd.concat([s[::-1], extra])
    monkeypatch.setattr(alert.yf, "Ticker", lambda t: SimpleNamespace(history=lambda **kw: raw.to_frame("Close")))
    got, ticker = alert.fetch_close_series("A", "B")
    assert len(got) == 201 and got.iloc[-1] == 104 and ticker == "A"
    assert got.index.is_monotonic_increasing
    monkeypatch.setattr(alert, "us_eastern_now", lambda: datetime(2025, 12, 24, 12, 59))
    assert alert.completed(raw).index[-1].date() == date(2025, 12, 23)


@pytest.mark.parametrize("a,b,event", [(102, 101, "근접"), (98, 99, "근접"), (100, 102, "상향"),
                                     (100, 98, "하향"), (101, 100, ""), (102, 101.001, "")])
def test_event_edges(a, b, event):
    events = alert.events_at(pd.Series([a, b]), pd.Series([100, 100]), 1)
    assert (len(events) == 1 and event in events[0]) if event else events == []
    assert alert.events_at(pd.Series([a, b]), pd.Series([0, 100]), 1) == []


def test_catch_up_all_missed_sessions_and_skip_judged():
    s = closes()
    s.iloc[-9:] = 110
    result = alert.analyze("S&P 500", s, "^GSPC", str(s.index[-10].date()))
    assert len(result["events"]) == 1 and str(s.index[-9].date()) in result["events"][0]
    assert alert.analyze("S&P 500", s, "^GSPC", str(s.index[-1].date()))["events"] == []
    assert not alert.analyze("S&P 500", s, "^GSPC")["events"]
    assert result["ma200"] == pytest.approx(100.45)


def test_missing_day_is_announced_but_does_not_stop_alerts(capsys):
    s = closes()
    s.iloc[-1] = 105
    result = alert.analyze("S&P 500", s.drop(s.index[-2]), "^GSPC", str(s.index[-3].date()))
    assert len(result["events"]) == 1 and "상향" in result["events"][0]
    assert "직전 거래일 종가가 없어" in capsys.readouterr().out
    # 오래전에 하루가 비어 있어도 오늘 판단은 그대로 하고, 다시 경고하지 않는다.
    old = alert.analyze("S&P 500", s.drop(s.index[-60]), "^GSPC", str(s.index[-2].date()))
    assert len(old["events"]) == 1 and "직전 거래일" not in capsys.readouterr().out


def test_delayed_event_date_and_dry_run(monkeypatch):
    s = closes().iloc[:-1]
    s.iloc[-1] = 102
    result = alert.analyze("S&P 500", s, "^GSPC", str(s.index[-2].date()))
    assert "자료 지연 (2025-12-23 기준)" in alert.build_markdown([result])
    assert "자료 지연 (2025-12-23 기준)" in alert.build_email([result], [result])[1]
    ai = Mock()
    monkeypatch.setattr(alert, "ai_commentary", ai)
    monkeypatch.setattr(alert, "DRY_RUN", True)
    alert.send_alert([result], [result])
    ai.assert_not_called()


@pytest.mark.parametrize("content", ["", "{", "[]", "null", '{"S&P 500":"oops"}',
    '{"S&P 500":"9999-01-01"}', '{"S&P 500":"2025-11-27"}', '{"S&P 500":5}'])
def test_empty_or_invalid_state(monkeypatch, content):
    from io import StringIO
    monkeypatch.setattr(alert, "open", lambda *a, **kw: StringIO(content), raising=False)
    assert alert.load_state() == {}


def test_state_preserves_valid_and_atomic_write(monkeypatch):
    from unittest.mock import mock_open
    stream = mock_open(read_data='{"S&P 500":"2025-12-23","Dow Jones":"invalid","bad":"2025-12-22"}')
    replace = Mock()
    monkeypatch.setattr(alert, "open", stream, raising=False)
    monkeypatch.setattr(alert, "os", SimpleNamespace(getenv={"ALERT_STATE_PATH": "state.json"}.get, replace=replace))
    assert alert.load_state() == {"S&P 500": "2025-12-23"}
    alert.save_state({"S&P 500": "2025-12-24"})
    assert stream.call_args.args[:2] == ("state.json.tmp", "w")
    replace.assert_called_once_with("state.json.tmp", "state.json")
    monkeypatch.setattr(alert, "DRY_RUN", True)
    alert.save_state({})
    assert replace.call_count == 1


def reply(code, payload=None):
    return SimpleNamespace(status_code=code, text="가짜 응답", json=lambda: payload)


@pytest.mark.parametrize("route", ["issue", "resend", "smtp"])
def test_failure_retry_next_day_and_no_duplicate(monkeypatch, route):
    state = {}
    monkeypatch.setattr(alert, "load_state", lambda: state.copy())
    monkeypatch.setattr(alert, "save_state", lambda values: state.update(values))
    monkeypatch.setattr(alert, "INDICES", {"S&P 500": ("^GSPC", "SPY")})
    s = closes()
    s.iloc[-1] = 105
    monkeypatch.setattr(alert, "fetch_close_series", lambda *args: (s, "^GSPC"))
    env = {}
    monkeypatch.setattr(alert, "os", SimpleNamespace(getenv=env.get))
    if route == "issue":
        env.update(GITHUB_TOKEN="fake", GITHUB_REPOSITORY="fake/repo")
        monkeypatch.setattr(alert.requests, "get", lambda *a, **kw: reply(200, []))
        post = Mock(side_effect=[reply(422), reply(503), reply(422), reply(201, {"html_url": "fake"})])
        monkeypatch.setattr(alert.requests, "post", post)
    elif route == "resend":
        env.update(ALERT_EMAIL_TO="fake", RESEND_API_KEY="fake")
        post = Mock(side_effect=[reply(409), reply(200)])
        monkeypatch.setattr(alert.requests, "post", post)
    else:
        from contextlib import nullcontext
        env.update(ALERT_EMAIL_TO="fake", SMTP_USER="fake", SMTP_PASS="fake")
        server = Mock()
        post = server.sendmail
        post.side_effect = [{"fake": "거절"}, {}]
        monkeypatch.setattr(alert.smtplib, "SMTP_SSL", lambda *a, **kw: nullcontext(server))
    with pytest.raises(SystemExit):
        alert.main()
    assert state == {"S&P 500": "2025-12-23"}
    monkeypatch.setattr(alert, "us_eastern_now", lambda: datetime(2025, 12, 26, 17))
    s.loc[pd.Timestamp("2025-12-26")] = 105
    alert.main()
    assert state == {"S&P 500": "2025-12-26"}
    alert.main()
    assert post.call_count == (4 if route == "issue" else 2)
    if route == "resend":
        assert len({c.kwargs["headers"]["Idempotency-Key"] for c in post.call_args_list}) == 1
    if route == "issue":
        bodies = [c.kwargs["json"]["body"] for c in post.call_args_list[1::2]]
        assert bodies[0].split("<!-- ma200:")[1] == bodies[1].split("<!-- ma200:")[1]


def test_issue_lookup_must_succeed_and_identical_issue_skipped(monkeypatch):
    monkeypatch.setattr(alert.requests, "get", Mock(side_effect=[
        reply(500), reply(200, [{"title": "이전", "body": "본문\n<!-- ma200:test -->"}]),
        reply(200, [{"title": "같음", "body": "같은 날짜\n본문"}])]))
    post = Mock()
    monkeypatch.setattr(alert.requests, "post", post)
    with pytest.raises(SystemExit):
        alert.create_github_issue("새 제목", "본문")
    alert.create_github_issue("새 제목", "날짜 변경\n<!-- ma200:test -->")
    alert.create_github_issue("같음", "같은 날짜\n본문")
    post.assert_not_called()


def test_same_mail_with_other_wording_counts_as_sent(monkeypatch):
    # AI 해설은 부를 때마다 문장이 달라 같은 키로 다른 내용이 간다. Resend는 이미 보낸 메일이라고 409로 답한다.
    monkeypatch.setattr(alert, "os", SimpleNamespace(getenv={"RESEND_API_KEY": "fake"}.get))
    answer = reply(409)
    monkeypatch.setattr(alert.requests, "post", lambda *a, **kw: answer)
    answer.text = '{"statusCode":409,"name":"invalid_idempotent_request","message":"..."}'
    alert.send_email("제목", "본문", "fake", same_as="같은 알림")
    for name, key in (("concurrent_idempotent_requests", "같은 알림"), ("invalid_idempotent_request", "")):
        answer.text = '{"statusCode":409,"name":"%s"}' % name
        with pytest.raises(SystemExit):
            alert.send_email("제목", "본문", "fake", same_as=key)


def test_gap_still_advances_state(monkeypatch):
    s = closes()
    broken = s.drop(s.index[-2])
    state = {"S&P 500": str(s.index[-3].date())}
    monkeypatch.setattr(alert, "INDICES", {"S&P 500": ("^GSPC", "SPY")})
    monkeypatch.setattr(alert, "load_state", lambda: state.copy())
    monkeypatch.setattr(alert, "save_state", lambda values: state.update(values))
    monkeypatch.setattr(alert, "fetch_close_series", Mock(side_effect=[(broken, "^GSPC"), (s, "^GSPC")]))
    alert.main()
    assert state["S&P 500"] == "2025-12-24"
    alert.main()
    assert state["S&P 500"] == "2025-12-24"


def judge(monkeypatch, state, series):
    """main을 한 번 돌려 알린 이벤트를 돌려준다."""
    sent = []
    monkeypatch.setattr(alert, "INDICES", {"S&P 500": ("^GSPC", "SPY")})
    monkeypatch.setattr(alert, "load_state", lambda: json.loads(json.dumps(state)))
    monkeypatch.setattr(alert, "save_state", lambda values: (state.clear(), state.update(values)))
    monkeypatch.setattr(alert, "fetch_close_series", lambda *args: (series, "^GSPC"))
    monkeypatch.setattr(alert, "send_alert", lambda results, triggered: sent.extend(triggered[0]["event_ids"] if triggered else []))
    alert.main()
    return [(x.split("|")[1], x.split("|")[2].split()[-2]) for x in sent]


def test_filled_session_is_judged_again_with_the_next_day(monkeypatch):
    s = closes()
    s.iloc[-2] = 90
    state = {"S&P 500": str(s.index[-3].date())}
    assert judge(monkeypatch, state, s.drop(s.index[-2])) == []
    assert state["recheck"]["S&P 500"]["missing"] == ["2025-12-23"]
    assert judge(monkeypatch, state, s) == [("2025-12-23", "하향"), ("2025-12-24", "상향"), ("2025-12-24", "근접")]
    assert state == {"S&P 500": "2025-12-24"}
    assert judge(monkeypatch, state, s) == []


def test_recheck_does_not_resend_the_next_day(monkeypatch):
    s = closes()
    s.iloc[-1] = 105
    state = {"S&P 500": str(s.index[-3].date())}
    assert judge(monkeypatch, state, s.drop(s.index[-2])) == [("2025-12-24", "상향")]
    assert judge(monkeypatch, state, s) == []
    assert state == {"S&P 500": "2025-12-24"}


def test_recheck_is_limited_to_recent_sessions(monkeypatch):
    s = closes()
    s.iloc[-8] = 90
    state = {"S&P 500": str(s.index[-9].date())}
    judge(monkeypatch, state, s.drop(s.index[-8]))
    assert "recheck" not in state and judge(monkeypatch, state, s) == []


def test_state_reads_old_and_new_formats(monkeypatch):
    from io import StringIO
    saved = {"S&P 500": "2025-12-23", "recheck": {"S&P 500": {"missing": ["2025-12-22"], "sent": []}}}
    for content in (saved, {"S&P 500": "2025-12-23"}):
        monkeypatch.setattr(alert, "open", lambda *a, **kw: StringIO(json.dumps(content)), raising=False)
        assert alert.load_state() == content
