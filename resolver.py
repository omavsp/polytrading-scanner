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

logger = logging.getLogger("resolver")
logger.setLevel(LOG_LEVEL)

file_handler = logging.FileHandler("scanner.log")
file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [resolver] %(message)s"))
logger.addHandler(file_handler)

stream_handler = logging.StreamHandler(sys.stdout)
stream_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [resolver] %(message)s"))
logger.addHandler(stream_handler)


# ---------------------------------------------------------------------------
# Polymarket resolution check
# ---------------------------------------------------------------------------
def fetch_market_status(condition_id):
    """Check if a Polymarket market has resolved.
    Returns dict with 'resolved' bool and 'outcome' ('yes'/'no'/None)."""
    url = f"https://gamma-api.polymarket.com/markets?condition_id={condition_id}"
    resp = httpx.get(url, timeout=15)
    resp.raise_for_status()
    markets = resp.json()

    if not markets:
        return {"resolved": False, "outcome": None}

    market = markets[0] if isinstance(markets, list) else markets

    # Check resolution status
    if not market.get("closed"):
        return {"resolved": False, "outcome": None}

    # Parse outcome prices to determine winner
    outcome_prices = market.get("outcomePrices")
    if outcome_prices:
        if isinstance(outcome_prices, str):
            outcome_prices = json.loads(outcome_prices)
        yes_price = float(outcome_prices[0])
        # Resolved market: YES price is 1.0 (won) or 0.0 (lost)
        if yes_price >= 0.99:
            return {"resolved": True, "outcome": "yes"}
        elif yes_price <= 0.01:
            return {"resolved": True, "outcome": "no"}

    # Market is closed but prices aren't definitive yet
    return {"resolved": False, "outcome": None}


