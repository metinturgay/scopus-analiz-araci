"""Elle tamamlama testleri (completion.py): sunucu işinin Excel'i + yüklenen PDF -> güncel Excel.
Uydurma veriler; ağ ve gerçek posta yok. Excel'i geri okumak için openpyxl ister.
Çalıştırma: python tests/test_completion.py"""
import io
import os
import shutil
import sys

import openpyxl

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import completion  # noqa: E402
import test_server as ts  # noqa: E402  (uydurma CSV, sahte indirici ve posta kutusu)
import worker  # noqa: E402
from fulltext import MATCH_TEXT_AUTHOR, SOURCE_UPLOAD  # noqa: E402


def _server_excel() -> bytes:
    root = ts._new_root()
    try:
        meta = ts._job(root)
        outbox = ts.Outbox()
        assert worker.process(root / meta["id"], fetcher=ts.FakeFetcher(), lookup=lambda dois, **k: ts.OA,
                              sender=outbox, cache=None) == "done"
        body = outbox[0].get_body(("plain",)).get_content()
        assert "E-postayla gelen Excel'i tamamla" in body
        return next(outbox[0].iter_attachments()).get_content()
    finally:
        shutil.rmtree(root)


def test_blocked_sheet_is_prioritised_clickable_and_carries_authors():
    book = openpyxl.load_workbook(io.BytesIO(_server_excel()))
    sheet = book["Okunamayan Makaleler"]
    header = [c.value for c in sheet[1]]
    assert header[:3] == ["E-postasız Yazar", "Neden", "Bağlantı"]
    link = sheet.cell(2, 3)
    assert link.hyperlink is not None and link.hyperlink.target.startswith("https://")
    assert book["_yazarlar"].sheet_state == "hidden"
    assert [c.value for c in book["_yazarlar"][2]][0] == "10.1000/abc.3"


def test_uploaded_pdf_completes_the_excel_without_csv():
    wb = completion.read_workbook(_server_excel())
    assert list(wb["blocked"]["DOI"]) == ["10.1000/abc.3"]
    before = len(wb["people"])

    real = completion.read_uploaded_pdf
    completion.read_uploaded_pdf = lambda data: ("10.1000/abc.3", [("klee@snu.ac.kr", ""),        # zaten listede
                                                                  ("kim.lee@snu.ac.kr", "")], "")
    try:
        doi, result, why = completion.match_pdf(b"%PDF", wb)
    finally:
        completion.read_uploaded_pdf = real
    assert doi == "10.1000/abc.3" and why == "2 e-posta"

    data, stats = completion.complete(wb, {doi: result}, ts.FILTERS)
    assert stats == {"pdf": 1, "new_emails": 1, "added_rows": 1, "remaining": 0}
    book = openpyxl.load_workbook(io.BytesIO(data))
    assert "Okunamayan Makaleler" not in book.sheetnames  # tamamlanınca okunamayan makale kalmadı
    people = {r[3]: r for r in book["Kişiler"].iter_rows(min_row=2, values_only=True)}
    assert len(people) == before + 1
    header = [c.value for c in book["Kişiler"][1]]
    row = dict(zip(header, people["kim.lee@snu.ac.kr"]))
    assert row["Eşleşme"] == MATCH_TEXT_AUTHOR and row["Soyad"] == "Lee" and row["Ülke"] == "South Korea"
    assert row["Kaynak"] == SOURCE_UPLOAD


def test_rejects_files_that_are_not_result_excels():
    for data in (b"not an excel", ts.CSV):
        try:
            completion.read_workbook(data)
            raise AssertionError("geçersiz dosya kabul edildi")
        except completion.NotAResultFile:
            pass


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
