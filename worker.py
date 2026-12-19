"""Sunucu işçisi: kuyruktaki işleri sırayla işler ve sonucu e-postayla gönderir.

    PARTNER_JOBS_DIR=~/partner-bul/jobs python worker.py          # sürekli çalışır (bekçi başlatır)
    PARTNER_JOBS_DIR=...                python worker.py --once   # sıradakileri bitirip çıkar

Aynı anda tek işçi çalışır (kilit dosyası). Tam metin sonuçları dakikada bir diske yazılır; süreç
yeniden başlarsa iş kaldığı yerden sürer. Bir iş 3 kez yarıda kalırsa (ör. bellek) başarısız sayılır.
İş bitince (başarılı ya da değil) yüklenen CSV'ler ve sonuçlar silinir: içlerinde kişisel veri var.
Günlüğe e-posta adresi yazılmaz; yalnız iş kimliği ve sayılar.
"""
import argparse
import logging
import os
import shutil
import signal
import smtplib
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as default_policy
from pathlib import Path

import pandas as pd

PUBLIC_URL = os.environ.get("PARTNER_PUBLIC_URL", "https://ardek.selcuk.edu.tr/partner-bul")

from author_enrich import enrich_authors
from fulltext import (
    RETRYABLE, SOURCE_CORE, SOURCE_CROSS, SOURCE_FULLTEXT, SOURCE_ORCID, SOURCE_PMC, SOURCE_PREVIOUS, SOURCE_PUBMED,
    SOURCE_SCOPUS, SOURCE_SPRINGER, SOURCE_UPLOAD, ST_BLOCKED, ST_OK, PoliteFetcher, author_ids, fulltext_contacts,
    lookup_open_access, needs_reading, normalize_doi, usable_cached, previous_author_contacts, process_paper, reason_kind,
)
from sources import REAL_NET, add_metadata_emails, add_oa_layers, apply_core
from cache import cached_lookup, open_cache
from jobs import ACTIVE, jobs_dir, list_jobs, read_json, update_meta, write_json
from mailer import MailNotConfigured, MAX_ATTACHMENT, build_message, send
from report import (
    MODE_NO_TR, MODE_SELECT, author_table, build_people, eligible_dois, paper_scores, prioritize, to_excel,
)
from scopus_parser import combine_exports, extract_contacts, known_author_emails, read_scopus_csv

log = logging.getLogger("partner-bul")

WORKERS = 24              # siteler arasında paralel; aynı siteye yine tek istek ve ≥1 sn ara (PoliteFetcher)
CHECKPOINT_SECONDS = 60
MAX_ATTEMPTS = 3
POLL_SECONDS = 10
STOP_GRACE = 7  # SIGTERM'den sonra en geç bu kadar saniyede çık (partner-bul-ctl 10 sn sonra kill -9 yapar)


class Stopping(BaseException):
    """SIGTERM ile durdurma. BaseException: işi "başarısız" sayan genel `except Exception`a takılmaz."""


_stop = threading.Event()
_meta_lock = threading.Lock()  # meta.json'a ana akış ve zorunlu çıkış zamanlayıcısı aynı anda yazmasın
_stop_timer: threading.Timer | None = None
_released = False
_exit = os._exit  # testlerde değiştirilir


def _meta(job_dir: Path, **changes) -> dict:
    with _meta_lock:
        return update_meta(job_dir, **changes)


def check_stop() -> None:
    if _stop.is_set():
        raise Stopping()


def _fmt(n) -> str:
    return f"{int(n):,}".replace(",", ".")


def _read_inputs(job_dir: Path) -> tuple[pd.DataFrame, int, list[str]]:
    frames, problems = [], []
    meta = read_json(job_dir / "meta.json", {})
    names = meta.get("files", [])
    for i, path in enumerate(sorted((job_dir / "input").glob("*.csv"))):
        name = names[i] if i < len(names) else path.name
        try:
            df = read_scopus_csv(path)
        except ValueError as exc:
            problems.append(f"{name}: okunamadı ({exc})")
            continue
        if "Correspondence Address" not in df.columns:
            problems.append(f"{name}: 'Correspondence Address' sütunu yok")
            continue
        frames.append(df)
    papers, dropped = combine_exports(frames)
    return papers, dropped, problems


