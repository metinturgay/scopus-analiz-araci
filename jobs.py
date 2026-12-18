"""Sunucu modu: e-postayla teslim edilen analiz işlerinin disk üzerindeki kuyruğu.

Her iş bir klasördür: <JOBS_DIR>/<kimlik>/{meta.json, input/*.csv, oa.json, results.json}.
Klasör önce gizli bir adla yazılır, sonra tek hamlede adı verilir; işçi yarım işi hiç görmez.
Streamlit'e bağımlı değildir.
"""
import json
import os
import re
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_DOMAIN = "selcuk.edu.tr"   # liste kişisel veri: yalnız kurum adreslerine gönderilir
MAX_QUEUE = 20                     # sırada/çalışmakta olabilecek toplam iş
MAX_PER_RECIPIENT = 3              # bir adres için aynı anda en çok iş
ACTIVE = ("queued", "running")

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")


def jobs_dir() -> Path | None:
    """PARTNER_JOBS_DIR tanımlıysa sunucu modu açıktır."""
    value = os.environ.get("PARTNER_JOBS_DIR", "").strip()
    return Path(value) if value else None


def valid_recipient(email: str) -> bool:
    email = email.strip()
    if not _EMAIL_RE.match(email):
        return False
    domain = email.rsplit("@", 1)[1].lower()
    return domain == ALLOWED_DOMAIN or domain.endswith("." + ALLOWED_DOMAIN)


def write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def list_jobs(root: Path) -> list[dict]:
    """Görünür (tamamlanmış yazımlı) işler, oluşturulma sırasıyla."""
    out = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                meta = read_json(d / "meta.json")
                if meta:
                    out.append(meta)
    return sorted(out, key=lambda m: m["created"])


def create_job(root: Path, files, email: str, filters: dict, fulltext: bool, enrich_authors: bool = True) -> dict:
    """files: (ad, okunabilir nesne) çiftleri. Sınır aşılırsa ValueError."""
    email = email.strip()
    if not valid_recipient(email):
        raise ValueError(f"Sonuç yalnız @{ALLOWED_DOMAIN} adreslerine gönderilebilir.")
    active = [m for m in list_jobs(root) if m["status"] in ACTIVE]
    if len(active) >= MAX_QUEUE:
        raise ValueError("Sunucuda çok sayıda iş sırada. Lütfen daha sonra yeniden deneyin.")
    if sum(m["email"].lower() == email.lower() for m in active) >= MAX_PER_RECIPIENT:
        raise ValueError(f"Bu adres için zaten {MAX_PER_RECIPIENT} iş sırada. Biri bitince yeniden deneyin.")

    now = datetime.now(timezone.utc)
    job_id = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".yeni-{job_id}"
    (staging / "input").mkdir(parents=True)
    names = []
    try:
        for i, (name, fh) in enumerate(files, 1):
            fh.seek(0)
            with open(staging / "input" / f"{i:02d}.csv", "wb") as out:
                shutil.copyfileobj(fh, out, 1024 * 1024)
            names.append(name)
        meta = {
            "id": job_id, "email": email, "created": now.isoformat(timespec="seconds"), "status": "queued",
            "fulltext": bool(fulltext), "files": names,
            "enrich_authors": bool(fulltext and enrich_authors),  # eski işlerde yok: işçi True sayar
            "filters": {"mode": filters["mode"], "selected": sorted(filters["selected"]),
                        "one_row": bool(filters["one_row"]), "keep_corr_only": bool(filters["keep_corr_only"])},
            "progress": "Sırada",
        }
        write_json(staging / "meta.json", meta)
        os.replace(staging, root / job_id)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return meta


def queue_position(root: Path, job_id: str) -> int:
    """1 = şu an işleniyor ya da ilk sırada."""
    active = [m["id"] for m in list_jobs(root) if m["status"] in ACTIVE]
    return active.index(job_id) + 1 if job_id in active else 0


def update_meta(job_dir: Path, **changes) -> dict:
    meta = read_json(job_dir / "meta.json", {})
    meta.update(changes)
    write_json(job_dir / "meta.json", meta)
    return meta
