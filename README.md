# Uluslararası Partner Bulucu

Scopus'ta bir konuda yayın yapan sorumlu yazarları e-posta adresleri, kurumları ve ülkeleriyle
birlikte listeleyen Streamlit uygulaması. Uluslararası proje ortağı (ör. Twinning) aramak için yapıldı.

Canlı: https://scopus-twinning.streamlit.app/

## Kullanım

1. **Scopus'ta ara** sekmesinde anahtar kelimeleri, yıl aralığını ve belge türünü girin.
   Site arama sorgusunu hazırlar; **Sonuçları Scopus'ta aç** ile Scopus kendi kurum girişinizle açılır.
2. Scopus'ta **Export → CSV** ile sonuçları indirin (*Truncate to optimize for Excel* kapalı olsun).
3. **CSV'yi yükle ve analiz et** sekmesinde bir ya da birden çok CSV'yi yükleyin.
4. Kenar çubuğundan ülke filtresini seçin ve listeyi Excel olarak indirin.

Site Scopus'a kendisi bağlanmaz; yalnız kullanıcının indirdiği dosyaları işler.

## Yerelde çalıştırma

```
pip install -r requirements.txt
python -m streamlit run app.py
python tests/test_parser.py
python tests/test_query.py
```

Geliştirme notları ve çalışma mantığı: [CLAUDE.md](CLAUDE.md)