class StepClock:
    """Adım süreleri (sn). Yeniden başlatmalar arasında iş klasöründeki timings.json'da toplanır: yarıda kalan
    adımın harcadığı süre de sayılır. Her adımın sonu günlüğe yazılır (e-posta adresi yok)."""

    def __init__(self, job_dir: Path | None = None):
        self.path = job_dir / "timings.json" if job_dir else None
        self.job = job_dir.name if job_dir else ""
        self.done: dict[str, float] = (read_json(self.path, {}) if self.path else {}) or {}

    def add(self, name: str, seconds: float) -> None:
        self.done[name] = self.done.get(name, 0.0) + seconds
        if self.path:
            try:
                write_json(self.path, self.done)
            except OSError:
                pass
        if self.job:
            log.info("iş %s: %s adımı %d sn", self.job, name, round(seconds))

    @contextmanager
    def step(self, name: str):
        t = time.monotonic()
        try:
            yield
        finally:
            self.add(name, time.monotonic() - t)

    def text(self) -> str:
        return "; ".join(f"{k} {_duration(v)}" for k, v in self.done.items() if v >= 0.5)


def _duration(seconds: float) -> str:
    """"45 sn", "12 dk", "3 sa 4 dk"."""
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} sn"
    minutes = round(seconds / 60)
    return f"{minutes} dk" if minutes < 60 else f"{minutes // 60} sa {minutes % 60} dk"


def read_fulltexts(job_dir: Path, papers: pd.DataFrame, fetcher, lookup=lookup_open_access,
                   progress=lambda text: None, cache=None, dois=None, known_ids=None, net=None,
                   notes: list | None = None, clock: StepClock | None = None) -> tuple[dict, dict]:
    """Açık erişim sorgusu (+ net verilirse PubMed üstverisi ve Springer) + tam metin okuma; ara sonuçlar diske
    yazılır, yeniden başlayınca sürer.

    dois: sorgulanacak DOI'ler (ön süzgeçten geçenler); None ise tümü. known_ids: e-postası bilinen yazar
    kimlikleri (okuma sırası için). notes: katmanların kullanıcıya notları buraya eklenir."""
    if dois is None:
        dois = list(dict.fromkeys(d for d in papers["DOI"].map(normalize_doi) if d)) if "DOI" in papers.columns else []
    clock = clock or StepClock()
    oa = read_json(job_dir / "oa.json")
    if oa is None:
        progress(f"Açık erişim sorgusu ({_fmt(len(dois))} DOI)")
        def oa_progress(done, total, label):
            check_stop()  # OpenAlex partileri arasında: biten 2.000'lik parçalar önbellekte kalır
            pct = 100 * done // max(1, total)
            progress(f"Açık erişim sorgusu: {_fmt(done)}/{_fmt(total)} DOI (%{pct}, {label})")
        with clock.step("Açık erişim sorgusu"):
            oa = cached_lookup(dois, lookup, cache, progress=oa_progress)
        if net is not None:  # kapalı makaleler dahil PubMed üstverisi; anahtar varsa Springer XML
            sub: dict[str, float] = {}
            try:
                layer_notes = add_oa_layers(oa, net, cache, progress=oa_progress, check=check_stop, timings=sub)
            finally:
                for name, secs in sub.items():
                    clock.add(name, secs)
            if notes is not None:
                notes.extend(layer_notes)
        write_json(job_dir / "oa.json", oa)
    results = read_json(job_dir / "results.json", {})
    if cache is not None:  # daha önce (başka işte ya da başka kullanıcıda) okunmuş makaleler yeniden okunmaz
        cache.put_results(results.values())  # yarıda kalıp sürdürülen işin okudukları da saklanır
        hits = cache.get_results([d for d in dois if needs_reading(oa.get(d)) and d not in results])
        results.update(usable_cached(hits, oa))  # eski engel kaydı yeni PMC/Springer adresini gölgelemesin

    def run(todo: list[str], label: str) -> None:
        if not todo:
            return
        last = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=WORKERS)
        futures = [pool.submit(process_paper, d, oa.get(d), fetcher) for d in todo]
        pending, done = set(futures), 0
        try:
            while pending:
                finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for fut in finished:
                    res = fut.result()
                    results[res["doi"]] = res
                    if cache is not None:
                        cache.put_result(res)
                    done += 1
                if _stop.is_set():  # durdurma: bitenler kaydedilir, sıradakiler iptal, inenler beklenmez
                    write_json(job_dir / "results.json", results)
                    raise Stopping()
                if finished and (time.monotonic() - last > CHECKPOINT_SECONDS or not pending):
                    write_json(job_dir / "results.json", results)
                    progress(f"{label}: {_fmt(done)}/{_fmt(len(futures))}")
                    last = time.monotonic()
        finally:
            pool.shutdown(wait=not _stop.is_set(), cancel_futures=True)

    pending = [d for d in dois if needs_reading(oa.get(d)) and d not in results]
    with clock.step("Tam metin okuma"):
        run(prioritize(pending, oa, paper_scores(papers, normalize_doi, known_ids)), "Tam metin")
    retry = [d for d, r in results.items() if r["status"] == ST_BLOCKED and reason_kind(r["note"]) in RETRYABLE
             and not r.get("retried")]
    for d in retry:  # geçici hatalar bir kez daha denenir
        results.pop(d)
    if retry and hasattr(fetcher, "reset_give_up"):  # ilk turdaki geçici hatalar siteyi bıraktırmış olabilir
        fetcher.reset_give_up()
    with clock.step("Yeniden deneme"):
        run(retry, "Yeniden deneme")
    for d in retry:
        results[d]["retried"] = True
    write_json(job_dir / "results.json", results)
    return oa, results


