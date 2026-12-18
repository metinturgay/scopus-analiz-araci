"""Açık erişimli makalelerin tam metninden yazar e-postaları (3. sekme).

Streamlit'e bağımlı değildir. Akış:
  1. lookup_open_access  OpenAlex'ten DOI başına açık erişim durumu, lisans ve tam metin bağlantıları;
                         ardından PubMed Central'daki makalelerin JATS XML'i NCBI'nin resmî API'lerinden
                         toplu alınır (200 DOI / 25 makale tek istek, saniyede en çok 3 istek)
  2. process_paper       açık erişimli makale için: PMC'den (ya da Springer API'sinden) gelen e-postalar
                         varsa onlar; yoksa PDF -> (PDF bağlantısı yoksa) dergi sayfası. Kapalı makalede
                         yalnız PubMed üstverisindeki adresler (sources.py; hiçbir şey indirilmez). Siteler kibarca gezilir:
                         aynı siteye tek istek, en az 1 sn ara, robots.txt ve Crawl-delay'e uyulur.
                         Engellenirse (403, robots.txt, bot doğrulama sayfası) aşmaya çalışmaz;
                         makale "tarayıcıda açın" olarak işaretlenir ve kullanıcı PDF'i kendisi yükler.
  3. emails_from_*       metinden e-postalar ve varsa kime ait oldukları
  4. fulltext_contacts   Scopus'ta zaten olmayan e-postaları yazarlara bağlayıp satırlara çevirir

Abonelikli (kapalı) makaleler hiç indirilmez: kurum lisansları toplu indirmeyi yasaklar.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

import pandas as pd
from bs4 import BeautifulSoup

from scopus_parser import (
    EMAIL_RE,
    MATCH_PREVIOUS,
    MATCH_TEXT_AUTHOR,
    MATCH_TEXT_ONLY,
    _clean,
    _compact,
    _first_initial,
    _fold,
    _tokens,
    _year,
    canonical_country,
    country_from_email,
    match_author,
    parse_authors,
)

USER_AGENT = ("UluslararasiPartnerBulucu/1.0 (+https://scopus-twinning.streamlit.app; "
              "academic use, open-access full text only)")
OPENALEX = "https://api.openalex.org/works"
# NCBI resmî API'leri (programlar için; kullanım koşulu: anahtarsız saniyede en çok 3 istek, tool adı).
# Web sayfaları robots.txt ile tarayıcılara kapalıdır; yalnız bu iki API uç noktası kullanılır.
NCBI_IDCONV = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
NCBI_EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
NCBI_TOOL = "UluslararasiPartnerBulucu"
NCBI_INTERVAL = 0.4         # anahtarsız NCBI: saniyede ≤3 istek
NCBI_INTERVAL_KEYED = 0.12  # NCBI_API_KEY tanımlıysa: saniyede ≤8 istek (NCBI sınırı 10)
OPENALEX_BATCH = 100        # DOI/istek; 200'lük URL OpenAlex'te HTTP 400 veriyor (18.12.2026 ölçümü)
OPENALEX_MIN_BATCH = 50     # 400/414 alan parti ikiye bölünüp bu boyuta kadar yeniden denenir
OPENALEX_WORKERS = 4        # OpenAlex partileri paralel çekilir...
OPENALEX_RATE = 8           # ...toplamda saniyede en çok bu kadar istekle (OpenAlex sınırı 10)
MAX_CRAWL_DELAY = 30  # robots.txt bundan uzun bekleme isterse o site hiç okunmaz
# Sürekli engelleyen site erken bırakılır: ilk GIVE_UP_AFTER denemenin başarı oranı GIVE_UP_SUCCESS'in
# altındaysa o sitenin kalan makaleleri istek atılmadan "tarayıcıda açın" listesine geçer (kullanıcı
# kararı 2026-12-18: doi.org ve ScienceDirect'te başarı ~%6 iken saatler harcanıyordu).
GIVE_UP_AFTER = 30
GIVE_UP_SUCCESS = 0.10
GIVE_UP_ZERO_AFTER = 10   # ilk 10 denemenin hiçbiri başarılı değilse 30'u beklemeden bırakılır
MAX_PDF_CANDIDATES = 4    # makale başına denenen en çok PDF bağlantısı
SLOW_HOST_DELAY = 2.0     # robots.txt Crawl-delay bundan uzunsa (arXiv 15 sn) site adaylarda sona alınır
# PDF bağlantı sırası (_oa_info, process_paper): önce açık arşivler, en son sürekli engelleyen yayıncılar.
REPOSITORY_HOSTS = ("zenodo.org", "hal.science", "archives-ouvertes.fr", "arxiv.org", "biorxiv.org",
                    "medrxiv.org", "osf.io", "core.ac.uk", "figshare.com", "pdfs.semanticscholar.org")
HARD_HOSTS = ("sciencedirect.com", "onlinelibrary.wiley.com", "tandfonline.com", "link.springer.com", "doi.org")
SKIPPED_REASON = "site çoğunlukla engelliyor, denenmedi"
ROBOTS_REASON = "robots.txt izin vermiyor"  # bellek içi kural: give_up sayacına girmez
MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Yönlendirmeyi urllib izlemesin: PoliteFetcher her adımda hedef sitenin kurallarını kendisi uygular."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # HTTPError (30x) olarak döner


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())
PMC_ID_RE = re.compile(r"\bPMC(\d{1,10})\b")
_NCBI_HOSTS = ("ncbi.nlm.nih.gov", "europepmc.org")  # PDF/sayfa bağlantıları robots.txt ile kapalı

SOURCE_SCOPUS = "Scopus yazışma adresi"
SOURCE_FULLTEXT = "Makale tam metni"
SOURCE_UPLOAD = "Yüklenen PDF"

SOURCE_PMC = "PubMed Central XML"
SOURCE_PREVIOUS = "Önceki makaleden (Scopus Yazar ID)"  # ortak önbellek: ağ isteği yok
SOURCE_PUBMED = "PubMed üstverisi"           # sources.py: PubMed kayıt üstverisindeki adres (kapalı makalede de)
SOURCE_SPRINGER = "Springer OpenAccess XML"   # sources.py: SPRINGER_API_KEY varsa
SOURCE_CORE = "CORE tam metni"                # sources.py: CORE_API_KEY varsa, otomatik okunamayan açık makale
SOURCE_ORCID = "ORCID"                        # author_enrich.py: yazarın herkese açık ORCID e-postası
SOURCE_CROSS = "Yazarın diğer açık yayını (PMC/PubMed)"  # author_enrich.py
# fulltext_contacts'ta Kaynak sütununa olduğu gibi geçen sonuç kaynakları (diğerleri "Makale tam metni")
ROW_SOURCES = (SOURCE_UPLOAD, SOURCE_PMC, SOURCE_PUBMED, SOURCE_SPRINGER, SOURCE_CORE)
ST_OK = "Okundu"
ST_BLOCKED = "Tarayıcıda açın"
ST_CLOSED = "Kapalı erişim"
ST_UNKNOWN = "OpenAlex'te yok"
ST_NO_DOI = "DOI yok"

# Yayıncı/dergi personeli adresleri: yazar değildir.
_IGNORED_DOMAINS = (
    "elsevier.com", "springer.com", "springernature.com", "mdpi.com", "wiley.com", "frontiersin.org",
    "tandf.co.uk", "informa.com", "plos.org", "biomedcentral.com", "oup.com", "degruyter.com",
    "emerald.com", "sagepub.com", "iop.org", "copernicus.org", "hindawi.com", "cambridge.org",
    "example.com", "example.org", "crossref.org", "orcid.org", "europepmc.org", "ncbi.nlm.nih.gov",
)
_IGNORED_LOCAL = ("permissions", "journals", "editorial", "editor", "support", "info", "noreply",
                  "no-reply", "reprints", "submissions", "office", "contact", "help")

_GROUP_RE = re.compile(r"\{([^{}@]{2,300})\}\s*@\s*([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})")
_HINT_RE = re.compile(r"(" + EMAIL_RE.pattern + r")\s*\(([^()@\d]{2,80})\)")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>]+", re.I)


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #

def normalize_doi(doi) -> str:
    doi = _clean(doi).lower()
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", doi)
    return doi.rstrip(".,;)")


def _is_author_email(email: str) -> bool:
    local, _, domain = email.lower().partition("@")
    if any(domain == d or domain.endswith("." + d) for d in _IGNORED_DOMAINS):
        return False
    return not any(local == w or local.startswith(w + ".") for w in _IGNORED_LOCAL)


def _norm_email(email: str) -> str:
    return email.strip().strip(".,;:()[]<>").lower()


# --------------------------------------------------------------------------- #
# 1) OpenAlex: açık erişim durumu
# --------------------------------------------------------------------------- #

def _get_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _get_bytes(url: str, timeout: int = 90, data: bytes | None = None) -> bytes:
    """GET; `data` verilirse form gövdeli POST (NCBI efetch'te uzun kimlik listesi URL'ye sığmaz)."""
    headers = {"User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _host_matches(host: str, names) -> bool:
    return any(host == n or host.endswith("." + n) or (n.count(".") > 1 and n in host) for n in names)


def url_rank(url: str) -> int:
    """PDF bağlantısının sırası: 0 açık arşiv, 1 diğer, 2 sürekli engelleyen yayıncı."""
    host = urllib.parse.urlsplit(url or "").netloc.lower()
    if _host_matches(host, REPOSITORY_HOSTS):
        return 0
    return 2 if _host_matches(host, HARD_HOSTS) else 1


def _ncbi_key() -> str:
    return os.environ.get("NCBI_API_KEY", "").strip()


def ncbi_interval() -> float:
    return NCBI_INTERVAL_KEYED if _ncbi_key() else NCBI_INTERVAL


def _ncbi_query(q: dict) -> dict:
    q = dict(q, tool=NCBI_TOOL)
    if _ncbi_key():
        q["api_key"] = _ncbi_key()
    return q


def _openalex_query(q: dict) -> dict:
    """İsteğe bağlı OPENALEX_MAILTO / OPENALEX_API_KEY (sunucuda tanımlanır; koda/depoya yazılmaz)."""
    q = dict(q)
    for env, key in (("OPENALEX_MAILTO", "mailto"), ("OPENALEX_API_KEY", "api_key")):
        if os.environ.get(env, "").strip():
            q[key] = os.environ[env].strip()
    return q


class RateLimiter:
    """İş parçacıkları arasında ortak: istek başlangıçları arasında en az `interval` saniye."""

    def __init__(self, interval: float):
        self.interval = max(0.0, interval)
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if not self.interval:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)


def _pmcid_in(*texts) -> str:
    for t in texts:
        m = PMC_ID_RE.search(t or "")
        if m:
            return "PMC" + m.group(1)
    return ""


def _oa_info(work: dict) -> dict:
    oa = work.get("open_access") or {}
    best = work.get("best_oa_location") or {}
    locations = [best] + list(work.get("locations") or [])

    def rank(loc) -> int:  # açık arşiv (OpenAlex kaynak türü ya da bilinen site) önce; NCBI zaten denenmez
        host = urllib.parse.urlsplit(loc["pdf_url"]).netloc.lower()
        repo = ((loc.get("source") or {}).get("type") == "repository") and not _host_matches(host, _NCBI_HOSTS)
        return 0 if repo else url_rank(loc["pdf_url"])

    with_pdf = [l for l in locations if l and l.get("pdf_url")]
    pdfs = list(dict.fromkeys(l["pdf_url"] for l in sorted(with_pdf, key=rank)))  # sıralama kararlı
    landing = best.get("landing_page_url") or ((work.get("primary_location") or {}).get("landing_page_url"))
    pmid = re.sub(r"\D", "", str((work.get("ids") or {}).get("pmid") or ""))  # ".../pubmed.ncbi.nlm.nih.gov/123"
    pmcid = _pmcid_in((work.get("ids") or {}).get("pmcid"),
                      *(l.get(k) for l in locations if l for k in ("pdf_url", "landing_page_url")))
    return {
        "is_oa": bool(oa.get("is_oa")),
        "oa_status": oa.get("oa_status") or "",
        "license": best.get("license") or "",
        "pdf_urls": pdfs,
        "landing": landing or "",
        "pmcid": pmcid,
        "pmid": pmid,  # eski önbellek kayıtlarında yok: .get("pmid", "") ile okunmalı
    }


def pmc_ids_for(dois, get_json=_get_json, batch: int = 200, pause: float | None = None, progress=None,
                failed: set | None = None, pmids: dict | None = None) -> dict[str, str]:
    """DOI -> PMCID (NCBI ID dönüştürücü; 200 DOI tek istek). İsteği başarısız olan DOI'ler `failed`'a eklenir;
    `pmids` verilirse yanıttaki PubMed kimlikleri (DOI -> PMID) ona yazılır.
    pause None: NCBI sınırına göre (anahtarsız 0,4 sn, NCBI_API_KEY ile 0,12 sn)."""
    pause = ncbi_interval() if pause is None else pause
    out: dict[str, str] = {}
    dois = list(dois)
    for i in range(0, len(dois), batch):
        q = _ncbi_query({"ids": ",".join(dois[i:i + batch]), "format": "json"})
        try:
            data = get_json(f"{NCBI_IDCONV}?{urllib.parse.urlencode(q)}")
        except Exception:  # noqa: BLE001
            data = {}
            if failed is not None:
                failed.update(dois[i:i + batch])
        for rec in data.get("records", []):
            doi, pmcid = normalize_doi(rec.get("doi") or rec.get("requested-id")), rec.get("pmcid") or ""
            if doi and pmcid.startswith("PMC"):
                out[doi] = pmcid
            if doi and pmids is not None and str(rec.get("pmid") or "").isdigit():
                pmids[doi] = str(rec["pmid"])
        if progress:
            progress(min(i + batch, len(dois)), len(dois))
        if pause:
            time.sleep(pause)
    return out


_ARTICLE_RE = re.compile(rb"<article[\s>].*?</article>", re.S)
_ARTICLE_PMC_RE = re.compile(rb'<article-id pub-id-type="pmc(?:id)?">\s*(?:PMC)?(\d+)\s*</article-id>')


def split_pmc_articleset(xml: bytes) -> dict[str, bytes]:
    """efetch çıktısını (pmc-articleset) PMCID -> tek makale XML'ine böler."""
    out = {}
    for m in _ARTICLE_RE.finditer(xml):
        art = m.group(0)
        idm = _ARTICLE_PMC_RE.search(art[:20000])
        if idm:
            out["PMC" + idm.group(1).decode()] = art
    return out


