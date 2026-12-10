"use strict";

(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function svgEl(tag, attrs, text) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined) node.textContent = String(text);
    return node;
  }

  /* ========================================================================
     0. MASTHEAD SCROLL POLISH
     ======================================================================== */
  const masthead = document.getElementById("masthead");
  function syncMasthead() {
    if (!masthead) return;
    masthead.classList.toggle("is-scrolled", window.scrollY > 36);
  }
  window.addEventListener("scroll", syncMasthead, { passive: true });
  syncMasthead();

  /* ========================================================================
     1. HERO: 5-LAYER SPATIAL SWISS CONSTRUCTIVIST ENGINE
        Plane 0 (0.25x): Perspective grid + wall cast shadows
        Plane 1 (0.58x): Mid-back Beethoven arcs + Axis A (-30°) bars
        Plane 2 (0.90x): Sculptural luminous "context"
        Plane 3 (1.14x): Stepped-forward luminous "bridge"
        Plane 4 (1.58x): Foreground Axis B (+60°) slicing bars & bone wires OVER type!
     ======================================================================== */
  const arcRings = Array.from(document.querySelectorAll(".arc-ring, .arc-ring-shadow"));
  const diagBars = Array.from(document.querySelectorAll(".diag-bar, .fore-bar"));
  const farPlane = document.getElementById("farPlane");
  const wallShadowPlane = document.getElementById("wallShadowPlane");
  const midBackPlane = document.getElementById("midBackPlane");
  const typePlaneBack = document.getElementById("typePlaneBack");
  const typePlaneFront = document.getElementById("typePlaneFront");
  const forePlane = document.getElementById("forePlane");
  const intersectionLayer = document.getElementById("intersectionLayer");
  const heroLiveNode = document.getElementById("heroLiveNode");
  const pulseTrigger = document.getElementById("pulseTrigger");
  const motionToggle = document.getElementById("motionToggle");
  const shockwaveRing = document.getElementById("shockwaveRing");
  const pulseTargets = Array.from(document.querySelectorAll(".arc-pulse-target"));

  // Exact analytical intersections of Axis A (-30°) and Axis B (+60°) rails in diagSystem local space
  const degA = (-30 * Math.PI) / 180;
  const degB = (60 * Math.PI) / 180;
  const cosA = Math.cos(degA), sinA = Math.sin(degA);
  const cosB = Math.cos(degB), sinB = Math.sin(degB);

  const railOffsetsA = [-168, -58, 68, 196];
  const railOffsetsB = [-195, -64, 76, 215];
  const semanticAnchors = [
    { aIdx: 0, bIdx: 0, label: "wikitrace · raw→insight" },
    { aIdx: 1, bIdx: 1, label: "prov · semirings" },
    { aIdx: 2, bIdx: 2, label: "compass · opa gate" },
    { aIdx: 1, bIdx: 2, label: "memevolve · gen 02" },
    { aIdx: 2, bIdx: 1, label: "openfga · revoke" },
    { aIdx: 1, bIdx: 0, label: "coevo · route graph" }
  ];

  // For perpendicular rotated lines:
  // In Axis A frame: y_A = yA; in Axis B frame (+90° relative to A): x_A = -yB!
  // Let's convert local (u = -yB, v = yA) from Axis A back to diagSystem coordinates.
  const anchorNodes = semanticAnchors.map((item) => {
    const yA = railOffsetsA[item.aIdx];
    const yB = railOffsetsB[item.bIdx];
    // Point in diagSystem where rotated(-30) has y=yA and rotated(60) has y=yB:
    // Because rot(60) = rot(-30 + 90): u_B = v_A, v_B = -u_A  => u_A = -yB, v_A = yA
    const uA = -yB;
    const vA = yA;
    const x = uA * cosA - vA * sinA;
    const y = uA * sinA + vA * cosA;
    const g = svgEl("g", { transform: `translate(${x.toFixed(1)}, ${y.toFixed(1)})`, opacity: "0" });
    g.append(
      svgEl("circle", { class: "ix-ring", r: "11" }),
      svgEl("circle", { class: "ix-core", r: "4.2" }),
      svgEl("line", { class: "ix-cross", x1: "-3", y1: "0", x2: "3", y2: "0" }),
      svgEl("line", { class: "ix-cross", x1: "0", y1: "-3", x2: "0", y2: "3" })
    );
    const pillW = Math.max(122, item.label.length * 6.8 + 16);
    g.append(
      svgEl("rect", { class: "ix-label-bg", x: "16", y: "-10", width: pillW.toFixed(0), height: "20" }),
      svgEl("text", { class: "ix-label-text", x: "23", y: "3.5" }, item.label)
    );
    if (intersectionLayer) intersectionLayer.append(g);
    return { ...item, x, y, uA, vA, uB: yA, vB: yB, el: g };
  });

  let heroPaused = reducedMotion;
  let elapsed = 0;
  let lastTs = performance.now();
  let pointerX = 0.5;
  let pointerY = 0.5;
  let smoothPX = 0.5;
  let smoothPY = 0.5;

  window.addEventListener("pointermove", (e) => {
    pointerX = e.clientX / Math.max(1, window.innerWidth);
    pointerY = e.clientY / Math.max(1, window.innerHeight);
  }, { passive: true });

  function updateHeroFrame(t) {
    smoothPX += (pointerX - smoothPX) * 0.065;
    smoothPY += (pointerY - smoothPY) * 0.065;
    const scrollRatio = Math.min(1.5, window.scrollY / Math.max(1, window.innerHeight));
    const dx = (smoothPX - 0.5) * 2; // -1..+1
    const dy = (smoothPY - 0.5) * 2;
    const parallaxDeg = dx * 3.2;

    // 5-Plane True Z-Depth Camera Parallax + Scroll-Driven Z-Separation
    if (farPlane) {
      farPlane.setAttribute("transform", `translate(${(dx * -10).toFixed(1)}, ${(dy * -7 + scrollRatio * 22).toFixed(1)})`);
    }
    if (wallShadowPlane) {
      wallShadowPlane.setAttribute("transform", `translate(${(dx * -16).toFixed(1)}, ${(dy * -12 + scrollRatio * 34).toFixed(1)})`);
    }
    if (midBackPlane) {
      midBackPlane.setAttribute("transform", `translate(${(dx * -24).toFixed(1)}, ${(dy * -16 + scrollRatio * 48).toFixed(1)})`);
    }
    if (typePlaneBack) {
      typePlaneBack.setAttribute("transform", `translate(${(dx * 16).toFixed(1)}, ${(dy * 10 - scrollRatio * 24).toFixed(1)})`);
    }
    if (typePlaneFront) {
      typePlaneFront.setAttribute("transform", `translate(${(dx * 28).toFixed(1)}, ${(dy * 18 - scrollRatio * 46).toFixed(1)})`);
    }
    if (forePlane) {
      forePlane.setAttribute("transform", `translate(${(dx * 46).toFixed(1)}, ${(dy * 30 - scrollRatio * 72).toFixed(1)})`);
    }

    for (const ring of arcRings) {
      const speed = Number(ring.dataset.speed || 0.015);
      const dir = Number(ring.dataset.dir || 1);
      const deg = (t * speed * 18 * dir) + (scrollRatio * 22 * dir) + (parallaxDeg * dir * 0.7);
      ring.setAttribute("transform", `rotate(${deg.toFixed(2)})`);
    }

    const barRangesA = [];
    const barRangesB = [];
    for (const bar of diagBars) {
      const base = Number(bar.dataset.base || 0);
      const amp = Number(bar.dataset.amp || 120);
      const phase = Number(bar.dataset.phase || 0);
      const axis = bar.dataset.axis;
      const shift = Math.sin(t * 0.42 + phase) * amp + (scrollRatio * (axis === "a" ? 80 : -80));
      const nextX = base + shift;
      bar.setAttribute("x", nextX.toFixed(1));
      const w = Number(bar.getAttribute("width") || 200);
      if (axis === "a") barRangesA.push([nextX, nextX + w]);
      else barRangesB.push([nextX, nextX + w]);
    }

    let strongest = null;
    let strongestScore = 0;
    for (let i = 0; i < anchorNodes.length; i++) {
      const node = anchorNodes[i];
      const [a0, a1] = barRangesA[node.aIdx] || [0, 0];
      const [b0, b1] = barRangesB[node.bIdx] || [0, 0];
      const inA = node.uA >= a0 - 30 && node.uA <= a1 + 30;
      const inB = node.uB >= b0 - 30 && node.uB <= b1 + 30;
      // Smooth pulse wave synchronized with geometric overlap so at least 1-2 crisp nodes stay vivid
      const harmonic = 0.5 + 0.5 * Math.sin(t * 0.85 + i * 1.15);
      const score = (inA && inB ? 0.96 : (inA || inB ? 0.35 + harmonic * 0.55 : harmonic * 0.25));
      const opacity = score > 0.55 ? Math.min(1, (score - 0.45) * 2.1) : 0;
      node.el.setAttribute("opacity", opacity.toFixed(2));
      if (score > strongestScore) {
        strongestScore = score;
        strongest = node;
      }
    }
    if (strongest && heroLiveNode && strongestScore > 0.65) {
      heroLiveNode.textContent = "交汇锁定 · " + strongest.label;
    }
  }

  function triggerShockwave() {
    if (shockwaveRing) {
      shockwaveRing.classList.remove("is-firing");
      void shockwaveRing.getBoundingClientRect();
      shockwaveRing.classList.add("is-firing");
    }
    for (const el of pulseTargets) el.classList.add("is-pulsing");
    window.setTimeout(() => {
      for (const el of pulseTargets) el.classList.remove("is-pulsing");
    }, 980);
  }

  if (pulseTrigger) {
    pulseTrigger.addEventListener("click", triggerShockwave);
  }

  if (motionToggle) {
    if (heroPaused) {
      motionToggle.setAttribute("aria-pressed", "true");
      motionToggle.textContent = "继续几何";
    }
    motionToggle.addEventListener("click", () => {
      heroPaused = !heroPaused;
      motionToggle.setAttribute("aria-pressed", String(heroPaused));
      motionToggle.textContent = heroPaused ? "继续几何" : "暂停几何";
    });
  }

  // Initial static composition render so first paint is immediate even under reduced motion
  updateHeroFrame(1.4);

  /* ========================================================================
     2. STUDIO PEEKING EYES CONTROLLER
        (1) Smooth cursor-reactive 2D eye tracking
        (2) Proximity right-eye wink + natural periodic blink
        (3) Shy duck-and-peek behind the warm bone "Bridge" card
     ======================================================================== */
  const peekingEyes = document.getElementById("peekingEyes");
  const gazeLeft = document.getElementById("gazeLeft");
  const gazeRight = document.getElementById("gazeRight");
  const lidLeft = document.getElementById("lidLeft");
  const lidRight = document.getElementById("lidRight");
  const efLaunch = document.getElementById("efLaunch");

  let mouseX = window.innerWidth * 0.5;
  let mouseY = window.innerHeight * 0.5;
  let curLX = 0, curLY = 0, curRX = 0, curRY = 0;
  let lastWinkAt = 0;
  let duckTimer = null;
  let forceLookUpLeft = false;

  function blinkEye(lid, durationMs) {
    if (!lid || reducedMotion) return;
    lid.setAttribute("height", "96");
    window.setTimeout(() => lid.setAttribute("height", "0"), durationMs);
  }

  function triggerWink() {
    const now = performance.now();
    if (now - lastWinkAt < 2600) return;
    lastWinkAt = now;
    blinkEye(lidRight, 190);
  }

  function triggerDuckAndPeek() {
    if (!peekingEyes) return;
    peekingEyes.classList.add("is-ducked");
    window.clearTimeout(duckTimer);
    duckTimer = window.setTimeout(() => {
      peekingEyes.classList.remove("is-ducked");
      window.setTimeout(() => blinkEye(lidRight, 160), 260);
    }, 1050);
  }

  if (efLaunch) {
    efLaunch.addEventListener("pointerenter", () => { forceLookUpLeft = true; });
    efLaunch.addEventListener("pointerleave", () => { forceLookUpLeft = false; });
  }

  if (peekingEyes) {
    peekingEyes.addEventListener("pointerenter", triggerDuckAndPeek);
    peekingEyes.addEventListener("click", triggerDuckAndPeek);
    peekingEyes.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        triggerDuckAndPeek();
      }
    });
  }

  window.addEventListener("pointermove", (e) => {
    mouseX = e.clientX;
    mouseY = e.clientY;
    if (peekingEyes && !reducedMotion) {
      const rect = peekingEyes.getBoundingClientRect();
      const cx = rect.left + rect.width * 0.5;
      const cy = rect.top + rect.height * 0.5;
      const dist = Math.hypot(mouseX - cx, mouseY - cy);
      if (dist > 75 && dist < 195) triggerWink();
    }
  }, { passive: true });

  // Occasional subtle natural double-eye blink
  if (!reducedMotion) {
    window.setInterval(() => {
      if (document.hidden) return;
      blinkEye(lidLeft, 130);
      blinkEye(lidRight, 130);
    }, 5400);
  }

  function updateEyes() {
    if (!peekingEyes || !gazeLeft || !gazeRight) return;
    const rect = peekingEyes.getBoundingClientRect();
    if (rect.width === 0) return;

    const maxTravel = 13.5;
    let txL = 0, tyL = 0, txR = 0, tyR = 0;

    if (forceLookUpLeft) {
      txL = -11.5; tyL = -8.5;
      txR = -11.5; tyR = -8.5;
    } else {
      const leftCx = rect.left + rect.width * (66 / 240);
      const rightCx = rect.left + rect.width * (174 / 240);
      const eyeCy = rect.top + rect.height * (66 / 120);

      const dLX = mouseX - leftCx;
      const dLY = mouseY - eyeCy;
      const distL = Math.hypot(dLX, dLY) || 1;
      const magL = Math.min(maxTravel, distL / 18);
      txL = (dLX / distL) * magL;
      tyL = (dLY / distL) * magL;

      const dRX = mouseX - rightCx;
      const dRY = mouseY - eyeCy;
      const distR = Math.hypot(dRX, dRY) || 1;
      const magR = Math.min(maxTravel, distR / 18);
      txR = (dRX / distR) * magR;
      tyR = (dRY / distR) * magR;
    }

    const ease = reducedMotion ? 1 : 0.16;
    curLX += (txL - curLX) * ease;
    curLY += (tyL - curLY) * ease;
    curRX += (txR - curRX) * ease;
    curRY += (tyR - curRY) * ease;

    gazeLeft.setAttribute("transform", `translate(${curLX.toFixed(2)}, ${curLY.toFixed(2)})`);
    gazeRight.setAttribute("transform", `translate(${curRX.toFixed(2)}, ${curRY.toFixed(2)})`);
  }

  /* ========================================================================
     4. UNIFIED 60FPS ANIMATION LOOP
     ======================================================================== */
  function tick(now) {
    const dt = Math.min(0.05, (now - lastTs) / 1000);
    lastTs = now;
    if (!heroPaused && !document.hidden) {
      elapsed += dt;
      updateHeroFrame(elapsed);
    }
    updateEyes();
    window.requestAnimationFrame(tick);
  }
  window.requestAnimationFrame(tick);
})();
