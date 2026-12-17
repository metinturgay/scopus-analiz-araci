import io
from datetime import date

import pandas as pd
import streamlit as st

from scopus_parser import (
    ALL_COUNTRIES,
    MATCH_CORR_ONLY,
    TWINNING_COUNTRIES,
    canonical_country,
    combine_exports,
    deduplicate,
    extract_contacts,
    is_turkish,
    paper_key,
    read_scopus_csv,
    sort_people,
)
from scopus_query import (
    DOC_TYPES,
    SEARCH_FIELDS,
    SUBJECT_AREAS,
    build_query,
    results_url,
    scopus_country_name,
    split_terms,
    with_years,
    year_chunks,
)

APP_TITLE = "Uluslararası Partner Bulucu"

st.set_page_config(page_title=APP_TITLE, layout="wide", page_icon="🌍")

MODE_ALL = "Tüm dünya"
MODE_NO_TR = "Tüm dünya (Türkiye hariç)"
MODE_SELECT = "Ülke seçimi"


# --------------------------------------------------------------------------- #
# Veri işleme (aynı dosyalar için önbellekten gelir; filtre değişince yeniden okunmaz)
# --------------------------------------------------------------------------- #

@st.cache_data(show_spinner=False, max_entries=4)
def analyse(keys: tuple[tuple[str, int, str], ...], _files):
    """keys yalnız önbellek anahtarıdır (ad, boyut, yükleme kimliği); dosya içeriği hiç kopyalanmaz."""
    frames, problems = [], []
    for f in _files:
        try:
            df = read_scopus_csv(f)
        except ValueError as exc:  # boş dosya, CSV olmayan içerik
            problems.append((f.name, f"Dosya okunamadı: {exc}."))
            continue
        if "Correspondence Address" not in df.columns:
            problems.append((f.name, "'Correspondence Address' sütunu yok. Scopus'tan dışa aktarırken "
                                     "*Correspondence address* alanını işaretleyin."))
            continue
        frames.append(df)
    papers, dropped = combine_exports(frames)
    contacts = extract_contacts(papers) if len(papers) else extract_contacts(pd.DataFrame())
    stats = {
        "papers": len(papers),
        "duplicates": dropped,
        "papers_with_email": int(paper_key(contacts, title="Makale Başlığı").nunique()) if len(contacts) else 0,
        "missing_author_cols": [c for c in ("Authors", "Author full names", "Authors with affiliations") if c not in papers.columns],
    }
    return contacts, stats, problems


def to_excel(people: pd.DataFrame) -> bytes:
    widths = {
        "Yazar Adı": 28, "Ad": 18, "Soyad": 18, "E-posta": 32, "Ülke": 16, "Kurum": 55,
        "Scopus Yazar ID": 16, "Scopus Profili": 30, "Eşleşme": 20, "Makale Sayısı": 13,
        "Son Makale Yılı": 14, "Son Makale Başlığı": 60, "Son Makale DOI": 28, "Makaleler": 80,
        "Makale Başlığı": 60, "Yıl": 8, "DOI": 28, "EID": 22,
    }
    output = io.BytesIO()
    options = {"strings_to_formulas": False, "strings_to_urls": False}
    with pd.ExcelWriter(output, engine="xlsxwriter", engine_kwargs={"options": options}) as writer:
        people.to_excel(writer, index=False, sheet_name="Kişiler")
        sheet = writer.sheets["Kişiler"]
        for i, col in enumerate(people.columns):
            sheet.set_column(i, i, widths.get(col, 15))
        sheet.freeze_panes(1, 0)
        if len(people):
            sheet.autofilter(0, 0, len(people), len(people.columns) - 1)

        summary = (people["Ülke"].replace("", "(bilinmiyor)").value_counts()
                   .rename_axis("Ülke").reset_index(name="Kişi Sayısı"))
        summary.to_excel(writer, index=False, sheet_name="Ülke Özeti")
        writer.sheets["Ülke Özeti"].set_column(0, 0, 28)
        writer.sheets["Ülke Özeti"].set_column(1, 1, 12)
    return output.getvalue()


