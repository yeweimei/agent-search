"""SQLite database for query logging and statistics."""

import asyncio
import math
import sqlite3
import os
import time
import logging
from pathlib import Path
from typing import Dict, List

logger = logging.getLogger("agentsearch.database")

QUERY_LOG_RETENTION_DAYS = int(os.getenv("QUERY_LOG_RETENTION_DAYS", "30"))
SQLITE_VACUUM_MIN_DELETED_ROWS = int(os.getenv("SQLITE_VACUUM_MIN_DELETED_ROWS", "1000"))


class QueryDatabase:
    """Simple SQLite database for tracking queries and engine performance."""
    
    def __init__(self, db_path: str | None = None):
        data_dir = Path(os.getenv("DATA_DIR", "data"))
        self.db_path = db_path or str(data_dir / "query_log.db")
        self.timeout = float(os.getenv("SQLITE_TIMEOUT", "5.0"))
        self.disabled = False
        self._ensure_data_dir()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=self.timeout)
        conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
        return conn
    
    def _ensure_data_dir(self):
        """Ensure the data directory exists."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
    
    def _init_db(self):
        """Initialize the database schema."""
        try:
            with self._connect() as conn:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError as exc:
                    logger.debug("SQLite WAL mode unavailable: %s", exc)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS query_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        query TEXT NOT NULL,
                        timestamp REAL NOT NULL,
                        engine TEXT NOT NULL,
                        result_count INTEGER NOT NULL,
                        response_time_ms REAL
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_query_timestamp
                    ON query_log(query, timestamp)
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_engine
                    ON query_log(engine)
                """)
                conn.commit()
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc).lower():
                self.disabled = True
                return
            raise
    
    def _log_query_sync(self, rows: List[tuple]) -> None:
        try:
            with self._connect() as conn:
                conn.executemany("""
                    INSERT INTO query_log (query, timestamp, engine, result_count, response_time_ms)
                    VALUES (?, ?, ?, ?, ?)
                """, rows)
                conn.commit()
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc).lower():
                self.disabled = True
            # Query analytics must never turn a search into a 500.
            return

    async def log_query(self, query: str, engines: List[str], result_count: int, response_time_ms: float):
        """Log a search query in a worker thread so SQLite I/O never blocks the event loop."""
        if self.disabled or not engines:
            return
        timestamp = time.time()
        rows = [(query, timestamp, engine, result_count, response_time_ms) for engine in engines]
        try:
            # Analytics are best-effort: never hold a search request hostage to a slow disk/lock.
            await asyncio.wait_for(asyncio.to_thread(self._log_query_sync, rows), timeout=3.0)
        except Exception:
            return
    
    async def get_stats(self) -> Dict:
        """Get query statistics without blocking the event loop."""
        if self.disabled:
            return {
                'total_queries': 0,
                'queries_per_engine': {},
                'avg_results_per_engine': {},
            }
        return await asyncio.to_thread(self._get_stats_sync)

    def _get_stats_sync(self) -> Dict:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row

            # Total queries
            total = conn.execute("SELECT COUNT(DISTINCT query) FROM query_log").fetchone()[0]

            # Queries per engine
            engine_counts = {}
            for row in conn.execute("SELECT engine, COUNT(*) as count FROM query_log GROUP BY engine"):
                engine_counts[row['engine']] = row['count']

            # Average results per engine
            avg_results = {}
            for row in conn.execute("""
                SELECT engine, AVG(result_count) as avg_results
                FROM query_log
                GROUP BY engine
            """):
                avg_results[row['engine']] = round(row['avg_results'], 2)

            return {
                'total_queries': total,
                'queries_per_engine': engine_counts,
                'avg_results_per_engine': avg_results
            }

    def maintain(
        self,
        *,
        query_log_retention_days: int = QUERY_LOG_RETENTION_DAYS,
        vacuum_min_deleted_rows: int = SQLITE_VACUUM_MIN_DELETED_ROWS,
    ) -> Dict:
        """Prune old query logs, then optimize SQLite."""
        if self.disabled:
            return {
                "old_query_logs": 0,
                "deleted_rows": 0,
                "query_log_retention_days": query_log_retention_days,
                "vacuumed": False,
                "disabled": True,
            }

        retention_seconds = max(query_log_retention_days, 0) * 86400

        try:
            cutoff = time.time() - retention_seconds
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "DELETE FROM query_log WHERE timestamp < ?", (cutoff,)
                )
                old_query_logs = max(cursor.rowcount, 0)
                conn.commit()

                conn.execute("PRAGMA optimize")
                conn.commit()

                vacuumed = old_query_logs >= vacuum_min_deleted_rows > 0
                if vacuumed:
                    conn.execute("VACUUM")

                return {
                    "old_query_logs": old_query_logs,
                    "deleted_rows": old_query_logs,
                    "query_log_retention_days": query_log_retention_days,
                    "vacuumed": vacuumed,
                    "disabled": False,
                }
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc).lower():
                self.disabled = True
                return {
                    "old_query_logs": 0,
                    "deleted_rows": 0,
                    "query_log_retention_days": query_log_retention_days,
                    "vacuumed": False,
                    "disabled": True,
                }
            raise



    def _monitor_snapshot_sync(self, hours: int) -> dict:
        cutoff = time.time() - hours * 3600
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT timestamp, query, engine, result_count, response_time_ms FROM query_log WHERE timestamp >= ? ORDER BY timestamp DESC",
                (cutoff,),
            ).fetchall()

        # log_query writes one row per engine sharing the same timestamp/query batch:
        # group them back into logical query events to avoid multiplying counts.
        grouped: dict[float, dict] = {}
        for ts, q, eng, rc, ms in rows:
            ev = grouped.get(ts)
            if ev is None:
                ev = {"timestamp": ts, "query": q, "result_count": int(rc or 0), "response_time_ms": float(ms or 0.0), "engines": []}
                grouped[ts] = ev
            if eng and eng not in ev["engines"]:
                ev["engines"].append(eng)
        events = sorted(grouped.values(), key=lambda e: e["timestamp"], reverse=True)
        durations = sorted(ev["response_time_ms"] for ev in events)

        def pct(p: float) -> float:
            if not durations:
                return 0.0
            idx = min(len(durations) - 1, max(0, math.ceil(p / 100.0 * len(durations)) - 1))
            return round(durations[idx], 1)

        avg_ms = round(sum(durations) / len(durations), 1) if durations else 0.0
        slow_5s = sum(1 for d in durations if d >= 5000)
        slow_10s = sum(1 for d in durations if d >= 10000)
        zero_results = sum(1 for ev in events if ev["result_count"] == 0)

        # Hourly buckets for last 24 hours in local time.
        local_now = time.localtime()
        bucket_defs = []
        base = int(time.time())
        current_hour_start = base - (local_now.tm_sec + local_now.tm_min * 60)
        for h in range(hours - 1, -1, -1):
            start_ts = current_hour_start - h * 3600
            label = time.strftime("%H:00", time.localtime(start_ts))
            bucket_defs.append((start_ts, start_ts + 3600, label))
        buckets = []
        for b_start, b_end, label in bucket_defs:
            evs = [ev for ev in events if b_start <= ev["timestamp"] < b_end]
            b_durs = [ev["response_time_ms"] for ev in evs]
            buckets.append({
                "label": label,
                "count": len(evs),
                "avg_ms": round(sum(b_durs) / len(b_durs), 1) if b_durs else 0.0,
                "max_ms": round(max(b_durs), 1) if b_durs else 0.0,
            })

        def brief(ev: dict) -> dict:
            return {
                "timestamp": ev["timestamp"],
                "query": ev["query"][:120],
                "engines": ev["engines"][:8],
                "result_count": ev["result_count"],
                "response_time_ms": round(ev["response_time_ms"], 1),
            }

        slowest = sorted(events, key=lambda e: e["response_time_ms"], reverse=True)[:10]
        return {
            "window_hours": hours,
            "summary": {
                "total": len(events),
                "avg_ms": avg_ms,
                "p50_ms": pct(50),
                "p95_ms": pct(95),
                "max_ms": round(max(durations), 1) if durations else 0.0,
                "over_5s": slow_5s,
                "over_10s": slow_10s,
                "zero_results": zero_results,
            },
            "hourly": buckets,
            "recent": [brief(ev) for ev in events[:20]],
            "slowest": [brief(ev) for ev in slowest],
        }

    async def get_monitor_snapshot(self, hours: int = 24) -> dict:
        """Return aggregated query-log metrics offloaded to a worker thread."""
        if self.disabled:
            return {
                "window_hours": hours,
                "summary": {"total": 0, "avg_ms": 0, "p50_ms": 0, "p95_ms": 0, "max_ms": 0, "over_5s": 0, "over_10s": 0, "zero_results": 0},
                "hourly": [], "recent": [], "slowest": [], "disabled": True,
            }
        return await asyncio.to_thread(self._monitor_snapshot_sync, max(1, min(int(hours), 168)))


# Global instance
query_db = QueryDatabase()
