import time
import re
import io
import csv
import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Optional, Any, Dict, Iterable, List, Tuple
from pathlib import Path
from datetime import datetime, timedelta, timezone

import requests
import streamlit as st
import streamlit.components.v1 as components
import yaml
from bs4 import BeautifulSoup

# ----------------------------
# Fixed paths
# ----------------------------
APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "jobs.sqlite"
CFG_PATH = APP_DIR / "config.yaml"

UA = {"User-Agent": "job-finder-max/2.1"}

# ----------------------------
# Model
# ----------------------------
@dataclass(frozen=True)
class Job:
    source: str
    title: str
    company: str
    location: str
    url: str
    posted_at: Optional[str] = None
    fingerprint: Optional[str] = None

    # Derived fields (safe defaults)
    score: float = 0.0
    source_type: str = ""
    tier: str = ""
    posted_dt_utc: Optional[str] = None
    role_bucket: str = "Other"
    domain_bucket: str = "Other"
    is_remote: int = 0


# ----------------------------
# Helpers
# ----------------------------
def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def make_fingerprint(title: str, company: str, location: str) -> str:
    key = f"{_norm(title)}|{_norm(company)}|{_norm(location)}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def safe_dt_now_local() -> datetime:
    return datetime.now()


def parse_sqlite_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s = s.strip()
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def parse_posted_ts(posted_at: Optional[str]) -> Optional[datetime]:
    if not posted_at:
        return None

    s = str(posted_at).strip()

    # epoch seconds or ms
    if re.fullmatch(r"\d{10,13}", s):
        try:
            val = int(s)
            if len(s) == 13:
                return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc)
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except Exception:
            return None

    # ISO
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass

    # RSS RFC822
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def within_days(posted_at: Optional[str], max_days: int) -> bool:
    if max_days <= 0:
        return True
    dtp = parse_posted_ts(posted_at)
    if not dtp:
        return True
    now = datetime.now(tz=dtp.tzinfo) if dtp.tzinfo else datetime.now()
    return (now - dtp) <= timedelta(days=max_days)


def matches_include(job: Job, include_keywords: list[str], mode: str = "any") -> bool:
    if not include_keywords:
        return True
    hay = " ".join([_norm(job.title), _norm(job.company), _norm(job.location)])
    keys = [_norm(k) for k in include_keywords if _norm(k)]
    if not keys:
        return True
    if mode == "all":
        return all(k in hay for k in keys)
    return any(k in hay for k in keys)


def matches_exclude(job: Job, exclude_keywords: list[str]) -> bool:
    if not exclude_keywords:
        return False
    hay = " ".join([_norm(job.title), _norm(job.company), _norm(job.location)])
    keys = [_norm(k) for k in exclude_keywords if _norm(k)]
    return any(k in hay for k in keys)


def open_in_new_tab(url: str) -> None:
    if not url:
        return
    safe = url.replace("'", "%27")
    components.html(f"<script>window.open('{safe}', '_blank');</script>", height=0)


def meta_refresh(seconds: int) -> None:
    if seconds <= 0:
        return
    components.html(f"<meta http-equiv='refresh' content='{int(seconds)}'>", height=0)


def clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


# ----------------------------
# Keyword dictionaries
# ----------------------------
US_STATE_ABBR = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC"
}

WORKSTYLE_MARKERS = {"hybrid", "in office", "in-office", "onsite", "on-site"}

NON_US_MARKERS = {
    "singapore", "amsterdam", "netherlands", "emea", "apac", "anz",
    "europe", "uk", "united kingdom", "ireland", "germany", "france", "spain",
    "canada", "mexico", "india", "australia", "new zealand"
}

REMOTE_MARKERS = [
    "remote", "remote (us)", "remote - us", "us remote", "us-remote",
    "work from home", "wfh", "fully remote", "100% remote",
    "distributed", "work remotely"
]


def is_remote_row(row: Dict[str, Any]) -> bool:
    text = _norm(f"{row.get('title', '')} {row.get('company', '')} {row.get('location', '')}")
    return any(m in text for m in REMOTE_MARKERS)


