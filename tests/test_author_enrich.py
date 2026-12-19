"""Yazar odaklı çapraz zenginleştirme testleri (author_enrich.py). Uydurma veri, ağ yok: sahte Net.
Çalıştırma: python tests/test_author_enrich.py"""
import os
import re
import sys
import urllib.error
import urllib.parse

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import author_enrich as ae  # noqa: E402
from fulltext import SOURCE_CROSS, SOURCE_ORCID  # noqa: E402
from report import MODE_NO_TR  # noqa: E402
from scopus_parser import MATCH_CROSS_ORCID, MATCH_CROSS_PAPER, TRUSTED_MATCHES, deduplicate, extract_contacts  # noqa: E402

WORLD = {"mode": "Tüm dünya", "selected": set(), "one_row": True, "keep_corr_only": True}

PAPERS = pd.DataFrame([{
    "Authors": "Lee, K.; Park, J.", "Author full names": "Lee, Kim (4); Park, Jin (5)",
    "Authors with affiliations": ("Lee, Kim, Seoul National University, Seoul, South Korea; "
                                  "Park, Jin, Seoul National University, Seoul, South Korea"),
    "Correspondence Address": "K. Lee; Seoul National University, Seoul, South Korea; email: klee@snu.ac.kr",
    "Title": "P1", "Year": "2022", "DOI": "10.1000/p1", "EID": "2-s2.0-1",
}, {
    "Authors": "Rossi, M.; Bianchi, A.", "Author full names": "Rossi, Marco (6); Bianchi, Anna (7)",
    "Authors with affiliations": ("Rossi, Marco, University of Padova, Padova, Italy; "
                                  "Bianchi, Anna, University of Padova, Padova, Italy"),
    "Correspondence Address": "M. Rossi; University of Padova, Padova, Italy; email: marco.rossi@unipd.it",
    "Title": "P2", "Year": "2024", "DOI": "10.1000/p2", "EID": "2-s2.0-2",
}, {
    "Authors": "Smith, J.", "Author full names": "Smith, John (8)",
    "Authors with affiliations": "Smith, John, University of Leeds, Leeds, United Kingdom",
    "Correspondence Address": "", "Title": "P3", "Year": "2021", "DOI": "10.1000/p3", "EID": "2-s2.0-3",
}, {
    "Authors": "Kaya, A.", "Author full names": "Kaya, Ayşe (9)",
    "Authors with affiliations": "Kaya, Ayşe, Selçuk Üniversitesi, Konya, Turkey",
    "Correspondence Address": "", "Title": "P4", "Year": "2023", "DOI": "10.1000/p4", "EID": "2-s2.0-4",
}])

KNOWN = frozenset({"4", "6"})  # Lee ve Rossi'nin adresi Scopus'tan bilinir

WORKS = [
    {"doi": "https://doi.org/10.1000/p1", "authorships": [
        {"author": {"id": "https://openalex.org/A1", "display_name": "Kim Lee"}},
        {"author": {"id": "https://openalex.org/A2", "display_name": "Jin Park",
                    "orcid": "https://orcid.org/0000-0002-1825-0097"}}]},
    {"doi": "https://doi.org/10.1000/p2", "authorships": [
        {"author": {"id": "https://openalex.org/A3", "display_name": "Marco Rossi"}},
        {"author": {"id": "https://openalex.org/A4", "display_name": "Anna Bianchi"},
         "raw_author_name": "A. Bianchi"}]},
    {"doi": "https://doi.org/10.1000/p3", "authorships": [  # iki "J. Smith": belirsiz, eşlenmez
        {"author": {"id": "https://openalex.org/A5", "display_name": "John Smith",
                    "orcid": "https://orcid.org/0000-0001-0000-0001"}},
        {"author": {"id": "https://openalex.org/A6", "display_name": "Jane Smith"}}]},
    {"doi": "https://doi.org/10.1000/p4", "authorships": [
        {"author": {"id": "https://openalex.org/A7", "display_name": "Ayşe Kaya"}}]},
]

OTHER_WORKS = [
    {"doi": "https://doi.org/10.1000/p2", "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/111"},  # işin kendisi
     "authorships": [{"author": {"id": "https://openalex.org/A4", "display_name": "Anna Bianchi"}}]},
    {"doi": "https://doi.org/10.2000/x", "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/999"},
     "authorships": [{"author": {"id": "https://openalex.org/A4", "display_name": "Anna Bianchi"}},
                     {"author": {"id": "https://openalex.org/A9", "display_name": "Luca Verdi"}}]},
    {"doi": "https://doi.org/10.2000/y", "ids": {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC42"},
     "authorships": [{"author": {"id": "https://openalex.org/A7", "display_name": "Ayşe Kaya"}}]},
]

