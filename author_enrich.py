"""Yazar odaklı çapraz zenginleştirme: makale katmanlarından sonra e-postası hâlâ bilinmeyen hedef yazarlar.

Streamlit'e bağımlı değildir. Hiçbir makale PDF'i indirilmez; yalnız resmî, açık API'ler:

  hedef yazarlar  kenar çubuğu süzgecindeki ülkelerde (ülkesi belirsiz olan da) e-postası bilinmeyen benzersiz
                  Scopus yazarları; çok makalesi olan ve ilk/son yazar olanlar önce (en çok MAX_TARGETS)
  A) OpenAlex     yazarın son 1-2 makalesinin yazar listesi (100 DOI/istek): Scopus yazarı aynı makaledeki
                  OpenAlex yazarıyla soyadı + ilk harf ile, TEK aday varsa eşlenir -> OpenAlex yazar kimliği, ORCID
  B) ORCID        pub.orcid.org/v3.0/{orcid}/email: yazarın herkese açık yaptığı adres (anonim genel API,
                  ≤8 istek/sn; ORCID'in sınırı 12/sn ve IP başına günde 25.000 okuma, iş başına en çok MAX_ORCID)
  C) Diğer yayın  yazarın son CROSS_YEARS yıldaki PubMed'li başka makaleleri (OpenAlex, 25 yazar/istek; yazar
                  başına en yeni CROSS_PER_AUTHOR makale) -> PubMed üstverisi, olmazsa PMC XML. Adres yalnız o
                  makalede adı hedef yazarla aynı (soyadı + ilk harf) olan yazara aitse alınır.

Doğruluk kuralı: belirsiz her durumda (iki aday, çelişen ORCID, adı tutmayan sahip, işte başka birine ait adres)
adres eklenmez. Bulunanlar kurum sunucusunda yazar kimliği -> e-posta tablosuna (2 yıl) yazılır; adresi çıkmayan
yazar 30 gün yeniden sorulmaz (cache.seen).
"""
from __future__ import annotations

import re
import time
import urllib.parse

import pandas as pd

from fulltext import (
    OPENALEX, OPENALEX_BATCH, OPENALEX_RATE, SOURCE_CROSS, SOURCE_ORCID, RateLimiter, _is_author_email,
    _norm_email, _openalex_batch_select, _openalex_query, _pmcid_in, fetch_pmc_emails, normalize_doi, previous_author_contacts,
)
from report import _ids_and_countries, country_filter
from scopus_parser import EMAIL_RE, MATCH_CROSS_ORCID, MATCH_CROSS_PAPER, _compact, _first_initial, _year, parse_authors
from sources import REAL_NET, Net, fetch_pubmed_emails

ORCID_EMAIL = "https://pub.orcid.org/v3.0/{}/email"
ORCID_INTERVAL = 1 / 8
MAX_TARGETS = 20_000
MAX_ORCID = 10_000
DOIS_PER_TARGET = 2
CROSS_GROUP = 25
CROSS_YEARS = 7
CROSS_PER_AUTHOR = 3
_ORCID_RE = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])$")
_OPENALEX_ID_RE = re.compile(r"(A\d+)$")


class Stopped(Exception):
    """Kota/yetki hatası: o adım durur."""


# --------------------------------------------------------------------------- #
# Hedef yazarlar
# --------------------------------------------------------------------------- #

def target_authors(papers: pd.DataFrame, f: dict, known_ids=frozenset(), limit: int = MAX_TARGETS) -> list[dict]:
    """Süzgeçteki ülkelerde e-postası bilinmeyen benzersiz yazarlar (Scopus Yazar ID'si olanlar).

    Her biri: id, surname, given, initials, country, affiliation, dois (en yeni önce), n (makale sayısı),
    edge (bir makalede ilk ya da son yazar). Sıra: n çok olan, ilk/son yazar olan, son makalesi yeni olan önce."""
    if "DOI" not in papers.columns:
        return []
    relevant = country_filter(f)
    known_ids = known_ids or frozenset()
    cols = [c for c in ("DOI", "Year", "Authors", "Author full names", "Authors with affiliations")
            if c in papers.columns]
    targets: dict[str, dict] = {}
    for row in papers[cols].to_dict("records"):
        light = _ids_and_countries(row)  # hızlı ön bakış: bu makalede aranacak yazar var mı?
        if not any(i and i not in known_ids and relevant(c) for i, c in light):
            continue
        doi, year = normalize_doi(row.get("DOI")), _year(row.get("Year")) or 0
        authors = parse_authors(row)
        n = len(authors)
        for pos, (a, (aid, country)) in enumerate(zip(authors, light)):
            if not aid or aid in known_ids or not relevant(country) or not a["surname"]:
                continue
            t = targets.setdefault(aid, {"id": aid, "surname": a["surname"], "given": a["given"],
                                         "initials": a["initials"], "country": country or "",
                                         "affiliation": a["affiliation"], "dois": [], "n": 0, "edge": False,
                                         "year": -1})
            t["n"] += 1
            t["edge"] = t["edge"] or pos in (0, n - 1)
            if doi:
                t["dois"].append((year, doi))
            if year > t["year"]:
                t.update(year=year, affiliation=a["affiliation"] or t["affiliation"],
                         country=country or t["country"])
    out = []
    for t in targets.values():
        t["dois"] = list(dict.fromkeys(d for _, d in sorted(t["dois"], key=lambda x: -x[0])))
        if t["dois"]:
            out.append(t)
    out.sort(key=lambda t: (-t["n"], not t["edge"], -t["year"]))
    return out[:limit]


