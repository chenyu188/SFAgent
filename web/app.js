/* SFAgent 调度指挥中心前端逻辑（无依赖） */
const TZ_OFFSET = 8 * 3600;
const $ = (id) => document.getElementById(id);
const STATUS_CN = { delivering: "配送中", waiting: "待命", done: "已完成", idle: "空闲" };
const PHASE_CN = { driving: "行驶中", walking: "步行接驳", serving: "点位服务", at_station: "在网点", reported: "GPS上报" };
const ZONE_COLORS = { A: "#60a5fa", B: "#fbbf24", C: "#a78bfa", D: "#34d399" };
const ROAD_STYLE = {
  "主干道": { outer: 16, inner: 10, color: "#94a3b8", cls: "main" },
  "次干道": { outer: 13, inner: 7, color: "#a5b2c4", cls: "sub" },
  "校园道路": { outer: 11, inner: 6, color: "#b3bfcf", cls: "campus" },
  "步行小径": { outer: 6, inner: 3, color: "#9aa8bb", cls: "path" },
};

const state = {
  overview: null, map: null, snap: null,
  tMin: 0, tMax: 0, ts: 0,
  playing: false, timer: null,
  selected: null, detailSeq: 0,
  judgeId: null, judgeTimer: null, judgeSeq: 0,
  reqSeq: 0, markers: {}, nodeXY: {}, pointXY: {},
  view: "pending", mapInited: false, pendingData: null, taskRows: {}, selectedL1: new Set(), modalTaskId: null,
  flow: null, flowRows: [], flowByTask: {}, flowRaf: null, flowDetail: null, modalOpened: false, modalManual: false,
};

async function getJSON(url) {
  const r = await fetch(url);
  return r.json();
}

function isoOf(ts) { return new Date((ts + TZ_OFFSET) * 1000).toISOString(); }
function hms(ts) { return isoOf(ts).slice(11, 19); }
function hm(ts) { return isoOf(ts).slice(11, 16); }
function dateOf(ts) { return isoOf(ts).slice(0, 19).replace("T", " "); }
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
const SY = (y) => 1000 - y;

/* ------------------------------------------------------------------ 地图 */
function svgEl(tag, attrs, parent) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  if (attrs) for (const k in attrs) el.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(el);
  return el;
}
function pts(poly) { return poly.map((p) => `${p[0]},${SY(p[1])}`).join(" "); }

function buildMap() {
  const m = state.map;
  state.nodeXY = {};
  (m.nodes || []).forEach((n) => { state.nodeXY[n.node_id] = [n.x, n.y]; });
  state.pointXY = {};
  (m.delivery_points || []).forEach((p) => { state.pointXY[p.point_id] = [p.x, p.y]; });

  // 网格
  const gGrid = $("gGrid");
  for (let x = 100; x < 1400; x += 200) svgEl("line", { x1: x, y1: 0, x2: x, y2: 1000, stroke: "rgba(100,116,139,0.09)", "stroke-width": 1 }, gGrid);
  for (let y = 100; y < 1000; y += 200) svgEl("line", { x1: 0, y1: y, x2: 1400, y2: y, stroke: "rgba(100,116,139,0.09)", "stroke-width": 1 }, gGrid);

  // 区域地标
  const gLand = $("gLand");
  (m.landmarks || []).forEach((lm) => {
    const kindStyle = lm.kind === "campus"
      ? { fill: "rgba(14,165,233,0.07)", stroke: "rgba(14,165,233,0.35)", dash: "10 8" }
      : { fill: "rgba(217,119,6,0.06)", stroke: "rgba(217,119,6,0.25)", dash: "6 6" };
    svgEl("polygon", { points: pts(lm.polygon), fill: kindStyle.fill, stroke: kindStyle.stroke, "stroke-width": 1.5, "stroke-dasharray": kindStyle.dash }, gLand);
    const cx = lm.polygon.reduce((a, p) => a + p[0], 0) / lm.polygon.length;
    const cy = lm.polygon.reduce((a, p) => a + p[1], 0) / lm.polygon.length;
    svgEl("text", { x: cx, y: SY(cy), class: "land-label", "text-anchor": "middle" }, gLand).textContent = lm.name;
  });

  // 道路：外描边 + 内芯
  const gRoads = $("gRoads");
  const gRoadLabels = $("gRoadLabels");
  (m.roads || []).forEach((rd) => {
    const st = ROAD_STYLE[rd.klass] || ROAD_STYLE["次干道"];
    const p = pts(rd.polyline);
    svgEl("polyline", { points: p, fill: "none", stroke: "#cbd5e1", "stroke-width": st.outer, "stroke-linecap": "round", "stroke-linejoin": "round", opacity: 0.9 }, gRoads);
    const attrs = { points: p, fill: "none", stroke: st.color, "stroke-width": st.inner, "stroke-linecap": "round", "stroke-linejoin": "round" };
    if (rd.klass === "步行小径") attrs["stroke-dasharray"] = "5 6";
    svgEl("polyline", attrs, gRoads);
    if (rd.klass === "主干道" || rd.klass === "次干道") {
      const mid = rd.polyline[Math.floor(rd.polyline.length / 2)];
      const t = svgEl("text", { x: mid[0] + 6, y: SY(mid[1]) - 12, class: "road-label" }, gRoadLabels);
      t.textContent = rd.name;
    }
  });

  // 点位
  const gPoints = $("gPoints");
  (m.delivery_points || []).forEach((p) => {
    const color = ZONE_COLORS[p.zone_id] || "#94a3b8";
    const g = svgEl("g", {}, gPoints);
    svgEl("circle", { cx: p.x, cy: SY(p.y), r: 8, fill: color, stroke: "#ffffff", "stroke-width": 2.5, opacity: 0.95 }, g);
    const t = svgEl("text", { x: p.x + 11, y: SY(p.y) + 5, class: "point-label" }, g);
    t.textContent = p.point_id;
    g.addEventListener("mousemove", (ev) => showTip(ev, `<b>${esc(p.name)}</b><div class="tt-sub">${p.point_id} · ${p.category} · ${p.zone_id} 片区</div><div class="tt-sub">${esc(p.address)}</div>`));
    g.addEventListener("mouseleave", hideTip);
  });

  // 网点
  const stn = m.station;
  const gS = $("gStation");
  svgEl("circle", { cx: stn.x, cy: SY(stn.y), r: 16, fill: "rgba(225,37,27,0.25)", class: "map-pulse" }, gS);
  svgEl("circle", { cx: stn.x, cy: SY(stn.y), r: 13, fill: "#e1251b", stroke: "#fff", "stroke-width": 3, filter: "url(#shadow)" }, gS);
  const lt = svgEl("text", { x: stn.x, y: SY(stn.y) + 38, "text-anchor": "middle", fill: "#b91c1c", "font-size": 16, "font-weight": 700 }, gS);
  lt.textContent = "网点 ST";
  gS.addEventListener("mousemove", (ev) => showTip(ev, `<b>${esc(stn.name)}</b><div class="tt-sub">所有运力 08:00 从网点出发 · 结束后回网点</div>`));
  gS.addEventListener("mouseleave", hideTip);
}

function ensureMarkers() {
  const g = $("gMarkers");
  Object.keys(state.markers).forEach((id) => { if (state.markers[id].el.parentNode) state.markers[id].el.parentNode.removeChild(state.markers[id].el); });
  state.markers = {};
  (state.overview.resources || []).forEach(() => {});
  buildMarkersFromSnap();
}

