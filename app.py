import json
import os

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import db

load_dotenv()

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# Runtime state
execution_paused = os.environ.get("EXECUTION_PAUSED", "false").lower() == "true"


def common_context():
    """Context vars shared by all templates."""
    paper_mode = os.environ.get("PAPER_MODE", "true").lower() == "true"

    # Get last scan timestamp
    conn = db.get_connection()
    row = conn.execute("SELECT MAX(timestamp) as ts FROM opportunities").fetchone()
    conn.close()
    last_scan = row["ts"] if row and row["ts"] else None

    return {
        "paper_mode": paper_mode,
        "execution_paused": execution_paused,
        "last_scan": last_scan,
    }


# ---------------------------------------------------------------------------
# Tab 1: Live Signals
# ---------------------------------------------------------------------------
@app.get("/")
async def root():
    return RedirectResponse(url="/signals")


@app.get("/signals")
async def signals(request: Request):
    opportunities = db.get_latest_opportunities()
    ctx = common_context()
    return templates.TemplateResponse("signals.html", {
        "request": request,
        "active_tab": "signals",
        "opportunities": opportunities,
        **ctx,
    })


@app.post("/paper-trade/{opportunity_id}")
async def paper_trade(opportunity_id: int):
    opp = db.get_opportunity_by_id(opportunity_id)
    if not opp:
        return RedirectResponse(url="/signals", status_code=303)
    if opp["status"] != "active":
        return RedirectResponse(url="/signals", status_code=303)

    db.insert_paper_trade({
        "opportunity_id": opportunity_id,
        "city": opp["city"],
        "bracket_label": opp["bracket_label"],
        "entry_price": opp["yes_price"],
        "stake_usdc": 100.0,
    })
    return RedirectResponse(url="/signals", status_code=303)


# ---------------------------------------------------------------------------
# Tab 2: Paper Ledger
# ---------------------------------------------------------------------------
@app.get("/ledger")
async def ledger(request: Request, city: str = "", date_from: str = "", date_to: str = ""):
    trades = db.get_all_trades(
        city=city or None,
        date_from=date_from or None,
        date_to=date_to or None,
    )

    # Calculate stats
    resolved = [t for t in trades if t["outcome"] in ("won", "lost")]
    wins = sum(1 for t in resolved if t["outcome"] == "won")
    total_pnl = sum(t["pnl"] or 0 for t in trades if t["pnl"] is not None)
    total_staked = sum(t["stake_usdc"] for t in resolved) if resolved else 0

    stats = {
        "total": len(trades),
        "win_rate": (wins / len(resolved) * 100) if resolved else 0,
        "total_pnl": total_pnl,
        "roi": (total_pnl / total_staked * 100) if total_staked > 0 else 0,
    }

    # Get unique cities for filter dropdown
    conn = db.get_connection()
    city_rows = conn.execute("SELECT DISTINCT city FROM paper_trades ORDER BY city").fetchall()
    conn.close()
    city_list = [r["city"] for r in city_rows]

    ctx = common_context()
    return templates.TemplateResponse("ledger.html", {
        "request": request,
        "active_tab": "ledger",
        "trades": trades,
        "stats": stats,
        "cities": city_list,
        "filter_city": city,
        "filter_date_from": date_from,
        "filter_date_to": date_to,
        **ctx,
    })


