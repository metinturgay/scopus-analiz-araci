"""Sunucu modu testleri (jobs.py, mailer.py, worker.py): uydurma veriler, ağ ve gerçek posta yok.
Çalıştırma: python tests/test_server.py"""
import io
import os
import shutil
import smtplib
import sys
import tempfile
import threading
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["PARTNER_SMTP_CONFIG"] = os.path.join(tempfile.gettempdir(), "partner-test-yok", "smtp.conf")

import worker  # noqa: E402
from fulltext import Fetched  # noqa: E402
from jobs import MAX_PER_RECIPIENT, create_job, list_jobs, queue_position, read_json, valid_recipient, write_json  # noqa: E402
from mailer import MailNotConfigured, build_message, load_config  # noqa: E402

CSV = pd.DataFrame([{
    "Authors": "García-López, F.J.; Smith, J.",
    "Author full names": "García-López, Francisco Javier (1); Smith, John (2)",
    "Authors with affiliations": ("García-López, Francisco Javier, Universidad de Almería, Almería, Spain; "
                                  "Smith, John, University of Leeds, Leeds, United Kingdom"),
    "Correspondence Address": "J. Smith; University of Leeds, Leeds, United Kingdom; email: j.smith@leeds.ac.uk",
    "Title": "Irrigation and food security", "Year": "2024", "DOI": "10.1000/abc.1", "EID": "2-s2.0-1",
}, {
    "Authors": "Kaya, A.", "Author full names": "Kaya, Ayşe (3)",
    "Authors with affiliations": "Kaya, Ayşe, Selçuk Üniversitesi, Konya, Turkey",
    "Correspondence Address": "A. Kaya; Selçuk Üniversitesi, Konya, Turkey; email: akaya@selcuk.edu.tr",
    "Title": "Closed paper", "Year": "2023", "DOI": "10.1000/abc.2", "EID": "2-s2.0-2",
}, {
    "Authors": "Lee, K.; Park, J.", "Author full names": "Lee, Kim (4); Park, Jin (5)",  # Park'ın e-postası yok
    "Authors with affiliations": ("Lee, Kim, Seoul National University, Seoul, South Korea; "
                                  "Park, Jin, Seoul National University, Seoul, South Korea"),
    "Correspondence Address": "K. Lee; Seoul National University, Seoul, South Korea; email: klee@snu.ac.kr",
    "Title": "Blocked paper", "Year": "2022", "DOI": "10.1000/abc.3", "EID": "2-s2.0-3",
}]).to_csv(index=False).encode("utf-8")

FILTERS = {"mode": "Tüm dünya", "selected": set(), "one_row": True, "keep_corr_only": True}
OA = {
    "10.1000/abc.1": {"is_oa": True, "pdf_urls": ["https://pub.example/1.pdf"], "landing": "", "pmcid": "PMC1",
                      "pmc_emails": [["fjgarcia@ual.es", "García-López, Francisco Javier"]]},
    "10.1000/abc.2": {"is_oa": False, "pdf_urls": [], "landing": "", "pmcid": ""},
    "10.1000/abc.3": {"is_oa": True, "pdf_urls": ["https://pub.example/3.pdf"], "landing": "", "pmcid": ""},
}
XML = (b"<article><contrib contrib-type='author'><name><surname>Garc\xc3\xada-L\xc3\xb3pez</surname>"
       b"<given-names>Francisco Javier</given-names></name><email>fjgarcia@ual.es</email></contrib></article>")


class FakeFetcher:
    def __init__(self):
        self.calls = []

    def get(self, url, kind):
        self.calls.append(url)
        if "PMC1" in url:
            return Fetched(True, XML)
        return Fetched(False, reason="bot doğrulaması")


class Outbox(list):
    def __call__(self, msg):
        self.append(msg)


def _new_root() -> Path:
    return Path(tempfile.mkdtemp(prefix="partner-test-"))


def _job(root, email="ad.soyad@selcuk.edu.tr", fulltext=True, filters=FILTERS):
    return create_job(root, [("scopus.csv", io.BytesIO(CSV))], email, filters, fulltext)