function buildMarkersFromSnap() {
  const snap = state.snap;
  if (!snap || !snap.resources) return;
  const g = $("gMarkers");
  snap.resources.forEach((r) => {
    if (state.markers[r.resource_id]) return;
    const el = svgEl("g", { class: "marker", id: "mkr-" + r.resource_id }, g);
    const isVeh = r.resource_type === "vehicle";
    const body = svgEl("g", { class: "marker-body" }, el);
    if (isVeh) {
      svgEl("rect", { x: -26, y: -14, width: 52, height: 28, rx: 8, stroke: "#b45309", "stroke-width": 2, filter: "url(#shadow)" }, body);
      svgEl("circle", { cx: 0, cy: 0, r: 36, class: "mkr-ring" }, body);
    } else {
      svgEl("circle", { cx: 0, cy: 0, r: 20, stroke: "#ffffff", "stroke-width": 2, filter: "url(#glow)" }, body);
      svgEl("circle", { cx: 0, cy: 0, r: 39, class: "mkr-ring" }, body);
    }
    const txt = svgEl("text", { x: 0, y: 5, "text-anchor": "middle", class: "mkr-label", "font-size": 15 }, body);
    txt.textContent = r.resource_id;
    const label = svgEl("text", { x: 0, y: isVeh ? 34 : 38, "text-anchor": "middle", class: "mkr-sub" }, body);
    label.textContent = r.name || "";
    const marker = { el, body, shape: body.firstChild };
    state.markers[r.resource_id] = marker;
    el.addEventListener("click", () => selectResource(r.resource_id));
    el.addEventListener("mousemove", (ev) => {
      const cur = (state.snap.resources || []).find((x) => x.resource_id === r.resource_id);
      if (!cur) return;
      const posTxt = cur.x != null ? `x=${cur.x}, y=${cur.y}` : "无位置";
      const edge = cur.on_edge ? ` · 路段 ${cur.on_edge.from_node}→${cur.on_edge.to_node} (${Math.round(cur.on_edge.progress * 100)}%)` : "";
      showTip(ev, `<b>${cur.resource_id} ${esc(cur.name || "")}</b><div class="tt-sub">${STATUS_CN[cur.status] || cur.status} · ${PHASE_CN[cur.phase] || cur.phase || "-"}${cur.current_trip ? " · 第" + cur.current_trip + "趟" : ""}</div><div class="tt-sub">${posTxt}${cur.on_point ? " · 点位 " + cur.on_point : ""}${edge}</div><div class="tt-sub">载单 ${cur.assigned_orders} · 第 ${cur.done_trips}/${cur.trip_count} 趟完成${cur.delay_minutes ? " · 延误 " + cur.delay_minutes + " 分钟" : ""}</div>`);
    });
    el.addEventListener("mouseleave", hideTip);
  });
}

function updateMarkers(snap) {
  buildMarkersFromSnap();
  (snap.resources || []).forEach((r) => {
    const mk = state.markers[r.resource_id];
    if (!mk) return;
    const x = r.x == null ? 615 : r.x, y = r.y == null ? 725 : r.y;
    mk.body.style.transform = `translate(${x}px, ${SY(y)}px)`;
    const color = r.status === "delivering" ? "#0ea5e9" : r.status === "waiting" ? "#94a3b8" : r.status === "done" ? "#10b981" : "#cbd5e1";
    mk.shape.setAttribute("fill", color);
    mk.shape.setAttribute("opacity", r.status === "idle" ? 0.55 : 1);
    mk.el.classList.toggle("selected", state.selected === r.resource_id);
    mk.el.style.pointerEvents = "auto";
  });
}

function showTip(ev, html) {
  const wrap = $("mapWrap"), tip = $("tooltip");
  const rect = wrap.getBoundingClientRect();
  tip.innerHTML = html;
  tip.style.opacity = 1;
  let left = ev.clientX - rect.left + 14, top = ev.clientY - rect.top + 14;
  const tw = tip.offsetWidth || 240, th = tip.offsetHeight || 80;
  if (left + tw > rect.width - 8) left = ev.clientX - rect.left - tw - 12;
  if (top + th > rect.height - 8) top = ev.clientY - rect.top - th - 12;
  tip.style.left = Math.max(6, left) + "px";
  tip.style.top = Math.max(6, top) + "px";
}
function hideTip() { $("tooltip").style.opacity = 0; }

/* ------------------------------------------------------------------ 渲染 */
function render(snap) {
  state.snap = snap;
  if (snap.error) { $("kTotal").textContent = "!"; return; }
  $("clock").textContent = snap.clock;
  $("dateStr").textContent = snap.date + " · " + (snap.state === "completed" ? "任务已全部完成" : snap.state === "active" ? "指挥中心运行中" : snap.state);
  $("planId").textContent = snap.plan_id || "--";
  const ps = $("planState");
  ps.textContent = snap.state === "completed" ? "已完成" : snap.state === "active" ? "执行中" : (snap.state || "--");
  ps.className = "badge " + (snap.state === "completed" ? "completed" : "active");
  $("logInfo").textContent = `位置日志 ${snap.log.count || 0} 条 · 5s/条`;

  const c = snap.counters;
  const total = c.delivered + c.in_delivery + c.queued + c.exception + c.unassigned;
  $("kTotal").textContent = c.total_orders;
  $("kTotalFoot").textContent = c.unassigned ? `其中未排入 ${c.unassigned} 单` : "全部纳入自动编排";
  $("kDone").textContent = c.delivered;
  $("kDoneBar").style.width = (total ? Math.round((c.delivered / total) * 100) : 0) + "%";
  $("kMove").textContent = c.in_delivery;
  $("kQueue").textContent = c.queued;
  $("kExc").textContent = c.exception;
  $("kExcFoot").textContent = (c.rolled_back || c.manual_takeover || c.return_to_sender || c.awaiting_redispatch)
    ? `回退 ${c.rolled_back || 0} · 待重派 ${c.awaiting_redispatch || 0} · 人工接管 ${c.manual_takeover || 0} · 逆向 ${c.return_to_sender || 0}`
    : "改址/拒收/退货/无人接/无法进入";
  $("kLate").textContent = c.late;
  $("kLateFoot").textContent = c.late ? `超时合计 ${c.late_minutes} 分钟` : "全部按时送达";

  renderResourceList(snap);
  updateMarkers(snap);
  renderAlerts(snap);
  if (state.selected) loadDetail(state.selected, snap.ts);
  if (state.judgeId && !state.playing) scheduleJudgeRefresh();
}

function renderResourceList(snap) {
  const box = $("resourceList");
  const delivering = snap.resources.filter((r) => r.status === "delivering").length;
  $("resMeta").textContent = `${delivering} 在途 / ${snap.resources.length} 运力`;
  box.innerHTML = snap.resources.map((r) => {
    const pct = r.trip_count ? Math.round((r.done_trips / r.trip_count) * 100) : 0;
    const statusCn = r.resource_type === "vehicle" && r.status === "waiting" ? "待命（10点运营）" : (STATUS_CN[r.status] || r.status);
    return `<div class="res-item ${r.status} ${state.selected === r.resource_id ? "selected" : ""}" data-rid="${r.resource_id}">
      <div class="res-top">
        <span class="res-status-dot ${r.status}"></span>
        <span class="res-id">${r.resource_id}</span>
        <span class="res-name">${esc(r.name || "")}</span>
      </div>
      <div class="res-info"><span>${statusCn}${r.current_trip ? " · 第" + r.current_trip + "趟" : ""}</span><span>${r.assigned_orders} 单</span></div>
      <div class="res-bar"><i style="width:${pct}%"></i></div>
    </div>`;
  }).join("");
  box.querySelectorAll(".res-item").forEach((el) => el.addEventListener("click", () => selectResource(el.dataset.rid)));
}