PUBMED = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>999</PMID><Article><AuthorList>
<Author><LastName>Bianchi</LastName><ForeName>Anna</ForeName><AffiliationInfo><Affiliation>Padova, Italy.
Electronic address: anna.bianchi@unipd.it.</Affiliation></AffiliationInfo></Author>
<Author><LastName>Verdi</LastName><ForeName>Luca</ForeName><AffiliationInfo><Affiliation>Rome, Italy.
luca.verdi@uniroma1.it</Affiliation></AffiliationInfo></Author>
</AuthorList></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""

PMC = b"""<pmc-articleset><article><front><article-meta><article-id pub-id-type="pmc">42</article-id>
<contrib-group><contrib contrib-type="author"><name><surname>Demir</surname><given-names>Can</given-names></name>
<email>cdemir@uni.edu.tr</email></contrib></contrib-group></article-meta></front></article></pmc-articleset>"""


class FakeNet:
    def __init__(self, orcid_mail="jin.park@snu.ac.kr", orcid_error=None):
        self.calls, self.orcid_mail, self.orcid_error = [], orcid_mail, orcid_error

    def get_json(self, url, headers=None, timeout=60):
        u = urllib.parse.unquote(url)
        self.calls.append(u)
        if "pub.orcid.org" in u:
            assert headers == {"Accept": "application/json"}
            if self.orcid_error:
                raise urllib.error.HTTPError(url, self.orcid_error, "x", {}, None)
            return {"email": [{"email": self.orcid_mail}]} if "1825-0097" in u else {"email": []}
        if "author.id:" in u:
            assert "has_pmid:true" in u and "from_publication_date:" in u
            return {"results": [w for w in OTHER_WORKS
                                if any(a["author"]["id"].rsplit("/", 1)[1] in u for a in w["authorships"])]}
        assert "filter=doi:" in u and "select=doi,authorships" in u
        return {"results": [w for w in WORKS if w["doi"].split("doi.org/")[1] in u]}

    def get_bytes(self, url, data=None, headers=None, timeout=90):
        body = urllib.parse.parse_qs(data.decode())
        self.calls.append(f"{url} {body['db'][0]} {body['id'][0]}")
        return PUBMED if body["db"] == ["pubmed"] else PMC


class FakeCache:
    def __init__(self, seen=None):
        self.saved, self.seen, self.marked = {}, seen or {}, {}

    def get_seen(self, kind, keys):
        return set(keys) & self.seen.get(kind, set())

    def put_seen(self, kind, keys):
        self.marked.setdefault(kind, set()).update(keys)

    def put_author_emails(self, mapping):
        self.saved.update(mapping)


def _contacts():
    return extract_contacts(PAPERS)          # Scopus satırları (Lee, Rossi): gerçek sütunlarla


def test_targets_are_unknown_authors_in_target_countries():
    targets = ae.target_authors(PAPERS, WORLD, KNOWN)
    assert [t["id"] for t in targets] == ["7", "9", "5", "8"]          # ilk/son yazar ve yeni makale önce
    assert targets[0]["dois"] == ["10.1000/p2"] and targets[0]["country"] == "Italy"
    excl = ae.target_authors(PAPERS, {**WORLD, "mode": MODE_NO_TR}, KNOWN)
    assert "9" not in [t["id"] for t in excl]
    assert ae.target_authors(PAPERS, WORLD, KNOWN, limit=2) == targets[:2]


def test_name_matching_is_strict():
    t = {"surname": "García-López", "given": "Francisco Javier", "initials": "F.J."}
    assert ae.name_matches(t, "Francisco J. Garcia Lopez") and ae.name_matches(t, "García-López, F.")
    assert not ae.name_matches(t, "Pedro García-López") and not ae.name_matches(t, "F. García")
    assert ae.match_authorship({"surname": "Smith", "given": "John", "initials": "J."}, WORKS[2]["authorships"]) is None


