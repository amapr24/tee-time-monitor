"""
Tee Time Monitor -- Miami-area courses (Chronogolf, WebTrac)
Checks multiple golf courses and sends Pushover push notifications
when new tee times appear.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack
import random
import re
import sys
import logging
import time
from datetime import date, timedelta, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from astral import LocationInfo
from astral.sun import sun
from jinja2 import Template

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

# ── Logging Configuration ──────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


class TeeTimeFetchError(RuntimeError):
    """A tee-time fetch failed (blocked, HTTP error, unparseable page).

    Distinct from a successful fetch that found no available slots: raising
    this leaves the previous cache untouched, so the published page keeps
    showing the last good data instead of a false "Fully Booked", and the
    next successful run does not re-alert slots that were already known.
    Chronogolf intermittently 403s GitHub Actions runners (observed
    2026-12-15: Miami Shores all-zero in 112 of 250 production runs while
    the widget showed bookable times), so failure must never look like
    an empty tee sheet.
    """

# ── Pushover credentials ───────────────────────────────────────────────────────

PUSHOVER_USER  = os.environ.get("PUSHOVER_USER")
PUSHOVER_TOKEN = os.environ.get("PUSHOVER_TOKEN")

# ── Course configuration ───────────────────────────────────────────────────────
# All Chronogolf courses use the club-widget JSON API (chronogolf_club_id /
# course_id / affiliation_type_id; affiliation is the South Florida Resident
# category for Lakes/Beach/Normandy and Resident Public for Miami Shores,
# verified live 2026-12-15 — resident inventory matches public, prices are
# resident). The marketplace `url` remains as the scrape-fallback page and public listing.

COURSES = [
    {
        "name":           "Miami Lakes",
        "address":        "6801 Miami Lakes Dr, Miami Lakes",
        "phone":          "(305) 820-8088",
        "website":        "https://www.miamilakesgolf.com/",
        "type":           "chronogolf",
        "url":            "https://www.chronogolf.com/club/miami-lakes-golf-club",
        "chronogolf_club_id": 19744,
        "chronogolf_course_id": 27983,
        "chronogolf_affiliation_type_id": 147847,  # South Florida Resident
        "holes":          18,
        "group_size":     4,
        "tee_time_min":   6,
        "tee_time_max":   15,
        "cache_file":     "cache_miami_lakes.json",
        "skip_past_dates": True,
        "booking_window_days": 5,
    },
    {
        "name":           "Miami Beach",
        "address":        "2301 Alton Rd, Miami Beach",
        "phone":          "(305) 532-3350",
        "website":        "https://miamibeachgolfclub.com/",
        "type":           "chronogolf",
        "url":            "https://www.chronogolf.com/club/miami-beach-golf-club",
        "chronogolf_club_id": 4135,
        "chronogolf_course_id": 4795,
        "chronogolf_affiliation_type_id": 98170,  # South Florida Resident
        "holes":          18,
        "group_size":     4,
        "tee_time_min":   8,
        "tee_time_max":   14,
        "cache_file":     "cache_miami_beach.json",
        "skip_past_dates": True,
        "booking_window_days": 5,
    },
    {
        "name":           "Normandy Shores",
        "address":        "2401 Biarritz Dr, Miami Beach",
        "phone":          "(305) 868-6502",
        "website":        "https://www.normandyshoresgolfclub.com/",
        "type":           "chronogolf",
        "url":            "https://www.chronogolf.com/club/normandy-shores-golf-course",
        "chronogolf_club_id": 4163,
        "chronogolf_course_id": 4835,
        "chronogolf_affiliation_type_id": 98169,  # South Florida Resident
        "holes":          18,
        "group_size":     4,
        "tee_time_min":   8,
        "tee_time_max":   14,
        "cache_file":     "cache_normandy.json",
        "skip_past_dates": True,
        "booking_window_days": 5,
    },
    {
        "name":           "Miami Shores",
        "address":        "10000 Biscayne Blvd, Miami Shores",
        "phone":          "(305) 795-2360",
        "website":        "https://www.miamishoresgolf.com/",
        "type":           "chronogolf",
        # Marketplace slug (miami-shores-cc) returns no tee times during the
        # management transition; inventory is exposed via the club booking widget API.
        "url":            "https://www.chronogolf.com/club/19871/widget?medium=widget&source=club",
        "chronogolf_club_id": 19871,
        "chronogolf_course_id": 28341,
        "chronogolf_affiliation_type_id": 153007,
        "holes":          18,
        "group_size":     4,
        "tee_time_min":   8,
        "tee_time_max":   14,
        "cache_file":     "cache_miami_shores.json",
        "skip_past_dates": True,
        "booking_window_days": 5,
    },
    {
        "name":           "Plantation Preserve",
        "address":        "7050 W Broward Blvd, Plantation",
        "phone":          "(954) 585-5020",
        "website":        "https://www.plantation.org/government/departments/parks-recreation/plantation-preserve-golf-course-club",
        "type":           "webtrac",
        "url":            "https://parks.plantation.org/webtrac/web/search.html?module=GR&display=Detail",
        "tee_time_min":   8,
        "tee_time_max":   14,
        "cache_file":     "cache_plantation.json",
        "skip_past_dates": True,
        "booking_window_days": 5,
        "default_collapsed": True,
    },
]

ET = ZoneInfo("America/New_York")


def _now_et() -> datetime:
    """Current instant in America/New_York; tests may monkeypatch."""
    return datetime.now(ET)


DAY_NAMES = {
    0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday",
    4: "Friday",  5: "Saturday", 6: "Sunday",
}
CACHE_DIR = Path(".")
MIAMI = LocationInfo("Miami", "USA", "America/New_York", 25.7617, -80.1918)

# Weekday ints Mon=0 … Sun=6. Default Fri–Sun; add e.g. (3,) for Thursday scraping + UI.
DEFAULT_SCRAPE_WEEKDAYS: tuple[int, ...] = (4, 5, 6)
EXTRA_SCRAPE_WEEKDAYS: tuple[int, ...] = ()

# Inclusive ET date ranges during which Pushover alerts are silenced
# (travel). Scraping, cache updates, and the dashboard/widget keep
# running, so slots seen during a blackout are already "known" when
# alerts resume -- no alert storm on the first run back.
ALERT_BLACKOUTS: tuple[tuple[date, date], ...] = (
    (date(2026, 12, 25), date(2027, 1, 7)),  # Puerto Rico trip
)


def alerts_silenced(today: date | None = None) -> bool:
    """True when today (ET) falls inside an alert blackout range."""
    today = today or _now_et().date()
    return any(start <= today <= end for start, end in ALERT_BLACKOUTS)

@lru_cache(maxsize=32)
def get_sunset(target_date: date) -> datetime | None:
    try:
        return sun(MIAMI.observer, date=target_date, tzinfo=ET)["sunset"]
    except Exception as e:
        logger.error(f"Sunset calc failed for {target_date}: {e}")
        return None

def get_sunset_cutoff(target_date: date, fallback_hour: int) -> datetime | int:
    """Effective upper bound for playable tee times: sunset − 4 h 10 m.
    Falls back to the course's configured hour if the sunset calc fails."""
    sunset = get_sunset(target_date)
    return sunset - timedelta(hours=4, minutes=10) if sunset else fallback_hour

def get_monitor_dates() -> list[date]:
    """Dates in the next 7 days whose weekday is included in scrape config (ET)."""
    today = _now_et().date()
    wds = set(DEFAULT_SCRAPE_WEEKDAYS) | set(EXTRA_SCRAPE_WEEKDAYS)
    return [
        today + timedelta(days=i)
        for i in range(7)
        if (today + timedelta(days=i)).weekday() in wds
    ]


def days_ahead(target_date: date) -> int:
    return (target_date - _now_et().date()).days


def is_within_booking_window(course: dict, target_date: date) -> bool:
    bw = course.get("booking_window_days")
    if bw is None:
        return True
    return days_ahead(target_date) <= bw


def visible_dates_for_course(course: dict, monitor_dates: list[date]) -> list[date]:
    return [d for d in monitor_dates if is_within_booking_window(course, d)]