def test_recipient_is_limited_to_institution():
    assert valid_recipient("ad.soyad@selcuk.edu.tr")
    assert valid_recipient("ogr@ogr.selcuk.edu.tr")
    assert not valid_recipient("biri@gmail.com")
    assert not valid_recipient("x@selcuk.edu.tr.evil.com")
    assert not valid_recipient("selcuk.edu.tr")


def test_create_job_writes_files_and_limits_per_recipient():
    root = _new_root()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        assert (job_dir / "input" / "01.csv").read_bytes() == CSV
        assert read_json(job_dir / "meta.json")["status"] == "queued"
        assert queue_position(root, meta["id"]) == 1
        for _ in range(MAX_PER_RECIPIENT - 1):
            _job(root)
        try:
            _job(root)
            raise AssertionError("sınır uygulanmadı")
        except ValueError:
            pass
        try:
            _job(root, email="biri@gmail.com")
            raise AssertionError("kurum dışı adres kabul edildi")
        except ValueError:
            pass
        assert not list(root.glob(".yeni-*"))  # yarım klasör kalmadı
    finally:
        shutil.rmtree(root)


def test_process_sends_excel_with_fulltext_and_cleans_up():
    root = _new_root()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        outbox, fetcher = Outbox(), FakeFetcher()
        assert worker.process(job_dir, fetcher=fetcher, lookup=lambda dois, **k: OA, sender=outbox) == "done"
        assert not job_dir.exists()                                  # CSV ve sonuçlar silindi
        assert not any("abc.2" in u for u in fetcher.calls)           # abonelikli makale indirilmedi
        (msg,) = outbox
        assert msg["To"] == "ad.soyad@selcuk.edu.tr" and "4 kişi" in msg["Subject"]
        body = msg.get_body(("plain",)).get_content()
        assert "Tam metinden gelen yeni e-posta: 1" in body and "otomatik okunamayan: 1" in body
        (att,) = list(msg.iter_attachments())
        sheets = pd.read_excel(io.BytesIO(att.get_content()), sheet_name=None)
        assert set(sheets) == {"Kişiler", "Ülke Özeti", "Okunamayan Makaleler", "_yazarlar"}
        people = sheets["Kişiler"].set_index("E-posta")
        assert people.loc["fjgarcia@ual.es", "Kaynak"] == "PubMed Central XML"   # kaynak katmanı ayrı görünür
        assert people.loc["fjgarcia@ual.es", "Ülke"] == "Spain"
        assert sheets["Okunamayan Makaleler"]["DOI"].tolist() == ["10.1000/abc.3"]
    finally:
        shutil.rmtree(root)


def test_filters_and_scopus_only_job():
    root = _new_root()
    try:
        f = dict(FILTERS, mode="Tüm dünya (Türkiye hariç)")
        meta = _job(root, fulltext=False, filters=f)
        outbox, fetcher = Outbox(), FakeFetcher()
        worker.process(root / meta["id"], fetcher=fetcher, lookup=lambda dois, **k: OA, sender=outbox)
        assert fetcher.calls == []                                    # tam metin istenmedi
        sheets = pd.read_excel(io.BytesIO(next(outbox[0].iter_attachments()).get_content()), sheet_name=None)
        emails = set(sheets["Kişiler"]["E-posta"])
        assert emails == {"j.smith@leeds.ac.uk", "klee@snu.ac.kr"}   # .tr adresi çıkarıldı
        assert "Okunamayan Makaleler" not in sheets
    finally:
        shutil.rmtree(root)


def test_resume_skips_already_read_articles():
    root = _new_root()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        write_json(job_dir / "oa.json", OA)
        write_json(job_dir / "results.json", {"10.1000/abc.1": {
            "doi": "10.1000/abc.1", "status": "Okundu", "source": "PDF", "emails": [["fjgarcia@ual.es", ""]],
            "note": "", "link": "https://pub.example/1.pdf"}})
        outbox, fetcher = Outbox(), FakeFetcher()
        worker.process(job_dir, fetcher=fetcher, lookup=lambda dois: 1 / 0, sender=outbox)  # OA yeniden sorulmaz
        assert not any("PMC1" in u or "1.pdf" in u for u in fetcher.calls)
        assert "Tam metinden gelen yeni e-posta: 1" in outbox[0].get_body(("plain",)).get_content()
    finally:
        shutil.rmtree(root)


