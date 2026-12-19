# -*- coding: utf-8 -*-
"""SFAgent 调度指挥中心前端服务（纯标准库 HTTP）。

启动：
    python web/server.py --port 8080
访问：
    http://127.0.0.1:8080/

只读读取 runtime/queues/（队列目录）与 runtime/positions/（位置日志/实时快照），
并提供 Agent 1 判定接口。
"""
import argparse
import bisect
import json
import mimetypes
import sys
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
for _sub in ("agents", "agents/takeover_judge", "agents/route_planner", "agents/plan_auditor", "agents/fleet_monitor"):
    p = str(ROOT / _sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import judge_agent as jj  # noqa: E402
import plan_agent as pa  # noqa: E402
import positions as pos_mod  # noqa: E402
import exception_handler as exc_mod  # noqa: E402
import flow_engine as fe  # noqa: E402
import queue_store as qs  # noqa: E402
import position_logger as plog  # noqa: E402

STORE = jj.DataStore()
MAP = STORE.map
_QUEUE_CACHE = {"mtime": None, "q": None}


def fmt_ts(ts):
    return datetime.fromtimestamp(int(ts), pos_mod.TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def hm(ts):
    return datetime.fromtimestamp(int(ts), pos_mod.TZ_SH).strftime("%H:%M:%S")


def load_queue():
    mt = qs.queue_mtime()
    if _QUEUE_CACHE["mtime"] == mt and _QUEUE_CACHE["q"] is not None:
        return _QUEUE_CACHE["q"]
    q = qs.load_queue()
    _QUEUE_CACHE.update({"mtime": mt, "q": q})
    return q


def _ts_on(date_str, text):
    y, m, d = map(int, date_str.split("-"))
    parts = [int(x) for x in str(text).split(":")]
    while len(parts) < 3:
        parts.append(0)
    hh, mm, ss = parts[:3]
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=pos_mod.TZ_SH).timestamp())


def _day_bounds(date_str):
    return _ts_on(date_str, "00:00:00"), _ts_on(date_str, "23:59:59")


def _stop_status(stop, ts, delay_sec):
    arr, end = int(stop["arrive_at"]) + delay_sec, int(stop["service_end_at"]) + delay_sec
    if ts < arr:
        return "pending"
    if ts < end:
        return "serving"
    return "delivered"


def _resource_status(r, ts):
    trips = sorted(r.get("trips") or [], key=lambda t: int(t["depart_at"]))
    if not trips:
        return "idle"
    delay = int(r.get("delay_minutes", 0)) * 60
    for t in trips:
        d, ret = int(t["depart_at"]) + delay, int(t["return_at"]) + delay
        if ts < d:
            return "waiting"
        if ts < ret:
            return "delivering"
    return "done"


def _trip_status(tr, ts, delay_sec):
    if ts < int(tr["depart_at"]) + delay_sec:
        return "pending"
    if ts >= int(tr["return_at"]) + delay_sec:
        return "done"
    return "active"