def is_within_window(time_str: str, t_min: int, t_max_dt: datetime | int) -> bool:
    try:
        parts = time_str.strip().split()
        hour, minute = int(parts[0].split(":")[0]), int(parts[0].split(":")[1])
        ampm = parts[1].upper() if len(parts) > 1 else "AM"
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        if isinstance(t_max_dt, datetime):
            slot_minutes = hour * 60 + minute
            cutoff_minutes = t_max_dt.hour * 60 + t_max_dt.minute
            return t_min * 60 <= slot_minutes <= cutoff_minutes
        return t_min <= hour <= int(t_max_dt)
    except Exception:
        return False

def is_slot_in_past(time_str: str, target_date: date) -> bool:
    """True if this slot's clock time is before the current *minute* (ET) on target_date.

    Same-minute tee times stay visible for the whole minute (scrapes only know HH:MM).
    """
    if target_date != _now_et().date():
        return False
    try:
        parts = time_str.strip().split()
        hour, minute = map(int, parts[0].split(":"))
        ampm = parts[1].upper() if len(parts) > 1 else "AM"
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        now_et = _now_et()
        # Compare at minute resolution so a tee time in the current clock minute still shows.
        now_minute = now_et.replace(second=0, microsecond=0)
        slot_dt = datetime.combine(target_date, datetime.min.time()).replace(
            hour=hour, minute=minute, second=0, microsecond=0, tzinfo=ET
        )
        return slot_dt < now_minute
    except Exception:
        return True


_HOLE_COUNT_RE = re.compile(r"(\d+)\s*holes?\b", re.I)


def slot_is_18_holes(slot: dict) -> bool:
    """Keep only 18-hole rounds; empty/missing holes counts as 18 (site default)."""
    raw = (slot.get("holes") or "").strip()
    if not raw:
        return True
    m = _HOLE_COUNT_RE.search(raw)
    if m:
        return int(m.group(1)) == 18
    return bool(re.search(r"\b18\b", raw))


def normalize_monitor_slots(slots: list[dict]) -> list[dict]:
    """18-hole foursome focus: drop non-18 offerings and strip price (not used downstream)."""
    out: list[dict] = []
    for s in slots:
        if not slot_is_18_holes(s):
            continue
        row = {k: v for k, v in s.items() if k != "price"}
        out.append(row)
    return out

def deduplicate_slots(slots: list[dict], t_min: int, t_max: int) -> list[dict]:
    seen, out = set(), []
    for slot in slots:
        if not is_within_window(slot.get("time", ""), t_min, t_max):
            continue
        key = (slot.get("time", "").strip().upper(),)
        if key not in seen:
            seen.add(key)
            out.append(slot)
    return out

_PRICE_RE       = re.compile(r"\$[\d,.]+")
_CHRONO_12H_RE  = re.compile(r"(\d{1,2}:\d{2})\s*(AM|PM)", re.I)
_CHRONO_24H_RE  = re.compile(r"\b([01]?\d|2[0-3]):(\d{2})\b")
_CHRONO_HOLE_RE = re.compile(r"(\d+)\s*hole", re.I)
_WEBTRAC_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
_LEADING_INT_RE  = re.compile(r"\d+")

def _collapse(raw: str) -> str:
    return re.sub(r"\s+", " ", raw or "").strip()

def _normalize_time_label(time_str: str) -> str:
    t = _collapse(time_str)
    return re.sub(r"\b(am|pm)\b", lambda m: m.group(1).upper(), t, flags=re.I)

def parse_chronogolf_card(raw: str) -> dict | None:
    raw = _collapse(raw)
    if len(raw) < 3:
        return None
    time = ""
    m12 = _CHRONO_12H_RE.search(raw)
    if m12:
        time = f"{m12.group(1)} {m12.group(2).upper()}"
    else:
        m24 = _CHRONO_24H_RE.search(raw)
        if m24:
            h, minute = int(m24.group(1)), m24.group(2)
            ampm = "PM" if h >= 12 else "AM"
            if h > 12:
                h -= 12
            if h == 0:
                h = 12
            time = f"{h}:{minute} {ampm}"
    if not time:
        return None
    hole, price = _CHRONO_HOLE_RE.search(raw), _PRICE_RE.search(raw)
    return {
        "time":  time,
        "holes": f"{hole.group(1)} holes" if hole else "",
        "price": price.group(0) if price else "",
    }

def _format_chrono_24h(h: int, minute: str) -> str:
    ampm = "PM" if h >= 12 else "AM"
    if h > 12:
        h -= 12
    if h == 0:
        h = 12
    return f"{h}:{minute} {ampm}"


def parse_chronogolf_club_api(entries: list, *, holes: int = 18) -> list[dict]:
    """Parse /marketplace/clubs/{id}/teetimes JSON (club widget API)."""
    out, seen = [], set()
    for entry in entries or []:
        if entry.get("out_of_capacity"):
            continue
        start = entry.get("start_time") or ""
        m = _CHRONO_24H_RE.search(start)
        if not m:
            continue
        time_str = _format_chrono_24h(int(m.group(1)), m.group(2))
        key = (time_str, f"{holes} holes")
        if key in seen:
            continue
        seen.add(key)
        price = ""
        fees = entry.get("green_fees") or []
        if fees and fees[0].get("price") is not None:
            price = f"${fees[0]['price']:.2f}"
        out.append({"time": time_str, "holes": f"{holes} holes", "price": price})
    return out


def chronogolf_club_teetimes_url(course: dict, target_date: date) -> str:
    """Club-widget API URL for one date (shared by the browser and requests paths)."""
    params = [
        ("date", target_date.isoformat()),
        ("course_id", str(course["chronogolf_course_id"])),
        ("nb_holes", str(course.get("holes", 18))),
    ]
    params.extend(
        ("affiliation_type_ids[]", str(course["chronogolf_affiliation_type_id"]))
        for _ in range(course.get("group_size", 4))
    )
    club_id = course["chronogolf_club_id"]
    return f"https://www.chronogolf.com/marketplace/clubs/{club_id}/teetimes?{urlencode(params)}"


def _parse_club_teetimes_payload(course: dict, target_date: date, data) -> list[dict]:
    if not isinstance(data, list):
        raise TeeTimeFetchError(
            f"[{course['name']}] {target_date}: unexpected club teetimes response: {type(data).__name__}"
        )
    return parse_chronogolf_club_api(data, holes=course.get("holes", 18))


def fetch_chronogolf_club_teetimes(course: dict, target_date: date, *, attempts: int = 3) -> list[dict]:
    """Fetch tee times from the Chronogolf club widget API via plain requests.

    Raises TeeTimeFetchError on failure instead of returning [] — an empty
    list means "fetched fine, nothing bookable" and overwrites the cache,
    so a 403 must never be reported that way. Transient failures (403/429/
    5xx, network errors, non-list payloads) are retried with backoff; other
    HTTP statuses (e.g. 422 out-of-booking-range) fail immediately.
    """
    club_id = course["chronogolf_club_id"]
    url = chronogolf_club_teetimes_url(course, target_date)
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json",
                    "Referer": f"https://www.chronogolf.com/club/{club_id}/widget",
                },
                timeout=30,
            )
            if resp.status_code != 200:
                error = TeeTimeFetchError(
                    f"[{course['name']}] {target_date}: club teetimes API HTTP {resp.status_code}"
                )
                if resp.status_code not in (403, 429) and resp.status_code < 500:
                    raise error
                last_error = error
            else:
                try:
                    return _parse_club_teetimes_payload(course, target_date, resp.json())
                except TeeTimeFetchError as e:
                    last_error = e  # unexpected shape — treat as transient, retry
        except TeeTimeFetchError:
            raise
        except Exception as e:  # network error, bad JSON, unexpected payload shape
            last_error = e
        if attempt < attempts - 1:
            logger.warning(
                f"[{course['name']}] {target_date}: club teetimes API attempt "
                f"{attempt + 1}/{attempts} failed ({last_error}); retrying."
            )
            time.sleep(2 ** attempt)
    raise TeeTimeFetchError(
        f"[{course['name']}] {target_date}: club teetimes API error after {attempts} attempts: {last_error}"
    ) from last_error