# ---------------------------------------------------------------------------
# Weather Underground verification
# ---------------------------------------------------------------------------
def fetch_wunderground_high(resolution_url, date_str):
    """Fetch the high temperature from Weather Underground for a given date.
    Returns temp as float or None if unavailable.

    date_str format: 'YYYY-MM-DD'
    """
    # Wunderground URL format: .../history/daily/.../date/YYYY-M-D
    # Parse date parts
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        date_path = f"date/{dt.year}-{dt.month}-{dt.day}"
        url = f"{resolution_url}/{date_path}"

        logger.debug("Fetching Wunderground: %s", url)
        resp = httpx.get(url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
        html = resp.text

        # Try to extract high temp from the page
        # Wunderground embeds data in JSON within a script tag
        # Look for "Temperature" section with "Max" value
        # This is fragile and may need updating if WU changes their page
        high_match = re.search(r'"maxTempAvg":\s*([\d.]+)', html)
        if high_match:
            return float(high_match.group(1))

        # Alternative pattern
        high_match = re.search(r'"max":\s*\{[^}]*"imperial":\s*([\d.]+)', html)
        if high_match:
            return float(high_match.group(1))

        logger.warning("Could not parse high temp from Wunderground: %s", url)
        return None
    except Exception as e:
        logger.error("Wunderground fetch failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# NOAA verification (for Tel Aviv)
# ---------------------------------------------------------------------------
def fetch_noaa_high(resolution_url, date_str):
    """Fetch high temp from NOAA timeseries page.
    Returns temp in Celsius or None."""
    try:
        logger.debug("Fetching NOAA: %s", resolution_url)
        resp = httpx.get(resolution_url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
        # NOAA timeseries returns HTML — parsing would require
        # specific logic. For now, log and return None for manual check.
        logger.info("NOAA data fetched for manual verification: %s", resolution_url)
        return None
    except Exception as e:
        logger.error("NOAA fetch failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# Resolution logic
# ---------------------------------------------------------------------------
def resolve_trade(trade, cities):
    """Attempt to resolve a single pending trade.
    Returns (outcome, payout, pnl, resolution_temp) or None if not resolvable yet."""

    condition_id = trade["condition_id"]
    city = trade["city"]

    # Check Polymarket resolution
    try:
        status = fetch_market_status(condition_id)
    except Exception as e:
        logger.error("Failed to check market status for %s: %s", condition_id, e)
        return None

    if not status["resolved"]:
        return None

    # Determine outcome
    poly_outcome = status["outcome"]  # "yes" or "no"

    # Calculate P&L
    entry_price = trade["entry_price"]
    stake = trade["stake_usdc"]

    if poly_outcome == "yes":
        outcome = "won"
        payout = stake / entry_price  # shares * $1.00
        pnl = payout - stake
    else:
        outcome = "lost"
        payout = 0.0
        pnl = -stake

    # Cross-verify against resolution source
    city_cfg = cities.get(city, {})
    resolution_url = city_cfg.get("resolution_source_url", "")
    resolution_temp = None

    if resolution_url:
        # Extract date from trade entry_time
        try:
            entry_dt = datetime.fromisoformat(trade["entry_time"])
            date_str = entry_dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            date_str = None

        if date_str:
            if "weather.gov/wrh/timeseries" in resolution_url:
                resolution_temp = fetch_noaa_high(resolution_url, date_str)
            elif "wunderground.com" in resolution_url:
                resolution_temp = fetch_wunderground_high(resolution_url, date_str)
            elif "weather.gov.hk" in resolution_url:
                logger.info("HK Observatory verification requires manual check: %s",
                            resolution_url)
            else:
                logger.warning("Unknown resolution source type: %s", resolution_url)

        # If we got an independent temp, check for disagreement
        if resolution_temp is not None:
            # Determine if the independent temp agrees with the Polymarket outcome
            bracket_min = trade.get("bracket_min")
            bracket_max = trade.get("bracket_max")

            # Check if resolution temp falls in the bracket
            in_bracket = True
            if bracket_min is not None and resolution_temp < bracket_min:
                in_bracket = False
            if bracket_max is not None and resolution_temp > bracket_max:
                in_bracket = False

            poly_says_in_bracket = (poly_outcome == "yes")

            if in_bracket != poly_says_in_bracket:
                logger.warning(
                    "DISAGREEMENT for trade %d (%s): Polymarket says %s, "
                    "but resolution source temp %.1f %s bracket [%s, %s]",
                    trade["id"], city, poly_outcome, resolution_temp,
                    "IN" if in_bracket else "NOT IN",
                    bracket_min, bracket_max
                )
                return ("void", 0.0, 0.0, resolution_temp)

    logger.info(
        "Resolved trade %d (%s): %s, PnL: $%.2f",
        trade["id"], city, outcome, pnl
    )

    return (outcome, payout, pnl, resolution_temp)


# ---------------------------------------------------------------------------
# Main resolver loop
# ---------------------------------------------------------------------------
def resolve_pending_trades():
    """Check all pending trades and resolve those whose markets have closed."""
    logger.info("=" * 60)
    logger.info("Starting resolution check at %s", datetime.now().isoformat())

    # Load cities for resolution source URLs
    with open("cities.json") as f:
        cities = json.load(f)

    pending = db.get_pending_trades()
    logger.info("Found %d pending trades to check", len(pending))

    resolved_count = 0
    for trade in pending:
        result = resolve_trade(trade, cities)
        if result is None:
            logger.debug("Trade %d (%s) not yet resolved", trade["id"], trade["city"])
            continue

        outcome, payout, pnl, resolution_temp = result
        db.update_trade_resolution(
            trade["id"], outcome, payout, pnl, resolution_temp
        )
        resolved_count += 1

    logger.info("Resolved %d of %d pending trades", resolved_count, len(pending))
    logger.info("=" * 60)


def main():
    db.init_db()

    if "--once" in sys.argv:
        resolve_pending_trades()
        return

    logger.info("Resolver starting — will run every 2 hours")
    resolve_pending_trades()
    schedule.every(2).hours.do(resolve_pending_trades)

    while True:
        schedule.run_pending()
        time.sleep(1)


if __name__ == "__main__":
    main()
