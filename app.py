import io
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from itertools import zip_longest

import pandas as pd
import streamlit as st

from fulltext import (
    RETRYABLE,
    SOURCE_SCOPUS,
    SOURCE_UPLOAD,
    ST_BLOCKED,
    ST_OK,
    PoliteFetcher,
    fulltext_contacts,
    lookup_open_access,
    match_title,
    normalize_doi,
    process_paper,
    read_uploaded_pdf,
    reason_kind,
)
from scopus_parser import (
    ALL_COUNTRIES,
    MATCH_CORR_ONLY,
    MATCH_TEXT_AUTHOR,
    MATCH_TEXT_ONLY,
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
    return contacts, stats, problems, papers


def to_excel(people: pd.DataFrame) -> bytes:
    widths = {
        "Yazar Adı": 28, "Ad": 18, "Soyad": 18, "E-posta": 32, "Ülke": 16, "Kurum": 55,
        "Scopus Yazar ID": 16, "Scopus Profili": 30, "Eşleşme": 20, "Makale Sayısı": 13,
        "Son Makale Yılı": 14, "Son Makale Başlığı": 60, "Son Makale DOI": 28, "Makaleler": 80,
        "Makale Başlığı": 60, "Yıl": 8, "DOI": 28, "EID": 22, "Kaynak": 24,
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
# Ortak: kenar çubuğu filtreleri ve kişi listesi
# --------------------------------------------------------------------------- #

def sidebar_filters(data) -> dict:
    st.sidebar.header("Filtreler")
    mode = st.sidebar.radio("Hangi ülkelerden kişiler listelensin?", (MODE_ALL, MODE_NO_TR, MODE_SELECT))
    selected = set()
    if mode == MODE_SELECT:
        data_countries = sorted(c for c in data["contacts"]["Ülke"].unique() if c) if data else []
        st.sidebar.multiselect("Ülkeler", sorted(set(ALL_COUNTRIES) | set(data_countries)), key="countries",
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
                                            "yazışma adresindeki ad ve adresle listelenir (\"Yalnız yazışma adresi\"). "
                                            "3. sekmede yazarı belirlenemeyen tam metin e-postalarını da kapsar.")
    return {"mode": mode, "selected": selected, "one_row": one_row, "keep_corr_only": keep_corr_only}


def build_people(contacts: pd.DataFrame, f: dict) -> pd.DataFrame:
    filtered = contacts
    if not f["keep_corr_only"]:
        filtered = filtered[~filtered["Eşleşme"].isin([MATCH_CORR_ONLY, MATCH_TEXT_ONLY])]
    if f["mode"] == MODE_NO_TR:
        filtered = filtered[~filtered.apply(is_turkish, axis=1)] if len(filtered) else filtered
    elif f["mode"] == MODE_SELECT:
        wanted = {s.casefold() for s in f["selected"]}
        filtered = filtered[filtered["Ülke"].str.casefold().isin(wanted)]
    if f["one_row"]:
        return deduplicate(filtered)
    return sort_people(filtered.drop(columns=["EID"]))


def render_people(people: pd.DataFrame, file_name: str, key: str) -> None:
    column_config = {}
    if "Scopus Profili" in people.columns:
        column_config["Scopus Profili"] = st.column_config.LinkColumn("Scopus Profili", display_text="Profili aç")
    st.dataframe(people, hide_index=True, column_config=column_config, height=520)
    st.download_button(
        label="Excel listesini indir",
        data=to_excel(people),
        file_name=file_name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
        key=f"excel_{key}",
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
            "**Yalnız yazışma adresi:** kişi yazar listesinde bulunamadı; ad ve kurum yazışma adresinden alındı.  \n"
            "**Tam metin: yazara bağlandı / yazar belirsiz:** e-posta makalenin tam metninden geldi (3. sekme)."
        )


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", ".")


# --------------------------------------------------------------------------- #
# 2. sekme
# --------------------------------------------------------------------------- #

def render_analyse(data, f: dict) -> None:
    if not data:
        st.info("Başlamak için en az bir Scopus CSV dosyası yükleyin.")
        return
    contacts, stats = data["contacts"], data["stats"]
    if data["n_files"] > 1:
        st.caption(f"{data['n_files']} dosya birlikte analiz edildi (toplam {_fmt(round(data['total_mb']))} MB).")
    for name, message in data["problems"]:
        st.error(f"{name}: {message}")
    if stats["missing_author_cols"]:
        st.warning("Şu sütunlar dosyada yok: " + ", ".join(stats["missing_author_cols"]) +
                   ". E-postalar yine çıkarılır ama ad ve kurum bilgisi eksik kalabilir.")
    if contacts.empty:
        st.warning("Yüklenen dosyalarda e-posta adresi bulunamadı.")
        return

    people = build_people(contacts, f)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Makale", _fmt(stats["papers"]))
    m2.metric("E-postası olan makale", _fmt(stats["papers_with_email"]))
    m3.metric("Farklı e-posta (tümü)", _fmt(contacts["E-posta"].str.lower().nunique()))
    m4.metric("Listelenen kişi", _fmt(len(people)))
    if stats["duplicates"]:
        st.caption(f"Dosyalar arasında tekrar eden {stats['duplicates']} makale bir kez sayıldı.")
    if f["mode"] == MODE_SELECT and not f["selected"]:
        st.info("Kenar çubuğundan en az bir ülke seçin.")
        return
    if people.empty:
        st.warning("Seçilen ölçütlere uyan e-postalı kişi bulunamadı.")
        return
    render_people(people, "uluslararasi_partnerler.xlsx", key="scopus")


# --------------------------------------------------------------------------- #
# 3. sekme: tam metinden diğer yazarlar
# --------------------------------------------------------------------------- #

FULLTEXT_INTRO = """
Scopus yalnız **sorumlu yazarın** e-postasını verir. Birçok dergi ise diğer yazarların e-postalarını da
makalenin içinde basar. Bu sekme, 2. sekmede yüklediğiniz makalelerden **açık erişimli** olanların tam
metnini okuyup bu e-postaları bulur ve listeye ekler.

1. **Açık erişim durumu:** makaleler OpenAlex'te sorgulanır; abonelikli makaleler hiç indirilmez
   (kurum lisansları toplu indirmeyi yasaklar).
2. **Otomatik okuma:** açık erişimli makalelerin PDF'i ya da XML'i, her siteye saniyede en fazla bir
   istekle okunur. Bot korumasına takılan makale zorlanmaz, bir sonraki adıma bırakılır.
3. **Tarayıcınızla tamamlama:** takılan makaleleri bağlantılarından kendi tarayıcınızda açıp PDF
   olarak kaydedin ve buraya yükleyin. Hangi makale olduğu PDF'teki DOI'den bulunur.

Bulunan adresler kişisel veridir: tek tek iletişim için kullanın, toplu e-posta göndermeyin ve listeyi paylaşmayın.
"""


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower()


def _interleave_by_host(dois: list[str], oa: dict) -> list[str]:
    """Aynı siteye art arda istek düşmesin diye makaleleri siteler arasında sırayla dizer."""
    groups: dict[str, list[str]] = {}
    for d in dois:
        info = oa[d]
        first = (["https://www.ebi.ac.uk/"] if info.get("pmcid") else []) + info["pdf_urls"] + [info.get("landing") or ""]
        groups.setdefault(_host(first[0]), []).append(d)
    ordered = []
    for batch in zip_longest(*groups.values()):
        ordered.extend(d for d in batch if d)
    return ordered


def _run_batch(todo: list[str], state: dict) -> None:
    oa, results = state["oa"], state["results"]
    fetcher = state.get("fetcher")
    if not isinstance(fetcher, PoliteFetcher):  # ilk tur ya da kod yeniden yüklendi
        fetcher = state["fetcher"] = PoliteFetcher(min_interval=1.0)
    bar = st.progress(0.0, text="Başlıyor…")
    counter = {ST_OK: 0, ST_BLOCKED: 0}
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        futures = {pool.submit(process_paper, d, oa.get(d), fetcher): d for d in todo}
        for done, fut in enumerate(as_completed(futures), 1):
            res = fut.result()
            results[res["doi"]] = res
            counter[res["status"]] = counter.get(res["status"], 0) + 1
            bar.progress(done / len(todo), text=f"{done}/{len(todo)} makale · okunan {counter[ST_OK]} · "
                                                f"tarayıcıya kalan {counter[ST_BLOCKED]}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _handle_uploaded_pdfs(pdfs, papers: pd.DataFrame, state: dict) -> None:
    done = state.setdefault("pdf_done", {})
    doi_of = {normalize_doi(d): d for d in papers["DOI"].dropna() if normalize_doi(d)} if "DOI" in papers else {}
    blank = pd.Series("", index=papers.index)
    titles = {normalize_doi(d): t for d, t in zip(papers.get("DOI", blank), papers.get("Title", blank).fillna(""))
              if normalize_doi(d)}
    for f in pdfs:
        if f.file_id in done:
            continue
        try:
            doi, emails, first_page = read_uploaded_pdf(f.getvalue())
        except Exception:  # noqa: BLE001 - bozuk ya da şifreli PDF
            done[f.file_id] = (f.name, "", "PDF okunamadı")
            continue
        if doi not in doi_of:
            doi = match_title(first_page, titles)
        if not doi:
            done[f.file_id] = (f.name, "", "listedeki hiçbir makaleyle eşleşmedi")
            continue
        state["results"][doi] = {"doi": doi, "status": ST_OK, "source": SOURCE_UPLOAD, "emails": emails,
                                 "note": f.name, "link": ""}
        done[f.file_id] = (f.name, doi, f"{len(emails)} e-posta")


def render_fulltext(data, f: dict) -> None:
    st.markdown(FULLTEXT_INTRO)
    if not data or data["contacts"].empty:
        st.info("Önce **2. CSV'yi yükle ve analiz et** sekmesinde Scopus dosyalarını yükleyin.")
        return
    papers, contacts = data["papers"], data["contacts"]
    if "DOI" not in papers.columns:
        st.warning("Dosyalarda DOI sütunu yok; Scopus'tan dışa aktarırken **DOI** alanını işaretleyin.")
        return

    state = st.session_state.setdefault("fulltext", {})
    if state.get("key") != data["key"]:  # dosyalar değişti: baştan
        state.clear()
        state.update(key=data["key"], oa=None, results={})

    dois = sorted({d for d in papers["DOI"].map(normalize_doi) if d})
    st.subheader("1 · Açık erişim durumu")
    if state["oa"] is None:
        st.write(f"{_fmt(len(dois))} makalenin DOI'si var. Durum OpenAlex'ten sorgulanır "
                 f"(yaklaşık {max(1, len(dois) // 50 // 4)} dk altında; makale indirilmez).")
        if st.button("Açık erişim durumunu sorgula", type="primary", disabled=not dois):
            bar = st.progress(0.0, text="OpenAlex sorgulanıyor…")
            state["oa"] = lookup_open_access(
                dois, progress=lambda d, t: bar.progress(d / t, text=f"OpenAlex: {_fmt(d)}/{_fmt(t)} DOI"))
            st.rerun()
        return

    oa, results = state["oa"], state["results"]
    n_oa = sum(1 for d in dois if d in oa and oa[d]["is_oa"])
    n_closed = sum(1 for d in dois if d in oa and not oa[d]["is_oa"])
    c1, c2, c3 = st.columns(3)
    c1.metric("Açık erişim", _fmt(n_oa))
    c2.metric("Abonelikli (indirilmez)", _fmt(n_closed))
    c3.metric("OpenAlex'te bulunamadı", _fmt(len(dois) - n_oa - n_closed))

    st.subheader("2 · Otomatik okuma")
    pending = [d for d in dois if d in oa and oa[d]["is_oa"] and d not in results]
    read = sum(1 for r in results.values() if r["status"] == ST_OK)
    st.write(f"Okunan: **{_fmt(read)}** · sırada: **{_fmt(len(pending))}**")
    if pending:
        limit = st.number_input("Bu turda kaç makale okunsun?", min_value=1, max_value=len(pending),
                                value=min(300, len(pending)), step=50,
                                help="Sayfa açık kaldığı sürece okuma sürer. Büyük listeleri birkaç turda okuyabilirsiniz; "
                                     "okunanlar tekrar okunmaz.")
        st.caption(f"Tahmini süre: {max(1, round(limit / 4 / 60))} dk civarı (siteler arasında paralel, "
                   "her siteye saniyede en fazla bir istek).")
        if st.button(f"{_fmt(int(limit))} makaleyi oku", type="primary"):
            _run_batch(_interleave_by_host(pending, oa)[: int(limit)], state)
            st.rerun()

    st.subheader("3 · Tarayıcınızla tamamlayın")
    blocked = [r for r in results.values() if r["status"] == ST_BLOCKED]
    if blocked:
        blank = pd.Series("", index=papers.index)
        title_of = {normalize_doi(d): (t, y) for d, t, y in
                    zip(papers["DOI"], papers.get("Title", blank).fillna(""), papers.get("Year", blank).fillna(""))}
        table = pd.DataFrame([{
            "Aç": r["link"], "Neden": reason_kind(r["note"]), "Yıl": title_of.get(r["doi"], ("", ""))[1],
            "Makale": title_of.get(r["doi"], ("", ""))[0], "DOI": r["doi"], "Ayrıntı": r["note"],
        } for r in blocked])
        st.write(f"**{_fmt(len(blocked))}** açık erişimli makale otomatik okunamadı. Bağlantıdan açın, PDF'i "
                 "kaydedin ve aşağıya yükleyin (birden çok PDF'i aynı anda seçebilirsiniz).")
        st.caption("Nedenler: " + ", ".join(f"{k} ({v})" for k, v in table["Neden"].value_counts().items()))
        retry = [r["doi"] for r in blocked if reason_kind(r["note"]) in RETRYABLE]
        if retry and st.button(f"Geçici hatalı {len(retry)} makaleyi yeniden dene",
                               help="Bağlantı hatası, zaman aşımı, sunucu hatası ya da okunamayan PDF. "
                                    "Bot doğrulaması ve erişim reddi yeniden denenmez."):
            for d in retry:
                results.pop(d, None)
            _run_batch(retry, state)
            st.rerun()
        st.dataframe(table, hide_index=True, height=300, column_config={
            "Aç": st.column_config.LinkColumn("Aç", display_text="Makaleyi aç", width="small"),
            "Makale": st.column_config.TextColumn("Makale", width="large"),
        })
    else:
        st.caption("Otomatik okunamayan makale yok. İsterseniz kendi indirdiğiniz PDF'leri yine de yükleyebilirsiniz.")
    pdfs = st.file_uploader("Makale PDF'leri", type=["pdf"], accept_multiple_files=True, key="fulltext_pdfs")
    if pdfs:
        with st.spinner("PDF'ler okunuyor…"):
            _handle_uploaded_pdfs(pdfs, papers, state)
        log = [state["pdf_done"][p.file_id] for p in pdfs if p.file_id in state.get("pdf_done", {})]
        bad = [(n, why) for n, doi, why in log if not doi]
        st.caption(f"{len(log) - len(bad)} PDF makalesiyle eşleşti.")
        for name, why in bad:
            st.warning(f"{name}: {why}")

    st.subheader("Sonuç")
    extra = fulltext_contacts(papers, results, contacts)
    if extra.empty:
        st.info("Henüz tam metinden yeni e-posta bulunmadı.")
        return
    m1, m2, m3 = st.columns(3)
    m1.metric("Tam metni okunan makale", _fmt(sum(1 for r in results.values() if r["status"] == ST_OK)))
    m2.metric("Yeni e-posta", _fmt(extra["E-posta"].str.lower().nunique()))
    m3.metric("Yazara bağlanan", _fmt(int((extra["Eşleşme"] == MATCH_TEXT_AUTHOR).sum())))

    only_new = st.toggle("Yalnız tam metinden gelen yeni kişileri göster", value=False,
                         help="Kapalıyken liste, 2. sekmedeki sorumlu yazarlarla birleşik gösterilir.")
    combined = extra if only_new else pd.concat([contacts.assign(Kaynak=SOURCE_SCOPUS), extra], ignore_index=True)
    if f["mode"] == MODE_SELECT and not f["selected"]:
        st.info("Kenar çubuğundan en az bir ülke seçin.")
        return
    people = build_people(combined, f)
    if people.empty:
        st.warning("Seçilen ölçütlere uyan kişi bulunamadı.")
        return
    render_people(people, "uluslararasi_partnerler_tam_metin.xlsx", key="fulltext")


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

tab_search, tab_analyse, tab_fulltext = st.tabs([
    "1\\. Scopus'ta ara",  # "1." Markdown'da liste sayılmasın
    "2\\. CSV'yi yükle ve analiz et",
    "3\\. Diğer yazarlar (tam metin) :green-badge[Yeni]",
])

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
    data = None
    if uploaded:
        files_key = tuple((f.name, f.size, f.file_id) for f in uploaded)
        with st.spinner("Dosyalar işleniyor…"):
            contacts, stats, problems, papers = analyse(files_key, uploaded)
        data = {"key": files_key, "contacts": contacts, "stats": stats, "problems": problems, "papers": papers,
                "total_mb": sum(f.size for f in uploaded) / 1e6, "n_files": len(uploaded)}

filters = sidebar_filters(data)

with tab_analyse:
    render_analyse(data, filters)

with tab_fulltext:
    render_fulltext(data, filters)