def test_failure_is_reported_and_cleaned_up():
    root = _new_root()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        meta_file = job_dir / "meta.json"
        write_json(meta_file, dict(read_json(meta_file), attempts=worker.MAX_ATTEMPTS))  # önceki 3 deneme yarıda
        outbox = Outbox()
        assert worker.process(job_dir, fetcher=FakeFetcher(), lookup=lambda d: OA, sender=outbox) == "failed"
        assert not job_dir.exists() and list_jobs(root) == []
        (msg,) = outbox
        assert "tamamlanamadı" in msg["Subject"] and "bellek" in msg.get_content() and not list(msg.iter_attachments())
    finally:
        shutil.rmtree(root)


def test_productive_papers_first():
    from report import paper_scores, prioritize
    papers = pd.DataFrame({"DOI": ["10.1/few", "10.1/many", "10.1/pmc", "10.1/mid"],
                           "Authors": ["A, B.", "A; B; C; D; E; F; G; H", "A; B", "A; B; C; D"],
                           "Correspondence Address": ["x; email: a@b.org", "", "", "email: c@d.org"]})
    scores = paper_scores(papers, lambda d: d)
    assert scores == {"10.1/few": 0, "10.1/many": 8, "10.1/pmc": 2, "10.1/mid": 3}
    oa = {d: {"pdf_urls": [f"https://h{i}.example/x.pdf"], "landing": ""} for i, d in enumerate(scores)}
    oa["10.1/pmc"]["pmc_emails"] = [["x@y.org", ""]]
    assert prioritize(list(scores), oa, scores) == ["10.1/pmc", "10.1/many", "10.1/mid", "10.1/few"]


def test_message_headers():
    msg = build_message("ad.soyad@selcuk.edu.tr", "Konu", "Metin", ("a.xlsx", b"PK"))
    assert msg["From"].endswith("<noreply@ardek.selcuk.edu.tr>") and msg["Auto-Submitted"] == "auto-generated"
    assert next(msg.iter_attachments()).get_filename() == "a.xlsx"


def test_unsent_result_waits_in_outbox_and_is_retried():
    root = _new_root()
    try:
        meta = _job(root, fulltext=False)

        def broken(msg):
            raise MailNotConfigured("yok")

        assert worker.process(root / meta["id"], lookup=lambda dois, **k: OA, sender=broken) == "held"
        assert not (root / meta["id"]).exists()                     # girdi CSV'leri yine silindi
        (held,) = (root / worker.OUTBOX).glob("*.eml")              # sonuç kaybolmadı
        assert worker.flush_outbox(root, sender=broken, force=True) == 0 and held.exists()
        outbox = Outbox()
        assert worker.flush_outbox(root, sender=outbox) == 0         # 5 dakika dolmadan yeniden denenmez
        assert worker.flush_outbox(root, sender=outbox, force=True) == 1 and not held.exists()
        (msg,) = outbox
        assert msg["To"] == "ad.soyad@selcuk.edu.tr" and next(msg.iter_attachments()).get_filename().endswith(".xlsx")
    finally:
        shutil.rmtree(root)


def test_smtp_config_is_parsed_and_protected():
    root = _new_root()
    try:
        path = root / "smtp.conf"
        path.write_text("# yorum\nhost = posta.example.edu\nuser = hesap@example.edu\npassword = p=q\n", encoding="utf-8")
        conf = load_config(path)
        assert conf == {"host": "posta.example.edu", "user": "hesap@example.edu", "password": "p=q",
                        "port": 587, "from": "hesap@example.edu"}
        path.write_text("host = posta.example.edu\n", encoding="utf-8")
        try:
            load_config(path)
            raise AssertionError("eksik alan kabul edildi")
        except MailNotConfigured as exc:
            assert "user" in str(exc) and "password" in str(exc)
        try:
            load_config(root / "yok.conf")
            raise AssertionError("olmayan dosya kabul edildi")
        except MailNotConfigured:
            pass
    finally:
        shutil.rmtree(root)


