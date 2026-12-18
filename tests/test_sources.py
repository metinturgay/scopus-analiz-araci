"""Resmî API katmanlarının testleri (sources.py): PubMed üstverisi, Springer, CORE. Ağ yok: sahte Net.
Çalıştırma: python tests/test_sources.py"""
import os
import sys
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import sources  # noqa: E402
from fulltext import (  # noqa: E402
    SOURCE_CORE, SOURCE_PUBMED, SOURCE_SPRINGER, ST_BLOCKED, ST_CLOSED, ST_OK, needs_reading, process_paper,
)
from report import prioritize  # noqa: E402

PUBMED_XML = b"""<?xml version="1.0"?>
<!DOCTYPE PubmedArticleSet>
<PubmedArticleSet>
 <PubmedArticle><MedlineCitation><PMID Version="1">111</PMID><Article><AuthorList>
  <Author><LastName>Smith</LastName><ForeName>Anna</ForeName><Initials>A</Initials>
   <AffiliationInfo><Affiliation>Dept of Soil, Univ. of Leeds, UK. Electronic address: a.smith@leeds.ac.uk.</Affiliation></AffiliationInfo></Author>
  <Author><LastName>Kowalski</LastName><ForeName>Jan</ForeName>
   <AffiliationInfo><Affiliation>Lab X, Warsaw, Poland; lab@uw.edu.pl</Affiliation></AffiliationInfo></Author>
  <Author><LastName>Nowak</LastName><ForeName>Ewa</ForeName>
   <AffiliationInfo><Affiliation>Lab X, Warsaw, Poland; lab@uw.edu.pl</Affiliation></AffiliationInfo></Author>
  <Author><LastName>Editor</LastName><ForeName>B</ForeName>
   <AffiliationInfo><Affiliation>noreply@journal-site.net</Affiliation></AffiliationInfo></Author>
 </AuthorList></Article></MedlineCitation></PubmedArticle>
 <PubmedArticle><MedlineCitation><PMID Version="1">222</PMID><Article><AuthorList>
  <Author><LastName>Lee</LastName><ForeName>Kim</ForeName><AffiliationInfo><Affiliation>Seoul</Affiliation></AffiliationInfo></Author>
 </AuthorList></Article></MedlineCitation></PubmedArticle>
</PubmedArticleSet>"""


class HTTPErr(urllib.error.HTTPError):
    def __init__(self, code, headers=None):
        super().__init__("https://gizli.example", code, "hata", headers or {}, None)


class FakeNet:
    """Yanıtları sırayla ya da işleyiciyle verir; tüm istekleri kaydeder."""

    def __init__(self, json_handler=None, bytes_handler=None):
        self.json_handler, self.bytes_handler = json_handler, bytes_handler
        self.calls = []

    def get_json(self, url, headers=None, timeout=60):
        self.calls.append(("json", url, headers or {}, None))
        return self.json_handler(url, headers or {})

    def get_bytes(self, url, data=None, headers=None, timeout=90):
        self.calls.append(("bytes", url, headers or {}, data))
        return self.bytes_handler(url, data)


class FakeFetcher:
    def __init__(self):
        self.calls = []

    def get(self, url, kind):
        self.calls.append(url)
        from fulltext import Fetched
        return Fetched(False, reason="bot doğrulaması")


def test_pubmed_xml_gives_owner_only_when_unambiguous():
    got = sources.emails_from_pubmed_xml(PUBMED_XML)
    assert got["111"] == [("a.smith@leeds.ac.uk", "Smith, Anna"), ("lab@uw.edu.pl", "")]  # paylaşılan adres: sahipsiz
    assert got["222"] == []                                   # okundu, adres yok (yeniden sorulmaz)


