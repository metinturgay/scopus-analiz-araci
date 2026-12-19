import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pandas as pd
import streamlit as st

from author_enrich import enrich_authors
from fulltext import (
    RETRYABLE,
    SOURCE_SCOPUS,
    SOURCE_UPLOAD,
    ST_BLOCKED,
    ST_OK,
    PoliteFetcher,
    author_ids,
    fulltext_contacts,
    lookup_open_access,
    match_title,
    needs_reading,
    normalize_doi,
    previous_author_contacts,
    process_paper,
    read_uploaded_pdf,
    reason_kind,
    usable_cached,
)
from scopus_parser import (
    ALL_COUNTRIES,
    MATCH_TEXT_AUTHOR,
    TWINNING_COUNTRIES,
    canonical_country,
    combine_exports,
    extract_contacts,
    known_author_emails,
    paper_key,
    read_scopus_csv,
)
from cache import cached_lookup, open_cache
from sources import REAL_NET, add_metadata_emails, add_oa_layers, apply_core, core_key
from completion import NotAResultFile, complete, match_pdf, read_workbook
from jobs import ALLOWED_DOMAIN, create_job, jobs_dir, queue_position, read_json, valid_recipient
from report import (
    MODE_ALL, MODE_NO_TR, MODE_SELECT, build_people, eligible_dois, paper_scores, prioritize, to_excel,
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



# --------------------------------------------------------------------------- #
# Veri işleme (aynı dosyalar için önbellekten gelir; filtre değişince yeniden okunmaz)
# --------------------------------------------------------------------------- #

@st.cache_data(show_spinner=False, max_entries=4)
def analyse(keys: tuple[tuple[str, int, str], ...], _files):
    """keys yalnız önbellek anahtarıdır (ad, boyut, yükleme kimliği); dosya içeriği hiç kopyalanmaz."""
    frames, problems, per_file = [], [], {}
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
        per_file[f.file_id] = len(df)
    papers, dropped = combine_exports(frames)
    contacts = extract_contacts(papers) if len(papers) else extract_contacts(pd.DataFrame())
    stats = {
        "papers": len(papers),
        "duplicates": dropped,
        "papers_with_email": int(paper_key(contacts, title="Makale Başlığı").nunique()) if len(contacts) else 0,
        "missing_author_cols": [c for c in ("Authors", "Author full names", "Authors with affiliations") if c not in papers.columns],
        "per_file": per_file,  # yükleme kimliği -> makale satırı (okunamayan dosya yok)
    }
    return contacts, stats, problems, papers


FILES_NOTE = ("Yukarıdaki kutuda görünüp bu listede olmayan dosya sunucuya ulaşmamıştır (ör. yükleme yarıda "
              "kesildi ya da site yeniden başladı): kutudan çarpıyla silip yeniden yükleyin.")


def file_table(files, per_file: dict | None = None) -> pd.DataFrame:
    """Sunucuya gerçekten ulaşan dosyalar; analizden sonra dosya başına makale sayısıyla."""
    rows = []
    for f in files:
        row = {"Dosya": f.name, "Boyut (MB)": round(f.size / 1e6, 1)}
        if per_file is not None:
            n = per_file.get(f.file_id)
            row["Makale"] = _fmt(n) if n is not None else "okunamadı"
        rows.append(row)
    return pd.DataFrame(rows)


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


def people_for(slot: str, key, contacts, f: dict) -> pd.DataFrame:
    """build_people sonucunu oturumda tek kopya olarak saklar (sekme başına bir yuva).

    key, contacts'ın içeriğini temsil eder; contacts bir fonksiyon da olabilir, yalnız gerekince çağrılır.
    Genel st.cache_data yerine oturum kullanılır: büyük veride her yenileme yeni bir tablo biriktirmesin.
    """
    memo = st.session_state.setdefault("_people_memo", {})
    full_key = (key, f["mode"], tuple(sorted(f["selected"])), f["one_row"], f["keep_corr_only"])
    hit = memo.get(slot)
    if hit is not None and hit[0] == full_key:
        return hit[1]
    memo.pop(slot, None)  # eskisini yenisi hesaplanmadan bırak
    people = build_people(contacts() if callable(contacts) else contacts, f)
    memo[slot] = (full_key, people)
    return people


def render_people(people: pd.DataFrame, file_name: str, key: str) -> None:
    column_config = {}
    if "Scopus Profili" in people.columns:
        column_config["Scopus Profili"] = st.column_config.LinkColumn("Scopus Profili", display_text="Profili aç")
    st.dataframe(people, hide_index=True, column_config=column_config, height=520)
    st.download_button(
        label="Excel listesini indir",
        data=lambda: to_excel(people),  # Excel yalnız tıklanınca üretilir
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

def render_server_job(data, f: dict) -> None:
    """Sunucu modu (PARTNER_JOBS_DIR tanımlı): iş kuyruğa yazılır, sonuç e-postayla gider."""
    root = jobs_dir()
    if root is None:
        return
    with st.container(border=True):
        st.markdown("**Sunucuda işle, sonucu e-postayla al**")
        st.caption("Büyük dosyalar için: işlem sunucuda sürer, tarayıcıyı kapatabilirsiniz. Bitince tam Excel "
                   f"(Scopus sorumlu yazarları ve isterseniz tam metinden diğer yazarlar) yalnız @{ALLOWED_DOMAIN} "
                   "adreslerine gönderilir. Kenar çubuğundaki ülke ve liste ayarları uygulanır; dosyalarınız "
                   "iş bitince sunucudan silinir. Okunan makalelerden çıkan yazar e-postaları, aynı makaleler "
                   "yeniden okunmasın diye ortak önbellekte 2 yıl saklanır, sonra silinir.")
        sent = st.session_state.get("server_job")
        if sent and sent["key"] == data["key"]:
            pos = queue_position(root, sent["id"])
            meta = read_json(root / sent["id"] / "meta.json", {})
            if meta.get("status") == "running":
                where = f"işleniyor: {meta.get('progress', '')}"
            else:
                where = f"sırada {pos}. iş" if pos else "tamamlandı; e-postanızı kontrol edin"
            st.success(f"İşiniz alındı (kimlik: {sent['id']}, {where}). Sonuç {sent['email']} adresine gelecek.")
            return
        papers = data["papers"]
        n_doi = int(papers["DOI"].notna().sum()) if "DOI" in papers.columns else 0
        hours = n_doi * 0.55 / 2.5 / 3600  # ~%55 açık erişim, saniyede ~2,5 makale
        with st.form("server_job_form", border=False):
            st.caption(f"Gönderilecek dosyalar ({len(data['files'])}): " + ", ".join(u.name for u in data["files"]))
            email = st.text_input("Sonucun gönderileceği e-posta", placeholder=f"ad.soyad@{ALLOWED_DOMAIN}")
            fulltext = st.checkbox(
                "Tam metinden diğer yazarları da ara (3. sekmedeki işlem)", value=True,
                help=f"Bu dosyalarda tahmini süre: {max(1, round(hours * 60))} dk" if hours < 1 else
                     f"Bu dosyalarda tahmini süre: yaklaşık {hours:.1f} saat")
            enrich = st.checkbox(
                "E-postası hâlâ bilinmeyen hedef yazarları ORCID'den ve diğer açık yayınlarından da ara", value=True,
                help="Tam metin işleminden sonra, PDF indirmeden: herkese açık ORCID adresi ve yazarın PubMed/PMC'deki "
                     "başka makaleleri. Adres yalnız o yazara tek anlamlı bağlanıyorsa eklenir.")
            submitted = st.form_submit_button("Sunucuda işlemeyi başlat", type="primary")
        if submitted:
            if f["mode"] == MODE_SELECT and not f["selected"]:
                st.error("Kenar çubuğundan en az bir ülke seçin.")
            elif not valid_recipient(email):
                st.error(f"Geçerli bir @{ALLOWED_DOMAIN} adresi girin.")
            else:
                try:
                    with st.spinner("Dosyalar sunucuya kaydediliyor…"):
                        meta = create_job(root, [(u.name, u) for u in data["files"]], email, f, fulltext,
                                          enrich_authors=fulltext and enrich)
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    st.session_state["server_job"] = {"key": data["key"], "id": meta["id"], "email": meta["email"]}
                    st.rerun()


def render_analyse(data, f: dict, pending: bool = False) -> None:
    if not data:
        if not pending:  # dosya var ama analiz edilmedi: "Analiz et" düğmesi yukarıda
            st.info("Başlamak için en az bir Scopus CSV dosyası yükleyin.")
        return
    contacts, stats = data["contacts"], data["stats"]
    with st.expander(f"Analiz edilen dosyalar ({data['n_files']}, toplam {_fmt(round(data['total_mb']))} MB)",
                     expanded=data["n_files"] > 1):
        st.dataframe(file_table(data["files"], stats.get("per_file", {})), hide_index=True)
        st.caption(FILES_NOTE)
    for name, message in data["problems"]:
        st.error(f"{name}: {message}")
    if stats["missing_author_cols"]:
        st.warning("Şu sütunlar dosyada yok: " + ", ".join(stats["missing_author_cols"]) +
                   ". E-postalar yine çıkarılır ama ad ve kurum bilgisi eksik kalabilir.")
    if contacts.empty:
        st.warning("Yüklenen dosyalarda e-posta adresi bulunamadı.")
        return

    people = people_for("scopus", data["key"], contacts, f)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Makale", _fmt(stats["papers"]))
    m2.metric("E-postası olan makale", _fmt(stats["papers_with_email"]))
    m3.metric("Farklı e-posta (tümü)", _fmt(contacts["E-posta"].str.lower().nunique()))
    m4.metric("Listelenen kişi", _fmt(len(people)))
    if stats["duplicates"]:
        st.caption(f"Dosyalar arasında tekrar eden {stats['duplicates']} makale bir kez sayıldı.")
    render_server_job(data, f)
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
2. **Otomatik okuma:** PubMed Central'daki makaleler NCBI'nin resmî servisinden toplu ve hızlı alınır;
   diğerlerinin PDF'i her siteye saniyede en fazla bir istekle okunur. En çok yeni adres verebilecek
   makaleler önce okunur. Bot korumasına takılan makale zorlanmaz, bir sonraki adıma bırakılır.
3. **Tarayıcınızla tamamlama:** takılan makaleleri bağlantılarından kendi tarayıcınızda açıp PDF
   olarak kaydedin ve buraya yükleyin. Hangi makale olduğu PDF'teki DOI'den bulunur.

Bulunan adresler kişisel veridir: tek tek iletişim için kullanın, toplu e-posta göndermeyin ve listeyi paylaşmayın.
"""


JOB_WORKERS = 24          # siteler arasında paralel; aynı siteye yine tek istek ve ≥1 sn ara (PoliteFetcher)
REFRESH_SECONDS = 20      # okuma sürerken liste bu aralıkla yenilenir
HEARTBEAT_SECONDS = 90    # sayfa bu kadar süre yoklamazsa (sekme kapandı) iş kendiliğinden durur


def _job_active(job) -> bool:
    return bool(job) and not job["stop"].is_set() and not all(f.done() for f in job["futures"])


def _stop_job(state: dict) -> None:
    job = state.get("job")
    if job:
        job["stop"].set()
        for fut in job["futures"]:
            fut.cancel()


@st.cache_resource
def _shared_cache():
    """Ortak tam metin önbelleği; yalnız kurum sunucusunda (PARTNER_CACHE) açıktır."""
    return open_cache()


def _start_job(dois: list[str], state: dict, retry: bool = False) -> None:
    """Okumayı arka planda başlatır; sonuçlar bitikçe state["results"]'a yazılır.

    retry: geçici hatalı makalelerin yeniden denemesi. İlk turda geçici hata/429 yüzünden erken bırakma
    sınırına ulaşan siteler yeniden denemede anında atlanmasın diye sayaçlar sıfırlanır."""
    _stop_job(state)
    oa, results = state["oa"], state["results"]
    cache = _shared_cache()
    fetcher = state.get("fetcher")
    if not isinstance(fetcher, PoliteFetcher):  # ilk iş ya da kod yeniden yüklendi
        fetcher = state["fetcher"] = PoliteFetcher(min_interval=1.0)
    elif retry:
        fetcher.reset_give_up()
    now = time.monotonic()
    job = {"dois": list(dois), "stop": threading.Event(), "seen": now, "started": now, "refreshed": now,
           "final_shown": False}

    def work(doi: str) -> None:
        if job["stop"].is_set():
            return
        if time.monotonic() - job["seen"] > HEARTBEAT_SECONDS:
            job["stop"].set()
            return
        res = process_paper(doi, oa.get(doi), fetcher)
        results[res["doi"]] = res
        if cache is not None:
            cache.put_result(res)

    pool = ThreadPoolExecutor(max_workers=JOB_WORKERS, thread_name_prefix="tam-metin")
    job["futures"] = [pool.submit(work, d) for d in job["dois"]]
    pool.shutdown(wait=False)  # iş parçacıkları kuyruk bitince kendiliğinden kapanır
    state["job"] = job


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60} dk {seconds % 60:02d} sn" if seconds >= 60 else f"{seconds} sn"


def _job_monitor(state: dict) -> None:
    """İlerleme çubuğu; okuma sürerken 2 sn'de bir kendini, 20 sn'de bir tüm sayfayı yeniler."""
    job = state.get("job")
    if not job:
        return

    @st.fragment(run_every=2 if _job_active(job) else None)
    def monitor():
        job = state.get("job")
        if not job:
            return
        job["seen"] = time.monotonic()
        total = len(job["dois"])
        snap = dict(state["results"])
        done = sum(1 for d in job["dois"] if d in snap)  # iptal edilenler sayılmaz
        ok = sum(1 for d in job["dois"] if snap.get(d, {}).get("status") == ST_OK)
        blocked = sum(1 for d in job["dois"] if snap.get(d, {}).get("status") == ST_BLOCKED)
        text = f"{_fmt(done)}/{_fmt(total)} makale · okunan {_fmt(ok)} · tarayıcıya kalan {_fmt(blocked)}"
        if _job_active(job):
            elapsed = time.monotonic() - job["started"]
            if done >= 5:
                text += f" · kalan süre ~{_duration((total - done) * elapsed / done)}"
            st.progress(done / total, text=text)
            # Liste hesaplaması uzun sürüyorsa (büyük veri) yenileme seyrekleşir; sayfa hiç bitmeyen
            # yenilemelerle kilitlenmesin.
            every = max(REFRESH_SECONDS, 4 * state.get("result_seconds", 0))
            st.caption(f"Bulunan e-postalar aşağıdaki listeye yaklaşık {_duration(every)} arayla eklenir. Sayfayı "
                       "açık tutun; sekmeyi kapatırsanız okuma bir süre sonra durur, okunanlar kaybolmaz.")
            if st.button("Durdur", key="stop_job"):
                _stop_job(state)
                st.rerun()
            if time.monotonic() - job["refreshed"] > every:
                job["refreshed"] = time.monotonic()
                st.rerun()
        else:
            if not job["final_shown"]:  # bitti: listeyi son kez güncelle
                job["final_shown"] = True
                job["ended"] = time.monotonic()
                st.rerun()
            verb = "durduruldu" if job["stop"].is_set() and done < total else "tamamlandı"
            st.success(f"Okuma {verb} ({_duration(job.get('ended', time.monotonic()) - job['started'])}): {text}.")

    monitor()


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
        if _shared_cache() is not None:  # elle yüklenen PDF'in emeği de saklanır
            _shared_cache().put_result(state["results"][doi])
        done[f.file_id] = (f.name, doi, f"{len(emails)} e-posta")


def _nothing_to_query(n_all: int, prefilter: bool, f: dict) -> str:
    """3. sekme: sorgulanacak makale yokken (henüz sorgu yapılmamışsa) gösterilecek bilgi."""
    if not n_all:
        return "Dosyalardaki makalelerin hiçbirinde DOI yok; açık erişim durumu sorgulanamaz."
    if not prefilter:
        return "Sorgulanacak makale yok."
    if f["mode"] == MODE_SELECT and not f["selected"]:
        return ("Kenar çubuğundan en az bir ülke seçin: ülke seçilmeden yalnız ülkesi belirsiz yazarı olan "
                "makaleler sorgulanabilir, bu dosyalarda öyle makale yok.")
    return (f"Ön süzgeçten geçen makale yok: {_fmt(n_all)} makalenin hiçbiri seçilen ölçütlerle yeni adres "
            "veremez (nedenler yukarıda). Kenar çubuğundan ülke seçimini değiştirebilir ya da yukarıdaki "
            "düğmeyi kapatıp tüm makaleleri sorgulayabilirsiniz.")


def _known_authors(papers: pd.DataFrame, contacts: pd.DataFrame, state: dict) -> None:
    """E-postası bilinen yazar kimlikleri: aynı CSV'lerde (sorumlu yazar) ve kurum sunucusunda ortak önbellekte
    (önceki işler). Önbellekten gelenler kişi satırına çevrilir (ağ isteği yok)."""
    known = known_author_emails(contacts)
    state["previous"], state["listed"] = None, contacts
    cache = _shared_cache()
    if cache is not None and len(papers):
        found = cache.get_author_emails(author_ids(papers) - set(known))
        if found:
            state["previous"] = previous_author_contacts(papers, found, contacts)
            state["listed"] = pd.concat([contacts, state["previous"]], ignore_index=True)
            known.update(found)
    state["known_ids"] = frozenset(known)


def _save_known_authors(cache, rows: pd.DataFrame) -> None:
    try:
        cache.put_author_emails(known_author_emails(rows))
    except Exception:  # noqa: BLE001 - önbellek yazılamazsa arayüz sürer
        pass


def _new_contacts(papers: pd.DataFrame, contacts: pd.DataFrame, results: dict, state: dict) -> pd.DataFrame:
    """Tam metinden gelen yeni kişi satırları, artımlı: yalnız sonucu değişen makaleler yeniden işlenir.

    Büyük veride (150 bin makale) tümünü her yenilemede baştan işlemek ~25 sn sürüyordu.
    Bir makalenin satırları yalnız o makaleye ve onun sonucuna bağlı olduğu için artımlı hesap aynı sonucu verir.
    """
    if "paper_doi" not in state:
        state["paper_doi"] = papers["DOI"].map(normalize_doi) if "DOI" in papers.columns else pd.Series(dtype=str)
        state["contact_doi"] = contacts["DOI"].map(normalize_doi)
        state["extra_done"], state["extra_rows"], state["extra_rev"] = {}, None, 0
    done = state["extra_done"]
    changed = {d for d, r in results.items() if done.get(d) != tuple(r["emails"])}
    changed |= {d for d in done if d not in results}  # yeniden denemek için çıkarılanlar
    if changed or state["extra_rows"] is None:
        rows = fulltext_contacts(papers.loc[state["paper_doi"].isin(changed)],
                                 {d: results[d] for d in changed if d in results},
                                 contacts.loc[state["contact_doi"].isin(changed)])
        old = state["extra_rows"]
        if old is not None and len(old):
            old = old.loc[~old["DOI"].map(normalize_doi).isin(changed)]
            rows = pd.concat([old, rows], ignore_index=True) if len(rows) else old.reset_index(drop=True)
        state["extra_rows"] = rows
        for d in changed:
            if d in results:
                done[d] = tuple(results[d]["emails"])
            else:
                done.pop(d, None)
        state["extra_rev"] += 1
    return state["extra_rows"]


def render_excel_completion(f: dict, expanded: bool) -> None:
    """Sunucudan e-postayla gelen Excel'i, kaydedilen PDF'lerle tamamlar (CSV gerekmez)."""
    with st.expander("E-postayla gelen Excel'i tamamla (CSV gerekmez)", expanded=expanded):
        st.markdown(
            "Sunucuda işlenen analizin Excel'indeki **Okunamayan Makaleler** sayfası, en çok yeni adres "
            "verebilecek makaleler başta olacak şekilde sıralıdır. İlk satırlardaki bağlantıları tarayıcınızda "
            "açıp PDF olarak kaydedin, sonra Excel'i ve PDF'leri buraya yükleyin. Yeni adresler **Kişiler** "
            "sayfasına eklenir, tamamlanan makaleler listeden düşer. Excel ve PDF'ler yalnız bu işlem için "
            "okunur, saklanmaz.")
        st.caption(f"Yeni satırlara kenar çubuğundaki ülke süzgeci uygulanır ({_filters_caption(f)}); satır "
                   "biçimi yüklenen Excel'den alınır.")
        book = st.file_uploader("Sonuç Excel'i (.xlsx)", type=["xlsx"], key="fill_excel")
        if not book:
            return
        state = st.session_state.setdefault("excel_fill", {})
        if state.get("file_id") != book.file_id:
            state.clear()
            try:
                state.update(file_id=book.file_id, wb=read_workbook(book.getvalue()), results={}, pdf_done={})
            except NotAResultFile as exc:
                state.update(file_id=book.file_id, error=str(exc))
        if state.get("error"):
            st.error(state["error"])
            return
        wb = state["wb"]
        st.write(f"Okunamayan makale: **{_fmt(len(wb['blocked']))}** · listedeki kişi: **{_fmt(len(wb['people']))}**")
        pdfs = st.file_uploader("Makale PDF'leri", type=["pdf"], accept_multiple_files=True, key="fill_pdfs")
        for pdf in pdfs or []:
            if pdf.file_id in state["pdf_done"]:
                continue
            try:
                doi, result, why = match_pdf(pdf.getvalue(), wb)
            except Exception:  # noqa: BLE001 - bozuk ya da şifreli PDF
                doi, result, why = "", None, "PDF okunamadı"
            if result:
                state["results"][doi] = result
                if _shared_cache() is not None:
                    _shared_cache().put_result(result)
            state["pdf_done"][pdf.file_id] = (pdf.name, doi, why)
        log = [state["pdf_done"][p.file_id] for p in pdfs or [] if p.file_id in state["pdf_done"]]
        for name, doi, why in log:
            if not doi:
                st.warning(f"{name}: {why}")
        if not state["results"]:
            return
        out_key = (tuple(sorted(state["results"])), f["mode"], tuple(sorted(f["selected"])), f["keep_corr_only"])
        if state.get("out_key") != out_key:  # Excel yalnız PDF'ler ya da ayarlar değişince yeniden üretilir
            with st.spinner("Excel hazırlanıyor…"):
                state["out"] = complete(wb, state["results"], f)
            state["out_key"] = out_key
        data, stats = state["out"]
        st.success(f"{stats['pdf']} makale tamamlandı: {_fmt(stats['new_emails'])} yeni e-posta, listeye "
                   f"{_fmt(stats['added_rows'])} satır eklendi. Okunamayan makale kaldı: {_fmt(stats['remaining'])}.")
        st.download_button("Güncel Excel'i indir", data, file_name=book.name.replace(".xlsx", "") + "_tamamlandi.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           type="primary", key="fill_download")


def _filters_caption(f: dict) -> str:
    return {MODE_SELECT: "seçilen ülkeler", MODE_NO_TR: "Türkiye hariç"}.get(f["mode"], "tüm dünya")


def render_fulltext(data, f: dict) -> None:
    st.markdown(FULLTEXT_INTRO)
    no_data = not data or data["contacts"].empty
    render_excel_completion(f, expanded=no_data)
    if no_data:
        st.info("Tarayıcıda okumak için önce **2. CSV'yi yükle ve analiz et** sekmesinde Scopus dosyalarını "
                "yükleyip **Analiz et**'e basın.")
        return
    papers, contacts = data["papers"], data["contacts"]
    if "DOI" not in papers.columns:
        st.warning("Dosyalarda DOI sütunu yok; Scopus'tan dışa aktarırken **DOI** alanını işaretleyin.")
        return

    state = st.session_state.setdefault("fulltext", {})
    if state.get("key") != data["key"]:  # dosyalar değişti: baştan
        _stop_job(state)
        state.clear()
        state.update(key=data["key"], oa=None, results={}, asked=set(), eligible={})
        _known_authors(papers, contacts, state)
    known_ids = state["known_ids"]

    st.subheader("1 · Açık erişim durumu")
    prefilter = st.toggle(
        "Yalnız seçilen ülke/e-postasız yazarı olan makaleleri sorgula", value=True, key="ft_prefilter",
        help="Açıkken yeni adres veremeyeceği bilinen makaleler hiç sorgulanmaz ve indirilmez: tüm yazarları seçilen "
             "ülkelerin dışında (ya da Türkiye hariç modunda tümü Türkiye'de) olan makaleler ve tüm yazarlarının "
             "e-postası zaten bilinen makaleler. Ülkesi belirsiz yazarı olan makale sorgulanır.")
    all_dois = sorted({d for d in papers["DOI"].map(normalize_doi) if d})
    if prefilter:
        fkey = (f["mode"], frozenset(f["selected"]))
        if fkey not in state["eligible"]:
            state["eligible"][fkey] = eligible_dois(papers, f, normalize_doi, known_ids)
        dois, skipped = state["eligible"][fkey]
        dois = sorted(dois)
        if skipped:
            st.caption(f"Ön süzgeç: {_fmt(sum(skipped.values()))} / {_fmt(len(all_dois))} makale sorgulanmayacak ("
                       + "; ".join(f"{k}: {_fmt(v)}" for k, v in skipped.items()) + ").")
    else:
        dois = all_dois
    if state.get("previous") is not None and len(state["previous"]):
        st.caption(f"{_fmt(state['previous']['E-posta'].str.lower().nunique())} e-posta bu sunucudaki önceki "
                   "işlerden, Scopus yazar kimliğiyle geldi (ağ isteği yok).")
    to_ask = [d for d in dois if d not in state["asked"]]
    if to_ask:
        first = state["oa"] is None
        if first:
            st.write(f"{_fmt(len(dois))} makale sorgulanacak. Durum OpenAlex'ten sorgulanır "
                     f"(yaklaşık {max(1, round(len(to_ask) / 200 * 0.7 / 60))} dk; makale indirilmez).")
        else:
            st.info(f"Süzgeç değişti: {_fmt(len(to_ask))} makalenin açık erişim durumu henüz sorgulanmadı.")
        if st.button("Açık erişim durumunu sorgula" if first else f"Kalan {_fmt(len(to_ask))} makaleyi sorgula",
                     type="primary", key="oa_query"):
            bar = st.progress(0.0, text="OpenAlex sorgulanıyor…")
            cache = _shared_cache()
            show = lambda d, t, label: bar.progress(min(1.0, d / max(t, 1)),  # noqa: E731
                                                    text=f"Açık erişim ({label}): {_fmt(d)}/{_fmt(t)}")
            found = cached_lookup(to_ask, lookup_open_access, cache, progress=show)
            # kapalı makaleler dahil PubMed üstverisi; sunucuda Springer anahtarı varsa Springer XML
            state["oa_notes"] = state.get("oa_notes", []) + add_oa_layers(found, REAL_NET, cache, progress=show)
            state["oa"] = {**(state["oa"] or {}), **found}
            state["asked"].update(to_ask)
            if cache is not None:
                hits = usable_cached(cache.get_results([d for d in to_ask if needs_reading(found.get(d))]), found)
                state["results"].update(hits)
                state["from_cache"] = state.get("from_cache", 0) + len(hits)
                _save_known_authors(cache, contacts)
            st.rerun()
        if first:
            return
    if state["oa"] is None:  # hiç sorgu yapılmadı ve sorulacak makale yok: boş "0" metrikleri gösterme
        st.info(_nothing_to_query(len(all_dois), prefilter, f))
        return

    oa = state["oa"]
    results = dict(state["results"])  # arka plan işi yazarken sabit bir kopya üzerinden çalış
    asked = [d for d in dois if d in state["asked"]]
    n_oa = sum(1 for d in asked if d in oa and oa[d]["is_oa"])
    n_closed = sum(1 for d in asked if d in oa and not oa[d]["is_oa"])
    c1, c2, c3 = st.columns(3)
    c1.metric("Açık erişim", _fmt(n_oa))
    c2.metric("Abonelikli (indirilmez)", _fmt(n_closed))
    c3.metric("OpenAlex'te bulunamadı", _fmt(len(asked) - n_oa - n_closed))
    n_meta = sum(1 for d in asked if d in oa and not oa[d]["is_oa"] and oa[d].get("pubmed_emails"))
    if n_meta:
        st.caption(f"Abonelikli makalelerden {_fmt(n_meta)}'inin PubMed kaydında yazar e-postası var; bunlar makale "
                   "indirilmeden PubMed üstverisinden alınır.")
    for note in state.get("oa_notes", []):
        st.caption(note)

    st.subheader("2 · Otomatik okuma")
    running = _job_active(state.get("job"))
    pending = [d for d in dois if needs_reading(oa.get(d)) and d not in results]
    read = sum(1 for r in results.values() if r["status"] == ST_OK)
    st.write(f"Okunan: **{_fmt(read)}** · sırada: **{_fmt(len(pending))}**")
    if state.get("from_cache"):
        st.caption(f"{_fmt(state['from_cache'])} makale bu sunucuda daha önce okunmuştu; sonuçları önbellekten "
                   "geldi, yeniden okunmadı. Okuma sonuçları 2 yıl saklanır, sonra silinir.")
    if pending and not running:
        st.caption(f"Tahmini süre: yaklaşık {max(1, round(len(pending) / 60))} dk. Okuma arka planda sürer; "
                   "bulunanlar listeye parça parça eklenir, istediğiniz an durdurabilirsiniz.")
        if st.button(f"Okumayı başlat ({_fmt(len(pending))} makale)", type="primary", key="start_job"):
            _start_job(prioritize(pending, oa, paper_scores(papers, normalize_doi, known_ids)), state)
            st.rerun()
    _job_monitor(state)

    st.subheader("3 · Tarayıcınızla tamamlayın")
    blocked = [r for r in results.values() if r["status"] == ST_BLOCKED]
    hidden = 0
    if blocked and "DOI" in papers.columns:  # hedef yazarlarının hepsinin adresi başka yoldan bulunduysa gizlenir
        enriched = state.get("enriched")
        key = (state.get("extra_rev"), state.get("enriched_rev", 0), len(blocked), str(f))
        if state.get("blocked_keep", (None,))[0] != key:  # büyük veride her yenilemede baştan hesaplanmasın
            known_now = set(known_ids)
            for rows in (state.get("extra_rows"), enriched):
                if rows is not None and len(rows):
                    known_now |= set(known_author_emails(rows))
            subset = papers.loc[papers["DOI"].map(normalize_doi).isin({r["doi"] for r in blocked})]
            state["blocked_keep"] = (key, set(eligible_dois(subset, f, normalize_doi, frozenset(known_now))[0]))
        keep = state["blocked_keep"][1]
        hidden = len(blocked) - sum(1 for r in blocked if r["doi"] in keep)
        blocked = [r for r in blocked if r["doi"] in keep]
    if hidden:
        st.caption(f"Okunamayan {_fmt(hidden)} makale listede yok: hedef ülkelerdeki tüm yazarlarının adresi başka "
                   "yoldan (PubMed üstverisi, diğer makaleler, ORCID) bulundu.")
    if blocked:
        blank = pd.Series("", index=papers.index)
        title_of = {normalize_doi(d): (t, y) for d, t, y in
                    zip(papers["DOI"], papers.get("Title", blank).fillna(""), papers.get("Year", blank).fillna(""))}
        scores = state.setdefault("scores", paper_scores(papers, normalize_doi, known_ids))
        table = pd.DataFrame([{
            "E-postasız yazar": scores.get(r["doi"], 0), "Aç": r["link"], "Neden": reason_kind(r["note"]),
            "Yıl": title_of.get(r["doi"], ("", ""))[1], "Makale": title_of.get(r["doi"], ("", ""))[0],
            "DOI": r["doi"], "Ayrıntı": r["note"],
        } for r in blocked]).sort_values("E-postasız yazar", ascending=False, kind="stable")
        st.write(f"**{_fmt(len(blocked))}** açık erişimli makale otomatik okunamadı. Bağlantıdan açın, PDF'i "
                 "kaydedin ve aşağıya yükleyin (birden çok PDF'i aynı anda seçebilirsiniz). Liste, en çok yeni "
                 "adres verebilecek makaleler (e-postası bilinmeyen yazar sayısı) başta olacak şekilde sıralıdır.")
        st.caption("Nedenler: " + ", ".join(f"{k} ({v})" for k, v in table["Neden"].value_counts().items()))
        retry = [r["doi"] for r in blocked if reason_kind(r["note"]) in RETRYABLE]
        if retry and not running and st.button(
                f"Geçici hatalı {len(retry)} makaleyi yeniden dene",
                help="Bağlantı hatası, zaman aşımı, sunucu hatası ya da okunamayan PDF. "
                     "Bot doğrulaması ve erişim reddi yeniden denenmez.", key="retry_job"):
            for d in retry:
                state["results"].pop(d, None)
            _start_job(retry, state, retry=True)
            st.rerun()
        if core_key() and not running and st.button(
                f"Okunamayan {_fmt(len(blocked))} makaleyi CORE'daki kopyalarından dene", key="core_try",
                help="CORE (kurum arşivlerinin toplayıcısı) resmî API'sinden tam metin; yalnız sunucuda anahtar "
                     "tanımlıysa görünür. Kota dolarsa adım kendiliğinden durur."):
            bar = st.progress(0.0, text="CORE sorgulanıyor…")
            changed, note = apply_core(state["results"], [r["doi"] for r in blocked], REAL_NET,
                                       progress=lambda d, t: bar.progress(d / max(t, 1), text=f"CORE: {d}/{t}"))
            cache = _shared_cache()
            if cache is not None and changed:
                cache.put_results(changed)
            state["oa_notes"] = state.get("oa_notes", []) + ([note] if note else []) + [
                f"CORE: {len(changed)} makale okundu."]
            st.rerun()
        st.dataframe(table, hide_index=True, height=300, column_config={
            "Aç": st.column_config.LinkColumn("Aç", display_text="Makaleyi aç", width="small"),
            "E-postasız yazar": st.column_config.NumberColumn(
                "E-postasız yazar", width="small",
                help="Scopus'ta e-postası bulunmayan yazar sayısı: makalenin verebileceği yeni adres sayısı."),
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

    started = time.monotonic()
    results = {d: dict(r) for d, r in state["results"].items()}  # yüklenen PDF'ler ve yeni bitenler dahil (kopya)
    add_metadata_emails(results, oa)  # PubMed üstverisindeki adresler (engellenen makalelerde de)
    extra = _new_contacts(papers, state["listed"], results, state)
    rev = state["extra_rev"]
    cache = _shared_cache()
    if cache is not None and state.get("authors_saved_rev") != rev and len(extra):
        _save_known_authors(cache, extra)  # tam metinde yazara bağlanan adresler sonraki işler için
        state["authors_saved_rev"] = rev
    _render_author_search(papers, f, state, extra)
    st.subheader("Sonuç")
    try:
        _render_results(data, f, state, results, extra, contacts, rev)
    finally:
        state["result_seconds"] = time.monotonic() - started


MAX_TARGETS_BROWSER = 3_000  # tarayıcıdan yazar odaklı aramada en çok bu kadar hedef yazar (fazlası sunucu işinde)


def _render_author_search(papers: pd.DataFrame, f: dict, state: dict, extra: pd.DataFrame) -> None:
    """4. adım: makale katmanlarından sonra e-postası hâlâ bilinmeyen hedef yazarlar (ORCID, diğer açık yayınlar)."""
    st.subheader("4 · Yazar odaklı arama")
    done = state.get("enriched_stats")
    if done:
        st.caption(f"Aranan hedef yazar: {_fmt(done['hedef'])}"
                   + (f" (son 30 günde aranıp bulunamayan {_fmt(done['atlanan'])} yazar atlandı)"
                      if done.get("atlanan") else "")
                   + f"; ORCID'den bulunan: {_fmt(done['orcid'])}; diğer açık "
                   f"yayınlarından bulunan: {_fmt(done['cross'])}." + (f" {done['not']}" if done["not"] else ""))
    if _job_active(state.get("job")):
        st.caption("Okuma bitince e-postası hâlâ bilinmeyen yazarları ORCID'den ve diğer açık yayınlarından "
                   "arayabilirsiniz.")
        return
    if f["mode"] == MODE_SELECT and not f["selected"]:
        return
    st.caption("PDF indirmeden: e-postası hâlâ bilinmeyen hedef yazarların herkese açık ORCID adresi ve PubMed/PMC'deki "
               "başka makalelerinde yazdıkları adres aranır. Adres yalnız o yazara tek anlamlı bağlanıyorsa eklenir. "
               f"Tarayıcıdan en çok {_fmt(MAX_TARGETS_BROWSER)} yazar aranır (çok makalesi olanlar önce); "
               "daha fazlası için sunucuda işleyin.")
    if not st.button("E-postasız hedef yazarları ORCID'den ve diğer açık yayınlarından ara", key="author_search"):
        return
    listed = state["listed"]
    so_far = pd.concat([x for x in (listed, extra) if len(x)] or [listed], ignore_index=True)
    known = set(state["known_ids"]) | set(known_author_emails(extra))
    status = st.empty()
    rows, stats = enrich_authors(papers, f, frozenset(known), so_far, REAL_NET, _shared_cache(),
                                 progress=lambda text: status.caption(text), limit=MAX_TARGETS_BROWSER)
    state["enriched"], state["enriched_stats"] = rows, stats
    state["enriched_rev"] = state.get("enriched_rev", 0) + 1  # her aramada artar: aynı sayıda satır da yeni sonuçtur
    st.rerun()


def _render_results(data, f: dict, state: dict, results: dict, extra: pd.DataFrame,
                    contacts: pd.DataFrame, rev) -> None:
    previous = state.get("previous")
    if previous is not None and len(previous):
        extra = pd.concat([previous, extra], ignore_index=True) if len(extra) else previous
    enriched = state.get("enriched")
    if enriched is not None and len(enriched):
        extra = pd.concat([extra, enriched], ignore_index=True) if len(extra) else enriched
    if extra.empty:
        st.info("Henüz tam metinden yeni e-posta bulunmadı.")
        return
    m1, m2, m3 = st.columns(3)
    m1.metric("Tam metni okunan makale", _fmt(sum(1 for r in results.values() if r["status"] == ST_OK)))
    m2.metric("Yeni e-posta", _fmt(extra["E-posta"].str.lower().nunique()))
    m3.metric("Yazara bağlanan", _fmt(int((extra["Eşleşme"] == MATCH_TEXT_AUTHOR).sum())))

    only_new = st.toggle("Yalnız tam metinden gelen yeni kişileri göster", value=False,
                         help="Kapalıyken liste, 2. sekmedeki sorumlu yazarlarla birleşik gösterilir.")
    if f["mode"] == MODE_SELECT and not f["selected"]:
        st.info("Kenar çubuğundan en az bir ülke seçin.")
        return
    people = people_for("fulltext", (data["key"], only_new, rev, state.get("enriched_rev", 0)), lambda: extra if only_new else pd.concat(
        [contacts.assign(Kaynak=SOURCE_SCOPUS), extra], ignore_index=True), f)
    if people.empty:
        st.warning("Seçilen ölçütlere uyan kişi bulunamadı.")
        return
    render_people(people, "uluslararasi_partnerler_tam_metin.xlsx", key="fulltext")


# --------------------------------------------------------------------------- #
# Arayüz
# --------------------------------------------------------------------------- #

LOGIN_STEP = """
**Önce:** [Scopus](https://www.scopus.com)'a kampüs ağından ya da üniversitenin VPN'iyle girin ve aramanızı
yapın. Aramayı **1. Scopus'ta ara** sekmesinde de hazırlayabilirsiniz. Sonra:
"""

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
    with st.expander("Scopus'tan CSV nasıl indirilir? (adım adım)", expanded=not uploaded):
        st.markdown(LOGIN_STEP + EXPORT_STEPS)
    data = None
    if uploaded:
        # Dosyalar yüklenirken analiz yapılmaz: kullanıcı hepsi bitince "Analiz et"e basar. Böylece her yeni
        # dosyada tüm dosyalar baştan işlenmez ve analiz edilen/gönderilen dosyalar kullanıcının gözü önündedir.
        files_key = tuple((f.name, f.size, f.file_id) for f in uploaded)
        analysed = st.session_state.get("analysed_key")
        if analysed != files_key:
            st.markdown(f"**Sunucuya ulaşan dosyalar ({len(uploaded)})**")
            st.dataframe(file_table(uploaded), hide_index=True)
            st.caption("Tüm dosyaların yüklenmesi bitince **Analiz et**'e basın. " + FILES_NOTE)
            if analysed:
                st.warning("Dosyalar değişti: önceki analiz geçersiz. Yeniden analiz edin.")
            if st.button("Analiz et", type="primary", key="analyse_files"):
                st.session_state["analysed_key"] = files_key
                st.rerun()  # yukarıdaki liste ve uyarı ekrandan kalksın
        if analysed == files_key:
            with st.spinner("Dosyalar işleniyor…"):
                contacts, stats, problems, papers = analyse(files_key, uploaded)
            data = {"key": files_key, "contacts": contacts, "stats": stats, "problems": problems, "papers": papers,
                    "total_mb": sum(f.size for f in uploaded) / 1e6, "n_files": len(uploaded), "files": uploaded}

filters = sidebar_filters(data)

with tab_analyse:
    render_analyse(data, filters, pending=bool(uploaded))

with tab_fulltext:
    render_fulltext(data, filters)
