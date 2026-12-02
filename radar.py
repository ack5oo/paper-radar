"""매일 저널 RSS + Crossref + OpenAlex를 훑어 (반응 OR 재료) 키워드에 맞는 신규 논문을 data/에 저장.
v2: 게재일 필터(최근 3일), DOI·초록 보강(Crossref/OpenAlex), DOI 기준 중복 제거.
v3: 초록 없는 후보는 OpenAlex에서 초록을 먼저 일괄 조회한 뒤 키워드 판정 (ACS·RSC 누락 보완).
v4: - 텍스트 정규화: Wiley 유니코드 하이픈(‐ U+2010 등)·첨자 태그(NH<sub>3</sub>)·유니코드 첨자(NH₃) → 키워드가 제대로 맞도록
    - 수집 경로 3번째 추가: OpenAlex 저널별 목록 (Nature 자매지 RSS가 8건만 주는 문제, ACS RSS 403 등 보완)
    - 경로별 진단: 저널마다 RSS/Crossref/OpenAlex가 각각 몇 건 잡았고 합치면 몇 건인지 기록
    - 보류(초록 없음) 항목을 data/pending.json에 저장해 최대 14일 재시도 (3일 창 밖으로 사라지던 문제)
    - 초록을 끝내 못 받은 신규 항목은 latest.json의 unresolved에 제목 목록으로 남김 (브리핑에서 제목으로 판정)
    - RSS content:encoded도 초록 후보로 읽음, url이 빈 저널은 RSS 건너뜀
    - seen.json을 {키: 처음 본 날짜}로 저장하고 오래된 것부터 정리 (예전엔 알파벳 순으로 잘림)
    - 연락용 메일 주소는 환경변수 RADAR_MAIL에서 읽음 (Crossref·OpenAlex polite pool용)"""
import json, os, re, time, html, datetime as dt, pathlib, calendar, unicodedata
from collections import defaultdict
import feedparser, requests

ROOT = pathlib.Path(__file__).parent
DATA = ROOT / "data"; DATA.mkdir(exist_ok=True)
FEEDS = json.loads((ROOT / "feeds.json").read_text())
KW = json.loads((ROOT / "keywords.json").read_text())
SEEN_F, PEND_F = DATA / "seen.json", DATA / "pending.json"
MAIL = os.environ.get("RADAR_MAIL", "")
MQ = f"&mailto={MAIL}" if MAIL else ""
UA = {"User-Agent": "paper-radar/4.0" + (f" (mailto:{MAIL})" if MAIL else "")}
KST = dt.timezone(dt.timedelta(hours=9))
today = dt.datetime.now(KST).date()
since = today - dt.timedelta(days=3)   # 색인 지연 대비 3일 겹쳐 조회, seen으로 중복 제거
PENDING_DAYS = 14                      # 초록 없는 보류 항목 재시도 기간
SEEN_DAYS = 365                        # seen 보관 기간

# seen: v3는 리스트, v4는 {키: 처음 본 날짜}
_raw = json.loads(SEEN_F.read_text()) if SEEN_F.exists() else {}
seen = {k: str(today) for k in _raw} if isinstance(_raw, list) else dict(_raw)
def mark(key): seen.setdefault(key, str(today))

# ---------- 텍스트 정규화 ----------
DASH = re.compile(r"[‐‑‒–—―−﹣－]")
SUBSUP = re.compile(r"</?(?:jats:)?(?:sub|sup|inf|i|b|italic|bold)\b[^>]*>", re.I)
def clean(s):
    s = html.unescape(s or "")
    s = SUBSUP.sub("", s)                     # NH<sub>3</sub> → NH3 (예전엔 "NH 3"이 돼서 NH3 패턴이 안 맞음)
    s = re.sub(r"<[^>]+>", " ", s)
    s = unicodedata.normalize("NFKC", s)      # NH₃ → NH3, ⁻ → −
    s = s.replace("­", "")               # soft hyphen
    s = DASH.sub("-", s)                      # Single‐Atom(U+2010) → Single-Atom
    return re.sub(r"\s+", " ", s).strip()

def comp(d): return {k: re.compile("|".join(v), re.I) for k, v in d.items()}
RX, MX, STAR = comp(KW["reactions"]), comp(KW["materials"]), re.compile("|".join(KW["starred"]), re.I)
ELECTRO = re.compile(r"electro(?!magnetic)|overpotential|\bRHE\b|fuel cell|battery|electrolyzer|electrolyser|faradaic", re.I)
DOI_RX = re.compile(r"10\.\d{4,9}/[^\s?#\"<>]+")