def fetch_pmc_emails(pmcids, get_bytes=_get_bytes, batch: int = 100, pause: float | None = None,
                     progress=None, sub_batch: int = 25) -> dict[str, list[list[str]]]:
    """PMCID -> [[e-posta, ad], ...] (NCBI efetch, POST; 100 makale tek istek). Parti başarısız olursa
    `sub_batch`'lik parçalarla bir kez daha denenir. Alınamayan makale sözlükte olmaz (PDF yolundan denenir)."""
    pause = ncbi_interval() if pause is None else pause
    out: dict[str, list[list[str]]] = {}
    pmcids = list(dict.fromkeys(pmcids))

    def efetch(part) -> dict[str, bytes]:
        body = urllib.parse.urlencode(_ncbi_query({"db": "pmc", "id": ",".join(p[3:] for p in part)})).encode()
        return split_pmc_articleset(get_bytes(NCBI_EFETCH, data=body))

    for i in range(0, len(pmcids), batch):
        part = pmcids[i:i + batch]
        try:
            articles = efetch(part)
        except Exception:  # noqa: BLE001 - büyük parti düştüyse küçük parçalarla kurtarılır
            articles = {}
            for j in range(0, len(part), sub_batch) if len(part) > sub_batch else ():
                if pause:
                    time.sleep(pause)
                try:
                    articles.update(efetch(part[j:j + sub_batch]))
                except Exception:  # noqa: BLE001 - bu parça PDF yolundan denenir
                    continue
        for pmcid, art in articles.items():
            try:
                out[pmcid] = [list(x) for x in emails_from_jats(art)]
            except Exception:  # noqa: BLE001
                continue
        if progress:
            progress(min(i + batch, len(pmcids)), len(pmcids))
        if pause:
            time.sleep(pause)
    return out


