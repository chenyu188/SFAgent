# -*- coding: utf-8 -*-
"""实时位置数据层：维护 runtime/positions/live.json（当前实时快照）、
runtime/positions/position_log.jsonl（每 5 秒位置日志）与 runtime/positions/tracks.jsonl（轨迹历史）。

位置来源优先级：
1. 外部实时上报（source="gps"，updated_at 距查询时刻不超过 GPS_FRESH_SECONDS）
2. 位置日志 runtime/positions/position_log.jsonl（position_logger 每 5 秒按任务队列写入）
3. 任务队列目录 runtime/queues/<资源ID>.json 的推演位置
4. 兜底：网点 ST（所有运力每天从网点出发、结束回网点）

所有运力统一从网点 ST 出发，不再使用派送员 home_node 作为起点。
"""
import bisect
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import queue_store as qs

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
POSITIONS_DIR = RUNTIME_DIR / "positions"
LIVE_PATH = POSITIONS_DIR / "live.json"
TRACK_PATH = POSITIONS_DIR / "tracks.jsonl"
POSITION_LOG_PATH = POSITIONS_DIR / "position_log.jsonl"
TASK_QUEUE_PATH = qs.INDEX_PATH          # 兼容旧引用：队列索引
POSITION_LOG_TOLERANCE_SECONDS = 60      # 评估时刻距最近一条位置日志超过该值则不采用日志（回退队列推演）

TZ_SH = timezone(timedelta(hours=8))
STATION_NODE = "ST"
GPS_FRESH_SECONDS = 180      # 外部上报超过 3 分钟视为过期，回退到队列推演
WALK_SPEED_M_PER_MIN = 80.0
_LAST_WRITE = {"failed": False, "at": None, "message": None}


def _ensure_runtime_dirs():
    POSITIONS_DIR.mkdir(parents=True, exist_ok=True)


def _write_json_atomic(path, data, indent=1):
    """同目录临时文件写入后原子替换；失败时保留旧快照并记录失败时刻。"""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _LAST_WRITE.update({"failed": False, "at": None, "message": None})
        return True
    except OSError as exc:
        _LAST_WRITE.update({"failed": True, "at": fmt_ts(datetime.now(TZ_SH).timestamp()),
                            "message": f"{type(exc).__name__}: {exc}"})
        return False


def last_write_status():
    return dict(_LAST_WRITE)