def test_fetch_pubmed_posts_batches_and_recovers_failed_batch():
    sent = []

    def handler(url, data):
        body = urllib.parse.parse_qs(data.decode())
        sent.append(body["id"][0].split(","))
        assert body["db"] == ["pubmed"] and body["retmode"] == ["xml"] and url == sources.NCBI_EFETCH
        if len(sent) == 1:
            raise OSError("parti düştü")
        return PUBMED_XML

    os.environ["NCBI_API_KEY"] = "anahtar"
    try:
        got = sources.fetch_pubmed_emails(["111", "222", "333", "x"], FakeNet(bytes_handler=handler), batch=3,
                                          pause=0, sub_batch=2)
    finally:
        del os.environ["NCBI_API_KEY"]
    assert sent[0] == ["111", "222", "333"] and sent[1:] == [["111", "222"], ["333"]]   # "x" PMID değil
    assert got["111"][0] == ["a.smith@leeds.ac.uk", "Smith, Anna"] and "333" not in got


def test_add_pubmed_emails_fills_old_pmids_and_covers_closed_papers():
    oa = {
        "10.1/old": {"is_oa": False, "pdf_urls": [], "landing": "", "pmcid": ""},            # eski kayıt: pmid yok
        "10.1/closed": {"is_oa": False, "pdf_urls": [], "landing": "", "pmcid": "", "pmid": "222"},
        "10.1/pmc": {"is_oa": True, "pdf_urls": [], "landing": "", "pmcid": "PMC9", "pmid": "333",
                     "pmc_emails": [["x@uni.edu", ""]]},                                    # PMC yeterli: sorulmaz
    }

    def jh(url, headers):
        assert "select=doi%2Cids" in url
        return {"results": [{"doi": "https://doi.org/10.1/old", "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/111"}}]}

    asked = []

    def bh(url, data):
        asked.append(urllib.parse.parse_qs(data.decode())["id"][0])
        return PUBMED_XML

    changed = sources.add_pubmed_emails(oa, FakeNet(jh, bh))
    assert oa["10.1/old"]["pmid"] == "111" and asked == ["111,222"]
    assert oa["10.1/old"]["pubmed_emails"][0] == ["a.smith@leeds.ac.uk", "Smith, Anna"]
    assert oa["10.1/closed"]["pubmed_emails"] == [] and "pubmed_emails" not in oa["10.1/pmc"]
    assert changed == {"10.1/old", "10.1/closed"}


def test_closed_paper_uses_pubmed_metadata_and_is_never_downloaded():
    fetcher = FakeFetcher()
    closed = {"is_oa": False, "pdf_urls": ["https://pub.example/x.pdf"], "landing": "https://pub.example/x",
              "pubmed_emails": [["a.smith@leeds.ac.uk", "Smith, Anna"]]}
    res = process_paper("10.1/c", closed, fetcher)
    assert res["status"] == ST_OK and res["source"] == SOURCE_PUBMED and res["emails"] == [("a.smith@leeds.ac.uk", "Smith, Anna")]
    assert fetcher.calls == []                                    # kapalı makaleye hiç istek yok
    assert process_paper("10.1/d", dict(closed, pubmed_emails=[]), fetcher)["status"] == ST_CLOSED
    assert needs_reading(closed) and not needs_reading(dict(closed, pubmed_emails=[])) and not needs_reading(None)
    order = prioritize(["10.1/open", "10.1/c"], {"10.1/open": {"is_oa": True, "pdf_urls": ["https://a.example/1.pdf"],
                                                               "landing": ""}, "10.1/c": closed}, {"10.1/open": 9})
    assert order[0] == "10.1/c"                                    # ağ isteği gerektirmeyen önce


