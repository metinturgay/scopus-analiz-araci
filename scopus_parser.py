"""Scopus CSV dışa aktarımlarından sorumlu yazarları ve e-postalarını ayıklar.

Arayüzden bağımsızdır; app.py bu modülü kullanır, testler de doğrudan çağırır.

Temel fikir: e-posta adresleri yalnızca "Correspondence Address" sütununda bulunur
ve her e-posta, kendisinden hemen önce yazılan sorumlu yazara aittir. Bu yüzden önce
yazışma adresi kişi kişi bloklara ayrılır, sonra her blok yazar listesindeki doğru
kişiyle eşleştirilir. Eşleşme bulunamasa bile e-posta kaybedilmez; yazışma adresindeki
ad ve adresle listeye girer.
"""

from __future__ import annotations

import difflib
import re
import unicodedata

import pandas as pd

# --------------------------------------------------------------------------- #
# Ülkeler
# --------------------------------------------------------------------------- #

TWINNING_COUNTRIES = [
    "Austria", "Belgium", "Denmark", "Finland", "France", "Germany", "Iceland", "Ireland", "Italy",
    "Luxembourg", "Netherlands", "Norway", "Spain", "Sweden", "Switzerland", "United Kingdom",
]

ALL_COUNTRIES = sorted({
    "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia",
    "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium",
    "Belize", "Benin", "Bermuda", "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei",
    "Bulgaria", "Burkina Faso", "Burundi", "Cambodia", "Cameroon", "Canada", "Cape Verde", "Cayman Islands",
    "Central African Republic", "Chad", "Chile", "China", "Colombia", "Comoros", "Congo", "Costa Rica",
    "Côte d'Ivoire", "Croatia", "Cuba", "Curaçao", "Cyprus", "Czech Republic", "DR Congo", "Denmark", "Djibouti",
    "Dominica", "Dominican Republic", "Ecuador", "Egypt", "El Salvador", "Equatorial Guinea", "Eritrea",
    "Estonia", "Eswatini", "Ethiopia", "Faroe Islands", "Fiji", "Finland", "France", "French Guiana",
    "French Polynesia", "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Gibraltar", "Greece", "Greenland",
    "Grenada", "Guadeloupe", "Guam", "Guatemala", "Guinea", "Guinea-Bissau", "Guyana", "Haiti", "Honduras",
    "Hong Kong", "Hungary", "Iceland", "India", "Indonesia", "Iran", "Iraq", "Ireland", "Israel", "Italy",
    "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati", "Kosovo", "Kuwait", "Kyrgyzstan", "Laos",
    "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania", "Luxembourg", "Macao",
    "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands", "Martinique",
    "Mauritania", "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco",
    "Mozambique", "Myanmar", "Namibia", "Nauru", "Nepal", "Netherlands", "New Caledonia", "New Zealand",
    "Nicaragua", "Niger", "Nigeria", "North Korea", "North Macedonia", "Norway", "Oman", "Pakistan", "Palau",
    "Palestine", "Panama", "Papua New Guinea", "Paraguay", "Peru", "Philippines", "Poland", "Portugal",
    "Puerto Rico", "Qatar", "Réunion", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis", "Saint Lucia",
    "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Sao Tome and Principe", "Saudi Arabia",
    "Senegal", "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia", "Solomon Islands",
    "Somalia", "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan", "Suriname",
    "Sweden", "Switzerland", "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste", "Togo",
    "Tonga", "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan", "Tuvalu", "Uganda", "Ukraine",
    "United Arab Emirates", "United Kingdom", "United States", "Uruguay", "Uzbekistan", "Vanuatu",
    "Vatican City", "Venezuela", "Vietnam", "Yemen", "Zambia", "Zimbabwe",
})

