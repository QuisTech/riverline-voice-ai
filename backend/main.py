"""RiverLine FastAPI server: Twilio ConversationRelay WebSocket, live dashboard feed, and spatial API."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set
from xml.sax.saxutils import escape as xml_escape

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

from backend.agent import RiverLineAgent, chunk_for_streaming, get_llm_config
from backend.hydrology import fetch_live_stations
from backend.store import RiverLineStore
from backend.twilio_client import (
    get_public_phone_number,
    place_outbound_call,
    twilio_configured,
    validate_twilio_signature,
)

BASE_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = BASE_DIR / "public"

WELCOME_GREETING = (
    "Hello, you have reached RiverLine, the Nigeria river flood and community water hotline. "
    "You can ask for river levels in places like Lokoja, Makurdi, Onitsha, or Sokoto, "
    "find nearby water points, or report a broken borehole. How can I help you today?"
)

DTMF_PROMPTS: Dict[str, str] = {
    "1": "Give me a quick flood alert check across all seven Nigerian river stations.",
    "2": "Find the nearest verified community water points around Lokoja.",
    "3": "Explain briefly how I can report a broken borehole or flooded water point.",
    "0": "What can you help me with on this hotline?",
}


class DashboardHub:
    """Manages connected dashboard WebSocket clients and replays recent call events."""

    def __init__(self, history_limit: int = 50) -> None:
        self.clients: Set[WebSocket] = set()
        self.recent_events: Deque[Dict[str, Any]] = deque(maxlen=history_limit)
        self.active_calls: Dict[str, Dict[str, Any]] = {}

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)
        await ws.send_json(
            {
                "event": "snapshot",
                "active_calls": list(self.active_calls.values()),
                "recent_events": list(self.recent_events),
            }
        )

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        event_obj = {
            **payload,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self.recent_events.append(event_obj)
        dead: List[WebSocket] = []
        for client in list(self.clients):
            try:
                await client.send_json(event_obj)
            except Exception:
                dead.append(client)
        for client in dead:
            self.clients.discard(client)


class IncidentCreateRequest(BaseModel):
    community_name: str = Field(..., min_length=2, max_length=160)
    state_name: str = Field("", max_length=80)
    issue_type: str = Field("broken_borehole", max_length=64)
    severity: str = Field("medium", max_length=24)
    description: str = Field(..., min_length=4, max_length=600)
    caller_phone: Optional[str] = None


class OutboundCallRequest(BaseModel):
    to_number: str = Field(..., min_length=8, max_length=24)


def _resolve_public_host(request: Request) -> str:
    env_host = os.environ.get("PUBLIC_HOST", "").strip()
    if env_host and env_host not in ("localhost:8000", "127.0.0.1:8000"):
        return env_host.replace("https://", "").replace("http://", "").rstrip("/")
    fwd = request.headers.get("x-forwarded-host", "").strip()
    if fwd:
        return fwd.split(",")[0].strip()
    return (request.headers.get("host") or "localhost:8000").strip()


def _ws_scheme_for_host(host: str) -> str:
    lower = host.lower()
    if lower.startswith(("localhost", "127.0.0.1")):
        return "ws"
    return "wss"


def create_app(store_override: Optional[RiverLineStore] = None) -> FastAPI:
    app_store = store_override or RiverLineStore()
    app_store.initialize()
    agent = RiverLineAgent(app_store)
    hub = DashboardHub()

    app = FastAPI(
        title="RiverLine Voice AI",
        version="1.0.0",
        description="Real-time Twilio ConversationRelay voice agent for Nigerian river flood forecasts and community WASH incident dispatch.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.store = app_store
    app.state.agent = agent
    app.state.hub = hub

    @app.get("/api/health")
    def api_health() -> Dict[str, Any]:
        stats = app_store.get_health_stats()
        provider, model = get_llm_config()
        return {
            "status": "ok",
            "service": "riverline-voice-ai",
            "llm_provider": provider,
            "llm_model": model,
            "last_turn_engine": agent.last_turn_engine,
            "last_llm_error": agent.last_llm_error,
            "twilio_configured": twilio_configured(),
            "twilio_phone_number": get_public_phone_number(),
            "active_calls": len(hub.active_calls),
            **stats,
        }

    @app.get("/api/basins")
    def api_basins() -> Dict[str, Any]:
        return app_store.get_basins_geojson()

    @app.get("/api/stations")
    async def api_stations(
        include_live: bool = Query(True),
        refresh: bool = Query(False),
    ) -> Dict[str, Any]:
        stations = app_store.get_stations()
        live_error: Optional[str] = None
        if include_live:
            try:
                live_map = await asyncio.to_thread(fetch_live_stations, stations, 90, 10, refresh)
                for st in stations:
                    st["live"] = live_map.get(st["station_code"])
            except Exception as exc:
                live_error = str(exc)
        return {
            "count": len(stations),
            "live_error": live_error,
            "stations": stations,
        }

    @app.get("/api/wash-points")
    def api_wash_points(
        location: Optional[str] = Query(None),
        radius_km: float = Query(80.0, ge=5.0, le=300.0),
    ) -> Dict[str, Any]:
        if location:
            return app_store.find_nearest_wash_points(location, radius_km=radius_km, limit=10)
        pts = app_store.list_all_wash_points()
        return {"count": len(pts), "water_points": pts}

    @app.get("/api/incidents")
    def api_list_incidents(state: Optional[str] = Query(None)) -> Dict[str, Any]:
        items = app_store.list_incidents(state_filter=state, limit=40)
        return {"count": len(items), "incidents": items}

    @app.post("/api/incidents")
    async def api_create_incident(body: IncidentCreateRequest) -> Dict[str, Any]:
        inc = app_store.create_incident(
            community_name=body.community_name,
            state_name=body.state_name,
            issue_type=body.issue_type,
            description=body.description,
            severity=body.severity,
            caller_phone=body.caller_phone,
        )
        await hub.broadcast({"event": "incident_created", "incident": inc})
        return {"logged": True, "incident": inc}

    @app.post("/api/calls/outbound")
    async def api_outbound_call(body: OutboundCallRequest, request: Request) -> Dict[str, Any]:
        host = _resolve_public_host(request)
        scheme = "http" if host.startswith(("localhost", "127.0.0.1")) else "https"
        twiml_url = f"{scheme}://{host}/twiml"
        try:
            call_info = await asyncio.to_thread(place_outbound_call, body.to_number, twiml_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Twilio call error: {exc}") from exc

        await hub.broadcast(
            {
                "event": "outbound_triggered",
                "call_sid": call_info["call_sid"],
                "status": call_info["status"],
            }
        )
        return call_info

    @app.api_route("/twiml", methods=["GET", "POST"])
    async def twiml_webhook(request: Request) -> Response:
        params: Dict[str, Any] = {}
        if request.method == "POST":
            try:
                form = await request.form()
                params = dict(form)
            except Exception:
                params = {}

        sig = request.headers.get("x-twilio-signature", "")
        if not validate_twilio_signature(str(request.url), params, sig):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")

        host = _resolve_public_host(request)
        ws_scheme = _ws_scheme_for_host(host)
        ws_url = f"{ws_scheme}://{host}/ws/voice"
        greeting = xml_escape(WELCOME_GREETING, {'"': "&quot;"})
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            "  <Connect>\n"
            f'    <ConversationRelay url="{xml_escape(ws_url)}" '
            f'welcomeGreeting="{greeting}" '
            'interruptible="any" '
            'dtmfDetection="true" />\n'
            "  </Connect>\n"
            "</Response>\n"
        )
        return Response(content=twiml, media_type="application/xml")

    @app.websocket("/ws/dashboard")
    async def ws_dashboard(websocket: WebSocket) -> None:
        await hub.connect(websocket)
        try:
            while True:
                # Keep connection alive; ignore client pings
                await websocket.receive_text()
        except WebSocketDisconnect:
            hub.disconnect(websocket)
        except Exception:
            hub.disconnect(websocket)

    @app.websocket("/ws/voice")
    async def ws_voice(websocket: WebSocket) -> None:
        """Twilio ConversationRelay WebSocket handler (also used directly by the browser voice tester)."""
        await websocket.accept()
        call_sid = f"SIM-{secrets.token_hex(4).upper()}"
        caller_phone: Optional[str] = None
        channel = "twilio_voice"
        history: List[Dict[str, str]] = []
        turns_count = 0
        interrupts_count = 0
        tools_used: List[str] = []
        active_task: Optional[asyncio.Task[Any]] = None

        async def _on_tool_event(ev: Dict[str, Any]) -> None:
            await hub.broadcast(ev)

        async def _handle_turn(user_text: str) -> None:
            nonlocal turns_count
            turns_count += 1
            await hub.broadcast(
                {
                    "event": "caller_spoke",
                    "call_sid": call_sid,
                    "channel": channel,
                    "text": user_text,
                }
            )
            try:
                reply_text, turn_tools = await agent.run_turn(
                    user_text=user_text,
                    history=history,
                    caller_phone=caller_phone,
                    call_sid=call_sid,
                    on_tool_event=_on_tool_event,
                )
            except asyncio.CancelledError:
                return
            except Exception:
                reply_text = "Sorry, I hit a short delay checking the live data. Please repeat your town or question."
                turn_tools = []

            for t in turn_tools:
                if t not in tools_used:
                    tools_used.append(t)

            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": reply_text})

            chunks = chunk_for_streaming(reply_text)
            try:
                for chunk in chunks:
                    await websocket.send_json(
                        {
                            "type": "text",
                            "token": chunk,
                            "last": False,
                            "interruptible": True,
                        }
                    )
                    await asyncio.sleep(0.01)
                await websocket.send_json(
                    {
                        "type": "text",
                        "token": "",
                        "last": True,
                        "interruptible": True,
                    }
                )
            except asyncio.CancelledError:
                return
            except Exception:
                return

            app_store.upsert_call_session(
                call_sid=call_sid,
                caller_phone=caller_phone,
                channel=channel,
                status="active",
                turns_count=turns_count,
                interrupts_count=interrupts_count,
                tools_used=tools_used,
            )
            await hub.broadcast(
                {
                    "event": "agent_reply",
                    "call_sid": call_sid,
                    "channel": channel,
                    "text": reply_text,
                    "tools": turn_tools,
                }
            )

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                msg_type = str(msg.get("type") or "").lower()

                if msg_type == "setup":
                    call_sid = str(msg.get("callSid") or msg.get("sessionId") or call_sid)
                    caller_phone = msg.get("from")
                    custom = msg.get("customParameters") or {}
                    if custom.get("channel") == "browser_sim":
                        channel = "browser_sim"
                    hub.active_calls[call_sid] = {
                        "call_sid": call_sid,
                        "channel": channel,
                        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    app_store.upsert_call_session(
                        call_sid=call_sid,
                        caller_phone=caller_phone,
                        channel=channel,
                        status="active",
                        turns_count=0,
                        interrupts_count=0,
                        tools_used=[],
                    )
                    await hub.broadcast(
                        {
                            "event": "call_started",
                            "call_sid": call_sid,
                            "channel": channel,
                        }
                    )

                elif msg_type in ("prompt", "text"):
                    # ConversationRelay sends {"type": "prompt", "voicePrompt": "..."} or {"type": "text", "transcript": "...", "last": true}
                    if msg_type == "text" and msg.get("last") is False:
                        continue
                    prompt_text = str(
                        msg.get("voicePrompt") or msg.get("transcript") or msg.get("text") or ""
                    ).strip()
                    if not prompt_text:
                        continue
                    if active_task and not active_task.done():
                        active_task.cancel()
                    active_task = asyncio.create_task(_handle_turn(prompt_text))

                elif msg_type == "interrupt":
                    interrupts_count += 1
                    if active_task and not active_task.done():
                        active_task.cancel()
                    heard = str(msg.get("utteranceUntilInterrupt") or "").strip()
                    if heard and history and history[-1]["role"] == "assistant":
                        history[-1]["content"] = heard
                    app_store.upsert_call_session(
                        call_sid=call_sid,
                        caller_phone=caller_phone,
                        channel=channel,
                        status="active",
                        turns_count=turns_count,
                        interrupts_count=interrupts_count,
                        tools_used=tools_used,
                    )
                    await hub.broadcast(
                        {
                            "event": "interrupt",
                            "call_sid": call_sid,
                            "channel": channel,
                            "utterance_until_interrupt": heard,
                        }
                    )

                elif msg_type == "dtmf":
                    digit = str(msg.get("digit") or "").strip()
                    await hub.broadcast(
                        {
                            "event": "dtmf",
                            "call_sid": call_sid,
                            "channel": channel,
                            "digit": digit,
                        }
                    )
                    mapped_prompt = DTMF_PROMPTS.get(digit)
                    if mapped_prompt:
                        if active_task and not active_task.done():
                            active_task.cancel()
                        active_task = asyncio.create_task(_handle_turn(mapped_prompt))

                elif msg_type == "error":
                    await hub.broadcast(
                        {
                            "event": "voice_error",
                            "call_sid": call_sid,
                            "detail": str(msg.get("description") or "Twilio ConversationRelay error"),
                        }
                    )

        except WebSocketDisconnect:
            pass
        finally:
            if active_task and not active_task.done():
                active_task.cancel()
            hub.active_calls.pop(call_sid, None)
            app_store.upsert_call_session(
                call_sid=call_sid,
                caller_phone=caller_phone,
                channel=channel,
                status="ended",
                turns_count=turns_count,
                interrupts_count=interrupts_count,
                tools_used=tools_used,
            )
            await hub.broadcast(
                {
                    "event": "call_ended",
                    "call_sid": call_sid,
                    "channel": channel,
                    "turns": turns_count,
                    "interrupts": interrupts_count,
                }
            )

    if PUBLIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(PUBLIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(str(PUBLIC_DIR / "index.html"))

    return app


app = create_app()
