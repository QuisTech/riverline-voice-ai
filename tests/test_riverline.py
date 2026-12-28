"""Unit and WebSocket tests for RiverLine ConversationRelay server, tools, and spatial store."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from backend.agent import chunk_for_streaming, sanitize_for_speech
from backend.hydrology import classify_flow_status, resolve_location
from backend.main import create_app
from backend.store import RiverLineStore


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_file = tmp_path / "test_riverline.db"
    monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWILIO_PHONE_NUMBER", raising=False)

    # Mock live GloFAS HTTP call inside agent tests so offline CI stays fast and deterministic
    sample_live: Dict[str, Dict[str, Any]] = {
        "LOK-CON-02": {
            "source": "Copernicus/ECMWF GloFAS v4 + Open-Meteo",
            "alert_level": "NORMAL",
            "latest_discharge_m3s": 1420.5,
            "forecast_peak_m3s": 1510.2,
            "forecast_peak_date": "2027-01-04",
            "seasonal_p75_m3s": 3100.0,
            "observed_rainfall_14d_mm": 12.4,
            "forecast_rainfall_7d_mm": 4.2,
        }
    }

    def _fake_fetch(stations, past_days=90, forecast_days=10, force_refresh=False):
        out = {}
        for st in stations:
            out[st["station_code"]] = sample_live.get(
                st["station_code"],
                {
                    "source": "Copernicus/ECMWF GloFAS v4 + Open-Meteo",
                    "alert_level": "NORMAL",
                    "latest_discharge_m3s": 250.0,
                    "forecast_peak_m3s": 280.0,
                    "forecast_peak_date": "2027-01-04",
                    "seasonal_p75_m3s": 600.0,
                    "observed_rainfall_14d_mm": 5.0,
                    "forecast_rainfall_7d_mm": 2.0,
                },
            )
        return out

    monkeypatch.setattr("backend.agent.fetch_live_stations", _fake_fetch)
    monkeypatch.setattr("backend.main.fetch_live_stations", _fake_fetch)

    test_store = RiverLineStore(database_url="")
    app = create_app(store_override=test_store)
    return TestClient(app)


def test_location_resolution_and_flow_classification() -> None:
    loc = resolve_location("How is flooding in Lokoja today?")
    assert loc is not None
    assert loc["station_code"] == "LOK-CON-02"
    assert loc["state_name"] == "Kogi"

    assert classify_flow_status(1.2, 1.4, 50.0, 80.0) == "NORMAL"
    assert classify_flow_status(500.0, 520.0, 480.0, 900.0) == "WATCH"
    assert classify_flow_status(600.0, 620.0, 480.0, 900.0) == "WARNING"
    assert classify_flow_status(850.0, 910.0, 480.0, 900.0) == "CRITICAL"


def test_speech_sanitizer_and_chunking() -> None:
    raw = "**Lokoja** flow is 1420 m3/s and rain is 12 mm across 5 km. See https://example.com"
    clean = sanitize_for_speech(raw)
    assert "**" not in clean
    assert "https://" not in clean
    assert "cubic meters per second" in clean
    assert "12 millimeters" in clean
    assert "5 kilometers" in clean

    chunks = chunk_for_streaming("First sentence here. Second sentence here!")
    assert len(chunks) == 2
    assert chunks[0].strip() == "First sentence here."


def test_health_and_twiml_webhook(client: TestClient) -> None:
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["stations"] == 7
    assert body["wash_points"] == 36

    twiml = client.post("/twiml", headers={"host": "riverline.example.run.app"})
    assert twiml.status_code == 200
    assert "application/xml" in twiml.headers["content-type"]
    assert "<ConversationRelay" in twiml.text
    assert 'url="wss://riverline.example.run.app/ws/voice"' in twiml.text
    assert 'interruptible="any"' in twiml.text
    assert 'dtmfDetection="true"' in twiml.text


def test_rest_spatial_and_incident_endpoints(client: TestClient) -> None:
    basins = client.get("/api/basins")
    assert basins.status_code == 200
    assert len(basins.json()["features"]) == 37

    stations = client.get("/api/stations?include_live=true")
    assert stations.status_code == 200
    assert stations.json()["count"] == 7
    assert stations.json()["stations"][0]["live"]["alert_level"] == "NORMAL"

    wash = client.get("/api/wash-points?location=Sokoto&radius_km=120")
    assert wash.status_code == 200
    assert wash.json()["count"] >= 1

    created = client.post(
        "/api/incidents",
        json={
            "community_name": "Ganaja",
            "state_name": "Kogi",
            "issue_type": "broken_borehole",
            "severity": "high",
            "description": "Community handpump broken near primary school",
        },
    )
    assert created.status_code == 200
    ticket = created.json()["incident"]["ticket_code"]
    assert ticket.startswith("RL-")

    listed = client.get("/api/incidents?state=Kogi")
    assert listed.status_code == 200
    assert any(i["ticket_code"] == ticket for i in listed.json()["incidents"])


def test_conversation_relay_websocket_flow(client: TestClient) -> None:
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_json(
            {
                "type": "setup",
                "sessionId": "VX123",
                "callSid": "CA_TEST_001",
                "from": "+2348066942864",
                "to": "+14155550100",
            }
        )

        # Turn 1: live flood check
        ws.send_json({"type": "prompt", "voicePrompt": "What is the river level in Lokoja?"})
        tokens = []
        while True:
            frame = ws.receive_json()
            assert frame["type"] == "text"
            tokens.append(frame["token"])
            if frame["last"]:
                break
        reply1 = "".join(tokens)
        assert "Lokoja" in reply1
        assert "1420.5 cubic meters per second" in reply1

        # Barge-in interrupt frame
        ws.send_json(
            {
                "type": "interrupt",
                "utteranceUntilInterrupt": "At Niger-Benue Confluence at Lokoja",
                "durationMs": 900,
            }
        )

        # Turn 2: report broken borehole via voice
        ws.send_json(
            {
                "type": "prompt",
                "voicePrompt": "I want to report a broken borehole in Wadata, Makurdi, Benue State.",
            }
        )
        tokens2 = []
        while True:
            frame = ws.receive_json()
            tokens2.append(frame["token"])
            if frame["last"]:
                break
        reply2 = "".join(tokens2)
        assert "RL-" in reply2

        # Turn 3: DTMF shortcut key 2
        ws.send_json({"type": "dtmf", "digit": "2"})
        tokens3 = []
        while True:
            frame = ws.receive_json()
            tokens3.append(frame["token"])
            if frame["last"]:
                break
        reply3 = "".join(tokens3)
        assert "water points" in reply3.lower() or "kilometers" in reply3.lower()

    # Verify voice-reported fault persisted to DB
    incidents = client.get("/api/incidents?state=Benue").json()["incidents"]
    assert len(incidents) >= 1
    assert incidents[0]["call_sid"] == "CA_TEST_001"
