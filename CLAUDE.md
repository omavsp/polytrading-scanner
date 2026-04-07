# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A trading signal system that compares live METAR airport sensor data against Polymarket temperature market prices to find mispricings. When the sensor already knows the answer but the market hasn't priced it in, that gap is the trade.

**Status**: Paper trading mode only. Do not touch execution mode unless explicitly told.

## Commands

```
make scanner        # run scanner in 30-minute loop
make scanner-once   # run scanner once (for testing)
make dashboard      # start FastAPI dashboard on port 8000
make resolver       # run resolver in 2-hour loop
make all            # run scanner + dashboard as background processes
pip install -r requirements.txt  # install dependencies
```

## Architecture

Three separate processes share one SQLite database via `db.py`:

```
scanner.py ──→ opportunities.db ←── app.py (FastAPI dashboard)
                     ↑
               resolver.py
```

- **scanner.py** — Pulls METAR temps + Polymarket prices every 30 min, calculates edge scores, writes opportunities to SQLite
- **resolver.py** — Every 2 hours, checks pending paper trades against Polymarket resolution + NOAA cross-verification
- **app.py** — FastAPI + Jinja2 dashboard with 4 tabs (Live Signals, Paper Ledger, Analytics, City Config)
- **db.py** — Shared database module (schema init, queries). All three processes import this.

Scanner and dashboard must remain separate processes — never combine them.

## Critical domain knowledge

### Resolution mechanics
- Markets resolve in **WHOLE DEGREES CELSIUS** regardless of whether brackets show Fahrenheit
- Source: NOAA timeseries (`weather.gov/wrh/timeseries?site=ICAO`) for most cities, Weather Underground for some
- Same physical airport sensors as METAR, different interface
- Resolution source varies by city — stored in `cities.json` per city

### The Celsius rounding rule (never skip this)
Before flagging any trade, convert bracket boundaries to Celsius.
If METAR temp in Celsius is within **1.0°C of any bracket boundary**: set `EDGE_RISK=true`, exclude from actionable signals, but still log for analytics.
Example: 20.4°C and 20.6°C both round to 20°C — the boundary kills the edge.

### Edge calculation
```
edge_score = (0.85 - yes_price) / 0.85 * 100
```
Only flag when: `edge > 8%` AND `EDGE_RISK = false` AND `STATION_CONFLICT = false`

### Data sources
- METAR: `https://aviationweather.gov/api/data/metar?ids={stations}&format=json`
- Polymarket: `https://gamma-api.polymarket.com/events?tag_slug=weather&limit=100&active=true&order=liquidity&ascending=false`
- Polymarket `outcomePrices` is a JSON string array `["yes_price", "no_price"]` — index 0 is YES

### P&L calculation (paper trades)
- Stake: $100 per trade
- Shares purchased = `100 / entry_price`
- If YES wins: `payout = 100 / entry_price` (shares × $1.00)
- If YES loses: `payout = 0`
- `PnL = payout - stake`

## Database

SQLite with WAL mode for concurrent access. Two tables: `opportunities` and `paper_trades`. Schema defined in `db.py:init_db()`.

**Never delete or truncate `opportunities.db`.**

## cities.json

Each city entry has: `icao`, `aliases` (for Polymarket title matching), `resolution_source_url`, `resolution_unit` ("F" for US cities, "C" for international — per actual market rules), `bracket_unit` ("F" for US, "C" for international), `active` toggle.

Polymarket titles use informal names (e.g., "SF" not "San Francisco") — the `aliases` array handles matching.

## Resolver priority

Primary: check Polymarket's own resolution status via API.
Secondary: cross-verify against external source (NOAA/Wunderground/HK Observatory).
If they disagree by >1°C: set outcome=void, flag for manual review.
Do NOT build complex per-source parsers in phase 1.
Use Polymarket as source of truth, external sources as sanity check only.

## Execution mode (future — do not enable)

Controlled by `PAPER_MODE` in `.env`. When false: Polymarket CLOB API, $500/trade cap, $2000 total open cap, 2-minute delay with kill switch. Never set `PAPER_MODE=false` without explicit instruction.

## Deployment

- Scanner: Railway cron worker with volume mount for SQLite
- Dashboard: Railway web service (only when going live, migrate to Postgres first)

## Hard rules
- Never delete or truncate `opportunities.db`
- Never set `PAPER_MODE=false` without being told
- Never place real orders during paper phase
- Always show raw scanner output before building any UI
- Keep `scanner.py` and `app.py` as separate processes
- SQLite only during paper phase
- When resolution logic is ambiguous, fetch the actual market rules page
