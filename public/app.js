/* RiverLine Command Map + Live Twilio ConversationRelay Voice Simulator */

const state = {
  map: null,
  basemapDark: null,
  basemapTopo: null,
  basinsLayer: null,
  stationsLayer: null,
  washLayer: null,
  incidentsLayer: null,
  dashboardWs: null,
  voiceWs: null,
  callActive: false,
  simCallSid: null,
  streamBuffer: "",
  spokenChunks: [],
  lastSpokenChunk: "",
  recognition: null,
  listening: false,
  speaking: false,
  thinking: false,
  ttsStartedAt: 0,
  preferredVoice: null,
  micStream: null,
  audioCtx: null,
  analyser: null,
  vadRaf: null,
  vadAboveSince: 0,
  incidents: [],
  stations: [],
};

const WELCOME_GREETING =
  "Hello, you have reached RiverLine, the Nigeria river flood and community water hotline. " +
  "You can ask for river levels in places like Lokoja, Makurdi, Onitsha, or Sokoto, " +
  "find nearby water points, or report a broken borehole. How can I help you today?";

const ALERT_COLORS = {
  NORMAL: "#22c55e",
  WATCH: "#f59e0b",
  WARNING: "#f97316",
  CRITICAL: "#ef4444",
  NO_DATA: "#94a3b8",
};

function wsScheme() {
  return window.location.protocol === "https:" ? "wss" : "ws";
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function initMap() {
  state.map = L.map("map", { zoomControl: true }).setView([9.08, 8.2], 6);

  const esriDarkBase = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    { attribution: "Tiles &copy; Esri", maxZoom: 16 }
  );
  const esriDarkRef = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
    { maxZoom: 16, opacity: 0.9 }
  );
  state.basemapDark = L.layerGroup([esriDarkBase, esriDarkRef]).addTo(state.map);

  state.basemapTopo = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
    { attribution: "Tiles &copy; Esri", maxZoom: 18 }
  );

  state.basinsLayer = L.layerGroup().addTo(state.map);
  state.washLayer = L.layerGroup().addTo(state.map);
  state.stationsLayer = L.layerGroup().addTo(state.map);
  state.incidentsLayer = L.layerGroup().addTo(state.map);

  document.getElementById("btnBasemapDark").addEventListener("click", () => {
    state.map.removeLayer(state.basemapTopo);
    state.basemapDark.addTo(state.map);
    document.getElementById("btnBasemapDark").classList.add("active");
    document.getElementById("btnBasemapTopo").classList.remove("active");
  });

  document.getElementById("btnBasemapTopo").addEventListener("click", () => {
    state.map.removeLayer(state.basemapDark);
    state.basemapTopo.addTo(state.map);
    document.getElementById("btnBasemapTopo").classList.add("active");
    document.getElementById("btnBasemapDark").classList.remove("active");
  });

  document.getElementById("chkWash").addEventListener("change", (e) => {
    if (e.target.checked) state.washLayer.addTo(state.map);
    else state.map.removeLayer(state.washLayer);
  });

  document.getElementById("chkBasins").addEventListener("change", (e) => {
    if (e.target.checked) state.basinsLayer.addTo(state.map);
    else state.map.removeLayer(state.basinsLayer);
  });
}

async function loadHealth() {
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    document.getElementById("pillEngine").textContent =
      `Storage: ${data.storage_engine === "postgis" ? "PostGIS" : "SQLite"}`;
    document.getElementById("pillLlm").textContent = `Agent: ${data.llm_provider}`;
    document.getElementById("pillCalls").textContent = `Active Calls: ${data.active_calls}`;

    const twPill = document.getElementById("pillTwilio");
    const hotlineEl = document.getElementById("hotlineNumberDisplay");
    if (data.twilio_configured && data.twilio_phone_number) {
      twPill.textContent = `Hotline: ${data.twilio_phone_number}`;
      hotlineEl.textContent = data.twilio_phone_number;
    } else {
      twPill.textContent = "Twilio: Ready for Key";
      hotlineEl.textContent = "Set TWILIO_PHONE_NUMBER in .env";
    }
    document.getElementById("twimlUrlDisplay").textContent = `${window.location.origin}/twiml`;
  } catch (err) {
    console.error("health error", err);
  }
}