OA_SELECT = "doi,ids,open_access,best_oa_location,locations,primary_location"


def _openalex_batch(part: list[str], get_json) -> list[dict]:
    return _openalex_batch_select(part, get_json, OA_SELECT)


def _openalex_batch_select(part: list[str], get_json, select: str) -> list[dict]:
    """Bir OpenAlex DOI partisi (`select` alanlarıyla). URL çok uzun (400/414) derse ikiye bölünüp yeniden denenir."""
    q = _openalex_query({"filter": "doi:" + "|".join(part), "per-page": str(max(len(part), 1)), "select": select})
    try:
        return get_json(f"{OPENALEX}?{urllib.parse.urlencode(q)}").get("results", [])
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 414) or len(part) <= OPENALEX_MIN_BATCH:
            raise
    half = (len(part) + 1) // 2
    return _openalex_batch_select(part[:half], get_json, select) + _openalex_batch_select(part[half:], get_json, select)


def lookup_open_access(dois, get_json=_get_json, batch: int = OPENALEX_BATCH, pause: float | None = None,
                       progress=None, get_bytes=_get_bytes, pmc: bool = True,
                       failed: set | None = None, workers: int = OPENALEX_WORKERS) -> dict[str, dict]:
    """DOI listesi için OpenAlex bilgisi, ardından PMC'deki makalelerin e-postaları (toplu, resmî API).

    OpenAlex partileri `workers` iş parçacığıyla, toplamda `pause` saniyede bir istekten (varsayılan
    1/OPENALEX_RATE) hızlı olmadan çekilir. NCBI ID dönüştürücü ayrı bir servis olduğundan aynı anda,
    kendi hız sınırıyla (tek iş parçacığı) çalışır; efetch ikisi bitince başlar. NCBI'ye hiçbir an
    paralel istek gitmez.

    progress(done, total, label) yalnız çağıran iş parçacığından çağrılır (işçinin durdurma denetimi ve
    Streamlit için gerekli). Ne OpenAlex'te ne PMC'de olan DOI sözlükte yer almaz. `failed` verilirse
    isteği başarısız olan (OpenAlex ya da NCBI ID dönüştürücü) DOI'ler ona eklenir: bunlar "bulunamadı"
    sayılmamalı (önbellek bunları negatif kaydetmez)."""
    clean = sorted({d for d in (normalize_doi(x) for x in dois) if d and "," not in d and "|" not in d})
    out: dict[str, dict] = {}
    if not clean:
        return out
    limiter = RateLimiter(1 / OPENALEX_RATE if pause is None else pause)
    pmc_failed: set = set()
    pmc_pmids: dict[str, str] = {}
    pmc_progress = {"done": 0, "total": 0}

    def openalex(part):
        limiter.wait()
        return _openalex_batch(part, get_json)

    pool = ThreadPoolExecutor(max_workers=max(1, workers) + 1, thread_name_prefix="acik-erisim")
    try:
        idconv = pool.submit(pmc_ids_for, clean, get_json, failed=pmc_failed, pmids=pmc_pmids,
                             progress=lambda d, t: pmc_progress.update(done=d, total=t)) if pmc else None
        parts = {pool.submit(openalex, clean[i:i + batch]): clean[i:i + batch] for i in range(0, len(clean), batch)}
        pending, done = set(parts), 0
        while pending:
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for fut in finished:
                try:
                    works = fut.result()
                except Exception:  # noqa: BLE001 - bir parti başarısızsa diğerleri sürer
                    works = []
                    if failed is not None:
                        failed.update(parts[fut])
                for work in works:
                    doi = normalize_doi(work.get("doi"))
                    if doi:
                        out[doi] = _oa_info(work)
                done += len(parts[fut])
            if progress:
                progress(done, len(clean), "OpenAlex")
        if idconv is None:
            return out
        while not idconv.done():  # OpenAlex bitti, ID dönüştürücü sürüyor
            wait([idconv], timeout=1)
            if progress:
                progress(pmc_progress["done"], pmc_progress["total"] or len(clean), "PubMed Central kimlikleri")
        pmcids = idconv.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if failed is not None:
        failed.update(pmc_failed)

    step = (lambda label: (lambda d, t: progress(d, t, label))) if progress else (lambda label: None)
    for doi, pmcid in pmcids.items():
        info = out.setdefault(doi, {"is_oa": True, "oa_status": "", "license": "", "pdf_urls": [],
                                    "landing": "", "pmcid": "", "pmid": ""})
        info["pmcid"] = pmcid
        info["is_oa"] = True  # PMC'deki makale herkese açıktır
    for doi, pmid in pmc_pmids.items():  # OpenAlex'te PMID'i olmayan makale (PubMed üstverisi katmanı için)
        if doi in out and not out[doi].get("pmid"):
            out[doi]["pmid"] = pmid
    by_pmc = {info["pmcid"]: info for info in out.values() if info.get("pmcid")}
    for pmcid, emails in fetch_pmc_emails(by_pmc, get_bytes, progress=step("PubMed Central XML")).items():
        by_pmc[pmcid]["pmc_emails"] = emails
    return out