def _counters(q, ts):
    orders = q.get("orders") or {}
    cancelled = {did for did, o in orders.items()
                 if o.get("status") in ("exception", "rolled_back", "return_to_sender",
                                        "manual_takeover", "awaiting_redispatch", "pending_exception_queue",
                                        "approved_redispatch", "manual_intervened")}
    unassigned = sum(1 for o in orders.values() if o.get("status") == "unassigned")
    delivered = in_delivery = queued = late = delivered_minutes = 0
    for r in (q.get("resources") or {}).values():
        delay = int(r.get("delay_minutes", 0)) * 60
        for tr in r.get("trips") or []:
            for st in tr.get("stops") or []:
                arr, end = int(st["arrive_at"]) + delay, int(st["service_end_at"]) + delay
                ids = [o["dispatch_id"] for o in st.get("orders") or []]
                n = sum(1 for d in ids if d not in cancelled)
                if ts >= end:
                    delivered += n
                    for o in st.get("orders") or []:
                        if o["dispatch_id"] in cancelled:
                            continue
                        if end > int(o["deadline"]):
                            late += 1
                            delivered_minutes += round((end - int(o["deadline"])) / 60.0, 1)
                elif ts >= arr:
                    in_delivery += n
                else:
                    queued += n
    st_counts = {}
    for o in orders.values():
        st_counts[o.get("status")] = st_counts.get(o.get("status"), 0) + 1
    return {
        "total_orders": len(orders),
        "delivered": delivered, "in_delivery": in_delivery, "queued": queued,
        "exception": sum(st_counts.get(k, 0) for k in ("exception", "rolled_back", "return_to_sender", "manual_takeover")),
        "rolled_back": st_counts.get("rolled_back", 0),
        "pending_exception_queue": st_counts.get("pending_exception_queue", 0),
        "awaiting_redispatch": st_counts.get("awaiting_redispatch", 0),
        "manual_takeover": st_counts.get("manual_takeover", 0),
        "return_to_sender": st_counts.get("return_to_sender", 0),
        "approved_redispatch": st_counts.get("approved_redispatch", 0),
        "manual_intervened": st_counts.get("manual_intervened", 0),
        "unassigned": unassigned,
        "late": late, "late_minutes": round(delivered_minutes, 1),
        "alerts": len(q.get("alerts") or []),
    }


def log_info():
    log = pos_mod.load_position_log()
    ts = log["ts"]
    return {"first_ts": ts[0] if ts else None, "last_ts": ts[-1] if ts else None, "count": len(ts)}


def snapshot(ts=None):
    q = load_queue()
    if not q:
        return {"error": "任务队列不存在，请先运行 Agent 3 下发（audit_agent.py）"}
    date_str = q["date"]
    li = log_info()
    if ts is None:
        ts = li["last_ts"] or int(q.get("now") or q.get("plan_start") or time.time())
    ts = int(ts)
    if li["first_ts"] is not None:
        ts = max(li["first_ts"], min(li["last_ts"], ts))
    log = pos_mod.load_position_log()
    row = None
    if log["ts"]:
        idx = bisect.bisect_right(log["ts"], ts) - 1
        if idx >= 0:
            row = log["rows"][idx]
    if row is not None:
        snap_ts = int(row["ts"])
        positions = row["positions"]
    else:
        snap_ts = ts
        snap = plog.snapshot_at(STORE, q, ts)
        positions = snap["positions"]
    resources = []
    for rid, r in sorted((q.get("resources") or {}).items()):
        pos = positions.get(rid) or {}
        trips = r.get("trips") or []
        delay_sec = int(r.get("delay_minutes", 0)) * 60
        done_trips = sum(1 for t in trips if _trip_status(t, snap_ts, delay_sec) == "done")
        cur_trip = None
        for t in trips:
            if _trip_status(t, snap_ts, delay_sec) == "active":
                cur_trip = t["trip_no"]
                break
        resources.append({
            "resource_id": rid, "resource_type": r.get("resource_type"), "name": r.get("name"),
            "routing_mode": r.get("routing_mode"), "status": _resource_status(r, snap_ts),
            "delay_minutes": r.get("delay_minutes", 0),
            "assigned_orders": r.get("assigned_orders", 0), "trip_count": len(trips),
            "done_trips": done_trips, "current_trip": cur_trip,
            "x": pos.get("x"), "y": pos.get("y"), "node_id": pos.get("node_id"),
            "on_edge": pos.get("on_edge"), "on_point": pos.get("on_point"),
            "phase": pos.get("phase"), "heading_to": pos.get("heading_to"),
            "log_ts": pos.get("log_ts", snap_ts),
        })
    alerts = []
    for a in (q.get("alerts") or [])[-40:]:
        item = dict(a)
        item["at_hm"] = hm(a["at"]) if a.get("at") else ""
        item["at_str"] = fmt_ts(a["at"]) if a.get("at") else ""
        alerts.append(item)
    return {
        "plan_id": q.get("plan_id"), "date": date_str, "state": q.get("state"),
        "ts": snap_ts, "ts_str": fmt_ts(snap_ts), "clock": hm(snap_ts),
        "log": li,
        "day": {"start_ts": _ts_on(date_str, "08:00:00"), "end_ts": _ts_on(date_str, "20:00:00"),
                "full_start_ts": _ts_on(date_str, "00:00:00"), "full_end_ts": _ts_on(date_str, "23:59:59")},
        "counters": _counters(q, snap_ts),
        "resources": resources,
        "alerts": alerts,
        "events": (q.get("events") or [])[-30:],
    }


