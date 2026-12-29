"""서비스 클라이언트를 가져오지 않고 메모리 안의 가짜 자료만 사용한다."""
from functools import lru_cache
import socket
import sys
from types import ModuleType

import pytest
import requests


def blocked(*args, **kwargs):
    pytest.fail("시험에서 외부 요청을 시도했습니다.")


def cache_data(**options):
    def decorate(fn):
        cached = lru_cache(maxsize=options.get("max_entries", 64))(fn)
        cached.clear = cached.cache_clear
        return cached
    return decorate


st = ModuleType("streamlit")
st.cache_data = cache_data
st.secrets = {}
yf = ModuleType("yfinance")
yf.Ticker = yf.download = blocked
sys.modules.update(streamlit=st, yfinance=yf)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import config
    import data_fetch as data
    import smtplib
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    monkeypatch.setattr(smtplib, "SMTP_SSL", blocked)
    for name in ("get_fred_api_key", "get_gemini_api_key", "get_gemini_model", "get_app_password"):
        monkeypatch.setattr(config, name, lambda: "")
    for name in dir(data):
        if name.startswith("_cached_"):
            getattr(data, name).clear()
    data._fail_memo.clear()
    data._partial_memo.clear()
    monkeypatch.setattr(data.time, "sleep", lambda _: None)
