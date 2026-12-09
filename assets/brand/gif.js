// Shared README GIF runtime on a 1920x1080 SGON instrument stage.
// Matches the claude-mozg-pipelines GIF grammar: Morse timing (60 ms unit), exact cubic-bezier
// curves, enamel command band with typed CLI + lockup, instrument corner ticks, and step captions.
(function () {
  "use strict";

  function bezier(x1, y1, x2, y2) {
    const cx = 3 * x1, bx = 3 * (x2 - x1) - cx, ax = 1 - cx - bx;
    const cy = 3 * y1, by = 3 * (y2 - y1) - cy, ay = 1 - cy - by;
    const sx = (t) => ((ax * t + bx) * t + cx) * t;
    const sy = (t) => ((ay * t + by) * t + cy) * t;
    const dx = (t) => (3 * ax * t + 2 * bx) * t + cx;
    return (x) => {
      if (x <= 0) return 0;
      if (x >= 1) return 1;
      let t = x;
      for (let i = 0; i < 8; i++) {
        const err = sx(t) - x;
        const d = dx(t);
        if (Math.abs(err) < 1e-6 || Math.abs(d) < 1e-6) break;
        t -= err / d;
      }
      return sy(Math.min(1, Math.max(0, t)));
    };
  }

  const EASE = {
    key: bezier(0.2, 0.7, 0.2, 1),
    press: bezier(0.5, 0, 0.75, 0),
    track: bezier(0.65, 0, 0.35, 1),
    linear: (x) => x,
  };

  // Morse timing: every duration is a multiple of the 60 ms unit.
  const UNIT = 0.06;
  const DUR = { dot: UNIT, dash: 3 * UNIT, word: 7 * UNIT, phrase: 21 * UNIT };

  function seg(t, start, dur, ease = EASE.key) {
    if (dur <= 0) return t >= start ? 1 : 0;
    return ease(Math.min(1, Math.max(0, (t - start) / dur)));
  }

  function el(tag, cls, parent, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    if (parent) parent.append(node);
    return node;
  }

  function icons(root = document) {
    const slots = [...root.querySelectorAll("[data-icon]")];
    return Promise.all(slots.map(async (slot) => {
      const name = slot.dataset.icon;
      const res = await fetch(`kit/icons/${name}.svg`);
      if (!res.ok) throw new Error(`gif: no icon kit/icons/${name}.svg (HTTP ${res.status})`);
      slot.classList.add("g-icon");
      slot.innerHTML = (await res.text()).replace(/<!--.*?-->/s, "");
    }));
  }

  function show(node, t, at, dur = DUR.dash * 2) {
    const k = seg(t, at, dur);
    node.style.opacity = k;
    node.style.translate = `0 ${(1 - k) * -8}px`;
    return k;
  }

  function draw(path, k) {
    const len = path.getTotalLength();
    path.style.strokeDasharray = `${len} ${len}`;
    path.style.strokeDashoffset = len * (1 - k);
    return path.getPointAtLength(len * k);
  }

  function type(node, text, t, at, rate = 0.045) {
    const n = Math.max(0, Math.min(text.length, Math.floor((t - at) / rate)));
    node.textContent = text.slice(0, n);
    return t >= at && n < text.length;
  }

  function start({ cmd, cmds, steps, duration, setup, render, typeAt = 0.3 }) {
    if (!Array.isArray(steps) || !steps.length) {
      throw new Error("gif: steps must be a non-empty array of {at, caption}");
    }
    const tail = DUR.word * 3; // hold the final frame before looping
    const total = duration + tail;
    window.__duration = total;

    const stage = document.querySelector(".g-stage");
    if (!stage) throw new Error("gif: the page needs a .g-stage element");
    stage.style.transform = `scale(${innerWidth / 1920})`;

    const band = el("div", "g-band", stage);
    band.dataset.theme = "enamel";
    el("span", "g-prompt", band, "$");
    const cmdNode = el("span", "g-cmd", band);
    const cursor = el("span", "g-cursor", band);
    const lockup = el("span", "g-lockup", band);
    const mark = el("img", "", lockup);
    mark.src = "logo/relay-mark-enamel.svg";
    mark.alt = "";
    el("b", "", lockup, "relay");
    el("span", "by", lockup, "by SGON.AI");

    const ticks = el("div", "g-ticks", stage.querySelector(".g-body"));
    for (let i = 0; i < 4; i++) el("i", "", ticks);

    const foot = el("div", "g-foot", stage);
    const capBox = el("div", "g-caption", foot);
    const caps = steps.map((s) => el("p", "", capBox, s.caption));
    const stepNode = el("span", "g-step", foot);

    const scene = setup ? setup() || {} : {};
    const g = { cmdNode, cursor, caps, stepNode };

    window.render = (t) => {
      if (Array.isArray(cmds) && cmds.length) {
        const active = [...cmds].reverse().find((c) => t >= c.at) || cmds[0];
        const typing = type(cmdNode, active.text, t, active.at);
        cursor.style.opacity = t < cmds[0].at || typing ? 1 : 0;
      } else {
        const typing = type(cmdNode, cmd || "", t, typeAt);
        cursor.style.opacity = typing || t < typeAt ? 1 : 0;
      }
      let cur = 0;
      steps.forEach((st, i) => { if (t >= st.at) cur = i; });
      caps.forEach((c, i) => {
        const next = steps[i + 1] ? steps[i + 1].at : Infinity;
        c.style.opacity = i === cur ? seg(t, steps[i].at, DUR.dash * 2) : 0;
        if (t >= next) c.style.opacity = 0;
      });
      stepNode.textContent = `Step ${cur + 1} / ${steps.length}`;
      if (render) render(t, scene, g);
    };

    const faces = [
      '800 44px "Archivo"',
      '700 44px "Archivo"',
      '600 32px "Archivo"',
      '400 32px "Readex Pro"',
      '500 36px "JetBrains Mono"',
    ];
    Promise.all([
      ...faces.map((f) => document.fonts.load(f)),
      document.fonts.ready,
      icons(stage),
      mark.decode(),
      scene.ready,
    ]).then(() => {
      const q = new URLSearchParams(location.search);
      const tInit = q.has("t") ? Number(q.get("t")) : 0;
      window.render(tInit);
      window.__ready = true;
      if (q.get("drive") === "1" || q.has("t")) return;
      const t0 = performance.now();
      const tick = (now) => {
        window.render(((now - t0) / 1000) % total);
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });
  }

  window.G = { start, show, draw, type, icons, el, seg, DUR, EASE };
})();