function renderAlerts(snap) {
  const box = $("alertList");
  const alerts = (snap.alerts || []).slice().reverse();
  $("alertMeta").textContent = alerts.length ? `${alerts.length} 条` : "";
  if (!alerts.length) {
    box.innerHTML = `<div class="empty">当前无告警（延误 / 异常 / 超时预警事件会在 Agent 4 tick 注入后出现）</div>`;
    return;
  }
  box.innerHTML = alerts.map((a) => `<div class="alert-item ${esc(a.severity || "")}">
      <span class="alert-dot"></span>
      <div><span class="alert-time">${esc(a.at_hm || "")}</span>
        <span class="alert-msg"> ${esc(a.message || "")}</span></div>
    </div>`).join("");
}

/* ------------------------------------------------------------------ 选中运力与队列详情 */
function selectResource(rid) {
  state.selected = rid;
  if (state.snap) {
    renderResourceList(state.snap);
    updateMarkers(state.snap);
    loadDetail(rid, state.snap.ts, true);
  }
}

async function loadDetail(rid, ts, scrollToActive) {
  const seq = ++state.detailSeq;
  let d;
  try { d = await getJSON(`/api/queue/${encodeURIComponent(rid)}?ts=${ts}`); } catch (e) { return; }
  if (seq !== state.detailSeq || state.selected !== rid) return;
  const box = $("queueDetail");
  if (d.error) { box.innerHTML = `<div class="empty">${esc(d.error)}</div>`; return; }
  $("qTitle").textContent = `${d.resource_id} · ${d.name}`;
  $("qMeta").textContent = `${STATUS_CN[d.status] || d.status} · ${d.assigned_orders} 单 · ${d.trips.length} 趟` + (d.delay_minutes ? ` · 延误 ${d.delay_minutes} 分钟` : "");
  const modeCn = d.routing_mode === "human_ebike" ? "电动二轮车" : d.routing_mode === "human_walk" ? "步行" : d.routing_mode === "unmanned_campus_vehicle" ? "校园无人车" : d.routing_mode;
  let html = `<div class="q-head">
      <span class="q-name">${d.resource_id} ${esc(d.name)}</span>
      <span class="q-chip">${modeCn}</span>
      <span class="q-chip">${STATUS_CN[d.status] || d.status}</span>
      <span class="q-chip">载单 ${d.assigned_orders}</span>
      ${d.delay_minutes ? `<span class="q-chip warn">延误 ${d.delay_minutes} 分钟</span>` : ""}
      <span class="q-chip">起点/终点：网点 ST</span>
    </div>`;
  let activeTrip = null;
  d.trips.forEach((tr) => {
    const stCn = tr.status === "active" ? "执行中" : tr.status === "done" ? "已完成" : "待出发";
    html += `<div class="trip-block ${tr.status}" data-trip="${tr.trip_no}">
      <div class="trip-head"><b>第 ${tr.trip_no} 趟</b><span class="grow"></span>
        <span class="meta">${tr.load} 单 · ${Math.round(tr.distance_m || 0)} m · ${tr.depart_hm} → ${tr.return_hm}</span>
        <span class="trip-status">${stCn}</span></div>`;
    tr.stops.forEach((s) => {
      const sc = s.status === "delivered" ? "已送达" : s.status === "serving" ? "服务中" : "待到达";
      html += `<div class="stop-row">
          <span class="stop-seq">#${s.seq}</span>
          <span class="stop-time">${s.arrive_at_hm}</span>
          <span class="stop-name">${esc(s.point_name)}<small>${s.point_id} · ${s.access_node}</small></span>
          <span class="stop-orders">${s.order_count} 单</span>
          <span class="stop-status ${s.status}">${sc}</span>
        </div>`;
    });
    html += `</div>`;
    if (tr.status === "active") activeTrip = tr;
  });
  box.innerHTML = html;
  drawRoute(d, activeTrip);
  {
    const el = box.querySelector(".trip-block.active");
    if (el) box.scrollTop = Math.max(0, el.offsetTop - box.offsetTop - 8);
  }
}

function drawRoute(detail, activeTrip) {
  const g = $("gRoute");
  g.innerHTML = "";
  if (!detail || !detail.trips || !detail.trips.length) return;
  let trip = activeTrip;
  if (!trip) trip = detail.trips.find((t) => t.status === "pending") || detail.trips[detail.trips.length - 1];
  if (!trip || !trip.stops || !trip.stops.length) return;
  let nodes = [];
  trip.stops.forEach((s) => { (s.path_nodes || []).forEach((n, i) => { if (i === 0 && nodes.length) return; nodes.push(n); }); });
  const ptsArr = nodes.map((n) => state.nodeXY[n]).filter(Boolean).map(([x, y]) => [x, SY(y)]);
  if (ptsArr.length < 2) return;
  svgEl("polyline", { points: ptsArr.map((p) => p.join(",")).join(" "), fill: "none", stroke: "rgba(56,189,248,0.28)", "stroke-width": 14, "stroke-linecap": "round", "stroke-linejoin": "round" }, g);
  svgEl("polyline", { points: ptsArr.map((p) => p.join(",")).join(" "), fill: "none", stroke: "#7dd3fc", "stroke-width": 4, "stroke-dasharray": "12 9", "stroke-linecap": "round", "stroke-linejoin": "round" }, g);
}

/* ------------------------------------------------------------------ Agent 1 判定 */
async function runJudge(did) {
  const id = (did || $("judgeId").value || "").trim();
  if (!id) return;
  $("judgeId").value = id;
  state.judgeId = id;
  const seq = ++state.judgeSeq;
  const box = $("judgeResult");
  box.innerHTML = `<div class="empty">判定中…</div>`;
  let d;
  try {
    const r = await fetch("/api/judge", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dispatch_id: id, ts: state.ts }) });
    d = await r.json();
  } catch (e) { box.innerHTML = `<div class="empty">请求失败：${esc(e.message)}</div>`; return; }
  if (seq !== state.judgeSeq) return;
  if (d.error) { box.innerHTML = `<div class="empty">${esc(d.error)}</div>`; return; }
  renderJudge(d);
}

function scheduleJudgeRefresh() {
  clearTimeout(state.judgeTimer);
  state.judgeTimer = setTimeout(() => { if (state.judgeId && !state.playing) runJudge(state.judgeId); }, 420);
}

