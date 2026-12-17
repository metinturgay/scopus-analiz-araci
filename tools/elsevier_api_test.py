"""Elsevier/Scopus API anahtarı için küçük erişim testi.

Ne yapar (toplam en fazla 1 arama + 5 makale detayı isteği harcar):
  1. Scopus Search API ile küçük bir arama yapar  -> anahtar geçerli mi, arama yetkisi var mı?
  2. İlk sonuçlar için Abstract Retrieval API'yi FULL görünümle çağırır
                                                   -> abonelik yetkisi var mı, sorumlu yazar e-postası geliyor mu?
  3. FULL reddedilirse META görünümünü dener      -> sorun anahtarda mı, yetkide mi?

Anahtar hiçbir yere kaydedilmez ve ekrana yazılmaz. E-postalar maskelenerek gösterilir.

Çalıştırma (PowerShell):
    python tools/elsevier_api_test.py
Anahtar sorulur (yazarken görünmez). İsterseniz ortam değişkeniyle de verebilirsiniz:
    $env:ELSEVIER_API_KEY = "..."      # yalnız bu terminal penceresinde geçerli
    $env:ELSEVIER_INSTTOKEN = "..."    # varsa (kampüs dışı erişim için Elsevier'den alınan kurum jetonu)
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.elsevier.com/content"
TEST_QUERY = 'TITLE-ABS-KEY("food security") AND PUBYEAR > 2023 AND DOCTYPE(ar)'
SAMPLE_SIZE = 5
TIMEOUT = 30

RATE_HEADERS = ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset", "X-ELS-Status")


def get(url: str, key: str, insttoken: str | None) -> tuple[int, dict, dict]:
    """GET isteği; (HTTP durum kodu, JSON gövde, ilgili başlıklar) döndürür."""
    headers = {"X-ELS-APIKey": key, "Accept": "application/json", "User-Agent": "scopus-api-test/1.0"}
    if insttoken:
        headers["X-ELS-Insttoken"] = insttoken
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw, hdrs = resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as err:
        status, raw, hdrs = err.code, err.read(), err.headers
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        body = {"_text": raw[:300].decode("utf-8", "replace")}
    picked = {h: hdrs.get(h) for h in RATE_HEADERS if hdrs.get(h)}
    return status, body, picked


def error_text(body: dict, secrets: tuple[str, ...]) -> str:
    """Elsevier'in farklı hata biçimlerinden okunur bir ileti çıkarır; anahtarı gizler."""
    parts = []
    se = body.get("service-error", {}).get("status", {})
    if se:
        parts.append(f"{se.get('statusCode', '')}: {se.get('statusText', '')}")
    er = body.get("error-response", {})
    if er:
        parts.append(f"{er.get('error-code', '')}: {er.get('error-message', '')}")
    if not parts and body.get("_text"):
        parts.append(body["_text"])
    text = " | ".join(p for p in parts if p.strip(": ")) or "(ayrıntı yok)"
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def find_emails(node) -> list[str]:
    """Bir JSON ağacında 'ce:e-address' altındaki e-postaları toplar."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "ce:e-address":
                for item in v if isinstance(v, list) else [v]:
                    val = item.get("$") if isinstance(item, dict) else item
                    if isinstance(val, str) and "@" in val:
                        found.append(val.strip())
            else:
                found.extend(find_emails(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(find_emails(item))
    return found


def correspondence_emails(abstract_body: dict) -> list[str]:
    head = (abstract_body.get("abstracts-retrieval-response", {})
            .get("item", {}).get("bibrecord", {}).get("head", {}))
    return find_emails(head.get("correspondence", []))


def mask(email: str) -> str:
    local, _, domain = email.partition("@")
    return (local[:1] + "***@" + domain) if domain else "***"


def show_headers(h: dict) -> None:
    if h:
        print("    kota/başlıklar: " + ", ".join(f"{k}={v}" for k, v in h.items()))


def main() -> int:
    key = os.environ.get("ELSEVIER_API_KEY") or getpass.getpass("Elsevier API anahtarı (görünmez): ").strip()
    insttoken = os.environ.get("ELSEVIER_INSTTOKEN") or None
    if not key:
        print("Anahtar girilmedi.")
        return 2
    secrets = (key, insttoken or "")
    print(f"Insttoken: {'var' if insttoken else 'yok (yalnız IP ile yetki denenecek)'}\n")

    # 1) Arama
    url = f"{API}/search/scopus?" + urllib.parse.urlencode({"query": TEST_QUERY, "count": SAMPLE_SIZE})
    print("1) Scopus Search API ...")
    status, body, hdrs = get(url, key, insttoken)
    show_headers(hdrs)
    if status != 200:
        err = error_text(body, secrets)
        print(f"    BAŞARISIZ (HTTP {status}): {err}")
        if "APIKEY_INVALID" in err or "INVALID_INPUT" in err and "apikey" in err.lower():
            hint = "Anahtar tanınmadı: eksik/yanlış kopyalanmış olabilir ya da yeni oluşturulduysa birkaç dakika bekleyin."
        elif status in (401, 403):
            hint = ("Anahtar var ama kurum yetkisi tanınmadı. Kampüs ağından (ya da kampüs IP'si veren VPN ile) "
                    "deneyin; kampüs dışı için Elsevier'den insttoken gerekir.")
        elif status == 429:
            hint = "Kota ya da hız sınırı aşıldı; bir süre sonra tekrar deneyin."
        else:
            hint = "Beklenmeyen yanıt; yukarıdaki iletiye bakın."
        print(f"\nSONUÇ: Arama çalışmadı. {hint}")
        return 1
    results = body.get("search-results", {})
    entries = [e for e in results.get("entry", []) if e.get("eid")]
    print(f"    TAMAM: toplam {results.get('opensearch:totalResults', '?')} sonuç, {len(entries)} örnek alındı.")
    if not entries:
        print("\nSONUÇ: Arama çalışıyor ama örnek makale gelmedi; e-posta testi yapılamadı.")
        return 1

    # 2) Makale detayı (FULL)
    print(f"\n2) Abstract Retrieval API, FULL görünüm ({len(entries)} makale) ...")
    full_ok = with_email = 0
    last_err = None
    for e in entries:
        status, body, hdrs = get(f"{API}/abstract/eid/{e['eid']}?view=FULL", key, insttoken)
        if status == 200:
            full_ok += 1
            emails = correspondence_emails(body)
            with_email += bool(emails)
            shown = ", ".join(mask(m) for m in emails) or "e-posta yok"
            print(f"    {e['eid']}: TAMAM, {shown}")
        else:
            last_err = (status, error_text(body, secrets))
            print(f"    {e['eid']}: BAŞARISIZ (HTTP {status}): {last_err[1]}")
    show_headers(hdrs)

    # 3) FULL olmadıysa META ile ayırt et
    if full_ok == 0:
        print("\n3) META görünümü deneniyor (anahtar mı, yetki mi?) ...")
        status, body, hdrs = get(f"{API}/abstract/eid/{entries[0]['eid']}?view=META", key, insttoken)
        show_headers(hdrs)
        meta_ok = status == 200
        print(f"    {'TAMAM' if meta_ok else f'BAŞARISIZ (HTTP {status}): ' + error_text(body, secrets)}")
        print("\nSONUÇ: Anahtar çalışıyor, ancak FULL görünüm (e-posta içeren) için kurum yetkisi tanınmadı."
              if meta_ok else "\nSONUÇ: Makale detayı servisine hiç erişilemedi.")
        print("Kampüs ağından (ya da kampüs IP'si veren VPN ile) yeniden deneyin; kampüs dışından kalıcı erişim "
              "için kütüphane aracılığıyla Elsevier'den insttoken istenmesi gerekir.")
        return 1

    print(f"\nSONUÇ: API çalışıyor. FULL görünüm {full_ok}/{len(entries)} makalede açıldı, "
          f"{with_email} makalede sorumlu yazar e-postası geldi.")
    print("Tam entegrasyon için gereken erişim mevcut." if with_email else
          "Yetki var ama örneklerde e-posta yok; daha geniş bir örnekle tekrar bakmak gerekir.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