async def fetch_chronogolf_club_teetimes_via_browser(context, course: dict, target_date: date) -> list[dict]:
    """Fetch the club API from inside the booking-widget page in Chromium.

    Same-origin fetch from a real browser (cookies, TLS and JS fingerprint
    included) is far less likely to trip Chronogolf's bot filtering than a
    bare requests call from a datacenter IP. Raises TeeTimeFetchError on
    any failure so the caller can fall back / preserve the cache.
    """
    url = chronogolf_club_teetimes_url(course, target_date)
    # Host page for the same-origin fetch: the club booking widget, for every
    # club-API course (marketplace landing pages are heavier and noisier).
    widget_url = (
        f"https://www.chronogolf.com/club/{course['chronogolf_club_id']}/widget"
        "?medium=widget&source=club"
    )
    page = await context.new_page()
    try:
        await goto_with_retry(page, widget_url, attempts=2, wait_until="domcontentloaded", timeout=30_000)
        result = await asyncio.wait_for(
            page.evaluate(
                """async (url) => {
                    const resp = await fetch(url, {headers: {"Accept": "application/json"}});
                    return {status: resp.status, text: await resp.text()};
                }""",
                url,
            ),
            timeout=30,
        )
    except TeeTimeFetchError:
        raise
    except Exception as e:
        raise TeeTimeFetchError(
            f"[{course['name']}] {target_date}: club teetimes browser fetch failed: {e}"
        ) from e
    finally:
        await page.close()
    if result["status"] != 200:
        raise TeeTimeFetchError(
            f"[{course['name']}] {target_date}: club teetimes API HTTP {result['status']} (browser)"
        )
    try:
        data = json.loads(result["text"])
    except Exception as e:
        raise TeeTimeFetchError(
            f"[{course['name']}] {target_date}: club teetimes API returned non-JSON (browser)"
        ) from e
    return _parse_club_teetimes_payload(course, target_date, data)


async def fetch_club_teetimes(context, course: dict, target_date: date) -> list[dict]:
    """Club-API fetch with two independent chances: browser first, requests fallback.

    Only a successful fetch may return a list (possibly empty). If both
    paths fail, TeeTimeFetchError propagates and check_course preserves
    the previous cache for this date.
    """
    if context is not None:
        try:
            return await fetch_chronogolf_club_teetimes_via_browser(context, course, target_date)
        except Exception as e:
            logger.warning(
                f"[{course['name']}] {target_date}: browser club fetch failed ({e}); "
                "falling back to plain requests."
            )
    # Blocking requests call — keep it off the event loop so a slow API
    # response doesn't stall the other courses' scrapes.
    return await asyncio.to_thread(fetch_chronogolf_club_teetimes, course, target_date)


def chronogolf_book_url(course: dict, d: date) -> str:
    if course.get("chronogolf_club_id"):
        gs = course.get("group_size", 4)
        aff = course["chronogolf_affiliation_type_id"]
        aff_ids = ",".join([str(aff)] * gs)
        return (
            f"https://www.chronogolf.com/club/{course['chronogolf_club_id']}/widget"
            f"?medium=widget&source=club#?date={d.isoformat()}"
            f"&course_id={course['chronogolf_course_id']}"
            f"&nb_holes={course.get('holes', 18)}"
            f"&affiliation_type_ids={aff_ids}"
        )
    return (
        f"{course['url']}?date={d.isoformat()}"
        f"&step=teetimes&holes={course.get('holes', 18)}"
        f"&coursesIds=&deals=false&groupSize={course.get('group_size', 4)}"
    )


def course_book_url(course: dict) -> str:
    """Course-level booking link for the card header (not date-specific).

    For Chronogolf *marketplace* courses, deep-link straight into today's full
    tee-sheet calendar (`step=teetimes`) with the holes/group-size filters left
    empty (`holes=`, `groupSize=0`) so every available time shows — rather than
    the club landing page's course-info view with its small booking widget that
    makes you hunt for a day before you can reach the tee sheet. Club-API
    courses link to their booking widget; WebTrac (Plantation) already points
    its `url` straight at the booking interface, so use it as-is."""
    if course["type"] == "chronogolf" and course.get("chronogolf_club_id"):
        return (
            f"https://www.chronogolf.com/club/{course['chronogolf_club_id']}/widget"
            "?medium=widget&source=club"
        )
    if course["type"] == "chronogolf":
        today = _now_et().date()
        return (
            f"{course['url']}?date={today.isoformat()}"
            f"&step=teetimes&holes=&coursesIds=&deals=false&groupSize=0"
        )
    return course["url"]


# Empty-state wording Chronogolf shows on a genuinely empty tee sheet
# ("No tee times found — Adjust your filters or select another date.",
# observed on the marketplace pages; variants included so a copy tweak
# doesn't turn real empty days into fetch failures).
_CHRONO_EMPTY_MARKERS = (
    "no tee times found",
    "no tee times available",
    "no available tee times",
    "adjust your filters or select another date",
)


def chronogolf_says_no_tee_times(body_text: str) -> bool:
    body = (body_text or "").lower()
    return any(marker in body for marker in _CHRONO_EMPTY_MARKERS)


def parse_chronogolf(card_texts: list[str], body_text: str = "") -> list[dict]:
    """Slots from tee-time cards only.

    There is deliberately no body-text fallback: harvesting every time-like
    string from the page invents slots out of notices ("The driving range
    will open at 9:00AM") on exactly the pages that are broken — a bot wall
    or layout change with no cards. No cards returns [], and
    chronogolf_scrape_result decides whether that is a genuine empty sheet
    (empty-state wording present) or a fetch failure worth preserving the
    cache over. body_text is accepted for that caller's convenience.
    """
    out, seen = [], set()
    for raw in card_texts:
        slot = parse_chronogolf_card(raw)
        if not slot:
            continue
        key = (slot["time"], slot["holes"])
        if key in seen:
            continue
        seen.add(key)
        out.append(slot)
    return out

def parse_webtrac_row(cells: list[str]) -> dict | None:
    if len(cells) < 6:
        return None
    m = _LEADING_INT_RE.search(cells[5] or "")
    # Only show slots with exactly 4 open spaces (the column contains available player count)
    if (int(m.group(0)) if m else 0) != 4:
        return None
        
    time = _normalize_time_label(cells[1] or "")
    if not _WEBTRAC_TIME_RE.search(time):
        return None
        
    return {
        "time":  time,
        "price": (cells[7] if len(cells) > 7 else "").strip(),
        "holes": (cells[3] if len(cells) > 3 else "").strip() or "18 Holes",
    }

def parse_webtrac(rows: list[list[str]]) -> list[dict]:
    out = []
    for row in rows:
        slot = parse_webtrac_row(row)
        if slot:
            out.append(slot)
    return out

async def human_delay(page, min_ms: int = 800, max_ms: int = 2200):
    await page.wait_for_timeout(random.randint(min_ms, max_ms))

async def goto_with_retry(page, url: str, *, attempts: int = 3, **kwargs):
    last_exc = None
    for i in range(attempts):
        try:
            return await page.goto(url, **kwargs)
        except Exception as e:
            last_exc = e
            if i == attempts - 1:
                break
            await asyncio.sleep(2 ** i)
    raise last_exc

def send_pushover(title: str, message: str, *, attempts: int = 3) -> bool:
    """Send a Pushover alert, retrying transient failures.

    Slots are written to the cache before the alert goes out, so a dropped
    alert is never re-sent — the slots stop being "new" next run. Retrying
    here is the only thing standing between a Pushover hiccup and a missed
    tee time. Returns True if delivered (or creds unset, i.e. local runs).
    """
    if not all([PUSHOVER_USER, PUSHOVER_TOKEN]):
        return True
    for attempt in range(attempts):
        try:
            resp = requests.post(
                "https://api.pushover.net/1/messages.json",
                data={
                    "token":    PUSHOVER_TOKEN,
                    "user":     PUSHOVER_USER,
                    "title":    title,
                    "message":  message,
                    "sound":    "cashregister",
                    "priority": 0,
                },
                timeout=10,
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            if attempt == attempts - 1:
                logger.error(f"Pushover error after {attempts} attempts: {e}")
            else:
                logger.warning(f"Pushover attempt {attempt + 1}/{attempts} failed ({e}); retrying.")
                time.sleep(2 ** attempt)
    return False

def course_needs_browser(course: dict) -> bool:
    """Every course uses the browser: marketplace/WebTrac scrapes need it, and
    club-API courses (Miami Shores) fetch through it first because bare
    requests calls get intermittently 403'd from datacenter IPs. The club
    path still falls back to plain requests when no browser is available."""
    return True

async def launch_browser(playwright):
    return await playwright.chromium.launch(
        headless=True,
        args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
    )

async def new_course_context(browser):
    context = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 900},
    )
    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return context

