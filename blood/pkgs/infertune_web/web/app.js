/* InferTune Forged Silicon Mission Deck — 60fps Animated Die + Vernier Faders + Multi-Lane Phosphor Scope + ⌘K */
(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  const state = {
    mode: "boot",
    writable: false,
    siblings: { lactd: false, r9700_tunerd: false },
    gpus: [],
    limits: {},
    gpuStates: {},
    telemetry: {},
    profiles: [],
    daemonStatus: {},
    selectedGpu: null,
    frozen: false,
    simLoadOn: false,
    laneMode: "split",
    windowSamples: 120,
    history: {},
    hoverIdx: null,
    // Draft fader values
    draft: { power: 300, volt: 0, clock: 0 },
    bounds: { pMin: 210, pMax: 330, vMin: -200, vMax: 0, cMin: -500, cMax: 1000 },
    fanMode: "auto",
    fanPoints: [[35, 25], [55, 45], [72, 70], [85, 92], [92, 100]],
    dragKnot: null,
    // 60fps animated spring targets for smooth rolling numerals & spinning fans
    anim: { junc: 38, power: 15, rpm: 1500, busy: 0, vramPct: 0, fanAngle: 0, flowPhase: 0 },
    events: [],
  };

  const MAX_HIST = 240;

  function fmt(v, d = 1, fb = "--") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return fb;
    return Number(v).toFixed(d);
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("#toast-stack").appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity 220ms"; setTimeout(() => el.remove(), 240); }, 3200);
  }

  function pushLog(tag, text, kind = "") {
    const ts = new Date().toTimeString().slice(0, 8);
    state.events.unshift({ ts, tag, text, kind });
    if (state.events.length > 50) state.events.pop();
    renderLog();
  }

  async function rpc(method, params = {}) {
    const res = await fetch("/api/rpc", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ method, params }),
    });
    const data = await res.json();
    if (!data.ok) {
      const msg = `[${data.error?.code ?? -1}] ${data.error?.message ?? "RPC failed"}`;
      pushLog("ERR", `${method} ${msg}`, "err");
      throw new Error(msg);
    }
    pushLog("OK", `${method} → ${JSON.stringify(data.result).slice(0, 72)}`, "ok");
    return data.result;
  }

  function pushHist(gid, t) {
    if (!state.history[gid]) state.history[gid] = [];
    const arr = state.history[gid];
    arr.push({
      ts: t.ts || Date.now() / 1000,
      temp: t.awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null,
      power: t.awake ? (t.power_w ?? null) : null,
      clk: t.awake ? (t.clock_mhz?.gfx ?? null) : null,
      busy: t.awake ? (t.busy_pct ?? null) : null,
      fan: t.awake ? (t.fan_pwm_pct ?? null) : null,
      rpm: t.awake ? (t.fan_rpm ?? null) : null,
    });
    if (arr.length > MAX_HIST) arr.shift();
  }

  /* =========================================================================
     1. 60FPS ANIMATED SILICON DIE BLUEPRINT + SPINNING FANS + ENERGY RAILS
     ========================================================================= */
  function drawSiliconBlueprint(dt) {
    const canvas = $("#silicon-canvas");
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    const dpr = window.devicePixelRatio || 1;
    const w = rect.width;
    const h = rect.height;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }

    const gid = state.selectedGpu;
    const g = state.gpus.find((x) => x.id === gid);
    const t = state.telemetry[gid];
    const s = state.gpuStates[gid];
    const awake = t ? t.awake !== false : false;

    const tgtJunc = awake ? (t?.temp_c?.junction ?? t?.temp_c?.edge ?? 35) : 28;
    const tgtPower = awake ? (t?.power_w ?? 5) : 0;
    const tgtRpm = awake ? (t?.fan_rpm ?? (g?.is_igpu ? 0 : 1200)) : 0;
    const tgtBusy = awake ? (t?.busy_pct ?? 0) : 0;
    const vUsed = awake ? (t?.vram_used_mb ?? 0) : 0;
    const vTot = g?.vram_mb || 1;
    const tgtVram = Math.min(1, vUsed / vTot);

    // Smooth exponential spring lerp at 60fps
    const k = Math.min(1, dt * 7);
    state.anim.junc += (tgtJunc - state.anim.junc) * k;
    state.anim.power += (tgtPower - state.anim.power) * k;
    state.anim.rpm += (tgtRpm - state.anim.rpm) * k;
    state.anim.busy += (tgtBusy - state.anim.busy) * k;
    state.anim.vramPct += (tgtVram - state.anim.vramPct) * k;

    // Spin fans proportionally to live RPM (visually legible angular speed)
    const omega = awake ? (state.anim.rpm > 50 ? 1.8 + (state.anim.rpm / 3200) * 11.5 : 0.35) : 0;
    state.anim.fanAngle = (state.anim.fanAngle + omega * dt) % (Math.PI * 2);
    const flowSpeed = awake ? (0.4 + Math.min(2.6, state.anim.power / 110)) : 0.05;
    state.anim.flowPhase = (state.anim.flowPhase + flowSpeed * dt) % 1;

    // Smoothly update overlaid hero digits without layout jitter
    if (awake) {
      $("#hero-junc").textContent = state.anim.junc.toFixed(1);
      $("#hero-power").textContent = state.anim.power.toFixed(1);
    } else {
      $("#hero-junc").textContent = "--";
      $("#hero-power").textContent = "--";
    }

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const cx = w * 0.5;
    const cy = h * 0.52;
    const radius = Math.min(w, h) * 0.31;

    // Thermal color gradient from live junction temp
    const tempNorm = Math.max(0, Math.min(1, (state.anim.junc - 30) / 65));
    const coreColor = tempNorm < 0.42
      ? `rgba(34, 211, 238, ${0.35 + tempNorm * 0.5})`
      : tempNorm < 0.78
      ? `rgba(255, 95, 15, ${0.42 + tempNorm * 0.45})`
      : `rgba(251, 113, 133, 0.85)`;
    const coreSolid = tempNorm < 0.42 ? "#22d3ee" : tempNorm < 0.78 ? "#ff5e0a" : "#fb7185";

    // Subtle PCB trace grid around die
    ctx.strokeStyle = "rgba(255, 255, 255, 0.045)";
    ctx.lineWidth = 1;
    const dieSize = radius * 0.92;
    for (let i = -3; i <= 3; i++) {
      const off = i * (dieSize * 0.24);
      // Left/right PCB power traces
      ctx.beginPath();
      ctx.moveTo(cx - radius * 1.48, cy + off);
      ctx.lineTo(cx - dieSize * 0.55, cy + off);
      ctx.moveTo(cx + dieSize * 0.55, cy + off);
      ctx.lineTo(cx + radius * 1.48, cy + off);
      ctx.stroke();
    }

    // Animated energy flow pulses along horizontal power rails
    if (awake) {
      const pCount = 4;
      for (let i = 0; i < pCount; i++) {
        const p = (state.anim.flowPhase + i / pCount) % 1;
        const lx = cx - radius * 1.45 + p * (radius * 1.45 - dieSize * 0.56);
        const rx = cx + radius * 1.45 - p * (radius * 1.45 - dieSize * 0.56);
        const railY = cy + ((i % 2 === 0 ? -1 : 1) * dieSize * 0.24);
        ctx.fillStyle = "#ff6a00";
        ctx.shadowColor = "#ff6a00";
        ctx.shadowBlur = 8;
        ctx.beginPath(); ctx.arc(lx, railY, 2.2, 0, Math.PI * 2); ctx.fill();
        ctx.beginPath(); ctx.arc(rx, railY, 2.2, 0, Math.PI * 2); ctx.fill();
        ctx.shadowBlur = 0;
      }
    }

    // Outer segmented VRAM Ring
    const ringR = radius * 1.06;
    const segments = 32;
    const filledSegs = Math.round(state.anim.vramPct * segments);
    for (let i = 0; i < segments; i++) {
      const a0 = -Math.PI / 2 + (i / segments) * Math.PI * 2 + 0.035;
      const a1 = -Math.PI / 2 + ((i + 1) / segments) * Math.PI * 2 - 0.035;
      ctx.beginPath();
      ctx.arc(cx, cy, ringR, a0, a1);
      ctx.lineWidth = 4.5;
      ctx.strokeStyle = i < filledSegs ? "#ff6a00" : "rgba(255,255,255,0.07)";
      ctx.stroke();
    }

    // Dual subtle spinning fan turbines flanking the die (dGPU) or single APU fan ring
    const drawTurbine = (fx, fy, fr) => {
      ctx.save();
      ctx.translate(fx, fy);
      ctx.strokeStyle = "rgba(255,255,255,0.1)";
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.arc(0, 0, fr, 0, Math.PI * 2); ctx.stroke();
      ctx.rotate(state.anim.fanAngle);
      const blades = 7;
      for (let b = 0; b < blades; b++) {
        ctx.rotate((Math.PI * 2) / blades);
        ctx.beginPath();
        ctx.moveTo(4, 0);
        ctx.quadraticCurveTo(fr * 0.55, -fr * 0.34, fr * 0.88, -fr * 0.06);
        ctx.strokeStyle = awake ? "rgba(149, 158, 174, 0.42)" : "rgba(149, 158, 174, 0.14)";
        ctx.lineWidth = 2.1;
        ctx.stroke();
      }
      ctx.beginPath(); ctx.arc(0, 0, 4, 0, Math.PI * 2);
      ctx.fillStyle = awake ? "#34d399" : "#586171";
      ctx.fill();
      ctx.restore();
    };
    const fanR = Math.min(24, radius * 0.26);
    if (!g?.is_igpu) {
      drawTurbine(cx - ringR - fanR * 0.95, cy, fanR);
      drawTurbine(cx + ringR + fanR * 0.95, cy, fanR);
    }

    // Thermal aura behind silicon package
    const glow = ctx.createRadialGradient(cx, cy, dieSize * 0.1, cx, cy, ringR * 0.96);
    glow.addColorStop(0, coreColor);
    glow.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(cx, cy, ringR * 0.96, 0, Math.PI * 2);
    ctx.fill();

    // Machined Silicon Substrate + Compute Units Grid
    const half = dieSize * 0.52;
    ctx.fillStyle = "#0a0d13";
    ctx.strokeStyle = coreSolid;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.roundRect(cx - half, cy - half, half * 2, half * 2, 10);
    ctx.fill();
    ctx.stroke();

    // Internal Compute Unit (CU) die tiles pulsing softly with GPU busy %
    const cols = 4;
    const rows = 4;
    const pad = 10;
    const cellW = (half * 2 - pad * 2 - (cols - 1) * 4) / cols;
    const cellH = (half * 2 - pad * 2 - (rows - 1) * 4) / rows;
    const activeCells = Math.round((state.anim.busy / 100) * (cols * rows));
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const idx = r * cols + c;
        const x = cx - half + pad + c * (cellW + 4);
        const y = cy - half + pad + r * (cellH + 4);
        const lit = awake && idx < Math.max(activeCells, state.anim.power > 20 ? 2 : 0);
        ctx.fillStyle = lit ? `${coreSolid}44` : "rgba(255,255,255,0.035)";
        ctx.strokeStyle = lit ? `${coreSolid}99` : "rgba(255,255,255,0.07)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.roundRect(x, y, cellW, cellH, 3);
        ctx.fill();
        ctx.stroke();
      }
    }

    // Center silicon etch badge
    ctx.fillStyle = "rgba(6,7,10,0.88)";
    ctx.beginPath();
    ctx.roundRect(cx - 38, cy - 15, 76, 30, 6);
    ctx.fill();
    ctx.strokeStyle = awake && state.anim.busy >= 20 ? `${coreSolid}66` : "rgba(255,255,255,0.14)";
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.fillStyle = "#f1f5f9";
    ctx.font = "700 10px JetBrains Mono, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(g?.is_igpu ? "GFX1151" : "GFX1201", cx, cy - 4);
    ctx.fillStyle = awake && state.anim.busy >= 20 ? coreSolid : "#64748b";
    ctx.font = "600 8.5px JetBrains Mono, monospace";
    ctx.fillText(awake ? `${Math.round(state.anim.busy)}% LOAD` : "D3COLD", cx, cy + 7);
  }

  let lastRaf = performance.now();
  function animLoop(now) {
    const dt = Math.min(0.1, (now - lastRaf) / 1000);
    lastRaf = now;
    drawSiliconBlueprint(dt);
    requestAnimationFrame(animLoop);
  }

  /* =========================================================================
     2. SYNCHRONIZED MULTI-LANE PHOSPHOR OSCILLOSCOPE (TRUE PHYSICAL UNITS!)
     ========================================================================= */
  function drawScope() {
    const canvas = $("#scope-canvas");
    const wrap = $("#scope-wrap");
    if (!canvas || !wrap) return;
    const w = wrap.clientWidth || 500;
    const h = wrap.clientHeight || 320;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const gid = state.selectedGpu;
    const samples = ((gid && state.history[gid]) || []).slice(-state.windowSamples);
    const lim = state.limits[gid];
    const pCapMax = lim?.power_cap_w?.max || 350;

    const lanes = [
      { key: "temp", label: "THERMAL", unit: "°C", color: "#ff5500", max: 105 },
      { key: "power", label: "POWER", unit: "W", color: "#fbbf24", max: pCapMax },
      { key: "clk", label: "SCLK", unit: "MHz", color: "#22d3ee", max: 3200 },
      { key: "fan", label: "FAN DUTY", unit: "%", color: "#34d399", max: 100 },
    ];

    const padL = 56;
    const padR = 54;
    const padT = 12;
    const padB = 24;
    const pw = Math.max(40, w - padL - padR);
    const ph = Math.max(60, h - padT - padB);

    // Time axis footer
    const winS = Math.round(state.windowSamples / 2);
    ctx.font = "10px JetBrains Mono, monospace";
    ctx.fillStyle = "#586171";
    ctx.textAlign = "left";
    ctx.fillText(`-${winS}s`, padL, h - 7);
    ctx.textAlign = "center";
    ctx.fillText(`-${Math.round(winS / 2)}s`, padL + pw * 0.5, h - 7);
    ctx.textAlign = "right";
    ctx.fillText("LIVE", padL + pw, h - 7);

    if (samples.length < 2) {
      ctx.fillStyle = "#586171";
      ctx.textAlign = "left";
      ctx.fillText("Acquiring live SSE telemetry frames…", padL + 8, padT + 24);
      return;
    }

    const drawSmoothTrace = (ptsXY, color, yBottom) => {
      if (ptsXY.length < 2) return;
      ctx.beginPath();
      ctx.moveTo(ptsXY[0][0], ptsXY[0][1]);
      for (let i = 1; i < ptsXY.length; i++) {
        const prev = ptsXY[i - 1];
        const cur = ptsXY[i];
        const mx = (prev[0] + cur[0]) * 0.5;
        ctx.quadraticCurveTo(prev[0], prev[1], mx, (prev[1] + cur[1]) * 0.5);
      }
      const last = ptsXY[ptsXY.length - 1];
      ctx.lineTo(last[0], last[1]);
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.shadowColor = color;
      ctx.shadowBlur = 7;
      ctx.stroke();
      ctx.shadowBlur = 0;

      ctx.lineTo(last[0], yBottom);
      ctx.lineTo(ptsXY[0][0], yBottom);
      ctx.closePath();
      const g = ctx.createLinearGradient(0, yBottom - 70, 0, yBottom);
      g.addColorStop(0, color + "28");
      g.addColorStop(1, color + "00");
      ctx.fillStyle = g;
      ctx.fill();
    };

    if (state.laneMode === "split") {
      const gap = 8;
      const laneH = (ph - gap * (lanes.length - 1)) / lanes.length;
      lanes.forEach((ln, li) => {
        const top = padT + li * (laneH + gap);
        const bot = top + laneH;
        // Subtle lane well
        ctx.fillStyle = "rgba(255,255,255,0.018)";
        ctx.beginPath();
        ctx.roundRect(padL, top, pw, laneH, 6);
        ctx.fill();
        ctx.strokeStyle = "rgba(255,255,255,0.055)";
        ctx.lineWidth = 1;
        ctx.stroke();

        // Mid dashed guide
        ctx.strokeStyle = "rgba(255,255,255,0.045)";
        ctx.setLineDash([2, 4]);
        ctx.beginPath(); ctx.moveTo(padL, top + laneH * 0.5); ctx.lineTo(padL + pw, top + laneH * 0.5); ctx.stroke();
        ctx.setLineDash([]);

        // Left lane label + scale
        ctx.fillStyle = ln.color;
        ctx.font = "700 9.5px JetBrains Mono, monospace";
        ctx.textAlign = "right";
        ctx.fillText(ln.label, padL - 7, top + 13);
        ctx.fillStyle = "#586171";
        ctx.font = "9.5px JetBrains Mono, monospace";
        ctx.fillText(`${Math.round(ln.max)}`, padL - 7, top + 25);
        ctx.fillText("0", padL - 7, bot - 4);

        const xy = [];
        samples.forEach((pt, idx) => {
          const v = pt[ln.key];
          if (v === null || v === undefined) return;
          const x = padL + (idx / Math.max(1, samples.length - 1)) * pw;
          const y = bot - 3 - Math.max(0, Math.min(1, v / ln.max)) * (laneH - 8);
          xy.push([x, y]);
        });
        drawSmoothTrace(xy, ln.color, bot - 1);

        // Live right-edge pill value
        const lastVal = samples[samples.length - 1]?.[ln.key];
        ctx.fillStyle = ln.color;
        ctx.font = "700 11px JetBrains Mono, monospace";
        ctx.textAlign = "left";
        ctx.fillText(lastVal != null ? `${Math.round(lastVal)}${ln.unit}` : "--", padL + pw + 6, top + laneH * 0.5 + 4);
      });
    } else {
      // Unified Normalized Overlay mode
      ctx.strokeStyle = "rgba(255,255,255,0.05)";
      ctx.setLineDash([3, 4]);
      for (let i = 0; i <= 4; i++) {
        const y = padT + (ph * i) / 4;
        ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
        ctx.fillStyle = "#586171"; ctx.textAlign = "right";
        ctx.fillText(`${100 - i * 25}%`, padL - 8, y + 3);
      }
      ctx.setLineDash([]);
      lanes.forEach((ln) => {
        const xy = [];
        samples.forEach((pt, idx) => {
          const v = pt[ln.key];
          if (v === null || v === undefined) return;
          const x = padL + (idx / Math.max(1, samples.length - 1)) * pw;
          const y = padT + ph - Math.max(0, Math.min(1, v / ln.max)) * ph;
          xy.push([x, y]);
        });
        drawSmoothTrace(xy, ln.color, padT + ph);
      });
    }

    // Linked vertical inspection cursor
    const hud = $("#scope-hud");
    if (state.hoverIdx !== null && samples[state.hoverIdx]) {
      const idx = state.hoverIdx;
      const pt = samples[idx];
      const x = padL + (idx / Math.max(1, samples.length - 1)) * pw;
      ctx.strokeStyle = "rgba(255,255,255,0.34)";
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();

      const tStr = new Date(pt.ts * 1000).toTimeString().slice(0, 8);
      hud.innerHTML = `
        <div style="color:#959eae;margin-bottom:2px">${tStr}</div>
        <div><span style="color:#ff5500">JUNC</span> ${fmt(pt.temp, 1)} °C</div>
        <div><span style="color:#fbbf24">PWR </span> ${fmt(pt.power, 1)} W</div>
        <div><span style="color:#22d3ee">SCLK</span> ${fmt(pt.clk, 0)} MHz</div>
        <div><span style="color:#34d399">FAN </span> ${fmt(pt.fan, 0)} % (${fmt(pt.rpm, 0)} rpm)</div>
      `;
      hud.classList.remove("hidden");
      hud.style.left = `${x + 150 > w ? Math.max(8, x - 154) : x + 12}px`;
    } else {
      hud.classList.add("hidden");
    }

    // Update Peak/Current ticker strip
    const peak = (k) => {
      const vals = samples.map((p) => p[k]).filter((v) => v !== null && v !== undefined);
      return vals.length ? Math.max(...vals) : null;
    };
    const last = samples[samples.length - 1];
    $("#st-temp").textContent = last?.temp != null ? `${fmt(last.temp, 1)}°C` : "--";
    $("#st-temp-pk").textContent = `pk ${fmt(peak("temp"), 1)}°C`;
    $("#st-pwr").textContent = last?.power != null ? `${fmt(last.power, 1)}W` : "--";
    $("#st-pwr-pk").textContent = `pk ${fmt(peak("power"), 1)}W`;
    $("#st-clk").textContent = last?.clk != null ? `${fmt(last.clk, 0)}MHz` : "--";
    $("#st-clk-pk").textContent = `pk ${fmt(peak("clk"), 0)}`;
    $("#st-fan").textContent = last?.rpm != null ? `${fmt(last.rpm, 0)}rpm` : "--";
    $("#st-fan-pk").textContent = `pk ${fmt(peak("fan"), 0)}%`;
  }

  /* =========================================================================
     3. CUSTOM MACHINED VERNIER FADERS (LIVE VALUE PULSES INSIDE CEILING!)
     ========================================================================= */
  function renderFaders() {
    const { pMin, pMax, vMin, vMax, cMin, cMax } = state.bounds;
    const pFrac = Math.max(0, Math.min(1, (state.draft.power - pMin) / Math.max(1, pMax - pMin)));
    const vFrac = Math.max(0, Math.min(1, (state.draft.volt - vMin) / Math.max(1, vMax - vMin)));
    const cFrac = Math.max(0, Math.min(1, (state.draft.clock - cMin) / Math.max(1, cMax - cMin)));

    $("#val-fader-power").textContent = `${Math.round(state.draft.power)} W`;
    $("#fill-power").style.width = `${(pFrac * 100).toFixed(1)}%`;
    $("#thumb-power").style.left = `${(pFrac * 100).toFixed(1)}%`;

    // Live draw bar inside Power Cap fader!
    const t = state.telemetry[state.selectedGpu];
    const liveW = t?.awake ? (t.power_w ?? 0) : 0;
    const liveFrac = Math.max(0, Math.min(1, (liveW - pMin) / Math.max(1, pMax - pMin)));
    const liveBar = $("#live-bar-power");
    liveBar.style.width = `${(liveFrac * 100).toFixed(1)}%`;
    liveBar.classList.toggle("zero", liveFrac <= 0.005);
    $("#fader-power-bounds").textContent = `${Math.round(pMin)}–${Math.round(pMax)} W · Live ${Math.round(liveW)} W`;

    $("#val-fader-volt").textContent = `${Math.round(state.draft.volt)} mV`;
    $("#fill-volt").style.width = `${(vFrac * 100).toFixed(1)}%`;
    $("#thumb-volt").style.left = `${(vFrac * 100).toFixed(1)}%`;
    $("#fader-volt-bounds").textContent = `${vMin} .. ${vMax} mV`;

    const c = Math.round(state.draft.clock);
    $("#val-fader-clock").textContent = `${c >= 0 ? "+" : ""}${c} MHz`;
    $("#fill-clock").style.width = `${(cFrac * 100).toFixed(1)}%`;
    $("#thumb-clock").style.left = `${(cFrac * 100).toFixed(1)}%`;
    $("#fader-clock-bounds").textContent = `${cMin} .. +${cMax} MHz`;
  }

  function wireVernier(trackId, key, step) {
    const el = $(trackId);
    const setFromClientX = (clientX) => {
      const r = el.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
      const [lo, hi] = key === "power" ? [state.bounds.pMin, state.bounds.pMax]
        : key === "volt" ? [state.bounds.vMin, state.bounds.vMax]
        : [state.bounds.cMin, state.bounds.cMax];
      const raw = lo + frac * (hi - lo);
      state.draft[key] = Math.max(lo, Math.min(hi, Math.round(raw / step) * step));
      renderFaders();
    };
    let active = false;
    el.addEventListener("pointerdown", (e) => { active = true; el.setPointerCapture(e.pointerId); setFromClientX(e.clientX); });
    el.addEventListener("pointermove", (e) => { if (active) setFromClientX(e.clientX); });
    el.addEventListener("pointerup", () => { active = false; });
    el.addEventListener("wheel", (e) => {
      e.preventDefault();
      const dir = e.deltaY < 0 ? 1 : -1;
      nudgeFader(key, dir * step);
    }, { passive: false });
  }

  function nudgeFader(key, delta) {
    const [lo, hi] = key === "power" ? [state.bounds.pMin, state.bounds.pMax]
      : key === "volt" ? [state.bounds.vMin, state.bounds.vMax]
      : [state.bounds.cMin, state.bounds.cMax];
    state.draft[key] = Math.max(lo, Math.min(hi, state.draft[key] + delta));
    renderFaders();
  }

  /* =========================================================================
     4. INLINE INTERACTIVE SVG FAN SPLINE EDITOR
     ========================================================================= */
  const FPAD = { l: 30, r: 12, t: 10, b: 22 };
  const FW = 360, FH = 156;
  const FPW = FW - FPAD.l - FPAD.r;
  const FPH = FH - FPAD.t - FPAD.b;
  const t2x = (t) => FPAD.l + ((t - 20) / 80) * FPW;
  const p2y = (p) => FPAD.t + (1 - p / 100) * FPH;
  const x2t = (x) => Math.round(Math.max(20, Math.min(100, 20 + ((x - FPAD.l) / FPW) * 80)));
  const y2p = (y) => Math.round(Math.max(0, Math.min(100, (1 - (y - FPAD.t) / FPH) * 100)));

  function renderFanSpline() {
    $("#fan-mode-lbl").textContent = state.fanMode.toUpperCase();
    $$("#fan-mode-pills .seg-pill").forEach((b) => b.classList.toggle("active", b.dataset.fm === state.fanMode));
    const svg = $("#fan-svg");
    const pts = state.fanPoints;
    const t = state.telemetry[state.selectedGpu];
    const lt = t?.awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null;
    const lp = t?.awake ? (t.fan_pwm_pct ?? null) : null;

    let grid = "";
    for (let tp = 20; tp <= 100; tp += 20) {
      const x = t2x(tp);
      grid += `<line x1="${x}" y1="${FPAD.t}" x2="${x}" y2="${FPAD.t + FPH}" stroke="rgba(255,255,255,0.055)" stroke-dasharray="2 3"/>`;
      grid += `<text x="${x}" y="${FH - 6}" text-anchor="middle" fill="#586171" font-family="JetBrains Mono,monospace" font-size="9">${tp}°</text>`;
    }
    for (let pw = 0; pw <= 100; pw += 50) {
      const y = p2y(pw);
      grid += `<line x1="${FPAD.l}" y1="${y}" x2="${FPAD.l + FPW}" y2="${y}" stroke="rgba(255,255,255,0.055)" stroke-dasharray="2 3"/>`;
      grid += `<text x="${FPAD.l - 5}" y="${y + 3}" text-anchor="end" fill="#586171" font-family="JetBrains Mono,monospace" font-size="9">${pw}%</text>`;
    }

    const emX = t2x(90);
    const emZone = `<rect x="${emX}" y="${FPAD.t}" width="${FPAD.l + FPW - emX}" height="${FPH}" fill="rgba(251,113,133,0.1)"/>
      <text x="${emX + 4}" y="${FPAD.t + FPH - 5}" fill="#fb7185" font-family="JetBrains Mono,monospace" font-size="8" font-weight="700">≥90°</text>`;

    const poly = pts.map(([a, b]) => `${t2x(a)},${p2y(b)}`).join(" ");
    const area = `${t2x(pts[0][0])},${p2y(0)} ${poly} ${t2x(pts[pts.length - 1][0])},${p2y(0)}`;

    let live = "";
    if (lt !== null && lp !== null) {
      const lx = t2x(Math.max(20, Math.min(100, lt)));
      const ly = p2y(Math.max(0, Math.min(100, lp)));
      live = `<line x1="${lx}" y1="${FPAD.t}" x2="${lx}" y2="${FPAD.t + FPH}" stroke="rgba(52,211,153,0.45)" stroke-dasharray="3 2"/>
        <line x1="${FPAD.l}" y1="${ly}" x2="${FPAD.l + FPW}" y2="${ly}" stroke="rgba(52,211,153,0.45)" stroke-dasharray="3 2"/>
        <circle cx="${lx}" cy="${ly}" r="4.5" fill="rgba(52,211,153,0.28)" stroke="#34d399" stroke-width="1.6"/>`;
    }

    const knots = pts.map(([a, b], i) => `<g class="fknot" data-k="${i}" style="cursor:grab">
      <circle cx="${t2x(a)}" cy="${p2y(b)}" r="9" fill="rgba(255,85,0,0.14)"/>
      <circle cx="${t2x(a)}" cy="${p2y(b)}" r="4.8" fill="#ff5500" stroke="#fff3e6" stroke-width="1.6"/>
    </g>`).join("");

    svg.innerHTML = `<defs><linearGradient id="fg" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#ff5500" stop-opacity="0.34"/><stop offset="100%" stop-color="#ff5500" stop-opacity="0.02"/></linearGradient></defs>
      ${emZone}${grid}<polygon points="${area}" fill="url(#fg)"/>
      <polyline points="${poly}" fill="none" stroke="#ff5500" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
      ${live}${knots}`;
  }

  /* =========================================================================
     5. DECK RENDERERS + DRAWERS + SPOTLIGHT ⌘K COMMAND PALETTE
     ========================================================================= */
  function renderGpuBay() {
    const bay = $("#gpu-bay");
    bay.innerHTML = "";
    for (const g of state.gpus) {
      const t = state.telemetry[g.id];
      const awake = t ? t.awake !== false : true;
      const junc = awake && t ? fmt(t.temp_c?.junction ?? t.temp_c?.edge, 0) : "--";
      const pwr = awake && t ? fmt(t.power_w, 0) : "--";
      const short = g.name.replace(/^AMD Radeon\s*/i, "").replace(/\s*\([^)]*\)/g, "").slice(0, 20);
      const b = document.createElement("button");
      b.className = `gpu-card-tab ${g.id === state.selectedGpu ? "active" : ""}`;
      b.innerHTML = `
        <div class="gt-left">
          <span class="gt-dot ${awake ? "" : "asleep"}"></span>
          <div>
            <div class="gt-name">${short}</div>
            <div class="gt-tag">${g.card || g.id.slice(-7)} · ${g.is_igpu ? "iGPU" : "dGPU"}</div>
          </div>
        </div>
        <div class="gt-metrics">
          <span class="${Number(junc) >= 75 ? "hot" : ""}">${junc}°C</span>
          <span>${pwr}W</span>
        </div>
      `;
      b.addEventListener("click", () => selectGpu(g.id));
      bay.appendChild(b);
    }
  }

  function renderDeckReadouts() {
    const gid = state.selectedGpu;
    const g = state.gpus.find((x) => x.id === gid);
    const t = state.telemetry[gid];
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    if (!g) return;

    const awake = t ? t.awake !== false : false;
    $("#active-gpu-name").textContent = g.name;
    $("#active-gpu-id").textContent = `${g.card || "drm"} · ${g.id}`;
    $("#gpu-awake-dot").className = `tag-dot ${awake ? "" : "asleep"}`;

    const junc = awake ? (t?.temp_c?.junction ?? t?.temp_c?.edge ?? null) : null;
    if (!awake || junc === null || junc < 54) document.body.dataset.thermal = "cool";
    else if (junc < 80) document.body.dataset.thermal = "warm";
    else document.body.dataset.thermal = "hot";

    const safeMax = lim?.temp_c?.max_safe ?? 90;
    $("#hero-headroom").textContent = junc !== null ? `${fmt(Math.max(0, safeMax - junc), 0)}°C HEADROOM` : "D3COLD ASLEEP";
    const cap = s?.power_cap_w ?? lim?.power_cap_w?.default ?? null;
    $("#hero-cap-ref").textContent = cap !== null ? `${fmt(cap, 0)} W CAP` : "FIXED PPT";

    $("#sub-edge").textContent = awake && t?.temp_c?.edge != null ? `${fmt(t.temp_c.edge, 1)}°C` : "--°C";
    $("#sub-mem").textContent = awake && t?.temp_c?.memory != null ? `${fmt(t.temp_c.memory, 1)}°C` : "--°C";
    $("#sub-volt").textContent = awake && t?.voltage_mv != null ? `${fmt(t.voltage_mv, 0)} mV` : "-- mV";
    $("#sub-sclk").textContent = awake && t?.clock_mhz?.gfx != null ? `${fmt(t.clock_mhz.gfx, 0)} MHz` : "-- MHz";
    $("#sub-mclk").textContent = awake && t?.clock_mhz?.mem != null ? `${fmt(t.clock_mhz.mem, 0)} MHz` : "-- MHz";
    $("#sub-rpm").textContent = awake && t?.fan_rpm != null ? `${fmt(t.fan_rpm, 0)} RPM` : "-- RPM";

    const vUsed = awake ? (t?.vram_used_mb ?? null) : null;
    const vTot = g.vram_mb ?? null;
    const vPct = vUsed !== null && vTot ? Math.min(100, (vUsed / vTot) * 100) : 0;
    $("#vram-text").textContent = vUsed !== null && vTot ? `${(vUsed / 1024).toFixed(1)} / ${(vTot / 1024).toFixed(1)} GiB (${vPct.toFixed(0)}%)` : "-- / -- GiB";
    $("#vram-fill").style.width = `${vPct.toFixed(1)}%`;

    const busy = awake ? (t?.busy_pct ?? 0) : 0;
    $("#busy-text").textContent = awake && t?.busy_pct != null ? `${fmt(busy, 0)}%` : "--%";
    $("#busy-fill").style.width = `${Math.min(100, busy).toFixed(1)}%`;

    const pwm = awake ? (t?.fan_pwm_pct ?? 0) : 0;
    $("#pwm-text").textContent = awake && t?.fan_pwm_pct != null ? `${fmt(pwm, 0)}%` : "--%";
    $("#pwm-fill").style.width = `${Math.min(100, pwm).toFixed(1)}%`;
    $("#fan-owner-tag").textContent = (t?.fan_control || s?.fan?.mode || "AUTO").toUpperCase();

    // Capabilities & safety micro-pills
    const sup = g.supports || {};
    const caps = [
      ["PPT CAP", sup.power_cap],
      ["UNDERVOLT", sup.voltage_offset],
      ["SCLK OD", sup.clock_offset],
      ["FAN CURVE", sup.fan_control],
      ["PM AUTO", sup.runtime_pm],
    ];
    let capHtml = caps.map(([lbl, on]) => `<span class="cap-tag ${on ? "on" : ""}">${lbl}</span>`).join("");
    const isMock = state.mode === "mock" || state.mode === "daemon_mock";
    if (isMock) capHtml += `<span class="cap-tag on">MOCK SANDBOX · RW</span>`;
    else if (state.siblings.lactd) capHtml += `<span class="cap-tag warn">lactd ACTIVE · RO</span>`;
    $("#cap-strip").innerHTML = capHtml;

    // Write mode chip + read-only guard tone
    const wc = $("#write-mode-chip");
    const canWrite = state.writable && sup.power_cap !== false;
    wc.textContent = canWrite ? (s?.stock ? "VERIFIED · STOCK" : "VERIFIED · TUNED") : (!state.writable ? "READ-ONLY GUARD" : "iGPU LOCKED");
    wc.className = `verify-chip ${canWrite ? "ok" : "ro"}`;
    $(".tune-panel").classList.toggle("ro-guard", !canWrite);

    // Top bar mode + sim load visibility
    const mp = $("#mode-pill");
    if (state.mode === "mock" || state.mode === "daemon_mock") {
      mp.textContent = "MOCK SANDBOX";
      $("#btn-sim-load").classList.remove("hidden");
    } else if (state.mode === "daemon_live") {
      mp.textContent = "DAEMON · LIVE RO";
      $("#btn-sim-load").classList.add("hidden");
    } else {
      mp.textContent = "LIVE SYSFS · RO";
      $("#btn-sim-load").classList.add("hidden");
    }

    renderProfilePills();
    renderFaders();
    renderFanSpline();
    drawScope();
  }

  function renderProfilePills() {
    const host = $("#profile-pills");
    const curProf = state.gpuStates[state.selectedGpu]?.profile;
    host.innerHTML = "";
    for (const p of state.profiles) {
      const b = document.createElement("button");
      b.className = `prof-pill ${curProf === p.name ? "active" : ""}`;
      b.textContent = p.name;
      b.title = `${p.description || ""} (${p.power_cap_w ?? "--"}W, ${p.voltage_offset_mv ?? 0}mV)`;
      b.addEventListener("click", async () => {
        try {
          await rpc("apply_profile", { gpu: state.selectedGpu, name: p.name });
          toast(`✓ Applied "${p.name}"`);
          await refreshBootstrap(false);
        } catch (e) { toast(e.message, "err"); }
      });
      host.appendChild(b);
    }
  }

  function syncDraftFromState() {
    const gid = state.selectedGpu;
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    state.bounds.pMin = lim?.power_cap_w?.min ?? 210;
    state.bounds.pMax = Math.min(400, lim?.power_cap_w?.max ?? 330);
    state.bounds.vMin = lim?.voltage_offset_mv?.min ?? -200;
    state.bounds.vMax = lim?.voltage_offset_mv?.max ?? 0;
    state.bounds.cMin = lim?.clock_offset_mhz?.min ?? -500;
    state.bounds.cMax = lim?.clock_offset_mhz?.max ?? 1000;
    state.draft.power = s?.power_cap_w ?? lim?.power_cap_w?.default ?? 300;
    state.draft.volt = s?.voltage_offset_mv ?? 0;
    state.draft.clock = s?.clock_offset_mhz ?? 0;
    if (s?.fan?.mode) state.fanMode = s.fan.mode;
    if (Array.isArray(s?.fan?.curve) && s.fan.curve.length >= 2) {
      state.fanPoints = s.fan.curve.map((pt) => [Number(pt[0]), Number(pt[1])]);
    }
  }

  function selectGpu(gid) {
    state.selectedGpu = gid;
    syncDraftFromState();
    renderGpuBay();
    renderDeckReadouts();
  }

  function renderDrawerContent() {
    const hw = $("#dview-hw");
    hw.innerHTML = state.gpus.map((g) => {
      const lim = state.limits[g.id];
      const st = state.gpuStates[g.id];
      const sup = g.supports || {};
      return `<div class="hw-card">
        <div class="hw-card-top">
          <div><div class="hw-name">${g.name}</div><div class="hw-sub">${g.id} · ${g.card || "drm"} · ${g.is_igpu ? "iGPU" : "dGPU"}</div></div>
          <span class="verify-chip ${st?.runtime_pm?.status === "active" ? "ok" : ""}">${(st?.runtime_pm?.status || "--").toUpperCase()}</span>
        </div>
        <div class="hw-rows">
          <div class="hw-row"><span>Vendor / Device</span><strong>${g.vendor_id} / ${g.device_id}</strong></div>
          <div class="hw-row"><span>VRAM Total</span><strong>${g.vram_mb != null ? `${(g.vram_mb / 1024).toFixed(1)} GiB (${g.vram_mb} MiB)` : "--"}</strong></div>
          <div class="hw-row"><span>Power Cap Range</span><strong>${lim?.power_cap_w?.min != null ? `${lim.power_cap_w.min}–${lim.power_cap_w.max} W` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>Voltage Offset</span><strong>${lim?.voltage_offset_mv?.min != null ? `${lim.voltage_offset_mv.min}..${lim.voltage_offset_mv.max} mV` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>Clock Offset</span><strong>${lim?.clock_offset_mhz?.min != null ? `${lim.clock_offset_mhz.min}..+${lim.clock_offset_mhz.max} MHz` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>Capabilities</span><div class="hw-caps">${Object.entries(sup).filter(([,v]) => v).map(([k]) => `<span class="hw-cap-pill">${k}</span>`).join("") || `<span class="hw-cap-pill ro">read-only</span>`}</div></div>
        </div>
      </div>`;
    }).join("");

    const d = state.daemonStatus || {};
    $("#diag-grid").innerHTML = [
      ["Mode", state.mode.toUpperCase()],
      ["Uptime", d.uptime_s != null ? `${fmt(d.uptime_s, 1)}s` : "--"],
      ["Streams", String(d.connections ?? 0)],
      ["Driver", d.driver || "--"],
      ["lactd", state.siblings.lactd ? "ACTIVE" : "Off"],
      ["Watchdog", d.watchdog?.armed ? "ARMED" : "Standby"],
    ].map(([k, v]) => `<div class="dkpi"><span>${k}</span><strong>${v}</strong></div>`).join("");
    renderLog();
  }

  function renderLog() {
    const el = $("#log-list");
    if (!el) return;
    el.innerHTML = state.events.map((e) => `<div class="log-line"><span class="t">${e.ts}</span><span class="${e.kind}">${e.tag}</span><span>${e.text}</span></div>`).join("");
  }

  function openDrawer(tab = "hw") {
    $("#drawer-backdrop").classList.remove("hidden");
    $("#inspector-drawer").classList.remove("hidden");
    $$(".dtab").forEach((b) => b.classList.toggle("active", b.dataset.dtab === tab));
    $$(".dview").forEach((v) => v.classList.toggle("active", v.id === `dview-${tab}`));
    renderDrawerContent();
  }
  function closeDrawer() {
    $("#drawer-backdrop").classList.add("hidden");
    $("#inspector-drawer").classList.add("hidden");
  }

  /* Command Palette */
  function buildCommands() {
    const cmds = [];
    for (const g of state.gpus) {
      cmds.push({ label: `Switch GPU → ${g.name}`, hint: g.card || g.id, run: () => selectGpu(g.id) });
    }
    for (const p of state.profiles) {
      cmds.push({ label: `Apply Profile → ${p.name}`, hint: `${p.power_cap_w ?? "--"}W`, run: async () => {
        try { await rpc("apply_profile", { gpu: state.selectedGpu, name: p.name }); toast(`✓ Applied ${p.name}`); await refreshBootstrap(false); }
        catch (e) { toast(e.message, "err"); }
      }});
    }
    for (const w of [210, 250, 300, 330]) {
      cmds.push({ label: `Set Power Cap → ${w} W`, hint: "PPT", run: async () => {
        state.draft.power = w; renderFaders();
        try { await rpc("set_power_cap", { gpu: state.selectedGpu, watts: w }); toast(`✓ Power cap ${w} W`); await refreshBootstrap(false); }
        catch (e) { toast(e.message, "err"); }
      }});
    }
    if (state.writable) {
      cmds.push({ label: "Toggle 85% Simulated Inference Load", hint: "L", run: () => $("#btn-sim-load").click() });
    }
    cmds.push({ label: "Toggle Split / Overlay Oscilloscope", hint: "Scope", run: () => {
      state.laneMode = state.laneMode === "split" ? "overlay" : "split";
      $$("#lane-mode-segs .seg-pill").forEach((b) => b.classList.toggle("active", b.dataset.lmode === state.laneMode));
      drawScope();
    }});
    cmds.push({ label: "Toggle Zen Fullscreen Oscilloscope", hint: "F", run: () => $("#btn-zen").click() });
    cmds.push({ label: "Open Hardware Capabilities Drawer", hint: "H", run: () => openDrawer("hw") });
    cmds.push({ label: "Open Daemon & JSON-RPC Console", hint: "D", run: () => openDrawer("rpc") });
    cmds.push({ label: "Reset GPU Tuning to Stock Defaults", hint: "Reset", run: () => $("#btn-reset").click() });
    return cmds;
  }

  function renderCmdk(query = "") {
    const q = query.trim().toLowerCase();
    const list = $("#cmdk-list");
    const items = buildCommands().filter((c) => !q || c.label.toLowerCase().includes(q) || c.hint.toLowerCase().includes(q));
    list.innerHTML = "";
    items.slice(0, 10).forEach((c, idx) => {
      const b = document.createElement("button");
      b.className = `cmdk-item ${idx === 0 ? "sel" : ""}`;
      b.innerHTML = `<span>${c.label}</span><small>${c.hint}</small>`;
      b.addEventListener("click", () => { closeCmdk(); c.run(); });
      list.appendChild(b);
    });
  }
  function openCmdk() { $("#cmdk-backdrop").classList.remove("hidden"); $("#cmdk-input").value = ""; renderCmdk(""); $("#cmdk-input").focus(); }
  function closeCmdk() { $("#cmdk-backdrop").classList.add("hidden"); }

  async function refreshBootstrap(seed = true) {
    const data = await (await fetch("/api/bootstrap")).json();
    state.mode = data.mode || "live_ro";
    state.writable = Boolean(data.writable);
    state.siblings = data.siblings || { lactd: false, r9700_tunerd: false };
    state.gpus = data.gpus || [];
    state.limits = data.limits || {};
    state.gpuStates = data.states || {};
    state.telemetry = data.telemetry || {};
    state.profiles = data.profiles || [];
    state.daemonStatus = data.daemon_status || {};
    if (!state.selectedGpu && state.gpus.length > 0) state.selectedGpu = state.gpus[0].id;

    const selTel = state.selectedGpu ? state.telemetry[state.selectedGpu] : null;
    if (state.writable && selTel && typeof selTel.busy_pct === "number") {
      state.simLoadOn = selTel.busy_pct >= 50;
      $("#btn-sim-load").classList.toggle("active", state.simLoadOn);
      $("#sim-load-label").textContent = state.simLoadOn ? "Sim Load: 85%" : "Sim Load";
    }
    if (seed) {
      for (const [gid, t] of Object.entries(state.telemetry)) {
        if (t) pushHist(gid, t);
      }
    }
    syncDraftFromState();
    renderGpuBay();
    renderDeckReadouts();
  }

  function connectSse() {
    const es = new EventSource("/api/stream");
    es.addEventListener("snapshot", (ev) => {
      $("#stream-dot").className = state.frozen ? "live-dot paused" : "live-dot";
      $("#stream-label").textContent = state.frozen ? "PAUSED" : "SSE 2.0 Hz";
      if (state.frozen) return;
      try {
        const snap = JSON.parse(ev.data);
        if (snap.daemon_status) state.daemonStatus = snap.daemon_status;
        if (snap.states) state.gpuStates = { ...state.gpuStates, ...snap.states };
        if (snap.telemetry) {
          state.telemetry = { ...state.telemetry, ...snap.telemetry };
          for (const [gid, t] of Object.entries(snap.telemetry)) {
            if (t) pushHist(gid, t);
          }
        }
        renderGpuBay();
        renderDeckReadouts();
      } catch (e) { pushLog("PARSE", String(e), "err"); }
    });
    es.onerror = () => {
      $("#stream-dot").className = "live-dot err";
      $("#stream-label").textContent = "RECONNECT";
    };
  }

  function wire() {
    wireVernier("#track-power", "power", 1);
    wireVernier("#track-volt", "volt", 5);
    wireVernier("#track-clock", "clock", 25);

    $$(".nudger").forEach((b) => b.addEventListener("click", () => nudgeFader(b.dataset.nudge, Number(b.dataset.delta))));

    $("#apply-power").addEventListener("click", async () => {
      try {
        const r = await rpc("set_power_cap", { gpu: state.selectedGpu, watts: state.draft.power });
        toast(`✓ Power cap verified: ${r.readback_power_w ?? state.draft.power} W`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#apply-volt").addEventListener("click", async () => {
      try {
        await rpc("set_voltage_offset", { gpu: state.selectedGpu, mv: state.draft.volt });
        toast(`✓ Undervolt verified: ${state.draft.volt} mV`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#apply-clock").addEventListener("click", async () => {
      try {
        await rpc("set_clock_offset", { gpu: state.selectedGpu, mhz: state.draft.clock });
        toast(`✓ Core offset verified: ${state.draft.clock >= 0 ? "+" : ""}${state.draft.clock} MHz`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-reset").addEventListener("click", async () => {
      try {
        await rpc("reset_defaults", { gpu: state.selectedGpu });
        toast("✓ Reset to factory defaults");
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });

    // Save profile modal
    $("#btn-save-prof-pop").addEventListener("click", () => { $("#save-prof-backdrop").classList.remove("hidden"); $("#sp-name").focus(); });
    $("#btn-close-save").addEventListener("click", () => $("#save-prof-backdrop").classList.add("hidden"));
    $("#save-prof-backdrop").addEventListener("click", (e) => { if (e.target.id === "save-prof-backdrop") $("#save-prof-backdrop").classList.add("hidden"); });
    $("#form-save-prof").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = $("#sp-name").value.trim();
      const description = $("#sp-desc").value.trim();
      if (!name) return;
      try {
        await rpc("save_profile", { profile: { name, description, power_cap_w: state.draft.power, voltage_offset_mv: state.draft.volt, clock_offset_mhz: state.draft.clock, source: "user" } });
        $("#save-prof-backdrop").classList.add("hidden");
        $("#sp-name").value = ""; $("#sp-desc").value = "";
        toast(`✓ Saved profile "${name}"`);
        await refreshBootstrap(false);
      } catch (err) { toast(err.message, "err"); }
    });

    // Fan spline controls & direct knot drag
    $$("#fan-mode-pills .seg-pill").forEach((b) => b.addEventListener("click", async () => {
      state.fanMode = b.dataset.fm;
      renderFanSpline();
      if (state.writable) {
        try { await rpc("set_fan_mode", { gpu: state.selectedGpu, mode: state.fanMode }); toast(`✓ Fan mode: ${state.fanMode}`); }
        catch (e) { toast(e.message, "err"); }
      }
    }));
    const presets = {
      silent: [[35, 18], [55, 32], [72, 52], [85, 78], [92, 100]],
      balanced: [[35, 25], [55, 45], [72, 70], [85, 92], [92, 100]],
      aggressive: [[30, 35], [50, 58], [68, 82], [80, 96], [90, 100]],
    };
    $$("[data-fp]").forEach((b) => b.addEventListener("click", () => {
      state.fanPoints = presets[b.dataset.fp].map((p) => [...p]);
      state.fanMode = "curve";
      renderFanSpline();
    }));
    $("#btn-commit-fan").addEventListener("click", async () => {
      try {
        await rpc("set_fan_curve", { gpu: state.selectedGpu, curve: state.fanPoints });
        state.fanMode = "curve";
        toast(`✓ Fan spline committed (${state.fanPoints.length} knots)`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });

    const fsvg = $("#fan-svg");
    fsvg.addEventListener("pointerdown", (e) => {
      const k = e.target.closest(".fknot");
      if (!k) return;
      state.dragKnot = Number(k.dataset.k);
      fsvg.setPointerCapture(e.pointerId);
    });
    fsvg.addEventListener("pointermove", (e) => {
      if (state.dragKnot === null) return;
      const r = fsvg.getBoundingClientRect();
      const sx = ((e.clientX - r.left) / r.width) * FW;
      const sy = ((e.clientY - r.top) / r.height) * FH;
      const i = state.dragKnot;
      const prev = i > 0 ? state.fanPoints[i - 1][0] + 4 : 20;
      const next = i < state.fanPoints.length - 1 ? state.fanPoints[i + 1][0] - 4 : 98;
      const nt = Math.max(prev, Math.min(next, x2t(sx)));
      const np = y2p(sy);
      state.fanPoints[i] = [nt, np];
      renderFanSpline();
      const b = $("#drag-badge");
      b.textContent = `${nt}°C → ${np}%`;
      b.style.left = `${Math.max(4, Math.min(r.width - 78, e.clientX - r.left + 8))}px`;
      b.style.top = `${Math.max(4, e.clientY - r.top - 24)}px`;
      b.classList.remove("hidden");
    });
    const endFanDrag = () => { state.dragKnot = null; $("#drag-badge").classList.add("hidden"); };
    fsvg.addEventListener("pointerup", endFanDrag);
    fsvg.addEventListener("pointercancel", endFanDrag);

    // Oscilloscope controls & hover
    $$("#lane-mode-segs .seg-pill").forEach((b) => b.addEventListener("click", () => {
      state.laneMode = b.dataset.lmode;
      $$("#lane-mode-segs .seg-pill").forEach((x) => x.classList.toggle("active", x === b));
      drawScope();
    }));
    $$("#win-segs .seg-pill").forEach((b) => b.addEventListener("click", () => {
      state.windowSamples = Number(b.dataset.win);
      $$("#win-segs .seg-pill").forEach((x) => x.classList.toggle("active", x === b));
      $("#scope-cadence").textContent = `2Hz · ${Math.round(state.windowSamples / 2)}s`;
      drawScope();
    }));
    const sc = $("#scope-canvas");
    sc.addEventListener("mousemove", (e) => {
      const r = sc.getBoundingClientRect();
      const samples = ((state.selectedGpu && state.history[state.selectedGpu]) || []).slice(-state.windowSamples);
      if (samples.length < 2) return;
      const frac = Math.max(0, Math.min(1, (e.clientX - r.left - 56) / Math.max(1, r.width - 110)));
      state.hoverIdx = Math.round(frac * (samples.length - 1));
      drawScope();
    });
    sc.addEventListener("mouseleave", () => { state.hoverIdx = null; drawScope(); });

    // Topbar actions
    $("#btn-freeze").addEventListener("click", () => {
      state.frozen = !state.frozen;
      $("#btn-freeze").classList.toggle("active", state.frozen);
      $("#freeze-label").textContent = state.frozen ? "Paused" : "Live";
    });
    $("#btn-zen").addEventListener("click", () => {
      $("#mission-grid").classList.toggle("zen");
      setTimeout(drawScope, 40);
    });
    $("#btn-sim-load").addEventListener("click", async () => {
      state.simLoadOn = !state.simLoadOn;
      try {
        await rpc("mock_load", { gpu: state.selectedGpu, pinned: state.simLoadOn });
        $("#btn-sim-load").classList.toggle("active", state.simLoadOn);
        $("#sim-load-label").textContent = state.simLoadOn ? "Sim Load: 85%" : "Sim Load";
        toast(state.simLoadOn ? "⚡ Simulated 85% inference load pinned" : "Simulated load released");
      } catch (e) { state.simLoadOn = !state.simLoadOn; toast(e.message, "err"); }
    });

    // Drawers & RPC console
    $("#btn-drawer-hw").addEventListener("click", () => openDrawer("hw"));
    $("#btn-drawer-rpc").addEventListener("click", () => openDrawer("rpc"));
    $("#btn-close-drawer").addEventListener("click", closeDrawer);
    $("#drawer-backdrop").addEventListener("click", closeDrawer);
    $$(".dtab").forEach((b) => b.addEventListener("click", () => openDrawer(b.dataset.dtab)));
    $$("[data-rpc]").forEach((b) => b.addEventListener("click", () => {
      const m = b.dataset.rpc;
      $("#rpc-method").value = m;
      $("#rpc-params").value = ["get_limits", "get_state", "get_telemetry"].includes(m) && state.selectedGpu ? JSON.stringify({ gpu: state.selectedGpu }) : "{}";
    }));
    $("#form-rpc").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await rpc($("#rpc-method").value.trim(), JSON.parse($("#rpc-params").value || "{}"));
        $("#rpc-out").textContent = JSON.stringify(res, null, 2);
      } catch (err) { $("#rpc-out").textContent = `ERROR: ${err.message}`; }
    });
    $("#btn-clear-log").addEventListener("click", () => { state.events = []; renderLog(); });

    // Command palette
    $("#btn-cmdk").addEventListener("click", openCmdk);
    $("#btn-close-cmdk").addEventListener("click", closeCmdk);
    $("#cmdk-backdrop").addEventListener("click", (e) => { if (e.target.id === "cmdk-backdrop") closeCmdk(); });
    $("#cmdk-input").addEventListener("input", (e) => renderCmdk(e.target.value));
    $("#cmdk-input").addEventListener("keydown", (e) => {
      const items = $$("#cmdk-list .cmdk-item");
      if (!items.length) return;
      const cur = Math.max(0, items.findIndex((x) => x.classList.contains("sel")));
      if (e.key === "ArrowDown") {
        e.preventDefault();
        items.forEach((x, idx) => x.classList.toggle("sel", idx === (cur + 1) % items.length));
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        items.forEach((x, idx) => x.classList.toggle("sel", idx === (cur - 1 + items.length) % items.length));
      } else if (e.key === "Enter") {
        e.preventDefault();
        (items[cur] || items[0]).click();
      }
    });

    window.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmdk(); return; }
      if (e.key === "Escape") { closeCmdk(); closeDrawer(); $("#save-prof-backdrop").classList.add("hidden"); return; }
      if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
      if (e.key === "/") { e.preventDefault(); openCmdk(); return; }
      if (e.key === "Tab" && state.gpus.length > 1) {
        e.preventDefault();
        const i = state.gpus.findIndex((g) => g.id === state.selectedGpu);
        selectGpu(state.gpus[(i + 1) % state.gpus.length].id);
        return;
      }
      if (e.key === " ") { e.preventDefault(); $("#btn-freeze").click(); return; }
      if (e.key === "f" || e.key === "F") { $("#btn-zen").click(); return; }
      if (e.key === "h" || e.key === "H") { openDrawer("hw"); return; }
      if (e.key === "d" || e.key === "D") { openDrawer("rpc"); return; }
      if ((e.key === "l" || e.key === "L") && !$("#btn-sim-load").classList.contains("hidden")) { $("#btn-sim-load").click(); }
    });

    window.addEventListener("resize", () => { drawScope(); });
  }

  async function boot() {
    wire();
    requestAnimationFrame(animLoop);
    try {
      await refreshBootstrap(true);
      pushLog("BOOT", `Deck online (${state.mode})`, "ok");
      connectSse();
    } catch (e) {
      toast(`Bootstrap failed: ${e.message}`, "err");
    }
  }
  boot();
})();