function renderJudge(d) {
  const a1 = d.agent1 || d;
  const o = d.order || {};
  const a2 = d.agent2_recommendation;
  const lvl = a1.level;
  const orderGrid = (o && o.dispatch_type) ? `<div class="order-grid">
      <div><b>类型</b>${esc(o.dispatch_type)}</div>
      <div><b>截止</b>${esc(o.deadline_str)}</div>
      <div><b>物品</b>${esc(o.item_type)} · ${esc(o.item_name)}</div>
      <div><b>价格</b>${esc(o.item_price)}</div>
      <div style="grid-column:1/-1"><b>特征</b>${esc(o.features || "无")}${o.customer_note ? " · 备注：" + esc(o.customer_note) : ""}</div>
      <div style="grid-column:1/-1"><b>点位</b>${a1.point ? esc(a1.point.point_id + " " + a1.point.name + "（" + a1.point.zone_id + "片区）") : "-"} · 历史 ${o.history_count} 条</div>
    </div>` : "";
  let html = `
    <div class="verdict-head">
      <span class="level-badge ${lvl}">${lvl}</span>
      <div><div class="verdict-title">${esc(a1.level_label)}</div>
        <div class="verdict-sub">${esc(a1.dispatch_id)} · 评估时刻 ${esc(a1.evaluated_at_str)} · Agent 1 只输出 L1/L2/L3</div></div>
    </div>
    <div class="rule-chips">${(a1.rules || []).map((r) => `<span class="rule-chip">${esc(r)}</span>`).join("")}</div>
    <div class="verdict-reason">${esc(a1.reason)}</div>
    ${orderGrid}`;
  const ns = a1.next_step || {};
  html += `<div class="mini-note"><b>下一步：</b>${esc(ns.desc || "")}</div>`;
  if (a2) {
    if (a2.error) {
      html += `<div class="empty">Agent 2 路径推荐失败：${esc(a2.error)}</div>`;
    } else if (!a2.recommendation) {
      html += `<div class="empty">Agent 2：无可用候选运力（无推荐路径）</div>`;
    } else {
      const rec = a2.recommendation;
      const sp = rec.start_position || {};
      const src = sp.source || "station";
      const srcCn = src === "position_log" ? "位置日志" : src === "gps" ? "GPS" : src === "after_current_trip" ? "在途·送完回站" : src === "simulated" ? "队列推演" : "网点";
      let startTxt = `${sp.node || "-"}${sp.offset_m ? "+" + sp.offset_m + "m" : ""}`;
      if (sp.busy) startTxt += `（趟${sp.current_trip || "?"} ${sp.busy_until_str ? sp.busy_until_str.slice(11, 16) : ""}回站）`;
      const alts = (a2.alternatives || []).map((x) => `${x.resource_id}(${x.slack_minutes}分)`).join("、");
      html += `<div class="agent2-box">
        <div class="a2-head"><span class="a2-tag">Agent 2 · 路径推荐</span>
          <span class="mini-note">${a2.feasible ? "可行 ✓" : "预计迟到 ✗"}${rec.resource_type === "vehicle" ? " · 无人车优先" : ""}</span></div>
        <table class="cand-table"><thead><tr><th>推荐运力</th><th>起点（实时状态）</th><th>ETA(分)</th><th>预计完成</th><th>余量(分)</th></tr></thead>
          <tbody><tr class="rec">
            <td>${rec.resource_id} ${esc(rec.name)}</td>
            <td><span class="src-tag ${src}">${srcCn}</span> ${esc(startTxt)}</td>
            <td>${rec.eta_minutes}</td>
            <td>${esc(rec.eta_at_str ? rec.eta_at_str.slice(11, 16) : "")}</td>
            <td>${rec.slack_minutes}</td>
          </tr></tbody></table>
        <div class="mini-note"><b>路径：</b>${esc((rec.road_names || []).join(" → "))} · ${rec.distance_m} m${alts ? " · 备选：" + esc(alts) : ""}</div>
        <div class="mini-note"><b>流转：</b>${lvl === "L1" ? "L1 → Agent 2 已生成路径推荐 → 直接提交 Agent 3 审核下发" : "L2 → Agent 2 已生成路径推荐 → 交人工确认 → 确认后提交 Agent 3 审核"}</div>
      </div>`;
    }
  } else if (lvl === "L3") {
    html += `<div class="mini-note"><b>L3 不进入 Agent 2：</b>直接转人工接管处理。</div>`;
  }
  $("judgeResult").innerHTML = html;
}

/* ------------------------------------------------------------------ 时间线 */
async function setTime(ts, immediate) {
  ts = Math.max(state.tMin, Math.min(state.tMax, Math.round(ts)));
  state.ts = ts;
  const slider = $("timeline");
  slider.value = String(ts);
  const seq = ++state.reqSeq;
  let snap;
  try { snap = await getJSON(`/api/snapshot?ts=${ts}`); } catch (e) { return; }
  if (seq !== state.reqSeq) return;
  render(snap);
}

function togglePlay() {
  if (state.playing) {
    clearInterval(state.timer);
    state.playing = false;
    $("btnPlay").textContent = "▶";
    if (state.judgeId) scheduleJudgeRefresh();
    return;
  }
  if (state.ts >= state.tMax) state.ts = state.tMin;
  state.playing = true;
  $("btnPlay").textContent = "⏸";
  const speed = Number($("speed").value || 60);
  state.timer = setInterval(async () => {
    const next = state.ts + speed;
    if (next >= state.tMax) {
      await setTime(state.tMax);
      clearInterval(state.timer);
      state.playing = false;
      $("btnPlay").textContent = "▶";
      if (state.judgeId) scheduleJudgeRefresh();
      return;
    }
    setTime(next);
  }, 240);
}

/* ------------------------------------------------------------------ 登录 / 侧边栏 / 待处理任务队列 */
function doLogin() {
  const u = $("loginUser").value.trim(), p = $("loginPass").value;
  $("loginErr").textContent = "";
  fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: u, password: p }) })
    .then(async (r) => ({ ok: r.ok, d: await r.json() }))
    .then(({ ok, d }) => {
      if (!ok || !d.ok) { $("loginErr").textContent = d.error || "登录失败"; return; }
      sessionStorage.setItem("sfagent_token", d.token || "demo");
      sessionStorage.setItem("sfagent_user", d.display_name || u);
      enterApp();
    })
    .catch((e) => { $("loginErr").textContent = "请求失败：" + e.message; });
}

function enterApp(initialView) {
  $("loginView").style.display = "none";
  $("appView").style.display = "flex";
  $("sideUser").textContent = sessionStorage.getItem("sfagent_user") || "dispatcher";
  if (!state.mapInited) {
    init().then(() => { state.mapInited = true; }).catch((e) => console.error(e));
  }
  loadPending();
  showView(initialView || "pending");
}

function showView(v) {
  state.view = v;
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
  $("viewPending").style.display = v === "pending" ? "block" : "none";
  $("viewMap").style.display = v === "map" ? "block" : "none";
  $("pageTitle").textContent = v === "pending" ? "调度任务队列" : "动态地图";
  if (v === "pending") loadPending();
  else if (state.snap) { renderResourceList(state.snap); updateMarkers(state.snap); if (state.selected) loadDetail(state.selected, state.snap.ts); }
}

/* ================= 正式调度任务队列（到港顺序 · 虚拟滚动 · 严格顺序） ================= */
const FLOW_ROW_H = 46;
const FLOW_OVERSCAN = 12;

async function loadPending() {
  try {
    const d = await getJSON("/api/flow");
    if (d.error) {
      const b = $("flowEmpty"); if (b) { b.style.display = "block"; b.textContent = d.error; }
      return;
    }
    renderFlow(d);
    const modalId = new URLSearchParams(location.search).get("modal");
    if (modalId && !state.modalOpened) { state.modalOpened = true; openFlowTask(modalId, {}); }
  } catch (e) {
    console.error(e);
    const b = $("flowEmpty"); if (b) { b.style.display = "block"; b.textContent = "加载失败：" + e.message; }
  }
}