# Scopus'un ve adreslerin kullandığı farklı yazımlar -> listedeki tek ad.
_COUNTRY_ALIASES = {
    "russian federation": "Russia",
    "viet nam": "Vietnam",
    "turkiye": "Turkey",
    "republic of turkiye": "Turkey",
    "usa": "United States",
    "u.s.a": "United States",
    "us": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "u.k": "United Kingdom",
    "great britain": "United Kingdom",
    "england": "United Kingdom",
    "scotland": "United Kingdom",
    "wales": "United Kingdom",
    "northern ireland": "United Kingdom",
    "korea": "South Korea",
    "republic of korea": "South Korea",
    "korea, republic of": "South Korea",
    "korea republic": "South Korea",
    "korea, democratic people's republic of": "North Korea",
    "democratic people's republic of korea": "North Korea",
    "iran, islamic republic of": "Iran",
    "islamic republic of iran": "Iran",
    "czechia": "Czech Republic",
    "brunei darussalam": "Brunei",
    "cote d'ivoire": "Côte d'Ivoire",
    "ivory coast": "Côte d'Ivoire",
    "democratic republic congo": "DR Congo",
    "democratic republic of the congo": "DR Congo",
    "democratic republic of congo": "DR Congo",
    "congo, the democratic republic of the": "DR Congo",
    "dr congo": "DR Congo",
    "republic of the congo": "Congo",
    "republic of congo": "Congo",
    "syrian arab republic": "Syria",
    "lao people's democratic republic": "Laos",
    "lao pdr": "Laos",
    "macau": "Macao",
    "macao sar": "Macao",
    "hong kong sar": "Hong Kong",
    "hong kong sar china": "Hong Kong",
    "state of palestine": "Palestine",
    "palestinian territory": "Palestine",
    "palestinian territories": "Palestine",
    "palestine, state of": "Palestine",
    "moldova, republic of": "Moldova",
    "republic of moldova": "Moldova",
    "taiwan, province of china": "Taiwan",
    "macedonia": "North Macedonia",
    "former yugoslav republic of macedonia": "North Macedonia",
    "swaziland": "Eswatini",
    "east timor": "Timor-Leste",
    "cabo verde": "Cape Verde",
    "burma": "Myanmar",
    "holy see": "Vatican City",
    "holy see (vatican city state)": "Vatican City",
    "tanzania, united republic of": "Tanzania",
    "united republic of tanzania": "Tanzania",
    "libyan arab jamahiriya": "Libya",
    "the netherlands": "Netherlands",
    "the gambia": "Gambia",
    "the bahamas": "Bahamas",
    "uae": "United Arab Emirates",
    "reunion": "Réunion",
    "curacao": "Curaçao",
    "bosnia & herzegovina": "Bosnia and Herzegovina",
    "trinidad & tobago": "Trinidad and Tobago",
}

TR_COUNTRY = "Turkey"

# Adres yoksa ülke, e-postanın ülke uzantısından tahmin edilir (.com, .org gibi genel uzantılar hariç).
_CCTLD = {
    "ad": "Andorra", "ae": "United Arab Emirates", "af": "Afghanistan", "al": "Albania", "am": "Armenia",
    "ar": "Argentina", "at": "Austria", "au": "Australia", "az": "Azerbaijan", "ba": "Bosnia and Herzegovina",
    "bd": "Bangladesh", "be": "Belgium", "bg": "Bulgaria", "bh": "Bahrain", "bo": "Bolivia", "br": "Brazil",
    "bw": "Botswana", "by": "Belarus", "ca": "Canada", "ch": "Switzerland", "cl": "Chile", "cm": "Cameroon",
    "cn": "China", "co": "Colombia", "cr": "Costa Rica", "cu": "Cuba", "cy": "Cyprus", "cz": "Czech Republic",
    "de": "Germany", "dk": "Denmark", "dz": "Algeria", "ec": "Ecuador", "ee": "Estonia", "eg": "Egypt",
    "es": "Spain", "et": "Ethiopia", "fi": "Finland", "fr": "France", "ge": "Georgia", "gh": "Ghana",
    "gr": "Greece", "hk": "Hong Kong", "hr": "Croatia", "hu": "Hungary", "id": "Indonesia", "ie": "Ireland",
    "il": "Israel", "in": "India", "iq": "Iraq", "ir": "Iran", "is": "Iceland", "it": "Italy", "jo": "Jordan",
    "jp": "Japan", "ke": "Kenya", "kg": "Kyrgyzstan", "kh": "Cambodia", "kr": "South Korea", "kw": "Kuwait",
    "kz": "Kazakhstan", "lb": "Lebanon", "lk": "Sri Lanka", "lt": "Lithuania", "lu": "Luxembourg",
    "lv": "Latvia", "ly": "Libya", "ma": "Morocco", "md": "Moldova", "me": "Montenegro", "mk": "North Macedonia",
    "mn": "Mongolia", "mo": "Macao", "mt": "Malta", "mu": "Mauritius", "mx": "Mexico", "my": "Malaysia",
    "mz": "Mozambique", "na": "Namibia", "ng": "Nigeria", "nl": "Netherlands", "no": "Norway", "np": "Nepal",
    "nz": "New Zealand", "om": "Oman", "pe": "Peru", "ph": "Philippines", "pk": "Pakistan", "pl": "Poland",
    "ps": "Palestine", "pt": "Portugal", "py": "Paraguay", "qa": "Qatar", "ro": "Romania", "rs": "Serbia",
    "ru": "Russia", "rw": "Rwanda", "sa": "Saudi Arabia", "se": "Sweden", "sg": "Singapore", "si": "Slovenia",
    "sk": "Slovakia", "sn": "Senegal", "sy": "Syria", "th": "Thailand", "tn": "Tunisia", "tr": "Turkey",
    "tw": "Taiwan", "tz": "Tanzania", "ua": "Ukraine", "ug": "Uganda", "uk": "United Kingdom",
    "uy": "Uruguay", "uz": "Uzbekistan", "ve": "Venezuela", "vn": "Vietnam", "za": "South Africa",
    "zm": "Zambia", "zw": "Zimbabwe",
}


