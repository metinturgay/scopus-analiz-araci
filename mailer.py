"""Sonuç e-postası.

Gönderim kimlik doğrulamalı SMTP iledir (varsayılan: üniversitenin posta.selcuk.edu.tr:587, STARTTLS).
Sunucunun kendi postfix'i kullanılamaz: üniversite ağ geçidi bu sunucunun IP'sini itibar listesi
nedeniyle reddediyor (550, 18.12.2026) ve sendmail reddi sonradan bildirdiği için posta sessizce kaybolur.

Hesap bilgileri koda ya da depoya yazılmaz; sunucuda yalnız sahibinin okuyabildiği bir dosyadadır
(PARTNER_SMTP_CONFIG, varsayılan ~/partner-bul/smtp.conf):

    host = posta.selcuk.edu.tr
    port = 587
    user = hesap@selcuk.edu.tr
    password = ...
    from = hesap@selcuk.edu.tr      # isteğe bağlı; çoğu sunucu yalnız giriş yapılan adresle göndermeye izin verir
"""
import os
import smtplib
import ssl
import stat
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

SENDER_NAME = "Uluslararası Partner Bulucu"
MAX_ATTACHMENT = 20 * 1024 * 1024  # base64 %37 büyütür; sunucular çoğunlukla 25-30 MB kabul eder
CONFIG = Path(os.environ.get("PARTNER_SMTP_CONFIG", str(Path.home() / "partner-bul" / "smtp.conf")))

XLSX = "application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class MailNotConfigured(RuntimeError):
    """SMTP hesap dosyası yok ya da eksik."""


def load_config(path: Path = CONFIG) -> dict:
    if not path.is_file():
        raise MailNotConfigured(f"{path} yok")
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        os.chmod(path, 0o600)  # parola dosyası yalnız sahibince okunmalı
    conf = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            conf[key.strip().lower()] = value.strip()
    missing = [k for k in ("host", "user", "password") if not conf.get(k)]
    if missing:
        raise MailNotConfigured(f"{path} içinde eksik: {', '.join(missing)}")
    conf["port"] = int(conf.get("port") or 587)
    conf.setdefault("from", conf["user"])
    return conf


def sender_address() -> str:
    try:
        return load_config()["from"]
    except MailNotConfigured:
        return "noreply@ardek.selcuk.edu.tr"


def build_message(to: str, subject: str, body: str, attachment: tuple[str, bytes] | None = None) -> EmailMessage:
    sender = sender_address()
    msg = EmailMessage()
    msg["From"] = formataddr((SENDER_NAME, sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[1])
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    if attachment:
        name, data = attachment
        msg.add_attachment(data, maintype=XLSX[0], subtype=XLSX[1], filename=name)
    return msg


def send(msg: EmailMessage) -> None:
    """Postayı gönderir; sunucu reddederse hemen hata verir (çağıran postayı bekletmeye alır)."""
    conf = load_config()
    if msg["From"] and conf["from"] not in msg["From"]:
        msg.replace_header("From", formataddr((SENDER_NAME, conf["from"])))
    ctx = ssl.create_default_context()
    if conf["port"] == 465:
        server = smtplib.SMTP_SSL(conf["host"], 465, timeout=60, context=ctx)
    else:
        server = smtplib.SMTP(conf["host"], conf["port"], timeout=60)
        server.starttls(context=ctx)
    with server:
        server.login(conf["user"], conf["password"])
        server.send_message(msg)