BLOCKED_COLUMNS = ["E-postasız Yazar", "Neden", "Bağlantı", "Yıl", "Makale", "DOI", "Ayrıntı"]


def blocked_table(papers: pd.DataFrame, results: dict, known_ids=None, f: dict | None = None) -> pd.DataFrame:
    """Okunamayan makaleler, en çok yeni adres verebilecekler (e-postası bilinmeyen yazar sayısı) önce.

    f verilirse (tüm katmanlardan sonra, güncel known_ids ile) hedef ülkelerde e-postası bilinmeyen yazarı
    kalmamış makaleler listeden çıkarılır: elle açmaya değmez."""
    if f is not None:
        blocked = {r["doi"] for r in results.values() if r["status"] == ST_BLOCKED}
        if blocked and "DOI" in papers.columns:
            subset = papers.loc[papers["DOI"].map(normalize_doi).isin(blocked)]
            keep = set(eligible_dois(subset, f, normalize_doi, known_ids)[0])
            results = {d: r for d, r in results.items() if r["status"] != ST_BLOCKED or d in keep}
    blank = pd.Series("", index=papers.index)
    info = {normalize_doi(d): (t, y) for d, t, y in zip(
        papers.get("DOI", blank), papers.get("Title", blank).fillna(""), papers.get("Year", blank).fillna(""))}
    scores = paper_scores(papers, normalize_doi, known_ids)
    rows = [{"E-postasız Yazar": scores.get(r["doi"], 0), "Neden": reason_kind(r["note"]), "Bağlantı": r["link"],
             "Yıl": info.get(r["doi"], ("", ""))[1], "Makale": info.get(r["doi"], ("", ""))[0], "DOI": r["doi"],
             "Ayrıntı": r["note"]}
            for r in results.values() if r["status"] == ST_BLOCKED]
    table = pd.DataFrame(rows, columns=BLOCKED_COLUMNS)
    return table.sort_values("E-postasız Yazar", ascending=False, kind="stable").reset_index(drop=True)


def _filters_text(f: dict) -> str:
    if f["mode"] == MODE_SELECT:
        where = "seçilen ülkeler: " + ", ".join(f["selected"])
    elif f["mode"] == MODE_NO_TR:
        where = "tüm dünya (Türkiye hariç)"
    else:
        where = "tüm dünya"
    extra = [] if f["keep_corr_only"] else ["yazar listesinde eşleşmeyenler hariç"]
    extra.append("her e-posta tek satır" if f["one_row"] else "her makale-e-posta çifti ayrı satır")
    return where + "; " + ", ".join(extra)


# Sonuç postasındaki kaynak dökümünün sırası (Kaynak sütunu değerleri)
SOURCE_ORDER = (SOURCE_PREVIOUS, SOURCE_PUBMED, SOURCE_PMC, SOURCE_SPRINGER, SOURCE_FULLTEXT, SOURCE_CORE,
                SOURCE_UPLOAD, SOURCE_ORCID, SOURCE_CROSS)


def source_breakdown(rows: pd.DataFrame) -> str:
    """Kaynak başına Scopus'a eklenen farklı adres sayısı (bir adres ilk geldiği kaynağa yazılır)."""
    if rows is None or not len(rows) or "Kaynak" not in rows.columns:
        return ""
    rows = rows.assign(_e=rows["E-posta"].astype(str).str.lower(),
                       _o=rows["Kaynak"].map({s: i for i, s in enumerate(SOURCE_ORDER)}).fillna(len(SOURCE_ORDER)))
    first = rows.sort_values("_o", kind="stable").drop_duplicates("_e")
    counts = first["Kaynak"].value_counts()
    order = [s for s in SOURCE_ORDER if s in counts] + [s for s in counts.index if s not in SOURCE_ORDER]
    return "; ".join(f"{s}: {_fmt(counts[s])}" for s in order)