def classify(text):
    return [k for k, x in RX.items() if x.search(text)], [k for k, x in MX.items() if x.search(text)]

def get(url, **kw):
    for i in range(2):
        try:
            r = requests.get(url, headers=UA, timeout=40, **kw)
            if r.status_code == 429: time.sleep(30); continue
            return r
        except Exception: time.sleep(5)
    return None

def oa_abstract(inv):
    if not inv: return ""
    pos = sorted((p, w) for w, ps in inv.items() for p in ps)
    return " ".join(w for _, w in pos)

# ---------- 후보 관리 ----------
cands, status = {}, []
_pend_raw = json.loads(PEND_F.read_text()) if PEND_F.exists() else {}
pending = {k: v for k, v in _pend_raw.items() if k not in seen}   # 이전 날 보류분 이어받기
track = defaultdict(lambda: defaultdict(set))                     # 저널 → 경로 → 키 (진단용)

def recent(date):  # 날짜를 모르면 일단 최근으로 취급
    return not date or date[:10] >= str(since)

def judge(key, rec):
    r, m = classify(f"{rec['title']} {rec['abstract']}")
    if r or m:
        cands[key] = rec
    elif rec["doi"] and len(rec["abstract"]) < 200 and (recent(rec["date"]) or rec.get("first_seen")):
        rec.setdefault("first_seen", str(today))
        pending[key] = rec        # 초록이 없어서 판정 불가 → 보류 (최대 PENDING_DAYS일 재시도)

def add(journal, title, link, doi, date, abstract, src):
    doi = (doi or "").lower().strip().rstrip(".")
    key = doi or link or title.lower()
    if recent(date): track[journal][src].add(key)
    if key in seen: return
    abstract = abstract or ""
    for store in (cands, pending):
        if key in store:                     # 다른 경로에서 이미 받음 → 초록·날짜만 보강
            old = store[key]
            old["date"] = old["date"] or date or ""
            if len(abstract) > len(old["abstract"]):
                old["abstract"] = abstract
                if store is pending and len(abstract) >= 100:
                    judge(key, pending.pop(key))
            return
    judge(key, dict(journal=journal, title=title, link=link, doi=doi, date=date or "",
                    abstract=abstract, source=src))

