from fastapi import FastAPI, File, UploadFile, HTTPException, Query, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
import pandas as pd
import xlsxwriter
import numpy as np
import asyncio
import io
import math
import os
import re
import hashlib
import uuid
import json
from pathlib import Path
from typing import Optional, List
from pydantic import BaseModel
from datetime import datetime, date, time, timedelta
from openai import AsyncOpenAI

import traceback
import name_repair
import user_activity_config as ua_config
from fastapi import Request
from fastapi.responses import JSONResponse

from deck_builder import (
    fill_pptx_template, compute_marketing_deck_tokens, compute_key_request_candidates, TEMPLATE_PATH,
)

app = FastAPI(title="Ticket Analytics API", version="1.0.0")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    tb = traceback.format_exc()
    print(f"[ERROR] Unhandled exception on {request.method} {request.url.path}:\n{tb}", flush=True)
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})


@app.get("/healthz")
async def health():
    return {"status": "ok"}


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

sessions: dict[str, pd.DataFrame] = {}
_MAX_SESSIONS = 20  # every page load creates a fresh session; drop the oldest

def _register_session(sid: str, df: pd.DataFrame) -> None:
    sessions[sid] = df
    while len(sessions) > _MAX_SESSIONS:
        sessions.pop(next(iter(sessions)))


# Browsers must never cache the app shell — after a deploy a cached index.html
# would keep pointing at old hashed bundles until a hard refresh.
@app.middleware("http")
async def _no_cache_html(request, call_next):
    response = await call_next(request)
    ct = response.headers.get("content-type", "")
    if "text/html" in ct:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response

# ── Persistence (PostgreSQL via DATABASE_URL env var) ─────────────────────────

# Why the last _get_conn() attempt produced nothing. Without this, "DATABASE_URL
# was never set" and "it's set but the connection is broken" both surface to the
# user as an identical "no database attached" message, which sends them off
# re-attaching a database that was already attached.
_LAST_DB_ERROR: Optional[str] = None


def _get_conn():
    global _LAST_DB_ERROR
    url = os.environ.get("DATABASE_URL")
    if not url:
        _LAST_DB_ERROR = None
        return None
    try:
        import psycopg2
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        # Public cloud Postgres wants TLS; Railway's private endpoint
        # (*.railway.internal) does not terminate it, and forcing require there
        # fails with "server does not support SSL". prefer negotiates TLS when
        # the server offers it and connects plainly when it does not, so one
        # setting is correct for the internal host, localhost and public hosts.
        if "sslmode" not in url:
            host_is_private = (
                ".railway.internal" in url
                or "@localhost" in url
                or "@127.0.0.1" in url
                or ".internal:" in url
            )
            sep = "&" if "?" in url else "?"
            url = url + sep + ("sslmode=prefer" if host_is_private else "sslmode=require")
        conn = psycopg2.connect(url, connect_timeout=10)
        _LAST_DB_ERROR = None
        print(f"[DB] Connected to PostgreSQL", flush=True)
        return conn
    except Exception as e:
        _LAST_DB_ERROR = f"{type(e).__name__}: {e}"
        print(f"[DB] Connection failed: {e}", flush=True)
        return None


def db_diagnosis() -> str:
    """One-line reason there is no usable connection, safe to show a user.

    Only the hostname is ever included — never the credentials embedded in
    DATABASE_URL, which would otherwise end up on screen and in the logs.
    """
    url = os.environ.get("DATABASE_URL")
    if not url:
        return ("DATABASE_URL is not set on this service. In Railway, adding a "
                "Postgres database does not hand its URL to the app "
                "automatically — add a variable named DATABASE_URL on the app "
                "service with the value ${{Postgres.DATABASE_URL}}, then redeploy.")
    host = "?"
    try:
        from urllib.parse import urlparse
        host = urlparse(url).hostname or "?"
    except Exception:
        pass
    if _LAST_DB_ERROR:
        return (f"DATABASE_URL is set (host {host}) but the connection failed — "
                f"{_LAST_DB_ERROR}")
    return f"DATABASE_URL is set (host {host}) but no connection could be opened."

def _init_db():
    conn = _get_conn()
    if not conn:
        print("[DB] Skipping init — no DB connection", flush=True)
        return
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS kpi_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
        print("[DB] Table kpi_settings ready", flush=True)
    except Exception as e:
        print(f"[DB] Init error: {e}", flush=True)
    finally:
        conn.close()

_SETTINGS_FILE = os.path.join(os.path.dirname(__file__), "kpi_settings.json")

def _file_load(key: str) -> dict | None:
    try:
        with open(_SETTINGS_FILE) as f:
            return json.load(f).get(key)
    except Exception:
        return None

def _file_save(key: str, value: dict) -> None:
    try:
        try:
            with open(_SETTINGS_FILE) as f:
                all_s = json.load(f)
        except Exception:
            all_s = {}
        all_s[key] = value
        with open(_SETTINGS_FILE, "w") as f:
            json.dump(all_s, f)
        print(f"[SETTINGS] Saved '{key}' to file", flush=True)
    except Exception as e:
        print(f"[SETTINGS] File save error for '{key}': {e}", flush=True)

def _load_setting(key: str, default: dict) -> dict:
    conn = _get_conn()
    if not conn:
        # Fall back to local JSON file
        saved = _file_load(key)
        if saved is not None:
            merged = dict(default)
            merged.update(saved)
            print(f"[SETTINGS] Loaded '{key}' from file", flush=True)
            return merged
        print(f"[SETTINGS] No DB or file — using default for '{key}'", flush=True)
        return dict(default)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM kpi_settings WHERE key = %s", (key,))
                row = cur.fetchone()
                if row:
                    loaded = json.loads(row[0])
                    merged = dict(default)
                    merged.update(loaded)
                    print(f"[DB] Loaded '{key}' from DB", flush=True)
                    return merged
        print(f"[DB] No saved value for '{key}' — using default", flush=True)
        return dict(default)
    except Exception as e:
        print(f"[DB] Error loading '{key}': {e}", flush=True)
        return dict(default)
    finally:
        conn.close()

def _save_setting(key: str, value: dict) -> None:
    conn = _get_conn()
    if not conn:
        # Fall back to local JSON file
        _file_save(key, value)
        return
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO kpi_settings (key, value) VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, (key, json.dumps(value)))
        print(f"[DB] Saved '{key}' to DB", flush=True)
    except Exception as e:
        print(f"[DB] Error saving '{key}': {e}", flush=True)
        # Fall back to file on DB error
        _file_save(key, value)
    finally:
        conn.close()

_init_db()

# ── Configuration ─────────────────────────────────────────────────────────────

BANDWIDTH_RATES: dict[str, float] = _load_setting("bandwidth_rates", {
    "Website Content Management":          1.6,
    "Content Production – Graphic Design": 1.3,
    "Demand Creation – Global":            0.4,
    "Email – Local":                       1.1,
    "Retention – Activations":             0.4,
    "Demand Engagement Activations":       0.63,
})

# One definition, in the config: this is the divisor that turns the Rates &
# SLA store (tickets per day) into hours per ticket.
BANDWIDTH_HOURS_PER_DAY  = ua_config.HOURS_PER_DAY
BANDWIDTH_DAYS_PER_WEEK  = 5
BANDWIDTH_WEEKLY_CAPACITY = BANDWIDTH_HOURS_PER_DAY * BANDWIDTH_DAYS_PER_WEEK  # 40 h

DEFAULT_PEOPLE: list[str] = [
    "Ajith A",
    "Akshaya Praveen",
    "Akshayaa Rajeswari AS",
    "Arvind Lakshminarayanan",
    "Ranjithkumar Ashokkumar",
    "Nitish JK",
    "Jerlin Jeba",
]

# Mapping from old short names → new full sheet names, used to migrate persisted settings.
PEOPLE_MIGRATION: dict[str, str] = {
    "Ajith":      "Ajith A",
    "Akshaya P":  "Akshaya Praveen",
    "Akshayaa R": "Akshayaa Rajeswari AS",
    "Arvind":     "Arvind Lakshminarayanan",
    "Arvind L":   "Arvind Lakshminarayanan",
    "Nitish":     "Nitish JK",
    "Ranjith":    "Ranjithkumar Ashokkumar",
}

def _migrate_people(settings: dict) -> dict:
    """Re-key the 'people' dict from old short names to current full sheet names."""
    if not settings.get("people"):
        return settings
    migrated = {PEOPLE_MIGRATION.get(k, k): v for k, v in settings["people"].items()}
    return {**settings, "people": migrated}

CAPACITY_SETTINGS: dict = _migrate_people(_load_setting("capacity_settings", {
    "mode": "annual",
    "default_working_days": 250,
    "default_holidays": 24,
    "people": {},
    "presets": {},
}))

SLA_RULES: dict[str, int] = _load_setting("sla_rules", {
    "Website Content Management": 10,
    "Content Production – Graphic Design": 10,
    "Demand Creation – Global": 30,
    "Email – Local": 7,
    "Retention – Activations": 30,
    "Demand Engagement Activations": 14,
})

# ── Specialist utilisation ────────────────────────────────────────────────────
# What the By Specialist utility rate is measured against. The sum is the one
# the team already keeps by hand:
#
#   hours   = requests handled x hours per ticket (for the year it was raised)
#   days    = hours / productive hours in a day
#   utility = days / the working days that person actually had
#
# Hours per ticket come from the Rates & SLA store; this holds only what
# CHANGES by year — WCM moved from 5 hours to 4 in 2026 — so there is still one
# base figure per service rather than a copy of it per year.
#
# Working days are per person per year because they already differ: a joiner, a
# leaver and a full year are three different denominators, and dividing all
# three by 250 would flatter two of them.
UTILISATION_SETTINGS: dict = _load_setting("utilisation_settings", {
    "productivity_pct": 75,          # of an 8-hour day → 6 productive hours
    # Only finished work counts. A ticket still in progress has consumed some
    # of the year but nobody knows how much, and pricing it at its full
    # estimate would credit hours that have not been spent yet.
    "counted_states": ["Closed Completed"],
    "hours_per_ticket_by_year": {
        "2026": {"Website Content Management": 4},
    },
    "working_days": {
        "2025": {
            "Ajith A": 208,
            "Akshaya Praveen": 155,
            "Akshayaa Rajeswari AS": 164,
            "Arvind Lakshminarayanan": 251,
            "Pooja V": 251,
        },
        "2026": {
            "Ajith A": 250,
            "Akshaya Praveen": 250,
            "Akshayaa Rajeswari AS": 250,
            "Arvind Lakshminarayanan": 250,
            "Jerlin Jeba": 94,
            "Nitish JK": 191,
            "Pooja V": 19,
            "Ranjithkumar Ashokkumar": 211,
        },
    },
})


def _counted_states() -> list:
    """The ticket states that count as delivered work."""
    states = UTILISATION_SETTINGS.get("counted_states")
    return list(states) if states else ["Closed Completed"]


def productive_hours_per_day() -> float:
    """An eight-hour day at the agreed productivity, 6 hours by default."""
    pct = float(UTILISATION_SETTINGS.get("productivity_pct") or 75)
    return BANDWIDTH_HOURS_PER_DAY * pct / 100.0


def hours_per_ticket(service: str, year: int) -> Optional[float]:
    """Hours for one ticket of this service, in the year it was raised.

    The year table holds overrides only. Everything it does not mention falls
    back to the Rates & SLA store, so a service whose cost has not changed is
    still defined in exactly one place.
    """
    by_year = UTILISATION_SETTINGS.get("hours_per_ticket_by_year") or {}
    # The most recent year at or before this one that says anything. A cost
    # agreed for 2026 is the best thing known about 2027; reverting to the
    # older base figure for next year would price a forecast at a rate the
    # team has already moved off.
    known = sorted(int(y) for y in by_year if str(y).isdigit())
    for y in reversed(known):
        if y <= int(year):
            override = (by_year.get(str(y)) or {}).get(service)
            if override:
                return float(override)
    rate = BANDWIDTH_RATES.get(service)
    return round(BANDWIDTH_HOURS_PER_DAY / rate, 4) if rate else None


def working_days_available(name: str, date_from, date_to, period_end, earliest):
    """The working days this person actually had inside the window.

    Their figure is an allowance for a whole year, and the page is almost never
    looking at a whole year, so each year's allowance is taken in proportion to
    how much of that year's working time the window covers. A window over half
    of 2026 gives half of that person's 2026 days.

    None when the person has no entry for any year the window touches: a
    utilisation with an invented denominator is worse than a dash.
    """
    table = UTILISATION_SETTINGS.get("working_days") or {}
    start = pd.Timestamp(date_from).normalize() if date_from else earliest
    end = pd.Timestamp(date_to).normalize() if date_to else period_end
    if pd.isna(start) or pd.isna(end) or end < start:
        return None

    total = 0.0
    seen = False
    for year in range(start.year, end.year + 1):
        allowance = (table.get(str(year)) or {}).get(name)
        if not allowance:
            continue
        seen = True
        y0, y1 = pd.Timestamp(year=year, month=1, day=1), pd.Timestamp(year=year, month=12, day=31)
        in_window = _business_days(max(start, y0), min(end, y1))
        whole_year = _business_days(y0, y1)
        if whole_year:
            total += float(allowance) * (in_window / whole_year)
    return round(total, 1) if seen else None


def _business_days(start, end) -> int:
    """Weekdays between two dates inclusive, public holidays excluded."""
    if pd.isna(start) or pd.isna(end) or end < start:
        return 0
    return int(np.busday_count(np.datetime64(start.date(), "D"),
                               np.datetime64(end.date(), "D") + 1,
                               holidays=_HOLIDAY_DATES))


CADENCE_SETTINGS: dict = _migrate_people(_load_setting("cadence_settings", {
    "team": {"activities": []},
    "people": {},
}))

TRAINING_SETTINGS: dict = _migrate_people(_load_setting("training_settings", {
    "people": {},
}))

# Maps raw sheet assignee names → override names (applied at parse time).
# Only needed for edge cases where a sheet name differs from DEFAULT_PEOPLE.
ASSIGNEE_ALIASES: dict[str, str] = _load_setting("assignee_aliases", {})

EXCLUDED_STATES = {"Closed Completed", "Closed Rejected", "Confirmation Completed"}


class Scope:
    """The Dashboard's filters, as one contract every report can take.

    Reports in the KPI section each decided for themselves which filters to
    accept, and most accepted none: a page could be showing a quarter and one
    frontline while half its columns answered for the whole estate and all of
    time. The difference was invisible, because a number with no period on it
    looks exactly like a number with one.

    Declared once and taken with Depends(), so a new report gets the whole set
    by asking for `scope` and cannot quietly support three of the five.
    """

    def __init__(self, date_from: str = "", date_to: str = "", assigned_to: str = "",
                 team: str = "", area: str = "", sub_category: str = ""):
        self.date_from = date_from
        self.date_to = date_to
        self.assigned_to = assigned_to
        self.team = team
        self.area = area
        self.sub_category = sub_category

    @property
    def any_dim(self) -> bool:
        return bool(self.assigned_to or self.team or self.area or self.sub_category)

    def describe(self) -> str:
        bits = [f"{k} = {v}" for k, v in
                (("Specialist", self.assigned_to), ("Frontline", self.team),
                 ("Area", self.area), ("Service", self.sub_category)) if v]
        return ", ".join(bits) or "none"


def _scoped(sid: str, scope: Scope, date_col: str = "created_date") -> pd.DataFrame:
    """The session narrowed by those filters. The one way a report gets data."""
    df = _apply_dim_filters(_get_session(sid), assigned_to=scope.assigned_to,
                            team=scope.team, area=scope.area,
                            sub_category=scope.sub_category)
    return _filter_by_range(df, date_col, scope.date_from, scope.date_to)


COLUMN_ALIASES: dict[str, list[str]] = {
    "ticket_number":       ["Number", "Ticket Number", "TicketNumber", "Ticket ID", "ID"],
    "short_description":   ["Short description", "Short Description", "Description", "Summary", "Title"],
    "assigned_to":         ["Assigned to", "Assigned To", "AssignedTo", "Assignee"],
    "state":               ["State", "Status"],
    "created_date":        ["Created", "Created Date", "CreatedDate", "Date Created", "Date Opened"],
    "preferred_live_date": ["Preferred Live Date", "PreferredLiveDate", "Live Date"],
    "due_date":            ["Due date", "Due Date", "DueDate"],
    "closed_date":         ["Closed", "Closed Date", "ClosedDate", "Date Closed", "Resolved Date",
                           "Resolution Date", "Date Resolved", "Resolved", "Closed On", "Close Date",
                           "Closure Date", "Date of Closure", "Completion Date", "Date Completed"],
    "sub_category":        ["Sub-Category", "Sub Category", "SubCategory", "Sub-category", "Category"],
    "ticket_creator":      ["Requested by", "Requested By", "Ticket Creator", "Creator", "Created By", "Raised By"],
    "watch_list":          ["Watch list", "Watch List", "WatchList", "Watchers"],
    "team":                ["Team", "team", "Business Unit"],
    "area":                ["Area", "Department", "Region", "Business Area"],
    "tags":                ["Tags", "tags", "Tag"],
}

# ── Working-day helpers ───────────────────────────────────────────────────────

# Public holidays observed by the hub (Tamil Nadu). Holidays landing on a
# weekend are harmless duplicates — the weekend mask already excludes them.
# 2025 and 2026 are as supplied; 2024 is best-effort for the same festival set
# and should be confirmed.
HOLIDAYS_BY_YEAR: dict[int, list[str]] = {
    2024: [
        "2024-01-01",  # New Year's Day
        "2024-01-15",  # Pongal
        "2024-01-26",  # Republic Day
        "2024-04-14",  # Tamil New Year (Sun)
        "2024-05-01",  # May Day
        "2024-08-15",  # Independence Day
        "2024-09-07",  # Ganesh Chaturthi (Sat)
        "2024-10-02",  # Gandhi Jayanti
        "2024-10-11",  # Ayudha Pooja
        "2024-10-31",  # Diwali
        "2024-12-25",  # Christmas
    ],
    2025: [
        "2025-01-01",  # New Year's Day
        "2025-01-14",  # Pongal
        "2025-01-26",  # Republic Day (Sun)
        "2025-04-14",  # Tamil New Year
        "2025-05-01",  # May Day
        "2025-08-15",  # Independence Day
        "2025-08-27",  # Ganesh Chaturthi
        "2025-10-01",  # Ayudha Pooja
        "2025-10-02",  # Gandhi Jayanti
        "2025-10-20",  # Diwali
        "2025-12-25",  # Christmas
    ],
    2026: [
        "2026-01-01",  # New Year's Day
        "2026-01-15",  # Pongal
        "2026-01-26",  # Republic Day
        "2026-04-14",  # Tamil New Year
        "2026-04-23",  # Tamil Nadu Elections
        "2026-05-01",  # May Day
        "2026-08-15",  # Independence Day (Sat)
        "2026-09-14",  # Ganesh Chaturthi
        "2026-10-02",  # Gandhi Jayanti
        "2026-10-19",  # Ayudha Pooja
        "2026-11-09",  # Diwali
        "2026-12-25",  # Christmas
    ],
    # The same set as 2026, less the one-off election day. Ayudha Pooja and
    # Deepavali are the two the sources disagree on — the paper reporting the
    # state announcement has the 8th and 28th, some calendar sites the 9th and
    # 29th. Neither falls on a weekday on either reading, so no working-day
    # count here changes whichever is right.
    2027: [
        "2027-01-01",  # New Year's Day
        "2027-01-15",  # Pongal (Fri)
        "2027-01-26",  # Republic Day
        "2027-04-14",  # Tamil New Year
        "2027-05-01",  # May Day (Sat)
        "2027-08-15",  # Independence Day (Sun)
        "2027-09-04",  # Ganesh Chaturthi (Sat)
        "2027-10-02",  # Gandhi Jayanti (Sat)
        "2027-10-08",  # Ayudha Pooja
        "2027-10-28",  # Diwali
        "2027-12-25",  # Christmas (Sat)
    ],
}
_HOLIDAY_DATES = np.array(
    sorted({d for yr in HOLIDAYS_BY_YEAR.values() for d in yr}), dtype="datetime64[D]"
)
_HOLIDAY_SET = {np.datetime64(d, "D") for d in _HOLIDAY_DATES}

WORK_DAY_START = 9    # 09:00
WORK_DAY_END   = 18   # 18:00
WORK_DAY_HOURS = WORK_DAY_END - WORK_DAY_START   # 9 productive hours per day

# Ticket timestamps are normalised to tz-naive UTC on ingest (see
# _parse_dates_robust), but the 09:00–18:00 window and the holiday list are
# local to the hub. Shift into local time before slicing the working day.
# India observes no DST, so a fixed offset is exact.
BUSINESS_TZ_OFFSET = timedelta(hours=5, minutes=30)   # UTC → IST


def _is_working_day(d: date) -> bool:
    return d.weekday() < 5 and np.datetime64(d, "D") not in _HOLIDAY_SET


def business_hours_between(start, end) -> Optional[float]:
    """Working hours between two instants: 09:00–18:00, Mon–Fri, holidays excluded.

    Currently unused — it backed the Avg Turnaround Time card, which was
    removed. Kept because it is tested and shares the holiday calendar that
    the SLA and attendance features still rely on.

    Time outside the working window contributes nothing, so a ticket raised at
    17:00 Friday and closed at 10:00 Monday counts 2 hours, not 65. Returns None
    when either endpoint is missing.
    """
    if start is None or end is None or pd.isna(start) or pd.isna(end):
        return None
    start = pd.Timestamp(start) + BUSINESS_TZ_OFFSET
    end   = pd.Timestamp(end)   + BUSINESS_TZ_OFFSET
    if end <= start:
        return 0.0

    sd, ed = start.date(), end.date()

    def _clamp(ts, day):
        lo = pd.Timestamp(datetime.combine(day, time(WORK_DAY_START, 0)))
        hi = pd.Timestamp(datetime.combine(day, time(WORK_DAY_END, 0)))
        return min(max(ts, lo), hi), lo, hi

    if sd == ed:
        if not _is_working_day(sd):
            return 0.0
        s, _, _ = _clamp(start, sd)
        e, _, _ = _clamp(end, sd)
        return max((e - s).total_seconds() / 3600.0, 0.0)

    total = 0.0
    if _is_working_day(sd):                      # tail of the first day
        s, _, hi = _clamp(start, sd)
        total += (hi - s).total_seconds() / 3600.0
    if _is_working_day(ed):                      # head of the last day
        e, lo, _ = _clamp(end, ed)
        total += (e - lo).total_seconds() / 3600.0
    # Whole working days strictly between the two dates. busday_count is
    # [begin, end), so begin=sd+1, end=ed covers sd+1 … ed-1.
    full_days = int(np.busday_count(
        np.datetime64(sd, "D") + 1, np.datetime64(ed, "D"), holidays=_HOLIDAY_DATES
    ))
    total += max(full_days, 0) * WORK_DAY_HOURS
    return round(total, 2)


def add_working_days(start, num_days: int):
    """Return SLA due date: num_days working days from start, where start = Day 1.

    Holidays count as non-working, like weekends. They did not until now, which
    made every SLA date up to twelve days optimistic across a year while
    business_hours_between — reading the same calendar — disagreed with it.
    """
    if pd.isna(start):
        return pd.NaT
    try:
        current = start.date() if isinstance(start, (pd.Timestamp, datetime)) else start
        while not _is_working_day(current):    # advance to Day 1
            current += timedelta(days=1)
        days_counted = 1
        while days_counted < num_days:
            current += timedelta(days=1)
            if _is_working_day(current):
                days_counted += 1
        return pd.Timestamp(current)
    except Exception:
        return pd.NaT


def working_days_between(start, end) -> Optional[int]:
    """Working days elapsed from start to end, weekends and holidays excluded.

    The start day itself is not counted, so a ticket raised and closed on one
    day took 0 working days and one raised on Friday and closed on Monday took
    1. Counting the start day would make every same-day close look like a day's
    work, and an SLA of "10 working days" would be met in nine.
    """
    if start is None or end is None or pd.isna(start) or pd.isna(end):
        return None
    try:
        sd = start.date() if isinstance(start, (pd.Timestamp, datetime)) else start
        ed = end.date() if isinstance(end, (pd.Timestamp, datetime)) else end
    except Exception:
        return None
    if ed < sd:
        return 0
    # [begin, end): from the day after the start, through the end day itself.
    return int(np.busday_count(np.datetime64(sd, "D") + 1,
                               np.datetime64(ed, "D") + 1,
                               holidays=_HOLIDAY_DATES))


def calendar_days_to(target, today: date) -> Optional[int]:
    if target is None or (isinstance(target, float) and np.isnan(target)):
        return None
    try:
        t = target.date() if isinstance(target, (pd.Timestamp, datetime)) else target
        return (t - today).days
    except Exception:
        return None


def working_days_remaining(sla_date, today: date) -> Optional[int]:
    """Working days from today (inclusive) to sla_date (inclusive).
    Returns a negative number if the SLA is already overdue."""
    if sla_date is None or (isinstance(sla_date, float) and np.isnan(sla_date)):
        return None
    try:
        t = sla_date.date() if isinstance(sla_date, (pd.Timestamp, datetime)) else sla_date
        # np.busday_count(d1, d2) counts Mon-Fri days in [d1, d2)
        # Adding timedelta(1) makes it inclusive of t
        return int(np.busday_count(today.isoformat(), (t + timedelta(days=1)).isoformat()))
    except Exception:
        return None

# ── Priority engine ────────────────────────────────────────────────────────────

_LABEL_RANK = {"Overdue": 5, "Critical": 4, "High": 3, "Medium": 2, "Normal": 1}

def _date_urgency(days: Optional[int]) -> tuple[int, str]:
    """Return (score, label) for a single deadline expressed as days-remaining."""
    if days is None:
        return 0, "Normal"
    if days < 0:
        return 1000 + abs(days) * 10, "Overdue"
    if days <= 2:
        return 700, "Critical"
    if days <= 5:
        return 450, "High"
    if days <= 10:
        return 200, "Medium"
    return max(0, 100 - days), "Normal"


def compute_priority(row: dict, today: date) -> dict:
    days_sla = calendar_days_to(row.get("sla_due_date"), today)
    days_pld = calendar_days_to(row.get("preferred_live_date"), today)

    sla_score, sla_label = _date_urgency(days_sla)
    pld_score, pld_label = _date_urgency(days_pld)

    # Label = most urgent of the two dates (PLD has equal standing to SLA)
    label = sla_label if _LABEL_RANK[sla_label] >= _LABEL_RANK[pld_label] else pld_label

    # Score = dominant date + 50 % of the secondary date (avoid double-counting)
    if sla_score >= pld_score:
        score = sla_score + pld_score // 2
    else:
        score = pld_score + sla_score // 2

    # Ticket age as tiebreaker (capped so it never flips the label)
    age = None
    if pd.notna(row.get("created_date")):
        cd = row["created_date"]
        cd = cd.date() if isinstance(cd, (pd.Timestamp, datetime)) else cd
        age = max((today - cd).days, 0)
        score += min(age, 100)

    row["days_to_sla"] = days_sla
    row["days_to_pld"] = days_pld
    row["ticket_age"]  = age
    row["priority_score"] = score
    row["priority_label"] = label
    return row

# ── Excel processing ───────────────────────────────────────────────────────────

def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    rename: dict[str, str] = {}
    for col in df.columns:
        key = col.strip()
        for internal, variants in COLUMN_ALIASES.items():
            if key in variants or key.lower() in [v.lower() for v in variants]:
                rename[col] = internal
                break
    return df.rename(columns=rename)


def _parse_dates_robust(series: pd.Series) -> pd.Series:
    """Parse dates — handles tz-aware ISO strings from Apps Script and plain dates from Excel."""
    try:
        # utc=True converts ALL inputs to UTC-aware, then tz_convert(None) strips to tz-naive
        s = pd.to_datetime(series, errors="coerce", dayfirst=False, utc=True)
        result = s.dt.tz_convert(None)
        # Force ns precision so datetime64[s] (pandas 2.0+) doesn't break date comparisons
        return result.astype("datetime64[ns]")
    except Exception:
        pass
    # Per-value fallback for unusual formats
    def _parse_one(v):
        if v is None or (isinstance(v, float) and np.isnan(v)) or v == "":
            return pd.NaT
        try:
            ts = pd.Timestamp(v)
            if ts.tzinfo:
                ts = ts.tz_convert("UTC").replace(tzinfo=None)
            return ts
        except Exception:
            return pd.NaT
    return pd.Series([_parse_one(v) for v in series], index=series.index, dtype="datetime64[ns]")


def _price_tickets(df: pd.DataFrame, announce: bool = False) -> pd.DataFrame:
    """What a ticket is estimated to cost, and what it is judged against.

    Both look up the ticket's OWN sub-category. The five sub-categories are
    what tickets carry; "Demand Engagement Activations" is a display roll-up of
    three of them and its 12.7 hours is a blend of 20, 7.27 and 20 — so pricing
    a Demand Creation ticket at the blend would understate it by 7.3 hours and
    an Email – Local one by 5.4, in opposite directions. The blend is correct
    only for a mixed basket, never for a known ticket.

    A ticket whose sub-category is missing or unrecognised gets no estimate
    rather than a guessed one; the count is reported so the gap is visible
    instead of quietly rounding every total down.

    This is called again whenever the figures are read, not only at upload, so
    that editing a rate in Rates & SLA reaches the page without re-uploading
    the export. It is a dictionary lookup per row and costs nothing worth
    saving.
    """
    if "sub_category" not in df.columns:
        df["est_hours"] = None
        df["sla_wd"] = None
        return df

    rates = {str(k).strip(): v for k, v in BANDWIDTH_RATES.items()}
    slas = {str(k).strip(): v for k, v in SLA_RULES.items()}

    def _hours(sc):
        rate = rates.get(str(sc).strip()) if pd.notna(sc) else None
        return round(BANDWIDTH_HOURS_PER_DAY / rate, 4) if rate else None

    df["est_hours"] = df["sub_category"].map(_hours)
    df["sla_wd"] = df["sub_category"].map(
        lambda sc: slas.get(str(sc).strip()) if pd.notna(sc) else None)
    unpriced = int(df["est_hours"].isna().sum())
    if announce and unpriced:
        missing = sorted({str(v) for v in df.loc[df["est_hours"].isna(), "sub_category"]
                          .dropna().unique()})
        print(f"[PARSE] {unpriced} rows have no effort estimate"
              + (f" — unrecognised sub-categories: {missing}" if missing else
                 " — no sub-category"), flush=True)
    return df


def process_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df = normalize_columns(df.copy())
    df = normalize_sub_category(df)

    detected_cols = [c for c in ["created_date", "preferred_live_date", "due_date", "closed_date"] if c in df.columns]
    print(f"[PARSE] Columns detected: {list(df.columns)}", flush=True)

    for dc in ["created_date", "preferred_live_date", "due_date", "closed_date"]:
        if dc in df.columns:
            sample = df[dc].dropna().head(3).tolist()
            print(f"[PARSE] {dc} sample (raw): {sample}", flush=True)
            s = _parse_dates_robust(df[dc])
            parsed_count = s.notna().sum()
            print(f"[PARSE] {dc} parsed {parsed_count}/{len(s)} rows", flush=True)
            df[dc] = s

    # Rows that were never work: cancelled, duplicated, rejected outright.
    # Distinct from EXCLUDED_STATES, which means closed. If none of these
    # strings appear in the export this does nothing, and the log says so
    # rather than leaving it to be assumed.
    if "state" in df.columns and ua_config.EXCLUDED_TICKET_STATES:
        drop = df["state"].astype(str).str.strip().str.lower().isin(
            {v.strip().lower() for v in ua_config.EXCLUDED_TICKET_STATES})
        if drop.any():
            print(f"[PARSE] Dropped {int(drop.sum())} rows in states "
                  f"{sorted(set(df.loc[drop, 'state'].astype(str)))}", flush=True)
            df = df[~drop]

    str_cols = ["state", "sub_category", "assigned_to", "area", "team",
                "ticket_creator", "ticket_number", "short_description", "tags", "watch_list"]
    for sc in str_cols:
        if sc in df.columns:
            df[sc] = df[sc].astype(str).str.strip().replace({"nan": pd.NA, "None": pd.NA, "": pd.NA})

    # Names the export mangled, put back. Both person columns, because the same
    # person shows up as a requester on one row and an assignee on another, and
    # a name spelled two ways is two people to every groupby on this page.
    for person_col in ("ticket_creator", "assigned_to"):
        if person_col in df.columns:
            df[person_col] = df[person_col].map(
                lambda n: name_repair.repair(n) if pd.notna(n) else n)

    # Apply only explicit aliases (no auto prefix-match — sheet names are used as-is)
    if "assigned_to" in df.columns and ASSIGNEE_ALIASES:
        df["assigned_to"] = df["assigned_to"].map(lambda n: ASSIGNEE_ALIASES.get(str(n), n) if pd.notna(n) else n)

    # Calculate SLA due dates from Created date using working-days rules
    def _sla(row):
        sc = row.get("sub_category")
        cd = row.get("created_date")
        if pd.notna(sc) and pd.notna(cd):
            days = SLA_RULES.get(str(sc).strip())
            if days:
                return add_working_days(cd, days)
        return pd.NaT

    df["sla_due_date"] = pd.to_datetime(df.apply(_sla, axis=1), errors="coerce").astype("datetime64[ns]")

    df = _price_tickets(df, announce=True)

    if "state" in df.columns:
        df["is_active"] = ~df["state"].isin(EXCLUDED_STATES)
    else:
        df["is_active"] = True

    today = date.today()
    df["days_to_sla"]    = pd.array([pd.NA] * len(df), dtype="Int64")
    df["days_to_pld"]    = pd.array([pd.NA] * len(df), dtype="Int64")
    df["ticket_age"]     = pd.array([pd.NA] * len(df), dtype="Int64")
    df["priority_score"] = pd.array([0]     * len(df), dtype="Int64")
    df["priority_label"] = "N/A"

    for idx, row in df[df["is_active"]].iterrows():
        result = compute_priority(row.to_dict(), today)
        df.at[idx, "days_to_sla"]    = result["days_to_sla"]
        df.at[idx, "days_to_pld"]    = result["days_to_pld"]
        df.at[idx, "ticket_age"]     = result["ticket_age"]
        df.at[idx, "priority_score"] = result["priority_score"]
        df.at[idx, "priority_label"] = result["priority_label"]

    return df


def _safe_val(v):
    if v is pd.NA or v is pd.NaT:
        return None
    if isinstance(v, (pd.Timestamp, datetime)):
        return v.isoformat() if pd.notna(v) else None
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return None if np.isnan(v) else float(v)
    if isinstance(v, float) and np.isnan(v):
        return None
    return v


def df_to_records(df: pd.DataFrame) -> list[dict]:
    return [{k: _safe_val(v) for k, v in row.items()} for _, row in df.iterrows()]

# ── Upload ─────────────────────────────────────────────────────────────────────

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    if not file.filename.endswith((".xlsx", ".xls")):
        raise HTTPException(400, "Only .xlsx / .xls files are supported")
    content = await file.read()
    try:
        df = pd.read_excel(io.BytesIO(content), engine="openpyxl")
    except Exception as exc:
        raise HTTPException(400, f"Could not parse Excel file: {exc}")

    df = process_dataframe(df)
    sid = str(uuid.uuid4())
    _register_session(sid, df)

    active = df[df["is_active"]]
    return {
        "session_id": sid,
        "filename": file.filename,
        "total_rows": len(df),
        "total_active": int(len(active)),
        "overdue_sla": int((active["days_to_sla"].dropna() < 0).sum()),
        "due_within_5": int(
            ((active["days_to_sla"].dropna() >= 0) & (active["days_to_sla"].dropna() <= 5)).sum()
        ),
        "columns_detected": list(df.columns),
    }

class JsonUploadBody(BaseModel):
    rows: List[dict]
    source_label: str = "Google Sheet"

@app.post("/api/upload-json")
async def upload_json(body: JsonUploadBody):
    if not body.rows:
        raise HTTPException(400, "rows array is empty")
    print(f"[UPLOAD] Received {len(body.rows)} rows from '{body.source_label}'", flush=True)
    if body.rows:
        print(f"[UPLOAD] First row keys: {list(body.rows[0].keys())}", flush=True)
        # Log sample Created/Closed values to diagnose date format
        for key in body.rows[0].keys():
            if key.lower() in ("created", "closed", "created date", "closed date"):
                print(f"[UPLOAD] Sample '{key}' values: {[r.get(key) for r in body.rows[:3]]}", flush=True)
    try:
        df = pd.DataFrame(body.rows)
    except Exception as exc:
        raise HTTPException(400, f"Could not build DataFrame: {exc}")
    df = process_dataframe(df)
    sid = str(uuid.uuid4())
    _register_session(sid, df)
    active = df[df["is_active"]]
    date_col_status = {
        col: int(df[col].notna().sum())
        for col in ["created_date", "closed_date", "due_date", "preferred_live_date"]
        if col in df.columns
    }
    print(f"[UPLOAD] Session {sid}: {len(df)} rows, date cols={date_col_status}", flush=True)
    return {
        "session_id": sid,
        "filename": body.source_label,
        "total_rows": len(df),
        "total_active": int(len(active)),
        "overdue_sla": int((active["days_to_sla"].dropna() < 0).sum()),
        "due_within_5": int(
            ((active["days_to_sla"].dropna() >= 0) & (active["days_to_sla"].dropna() <= 5)).sum()
        ),
        "date_cols": date_col_status,
        "columns_detected": list(df.columns),
    }

# ── Feedback CSV transform ─────────────────────────────────────────────────
# asmt_metric_result exports one row per (Instance, Metric) — seven metric rows
# per survey response, long/EAV shape. The rest of the feedback pipeline
# (_detect_feedback_columns) expects one row per response with each metric as
# its own column, so this pivots before anything else touches it.
_FEEDBACK_SOURCE_FILTER = "Service Feedback Form"

# Renamed so the pivoted columns line up with what _detect_feedback_columns
# already looks for, and so "Assigned to" (the requester in this export) can
# never be mistaken for the specialist column, which the raw name invites —
# "assigned to" is the FIRST candidate the specialist detector tries.
_FEEDBACK_RENAME = {
    "Instance": "Instance Number",
    "Assigned to": "Requester Name",
    "Updated": "Submitted Date",
}


# Confirmed against a real feedback export from this instance — same class of
# bug as tickets: ServiceNow's ?CSV returns internal/related-field names, not
# the display labels the list view shows. "user" holds the requester's name,
# "string_value" the answer, "source_id" the survey-template label used to
# separate the real feedback form from an unrelated survey sharing a metric
# name with it ("Overall Rating" exists in both).
_FEEDBACK_RAW_FIELD_RENAME = {
    "instance":                  "Instance",
    "instance.task_id":          "Task",
    "instance.sys_updated_by":   "Updated by",
    "source_id":                 "Source",
    "metric.category":           "Category",
    "metric.metric_type":        "Type",
    "metric":                    "Metric",
    "instance_question":         "Question",
    "user":                      "Assigned to",
    "string_value":              "String value",
    "sys_updated_on":            "Updated",
    "template_definition":       "Template definition",
}