def add_twinning():
    current = set(st.session_state.get("countries", []))
    st.session_state["countries"] = sorted(current | set(TWINNING_COUNTRIES))


def clear_countries():
    st.session_state["countries"] = []


# --------------------------------------------------------------------------- #
# Arayüz
# --------------------------------------------------------------------------- #

EXPORT_STEPS = """
1. Scopus sonuç sayfasında listenin üstündeki **All** kutusundan **Select all** seçin.
2. **Export → CSV** seçin.
3. Şu alanların işaretli olduğundan emin olun: **Author(s)**, **Document title**, **Year**, **EID**, **DOI**,
   **Affiliations**, **Correspondence address**. En kolayı **Citation information** ve
   **Bibliographical information** gruplarını tümüyle işaretlemektir. **Save as preference** kutusunu
   işaretlerseniz bir dahaki sefere hazır gelir.
4. **Truncate to optimize for Excel** düğmesini **kapalı** bırakın; açıkken uzun yazışma adreslerinin
   sonundaki e-posta kesilebiliyor. **Abstract**, **Include references** gibi alanlar analizde kullanılmaz;
   işaretlemezseniz dosya çok küçülür.
5. **Export** ile indirin, ardından **2. CSV'yi yükle ve analiz et** sekmesinde dosyayı yükleyin.

Scopus tek seferde en fazla 20.000 kayıt dışa aktarır. Sonuç daha fazlaysa aşağıdaki yıl yıl
bağlantılarla parça parça indirin ve dosyaların hepsini birlikte yükleyin; iki dosyada geçen makale bir kez sayılır.
"""

st.title(APP_TITLE)
st.markdown("Scopus'ta bir konuda yayın yapan sorumlu yazarları e-posta adresleri, "
            "kurumları ve ülkeleriyle birlikte listeler.")

tab_search, tab_analyse = st.tabs(["1. Scopus'ta ara", "2. CSV'yi yükle ve analiz et"])