def test_retry_round_resets_give_up_counters():
    """İşçinin yeniden deneme turu, ilk turda geçici hatayla bırakılan siteleri yeniden dener."""
    class FlakyFetcher(FakeFetcher):
        resets = 0

        def get(self, url, kind):
            self.calls.append(url)
            if "PMC1" in url:
                return Fetched(True, XML)
            return Fetched(False, reason="zaman aşımı")

        def reset_give_up(self):
            self.resets += 1

    root = _new_root()
    try:
        meta = _job(root)
        fetcher = FlakyFetcher()
        assert worker.process(root / meta["id"], fetcher=fetcher, lookup=lambda dois, **k: OA,
                              sender=Outbox(), cache=None) == "done"
        assert fetcher.resets == 1
        assert fetcher.calls.count("https://pub.example/3.pdf") == 2      # ilk tur + yeniden deneme
    finally:
        shutil.rmtree(root)


class _ExitRecorder:
    """worker._exit yerine: testi öldürmeden çağrıldığını kaydeder."""
    def __init__(self):
        self.codes = []

    def __call__(self, code):
        self.codes.append(code)


def _stop_test(lookup, fetcher):
    root = _new_root()
    real_exit, worker._exit = worker._exit, _ExitRecorder()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        outbox = Outbox()
        outcome = worker.process(job_dir, fetcher=fetcher, lookup=lookup, sender=outbox, cache=None)
        after = read_json(job_dir / "meta.json") if job_dir.exists() else None
        after = after and dict(after, _sent_before=len(outbox), _oa_written=(job_dir / "oa.json").exists())
        timer = worker._stop_timer
        worker._stop.clear()
        again = worker.process(job_dir, fetcher=FakeFetcher(), lookup=lambda dois, **k: OA, sender=outbox, cache=None)
        return outcome, after, outbox, again, timer, worker._exit.codes
    finally:
        worker._stop.clear()
        worker._exit = real_exit
        shutil.rmtree(root)


def test_sigterm_during_fulltext_stops_safely_and_resumes():
    class SignalOnFirstPdf(FakeFetcher):
        def get(self, url, kind):
            if not self.calls:
                worker._on_sigterm(None, None)          # işleyici yalnız bayrak kaldırır
            return super().get(url, kind)

    outcome, after, outbox, again, timer, exits = _stop_test(lambda dois, **k: OA, SignalOnFirstPdf())
    assert outcome == "stopped" and after is not None and after["_sent_before"] == 0  # klasör duruyor, posta yok
    assert after["attempts"] == 0 and after["progress"] == "Yeniden başlatılacak"  # yarıda kalma sayılmadı
    assert timer is not None and not timer.is_alive() and exits == []  # zorunlu çıkış iptal edildi
    assert again == "done" and len(outbox) == 1                        # yeniden başlayınca bitti, tek posta


def test_sigterm_during_open_access_query_stops_before_writing_oa():
    def lookup(dois, progress=None, **kw):
        worker._on_sigterm(None, None)
        progress(1, 3, "OpenAlex")                     # denetim noktası: burada durur
        return OA

    outcome, after, outbox, again, _, _ = _stop_test(lookup, FakeFetcher())
    assert outcome == "stopped" and after["attempts"] == 0
    assert after["_sent_before"] == 0 and not after["_oa_written"]    # posta gitmedi, yarım sorgu yazılmadı
    assert again == "done" and len(outbox) == 1


def test_forced_exit_waits_for_meta_lock_and_releases_job():
    root = _new_root()
    real_exit, worker._exit = worker._exit, _ExitRecorder()
    try:
        meta = _job(root)
        job_dir = root / meta["id"]
        write_json(job_dir / "meta.json", dict(read_json(job_dir / "meta.json"), attempts=2, status="running"))
        worker._current_job, worker._released = job_dir, False
        order = []

        def writer():                                   # ana akış meta.json'a yazarken zamanlayıcı gelir
            with worker._meta_lock:
                time.sleep(0.3)
                order.append("ana akış yazdı")
        th = threading.Thread(target=writer)
        th.start()
        time.sleep(0.05)
        worker._force_exit()
        order.append("zorunlu çıkış")
        th.join()
        assert order == ["ana akış yazdı", "zorunlu çıkış"] and worker._exit.codes == [0]
        after = read_json(job_dir / "meta.json")
        assert after["attempts"] == 1 and after["progress"] == "Yeniden başlatılacak"
        worker._force_exit()                            # ikinci kez denemeyi yeniden düşürmez
        assert read_json(job_dir / "meta.json")["attempts"] == 1
    finally:
        worker._current_job, worker._exit = None, real_exit
        shutil.rmtree(root)


