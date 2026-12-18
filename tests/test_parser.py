"""Ayrıştırıcı testleri. Çalıştırma: python tests/test_parser.py  (ya da pytest)

Veriler uydurmadır; gerçek Scopus dışa aktarımlarındaki biçimleri taklit eder.
"""
import io
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scopus_parser import (  # noqa: E402
    MATCH_CORR_ONLY, MATCH_EXACT, MATCH_PROBABLE, canonical_country, combine_exports,
    country_from_address, deduplicate, extract_contacts, is_turkish, parse_correspondence,
    read_scopus_csv,
)


def paper(authors, full, affil, corr, title="T", year="2025", eid="e1", doi=""):
    return {"Authors": authors, "Author full names": full, "Authors with affiliations": affil,
            "Correspondence Address": corr, "Title": title, "Year": year, "EID": eid, "DOI": doi}


def run(*rows):
    return extract_contacts(pd.DataFrame(list(rows)))


def test_name_is_full_and_affiliation_has_no_given_name():
    out = run(paper(
        "Maghsoudi, M.; Kermani, M.A.M.A.",
        "Maghsoudi, Mehrdad (111); Kermani, Mehrdad Agha (222)",
        "Maghsoudi, Mehrdad, Dept A, Univ A, Tehran, Iran; Kermani, Mehrdad Agha, Dept B, Univ B, Tehran, Iran",
        "M.A. Kermani; Dept B, Univ B, Tehran, Iran; email: kermani@univb.example",
    ))
    r = out.iloc[0]
    assert r["Yazar Adı"] == "Mehrdad Agha Kermani"
    assert r["Soyad"] == "Kermani" and r["Ad"] == "Mehrdad Agha"
    assert r["Kurum"] == "Dept B, Univ B, Tehran"
    assert r["Ülke"] == "Iran"
    assert r["Scopus Yazar ID"] == "222"
    assert r["Eşleşme"] == MATCH_EXACT


def test_surname_inside_other_word_does_not_match():
    # "Ali" geçiyor: "King Khalid"; eski kod Ali'ye Ansari'nin e-postasını veriyordu.
    out = run(paper(
        "Ali, S.; Ansari, K.B.",
        "Ali, Sami (1); Ansari, Khalid B. (2)",
        "Ali, Sami, King Khalid University, Abha, Saudi Arabia; Ansari, Khalid B., King Khalid University, Abha, Saudi Arabia",
        "K.B. Ansari; King Khalid University, Abha, 61411, Saudi Arabia; email: kb@kku.example",
    ))
    assert len(out) == 1
    assert out.iloc[0]["Soyad"] == "Ansari"


def test_short_surnames_go_to_right_person():
    out = run(paper(
        "Li, Y.; Ma, J.; Ge, H.",
        "Li, Yan (1); Ma, Jun (2); Ge, Hui (3)",
        "Li, Yan, U, Beijing, China; Ma, Jun, U, Beijing, China; Ge, Hui, U, Beijing, China",
        "J. Ma; U, Beijing, China; email: ma@u.example",
    ))
    assert list(out["Soyad"]) == ["Ma"]


def test_second_corresponding_author_keeps_own_email():
    out = run(paper(
        "Chen, M.; Li, Y.",
        "Chen, Meng (1); Li, Yu (2)",
        "Chen, Meng, Inst X, Nanjing, China; Li, Yu, Inst Y, Wuhan, China",
        "M. Chen; Inst X, Nanjing, 210042, China; email: chen@x.example; Y. Li; Inst Y, Wuhan, China; email: li@y.example",
    ))
    pairs = dict(zip(out["E-posta"], out["Soyad"]))
    assert pairs == {"chen@x.example": "Chen", "li@y.example": "Li"}


def test_same_surname_uses_initial():
    out = run(paper(
        "Zhang, L.; Zhang, R.",
        "Zhang, Liguang (1); Zhang, Ruyu (2)",
        "Zhang, Liguang, U, Ya'an, China; Zhang, Ruyu, U, Ya'an, China",
        "R. Zhang; U, Ya'an, China; email: rz@u.example",
    ))
    assert out.iloc[0]["Ad"] == "Ruyu"