def country_from_email(email: str) -> str:
    tld = str(email).lower().rsplit(".", 1)[-1]
    return _CCTLD.get(tld, "")


def _fold(text: str) -> str:
    """Küçük harf, aksansız, tire türleri tekleştirilmiş metin."""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[‐-―−]", "-", text)
    return text.replace("’", "'").replace("ı", "i").lower().strip()


_CANONICAL_BY_FOLD = {_fold(c): c for c in ALL_COUNTRIES}
_ALIAS_BY_FOLD = {_fold(k): v for k, v in _COUNTRY_ALIASES.items()}


def canonical_country(name: str) -> str | None:
    """Bilinen bir ülkeyse tek ad biçimini döndürür, değilse None."""
    key = _fold(name).strip(" .;")
    key = re.sub(r"\s+", " ", key)
    if not key:
        return None
    return _CANONICAL_BY_FOLD.get(key) or _ALIAS_BY_FOLD.get(key)


def country_from_address(address: str) -> str:
    """Virgülle ayrılmış bir adresin sonundaki ülkeyi bulur.

    "Korea, Republic of" gibi virgüllü adları ve "Saudi Arabia 21589" gibi posta kodlu
    yazımları da tanır. Hiçbir bilinen ülke bulunamazsa son parçayı olduğu gibi döndürür.
    """
    parts = [p.strip() for p in str(address).split(",") if p.strip()]
    if not parts:
        return ""
    if len(parts) >= 2:
        hit = canonical_country(parts[-2] + ", " + parts[-1])
        if hit:
            return hit
    for part in reversed(parts[-3:]):
        hit = canonical_country(part) or canonical_country(re.sub(r"[\d\-]+", " ", part))
        if hit:
            return hit
    return parts[-1].strip(" .")


def strip_country(address: str, country: str) -> str:
    """Adresin sonundaki ülke kısmını atar; kurum/şehir kalır."""
    parts = [p.strip() for p in str(address).split(",") if p.strip()]
    if not parts or not country:
        return ", ".join(parts)
    if len(parts) >= 2 and canonical_country(parts[-2] + ", " + parts[-1]) == country:
        return ", ".join(parts[:-2])
    if canonical_country(parts[-1]) == country or parts[-1].strip(" .") == country:
        return ", ".join(parts[:-1])
    return ", ".join(parts)


# --------------------------------------------------------------------------- #
# Adlar
# --------------------------------------------------------------------------- #

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_INITIAL_TOKEN = re.compile(r"^(?:[A-Z][a-z]?\.)+(?:-(?:[A-Z][a-z]?\.?)+)*$|^[A-Z]$|^(?:[A-Z]\.-)+[A-Z]\.?$")


def _tokens(name: str) -> list[str]:
    """Karşılaştırma için ad parçaları: aksansız, küçük harf, tire ve kesme yok."""
    text = re.sub(r"[-'.]", " ", _fold(name))
    text = re.sub(r"[^a-z ]", "", text)
    return text.split()


def _compact(name: str) -> str:
    return "".join(_tokens(name))


def _first_initial(initials: str) -> str:
    t = _tokens(initials)
    return t[0][0] if t else ""


def _is_null(value) -> bool:
    return value is None or (isinstance(value, float) and pd.isna(value)) or str(value).strip().lower() in ("", "nan", "null", "[no author name available]")


