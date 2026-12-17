"""Anahtar kelimelerden Scopus gelişmiş arama sorgusu ve sonuç bağlantısı üretir.

Site Scopus'a kendisi bağlanmaz: kullanıcı bağlantıyı kendi kurum girişiyle açar,
sonuçları CSV olarak indirir ve analiz için siteye yükler.
"""

from __future__ import annotations

import re
from urllib.parse import quote

SEARCH_FIELDS = {
    "Başlık, özet, anahtar kelime": "TITLE-ABS-KEY",
    "Yalnız başlık": "TITLE",
    "Yalnız anahtar kelimeler": "KEY",
    "Tüm alanlar": "ALL",
}

DOC_TYPES = {
    "Makale": "ar",
    "Derleme": "re",
    "Bildiri": "cp",
    "Kitap bölümü": "ch",
    "Kitap": "bk",
}

# Scopus konu alanı kodları (SUBJAREA)
SUBJECT_AREAS = {
    "Agricultural and Biological Sciences": "AGRI",
    "Arts and Humanities": "ARTS",
    "Biochemistry, Genetics and Molecular Biology": "BIOC",
    "Business, Management and Accounting": "BUSI",
    "Chemical Engineering": "CENG",
    "Chemistry": "CHEM",
    "Computer Science": "COMP",
    "Decision Sciences": "DECI",
    "Dentistry": "DENT",
    "Earth and Planetary Sciences": "EART",
    "Economics, Econometrics and Finance": "ECON",
    "Energy": "ENER",
    "Engineering": "ENGI",
    "Environmental Science": "ENVI",
    "Health Professions": "HEAL",
    "Immunology and Microbiology": "IMMU",
    "Materials Science": "MATE",
    "Mathematics": "MATH",
    "Medicine": "MEDI",
    "Multidisciplinary": "MULT",
    "Neuroscience": "NEUR",
    "Nursing": "NURS",
    "Pharmacology, Toxicology and Pharmaceutics": "PHAR",
    "Physics and Astronomy": "PHYS",
    "Psychology": "PSYC",
    "Social Sciences": "SOCI",
    "Veterinary": "VETE",
}

EXPORT_LIMIT = 20_000

# Sitedeki ülke adı -> Scopus'un AFFILCOUNTRY'de kullandığı ad (farklı olanlar)
_SCOPUS_COUNTRY = {
    "Russia": "Russian Federation",
    "Vietnam": "Viet Nam",
    "Côte d'Ivoire": "Cote d'Ivoire",
    "DR Congo": "Democratic Republic Congo",
    "Brunei": "Brunei Darussalam",
    "Syria": "Syrian Arab Republic",
    "Réunion": "Reunion",
    "Curaçao": "Curacao",
}


def scopus_country_name(name: str) -> str:
    return _SCOPUS_COUNTRY.get(name, name)
RESULTS_URL = "https://www.scopus.com/results/results.uri?sort=plf-f&src=s&sot=a&sdt=a&s={q}&origin=searchadvanced"


def split_terms(text: str) -> list[str]:
    """Satır ya da noktalı virgülle ayrılmış terimleri temizler."""
    parts = re.split(r"[\n;]+", str(text or ""))
    out = []
    for p in parts:
        p = re.sub(r"\s+", " ", p.replace('"', "").replace("“", "").replace("”", "")).strip()
        if p and p not in out:
            out.append(p)
    return out


def _term(term: str) -> str:
    """Çok kelimeli terimi tam ifade olarak tırnağa alır; tek kelimeyi (ve * jokerini) olduğu gibi bırakır."""
    if " " in term or "-" in term:
        return f'"{term}"'
    return term


def _or_group(items: list[str]) -> str:
    return items[0] if len(items) == 1 else "(" + " OR ".join(items) + ")"


def build_query(
    terms: list[str],
    *,
    field: str = "TITLE-ABS-KEY",
    match_all: bool = True,
    exclude_terms: list[str] | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    doc_types: list[str] | None = None,
    subject_areas: list[str] | None = None,
    countries: list[str] | None = None,
    english_only: bool = False,
) -> str:
    """Scopus gelişmiş arama sorgusu üretir.

    >>> build_query(["food security", "climate change"], year_from=2024, year_to=2025, doc_types=["ar"])
    'TITLE-ABS-KEY("food security" AND "climate change") AND PUBYEAR > 2023 AND PUBYEAR < 2026 AND DOCTYPE(ar)'
    """
    if not terms:
        return ""
    joiner = " AND " if match_all else " OR "
    query = f"{field}({joiner.join(_term(t) for t in terms)})"
    query += year_clause(year_from, year_to)
    if doc_types:
        query += " AND " + _or_group([f"DOCTYPE({d})" for d in doc_types])
    if subject_areas:
        query += " AND " + _or_group([f"SUBJAREA({s})" for s in subject_areas])
    if countries:
        query += " AND " + _or_group([f'AFFILCOUNTRY("{c}")' for c in countries])
    if english_only:
        query += " AND LANGUAGE(english)"
    if exclude_terms:
        # Scopus'ta AND NOT en düşük önceliklidir ("A AND NOT B AND C" = "A AND NOT (B AND C)");
        # bu yüzden dışlama daima sorgunun sonunda durur.
        query += f" AND NOT {field}({' OR '.join(_term(t) for t in exclude_terms)})"
    return query


def year_clause(year_from: int | None, year_to: int | None) -> str:
    parts = []
    if year_from:
        parts.append(f"PUBYEAR > {int(year_from) - 1}")
    if year_to:
        parts.append(f"PUBYEAR < {int(year_to) + 1}")
    return "".join(" AND " + p for p in parts)


def with_years(query: str, year_from: int, year_to: int) -> str:
    """Sorgudaki yıl koşullarını verilen aralıkla değiştirir."""
    base = re.sub(r"\s+AND\s+PUBYEAR\s*[<>=]\s*\d{4}", "", query, flags=re.I)
    head, sep, exclusion = base.partition(" AND NOT ")
    return head + year_clause(year_from, year_to) + sep + exclusion


def results_url(query: str) -> str:
    """Scopus sonuç sayfası bağlantısı; kullanıcının kendi oturumuyla açılır."""
    return RESULTS_URL.format(q=quote(query, safe="()"))


def year_chunks(year_from: int, year_to: int, size: int = 1) -> list[tuple[int, int]]:
    """Yıl aralığını parçalara böler (20.000 kayıt sınırını aşan aramalar için)."""
    chunks, y = [], int(year_from)
    while y <= int(year_to):
        end = min(y + size - 1, int(year_to))
        chunks.append((y, end))
        y = end + 1
    return chunks