def test_enrich_finds_orcid_and_other_paper_addresses():
    net, cache = FakeNet(), FakeCache()
    rows, stats = ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), net, cache)
    got = rows.set_index("E-posta")
    assert set(got.index) == {"jin.park@snu.ac.kr", "anna.bianchi@unipd.it"}   # Smith belirsiz, Kaya yabancı adres
    assert got.loc["jin.park@snu.ac.kr", "Eşleşme"] == MATCH_CROSS_ORCID
    assert got.loc["jin.park@snu.ac.kr", "Kaynak"] == SOURCE_ORCID
    assert got.loc["anna.bianchi@unipd.it", "Eşleşme"] == MATCH_CROSS_PAPER
    assert got.loc["anna.bianchi@unipd.it", "Kaynak"] == SOURCE_CROSS
    assert got.loc["anna.bianchi@unipd.it", "Ülke"] == "Italy"                 # bu makaledeki kurumundan
    assert "luca.verdi@uniroma1.it" not in got.index and "cdemir@uni.edu.tr" not in got.index
    assert set(stats.pop("sure")) == {"Yazar eşleştirme (OpenAlex)", "ORCID", "Yazarın diğer yayınları"}
    assert stats == {"hedef": 4, "atlanan": 0, "orcid": 1, "cross": 1, "not": ""}
    assert cache.marked["author"] == {"8", "9"}       # Smith (eşleşmedi) ve Kaya (adres yok): 30 gün atlanır
    assert cache.saved == {"5": "jin.park@snu.ac.kr", "7": "anna.bianchi@unipd.it"}
    assert cache.marked["cross"] == {"A7"} and cache.marked.get("orcid", set()) == set()
    assert not any("0000-0001-0000-0001" in c for c in net.calls)              # belirsiz Smith'in ORCID'i sorulmadı
    assert any("pubmed 999" in c for c in net.calls) and any(c.endswith("pmc 42") for c in net.calls)
    assert MATCH_CROSS_ORCID in TRUSTED_MATCHES and MATCH_CROSS_PAPER in TRUSTED_MATCHES


def test_scopus_row_wins_over_cross_rows():
    rows, _ = ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), FakeNet(), None)
    scopus = rows.iloc[[0]].assign(Eşleşme="Kesin")
    both = deduplicate(pd.concat([rows, scopus], ignore_index=True))
    assert (both.set_index("E-posta").loc[rows.iloc[0]["E-posta"], "Eşleşme"]) == "Kesin"


def test_seen_authors_and_taken_addresses_are_skipped():
    cache = FakeCache(seen={"orcid": {"0000-0002-1825-0097"}, "cross": {"A4", "A2", "A7"}})
    net = FakeNet()
    rows, stats = ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), net, cache)
    assert len(rows) == 0 and not any("pub.orcid.org" in c or "author.id:" in c for c in net.calls)
    # ORCID'deki adres listede başka birine aitse verilmez
    taken = pd.concat([_contacts(), _contacts().iloc[[0]].assign(**{"E-posta": "jin.park@snu.ac.kr", "DOI": "10.9/z"})])
    rows, stats = ae.enrich_authors(PAPERS, WORLD, KNOWN, taken, FakeNet(), None)
    assert "jin.park@snu.ac.kr" not in set(rows["E-posta"]) and stats["orcid"] == 0


def test_orcid_limit_stops_step_quietly():
    rows, stats = ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), FakeNet(orcid_error=429), FakeCache())
    assert stats["orcid"] == 0 and "429" in stats["not"] and stats["cross"] == 1


def test_nothing_to_do_without_targets():
    net = FakeNet()
    rows, stats = ae.enrich_authors(PAPERS, WORLD, frozenset({"4", "5", "6", "7", "8", "9"}), _contacts(), net)
    assert len(rows) == 0 and stats["hedef"] == 0 and net.calls == []