# --------------------------------------------------------------------------- #
# 2) Kibar indirici
# --------------------------------------------------------------------------- #

@dataclass
class Fetched:
    ok: bool
    data: bytes = b""
    reason: str = ""


_DRAIN_LIMIT = 65_536  # okunmamış gövde bundan küçükse okunup atılır, bağlantı yeniden kullanılır


def _finish(resp) -> None:
    """Yanıtı bitirir: küçük gövde (yönlendirme, hata sayfası) okunup atılır ve bağlantı havuza döner;
    büyük ya da uzunluğu bilinmeyen gövdede bağlantı kapatılır (bir sonraki istek yeni bağlantı açar)."""
    remaining = getattr(resp, "length_remaining", None)
    try:
        if remaining is not None and remaining <= _DRAIN_LIMIT:
            resp.drain_conn()
        else:
            resp.close()
    except Exception:  # noqa: BLE001
        resp.close()
    resp.release_conn()


class _PooledResponse:
    """urllib3 yanıtını PoliteFetcher'ın beklediği urllib biçimine çevirir (status, headers, read)."""

    def __init__(self, resp, errors):
        self._r, self._errors, self._done = resp, errors, False
        self.status, self.headers = resp.status, resp.headers

    def read(self, amt: int) -> bytes:
        try:
            chunk = self._r.read(amt)
        except self._errors[0] as exc:  # urllib3 okuma zaman aşımı
            raise TimeoutError(str(exc)) from exc
        except self._errors[1] as exc:  # kopan bağlantı vb.
            raise urllib.error.URLError(exc) from exc
        if not chunk:
            self._done = True
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._done:
            self._r.release_conn()
        else:
            _finish(self._r)
        return False


def pooled_opener():
    """Keep-Alive destekli bağlantı havuzu (urllib3; Streamlit/requests ile zaten kurulu). Yönlendirme ve
    yeniden deneme kapalı: yönlendirmeler PoliteFetcher'da adım adım, kurallarıyla izlenir. urllib3 yoksa None.

    Dönen işlev urllib'in `opener.open(req, timeout=)` arayüzündedir: 4xx/5xx'te HTTPError, zaman aşımında
    TimeoutError, bağlantı hatasında URLError fırlatır; böylece hata nedenleri eskisiyle aynı kalır."""
    try:
        import urllib3
    except ImportError:  # pragma: no cover
        return None
    pool = urllib3.PoolManager(num_pools=128, maxsize=1, block=False, retries=False)
    errors = (urllib3.exceptions.TimeoutError, urllib3.exceptions.HTTPError)

    def open_(req: urllib.request.Request, timeout: float = 20):
        try:
            resp = pool.urlopen("GET", req.full_url, headers=dict(req.header_items()), redirect=False,
                                retries=False, preload_content=False,
                                timeout=urllib3.Timeout(connect=timeout, read=timeout))
        except errors[0] as exc:
            raise TimeoutError(str(exc)) from exc
        except errors[1] as exc:
            raise urllib.error.URLError(exc) from exc
        if resp.status >= 400:
            headers = resp.headers
            _finish(resp)
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason or "", headers, None)
        return _PooledResponse(resp, errors)

    return open_


def _location(url: str, headers) -> str:
    loc = headers.get("Location") if headers is not None else None
    return urllib.parse.urljoin(url, loc) if loc else ""


