# RiverLine

RiverLine is a real-time voice AI phone hotline for checking river flood risk and reporting faulty community water points in Nigeria. I built it for the Twilio Voice AI Hackathon using Twilio ConversationRelay, FastAPI, PostGIS, live Copernicus GloFAS v4 forecasts, and OpenStreetMap water point data.

## What it does

Anyone with a regular phone can call the RiverLine hotline and speak naturally without needing a smartphone or mobile data.

- They can ask for the current river level and 10-day flood forecast for major Nigerian rivers and towns like Lokoja, Makurdi, Onitsha, Jebba, Yola, Sokoto, and Abeokuta.
- They can ask for the nearest verified community water points from OpenStreetMap.
- They can also report a faulty borehole or flooded water point. RiverLine logs the report with a reference ticket code and drops a live pin on the web dispatch map immediately.
- A caller can interrupt the agent mid-sentence at any time. The server cancels the active response and trims the conversation context to what the caller actually heard.
- Callers can press phone keypad digits (DTMF) for quick checks or ask for an SMS summary after the call.

## How it works

```
Phone Caller / Browser Tester
        |
        |  Twilio Voice -> POST /twiml -> <Connect><ConversationRelay url="wss://.../ws/voice" />
        v
FastAPI WebSocket Server (/ws/voice)
  |-- Handles setup, prompt, interrupt (barge-in), and dtmf frames
  |-- Streams sentence chunks back as {"type": "text", "token": ..., "last": ...}
  |-- Broadcasts live transcript, tool calls, and new tickets to /ws/dashboard
        |
        v
Voice Agent (Gemini / OpenAI / Groq + local tool router fallback)
  |-- get_river_flood_status()        -> Copernicus/ECMWF GloFAS v4 + Open-Meteo rainfall
  |-- find_nearest_wash_points()      -> PostGIS ST_DWithin / SQLite over 36 OSM Nigeria nodes
  |-- report_water_point_fault()      -> Saves ticket (RL-XXXXXX) and updates the live map
  |-- get_recent_community_reports()  -> Reads logged community tickets
  |-- send_sms_summary()              -> Sends SMS alert via Twilio REST API
```

## Live data sources

- **River discharge and 10-day flood forecasts:** Live Copernicus/ECMWF GloFAS v4 via Open-Meteo Flood API, snapped to active river mainstem grid cells across seven Nigerian stations.
- **Rainfall:** Live Open-Meteo 14-day observed and 7-day forecast precipitation.
- **Community water points:** 36 verifiable OpenStreetMap Nigeria water infrastructure nodes (each linked back to its `openstreetmap.org/node/<id>` record).
- **Administrative boundaries:** 37 Nigeria ADM1 state polygons from geoBoundaries (CC-BY 4.0).

## Run it locally

1. Clone the repository and create a virtual environment:

```bash
git clone https://github.com/QuisTech/riverline-voice-ai.git
cd riverline-voice-ai
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate
pip install -r requirements.txt
```

2. Copy `.env.example` to `.env` and add at least one LLM API key (`GEMINI_API_KEY`, `OPENAI_API_KEY`, or `GROQ_API_KEY`). If you want live phone calls and SMS alerts, add your Twilio credentials too. If no LLM key is set, the server falls back to a deterministic tool router that still calls the live river and spatial database tools.

3. Start the FastAPI server:

```bash
uvicorn backend.main:app --reload --port 8000
```

4. Open `http://localhost:8000` in your browser. You can view the live river map, click **Start Test Call** to talk to the exact `/ws/voice` ConversationRelay endpoint with your microphone or text, test barge-in interrupts and DTMF keys, and watch newly reported borehole faults appear on the map in real time.

## Run with PostGIS (Docker Compose)

```bash
docker compose up --build
```

This starts PostgreSQL 16 + PostGIS 3.4 alongside FastAPI so spatial queries use native `ST_DWithin` on `geography` types and persist incidents and call sessions in PostGIS.

## Connect a Twilio phone number

ConversationRelay uses persistent WebSockets (`wss://`), so deploy the included `Dockerfile` to a WebSocket-capable host such as Google Cloud Run, Fly.io, or Render:

1. Deploy the container and set `PUBLIC_HOST` to your HTTPS hostname (without `https://`).
2. Set your LLM API key and `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_PHONE_NUMBER` as environment variables.
3. In the Twilio Console, open your phone number settings under **Voice Configuration** and set **A call comes in** to Webhook `https://<your-host>/twiml` (`HTTP POST`).
4. Dial your number, or open the **Phone Call** tab in the dashboard to trigger an outbound call directly to your phone.

## Run tests

```bash
pytest -v
```

GitHub Actions runs the full suite on every push against a live `postgis/postgis:16-3.4-alpine` service container.

## License

MIT. See [LICENSE](LICENSE).