def match_country_us(row: Dict[str, Any], allow_workstyle_unknown: bool) -> bool:
    loc_raw = (row.get("location") or "").strip()
    if not loc_raw:
        return False

    loc_norm = _norm(loc_raw)

    if any(m in loc_norm for m in NON_US_MARKERS):
        return False

    if loc_norm in WORKSTYLE_MARKERS:
        return bool(allow_workstyle_unknown)

    loc2 = loc_raw.lower().replace("|", " ").replace(";", " ").replace("/", " ")
    loc2 = re.sub(r"\s+", " ", loc2).strip()

    usa_markers = [
        "united states", "united states of america", "usa", "u.s.", "us",
        "remote - us", "remote (us)", "us only", "us-based"
    ]
    if any(m in loc2 for m in usa_markers):
        return True

    state_names = [
        "alabama","alaska","arizona","arkansas","california","colorado","connecticut","delaware","florida","georgia",
        "hawaii","idaho","illinois","indiana","iowa","kansas","kentucky","louisiana","maine","maryland","massachusetts",
        "michigan","minnesota","mississippi","missouri","montana","nebraska","nevada","new hampshire","new jersey",
        "new mexico","new york","north carolina","north dakota","ohio","oklahoma","oregon","pennsylvania","rhode island",
        "south carolina","south dakota","tennessee","texas","utah","vermont","virginia","washington","west virginia",
        "wisconsin","wyoming","district of columbia","washington dc","d.c."
    ]
    if any(sn in loc2 for sn in state_names):
        return True

    state_code_pattern = r"(^|[,\s;])(" + "|".join(sorted(US_STATE_ABBR)) + r")($|[,\s;])"
    if re.search(state_code_pattern, loc_raw, flags=re.IGNORECASE):
        return True

    return False


def row_text(r: Dict[str, Any]) -> str:
    return _norm(f"{r.get('title','')} {r.get('company','')} {r.get('location','')}")


def classify_by_keywords(text: str, mapping: Dict[str, List[str]]) -> str:
    for bucket, keys in mapping.items():
        for kw in keys:
            if _norm(kw) in text:
                return bucket
    return "Other"


# ----------------------------
# Config
# ----------------------------
def load_config(path: str = str(CFG_PATH)) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
        return cfg or {}


def rate_limit_sleep(cfg: dict) -> None:
    sec = float(cfg.get("rate_limit_seconds", 0.6))
    if sec > 0:
        time.sleep(sec)


# ----------------------------
# Fetchers (API and HTML)
# ----------------------------
def _http_get(url: str, timeout: int = 25) -> requests.Response:
    r = requests.get(url, timeout=timeout, headers=UA)
    r.raise_for_status()
    return r


def fetch_rss(source_name: str, url: str, company_name: str, timeout: int = 25) -> list[Job]:
    r = _http_get(url, timeout=timeout)
    soup = BeautifulSoup(r.text, "xml")
    jobs: list[Job] = []
    for item in soup.find_all("item"):
        title = (item.title.text if item.title else "").strip()
        link = (item.link.text if item.link else "").strip()
        pub = (item.pubDate.text if item.pubDate else None)
        if link:
            jobs.append(Job(source=source_name, title=title, company=company_name, location="", url=link, posted_at=pub))
    return jobs


def fetch_greenhouse(source_name: str, board_token: str, company_name: str, timeout: int = 25) -> list[Job]:
    api = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"
    r = _http_get(api, timeout=timeout)
    data = r.json()

    jobs: list[Job] = []
    for j in data.get("jobs", []):
        title = (j.get("title") or "").strip()
        url = (j.get("absolute_url") or "").strip()
        location = ((j.get("location") or {}).get("name") or "").strip()
        posted_at = j.get("updated_at") or j.get("created_at")
        if url:
            jobs.append(
                Job(
                    source=source_name,
                    title=title,
                    company=company_name,
                    location=location,
                    url=url,
                    posted_at=str(posted_at) if posted_at else None,
                )
            )
    return jobs


def fetch_smartrecruiters(source_name: str, company_identifier: str, company_name: str, timeout: int = 25) -> list[Job]:
    api = f"https://api.smartrecruiters.com/v1/companies/{company_identifier}/postings"
    r = _http_get(api, timeout=timeout)
    data = r.json()

    jobs: list[Job] = []
    for j in data.get("content", []):
        title = (j.get("name") or "").strip()
        ref = (j.get("ref") or "").strip()
        url = f"https://jobs.smartrecruiters.com/{company_identifier}/{ref}" if ref else ""

        loc_obj = j.get("location") or {}
        city = (loc_obj.get("city") or "").strip()
        region = (loc_obj.get("region") or "").strip()
        country = (loc_obj.get("country") or "").strip()
        location = ", ".join([p for p in [city, region, country] if p])

        posted_at = j.get("releasedDate") or None
        if url:
            jobs.append(
                Job(
                    source=source_name,
                    title=title,
                    company=company_name,
                    location=location,
                    url=url,
                    posted_at=str(posted_at) if posted_at else None,
                )
            )
    return jobs


