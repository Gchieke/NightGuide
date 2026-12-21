#!/usr/bin/env python3
"""Fetch ticketed events from Ticketmaster for NightGuide clubs.

Strategy (v3, 2026-12-21): the shared Ticketmaster connector key has a
per-user request limit, and by the time this sweep runs only ~12
successful searches a day get through before rate-limits start.
Strategy v2 searched depth-first in a fixed city order (London, Lagos,
Dubai, ... at ~4 clubs each), so those first cities consumed the whole
day's quota and the other 40 cities were never searched fresh.

v3 is breadth-first with a rotating start city:

- Pass 1: ONE flagship club (list head) per city, cities in an order
  that rotates daily. The start offset persists in
  tools/rotation-state.json ("__city_offset__") and advances to the
  first city whose flagship search did not succeed. Events are
  fetched 14 days out, so rotation never misses an event before it
  happens.
- Interleave (v3.1, 2026-12-21): the first live v3 run searched 12
  flagship cities successfully but found zero fresh events — many
  flagships don't sell through Ticketmaster — while known producer
  clubs sat after all 43 flagships and were never reached at
  ~12 searches/day. So the daily plan now starts with 9 rotating
  flagships, then 3 rotating producer clubs (clubs that produced an
  event in the previous events.json; their rotation offset persists
  as "__producer_offset__"), then the remaining flagships, then the
  remaining producers. Flagship coverage of all 43 cities takes
  about 5 days at 9/day; every day also spends part of the quota
  where Ticketmaster events have actually appeared. A club is
  searched at most once, in its earliest slot (a producer that is
  also a flagship beyond the first 9 is pulled into the producer
  slots; one already in the first 9 frees its producer slot for the
  next producer).
- Then: each city's second club, and a rotating slice of 2 more
  clubs per city (per-city offset in the same state file), so the
  whole list is covered over time when quota allows.
- Results MERGE with the previous file per club: a club that was
  searched successfully tonight has its old events replaced; a club
  whose search failed (e.g. rate-limited) keeps its still-upcoming
  events. One bad night no longer means a stale or wiped site.
- If the run is a total quota wipeout (zero successful searches), the
  previous file and the rotation state are kept untouched and the run
  fails loudly — the same start city is retried next run.

Run with --dry-run to print the planned search order without calling
the API or writing anything.

Polite by design: ~0.6s between API calls, per-club errors are logged
and skipped, the run never crashes on a single failure.
"""
import json
import re
import subprocess
import sys
import time
import unicodedata
from datetime import date, timedelta, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLUBS_JSON = ROOT / "data" / "clubs.json"
EVENTS_JSON = ROOT / "data" / "events.json"
STATE_JSON = ROOT / "tools" / "rotation-state.json"
TM = "/opt/hatch/bin/ticketmaster"

ROTATION_PER_CITY = 2     # rotating-slice clubs per city
FLAGSHIP_HEAD = 9         # rotating flagships searched first each day
PRODUCER_HEAD = 3         # rotating producer clubs searched next
SLEEP_S = 0.6             # politeness between API calls
QUOTA_STORM_LIMIT = 15    # consecutive rate-limits before aborting early
CITY_OFFSET_KEY = "__city_offset__"   # rotation-state key: start city index
PRODUCER_OFFSET_KEY = "__producer_offset__"  # start index in producer list