def chronogolf_scrape_result(card_texts: list[str], body_text: str, course: dict, target_date: date) -> list[dict]:
    """Slots from a scraped Chronogolf page, or TeeTimeFetchError if the page
    looks blocked/broken rather than genuinely empty.

    A real empty tee sheet says "no tee times found". No cards, no times in
    the body, and no such message means we almost certainly landed on a bot
    wall or a layout change — recording [] would overwrite the cache with a
    false "Fully Booked" (the marketplace courses zeroed together with
    Miami Shores in 50 of 250 production runs checked 2026-12-15). Same
    fail-loudly philosophy as scrape_webtrac's results-table check.
    """
    slots = parse_chronogolf(card_texts, body_text)
    if slots or chronogolf_says_no_tee_times(body_text):
        return slots
    raise TeeTimeFetchError(
        f"[{course['name']}] {target_date}: Chronogolf page had no tee-time cards "
        "and no 'no tee times found' message — suspected block/layout change."
    )


async def scrape_chronogolf(context, course: dict, target_date: date) -> list[dict]:
    base_url = course["url"]
    date_str = target_date.isoformat()
    url = f"{base_url}?date={date_str}&step=teetimes&holes={course.get('holes', 18)}&coursesIds=&deals=false&groupSize={course.get('group_size', 4)}"
    page = await context.new_page()
    try:
        await goto_with_retry(page, url, wait_until="networkidle", timeout=60_000)
        await human_delay(page, 3000, 6000)
        # Chronogolf silently redirects both past dates and unreleased future dates.
        # check_course only asks for in-window dates, so a redirect here is an
        # anomaly (block/closed date), not a genuine empty sheet: raise so the
        # cache is preserved instead of overwritten with [] — and never record
        # the landed page's (today's) slots under the requested date.
        if f"date={date_str}" not in page.url:
            raise TeeTimeFetchError(
                f"[{course['name']}] {target_date}: redirected to {page.url!r} — "
                "requested date not served."
            )
        card_texts, body_text = await page.evaluate("() => { const selectors = ['[class*=\"teetime-card\"]', '[class*=\"teetime\"]', '[class*=\"tee-time\"]', '[class*=\"green-fee\"]']; let cards = []; for (const sel of selectors) { const found = document.querySelectorAll(sel); if (found.length > 0) { cards = Array.from(found); break; } } return [cards.map(c => c.innerText), document.body.innerText]; }")
        return chronogolf_scrape_result(card_texts, body_text, course, target_date)
    finally:
        await page.close()

async def scrape_webtrac(context, course: dict, target_date: date) -> list[dict]:
    page = await context.new_page()
    try:
        base_url = course["url"].split("?")[0]
        # domcontentloaded + explicit element waits instead of networkidle:
        # the site's edge intermittently leaves connections hanging (bot
        # filtering), which stalls networkidle for the full timeout even when
        # the page itself arrived and is usable.
        await goto_with_retry(page, base_url + "?module=GR&display=Detail", attempts=2, wait_until="domcontentloaded", timeout=30_000)
        try:
            await page.wait_for_selector("#_csrf_token", state="attached", timeout=15_000)
        except Exception:
            pass  # token missing/late — evaluate below falls back to ""
        csrf = await page.evaluate("() => document.querySelector('#_csrf_token')?.value || ''")
        params = {
            "Action": "Start",
            "_csrf_token": csrf,
            "numberofplayers": "4",
            "begindate": target_date.strftime("%m/%d/%Y"),
            "begintime": "12:00 am",
            "numberofholes": "18",
            "display": "Detail",
            "module": "GR",
            "grwebsearch_buttonsearch": "yes",
        }
        await goto_with_retry(page, base_url + "?" + urlencode(params), attempts=2, wait_until="domcontentloaded", timeout=30_000)
        # The results table is server-rendered (WebTrac includes it even with
        # zero result rows). Its absence means a block/challenge page or a
        # layout change — fail the date loudly (cache preserved) rather than
        # record a false "no slots".
        await page.wait_for_selector("#grwebsearch_output_table", state="attached", timeout=15_000)
        rows = await page.evaluate("() => Array.from(document.querySelectorAll('#grwebsearch_output_table tbody tr')).map(row => Array.from(row.querySelectorAll('td')).map(td => td.innerText.trim()))")
        return parse_webtrac(rows)
    finally:
        await page.close()

# Preserved cache is only trustworthy for so long: past STALE_AFTER the page
# badges the data with when it was actually fetched, and past EXPIRE_AFTER
# the slots stop being shown at all — a slot preserved through a long outage
# was probably booked hours ago, and presenting it as available is worse
# than admitting the data is old. Runs are every ~10 minutes, so 30 minutes
# means ~3 consecutive failures for that course/date.
STALE_AFTER = timedelta(minutes=30)
EXPIRE_AFTER = timedelta(hours=2)
# A NEW badge means "appeared in the latest check", not "was new when this
# cache entry was written before an outage".
NEW_BADGE_MAX_AGE = timedelta(minutes=20)


def load_cache_entry(cache_file: Path, d: date) -> tuple[list[dict] | None, datetime | None]:
    """(slots, fetched_at) for a date; (None, None) if never fetched.

    Current format per date: {"slots": [...], "fetched_at": iso}. The old
    bare-list format still loads, with fetched_at None (unknown age —
    treated as stale, never expired, until the next successful fetch
    rewrites it).
    """
    try:
        if cache_file.exists():
            data = json.loads(cache_file.read_text())
            entry = data.get(d.isoformat())
            if isinstance(entry, list):
                return entry, None
            if isinstance(entry, dict) and isinstance(entry.get("slots"), list):
                fetched_at = None
                if entry.get("fetched_at"):
                    try:
                        fetched_at = datetime.fromisoformat(entry["fetched_at"])
                    except ValueError:
                        fetched_at = None
                return entry["slots"], fetched_at
    except Exception as e:
        logger.error(f"Cache load error for {d}: {e}")
    return None, None


def load_cache(cache_file: Path, d: date) -> list[dict] | None:
    return load_cache_entry(cache_file, d)[0]


def cache_age(fetched_at: datetime | None) -> timedelta | None:
    if fetched_at is None:
        return None
    return _now_et() - fetched_at


def save_cache(cache_file: Path, d: date, slots: list[dict]):
    all_cache = {}
    try:
        if cache_file.exists():
            content = cache_file.read_text().strip()
            if content:
                all_cache = json.loads(content)
    except Exception as e:
        logger.error(f"Cache read error for {d}: {e}")
    all_cache[d.isoformat()] = {"slots": slots, "fetched_at": _now_et().isoformat()}
    # Prune dates already in the past so the file (re-uploaded to the Actions
    # cache on every run) doesn't accumulate every date ever scraped.
    today_iso = _now_et().date().isoformat()
    all_cache = {k: v for k, v in all_cache.items() if k >= today_iso}
    try:
        cache_file.write_text(json.dumps(all_cache, indent=2))
    except Exception as e:
        logger.error(f"Cache write error for {d}: {e}")

def find_new_slots(old: list[dict], new: list[dict]) -> list[dict]:
    old_times = {t.get("time", "").strip().upper() for t in old}
    return [t for t in new if t.get("time", "").strip().upper() not in old_times]

