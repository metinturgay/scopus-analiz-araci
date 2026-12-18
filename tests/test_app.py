"""Arayüz yardımcılarının testleri (app.py). Streamlit sunucusu açılmaz: modül yalın içe aktarılır.
Çalıştırma: python tests/test_app.py"""
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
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


def test_tab3_uses_24_threads_and_known_authors_from_cache():
    import shutil
    from pathlib import Path

    import pandas as pd
    import cache as cache_mod
    from test_fulltext import ROW
    from scopus_parser import extract_contacts
    assert app.JOB_WORKERS == 24
    papers = pd.DataFrame([ROW])
    contacts = extract_contacts(papers)
    root = Path(tempfile.mkdtemp(prefix="partner-app-"))
    real = app._shared_cache
    try:
        store = cache_mod.FulltextCache(root / "fulltext.sqlite")
        store.put_author_emails({"3": "wchen@zju.edu.cn"})
        app._shared_cache = lambda: store
        state = {}
        app._known_authors(papers, contacts, state)
        assert state["previous"]["E-posta"].tolist() == ["wchen@zju.edu.cn"]
        assert "3" in state["known_ids"] and "2" in state["known_ids"]        # önbellek + CSV'deki sorumlu yazar
        assert len(state["listed"]) == len(contacts) + 1
        app._shared_cache = lambda: None                                      # Streamlit Cloud: önbellek yok
        state = {}
        app._known_authors(papers, contacts, state)
        assert state["previous"] is None and state["known_ids"] == frozenset({"2"})
    finally:
        app._shared_cache = real
        shutil.rmtree(root)


def test_message_when_nothing_is_left_to_query():
    from report import MODE_ALL, MODE_SELECT
    assert "DOI yok" in app._nothing_to_query(0, True, {"mode": MODE_ALL, "selected": set()})
    assert "en az bir ülke seçin" in app._nothing_to_query(5, True, {"mode": MODE_SELECT, "selected": set()})
    msg = app._nothing_to_query(1234, True, {"mode": MODE_SELECT, "selected": {"Spain"}})
    assert "Ön süzgeçten geçen makale yok: 1.234 makalenin" in msg and "düğmeyi kapatıp" in msg


def test_file_table_lists_reached_files_with_paper_counts():
    from types import SimpleNamespace as F
    files = [F(name="a.csv", size=210_400_000, file_id="1"), F(name="b.csv", size=185_600_000, file_id="2")]
    before = app.file_table(files)
    assert before.columns.tolist() == ["Dosya", "Boyut (MB)"] and before["Boyut (MB)"].tolist() == [210.4, 185.6]
    after = app.file_table(files, {"1": 12345})
    assert after["Makale"].tolist() == ["12.345", "okunamadı"]


def test_author_search_bumps_revision_even_with_same_row_count():
    """people_for anahtarı satır sayısına değil sayaca bağlı: aynı sayıda farklı satır da listeyi yeniler."""
    import types

    import pandas as pd
    calls = []
    fake_st = types.SimpleNamespace(
        subheader=lambda *a, **k: None, caption=lambda *a, **k: None, button=lambda *a, **k: True,
        empty=lambda: types.SimpleNamespace(caption=lambda *a, **k: None), rerun=lambda: None)

    def fake_enrich(papers, f, known, so_far, net, cache, progress=None, limit=None):
        calls.append(limit)
        rows = pd.DataFrame({"E-posta": [f"kisi{len(calls)}@uni.edu"], "Scopus Yazar ID": ["9"]})
        return rows, {"hedef": 1, "orcid": 1, "cross": 0, "not": ""}

    real = app.st, app.enrich_authors, app._shared_cache
    app.st, app.enrich_authors, app._shared_cache = fake_st, fake_enrich, lambda: None
    try:
        state = {"listed": pd.DataFrame({"E-posta": ["a@b.edu"]}), "known_ids": frozenset()}
        f = {"mode": app.MODE_ALL, "selected": set(), "one_row": True, "keep_corr_only": True}
        app._render_author_search(pd.DataFrame(), f, state, pd.DataFrame(columns=["E-posta"]))
        first = state["enriched_rev"]
        app._render_author_search(pd.DataFrame(), f, state, pd.DataFrame(columns=["E-posta"]))
        assert (first, state["enriched_rev"]) == (1, 2) and len(state["enriched"]) == 1
        assert calls == [app.MAX_TARGETS_BROWSER] * 2
    finally:
        app.st, app.enrich_authors, app._shared_cache = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