def normalize_feedback_csv_headers(df: pd.DataFrame) -> pd.DataFrame:
    """Same idea as normalize_ticket_csv_headers: rename only the columns that
    match a known raw name, so an export already using display labels (e.g. a
    manually cleaned sheet) passes through unchanged."""
    rename = {c: _FEEDBACK_RAW_FIELD_RENAME[c] for c in df.columns if c in _FEEDBACK_RAW_FIELD_RENAME}
    if rename:
        print(f"[UPLOAD-CSV] Normalized {len(rename)} raw feedback field name(s): "
              f"{list(rename.keys())}", flush=True)
    return df.rename(columns=rename)


def transform_feedback_csv(text: str) -> pd.DataFrame:
    """EAV ServiceNow export -> one row per response.

    Every real response syncs, regardless of who it names as the specialist —
    including a blank one. Confirmed against a real export: 8 of 72 genuine
    Service Feedback Form responses have no Specialist Name recorded in
    ServiceNow at all (the field itself is blank), even though the historical
    reference sheet has the correct name for every one of them from someone
    checking by hand. Filtering by a tracked-specialist whitelist here meant
    those 8 were dropped before they ever reached storage, so there was no row
    left for that correction to attach to — the sync was silently discarding
    real feedback. Any scoping to particular specialists belongs at reporting
    time, not at ingestion, so a correction always has something to land on.
    """
    raw = pd.read_csv(io.StringIO(text))
    raw = normalize_feedback_csv_headers(raw)
    missing = {"Instance", "Metric", "String value", "Source"} - set(raw.columns)
    if missing:
        # Naming the columns actually present, not just the ones absent — the
        # tickets sync hit this same class of bug (ServiceNow exporting raw
        # field names instead of display labels) and the fix took two rounds
        # partly because the first error didn't show what the raw export
        # actually looked like.
        raise ValueError(
            f"Export is missing expected columns: {', '.join(sorted(missing))}. "
            f"Columns actually present: {', '.join(raw.columns)}"
        )

    # Other assessment templates (e.g. "Release Feedback Survey") share a metric
    # name ("Overall Rating") with this one, so filtering by Source rather than
    # by which metrics are present is what actually isolates the right rows.
    raw = raw[raw["Source"].astype(str).str.contains(_FEEDBACK_SOURCE_FILTER, na=False)]
    if raw.empty:
        return pd.DataFrame()

    wide = raw.pivot_table(
        index=["Instance", "Assigned to"], columns="Metric",
        values="String value", aggfunc="first",
    ).reset_index()

    # The submission date lives per metric row, not per instance; take the
    # latest one seen for that instance rather than losing it in the pivot.
    dates = raw.groupby("Instance")["Updated"].max()
    wide = wide.merge(dates, on="Instance", how="left")

    wide = wide.rename(columns=_FEEDBACK_RENAME)
    # Area/FL/Frontlines never come from ServiceNow — they are added by hand,
    # per response, after the fact. Carrying them as empty columns on every
    # freshly synced row (rather than only on rows someone has already
    # annotated) means the master-sheet grid always shows them as editable
    # cells for new responses, not just old ones.
    for col in ("Area", "FL", "Frontlines"):
        if col not in wide.columns:
            wide[col] = ""
    return wide


# ── Ticket CSV header normalization ──────────────────────────────────────────
# ServiceNow's ?CSV list export sometimes returns internal field names — the
# backend's technical identifiers, snake_case with a "u_"/"sys_" prefix for
# custom and system fields — rather than the display labels the list view
# shows on screen. Confirmed against a real export from this instance:
#   state, assigned_to, u_sub_category, sys_created_on, u_preffered_live_date...
# Everything downstream (this file's own normalize_columns/COLUMN_ALIASES, and
# every exact-key lookup in the email tracker's JS) expects the display labels
# — "State", "Assigned to", "Sub-Category" — so 14 of 16 columns were silently
# dropped before reaching either consumer, not just the tracker.
#
# Renaming here, once, at ingestion, means every reader keeps working with the
# labels it has always used rather than teaching each of them to recognize a
# second naming scheme. Explicit rather than a generic snake_case humanizer
# because the mapping isn't mechanically derivable from the raw string alone —
# "u_sub_category" needs a hyphen, not the space a humanizer would produce, and
# "u_preffered_live_date" carries a misspelling in this instance's own field
# name that has to be corrected, not preserved.
_TICKET_RAW_FIELD_RENAME = {
    "number":                 "Number",
    "short_description":      "Short description",
    "u_sub_category":          "Sub-Category",
    "requested_by":            "Requested by",
    "watch_list":              "Watch list",
    "u_team":                  "Team",
    "u_area":                  "Area",
    "assigned_to":             "Assigned to",
    "state":                   "State",
    "u_preffered_live_date":   "Preferred Live Date",
    "due_date":                "Due date",
    "sys_tags":                "Tags",
    "sys_created_on":          "Created",
    "closed_at":                "Closed",
    "opened_by":                "Opened by",
    "activity_due":             "Activity due",
}


# ── Sub-Category dash normalization ──────────────────────────────────────────
# Confirmed against a real export: 187 rows use an en dash for "Content
# Production – Graphic Design" and 2 use a plain hyphen for the identically
# spelled category — someone typed it differently at some point, and ServiceNow
# stores whatever was typed rather than a single picklist value. Left alone,
# these read as two different categories everywhere downstream: two checkboxes
# in the filter, two slices in every by-service breakdown, and the 2 mis-typed
# rows silently missing from the real total whenever someone filters by the
# category. Collapsing dash variants to one canonical form at ingestion means
# every reader — Postgres snapshot, dashboard filters, email tracker — sees one
# category, not the specific keyboard used to type it.
# Every exact-match constant elsewhere in this file — BANDWIDTH_RATES, the SLA
# day counts, DEMAND_ENGAGEMENT_SUBS, BAU_SERVICES_DISPLAY — is keyed on the en
# dash spelling ("Content Production – Graphic Design"), so that is the
# canonical form to normalize toward, not a plain hyphen: a different choice
# here would silently stop every one of those lookups matching for tickets
# synced through this path, trading one inconsistency for a worse one.
_DASH_VARIANTS = re.compile(r"\s*[\u2012\u2013\u2014\u2212-]\s*")