class _SizeLimitedServer(Outbox):
    """Ekli postayı 552 ile reddeden, eksiz postayı kabul eden posta sunucusu."""
    def __call__(self, msg):
        if any(True for _ in msg.iter_attachments()):
            raise smtplib.SMTPDataError(552, b"5.3.4 Message size exceeds fixed maximum message size")
        self.append(msg)


def test_size_rejection_is_not_retried_and_user_is_told():
    root = _new_root()
    try:
        meta = _job(root)
        server = _SizeLimitedServer()
        assert worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lambda dois, **k: OA,
                              sender=server, cache=None) == "done"
        (notice,) = server
        assert notice["To"] == "ad.soyad@selcuk.edu.tr" and "gönderilemedi" in notice["Subject"]
        assert not list(notice.iter_attachments())
        assert "boyut sınırını" in notice.get_body(("plain",)).get_content()
        assert not list((root / worker.OUTBOX).glob("*.eml"))          # 7 gün denenmek üzere saklanmadı
    finally:
        shutil.rmtree(root)


def test_outbox_drops_size_rejected_mail_and_notifies():
    root = _new_root()
    try:
        meta = _job(root)
        held_msg = build_message("ad.soyad@selcuk.edu.tr", "sonuç", "metin", ("a.xlsx", b"x" * 100))
        assert worker.deliver(root, meta["id"], held_msg, sender=lambda m: (_ for _ in ()).throw(OSError())) == "held"
        server = _SizeLimitedServer()
        assert worker.flush_outbox(root, sender=server, force=True) == 0
        assert not list((root / worker.OUTBOX).glob("*.eml")) and len(server) == 1
        assert "gönderilemedi" in server[0]["Subject"]
    finally:
        shutil.rmtree(root)


def test_only_size_errors_count_as_permanent():
    assert worker._too_big(smtplib.SMTPDataError(552, b"Requested mail action aborted"))
    assert worker._too_big(smtplib.SMTPSenderRefused(552, b"message size exceeds", "x@selcuk.edu.tr"))
    assert worker._too_big(smtplib.SMTPDataError(554, b"5.3.4 Message too big for system"))
    assert not worker._too_big(smtplib.SMTPDataError(451, b"try again later"))
    assert not worker._too_big(smtplib.SMTPDataError(554, b"transaction failed"))
    assert not worker._too_big(OSError("bağlantı yok"))


def test_size_notice_rejected_too_does_not_recurse():
    """Alıcının kutusu doluysa eksiz bilgi postası da 552 alır: tek deneme, özyineleme yok, saklama yok."""
    root = _new_root()
    try:
        tries = []

        def full_mailbox(msg):
            tries.append(msg["Subject"])
            raise smtplib.SMTPDataError(552, b"5.2.2 Mailbox full")

        msg = build_message("ad.soyad@selcuk.edu.tr", "sonuç", "metin", ("a.xlsx", b"x" * 100))
        assert worker.deliver(root, "is-1", msg, sender=full_mailbox) == "too_big"
        assert tries == ["sonuç", "Uluslararası Partner Bulucu: sonuç dosyası gönderilemedi"]  # asıl + bir bilgi
        assert not list((root / worker.OUTBOX).glob("*.eml"))
        held = build_message("ad.soyad@selcuk.edu.tr", "bekleyen", "metin", ("a.xlsx", b"x"))
        worker.deliver(root, "is-2", held, sender=lambda m: (_ for _ in ()).throw(OSError()))
        tries.clear()
        assert worker.flush_outbox(root, sender=full_mailbox, force=True) == 0   # giden kutusu yolunda da
        assert len(tries) == 2 and not list((root / worker.OUTBOX).glob("*.eml"))
    finally:
        shutil.rmtree(root)



