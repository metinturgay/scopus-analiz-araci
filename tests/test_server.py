"""Sunucu modu testleri (jobs.py, mailer.py, worker.py): uydurma veriler, ağ ve gerçek posta yok.
Çalıştırma: python tests/test_server.py"""
import io
import os
import shutil
import sys
import tempfile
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
    "Authors": "Lee, K.", "Author full names": "Lee, Kim (4)",
    "Authors with affiliations": "Lee, Kim, Seoul National University, Seoul, South Korea",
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
        assert people.loc["fjgarcia@ual.es", "Kaynak"] == "Makale tam metni"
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