function schedCell(t) {
  if (t.completed) {
    if (t.manual_resolution) return { txt: "是 · 人工介入完成", cls: "st-done" };
    return { txt: "是 · 已批准下发", cls: "st-done" };
  }
  if (t.status === "awaiting_batch_approval") return { txt: "否 · 待批准（L1）", cls: "st-no" };
  if (t.status === "awaiting_plan_approval") return { txt: "否 · 待批准方案（L2）", cls: "st-no" };
  if (t.status === "awaiting_manual") return { txt: "否 · 待人工介入", cls: "st-no" };
  return { txt: "否 · 待自动处理", cls: "st-wait" };
}

function flowRowOps(t) {
  if (t.selectable) return `<button class="row-btn primary" data-flow-act="open" data-task="${esc(t.task_id)}">审核</button>`;
  if (t.actionable && t.level === "L2") return `<button class="row-btn warn" data-flow-act="open" data-task="${esc(t.task_id)}">审核</button>`;
  if (t.actionable && t.level === "L3") return `<button class="row-btn danger" data-flow-act="open" data-manual="1" data-task="${esc(t.task_id)}">人工介入</button>`;
  if (t.level) return `<button class="row-btn ghost" data-flow-act="open" data-task="${esc(t.task_id)}">查看</button>`;
  return `<span class="meta">—</span>`;
}

function flowRowHtml(t) {
  const lv = t.level;
  const itemTxt = [t.item_type, t.item_name].filter(Boolean).join(" · ") || "-";
  let schedTxt, schedCls;
  if (t.completed) {
    schedTxt = t.manual_resolution ? "是 · 人工介入完成" : "是 · 已下发";
    schedCls = "st-done";
  } else if (t.status === "awaiting_batch_approval" || t.status === "awaiting_plan_approval") {
    schedTxt = "否 · 待人工审核"; schedCls = "st-no";
  } else if (t.status === "awaiting_manual") {
    schedTxt = "否 · 待人工介入"; schedCls = "st-no";
  } else {
    schedTxt = "否 · 待处理"; schedCls = "st-wait";
  }
  const a1 = lv ? (t.rules || []).map((r) => `<span class="rule-chip">${esc(r)}</span>`).join(" ") + ` ${esc(t.level_label || "")}` : `<span class="meta">—</span>`;
  const a2 = t.plan_resource ? `指派 ${esc(t.plan_resource)} · ${t.plan_eta} 分` : `<span class="meta">—</span>`;
  return `<div class="flow-row flow-grid ${t.completed ? "row-done" : t.selectable || t.actionable ? "row-front" : ""}" data-task="${esc(t.task_id)}">
    <div class="col-check">${t.selectable ? `<input type="checkbox" class="flow-chk" data-task="${esc(t.task_id)}" ${state.selectedL1.has(t.task_id) ? "checked" : ""}>` : ""}</div>
    <div><b class="mono">${esc(t.task_id)}</b> · <span class="mono">${esc(t.dispatch_id)}</span></div>
    <div>${esc(t.point_id || "-")} ${esc(t.point_name || "")}</div>
    <div>${esc(itemTxt)}</div>
    <div>${lv ? `<span class="level-badge sm ${esc(lv)}">${esc(lv)}</span>` : `<span class="meta">—</span>`}</div>
    <div class="a1-cell">${a1}</div>
    <div class="a2-cell">${a2}</div>
    <div><span class="sched ${schedCls}">${esc(schedTxt)}</span></div>
    <div class="col-op">${flowRowOps(t)}</div>
  </div>`;
}

function renderFlowWindow() {
  const sc = $("flowScroll");
  const rows = state.flowRows || [];
  const st = sc.scrollTop, h = sc.clientHeight || 600;
  const start = Math.max(0, Math.floor(st / FLOW_ROW_H) - FLOW_OVERSCAN);
  const end = Math.min(rows.length, Math.ceil((st + h) / FLOW_ROW_H) + FLOW_OVERSCAN);
  const box = $("flowRows");
  box.style.transform = `translateY(${start * FLOW_ROW_H}px)`;
  box.innerHTML = rows.slice(start, end).map(flowRowHtml).join("");
}

function renderFlow(d) {
  state.flow = d;
  state.flowRows = d.tasks || [];
  state.flowByTask = {};
  state.flowRows.forEach((t) => { state.flowByTask[t.task_id] = t; });
  // 保留仍可选中的勾选
  const selectable = new Set(state.flowRows.filter((t) => t.selectable).map((t) => t.task_id));
  Array.from(state.selectedL1).forEach((id) => { if (!selectable.has(id)) state.selectedL1.delete(id); });

  $("sidePendingCount").textContent = d.total - d.completed;
  $("sideProcessedCount").textContent = d.completed;
  $("flowMeta").innerHTML = `业务时刻 <b>${esc(d.business_now_str || "-")}</b> · 共 <b>${d.total}</b> 条 · 已完成调度 <b>${d.completed}</b> · 待处理 <b>${d.waiting}</b> · 待自动处理 <b>${d.pending}</b>${d.blocking ? " · 当前：<b>" + esc(d.blocking.task_id) + "</b> " + esc(d.blocking.dispatch_id) + "（" + esc(d.blocking.status_label || d.blocking.status) + "）" : " · 全部已完成"}`;
  $("flowEmpty").style.display = state.flowRows.length ? "none" : "block";
  $("flowVBody").style.height = (state.flowRows.length * FLOW_ROW_H) + "px";
  renderFlowWindow();
  updateFlowSelUi();
  $("chkAllL1").checked = false;
  $("chkAllL1").indeterminate = false;
  $("chkAllL1").disabled = selectable.size === 0;
}

function updateFlowSelUi() {
  const n = state.selectedL1.size;
  const btn = $("btnBatchApprove");
  btn.textContent = `一键批准（已选 ${n} 条 L1）`;
  btn.disabled = n === 0;
}

