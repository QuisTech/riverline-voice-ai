"""Real PostgreSQL/PostGIS integration tests (runs automatically when DATABASE_URL is set)."""

from __future__ import annotations

import os
import pytest

from backend.store import RiverLineStore

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))


@pytest.mark.skipif(not IS_POSTGRES, reason="Requires PostgreSQL/PostGIS DATABASE_URL")
def test_postgis_spatial_queries_and_persistence() -> None:
    pg_store = RiverLineStore(database_url=DATABASE_URL)
    pg_store.initialize()

    health = pg_store.get_health_stats()
    assert health["storage_engine"] == "postgis"
    assert health["postgis_version"] is not None
    assert health["stations"] == 7
    assert health["wash_points"] == 36

    # Real PostGIS ST_DWithin(geography) spatial query
    nearby = pg_store.find_nearest_wash_points("Lokoja", radius_km=120.0, limit=5)
    assert nearby["spatial_engine"] == "PostGIS ST_DWithin(geography)"
    assert nearby["count"] >= 1
    assert all(p["distance_km"] <= 120.0 for p in nearby["water_points"])

    # Real SRID 4326 incident persistence
    inc = pg_store.create_incident(
        community_name="Wadata",
        state_name="Benue",
        issue_type="flooded_water_point",
        description="Riverbank borehole submerged after upstream discharge pulse",
        severity="high",
        caller_phone="+2348066942864",
        call_sid="CA_POSTGIS_CI_1",
    )
    assert inc["ticket_code"].startswith("RL-")

    listed = pg_store.list_incidents(state_filter="Benue", limit=10)
    assert any(row["ticket_code"] == inc["ticket_code"] for row in listed)

    pg_store.upsert_call_session(
        call_sid="CA_POSTGIS_CI_1",
        caller_phone="+2348066942864",
        channel="twilio_voice",
        status="ended",
        turns_count=3,
        interrupts_count=1,
        tools_used=["get_river_flood_status", "report_water_point_fault"],
    )
    health_after = pg_store.get_health_stats()
    assert health_after["call_sessions"] >= 1
