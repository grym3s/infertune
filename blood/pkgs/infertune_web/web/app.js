/* InferTune Studio — 2.5D Isometric GPU Silicon Visualizer + CNC Rotary Dials + Cubic Bezier Fan Spline + Obsidian/Titanium */
(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  const state = {
    theme: localStorage.getItem("infertune_theme") || "obsidian",
    view: "cockpit",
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
    laneMode: "ribbon",
    windowSamples: 120,
    history: {},
    hoverIdx: null,
    fullHoverIdx: null,
    hoverZone: null,
    hoverScreen: { x: 0, y: 0 },
    draft: { power: 300, volt: 0, clock: 0 },
    bounds: { pMin: 210, pMax: 330, vMin: -200, vMax: 0, cMin: -500, cMax: 1000 },
    fanMode: "auto",
    fanPoints: [[35, 25], [55, 45], [72, 70], [85, 92], [92, 100]],
    dragKnot: null,
    anim: { junc: 38, power: 10, rpm: 1400, busy: 0, vramPct: 0, sclk: 0, fanAngle: 0, flowPhase: 0 },
    isoZones: [],
    events: [],
    opt: {
      mode: "power",
      modePicked: false,
      source: "openai",
      sourcePicked: false,
      objective: "efficiency",
      floorPct: 95,
      running: false,
      aborted: false,
      results: [],
      winnerIdx: -1,
      hoverIdx: null,
      unitLabel: "tok/s",
      proposal: null,
      baseline: null,
      discovered: [],
      connectedEp: null,
      discoverScanned: false,
      manualEndpoint: false,
    },
  };

  const MAX_HIST = 240;

  function fmt(v, d = 1, fb = "--") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return fb;
    return Number(v).toFixed(d);
  }

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function applyTheme(t) {
    state.theme = t === "titanium" ? "titanium" : "obsidian";
    document.documentElement.dataset.theme = state.theme;
    localStorage.setItem("infertune_theme", state.theme);
    const I18N = window.InferTuneI18n;
    $("#theme-label").textContent = I18N
      ? I18N.t(state.theme === "titanium" ? "theme_titanium" : "theme_obsidian")
      : (state.theme === "titanium" ? "Titanium" : "Obsidian");
    renderDials();
    renderFanSpline();
    drawScope();
    if (state.view === "telemetry") drawFullScope();
    if (state.view === "optimize") drawPareto();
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
    if (state.events.length > 60) state.events.pop();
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
    pushLog("OK", `${method} → ${JSON.stringify(data.result).slice(0, 84)}`, "ok");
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
     1. 60FPS INTERACTIVE 2.5D ISOMETRIC GPU SILICON & THERMAL CUTAWAY
     ========================================================================= */
  function drawIsometricGpu(dt) {
    const canvas = $("#iso-canvas");
    if (!canvas || state.view !== "cockpit") return;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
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
    const lim = state.limits[gid];
    const awake = t ? t.awake !== false : false;
    const isLight = state.theme === "titanium";

    const tgtJunc = awake ? (t?.temp_c?.junction ?? t?.temp_c?.edge ?? 35) : 26;
    const tgtPower = awake ? (t?.power_w ?? 4) : 0;
    const tgtRpm = awake ? (t?.fan_rpm ?? (g?.is_igpu ? 0 : 1200)) : 0;
    const tgtBusy = awake ? (t?.busy_pct ?? 0) : 0;
    const tgtSclk = awake ? (t?.clock_mhz?.gfx ?? 0) : 0;
    const vUsed = awake ? (t?.vram_used_mb ?? 0) : 0;
    const vTot = g?.vram_mb || 1;
    const tgtVram = Math.min(1, vUsed / vTot);

    const k = Math.min(1, dt * 7);
    state.anim.junc += (tgtJunc - state.anim.junc) * k;
    state.anim.power += (tgtPower - state.anim.power) * k;
    state.anim.rpm += (tgtRpm - state.anim.rpm) * k;
    state.anim.busy += (tgtBusy - state.anim.busy) * k;
    state.anim.vramPct += (tgtVram - state.anim.vramPct) * k;
    state.anim.sclk += (tgtSclk - state.anim.sclk) * k;

    const omega = awake ? (state.anim.rpm > 40 ? 1.5 + (state.anim.rpm / 3000) * 10.5 : 0.4) : 0;
    state.anim.fanAngle = (state.anim.fanAngle + omega * dt) % (Math.PI * 2);
    const flowRate = awake ? 0.35 + Math.min(2.4, state.anim.power / 100) : 0.04;
    state.anim.flowPhase = (state.anim.flowPhase + flowRate * dt) % 1;

    // Smooth hero digits
    $("#hero-junc").textContent = awake ? state.anim.junc.toFixed(1) : "--";
    $("#hero-power").textContent = awake ? state.anim.power.toFixed(1) : "--";

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // Isometric projection anchored cleanly in center-stage with generous margins around corner readouts
    const cx = w * 0.525;
    const cy = (h - 56) * 0.56;
    const sc = Math.min((w - 260) / 385, (h - 135) / 225, 1.24);
    const cos30 = 0.8660254;
    const sin30 = 0.48;
    const iso = (x, y, z = 0) => [
      cx + (x - y) * cos30 * sc,
      cy + (x + y) * sin30 * sc - z * sc,
    ];

    const poly = (pts, fill, stroke = null, lw = 1) => {
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
      ctx.closePath();
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = lw; ctx.stroke(); }
    };

    // Draw an extruded 3D isometric box from (x0..x1, y0..y1, z0..z1)
    const isoBox = (x0, y0, x1, y1, z0, z1, topF, leftF, rightF, edgeS = null) => {
      const t0 = iso(x0, y0, z1), t1 = iso(x1, y0, z1), t2 = iso(x1, y1, z1), t3 = iso(x0, y1, z1);
      const b1 = iso(x1, y0, z0), b2 = iso(x1, y1, z0), b3 = iso(x0, y1, z0);
      poly([t3, t2, b2, b3], leftF, edgeS, 0.7);
      poly([t1, t2, b2, b1], rightF, edgeS, 0.7);
      poly([t0, t1, t2, t3], topF, edgeS, 0.8);
    };

    const tempNorm = Math.max(0, Math.min(1, (state.anim.junc - 30) / 60));
    const pCap = s?.power_cap_w ?? lim?.power_cap_w?.default ?? 300;
    const pwrNorm = Math.max(0, Math.min(1, state.anim.power / Math.max(40, pCap)));

    // Subtle CAD floor grid lines under the board
    ctx.strokeStyle = isLight ? "rgba(15, 23, 42, 0.055)" : "rgba(255, 255, 255, 0.032)";
    ctx.lineWidth = 1;
    for (let gx = -180; gx <= 180; gx += 36) {
      const a = iso(gx, -110, -14), b = iso(gx, 110, -14);
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
    }
    for (let gy = -108; gy <= 108; gy += 36) {
      const a = iso(-180, gy, -14), b = iso(180, gy, -14);
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
    }

    // Soft grounded studio drop-shadow beneath PCB
    ctx.save();
    ctx.filter = "blur(16px)";
    poly(
      [iso(-152, -78, -12), iso(152, -78, -12), iso(152, 78, -12), iso(-152, 78, -12)],
      isLight ? "rgba(15, 23, 42, 0.22)" : "rgba(0, 0, 0, 0.78)"
    );
    ctx.restore();

    // 1. ANODIZED MATTE GPU PCB CHASSIS (x: -148..148, y: -74..74, z: 0..6)
    const pcbTop = ctx.createLinearGradient(...iso(-148, -74, 6), ...iso(148, 74, 6));
    if (isLight) {
      pcbTop.addColorStop(0, "#2c313c");
      pcbTop.addColorStop(0.55, "#1f232c");
      pcbTop.addColorStop(1, "#161920");
    } else {
      pcbTop.addColorStop(0, "#1d212b");
      pcbTop.addColorStop(0.55, "#14171f");
      pcbTop.addColorStop(1, "#0d0f15");
    }
    isoBox(-148, -74, 148, 74, 0, 6, pcbTop, "#0d1016", "#080a0e", "rgba(255,255,255,0.12)");

    // Brushed metallic PCIe I/O bracket on left edge (-152..-148)
    isoBox(-153, -72, -148, 72, -3, 24, "#525a69", "#373d49", "#272c36", "rgba(255,255,255,0.22)");

    // Gold PCIe x16 edge connector pins along front-left edge (y: 74..82)
    isoBox(-118, 74, -22, 82, 1, 4, "#252933", "#151820", "#101218");
    for (let px = -114; px <= -26; px += 4.5) {
      poly(
        [iso(px, 75, 4.3), iso(px + 2.3, 75, 4.3), iso(px + 2.3, 81.5, 4.3), iso(px, 81.5, 4.3)],
        "#d4a44a"
      );
    }

    // Subtle etched PCB bus traces connecting VRM -> Die -> Turbine
    ctx.strokeStyle = "rgba(255, 255, 255, 0.065)";
    ctx.lineWidth = 1;
    for (let ty = -36; ty <= 36; ty += 12) {
      const a = iso(-92, ty, 6.2), b = iso(-40, ty, 6.2);
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
    }

    // 2. 10-PHASE VRM POWER DELIVERY ARRAY (x: -124..-96, y: -56..56)
    const vrmHot = awake ? (0.15 + pwrNorm * 0.85) : 0.05;
    for (let i = 0; i < 6; i++) {
      const y0 = -54 + i * 18.5;
      const lit = awake && (i / 6) <= Math.max(0.18, pwrNorm);
      const topC = lit ? `rgba(255, ${Math.round(135 - pwrNorm * 55)}, 28, ${0.28 + vrmHot * 0.45})` : "#232834";
      isoBox(-124, y0, -104, y0 + 13, 6, 13, "#2a303d", "#181c24", "#11141a", "rgba(255,255,255,0.14)");
      // Glowing phase indicator slit atop each choke
      poly(
        [iso(-120, y0 + 3, 13.3), iso(-108, y0 + 3, 13.3), iso(-108, y0 + 10, 13.3), iso(-120, y0 + 10, 13.3)],
        topC
      );
    }

    // Animated power-rail pulses flowing from VRM chokes into the GPU package
    if (awake) {
      for (let i = 0; i < 4; i++) {
        const ph = (state.anim.flowPhase + i * 0.25) % 1;
        const px = -100 + ph * 64;
        const py = -30 + (i % 4) * 20;
        const [sx, sy] = iso(px, py, 6.6);
        ctx.fillStyle = "#ff5a1f";
        ctx.shadowColor = "#ff4f18";
        ctx.shadowBlur = 9;
        ctx.beginPath(); ctx.arc(sx, sy, 2.2 * sc, 0, Math.PI * 2); ctx.fill();
        ctx.shadowBlur = 0;
      }
    }

    // 3. 8 GDDR6 MEMORY MODULES AROUND SILICON PACKAGE (live VRAM allocation fill!)
    const memCoords = [
      [-46, -62], [-18, -62], [10, -62], // top row (3)
      [-46, 46],  [-18, 46],  [10, 46],  // bottom row (3)
      [-64, -26], [-64, 10],             // left flank (2)
    ];
    const litMem = state.anim.vramPct * memCoords.length;
    memCoords.forEach(([mx, my], idx) => {
      const fillFrac = Math.max(0, Math.min(1, litMem - idx));
      const mw = idx >= 6 ? 14 : 21;
      const mh = idx >= 6 ? 21 : 14;
      isoBox(mx, my, mx + mw, my + mh, 6, 10.5, "#1b202a", "#10131a", "#0b0d12", "rgba(255,255,255,0.12)");
      if (fillFrac > 0.02 && awake) {
        const glowA = 0.35 + fillFrac * 0.6;
        poly(
          [iso(mx + 2, my + 2, 10.8), iso(mx + mw - 2, my + 2, 10.8), iso(mx + mw - 2, my + mh - 2, 10.8), iso(mx + 2, my + mh - 2, 10.8)],
          `rgba(255, 79, 24, ${glowA * 0.55})`,
          `rgba(255, 122, 60, ${glowA})`,
          0.9
        );
      }
    });

    // 4. CENTRAL SILICON SUBSTRATE + MIRROR GPU DIE (x: -44..28, y: -38..34)
    isoBox(-44, -38, 28, 34, 6, 11, "#162028", "#0f171e", "#0a1015", "rgba(56, 189, 248, 0.28)");

    // Physically radiating live thermal plume across the package
    const [dieCx, dieCy] = iso(-8, -2, 15);
    const plumeR = 64 * sc;
    const plume = ctx.createRadialGradient(dieCx, dieCy, 6 * sc, dieCx, dieCy, plumeR);
    if (!awake) {
      plume.addColorStop(0, "rgba(100, 116, 139, 0.14)");
      plume.addColorStop(1, "rgba(0,0,0,0)");
    } else if (tempNorm < 0.35) {
      plume.addColorStop(0, `rgba(56, 189, 248, ${0.38 + tempNorm * 0.3})`);
      plume.addColorStop(0.55, "rgba(56, 189, 248, 0.1)");
      plume.addColorStop(1, "rgba(0,0,0,0)");
    } else {
      plume.addColorStop(0, `rgba(255, 79, 24, ${0.42 + tempNorm * 0.45})`);
      plume.addColorStop(0.5, `rgba(245, 158, 11, ${0.18 + tempNorm * 0.18})`);
      plume.addColorStop(1, "rgba(0,0,0,0)");
    }
    ctx.fillStyle = plume;
    ctx.beginPath(); ctx.arc(dieCx, dieCy, plumeR, 0, Math.PI * 2); ctx.fill();

    // Raised Silicon Die with specular mirror gradient + etched CU micro-cells
    const dieTop = ctx.createLinearGradient(...iso(-30, -24, 15), ...iso(14, 20, 15));
    const coreAccent = !awake ? "#475569" : tempNorm < 0.35 ? "#38bdf8" : tempNorm < 0.72 ? "#ff4f18" : "#f43f5e";
    dieTop.addColorStop(0, "#2f3848");
    dieTop.addColorStop(0.42, "#131720");
    dieTop.addColorStop(0.65, "#1f2533");
    dieTop.addColorStop(1, "#0d1017");
    isoBox(-30, -24, 14, 20, 11, 15.5, dieTop, "#0d1016", "#090b10", coreAccent);

    // Micro CU shader-engine grid etched inside the silicon die
    const busyCells = Math.round((state.anim.busy / 100) * 16);
    for (let r = 0; r < 4; r++) {
      for (let c = 0; c < 4; c++) {
        const idx = r * 4 + c;
        const cx0 = -26 + c * 9.5;
        const cy0 = -20 + r * 9.5;
        const lit = awake && idx < Math.max(busyCells, state.anim.power > 25 ? 2 : 0);
        poly(
          [iso(cx0, cy0, 15.8), iso(cx0 + 7.2, cy0, 15.8), iso(cx0 + 7.2, cy0 + 7.2, 15.8), iso(cx0, cy0 + 7.2, 15.8)],
          lit ? (tempNorm < 0.35 ? "rgba(56, 189, 248, 0.38)" : "rgba(255, 79, 24, 0.44)") : "rgba(255, 255, 255, 0.04)",
          lit ? coreAccent : "rgba(255, 255, 255, 0.08)",
          0.6
        );
      }
    }

    // Twin copper heatpipes running from Die into right heatsink fin stack (x: 20..136)
    [-16, 12].forEach((hy) => {
      const pipeG = ctx.createLinearGradient(...iso(22, hy, 12), ...iso(134, hy, 12));
      pipeG.addColorStop(0, awake && tempNorm >= 0.35 ? "#ff6e3d" : "#c07d52");
      pipeG.addColorStop(1, "#7c5238");
      isoBox(22, hy - 3.5, 134, hy + 3.5, 8, 12, pipeG, "#6b422b", "#4f301e");
    });

    // 5. ANODIZED HEATSINK FIN STACK + SCULPTED 9-BLADE COOLING TURBINE (x: 42..138, y: -62..62)
    // Translucent fin array along top & bottom edges of turbine housing
    for (let fx = 44; fx <= 136; fx += 7.5) {
      poly(
        [iso(fx, -60, 7), iso(fx + 2, -60, 7), iso(fx + 2, -46, 17), iso(fx, -46, 17)],
        "rgba(180, 192, 210, 0.16)"
      );
      poly(
        [iso(fx, 46, 7), iso(fx + 2, 46, 7), iso(fx + 2, 60, 17), iso(fx, 60, 17)],
        "rgba(180, 192, 210, 0.16)"
      );
    }

    // Turbine circular shroud (projected isometric ellipse at x=90, y=0, z=12)
    const [tx, ty] = iso(90, 0, 12);
    const fanRx = 46 * cos30 * sc;
    const fanRy = 46 * sin30 * sc;
    ctx.save();
    ctx.translate(tx, ty);

    // Outer recessed shroud well
    ctx.beginPath();
    ctx.ellipse(0, 3 * sc, fanRx * 1.04, fanRy * 1.04, 0, 0, Math.PI * 2);
    ctx.fillStyle = "#080a0e";
    ctx.fill();
    ctx.strokeStyle = "rgba(255,255,255,0.16)";
    ctx.lineWidth = 1.4;
    ctx.stroke();

    // Subtle RPM motion-blur ring
    if (awake && state.anim.rpm > 300) {
      const blurA = Math.min(0.28, (state.anim.rpm / 3500) * 0.3);
      ctx.beginPath();
      ctx.ellipse(0, 0, fanRx * 0.9, fanRy * 0.9, 0, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(148, 163, 184, ${blurA})`;
      ctx.lineWidth = 7 * sc;
      ctx.stroke();
    }

    // 9 curved swept turbine blades projected in isometric plane
    const blades = 9;
    for (let b = 0; b < blades; b++) {
      const a0 = state.anim.fanAngle + (b / blades) * Math.PI * 2;
      const a1 = a0 + 0.44;
      const rIn = 11;
      const rOut = 41;
      const p0 = [Math.cos(a0) * rIn * cos30 * sc, Math.sin(a0) * rIn * sin30 * sc];
      const p1 = [Math.cos(a0 + 0.18) * rOut * cos30 * sc, Math.sin(a0 + 0.18) * rOut * sin30 * sc];
      const p2 = [Math.cos(a1 + 0.12) * rOut * cos30 * sc, Math.sin(a1 + 0.12) * rOut * sin30 * sc];
      const p3 = [Math.cos(a1) * rIn * cos30 * sc, Math.sin(a1) * rIn * sin30 * sc];
      const shade = 0.24 + (Math.sin(a0) + 1) * 0.18;
      poly([p0, p1, p2, p3], `rgba(198, 208, 224, ${awake ? shade : shade * 0.45})`, "rgba(255,255,255,0.12)", 0.6);
    }

    // Brushed aluminum turbine center hub with subtle accent ring
    ctx.beginPath();
    ctx.ellipse(0, 0, 12 * cos30 * sc, 12 * sin30 * sc, 0, 0, Math.PI * 2);
    const hubG = ctx.createLinearGradient(-10, -6, 10, 6);
    hubG.addColorStop(0, "#4b5563");
    hubG.addColorStop(1, "#11141b");
    ctx.fillStyle = hubG;
    ctx.fill();
    ctx.strokeStyle = awake ? coreAccent : "rgba(255,255,255,0.2)";
    ctx.lineWidth = 1.3;
    ctx.stroke();
    ctx.restore();

    // Crisp frosted architectural callout badges routed into clean studio margins (100% contrast in both themes)
    const drawPin = (px, py, ex, ey, align, label, val) => {
      const kneeX = ex + (align === "left" ? -10 : 10);
      ctx.strokeStyle = isLight ? "rgba(15,23,42,0.3)" : "rgba(255,255,255,0.24)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(px, py);
      ctx.lineTo(kneeX, ey);
      ctx.lineTo(ex, ey);
      ctx.stroke();
      ctx.fillStyle = coreAccent;
      ctx.beginPath(); ctx.arc(px, py, 2.5, 0, Math.PI * 2); ctx.fill();

      ctx.font = "700 8.5px JetBrains Mono, monospace";
      const lw1 = ctx.measureText(label).width;
      ctx.font = "700 10px JetBrains Mono, monospace";
      const lw2 = ctx.measureText(val).width;
      const bw = Math.max(lw1, lw2) + 14;
      const bh = 28;
      const bx = align === "left" ? ex : ex - bw;
      const by = ey - bh * 0.5;

      ctx.fillStyle = isLight ? "rgba(255,255,255,0.92)" : "rgba(14,16,22,0.88)";
      ctx.strokeStyle = isLight ? "rgba(15,23,42,0.14)" : "rgba(255,255,255,0.12)";
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 6); ctx.fill(); ctx.stroke();

      ctx.textAlign = "left";
      ctx.fillStyle = isLight ? "#64748b" : "#7c8596";
      ctx.font = "700 8.5px JetBrains Mono, monospace";
      ctx.fillText(label, bx + 7, by + 11);
      ctx.fillStyle = isLight ? "#11141a" : "#f1f5f9";
      ctx.font = "700 10px JetBrains Mono, monospace";
      ctx.fillText(val, bx + 7, by + 23);
    };

    const [dieTopX, dieTopY] = iso(-10, -24, 16);
    const [vrmX, vrmY] = iso(-116, 26, 13);
    const [vramX, vramY] = iso(-10, 56, 11);
    const [fanPinX, fanPinY] = iso(114, -22, 15);

    drawPin(dieTopX, dieTopY, dieTopX + 26, Math.max(30, dieTopY - 52), "left", g?.is_igpu ? "GFX1151 DIE" : "GFX1201 DIE", awake ? `${Math.round(state.anim.busy)}% LOAD` : "D3COLD");
    drawPin(vrmX, vrmY, Math.max(18, vrmX - 38), Math.min(h - 76, vrmY + 52), "right", "VRM STAGE", `${fmt(state.anim.power, 0)} W`);
    drawPin(vramX, vramY, vramX - 24, Math.min(h - 74, vramY + 42), "right", "GDDR6 ARRAY", `${Math.round(state.anim.vramPct * 100)}% USED`);
    drawPin(fanPinX, fanPinY, Math.min(w - 110, fanPinX + 38), fanPinY - 8, "left", "TURBINE", awake ? `${Math.round(state.anim.rpm)} RPM` : "STOP");

    // Store interactive hit zones for hover callout
    state.isoZones = [
      { id: "die", x: dieCx, y: dieCy, r: 34 * sc, title: g?.is_igpu ? "RDNA 3.5 Compute Die (GFX1151)" : "RDNA 4 Compute Die (GFX1201)", detail: `Junc ${fmt(t?.temp_c?.junction, 1)}°C · SCLK ${fmt(t?.clock_mhz?.gfx, 0)} MHz · ${fmt(t?.voltage_mv, 0)} mV` },
      { id: "vrm", x: vrmX, y: vrmY, r: 28 * sc, title: "Multi-Phase VRM Power Delivery", detail: `Live ${fmt(t?.power_w, 1)} W / ${fmt(pCap, 0)} W PPT Cap` },
      { id: "vram", x: vramX, y: vramY, r: 28 * sc, title: "GDDR6 / Unified VRAM Array", detail: `${(vUsed / 1024).toFixed(1)} / ${(vTot / 1024).toFixed(1)} GiB (${Math.round(state.anim.vramPct * 100)}%) · Mem ${fmt(t?.temp_c?.memory, 1)}°C` },
      { id: "fan", x: tx, y: ty, r: 36 * sc, title: "Axial Cooling Turbine", detail: `${fmt(t?.fan_rpm, 0)} RPM · ${fmt(t?.fan_pwm_pct, 0)}% Duty · ${(t?.fan_control || s?.fan?.mode || "AUTO").toUpperCase()}` },
    ];
  }

  let lastRaf = performance.now();
  function animLoop(now) {
    const dt = Math.min(0.1, (now - lastRaf) / 1000);
    lastRaf = now;
    drawIsometricGpu(dt);
    requestAnimationFrame(animLoop);
  }

  /* =========================================================================
     2. TWIN CNC MACHINED 270° ROTARY HARDWARE DIALS (SVG)
     ========================================================================= */
  function polar(cx, cy, r, deg) {
    const rad = (deg * Math.PI) / 180;
    return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
  }

  function arcPath(cx, cy, r, a0, a1) {
    const [x0, y0] = polar(cx, cy, r, a0);
    const [x1, y1] = polar(cx, cy, r, a1);
    const large = Math.abs(a1 - a0) > 180 ? 1 : 0;
    const sweep = a1 >= a0 ? 1 : 0;
    return `M ${x0.toFixed(2)} ${y0.toFixed(2)} A ${r} ${r} 0 ${large} ${sweep} ${x1.toFixed(2)} ${y1.toFixed(2)}`;
  }

  function renderRotaryDial({ svgId, frac, liveFrac, valueText, subText, accent, liveAccent }) {
    const svg = $(svgId);
    if (!svg) return;
    const cx = 100, cy = 94, rOut = 68, rIn = 57, rKnob = 46;
    const aStart = 135;
    const aSpan = 270;
    const aVal = aStart + Math.max(0, Math.min(1, frac)) * aSpan;
    const aLive = liveFrac !== null ? aStart + Math.max(0, Math.min(1, liveFrac)) * aSpan : null;

    const trackCol = cssVar("--dial-track");
    const tickCol = cssVar("--dial-tick");
    const face1 = cssVar("--dial-face-1");
    const face2 = cssVar("--dial-face-2");
    const ink = cssVar("--ink");
    const ink3 = cssVar("--ink-3");
    const gid = svgId.replace("#", "");

    // Precision 27-notch CNC tick bezel
    let ticks = "";
    for (let i = 0; i <= 26; i++) {
      const a = aStart + (i / 26) * aSpan;
      const major = i % 13 === 0 || i % 6 === 0;
      const [x0, y0] = polar(cx, cy, rOut + (major ? 4 : 5), a);
      const [x1, y1] = polar(cx, cy, rOut + 10, a);
      ticks += `<line x1="${x0.toFixed(1)}" y1="${y0.toFixed(1)}" x2="${x1.toFixed(1)}" y2="${y1.toFixed(1)}" stroke="${tickCol}" stroke-width="${major ? 1.5 : 0.9}" stroke-linecap="round"/>`;
    }

    const [n0x, n0y] = polar(cx, cy, rKnob - 6, aVal);
    const [n1x, n1y] = polar(cx, cy, rKnob - 1.5, aVal);
    const [dotX, dotY] = polar(cx, cy, rOut, aVal);

    const liveArc = aLive !== null && liveFrac > 0.008
      ? `<path d="${arcPath(cx, cy, rIn, aStart, aLive)}" fill="none" stroke="${liveAccent}" stroke-width="4" stroke-linecap="round" opacity="0.92"/>`
      : "";

    const valArc = frac > 0.005
      ? `<path d="${arcPath(cx, cy, rOut, aStart, aVal)}" fill="none" stroke="${accent}" stroke-width="5.5" stroke-linecap="round"/>`
      : "";

    svg.innerHTML = `
      <defs>
        <linearGradient id="knob-${gid}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${face1}"/>
          <stop offset="100%" stop-color="${face2}"/>
        </linearGradient>
        <filter id="sh-${gid}" x="-20%" y="-20%" width="140%" height="140%">
          <feDropShadow dx="0" dy="4" stdDeviation="4" flood-opacity="0.32"/>
        </filter>
      </defs>
      ${ticks}
      <path d="${arcPath(cx, cy, rOut, aStart, aStart + aSpan)}" fill="none" stroke="${trackCol}" stroke-width="5.5" stroke-linecap="round"/>
      ${liveFrac !== null ? `<path d="${arcPath(cx, cy, rIn, aStart, aStart + aSpan)}" fill="none" stroke="${trackCol}" stroke-width="3.5" stroke-linecap="round" opacity="0.55"/>` : ""}
      ${liveArc}
      ${valArc}
      <circle cx="${dotX.toFixed(1)}" cy="${dotY.toFixed(1)}" r="4.5" fill="${ink}" stroke="${accent}" stroke-width="2"/>
      <circle cx="${cx}" cy="${cy}" r="${rKnob}" fill="url(#knob-${gid})" stroke="${trackCol}" stroke-width="1.2" filter="url(#sh-${gid})"/>
      <circle cx="${cx}" cy="${cy}" r="${rKnob - 4}" fill="none" stroke="${tickCol}" stroke-width="0.6" opacity="0.4"/>
      <line x1="${n0x.toFixed(1)}" y1="${n0y.toFixed(1)}" x2="${n1x.toFixed(1)}" y2="${n1y.toFixed(1)}" stroke="${accent}" stroke-width="2.4" stroke-linecap="round"/>
      <text x="${cx}" y="${cy + 2}" text-anchor="middle" fill="${ink}" font-family="Inter,system-ui,sans-serif" font-size="18.5" font-weight="700" letter-spacing="-0.5">${valueText}</text>
      <text x="${cx}" y="${cy + 17}" text-anchor="middle" fill="${ink3}" font-family="JetBrains Mono,monospace" font-size="8.8" font-weight="600">${subText}</text>
    `;
  }

  function renderDials() {
    const { pMin, pMax, vMin, vMax, cMin, cMax } = state.bounds;
    const t = state.telemetry[state.selectedGpu];
    const liveW = t?.awake ? (t.power_w ?? 0) : 0;
    const liveVdd = t?.awake ? (t.voltage_mv ?? null) : null;

    const pFrac = (state.draft.power - pMin) / Math.max(1, pMax - pMin);
    const liveWFrac = (liveW - pMin) / Math.max(1, pMax - pMin);
    const vFrac = (state.draft.volt - vMin) / Math.max(1, vMax - vMin);

    $("#dial-power-bounds").textContent = `${Math.round(pMin)}–${Math.round(pMax)} W`;
    $("#dial-volt-bounds").textContent = `${vMin}..${vMax} mV`;

    renderRotaryDial({
      svgId: "#svg-dial-power",
      frac: pFrac,
      liveFrac: Math.max(0, Math.min(1, liveWFrac)),
      valueText: `${Math.round(state.draft.power)}W`,
      subText: `LIVE ${Math.round(liveW)}W`,
      accent: cssVar("--signal"),
      liveAccent: cssVar("--amber"),
    });

    renderRotaryDial({
      svgId: "#svg-dial-volt",
      frac: vFrac,
      liveFrac: null,
      valueText: `${Math.round(state.draft.volt)}mV`,
      subText: liveVdd != null ? `VDD ${Math.round(liveVdd)}mV` : "VDD --",
      accent: cssVar("--ice"),
      liveAccent: cssVar("--ice"),
    });

    // Bidirectional zero-centered core clock ruler
    const c = Math.round(state.draft.clock);
    const cSpan = Math.max(1, cMax - cMin);
    const zeroPct = ((0 - cMin) / cSpan) * 100;
    const valPct = ((c - cMin) / cSpan) * 100;
    $("#val-fader-clock").textContent = `${c >= 0 ? "+" : ""}${c} MHz`;
    $("#fader-clock-bounds").textContent = `${cMin} .. +${cMax} MHz`;
    $("#clock-zero-mark").style.left = `${zeroPct.toFixed(1)}%`;
    $("#fill-clock").style.left = `${Math.min(zeroPct, valPct).toFixed(1)}%`;
    $("#fill-clock").style.width = `${Math.abs(valPct - zeroPct).toFixed(1)}%`;
    $("#thumb-clock").style.left = `${valPct.toFixed(1)}%`;
  }

  function wireRotary(wrapId, key, step) {
    const el = $(wrapId);
    let dragging = false;
    let startY = 0;
    let startVal = 0;
    const clampSet = (val) => {
      const [lo, hi] = key === "power" ? [state.bounds.pMin, state.bounds.pMax] : [state.bounds.vMin, state.bounds.vMax];
      state.draft[key] = Math.max(lo, Math.min(hi, Math.round(val / step) * step));
      renderDials();
    };
    el.addEventListener("pointerdown", (e) => {
      dragging = true;
      startY = e.clientY;
      startVal = state.draft[key];
      el.setPointerCapture(e.pointerId);
    });
    el.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const [lo, hi] = key === "power" ? [state.bounds.pMin, state.bounds.pMax] : [state.bounds.vMin, state.bounds.vMax];
      const deltaPx = startY - e.clientY;
      clampSet(startVal + (deltaPx / 150) * (hi - lo));
    });
    el.addEventListener("pointerup", () => { dragging = false; });
    el.addEventListener("wheel", (e) => {
      e.preventDefault();
      nudgeControl(key, (e.deltaY < 0 ? 1 : -1) * step);
    }, { passive: false });
  }

  function wireClockRuler() {
    const el = $("#track-clock");
    const setFromX = (clientX) => {
      const r = el.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
      const raw = state.bounds.cMin + frac * (state.bounds.cMax - state.bounds.cMin);
      state.draft.clock = Math.max(state.bounds.cMin, Math.min(state.bounds.cMax, Math.round(raw / 25) * 25));
      renderDials();
    };
    let active = false;
    el.addEventListener("pointerdown", (e) => { active = true; el.setPointerCapture(e.pointerId); setFromX(e.clientX); });
    el.addEventListener("pointermove", (e) => { if (active) setFromX(e.clientX); });
    el.addEventListener("pointerup", () => { active = false; });
    el.addEventListener("wheel", (e) => { e.preventDefault(); nudgeControl("clock", (e.deltaY < 0 ? 1 : -1) * 25); }, { passive: false });
  }

  function nudgeControl(key, delta) {
    const [lo, hi] = key === "power" ? [state.bounds.pMin, state.bounds.pMax]
      : key === "volt" ? [state.bounds.vMin, state.bounds.vMax]
      : [state.bounds.cMin, state.bounds.cMax];
    state.draft[key] = Math.max(lo, Math.min(hi, state.draft[key] + delta));
    renderDials();
  }

  /* =========================================================================
     3. SMOOTH CATMULL-ROM CUBIC BEZIER INTERACTIVE FAN SPLINE
     ========================================================================= */
  const FPAD = { l: 34, r: 16, t: 14, b: 24 };
  const FW = 460, FH = 198;
  const FPW = FW - FPAD.l - FPAD.r;
  const FPH = FH - FPAD.t - FPAD.b;
  const t2x = (t) => FPAD.l + ((t - 20) / 80) * FPW;
  const p2y = (p) => FPAD.t + (1 - p / 100) * FPH;
  const x2t = (x) => Math.round(Math.max(20, Math.min(100, 20 + ((x - FPAD.l) / FPW) * 80)));
  const y2p = (y) => Math.round(Math.max(0, Math.min(100, (1 - (y - FPAD.t) / FPH) * 100)));

  function catmullRomPath(ptsXY) {
    if (ptsXY.length < 2) return "";
    let d = `M ${ptsXY[0][0].toFixed(1)} ${ptsXY[0][1].toFixed(1)}`;
    for (let i = 0; i < ptsXY.length - 1; i++) {
      const p0 = ptsXY[Math.max(0, i - 1)];
      const p1 = ptsXY[i];
      const p2 = ptsXY[i + 1];
      const p3 = ptsXY[Math.min(ptsXY.length - 1, i + 2)];
      const cp1x = p1[0] + (p2[0] - p0[0]) / 6;
      const cp1y = Math.max(FPAD.t, Math.min(FPAD.t + FPH, p1[1] + (p2[1] - p0[1]) / 6));
      const cp2x = p2[0] - (p3[0] - p1[0]) / 6;
      const cp2y = Math.max(FPAD.t, Math.min(FPAD.t + FPH, p2[1] - (p3[1] - p1[1]) / 6));
      d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2[0].toFixed(1)} ${p2[1].toFixed(1)}`;
    }
    return d;
  }

  function renderFanSpline() {
    $("#fan-mode-lbl").textContent = state.fanMode.toUpperCase();
    $$("#fan-mode-pills .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.fm === state.fanMode));
    const svg = $("#fan-svg");
    const pts = state.fanPoints;
    const t = state.telemetry[state.selectedGpu];
    const lt = t?.awake ? (t.temp_c?.junction ?? t.temp_c?.edge ?? null) : null;
    const lp = t?.awake ? (t.fan_pwm_pct ?? null) : null;
    const rpm = t?.awake ? (t.fan_rpm ?? null) : null;
    $("#fan-live-readout").textContent = rpm != null ? `${Math.round(rpm)} RPM · Drag knots` : "Drag knots directly";

    const gridCol = cssVar("--chart-grid");
    const axisCol = cssVar("--chart-axis");
    const sig = cssVar("--signal");
    const mint = cssVar("--mint");
    const ink = cssVar("--ink");

    let grid = "";
    for (let tp = 20; tp <= 100; tp += 20) {
      const x = t2x(tp);
      grid += `<line x1="${x}" y1="${FPAD.t}" x2="${x}" y2="${FPAD.t + FPH}" stroke="${gridCol}"/>`;
      grid += `<text x="${x}" y="${FH - 7}" text-anchor="middle" fill="${axisCol}" font-family="JetBrains Mono,monospace" font-size="9.5">${tp}°</text>`;
    }
    for (let pw = 0; pw <= 100; pw += 25) {
      const y = p2y(pw);
      grid += `<line x1="${FPAD.l}" y1="${y}" x2="${FPAD.l + FPW}" y2="${y}" stroke="${gridCol}"/>`;
      if (pw % 50 === 0) {
        grid += `<text x="${FPAD.l - 6}" y="${y + 3}" text-anchor="end" fill="${axisCol}" font-family="JetBrains Mono,monospace" font-size="9.5">${pw}%</text>`;
      }
    }

    const emX = t2x(90);
    const emZone = `<rect x="${emX}" y="${FPAD.t}" width="${FPAD.l + FPW - emX}" height="${FPH}" fill="rgba(244,63,94,0.09)"/>
      <line x1="${emX}" y1="${FPAD.t}" x2="${emX}" y2="${FPAD.t + FPH}" stroke="rgba(244,63,94,0.35)" stroke-dasharray="3 3"/>
      <text x="${emX + 5}" y="${FPAD.t + FPH - 6}" fill="#f43f5e" font-family="JetBrains Mono,monospace" font-size="8.5" font-weight="700">≥90°</text>`;

    const xy = pts.map(([a, b]) => [t2x(a), p2y(b)]);
    const curveD = catmullRomPath(xy);
    const areaD = `${curveD} L ${xy[xy.length - 1][0].toFixed(1)} ${p2y(0).toFixed(1)} L ${xy[0][0].toFixed(1)} ${p2y(0).toFixed(1)} Z`;

    let live = "";
    if (lt !== null && lp !== null) {
      const lx = t2x(Math.max(20, Math.min(100, lt)));
      const ly = p2y(Math.max(0, Math.min(100, lp)));
      live = `<line x1="${lx}" y1="${FPAD.t}" x2="${lx}" y2="${FPAD.t + FPH}" stroke="${mint}" stroke-opacity="0.45" stroke-dasharray="3 3"/>
        <line x1="${FPAD.l}" y1="${ly}" x2="${FPAD.l + FPW}" y2="${ly}" stroke="${mint}" stroke-opacity="0.45" stroke-dasharray="3 3"/>
        <circle cx="${lx}" cy="${ly}" r="8" fill="${mint}" fill-opacity="0.16"/>
        <circle cx="${lx}" cy="${ly}" r="4.2" fill="${mint}" stroke="${ink}" stroke-width="1.5"/>`;
    }

    const knots = xy.map(([x, y], i) => `<g class="fknot" data-k="${i}" style="cursor:grab">
      <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="10" fill="${sig}" fill-opacity="0.12"/>
      <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.8" fill="${sig}" stroke="${ink}" stroke-width="1.7"/>
    </g>`).join("");

    svg.innerHTML = `<defs><linearGradient id="fan-area-g" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${sig}" stop-opacity="0.32"/>
        <stop offset="100%" stop-color="${sig}" stop-opacity="0.01"/>
      </linearGradient></defs>
      ${emZone}${grid}
      <path d="${areaD}" fill="url(#fan-area-g)"/>
      <path d="${curveD}" fill="none" stroke="${sig}" stroke-width="2.4" stroke-linecap="round"/>
      ${live}${knots}`;
  }

  /* =========================================================================
     4. STUDIO TELEMETRY HORIZON (SMOOTH RIBBON + 4-LANE SPLIT SCOPE)
     ========================================================================= */
  function renderScopeOnCanvas(canvasId, wrapId, hudId, mode, hoverIndex) {
    const canvas = $(canvasId);
    const wrap = $(wrapId);
    const hud = $(hudId);
    if (!canvas || !wrap) return;
    const w = wrap.clientWidth || 560;
    const h = wrap.clientHeight || 220;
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

    const sig = cssVar("--signal");
    const amb = cssVar("--amber");
    const ice = cssVar("--ice");
    const mnt = cssVar("--mint");
    const gridCol = cssVar("--chart-grid");
    const axisCol = cssVar("--chart-axis");

    const lanes = [
      { key: "temp", label: "THERMAL", unit: "°C", color: sig, max: 105 },
      { key: "power", label: "POWER", unit: "W", color: amb, max: pCapMax },
      { key: "clk", label: "SCLK", unit: "MHz", color: ice, max: 3200 },
      { key: "fan", label: "FAN", unit: "%", color: mnt, max: 100 },
    ];

    const padL = mode === "split" ? 56 : 42;
    const padR = mode === "split" ? 58 : 16;
    const padT = 12;
    const padB = 24;
    const pw = Math.max(40, w - padL - padR);
    const ph = Math.max(50, h - padT - padB);

    const winS = Math.round(state.windowSamples / 2);
    ctx.font = "9.5px JetBrains Mono, monospace";
    ctx.fillStyle = axisCol;
    ctx.textAlign = "left";
    ctx.fillText(`-${winS}s`, padL, h - 7);
    ctx.textAlign = "center";
    ctx.fillText(`-${Math.round(winS / 2)}s`, padL + pw * 0.5, h - 7);
    ctx.textAlign = "right";
    ctx.fillText("LIVE", padL + pw, h - 7);

    if (samples.length < 2) {
      ctx.fillStyle = axisCol;
      ctx.textAlign = "left";
      ctx.fillText("Streaming telemetry frames…", padL + 8, padT + 22);
      return;
    }

    const drawRibbon = (ptsXY, color, yBot, alphaTop = 0.24) => {
      if (ptsXY.length < 2) return;
      ctx.beginPath();
      ctx.moveTo(ptsXY[0][0], ptsXY[0][1]);
      for (let i = 1; i < ptsXY.length; i++) {
        const prev = ptsXY[i - 1], cur = ptsXY[i];
        const mx = (prev[0] + cur[0]) * 0.5;
        ctx.quadraticCurveTo(prev[0], prev[1], mx, (prev[1] + cur[1]) * 0.5);
      }
      const last = ptsXY[ptsXY.length - 1];
      ctx.lineTo(last[0], last[1]);
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.1;
      ctx.stroke();

      // Close and fill the exact area UNDER the waveform BEFORE drawing the endpoint beacon!
      ctx.lineTo(last[0], yBot);
      ctx.lineTo(ptsXY[0][0], yBot);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, yBot - Math.max(48, ph * 0.65), 0, yBot);
      grad.addColorStop(0, color + Math.round(alphaTop * 255).toString(16).padStart(2, "0"));
      grad.addColorStop(1, color + "00");
      ctx.fillStyle = grad;
      ctx.fill();

      // Subtle glowing endpoint beacon
      ctx.fillStyle = color;
      ctx.beginPath(); ctx.arc(last[0], last[1], 3, 0, Math.PI * 2); ctx.fill();
    };

    if (mode === "split") {
      const gap = 7;
      const laneH = (ph - gap * (lanes.length - 1)) / lanes.length;
      lanes.forEach((ln, li) => {
        const top = padT + li * (laneH + gap);
        const bot = top + laneH;
        ctx.fillStyle = state.theme === "titanium" ? "rgba(15,23,42,0.025)" : "rgba(255,255,255,0.018)";
        ctx.beginPath(); ctx.roundRect(padL, top, pw, laneH, 6); ctx.fill();
        ctx.strokeStyle = gridCol; ctx.lineWidth = 1; ctx.stroke();

        ctx.fillStyle = ln.color;
        ctx.font = "700 9px JetBrains Mono, monospace";
        ctx.textAlign = "right";
        ctx.fillText(ln.label, padL - 7, top + 12);
        ctx.fillStyle = axisCol;
        ctx.font = "9px JetBrains Mono, monospace";
        ctx.fillText(`${Math.round(ln.max)}`, padL - 7, top + 23);

        const xy = [];
        samples.forEach((pt, idx) => {
          const v = pt[ln.key];
          if (v === null || v === undefined) return;
          const x = padL + (idx / Math.max(1, samples.length - 1)) * pw;
          const y = bot - 3 - Math.max(0, Math.min(1, v / ln.max)) * (laneH - 8);
          xy.push([x, y]);
        });
        drawRibbon(xy, ln.color, bot - 1, 0.22);

        const lv = samples[samples.length - 1]?.[ln.key];
        ctx.fillStyle = ln.color;
        ctx.font = "700 10.5px JetBrains Mono, monospace";
        ctx.textAlign = "left";
        ctx.fillText(lv != null ? `${Math.round(lv)}${ln.unit}` : "--", padL + pw + 7, top + laneH * 0.5 + 4);
      });
    } else {
      // Unified Studio Ribbon Mode (silky normalized telemetry horizon)
      ctx.strokeStyle = gridCol;
      ctx.lineWidth = 1;
      for (let i = 0; i <= 4; i++) {
        const y = padT + (ph * i) / 4;
        ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
        ctx.fillStyle = axisCol;
        ctx.textAlign = "right";
        ctx.fillText(`${100 - i * 25}%`, padL - 7, y + 3);
      }
      lanes.forEach((ln) => {
        const xy = [];
        samples.forEach((pt, idx) => {
          const v = pt[ln.key];
          if (v === null || v === undefined) return;
          const x = padL + (idx / Math.max(1, samples.length - 1)) * pw;
          const y = padT + ph - Math.max(0, Math.min(1, v / ln.max)) * ph;
          xy.push([x, y]);
        });
        drawRibbon(xy, ln.color, padT + ph, 0.16);
      });
    }

    // Interactive scrubbed crosshair HUD
    if (hoverIndex !== null && samples[hoverIndex]) {
      const pt = samples[hoverIndex];
      const x = padL + (hoverIndex / Math.max(1, samples.length - 1)) * pw;
      ctx.strokeStyle = state.theme === "titanium" ? "rgba(15,23,42,0.3)" : "rgba(255,255,255,0.32)";
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();
      const tStr = new Date(pt.ts * 1000).toTimeString().slice(0, 8);
      hud.innerHTML = `
        <div style="color:var(--ink-3);margin-bottom:2px">${tStr}</div>
        <div><span style="color:${sig}">JUNC</span> ${fmt(pt.temp, 1)} °C</div>
        <div><span style="color:${amb}">PWR </span> ${fmt(pt.power, 1)} W</div>
        <div><span style="color:${ice}">SCLK</span> ${fmt(pt.clk, 0)} MHz</div>
        <div><span style="color:${mnt}">FAN </span> ${fmt(pt.fan, 0)} % (${fmt(pt.rpm, 0)} rpm)</div>
      `;
      hud.classList.remove("hidden");
      hud.style.left = `${x + 150 > w ? Math.max(8, x - 154) : x + 12}px`;
    } else if (hud) {
      hud.classList.add("hidden");
    }

    const peak = (k) => {
      const vals = samples.map((p) => p[k]).filter((v) => v !== null && v !== undefined);
      return vals.length ? Math.max(...vals) : null;
    };
    const avg = (k) => {
      const vals = samples.map((p) => p[k]).filter((v) => v !== null && v !== undefined);
      return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
    };
    const last = samples[samples.length - 1];
    $("#st-temp").textContent = last?.temp != null ? `${fmt(last.temp, 1)}°C` : "--";
    $("#st-temp-pk").textContent = `pk ${fmt(peak("temp"), 1)}°`;
    $("#st-pwr").textContent = last?.power != null ? `${fmt(last.power, 1)}W` : "--";
    $("#st-pwr-pk").textContent = `pk ${fmt(peak("power"), 0)}W`;
    $("#st-clk").textContent = last?.clk != null ? `${fmt(last.clk, 0)}MHz` : "--";
    $("#st-clk-pk").textContent = `pk ${fmt(peak("clk"), 0)}`;
    $("#st-fan").textContent = last?.rpm != null ? `${fmt(last.rpm, 0)}rpm` : "--";
    $("#st-fan-pk").textContent = `pk ${fmt(peak("fan"), 0)}%`;

    if (state.view === "telemetry") {
      $("#analytics-strip").innerHTML = [
        ["JUNCTION TEMP", `${fmt(last?.temp, 1)} °C`, `avg ${fmt(avg("temp"), 1)}° · pk ${fmt(peak("temp"), 1)}°`],
        ["PACKAGE POWER", `${fmt(last?.power, 1)} W`, `avg ${fmt(avg("power"), 1)}W · pk ${fmt(peak("power"), 1)}W`],
        ["CORE CLOCK", `${fmt(last?.clk, 0)} MHz`, `avg ${fmt(avg("clk"), 0)} · pk ${fmt(peak("clk"), 0)} MHz`],
        ["COOLING TURBINE", `${fmt(last?.rpm, 0)} RPM`, `duty ${fmt(last?.fan, 0)}% · pk ${fmt(peak("fan"), 0)}%`],
      ].map(([k, v, s]) => `<div class="acell"><span>${k}</span><strong>${v}</strong><small>${s}</small></div>`).join("");
    }
  }

  function drawScope() { renderScopeOnCanvas("#scope-canvas", "#scope-wrap", "#scope-hud", state.laneMode, state.hoverIdx); }
  function drawFullScope() { renderScopeOnCanvas("#full-scope-canvas", "#full-scope-wrap", "#full-scope-hud", "split", state.fullHoverIdx); }

  /* =========================================================================
     5. DECK RENDERING, VIEWS & COMMAND PALETTE
     ========================================================================= */
  function renderGpuCapsule() {
    const cap = $("#gpu-capsule");
    cap.innerHTML = "";
    let totalW = 0;
    for (const g of state.gpus) {
      const t = state.telemetry[g.id];
      const awake = t ? t.awake !== false : true;
      const junc = awake && t ? fmt(t.temp_c?.junction ?? t.temp_c?.edge, 0) : "--";
      const pwr = awake && t && t.power_w != null ? Number(t.power_w) : null;
      if (pwr !== null) totalW += pwr;
      const short = g.name
        .replace(/^AMD Radeon\s*/i, "")
        .replace(/\s*Graphics$/i, "")
        .replace(/\s*\(sleeping\)/i, " (D3)")
        .replace(/^AI PRO\s*/i, "")
        .slice(0, 14);
      const b = document.createElement("button");
      b.className = `gpu-seg ${g.id === state.selectedGpu ? "active" : ""}`;
      b.innerHTML = `
        <span class="gs-led ${awake ? "" : "asleep"}"></span>
        <span class="gs-name">${short}</span>
        <span class="gs-role">${g.is_igpu ? "iGPU" : "dGPU"}</span>
        <span class="gs-live">
          <span class="${Number(junc) >= 75 ? "hot" : ""}">${junc}°</span>
          <span>${pwr !== null ? `${Math.round(pwr)}W` : "--"}</span>
        </span>
      `;
      b.addEventListener("click", () => selectGpu(g.id));
      cap.appendChild(b);
    }
    if (state.gpus.length > 1) {
      const tot = document.createElement("div");
      tot.className = "sys-total-pill";
      tot.innerHTML = `SYS <strong>${Math.round(totalW)}W</strong>`;
      cap.appendChild(tot);
    }
  }

  function renderReadouts() {
    const gid = state.selectedGpu;
    const g = state.gpus.find((x) => x.id === gid);
    const t = state.telemetry[gid];
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    if (!g) return;

    const awake = t ? t.awake !== false : false;
    $("#active-gpu-name").textContent = g.name.replace(/^AMD Radeon\s*/i, "");
    $("#active-gpu-id").textContent = `${g.card || "drm"} · ${g.id}`;
    $("#gpu-awake-dot").className = `state-led ${awake ? "" : "asleep"}`;

    const junc = awake ? (t?.temp_c?.junction ?? t?.temp_c?.edge ?? null) : null;
    if (!awake || junc === null || junc < 52) document.body.dataset.thermal = "cool";
    else if (junc < 78) document.body.dataset.thermal = "warm";
    else document.body.dataset.thermal = "hot";

    const safeMax = lim?.temp_c?.max_safe ?? 90;
    $("#hero-headroom").textContent = junc !== null ? `${fmt(Math.max(0, safeMax - junc), 0)}°C MARGIN` : "D3COLD";
    $("#hero-temp-bar").style.width = `${junc !== null ? Math.min(100, (junc / 100) * 100).toFixed(1) : 0}%`;

    const cap = s?.power_cap_w ?? lim?.power_cap_w?.default ?? 300;
    const liveW = awake && t?.power_w != null ? Number(t.power_w) : 0;
    $("#hero-cap-ref").textContent = cap ? `/ ${fmt(cap, 0)} W CAP` : "FIXED PPT";
    $("#hero-power-bar").style.width = `${Math.min(100, (liveW / Math.max(1, cap)) * 100).toFixed(1)}%`;

    const sclk = awake ? (t?.clock_mhz?.gfx ?? null) : null;
    $("#eff-badge").textContent = sclk && liveW >= 15 ? `${(sclk / liveW).toFixed(1)} MHz/W` : (awake ? "IDLE STANDBY" : "D3COLD");

    $("#sub-edge").textContent = awake && t?.temp_c?.edge != null ? `${fmt(t.temp_c.edge, 0)}°` : "--°";
    $("#sub-mem").textContent = awake && t?.temp_c?.memory != null ? `${fmt(t.temp_c.memory, 0)}°` : "--°";
    $("#sub-volt").textContent = awake && t?.voltage_mv != null ? `${fmt(t.voltage_mv, 0)} mV` : "-- mV";
    $("#sub-busy").textContent = awake && t?.busy_pct != null ? `${fmt(t.busy_pct, 0)}%` : "--%";
    $("#sub-pwm").textContent = awake && t?.fan_pwm_pct != null ? `${fmt(t.fan_pwm_pct, 0)}%` : "--%";

    $("#rail-sclk").textContent = sclk != null ? `${fmt(sclk, 0)} MHz` : "-- MHz";
    $("#rail-mclk").textContent = awake && t?.clock_mhz?.mem != null ? `${fmt(t.clock_mhz.mem, 0)} MHz` : "-- MHz";
    const vUsed = awake ? (t?.vram_used_mb ?? null) : null;
    const vTot = g.vram_mb ?? null;
    const vPct = vUsed !== null && vTot ? Math.min(100, (vUsed / vTot) * 100) : 0;
    $("#rail-vram").textContent = vUsed !== null && vTot ? `${(vUsed / 1024).toFixed(1)} / ${(vTot / 1024).toFixed(1)} GiB (${vPct.toFixed(0)}%)` : "-- / -- GiB";
    $("#rail-vram-bar").style.width = `${vPct.toFixed(1)}%`;
    $("#rail-fan").textContent = awake && t?.fan_rpm != null ? `${fmt(t.fan_rpm, 0)} RPM` : "-- RPM";

    const isMock = state.mode === "mock" || state.mode === "daemon_mock";
    const sup = g.supports || {};
    const canWrite = state.writable && sup.power_cap !== false;
    const gb = $("#cap-guard-badge");
    if (isMock) { gb.textContent = "MOCK SANDBOX"; gb.className = "guard-badge rw"; }
    else if (state.siblings.lactd) { gb.textContent = "lactd · RO"; gb.className = "guard-badge ro"; }
    else { gb.textContent = canWrite ? "WRITABLE" : "READ-ONLY"; gb.className = `guard-badge ${canWrite ? "rw" : "ro"}`; }

    const wc = $("#write-mode-chip");
    wc.textContent = canWrite ? (s?.stock ? "VERIFIED · STOCK" : "VERIFIED · TUNED") : (!state.writable ? "READ-ONLY GUARD" : "iGPU LOCKED");
    wc.className = `status-pill ${canWrite ? "ok" : "ro"}`;
    $("#tune-console").classList.toggle("ro-guard", !canWrite);

    const ml = $("#mode-label");
    if (isMock) { ml.textContent = "MOCK SANDBOX"; $("#btn-sim-load").classList.remove("hidden"); }
    else if (state.mode === "daemon_live" && state.writable) { ml.textContent = "LIVE DAEMON"; $("#btn-sim-load").classList.add("hidden"); }
    else if (state.mode === "daemon_live") { ml.textContent = "DAEMON LIVE"; $("#btn-sim-load").classList.add("hidden"); }
    else { ml.textContent = "LIVE SYSFS"; $("#btn-sim-load").classList.add("hidden"); }

    renderProfiles();
    renderDials();
    renderFanSpline();
    // Sync AMD Power Profile pills & MCLK input from live state
    const ppm = (s?.power_profile || "AUTO").toUpperCase();
    $$("#ppm-pills .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.ppm === ppm));
    const hasMclk = Boolean(lim?.mclk_max_mhz?.max);
    const hasPpm = Array.isArray(lim?.power_profiles) ? lim.power_profiles.length > 0 : !g.is_igpu;
    $("#ppm-mclk-strip").classList.toggle("hidden", !hasMclk && !hasPpm);
    $("#mclk-group").classList.toggle("hidden", !hasMclk);
    if (hasMclk && document.activeElement !== $("#mclk-input")) {
      $("#mclk-input").min = lim.mclk_max_mhz.min ?? 97;
      $("#mclk-input").max = lim.mclk_max_mhz.max ?? 1500;
      if (s?.mclk_max_mhz != null) $("#mclk-input").value = Math.round(s.mclk_max_mhz);
    }
    drawScope();
    if (state.view === "telemetry") drawFullScope();
    if (state.view === "hardware") renderHardwareMatrix();
    if (state.view === "console") renderConsole();
  }

  function renderProfiles() {
    const host = $("#profile-pills");
    const curProf = state.gpuStates[state.selectedGpu]?.profile;
    host.innerHTML = "";
    for (const p of state.profiles) {
      const b = document.createElement("button");
      b.className = `prof-btn ${curProf === p.name ? "active" : ""}`;
      b.textContent = p.name.replace(/\s+(Inference|Stock|Throughput)$/i, "");
      b.title = `${p.name} (${p.power_cap_w ?? "--"}W, ${p.voltage_offset_mv ?? 0}mV)`;
      b.addEventListener("click", async () => {
        try {
          await rpc("apply_profile", { gpu: state.selectedGpu, name: p.name });
          toast(`✓ Applied ${p.name}`);
          await refreshBootstrap(false);
        } catch (e) { toast(e.message, "err"); }
      });
      host.appendChild(b);
    }
  }

  function renderHardwareMatrix() {
    const cards = state.gpus.map((g) => {
      const lim = state.limits[g.id];
      const st = state.gpuStates[g.id];
      const sup = g.supports || {};
      const caps = Object.entries(sup).filter(([, v]) => v).map(([k]) => `<span class="hw-cap">${k}</span>`).join("") || `<span class="hw-cap ro">read-only</span>`;
      return `<div class="hw-card">
        <div class="hw-top">
          <div><div class="hw-name">${g.name}</div><div class="hw-sub">${g.id} · ${g.card || "drm"} · ${g.is_igpu ? "Integrated APU" : "Discrete GPU"}</div></div>
          <span class="status-pill ${st?.runtime_pm?.status === "active" ? "ok" : ""}">${(st?.runtime_pm?.status || "--").toUpperCase()}</span>
        </div>
        <div class="hw-rows">
          <div class="hw-row"><span>Vendor / Device ID</span><strong>${g.vendor_id} / ${g.device_id}</strong></div>
          <div class="hw-row"><span>VRAM Allocation Capacity</span><strong>${g.vram_mb != null ? `${(g.vram_mb / 1024).toFixed(1)} GiB (${g.vram_mb} MiB)` : "--"}</strong></div>
          <div class="hw-row"><span>PPT Power Cap Range</span><strong>${lim?.power_cap_w?.min != null ? `${lim.power_cap_w.min} – ${lim.power_cap_w.max} W` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>VDDGFX Offset Bounds</span><strong>${lim?.voltage_offset_mv?.min != null ? `${lim.voltage_offset_mv.min} .. ${lim.voltage_offset_mv.max} mV` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>SCLK Offset Bounds</span><strong>${lim?.clock_offset_mhz?.min != null ? `${lim.clock_offset_mhz.min} .. +${lim.clock_offset_mhz.max} MHz` : "Not exposed"}</strong></div>
          <div class="hw-row"><span>Active Capabilities</span><div class="hw-caps">${caps}</div></div>
        </div>
      </div>`;
    }).join("");

    $("#hw-grid").innerHTML = cards;
  }

  function renderConsole() {
    const d = state.daemonStatus || {};
    $("#diag-grid").innerHTML = [
      ["Mode", state.mode.toUpperCase()],
      ["Uptime", d.uptime_s != null ? `${fmt(d.uptime_s, 1)}s` : "--"],
      ["Streams", String(d.connections ?? 0)],
      ["Driver", d.driver || "--"],
      ["lactd Guard", state.siblings.lactd ? "ACTIVE" : "Inactive"],
      ["Watchdog", d.watchdog?.armed ? "ARMED" : "Standby"],
    ].map(([k, v]) => `<div class="dkpi"><span>${k}</span><strong>${v}</strong></div>`).join("");
    renderLog();
  }

  function renderLog() {
    const el = $("#log-list");
    if (!el) return;
    el.innerHTML = state.events.map((e) => `<div class="log-row"><span class="t">${e.ts}</span><span class="${e.kind}">${e.tag}</span><span>${e.text}</span></div>`).join("");
  }

  function switchView(v) {
    state.view = v;
    $$("#view-tabs .vtab").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
    $$(".view-stage").forEach((s) => s.classList.toggle("active", s.id === `view-${v}`));
    if (v === "cockpit") setTimeout(drawScope, 30);
    if (v === "optimize") {
      syncOptUi();
      if (!state.opt.discoverScanned) autoDiscoverInference(true);
      setTimeout(drawPareto, 30);
    }
    if (v === "telemetry") setTimeout(drawFullScope, 30);
    if (v === "hardware") {
      renderHardwareMatrix();
      refreshVramProcesses();
      refreshAutoSwitchRules();
    }
    if (v === "console") renderConsole();
  }

  function syncDraftFromState() {
    const gid = state.selectedGpu;
    const s = state.gpuStates[gid];
    const lim = state.limits[gid];
    state.bounds.pMin = lim?.power_cap_w?.min ?? 210;
    state.bounds.pMax = Math.min(750, lim?.power_cap_w?.max ?? 330);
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
    if (!state.opt.sourcePicked && (state.mode === "mock" || state.mode === "daemon_mock")) {
      state.opt.source = "sim";
    }
    syncOptUi();
    renderGpuCapsule();
    renderReadouts();
  }

  /* Command Palette */
  function buildCommands() {
    const cmds = [];
    for (const g of state.gpus) cmds.push({ label: `Switch GPU → ${g.name}`, hint: g.card || g.id, run: () => selectGpu(g.id) });
    for (const p of state.profiles) {
      cmds.push({ label: `Apply Profile → ${p.name}`, hint: `${p.power_cap_w ?? "--"}W`, run: async () => {
        try { await rpc("apply_profile", { gpu: state.selectedGpu, name: p.name }); toast(`✓ Applied ${p.name}`); await refreshBootstrap(false); }
        catch (e) { toast(e.message, "err"); }
      }});
    }
    cmds.push({ label: "Switch Theme → Obsidian / Titanium", hint: "T", run: () => applyTheme(state.theme === "obsidian" ? "titanium" : "obsidian") });
    for (const w of [210, 265, 300, 330]) {
      cmds.push({ label: `Set Power Cap → ${w} W`, hint: "PPT", run: async () => {
        state.draft.power = w; renderDials();
        try { await rpc("set_power_cap", { gpu: state.selectedGpu, watts: w }); toast(`✓ Power cap ${w} W`); await refreshBootstrap(false); }
        catch (e) { toast(e.message, "err"); }
      }});
    }
    if (state.writable) cmds.push({ label: "Toggle 85% Simulated Inference Load", hint: "L", run: () => $("#btn-sim-load").click() });
    if (window.InferTuneI18n) {
      for (const loc of window.InferTuneI18n.listLocales()) {
        cmds.push({ label: `Switch Language → ${loc.label}`, hint: loc.short, run: () => setAppLanguage(loc.code) });
      }
    }
    cmds.push({ label: "Auto-Find & Connect Local LLM Servers", hint: "SCAN", run: () => { switchView("optimize"); state.opt.source = "openai"; state.opt.sourcePicked = true; syncOptUi(); autoDiscoverInference(false); } });
    cmds.push({ label: "Open Inference Benchmark & Optimizer", hint: "O", run: () => switchView("optimize") });
    cmds.push({ label: "Open 4-Lane Telemetry Studio", hint: "F", run: () => switchView("telemetry") });
    cmds.push({ label: "Open Hardware Matrix", hint: "H", run: () => switchView("hardware") });
    cmds.push({ label: "Open Daemon & JSON-RPC Console", hint: "D", run: () => switchView("console") });
    return cmds;
  }

  function renderCmdk(query = "") {
    const q = query.trim().toLowerCase();
    const list = $("#cmdk-list");
    const items = buildCommands().filter((c) => !q || c.label.toLowerCase().includes(q) || c.hint.toLowerCase().includes(q));
    list.innerHTML = "";
    items.slice(0, 9).forEach((c, idx) => {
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
      $("#sim-load-label").textContent = state.simLoadOn ? "Load 85%" : "Sim 85%";
    }
    if (seed) {
      for (const [gid, t] of Object.entries(state.telemetry)) if (t) pushHist(gid, t);
    }
    syncDraftFromState();
    if (!state.opt.modePicked) {
      state.opt.mode = state.writable ? "power" : "quick";
    }
    if (!state.opt.sourcePicked && (state.mode === "mock" || state.mode === "daemon_mock")) {
      state.opt.source = "sim";
    }
    syncOptUi();
    renderGpuCapsule();
    renderReadouts();
  }

  function connectSse() {
    const es = new EventSource("/api/stream");
    es.addEventListener("snapshot", (ev) => {
      $("#stream-dot").className = state.frozen ? "pulse-dot paused" : "pulse-dot";
      $("#stream-label").textContent = state.frozen ? "PAUSED" : "2.0 Hz";
      if (state.frozen) return;
      try {
        const snap = JSON.parse(ev.data);
        if (snap.daemon_status) state.daemonStatus = snap.daemon_status;
        if (snap.states) state.gpuStates = { ...state.gpuStates, ...snap.states };
        if (snap.telemetry) {
          state.telemetry = { ...state.telemetry, ...snap.telemetry };
          for (const [gid, t] of Object.entries(snap.telemetry)) if (t) pushHist(gid, t);
        }
        renderGpuCapsule();
        renderReadouts();
      } catch (e) { pushLog("PARSE", String(e), "err"); }
    });
    es.onerror = () => {
      $("#stream-dot").className = "pulse-dot err";
      $("#stream-label").textContent = "RETRY";
    };
  }

  function wire() {
    wireRotary("#dial-wrap-power", "power", 1);
    wireRotary("#dial-wrap-volt", "volt", 5);
    wireClockRuler();

    $$(".step-btn").forEach((b) => b.addEventListener("click", () => nudgeControl(b.dataset.nudge, Number(b.dataset.delta))));
    $$("#view-tabs .vtab").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
    $("#btn-back-cockpit").addEventListener("click", () => switchView("cockpit"));
    $("#btn-hw-refresh").addEventListener("click", () => { refreshBootstrap(false); refreshVramProcesses(); refreshAutoSwitchRules(); });
    $("#btn-vram-refresh").addEventListener("click", refreshVramProcesses);
    $("#lang-select").addEventListener("change", (e) => setAppLanguage(e.target.value));
    $$("#ppm-pills .seg-btn").forEach((b) => b.addEventListener("click", async () => {
      try {
        await rpc("set_power_profile", { gpu: state.selectedGpu, profile: b.dataset.ppm });
        toast(`✓ Power profile: ${b.dataset.ppm}`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    }));
    $("#apply-mclk").addEventListener("click", async () => {
      const mhz = Number($("#mclk-input").value);
      const st = state.gpuStates[state.selectedGpu] || {};
      const lim = state.limits[state.selectedGpu] || {};
      const curMclk = Number(st.mclk_max_mhz ?? 1400);
      const maxMclk = Number(lim.mclk_max_mhz?.max ?? 1500);
      const curUv = Number(st.voltage_offset_mv ?? 0);
      let force = false;
      if (mhz > curMclk && ((mhz - curMclk) > 50 || ((maxMclk - mhz) < 25 && curUv < 0))) {
        const ok = window.confirm(
          `Safety warning: raising MCLK from ${curMclk} to ${mhz} MHz ` +
          `(ceiling ${maxMclk} MHz, undervolt ${curUv} mV) can trigger a GDDR6 GPU bus reset.\n\n` +
          `Step in +25 to +50 MHz increments (e.g. ${Math.min(maxMclk - 25, curMclk + 50)} MHz) first.\n\n` +
          `Force apply ${mhz} MHz anyway?`
        );
        if (!ok) return;
        force = true;
      }
      try {
        const r = await rpc("set_mclk_max", { gpu: state.selectedGpu, mhz, force });
        toast(`✓ MCLK max: ${r.readback_mhz ?? mhz} MHz`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#form-as-rule").addEventListener("submit", async (e) => {
      e.preventDefault();
      const proc = $("#as-proc-input").value.trim();
      const prof = $("#as-prof-select").value;
      if (!proc || !prof) return;
      try {
        await rpc("set_auto_switch", { process: proc, profile: prof, enabled: true });
        $("#as-proc-input").value = "";
        toast(`✓ Auto-switch rule: ${proc} → ${prof}`);
        await refreshAutoSwitchRules();
      } catch (err) { toast(err.message, "err"); }
    });
    $("#btn-theme").addEventListener("click", () => applyTheme(state.theme === "obsidian" ? "titanium" : "obsidian"));

    // Interactive hover on isometric GPU hardware zones
    const isoCanvas = $("#iso-canvas");
    isoCanvas.addEventListener("mousemove", (e) => {
      const r = isoCanvas.getBoundingClientRect();
      const mx = e.clientX - r.left, my = e.clientY - r.top;
      const hit = state.isoZones.find((z) => Math.hypot(mx - z.x, my - z.y) <= z.r);
      const box = $("#iso-callout");
      if (hit) {
        box.innerHTML = `<strong>${hit.title}</strong><small>${hit.detail}</small>`;
        box.style.left = `${Math.min(r.width - 260, Math.max(12, mx + 14))}px`;
        box.style.top = `${Math.max(12, my - 46)}px`;
        box.classList.remove("hidden");
      } else {
        box.classList.add("hidden");
      }
    });
    isoCanvas.addEventListener("mouseleave", () => $("#iso-callout").classList.add("hidden"));

    // Apply tuning controls
    $("#apply-power").addEventListener("click", async () => {
      try { const r = await rpc("set_power_cap", { gpu: state.selectedGpu, watts: state.draft.power }); toast(`✓ Power cap: ${r.readback_power_w ?? state.draft.power} W`); await refreshBootstrap(false); }
      catch (e) { toast(e.message, "err"); }
    });
    $("#apply-volt").addEventListener("click", async () => {
      try { await rpc("set_voltage_offset", { gpu: state.selectedGpu, mv: state.draft.volt }); toast(`✓ Undervolt: ${state.draft.volt} mV`); await refreshBootstrap(false); }
      catch (e) { toast(e.message, "err"); }
    });
    $("#apply-clock").addEventListener("click", async () => {
      try { await rpc("set_clock_offset", { gpu: state.selectedGpu, mhz: state.draft.clock }); toast(`✓ SCLK offset: ${state.draft.clock >= 0 ? "+" : ""}${state.draft.clock} MHz`); await refreshBootstrap(false); }
      catch (e) { toast(e.message, "err"); }
    });
    $("#btn-reset").addEventListener("click", async () => {
      try { await rpc("reset_defaults", { gpu: state.selectedGpu }); toast("✓ Stock defaults restored"); await refreshBootstrap(false); }
      catch (e) { toast(e.message, "err"); }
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

    // Fan spline controls & direct drag
    $$("#fan-mode-pills .seg-btn").forEach((b) => b.addEventListener("click", async () => {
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
      try { await rpc("set_fan_curve", { gpu: state.selectedGpu, curve: state.fanPoints }); state.fanMode = "curve"; toast("✓ Fan spline committed"); await refreshBootstrap(false); }
      catch (e) { toast(e.message, "err"); }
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

    // Scope & Telemetry controls
    $$("#lane-mode-segs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      state.laneMode = b.dataset.lmode;
      $$("#lane-mode-segs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      drawScope();
    }));
    const setWin = (w) => {
      state.windowSamples = Number(w);
      $$("#win-segs .seg-btn").forEach((x) => x.classList.toggle("active", Number(x.dataset.win) === state.windowSamples));
      $$("#full-win-segs .seg-btn").forEach((x) => x.classList.toggle("active", Number(x.dataset.fwin) === state.windowSamples));
      $("#scope-cadence").textContent = `2.0 Hz · ${Math.round(state.windowSamples / 2)}s`;
      drawScope();
      if (state.view === "telemetry") drawFullScope();
    };
    $$("#win-segs .seg-btn").forEach((b) => b.addEventListener("click", () => setWin(b.dataset.win)));
    $$("#full-win-segs .seg-btn").forEach((b) => b.addEventListener("click", () => setWin(b.dataset.fwin)));

    const toggleFreeze = () => {
      state.frozen = !state.frozen;
      $("#btn-freeze").classList.toggle("active", state.frozen);
      $("#btn-freeze").textContent = state.frozen ? "Paused" : "Live";
      $("#btn-full-freeze").classList.toggle("active", state.frozen);
      $("#btn-full-freeze").textContent = state.frozen ? "Paused" : "Live";
    };
    $("#btn-freeze").addEventListener("click", toggleFreeze);
    $("#btn-full-freeze").addEventListener("click", toggleFreeze);
    $("#btn-zen").addEventListener("click", () => switchView("telemetry"));

    const wireScopeHover = (cid, isFull) => {
      const c = $(cid);
      c.addEventListener("mousemove", (e) => {
        const r = c.getBoundingClientRect();
        const samples = ((state.selectedGpu && state.history[state.selectedGpu]) || []).slice(-state.windowSamples);
        if (samples.length < 2) return;
        const frac = Math.max(0, Math.min(1, (e.clientX - r.left - 50) / Math.max(1, r.width - 100)));
        const idx = Math.round(frac * (samples.length - 1));
        if (isFull) { state.fullHoverIdx = idx; drawFullScope(); }
        else { state.hoverIdx = idx; drawScope(); }
      });
      c.addEventListener("mouseleave", () => {
        if (isFull) { state.fullHoverIdx = null; drawFullScope(); }
        else { state.hoverIdx = null; drawScope(); }
      });
    };
    wireScopeHover("#scope-canvas", false);
    wireScopeHover("#full-scope-canvas", true);

    $("#btn-sim-load").addEventListener("click", async () => {
      state.simLoadOn = !state.simLoadOn;
      try {
        await rpc("mock_load", { gpu: state.selectedGpu, pinned: state.simLoadOn });
        $("#btn-sim-load").classList.toggle("active", state.simLoadOn);
        $("#sim-load-label").textContent = state.simLoadOn ? "Load 85%" : "Sim 85%";
        toast(state.simLoadOn ? "⚡ Simulated 85% inference load active" : "Simulated load released");
      } catch (e) { state.simLoadOn = !state.simLoadOn; toast(e.message, "err"); }
    });

    // Console RPC
    $$("[data-rpc]").forEach((b) => b.addEventListener("click", () => {
      const m = b.dataset.rpc;
      $("#rpc-method").value = m;
      $("#rpc-params").value = ["get_limits", "get_state", "get_telemetry"].includes(m) && state.selectedGpu ? JSON.stringify({ gpu: state.selectedGpu }) : "{}";
    }));
    $("#form-rpc").addEventListener("submit", async (e) => {
      e.preventDefault();
      try { const res = await rpc($("#rpc-method").value.trim(), JSON.parse($("#rpc-params").value || "{}")); $("#rpc-out").textContent = JSON.stringify(res, null, 2); }
      catch (err) { $("#rpc-out").textContent = `ERROR: ${err.message}`; }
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
      if (e.key === "ArrowDown") { e.preventDefault(); items.forEach((x, i) => x.classList.toggle("sel", i === (cur + 1) % items.length)); }
      else if (e.key === "ArrowUp") { e.preventDefault(); items.forEach((x, i) => x.classList.toggle("sel", i === (cur - 1 + items.length) % items.length)); }
      else if (e.key === "Enter") { e.preventDefault(); (items[cur] || items[0]).click(); }
    });

    window.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmdk(); return; }
      if (e.key === "Escape") { closeCmdk(); $("#save-prof-backdrop").classList.add("hidden"); return; }
      if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
      if (e.key === "/") { e.preventDefault(); openCmdk(); return; }
      if (e.key === "Tab" && state.gpus.length > 1) {
        e.preventDefault();
        const i = state.gpus.findIndex((g) => g.id === state.selectedGpu);
        selectGpu(state.gpus[(i + 1) % state.gpus.length].id);
        return;
      }
      if (e.key === " ") { e.preventDefault(); toggleFreeze(); return; }
      if (e.key === "t" || e.key === "T") { applyTheme(state.theme === "obsidian" ? "titanium" : "obsidian"); return; }
      if (e.key === "o" || e.key === "O") { switchView(state.view === "optimize" ? "cockpit" : "optimize"); return; }
      if (e.key === "f" || e.key === "F") { switchView(state.view === "telemetry" ? "cockpit" : "telemetry"); return; }
      if (e.key === "h" || e.key === "H") { switchView(state.view === "hardware" ? "cockpit" : "hardware"); return; }
      if (e.key === "d" || e.key === "D") { switchView(state.view === "console" ? "cockpit" : "console"); return; }
      if ((e.key === "l" || e.key === "L") && !$("#btn-sim-load").classList.contains("hidden")) $("#btn-sim-load").click();
    });

    window.addEventListener("resize", () => { drawScope(); if (state.view === "telemetry") drawFullScope(); if (state.view === "optimize") drawPareto(); });
    wireOptimizer();
  }

  /* =========================================================================
     6. INFERENCE BENCHMARK & PARETO EFFICIENCY OPTIMIZER ENGINE
     ========================================================================= */
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function syncOptUi() {
    const g = state.gpus.find((x) => x.id === state.selectedGpu);
    const lim = state.limits[state.selectedGpu];
    $("#opt-gpu-tag").textContent = g ? `${g.name.replace(/^AMD Radeon\s*/i, "").slice(0, 18)} · ${g.card || g.id}` : "--";
    $$("#opt-mode-segs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.omode === state.opt.mode));
    $$("#opt-src-segs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.osrc === state.opt.source));
    $$("#opt-obj-segs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.oobj === state.opt.objective));
    $("#opt-openai-box").classList.toggle("hidden", state.opt.source !== "openai");
    $("#opt-bounds-grid").classList.toggle("hidden", state.opt.mode === "quick");

    const canSweep = state.writable && (g?.supports?.power_cap !== false);
    $("#opt-guard-note").classList.toggle("hidden", canSweep);
    if (!state.opt.running) {
      const I18N = window.InferTuneI18n;
      $("#btn-opt-run").textContent = state.opt.mode === "quick"
        ? (I18N ? I18N.t("opt_run_quick") : "▶ Run Live Quick Bench")
        : (I18N ? I18N.t("opt_run_campaign") : "▶ Run Optimization Campaign");
    }

    if (state.opt.mode === "power") {
      $("#opt-b1-lbl").textContent = "MAX W";
      $("#opt-b2-lbl").textContent = "MIN W";
      $("#opt-b3-lbl").textContent = "STEP W";
      if (lim?.power_cap_w?.max && Number($("#opt-b1").value) <= 0) {
        $("#opt-b1").value = Math.round(lim.power_cap_w.max);
        $("#opt-b2").value = Math.round(lim.power_cap_w.min);
        $("#opt-b3").value = 20;
      }
    } else if (state.opt.mode === "voltage") {
      $("#opt-b1-lbl").textContent = "START mV";
      $("#opt-b2-lbl").textContent = "MIN mV";
      $("#opt-b3-lbl").textContent = "STEP mV";
    }
    $("#pareto-meta").textContent = state.opt.mode === "voltage"
      ? `Throughput (${state.opt.unitLabel}) vs Undervolt Offset (mV)`
      : `Throughput (${state.opt.unitLabel}) vs Live Package Power (W)`;
  }

  function isLoopbackUrl(raw) {
    const s = (raw || "").trim().toLowerCase();
    return /^http:\/\/(127\.0\.0\.1|localhost|0\.0\.0\.0):\d+/.test(s);
  }

  function populateModelList(models) {
    const dl = $("#opt-models-list");
    if (!dl) return;
    dl.innerHTML = (models || []).map((m) => `<option value="${m.replace(/"/g, "&quot;")}"></option>`).join("");
  }

  function connectEndpoint(ep, notify = false) {
    if (!ep) return;
    state.opt.connectedEp = ep;
    $("#opt-api-url").value = ep.url;
    populateModelList(ep.models || []);
    if (ep.active_model) {
      $("#opt-model").value = ep.active_model;
    } else if (Array.isArray(ep.models) && ep.models.length) {
      $("#opt-model").value = ep.models[0];
    }
    const badge = $("#opt-conn-badge");
    badge.className = "opt-disc-badge connected";
    const mShort = ($("#opt-model").value || "ready").slice(0, 26);
    $("#opt-conn-text").textContent = `CONNECTED · ${ep.engine} :${ep.port} · ${mShort}`;
    const roleNote = ep.role && ep.role !== "chat" ? ` (${ep.role} model — pick a chat LLM for tok/s)` : "";
    $("#opt-probe-hint").textContent = `✓ Auto-connected ${ep.engine} on :${ep.port} (${(ep.models || []).length} model(s), ${fmt(ep.latency_ms, 1)}ms)${roleNote}`;
    renderDiscoveredPills();
    if (notify) toast(`✓ Connected to ${ep.engine} :${ep.port} (${$("#opt-model").value})`);
  }

  function renderDiscoveredPills() {
    const list = $("#opt-disc-list");
    if (!list) return;
    const eps = state.opt.discovered || [];
    if (!eps.length) {
      list.classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    list.classList.remove("hidden");
    list.innerHTML = "";
    const curUrl = $("#opt-api-url").value.trim();
    for (const ep of eps) {
      const b = document.createElement("button");
      b.type = "button";
      const isActive = curUrl === ep.url;
      b.className = `disc-pill${isActive ? " active" : ""}${ep.role !== "chat" ? " muted" : ""}`;
      const mDisp = (ep.active_model || "ready").slice(0, 20);
      b.innerHTML = `<span>${ep.engine} :${ep.port} · ${mDisp}</span><span class="dp-tag">${ep.role || "chat"}</span>`;
      b.title = `${ep.url} (${(ep.models || []).join(", ")})`;
      b.addEventListener("click", () => {
        state.opt.manualEndpoint = false;
        state.opt.source = "openai";
        state.opt.sourcePicked = true;
        connectEndpoint(ep, true);
        syncOptUi();
      });
      list.appendChild(b);
    }
  }

  async function autoDiscoverInference(silent = false) {
    const badge = $("#opt-conn-badge");
    badge.className = "opt-disc-badge";
    $("#opt-conn-text").textContent = "Scanning local servers…";
    try {
      const res = await rpc("discover_inference", {});
      state.opt.discoverScanned = true;
      state.opt.discovered = Array.isArray(res.endpoints) ? res.endpoints : [];
      const rec = res.recommended || state.opt.discovered[0] || null;
      if (rec) {
        if (!state.opt.manualEndpoint || !$("#opt-api-url").value.trim()) {
          connectEndpoint(rec, !silent);
        } else {
          renderDiscoveredPills();
        }
        pushLog("DISCOVER", `Found ${state.opt.discovered.length} local LLM server(s) in ${fmt(res.scan_ms, 0)}ms · auto-connected ${rec.engine} :${rec.port} (${rec.active_model})`, "ok");
      } else {
        badge.className = "opt-disc-badge none";
        $("#opt-conn-text").textContent = "No local LLM server running";
        if (!$("#opt-api-url").value.trim()) $("#opt-api-url").value = "http://127.0.0.1:8080/v1";
        $("#opt-probe-hint").textContent = `Scanned ${res.scanned_ports || 0} ports in ${fmt(res.scan_ms, 0)}ms — start llama-server/Ollama/vLLM or use GPU Shader`;
        renderDiscoveredPills();
        if (!silent) toast("No local inference server detected (try GPU Shader or start llama-server)", "err");
      }
    } catch (e) {
      badge.className = "opt-disc-badge none";
      $("#opt-conn-text").textContent = "Auto-discovery unavailable";
      if (!silent) toast(`Scan failed: ${e.message}`, "err");
    }
  }

  async function probeOpenAiModels() {
    const base = $("#opt-api-url").value.trim().replace(/\/+$/, "");
    if (!base) { await autoDiscoverInference(false); return; }
    $("#opt-probe-hint").textContent = `Probing ${base}…`;
    try {
      if (isLoopbackUrl(base)) {
        const ep = await rpc("probe_inference", { url: base });
        const exists = state.opt.discovered.findIndex((x) => x.port === ep.port);
        if (exists >= 0) state.opt.discovered[exists] = ep;
        else state.opt.discovered.unshift(ep);
        connectEndpoint(ep, true);
        return;
      }
      const r = await fetch(`${base}/models`, { signal: AbortSignal.timeout(4000) });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      const models = Array.isArray(d.data) ? d.data.map((m) => m.id) : [];
      populateModelList(models);
      if (models.length) {
        $("#opt-model").value = models[0];
        $("#opt-conn-badge").className = "opt-disc-badge connected";
        $("#opt-conn-text").textContent = `CONNECTED · Remote · ${models[0].slice(0, 24)}`;
        $("#opt-probe-hint").textContent = `✓ Found ${models.length} model(s): ${models[0]}`;
        toast(`✓ Connected to ${models[0]}`);
      } else {
        $("#opt-probe-hint").textContent = "Connected, but /models returned empty list (type model ID manually).";
      }
    } catch (e) {
      $("#opt-conn-badge").className = "opt-disc-badge none";
      $("#opt-conn-text").textContent = "Endpoint unreachable";
      $("#opt-probe-hint").textContent = `Probe failed (${e.message}). Click Auto-Find to scan running local servers.`;
      toast(`Probe failed: ${e.message}`, "err");
    }
  }

  // Real streaming OpenAI-compatible inference benchmark (zero-CORS Blood loopback bridge for localhost, direct fetch for LAN!)
  async function measureOpenAiBench(gid) {
    let base = $("#opt-api-url").value.trim().replace(/\/+$/, "");
    if (!base && !state.opt.discoverScanned) {
      await autoDiscoverInference(true);
      base = $("#opt-api-url").value.trim().replace(/\/+$/, "");
    }
    if (!base) throw new Error("No inference server connected — click Auto-Find or switch to GPU Shader");
    const model = $("#opt-model").value.trim() || "default";
    const maxTokens = Math.max(16, Math.min(1024, Number($("#opt-max-tokens").value) || 256));

    if (isLoopbackUrl(base)) {
      const r = await rpc("inference_bench", { url: base, model, max_tokens: maxTokens, gpu: gid });
      return {
        score: Number(r.tok_per_s),
        ttftMs: Number(r.ttft_ms),
        avgW: Math.max(1, Number(r.avg_w)),
        peakC: Number(r.peak_c || 0),
        unit: r.unit || "tok/s",
      };
    }

    const wattsSamples = [];
    const tempSamples = [];
    const sampler = setInterval(() => {
      const t = state.telemetry[gid];
      if (t?.awake) {
        if (t.power_w != null) wattsSamples.push(Number(t.power_w));
        const jt = t.temp_c?.junction ?? t.temp_c?.edge;
        if (jt != null) tempSamples.push(Number(jt));
      }
    }, 250);

    const t0 = performance.now();
    let tFirst = null;
    let chunkTokens = 0;
    let usageOut = null;
    try {
      const resp = await fetch(`${base}/chat/completions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model,
          stream: true,
          stream_options: { include_usage: true },
          temperature: 0.0,
          max_tokens: maxTokens,
          messages: [
            { role: "system", content: "You are a concise technical benchmark responder." },
            { role: "user", content: "Explain how GPU power capping affects memory-bandwidth-bound LLM decode latency and energy efficiency in 6 concise bullet points." },
          ],
        }),
        signal: AbortSignal.timeout(45000),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (const raw of lines) {
          const line = raw.trim();
          if (!line.startsWith("data:")) continue;
          const payload = line.slice(5).trim();
          if (payload === "[DONE]") continue;
          try {
            const obj = JSON.parse(payload);
            const d = obj.choices?.[0]?.delta;
            const tok = d?.content || d?.reasoning_content || d?.reasoning || obj.choices?.[0]?.text;
            if (tok && tok.length > 0) {
              if (tFirst === null) tFirst = performance.now();
              chunkTokens += 1;
            }
            if (obj.usage?.completion_tokens) usageOut = Number(obj.usage.completion_tokens);
          } catch (_) {}
        }
      }
      const tEnd = performance.now();
      const ttftMs = tFirst !== null ? (tFirst - t0) : (tEnd - t0);
      const genTokens = usageOut || Math.max(1, chunkTokens);
      const decodeSec = Math.max(0.05, (tEnd - (tFirst ?? t0)) / 1000);
      const tps = genTokens / decodeSec;
      const curT = state.telemetry[gid];
      const avgW = wattsSamples.length ? wattsSamples.reduce((a, b) => a + b, 0) / wattsSamples.length : (curT?.power_w ?? 1);
      const peakC = tempSamples.length ? Math.max(...tempSamples) : (curT?.temp_c?.junction ?? curT?.temp_c?.edge ?? 0);
      return { score: tps, ttftMs, avgW: Math.max(1, avgW), peakC, unit: "tok/s" };
    } finally {
      clearInterval(sampler);
    }
  }

  // Real built-in WebGL2 FP32 Matrix/Attention Compute Shader Micro-Benchmark (zero external server!)
  async function measureShaderBench(gid) {
    const c = document.createElement("canvas");
    c.width = 512; c.height = 512;
    const gl = c.getContext("webgl2");
    if (!gl) throw new Error("WebGL2 unavailable in this browser");

    const vs = `#version 300 es
      in vec2 p; void main(){ gl_Position = vec4(p, 0.0, 1.0); }`;
    const fs = `#version 300 es
      precision highp float;
      uniform float u_seed;
      out vec4 o;
      void main(){
        vec4 a = vec4(gl_FragCoord.xy * 0.001 + u_seed, 0.37, 0.71);
        vec4 b = vec4(0.91, 0.53, 0.29, 0.83);
        for (int i = 0; i < 128; i++) {
          a = fract(a * 1.6180339 + b.yzwx * 0.7312);
          b = fract(b * 1.4142135 + a.wxyz * 0.5179);
        }
        o = vec4(a.rgb, 1.0);
      }`;
    const mk = (type, src) => {
      const sh = gl.createShader(type); gl.shaderSource(sh, src); gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(sh));
      return sh;
    };
    const prog = gl.createProgram();
    gl.attachShader(prog, mk(gl.VERTEX_SHADER, vs));
    gl.attachShader(prog, mk(gl.FRAGMENT_SHADER, fs));
    gl.linkProgram(prog);
    gl.useProgram(prog);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, "p");
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    const uSeed = gl.getUniformLocation(prog, "u_seed");

    const wattsSamples = [];
    const tempSamples = [];
    const t0 = performance.now();
    let iters = 0;
    while (performance.now() - t0 < 1200) {
      gl.uniform1f(uSeed, iters * 0.013);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      gl.finish();
      iters++;
      const t = state.telemetry[gid];
      if (t?.awake) {
        if (t.power_w != null) wattsSamples.push(Number(t.power_w));
        const jt = t.temp_c?.junction ?? t.temp_c?.edge;
        if (jt != null) tempSamples.push(Number(jt));
      }
    }
    const elapsedS = Math.max(0.1, (performance.now() - t0) / 1000);
    // 512x512 pixels * 128 loop * ~16 FLOPs per iteration
    const gflops = (iters * 512 * 512 * 128 * 16) / (elapsedS * 1e9);
    const curT = state.telemetry[gid];
    const avgW = wattsSamples.length ? wattsSamples.reduce((a, b) => a + b, 0) / wattsSamples.length : (curT?.power_w ?? 1);
    const peakC = tempSamples.length ? Math.max(...tempSamples) : (curT?.temp_c?.junction ?? curT?.temp_c?.edge ?? 0);
    return { score: gflops, ttftMs: (elapsedS * 1000) / Math.max(1, iters), avgW: Math.max(1, avgW), peakC, unit: "GFLOP/s" };
  }

  // Calibrated Physics Inference Benchmark coupled directly to live Blood telemetry & tuning state
  async function measurePhysicsSimBench(gid, settleMs) {
    const wattsSamples = [];
    const tempSamples = [];
    const clkSamples = [];
    const steps = Math.max(3, Math.round(settleMs / 220));
    for (let i = 0; i < steps; i++) {
      await sleep(220);
      const t = state.telemetry[gid];
      if (t?.awake) {
        if (t.power_w != null) wattsSamples.push(Number(t.power_w));
        if (t.clock_mhz?.gfx != null) clkSamples.push(Number(t.clock_mhz.gfx));
        const jt = t.temp_c?.junction ?? t.temp_c?.edge;
        if (jt != null) tempSamples.push(Number(jt));
      }
    }
    const curT = state.telemetry[gid];
    const curS = state.gpuStates[gid];
    const lim = state.limits[gid];
    const pMax = lim?.power_cap_w?.max ?? 330;
    const capW = curS?.power_cap_w ?? pMax;
    const uvMv = curS?.voltage_offset_mv ?? 0;

    // Realistic RDNA4 memory-bandwidth-dominated LLM decode curve (saturates above ~260W, boosted by undervolt headroom)
    const rawW = wattsSamples.length ? wattsSamples.reduce((a, b) => a + b, 0) / wattsSamples.length : Math.min(capW, pMax * 0.94);
    const effW = Math.max(120, Math.min(capW, rawW > 40 ? rawW : capW * 0.92));
    const normP = effW / pMax;
    const uvBoost = 1.0 + Math.min(0.065, Math.abs(Math.min(0, uvMv)) * 0.00072);
    const bwKnee = 1.0 - Math.exp(-3.45 * normP); // saturating knee: ~97% throughput at 255W vs 330W!
    const peakC = tempSamples.length ? Math.max(...tempSamples) : (curT?.temp_c?.junction ?? (44 + effW * 0.125));
    const thermPenalty = peakC > 90 ? Math.max(0.75, 1.0 - (peakC - 90) * 0.015) : 1.0;
    const score = 72.4 * bwKnee * uvBoost * thermPenalty;
    const ttftMs = Math.max(42, 165 / Math.max(0.35, bwKnee * uvBoost));
    return { score, ttftMs, avgW: effW, peakC, unit: "tok/s" };
  }

  function evaluateWinner() {
    const rows = state.opt.results;
    if (!rows.length) { state.opt.winnerIdx = -1; return; }
    const valid = rows.map((r, i) => ({ r, i })).filter((x) => !x.r.err && x.r.score > 0);
    if (!valid.length) { state.opt.winnerIdx = -1; return; }
    const maxScore = Math.max(...valid.map((x) => x.r.score));
    const floor = maxScore * (state.opt.floorPct / 100);
    let best = null;
    for (const item of valid) {
      const { r } = item;
      r.belowFloor = r.score < floor;
      if (state.opt.objective === "throughput") {
        if (!best || r.score > best.r.score) best = item;
      } else if (state.opt.objective === "cool") {
        if (!r.belowFloor && (!best || r.peakC < best.r.peakC || (r.peakC === best.r.peakC && r.eff > best.r.eff))) best = item;
      } else {
        if (!r.belowFloor && (!best || r.eff > best.r.eff)) best = item;
      }
    }
    if (!best) best = valid[0];
    state.opt.winnerIdx = best.i;

    const w = best.r;
    const base = valid[0].r;
    const wDiff = w.avgW - base.avgW;
    const cDiff = w.peakC - base.peakC;
    const effGain = base.eff > 0 ? ((w.eff - base.eff) / base.eff) * 100 : 0;
    const speedPct = maxScore > 0 ? (w.score / maxScore) * 100 : 100;

    const savedW = base.avgW - w.avgW;
    $("#pareto-best-chip").textContent = `OPTIMAL · ${w.label} · ${w.eff.toFixed(3)} ${w.unit}/W`;
    $("#okpi-peak").textContent = `${maxScore.toFixed(1)} ${w.unit}`;
    $("#okpi-eff").textContent = `${w.eff.toFixed(3)} /W`;
    $("#okpi-save").textContent = savedW > 0.5 ? `-${savedW.toFixed(0)} W` : (savedW < -0.5 ? `+${Math.abs(savedW).toFixed(0)} W` : "0 W");
    $("#okpi-wh").textContent = `${w.whPer1M.toFixed(0)} Wh`;
    const g = state.gpus.find((x) => x.id === state.selectedGpu);
    const shortG = (g?.name || "GPU").replace(/^AMD Radeon\s*/i, "").replace(/\s+/g, "").slice(0, 10);
    const profName = `Opt-${shortG}-${w.label.replace(/\s+/g, "")}`;
    $("#adopt-name").value = profName;
    $("#adopt-headline").textContent =
      `${w.label} → ${w.score.toFixed(1)} ${w.unit} (${speedPct.toFixed(1)}% peak) · ${w.avgW.toFixed(0)} W (${wDiff <= 0 ? "" : "+"}${wDiff.toFixed(0)} W) · ${effGain >= 0 ? "+" : ""}${effGain.toFixed(1)}% eff · ${cDiff <= 0 ? "" : "+"}${cDiff.toFixed(1)}°C`;

    state.opt.proposal = {
      name: profName,
      description: `Optimized (${state.opt.objective}): ${w.score.toFixed(1)} ${w.unit} @ ${w.avgW.toFixed(0)}W (${w.eff.toFixed(3)} ${w.unit}/W)`,
      power_cap_w: w.kind === "power" ? w.settingVal : (state.gpuStates[state.selectedGpu]?.power_cap_w ?? state.draft.power),
      voltage_offset_mv: w.kind === "voltage" ? w.settingVal : (state.gpuStates[state.selectedGpu]?.voltage_offset_mv ?? state.draft.volt),
      clock_offset_mhz: state.gpuStates[state.selectedGpu]?.clock_offset_mhz ?? state.draft.clock,
      source: "optimizer",
    };
    $("#btn-adopt-save").disabled = !state.writable;
    $("#btn-adopt-apply").disabled = !state.writable;
  }

  function renderOptTable() {
    const tbody = $("#opt-tbody");
    const rows = state.opt.results;
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="9" class="opt-empty">Run a benchmark or sweep to plot real tok/s, Watts, and Pareto-optimal settings.</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((r, i) => {
      const isWin = i === state.opt.winnerIdx;
      const cls = isWin ? "winner" : (r.belowFloor ? "below" : "");
      const statusHtml = r.err
        ? `<span class="rb-err">ERR: ${r.err.slice(0, 22)}</span>`
        : isWin
        ? `<span class="rb-win">★ OPTIMAL</span>`
        : `<span class="rb-ok">✓ VERIFIED</span>`;
      return `<tr class="${cls}">
        <td>${i + 1}</td>
        <td>${r.label}</td>
        <td>${r.err ? "--" : `${r.score.toFixed(1)} ${r.unit}`}</td>
        <td>${r.err ? "--" : `${r.ttftMs.toFixed(0)} ms`}</td>
        <td>${r.err ? "--" : `${r.avgW.toFixed(1)} W`}</td>
        <td>${r.err ? "--" : `${r.eff.toFixed(3)} /W`}</td>
        <td>${r.err ? "--" : `${r.whPer1M.toFixed(1)} Wh`}</td>
        <td>${r.err ? "--" : `${r.peakC.toFixed(1)}°C`}</td>
        <td>${statusHtml}</td>
      </tr>`;
    }).join("");
  }

  function drawPareto() {
    const canvas = $("#pareto-canvas");
    const wrap = $("#pareto-wrap");
    if (!canvas || !wrap || state.view !== "optimize") return;
    const w = wrap.clientWidth || 720;
    const h = wrap.clientHeight || 240;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const gridCol = cssVar("--chart-grid");
    const axisCol = cssVar("--chart-axis");
    const sig = cssVar("--signal");
    const ice = cssVar("--ice");
    const mint = cssVar("--mint");
    const ink = cssVar("--ink");

    const padL = 56, padR = 26, padT = 22, padB = 34;
    const pw = Math.max(60, w - padL - padR);
    const ph = Math.max(60, h - padT - padB);

    const valid = state.opt.results.map((r, idx) => ({ ...r, origIdx: idx })).filter((r) => !r.err && r.score > 0);
    if (!valid.length) {
      ctx.strokeStyle = gridCol;
      for (let i = 0; i <= 4; i++) {
        const y = padT + (ph * i) / 4;
        ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      }
      ctx.fillStyle = axisCol;
      ctx.font = "11px JetBrains Mono, monospace";
      ctx.textAlign = "center";
      ctx.fillText("Press 'Run Optimization Campaign' to sweep power/undervolt & plot the live Pareto frontier", padL + pw * 0.5, padT + ph * 0.5);
      return;
    }

    const xs = valid.map((p) => p.avgW);
    const ys = valid.map((p) => p.score);
    const xMin = Math.max(0, Math.floor(Math.min(...xs) * 0.92));
    const xMax = Math.ceil(Math.max(...xs) * 1.05) + (Math.max(...xs) === Math.min(...xs) ? 20 : 0);
    const yMax = Math.max(...ys) * 1.1;
    const yMin = Math.max(0, Math.min(...ys) * 0.82);

    const pxOf = (x) => padL + ((x - xMin) / Math.max(1, xMax - xMin)) * pw;
    const pyOf = (y) => padT + ph - ((y - yMin) / Math.max(0.01, yMax - yMin)) * ph;

    // Grid lines
    ctx.strokeStyle = gridCol;
    ctx.lineWidth = 1;
    ctx.font = "9.5px JetBrains Mono, monospace";
    for (let i = 0; i <= 4; i++) {
      const y = padT + (ph * i) / 4;
      const val = yMax - ((yMax - yMin) * i) / 4;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.fillStyle = axisCol; ctx.textAlign = "right";
      ctx.fillText(val.toFixed(1), padL - 7, y + 3);
    }
    for (let i = 0; i <= 4; i++) {
      const x = padL + (pw * i) / 4;
      const val = xMin + ((xMax - xMin) * i) / 4;
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();
      ctx.fillStyle = axisCol; ctx.textAlign = "center";
      ctx.fillText(`${Math.round(val)} W`, x, h - 10);
    }

    // Performance Floor Band
    const peakY = Math.max(...ys);
    const floorVal = peakY * (state.opt.floorPct / 100);
    const floorY = Math.max(padT, Math.min(padT + ph, pyOf(floorVal)));
    ctx.fillStyle = "rgba(244, 63, 94, 0.055)";
    ctx.fillRect(padL, floorY, pw, padT + ph - floorY);
    ctx.strokeStyle = "rgba(244, 63, 94, 0.45)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(padL, floorY); ctx.lineTo(padL + pw, floorY); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#f43f5e";
    ctx.textAlign = "left";
    ctx.fillText(`${state.opt.floorPct}% FLOOR (${floorVal.toFixed(1)} ${state.opt.unitLabel})`, padL + 8, floorY - 5);

    // Plot upper non-dominated Pareto frontier (monotonically increasing score vs Watts)
    const sorted = [...valid].sort((a, b) => a.avgW - b.avgW || b.score - a.score);
    const pts = sorted.map((p) => ({ ...p, sx: pxOf(p.avgW), sy: pyOf(p.score) }));
    state.opt.plotPts = pts;

    const frontier = [];
    let bestSoFar = -Infinity;
    for (const p of pts) {
      if (p.score >= bestSoFar - 1e-6) {
        frontier.push(p);
        bestSoFar = p.score;
      }
    }

    if (frontier.length >= 2) {
      ctx.beginPath();
      ctx.moveTo(frontier[0].sx, frontier[0].sy);
      for (let i = 1; i < frontier.length; i++) {
        const prev = frontier[i - 1], cur = frontier[i];
        const mx = (prev.sx + cur.sx) * 0.5;
        ctx.quadraticCurveTo(prev.sx, prev.sy, mx, (prev.sy + cur.sy) * 0.5);
      }
      ctx.lineTo(frontier[frontier.length - 1].sx, frontier[frontier.length - 1].sy);
      ctx.strokeStyle = ice;
      ctx.lineWidth = 2.4;
      ctx.stroke();

      ctx.lineTo(frontier[frontier.length - 1].sx, padT + ph);
      ctx.lineTo(frontier[0].sx, padT + ph);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, padT, 0, padT + ph);
      grad.addColorStop(0, ice + "2c");
      grad.addColorStop(1, ice + "00");
      ctx.fillStyle = grad;
      ctx.fill();
    }

    // Draw each candidate node + highlight Optimal Winner reticle
    pts.forEach((p) => {
      const isWin = p.origIdx === state.opt.winnerIdx;
      if (isWin) {
        ctx.beginPath(); ctx.arc(p.sx, p.sy, 13, 0, Math.PI * 2);
        ctx.fillStyle = sig + "28"; ctx.fill();
        ctx.beginPath(); ctx.arc(p.sx, p.sy, 8.5, 0, Math.PI * 2);
        ctx.strokeStyle = sig; ctx.lineWidth = 2; ctx.stroke();
        ctx.beginPath(); ctx.arc(p.sx, p.sy, 4.5, 0, Math.PI * 2);
        ctx.fillStyle = sig; ctx.fill();

        // Crisp callout pill above winner
        const txt = `★ ${p.label} · ${p.score.toFixed(1)} ${p.unit} (${p.eff.toFixed(3)}/W)`;
        ctx.font = "700 10px JetBrains Mono, monospace";
        const tw = ctx.measureText(txt).width + 14;
        const bx = Math.max(padL + 6, Math.min(padL + pw - tw - 6, p.sx - tw * 0.5));
        const by = Math.max(padT + 4, p.sy - 34);
        ctx.fillStyle = state.theme === "titanium" ? "rgba(255,255,255,0.95)" : "rgba(14,16,22,0.94)";
        ctx.strokeStyle = sig; ctx.lineWidth = 1.2;
        ctx.beginPath(); ctx.roundRect(bx, by, tw, 20, 5); ctx.fill(); ctx.stroke();
        ctx.fillStyle = ink; ctx.textAlign = "left";
        ctx.fillText(txt, bx + 7, by + 13.5);
      } else {
        ctx.beginPath(); ctx.arc(p.sx, p.sy, 5, 0, Math.PI * 2);
        ctx.fillStyle = p.belowFloor ? axisCol : mint;
        ctx.fill();
        ctx.strokeStyle = ink; ctx.lineWidth = 1.4; ctx.stroke();
        ctx.fillStyle = axisCol;
        ctx.font = "9px JetBrains Mono, monospace";
        ctx.textAlign = "center";
        ctx.fillText(p.label, p.sx, p.sy + 16);
      }
    });
  }

  async function runOptimizationCampaign() {
    if (state.opt.running) return;
    const gid = state.selectedGpu;
    if (!gid) { toast("No GPU selected", "err"); return; }

    const mode = state.opt.mode;
    const src = state.opt.source;
    const settleMs = Math.max(400, Math.round((Number($("#opt-settle").value) || 1.2) * 1000));
    const g = state.gpus.find((x) => x.id === gid);
    const canSweep = state.writable && (g?.supports?.power_cap !== false);

    if (mode !== "quick" && !canSweep) {
      toast("Read-Only Guard active: switch to Quick Bench or launch with --mock / infertuned", "err");
      return;
    }

    let candidates = [];
    if (mode === "quick") {
      const curW = state.gpuStates[gid]?.power_cap_w ?? state.draft.power;
      candidates = [{ kind: "quick", val: curW, label: `Live (${Math.round(curW)}W)` }];
    } else if (mode === "power") {
      const maxW = Number($("#opt-b1").value) || 330;
      const minW = Number($("#opt-b2").value) || 210;
      const stepW = Math.max(5, Number($("#opt-b3").value) || 20);
      const r = await rpc("optimize_schedule", { kind: "power", max_w: maxW, min_w: minW, step_w: stepW });
      candidates = (r.candidates || []).map((w) => ({ kind: "power", val: w, label: `${w} W` }));
    } else {
      const startMv = Number($("#opt-b1").value) || 0;
      const minMv = Number($("#opt-b2").value) || -90;
      const stepMv = Math.max(5, Number($("#opt-b3").value) || 15);
      const r = await rpc("optimize_schedule", { kind: "voltage", start_mv: startMv, min_mv: minMv, step_mv: stepMv });
      candidates = (r.candidates || []).map((mv) => ({ kind: "voltage", val: mv, label: `${mv} mV` }));
    }
    if (!candidates.length) { toast("Invalid sweep bounds", "err"); return; }

    // Snapshot pre-campaign baseline so we ALWAYS restore safely!
    const origPower = state.gpuStates[gid]?.power_cap_w ?? state.draft.power;
    const origVolt = state.gpuStates[gid]?.voltage_offset_mv ?? state.draft.volt;
    const origLoad = state.simLoadOn;

    state.opt.running = true;
    state.opt.aborted = false;
    state.opt.results = [];
    state.opt.winnerIdx = -1;
    state.opt.proposal = null;
    state.opt.unitLabel = src === "shader" ? "GFLOP/s" : "tok/s";
    $("#opt-status-pill").textContent = "RUNNING";
    $("#opt-status-pill").className = "status-pill ok";
    $("#btn-opt-run").classList.add("hidden");
    $("#btn-opt-abort").classList.remove("hidden");
    $("#btn-adopt-save").disabled = true;
    $("#btn-adopt-apply").disabled = true;
    renderOptTable();
    drawPareto();

    try {
      if (src === "sim" && state.writable) {
        await rpc("mock_load", { gpu: gid, pinned: true });
      }
      // Warmup pass before multi-step OpenAI sweeps so GPU clocks & SMU power averaging start hot
      if (src === "openai" && candidates.length > 1) {
        $("#opt-prog-text").textContent = "Warming up GPU & inference engine before sweep…";
        try {
          const base = $("#opt-api-url").value.trim().replace(/\/+$/, "");
          const model = $("#opt-model").value.trim() || "default";
          if (base && isLoopbackUrl(base)) {
            await rpc("inference_bench", { url: base, model, max_tokens: 48, gpu: gid });
          }
        } catch (_) {}
      }
      for (let i = 0; i < candidates.length; i++) {
        if (state.opt.aborted) break;
        const cand = candidates[i];
        const pct = Math.round(((i + 0.35) / candidates.length) * 100);
        $("#opt-prog-text").textContent = `Step ${i + 1}/${candidates.length} · Applying ${cand.label} & measuring…`;
        $("#opt-prog-pct").textContent = `${pct}%`;
        $("#opt-prog-bar").style.width = `${pct}%`;

        let errMsg = null;
        if (cand.kind === "power") {
          try { await rpc("set_power_cap", { gpu: gid, watts: cand.val }); }
          catch (e) { errMsg = e.message; }
        } else if (cand.kind === "voltage") {
          try { await rpc("set_voltage_offset", { gpu: gid, mv: cand.val }); }
          catch (e) { errMsg = e.message; }
        }
        if (!errMsg && src === "openai" && cand.kind !== "quick") {
          await new Promise((r) => setTimeout(r, Math.min(2000, settleMs)));
        }
        await refreshBootstrap(false);

        if (errMsg) {
          state.opt.results.push({ kind: cand.kind, settingVal: cand.val, label: cand.label, score: 0, ttftMs: 0, avgW: 0, eff: 0, whPer1M: 0, peakC: 0, unit: state.opt.unitLabel, err: errMsg });
        } else {
          try {
            const m = src === "openai"
              ? await measureOpenAiBench(gid)
              : src === "shader"
              ? await measureShaderBench(gid)
              : await measurePhysicsSimBench(gid, settleMs);
            const eff = m.score / Math.max(1, m.avgW);
            // Wh per 1M generated tokens = (avgW * (1_000_000 / tps)) / 3600
            const whPer1M = m.score > 0 ? (m.avgW * (1000000 / m.score)) / 3600 : 0;
            state.opt.results.push({
              kind: cand.kind, settingVal: cand.val, label: cand.label,
              score: m.score, ttftMs: m.ttftMs, avgW: m.avgW, eff, whPer1M, peakC: m.peakC, unit: m.unit, err: null,
            });
          } catch (e) {
            state.opt.results.push({ kind: cand.kind, settingVal: cand.val, label: cand.label, score: 0, ttftMs: 0, avgW: 0, eff: 0, whPer1M: 0, peakC: 0, unit: state.opt.unitLabel, err: e.message });
          }
        }
        evaluateWinner();
        renderOptTable();
        drawPareto();
      }
    } finally {
      // Safe deterministic restore after sweep (review-first before user adopts!)
      if (mode === "power" && canSweep) {
        try { await rpc("set_power_cap", { gpu: gid, watts: origPower }); } catch (_) {}
      } else if (mode === "voltage" && canSweep) {
        try { await rpc("set_voltage_offset", { gpu: gid, mv: origVolt }); } catch (_) {}
      }
      if (src === "sim" && state.writable && !origLoad) {
        try { await rpc("mock_load", { gpu: gid, pinned: false }); } catch (_) {}
      }
      await refreshBootstrap(false);

      state.opt.running = false;
      $("#btn-opt-run").classList.remove("hidden");
      $("#btn-opt-abort").classList.add("hidden");
      $("#opt-prog-pct").textContent = state.opt.aborted ? "ABORTED" : "100%";
      $("#opt-prog-bar").style.width = state.opt.aborted ? "0%" : "100%";
      $("#opt-prog-text").textContent = state.opt.aborted
        ? "Campaign aborted · baseline safely restored"
        : `Campaign complete (${state.opt.results.length} steps) · baseline restored pending adoption`;
      $("#opt-status-pill").textContent = state.opt.aborted ? "RESTORED" : "OPTIMAL READY";
      $("#opt-status-pill").className = `status-pill ${state.opt.aborted ? "ro" : "ok"}`;
      evaluateWinner();
      renderOptTable();
      drawPareto();
    }
  }

  function wireOptimizer() {
    $$("#opt-mode-segs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      state.opt.mode = b.dataset.omode;
      state.opt.modePicked = true;
      const lim = state.limits[state.selectedGpu];
      if (state.opt.mode === "power") {
        $("#opt-b1").value = Math.round(lim?.power_cap_w?.max ?? 330);
        $("#opt-b2").value = Math.round(lim?.power_cap_w?.min ?? 210);
        $("#opt-b3").value = 20;
      } else if (state.opt.mode === "voltage") {
        $("#opt-b1").value = 0;
        $("#opt-b2").value = -90;
        $("#opt-b3").value = 15;
      }
      syncOptUi();
      drawPareto();
    }));
    $$("#opt-src-segs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      state.opt.source = b.dataset.osrc;
      state.opt.sourcePicked = true;
      syncOptUi();
      if (state.opt.source === "openai" && !state.opt.discoverScanned) autoDiscoverInference(true);
    }));
    $$("#opt-obj-segs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      state.opt.objective = b.dataset.oobj;
      syncOptUi();
      evaluateWinner();
      renderOptTable();
      drawPareto();
    }));
    $("#opt-floor").addEventListener("input", (e) => {
      state.opt.floorPct = Number(e.target.value);
      $("#opt-floor-val").textContent = `${state.opt.floorPct}%`;
      evaluateWinner();
      renderOptTable();
      drawPareto();
    });
    $("#opt-api-url").addEventListener("input", () => { state.opt.manualEndpoint = true; renderDiscoveredPills(); });
    $("#opt-model").addEventListener("input", () => {
      if (state.opt.connectedEp) {
        const mShort = ($("#opt-model").value || "ready").slice(0, 26);
        $("#opt-conn-text").textContent = `CONNECTED · ${state.opt.connectedEp.engine} :${state.opt.connectedEp.port} · ${mShort}`;
      }
    });
    $("#btn-opt-scan").addEventListener("click", () => { state.opt.manualEndpoint = false; autoDiscoverInference(false); });
    $("#btn-opt-probe").addEventListener("click", probeOpenAiModels);
    $("#btn-opt-run").addEventListener("click", runOptimizationCampaign);
    $("#btn-opt-abort").addEventListener("click", () => { state.opt.aborted = true; });

    $("#btn-adopt-save").addEventListener("click", async () => {
      if (!state.opt.proposal) return;
      const prof = { ...state.opt.proposal, name: $("#adopt-name").value.trim() || state.opt.proposal.name };
      try {
        await rpc("save_profile", { profile: prof });
        toast(`✓ Saved optimal profile "${prof.name}"`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-adopt-apply").addEventListener("click", async () => {
      if (!state.opt.proposal) return;
      const prof = { ...state.opt.proposal, name: $("#adopt-name").value.trim() || state.opt.proposal.name };
      try {
        await rpc("save_profile", { profile: prof });
        await rpc("apply_profile", { gpu: state.selectedGpu, name: prof.name });
        toast(`✓ Saved & applied optimal profile "${prof.name}"`);
        await refreshBootstrap(false);
      } catch (e) { toast(e.message, "err"); }
    });
    $("#btn-opt-export").addEventListener("click", () => {
      const payload = {
        schema: "infertune-optimizer-receipt-v1",
        recorded_at: new Date().toISOString(),
        gpu: state.selectedGpu,
        mode: state.opt.mode,
        source: state.opt.source,
        objective: state.opt.objective,
        floor_pct: state.opt.floorPct,
        proposal: state.opt.proposal,
        steps: state.opt.results,
      };
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `infertune-optimize-${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(a.href);
      toast("✓ Exported optimization receipt JSON");
    });

    const pc = $("#pareto-canvas");
    pc.addEventListener("mousemove", (e) => {
      const pts = state.opt.plotPts || [];
      const hud = $("#pareto-hud");
      if (!pts.length) { hud.classList.add("hidden"); return; }
      const r = pc.getBoundingClientRect();
      const mx = e.clientX - r.left, my = e.clientY - r.top;
      const hit = pts.find((p) => Math.hypot(mx - p.sx, my - p.sy) <= 18);
      if (hit) {
        hud.innerHTML = `
          <div style="color:var(--signal);font-weight:700">${hit.label}</div>
          <div>Decode: <strong>${hit.score.toFixed(1)} ${hit.unit}</strong></div>
          <div>Power: <strong>${hit.avgW.toFixed(1)} W</strong> · Peak <strong>${hit.peakC.toFixed(1)}°C</strong></div>
          <div>Eff: <strong>${hit.eff.toFixed(3)} ${hit.unit}/W</strong> · ${hit.whPer1M.toFixed(1)} Wh/1M</div>
        `;
        hud.classList.remove("hidden");
        hud.style.left = `${hit.sx + 210 > r.width ? Math.max(8, hit.sx - 215) : hit.sx + 14}px`;
        hud.style.top = `${Math.max(8, hit.sy - 36)}px`;
      } else {
        hud.classList.add("hidden");
      }
    });
    pc.addEventListener("mouseleave", () => $("#pareto-hud").classList.add("hidden"));
  }

  /* =========================================================================
     7. LIVE VRAM PROCESS MONITOR, AUTO-SWITCH RULES & MULTI-LANGUAGE PACKS
     ========================================================================= */
  function populateLangSelect() {
    const sel = $("#lang-select");
    const I18N = window.InferTuneI18n;
    if (!sel || !I18N) return;
    const cur = I18N.getLang();
    sel.innerHTML = I18N.listLocales()
      .map((l) => `<option value="${l.code}" ${l.code === cur ? "selected" : ""}>${l.short}</option>`)
      .join("");
  }

  function setAppLanguage(code) {
    const I18N = window.InferTuneI18n;
    if (!I18N) return;
    I18N.setLang(code);
    populateLangSelect();
    applyTheme(state.theme);
    syncOptUi();
    if (state.view === "hardware") { refreshVramProcesses(); refreshAutoSwitchRules(); }
  }

  async function initCommunityLocales() {
    const I18N = window.InferTuneI18n;
    if (!I18N) return;
    populateLangSelect();
    I18N.applyDom();
    try {
      const res = await rpc("list_locales", {});
      const custom = Array.isArray(res?.custom) ? res.custom : [];
      for (const c of custom) {
        try {
          const dict = await rpc("get_locale", { code: c.code });
          I18N.registerPack(c.code, dict);
        } catch (_) {}
      }
      if (custom.length) {
        const saved = localStorage.getItem("infertune_lang");
        if (saved) I18N.setLang(saved);
        populateLangSelect();
        pushLog("I18N", `Loaded ${custom.length} community locale pack(s) from ${res.dir}`, "ok");
      }
    } catch (_) {}
  }

  async function refreshVramProcesses() {
    const tbody = $("#vram-proc-body");
    if (!tbody) return;
    try {
      const rows = await rpc("list_vram_processes", {});
      if (!Array.isArray(rows) || !rows.length) {
        const emptyMsg = window.InferTuneI18n ? window.InferTuneI18n.t("vram_empty") : "No active AMD GPU VRAM allocations detected.";
        tbody.innerHTML = `<tr><td colspan="6" class="opt-empty">${emptyMsg}</td></tr>`;
        return;
      }
      const gpuMap = {};
      for (const g of state.gpus) {
        gpuMap[g.id] = {
          short: g.name.replace(/^AMD Radeon\s*/i, "").replace(/^AI PRO\s*/i, "").replace(/\s*Graphics$/i, "").slice(0, 12),
          vram: g.vram_mb || 32768,
        };
      }
      tbody.innerHTML = rows.map((r) => {
        const gi = gpuMap[r.bdf] || { short: r.bdf.slice(-7), vram: 32768 };
        const pct = Math.min(100, (Number(r.vram_mb || 0) / Math.max(1, gi.vram)) * 100);
        const vStr = r.vram_mb >= 1024 ? `${(r.vram_mb / 1024).toFixed(2)} GiB` : `${Math.round(r.vram_mb)} MiB`;
        const gStr = r.gtt_mb >= 1024 ? `${(r.gtt_mb / 1024).toFixed(2)} GiB` : `${Math.round(r.gtt_mb)} MiB`;
        return `<tr>
          <td>${r.pid}</td>
          <td><strong>${r.name}</strong></td>
          <td>${gi.short}</td>
          <td style="color:var(--ink);font-weight:700">${vStr}</td>
          <td>${gStr}</td>
          <td><div class="vram-bar-cell"><div class="vram-mini-bar"><div class="vram-mini-fill" style="width:${pct.toFixed(1)}%"></div></div><span>${pct.toFixed(0)}%</span></div></td>
        </tr>`;
      }).join("");
    } catch (e) {
      tbody.innerHTML = `<tr><td colspan="6" class="opt-empty">VRAM scan unavailable: ${e.message}</td></tr>`;
    }
  }

  async function refreshAutoSwitchRules() {
    const sel = $("#as-prof-select");
    const list = $("#as-rules-list");
    if (!sel || !list) return;
    sel.innerHTML = (state.profiles || []).map((p) => `<option value="${p.name.replace(/"/g, "&quot;")}">${p.name}</option>`).join("");
    try {
      const res = await rpc("list_auto_switch", {});
      const rules = Array.isArray(res?.rules) ? res.rules : [];
      const activeMatch = res?.active || null;
      const badge = $("#as-active-badge");
      if (activeMatch) {
        badge.textContent = `ACTIVE · ${activeMatch}`;
        badge.classList.remove("hidden");
      } else {
        badge.classList.add("hidden");
      }
      if (!rules.length) {
        const emptyMsg = window.InferTuneI18n ? window.InferTuneI18n.t("as_empty") : "No auto-switch rules yet.";
        list.innerHTML = `<div class="opt-empty">${emptyMsg}</div>`;
        return;
      }
      list.innerHTML = "";
      for (const r of rules) {
        const row = document.createElement("div");
        const isMatch = activeMatch && activeMatch === r.process;
        row.className = `as-row${isMatch ? " matched" : ""}`;
        row.innerHTML = `
          <div class="as-row-info">
            <strong>${r.process}</strong>
            <span>→ ${r.profile}</span>
          </div>
          <div class="as-row-acts">
            <button type="button" class="mini-chip" data-toggle-as="${r.process}">${r.enabled ? "ON" : "OFF"}</button>
            <button type="button" class="mini-chip" data-del-as="${r.process}" title="Delete rule">×</button>
          </div>`;
        row.querySelector("[data-toggle-as]").addEventListener("click", async () => {
          try {
            await rpc("set_auto_switch", { process: r.process, profile: r.profile, enabled: !r.enabled });
            await refreshAutoSwitchRules();
          } catch (e) { toast(e.message, "err"); }
        });
        row.querySelector("[data-del-as]").addEventListener("click", async () => {
          try {
            await rpc("delete_auto_switch", { process: r.process });
            toast(`✓ Removed rule for ${r.process}`);
            await refreshAutoSwitchRules();
          } catch (e) { toast(e.message, "err"); }
        });
        list.appendChild(row);
      }
    } catch (_) {}
  }

  async function boot() {
    applyTheme(state.theme);
    wire();
    requestAnimationFrame(animLoop);
    try {
      await refreshBootstrap(true);
      await initCommunityLocales();
      pushLog("BOOT", `InferTune Studio online (${state.mode})`, "ok");
      connectSse();
      // Auto-discover & auto-connect local inference endpoints immediately in background.
      autoDiscoverInference(true);
    } catch (e) {
      toast(`Bootstrap failed: ${e.message}`, "err");
    }
  }
  boot();
})();
