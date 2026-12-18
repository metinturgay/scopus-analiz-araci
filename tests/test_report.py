"""report.py testleri: ön süzgeç (eligible_dois) ve verim puanı (paper_scores). Uydurma veri, ağ yok.
Çalıştırma: python tests/test_report.py"""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fulltext import normalize_doi  # noqa: E402
from report import (  # noqa: E402
    MODE_ALL, MODE_NO_TR, MODE_SELECT, PREFILTER_COUNTRY, PREFILTER_KNOWN, _ids_and_countries, eligible_dois,
    paper_scores,
)
from scopus_parser import canonical_country, parse_authors  # noqa: E402


def _paper(doi, authors, corr="", eid=None):
    """authors: [(soyad, ad, kimlik, kurum ve ülke)]"""
    return {
        "DOI": doi, "EID": eid or "2-s2.0-" + doi[-3:], "Title": "T " + doi, "Year": "2024",
        "Authors": "; ".join(f"{s}, {g[0]}." for s, g, _, _ in authors),
        "Author full names": "; ".join(f"{s}, {g} ({i})" for s, g, i, _ in authors),
        "Authors with affiliations": "; ".join(f"{s}, {g}, {a}" for s, g, _, a in authors),
        "Correspondence Address": corr,
    }


DE = "Technische Universität München, München, Germany"
FR = "Sorbonne Université, Paris, France"
TR = "Selçuk Üniversitesi, Konya, Turkey"
PAPERS = pd.DataFrame([
    _paper("10.1/de", [("Müller", "Hans", "1", DE), ("Kaya", "Ali", "2", TR)], "H. Müller; TUM; email: h@tum.de"),
    _paper("10.1/fr", [("Dubois", "Marie", "3", FR), ("Martin", "Paul", "4", FR)]),
    _paper("10.1/tr", [("Kaya", "Ali", "2", TR), ("Demir", "Ayşe", "5", TR)]),
    _paper("10.1/unknown", [("Rossi", "Luca", "6", "Unknown Institute"), ("Kaya", "Ali", "2", TR)]),
    _paper("10.1/solo", [("Weber", "Jan", "7", DE)], "J. Weber; TUM; email: j@tum.de"),     # tek yazar, biliniyor
    {"DOI": "10.1/noauthors", "EID": "2-s2.0-999", "Title": "x", "Year": "2024", "Authors": "",
     "Author full names": "", "Authors with affiliations": "", "Correspondence Address": ""},
])


def test_select_mode_keeps_target_country_and_unknown_country_papers():
    f = {"mode": MODE_SELECT, "selected": {"Germany"}}
    dois, skipped = eligible_dois(PAPERS, f, normalize_doi)
    assert dois == ["10.1/de", "10.1/unknown", "10.1/noauthors"]        # ülkesi belirsiz ve yazarsız: güvenli taraf
    assert skipped == {PREFILTER_COUNTRY: 2, PREFILTER_KNOWN: 1}         # fr + tr ülke; solo biliniyor


def test_no_tr_mode_drops_only_all_turkish_papers():
    dois, skipped = eligible_dois(PAPERS, {"mode": MODE_NO_TR, "selected": set()}, normalize_doi)
    assert "10.1/tr" not in dois and {"10.1/de", "10.1/fr", "10.1/unknown"} <= set(dois)
    assert skipped[PREFILTER_COUNTRY] == 1


def test_all_mode_drops_single_known_author_papers_only():
    dois, skipped = eligible_dois(PAPERS, {"mode": MODE_ALL, "selected": set()}, normalize_doi)
    assert "10.1/solo" not in dois and len(dois) == 5 and skipped == {PREFILTER_KNOWN: 1}


def test_known_author_ids_remove_papers_with_nothing_left_to_find():
    f = {"mode": MODE_SELECT, "selected": {"Germany"}}
    # Müller (1) zaten biliniyor; makalenin tek Alman yazarı o: Türk ortak yazarın adresi bu süzgeçte işe yaramaz
    dois, skipped = eligible_dois(PAPERS, f, normalize_doi, known_ids=frozenset({"1"}))
    assert "10.1/de" not in dois and skipped[PREFILTER_KNOWN] == 2
    dois, _ = eligible_dois(PAPERS, {"mode": MODE_ALL, "selected": set()}, normalize_doi, frozenset({"3", "4"}))
    assert "10.1/fr" not in dois                                         # tüm yazarları biliniyor


def test_duplicate_doi_is_kept_if_any_row_is_eligible():
    rows = pd.concat([PAPERS, pd.DataFrame([_paper("10.1/tr", [("Smith", "John", "8", DE)], eid="2-s2.0-dup")])])
    dois, skipped = eligible_dois(rows, {"mode": MODE_SELECT, "selected": {"Germany"}}, normalize_doi)
    assert dois.count("10.1/tr") == 1 and skipped[PREFILTER_COUNTRY] == 1


def test_light_reader_matches_parse_authors():
    """Hızlı okuyucu, tam metin satırlarına verilecek ülkeyle birebir aynı sonucu vermeli."""
    tricky = [
        _paper("10.1/a", [("Jordan", "M.", "9", "Unknown Inst")]),                      # soyadı bir ülke adı
        _paper("10.1/b", [("Kim", "Lee", "10", "KAIST, Daejeon, Korea, Republic of")]),  # virgüllü ülke adı
        _paper("10.1/c", [("Ali", "null", "11", "King Saud University, Riyadh, Saudi Arabia 11451")]),
        _paper("10.1/d", [("Chen", "Wei", "12", "China")]),                             # yalnız ülke
    ]
    for row in list(PAPERS.to_dict("records")) + tricky:
        want = [(a["author_id"], canonical_country(a["country"])) for a in parse_authors(row)]
        assert _ids_and_countries(row) == want, row["DOI"]


def test_scores_subtract_known_authors():
    base = paper_scores(PAPERS, normalize_doi)
    assert base["10.1/de"] == 1 and base["10.1/fr"] == 2 and base["10.1/solo"] == 0
    known = paper_scores(PAPERS, normalize_doi, frozenset({"2", "3"}))
    # Yalnız Kaya biliniyor: yazışma adresindekinin Kaya olup olmadığı bilinmez, güvenli tarafta 1 kalır
    assert known["10.1/de"] == 1
    assert known["10.1/fr"] == 1 and known["10.1/tr"] == 1
    # Gerçek kullanımda sorumlu yazarın kimliği de bilinir (known_author_emails, CSV'den): o zaman 0
    assert paper_scores(PAPERS, normalize_doi, frozenset({"1", "2"}))["10.1/de"] == 0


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
