"""fulltext.py testleri: uydurma veriler, ağ yok. Çalıştırma: python tests/test_fulltext.py"""
import io
import urllib.error
import urllib.parse
import urllib.request
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cache import cacheable  # noqa: E402
from fulltext import (  # noqa: E402
    MAX_REDIRECTS, ROBOTS_REASON, SKIPPED_REASON, reason_kind,
    fetch_pmc_emails, lookup_open_access, pmc_ids_for, split_pmc_articleset,
    SOURCE_FULLTEXT, SOURCE_PMC, ST_BLOCKED, ST_CLOSED, ST_OK, Fetched, PoliteFetcher, assign_owner, emails_from_jats,
    emails_from_text, find_doi, fulltext_contacts, match_title, normalize_doi, parse_landing_page, process_paper,
)
from scopus_parser import (  # noqa: E402
    MATCH_TEXT_AUTHOR, MATCH_TEXT_ONLY, deduplicate, extract_contacts, parse_authors,
)

ROW = {
    "Authors": "García-López, F.J.; Smith, J.; Chen, W.; Ma, J.",
    "Author full names": "García-López, Francisco Javier (1); Smith, John (2); Chen, Wei (3); Ma, Jun (4)",
    "Authors with affiliations": ("García-López, Francisco Javier, Universidad de Almería, Almería, Spain; "
                                  "Smith, John, University of Leeds, Leeds, United Kingdom; "
                                  "Chen, Wei, Zhejiang University, Hangzhou, China; "
                                  "Ma, Jun, Peking University, Beijing, China"),
    "Correspondence Address": "J. Smith; University of Leeds, Leeds, United Kingdom; email: j.smith@leeds.ac.uk",
    "Title": "Irrigation and food security under drought", "Year": "2024",
    "DOI": "10.1000/ABC.123", "EID": "2-s2.0-1",
}
AUTHORS = parse_authors(ROW)


def test_emails_from_text_handles_hints_groups_and_publisher_addresses():
    text = ("E-mail addresses: fjgarcia@ual.es (F.J. García-López), wchen@zju.edu.cn (W. Chen).\n"
            "{ma.jun, other}@pku.edu.cn\nPermissions: permissions@elsevier.com  editor@journal.org\n"
            "j.smith @ leeds.ac.uk")
    found = dict(emails_from_text(text))
    assert found["fjgarcia@ual.es"] == "F.J. García-López"
    assert found["wchen@zju.edu.cn"] == "W. Chen"
    assert "ma.jun@pku.edu.cn" in found and "other@pku.edu.cn" in found
    assert "j.smith@leeds.ac.uk" in found
    assert "permissions@elsevier.com" not in found and "editor@journal.org" not in found


def test_assign_owner_uses_hint_and_local_part():
    assert assign_owner("fjgarcia@ual.es", AUTHORS, "F.J. García-López") == 0
    assert assign_owner("fjgarcia@ual.es", AUTHORS) == 0          # bileşik soyadının parçası
    assert assign_owner("jsmith@leeds.ac.uk", AUTHORS) == 1       # baş harf + soyadı
    assert assign_owner("wei.chen@zju.edu.cn", AUTHORS) == 2
    assert assign_owner("lab-office@pku.edu.cn", AUTHORS) is None  # kimseye benzemiyor
    assert assign_owner("x@y.org", AUTHORS, "Chen, Wei") == 2  # "Soyadı, Ad" ipucu


def test_assign_owner_does_not_guess_between_two_matches():
    authors = parse_authors({"Authors": "Chen, W.; Chen, L.",
                             "Author full names": "Chen, Wei (1); Chen, Li (2)"})
    assert assign_owner("chen@x.edu", authors) is None
    assert assign_owner("wei.chen@x.edu", authors) == 0


def test_jats_maps_emails_to_contributors():
    xml = """<article><front><article-meta><contrib-group>
      <contrib contrib-type="author"><name><surname>Smith</surname><given-names>John</given-names></name>
        <xref ref-type="corresp" rid="c1"/></contrib>
      <contrib contrib-type="author"><name><surname>Chen</surname><given-names>Wei</given-names></name>
        <email>wchen@zju.edu.cn</email></contrib>
      <contrib contrib-type="editor"><name><surname>Ed</surname></name><email>ed@journal.org</email></contrib>
    </contrib-group><author-notes><corresp id="c1">Correspondence: j.smith@leeds.ac.uk</corresp></author-notes>
    </article-meta></front></article>"""
    found = dict(emails_from_jats(xml))
    assert found["j.smith@leeds.ac.uk"] == "Smith, John"
    assert found["wchen@zju.edu.cn"] == "Chen, Wei"
    assert found["ed@journal.org"] == ""  # editör adı yazara bağlanmaz