def fetch_jazzhr(source_name: str, url: str, company_name: str, timeout: int = 25) -> list[Job]:
    """
    JazzHR boards often live on applytojob.com and render a simple HTML list.
    This scraper is intentionally tolerant: it looks for /apply/ links with text.
    """
    r = _http_get(url, timeout=timeout)
    soup = BeautifulSoup(r.text, "html.parser")

    jobs: list[Job] = []
    seen_urls: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        title = a.get_text(" ", strip=True)

        if not title:
            continue

        # JazzHR patterns
        if "/apply/" not in href:
            continue

        if href.startswith("/"):
            base = re.sub(r"/+$", "", url)
            href = base + href

        if href in seen_urls:
            continue
        seen_urls.add(href)

        # Best-effort location: look nearby in the DOM
        loc = ""
        li = a.find_parent("li")
        if li:
            li_text = li.get_text(" ", strip=True)
            # Often looks like: "Job Title * Remote"
            m = re.search(r"\*\s*(.+)$", li_text)
            if m:
                loc = m.group(1).strip()
        jobs.append(Job(source=source_name, title=title, company=company_name, location=loc, url=href))
    return jobs


# ----------------------------
# Scoring + Enrichment (idempotent)
# ----------------------------
def enrich_and_score_job(j: Job, cfg: dict) -> Job:
    txt = _norm(f"{j.title} {j.company} {j.location}")

    posted_dt = parse_posted_ts(j.posted_at)
    posted_dt_utc = posted_dt.astimezone(timezone.utc).isoformat() if posted_dt else None

    role_terms = cfg.get("scoring", {}).get("role_terms", {})
    domain_terms = cfg.get("scoring", {}).get("domain_terms", {})

    role_bucket = classify_by_keywords(txt, role_terms)
    domain_bucket = classify_by_keywords(txt, domain_terms)

    is_remote = int(is_remote_row({"title": j.title, "company": j.company, "location": j.location}))

    weights = cfg.get("scoring", {}).get("weights", {})
    w_fresh = float(weights.get("freshness", 0.0))
    w_role = float(weights.get("role", 0.0))
    w_domain = float(weights.get("domain", 0.0))
    w_remote = float(weights.get("remote", 0.0))

    # Freshness: linear decay over 30 days (unknown = 0.5)
    if posted_dt:
        now = datetime.now(tz=posted_dt.tzinfo)
        age_days = (now - posted_dt).total_seconds() / 86400.0
        freshness_score = clamp01(1.0 - (age_days / 30.0))
    else:
        freshness_score = 0.5

    score = 0.0
    score += w_fresh * freshness_score
    score += w_role * (1.0 if role_bucket != "Other" else 0.0)
    score += w_domain * (1.0 if domain_bucket != "Other" else 0.0)
    score += w_remote * float(is_remote)

    base = dict(j.__dict__)
    for k in ("score", "posted_dt_utc", "role_bucket", "domain_bucket", "is_remote"):
        base.pop(k, None)

    return Job(
        **base,
        score=round(float(score), 4),
        posted_dt_utc=posted_dt_utc,
        role_bucket=role_bucket,
        domain_bucket=domain_bucket,
        is_remote=is_remote,
    )


# ----------------------------
# DB (schema + automatic migration)
# ----------------------------
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT UNIQUE NOT NULL,
  fingerprint TEXT NOT NULL,
  source TEXT NOT NULL,
  title TEXT NOT NULL,
  company TEXT,
  location TEXT,
  posted_at TEXT,
  first_seen_at TEXT DEFAULT (datetime('now')),
  last_seen_at TEXT DEFAULT (datetime('now')),
  status TEXT DEFAULT 'new',
  notes TEXT,

  score REAL DEFAULT 0.0,
  source_type TEXT DEFAULT '',
  tier TEXT DEFAULT '',
  posted_dt_utc TEXT,
  role_bucket TEXT DEFAULT 'Other',
  domain_bucket TEXT DEFAULT 'Other',
  is_remote INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_fp ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(score);
