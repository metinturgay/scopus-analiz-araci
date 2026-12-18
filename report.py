"""Kişi listesinin süzülmesi ve Excel'e yazılması; arayüz (app.py) ve sunucu işçisi (worker.py) ortak kullanır.

Streamlit'e bağımlı değildir.
"""
import io
import urllib.parse
from itertools import zip_longest

import pandas as pd

from scopus_parser import MATCH_CORR_ONLY, MATCH_TEXT_ONLY, TR_COUNTRY, deduplicate, sort_people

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


def paper_scores(papers: pd.DataFrame, normalize) -> dict[str, int]:
    """DOI -> e-postası Scopus'ta bilinmeyen yazar sayısı (yaklaşık: yazar sayısı - yazışma e-postası)."""
    if "DOI" not in papers.columns:
        return {}
    authors = papers.get("Authors", pd.Series("", index=papers.index)).fillna("").astype(str)
    n = authors.map(lambda a: len([x for x in a.split(";") if x.strip()]))
    corr = papers.get("Correspondence Address", pd.Series("", index=papers.index)).fillna("").astype(str)
    score = (n - corr.str.contains("@", regex=False).astype(int)).clip(lower=0)
    out: dict[str, int] = {}
    for doi, sc in zip(papers["DOI"].map(normalize), score):
        if doi:
            out[doi] = max(out.get(doi, 0), int(sc))
    return out


def author_table(papers: pd.DataFrame, dois: set[str], normalize) -> pd.DataFrame:
    """Verilen DOI'lerin yazar listeleri (gizli "_yazarlar" sayfası için)."""
    if "DOI" not in papers.columns:
        return pd.DataFrame(columns=AUTHOR_COLUMNS)
    rows = papers[papers["DOI"].map(normalize).isin(dois)]
    return rows.reindex(columns=AUTHOR_COLUMNS).drop_duplicates("DOI")


def prioritize(dois: list[str], oa: dict, scores: dict[str, int]) -> list[str]:
    """PMC'den hazır gelenler en önde (ağ isteği yok); sonra verim katmanları, her katman siteler arasında dağıtılır."""
    ready = [d for d in dois if oa[d].get("pmc_emails")]
    rest = [d for d in dois if not oa[d].get("pmc_emails")]
    ordered = list(ready)
    for i, floor in enumerate(_TIERS):
        ceiling = _TIERS[i - 1] if i else None
        tier = [d for d in rest if scores.get(d, 0) >= floor and (ceiling is None or scores.get(d, 0) < ceiling)]
        tier.sort(key=lambda d: -scores.get(d, 0))
        ordered.extend(interleave_by_host(tier, oa))
    return ordered
