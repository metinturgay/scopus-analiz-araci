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
| `app.py` | Yalnız arayüz. İki sekme: **1. Scopus'ta ara** (sorgu hazırlayıcı), **2. CSV'yi yükle ve analiz et**. Kenar çubuğunda ülke filtresi ve liste ayarları. |
| `scopus_parser.py` | CSV okuma, yazışma adresi ayrıştırma, yazar eşleştirme, ülke normalizasyonu, tekilleştirme. Streamlit'e bağımlı değildir. |
| `scopus_query.py` | Anahtar kelimelerden Scopus gelişmiş arama sorgusu ve sonuç bağlantısı üretir. |
| `tests/test_parser.py`, `tests/test_query.py` | Uydurma verilerle birim testleri. |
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