class PoliteFetcher:
    """Aynı siteye aynı anda tek istek, istekler arasında en az `min_interval` saniye.

    robots.txt'ye uyar; 403/429, bot doğrulama sayfası ya da beklenmeyen içerik "engellendi" sayılır
    ve yeniden denenmez. Yönlendirmeler (ör. doi.org -> yayıncı, en çok MAX_REDIRECTS adım) tek tek izlenir:
    her adımın sitesine kendi robots.txt'si, Crawl-delay'i, kilidi ve erken bırakma durumu uygulanır;
    deneme/başarı sayısı yönlendiren siteye değil, son ulaşılan siteye yazılır.
    """

    def __init__(self, min_interval: float = 1.0, timeout: int = 20, max_bytes: int = 30_000_000,
                 opener=None, check_robots: bool = True, total_timeout: float = 45,
                 give_up_after: int = GIVE_UP_AFTER, give_up_success: float = GIVE_UP_SUCCESS,
                 give_up_zero_after: int = GIVE_UP_ZERO_AFTER):
        self.min_interval = min_interval
        self.timeout = timeout
        self.total_timeout = total_timeout
        self.max_bytes = max_bytes
        self._open = opener or pooled_opener() or _NO_REDIRECT_OPENER.open  # Keep-Alive; yoksa urllib
        self.check_robots = check_robots
        self._locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._delay: dict[str, float] = {}
        self.give_up_after, self.give_up_success = give_up_after, give_up_success
        self.give_up_zero_after = give_up_zero_after
        self._tries: dict[str, list[int]] = {}  # site -> [deneme, başarı]
        self._guard = threading.Lock()

    def _lock_for(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(host, threading.Lock())

    def _raw(self, url: str, accept: str) -> tuple[int, bytes, str]:
        """Tek istek, yönlendirme izlenmez. Dönüş: (durum, gövde, yönlendirme adresi)."""
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        deadline = time.monotonic() + self.total_timeout
        try:
            with self._open(req, timeout=self.timeout) as r:
                status = getattr(r, "status", 200)
                if status in _REDIRECT_CODES:
                    return status, b"", _location(url, getattr(r, "headers", None))
                chunks, size = [], 0
                while size <= self.max_bytes:
                    chunk = r.read(256_000)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                    if time.monotonic() > deadline:  # çok yavaş akan sunucu
                        raise TimeoutError("toplam süre aşıldı")
                return status, b"".join(chunks), ""
        except urllib.error.HTTPError as e:
            return e.code, b"", _location(url, e.headers) if e.code in _REDIRECT_CODES else ""

    def _wait(self, host: str) -> None:
        gap = max(self.min_interval, self._delay.get(host, 0))
        delay = gap - (time.monotonic() - self._last.get(host, -1e9))
        if delay > 0:
            time.sleep(delay)
        self._last[host] = time.monotonic()

    def _allowed(self, url: str, host: str) -> bool:
        if not self.check_robots:
            return True
        if host not in self._robots:
            parts = urllib.parse.urlsplit(url)
            rp = None
            try:
                self._wait(host)
                robots_url = f"{parts.scheme}://{host}/robots.txt"
                for _ in range(MAX_REDIRECTS + 1):  # robots.txt'nin kendi yönlendirmesi izlenir (http->https gibi)
                    status, body, moved = self._raw(robots_url, "text/plain")
                    if not moved:
                        break
                    robots_url = moved
                if status == 200 and body:
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(body.decode("utf-8", "replace").splitlines())
            except Exception:  # noqa: BLE001 - robots.txt okunamazsa kısıt yok sayılır
                rp = None
            self._robots[host] = rp
            if rp is not None:
                try:
                    self._delay[host] = float(rp.crawl_delay(USER_AGENT) or 0)
                except (TypeError, ValueError):
                    self._delay[host] = 0
        rp = self._robots[host]
        return rp is None or rp.can_fetch(USER_AGENT, url)

    def _given_up_locked(self, host: str) -> bool:  # self._guard tutulurken çağrılır
        """İlk `give_up_after` denemede başarı oranı `give_up_success`'in altındaysa; ya da ilk
        `give_up_zero_after` denemenin hiçbiri başarılı değilse (ör. art arda 403). give_up_after=0: hiç bırakma."""
        tries, ok = self._tries.get(host, (0, 0))
        if not self.give_up_after:
            return False
        if self.give_up_zero_after and tries >= self.give_up_zero_after and ok == 0:
            return True
        return tries >= self.give_up_after and ok < self.give_up_success * tries

    def given_up(self, host: str) -> bool:
        with self._guard:
            return self._given_up_locked(host)

    def given_up_hosts(self) -> dict[str, tuple[int, int]]:
        """Bırakılan siteler: {site: (deneme, başarı)}."""
        with self._guard:
            return {h: tuple(t) for h, t in self._tries.items() if self._given_up_locked(h)}

    def slow_host(self, host: str) -> bool:
        """robots.txt'si uzun bekleme (Crawl-delay) isteyen site (arXiv 15 sn): adaylarda sona alınır ki
        24 iş parçacığı o sitenin sırasında beklemesin. Henüz robots.txt'si okunmamış site yavaş sayılmaz."""
        with self._guard:
            return self._delay.get(host, 0) > SLOW_HOST_DELAY

    def reset_give_up(self) -> None:
        """Erken bırakma sayaçlarını sıfırlar (yeniden deneme turu için). robots.txt bilgisi ve siteler arası
        bekleme süreleri korunur: kibarlık kuralları sıfırlanmaz."""
        with self._guard:
            self._tries.clear()

    def get(self, url: str, kind: str) -> Fetched:
        """kind: 'pdf', 'xml' ya da 'html'. Yönlendirmeler adım adım izlenir."""
        for _ in range(MAX_REDIRECTS + 1):
            parts = urllib.parse.urlsplit(url)
            host = parts.netloc.lower()
            if parts.scheme not in ("http", "https") or not host:
                return Fetched(False, reason="geçersiz bağlantı")
            got = self._get(url, kind, host)
            if isinstance(got, str):  # yönlendirme: sıradaki adımın sitesine geç
                url = got
                continue
            if got.reason != SKIPPED_REASON and not got.reason.startswith(ROBOTS_REASON):
                with self._guard:  # son ulaşılan site adına sayılır
                    t = self._tries.setdefault(host, [0, 0])
                    t[0] += 1
                    t[1] += int(got.ok)
            return got
        return Fetched(False, reason=f"çok fazla yönlendirme (>{MAX_REDIRECTS})")

    def _get(self, url: str, kind: str, host: str) -> Fetched | str:
        """Tek adım. Yönlendirmede sıradaki adresi (str) döndürür."""
        accept = {"pdf": "application/pdf", "xml": "application/xml", "html": "text/html"}[kind]
        if self.given_up(host):
            return Fetched(False, reason=SKIPPED_REASON)
        with self._lock_for(host):
            if self.given_up(host):  # sırada beklerken site bırakılmış olabilir
                return Fetched(False, reason=SKIPPED_REASON)
            try:
                if not self._allowed(url, host):
                    return Fetched(False, reason=ROBOTS_REASON)
                if self._delay.get(host, 0) > MAX_CRAWL_DELAY:
                    return Fetched(False, reason=f"{ROBOTS_REASON} (çok uzun bekleme istiyor)")
                self._wait(host)
                status, data, moved = self._raw(url, accept)
            except TimeoutError:
                return Fetched(False, reason="zaman aşımı")
            except Exception as exc:  # noqa: BLE001
                return Fetched(False, reason=f"bağlantı hatası ({type(exc).__name__})")
        if status in _REDIRECT_CODES:
            return moved or Fetched(False, reason=f"HTTP {status} (yönlendirme adresi yok)")
        if status != 200:
            return Fetched(False, reason=f"HTTP {status}")
        if len(data) > self.max_bytes:
            return Fetched(False, reason="dosya çok büyük")
        head = data[:4000].lstrip()
        if kind == "pdf" and not data.startswith(b"%PDF"):
            return Fetched(False, reason="PDF yerine sayfa döndü (bot doğrulaması olabilir)")
        if kind == "xml" and b"<article" not in head and b"<!DOCTYPE article" not in head:
            return Fetched(False, reason="beklenen XML değil")
        if kind == "html" and b"citation_" not in data[:300_000]:
            return Fetched(False, reason="makale sayfası değil (bot doğrulaması olabilir)")
        return Fetched(True, data)


# --------------------------------------------------------------------------- #
# 3) E-posta ayıklama
# --------------------------------------------------------------------------- #

def _prepare_text(text: str) -> str:
    text = text.replace("­", "").replace("ﬁ", "fi").replace("ﬂ", "fl").replace("‐", "-")
    text = re.sub(r"\s*@\s*", "@", text)          # "ali @ x.edu", satır sonunda bölünen adresler
    text = re.sub(r"(?<=@[\w.-])\s*\n\s*(?=[\w-]+\.)", "", text)
    return text


def emails_from_text(text: str) -> list[tuple[str, str]]:
    """Düz metinden (e-posta, ad ipucu) çiftleri. İpucu: "a@x.org (A. Smith)" biçimindeki ad."""
    text = _prepare_text(text)
    found: dict[str, str] = {}
    for m in _HINT_RE.finditer(text):
        found.setdefault(_norm_email(m.group(1)), m.group(2).strip())
    for m in _GROUP_RE.finditer(text):  # {ali,veli}@x.edu
        for local in re.split(r"[,;|\s]+", m.group(1)):
            local = local.strip()
            if local and re.fullmatch(r"[A-Za-z0-9._%+'-]+", local):
                found.setdefault(f"{local}@{m.group(2)}".lower(), "")
    for m in EMAIL_RE.finditer(text):
        found.setdefault(_norm_email(m.group(0)), "")
    return [(e, h) for e, h in found.items() if _is_author_email(e)]


_PDFIUM_LOCK = threading.Lock()  # PDFium iş parçacığı güvenli değil: aynı anda tek belge okunur


def pdf_text(data: bytes, pages=(0, 1, -2, -1)) -> str:
    """PDF'in ilk ve son sayfalarının metni (e-postalar hemen hep buralarda)."""
    with _PDFIUM_LOCK:
        return _pdf_text(data, pages)


def _pdf_text(data: bytes, pages) -> str:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(data)
    try:
        n = len(pdf)
        chosen = sorted({p % n for p in pages if -n <= p < n})
        out = []
        for i in chosen:
            page = pdf[i]
            textpage = page.get_textpage()
            out.append(textpage.get_text_range())
            textpage.close()
            page.close()
        return "\n".join(out)
    finally:
        pdf.close()


def emails_from_jats(xml: bytes | str) -> list[tuple[str, str]]:
    """JATS (Europe PMC / yayıncı XML) içinden (e-posta, ad) çiftleri; ad, yazar etiketinden gelir."""
    soup = BeautifulSoup(xml, "html.parser")
    corresp = {}
    for c in soup.find_all("corresp"):
        mails = [_norm_email(m.group(0)) for m in EMAIL_RE.finditer(c.get_text(" "))]
        if c.get("id"):
            corresp[c["id"]] = mails
    found: dict[str, str] = {}
    for contrib in soup.find_all("contrib"):
        if contrib.get("contrib-type", "author") != "author":
            continue
        sur = contrib.find("surname")
        given = contrib.find("given-names")
        name = ", ".join(t.get_text(" ", strip=True) for t in (sur, given) if t)
        mails = [_norm_email(m.group(0)) for e in contrib.find_all("email") for m in EMAIL_RE.finditer(e.get_text())]
        for x in contrib.find_all("xref", attrs={"ref-type": "corresp"}):
            linked = corresp.get(x.get("rid", ""), [])
            if len(linked) == 1:
                mails.append(linked[0])
        for mail in mails:
            if name:
                found[mail] = name
    for e, h in emails_from_text(soup.get_text(" ")):
        found.setdefault(e, h)
    return [(e, h) for e, h in found.items() if _is_author_email(e)]


def parse_landing_page(html: bytes | str) -> tuple[list[tuple[str, str]], str]:
    """Dergi sayfasındaki Google Scholar etiketleri: citation_author + citation_author_email; PDF bağlantısı."""
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, str] = {}
    current = ""
    pdf_url = ""
    for meta in soup.find_all("meta"):
        name = (meta.get("name") or "").lower()
        content = (meta.get("content") or "").strip()
        if name == "citation_author":
            current = content
        elif name == "citation_author_email" and EMAIL_RE.fullmatch(content.strip(".")):
            found.setdefault(_norm_email(content), current)
        elif name == "citation_pdf_url" and not pdf_url:
            pdf_url = content
    for a in soup.select('a[href^="mailto:"]'):
        mail = _norm_email(urllib.parse.unquote(a["href"][7:].split("?")[0]))
        if EMAIL_RE.fullmatch(mail):
            found.setdefault(mail, "")
    return [(e, h) for e, h in found.items() if _is_author_email(e)], pdf_url