function renderFlowSide(d) {
  const box = $("flowSideBody");
  const b = d.blocking;
  if (!b) {
    $("sideFlowMeta").textContent = "已完成";
    box.innerHTML = `<div class="side-ok">✓ 全部 ${d.total} 条任务已完成调度</div>`;
    return;
  }
  const t = state.flowByTask[b.task_id];
  $("sideFlowMeta").textContent = `${b.task_id} · ${b.dispatch_id}`;
  const lv = t.level || "";
  const rec = t.plan_resource
    ? `<div class="side-line"><b>Agent 2 方案</b>${esc(t.plan_resource)} ${esc(t.plan_resource_name || "")} · ETA ${t.plan_eta}分 · 余量 ${t.plan_slack}分 · 审核 ${esc(t.audit_verdict || "-")}</div>` : "";
  let head = `<div class="side-task-head">
      <span class="mono side-tid">${esc(t.task_id)}</span>
      <span class="level-badge sm ${esc(lv || "")}">${esc(lv || "待判定")}</span>
      <span class="sched ${t.completed ? "st-done" : "st-no"}">${esc(schedCell(t).txt)}</span>
    </div>
    <div class="side-line"><b>订单</b><span class="mono">${esc(t.dispatch_id)}</span> · ${esc(t.dispatch_type)} · 到港 ${esc(t.arrived_hm)}</div>
    <div class="side-line"><b>点位</b>${esc(t.point_id || "-")} ${esc(t.point_name || "")}（${esc(t.zone_id || "-")} 片区）</div>
    <div class="side-line"><b>物品</b>${esc([t.item_type, t.item_name].filter(Boolean).join(" · ") || "-")}${t.item_price ? " · ¥" + esc(t.item_price) : ""}</div>
    <div class="side-line"><b>Agent 1</b>${(t.rules || []).map((r) => `<span class="rule-chip">${esc(r)}</span>`).join(" ")}<div class="cell-sub">${esc(t.reason || "")}</div></div>
    ${rec}`;
  let btns = "";
  if (t.status === "awaiting_batch_approval") {
    btns = `<div class="side-hint">队头有 <b>${d.leading_l1.length}</b> 个 L1 自动处理完成（本批上限 ${d.l1_batch_limit}），需批准后才会继续处理后面的任务。</div>
      <div class="side-btns"><button class="btn-ghost" id="sideSelectAllBtn">全选本批 L1</button>
      <button class="btn-primary" id="sideL1ApproveBtn">批准已选 0 条 L1</button></div>`;
  } else if (t.status === "awaiting_plan_approval") {
    btns = `<div class="side-hint">L2 方案已由 Agent 2 生成并通过 Agent 3 审核，批准后进入派送；可修改指派运力或转人工介入。</div>
      <div class="side-btns"><button class="btn-primary" data-side-act="open" data-task="${esc(t.task_id)}">审核方案</button>
      <button class="btn-manual" data-side-act="open_manual" data-task="${esc(t.task_id)}">人工介入处理</button></div>`;
  } else if (t.status === "awaiting_manual") {
    btns = `<div class="side-hint">L3 / 审核未通过，系统不会自动派单；请点击右侧按钮填写人工处理方式，处理完成后自动继续后续任务。</div>
      <div class="side-btns"><button class="btn-manual big" data-side-act="open_manual" data-task="${esc(t.task_id)}">人工介入处理</button></div>`;
  } else {
    btns = `<div class="side-btns"><button class="btn-primary" id="sideAdvanceBtn">继续自动处理</button></div>`;
  }
  box.innerHTML = head + btns;
  const adv = $("sideAdvanceBtn");
  if (adv) adv.addEventListener("click", () => flowAdvance());
  const selAll = $("sideSelectAllBtn");
  if (selAll) selAll.addEventListener("click", selectAllL1);
  const ap = $("sideL1ApproveBtn");
  if (ap) ap.addEventListener("click", batchApproveL1);
  box.querySelectorAll("[data-side-act]").forEach((el) => el.addEventListener("click", () => {
    openFlowTask(el.dataset.task, { manual: el.dataset.sideAct === "open_manual" });
  }));
}

function selectAllL1() {
  (state.flowRows || []).forEach((t) => { if (t.selectable) state.selectedL1.add(t.task_id); });
  $("chkAllL1").checked = true;
  renderFlowWindow();
  updateFlowSelUi();
}

async function flowAdvance() {
  try {
    const r = await fetch("/api/flow/advance", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    const d = await r.json();
    if (d.error) { alert(d.error); return; }
    renderFlow(d);
  } catch (e) { alert("处理失败：" + e.message); }
}

async function batchApproveL1() {
  const ids = Array.from(state.selectedL1);
  if (!ids.length) return;
  try {
    const r = await fetch("/api/flow/approve_l1", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ task_ids: ids, note: "" }) });
    const d = await r.json();
    if (!r.ok || d.error) { alert(d.error || "批准失败"); return; }
    if (d.result && d.result.errors && d.result.errors.length) {
      alert("部分任务未批准：" + d.result.errors.map((e) => e.task_id + " " + e.error).join("；"));
    }
    state.selectedL1.clear();
    renderFlow(d);
  } catch (e) { alert("批量批准失败：" + e.message); }
}

/* ---------------- 任务详情 / 决策弹窗 ---------------- */
function closeTaskModal() { $("taskModal").style.display = "none"; state.modalTaskId = null; state.flowDetail = null; state.modalManual = false; }

function openFlowTask(taskId, opts) {
  state.modalManual = !!(opts && opts.manual);
  fetch(`/api/flow/task/${encodeURIComponent(taskId)}`).then((r) => r.json()).then((d) => {
    if (d.error) { alert(d.error); return; }
    state.modalTaskId = taskId;
    state.flowDetail = d;
    renderFlowModal();
    $("taskModal").style.display = "flex";
  }).catch((e) => alert("加载任务详情失败：" + e.message));
}

function _histEntries(order) {
  try {
    const raw = order && order.delivery_history;
    if (!raw) return [];
    const arr = typeof raw === "string" ? JSON.parse(raw) : raw;
    return Array.isArray(arr) ? arr : [];
  } catch (e) { return []; }
}