def test_landing_page_meta_tags():
    html = """<html><head>
      <meta name="citation_author" content="Smith, John"><meta name="citation_author_email" content="js@leeds.ac.uk">
      <meta name="citation_author" content="Chen, Wei">
      <meta name="citation_pdf_url" content="/article/123.pdf"></head>
      <body><a href="mailto:wchen@zju.edu.cn?subject=hi">mail</a></body></html>"""
    emails, pdf = parse_landing_page(html)
    assert dict(emails) == {"js@leeds.ac.uk": "Smith, John", "wchen@zju.edu.cn": ""}
    assert pdf == "/article/123.pdf"


def test_doi_helpers_and_title_match():
    assert normalize_doi("https://doi.org/10.1000/ABC.123.") == "10.1000/abc.123"
    assert find_doi("Published online. DOI: 10.1000/abc.123, received 2024") == "10.1000/abc.123"
    titles = {"10.1/a": "Irrigation and food security under drought", "10.1/b": "Another paper title on soils"}
    assert match_title("Journal X\nIrrigation and Food Security\nunder Drought\nJ. Smith", titles) == "10.1/a"
    assert match_title("Nothing here", titles) == ""


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, kind):
        self.calls.append((url, kind))
        return self.answers.get(url, Fetched(False, reason="HTTP 403"))


def test_process_paper_statuses():
    closed = process_paper("10.1/x", {"is_oa": False, "pdf_urls": [], "landing": "", "pmcid": ""}, FakeFetcher({}))
    assert closed["status"] == ST_CLOSED

    info = {"is_oa": True, "pdf_urls": ["https://pub.example/a.pdf"], "landing": "https://pub.example/a", "pmcid": ""}
    blocked = process_paper("10.1/x", info, FakeFetcher({}))
    assert blocked["status"] == ST_BLOCKED and "403" in blocked["note"]
    assert blocked["link"] == "https://pub.example/a.pdf"

    fetcher = FakeFetcher({})
    info_pmc = dict(info, pmcid="PMC123", pmc_emails=[["ma@pku.edu.cn", "Ma"]])
    ok = process_paper("10.1/x", info_pmc, fetcher)
    assert ok["status"] == ST_OK and ok["source"] == SOURCE_PMC and ok["emails"] == [("ma@pku.edu.cn", "Ma")]
    assert fetcher.calls == []                                   # PMC'den hazır geldi: siteye istek yok

    # PMC'de e-posta yok: PDF denenir; NCBI'nin robots.txt ile kapalı bağlantıları hiç denenmez
    fetcher = FakeFetcher({})
    info_empty = {"is_oa": True, "pmcid": "PMC9", "pmc_emails": [], "landing": "",
                  "pdf_urls": ["https://pmc.ncbi.nlm.nih.gov/articles/PMC9/pdf/x.pdf", "https://pub.example/b.pdf"]}
    res = process_paper("10.1/y", info_empty, fetcher)
    assert [u for u, _ in fetcher.calls] == ["https://pub.example/b.pdf"]
    assert res["status"] == ST_OK and res["source"] == SOURCE_PMC and res["emails"] == []


ARTICLESET = (b'<?xml version="1.0"?><!DOCTYPE pmc-articleset><pmc-articleset>'
              b'<article article-type="research-article"><front><article-meta>'
              b'<article-id pub-id-type="pmcid">PMC111</article-id><contrib-group><contrib contrib-type="author">'
              b'<name><surname>Ma</surname><given-names>Li</given-names></name><email>ma@pku.edu.cn</email>'
              b'</contrib></contrib-group></article-meta></front></article>'
              b'<article><front><article-meta><article-id pub-id-type="pmc">222</article-id>'
              b'<author-notes><corresp>Correspondence: k.lee@snu.ac.kr</corresp></author-notes>'
              b'</article-meta></front></article></pmc-articleset>')


