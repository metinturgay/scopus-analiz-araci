"""Kişi listesinin süzülmesi ve Excel'e yazılması; arayüz (app.py) ve sunucu işçisi (worker.py) ortak kullanır.

Streamlit'e bağımlı değildir.
"""
import io
import urllib.parse
from functools import lru_cache
from itertools import zip_longest

import pandas as pd

from scopus_parser import (
    MATCH_CORR_ONLY, MATCH_TEXT_ONLY, TR_COUNTRY, canonical_country, deduplicate, parse_authors, sort_people,
    _split_list, country_from_address, split_full_author,
)

MODE_ALL = "Tüm dünya"
MODE_NO_TR = "Tüm dünya (Türkiye hariç)"
MODE_SELECT = "Ülke seçimi"

PEOPLE_SHEET = "Kişiler"
BLOCKED_SHEET = "Okunamayan Makaleler"
AUTHOR_SHEET = "_yazarlar"  # gizli: okunamayan makalelerin yazar listeleri (Excel'le tamamlama için)
AUTHOR_COLUMNS = ["DOI", "EID", "Title", "Year", "Authors", "Author full names", "Authors with affiliations"]
_CELL_LIMIT = 32_000   # Excel hücre sınırı 32.767 karakter
_URL_LIMIT = 2_000     # Excel bağlantı sınırı 2.079 karakter; sayfa başına 65.530 bağlantı


def build_people(contacts: pd.DataFrame, f: dict) -> pd.DataFrame:
    """f: mode, selected (ülke adları), one_row, keep_corr_only."""
    filtered = contacts
    if not f["keep_corr_only"]:
        filtered = filtered[~filtered["Eşleşme"].isin([MATCH_CORR_ONLY, MATCH_TEXT_ONLY])]
    if f["mode"] == MODE_NO_TR:  # is_turkish'in vektörel hali (satır satır apply büyük veride yavaş)
        turkish = (filtered["Ülke"] == TR_COUNTRY) | filtered["E-posta"].astype(str).str.lower().str.endswith(".tr")
        filtered = filtered[~turkish]
    elif f["mode"] == MODE_SELECT:
        wanted = {s.casefold() for s in f["selected"]}
        filtered = filtered[filtered["Ülke"].str.casefold().isin(wanted)]
    if f["one_row"]:
        return deduplicate(filtered)
    return sort_people(filtered.drop(columns=["EID"]))


def to_excel(people: pd.DataFrame, blocked: pd.DataFrame | None = None,
             authors: pd.DataFrame | None = None) -> bytes:
    """Kişiler + Ülke Özeti sayfaları; blocked verilirse "Okunamayan Makaleler" (bağlantılar tıklanır),
    authors verilirse gizli "_yazarlar" sayfası da eklenir."""
    widths = {
        "Yazar Adı": 28, "Ad": 18, "Soyad": 18, "E-posta": 32, "Ülke": 16, "Kurum": 55,
        "Scopus Yazar ID": 16, "Scopus Profili": 30, "Eşleşme": 20, "Makale Sayısı": 13,
        "Son Makale Yılı": 14, "Son Makale Başlığı": 60, "Son Makale DOI": 28, "Makaleler": 80,
        "Makale Başlığı": 60, "Yıl": 8, "DOI": 28, "EID": 22, "Kaynak": 24,
    }
    output = io.BytesIO()
    options = {"strings_to_formulas": False, "strings_to_urls": False}
    with pd.ExcelWriter(output, engine="xlsxwriter", engine_kwargs={"options": options}) as writer:
        people.to_excel(writer, index=False, sheet_name=PEOPLE_SHEET)
        sheet = writer.sheets[PEOPLE_SHEET]
        for i, col in enumerate(people.columns):
            sheet.set_column(i, i, widths.get(col, 15))
        sheet.freeze_panes(1, 0)
        if len(people):
            sheet.autofilter(0, 0, len(people), len(people.columns) - 1)

        summary = (people["Ülke"].replace("", "(bilinmiyor)").value_counts()
                   .rename_axis("Ülke").reset_index(name="Kişi Sayısı"))
        summary.to_excel(writer, index=False, sheet_name="Ülke Özeti")
        writer.sheets["Ülke Özeti"].set_column(0, 0, 28)
        writer.sheets["Ülke Özeti"].set_column(1, 1, 12)

        if blocked is not None and len(blocked):
            blocked.to_excel(writer, index=False, sheet_name=BLOCKED_SHEET)
            sheet = writer.sheets[BLOCKED_SHEET]
            for i, col in enumerate(blocked.columns):
                sheet.set_column(i, i, {"Bağlantı": 45, "Makale": 70, "Ayrıntı": 60}.get(col, 16))
            sheet.freeze_panes(1, 0)
            sheet.autofilter(0, 0, len(blocked), len(blocked.columns) - 1)
            if "Bağlantı" in blocked.columns:
                col = list(blocked.columns).index("Bağlantı")
                for r, url in enumerate(blocked["Bağlantı"].astype(str)[:65_000], start=1):
                    if url.startswith("http") and len(url) <= _URL_LIMIT:
                        sheet.write_url(r, col, url, string=url)
        if authors is not None and len(authors):
            table = authors.reindex(columns=AUTHOR_COLUMNS, fill_value="").fillna("").astype(str)
            table = table.apply(lambda c: c.str.slice(0, _CELL_LIMIT))
            table.to_excel(writer, index=False, sheet_name=AUTHOR_SHEET)
            writer.sheets[AUTHOR_SHEET].hide()
    return output.getvalue()


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower()


