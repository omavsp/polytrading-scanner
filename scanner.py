import json
import logging
import os
import re
import sys
import time
from datetime import datetime

import httpx
import schedule
from dotenv import load_dotenv

import db

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

logger = logging.getLogger("scanner")
logger.setLevel(LOG_LEVEL)

file_handler = logging.FileHandler("scanner.log")
file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(file_handler)

stream_handler = logging.StreamHandler(sys.stdout)
stream_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(stream_handler)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
METAR_URL = "https://aviationweather.gov/api/data/metar?ids={codes}&format=json"
POLYMARKET_URL = (
    "https://gamma-api.polymarket.com/events"
    "?tag_slug=weather&limit=100&active=true"
    "&order=liquidity&ascending=false"
)
EDGE_THRESHOLD = 8.0
FAIR_VALUE = 0.85
EDGE_RISK_MARGIN = 1.0  # degrees Celsius

# Regex for event title: "Highest temperature in Dallas on April 7, 2026"
CITY_RE = re.compile(r"temperature in (.+?) on ", re.IGNORECASE)

# Regex for bracket labels: "49°F or below", "50-51°F", "84°F or higher"
BRACKET_RE = re.compile(
    r"(\d+)(?:\s*[-\u2013]\s*(\d+))?\s*°\s*([FCfc])\s*(or below|or lower|or higher|or above)?",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# City loading
# ---------------------------------------------------------------------------
def load_cities():
    with open("cities.json") as f:
        cities = json.load(f)
    return {name: cfg for name, cfg in cities.items() if cfg.get("active", True)}


# ---------------------------------------------------------------------------
# METAR
# ---------------------------------------------------------------------------
def fetch_metar(icao_codes):
    """Fetch METAR data for a list of ICAO codes. Returns dict keyed by ICAO."""
    codes = ",".join(icao_codes)
    url = METAR_URL.format(codes=codes)
    logger.debug("Fetching METAR: %s", url)
    resp = httpx.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    result = {}
    for obs in data:
        icao = obs.get("icaoId", "").upper()
        temp_c = obs.get("temp")
        if icao and temp_c is not None:
            result[icao] = {
                "temp_c": float(temp_c),
                "temp_f": float(temp_c) * 9 / 5 + 32,
                "lat": obs.get("lat"),
                "lon": obs.get("lon"),
                "obs_time": obs.get("obsTime"),
                "raw": obs.get("rawOb", ""),
            }
    return result


# ---------------------------------------------------------------------------
# Polymarket
# ---------------------------------------------------------------------------
def fetch_polymarket_weather():
    """Fetch active weather events from Polymarket gamma API."""
    logger.debug("Fetching Polymarket weather events")
    resp = httpx.get(POLYMARKET_URL, timeout=15)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# City matching
# ---------------------------------------------------------------------------
def match_city(event_title, cities):
    """Extract city from event title and match to cities.json config.
    Returns (city_name, city_config) or (None, None)."""
    m = CITY_RE.search(event_title)
    if not m:
        return None, None

    raw_city = m.group(1).strip()

    # Direct name match (case-insensitive)
    for name, cfg in cities.items():
        if raw_city.lower() == name.lower():
            return name, cfg
        for alias in cfg.get("aliases", []):
            if raw_city.lower() == alias.lower():
                return name, cfg

    # Substring fallback
    for name, cfg in cities.items():
        if name.lower() in raw_city.lower() or raw_city.lower() in name.lower():
            return name, cfg
        for alias in cfg.get("aliases", []):
            if alias.lower() in raw_city.lower() or raw_city.lower() in alias.lower():
                return name, cfg

    logger.debug("No city match for: %s", raw_city)
    return None, None


# ---------------------------------------------------------------------------
# Bracket parsing
# ---------------------------------------------------------------------------
def parse_bracket(label):
    """Parse bracket label like '50-51°F' into (min, max, unit).
    Returns (bracket_min, bracket_max, unit) where min/max can be None
    for open-ended brackets."""
    m = BRACKET_RE.search(label)
    if not m:
        logger.warning("Could not parse bracket: %s", label)
        return None, None, None

    val1 = float(m.group(1))
    val2 = float(m.group(2)) if m.group(2) else None
    unit = m.group(3).upper()
    qualifier = (m.group(4) or "").lower()

    if "below" in qualifier or "lower" in qualifier:
        return None, val1, unit
    elif "higher" in qualifier or "above" in qualifier:
        return val1, None, unit
    elif val2 is not None:
        return val1, val2, unit
    else:
        # Single value without qualifier — treat as exact bracket
        return val1, val1, unit

    return None, None, None


def to_celsius(val, unit):
    """Convert a temperature value to Celsius."""
    if unit == "C":
        return val
    return (val - 32) * 5 / 9


def bracket_boundaries_celsius(bracket_min, bracket_max, unit):
    """Get all bracket boundary values in Celsius for edge risk checking."""
    boundaries = []
    if bracket_min is not None:
        boundaries.append(to_celsius(bracket_min, unit))
    if bracket_max is not None:
        boundaries.append(to_celsius(bracket_max, unit))
    return boundaries


# ---------------------------------------------------------------------------
# Edge risk & conflict checks
# ---------------------------------------------------------------------------
def check_edge_risk(metar_temp_c, boundaries_c):
    """Returns True if METAR temp is within 1.0°C of any bracket boundary."""
    for boundary in boundaries_c:
        if abs(metar_temp_c - boundary) < EDGE_RISK_MARGIN:
            return True
    return False


def check_station_conflict(target_icao, metar_data):
    """Check if nearby stations disagree by >1°C.
    Uses simple lat/lon proximity (~2 degrees ≈ 200km)."""
    target = metar_data.get(target_icao)
    if not target or target.get("lat") is None:
        return False

    target_temp = target["temp_c"]
    target_lat = target["lat"]
    target_lon = target["lon"]

    for icao, obs in metar_data.items():
        if icao == target_icao:
            continue
        if obs.get("lat") is None:
            continue
        lat_diff = abs(obs["lat"] - target_lat)
        lon_diff = abs(obs["lon"] - target_lon)
        if lat_diff < 2.0 and lon_diff < 2.0:
            if abs(obs["temp_c"] - target_temp) > 1.0:
                logger.warning(
                    "Station conflict: %s (%.1f°C) vs %s (%.1f°C)",
                    target_icao, target_temp, icao, obs["temp_c"],
                )
                return True
    return False


# ---------------------------------------------------------------------------
# Edge calculation
# ---------------------------------------------------------------------------
def calculate_edge(yes_price):
    """Edge score = (fair_value - yes_price) / fair_value * 100"""
    if yes_price >= FAIR_VALUE:
        return 0.0
    return (FAIR_VALUE - yes_price) / FAIR_VALUE * 100


def temp_in_bracket(temp, bracket_min, bracket_max):
    """Check if temperature falls within the bracket range."""
    if bracket_min is not None and bracket_max is not None:
        return bracket_min <= temp <= bracket_max
    elif bracket_min is not None:  # "X or higher"
        return temp >= bracket_min
    elif bracket_max is not None:  # "X or below"
        return temp <= bracket_max
    return False


# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------
def scan_once():
    """Run one complete scan cycle."""
    logger.info("=" * 60)
    logger.info("Starting scan at %s", datetime.now().isoformat())

    cities = load_cities()
    if not cities:
        logger.error("No active cities in cities.json")
        return

    # Fetch METAR for all active city ICAOs
    icao_codes = [cfg["icao"] for cfg in cities.values()]
    try:
        metar_data = fetch_metar(icao_codes)
    except Exception as e:
        logger.error("METAR fetch failed: %s", e)
        return

    logger.info("METAR data received for %d stations", len(metar_data))
    for icao, obs in metar_data.items():
        logger.info("  %s: %.1f°C (%.1f°F)", icao, obs["temp_c"], obs["temp_f"])

    # Fetch Polymarket events
    try:
        events = fetch_polymarket_weather()
    except Exception as e:
        logger.error("Polymarket fetch failed: %s", e)
        return

    logger.info("Polymarket returned %d weather events", len(events))

    # Process each event
    opportunities = []
    scan_timestamp = datetime.now().isoformat()

    for event in events:
        title = event.get("title", "")
        city_name, city_cfg = match_city(title, cities)
        if not city_name:
            continue

        icao = city_cfg["icao"]
        metar = metar_data.get(icao)
        if not metar:
            logger.warning("No METAR data for %s (%s)", city_name, icao)
            continue

        markets = event.get("markets", [])
        for market in markets:
            if market.get("closed"):
                continue

            # Parse bracket from groupItemTitle or question
            bracket_label = market.get("groupItemTitle", "") or market.get("question", "")
            bracket_min, bracket_max, parsed_unit = parse_bracket(bracket_label)
            if parsed_unit is None:
                continue

            # Use the unit from the bracket label itself (authoritative)
            temp_in_unit = metar["temp_f"] if parsed_unit == "F" else metar["temp_c"]

            # Get YES price
            outcome_prices = market.get("outcomePrices")
            if not outcome_prices:
                continue
            if isinstance(outcome_prices, str):
                outcome_prices = json.loads(outcome_prices)
            yes_price = float(outcome_prices[0])

            # Check if current temp falls in this bracket
            if not temp_in_bracket(temp_in_unit, bracket_min, bracket_max):
                continue

            # Edge risk check — always convert boundaries to Celsius
            boundaries_c = bracket_boundaries_celsius(bracket_min, bracket_max, parsed_unit)
            edge_risk = check_edge_risk(metar["temp_c"], boundaries_c)

            # Station conflict check
            station_conflict = check_station_conflict(icao, metar_data)

            # Calculate edge
            edge_score = calculate_edge(yes_price)

            opp = {
                "city": city_name,
                "icao": icao,
                "metar_temp_c": metar["temp_c"],
                "metar_temp_f": metar["temp_f"],
                "bracket_label": bracket_label,
                "bracket_min": bracket_min,
                "bracket_max": bracket_max,
                "yes_price": yes_price,
                "edge_score": round(edge_score, 2),
                "market_id": market.get("id", ""),
                "condition_id": market.get("conditionId", ""),
                "edge_risk": edge_risk,
                "station_conflict": station_conflict,
            }

            # Write to DB
            opp_id = db.insert_opportunity(opp)
            opp["id"] = opp_id
            opportunities.append(opp)

    # Print results
    actionable = [o for o in opportunities
                  if o["edge_score"] > EDGE_THRESHOLD
                  and not o["edge_risk"]
                  and not o["station_conflict"]]

    logger.info("-" * 60)
    logger.info("SCAN RESULTS: %d opportunities found, %d actionable",
                len(opportunities), len(actionable))
    logger.info("-" * 60)

    if not opportunities:
        logger.info("No opportunities found this cycle.")
        return

    # Print formatted table
    header = f"{'City':<16} {'METAR':>8} {'Bracket':<16} {'Price':>6} {'Edge%':>6} {'Flags':<12}"
    logger.info(header)
    logger.info("-" * len(header))

    for opp in sorted(opportunities, key=lambda x: x["edge_score"], reverse=True):
        flags = []
        if opp["edge_risk"]:
            flags.append("EDGE_RISK")
        if opp["station_conflict"]:
            flags.append("CONFLICT")
        if opp["edge_score"] <= EDGE_THRESHOLD:
            flags.append("LOW_EDGE")
        flag_str = ",".join(flags) if flags else "OK"

        temp_str = f"{opp['metar_temp_f']:.0f}°F/{opp['metar_temp_c']:.0f}°C"
        logger.info(
            f"{opp['city']:<16} {temp_str:>8} {opp['bracket_label']:<16} "
            f"${opp['yes_price']:.2f}  {opp['edge_score']:>5.1f}%  {flag_str}"
        )

    logger.info("=" * 60)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    db.init_db()

    if "--once" in sys.argv:
        scan_once()
        return

    logger.info("Scanner starting — will run every 30 minutes")
    scan_once()
    schedule.every(30).minutes.do(scan_once)

    while True:
        schedule.run_pending()
        time.sleep(1)


if __name__ == "__main__":
    main()