# --------------------------------------------------------------------------- #
# Ad karşılaştırma
# --------------------------------------------------------------------------- #

def same_name(target: dict, surname: str, given: str) -> bool:
    """Soyadı (aksan, tire, boşluk farkı gözetmeden) ve ilk harf aynı mı? İlk harf iki tarafta da olmalı."""
    if not surname or _compact(surname) != _compact(target["surname"]):
        return False
    a = _first_initial(target.get("initials") or "") or _first_initial(target.get("given") or "")
    b = _first_initial(given or "")
    return bool(a and b and a == b)


def _splits(name: str):
    name = (name or "").strip()
    if "," in name:  # "Soyadı, Ad"
        sur, given = name.split(",", 1)
        yield sur.strip(), given.strip()
        return
    parts = name.split()
    for k in (1, 2, 3):  # "Ad Soyadı", bileşik soyadı ("Juan García López")
        if len(parts) > k:
            yield " ".join(parts[-k:]), " ".join(parts[:-k])


def name_matches(target: dict, name: str) -> bool:
    return any(same_name(target, s, g) for s, g in _splits(name))


def _authorship_names(au: dict) -> list[str]:
    return [x for x in ((au.get("author") or {}).get("display_name"), au.get("raw_author_name")) if x]


def match_authorship(target: dict, authorships: list[dict]) -> dict | None:
    """Aynı makalenin OpenAlex yazar listesinde hedef yazar: yalnız tek aday varsa."""
    hits = [au for au in authorships if any(name_matches(target, n) for n in _authorship_names(au))]
    return hits[0] if len(hits) == 1 else None


def _short(value: str | None, pattern) -> str:
    m = pattern.search(str(value or ""))
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- #
# A) OpenAlex yazar eşleştirme
# --------------------------------------------------------------------------- #

def link_openalex(targets: list[dict], net: Net = REAL_NET, check=None, progress=None) -> None:
    """Her hedefe `oa_id` (OpenAlex yazar kimliği) ve `orcid` yazar (yalnız tek anlamlıysa)."""
    want: dict[str, list[dict]] = {}
    for t in targets:
        for d in t["dois"][:DOIS_PER_TARGET]:
            want.setdefault(d, []).append(t)
    dois = [d for d in want if "," not in d and "|" not in d]
    limiter = RateLimiter(1 / OPENALEX_RATE)
    found: dict[str, dict] = {t["id"]: {"oa": set(), "orcid": set()} for t in targets}
    for t in targets:
        t["link_failed"] = False
    for i in range(0, len(dois), OPENALEX_BATCH):
        if check:
            check()
        part = dois[i:i + OPENALEX_BATCH]
        limiter.wait()
        try:
            works = _openalex_batch_select(part, net.get_json, "doi,authorships")
        except Exception:  # noqa: BLE001 - bir parti düşerse o yazarlar bu adımda eşlenmez (sonuçları eksik sayılır)
            for d in part:
                for t in want.get(d, []):
                    t["link_failed"] = True
            continue
        for w in works:
            doi = normalize_doi(w.get("doi"))
            for t in want.get(doi, []):
                au = match_authorship(t, w.get("authorships") or [])
                if au:
                    author = au.get("author") or {}
                    oa_id = _short(author.get("id"), _OPENALEX_ID_RE)
                    orcid = _short(author.get("orcid"), _ORCID_RE)
                    if oa_id:
                        found[t["id"]]["oa"].add(oa_id)
                    if orcid:
                        found[t["id"]]["orcid"].add(orcid)
        if progress:
            progress(min(i + OPENALEX_BATCH, len(dois)), len(dois))
    for t in targets:  # iki makalede farklı kişiye çıkan eşleşme belirsizdir: kullanılmaz
        f = found[t["id"]]
        t["oa_id"] = next(iter(f["oa"])) if len(f["oa"]) == 1 else ""
        t["orcid"] = next(iter(f["orcid"])) if len(f["orcid"]) == 1 else ""