# ---------------------------------------------------------------------------
# Tab 3: Analytics
# ---------------------------------------------------------------------------
@app.get("/analytics")
async def analytics(request: Request):
    conn = db.get_connection()

    # Check if we have any resolved trades
    resolved_count = conn.execute(
        "SELECT COUNT(*) as c FROM paper_trades WHERE outcome IN ('won','lost')"
    ).fetchone()["c"]

    if resolved_count == 0:
        conn.close()
        ctx = common_context()
        return templates.TemplateResponse("analytics.html", {
            "request": request,
            "active_tab": "analytics",
            "has_data": False,
            **ctx,
        })

    # Win rate by city
    city_rows = conn.execute("""
        SELECT city,
               COUNT(*) as total,
               SUM(CASE WHEN outcome='won' THEN 1 ELSE 0 END) as wins
        FROM paper_trades
        WHERE outcome IN ('won','lost')
        GROUP BY city ORDER BY city
    """).fetchall()
    city_data = {
        "labels": [r["city"] for r in city_rows],
        "values": [round(r["wins"] / r["total"] * 100, 1) if r["total"] > 0 else 0 for r in city_rows],
    }

    # Win rate by edge bucket
    edge_rows = conn.execute("""
        SELECT
            CASE
                WHEN o.edge_score < 10 THEN '<10%'
                WHEN o.edge_score < 15 THEN '10-15%'
                ELSE '15%+'
            END as bucket,
            COUNT(*) as total,
            SUM(CASE WHEN pt.outcome='won' THEN 1 ELSE 0 END) as wins
        FROM paper_trades pt
        JOIN opportunities o ON pt.opportunity_id = o.id
        WHERE pt.outcome IN ('won','lost')
        GROUP BY bucket
        ORDER BY MIN(o.edge_score)
    """).fetchall()
    edge_data = {
        "labels": [r["bucket"] for r in edge_rows],
        "values": [round(r["wins"] / r["total"] * 100, 1) if r["total"] > 0 else 0 for r in edge_rows],
    }

    # Win rate by hour
    hour_rows = conn.execute("""
        SELECT CAST(strftime('%H', entry_time) AS INTEGER) as hour,
               COUNT(*) as total,
               SUM(CASE WHEN outcome='won' THEN 1 ELSE 0 END) as wins
        FROM paper_trades
        WHERE outcome IN ('won','lost')
        GROUP BY hour ORDER BY hour
    """).fetchall()
    hour_data = {
        "labels": [f"{r['hour']}:00" for r in hour_rows],
        "values": [round(r["wins"] / r["total"] * 100, 1) if r["total"] > 0 else 0 for r in hour_rows],
    }

    # Scatter: edge score vs outcome
    scatter_rows = conn.execute("""
        SELECT o.edge_score, pt.outcome
        FROM paper_trades pt
        JOIN opportunities o ON pt.opportunity_id = o.id
        WHERE pt.outcome IN ('won','lost')
    """).fetchall()
    scatter_data = {
        "won": [{"x": r["edge_score"], "y": 1} for r in scatter_rows if r["outcome"] == "won"],
        "lost": [{"x": r["edge_score"], "y": 0} for r in scatter_rows if r["outcome"] == "lost"],
    }

    # EDGE_RISK analysis
    # Count edge_risk opportunities and check if similar resolved trades won/lost
    edge_risk_total = conn.execute(
        "SELECT COUNT(*) as c FROM opportunities WHERE edge_risk = 1"
    ).fetchone()["c"]

    edge_risk_stats = {
        "total": edge_risk_total,
        "would_won": 0,
        "would_lost": 0,
        "save_rate": 0.0,
    }

    conn.close()

    ctx = common_context()
    return templates.TemplateResponse("analytics.html", {
        "request": request,
        "active_tab": "analytics",
        "has_data": True,
        "city_data": city_data,
        "edge_data": edge_data,
        "hour_data": hour_data,
        "scatter_data": scatter_data,
        "edge_risk_stats": edge_risk_stats,
        **ctx,
    })


# ---------------------------------------------------------------------------
# Tab 4: City Config
# ---------------------------------------------------------------------------
@app.get("/config")
async def config_page(request: Request):
    with open("cities.json") as f:
        cities_raw = json.load(f)

    # Get last METAR reading per city from DB
    conn = db.get_connection()
    last_temps = {}
    for row in conn.execute("""
        SELECT city, metar_temp_c, metar_temp_f
        FROM opportunities
        WHERE id IN (
            SELECT MAX(id) FROM opportunities GROUP BY city
        )
    """).fetchall():
        last_temps[row["city"]] = {
            "temp_c": row["metar_temp_c"],
            "temp_f": row["metar_temp_f"],
        }
    conn.close()

    cities = []
    for name, cfg in cities_raw.items():
        lt = last_temps.get(name, {})
        cities.append({
            "name": name,
            "icao": cfg["icao"],
            "resolution_source_url": cfg.get("resolution_source_url", ""),
            "resolution_unit": cfg.get("resolution_unit", "C"),
            "bracket_unit": cfg.get("bracket_unit", "C"),
            "active": cfg.get("active", True),
            "last_temp_c": lt.get("temp_c"),
            "last_temp_f": lt.get("temp_f"),
        })

    ctx = common_context()
    return templates.TemplateResponse("config.html", {
        "request": request,
        "active_tab": "config",
        "cities": cities,
        **ctx,
    })


@app.post("/config/{city_name}")
async def update_config(city_name: str, request: Request):
    form = await request.form()

    with open("cities.json") as f:
        cities = json.load(f)

    if city_name in cities:
        cities[city_name]["resolution_source_url"] = form.get("resolution_source_url", "")
        cities[city_name]["active"] = "active" in form

        with open("cities.json", "w") as f:
            json.dump(cities, f, indent=2)

    return RedirectResponse(url="/config", status_code=303)


# ---------------------------------------------------------------------------
# Kill Switch
# ---------------------------------------------------------------------------
@app.post("/kill-switch")
async def kill_switch():
    global execution_paused
    execution_paused = not execution_paused
    return RedirectResponse(url="/signals", status_code=303)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
@app.on_event("startup")
async def startup():
    db.init_db()