async def check_day(context, course: dict, target_date: date):
    """Check a single date. Returns (new_slots, detected_label_or_None).
    detected_label is set on the first run that finds slots, for consolidated nudge in main()."""
    name = course["name"]
    t_min, t_max = course["tee_time_min"], get_sunset_cutoff(target_date, course["tee_time_max"])
    cache_file = CACHE_DIR / course["cache_file"]

    if course.get("skip_past_dates") and target_date < datetime.now(ET).date():
        return [], None

    if course["type"] == "chronogolf":
        if course.get("chronogolf_club_id"):
            # Club-widget JSON API: browser-context fetch first, plain
            # requests as fallback. Courses that also have a marketplace
            # page (url is a slug, not the widget) get one last chance via
            # the guarded marketplace scrape. If everything fails,
            # TeeTimeFetchError propagates and check_course preserves the
            # cache for this date.
            try:
                raw = await fetch_club_teetimes(context, course, target_date)
            except TeeTimeFetchError:
                if context is None or "/widget" in course["url"]:
                    raise
                logger.warning(
                    f"[{name}] {target_date}: club API failed; "
                    "falling back to marketplace scrape."
                )
                raw = await scrape_chronogolf(context, course, target_date)
        else:
            raw = await scrape_chronogolf(context, course, target_date)
    elif course["type"] == "webtrac":
        raw = await scrape_webtrac(context, course, target_date)
    else:
        return [], None

    raw = normalize_monitor_slots(raw)

    current_slots = [
        s for s in deduplicate_slots(raw, t_min, t_max)
        if not is_slot_in_past(s.get("time", ""), target_date)
    ]

    cached_slots = load_cache(cache_file, target_date)
    is_first_run = cached_slots is None
    new_slots = [] if is_first_run else find_new_slots(cached_slots, current_slots)

    new_slot_times = {s.get("time", "").strip().upper() for s in new_slots}
    for s in current_slots:
        s["is_new"] = s.get("time", "").strip().upper() in new_slot_times
    save_cache(cache_file, target_date, current_slots)

    if not current_slots:
        logging.info(f"[{name}] {target_date}: No slots available at all.")
        return [], None

    if is_first_run:
        date_label = target_date.strftime("%a %-d")
        logging.info(f"[{name}] {target_date}: First run – will include in detection nudge.")
        return new_slots, f"{name} – {date_label}"
    elif new_slots:
        logging.info(f"✨ NEW SLOT DETECTED: {name} on {target_date} ({len(new_slots)} new times)!")
    else:
        logging.info(f"[{name}] {target_date}: No new slots found (matches cache).")

    return new_slots, None

async def check_course(browser, course: dict, dates: list[date]) -> list[str]:
    """Scrape all dates for one course and group notifications by course.
    Courses share one browser but get their own context (cookies/UA isolation,
    so each course still looks like a returning human visitor). Club-API
    courses fetch through their context too (requests fallback if the
    browser is unavailable, e.g. Playwright not installed locally).
    Returns list of detected-date labels for main() to consolidate into one nudge."""
    context = await new_course_context(browser) if (browser and course_needs_browser(course)) else None
    course_new_slots = {}  # date -> list of slots
    detected_labels = []

    monitored = set(DEFAULT_SCRAPE_WEEKDAYS) | set(EXTRA_SCRAPE_WEEKDAYS)
    consecutive_failures = 0
    try:
        for d in dates:
            if not is_within_booking_window(course, d):
                continue
            try:
                new_slots, detected = await check_day(context, course, d)
                consecutive_failures = 0
                # Pushover for any weekday we actively monitor (default Fri–Sun; add extras in EXTRA_SCRAPE_WEEKDAYS).
                notify_day = d.weekday() in monitored
                if detected and notify_day:
                    detected_labels.append(detected)
                if new_slots and notify_day:
                    course_new_slots[d] = new_slots
            except Exception as e:
                logger.exception(f"Error checking {course['name']} on {d}: {e}")
                consecutive_failures += 1
                # Deliberately no early break: dates are always tried in
                # Fri→Sat→Sun order, so giving up after two failures would
                # starve Sunday on every run while Fri/Sat keep failing.
                # Typical runs finish in 1–2 minutes against a 20-minute job
                # timeout, so trying every date is affordable; the preserved
                # cache serves the dates that failed.
                if consecutive_failures >= 2:
                    logger.error(f"[{course['name']}] {consecutive_failures} consecutive failures — still trying remaining dates.")
            await asyncio.sleep(random.uniform(1.5, 3.5))

        if course_new_slots:
            subject = f"Tee Time Alert - {course['name']}"
            lines = []
            for d, slots in course_new_slots.items():
                times_str = ", ".join(s.get("time", "?") for s in slots)
                lines.append(f"{d.strftime('%a %-d')} - {times_str}")
            if course["type"] == "chronogolf":
                # Per-date deep links into the booking widget (one-tap booking).
                lines.extend(
                    f"\n{d.strftime('%a %-d')}: {chronogolf_book_url(course, d)}"
                    for d in course_new_slots
                )
            else:
                lines.append(f"\n{course['url']}")
            if alerts_silenced():
                logger.info(f"[{course['name']}] alert blackout -- suppressing Pushover for {len(course_new_slots)} date(s).")
            else:
                await asyncio.to_thread(send_pushover, subject, "\n".join(lines))

    finally:
        if context:
            await context.close()

    return detected_labels

APP_COURSE_IDS = {
    "Miami Beach":         "miami-beach",
    "Normandy Shores":     "normandy-shores",
    "Miami Shores":        "miami-shores",
    "Miami Lakes":         "miami-lakes",
    "Plantation Preserve": "plantation-preserve",
}

def _slot_to_app(slot: dict) -> dict:
    out = {"time": slot.get("time", "")}
    if slot.get("holes"):
        try:
            out["holes"] = int(str(slot["holes"]).split()[0])
        except Exception:
            pass
    if slot.get("is_new"):
        out["isNew"] = True
    return out

def generate_data_json():
    """Emit a single data.json the Miami Tee Times app reads."""
    dates_all = get_monitor_dates()
    courses_out = []
    for course in COURSES:
        app_id = APP_COURSE_IDS.get(course["name"])
        if not app_id:
            continue
        cache_file = CACHE_DIR / course["cache_file"]
        days_out = []
        for d in visible_dates_for_course(course, dates_all):
            t_max_day = get_sunset_cutoff(d, course["tee_time_max"])
            cached, fetched_at = load_cache_entry(cache_file, d)
            age = cache_age(fetched_at)
            expired = age is not None and age > EXPIRE_AFTER
            raw_slots = [] if expired else normalize_monitor_slots(cached or [])
            if age is None or age > NEW_BADGE_MAX_AGE:
                raw_slots = [{k: v for k, v in s.items() if k != "is_new"} for s in raw_slots]
            slots = [
                _slot_to_app(s)
                for s in deduplicate_slots(raw_slots, course["tee_time_min"], t_max_day)
                if not is_slot_in_past(s.get("time", ""), d)
            ]
            day_out = {"date": d.isoformat(), "slots": slots}
            # Additive freshness fields: when this date was last actually
            # fetched, and whether that is old enough to distrust. The app
            # can ignore them; slots are emptied once data expires.
            if fetched_at is not None:
                day_out["fetchedAt"] = fetched_at.isoformat()
            if age is None and cached is not None or (age is not None and age > STALE_AFTER):
                day_out["stale"] = True
            days_out.append(day_out)
        courses_out.append({"id": app_id, "days": days_out})

    payload = {
        "version": 1,
        "generatedAt": datetime.now(ET).isoformat(),
        "courses": courses_out,
    }
    Path("data.json").write_text(json.dumps(payload, indent=2))
    logger.info("data.json generated.")

def _slot_time_class(time_str: str, target_date: date, sunset_dt: datetime) -> str:
    try:
        t_str = time_str.strip().upper()
        is_pm = t_str.endswith("PM")
        time_parts = t_str.replace("AM", "").replace("PM", "").strip().split(":")
        h, m = int(time_parts[0]), int(time_parts[1]) if len(time_parts) > 1 else 0
        h_24 = h + 12 if is_pm and h != 12 else 0 if not is_pm and h == 12 else h
        slot_dt = datetime.combine(target_date, datetime.min.time()).replace(hour=h_24, minute=m, tzinfo=ET)
        if (sunset_dt - slot_dt).total_seconds() <= 16_200:
            return "slot--twilight"
        if h_24 < 10:
            return "slot--early"
        if h_24 < 12:
            return "slot--midday"
        return "slot--afternoon"
    except Exception:
        return ""