def fmt_ts(ts):
    return datetime.fromtimestamp(int(ts), TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def effective_time(resource, ts):
    """延误从上报时刻开始冻结资源时钟，不回溯已完成的时段。"""
    delay_sec = int(resource.get("delay_minutes", 0) or 0) * 60
    delay_from = resource.get("delay_from")
    ts = int(ts)
    if not delay_from or ts <= int(delay_from):
        return ts
    return ts - min(ts - int(delay_from), delay_sec)


def _read_json(path, default=None):
    if not Path(path).exists():
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return default


# ---------------------------------------------------------------------------
# 几何辅助
# ---------------------------------------------------------------------------
def node_xy(store, node_id):
    n = store.nodes.get(node_id)
    if not n:
        return None
    return float(n["x"]), float(n["y"])


def point_xy(store, point_id):
    p = store.points.get(point_id)
    if not p:
        return None
    return float(p["x"]), float(p["y"])


def polyline_length(store, nodes):
    total = 0.0
    for a, b in zip(nodes, nodes[1:]):
        pa, pb = node_xy(store, a), node_xy(store, b)
        if pa and pb:
            total += ((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2) ** 0.5
    return total


def _point_on_polyline(store, nodes, frac):
    """按长度比例 frac ∈ [0,1] 在节点折线上插值。"""
    frac = min(1.0, max(0.0, frac))
    if not nodes:
        return None
    if len(nodes) == 1:
        xy = node_xy(store, nodes[0])
        return {"x": xy[0], "y": xy[1], "node_id": nodes[0], "on_edge": None, "heading_to": None}
    segs = []
    total = 0.0
    for a, b in zip(nodes, nodes[1:]):
        pa, pb = node_xy(store, a), node_xy(store, b)
        if not pa or not pb:
            continue
        d = ((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2) ** 0.5
        segs.append((a, b, pa, pb, d))
        total += d
    if not segs or total <= 0:
        xy = node_xy(store, nodes[0])
        return {"x": xy[0], "y": xy[1], "node_id": nodes[0], "on_edge": None, "heading_to": None}
    target = frac * total
    acc = 0.0
    for a, b, pa, pb, d in segs:
        if target <= acc + d or (a, b) == (segs[-1][0], segs[-1][1]):
            f = 0.0 if d <= 0 else min(1.0, max(0.0, (target - acc) / d))
            return {
                "x": round(pa[0] + (pb[0] - pa[0]) * f, 1),
                "y": round(pa[1] + (pb[1] - pa[1]) * f, 1),
                "node_id": None if 0 < f < 1 else (a if f <= 0 else b),
                "on_edge": {"from_node": a, "to_node": b, "progress": round(f, 3)},
                "heading_to": b,
            }
        acc += d
    xy = node_xy(store, nodes[-1])
    return {"x": xy[0], "y": xy[1], "node_id": nodes[-1], "on_edge": None, "heading_to": None}


def _lerp_xy(a, b, f):
    f = min(1.0, max(0.0, f))
    return round(a[0] + (b[0] - a[0]) * f, 1), round(a[1] + (b[1] - a[1]) * f, 1)


# ---------------------------------------------------------------------------
# 由任务队列的趟次时刻表生成运动段
# ---------------------------------------------------------------------------
def build_segments(store, r):
    """为一个运力的队列记录生成时间线运动段（drive/walk/service）。"""
    segs = []
    home = STATION_NODE
    for trip in r.get("trips", []):
        t_cur = int(trip["depart_at"])
        prev_node = home
        for st in trip.get("stops", []):
            pid = st["point_id"]
            access = st.get("access_node") or (store.points.get(pid) or {}).get("access_node") or prev_node
            path = st.get("path_nodes")
            if not path:
                # 兼容旧队列：按接入节点补全折线（至少两点）
                path = [prev_node, access] if prev_node != access else [access]
            arrive = int(st["arrive_at"])
            walk_sec = float(st.get("handoff_minutes", 0.0)) * 60.0
            drive_end = arrive - walk_sec
            if drive_end > t_cur:
                segs.append({"t0": t_cur, "t1": drive_end, "kind": "drive", "nodes": path,
                             "from_node": prev_node, "to_node": access, "point_id": pid,
                             "trip_no": trip.get("trip_no")})
            if arrive > drive_end:
                segs.append({"t0": drive_end, "t1": arrive, "kind": "walk", "from_node": access,
                             "to_node": access, "point_id": pid, "trip_no": trip.get("trip_no")})
            segs.append({"t0": arrive, "t1": int(st["service_end_at"]), "kind": "service",
                         "from_node": access, "to_node": access, "point_id": pid,
                         "trip_no": trip.get("trip_no")})
            t_cur = int(st["service_end_at"])
            prev_node = access
        ret_nodes = trip.get("return_path_nodes") or ([prev_node, home] if prev_node != home else [home])
        if int(trip["return_at"]) > t_cur:
            segs.append({"t0": t_cur, "t1": int(trip["return_at"]), "kind": "drive", "nodes": ret_nodes,
                         "from_node": prev_node, "to_node": home, "point_id": None,
                         "trip_no": trip.get("trip_no")})
    return segs


def position_at(store, r, ts, segs=None):
    """返回运力 r 在时刻 ts 的位置（未考虑延误，调用方自行传虚拟时间）。"""
    segs = segs if segs is not None else build_segments(store, r)
    sxy = node_xy(store, STATION_NODE) or (0.0, 0.0)
    if not segs or ts < segs[0]["t0"] or ts >= segs[-1]["t1"]:
        return {"x": sxy[0], "y": sxy[1], "node_id": STATION_NODE, "on_edge": None,
                "on_point": None, "heading_to": None, "phase": "at_station", "trip_no": None}
    for sg in segs:
        if sg["t0"] <= ts < sg["t1"]:
            dur = max(1.0, float(sg["t1"] - sg["t0"]))
            frac = (ts - sg["t0"]) / dur
            if sg["kind"] == "drive":
                pos = _point_on_polyline(store, sg["nodes"], frac)
                pos.update({"on_point": None, "phase": "driving", "trip_no": sg.get("trip_no")})
                return pos
            if sg["kind"] == "walk":
                a = node_xy(store, sg["to_node"]) or sxy
                b = point_xy(store, sg["point_id"]) or a
                x, y = _lerp_xy(a, b, frac)
                return {"x": x, "y": y, "node_id": None, "on_edge": None, "on_point": sg["point_id"],
                        "heading_to": sg["to_node"], "phase": "walking", "trip_no": sg.get("trip_no")}
            # service
            b = point_xy(store, sg["point_id"]) or node_xy(store, sg["to_node"]) or sxy
            return {"x": b[0], "y": b[1], "node_id": None, "on_edge": None, "on_point": sg["point_id"],
                    "heading_to": None, "phase": "serving", "trip_no": sg.get("trip_no")}
    # 恰好落在边界
    last = segs[-1]
    if last["kind"] == "service":
        b = point_xy(store, last["point_id"]) or sxy
        return {"x": b[0], "y": b[1], "node_id": None, "on_edge": None, "on_point": last["point_id"],
                "heading_to": None, "phase": "serving", "trip_no": last.get("trip_no")}
    return {"x": sxy[0], "y": sxy[1], "node_id": STATION_NODE, "on_edge": None, "on_point": None,
            "heading_to": None, "phase": "at_station", "trip_no": None}


# ---------------------------------------------------------------------------
# live_positions.json 读写 / 轨迹
# ---------------------------------------------------------------------------
_CACHE = {"live_mtime": None, "live": None, "queue_mtime": None, "queue": None, "segs": {}}


def _mtime(path):
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return None


def load_live_positions():
    mt = _mtime(LIVE_PATH)
    if _CACHE["live_mtime"] == mt and _CACHE["live"] is not None:
        return _CACHE["live"]
    data = _read_json(LIVE_PATH, default=None)
    if not isinstance(data, dict):
        data = {"updated_at": None, "positions": {}}
    data.setdefault("positions", {})
    _CACHE.update({"live_mtime": mt, "live": data})
    return data


_LOG_CACHE = {"mtime": None, "ts": [], "rows": []}


def load_position_log():
    """读取位置日志索引（按 mtime 缓存）。返回 {"ts": [...], "rows": [snapshot,...]}。"""
    mt = _mtime(POSITION_LOG_PATH)
    if _LOG_CACHE["mtime"] == mt and _LOG_CACHE["rows"]:
        return _LOG_CACHE
    ts_list, rows = [], []
    if mt is not None:
        with open(POSITION_LOG_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "ts" in row and isinstance(row.get("positions"), dict):
                    ts_list.append(int(row["ts"]))
                    rows.append(row)
    _LOG_CACHE.update({"mtime": mt, "ts": ts_list, "rows": rows})
    return _LOG_CACHE


def query_log_position(resource_id, ts):
    """从位置日志查询 resource_id 在 ts 时刻（最近一条 ts_log <= ts 的快照）的位置。"""
    log = load_position_log()
    if not log["ts"]:
        return None
    ts = int(ts)
    idx = bisect.bisect_right(log["ts"], ts) - 1
    if idx < 0:
        return None
    t = log["ts"][idx]
    if ts - t > POSITION_LOG_TOLERANCE_SECONDS:
        return None
    row = log["rows"][idx]
    pos = row["positions"].get(resource_id)
    if pos is None:
        return None
    out = dict(pos)
    out["log_ts"] = t
    out.setdefault("source", "simulated")
    return out


def _queue_cached():
    mt = qs.queue_mtime()
    if _CACHE["queue_mtime"] == mt and _CACHE["queue"] is not None:
        return _CACHE["queue"]
    data = qs.load_queue()
    if not isinstance(data, dict):
        data = None
    _CACHE.update({"queue_mtime": mt, "queue": data, "segs": {}})
    return data


def _append_tracks(ts, rows):
    try:
        _ensure_runtime_dirs()
        with open(TRACK_PATH, "a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        _LAST_WRITE.update({"failed": True, "at": fmt_ts(datetime.now(TZ_SH).timestamp()),
                            "message": f"{type(exc).__name__}: {exc}"})


def update_live_positions(store, q, ts, write=True, tracks=True):
    """按队列时刻表推演所有运力在 ts 的实时位置，写入 runtime/positions/live.json（+轨迹）。"""
    ts = int(ts)
    positions = {}
    track_rows = []
    for rid, r in q.get("resources", {}).items():
        pos = position_at(store, r, effective_time(r, ts))
        entry = {
            "resource_id": rid, "resource_type": r.get("resource_type"),
            "name": r.get("name"), "routing_mode": r.get("routing_mode"),
            "updated_at": ts,
            "status": r.get("status", "idle"),
            "x": pos["x"], "y": pos["y"], "node_id": pos["node_id"], "on_edge": pos["on_edge"],
            "on_point": pos["on_point"], "heading_to": pos["heading_to"], "phase": pos["phase"],
            "current_trip": r.get("current_trip"), "current_point": r.get("current_point"),
            "delay_minutes": r.get("delay_minutes", 0), "source": "simulated",
        }
        if r.get("resource_type") == "vehicle":
            entry["battery_pct"] = None
        positions[rid] = entry
        track_rows.append({"ts": ts, "ts_str": fmt_ts(ts), "resource_id": rid, "x": pos["x"], "y": pos["y"],
                           "node_id": pos["node_id"], "on_edge": pos["on_edge"], "phase": pos["phase"],
                           "status": r.get("status"), "source": "simulated"})
    data = {"updated_at": ts, "updated_at_str": fmt_ts(ts), "positions": positions}
    if write:
        _ensure_runtime_dirs()
        ok = _write_json_atomic(LIVE_PATH, data)
        if ok:
            _CACHE["live_mtime"] = _mtime(LIVE_PATH)
            _CACHE["live"] = data
        else:
            data["write_failed"] = True
            data["write_error_at"] = _LAST_WRITE["at"]
            data["write_error"] = _LAST_WRITE["message"]
            if _CACHE.get("live"):
                _CACHE["live"].setdefault("last_write_error", _LAST_WRITE.copy())
        if tracks:
            _append_tracks(ts, track_rows)
    return data


def report_positions(store, reports, ts=None, write=True):
    """外部实时上报（GPS/车载）写入 runtime/positions/live.json，source=gps。

    reports: {resource_id: {"x":.., "y":.., "node_id"?:.., "ts"?:.., "battery_pct"?:..}} 或 [{...}]
    返回更新后的条目列表；若 live 文件里没有该运力，则新建。
    """
    live = load_live_positions()
    ts_default = int(ts) if ts is not None else None
    out = []
    items = reports.items() if isinstance(reports, dict) else [(r.get("resource_id"), r) for r in reports]
    for rid, rep in items:
        if not rid:
            continue
        rep = dict(rep or {})
        rts = int(rep.get("ts", ts_default or 0)) or int(datetime.now(TZ_SH).timestamp())
        node_id = rep.get("node_id")
        x, y = rep.get("x"), rep.get("y")
        if node_id and (x is None or y is None):
            xy = node_xy(store, node_id)
            if xy:
                x, y = xy
        if x is None or y is None:
            continue
        if node_id and node_id not in store.nodes:
            node_id = None
        if not node_id:
            # 最近的已知节点
            best = None
            for nid, n in store.nodes.items():
                d = (float(n["x"]) - float(x)) ** 2 + (float(n["y"]) - float(y)) ** 2
                if best is None or d < best[0]:
                    best = (d, nid)
            node_id = best[1] if best else STATION_NODE
        old = live["positions"].get(rid, {})
        entry = dict(old)
        entry.update({
            "resource_id": rid,
            "resource_type": old.get("resource_type") or ("courier" if rid.startswith("C") else "vehicle"),
            "name": old.get("name", rid), "routing_mode": old.get("routing_mode"),
            "updated_at": rts, "status": rep.get("status", old.get("status", "delivering")),
            "x": float(x), "y": float(y), "node_id": node_id, "on_edge": None, "on_point": rep.get("on_point"),
            "heading_to": None, "phase": "reported", "source": "gps",
        })
        if "battery_pct" in rep:
            entry["battery_pct"] = rep["battery_pct"]
        live["positions"][rid] = entry
        out.append(entry)
    if out:
        live["updated_at"] = max(e["updated_at"] for e in out)
        live["updated_at_str"] = fmt_ts(live["updated_at"])
        if write:
            _ensure_runtime_dirs()
            ok = _write_json_atomic(LIVE_PATH, live)
            if ok:
                _CACHE["live_mtime"] = _mtime(LIVE_PATH)
                _CACHE["live"] = live
                _append_tracks(live["updated_at"], [
                    {"ts": e["updated_at"], "ts_str": fmt_ts(e["updated_at"]), "resource_id": e["resource_id"],
                     "x": e["x"], "y": e["y"], "node_id": e["node_id"], "on_edge": None, "phase": "reported",
                     "status": e.get("status"), "source": "gps"} for e in out])
            else:
                live["write_failed"] = True
                live["write_error_at"] = _LAST_WRITE["at"]
                live["write_error"] = _LAST_WRITE["message"]
    return out


# ---------------------------------------------------------------------------
# 调度起点：任意时刻运力从哪出发（Agent 1/2 用）
# ---------------------------------------------------------------------------
def _edge_length(store, mode, a, b):
    try:
        for v, w, _eid, _rname in store._adj.get(mode, {}).get(a, []):
            if v == b:
                return float(w)
    except Exception:
        pass
    pa, pb = node_xy(store, a), node_xy(store, b)
    if pa and pb:
        return ((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2) ** 0.5
    return 0.0


def candidates_from_position(store, pos, mode):
    """把当前位置转成 [(起点节点, 到该节点的额外距离 m)]，供路网 Dijkstra 起步。"""
    if not pos:
        return [{"node": STATION_NODE, "offset_m": 0.0}]
    on_edge = pos.get("on_edge")
    if on_edge:
        a, b, f = on_edge.get("from_node"), on_edge.get("to_node"), float(on_edge.get("progress", 0.0))
        if a in store.nodes and b in store.nodes:
            length = _edge_length(store, mode, a, b)
            return [{"node": a, "offset_m": round(f * length, 1)},
                    {"node": b, "offset_m": round((1.0 - f) * length, 1)}]
    node_id = pos.get("node_id")
    if node_id in store.nodes:
        return [{"node": node_id, "offset_m": 0.0}]
    if pos.get("x") is not None and pos.get("y") is not None:
        best = None
        for nid, n in store.nodes.items():
            dx, dy = float(n["x"]) - float(pos["x"]), float(n["y"]) - float(pos["y"])
            d = (dx * dx + dy * dy) ** 0.5
            if best is None or d < best[0]:
                best = (d, nid)
        if best:
            return [{"node": best[1], "offset_m": round(best[0], 1)}]
    return [{"node": STATION_NODE, "offset_m": 0.0}]


def current_trip_state(resource_id, ts, queue=None):
    """判断 resource_id 在时刻 ts 是否正在执行某趟任务（已装车出发但还没送完所有货、还没回网点）。

    返回 {"busy": True, "busy_until": 本趟返回网点时刻, "trip_no": 趟次, "remaining_minutes": 剩余分钟}
    或 {"busy": False}。
    规则：车上还有货时必须先把当前趟全部送完并回到网点 ST，才能装新单出发（不能中途立即掉头回站）。
    """
    base = {"busy": False, "busy_until": None, "current_trip": None,
            "locked_intervals": [], "future_trips": [], "next_free_windows": [],
            "state_known": False}
    q = queue if queue is not None else _queue_cached()
    if not isinstance(q, dict):
        return base
    r = (q.get("resources") or {}).get(resource_id)
    if not r:
        return base
    delay_sec = int(r.get("delay_minutes", 0)) * 60
    delay_from = r.get("delay_from")
    ts = int(ts)
    base["state_known"] = True
    intervals = []
    for tr in sorted(r.get("trips") or [], key=lambda t: int(t["depart_at"])):
        d = int(tr["depart_at"])
        ret = int(tr["return_at"])
        load_start = int(tr.get("load_start_at", tr["depart_at"]))
        if delay_from:
            if ret <= int(delay_from):
                pass
            elif load_start >= int(delay_from):
                load_start += delay_sec
                d += delay_sec
                ret += delay_sec
            else:
                ret += delay_sec
        intervals.append({"start": load_start, "end": ret, "trip_no": tr.get("trip_no"),
                          "depart_at": d, "load_start_at": load_start})
        if d > ts:
            base["future_trips"].append({"trip_no": tr.get("trip_no"), "depart_at": d, "return_at": ret})
        if d <= ts < ret:
            base.update({"busy": True, "busy_until": ret, "current_trip": tr.get("trip_no"),
                         "trip_no": tr.get("trip_no"),
                         "remaining_minutes": round((ret - ts) / 60.0, 2)})
    base["locked_intervals"] = intervals
    cursor = ts
    for iv in intervals:
        if iv["end"] <= cursor:
            continue
        if iv["start"] > cursor:
            base["next_free_windows"].append({"start": cursor, "end": iv["start"]})
        cursor = max(cursor, iv["end"])
    base["next_free_windows"].append({"start": cursor, "end": None})
    return base


def start_candidates(store, resource_id, ts, mode, queue=None, live=None):
    """返回 resource_id 在时刻 ts 的路网起步候选（含来源标记）。"""
    ts = int(ts)
    live = live if live is not None else load_live_positions()
    entry = (live.get("positions") or {}).get(resource_id)
    if entry and entry.get("source") == "gps" and entry.get("updated_at") is not None \
            and abs(int(entry["updated_at"]) - ts) <= GPS_FRESH_SECONDS:
        cands = candidates_from_position(store, entry, mode)
        for c in cands:
            c["source"] = "gps"
            c["updated_at"] = int(entry["updated_at"])
            c["x"], c["y"] = entry.get("x"), entry.get("y")
        return cands
    # 2) 位置日志（position_log.jsonl，由 position_logger 按任务队列每 5 秒写入）
    if queue is None:
        logged = query_log_position(resource_id, ts)
        if logged is not None and logged.get("source") != "gps":
            cands = candidates_from_position(store, logged, mode)
            src = "position_log" if logged.get("source") == "simulated" else logged.get("source")
            for c in cands:
                c["source"] = src
                c["updated_at"] = int(logged.get("log_ts", ts))
                c["x"], c["y"] = logged.get("x"), logged.get("y")
            return cands
    q = queue if queue is not None else _queue_cached()
    if isinstance(q, dict) and resource_id in (q.get("resources") or {}):
        r = q["resources"][resource_id]
        delay_sec = int(r.get("delay_minutes", 0)) * 60
        key = resource_id
        segs = _CACHE["segs"].get(key)
        if segs is None or queue is not None:
            segs = build_segments(store, r)
            if queue is None:
                _CACHE["segs"][key] = segs
        pos = position_at(store, r, ts - delay_sec, segs)
        cands = candidates_from_position(store, pos, mode)
        for c in cands:
            c["source"] = "simulated"
            c["updated_at"] = ts
            c["x"], c["y"] = pos.get("x"), pos.get("y")
        return cands
    return [{"node": STATION_NODE, "offset_m": 0.0, "source": "station", "updated_at": ts}]
