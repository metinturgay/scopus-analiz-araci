"""Ortak tam metin önbelleği: bir makale bir kez okunur, sonraki işler ve kullanıcılar sonucu yeniden kullanır.

Yalnız kurum sunucusunda açıktır (PARTNER_CACHE = SQLite dosyasının yolu); Streamlit Cloud'da kişisel veri
saklanmaz. Saklanan: DOI başına okuma sonucu (durum, kaynak, makalede basılı yazar e-postaları ve adları,
not, bağlantı) ve açık erişim bilgisi. Makale metni ya da PDF saklanmaz.

Saklama süreleri (KVKK; süre dolan kayıt silinir, en uzun süre 2 yıl):
  okunan makale          2 yıl   e-postalar makalede değişmez
  kalıcı engelli makale  30 gün  site sonradan açılabilir; geçici hatalar (zaman aşımı, 429…) hiç saklanmaz
  açık erişim bilgisi    90 gün  ambargo kalkabilir, yeni açık kopya çıkabilir
  bulunamayan DOI        30 gün  OpenAlex/PMC'de yok (negatif kayıt): aynı dosyalar yeniden gelince binlerce
                                 DOI yeniden sorulmaz; yeni dizinlenen makale en geç 30 günde fark edilir.
                                 İsteği başarısız olan DOI bulunamadı sayılmaz, kaydedilmez.
  yazar kimliği -> e-posta 2 yıl  Scopus Yazar ID'si güvenilir bir eşleşmeyle (yazışma adresinde "Kesin"/"Olası"
                                 ya da tam metinde yazara bağlanan) e-postaya bağlanmış yazar. Süre, adresin son
                                 kez bir CSV'de ya da tam metinde görüldüğü andan sayılır; önbellekten türetilen
                                 satırlar süreyi uzatmaz. ORCID'den ve yazarın diğer açık yayınlarından
                                 (author_enrich.py) bulunan adresler de buraya yazılır.
  sorgulanmış yazar      30 gün  ORCID'i ya da diğer yayınları sorulup herkese açık adresi çıkmayan yazar
                                 (ORCID iD / OpenAlex yazar kimliği; e-posta yok). Aynı kişi her işte yeniden
                                 sorulmasın (ORCID kuralı: kayıtları sürekli yoklamayın).
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from fulltext import RETRYABLE, SKIPPED_REASON, ST_BLOCKED, ST_OK, reason_kind

DAY = 86400
KEEP_OK = 730 * DAY
KEEP_BLOCKED = 30 * DAY
KEEP_OA = 90 * DAY
KEEP_OA_MISSING = 30 * DAY
KEEP_SEEN = 30 * DAY
MISSING = json.dumps({"_missing": True})  # oa tablosunda negatif kayıt (sabit metin: SQL'de karşılaştırılır)
PURGE_EVERY = DAY
_CHUNK = 500  # SQLite parametre sınırının altında


def cache_path() -> Path | None:
    value = os.environ.get("PARTNER_CACHE")
    return Path(value) if value else None


def cacheable(result: dict) -> bool:
    if result.get("status") == ST_OK:
        return True
    note = result.get("note", "") or ""
    if SKIPPED_REASON in note:  # hiç denenmedi (site erken bırakıldı): sonraki iş yeniden dener
        return False
    return result.get("status") == ST_BLOCKED and reason_kind(note) not in RETRYABLE


class FulltextCache:
    """İş parçacıkları ve süreçler (web + işçi) arasında güvenle paylaşılır: her çağrı kendi bağlantısını açar."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with self._connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS result (doi TEXT PRIMARY KEY, status TEXT NOT NULL, "
                        "data TEXT NOT NULL, saved REAL NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS oa (doi TEXT PRIMARY KEY, data TEXT NOT NULL, saved REAL NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL)")
            con.execute("CREATE TABLE IF NOT EXISTS author_email (author_id TEXT PRIMARY KEY, email TEXT NOT NULL, "
                        "saved REAL NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS seen (kind TEXT NOT NULL, key TEXT NOT NULL, saved REAL NOT NULL, "
                        "PRIMARY KEY (kind, key))")
        for f in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            if f.exists():
                try:
                    os.chmod(f, 0o600)
                except OSError:
                    pass
        self.purge_if_due()

    @contextmanager
    def _connect(self):
        """Bağlantı her çağrıda açılır, işlem bitince onaylanır ve kapatılır (açık dosya bırakmaz)."""
        con = sqlite3.connect(self.path, timeout=30)
        try:
            with con:
                yield con
        finally:
            con.close()

    # ------------------------------------------------------------------ silme
    def purge(self, now: float | None = None) -> int:
        """Süresi dolan kayıtları siler; silinen kayıt sayısını döndürür."""
        now = time.time() if now is None else now
        with self._connect() as con:
            n = con.execute("DELETE FROM result WHERE (status = ? AND saved < ?) OR (status != ? AND saved < ?)",
                            (ST_OK, now - KEEP_OK, ST_OK, now - KEEP_BLOCKED)).rowcount
            n += con.execute("DELETE FROM oa WHERE saved < ? OR (data = ? AND saved < ?)",
                             (now - KEEP_OA, MISSING, now - KEEP_OA_MISSING)).rowcount
            n += con.execute("DELETE FROM author_email WHERE saved < ?", (now - KEEP_OK,)).rowcount
            n += con.execute("DELETE FROM seen WHERE saved < ?", (now - KEEP_SEEN,)).rowcount
            con.execute("INSERT OR REPLACE INTO meta VALUES ('purged', ?)", (now,))
        return n

    def purge_if_due(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._connect() as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'purged'").fetchone()
        return self.purge(now) if not row or now - row[0] > PURGE_EVERY else 0

    # --------------------------------------------------------------- sonuçlar
    def get_results(self, dois, now: float | None = None) -> dict[str, dict]:
        now = time.time() if now is None else now
        dois = list(dict.fromkeys(d for d in dois if d))
        out: dict[str, dict] = {}
        with self._connect() as con:
            for i in range(0, len(dois), _CHUNK):
                part = dois[i:i + _CHUNK]
                rows = con.execute(f"SELECT doi, status, data, saved FROM result WHERE doi IN ({','.join('?' * len(part))})",
                                   part).fetchall()
                for doi, status, data, saved in rows:
                    if now - saved <= (KEEP_OK if status == ST_OK else KEEP_BLOCKED):
                        res = json.loads(data)
                        res["emails"] = [tuple(x) for x in res.get("emails", [])]
                        res["cached"] = True
                        out[doi] = res
        return out

    def put_results(self, results, now: float | None = None) -> int:
        now = time.time() if now is None else now
        rows = []
        for res in results:
            if not res.get("doi") or res.get("cached") or not cacheable(res):
                continue
            data = {k: res.get(k) for k in ("doi", "status", "source", "emails", "note", "link")}
            data["emails"] = [list(x) for x in data["emails"] or []]
            rows.append((res["doi"], res["status"], json.dumps(data, ensure_ascii=False), now))
        if rows:
            with self._connect() as con:
                con.executemany("INSERT OR REPLACE INTO result VALUES (?, ?, ?, ?)", rows)
        return len(rows)

    def put_result(self, result: dict) -> None:
        try:
            self.put_results([result])
        except sqlite3.Error:
            pass  # önbellek yazılamazsa okuma yine sürer

    # ------------------------------------------------------- açık erişim bilgisi
    def get_oa(self, dois, now: float | None = None, missing: set | None = None) -> dict[str, dict]:
        """Bulunan DOI'lerin bilgisi. `missing` verilirse süresi dolmamış negatif kayıtlar ona eklenir
        (dönüş sözlüğünde yer almazlar)."""
        now = time.time() if now is None else now
        dois = list(dict.fromkeys(d for d in dois if d))
        out: dict[str, dict] = {}
        with self._connect() as con:
            for i in range(0, len(dois), _CHUNK):
                part = dois[i:i + _CHUNK]
                rows = con.execute(f"SELECT doi, data, saved FROM oa WHERE doi IN ({','.join('?' * len(part))})",
                                   part).fetchall()
                for doi, data, saved in rows:
                    if data == MISSING:
                        if missing is not None and now - saved <= KEEP_OA_MISSING:
                            missing.add(doi)
                    elif now - saved <= KEEP_OA:
                        out[doi] = json.loads(data)
        return out

    def put_oa(self, oa: dict[str, dict], now: float | None = None, missing=()) -> None:
        """oa: bulunanlar. missing: sorulup OpenAlex/PMC'de bulunamayan DOI'ler (negatif kayıt)."""
        now = time.time() if now is None else now
        rows = [(doi, json.dumps(info, ensure_ascii=False), now) for doi, info in oa.items()]
        rows += [(doi, MISSING, now) for doi in missing if doi and doi not in oa]
        if rows:
            with self._connect() as con:
                con.executemany("INSERT OR REPLACE INTO oa VALUES (?, ?, ?)", rows)

    # ------------------------------------------------- yazar kimliği -> e-posta
    def get_author_emails(self, ids, now: float | None = None) -> dict[str, str]:
        """Scopus Yazar ID -> e-posta (süresi dolmamış kayıtlar)."""
        now = time.time() if now is None else now
        ids = list(dict.fromkeys(str(i).strip() for i in ids if i and str(i).strip()))
        out: dict[str, str] = {}
        with self._connect() as con:
            for i in range(0, len(ids), _CHUNK):
                part = ids[i:i + _CHUNK]
                rows = con.execute(f"SELECT author_id, email FROM author_email WHERE saved >= ? AND author_id IN "
                                   f"({','.join('?' * len(part))})", [now - KEEP_OK, *part]).fetchall()
                out.update(rows)
        return out

    def put_author_emails(self, mapping: dict[str, str], now: float | None = None) -> int:
        """mapping: known_author_emails çıktısı (yalnız güvenilir eşleşmeler). Aynı kimliğin yeni adresi eskisinin
        yerine geçer."""
        now = time.time() if now is None else now
        rows = [(str(a).strip(), str(e).strip().lower(), now) for a, e in mapping.items()
                if a and str(a).strip() and e and "@" in str(e)]
        if rows:
            with self._connect() as con:
                con.executemany("INSERT OR REPLACE INTO author_email VALUES (?, ?, ?)", rows)
        return len(rows)

    # ----------------------------------------- sorgulanmış, adresi çıkmamış yazar
    def get_seen(self, kind: str, keys, now: float | None = None) -> set[str]:
        """`kind` ("orcid", "cross", "author": Scopus Yazar ID) için son 30 günde sorulmuş anahtarlar."""
        now = time.time() if now is None else now
        keys = list(dict.fromkeys(str(k) for k in keys if k))
        out: set[str] = set()
        with self._connect() as con:
            for i in range(0, len(keys), _CHUNK):
                part = keys[i:i + _CHUNK]
                rows = con.execute(f"SELECT key FROM seen WHERE kind = ? AND saved >= ? AND key IN "
                                   f"({','.join('?' * len(part))})", [kind, now - KEEP_SEEN, *part]).fetchall()
                out.update(r[0] for r in rows)
        return out

    def put_seen(self, kind: str, keys, now: float | None = None) -> int:
        now = time.time() if now is None else now
        rows = [(kind, str(k), now) for k in dict.fromkeys(keys) if k]
        if rows:
            with self._connect() as con:
                con.executemany("INSERT OR REPLACE INTO seen VALUES (?, ?, ?)", rows)
        return len(rows)

    def stats(self) -> dict:
        with self._connect() as con:
            ok = con.execute("SELECT COUNT(*) FROM result WHERE status = ?", (ST_OK,)).fetchone()[0]
            blocked = con.execute("SELECT COUNT(*) FROM result WHERE status != ?", (ST_OK,)).fetchone()[0]
            oa = con.execute("SELECT COUNT(*) FROM oa WHERE data != ?", (MISSING,)).fetchone()[0]
            gone = con.execute("SELECT COUNT(*) FROM oa WHERE data = ?", (MISSING,)).fetchone()[0]
            ids = con.execute("SELECT COUNT(*) FROM author_email").fetchone()[0]
            seen = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
        return {"okunan": ok, "engelli": blocked, "açık erişim bilgisi": oa, "bulunamayan DOI": gone,
                "yazar kimliği": ids, "sorgulanmış yazar": seen,
                "dosya_MB": round(self.path.stat().st_size / 1e6, 1)}


def open_cache() -> FulltextCache | None:
    path = cache_path()
    return FulltextCache(path) if path else None


def cached_lookup(dois, lookup, cache: FulltextCache | None, progress=None, chunk: int = 2000) -> dict[str, dict]:
    """Açık erişim sorgusu, `chunk` DOI'lik parçalarla. Önbellekte olan DOI yeniden sorgulanmaz; her parça
    biter bitmez önbelleğe yazılır, böylece yarıda kesilen sorgu yeniden başlayınca yalnız kalan parçaları sorar.
    Bulunamayan DOI'ler de (negatif kayıt, 30 gün) yazılır ve yeniden sorulmaz; dönüş sözlüğünde yer almazlar
    (lookup_open_access'teki sözleşme). İsteği başarısız olanlar (`failed`) negatif kaydedilmez.

    progress(done, total, label): DOI cinsinden genel ilerleme (OpenAlex parçanın ~%80'i, PubMed Central ~%20'si).
    """
    dois = list(dict.fromkeys(dois))
    absent: set = set()
    known = cache.get_oa(dois, missing=absent) if cache is not None else {}
    missing = [d for d in dois if d not in known and d not in absent]
    done = len(known) + len(absent)
    total, out = len(dois), dict(known)
    for i in range(0, len(missing), chunk):
        part = missing[i:i + chunk]
        base = done + i
        failed: set = set()
        kwargs = {"failed": failed} if cache is not None else {}
        if progress:
            def inner(d, t, label, base=base, n=len(part)):
                share = 0.8 * d / t if label == "OpenAlex" else 0.8 + 0.2 * d / t
                progress(base + int(n * share), total, label)
            kwargs["progress"] = inner
        fresh = lookup(part, **kwargs)
        if cache is not None:
            cache.put_oa(fresh, missing=[d for d in part if d not in fresh and d not in failed])
        out.update(fresh)
    if progress:
        progress(total, total, "tamam")
    return out