def resource_detail(rid, ts=None):
    q = load_queue()
    if not q:
        return {"error": "队列不存在"}
    r = (q.get("resources") or {}).get(rid)
    if not r:
        return {"error": f"未知运力 {rid}"}
    if ts is None:
        ts = int(q.get("now") or 0)
    ts = int(ts)
    delay_sec = int(r.get("delay_minutes", 0)) * 60
    trips = []
    for tr in r.get("trips") or []:
        stops = []
        for st in tr.get("stops") or []:
            stops.append({
                "seq": st["seq"], "point_id": st["point_id"], "point_name": st["point_name"],
                "access_node": st.get("access_node"), "order_count": st.get("order_count", len(st.get("orders", []))),
                "order_ids": [o["dispatch_id"] for o in st.get("orders") or []],
                "arrive_at": st["arrive_at"], "arrive_at_hm": hm(st["arrive_at"]),
                "service_end_at": st["service_end_at"], "service_end_hm": hm(st["service_end_at"]),
                "status": _stop_status(st, ts, delay_sec),
                "path_nodes": st.get("path_nodes") or [],
            })
        trips.append({
            "trip_no": tr["trip_no"], "load": tr.get("load"), "distance_m": tr.get("distance_m"),
            "depart_at": tr["depart_at"], "depart_hm": hm(tr["depart_at"]),
            "return_at": tr["return_at"], "return_hm": hm(tr["return_at"]),
            "status": _trip_status(tr, ts, delay_sec),
            "stops": stops,
        })
    return {"resource_id": rid, "name": r.get("name"), "resource_type": r.get("resource_type"),
            "routing_mode": r.get("routing_mode"), "status": _resource_status(r, ts),
            "delay_minutes": r.get("delay_minutes", 0), "assigned_orders": r.get("assigned_orders", 0),
            "updated_at": r.get("updated_at"), "ts": ts,
            "trips": trips}


def judge(did, ts=None):
    """Agent 1 只输出 L1/L2/L3；L1/L2 再由 Agent 2 给出单票路径推荐（L3 不进 Agent 2）。"""
    order = STORE.order_by_id(did)
    if order is None:
        return {"error": f"未找到订单 {did}"}
    a1 = jj.judge_order(STORE, order, now_ts=int(ts) if ts else None)
    a2 = None
    if a1["level"] in ("L1", "L2"):
        a2 = pa.recommend_for_order(STORE, order, evaluated_at=a1["evaluated_at"])
    features = (order.get("item_features") or "").replace(";", " / ")
    return {
        "agent1": a1,
        "agent2_recommendation": a2,
        "order": {
            "dispatch_type": order.get("dispatch_type"), "dispatch_id": did,
            "address": order.get("address"), "deadline": int(order["deadline"]),
            "deadline_str": fmt_ts(order["deadline"]), "eligible_at_str": fmt_ts(order["eligible_at"]),
            "item_type": order.get("item_type"), "item_name": order.get("item_name") or "（未提供）",
            "item_price": order.get("item_price") or "未知", "features": features,
            "customer_note": order.get("customer_note") or "",
            "weather": order.get("weather_forecast") or "",
            "history_count": len(jj.parse_history(order) or []),
        },
    }


def recommend(did, ts=None):
    """Agent 2 单票路径推荐（L1/L2 订单）。"""
    order = STORE.order_by_id(did)
    if order is None:
        return {"error": f"未找到订单 {did}"}
    return pa.recommend_for_order(STORE, order, evaluated_at=int(ts) if ts else None)


