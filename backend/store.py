"""Dual-engine spatial store (PostgreSQL/PostGIS via psycopg3 or SQLite fallback) for RiverLine."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.hydrology import haversine_km, resolve_location

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "data"
SCHEMA_PATH = BASE_DIR / "sql" / "001_schema.sql"
STATIONS_PATH = DATA_DIR / "stations_registry.json"
OSM_WASH_PATH = DATA_DIR / "osm_wash_seed.json"
BASINS_PATH = DATA_DIR / "nigeria_states_rbda.geojson"


def _mask_phone(phone: Optional[str]) -> str:
    if not phone:
        return "web-caller"
    s = phone.strip()
    if len(s) <= 6:
        return s
    return s[:4] + "****" + s[-3:]


class RiverLineStore:
    def __init__(self, database_url: Optional[str] = None) -> None:
        self.database_url = (database_url if database_url is not None else os.environ.get("DATABASE_URL", "")).strip()
        self.is_postgis = self.database_url.startswith(("postgres://", "postgresql://"))
        self.engine = "postgis" if self.is_postgis else "sqlite"
        self.postgis_version: Optional[str] = None
        self._sqlite_path = os.environ.get(
            "SQLITE_DB_PATH",
            os.path.join(tempfile.gettempdir(), "riverline_voice_ai.db"),
        )
        self._initialized = False

    def _pg_connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=10)

    def _sqlite_connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._sqlite_path)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        if self._initialized:
            return
        stations = json.loads(STATIONS_PATH.read_text(encoding="utf-8"))
        wash_points = json.loads(OSM_WASH_PATH.read_text(encoding="utf-8")).get("points", [])

        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
                cur.execute("SELECT PostGIS_Version() AS v")
                row = cur.fetchone()
                self.postgis_version = row["v"] if row else None

                for st in stations:
                    cur.execute(
                        """
                        INSERT INTO gauging_stations (
                            station_code, basin_code, authority, name, river_name, state_name, elevation_m, geom
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                        ON CONFLICT (station_code) DO NOTHING
                        """,
                        (
                            st["station_code"], st["basin_code"], st.get("authority"), st["name"],
                            st["river_name"], st["state_name"], st.get("elevation_m"), st["lon"], st["lat"],
                        ),
                    )
                for wp in wash_points:
                    cur.execute(
                        """
                        INSERT INTO wash_water_points (
                            point_code, osm_node_id, osm_url, basin_code, community_name,
                            state_name, source_type, status, operator, geom
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                        ON CONFLICT (point_code) DO NOTHING
                        """,
                        (
                            wp["point_code"], wp["osm_node_id"], wp["osm_url"], wp["basin_code"],
                            wp["community_name"], wp["state_name"], wp["source_type"], wp["status"],
                            wp.get("operator", "OpenStreetMap Survey"), wp["lon"], wp["lat"],
                        ),
                    )
                conn.commit()
        else:
            with self._sqlite_connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS gauging_stations (
                        station_code TEXT PRIMARY KEY,
                        basin_code TEXT NOT NULL,
                        authority TEXT,
                        name TEXT NOT NULL,
                        river_name TEXT NOT NULL,
                        state_name TEXT NOT NULL,
                        elevation_m REAL,
                        lat REAL NOT NULL,
                        lon REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS wash_water_points (
                        point_code TEXT PRIMARY KEY,
                        osm_node_id INTEGER UNIQUE,
                        osm_url TEXT,
                        basin_code TEXT NOT NULL,
                        community_name TEXT NOT NULL,
                        state_name TEXT NOT NULL,
                        source_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        operator TEXT,
                        lat REAL NOT NULL,
                        lon REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS water_incidents (
                        ticket_code TEXT PRIMARY KEY,
                        community_name TEXT NOT NULL,
                        state_name TEXT NOT NULL,
                        issue_type TEXT NOT NULL,
                        severity TEXT NOT NULL DEFAULT 'medium',
                        description TEXT NOT NULL,
                        caller_phone TEXT,
                        call_sid TEXT,
                        status TEXT NOT NULL DEFAULT 'open',
                        lat REAL NOT NULL,
                        lon REAL NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS call_sessions (
                        call_sid TEXT PRIMARY KEY,
                        caller_phone TEXT,
                        channel TEXT NOT NULL DEFAULT 'twilio_voice',
                        status TEXT NOT NULL DEFAULT 'active',
                        turns_count INTEGER NOT NULL DEFAULT 0,
                        interrupts_count INTEGER NOT NULL DEFAULT 0,
                        tools_used TEXT NOT NULL DEFAULT '[]',
                        started_at TEXT NOT NULL,
                        ended_at TEXT
                    );
                    """
                )
                for st in stations:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO gauging_stations
                        (station_code, basin_code, authority, name, river_name, state_name, elevation_m, lat, lon)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            st["station_code"], st["basin_code"], st.get("authority"), st["name"],
                            st["river_name"], st["state_name"], st.get("elevation_m"), st["lat"], st["lon"],
                        ),
                    )
                for wp in wash_points:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO wash_water_points
                        (point_code, osm_node_id, osm_url, basin_code, community_name, state_name, source_type, status, operator, lat, lon)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            wp["point_code"], wp["osm_node_id"], wp["osm_url"], wp["basin_code"],
                            wp["community_name"], wp["state_name"], wp["source_type"], wp["status"],
                            wp.get("operator", "OpenStreetMap Survey"), wp["lat"], wp["lon"],
                        ),
                    )
                conn.commit()
        self._initialized = True

    def get_basins_geojson(self) -> Dict[str, Any]:
        return json.loads(BASINS_PATH.read_text(encoding="utf-8"))

    def get_stations(self) -> List[Dict[str, Any]]:
        self.initialize()
        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT station_code, basin_code, authority, name, river_name, state_name,
                           elevation_m::FLOAT AS elevation_m, ST_Y(geom) AS lat, ST_X(geom) AS lon
                    FROM gauging_stations ORDER BY station_code
                    """
                )
                return [dict(r) for r in cur.fetchall()]
        with self._sqlite_connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM gauging_stations ORDER BY station_code").fetchall()]

    def find_nearest_wash_points(
        self,
        location_query: str,
        radius_km: float = 80.0,
        limit: int = 5,
        functional_only: bool = False,
    ) -> Dict[str, Any]:
        self.initialize()
        resolved = resolve_location(location_query)
        lat = resolved["lat"] if resolved else 9.0579
        lon = resolved["lon"] if resolved else 7.4951
        state_hint = resolved["state_name"] if resolved else location_query

        points: List[Dict[str, Any]] = []
        if self.is_postgis:
            status_clause = "AND status = 'functional'" if functional_only else ""
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT point_code, osm_node_id, osm_url, basin_code, community_name,
                           state_name, source_type, status, operator,
                           ST_Y(geom) AS lat, ST_X(geom) AS lon,
                           ROUND((ST_Distance(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) / 1000.0)::NUMERIC, 2)::FLOAT AS distance_km
                    FROM wash_water_points
                    WHERE ST_DWithin(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
                    {status_clause}
                    ORDER BY distance_km ASC
                    LIMIT %s
                    """,
                    (lon, lat, lon, lat, radius_km * 1000.0, limit),
                )
                points = [dict(r) for r in cur.fetchall()]
        else:
            with self._sqlite_connect() as conn:
                q = "SELECT * FROM wash_water_points" + (" WHERE status = 'functional'" if functional_only else "")
                rows = [dict(r) for r in conn.execute(q).fetchall()]
            for r in rows:
                d = round(haversine_km(lat, lon, r["lat"], r["lon"]), 2)
                if d <= radius_km:
                    r["distance_km"] = d
                    points.append(r)
            points.sort(key=lambda x: x["distance_km"])
            points = points[:limit]

        return {
            "query": location_query,
            "resolved_state": state_hint,
            "search_center": {"lat": lat, "lon": lon},
            "radius_km": radius_km,
            "spatial_engine": "PostGIS ST_DWithin(geography)" if self.is_postgis else "SQLite WGS84 Haversine",
            "count": len(points),
            "water_points": points,
        }

    def list_all_wash_points(self) -> List[Dict[str, Any]]:
        self.initialize()
        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT point_code, osm_node_id, osm_url, basin_code, community_name, state_name, source_type, status, operator, ST_Y(geom) AS lat, ST_X(geom) AS lon FROM wash_water_points ORDER BY point_code"
                )
                return [dict(r) for r in cur.fetchall()]
        with self._sqlite_connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM wash_water_points ORDER BY point_code").fetchall()]

    def create_incident(
        self,
        community_name: str,
        state_name: str,
        issue_type: str,
        description: str,
        severity: str = "medium",
        caller_phone: Optional[str] = None,
        call_sid: Optional[str] = None,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
    ) -> Dict[str, Any]:
        self.initialize()
        resolved = resolve_location(f"{community_name} {state_name}")
        if lat is None or lon is None:
            if resolved:
                lat, lon = resolved["lat"], resolved["lon"]
                if not state_name:
                    state_name = resolved["state_name"]
            else:
                lat, lon = 9.0579, 7.4951

        ticket_code = f"RL-{secrets.token_hex(3).upper()}"
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        masked_phone = _mask_phone(caller_phone)
        sev = severity.lower() if severity.lower() in ("low", "medium", "high", "critical") else "medium"

        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO water_incidents (
                        ticket_code, community_name, state_name, issue_type, severity,
                        description, caller_phone, call_sid, status, geom
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                    """,
                    (
                        ticket_code, community_name, state_name or "Nigeria", issue_type, sev,
                        description, masked_phone, call_sid, lon, lat,
                    ),
                )
                conn.commit()
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    """
                    INSERT INTO water_incidents (
                        ticket_code, community_name, state_name, issue_type, severity,
                        description, caller_phone, call_sid, status, lat, lon, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                    """,
                    (
                        ticket_code, community_name, state_name or "Nigeria", issue_type, sev,
                        description, masked_phone, call_sid, lat, lon, created_at,
                    ),
                )
                conn.commit()

        return {
            "ticket_code": ticket_code,
            "community_name": community_name,
            "state_name": state_name or "Nigeria",
            "issue_type": issue_type,
            "severity": sev,
            "description": description,
            "caller_phone": masked_phone,
            "call_sid": call_sid,
            "status": "open",
            "lat": lat,
            "lon": lon,
            "created_at": created_at,
        }

    def list_incidents(self, state_filter: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        self.initialize()
        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                if state_filter:
                    cur.execute(
                        """
                        SELECT ticket_code, community_name, state_name, issue_type, severity,
                               description, caller_phone, call_sid, status,
                               ST_Y(geom) AS lat, ST_X(geom) AS lon,
                               to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS created_at
                        FROM water_incidents
                        WHERE LOWER(state_name) LIKE %s OR LOWER(community_name) LIKE %s
                        ORDER BY created_at DESC LIMIT %s
                        """,
                        (f"%{state_filter.lower()}%", f"%{state_filter.lower()}%", limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT ticket_code, community_name, state_name, issue_type, severity,
                               description, caller_phone, call_sid, status,
                               ST_Y(geom) AS lat, ST_X(geom) AS lon,
                               to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS created_at
                        FROM water_incidents
                        ORDER BY created_at DESC LIMIT %s
                        """,
                        (limit,),
                    )
                return [dict(r) for r in cur.fetchall()]

        with self._sqlite_connect() as conn:
            if state_filter:
                like = f"%{state_filter.lower()}%"
                rows = conn.execute(
                    """
                    SELECT * FROM water_incidents
                    WHERE LOWER(state_name) LIKE ? OR LOWER(community_name) LIKE ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (like, like, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM water_incidents ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def upsert_call_session(
        self,
        call_sid: str,
        caller_phone: Optional[str],
        channel: str,
        status: str,
        turns_count: int,
        interrupts_count: int,
        tools_used: List[str],
    ) -> None:
        self.initialize()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ended = now_iso if status == "ended" else None
        masked = _mask_phone(caller_phone)
        tools_json = json.dumps(tools_used)

        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO call_sessions (call_sid, caller_phone, channel, status, turns_count, interrupts_count, tools_used, ended_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::timestamptz)
                    ON CONFLICT (call_sid) DO UPDATE SET
                        status = EXCLUDED.status,
                        turns_count = EXCLUDED.turns_count,
                        interrupts_count = EXCLUDED.interrupts_count,
                        tools_used = EXCLUDED.tools_used,
                        ended_at = COALESCE(EXCLUDED.ended_at, call_sessions.ended_at)
                    """,
                    (call_sid, masked, channel, status, turns_count, interrupts_count, tools_json, ended),
                )
                conn.commit()
        else:
            with self._sqlite_connect() as conn:
                conn.execute(
                    """
                    INSERT INTO call_sessions (call_sid, caller_phone, channel, status, turns_count, interrupts_count, tools_used, started_at, ended_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(call_sid) DO UPDATE SET
                        status = excluded.status,
                        turns_count = excluded.turns_count,
                        interrupts_count = excluded.interrupts_count,
                        tools_used = excluded.tools_used,
                        ended_at = COALESCE(excluded.ended_at, call_sessions.ended_at)
                    """,
                    (call_sid, masked, channel, status, turns_count, interrupts_count, tools_json, now_iso, ended),
                )
                conn.commit()

    def get_health_stats(self) -> Dict[str, Any]:
        self.initialize()
        if self.is_postgis:
            with self._pg_connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM gauging_stations")
                st_n = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM wash_water_points")
                wp_n = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM water_incidents")
                inc_n = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM call_sessions")
                call_n = cur.fetchone()["c"]
            return {
                "storage_engine": "postgis",
                "postgis_version": self.postgis_version,
                "stations": st_n,
                "wash_points": wp_n,
                "incidents_logged": inc_n,
                "call_sessions": call_n,
            }

        with self._sqlite_connect() as conn:
            st_n = conn.execute("SELECT COUNT(*) FROM gauging_stations").fetchone()[0]
            wp_n = conn.execute("SELECT COUNT(*) FROM wash_water_points").fetchone()[0]
            inc_n = conn.execute("SELECT COUNT(*) FROM water_incidents").fetchone()[0]
            call_n = conn.execute("SELECT COUNT(*) FROM call_sessions").fetchone()[0]
        return {
            "storage_engine": "sqlite",
            "postgis_version": None,
            "stations": st_n,
            "wash_points": wp_n,
            "incidents_logged": inc_n,
            "call_sessions": call_n,
        }


store = RiverLineStore()
