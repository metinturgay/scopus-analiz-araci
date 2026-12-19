"""Resmî API ve açık üstveri katmanları: PDF indirmeden yazar e-postası (3. sekme ve sunucu işi).

Streamlit'e bağımlı değildir. Katmanlar (hepsi isteğe bağlı, hata verirse sessizce atlanır):

  PubMed üstverisi  NCBI efetch db=pubmed (POST, 200 PMID/istek). PubMed kaydındaki yazar kurum metni
                    (<AffiliationInfo>) çoğu zaman "Electronic address: ..." ile e-posta taşır. Açık
                    bibliyografik üstveridir: KAPALI makalede de kullanılır, makalenin kendisi indirilmez.
                    PMID OpenAlex'ten (ids.pmid) ya da NCBI ID dönüştürücüden gelir.
  Springer Nature   SPRINGER_API_KEY varsa: açık erişimli Springer/Nature/BMC makalelerinin JATS XML'i
                    resmî OpenAccess API'sinden, 20 DOI'lik OR sorgularıyla (≤1,5 istek/sn). Kota ya da
                    yetki hatasında (401/403/429) o iş için adım durur.
  CORE              CORE_API_KEY varsa: otomatik okunamayan (engellenen) AÇIK makaleler için CORE v3
                    arama sonucundaki tam metin (kurum arşivlerinin kopyası). Kaynakçadaki adresler
                    alınmasın diye metnin yalnız başı ve sonu taranır. 429/401/403'te adım durur.

API anahtarları yalnız ortam değişkeninden okunur (sunucuda ~/partner-bul/api.conf); koda, depoya ve günlüğe
yazılmaz. Hata iletilerinde istek adresi (anahtarı içerebilir) gösterilmez.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from fulltext import (
    NCBI_EFETCH, OPENALEX_BATCH, OPENALEX_RATE, SOURCE_CORE, SOURCE_PUBMED, ST_BLOCKED, ST_OK,
    USER_AGENT, RateLimiter, _is_author_email, _ncbi_query, _norm_email, _openalex_batch_select,
    emails_from_jats, emails_from_text, ncbi_interval, normalize_doi,
)
from scopus_parser import EMAIL_RE

SPRINGER_OA_JATS = "https://api.springernature.com/openaccess/jats"
CORE_SEARCH = "https://api.core.ac.uk/v3/search/works"
PUBMED_BATCH = 200
PUBMED_SUB_BATCH = 50
SPRINGER_BATCH = 20
SPRINGER_INTERVAL = 1 / 1.5          # ≤1,5 istek/sn
CORE_BATCH = 10
CORE_INTERVAL = 2.0                  # ≤0,5 istek/sn (CORE'un dakikalık sınırı düşük)
CORE_HEAD, CORE_TAIL = 15_000, 10_000  # tam metnin taranan başı ve sonu (kaynakça dışarıda kalsın)
MAX_RETRY_AFTER = 120                # 429'da bundan kısa bekleme istenirse bir kez beklenip yeniden denenir
SPRINGER_PREFIXES = ("10.1007/", "10.1038/", "10.1186/", "10.1057/", "10.1140/", "10.1365/", "10.1617/")
SPRINGER_HOSTS = ("springer", "nature.com", "biomedcentral")
STOP_CODES = (401, 403, 429)


class ApiStopped(Exception):
    """Kota, hız sınırı ya da yetki hatası: o iş için bu katman durur (iş sürer)."""


# --------------------------------------------------------------------------- #
# Ağ (testlerde sahtesi verilir)
# --------------------------------------------------------------------------- #

class Net:
    """Gerçek ağ. Testler aynı imzalı sahte bir nesne verir."""

    def get_json(self, url: str, headers: dict | None = None, timeout: int = 60) -> dict:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   **(headers or {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def get_bytes(self, url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 90) -> bytes:
        h = {"User-Agent": USER_AGENT, **(headers or {})}
        if data is not None:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()


REAL_NET = Net()


def springer_key() -> str:
    return os.environ.get("SPRINGER_API_KEY", "").strip()


def core_key() -> str:
    return os.environ.get("CORE_API_KEY", "").strip()


def _code(exc: Exception) -> int:
    return getattr(exc, "code", 0) or 0


# --------------------------------------------------------------------------- #
# PubMed üstverisi
# --------------------------------------------------------------------------- #

def emails_from_pubmed_xml(xml: bytes | str) -> dict[str, list[tuple[str, str]]]:
    """PubmedArticleSet -> {PMID: [(e-posta, "Soyadı, Ad"), ...]}. Adres, kurum metninde geçtiği yazara aittir;
    aynı adres birden çok yazarın kurum metninde geçiyorsa (kopyalanmış kurum metni) ad ipucu boş kalır.
    E-postası olmayan makale de boş listeyle döner (okundu, adres yok)."""
    root = ET.fromstring(xml)
    out: dict[str, list[tuple[str, str]]] = {}
    for art in root.iter("PubmedArticle"):
        pmid = (art.findtext("MedlineCitation/PMID") or "").strip()
        if not pmid:
            continue
        owners: dict[str, set] = {}
        for author in art.iter("Author"):
            last = (author.findtext("LastName") or "").strip()
            first = (author.findtext("ForeName") or author.findtext("Initials") or "").strip()
            name = ", ".join(p for p in (last, first) if p) if last else ""
            for aff in author.iter("Affiliation"):
                for m in EMAIL_RE.finditer(aff.text or ""):
                    email = _norm_email(m.group(0))
                    if _is_author_email(email):
                        owners.setdefault(email, set()).add(name)
        out[pmid] = [(e, next(iter(n)) if len(n) == 1 else "") for e, n in owners.items()]
    return out


def fetch_pubmed_emails(pmids, net: Net = REAL_NET, batch: int = PUBMED_BATCH, pause: float | None = None,
                        progress=None, sub_batch: int = PUBMED_SUB_BATCH, check=None) -> dict[str, list[list[str]]]:
    """PMID -> [[e-posta, ad], ...] (NCBI efetch db=pubmed, POST). Parti düşerse `sub_batch`'lik parçalarla bir
    kez daha denenir. Alınamayan PMID sözlükte olmaz (sonraki işte yeniden sorulur)."""
    pause = ncbi_interval() if pause is None else pause
    pmids = list(dict.fromkeys(str(p) for p in pmids if str(p).isdigit()))
    out: dict[str, list[list[str]]] = {}

    def efetch(part):
        body = urllib.parse.urlencode(_ncbi_query({"db": "pubmed", "retmode": "xml", "id": ",".join(part)})).encode()
        return emails_from_pubmed_xml(net.get_bytes(NCBI_EFETCH, data=body))

    for i in range(0, len(pmids), batch):
        if check:
            check()
        part = pmids[i:i + batch]
        try:
            got = efetch(part)
        except Exception:  # noqa: BLE001 - büyük parti düştüyse küçük parçalarla kurtarılır
            got = {}
            for j in range(0, len(part), sub_batch) if len(part) > sub_batch else ():
                if pause:
                    time.sleep(pause)
                try:
                    got.update(efetch(part[j:j + sub_batch]))
                except Exception:  # noqa: BLE001
                    continue
        for pmid, emails in got.items():
            out[pmid] = [list(x) for x in emails]
        if progress:
            progress(min(i + batch, len(pmids)), len(pmids))
        if pause:
            time.sleep(pause)
    return out


def fill_pmids(oa: dict[str, dict], net: Net = REAL_NET, check=None) -> set[str]:
    """Eski önbellek kayıtlarında `pmid` alanı yok: bu DOI'lerin PMID'i OpenAlex'ten tamamlanır (100 DOI/istek).
    Bulunamayan DOI'ye boş PMID yazılır (yeniden sorulmaz). İsteği düşen parti dokunulmadan kalır."""
    todo = [d for d, info in oa.items() if "pmid" not in info and "," not in d and "|" not in d]
    changed: set[str] = set()
    limiter = RateLimiter(1 / OPENALEX_RATE)
    for i in range(0, len(todo), OPENALEX_BATCH):
        if check:
            check()
        part = todo[i:i + OPENALEX_BATCH]
        limiter.wait()
        try:
            works = _openalex_batch_select(part, net.get_json, "doi,ids")
        except Exception:  # noqa: BLE001
            continue
        got = {normalize_doi(w.get("doi")): re.sub(r"\D", "", str((w.get("ids") or {}).get("pmid") or ""))
               for w in works}
        for d in part:
            oa[d]["pmid"] = got.get(d, "")
            changed.add(d)
    return changed