def map_payload():
    return {
        "map_id": MAP.get("map_id"), "name": MAP.get("name"), "extent": MAP.get("extent"),
        "station": MAP.get("station"),
        "nodes": [{"node_id": n["node_id"], "name": n.get("name"), "x": n["x"], "y": n["y"]} for n in MAP.get("nodes", [])],
        "roads": MAP.get("roads"), "delivery_points": MAP.get("delivery_points"),
        "landmarks": MAP.get("landmarks"), "zones": MAP.get("zones"), "legend": MAP.get("legend"),
    }


LOGIN_CREDENTIALS = {"username": "dispatcher", "password": "sf123456", "display_name": "调度员"}


def pending_payload():
    pq = exc_mod.load_pending_queue()
    pending = pq.get("pending", [])
    processed = pq.get("processed", [])
    for i, t in enumerate(pending):
        t["queue_position"] = i + 1
    return {
        "pending_count": len(pending), "processed_count": len(processed),
        "updated_at": pq.get("updated_at"), "updated_at_str": pq.get("updated_at_str"),
        "pending": pending,
        "processed": list(reversed(processed)),
    }


def process_pending(limit=1, ts=None):
    q = load_queue()
    if not q:
        return {"error": "任务队列不存在"}
    if ts is None:
        ts = None
    results = exc_mod.process_pending(STORE, q, limit=limit, at_ts=ts)
    if results:
        q["updated_at"] = results[-1]["processed_at"]
        q["now"] = max(int(q.get("now", 0) or 0), results[-1]["processed_at"])
        try:
            import monitor_agent as _ma
            q["counters"] = _ma._counters(q)
        except Exception:
            pass
        qs.save_queue(q)
        pos_mod.update_live_positions(STORE, q, q["now"], write=True, tracks=False)
        _QUEUE_CACHE["mtime"] = None
    payload = pending_payload()
    payload["processed_now"] = len(results)
    return payload


def overview():
    q = load_queue()
    samples, sample_levels = dynamic_samples(q)
    return {
        "station": {"name": STORE.station.get("name"), "station_id": STORE.station.get("station_id"),
                    "address": STORE.station.get("address"), "timezone": STORE.station.get("timezone"),
                    "business_hours": STORE.station.get("business_hours")},
        "plan": {"plan_id": q.get("plan_id"), "date": q.get("date"), "state": q.get("state"),
                 "now": q.get("now")} if q else None,
        "log": log_info(),
        "samples": samples,
        "sample_levels": sample_levels,
        "agents": {
            "agent1": "接管判定 L1/L2/L3", "agent2": "多件装载 + 路网路径规划",
            "agent3": "独立审核 A01–A07 + 退回修订 + 下发队列",
            "agent4": "任务队列监控 + 位置日志（5秒）",
        },
        "paths": {"queues_dir": "runtime/queues", "positions_dir": "runtime/positions"},
    }


_SAMPLE_CACHE = {"key": None, "samples": [], "levels": {}}