async function loadBasins() {
  try {
    const res = await fetch("/api/basins");
    const geo = await res.json();
    state.basinsLayer.clearLayers();
    L.geoJSON(geo, {
      style: {
        color: "#38bdf8",
        weight: 0.9,
        opacity: 0.35,
        fillColor: "#1e293b",
        fillOpacity: 0.08,
      },
      onEachFeature: (feat, layer) => {
        const name = feat.properties?.shapeName || feat.properties?.state_name || "Nigeria State";
        layer.bindTooltip(name, { sticky: true });
      },
    }).addTo(state.basinsLayer);
  } catch (err) {
    console.error("basins error", err);
  }
}

async function loadWashPoints() {
  try {
    const res = await fetch("/api/wash-points");
    const data = await res.json();
    const pts = data.water_points || [];
    document.getElementById("washCount").textContent = pts.length;
    state.washLayer.clearLayers();
    pts.forEach((p) => {
      const color = p.status === "functional" ? "#38bdf8" : "#f59e0b";
      const marker = L.circleMarker([p.lat, p.lon], {
        radius: 5,
        fillColor: color,
        color: "#0b111b",
        weight: 1.5,
        fillOpacity: 0.88,
      });
      marker.bindPopup(
        `<strong>${escapeHtml(p.community_name)}</strong><br/>` +
          `Type: ${escapeHtml(p.source_type)} &middot; Status: ${escapeHtml(p.status)}<br/>` +
          `State: ${escapeHtml(p.state_name)}<br/>` +
          `<a href="${escapeHtml(p.osm_url)}" target="_blank" rel="noopener">OpenStreetMap Node #${p.osm_node_id}</a>`
      );
      marker.addTo(state.washLayer);
    });
  } catch (err) {
    console.error("wash error", err);
  }
}

async function loadStations(refresh = false) {
  const strip = document.getElementById("stationStrip");
  strip.innerHTML = `<div class="strip-loading">Fetching live Copernicus GloFAS v4 river discharge...</div>`;
  try {
    const res = await fetch(`/api/stations?include_live=true&refresh=${refresh}`);
    const data = await res.json();
    state.stations = data.stations || [];
    state.stationsLayer.clearLayers();
    strip.innerHTML = "";

    state.stations.forEach((st) => {
      const live = st.live || {};
      const alert = live.alert_level || "NO_DATA";
      const q = live.latest_discharge_m3s != null ? `${live.latest_discharge_m3s}` : "--";
      const fc = live.forecast_peak_m3s != null ? `${live.forecast_peak_m3s}` : "--";
      const rain = live.forecast_rainfall_7d_mm != null ? `${live.forecast_rainfall_7d_mm} mm` : "--";
      const color = ALERT_COLORS[alert] || "#38bdf8";

      const marker = L.circleMarker([st.lat, st.lon], {
        radius: 9,
        fillColor: color,
        color: "#ffffff",
        weight: 2,
        fillOpacity: 0.9,
      });
      marker.bindPopup(
        `<strong>${escapeHtml(st.name)}</strong> (${escapeHtml(st.state_name)})<br/>` +
          `River: ${escapeHtml(st.river_name)}<br/>` +
          `Alert: <strong>${escapeHtml(alert)}</strong><br/>` +
          `Live Flow: <strong>${q} m&sup3;/s</strong><br/>` +
          `10d Peak Forecast: ${fc} m&sup3;/s<br/>` +
          `7d Rain Forecast: ${rain}<br/>` +
          `<small>Source: Copernicus/ECMWF GloFAS v4</small>`
      );
      marker.addTo(state.stationsLayer);

      const card = document.createElement("div");
      card.className = "station-card";
      card.innerHTML =
        `<div class="station-name" title="${escapeHtml(st.name)}">${escapeHtml(st.name.split(" at ")[1] || st.name)}</div>` +
        `<div class="station-meta"><span>${q} m&sup3;/s</span><span class="badge badge-${alert}">${alert}</span></div>`;
      card.addEventListener("click", () => {
        state.map.flyTo([st.lat, st.lon], 9, { duration: 0.7 });
        marker.openPopup();
      });
      strip.appendChild(card);
    });
  } catch (err) {
    strip.innerHTML = `<div class="strip-loading">Failed to load live station feed: ${escapeHtml(err.message)}</div>`;
  }
}

