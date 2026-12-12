"""Intern Radar backend: ATS feeds + direct career-page scraping, region split, deadline/grad-year extraction."""
import asyncio, html, json, re, sqlite3, time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).parent
DB = BASE / "jobs.db"
REFRESH_MINUTES = 30

INTERN = re.compile(r"\b(intern|internship|co-?op|student researcher|apprentice)\b", re.I)
CS = re.compile(r"software|engineer|developer|swe|data|machine learning|\bml\b|\bai\b|security|"
                r"research|backend|frontend|full.?stack|devops|\bsre\b|infrastructure|mobile|ios|android", re.I)
# Watchlist companies: any internship / trainee / graduate role counts, in any field (not only CS).
WATCH = re.compile(INTERN.pattern + r"|trainee|graduate|campus|fresher|early careers?", re.I)
status = {"last_run": None, "running": False, "errors": {}}

# ---------- region + remote ----------
INDIA_RX = re.compile(
    r"\b(india|bengaluru|bangalore|hyderabad|pune|mumbai|navi mumbai|thane|delhi|new delhi|ncr|gurgaon|gurugram|noida|"
    r"greater noida|chennai|kolkata|ahmedabad|kochi|cochin|thiruvananthapuram|trivandrum|coimbatore|jaipur|indore|"
    r"chandigarh|mohali|nagpur|nashik|vadodara|bhubaneswar|mysuru|mysore|visakhapatnam|lucknow|karnataka|maharashtra|"
    r"tamil nadu|telangana|haryana|uttar pradesh)\b", re.I)
REMOTE_RX = re.compile(r"\b(remote|work from home|wfh|anywhere|distributed|telecommute)\b", re.I)
GENERIC_LOC = re.compile(r"^\s*(\d+\s+locations?|multiple locations?|various|n/?a)\s*$", re.I)


def classify(location, title, default_region, remote_hint=False):
    loc = location or ""
    remote = bool(remote_hint or REMOTE_RX.search(loc) or REMOTE_RX.search(title or ""))
    if INDIA_RX.search(loc):
        region = "india"
    elif loc.strip() and not GENERIC_LOC.match(loc):
        region = "intl"
    else:
        region = default_region
    return region, remote


# ---------- text extraction (deadline, graduation year) ----------
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DATE_RES = [
    (re.compile(rf"\b{MON}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?\b", re.I), "mdy"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{MON}\.?(?:,?\s+(20\d\d))?\b", re.I), "dmy"),
    (re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b"), "iso"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b"), "us"),
]
CUE = re.compile(r"(deadline|apply by|apply before|applications? (?:are |is |will be )?(?:due|close[sd]?|open until|accepted until)"
                 r"|closing date|close[sd]? on|due by|due on|no later than|submit (?:your )?(?:application )?by)", re.I)
ROLLING = re.compile(r"rolling (basis|admissions?|review)|reviewed on a rolling|until (the )?(position|role) is filled|until filled", re.I)
GRAD_CUE = re.compile(r"graduat|class of|expected (?:completion|to complete)|degree (?:completion|by)", re.I)


def clean(raw):
    t = html.unescape(raw or "")
    t = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", t, flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", t)).strip()


def find_date(s, today):
    best = None
    for rx, kind in DATE_RES:
        m = rx.search(s)
        if not m:
            continue
        try:
            if kind == "mdy": mon, day, yr = MONTHS[m[1][:3].lower()], int(m[2]), m[3]
            elif kind == "dmy": day, mon, yr = int(m[1]), MONTHS[m[2][:3].lower()], m[3]
            elif kind == "iso": yr, mon, day = m[1], int(m[2]), int(m[3])
            else: mon, day, yr = int(m[1]), int(m[2]), m[3]
            if yr:
                d = date(int(yr), mon, day)
            else:
                d = date(today.year, mon, day)
                if d < today - timedelta(days=60):
                    d = date(today.year + 1, mon, day)
        except (ValueError, KeyError):
            continue
        if best is None or m.start() < best[0]:
            best = (m.start(), d)
    return best[1] if best else None


def extract_deadline(text, today):
    for m in CUE.finditer(text):
        d = find_date(text[m.end(): m.end() + 70], today)
        if d:
            return d.isoformat(), ""
    return (None, "Rolling") if ROLLING.search(text) else (None, "")


def extract_grad(text):
    years, snip = set(), ""
    for sent in re.split(r"(?<=[.!?])\s+|\n+", text):
        if GRAD_CUE.search(sent):
            ys = {int(y) for y in re.findall(r"\b(20[2-3]\d)\b", sent)}
            if ys:
                years |= ys
                snip = snip or sent.strip()[:200]
    return ",".join(map(str, sorted(years))), snip