# ── Jinja2 HTML Template ───────────────────────────────────────────────────────

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Tee Time Monitor</title>
  <link rel="manifest" href="manifest.json">
  <meta name="theme-color" content="#0d2b1a">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Inter:wght@400;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root {
      --brand-green: #4a7c59; --gold: #ffb703; --sunset-orange: #fb8500; --text-main: #1a1a1a; --text-sub: #4b5563; --slot-text: #111111; --surface: #ffffff; --bg: #f3f4f6; --border: #e5e7eb;
      --early-bg: #fef9c3; --early-brd: #facc15; --early-text: #111111;
      --midday-bg: #dcfce7; --midday-brd: #4ade80; --midday-text: #111111;
      --afternoon-bg: #dbeafe; --afternoon-brd: #60a5fa; --afternoon-text: #111111;
      --twilight-bg: #f3e8ff; --twilight-brd: #c084fc; --twilight-text: #111111;
    }
    [data-theme="dark"] {
      --bg: #141c25; --surface: #1c2733; --border: #2e3f50; --text-main: #dde6ef; --text-sub: #7e96ad; --slot-text: #dde6ef; --brand-green: #5fa374;
      --early-bg: #2a2410; --early-brd: #c9a030; --early-text: #e8d5a0;
      --midday-bg: #0f2318; --midday-brd: #57a875; --midday-text: #8fd4a8;
      --afternoon-bg: #152030; --afternoon-brd: #5b91cc; --afternoon-text: #a8caed;
      --twilight-bg: #1e1630; --twilight-brd: #9b6ec8; --twilight-text: #c4a0e8;
    }
    * { box-sizing: border-box; }
    body { background: var(--bg); color: var(--text-main); font-family: 'Inter', sans-serif; margin: 0; padding-bottom: 50px; transition: background 0.3s, color 0.3s; }
    header { background: var(--brand-green); padding: 12px 15px; text-align: center; color: white; border-bottom: 3px solid var(--gold); }
    [data-theme="dark"] header { background: #0d1720; }
    h1 { font-family: 'Bebas Neue', sans-serif; font-size: 2.8rem; margin: 0; letter-spacing: 1.5px; line-height: 1; color: white; }
    [data-theme="dark"] h1 { color: var(--brand-green); text-shadow: 0 0 20px rgba(95, 163, 116, 0.4); }
    .sunset-box { background: var(--sunset-orange); display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; border-radius: 6px; font-weight: 800; font-size: 0.75rem; margin-top: 5px; color: white; }
    .header-status { margin-top: 8px; font-size: 0.7rem; font-weight: 600; opacity: 0.9; }
    .header-status b { color: var(--gold); }
    .legend { background: var(--surface); border-bottom: 1px solid var(--border); padding: 7px 12px; display: flex; justify-content: center; gap: 8px; flex-wrap: wrap; }
    .legend-item { appearance: none; background: transparent; border: 1px solid transparent; border-radius: 14px; cursor: pointer; display: flex; align-items: center; gap: 5px; padding: 2px 6px; font-family: inherit; font-size: 0.65rem; font-weight: 700; color: var(--text-sub); text-transform: uppercase; letter-spacing: 0.04em; transition: border-color 0.2s, opacity 0.2s, background 0.2s; }
    .legend-item:hover { border-color: var(--border); }
    .legend-item:focus-visible { outline: 2px solid var(--brand-green); outline-offset: 2px; }
    .legend-item:not(.active) { opacity: 0.42; }
    .legend-item.active { background: var(--bg); border-color: var(--border); }
    .legend-dot { width: 12px; height: 12px; border-radius: 3px; border: 2px solid transparent; }
    .legend-dot--early { background: var(--early-bg); border-color: var(--early-brd); }
    .legend-dot--midday { background: var(--midday-bg); border-color: var(--midday-brd); }
    .legend-dot--afternoon { background: var(--afternoon-bg); border-color: var(--afternoon-brd); }
    .legend-dot--twilight { background: var(--twilight-bg); border-color: var(--twilight-brd); }
    .filter-bar { position: sticky; top: 0; z-index: 50; background: var(--surface); padding: 10px; display: flex; justify-content: center; gap: 6px; border-bottom: 1px solid var(--border); }
    .filter-btn { background: var(--bg); border: 1px solid var(--border); color: var(--text-sub); padding: 5px 12px; border-radius: 15px; font-size: 0.7rem; font-weight: 700; cursor: pointer; transition: background 0.2s, color 0.2s; }
    .filter-btn.active { background: var(--brand-green); color: white; border-color: var(--brand-green); }
    main { display: grid; grid-template-columns: repeat(auto-fill, minmax(350px, 1fr)); gap: 12px; padding: 12px; max-width: 1400px; margin: 0 auto; }
    .course-card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; height: fit-content; }
    .card-header { padding: 10px 14px; border-bottom: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; }
    .collapsible-header { cursor: pointer; }
    .header-title-group { display: flex; align-items: center; gap: 8px; }
    .course-name { font-weight: 800; font-size: 0.95rem; color: var(--brand-green); }
    .course-links { display: flex; align-items: center; gap: 2px; flex-shrink: 0; margin-left: 8px; }
    .course-link { display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 26px; border-radius: 6px; color: var(--text-sub); opacity: 0.5; text-decoration: none; transition: opacity 0.2s, background 0.2s, color 0.2s; }
    .course-link:hover { opacity: 1; background: var(--bg); color: var(--brand-green); }
    .course-link:focus-visible { outline: 2px solid var(--brand-green); outline-offset: 1px; opacity: 1; }
    .course-link svg { width: 15px; height: 15px; display: block; }
    .card-footer { padding: 8px 14px; border-top: 1px solid var(--border); text-align: center; }
    .course-home-link { display: inline-flex; align-items: center; gap: 4px; font-size: 0.65rem; font-weight: 600; color: var(--text-sub); text-decoration: none; letter-spacing: 0.02em; opacity: 0.72; transition: opacity 0.2s, color 0.2s; }
    .course-home-link:hover { opacity: 1; color: var(--brand-green); }
    .course-home-link:focus-visible { outline: 2px solid var(--brand-green); outline-offset: 2px; opacity: 1; }
    .collapse-icon { font-size: 0.6rem; transition: transform 0.3s; color: var(--text-sub); display: inline-block; line-height: 1; transform-origin: 50% 50%; transform: rotate(0deg); }
    .course-card.is-collapsed .collapse-icon { transform: rotate(-90deg); }
    .course-card.is-collapsed .card-body { display: none; }
    .day-row { padding: 10px 14px; border-bottom: 1px solid var(--border); }
    .day-row:last-child { border-bottom: none; }
    .day-row-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
    .day-label { font-weight: 700; font-size: 0.8rem; }
    .book-btn { color: var(--brand-green); font-size: 0.65rem; font-weight: 800; text-decoration: none; text-transform: uppercase; border: 1px solid var(--brand-green); padding: 2px 6px; border-radius: 4px; }
    .slots { display: grid; grid-template-columns: repeat(auto-fill, minmax(72px, 1fr)); gap: 5px; list-style: none; padding: 0; margin: 0; }
    .slots li { position: relative; padding: 3px 4px; text-align: center; border-radius: 5px; border: 2px solid transparent; font-size: 0.75rem; font-weight: 650; }
    .slot--early { background: var(--early-bg); border-color: var(--early-brd); color: var(--early-text); }
    .slot--midday { background: var(--midday-bg); border-color: var(--midday-brd); color: var(--midday-text); }
    .slot--afternoon { background: var(--afternoon-bg); border-color: var(--afternoon-brd); color: var(--afternoon-text); }
    .slot--twilight { background: var(--twilight-bg); border-color: var(--twilight-brd); color: var(--twilight-text); }
    .slot--hidden { display: none; }
    .slot--new { box-shadow: 0 0 0 2px var(--gold); animation: pulse-new 2s ease-in-out 15; }
    .new-badge { position: absolute; top: -8px; left: 50%; transform: translateX(-50%); font-size: 0.5rem; background: var(--gold); color: #000; padding: 1px 4px; border-radius: 2px; }
    @keyframes pulse-new { 0%, 100% { box-shadow: 0 0 0 2px var(--gold); } 50% { box-shadow: 0 0 0 5px rgba(255,183,3,0.4); } }
    .no-slots { font-size: 0.7rem; color: var(--text-sub); font-style: italic; text-align: center; padding: 5px 0; }
    .stale-badge { font-size: 0.6rem; font-weight: 800; color: #92400e; background: #fef3c7; border: 1px solid #f59e0b; border-radius: 4px; padding: 1px 5px; text-transform: uppercase; letter-spacing: 0.03em; }
    .empty-state { text-align: center; padding: 40px 20px; color: var(--text-sub); font-size: 0.9rem; font-weight: 600; max-width: 600px; margin: 0 auto 40px auto; }
    #theme-toggle { position: fixed; bottom: 15px; right: 15px; width: 44px; height: 44px; border-radius: 50%; background: var(--brand-green); color: var(--gold); border: none; cursor: pointer; z-index: 100; box-shadow: 0 4px 6px rgba(0,0,0,0.2); transition: background 0.3s; }
    @media (max-width: 480px) { html { font-size: 115%; } main { grid-template-columns: 1fr; padding: 8px; } h1 { font-size: 2.2rem; } .slots { grid-template-columns: repeat(auto-fill, minmax(84px, 1fr)); } }
  </style>
</head>
<body>
  <header>
    <h1>TEE TIME MONITOR</h1>
    <div class="sunset-box">☀️ SUNSET: {{ actual_sunset }}</div>
    <div class="header-status">
      <div style="margin-bottom:4px"><b>Automatically checked every 10–15 minutes</b></div>
      <div>Last updated: <span id="time-ago">just now</span> (<span id="last-ts">{{ now_str }}</span>)</div>
    </div>
  </header>
  <div class="legend" id="time-filter-bar" aria-label="Time filters">
    <button type="button" class="legend-item active" data-time-filter="slot--early" aria-pressed="true"><span class="legend-dot legend-dot--early"></span>Early (pre-10 AM)</button>
    <button type="button" class="legend-item active" data-time-filter="slot--midday" aria-pressed="true"><span class="legend-dot legend-dot--midday"></span>Midday (10 AM–noon)</button>
    <button type="button" class="legend-item active" data-time-filter="slot--afternoon" aria-pressed="true"><span class="legend-dot legend-dot--afternoon"></span>Afternoon (noon+)</button>
    <button type="button" class="legend-item active" data-time-filter="slot--twilight" aria-pressed="true"><span class="legend-dot legend-dot--twilight"></span>Twilight</button>
  </div>
  {% if filter_days|length > 1 %}
  <div class="filter-bar" id="day-filter-bar">
    {% for day in filter_days %}
    <button type="button" class="filter-btn active" data-day="{{ day }}">{{ day }}</button>
    {% endfor %}
  </div>
  {% endif %}
  <main id="course-grid">
    {% for c in courses %}
    <div class="course-card {{ 'is-collapsed' if (not c.any_slots or c.default_collapsed) else '' }}" id="card-{{ c.safe_id }}">
      <div class="{{ 'card-header collapsible-header' if c.any_slots else 'card-header' }}">
        <div class="header-title-group">
          {% if c.any_slots %}<span class="collapse-icon">▼</span>{% endif %}
          <span class="course-name">{{ c.display_name }}</span>
        </div>
        <div class="course-links">
          {% if c.phone %}<a class="course-link" href="{{ c.phone_tel }}" title="Call {{ c.name }}: {{ c.phone }}" aria-label="Call {{ c.name }} at {{ c.phone }}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.127.96.361 1.903.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.907.339 1.85.573 2.81.7A2 2 0 0 1 22 16.92z"/></svg></a>{% endif %}
          <a class="course-link" href="{{ c.book_url }}" target="_blank" rel="noopener noreferrer" title="Book tee times at {{ c.name }}" aria-label="Book tee times at {{ c.name }}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg></a>
        </div>
      </div>
      <div class="card-body">
        {% if c.any_slots %}
          {% for day in c.days %}
          <div class="day-row" data-day="{{ day.weekday }}">
            <div class="day-row-header">
              <span class="day-label">{{ day.label }}</span>
              {% if day.stale_label %}<span class="stale-badge">{{ day.stale_label }}</span>{% endif %}
              <a class="book-btn" href="{{ day.book_url }}" target="_blank">Book</a>
            </div>
            {% if day.slots %}
              <ul class="slots">
                {% for s in day.slots %}
                <li class="{{ s.cls }} {{ 'slot--new' if s.is_new else '' }}">
                  {% if s.is_new %}<span class="new-badge">NEW</span>{% endif %}
                  {{ s.time }}
                </li>
                {% endfor %}
              </ul>
            {% elif day.not_released %}
              <div class="no-slots">Not yet released</div>
            {% elif day.expired %}
              <div class="no-slots">Data stale — last checked {{ day.fetched_label }}</div>
            {% else %}
              <div class="no-slots">No times available</div>
            {% endif %}
          </div>
          {% endfor %}
        {% elif c.no_visible_days|default(false) %}
          <div class="day-row"><div class="no-slots">No dates in the current booking window.</div></div>
        {% else %}
          <div class="day-row"><div class="no-slots">{{ 'Not yet released.' if c.all_not_released else 'Data stale — checks are failing for this course.' if c.all_expired else 'Fully booked for the dates shown.' }}</div></div>
        {% endif %}
      </div>
      {% if c.website %}
      <div class="card-footer">
        <a class="course-home-link" href="{{ c.website }}" target="_blank" rel="noopener noreferrer">{{ c.name }} website ↗</a>
      </div>
      {% endif %}
    </div>
    {% endfor %}
  </main>
  <div id="empty-state-msg" style="display:none" class="empty-state">Select at least one day and time range to see available times.</div>
  <button id="theme-toggle">🌙</button>
  <script>
    const updateTs = {{ now_ts }};
    function updateTime() {
      const diff = Math.floor(Date.now() / 1000) - updateTs;
      const mins = Math.floor(diff / 60);
      document.getElementById('time-ago').textContent = mins <= 0 ? 'just now' : mins + 'm ago';
    }
    setInterval(updateTime, 30_000);
    updateTime();
    (function filters() {
      const dayBar = document.getElementById('day-filter-bar');
      const timeBar = document.getElementById('time-filter-bar');
      function saveToHash() {
        const offDays = [...(dayBar?.querySelectorAll('.filter-btn') || [])].filter(b => !b.classList.contains('active')).map(b => b.dataset.day).join(',');
        const offTimes = [...timeBar.querySelectorAll('.legend-item')].filter(b => !b.classList.contains('active')).map(b => b.dataset.timeFilter).join(',');
        const hash = [offDays ? 'd=' + offDays : '', offTimes ? 't=' + offTimes : ''].filter(Boolean).join('&');
        history.replaceState(null, '', hash ? '#' + hash : location.pathname + location.search);
      }
      function loadFromHash() {
        const params = new URLSearchParams(location.hash.slice(1));
        const offDays = new Set((params.get('d') || '').split(',').filter(Boolean));
        const offTimes = new Set((params.get('t') || '').split(',').filter(Boolean));
        dayBar?.querySelectorAll('.filter-btn').forEach(b => {
          const active = !offDays.has(b.dataset.day);
          b.classList.toggle('active', active);
        });
        timeBar.querySelectorAll('.legend-item').forEach(b => {
          const active = !offTimes.has(b.dataset.timeFilter);
          b.classList.toggle('active', active);
          b.setAttribute('aria-pressed', String(active));
        });
      }
      function activeDays() {
        if (!dayBar) return null;
        return new Set([...dayBar.querySelectorAll('.filter-btn.active')].map(b => b.dataset.day));
      }
      function activeTimes() {
        return new Set([...timeBar.querySelectorAll('.legend-item.active')].map(b => b.dataset.timeFilter));
      }
      function applyFilters() {
        const days = activeDays();
        const times = activeTimes();
        document.querySelectorAll('.slots li').forEach(slot => {
          const show = [...times].some(cls => slot.classList.contains(cls));
          slot.classList.toggle('slot--hidden', !show);
        });
        document.querySelectorAll('.day-row[data-day]').forEach(row => {
          const dayMatches = !days || days.has(row.dataset.day);
          const hasVisibleSlot = !!row.querySelector('.slots li:not(.slot--hidden)');
          const hasNoSlotMessage = !!row.querySelector('.no-slots');
          row.style.display = dayMatches && times.size > 0 && (hasVisibleSlot || hasNoSlotMessage) ? 'block' : 'none';
        });
        const anyVisible = [...document.querySelectorAll('.day-row[data-day]')].some(row => row.style.display !== 'none');
        const emptyEl = document.getElementById('empty-state-msg');
        if (emptyEl) emptyEl.style.display = anyVisible ? 'none' : 'block';
      }
      loadFromHash();
      applyFilters();
      if (dayBar) {
        dayBar.querySelectorAll('.filter-btn').forEach(btn => {
          btn.addEventListener('click', () => {
            btn.classList.toggle('active');
            saveToHash();
            applyFilters();
          });
        });
      }
      timeBar.querySelectorAll('.legend-item').forEach(btn => {
        btn.addEventListener('click', () => {
          btn.classList.toggle('active');
          btn.setAttribute('aria-pressed', String(btn.classList.contains('active')));
          saveToHash();
          applyFilters();
        });
      });
    })();
    document.querySelectorAll('.collapsible-header').forEach(h => {
      h.addEventListener('click', () => { h.closest('.course-card').classList.toggle('is-collapsed'); });
    });
    document.querySelectorAll('.course-link').forEach(a => {
      a.addEventListener('click', e => e.stopPropagation());
    });
    const themeBtn = document.getElementById('theme-toggle');
    themeBtn.addEventListener('click', () => {
      const isDark = document.documentElement.dataset.theme === 'dark';
      document.documentElement.dataset.theme = isDark ? '' : 'dark';
      themeBtn.textContent = isDark ? '🌙' : '☀️';
    });
    setInterval(async () => {
      try {
        const r = await fetch('version.json?_=' + Date.now());
        const data = await r.json();
        if (data.ts > updateTs) location.reload();
      } catch(e) {}
    }, 30_000);
  </script>
</body>
</html>
"""

def generate_html():
    dates_all = get_monitor_dates()
    now_dt = datetime.now(ET)
    now_str, now_ts = now_dt.strftime("%-I:%M %p ET, %a %b %-d"), int(now_dt.timestamp())

    weekday_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    filter_weekday_names: set[str] = set()
    for course in COURSES:
        for d in visible_dates_for_course(course, dates_all):
            filter_weekday_names.add(d.strftime("%A"))
    filter_days = sorted(filter_weekday_names, key=lambda n: weekday_order.index(n) if n in weekday_order else 99)

    course_data = []
    for course in COURSES:
        dates_vis = visible_dates_for_course(course, dates_all)
        if not dates_vis:
            course_data.append({
                "name":             course["name"],
                "safe_id":          course["name"].replace(" ", "-").lower(),
                "display_name":     f"{course['name']} (no days in booking window)",
                "any_slots":        False,
                "all_not_released": False,
                "all_expired": False,
                "default_collapsed": course.get("default_collapsed", False),
                "days":             [],
                "no_visible_days":  True,
                "phone":            course.get("phone"),
                "phone_tel":        "tel:+1" + re.sub(r"\D", "", course["phone"]) if course.get("phone") else None,
                "website":          course.get("website"),
                "book_url":         course_book_url(course),
            })
            continue

        days_for_course = []
        total_slots_count = 0
        for d in dates_vis:
            cache_file = CACHE_DIR / course["cache_file"]
            sunset_dt = get_sunset(d)
            t_max_day = get_sunset_cutoff(d, course["tee_time_max"])
            cached, fetched_at = load_cache_entry(cache_file, d)
            not_released = cached is None
            age = cache_age(fetched_at)
            expired = age is not None and age > EXPIRE_AFTER
            stale = cached is not None and (age is None or age > STALE_AFTER)
            fetched_label = fetched_at.strftime("%-I:%M %p") if fetched_at else "unknown"
            raw_slots = [] if expired else normalize_monitor_slots(cached or [])
            slots = [
                s for s in deduplicate_slots(raw_slots, course["tee_time_min"], t_max_day)
                if not is_slot_in_past(s.get("time", ""), d)
            ]
            total_slots_count += len(slots)

            if course["type"] == "chronogolf":
                book_url = chronogolf_book_url(course, d)
            else:
                book_url = course["url"]

            days_for_course.append({
                "date_obj":     d,
                "sunset_dt":    sunset_dt,
                "label":        d.strftime("%a %-d"),
                "weekday":      d.strftime("%A"),
                "not_released": not_released,
                "expired":      expired,
                "fetched_label": fetched_label,
                "stale_label":  f"Stale · {fetched_label}" if stale and not expired else None,
                "slots": [
                    {
                        "time":   s.get("time", "?"),
                        # NEW only while the fetch that found it is recent;
                        # a preserved cache must not keep badging old slots.
                        "is_new": bool(s.get("is_new")) and age is not None and age <= NEW_BADGE_MAX_AGE,
                        "cls":    _slot_time_class(s.get("time", "?"), d, sunset_dt),
                    }
                    for s in slots
                ],
                "book_url": book_url,
            })

        any_slots = total_slots_count > 0
        all_not_released = (
            not any_slots
            and bool(days_for_course)
            and all(day["not_released"] for day in days_for_course)
        )
        all_expired = (
            not any_slots
            and bool(days_for_course)
            and all(day["expired"] or day["not_released"] for day in days_for_course)
            and any(day["expired"] for day in days_for_course)
        )
        if any_slots:
            display_name = f"{course['name']} ({total_slots_count} slots)"
        elif all_not_released:
            display_name = f"{course['name']} (Not Yet Released)"
        elif all_expired:
            display_name = f"{course['name']} (Data Stale)"
        else:
            display_name = f"{course['name']} (Fully Booked)"
        course_data.append({
            "name":             course["name"],
            "safe_id":          course["name"].replace(" ", "-").lower(),
            "display_name":     display_name,
            "any_slots":        any_slots,
            "all_not_released": all_not_released,
            "all_expired": all_expired,
            "default_collapsed": course.get("default_collapsed", False),
            "days":             days_for_course,
            "no_visible_days":  False,
            "phone":            course.get("phone"),
            "phone_tel":        "tel:+1" + re.sub(r"\D", "", course["phone"]) if course.get("phone") else None,
            "website":          course.get("website"),
            "book_url":         course_book_url(course),
        })

    header_sunset = get_sunset(dates_all[0] if dates_all else _now_et().date())
    actual_sunset = header_sunset.strftime("%-I:%M %p") if header_sunset else "—"

    template = Template(HTML_TEMPLATE)
    html_out = template.render(
        courses=course_data,
        filter_days=filter_days,
        actual_sunset=actual_sunset,
        now_str=now_str,
        now_ts=now_ts,
    )

    Path("index.html").write_text(html_out)
    Path("version.json").write_text(json.dumps({"ts": now_ts}))

def _select_courses(filter_terms: list[str]) -> list[dict]:
    if not filter_terms:
        return COURSES
    terms = [t.lower() for t in filter_terms]
    picked = [c for c in COURSES if any(t in c["name"].lower() for t in terms)]
    if not picked:
        sys.exit(f"No course matched {filter_terms!r}.")
    return picked

async def main(courses: list[dict]):
    dates = get_monitor_dates()
    async with AsyncExitStack() as stack:
        browser = None
        if async_playwright is not None and any(course_needs_browser(c) for c in courses):
            playwright = await stack.enter_async_context(async_playwright())
            browser = await launch_browser(playwright)
            stack.push_async_callback(browser.close)
        results = await asyncio.gather(
            *[check_course(browser, course, dates) for course in courses],
            return_exceptions=True,
        )
    for course, result in zip(courses, results):
        if isinstance(result, BaseException):
            logger.error(f"[{course['name']}] course run failed: {result!r}", exc_info=result)
    all_detected = [label for r in results if isinstance(r, list) for label in r]
    if all_detected and not alerts_silenced():
        send_pushover("Tee Time Monitor – Now Tracking", "\n".join(all_detected))
    if len(courses) == len(COURSES):
        generate_html()
        generate_data_json()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--course", "-c", action="append", default=[])
    args = parser.parse_args()
    asyncio.run(main(_select_courses(args.course)))