# --------------------------------------------------------------------------- #
# B) ORCID
# --------------------------------------------------------------------------- #

def orcid_email(orcid: str, net: Net = REAL_NET) -> str:
    """Kaydın herkese açık adresi (birden çoksa ilki); yoksa ""."""
    data = net.get_json(ORCID_EMAIL.format(orcid), headers={"Accept": "application/json"}, timeout=30)
    for item in (data or {}).get("email") or []:
        email = _norm_email(str(item.get("email") or ""))
        if EMAIL_RE.fullmatch(email) and _is_author_email(email):
            return email
    return ""


def orcid_step(targets: list[dict], net: Net = REAL_NET, seen: set | None = None, check=None, progress=None,
               limit: int = MAX_ORCID, sleep=time.sleep) -> tuple[dict[str, str], list[str], str]:
    """{yazar kimliği: e-posta}, adresi çıkmayan ORCID'ler (30 gün sorulmaz), not."""
    todo = [t for t in targets if t.get("orcid") and t["orcid"] not in (seen or set())][:limit]
    limiter = RateLimiter(ORCID_INTERVAL)
    found, empty, note = {}, [], ""
    for k, t in enumerate(todo):
        if check:
            check()
        email = None
        for attempt in (0, 1):
            limiter.wait()
            try:
                email = orcid_email(t["orcid"], net)
                break
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", 0) or 0
                if code == 503 and attempt == 0:  # anlık sınır aşıldı: kısa bekleyip bir kez daha
                    sleep(2)
                    continue
                if code in (401, 403, 429):
                    note = f"ORCID {code} döndürdü (günlük sınır); adım durduruldu"
                    return found, empty, note
                break
        if email:
            found[t["id"]] = email
        elif email == "":
            empty.append(t["orcid"])
        if progress and (k % 50 == 0 or k == len(todo) - 1):
            progress(k + 1, len(todo))
    return found, empty, note


# --------------------------------------------------------------------------- #
# C) Yazarın diğer açık yayınları
# --------------------------------------------------------------------------- #

def other_works(group: list[str], net: Net = REAL_NET, since: int | None = None) -> tuple[list[dict], int]:
    """Bu OpenAlex yazarlarının PubMed'li makaleleri (en yeni önce; tek istek, en çok 200) ve toplam sayı
    (`meta.count`). Toplam dönen listeden büyükse sonuç kırpılmıştır."""
    since = since or (time.gmtime().tm_year - CROSS_YEARS)
    q = _openalex_query({"filter": f"author.id:{'|'.join(group)},has_pmid:true,from_publication_date:{since}-01-01",
                         "select": "doi,ids,authorships,publication_date", "sort": "publication_date:desc",
                         "per-page": "200"})
    data = net.get_json(f"{OPENALEX}?{urllib.parse.urlencode(q)}") or {}
    works = data.get("results") or []
    count = (data.get("meta") or {}).get("count")
    return works, count if isinstance(count, int) else len(works)


def _owner_email(target: dict, emails, taken: set) -> str:
    """Makaledeki (e-posta, "Soyadı, Ad") çiftlerinden adı hedefle aynı olan TEK adres."""
    hits = {e for e, hint in emails if hint and e not in taken and name_matches(target, hint)}
    return next(iter(hits)) if len(hits) == 1 else ""