# ---------- database ----------
NEW_COLS = {"deadline": "TEXT", "deadline_note": "TEXT", "grad_years": "TEXT", "grad_snip": "TEXT",
            "description": "TEXT", "region": "TEXT", "remote": "INTEGER", "priority": "INTEGER"}


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, company TEXT, title TEXT, location TEXT, url TEXT,
            first_seen REAL, last_seen REAL, active INTEGER DEFAULT 1)""")
        have = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        for col, typ in NEW_COLS.items():
            if col not in have:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")


def wanted(title, co):
    if co.get("priority"):
        return bool(WATCH.search(title))
    return bool(INTERN.search(title) and CS.search(title))


# ---------- fetchers: each returns [(id, title, location, url, description, remote_hint)] ----------
async def wd_post(client, url, body):
    for wait in (0, 5, 15, 40):  # back off when Workday says "too many requests"
        if wait:
            await asyncio.sleep(wait)
        r = await client.post(url, json=body)
        if r.status_code != 429:
            return r
    return r


async def fetch_workday(client, co):
    base = f"https://{co['tenant']}.{co['wd']}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{co['tenant']}/{co['site']}"
    posts = {}
    for term in co.get("search", ["intern"]):
        for offset in range(0, 100, 20):
            r = await wd_post(client, f"{api}/jobs",
                              {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term})
            if r.status_code == 422 and offset > 0:
                break  # ran past the last page
            r.raise_for_status()
            batch = r.json().get("jobPostings", [])
            for p in batch:
                posts[p["externalPath"]] = p
            if len(batch) < 20:
                break
            await asyncio.sleep(1)
    sem = asyncio.Semaphore(2)

    async def one(p):
        raw, hint = "", False
        if wanted(p["title"], co):
            async with sem:
                try:
                    d = await client.get(f"{api}{p['externalPath']}")
                    info = d.json().get("jobPostingInfo", {})
                    raw = info.get("jobDescription", "")
                    hint = "remote" in (info.get("remoteType") or "").lower()
                except Exception:
                    pass
        return (p["externalPath"], p["title"], p.get("locationsText", ""),
                f"{base}/en-US/{co['site']}{p['externalPath']}", raw, hint)

    return await asyncio.gather(*(one(p) for p in posts.values()))


async def fetch_browser(co):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("Playwright missing: pip install playwright && playwright install chromium")
    pat = re.compile(co.get("link_pattern", r"/jobs?/[\w%-]*\d|[?&](?:job|req)\w*id=|/JobDetail|/job-detail"), re.I)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            await page.goto(co["url"], wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(4000)
            for _ in range(4):  # trigger lazy-loaded / infinite-scroll results
                await page.mouse.wheel(0, 4000)
                await page.wait_for_timeout(800)
            links = await page.eval_on_selector_all(
                "a[href]", "els => els.map(e => [(e.innerText || '').trim().split('\\n')[0], e.href])")
        finally:
            await browser.close()
    found = {href: text for text, href in links if len(text) > 6 and pat.search(href)}
    return [(href, text, "", href, "", False) for href, text in found.items()]


async def fetch_company(client, co):
    slug, ats = co.get("slug"), co["ats"]
    if ats == "workday":
        return await fetch_workday(client, co)
    if ats == "greenhouse":
        r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
        r.raise_for_status()
        return [(str(j["id"]), j["title"], (j.get("location") or {}).get("name", ""), j["absolute_url"],
                 j.get("content", ""), False) for j in r.json()["jobs"]]
    if ats == "lever":
        r = await client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
        r.raise_for_status()
        out = []
        for j in r.json():
            extra = " ".join(f"{l.get('text', '')} {l.get('content', '')}" for l in j.get("lists") or [])
            cat = j.get("categories") or {}
            out.append((j["id"], j["text"], cat.get("location", ""), j["hostedUrl"],
                        f"{j.get('descriptionPlain', '')}\n{extra}\n{j.get('additionalPlain', '')}",
                        (j.get("workplaceType") or "").lower() == "remote"))
        return out
    if ats == "ashby":
        r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        r.raise_for_status()
        return [(j["id"], j["title"], j.get("location", ""), j["jobUrl"],
                                  j.get("descriptionPlain") or j.get("descriptionHtml", ""),
                 (j.get("workplaceType") or "").lower() == "remote")
                for j in r.json()["jobs"]]
    raise ValueError(f"unknown ats {ats}")


UPSERT = """INSERT INTO jobs(id,company,title,location,url,first_seen,last_seen,active,deadline,deadline_note,
                           grad_years,grad_snip,description,region,remote,priority)
            VALUES(:id,:company,:title,:location,:url,:now,:now,1,:deadline,:note,:years,:snip,:desc,:region,:remote,:priority)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title, location=excluded.location, url=excluded.url,
              last_seen=excluded.last_seen, active=1, deadline=excluded.deadline, deadline_note=excluded.deadline_note,
              grad_years=excluded.grad_years, grad_snip=excluded.grad_snip, description=excluded.description,
              region=excluded.region, remote=excluded.remote, priority=excluded.priority"""


async def refresh():
    if status["running"]:
        return
    status["running"] = True
    companies = json.loads((BASE / "companies.json").read_text(encoding="utf-8"))
    now, today = time.time(), date.today()
    bsem = asyncio.Semaphore(2)  # at most two headless browsers at once
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 internship-tracker/0.3"}) as client:
            async def run(co):
                if co["ats"] == "browser":
                    async with bsem:
                        return await asyncio.wait_for(fetch_browser(co), 120)
                return await fetch_company(client, co)
            results = await asyncio.gather(*(run(c) for c in companies), return_exceptions=True)
        with db() as conn:
            for co, res in zip(companies, results):
                if isinstance(res, Exception):
                    status["errors"][co["name"]] = (str(res) or type(res).__name__)[:120]
                    continue
                status["errors"].pop(co["name"], None)
                seen = set()
                for jid, title, loc, url, raw, hint in res:
                    if not wanted(title, co):
                        continue
                    region, remote = classify(loc, title, co.get("default_region", "intl"), hint)
                    if region == "intl" and not remote:
                        continue  # international listings: remote only
                    key = f"{co['ats']}:{co.get('slug') or co['name']}:{jid}"
                    seen.add(key)
                    text = clean(raw)
                    deadline, note = extract_deadline(text, today)
                    years, snip = extract_grad(text)
                    conn.execute(UPSERT, dict(id=key, company=co["name"], title=title, location=loc, url=url, now=now,
                                              deadline=deadline, note=note, years=years, snip=snip, desc=text[:20000],
                                              region=region, remote=int(remote), priority=int(bool(co.get("priority")))))
                status.setdefault("counts", {})[co["name"]] = f"{len(res)} fetched, {len(seen)} kept"
                for row in conn.execute("SELECT id FROM jobs WHERE company=? AND active=1", (co["name"],)).fetchall():
                    if row["id"] not in seen:
                        conn.execute("UPDATE jobs SET active=0 WHERE id=?", (row["id"],))
        status["last_run"] = now
    finally:
        status["running"] = False


async def loop():
    while True:
        await refresh()
        await asyncio.sleep(REFRESH_MINUTES * 60)


@asynccontextmanager
async def lifespan(app):
    init_db()
    task = asyncio.create_task(loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/api/jobs")
def jobs(q: str = "", location: str = "", company: str = "", since_hours: float = 0, grad: str = "",
         sort: str = "new", closing_days: int = 0, region: str = ""):
    sql = ("SELECT id,company,title,location,url,first_seen,deadline,deadline_note,grad_years,grad_snip,"
           "region,remote,priority FROM jobs WHERE active=1")
    args = []
    if region in ("india", "intl"):
        sql += " AND region=?"; args.append(region)
    if region == "intl":
        sql += " AND remote=1"  # international = remote only
    if q:
        sql += " AND title LIKE ?"; args.append(f"%{q}%")
    if location:
        sql += " AND location LIKE ?"; args.append(f"%{location}%")
    if company:
        sql += " AND company=?"; args.append(company)
    if since_hours:
        sql += " AND first_seen>=?"; args.append(time.time() - since_hours * 3600)
    if grad:
        sql += " AND (grad_years LIKE ? OR grad_years IS NULL OR grad_years='')"; args.append(f"%{grad}%")
    if closing_days:
        sql += " AND deadline>=date('now','localtime') AND deadline<=date('now','localtime',?)"
        args.append(f"+{int(closing_days)} days")
    if sort == "deadline":
        sql += (" ORDER BY CASE WHEN deadline IS NULL THEN 2 WHEN deadline<date('now','localtime') THEN 1 ELSE 0 END,"
                " deadline, first_seen DESC")
    else:
        sql += " ORDER BY COALESCE(priority,0) DESC, first_seen DESC, company"
    sql += " LIMIT 500"
    with db() as c:
        return [dict(r) for r in c.execute(sql, args)]


@app.get("/api/description")
def description(id: str):
    with db() as c:
        row = c.execute("SELECT description FROM jobs WHERE id=?", (id,)).fetchone()
    return {"text": (row["description"] if row else "") or ""}


@app.get("/api/companies")
def companies():
    with db() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT company FROM jobs WHERE active=1 ORDER BY company")]


@app.get("/api/status")
def get_status():
    return status


@app.post("/api/refresh")
async def manual_refresh():
    asyncio.create_task(refresh())
    return {"started": True}


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")