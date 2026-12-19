# Uluslararası Partner Bulucu (scopus-analiz-araci)

Bu dosya, projede çalışacak ajanlar ve geliştiriciler için yazıldı. Kodu değiştirmeden önce okuyun.

## Ne işe yarar

Akademik işbirliği (ör. Horizon Europe Twinning) için ortak aranırken, bir konuda yayın yapmış
**sorumlu yazarları** (corresponding author) e-posta, kurum ve ülkeleriyle listeleyen bir Streamlit sitesi.
Kaynak, kullanıcının kendi kurum hesabıyla Scopus'tan indirdiği CSV dışa aktarımlarıdır.

- Canlı: https://scopus-twinning.streamlit.app/ (Streamlit Community Cloud)
- Depo: https://github.com/metinturgay/scopus-analiz-araci (herkese açık)
- Kurum sunucusu: https://ardek.selcuk.edu.tr/partner-bul (aşağıda "Kurum sunucusu").
- **Yayın iş akışı:** yerelde değişiklik + testler → commit → `main`'e push. Streamlit Cloud push'u
  kendiliğinden kurar. Kurum sunucusu kodu GitHub'dan çeker: `~/partner-bul/bin/partner-bul-ctl update`
  (dosyalar elle kopyalanmaz). **Otomatik yayın açık:** bekçi (cron, 5 dk) `run/auto-update` varken
  güncellemeyi kendisi yapar; push en geç ~5 dk sonra sunucudadır. Açık erişim sorgusu süren bir iş varsa
  güncelleme o adım bitene kadar ertelenir.
  Ayrıntı ve sıfırdan kurulum: [deploy/server/README.md](deploy/server/README.md).
  Push = canlıya alma; yalnız kullanıcı isteyince commit/push yapılır. `.streamlit/config.toml` değişikliği uygulama yeniden
  başlayınca okunur.
- Uygulama 2026-12'ye kadar "Twinning Partner Finder" adını taşıyordu; ad bilinçli olarak
  "Uluslararası Partner Bulucu" yapıldı. Twinning artık yalnız ülke seçiminde hazır bir listedir.

## Dosyalar

| Dosya | Görev |
|---|---|
| `app.py` | Yalnız arayüz. Üç sekme: **1. Scopus'ta ara** (sorgu hazırlayıcı), **2. CSV'yi yükle ve analiz et**, **3. Diğer yazarlar (tam metin)** ("Yeni" rozetli). Kenar çubuğundaki ülke filtresi ve liste ayarları 2. ve 3. sekmede ortaktır. |
| `scopus_parser.py` | CSV okuma, yazışma adresi ayrıştırma, yazar eşleştirme, ülke normalizasyonu, tekilleştirme. Streamlit'e bağımlı değildir. |
| `scopus_query.py` | Anahtar kelimelerden Scopus gelişmiş arama sorgusu ve sonuç bağlantısı üretir. |
| `fulltext.py` | 3. sekme: OpenAlex açık erişim sorgusu, kibar indirici, PDF/XML/dergi sayfasından e-posta ayıklama ve yazara bağlama. Streamlit'e bağımlı değildir. |
| `sources.py` | Ek resmî API katmanları: PubMed üstverisi (`db=pubmed`), Springer OpenAccess XML, CORE v3 tam metni. Ağ `Net` sınıfından geçer (testlerde sahte). |
| `author_enrich.py` | Yazar odaklı çapraz arama: e-postası bilinmeyen hedef yazarlar için ORCID ve yazarın diğer açık yayınları (PubMed/PMC). |
| `report.py` | Kişi listesinin süzülmesi (`build_people`), ön süzgeç (`eligible_dois`), verim puanı (`paper_scores`), Excel (`to_excel`), siteler arası sıralama. Arayüz ve işçi ortak kullanır. |
| `jobs.py`, `worker.py`, `mailer.py` | Sunucu modu: iş kuyruğu, arka plan işçisi, e-posta (aşağıda "Kurum sunucusu"). |
| `completion.py` | Elle tamamlama: e-postayla gelen Excel + kaydedilen PDF'ler → güncel Excel (CSV gerekmez). |
| `cache.py` | Ortak tam metin önbelleği (SQLite; yalnız kurum sunucusunda, aşağıda "Ortak önbellek"). |
| `deploy/server/` | Sunucu betikleri (`partner-bul-ctl`, `partner-bul-watchdog`) ve kurulum/yayın kılavuzu (`README.md`). |
| `tools/elsevier_api_test.py` | Elsevier API anahtarı erişim testi (aşağıda). |
| `tests/test_*.py` | Uydurma verilerle birim testleri (parser, query, report, fulltext, sources, author_enrich, server, cache, completion, app, ctl, api_tool); dış ağ kullanmaz (Keep-Alive testi yerel bir HTTP sunucusu açar). `test_ctl` gerçek denetimi yalnız Linux'ta yapar (bash + setsid; Windows'ta atlanır). |
| `.streamlit/config.toml` | Dosya başına yükleme sınırı (`maxUploadSize = 500` MB). |

## Çalışma mantığı (2. sekme)

```
yüklenen CSV'ler
  -> read_scopus_csv      yalnız NEEDED_COLUMNS (8 sütun) okunur; özet/kaynakça belleğe alınmaz
  -> combine_exports      dosyalar birleşir; aynı makale (EID, yoksa DOI, yoksa başlık) bir kez kalır
  -> extract_contacts     her makale için:
       parse_correspondence  "Correspondence Address" kişi bloklarına bölünür
       parse_authors         Authors + Author full names + Authors with affiliations hizalanır
       match_author          bloktaki ad yazar listesindeki kişiyle eşleştirilir
     sonuç: her (makale, e-posta) çifti bir satır
  -> app.py filtreleri    ülke modu, Türkiye hariç, eşleşmeyenleri gizle
  -> deduplicate          her e-posta tek satır; makale sayısı, son makale, Scopus profil bağlantısı
  -> to_excel             "Kişiler" + "Ülke Özeti" sayfaları
```

Temel kural: **e-posta yalnız yazışma adresinde bulunur ve kendisinden hemen önce yazılan kişiye aittir.**
Biçim: `A. Ad; Adres; email: a@x.org; B. Ad; Adres; email: b@y.org`. Birden çok sorumlu yazar olabilir;
her biri kendi e-postasını alır.

Eşleştirme (`match_author`) ve güven etiketi (`Eşleşme` sütunu):
- **Kesin:** soyadı (aksan, tire, boşluk farkı yok sayılarak) ve ilk harf aynı. Aynı soyadlı birden çok
  yazarda tüm baş harflere bakılır.
