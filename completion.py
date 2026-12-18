"""Elle tamamlama: sunucudan e-postayla gelen Excel + kullanıcının kaydettiği PDF'ler -> güncel Excel.

CSV'lerin yeniden yüklenmesi gerekmez: Excel'in gizli "_yazarlar" sayfası okunamayan makalelerin yazar
listelerini taşır, PDF'teki e-postalar bunlarla yazarlara bağlanır. Streamlit'e bağımlı değildir.
"""
import io

import pandas as pd

from fulltext import SOURCE_UPLOAD, ST_OK, fulltext_contacts, match_title, normalize_doi, read_uploaded_pdf
from report import AUTHOR_SHEET, BLOCKED_SHEET, PEOPLE_SHEET, build_people, to_excel
from scopus_parser import NEEDED_COLUMNS, extract_contacts, sort_people

ONE_ROW_COLUMN = "Makale Sayısı"  # yalnız "her e-posta tek satır" biçiminde bulunur
_NUMERIC = ("Makale Sayısı", "Son Makale Yılı", "Yıl", "E-postasız Yazar")


class NotAResultFile(ValueError):
    pass


def read_workbook(data: bytes) -> dict:
    """Sonuç Excel'ini okur: people, blocked, authors (DataFrame'ler)."""
    try:
        sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, dtype=str, keep_default_na=False)
    except Exception as exc:  # noqa: BLE001 - Excel değil ya da bozuk
        raise NotAResultFile("Dosya okunamadı; e-postayla gelen .xlsx dosyasını yükleyin.") from exc
    if PEOPLE_SHEET not in sheets:
        raise NotAResultFile("Bu dosya Uluslararası Partner Bulucu sonuç dosyası değil ('Kişiler' sayfası yok).")
    if BLOCKED_SHEET not in sheets:
        raise NotAResultFile("Dosyada 'Okunamayan Makaleler' sayfası yok: tamamlanacak makale kalmamış.")
    if AUTHOR_SHEET not in sheets:
        raise NotAResultFile("Dosya eski sürümle üretilmiş (yazar listesi yok); yeni bir analizle gelen dosyayı "
                             "kullanın ya da CSV'leri 2. sekmeye yükleyip 3. sekmede tamamlayın.")
    out = {}
    for key, name in (("people", PEOPLE_SHEET), ("blocked", BLOCKED_SHEET), ("authors", AUTHOR_SHEET)):
        df = sheets[name]
        for col in _NUMERIC:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
        out[key] = df
    out["blocked"]["_doi"] = out["blocked"]["DOI"].map(normalize_doi)
    return out


def match_pdf(data: bytes, wb: dict) -> tuple[str, dict | None, str]:
    """PDF'i okunamayan makalelerden biriyle eşler. Dönüş: (doi, sonuç, açıklama)."""
    doi, emails, first_page = read_uploaded_pdf(data)
    blocked = wb["blocked"]
    wanted = set(blocked["_doi"])
    if doi not in wanted:
        doi = match_title(first_page, dict(zip(blocked["_doi"], blocked["Makale"])))
    if not doi:
        return "", None, "listedeki okunamayan makalelerden hiçbiriyle eşleşmedi"
    result = {"doi": doi, "status": ST_OK, "source": SOURCE_UPLOAD, "emails": emails, "note": "", "link": ""}
    return doi, result, f"{len(emails)} e-posta"


def complete(wb: dict, results: dict[str, dict], f: dict) -> tuple[bytes, dict]:
    """Yüklenen PDF sonuçlarını Excel'e ekler. Dönüş: (yeni Excel, sayılar).

    f'den ülke ve eşleşme süzgeci alınır; satır biçimi (her e-posta tek satır mı) kenar çubuğundan değil
    Excel'in kendisinden okunur, yoksa sütunlar uyuşmaz ve yeni satırların makale bilgisi boş kalır.
    """
    people, blocked, authors = wb["people"], wb["blocked"], wb["authors"]
    f = dict(f, one_row=ONE_ROW_COLUMN in people.columns)
    done = {d for d, r in results.items() if r["status"] == ST_OK}
    papers = authors.assign(_doi=authors["DOI"].map(normalize_doi))
    papers = papers[papers["_doi"].isin(done)].drop(columns="_doi")
    known = extract_contacts(pd.DataFrame(columns=sorted(NEEDED_COLUMNS)))
    new = fulltext_contacts(papers, {d: results[d] for d in done}, known)
    have = set(people["E-posta"].astype(str).str.lower())
    new = new[~new["E-posta"].str.lower().isin(have)]
    added = build_people(new, f) if len(new) else new.iloc[0:0]
    added = added.reindex(columns=people.columns, fill_value="")
    merged = sort_people(pd.concat([people, added], ignore_index=True)) if len(added) else people
    remaining = blocked[~blocked["_doi"].isin(done)].drop(columns="_doi")
    left_authors = authors[~authors["DOI"].map(normalize_doi).isin(done)]
    stats = {"pdf": len(done), "new_emails": int(new["E-posta"].str.lower().nunique()) if len(new) else 0,
             "added_rows": len(added), "remaining": len(remaining)}
    return to_excel(merged, remaining, left_authors), stats
