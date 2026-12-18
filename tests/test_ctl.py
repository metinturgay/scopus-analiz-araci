"""partner-bul-ctl testleri: geçici bir HOME'da, sahte python ile (gerçek sunucuya dokunmaz).
Yalnız Linux'ta çalışır (bash, setsid); başka yerde atlanır. Çalıştırma: python tests/test_ctl.py"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CTL = Path(__file__).resolve().parent.parent / "deploy" / "server" / "partner-bul-ctl"
SUPPORTED = sys.platform.startswith("linux") and shutil.which("bash") and shutil.which("setsid")


def _sandbox() -> tuple[Path, dict]:
    home = Path(tempfile.mkdtemp(prefix="partner-ctl-"))
    root = home / "partner-bul"
    (root / "app").mkdir(parents=True)
    (root / "venv" / "bin").mkdir(parents=True)
    fake = root / "venv" / "bin" / "python"
    fake.write_text("#!/bin/bash\nexec sleep 300\n")  # web ve işçi yerine uyuyan süreç
    fake.chmod(0o755)
    env = dict(os.environ, HOME=str(home))
    return home, env


def _ctl(env, *args) -> str:
    out = subprocess.run(["bash", str(CTL), *args], env=env, capture_output=True, text=True, timeout=60)
    return out.stdout + out.stderr


def _pid(home: Path, c: str) -> str:
    f = home / "partner-bul" / "run" / f"{c}.pid"
    return f.read_text().strip() if f.exists() else ""


def test_ctl_no_longer_exports_unused_mail_from():
    assert "PARTNER_MAIL_FROM" not in CTL.read_text(encoding="utf-8")


def test_update_restart_keeps_manually_stopped_component_stopped():
    if not SUPPORTED:
        print("atlandı (bash/setsid yok)")
        return
    home, env = _sandbox()
    try:
        _ctl(env, "start")
        web_before = _pid(home, "web")
        assert web_before and _pid(home, "worker")
        _ctl(env, "stop", "worker")                       # yönetici işçiyi elle durdurdu
        out = _ctl(env, "restart-running")                # update'in son adımı
        assert "worker elle durdurulmuş; başlatılmadı" in out
        assert _pid(home, "web") and _pid(home, "web") != web_before   # web yeniden başladı
        assert not _pid(home, "worker")                   # işçi başlatılmadı
        assert (home / "partner-bul" / "run" / "worker.stopped").exists()
        assert "worker: elle durduruldu" in _ctl(env, "status")
    finally:
        _ctl(env, "stop")
        time.sleep(0.5)
        shutil.rmtree(home, ignore_errors=True)


def test_api_conf_exports_only_whitelisted_keys_without_running_it():
    if not SUPPORTED:
        print("atlandı (bash/setsid yok)")
        return
    home, env = _sandbox()
    try:
        (home / "partner-bul" / "api.conf").write_text(
            "# yorum\nNCBI_API_KEY = abc123\r\nOPENALEX_MAILTO=ekip@example.org\nOPENALEX_API_KEY=\n"
            "PATH=/kotu\nEVIL=$(touch " + str(home / "calisti") + ")\n")
        _ctl(env, "start", "worker")
        environ = Path(f"/proc/{_pid(home, 'worker')}/environ").read_bytes().split(b"\0")
        assert b"NCBI_API_KEY=abc123" in environ and b"OPENALEX_MAILTO=ekip@example.org" in environ
        assert not any(e.startswith(b"OPENALEX_API_KEY=") or e.startswith(b"EVIL=") for e in environ)
        assert b"PATH=/kotu" not in environ and not (home / "calisti").exists()   # komut çalıştırılmadı
    finally:
        _ctl(env, "stop")
        time.sleep(0.5)
        shutil.rmtree(home, ignore_errors=True)


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=cwd,
                   check=True, capture_output=True, timeout=60)


def test_update_waits_while_site_has_open_sessions_but_not_forever():
    if not (SUPPORTED and shutil.which("git") and shutil.which("ss")):
        print("atlandı (bash/setsid/git/ss yok)")
        return
    import socket
    home, env = _sandbox()
    root = home / "partner-bul"
    origin = home / "origin"
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))   # açık bir sekme yerine
    peer, _ = listener.accept()
    env = dict(env, PARTNER_PORT=str(port))
    try:
        (origin / "deploy" / "server").mkdir(parents=True)
        for f in ("partner-bul-ctl", "partner-bul-watchdog"):
            shutil.copy(CTL.parent / f, origin / "deploy" / "server" / f)
        (origin / "surum.txt").write_text("1")
        _git(origin, "init", "-q", "-b", "main")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-q", "-m", "ilk")
        shutil.rmtree(root / "app")
        _git(home, "clone", "-q", str(origin), str(root / "app"))
        (origin / "surum.txt").write_text("2")
        _git(origin, "commit", "-q", "-am", "yeni")
        head = lambda: subprocess.run(["git", "-C", str(root / "app"), "rev-parse", "HEAD"],  # noqa: E731
                                      capture_output=True, text=True).stdout
        old = head()

        assert _ctl(env, "sessions").strip() == "1"
        out = _ctl(env, "update")
        assert "ertelendi: sitede 1 açık bağlantı var" in out and "en geç 60 dk" in out
        assert head() == old and (root / "run" / "update.wait").exists()
        since = (root / "run" / "update.wait").read_text().split()[1]
        _ctl(env, "update")                                   # ikinci erteleme ilk zamanı korur
        assert (root / "run" / "update.wait").read_text().split()[1] == since

        out = _ctl(dict(env, PARTNER_UPDATE_WAIT="0"), "update")   # süre doldu: oturum olsa da güncellenir
        assert "beklendi; güncelleniyor" in out and "güncellendi" in out
        assert head() != old and not (root / "run" / "update.wait").exists()
    finally:
        for s in (client, peer, listener):
            s.close()
        _ctl(env, "stop")
        time.sleep(0.5)
        shutil.rmtree(home, ignore_errors=True)


def test_update_without_sessions_does_not_wait():
    if not (SUPPORTED and shutil.which("ss")):
        print("atlandı (bash/setsid/ss yok)")
        return
    import socket
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    home, env = _sandbox()
    try:
        assert _ctl(dict(env, PARTNER_PORT=str(port)), "sessions").strip() == "0"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_api_conf_new_keys_and_quotes_are_handled():
    text = CTL.read_text(encoding="utf-8")
    assert "SPRINGER_API_KEY" in text and "CORE_API_KEY" in text      # beyaz listede (her platformda)
    if not SUPPORTED:
        print("atlandı (bash/setsid yok)")
        return
    home, env = _sandbox()
    try:
        (home / "partner-bul" / "api.conf").write_text(
            'SPRINGER_API_KEY="sp ring"\nCORE_API_KEY=\'co=re==\'\nNCBI_API_KEY="\nOPENALEX_API_KEY=""\n')
        _ctl(env, "start", "worker")
        environ = Path(f"/proc/{_pid(home, 'worker')}/environ").read_bytes().split(b"\0")
        assert b"SPRINGER_API_KEY=sp ring" in environ                    # çift tırnak atıldı
        assert b"CORE_API_KEY=co=re==" in environ                        # tek tırnak atıldı, '=' korundu
        assert b'NCBI_API_KEY="' in environ                              # tek tırnak karakteri: dokunulmaz
        assert not any(e.startswith(b"OPENALEX_API_KEY=") for e in environ)   # "" boş sayılır
    finally:
        _ctl(env, "stop")
        time.sleep(0.5)
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