- **Olası:** bileşik soyadı ("Shah" ↔ "Hassan Shah", tam kelime olarak) ya da küçük yazım farkı
  (difflib oranı ≥ 0,85, tek aday).
- **Yalnız yazışma adresi:** eşleşme yok; kişi yazışma adresindeki ad ve adresle listelenir.
  E-posta hiçbir durumda atılmaz.
- Bilinçli olarak yapılmayanlar: soyadının başka bir kelimenin içinde aranması (eski kodda "Ali",
  "King Khalid" içinde eşleşiyordu) ve baş harfi tutmayan aynı soyadlı kişiye e-posta verilmesi
  ("B.J. Rao" ≠ "Rao, V.L.").

Ülke: önce yazışma adresinin sonundan (`country_from_address`), olmazsa yazarın kurumundan, o da yoksa
e-posta ülke uzantısından (`country_from_email`). Scopus yazımları tek ada çevrilir (`canonical_country`:
Russian Federation → Russia, Viet Nam → Vietnam, Türkiye → Turkey…). "Türkiye hariç" modu ülkesi Turkey
olanları ve `.tr` ile biten tüm e-postaları çıkarır.

Önbellek: `analyse()` sonucu dosya grubu anahtarıyla (ad, boyut, yükleme kimliği) saklanır; filtre
değişince yeniden okunmaz.

**"Analiz et" düğmesi (2026-12-18, kullanıcı isteği):** dosyalar yüklenirken analiz yapılmaz. Kutunun altında
**sunucuya gerçekten ulaşan** dosyalar (ad, boyut) listelenir; kullanıcı hepsi bitince "Analiz et"e basar
(`st.session_state["analysed_key"]`). Analizden sonra dosya eklenir/çıkarılırsa analiz geçersiz olur
("Dosyalar değişti"), metrikler ve sunucu formu kaybolur. Analizden sonra "Analiz edilen dosyalar" tablosu
dosya başına makale sayısını gösterir (`stats["per_file"]`, yükleme kimliğine göre), sunucu formu
"Gönderilecek dosyalar" satırını. Gerekçe: canlıda 5 CSV yüklenirken site yeniden başladı; tarayıcı kutusu 5 dosya
gösterirken sunucuda yalnız sonradan yüklenen 2'si vardı ve iş 2 dosyayla gidecekti. Streamlit yüklenen dosyayı
süreç belleğinde tutar: web yeniden başlayınca kaybolur, kutuda görünmeye devam eder.

## Scopus'ta ara sekmesi (1. sekme)

Site Scopus'a **kendisi bağlanmaz**. Sorguyu hazırlar, sonuç bağlantısını verir; kullanıcı kendi kurum
girişiyle CSV'yi indirir ve 2. sekmeye yükler.

- Bağlantı biçimi (oturum kimliği gerekmez, kurum oturumuyla doğrulandı):
  `https://www.scopus.com/results/results.uri?sort=plf-f&src=s&sot=a&sdt=a&s=<sorgu>&origin=searchadvanced`
- Scopus'ta `AND NOT` en düşük öncelikli işleçtir: "A AND NOT B AND C" = "A AND NOT (B AND C)".
  Bu yüzden dışlama daima sorgunun **sonunda** durur (`build_query`, `with_years`).
- `AFFILCOUNTRY` için Scopus'un kendi ülke adları kullanılır (`scopus_country_name`: Russia →
  "Russian Federation" vb.).
- Scopus CSV dışa aktarımı en fazla 20.000 kayıt alır; daha büyük aramalar için yıl yıl bağlantı verilir.
- Dışa aktarmada **"Truncate to optimize for Excel" kapalı olmalı**; açıkken yazışma adresinin sonundaki
  e-posta kesiliyor (gerçek veride "email: cui" gibi kesik kayıtlar görüldü; ayrıştırıcı bunları atar).

## Tam metin sekmesi (3. sekme)

Scopus yalnız sorumlu yazarın e-postasını verir; birçok dergi diğer yazarlarınkini de makalede basar.
Bu sekme 2. sekmede yüklenen makalelerden **yalnız açık erişimli** olanların tam metnini okur.

```
DOI'ler -> eligible_dois (ön süzgeç, ağ isteği yok; aşağıda)
        -> lookup_open_access (OpenAlex, 100'lük partiler, 4 iş parçacığı, toplam ≤8 istek/sn)
           -> aynı anda PubMed Central: NCBI ID dönüştürücü (200 DOI/istek); ikisi bitince efetch JATS
              (POST, 100 makale/istek; düşen parti 25'lik parçalarla kurtarılır),
              e-postalar oa[doi]["pmc_emails"] içine; PMC'deki makale açık sayılır
  açık erişim -> process_paper:  pmc_emails doluysa ağ isteği yok -> PDF (en çok 4 bağlantı, sıralı)
                                  -> PDF bağlantısı yoksa dergi sayfası (citation_author_email etiketleri)
               engellenirse     -> "Tarayıcıda açın": kullanıcı bağlantıyı kendi tarayıcısında açar,
                                   PDF'i kaydedip sekmeye yükler; makale PDF'teki DOI'den (yoksa başlıktan) bulunur
  kapalı      -> hiç indirilmez
e-postalar -> assign_owner (ad ipucu "a@x (A. Smith)", JATS yazar etiketi, kullanıcı adında soyadı/ad)
           -> fulltext_contacts: o makale için Scopus'ta olmayan adresler, Eşleşme =
              "Tam metin: yazara bağlandı" ya da "Tam metin: yazar belirsiz", Kaynak sütunu
```