def split_corr_name(name: str) -> tuple[str, str]:
    """Yazışma adresindeki adı (baş harfler, soyadı) olarak ayırır.

    "M.A.M.A. Kermani" -> ("M.A.M.A.", "Kermani"), "C.-H. Hsiao" -> ("C.-H.", "Hsiao"),
    eski biçim "Kermani, M." -> ("M.", "Kermani").
    """
    name = str(name).strip()
    if "," in name:
        surname, _, initials = name.partition(",")
        return initials.strip(), surname.strip()
    tokens = name.split()
    i = 0
    while i < len(tokens) - 1 and _INITIAL_TOKEN.match(tokens[i]):
        i += 1
    return " ".join(tokens[:i]), " ".join(tokens[i:])


def split_short_author(entry: str) -> tuple[str, str]:
    """"Authors" sütunundaki tek yazarı (soyadı, baş harfler) olarak ayırır."""
    entry = str(entry).strip()
    if "," in entry:
        surname, _, initials = entry.partition(",")
        return surname.strip(), initials.strip()
    tokens = entry.split()
    if len(tokens) > 1 and _INITIAL_TOKEN.match(tokens[-1]):
        return " ".join(tokens[:-1]), tokens[-1]
    if len(tokens) == 1 and _INITIAL_TOKEN.match(tokens[0]):
        return "", tokens[0]  # Scopus'ta adı "null" olan yazar
    return entry, ""


_FULLNAME_RE = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")


def split_full_author(entry: str) -> tuple[str, str, str]:
    """"Author full names" girdisini (soyadı, ad, Scopus ID) olarak ayırır."""
    entry = str(entry).strip()
    author_id = ""
    m = _FULLNAME_RE.match(entry)
    if m:
        entry, author_id = m.group(1).strip(), m.group(2)
    if "," in entry:
        surname, _, given = entry.partition(",")
        return surname.strip(), given.strip(), author_id
    if all(_INITIAL_TOKEN.match(t) for t in entry.split()):
        return "", entry, author_id  # Scopus'ta soyadı "null" olan yazar
    return entry, "", author_id


def _split_list(value) -> list[str]:
    if _is_null(value):
        return []
    return [p.strip() for p in str(value).split(";") if p.strip()]


def parse_authors(row: dict) -> list[dict]:
    """Bir makalenin yazar listesini kurum ve ülke bilgisiyle birlikte çıkarır."""
    short = _split_list(row.get("Authors"))
    full = _split_list(row.get("Author full names"))
    affil = _split_list(row.get("Authors with affiliations"))

    count = max(len(short), len(full), len(affil))
    authors = []
    for i in range(count):
        surname = given = initials = author_id = ""
        if i < len(full) and len(full) == count:
            surname, given, author_id = split_full_author(full[i])
        if i < len(short) and len(short) == count:
            s_surname, initials = split_short_author(short[i])
            surname = surname or s_surname
        aff_text = affil[i] if i < len(affil) and len(affil) == count else ""
        if aff_text and not surname:
            # Yalnız "Authors with affiliations" varsa ilk parça soyadıdır.
            surname = aff_text.split(",")[0].strip()
        if _is_null(surname):
            surname = ""
        if _is_null(given):
            given = ""
        affiliation, country = _affiliation_of(aff_text, surname, given, initials)
        authors.append({
            "surname": surname,
            "given": given,
            "initials": initials or _initials_from_given(given),
            "author_id": author_id,
            "affiliation": affiliation,
            "country": country,
        })
    return authors


def _initials_from_given(given: str) -> str:
    return "".join(p[0].upper() + "." for p in re.split(r"[\s\-]+", given) if p)


def _affiliation_of(aff_text: str, surname: str, given: str, initials: str) -> tuple[str, str]:
    """"Soyadı, Ad, Kurum..., Ülke" girdisinden adı atıp kurum ve ülkeyi döndürür."""
    if not aff_text:
        return "", ""
    parts = [p.strip() for p in aff_text.split(",")]
    skip = 1
    for name_part in (given, initials):
        if name_part and len(parts) >= 2 and _compact(parts[1]) == _compact(name_part):
            skip = 2
            break
    else:
        if len(parts) >= 2 and parts[1].lower() == "null":
            skip = 2
    rest = ", ".join(parts[skip:])
    country = country_from_address(rest)
    return strip_country(rest, country), country


# --------------------------------------------------------------------------- #
# Yazışma adresi
# --------------------------------------------------------------------------- #

def _looks_like_name(field: str) -> bool:
    field = field.strip()
    if not field or len(field) > 70 or re.search(r"\d|@", field):
        return False
    if len(field.split()) > 7:
        return False
    if "," in field:  # eski biçim "Soyadı, A.B."
        _, _, tail = field.partition(",")
        return bool(re.fullmatch(r"\s*(?:[A-Z][a-z]?\.?[\s\-]?)+", tail))
    first = field.split()[0]
    return bool(_INITIAL_TOKEN.match(first))