def cross_step(targets: list[dict], exclude_dois: set, net: Net = REAL_NET, seen: set | None = None,
               taken: set | None = None, check=None, progress=None) -> tuple[dict[str, str], list[str]]:
    """{yazar kimliği: e-posta}, adresi çıkmayan OpenAlex yazar kimlikleri (30 gün yeniden sorulmaz).

    Üretken yazarların 25'lik grubunda sonuç 200'de kırpılabilir: son yayını daha eski olan yazar ilk 200'e girmez.
    Kırpılan sorguda CROSS_PER_AUTHOR makalesi çıkmayan yazarlar ikiye bölünerek (en sonunda tek tek) yeniden
    sorulur. Tek başına bile kırpık kalan ya da isteği düşen yazar "adresi yok" sayılmaz (seen'e yazılmaz)."""
    todo = [t for t in targets if t.get("oa_id") and t["oa_id"] not in (seen or set())]
    taken = taken or set()
    limiter = RateLimiter(1 / OPENALEX_RATE)

    def pick(t: dict, works: list[dict]) -> list[dict]:
        chosen = []
        for w in works:
            if normalize_doi(w.get("doi")) in exclude_dois:
                continue
            mine = [au for au in w.get("authorships") or []
                    if _short((au.get("author") or {}).get("id"), _OPENALEX_ID_RE) == t["oa_id"]]
            # OpenAlex'in yazar ayrıştırması yanılabilir: o makalede de adı aynı olmalı
            if len(mine) != 1 or not any(name_matches(t, n) for n in _authorship_names(mine[0])):
                continue
            ids = w.get("ids") or {}
            pmid = re.sub(r"\D", "", str(ids.get("pmid") or ""))
            pmcid = _pmcid_in(str(ids.get("pmcid") or ""))
            if pmid or pmcid:
                chosen.append({"pmid": pmid, "pmcid": pmcid})
            if len(chosen) >= CROSS_PER_AUTHOR:
                break
        return chosen

    picks: dict[str, list[dict]] = {}  # yazar kimliği -> seçilen makaleler (pmid, pmcid)
    partial: set[str] = set()          # sonucu eksik kalan yazarlar: seen'e yazılmaz
    for i in range(0, len(todo), CROSS_GROUP):
        stack = [todo[i:i + CROSS_GROUP]]
        while stack:
            if check:
                check()
            group = stack.pop()
            limiter.wait()
            try:
                works, count = other_works([t["oa_id"] for t in group], net)
            except Exception:  # noqa: BLE001
                partial.update(t["id"] for t in group)
                continue
            short = []
            for t in group:
                picks[t["id"]] = pick(t, works)  # daha küçük grupla yeniden sorulursa üzerine yazılır
                partial.discard(t["id"])
                if count > len(works) and len(picks[t["id"]]) < CROSS_PER_AUTHOR:
                    short.append(t)
            if len(short) > 1 or (short and len(group) > 1):
                half = (len(short) + 1) // 2
                stack += [x for x in (short[half:], short[:half]) if x]
            elif short:  # tek yazar, tek başına da 200'den fazla makale: elde olanla yetinilir
                partial.add(short[0]["id"])
        if progress:
            progress(min(i + CROSS_GROUP, len(todo)), len(todo))
    by_id = {t["id"]: t for t in todo}
    pubmed = fetch_pubmed_emails({p["pmid"] for ps in picks.values() for p in ps if p["pmid"]}, net, check=check)
    found: dict[str, str] = {}
    for aid, ps in picks.items():
        for p in ps:
            email = _owner_email(by_id[aid], pubmed.get(p["pmid"], []), taken)
            if email:
                found[aid] = email
                break
    rest = {p["pmcid"] for aid, ps in picks.items() if aid not in found for p in ps if p["pmcid"]}
    if rest:
        pmc = fetch_pmc_emails(rest, get_bytes=lambda url, data=None: net.get_bytes(url, data=data),
                               progress=(lambda d, t: check()) if check else None)  # SIGTERM'de partiler arası durur
        for aid, ps in picks.items():
            if aid in found:
                continue
            for p in ps:
                email = _owner_email(by_id[aid], pmc.get(p["pmcid"], []), taken)
                if email:
                    found[aid] = email
                    break
    empty = [by_id[aid]["oa_id"] for aid in picks if aid not in found and aid not in partial]
    return found, empty


# --------------------------------------------------------------------------- #
# Hepsi
# --------------------------------------------------------------------------- #