def test_pmc_batch_lookup():
    assert set(split_pmc_articleset(ARTICLESET)) == {"PMC111", "PMC222"}
    urls = []

    def get_bytes(url, data=None):
        urls.append((url, data))
        return ARTICLESET

    emails = fetch_pmc_emails(["PMC111", "PMC222", "PMC333"], get_bytes, pause=0)
    assert len(urls) == 1 and "?" not in urls[0][0]                       # POST: kimlikler gövdede
    assert b"id=111%2C222%2C333" in urls[0][1] and b"tool=" in urls[0][1]
    assert emails == {"PMC111": [["ma@pku.edu.cn", "Ma, Li"]], "PMC222": [["k.lee@snu.ac.kr", ""]]}

    def get_json(url):
        if "idconv" in url:
            return {"records": [{"doi": "10.1/A", "pmcid": "PMC111"}, {"requested-id": "10.1/b", "pmcid": "PMC222"},
                                {"requested-id": "10.1/c", "status": "error"}]}
        work = {"doi": "https://doi.org/10.1/c", "open_access": {"is_oa": True},
                "best_oa_location": {"pdf_url": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC333/pdf"}}
        return {"results": [{"doi": "https://doi.org/10.1/a", "open_access": {"is_oa": False}}, work]}

    assert pmc_ids_for(["10.1/a", "10.1/b", "10.1/c"], get_json, pause=0) == {"10.1/a": "PMC111", "10.1/b": "PMC222"}
    oa = lookup_open_access(["10.1/a", "10.1/b", "10.1/c"], get_json, pause=0, get_bytes=get_bytes)
    assert oa["10.1/a"]["is_oa"] and oa["10.1/a"]["pmc_emails"] == [["ma@pku.edu.cn", "Ma, Li"]]  # PMC'de: açık
    assert oa["10.1/b"]["pdf_urls"] == [] and oa["10.1/b"]["pmc_emails"]                       # yalnız PMC'de
    assert oa["10.1/c"]["pmcid"] == "PMC333" and "pmc_emails" not in oa["10.1/c"]              # bağlantıdan bulundu


def test_polite_fetcher_honours_crawl_delay():
    pages = {"https://slow.example/robots.txt": b"User-agent: *\nCrawl-delay: 2\n",
             "https://glacial.example/robots.txt": b"User-agent: *\nCrawl-delay: 120\n",
             "https://slow.example/a.pdf": b"%PDF-1.7", "https://glacial.example/a.pdf": b"%PDF-1.7"}
    fetcher = PoliteFetcher(min_interval=0, opener=lambda req, timeout: _Resp(pages[req.full_url]))
    assert fetcher.get("https://slow.example/a.pdf", "pdf").ok and fetcher._delay["slow.example"] == 2
    glacial = fetcher.get("https://glacial.example/a.pdf", "pdf")
    assert not glacial.ok and "robots" in glacial.reason


class _Resp(io.BytesIO):
    def __init__(self, data, status=200, location=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Location": location} if location else {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_polite_fetcher_respects_robots_and_rejects_challenge_pages():
    pages = {"https://a.example/robots.txt": b"User-agent: *\nDisallow: /private/\n",
             "https://a.example/ok.pdf": b"%PDF-1.7 ...",
             "https://a.example/challenge.pdf": b"<html>Just a moment...</html>"}
    opener = lambda req, timeout: _Resp(pages[req.full_url])  # noqa: E731
    fetcher = PoliteFetcher(min_interval=0, opener=opener)
    assert fetcher.get("https://a.example/ok.pdf", "pdf").ok
    challenge = fetcher.get("https://a.example/challenge.pdf", "pdf")
    assert not challenge.ok and "bot" in challenge.reason
    private = fetcher.get("https://a.example/private/x.pdf", "pdf")
    assert not private.ok and "robots" in private.reason


def test_fulltext_contacts_adds_only_new_emails():
    papers = pd.DataFrame([ROW])
    known = extract_contacts(papers)
    results = {"10.1000/abc.123": {"status": ST_OK, "source": "PDF", "emails": [
        ("j.smith@leeds.ac.uk", ""),            # Scopus'ta zaten var
        ("fjgarcia@ual.es", "F.J. García-López"),
        ("lab-office@pku.edu.cn", ""),
    ]}}
    extra = fulltext_contacts(papers, results, known)
    assert list(extra["E-posta"]) == ["fjgarcia@ual.es", "lab-office@pku.edu.cn"]
    first, second = extra.iloc[0], extra.iloc[1]
    assert first["Eşleşme"] == MATCH_TEXT_AUTHOR and first["Soyad"] == "García-López" and first["Ülke"] == "Spain"
    assert second["Eşleşme"] == MATCH_TEXT_ONLY and second["Ülke"] == "China" and second["Yazar Adı"] == ""
    assert set(extra["Kaynak"]) == {SOURCE_FULLTEXT}


def test_deduplicate_keeps_scopus_row_and_merges_sources():
    papers = pd.DataFrame([ROW])
    known = extract_contacts(papers).assign(Kaynak="Scopus yazışma adresi")
    results = {"10.1000/abc.123": {"status": ST_OK, "source": "PDF", "emails": [("fjgarcia@ual.es", "")]}}
    other = dict(ROW, DOI="10.1000/other", EID="2-s2.0-2", Title="Second paper")
    other_results = {"10.1000/other": {"status": ST_OK, "source": "PDF", "emails": [("j.smith@leeds.ac.uk", "")]}}
    extra = pd.concat([fulltext_contacts(papers, results, known),
                       fulltext_contacts(pd.DataFrame([other]), other_results, known.iloc[0:0])])
    people = deduplicate(pd.concat([known, extra], ignore_index=True)).set_index("E-posta")
    assert people.loc["j.smith@leeds.ac.uk", "Makale Sayısı"] == 2
    assert people.loc["j.smith@leeds.ac.uk", "Kaynak"] == "Scopus yazışma adresi, Makale tam metni"
    assert people.loc["j.smith@leeds.ac.uk", "Eşleşme"] == "Kesin"


def test_polite_fetcher_gives_up_on_persistently_blocking_site():
    pages = {"https://open.example/robots.txt": b"", "https://shut.example/robots.txt": b""}
    for i in range(10):
        pages[f"https://open.example/{i}.pdf"] = b"%PDF-1.7"
        pages[f"https://shut.example/{i}.pdf"] = b"<html>Access denied</html>"
    calls = []

    def opener(req, timeout):
        calls.append(req.full_url)
        return _Resp(pages[req.full_url])

    fetcher = PoliteFetcher(min_interval=0, opener=opener, give_up_after=4, give_up_success=0.25)
    shut = [fetcher.get(f"https://shut.example/{i}.pdf", "pdf") for i in range(10)]
    opened = [fetcher.get(f"https://open.example/{i}.pdf", "pdf") for i in range(10)]
    assert all(r.ok for r in opened)                                     # iyi site etkilenmez
    assert sum(1 for u in calls if u.startswith("https://shut.example/") and u.endswith(".pdf")) == 4
    assert [r.reason for r in shut[4:]] == [SKIPPED_REASON] * 6
    assert fetcher.given_up_hosts() == {"shut.example": (4, 0)}
    assert reason_kind("PDF: " + SKIPPED_REASON) == "site çoğunlukla engelliyor (denenmedi)"
    assert not cacheable({"doi": "x", "status": ST_BLOCKED, "note": "PDF: " + SKIPPED_REASON})
    assert cacheable({"doi": "x", "status": ST_BLOCKED, "note": "PDF: HTTP 403"})


def _site(pages):
    """Sahte ağ: {url: bytes | ("redirect", hedef) | ("http", kod)}. Yanıt verilen adresleri kaydeder."""
    calls = []

    def opener(req, timeout):
        calls.append(req.full_url)
        page = pages.get(req.full_url, b"")
        if isinstance(page, tuple) and page[0] == "redirect":
            return _Resp(b"", status=302, location=page[1])
        if isinstance(page, tuple):
            raise urllib.error.HTTPError(req.full_url, page[1], "hata", {}, None)
        return _Resp(page)
    return opener, calls


def test_doi_redirects_are_judged_by_the_target_site():
    """doi.org bağlantıları hedef yayıncının kurallarıyla ve adına sayılır: engelleyen yayıncı bırakılınca
    açık yayıncıya giden doi.org bağlantıları okunmaya devam eder."""
    pages = {"https://shut.example/robots.txt": b"", "https://open.example/robots.txt": b"User-agent: *\nCrawl-delay: 2\n",
             "https://doi.org/robots.txt": b""}
    for i in range(6):
        pages[f"https://doi.org/10.1/shut{i}"] = ("redirect", f"https://shut.example/{i}.pdf")
        pages[f"https://shut.example/{i}.pdf"] = ("http", 403)
        pages[f"https://doi.org/10.1/open{i}"] = ("redirect", f"/x?u=https://open.example/{i}.pdf")
        pages[f"https://doi.org/x?u=https://open.example/{i}.pdf"] = ("redirect", f"https://open.example/{i}.pdf")
        pages[f"https://open.example/{i}.pdf"] = b"%PDF-1.7"
    opener, calls = _site(pages)
    fetcher = PoliteFetcher(min_interval=0, opener=opener, give_up_after=4, give_up_success=0.25)
    fetcher._wait = lambda host: None  # Crawl-delay okunur ama testte beklenmez
    shut = [fetcher.get(f"https://doi.org/10.1/shut{i}", "pdf") for i in range(6)]
    opened = [fetcher.get(f"https://doi.org/10.1/open{i}", "pdf") for i in range(6)]
    assert all(r.ok for r in opened)                                   # doi.org bırakılmadı
    assert [r.reason for r in shut[4:]] == [SKIPPED_REASON] * 2         # yalnız hedef site bırakıldı
    assert sum(1 for u in calls if u.startswith("https://shut.example/") and u.endswith(".pdf")) == 4
    assert fetcher.given_up_hosts() == {"shut.example": (4, 0)}
    assert "doi.org" not in fetcher._tries and fetcher._tries["open.example"] == [6, 6]
    assert "https://open.example/robots.txt" in calls and fetcher._delay["open.example"] == 2.0


def test_redirect_target_robots_and_redirect_limit():
    pages = {"https://doi.org/robots.txt": b"",
             "https://closed.example/robots.txt": b"User-agent: *\nDisallow: /\n",
             "https://doi.org/10.1/a": ("redirect", "https://closed.example/a.pdf"),
             "https://loop.example/robots.txt": b"",
             "https://loop.example/a": ("redirect", "https://loop.example/a"),
             "https://doi.org/10.1/ftp": ("redirect", "ftp://files.example/a.pdf")}
    opener, calls = _site(pages)
    fetcher = PoliteFetcher(min_interval=0, opener=opener, give_up_after=2, give_up_success=0.5)
    got = [fetcher.get("https://doi.org/10.1/a", "pdf") for _ in range(4)]
    assert [g.reason for g in got] == [ROBOTS_REASON] * 4               # hedefin robots.txt'si uygulandı
    assert "https://closed.example/a.pdf" not in calls                 # yasak adrese istek gitmedi
    assert fetcher.given_up_hosts() == {} and fetcher._tries == {}      # robots reddi sayılmaz (önbellekte 30 gün kalır)
    loop = fetcher.get("https://loop.example/a", "pdf")
    assert loop.reason == f"çok fazla yönlendirme (>{MAX_REDIRECTS})"
    assert calls.count("https://loop.example/a") == MAX_REDIRECTS + 1
    assert fetcher.get("https://doi.org/10.1/ftp", "pdf").reason == "geçersiz bağlantı"


def test_robots_txt_redirect_is_followed():
    """robots.txt'nin kendisi yönlendirilirse (http -> https) izlenir; yoksa kural sessizce kaybolurdu."""
    pages = {"http://site.example/robots.txt": ("redirect", "https://site.example/robots.txt"),
             "https://site.example/robots.txt": b"User-agent: *\nDisallow: /private/\n",
             "http://site.example/private/a.pdf": b"%PDF-1.7", "http://site.example/public/a.pdf": b"%PDF-1.7"}
    opener, calls = _site(pages)
    fetcher = PoliteFetcher(min_interval=0, opener=opener)
    assert fetcher.get("http://site.example/private/a.pdf", "pdf").reason == ROBOTS_REASON
    assert fetcher.get("http://site.example/public/a.pdf", "pdf").ok
    assert "http://site.example/private/a.pdf" not in calls


def test_given_up_reads_are_thread_safe():
    """given_up/given_up_hosts sayaçları kilit altında okur; eşzamanlı yazma sırasında hata vermez."""
    import threading
    fetcher = PoliteFetcher(min_interval=0, opener=_site({})[0], give_up_after=1)
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            with fetcher._guard:
                fetcher._tries[f"h{i % 500}.example"] = [5, 0]
            i += 1
    th = threading.Thread(target=writer)
    th.start()
    try:
        for _ in range(2000):
            fetcher.given_up_hosts()
            fetcher.given_up("h1.example")
    finally:
        stop.set()
        th.join()
    assert fetcher.given_up("h1.example")


def test_lookup_reports_failed_batches():
    """Başarısız OpenAlex ya da NCBI ID dönüştürücü partisi `failed`'a yazılır; yanıt gelen ama bulunmayan yazılmaz."""
    def get_json(url):
        if "idconv" in url:
            raise OSError("NCBI yanıt vermedi")
        if "10.1%2Fbad" in url or "10.1/bad" in url:
            raise TimeoutError("OpenAlex zaman aşımı")
        return {"results": [{"doi": "https://doi.org/10.1/good", "open_access": {"is_oa": False}}]}

    failed = set()
    oa = lookup_open_access(["10.1/good", "10.1/gone", "10.1/bad"], get_json, batch=2, pause=0,
                            get_bytes=lambda url, data=None: b"", failed=failed)
    assert set(oa) == {"10.1/good"}
    assert failed == {"10.1/bad", "10.1/gone", "10.1/good"}             # OpenAlex'in "bad" partisi + çöken idconv
    failed = set()
    lookup_open_access(["10.1/good", "10.1/gone"], lambda u: {"records": []} if "idconv" in u else
                       {"results": [{"doi": "https://doi.org/10.1/good", "open_access": {"is_oa": False}}]},
                       pause=0, get_bytes=lambda url, data=None: b"", failed=failed)
    assert failed == set()                                              # yanıt geldi, "gone" gerçekten yok


def test_reset_give_up_keeps_politeness_state():
    pages = {"https://shut.example/robots.txt": b"User-agent: *\nCrawl-delay: 2\n"}
    for i in range(4):
        pages[f"https://shut.example/{i}.pdf"] = ("http", 429)
    opener, calls = _site(pages)
    fetcher = PoliteFetcher(min_interval=0, opener=opener, give_up_after=2, give_up_success=0.5)
    fetcher._wait = lambda host: None
    for i in range(3):
        fetcher.get(f"https://shut.example/{i}.pdf", "pdf")
    assert fetcher.given_up("shut.example")
    fetcher.reset_give_up()
    assert not fetcher.given_up("shut.example") and fetcher.given_up_hosts() == {}
    assert fetcher._delay["shut.example"] == 2.0 and "shut.example" in fetcher._robots   # kibarlık bilgisi kaldı
    robots_calls = calls.count("https://shut.example/robots.txt")
    assert fetcher.get("https://shut.example/3.pdf", "pdf").reason == "HTTP 429"         # gerçekten yeniden denendi
    assert calls.count("https://shut.example/robots.txt") == robots_calls                 # robots yeniden indirilmedi




# --------------------------------------------------------------------------- #
# Hızlandırmalar (OpenAlex/NCBI toplu sorgu, bağlantı sırası, Keep-Alive, erken bırakma)
# --------------------------------------------------------------------------- #

def _works(url):
    """OpenAlex taklidi: istenen her DOI için kapalı erişimli bir kayıt."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    dois = q["filter"][0][len("doi:"):].split("|")
    return {"results": [{"doi": "https://doi.org/" + d, "open_access": {"is_oa": False}} for d in dois]}


def test_openalex_batches_run_in_parallel_with_idconv_and_rate_limit():
    import threading
    import time
    lock, active, peak, seen, starts = threading.Lock(), [0], [0], [], []

    def get_json(url):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            seen.append("idconv" if "idconv" in url else "openalex")
            starts.append(time.monotonic())
        time.sleep(0.2)
        with lock:
            active[0] -= 1
        return {"records": []} if "idconv" in url else _works(url)

    dois = [f"10.1/{i}" for i in range(1000)]
    calls = []
    oa = lookup_open_access(dois, get_json, pause=0.05, get_bytes=lambda url, data=None: b"",
                            progress=lambda d, t, label: calls.append((d, t, label, threading.current_thread().name)))
    assert len(oa) == 1000 and seen.count("openalex") == 10                      # 100 DOI/istek
    assert peak[0] >= 4                                                         # partiler + ID dönüştürücü aynı anda
    openalex_starts = sorted(t for t, k in zip(starts, seen) if k == "openalex")
    # hız sınırı ortak (Windows zamanlayıcısı ~16 ms oynar)
    assert all(b - a >= 0.035 for a, b in zip(openalex_starts, openalex_starts[1:]))
    assert {c[3] for c in calls} == {threading.current_thread().name}           # ilerleme yalnız çağırandan
    assert [c[0] for c in calls if c[2] == "OpenAlex"][-1] == 1000


def test_openalex_long_url_batch_is_split_and_params_from_env():
    urls = []

    def get_json(url):
        urls.append(url)
        if "idconv" in url:
            return {"records": []}
        if urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["per-page"] == ["100"]:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)          # URL çok uzun
        return _works(url)

    os.environ.update(OPENALEX_MAILTO="ekip@example.org", OPENALEX_API_KEY="anahtar-123")
    try:
        failed = set()
        oa = lookup_open_access([f"10.1/{i}" for i in range(100)], get_json, pause=0,
                                get_bytes=lambda url, data=None: b"", failed=failed)
    finally:
        del os.environ["OPENALEX_MAILTO"], os.environ["OPENALEX_API_KEY"]
    assert len(oa) == 100 and not failed                                       # iki 50'lik partiyle kurtarıldı
    openalex = [u for u in urls if "openalex" in u]
    assert len(openalex) == 3 and all("mailto=ekip%40example.org" in u and "api_key=anahtar-123" in u
                                      for u in openalex)
    assert not any("mailto" in u for u in urls if "idconv" in u)                # e-posta NCBI'ye gitmez


def test_ncbi_api_key_raises_rate_and_is_sent():
    from fulltext import NCBI_INTERVAL, NCBI_INTERVAL_KEYED, ncbi_interval
    urls = []
    assert ncbi_interval() == NCBI_INTERVAL
    os.environ["NCBI_API_KEY"] = "ncbi-anahtar"
    try:
        assert ncbi_interval() == NCBI_INTERVAL_KEYED <= 0.125                 # saniyede ≤8 istek
        pmc_ids_for(["10.1/a"], lambda u: urls.append(u) or {"records": []}, pause=0)
        bodies = []
        fetch_pmc_emails(["PMC1"], lambda u, data=None: bodies.append(data) or b"", pause=0)
    finally:
        del os.environ["NCBI_API_KEY"]
    assert "api_key=ncbi-anahtar" in urls[0] and b"api_key=ncbi-anahtar" in bodies[0]


def test_efetch_uses_big_post_batches_and_recovers_failed_batch_in_parts():
    bodies = []

    def get_bytes(url, data=None):
        ids = urllib.parse.parse_qs(data.decode())["id"][0].split(",")
        bodies.append(ids)
        if len(ids) > 25 or "13" in ids:                                         # büyük parti ve bir parça düşer
            raise OSError("NCBI 502")
        return b"<pmc-articleset>" + b"".join(
            b'<article><front><article-meta><article-id pub-id-type="pmc">' + i.encode() +
            b"</article-id><corresp>a" + i.encode() + b"@x.org</corresp></article-meta></front></article>"
            for i in ids) + b"</pmc-articleset>"

    got = fetch_pmc_emails([f"PMC{i}" for i in range(100)], get_bytes, pause=0)
    assert [len(b) for b in bodies] == [100, 25, 25, 25, 25]                     # 1 büyük + 4 kurtarma isteği
    assert len(got) == 75 and "PMC13" not in got and got["PMC99"] == [["a99@x.org", ""]]


def test_oa_info_puts_repositories_first_blockers_last_and_keeps_pmid():
    from fulltext import _oa_info
    work = {
        "doi": "https://doi.org/10.1/x", "open_access": {"is_oa": True},
        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/12345678"},
        "best_oa_location": {"pdf_url": "https://www.sciencedirect.com/x.pdf", "source": {"type": "journal"}},
        "locations": [
            {"pdf_url": "https://www.mdpi.com/x.pdf", "source": {"type": "journal"}},
            {"pdf_url": "https://repo.uni.edu/x.pdf", "source": {"type": "repository"}},
            {"pdf_url": "https://zenodo.org/x.pdf", "source": None},
            {"pdf_url": "https://europepmc.org/x.pdf", "source": {"type": "repository"}},
        ],
    }
    info = _oa_info(work)
    assert info["pdf_urls"] == ["https://repo.uni.edu/x.pdf", "https://zenodo.org/x.pdf",
                                "https://www.mdpi.com/x.pdf", "https://europepmc.org/x.pdf",
                                "https://www.sciencedirect.com/x.pdf"]
    assert info["pmid"] == "12345678" and _oa_info({"doi": "x"})["pmid"] == ""


def test_process_paper_tries_up_to_four_candidates_in_order():
    tried = []

    class Fetch:
        def get(self, url, kind):
            tried.append(url)
            return Fetched(False, reason="HTTP 403")

        def slow_host(self, host):
            return host == "arxiv.org"                                          # robots.txt 15 sn bekletiyor

    urls = ["https://doi.org/10.1/x", "https://link.springer.com/x.pdf", "https://arxiv.org/pdf/x",
            "https://www.mdpi.com/x.pdf", "https://hal.science/x.pdf", "https://pub.example/x.pdf"]
    res = process_paper("10.1/x", {"is_oa": True, "pdf_urls": urls, "landing": "", "pmcid": ""}, Fetch())
    assert tried == ["https://hal.science/x.pdf", "https://www.mdpi.com/x.pdf", "https://pub.example/x.pdf",
                     "https://doi.org/10.1/x"] and res["status"] == ST_BLOCKED  # eski önbellek kaydı da sıralanır


def test_give_up_after_ten_failures_without_any_success():
    pages = {f"https://bot.example/{i}.pdf": ("http", 403) for i in range(20)}
    opener, calls = _site(pages)
    fetcher = PoliteFetcher(min_interval=0, opener=opener, check_robots=False)
    for i in range(20):
        fetcher.get(f"https://bot.example/{i}.pdf", "pdf")
    assert len(calls) == 10 and fetcher.given_up_hosts() == {"bot.example": (10, 0)}
    assert not PoliteFetcher(min_interval=0, opener=opener, give_up_after=0).given_up("bot.example")


def test_rate_limiter_spaces_requests_across_threads():
    import threading
    import time
    from fulltext import RateLimiter
    limiter, stamps = RateLimiter(0.05), []
    threads = [threading.Thread(target=lambda: (limiter.wait(), stamps.append(time.monotonic()))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps.sort()
    # 8 istek en az 7 aralık sürer. Ardışık farklara bakılmaz: iş parçacığının uyanma anı (Windows ~16 ms) oynar ve
    # sınırlayıcı doğruyken bile iki damga arasında 35 ms'den az kalabiliyordu (yüklü makinede ara sıra düşüyordu)
    assert stamps[-1] - stamps[0] >= 7 * 0.05 - 0.03


def test_pooled_opener_keeps_connections_alive_and_does_not_follow_redirects():
    """Gerçek (yerel) bir HTTP sunucusuyla: bağlantı yeniden kullanılır, yönlendirme izlenmez, robots.txt uyulur."""
    import http.server
    import threading
    from fulltext import pooled_opener

    conns = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            conns.append(self.client_address)

        def log_message(self, *a):
            pass

        def do_GET(self):
            routes = {"/robots.txt": (200, b"User-agent: *\nDisallow: /secret\n"),
                      "/a.pdf": (200, b"%PDF-1.4 a"), "/b.pdf": (200, b"%PDF-1.4 b"),
                      "/move": (302, b""), "/gone": (404, b"yok")}
            code, body = routes.get(self.path, (404, b""))
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/b.pdf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):  # istemcinin kapattığı bağlantı: gürültü yapma
            pass

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        open_ = pooled_opener()
        with open_(urllib.request.Request(base + "/move"), timeout=5) as r:
            assert r.status == 302 and r.headers.get("Location") == "/b.pdf"     # izlenmedi
        try:
            open_(urllib.request.Request(base + "/gone"), timeout=5)
            raise AssertionError("HTTPError bekleniyordu")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        fetcher = PoliteFetcher(min_interval=0)                                 # varsayılan: havuzlu açıcı
        conns.clear()
        assert fetcher.get(base + "/a.pdf", "pdf").data == b"%PDF-1.4 a"      # robots.txt + PDF
        assert fetcher.get(base + "/move", "pdf").data == b"%PDF-1.4 b"       # yönlendirme kurallarla izlendi
        assert fetcher.get(base + "/secret/c.pdf", "pdf").reason == ROBOTS_REASON
        assert fetcher.get(base + "/gone", "pdf").reason == "HTTP 404"
        assert fetcher.get(base + "/a.pdf", "pdf").ok
        assert len(conns) == 1                                                  # 6 istek tek bağlantıda (Keep-Alive)
    finally:
        server.shutdown()
        server.server_close()


def test_previous_author_contacts_from_cached_author_ids():
    from fulltext import SOURCE_PREVIOUS, author_ids, previous_author_contacts
    from scopus_parser import MATCH_PREVIOUS
    papers = pd.DataFrame([ROW])
    contacts = extract_contacts(papers)
    assert author_ids(papers) == {"1", "2", "3", "4"}
    rows = previous_author_contacts(papers, {"3": "wchen@zju.edu.cn", "2": "j.smith@leeds.ac.uk"}, contacts)
    assert rows["E-posta"].tolist() == ["wchen@zju.edu.cn"]                      # Smith'in adresi zaten listede
    r = rows.iloc[0]
    assert (r["Ülke"], r["Scopus Yazar ID"], r["Eşleşme"], r["Kaynak"]) == ("China", "3", MATCH_PREVIOUS, SOURCE_PREVIOUS)
    assert previous_author_contacts(papers, {}, contacts).empty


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