def parse_correspondence(corr) -> list[dict]:
    """Yazışma adresini kişi bloklarına ayırır.

    Biçim: "A. Ad; Adres; email: a@x.org; B. Ad; Adres; email: b@y.org".
    Her e-posta, kendisinden önceki son ad alanına aittir.
    """
    if _is_null(corr):
        return []
    fields = [f.strip() for f in str(corr).split(";")]
    people: list[dict] = []
    buffer: list[str] = []
    for field in fields:
        if not field:
            continue
        if re.match(r"(?i)^e-?mail\s*:", field):
            emails = EMAIL_RE.findall(field)
            if not emails:
                buffer = []
                continue
            name_idx = None
            for j in range(len(buffer) - 1, -1, -1):
                if _looks_like_name(buffer[j]):
                    name_idx = j
                    break
            if name_idx is None:
                name_idx = 0 if buffer else None
            name = buffer[name_idx] if name_idx is not None else ""
            address = "; ".join(buffer[name_idx + 1:]) if name_idx is not None else ""
            people.append({"name": name, "address": address, "emails": _unique(emails)})
            buffer = []
        else:
            buffer.append(field)

    if not people:
        # "email:" etiketi olmadan yazılmış adresler
        emails = EMAIL_RE.findall(str(corr))
        if emails:
            named = [f for f in fields if _looks_like_name(f)]
            name = named[0] if named else (fields[0] if fields else "")
            rest = [f for f in fields if f and f != name and not EMAIL_RE.search(f)]
            people.append({"name": name, "address": "; ".join(rest[:1]), "emails": _unique(emails)})
    return people


def _unique(items):
    seen, out = set(), []
    for it in items:
        key = it.lower()
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


# --------------------------------------------------------------------------- #
# Eşleştirme
# --------------------------------------------------------------------------- #

MATCH_EXACT = "Kesin"
MATCH_PROBABLE = "Olası"
MATCH_CORR_ONLY = "Yalnız yazışma adresi"
MATCH_TEXT_AUTHOR = "Tam metin: yazara bağlandı"   # 3. sekme (fulltext.py)
MATCH_TEXT_ONLY = "Tam metin: yazar belirsiz"
MATCH_PREVIOUS = "Önceki makale: Scopus Yazar ID"   # ortak önbellekteki yazar kimliği -> e-posta eşleşmesi
MATCH_CROSS_ORCID = "Çapraz yayın: ORCID"           # author_enrich.py: yazarın herkese açık ORCID e-postası
MATCH_CROSS_PAPER = "Çapraz yayın: yazara bağlandı"  # author_enrich.py: yazarın başka bir PMC/PubMed yayını
# Aynı adresin birden çok satırı varsa sıralaması küçük olan kalır: Scopus satırı her zaman üstündür.
_MATCH_RANK = {MATCH_EXACT: 0, MATCH_PROBABLE: 1, MATCH_PREVIOUS: 1.5, MATCH_CORR_ONLY: 2, MATCH_TEXT_AUTHOR: 3,
               MATCH_CROSS_PAPER: 3.3, MATCH_CROSS_ORCID: 3.6, MATCH_TEXT_ONLY: 4}
# Yazar kimliğine e-posta bağlamaya yetecek kadar güvenilir eşleşmeler (yazışma adresi ya da tam metinde yazara
# bağlanan adres). "Yalnız yazışma adresi" ve "yazar belirsiz" kimliğe bağlı olmadığından girmez.
TRUSTED_MATCHES = (MATCH_EXACT, MATCH_PROBABLE, MATCH_TEXT_AUTHOR, MATCH_CROSS_PAPER, MATCH_CROSS_ORCID)