"""

def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    return set(r[1] for r in conn.execute(f"PRAGMA table_info({table})"))

def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "jobs")
    adds: List[Tuple[str, str]] = [
        ("score", "REAL DEFAULT 0.0"),
        ("source_type", "TEXT DEFAULT ''"),
        ("tier", "TEXT DEFAULT ''"),
        ("posted_dt_utc", "TEXT"),
        ("role_bucket", "TEXT DEFAULT 'Other'"),
        ("domain_bucket", "TEXT DEFAULT 'Other'"),
        ("is_remote", "INTEGER DEFAULT 0"),
    ]
    for name, ddl in adds:
        if name not in cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")

class JobDB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(DB_SCHEMA)
        ensure_columns(self.conn)
        self.conn.commit()

    def meta_get(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def meta_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def upsert_jobs(self, jobs: Iterable[Job]) -> None:
        cur = self.conn.cursor()
        for j in jobs:
            cur.execute(
                """
                INSERT INTO jobs(
                  url, fingerprint, source, title, company, location, posted_at,
                  score, source_type, tier, posted_dt_utc, role_bucket, domain_bucket, is_remote
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                  last_seen_at = datetime('now'),
                  title = excluded.title,
                  company = excluded.company,
                  location = excluded.location,
                  posted_at = excluded.posted_at,
                  score = excluded.score,
                  source_type = excluded.source_type,
                  tier = excluded.tier,
                  posted_dt_utc = excluded.posted_dt_utc,
                  role_bucket = excluded.role_bucket,
                  domain_bucket = excluded.domain_bucket,
                  is_remote = excluded.is_remote
                """,
                (
                    j.url,
                    j.fingerprint or "",
                    j.source,
                    j.title,
                    j.company,
                    j.location,
                    j.posted_at,
                    float(j.score),
                    j.source_type or "",
                    j.tier or "",
                    j.posted_dt_utc,
                    j.role_bucket or "Other",
                    j.domain_bucket or "Other",
                    int(j.is_remote),
                ),
            )
        self.conn.commit()

    def set_status(self, url: str, status: str) -> None:
        self.conn.execute("UPDATE jobs SET status=? WHERE url=?", (status, url))
        self.conn.commit()

    def add_note(self, url: str, note: str) -> None:
        self.conn.execute("UPDATE jobs SET notes=? WHERE url=?", (note, url))
        self.conn.commit()

    def stats(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        total = self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        out["total"] = int(total)
        for s in ["new", "saved", "applied", "seen", "excluded"]:
            c = self.conn.execute("SELECT COUNT(*) FROM jobs WHERE status=?", (s,)).fetchone()[0]
            out[s] = int(c)
        return out

    def list_jobs(
        self,
        status_in: Optional[list[str]] = None,
        limit: int = 800,
        search_text: Optional[str] = None,
        hide_duplicates: bool = True,
        tier_filter: str = "All",
        sort_mode: str = "score_desc",
    ) -> list[Dict[str, Any]]:
        base = """
        SELECT url, fingerprint, source, title, company, location, posted_at,
               status, notes, first_seen_at, last_seen_at,
               score, source_type, tier, posted_dt_utc, role_bucket, domain_bucket, is_remote
        FROM jobs
        """
        params: list[Any] = []
        where = []

        if status_in:
            where.append("status IN (" + ",".join(["?"] * len(status_in)) + ")")
            params.extend(status_in)

        if tier_filter and tier_filter != "All":
            where.append("tier = ?")
            params.append(tier_filter)

        if search_text:
            stxt = f"%{search_text.lower()}%"
            where.append("(lower(title) LIKE ? OR lower(company) LIKE ? OR lower(location) LIKE ?)")
            params.extend([stxt, stxt, stxt])

        if where:
            base += " WHERE " + " AND ".join(where)

        order_by = "last_seen_at DESC"
        if sort_mode == "score_desc":
            order_by = "score DESC, last_seen_at DESC"
        elif sort_mode == "last_seen_desc":
            order_by = "last_seen_at DESC"
        elif sort_mode == "first_seen_desc":
            order_by = "first_seen_at DESC"
        elif sort_mode == "company_az":
            order_by = "lower(company) ASC, score DESC"

        if hide_duplicates:
            q = f"""
            WITH ranked AS (
              SELECT *,
                     ROW_NUMBER() OVER (PARTITION BY fingerprint ORDER BY {order_by}) AS rn
              FROM ({base})
            )
            SELECT url, fingerprint, source, title, company, location, posted_at,
                   status, notes, first_seen_at, last_seen_at,
                   score, source_type, tier, posted_dt_utc, role_bucket, domain_bucket, is_remote
            FROM ranked
            WHERE rn = 1
            ORDER BY {order_by}
            LIMIT ?
            """
            params.append(limit)
        else:
            q = base + f" ORDER BY {order_by} LIMIT ?"
            params.append(limit)

        rows = self.conn.execute(q, params).fetchall()
        cols = [
            "url", "fingerprint", "source", "title", "company", "location", "posted_at",
            "status", "notes", "first_seen_at", "last_seen_at",
            "score", "source_type", "tier", "posted_dt_utc", "role_bucket", "domain_bucket", "is_remote"
        ]
        return [dict(zip(cols, r)) for r in rows]

    def trend_new_per_day(self, days: int = 14) -> List[Tuple[str, int]]:
        cutoff = datetime.now() - timedelta(days=days)
        cutoff_s = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        q = """
        SELECT substr(first_seen_at, 1, 10) AS day, COUNT(*) AS c
        FROM jobs
        WHERE first_seen_at >= ?
        GROUP BY day
        ORDER BY day ASC
        """
        out = self.conn.execute(q, (cutoff_s,)).fetchall()
        return [(r[0], int(r[1])) for r in out]


# ----------------------------
# CSV Export
# ----------------------------
def rows_to_csv_bytes(rows: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "title", "company", "location", "url", "source", "source_type", "tier",
        "status", "posted_at", "score", "role_bucket", "domain_bucket", "is_remote",
        "first_seen_at", "last_seen_at", "notes"
    ])
    for r in rows:
        w.writerow([
            r.get("title", ""),
            r.get("company", ""),
            r.get("location", ""),
            r.get("url", ""),
            r.get("source", ""),
            r.get("source_type", ""),
            r.get("tier", ""),
            r.get("status", ""),
            r.get("posted_at", ""),
            r.get("score", ""),
            r.get("role_bucket", ""),
            r.get("domain_bucket", ""),
            r.get("is_remote", ""),
            r.get("first_seen_at", ""),
            r.get("last_seen_at", ""),
            r.get("notes", ""),
        ])
    return buf.getvalue().encode("utf-8")


# ----------------------------
# Streamlit UI
# ----------------------------
st.set_page_config(page_title="Job Finder Max", layout="wide")

@st.cache_resource
def get_db() -> JobDB:
    return JobDB(str(DB_PATH))

db = get_db()

try:
    cfg = load_config()
except Exception as e:
    st.error(f"Cannot read config.yaml: {e}")
    st.stop()

ui = cfg.get("ui_defaults", {})
inc = cfg.get("include_keywords", [])
exc = cfg.get("exclude_keywords", [])
mode = cfg.get("include_mode", "any")

def _init_session_default(key: str, val: Any) -> None:
    if key not in st.session_state:
        st.session_state[key] = val

_init_session_default("snapshot_urls", set())
_init_session_default("manual_modal_open", False)
_init_session_default("manual_source_name", "")
_init_session_default("manual_source_url", "")

_init_session_default("auto_refresh_minutes", int(ui.get("auto_refresh_minutes", 20)))
_init_session_default("auto_fetch_minutes", int(ui.get("auto_fetch_minutes", 20)))
_init_session_default("auto_relax_min_results", int(ui.get("auto_relax_min_results", 0)))

_init_session_default("usa_only", bool(ui.get("usa_only", True)))
_init_session_default("usa_mode", ui.get("usa_mode", "Max results"))

_init_session_default("remote_only", bool(ui.get("remote_only", False)))
_init_session_default("include_hybrid", bool(ui.get("include_hybrid", False)))
_init_session_default("posted_within_days", int(ui.get("posted_within_days", 14)))

_init_session_default("sort_mode", ui.get("sort_mode", "score_desc"))
_init_session_default("status_default", ui.get("status_default", ["new", "saved", "seen"]))
_init_session_default("hide_duplicates", bool(ui.get("hide_duplicates", True)))
_init_session_default("tier_filter", ui.get("tier_filter", "All"))

if "last_fetch_msg" not in st.session_state:
    st.session_state["last_fetch_msg"] = db.meta_get("last_fetch_msg", "Never")

if "last_fetch_ts" not in st.session_state:
    v = db.meta_get("last_fetch_ts", "")
    st.session_state["last_fetch_ts"] = float(v) if v else 0.0

if "prev_refresh_cutoff" not in st.session_state:
    st.session_state["prev_refresh_cutoff"] = safe_dt_now_local() - timedelta(days=1)

current_refresh_now = safe_dt_now_local()

with st.sidebar:
    st.header("Automation")

    st.session_state["auto_refresh_minutes"] = st.number_input(
        "Auto-refresh minutes", min_value=1, max_value=180, value=int(st.session_state["auto_refresh_minutes"])
    )
    st.session_state["auto_fetch_minutes"] = st.number_input(
        "Auto-fetch minutes", min_value=5, max_value=360, value=int(st.session_state["auto_fetch_minutes"])
    )
    st.session_state["auto_relax_min_results"] = st.slider(
        "Auto-relax if results below", min_value=0, max_value=100, value=int(st.session_state["auto_relax_min_results"])
    )

    st.divider()
    st.subheader("Manual sources (login/captcha/LinkedIn/Workday)")
    manual_sources = [s for s in cfg.get("sources", []) if (s.get("type") or "").strip().lower() == "manual"]
    if not manual_sources:
        st.caption("No manual sources in config.yaml")

    for s in manual_sources:
        name = s.get("name", "Manual")
        url = s.get("url", "")
        cA, cB = st.columns([1, 1])
        with cA:
            if st.button("Open", key=f"open_manual_{name}", width="stretch"):
                open_in_new_tab(url)
        with cB:
            if st.button("Add job", key=f"manual_add_{name}", width="stretch"):
                st.session_state["manual_modal_open"] = True
                st.session_state["manual_source_name"] = name
                st.session_state["manual_source_url"] = url

    st.divider()
    st.subheader("Filters")
    st.session_state["usa_only"] = st.toggle("USA only", value=bool(st.session_state["usa_only"]))

    st.session_state["usa_mode"] = st.selectbox(
        "USA mode",
        options=["Max results", "Strict US only"],
        index=0 if st.session_state["usa_mode"] == "Max results" else 1,
    )

    st.session_state["remote_only"] = st.toggle("Remote only", value=bool(st.session_state["remote_only"]))
    st.session_state["include_hybrid"] = st.toggle("Include Hybrid when Remote", value=bool(st.session_state["include_hybrid"]))

    st.session_state["posted_within_days"] = st.selectbox(
        "Posted within",
        options=[0, 1, 2, 3, 5, 7, 14, 30],
        index=[0, 1, 2, 3, 5, 7, 14, 30].index(int(st.session_state["posted_within_days"]))
        if int(st.session_state["posted_within_days"]) in [0, 1, 2, 3, 5, 7, 14, 30] else 6,
        format_func=lambda x: "Any time" if x == 0 else f"Last {x} day(s)",
    )

    st.session_state["sort_mode"] = st.selectbox(
        "Sort mode",
        options=["score_desc", "last_seen_desc", "first_seen_desc", "company_az"],
        index=["score_desc", "last_seen_desc", "first_seen_desc", "company_az"].index(st.session_state["sort_mode"])
        if st.session_state["sort_mode"] in ["score_desc", "last_seen_desc", "first_seen_desc", "company_az"] else 0,
    )

    st.session_state["tier_filter"] = st.selectbox(
        "Tier filter",
        options=["All", "1", "2", "manual"],
        index=["All", "1", "2", "manual"].index(st.session_state["tier_filter"])
        if st.session_state["tier_filter"] in ["All", "1", "2", "manual"] else 0,
    )

    st.session_state["hide_duplicates"] = st.toggle("Hide duplicates", value=bool(st.session_state["hide_duplicates"]))

    st.divider()
    if st.button("Snapshot now (for new counters)", width="stretch"):
        current = db.list_jobs(
            status_in=["new", "saved", "seen", "applied"],
            limit=3000,
            hide_duplicates=True,
            tier_filter="All",
            sort_mode="last_seen_desc",
        )
        st.session_state["snapshot_urls"] = set([r["url"] for r in current])
        st.success("Snapshot saved")

meta_refresh(int(st.session_state["auto_refresh_minutes"]) * 60)

@st.dialog("Add job manually")
def manual_add_dialog():
    st.caption(f"Source: {st.session_state.get('manual_source_name','manual')}")
    st.caption("Open the job in a browser, then paste details and Save.")

    title = st.text_input("Title", value="")
    company = st.text_input("Company", value=st.session_state.get("manual_source_name", ""))
    location = st.text_input("Location", value="United States")
    url = st.text_input("URL", value="")
    posted_at = st.text_input("Posted at (optional ISO/RSS/epoch)", value="")

    if st.button("Save", type="primary"):
        if not url.strip():
            st.error("URL is required")
            return

        fp = make_fingerprint(title, company, location)
        j = Job(
            source=st.session_state.get("manual_source_name", "manual"),
            title=title.strip() or "Unknown title",
            company=company.strip() or st.session_state.get("manual_source_name", "manual"),
            location=location.strip(),
            url=url.strip(),
            posted_at=posted_at.strip() or None,
            fingerprint=fp,
            source_type="manual",
            tier="manual",
        )
        j = enrich_and_score_job(j, cfg)
        db.upsert_jobs([j])
        st.success("Saved to DB")
        st.session_state["manual_modal_open"] = False
        st.rerun()

    if st.button("Cancel"):
        st.session_state["manual_modal_open"] = False
        st.rerun()

if st.session_state.get("manual_modal_open"):
    manual_add_dialog()

st.title("Job Finder Max")

stats = db.stats()
heartbeat = "🟢"
st.markdown(
    f"{heartbeat} Auto-refresh: {st.session_state['auto_refresh_minutes']} minutes | "
    f"Auto-fetch: {st.session_state['auto_fetch_minutes']} minutes | "
    f"Last refresh: {current_refresh_now.strftime('%Y-%m-%d %H:%M:%S')} | "
    f"Last fetch: {st.session_state['last_fetch_msg']}"
)

m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Total", stats["total"])
m2.metric("New", stats["new"])
m3.metric("Saved", stats["saved"])
m4.metric("Applied", stats["applied"])
m5.metric("Seen", stats["seen"])
m6.metric("Excluded", stats["excluded"])

st.divider()

def run_fetch() -> None:
    sources = cfg.get("sources", [])
    collected: list[Job] = []
    errors = 0

    for s in sources:
        t = (s.get("type") or "").strip().lower()
        name = s.get("name", "unknown")
        company_name = s.get("company") or s.get("company_name") or name

        try:
            if t == "rss":
                collected += fetch_rss(name, s["url"], company_name=company_name)
            elif t == "greenhouse":
                collected += fetch_greenhouse(name, s["board_token"], company_name=company_name)
            elif t == "smartrecruiters":
                collected += fetch_smartrecruiters(name, s["company_identifier"], company_name=company_name)
            elif t == "jazzhr":
                collected += fetch_jazzhr(name, s["url"], company_name=company_name)
            elif t == "manual":
                pass
            else:
                errors += 1
        except Exception as ex:
            errors += 1
            st.warning(f"Source failed: {name} ({t}) - {ex}")

        rate_limit_sleep(cfg)

    out: list[Job] = []
    for j in collected:
        fp = make_fingerprint(j.title, j.company, j.location)
        base = dict(j.__dict__)
        base["fingerprint"] = fp

        # apply source metadata from config
        src = next((x for x in cfg.get("sources", []) if x.get("name") == j.source), None)
        source_type = (src.get("type") if src else "") or ""
        tier = str(src.get("tier") if src else "") or ""

        for k in ("score", "posted_dt_utc", "role_bucket", "domain_bucket", "is_remote", "source_type", "tier"):
            base.pop(k, None)

        jj = Job(**base, source_type=source_type, tier=tier)

        if matches_exclude(jj, exc):
            continue
        if not matches_include(jj, inc, mode=mode):
            continue

        jj = enrich_and_score_job(jj, cfg)
        out.append(jj)

    db.upsert_jobs(out)

    st.session_state["last_fetch_ts"] = time.time()
    st.session_state["last_fetch_msg"] = f"Fetched {len(collected)} jobs. Saved {len(out)} after config filters. Errors: {errors}"

    db.meta_set("last_fetch_ts", str(st.session_state["last_fetch_ts"]))
    db.meta_set("last_fetch_msg", st.session_state["last_fetch_msg"])

auto_fetch_due = False
if st.session_state["auto_fetch_minutes"] > 0:
    elapsed = time.time() - float(st.session_state["last_fetch_ts"] or 0.0)
    if elapsed >= (int(st.session_state["auto_fetch_minutes"]) * 60):
        auto_fetch_due = True

col1, col2, col3 = st.columns([1.1, 2.2, 2.2])

with col1:
    if st.button("Fetch now", width="stretch"):
        run_fetch()
        st.success(st.session_state["last_fetch_msg"])
        st.rerun()

with col2:
    search_text = st.text_input("Search", value="")

with col3:
    statuses = st.multiselect(
        "Show statuses",
        options=["new", "seen", "saved", "applied", "excluded"],
        default=list(st.session_state.get("status_default", ["new", "saved", "seen"])),
    )

if auto_fetch_due:
    run_fetch()
    st.toast(st.session_state["last_fetch_msg"])

base_rows = db.list_jobs(
    status_in=statuses,
    limit=2500,
    search_text=search_text,
    hide_duplicates=bool(st.session_state["hide_duplicates"]),
    tier_filter=str(st.session_state["tier_filter"]),
    sort_mode=str(st.session_state["sort_mode"]),
)

def passes_filters(r: Dict[str, Any]) -> bool:
    allow_unknown = (st.session_state["usa_mode"] == "Max results")

    if st.session_state["usa_only"]:
        if not match_country_us(r, allow_workstyle_unknown=allow_unknown):
            if not is_remote_row(r):
                return False
            if (not allow_unknown) and ("us" not in _norm(r.get("location", ""))):
                return False

    if st.session_state["remote_only"]:
        if st.session_state["include_hybrid"]:
            loc = _norm(r.get("location", ""))
            if ("remote" not in loc) and ("hybrid" not in loc):
                return False
        else:
            if not is_remote_row(r):
                return False

    posted_days = int(st.session_state["posted_within_days"])
    if posted_days > 0 and not within_days(r.get("posted_at"), posted_days):
        return False

    return True

rows = [r for r in base_rows if passes_filters(r)]

relaxed = False
min_res = int(st.session_state["auto_relax_min_results"])
if min_res > 0 and len(rows) < min_res:
    relaxed = True
    tmp = []
    allow_unknown = (st.session_state["usa_mode"] == "Max results")
    for r in base_rows:
        if st.session_state["usa_only"]:
            if not match_country_us(r, allow_workstyle_unknown=allow_unknown) and not is_remote_row(r):
                continue
        if st.session_state["remote_only"]:
            if st.session_state["include_hybrid"]:
                loc = _norm(r.get("location", ""))
                if ("remote" not in loc) and ("hybrid" not in loc):
                    continue
            else:
                if not is_remote_row(r):
                    continue
        tmp.append(r)
    rows = tmp

st.caption(f"Showing {len(rows)} jobs" + (" (auto-relaxed)" if relaxed else ""))

cutoff = st.session_state["prev_refresh_cutoff"]
new_since_refresh = 0
for r in rows:
    fs = parse_sqlite_dt(r.get("first_seen_at"))
    if fs and fs > cutoff:
        new_since_refresh += 1

snapshot_urls = st.session_state.get("snapshot_urls", set())
new_since_snapshot = len([r for r in rows if r["url"] not in snapshot_urls]) if snapshot_urls else 0

c1, c2, c3 = st.columns(3)
c1.metric("New since last refresh", new_since_refresh)
c2.metric("New since snapshot", new_since_snapshot)
c3.metric("Avg score (filtered)", round(sum(float(r.get("score") or 0.0) for r in rows) / max(1, len(rows)), 3))

st.divider()

st.subheader("Dashboard")
trend_days = int(cfg.get("dashboard", {}).get("trend_days", 14))
trend = db.trend_new_per_day(days=trend_days)

try:
    import pandas as pd
    df_trend = pd.DataFrame(trend, columns=["day", "new_jobs"])
    if not df_trend.empty:
        st.line_chart(df_trend, x="day", y="new_jobs")
    else:
        st.caption("Not enough data yet for trend chart.")
except Exception as ex:
    st.caption(f"Trend chart unavailable: {ex}")

st.divider()

st.subheader("Export")
st.download_button(
    "Download CSV (filtered rows)",
    data=rows_to_csv_bytes(rows),
    file_name="jobs_filtered.csv",
    mime="text/csv",
    width="stretch",
)

st.divider()

for r in rows:
    with st.container(border=True):
        left, right = st.columns([6, 2])

        with left:
            posted = r.get("posted_at") or ""
            posted_txt = f" | Posted: {posted}" if posted else ""
            score = r.get("score", 0.0)
            buckets = f"{r.get('role_bucket','Other')} | {r.get('domain_bucket','Other')}"
            st.markdown(
                f"**{r.get('title','')}** (score: {score})  \n"
                f"{r.get('company','')} | {r.get('location','')}  \n"
                f"{buckets}  \n"
                f"{r.get('url','')}"
            )
            st.caption(
                f"Source: {r.get('source','')} ({r.get('source_type','')}, tier={r.get('tier','')}) | "
                f"Status: {r.get('status','')} | First: {r.get('first_seen_at','')} | "
                f"Last: {r.get('last_seen_at','')}{posted_txt}"
            )
            if r.get("notes"):
                st.write(f"Notes: {r['notes']}")

        with right:
            if st.button("Open", key=f"open_job:{r['url']}"):
                open_in_new_tab(r["url"])

            b1, b2 = st.columns(2)
            with b1:
                if st.button("Seen", key=f"seen:{r['url']}"):
                    db.set_status(r["url"], "seen")
                    st.rerun()
                if st.button("Save", key=f"save:{r['url']}"):
                    db.set_status(r["url"], "saved")
                    st.rerun()
            with b2:
                if st.button("Applied", key=f"applied:{r['url']}"):
                    db.set_status(r["url"], "applied")
                    st.rerun()
                if st.button("Exclude", key=f"exclude:{r['url']}"):
                    db.set_status(r["url"], "excluded")
                    st.rerun()

        note = st.text_input("Add note", key=f"note:{r['url']}")
        if note and st.button("Save note", key=f"savenote:{r['url']}"):
            db.add_note(r["url"], note)
            st.rerun()

st.session_state["prev_refresh_cutoff"] = current_refresh_now