def add_pubmed_emails(oa: dict[str, dict], net: Net = REAL_NET, progress=None, check=None) -> set[str]:
    """PMID'i olan ve PMC'den e-posta gelmemiş makalelere oa[doi]["pubmed_emails"] yazar (kapalı olanlar dahil).
    Dönüş: bilgisi değişen DOI'ler (önbelleğe yeniden yazılmalı)."""
    changed = fill_pmids(oa, net, check)
    by_pmid: dict[str, list[str]] = {}
    for doi, info in oa.items():
        if info.get("pmid") and not info.get("pmc_emails") and "pubmed_emails" not in info:
            by_pmid.setdefault(info["pmid"], []).append(doi)
    got = fetch_pubmed_emails(by_pmid, net, progress=progress, check=check)
    for pmid, emails in got.items():
        for doi in by_pmid.get(pmid, []):
            oa[doi]["pubmed_emails"] = emails
            changed.add(doi)
    return changed


def add_metadata_emails(results: dict[str, dict], oa: dict[str, dict]) -> int:
    """PubMed üstverisindeki adresleri okuma sonuçlarına ekler (PDF'te ya da PMC'de olmayanlar; engellenen açık
    makalede de). Engellenen makalenin durumu değişmez (kullanıcı yine tamamlayabilir) ama adresleri listeye
    girer. Dönüş: eklenen adres sayısı."""
    added = 0
    for doi, res in results.items():
        extra = (oa.get(doi) or {}).get("pubmed_emails") or []
        have = {e for e, _ in res.get("emails") or []}
        new = [tuple(x) for x in extra if x[0] not in have]
        if new:
            if not res.get("emails"):
                res["source"] = SOURCE_PUBMED
            res["emails"] = list(res.get("emails") or []) + new
            added += len(new)
    return added