def find_doi(text: str) -> str:
    for m in DOI_RE.finditer(text):
        return normalize_doi(m.group(0))
    return ""


# --------------------------------------------------------------------------- #
# 4) E-postayı yazara bağlama
# --------------------------------------------------------------------------- #

def assign_owner(email: str, authors: list[dict], hint: str = "") -> int | None:
    """E-postanın kime ait olduğunu bulur; emin değilse None.

    Önce metindeki ad ipucu (ör. "a@x.org (A. Smith)", JATS yazar etiketi), sonra e-postanın
    kullanıcı adı: soyadının (ya da bileşik soyadının bir parçasının) veya adın geçmesi.
    """
    if hint:
        if "," in hint:  # "Soyadı, Ad"
            sur, given = (p.strip() for p in hint.split(",", 1))
            hint = f"{given} {sur}"
        idx, _ = match_author(hint, authors)
        if idx is not None:
            return idx
    local = re.sub(r"[^a-z]", "", _fold(email.split("@", 1)[0]))
    if len(local) < 3:
        return None
    scores = []
    for i, a in enumerate(authors):
        score = 0
        sur_tokens = [t for t in _tokens(a["surname"]) if len(t) >= 3]
        full_sur = _compact(a["surname"])
        if len(full_sur) >= 3 and full_sur in local:
            score = 3
        elif any(t in local for t in sur_tokens if len(t) >= 4):
            score = 2
        given = [t for t in _tokens(a["given"]) if len(t) >= 3]
        if given and given[0] in local:
            score = max(score, 1) + (1 if score else 0)
        if score == 0 and sur_tokens:  # "jsmith", "smithj": baş harf + kısa soyadı
            first = _first_initial(a["initials"]) or _first_initial(a["given"])
            s = sur_tokens[0]
            if first and (local.startswith(first + s) or local.startswith(s + first)):
                score = 2
        scores.append(score)
    best = max(scores, default=0)
    if best and scores.count(best) == 1:
        return scores.index(best)
    return None


