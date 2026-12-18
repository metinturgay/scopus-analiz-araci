"""Ortak önbellek testleri (cache.py): geçici klasör, ağ yok. Çalıştırma: python tests/test_cache.py"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
os.environ["PARTNER_SMTP_CONFIG"] = os.path.join(tempfile.gettempdir(), "partner-test-yok", "smtp.conf")

from cache import KEEP_BLOCKED, KEEP_OA, KEEP_OA_MISSING, KEEP_OK, FulltextCache, cached_lookup  # noqa: E402
from fulltext import ST_BLOCKED, ST_OK  # noqa: E402

OK = {"doi": "10.1/ok", "status": ST_OK, "source": "PDF", "emails": [("a@x.org", "Ad, A.")], "note": "", "link": "l"}
BLOCKED = {"doi": "10.1/bot", "status": ST_BLOCKED, "source": "", "emails": [], "note": "PDF: HTTP 403", "link": "l"}
TRANSIENT = {"doi": "10.1/tmp", "status": ST_BLOCKED, "source": "", "emails": [], "note": "PDF: zaman aşımı", "link": ""}


def _cache():
    root = Path(tempfile.mkdtemp(prefix="partner-cache-"))
    return root, FulltextCache(root / "cache" / "fulltext.sqlite")


def test_store_and_read_back():
    root, cache = _cache()
    try:
        assert cache.put_results([OK, BLOCKED, TRANSIENT]) == 2          # geçici hata saklanmaz
        got = cache.get_results(["10.1/ok", "10.1/bot", "10.1/tmp", "10.1/yok"])
        assert set(got) == {"10.1/ok", "10.1/bot"}
        assert got["10.1/ok"]["emails"] == [("a@x.org", "Ad, A.")] and got["10.1/ok"]["cached"]
        assert cache.put_results([got["10.1/ok"]]) == 0                  # önbellekten geleni yeniden yazmaz
        if os.name == "posix":
            assert oct(cache.path.stat().st_mode & 0o777) == "0o600"
    finally:
        shutil.rmtree(root)


def test_retention_periods():
    root, cache = _cache()
    try:
        t0 = time.time()
        cache.put_results([OK, BLOCKED], now=t0)
        cache.put_oa({"10.1/ok": {"is_oa": True}}, now=t0)
        later = t0 + KEEP_BLOCKED + 60                                   # 30 gün sonra: engelli düşer
        assert set(cache.get_results(["10.1/ok", "10.1/bot"], now=later)) == {"10.1/ok"}
        assert cache.get_oa(["10.1/ok"], now=t0 + KEEP_OA + 60) == {}     # 90 gün sonra: açık erişim yeniden sorulur
        assert cache.get_results(["10.1/ok"], now=t0 + KEEP_OK + 60) == {}  # 2 yıl sonra: okunan da düşer
        assert cache.purge(now=t0 + KEEP_OK + 60) == 3                   # ve diskten silinir
        assert cache.stats()["okunan"] == 0
    finally:
        shutil.rmtree(root)


def test_cached_lookup_asks_only_missing():
    root, cache = _cache()
    try:
        asked = []

        def lookup(dois, **kw):
            asked.append(list(dois))
            return {d: {"is_oa": True, "pdf_urls": [], "landing": "", "pmcid": ""} for d in dois}

        cached_lookup(["10.1/a", "10.1/b"], lookup, cache)
        oa = cached_lookup(["10.1/a", "10.1/b", "10.1/c"], lookup, cache)
        assert asked == [["10.1/a", "10.1/b"], ["10.1/c"]] and set(oa) == {"10.1/a", "10.1/b", "10.1/c"}
        assert cached_lookup(["10.1/a"], lookup, None) and asked[-1] == ["10.1/a"]   # önbellek kapalı
    finally:
        shutil.rmtree(root)


def test_second_job_reads_nothing_again():
    """Aynı CSV ikinci kez yüklenince hiçbir makale yeniden indirilmez, sonuç aynıdır."""
    import io

    import pandas as pd
    import test_server as ts
    import worker

    root, cache = _cache()
    try:
        bodies = []
        for _ in range(2):
            meta = ts._job(root / "jobs", email=f"kisi{len(bodies)}@selcuk.edu.tr")
            fetcher, box = ts.FakeFetcher(), ts.Outbox()
            assert worker.process(root / "jobs" / meta["id"], fetcher=fetcher, lookup=lambda d, **k: ts.OA,
                                  sender=box, cache=cache) == "done"
            bodies.append((fetcher.calls, box[0].get_body(("plain",)).get_content(),
                           pd.read_excel(io.BytesIO(next(box[0].iter_attachments()).get_content()), sheet_name=None)))
        (calls1, body1, xl1), (calls2, body2, xl2) = bodies
        assert calls1 and calls2 == []                                   # ikinci işte siteye hiç istek yok
        assert "önbellekten geldi" in body2 and "önbellekten" not in body1
        people1, people2 = xl1["Kişiler"].set_index("E-posta"), xl2["Kişiler"].set_index("E-posta")
        assert set(people1.index) == set(people2.index)                  # aynı kişiler
        # İlk işte tam metinden yazara bağlanan adres, ikincide makale hiç sorulmadan yazar kimliğinden gelir
        assert people1.loc["fjgarcia@ual.es", "Kaynak"] == "PubMed Central XML"
        assert people2.loc["fjgarcia@ual.es", "Kaynak"] == "Önceki makaleden (Scopus Yazar ID)"
        assert "Scopus yazar kimliğiyle gelen e-posta (ağ isteği yok): 1" in body2
    finally:
        shutil.rmtree(root)


def test_interrupted_lookup_resumes_by_chunk():
    root, cache = _cache()
    try:
        dois = [f"10.1/{i}" for i in range(5)]
        asked, seen = [], []

        def failing(part, **kw):
            asked.append(list(part))
            if len(asked) == 2:
                raise RuntimeError("yeniden başlatıldı")
            kw["progress"](len(part), len(part), "OpenAlex")
            return {d: {"is_oa": False} for d in part}

        try:
            cached_lookup(dois, failing, cache, progress=lambda d, t, label: seen.append((d, t)), chunk=2)
        except RuntimeError:
            pass
        assert asked == [["10.1/0", "10.1/1"], ["10.1/2", "10.1/3"]] and seen[0] == (1, 5)
        asked.clear()
        oa = cached_lookup(dois, lambda part, **kw: asked.append(list(part)) or {d: {} for d in part}, cache, chunk=2)
        assert asked == [["10.1/2", "10.1/3"], ["10.1/4"]] and len(oa) == 5   # ilk parça yeniden sorulmadı
    finally:
        shutil.rmtree(root)


def test_missing_dois_are_cached_negatively_but_not_returned():
    """OpenAlex/PMC'de olmayan DOI ikinci kez sorulmaz; dönüş sözlüğünde yer almaz (eski sözleşme)."""
    root, cache = _cache()
    try:
        asked = []

        def lookup(dois, **kw):
            asked.append(sorted(dois))
            return {d: {"is_oa": True} for d in dois if d.endswith("var")}

        dois = ["10.1/var", "10.1/yok1", "10.1/yok2"]
        first = cached_lookup(dois, lookup, cache)
        second = cached_lookup(dois, lookup, cache)
        assert first == second == {"10.1/var": {"is_oa": True}}
        assert asked == [["10.1/var", "10.1/yok1", "10.1/yok2"]]       # ikinci çağrıda hiç sorulmadı
        assert cache.get_oa(dois) == {"10.1/var": {"is_oa": True}}      # negatif kayıt bilgi gibi dönmez
        absent = set()
        cache.get_oa(dois, missing=absent)
        assert absent == {"10.1/yok1", "10.1/yok2"}
        stats = cache.stats()
        assert stats["açık erişim bilgisi"] == 1 and stats["bulunamayan DOI"] == 2
    finally:
        shutil.rmtree(root)