function renderIncidents() {
  state.incidentsLayer.clearLayers();
  const listEl = document.getElementById("incidentList");
  document.getElementById("incidentCount").textContent = state.incidents.length;

  if (!state.incidents.length) {
    listEl.innerHTML =
      `<div class="empty-state">No community water faults logged yet. Report one by voice during a call to drop a live pin on the map.</div>`;
    return;
  }

  listEl.innerHTML = "";
  const pulseIcon = L.divIcon({
    className: "",
    html: `<div class="incident-pulse-icon"></div>`,
    iconSize: [16, 16],
    iconAnchor: [8, 8],
  });

  state.incidents.forEach((inc) => {
    const marker = L.marker([inc.lat, inc.lon], { icon: pulseIcon });
    marker.bindPopup(
      `<strong>Ticket ${escapeHtml(inc.ticket_code)}</strong> (${escapeHtml(inc.severity)})<br/>` +
        `${escapeHtml(inc.community_name)}, ${escapeHtml(inc.state_name)}<br/>` +
        `Issue: ${escapeHtml(inc.issue_type.replace(/_/g, " "))}<br/>` +
        `${escapeHtml(inc.description)}`
    );
    marker.addTo(state.incidentsLayer);

    const card = document.createElement("div");
    card.className = "incident-card";
    card.innerHTML =
      `<div class="incident-top">` +
      `<span class="ticket-code">${escapeHtml(inc.ticket_code)}</span>` +
      `<span class="micro">${escapeHtml(inc.community_name)}, ${escapeHtml(inc.state_name)}</span>` +
      `</div>` +
      `<div class="micro">${escapeHtml(inc.issue_type.replace(/_/g, " "))} &middot; ${escapeHtml(inc.severity)} &middot; ${escapeHtml(inc.status)}</div>` +
      `<div class="incident-desc">${escapeHtml(inc.description)}</div>`;
    card.addEventListener("click", () => {
      state.map.flyTo([inc.lat, inc.lon], 10, { duration: 0.7 });
      marker.openPopup();
    });
    listEl.appendChild(card);
  });
}

async function loadIncidents() {
  try {
    const res = await fetch("/api/incidents");
    const data = await res.json();
    state.incidents = data.incidents || [];
    renderIncidents();
  } catch (err) {
    console.error("incidents error", err);
  }
}

function appendFeed(kind, title, body, rightLabel = "") {
  const list = document.getElementById("feedList");
  const empty = list.querySelector(".empty-state");
  if (empty) empty.remove();

  const item = document.createElement("div");
  item.className = `feed-item ${kind}`;
  const timeStr = rightLabel || new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  item.innerHTML =
    `<div class="feed-head"><span>${escapeHtml(title)}</span><span>${escapeHtml(timeStr)}</span></div>` +
    `<div>${escapeHtml(body)}</div>`;
  list.prepend(item);
}

function connectDashboardWs() {
  const url = `${wsScheme()}://${window.location.host}/ws/dashboard`;
  const ws = new WebSocket(url);
  state.dashboardWs = ws;

  ws.onmessage = (evt) => {
    let msg;
    try {
      msg = JSON.parse(evt.data);
    } catch {
      return;
    }

    if (msg.event === "snapshot") {
      document.getElementById("pillCalls").textContent = `Active Calls: ${(msg.active_calls || []).length}`;
      return;
    }

    if (msg.event === "call_started") {
      appendFeed("tool", `Call Started (${msg.channel})`, `Session ${msg.call_sid} connected to /ws/voice`);
      loadHealth();
    } else if (msg.event === "caller_spoke") {
      appendFeed("caller", `Caller (${msg.call_sid})`, msg.text);
    } else if (msg.event === "tool_called") {
      appendFeed("tool", `Tool: ${msg.tool}`, `${msg.summary} (${msg.latency_ms} ms)`);
    } else if (msg.event === "agent_reply") {
      const toolsTag = (msg.tools || []).length ? `tools: ${msg.tools.join(", ")}` : "direct";
      appendFeed("agent", `RiverLine Agent`, msg.text, toolsTag);
    } else if (msg.event === "interrupt") {
      appendFeed(
        "interrupt",
        "Barge-In Interrupt",
        `Caller interrupted agent speech. Context trimmed to: "${msg.utterance_until_interrupt || "(start)"}"`
      );
    } else if (msg.event === "dtmf") {
      appendFeed("tool", "DTMF Keypad", `Caller pressed key ${msg.digit}`);
    } else if (msg.event === "incident_created" && msg.incident) {
      const inc = msg.incident;
      state.incidents.unshift(inc);
      renderIncidents();
      state.map.flyTo([inc.lat, inc.lon], 10, { duration: 0.8 });
      appendFeed(
        "incident",
        `New Map Ticket ${inc.ticket_code}`,
        `${inc.community_name}, ${inc.state_name}: ${inc.issue_type.replace(/_/g, " ")} (${inc.severity})`
      );
    } else if (msg.event === "call_ended") {
      appendFeed("tool", "Call Ended", `Session ${msg.call_sid} finished (${msg.turns} turns, ${msg.interrupts} interrupts).`);
      loadHealth();
    }
  };

  ws.onclose = () => {
    setTimeout(connectDashboardWs, 2500);
  };
}