def run_job(job_dir: Path, fetcher=None, lookup=lookup_open_access, cache="env", net="auto") -> tuple[bytes, str, str]:
    """İşi yapar. Dönüş: (Excel, e-posta konusu, e-posta metni).

    net: resmî API katmanlarının ağı (PubMed üstverisi, Springer, CORE, ORCID, yazarın diğer yayınları).
    "auto": gerçek açık erişim sorgusuyla gerçek ağ; sahte `lookup` verilen testlerde katmanlar kapalı (None)."""
    net = (REAL_NET if lookup is lookup_open_access else None) if net == "auto" else net
    meta = read_json(job_dir / "meta.json")
    clock = StepClock(job_dir)
    f = dict(meta["filters"], selected=set(meta["filters"]["selected"]))
    def progress(text: str) -> None:
        check_stop()
        _meta(job_dir, progress=text)

    progress("CSV dosyaları okunuyor")
    papers, dropped, problems = _read_inputs(job_dir)
    contacts = extract_contacts(papers)
    lines = [f"Yüklenen dosya: {len(meta['files'])}", f"Makale: {_fmt(len(papers))}"
             + (f" (dosyalar arası tekrar eden {_fmt(dropped)} makale bir kez sayıldı)" if dropped else ""),
             f"Scopus yazışma adreslerinden farklı e-posta: {_fmt(contacts['E-posta'].str.lower().nunique())}"]

    blocked = authors = None
    combined = contacts
    cache = open_cache() if cache == "env" else cache
    known = known_author_emails(contacts)  # aynı CSV'lerde başka makalenin sorumlu yazarı olarak bilinenler
    previous = contacts.iloc[0:0]
    if cache is not None and len(papers):  # önceki işlerden bilinen yazarlar: ağ isteği yok
        found = cache.get_author_emails(author_ids(papers) - set(known))
        previous = previous_author_contacts(papers, found, contacts)
        known.update(found)
        if len(previous):
            combined = pd.concat([contacts.assign(Kaynak=SOURCE_SCOPUS), previous], ignore_index=True)
            lines.append("Önceki işlerden Scopus yazar kimliğiyle gelen e-posta (ağ isteği yok): "
                         f"{_fmt(previous['E-posta'].str.lower().nunique())}")
    known_ids = frozenset(known)
    extra = contacts.iloc[0:0]
    if meta["fulltext"] and len(papers):
        fetcher = fetcher or PoliteFetcher(min_interval=1.0)
        todo = None
        if meta.get("prefilter", True):
            progress("Ön süzgeç: yeni adres veremeyecek makaleler ayıklanıyor")
            todo, skipped = eligible_dois(papers, f, normalize_doi, known_ids)
            if skipped:
                lines.append(f"Ön süzgeç: {_fmt(sum(skipped.values()))} makale açık erişim sorgusuna ve tam metin "
                             "okumaya gönderilmedi (" + "; ".join(f"{k}: {_fmt(v)}" for k, v in skipped.items())
                             + ")")
        notes: list[str] = []
        oa, results = read_fulltexts(job_dir, papers, fetcher, lookup, progress, cache, todo, known_ids, net, notes,
                                     clock)
        dropped_hosts = getattr(fetcher, "given_up_hosts", dict)()
        if net is not None:  # CORE: otomatik okunamayan açık makaleler (yalnız hedef yazarı olanlar, kota için)
            blocked_now = {d for d, r in results.items() if r["status"] == ST_BLOCKED}
            if blocked_now:
                subset = papers.loc[papers["DOI"].map(normalize_doi).isin(blocked_now)]
                core_todo = eligible_dois(subset, f, normalize_doi, known_ids)[0]
                with clock.step("CORE"):
                    changed, note = apply_core(results, core_todo, net, check=check_stop, progress=lambda d, t:
                                               progress(f"CORE tam metni: {_fmt(d)}/{_fmt(t)} makale"))
                notes += [note] if note else []
                if changed:
                    if cache is not None:
                        cache.put_results(changed)
                    write_json(job_dir / "results.json", results)
            add_metadata_emails(results, oa)  # PubMed adresleri PDF/PMC sonuçlarına ve engellenenlere de
        progress("Liste hazırlanıyor")
        listed = pd.concat([contacts, previous], ignore_index=True) if len(previous) else contacts
        extra = fulltext_contacts(papers, results, listed)
        known.update(known_author_emails(extra))
        enriched = contacts.iloc[0:0]
        if net is not None and meta.get("enrich_authors", True):
            progress("Yazar odaklı arama (ORCID, yazarın diğer açık yayınları)")
            so_far = pd.concat([x for x in (listed, extra) if len(x)] or [listed], ignore_index=True)
            enriched, stats = enrich_authors(papers, f, frozenset(known), so_far, net, cache, progress, check_stop)
            for name, secs in stats.get("sure", {}).items():
                clock.add(name, secs)
            known.update({str(i): "" for i in enriched.get("Scopus Yazar ID", pd.Series(dtype=str)) if i})
            lines.append(f"Yazar odaklı arama: e-postası bilinmeyen hedef yazar {_fmt(stats['hedef'])}"
                         + (f" (son 30 günde aranıp bulunamayan {_fmt(stats['atlanan'])} yazar atlandı)"
                            if stats.get("atlanan") else "")
                         + f"; ORCID'den bulunan {_fmt(stats['orcid'])}, diğer açık yayınlarından bulunan "
                         f"{_fmt(stats['cross'])}")
            notes += [stats["not"]] if stats["not"] else []
        n_fulltext_new = extra["E-posta"].str.lower().nunique()  # yalnız tam metin katmanları (ORCID vb. hariç)
        extra = pd.concat([x for x in (extra, enriched) if len(x)] or [extra], ignore_index=True)
        combined = pd.concat([x for x in (contacts.assign(Kaynak=SOURCE_SCOPUS), previous, extra) if len(x)]
                             or [contacts.assign(Kaynak=SOURCE_SCOPUS)], ignore_index=True)
        n_blocked_all = sum(1 for r in results.values() if r["status"] == ST_BLOCKED)
        blocked = blocked_table(papers, results, frozenset(known), f)
        authors = author_table(papers, set(blocked["DOI"]), normalize_doi)
        n_oa = sum(1 for v in oa.values() if v["is_oa"])
        n_ok = sum(1 for d, r in results.items() if r["status"] == ST_OK and (oa.get(d) or {}).get("is_oa"))
        n_closed_meta = sum(1 for d, r in results.items() if r["status"] == ST_OK and not (oa.get(d) or {}).get("is_oa"))
        n_cached = sum(1 for r in results.values() if r.get("cached"))
        lines += [f"Açık erişimli makale: {_fmt(n_oa)}; tam metni okunan: {_fmt(n_ok)}; "
                  f"otomatik okunamayan: {_fmt(n_blocked_all)}"
                  + (f" (daha önce okunmuş {_fmt(n_cached)} makale önbellekten geldi)" if n_cached else "")]
        if n_closed_meta:
            lines.append(f"Kapalı erişimli makalenin PubMed üstverisinden adres alındı (makale indirilmedi): "
                         f"{_fmt(n_closed_meta)}")
        lines.append(f"Tam metinden gelen yeni e-posta: {_fmt(n_fulltext_new)}")
        if len(enriched):
            lines.append("Toplam yeni e-posta (tam metin + ORCID + yazarın diğer yayınları): "
                         f"{_fmt(extra['E-posta'].str.lower().nunique())}")
        breakdown = source_breakdown(pd.concat([x for x in (previous, extra) if len(x)] or [extra],
                                               ignore_index=True))
        if breakdown:
            lines.append("Kaynaklara göre yeni e-posta: " + breakdown)
        if n_blocked_all > len(blocked):
            lines.append(f"'Okunamayan Makaleler' sayfasına alınmayan makale: {_fmt(n_blocked_all - len(blocked))} "
                         "(hedef ülkelerdeki tüm yazarlarının adresi başka yoldan bulundu)")
        lines += notes
        if dropped_hosts:
            lines.append("Sürekli engellediği için erken bırakılan siteler (kalan makaleleri 'Okunamayan "
                         "Makaleler' sayfasında): " + ", ".join(
                             f"{h} ({t} denemede {ok} başarılı)" for h, (t, ok) in sorted(dropped_hosts.items())))

    if cache is not None:  # güvenilir eşleşmeler (CSV + tam metinde yazara bağlanan) sonraki işler için
        # (ORCID / diğer yayın satırları enrich_authors içinde yazıldı; önbellekten gelenler yeniden yazılmaz)
        try:
            cache.put_author_emails(known_author_emails(pd.concat([contacts, extra], ignore_index=True)))
        except Exception:  # noqa: BLE001 - önbellek yazılamazsa sonuç yine gider
            log.exception("yazar kimliği önbelleğe yazılamadı")
    progress("Excel hazırlanıyor")
    people = build_people(combined, f)
    data = to_excel(people, blocked, authors)
    note = ""
    if len(data) > MAX_ATTACHMENT and authors is not None and len(authors):
        data, note = to_excel(people, blocked), ("Ek çok büyük olduğu için yazar listeleri çıkarıldı; "
                                                 "Excel'le tamamlama bu dosyada çalışmaz.")
    if len(data) > MAX_ATTACHMENT and blocked is not None and len(blocked):
        data, note = to_excel(people), "Ek çok büyük olduğu için 'Okunamayan Makaleler' sayfası çıkarıldı."
    if len(data) > MAX_ATTACHMENT and "Makaleler" in people.columns:
        data, note = to_excel(people.drop(columns=["Makaleler"])), \
            "Ek çok büyük olduğu için 'Makaleler' sütunu ve 'Okunamayan Makaleler' sayfası çıkarıldı."
    lines.append(f"Listelenen kişi: {_fmt(len(people))} ({_filters_text(f)})")

    if clock.text():
        lines.append("Adım süreleri: " + clock.text())
    try:  # gönderimden bu yana geçen süre (sıra beklemesi ve sunucu yeniden başlatmaları dahil)
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(meta["created"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        elapsed = 0
    body = ["Merhaba,", "",
            f"Uluslararası Partner Bulucu'ya {meta['created'][:16].replace('T', ' ')} (UTC) tarihinde "
            f"gönderdiğiniz analiz tamamlandı (gönderimden bu yana {_duration(max(60, elapsed))}). "
            "Sonuç ekteki Excel dosyasındadır.", "",
            *[f"- {x}" for x in lines]]
    if problems:
        body += ["", "Okunamayan dosyalar:", *[f"- {p}" for p in problems]]
    if blocked is not None and len(blocked):
        body += ["", "'Okunamayan Makaleler' sayfasındaki açık erişimli makaleler yayıncının bot koruması ya da "
                     "erişim kısıtı nedeniyle otomatik okunamadı. Sayfa, en çok yeni adres verebilecek makaleler "
                     "(e-postası bilinmeyen yazar sayısı) başta olacak şekilde sıralıdır; ilk satırlarla başlamanız "
                     "yeterli.",
                 "Tamamlamak için: bağlantıları tarayıcınızda açıp PDF'leri kaydedin, sonra sitenin "
                 f"({PUBLIC_URL}) 3. sekmesindeki 'E-postayla gelen Excel'i tamamla' bölümüne bu Excel'i ve "
                 "PDF'leri yükleyin. CSV'leri yeniden yüklemeniz gerekmez; site yeni adresleri ekleyip güncel "
                 "Excel'i verir."]
    if note:
        body += ["", note]
    body += ["", "Listedeki adresler kişisel veridir: tek tek iletişim için kullanın, toplu e-posta "
                 "göndermeyin ve listeyi paylaşmayın. Yüklediğiniz dosyalar ve sonuç sunucudan silinmiştir.", "",
             "Bu ileti otomatik gönderilmiştir; yanıtlamayın."]
    subject = f"Uluslararası Partner Bulucu: sonuç hazır ({_fmt(len(people))} kişi)"
    return data, subject, "\n".join(body)


def _failure_mail(meta: dict, reason: str):
    body = ("Merhaba,\n\nUluslararası Partner Bulucu'ya gönderdiğiniz analiz tamamlanamadı.\n\n"
            f"Neden: {reason}\n\nDosyalarınız sunucudan silindi. Daha küçük parçalarla (ör. daha az dosya) "
            "yeniden deneyebilirsiniz. Sorun sürerse site yöneticisine bu iletideki iş kimliğini iletin: "
            f"{meta['id']}\n\nBu ileti otomatik gönderilmiştir; yanıtlamayın.")
    return build_message(meta["email"], "Uluslararası Partner Bulucu: analiz tamamlanamadı", body)


_current_job: Path | None = None


def _release_job_locked() -> None:
    """Süren işi "yeniden başlatılacak" yapar ve denemesini geri verir (elle durdurma yarıda kalma sayılmaz).
    _meta_lock tutulurken çağrılır; bir kez çalışır."""
    global _released
    if _released or _current_job is None or not (_current_job / "meta.json").exists():
        return
    meta = read_json(_current_job / "meta.json", {})
    update_meta(_current_job, attempts=max(0, meta.get("attempts", 1) - 1), progress="Yeniden başlatılacak")
    _released = True


def _force_exit() -> None:
    """Ana akış STOP_GRACE içinde bir denetim noktasına varamadıysa (ör. Excel üretimi): meta kilidi alınıp
    iş güvenle bırakılır ve çıkılır. Kilit ana akışın yarım yazmasını bekler, yarışma olmaz."""
    got = _meta_lock.acquire(timeout=2)
    try:
        _release_job_locked()
    finally:
        if got:
            _meta_lock.release()
    log.info("işçi durduruldu (zorunlu)")
    logging.shutdown()
    _exit(0)


def _on_sigterm(signum, frame):  # noqa: ARG001
    """Sinyal işleyicisi yalnız bayrak kaldırır, dosyaya yazmaz: iş ana akışta bir denetim noktasında güvenle
    bırakılır. Ana akış takılırsa STOP_GRACE sn sonra _force_exit devreye girer."""
    global _stop_timer
    if _stop.is_set():
        return
    _stop.set()
    _stop_timer = threading.Timer(STOP_GRACE, _force_exit)
    _stop_timer.daemon = True
    _stop_timer.start()


def process(job_dir: Path, fetcher=None, lookup=lookup_open_access, sender=send, cache="env", net="auto") -> str:
    """Bir işi baştan sona yürütür; klasörü siler. Dönüş: 'done' ya da 'failed'."""
    global _current_job, _released
    _current_job, _released = job_dir, False
    meta = read_json(job_dir / "meta.json")
    attempts = meta.get("attempts", 0) + 1
    meta = _meta(job_dir, status="running", attempts=attempts,
                 started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    try:
        if attempts > MAX_ATTEMPTS:
            raise RuntimeError("iş birkaç kez yarıda kaldı (büyük olasılıkla bellek yetmedi)")
        data, subject, body = run_job(job_dir, fetcher, lookup, cache, net)
        name = f"uluslararasi_partnerler_{meta['created'][:10]}.xlsx"
        msg = build_message(meta["email"], subject, body, (name, data))
        check_stop()  # gönderimden önce son denetim: yarım gönderim olmasın
        sent = deliver(job_dir.parent, meta["id"], msg, sender)
        outcome = "done" if sent != "held" else "held"
        log.info("iş %s tamamlandı (%d KB), posta %s", meta["id"], len(data) // 1024,
                 {"sent": "gönderildi", "held": "giden kutusunda bekliyor",
                  "too_big": "boyut sınırı yüzünden gönderilemedi (kullanıcıya bilgi verildi)"}[sent])
    except Stopping:  # elle durdurma: iş klasörü kalır, yeniden başlayınca kaldığı yerden sürer
        with _meta_lock:
            _release_job_locked()
        if _stop_timer is not None:
            _stop_timer.cancel()
        log.info("iş %s durduruldu; yeniden başlayınca sürecek", meta["id"])
        _current_job = None
        return "stopped"
    except Exception as exc:  # noqa: BLE001 - her hata kullanıcıya bildirilir
        log.error("iş %s başarısız: %s\n%s", meta["id"], exc, traceback.format_exc())
        reason = str(exc) if isinstance(exc, RuntimeError) else f"beklenmeyen hata ({type(exc).__name__})"
        deliver(job_dir.parent, meta["id"] + "-hata", _failure_mail(meta, reason), sender)
        outcome = "failed"
    shutil.rmtree(job_dir, ignore_errors=True)
    _current_job = None
    return outcome


OUTBOX = ".giden"
OUTBOX_RETRY_SECONDS = 300
OUTBOX_MAX_AGE = 7 * 86400
_last_outbox_try = 0.0


def _too_big(exc: Exception) -> bool:
    """Posta sunucusunun kalıcı boyut reddi (552; ya da boyuttan söz eden 5xx). Yeniden denemek boşunadır."""
    code = getattr(exc, "smtp_code", None)
    if not isinstance(exc, (smtplib.SMTPDataError, smtplib.SMTPSenderRefused)) or not isinstance(code, int):
        return False
    text = getattr(exc, "smtp_error", b"")
    text = (text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)).lower()
    return code == 552 or (500 <= code < 600 and any(k in text for k in ("size", "too large", "too big", "5.3.4")))


def _size_notice(msg):
    """Eki sunucuya sığmayan sonuç için kullanıcıya kısa, eksiz bilgi postası."""
    size = len(msg.as_bytes()) / 1e6
    body = ("Merhaba,\n\nUluslararası Partner Bulucu'ya gönderdiğiniz analiz tamamlandı, ancak sonuç dosyası "
            f"(e-postayla birlikte yaklaşık {size:.1f} MB) posta sunucusunun boyut sınırını aştığı için "
            "gönderilemedi ve sunucudan silindi.\n\nDaha az CSV dosyasıyla ya da kenar çubuğunda ülke seçimi "
            "yaparak analizi yeniden gönderebilirsiniz. Daha önce okunan makaleler önbellekte olduğu için yeniden "
            "gönderim çok daha kısa sürer.\n\nBu ileti otomatik gönderilmiştir; yanıtlamayın.")
    return build_message(msg["To"], "Uluslararası Partner Bulucu: sonuç dosyası gönderilemedi", body)


def deliver(root: Path, name: str, msg, sender=send, notify: bool = True) -> str:
    """Postayı gönderir. Dönüş: "sent"; "held" (geçici sorun, giden kutusuna yazıldı ki sonuç kaybolmasın);
    "too_big" (kalıcı boyut reddi: saklanmaz; notify ise kullanıcıya eksiz bilgi postası denenir).

    Bilgi postası notify=False ile gönderilir: o da 552 alırsa (ör. alıcının kutusu dolu) yeniden bilgi
    postası denenmez, yoksa sonsuz özyineleme olurdu."""
    try:
        sender(msg)
        return "sent"
    except Exception as exc:  # noqa: BLE001
        if _too_big(exc):
            log.error("posta %s boyut sınırı yüzünden reddedildi (%s)%s", name, getattr(exc, "smtp_code", "?"),
                      "; kullanıcıya bilgi gönderiliyor" if notify else "; bilgi postası da gönderilemedi")
            if notify:
                deliver(root, name + "-boyut", _size_notice(msg), sender, notify=False)
            return "too_big"
        box = root / OUTBOX
        box.mkdir(mode=0o700, exist_ok=True)
        path = box / f"{name}.eml"
        path.write_bytes(msg.as_bytes())
        os.chmod(path, 0o600)
        why = "SMTP hesabı tanımlı değil" if isinstance(exc, MailNotConfigured) else f"{type(exc).__name__}: {exc}"
        log.warning("posta %s gönderilemedi (%s); giden kutusunda bekliyor", name, why)
        return "held"


def flush_outbox(root: Path, sender=send, force: bool = False) -> int:
    """Bekleyen postaları yeniden dener (5 dakikada bir). 7 günü aşanı siler. Gönderilen sayısını döndürür."""
    global _last_outbox_try
    box = root / OUTBOX
    if not box.is_dir() or (not force and time.time() - _last_outbox_try < OUTBOX_RETRY_SECONDS):
        return 0
    _last_outbox_try = time.time()
    sent = 0
    for path in sorted(box.glob("*.eml")):
        if time.time() - path.stat().st_mtime > OUTBOX_MAX_AGE:
            path.unlink()
            log.error("posta %s 7 gündür gönderilemedi; silindi", path.stem)
            continue
        msg = BytesParser(policy=default_policy).parsebytes(path.read_bytes())
        try:
            sender(msg)
        except Exception as exc:  # noqa: BLE001
            if _too_big(exc):  # kalıcı: 7 gün boyunca denemek yerine bırak ve kullanıcıya bildir
                path.unlink()
                log.error("bekleyen posta %s boyut sınırı yüzünden reddedildi; silindi, kullanıcıya bilgi "
                          "gönderiliyor", path.stem)
                deliver(root, path.stem + "-boyut", _size_notice(msg), sender, notify=False)
                continue
            log.warning("posta %s hâlâ gönderilemiyor: %s", path.stem, type(exc).__name__)
            break  # sunucu yoksa ötekileri de deneme
        path.unlink()
        sent += 1
        log.info("bekleyen posta %s gönderildi", path.stem)
    return sent


def _clean_staging(root: Path, max_age: float = 86400) -> None:
    for d in root.glob(".yeni-*"):
        if time.time() - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="sıradaki işleri bitirince çık")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", stream=sys.stdout)
    # Bozuk başlık gönderen yayıncılar için urllib3'ün yığın dökümlü uyarıları (istek yine sürer) günlüğü doldurmasın
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    root = jobs_dir()
    if root is None:
        print("PARTNER_JOBS_DIR tanımlı değil", file=sys.stderr)
        return 2
    root.mkdir(parents=True, exist_ok=True)

    import fcntl  # yalnız Linux sunucuda; testler process()'i doğrudan çağırır
    lock = open(root / ".worker.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # başka işçi çalışıyor
    signal.signal(signal.SIGTERM, _on_sigterm)
    log.info("işçi başladı")
    while True:
        _clean_staging(root)
        flush_outbox(root)
        active = [m for m in list_jobs(root) if m["status"] in ACTIVE]
        if _stop.is_set():
            break
        if not active:
            if args.once:
                return 0
            _stop.wait(POLL_SECONDS)
            continue
        job = sorted(active, key=lambda m: (m["status"] != "running", m["created"]))[0]  # yarım kalan önce
        if process(root / job["id"]) == "stopped":
            break
    if _stop_timer is not None:
        _stop_timer.cancel()
    log.info("işçi durduruldu")
    logging.shutdown()
    _exit(0)  # indirmesi süren iş parçacıkları beklenmez (en çok 45 sn sürebilirdi)


if __name__ == "__main__":
    sys.exit(main())
