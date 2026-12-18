# Uluslararası Partner Bulucu (scopus-analiz-araci)

Bu dosya, projede çalışacak ajanlar ve geliştiriciler için yazıldı. Kodu değiştirmeden önce okuyun.

## Ne işe yarar

Akademik işbirliği (ör. Horizon Europe Twinning) için ortak aranırken, bir konuda yayın yapmış
**sorumlu yazarları** (corresponding author) e-posta, kurum ve ülkeleriyle listeleyen bir Streamlit sitesi.
Kaynak, kullanıcının kendi kurum hesabıyla Scopus'tan indirdiği CSV dışa aktarımlarıdır.

- Canlı: https://scopus-twinning.streamlit.app/ (Streamlit Community Cloud)
- Depo: https://github.com/metinturgay/scopus-analiz-araci (herkese açık)
- Dağıtım: `main` dalına push edilince Streamlit Cloud kendiliğinden yeniden kurar. Push = canlıya alma;
  yalnız kullanıcı isteyince commit/push yapılır. `.streamlit/config.toml` değişikliği uygulama yeniden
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
| `tools/elsevier_api_test.py` | Elsevier API anahtarı erişim testi (aşağıda). |
| `tests/test_parser.py`, `tests/test_query.py`, `tests/test_fulltext.py`, `tests/test_api_tool.py` | Uydurma verilerle birim testleri; ağ kullanmaz. |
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
değişince yeniden okunmaz. Her dosya yüklemesi bittiğinde sayfa yeniden çalışır ve özet güncellenir.
Yeni dosya eklenince önceki dosyalar da baştan işlenir; kullanıcı bunun değişmesini istemedi.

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
DOI'ler -> lookup_open_access (OpenAlex, 50'li partiler, anahtarsız)
  açık erişim -> process_paper:  Europe PMC JATS XML (PMCID varsa) -> PDF (en çok 2 bağlantı)
                                  -> PDF bağlantısı yoksa dergi sayfası (citation_author_email etiketleri)
               engellenirse     -> "Tarayıcıda açın": kullanıcı bağlantıyı kendi tarayıcısında açar,
                                   PDF'i kaydedip sekmeye yükler; makale PDF'teki DOI'den (yoksa başlıktan) bulunur
  kapalı      -> hiç indirilmez
e-postalar -> assign_owner (ad ipucu "a@x (A. Smith)", JATS yazar etiketi, kullanıcı adında soyadı/ad)
           -> fulltext_contacts: o makale için Scopus'ta olmayan adresler, Eşleşme =
              "Tam metin: yazara bağlandı" ya da "Tam metin: yazar belirsiz", Kaynak sütunu
```

- **Kibarlık kuralları (değiştirmeyin):** aynı siteye aynı anda tek istek ve en az 1 sn ara, robots.txt'ye
  uyulur, 403/429 ve bot doğrulama sayfası (PDF yerine HTML) "engellendi" sayılır ve **aşılmaya çalışılmaz**.
  Kullanıcının tarayıcısı otomatik sürülmez; tamamlama elle açma + PDF yükleme ile yapılır. Abonelikli
  makaleler kurum lisansı gereği toplu indirilmez (kurumun IP aralığı engellenebilir).
- Paralellik siteler arasındadır (8 iş parçacığı, makaleler `_interleave_by_host` ile siteler arasında
  dağıtılır). Tek indirme 45 sn'yi aşarsa kesilir. Geçici hatalar ("bağlantı hatası", "zaman aşımı",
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
python tests/test_fulltext.py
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