def normalize_sub_category(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse dash variants in the sub-category to one canonical spelling.

    Accepts either the display label ("Sub-Category", pre-normalize_columns) or
    the internal name ("sub_category", after it), because this runs from
    process_dataframe — which every ingestion path funnels through — rather
    than only from the ServiceNow sync where the problem was first noticed.
    Excel uploads and the sheet path produce the same two-spellings-one-category
    split, and fixing it in only one path left the others quietly broken.
    """
    for col in ("Sub-Category", "sub_category"):
        if col in df.columns:
            df[col] = (
                df[col].astype(str).str.strip()
                # isinstance, not truthiness: pandas 3 keeps a missing value as
                # NA through astype(str) rather than turning it into "nan", so
                # a blank Sub-Category reached the regex as a float and took the
                # whole upload down with it.
                .apply(lambda v: _DASH_VARIANTS.sub(" \u2013 ", v)
                       if isinstance(v, str) and v and v not in ("nan", "None") else v)
            )
    return df


def normalize_ticket_csv_headers(df: pd.DataFrame) -> pd.DataFrame:
    """Rename raw ServiceNow field names to display labels, leaving anything
    already in display form untouched — safe to run whether the export used
    technical names or labels."""
    rename = {c: _TICKET_RAW_FIELD_RENAME[c] for c in df.columns if c in _TICKET_RAW_FIELD_RENAME}
    if rename:
        print(f"[UPLOAD-CSV] Normalized {len(rename)} raw ServiceNow field name(s): "
              f"{list(rename.keys())}", flush=True)
    return df.rename(columns=rename)


class CsvUploadBody(BaseModel):
    csv: str
    source_label: str = "ServiceNow"
    dataset: str = "tickets"      # which ServiceNow table this export came from
    synced_by: Optional[str] = None


# ── Feedback history import ───────────────────────────────────────────────────
# The reference sheet a specialist maintains by hand: one Assessment ID column
# (blank for feedback older than ServiceNow tracking), and Area/FL/Frontlines
# columns nobody else has a way to populate. Two different destinations for
# the same file, split on whether that ID is present:
#   has an Assessment ID -> the row already exists (or will) in a ServiceNow
#     sync; only its Area/FL/Frontlines are new information, so they become
#     overrides on that instance.
#   no Assessment ID -> the row itself will never come from ServiceNow, ever
#     — it predates tracking entirely — so the whole row becomes a permanent
#     manual row, immune to every future sync.
_HISTORY_COLUMNS = {
    "Assessment ID", "Frontlines", "FL", "Area", "Specialist Name", "Service Type",
    "Interaction", "Quality", "Overall", "Timeliness", "Feedback Comments", "Feedback Date",
}
_HISTORY_RATING_RENAME = {
    "Interaction": "Interaction Rating", "Quality": "Quality Rating",
    "Overall": "Overall Rating", "Timeliness": "Timeliness Rating",
    "Feedback Comments": "Detailed Feedback comments", "Feedback Date": "Submitted Date",
}


def _json_safe(value):
    """Recursively convert pandas/numpy types that json.dumps rejects.

    pd.read_csv returns plain strings for every cell; pd.read_excel returns
    real Timestamp objects for anything typed as a date, which is what the
    original CSV-only version of this endpoint never had to handle. Applied
    once, generically, rather than special-cased to the one column that
    happened to trigger it in this file — the next xlsx someone imports here
    could have a numeric or boolean column with the exact same problem.
    """
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, pd.Timestamp):
        return None if pd.isna(value) else value.strftime("%Y-%m-%d")
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return None if pd.isna(value) else float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


class HistoryImportBody(BaseModel):
    csv: Optional[str] = None
    xlsx_base64: Optional[str] = None   # the reference doc is Excel-native; no CSV-export step needed
    imported_by: Optional[str] = None


@app.post("/api/feedback/import-history")
async def import_feedback_history(body: HistoryImportBody):
    if body.xlsx_base64:
        import base64
        try:
            raw = pd.read_excel(io.BytesIO(base64.b64decode(body.xlsx_base64)))
        except Exception as exc:
            raise HTTPException(400, f"Could not parse the spreadsheet: {exc}")
    else:
        text = (body.csv or "").strip()
        if not text:
            raise HTTPException(400, "csv or xlsx_base64 body is required")
        try:
            raw = pd.read_csv(io.StringIO(text))
        except Exception as exc:
            raise HTTPException(400, f"Could not parse the CSV: {exc}")

    missing = _HISTORY_COLUMNS - set(raw.columns)
    if missing:
        raise HTTPException(
            400,
            f"Missing expected columns: {', '.join(sorted(missing))}. "
            f"Columns actually present: {', '.join(raw.columns)}",
        )

    raw = raw.astype(object).where(pd.notna(raw), None)
    has_id = raw["Assessment ID"].notna() & (raw["Assessment ID"].astype(str).str.strip() != "")

    overrides_written = 0
    for _, row in raw[has_id].iterrows():
        instance_id = str(row["Assessment ID"]).strip()
        # Specialist Name is corrected here too, not just Area/FL/Frontlines —
        # 8 real responses have ServiceNow's own Specialist Name field blank,
        # even though the reference sheet has the right person recorded for
        # every one of them. Without this, those rows sync with no specialist
        # at all and this sheet's whole reason for existing on them (naming
        # who actually handled it) never reaches storage.
        for col in ("Area", "FL", "Frontlines", "Specialist Name"):
            val = _json_safe(row.get(col))
            if val not in (None, ""):
                sn_data_api.set_override("feedback", instance_id, col, str(val), body.imported_by)
                overrides_written += 1

    manual_written = 0
    # Keyed on position within this subset, not content alone. Content-only
    # keys collapsed genuinely distinct rows that happen to read identically —
    # five rows in the real sheet share the exact same specialist, date and
    # comment, and 141 rows landed as 138 before this fix, silently dropping
    # three real responses. Position keeps every row distinct regardless of
    # whether its text matches another row's, while still being deterministic
    # enough that re-importing the same unchanged file updates the same 141
    # entries rather than creating fresh duplicates each time.
    for position, (_, row) in enumerate(raw[~has_id].iterrows()):
        basis = "|".join(str(row.get(c) or "") for c in
                          ("Specialist Name", "Feedback Date", "Feedback Comments", "Service Type"))
        row_key = f"MANUAL-{position:04d}-" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:8]
        payload = {
            "Instance Number": row_key,
            "Requester Name": None,
            "Specialist Name": row.get("Specialist Name"),
            "Service Type": row.get("Service Type"),
            "Detailed Feedback comments": row.get("Feedback Comments"),
            "Submitted Date": row.get("Feedback Date"),
            "Area": row.get("Area"),
            "FL": row.get("FL"),
            "Frontlines": row.get("Frontlines"),
        }
        for src, dst in (("Overall", "Overall Rating"), ("Quality", "Quality Rating"),
                          ("Timeliness", "Timeliness Rating"), ("Interaction", "Interaction Rating")):
            payload[dst] = row.get(src)
        sn_data_api.add_manual_row("feedback", row_key, _json_safe(payload), body.imported_by)
        manual_written += 1

    print(f"[FEEDBACK-HISTORY] {overrides_written} overrides, {manual_written} manual rows "
          f"from '{body.imported_by}'", flush=True)
    return {"ok": True, "overrides_written": overrides_written, "manual_rows_written": manual_written}


@app.post("/api/upload-csv")
async def upload_csv(body: CsvUploadBody):
    """Take a raw CSV export and store it.

    The ServiceNow browser extension posts here directly rather than writing to
    a Google Sheet first — one hop instead of three, and no Sheets OAuth. CSV is
    parsed with pandas rather than in the extension because quoted fields,
    embedded commas and newlines are exactly what a hand-rolled parser gets
    wrong, and ServiceNow descriptions contain all three.

    Tickets and feedback are different shapes on the ServiceNow side — tickets
    export one row per ticket, feedback exports one row per (survey, metric) —
    so `dataset` picks which path applies before anything shared runs.
    """
    text = (body.csv or "").strip()
    if not text:
        raise HTTPException(400, "csv body is empty")
    # An expired session gets you the login page, not an export. Catching it
    # here means the user is told to log in rather than seeing a parse error.
    head = text[:400].lstrip().lower()
    if head.startswith("<!doctype") or head.startswith("<html") or "<head>" in head:
        raise HTTPException(
            400,
            "ServiceNow returned a web page instead of CSV — the session has probably "
            "expired. Open ServiceNow, sign in, then sync again.",
        )

    if body.dataset == "feedback":
        try:
            frame = transform_feedback_csv(text)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(400, f"Could not parse the CSV: {exc}")
        if frame.empty:
            raise HTTPException(
                400,
                "No feedback rows matched — check the export contains Service Feedback "
                "Form responses for the tracked specialists.",
            )
        rows = frame.astype(object).where(pd.notna(frame), None).to_dict(orient="records")
        result = sn_data_api.save_snapshot("feedback", rows, body.synced_by)
        print(f"[UPLOAD-CSV] {len(rows)} feedback rows stored "
              f"(specialists: {frame['Specialist Name'].value_counts().to_dict() if 'Specialist Name' in frame else {}})",
              flush=True)
        return {
            "persisted": True,
            "dataset": "feedback",
            "total_rows": len(rows),
            # Blanks are now real, expected values here — a genuine response
            # where ServiceNow itself never recorded who handled it — so this
            # has to filter them rather than sort a mix of str and float(nan),
            # which sorted() cannot compare at all.
            "specialists": sorted(v for v in frame["Specialist Name"].unique().tolist() if isinstance(v, str)) if "Specialist Name" in frame else [],
        }

    try:
        frame = pd.read_csv(io.StringIO(text))
    except Exception as exc:
        raise HTTPException(400, f"Could not parse the CSV: {exc}")
    if frame.empty:
        raise HTTPException(400, "The export contained no rows")
    if body.dataset == "tickets":
        frame = normalize_ticket_csv_headers(frame)
        frame = normalize_sub_category(frame)

    print(f"[UPLOAD-CSV] {len(frame)} rows from '{body.source_label}' -> {body.dataset}", flush=True)

    # Persist before parsing into a session. The session lives in memory and dies
    # with the process; the snapshot is what makes a sync mean anything tomorrow,
    # and what lets a colleague see this data without syncing it themselves.
    rows = frame.astype(object).where(pd.notna(frame), None).to_dict(orient="records")
    stored = None
    try:
        stored = sn_data_api.save_snapshot(body.dataset, rows, body.synced_by)
    except HTTPException as exc:
        # No database yet — the in-memory session still works, so the sync is
        # useful now even if it will not survive a restart.
        print(f"[UPLOAD-CSV] Snapshot not stored: {exc.detail}", flush=True)
    except Exception as exc:
        print(f"[UPLOAD-CSV] Snapshot failed: {exc}", flush=True)

    # Corrections apply to what the dashboard reads, not just the stored copy.
    if stored:
        try:
            merged, _ = sn_data_api.load_rows(body.dataset)
            if merged:
                frame = pd.DataFrame(merged)
        except Exception:
            pass

    df = process_dataframe(frame)
    sid = str(uuid.uuid4())
    _register_session(sid, df)
    active = df[df["is_active"]]
    return {
        "persisted": bool(stored),
        "dataset": body.dataset,
        "session_id": sid,
        "filename": body.source_label,
        "total_rows": len(df),
        "total_active": int(len(active)),
        "overdue_sla": int((active["days_to_sla"].dropna() < 0).sum()),
        "due_within_5": int(
            ((active["days_to_sla"].dropna() >= 0) & (active["days_to_sla"].dropna() <= 5)).sum()
        ),
        "columns_detected": list(df.columns),
    }


# ── Overview ───────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/overview")
def overview(sid: str, assigned_to: str = '', team: str = '', area: str = '', sub_category: str = '', date_from: str = '', date_to: str = ''):
    df = _get_session(sid)

    # Apply date range filters if provided
    if date_from:
        df = df[df["created_date"].dropna() >= pd.Timestamp(date_from)]
    if date_to:
        df = df[df["created_date"].dropna() <= pd.Timestamp(date_to)]

    # Apply dimension filters if provided (comma-separated = multi-select)
    df = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    active = df[df["is_active"]]

    def _list(col):
        return sorted(df[col].dropna().unique().tolist()) if col in df.columns else []

    today = date.today()
    closed_this_week = 0
    if "closed_date" in df.columns:
        week_start = today - timedelta(days=today.weekday())
        closed_this_week = int(
            (df["closed_date"].dropna() >= pd.Timestamp(week_start)).sum()
        )

    ages = active["ticket_age"].dropna()

    sub_cats = _list("sub_category")
    if "sub_category" in df.columns and any(sc in df["sub_category"].values for sc in DEMAND_ENGAGEMENT_SUBS):
        if "Demand Engagement Activations" not in sub_cats:
            sub_cats.append("Demand Engagement Activations")
            sub_cats.sort()

    return {
        "total_active": int(len(active)),
        "total_all": int(len(df)),
        "overdue_sla": int((active["days_to_sla"].dropna() < 0).sum()),
        "due_within_5": int(
            ((active["days_to_sla"].dropna() >= 0) & (active["days_to_sla"].dropna() <= 5)).sum()
        ),
        "pending_confirmation": int(
            active["state"].isin(["Pending Confirmation"]).sum() if "state" in df.columns else 0
        ),
        "closed_this_week": closed_this_week,
        "avg_age": round(float(ages.mean()), 1) if len(ages) else 0,
        "assigned_to_list":   _list("assigned_to"),
        "sub_category_list":  sub_cats,
        "state_list":         _list("state"),
        "area_list":          _list("area"),
        "team_list":          _list("team"),
        "creator_list":       _list("ticket_creator"),
    }

# ── Monthly created ────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/monthly-created")
def monthly_created(sid: str, scope: Scope = Depends()):
    df = _scoped(sid, scope)
    if "created_date" not in df.columns:
        return []
    df2 = df.dropna(subset=["created_date"]).copy()
    df2["month"] = df2["created_date"].dt.to_period("M")
    counts = df2.groupby("month").size().reset_index(name="count").sort_values("month")
    return [
        {"month": str(r["month"]), "label": r["month"].strftime("%b %Y"), "count": int(r["count"])}
        for _, r in counts.iterrows()
    ]

# ── Weekly created vs closed ───────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/weekly-comparison")
def weekly_comparison(sid: str, scope: Scope = Depends()):
    df = _scoped(sid, scope)
    weeks: dict[str, dict] = {}

    if "created_date" in df.columns:
        tmp = df.dropna(subset=["created_date"]).copy()
        tmp["wk"] = tmp["created_date"].dt.to_period("W").apply(lambda p: p.start_time.date())
        for wk, grp in tmp.groupby("wk"):
            k = str(wk)
            weeks.setdefault(k, {"week": k, "label": _week_label(wk), "created": 0, "closed": 0})
            weeks[k]["created"] = int(len(grp))

    if "closed_date" in df.columns:
        tmp = df.dropna(subset=["closed_date"]).copy()
        tmp["wk"] = tmp["closed_date"].dt.to_period("W").apply(lambda p: p.start_time.date())
        for wk, grp in tmp.groupby("wk"):
            k = str(wk)
            weeks.setdefault(k, {"week": k, "label": _week_label(wk), "created": 0, "closed": 0})
            weeks[k]["closed"] = int(len(grp))

    return sorted(weeks.values(), key=lambda x: x["week"])

# ── Weekly by assignee ─────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/weekly-by-assignee")
def weekly_by_assignee(sid: str, assignees: Optional[str] = Query(None), scope: Scope = Depends()):
    df = _scoped(sid, scope)
    if "created_date" not in df.columns or "assigned_to" not in df.columns:
        return {"weeks": [], "assignees": []}

    tmp = df.dropna(subset=["created_date", "assigned_to"]).copy()
    if assignees:
        wanted = [a.strip() for a in assignees.split(",")]
        tmp = tmp[tmp["assigned_to"].isin(wanted)]

    tmp["wk"] = tmp["created_date"].dt.to_period("W").apply(lambda p: p.start_time.date())
    all_assignees = sorted(tmp["assigned_to"].unique().tolist())

    pivot = tmp.groupby(["wk", "assigned_to"]).size().unstack(fill_value=0).reset_index()

    result = []
    for _, row in pivot.sort_values("wk").iterrows():
        wk = row["wk"]
        entry = {"week": str(wk), "label": _week_label(wk)}
        for a in all_assignees:
            entry[a] = int(row.get(a, 0))
        result.append(entry)

    return {"weeks": result, "assignees": all_assignees}

# ── By area ────────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/by-area")
def by_area(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df = _get_session(sid)
    if "area" not in df.columns:
        return []
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, sub_category=sub_category)
    counts = tmp.dropna(subset=["area"]).groupby("area").size().reset_index(name="count")
    return [{"area": r["area"], "count": int(r["count"])} for _, r in counts.sort_values("count", ascending=False).iterrows()]

# ── By team ────────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/by-team")
def by_team(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df = _get_session(sid)
    if "team" not in df.columns:
        return []
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, area=area, sub_category=sub_category)
    counts = tmp.dropna(subset=["team"]).groupby("team").size().reset_index(name="count")
    return [{"team": r["team"], "count": int(r["count"])} for _, r in counts.sort_values("count", ascending=False).iterrows()]

# ── By assignee ────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/by-assignee")
def by_assignee(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    if "assigned_to" not in df.columns:
        return []
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, team=team, area=area, sub_category=sub_category)
    counts = tmp.dropna(subset=["assigned_to"]).groupby("assigned_to").size().reset_index(name="count")
    return [{"assigned_to": r["assigned_to"], "count": int(r["count"])} for _, r in counts.sort_values("count", ascending=False).iterrows()]

# ── By creator ─────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/by-creator")
def by_creator(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    if "ticket_creator" not in df.columns:
        return []
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, team=team, area=area, sub_category=sub_category)
    counts = (
        tmp.dropna(subset=["ticket_creator"])
        .groupby("ticket_creator").size()
        .reset_index(name="count")
        .sort_values("count", ascending=False)
    )
    return [{"creator": r["ticket_creator"], "count": int(r["count"])} for _, r in counts.iterrows()]

# ── Inflow vs Outflow ──────────────────────────────────────────────────────────

def _fill_period_gaps(periods: dict, freq: str, group_by: str,
                      date_from: Optional[str], date_to: Optional[str], blank) -> None:
    """Insert zero-filled entries for periods that saw no activity.

    groupby only yields periods that actually contain rows, so a week where
    nothing was assigned and nothing was resolved disappears from the series
    entirely — the table then jumps straight from one busy week to the next and
    a quiet stretch reads as though it never happened. That matters most when
    filtering to one person, where the gaps are the point.

    The span is the date filter when one is set (so an explicitly chosen range
    shows all of its weeks, including empty ones at either end), otherwise the
    first to last period that has data.
    """
    observed = sorted(periods)
    lo = date_from or (observed[0] if observed else None)
    hi = date_to or (observed[-1] if observed else None)
    if not lo or not hi:
        return
    try:
        rng = pd.period_range(start=pd.Timestamp(lo), end=pd.Timestamp(hi), freq=freq)
    except Exception:
        return
    for p in rng:
        d = p.start_time.date()
        periods.setdefault(str(d), blank(str(d), d))


@app.get("/api/sessions/{sid}/inflow-outflow")
def inflow_outflow(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    group_by: str = Query("week", pattern="^(week|month)$"),
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    df = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    periods: dict[str, dict] = {}
    freq = "W" if group_by == "week" else "M"

    def _blank(k, p):
        return {"period": k, "label": _period_label(p, group_by),
                "inflow": 0, "outflow": 0, "closed_completed": 0, "closed_rejected": 0}

    if "created_date" in df.columns:
        tmp = _filter_by_range(df, "created_date", date_from, date_to).dropna(subset=["created_date"]).copy()
        tmp["_p"] = tmp["created_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, _blank(k, p))
            periods[k]["inflow"] = int(len(grp))

    if "closed_date" in df.columns:
        tmp = _filter_by_range(df, "closed_date", date_from, date_to).dropna(subset=["closed_date"]).copy()
        tmp["_p"] = tmp["closed_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        has_state = "state" in tmp.columns
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, _blank(k, p))
            periods[k]["outflow"] = int(len(grp))
            if has_state:
                periods[k]["closed_completed"] = int(grp["state"].isin(["Closed Completed", "Confirmation Completed"]).sum())
                periods[k]["closed_rejected"]  = int(grp["state"].isin(["Closed Rejected"]).sum())

    _fill_period_gaps(periods, freq, group_by, date_from, date_to, _blank)

    result = sorted(periods.values(), key=lambda x: x["period"])
    for r in result:
        r["net"] = r["inflow"] - r["outflow"]

    # Open pipeline snapshot at end of each period.
    # A ticket was in the pipeline at period-end if:
    #   (a) it has a closed_date that is AFTER period-end  (was resolved later), OR
    #   (b) it has NO closed_date AND its current state is not a closed state
    #       (handles tickets in closed states that were never given a closed_date)
    # Tickets created after period-end are excluded.
    # Uses the full dimension-filtered df so tickets created before the date-range
    # filter are still counted if they were open at a given period.
    has_created = "created_date" in df.columns
    has_closed  = "closed_date"  in df.columns
    has_state   = "state"        in df.columns

    for r in result:
        p_start = date.fromisoformat(r["period"])
        p_end   = p_start + timedelta(days=6) if group_by == "week" \
                  else (pd.Timestamp(p_start) + pd.offsets.MonthEnd(0)).date()

        p_end_ts = pd.Timestamp(p_end) + pd.Timedelta(days=1)  # exclusive upper bound (start of next day)

        if not has_created:
            r["open_pipeline"] = 0
            r["pipeline_stages"] = {}
            continue

        # Compare Timestamps directly — avoids None from .dt.date for NaT rows
        created_by_end = df["created_date"].notna() & (df["created_date"] < p_end_ts)

        if has_closed:
            # Closed later → was in pipeline at p_end
            closed_after = df["closed_date"].notna() & (df["closed_date"] >= p_end_ts)
            # No closed_date → use state to decide (exclude known closed states)
            if has_state:
                no_date_active = df["closed_date"].isna() & ~df["state"].isin(EXCLUDED_STATES)
            else:
                no_date_active = df["closed_date"].isna()
            in_pipeline = closed_after | no_date_active
        elif has_state:
            in_pipeline = ~df["state"].isin(EXCLUDED_STATES)
        else:
            in_pipeline = pd.Series(True, index=df.index)

        mask = created_by_end & in_pipeline
        r["open_pipeline"] = int(mask.sum())

        # Stage breakdown of the pipeline snapshot. Tickets that have since
        # reached a closed state (they were open at p_end but resolved later)
        # are grouped under "Resolved Later" — their current state no longer
        # reflects where they sat in the pipeline at the time.
        if has_state:
            stages = df["state"].where(~df["state"].isin(EXCLUDED_STATES), "Resolved Later")
            counts = stages[mask].fillna("Unspecified").value_counts()
            r["pipeline_stages"] = {str(s): int(c) for s, c in counts.items()}
        else:
            r["pipeline_stages"] = {}

    return result


@app.get("/api/sessions/{sid}/inflow-outflow/export")
def inflow_outflow_export(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    group_by: str = Query("week", pattern="^(week|month)$"),
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    """Return an xlsx file with Assigned / Resolved / Resolution Rate rows per period."""
    df = _get_session(sid)
    df = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    periods: dict[str, dict] = {}
    freq = "W" if group_by == "week" else "M"

    if "created_date" in df.columns:
        tmp = _filter_by_range(df, "created_date", date_from, date_to).dropna(subset=["created_date"]).copy()
        tmp["_p"] = tmp["created_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, {"period": k, "label": _period_label(p, group_by), "inflow": 0, "outflow": 0})
            periods[k]["inflow"] = int(len(grp))

    if "closed_date" in df.columns:
        tmp = _filter_by_range(df, "closed_date", date_from, date_to).dropna(subset=["closed_date"]).copy()
        tmp["_p"] = tmp["closed_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, {"period": k, "label": _period_label(p, group_by), "inflow": 0, "outflow": 0})
            periods[k]["outflow"] = int(len(grp))

    # Same zero-fill as the on-screen table, so the export matches what was seen.
    _fill_period_gaps(
        periods, freq, group_by, date_from, date_to,
        lambda k, p: {"period": k, "label": _period_label(p, group_by), "inflow": 0, "outflow": 0},
    )

    sorted_periods = sorted(periods.values(), key=lambda x: x["period"])
    period_labels = [r["label"]   for r in sorted_periods]
    inflows       = [r["inflow"]  for r in sorted_periods]
    outflows      = [r["outflow"] for r in sorted_periods]
    rates         = [
        round(outflows[i] / max(inflows[i], 1) * 100, 1) if (inflows[i] > 0 or outflows[i] > 0) else None
        for i in range(len(sorted_periods))
    ]

    total_in   = sum(inflows)
    total_out  = sum(outflows)
    total_rate = round(total_out / max(total_in, 1) * 100, 1) if (total_in > 0 or total_out > 0) else None

    # Open pipeline snapshot per period (same logic as the main endpoint)
    has_created = "created_date" in df.columns
    has_closed  = "closed_date"  in df.columns
    has_state   = "state"        in df.columns
    pipelines   = []
    for r in sorted_periods:
        p_start = date.fromisoformat(r["period"])
        p_end   = p_start + timedelta(days=6) if group_by == "week" \
                  else (pd.Timestamp(p_start) + pd.offsets.MonthEnd(0)).date()
        if not has_created:
            pipelines.append(0)
            continue
        p_end_ts = pd.Timestamp(p_end) + pd.Timedelta(days=1)
        created_by_end = df["created_date"].notna() & (df["created_date"] < p_end_ts)
        if has_closed:
            closed_after   = df["closed_date"].notna() & (df["closed_date"] >= p_end_ts)
            no_date_active = df["closed_date"].isna() & (~df["state"].isin(EXCLUDED_STATES) if has_state else True)
            in_pipeline    = closed_after | no_date_active
        elif has_state:
            in_pipeline    = ~df["state"].isin(EXCLUDED_STATES)
        else:
            in_pipeline    = pd.Series(True, index=df.index)
        pipelines.append(int((created_by_end & in_pipeline).sum()))

    # Derive display name from active filter
    if assigned_to:
        name = assigned_to
    elif team:
        name = f"Team: {team}"
    elif area:
        name = f"Area: {area}"
    elif sub_category:
        name = sub_category
    else:
        name = "All"

    # Build xlsx in memory
    buf = io.BytesIO()
    wb  = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws  = wb.add_worksheet("Inflow vs Outflow")

    # ── Base formats
    hdr_fmt  = wb.add_format({"bold": True, "bg_color": "#1450f5", "font_color": "#ffffff",
                               "border": 1, "align": "center", "valign": "vcenter"})
    name_fmt = wb.add_format({"bold": True, "font_size": 12, "valign": "vcenter"})
    lbl_fmt  = wb.add_format({"bold": True, "font_color": "#374151", "valign": "vcenter"})
    num_fmt  = wb.add_format({"num_format": "#,##0", "align": "center", "valign": "vcenter"})
    tot_fmt  = wb.add_format({"bold": True, "num_format": "#,##0", "bg_color": "#f0f4ff",
                               "align": "center", "valign": "vcenter"})
    blank_fmt= wb.add_format({"valign": "vcenter"})

    # ── Resolution-rate conditional formats (cell + total column)
    def _rate_fmt(bg, fg):
        return wb.add_format({"bold": True, "num_format": '0.0"%"',
                               "bg_color": bg, "font_color": fg,
                               "align": "center", "valign": "vcenter"})

    rate_fmts = [
        (50,  _rate_fmt("#fee2e2", "#991b1b")),   # < 50  → dark red
        (80,  _rate_fmt("#fecaca", "#dc2626")),   # 50-80 → light red
        (100, _rate_fmt("#fef9c3", "#854d0e")),   # 80-99 → yellow
        (150, _rate_fmt("#dcfce7", "#15803d")),   # 100-150 → green
        (None,_rate_fmt("#bbf7d0", "#14532d")),   # > 150 → dark green
    ]

    def _pick_rate_fmt(v):
        if v is None:
            return blank_fmt
        for threshold, fmt in rate_fmts:
            if threshold is None or v < threshold:
                return fmt
        return rate_fmts[-1][1]

    # ── Column widths
    ws.set_column(0, 0, 26)                           # Name
    ws.set_column(1, 1, 18)                           # Metric
    ws.set_column(2, 2, 10)                           # Total
    ws.set_column(3, 3 + len(period_labels), 14)      # Period columns
    ws.set_row(0, 22)

    # ── Header row (row 0)
    ws.write(0, 0, "Name",   hdr_fmt)
    ws.write(0, 1, "Metric", hdr_fmt)
    ws.write(0, 2, "Total",  hdr_fmt)
    for ci, lbl in enumerate(period_labels):
        ws.write(0, 3 + ci, lbl, hdr_fmt)

    # ── Assigned row (row 1)
    ws.write(1, 0, name,       name_fmt)
    ws.write(1, 1, "Assigned", lbl_fmt)
    ws.write(1, 2, total_in,   tot_fmt)
    for ci, v in enumerate(inflows):
        ws.write(1, 3 + ci, v, num_fmt)

    # ── Resolved row (row 2)
    ws.write(2, 0, "", blank_fmt)
    ws.write(2, 1, "Resolved", lbl_fmt)
    ws.write(2, 2, total_out,  tot_fmt)
    for ci, v in enumerate(outflows):
        ws.write(2, 3 + ci, v, num_fmt)

    # ── Resolution Rate row (row 3) — colour-coded cells
    ws.write(3, 0, "", blank_fmt)
    ws.write(3, 1, "Resolution Rate", lbl_fmt)
    ws.write(3, 2, total_rate if total_rate is not None else "", _pick_rate_fmt(total_rate))
    for ci, v in enumerate(rates):
        ws.write(3, 3 + ci, v if v is not None else "", _pick_rate_fmt(v))

    # ── Open Pipeline row (row 4) — colour-coded by direction
    def _pipe_fmt(val, prev):
        if val is None:
            return blank_fmt
        if prev is not None and val < prev:
            return wb.add_format({"bold": True, "num_format": "#,##0", "align": "center",
                                  "valign": "vcenter", "bg_color": "#dcfce7", "font_color": "#15803d"})
        if prev is not None and val > prev:
            return wb.add_format({"bold": True, "num_format": "#,##0", "align": "center",
                                  "valign": "vcenter", "bg_color": "#fee2e2", "font_color": "#991b1b"})
        return wb.add_format({"bold": True, "num_format": "#,##0", "align": "center",
                              "valign": "vcenter", "bg_color": "#fef9c3", "font_color": "#854d0e"})

    pipe_lbl_fmt = wb.add_format({"bold": True, "font_color": "#b45309", "valign": "vcenter",
                                   "top": 2, "top_color": "#e5e8ef"})
    pipe_tot_fmt = wb.add_format({"bold": True, "num_format": "#,##0", "align": "center",
                                  "valign": "vcenter", "bg_color": "#fffbeb", "font_color": "#b45309",
                                  "top": 2, "top_color": "#e5e8ef", "italic": True})
    ws.write(4, 0, "",              wb.add_format({"top": 2, "top_color": "#e5e8ef"}))
    ws.write(4, 1, "Open Pipeline", pipe_lbl_fmt)
    ws.write(4, 2, pipelines[-1] if pipelines else "", pipe_tot_fmt)
    for ci, val in enumerate(pipelines):
        prev = pipelines[ci - 1] if ci > 0 else None
        ws.write(4, 3 + ci, val, _pipe_fmt(val, prev))

    wb.close()
    buf.seek(0)

    safe_name = name.replace(" ", "_").replace(":", "").lower()
    filename  = f"inflow_outflow_{safe_name}.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/sessions/{sid}/inflow-outflow/projections")
def inflow_outflow_projections(
    sid: str,
    group_by: str = Query("week", pattern="^(week|month)$"),
    forecast_periods: int = Query(12, ge=1, le=52),
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    """Generate inflow-outflow projections for upcoming periods by service."""
    df = _get_session(sid)
    df = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    freq = "W" if group_by == "week" else "M"
    periods: dict[str, dict] = {}

    # Collect historical data
    if "created_date" in df.columns:
        tmp = df.dropna(subset=["created_date"]).copy()
        tmp["_p"] = tmp["created_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, {"period": k, "label": _period_label(p, group_by), "inflow": 0, "outflow": 0, "services": {}})
            periods[k]["inflow"] = int(len(grp))
            if "sub_category" in grp.columns:
                for sc in grp["sub_category"].dropna().unique():
                    sc_count = int((grp["sub_category"] == sc).sum())
                    if sc == "Demand Engagement Activations":
                        sc_list = list(DEMAND_ENGAGEMENT_SUBS)
                    else:
                        sc_list = [sc]
                    for cat in sc_list:
                        periods[k]["services"].setdefault(cat, {"inflow": 0, "outflow": 0})
                        periods[k]["services"][cat]["inflow"] += sc_count // len(sc_list)

    if "closed_date" in df.columns:
        tmp = df.dropna(subset=["closed_date"]).copy()
        tmp["_p"] = tmp["closed_date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in tmp.groupby("_p"):
            k = str(p)
            periods.setdefault(k, {"period": k, "label": _period_label(p, group_by), "inflow": 0, "outflow": 0, "services": {}})
            periods[k]["outflow"] = int(len(grp))
            if "sub_category" in grp.columns:
                for sc in grp["sub_category"].dropna().unique():
                    sc_count = int((grp["sub_category"] == sc).sum())
                    if sc == "Demand Engagement Activations":
                        sc_list = list(DEMAND_ENGAGEMENT_SUBS)
                    else:
                        sc_list = [sc]
                    for cat in sc_list:
                        periods[k]["services"].setdefault(cat, {"inflow": 0, "outflow": 0})
                        periods[k]["services"][cat]["outflow"] += sc_count // len(sc_list)

    sorted_periods = sorted(periods.values(), key=lambda x: x["period"])

    # Add Demand Engagement Activations aggregate to historical periods
    for period in sorted_periods:
        if all(s in period.get("services", {}) for s in DEMAND_ENGAGEMENT_SUBS):
            period["services"]["Demand Engagement Activations"] = {
                "inflow": sum(period["services"][s].get("inflow", 0) for s in DEMAND_ENGAGEMENT_SUBS),
                "outflow": sum(period["services"][s].get("outflow", 0) for s in DEMAND_ENGAGEMENT_SUBS),
            }

    # Calculate trends and project forward using numpy polyfit
    def _project_trend(values, forecast_count):
        if len(values) < 2:
            return [values[-1] if values else 0] * forecast_count
        try:
            x = np.arange(len(values), dtype=float)
            y = np.array(values, dtype=float)
            coeffs = np.polyfit(x, y, 1)
            future_x = np.arange(len(values), len(values) + forecast_count, dtype=float)
            predictions = np.polyval(coeffs, future_x)
            return [max(0, int(p)) for p in predictions]
        except Exception:
            avg_val = int(np.mean(values)) if len(values) > 0 else 0
            return [avg_val] * forecast_count

    # Build results with history + projections
    result = {
        "historical": sorted_periods,
        "projections": [],
        "by_service": {},
    }

    # Get all services
    all_services = set()
    for period in sorted_periods:
        all_services.update(period.get("services", {}).keys())

    # Project by service
    for service in sorted(all_services):
        inflows = [p["services"].get(service, {}).get("inflow", 0) for p in sorted_periods]
        outflows = [p["services"].get(service, {}).get("outflow", 0) for p in sorted_periods]

        inflow_proj = _project_trend(inflows, forecast_periods)
        outflow_proj = _project_trend(outflows, forecast_periods)

        result["by_service"][service] = {
            "historical_inflow": inflows,
            "historical_outflow": outflows,
            "projected_inflow": inflow_proj,
            "projected_outflow": outflow_proj,
        }

    # Add aggregate for Demand Engagement Activations
    if all(s in result["by_service"] for s in DEMAND_ENGAGEMENT_SUBS):
        dea_inflow_proj = [
            sum(result["by_service"][s]["projected_inflow"][i] for s in DEMAND_ENGAGEMENT_SUBS)
            for i in range(forecast_periods)
        ]
        dea_outflow_proj = [
            sum(result["by_service"][s]["projected_outflow"][i] for s in DEMAND_ENGAGEMENT_SUBS)
            for i in range(forecast_periods)
        ]
        dea_hist_inflow = [sum(p["services"].get(s, {}).get("inflow", 0) for s in DEMAND_ENGAGEMENT_SUBS) for p in sorted_periods]
        dea_hist_outflow = [sum(p["services"].get(s, {}).get("outflow", 0) for s in DEMAND_ENGAGEMENT_SUBS) for p in sorted_periods]
        result["by_service"]["Demand Engagement Activations"] = {
            "historical_inflow": dea_hist_inflow,
            "historical_outflow": dea_hist_outflow,
            "projected_inflow": dea_inflow_proj,
            "projected_outflow": dea_outflow_proj,
        }

    # Project overall
    inflows = [p["inflow"] for p in sorted_periods]
    outflows = [p["outflow"] for p in sorted_periods]
    inflow_proj = _project_trend(inflows, forecast_periods)
    outflow_proj = _project_trend(outflows, forecast_periods)

    # Generate projection periods with service breakdown
    last_period = date.fromisoformat(sorted_periods[-1]["period"]) if sorted_periods else date.today()
    for i in range(forecast_periods):
        if group_by == "week":
            proj_date = last_period + timedelta(weeks=i+1)
        else:
            if (last_period.month + i + 1) > 12:
                year_offset = (last_period.month + i) // 12
                month = (last_period.month + i) % 12 or 12
                proj_date = last_period.replace(year=last_period.year + year_offset, month=month, day=1)
            else:
                proj_date = last_period.replace(month=last_period.month + i + 1, day=1)

        # Build service breakdown for projected period
        services_proj = {}
        for service in sorted(all_services):
            inflow_val = result["by_service"][service]["projected_inflow"][i]
            outflow_val = result["by_service"][service]["projected_outflow"][i]
            services_proj[service] = {"inflow": inflow_val, "outflow": outflow_val}

        # Add Demand Engagement Activations aggregate if all sub-services exist
        if all(s in services_proj for s in DEMAND_ENGAGEMENT_SUBS):
            services_proj["Demand Engagement Activations"] = {
                "inflow": sum(services_proj[s]["inflow"] for s in DEMAND_ENGAGEMENT_SUBS),
                "outflow": sum(services_proj[s]["outflow"] for s in DEMAND_ENGAGEMENT_SUBS),
            }

        result["projections"].append({
            "period": str(proj_date),
            "label": _period_label(proj_date, group_by),
            "inflow": inflow_proj[i],
            "outflow": outflow_proj[i],
            "net": inflow_proj[i] - outflow_proj[i],
            "is_projected": True,
            "services": services_proj,
        })

    return result


# ── SLA performance ────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/sla-performance")
def sla_performance(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    assigned_to:  Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    CLOSED_STATES = {"Closed Completed", "Confirmation Completed"}
    result = []
    for sc in sorted(tmp["sub_category"].dropna().unique()):
        sc_df = tmp[tmp["sub_category"] == sc]
        closed = sc_df[sc_df["state"].isin(CLOSED_STATES)].dropna(subset=["closed_date", "sla_due_date"])
        on_time = int((closed["closed_date"] <= closed["sla_due_date"]).sum())
        late    = int((closed["closed_date"] >  closed["sla_due_date"]).sum())
        active  = sc_df[sc_df["is_active"]]
        on_track  = int((active["days_to_sla"].dropna() >= 0).sum())
        breached  = int((active["days_to_sla"].dropna() <  0).sum())
        result.append({
            "sub_category":    sc,
            "closed_on_time":  on_time,
            "closed_late":     late,
            "active_on_track": on_track,
            "active_breached": breached,
            "total_closed":    on_time + late,
        })
    return sorted(result, key=lambda x: x["total_closed"], reverse=True)

@app.get("/api/sessions/{sid}/sla-tickets")
def sla_tickets(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    assigned_to:  Optional[str] = None,
    sub_category: Optional[str] = None,
    status:       Optional[str] = Query(None, pattern="^(on_time|late|breached|open)$"),
    limit:        int = 500,
):
    """Ticket-level detail behind the SLA compliance figures.

    Same filters as /sla-performance, so the rows here add up to the numbers on
    the KPI cards. Resolution is reported in WORKING days, since the SLA target
    is itself a working-day count — comparing the two in calendar days would
    make every ticket look late.
    """
    df = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    CLOSED_STATES = {"Closed Completed", "Confirmation Completed"}
    has = lambda c: c in tmp.columns

    def _working_days(a, b):
        """Working days from a to b inclusive of the start day, matching
        add_working_days() where the creation day counts as Day 1."""
        if pd.isna(a) or pd.isna(b):
            return None
        n = int(np.busday_count(np.datetime64(a.date(), "D"),
                                np.datetime64(b.date(), "D"),
                                holidays=_HOLIDAY_DATES))
        return max(n + 1, 0)

    rows = []
    for _, r in tmp.iterrows():
        created = r.get("created_date")
        closed  = r.get("closed_date")
        due     = r.get("sla_due_date")
        state   = r.get("state")
        is_closed = bool(has("state") and pd.notna(state) and str(state) in CLOSED_STATES) and pd.notna(closed)

        if is_closed and pd.notna(due):
            row_status = "on_time" if closed <= due else "late"
        elif not is_closed:
            d2s = r.get("days_to_sla")
            row_status = "breached" if pd.notna(d2s) and d2s < 0 else "open"
        else:
            row_status = "open"           # closed but no SLA rule for its service

        taken = _working_days(created, closed) if is_closed else None
        target = _working_days(created, due) if pd.notna(due) else None

        rows.append({
            "ticket":       str(r.get("ticket_number") or "") or None,
            "description":  str(r.get("short_description") or "") or None,
            "sub_category": str(r.get("sub_category") or "") or None,
            "assigned_to":  str(r.get("assigned_to") or "") or None,
            "created_date": created.date().isoformat() if pd.notna(created) else None,
            "sla_due_date": due.date().isoformat()     if pd.notna(due)     else None,
            "closed_date":  closed.date().isoformat()  if is_closed         else None,
            "sla_target_days":    target,
            "working_days_taken": taken,
            # Positive = over the SLA allowance, negative = delivered early.
            "variance_days": (taken - target) if (taken is not None and target is not None) else None,
            "state":  str(state) if pd.notna(state) else None,
            "status": row_status,
        })

    # Counted before the status filter is applied, so the UI's tab counts stay
    # a breakdown of the whole set rather than collapsing to the active tab.
    counts = {k: sum(1 for r in rows if r["status"] == k)
              for k in ("on_time", "late", "breached", "open")}
    total = len(rows)

    if status:
        rows = [r for r in rows if r["status"] == status]

    # Worst breaches first, then the rest by most recently created.
    rows.sort(key=lambda r: (
        -(r["variance_days"] if r["variance_days"] is not None else -10**6),
        r["created_date"] or "",
    ))
    return {"total": total, "counts": counts,
            "truncated": len(rows) > limit, "rows": rows[:limit]}


# ── Resolution time ────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/resolution-time")
def resolution_time(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    assigned_to:  Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    CLOSED_STATES = {"Closed Completed", "Confirmation Completed"}
    tmp = df[df["state"].isin(CLOSED_STATES)].copy()
    tmp = _filter_by_range(tmp, "closed_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)
    tmp = tmp.dropna(subset=["created_date", "closed_date"])
    tmp["resolution_days"] = (tmp["closed_date"] - tmp["created_date"]).dt.days.clip(lower=0)

    def _agg(grp_col, key):
        if grp_col not in tmp.columns or tmp.empty:
            return []
        agg = (
            tmp.groupby(grp_col)["resolution_days"]
            .agg(avg="mean", median="median", count="count")
            .reset_index()
            .sort_values("count", ascending=False)
        )
        return [
            {key: r[grp_col], "avg_days": round(float(r["avg"]), 1),
             "median_days": round(float(r["median"]), 1), "count": int(r["count"])}
            for _, r in agg.iterrows()
        ]

    return {
        "by_sub_category": _agg("sub_category", "sub_category"),
        "by_assignee":     _agg("assigned_to",  "assigned_to"),
        "by_team":         _agg("team",          "team"),
    }

# ── Priority tracker ───────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/priority")
def priority_tracker(
    sid: str,
    state:        Optional[str] = None,
    limit: int = Query(500, le=2000), scope: Scope = Depends()):
    df = _scoped(sid, scope)
    active = df[df["is_active"]].copy()


    if state:
        active = active[active.get("state",        pd.Series(dtype=str)) == state]


    active = active.sort_values("priority_score", ascending=False).head(limit)

    display_cols = [
        "ticket_number", "short_description", "assigned_to", "team", "state",
        "sub_category", "area", "ticket_creator",
        "created_date", "preferred_live_date", "sla_due_date", "due_date",
        "days_to_sla", "days_to_pld", "ticket_age",
        "priority_score", "priority_label", "tags",
    ]
    cols = [c for c in display_cols if c in active.columns]
    return df_to_records(active[cols])

# ── Export ─────────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/export")
def export_data(
    sid: str,
    format: str = Query("csv", pattern="^(csv|excel)$"),
    assigned_to:  Optional[str] = None,
    sub_category: Optional[str] = None,
    state:        Optional[str] = None,
    team:         Optional[str] = None,
    include_inactive: bool = False,
):
    df = _get_session(sid)
    out = df.copy() if include_inactive else df[df["is_active"]].copy()

    if assigned_to:
        out = out[out.get("assigned_to",  pd.Series(dtype=str)) == assigned_to]
    if sub_category:
        out = out[out.get("sub_category", pd.Series(dtype=str)) == sub_category]
    if state:
        out = out[out.get("state",        pd.Series(dtype=str)) == state]
    if team:
        out = out[out.get("team",         pd.Series(dtype=str)) == team]

    out = out.drop(columns=[c for c in ["is_active"] if c in out.columns])

    if format == "csv":
        buf = io.StringIO()
        out.to_csv(buf, index=False)
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=tickets_export.csv"},
        )
    else:
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="xlsxwriter") as writer:
            out.to_excel(writer, index=False, sheet_name="Tickets")
        buf.seek(0)
        return StreamingResponse(
            iter([buf.read()]),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=tickets_export.xlsx"},
        )

# ── Team performance matrix ────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/team-performance")
def team_performance(
    sid: str,
    date_from: Optional[str] = None,
    date_to:   Optional[str] = None, scope: Scope = Depends()):
    df = _scoped(sid, scope)
    CLOSED_STATES = {"Closed Completed", "Confirmation Completed"}
    if "assigned_to" not in df.columns:
        return []

    result = []
    for person in sorted(df["assigned_to"].dropna().unique()):
        pdf   = df[df["assigned_to"] == person]
        active = pdf[pdf["is_active"]]
        closed = pdf[pdf["state"].isin(CLOSED_STATES)]
        closed_period = _filter_by_range(closed, "closed_date", date_from, date_to)

        # SLA compliance (all time for the rate; period for closed-count)
        with_sla = closed.dropna(subset=["closed_date", "sla_due_date"])
        on_time  = int((with_sla["closed_date"] <= with_sla["sla_due_date"]).sum())
        total_cls = len(with_sla)
        sla_pct  = round(on_time / total_cls * 100, 1) if total_cls > 0 else None

        # Avg resolution (calendar days created→closed)
        res = closed.dropna(subset=["created_date", "closed_date"]).copy()
        avg_res = None
        if len(res):
            res["rd"] = (res["closed_date"] - res["created_date"]).dt.days.clip(lower=0)
            avg_res = round(float(res["rd"].mean()), 1)

        overdue  = int((active["days_to_sla"].dropna() < 0).sum())
        critical = int(active["priority_label"].isin({"Overdue", "Critical"}).sum())

        result.append({
            "assigned_to":         person,
            "active":              int(len(active)),
            "overdue":             overdue,
            "critical":            critical,
            "closed_total":        int(len(closed)),
            "closed_in_period":    int(len(closed_period)),
            "sla_compliance_pct":  sla_pct,
            "avg_resolution_days": avg_res,
        })

    return sorted(result, key=lambda x: (-(x["overdue"] or 0), -(x["active"] or 0)))


# ── Backlog age distribution ────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/backlog-age")
def backlog_age(sid: str, scope: Scope = Depends()):
    df = _scoped(sid, scope)
    active = df[df["is_active"]].copy()
    active["ticket_age"] = pd.to_numeric(active.get("ticket_age", pd.Series()), errors="coerce")

    BUCKETS = [
        ("0–7 days",   0,   7,  "#d2f5ff"),
        ("8–30 days",  8,  30,  "#ffe141"),
        ("31–90 days", 31, 90,  "#ffcdd7"),
        ("91+ days",   91, None, "#c0305a"),
    ]
    result = []
    for label, lo, hi, color in BUCKETS:
        if hi is None:
            count = int((active["ticket_age"] >= lo).sum())
        else:
            count = int(((active["ticket_age"] >= lo) & (active["ticket_age"] <= hi)).sum())
        result.append({"label": label, "count": count, "color": color})
    return result


# ── Bandwidth config ──────────────────────────────────────────────────────────

def _effective_cap() -> dict:
    """Return CAPACITY_SETTINGS resolved to the active preset (if not annual)."""
    mode = CAPACITY_SETTINGS.get("mode", "annual")
    if mode == "annual":
        return CAPACITY_SETTINGS
    preset = CAPACITY_SETTINGS.get("presets", {}).get(mode)
    if not preset:
        return CAPACITY_SETTINGS
    return {
        **CAPACITY_SETTINGS,
        "default_working_days": preset.get("default_working_days") or CAPACITY_SETTINGS.get("default_working_days", 250),
        "default_holidays":     preset.get("default_holidays")     or CAPACITY_SETTINGS.get("default_holidays", 24),
    }


@app.get("/api/capacity-settings")
def get_capacity_settings():
    return CAPACITY_SETTINGS

@app.put("/api/capacity-settings")
def update_capacity_settings(settings: dict):
    CAPACITY_SETTINGS.clear()
    CAPACITY_SETTINGS.update(settings)
    _save_setting("capacity_settings", dict(CAPACITY_SETTINGS))
    return CAPACITY_SETTINGS


@app.get("/api/bandwidth-rates")
def get_bandwidth_rates():
    return BANDWIDTH_RATES

@app.put("/api/bandwidth-rates")
def update_bandwidth_rates(rates: dict[str, float]):
    BANDWIDTH_RATES.clear()
    BANDWIDTH_RATES.update(rates)
    _save_setting("bandwidth_rates", dict(BANDWIDTH_RATES))
    return {"message": "Bandwidth rates updated", "rates": BANDWIDTH_RATES}


# ── Bandwidth tracker ──────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/bandwidth")
def bandwidth_tracker(sid: str, scope: Scope = Depends()):
    df = _scoped(sid, scope)
    if "assigned_to" not in df.columns:
        return {"members": [], "rates": BANDWIDTH_RATES, "weekly_capacity": BANDWIDTH_WEEKLY_CAPACITY}

    active = df[df["is_active"]].copy()
    hours_per_ticket = {sc: BANDWIDTH_HOURS_PER_DAY / rate for sc, rate in BANDWIDTH_RATES.items()}

    members = []
    for person in sorted(active["assigned_to"].dropna().unique()):
        pdf = active[active["assigned_to"] == person]

        breakdown: dict[str, int] = {}
        committed = 0.0
        for sc, hpt in hours_per_ticket.items():
            cnt = int((pdf["sub_category"] == sc).sum())
            if cnt:
                breakdown[sc] = cnt
                committed += cnt * hpt

        tracked_count   = sum(breakdown.values())
        untracked_count = int(len(pdf)) - tracked_count
        load_pct        = round(committed / BANDWIDTH_WEEKLY_CAPACITY * 100, 1)
        available_h     = max(0.0, round(BANDWIDTH_WEEKLY_CAPACITY - committed, 1))

        capacity_by_type = {sc: round(available_h / hpt, 1) for sc, hpt in hours_per_ticket.items()}

        avg_hpt          = (committed / tracked_count) if tracked_count else BANDWIDTH_HOURS_PER_DAY
        additional_total = round(available_h / avg_hpt, 1) if avg_hpt else 0.0

        if load_pct < 60:
            status = "Available"
        elif load_pct <= 85:
            status = "Busy"
        else:
            status = "Overloaded"

        members.append({
            "assigned_to":       person,
            "active_tickets":    int(len(pdf)),
            "tracked_tickets":   tracked_count,
            "untracked_tickets": untracked_count,
            "ticket_breakdown":  breakdown,
            "committed_hours":   round(committed, 1),
            "available_hours":   available_h,
            "load_pct":          load_pct,
            "additional_total":  additional_total,
            "capacity_by_type":  capacity_by_type,
            "status":            status,
        })

    members.sort(key=lambda x: x["load_pct"], reverse=True)

    return {
        "members":          members,
        "rates":            BANDWIDTH_RATES,
        "hours_per_ticket": {sc: round(h, 2) for sc, h in hours_per_ticket.items()},
        "weekly_capacity":  BANDWIDTH_WEEKLY_CAPACITY,
    }


# ── Utility Rate ───────────────────────────────────────────────────────────────

# Sub-services that are merged into "Demand Engagement Activations" on the UI
DEMAND_ENGAGEMENT_SUBS = {
    "Demand Creation – Global",
    "Email – Local",
    "Retention – Activations",
}

# BAU services displayed on the Utility Rate page (DEA is the merged view)
BAU_SERVICES_DISPLAY = [
    "Website Content Management",
    "Demand Engagement Activations",
    "Content Production – Graphic Design",
]

# Display-name rename applied to Area values on the Feedback tab (sheet/ticket
# data says "EU", the org calls it "EUR")
AREA_RENAME = {"EU": "EUR"}


@app.get("/api/sessions/{sid}/utility-rate")
def utility_rate(
    sid: str,
    service:     Optional[str] = None,   # one of BAU_SERVICES_DISPLAY or ""
    mode:        str = "all",            # "all" | "closed"
    scope: Scope = Depends(),
):
    # The body below was written against loose parameters. Bound from the
    # shared contract rather than rewritten, so the only thing that changed is
    # that area, frontline and service now reach it too.
    date_from, date_to = scope.date_from or None, scope.date_to or None
    assigned_to = scope.assigned_to or None
    df = _apply_dim_filters(_get_session(sid), team=scope.team, area=scope.area,
                            sub_category=scope.sub_category)

    filter_options: dict = {
        "assignees": sorted(df["assigned_to"].dropna().unique().tolist()) if "assigned_to" in df.columns else [],
    }

    CLOSED_STATES = {"Closed Completed", "Confirmation Completed"}
    date_col = "closed_date" if mode == "closed" else "created_date"

    filtered = _filter_by_range(df, date_col, date_from, date_to)
    if mode == "closed" and "state" in filtered.columns:
        filtered = filtered[filtered["state"].isin(CLOSED_STATES)]
    filtered = _apply_dim_filters(filtered, assigned_to=assigned_to)

    # Apply service filter — "Demand Engagement Activations" maps to its 3 sub-services
    if service and "sub_category" in filtered.columns:
        if service == "Demand Engagement Activations":
            filtered = filtered[filtered["sub_category"].isin(DEMAND_ENGAGEMENT_SUBS)]
        else:
            filtered = filtered[filtered["sub_category"] == service]

    # hours_per_ticket for the 5 raw sub-categories (DEA merged rate stored separately)
    raw_hpt = {sc: BANDWIDTH_HOURS_PER_DAY / rate for sc, rate in BANDWIDTH_RATES.items()
               if sc != "Demand Engagement Activations"}
    dea_hpt = BANDWIDTH_HOURS_PER_DAY / BANDWIDTH_RATES.get("Demand Engagement Activations", 0.63)

    # ── Span calculation ──────────────────────────────────────────────────────
    if date_from and date_to:
        try:
            span_days = (pd.Timestamp(date_to) - pd.Timestamp(date_from)).days + 1
        except Exception:
            span_days = 7
    elif date_col in filtered.columns and len(filtered) > 0:
        cd = filtered[date_col].dropna()
        span_days = max(int((cd.max() - cd.min()).days) + 1, 1) if len(cd) > 1 else 7
    else:
        span_days = 7
    span_weeks = max(span_days / 7.0, 1.0)

    def _sub_hours(sub_cat_series) -> float:
        """Estimate committed hours for a Series of sub_category values."""
        total = 0.0
        for sc, hpt in raw_hpt.items():
            total += int((sub_cat_series == sc).sum()) * hpt
        return total

    # ── By service (BAU display view — DEA merged) ────────────────────────────
    by_service = []
    if "sub_category" in filtered.columns:
        for svc in BAU_SERVICES_DISPLAY:
            if svc == "Demand Engagement Activations":
                mask = filtered["sub_category"].isin(DEMAND_ENGAGEMENT_SUBS)
                cnt  = int(mask.sum())
                hrs  = round(cnt * dea_hpt, 1)
                hpt_val = round(dea_hpt, 2)
            else:
                cnt  = int((filtered["sub_category"] == svc).sum())
                hpt_val = round(raw_hpt.get(svc, 0), 2)
                hrs  = round(cnt * hpt_val, 1)
            by_service.append({
                "service":          svc,
                "tickets":          cnt,
                "hours_per_ticket": hpt_val,
                "committed_hours":  hrs,
            })

    # ── By assignee ───────────────────────────────────────────────────────────
    by_assignee: list[dict] = []
    if "assigned_to" in filtered.columns:
        people_in_data = sorted(filtered["assigned_to"].dropna().unique())
        for person in people_in_data:
            pdf = filtered[filtered["assigned_to"] == person]

            # Breakdown by raw sub-category for ticket detail
            breakdown: dict[str, int] = {}
            committed = 0.0
            if "sub_category" in pdf.columns:
                for sc, hpt in raw_hpt.items():
                    cnt = int((pdf["sub_category"] == sc).sum())
                    if cnt:
                        breakdown[sc] = cnt
                        committed += cnt * hpt
                # Merge DEA sub-categories into a single "Demand Engagement Activations" key
                # so the capacity planning table can match against BAU_SERVICES_DISPLAY
                dea_cnt = sum(breakdown.pop(sc, 0) for sc in DEMAND_ENGAGEMENT_SUBS)
                if dea_cnt:
                    breakdown["Demand Engagement Activations"] = dea_cnt

            # Capacity: productivity_days = (working_days - holidays) × 0.75
            _cap = _effective_cap()
            pcfg = _cap.get("people", {}).get(person, {})
            working_days = pcfg.get("working_days") or _cap.get("default_working_days", 250)
            holidays     = pcfg.get("holidays")     or _cap.get("default_holidays", 24)
            availability   = working_days - holidays
            productivity_days = availability * 0.75
            # Prorate to the selected period
            prod_days_period = productivity_days * (span_days / 365.0)
            individual_cap   = round(prod_days_period * BANDWIDTH_HOURS_PER_DAY, 1)
            individual_cap   = max(individual_cap, 1.0)

            util_pct = round(committed / individual_cap * 100, 1) if individual_cap > 0 else 0.0

            avg_days_to_close = None
            min_days_to_close = None
            max_days_to_close = None
            if mode == "closed" and "created_date" in pdf.columns and "closed_date" in pdf.columns:
                res = pdf.dropna(subset=["created_date", "closed_date"]).copy()
                if len(res):
                    res["_dtc"] = (res["closed_date"] - res["created_date"]).dt.days.clip(lower=0)
                    valid = res["_dtc"].dropna()
                    if len(valid):
                        avg_days_to_close = round(float(valid.mean()), 1)
                        min_days_to_close = int(valid.min())
                        max_days_to_close = int(valid.max())

            by_assignee.append({
                "assigned_to":         person,
                "total_tickets":       int(len(pdf)),
                "tracked_tickets":     sum(breakdown.values()),
                "breakdown":           breakdown,
                "committed_hours":     round(committed, 1),
                "capacity_hours":      individual_cap,
                "utility_pct":         util_pct,
                "status":              "Overloaded" if util_pct >= 85 else "Busy" if util_pct >= 60 else "Available",
                "productivity_days":   round(prod_days_period, 1),
                "avg_days_to_close":   avg_days_to_close,
                "min_days_to_close":   min_days_to_close,
                "max_days_to_close":   max_days_to_close,
            })
        by_assignee.sort(key=lambda x: x["utility_pct"], reverse=True)

    team_size = len(by_assignee)
    total_committed_h = round(sum(r["committed_hours"] for r in by_assignee), 1)
    total_capacity_h  = round(sum(r["capacity_hours"]  for r in by_assignee), 1)
    team_util_pct     = round(total_committed_h / total_capacity_h * 100, 1) if total_capacity_h > 0 else 0.0

    for sr in by_service:
        sr["team_util_pct"] = round(sr["committed_hours"] / total_capacity_h * 100, 1) if total_capacity_h > 0 else 0.0

    overall_avg_days_to_close = None
    if mode == "closed" and "created_date" in filtered.columns and "closed_date" in filtered.columns:
        res = filtered.dropna(subset=["created_date", "closed_date"]).copy()
        if len(res):
            res["_dtc"] = (res["closed_date"] - res["created_date"]).dt.days.clip(lower=0)
            valid = res["_dtc"].dropna()
            if len(valid):
                overall_avg_days_to_close = round(float(valid.mean()), 1)

    # ── Weekly trend ──────────────────────────────────────────────────────────
    weekly_trend: list[dict] = []
    if date_col in filtered.columns and "sub_category" in filtered.columns and len(filtered) > 0:
        tracked = filtered[filtered["sub_category"].isin(raw_hpt)].copy()
        if len(tracked) > 0:
            tracked["_week"]  = tracked[date_col].dt.to_period("W").apply(lambda p: p.start_time.date())
            tracked["_hours"] = tracked["sub_category"].map(raw_hpt)
            weekly_per_svc = tracked.groupby(["_week", "sub_category"])["_hours"].sum().reset_index()
            weekly_h = tracked.groupby("_week")["_hours"].sum()
            weekly_cap = team_size * BANDWIDTH_WEEKLY_CAPACITY if team_size > 0 else BANDWIDTH_WEEKLY_CAPACITY
            svc_weekly: dict = {}
            for _, row in weekly_per_svc.iterrows():
                wk = str(row["_week"])
                svc_weekly.setdefault(wk, {})
                svc_weekly[wk][row["sub_category"]] = round(float(row["_hours"]), 1)

            weekly_dtc: dict = {}
            if mode == "closed" and "created_date" in tracked.columns and "closed_date" in tracked.columns:
                dtc_df = tracked.dropna(subset=["created_date", "closed_date"]).copy()
                if len(dtc_df):
                    dtc_df["_dtc"] = (dtc_df["closed_date"] - dtc_df["created_date"]).dt.days.clip(lower=0)
                    wk_dtc = dtc_df.groupby("_week")["_dtc"].mean()
                    weekly_dtc = {str(w): round(float(v), 1) for w, v in wk_dtc.items()}

            weekly_trend = [
                {
                    "week":              str(w),
                    "label":             _week_label(w),
                    "committed_hours":   round(float(h), 1),
                    "capacity_hours":    round(weekly_cap, 1),
                    "utility_pct":       round(float(h) / weekly_cap * 100, 1) if weekly_cap > 0 else 0.0,
                    "by_service":        svc_weekly.get(str(w), {}),
                    "avg_days_to_close": weekly_dtc.get(str(w)),
                }
                for w, h in weekly_h.sort_index().items()
            ]

    # ── By ticket ─────────────────────────────────────────────────────────────
    by_ticket: list[dict] = []
    if "sub_category" in filtered.columns:
        tracked_df = filtered[filtered["sub_category"].isin(raw_hpt)].copy()
        if len(tracked_df) > 0:
            tracked_df["_est_h"] = tracked_df["sub_category"].map(raw_hpt)
            for col in ["ticket_number", "short_description", "assigned_to", "state"]:
                if col not in tracked_df.columns:
                    tracked_df[col] = ""
            sort_col = "closed_date" if (mode == "closed" and "closed_date" in tracked_df.columns) else "created_date"
            tracked_df = tracked_df.sort_values(sort_col, ascending=False).head(500)
            has_dtc = mode == "closed" and "created_date" in tracked_df.columns and "closed_date" in tracked_df.columns
            rows_out = []
            for r in tracked_df.to_dict("records"):
                dtc = None
                if has_dtc:
                    cd  = r.get("created_date")
                    cld = r.get("closed_date")
                    if pd.notna(cd) and pd.notna(cld):
                        try:
                            dtc = max(0, int((pd.Timestamp(cld) - pd.Timestamp(cd)).days))
                        except Exception:
                            pass
                rows_out.append({
                    "ticket_number":     str(r.get("ticket_number", "")).strip(),
                    "short_description": str(r.get("short_description", ""))[:80].strip(),
                    "sub_category":      str(r.get("sub_category", "")),
                    "assigned_to":       str(r.get("assigned_to", "")).strip(),
                    "created_date":      str(r.get("created_date", ""))[:10],
                    "closed_date":       str(r.get("closed_date", ""))[:10] if has_dtc else None,
                    "state":             str(r.get("state", "")).strip(),
                    "estimated_hours":   round(float(r.get("_est_h", 0)), 2),
                    "days_to_close":     dtc,
                })
            by_ticket = rows_out

    return {
        "mode":                      mode,
        "span_days":                 span_days,
        "span_weeks":                round(span_weeks, 1),
        "team_size":                 team_size,
        "total_capacity_h":          total_capacity_h,
        "total_committed_h":         total_committed_h,
        "team_util_pct":             team_util_pct,
        "hours_per_ticket":          {sc: round(h, 2) for sc, h in raw_hpt.items()},
        "by_service":                by_service,
        "by_assignee":               by_assignee,
        "weekly_trend":              weekly_trend,
        "by_ticket":                 by_ticket,
        "filter_options":            filter_options,
        "overall_avg_days_to_close": overall_avg_days_to_close,
    }


# ── User ticket activity ───────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/user-activity")
def user_activity(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    if "ticket_creator" not in df.columns or "created_date" not in df.columns:
        return []

    tmp = df.dropna(subset=["ticket_creator", "created_date"]).copy()
    if "area" in tmp.columns:
        tmp["area"] = tmp["area"].map(lambda a: AREA_RENAME.get(a, a) if pd.notna(a) else a)

    # This list answers a question about accounts, not about a window: who has
    # stopped asking for anything, and should their access be reviewed. Someone
    # whose last request was before the range starts is exactly the person it
    # exists to surface, so the date filter is deliberately NOT applied here
    # and recency runs from the newest request in the data.
    #
    # It therefore disagrees with the cards above it when a range is set, and
    # that is the point: the cards describe the window, this describes the
    # roster. The columns are labelled lifetime so the two are not read as the
    # same measure.
    period_end = pd.Timestamp(tmp["created_date"].max()).normalize() if not tmp.empty else pd.NaT

    tmp = _apply_dim_filters(tmp, assigned_to, team, area, sub_category)
    if tmp.empty or pd.isna(period_end):
        return []
    today = period_end.date()

    result = []
    for creator, grp in tmp.groupby("ticket_creator"):
        last_ts = grp["created_date"].max()
        last_d = last_ts.date() if isinstance(last_ts, (pd.Timestamp, datetime)) else last_ts
        days_since = (today - last_d).days

        team = None
        area = None
        if "team" in grp.columns:
            tc = grp["team"].dropna().value_counts()
            if len(tc):
                team = tc.index[0]
        if "area" in grp.columns:
            ac = grp["area"].dropna().value_counts()
            if len(ac):
                area = ac.index[0]

        # Same thresholds as the lifecycle cards now, from the shared config.
        # "Review Access" rather than "Remove Access": the figure is an input
        # to a decision someone makes, not the decision.
        if days_since < ua_config.ACCESS_REVIEW_AT_RISK_DAYS:
            tier = "Active"
        elif days_since <= ua_config.ACCESS_REVIEW_FLAG_DAYS:
            tier = "At Risk"
        else:
            tier = "Review Access"

        service_breakdown: dict[str, int] = {}
        if "sub_category" in grp.columns:
            for sc in BANDWIDTH_RATES.keys():
                cnt = int((grp["sub_category"] == sc).sum())
                if cnt:
                    service_breakdown[sc] = cnt

        result.append({
            "creator": str(creator),
            "team": team,
            "area": area,
            "total_tickets": int(len(grp)),
            "last_ticket_date": last_ts.isoformat() if pd.notna(last_ts) else None,
            "days_since_last": int(days_since),
            "remove_access": days_since > ua_config.ACCESS_REVIEW_FLAG_DAYS,
            "scope": "lifetime",
            "engagement_tier": tier,
            "service_breakdown": service_breakdown,
        })

    return sorted(result, key=lambda x: x["days_since_last"], reverse=True)


# ── User Activity metrics: Reach / Volume / Lifecycle / Growth / Rates ────────

# Services actually offered — the real sub-categories, excluding the
# "Demand Engagement Activations" roll-up, which is an aggregate view of three
# of them rather than a service in its own right. Denominator for Service Adoption.
CANONICAL_SERVICES = [s for s in BANDWIDTH_RATES if s != "Demand Engagement Activations"]

# Short names, because a heat map column or a dropdown has no room for
# "Content Production – Graphic Design".
SERVICE_ABBREV = {
    "Website Content Management":          "WCM",
    "Demand Engagement Activations":       "DEA",
    "Content Production – Graphic Design": "CP",
    "Demand Creation – Global":            "Demand",
    "Email – Local":                       "Email",
    "Retention – Activations":             "Retention",
}

# A frontline counts as a top user of a service when it raises at least as much
# as the frontline at this quantile of everyone still using it. The median would
# make half of them "top", which says nothing; this names the leaders.
TOP_FRONTLINE_QUANTILE = 0.75   # TODO(step 6): guard for small samples

# Lifecycle thresholds, in days since the user's most recent request measured
# from periodEnd. Mutually exclusive and collectively exhaustive over [0, ∞).
# Defined once, in user_activity_config — these are the names the code below
# already used, bound to the single source rather than restated here.
LIFECYCLE_ACTIVE_MAX  = ua_config.LIFECYCLE_ACTIVE_DAYS
LIFECYCLE_REGULAR_MAX = ua_config.LIFECYCLE_DORMANT_DAYS

NEW_USER_WINDOW_DAYS = ua_config.NEW_USER_WINDOW_DAYS

UNASSIGNED = "Unassigned"


def _safe_div(num, den, pct: bool = False, nd: int = 1):
    """None (the UI renders "—") rather than NaN/Infinity when the denominator is 0."""
    if not den:
        return None
    return round(float(num) / float(den) * (100 if pct else 1), nd)


def _service_column(src: pd.DataFrame) -> pd.Series:
    """Each row's service as the business talks about it.

    Demand Creation, Email and Retention are three sub-categories in
    ServiceNow and one offer — Demand Engagement — everywhere else, so the
    utility table counts them as one. The heat map keeps them apart, which is
    why this is a mapping rather than a rename of the data.
    """
    return src["sub_category"].map(
        lambda s: "Demand Engagement Activations" if s in DEMAND_ENGAGEMENT_SUBS else s
    )


# ── The capacity plan ─────────────────────────────────────────────────────────
# The sheet the team keeps by hand, in one place and fed by the ticket data.
#
#   availability = working days − holidays
#   productivity = availability − cadence − training
#   allocated    = the days the work they closed is worth, at that year's rate
#   utility      = allocated / productivity
#
# Everything a person can disagree with is a setting, and every setting is per
# year, because a rate agreed for 2026 says nothing about 2024. Nothing that
# can be calculated is editable, and nothing editable is calculated.
CAPACITY_PLAN_DEFAULT: dict = {
    # Closed means finished either way: a rejected ticket still consumed the
    # time it took to reach the decision.
    "closed_states": ["Closed Completed", "Closed Rejected"],
    # The services as this report lists them, in order, each mapping to the
    # Three ways a ticket reaches a service, tried in that order:
    #   subs    — its ServiceNow sub-category, the usual route
    #   teams   — its Team, for the work ServiceNow files by frontline rather
    #             than by service: PWR and KDB are two teams, one column
    #   catch   — whatever matched nothing, so the row still adds up
    "services": [
        {"name": "Website Content Management", "short": "WCM",
         "subs": ["Website Content Management"]},
        {"name": "Demand Engagement Activations", "short": "DEA",
         "subs": ["Demand Creation – Global", "Email – Local", "Retention – Activations"]},
        {"name": "Content Production – Graphic Design", "short": "CP-GD",
         "subs": ["Content Production – Graphic Design"]},
        {"name": "Project Management", "short": "PM", "subs": []},
        {"name": "Local SEO", "short": "Local SEO", "subs": []},
        {"name": "PWR / KDB", "short": "PWR/KDB", "subs": [], "teams": ["PWR", "KDB"]},
        {"name": "Adhoc / Others", "short": "Adhoc", "subs": [], "catch": True},
    ],
    # Per service, the hours one ticket is taken to have cost. The goal is the
    # target; the year figure is what that year is costed at.
    "goal_hours": {"WCM": 4.5, "DEA": 10.0, "CP-GD": 7.0, "PWR/KDB": 40.0},
    "years": {
        "2024": {"cadence_pct": 20, "training_pct": 5,
                 "hours": {"WCM": 5.0, "DEA": 20.0, "CP-GD": 8.0}},
        "2025": {"cadence_pct": 20, "training_pct": 5,
                 "hours": {"WCM": 5.0, "DEA": 20.0, "CP-GD": 8.0, "PWR/KDB": 5.0}},
        "2026": {"cadence_pct": 20, "training_pct": 5,
                 "hours": {"WCM": 4.6, "DEA": 11.9, "CP-GD": 6.4, "PWR/KDB": 1.4}},
        "2027": {"cadence_pct": 20, "training_pct": 5, "hours": {}},
    },
    # Per person per year. Working days come from the utilisation settings, so
    # there is still one place that says how many days somebody had.
    "holidays": {"2026": {"Ajith A": 30, "Akshaya Praveen": 30,
                          "Akshayaa Rajeswari AS": 30, "Arvind Lakshminarayanan": 30,
                          "Jerlin Jeba": 10, "Ranjithkumar Ashokkumar": 15,
                          "Nitish JK": 15}},
    # Days set by hand for one person, one service, one year, where the
    # ticket count does not describe the work — Adhoc above all, which is a
    # column of things that resemble each other only in not being anything
    # else. A figure here replaces the computed one and nothing else.
    "manual_days": {},
    # Why it was set. A figure typed over a calculation is an assertion, and
    # six months later nobody remembers whose it was or what it rested on.
    "manual_notes": {},
    "training_days": {"2026": {"Ajith A": 11, "Akshaya Praveen": 11,
                               "Akshayaa Rajeswari AS": 23,
                               "Arvind Lakshminarayanan": 23, "Jerlin Jeba": 34,
                               "Ranjithkumar Ashokkumar": 30, "Nitish JK": 30}},
}

CAPACITY_PLAN: dict = _load_setting("capacity_plan", CAPACITY_PLAN_DEFAULT)


# Routing is code, not configuration. Nothing in the app writes "services",
# so a stored copy is only ever a snapshot of an older release — and a snapshot
# taken before PWR and KDB were routed by team silently kept them empty, which
# reads exactly like nobody having done any PWR work.
_PLAN_ROUTES = {s_["short"]: s_ for s_ in CAPACITY_PLAN_DEFAULT["services"]}
CAPACITY_PLAN["services"] = (
    [dict(_PLAN_ROUTES[s_["short"]]) if s_.get("short") in _PLAN_ROUTES else s_
     for s_ in (CAPACITY_PLAN.get("services") or [])]
    + [s_ for s_ in CAPACITY_PLAN_DEFAULT["services"]
       if s_["short"] not in {x.get("short") for x in (CAPACITY_PLAN.get("services") or [])}]
) if CAPACITY_PLAN.get("services") else list(CAPACITY_PLAN_DEFAULT["services"])


def _plan_year(year: int) -> dict:
    return (CAPACITY_PLAN.get("years") or {}).get(str(year)) or {}


def _plan_hours(short: str, year: int) -> Optional[float]:
    """What one ticket of this service is costed at in this year."""
    h = (_plan_year(year).get("hours") or {}).get(short)
    return float(h) if h else None


@app.get("/api/capacity-plan/settings")
def get_capacity_plan_settings(year: int = 2026):
    """Everything the capacity page lets a person change, for one year.

    A path of its own: /api/capacity-settings already belongs to the Utility
    Rate page and means something else entirely.
    """
    wd = (UTILISATION_SETTINGS.get("working_days") or {}).get(str(year)) or {}
    y = _plan_year(year)
    return {
        "year": year,
        "cadence_pct": y.get("cadence_pct", 20),
        "training_pct": y.get("training_pct", 5),
        "hours": y.get("hours") or {},
        "goal_hours": CAPACITY_PLAN.get("goal_hours") or {},
        "working_days": wd,
        "holidays": (CAPACITY_PLAN.get("holidays") or {}).get(str(year)) or {},
        "training_days": (CAPACITY_PLAN.get("training_days") or {}).get(str(year)) or {},
        # The days actually spent, person by service. The grid that makes Avg
        # TAT a measurement instead of a restatement of the rate.
        "manual_days": (CAPACITY_PLAN.get("manual_days") or {}).get(str(year)) or {},
        "manual_notes": (CAPACITY_PLAN.get("manual_notes") or {}).get(str(year)) or {},
        "services": [{"name": s_["name"], "short": s_["short"], "subs": s_.get("subs") or []}
                     for s_ in (CAPACITY_PLAN.get("services") or [])],
        "people": sorted(set(wd) | set(DEFAULT_PEOPLE)),
        "hours_per_day": BANDWIDTH_HOURS_PER_DAY,
    }


class CapacitySettingsBody(BaseModel):
    year: int
    cadence_pct: Optional[float] = None
    training_pct: Optional[float] = None
    hours: Optional[dict] = None          # {short: hours}  for this year
    goal_hours: Optional[dict] = None     # {short: hours}  not year-specific
    working_days: Optional[dict] = None   # {person: days}  gross, before holidays
    holidays: Optional[dict] = None       # {person: days}
    training_days: Optional[dict] = None  # {person: days}
    manual_days: Optional[dict] = None    # {person: {service: days}} spent


@app.put("/api/capacity-plan/settings")
def update_capacity_plan_settings(body: CapacitySettingsBody):
    """Save one year's figures. Only what is sent is touched, so two people
    editing different years cannot overwrite each other's work."""
    y = str(body.year)
    years = CAPACITY_PLAN.setdefault("years", {})
    year_block = years.setdefault(y, {})
    if body.cadence_pct is not None:
        year_block["cadence_pct"] = float(body.cadence_pct)
    if body.training_pct is not None:
        year_block["training_pct"] = float(body.training_pct)
    if body.hours is not None:
        year_block["hours"] = {k: float(v) for k, v in body.hours.items() if v}
    if body.goal_hours is not None:
        CAPACITY_PLAN["goal_hours"] = {k: float(v) for k, v in body.goal_hours.items() if v}
    for field, store in (("holidays", "holidays"), ("training_days", "training_days")):
        sent = getattr(body, field)
        if sent is not None:
            CAPACITY_PLAN.setdefault(store, {})[y] = {
                k: float(v) for k, v in sent.items() if v not in (None, "")}
    if body.manual_days is not None:
        kept = {person: {svc: float(n) for svc, n in (row or {}).items()
                         if n not in (None, "")}
                for person, row in body.manual_days.items()}
        kept = {k: v for k, v in kept.items() if v}
        CAPACITY_PLAN.setdefault("manual_days", {})[y] = kept
        # A reason for a figure that is no longer there explains nothing.
        notes = (CAPACITY_PLAN.get("manual_notes") or {}).get(y) or {}
        CAPACITY_PLAN.setdefault("manual_notes", {})[y] = {
            person: {svc: text for svc, text in (row or {}).items()
                     if svc in kept.get(person, {})}
            for person, row in notes.items() if person in kept}
    _save_setting("capacity_plan", dict(CAPACITY_PLAN))

    # Working days live with the utilisation settings, so By Specialist and
    # this page cannot disagree about how many days somebody had.
    if body.working_days is not None:
        UTILISATION_SETTINGS.setdefault("working_days", {})[y] = {
            k: float(v) for k, v in body.working_days.items() if v not in (None, "")}
        _save_setting("utilisation_settings", dict(UTILISATION_SETTINGS))
    return get_capacity_plan_settings(body.year)



def _plan_closed_states() -> list:
    """What counts as delivered, for every page that asks.

    One list, because the By Specialist table and the capacity sheet are the
    same question asked twice and a person reading 92% on one page and 61% on
    the other has no way to tell which is wrong.
    """
    return list(CAPACITY_PLAN.get("closed_states") or ["Closed Completed"])


def _plan_productive_days(name: str, date_from=None, date_to=None,
                          fallback_start=None, fallback_end=None, year=None):
    """Availability net of cadence and training, over a window.

    Every figure behind it is an allowance for a whole year, so a window
    covering part of a year takes that share of it. Without an explicit date
    range the whole year counts, which is what makes this an annual plan
    rather than a tally to date — and what makes the two pages agree.

    None when no year in range says anything about this person: a utility rate
    over an invented denominator is worse than a dash.
    """
    table = UTILISATION_SETTINGS.get("working_days") or {}

    def _ts(v):
        if v is None or v == "":
            return None
        t = pd.Timestamp(v)
        return None if pd.isna(t) else t.normalize()

    start, end = _ts(date_from), _ts(date_to)
    lo = start or _ts(fallback_start)
    hi = end or _ts(fallback_end)
    if year is not None:
        y0, y1 = pd.Timestamp(year=year, month=1, day=1), pd.Timestamp(year=year, month=12, day=31)
        lo, hi = max(lo, y0) if lo else y0, min(hi, y1) if hi else y1
    if lo is None or hi is None or hi < lo:
        return None

    out = {"working_days": 0.0, "holidays": 0.0, "availability": 0.0,
           "cadence_days": 0.0, "training_days": 0.0, "productivity_days": 0.0,
           "training_from_share": True, "share": {}}
    seen = False
    for y in range(lo.year, hi.year + 1):
        working = (table.get(str(y)) or {}).get(name)
        if not working:
            continue
        seen = True
        y0 = pd.Timestamp(year=y, month=1, day=1)
        y1 = pd.Timestamp(year=y, month=12, day=31)
        whole = _business_days(y0, y1)
        if not whole:
            continue
        # An explicit range clips the year; without one the year counts whole.
        w_lo = max(lo, y0) if (start or year is not None) else y0
        w_hi = min(hi, y1) if (end or year is not None) else y1
        share = _business_days(w_lo, w_hi) / whole
        out["share"][y] = round(share, 4)

        block = _plan_year(y)
        cadence_pct = float(block.get("cadence_pct") or 0)
        training_pct = float(block.get("training_pct", 5) or 0)
        holidays = float(((CAPACITY_PLAN.get("holidays") or {}).get(str(y)) or {})
                         .get(name) or 0)
        availability = max(0.0, float(working) - holidays)
        override = ((CAPACITY_PLAN.get("training_days") or {}).get(str(y)) or {}).get(name)
        if override in (None, ""):
            training = availability * training_pct / 100.0
        else:
            training = float(override)
            out["training_from_share"] = False
        cadence = availability * cadence_pct / 100.0

        out["working_days"] += float(working) * share
        out["holidays"] += holidays * share
        out["availability"] += availability * share
        out["cadence_days"] += cadence * share
        out["training_days"] += training * share
        out["productivity_days"] += max(0.0, availability - cadence - training) * share

    if not seen:
        return None
    for k in ("working_days", "holidays", "availability", "cadence_days",
              "training_days"):
        out[k] = round(out[k], 1)
    # Productivity is taken from the rounded parts, not rounded separately from
    # the unrounded ones. They are printed side by side — on the capacity sheet
    # and as columns in the Power BI model — and a reader who subtracts them
    # has to land on the total. Pooja V's 19 days came to 14.2 while the three
    # columns beside it said 14.3, which is the kind of discrepancy that costs
    # an afternoon and earns no trust back.
    out["productivity_days"] = round(
        max(0.0, out["availability"] - out["cadence_days"] - out["training_days"]), 1)
    return out


def _plan_allocation(rows, name: str, services: list, route, shares: dict,
                     year=None) -> dict:
    """What one person's finished work is worth, in days, by service column.

    Priced at the rate for the year the ticket closed in, because that is the
    year whose capacity it consumed. A figure set by hand replaces the rate for
    that person, service and year, pro-rated when the window is part of a year.
    """
    per_day = float(BANDWIDTH_HOURS_PER_DAY)
    tickets = {svc["short"]: 0 for svc in services}
    days = {svc["short"]: 0.0 for svc in services}
    if rows is not None and not rows.empty:
        work = rows.copy()
        for col in ("sub_category", "team"):
            if col not in work.columns:
                work[col] = ""
        work = work.fillna({"sub_category": "", "team": ""})
        for sub, team, closed in zip(work["sub_category"], work["team"],
                                     work["closed_date"]):
            short = route(sub, team)
            if not short or short not in tickets:
                continue
            tickets[short] += 1
            y = year if year is not None else (
                pd.Timestamp(closed).year if pd.notna(closed) else None)
            hours = _plan_hours(short, y) if y else None
            if hours:
                days[short] += hours / per_day

    manual_all = CAPACITY_PLAN.get("manual_days") or {}
    notes_all = CAPACITY_PLAN.get("manual_notes") or {}
    manual_set, notes = [], {}
    for y, share in (shares or {}).items():
        for short, value in ((manual_all.get(str(y)) or {}).get(name) or {}).items():
            if short not in days:
                continue
            if short not in manual_set:
                days[short] = 0.0
                manual_set.append(short)
            days[short] += float(value) * share
            note = ((notes_all.get(str(y)) or {}).get(name) or {}).get(short)
            if note:
                notes[short] = note if short not in notes else f"{notes[short]} · {note}"
    return {"tickets": tickets,
            "by_service": {k: round(v, 1) for k, v in days.items()},
            "manual": manual_set, "manual_notes": notes}


def _plan_router(services: list):
    """How a closed ticket finds its column on the capacity sheet.

    The team is asked first. PWR and KDB raise their work under the ordinary
    sub-categories — a PWR ticket is usually filed as Website Content
    Management — so reading the sub-category first put their work in WCM and
    left the PWR column empty. Their team owns the ticket whatever it is
    about, so the team wins, and WCM, DEA and the rest are the work of
    everybody else.

    Then the exact sub-category, then a word match on the sub-category for the
    exports that carry PWR and KDB there instead of in Team, then the
    catch-all. Every closed ticket lands in exactly one column.
    """
    sub_to_short = {str(sub).strip(): svc["short"]
                    for svc in services for sub in (svc.get("subs") or [])}
    # Whole words only, and never a word inside another one: "Other PWR" is
    # PWR, "KDBX" is not KDB.
    tokens = [(svc["short"], {str(t).strip().upper() for t in (svc.get("teams") or [])})
              for svc in services if svc.get("teams")]
    catch_all = next((svc["short"] for svc in services if svc.get("catch")), None)

    def words_of(value):
        return set(re.split(r"[^A-Za-z0-9]+", str(value or "").upper())) - {""}

    def route(sub, team):
        team_words = words_of(team)
        for short, want in tokens:
            if team_words & want:
                return short
        short = sub_to_short.get(str(sub or "").strip())
        if short:
            return short
        sub_words = words_of(sub)
        for short, want in tokens:
            if sub_words & want:
                return short
        return catch_all

    return route


@app.get("/api/sessions/{sid}/capacity-plan")
def capacity_plan(sid: str, year: int = 2026,
                  assigned_to: str = '', team: str = '', area: str = '',
                  sub_category: str = '', date_from: str = '', date_to: str = ''):
    """The capacity sheet, computed rather than typed.

    Allocation is derived from what each person actually closed, so the
    Utility Rate reads as "the work that went out of the door was worth this
    much of the time they had" rather than as a plan somebody maintained.
    """
    df = _get_session(sid)
    blank = {"year": year, "people": [], "services": [], "totals": {}, "as_of": None,
             "closed_states": list(CAPACITY_PLAN.get("closed_states") or [])}
    if "created_date" not in df.columns:
        return blank

    base = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area,
                              sub_category=sub_category)
    base = _filter_by_range(base, "created_date", date_from, date_to)
    if "closed_date" not in base.columns or "assigned_to" not in base.columns:
        return blank

    states = set(CAPACITY_PLAN.get("closed_states") or ["Closed Completed"])
    done = base.dropna(subset=["closed_date", "assigned_to"])
    if "state" in done.columns:
        done = done[done["state"].isin(states)]

    services = CAPACITY_PLAN.get("services") or []
    route = _plan_router(services)

    def closed_in(y):
        rows = done[done["closed_date"].dt.year == y]
        return rows

    this_year, last_year = closed_in(year), closed_in(year - 1)
    as_of = (pd.Timestamp(this_year["closed_date"].max()).date().isoformat()
             if not this_year.empty else None)
    # How much of the year has been seen, for the header to say so.
    y_start = pd.Timestamp(year=year, month=1, day=1)
    elapsed = _business_days(y_start, pd.Timestamp(as_of)) if as_of else 0
    whole_year = _business_days(y_start, pd.Timestamp(year=year, month=12, day=31))

    def counts(frame):
        """tickets[person][service short]"""
        out: dict = {}
        if frame.empty or "sub_category" not in frame.columns:
            return out
        work = frame.copy()
        if "team" not in work.columns:
            work["team"] = ""
        grouped = work.fillna({"sub_category": "", "team": ""}) \
            .groupby(["assigned_to", "sub_category", "team"]).size()
        for (who, sub, team), n in grouped.items():
            short = route(sub, team)
            if not short:
                continue
            row = out.setdefault(str(who), {})
            row[short] = row.get(short, 0) + int(n)
        return out

    now_counts, prev_counts = counts(this_year), counts(last_year)

    per_day = float(BANDWIDTH_HOURS_PER_DAY)
    cadence_pct = float(_plan_year(year).get("cadence_pct") or 0)
    # Default rather than `or 0`: settings saved before this field existed have
    # no training share, and reading that absence as nought would quietly give
    # every untouched year a team that never trains.
    training_pct = float(_plan_year(year).get("training_pct", 5) or 0)
    wd_table = (UTILISATION_SETTINGS.get("working_days") or {}).get(str(year)) or {}

    names = sorted(set(wd_table) | set(now_counts) | set(prev_counts))
    people = []
    for who in names:
        # Both of these are shared with User Activity's By Specialist table,
        # so the same person reads the same rate on both pages.
        avail = _plan_productive_days(who, date_from, date_to, year=year) or {}
        alloc = _plan_allocation(this_year[this_year["assigned_to"].astype(str) == who]
                                 if not this_year.empty else this_year,
                                 who, services, route, avail.get("share") or {year: 1.0},
                                 year=year)
        prev_alloc = _plan_allocation(
            last_year[last_year["assigned_to"].astype(str) == who]
            if not last_year.empty else last_year,
            who, services, route, {year - 1: 1.0}, year=year - 1)
        productivity = avail.get("productivity_days", 0.0)
        allocated = round(sum(alloc["by_service"].values()), 1)
        people.append({
            "name": who,
            "working_days": avail.get("working_days", 0.0),
            "holidays": avail.get("holidays", 0.0),
            "availability": avail.get("availability", 0.0),
            "cadence_days": avail.get("cadence_days", 0.0),
            "training_days": avail.get("training_days", 0.0),
            "training_from_share": avail.get("training_from_share", True),
            "productivity_days": productivity,
            "allocated_days": allocated,
            "utility_pct": _safe_div(allocated, productivity, pct=True, nd=0)
            if productivity else None,
            "by_service": alloc["by_service"],
            "manual": alloc["manual"],
            "manual_notes": alloc["manual_notes"],
            "tickets": alloc["tickets"],
            "prev_by_service": prev_alloc["by_service"],
        })
    people.sort(key=lambda r: -r["allocated_days"])

    # ── The service board underneath ─────────────────────────────────────────
    out_services = []
    for svc in services:
        short = svc["short"]
        hours = _plan_hours(short, year)
        goal_hours = (CAPACITY_PLAN.get("goal_hours") or {}).get(short)
        days = round(sum(p["by_service"].get(short, 0.0) for p in people), 1)
        prev_days = round(sum(p["prev_by_service"].get(short, 0.0) for p in people), 1)
        actual = sum(p["tickets"].get(short, 0) for p in people)
        prev = sum(v.get(short, 0) for v in prev_counts.values())
        # What a ticket of this service actually took: the days that went into
        # it over the tickets that came out. Where every cell is priced from
        # the rate this is the rate restated; where days have been set by hand
        # it is the real figure, and the two part company — which is the point
        # of showing it rather than echoing the setting.
        def effective(d, n):
            return round(per_day * d / n, 2) if (d and n) else None
        out_services.append({
            "name": svc["name"], "short": short,
            "mapped": bool(svc.get("subs") or svc.get("teams") or svc.get("catch")),
            "routed_by": ("sub-category" if svc.get("subs")
                          else "team " + " or ".join(svc.get("teams") or []) if svc.get("teams")
                          else "everything else" if svc.get("catch") else None),
            # Counted but not costed: the tickets are there, the hours are not,
            # so the days read nought until somebody types a rate in.
            "priced": bool(hours),
            # Whether anybody has said how long this service's work actually
            # took. Until somebody has, its days come from the rate and Avg
            # TAT can only hand that rate back — which looks identical to a
            # measurement and is not one.
            "days_set": any(short in (p["manual"] or []) for p in people),
            "goal_hours": goal_hours,
            "year_hours": effective(days, actual) or hours,
            "prev_hours": effective(prev_days, prev),
            "rate_hours": hours,
            "goal_per_day": round(per_day / goal_hours, 2) if goal_hours else None,
            "year_per_day": (round(actual / days, 2) if (days and actual)
                             else round(per_day / hours, 2) if hours else None),
            "prev_per_day": round(prev / prev_days, 2) if (prev_days and prev) else None,
            "days": days, "prev_days": prev_days,
            # What those same days would finish if a ticket took the target
            # time instead of the time it took. Checked against the sheet:
            # WCM 293 days x 1.78 = 521 against its 520, DEA 155 x 0.80 = 124,
            # CP-GD 137 x 1.14 = 157 against 156, PWR 199 x 0.20 = 40.
            "goal_capacity": (round(days * (per_day / goal_hours))
                              if (goal_hours and days) else None),
            "actual": int(actual), "previous": int(prev),
            "people": {p["name"]: {
                "goal": (round(p["by_service"].get(short, 0.0) * (per_day / goal_hours))
                         if goal_hours else None),
                "actual": p["tickets"].get(short, 0),
                "previous": int(prev_counts.get(p["name"], {}).get(short, 0)),
            } for p in people},
        })

    totals = {k: round(sum(p[k] for p in people), 1) for k in
              ("working_days", "holidays", "availability", "cadence_days",
               "training_days", "productivity_days", "allocated_days")}
    totals["utility_pct"] = _safe_div(totals["allocated_days"],
                                      totals["productivity_days"], pct=True, nd=0)
    totals["by_service"] = {svc["short"]: round(
        sum(p["by_service"].get(svc["short"], 0.0) for p in people), 1) for svc in services}

    return _json_safe({
        "year": year, "as_of": as_of, "people": people, "services": out_services,
        "totals": totals, "cadence_pct": cadence_pct, "training_pct": training_pct,
        "hours_per_day": per_day,
        "closed_states": sorted(states),
        "as_of_business_days": elapsed, "year_business_days": whole_year,
        "unmapped": [svc["short"] for svc in services
                     if not (svc.get("subs") or svc.get("teams") or svc.get("catch"))],
        # Reaching the page but worth nothing on it, which is a different
        # complaint from not being reachable at all.
        "unpriced": [svc["short"] for svc in out_services
                     if svc["mapped"] and not svc["priced"] and svc["actual"]],
        "total_tickets": int(sum(p["tickets"].get(svc["short"], 0)
                                 for p in people for svc in services)),
    })