def test_prefilter_skips_papers_that_cannot_give_new_addresses():
    """Ülke seçimi İspanya: Kore'deki makale ve tek yazarlı (e-postası bilinen) makale hiç sorgulanmaz."""
    root = _new_root()
    try:
        asked = []

        def lookup(dois, **kw):
            asked.extend(dois)
            return {d: OA[d] for d in dois if d in OA}

        f = dict(FILTERS, mode="Ülke seçimi", selected={"Spain"})
        meta = _job(root, filters=f)
        outbox, fetcher = Outbox(), FakeFetcher()
        assert worker.process(root / meta["id"], fetcher=fetcher, lookup=lookup, sender=outbox, cache=None) == "done"
        assert asked == ["10.1000/abc.1"] and fetcher.calls == []         # yalnız İspanyol yazarlı makale
        body = outbox[0].get_body(("plain",)).get_content()
        # Türk tek yazarlı makale de ülke koşuluna önce takılır (ülke denetimi önce yapılır)
        assert ("Ön süzgeç: 2 makale açık erişim sorgusuna ve tam metin okumaya gönderilmedi (seçilen ülkelerde "
                "yazarı yok: 2)") in body
        sheets = pd.read_excel(io.BytesIO(next(outbox[0].iter_attachments()).get_content()), sheet_name=None)
        assert set(sheets["Kişiler"]["E-posta"]) == {"fjgarcia@ual.es"}      # sonuç süzgeçsiz işle aynı

        asked.clear()                                                    # ön süzgeç kapalı iş: hepsi sorulur
        meta = _job(root, email="baska@selcuk.edu.tr", filters=f)
        meta_path = root / meta["id"] / "meta.json"
        write_json(meta_path, dict(read_json(meta_path), prefilter=False))
        worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lookup, sender=Outbox(), cache=None)
        assert sorted(asked) == sorted(OA)
    finally:
        shutil.rmtree(root)


def test_downloads_run_with_24_threads():
    assert worker.WORKERS == 24     # aynı siteye yine tek istek ve ≥1 sn ara (PoliteFetcher kilidi)


def test_known_author_ids_from_cache_give_addresses_without_network():
    """Önceki bir işte yazara bağlanan adres, sonraki işte ortak yazar olarak geçtiğinde ağ isteği atılmadan gelir."""
    import cache as cache_mod
    root = _new_root()
    try:
        store = cache_mod.FulltextCache(root / "c" / "fulltext.sqlite")
        store.put_author_emails({"5": "jin.park@snu.ac.kr"})              # Park başka bir işten biliniyor
        asked = []

        def lookup(dois, **kw):
            asked.extend(dois)
            return {d: OA[d] for d in dois if d in OA}

        meta = _job(root)
        outbox, fetcher = Outbox(), FakeFetcher()
        worker.process(root / meta["id"], fetcher=fetcher, lookup=lookup, sender=outbox, cache=store)
        assert "10.1000/abc.3" not in asked                              # Kore makalesinde aranacak kimse kalmadı
        sheets = pd.read_excel(io.BytesIO(next(outbox[0].iter_attachments()).get_content()), sheet_name=None)
        people = sheets["Kişiler"].set_index("E-posta")
        assert people.loc["jin.park@snu.ac.kr", "Kaynak"] == "Önceki makaleden (Scopus Yazar ID)"
        assert people.loc["jin.park@snu.ac.kr", "Ülke"] == "South Korea"
        # bu işin güvenilir eşleşmeleri de saklandı (Scopus "Kesin" + tam metinde yazara bağlanan)
        assert store.get_author_emails(["1", "2", "3", "4"]) == {
            "1": "fjgarcia@ual.es", "2": "j.smith@leeds.ac.uk", "3": "akaya@selcuk.edu.tr", "4": "klee@snu.ac.kr"}
    finally:
        shutil.rmtree(root)


