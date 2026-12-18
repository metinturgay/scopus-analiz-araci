# Kurum sunucusu: kurulum ve yayın iş akışı

Adres: https://ardek.selcuk.edu.tr/partner-bul — CyberPanel / OpenLiteSpeed sunucusu, süreçler
`ardek4026` kullanıcısıyla, her şey `~/partner-bul/` altında. Sunucudaki başka sitelere dokunulmaz.

```
~/partner-bul/
  app/      GitHub deposunun kopyası (main); elle değiştirilmez
  venv/     Python ortamı (requirements.txt)
  bin/      partner-bul-ctl, partner-bul-watchdog (deploy/server'dan kopyalanır)
  jobs/     iş kuyruğu (700); .giden/ gönderilemeyen postalar
  cache/    ortak tam metin önbelleği (700; okunan 2 yıl saklanır)
  logs/     web.log, worker.log, watchdog.log, update.log
  run/      PID'ler, kilitler, watchdog.last, auto-update işareti
  smtp.conf posta hesabı (600) — depoda yok, yalnız sunucuda
  api.conf  isteğe bağlı OpenAlex/NCBI/Springer/CORE anahtarları (600; örnek api.conf.ornek) — depoda yok
```

## Yayın iş akışı

1. Değişiklik yerelde yapılır, testler çalıştırılır (`python tests/test_*.py`).
2. Commit ve `main`'e push.
   - Streamlit Cloud (scopus-twinning.streamlit.app) push'u kendiliğinden kurar.
   - Kurum sunucusu kodu **GitHub'dan çeker**; dosya elle kopyalanmaz:
