"""Monitor helpers: booking window, 18-hole filter, past-slot cutoff."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import tee_time_monitor as tm

ET = ZoneInfo("America/New_York")


def test_slot_is_18_holes_empty_means_default_18():
    assert tm.slot_is_18_holes({"time": "8:00 AM", "holes": ""}) is True


def test_slot_is_18_holes_explicit_18():
    assert tm.slot_is_18_holes({"holes": "18 holes"}) is True
    assert tm.slot_is_18_holes({"holes": "18 HOLE"}) is True
    assert tm.slot_is_18_holes({"holes": "18 (Front)"}) is True


def test_slot_is_18_holes_rejects_9():
    assert tm.slot_is_18_holes({"holes": "9 HOLE"}) is False
    assert tm.slot_is_18_holes({"holes": "9 holes"}) is False


def test_normalize_monitor_slots_strips_price_and_9_hole():
    slots = [
        {"time": "7:00 AM", "holes": "18 holes", "price": "$55"},
        {"time": "7:09 AM", "holes": "9 holes", "price": "$30"},
    ]
    out = tm.normalize_monitor_slots(slots)
    assert len(out) == 1
    assert out[0]["time"] == "7:00 AM"
    assert "price" not in out[0]


def test_is_slot_in_past_today_uses_clock_before_now(monkeypatch):
    """On the scrape day, hide times strictly before 'now'; keep the current clock minute."""
    fixed = datetime(2026, 5, 15, 9, 33, 45, tzinfo=ET)  # Friday 9:33:45
    monkeypatch.setattr(tm, "_now_et", lambda: fixed)
    d = date(2026, 5, 15)
    assert tm.is_slot_in_past("9:32 AM", d) is True
    assert tm.is_slot_in_past("9:33 AM", d) is False
    assert tm.is_slot_in_past("10:00 AM", d) is False


def test_is_slot_in_past_other_day_always_false(monkeypatch):
    monkeypatch.setattr(tm, "_now_et", lambda: datetime(2026, 5, 15, 12, 0, tzinfo=ET))
    assert tm.is_slot_in_past("6:00 AM", date(2099, 1, 2)) is False


def test_is_within_booking_window(monkeypatch):
    anchor = datetime(2026, 5, 14, 12, 0, tzinfo=ET)
    monkeypatch.setattr(tm, "_now_et", lambda: anchor)
    course = {"booking_window_days": 3}
    assert tm.is_within_booking_window(course, date(2026, 5, 17)) is True
    assert tm.is_within_booking_window(course, date(2026, 5, 18)) is False


def test_visible_dates_for_course_no_window_returns_all():
    dlist = [date(2026, 5, 15), date(2026, 5, 16)]
    assert tm.visible_dates_for_course({}, dlist) == dlist


# ── Fetch failure vs. genuinely empty (Chronogolf 403s, 2026-12-15) ─────────
#
# A failed fetch must raise TeeTimeFetchError so the previous cache is
# preserved; only a successful fetch may return [] ("nothing bookable").

import asyncio
import json

CLUB_COURSE = {
    "name": "Miami Shores",
    "type": "chronogolf",
    "url": "https://www.chronogolf.com/club/19871/widget?medium=widget&source=club",
    "chronogolf_club_id": 19871,
    "chronogolf_course_id": 28341,
    "chronogolf_affiliation_type_id": 153007,
    "holes": 18,
    "group_size": 4,
    "tee_time_min": 8,
    "tee_time_max": 14,
    "cache_file": "cache_miami_shores.json",
    "skip_past_dates": True,
    "booking_window_days": 5,
}
# Relative future date: save_cache prunes past dates, so a hardcoded
# TARGET rots into failures once the calendar passes it (bit us 2026-12-20).
TARGET = date.today() + timedelta(days=3)


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _stub_requests(monkeypatch, responses):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    monkeypatch.setattr(tm.requests, "get", fake_get)
    monkeypatch.setattr(tm.time, "sleep", lambda s: None)
    return calls


def test_club_api_403_raises_instead_of_returning_empty(monkeypatch):
    calls = _stub_requests(monkeypatch, [_FakeResponse(403)])
    with pytest.raises(tm.TeeTimeFetchError):
        tm.fetch_chronogolf_club_teetimes(CLUB_COURSE, TARGET)
    assert len(calls) == 3  # retried before giving up


def test_club_api_recovers_from_transient_403(monkeypatch):
    entries = [{"start_time": "10:51", "out_of_capacity": False, "green_fees": [{"price": 106.54}]}]
    _stub_requests(monkeypatch, [_FakeResponse(403), _FakeResponse(200, entries)])
    slots = tm.fetch_chronogolf_club_teetimes(CLUB_COURSE, TARGET)
    assert [s["time"] for s in slots] == ["10:51 AM"]


def test_club_api_genuinely_empty_returns_empty_list(monkeypatch):
    _stub_requests(monkeypatch, [_FakeResponse(200, [])])
    assert tm.fetch_chronogolf_club_teetimes(CLUB_COURSE, TARGET) == []


def test_club_api_non_list_payload_raises(monkeypatch):
    _stub_requests(monkeypatch, [_FakeResponse(200, {"error": "blocked"})])
    with pytest.raises(tm.TeeTimeFetchError):
        tm.fetch_chronogolf_club_teetimes(CLUB_COURSE, TARGET)


def test_club_api_422_fails_without_retry(monkeypatch):
    calls = _stub_requests(monkeypatch, [_FakeResponse(422, {"error": "out of booking range"})])
    with pytest.raises(tm.TeeTimeFetchError):
        tm.fetch_chronogolf_club_teetimes(CLUB_COURSE, TARGET)
    assert len(calls) == 1


def test_fetch_club_teetimes_falls_back_to_requests(monkeypatch):
    async def browser_fails(context, course, target_date):
        raise tm.TeeTimeFetchError("HTTP 403 (browser)")

    monkeypatch.setattr(tm, "fetch_chronogolf_club_teetimes_via_browser", browser_fails)
    monkeypatch.setattr(
        tm, "fetch_chronogolf_club_teetimes",
        lambda course, target_date: [{"time": "10:51 AM", "holes": "18 holes"}],
    )
    slots = asyncio.run(tm.fetch_club_teetimes(object(), CLUB_COURSE, TARGET))
    assert [s["time"] for s in slots] == ["10:51 AM"]


def test_fetch_club_teetimes_raises_when_both_paths_fail(monkeypatch):
    async def browser_fails(context, course, target_date):
        raise tm.TeeTimeFetchError("HTTP 403 (browser)")

    def requests_fails(course, target_date):
        raise tm.TeeTimeFetchError("HTTP 403 (requests)")

    monkeypatch.setattr(tm, "fetch_chronogolf_club_teetimes_via_browser", browser_fails)
    monkeypatch.setattr(tm, "fetch_chronogolf_club_teetimes", requests_fails)
    with pytest.raises(tm.TeeTimeFetchError):
        asyncio.run(tm.fetch_club_teetimes(object(), CLUB_COURSE, TARGET))


def test_check_day_preserves_cache_when_fetch_fails(monkeypatch, tmp_path):
    """The 2026-12-15 bug: a 403 overwrote known slots with [] ("Fully Booked")."""
    monkeypatch.setattr(tm, "CACHE_DIR", tmp_path)
    known = [{"time": "10:51 AM", "holes": "18 holes"}]
    tm.save_cache(tmp_path / CLUB_COURSE["cache_file"], TARGET, known)

    async def fetch_fails(context, course, target_date):
        raise tm.TeeTimeFetchError("HTTP 403")

    monkeypatch.setattr(tm, "fetch_club_teetimes", fetch_fails)
    with pytest.raises(tm.TeeTimeFetchError):
        asyncio.run(tm.check_day(None, CLUB_COURSE, TARGET))
    assert tm.load_cache(tmp_path / CLUB_COURSE["cache_file"], TARGET) == known


def test_scrape_result_genuine_empty_is_empty_list():
    course = {"name": "Miami Beach"}
    assert tm.chronogolf_scrape_result([], "Sorry, no tee times found for this date.", course, TARGET) == []


def test_scrape_result_blocked_page_raises():
    course = {"name": "Miami Beach"}
    with pytest.raises(tm.TeeTimeFetchError):
        tm.chronogolf_scrape_result([], "Please verify you are human.", course, TARGET)


def test_scrape_result_with_cards_returns_slots():
    course = {"name": "Miami Beach"}
    slots = tm.chronogolf_scrape_result(["10:12 AM 18 holes $120"], "", course, TARGET)
    assert [s["time"] for s in slots] == ["10:12 AM"]


# ── Cache freshness ───────────────────────────────────────────────────────────

def test_cache_entry_roundtrip_records_fetched_at(tmp_path):
    cache_file = tmp_path / "cache_test.json"
    known = [{"time": "10:51 AM", "holes": "18 holes"}]
    tm.save_cache(cache_file, TARGET, known)
    slots, fetched_at = tm.load_cache_entry(cache_file, TARGET)
    assert slots == known
    assert fetched_at is not None
    assert tm.cache_age(fetched_at) < tm.STALE_AFTER


def test_cache_entry_legacy_bare_list_still_loads(tmp_path):
    import json

    cache_file = tmp_path / "cache_test.json"
    known = [{"time": "10:51 AM", "holes": "18 holes"}]
    cache_file.write_text(json.dumps({TARGET.isoformat(): known}))
    slots, fetched_at = tm.load_cache_entry(cache_file, TARGET)
    assert slots == known
    assert fetched_at is None  # unknown age: stale, never expired
    assert tm.load_cache(cache_file, TARGET) == known


def test_cache_entry_missing_date(tmp_path):
    assert tm.load_cache_entry(tmp_path / "nope.json", TARGET) == (None, None)


# ── Pushover retry ────────────────────────────────────────────────────────────

def test_send_pushover_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(tm, "PUSHOVER_USER", "user")
    monkeypatch.setattr(tm, "PUSHOVER_TOKEN", "token")
    monkeypatch.setattr(tm.time, "sleep", lambda s: None)
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

    def flaky_post(url, data, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise tm.requests.ConnectionError("boom")
        return Resp()

    monkeypatch.setattr(tm.requests, "post", flaky_post)
    assert tm.send_pushover("t", "m") is True
    assert len(calls) == 3


def test_send_pushover_gives_up_after_attempts(monkeypatch):
    monkeypatch.setattr(tm, "PUSHOVER_USER", "user")
    monkeypatch.setattr(tm, "PUSHOVER_TOKEN", "token")
    monkeypatch.setattr(tm.time, "sleep", lambda s: None)

    def dead_post(url, data, timeout):
        raise tm.requests.ConnectionError("down")

    monkeypatch.setattr(tm.requests, "post", dead_post)
    assert tm.send_pushover("t", "m", attempts=2) is False


# ── Sunday is not starved by Fri/Sat failures ─────────────────────────────────

def test_check_course_tries_sunday_after_two_failures(monkeypatch):
    import asyncio as _asyncio
    from datetime import timedelta as _td

    fri = TARGET  # 2026-12-18 is a Friday
    dates = [fri, fri + _td(days=1), fri + _td(days=2)]
    tried = []

    async def fake_check_day(context, course, target_date):
        tried.append(target_date)
        if target_date != dates[2]:
            raise tm.TeeTimeFetchError("blocked")
        return [], None

    monkeypatch.setattr(tm, "check_day", fake_check_day)
    monkeypatch.setattr(tm, "is_within_booking_window", lambda course, d: True)
    course = {"name": "Miami Beach", "type": "chronogolf", "url": "https://example.com"}
    labels = _asyncio.run(tm.check_course(None, course, dates))
    assert tried == dates  # Sunday attempted despite Fri+Sat failing
    assert labels == []


# ── Club API migration ────────────────────────────────────────────────────────

def test_all_chronogolf_courses_have_club_api_ids():
    for course in tm.COURSES:
        if course["type"] == "chronogolf":
            assert course.get("chronogolf_club_id"), course["name"]
            assert course.get("chronogolf_course_id"), course["name"]
            assert course.get("chronogolf_affiliation_type_id"), course["name"]


def test_check_day_falls_back_to_marketplace_scrape(monkeypatch, tmp_path):
    """API down + marketplace page available = scrape, not a lost date."""
    import asyncio as _asyncio

    monkeypatch.setattr(tm, "CACHE_DIR", tmp_path)
    course = next(c for c in tm.COURSES if c["name"] == "Miami Beach")

    async def api_fails(context, course, target_date):
        raise tm.TeeTimeFetchError("HTTP 403")

    async def scrape_works(context, course, target_date):
        return [{"time": "9:24 AM", "holes": "18 holes", "price": "$281"}]

    monkeypatch.setattr(tm, "fetch_club_teetimes", api_fails)
    monkeypatch.setattr(tm, "scrape_chronogolf", scrape_works)
    new_slots, detected = _asyncio.run(tm.check_day(object(), course, TARGET))
    assert detected == f"Miami Beach – {TARGET.strftime('%a %-d')}"
    assert tm.load_cache(tmp_path / course["cache_file"], TARGET)[0]["time"] == "9:24 AM"


class TestAlertBlackout:
    def test_inside_range_silenced(self):
        from datetime import date
        assert tm.alerts_silenced(date(2026, 12, 25))
        assert tm.alerts_silenced(date(2027, 1, 1))
        assert tm.alerts_silenced(date(2027, 1, 7))

    def test_outside_range_not_silenced(self):
        from datetime import date
        assert not tm.alerts_silenced(date(2026, 12, 24))
        assert not tm.alerts_silenced(date(2027, 1, 8))