def test_metadata_emails_join_blocked_and_read_results():
    oa = {"10.1/b": {"pubmed_emails": [["a.smith@leeds.ac.uk", "Smith, Anna"]]},
          "10.1/r": {"pubmed_emails": [["a.smith@leeds.ac.uk", ""], ["k@uni.edu", ""]]}}
    results = {"10.1/b": {"doi": "10.1/b", "status": ST_BLOCKED, "source": "", "emails": [], "note": "403"},
               "10.1/r": {"doi": "10.1/r", "status": ST_OK, "source": "PDF", "emails": [("a.smith@leeds.ac.uk", "")]}}
    assert sources.add_metadata_emails(results, oa) == 2
    assert results["10.1/b"]["status"] == ST_BLOCKED and results["10.1/b"]["source"] == SOURCE_PUBMED
    assert results["10.1/r"]["source"] == "PDF" and [e for e, _ in results["10.1/r"]["emails"]] == ["a.smith@leeds.ac.uk", "k@uni.edu"]
    assert sources.add_metadata_emails(results, oa) == 0           # ikinci kez eklemez


SPRINGER_XML = b"""<response><records>
<article><front><article-meta><article-id pub-id-type="doi">10.1007/s1</article-id>
<contrib-group><contrib contrib-type="author"><name><surname>Rossi</surname><given-names>Marco</given-names></name>
<email>marco.rossi@unimi.it</email></contrib></contrib-group></article-meta></front></article>
<article><front><article-meta><article-id pub-id-type="doi">10.1186/s2</article-id></article-meta></front></article>
</records></response>"""


def test_springer_batches_or_query_and_marks_missing():
    oa = {"10.1007/s1": {"is_oa": True, "pdf_urls": [], "landing": ""},
          "10.1186/s2": {"is_oa": True, "pdf_urls": [], "landing": ""},
          "10.9/x": {"is_oa": True, "pdf_urls": ["https://link.springer.com/x.pdf"], "landing": ""},
          "10.9/closed": {"is_oa": False, "pdf_urls": [], "landing": "https://www.nature.com/a"},
          "10.1007/pmc": {"is_oa": True, "pdf_urls": [], "landing": "", "pmc_emails": [["a@b.edu", ""]]},
          "10.9/other": {"is_oa": True, "pdf_urls": ["https://mdpi.example/x.pdf"], "landing": ""}}
    assert sorted(sources.springer_candidates(oa)) == ["10.1007/s1", "10.1186/s2", "10.9/x"]
    net = FakeNet(bytes_handler=lambda url, data: SPRINGER_XML)
    assert sources.add_springer_emails(oa, net, key="") == (set(), "")        # anahtar yok: hiçbir şey
    changed, note = sources.add_springer_emails(oa, net, key="gizli")
    (_, url, _, _), = net.calls
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert q["q"] == ["(doi:10.1007/s1 OR doi:10.1186/s2 OR doi:10.9/x)"] and q["p"] == ["3"] and q["api_key"] == ["gizli"]
    assert oa["10.1007/s1"]["springer_emails"] == [["marco.rossi@unimi.it", "Rossi, Marco"]]
    assert oa["10.1186/s2"]["springer_emails"] == [] and oa["10.9/x"]["springer_emails"] is None
    assert changed == {"10.1007/s1", "10.1186/s2", "10.9/x"} and note == ""
    assert sources.springer_candidates(oa) == []                               # bir daha sorulmaz
    fetcher = FakeFetcher()
    res = process_paper("10.1007/s1", oa["10.1007/s1"], fetcher)
    assert res["source"] == SOURCE_SPRINGER and res["status"] == ST_OK and fetcher.calls == []
    res = process_paper("10.1186/s2", dict(oa["10.1186/s2"], pdf_urls=["https://b.example/2.pdf"]), fetcher)
    assert res["status"] == ST_OK and res["source"] == SOURCE_SPRINGER and res["emails"] == []  # PDF engelli


def test_springer_404_means_none_of_the_batch_is_there():
    def bh(url, data):
        raise HTTPErr(404)
    got, note = sources.fetch_springer_emails(["10.1007/a", "10.1007/b"], "k", FakeNet(bytes_handler=bh), pause=0)
    assert got == {"10.1007/a": None, "10.1007/b": None} and note == ""   # bir daha sorulmaz