def entry_date(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return dt.datetime.fromtimestamp(calendar.timegm(t), dt.timezone.utc).isoformat() if t else ""

# ---------- 1) RSS ----------
rss_n = {}
for f in FEEDS:
    if not f.get("url"): continue
    r = get(f["url"])
    if r is None: status.append(f"{f['journal']}: RSS 실패"); continue
    feed = feedparser.parse(r.content)
    rss_n[f["journal"]] = len(feed.entries)
    status.append(f"{f['journal']}: RSS {r.status_code}, {len(feed.entries)}건")
    for e in feed.entries:
        doi = (e.get("prism_doi") or e.get("dc_identifier") or "").replace("doi:", "")
        if not DOI_RX.match(doi):
            mm = DOI_RX.search(e.get("link", "") + " " + e.get("id", ""))
            doi = mm.group(0) if mm else ""
        summ = clean(e.get("summary", ""))
        body = clean(" ".join(c.get("value", "") for c in e.get("content", []) or []))
        add(f["journal"], clean(e.get("title")), e.get("link", ""), doi,
            entry_date(e), body if len(body) > len(summ) else summ, "rss")
    time.sleep(1)

# ---------- 2) Crossref (저널별 순차) ----------
for f in FEEDS:
    r = get(f"https://api.crossref.org/journals/{f['issn']}/works?filter=from-created-date:{since},"
            f"type:journal-article&rows=1000&select=DOI,title,abstract,created{MQ}")
    items = r.json()["message"]["items"] if (r is not None and r.ok) else []
    code = r.status_code if r is not None else "실패"
    status.append(f"{f['journal']}: Crossref {code}, {len(items)}건" + (" ← ISSN 확인 필요" if code == 404 else ""))
    for it in items:
        doi = it.get("DOI", "")
        add(f["journal"], clean((it.get("title") or [""])[0]), f"https://doi.org/{doi}", doi,
            it.get("created", {}).get("date-time", ""), clean(it.get("abstract", "")), "crossref")
    time.sleep(2)

# ---------- 3) OpenAlex 저널별 목록 (v4) ----------
#  RSS가 잘리거나(Nature 자매지 8건) 막힌(ACS 403·RSC 실패) 저널 보완 + 초록 확보
for f in FEEDS:
    n, cursor, ok = 0, "*", True
    for _ in range(10):  # 페이지당 200건, 최대 2000건
        r = get("https://api.openalex.org/works?filter=primary_location.source.issn:" + f["issn"]
                + f",from_publication_date:{since},type:article|review"
                + "&select=doi,display_name,abstract_inverted_index,publication_date"
                + f"&per_page=200&cursor={cursor}{MQ}")
        if r is None or not r.ok: ok = False; break
        j = r.json()
        for w in j.get("results", []):
            doi = (w.get("doi") or "").lower().replace("https://doi.org/", "")
            if not doi: continue
            n += 1
            add(f["journal"], clean(w.get("display_name")), f"https://doi.org/{doi}", doi,
                w.get("publication_date") or "", clean(oa_abstract(w.get("abstract_inverted_index"))), "openalex")
        cursor = (j.get("meta") or {}).get("next_cursor")
        if not cursor or not j.get("results"): break
        time.sleep(1)
    status.append(f"{f['journal']}: OpenAlex {'200' if ok else '실패'}, {n}건")
    time.sleep(1)

# ---------- 경로별 진단 ----------
for f in FEEDS:
    t = track.get(f["journal"], {})
    u = set().union(*t.values()) if t else set()
    if not u: status.append(f"[진단] {f['journal']}: 최근 3일 0건 ← 수집 경로 전부 확인 필요"); continue
    only = {s: len(t[s] - set().union(*(t[o] for o in t if o != s))) for s in t}
    line = f"[진단] {f['journal']}: 합계 {len(u)}건 (" + ", ".join(f"{s} {len(t[s])}" for s in ("rss", "crossref", "openalex") if s in t) + ")"
    rn = rss_n.get(f["journal"])
    if rn is not None and rn <= 10 and len(u) > rn: line += f" ← RSS가 {rn}건만 제공(잘림 의심)"
    if any(only.values()): line += " / 단독 수집: " + ", ".join(f"{s} {v}" for s, v in only.items() if v)
    status.append(line)

# ---------- 보류 항목 초록을 OpenAlex에서 50개씩 일괄 조회 → 재판정 ----------
def openalex_batch(recs):
    got = {}
    dois = [c["doi"] for c in recs if "|" not in c["doi"] and "," not in c["doi"]]
    for i in range(0, len(dois), 50):
        chunk = dois[i:i + 50]
        r = get("https://api.openalex.org/works?filter=doi:" + "|".join(chunk)
                + f"&per_page=50&select=doi,abstract_inverted_index,publication_date{MQ}")
        if r is not None and r.ok:
            for w in r.json().get("results", []):
                d = (w.get("doi") or "").lower().replace("https://doi.org/", "")
                got[d] = (clean(oa_abstract(w.get("abstract_inverted_index"))), w.get("publication_date") or "")
        time.sleep(1)
    return got

oa_hit = oa_rescued = expired = 0
n_pending = len(pending)
unresolved = []
if pending:
    got = openalex_batch(list(pending.values()))
    for key in list(pending):
        c = pending[key]
        ab, pdate = got.get(c["doi"], ("", ""))
        c["date"] = c["date"] or pdate
        if len(ab) >= 100:
            oa_hit += 1
            c["abstract"] = ab
            del pending[key]
            r, m = classify(f"{c['title']} {ab}")
            if r or m: cands[key] = c; oa_rescued += 1
            else: mark(key)
            continue
        age = (today - dt.date.fromisoformat(c.get("first_seen", str(today)))).days
        if c.get("first_seen") == str(today):
            unresolved.append({k: c[k] for k in ("journal", "title", "doi", "date")})
        if age >= PENDING_DAYS:
            del pending[key]; mark(key); expired += 1
status.append(f"OpenAlex 초록 조회: 보류 {n_pending}건 → 초록 확보 {oa_hit}건 → 후보 편입 {oa_rescued}건"
              f" / 계속 보류 {len(pending)}건(오늘 신규 {len(unresolved)}건은 unresolved에 제목 기록) / {PENDING_DAYS}일 만료 {expired}건")

# ---------- 최종 판정 ----------
papers = {}
for c in cands.values():
    if not c["doi"]:
        pii = re.search(r"/pii/(S?[0-9X]+)", c["link"])
        if pii:
            r = get(f"https://api.crossref.org/works?filter=alternative-id:{pii.group(1)}&rows=1"
                    f"&select=DOI,created,abstract{MQ}")
            if r is not None and r.ok and r.json()["message"]["items"]:
                it = r.json()["message"]["items"][0]
                c["doi"] = it["DOI"].lower()
                c["date"] = c["date"] or it.get("created", {}).get("date-time", "")
                c["abstract"] = c["abstract"] or clean(it.get("abstract", ""))
            time.sleep(1)
    if c["doi"] and (len(c["abstract"]) < 200 or not c["date"]):
        r = get(f"https://api.openalex.org/works/doi:{c['doi']}" + (f"?mailto={MAIL}" if MAIL else ""))
        if r is not None and r.ok:
            w = r.json()
            ab = clean(oa_abstract(w.get("abstract_inverted_index")))
            if len(ab) > len(c["abstract"]): c["abstract"] = ab
            c["date"] = c["date"] or w.get("publication_date", "")
        time.sleep(1)
    if c["doi"]: c["link"] = f"https://doi.org/{c['doi']}"
    key = c["doi"] or c["link"]
    if key in seen or key in papers: continue      # RSS(pii)·Crossref(DOI)로 따로 들어온 같은 논문
    mark(key)
    # 게재일 필터: 날짜를 알면 최근 3일 이내만 (보류에서 늦게 살아난 항목은 예외)
    if c["date"] and c["date"][:10] < str(since) and not c.get("first_seen"):
        continue
    text = f"{c['title']} {c['abstract']}"
    r_, m_ = classify(text)
    # 반응 OR 재료. 재료만 맞는 경우엔 전기화학 문맥이 있어야 함(구조재 HEA·열촉매 SAC 제외)
    #  단, 초록이 없어 전기화학 문맥을 확인할 수 없으면 버리지 않고 electro_unverified로 넘김 (브리핑에서 판정)
    no_abs = len(c["abstract"]) < 200
    if not r_ and not (m_ and (ELECTRO.search(text) or no_abs)): continue
    c.update(reactions=r_, materials=m_, starred=bool(STAR.search(text)),
             abstract=c["abstract"][:2500], date_unknown=not c["date"],
             electro_unverified=bool(not r_ and no_abs and not ELECTRO.search(text)))
    papers[key] = c

hits = sorted(papers.values(), key=lambda h: (not h["starred"], not (h["reactions"] and h["materials"]), h["journal"]))
out = {"run_date_kst": str(today), "since": str(since), "count": len(hits), "papers": hits,
       "unresolved_note": "초록을 아직 못 받아 키워드 판정을 못 한 오늘 신규 논문(제목만). 제목으로 직접 판단할 것.",
       "unresolved": unresolved, "feed_status": status}
(DATA / "latest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
(DATA / f"{today}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
cut = str(today - dt.timedelta(days=SEEN_DAYS))
SEEN_F.write_text(json.dumps({k: v for k, v in seen.items() if v >= cut}, ensure_ascii=False))
PEND_F.write_text(json.dumps(pending, ensure_ascii=False))

md = [f"# {today} 신규 논문 ({len(hits)}편, {since} 이후)\n"]
for h in hits:
    md.append(f"- {'★ ' if h['starred'] else ''}**{h['title']}** — *{h['journal']}* ({h['date'][:10] or '날짜 미확인'})  \n"
              f"  {'/'.join(h['reactions'])} × {'/'.join(h['materials'])} · {h['link']} · 초록 {'있음' if len(h['abstract'])>200 else '없음'}")
if unresolved:
    md.append(f"\n<details><summary>초록 미확보로 판정 보류 ({len(unresolved)}편, 제목만)</summary>\n\n"
              + "\n".join(f"- {u['title']} — *{u['journal']}* · https://doi.org/{u['doi']}" for u in unresolved) + "\n</details>")
md.append("\n<details><summary>수집 상태</summary>\n\n" + "\n".join(f"- {s}" for s in status) + "\n</details>")
(DATA / "latest.md").write_text("\n".join(md))
print("\n".join(status)); print(f"HITS: {len(hits)}  UNRESOLVED: {len(unresolved)}")