def dynamic_samples(q=None):
    """按当前数据/业务日期动态取有效样例，优先覆盖 L1/L2/L3 不同授权等级。"""
    orders = STORE.orders()
    if not orders:
        return [], {}
    flow = fe.load_flow() if hasattr(fe, "load_flow") else None
    date = (q or {}).get("date") or (flow or {}).get("date")
    if not date:
        dates = [o.get("arrival_date") for o in orders if o.get("arrival_date")]
        date = max(dates) if dates else None
    key = (date, len(orders), id(orders))
    if _SAMPLE_CACHE["key"] == key:
        return list(_SAMPLE_CACHE["samples"]), dict(_SAMPLE_CACHE["levels"])
    pool = [o for o in orders if not date or o.get("arrival_date") == date] or orders
    by_did = {o.get("dispatch_id"): o for o in pool}
    by_level = {}
    levels = {}

    def register(did, level):
        if not did or did not in by_did or did in levels:
            return
        levels[did] = level
        by_level.setdefault(level, []).append(did)

    # 1) flow_queue 已经判定过的任务优先复用等级信息
    for t in (flow or {}).get("tasks", []):
        if t.get("level"):
            register(t.get("dispatch_id"), t["level"])

    # 2) 未覆盖的等级按均匀抽样实时判定（最多 36 个）
    if len(by_level) < 3:
        step = max(1, len(pool) // 36)
        for o in pool[::step][:36]:
            did = o.get("dispatch_id")
            if did in levels:
                continue
            try:
                register(did, jj.judge_order(STORE, o)["level"])
            except Exception:
                continue

    result = []
    for lvl in ("L1", "L2", "L3"):
        if by_level.get(lvl):
            result.append(by_level[lvl][0])
    for o in pool:
        did = o.get("dispatch_id")
        if did and did not in result:
            result.append(did)
        if len(result) >= 3:
            break
    result = result[:3]
    _SAMPLE_CACHE.update({"key": key, "samples": list(result),
                          "levels": {d: levels[d] for d in result if d in levels}})
    return result, {d: levels[d] for d in result if d in levels}


class Handler(BaseHTTPRequestHandler):
    server_version = "SFAgentWeb/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        path, qs_ = u.path, parse_qs(u.query)
        try:
            if path == "/api/overview":
                return self._send(200, overview())
            if path == "/api/map":
                return self._send(200, map_payload())
            if path == "/api/snapshot":
                ts = None
                if "ts" in qs_:
                    ts = int(qs_["ts"][0])
                elif "at" in qs_:
                    q = load_queue()
                    date_str = (q or {}).get("date") or "2026-12-15"
                    ts = _ts_on(date_str, qs_["at"][0])
                return self._send(200, snapshot(ts))
            if path == "/api/pending":
                return self._send(200, pending_payload())
            if path == "/api/flow":
                return self._send(200, fe.flow_payload())
            if path.startswith("/api/flow/task/"):
                tid = unquote(path[len("/api/flow/task/"):])
                return self._send(200, fe.task_detail(STORE, tid))
            if path.startswith("/api/queue/"):
                rid = unquote(path[len("/api/queue/"):])
                ts = int(qs_["ts"][0]) if "ts" in qs_ else None
                return self._send(200, resource_detail(rid, ts))
            # 静态文件
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            fp = (WEB_DIR / rel).resolve()
            if not str(fp).startswith(str(WEB_DIR.resolve())) or not fp.exists() or fp.is_dir():
                return self._send(404, {"error": "Not found"})
            ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            return self._send(200, fp.read_bytes(), ctype)
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw or "{}")
            if u.path == "/api/login":
                user = str(body.get("username", "")).strip()
                pwd = str(body.get("password", ""))
                if user == LOGIN_CREDENTIALS["username"] and pwd == LOGIN_CREDENTIALS["password"]:
                    return self._send(200, {"ok": True, "username": user,
                                            "display_name": LOGIN_CREDENTIALS["display_name"],
                                            "token": "demo-session-token"})
                return self._send(401, {"ok": False, "error": "账号或密码错误（演示账号 dispatcher / sf123456）"})
            if u.path == "/api/flow/advance":
                ts = body.get("ts")
                if ts is None and body.get("at"):
                    fq = fe.load_flow() or {}
                    ts = _ts_on(fq.get("date") or "2026-12-15", body["at"])
                try:
                    out = fe.advance(STORE, ts=ts)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                payload = fe.flow_payload()
                payload["advance"] = out
                return self._send(200, payload)
            if u.path == "/api/flow/approve_l1":
                ids = body.get("task_ids") or []
                note = str(body.get("note", "") or "")
                ts = body.get("ts")
                if ts is None and body.get("at"):
                    fq = fe.load_flow() or {}
                    ts = _ts_on(fq.get("date") or "2026-12-15", body["at"])
                try:
                    out = fe.approve_l1(STORE, ids, note=note, now_ts=ts)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                payload = fe.flow_payload()
                payload["result"] = out
                return self._send(200, payload)
            if u.path == "/api/flow/approve_l2":
                tid = str(body.get("task_id", "")).strip()
                note = str(body.get("note", "") or "")
                res = body.get("resource_id")
                if not tid:
                    return self._send(400, {"error": "缺少 task_id"})
                ts = body.get("ts")
                if ts is None and body.get("at"):
                    fq = fe.load_flow() or {}
                    ts = _ts_on(fq.get("date") or "2026-12-15", body["at"])
                try:
                    out = fe.approve_l2(STORE, tid, resource_id=res, note=note, now_ts=ts)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                payload = fe.flow_payload()
                payload["result"] = out
                return self._send(200, payload)
            if u.path == "/api/flow/manual":
                tid = str(body.get("task_id", "")).strip()
                mode = str(body.get("mode", "")).strip()
                note = str(body.get("note", "") or "")
                res = body.get("resource_id")
                if not tid or not mode:
                    return self._send(400, {"error": "缺少 task_id 或 mode"})
                ts = body.get("ts")
                if ts is None and body.get("at"):
                    fq = fe.load_flow() or {}
                    ts = _ts_on(fq.get("date") or "2026-12-15", body["at"])
                try:
                    out = fe.manual_resolve(STORE, tid, mode, resource_id=res, note=note, now_ts=ts)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                payload = fe.flow_payload()
                payload["result"] = out
                return self._send(200, payload)
            if u.path == "/api/pending/process":
                limit = body.get("limit", 1)
                ts = body.get("ts")
                if ts is None and body.get("at"):
                    q = load_queue()
                    ts = _ts_on((q or {}).get("date") or "2026-12-15", body["at"])
                return self._send(200, process_pending(limit=limit, ts=ts))
            if u.path == "/api/task/decide":
                tid = str(body.get("task_id", "")).strip()
                decision = str(body.get("decision", "")).strip()
                note = str(body.get("note", "") or "").strip()
                operator = str(body.get("operator", "dispatcher"))
                if not tid or not decision:
                    return self._send(400, {"error": "缺少 task_id 或 decision"})
                q = load_queue()
                if not q:
                    return self._send(400, {"error": "任务队列不存在"})
                try:
                    task = exc_mod.decide_task(STORE, q, tid, decision, note=note, operator=operator)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                try:
                    import monitor_agent as _ma
                    q["updated_at"] = task["human_decision"]["at"]
                    q["now"] = max(int(q.get("now", 0) or 0), task["human_decision"]["at"])
                    q["counters"] = _ma._counters(q)
                except Exception:
                    pass
                qs.save_queue(q)
                out = pending_payload()
                out["decided_task_id"] = tid
                out["human_decision"] = task["human_decision"]
                return self._send(200, out)
            if u.path == "/api/task/batch_approve":
                ids = body.get("task_ids") or []
                operator = str(body.get("operator", "dispatcher"))
                q = load_queue()
                if not q:
                    return self._send(400, {"error": "任务队列不存在"})
                res = exc_mod.batch_approve_l1(STORE, q, ids, operator=operator)
                try:
                    import monitor_agent as _ma
                    q["counters"] = _ma._counters(q)
                except Exception:
                    pass
                qs.save_queue(q)
                out = pending_payload()
                out["batch"] = res
                return self._send(200, out)
            if u.path == "/api/judge":
                did = str(body.get("dispatch_id", "")).strip()
                ts = body.get("ts")
                if not did:
                    return self._send(400, {"error": "缺少 dispatch_id"})
                return self._send(200, judge(did, ts))
            if u.path == "/api/recommend":
                did = str(body.get("dispatch_id", "")).strip()
                ts = body.get("ts")
                if not did:
                    return self._send(400, {"error": "缺少 dispatch_id"})
                return self._send(200, recommend(did, ts))
            return self._send(404, {"error": "Not found"})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})


def main():
    ap = argparse.ArgumentParser(description="SFAgent 调度指挥中心前端服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"SFAgent 调度指挥中心: http://{a.host}:{a.port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