class ManualDaysBody(BaseModel):
    year: int
    person: str
    service: str
    days: Optional[float] = None       # None clears it and goes back to the rate
    note: Optional[str] = None         # why, kept with the figure


@app.put("/api/capacity-plan/manual")
def set_capacity_manual_days(body: ManualDaysBody):
    """Set, or clear, one cell of the allocation table by hand."""
    y = str(body.year)
    store = CAPACITY_PLAN.setdefault("manual_days", {}).setdefault(y, {})
    notes = CAPACITY_PLAN.setdefault("manual_notes", {}).setdefault(y, {})
    person = store.setdefault(body.person, {})
    note_for = notes.setdefault(body.person, {})
    if body.days is None:
        # Clearing the figure clears the note with it: a reason for a number
        # that is no longer there explains nothing.
        person.pop(body.service, None)
        note_for.pop(body.service, None)
    else:
        person[body.service] = float(body.days)
        text = (body.note or "").strip()
        if text:
            note_for[body.service] = text[:400]
        else:
            note_for.pop(body.service, None)
    for holder in (store, notes):
        if not holder.get(body.person):
            holder.pop(body.person, None)
    _save_setting("capacity_plan", dict(CAPACITY_PLAN))
    return {"year": body.year, "manual_days": store, "manual_notes": notes}



@app.get("/api/sessions/{sid}/capacity-plan/tickets")
def capacity_plan_tickets(sid: str, year: int = 2026, person: str = '', service: str = '',
                          assigned_to: str = '', team: str = '', area: str = '',
                          sub_category: str = '', date_from: str = '', date_to: str = '',
                          limit: int = 400):
    """The closed tickets behind one cell of the allocation table.

    Same filters and the same router as the table itself, so what opens is
    what was counted — including, for Adhoc, the sub-categories and teams
    that matched nothing, which is how the next mapping gets written.
    """
    df = _get_session(sid)
    empty = {"year": year, "person": person, "service": service, "rows": [],
             "total": 0, "sub_categories": [], "teams": []}
    if "created_date" not in df.columns:
        return empty

    base = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area,
                              sub_category=sub_category)
    base = _filter_by_range(base, "created_date", date_from, date_to)
    if "closed_date" not in base.columns or "assigned_to" not in base.columns:
        return empty

    states = set(CAPACITY_PLAN.get("closed_states") or ["Closed Completed"])
    done = base.dropna(subset=["closed_date", "assigned_to"])
    if "state" in done.columns:
        done = done[done["state"].isin(states)]
    done = done[done["closed_date"].dt.year == year]
    if person:
        done = done[done["assigned_to"].astype(str) == person]
    if done.empty:
        return empty

    services = CAPACITY_PLAN.get("services") or []
    route = _plan_router(services)
    work = done.copy()
    for col in ("sub_category", "team", "ticket_number", "short_description", "state"):
        if col not in work.columns:
            work[col] = ""
    work = work.fillna({"sub_category": "", "team": ""})
    keep = work.apply(lambda r: route(r["sub_category"], r["team"]) == service, axis=1)
    work = work[keep].sort_values("closed_date", ascending=False)

    def tally(col):
        vals = work[col].astype(str).str.strip().replace("", "—").value_counts()
        return [{"name": k, "count": int(v)} for k, v in vals.items()]

    rows = [{
        "number": str(r.get("ticket_number") or ""),
        "summary": str(r.get("short_description") or ""),
        "sub_category": str(r.get("sub_category") or ""),
        "team": str(r.get("team") or ""),
        "state": str(r.get("state") or ""),
        "closed": r["closed_date"].date().isoformat() if pd.notna(r["closed_date"]) else None,
    } for _, r in work.head(limit).iterrows()]

    return _json_safe({
        "year": year, "person": person, "service": service,
        "rows": rows, "total": int(len(work)),
        "sub_categories": tally("sub_category"), "teams": tally("team"),
        "hours": _plan_hours(service, year),
        "manual": ((CAPACITY_PLAN.get("manual_days") or {}).get(str(year), {})
                   .get(person, {}).get(service)),
        "note": ((CAPACITY_PLAN.get("manual_notes") or {}).get(str(year), {})
                 .get(person, {}).get(service)),
    })


# ── Growth, and whether next year fits ────────────────────────────────────────
# Verdict bands for a service's demand against the capacity currently pointed
# at it. Wide enough that a plan is not called overloaded for being 3% over,
# narrow enough that "appropriate" means something.
CAPACITY_BANDS = {"overloaded": 105, "under_used": 85}


def _verdict(ratio: Optional[float]) -> str:
    if ratio is None:
        return "unknown"
    if ratio > CAPACITY_BANDS["overloaded"]:
        return "overloaded"
    if ratio < CAPACITY_BANDS["under_used"]:
        return "under-utilised"
    return "appropriate"


# ── NPI 2026 ─────────────────────────────────────────────────────────────────
# A one-off survey rather than a feed: 85 people asked, 25 who answered. The
# rows live in npi_2026.json and are served through SN Master as the "npi"
# dataset, so corrections and — above all — the "Ticket user" mapping are made
# there and read from there.
#
# Two scales, not one. Q2 is "how likely are you to recommend us", 0–10, and is
# read the way the Feedback page reads its own: promoter, passive, detractor.
# The five Q4 parameters are 1–5 ratings of the service itself. Averaging the
# two together would produce a number with no unit, so they stay apart.
NPI_PARAMETERS = [
    ("Q4_Timeliness",    "Timeliness"),
    ("Q4_Communication", "Communication"),
    ("Q4_ProcessStd",    "Process standards"),
    ("Q4_Digital",       "Digital tools"),
    ("Q4_Outcomes",      "Outcomes"),
]
NPI_SCALE_MAX = 5
NPI_RECOMMEND_MAX = 10


def _npi_rows() -> tuple[list, dict]:
    """Every surveyed person, corrections and mapping applied."""
    try:
        rows, meta = sn_data_api.load_rows("npi")
        return rows or [], meta or {}
    except Exception as exc:                      # noqa: BLE001 - reported, not raised
        print(f"[NPI] Could not read the survey: {exc}")
        return [], {}


def _npi_num(value, lo, hi):
    """A score, or None. The export has a stray '5' as text among the ints."""
    try:
        n = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def _npi_bucket(score: Optional[float]) -> Optional[str]:
    """The recommend score's band. Same cuts as the Feedback page uses."""
    if score is None:
        return None
    return "promoter" if score >= 9 else "passive" if score >= 7 else "detractor"


def _npi_mean(values: list) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


@app.get("/api/sessions/{sid}/npi")
def npi_2026(sid: str = "", area: str = "", frontline: str = ""):
    """The NPI survey, scored, and joined to the ticket history where it can be.

    The session id is optional and only used for the join: the survey stands on
    its own, and a reader who has not uploaded tickets should still see the
    scores rather than an error.
    """
    rows, meta = _npi_rows()
    if not rows:
        return {"responses": [], "invited": 0, "completed": 0, "parameters": [],
                "by_area": [], "by_frontline": [], "comments": [],
                "recommend": {}, "source": meta, "matching": {}}

    if area:
        rows = [r for r in rows if str(r.get("Area", "")).strip() == area]
    if frontline:
        rows = [r for r in rows if str(r.get("Frontline", "")).strip() == frontline]

    done = [r for r in rows if str(r.get("Status", "")).strip().lower() == "completed"]

    # ── The join ────────────────────────────────────────────────────────────
    # "Ticket user" is what the hub typed on the SN Master sheet. Where it is
    # blank the respondent's own name is tried, which works for the ones whose
    # survey name and ServiceNow name happen to agree. Which respondents are
    # matched and which are not is reported rather than hidden: a dashboard
    # that silently shows ticket history for two thirds of the people on it is
    # worse than one that says so.
    df = None
    if sid:
        try:
            df = _get_session(sid)
        except Exception:                          # noqa: BLE001 - the join is optional
            df = None

    history: dict = {}
    known_creators: set = set()
    if df is not None and "ticket_creator" in df.columns:
        known_creators = {str(u).strip() for u in df["ticket_creator"].dropna().unique()}
        norm = {u.casefold(): u for u in known_creators}
        for r in rows:
            mapped = str(r.get("Ticket user", "")).strip()
            name = str(r.get("Name", "")).strip()
            hit = (mapped if mapped in known_creators
                   else norm.get(mapped.casefold())
                   or (name if name in known_creators else norm.get(name.casefold())))
            if not hit:
                continue
            mine = df[df["ticket_creator"].astype(str).str.strip() == hit]
            if mine.empty:
                continue
            specialists = []
            if "assigned_to" in mine.columns:
                specialists = [{"name": str(k), "requests": int(v)} for k, v in
                               mine["assigned_to"].dropna().value_counts().items()]
            services = []
            if "sub_category" in mine.columns:
                services = [{"name": str(k), "requests": int(v)} for k, v in
                            mine["sub_category"].dropna().value_counts().items()]
            tickets = []
            for _, t in mine.sort_values("created_date", ascending=False).head(200).iterrows():
                tickets.append({
                    "number": str(t.get("ticket_number") or ""),
                    "summary": str(t.get("short_description") or ""),
                    "service": str(t.get("sub_category") or ""),
                    "specialist": str(t.get("assigned_to") or ""),
                    "state": str(t.get("state") or ""),
                    "created": (t["created_date"].date().isoformat()
                                if pd.notna(t.get("created_date")) else None),
                    "closed": (t["closed_date"].date().isoformat()
                               if "closed_date" in mine.columns and pd.notna(t.get("closed_date"))
                               else None),
                })
            # Who should pick up the phone: whoever has handled most of this
            # person's work AND is still here. value_counts already ordered
            # them, so the first is the answer — unless two are level, in which
            # case saying so is better than picking one and letting it read as
            # a decision.
            #
            # The leavers stay in `specialists`: they did the work and the
            # history should say so. They are only skipped here, because the
            # one thing this column is for is naming somebody to contact.
            for sp in specialists:
                sp["has_left"] = ua_config.has_left(sp["name"])
            here = [sp for sp in specialists if not sp["has_left"]]
            top = here[0] if here else None
            tied = [sp["name"] for sp in here
                    if top and sp["requests"] == top["requests"]]
            # Everybody who worked with this person has since left. That is
            # worth saying rather than leaving blank: it means nobody still on
            # the team has met them, which is a different conversation.
            all_gone = bool(specialists) and not here
            history[name] = {"matched_as": hit, "by_mapping": bool(mapped),
                             "requests": int(len(mine)), "tickets": tickets,
                             "specialists": specialists, "services": services,
                             "owner": ({"name": top["name"],
                                        "requests": top["requests"],
                                        "share_pct": _safe_div(top["requests"], len(mine),
                                                               pct=True, nd=0),
                                        "tied_with": tied[1:]} if top else None),
                             "owner_gone": all_gone}

    # ── Per respondent ──────────────────────────────────────────────────────
    responses = []
    for r in rows:
        name = str(r.get("Name", "")).strip()
        params = {key: _npi_num(r.get(key), 1, NPI_SCALE_MAX) for key, _ in NPI_PARAMETERS}
        rec = _npi_num(r.get("Q2_KBS"), 0, NPI_RECOMMEND_MAX)
        h = history.get(name)
        responses.append({
            "name": name,
            "frontline": str(r.get("Frontline", "")).strip(),
            "area": str(r.get("Area", "")).strip(),
            "completed": str(r.get("Status", "")).strip().lower() == "completed",
            "outreach": str(r.get("Outreach", "")).strip(),
            "submitted": str(r.get("Created", "")).strip()[:10] or None,
            "recommend": rec,
            "bucket": _npi_bucket(rec),
            "parameters": params,
            "average": _npi_mean(list(params.values())),
            "strengths": str(r.get("Q5_Strengths", "")).strip(),
            "improvements": str(r.get("Q5_Improvements", "")).strip(),
            "follow_up": str(r.get("Q6_FollowUp", "")).strip().lower() == "yes",
            "ticket_user": str(r.get("Ticket user", "")).strip(),
            "requests": (h or {}).get("requests"),
            "specialists": (h or {}).get("specialists") or [],
            "matched_as": (h or {}).get("matched_as"),
            "matched_by_mapping": (h or {}).get("by_mapping", False),
            "owner": (h or {}).get("owner"),
            "owner_all_left": (h or {}).get("owner_gone", False),
        })

    def _group(field: str) -> list:
        out = []
        for value in sorted({r[field] for r in responses if r[field]}):
            mine = [r for r in responses if r[field] == value]
            answered = [r for r in mine if r["completed"]]
            out.append({
                "name": value,
                "invited": len(mine),
                "completed": len(answered),
                "recommend": _npi_mean([r["recommend"] for r in answered]),
                "average": _npi_mean([r["average"] for r in answered]),
                "parameters": {key: _npi_mean([r["parameters"][key] for r in answered])
                               for key, _ in NPI_PARAMETERS},
                "promoters": sum(1 for r in answered if r["bucket"] == "promoter"),
                "passives": sum(1 for r in answered if r["bucket"] == "passive"),
                "detractors": sum(1 for r in answered if r["bucket"] == "detractor"),
            })
        return sorted(out, key=lambda g: (-(g["completed"] or 0), g["name"]))

    answered = [r for r in responses if r["completed"]]
    parameters = [{
        "key": key, "label": label,
        "average": _npi_mean([r["parameters"][key] for r in answered]),
        "responses": sum(1 for r in answered if r["parameters"][key] is not None),
        "spread": {str(v): sum(1 for r in answered if r["parameters"][key] == v)
                   for v in range(1, NPI_SCALE_MAX + 1)},
    } for key, label in NPI_PARAMETERS]

    comments = [{
        "name": r["name"], "frontline": r["frontline"], "area": r["area"],
        "recommend": r["recommend"], "bucket": r["bucket"], "average": r["average"],
        "strengths": r["strengths"], "improvements": r["improvements"],
        "follow_up": r["follow_up"],
    } for r in answered if r["strengths"] or r["improvements"]]

    matched = [r for r in answered if r["matched_as"]]
    return _json_safe({
        "invited": len(rows),
        "completed": len(answered),
        "response_rate_pct": _safe_div(len(answered), len(rows), pct=True, nd=0),
        "recommend": {
            "average": _npi_mean([r["recommend"] for r in answered]),
            "max": NPI_RECOMMEND_MAX,
            "promoters": sum(1 for r in answered if r["bucket"] == "promoter"),
            "passives": sum(1 for r in answered if r["bucket"] == "passive"),
            "detractors": sum(1 for r in answered if r["bucket"] == "detractor"),
            # Promoters less detractors, as a share of those who answered: the
            # figure the survey is named after.
            "nps": (round((sum(1 for r in answered if r["bucket"] == "promoter")
                           - sum(1 for r in answered if r["bucket"] == "detractor"))
                          / len(answered) * 100)
                    if answered else None),
        },
        "overall_average": _npi_mean([r["average"] for r in answered]),
        "scale_max": NPI_SCALE_MAX,
        "parameters": parameters,
        "by_area": _group("area"),
        "by_frontline": _group("frontline"),
        "responses": sorted(responses, key=lambda r: (not r["completed"], r["name"])),
        "comments": comments,
        "follow_up_wanted": [r["name"] for r in answered if r["follow_up"]],
        # Said plainly, because the join is only as good as the mapping.
        "matching": {
            "matched": len(matched),
            "of": len(answered),
            "by_mapping": sum(1 for r in matched if r["matched_by_mapping"]),
            "by_name": sum(1 for r in matched if not r["matched_by_mapping"]),
            "unmatched": [r["name"] for r in answered if not r["matched_as"]],
            "ticket_users_known": len(known_creators),
        },
        "source": meta,
        "areas": sorted({r["area"] for r in responses if r["area"]}),
        "frontlines": sorted({r["frontline"] for r in responses if r["frontline"]}),
    })


