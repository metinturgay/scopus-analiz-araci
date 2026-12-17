"""Sorgu hazırlayıcı testleri. Çalıştırma: python tests/test_query.py  (ya da pytest)"""
import os
import sys
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scopus_query import build_query, results_url, split_terms, with_years, year_chunks  # noqa: E402


def test_basic_query_matches_scopus_syntax():
    q = build_query(["food security", "climate change"], year_from=2024, year_to=2025, doc_types=["ar"])
    assert q == 'TITLE-ABS-KEY("food security" AND "climate change") AND PUBYEAR > 2023 AND PUBYEAR < 2026 AND DOCTYPE(ar)'


def test_any_term_exclusions_and_filters():
    q = build_query(["drought", "water scarcity"], match_all=False, exclude_terms=["covid-19"],
                    doc_types=["ar", "re"], subject_areas=["AGRI"], countries=["Germany", "France"],
                    english_only=True, field="TITLE")
    assert q == ('TITLE(drought OR "water scarcity") AND (DOCTYPE(ar) OR DOCTYPE(re))'
                 ' AND SUBJAREA(AGRI) AND (AFFILCOUNTRY("Germany") OR AFFILCOUNTRY("France")) AND LANGUAGE(english)'
                 ' AND NOT TITLE("covid-19")')


def test_year_links_keep_exclusion_last():
    q = build_query(["x"], year_from=2020, year_to=2025, exclude_terms=["y"])
    assert q.endswith("AND NOT TITLE-ABS-KEY(y)")
    assert with_years(q, 2022, 2022) == "TITLE-ABS-KEY(x) AND PUBYEAR > 2021 AND PUBYEAR < 2023 AND NOT TITLE-ABS-KEY(y)"


def test_wildcard_kept_and_quotes_removed():
    assert split_terms('irrigat*\n"smart farming"; irrigat*\n\n') == ["irrigat*", "smart farming"]
    assert build_query(["irrigat*"]) == "TITLE-ABS-KEY(irrigat*)"


def test_empty_terms_give_empty_query():
    assert build_query([]) == ""


def test_url_round_trips_query():
    q = 'TITLE-ABS-KEY("food security") AND PUBYEAR > 2023'
    url = results_url(q)
    assert url.startswith("https://www.scopus.com/results/results.uri?")
    assert parse_qs(urlparse(url).query)["s"] == [q]
    assert " " not in url and '"' not in url


def test_year_split():
    assert year_chunks(2021, 2025, 2) == [(2021, 2022), (2023, 2024), (2025, 2025)]
    q = build_query(["x"], year_from=2020, year_to=2025, doc_types=["ar"])
    assert with_years(q, 2022, 2022) == "TITLE-ABS-KEY(x) AND DOCTYPE(ar) AND PUBYEAR > 2021 AND PUBYEAR < 2023"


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