function isHandsFree() {
  const el = document.getElementById("chkHandsFree");
  return Boolean(el && el.checked);
}

function setVoiceStatus(mode, text) {
  const bar = document.getElementById("voiceStatusBar");
  const label = document.getElementById("voiceStatusText");
  if (!bar || !label) return;
  bar.className = `voice-status-bar ${mode}`;
  label.textContent = text;
}

function pickPreferredVoice() {
  if (!("speechSynthesis" in window)) return;
  const voices = window.speechSynthesis.getVoices() || [];
  if (!voices.length) return;
  const preferred = [
    "Microsoft Aria Online",
    "Microsoft Libby Online",
    "Microsoft Sonia Online",
    "Google UK English Female",
    "Google US English",
    "Samantha",
    "Karen",
  ];
  for (const name of preferred) {
    const hit = voices.find((v) => v.name.includes(name));
    if (hit) {
      state.preferredVoice = hit;
      return;
    }
  }
  state.preferredVoice = voices.find((v) => (v.lang || "").startsWith("en")) || voices[0];
}

function startListening() {
  if (!state.callActive || !state.recognition || state.listening || state.speaking || state.thinking) {
    return;
  }
  try {
    state.recognition.start();
  } catch {
    // Ignore rapid duplicate start calls from browser speech API
  }
}

function stopListening() {
  if (state.recognition && state.listening) {
    try {
      state.recognition.stop();
    } catch {
      // Ignore
    }
  }
}

async function startMicMonitor() {
  if (!navigator.mediaDevices?.getUserMedia || state.micStream) return;
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const src = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 512;
    src.connect(analyser);

    state.micStream = stream;
    state.audioCtx = ctx;
    state.analyser = analyser;

    const buf = new Uint8Array(analyser.fftSize);
    const tick = () => {
      if (!state.callActive || !state.analyser) return;
      if (state.speaking && isHandsFree() && performance.now() - state.ttsStartedAt > 750) {
        analyser.getByteTimeDomainData(buf);
        let sumSq = 0;
        for (let i = 0; i < buf.length; i++) {
          const v = (buf[i] - 128) / 128;
          sumSq += v * v;
        }
        const rms = Math.sqrt(sumSq / buf.length);
        if (rms > 0.085) {
          if (!state.vadAboveSince) state.vadAboveSince = performance.now();
          if (performance.now() - state.vadAboveSince > 220) {
            state.vadAboveSince = 0;
            sendBargeInInterrupt(true);
          }
        } else {
          state.vadAboveSince = 0;
        }
      } else {
        state.vadAboveSince = 0;
      }
      state.vadRaf = requestAnimationFrame(tick);
    };
    state.vadRaf = requestAnimationFrame(tick);
  } catch {
    // Mic permission denied or unavailable; manual text/buttons remain usable
  }
}

function stopMicMonitor() {
  if (state.vadRaf) {
    cancelAnimationFrame(state.vadRaf);
    state.vadRaf = null;
  }
  if (state.micStream) {
    state.micStream.getTracks().forEach((t) => t.stop());
    state.micStream = null;
  }
  if (state.audioCtx) {
    state.audioCtx.close().catch(() => {});
    state.audioCtx = null;
  }
  state.analyser = null;
  state.vadAboveSince = 0;
}

function speakText(text) {
  if (!document.getElementById("chkSpeakAudio").checked || !("speechSynthesis" in window)) {
    if (state.callActive && isHandsFree() && !state.thinking) {
      setTimeout(startListening, 250);
    }
    return;
  }
  stopListening();
  const utter = new SpeechSynthesisUtterance(text);
  if (state.preferredVoice) utter.voice = state.preferredVoice;
  utter.rate = 1.03;

  utter.onstart = () => {
    if (!state.speaking) {
      state.ttsStartedAt = performance.now();
    }
    state.speaking = true;
    state.lastSpokenChunk = text;
    state.spokenChunks.push(text);
    setVoiceStatus(
      "speaking",
      isHandsFree() ? "RiverLine is speaking — just talk anytime to interrupt" : "RiverLine is speaking..."
    );
  };

  utter.onend = () => {
    if (!window.speechSynthesis.speaking && !window.speechSynthesis.pending) {
      state.speaking = false;
      if (state.callActive && !state.thinking) {
        if (isHandsFree() && state.recognition) {
          setTimeout(startListening, 220);
        } else {
          setVoiceStatus("idle", "Your turn — click Mic or type below.");
        }
      }
    }
  };

  utter.onerror = () => {
    state.speaking = false;
  };

  window.speechSynthesis.speak(utter);
}