# --------------------------------------------------------------------------- #
# Springer Nature OpenAccess API
# --------------------------------------------------------------------------- #

_JATS_ARTICLE_RE = re.compile(rb"<article[\s>].*?</article>", re.S)
_JATS_DOI_RE = re.compile(rb'<article-id[^>]*pub-id-type="doi"[^>]*>\s*([^<]+?)\s*</article-id>')


def is_springer(doi: str, info: dict) -> bool:
    if doi.startswith(SPRINGER_PREFIXES):
        return True
    urls = [info.get("landing") or ""] + list(info.get("pdf_urls") or [])
    return any(h in u.lower() for u in urls for h in SPRINGER_HOSTS)


def springer_candidates(oa: dict[str, dict]) -> list[str]:
    """Açık erişimli, PMC'den e-posta gelmemiş, daha önce Springer'e sorulmamış Springer/Nature/BMC makaleleri."""
    return [d for d, info in oa.items() if info.get("is_oa") and not info.get("pmc_emails")
            and "springer_emails" not in info and is_springer(d, info)]


def emails_from_springer_jats(xml: bytes) -> dict[str, list[tuple[str, str]]]:
    """OpenAccess API yanıtı (birden çok <article>) -> {DOI: [(e-posta, ad)]}."""
    out = {}
    for m in _JATS_ARTICLE_RE.finditer(xml):
        art = m.group(0)
        idm = _JATS_DOI_RE.search(art[:50_000])
        if idm:
            out[normalize_doi(idm.group(1).decode("utf-8", "replace"))] = emails_from_jats(art)
    return out