def known_author_emails(contacts: pd.DataFrame) -> dict[str, str]:
    """Scopus Yazar ID -> e-posta, yalnız güvenilir eşleşmelerden (TRUSTED_MATCHES).

    Bir kimliğin birden çok adresi varsa en güvenilir eşleşmenin, eşitse en yeni makalenin adresi alınır.
    Birden çok kimliğe bağlanan adres (ortak laboratuvar/bölüm adresi gibi) hiçbir kimliğe yazılmaz: yanlış
    kişiye adres vermektense eksik bırakmak yeğdir.
    """
    need = {"Scopus Yazar ID", "E-posta", "Eşleşme"}
    if contacts is None or contacts.empty or not need <= set(contacts.columns):
        return {}
    df = contacts[contacts["Eşleşme"].isin(TRUSTED_MATCHES)]
    ids = df["Scopus Yazar ID"].fillna("").astype(str).str.strip()
    df = df.assign(_id=ids, _mail=df["E-posta"].astype(str).str.strip().str.lower())
    df = df[(df["_id"] != "") & df["_mail"].str.contains("@", regex=False)]
    if df.empty:
        return {}
    shared = df.groupby("_mail")["_id"].nunique()
    df = df[~df["_mail"].isin(shared[shared > 1].index)]
    year = pd.to_numeric(df["Yıl"], errors="coerce").fillna(0) if "Yıl" in df.columns else 0
    df = df.assign(_rank=df["Eşleşme"].map(_MATCH_RANK), _year=year)
    df = df.sort_values(["_id", "_rank", "_year"], ascending=[True, True, False], kind="stable")
    best = df.drop_duplicates("_id")
    return dict(zip(best["_id"], best["_mail"]))


def match_author(corr_name: str, authors: list[dict]) -> tuple[int | None, str]:
    """Yazışma adresindeki adı yazar listesindeki kişiyle eşleştirir.

    Soyadının bir başka kelimenin içinde geçmesi (ör. "Ali" ⊂ "Khalid") eşleşme sayılmaz;
    karşılaştırma tüm soyadı üzerinden, aksan ve tire farkı gözetmeden yapılır.
    Dönüş: (yazar sırası ya da None, güven düzeyi).
    """
    c_init, c_surname = split_corr_name(corr_name)
    c_compact = _compact(c_surname)
    if not c_compact:
        return None, MATCH_CORR_ONLY
    c_first = _first_initial(c_init)
    c_tokens = set(_tokens(c_surname))

    def initial_ok(a):
        a_first = _first_initial(a["initials"]) or _first_initial(a["given"])
        return not c_first or not a_first or a_first == c_first

    same = [i for i, a in enumerate(authors) if a["surname"] and _compact(a["surname"]) == c_compact]

    # 1) Soyadı ve ilk harf aynı
    exact = [i for i in same if initial_ok(authors[i])]
    if exact:
        if len(exact) > 1:  # aynı soyadlı birden çok yazar: tüm baş harflere bak
            full = [i for i in exact if _compact(authors[i]["initials"]) == _compact(c_init)]
            if len(full) == 1:
                return full[0], MATCH_EXACT
        return exact[0], MATCH_EXACT

    # Soyadı aynı ama baş harf tutmuyorsa başka bir kişi olabilir: tahmin etme.
    # (ör. yazışmada "B.J. Rao", listede "Rao, V.L.")

    # 2) Bileşik soyadı: "Shah" <-> "Hassan Shah" (tam kelime olarak)
    subset = []
    for i, a in enumerate(authors):
        a_tokens = set(_tokens(a["surname"]))
        if a_tokens and c_tokens and (c_tokens <= a_tokens or a_tokens <= c_tokens) and initial_ok(a):
            subset.append(i)
    if len(subset) == 1:
        return subset[0], MATCH_PROBABLE

    # 3) Küçük yazım farkı: "El-Metwaly" <-> "El-Metwally"
    if len(c_compact) >= 4:
        scored = []
        for i, a in enumerate(authors):
            a_compact = _compact(a["surname"])
            if len(a_compact) >= 4 and initial_ok(a):
                scored.append((difflib.SequenceMatcher(None, a_compact, c_compact).ratio(), i))
        scored.sort(reverse=True)
        if scored and scored[0][0] >= 0.85 and (len(scored) == 1 or scored[1][0] < scored[0][0] - 0.05):
            return scored[0][1], MATCH_PROBABLE

    return None, MATCH_CORR_ONLY


# --------------------------------------------------------------------------- #
# Ana işlem
# --------------------------------------------------------------------------- #