- **PMC yolu (2026-12-18):** Europe PMC `fullTextXML` yanıt vermiyordu; NCBI'nin resmî API'leri kullanılır.
  NCBI web sayfaları robots.txt ile kapalıdır, yalnız iki API uç noktası (idconv, efetch) NCBI kullanım
  koşuluyla (saniyede ≤3 istek, `tool` adı; e-posta parametresi gönderilmez) çağrılır; ncbi/europepmc PDF
  bağlantıları hiç denenmez. Ölçüm (10.173 DOI'lik iş): 767 makale PMC'de, 82 istek / ~3,5 dk; 346'sı
  MDPI kuyruğundan çıktı; eski yolda engellenen 211 makale e-posta verdi; e-posta sayısı PDF ile aynı.
- **Ön süzgeç (2026-12-18, `report.eligible_dois`):** yeni adres veremeyeceği bilinen makaleler açık erişim
  sorgusuna ve okumaya hiç girmez: (a) ülke seçiminde tüm yazarlarının ülkesi bilinen ve hiçbiri seçilen ülkede
  olmayan, (b) Türkiye hariç modunda tüm yazarları Türkiye adresli, (c) hedef ülkelerdeki yazarlarının hepsinin
  e-postası zaten bilinen (yazışma adresi ya da yazar kimliği haritası) makale. Ülkesi belirsiz yazarı olan ve
  yazar listesi olmayan makale **tutulur** (güvenli taraf). Ülke, tam metin satırına verilecek ülkeyle aynı yoldan
  bulunur (yazarın kurumu); hızlı okuyucu (`_ids_and_countries`, kurum sonunun son üç parçasıyla önbellekli)
  gerçek 7.345 makalede `parse_authors` ile birebir aynı sonucu verdi, ~0,1 ms/makale. Bilinen kayıp: ülkesi
  e-posta uzantısından gelecek "yazar belirsiz" adresler (çok nadir). İşçide her iş açıktır (`meta["prefilter"]`
  yoksa açık sayılır), sonuç postasında elenen sayı nedenleriyle yazılır; 3. sekmede "Yalnız seçilen
  ülke/e-postasız yazarı olan makaleleri sorgula" düğmesiyle (varsayılan açık). Süzgeç değişince yalnız henüz
  sorulmamış DOI'ler için "Kalan N makaleyi sorgula" çıkar; önceki sonuçlar kalır. Ölçüm (yereldeki 3 gerçek
  CSV, 7.174 DOI): 5 AB ülkesi seçiliyken 963 DOI kaldı (-%87), Türkiye hariç -%8, tüm dünya -%7.
- **Yazar kimliği → e-posta (2026-12-18):** `known_author_emails` güvenilir eşleşmelerden (Kesin, Olası, "Tam
  metin: yazara bağlandı") Scopus Yazar ID → e-posta çıkarır; birden çok kimliğe bağlanan adres (ortak
  laboratuvar adresi) hiçbirine yazılmaz, aynı kimliğin adreslerinden en güvenilir/en yeni seçilir. Bu kimlikler
  verim puanından ve ön süzgeçten düşülür. Kurum sunucusunda ortak önbellekteki `author_email` tablosu da
  okunur: başka bir işte bilinen yazar ortak yazar olarak geçince satırı ağ isteği atmadan eklenir (Eşleşme
  "Önceki makale: Scopus Yazar ID", Kaynak "Önceki makaleden (Scopus Yazar ID)", ülke/kurum bu makaledeki
  kurumundan). İşçi her işin sonunda, 3. sekme sorguda ve yeni tam metin satırlarında güvenilir eşleşmeleri
  yazar; önbellekten türetilen satırlar yeniden yazılmaz (saklama süresini uzatmasın). Aynı CSV ikinci kez
  gelince tam metinden bulunan adres bu kez yazar kimliğinden gelir (aynı kişiler, Kaynak farklı).
- **PDF bağlantı sırası:** `_oa_info` OpenAlex konumlarını sıralar: önce açık arşivler (kaynak türü
  "repository" ya da `REPOSITORY_HOSTS`: zenodo, HAL, arXiv, bioRxiv, medRxiv, OSF…; NCBI/EuropePMC hariç),
  sonra diğer yayıncılar, en son `HARD_HOSTS` (ScienceDirect, Wiley, T&F, Springer link, doi.org).
  `process_paper` aynı sırayı eski önbellek kayıtlarına da uygular ve en çok 4 aday dener; robots.txt'si
  2 sn'den uzun bekleten site (arXiv 15 sn, `slow_host`) adaylarda sona alınır ki 24 iş parçacığı onun sırasında
  beklemesin. Tarayıcı bağlantısı (`browser_link`) da ilk adaydır. `_oa_info` ayrıca `pmid` saklar (eski önbellek
  kayıtlarında yok: `.get("pmid", "")`).
- **Sıralama:** `report.prioritize` — PMC'den hazır gelenler önce, sonra Scopus'ta e-postası bilinmeyen
  yazar sayısına göre katmanlar (≥6, 3-5, 1-2, 0), her katman siteler arasında dağıtılır.