# --------------------------------------------------------------------------- #
# Makale başına işlem
# --------------------------------------------------------------------------- #

RETRYABLE = ("PDF okunamadı", "bağlantı hatası", "zaman aşımı", "sunucu hatası", "hız sınırı (429)")


def reason_kind(note: str) -> str:
    """Engellenme ayrıntısını kısa bir nedene indirger (arayüzdeki özet için)."""
    note = note or ""
    for needle, label in (("denenmedi", "site çoğunlukla engelliyor (denenmedi)"),
                          ("robots", "robots.txt izin vermiyor"), ("bot", "bot doğrulaması"),
                          ("HTTP 403", "erişim reddedildi (403)"), ("HTTP 429", "hız sınırı (429)"),
                          ("zaman aşımı", "zaman aşımı"), ("bağlantı hatası", "bağlantı hatası"),
                          ("HTTP 404", "bulunamadı (404)"), ("HTTP 5", "sunucu hatası"),
                          ("bağlantısı yok", "tam metin bağlantısı yok"), ("okunamadı", "PDF okunamadı")):
        if needle in note:
            return label
    return "diğer"


def browser_link(doi: str, info: dict | None) -> str:
    if info and info.get("pdf_urls"):
        return info["pdf_urls"][0]
    return f"https://doi.org/{doi}" if doi else ""


def usable_cached(hits: dict[str, dict], oa: dict[str, dict]) -> dict[str, dict]:
    """Önbellekten gelen sonuçlardan hâlâ geçerli olanlar.

    30 günlük "engellendi" kaydı, makale için artık ağ isteği gerektirmeyen bir adres kaynağı (PMC ya da Springer
    XML'inde e-posta) varsa atılır: makale yeniden işlenir, ST_OK olur ve önbellekteki kayıt güncellenir. Yoksa
    örn. sonradan eklenen SPRINGER_API_KEY'in bulduğu adresler eski engel kaydı yüzünden hiç kullanılmazdı."""
    def stale(doi, res):
        info = oa.get(doi) or {}
        return res.get("status") == ST_BLOCKED and bool(info.get("pmc_emails") or info.get("springer_emails"))
    return {d: r for d, r in hits.items() if not stale(d, r)}


def needs_reading(info: dict | None) -> bool:
    """İşlenecek makale: açık erişimli ya da (kapalı olsa da) PubMed üstverisinde yazar e-postası olan.
    Kapalı makalede hiçbir şey indirilmez; process_paper yalnız üstverideki adresleri döndürür."""
    return bool(info) and bool(info.get("is_oa") or info.get("pubmed_emails"))


def process_paper(doi: str, info: dict | None, fetcher) -> dict:
    """Bir makalenin tam metnini dener. Dönüş: status, source, emails [(e-posta, ipucu)], note, link."""
    result = {"doi": doi, "status": "", "source": "", "emails": [], "note": "", "link": browser_link(doi, info)}
    if not doi:
        result["status"] = ST_NO_DOI
        return result
    if info is None:
        result["status"] = ST_UNKNOWN
        return result
    if not info["is_oa"]:
        if info.get("pubmed_emails"):  # kapalı makale: yalnız PubMed kayıt üstverisi (indirme yok)
            result.update(status=ST_OK, source=SOURCE_PUBMED, emails=[tuple(x) for x in info["pubmed_emails"]])
        else:
            result["status"] = ST_CLOSED
        return result

    notes = []
    if info.get("pmc_emails"):
        result.update(status=ST_OK, source=SOURCE_PMC, emails=[tuple(x) for x in info["pmc_emails"]])
        return result
    if info.get("springer_emails"):
        result.update(status=ST_OK, source=SOURCE_SPRINGER, emails=[tuple(x) for x in info["springer_emails"]])
        return result

    def open_url(u):
        return u and not any(h in urllib.parse.urlsplit(u).netloc.lower() for h in _NCBI_HOSTS)

    def order(u):  # önce açık arşiv, en son sürekli engelleyen yayıncı; uzun bekleten site en sona
        slow = getattr(fetcher, "slow_host", None)
        return (bool(slow and slow(urllib.parse.urlsplit(u).netloc.lower())), url_rank(u))

    # sıralama kararlı: _oa_info'nun sırası (OpenAlex kaynak türü) aynı sıra içinde korunur; eski önbellek
    # kayıtları da böylece yeni sıraya girer
    pdf_urls = sorted((u for u in (info.get("pdf_urls") or []) if open_url(u)), key=order)[:MAX_PDF_CANDIDATES]
    if not pdf_urls and open_url(info.get("landing")):
        page = fetcher.get(info["landing"], "html")
        if page.ok:
            emails, pdf_url = parse_landing_page(page.data)
            if emails:
                result.update(status=ST_OK, source="Dergi sayfası", emails=emails)
                return result
            if pdf_url:
                pdf_urls.append(urllib.parse.urljoin(info["landing"], pdf_url))
        else:
            notes.append(f"sayfa: {page.reason}")

    for url in pdf_urls:
        got = fetcher.get(url, "pdf")
        if got.ok:
            try:
                emails = emails_from_text(pdf_text(got.data))
            except Exception as exc:  # noqa: BLE001 - bozuk PDF
                notes.append(f"PDF okunamadı ({type(exc).__name__}: {str(exc)[:80]})")
                continue
            result.update(status=ST_OK, source="PDF", emails=emails)
            return result
        notes.append(f"PDF: {got.reason}")

    if "pmc_emails" in info:  # PMC'den okundu ama e-posta yok; başka kaynak da yoksa sonuç budur
        result.update(status=ST_OK, source=SOURCE_PMC, emails=[])
        return result
    if info.get("springer_emails") == []:  # Springer XML'i okundu, e-posta yok
        result.update(status=ST_OK, source=SOURCE_SPRINGER, emails=[])
        return result
    result["status"] = ST_BLOCKED
    result["note"] = "; ".join(notes) or "tam metin bağlantısı yok"
    return result


