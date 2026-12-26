/* TarelGo Forge — the canvas. Vanilla JS + SVG, zero dependencies, no CDN.
 *
 * A graph is DATA: this editor only draws blocks and wires and talks to the
 * thin kernel API ({PANEL}/forge/api/*). Generation, validation, preview,
 * export and install all happen server-side in forge_core.py — the browser
 * never evaluates the graph, and the server never executes the result.
 *
 * House keyboard map: Del removes selection, Ctrl+Z / Ctrl+Y (or
 * Ctrl+Shift+Z) undo/redo, Ctrl+S save, Space+drag or middle-drag pans,
 * wheel zooms. Autosave every 30 s when dirty.
 */
(function () {
  "use strict";

  const CSRF = window.FORGE.csrf;
  const MAX_NODES = parseInt(window.FORGE.maxNodes || "200", 10);
  const svg = document.getElementById("canvas");
  const gEdges = document.getElementById("edges");
  const gNodes = document.getElementById("nodes");
  const mm = document.getElementById("minimap");
  const mmG = document.getElementById("mm");
  const mmView = document.getElementById("mmview");
  const statusEl = document.getElementById("status");
  const saveEl = document.getElementById("save-state");

  /* ------------------------------------------------ node definitions */
  const GROUPS = {
    Trigger: "amber", Action: "accent2", Condition: "purple", HITL: "red",
    Data: "accent", Memory: "green", Output: "amber", Surface: "muted",
  };
  const CH = ["telegram", "discord", "email", "panel"];
  const DEFS = {
    trigger: {group: "Trigger", label: "Trigger", fields: [
      {key: "event", type: "select", options: ["on_action", "on_load", "on_schedule", "on_webhook"], def: "on_action"},
      {key: "cron", type: "text", def: "", show: (p) => p.event === "on_schedule", tip: "Patrol-style cron for on_schedule"}]},
    action: {group: "Action", label: "Action", fields: [
      {key: "label", type: "text", def: "", tip: "Human-readable step name"},
      {key: "connect", type: "text", def: "", tip: "Connect id (CONNECT.md, tarelgo-connect/1.0)"},
      {key: "op", type: "text", def: "", tip: "Operation of the connect, e.g. places.search"},
      {key: "method", type: "select", options: ["GET", "POST", "PUT", "DELETE"], def: "GET", show: (p) => !p.connect},
      {key: "url", type: "text", def: "", show: (p) => !p.connect, tip: "Absolute http(s) URL for http_request"},
      {key: "side_effect", type: "check", def: false, tip: "true = human approval REQUIRED on the path before this step"}]},
    condition: {group: "Condition", label: "Condition", fields: [
      {key: "left", type: "text", def: "{status_code}"},
      {key: "op", type: "select", options: ["==", "!=", "contains", "regex", "gt", "lt"], def: "=="},
      {key: "right", type: "text", def: "200"}]},
    hitl: {group: "HITL", label: "wait_approval", fields: [
      {key: "channel", type: "select", options: CH, def: "panel"},
      {key: "timeout_sec", type: "number", def: 1800, tip: "30..86400"},
      {key: "fail_safe", type: "text", def: "reject", readonly: true, tip: "Silence is a NO"}]},
    data: {group: "Data", label: "Transform", fields: [
      {key: "op", type: "select", options: ["transform", "map", "filter"], def: "transform"},
      {key: "engine", type: "select", options: ["jsonpath", "jinja"], def: "jsonpath", tip: "Data-only, never eval"},
      {key: "expr", type: "textarea", def: "{text}"}]},
    memory: {group: "Memory", label: "Memory", fields: [
      {key: "op", type: "select", options: ["read", "write"], def: "read"},
      {key: "key", type: "text", def: "last_input", tip: "lowercase/digits/underscore"}]},
    output: {group: "Output", label: "Output", fields: [
      {key: "op", type: "select", options: ["notify", "return"], def: "notify"},
      {key: "channel", type: "select", options: CH, def: "panel", show: (p) => p.op === "notify"},
      {key: "message", type: "text", def: "", show: (p) => p.op === "notify"}]},
    end: {group: "Output", label: "End", fields: [
      {key: "result", type: "select", options: ["ok", "fail"], def: "ok"}]},
    register_action: {group: "Surface", label: "Action (surface)", fields: [
      {key: "name", type: "text", def: "run", tip: "Action-tree node name: lowercase/digits/underscore"},
      {key: "description", type: "textarea", def: "", tip: "Becomes the manifest description"}]},
    register_hook: {group: "Surface", label: "Kernel hook", fields: [
      {key: "hook", type: "select", options: ["before_llm_call", "after_llm_call", "before_tool_call", "after_tool_call", "provider_select"], def: "before_tool_call"}]},
  };

  /* --------------------------------------------------------- state */
  let graph = null;
  let state = {templates: {}, saved: [], allowInstall: false, publisher: "tarelgo"};
  let sel = null;            // {kind: "node"|"edge", id}
  let linkFrom = null;       // node id awaiting an input click
  let undoStack = [], redoStack = [];
  let dirty = false;
  const NW = 152, NH = 42;

  function newGraph(name) {
    return {name: name || "my-" + Math.random().toString(36).slice(2, 7),
            kind: "plugin", template: "adapter", version: "0.1.0",
            description: "", start: "",
            permissions: ["network"], roles: ["AIA"],
            nodes: [], edges: []};
  }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }
  function pushHistory() {
    undoStack.push(clone(graph));
    if (undoStack.length > 60) undoStack.shift();
    redoStack.length = 0;
  }
  function markDirty() {
    dirty = true;
    saveEl.textContent = "unsaved";
    saveEl.style.color = "var(--amber)";
  }
  function markSaved(msg) {
    dirty = false;
    saveEl.textContent = msg || "saved";
    saveEl.style.color = "var(--accent)";
  }
  function status(msg, cls) {
    statusEl.textContent = msg;
    statusEl.className = "mono " + (cls || "");
  }

  /* ------------------------------------------------------------ api */
  async function api(path, data) {
    const fd = new FormData();
    fd.append("_csrf", CSRF);
    for (const [k, v] of Object.entries(data || {})) fd.append(k, v);
    const r = await fetch(window.FORGE.api(path), {method: "POST", body: fd});
    const ct = r.headers.get("content-type") || "";
    if (!ct.includes("application/json")) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return {ok: true, blob: await r.blob(),
              disposition: r.headers.get("content-disposition") || ""};
    }
    const j = await r.json();
    if (!r.ok && !j.findings) throw Object.assign(new Error(j.error || ("HTTP " + r.status)), {resp: j});
    return j;
  }

  /* ------------------------------------------------------- rendering */
  const NS = "http://www.w3.org/2000/svg";
  function el(tag, attrs) {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    return e;
  }
  function nodeColor(t) { return getComputedStyle(document.documentElement)
    .getPropertyValue("--" + (GROUPS[(DEFS[t] || {}).group] || "muted")).trim() || "#888"; }

  function draw() {
    gNodes.textContent = "";
    gEdges.textContent = "";
    const byId = Object.fromEntries(graph.nodes.map(n => [n.id, n]));
    for (const e of graph.edges) {
      const a = byId[e.from], b = byId[e.to];
      if (!a || !b) continue;
      const x1 = a.x + NW, y1 = a.y + NH / 2, x2 = b.x, y2 = b.y + NH / 2;
      const dx = Math.max(40, Math.abs(x2 - x1) / 2);
      const path = el("path", {class: "edge" + (sel && sel.kind === "edge" && sel.id === e ? " sel" : ""),
        d: `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`,
        "marker-end": "url(#arrow)"});
      path.dataset.edge = JSON.stringify(graph.edges.indexOf(e));
      path.addEventListener("click", () => { sel = {kind: "edge", id: e}; draw(); inspect(); });
      gEdges.appendChild(path);
    }
    for (const n of graph.nodes) {
      const def = DEFS[n.type] || {label: n.type, group: "Surface"};
      const g = el("g", {class: "node" + (sel && sel.kind === "node" && sel.id === n.id ? " sel" : "")
                         + (n._err ? " err" : ""),
                        transform: `translate(${n.x},${n.y})`});
      const rect = el("rect", {class: "body", width: NW, height: NH, rx: 8});
      const dot = el("circle", {cx: 13, cy: NH / 2, r: 4.5, fill: nodeColor(n.type)});
      const title = el("text", {x: 24, y: 17});
      title.textContent = nodeTitle(n);
      const kind = el("text", {x: 24, y: 31, class: "kind"});
      kind.textContent = (def.label + (n.side_effect ? " \u26a1" : "")).slice(0, 22);
      g.appendChild(rect); g.appendChild(dot); g.appendChild(title); g.appendChild(kind);
      const inP = el("circle", {class: "port", cx: 0, cy: NH / 2, r: 5, "data-node": n.id});
      inP.addEventListener("click", (ev) => { ev.stopPropagation(); onInputPort(n.id); });
      const outP = el("circle", {class: "port" + (linkFrom === n.id ? " active" : ""),
                                 cx: NW, cy: NH / 2, r: 5, "data-node": n.id});
      outP.addEventListener("click", (ev) => { ev.stopPropagation();
        linkFrom = (linkFrom === n.id ? null : n.id); status(linkFrom ? "pick a target port..." : "ready"); draw(); });
      g.appendChild(inP); g.appendChild(outP);
      g.addEventListener("pointerdown", (ev) => startDrag(ev, n));
      g.addEventListener("click", (ev) => { ev.stopPropagation();
        if (!linkFrom) { sel = {kind: "node", id: n.id}; draw(); inspect(); } });
      gNodes.appendChild(g);
    }
    drawMinimap();
  }
  function nodeTitle(n) {
    const p = n.params || {};
    if (n.type === "register_action") return p.name || "action?";
    if (n.type === "action") return (p.connect ? p.connect + ":" + (p.op || "?") : (p.op === "http_request" ? (p.method || "GET") + " " + (p.url || "").replace(/^https?:\/\//, "").slice(0, 18) : "action"));
    if (n.type === "condition") return (p.left || "?") + " " + (p.op || "") + " " + (p.right || "?");
    if (n.type === "trigger") return p.event || "on_action";
    if (n.type === "hitl") return "HITL " + (p.channel || "panel");
    if (n.type === "memory") return "mem " + (p.op || "?") + ":" + (p.key || "?");
    if (n.type === "output") return (p.op || "notify") + (p.channel ? " " + p.channel : "");
    if (n.type === "end") return "end " + (p.result || "ok");
    if (n.type === "data") return p.op + " " + (p.expr || "").slice(0, 12);
    return n.type;
  }
  function drawMinimap() {
    mmG.textContent = "";
    if (!graph.nodes.length) { mmView.setAttribute("width", 0); return; }
    const xs = graph.nodes.map(n => n.x), ys = graph.nodes.map(n => n.y);
    const minx = Math.min(...xs) - 30, miny = Math.min(...ys) - 30;
    const w = Math.max(...xs) + NW + 30 - minx, h = Math.max(...ys) + NH + 30 - miny;
    const vb = svg.viewBox.baseVal;
    const scale = Math.min(150 / w, 100 / h);
    for (const n of graph.nodes) {
      mmG.appendChild(el("rect", {x: (n.x - minx) * scale, y: (n.y - miny) * scale,
        width: NW * scale, height: NH * scale, rx: 2, fill: nodeColor(n.type), opacity: .7}));
    }
    if (vb.width) {
      mmView.setAttribute("x", (vb.x - minx) * scale); mmView.setAttribute("y", (vb.y - miny) * scale);
      mmView.setAttribute("width", vb.width * scale); mmView.setAttribute("height", vb.height * scale);
      mmView.setAttribute("stroke", "#2dd4a7");
    }
  }

  /* --------------------------------------------------- interactions */
  let drag = null, pan = null, spaceDown = false;
  function startDrag(ev, n) {
    if (ev.button !== 0) return;
    drag = {node: n, sx: ev.clientX, sy: ev.clientY, ox: n.x, oy: n.y, moved: false};
    svg.setPointerCapture(ev.pointerId);
  }
  svg.addEventListener("pointermove", (ev) => {
    if (drag) {
      const vb = svg.viewBox.baseVal;
      const k = vb.width / svg.clientWidth;
      const dx = (ev.clientX - drag.sx) * k, dy = (ev.clientY - drag.sy) * k;
      if (Math.abs(dx) + Math.abs(dy) > 2) drag.moved = true;
      drag.node.x = Math.round(drag.ox + dx); drag.node.y = Math.round(drag.oy + dy);
      draw();
    } else if (pan) {
      const vb = svg.viewBox.baseVal;
      const k = vb.width / svg.clientWidth;
      vb.x -= (ev.clientX - pan.x) * k; vb.y -= (ev.clientY - pan.y) * k;
      pan.x = ev.clientX; pan.y = ev.clientY;
      drawMinimap();
    }
  });
  svg.addEventListener("pointerup", (ev) => {
    if (drag && drag.moved) { pushHistoryBeforeMove(); markDirty(); }
    drag = null; pan = null; svg.classList.remove("panning");
  });
  let pendingMove = null;
  function pushHistoryBeforeMove() { if (pendingMove) { undoStack.push(pendingMove); if (undoStack.length > 60) undoStack.shift(); redoStack.length = 0; pendingMove = null; } }
  const _origStartDrag = startDrag;
  startDrag = function (ev, n) { pendingMove = clone(graph); _origStartDrag(ev, n); };

  svg.addEventListener("pointerdown", (ev) => {
    if (ev.target === svg || ev.target.id === "gridrect") {
      sel = null; linkFrom = null; draw(); inspect();
      if (ev.button === 1 || spaceDown || ev.button === 0) {
        pan = {x: ev.clientX, y: ev.clientY};
        if (ev.button === 0 && !spaceDown) pan = null;
        else svg.classList.add("panning");
      }
    }
  });
  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const vb = svg.viewBox.baseVal;
    const k = ev.deltaY > 0 ? 1.15 : 1 / 1.15;
    const mx = vb.x + (ev.offsetX / svg.clientWidth) * vb.width;
    const my = vb.y + (ev.offsetY / svg.clientHeight) * vb.height;
    const nw = Math.min(8000, Math.max(300, vb.width * k));
    const nh = nw * (svg.clientHeight / svg.clientWidth);
    vb.x = mx - (mx - vb.x) * (nw / vb.width); vb.y = my - (my - vb.y) * (nh / vb.height);
    vb.width = nw; vb.height = nh;
    drawMinimap();
  }, {passive: false});

  function fit() {
    if (!graph.nodes.length) { svg.viewBox.baseVal.x = -40; svg.viewBox.baseVal.y = -40;
      svg.viewBox.baseVal.width = 1200; svg.viewBox.baseVal.height = 800; return; }
    const xs = graph.nodes.map(n => n.x), ys = graph.nodes.map(n => n.y);
    const pad = 80;
    const x = Math.min(...xs) - pad, y = Math.min(...ys) - pad;
    const w = Math.max(...xs) + NW + pad - x, h = Math.max(...ys) + NH + pad - y;
    const ar = svg.clientHeight / svg.clientWidth;
    const vb = svg.viewBox.baseVal;
    vb.x = x; vb.y = y; vb.width = Math.max(w, h / ar); vb.height = Math.max(w, h / ar) * ar;
    drawMinimap();
  }

  function onInputPort(id) {
    if (!linkFrom || linkFrom === id) { linkFrom = null; status("ready"); draw(); return; }
    pushHistory();
    graph.edges = graph.edges.filter(e => !(e.from === linkFrom && e.to === id));
    graph.edges.push({from: linkFrom, to: id});
    linkFrom = null; markDirty(); draw(); status("connected", "ok");
  }

  function addNode(type) {
    if (graph.nodes.length >= MAX_NODES) { status("max nodes reached (" + MAX_NODES + ")", "err"); return; }
    pushHistory();
    const vb = svg.viewBox.baseVal;
    const id = "n" + (graph.nodes.map(n => parseInt((n.id || "n0").slice(1), 10) || 0).reduce((a, b) => Math.max(a, b), 0) + 1);
    const def = DEFS[type];
    const params = {};
    for (const f of def.fields) params[f.key] = f.def;
    const n = {id, type, params,
               x: Math.round(vb.x + vb.width / 2 - NW / 2 + (Math.random() * 120 - 60)),
               y: Math.round(vb.y + vb.height / 2 - NH / 2 + (Math.random() * 120 - 60))};
    graph.nodes.push(n);
    sel = {kind: "node", id};
    markDirty(); draw(); inspect();
    status("added " + type, "ok");
  }

  function deleteSel() {
    if (!sel) return;
    pushHistory();
    if (sel.kind === "node") {
      graph.nodes = graph.nodes.filter(n => n.id !== sel.id);
      graph.edges = graph.edges.filter(e => e.from !== sel.id && e.to !== sel.id);
    } else {
      graph.edges = graph.edges.filter(e => e !== sel.id);
    }
    sel = null; markDirty(); draw(); inspect();
  }

  document.addEventListener("keydown", (ev) => {
    const tag = (document.activeElement || {}).tagName || "";
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    if (ev.key === " " && !typing) { spaceDown = true; ev.preventDefault(); }
    if (ev.key === "Delete" && !typing) { deleteSel(); }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
      ev.preventDefault(); ev.shiftKey ? redo() : undo();
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y") { ev.preventDefault(); redo(); }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") { ev.preventDefault(); save(); }
  });
  document.addEventListener("keyup", (ev) => { if (ev.key === " ") spaceDown = false; });

  function undo() {
    if (!undoStack.length) return;
    redoStack.push(clone(graph));
    graph = undoStack.pop();
    sel = null; markDirty(); draw(); inspect(); fillToolbar();
  }
  function redo() {
    if (!redoStack.length) return;
    undoStack.push(clone(graph));
    graph = redoStack.pop();
    sel = null; markDirty(); draw(); inspect(); fillToolbar();
  }

  /* ------------------------------------------------------ inspector */
  const inspTitle = document.getElementById("insp-title");
  const inspBody = document.getElementById("insp-body");
  function field(key, label, type, value, opts) {
    const wrap = document.createElement("div"); wrap.className = "field";
    const lb = document.createElement("label"); lb.textContent = label; wrap.appendChild(lb);
    let inp;
    if (type === "select") {
      inp = document.createElement("select");
      for (const o of opts) { const op = document.createElement("option");
        op.value = o; op.textContent = o; if (o === value) op.selected = true; inp.appendChild(op); }
    } else if (type === "textarea") {
      inp = document.createElement("textarea"); inp.value = value == null ? "" : value;
    } else if (type === "check") {
      inp = document.createElement("input"); inp.type = "checkbox"; inp.checked = !!value;
      inp.className = "checkline";
    } else {
      inp = document.createElement("input"); inp.type = type === "number" ? "number" : "text";
      inp.value = value == null ? "" : value; inp.spellcheck = false;
    }
    inp.addEventListener("change", () => {
      pushHistory();
      const v = type === "check" ? inp.checked : inp.value;
      if (opts.node) {
        if (opts.nodelvl) { opts.node.side_effect = v; }
        else opts.node.params[opts.fkey] = v;
      } else { graph[opts.gkey] = v; fillToolbar(); }
      markDirty(); draw();
    });
    if (opts && opts.readonly) inp.readOnly = true;
    wrap.appendChild(inp);
    if (opts && opts.tip) { const t = document.createElement("div"); t.className = "tip"; t.textContent = opts.tip; wrap.appendChild(t); }
    return wrap;
  }
  function chipRow(title, items, active, onToggle) {
    const wrap = document.createElement("div"); wrap.className = "field";
    const lb = document.createElement("label"); lb.textContent = title; wrap.appendChild(lb);
    const box = document.createElement("div"); box.className = "chips";
    for (const it of items) {
      const c = document.createElement("span");
      c.className = "chip" + (active.includes(it) ? " on" : "");
      c.textContent = it;
      c.addEventListener("click", () => { pushHistory(); onToggle(it); markDirty(); inspect(); draw(); });
      box.appendChild(c);
    }
    wrap.appendChild(box);
    return wrap;
  }
  function inspect() {
    inspBody.textContent = "";
    if (sel && sel.kind === "node") {
      const n = graph.nodes.find(x => x.id === sel.id);
      const def = DEFS[n.type];
      inspTitle.textContent = def.label + " (" + n.id + ")";
      for (const f of def.fields) {
        if (f.show && !f.show(n.params || {})) continue;
        inspBody.appendChild(field(f.key, f.key + (f.tip ? "" : ""), f.type,
          f.type === "check" ? n.side_effect || (n.params || {})[f.key]
          : (n.params || {})[f.key],
          {node: n, fkey: f.key, nodelvl: f.type === "check", tip: f.tip, readonly: f.readonly}));
      }
      const del = document.createElement("button");
      del.className = "btn"; del.textContent = "Delete node";
      del.style.marginTop = "8px"; del.style.borderColor = "var(--red)";
      del.addEventListener("click", deleteSel);
      inspBody.appendChild(del);
    } else {
      inspTitle.textContent = "Graph";
      inspBody.appendChild(field("name", "name", "text", graph.name, {gkey: "name"}));
      inspBody.appendChild(field("version", "version", "text", graph.version, {gkey: "version"}));
      inspBody.appendChild(field("description", "description", "textarea", graph.description, {gkey: "description"}));
      inspBody.appendChild(field("start", "start node id (optional)", "text", graph.start || "", {gkey: "start"}));
      inspBody.appendChild(chipRow("permissions", ["network", "secrets", "fs", "approvals"],
        graph.permissions || [], (it) => {
          const i = graph.permissions.indexOf(it);
          i >= 0 ? graph.permissions.splice(i, 1) : graph.permissions.push(it);
        }));
      inspBody.appendChild(chipRow("roles", ["AIKI", "AIA", "NEURO"],
        graph.roles || [], (it) => {
          const i = graph.roles.indexOf(it);
          i >= 0 ? graph.roles.splice(i, 1) : graph.roles.push(it);
        }));
      const p = document.createElement("p"); p.className = "hint";
      p.textContent = "Select a node to edit it. permissions auto-check against the nodes you use (the auto-HITL rule: a side_effect action needs a wait_approval on its path).";
      inspBody.appendChild(p);
    }
  }

  /* -------------------------------------------------------- toolbar */
  const gname = document.getElementById("gname");
  const gkind = document.getElementById("gkind");
  const tplSel = document.getElementById("tpl");
  const savedSel = document.getElementById("saved");
  function fillToolbar() {
    if (gname.value !== graph.name) gname.value = graph.name;
    gkind.value = graph.kind || "plugin";
    if (tplSel.firstChild.nextSibling) { /* keep placeholder */ }
  }
  gname.addEventListener("change", () => {
    pushHistory(); graph.name = gname.value.trim().toLowerCase();
    gname.value = graph.name; markDirty();
  });
  gkind.addEventListener("change", () => { pushHistory(); graph.kind = gkind.value; markDirty(); });
  tplSel.addEventListener("change", async () => {
    const t = tplSel.value; if (!t) return;
    if (dirty && !confirm("Replace the current graph with the '" + t + "' template?")) { tplSel.value = ""; return; }
    pushHistory();
    graph = clone(state.templates[t] || newGraph());
    graph.template = t;
    sel = null; markDirty(); draw(); inspect(); fillToolbar(); fit();
    status("template '" + t + "' loaded", "ok");
    tplSel.value = "";
  });
  savedSel.addEventListener("change", async () => {
    const s = savedSel.value; if (!s) return;
    if (dirty && !confirm("Load '" + s + "'? Unsaved changes remain in undo.")) { savedSel.value = ""; return; }
    try {
      const j = await api("load", {name: s});
      pushHistory(); graph = j.graph; sel = null; draw(); inspect(); fillToolbar(); fit();
      markSaved("loaded " + s); status("loaded '" + s + "'", "ok");
    } catch (e) { status("load failed: " + e.message, "err"); }
    savedSel.value = "";
  });

  async function save() {
    if (!/^[a-z][a-z0-9-]{1,31}$/.test(graph.name)) { status("bad graph name", "err"); return; }
    try {
      await api("save", {name: graph.name, payload: JSON.stringify(graph)});
      markSaved(); status("saved '" + graph.name + "'", "ok"); refreshSaved();
    } catch (e) { status("save failed: " + e.message, "err"); }
  }

  async function validate() {
    try {
      const j = await api("validate", {payload: JSON.stringify(graph)});
      const bar = document.getElementById("errorbar");
      const list = document.getElementById("finding-list");
      list.textContent = "";
      graph.nodes.forEach(n => { n._err = false; });
      for (const f of j.findings) {
        const li = document.createElement("li");
        li.className = f.level; li.textContent = f.code + (f.node ? " [" + f.node + "]" : "") + ": " + f.msg;
        list.appendChild(li);
        if (f.level === "error" && f.node) { const n = graph.nodes.find(x => x.id === f.node); if (n) n._err = true; }
      }
      bar.classList.toggle("hidden", !j.findings.length);
      draw();
      status(j.forgeable ? "valid — forgeable" : j.findings.filter(f => f.level === "error").length + " error(s)",
             j.forgeable ? "ok" : "err");
    } catch (e) { status("validate failed: " + e.message, "err"); }
  }

  async function preview() {
    try {
      const j = await api("preview", {payload: JSON.stringify(graph)});
      const modal = document.getElementById("preview");
      const list = document.getElementById("pv-list");
      const content = document.getElementById("pv-content");
      document.getElementById("pv-name").textContent = graph.name;
      list.textContent = "";
      j.files.forEach((f, i) => {
        const d = document.createElement("div");
        d.textContent = f.path + "  (" + f.size + "b)";
        if (!i) { d.className = "on"; content.textContent = f.content; }
        d.addEventListener("click", () => {
          list.querySelectorAll("div").forEach(x => x.classList.remove("on"));
          d.classList.add("on"); content.textContent = f.content;
        });
        list.appendChild(d);
      });
      modal.classList.remove("hidden");
      status("preview: " + j.files.length + " files", "ok");
    } catch (e) {
      if (e.resp && e.resp.findings) { status("graph invalid — validate first", "err"); validate(); }
      else status("preview failed: " + e.message, "err");
    }
  }

  function download(blob, filename) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  }

  async function exportZip() {
    try {
      const j = await api("export", {payload: JSON.stringify(graph)});
      const m = /filename="?([^";]+)"?/.exec(j.disposition);
      download(j.blob, m ? m[1] : graph.name + "-forge.zip");
      status("exported zip", "ok");
    } catch (e) {
      if (e.resp && e.resp.findings) { status("graph invalid — validate first", "err"); validate(); }
      else status("export failed: " + e.message, "err");
    }
  }

  async function exportTrail() {
    try {
      const j = await api("trail", {payload: JSON.stringify(graph)});
      download(new Blob([JSON.stringify(j.trail, null, 1)], {type: "application/json"}),
               graph.name + ".trail.json");
      status("exported tarelgo-trail/1.0", "ok");
    } catch (e) { status("trail export needs kind=trail (and a valid graph)", "err"); }
  }

  async function install() {
    try {
      const j = await api("install", {payload: JSON.stringify(graph), force: "false"});
      const into = j.into_plugins ? "plugins/" : "the forge-out jail";
      if (confirm("Installed '" + j.installed.name + "' into " + into + ".\nFiles: "
          + Object.keys(j.installed.files).join(", ") + "\n\nSave the graph too?")) await save();
      status("installed into " + into, "ok");
      if (j.rescan_needed) status("installed into plugins/ — press Rescan on the Plugins page", "ok");
    } catch (e) {
      if (e.resp && e.resp.error === "exists") {
        if (confirm(e.resp.detail + "\n\nOverwrite? (audited)")) {
          try {
            const j2 = await api("install", {payload: JSON.stringify(graph), force: "true"});
            status("overwritten " + j2.installed.name, "ok");
          } catch (e2) { status("install failed: " + e2.message, "err"); }
        }
      } else if (e.resp && e.resp.findings) { status("graph invalid — validate first", "err"); validate(); }
      else status("install failed: " + e.message, "err");
    }
  }

  function refreshSaved() {
    fetch(window.FORGE.api("state")).then(r => r.json()).then(j => {
      if (!j.ok) return;
      state.saved = j.saved; state.allowInstall = j.allow_install; state.publisher = j.publisher_id;
      savedSel.textContent = "";
      const ph = document.createElement("option"); ph.value = ""; ph.textContent = "Open...";
      savedSel.appendChild(ph);
      for (const s of j.saved) { const o = document.createElement("option"); o.value = s; o.textContent = s; savedSel.appendChild(o); }
      document.getElementById("b-install").title = j.allow_install
        ? "Install into plugins/ (enabled)" : "Install into the forge-out jail (plugins/ install disabled)";
    }).catch(() => {});
  }

  /* ----------------------------------------------------------- init */
  async function init() {
    const list = document.getElementById("palette-list");
    const groups = {};
    for (const [t, d] of Object.entries(DEFS)) (groups[d.group] = groups[d.group] || []).push(t);
    for (const [gname2, types] of Object.entries(groups)) {
      const box = document.createElement("div"); box.className = "pgroup";
      const h = document.createElement("h4"); h.textContent = gname2; box.appendChild(h);
      for (const t of types) {
        const b = document.createElement("div"); b.className = "pblock";
        const dot = document.createElement("span"); dot.className = "pdot";
        dot.style.background = nodeColor(t);
        b.appendChild(dot);
        const s = document.createElement("span"); s.textContent = DEFS[t].label; b.appendChild(s);
        b.addEventListener("click", () => addNode(t));
        box.appendChild(b);
      }
      list.appendChild(box);
    }
    try {
      const j = await fetch(window.FORGE.api("state")).then(r => r.json());
      if (j.ok) {
        state.templates = j.templates; state.allowInstall = j.allow_install;
        for (const t of Object.keys(j.templates)) {
          const o = document.createElement("option"); o.value = t; o.textContent = t;
          tplSel.appendChild(o);
        }
        refreshSaved();
      }
    } catch (e) { status("state unavailable: " + e.message, "err"); }
    graph = newGraph();
    draw(); inspect(); fillToolbar(); fit();
    setInterval(() => {
      if (dirty && /^[a-z][a-z0-9-]{1,31}$/.test(graph.name)) {
        api("autosave", {name: graph.name, payload: JSON.stringify(graph)})
          .then(() => { saveEl.textContent = "autosaved"; })
          .catch(() => {});
      }
    }, 30000);
  }

  document.getElementById("b-new").addEventListener("click", () => {
    if (dirty && !confirm("Start a new graph? Unsaved changes remain in undo.")) return;
    pushHistory(); graph = newGraph(); sel = null; draw(); inspect(); fillToolbar(); fit(); markDirty();
  });
  document.getElementById("b-save").addEventListener("click", save);
  document.getElementById("b-validate").addEventListener("click", validate);
  document.getElementById("b-preview").addEventListener("click", preview);
  document.getElementById("b-trail").addEventListener("click", exportTrail);
  document.getElementById("b-export").addEventListener("click", exportZip);
  document.getElementById("b-install").addEventListener("click", install);
  document.getElementById("b-undo").addEventListener("click", undo);
  document.getElementById("b-redo").addEventListener("click", redo);
  document.getElementById("b-fit").addEventListener("click", fit);
  document.getElementById("pv-close").addEventListener("click", () =>
    document.getElementById("preview").classList.add("hidden"));
  svg.viewBox.baseVal.x = -40; svg.viewBox.baseVal.y = -40;
  svg.viewBox.baseVal.width = 1200; svg.viewBox.baseVal.height = 800;
  init();
})();