function stopSpeech() {
  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
  }
  state.speaking = false;
}

function setCallControls(active) {
  state.callActive = active;
  const btn = document.getElementById("btnCallToggle");
  const pulse = document.getElementById("livePulse");
  const label = document.getElementById("callStateLabel");

  btn.textContent = active ? "Hang Up Call" : "Start Test Call";
  btn.className = active ? "btn btn-danger" : "btn btn-primary";
  pulse.className = active ? "brand-dot calling" : "brand-dot";
  label.textContent = active
    ? `Live on /ws/voice (${state.simCallSid})`
    : "Idle · Connects directly to /ws/voice";

  if (!active) {
    setVoiceStatus("idle", "Press Start Test Call to begin a live hands-free voice conversation.");
  }

  document.getElementById("txtPrompt").disabled = !active;
  document.getElementById("btnSendPrompt").disabled = !active;
  document.getElementById("btnInterrupt").disabled = !active;
  document.getElementById("btnMic").disabled = !active || !state.recognition;
  document.querySelectorAll(".dtmf-btn").forEach((b) => {
    b.disabled = !active;
  });
}

function startSimCall() {
  const url = `${wsScheme()}://${window.location.host}/ws/voice`;
  const ws = new WebSocket(url);
  state.voiceWs = ws;
  state.simCallSid = "WEB-" + Math.random().toString(16).slice(2, 8).toUpperCase();
  state.streamBuffer = "";
  state.spokenChunks = [];
  state.thinking = false;

  ws.onopen = () => {
    ws.send(
      JSON.stringify({
        type: "setup",
        sessionId: state.simCallSid,
        callSid: state.simCallSid,
        from: "+2348000000000",
        to: "RiverLine",
        customParameters: { channel: "browser_sim" },
      })
    );
    setCallControls(true);
    if (isHandsFree()) {
      startMicMonitor();
    }
    speakText(WELCOME_GREETING);
  };

  ws.onmessage = (evt) => {
    let frame;
    try {
      frame = JSON.parse(evt.data);
    } catch {
      return;
    }
    if (frame.type === "text") {
      if (frame.token) {
        state.thinking = false;
        state.streamBuffer += frame.token;
        speakText(frame.token);
      }
      if (frame.last) {
        state.thinking = false;
        state.streamBuffer = "";
        if (!document.getElementById("chkSpeakAudio").checked && isHandsFree()) {
          setTimeout(startListening, 250);
        }
      }
    }
  };

  ws.onclose = () => {
    stopSpeech();
    stopListening();
    stopMicMonitor();
    state.thinking = false;
    setCallControls(false);
    state.voiceWs = null;
  };
}

function hangUpSimCall() {
  stopSpeech();
  stopListening();
  stopMicMonitor();
  state.thinking = false;
  if (state.voiceWs) {
    state.voiceWs.close();
  }
  setCallControls(false);
}

function sendVoicePrompt(text) {
  const clean = (text || "").trim();
  if (!clean) return;
  if (!state.callActive || !state.voiceWs || state.voiceWs.readyState !== WebSocket.OPEN) {
    startSimCall();
    setTimeout(() => sendVoicePrompt(clean), 450);
    return;
  }
  stopSpeech();
  stopListening();
  state.spokenChunks = [];
  state.thinking = true;
  setVoiceStatus("thinking", "Checking live river data and formulating reply...");
  state.voiceWs.send(JSON.stringify({ type: "prompt", voicePrompt: clean, lang: "en-US", last: true }));
}

function sendBargeInInterrupt(autoListenAfter = false) {
  if (!state.voiceWs || state.voiceWs.readyState !== WebSocket.OPEN) return;
  const heard = state.spokenChunks.join(" ").trim() || state.lastSpokenChunk || "Hello";
  stopSpeech();
  state.thinking = false;
  state.voiceWs.send(
    JSON.stringify({
      type: "interrupt",
      utteranceUntilInterrupt: heard,
      durationMs: Math.max(300, Math.round(performance.now() - state.ttsStartedAt)),
    })
  );
  setVoiceStatus("listening", "Interrupted — listening to you now...");
  if (autoListenAfter || isHandsFree()) {
    setTimeout(startListening, 120);
  }
}

