import os
import sqlite3


def get_db_path():
    return os.environ.get("DB_PATH", "./opportunities.db")


def get_connection():
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = get_connection()
    with conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS opportunities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                city TEXT NOT NULL,
                icao TEXT NOT NULL,
                metar_temp_c REAL NOT NULL,
                metar_temp_f REAL NOT NULL,
                bracket_label TEXT NOT NULL,
                bracket_min REAL,
                bracket_max REAL,
                yes_price REAL NOT NULL,
                edge_score REAL NOT NULL,
                market_id TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'paper_traded', 'expired')),
                edge_risk INTEGER NOT NULL DEFAULT 0,
                station_conflict INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
                entry_time TEXT NOT NULL DEFAULT (datetime('now')),
                city TEXT NOT NULL,
                bracket_label TEXT NOT NULL,
                entry_price REAL NOT NULL,
                stake_usdc REAL NOT NULL DEFAULT 100.0,
                outcome TEXT NOT NULL DEFAULT 'pending'
                    CHECK(outcome IN ('pending', 'won', 'lost', 'void')),
                payout REAL,
                pnl REAL,
                resolution_temp_c REAL,
                resolved_at TEXT
            );
        """)
    conn.close()


def insert_opportunity(data):
    conn = get_connection()
    with conn:
        cursor = conn.execute("""
            INSERT INTO opportunities
                (city, icao, metar_temp_c, metar_temp_f, bracket_label,
                 bracket_min, bracket_max, yes_price, edge_score,
                 market_id, condition_id, edge_risk, station_conflict)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            data["city"], data["icao"], data["metar_temp_c"], data["metar_temp_f"],
            data["bracket_label"], data.get("bracket_min"), data.get("bracket_max"),
            data["yes_price"], data["edge_score"], data["market_id"],
            data["condition_id"], int(data.get("edge_risk", False)),
            int(data.get("station_conflict", False))
        ))
        row_id = cursor.lastrowid
    conn.close()
    return row_id


def insert_paper_trade(data):
    conn = get_connection()
    with conn:
        cursor = conn.execute("""
            INSERT INTO paper_trades
                (opportunity_id, city, bracket_label, entry_price, stake_usdc)
            VALUES (?, ?, ?, ?, ?)
        """, (
            data["opportunity_id"], data["city"], data["bracket_label"],
            data["entry_price"], data.get("stake_usdc", 100.0)
        ))
        row_id = cursor.lastrowid
        conn.execute(
            "UPDATE opportunities SET status = 'paper_traded' WHERE id = ?",
            (data["opportunity_id"],)
        )
    conn.close()
    return row_id


def get_latest_opportunities():
    conn = get_connection()
    rows = conn.execute("""
        SELECT * FROM opportunities
        WHERE timestamp = (SELECT MAX(timestamp) FROM opportunities)
        ORDER BY edge_score DESC
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_active_opportunities():
    conn = get_connection()
    rows = conn.execute("""
        SELECT * FROM opportunities
        WHERE status = 'active'
        ORDER BY edge_score DESC
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_pending_trades():
    conn = get_connection()
    rows = conn.execute("""
        SELECT pt.*, o.market_id, o.condition_id, o.icao,
               o.bracket_min, o.bracket_max
        FROM paper_trades pt
        JOIN opportunities o ON pt.opportunity_id = o.id
        WHERE pt.outcome = 'pending'
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_trades(city=None, date_from=None, date_to=None):
    conn = get_connection()
    query = "SELECT * FROM paper_trades WHERE 1=1"
    params = []
    if city:
        query += " AND city = ?"
        params.append(city)
    if date_from:
        query += " AND entry_time >= ?"
        params.append(date_from)
    if date_to:
        query += " AND entry_time <= ?"
        params.append(date_to)
    query += " ORDER BY entry_time DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_trade_resolution(trade_id, outcome, payout, pnl, resolution_temp_c):
    conn = get_connection()
    with conn:
        conn.execute("""
            UPDATE paper_trades
            SET outcome = ?, payout = ?, pnl = ?,
                resolution_temp_c = ?, resolved_at = datetime('now')
            WHERE id = ?
        """, (outcome, payout, pnl, resolution_temp_c, trade_id))
    conn.close()


def get_opportunity_by_id(opp_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM opportunities WHERE id = ?", (opp_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None