class MetaNet:
    """Sahte resmî API ağı: PubMed üstverisi (efetch db=pubmed); başka her istek test hatasıdır."""
    XML = (b"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>333</PMID><Article><AuthorList>"
           b"<Author><LastName>Park</LastName><ForeName>Jin</ForeName><AffiliationInfo><Affiliation>Seoul, "
           b"South Korea. Electronic address: jin.park@snu.ac.kr</Affiliation></AffiliationInfo></Author>"
           b"</AuthorList></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>")

    def __init__(self):
        self.calls = []

    def get_json(self, url, headers=None, timeout=60):
        raise AssertionError(f"beklenmeyen istek: {url}")

    def get_bytes(self, url, data=None, headers=None, timeout=90):
        self.calls.append(data)
        assert b"db=pubmed" in data
        return self.XML


def test_metadata_layers_fill_blocked_paper_and_shrink_blocked_list():
    """Okunamayan abc.3'teki e-postasız Park'ın adresi PubMed kaydından gelir: makale elle açma listesinden düşer."""
    for k in ("SPRINGER_API_KEY", "CORE_API_KEY"):
        os.environ.pop(k, None)
    oa = {d: dict(v, pmid={"10.1000/abc.2": "222", "10.1000/abc.3": "333"}.get(d, "")) for d, v in OA.items()}
    root = _new_root()
    try:
        meta = _job(root)
        assert read_json(root / meta["id"] / "meta.json")["enrich_authors"] is True
        outbox, net = Outbox(), MetaNet()
        assert worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lambda d, **k: oa, sender=outbox,
                              net=net) == "done"
        assert len(net.calls) == 1                                    # tek PubMed isteği (222 ve 333 birlikte)
        body = outbox[0].get_body(("plain",)).get_content()
        assert "otomatik okunamayan: 1" in body and "Kaynaklara göre yeni e-posta: PubMed üstverisi: 1; PubMed Central XML: 1" in body
        assert "'Okunamayan Makaleler' sayfasına alınmayan makale: 1" in body
        assert "Yazar odaklı arama: e-postası bilinmeyen hedef yazar 0;" in body
        sheets = pd.read_excel(io.BytesIO(next(outbox[0].iter_attachments()).get_content()), sheet_name=None)
        people = sheets["Kişiler"].set_index("E-posta")
        assert people.loc["jin.park@snu.ac.kr", "Kaynak"] == "PubMed üstverisi"
        assert people.loc["jin.park@snu.ac.kr", "Eşleşme"] == "Tam metin: yazara bağlandı"
        assert "Okunamayan Makaleler" not in sheets                   # yeni adres veremez: liste boş, sayfa yok
    finally:
        shutil.rmtree(root)


def test_enrich_option_is_stored_and_can_be_turned_off():
    root = _new_root()
    try:
        meta = create_job(root, [("scopus.csv", io.BytesIO(CSV))], "ad.soyad@selcuk.edu.tr", FILTERS, True,
                          enrich_authors=False)
        assert read_json(root / meta["id"] / "meta.json")["enrich_authors"] is False
        outbox = Outbox()
        assert worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lambda d, **k: OA, sender=outbox,
                              net=MetaNet()) == "done"
        assert "Yazar odaklı arama" not in outbox[0].get_body(("plain",)).get_content()
        meta = create_job(root, [("scopus.csv", io.BytesIO(CSV))], "ad.soyad@selcuk.edu.tr", FILTERS, False)
        assert read_json(root / meta["id"] / "meta.json")["enrich_authors"] is False   # tam metin kapalıysa
    finally:
        shutil.rmtree(root)