def _year(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _clean(value) -> str:
    return "" if _is_null(value) else str(value).strip()


def extract_contacts(df: pd.DataFrame) -> pd.DataFrame:
    """Her (makale, e-posta) çifti için bir satır döndürür."""
    records = []
    for row in df.to_dict("records"):
        people = parse_correspondence(row.get("Correspondence Address"))
        if not people:
            continue
        authors = parse_authors(row)
        title = _clean(row.get("Title"))
        year = _year(row.get("Year"))
        doi = _clean(row.get("DOI"))
        eid = _clean(row.get("EID"))
        for person in people:
            idx, quality = match_author(person["name"], authors)
            corr_country = country_from_address(person["address"]) if person["address"] else ""
            corr_affil = strip_country(person["address"], corr_country) if person["address"] else ""
            if idx is not None:
                a = authors[idx]
                surname = a["surname"]
                given = a["given"] or a["initials"]
                author_id = a["author_id"]
                if canonical_country(corr_country) or not canonical_country(a["country"]):
                    country = corr_country or a["country"]
                else:
                    country = a["country"]
                affiliation = corr_affil or a["affiliation"]
            else:
                given, surname = split_corr_name(person["name"])
                author_id = ""
                country, affiliation = corr_country, corr_affil
            full_name = " ".join(p for p in (given, surname) if p) or person["name"]
            for email in person["emails"]:
                email = email.strip().rstrip(".")
                final_country = canonical_country(country) or country_from_email(email) or country
                records.append({
                    "Yazar Adı": full_name,
                    "Ad": given,
                    "Soyad": surname,
                    "E-posta": email,
                    "Ülke": final_country,
                    "Kurum": affiliation,
                    "Scopus Yazar ID": author_id,
                    "Eşleşme": quality,
                    "Makale Başlığı": title,
                    "Yıl": year,
                    "DOI": doi,
                    "EID": eid,
                })
    return pd.DataFrame(records, columns=[
        "Yazar Adı", "Ad", "Soyad", "E-posta", "Ülke", "Kurum", "Scopus Yazar ID",
        "Eşleşme", "Makale Başlığı", "Yıl", "DOI", "EID",
    ])


def _blank_to_na(col: pd.Series) -> pd.Series:
    col = col.astype("string").str.strip()
    return col.where(col.notna() & (col != ""), pd.NA)


def paper_key(df: pd.DataFrame, eid: str = "EID", doi: str = "DOI", title: str = "Title") -> pd.Series:
    """Makale kimliği: EID, yoksa DOI (küçük harf), o da yoksa sadeleştirilmiş başlık.

    Satır satır yedeklenir; böylece EID'si boş ama DOI'si dolu kayıtlar da DOI ile eşleşir.
    Hiçbiri yoksa <NA> döner.
    """
    key = pd.Series(pd.NA, index=df.index, dtype="string")
    if eid in df.columns:
        key = key.fillna("eid:" + _blank_to_na(df[eid]))
    if doi in df.columns:
        key = key.fillna("doi:" + _blank_to_na(df[doi]).str.lower())
    if title in df.columns:
        key = key.fillna("title:" + _blank_to_na(df[title]).map(_fold, na_action="ignore"))
    return key


def deduplicate(contacts: pd.DataFrame, max_titles: int = 5) -> pd.DataFrame:
    """Aynı e-posta adresini tek satırda toplar; makale sayısını ve başlıklarını ekler.

    Kişi bilgisi, en güvenilir eşleşmeye ve en yeni makaleye göre seçilir.
    """
    cols = ["Yazar Adı", "Ad", "Soyad", "E-posta", "Ülke", "Kurum", "Scopus Yazar ID", "Scopus Profili",
            "Eşleşme", "Makale Sayısı", "Son Makale Yılı", "Son Makale Başlığı", "Son Makale DOI", "Makaleler"]
    with_source = "Kaynak" in contacts.columns
    if with_source:
        cols.insert(cols.index("Eşleşme") + 1, "Kaynak")
    if contacts.empty:
        return pd.DataFrame(columns=cols)
    df = contacts.copy()
    df["_key"] = df["E-posta"].str.lower()
    df["_rank"] = df["Eşleşme"].map(_MATCH_RANK).fillna(len(_MATCH_RANK))
    df["_year"] = df["Yıl"].fillna(0)
    df["_paper"] = paper_key(df, title="Makale Başlığı")
    # Grup grup döngü yerine vektörel işlem: 150 bin satırda ~90 sn yerine birkaç saniye.
    df = df.sort_values(["_key", "_rank", "_year"], ascending=[True, True, False], kind="mergesort")
    best = df.drop_duplicates("_key").set_index("_key")

    papers = (df.drop_duplicates(["_key", "_paper"])
                .sort_values(["_key", "_year"], ascending=[True, False], kind="mergesort"))
    latest = papers.drop_duplicates("_key").set_index("_key").reindex(best.index)
    count = papers.groupby("_key", sort=False).size().reindex(best.index)

    title = papers["Makale Başlığı"].fillna("").astype(str)
    year = papers["_year"].astype(int)
    label = title.where(year == 0, title + " (" + year.astype(str) + ")")
    labelled = papers.assign(_label=label)[title != ""]

    def join_titles(items) -> str:
        items = list(items)
        more = f"; … (+{len(items) - max_titles})" if len(items) > max_titles else ""
        return "; ".join(items[:max_titles]) + more

    titles = labelled.groupby("_key", sort=False)["_label"].agg(join_titles).reindex(best.index).fillna("")

    ids = df["Scopus Yazar ID"].fillna("").astype(str)
    first_id = df.loc[ids != "", ["_key", "Scopus Yazar ID"]].drop_duplicates("_key").set_index("_key")["Scopus Yazar ID"]
    author_id = best["Scopus Yazar ID"].fillna("").astype(str)
    author_id = author_id.where(author_id != "", first_id.reindex(best.index)).fillna("")

    out = pd.DataFrame({
        "Yazar Adı": best["Yazar Adı"],
        "Ad": best["Ad"],
        "Soyad": best["Soyad"],
        "E-posta": best["E-posta"],
        "Ülke": best["Ülke"],
        "Kurum": best["Kurum"],
        "Scopus Yazar ID": author_id,
        "Scopus Profili": author_id.map(
            lambda a: f"https://www.scopus.com/authid/detail.uri?authorId={a}" if a else ""),
        "Eşleşme": best["Eşleşme"],
        "Makale Sayısı": count,
        "Son Makale Yılı": [int(y) if y else None for y in latest["_year"]],
        "Son Makale Başlığı": latest["Makale Başlığı"],
        "Son Makale DOI": latest["DOI"],
        "Makaleler": titles,
    })
    if with_source:
        out["Kaynak"] = df.groupby("_key", sort=False)["Kaynak"].agg(
            lambda s: ", ".join(dict.fromkeys(s))).reindex(best.index)
    return sort_people(out.reset_index(drop=True)[cols])


def sort_people(df: pd.DataFrame) -> pd.DataFrame:
    """Ülke, soyadı, ad sırası; ülkesi bilinmeyenler en sonda."""
    return df.sort_values(["Ülke", "Soyad", "Ad"],
                          key=lambda s: s.astype(str).map(lambda v: _fold(v) if v else "\uffff")).reset_index(drop=True)


def is_turkish(row) -> bool:
    """Türkiye adresli ya da .tr uzantılı e-postalı kişi mi?"""
    domain = str(row["E-posta"]).lower().rsplit("@", 1)[-1]
    return row["Ülke"] == TR_COUNTRY or domain.endswith(".tr")


# Analizde kullanılan sütunlar; özet, kaynakça gibi büyük sütunlar hiç belleğe alınmaz.
NEEDED_COLUMNS = {
    "Authors", "Author full names", "Authors with affiliations", "Correspondence Address",
    "Title", "Year", "DOI", "EID",
}


def read_scopus_csv(file) -> pd.DataFrame:
    """Scopus CSV'sini yalnız gerekli sütunlarla okur.

    UTF-8 (BOM'lu ya da BOM'suz) ve eski Windows kodlamalarını tanır. Dosya bir yol ya da
    okunabilir bir nesne (ör. Streamlit'in yüklenen dosyası) olabilir; içerik metne
    dönüştürülüp kopyalanmaz, doğrudan pandas'a akıtılır.
    """
    opened = not hasattr(file, "read")
    fh = open(file, "rb") if opened else file
    try:
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                fh.seek(0)
                return pd.read_csv(
                    fh, encoding=enc, dtype=str, on_bad_lines="skip",
                    usecols=lambda c: str(c).strip().lstrip("\ufeff") in NEEDED_COLUMNS,
                )
            except UnicodeDecodeError:
                continue
            except pd.errors.EmptyDataError:
                raise ValueError("dosya boş") from None
            except pd.errors.ParserError as exc:
                raise ValueError(f"CSV olarak okunamadı ({exc})") from None
    finally:
        if opened:
            fh.close()
    raise ValueError("CSV dosyası okunamadı")


def combine_exports(frames: list[pd.DataFrame]) -> tuple[pd.DataFrame, int]:
    """Birden çok dışa aktarımı birleştirir, aynı makaleyi (EID/DOI/başlık) bir kez tutar."""
    if not frames:
        return pd.DataFrame(), 0
    df = pd.concat(frames, ignore_index=True)
    before = len(df)
    key = paper_key(df)
    df = df.loc[~key.duplicated() | key.isna()].reset_index(drop=True)
    return df, before - len(df)