def test_spelling_variants_match():
    out = run(
        paper("Hassan Shah, W.U.H.", "Hassan Shah, Wasi Ul (1)", "Hassan Shah, Wasi Ul, U, Hangzhou, China",
              "W.U.H. Shah; U, Hangzhou, 310015, China; email: s@u.example", eid="a"),
        paper("El-Metwally, N.M.", "El-Metwally, Nashwa M. (2)", "El-Metwally, Nashwa M., UQU, Makkah, Saudi Arabia",
              "N.M. El-Metwaly; UQU, Makkah, 24230, Saudi Arabia; email: n@u.example", eid="b"),
        paper("Alarcón, O.R.", "Alarcón, Orlando R. (3)", "Alarcón, Orlando R., Mines, Golden, CO, United States",
              "O.R. Alarcon; Mines, Golden, United States; email: o@u.example", eid="c"),
        paper("Parga-Dans, E.", "Parga-Dans, Eva (4)", "Parga-Dans, Eva, IPNA, La Laguna, Spain",
              "E. Parga Dans; IPNA, La Laguna, Spain; email: e@u.example", eid="d"),
    )
    assert list(out["Soyad"]) == ["Hassan Shah", "El-Metwally", "Alarcón", "Parga-Dans"]
    assert set(out["Eşleşme"]) <= {MATCH_EXACT, MATCH_PROBABLE}


def test_unmatched_corresponding_author_is_not_lost():
    out = run(paper(
        "O.R.; Santi, P.", "O.R. (9); Santi, Paul (8)",
        "null, null, Mines, Golden, CO, United States; Santi, Paul, Mines, Golden, CO, United States",
        "O.R. Alarcon; Colorado School of Mines, Golden, United States; email: orl@mines.example",
    ))
    r = out.iloc[0]
    assert r["E-posta"] == "orl@mines.example"
    assert r["Eşleşme"] == MATCH_CORR_ONLY
    assert r["Soyad"] == "Alarcon" and r["Ülke"] == "United States"


def test_same_surname_different_initial_is_not_guessed():
    out = run(paper(
        "Rao, V.L.; Bitra, J.", "Rao, V. Lakshmana (1); Bitra, Janardhan (2)",
        "Rao, V. Lakshmana, CVR, Hyderabad, India; Bitra, Janardhan, CVR, Hyderabad, India",
        "B.J. Rao; CVR College of Engineering, Hyderabad, India; email: jb@cvr.example",
    ))
    r = out.iloc[0]
    assert r["Yazar Adı"] == "B.J. Rao" and r["Eşleşme"] == MATCH_CORR_ONLY


def test_country_from_email_when_no_address():
    out = run(paper("Cipriani, L.", "Cipriani, Laura (1)", "Cipriani, Laura",
                    "L. Cipriani; email: l.c@tudelft.nl"))
    assert out.iloc[0]["Ülke"] == "Netherlands"


def test_apostrophe_in_email():
    people = parse_correspondence("R. M'Barek; JRC, Seville, Spain; email: robert.m'barek@ec.europa.eu")
    assert people[0]["emails"] == ["robert.m'barek@ec.europa.eu"]


def test_truncated_email_is_ignored():
    assert parse_correspondence("X. Cui; U, Jinan, China; email: cui") == []


def test_country_names_are_normalised():
    assert canonical_country("Russian Federation") == "Russia"
    assert canonical_country("Viet Nam") == "Vietnam"
    assert canonical_country("Türkiye") == "Turkey"
    assert canonical_country("Cote d'Ivoire") == "Côte d'Ivoire"
    assert country_from_address("Dept, Univ, Seoul, Korea, Republic of") == "South Korea"
    assert country_from_address("Univ, Jeddah, Saudi Arabia 21589") == "Saudi Arabia"
    assert country_from_address("Univ, Hong Kong") == "Hong Kong"


def test_turkish_filter():
    assert is_turkish({"E-posta": "a@selcuk.edu.tr", "Ülke": "Germany"})
    assert is_turkish({"E-posta": "a@gmail.com", "Ülke": "Turkey"})
    assert not is_turkish({"E-posta": "a@uni.de", "Ülke": "Germany"})