def interleave_by_host(dois: list[str], oa: dict) -> list[str]:
    """Aynı siteye art arda istek düşmesin diye makaleleri siteler arasında sırayla dizer."""
    groups: dict[str, list[str]] = {}
    for d in dois:
        info = oa[d]
        first = (["pmc://hazir"] if info.get("pmc_emails") else []) + info["pdf_urls"] + [info.get("landing") or ""]
        groups.setdefault(host_of(first[0]), []).append(d)
    ordered = []
    for batch in zip_longest(*groups.values()):
        ordered.extend(d for d in batch if d)
    return ordered


# Verimli makaleler önce: Scopus'ta e-postası bilinmeyen yazar sayısı çok olan makale daha çok yeni adres verir.
_TIERS = (6, 3, 1, 0)


_ID_RE = r"\((\d+)\)\s*(?:;|$)"   # "Author full names": "Soyad, Ad (57190000000); ..."


def _paper_score(n_authors: int, known_in_paper: int, has_corr: bool) -> int:
    """E-postası bilinmeyen yazar sayısı. Yazışma e-postası kimliğe bağlanamamış olabilir (yalnız yazışma
    adresi): en az o kadar yazar bilinir; kimlikle bilinenler de düşülür."""
    return max(0, n_authors - max(known_in_paper, int(has_corr)))


def paper_scores(papers: pd.DataFrame, normalize, known_ids=None) -> dict[str, int]:
    """DOI -> e-postası bilinmeyen yazar sayısı (yaklaşık: yazar sayısı - e-postası bilinen yazar).

    known_ids: e-postası zaten bilinen Scopus yazar kimlikleri (aynı CSV'lerde başka makalenin sorumlu yazarı
    ya da ortak önbellek; `known_author_emails`). Verilmezse yalnız yazışma e-postası düşülür."""
    if "DOI" not in papers.columns:
        return {}
    authors = papers.get("Authors", pd.Series("", index=papers.index)).fillna("").astype(str)
    n = authors.map(lambda a: len([x for x in a.split(";") if x.strip()]))
    corr = papers.get("Correspondence Address", pd.Series("", index=papers.index)).fillna("").astype(str)
    has_corr = corr.str.contains("@", regex=False).astype(int)
    if known_ids:
        full = papers.get("Author full names", pd.Series("", index=papers.index)).fillna("").astype(str)
        known = full.str.findall(_ID_RE).map(lambda ids: sum(1 for i in ids if i in known_ids))
        score = (n - pd.concat([known, has_corr], axis=1).max(axis=1)).clip(lower=0)
    else:
        score = (n - has_corr).clip(lower=0)
    out: dict[str, int] = {}
    for doi, sc in zip(papers["DOI"].map(normalize), score):
        if doi:
            out[doi] = max(out.get(doi, 0), int(sc))
    return out


PREFILTER_COUNTRY = "seçilen ülkelerde yazarı yok"
PREFILTER_KNOWN = "tüm yazarların e-postası biliniyor"


@lru_cache(maxsize=200_000)
def _tail_country(tail: str) -> str | None:
    return canonical_country(country_from_address(tail))


@lru_cache(maxsize=200_000)
def _entry_country(entry: str) -> str | None:
    return canonical_country(parse_authors({"Authors with affiliations": entry})[0]["country"])


def _affiliation_country(entry: str) -> str | None:
    """Yazar girdisinin ("Soyad, Ad, Kurum, ..., Ülke") ülkesi, parse_authors ile aynı sonuç.

    parse_authors adı (en çok ilk iki parça) atıp kalandan `country_from_address` ile bulur; o da yalnız son üç
    parçaya bakar. Ad dışında en az üç parça varsa yalnız son üç parça yeter: önbellek bu kısa anahtarla
    tutulur (aynı kurum binlerce yazarda tekrar eder)."""
    parts = entry.rsplit(",", 3)
    if len(parts) == 4 and parts[0].count(",") >= 1 and all(p.strip() for p in parts[1:]):
        return _tail_country(", ".join(p.strip() for p in parts[1:]))
    return _entry_country(entry)


