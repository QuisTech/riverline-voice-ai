"""Voice-first LLM tool-calling agent for RiverLine (Gemini, OpenAI, Groq, and local tool router)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from backend.hydrology import fetch_live_stations, resolve_location
from backend.store import RiverLineStore
from backend.twilio_client import send_sms_alert

ToolEventCallback = Callable[[Dict[str, Any]], Awaitable[None]]

SYSTEM_PROMPT = """You are RiverLine, a natural, real-time voice AI assistant on a phone hotline for river flood alerts and community water infrastructure in Nigeria.

Talk like a smart, warm human voice assistant (similar to a natural live phone conversation):
1. Carry multi-turn conversations naturally. Remember earlier towns, rivers, and details the caller mentioned in this call, follow pronouns like "there" or "that river", and adapt immediately if they interrupt you or change topic.
2. Keep replies crisp and natural for spoken audio: usually 2 to 4 plain sentences unless the caller asks for a deeper breakdown. Never read markdown, bullet lists, asterisks, emojis, hashtags, brackets, or web URLs aloud.
3. Say units naturally for speech: "cubic meters per second" instead of m3/s, "millimeters" instead of mm, and "kilometers" instead of km. You can also explain what a flow level means in plain everyday terms when helpful.
4. Always call a tool before stating live river levels, flood forecasts, nearby water points, or filing an incident report. Never invent live numbers or ticket codes.
5. If a caller wants to report a faulty borehole or flooded water point but has not given the community and state yet, ask one short follow-up question to get the location before calling report_water_point_fault. Once logged, read the ticket code clearly back to them.
6. You can also answer practical follow-up questions about flood preparedness, safe drinking water treatment during floods, or how the satellite data works.
7. Match the caller's language naturally: if they speak Nigerian Pidgin, reply smoothly in natural Nigerian Pidgin or warm mixed English while keeping numbers and ticket codes crystal clear.
8. If the caller asks for an SMS summary, call send_sms_summary with a short, useful message.
"""

TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "get_river_flood_status",
        "description": (
            "Fetch live Copernicus GloFAS v4 river discharge, 10-day flood forecast, and Open-Meteo rainfall "
            "for a Nigerian town, state, or river (such as Lokoja, Makurdi, Onitsha, Jebba, Yola, Sokoto, Abeokuta, "
            "or 'all' for a nationwide overview)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "City, state, river name, or 'all' for all seven Nigerian river gauges.",
                }
            },
            "required": ["location"],
        },
    },
    {
        "name": "find_nearest_wash_points",
        "description": (
            "Search verified OpenStreetMap Nigeria community water points (boreholes, water towers, wells, water works) "
            "near a spoken town or state."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "Town, community, or state name in Nigeria (e.g. Lokoja, Abuja, Makurdi, Sokoto, Abeokuta).",
                },
                "radius_km": {
                    "type": "number",
                    "description": "Search radius in kilometers (default 80).",
                },
                "functional_only": {
                    "type": "boolean",
                    "description": "If true, return only functional water points.",
                },
            },
            "required": ["location"],
        },
    },
    {
        "name": "report_water_point_fault",
        "description": (
            "Log a new community water fault or flood-impacted water point into the spatial database and dispatch map. "
            "Returns a persisted ticket code like RL-4A9C12."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "community_name": {
                    "type": "string",
                    "description": "Town, ward, or community name where the issue is happening.",
                },
                "state_name": {
                    "type": "string",
                    "description": "Nigerian state name (e.g. Kogi, Benue, Anambra, Sokoto, Ogun, FCT Abuja).",
                },
                "issue_type": {
                    "type": "string",
                    "enum": [
                        "broken_borehole",
                        "flooded_water_point",
                        "contaminated_water",
                        "pipe_burst",
                        "dry_well",
                        "other",
                    ],
                    "description": "Category of the reported water infrastructure problem.",
                },
                "description": {
                    "type": "string",
                    "description": "Short factual description of what the caller reported.",
                },
                "severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "critical"],
                    "description": "Urgency level of the issue.",
                },
            },
            "required": ["community_name", "state_name", "issue_type", "description"],
        },
    },
    {
        "name": "get_recent_community_reports",
        "description": "Check recent community water faults and flood reports logged in the database, optionally filtered by state or town.",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "Optional state or community filter; leave empty for the latest reports across Nigeria.",
                }
            },
        },
    },
    {
        "name": "send_sms_summary",
        "description": "Send a short SMS summary of river flood status or an incident ticket code to the caller's phone.",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "Short plain-text SMS body under 280 characters.",
                },
                "to_number": {
                    "type": "string",
                    "description": "Optional E.164 recipient phone number. If omitted, uses the active caller phone number.",
                },
            },
            "required": ["message"],
        },
    },
]


def get_llm_config() -> Tuple[str, str]:
    """Return active (provider, model) based on configured environment keys."""
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return "gemini", os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai", os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
    if os.environ.get("GROQ_API_KEY", "").strip():
        return "groq", os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    return "local_rule_router", "deterministic-live-tool-router"


def sanitize_for_speech(text: str) -> str:
    """Clean any markdown or technical notation so TTS reads naturally over a phone call."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"[*_`#>]+", "", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"\bm(?:3|\u00b3)/s\b", "cubic meters per second", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)\s*km\b", r"\1 kilometers", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)\s*mm\b", r"\1 millimeters", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def chunk_for_streaming(text: str) -> List[str]:
    """Split a spoken reply into short sentence chunks for low-latency ConversationRelay streaming."""
    clean = sanitize_for_speech(text)
    if not clean:
        return []
    parts = re.split(r"(?<=[.!?])\s+", clean)
    chunks: List[str] = []
    for i, part in enumerate(parts):
        piece = part.strip()
        if not piece:
            continue
        if i < len(parts) - 1:
            chunks.append(piece + " ")
        else:
            chunks.append(piece)
    return chunks or [clean]


class RiverLineAgent:
    def __init__(self, store: RiverLineStore) -> None:
        self.store = store
        self.last_llm_error: Optional[str] = None
        self.last_turn_engine: Optional[str] = None

    async def execute_tool(
        self,
        name: str,
        args: Dict[str, Any],
        caller_phone: Optional[str] = None,
        call_sid: Optional[str] = None,
        on_tool_event: Optional[ToolEventCallback] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        result: Dict[str, Any]

        if name == "get_river_flood_status":
            loc = str(args.get("location") or "all").strip()
            stations = self.store.get_stations()
            resolved = resolve_location(loc) if loc.lower() not in ("all", "nigeria", "nationwide", "everywhere") else None

            if resolved:
                target = [s for s in stations if s["station_code"] == resolved["station_code"]]
                live_map = await asyncio.to_thread(fetch_live_stations, target)
                st = target[0]
                live = live_map.get(st["station_code"], {})
                result = {
                    "mode": "single_station",
                    "matched_place": resolved["matched_alias"],
                    "station_code": st["station_code"],
                    "station_name": st["name"],
                    "river_name": st["river_name"],
                    "state_name": st["state_name"],
                    "authority": st.get("authority"),
                    "alert_level": live.get("alert_level", "NO_DATA"),
                    "latest_discharge_m3s": live.get("latest_discharge_m3s"),
                    "forecast_peak_m3s": live.get("forecast_peak_m3s"),
                    "forecast_peak_date": live.get("forecast_peak_date"),
                    "seasonal_p75_m3s": live.get("seasonal_p75_m3s"),
                    "observed_rainfall_14d_mm": live.get("observed_rainfall_14d_mm"),
                    "forecast_rainfall_7d_mm": live.get("forecast_rainfall_7d_mm"),
                    "source": live.get("source"),
                }
            else:
                live_map = await asyncio.to_thread(fetch_live_stations, stations)
                summaries = []
                elevated = []
                for st in stations:
                    live = live_map.get(st["station_code"], {})
                    row = {
                        "station_code": st["station_code"],
                        "station_name": st["name"],
                        "river_name": st["river_name"],
                        "state_name": st["state_name"],
                        "alert_level": live.get("alert_level", "NO_DATA"),
                        "latest_discharge_m3s": live.get("latest_discharge_m3s"),
                        "forecast_peak_m3s": live.get("forecast_peak_m3s"),
                    }
                    summaries.append(row)
                    if row["alert_level"] in ("WATCH", "WARNING", "CRITICAL"):
                        elevated.append(row)
                highest = max(summaries, key=lambda x: x["latest_discharge_m3s"] or 0.0) if summaries else None
                result = {
                    "mode": "nationwide",
                    "station_count": len(summaries),
                    "elevated_count": len(elevated),
                    "elevated_stations": elevated,
                    "highest_flow_station": highest,
                    "stations": summaries,
                }

        elif name == "find_nearest_wash_points":
            loc = str(args.get("location") or "Abuja").strip()
            radius = float(args.get("radius_km") or 80.0)
            func_only = bool(args.get("functional_only", False))
            result = self.store.find_nearest_wash_points(
                location_query=loc,
                radius_km=max(5.0, min(radius, 300.0)),
                limit=5,
                functional_only=func_only,
            )

        elif name == "report_water_point_fault":
            community = str(args.get("community_name") or "Unknown Community").strip()
            state = str(args.get("state_name") or "").strip()
            issue = str(args.get("issue_type") or "broken_borehole").strip()
            desc = str(args.get("description") or "Community water fault reported via phone hotline.").strip()
            sev = str(args.get("severity") or "medium").strip()
            incident = self.store.create_incident(
                community_name=community,
                state_name=state,
                issue_type=issue,
                description=desc,
                severity=sev,
                caller_phone=caller_phone,
                call_sid=call_sid,
            )
            result = {"logged": True, "incident": incident}
            if on_tool_event:
                await on_tool_event({"event": "incident_created", "incident": incident})

        elif name == "get_recent_community_reports":
            loc = str(args.get("location") or "").strip() or None
            items = self.store.list_incidents(state_filter=loc, limit=6)
            result = {"count": len(items), "location_filter": loc or "all", "reports": items}

        elif name == "send_sms_summary":
            msg = str(args.get("message") or "").strip()
            target = str(args.get("to_number") or caller_phone or "").strip()
            result = await asyncio.to_thread(send_sms_alert, target, msg)

        else:
            result = {"error": f"Unknown tool: {name}"}

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if on_tool_event:
            await on_tool_event(
                {
                    "event": "tool_called",
                    "call_sid": call_sid,
                    "tool": name,
                    "args": args,
                    "latency_ms": latency_ms,
                    "summary": self._summarize_tool_result(name, result),
                }
            )
        return result

    @staticmethod
    def _summarize_tool_result(name: str, result: Dict[str, Any]) -> str:
        if name == "get_river_flood_status":
            if result.get("mode") == "single_station":
                return (
                    f"{result.get('station_name')}: {result.get('alert_level')} "
                    f"({result.get('latest_discharge_m3s')} m3/s)"
                )
            return f"{result.get('station_count')} gauges checked, {result.get('elevated_count')} elevated"
        if name == "find_nearest_wash_points":
            return f"{result.get('count', 0)} OSM points near {result.get('resolved_state')} ({result.get('spatial_engine')})"
        if name == "report_water_point_fault":
            inc = result.get("incident") or {}
            return f"Ticket {inc.get('ticket_code')} logged for {inc.get('community_name')}, {inc.get('state_name')}"
        if name == "get_recent_community_reports":
            return f"{result.get('count', 0)} recent community reports found"
        if name == "send_sms_summary":
            return f"SMS {result.get('mode', 'checked')}"
        return "done"

    async def run_turn(
        self,
        user_text: str,
        history: List[Dict[str, str]],
        caller_phone: Optional[str] = None,
        call_sid: Optional[str] = None,
        on_tool_event: Optional[ToolEventCallback] = None,
    ) -> Tuple[str, List[str]]:
        """Run one conversational turn with tool calling and return (spoken_reply, tools_used)."""
        provider, model = get_llm_config()
        tools_used: List[str] = []

        if provider == "gemini":
            try:
                reply = await self._run_gemini(
                    model=model,
                    user_text=user_text,
                    history=history,
                    caller_phone=caller_phone,
                    call_sid=call_sid,
                    tools_used=tools_used,
                    on_tool_event=on_tool_event,
                )
                self.last_llm_error = None
                self.last_turn_engine = f"gemini:{model}"
                return sanitize_for_speech(reply), tools_used
            except Exception as exc:
                self.last_llm_error = re.sub(r"key=[^&\s]+", "key=***", str(exc))[:300]
        elif provider in ("openai", "groq"):
            try:
                reply = await self._run_openai_compat(
                    provider=provider,
                    model=model,
                    user_text=user_text,
                    history=history,
                    caller_phone=caller_phone,
                    call_sid=call_sid,
                    tools_used=tools_used,
                    on_tool_event=on_tool_event,
                )
                self.last_llm_error = None
                self.last_turn_engine = f"{provider}:{model}"
                return sanitize_for_speech(reply), tools_used
            except Exception as exc:
                self.last_llm_error = str(exc)[:300]

        self.last_turn_engine = "local_rule_router"
        reply = await self._run_local_router(
            user_text=user_text,
            caller_phone=caller_phone,
            call_sid=call_sid,
            tools_used=tools_used,
            on_tool_event=on_tool_event,
        )
        return sanitize_for_speech(reply), tools_used

    async def _post_gemini(
        self,
        client: httpx.AsyncClient,
        model: str,
        api_key: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        # Try Google AI Studio (Developer API) first; fall back to Vertex Express endpoint for AQ. keys if rejected.
        endpoints = [
            (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                {"x-goog-api-key": api_key, "Content-Type": "application/json"},
            ),
        ]
        if api_key.startswith("AQ."):
            endpoints.append(
                (
                    f"https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent?key={api_key}",
                    {"Content-Type": "application/json"},
                )
            )

        last_err = ""
        for url, headers in endpoints:
            resp = await client.post(url, headers=headers, json=body)
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code}: {resp.text[:240]}"
            if resp.status_code not in (400, 401, 403, 404):
                break
        raise RuntimeError(last_err or "Gemini request failed")

    async def _run_gemini(
        self,
        model: str,
        user_text: str,
        history: List[Dict[str, str]],
        caller_phone: Optional[str],
        call_sid: Optional[str],
        tools_used: List[str],
        on_tool_event: Optional[ToolEventCallback],
    ) -> str:
        api_key = os.environ["GEMINI_API_KEY"].strip()

        contents: List[Dict[str, Any]] = []
        for msg in history[-20:]:
            role = "user" if msg["role"] == "user" else "model"
            contents.append({"role": role, "parts": [{"text": msg["content"]}]})
        contents.append({"role": "user", "parts": [{"text": user_text}]})

        tool_payload = [{"functionDeclarations": TOOL_SPECS}]
        gen_cfg: Dict[str, Any] = {"temperature": 0.4, "maxOutputTokens": 600}
        if "2.5" in model:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

        async with httpx.AsyncClient(timeout=25.0) as client:
            for _ in range(4):
                body = {
                    "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": contents,
                    "tools": tool_payload,
                    "generationConfig": gen_cfg,
                }
                data = await self._post_gemini(client, model, api_key, body)
                candidates = data.get("candidates") or []
                if not candidates:
                    break
                model_content = candidates[0].get("content") or {}
                parts = model_content.get("parts") or []

                fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
                if not fn_calls:
                    text_parts = [p.get("text", "") for p in parts if p.get("text")]
                    return " ".join(text_parts).strip()

                contents.append({"role": "model", "parts": parts})
                fn_responses = []
                for fc in fn_calls:
                    fn_name = fc["name"]
                    fn_args = fc.get("args") or {}
                    tools_used.append(fn_name)
                    tool_res = await self.execute_tool(
                        fn_name,
                        fn_args,
                        caller_phone=caller_phone,
                        call_sid=call_sid,
                        on_tool_event=on_tool_event,
                    )
                    fn_responses.append(
                        {"functionResponse": {"name": fn_name, "response": {"result": tool_res}}}
                    )
                contents.append({"role": "user", "parts": fn_responses})

        return "I have checked our river data. Please tell me the town or river you want me to check next."

    async def _run_openai_compat(
        self,
        provider: str,
        model: str,
        user_text: str,
        history: List[Dict[str, str]],
        caller_phone: Optional[str],
        call_sid: Optional[str],
        tools_used: List[str],
        on_tool_event: Optional[ToolEventCallback],
    ) -> str:
        if provider == "openai":
            url = "https://api.openai.com/v1/chat/completions"
            api_key = os.environ["OPENAI_API_KEY"].strip()
        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            api_key = os.environ["GROQ_API_KEY"].strip()

        messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for msg in history[-10:]:
            messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_text})

        tools = [{"type": "function", "function": spec} for spec in TOOL_SPECS]
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        async with httpx.AsyncClient(timeout=25.0) as client:
            for _ in range(4):
                resp = await client.post(
                    url,
                    headers=headers,
                    json={
                        "model": model,
                        "messages": messages,
                        "tools": tools,
                        "tool_choice": "auto",
                        "temperature": 0.3,
                        "max_tokens": 320,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                tool_calls = msg.get("tool_calls") or []

                if not tool_calls:
                    return (msg.get("content") or "").strip()

                messages.append(msg)
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fn_name = fn.get("name", "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        fn_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except json.JSONDecodeError:
                        fn_args = {}
                    tools_used.append(fn_name)
                    tool_res = await self.execute_tool(
                        fn_name,
                        fn_args,
                        caller_phone=caller_phone,
                        call_sid=call_sid,
                        on_tool_event=on_tool_event,
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", fn_name),
                            "content": json.dumps(tool_res),
                        }
                    )

        return "I checked the live river records. What location would you like me to look into next?"

    async def _run_local_router(
        self,
        user_text: str,
        caller_phone: Optional[str],
        call_sid: Optional[str],
        tools_used: List[str],
        on_tool_event: Optional[ToolEventCallback],
    ) -> str:
        """Deterministic live-tool fallback when no external LLM API key is configured."""
        q = (user_text or "").strip().lower()
        resolved = resolve_location(q)

        # 1. Reporting a broken borehole / water fault
        if any(w in q for w in ("report", "broken", "fault", "faulty", "spoilt", "not working", "burst", "contaminated", "dry well", "flooded borehole")):
            community = resolved["matched_alias"].title() if resolved else "Local Community"
            state = resolved["state_name"] if resolved else "FCT Abuja"
            issue_type = "broken_borehole"
            severity = "high" if any(w in q for w in ("urgent", "flood", "contaminated", "critical", "emergency")) else "medium"
            if "flood" in q:
                issue_type = "flooded_water_point"
            elif "contaminat" in q or "dirty" in q:
                issue_type = "contaminated_water"
            elif "burst" in q or "pipe" in q:
                issue_type = "pipe_burst"
            elif "dry" in q:
                issue_type = "dry_well"

            tools_used.append("report_water_point_fault")
            res = await self.execute_tool(
                "report_water_point_fault",
                {
                    "community_name": community,
                    "state_name": state,
                    "issue_type": issue_type,
                    "description": user_text.strip(),
                    "severity": severity,
                },
                caller_phone=caller_phone,
                call_sid=call_sid,
                on_tool_event=on_tool_event,
            )
            inc = res["incident"]
            return (
                f"I have logged your {issue_type.replace('_', ' ')} report for {inc['community_name']} in {inc['state_name']}. "
                f"Your reference ticket is {inc['ticket_code']}, and it is now visible on the dispatch map. "
                "Would you like me to check nearby working water points or send this ticket by SMS?"
            )

        # 2. SMS request
        if any(w in q for w in ("sms", "text me", "send text", "send message")):
            phone_match = re.search(r"\+\d{8,15}", user_text)
            target = phone_match.group(0) if phone_match else (caller_phone or "")
            tools_used.append("send_sms_summary")
            sms_res = await self.execute_tool(
                "send_sms_summary",
                {
                    "message": "RiverLine Update: Call our hotline anytime for live GloFAS river levels, nearest OSM water points, or to log a borehole fault.",
                    "to_number": target,
                },
                caller_phone=caller_phone,
                call_sid=call_sid,
                on_tool_event=on_tool_event,
            )
            if sms_res.get("sent"):
                return f"I have sent the SMS summary to {sms_res['to']}. Is there another town or river I can check for you?"
            return (
                "I prepared your SMS summary, but live Twilio SMS sending is not enabled on this server yet. "
                "Once a Twilio number is active, I will text alerts directly to your phone."
            )

        # 3. Checking recent reports
        if any(w in q for w in ("recent report", "incidents", "tickets", "what has been reported", "open reports")):
            loc_filter = resolved["state_name"] if resolved else ""
            tools_used.append("get_recent_community_reports")
            rep = await self.execute_tool(
                "get_recent_community_reports",
                {"location": loc_filter},
                caller_phone=caller_phone,
                call_sid=call_sid,
                on_tool_event=on_tool_event,
            )
            if rep["count"] == 0:
                return "There are no open community water fault reports logged for that area right now. You can tell me if you want to file a new report."
            top = rep["reports"][0]
            return (
                f"There are {rep['count']} recent reports on record. "
                f"The latest is ticket {top['ticket_code']} in {top['community_name']}, {top['state_name']}, for a {top['issue_type'].replace('_', ' ')}. "
                "Would you like to check river levels or report another issue?"
            )

        # 4. Finding nearest WASH water points
        if any(w in q for w in ("water point", "borehole", "nearest", "where can i get water", "clean water", "well", "tap", "wash")):
            loc = resolved["matched_alias"] if resolved else "Abuja"
            tools_used.append("find_nearest_wash_points")
            wash = await self.execute_tool(
                "find_nearest_wash_points",
                {"location": loc, "radius_km": 120.0},
                caller_phone=caller_phone,
                call_sid=call_sid,
                on_tool_event=on_tool_event,
            )
            pts = wash.get("water_points") or []
            if not pts:
                return f"I could not find mapped OpenStreetMap water points close to {loc}. You can ask about Lokoja, Makurdi, Abuja, Sokoto, Onitsha, or Abeokuta."
            top_two = pts[:2]
            desc_parts = []
            for p in top_two:
                cname = p["community_name"]
                stype = p["source_type"].replace("_", " ")
                label = cname if stype.lower() in cname.lower() else f"{cname} {stype}"
                desc_parts.append(f"{label}, about {p['distance_km']} kilometers away")
            joined = " and ".join(desc_parts)
            return (
                f"I found {wash['count']} verified water points near {wash['resolved_state']}. "
                f"The closest options are {joined}. "
                "Let me know if one of them is faulty and needs a repair ticket."
            )

        # 5. Live river flood forecast / status (single town or nationwide)
        if resolved or any(w in q for w in ("flood", "river", "level", "rain", "forecast", "alert", "status", "discharge", "niger", "benue", "all")):
            loc = resolved["matched_alias"] if resolved else "all"
            tools_used.append("get_river_flood_status")
            res = await self.execute_tool(
                "get_river_flood_status",
                {"location": loc},
                caller_phone=caller_phone,
                call_sid=call_sid,
                on_tool_event=on_tool_event,
            )
            if res.get("mode") == "single_station":
                q_now = res.get("latest_discharge_m3s")
                q_fc = res.get("forecast_peak_m3s")
                rain7 = res.get("forecast_rainfall_7d_mm")
                alert = str(res.get("alert_level") or "NORMAL").lower()
                return (
                    f"At {res['station_name']} in {res['state_name']}, the flood alert level is currently {alert}. "
                    f"Live satellite river flow is {q_now} cubic meters per second, with a ten day forecast peak of {q_fc} cubic meters per second "
                    f"and {rain7} millimeters of rain expected over the next week. "
                    "Would you like nearby water points or to report a local water issue?"
                )
            high = res.get("highest_flow_station")
            elev_n = res.get("elevated_count", 0)
            if elev_n > 0:
                names = ", ".join(s["station_name"] for s in res["elevated_stations"][:3])
                return (
                    f"Across all seven monitored Nigerian river gauges, {elev_n} stations currently show elevated flow: {names}. "
                    "Tell me which town or river you want a detailed ten day forecast for."
                )
            hi_txt = (
                f"The highest flow right now is at {high['station_name']} with {high['latest_discharge_m3s']} cubic meters per second. "
                if high
                else ""
            )
            return (
                f"All seven monitored Nigerian river gauges are currently at normal seasonal flow. {hi_txt}"
                "Ask me about Lokoja, Makurdi, Onitsha, Jebba, Yola, Sokoto, or Abeokuta for local details."
            )

        # 6. Help / default greeting guidance
        return (
            "I can check live river flood levels for Lokoja, Makurdi, Onitsha, Jebba, Yola, Sokoto, or Abeokuta. "
            "I can also find nearby community water points or log a broken borehole onto the live dispatch map. "
            "What town or river can I help you with?"
        )