@app.get("/api/sessions/{sid}/npi/person")
def npi_person(sid: str, name: str):
    """The tickets one respondent raised, and who worked on them."""
    data = npi_2026(sid)
    who = next((r for r in data["responses"] if r["name"] == name), None)
    if who is None:
        raise HTTPException(404, f"No NPI response for {name!r}")
    rows, _ = _npi_rows()
    row = next((r for r in rows if str(r.get("Name", "")).strip() == name), {})
    mapped = str(row.get("Ticket user", "")).strip()
    df = None
    try:
        df = _get_session(sid)
    except Exception:                              # noqa: BLE001 - the join is optional
        pass
    out = {"name": name, "ticket_user": mapped, "response": who,
           "tickets": [], "specialists": [], "services": [], "matched_as": None}
    if df is None or "ticket_creator" not in df.columns:
        return _json_safe(out)
    known = {str(u).strip(): str(u).strip() for u in df["ticket_creator"].dropna().unique()}
    norm = {k.casefold(): v for k, v in known.items()}
    hit = (known.get(mapped) or norm.get(mapped.casefold())
           or known.get(name) or norm.get(name.casefold()))
    if not hit:
        return _json_safe(out)
    mine = df[df["ticket_creator"].astype(str).str.strip() == hit]
    out["matched_as"] = hit
    out["specialists"] = [{"name": str(k), "requests": int(v)} for k, v in
                          mine["assigned_to"].dropna().value_counts().items()] \
        if "assigned_to" in mine.columns else []
    out["services"] = [{"name": str(k), "requests": int(v)} for k, v in
                       mine["sub_category"].dropna().value_counts().items()] \
        if "sub_category" in mine.columns else []
    out["tickets"] = [{
        "number": str(t.get("ticket_number") or ""),
        "summary": str(t.get("short_description") or ""),
        "service": str(t.get("sub_category") or ""),
        "specialist": str(t.get("assigned_to") or ""),
        "state": str(t.get("state") or ""),
        "created": (t["created_date"].date().isoformat()
                    if pd.notna(t.get("created_date")) else None),
    } for _, t in mine.sort_values("created_date", ascending=False).iterrows()]
    return _json_safe(out)


# ── Power BI model ───────────────────────────────────────────────────────────
# One workbook, a star schema, every definition already a column.
#
# The point is that Power BI never re-derives anything. Which service a ticket
# belongs to, whether PWR's work beats its sub-category, what a ticket is
# reckoned to cost, when its SLA fell due and whether it was missed, how many
# productive days a person had after holidays, cadence and training — all of
# that is settled here, in the same code the app's own pages read, and lands
# in the sheet as a plain column. The report's DAX is then sums and divides,
# and the two cannot drift apart, which is the only way a second front end is
# worth having.
#
# Power Automate already drops the ServiceNow export in SharePoint on a
# schedule. One more action in that flow — an HTTP GET of this, saved beside
# it — and the refresh picks it up. No gateway, no credentials in Power BI.
POWERBI_SHEETS = ["fact_ticket", "fact_feedback", "dim_person", "dim_service",
                  "dim_date", "dim_setting"]


def _powerbi_tables(sid: str = "") -> dict:
    """Every sheet of the model, as DataFrames.

    With no session id the live ticket source is read, which is what the
    scheduled flow wants: one call, current data, no session to keep alive.
    With one, that upload is used instead — handy for pinning a model to a
    known set of rows, and the only way to build this where the live source
    cannot be reached.
    """
    if sid:
        df, source = _get_session(sid), f"session {sid}"
    else:
        try:
            rows, source = asyncio.run(_fetch_ticket_rows())
        except Exception as exc:                   # noqa: BLE001 - reported as 503
            raise HTTPException(
                503, "Could not read the ticket source for the model. Pass ?sid= to "
                     f"build it from an upload instead. ({exc})") from exc
        df = process_dataframe(normalize_columns(pd.DataFrame(rows)))

    services = CAPACITY_PLAN.get("services") or []
    route = _plan_router(services)
    short_of = {s["short"]: s["name"] for s in services}

    # ── fact_ticket ─────────────────────────────────────────────────────────
    f = pd.DataFrame(index=df.index)
    f["ticket"] = df.get("ticket_number")
    f["summary"] = df.get("short_description")
    f["requested_by"] = df.get("ticket_creator")
    f["specialist"] = df.get("assigned_to")
    f["frontline"] = df.get("team")
    f["area"] = df.get("area")
    f["sub_category"] = df.get("sub_category")
    f["state"] = df.get("state")
    f["created"] = pd.to_datetime(df.get("created_date"), errors="coerce")
    f["closed"] = pd.to_datetime(df.get("closed_date"), errors="coerce")
    f["sla_due"] = pd.to_datetime(df.get("sla_due_date"), errors="coerce")

    # The display service the dashboards group by, and the capacity column the
    # sheet counts in — they are different questions and the model keeps both.
    f["service"] = _service_column(df) if "sub_category" in df.columns else None
    f["capacity_column"] = [route(sc, tm) for sc, tm in
                            zip(df.get("sub_category", pd.Series(index=df.index, dtype=object)),
                                df.get("team", pd.Series(index=df.index, dtype=object)))]
    f["capacity_service"] = f["capacity_column"].map(lambda c: short_of.get(c, c))

    closed_states = set(_plan_closed_states())
    f["is_closed"] = df.get("state", pd.Series(index=df.index, dtype=object)).isin(closed_states)
    f["is_open"] = df.get("is_active", pd.Series(True, index=df.index))

    # Effort, at the rate for the year the ticket closed in, falling back to
    # the year it was raised for work still open.
    per_day = float(BANDWIDTH_HOURS_PER_DAY)
    years = [(c.year if pd.notna(c) else (r.year if pd.notna(r) else None))
             for c, r in zip(f["closed"], f["created"])]
    f["effort_hours"] = [
        (_plan_hours(col, yr) or 0.0) if (col and yr) else 0.0
        for col, yr in zip(f["capacity_column"], years)]
    f["effort_days"] = [round(h / per_day, 4) for h in f["effort_hours"]]

    # SLA. Breached only where there is a due date to miss and the work is
    # finished or the date has passed — an open ticket inside its window is
    # not a breach, and counting it as one is how a board turns red by itself.
    today = pd.Timestamp(date.today())
    f["sla_working_days"] = df.get("sla_wd")
    end = f["closed"].fillna(today)
    f["sla_breached"] = f["sla_due"].notna() & (end > f["sla_due"])
    f["sla_days_over"] = [
        int((e - d).days) if (pd.notna(d) and e > d) else 0
        for e, d in zip(end, f["sla_due"])]
    f["turnaround_days"] = [
        int((c - r).days) if (pd.notna(c) and pd.notna(r)) else None
        for c, r in zip(f["closed"], f["created"])]
    f["age_days"] = [
        int((today - r).days) if (pd.notna(r) and pd.isna(c)) else None
        for r, c in zip(f["created"], f["closed"])]
    f["year"] = [c.year if pd.notna(c) else None for c in f["created"]]
    f["month"] = [c.strftime("%Y-%m") if pd.notna(c) else None for c in f["created"]]

    # ── dim_person ──────────────────────────────────────────────────────────
    people = []
    wd_all = UTILISATION_SETTINGS.get("working_days") or {}
    for year in sorted({int(y) for y in wd_all if str(y).isdigit()}):
        for who in sorted(wd_all.get(str(year)) or {}):
            avail = _plan_productive_days(who, year=year) or {}
            people.append({
                "person": who, "year": year,
                "working_days": avail.get("working_days"),
                "holidays": avail.get("holidays"),
                "availability": avail.get("availability"),
                "cadence_days": avail.get("cadence_days"),
                "training_days": avail.get("training_days"),
                "productive_days": avail.get("productivity_days"),
                "has_left": ua_config.has_left(who),
            })

    # ── dim_service ─────────────────────────────────────────────────────────
    svc = []
    goal = CAPACITY_PLAN.get("goal_hours") or {}
    for year in sorted({int(y) for y in (CAPACITY_PLAN.get("years") or {}) if str(y).isdigit()}):
        for s_ in services:
            svc.append({
                "year": year, "capacity_column": s_["short"], "service": s_["name"],
                "goal_hours": goal.get(s_["short"]),
                "year_hours": _plan_hours(s_["short"], year),
                "routed_by": ("sub-category" if s_.get("subs")
                              else "team" if s_.get("teams")
                              else "everything else" if s_.get("catch") else "unrouted"),
                "sub_categories": ", ".join(s_.get("subs") or []),
                "teams": ", ".join(s_.get("teams") or []),
            })

    # ── dim_date ────────────────────────────────────────────────────────────
    # A real date table, so the report can mark it as one and get time
    # intelligence. Working day and holiday are on it because every working-day
    # figure in the app comes off this same calendar.
    years = sorted(HOLIDAYS_BY_YEAR)
    days = pd.date_range(f"{years[0]}-01-01", f"{years[-1]}-12-31", freq="D")
    holidays = {d: n for y in years for d, n in (_HOLIDAY_NAMES.get(y) or {}).items()} \
        if "_HOLIDAY_NAMES" in globals() else {}
    hol_dates = {str(d) for y in years for d in (HOLIDAYS_BY_YEAR.get(y) or [])}
    dim_date = pd.DataFrame({
        "date": days,
        "year": days.year,
        "month": days.strftime("%Y-%m"),
        "month_name": days.strftime("%b %Y"),
        "quarter": [f"{d.year} Q{(d.month - 1) // 3 + 1}" for d in days],
        "weekday": days.strftime("%a"),
        "is_weekend": days.dayofweek >= 5,
        "is_holiday": [d.strftime("%Y-%m-%d") in hol_dates for d in days],
    })
    dim_date["is_working_day"] = ~(dim_date["is_weekend"] | dim_date["is_holiday"])
    dim_date["holiday"] = [holidays.get(d.date(), "") for d in days] if holidays else ""

    # ── fact_feedback ───────────────────────────────────────────────────────
    # The Feedback page's own source, which is a different export from the
    # tickets. It joins to fact_ticket on the ticket number where there is
    # one, so a response can be read beside the work it is about.
    # The columns are declared up front so the sheet has its headers even when
    # there is no feedback to put in it. A refresh against a sheet with no
    # columns fails outright, and "the source had nothing today" must not look
    # the same as "the model changed shape".
    FB_COLS = (["ticket", "submitted", "specialist", "service", "area", "frontline",
                "score"] + list(_FEEDBACK_PARAM_ORDER)
               + ["comment", "has_comment", "band", "year", "month"])
    fb = pd.DataFrame(columns=FB_COLS)
    try:
        fdf, _cols = _load_feedback_df()
    except Exception as exc:                       # noqa: BLE001 - reported, not raised
        print(f"[POWERBI] No feedback to model: {exc}")
        fdf = None
    if fdf is not None and not fdf.empty:
        fb = pd.DataFrame(index=fdf.index)
        fb["ticket"] = fdf.get("ticket")
        fb["submitted"] = pd.to_datetime(fdf.get("date"), errors="coerce")
        fb["specialist"] = fdf.get("user")
        fb["service"] = fdf.get("service")
        fb["area"] = fdf.get("area")
        fb["frontline"] = fdf.get("team") if "team" in fdf.columns else None
        fb["score"] = pd.to_numeric(fdf.get("score"), errors="coerce")
        for key in _FEEDBACK_PARAM_ORDER:
            col = f"param_{key}"
            fb[key] = (pd.to_numeric(fdf[col], errors="coerce")
                       if col in fdf.columns else pd.NA)
        fb["comment"] = fdf.get("comment")
        fb["has_comment"] = fb["comment"].fillna("").astype(str).str.strip() != ""
        # The same bands the Feedback page reads its score in, so a report
        # cannot invent its own cut between a promoter and a passive.
        fb["band"] = [("promoter" if v >= 9 else "passive" if v >= 7 else "detractor")
                      if pd.notna(v) else "" for v in fb["score"]]
        fb["year"] = [d.year if pd.notna(d) else None for d in fb["submitted"]]
        fb["month"] = [d.strftime("%Y-%m") if pd.notna(d) else None for d in fb["submitted"]]
        fb = fb[FB_COLS]

    # ── dim_setting ─────────────────────────────────────────────────────────
    # The report states its own definitions rather than leaving a reader to
    # guess which rules produced the numbers in front of them.
    setting = pd.DataFrame([{"setting": k, "value": str(v)} for k, v in [
        ("Closed means", " + ".join(sorted(closed_states))),
        ("Hours in a working day", BANDWIDTH_HOURS_PER_DAY),
        ("Cadence share", f"{(_plan_year(date.today().year).get('cadence_pct', 20))}%"),
        ("Training share", f"{(_plan_year(date.today().year).get('training_pct', 5))}%"),
        ("Service adoption bar",
         f"{ua_config.FRONTLINE_USES_SERVICE_MIN_USERS} users or "
         f"{ua_config.FRONTLINE_USES_SERVICE_MIN_REQUESTS} requests"),
        ("Frontlines include Global", ua_config.FRONTLINE_INCLUDES_GLOBAL),
        ("Former members", ", ".join(ua_config.FORMER_MEMBERS)),
        ("Ticket source", source),
        ("Built", pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")),
        ("Tickets in model", len(f)),
        ("Feedback responses in model", len(fb)),
    ]])

    return {"fact_ticket": f, "fact_feedback": fb, "dim_person": pd.DataFrame(people),
            "dim_service": pd.DataFrame(svc), "dim_date": dim_date,
            "dim_setting": setting}


@app.get("/api/powerbi/model.xlsx")
def powerbi_model(sid: str = ""):
    """The whole model as one workbook, for Power Automate to drop in SharePoint."""
    tables = _powerbi_tables(sid)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="xlsxwriter",
                        datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as writer:
        for name in POWERBI_SHEETS:
            t = tables.get(name)
            if t is not None:
                t.to_excel(writer, sheet_name=name, index=False)
    buf.seek(0)
    stamp = date.today().isoformat()
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="marketing-hub-model-{stamp}.xlsx"'})


@app.get("/api/powerbi/{table}.csv")
def powerbi_table_csv(table: str, sid: str = ""):
    """One table, for a flow that would rather keep the sheets as separate files."""
    if table not in POWERBI_SHEETS:
        raise HTTPException(404, f"Unknown table {table!r}. "
                                 f"Expected one of: {', '.join(POWERBI_SHEETS)}")
    t = _powerbi_tables(sid).get(table)
    buf = io.StringIO()
    # BOM, so Excel opens the accented names correctly rather than as mojibake.
    buf.write("\ufeff")
    t.to_csv(buf, index=False, lineterminator="\r\n")
    return StreamingResponse(io.BytesIO(buf.getvalue().encode("utf-8")),
                             media_type="text/csv",
                             headers={"Content-Disposition":
                                      f'attachment; filename="{table}.csv"'})


# ── The Dashboard's period, as a workbook ────────────────────────────────────
# One file answering what the page answers: how much came in, how much went
# out, and where it came from. Scoped to exactly the filters and the dates the
# page is showing, because an export that quietly covers something else is
# worse than no export — somebody will put it in a deck.
#
# Created and closed are counted separately and never added. A ticket raised in
# the period and closed after it is one of each, and a single "requests" column
# would hide which.
def _dash_breakdown(scoped: pd.DataFrame, closed_in: pd.DataFrame,
                    col: str, label: str) -> pd.DataFrame:
    # Named up front so an empty result still has its shape. A date range with
    # nothing in it is an ordinary thing for somebody to pick, and it used to
    # take the whole export down with a KeyError on a column that was never
    # created.
    cols = [label, "Created", "Closed in period", "Still open",
            "Requesters", "Share of created %"]
    if col not in scoped.columns:
        return pd.DataFrame(columns=cols)
    created = scoped.groupby(col).size()
    closed = closed_in.groupby(col).size() if col in closed_in.columns else pd.Series(dtype=int)
    still_open = (scoped[scoped["is_active"]].groupby(col).size()
                  if "is_active" in scoped.columns else pd.Series(dtype=int))
    users = (scoped.groupby(col)["ticket_creator"].nunique()
             if "ticket_creator" in scoped.columns else pd.Series(dtype=int))
    total = int(created.sum()) or 1
    rows = []
    for name in sorted(set(created.index) | set(closed.index)):
        rows.append({
            label: str(name),
            "Created": int(created.get(name, 0)),
            "Closed in period": int(closed.get(name, 0)),
            "Still open": int(still_open.get(name, 0)),
            "Requesters": int(users.get(name, 0)),
            "Share of created %": round(int(created.get(name, 0)) / total * 100, 1),
        })
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows).sort_values("Created", ascending=False, ignore_index=True)


