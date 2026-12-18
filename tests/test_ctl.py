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


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