function initSpeechRecognition() {
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRec) return;
  const rec = new SpeechRec();
  rec.lang = "en-NG";
  rec.interimResults = true;
  rec.maxAlternatives = 1;

  rec.onstart = () => {
    state.listening = true;
    const btn = document.getElementById("btnMic");
    btn.classList.add("listening");
    btn.textContent = "Listening...";
    setVoiceStatus("listening", "Listening... speak naturally now");
  };

  rec.onend = () => {
    state.listening = false;
    const btn = document.getElementById("btnMic");
    btn.classList.remove("listening");
    btn.textContent = "Mic";
    if (state.callActive && isHandsFree() && !state.speaking && !state.thinking) {
      setTimeout(startListening, 350);
    }
  };

  rec.onerror = (evt) => {
    if (evt.error === "not-allowed") {
      setVoiceStatus("idle", "Microphone blocked — allow mic permission or type below.");
    }
  };

  rec.onresult = (event) => {
    let interim = "";
    let finalText = "";
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const chunk = event.results[i][0]?.transcript || "";
      if (event.results[i].isFinal) finalText += chunk;
      else interim += chunk;
    }
    if (interim.trim()) {
      setVoiceStatus("listening", `Hearing: "${interim.trim()}"`);
    }
    if (finalText.trim()) {
      document.getElementById("txtPrompt").value = finalText.trim();
      sendVoicePrompt(finalText.trim());
    }
  };

  state.recognition = rec;
}

function bindEvents() {
  document.getElementById("btnRefreshLive").addEventListener("click", () => loadStations(true));

  document.getElementById("btnCallToggle").addEventListener("click", () => {
    if (state.callActive) hangUpSimCall();
    else startSimCall();
  });

  document.getElementById("chkHandsFree").addEventListener("change", (e) => {
    if (!state.callActive) return;
    if (e.target.checked) {
      startMicMonitor();
      if (!state.speaking && !state.thinking) startListening();
    } else {
      stopMicMonitor();
      stopListening();
    }
  });

  document.getElementById("btnSendPrompt").addEventListener("click", () => {
    const input = document.getElementById("txtPrompt");
    sendVoicePrompt(input.value);
    input.value = "";
  });

  document.getElementById("txtPrompt").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      document.getElementById("btnSendPrompt").click();
    }
  });

  document.getElementById("btnInterrupt").addEventListener("click", () => sendBargeInInterrupt(true));

  document.getElementById("btnMic").addEventListener("click", () => {
    if (!state.recognition) return;
    if (state.speaking) {
      sendBargeInInterrupt(true);
      return;
    }
    if (state.listening) stopListening();
    else startListening();
  });

  document.querySelectorAll(".prompt-chip").forEach((chip) => {
    chip.addEventListener("click", () => sendVoicePrompt(chip.dataset.prompt));
  });

  document.querySelectorAll(".dtmf-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!state.voiceWs || state.voiceWs.readyState !== WebSocket.OPEN) return;
      stopSpeech();
      stopListening();
      state.thinking = true;
      setVoiceStatus("thinking", `Processing keypad option ${btn.dataset.digit}...`);
      state.voiceWs.send(JSON.stringify({ type: "dtmf", digit: btn.dataset.digit }));
    });
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      document.getElementById(`panel-${tab.dataset.tab}`).classList.add("active");
    });
  });

  document.getElementById("outboundForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const toNumber = document.getElementById("outboundPhone").value.trim();
    const statusEl = document.getElementById("outboundStatus");
    const btn = document.getElementById("btnOutbound");
    btn.disabled = true;
    statusEl.textContent = "Initiating Twilio voice call...";
    try {
      const res = await fetch("/api/calls/outbound", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ to_number: toNumber }),
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = data.detail || "Could not place call.";
      } else {
        statusEl.textContent = `Call queued (${data.call_sid}). Answer your phone to speak with RiverLine.`;
      }
    } catch (err) {
      statusEl.textContent = `Network error: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });
}

window.addEventListener("DOMContentLoaded", () => {
  if ("speechSynthesis" in window) {
    pickPreferredVoice();
    window.speechSynthesis.onvoiceschanged = pickPreferredVoice;
  }
  initMap();
  initSpeechRecognition();
  bindEvents();
  connectDashboardWs();
  loadHealth();
  loadBasins();
  loadWashPoints();
  loadStations(false);
  loadIncidents();
});
