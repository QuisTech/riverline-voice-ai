"""Live Copernicus/ECMWF GloFAS v4 river discharge, Open-Meteo rainfall, and location resolution."""

from __future__ import annotations

import json
import math
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

GLOFAS_API_URL = "https://flood-api.open-meteo.com/v1/flood"
WEATHER_API_URL = "https://api.open-meteo.com/v1/forecast"
USER_AGENT = "RiverLineVoiceAI/1.0 (https://github.com/QuisTech/riverline-voice-ai)"

DATA_DIR = Path(__file__).resolve().parent / "data"
STATIONS_PATH = DATA_DIR / "stations_registry.json"

_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
CACHE_TTL_SECONDS = 900

# Spoken place aliases -> (lat, lon, canonical_state, nearest_station_code)
LOCATION_ALIASES: Dict[str, Tuple[float, float, str, str]] = {
    "onitsha": (6.10, 6.70, "Anambra", "ONI-NIG-01"),
    "anambra": (6.10, 6.70, "Anambra", "ONI-NIG-01"),
    "asaba": (6.20, 6.73, "Delta", "ONI-NIG-01"),
    "delta": (6.15, 6.70, "Delta", "ONI-NIG-01"),
    "lower niger": (6.10, 6.70, "Anambra", "ONI-NIG-01"),
    "lokoja": (7.8023, 6.7333, "Kogi", "LOK-CON-02"),
    "kogi": (7.8023, 6.7333, "Kogi", "LOK-CON-02"),
    "ganaja": (7.768, 6.742, "Kogi", "LOK-CON-02"),
    "confluence": (7.8023, 6.7333, "Kogi", "LOK-CON-02"),
    "jebba": (9.15, 4.80, "Niger", "JEB-NIG-03"),
    "kainji": (9.86, 4.61, "Niger", "JEB-NIG-03"),
    "niger state": (9.15, 4.80, "Niger", "JEB-NIG-03"),
    "kwara": (8.95, 4.75, "Kwara", "JEB-NIG-03"),
    "makurdi": (7.7411, 8.5391, "Benue", "MAK-BEN-04"),
    "benue": (7.7411, 8.5391, "Benue", "MAK-BEN-04"),
    "wadata": (7.734, 8.511, "Benue", "MAK-BEN-04"),
    "north bank": (7.775, 8.552, "Benue", "MAK-BEN-04"),
    "yola": (9.2035, 12.4954, "Adamawa", "YOL-BEN-05"),
    "adamawa": (9.2035, 12.4954, "Adamawa", "YOL-BEN-05"),
    "upper benue": (9.2035, 12.4954, "Adamawa", "YOL-BEN-05"),
    "sokoto": (13.0622, 5.2339, "Sokoto", "SOK-RIM-06"),
    "wurno": (13.0622, 5.2339, "Sokoto", "SOK-RIM-06"),
    "rima": (13.0622, 5.2339, "Sokoto", "SOK-RIM-06"),
    "kebbi": (12.45, 4.20, "Kebbi", "SOK-RIM-06"),
    "abeokuta": (7.10, 3.30, "Ogun", "ABE-OGU-07"),
    "ogun": (7.10, 3.30, "Ogun", "ABE-OGU-07"),
    "lafenwa": (7.155, 3.329, "Ogun", "ABE-OGU-07"),
    "ibadan": (7.38, 3.90, "Oyo", "ABE-OGU-07"),
    "oyo": (7.38, 3.90, "Oyo", "ABE-OGU-07"),
    "abuja": (9.0579, 7.4951, "FCT Abuja", "LOK-CON-02"),
    "fct": (9.0579, 7.4951, "FCT Abuja", "LOK-CON-02"),
    "gwagwalada": (8.94, 7.08, "FCT Abuja", "LOK-CON-02"),
    "niger river": (7.8023, 6.7333, "Kogi", "LOK-CON-02"),
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_earth = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r_earth * math.asin(min(1.0, math.sqrt(h)))


def resolve_location(query: str) -> Optional[Dict[str, Any]]:
    """Map a caller's spoken Nigerian city, river, or state to coordinates and nearest gauge."""
    q = (query or "").strip().lower()
    if not q:
        return None
    # Exact or substring match, prioritizing longer specific phrases first
    for alias in sorted(LOCATION_ALIASES.keys(), key=len, reverse=True):
        if alias in q:
            lat, lon, state_name, st_code = LOCATION_ALIASES[alias]
            return {
                "matched_alias": alias,
                "lat": lat,
                "lon": lon,
                "state_name": state_name,
                "station_code": st_code,
            }
    return None


def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def classify_flow_status(
    current_q: Optional[float],
    forecast_peak_q: Optional[float],
    seasonal_p75_q: Optional[float],
    seasonal_peak_q: Optional[float],
) -> str:
    """Classify hydrological status against observed 90-day seasonal flow regime."""
    vals = [v for v in (current_q, forecast_peak_q) if v is not None]
    if not vals:
        return "NO_DATA"
    active_q = max(vals)
    if active_q < 2.0:
        return "NORMAL"

    p75 = seasonal_p75_q if (seasonal_p75_q is not None and seasonal_p75_q > 0) else None
    peak = seasonal_peak_q if (seasonal_peak_q is not None and seasonal_peak_q > 0) else None

    if peak is not None and p75 is not None and active_q >= peak * 0.90 and active_q >= p75 * 1.25:
        return "CRITICAL"
    if p75 is not None and active_q >= p75 * 1.15:
        return "WARNING"
    if p75 is not None and active_q >= p75:
        return "WATCH"
    if (
        current_q is not None
        and forecast_peak_q is not None
        and current_q > 5.0
        and forecast_peak_q >= current_q * 1.35
        and (p75 is None or forecast_peak_q >= p75 * 0.50)
    ):
        return "WATCH"
    return "NORMAL"


def parse_glofas_row(
    glofas_row: Dict[str, Any],
    weather_row: Optional[Dict[str, Any]] = None,
    today_iso: Optional[str] = None,
) -> Dict[str, Any]:
    daily = glofas_row.get("daily") or {}
    times: List[str] = list(daily.get("time") or [])
    q_list: List[Optional[float]] = list(daily.get("river_discharge") or [])
    q_mean_list: List[Optional[float]] = list(daily.get("river_discharge_mean") or [])
    q_p75_list: List[Optional[float]] = list(daily.get("river_discharge_p75") or [])

    rain_map: Dict[str, float] = {}
    if weather_row and isinstance(weather_row.get("daily"), dict):
        wd = weather_row["daily"]
        for t, p in zip(wd.get("time") or [], wd.get("precipitation_sum") or []):
            if p is not None:
                rain_map[str(t)] = float(p)

    today_str = today_iso or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    series: List[Dict[str, Any]] = []
    past_qs: List[Tuple[str, float]] = []
    forecast_qs: List[Tuple[str, float]] = []
    obs_rain = 0.0
    fcst_rain = 0.0
    today_q: Optional[float] = None
    today_mean: Optional[float] = None

    for idx, dt_str in enumerate(times):
        q = q_list[idx] if idx < len(q_list) else None
        qm = q_mean_list[idx] if idx < len(q_mean_list) else None
        qp = q_p75_list[idx] if idx < len(q_p75_list) else None
        rain = rain_map.get(dt_str, 0.0)
        is_fc = dt_str > today_str

        if q is not None:
            if is_fc:
                forecast_qs.append((dt_str, float(q)))
            else:
                past_qs.append((dt_str, float(q)))
        if is_fc:
            fcst_rain += rain
        else:
            obs_rain += rain
        if dt_str == today_str:
            today_q = float(q) if q is not None else None
            today_mean = float(qm) if qm is not None else None

        series.append({
            "date": dt_str,
            "discharge_m3s": round(float(q), 2) if q is not None else None,
            "mean_m3s": round(float(qm), 2) if qm is not None else None,
            "p75_m3s": round(float(qp), 2) if qp is not None else None,
            "rainfall_mm": round(rain, 2),
            "is_forecast": is_fc,
        })

    if today_q is None and past_qs:
        today_q = past_qs[-1][1]

    obs_peak_date, obs_peak_q = max(past_qs, key=lambda x: x[1]) if past_qs else ("", 0.0)
    fc_peak_date, fc_peak_q = max(forecast_qs, key=lambda x: x[1]) if forecast_qs else ("", today_q or 0.0)

    sorted_obs = sorted(q for _, q in past_qs)
    seasonal_p75 = sorted_obs[min(len(sorted_obs) - 1, int(0.75 * (len(sorted_obs) - 1)))] if sorted_obs else None

    alert = classify_flow_status(today_q, fc_peak_q, seasonal_p75, obs_peak_q)
    return {
        "source": "Copernicus/ECMWF GloFAS v4 + Open-Meteo",
        "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "today_date": today_str,
        "latest_discharge_m3s": round(today_q, 2) if today_q is not None else None,
        "climatology_mean_m3s": round(today_mean, 2) if today_mean is not None else None,
        "seasonal_p75_m3s": round(seasonal_p75, 2) if seasonal_p75 is not None else None,
        "observed_peak_m3s": round(obs_peak_q, 2),
        "observed_peak_date": obs_peak_date,
        "forecast_peak_m3s": round(fc_peak_q, 2),
        "forecast_peak_date": fc_peak_date,
        "observed_rainfall_14d_mm": round(obs_rain, 1),
        "forecast_rainfall_7d_mm": round(fcst_rain, 1),
        "alert_level": alert,
        "series": series,
    }


def fetch_live_stations(
    stations: Sequence[Dict[str, Any]],
    past_days: int = 90,
    forecast_days: int = 10,
    force_refresh: bool = False,
) -> Dict[str, Dict[str, Any]]:
    cache_key = f"{','.join(s['station_code'] for s in stations)}:{past_days}:{forecast_days}"
    now = time.time()
    if not force_refresh and cache_key in _CACHE:
        ts, payload = _CACHE[cache_key]
        if now - ts < CACHE_TTL_SECONDS:
            return payload

    if not stations:
        return {}

    lats = ",".join(str(s["lat"]) for s in stations)
    lons = ",".join(str(s["lon"]) for s in stations)
    glofas_url = (
        f"{GLOFAS_API_URL}?latitude={lats}&longitude={lons}"
        f"&daily=river_discharge,river_discharge_mean,river_discharge_p75"
        f"&past_days={past_days}&forecast_days={forecast_days}"
    )
    weather_url = (
        f"{WEATHER_API_URL}?latitude={lats}&longitude={lons}"
        f"&daily=precipitation_sum&past_days=14&forecast_days=7&timezone=UTC"
    )

    glofas_raw = _http_get_json(glofas_url, timeout=18)
    g_rows = glofas_raw if isinstance(glofas_raw, list) else [glofas_raw]

    try:
        weather_raw = _http_get_json(weather_url, timeout=15)
        w_rows = weather_raw if isinstance(weather_raw, list) else [weather_raw]
    except Exception:
        w_rows = [None] * len(stations)

    out: Dict[str, Dict[str, Any]] = {}
    for idx, st in enumerate(stations):
        g = g_rows[idx] if idx < len(g_rows) else {}
        w = w_rows[idx] if idx < len(w_rows) else None
        out[st["station_code"]] = parse_glofas_row(g, w)

    _CACHE[cache_key] = (now, out)
    return out
