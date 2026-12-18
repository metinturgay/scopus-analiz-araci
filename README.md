# Uluslararası Partner Bulucu

Scopus'ta bir konuda yayın yapan sorumlu yazarları e-posta adresleri, kurumları ve ülkeleriyle
birlikte listeleyen Streamlit uygulaması. Uluslararası proje ortağı (ör. Twinning) aramak için yapıldı.

Canlı: https://ardek.selcuk.edu.tr/partner-bul (kurum sunucusu; büyük dosyalar sunucuda işlenir, sonuç
e-postayla gelir) · https://scopus-twinning.streamlit.app/

## Kullanım

1. **Scopus'ta ara** sekmesinde anahtar kelimeleri, yıl aralığını ve belge türünü girin.
   Site arama sorgusunu hazırlar; **Sonuçları Scopus'ta aç** ile Scopus kendi kurum girişinizle açılır.
2. Scopus'ta **Export → CSV** ile sonuçları indirin (*Truncate to optimize for Excel* kapalı olsun).
3. **CSV'yi yükle ve analiz et** sekmesinde bir ya da birden çok CSV'yi yükleyin.
4. Kenar çubuğundan ülke filtresini seçin ve listeyi Excel olarak indirin.
5. İsterseniz **Diğer yazarlar (tam metin)** sekmesinde, açık erişimli makalelerin tam metninden sorumlu
   yazar dışındaki yazarların e-postalarını da ekleyin. Otomatik okunamayan makaleleri kendi tarayıcınızda
   açıp PDF olarak yükleyebilirsiniz. Abonelikli makaleler indirilmez.

**Büyük dosyalar (kurum sunucusu):** 2. sekmedeki "Sunucuda işle, sonucu e-postayla al" bölümüyle analiz
tarayıcı kapansa da sürer; tam Excel `@selcuk.edu.tr` adresine gelir. Excel'deki **Okunamayan Makaleler**
sayfası en çok yeni adres verebilecek makaleler başta olacak şekilde sıralıdır. Bağlantıları açıp PDF'leri
kaydedin, sonra Excel'i ve PDF'leri 3. sekmedeki **E-postayla gelen Excel'i tamamla** bölümüne yükleyin:
CSV'leri yeniden yüklemeden güncel Excel'i alırsınız. Daha önce okunan makaleler sunucuda 2 yıl saklanır;
aynı dosyaları yeniden göndermek çok daha kısa sürer.

Site Scopus'a kendisi bağlanmaz; yalnız kullanıcının indirdiği dosyaları ve açık erişimli makaleleri işler.

## Yerelde çalıştırma

```
pip install -r requirements.txt
python -m streamlit run app.py
python tests/test_parser.py
python tests/test_query.py
python tests/test_fulltext.py
python tests/test_server.py
python tests/test_cache.py
python tests/test_completion.py
```

## Yayın

`main`'e push edilen sürüm Streamlit Cloud'a kendiliğinden kurulur; kurum sunucusu GitHub'dan
`partner-bul-ctl update` ile çeker. Ayrıntı: [deploy/server/README.md](deploy/server/README.md)

Geliştirme notları ve çalışma mantığı: [CLAUDE.md](CLAUDE.md)