function renderFlowModal() {
  const d = state.flowDetail;
  if (!d) return;
  const o = d.order || {};
  const pt = d.point || {};
  const lv = d.level || "";
  const a1 = d.agent1 || {};
  const rec = ((d.agent2 || {}).recommendation) || null;
  const a3 = d.agent3 || null;
  const sc = schedCell(d);

  $("modalTitle").innerHTML = `任务详情 <span class="mono">${esc(d.task_id)}</span> · 订单 <span class="mono">${esc(d.dispatch_id)}</span> ${lv ? `<span class="level-badge sm ${esc(lv)}">${esc(lv)}</span>` : ""} <span class="sched ${d.completed ? "st-done" : "st-no"}">${esc(sc.txt)}</span>`;

  const hist = _histEntries(o);
  const histHtml = hist.length
    ? hist.map((h) => `<div class="hist-row"><span class="mono">#${esc(h.attempt)} ${esc(h.time || "")}</span> · ${esc(h.exception_type || "")} · ${esc(h.resource_id || "-")} · ${esc(h.point_id || "-")}<div class="cell-sub">${esc(h.note || "")}</div></div>`).join("")
    : `<div class="cell-sub">无历史异常记录</div>`;
  let html = `<div class="modal-section">
    <div class="modal-sec-title">基本信息</div>
    <div class="info-grid">
      <div><b>任务号 / 序号</b>${esc(d.task_id)}（第 ${d.seq} 条 · ${esc(d.batch_id || "")}）</div>
      <div><b>派送类型</b>${esc(o.dispatch_type || "-")}</div>
      <div><b>到港 / 可派</b>${esc(d.arrived_at_str)} / ${esc(d.eligible_at_str)}</div>
      <div><b>最晚截止</b>${esc(d.deadline_str)}</div>
      <div><b>点位</b>${esc(pt.point_id || "-")} ${esc(pt.name || "")}（${esc(pt.zone_id || "-")} 片区 · 接入节点 ${esc(pt.access_node || "-")}）</div>
      <div><b>地址</b>${esc(o.address || "-")}</div>
      <div><b>物品</b>${esc(o.item_type || "-")} · ${esc(o.item_name || "（未提供）")} · ${o.item_price ? "¥" + esc(o.item_price) : "价格未知"}</div>
      <div><b>物品特征</b>${esc((o.item_features || "").replace(/;/g, " / ") || "无")}</div>
      <div><b>客户备注</b>${esc(o.customer_note || "无")}</div>
      <div><b>天气预告</b>${esc(o.weather_forecast || "-")}</div>
      <div class="full"><b>当前状态</b>${esc(d.status_label)} · ${esc(d.schedule_status || "")}</div>
    </div>
  </div>
  <div class="modal-section">
    <div class="modal-sec-title">派送历史 delivery_history · ${hist.length} 条</div>
    <div class="hist-list">${histHtml}</div>
  </div>`;

  if (a1 && a1.level) {
    html += `<div class="modal-section">
      <div class="modal-sec-title">Agent 1 结果（只输出 L1/L2/L3）</div>
      <div class="mini-note"><span class="level-badge sm ${esc(a1.level)}">${esc(a1.level)}</span> <b>${esc(a1.level_label || "")}</b> · 规则 ${esc((a1.rules || []).join(", "))} · 评估 ${esc(a1.evaluated_at_str || "")}</div>
      <div class="verdict-reason" style="margin-top:6px">${esc(a1.reason || "")}</div>
      <div class="mini-note"><b>下一步：</b>${esc((a1.next_step || {}).desc || "")}</div>
    </div>`;
  }
  if (rec) {
    const sp = rec.start_position || {};
    const srcCn = sp.source === "after_current_trip" ? "在途·送完回站" : sp.source === "position_log" ? "位置日志" : sp.source === "gps" ? "GPS" : "网点";
    html += `<div class="modal-section">
      <div class="modal-sec-title">Agent 2 思路（指派运力 / 路网路径 / 时效）</div>
      <table class="mini-table"><thead><tr><th>指派运力</th><th>实时起点</th><th>ETA(分)</th><th>预计完成</th><th>余量(分)</th><th>时效</th></tr></thead><tbody>
        <tr class="rec"><td>${esc(rec.resource_id)} ${esc(rec.name || "")}</td>
          <td><span class="src-tag ${esc(sp.source || "station")}">${srcCn}</span> ${esc(sp.node || "")}${sp.busy ? `（趟${sp.current_trip || "?"} ${esc((sp.busy_until_str || "").slice(11, 16))}回站）` : ""}${sp.offset_m ? "+" + sp.offset_m + "m" : ""}</td>
          <td>${rec.eta_minutes}</td><td>${esc((rec.eta_at_str || "").slice(11, 16))}</td><td>${rec.slack_minutes}</td><td>${rec.feasible ? "可行" : "迟到"}</td></tr>
      </tbody></table>
      <div class="mini-note" style="margin-top:6px"><b>路径：</b>${esc((rec.road_names || []).join(" → ") || "-")} · ${rec.distance_m} m · 节点 ${esc((rec.path_nodes || []).slice(0, 12).join(" → "))}${(rec.path_nodes || []).length > 12 ? " …" : ""}</div>
      ${(d.agent2.alternatives || []).length ? `<div class="mini-note" style="margin-top:4px"><b>备选运力：</b>${esc(d.agent2.alternatives.map((a) => `${a.resource_id}(${a.slack_minutes}分)`).join("、"))}</div>` : ""}
    </div>`;
  }
  if (d.completed && a3 && a3.verdict) {
    let a3txt = esc(a3.summary || "");
    if (a3.tuned) a3txt = `Agent 3 复核/微调：${esc(a3.summary || "")}`;
    else a3txt = `Agent 3 复核：${esc(a3.summary || "")}`;
    html += `<div class="modal-section">
      <div class="modal-sec-title">Agent 3 复核${a3.tuned ? " / 微调" : ""}</div>
      <div class="mini-note"><span class="sched ${a3.verdict === "PASS" ? "st-done" : "st-no"}">${esc(a3.verdict)}</span> ${a3txt}${(a3.issues && a3.issues.length) ? `<div class="cell-sub">${esc(a3.issues.join("；"))}</div>` : ""}</div>
    </div>`;
  } else if (!d.completed && d.level && d.level !== "L3") {
    html += `<div class="modal-section">
      <div class="modal-sec-title">Agent 3 复核（人工审核通过后执行）</div>
      <div class="mini-note">人工审核通过后，Agent 3 会对该方案再复核一遍；若复核不通过会自动尝试微调指派运力，通过后下发任务。</div>
    </div>`;
  } else if (!d.completed && d.level === "L3") {
    html += `<div class="modal-section">
      <div class="modal-sec-title">Agent 3 复核</div>
      <div class="mini-note">L3 任务由人工介入处理后，再进入复核 / 下发流程。</div>
    </div>`;
  }
  if (d.human_decision) {
    html += `<div class="modal-section"><div class="modal-sec-title">人工决策记录</div>
      <div class="mini-note"><b>${esc(d.human_decision.decision_label || "")}</b> · ${esc(d.human_decision.at_str || "")} · 操作人 ${esc(d.human_decision.operator || "")}${d.human_decision.resource_id ? " · 运力 " + esc(d.human_decision.resource_id) : ""}${d.human_decision.note ? " · 备注：" + esc(d.human_decision.note) : ""}</div></div>`;
  }
  if (d.manual_resolution) {
    const m = d.manual_resolution;
    html += `<div class="modal-section"><div class="modal-sec-title">人工介入处理记录</div>
      <div class="mini-note"><b>${esc(m.mode_label || m.mode)}</b>${m.resource_id ? " · 指定运力 " + esc(m.resource_id) : ""} · ${esc(m.at_str || "")} · 操作人 ${esc(m.operator || "")}${m.plan_note ? " · " + esc(m.plan_note) : ""}${m.note ? " · 说明：" + esc(m.note) : ""}</div></div>`;
  }
  $("modalBody").innerHTML = html;

  // ---- footer ----
  const st = d.status;
  const canManual = (st === "awaiting_manual" || st === "awaiting_plan_approval") && d.actionable;
  let foot = "";
  if (state.modalManual && canManual) {
    const modes = d.manual_modes || [];
    const opts = d.plan_options || [];
    const resOpts = opts.map((x) => `<option value="${esc(x.resource_id)}">${esc(x.resource_id)} ${esc(x.name || "")} · ETA ${x.eta_minutes}分 · 余量 ${x.slack_minutes}分${x.feasible === false ? "（预计迟到）" : ""}</option>`).join("");
    foot = `<div class="manual-form">
      <div class="manual-row"><label>处理方式</label>
        <select id="manualMode" class="modal-select">${modes.map((m) => `<option value="${esc(m.mode)}">${esc(m.label)}</option>`).join("")}</select></div>
      <div class="manual-row" id="manualResourceRow" style="display:none"><label>指定运力</label>
        <select id="manualResource" class="modal-select">${resOpts || `<option value="">（暂无可用候选）</option>`}</select></div>
      <div class="manual-row"><label>处理说明</label>
        <input id="modalNote" class="modal-note" placeholder="请说明人工处理方式 / 原因（如：电话联系客户改约明日 / 转驿站 / 指派 C02 加急）"></div>
      <div class="manual-btns">
        <button class="btn-ghost" data-flow-modal="close">取消</button>
        <button class="btn-manual" data-flow-modal="manual_confirm">确认人工介入处理</button>
      </div>
    </div>`;
  } else if (st === "awaiting_plan_approval" && d.actionable) {
    const opts = d.plan_options || [];
    const curRes = rec ? rec.resource_id : "";
    const resOpts = opts.map((x) => `<option value="${esc(x.resource_id)}" ${x.resource_id === curRes ? "selected" : ""}>${esc(x.resource_id)} ${esc(x.name || "")} · ETA ${x.eta_minutes}分 · 余量 ${x.slack_minutes}分 · ${x.feasible === false ? "预计迟到" : "可行"}</option>`).join("");
    foot = `<div class="l2-actions">
      <div class="manual-row"><label>修改指派运力（可选）</label><select id="modifyResource" class="modal-select">${resOpts || `<option value="">（无候选）</option>`}</select></div>
      <div class="manual-row"><label>备注 / 修改说明</label><input id="modalNote" class="modal-note" placeholder="可选：如修改原因、客户联系情况"></div>
      <div class="manual-btns">
        <button class="btn-ghost" data-flow-modal="close">关闭</button>
        <button class="btn-manual" data-flow-modal="manual_toggle">人工介入处理</button>
        <button class="btn-primary" data-flow-modal="approve_l2">批准方案（Agent 3 复核后下发）</button>
      </div>
      <div class="mini-note">批准后 Agent 3 再复核一遍（不通过会自动微调其他可行运力），通过后下发任务；如修改了指派运力，则由 Agent 2 按新运力重算后交 Agent 3 复核。</div>
    </div>`;
  } else if (st === "awaiting_batch_approval") {
    if (d.selectable) {
      foot = `<input id="modalNote" class="modal-note" placeholder="备注（可选）">
        <button class="btn-ghost" data-flow-modal="close">关闭</button>
        <button class="btn-primary" data-flow-modal="approve_l1">批准（L1）</button>`;
    } else {
      foot = `<span class="mini-note">该 L1 任务前序还有未完成任务，请按队列顺序先处理前面的任务。</span><button class="btn-ghost" data-flow-modal="close">关闭</button>`;
    }
  } else {
    foot = `<button class="btn-ghost" data-flow-modal="close">关闭</button>`;
  }
  $("modalFoot").innerHTML = foot;
  const modeSel = $("manualMode");
  if (modeSel) {
    const sync = () => { const rr = $("manualResourceRow"); if (rr) rr.style.display = modeSel.value === "assign_resource" ? "flex" : "none"; };
    modeSel.addEventListener("change", sync); sync();
  }
}