def fetch_springer_emails(dois, key: str, net: Net = REAL_NET, batch: int = SPRINGER_BATCH,
                          pause: float = SPRINGER_INTERVAL, check=None, progress=None) -> tuple[dict, str]:
    """{DOI: [[e-posta, ad]] ya da None (Springer'de yok)} ve durma notu ("" ya da neden).
    Kota/yetki hatasında (401/403/429) durur; kalan DOI'ler sözlükte olmaz (PDF yolundan denenir)."""
    out: dict[str, list | None] = {}
    dois = list(dict.fromkeys(dois))
    limiter = RateLimiter(pause)
    for i in range(0, len(dois), batch):
        if check:
            check()
        part = dois[i:i + batch]
        q = "(" + " OR ".join(f"doi:{d}" for d in part) + ")"
        url = f"{SPRINGER_OA_JATS}?{urllib.parse.urlencode({'q': q, 'p': str(len(part)), 'api_key': key})}"
        limiter.wait()
        try:
            got = emails_from_springer_jats(net.get_bytes(url))
        except Exception as exc:  # noqa: BLE001 - adres yazılmaz (anahtar içerir)
            if _code(exc) == 404:  # API, sorgudaki hiçbir makale yoksa boş sonuç yerine 404 döndürür (18.12.2026)
                got = {}
            elif _code(exc) in STOP_CODES:
                return out, f"Springer API {_code(exc)} döndürdü (kota ya da anahtar); adım durduruldu"
            else:
                continue
        for d in part:
            out[d] = [list(x) for x in got[d]] if d in got else None
        if progress:
            progress(min(i + batch, len(dois)), len(dois))
    return out, ""


def add_springer_emails(oa: dict[str, dict], net: Net = REAL_NET, key: str | None = None, check=None,
                        progress=None) -> tuple[set[str], str]:
    """SPRINGER_API_KEY varsa adayların e-postalarını oa[doi]["springer_emails"]'e yazar (None: Springer'de yok,
    []: okundu ama adres yok). Dönüş: (değişen DOI'ler, not)."""
    key = springer_key() if key is None else key
    todo = springer_candidates(oa) if key else []
    if not todo:
        return set(), ""
    got, note = fetch_springer_emails(todo, key, net, check=check, progress=progress)
    for d, emails in got.items():
        oa[d]["springer_emails"] = emails
    return set(got), note


# --------------------------------------------------------------------------- #
# CORE v3
# --------------------------------------------------------------------------- #

def _core_text_emails(text: str) -> list[tuple[str, str]] | None:
    """CORE tam metninden adresler; metin yoksa (ya da "Not available for public API users") None."""
    if not text or len(text) < 500 or "not available for public api" in text[:300].lower():
        return None
    part = text if len(text) <= CORE_HEAD + CORE_TAIL else text[:CORE_HEAD] + "\n" + text[-CORE_TAIL:]
    return emails_from_text(part)