def enrich_authors(papers: pd.DataFrame, f: dict, known_ids, contacts: pd.DataFrame, net: Net = REAL_NET,
                   cache=None, progress=None, check=None, limit: int = MAX_TARGETS) -> tuple[pd.DataFrame, dict]:
    """Hedef yazarların adreslerini ORCID'den ve diğer açık yayınlarından bulur.

    contacts: işte şimdiye kadar bulunan tüm satırlar (Scopus + önceki katmanlar); bu adresler başka bir yazara
    yeniden verilmez. Dönüş: (yeni kişi satırları, istatistik: hedef, atlanan, orcid, cross, not, sure).
    progress(metin) ve check() (durdurma) isteğe bağlı.

    Son 30 günde tüm adımlardan geçip adresi çıkmayan yazarlar (cache.seen "author", Scopus Yazar ID) hedef
    listesine alınmaz: aynı CSV yeniden gelince sınır (limit) sıradaki yazarlara kullanılır, OpenAlex eşleştirmesi
    boşa tekrarlanmaz. Sonucu eksik kalan yazar (istek düştü, ORCID sınırı ya da durma, kırpık yayın listesi)
    bu kayda yazılmaz."""
    say = progress or (lambda text: None)
    stats = {"hedef": 0, "atlanan": 0, "orcid": 0, "cross": 0, "not": "", "sure": {}}
    clock = time.monotonic()

    def lap(name):  # alt adım süresi (sn): sonuç postasında "Adım süreleri" satırı için
        nonlocal clock
        now = time.monotonic()
        stats["sure"][name] = now - clock
        clock = now
    targets = target_authors(papers, f, known_ids, None)
    if cache is not None and targets:
        skip = cache.get_seen("author", [t["id"] for t in targets])
        stats["atlanan"] = len(skip)
        targets = [t for t in targets if t["id"] not in skip]
    targets = targets[:limit]
    stats["hedef"] = len(targets)
    if not targets:
        return previous_author_contacts(papers, {}, contacts), stats
    say(f"Yazar eşleştirme (OpenAlex): {len(targets):,} hedef yazar".replace(",", "."))
    link_openalex(targets, net, check,
                  lambda d, t: say(f"Yazar eşleştirme (OpenAlex): {d:,}/{t:,} makale".replace(",", ".")))
    lap("Yazar eşleştirme (OpenAlex)")
    taken = set(contacts["E-posta"].astype(str).str.lower()) if len(contacts) else set()

    seen_orcid = cache.get_seen("orcid", [t["orcid"] for t in targets if t.get("orcid")]) if cache else set()
    orcid_found, orcid_empty, note = orcid_step(
        targets, net, seen_orcid, check, lambda d, t: say(f"ORCID: {d:,}/{t:,} profil".replace(",", ".")))
    lap("ORCID")
    orcid_found = {a: e for a, e in orcid_found.items() if e not in taken}
    taken |= set(orcid_found.values())

    rest = [t for t in targets if t["id"] not in orcid_found]
    seen_cross = cache.get_seen("cross", [t["oa_id"] for t in rest if t.get("oa_id")]) if cache else set()
    exclude = set(papers["DOI"].map(normalize_doi)) if "DOI" in papers.columns else set()
    cross_found, cross_empty = cross_step(
        rest, exclude, net, seen_cross, taken, check,
        lambda d, t: say(f"Yazarın diğer yayınları: {d:,}/{t:,} yazar".replace(",", ".")))
    lap("Yazarın diğer yayınları")
    orcid_done = set(orcid_empty) | seen_orcid
    cross_done = set(cross_empty) | seen_cross
    exhausted = [t["id"] for t in targets  # her adımda sorulup adresi kesin çıkmayan yazarlar: 30 gün atlanır
                 if t["id"] not in orcid_found and t["id"] not in cross_found and not t.get("link_failed")
                 and (not t.get("orcid") or t["orcid"] in orcid_done)
                 and (not t.get("oa_id") or t["oa_id"] in cross_done)]

    emails = list(orcid_found.values()) + list(cross_found.values())
    dup = {e for e in emails if emails.count(e) > 1}  # aynı adres iki kişiye çıktıysa hiçbirine verilmez
    found = {a: (e, MATCH_CROSS_ORCID, SOURCE_ORCID) for a, e in orcid_found.items() if e not in dup}
    found.update({a: (e, MATCH_CROSS_PAPER, SOURCE_CROSS) for a, e in cross_found.items() if e not in dup})
    stats.update(orcid=sum(1 for v in found.values() if v[1] == MATCH_CROSS_ORCID),
                 cross=sum(1 for v in found.values() if v[1] == MATCH_CROSS_PAPER))
    stats["not"] = note
    if cache is not None:
        try:
            cache.put_author_emails({a: v[0] for a, v in found.items()})
            cache.put_seen("orcid", orcid_empty)
            cache.put_seen("cross", cross_empty)
            cache.put_seen("author", exhausted)
        except Exception:  # noqa: BLE001 - önbellek yazılamazsa sonuç yine döner
            pass
    return previous_author_contacts(papers, found, contacts), stats