def test_failed_requests_are_not_cached_as_missing():
    """İsteği başarısız olan DOI (ağ hatası) 'bulunamadı' diye 30 gün saklanmaz; sonraki iş yeniden sorar."""
    root, cache = _cache()
    try:
        asked = []

        def flaky(dois, failed=None, **kw):
            asked.append(sorted(dois))
            if failed is not None and len(asked) == 1:
                failed.update(d for d in dois if d.endswith("hata"))
            return {}

        dois = ["10.1/hata", "10.1/yok"]
        assert cached_lookup(dois, flaky, cache) == {}
        assert cached_lookup(dois, flaky, cache) == {}
        assert asked == [["10.1/hata", "10.1/yok"], ["10.1/hata"]]      # yalnız başarısız olan yeniden soruldu
    finally:
        shutil.rmtree(root)


def test_missing_records_expire_after_30_days_and_are_purged():
    root, cache = _cache()
    try:
        t0 = time.time()
        cache.put_oa({"10.1/var": {"is_oa": False}}, now=t0, missing=["10.1/yok"])
        absent = set()
        cache.get_oa(["10.1/yok"], now=t0 + KEEP_OA_MISSING - 60, missing=absent)
        assert absent == {"10.1/yok"}
        absent.clear()
        cache.get_oa(["10.1/yok"], now=t0 + KEEP_OA_MISSING + 60, missing=absent)
        assert absent == set()                                           # 30 gün sonra yeniden sorulur
        assert cache.purge(now=t0 + KEEP_OA_MISSING + 60) == 1           # yalnız negatif kayıt silindi
        assert cache.get_oa(["10.1/var"], now=t0 + KEEP_OA_MISSING + 60) == {"10.1/var": {"is_oa": False}}
        assert cache.purge(now=t0 + KEEP_OA + 60) == 1                   # bulunan bilgi 90 günde
    finally:
        shutil.rmtree(root)


def test_author_emails_are_kept_two_years_and_purged():
    root, cache = _cache()
    try:
        now = time.time()
        assert cache.put_author_emails({"57190000001": "A@X.org", "": "y@x.org", "3": "not-an-email"}, now=now) == 1
        assert cache.get_author_emails(["57190000001", "999"], now=now) == {"57190000001": "a@x.org"}
        cache.put_author_emails({"57190000001": "new@x.org"}, now=now + 10)        # yeni adres eskisinin yerine
        assert cache.get_author_emails(["57190000001"], now=now + 10) == {"57190000001": "new@x.org"}
        late = now + 10 + KEEP_OK + 1
        assert cache.get_author_emails(["57190000001"], now=late) == {}             # süresi dolan okunmaz
        assert cache.stats()["yazar kimliği"] == 1
        cache.purge(now=late)                                                     # ve silinir
        assert cache.stats()["yazar kimliği"] == 0
    finally:
        shutil.rmtree(root)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, "->", repr(exc))
    sys.exit(1 if failed else 0)
