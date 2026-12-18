"""Ortak tam metin önbelleği: bir makale bir kez okunur, sonraki işler ve kullanıcılar sonucu yeniden kullanır.

Yalnız kurum sunucusunda açıktır (PARTNER_CACHE = SQLite dosyasının yolu); Streamlit Cloud'da kişisel veri
saklanmaz. Saklanan: DOI başına okuma sonucu (durum, kaynak, makalede basılı yazar e-postaları ve adları,
not, bağlantı) ve açık erişim bilgisi. Makale metni ya da PDF saklanmaz.

Saklama süreleri (KVKK; süre dolan kayıt silinir, en uzun süre 2 yıl):
  okunan makale          2 yıl   e-postalar makalede değişmez
  kalıcı engelli makale  30 gün  site sonradan açılabilir; geçici hatalar (zaman aşımı, 429…) hiç saklanmaz
  açık erişim bilgisi    90 gün  ambargo kalkabilir, yeni açık kopya çıkabilir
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
            n += con.execute("DELETE FROM oa WHERE saved < ?", (now - KEEP_OA,)).rowcount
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
    def get_oa(self, dois, now: float | None = None) -> dict[str, dict]:
        now = time.time() if now is None else now
        dois = list(dict.fromkeys(d for d in dois if d))
        out: dict[str, dict] = {}
        with self._connect() as con:
            for i in range(0, len(dois), _CHUNK):
                part = dois[i:i + _CHUNK]
                rows = con.execute(f"SELECT doi, data, saved FROM oa WHERE doi IN ({','.join('?' * len(part))})",
                                   part).fetchall()
                out.update({doi: json.loads(data) for doi, data, saved in rows if now - saved <= KEEP_OA})
        return out

    def put_oa(self, oa: dict[str, dict], now: float | None = None) -> None:
        now = time.time() if now is None else now
        rows = [(doi, json.dumps(info, ensure_ascii=False), now) for doi, info in oa.items()]
        if rows:
            with self._connect() as con:
                con.executemany("INSERT OR REPLACE INTO oa VALUES (?, ?, ?)", rows)

    def stats(self) -> dict:
        with self._connect() as con:
            ok = con.execute("SELECT COUNT(*) FROM result WHERE status = ?", (ST_OK,)).fetchone()[0]
            blocked = con.execute("SELECT COUNT(*) FROM result WHERE status != ?", (ST_OK,)).fetchone()[0]
            oa = con.execute("SELECT COUNT(*) FROM oa").fetchone()[0]
        return {"okunan": ok, "engelli": blocked, "açık erişim bilgisi": oa,
                "dosya_MB": round(self.path.stat().st_size / 1e6, 1)}


def open_cache() -> FulltextCache | None:
    path = cache_path()
    return FulltextCache(path) if path else None


def cached_lookup(dois, lookup, cache: FulltextCache | None, progress=None, chunk: int = 2000) -> dict[str, dict]:
    """Açık erişim sorgusu, `chunk` DOI'lik parçalarla. Önbellekte olan DOI yeniden sorgulanmaz; her parça
    biter bitmez önbelleğe yazılır, böylece yarıda kesilen sorgu yeniden başlayınca yalnız kalan parçaları sorar.

    progress(done, total, label): DOI cinsinden genel ilerleme (OpenAlex parçanın ~%80'i, PubMed Central ~%20'si).
    """
    dois = list(dict.fromkeys(dois))
    known = cache.get_oa(dois) if cache is not None else {}
    missing = [d for d in dois if d not in known]
    total, out = len(dois), dict(known)
    for i in range(0, len(missing), chunk):
        part = missing[i:i + chunk]
        base = len(known) + i
        kwargs = {}
        if progress:
            def inner(d, t, label, base=base, n=len(part)):
                share = 0.8 * d / t if label == "OpenAlex" else 0.8 + 0.2 * d / t
                progress(base + int(n * share), total, label)
            kwargs["progress"] = inner
        fresh = lookup(part, **kwargs)
        if cache is not None:
            cache.put_oa(fresh)
        out.update(fresh)
    if progress:
        progress(total, total, "tamam")
    return out