def _work(oa_id, name, pmid="", pmcid="", doi=None):
    return {"doi": doi or f"https://doi.org/10.3000/{oa_id}.{pmid or pmcid}",
            "ids": {k: v for k, v in (("pmid", pmid and f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"),
                                      ("pmcid", pmcid and f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}")) if v},
            "authorships": [{"author": {"id": f"https://openalex.org/{oa_id}", "display_name": name}}]}


class TruncNet:
    """25'lik grup sorgusu 200'de kırpılır: üretken Bianchi ilk sayfayı doldurur, Kaya ve Smith ilk 200'e girmez."""
    PUBMED = (b"<PubmedArticleSet>"
              b"<PubmedArticle><MedlineCitation><PMID>901</PMID><Article><AuthorList><Author><LastName>Bianchi"
              b"</LastName><ForeName>Anna</ForeName><AffiliationInfo><Affiliation>Padova. anna.bianchi@unipd.it"
              b"</Affiliation></AffiliationInfo></Author></AuthorList></Article></MedlineCitation></PubmedArticle>"
              b"<PubmedArticle><MedlineCitation><PMID>904</PMID><Article><AuthorList><Author><LastName>Kaya"
              b"</LastName><ForeName>Ayse</ForeName><AffiliationInfo><Affiliation>Konya. akaya@selcuk.edu.tr"
              b"</Affiliation></AffiliationInfo></Author></AuthorList></Article></MedlineCitation></PubmedArticle>"
              b"</PubmedArticleSet>")

    def __init__(self):
        self.queries = []

    def get_json(self, url, headers=None, timeout=60):
        ids = re.search(r"author\.id:([A\d|]+)", urllib.parse.unquote(url)).group(1).split("|")
        self.queries.append(ids)
        if ids == ["A8"]:                      # tek başına da 300 makale: kırpık kalır
            return {"meta": {"count": 300}, "results": [_work("A8", "John Smith", doi="https://doi.org/10.3000/x")]}
        if ids == ["A7"]:
            return {"meta": {"count": 1}, "results": [_work("A7", "Ayşe Kaya", pmid="904")]}
        if "A4" in ids:                        # ilk 200: yalnız Bianchi'nin en yeni makaleleri
            return {"meta": {"count": 412}, "results": [_work("A4", "Anna Bianchi", pmid=p) for p in ("901", "902", "903")]}
        raise AssertionError(ids)

    def get_bytes(self, url, data=None, headers=None, timeout=90):
        return self.PUBMED


TARGETS = [{"id": "7", "surname": "Bianchi", "given": "Anna", "initials": "A.", "oa_id": "A4"},
           {"id": "9", "surname": "Kaya", "given": "Ayşe", "initials": "A.", "oa_id": "A7"},
           {"id": "8", "surname": "Smith", "given": "John", "initials": "J.", "oa_id": "A8"}]


def test_truncated_group_is_requeried_in_smaller_groups():
    net = TruncNet()
    found, empty = ae.cross_step(TARGETS, set(), net)
    assert net.queries == [["A4", "A7", "A8"], ["A7"], ["A8"]]       # kırpılınca eksik kalanlar ayrı ayrı
    assert found == {"7": "anna.bianchi@unipd.it", "9": "akaya@selcuk.edu.tr"}
    assert empty == []                                                # kırpık kalan Smith 30 gün dışlanmaz


def test_works_count_falls_back_to_result_length():
    class Net:
        def get_json(self, url, headers=None, timeout=60):
            return {"results": [_work("A1", "X Y", pmid="1")]}       # meta yok: kırpılmamış sayılır
    assert ae.other_works(["A1"], Net()) == ([_work("A1", "X Y", pmid="1")], 1)


def test_cross_step_stops_cleanly_between_pmc_batches():
    class Stop(Exception):
        pass

    class PmcNet(TruncNet):
        def get_json(self, url, headers=None, timeout=60):
            return {"meta": {"count": 1}, "results": [_work("A7", "Ayşe Kaya", pmcid="PMC77")]}

        def get_bytes(self, url, data=None, headers=None, timeout=90):
            return b"<pmc-articleset></pmc-articleset>"

    calls = []

    def check():
        calls.append(1)
        if len(calls) > 1:                      # OpenAlex grubundan sonra, PMC partisi bitince
            raise Stop()
    try:
        ae.cross_step(TARGETS[1:2], set(), PmcNet(), check=check)
        raise AssertionError("durmadı")
    except Stop:
        pass
    assert len(calls) == 2


def test_exhausted_authors_are_skipped_before_the_limit():
    """Aynı CSV yeniden gelince sınır, son 30 günde aranıp bulunamayanlara değil sıradaki yazarlara harcanır."""
    cache = FakeCache(seen={"author": {"7", "9"}})
    net = FakeNet()
    rows, stats = ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), net, cache, limit=1)
    assert stats["atlanan"] == 2 and stats["hedef"] == 1               # sınır atlananlardan SONRA uygulanır
    assert set(rows["E-posta"]) == {"jin.park@snu.ac.kr"}               # 7 ve 9 değil, sıradaki Park soruldu
    assert not any("10.1000/p2" in c or "10.1000/p4" in c for c in net.calls)


def test_incomplete_authors_are_not_marked_exhausted():
    class FailingNet(FakeNet):
        def get_json(self, url, headers=None, timeout=60):
            if "filter=doi:" in urllib.parse.unquote(url):
                raise OSError("OpenAlex partisi düştü")
            return super().get_json(url, headers, timeout)
    cache = FakeCache()
    ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), FailingNet(), cache)
    assert cache.marked.get("author", set()) == set()                  # eşleştirme yapılamadı: kesin sonuç yok
    cache = FakeCache()
    ae.enrich_authors(PAPERS, WORLD, KNOWN, _contacts(), FakeNet(orcid_error=429), cache)
    assert "5" not in cache.marked["author"]                           # ORCID'i sorulamayan Park işaretlenmez


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
