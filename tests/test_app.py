"""Arayüz yardımcılarının testleri (app.py). Streamlit sunucusu açılmaz: modül yalın içe aktarılır.
Çalıştırma: python tests/test_app.py"""
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("PARTNER_JOBS_DIR", None)
os.environ.pop("PARTNER_CACHE", None)
os.environ["PARTNER_SMTP_CONFIG"] = os.path.join(tempfile.gettempdir(), "partner-test-yok", "smtp.conf")
logging.disable(logging.WARNING)  # yalın içe aktarmada Streamlit'in "ScriptRunContext yok" uyarıları

import app  # noqa: E402
from fulltext import PoliteFetcher  # noqa: E402


def _state(fetcher):
    return {"oa": {}, "results": {}, "fetcher": fetcher}


def test_retry_button_resets_give_up_but_keeps_the_fetcher():
    fetcher = PoliteFetcher(min_interval=0, give_up_after=1)
    fetcher._tries["slow.example"] = [5, 0]          # ilk turda geçici hatalarla bırakılmış site
    fetcher._delay["slow.example"] = 3.0
    state = _state(fetcher)
    app._start_job([], state, retry=True)
    assert state["fetcher"] is fetcher and not fetcher.given_up("slow.example")
    assert fetcher._delay["slow.example"] == 3.0     # kibarlık bilgisi korunur


def test_normal_start_keeps_give_up_counters():
    fetcher = PoliteFetcher(min_interval=0, give_up_after=1)
    fetcher._tries["shut.example"] = [5, 0]
    app._start_job([], _state(fetcher))
    assert fetcher.given_up("shut.example")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
