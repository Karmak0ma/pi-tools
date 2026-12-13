/*
 * course.js — shared code for every page of the course.
 *
 * Why one plain script (no modules, no framework, no bundler):
 * the course must open by double-clicking an HTML file. Browsers block
 * ES module imports on file:// URLs, so we expose one global object,
 * `ML`, and every page loads this file with a normal <script> tag.
 *
 * What lives here:
 *  1. MODULES: the single source of truth for the table of contents.
 *     The sidebar, the index cards and the prev/next links are all
 *     generated from it, so adding a page means editing ONE list.
 *  2. Small helpers for canvas figures (HiDPI setup, coordinate mapping,
 *     axes, colors, seeded random numbers, animation loops that pause
 *     when off-screen).
 * Each page keeps its own figure code inline, close to the text that
 * explains it, because the explanation and the drawing change together.
 */
(function () {
  "use strict";

  // ------------------------------------------------------------------
  // 1. Table of contents
  // ------------------------------------------------------------------
  const MODULES = [
    { part: "Part 1 — Foundations" },
    { id: "01", file: "01-what-is-learning.html", title: "What is machine learning?", desc: "Data, model, loss, optimizer: the four parts of every ML system." },
    { id: "02", file: "02-gradient-descent.html", title: "Gradient descent", desc: "How a model improves itself one small step at a time." },
    { id: "03", file: "03-generalization.html", title: "Generalization and overfitting", desc: "Why fitting the training data is the easy part." },
    { id: "04", file: "04-probability-view.html", title: "The probability view", desc: "Likelihood, softmax and cross-entropy: where loss functions come from." },
    { id: "05", file: "05-neural-networks.html", title: "Neural networks and backpropagation", desc: "Stacking simple functions, and the chain rule that trains them." },
    { part: "Part 2 — The model zoo" },
    { id: "06", file: "06-classical-ml.html", title: "Classical ML", desc: "Linear models, trees, boosting, k-NN, clustering, PCA." },
    { id: "07", file: "07-deep-architectures.html", title: "Deep architectures", desc: "CNNs, RNNs, state-space models, graph networks, transformers: one idea of inductive bias." },
    { id: "08", file: "08-generative-models.html", title: "Generative models", desc: "Autoencoders, VAEs, GANs and diffusion." },
    { id: "09", file: "09-reinforcement-learning.html", title: "Reinforcement learning", desc: "Learning from reward instead of labels." },
    { part: "Part 3 — ML in the real world" },
    { id: "10", file: "10-industrial-ml.html", title: "ML in industry", desc: "Predictive maintenance, anomaly detection, forecasting, visual inspection, optimization." },
    { id: "11", file: "11-physics-simulation.html", title: "ML for physics and simulation", desc: "Surrogates, PINNs, neural operators, graph simulators, digital twins." },
    { part: "Part 4 — Building models" },
    { id: "12", file: "12-training.html", title: "How to train a model", desc: "The full workflow, from raw data to a model you can trust." },
    { id: "13", file: "13-fine-tuning.html", title: "Fine-tuning", desc: "Transfer learning, LoRA, instruction tuning, RLHF and DPO." },
    { part: "Part 5 — Inside LLMs" },
    { id: "14", file: "14-what-is-an-llm.html", title: "What is a language model?", desc: "Next-token prediction from n-grams to transformers, pre-training, statelessness, and the full path from text to text." },
    { id: "15", file: "15-tokens-embeddings.html", title: "Tokens and embeddings", desc: "How text becomes vectors: tokenization, embedding tables, positions." },
    { id: "16", file: "16-attention.html", title: "Attention and the transformer block", desc: "Queries, keys and values, multi-head attention, the causal mask, MLP and MoE." },
    { id: "17", file: "17-inference.html", title: "LLM inference", desc: "Prefill and decode, the KV cache, sampling, quantization, batching, speculative decoding." },
    { part: "Part 6 — Retrieval and RAG" },
    { id: "18", file: "18-vectors-similarity.html", title: "Vectors and semantic similarity", desc: "Embedding models, cosine similarity, contrastive training, vector indexes." },
    { id: "19", file: "19-search-ranking.html", title: "Search and ranking", desc: "BM25, dense and hybrid search, rerankers, and how to measure search quality." },
    { id: "20", file: "20-rag.html", title: "RAG techniques", desc: "From naive RAG to query rewriting, contextual retrieval, GraphRAG and agentic RAG." },
    { id: "21", file: "21-ingestion.html", title: "Data ingestion pipelines", desc: "Parsing, cleaning, chunking, metadata, indexing and keeping the index fresh." },
  ];

  /** Find where this page is. Pages declare <body data-module="03">. */
  function currentIndex() {
    const id = document.body.dataset.module;
    return MODULES.findIndex((m) => m.id === id);
  }

  /**
   * Pages live in /modules/, the index lives at the root. We need the
   * right relative path prefix for links in both places.
   */
  function prefixes() {
    const inModules = !!document.body.dataset.module;
    return {
      mod: inModules ? "" : "modules/",
      root: inModules ? "../" : "",
    };
  }

  function buildSidebar() {
    const el = document.getElementById("sidebar");
    if (!el) return;
    const p = prefixes();
    const cur = document.body.dataset.module;
    let html = `<a class="brand" href="${p.root}index.html">ML from the ground up</a>`;
    for (const m of MODULES) {
      if (m.part) { html += `<div class="part">${m.part}</div>`; continue; }
      const active = m.id === cur ? " active" : "";
      html += `<a class="mod${active}" href="${p.mod}${m.file}"><span class="num">${m.id}</span>${m.title}</a>`;
    }
    el.innerHTML = html;
  }

  function buildPager() {
    const el = document.getElementById("pager");
    if (!el) return;
    const lessons = MODULES.filter((m) => !m.part);
    const i = lessons.findIndex((m) => m.id === document.body.dataset.module);
    if (i < 0) return;
    const prev = lessons[i - 1], next = lessons[i + 1];
    el.className = "pager";
    el.innerHTML =
      (prev ? `<a class="prev" href="${prev.file}"><small>← Previous</small>${prev.id}. ${prev.title}</a>` : `<a class="prev" href="../index.html"><small>← Back</small>Course overview</a>`) +
      (next ? `<a class="next" href="${next.file}"><small>Next →</small>${next.id}. ${next.title}</a>` : `<a class="next" href="../index.html"><small>Done →</small>Course overview</a>`);
  }

  /** On the index page, render one card per lesson, grouped by part. */
  function buildIndexCards() {
    const el = document.getElementById("toc");
    if (!el) return;
    let html = "";
    let open = false;
    for (const m of MODULES) {
      if (m.part) {
        if (open) html += "</div>";
        html += `<h2>${m.part}</h2><div class="cards">`;
        open = true;
        continue;
      }
      html += `<a class="card" href="modules/${m.file}"><span class="num">${m.id}</span><span class="t">${m.title}</span><span class="d">${m.desc}</span></a>`;
    }
    if (open) html += "</div>";
    el.innerHTML = html;
  }

  // ------------------------------------------------------------------
  // 2. Figure helpers
  // ------------------------------------------------------------------

  /** Read the palette from CSS so canvas and text always match. */
  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  const C = {};
  function loadColors() {
    Object.assign(C, {
      bg: cssVar("--bg"), card: cssVar("--bg-card"), border: cssVar("--border"),
      text: cssVar("--text"), dim: cssVar("--text-dim"),
      blue: cssVar("--accent"), orange: cssVar("--accent-2"), green: cssVar("--accent-3"),
      red: cssVar("--accent-4"), purple: cssVar("--accent-5"),
    });
  }
  loadColors();

  /**
   * Prepare a canvas for sharp drawing on HiDPI screens.
   * The CSS size decides the layout; we scale the backing store by
   * devicePixelRatio and return a context in CSS pixels, so figure code
   * never has to think about the ratio.
   * Returns { ctx, w, h } and re-runs `onResize` when the size changes.
   */
  function setupCanvas(canvas, onResize) {
    const ctx = canvas.getContext("2d");
    const state = { ctx, w: 0, h: 0, canvas };
    // `silent` is used for the first, synchronous fit: the caller has not
    // received `state` yet (const st = setupCanvas(...)), so calling
    // onResize now would hit a temporal-dead-zone error. ResizeObserver
    // fires once right after observe(), which does the first redraw.
    function fit(silent) {
      const r = canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.max(1, Math.round(r.width * dpr));
      canvas.height = Math.max(1, Math.round(r.height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      state.w = r.width; state.h = r.height;
      if (onResize && silent !== true) onResize(state);
    }
    fit(true);
    if (window.ResizeObserver) new ResizeObserver(() => fit()).observe(canvas);
    return state;
  }

  /**
   * A 2-D plot area that maps "data" coordinates to canvas pixels.
   * Most figures in the course are x/y plots, so this removes a lot of
   * repeated arithmetic. `pad` leaves room for axis labels.
   */
  class Plot {
    constructor(state, xmin, xmax, ymin, ymax, pad = 34) {
      this.s = state;
      this.xmin = xmin; this.xmax = xmax; this.ymin = ymin; this.ymax = ymax;
      this.pad = pad;
    }
    get ctx() { return this.s.ctx; }
    get left() { return this.pad; }
    get right() { return this.s.w - 10; }
    get top() { return 10; }
    get bottom() { return this.s.h - this.pad + 6; }
    X(x) { return this.left + (x - this.xmin) / (this.xmax - this.xmin) * (this.right - this.left); }
    Y(y) { return this.bottom - (y - this.ymin) / (this.ymax - this.ymin) * (this.bottom - this.top); }
    /** Inverse mapping, used for mouse interaction. */
    invX(px) { return this.xmin + (px - this.left) / (this.right - this.left) * (this.xmax - this.xmin); }
    invY(py) { return this.ymin + (this.bottom - py) / (this.bottom - this.top) * (this.ymax - this.ymin); }

    clear() { this.ctx.clearRect(0, 0, this.s.w, this.s.h); }

    axes(xlabel = "", ylabel = "", ticks = true) {
      const c = this.ctx;
      c.strokeStyle = C.border; c.lineWidth = 1;
      c.beginPath();
      c.moveTo(this.left, this.top); c.lineTo(this.left, this.bottom); c.lineTo(this.right, this.bottom);
      c.stroke();
      c.fillStyle = C.dim; c.font = "11px system-ui";
      if (ticks) {
        c.textAlign = "center"; c.textBaseline = "top";
        for (const t of niceTicks(this.xmin, this.xmax, 6)) c.fillText(fmt(t), this.X(t), this.bottom + 4);
        c.textAlign = "right"; c.textBaseline = "middle";
        for (const t of niceTicks(this.ymin, this.ymax, 5)) c.fillText(fmt(t), this.left - 5, this.Y(t));
      }
      c.textAlign = "right"; c.textBaseline = "bottom";
      if (xlabel) c.fillText(xlabel, this.right, this.bottom - 3);
      c.save(); c.translate(this.left + 12, this.top); c.rotate(-Math.PI / 2);
      c.textAlign = "right"; c.textBaseline = "bottom";
      if (ylabel) c.fillText(ylabel, 0, 0);
      c.restore();
    }

    /** Draw y = f(x) as a polyline. */
    func(f, color, width = 2, steps = 200) {
      const c = this.ctx;
      c.strokeStyle = color; c.lineWidth = width;
      c.beginPath();
      let started = false;
      for (let i = 0; i <= steps; i++) {
        const x = this.xmin + (this.xmax - this.xmin) * i / steps;
        const y = f(x);
        if (!isFinite(y)) { started = false; continue; }
        const py = Math.max(-1e4, Math.min(1e4, this.Y(y)));
        if (!started) { c.moveTo(this.X(x), py); started = true; } else c.lineTo(this.X(x), py);
      }
      // Clip so steep curves do not draw over the axis labels.
      c.save();
      const path = new Path2D();
      path.rect(this.left, this.top, this.right - this.left, this.bottom - this.top);
      c.clip(path);
      c.stroke();
      c.restore();
    }

    /** Draw a series given as arrays of x and y. */
    line(xs, ys, color, width = 2) {
      const c = this.ctx;
      c.strokeStyle = color; c.lineWidth = width;
      c.beginPath();
      for (let i = 0; i < xs.length; i++) {
        const px = this.X(xs[i]), py = this.Y(ys[i]);
        if (i === 0) c.moveTo(px, py); else c.lineTo(px, py);
      }
      c.stroke();
    }

    dot(x, y, color, r = 4, stroke) {
      const c = this.ctx;
      c.fillStyle = color;
      c.beginPath(); c.arc(this.X(x), this.Y(y), r, 0, Math.PI * 2); c.fill();
      if (stroke) { c.strokeStyle = stroke; c.lineWidth = 1.5; c.stroke(); }
    }

    /** Clip subsequent drawing to the plot area (call inside save/restore). */
    clip() {
      const c = this.ctx;
      c.beginPath(); c.rect(this.left, this.top, this.right - this.left, this.bottom - this.top); c.clip();
    }
  }

  /** Pick ~n round tick values between a and b (1, 2, 5 × 10^k steps). */
  function niceTicks(a, b, n) {
    const span = b - a;
    if (span <= 0) return [];
    const raw = span / n;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const norm = raw / mag;
    const step = (norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10) * mag;
    const out = [];
    for (let t = Math.ceil(a / step) * step; t <= b + 1e-9; t += step) out.push(Math.abs(t) < 1e-12 ? 0 : t);
    return out;
  }

  function fmt(v) {
    // Short labels: "1e4" / "1e-3" instead of JS's "1e+4", plain integers up to 9999.
    if (Math.abs(v) >= 10000 || (Math.abs(v) < 0.01 && v !== 0)) return v.toExponential(0).replace("e+", "e");
    if (Math.abs(v) >= 1000) return String(Math.round(v));
    return String(+v.toFixed(2));
  }

  /**
   * Seeded random numbers (mulberry32). Figures use a seed so that the
   * "random" dataset is the same every time the reader reloads, which
   * makes the text ("notice the point at the far right...") stay true.
   */
  function rng(seed = 1) {
    let a = seed >>> 0;
    const next = () => {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
    next.normal = () => {
      // Box–Muller transform: two uniforms -> one standard normal.
      let u = 0; while (u === 0) u = next();
      return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * next());
    };
    next.range = (lo, hi) => lo + (hi - lo) * next();
    return next;
  }

  /**
   * Run `step(dt)` every animation frame, but only while the canvas is
   * visible. A long page can hold ~6 animations; running them all at
   * once off-screen would waste CPU and battery for nothing.
   * Returns { start, stop, running } so buttons can control it.
   */
  function loop(el, step) {
    let visible = true, wanted = true, raf = 0, last = 0;
    function frame(t) {
      const dt = last ? Math.min(0.05, (t - last) / 1000) : 0.016;
      last = t;
      step(dt);
      raf = requestAnimationFrame(frame);
    }
    function sync() {
      const shouldRun = visible && wanted;
      if (shouldRun && !raf) { last = 0; raf = requestAnimationFrame(frame); }
      if (!shouldRun && raf) { cancelAnimationFrame(raf); raf = 0; }
    }
    if (window.IntersectionObserver) {
      new IntersectionObserver((es) => { visible = es[0].isIntersecting; sync(); }).observe(el);
    }
    sync();
    return {
      start() { wanted = true; sync(); },
      stop() { wanted = false; sync(); },
      get running() { return wanted; },
    };
  }

  /**
   * Bind a range input to a callback and a sibling <output> element.
   * Saves boilerplate: every slider in the course shows its value.
   */
  function slider(id, onChange, format = (v) => v) {
    const el = document.getElementById(id);
    const out = document.querySelector(`output[for="${id}"]`);
    const update = () => {
      const v = parseFloat(el.value);
      if (out) out.textContent = format(v);
      onChange(v);
    };
    el.addEventListener("input", update);
    update();
    return el;
  }

  /** Linear interpolation between two hex colors; t in [0, 1]. */
  function mix(hexA, hexB, t) {
    const a = parseInt(hexA.slice(1), 16), b = parseInt(hexB.slice(1), 16);
    const r = Math.round(((a >> 16) & 255) * (1 - t) + ((b >> 16) & 255) * t);
    const g = Math.round(((a >> 8) & 255) * (1 - t) + ((b >> 8) & 255) * t);
    const bl = Math.round((a & 255) * (1 - t) + (b & 255) * t);
    return `rgb(${r},${g},${bl})`;
  }

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const sigmoid = (z) => 1 / (1 + Math.exp(-z));

  // Build navigation as soon as the DOM exists.
  document.addEventListener("DOMContentLoaded", () => {
    buildSidebar();
    buildPager();
    buildIndexCards();
  });

  window.ML = { MODULES, C, setupCanvas, Plot, niceTicks, rng, loop, slider, mix, clamp, sigmoid };
})();