def read_uploaded_pdf(data: bytes) -> tuple[str, list[tuple[str, str]], str]:
    """Kullanıcının yüklediği PDF: (DOI, e-postalar, ilk sayfa metni)."""
    text = pdf_text(data)
    first = pdf_text(data, pages=(0,))
    return find_doi(first) or find_doi(text), emails_from_text(text), first


def match_title(first_page: str, titles: dict[str, str]) -> str:
    """DOI bulunamayan PDF'i başlıkla eşler: {doi: başlık} içinden ilk sayfada geçen."""
    page = re.sub(r"[^a-z0-9]", "", _fold(first_page))
    hits = [d for d, t in titles.items()
            if len(key := re.sub(r"[^a-z0-9]", "", _fold(t))[:80]) >= 25 and key in page]
    return hits[0] if len(hits) == 1 else ""


# --------------------------------------------------------------------------- #
# Satırlara çevirme
# --------------------------------------------------------------------------- #

_ID_IN_NAMES = re.compile(r"\((\d+)\)\s*(?:;|$)")


def author_ids(papers: pd.DataFrame) -> set[str]:
    """CSV'lerdeki tüm Scopus yazar kimlikleri."""
    if "Author full names" not in papers.columns:
        return set()
    return {i for ids in papers["Author full names"].fillna("").astype(str).str.findall(_ID_IN_NAMES) for i in ids}


def previous_author_contacts(papers: pd.DataFrame, emails_by_id: dict, known: pd.DataFrame) -> pd.DataFrame:
    """E-postası bilinen yazar kimliklerinden kişi satırları.

    emails_by_id: kimlik -> e-posta (FulltextCache.get_author_emails çıktısı; Eşleşme = MATCH_PREVIOUS,
    Kaynak = SOURCE_PREVIOUS) ya da kimlik -> (e-posta, Eşleşme, Kaynak) (author_enrich: ORCID, yazarın diğer
    yayınları). Kimlik bir makalenin yazar listesinde geçiyorsa o makale için satır üretilir; `known`'da o makale
    için zaten olan adres eklenmez. Ülke ve kurum, tam metin satırlarındaki gibi yazarın bu makaledeki kurumundan.
    """
    columns = list(known.columns) + (["Kaynak"] if "Kaynak" not in known.columns else [])
    if not emails_by_id or "DOI" not in papers.columns or "Author full names" not in papers.columns:
        return pd.DataFrame(columns=columns)
    ids = papers["Author full names"].fillna("").astype(str).str.findall(_ID_IN_NAMES)
    rows = papers.loc[ids.map(lambda xs: any(x in emails_by_id for x in xs))]
    seen: dict[str, set] = {}
    if len(known):
        for doi, email in zip(known["DOI"].map(normalize_doi), known["E-posta"].astype(str).str.lower()):
            seen.setdefault(doi, set()).add(email)
    records = []
    for row in rows.to_dict("records"):
        doi = normalize_doi(row.get("DOI"))
        for a in parse_authors(row):
            value = emails_by_id.get(a["author_id"])
            email, match, source = value if isinstance(value, tuple) else (value, MATCH_PREVIOUS, SOURCE_PREVIOUS)
            if not email or email in seen.get(doi, set()):
                continue
            seen.setdefault(doi, set()).add(email)
            given, surname = a["given"] or a["initials"], a["surname"]
            records.append({
                "Yazar Adı": " ".join(p for p in (given, surname) if p),
                "Ad": given,
                "Soyad": surname,
                "E-posta": email,
                "Ülke": canonical_country(a["country"]) or country_from_email(email) or a["country"],
                "Kurum": a["affiliation"],
                "Scopus Yazar ID": a["author_id"],
                "Eşleşme": match,
                "Makale Başlığı": _clean(row.get("Title")),
                "Yıl": _year(row.get("Year")),
                "DOI": _clean(row.get("DOI")),
                "EID": _clean(row.get("EID")),
                "Kaynak": source,
            })
    return pd.DataFrame(records, columns=columns)


def fulltext_contacts(papers: pd.DataFrame, results: dict[str, dict], known: pd.DataFrame) -> pd.DataFrame:
    """Tam metinden gelen ve o makale için Scopus'ta olmayan e-postaları kişi satırlarına çevirir.

    results: {doi: process_paper sonucu}. known: extract_contacts çıktısı (Scopus e-postaları).
    """
    columns = list(known.columns) + (["Kaynak"] if "Kaynak" not in known.columns else [])
    with_mail = {d for d, r in results.items() if r.get("emails")}
    if not with_mail or "DOI" not in papers.columns:
        return pd.DataFrame(columns=columns)
    # Yalnız e-posta bulunan makaleler işlenir: büyük veride tüm makaleleri sözlüğe çevirmek
    # her sayfa yenilemesinde yüzlerce MB ve onlarca saniye tutuyordu.
    paper_doi = papers["DOI"].map(normalize_doi)
    rows = papers.loc[paper_doi.isin(with_mail)].assign(_doi=paper_doi)
    known_doi = known["DOI"].map(normalize_doi)
    mask = known_doi.isin(with_mail)
    seen = {}
    for doi, email in zip(known_doi[mask], known.loc[mask, "E-posta"].str.lower()):
        seen.setdefault(doi, set()).add(email)
    records = []
    for row in rows.to_dict("records"):
        res = results.get(row["_doi"])
        if not res or not res["emails"]:
            continue
        authors = parse_authors(row)
        for email, hint in res["emails"]:
            if email in seen.get(row["_doi"], set()):
                continue
            seen.setdefault(row["_doi"], set()).add(email)
            idx = assign_owner(email, authors, hint)
            if idx is not None:
                a = authors[idx]
                given, surname = a["given"] or a["initials"], a["surname"]
                country = canonical_country(a["country"]) or country_from_email(email) or a["country"]
                affiliation, author_id, quality = a["affiliation"], a["author_id"], MATCH_TEXT_AUTHOR
            else:
                given = surname = affiliation = author_id = ""
                country, quality = country_from_email(email), MATCH_TEXT_ONLY
            records.append({
                "Yazar Adı": " ".join(p for p in (given, surname) if p),
                "Ad": given,
                "Soyad": surname,
                "E-posta": email,
                "Ülke": country,
                "Kurum": affiliation,
                "Scopus Yazar ID": author_id,
                "Eşleşme": quality,
                "Makale Başlığı": _clean(row.get("Title")),
                "Yıl": _year(row.get("Year")),
                "DOI": _clean(row.get("DOI")),
                "EID": _clean(row.get("EID")),
                "Kaynak": res.get("source") if res.get("source") in ROW_SOURCES else SOURCE_FULLTEXT,
            })
    return pd.DataFrame(records, columns=columns)