async function flowModalAction(action) {
  const d = state.flowDetail;
  if (!d) return;
  const tid = d.task_id;
  const noteEl = $("modalNote");
  const note = noteEl ? noteEl.value.trim() : "";
  try {
    if (action === "manual_toggle") { state.modalManual = true; renderFlowModal(); return; }
    let url, payload;
    if (action === "approve_l1") {
      url = "/api/flow/approve_l1"; payload = { task_ids: [tid], note };
    } else if (action === "approve_l2") {
      const sel = $("modifyResource");
      url = "/api/flow/approve_l2"; payload = { task_id: tid, resource_id: sel ? sel.value || null : null, note };
    } else if (action === "manual_confirm") {
      const modeSel = $("manualMode"), resSel = $("manualResource");
      if (modeSel && modeSel.value === "assign_resource" && (!resSel || !resSel.value)) { alert("请选择要指派的运力"); return; }
      url = "/api/flow/manual";
      payload = { task_id: tid, mode: modeSel ? modeSel.value : "other", resource_id: resSel && resSel.value ? resSel.value : null, note };
    } else return;
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const resp = await r.json();
    if (!r.ok || resp.error) { alert(resp.error || "操作失败"); return; }
    if (resp.result && resp.result.errors && resp.result.errors.length) {
      alert("部分未通过：" + resp.result.errors.map((e) => e.task_id + " " + e.error).join("；"));
    }
    closeTaskModal();
    state.selectedL1.delete(tid);
    renderFlow(resp);
  } catch (e) { alert("操作失败：" + e.message); }
}

function bindShell() {
  $("loginBtn").addEventListener("click", doLogin);
  $("loginPass").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });
  $("loginUser").addEventListener("keydown", (e) => { if (e.key === "Enter") $("loginPass").focus(); });
  $("logoutBtn").addEventListener("click", () => {
    sessionStorage.removeItem("sfagent_token"); sessionStorage.removeItem("sfagent_user"); location.reload();
  });
  document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => showView(b.dataset.view)));
  $("btnFlowRefresh").addEventListener("click", loadPending);
  $("btnBatchApprove").addEventListener("click", batchApproveL1);
  $("chkAllL1").addEventListener("change", () => {
    const on = $("chkAllL1").checked;
    state.selectedL1.clear();
    if (on) (state.flowRows || []).forEach((t) => { if (t.selectable) state.selectedL1.add(t.task_id); });
    renderFlowWindow(); updateFlowSelUi();
  });
  $("flowScroll").addEventListener("scroll", () => {
    if (state.flowRaf) return;
    state.flowRaf = requestAnimationFrame(() => { state.flowRaf = null; renderFlowWindow(); });
  });
  $("flowRows").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-flow-act]");
    if (!btn) return;
    openFlowTask(btn.dataset.task, { manual: btn.dataset.manual === "1" });
  });
  $("flowRows").addEventListener("change", (e) => {
    const chk = e.target.closest("input.flow-chk");
    if (!chk) return;
    if (chk.checked) state.selectedL1.add(chk.dataset.task); else state.selectedL1.delete(chk.dataset.task);
    updateFlowSelUi();
  });
  $("modalClose").addEventListener("click", closeTaskModal);
  $("taskModal").addEventListener("click", (e) => { if (e.target.id === "taskModal") closeTaskModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeTaskModal(); });
  $("modalFoot").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-flow-modal]");
    if (!btn) return;
    const act = btn.dataset.flowModal;
    if (act === "close") closeTaskModal(); else flowModalAction(act);
  });
}

bindShell();
if (sessionStorage.getItem("sfagent_token")) enterApp();

/* ------------------------------------------------------------------ 启动 */
async function init() {
  const [ov, map] = await Promise.all([getJSON("/api/overview"), getJSON("/api/map")]);
  state.overview = ov; state.map = map;
  $("stationName").textContent = ov.station.name || "顺丰速运·网点";
  $("stationAddr").textContent = ov.station.address || "";
  document.title = `${ov.station.name || "SFAgent"} · 调度指挥中心`;

  // 样本按钮
  $("judgeSamples").innerHTML = (ov.samples || []).length
    ? (ov.samples || []).map((s) => `<span class="sample-chip" data-id="${s}">${s}</span>`).join("")
    : '<span class="mini-note">当前业务日期没有可查询的样例订单</span>';
  $("judgeSamples").querySelectorAll(".sample-chip").forEach((el) => el.addEventListener("click", () => runJudge(el.dataset.id)));

  buildMap();

  const dateStr = (ov.plan && ov.plan.date) || "2026-12-15";
  const dayStart = Date.UTC(...dateStr.split("-").map((v, i) => (i === 1 ? Number(v) - 1 : Number(v))), 8, 0, 0) / 1000 - TZ_OFFSET;
  const dayEnd = dayStart + 12 * 3600;
  state.tMin = (ov.log && ov.log.first_ts) || dayStart;
  state.tMax = (ov.log && ov.log.last_ts) || dayEnd;
  const slider = $("timeline");
  slider.min = String(state.tMin); slider.max = String(state.tMax); slider.step = "5";

  const pref = dayStart + 90 * 60; // 默认 09:30
  const startTs = Math.max(state.tMin, Math.min(state.tMax, pref));

  slider.addEventListener("input", () => setTime(Number(slider.value)));
  $("btnPlay").addEventListener("click", togglePlay);
  $("speed").addEventListener("change", () => { if (state.playing) { togglePlay(); togglePlay(); } });
  $("judgeBtn").addEventListener("click", () => runJudge());
  $("judgeId").addEventListener("keydown", (e) => { if (e.key === "Enter") runJudge(); });

  await setTime(startTs, true);
  // 默认选中第一个配送中的运力
  const first = (state.snap.resources || []).find((r) => r.status === "delivering") || (state.snap.resources || []).find((r) => r.trip_count > 0);
  if (first) selectResource(first.resource_id);
  runJudge("SF2600001");
}

/* init() 在登录成功后由 enterApp() 调用 */