def fetch_core_emails(dois, key: str, net: Net = REAL_NET, batch: int = CORE_BATCH, pause: float = CORE_INTERVAL,
                      check=None, progress=None, sleep=time.sleep) -> tuple[dict, str]:
    """{DOI: [(e-posta, ipucu)]} (yalnız tam metni olanlar) ve durma notu. 429'da Retry-After kısa ise bir kez
    beklenir; yine olmazsa ya da 401/403'te adım durur."""
    out: dict[str, list] = {}
    dois = list(dict.fromkeys(dois))
    limiter = RateLimiter(pause)
    headers = {"Authorization": f"Bearer {key}"}
    for i in range(0, len(dois), batch):
        if check:
            check()
        part = dois[i:i + batch]
        q = " OR ".join(f'doi:"{d}"' for d in part)
        url = f"{CORE_SEARCH}?{urllib.parse.urlencode({'q': q, 'limit': str(3 * len(part))})}"
        data = None
        for attempt in (0, 1):
            limiter.wait()
            try:
                data = net.get_json(url, headers=headers, timeout=120)
                break
            except Exception as exc:  # noqa: BLE001
                code = _code(exc)
                wait_s = 0
                if code == 429 and attempt == 0:
                    try:
                        wait_s = int((getattr(exc, "headers", None) or {}).get("Retry-After") or 0)
                    except (TypeError, ValueError):
                        wait_s = 0
                if code == 429 and 0 < wait_s <= MAX_RETRY_AFTER and attempt == 0:
                    sleep(wait_s)
                    continue
                if code in STOP_CODES:
                    return out, f"CORE API {code} döndürdü (kota ya da anahtar); adım durduruldu"
                break
        for work in (data or {}).get("results", []):
            doi = normalize_doi(work.get("doi"))
            if doi in part and doi not in out:
                emails = _core_text_emails(work.get("fullText") or "")
                if emails is not None:
                    out[doi] = emails
        if progress:
            progress(min(i + batch, len(dois)), len(dois))
    return out, ""


def apply_core(results: dict[str, dict], dois, net: Net = REAL_NET, key: str | None = None, check=None,
               progress=None) -> tuple[list[dict], str]:
    """CORE_API_KEY varsa engellenen açık makaleleri (`dois`) CORE tam metniyle okur. Okunan makalenin durumu
    "Okundu" olur, kaynağı CORE (varsa PubMed adresleri korunur). Dönüş: (değişen sonuçlar, not)."""
    key = core_key() if key is None else key
    todo = [d for d in dois if d in results and results[d]["status"] == ST_BLOCKED]
    if not key or not todo:
        return [], ""
    got, note = fetch_core_emails(todo, key, net, check=check, progress=progress)
    changed = []
    for d, emails in got.items():
        res = results[d]
        have = {e for e, _ in emails}
        res.update(status=ST_OK, source=SOURCE_CORE, note="",
                   emails=list(emails) + [tuple(x) for x in res.get("emails") or [] if x[0] not in have])
        res.pop("cached", None)
        changed.append(res)
    return changed, note


# --------------------------------------------------------------------------- #
# Açık erişim bilgisine eklenen katmanlar (işçi ve 3. sekme ortak)
# --------------------------------------------------------------------------- #

def add_oa_layers(oa: dict[str, dict], net: Net = REAL_NET, cache=None, progress=None, check=None,
                  timings: dict | None = None) -> list[str]:
    """Açık erişim sorgusundan sonra: PubMed üstverisi (+ eski kayıtların PMID'i) ve anahtar varsa Springer.
    Değişen kayıtlar önbelleğe yeniden yazılır. progress(done, total, etiket). timings verilirse adım süreleri
    (sn) "PubMed üstverisi" ve "Springer" adlarıyla eklenir. Dönüş: kullanıcıya notlar."""
    def step(label):
        return (lambda d, t: progress(d, t, label)) if progress else None
    t0 = time.monotonic()
    changed = add_pubmed_emails(oa, net, progress=step("PubMed üstverisi"), check=check)
    t1 = time.monotonic()
    springer, note = add_springer_emails(oa, net, check=check, progress=step("Springer"))
    if timings is not None:
        timings["PubMed üstverisi"] = timings.get("PubMed üstverisi", 0) + t1 - t0
        if springer_key():
            timings["Springer"] = timings.get("Springer", 0) + time.monotonic() - t1
    changed |= springer
    if cache is not None and changed:
        try:
            cache.put_oa({d: oa[d] for d in changed})
        except Exception:  # noqa: BLE001 - önbellek yazılamazsa iş sürer
            pass
    return [note] if note else []