with tab_search:
    st.markdown("Anahtar kelimeleri girin; site Scopus arama sorgusunu hazırlar. Bağlantıyı açtığınızda "
                "Scopus kendi kurum girişinizle açılır, sonuçları CSV olarak indirip ikinci sekmede yüklersiniz.")
    left, right = st.columns([3, 2])
    with left:
        terms_text = st.text_area("Anahtar kelimeler (her satıra bir terim ya da ifade)",
                                  placeholder="food security\nclimate change", height=120,
                                  help="Birden çok kelimeden oluşan ifadeler tam ifade olarak aranır. "
                                       "Kelime köküyle aramak için * kullanın: irrigat*")
        match_label = st.radio("Terimler nasıl birleşsin?", ("Hepsi geçsin (AND)", "Herhangi biri geçsin (OR)"),
                               horizontal=True)
    with right:
        field_label = st.selectbox("Nerede aransın?", list(SEARCH_FIELDS))
        y1, y2 = st.columns(2)
        this_year = date.today().year
        year_from = y1.number_input("İlk yıl", min_value=1900, max_value=this_year + 1, value=this_year - 4, step=1)
        year_to = y2.number_input("Son yıl", min_value=1900, max_value=this_year + 1, value=this_year, step=1)
        doc_labels = st.multiselect("Belge türü", list(DOC_TYPES), default=["Makale", "Derleme"])

    with st.expander("Ek filtreler"):
        exclude_text = st.text_input("Geçmesin (virgülle ayırın)", placeholder="Örn: covid-19, review")
        subject_labels = st.multiselect("Konu alanı", list(SUBJECT_AREAS))
        country_filter = st.multiselect(
            "Yalnız şu ülkelerden yazarı olan makaleler", ALL_COUNTRIES,
            help="Sonuç çok büyükse aramayı daraltır. Kişileri ülkeye göre süzmek için ikinci sekmedeki "
                 "filtreyi kullanın; burada seçilen ülke, makalenin yazarlarından en az birine bakar.")
        english_only = st.checkbox("Yalnız İngilizce yayınlar")

    terms = split_terms(terms_text)
    if year_from > year_to:
        st.error("İlk yıl son yıldan büyük olamaz.")
    elif not terms:
        st.info("Sorgunun hazırlanması için en az bir anahtar kelime girin.")
    else:
        query = build_query(
            terms,
            field=SEARCH_FIELDS[field_label],
            match_all=match_label.startswith("Hepsi"),
            exclude_terms=[t.strip() for t in exclude_text.split(",") if t.strip()],
            year_from=int(year_from),
            year_to=int(year_to),
            doc_types=[DOC_TYPES[d] for d in doc_labels],
            subject_areas=[SUBJECT_AREAS[s] for s in subject_labels],
            countries=[scopus_country_name(c) for c in country_filter],
            english_only=english_only,
        )
        st.markdown("**Scopus sorgusu**")
        st.code(query, language=None, wrap_lines=True)
        st.link_button("Sonuçları Scopus'ta aç", results_url(query), type="primary")

        years = year_chunks(int(year_from), int(year_to))
        if len(years) > 1:
            with st.expander("Sonuç 20.000'den fazlaysa: yıl yıl bağlantılar"):
                st.markdown("\n".join(
                    f"- [{a}{'' if a == b else f'–{b}'}]({results_url(with_years(query, a, b))})" for a, b in years
                ))

        st.markdown("**CSV'yi indirme adımları**")
        st.markdown(EXPORT_STEPS)