@app.get("/api/sessions/{sid}/dashboard-export")
def dashboard_export(sid: str, date_from: str = "", date_to: str = "",
                     assigned_to: str = "", team: str = "", area: str = "",
                     sub_category: str = ""):
    """Everything the Dashboard shows for the selected period, as one workbook."""
    df = _get_session(sid)
    base = _apply_dim_filters(df, assigned_to=assigned_to, team=team, area=area,
                              sub_category=sub_category)
    scoped = _filter_by_range(base, "created_date", date_from, date_to)

    # Closed inside the window, which is a different set from raised inside it.
    closed_in = base
    if "closed_date" in base.columns:
        closed_in = _filter_by_range(base.dropna(subset=["closed_date"]),
                                     "closed_date", date_from, date_to)
    else:
        closed_in = base.iloc[0:0]

    states = scoped["state"].value_counts() if "state" in scoped.columns else pd.Series(dtype=int)
    period = (f"{date_from or 'the first request'} to {date_to or 'the last'}")
    applied = ", ".join(f"{k} = {v}" for k, v in
                        (("Specialist", assigned_to), ("Frontline", team),
                         ("Area", area), ("Service", sub_category)) if v) or "none"

    summary = pd.DataFrame([{"Figure": k, "Value": v} for k, v in [
        ("Period", period),
        ("Filters applied", applied),
        ("Built", pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")),
        ("", ""),
        ("Requests created in period", int(len(scoped))),
        ("Requests closed in period", int(len(closed_in))),
        ("Net change", int(len(scoped)) - int(len(closed_in))),
        ("Still open, of those created", int(scoped["is_active"].sum())
         if "is_active" in scoped.columns else ""),
        ("", " "),
        ("Closed Completed", int(states.get("Closed Completed", 0))),
        ("Closed Rejected", int(states.get("Closed Rejected", 0))),
        ("Unique ticket numbers", int(scoped["ticket_number"].nunique())
         if "ticket_number" in scoped.columns else ""),
        ("Requesters", int(scoped["ticket_creator"].nunique())
         if "ticket_creator" in scoped.columns else ""),
        ("Frontlines", int(scoped["team"].nunique()) if "team" in scoped.columns else ""),
        ("Specialists", int(scoped["assigned_to"].nunique())
         if "assigned_to" in scoped.columns else ""),
        ("", "  "),
        ("Median days to close", round(float(
            (closed_in["closed_date"] - closed_in["created_date"]).dt.days.median()), 1)
         if len(closed_in) and "created_date" in closed_in.columns else ""),
        ("Closed against created %", round(len(closed_in) / len(scoped) * 100, 1)
         if len(scoped) else ""),
    ]])

    # Month by month: raised and finished, side by side.
    months = pd.DataFrame()
    if "created_date" in scoped.columns:
        made = scoped.groupby(scoped["created_date"].dt.strftime("%Y-%m")).size()
        done = (closed_in.groupby(closed_in["closed_date"].dt.strftime("%Y-%m")).size()
                if len(closed_in) else pd.Series(dtype=int))
        months = pd.DataFrame([{"Month": m, "Created": int(made.get(m, 0)),
                                "Closed": int(done.get(m, 0)),
                                "Net": int(made.get(m, 0)) - int(done.get(m, 0))}
                               for m in sorted(set(made.index) | set(done.index))])

    # ── Week by week, for a period too short for months to say anything ─────
    weeks = pd.DataFrame()
    if "created_date" in scoped.columns and len(scoped):
        wk = lambda d: d.dt.to_period("W").astype(str).str.slice(0, 10)   # noqa: E731
        made_w = scoped.groupby(wk(scoped["created_date"])).size()
        done_w = (closed_in.groupby(wk(closed_in["closed_date"])).size()
                  if len(closed_in) else pd.Series(dtype=int))
        weeks = pd.DataFrame([{"Week beginning": w, "Created": int(made_w.get(w, 0)),
                               "Closed": int(done_w.get(w, 0)),
                               "Net": int(made_w.get(w, 0)) - int(done_w.get(w, 0))}
                              for w in sorted(set(made_w.index) | set(done_w.index))])

    # ── Two crosstabs: who asks for what, and who handles what ──────────────
    def _matrix(row_col: str, label: str) -> pd.DataFrame:
        if not {row_col, "sub_category"} <= set(scoped.columns) or scoped.empty:
            return pd.DataFrame()
        m = pd.crosstab(scoped[row_col], scoped["sub_category"])
        m.insert(0, "Total", m.sum(axis=1))
        m = m.sort_values("Total", ascending=False)
        return m.rename_axis(label).reset_index()

    # ── SLA, per service ────────────────────────────────────────────────────
    sla = pd.DataFrame()
    if "sla_due_date" in scoped.columns and len(scoped):
        today = pd.Timestamp(date.today())
        w = scoped.copy()
        w["_end"] = w["closed_date"].fillna(today) if "closed_date" in w.columns else today
        w["_has_sla"] = w["sla_due_date"].notna()
        w["_late"] = w["_has_sla"] & (w["_end"] > w["sla_due_date"])
        w["_over"] = [(e - d).days if (pd.notna(d) and e > d) else 0
                      for e, d in zip(w["_end"], w["sla_due_date"])]
        g = w[w["_has_sla"]].groupby("sub_category") if "sub_category" in w.columns else None
        if g is not None:
            sla = pd.DataFrame([{
                "Service": str(k),
                "With an SLA": int(len(v)),
                "Met": int((~v["_late"]).sum()),
                "Breached": int(v["_late"].sum()),
                "Met %": round(float((~v["_late"]).mean() * 100), 1),
                "Avg days over, when late": round(float(v.loc[v["_late"], "_over"].mean()), 1)
                if v["_late"].any() else 0,
                "Worst days over": int(v["_over"].max()),
            } for k, v in g]).sort_values("Breached", ascending=False, ignore_index=True)

    # ── How long things took, and how old the open work is ──────────────────
    turnaround = pd.DataFrame()
    if len(closed_in) and {"created_date", "closed_date"} <= set(closed_in.columns):
        t = closed_in.copy()
        t["_days"] = (t["closed_date"] - t["created_date"]).dt.days
        if "sub_category" in t.columns:
            turnaround = pd.DataFrame([{
                "Service": str(k), "Closed": int(len(v)),
                "Median days": round(float(v["_days"].median()), 1),
                "Average days": round(float(v["_days"].mean()), 1),
                "Fastest": int(v["_days"].min()), "Slowest": int(v["_days"].max()),
            } for k, v in t.groupby("sub_category")]).sort_values(
                "Median days", ascending=False, ignore_index=True)

    bands = [("0–7 days", 0, 7), ("8–30 days", 8, 30),
             ("31–90 days", 31, 90), ("Over 90 days", 91, 10 ** 6)]
    age = pd.Series(dtype=float)
    if {"is_active", "created_date"} <= set(scoped.columns):
        op = scoped[scoped["is_active"]]
        if len(op):
            age = (pd.Timestamp(date.today()) - op["created_date"]).dt.days
    # The bands are always listed, zero-filled. A band missing because nothing
    # is open reads the same as a band somebody forgot to include.
    ageing = pd.DataFrame([{
        "Age": name,
        "Still open": int(((age >= lo) & (age <= hi)).sum()) if len(age) else 0,
    } for name, lo, hi in bands])

    # ── What the work is reckoned to have cost ──────────────────────────────
    effort = pd.DataFrame()
    if "est_hours" in scoped.columns and len(scoped):
        for col, label in (("sub_category", "Service"), ("assigned_to", "Specialist")):
            if col not in scoped.columns:
                continue
            part = pd.DataFrame([{
                "Grouped by": label, "Name": str(k), "Requests": int(len(v)),
                "Estimated hours": round(float(v["est_hours"].fillna(0).sum()), 1),
                "Estimated days": round(float(v["est_hours"].fillna(0).sum()) / 8, 1),
            } for k, v in scoped.groupby(col)])
            effort = pd.concat([effort, part.sort_values(
                "Estimated hours", ascending=False)], ignore_index=True)

    wanted = ["ticket_number", "short_description", "ticket_creator", "assigned_to",
              "team", "area", "sub_category", "state", "created_date", "closed_date",
              "sla_due_date", "est_hours"]
    tickets = scoped[[c for c in wanted if c in scoped.columns]].copy()
    tickets.columns = [c.replace("_", " ").title() for c in tickets.columns]

    sheets = [
        ("Summary", summary),
        ("By area", _dash_breakdown(scoped, closed_in, "area", "Area")),
        ("By frontline", _dash_breakdown(scoped, closed_in, "team", "Frontline")),
        ("By service", _dash_breakdown(scoped, closed_in, "sub_category", "Service")),
        ("By specialist", _dash_breakdown(scoped, closed_in, "assigned_to", "Specialist")),
        ("By requester", _dash_breakdown(scoped, closed_in, "ticket_creator", "Requester")),
        ("By state", states.rename_axis("State").reset_index(name="Requests")),
        ("By month", months),
        ("By week", weeks),
        ("Frontline x service", _matrix("team", "Frontline")),
        ("Specialist x service", _matrix("assigned_to", "Specialist")),
        ("SLA", sla),
        ("Turnaround", turnaround),
        ("Ageing of open work", ageing),
        ("Estimated effort", effort),
        ("Tickets", tickets),
    ]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="xlsxwriter",
                        datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as writer:
        book = writer.book
        head = book.add_format({"bold": True, "bg_color": "#1450f5", "font_color": "#ffffff",
                                "border": 0, "valign": "vcenter"})
        for name, frame in sheets:
            if frame is None or not len(frame.columns):
                frame = pd.DataFrame({"Nothing to report": [
                    "No rows for this period and these filters."]})
            elif not len(frame):
                frame = pd.DataFrame([{c: "" for c in frame.columns}])
                frame.iloc[0, 0] = "No rows for this period and these filters."
            frame.to_excel(writer, sheet_name=name, index=False, startrow=1, header=False)
            ws = writer.sheets[name]
            for i, col in enumerate(frame.columns):
                ws.write(0, i, str(col), head)
                # Wide enough for the content, capped so one long summary does
                # not push every other column off the screen.
                width = max(len(str(col)) + 2,
                            *(len(str(v)) + 2 for v in frame[col].head(200))) \
                    if len(frame) else len(str(col)) + 2
                ws.set_column(i, i, min(max(width, 10), 46))
            ws.freeze_panes(1, 0)
            if len(frame):
                ws.autofilter(0, 0, len(frame), max(len(frame.columns) - 1, 0))
    buf.seek(0)
    tag = (date_to or date_from or date.today().isoformat())[:10]
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="marketing-hub-dashboard-{tag}.xlsx"'})


@app.get("/api/sessions/{sid}/growth-forecast")
def growth_forecast(sid: str, growth: float = 10.0, base_year: Optional[int] = None,
                    target_year: Optional[int] = None, scope: Scope = Depends()):
    """Three years month by month, next year at a growth rate, and whether the
    people pointed at each service have the hours for it.

    The projection is deliberately the dullest one available: last year's month
    times a growth rate. It carries last year's seasonality, which is the only
    pattern three years of this data actually supports, and it does not pretend
    to a trend line through three points.

    Capacity is allocated by what each person actually worked on in the base
    year. Someone who spent 70% of their hours on Demand Engagement counts as
    70% of a person against Demand Engagement next year. That assumption is the
    whole model, and the page says so: if the team is reorganised, the split
    moves and this is worth nothing.
    """
    df = _apply_dim_filters(_get_session(sid), assigned_to=scope.assigned_to,
                            team=scope.team, area=scope.area,
                            sub_category=scope.sub_category)
    blank = {"years": [], "monthly": [], "year_totals": {}, "by_service": [],
             "capacity": {}, "seasonality": [], "users": {}, "yoy": []}
    if "created_date" not in df.columns:
        return blank
    base = df.dropna(subset=["created_date"]).copy()
    if base.empty:
        return blank
    base["year"] = base["created_date"].dt.year
    base["month"] = base["created_date"].dt.month
    base["service"] = _service_column(base) if "sub_category" in base.columns else None

    years = sorted(int(y) for y in base["year"].dropna().unique())
    if not years:
        return blank
    b_year = int(base_year) if base_year else years[-1]
    t_year = int(target_year) if target_year else b_year + 1
    factor = 1 + (growth / 100.0)

    MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    counts = base.groupby(["year", "month"]).size().to_dict()

    # The base year is almost always part-finished — the export stops at the
    # last sync — and projecting "last year plus ten percent" from a year that
    # has only nine months in it quietly plans for nine months of work. Any
    # month the base year has not reached is carried from the most recent year
    # that does have it, grown once for each year in between, and the row says
    # where it came from.
    monthly = []
    carried = 0
    for i, label in enumerate(MONTHS, start=1):
        row = {"month": label}
        for y in years:
            row[str(y)] = int(counts.get((y, i), 0))
        source, gap = None, 0
        for back, y in enumerate(range(b_year, min(years) - 1, -1)):
            if counts.get((y, i), 0):
                source, gap = y, back
                break
        if source is None:
            row["projected"] = 0
            row["from_year"] = None
        else:
            row["projected"] = int(round(counts[(source, i)] * (factor ** (gap + 1))))
            row["from_year"] = source
            if source != b_year:
                carried += 1
        monthly.append(row)

    base_complete = all(counts.get((b_year, i), 0) for i in range(1, 13))

    year_totals = {str(y): int((base["year"] == y).sum()) for y in years}
    year_totals["projected"] = sum(r["projected"] for r in monthly)

    # Year on year, so a 10% assumption can be read against what actually
    # happened rather than taken on faith.
    yoy = []
    for a, b in zip(years, years[1:]):
        before, after = year_totals[str(a)], year_totals[str(b)]
        yoy.append({"from": a, "to": b,
                    "pct": _safe_div(after - before, before, pct=True, nd=0)})
    yoy.append({"from": b_year, "to": t_year, "pct": round(growth, 1),
                "assumed": True})

    # Seasonality of the base year: which months run hot. A capacity plan that
    # only looks at the annual total misses that two months carry a sixth of
    # the work between them.
    base_months = [counts.get((b_year, i), 0) for i in range(1, 13)]
    base_total = sum(base_months) or 1
    seasonality = [
        {"month": MONTHS[i], "requests": base_months[i],
         "share_pct": round(base_months[i] / base_total * 100, 1),
         # 100 = an average month. 130 means that month runs a third hot.
         "index": round(base_months[i] / (base_total / 12) * 100) if base_total else 0}
        for i in range(12)
    ]

    users = {}
    if "ticket_creator" in base.columns:
        users = {str(y): int(base.loc[base["year"] == y, "ticket_creator"].nunique())
                 for y in years}

    # ── Demand next year, priced sub-service by sub-service ──────────────────
    # DEA is three offers at 20, 7.27 and 20 hours. Projecting the roll-up and
    # pricing it at a blend would be wrong the moment the mix moves, so each
    # sub-category is projected and priced on its own and then rolled up.
    # Each sub-service is projected month by month on the same carry-forward
    # rule as the table, so a part-finished base year does not shrink the
    # hours the same way it would shrink the ticket count.
    demand_hours, projected_tickets = {}, {}
    if "sub_category" in base.columns:
        sub_month = base.groupby(["sub_category", "year", "month"]).size().to_dict()
        subs = [str(x) for x in base["sub_category"].dropna().unique()]
        for sub in subs:
            service = "Demand Engagement Activations" if sub in DEMAND_ENGAGEMENT_SUBS \
                else sub
            if service not in BAU_SERVICES_DISPLAY:
                continue
            hours = hours_per_ticket(str(sub), t_year) or 0
            projected = 0.0
            for i in range(1, 13):
                for back, y in enumerate(range(b_year, min(years) - 1, -1)):
                    n = sub_month.get((sub, y, i), 0)
                    if n:
                        projected += n * (factor ** (back + 1))
                        break
            demand_hours[service] = demand_hours.get(service, 0.0) + projected * hours
            projected_tickets[service] = projected_tickets.get(service, 0.0) + projected

    # ── Supply, allocated by what each person actually worked on ─────────────
    people_hours: dict = {}
    if {"assigned_to", "est_hours"} <= set(base.columns):
        worked = base[(base["year"] == b_year)].dropna(subset=["assigned_to"])
        for (who, service), hrs in worked.groupby(["assigned_to", "service"])["est_hours"] \
                .sum().items():
            people_hours.setdefault(str(who), {})[str(service)] = float(hrs or 0)

    per_day = productive_hours_per_day()
    wd = UTILISATION_SETTINGS.get("working_days") or {}
    people = []
    service_capacity: dict = {}
    for who, mix in sorted(people_hours.items()):
        days = (wd.get(str(t_year)) or {}).get(who)
        assumed = False
        if not days:
            days = (wd.get(str(b_year)) or {}).get(who)
            assumed = days is not None
        if not days:
            people.append({"name": who, "days": None, "hours": None, "assumed": False})
            continue
        hours = float(days) * per_day
        people.append({"name": who, "days": float(days), "hours": round(hours, 1),
                       "assumed": assumed})
        total_mix = sum(mix.values()) or 1
        for service, h in mix.items():
            service_capacity[service] = service_capacity.get(service, 0.0) \
                + hours * (h / total_mix)

    by_service = []
    for service in BAU_SERVICES_DISPLAY:
        per_year = {str(y): int(((base["year"] == y) & (base["service"] == service)).sum())
                    for y in years}
        dem = demand_hours.get(service)
        cap = service_capacity.get(service)
        ratio = _safe_div(dem, cap, pct=True, nd=0) if (dem and cap) else None
        row = {
            "service": service,
            "short": SERVICE_ABBREV.get(service, service),
            **per_year,
            "projected": int(round(projected_tickets.get(service, 0))),
            "demand_hours": round(dem, 1) if dem else 0.0,
            "capacity_hours": round(cap, 1) if cap else None,
            "ratio_pct": ratio,
            "verdict": _verdict(ratio),
        }
        prev = per_year.get(str(b_year - 1))
        row["yoy_pct"] = _safe_div(per_year.get(str(b_year), 0) - (prev or 0), prev,
                                   pct=True, nd=0) if prev else None
        by_service.append(row)

    total_demand = round(sum(demand_hours.values()), 1)
    total_capacity = round(sum(p["hours"] or 0 for p in people), 1)
    overall = _safe_div(total_demand, total_capacity, pct=True, nd=0) \
        if total_capacity else None
    shortfall = round(total_demand - total_capacity, 1)
    # A whole person, at the same productivity and a typical year's days.
    typical_days = max((p["days"] or 0) for p in people) if people else 0
    one_person = typical_days * per_day
    return _json_safe({
        "years": years,
        "base_year": b_year,
        "base_year_complete": bool(base_complete),
        "months_carried": carried,
        "target_year": t_year,
        "growth_pct": growth,
        "monthly": monthly,
        "year_totals": year_totals,
        "yoy": yoy,
        "seasonality": seasonality,
        "users": users,
        "by_service": by_service,
        "capacity": {
            "productive_hours_per_day": per_day,
            "people": people,
            "people_without_days": [p["name"] for p in people if p["days"] is None],
            "assumed_from_base": [p["name"] for p in people if p.get("assumed")],
            "total_demand_hours": total_demand,
            "total_capacity_hours": total_capacity,
            "ratio_pct": overall,
            "verdict": _verdict(overall),
            "shortfall_hours": shortfall,
            "people_needed": round(shortfall / one_person, 1)
            if one_person and shortfall > 0 else 0,
            "bands": CAPACITY_BANDS,
        },
    })


# ── One screen's worth of volume, for the 3D board ────────────────────────────

@app.get("/api/sessions/{sid}/kpi-3d")
def kpi_3d(sid: str, months: int = 12, scope: Scope = Depends()):
    """Everything the 3D dashboard draws, in one call.

    The page is meant for a room, not a desk: it opens, it turns, and someone
    talks over it. Seven round trips would show it assembling itself in front
    of an audience, so the figures it needs are gathered here and sent at once.

    The grid is months across, areas deep, requests raised as height. Months
    are the full set between the first and last request rather than the months
    that happen to have data, because a gap in the middle of a 3D field has to
    be a hole in the landscape, not a missing column that silently shortens
    the axis.
    """
    df = _scoped(sid, scope)
    blank = {"months": [], "areas": [], "grid": [], "max": 0, "headline": {},
             "trend": [], "services": []}
    if "created_date" not in df.columns:
        return blank
    base = df.dropna(subset=["created_date"]).copy()
    if base.empty:
        return blank
    if "area" in base.columns:
        base["area"] = base["area"].map(lambda a: AREA_RENAME.get(a, a) if pd.notna(a) else a)

    period_end = pd.Timestamp(base["created_date"].max()).normalize()
    start = (period_end - pd.DateOffset(months=max(1, months) - 1)).replace(day=1)
    window = base[base["created_date"] >= start]

    month_index = pd.period_range(start=start.to_period("M"),
                                  end=period_end.to_period("M"), freq="M")
    month_labels = [{"key": str(m), "label": m.strftime("%b"),
                     "year": m.strftime("%Y")} for m in month_index]

    areas = ([a for a in sorted(window["area"].dropna().unique())]
             if "area" in window.columns else [])

    grid, highest = [], 0
    if areas:
        window = window.copy()
        window["month"] = window["created_date"].dt.to_period("M")
        counts = window.groupby(["month", "area"]).size().to_dict()
        for mi, m in enumerate(month_index):
            for ai, area in enumerate(areas):
                n = int(counts.get((m, area), 0))
                highest = max(highest, n)
                grid.append({"m": mi, "a": ai, "n": n})

    # The trend line beneath the field: raised and closed per month, so the
    # gap between them is visible as the backlog growing or draining.
    trend = []
    for m in month_index:
        raised = int((window["month"] == m).sum()) if "month" in window.columns else 0
        closed = 0
        if "closed_date" in base.columns:
            closed = int((base["closed_date"].dropna().dt.to_period("M") == m).sum())
        trend.append({"key": str(m), "label": m.strftime("%b"),
                      "raised": raised, "closed": closed})

    services = []
    if "sub_category" in window.columns and not window.empty:
        svc = window.copy()
        svc["service"] = _service_column(svc)
        for name, n in svc["service"].value_counts().items():
            if name in BAU_SERVICES_DISPLAY:
                services.append({"service": str(name),
                                 "short": SERVICE_ABBREV.get(name, str(name)),
                                 "count": int(n)})

    open_now = base[~base["state"].isin(EXCLUDED_STATES)] if "state" in base.columns \
        else base.iloc[0:0]
    # period_end is a date at midnight; a ticket raised at nine that morning is
    # nine hours "after" it and came out as minus one day old. Both sides are
    # normalised to the day before subtracting.
    ages = ((pd.Timestamp(period_end) - open_now["created_date"].dt.normalize()).dt.days
            if not open_now.empty else pd.Series(dtype=float))
    closed_in_window = 0
    if "closed_date" in base.columns:
        closed_in_window = int((base["closed_date"].dropna() >= start).sum())

    # ── The four questions a leadership room actually asks ───────────────────
    # Is the backlog growing, which area is driving the change, how long does
    # each service take, and what has been sitting open too long. All four are
    # the same frame read differently, so they are answered here rather than
    # left to the page to re-derive and get subtly out of step.

    # The window immediately before this one, same length, so every figure can
    # carry a delta. A period with no history behind it says so rather than
    # comparing itself with nothing and reporting a rise.
    prev_start = (start - pd.DateOffset(months=len(month_index))).replace(day=1)
    prev = base[(base["created_date"] >= prev_start) & (base["created_date"] < start)]
    prev_closed = 0
    if "closed_date" in base.columns:
        prev_closed = int(((base["closed_date"].dropna() >= prev_start)
                           & (base["closed_date"].dropna() < start)).sum())
    has_history = pd.Timestamp(base["created_date"].min()) < start

    def _area_counts(frame):
        if "area" not in frame.columns or frame.empty:
            return {}
        return {str(k): int(v) for k, v in frame["area"].dropna().value_counts().items()}

    now_by_area, prev_by_area = _area_counts(window), _area_counts(prev)
    by_area = sorted(
        ({"area": a,
          "requests": now_by_area.get(a, 0),
          "previous": prev_by_area.get(a, 0),
          "delta": now_by_area.get(a, 0) - prev_by_area.get(a, 0)}
         for a in set(now_by_area) | set(prev_by_area)),
        key=lambda r: -abs(r["delta"]),
    )

    # Median calendar days to close, per service, over what closed in the
    # window. Calendar rather than working days: this is the figure the page
    # already shows elsewhere, and two medians of different kinds under one
    # name is how a dashboard starts lying.
    service_close_days = []
    if {"closed_date", "sub_category"} <= set(base.columns):
        done = base.dropna(subset=["closed_date"])
        done = done[done["closed_date"] >= start].copy()
        if not done.empty:
            done["service"] = _service_column(done)
            for name in BAU_SERVICES_DISPLAY:
                rows_ = done[done["service"] == name]
                if rows_.empty:
                    continue
                days = ((rows_["closed_date"] - rows_["created_date"]).dt.total_seconds()
                        / 86400.0)
                days = days[days >= 0]
                service_close_days.append({
                    "service": name,
                    "short": SERVICE_ABBREV.get(name, name),
                    "median_days": round(float(days.median()), 1) if len(days) else None,
                    "closed": int(len(rows_)),
                })

    # What has been open more than thirty days, by area. The count is the
    # question; the oldest of them is the one somebody has to answer for.
    oldest_open = []
    if not open_now.empty and "area" in open_now.columns:
        aged = open_now.copy()
        aged["age"] = (pd.Timestamp(period_end)
                       - aged["created_date"].dt.normalize()).dt.days
        stale = aged[aged["age"] > 30]
        for a, grp in stale.groupby(stale["area"].fillna(UNASSIGNED)):
            oldest_open.append({"area": str(a), "count": int(len(grp)),
                                "oldest_days": int(grp["age"].max())})
        oldest_open.sort(key=lambda r: -r["count"])

    return _json_safe({
        "months": month_labels,
        "areas": areas,
        "grid": grid,
        "max": highest,
        "trend": trend,
        "services": services,
        "by_area": by_area,
        "service_close_days": service_close_days,
        "oldest_open": oldest_open,
        "previous": {
            "has_history": bool(has_history),
            "requests": int(len(prev)),
            "closed": prev_closed,
            "users": int(prev["ticket_creator"].nunique())
            if "ticket_creator" in prev.columns and not prev.empty else 0,
            "window_start": prev_start.date().isoformat(),
        },
        "headline": {
            "requests": int(len(window)),
            "closed": closed_in_window,
            "open": int(len(open_now)),
            "median_open_age": round(float(ages.median()), 0) if len(ages) else None,
            "users": int(window["ticket_creator"].nunique())
            if "ticket_creator" in window.columns else 0,
            "period_end": period_end.date().isoformat(),
            "window_start": start.date().isoformat(),
            "months_shown": len(month_index),
        },
    })


def _service_utility(scoped: pd.DataFrame, users: list, period_end,
                     items: Optional[list] = None, by_column: str = "service") -> list:
    """Per service: how many of the user base have ever asked for it, and how
    recently — plus, by name, the ones who never have.

    The denominator is every user in scope, not the users of that service, so
    the rate answers "how far has this service reached" rather than "how busy
    is it". Active/Regular/Dormant are measured on the user's last request FOR
    THAT SERVICE: someone raising weekly WCM tickets is not an active user of
    Graphic Design because they tried it once a year ago.

    `by_column="sub_category"` with `items` set asks the same question of the
    three services inside the Demand Engagement roll-up. They are separate
    offers with separate audiences — the roll-up's reach is the union of
    theirs, and the union cannot show which of the three is the one nobody
    takes up.
    """
    if "sub_category" not in scoped.columns or not users:
        return []
    frame = scoped.dropna(subset=["sub_category"]).copy()
    frame["service"] = _service_column(frame)
    if by_column != "service":
        frame["service"] = frame[by_column]

    # Every user's requests split by service, so a user who has never asked for
    # one service can be shown what they did ask for instead. A bare total says
    # they are active somewhere; this says where, which is what makes the list
    # worth acting on.
    spread: dict = {}
    for (person, service), n in frame.groupby(["ticket_creator", "service"]).size().items():
        spread.setdefault(str(person), {})[service] = int(n)

    def by_service(name: str, first: str) -> list:
        """The user's counts, the service they have not used leading at zero."""
        mine = spread.get(name, {})
        order = [first] + [s for s in BAU_SERVICES_DISPLAY if s != first]
        return [{"service": s, "short": SERVICE_ABBREV.get(s, s), "count": mine.get(s, 0)}
                for s in order]

    # Used means used INSIDE the selected period, so recency comes from the
    # window like the counts beside it. It used to come from everything up to
    # the end date, which meant somebody who raised a service in 2025 and
    # nothing since still counted as a user of it under a 2026 filter — shown
    # as Dormant, but inside the numerator all the same. The rate then read as
    # this period's reach while being the reach of all time.
    #
    # Active, Regular and Dormant still work: they are measured from the last
    # request in the window against the period end, so somebody who came once
    # in January of a full-year window is Dormant in December.
    recency_frame = frame

    out = []
    for service in (items or BAU_SERVICES_DISPLAY):
        rows = frame[frame["service"] == service]
        recent = recency_frame[recency_frame["service"] == service]
        last_by_user = (recent.groupby("ticket_creator")["created_date"].max().to_dict()
                        if not recent.empty else {})
        counts = (rows.groupby("ticket_creator").size().to_dict() if not rows.empty else {})

        buckets = {"active": [], "regular": [], "dormant": []}
        never = []
        for u in users:
            last = last_by_user.get(u["user"])
            if last is None or pd.isna(last):
                never.append({**u, "service_count": 0,
                              "by_service": by_service(u["user"], service)})
                continue
            days = int((period_end - pd.Timestamp(last).normalize()).days)
            entry = {**u, "service_count": int(counts.get(u["user"], 0)),
                     "days_since_service": days}
            key = ("active" if days <= LIFECYCLE_ACTIVE_MAX
                   else "regular" if days <= LIFECYCLE_REGULAR_MAX else "dormant")
            buckets[key].append(entry)

        used = len(users) - len(never)
        out.append({
            "service": service,
            "short": SERVICE_ABBREV.get(service, service),
            "total_users": len(users),
            "users_used": used,
            "utility_rate_pct": _safe_div(used, len(users), pct=True, nd=0),
            "active": len(buckets["active"]),
            "regular": len(buckets["regular"]),
            "dormant": len(buckets["dormant"]),
            "requests": int(len(rows)),
            # Named, because "20 users have never touched this" is a list to
            # work through rather than a number to look at.
            "not_used": sorted(never, key=lambda u: (-u["count"], u["user"])),
        })
    return out


def _service_utility_fl(scoped: pd.DataFrame, period_end,
                        items: Optional[list] = None, by_column: str = "service") -> list:
    """The same reach question asked of frontlines instead of people.

    A service can look widely adopted because one busy frontline's whole team
    uses it, and thinly adopted because many frontlines send one person each.
    Counting frontlines rather than users separates those two, which is the
    reason this sits beside the per-user table rather than replacing it.

    Active/Regular/Dormant follow the frontline's last request for that
    service, on the same thresholds used everywhere else on the page.
    """
    if not {"sub_category", "team"} <= set(scoped.columns):
        return []
    frame = scoped.dropna(subset=["sub_category", "team"]).copy()
    frame["team"] = frame["team"].astype(str).str.strip()
    frame = frame[frame["team"] != ""]
    if frame.empty:
        return []
    frame["service"] = _service_column(frame)
    if by_column != "service":
        frame["service"] = frame[by_column]

    area_of = {}
    if "area" in frame.columns:
        for fl, grp in frame.groupby("team"):
            areas = grp["area"].dropna()
            area_of[fl] = str(areas.value_counts().index[0]) if len(areas) else UNASSIGNED
    # Hub functions are not frontlines, so they are not in the denominator —
    # the same rule the reach card and the breakdown table use.
    frontlines = sorted(fl for fl in frame["team"].unique()
                        if ua_config.is_frontline(fl, area_of.get(fl)))

    # The window, not all of history — see the note in _service_utility. This
    # also ends a state that could not be read: a frontline with pre-window
    # activity and nothing inside it was in `last` but had no rows, so it fell
    # through to "below the bar" and printed 0 requests from 0 users.
    recency_frame = frame

    out = []
    for service in (items or BAU_SERVICES_DISPLAY):
        rows = frame[frame["service"] == service]
        recent = recency_frame[recency_frame["service"] == service]
        last = recent.groupby("team")["created_date"].max().to_dict() if not recent.empty else {}
        counts = rows.groupby("team").size().to_dict() if not rows.empty else {}
        users = rows.groupby("team")["ticket_creator"].nunique().to_dict() if not rows.empty else {}

        # A frontline counts as using a service only once it clears a bar:
        # one person raising one ticket is a trial, not adoption, and counting
        # it made the frontline reach figures read far higher than the estate
        # behaves.
        service_users = (rows.groupby("team")["ticket_creator"].nunique().to_dict()
                         if not rows.empty else {})
        service_counts = rows.groupby("team").size().to_dict() if not rows.empty else {}

        def _clears_bar(fl: str) -> bool:
            return (service_users.get(fl, 0) >= ua_config.FRONTLINE_USES_SERVICE_MIN_USERS
                    or service_counts.get(fl, 0) >= ua_config.FRONTLINE_USES_SERVICE_MIN_REQUESTS)

        buckets = {"active": 0, "regular": 0, "dormant": 0}
        never = []
        below = []
        for fl in frontlines:
            if fl in last and not _clears_bar(fl):
                below.append({"frontline": fl, "area": area_of.get(fl, UNASSIGNED),
                              "requests": int(service_counts.get(fl, 0)),
                              "users": int(service_users.get(fl, 0)),
                              "total_requests": int((frame["team"] == fl).sum())})
                continue
            if fl not in last:
                never.append({"frontline": fl, "area": area_of.get(fl, UNASSIGNED),
                              "requests": 0,
                              "total_requests": int((frame["team"] == fl).sum())})
                continue
            days = int((period_end - pd.Timestamp(last[fl]).normalize()).days)
            key = ("active" if days <= LIFECYCLE_ACTIVE_MAX
                   else "regular" if days <= LIFECYCLE_REGULAR_MAX else "dormant")
            buckets[key] += 1

        used = len(frontlines) - len(never) - len(below)
        out.append({
            "service": service,
            "short": SERVICE_ABBREV.get(service, service),
            "total_frontlines": len(frontlines),
            "frontlines_used": used,
            # Tried it, but below the bar. Listed apart from "never" because
            # the two are different conversations.
            "below_threshold": below,
            "utility_rate_pct": _safe_div(used, len(frontlines), pct=True, nd=0),
            "requests": int(len(rows)),
            "users": int(rows["ticket_creator"].nunique()) if not rows.empty else 0,
            **buckets,
            "not_used": sorted(never, key=lambda f: (-f["total_requests"], f["frontline"])),
        })
    return out


def _utility_per_frontline(scoped: pd.DataFrame) -> dict:
    """Each service's utility rate inside each frontline.

    The two tables above ask how far a service has spread across the user base
    and across the frontlines. This asks it one frontline at a time: of the
    people in this frontline who raise anything at all, what share have used
    this service. A frontline of five where four use WCM is 80%, whatever its
    request volume — so a small frontline that has taken up a service reads as
    well-covered rather than disappearing behind a big one.

    Services are the three the business offers rather than the five
    sub-categories, matching the other two utility tables.
    """
    blank = {"rows": [], "leader": None, "leader_pct": None, "services": []}
    if not {"sub_category", "team", "ticket_creator"} <= set(scoped.columns):
        return blank
    frame = scoped.dropna(subset=["sub_category", "team", "ticket_creator"]).copy()
    frame["team"] = frame["team"].astype(str).str.strip()
    frame = frame[frame["team"] != ""]
    if frame.empty:
        return blank
    frame["service"] = _service_column(frame)

    area_of = {}
    if "area" in frame.columns:
        for fl, grp in frame.groupby("team"):
            areas = grp["area"].dropna()
            area_of[fl] = str(areas.value_counts().index[0]) if len(areas) else UNASSIGNED

    # Everyone in the frontline who raised anything — the denominator, so the
    # rate is of the frontline's own people and not of the whole hub.
    people = frame.groupby("team")["ticket_creator"].nunique().to_dict()

    # One row per frontline, a column per service: the frontline is the thing
    # being judged, so it should be read across rather than hunted for three
    # times down a list grouped by service.
    used_by = {}
    requests_by = {}
    for service in BAU_SERVICES_DISPLAY:
        sub = frame[frame["service"] == service]
        used_by[service] = (sub.groupby("team")["ticket_creator"].nunique().to_dict()
                            if not sub.empty else {})
        requests_by[service] = sub.groupby("team").size().to_dict() if not sub.empty else {}

    rows = []
    for fl in sorted(people):
        total = people[fl]
        total_requests = int((frame["team"] == fl).sum())
        rates = {s: _safe_div(used_by[s].get(fl, 0), total, pct=True, nd=0)
                 for s in BAU_SERVICES_DISPLAY}
        # The same question asked of the frontline's requests rather than its
        # people: a service half the team has touched once is not the service
        # the frontline actually spends its demand on, and the two rates
        # together say which it is.
        request_rates = {s: _safe_div(requests_by[s].get(fl, 0), total_requests, pct=True, nd=0)
                         for s in BAU_SERVICES_DISPLAY}
        # The same mix weighted by estimated effort. A frontline whose requests
        # are 90% WCM can still spend most of its hours on Demand Creation,
        # and the ticket mix alone hides that entirely.
        fl_hours = float(frame.loc[frame["team"] == fl, "est_hours"].sum()) \
            if "est_hours" in frame.columns else 0.0
        hours_rates = {
            s: _safe_div(float(frame.loc[(frame["team"] == fl) & (frame["service"] == s),
                                         "est_hours"].sum()), fl_hours, pct=True, nd=0)
            if fl_hours else None
            for s in BAU_SERVICES_DISPLAY
        }
        rows.append({
            "frontline": fl,
            "area": area_of.get(fl, UNASSIGNED),
            "users": int(total),
            "requests": total_requests,
            "rates": rates,
            "request_rates": request_rates,
            "hours_rates": hours_rates,
            "est_hours": round(fl_hours, 1),
            "est_hours_per_user": _safe_div(fl_hours, total),
            "service_hours": {
                s: round(float(frame.loc[(frame["team"] == fl) & (frame["service"] == s),
                                         "est_hours"].sum()), 1)
                if "est_hours" in frame.columns else 0.0
                for s in BAU_SERVICES_DISPLAY
            },
            "users_used": {s: int(used_by[s].get(fl, 0)) for s in BAU_SERVICES_DISPLAY},
            "service_requests": {s: int(requests_by[s].get(fl, 0)) for s in BAU_SERVICES_DISPLAY},
            # The frontline's own coverage across everything on offer, which is
            # what orders the table and names the one at the top of the card.
            "average_pct": round(sum(rates[s] or 0 for s in BAU_SERVICES_DISPLAY)
                                 / len(BAU_SERVICES_DISPLAY)),
        })

    rows.sort(key=lambda r: (-r["average_pct"], -r["users"], r["frontline"]))
    best = rows[0] if rows else None
    return {
        "rows": rows,
        "leader": best["frontline"] if best else None,
        "leader_pct": best["average_pct"] if best else None,
        "services": [{"name": s, "short": SERVICE_ABBREV.get(s, s)} for s in BAU_SERVICES_DISPLAY],
    }


def _service_utility_merged(scoped: pd.DataFrame, users: list, period_end) -> list:
    """One row per service, with both denominators side by side.

    Reach across people and reach across frontlines are the same question
    asked of two populations, and reading them as two tables meant looking up
    the same service twice to compare them. They are zipped here rather than
    computed afresh, so each half keeps the definition it already had.

    Demand Engagement Activations carries its three sub-services as child rows
    answering the same two questions of themselves. The roll-up's reach is the
    union of theirs, and a union cannot show which of the three is the one
    nobody has taken up: a frontline that uses Email every week makes the
    parent look adopted while Retention sits untouched.
    """
    by_user = {r["service"]: r for r in _service_utility(scoped, users, period_end)}
    by_fl = {r["service"]: r for r in _service_utility_fl(scoped, period_end)}
    kids = sorted(DEMAND_ENGAGEMENT_SUBS)
    kid_by_user = {r["service"]: r for r in _service_utility(
        scoped, users, period_end, items=kids, by_column="sub_category")}
    kid_by_fl = {r["service"]: r for r in _service_utility_fl(
        scoped, period_end, items=kids, by_column="sub_category")}

    def row(name: str, u: Optional[dict], f: Optional[dict]) -> dict:
        return {
            "service": name,
            "short": SERVICE_ABBREV.get(name, name),
            "requests": (u or f or {}).get("requests", 0),
            "users": {
                "total": u["total_users"] if u else 0,
                "used": u["users_used"] if u else 0,
                "rate_pct": u["utility_rate_pct"] if u else None,
                "active": u["active"] if u else 0,
                "regular": u["regular"] if u else 0,
                "dormant": u["dormant"] if u else 0,
                "not_used": u["not_used"] if u else [],
            },
            "frontlines": {
                "total": f["total_frontlines"] if f else 0,
                "used": f["frontlines_used"] if f else 0,
                "rate_pct": f["utility_rate_pct"] if f else None,
                "active": f["active"] if f else 0,
                "regular": f["regular"] if f else 0,
                "dormant": f["dormant"] if f else 0,
                "not_used": f["not_used"] if f else [],
                # Tried it but below the adoption bar — a different
                # conversation from one that never asked at all.
                "below_threshold": f.get("below_threshold", []) if f else [],
            },
        }

    out = []
    for service in BAU_SERVICES_DISPLAY:
        u, f = by_user.get(service), by_fl.get(service)
        if not u and not f:
            continue
        parent = row(service, u, f)
        parent["sub_services"] = [
            row(child, kid_by_user.get(child), kid_by_fl.get(child))
            for child in kids
        ] if service == "Demand Engagement Activations" else []
        out.append(parent)
    return out


def _hours_of(frame: pd.DataFrame) -> float:
    """Summed estimated hours, 0 when nothing is priced."""
    if "est_hours" not in frame.columns:
        return 0.0
    return round(float(frame["est_hours"].sum(skipna=True) or 0), 1)


def _available_hours(date_from, date_to, period_end, earliest) -> tuple:
    """Working hours in the window, and the days behind them.

    Full-time, no leave: the export carries no absence, part-time pattern or
    public-holiday-per-person data, so this is the hours a person would have if
    they worked every working day of the window. A utilisation figure built on
    it reads high for anyone who took leave, which is why the page says so
    rather than presenting it as a measured capacity.

    TODO: an HR feed of leave and contracted hours would replace the
    assumption. The attendance tracker already records daily presence — joining
    it on the specialist name would get most of the way there.
    """
    start = pd.Timestamp(date_from).normalize() if date_from else earliest
    end = pd.Timestamp(date_to).normalize() if date_to else period_end
    if pd.isna(start) or pd.isna(end) or end < start:
        return 0, 0.0
    days = int(np.busday_count(np.datetime64(start.date(), "D"),
                               np.datetime64(end.date(), "D") + 1,
                               holidays=_HOLIDAY_DATES))
    return days, round(days * ua_config.HOURS_PER_DAY, 1)


def _capacity_of(grp: pd.DataFrame, closed_frame, name,
                 available_hours: float, working_days: int) -> dict:
    """What a specialist got out of the door, against the hours they had.

    Not shown on the page any more — the columns came off on 15 October — but
    computed and carried in the payload, because the sums are tested and
    putting them back is then a question of labels rather than arithmetic.

    Hours are credited when a ticket closes, not when it is raised: "closed in
    the window" is not "created in the window and since closed", and a ticket
    raised in March and finished in September is September's delivery.
    """
    closed = grp.dropna(subset=["closed_date"]) if "closed_date" in grp.columns \
        else grp.iloc[0:0]
    median_days = None
    if not closed.empty:
        days = (pd.to_datetime(closed["closed_date"])
                - pd.to_datetime(closed["created_date"])).dt.total_seconds() / 86400.0
        days = days[days >= 0]
        median_days = round(float(days.median()), 1) if len(days) else None

    if ua_config.UTILISATION_BASIS == "closed" and closed_frame is not None:
        delivered = closed_frame[closed_frame["assigned_to"] == name] \
            if "assigned_to" in closed_frame.columns else closed_frame.iloc[0:0]
    else:
        delivered = grp
    delivered_hours = _hours_of(delivered)
    return {
        "delivered_hours": delivered_hours,
        "delivered_tickets": int(len(delivered)),
        "available_hours": available_hours,
        "working_days": working_days,
        # Not capped. Over 100% means the estimates are too high for this
        # person's mix, or they are genuinely overloaded, and flattening it to
        # 100 hides both.
        "capacity_pct": _safe_div(delivered_hours, available_hours,
                                  pct=True, nd=0) if available_hours else None,
        "median_days_to_close": median_days,
        "closed": int(len(closed)),
        "open_backlog": (int((~grp["state"].isin(EXCLUDED_STATES)).sum())
                         if "state" in grp.columns else None),
    }


def _utilisation_of(grp: pd.DataFrame, name: str, window: Optional[tuple]) -> dict:
    """One specialist's utility rate — the capacity sheet's definition.

        allocated  = each finished ticket priced at its service's rate for the
                     year it closed in, in days of eight hours
        productive = the days they had, less holidays, less the cadence share,
                     less training
        utility    = allocated / productive

    This is deliberately the same arithmetic the Capacity tab runs, through
    the same two functions, because the two tables answer one question and a
    person who reads 92% on one page and 61% on the other cannot tell which to
    believe. Finished means whatever the capacity plan's closed states say —
    Closed Completed and Closed Rejected as it stands, a rejected ticket
    having consumed the time it took to reach the decision.

    The row's Requests column still counts everything raised, so the two
    differ by whatever is open; the page shows both rather than leaving the
    gap to be discovered.
    """
    states = _plan_closed_states()
    per_day = float(BANDWIDTH_HOURS_PER_DAY)
    blank = {"utility_pct": None, "hours_spent": 0.0, "days_spent": None,
             "available_days": None, "hours_per_day": per_day,
             "priced_tickets": 0, "counted_states": list(states)}
    if grp is None or grp.empty:
        return blank

    date_from, date_to, period_end, earliest = window or (None, None, None, None)
    avail = _plan_productive_days(name, date_from, date_to,
                                  fallback_start=earliest, fallback_end=period_end)

    done = grp
    if "state" in grp.columns:
        done = grp[grp["state"].isin(states)]
    if "closed_date" in done.columns:
        done = done.dropna(subset=["closed_date"])

    services = CAPACITY_PLAN.get("services") or []
    alloc = _plan_allocation(done, name, services, _plan_router(services),
                             (avail or {}).get("share") or {})
    days = round(sum(alloc["by_service"].values()), 1)
    productive = (avail or {}).get("productivity_days")

    return {
        "utility_pct": _safe_div(days, productive, pct=True, nd=0) if productive else None,
        "hours_spent": round(days * per_day, 1),
        "days_spent": days,
        "available_days": productive,
        "hours_per_day": per_day,
        "priced_tickets": int(len(done)),
        "counted_states": list(states),
        # What the denominator is made of, so the tooltip can say it rather
        # than leaving "available days" to be taken on trust. Prefixed because
        # the row this is spread into already carries a team-wide
        # "working_days" that means something else entirely.
        "basis_working_days": (avail or {}).get("working_days"),
        "basis_holidays": (avail or {}).get("holidays"),
        "basis_cadence_days": (avail or {}).get("cadence_days"),
        "basis_training_days": (avail or {}).get("training_days"),
        "by_service": alloc["by_service"],
        "manual": alloc["manual"],
        "manual_notes": alloc["manual_notes"],
    }


def _activity_groups(scoped: pd.DataFrame, available_hours: float = 0.0,
                     working_days: int = 0,
                     closed_frame: Optional[pd.DataFrame] = None,
                     window: Optional[tuple] = None) -> dict:
    """Area, frontline, service and specialist, each read the same way.

    The Feedback page answers "how is this group doing" four times over, one
    table per dimension, and the same four questions are worth asking of
    activity. Where Feedback shows its response rate and a rating per
    parameter, this shows the utility rate and the requests behind it, service
    by service.

    A group's utility rate is the average, across the services, of the share
    of that group's people who have used each one — the same definition the
    per-frontline card uses, so the two cannot disagree. A service row would
    make that circular (everyone in it has used it by definition), so a
    service's rate is its reach across the whole user base, and its second
    axis is area: for a service, where the demand came from is what is worth
    knowing.
    """
    blank = {"services": [], "areas": [], "by_area": [], "by_frontline": [],
             "by_service": [], "by_specialist": []}
    if "ticket_creator" not in scoped.columns or "sub_category" not in scoped.columns:
        return blank
    frame = scoped.dropna(subset=["ticket_creator", "sub_category"]).copy()
    if frame.empty:
        return blank
    frame["service"] = _service_column(frame)

    services = [s for s in BAU_SERVICES_DISPLAY if s in set(frame["service"])]
    areas = ([str(a) for a in sorted(frame["area"].dropna().unique())]
             if "area" in frame.columns else [])
    total_users = frame["ticket_creator"].nunique()
    # Share of volume needs two denominators: every request in the frame, and
    # every request of each service in it. Both are taken once, here, so every
    # row divides by the same thing.
    total_requests_all = int(len(frame))

    def build(col: str, split_on: str, keys: list) -> list:
        if col not in frame.columns:
            return []
        sub = frame.dropna(subset=[col]).copy()
        sub[col] = sub[col].astype(str).str.strip()
        sub = sub[sub[col] != ""]
        if sub.empty:
            return []
        out = []
        for name, grp in sub.groupby(col):
            users = grp["ticket_creator"].nunique()
            counts = grp.groupby(split_on).size().to_dict() if split_on in grp.columns else {}

            # A specialist's row is read like every other: the utility rate
            # is the people who came to them and the services those people
            # use. It is not a measure of the specialist's own coverage, and
            # the page has never claimed it is.
            #
            # The capacity figures are computed below and kept in the payload,
            # but no longer shown: hours delivered over hours available rests
            # on an availability nobody has the data for.
            # The split cells as a share of their own column: this area's WCM
            # requests over every WCM request. Each column then adds up to
            # 100% across the rows, which is what makes two rows comparable —
            # a count tells you EUR is busy, a share tells you how much of a
            # service EUR is.
            key_totals = (frame.groupby(split_on).size().to_dict()
                          if split_on in frame.columns else {})
            key_hours = ({str(k): float(v) for k, v in
                          frame.groupby(split_on)["est_hours"].sum().to_dict().items()}
                         if split_on in frame.columns and "est_hours" in frame.columns
                         else {})

            spent = None
            if col == "assigned_to":
                # A specialist is measured on their own time, not on their
                # requesters' habits. The sum the team keeps by hand: the
                # tickets they handled, priced at the hours that service cost
                # in the year it was raised, turned into days at the agreed
                # productivity, over the working days they actually had.
                spent = _utilisation_of(grp, str(name), window)
                utility = spent["utility_pct"]
            else:
                # Share of all the requests in view. It used to be the average,
                # across the services, of the share of this group's users who
                # had used each one — which on a team assigned by service was
                # mostly a restatement of who handles what, and which capped a
                # single-service group at a third however busy it was.
                utility = _safe_div(len(grp), total_requests_all, pct=True, nd=0)
            out.append({
                "name": str(name),
                "users": int(users),
                "requests": int(len(grp)),
                "utility_pct": utility,
                # Breadth says how many of them touched a service; this says
                # how hard they lean on it. A group can be wide and shallow.
                "requests_per_user": _safe_div(len(grp), users),
                # Estimated, never logged: the hours are a standard per-ticket
                # figure from Rates & SLA, so this is what the work was planned
                # to cost, not what it took.
                "est_hours": _hours_of(grp),
                "est_hours_per_user": _safe_div(_hours_of(grp), users),
                # Shown, but marked: a hub function's row is not a market's
                # performance and should not be read as one.
                "is_frontline": (ua_config.is_frontline(
                    name,
                    str(grp["area"].dropna().value_counts().index[0])
                    if "area" in grp.columns and grp["area"].notna().any() else None)
                    if col == "team" else True),
                "breakdown": {str(k): int(counts.get(k, 0)) for k in keys},
                "breakdown_hours": {
                    str(k): round(float(grp.loc[grp[split_on] == k, "est_hours"].sum()), 1)
                    if split_on in grp.columns and "est_hours" in grp.columns else 0.0
                    for k in keys
                },
                # The same two splits as a share of each column's own total.
                "breakdown_pct": {
                    str(k): _safe_div(int(counts.get(k, 0)), int(key_totals.get(k, 0)),
                                      pct=True, nd=0)
                    for k in keys
                },
                "breakdown_hours_pct": {
                    str(k): _safe_div(
                        float(grp.loc[grp[split_on] == k, "est_hours"].sum())
                        if split_on in grp.columns and "est_hours" in grp.columns else 0.0,
                        key_hours.get(str(k), 0.0), pct=True, nd=0)
                    for k in keys
                },
                **(spent or {}),
            })
            if col == "assigned_to":
                out[-1].update(_capacity_of(grp, closed_frame, name,
                                            available_hours, working_days))
        return sorted(out, key=lambda r: (-r["requests"], r["name"]))

    return {
        "services": [{"name": s, "short": SERVICE_ABBREV.get(s, s)} for s in services],
        "areas": areas,
        "by_area":       build("area", "service", services),
        "by_frontline":  build("team", "service", services),
        "by_specialist": build("assigned_to", "service", services),
        "by_service":    build("service", "area", areas),
    }


def _service_adoption(scoped: pd.DataFrame, period_end,
                      as_of: Optional[pd.DataFrame] = None) -> dict:
    """Frontline against service: who is using what, and who has stopped.

    A cell is one frontline's use of one service. It is Not used when the
    frontline has never raised that request, Dormant when its last one was more
    than ninety days before the end of the range, and otherwise Top or Regular
    depending on whether it raises as much as the busiest quarter of the
    frontlines still using it.
    """
    blank = {"services": [], "areas": [], "grid": {}, "rows": [], "totals": [], "bands": []}
    if not {"sub_category", "team"} <= set(scoped.columns):
        return blank
    frame = scoped.dropna(subset=["sub_category", "team"]).copy()
    frame["team"] = frame["team"].astype(str).str.strip()
    frame = frame[frame["team"] != ""]
    if frame.empty:
        return blank

    area_of = {}
    if "area" in frame.columns:
        for fl, grp in frame.groupby("team"):
            areas = grp["area"].dropna()
            area_of[fl] = str(areas.value_counts().index[0]) if len(areas) else UNASSIGNED

    services = [s for s in CANONICAL_SERVICES if s in set(frame["sub_category"])]
    frontlines = sorted(frame["team"].unique(), key=lambda f: (area_of.get(f, UNASSIGNED), f))

    # Same split as everywhere else: the number in a cell is the window's, the
    # Dormant/Top judgement behind it is as of the window's end.
    recency_frame = frame
    if as_of is not None and not as_of.empty and {"sub_category", "team"} <= set(as_of.columns):
        recency_frame = as_of.dropna(subset=["sub_category", "team"]).copy()
        recency_frame["team"] = recency_frame["team"].astype(str).str.strip()
        recency_frame = recency_frame[recency_frame["team"] != ""]

    grid: dict = {}
    totals = []
    for service in services:
        rows = frame[frame["sub_category"] == service]
        recent = recency_frame[recency_frame["sub_category"] == service]
        counts = rows.groupby("team").size().to_dict()
        last = recent.groupby("team")["created_date"].max().to_dict() if not recent.empty else {}
        users = rows.groupby("team")["ticket_creator"].nunique().to_dict()

        # Who is behind each cell. A number on a heat map invites the question
        # "which of my people is that?", and the answer is already in hand here.
        people: dict = {}
        per_user = rows.groupby(["team", "ticket_creator"])["created_date"].agg(["size", "max"])
        # (size from the window; max is the window's too, and the popup labels
        #  it as such — a per-person as-of date would need its own join.)
        for (fl, person), row in per_user.iterrows():
            people.setdefault(fl, []).append({
                "user": str(person),
                "count": int(row["size"]),
                "days_since_last": int((period_end - pd.Timestamp(row["max"]).normalize()).days),
            })
        for fl in people:
            people[fl].sort(key=lambda u: (-u["count"], u["user"]))

        live = [c for fl, c in counts.items()
                if fl in last
                and (period_end - pd.Timestamp(last[fl]).normalize()).days <= LIFECYCLE_REGULAR_MAX]
        # A 75th percentile of three numbers is not a quartile, it is the
        # second-largest of them dressed as one. Below four users of a service
        # there is no top tier at all.
        cut = (float(pd.Series(live).quantile(TOP_FRONTLINE_QUANTILE))
               if len(live) >= 4 else None)

        tally = {"top": 0, "regular": 0, "dormant": 0, "none": 0}
        for fl in frontlines:
            count = int(counts.get(fl, 0))
            if not count or fl not in last:
                state, days = ("none", None) if not count else ("regular", None)
            else:
                days = int((period_end - pd.Timestamp(last[fl]).normalize()).days)
                if days > LIFECYCLE_REGULAR_MAX:
                    state = "dormant"
                elif cut is not None and count >= cut:
                    state = "top"
                else:
                    state = "regular"
            tally[state] += 1
            grid[f"{service}||{fl}"] = {
                "requests": count,
                "est_hours": round(float(rows.loc[rows["team"] == fl, "est_hours"].sum()), 1)
                if "est_hours" in rows.columns else 0.0,
                "users": int(users.get(fl, 0)),
                "days_since_last": days,
                "state": state,
                "user_list": people.get(fl, []),
            }
        totals.append({"service": service, "short": SERVICE_ABBREV.get(service, service),
                       "requests": int(len(rows)), **tally})

    # How dark a cell is drawn: the fixed bands in the config, so a cell of 40
    # requests keeps its shade whatever the filter. Three scales came before
    # this one — share of the busiest cell, equal slices of the range, ranks of
    # the distinct volumes — and each re-shaded the whole map when the
    # population moved, which makes two screenshots incomparable. A fixed scale
    # can leave part of the ramp unused on a small selection; that is the
    # honest picture of a small selection.
    #
    # The same cells are also banded per user, for the toggle: a big frontline
    # raising a lot is a different finding from a small one leaning hard on a
    # service, and only the per-user view separates them.
    spread: dict = {}
    busiest = max((c["requests"] for c in grid.values()), default=0)
    for cell in grid.values():
        cell["share_pct"] = (
            round(cell["requests"] / busiest * 100, 1) if busiest and cell["requests"] else 0.0
        )
        cell["band"] = ua_config.band_for(cell["requests"])
        per_user = (cell["requests"] / cell["users"]) if cell.get("users") else 0
        cell["requests_per_user"] = round(per_user, 1) if per_user else 0.0
        cell["band_per_user"] = ua_config.band_for(
            round(per_user) if per_user else 0, ua_config.HEATMAP_PER_USER_BANDS)
        # The same cell in estimated hours. Ten WCM tickets and ten Demand
        # Creation ones are the same square by count and four times apart by
        # effort, which is the reason this view exists.
        hours = cell.get("est_hours") or 0
        cell["band_hours"] = ua_config.band_for(round(hours), ua_config.HEATMAP_HOUR_BANDS)
        hours_pu = (hours / cell["users"]) if cell.get("users") and hours else 0
        cell["est_hours_per_user"] = round(hours_pu, 1) if hours_pu else 0.0
        cell["band_hours_per_user"] = ua_config.band_for(
            round(hours_pu), ua_config.HEATMAP_HOUR_BANDS)
        if cell["requests"]:
            spread.setdefault(cell["band"], []).append(cell["requests"])

    bands = []
    for b, (floor, ceiling) in enumerate(ua_config.HEATMAP_BANDS, start=1):
        mine = spread.get(b, [])
        bands.append({
            "band": b,
            "cells": len(mine),
            "from": floor,
            "to": ceiling,
            "label": ua_config.HEATMAP_BAND_LABELS[b - 1],
            "min": min(mine) if mine else None,
            "max": max(mine) if mine else None,
        })

    # One row per frontline, read like the user list: totals first, then a
    # column per service.
    rows_out = []
    for fl in frontlines:
        sub = frame[frame["team"] == fl]
        last_ts = sub["created_date"].max()
        days = int((period_end - pd.Timestamp(last_ts).normalize()).days)
        breakdown = {s: grid[f"{s}||{fl}"]["requests"] for s in services}
        used = sum(1 for s in services if breakdown[s])
        rows_out.append({
            "frontline": fl,
            "area": area_of.get(fl, UNASSIGNED),
            "requests": int(len(sub)),
            "users": int(sub["ticket_creator"].nunique()),
            "last_request_date": pd.Timestamp(last_ts).date().isoformat() if pd.notna(last_ts) else None,
            "days_since_last": days,
            "services_used": used,
            "services_offered": len(services),
            # The map lists five sub-categories where the tables show three
            # offers, so "4 of 5" here meant something different from "2 of 3"
            # there. The label follows the model rather than the row count.
            "adoption_pct": _safe_div(used, len(services), pct=True, nd=0),
            "services_label": ("Sub-services used" if ua_config.SERVICE_MODEL == 5
                               or len(services) > ua_config.SERVICE_MODEL
                               else "Services used"),
            "service_breakdown": breakdown,
            "service_states": {s: grid[f"{s}||{fl}"]["state"] for s in services},
            "service_shares": {s: grid[f"{s}||{fl}"]["share_pct"] for s in services},
            "service_bands":  {s: grid[f"{s}||{fl}"]["band"] for s in services},
            "service_bands_per_user": {s: grid[f"{s}||{fl}"]["band_per_user"] for s in services},
            "service_hours": {s: grid[f"{s}||{fl}"]["est_hours"] for s in services},
            "service_bands_hours": {s: grid[f"{s}||{fl}"]["band_hours"] for s in services},
            "service_bands_hours_per_user": {
                s: grid[f"{s}||{fl}"]["band_hours_per_user"] for s in services},
        })
    rows_out.sort(key=lambda r: (-r["services_used"], -r["requests"]))

    ordered_areas = []
    for fl in frontlines:
        a = area_of.get(fl, UNASSIGNED)
        if not ordered_areas or ordered_areas[-1]["area"] != a:
            ordered_areas.append({"area": a, "frontlines": []})
        ordered_areas[-1]["frontlines"].append(fl)

    return {
        "services": [{"name": s, "short": SERVICE_ABBREV.get(s, s)} for s in services],
        "areas": ordered_areas,
        "grid": grid,
        "rows": rows_out,
        "totals": totals,
        "bands": bands,
        "hour_band_labels": list(ua_config.HEATMAP_HOUR_LABELS),
    }


@app.get("/api/sessions/{sid}/user-metrics")
def user_metrics(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
    top_n:        int = 10,
):
    """Every box on the User Activity page, computed in one pass over the data.

    All recency buckets are measured from `period_end` — the END of the active
    date range, NOT today. Filtering to Jan–Mar makes "last 30 days" mean the
    final 30 days of March. period_end is deliberately derived from the date
    filter (falling back to the newest request in the whole session), so
    changing a dimension filter never shifts the recency windows underneath it.
    """
    df = _get_session(sid)

    def _dim_lists(src: pd.DataFrame):
        """Filter-bar options — always from the unfiltered session, so choosing
        one value never empties the other dropdowns."""
        def _u(col):
            if col not in src.columns:
                return []
            return sorted({str(v).strip() for v in src[col].dropna() if str(v).strip()})
        areas = sorted({AREA_RENAME.get(a, a) for a in _u("area")})
        services = _u("sub_category")
        if any(s in services for s in DEMAND_ENGAGEMENT_SUBS) and "Demand Engagement Activations" not in services:
            services = sorted(services + ["Demand Engagement Activations"])
        return {
            "areas": areas,
            "fl_segments": _u("team"),
            "services": services,
            "users": _u("assigned_to"),
        }

    lists = _dim_lists(df)
    empty = {
        **lists,
        "period_end": None,
        "reach": {"global_teams": 0, "areas": 0, "frontlines": 0,
                  "global_team_list": [], "area_list": [], "frontline_list": []},
        "volume": {"total_requests": 0, "avg_per_user": None, "median_per_user": None},
        "lifecycle": {"active": [], "regular": [], "dormant": []},
        "growth": {"new_users": [], "top_requestors": [], "top_share_pct": None},
        "rates": {"utility_rate": None, "engagement_pct": None, "repeat_pct": None,
                  "service_adoption_pct": None, "services_used": 0,
                  "services_offered": len(CANONICAL_SERVICES)},
        "total_users": 0,
        "top_n": top_n,
        "user_list": [],
        "config": ua_config.as_payload(),
        "service_utility": [],
        "activity_groups": {"services": [], "areas": [], "by_area": [], "by_frontline": [],
                            "by_service": [], "by_specialist": []},
        "fl_utility": {"rows": [], "leader": None, "leader_pct": None, "services": []},
        "service_adoption": {"services": [], "areas": [], "grid": {}, "rows": [], "totals": [],
                             "bands": []},
    }

    if "ticket_creator" not in df.columns or "created_date" not in df.columns:
        return empty

    base = df.dropna(subset=["ticket_creator", "created_date"]).copy()
    if base.empty:
        return empty
    # Pricing is redone here rather than trusted from upload time. A session
    # holds its parsed frame for as long as the browser tab lives, so a rate
    # edited in Rates & SLA would otherwise not reach the page until the file
    # was uploaded again — and the panel would look like it had done nothing.
    base = _price_tickets(base)
    base["ticket_creator"] = base["ticket_creator"].astype(str).str.strip()
    base = base[base["ticket_creator"] != ""]
    if "area" in base.columns:
        base["area"] = base["area"].map(lambda a: AREA_RENAME.get(a, a) if pd.notna(a) else a)

    # period_end anchors every recency window. End of the date filter if one is
    # set; otherwise the newest request in the session (i.e. the implicit range
    # end).
    #
    # Capped at the newest request there is, because a range can end in the
    # future: picking the whole of 2026 in October anchors "days since" to 31
    # December, which makes the most recent request in the data 80-odd days old
    # and empties the Active bucket even though people are raising requests
    # this week. The cap is taken over the whole session rather than the
    # filtered rows, so choosing an Area still cannot shift the windows — an
    # area that has gone quiet has to look quiet.
    data_end = pd.Timestamp(base["created_date"].max()).normalize()
    period_end = min(pd.Timestamp(date_to).normalize(), data_end) if date_to else data_end
    if pd.isna(period_end):
        return empty

    # Three scopes, because the page asks three different kinds of question.
    #
    #   lifetime  every request this filter allows, whenever it happened
    #   as_of     everything up to the end of the range — what was true then
    #   scoped    the range itself — what happened during it
    #
    # Volume belongs to `scoped`: requests raised in the window. Recency
    # belongs to `as_of`, and reading it off `scoped` was the bug behind this
    # step. A user's last request can only be as old as the window, so a
    # 30-day range made the oldest possible user 30 days old: everybody
    # Active, nobody Dormant, Engagement pinned at 100%. The question "when
    # did this person last ask for something" has nothing to do with where
    # the window starts.
    lifetime = _apply_dim_filters(base, assigned_to, team, area, sub_category)
    as_of = _filter_by_range(lifetime, "created_date", None, date_to)
    scoped = _filter_by_range(lifetime, "created_date", date_from, date_to)

    # A reach question cannot be asked of a population already narrowed to the
    # answer. Filtering to WCM and then asking what share of users have used
    # WCM leaves only WCM users in the denominator, so the answer is 100% —
    # and on the breakdown tables every row collapsed to 100% as well, because
    # the service list was taken from the filtered rows and had one service in
    # it. Utility and reach therefore keep the other filters and drop the
    # service one; the page says so under each table.
    reach_lifetime = _apply_dim_filters(base, assigned_to, team, area, None)
    reach_as_of = _filter_by_range(reach_lifetime, "created_date", None, date_to)
    reach_scoped = _filter_by_range(reach_lifetime, "created_date", date_from, date_to)
    service_filtered = bool(sub_category)
    if scoped.empty:
        return {**empty, "period_end": period_end.date().isoformat()}

    # ── Single pass: everything below is derived from these groupbys ─────────
    #
    # One rule holds the page together: a filter changes WHAT is counted, and
    # only the period, area, frontline and specialist change WHO is counted.
    # Choosing a service cannot shrink the population, because every reach
    # figure on the page is a share OF that population — the table below read
    # 18 of 19 frontlines while the card above it read 15, which is the same
    # estate counted two ways. So volume comes from `scoped`, which carries the
    # service filter, and the roster, recency and history come from the reach
    # frames, which do not.
    g = scoped.groupby("ticket_creator", sort=False)
    counts = g.size()
    # Recency from everything up to the as-of date, not just the window.
    last_seen = reach_as_of.groupby("ticket_creator", sort=False)["created_date"].max()

    def _mode_by_user(src: pd.DataFrame, col: str) -> dict:
        if col not in src.columns:
            return {}
        sub = src.dropna(subset=[col])
        if sub.empty:
            return {}
        return sub.groupby("ticket_creator")[col].agg(
            lambda s: s.value_counts().index[0]
        ).to_dict()

    # Which frontline somebody belongs to is not a fact about one service, and
    # reading it off the service-filtered rows left everyone who has never
    # asked for the chosen service filed under Unassigned.
    team_by_user = _mode_by_user(reach_scoped, "team")
    area_by_user = _mode_by_user(reach_scoped, "area")

    lg = reach_lifetime.groupby("ticket_creator", sort=False)
    first_seen_all = lg["created_date"].min()
    lifetime_counts = lg.size()

    # The roster is everyone known by the end of the window, not only those who
    # raised something inside it. A user who last asked in March is still one of
    # our users in a September window — they are the dormant one the page exists
    # to surface, and building the population from the window alone deleted them
    # before they could be counted.
    #
    # Each carries two different numbers, and they are not interchangeable:
    #   count          requests inside the window — volume
    #   days_since_last as of the window's end — recency
    # A roster member with no requests in the window has count 0, which is
    # correct and is why the averages below are taken over the active ones.
    # Estimated hours raised in the window, per user, for the effort views.
    user_hours = (scoped.groupby("ticket_creator")["est_hours"].sum().to_dict()
                  if "est_hours" in scoped.columns else {})

    users = []
    for name in last_seen.index:
        last_ts = last_seen[name]
        days_since = int((period_end - pd.Timestamp(last_ts).normalize()).days)
        first_ts = first_seen_all.get(name)
        cnt = int(counts.get(name, 0))
        users.append({
            "est_hours": round(float(user_hours.get(name, 0) or 0), 1),
            "user": name,
            "frontline": str(team_by_user.get(name) or UNASSIGNED),
            "area": str(area_by_user.get(name) or UNASSIGNED),
            "count": cnt,
            "days_since_last": days_since,
            "first_request_date": pd.Timestamp(first_ts).date().isoformat() if pd.notna(first_ts) else None,
            "lifetime_count": int(lifetime_counts.get(name, cnt)),
        })
    users.sort(key=lambda u: u["count"], reverse=True)

    # Who actually raised something in the window — the denominator for any
    # per-user volume figure, so a long-dormant account does not drag the
    # average down towards zero.
    active_in_window = [u for u in users if u["count"] > 0]

    # The reach boards once built a second roster of their own, because the
    # first one was narrowed by the service filter and could not carry a reach
    # question. The roster above is now the whole population under every
    # filter, so there is one list and one denominator.
    reach_users = users

    total_users = len(users)
    total_requests = int(len(scoped))

    # ── Row 3: lifecycle segments — mutually exclusive, exhaustive ────────────
    active, regular, dormant = [], [], []
    for u in users:
        d = u["days_since_last"]
        (active if d <= LIFECYCLE_ACTIVE_MAX
         else regular if d <= LIFECYCLE_REGULAR_MAX
         else dormant).append(u)
    assert len(active) + len(regular) + len(dormant) == total_users, (
        f"lifecycle segments {len(active)}+{len(regular)}+{len(dormant)} "
        f"!= total_users {total_users}"
    )

    # ── Row 1: reach ─────────────────────────────────────────────────────────
    # Each card carries the list behind its number, so clicking it can show
    # what was counted rather than leaving the figure to be taken on trust.
    #
    # Global is the hub's own area, not a market: it is counted by the Global
    # Teams card and excluded from the other two, so Areas means the four real
    # areas and Frontlines means the frontlines inside them.
    # Matched without regard to case: the export has spelled it both
    # "Global" and "GLOBAL", and a card that silently counts it as a fifth
    # area because of a capital letter is worse than no card.
    GLOBAL_AREA = "global"

    def _is_global(value) -> bool:
        return str(value).strip().lower() == GLOBAL_AREA

    def _reach_list(col: str, frame: pd.DataFrame) -> list:
        if col not in frame.columns or frame.empty:
            return []
        sub = frame.dropna(subset=[col]).copy()
        sub[col] = sub[col].astype(str).str.strip()
        sub = sub[sub[col] != ""]
        if sub.empty:
            return []
        out = []
        for name, grp in sub.groupby(col):
            entry = {"name": str(name), "requests": int(len(grp))}
            if "ticket_creator" in grp.columns:
                entry["users"] = int(grp["ticket_creator"].nunique())
            if col == "team" and "area" in grp.columns:
                areas = grp["area"].dropna()
                entry["area"] = str(areas.value_counts().index[0]) if len(areas) else UNASSIGNED
            out.append(entry)
        return sorted(out, key=lambda r: (-r["requests"], r["name"]))

    # Counted on the reach frame, which keeps the period, area, frontline and
    # specialist filters and drops the service one — the same frame the utility
    # tables below are built from. Taken from `scoped`, the Frontlines card
    # read 15 under a WCM filter while the table under it read 18 of 19: the
    # card was counting the frontlines that use WCM and calling them the
    # estate. A frontline does not stop existing because a service was chosen.
    has_area = "area" in reach_scoped.columns
    is_global = reach_scoped["area"].map(_is_global) if has_area else None
    global_only = reach_scoped[is_global] if has_area else reach_scoped.iloc[0:0]

    areas_list = [a for a in _reach_list("area", reach_scoped) if not _is_global(a["name"])]
    # Whether Global's teams are frontlines is a setting, and this list used
    # to ignore it: the card counted the non-Global teams while the service
    # utility table asked ua_config, so the two boards disagreed about how
    # big the estate was.
    frontlines_list = [t for t in _reach_list("team", reach_scoped)
                       if ua_config.is_frontline(t["name"], t.get("area"))]
    global_teams_list = _reach_list("team", global_only)

    # ── Every user, busiest first: the list behind the Total Users card ──────
    user_list = [
        {"name": u["user"], "frontline": u["frontline"], "area": u["area"],
         "requests": u["count"], "days_since_last": u["days_since_last"]}
        for u in sorted(users, key=lambda u: (-u["count"], u["user"]))
    ]

    # Capacity: the working hours the window held, and the tickets finished
    # inside it. Both are needed by the specialist board.
    earliest_in_data = pd.Timestamp(base["created_date"].min()).normalize()
    working_days, available_hours = _available_hours(date_from, date_to, period_end,
                                                     earliest_in_data)
    closed_in_window = lifetime
    if "closed_date" in lifetime.columns:
        closed_in_window = _filter_by_range(
            lifetime.dropna(subset=["closed_date"]), "closed_date", date_from, date_to)

    # ── Row 5: growth ────────────────────────────────────────────────────────
    # "New in the last 90 days" means nothing when the data does not go back 90
    # days: every user looks new because there is no earlier history to have
    # appeared in. The card says so rather than reporting the whole base.
    earliest = pd.Timestamp(base["created_date"].min()).normalize()
    history_days = int((period_end - earliest).days) if pd.notna(earliest) else 0
    new_users_censored = history_days < NEW_USER_WINDOW_DAYS

    new_cutoff = period_end - pd.Timedelta(days=NEW_USER_WINDOW_DAYS)
    new_users = sorted(
        (u for u in users
         if u["first_request_date"] and pd.Timestamp(u["first_request_date"]) >= new_cutoff),
        key=lambda u: (u["first_request_date"], u["count"]), reverse=True,
    )
    # A fixed ten is the whole population once a filter leaves ten users, and
    # the share it carries is then 100% by construction. A proportion holds its
    # meaning at any size — but only if the boundary is interpolated rather
    # than rounded: the top tenth of 16 users rounds to 2 people (12.5%) and
    # of 48 to 5 (10.4%), so the same estate measured at two sizes gave two
    # answers. Taking the whole of the users above the boundary plus the
    # fraction of the one it falls inside is the standard top-decile share,
    # and it is exactly invariant when a population is duplicated.
    n_active = len(active_in_window)
    target = n_active * ua_config.TOP_REQUESTOR_SHARE
    whole = int(target)
    frac = target - whole
    top_requests = sum(u["count"] for u in active_in_window[:whole])
    if frac and whole < n_active:
        top_requests += frac * active_in_window[whole]["count"]
    # The names shown in the card round up, so a tenth of eight users still
    # lists somebody; the share above is the un-rounded figure.
    top_n_effective = max(1, math.ceil(target)) if n_active else 0
    top_requestors = active_in_window[:top_n_effective]

    # And the same question asked of effort. Ranking by hours is not the same
    # ranking: one Demand Creation ticket is four WCM tickets' worth, so the
    # busiest tenth by count and by effort can be different people.
    by_hours = sorted(active_in_window, key=lambda u: u["est_hours"], reverse=True)
    top_hours = sum(u["est_hours"] for u in by_hours[:whole])
    if frac and whole < n_active:
        top_hours += frac * by_hours[whole]["est_hours"]

    # ── Row 6: rates ─────────────────────────────────────────────────────────
    # Engaged means came back. The old definition — Active plus Regular over
    # the base — was just 100% minus the dormant share restated, so it carried
    # no information the lifecycle cards did not already show. This asks for a
    # second request inside the dormancy window, which is the difference
    # between someone who tried the hub once and someone who uses it.
    engaged_cutoff = period_end - pd.Timedelta(days=ua_config.LIFECYCLE_DORMANT_DAYS)
    recent = as_of[as_of["created_date"] >= engaged_cutoff]
    recent_counts = (recent.groupby("ticket_creator").size().to_dict()
                     if not recent.empty else {})
    repeat_recent = sum(1 for n in recent_counts.values()
                        if n >= ua_config.ENGAGED_MIN_REQUESTS)

    in_scope = ({str(v).strip() for v in scoped["sub_category"].dropna() if str(v).strip()}
                if "sub_category" in scoped.columns else set())
    services_used = len(in_scope & set(CANONICAL_SERVICES))
    repeat_users = sum(1 for u in users if u["count"] >= 2)

    return {
        **lists,
        "period_end": period_end.date().isoformat(),
        "total_users": total_users,
        "top_n": top_n,
        "user_list": user_list,
        # Who the Repeat Use card counts, so the drill-down lists the people
        # the number is about rather than the lifecycle buckets it replaced.
        "repeat_users": [
            {"name": u["user"], "frontline": u["frontline"], "area": u["area"],
             "requests": u["count"], "days_since_last": u["days_since_last"]}
            for u in users
            if int(recent_counts.get(u["user"], 0)) >= ua_config.ENGAGED_MIN_REQUESTS
        ],
        "reach": {
            "global_teams": len(global_teams_list),
            "areas": len(areas_list),
            "frontlines": len(frontlines_list),
            # The lists each card opens.
            "global_team_list": global_teams_list,
            "area_list": areas_list,
            "frontline_list": frontlines_list,
        },
        "volume": {
            "total_requests": total_requests,
            # Averaged over ALL users, not just active ones, so it's directly
            # comparable to the median beside it — that pairing is the whole
            # point of the box (it exposes heavy-requestor skew).
            "avg_per_user": _safe_div(total_requests, len(active_in_window)),
            "users_in_window": len(active_in_window),
            "est_hours": _hours_of(scoped),
            "est_hours_per_user": _safe_div(_hours_of(scoped), len(active_in_window)),
            "median_per_user": (
                round(float(counts.median()), 1) if len(active_in_window) else None
            ),
        },
        "lifecycle": {"active": active, "regular": regular, "dormant": dormant},
        "growth": {
            "new_users": new_users,
            "new_users_censored": new_users_censored,
            "history_days": history_days,
            "top_requestors": top_requestors,
            # Share of all requests the top-N users account for — a far more
            # useful headline than "10", which is what a count would always read.
            "top_share_pct": _safe_div(top_requests, total_requests, pct=True, nd=0),
            "top_share_hours_pct": _safe_div(top_hours, _hours_of(scoped), pct=True, nd=0),
            "top_requestors_by_hours": by_hours[:top_n_effective],
            "top_n_effective": top_n_effective,
            "top_share_basis": len(active_in_window),
        },
        "rates": {
            "utility_rate":         _safe_div(total_requests, len(active)),
            # Engaged means still coming back, which is Active or Regular — a
            # user who last asked for something eight weeks ago has not left.
            # Only Dormant sits outside it.
            #
            # This is the definition the page was asked for. It was replaced in
            # October by the repeat-use figure below, on the argument that
            # Active + Regular over the base is 100% minus the dormant share
            # restated; that was a judgement to put to the user rather than
            # make for them, and the card is back. The repeat figure stays in
            # the payload beside it, under its own name, so nothing that was
            # built on it has to be rebuilt to look at it again.
            "engagement_pct":       _safe_div(len(active) + len(regular), total_users,
                                              pct=True, nd=0),
            "engaged_users":        len(active) + len(regular),
            "repeat_recent_pct":    _safe_div(int(repeat_recent), total_users, pct=True, nd=0),
            "repeat_recent_users":  int(repeat_recent),
            "repeat_pct":           _safe_div(repeat_users, total_users, pct=True, nd=0),
            "service_adoption_pct": _safe_div(services_used, len(CANONICAL_SERVICES), pct=True, nd=0),
            "services_used":        services_used,
            "services_offered":     len(CANONICAL_SERVICES),
        },
        "service_utility":  _service_utility_merged(reach_scoped, reach_users, period_end),
        # These four tables now read share of volume, which stays meaningful
        # under a Service filter — filtering to WCM gives each area's share of
        # WCM. The old rate degenerated to 100% everywhere under that filter,
        # which is why they used to ignore it; that reason is gone.
        "activity_groups":  _activity_groups(scoped, available_hours, working_days,
                                             closed_in_window,
                                             (date_from, date_to, period_end,
                                              earliest_in_data)),
        "config":           ua_config.as_payload(),
        "reach_ignores_service_filter": service_filtered,
        "fl_utility":       _utility_per_frontline(reach_scoped),
        "service_adoption": _service_adoption(scoped, period_end, as_of),
    }


# ── SLA config ─────────────────────────────────────────────────────────────────

@app.get("/api/holidays")
def get_holidays():
    """The working calendar, for anything that counts working days.

    The email tracker computes its own due dates in the browser, and was
    skipping weekends only — so a ticket raised before Diwali came out a day
    early and chased a day early. It reads this rather than keeping a second
    list that drifts from the one every server-side figure uses.
    """
    return {
        "by_year": HOLIDAYS_BY_YEAR,
        "dates": sorted({d for yr in HOLIDAYS_BY_YEAR.values() for d in yr}),
    }


@app.get("/api/sla-rules")
def get_sla_rules():
    return SLA_RULES

@app.put("/api/sla-rules")
def update_sla_rules(rules: dict[str, int]):
    SLA_RULES.clear()
    SLA_RULES.update(rules)
    _save_setting("sla_rules", dict(SLA_RULES))
    return {"message": "SLA rules updated", "rules": SLA_RULES}


@app.get("/api/utilisation-settings")
def get_utilisation_settings():
    return {
        **UTILISATION_SETTINGS,
        # Echoed so the editor can show what a service costs today without
        # keeping its own copy of the Rates & SLA store.
        "base_hours_per_ticket": {
            k: round(BANDWIDTH_HOURS_PER_DAY / v, 2) if v else None
            for k, v in BANDWIDTH_RATES.items()
        },
        "hours_per_day": BANDWIDTH_HOURS_PER_DAY,
        "productive_hours_per_day": productive_hours_per_day(),
    }


@app.put("/api/utilisation-settings")
def update_utilisation_settings(settings: dict):
    for key in ("productivity_pct", "hours_per_ticket_by_year", "working_days"):
        if key in settings:
            UTILISATION_SETTINGS[key] = settings[key]
    _save_setting("utilisation_settings", dict(UTILISATION_SETTINGS))
    return get_utilisation_settings()


@app.get("/api/cadence-settings")
def get_cadence_settings():
    return CADENCE_SETTINGS

@app.put("/api/cadence-settings")
def update_cadence_settings(settings: dict):
    CADENCE_SETTINGS.clear()
    CADENCE_SETTINGS.update(settings)
    _save_setting("cadence_settings", dict(CADENCE_SETTINGS))
    return CADENCE_SETTINGS


@app.get("/api/training-settings")
def get_training_settings():
    return TRAINING_SETTINGS

@app.put("/api/training-settings")
def update_training_settings(settings: dict):
    TRAINING_SETTINGS.clear()
    TRAINING_SETTINGS.update(settings)
    _save_setting("training_settings", dict(TRAINING_SETTINGS))
    return TRAINING_SETTINGS

@app.get("/api/assignee-aliases")
def get_assignee_aliases():
    return ASSIGNEE_ALIASES

@app.put("/api/assignee-aliases")
def update_assignee_aliases(aliases: dict):
    ASSIGNEE_ALIASES.clear()
    ASSIGNEE_ALIASES.update(aliases)
    _save_setting("assignee_aliases", dict(ASSIGNEE_ALIASES))
    return ASSIGNEE_ALIASES

# ── Hub health ─────────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/hub-health")
def hub_health(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df  = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, area=area, sub_category=sub_category)

    total = len(tmp)
    RESOLVED = {"Closed Completed", "Closed Rejected", "Confirmation Completed"}
    resolved  = int(tmp["state"].isin(RESOLVED).sum()) if "state" in tmp.columns else 0
    closed_completed = int(tmp["state"].isin({"Closed Completed", "Confirmation Completed"}).sum()) if "state" in tmp.columns else 0
    closed_rejected  = int((tmp["state"] == "Closed Rejected").sum()) if "state" in tmp.columns else 0
    active_ct = int(tmp["is_active"].sum())             if "is_active" in tmp.columns else 0
    unique    = int(tmp["ticket_number"].dropna().nunique()) if "ticket_number" in tmp.columns else total

    dependency = 0
    if "state" in tmp.columns:
        dependency = int(tmp["state"].fillna("").str.lower().str.contains("depend|block|hold").sum())

    by_state = []
    if "state" in tmp.columns:
        counts   = tmp.dropna(subset=["state"]).groupby("state").size().reset_index(name="count")
        by_state = [{"state": r["state"], "count": int(r["count"])}
                    for _, r in counts.sort_values("count", ascending=False).iterrows()]

    return {
        "total":            total,
        "resolved":         resolved,
        "closed_completed": closed_completed,
        "closed_rejected":  closed_rejected,
        "unique":           unique,
        "in_pipeline":      active_ct,
        "dependency":       dependency,
        "done_pct":         round(resolved / total * 100) if total > 0 else 0,
        "by_state":         by_state,
    }


# ── Marketing Hub monthly-sharing deck ────────────────────────────────────────
# Fills templates/marketing_hub_deck.pptx from the same figures the Dashboard
# already shows for the selected date range, plus editorial content (key
# requests picked from real tickets, stories, updates, way forward) chosen in
# the frontend's pre-generation review popup — those have no ticket-data
# source, so the popup is where the user writes/edits them before download.

@app.get("/api/sessions/{sid}/marketing-deck/candidates")
def marketing_deck_candidates(sid: str, date_from: str = Query(...), date_to: str = Query(...)):
    """Completed tickets in range, grouped by Key-Requests column, for the
    review popup to list as selectable/rewritable candidates."""
    if not date_from or not date_to:
        raise HTTPException(400, "Select a date range before generating the deck.")
    df = _get_session(sid)
    return compute_key_request_candidates(df, date_from, date_to)


class MarketingDeckBody(BaseModel):
    date_from: str
    date_to: str
    key_requests: Optional[dict] = None
    stories: Optional[List[dict]] = None
    updates: Optional[List[str]] = None
    way_forward: Optional[List[str]] = None


@app.post("/api/sessions/{sid}/marketing-deck")
def marketing_deck(sid: str, body: MarketingDeckBody):
    date_from, date_to = body.date_from, body.date_to
    if not date_from or not date_to:
        raise HTTPException(400, "Select a date range before generating the deck.")

    df = _get_session(sid)
    hh = hub_health(sid, date_from=date_from, date_to=date_to)
    fb = feedback_summary(date_from=date_from, date_to=date_to, sid=sid)

    today = date.today()
    generated_date = f"{today.day} {today.strftime('%B').upper()} {today.year}"

    overrides = {
        "key_requests": body.key_requests,
        "stories": body.stories,
        "updates": body.updates,
        "way_forward": body.way_forward,
    }
    tokens, bar_widths, hide_if_empty = compute_marketing_deck_tokens(df, hh, fb, date_from, date_to, generated_date, overrides)
    pptx_bytes = fill_pptx_template(TEMPLATE_PATH, tokens, bar_widths, hide_if_empty)

    safe_month = tokens["deck_month_year"].replace(" ", "_").replace("–", "-")
    filename = f"Marketing_Hub_Monthly_Sharing_{safe_month}.pptx"

    return StreamingResponse(
        io.BytesIO(pptx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Generic stacked pivot helper ───────────────────────────────────────────────

def _stacked(df: pd.DataFrame, dim_col: str, top_n: int = 25) -> dict:
    if dim_col not in df.columns or "sub_category" not in df.columns:
        return {"rows": [], "sub_categories": []}
    tmp = df.dropna(subset=[dim_col, "sub_category"])
    if tmp.empty:
        return {"rows": [], "sub_categories": []}
    sub_cats = tmp.groupby("sub_category").size().nlargest(10).index.tolist()
    tmp2     = tmp[tmp["sub_category"].isin(sub_cats)]
    pivot    = tmp2.groupby([dim_col, "sub_category"]).size().unstack(fill_value=0)
    for sc in sub_cats:
        if sc not in pivot.columns:
            pivot[sc] = 0
    pivot["_t"] = pivot[sub_cats].sum(axis=1)
    pivot = pivot.sort_values("_t", ascending=False).head(top_n)[sub_cats]
    rows  = [{dim_col: str(dv), **{sc: int(row.get(sc, 0)) for sc in sub_cats}}
             for dv, row in pivot.iterrows()]
    return {"rows": rows, "sub_categories": sub_cats}


# ── Stacked by area ────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/stacked-by-area")
def stacked_by_area(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df  = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, team=team, sub_category=sub_category)
    return _stacked(tmp, "area")


# ── Stacked by team ────────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/stacked-by-team")
def stacked_by_team(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df  = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, area=area, sub_category=sub_category)
    return _stacked(tmp, "team")


# ── Stacked by creator ─────────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/stacked-by-creator")
def stacked_by_creator(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
    top_n: int    = Query(20, ge=1, le=50),
):
    df  = _get_session(sid)
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, area=area, team=team, sub_category=sub_category)
    return _stacked(tmp, "ticket_creator", top_n=top_n)


# ── Resolved by specialist ─────────────────────────────────────────────────────

@app.get("/api/sessions/{sid}/resolved-by-specialist")
def resolved_by_specialist(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
):
    df = _get_session(sid)
    RESOLVED = {"Closed Completed", "Closed Rejected", "Confirmation Completed"}
    if "state" not in df.columns:
        return {"rows": [], "sub_categories": []}
    rdf = df[df["state"].isin(RESOLVED)].copy()
    rdf = _filter_by_range(rdf, "closed_date", date_from, date_to)
    rdf = _apply_dim_filters(rdf, area=area, team=team, sub_category=sub_category)
    return _stacked(rdf, "assigned_to")


# ── Monthly stacked (created × sub_category) ───────────────────────────────────

@app.get("/api/sessions/{sid}/monthly-stacked")
def monthly_stacked(
    sid: str,
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
):
    df = _get_session(sid)
    if "created_date" not in df.columns or "sub_category" not in df.columns:
        return {"rows": [], "sub_categories": []}
    tmp = _filter_by_range(df, "created_date", date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, area=area, team=team, sub_category=sub_category)
    tmp = tmp.dropna(subset=["created_date", "sub_category"]).copy()
    if tmp.empty:
        return {"rows": [], "sub_categories": []}
    sub_cats = tmp.groupby("sub_category").size().nlargest(10).index.tolist()
    tmp2     = tmp[tmp["sub_category"].isin(sub_cats)].copy()
    tmp2["_m"] = tmp2["created_date"].dt.to_period("M")
    pivot = tmp2.groupby(["_m", "sub_category"]).size().unstack(fill_value=0)
    for sc in sub_cats:
        if sc not in pivot.columns:
            pivot[sc] = 0
    pivot = pivot[sub_cats]
    rows  = [{"month": str(m), "label": m.strftime("%b %Y"), **{sc: int(row.get(sc, 0)) for sc in sub_cats}}
             for m, row in pivot.sort_index().iterrows()]
    return {"rows": rows, "sub_categories": sub_cats}


# ── Weekly stacked (inflow or outflow × sub_category) ─────────────────────────

@app.get("/api/sessions/{sid}/weekly-stacked")
def weekly_stacked(
    sid: str,
    date_col:     str = Query("created_date", pattern="^(created_date|closed_date)$"),
    date_from:    Optional[str] = None,
    date_to:      Optional[str] = None,
    area:         Optional[str] = None,
    team:         Optional[str] = None,
    sub_category: Optional[str] = None,
    assigned_to:  Optional[str] = None,
    limit: int    = Query(26, ge=4, le=104),
):
    df = _get_session(sid)
    if date_col not in df.columns:
        return {"rows": [], "sub_categories": []}
    tmp = _filter_by_range(df, date_col, date_from, date_to)
    tmp = _apply_dim_filters(tmp, assigned_to=assigned_to, area=area, team=team, sub_category=sub_category)
    tmp = tmp.dropna(subset=[date_col]).copy()
    if tmp.empty:
        return {"rows": [], "sub_categories": []}
    # Fill missing sub_category so outflow chart shows tickets even without a category
    if "sub_category" in tmp.columns:
        tmp["sub_category"] = tmp["sub_category"].fillna("(Unknown)")
    else:
        tmp["sub_category"] = "(Unknown)"
    sub_cats = tmp.groupby("sub_category").size().nlargest(10).index.tolist()
    tmp2     = tmp[tmp["sub_category"].isin(sub_cats)].copy()
    tmp2["_w"] = tmp2[date_col].dt.to_period("W").apply(lambda p: p.start_time.date())
    pivot = tmp2.groupby(["_w", "sub_category"]).size().unstack(fill_value=0)
    for sc in sub_cats:
        if sc not in pivot.columns:
            pivot[sc] = 0
    pivot = pivot[sub_cats]
    rows  = [{"week": str(w), "label": _week_label(w), **{sc: int(row.get(sc, 0)) for sc in sub_cats}}
             for w, row in pivot.sort_index().iterrows()]
    return {"rows": rows[-limit:], "sub_categories": sub_cats}


# ── Helpers ────────────────────────────────────────────────────────────────────

def _get_session(sid: str) -> pd.DataFrame:
    df = sessions.get(sid)
    if df is None:
        raise HTTPException(404, f"Session '{sid}' not found. Please re-upload your file.")
    return df


@app.get("/api/sessions/{sid}/debug")
def session_debug(sid: str):
    """Returns column metadata and sample values — useful for diagnosing mapping issues."""
    df = _get_session(sid)
    DATE_COLS = ["created_date", "preferred_live_date", "due_date", "closed_date"]
    col_info = {}
    for col in df.columns:
        info: dict = {"dtype": str(df[col].dtype), "non_null": int(df[col].notna().sum())}
        if col in DATE_COLS:
            sample = df[col].dropna().head(3)
            info["sample"] = [str(v) for v in sample]
            if df[col].notna().any():
                info["min"] = str(df[col].dropna().min())
                info["max"] = str(df[col].dropna().max())
        col_info[col] = info
    return {
        "total_rows": len(df),
        "columns": col_info,
        "date_columns_found": [c for c in DATE_COLS if c in df.columns],
        "date_columns_with_data": [c for c in DATE_COLS if c in df.columns and df[c].notna().any()],
    }


def _week_label(d) -> str:
    try:
        if isinstance(d, str):
            d = datetime.strptime(d, "%Y-%m-%d").date()
        return d.strftime("W/C %d %b %Y")
    except Exception:
        return str(d)


def _apply_dim_filters(
    df: pd.DataFrame,
    assigned_to:  Optional[str] = None,
    team:         Optional[str] = None,
    area:         Optional[str] = None,
    sub_category: Optional[str] = None,
) -> pd.DataFrame:
    if assigned_to and "assigned_to" in df.columns:
        names = [n.strip() for n in assigned_to.split(',') if n.strip()]
        df = df[df["assigned_to"].isin(names)]
    if team and "team" in df.columns:
        teams = [t.strip() for t in team.split(',') if t.strip()]
        df = df[df["team"].isin(teams)]
    if area and "area" in df.columns:
        areas = [a.strip() for a in area.split(',') if a.strip()]
        df = df[df["area"].isin(areas)]
    if sub_category and "sub_category" in df.columns:
        cats = [c.strip() for c in sub_category.split(',') if c.strip()]
        if cats:
            expanded_cats = []
            for cat in cats:
                if cat == "Demand Engagement Activations":
                    expanded_cats.extend(DEMAND_ENGAGEMENT_SUBS)
                else:
                    expanded_cats.append(cat)
            df = df[df["sub_category"].isin(expanded_cats)]
    return df


def _period_label(d, group_by: str) -> str:
    try:
        if isinstance(d, str):
            d = datetime.strptime(d, "%Y-%m-%d").date()
        return d.strftime("W/C %d %b %Y") if group_by == "week" else d.strftime("%b %Y")
    except Exception:
        return str(d)


def _filter_by_range(
    df: pd.DataFrame,
    date_col: str,
    date_from: Optional[str],
    date_to: Optional[str],
) -> pd.DataFrame:
    if (not date_from and not date_to) or date_col not in df.columns:
        return df
    tmp = df.copy()
    # Belt-and-suspenders: ensure the column is tz-naive (process_dataframe does
    # this at load time, but guard here in case future code paths skip that step)
    if tmp[date_col].dt.tz is not None:
        tmp[date_col] = tmp[date_col].dt.tz_convert("UTC").dt.tz_localize(None)
    if date_from:
        try:
            tmp = tmp[tmp[date_col] >= pd.Timestamp(date_from)]
        except Exception:
            pass
    if date_to:
        try:
            tmp = tmp[tmp[date_col] <= pd.Timestamp(date_to) + pd.Timedelta(days=1)]
        except Exception:
            pass
    return tmp


# ── Ticket data proxy ─────────────────────────────────────────────────────────
# URL is env-overridable so a redeployed Apps Script is a variable change rather
# than a code edit across three files plus a rebuild.
_APPS_SCRIPT_URL = os.environ.get(
    "TICKETS_APPS_SCRIPT_URL",
    "https://script.google.com/macros/s/AKfycbzaW_Z6bgnEO6SYLVQdh7M7JyouoGwwyR8UZ5G3V8MrRh-YcZv5FFGMpPn37aJ7GncOAA/exec",
)
# The dashboard re-fetches on EVERY page load, so without a cache each tab and
# refresh from every user was a fresh Apps Script execution — enough to exhaust
# Google's daily script-runtime quota. Same TTL shape as the feedback loader.
_TICKETS_CACHE_TTL = 300  # seconds
_tickets_cache: dict = {"ts": 0.0, "rows": None, "fetched_at": None}

# Preferred source when set: a direct CSV export of the ticket sheet, the same
# mechanism the Feedback tab already uses successfully. It is a single request
# with no redirect, so it avoids the /exec -> script.googleusercontent.com hop
# that Apps Script depends on and which fails independently of whether the
# script itself runs. Falls back to Apps Script when unset or failing.
#   https://docs.google.com/spreadsheets/d/<SHEET_ID>/export?format=csv&gid=<GID>
_TICKETS_CSV_URL = os.environ.get("TICKETS_CSV_URL", "").strip()


async def _fetch_ticket_rows() -> tuple[list, str]:
    """Return (rows, source).

    Order of preference: the snapshot the ServiceNow extension synced, then the
    sheet's CSV export, then the Apps Script. The snapshot wins because it comes
    straight from ServiceNow with manual corrections applied, and because the
    Google hops have both failed in production; they stay as a fallback so
    nothing breaks before the first sync.
    """
    import httpx
    attempts: list[str] = []

    try:
        rows, meta = sn_data_api.load_rows("tickets")
        if rows:
            print(f"[TICKETS] Serving {len(rows)} rows from the synced snapshot "
                  f"({meta.get('synced_at')}, {meta.get('overrides_applied', 0)} corrections)", flush=True)
            return rows, "servicenow-snapshot"
    except HTTPException as exc:
        attempts.append(f"snapshot: {exc.detail}")
    except Exception as exc:
        attempts.append(f"snapshot: {exc}")

    if _TICKETS_CSV_URL:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                resp = await client.get(_TICKETS_CSV_URL)
                resp.raise_for_status()
            if resp.text.lstrip().startswith("<"):
                raise ValueError("got HTML, not CSV — the sheet is probably not shared publicly")
            frame = pd.read_csv(io.StringIO(resp.text))
            # NaN is not valid JSON; None round-trips cleanly to the frontend.
            rows = frame.astype(object).where(pd.notna(frame), None).to_dict(orient="records")
            if not rows:
                raise ValueError("CSV export returned no rows")
            return rows, "csv"
        except Exception as exc:
            attempts.append(f"CSV export: {exc}")

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            resp = await client.get(_APPS_SCRIPT_URL)
            resp.raise_for_status()
            rows = resp.json()
        if not isinstance(rows, list):
            # Apps Script serves an HTML error page rather than JSON when the
            # deployment is missing or its output cannot be served.
            raise ValueError("did not return a JSON array — check the deployment URL")
        return rows, "apps-script"
    except Exception as exc:
        attempts.append(f"Apps Script: {exc}")

    raise RuntimeError(" | ".join(attempts))


@app.get("/api/tickets")
async def get_tickets(refresh: bool = False):
    """Proxy the Apps Script fetch server-side (avoids browser CORS/redirects).

    Cached for _TICKETS_CACHE_TTL. If the upstream call fails but we still hold
    a previous copy, that copy is served with X-Sheet-Stale set rather than
    failing the request — a Google hiccup degrades the dashboard instead of
    taking it down. `refresh=true` forces a live fetch.
    """
    import time as _time

    now = _time.time()
    age = now - _tickets_cache["ts"]
    if not refresh and _tickets_cache["rows"] is not None and age < _TICKETS_CACHE_TTL:
        return JSONResponse(
            _tickets_cache["rows"],
            headers={"X-Sheet-Fetched-At": _tickets_cache["fetched_at"] or "",
                     "X-Sheet-Cache": "hit", "X-Sheet-Stale": "false"},
        )

    try:
        rows, source = await _fetch_ticket_rows()
        _tickets_cache.update({"ts": now, "rows": rows,
                               "fetched_at": datetime.now().isoformat(timespec="seconds")})
        print(f"[TICKETS] Fetched {len(rows)} rows via {source}", flush=True)
        return JSONResponse(
            rows,
            headers={"X-Sheet-Fetched-At": _tickets_cache["fetched_at"],
                     "X-Sheet-Cache": "miss", "X-Sheet-Stale": "false",
                     "X-Sheet-Source": source},
        )
    except Exception as exc:
        if _tickets_cache["rows"] is not None:
            print(f"[TICKETS] Upstream failed ({exc}) — serving cached copy from "
                  f"{_tickets_cache['fetched_at']}", flush=True)
            return JSONResponse(
                _tickets_cache["rows"],
                headers={"X-Sheet-Fetched-At": _tickets_cache["fetched_at"] or "",
                         "X-Sheet-Cache": "stale", "X-Sheet-Stale": "true",
                         "X-Sheet-Error": str(exc)[:200]},
            )
        raise HTTPException(502, f"Could not fetch ticket data: {exc}")


# ── Feedback (Sheet 2 of the connected Google Sheet) ──────────────────────────
_FEEDBACK_SHEET_ID = "1FchAuDdhodOiZdoUWfOkqcTYyEkscVXJ38ohwWVU5TY"
_FEEDBACK_GID      = "876285921"
_FEEDBACK_CSV_URL  = os.environ.get(
    "FEEDBACK_CSV_URL",
    f"https://docs.google.com/spreadsheets/d/{_FEEDBACK_SHEET_ID}/export?format=csv&gid={_FEEDBACK_GID}",
)
_FEEDBACK_CACHE_TTL = 300  # seconds
_feedback_cache: dict = {"ts": 0.0, "df": None, "columns": {}}

# Text ratings occasionally used instead of numbers
_TEXT_SCORES = {
    "excellent": 5, "very good": 4, "good": 3, "average": 2, "fair": 2,
    "poor": 1, "very poor": 1, "bad": 1,
}

# Individual rating parameters that may exist as separate sheet columns.
# Fixed display order used everywhere: Overall, Quality, Timeliness, Interaction.
_FEEDBACK_PARAM_ORDER = ("overall", "quality", "timeliness", "interaction")
_FEEDBACK_PARAM_ALIASES = {
    "overall":     ["overall"],
    "quality":     ["quality"],
    "timeliness":  ["timel", "on time", "speed", "turnaround"],
    "interaction": ["interact", "communication", "courtesy"],
}

def _detect_feedback_columns(df: pd.DataFrame) -> dict:
    """Map free-form sheet headers onto canonical feedback fields."""
    cols = {c.strip().lower(): c for c in df.columns}

    def find(cands, exclude=(), skip=()):
        for cand in cands:
            for low, orig in cols.items():
                if orig in skip:
                    continue
                if cand in low and not any(x in low for x in exclude):
                    return orig
        return None

    def find_exact(cands, skip=()):
        for cand in cands:
            for low, orig in cols.items():
                if orig in skip:
                    continue
                if low == cand:
                    return orig
        return None

    # Rating parameters first so the generic score detection can skip them
    params = {k: find(aliases) for k, aliases in _FEEDBACK_PARAM_ALIASES.items()}
    param_cols = [c for c in params.values() if c]

    mapping = {
        "date":    find(["timestamp", "date", "submitted", "created", "time"], skip=param_cols),
        "score":   params.get("overall") or find(["rating", "score", "stars", "csat", "satisfaction"], skip=param_cols),
        "user":    find(["assigned to", "assignee", "specialist", "agent",
                         "resolved by", "team member", "handled by", "owner", "name"],
                        exclude=("ticket", "requester", "client"), skip=param_cols),
        "service": find(["sub category", "sub-category", "subcategory", "service",
                         "category", "type"], skip=param_cols),
        "comment": find(["comment", "remarks", "notes", "review", "suggestion"], skip=param_cols),
        "ticket":  find(["ticket", "number", "id"], skip=param_cols),
        "area":    find(["area", "region"], skip=param_cols),
        "params":  params,
    }

    # Who gave the feedback (form respondent, an individual) — must not steal
    # the specialist column. "frontline" matches a "Frontlines" header.
    mapping["requester"] = find(
        ["requested by", "submitted by", "your name", "requester", "client",
         "customer", "stakeholder", "given by", "frontline", "name", "email"],
        skip=param_cols + [mapping["user"], mapping["ticket"], mapping["area"]],
    )

    # The feedback-giver's team/segment (e.g. a literal "FL" column holding a
    # department like "Customer Marketing") — distinct from their individual
    # name above. Exact-match only: "fl" is too short to safely substring-match.
    mapping["fl_segment"] = find_exact(
        ["fl", "fl segment", "frontline segment", "segment", "business segment", "division"],
        skip=param_cols + [mapping["user"], mapping["ticket"], mapping["area"], mapping["requester"]],
    )

    # Score fallback: any mostly-numeric column with values in a 0–10 band
    if mapping["score"] is None:
        for c in df.columns:
            if c in mapping.values() or c in param_cols:
                continue
            vals = pd.to_numeric(df[c], errors="coerce").dropna()
            if len(vals) >= max(3, len(df) // 2) and vals.between(0, 10).all():
                mapping["score"] = c
                break

    # "Feedback" alone is a comment unless it's the only score-ish column
    if mapping["comment"] is None:
        fb = find(["feedback"], exclude=("rating", "score"), skip=param_cols)
        if fb and fb != mapping["score"]:
            mapping["comment"] = fb

    return mapping

def _load_feedback_df(force: bool = False):
    """Load feedback, preferring the synced ServiceNow snapshot over the sheet.

    Same preference order as tickets, for the same reason: the snapshot comes
    straight from ServiceNow with corrections applied, and the sheet has failed
    in production before. Falls back to the sheet so nothing breaks before a
    first sync has happened.
    """
    import time as _time
    now = _time.time()
    if not force and _feedback_cache["df"] is not None and now - _feedback_cache["ts"] < _FEEDBACK_CACHE_TTL:
        return _feedback_cache["df"], _feedback_cache["columns"]

    try:
        snap_rows, snap_meta = sn_data_api.load_rows("feedback")
    except Exception:
        snap_rows, snap_meta = [], {}

    if snap_rows:
        print(f"[FEEDBACK] Serving {len(snap_rows)} rows from the synced snapshot "
              f"({snap_meta.get('synced_at')})", flush=True)
        raw = pd.DataFrame(snap_rows)
    else:
        import httpx
        try:
            with httpx.Client(follow_redirects=True, timeout=30) as client:
                resp = client.get(_FEEDBACK_CSV_URL)
                resp.raise_for_status()
                raw = pd.read_csv(io.StringIO(resp.text))
        except Exception as exc:
            if _feedback_cache["df"] is not None:   # serve stale on transient failure
                return _feedback_cache["df"], _feedback_cache["columns"]
            raise HTTPException(
                502,
                f"Could not fetch the feedback sheet (make sure link sharing is on): {exc}",
            )

    raw = raw.dropna(how="all").dropna(axis=1, how="all")
    raw.columns = [str(c).strip() for c in raw.columns]
    # The feedback export carries a requester name too, and it comes through
    # the same lossy charset. Repaired here rather than only in the snapshot
    # path, so the sheet fallback does not disagree with the dashboards.
    # Text columns are matched by is_string_dtype, not `== object`: pandas 3
    # gives a column of strings the dtype `str`, and the object test quietly
    # skipped every one of them.
    for col in raw.columns:
        if pd.api.types.is_string_dtype(raw[col]) or pd.api.types.is_object_dtype(raw[col]):
            raw[col] = raw[col].map(name_repair.repair)
    mapping = _detect_feedback_columns(raw)

    def _to_score(series):
        s = pd.to_numeric(series, errors="coerce")
        txt = series.astype(str).str.strip().str.lower().map(_TEXT_SCORES)
        return s.fillna(txt)

    df = pd.DataFrame(index=raw.index)
    df["date"] = pd.to_datetime(raw[mapping["date"]], errors="coerce", dayfirst=False) if mapping["date"] else pd.NaT

    # Individual rating parameters (timeliness / quality / interaction / overall)
    param_cols = {k: c for k, c in mapping["params"].items() if c}
    for k, c in param_cols.items():
        df[f"param_{k}"] = _to_score(raw[c])

    if mapping["score"]:
        df["score"] = _to_score(raw[mapping["score"]])
    elif param_cols:
        df["score"] = df[[f"param_{k}" for k in param_cols]].mean(axis=1).round(2)
    else:
        df["score"] = pd.NA

    df["user"]       = raw[mapping["user"]].astype(str).str.strip()       if mapping["user"]       else ""
    df["service"]    = raw[mapping["service"]].astype(str).str.strip()    if mapping["service"]    else ""
    df["comment"]    = raw[mapping["comment"]].astype(str).str.strip()    if mapping["comment"]    else ""
    df["ticket"]     = raw[mapping["ticket"]].astype(str).str.strip()     if mapping["ticket"]     else ""
    df["requester"]  = raw[mapping["requester"]].astype(str).str.strip()  if mapping["requester"]  else ""
    df["fl_segment"] = raw[mapping["fl_segment"]].astype(str).str.strip() if mapping["fl_segment"] else ""
    df["sheet_area"] = raw[mapping["area"]].astype(str).str.strip()       if mapping["area"]       else ""
    for c in ("user", "service", "comment", "ticket", "requester", "fl_segment", "sheet_area"):
        df[c] = df[c].fillna("").replace({"nan": "", "None": "", "NaN": ""})

    df = df[df["score"].notna() | (df["comment"] != "")]

    _feedback_cache.update({"ts": now, "df": df, "columns": mapping})
    return df, mapping

@app.get("/api/feedback")
def feedback_summary(
    date_from: Optional[str] = None,
    date_to:   Optional[str] = None,
    user:      Optional[str] = None,
    service:   Optional[str] = None,
    area:      Optional[str] = None,
    fl:        Optional[str] = None,
    group_by:  str = Query("week", pattern="^(week|month)$"),
    refresh:   bool = False,
    sid:       Optional[str] = None,   # ticket session — enables Area join + feedback rate
    entries_user:    Optional[str] = None,
    entries_service: Optional[str] = None,
):
    df, mapping = _load_feedback_df(force=refresh)

    users    = sorted(u for u in df["user"].unique() if u)
    services = sorted(s for s in df["service"].unique() if s)
    fl_segments = sorted(f for f in df["fl_segment"].unique() if f) if "fl_segment" in df.columns else []

    # "Demand Engagement Activations" is a virtual Service filter option —
    # not a real sheet value — that filters to the union of its 3 sub-services.
    if any(sc in services for sc in DEMAND_ENGAGEMENT_SUBS) and "Demand Engagement Activations" not in services:
        services = sorted(services + ["Demand Engagement Activations"])

    # ── Area: prefer the feedback sheet's own Area column; fall back to a
    # ticket-sheet join by ticket number only if the sheet doesn't have one. ──
    ticket_df = sessions.get(sid) if sid else None
    tdf = None  # date-filtered ticket_df — also used by _group() for per-row ticket/rate counts
    area_by_ticket: dict[str, str] = {}
    total_tickets = None
    if ticket_df is not None and "ticket_number" in ticket_df.columns:
        tdf = ticket_df
        if date_from and "created_date" in tdf.columns:
            tdf = tdf[tdf["created_date"].isna() | (tdf["created_date"] >= pd.Timestamp(date_from))]
        if date_to and "created_date" in tdf.columns:
            tdf = tdf[tdf["created_date"].isna() | (tdf["created_date"] <= pd.Timestamp(date_to) + pd.Timedelta(days=1))]
        total_tickets = int(len(tdf))
        if "area" in ticket_df.columns:
            norm = ticket_df.dropna(subset=["ticket_number"]).copy()
            norm["_k"] = norm["ticket_number"].astype(str).str.strip().str.upper()
            area_by_ticket = dict(zip(norm["_k"], norm["area"].fillna("").map(lambda a: AREA_RENAME.get(a, a))))
        if tdf is not None and "area" in tdf.columns:
            tdf = tdf.copy()
            tdf["area"] = tdf["area"].map(lambda a: AREA_RENAME.get(a, a))

    # Frontline/team segments that exist on the TICKET sheet (raw, unfiltered)
    # but have never appeared in the feedback sheet — e.g. Brand, Global Comms,
    # Other PWR — should still show up in the filter + By Frontlines chart at 0.
    if ticket_df is not None and "team" in ticket_df.columns:
        ticket_teams = sorted(t for t in ticket_df["team"].dropna().unique() if t)
        fl_segments = sorted(set(fl_segments) | set(ticket_teams))

    df = df.copy()
    sheet_has_area = "sheet_area" in df.columns and (df["sheet_area"] != "").any()
    if sheet_has_area:
        df["area"] = df["sheet_area"]
    elif area_by_ticket:
        df["area"] = df["ticket"].astype(str).str.strip().str.upper().map(area_by_ticket).fillna("")
    else:
        df["area"] = ""
    df["area"] = df["area"].map(lambda a: AREA_RENAME.get(a, a))
    has_area = bool(sheet_has_area or area_by_ticket)
    areas = sorted(a for a in df["area"].unique() if a) if has_area else []
    if ticket_df is not None and "area" in ticket_df.columns:
        ticket_areas = sorted({AREA_RENAME.get(a, a) for a in ticket_df["area"].dropna().unique() if a})
        if ticket_areas:
            areas = sorted(set(areas) | set(ticket_areas))
            has_area = True

    def _apply_filters(base, u, s, a=None, f=None):
        out = base
        if date_from:
            out = out[out["date"].isna() | (out["date"] >= pd.Timestamp(date_from))]
        if date_to:
            out = out[out["date"].isna() | (out["date"] <= pd.Timestamp(date_to) + pd.Timedelta(days=1))]
        if u:
            out = out[out["user"] == u]
        if s:
            if s == "Demand Engagement Activations":
                out = out[out["service"].isin(DEMAND_ENGAGEMENT_SUBS)]
            else:
                out = out[out["service"] == s]
        if a:
            out = out[out["area"] == a]
        if f:
            out = out[out["fl_segment"] == f]
        return out

    tmp = _apply_filters(df, user, service, area, fl)

    scored = tmp[tmp["score"].notna()]
    scores = scored["score"].astype(float)
    scale_max = 5 if (len(scores) == 0 or scores.max() <= 5) else 10

    def _avg(s):
        return round(float(s.mean()), 2) if len(s) else None

    # Detected rating parameters, in fixed display order: Overall, Quality, Timeliness, Interaction
    param_keys = [k for k in _FEEDBACK_PARAM_ORDER if f"param_{k}" in df.columns]

    # Score distributions (1..scale_max) — overall plus one per rating parameter
    def _dist(series):
        vals = series.dropna().astype(float)
        return [{"score": i, "count": int((vals.round() == i).sum())}
                for i in range(1, scale_max + 1)]

    distribution  = _dist(scored["score"])
    distributions = {k: _dist(tmp[f"param_{k}"]) for k in param_keys}
    param_avgs    = {k: _avg(tmp[f"param_{k}"].dropna().astype(float)) for k in param_keys}

    def _five_star(series):
        vals = series.dropna().astype(float)
        five = int((vals.round() >= scale_max).sum())
        return five, (round(five / len(vals) * 100, 1) if len(vals) else None), int(len(vals))

    five_star_count, five_star_pct, _ = _five_star(scored["score"])
    param_five_star = {}
    for k in param_keys:
        f, p, n = _five_star(tmp[f"param_{k}"])
        param_five_star[k] = {"count": f, "pct": p, "rated": n}

    # ── Feedback rate: rated feedbacks per ticket raised (needs ticket-session join) ──
    feedback_rate = None
    if total_tickets:
        rated_ct = int(len(scored))
        feedback_rate = {
            "feedbacks": rated_ct,
            "tickets": total_tickets,
            "pct": round(rated_ct / total_tickets * 100) if total_tickets else None,
            # Conventional round-half-up (not Python's banker's rounding) so
            # e.g. 2.5 reads as "1 in 3", matching everyday rounding intuition.
            "ratio": int(total_tickets / rated_ct + 0.5) if rated_ct else None,
        }

    # ── Hub Feedback Score classification on the (rounded) Overall score —
    #    on a 5-point scale: 1-2 detractor, 3 passive, 4-5 promoter. Generalized
    #    to other scales by the same 40%/60% split (still 1-2/3/4-5 at scale 5).
    detractor_max = round(scale_max * 0.4)   # 2 on a 5-pt scale
    passive_min = detractor_max + 1          # 3 on a 5-pt scale
    promoter_min = round(scale_max * 0.6) + 1  # 4 on a 5-pt scale

    def _nps_bucket(v):
        if pd.isna(v):
            return None
        r = round(v)
        if r >= promoter_min:
            return "promoter"
        if r <= detractor_max:
            return "detractor"
        return "passive"

    def _range_label(lo, hi):
        return f"{lo}–{hi}" if hi > lo else str(lo)

    nps_src = scored.copy()
    nps_src["_bucket"] = nps_src["score"].apply(_nps_bucket)
    nps_counts = {b: int((nps_src["_bucket"] == b).sum()) for b in ("promoter", "passive", "detractor")}
    nps_total = sum(nps_counts.values())

    # Respondents who submitted without a name (sheet stores this as "Anonymous",
    # "anon", "N/A", etc). Promoters keep excluding them, since a happy
    # anonymous respondent isn't someone to call out by name — but Passives
    # and Detractors surface them (merged into a single "Anonymous" entry) so
    # unhappy anonymous feedback doesn't just vanish from the Top-3 list.
    _ANONYMOUS = {"anonymous", "anon", "n/a", "na"}

    def _top_fls(bucket, n=3, exclude_anon=True):
        grp = nps_src[(nps_src["_bucket"] == bucket) & (nps_src["requester"] != "")].copy()
        is_anon = grp["requester"].str.strip().str.lower().isin(_ANONYMOUS)
        if exclude_anon:
            grp = grp[~is_anon]
        else:
            grp.loc[is_anon, "requester"] = "Anonymous"
        counts = grp.groupby("requester").size().sort_values(ascending=False).head(n)
        result = []
        for name, c in counts.items():
            segs = grp.loc[grp["requester"] == name, "fl_segment"]
            segs = segs[segs != ""]
            fl = segs.mode().iat[0] if len(segs) else ""
            result.append({"name": name, "count": int(c), "fl": fl})
        return result

    nps = {
        "promoters": nps_counts["promoter"], "passives": nps_counts["passive"], "detractors": nps_counts["detractor"],
        "promoter_pct":  round(nps_counts["promoter"]  / nps_total * 100, 1) if nps_total else None,
        "passive_pct":   round(nps_counts["passive"]   / nps_total * 100, 1) if nps_total else None,
        "detractor_pct": round(nps_counts["detractor"] / nps_total * 100, 1) if nps_total else None,
        "score": round((nps_counts["promoter"] - nps_counts["detractor"]) / nps_total * 100, 1) if nps_total else None,
        "detractor_range": _range_label(1, detractor_max),
        "passive_range":   _range_label(passive_min, promoter_min - 1),
        "promoter_range":  _range_label(promoter_min, scale_max),
        "top_promoters":  _top_fls("promoter"),
        "top_passives":   _top_fls("passive", exclude_anon=False),
        "top_detractors": _top_fls("detractor", exclude_anon=False),
    }

    # Inflow per period + avg score + per-specialist split (for stacked bars)
    by_period = []
    dated = scored[scored["date"].notna()]
    if len(dated):
        freq = "W" if group_by == "week" else "M"
        g = dated.copy()
        g["_p"] = g["date"].dt.to_period(freq).apply(lambda p: p.start_time.date())
        for p, grp in sorted(g.groupby("_p"), key=lambda kv: kv[0]):
            by_period.append({
                "period": str(p),
                "label": _period_label(p, group_by),
                "count": int(len(grp)),
                "avg_score": _avg(grp["score"].astype(float)),
                "by_user": {u: int(c) for u, c in grp[grp["user"] != ""].groupby("user").size().items()},
            })

    def _group(col, with_params=False, top_n=None, universe=None, ticket_col=None):
        """`universe`, if given, is the FULL set of category values that can
        exist regardless of the current filters (e.g. every FL segment in the
        sheet) — any value in it with zero matches under the active filters
        still appears in the result at count 0, rather than silently
        disappearing. That's what lets "which FL segments got no feedback
        from this specialist" actually show up instead of just vanishing.

        `ticket_col`, if given (and a ticket session is connected), is the
        matching column on the TICKET sheet (e.g. "assigned_to" for a
        per-specialist group) — adds "tickets" (tickets raised/handled) and
        "feedback_rate_pct" (feedbacks ÷ tickets) to each row."""
        by_val = {}
        for val, grp in scored.groupby(col):
            if not val:
                continue
            row = {
                col: val,
                "count": int(len(grp)),
                "avg_score": _avg(grp["score"].astype(float)),
            }
            if with_params:
                row["params"] = {
                    k: _avg(grp[f"param_{k}"].dropna().astype(float))
                    for k in param_keys
                }
            by_val[val] = row
        for val in (universe or []):
            if val and val not in by_val:
                row = {col: val, "count": 0, "avg_score": None}
                if with_params:
                    row["params"] = {k: None for k in param_keys}
                by_val[val] = row
        if ticket_col and tdf is not None and ticket_col in tdf.columns:
            ticket_counts = tdf[ticket_col].astype(str).str.strip().value_counts()
            for val, row in by_val.items():
                t_ct = int(ticket_counts.get(str(val).strip(), 0))
                row["tickets"] = t_ct
                row["feedback_rate_pct"] = round(row["count"] / t_ct * 100) if t_ct else None
        out = sorted(by_val.values(), key=lambda x: x["count"], reverse=True)
        return out[:top_n] if top_n else out

    # Entries: independent Specialist/Service filters, page-level date range still applies
    entries_df = _apply_filters(df, entries_user, entries_service)
    entries = entries_df.sort_values("date", ascending=False)
    entries_rows = [
        {
            "date": r["date"].date().isoformat() if pd.notna(r["date"]) else None,
            "user": r["user"], "service": r["service"], "ticket": r["ticket"],
            "requester": r["requester"],
            "score": float(r["score"]) if pd.notna(r["score"]) else None,
            # The four rating parameters behind the overall score, so an entry
            # can be read without going back to the cards above: a 3 that is
            # 5/5/5 on everything but timeliness is a different comment from a
            # 3 that is weak throughout.
            "params": {
                k: (float(r[f"param_{k}"]) if pd.notna(r[f"param_{k}"]) else None)
                for k in param_keys
            },
            "comment": r["comment"],
        }
        for _, r in entries.iterrows()
        if pd.notna(r["score"]) or r["comment"]
    ]

    return {
        "columns_detected": {k: v for k, v in mapping.items()},
        "scale_max": scale_max,
        "param_keys": param_keys,
        "total": int(len(tmp)),
        "rated": int(len(scored)),
        "avg_score": _avg(scores),
        "five_star_count": five_star_count,
        "five_star_pct": five_star_pct,
        "param_five_star": param_five_star,
        "feedback_rate": feedback_rate,
        "nps": nps,
        "distribution": distribution,
        "distributions": distributions,
        "param_avgs": param_avgs,
        "by_period": by_period,
        "by_service": _group("service", with_params=True, ticket_col="sub_category"),
        "by_user": _group("user", with_params=True, ticket_col="assigned_to"),
        "by_requester": _group("requester", top_n=12),
        "by_fl": _group("fl_segment", top_n=12, universe=fl_segments, ticket_col="team"),
        "has_fl_segment": bool(mapping.get("fl_segment")),
        "by_area": _group("area", top_n=12, universe=areas, ticket_col="area") if has_area else [],
        "has_area": has_area,
        "users": users,
        "services": services,
        "areas": areas,
        "fl_segments": fl_segments,
        "entries": entries_rows,
    }


# ── AI proxy endpoints ─────────────────────────────────────────────────────────
# Key is read from the OPENAI_API_KEY environment variable set in Railway.
# Never hardcode a key in this file.

_OPENAI_KEY = os.environ.get("OPENAI_API_KEY", "")

class ChatBody(BaseModel):
    messages: List[dict]

class GenerateBody(BaseModel):
    prompt: str
    max_tokens: int = 150

@app.post("/api/chat")
async def chat_stream(body: ChatBody):
    if not _OPENAI_KEY:
        raise HTTPException(503, "OpenAI API key not configured on server")

    async def stream_generator():
        client = AsyncOpenAI(api_key=_OPENAI_KEY)
        async_stream = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=body.messages,
            stream=True,
        )
        async for chunk in async_stream:
            content = chunk.choices[0].delta.content
            if content:
                yield f"data: {json.dumps({'choices': [{'delta': {'content': content}}]})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.post("/api/generate")
async def generate_text(body: GenerateBody):
    if not _OPENAI_KEY:
        raise HTTPException(503, "OpenAI API key not configured on server")
    client = AsyncOpenAI(api_key=_OPENAI_KEY)
    resp = await client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": body.prompt}],
        temperature=0.4,
        max_tokens=body.max_tokens,
    )
    return {"content": resp.choices[0].message.content.strip()}


@app.get("/api/sessions/{sid}/insights")
async def get_insights(
    sid: str,
    date_from:    Optional[str] = Query(None),
    date_to:      Optional[str] = Query(None),
    sub_category: Optional[str] = Query(None),
):
    """Generate AI-powered insights from ticket data for the given date range."""
    if not _OPENAI_KEY:
        raise HTTPException(503, "OpenAI API key not configured on server")

    df = _get_session(sid)
    filtered = _filter_by_range(df, "created_date", date_from, date_to)
    if sub_category and "sub_category" in filtered.columns:
        filtered = filtered[filtered["sub_category"] == sub_category]
    total = len(filtered)

    if total == 0:
        raise HTTPException(400, "No tickets found for the selected filters.")

    today = date.today()

    # ── Build metrics snapshot ────────────────────────────────────────────────

    # Volume stats
    open_tickets   = int((~filtered["state"].isin(EXCLUDED_STATES)).sum()) if "state" in filtered.columns else 0
    closed_tickets = int(filtered["state"].isin(EXCLUDED_STATES).sum()) if "state" in filtered.columns else 0

    # SLA performance per service
    sla_stats: list[dict] = []
    if "sub_category" in filtered.columns and "created_date" in filtered.columns:
        for svc, days_allowed in SLA_RULES.items():
            svc_df = filtered[filtered["sub_category"] == svc]
            if len(svc_df) == 0:
                continue
            svc_df = svc_df.copy()
            svc_df["sla_due"] = svc_df["created_date"].apply(lambda d: add_working_days(d, days_allowed))
            open_svc  = svc_df[~svc_df["state"].isin(EXCLUDED_STATES)] if "state" in svc_df.columns else svc_df
            overdue   = int((open_svc["sla_due"] < pd.Timestamp(today)).sum()) if len(open_svc) else 0
            closed_svc = svc_df[svc_df["state"].isin(EXCLUDED_STATES)] if "state" in svc_df.columns else pd.DataFrame()
            on_time    = 0
            if len(closed_svc) and "closed_date" in closed_svc.columns:
                on_time = int((closed_svc["closed_date"] <= closed_svc["sla_due"]).sum())
            sla_stats.append({
                "service":     svc,
                "total":       len(svc_df),
                "open":        len(open_svc),
                "overdue":     overdue,
                "closed_on_time": on_time,
            })

    # Resolution time (closed tickets only)
    avg_resolution_days: Optional[float] = None
    if "closed_date" in filtered.columns and "created_date" in filtered.columns:
        closed_df = filtered[filtered["state"].isin(EXCLUDED_STATES)].copy() if "state" in filtered.columns else filtered.copy()
        if len(closed_df):
            closed_df["res_days"] = (closed_df["closed_date"] - closed_df["created_date"]).dt.days
            valid = closed_df["res_days"].dropna()
            valid = valid[valid >= 0]
            if len(valid):
                avg_resolution_days = round(float(valid.mean()), 1)

    # Top areas by volume
    area_breakdown: list[dict] = []
    if "area" in filtered.columns:
        area_vc = filtered["area"].value_counts().head(8)
        area_breakdown = [{"area": str(k), "tickets": int(v)} for k, v in area_vc.items()]

    # Top teams by volume
    team_breakdown: list[dict] = []
    if "team" in filtered.columns:
        team_vc = filtered["team"].value_counts().head(8)
        team_breakdown = [{"team": str(k), "tickets": int(v)} for k, v in team_vc.items()]

    # Top assignees by volume
    assignee_breakdown: list[dict] = []
    if "assigned_to" in filtered.columns:
        asgn_vc = filtered["assigned_to"].value_counts().head(10)
        assignee_breakdown = [{"assignee": str(k), "tickets": int(v)} for k, v in asgn_vc.items()]

    # Inflow by month
    monthly_inflow: list[dict] = []
    if "created_date" in filtered.columns:
        tmp = filtered.copy()
        tmp["month"] = tmp["created_date"].dt.to_period("M")
        mo_vc = tmp.groupby("month").size().sort_index()
        monthly_inflow = [{"month": str(m), "tickets": int(c)} for m, c in mo_vc.items()]

    # Backlog age buckets (open tickets only)
    backlog_buckets: dict = {}
    if "state" in filtered.columns and "created_date" in filtered.columns:
        open_df = filtered[~filtered["state"].isin(EXCLUDED_STATES)].copy()
        if len(open_df):
            open_df["age"] = (pd.Timestamp(today) - open_df["created_date"]).dt.days
            b = {"<7d": 0, "7-30d": 0, "30-90d": 0, ">90d": 0}
            for age in open_df["age"].dropna():
                if age < 7:   b["<7d"]   += 1
                elif age < 30: b["7-30d"]  += 1
                elif age < 90: b["30-90d"] += 1
                else:          b[">90d"]   += 1
            backlog_buckets = b

    # ── Build prompt ──────────────────────────────────────────────────────────
    date_range_str = f"{date_from or 'beginning'} to {date_to or 'today'}"
    scope_str = f"service: {sub_category}" if sub_category else "all services"

    prompt = f"""You are a senior operations analyst reviewing ticket data for a marketing services hub.
Analyse the following metrics snapshot for the period {date_range_str} ({scope_str}) and return a structured JSON response.

METRICS SNAPSHOT:
- Total tickets in range: {total}
- Open tickets: {open_tickets}
- Closed/resolved tickets: {closed_tickets}
- Average resolution time: {avg_resolution_days} days
- Top areas: {json.dumps(area_breakdown)}
- Top teams: {json.dumps(team_breakdown)}
- Top assignees (workload): {json.dumps(assignee_breakdown)}
- Monthly inflow trend: {json.dumps(monthly_inflow)}
- Open backlog age distribution: {json.dumps(backlog_buckets)}
- SLA performance per service: {json.dumps(sla_stats)}

Return ONLY a JSON object with exactly this structure (no markdown, no explanation):
{{
  "summary": "<2-3 sentence executive summary of overall performance>",
  "positives": [
    {{"title": "<short positive finding>", "detail": "<1-2 sentence explanation with numbers>"}}
  ],
  "negatives": [
    {{"title": "<short concern>", "detail": "<1-2 sentence explanation with numbers>"}}
  ],
  "anomalies": [
    {{"title": "<unusual pattern or outlier>", "detail": "<1-2 sentence explanation with numbers>"}}
  ],
  "improvements": [
    {{"title": "<actionable improvement suggestion>", "detail": "<1-2 sentence specific recommendation>"}}
  ]
}}

Rules:
- Each array must have 3-5 items
- Every item must cite specific numbers from the metrics
- "improvements" must be concrete and actionable
- Do not repeat the same point across categories
- Be direct and specific, avoid vague statements
"""

    ai_client = AsyncOpenAI(api_key=_OPENAI_KEY)
    resp = await ai_client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
        max_tokens=1800,
        response_format={"type": "json_object"},
    )

    raw = resp.choices[0].message.content.strip()
    try:
        insights = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(500, "AI returned invalid JSON — please retry.")

    return {
        **insights,
        "date_range": {"from": date_from or "", "to": date_to or ""},
        "total_tickets_analysed": total,
    }


