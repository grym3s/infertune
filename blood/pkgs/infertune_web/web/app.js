/* InferTune Precision Telemetry Instrument — Client Controller (SSE + 60fps Canvas + SVG Fan Curve) */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    mode: "boot",
    writable: false,
    socket: null,
    siblings: { lactd: false, r9700_tunerd: false },
    gpus: [],
    limits: {},
    gpuStates: {},
    telemetry: {},
    profiles: [],
    daemonStatus: {},
    selectedGpu: null,
    activePage: "telemetry",
    frozen: false,
    mockLoadOn: false,
    windowSamples: 120,
    traces: { temp: true, power: true, busy: true, fan: true },
    history: {},
    hoverIdx: null,
    fanMode: "auto",
    fanPoints: [
      [35, 25],
      [55, 45],
      [72, 70],
      [85, 92],
      [92, 100],
    ],
    dragKnot: null,
    events: [],
  };

  const ARC_LEN = 176;
  const MAX_HISTORY = 240;

  function fmt(v, digits = 1, fallback = "--") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return fallback;
    return Number(v).toFixed(digits);
  }

  function toast(msg, kind = "ok") {
    const stack = $("#toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 220ms ease";
      setTimeout(() => el.remove(), 240);
    }, 3400);
  }

  function pushLog(tag, text, kind = "") {
    const now = new Date();
    const ts = now.toTimeString().slice(0, 8);
    state.events.unshift({ ts, tag, text, kind });
    if (state.events.length > 60) state.events.pop();
    renderEventLog();
  }

  async function rpc(method, params = {}) {
    const res = await fetch("/api/rpc", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ method, params }),
    });
    const data = await res.json();
    if (!data.ok) {
      const code = data.error?.code ?? -1;
      const message = data.error?.message ?? "RPC error";
      pushLog(`ERR ${code}`, `${method}: ${message}`, "err");
      throw new Error(`[${code}] ${message}`);
    }
    pushLog("OK", `${method} -> ${JSON.stringify(data.result).slice(0, 96)}`, "ok");
    return data.result;
  }

  function pushHistory(gid, t) {
    if (!state.history[gid]) state.history[gid] = [];
    const arr = state.history[gid];
    arr.push({
      ts: t.ts || Date.now() / 1000,
      temp: t.awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null,
      power: t.awake ? (t.power_w ?? null) : null,
      busy: t.awake ? (t.busy_pct ?? null) : null,
      fan: t.awake ? (t.fan_pwm_pct ?? null) : null,
    });
    if (arr.length > MAX_HISTORY) arr.shift();
  }

  function setPage(page) {
    state.activePage = page;
    $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.page === page));
    $$(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${page}`));
    if (page === "telemetry") drawScope();
    if (page === "fan") renderFanEditor();
    if (page === "hardware") renderHardwareMatrix();
    if (page === "daemon") renderDiagnostics();
  }

  function selectGpu(gid) {
    state.selectedGpu = gid;
    syncTuningControlsFromState();
    renderAll();
  }

  function renderGpuSwitcher() {
    const host = $("#gpu-switcher");
    host.innerHTML = "";
    for (const g of state.gpus) {
      const t = state.telemetry[g.id];
      const awake = t ? t.awake !== false : true;
      const temp = t && awake ? fmt(t.temp_c?.junction ?? t.temp_c?.edge, 0) : "--";
      const pwr = t && awake ? fmt(t.power_w, 0) : "--";
      const shortName = g.name
        .replace(/^AMD Radeon\s*/i, "")
        .replace(/\s*\([^)]*\)/g, "")
        .slice(0, 22);

      const btn = document.createElement("button");
      btn.className = `gpu-pill ${g.id === state.selectedGpu ? "active" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", g.id === state.selectedGpu ? "true" : "false");
      btn.innerHTML = `
        <span class="gpu-dot ${awake ? "" : "asleep"}"></span>
        <span class="gpu-pill-name">${shortName}</span>
        <span class="gpu-pill-meta">${g.card || g.id.slice(-7)} · ${temp}°C · ${pwr}W</span>
      `;
      btn.addEventListener("click", () => selectGpu(g.id));
      host.appendChild(btn);
    }
  }

  function setArc(id, frac, clsOverride = null) {
    const el = $(id);
    if (!el) return;
    const clamped = Math.max(0, Math.min(1, Number.isFinite(frac) ? frac : 0));
    el.style.strokeDashoffset = String(ARC_LEN * (1 - clamped));
    if (clsOverride !== null) {
      el.setAttribute("class", `arc-fill ${clsOverride}`);
    }
  }

  function drawMiniSpark(canvasId, values, color, maxVal) {
    const canvas = $(canvasId);
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 220;
    const h = canvas.clientHeight || 28;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const pts = values.slice(-40);
    if (pts.length < 2) return;
    const valid = pts.filter((v) => v !== null && v !== undefined);
    if (valid.length < 2) return;
    const hi = Math.max(maxVal, ...valid, 1);
    const lo = 0;

    ctx.beginPath();
    let started = false;
    pts.forEach((v, idx) => {
      if (v === null || v === undefined) return;
      const x = (idx / Math.max(1, pts.length - 1)) * w;
      const y = h - 3 - ((v - lo) / (hi - lo)) * (h - 6);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.stroke();

    ctx.lineTo(w, h);
    ctx.lineTo(0, h);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, color + "38");
    grad.addColorStop(1, color + "00");
    ctx.fillStyle = grad;
    ctx.fill();
  }

  function renderTelemetry() {
    const gid = state.selectedGpu;
    if (!gid) return;
    const g = state.gpus.find((x) => x.id === gid);
    const t = state.telemetry[gid];
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    if (!t) return;

    const awake = t.awake !== false;
    $("#asleep-banner").classList.toggle("hidden", awake);

    const junc = awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null;
    const edge = awake ? (t.temp_c?.edge ?? null) : null;
    const memT = awake ? (t.temp_c?.memory ?? null) : null;
    const safeMax = lim?.temp_c?.max_safe ?? 90;

    // Ambient thermal glow on body
    if (!awake || junc === null || junc < 55) document.body.dataset.thermal = "cool";
    else if (junc < 82) document.body.dataset.thermal = "warm";
    else document.body.dataset.thermal = "hot";

    $("#val-junc").textContent = fmt(junc, 1);
    $("#val-edge").textContent = edge !== null ? `${fmt(edge, 1)} °C` : "-- °C";
    $("#val-memtemp").textContent = memT !== null ? `${fmt(memT, 1)} °C` : "-- °C";
    $("#val-headroom").textContent = junc !== null ? `${fmt(Math.max(0, safeMax - junc), 1)} °C` : "-- °C";
    const tempClass = junc === null ? "" : junc >= 85 ? "hot" : junc >= 68 ? "warm" : "";
    setArc("#arc-temp", junc !== null ? junc / 100 : 0, tempClass);
    const pt = $("#pill-thermal");
    pt.textContent = !awake ? "D3COLD" : junc >= 85 ? "HOT" : "NOMINAL";
    pt.className = `verify-pill ${!awake ? "" : junc >= 85 ? "err" : "ok"}`;

    // Power
    const pwr = awake ? (t.power_w ?? null) : null;
    const cap = s?.power_cap_w ?? lim?.power_cap_w?.default ?? null;
    const pMin = lim?.power_cap_w?.min;
    const pMax = lim?.power_cap_w?.max;
    const denom = cap || pMax || 330;
    $("#val-power").textContent = fmt(pwr, 1);
    $("#val-cap").textContent = cap !== null ? `${fmt(cap, 0)} W` : "Fixed";
    $("#val-cap-pct").textContent = pwr !== null && cap ? `${fmt((pwr / cap) * 100, 0)} %` : "-- %";
    $("#val-cap-range").textContent = pMin && pMax ? `${fmt(pMin, 0)}–${fmt(pMax, 0)} W` : "Read-only";
    setArc("#arc-power", pwr !== null ? pwr / denom : 0, "accent");

    // Clocks & Load
    const sclk = awake ? (t.clock_mhz?.gfx ?? null) : null;
    const mclk = awake ? (t.clock_mhz?.mem ?? null) : null;
    const busy = awake ? (t.busy_pct ?? null) : null;
    const volt = awake ? (t.voltage_mv ?? null) : null;
    $("#val-sclk").textContent = fmt(sclk, 0);
    $("#val-mclk").textContent = mclk !== null ? `${fmt(mclk, 0)} MHz` : "-- MHz";
    $("#val-busy").textContent = busy !== null ? `${fmt(busy, 0)} %` : "-- %";
    $("#val-volt").textContent = volt !== null ? `${fmt(volt, 0)} mV` : "-- mV";
    setArc("#arc-busy", busy !== null ? busy / 100 : sclk !== null ? sclk / 3200 : 0, "cyan");

    // VRAM & Cooling
    const vUsedMb = awake ? (t.vram_used_mb ?? null) : null;
    const vTotMb = g?.vram_mb ?? null;
    const vUsedGib = vUsedMb !== null ? vUsedMb / 1024 : null;
    const vTotGib = vTotMb !== null ? vTotMb / 1024 : null;
    const vPct = vUsedMb !== null && vTotMb ? Math.min(100, (vUsedMb / vTotMb) * 100) : 0;
    $("#val-vram-used").textContent = fmt(vUsedGib, 1);
    $("#val-vram-total").textContent = vTotGib !== null ? `/ ${fmt(vTotGib, 1)} GiB` : "/ -- GiB";
    $("#bar-vram").style.width = `${vPct.toFixed(1)}%`;
    $("#val-vram-pct").textContent = vUsedMb !== null && vTotMb ? `${vPct.toFixed(1)}% allocated` : "--% allocated";
    $("#val-pm-state").textContent = `PM: ${s?.runtime_pm?.status || "--"}`;

    const rpm = awake ? (t.fan_rpm ?? null) : null;
    const pwm = awake ? (t.fan_pwm_pct ?? null) : null;
    $("#val-fan-rpm").textContent = rpm !== null ? `${fmt(rpm, 0)} RPM` : "-- RPM";
    $("#val-fan-pwm").textContent = pwm !== null ? `${fmt(pwm, 0)} %` : "-- %";
    $("#val-fan-owner").textContent = (t.fan_control || s?.fan?.mode || "--").toUpperCase();
    $("#pill-fan").textContent = (s?.fan?.mode || "AUTO").toUpperCase();

    const hist = state.history[gid] || [];
    drawMiniSpark("#spark-temp", hist.map((p) => p.temp), "#ff6a00", 100);
    drawMiniSpark("#spark-power", hist.map((p) => p.power), "#fbbf24", denom);
    drawMiniSpark("#spark-busy", hist.map((p) => p.busy), "#38bdf8", 100);
    drawMiniSpark("#spark-fan", hist.map((p) => p.fan), "#4ade80", 100);

    drawScope();
  }

  function drawScope() {
    const canvas = $("#scope-canvas");
    const stage = $("#scope-stage");
    if (!canvas || !stage) return;
    const gid = state.selectedGpu;
    const full = (gid && state.history[gid]) || [];
    const samples = full.slice(-state.windowSamples);

    const dpr = window.devicePixelRatio || 1;
    const w = stage.clientWidth || 800;
    const h = stage.clientHeight || 280;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const pad = { l: 42, r: 62, t: 18, b: 28 };
    const pw = Math.max(40, w - pad.l - pad.r);
    const ph = Math.max(40, h - pad.t - pad.b);

    // Subtle engineering grid
    ctx.strokeStyle = "rgba(255,255,255,0.055)";
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.font = "10.5px JetBrains Mono, monospace";
    ctx.fillStyle = "#667389";
    for (let i = 0; i <= 4; i++) {
      const y = pad.t + (ph * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(pad.l + pw, y);
      ctx.stroke();
      const pctLabel = String(100 - i * 25);
      ctx.fillText(pctLabel, 8, y + 3);
    }
    // X-axis time window labels
    const winSecs = Math.round(state.windowSamples / 2);
    ctx.fillText(`-${winSecs}s`, pad.l, h - 8);
    ctx.fillText(`-${Math.round(winSecs / 2)}s`, pad.l + pw * 0.5 - 12, h - 8);
    ctx.fillText("now", pad.l + pw - 20, h - 8);
    ctx.setLineDash([]);

    if (samples.length < 2) {
      ctx.fillStyle = "#667389";
      ctx.fillText("Waiting for telemetry samples…", pad.l + 16, pad.t + 28);
      return;
    }

    const lim = state.limits[gid];
    const pMax = lim?.power_cap_w?.max || 350;
    const specs = [
      { key: "temp", color: "#ff6a00", max: 105, unit: "°C" },
      { key: "power", color: "#fbbf24", max: pMax, unit: "W" },
      { key: "busy", color: "#38bdf8", max: 100, unit: "%" },
      { key: "fan", color: "#4ade80", max: 100, unit: "%" },
    ];

    const rightTags = [];
    for (const sp of specs) {
      if (!state.traces[sp.key]) continue;
      ctx.beginPath();
      let started = false;
      let firstX = pad.l;
      let lastX = pad.l;
      samples.forEach((pt, idx) => {
        const val = pt[sp.key];
        if (val === null || val === undefined) return;
        const x = pad.l + (idx / Math.max(1, samples.length - 1)) * pw;
        const y = pad.t + ph - Math.max(0, Math.min(1, val / sp.max)) * ph;
        if (!started) { ctx.moveTo(x, y); firstX = x; started = true; } else ctx.lineTo(x, y);
        lastX = x;
      });
      if (!started) continue;
      ctx.strokeStyle = sp.color;
      ctx.lineWidth = 2;
      ctx.stroke();

      ctx.lineTo(lastX, pad.t + ph);
      ctx.lineTo(firstX, pad.t + ph);
      ctx.closePath();
      const g = ctx.createLinearGradient(0, pad.t, 0, pad.t + ph);
      g.addColorStop(0, sp.color + "26");
      g.addColorStop(1, sp.color + "00");
      ctx.fillStyle = g;
      ctx.fill();

      const lastVal = samples[samples.length - 1]?.[sp.key];
      if (lastVal !== null && lastVal !== undefined) {
        const ly = pad.t + ph - Math.max(0, Math.min(1, lastVal / sp.max)) * ph;
        rightTags.push({ y: Math.max(pad.t + 10, Math.min(pad.t + ph - 2, ly + 3)), color: sp.color, text: `${fmt(lastVal, 0)}${sp.unit}` });
      }
    }
    // De-overlap right-edge trace readout tags so idle 0% / 3W labels stay crisp.
    rightTags.sort((a, b) => a.y - b.y);
    for (let i = 1; i < rightTags.length; i++) {
      if (rightTags[i].y - rightTags[i - 1].y < 13) rightTags[i].y = rightTags[i - 1].y + 13;
    }
    for (let i = rightTags.length - 2; i >= 0; i--) {
      if (rightTags[i + 1].y > pad.t + ph) rightTags[i + 1].y = pad.t + ph;
      if (rightTags[i + 1].y - rightTags[i].y < 13) rightTags[i].y = rightTags[i + 1].y - 13;
    }
    ctx.font = "600 10.5px JetBrains Mono, monospace";
    for (const tag of rightTags) {
      ctx.fillStyle = tag.color;
      ctx.fillText(tag.text, pad.l + pw + 7, tag.y);
    }

    // Hover crosshair + tooltip
    const tip = $("#scope-tooltip");
    if (state.hoverIdx !== null && samples[state.hoverIdx]) {
      const idx = state.hoverIdx;
      const pt = samples[idx];
      const x = pad.l + (idx / Math.max(1, samples.length - 1)) * pw;
      ctx.strokeStyle = "rgba(255,255,255,0.28)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, pad.t);
      ctx.lineTo(x, pad.t + ph);
      ctx.stroke();

      for (const sp of specs) {
        if (!state.traces[sp.key] || pt[sp.key] === null || pt[sp.key] === undefined) continue;
        const y = pad.t + ph - Math.max(0, Math.min(1, pt[sp.key] / sp.max)) * ph;
        ctx.beginPath();
        ctx.arc(x, y, 3.8, 0, Math.PI * 2);
        ctx.fillStyle = sp.color;
        ctx.fill();
        ctx.strokeStyle = "#080b11";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      const tStr = new Date(pt.ts * 1000).toTimeString().slice(0, 8);
      tip.innerHTML = `
        <div style="color:#9aa5b8;margin-bottom:2px">${tStr}</div>
        <div><span style="color:#ff6a00">TEMP</span> ${fmt(pt.temp, 1)} °C</div>
        <div><span style="color:#fbbf24">PWR </span> ${fmt(pt.power, 1)} W</div>
        <div><span style="color:#38bdf8">BUSY</span> ${fmt(pt.busy, 0)} %</div>
        <div><span style="color:#4ade80">FAN </span> ${fmt(pt.fan, 0)} %</div>
      `;
      tip.classList.remove("hidden");
      const leftPx = x + 14 + 140 > w ? Math.max(8, x - 148) : x + 14;
      tip.style.left = `${leftPx}px`;
    } else {
      tip.classList.add("hidden");
    }
  }

  function syncTuningControlsFromState() {
    const gid = state.selectedGpu;
    const g = state.gpus.find((x) => x.id === gid);
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    if (!g) return;

    const pMin = lim?.power_cap_w?.min ?? 210;
    const pMax = Math.min(400, lim?.power_cap_w?.max ?? 330);
    const pDef = lim?.power_cap_w?.default ?? 300;
    const pCur = s?.power_cap_w ?? pDef;
    const sp = $("#slider-power");
    sp.min = String(pMin);
    sp.max = String(pMax);
    sp.value = String(Math.round(pCur));
    $("#lbl-power").textContent = `${Math.round(pCur)} W`;
    $("#tick-power-min").textContent = `${Math.round(pMin)} W`;
    $("#tick-power-def").textContent = `Default ${Math.round(pDef)} W`;
    $("#tick-power-max").textContent = `${Math.round(pMax)} W (Hard cap 400 W)`;

    const vMin = lim?.voltage_offset_mv?.min ?? -200;
    const vMax = lim?.voltage_offset_mv?.max ?? 0;
    const vCur = s?.voltage_offset_mv ?? 0;
    const sv = $("#slider-volt");
    sv.min = String(vMin);
    sv.max = String(vMax);
    sv.value = String(vCur);
    $("#lbl-volt").textContent = `${vCur} mV`;
    $("#tick-volt-min").textContent = `${vMin} mV`;
    $("#tick-volt-max").textContent = `${vMax} mV`;

    const cMin = lim?.clock_offset_mhz?.min ?? -500;
    const cMax = lim?.clock_offset_mhz?.max ?? 1000;
    const cCur = s?.clock_offset_mhz ?? 0;
    const sc = $("#slider-clock");
    sc.min = String(cMin);
    sc.max = String(cMax);
    sc.value = String(cCur);
    $("#lbl-clock").textContent = `${cCur >= 0 ? "+" : ""}${cCur} MHz`;
    $("#tick-clock-min").textContent = `${cMin} MHz`;
    $("#tick-clock-max").textContent = `+${cMax} MHz`;

    if (s?.fan?.mode) state.fanMode = s.fan.mode;
    if (Array.isArray(s?.fan?.curve) && s.fan.curve.length >= 2) {
      state.fanPoints = s.fan.curve.map((pt) => [Number(pt[0]), Number(pt[1])]);
    }
  }

  function renderTuningMeta() {
    const gid = state.selectedGpu;
    const g = state.gpus.find((x) => x.id === gid);
    const s = state.gpuStates[gid];
    const banner = $("#tuning-banner");
    const canWrite = state.writable && g?.supports?.power_cap !== false;
    banner.className = `safety-banner ${canWrite ? "writable" : "readonly"}`;
    if (canWrite) {
      $("#tuning-banner-title").textContent = "Transactional Write Path Active (Sandbox / Daemon)";
      $("#tuning-banner-desc").textContent = `Target: ${g?.name} (${gid}). Every change verifies readback or rolls back automatically.`;
    } else if (!state.writable) {
      $("#tuning-banner-title").textContent = "Read-Only Live Hardware Guard Active";
      $("#tuning-banner-desc").textContent = "Real /sys mutations are blocked while lactd.service manages hardware. Launch with --mock to test interactive tuning.";
    } else {
      $("#tuning-banner-title").textContent = "Read-Only iGPU Selected";
      $("#tuning-banner-desc").textContent = `${g?.name} does not expose overdrive or power1_cap controls.`;
    }
    $("#tuning-gpu-subtitle").textContent = g ? `${g.name} · ${g.id} · ${g.card || ""}` : "";
    const rb = $("#tuning-readback-badge");
    rb.textContent = s?.verified_at ? `VERIFIED · ${s.stock ? "STOCK" : "TUNED"}` : "LIVE READ";
    rb.className = `verify-pill ${s?.verified_at ? "ok" : ""}`;

    renderProfiles();
  }

  function renderProfiles() {
    const list = $("#profile-list");
    const curState = state.gpuStates[state.selectedGpu];
    $("#profile-count").textContent = String(state.profiles.length);
    list.innerHTML = "";
    for (const p of state.profiles) {
      const isActive = curState?.profile === p.name;
      const item = document.createElement("div");
      item.className = `profile-item ${isActive ? "active" : ""}`;
      item.innerHTML = `
        <div class="profile-meta">
          <div class="profile-name-row">
            <span>${p.name}</span>
            <span class="verify-pill ${isActive ? "ok" : ""}">${isActive ? "ACTIVE" : (p.source || "user").toUpperCase()}</span>
          </div>
          <div class="profile-desc">${p.description || "Custom tuning profile"}</div>
          <div class="profile-specs">
            ${p.power_cap_w != null ? `<span class="spec-tag">${p.power_cap_w}W</span>` : ""}
            ${p.voltage_offset_mv != null ? `<span class="spec-tag">${p.voltage_offset_mv}mV</span>` : ""}
            ${p.clock_offset_mhz != null ? `<span class="spec-tag">${p.clock_offset_mhz >= 0 ? "+" : ""}${p.clock_offset_mhz}MHz</span>` : ""}
          </div>
        </div>
        <div class="profile-btns">
          <button class="btn btn-primary btn-sm" data-apply-prof="${p.name}">Apply</button>
          ${p.source !== "builtin" ? `<button class="btn btn-danger btn-sm" data-del-prof="${p.name}">Del</button>` : ""}
        </div>
      `;
      list.appendChild(item);
    }

    $$("[data-apply-prof]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await rpc("apply_profile", { gpu: state.selectedGpu, name: btn.dataset.applyProf });
          toast(`Applied profile "${btn.dataset.applyProf}"`);
          await refreshBootstrap(false);
        } catch (e) { toast(e.message, "err"); }
      });
    });
    $$("[data-del-prof]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await rpc("delete_profile", { name: btn.dataset.delProf });
          toast(`Deleted profile "${btn.dataset.delProf}"`);
          await refreshBootstrap(false);
        } catch (e) { toast(e.message, "err"); }
      });
    });
  }

  /* Interactive SVG Fan Curve Editor */
  const FAN_PAD = { l: 50, r: 24, t: 20, b: 36 };
  const FAN_W = 680;
  const FAN_H = 340;
  const FAN_PW = FAN_W - FAN_PAD.l - FAN_PAD.r;
  const FAN_PH = FAN_H - FAN_PAD.t - FAN_PAD.b;
  const tempToX = (t) => FAN_PAD.l + ((t - 20) / 80) * FAN_PW;
  const pwmToY = (p) => FAN_PAD.t + (1 - p / 100) * FAN_PH;
  const xToTemp = (x) => Math.round(Math.max(20, Math.min(100, 20 + ((x - FAN_PAD.l) / FAN_PW) * 80)));
  const yToPwm = (y) => Math.round(Math.max(0, Math.min(100, (1 - (y - FAN_PAD.t) / FAN_PH) * 100)));

  function renderFanEditor() {
    $$("#fan-mode-segs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.fmode === state.fanMode));
    $("#fan-manual-bar").classList.toggle("hidden", state.fanMode !== "manual");

    const svg = $("#fan-svg");
    const pts = state.fanPoints;
    const t = state.telemetry[state.selectedGpu];
    const liveTemp = t?.awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null;
    const livePwm = t?.awake ? (t.fan_pwm_pct ?? null) : null;

    let grid = "";
    for (let temp = 20; temp <= 100; temp += 10) {
      const x = tempToX(temp);
      grid += `<line x1="${x}" y1="${FAN_PAD.t}" x2="${x}" y2="${FAN_PAD.t + FAN_PH}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3 4"/>`;
      grid += `<text x="${x}" y="${FAN_H - 12}" text-anchor="middle" fill="#667389" font-family="JetBrains Mono,monospace" font-size="11">${temp}°C</text>`;
    }
    for (let pwm = 0; pwm <= 100; pwm += 25) {
      const y = pwmToY(pwm);
      grid += `<line x1="${FAN_PAD.l}" y1="${y}" x2="${FAN_PAD.l + FAN_PW}" y2="${y}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3 4"/>`;
      grid += `<text x="${FAN_PAD.l - 10}" y="${y + 4}" text-anchor="end" fill="#667389" font-family="JetBrains Mono,monospace" font-size="11">${pwm}%</text>`;
    }

    // Safety emergency shaded zone >= 90°C (label at bottom so knot 5 at 92°C/100% never overlaps)
    const emX = tempToX(90);
    const emRect = `<rect x="${emX}" y="${FAN_PAD.t}" width="${FAN_PAD.l + FAN_PW - emX}" height="${FAN_PH}" fill="rgba(248,113,113,0.09)"/>
      <text x="${emX + 5}" y="${FAN_PAD.t + FAN_PH - 10}" fill="#f87171" font-family="JetBrains Mono,monospace" font-size="9.5" font-weight="600">EMERG ≥90°C</text>`;

    const polyPts = pts.map(([tp, pw]) => `${tempToX(tp)},${pwmToY(pw)}`).join(" ");
    const areaPts = `${tempToX(pts[0][0])},${pwmToY(0)} ${polyPts} ${tempToX(pts[pts.length - 1][0])},${pwmToY(0)}`;

    let liveMarker = "";
    if (liveTemp !== null && livePwm !== null) {
      const lx = tempToX(Math.max(20, Math.min(100, liveTemp)));
      const ly = pwmToY(Math.max(0, Math.min(100, livePwm)));
      liveMarker = `
        <line x1="${lx}" y1="${FAN_PAD.t}" x2="${lx}" y2="${FAN_PAD.t + FAN_PH}" stroke="rgba(74,222,128,0.45)" stroke-dasharray="4 3"/>
        <line x1="${FAN_PAD.l}" y1="${ly}" x2="${FAN_PAD.l + FAN_PW}" y2="${ly}" stroke="rgba(74,222,128,0.45)" stroke-dasharray="4 3"/>
        <circle cx="${lx}" cy="${ly}" r="6" fill="rgba(74,222,128,0.22)" stroke="#4ade80" stroke-width="2"/>
        <text x="${lx + 10}" y="${ly - 8}" fill="#4ade80" font-family="JetBrains Mono,monospace" font-size="11">LIVE ${fmt(liveTemp,0)}°C · ${fmt(livePwm,0)}%</text>
      `;
    }

    const knots = pts.map(([tp, pw], idx) => {
      const cx = tempToX(tp);
      const cy = pwmToY(pw);
      return `<g class="fan-knot" data-knot="${idx}" style="cursor:grab">
        <circle cx="${cx}" cy="${cy}" r="12" fill="rgba(255,106,0,0.14)"/>
        <circle cx="${cx}" cy="${cy}" r="6.5" fill="#ff6a00" stroke="#fff3e6" stroke-width="2"/>
      </g>`;
    }).join("");

    svg.innerHTML = `
      <defs>
        <linearGradient id="fanFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#ff6a00" stop-opacity="0.32"/>
          <stop offset="100%" stop-color="#ff6a00" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      ${emRect}
      ${grid}
      <polygon points="${areaPts}" fill="url(#fanFill)"/>
      <polyline points="${polyPts}" fill="none" stroke="#ff6a00" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>
      ${liveMarker}
      ${knots}
    `;

    const tbl = $("#knot-table");
    tbl.innerHTML = pts.map(([tp, pw], i) => `<div class="knot-row"><span>Point ${i + 1}</span><strong>${tp}°C → ${pw}%</strong></div>`).join("");
  }

  function renderHardwareMatrix() {
    const grid = $("#hw-grid");
    grid.innerHTML = "";
    for (const g of state.gpus) {
      const lim = state.limits[g.id];
      const st = state.gpuStates[g.id];
      const sup = g.supports || {};
      const card = document.createElement("article");
      card.className = "panel";
      card.innerHTML = `
        <div class="panel-head">
          <div>
            <h2 class="panel-title">${g.name}</h2>
            <p class="panel-sub">${g.id} · ${g.card || "drm"} · ${g.is_igpu ? "Integrated APU" : "Discrete GPU"}</p>
          </div>
          <span class="verify-pill ${st?.runtime_pm?.status === "active" ? "ok" : ""}">${(st?.runtime_pm?.status || "unknown").toUpperCase()}</span>
        </div>
        <div class="metric-rows">
          <div class="mrow"><span>Vendor / Device</span><strong>${g.vendor_id} / ${g.device_id}</strong></div>
          <div class="mrow"><span>Driver</span><strong>${g.driver}</strong></div>
          <div class="mrow"><span>VRAM Total</span><strong>${g.vram_mb != null ? `${(g.vram_mb / 1024).toFixed(1)} GiB (${g.vram_mb} MiB)` : "--"}</strong></div>
          <div class="mrow"><span>Power Cap Envelope</span><strong>${lim?.power_cap_w?.min != null ? `${lim.power_cap_w.min}–${lim.power_cap_w.max} W (def ${lim.power_cap_w.default ?? "--"} W)` : "Not exposed"}</strong></div>
          <div class="mrow"><span>Voltage Offset Range</span><strong>${lim?.voltage_offset_mv?.min != null ? `${lim.voltage_offset_mv.min} .. ${lim.voltage_offset_mv.max} mV` : "Not exposed"}</strong></div>
          <div class="mrow"><span>Clock Offset Range</span><strong>${lim?.clock_offset_mhz?.min != null ? `${lim.clock_offset_mhz.min} .. +${lim.clock_offset_mhz.max} MHz` : "Not exposed"}</strong></div>
          <div class="mrow"><span>Runtime PM Control</span><strong>${st?.runtime_pm?.control || "--"}</strong></div>
        </div>
        <div class="cap-grid">
          <span class="cap-pill ${sup.power_cap ? "yes" : ""}">power1_cap</span>
          <span class="cap-pill ${sup.voltage_offset ? "yes" : ""}">voltage_offset</span>
          <span class="cap-pill ${sup.clock_offset ? "yes" : ""}">clock_offset</span>
          <span class="cap-pill ${sup.fan_control ? "yes" : ""}">fan_control</span>
          <span class="cap-pill ${sup.runtime_pm ? "yes" : ""}">runtime_pm</span>
        </div>
      `;
      grid.appendChild(card);
    }
  }

  function renderDiagnostics() {
    const d = state.daemonStatus || {};
    const grid = $("#diag-kpi-grid");
    const items = [
      ["Mode", state.mode.toUpperCase()],
      ["Driver", d.driver || "--"],
      ["Uptime", d.uptime_s != null ? `${fmt(d.uptime_s, 1)} s` : "--"],
      ["Live Streams", String(d.connections ?? 0)],
      ["Sibling: lactd", state.siblings.lactd ? "ACTIVE (RO)" : "Inactive"],
      ["Watchdog", d.watchdog?.armed ? "ARMED" : "Standby"],
    ];
    grid.innerHTML = items.map(([k, v]) => `<div class="kpi-card"><div class="kpi-label">${k}</div><div class="kpi-val">${v}</div></div>`).join("");
    renderEventLog();
  }

  function renderEventLog() {
    const el = $("#event-log");
    if (!el) return;
    el.innerHTML = state.events.map((e) => `<div class="ev-line"><span class="ev-ts">${e.ts}</span><span class="ev-tag ${e.kind}">${e.tag}</span><span>${e.text}</span></div>`).join("");
  }

  function renderTopMeta() {
    const mb = $("#mode-badge");
    if (state.mode === "mock" || state.mode === "daemon_mock") {
      mb.textContent = "MOCK SANDBOX";
      mb.className = "mode-badge mock";
      $("#btn-mock-load").classList.remove("hidden");
    } else if (state.mode === "daemon_live") {
      mb.textContent = "DAEMON · LIVE RO";
      mb.className = "mode-badge live";
      $("#btn-mock-load").classList.add("hidden");
    } else {
      mb.textContent = "LIVE SYSFS · RO";
      mb.className = "mode-badge live";
      $("#btn-mock-load").classList.add("hidden");
    }
    $("#lactd-pill").classList.toggle("hidden", !state.siblings.lactd);
  }

  function renderAll() {
    renderTopMeta();
    renderGpuSwitcher();
    renderTelemetry();
    renderTuningMeta();
    if (state.activePage === "fan") renderFanEditor();
    if (state.activePage === "hardware") renderHardwareMatrix();
    if (state.activePage === "daemon") renderDiagnostics();
  }

  async function refreshBootstrap(seedHistory = true) {
    const res = await fetch("/api/bootstrap");
    const data = await res.json();
    state.mode = data.mode || "live_ro";
    state.writable = Boolean(data.writable);
    state.socket = data.socket;
    state.siblings = data.siblings || { lactd: false, r9700_tunerd: false };
    state.gpus = data.gpus || [];
    state.limits = data.limits || {};
    state.gpuStates = data.states || {};
    state.telemetry = data.telemetry || {};
    state.profiles = data.profiles || [];
    state.daemonStatus = data.daemon_status || {};
    if (!state.selectedGpu && state.gpus.length > 0) {
      state.selectedGpu = state.gpus[0].id;
    }
    const selTel = state.selectedGpu ? state.telemetry[state.selectedGpu] : null;
    if (state.writable && selTel && typeof selTel.busy_pct === "number") {
      state.mockLoadOn = selTel.busy_pct >= 50;
      $("#btn-mock-load").classList.toggle("active", state.mockLoadOn);
      $("#mock-load-text").textContent = state.mockLoadOn ? "Sim Load: 85%" : "Sim Load: Off";
    }
    if (seedHistory) {
      for (const [gid, t] of Object.entries(state.telemetry)) {
        if (t) pushHistory(gid, t);
      }
    }
    syncTuningControlsFromState();
    renderAll();
  }

  function connectStream() {
    const es = new EventSource("/api/stream");
    es.addEventListener("snapshot", (ev) => {
      $("#stream-dot").className = state.frozen ? "pulse-dot paused" : "pulse-dot";
      $("#stream-label").textContent = state.frozen ? "STREAM PAUSED" : "SSE 2.0 Hz · LIVE";
      if (state.frozen) return;
      try {
        const snap = JSON.parse(ev.data);
        if (snap.daemon_status) state.daemonStatus = snap.daemon_status;
        if (snap.states) state.gpuStates = { ...state.gpuStates, ...snap.states };
        if (snap.telemetry) {
          state.telemetry = { ...state.telemetry, ...snap.telemetry };
          for (const [gid, t] of Object.entries(snap.telemetry)) {
            if (t) pushHistory(gid, t);
          }
        }
        renderGpuSwitcher();
        renderTelemetry();
        if (state.activePage === "fan") renderFanEditor();
        if (state.activePage === "daemon") renderDiagnostics();
      } catch (e) {
        pushLog("PARSE", String(e), "err");
      }
    });
    es.onerror = () => {
      $("#stream-dot").className = "pulse-dot offline";
      $("#stream-label").textContent = "RECONNECTING…";
    };
  }

  function wireEvents() {
    $$(".nav-item").forEach((b) => b.addEventListener("click", () => setPage(b.dataset.page)));

    $("#btn-freeze").addEventListener("click", () => {
      state.frozen = !state.frozen;
      $("#freeze-text").textContent = state.frozen ? "Paused" : "Live";
      $("#btn-freeze").classList.toggle("active", state.frozen);
      $("#stream-dot").className = state.frozen ? "pulse-dot paused" : "pulse-dot";
      $("#stream-label").textContent = state.frozen ? "STREAM PAUSED" : "SSE 2.0 Hz · LIVE";
    });

    $("#btn-mock-load").addEventListener("click", async () => {
      if (!state.selectedGpu) return;
      state.mockLoadOn = !state.mockLoadOn;
      try {
        await rpc("mock_load", { gpu: state.selectedGpu, pinned: state.mockLoadOn });
        $("#btn-mock-load").classList.toggle("active", state.mockLoadOn);
        $("#mock-load-text").textContent = state.mockLoadOn ? "Sim Load: 85%" : "Sim Load: Off";
        toast(state.mockLoadOn ? "Simulated 85% inference workload pinned" : "Simulated workload released");
      } catch (e) {
        state.mockLoadOn = !state.mockLoadOn;
        toast(e.message, "err");
      }
    });

    // Oscilloscope toggles & hover crosshair
    $$(".trace-chip").forEach((b) => {
      b.addEventListener("click", () => {
        const k = b.dataset.trace;
        state.traces[k] = !state.traces[k];
        b.classList.toggle("active", state.traces[k]);
        drawScope();
      });
    });
    $$("#window-segs .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.windowSamples = Number(b.dataset.win);
        $$("#window-segs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
        drawScope();
      });
    });
    const sc = $("#scope-canvas");
    sc.addEventListener("mousemove", (ev) => {
      const rect = sc.getBoundingClientRect();
      const samples = ((state.selectedGpu && state.history[state.selectedGpu]) || []).slice(-state.windowSamples);
      if (samples.length < 2) return;
      const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left - 44) / Math.max(1, rect.width - 60)));
      state.hoverIdx = Math.round(frac * (samples.length - 1));
      drawScope();
    });
    sc.addEventListener("mouseleave", () => { state.hoverIdx = null; drawScope(); });

    // Sliders & Steppers
    $("#slider-power").addEventListener("input", (e) => { $("#lbl-power").textContent = `${e.target.value} W`; });
    $("#slider-volt").addEventListener("input", (e) => { $("#lbl-volt").textContent = `${e.target.value} mV`; });
    $("#slider-clock").addEventListener("input", (e) => {
      const v = Number(e.target.value);
      $("#lbl-clock").textContent = `${v >= 0 ? "+" : ""}${v} MHz`;
    });

    $$(".step-btn").forEach((b) => {
      b.addEventListener("click", () => {
        const map = { power: "#slider-power", volt: "#slider-volt", clock: "#slider-clock" };
        const inp = $(map[b.dataset.step]);
        const next = Math.max(Number(inp.min), Math.min(Number(inp.max), Number(inp.value) + Number(b.dataset.delta)));
        inp.value = String(next);
        inp.dispatchEvent(new Event("input"));
      });
    });
    $$("#power-presets .qchip").forEach((b) => {
      b.addEventListener("click", () => {
        const inp = $("#slider-power");
        const v = Math.max(Number(inp.min), Math.min(Number(inp.max), Number(b.dataset.watts)));
        inp.value = String(v);
        inp.dispatchEvent(new Event("input"));
      });
    });

    $("#btn-apply-power").addEventListener("click", async () => {
      const w = Number($("#slider-power").value);
      try {
        const r = await rpc("set_power_cap", { gpu: state.selectedGpu, watts: w });
        toast(`Power cap verified at ${r.readback_power_w ?? w} W`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-apply-volt").addEventListener("click", async () => {
      const mv = Number($("#slider-volt").value);
      try {
        await rpc("set_voltage_offset", { gpu: state.selectedGpu, mv });
        toast(`Voltage offset verified at ${mv} mV`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-apply-clock").addEventListener("click", async () => {
      const mhz = Number($("#slider-clock").value);
      try {
        await rpc("set_clock_offset", { gpu: state.selectedGpu, mhz });
        toast(`Clock offset verified at ${mhz >= 0 ? "+" : ""}${mhz} MHz`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-reset-defaults").addEventListener("click", async () => {
      try {
        await rpc("reset_defaults", { gpu: state.selectedGpu });
        toast("Reset GPU tuning to factory defaults");
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });

    $("#form-save-profile").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = $("#prof-name").value.trim();
      const description = $("#prof-desc").value.trim();
      if (!name) return;
      try {
        await rpc("save_profile", {
          profile: {
            name,
            description,
            power_cap_w: Number($("#slider-power").value),
            voltage_offset_mv: Number($("#slider-volt").value),
            clock_offset_mhz: Number($("#slider-clock").value),
            source: "user",
          },
        });
        $("#prof-name").value = "";
        $("#prof-desc").value = "";
        toast(`Saved profile "${name}"`);
        await refreshBootstrap(false);
      } catch (err) { toast(err.message, "err"); }
    });

    // Fan Studio interactions
    $$("#fan-mode-segs .seg-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        state.fanMode = b.dataset.fmode;
        renderFanEditor();
        if (state.writable) {
          try {
            await rpc("set_fan_mode", { gpu: state.selectedGpu, mode: state.fanMode });
            toast(`Fan mode set to ${state.fanMode}`);
          } catch (e) { toast(e.message, "err"); }
        }
      });
    });
    $("#slider-fan-pwm").addEventListener("input", (e) => { $("#lbl-fan-pwm").textContent = `${e.target.value}%`; });
    $("#btn-apply-manual-fan").addEventListener("click", async () => {
      const pwm = Number($("#slider-fan-pwm").value);
      try {
        await rpc("set_fan_mode", { gpu: state.selectedGpu, mode: "manual", pwm_pct: pwm });
        toast(`Manual fan duty verified at ${pwm}%`);
      } catch (e) { toast(e.message, "err"); }
    });

    const presets = {
      silent: [[35, 18], [55, 32], [72, 52], [85, 78], [92, 100]],
      balanced: [[35, 25], [55, 45], [72, 70], [85, 92], [92, 100]],
      aggressive: [[30, 35], [50, 58], [68, 82], [80, 96], [90, 100]],
    };
    $$("[data-fpreset]").forEach((b) => {
      b.addEventListener("click", () => {
        state.fanPoints = presets[b.dataset.fpreset].map((p) => [...p]);
        state.fanMode = "curve";
        renderFanEditor();
      });
    });
    $("#btn-commit-curve").addEventListener("click", async () => {
      try {
        await rpc("set_fan_curve", { gpu: state.selectedGpu, curve: state.fanPoints });
        state.fanMode = "curve";
        toast(`Committed ${state.fanPoints.length}-point fan curve`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });

    // Pointer drag on SVG knots
    const svg = $("#fan-svg");
    svg.addEventListener("pointerdown", (ev) => {
      const g = ev.target.closest(".fan-knot");
      if (!g) return;
      state.dragKnot = Number(g.dataset.knot);
      svg.setPointerCapture(ev.pointerId);
    });
    svg.addEventListener("pointermove", (ev) => {
      if (state.dragKnot === null) return;
      const rect = svg.getBoundingClientRect();
      const sx = ((ev.clientX - rect.left) / rect.width) * FAN_W;
      const sy = ((ev.clientY - rect.top) / rect.height) * FAN_H;
      const idx = state.dragKnot;
      const prevT = idx > 0 ? state.fanPoints[idx - 1][0] + 3 : 20;
      const nextT = idx < state.fanPoints.length - 1 ? state.fanPoints[idx + 1][0] - 3 : 98;
      const nt = Math.max(prevT, Math.min(nextT, xToTemp(sx)));
      const np = yToPwm(sy);
      state.fanPoints[idx] = [nt, np];
      renderFanEditor();
      const tip = $("#curve-drag-tip");
      tip.textContent = `${nt}°C → ${np}%`;
      tip.style.left = `${Math.min(rect.width - 96, Math.max(8, ev.clientX - rect.left + 12))}px`;
      tip.style.top = `${Math.max(8, ev.clientY - rect.top - 30)}px`;
      tip.classList.remove("hidden");
    });
    const endDrag = () => {
      if (state.dragKnot !== null) {
        state.dragKnot = null;
        $("#curve-drag-tip").classList.add("hidden");
      }
    };
    svg.addEventListener("pointerup", endDrag);
    svg.addEventListener("pointercancel", endDrag);

    // Daemon RPC console
    $$("#rpc-presets .qchip").forEach((b) => {
      b.addEventListener("click", () => {
        const m = b.dataset.rpc;
        $("#rpc-method").value = m;
        const needsGpu = ["get_limits", "get_state", "get_telemetry"].includes(m);
        $("#rpc-params").value = needsGpu && state.selectedGpu ? JSON.stringify({ gpu: state.selectedGpu }) : "{}";
      });
    });
    $("#form-rpc").addEventListener("submit", async (e) => {
      e.preventDefault();
      const m = $("#rpc-method").value.trim();
      let p = {};
      try { p = JSON.parse($("#rpc-params").value || "{}"); } catch { toast("Invalid JSON params", "err"); return; }
      try {
        const r = await rpc(m, p);
        $("#rpc-output").textContent = JSON.stringify(r, null, 2);
      } catch (err) {
        $("#rpc-output").textContent = `ERROR: ${err.message}`;
      }
    });
    $("#btn-clear-log").addEventListener("click", () => { state.events = []; renderEventLog(); });

    // Shortcuts modal + global hotkeys
    const modal = $("#shortcuts-modal");
    $("#btn-shortcuts").addEventListener("click", () => modal.classList.remove("hidden"));
    $("#btn-close-modal").addEventListener("click", () => modal.classList.add("hidden"));
    modal.addEventListener("click", (e) => { if (e.target === modal) modal.classList.add("hidden"); });

    window.addEventListener("keydown", (ev) => {
      if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
      if (ev.key === "Escape") { modal.classList.add("hidden"); return; }
      if (ev.key === "?") { modal.classList.toggle("hidden"); return; }
      const pages = ["telemetry", "tuning", "fan", "hardware", "daemon"];
      if (ev.key >= "1" && ev.key <= "5") { setPage(pages[Number(ev.key) - 1]); return; }
      if (ev.key === "Tab" && state.gpus.length > 1) {
        ev.preventDefault();
        const cur = state.gpus.findIndex((g) => g.id === state.selectedGpu);
        selectGpu(state.gpus[(cur + 1) % state.gpus.length].id);
        return;
      }
      if (ev.key === " ") { ev.preventDefault(); $("#btn-freeze").click(); return; }
      if ((ev.key === "l" || ev.key === "L") && !$("#btn-mock-load").classList.contains("hidden")) {
        $("#btn-mock-load").click();
      }
    });

    window.addEventListener("resize", () => {
      if (state.activePage === "telemetry") renderTelemetry();
    });
  }

  async function boot() {
    wireEvents();
    try {
      await refreshBootstrap(true);
      pushLog("BOOT", `Connected in ${state.mode} mode (${state.gpus.length} GPU(s))`, "ok");
      connectStream();
    } catch (e) {
      toast(`Bootstrap failed: ${e.message}`, "err");
      pushLog("BOOT", String(e), "err");
    }
  }

  boot();
})();