with tab_analyse:
    uploaded = st.file_uploader(
        "Scopus CSV dosyalarını seçin ya da buraya sürükleyin. Birden çok dosyayı aynı anda seçebilir "
        "ya da sonradan ekleyebilirsiniz; hepsi birlikte analiz edilir.",
        type=["csv"], accept_multiple_files=True)

    # --- Kenar çubuğu: filtreler ---
    st.sidebar.header("Filtreler")
    mode = st.sidebar.radio("Hangi ülkelerden kişiler listelensin?", (MODE_ALL, MODE_NO_TR, MODE_SELECT))

    if not uploaded:
        st.info("Başlamak için en az bir Scopus CSV dosyası yükleyin.")
        st.stop()

    with st.spinner("Dosyalar işleniyor…"):
        contacts, stats, problems = analyse(tuple((f.name, f.size, f.file_id) for f in uploaded), uploaded)
    if len(uploaded) > 1:
        total_mb = sum(f.size for f in uploaded) / 1e6
        st.caption(f"{len(uploaded)} dosya birlikte analiz edildi (toplam {total_mb:,.0f} MB).".replace(",", "."))

    for name, message in problems:
        st.error(f"{name}: {message}")
    if stats["missing_author_cols"]:
        st.warning("Şu sütunlar dosyada yok: " + ", ".join(stats["missing_author_cols"]) +
                   ". E-postalar yine çıkarılır ama ad ve kurum bilgisi eksik kalabilir.")
    if contacts.empty:
        st.warning("Yüklenen dosyalarda e-posta adresi bulunamadı.")
        st.stop()

    data_countries = sorted(c for c in contacts["Ülke"].unique() if c)
    country_options = sorted(set(ALL_COUNTRIES) | set(data_countries))

    selected = set()
    if mode == MODE_SELECT:
        st.sidebar.multiselect("Ülkeler", country_options, key="countries",
                               placeholder="Ülke seçin")
        c1, c2 = st.sidebar.columns(2)
        c1.button("Twinning ülkelerini ekle", on_click=add_twinning, width="stretch")
        c2.button("Seçimi temizle", on_click=clear_countries, width="stretch")
        extra = st.sidebar.text_input("Listede olmayan ülkeler (virgülle ayırın)",
                                      placeholder="Örn: Kosovo, Greenland")
        selected = set(st.session_state.get("countries", []))
        for name in (x.strip() for x in extra.split(",")):
            if name:
                selected.add(canonical_country(name) or name)
    elif mode == MODE_NO_TR:
        st.sidebar.caption("Türkiye adresli kişiler ve .tr uzantılı e-postalar listeden çıkarılır.")

    st.sidebar.divider()
    st.sidebar.subheader("Liste ayarları")
    one_row = st.sidebar.toggle("Her e-posta tek satır", value=True,
                                help="Aynı kişinin birden çok makalesi tek satırda toplanır; makale sayısı ve başlıkları eklenir.")
    keep_corr_only = st.sidebar.toggle("Yazar listesinde eşleşmeyenleri de göster", value=True,
                                       help="Yazışma adresindeki ad, makalenin yazar listesinde bulunamadığında kişi "
                                            "yazışma adresindeki ad ve adresle listelenir (\"Yalnız yazışma adresi\").")

    # --- Filtreleme ---
    filtered = contacts
    if not keep_corr_only:
        filtered = filtered[filtered["Eşleşme"] != MATCH_CORR_ONLY]
    if mode == MODE_NO_TR:
        filtered = filtered[~filtered.apply(is_turkish, axis=1)]
    elif mode == MODE_SELECT:
        wanted = {s.casefold() for s in selected}
        filtered = filtered[filtered["Ülke"].str.casefold().isin(wanted)]

    if one_row:
        people = deduplicate(filtered)
    else:
        people = sort_people(filtered.drop(columns=["EID"]))

    # --- Sonuçlar ---
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Makale", f"{stats['papers']:,}".replace(",", "."))
    m2.metric("E-postası olan makale", f"{stats['papers_with_email']:,}".replace(",", "."))
    m3.metric("Farklı e-posta (tümü)", f"{contacts['E-posta'].str.lower().nunique():,}".replace(",", "."))
    m4.metric("Listelenen kişi", f"{len(people):,}".replace(",", "."))
    if stats["duplicates"]:
        st.caption(f"Dosyalar arasında tekrar eden {stats['duplicates']} makale bir kez sayıldı.")

    if mode == MODE_SELECT and not selected:
        st.info("Kenar çubuğundan en az bir ülke seçin.")
        st.stop()
    if people.empty:
        st.warning("Seçilen ölçütlere uyan e-postalı kişi bulunamadı.")
        st.stop()

    column_config = {}
    if "Scopus Profili" in people.columns:
        column_config["Scopus Profili"] = st.column_config.LinkColumn("Scopus Profili", display_text="Profili aç")
    st.dataframe(people, hide_index=True, column_config=column_config, height=520)

    st.download_button(
        label="Excel listesini indir",
        data=to_excel(people),
        file_name="uluslararasi_partnerler.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
    )

    left, right = st.columns([3, 2])
    with left:
        st.subheader("Ülkelere göre kişi sayısı")
        counts = people["Ülke"].replace("", "(bilinmiyor)").value_counts().head(20)
        st.bar_chart(counts, horizontal=True, height=480)
    with right:
        st.subheader("Eşleşme güveni")
        st.dataframe(people["Eşleşme"].value_counts().rename_axis("Eşleşme").reset_index(name="Kişi"),
                     hide_index=True)
        st.caption(
            "**Kesin:** yazışma adresindeki ad, yazar listesinde soyadı ve ilk harfiyle bulundu.  \n"
            "**Olası:** soyadı yazımında küçük fark var (aksan, tire, bileşik soyadı).  \n"
            "**Yalnız yazışma adresi:** kişi yazar listesinde bulunamadı; ad ve kurum yazışma adresinden alındı."
        )