3. Sunucuda: `~/partner-bul/bin/partner-bul-ctl update`
   - `origin/main` yeni değilse "güncel" der, hiçbir şeyi yeniden başlatmaz.
   - Yeniyse: kodu çeker, `requirements.txt` değiştiyse paketleri kurar, `bin/` betiklerini yeniler,
     web ve işçiyi yeniden başlatır. Süren iş kaldığı yerden devam eder.
   - Bir iş **açık erişim sorgusundaysa** güncelleme o adım bitene kadar ertelenir ("ertelendi" yazar;
     beklemeden: `update --now`). Sorgu 2.000 DOI'lik parçalarla önbelleğe yazıldığından yeniden başlatma
     en çok bir parçayı tekrarlatır; ilerleme `jobs/<id>/meta.json` içinde yüzdeyle görünür.
   - Sitede **açık bağlantı** (açık sekme ya da süren dosya yüklemesi) varsa güncelleme en çok 1 saat ertelenir:
     web yeniden başlayınca yüklenen dosyalar kaybolur (2026-12-18'de 5 CSV'nin 3'ü böyle gitti). İlk erteleme
     `run/update.wait`'e yazılır; 1 saat dolunca bağlantı olsa da güncellenir. Elle yeniden başlatmadan önce
     `partner-bul-ctl sessions` ile bakın (0 olmalı). Açık bırakılmış bir sekme de sayılır.
   - Geçmiş: `logs/update.log`. Sunucudaki kodda elle değişiklik varsa güncelleme durur.
4. Doğrulama: `partner-bul-ctl status` (sürüm, sağlık, kuyruk) ve sitenin kendisi.

**Otomatik yayın (push = canlıya alma, 2026-12-18'den beri açık):** `run/auto-update` dosyası varken bekçi
her çalışmasında (5 dk) `update` dener; push en geç ~5 dk sonra sunucuda olur. Yaptığı güncellemeler
`logs/watchdog.log` ve `logs/update.log`'a yazılır. Bekçi cron'dan çalışmıyorsa otomatik yayın da çalışmaz;
`cat ~/partner-bul/run/watchdog.last` son çalışma zamanını gösterir. Kapatmak: işaret dosyasını silin.
İlk gerçek deneme 2026-12-18: push'tan sonra sunucu ~5 dk içinde kendini güncelledi (2f1f0eb).

`update` `bin/` betiklerini depodakilerle değiştirir: sunucuda betiğe elle bir düzeltme yapıldıysa
commit/push edilmeden bir sonraki güncellemede kaybolur.

## Günlük yönetim

```
partner-bul-ctl status                 # web, işçi, sağlık, kuyruk, çalışan sürüm
partner-bul-ctl restart [web|worker]   # işçi SIGTERM ile durur; süren iş yarıda kalmış sayılmaz
partner-bul-ctl stop worker            # elle durdurma; bekçi bu bileşeni başlatmaz
partner-bul-ctl start worker           # elle durdurma işaretini kaldırır
partner-bul-ctl update [--now]         # GitHub'dan güncelle (açık erişim sorgusu ya da açık oturum varken ertelenir)
partner-bul-ctl sessions               # siteye açık bağlantı sayısı (yeniden başlatmadan önce)
```

## Sıfırdan kurulum

1. `git clone https://github.com/metinturgay/scopus-analiz-araci.git ~/partner-bul/app`
2. `python3 -m venv ~/partner-bul/venv && ~/partner-bul/venv/bin/pip install -r ~/partner-bul/app/requirements.txt`
3. `mkdir -p ~/partner-bul/{bin,jobs,logs,run,cache} && chmod 700 ~/partner-bul/{jobs,cache}`
   `install -m 755 ~/partner-bul/app/deploy/server/partner-bul-* ~/partner-bul/bin/`
4. `smtp.conf`: `smtp.conf.ornek` biçiminde, posta.selcuk.edu.tr'de **üniversite** hesabıyla (CyberPanel'de
   açılan @ardek.selcuk.edu.tr kutusu işe yaramaz: sunucu IP'si üniversite ağ geçidinde engelli). İzin 600.
   Hesap bilgisini sunucu sahibi kendisi yazar; depoya ve sohbete girmez.
5. İsteğe bağlı `api.conf` (`deploy/server/api.conf.ornek` biçiminde, izin 600): `NCBI_API_KEY` NCBI
   isteklerini saniyede 3'ten 8'e çıkarır; `OPENALEX_MAILTO`/`OPENALEX_API_KEY` OpenAlex'e eklenir;
   `SPRINGER_API_KEY` açık Springer/Nature/BMC makalelerinin XML'ini resmî API'den alır; `CORE_API_KEY` okunamayan
   açık makaleleri CORE'daki arşiv kopyasından okur. Dosya kabuk betiği olarak çalıştırılmaz, yalnız bu beş anahtar
   okunur (değerdeki tırnaklar atılır); değişince `partner-bul-ctl restart`. Hepsi boş bırakılabilir; tanımsız
   katman sessizce atlanır. Anahtar alma: Springer https://dev.springernature.com , CORE https://core.ac.uk/services/api
   (ikisi de ücretsiz; hesap kullanıcı tarafından açılır, değerler sohbete/depoya yazılmaz).
6. `~/partner-bul/bin/partner-bul-ctl start`
7. CyberPanel (yönetici): **Websites → ardek.selcuk.edu.tr → vHost Conf**, sona:

   ```
   extprocessor partnerbul {
     type                    proxy
     address                 127.0.0.1:8501
     maxConns                100
     initTimeout             60
     retryTimeout            0
     respBuffer              0
   }

   context /partner-bul {
     type                    proxy
     handler                 partnerbul
     addDefaultCharset       off
   }

   websocket /partner-bul/_stcore/stream {
     address                 127.0.0.1:8501
   }
   ```

8. Bekçi her 5 dakikada bir çalışmalı (çöken bileşeni ve sunucu yeniden başlayınca siteyi açar):
   `*/5 * * * * /home/ardekstats.selcuk.edu.tr/partner-bul/bin/partner-bul-watchdog`
   CyberPanel **Websites → ardekstats.selcuk.edu.tr → Cron Jobs** (süreçlerin kullanıcısı o sitenin).
   Satır **ardekstats** sitesinin altında olmalı: ardek.selcuk.edu.tr altına eklenen satır o sitenin
   kullanıcısıyla (ardek3213) çalışıp hiçbir şey yapmadan çıkıyordu (2026-12-18). Doğrulama:
   `cat ~/partner-bul/run/watchdog.last` 5 dakikada bir güncellenmeli.

## Sorun giderme

- Posta gelmiyor: `logs/worker.log` ("posta … gönderilemedi") ve `jobs/.giden/`. Bekleyen posta 5 dk'da
  bir yeniden denenir, 7 gün sonra silinir. Sunucunun kendi postfix'i kullanılamaz (IP itibar listesinde).
- Site açılmıyor: `partner-bul-ctl status`; sağlık "ok" ise sorun vHost'tadır.
- İş ilerlemiyor: `jobs/<id>/meta.json` içindeki `progress`; 3 kez yarıda kalan iş başarısız sayılır ve
  kullanıcıya hata postası gider.
- Bekçi çalışmıyor (`watchdog.last` eski): önce cron satırının **ardekstats** sitesinde olduğuna bakın.
  Satır doğruysa kilidi bir süreç tutuyor olabilir: `ls -l /proc/$(cat run/web.pid)/fd | grep watchdog.lock`.
  Doluysa `partner-bul-ctl restart` (SSH'tan) kilidi bırakır. 2026-12-18'de bekçinin yeniden başlattığı
  süreçler kilidi devralmıştı; bekçideki her `"$CTL"` çağrısı bu yüzden `9>&-` alır.
- SSH "Connection refused": SSH yalnız kampüs ağından/VPN'den açılır.