def test_deduplicate_counts_papers():
    rows = [paper("Ma, J.", "Ma, Jun (2)", "Ma, Jun, U, Beijing, China",
                  "J. Ma; U, Beijing, China; email: Ma@U.example", title=f"Paper {i}", year=str(2020 + i), eid=f"e{i}")
            for i in range(3)]
    people = deduplicate(run(*rows))
    assert len(people) == 1
    r = people.iloc[0]
    assert r["Makale Sayısı"] == 3 and r["Son Makale Yılı"] == 2022 and r["Son Makale Başlığı"] == "Paper 2"
    assert r["Scopus Profili"].endswith("authorId=2")


def test_combine_exports_drops_same_paper():
    a = pd.DataFrame([{"EID": "x", "Title": "A"}, {"EID": "y", "Title": "B"}])
    b = pd.DataFrame([{"EID": "y", "Title": "B"}, {"EID": "z", "Title": "C"}])
    df, dropped = combine_exports([a, b])
    assert len(df) == 3 and dropped == 1



def test_combine_exports_falls_back_to_doi_when_eid_blank():
    a = pd.DataFrame([{"EID": "2-s2.0-1", "DOI": "10.1/a", "Title": "A"}, {"EID": "", "DOI": "10.1/b", "Title": "B"}])
    b = pd.DataFrame([{"EID": None, "DOI": "10.1/B", "Title": "B, with a corrected title"}])
    df, dropped = combine_exports([a, b])
    assert dropped == 1 and len(df) == 2


def test_deduplicate_keeps_different_papers_with_same_title():
    rows = [paper("Ma, J.", "Ma, Jun (2)", "Ma, Jun, U, Beijing, China",
                  "J. Ma; U, Beijing, China; email: ma@u.example", title="Editorial", eid=f"e{i}")
            for i in range(2)]
    assert deduplicate(run(*rows)).iloc[0]["Makale Sayısı"] == 2


def test_empty_csv_raises_value_error():
    for data in (b"", b"\n\n"):
        try:
            read_scopus_csv(io.BytesIO(data))
        except ValueError as exc:
            assert "boş" in str(exc)
        else:
            raise AssertionError("ValueError bekleniyordu")


def test_known_author_emails_uses_only_trusted_and_unambiguous_matches():
    from scopus_parser import MATCH_CORR_ONLY, MATCH_EXACT, MATCH_PROBABLE, MATCH_TEXT_AUTHOR, MATCH_TEXT_ONLY
    from scopus_parser import known_author_emails
    rows = pd.DataFrame([
        {"Scopus Yazar ID": "1", "E-posta": "Old@x.org", "Eşleşme": MATCH_EXACT, "Yıl": 2019},
        {"Scopus Yazar ID": "1", "E-posta": "new@x.org", "Eşleşme": MATCH_EXACT, "Yıl": 2024},   # en yeni kazanır
        {"Scopus Yazar ID": "1", "E-posta": "pdf@x.org", "Eşleşme": MATCH_TEXT_AUTHOR, "Yıl": 2025},  # daha az güvenilir
        {"Scopus Yazar ID": "2", "E-posta": "b@y.org", "Eşleşme": MATCH_PROBABLE, "Yıl": 2020},
        {"Scopus Yazar ID": "3", "E-posta": "lab@z.org", "Eşleşme": MATCH_EXACT, "Yıl": 2020},   # ortak adres
        {"Scopus Yazar ID": "4", "E-posta": "lab@z.org", "Eşleşme": MATCH_EXACT, "Yıl": 2021},
        {"Scopus Yazar ID": "", "E-posta": "noid@x.org", "Eşleşme": MATCH_EXACT, "Yıl": 2020},
        {"Scopus Yazar ID": "5", "E-posta": "c@x.org", "Eşleşme": MATCH_CORR_ONLY, "Yıl": 2020},  # kimliğe bağlı değil
        {"Scopus Yazar ID": "6", "E-posta": "d@x.org", "Eşleşme": MATCH_TEXT_ONLY, "Yıl": 2020},
        {"Scopus Yazar ID": "7", "E-posta": "e@x.org", "Eşleşme": MATCH_TEXT_AUTHOR, "Yıl": 2020},
    ])
    assert known_author_emails(rows) == {"1": "new@x.org", "2": "b@y.org", "7": "e@x.org"}
    assert known_author_emails(pd.DataFrame()) == {}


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