# ── Beta attendance tracker ───────────────────────────────────────────────────
# Registered BEFORE the catch-all "/" static mount below, which would otherwise
# swallow these routes. Shares the Postgres connection and holiday calendar but
# is otherwise independent of the legacy Firebase tracker.
import attendance_api
import email_state_api
import sn_data_api
import journey_api
import sla_api
import title_check_api

attendance_api.configure(get_conn=_get_conn, holidays_by_year=HOLIDAYS_BY_YEAR,
                         diagnose=db_diagnosis)
email_state_api.configure(get_conn=_get_conn, diagnose=db_diagnosis)
def _invalidate_sn_cache(dataset: str) -> None:
    """A snapshot sync or a correction should be visible immediately, not after
    the tickets/feedback cache's normal TTL — otherwise an edit looks like it
    silently failed for up to five minutes."""
    if dataset == "tickets":
        _tickets_cache["ts"] = 0.0
    elif dataset == "feedback":
        _feedback_cache["ts"] = 0.0


sn_data_api.configure(get_conn=_get_conn, diagnose=db_diagnosis, on_change=_invalidate_sn_cache)
app.include_router(attendance_api.router)
app.include_router(email_state_api.router)
app.include_router(sn_data_api.router)
app.include_router(title_check_api.router)
journey_api.configure(get_conn=_get_conn, diagnose=db_diagnosis)
app.include_router(journey_api.router)