CITY_COUNTRY = {
    "nyc": "US", "miami": "US", "vegas": "US",
    "london": "GB", "berlin": "DE", "paris": "FR", "amsterdam": "NL",
    "ibiza": "ES", "dubai": "AE", "lagos": "NG", "joburg": "ZA",
    "saopaulo": "BR", "tokyo": "JP", "bangkok": "TH", "sydney": "AU",
    "barcelona": "ES", "rome": "IT", "prague": "CZ", "lisbon": "PT",
    "losangeles": "US", "neworleans": "US", "seoul": "KR",
    "singapore": "SG", "bali": "ID", "mexicocity": "MX", "abuja": "NG",
    "kingston": "JM", "montegobay": "JM", "sanjuan": "PR",
    "santodomingo": "DO", "puntacana": "DO", "nassau": "BS",
    "portofspain": "TT", "bridgetown": "BB", "havana": "CU",
    "oranjestad": "AW", "maldives": "MV",
    "capetown": "ZA", "durban": "ZA", "addisababa": "ET",
    "washingtondc": "US",
    "baltimore": "US", "arlington": "US",
}
CITY_TIMEZONE = {
    "nyc": "America/New_York", "miami": "America/New_York",
    "vegas": "America/Los_Angeles",
    "london": "Europe/London", "berlin": "Europe/Berlin",
    "paris": "Europe/Paris", "amsterdam": "Europe/Amsterdam",
    "ibiza": "Europe/Madrid", "dubai": "Asia/Dubai",
    "lagos": "Africa/Lagos", "joburg": "Africa/Johannesburg",
    "saopaulo": "America/Sao_Paulo", "tokyo": "Asia/Tokyo",
    "bangkok": "Asia/Bangkok", "sydney": "Australia/Sydney",
    "barcelona": "Europe/Madrid", "rome": "Europe/Rome",
    "prague": "Europe/Prague", "lisbon": "Europe/Lisbon",
    "losangeles": "America/Los_Angeles", "neworleans": "America/Chicago",
    "seoul": "Asia/Seoul", "singapore": "Asia/Singapore",
    "bali": "Asia/Makassar", "mexicocity": "America/Mexico_City",
    "abuja": "Africa/Lagos",
    "kingston": "America/Jamaica", "montegobay": "America/Jamaica",
    "sanjuan": "America/Puerto_Rico",
    "santodomingo": "America/Santo_Domingo",
    "puntacana": "America/Santo_Domingo", "nassau": "America/Nassau",
    "portofspain": "America/Port_of_Spain",
    "bridgetown": "America/Barbados", "havana": "America/Havana",
    "oranjestad": "America/Aruba", "maldives": "Indian/Maldives",
    "capetown": "Africa/Johannesburg", "durban": "Africa/Johannesburg",
    "addisababa": "Africa/Addis_Ababa",
    "washingtondc": "America/New_York",
    "baltimore": "America/New_York", "arlington": "America/New_York",
}

# Normalized club-name -> extra venue-name fragments that count as a match.
# Add entries here when spot-checks reveal a venue listed under another name.
ALIASES = {
    # e.g. "ministryofsound": ["ministryofsoundclub"],
}

# Statuses we never want to show (event isn't happening).
DEAD_STATUSES = {"cancelled", "postponed"}

# Affiliate tracking for ticket links. Empty = links go out exactly as
# Ticketmaster provides them. Once approved for an affiliate program (e.g.
# Ticketmaster via Impact), set this to the full query-string fragment the
# program gives you, e.g. "utm_source=nightguide&utm_medium=affiliate" —
# the daily sweep then tags every ticket URL automatically.
TM_AFFILIATE_TAG = ""


def log(msg):
    print(msg, flush=True)