def _ids_and_countries(row: dict) -> list[tuple[str, str | None]]:
    """[(Scopus yazar kimliği, ülke ya da None)]; parse_authors'un hizalamasıyla (listeler eşit uzunlukta
    değilse o liste kullanılmaz), ama ad ayrıştırması yapılmadan (büyük veride ~10 kat hızlı)."""
    short = _split_list(row.get("Authors"))
    full = _split_list(row.get("Author full names"))
    affil = _split_list(row.get("Authors with affiliations"))
    count = max(len(short), len(full), len(affil))
    ids = [split_full_author(x)[2] for x in full] if len(full) == count else [""] * count
    countries = [_affiliation_country(x) for x in affil] if len(affil) == count else [None] * count
    return list(zip(ids, countries))


def country_filter(f: dict):
    """Kenar çubuğu süzgecine göre ülke -> hedef mi? Ülke belirsizse (None) hedef sayılır (güvenli taraf)."""
    wanted = {s.casefold() for s in f.get("selected", ())}
    mode = f.get("mode")

    def relevant(country: str | None) -> bool:
        if country is None:
            return True
        if mode == MODE_SELECT:
            return country.casefold() in wanted
        if mode == MODE_NO_TR:
            return country != TR_COUNTRY
        return True
    return relevant


def eligible_dois(papers: pd.DataFrame, f: dict, normalize, known_ids=frozenset()) -> tuple[list[str], dict]:
    """Açık erişim sorgusuna ve tam metin okumaya değecek DOI'ler (ön süzgeç; ağ isteği yok).

    Elenenler (yeni adres veremeyeceği bilinen makaleler):
      - Ülke seçimi: tüm yazarlarının ülkesi bilinen ve hiçbiri seçilen ülkelerde olmayan makale;
        Türkiye hariç: tüm yazarları Türkiye adresli makale. Ülkesi belirsiz yazar varsa makale tutulur
        (güvenli taraf). Ülke, tam metinden gelen adrese verilecek ülkeyle aynı yoldan bulunur
        (yazarın kurumu, `fulltext_contacts`).
      - Hedef ülkelerdeki (ya da ülkesi belirsiz) yazarlarının hepsinin e-postası zaten bilinen makale
        (yazışma adresi ya da `known_ids`). Yazar listesi olmayan makale tutulur.
    Dönüş: (DOI'ler, sayfadaki sırayla, tekil), {neden: elenen makale sayısı}.
    """
    if "DOI" not in papers.columns:
        return [], {}
    relevant = country_filter(f)

    known_ids = known_ids or frozenset()
    keep: dict[str, None] = {}
    dropped: dict[str, str] = {}
    cols = [c for c in ("DOI", "Authors", "Author full names", "Authors with affiliations",
                        "Correspondence Address") if c in papers.columns]
    for row in papers[cols].to_dict("records"):
        doi = normalize(row.get("DOI"))
        if not doi or doi in keep:
            continue
        authors = _ids_and_countries(row)
        if authors:
            rel = [relevant(c) for _, c in authors]
            if not any(rel):
                dropped.setdefault(doi, PREFILTER_COUNTRY)
                continue
            known = [bool(i) and i in known_ids for i, _ in authors]
            has_corr = "@" in str(row.get("Correspondence Address") or "")
            open_relevant = sum(1 for r, k in zip(rel, known) if r and not k)
            if open_relevant == 0 or _paper_score(len(authors), sum(known), has_corr) == 0:
                dropped.setdefault(doi, PREFILTER_KNOWN)
                continue
        keep[doi] = None
        dropped.pop(doi, None)  # aynı DOI'nin başka satırı uygun
    counts: dict[str, int] = {}
    for why in dropped.values():
        counts[why] = counts.get(why, 0) + 1
    return list(keep), counts


def author_table(papers: pd.DataFrame, dois: set[str], normalize) -> pd.DataFrame:
    """Verilen DOI'lerin yazar listeleri (gizli "_yazarlar" sayfası için)."""
    if "DOI" not in papers.columns:
        return pd.DataFrame(columns=AUTHOR_COLUMNS)
    rows = papers[papers["DOI"].map(normalize).isin(dois)]
    return rows.reindex(columns=AUTHOR_COLUMNS).drop_duplicates("DOI")


def prioritize(dois: list[str], oa: dict, scores: dict[str, int]) -> list[str]:
    """Hazır gelenler en önde (ağ isteği yok: PMC, Springer XML, kapalı makalenin PubMed üstverisi); sonra verim
    katmanları, her katman siteler arasında dağıtılır."""
    def ready_now(info):
        return bool(info.get("pmc_emails") or info.get("springer_emails")
                    or (not info.get("is_oa") and info.get("pubmed_emails")))
    ready = [d for d in dois if ready_now(oa[d])]
    rest = [d for d in dois if not ready_now(oa[d])]
    ordered = list(ready)
    for i, floor in enumerate(_TIERS):
        ceiling = _TIERS[i - 1] if i else None
        tier = [d for d in rest if scores.get(d, 0) >= floor and (ceiling is None or scores.get(d, 0) < ceiling)]
        tier.sort(key=lambda d: -scores.get(d, 0))
        ordered.extend(interleave_by_host(tier, oa))
    return ordered
