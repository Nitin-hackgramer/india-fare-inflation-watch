"""Collect real fare observations into public/data/observations.json (or Supabase).

Sources (APIs and permitted feeds — this script scrapes no website itself):
  ignav          Ignav fares API (1,000 free requests once, no card; terms allow storing and publishing fares)
  travelpayouts  Aviasales Data API, free token (cached fares real users searched; coverage varies)
  serpapi        Google Flights via SerpApi (free tier ~250 searches/month: use --routes / --windows)
  amadeus        Amadeus Flight Offers Search (Enterprise API; Self-Service closed 17 Jul 2026)
  csv            A permitted feed file from an airline / data partner (see FEED_COLUMNS)

    python collector/collect.py --source travelpayouts --dry-run --routes 1   # probe: what comes back?
    python collector/collect.py --source travelpayouts                        # collect -> public/data/observations.json
    python collector/collect.py --source serpapi --routes 3 --windows 7,30
    python collector/collect.py --source csv --csv feed.csv --source-id src-indigo
    python collector/collect.py --source travelpayouts --store supabase       # optional database instead of file

Env: TRAVELPAYOUTS_TOKEN [, TRAVELPAYOUTS_MARKET]   SERPAPI_KEY   IGNAV_API_KEY
     AMADEUS_BASE_URL, AMADEUS_CLIENT_ID, AMADEUS_CLIENT_SECRET
     SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY (only with --store supabase; server-side only)
One row per route × airline × advance window × run, matching supabase/schema.sql `fare_observations`.
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ADVANCE_WINDOWS = (1, 7, 15, 30, 45)
TRACKED_AIRLINES = ("6E", "AI", "IX", "QP", "SG")  # must exist in the `airlines` table
IST = timezone(timedelta(hours=5, minutes=30))
ROUTES_FILE = Path(__file__).with_name("routes.json")
STORE_FILE = Path(__file__).parents[1] / "public" / "data" / "observations.json"
FEED_COLUMNS = ("route_id", "airline_code", "travel_date", "advance_days", "fare", "collected_at")


def http(method, url, headers=None, body=None, timeout=40):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError) as e:  # DNS/timeout/reset or invalid JSON: record a failed attempt, keep the run's other fares
        print(f"Request failed: {type(e).__name__}", file=sys.stderr)
        return 0, None


# ---------- Amadeus ----------

def amadeus_token(base, client_id, secret):
    body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}).encode()
    status, data = http("POST", f"{base}/v1/security/oauth2/token", {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if status != 200 or not data:
        raise SystemExit(f"Amadeus auth failed (HTTP {status}). Check AMADEUS_BASE_URL and credentials.")
    return data["access_token"]


def lowest_by_airline(offers):
    """Lowest grand total per marketing carrier of the first segment (non-stop search, so one segment)."""
    best = {}
    for o in offers or []:
        try:
            code = o["itineraries"][0]["segments"][0]["carrierCode"]
            fare = float(o["price"]["grandTotal"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if fare > 0 and (code not in best or fare < best[code]):
            best[code] = fare
    return best


def amadeus_fetcher(env):
    base = env["AMADEUS_BASE_URL"].rstrip("/")
    token = amadeus_token(base, env["AMADEUS_CLIENT_ID"], env["AMADEUS_CLIENT_SECRET"])

    def fetch(route, travel):
        q = urllib.parse.urlencode({
            "originLocationCode": route["origin"], "destinationLocationCode": route["destination"],
            "departureDate": travel, "adults": 1, "nonStop": "true", "travelClass": "ECONOMY",
            "currencyCode": "INR", "max": 250,
        })
        status, data = http("GET", f"{base}/v2/shopping/flight-offers?{q}", {"Authorization": f"Bearer {token}"})
        return status, lowest_by_airline((data or {}).get("data")) if status == 200 else {}
    return fetch


# ---------- Travelpayouts (Aviasales Data API) ----------

def tp_lowest(items):
    """Cheapest non-stop fare per airline from prices_for_dates `data` items."""
    best = {}
    for it in items or []:
        try:
            code, fare = it["airline"], float(it["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if it.get("transfers", 0) == 0 and fare > 0 and (code not in best or fare < best[code]):
            best[code] = fare
    return best


def travelpayouts_fetcher(env):
    def fetch(route, travel):
        q = {"origin": route["origin"], "destination": route["destination"], "departure_at": travel,
             "one_way": "true", "direct": "true", "currency": "inr", "sorting": "price", "limit": 1000,
             "token": env["TRAVELPAYOUTS_TOKEN"]}
        if env.get("TRAVELPAYOUTS_MARKET"):
            q["market"] = env["TRAVELPAYOUTS_MARKET"]
        status, data = http("GET", "https://api.travelpayouts.com/aviasales/v3/prices_for_dates?" + urllib.parse.urlencode(q))
        return status, tp_lowest((data or {}).get("data")) if status == 200 else {}
    return fetch


# ---------- SerpApi (Google Flights) ----------

def serp_lowest(data):
    """Cheapest non-stop fare per airline; flight_number looks like '6E 2134'."""
    best = {}
    for o in (data or {}).get("best_flights", []) + (data or {}).get("other_flights", []):
        try:
            legs = o["flights"]
            code, fare = legs[0]["flight_number"].split()[0], float(o["price"])
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            continue
        if len(legs) == 1 and fare > 0 and (code not in best or fare < best[code]):
            best[code] = fare
    return best


def serpapi_fetcher(env):
    def fetch(route, travel):
        q = urllib.parse.urlencode({
            "engine": "google_flights", "departure_id": route["origin"], "arrival_id": route["destination"],
            "outbound_date": travel, "type": 2, "stops": 1, "currency": "INR", "hl": "en", "gl": "in",
            "api_key": env["SERPAPI_KEY"],
        })
        status, data = http("GET", f"https://serpapi.com/search.json?{q}")
        return status, serp_lowest(data) if status == 200 else {}
    return fetch


# ---------- Ignav ----------

def ignav_lowest(data):
    """Cheapest non-stop INR fare per marketing airline."""
    best = {}
    for it in (data or {}).get("itineraries") or []:
        try:
            legs = it["outbound"]["segments"]
            code, fare, currency = legs[0]["marketing_carrier_code"], float(it["price"]["amount"]), it["price"]["currency"]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if len(legs) == 1 and currency == "INR" and fare > 0 and (code not in best or fare < best[code]):
            best[code] = fare
    return best


def ignav_fetcher(env):
    def fetch(route, travel):
        body = json.dumps({"origin": route["origin"], "destination": route["destination"], "departure_date": travel,
                           "max_stops": 0, "market": "IN"}).encode()
        status, data = http("POST", "https://ignav.com/api/fares/one-way",
                            {"X-Api-Key": env["IGNAV_API_KEY"], "Content-Type": "application/json"}, body)
        return status, ignav_lowest(data) if status == 200 else {}
    return fetch


def collect_live(routes, fetch, source_id, now, windows=ADVANCE_WINDOWS, pause=0.6):
    """One request per route x window; keep the lowest fare per tracked airline; report coverage."""
    rows, seen = [], {}
    for route in routes:
        for w in windows:
            travel = (now.date() + timedelta(days=w)).isoformat()
            status, fares = fetch(route, travel)
            stamp = datetime.now(timezone.utc).isoformat()
            for code in TRACKED_AIRLINES:
                if status != 200:
                    rows.append(row(route["id"], code, source_id, now, travel, w, None, stamp, f"HTTP_{status}" if status else "NETWORK"))
                elif code in fares:
                    rows.append(row(route["id"], code, source_id, now, travel, w, fares[code], stamp))
                    seen[code] = seen.get(code, 0) + 1
            time.sleep(pause)  # stay well under rate limits
    missing = [c for c in TRACKED_AIRLINES if c not in seen]
    print(f"{source_id} coverage: {seen or 'none'}; not returned: {missing or 'none'}", file=sys.stderr)
    if missing:
        print("  -> airlines not returned need permission or an authorised feed (use --source csv).", file=sys.stderr)
    return rows


# ---------- Permitted CSV feed ----------

def load_feed(path, route_ids, source_id):
    rows, bad = [], 0
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or set(FEED_COLUMNS) - set(reader.fieldnames):
            raise SystemExit(f"Feed must have columns: {', '.join(FEED_COLUMNS)}")
        for r in reader:
            try:
                w, fare = int(r["advance_days"]), float(r["fare"])
                collected = datetime.fromisoformat(r["collected_at"].replace("Z", "+00:00"))
                ok = r["route_id"] in route_ids and r["airline_code"] in TRACKED_AIRLINES and w in ADVANCE_WINDOWS and fare > 0 and collected.tzinfo
            except (ValueError, KeyError):
                ok = False
            if not ok:
                bad += 1
                continue
            rows.append(row(r["route_id"], r["airline_code"], source_id, collected.astimezone(IST), r["travel_date"], w, fare, collected.isoformat()))
    if bad:
        print(f"Skipped {bad} invalid feed rows (unknown route/airline, window not in {ADVANCE_WINDOWS}, fare <= 0, or timestamp without timezone).", file=sys.stderr)
    return rows


# ---------- File store (default: no database needed) ----------

def store_file(path, basket, rows):
    """Merge rows into one compact JSON file the site reads. Identical observations are not duplicated."""
    path = Path(path)
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"obs": []}
    key = lambda o: (o[0], o[1], o[2], o[3], o[4], o[5], o[7])  # route, airline, source, observed, travel, window, collected_at
    obs = {key(o): o for o in old["obs"]}
    for r in rows:
        o = [r["route_id"], r["airline_code"], r["source_id"], r["observed_date"], r["travel_date"], r["advance_days"],
             r["fare"], r["collected_at"], r["error_code"]]
        obs[key(o)] = o
    out = {
        "version": 1, "updated": datetime.now(timezone.utc).isoformat(),
        "routes": [{k: r[k] for k in ("id", "origin", "destination", "originCity", "destinationCity", "trafficWeight")} for r in basket["routes"]],
        "obs": sorted(obs.values(), key=lambda o: (o[3], o[0], o[1], o[5], o[7])),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")


# ---------- Supabase (optional) ----------

def row(route_id, airline, source_id, observed, travel_date, window, fare, collected_at, error=None):
    return {
        "route_id": route_id, "airline_code": airline, "source_id": source_id,
        "observed_date": observed.date().isoformat(), "travel_date": travel_date, "advance_days": window,
        "fare": round(fare, 2) if fare is not None else None, "currency": "INR", "collected_at": collected_at,
        "status": "success" if fare is not None else "failed", "error_code": error,
    }


def supabase(env, table, rows, upsert=False):
    url = f"{env['SUPABASE_URL'].rstrip('/')}/rest/v1/{table}" + ("?on_conflict=id" if upsert else "")
    key = env["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "Prefer": "return=minimal" + (",resolution=merge-duplicates" if upsert else "")}
    for i in range(0, len(rows), 500):
        status, _ = http("POST", url, headers, json.dumps(rows[i:i + 500]).encode())
        if status not in (200, 201, 204):
            raise SystemExit(f"Supabase write to {table} failed (HTTP {status}). Did you run supabase/schema.sql and 002_collection.sql?")


def load_env(path, env):
    """Fill empty settings from a local .env (KEY=value lines); real environment variables win."""
    if Path(path).exists():
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            k, eq, v = line.partition("=")
            if eq and not k.lstrip().startswith("#") and not env.get(k.strip()):
                env[k.strip()] = v.strip().strip("\"'")


def need(env, *keys):
    missing = [k for k in keys if not env.get(k)]
    if missing:
        raise SystemExit(f"Missing environment variables: {', '.join(missing)}")


SOURCES = {
    "travelpayouts": (("TRAVELPAYOUTS_TOKEN",), travelpayouts_fetcher),
    "serpapi": (("SERPAPI_KEY",), serpapi_fetcher),
    "ignav": (("IGNAV_API_KEY",), ignav_fetcher),
    "amadeus": (("AMADEUS_BASE_URL", "AMADEUS_CLIENT_ID", "AMADEUS_CLIENT_SECRET"), amadeus_fetcher),
}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=[*SOURCES, "csv"], required=True)
    ap.add_argument("--csv", help="permitted feed file (with --source csv)")
    ap.add_argument("--source-id", help="data_sources.id (default src-<source>; src-feed for csv)")
    ap.add_argument("--routes", type=int, help="only the first N routes (probing / free-tier quotas)")
    ap.add_argument("--windows", help="comma list of advance windows, e.g. 7,30 (default all)")
    ap.add_argument("--store", choices=["file", "supabase"], default="file")
    ap.add_argument("--dry-run", action="store_true", help="print rows, write nothing")
    args = ap.parse_args()
    env = os.environ
    load_env(Path(__file__).parents[1] / ".env", env)
    basket = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))
    routes = basket["routes"][: args.routes] if args.routes else basket["routes"]
    windows = tuple(int(w) for w in args.windows.split(",")) if args.windows else ADVANCE_WINDOWS
    if set(windows) - set(ADVANCE_WINDOWS):
        raise SystemExit(f"--windows must be from {ADVANCE_WINDOWS}")

    if args.source == "csv":
        if not args.csv:
            raise SystemExit("--csv is required with --source csv")
        rows = load_feed(args.csv, {r["id"] for r in routes}, args.source_id or "src-feed")
    else:
        keys, make = SOURCES[args.source]
        need(env, *keys)
        rows = collect_live(routes, make(env), args.source_id or f"src-{args.source}", datetime.now(IST), windows)

    ok = sum(r["status"] == "success" for r in rows)
    print(f"{len(rows)} observations ({ok} with fares, {len(rows) - ok} failed attempts)", file=sys.stderr)
    if args.dry_run:
        print(json.dumps(rows[:20], indent=2))
        return
    if args.store == "file":
        store_file(STORE_FILE, basket, rows)
        print(f"Saved to {STORE_FILE}", file=sys.stderr)
        return
    need(env, "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY")
    supabase(env, "routes", [{"id": r["id"], "origin_code": r["origin"], "destination_code": r["destination"], "traffic_weight": r["trafficWeight"]} for r in basket["routes"]], upsert=True)
    supabase(env, "fare_observations", rows)
    print("Stored in Supabase.", file=sys.stderr)


if __name__ == "__main__":
    main()