def normalize(s):
    """Lowercase, strip accents/punctuation/spaces and a leading 'the'."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    s = s.lower()
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def venue_matches(club_name, venue_name):
    cn, vn = normalize(club_name), normalize(venue_name)
    if not cn or not vn:
        return False
    if len(cn) < 4:
        return cn == vn  # tiny names: exact match only, avoid false positives
    if cn in vn or vn in cn:
        return True
    for alias in ALIASES.get(cn, []):
        a = normalize(alias)
        if a and (a in vn or vn in a):
            return True
    return False


def affiliate_url(url):
    """Append TM_AFFILIATE_TAG to a ticket URL; no-op when the tag is empty."""
    if not url or not TM_AFFILIATE_TAG:
        return url
    base, sep, frag = url.partition("#")
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}{TM_AFFILIATE_TAG}{sep}{frag}"


def tm_search(keyword, city, country, start, end):
    cmd = [TM, "search-events", "--keyword", keyword, "--city", city,
           "--country-code", country, "--start-date", start, "--end-date", end,
           "--size", "20"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except Exception as e:  # timeout, missing binary, ...
        return None, f"exec failed: {e}"
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        low = err.lower()
        if "429" in err or "rate" in low or "limit" in low:
            return None, "rate-limited"
        return None, f"exit {p.returncode}: {err[:180]}"
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None, "invalid JSON from CLI"
    # The connector wraps failures in an envelope like
    # {"ok": false, "status": 429, "error": "..."} with exit code 0 and no
    # "_embedded" key. A successful Ticketmaster reply has no "ok" key, so
    # only an explicit false means the broker failed — without this check a
    # rate-limit reply is silently read as "zero events".
    if isinstance(data, dict) and data.get("ok") is False:
        return None, f"broker error {data.get('status')}: {str(data.get('error', ''))[:120]}"
    return data.get("_embedded", {}).get("events", []), None


def to_record(ev, club_name, club_idx):
    dates = ev.get("dates", {}) or {}
    start = dates.get("start", {}) or {}
    status = (dates.get("status", {}) or {}).get("code", "")
    if status in DEAD_STATUSES:
        return None
    venues = (ev.get("_embedded", {}) or {}).get("venues", []) or []
    venue_name = venues[0].get("name", "") if venues else ""
    if not venue_matches(club_name, venue_name):
        return None
    tz = dates.get("timezone") or (venues[0].get("timezone") if venues else "") or ""
    return {
        "id": ev.get("id", ""),
        "name": ev.get("name", ""),
        "clubName": club_name,
        "clubIndex": club_idx,
        "localDate": start.get("localDate", ""),
        "localTime": start.get("localTime") or None,
        "timezone": tz,
        "venue": venue_name,
        "url": affiliate_url(ev.get("url", "")),
        "source": "ticketmaster",
    }


def load_previous():
    """Previous events.json as {cityId: [event, ...]}; {} if unreadable."""
    if not EVENTS_JSON.exists():
        return {}
    try:
        prev = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {c.get("cityId"): c.get("events", []) for c in prev.get("cities", [])}


def load_state():
    try:
        return json.loads(STATE_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}


def build_plan(cities, prev_by_city, state):
    """Interleaved breadth-first plan: list of (city, club_index, kind).

    Order: first FLAGSHIP_HEAD rotating flagships (index 0 per city,
    rotated city order), then PRODUCER_HEAD rotating producer clubs
    (clubs that produced an event in the previous events.json, in
    stable clubs.json order rotated by "__producer_offset__"), then
    the remaining flagships, then the remaining producers, then each
    city's second club, then a rotating slice per city. A club
    appears at most once, in its earliest slot.
    Returns (tasks, rotated_cities, start_offset, producers,
    producer_offset), where producers is the stable-ordered list of
    (city, club_index) producer clubs.
    """
    eligible = [c for c in cities if CITY_COUNTRY.get(c["id"]) and c["clubs"]]
    if not eligible:
        return [], [], 0, [], 0
    start_offset = int(state.get(CITY_OFFSET_KEY, 0) or 0) % len(eligible)
    rotated = eligible[start_offset:] + eligible[:start_offset]

    producers = []
    for city in eligible:                      # stable clubs.json order
        producer_names = {e.get("clubName")
                          for e in prev_by_city.get(city["id"], [])}
        for i, club in enumerate(city["clubs"]):
            if club.get("name") in producer_names:
                producers.append((city, i))
    producer_offset = (int(state.get(PRODUCER_OFFSET_KEY, 0) or 0)
                       % len(producers)) if producers else 0
    producers_rot = producers[producer_offset:] + producers[:producer_offset]

    tasks = []
    planned = {c["id"]: set() for c in rotated}

    def add(city, idx, kind):
        if 0 <= idx < len(city["clubs"]) and idx not in planned[city["id"]]:
            planned[city["id"]].add(idx)
            tasks.append((city, idx, kind))
            return True
        return False

    for city in rotated[:FLAGSHIP_HEAD]:       # head: rotating flagships
        add(city, 0, "flagship")
    added = 0
    for city, i in producers_rot:              # head: rotating producers
        if added >= PRODUCER_HEAD:
            break
        if add(city, i, "producer"):
            added += 1
    for city in rotated[FLAGSHIP_HEAD:]:       # remaining flagships
        add(city, 0, "flagship")
    for city, i in producers_rot:              # remaining producers
        add(city, i, "producer")
    for city in rotated:                       # second club per city
        add(city, 1, "second")
    for city in rotated:                       # rotating slice per city
        clubs = city["clubs"]
        offset = int(state.get(city["id"], 0) or 0)
        added = 0
        for k in range(len(clubs)):
            if added >= ROTATION_PER_CITY:
                break
            i = (offset + k) % len(clubs)
            if i not in planned[city["id"]]:
                add(city, i, "rotating")
                added += 1
    return tasks, rotated, start_offset, producers, producer_offset


def next_city_offset(rotated, flagship_ok_ids, start_offset):
    """Start index (in clubs.json order) for the next run.

    Advance to the first city in today's rotated order whose flagship
    search did not succeed, so unsearched cities go first tomorrow.
    If every flagship succeeded, step forward anyway.
    """
    n = len(rotated)
    for pos, city in enumerate(rotated):
        if city["id"] not in flagship_ok_ids:
            return (start_offset + pos) % n
    return (start_offset + FLAGSHIP_HEAD) % n


def next_producer_offset(producers, producer_offset, producer_ok_keys):
    """Start index in the stable producer list for the next run.

    Advance past producers (in today's rotated producer order) whose
    search succeeded, stopping at the first that did not, so the
    PRODUCER_HEAD daily slots rotate across producers. If every
    producer succeeded, step forward anyway.
    """
    n = len(producers)
    if not n:
        return 0
    rotated = producers[producer_offset:] + producers[:producer_offset]
    for pos, (city, idx) in enumerate(rotated):
        if (city["id"], idx) not in producer_ok_keys:
            return (producer_offset + pos) % n
    return (producer_offset + PRODUCER_HEAD) % n


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv

    clubs_data = json.loads(CLUBS_JSON.read_text(encoding="utf-8"))
    today = date.today()
    start = (today - timedelta(days=1)).isoformat()   # catch tonight everywhere
    end = (today + timedelta(days=14)).isoformat()
    prev_by_city = load_previous()
    state = load_state()

    tasks, rotated, start_offset, producers, producer_offset = build_plan(
        clubs_data["cities"], prev_by_city, state)
    producer_keys = {(c["id"], i) for c, i in producers}
    if rotated:
        log(f"Sweep v3.1: {len(tasks)} planned searches, "
            f"{FLAGSHIP_HEAD} flagships + {PRODUCER_HEAD} producers "
            f"interleaved first; starting city {rotated[0]['id']} "
            f"(offset {start_offset}/{len(rotated)}), "
            f"{len(producers)} producer clubs "
            f"(offset {producer_offset}), window {start}..{end}")
    if dry_run:
        for n, (city, idx, kind) in enumerate(tasks, 1):
            log(f"  {n:3d}. [{kind:8s}] {city['id']}: "
                f"{city['clubs'][idx].get('name', '')}")
        log(f"DRY RUN: {len(tasks)} searches planned, no API calls, "
            f"nothing written.")
        return 0

    # Per-city accumulators, keyed by city id.
    fresh_by_city = {c["id"]: [] for c in clubs_data["cities"]}
    seen_by_city = {c["id"]: set() for c in clubs_data["cities"]}
    searched_ok = {c["id"]: set() for c in clubs_data["cities"]}
    rotating_ok = set()
    flagship_ok_ids = set()
    producer_ok_keys = set()

    total_searches = 0
    ok_searches = 0
    errors = 0
    consecutive_limits = 0
    aborted = False

    for city, idx, kind in tasks:
        if aborted:
            break
        cid = city["id"]
        name = city["clubs"][idx].get("name", "")
        evs, err = tm_search(name, city["name"], CITY_COUNTRY[cid], start, end)
        total_searches += 1
        time.sleep(SLEEP_S)
        if err:
            errors += 1
            if "rate" in err or "429" in err or "limit" in err:
                consecutive_limits += 1
            log(f"[{cid}] {name}: skipped ({err})")
            if consecutive_limits >= QUOTA_STORM_LIMIT:
                log(f"Quota storm: {consecutive_limits} consecutive "
                    f"rate-limits — aborting the run early.")
                aborted = True
            continue
        consecutive_limits = 0
        ok_searches += 1
        searched_ok[cid].add(idx)
        if idx == 0:  # flagship, whichever slot it was searched in
            flagship_ok_ids.add(cid)
        if (cid, idx) in producer_keys:
            producer_ok_keys.add((cid, idx))
        if kind == "rotating":
            rotating_ok.add(cid)
        for ev in evs:
            eid = ev.get("id", "")
            if not eid or eid in seen_by_city[cid]:
                continue
            rec = to_record(ev, name, idx)
            if rec and rec["localDate"]:
                seen_by_city[cid].add(eid)
                fresh_by_city[cid].append(rec)

    # Total-wipeout guard: if not one search succeeded, this run learned
    # nothing — keep the previous file and rotation state exactly as
    # they were and fail loudly.
    if ok_searches == 0:
        log("REFUSING to overwrite events.json: 0 successful searches "
            "(quota wipeout). Keeping the previous file.")
        return 1

    # Advance rotation only on a run that learned something: the city
    # start moves to the first city whose flagship was not covered,
    # the producer start moves past producers searched successfully,
    # and each city's club slice advances only if its slice ran.
    if rotated:
        state[CITY_OFFSET_KEY] = next_city_offset(
            rotated, flagship_ok_ids, start_offset)
    state[PRODUCER_OFFSET_KEY] = next_producer_offset(
        producers, producer_offset, producer_ok_keys)
    for city in clubs_data["cities"]:
        cid = city["id"]
        if cid in rotating_ok and city["clubs"]:
            offset = int(state.get(cid, 0) or 0)
            state[cid] = (offset + ROTATION_PER_CITY) % len(city["clubs"])

    out_cities = []
    total_events = 0
    for city in clubs_data["cities"]:
        cid = city["id"]
        prev_events = prev_by_city.get(cid, [])
        # Merge: previous events survive unless their club was searched
        # successfully tonight (fresh results replace them) or the event
        # has fallen out of the window.
        merged = list(fresh_by_city[cid])
        merged_ids = {e["id"] for e in merged}
        for e in prev_events:
            if e.get("clubIndex") in searched_ok[cid]:
                continue
            if not (start <= (e.get("localDate") or "") <= end):
                continue
            if e.get("id") in merged_ids:
                continue
            merged.append(e)
            merged_ids.add(e.get("id"))
        merged.sort(key=lambda e: (e["localDate"], e["localTime"] or ""))
        total_events += len(merged)
        log(f"[{cid}] {city['name']}: {len(fresh_by_city[cid])} fresh, "
            f"{len(merged)} total after merge "
            f"({len(searched_ok[cid])} clubs searched ok)")
        out_cities.append({
            "cityId": cid,
            "timezone": CITY_TIMEZONE.get(cid, ""),
            "events": merged,
        })

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cities": out_cities,
    }
    EVENTS_JSON.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    STATE_JSON.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")
    log(f"DONE: {total_events} events across {len(out_cities)} cities "
        f"({ok_searches}/{total_searches} searches ok, {errors} errored; "
        f"flagship cities covered: {len(flagship_ok_ids)}/{len(rotated)}; "
        f"producer clubs covered: "
        f"{len(producer_ok_keys)}/{len(producers)}). "
        f"Wrote {EVENTS_JSON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