def test_springer_quota_stops_quietly():
    calls = []

    def bh(url, data):
        calls.append(url)
        if len(calls) == 2:
            raise HTTPErr(429)
        return SPRINGER_XML

    got, note = sources.fetch_springer_emails([f"10.1007/n{i}" for i in range(5)], "k", FakeNet(bytes_handler=bh),
                                              batch=2, pause=0)
    assert len(calls) == 2 and set(got) == {"10.1007/n0", "10.1007/n1"} and "429" in note
    assert "gizli" not in note and "http" not in note                        # adres (anahtar) yazılmaz


def test_core_reads_head_and_tail_only_and_respects_limits():
    long_text = ("Title. Jin Park, Seoul National University, jin.park@snu.ac.kr\n" + "x " * 20_000
                 + " reference: other.author@elsewhere.edu " + "y " * 20_000 + " Contact: k.lee@snu.ac.kr")
    pages = [HTTPErr(429, {"Retry-After": "1"}),
             {"results": [{"doi": "10.1/a", "fullText": long_text},
                          {"doi": "10.1/b", "fullText": "Not available for public API users."},
                          {"doi": "10.1/zz", "fullText": long_text}]},
             HTTPErr(403)]
    seen, slept = [], []

    def jh(url, headers):
        seen.append(headers)
        page = pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    got, note = sources.fetch_core_emails(["10.1/a", "10.1/b", "10.1/c"], "gizli", FakeNet(jh), batch=3,
                                          pause=0, sleep=slept.append)
    assert slept == [1] and seen[0] == {"Authorization": "Bearer gizli"}
    assert [e for e, _ in got["10.1/a"]] == ["jin.park@snu.ac.kr", "k.lee@snu.ac.kr"]     # kaynakçadaki atlandı
    assert "10.1/b" not in got and "10.1/zz" not in got and note == ""
    got, note = sources.fetch_core_emails(["10.1/d"], "gizli", FakeNet(jh), pause=0)
    assert got == {} and "403" in note


def test_apply_core_reads_only_blocked_and_keeps_pubmed_addresses():
    results = {"10.1/a": {"doi": "10.1/a", "status": ST_BLOCKED, "source": SOURCE_PUBMED, "note": "403",
                          "emails": [("a.smith@leeds.ac.uk", "Smith, Anna")], "cached": True},
               "10.1/ok": {"doi": "10.1/ok", "status": ST_OK, "source": "PDF", "note": "", "emails": []}}
    text = "Corresponding: k.lee@snu.ac.kr " + "z " * 400
    net = FakeNet(lambda url, h: {"results": [{"doi": "10.1/a", "fullText": text}]})
    assert sources.apply_core(results, ["10.1/a", "10.1/ok"], net, key="") == ([], "")   # anahtar yok
    changed, note = sources.apply_core(results, ["10.1/a", "10.1/ok"], net, key="gizli")
    assert [r["doi"] for r in changed] == ["10.1/a"] and len(net.calls) == 1
    assert 'doi:"10.1/a"' in urllib.parse.unquote(net.calls[0][1]) and "10.1/ok" not in net.calls[0][1]
    res = results["10.1/a"]
    assert res["status"] == ST_OK and res["source"] == SOURCE_CORE and "cached" not in res
    assert [e for e, _ in res["emails"]] == ["k.lee@snu.ac.kr", "a.smith@leeds.ac.uk"]


def test_layers_skip_quietly_without_keys():
    for k in ("SPRINGER_API_KEY", "CORE_API_KEY"):
        os.environ.pop(k, None)
    oa = {"10.1007/s1": {"is_oa": True, "pdf_urls": [], "landing": "", "pmid": ""}}
    net = FakeNet(lambda u, h: (_ for _ in ()).throw(AssertionError("ağ")), lambda u, d: (_ for _ in ()).throw(AssertionError("ağ")))
    assert sources.add_oa_layers(oa, net) == [] and net.calls == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