- **Kibarlık kuralları (değiştirmeyin):** aynı siteye aynı anda tek istek ve en az 1 sn ara (robots.txt
  `Crawl-delay` daha uzunsa o; 30 sn'yi aşarsa site okunmaz — arXiv 15 sn ister), robots.txt'ye
  uyulur, 403/429 ve bot doğrulama sayfası (PDF yerine HTML) "engellendi" sayılır ve **aşılmaya çalışılmaz**.
  **Yönlendirmeler** (ör. doi.org → yayıncı) urllib'e bırakılmaz, en çok 5 adım tek tek izlenir: her
  adımın sitesine kendi robots.txt'si, Crawl-delay'i, kilidi, 1 sn arası ve erken bırakma durumu uygulanır
  (önceden hepsi doi.org adına işliyordu). robots.txt'nin kendi yönlendirmesi (http→https) de izlenir.
  Kullanıcının tarayıcısı otomatik sürülmez; tamamlama elle açma + PDF yükleme ile yapılır. Abonelikli
  makaleler kurum lisansı gereği toplu indirilmez (kurumun IP aralığı engellenebilir).
- **Erken bırakma (2026-12-18, kullanıcı kararı):** bir sitede ilk 30 denemenin %10'undan azı başarılıysa
  o sitenin kalan makaleleri istek atılmadan "tarayıcıda açın" listesine geçer (`SKIPPED_REASON`,
  indirici başına; sonuç postasında bırakılan siteler sayılarıyla yazılır). Gerekçe: 48.941 DOI'lik işte
  doi.org (1.897) ve ScienceDirect (1.398) makalelerinde başarı ~%6 iken saatler harcanıyordu. Bedeli bu
  sitelerdeki ~%6'lık kısım. Denenmeyen makale önbelleğe yazılmaz; sonraki iş site başına ~30 deneme
  yapıp yine bırakır (bilinçli: site açılmışsa fark edilir; maliyeti küçük). Başarı sayımı makalenin
  sonucuna göre değil, indirme yanıtına göredir: HTML dönen ama makale sayfası olmayan yanıt da başarısızdır.
  Site makaleleri sırayla dağıtıldığından bir sitenin 30 denemeye ulaşması birkaç dakika sürer.
  Ek kural (`GIVE_UP_ZERO_AFTER = 10`): ilk 10 denemenin hiçbiri başarılı değilse 30 beklenmez.
  `give_up_after=0` ikisini de kapatır.
  Sayaç yönlendiren siteye değil **son ulaşılan siteye** yazılır (engelleyen bir yayıncı yüzünden tüm doi.org
  bağlantıları bırakılmaz). robots.txt reddi sayılmaz (bellek içi kural; sayılsaydı neden "denenmedi"ye döner
  ve 30 günlük önbellekten düşerdi). Sayaç okumaları kilit altındadır. Geçici hata yeniden denemesinde
  (3. sekme düğmesi ve işçinin "Yeniden deneme" turu) sayaçlar `reset_give_up()` ile sıfırlanır; robots.txt
  bilgisi ve bekleme süreleri korunur.
- **Elle tamamlama (2026-12-18):** okunamayan makaleler (sekmede ve Excel'in "Okunamayan Makaleler"
  sayfasında) e-postası bilinmeyen yazar sayısına göre sıralıdır (`E-postasız Yazar`); Excel'de bağlantılar
  tıklanır. Sunucu Excel'i gizli `_yazarlar` sayfasında bu makalelerin yazar listelerini taşır; 3. sekmedeki
  "E-postayla gelen Excel'i tamamla" bölümü Excel + PDF'lerle, CSV yüklemeden yeni adresleri yazarlara bağlayıp
  güncel Excel verir (`completion.py`; listede olan adres eklenmez, yeni satırlara kenar çubuğunun ülke
  süzgeci uygulanır). **Satır biçimi** (her e-posta tek satır mı) kenar çubuğundan değil Excel'den okunur
  (`Makale Sayısı` sütunu varsa tek satır); yoksa biçimler uyuşmadığında yeni satırların makale bilgisi
  sessizce boş kalıyordu. Ek 20 MB'ı aşarsa önce `_yazarlar` çıkarılır.
- Paralellik siteler arasındadır (24 iş parçacığı — 2026-12-18'de 8'den çıkarıldı; makaleler
  `_interleave_by_host` ile siteler arasında dağıtılır; aynı siteye yine tek istek ve ≥1 sn ara). İndirici
  urllib yerine **Keep-Alive'lı urllib3 havuzu** kullanır (`pooled_opener`; yönlendirme ve yeniden deneme kapalı,
  hatalar urllib biçimine çevrilir: 4xx/5xx HTTPError, zaman aşımı TimeoutError, bağlantı URLError; küçük
  yönlendirme/hata gövdeleri okunup bağlantı havuza döner). Testler `opener=` ile sahte ağ verir. Yerelde
  urllib3 1.26, sunucuda 2.8; testler ikisinde de geçti. Streamlit Cloud belleği düşük: 24 eşzamanlı indirme
  en kötü durumda 24 × 30 MB tutabilir (PDF'ler genelde birkaç MB). Tek indirme 45 sn'yi aşarsa kesilir. Geçici hatalar ("bağlantı hatası", "zaman aşımı",
  "sunucu hatası", "PDF okunamadı") düğmeyle yeniden denenir; erişim reddi ve bot doğrulaması denenmez.
- **PDFium iş parçacığı güvenli değildir:** `pdf_text` tek bir kilitle çalışır. Kilitsiz paralel kullanım
  süreç içi durumu bozuyor ve süreç yeniden başlayana kadar geçerli PDF'ler de "Data format error" ile
  açılmıyordu (2026-12-18'de yaşandı).
- Sonuçlar `st.session_state["fulltext"]` içinde DOI başına tutulur; dosyalar değişince sıfırlanır.
  İndirilen dosyalar diske yazılmaz.
- **Okuma arka plan işidir** (2026-12-18): "Okumayı başlat" sıradaki tüm makaleleri bir iş havuzuna verir,
  sonuçlar bitikçe `results`'a yazılır. İlerleme bir `st.fragment(run_every=2)` ile güncellenir; liste
  20 sn'de bir ve iş bitince tüm sayfa yeniden çalışarak güncellenir. "Durdur" sıradakileri iptal eder;
  o an inen (en çok 8) makale yine biter ve sonucu kaydedilir. Sayfa 90 sn yoklamazsa (sekme kapandı)
  iş kendiliğinden durur. Kullanıcı tur sayısı girmez.
- Buna bağlı Streamlit dersleri: etiketi değişen düğmeye sabit `key` verilir (yoksa "Okumayı başlat (52)"
  tıklanırken sayı 49'a düşünce tıklama kaybolur). Excel `download_button(data=lambda: ...)` ile yalnız
  tıklanınca üretilir; bu yüzden `streamlit>=1.54`.
- **Büyük veri (2026-12-18 canlı çöküş):** 5 CSV / ~650 MB, 3. sekmede 48 bin makale okunurken uygulama
  çöktü ("Oh no. Error running app"). 150 bin makale + 48 bin sonuçla yapılan benzetimde her 20 sn'lik
  yenileme ~115 sn iş çıkarıyordu (`fulltext_contacts` tüm makaleleri baştan ~25 sn, `deduplicate` ~89 sn);
  yenilemeler üst üste biniyor, genel `st.cache_data` her seferinde yeni tablo biriktiriyordu. Çözüm:
  `deduplicate` vektörel (çıktı eskisiyle hücre hücre aynı, ~6 kat hızlı), yeni kişi satırları artımlı
  (`_new_contacts`: yalnız sonucu değişen makaleler; değişiklik yoksa 0,03 sn), kişi listesi oturumda tek
  kopya (`people_for`), yenileme aralığı liste hesap süresinin 4 katına kadar uzar, "Türkiye hariç" vektörel.
  Kodu değiştirirken büyük veride ölçün: gerçek dosyayı DOI/EID'ye ek yaparak çoğaltmak yeterli.
- Ölçüm (Ali Hoca dosyası, 2026-12-18): 151 DOI'nin 83'ü açık erişim; 39'u otomatik okundu, 44'ü tarayıcıya
  kaldı (bot doğrulaması 16, 403 15, robots.txt 7, bağlantı 4…); Scopus'taki ~129 e-postaya 26 yeni eklendi,
  19'u yazara bağlandı. Kazanç yayıncıya göre çok değişir (MDPI ve bazı küçük dergiler yüksek; Springer,
  Wiley, T&F neredeyse sıfır).
- Streamlit notu: sekmelerden biri `st.stop()` çağırırsa sonraki sekmeler hiç çizilmez; bu yüzden sekmeler
  fonksiyon olarak yazılıp `return` ile çıkar. Sekme adındaki "1." Markdown'da liste sayılır, `1\\.` yazılır.

## Ek kaynak katmanları (2026-12-18, `sources.py`, `author_enrich.py`)

Tam metin okumasından sonra adresi hâlâ bilinmeyen yazarlar için yalnız **resmî, açık API'ler**; hiçbir
kapalı makale indirilmez, bot doğrulaması aşılmaz, anahtarlar yalnız ortam değişkeninden okunur ve günlüğe/
nota yazılmaz (Springer anahtarı URL'de durduğu için URL hiç yazılmaz). Anahtarı tanımsız katman sessizce atlanır.

```
lookup_open_access (pmid de saklanır: OpenAlex ids.pmid, yoksa NCBI idconv)
  -> add_oa_layers  PubMed üstverisi: PMID'li ve PMC'den adres gelmemiş TÜM makaleler (kapalılar dahil);
                    efetch db=pubmed POST, 200 PMID/istek, düşen parti 50'lik parçalarla; Affiliation içindeki
                    adres, tek yazara aitse onun adıyla -> oa[doi]["pubmed_emails"]. Eski önbellek kaydında
                    "pmid" anahtarı yoksa OpenAlex'ten (select=doi,ids) tamamlanır.
                    Springer (SPRINGER_API_KEY): Springer/Nature/BMC önekli ya da bağlantılı açık makaleler,
                    JATS uç noktası, 20 DOI'lik OR sorgusu, ≤1,5 istek/sn; 401/403/429'da adım durur.
                    -> oa[doi]["springer_emails"] (None: Springer'de yok)
  -> okunacaklar    needs_reading(info) = açık erişim YA DA pubmed_emails dolu (işçi, 3. sekme, önbellek, sıralama)
  -> process_paper  kapalı + pubmed_emails -> ST_OK "PubMed üstverisi" (hiçbir istek yok); açık: PMC, Springer,
                    PDF, dergi sayfası
  -> apply_core     (CORE_API_KEY) otomatik okunamayan AÇIK makaleler, işte yalnız hâlâ hedef yazarı olanlar;
                    Bearer, 10 DOI/istek, ≤0,5 istek/sn; fullText'in ilk 15.000 + son 10.000 karakteri (kaynakça
                    ortası okunmaz); 429'da Retry-After ≤120 sn bir kez beklenir, sonra/401/403'te durur
  -> add_metadata_emails  PubMed adresleri PDF/PMC sonucuna ve engellenen makaleye de eklenir (engellenen
                    makalenin durumu değişmez: kullanıcı yine tamamlayabilir)
  -> enrich_authors (iş seçeneği enrich_authors, varsayılan açık; 3. sekmede "4 · Yazar odaklı arama" düğmesi,
                    en çok 3.000 yazar; sunucuda 20.000)
       hedef: süzgeçteki ülkelerde (belirsiz dahil) e-postası bilinmeyen benzersiz Scopus yazarı; çok makalesi
              olan ve ilk/son yazar önce
       A) OpenAlex: yazarın son 2 makalesinin yazar listesi, soyadı + ilk harf ile TEK aday -> OpenAlex kimliği, ORCID
          (iki makale farklı kişiye çıkarsa kullanılmaz)
       B) ORCID pub API /v3.0/{orcid}/email (anonim, ≤8 istek/sn, iş başına ≤10.000; 503'te bir kez daha;
          401/403/429'da durur) -> Eşleşme "Çapraz yayın: ORCID", Kaynak "ORCID"
       C) OpenAlex author.id (25 yazar/istek), has_pmid, son 7 yıl, işin kendi makaleleri hariç, yazar başına en
          yeni 3 makale -> PubMed üstverisi, olmazsa PMC XML; adres yalnız o makalede adı hedefle aynı olan yazara
          aitse -> "Çapraz yayın: yazara bağlandı", Kaynak "Yazarın diğer açık yayını (PMC/PubMed)"
       listede başka birine ait adres verilmez; aynı adres iki yazara çıkarsa hiçbirine verilmez. Bulunanlar
       author_email'e (2 yıl), adresi çıkmayan ORCID/OpenAlex kimlikleri `seen` tablosuna (30 gün) yazılır.
       Tüm adımlardan geçip adresi kesin çıkmayan yazar ayrıca Scopus Yazar ID'siyle (`seen` kind "author", 30 gün)
       yazılır ve hedef listesi bunlar ÇIKARILDIKTAN SONRA sınırlanır (2026-12-19 düzeltmesi: önceden aynı CSV
       yeniden gelince aynı 20.000 yazar seçiliyor, OpenAlex eşleştirmesi boşa tekrarlanıyordu). Sonucu eksik kalan
       yazar (OpenAlex partisi düştü, ORCID sınırı/durma, kırpık yayın listesi) yazılmaz. Postada atlanan sayı yazar.
```

- **Eski engel kaydı (`usable_cached`):** önbellekten gelen 30 günlük ST_BLOCKED kaydı, oa bilgisinde artık
  `pmc_emails` ya da `springer_emails` doluysa kullanılmaz; makale yeniden işlenir (ağ isteği yok), ST_OK olur ve
  önbellek güncellenir. Yoksa sonradan eklenen Springer anahtarının bulduğu adresler eski kayıt yüzünden atlanırdı.
  Boş liste ([]) yeni adres getirmediği için eski kayıt kalır. İşçi ve 3. sekme aynı kuralı kullanır.
- **Kırpılan yazar sorgusu:** 25 yazarlık OpenAlex sorgusu 200 makalede kırpılırsa (`meta.count` > dönen), 3 makalesi
  çıkmayan yazarlar ikiye bölünerek, en sonunda tek tek yeniden sorulur; tek başına da kırpık kalan ya da isteği
  düşen yazar `seen`'e yazılmaz (30 gün dışlanmasın). PMC partileri arasında da durdurma denetimi yapılır.
- Kaynak sütunu artık katmanı gösterir: "PubMed Central XML", "PubMed üstverisi", "Springer OpenAccess XML",
  "CORE tam metni"; PDF/dergi sayfası yine "Makale tam metni". İki çapraz eşleşme `TRUSTED_MATCHES` içindedir
  (yazar kimliği haritasına girer) ama `_MATCH_RANK`'te Scopus satırlarından ve tam metin eşleşmesinden sonra gelir.
- **Adım süreleri (`StepClock`):** işçi her adımın süresini (açık erişim sorgusu, PubMed üstverisi, Springer, tam
  metin okuma, yeniden deneme, CORE, yazar eşleştirme, ORCID, yazarın diğer yayınları) iş klasöründeki
  `timings.json`'da yeniden başlatmalar boyunca toplar, `logs/worker.log`'a "iş X: ORCID adımı N sn" diye yazar ve
  postada "Adım süreleri" satırı verir. Postadaki toplam süre **gönderimden bu yana** (sıra ve yeniden başlatmalar
  dahil); önceden son yeniden başlatmadan sonrasını sayıyordu (5 CSV'lik işte "119 dk" yazdı, gerçek ~3 sa 4 dk).
  "Tam metinden gelen yeni e-posta" yalnız tam metin katmanlarıdır; yazar odaklı arama çalıştıysa ayrıca "Toplam
  yeni e-posta" satırı yazılır (önceden ORCID/diğer yayınlar "tam metin" sayısına karışıyordu).
- Sonuç postası: kaynak başına yeni adres sayısı ("Kaynaklara göre yeni e-posta", bir adres ilk geldiği kaynağa),
  kapalı makalelerin PubMed'den adres veren sayısı, yazar odaklı arama özeti, Springer/CORE/ORCID durma notları.
- **Okunamayan Makaleler** (Excel ve 3. sekme) tüm katmanlardan sonra güncel yazar kimlikleriyle süzülür: hedef
  ülkelerde e-postası bilinmeyen yazarı kalmayan makale listeye girmez (postada sayısı yazılır).
- Ölçüm (yereldeki 2 gerçek CSV'den 400 makalelik örnek, adresler yazdırılmadan): 384'ü OpenAlex'te, 64'ünde PMID;
  PubMed kaydı 35 makalede 66 adres verdi, 30'u Scopus'ta yoktu (14'ü kapalı makalelerden). Örnekteki 1.275
  ORCID'li yazardan sorulan 80 profilin 14'ünde (%17,5) herkese açık adres vardı.
- **Gerçek sorgu (18.12.2026, sunucuda, anahtarlarla; süren 5 CSV'lik işin DOI'leri):** Springer adayı 1.245;
  ilk 60'ı 3 istekte 7,4 sn, 27'si Springer'in açık erişim setinde, 27'sinde adres, 82 adres, hepsi yazara bağlı.
  Bulunmayanlar tek tek sorulunca da yoktu (doi.org / Research Square kopyası): OR sorgusu kayıp vermiyor.
  **Springer, sorgudaki hiçbir makale yoksa boş sonuç yerine HTTP 404 döndürür**: 404 "yok" sayılır (yoksa bu DOI'ler
  her işte yeniden sorulurdu). CORE: okunamayan açık makale 5.843; ilk 40'ı 4 istekte 7,5 sn, 7'si adres verdi (10
  adres). CORE bazı kayıtlarda boş `fullText` döndürür (atlanır); yanıt alanları `results`, `totalHits`, `doi`,
  `fullText`. Kotalar bilinmiyor: 429/403 gelirse adım durur ve postaya not düşülür.
- ORCID koşulları: ticari olmayan kullanım, kaydı sürekli yoklamamak (30 günlük `seen` bunun için), adresler toplu
  e-posta için kullanılmaz (arayüzdeki kişisel veri uyarısı geçerli).
- İşçide urllib3 günlüğü ERROR düzeyindedir: bozuk başlıklı yayıncı yanıtları (NoBoundaryInMultipartDefect) her
  seferinde yığın dökümü yazıyordu; istek zaten sürüyordu.

## Kurum sunucusu (sunucu modu, 2026-12-18)

Aynı kod iki yerde çalışır. `PARTNER_JOBS_DIR` tanımlı değilse (Streamlit Cloud) davranış değişmez.
Tanımlıysa 2. sekmede **"Sunucuda işle, sonucu e-postayla al"** bölümü çıkar: CSV'ler iş klasörüne yazılır,
tarayıcı kapansa da `worker.py` işi yürütür, tam Excel (Kişiler, Ülke Özeti, Okunamayan Makaleler, gizli
`_yazarlar`) e-postayla gider. Kullanıcı okunamayanları 3. sekmede bu Excel'le, CSV yüklemeden tamamlar.

- Adres: https://ardek.selcuk.edu.tr/partner-bul (OpenLiteSpeed vekil bağlamı → 127.0.0.1:8501, websocket
  `/partner-bul/_stcore/stream`). Süreçler `ardek4026` kullanıcısıyla, `~/partner-bul/{app,venv,jobs,logs,run,bin}`.
  Yönetim: `~/partner-bul/bin/partner-bul-ctl start|stop|restart|status [web|worker]`; bekçi
  `partner-bul-watchdog` CyberPanel Cron Jobs'tan her 5 dk (ardekstats sitesi altında; `run/watchdog.last`
  son çalışmayı gösterir). Cron satırı **ardekstats** sitesine eklenmeli: CyberPanel'de her site kendi Linux
  kullanıcısıyla çalışır, ardek.selcuk.edu.tr altına eklenen satır `ardek3213` olarak boşa çalışıyordu.
- **Bekçi kilidi (2026-12-18 hatası):** bekçi `flock` kilidini 9 numaralı tanımlayıcıda tutar. Başlattığı
  web/işçi bu tanımlayıcıyı devralırsa kilit hiç bırakılmaz ve bekçi bir daha çalışmaz (otomatik güncelleme
  sonrası 2 saat böyle kaldı). Bu yüzden bekçideki her `"$CTL"` çağrısı `9>&-` alır; bekçiye yeni bir
  başlatma çağrısı eklerken bunu unutmayın. Doğrulama: `ls -l /proc/$(cat run/worker.pid)/fd | grep watchdog.lock`
  boş olmalı.
- **Güncelleme GitHub'dan:** `~/partner-bul/app` depo kopyasıdır (herkese açık depo, anahtar yok).
  `partner-bul-ctl update` `origin/main`'i çeker; değişiklik varsa `requirements.txt` değiştiyse paketleri
  kurar, `deploy/server/*` betiklerini `bin/`'e kopyalar, web ve işçiyi yeniden başlatır (süren iş kaldığı
  yerden sürer). Bir iş açık erişim sorgusundaysa güncelleme o adım bitene kadar ertelenir (`--now` ile
  beklemeden). Sitede açık bağlantı varsa (`ss`, web portuna kurulu TCP bağlantısı: açık sekmenin websocket'i,
  süren yükleme) güncelleme en çok 1 saat ertelenir (`run/update.wait`; `PARTNER_UPDATE_WAIT`), sonra yine yapılır.
  Elle `restart` öncesi `partner-bul-ctl sessions` 0 olmalı (Claude da önce buna bakar). `update` `bin/`'i
  depodakiyle ezer: sunucuda betiğe elle yapılan düzeltme commit edilmezse
  sonraki güncellemede kaybolur. `logs/update.log` geçmişi tutar. Sunucuda elle değişiklik varsa güncelleme durur. Açık erişim sorgusu
  2.000 DOI'lik parçalarla önbelleğe yazılır (`cached_lookup`); yarıda kalan sorgu yalnız kalan parçaları sorar.
- E-posta: **kimlik doğrulamalı SMTP** (posta.selcuk.edu.tr:587, STARTTLS). Sunucunun kendi postfix'i
  KULLANILAMAZ: mailgateway.selcuk.edu.tr bu IP'yi reddediyor (`550 … blocked using TrendAI Email Reputation
  Services`, 18.12.2026; ters DNS de yok) ve sendmail reddi sonradan bildirdiği için posta sessizce kaybolur.
  Hesap bilgisi yalnız sunucuda `~/partner-bul/smtp.conf` (izin 600; örnek `smtp.conf.ornek`); depoya ve
  koda girmez, Claude yazmaz. Gönderilemeyen sonuç `jobs/.giden/*.eml`'de bekler, 5 dakikada bir yeniden
  denenir, 7 gün sonra silinir. Alıcı yalnız `@selcuk.edu.tr` (ve alt alan adları) — liste kişisel veri.
  Ek sınırı 20 MB. Posta sunucusu postayı **boyut yüzünden kalıcı olarak reddederse** (552, ya da boyuttan söz
  eden 5xx) giden kutusunda 7 gün denenmez: hata günlüğe yazılır, kullanıcıya eksiz kısa bir bilgi postası
  gider (`deliver` → "too_big"). Bilgi postası `notify=False` ile gider: o da 552 alırsa (ör. alıcının kutusu
  dolu) bir daha denenmez (önceden sonsuz özyineleme olurdu). Gönderen adresi `smtp.conf`'tan gelir (eski `PARTNER_MAIL_FROM` kaldırıldı).
- İsteğe bağlı API anahtarları `~/partner-bul/api.conf`'ta (örnek `deploy/server/api.conf.ornek`; ctl yalnız
  `OPENALEX_MAILTO`, `OPENALEX_API_KEY`, `NCBI_API_KEY`, `SPRINGER_API_KEY`, `CORE_API_KEY` satırlarını okur,
  değeri saran tek/çift tırnağı atar, dosyayı kabuk betiği olarak çalıştırmaz). `NCBI_API_KEY` varsa NCBI aralığı 0,4 → 0,12 sn ve istekler `api_key` taşır; OpenAlex
  değişkenleri sorguya eklenir (`mailto` NCBI'ye gönderilmez). Değerleri Claude yazmaz.
- Kuyruk kuralları (`jobs.py`): toplam 20, adres başına 3 etkin iş. İşçi tektir (flock), işler sırayla;
  tam metin sonuçları dakikada bir `results.json`'a yazılır, yeniden başlayınca sürer; 3 kez yarıda kalan iş
  başarısız sayılır (elle durdurma sayılmaz, SIGTERM). **SIGTERM:** işleyici yalnız bayrak kaldırır (dosyaya
  yazmaz; önceden meta.json'a doğrudan yazıp ana akışla `.tmp` yarışına girebiliyordu). Ana akış bir denetim
  noktasında (açık erişim partileri arası, tam metin bekleme döngüsü her 1 sn, ilerleme yazımı, gönderimden
  önce) bitenleri kaydeder, işin denemesini geri verir ve çıkar; takılırsa 7 sn sonra zamanlayıcı aynı işi
  meta kilidi altında yapar (`partner-bul-ctl` 10 sn sonra kill -9 yapar). Sunucuda boş kuyrukta gerçek
  SIGTERM'den 0,1 sn sonra çıktı. İş bitince (başarılı/başarısız) klasör silinir;
  günlüğe e-posta adresi yazılmaz. Geçici hatalar bir kez yeniden denenir.
- Sunucunun çıkış IP'si kampüs adresidir: tam metin istekleri üniversite adına gider; kibarlık kuralları
  burada daha da önemli.
- `update` sonunda `restart-running` çalışır: elle durdurulmuş (`run/<bileşen>.stopped`) bileşen başlatılmaz.
- SSH (ardek4026) yalnız kampüs ağından ya da VPN'den açılır; VPN düşünce "Connection refused" verir.
  Site ve otomatik yayın SSH'a bağlı değildir.
- **Gerçek iş ölçümleri (2026-12-18, aynı 5 CSV, 48.941 DOI, 11.006'sı açık erişim, 3.227'si PMC'den):**

  | | 1. çalıştırma | 2. çalıştırma (önbellekle) |
  |---|---|---|
  | Açık erişim sorgusu | ~29 dk | < 7 dk (önbellekten) |
  | Tam metin | ~1 sa 22 dk (erken bırakma 14:35'te, iş sürerken eklendi) | ~11 dk |
  | Önbellekten gelen | 4.861 | 6.588 |
  | Toplam / posta eki | 1 sa 51 dk (13:52→15:43 UTC) / 7,7 MB | 16 dk (16:47→17:02 UTC) / 9,8 MB (yeni biçim) |

  İkinci çalıştırmada okunacak 4.327 makalenin 4.039'u erken bırakmayla istek atılmadan geçti; yalnız 4'ü
  okundu. Kalanlar ağırlıkla doi.org (1.848) ve ScienceDirect (1.326) idi. İlk çalıştırmada hızlı okunan
  siteler bitince kalan siteler (doi.org, ScienceDirect, Springer) neredeyse her isteği reddediyordu; erken
  bırakma bu yüzden eklendi. Süre tahmini yaparken "denenmedi" makalelerin anında geçtiğini hesaba katın.

## Ortak önbellek (2026-12-18)

Bir makale bir kez okunur; aynı DOI başka bir işte ya da başka kullanıcıda geçerse yeniden indirilmez.
Gerekçe (kullanıcı): CSV'leri yüklerken hata alan biri hangilerini yüklediğini unutup hepsini yeniden
yükleyebilir; önbellek olmadan koca dosyalar baştan okunurdu. CSV adına göre ayrıca önlem gerekmedi.

- Yalnız `PARTNER_CACHE` tanımlıysa açık (sunucuda `~/partner-bul/cache/fulltext.sqlite`, klasör 700, dosya
  600). **Streamlit Cloud'da kapalıdır**: kişisel veri yabancı platformda saklanmaz.
- Saklanan: DOI başına okuma sonucu (durum, kaynak, makalede basılı yazar e-postaları ve adları, not,
  bağlantı) ve açık erişim bilgisi. Makale metni/PDF saklanmaz. Elle yüklenen PDF'lerin sonucu da saklanır.
- **Saklama süreleri (KVKK, kullanıcı kararı: en çok 2 yıl):** sorgulanıp adresi çıkmayan yazar (ORCID /
  OpenAlex kimliği, `seen` tablosu; kişisel veri değil, yalnız kimlik) 30 gün, okunan makale 2 yıl, kalıcı engelli
  (403, bot doğrulaması, robots.txt) 30 gün, yazar kimliği → e-posta 2 yıl (`author_email`; son görüldüğü
  andan), açık erişim bilgisi 90 gün; OpenAlex/PMC'de **bulunamayan DOI**
  30 gün (negatif kayıt, `oa` tablosunda `{"_missing": true}`); geçici hatalar hiç saklanmaz. Negatif kayıt
  aynı dosyalar yeniden gelince binlerce dizinsiz DOI'nin yeniden sorulmasını önler; isteği başarısız olan
  DOI (`lookup_open_access(failed=...)`) bulunamadı sayılmaz ve kaydedilmez. `cached_lookup`un dönüşü
  değişmedi: bulunamayan DOI sözlükte yer almaz.
  Süresi dolan kayıtlar günde bir silinir (`purge_if_due`). Arayüzde ve sunucu formunda saklama notu var.
- Web süreci ve işçi aynı dosyayı paylaşır (WAL, her çağrı kendi bağlantısını açıp kapatır; Windows'ta
  kapanmayan bağlantı dosyayı kilitliyordu). Yarıda kalıp sürdürülen işin okudukları da önbelleğe yazılır.
- Boyut: kayıt başına ~270 bayt; 1 milyon makale ~300 MB disk, belleğe yüklenmez.
- **Açık erişim sorgusu hızı (2026-12-18 ölçümü, aynı 7.174 gerçek DOI, NCBI anahtarsız):** eski sıralı yol
  290 sn / 200 istek (OpenAlex 144, ID dönüştürücü 36, efetch 20); yeni yol 115 sn / 113 istek (72 / 36 / 5),
  sonuç birebir aynı (6.889 bulunan, 3.567 açık, 475 PMC e-postalı). Kalan sürenin çoğu NCBI'nin anahtarsız
  saniyede 3 istek sınırı; 200'lük OpenAlex partisi HTTP 400 veriyor (URL ~6.300 karakter), 100'lük ~3.300.

## Verilmiş kararlar

- **Tam otomasyon (Scopus API) şimdilik yok.** Araştırma özeti (2026-12):
  - Scopus Search API e-posta vermez. Abstract Retrieval API'nin FULL görünümü
    `item/bibrecord/head/correspondence/ce:e-address` alanında verir (Elsevier örnek yanıtı ve
    `xocs-ani512.xsd` ile doğrulandı) ama abonelik ister.
  - Kota: arama 20.000/hafta, makale detayı 10.000/hafta, en fazla 9 istek/sn; makale başına 1 istek.
  - Yetki kampüs IP'si ya da Elsevier'den alınan insttoken ile tanınır; Streamlit Cloud'dan çalışmaz.
  - Elsevier politikası: kullanıcılar abone kurumla sınırlı, API anahtarı paylaşılmaz, yazar e-postaları
    herkese açık gösterilmez. API sürümü yapılırsa kampüs sunucusunda ve yalnız kurum kullanıcılarına açık olmalı.
- **scopus.com arayüzü bot/tarayıcı otomasyonuyla taranmaz veya indirilmez** (Elsevier koşulları
  ekran kazımayı yasaklıyor; kurum hesabı engellenebilir).
- Yükleme sınırı 500 MB/dosya. Community Cloud belleği 690 MB–2,7 GB; daha yükseği önerilmez.
  Sütun seçerek okuma sayesinde 33 MB'lık CSV ~17 MB, 330 MB'lık CSV ~54 MB çalışma belleği kullanır
  (yüklenen dosyanın kendisi hariç).
- Excel yazarken `strings_to_formulas` kapalı ("=" ile başlayan başlıklar formül olmaz).

## Test ve doğrulama

```
python tests/test_parser.py
python tests/test_query.py
python tests/test_report.py      # ön süzgeç ve verim puanı
python tests/test_fulltext.py
python tests/test_sources.py      # PubMed üstverisi, Springer, CORE (sahte ağ)
python tests/test_author_enrich.py
python tests/test_server.py      # Excel'i geri okumak için openpyxl ister (yalnız test)
python tests/test_cache.py
python tests/test_completion.py  # openpyxl ister
python tests/test_app.py         # app.py yalın içe aktarılır (Streamlit sunucusu açılmaz)
python tests/test_ctl.py         # partner-bul-ctl; asıl test yalnız Linux'ta (sunucuda geçici HOME ile)
python -m doctest scopus_query.py
```

API erişim testi: `python tools/elsevier_api_test.py` (anahtarı gizli sorar, 1 arama + 5 makale detayı
isteği harcar; anahtar geçerli mi, FULL görünüm yetkisi var mı, sorumlu yazar e-postası geliyor mu, bunları
söyler). Ağ gerektirmeyen parçaları `tests/test_api_tool.py` dener. Anahtar depoya yazılmaz (`.gitignore`).

pytest kurulu değilse dosyalar doğrudan çalıştırılır (pytest ile de çalışır). Yerelde site:
proje klasöründeyken `python -m streamlit run app.py` (config.toml'un okunması için çalışma klasörü
proje klasörü olmalı).

Ayrıştırma mantığını değiştiren her işte, gerçek bir Scopus dışa aktarımıyla **önce/sonra ölçün**:
dosyadaki `email:` etiketli farklı adres sayısı = çıktıdaki farklı e-posta sayısı olmalı; Eşleşme
dağılımı (gerçek veride ~%97 Kesin) ve ülkesi boş satır sayısı karşılaştırılmalı.

**Gerçek Scopus CSV'leri depoya konmaz**: kişisel e-posta adresleri içerir ve depo herkese açıktır.
Testler uydurma verilerle yazılır.