def _sla_ticket_frame() -> pd.DataFrame:
    """The current ServiceNow ticket snapshot, normalised.

    The SLA sheet carries no Area, frontline or title, and no timestamps — all
    of that comes from here, matched on ticket number.
    """
    rows, _meta = sn_data_api.load_rows("tickets")
    if not rows:
        return pd.DataFrame()
    return process_dataframe(pd.DataFrame(rows))


sla_api.configure(get_conn=_get_conn, diagnose=db_diagnosis,
                  ticket_frame=_sla_ticket_frame,
                  business_hours=business_hours_between)
app.include_router(sla_api.router)


# ── Serve KPI React app at /kpi/ and hub static tools at / ───────────────────
from fastapi.responses import FileResponse

_KPI_DIR = Path(__file__).parent / "dist"
_WEB_DIR = Path(__file__).parent / "web"

if _KPI_DIR.is_dir() and (_KPI_DIR / "assets").is_dir():
    app.mount("/kpi/assets", StaticFiles(directory=str(_KPI_DIR / "assets")), name="kpi-assets")

@app.get("/kpi", response_class=FileResponse, include_in_schema=False)
async def kpi_root():
    return FileResponse(str(_KPI_DIR / "index.html"))

@app.get("/kpi/{path:path}", response_class=FileResponse, include_in_schema=False)
async def kpi_spa(path: str):
    return FileResponse(str(_KPI_DIR / "index.html"))

if _WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