def test_old_blocked_cache_entry_does_not_hide_new_springer_addresses():
    """30 günlük "engellendi" önbellek kaydı, sonradan Springer XML'inden adres gelince yerini ST_OK'e bırakır."""
    from cache import FulltextCache
    from fulltext import ST_BLOCKED, ST_OK
    root = _new_root()
    try:
        cache = FulltextCache(root / "cache" / "fulltext.sqlite")
        cache.put_results([{"doi": "10.1000/abc.3", "status": ST_BLOCKED, "source": "", "emails": [],
                            "note": "PDF: bot doğrulaması", "link": ""}])
        oa = {**OA, "10.1000/abc.3": dict(OA["10.1000/abc.3"],
                                          springer_emails=[["jin.park@snu.ac.kr", "Park, Jin"]])}
        meta = _job(root / "jobs")
        outbox, fetcher = Outbox(), FakeFetcher()
        assert worker.process(root / "jobs" / meta["id"], fetcher=fetcher, lookup=lambda d, **k: oa, sender=outbox,
                              cache=cache) == "done"
        assert not any("abc.3" in u or "/3.pdf" in u for u in fetcher.calls)   # Springer XML yeterli: indirme yok
        sheets = pd.read_excel(io.BytesIO(next(outbox[0].iter_attachments()).get_content()), sheet_name=None)
        people = sheets["Kişiler"].set_index("E-posta")
        assert people.loc["jin.park@snu.ac.kr", "Kaynak"] == "Springer OpenAccess XML"
        stored = cache.get_results(["10.1000/abc.3"])["10.1000/abc.3"]
        assert stored["status"] == ST_OK and stored["emails"] == [("jin.park@snu.ac.kr", "Park, Jin")]  # güncellendi
        # Springer'de adres yoksa eski engel kaydı geçerli kalır (makale yeniden indirilmez)
        cache.put_results([{"doi": "10.1000/abc.3", "status": ST_BLOCKED, "source": "", "emails": [], "note": "403",
                            "link": ""}])
        from fulltext import usable_cached
        hits = cache.get_results(["10.1000/abc.3"])
        assert usable_cached(hits, {"10.1000/abc.3": dict(OA["10.1000/abc.3"], springer_emails=[])}) == hits
        assert usable_cached(hits, {"10.1000/abc.3": dict(OA["10.1000/abc.3"], pmc_emails=[["a@b.edu", ""]])}) == {}
    finally:
        shutil.rmtree(root)


def test_duration_text_and_step_clock_survive_restart():
    assert [worker._duration(x) for x in (12, 59.6, 600, 3 * 3600 + 4 * 60 + 10)] == ["12 sn", "1 dk", "10 dk", "3 sa 4 dk"]
    root = _new_root()
    try:
        clock = worker.StepClock(root)
        clock.add("Tam metin okuma", 1200)
        try:
            with clock.step("ORCID"):
                raise worker.Stopping()             # SIGTERM: yarıda kalan adımın süresi de yazılır
        except worker.Stopping:
            pass
        again = worker.StepClock(root)              # yeniden başlayan süreç
        again.add("Tam metin okuma", 600)
        assert again.done["Tam metin okuma"] == 1800 and "ORCID" in again.done
        assert again.text().startswith("Tam metin okuma 30 dk")
    finally:
        shutil.rmtree(root)


def test_mail_states_time_since_submission_and_step_durations():
    from datetime import datetime, timedelta, timezone
    root = _new_root()
    try:
        meta = _job(root)
        created = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=4)).isoformat(timespec="seconds")
        write_json(root / meta["id"] / "meta.json", {**read_json(root / meta["id"] / "meta.json"), "created": created})
        write_json(root / meta["id"] / "timings.json", {"Açık erişim sorgusu": 120, "Tam metin okuma": 3000})  # önceki çalışma
        outbox = Outbox()
        assert worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lambda d, **k: OA,
                              sender=outbox) == "done"
        body = outbox[0].get_body(("plain",)).get_content()
        assert "(gönderimden bu yana 3 sa 4 dk)" in body
        assert "Adım süreleri: Açık erişim sorgusu 2 dk; Tam metin okuma 50 dk" in body   # yeniden başlatmadan önceki
        assert "Toplam yeni e-posta" not in body            # yazar odaklı arama satırı yoksa ayrı toplam yok
    finally:
        shutil.rmtree(root)
    root = _new_root()
    try:  # kısa işte boş "Adım süreleri:" satırı yazılmaz
        meta, outbox = _job(root), Outbox()
        worker.process(root / meta["id"], fetcher=FakeFetcher(), lookup=lambda d, **k: OA, sender=outbox)
        assert "Adım süreleri" not in outbox[0].get_body(("plain",)).get_content()
    finally:
        shutil.rmtree(root)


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
