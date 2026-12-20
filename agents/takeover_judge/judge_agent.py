# -*- coding: utf-8 -*-
"""接管判定智能体：内置 Dijkstra 路径搜索 + ETA 计算 + L1/L2/L3 三层边界规则判定。

用法：
    python agents/takeover_judge/judge_agent.py SF2600001
    python agents/takeover_judge/judge_agent.py --limit 50
    python agents/takeover_judge/judge_agent.py --stats

规则与阈值读取 config/takeover_rules.json；路径与运力读取 config/routing.json、
config/couriers.json、config/vehicles.json、config/station.json 与 data/map/hit_station_map.json。
"""
import argparse
import csv
import heapq
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "agents") not in sys.path:
    sys.path.insert(0, str(ROOT / "agents"))
import positions as positions_mod  # noqa: E402
from time_utils import (  # noqa: E402
    local_hm_to_ts, parse_order_timestamp, parse_timestamp,
)

MAP_PATH = ROOT / "data" / "map" / "hit_station_map.json"
ORDERS_PATH = ROOT / "data" / "dispatch_orders.csv"
CONFIG_DIR = ROOT / "config"

TZ_SH = timezone(timedelta(hours=8))
INF = float("inf")


def _load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class DataStore:
    """只读加载地图、配置与订单数据（进程内缓存）。"""

    def __init__(self):
        self.map = _load_json(MAP_PATH)
        self.rules = _load_json(CONFIG_DIR / "takeover_rules.json")
        self.routing = _load_json(CONFIG_DIR / "routing.json")
        self.couriers = _load_json(CONFIG_DIR / "couriers.json")["couriers"]
        self.vehicles = _load_json(CONFIG_DIR / "vehicles.json")["vehicles"]
        self.station = _load_json(CONFIG_DIR / "station.json")
        self._orders = None

        self.nodes = {n["node_id"]: n for n in self.map["nodes"]}
        self.edges = self.map["edges"]
        self.points = {p["point_id"]: p for p in self.map["delivery_points"]}
        self.point_by_xy = {(int(p["x"]), int(p["y"])): p for p in self.map["delivery_points"]}
        self.connectors = {c["point_id"]: c for c in self.map.get("connector_edges", [])}
        self.modes = self.routing["modes"]
        self._adj = {}
        for mode_name in self.modes:
            self._adj[mode_name] = self._build_adj(mode_name)

    def _build_adj(self, mode_name):
        mode = self.modes[mode_name]
        allowed_access = set(mode["allowed_edge_access"])
        allowed_classes = set(mode["allowed_road_classes"])
        adj = {}
        for e in self.edges:
            if not (set(e["access"]) & allowed_access):
                continue
            if e["road_class"] not in allowed_classes:
                continue
            a, b = e["from_node"], e["to_node"]
            adj.setdefault(a, []).append((b, e["length_m"], e["edge_id"], e["road_name"]))
            adj.setdefault(b, []).append((a, e["length_m"], e["edge_id"], e["road_name"]))
        return adj

    def orders(self):
        if self._orders is None:
            with open(ORDERS_PATH, encoding="utf-8-sig", newline="") as f:
                self._orders = list(csv.DictReader(f))
        return self._orders

    def order_by_id(self, dispatch_id):
        for o in self.orders():
            if o["dispatch_id"] == dispatch_id:
                return o
        return None


# ---------------------------------------------------------------------------
# Dijkstra 路径搜索
# ---------------------------------------------------------------------------
def dijkstra(store, start_node, end_node, mode_name):
    """在路网上求最短路（无向图，边权 length_m）。返回节点序列、边序列与距离。"""
    if start_node not in store.nodes or end_node not in store.nodes:
        return dict(reachable=False, distance_m=INF, path_nodes=[], edge_ids=[], road_names=[])
    if start_node == end_node:
        return dict(reachable=True, distance_m=0.0, path_nodes=[start_node], edge_ids=[], road_names=[])
    adj = store._adj[mode_name]
    dist = {start_node: 0.0}
    prev = {}
    heap = [(0.0, start_node)]
    visited = set()
    while heap:
        d, u = heapq.heappop(heap)
        if u in visited:
            continue
        visited.add(u)
        if u == end_node:
            break
        for v, w, eid, rname in adj.get(u, []):
            nd = d + w
            if nd < dist.get(v, INF):
                dist[v] = nd
                prev[v] = (u, eid, rname)
                heapq.heappush(heap, (nd, v))
    if end_node not in dist:
        return dict(reachable=False, distance_m=INF, path_nodes=[], edge_ids=[], road_names=[])
    path_nodes, edge_ids, road_names = [end_node], [], []
    cur = end_node
    while cur != start_node:
        u, eid, rname = prev[cur]
        path_nodes.append(u)
        edge_ids.append(eid)
        road_names.append(rname)
        cur = u
    path_nodes.reverse()
    edge_ids.reverse()
    road_names.reverse()
    return dict(reachable=True, distance_m=round(dist[end_node], 1),
                path_nodes=path_nodes, edge_ids=edge_ids, road_names=road_names)


def route_to_point(store, from_node, point_id, mode_name):
    """从节点出发到点位的路径与 ETA。人工模式加 connector 接驳段，无人车只到接入节点。"""
    point = store.points[point_id]
    mode = store.modes[mode_name]
    road = dijkstra(store, from_node, point["access_node"], mode_name)
    if not road["reachable"]:
        return dict(reachable=False, road=road, connector_m=0.0, eta_minutes=None)
    connector = store.connectors.get(point_id)
    connector_m = connector["length_m"] if (connector and mode.get("can_use_connector")) else 0.0
    # 无人车只走到接入节点/接驳点，末端由人工；ETA 含末端步行接驳与点位服务时间
    handoff_m = connector["length_m"] if connector else 0.0
    thresholds = store.rules["thresholds"]
    walk_speed = thresholds.get("connector_walk_speed_m_per_min", 80)
    service_min = thresholds.get("service_minutes_per_order", 4)
    speed = mode["speed_m_per_min"]
    eta = road["distance_m"] / speed + handoff_m / walk_speed + service_min
    return dict(reachable=True, road=road, connector_m=round(connector_m, 1),
                handoff_m=round(handoff_m, 1), eta_minutes=round(eta, 2))


# ---------------------------------------------------------------------------
# 辅助解析
# ---------------------------------------------------------------------------
def parse_history(order):
    """返回历史列表；None 表示格式非法（G01），[] 表示确实没有历史。

    合法历史项必须含 attempt 以及 status/exception_type/outcome 之一。
    JSON 对象、字符串、非法 JSON、非对象项都视为非法，不再静默当成空数组。
    """
    raw = order.get("delivery_history")
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None
    else:
        data = raw
    if not isinstance(data, list):
        return None
    for item in data:
        if not isinstance(item, dict):
            return None
        if parse_timestamp(item.get("attempt")) is None:
            return None
        if not any(key in item for key in ("status", "exception_type", "outcome")):
            return None
    return data


SUCCESS_HISTORY_STATUS = {
    "已签收", "已送达", "签收", "成功", "完成", "delivered", "success", "completed",
}
FAILURE_HISTORY_STATUS = {
    "异常", "失败", "异常重派", "failed", "failure", "exception", "error",
}
FAILURE_OUTCOMES = {"second_delivery", "address_changed", "return_flow"}


def _is_failure_history(item):
    status = str(item.get("status", "")).strip().lower()
    if status in {str(x).lower() for x in SUCCESS_HISTORY_STATUS}:
        return False
    if status in {str(x).lower() for x in FAILURE_HISTORY_STATUS}:
        return True
    etype = str(item.get("exception_type", "")).strip()
    if etype and etype.lower() not in {"正常", "无", "none", "success", "已签收"}:
        return True
    if str(item.get("outcome", "")).strip() in FAILURE_OUTCOMES:
        return True
    return False


def history_failures(history):
    """按 attempt 去重后的失败事件（成功、联系记录、重复上报不计）。"""
    failures, seen = [], set()
    for index, item in enumerate(history or []):
        if not isinstance(item, dict) or not _is_failure_history(item):
            continue
        key = parse_timestamp(item.get("attempt"))
        key = ("attempt", key) if key is not None else ("index", index)
        if key in seen:
            continue
        seen.add(key)
        failures.append(item)
    return failures


_CLAUSE_SPLIT = re.compile(r"[，,。；;！!？?\n\r]")
_NEG_PREFIX_SINGLE = ("无", "未", "非", "没", "不")
_NEG_PREFIX_MULTI = ("没有", "不再", "尚未", "暂未")
_RELEASE_TOKENS = ("解除", "取消", "结束")
_RELEASE_BLOCKERS = ("未", "尚未", "暂未", "没有", "不", "预计", "明日", "将于", "待", "计划", "之后", "以后")


def _release_in(window):
    """窗口内出现“解除/取消/结束”，且不是“尚未解除/预计明日解除”等未完成表述。"""
    for token in _RELEASE_TOKENS:
        idx = window.find(token)
        if idx < 0:
            continue
        before = window[:idx]
        if any(blocker in before for blocker in _RELEASE_BLOCKERS):
            continue
        return True
    return False


def keyword_hit(text, keywords):
    """分句识别天气关键词，明确否定/解除表达不命中。"""
    for clause in _CLAUSE_SPLIT.split(str(text or "")):
        clause = clause.strip()
        if not clause:
            continue
        for keyword in keywords or []:
            if not keyword:
                continue
            start = 0
            while True:
                idx = clause.find(keyword, start)
                if idx < 0:
                    break
                prefix = clause[max(0, idx - 6):idx]
                suffix = clause[idx + len(keyword):idx + len(keyword) + 6]
                negative = any(prefix.endswith(token) for token in _NEG_PREFIX_SINGLE) or \
                    any(token in prefix[-4:] for token in _NEG_PREFIX_MULTI) or \
                    _release_in(prefix) or _release_in(suffix)
                if not negative:
                    return True
                start = idx + len(keyword)
    return False


def match_point(store, order):
    try:
        x, y = int(order.get("norm_x")), int(order.get("norm_y"))
    except (TypeError, ValueError):
        return None
    return store.point_by_xy.get((x, y))


def parse_price(order):
    v = (order.get("item_price") or "").strip()
    if v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def features_of(order):
    raw = order.get("item_features") or ""
    return [x.strip() for x in raw.split(";") if x.strip()]


def parcel_count_of(order):
    """演示数据缺逐件包裹数时按一单一件假设（可在订单中提供 parcel_count 覆盖）。"""
    value = parse_timestamp(order.get("parcel_count"))
    return max(1, int(value)) if value is not None else 1


def _number(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def order_weight_kg(order):
    total = _number(order.get("total_weight_kg"))
    if total is not None:
        return total
    per = _number(order.get("parcel_weight_kg"))
    return per * parcel_count_of(order) if per is not None else None


def order_volume_m3(order):
    total = _number(order.get("total_volume_m3"))
    if total is not None:
        return total
    per = _number(order.get("parcel_volume_m3"))
    return per * parcel_count_of(order) if per is not None else None


def capacity_totals(resource, orders):
    """件数/重量/体积三维校验；缺失维度明确标记为未核实，不用 0/无穷大代填。"""
    orders = list(orders or [])
    pieces = sum(parcel_count_of(o) for o in orders)
    weights = [order_weight_kg(o) for o in orders]
    volumes = [order_volume_m3(o) for o in orders]
    weight = sum(weights) if weights and all(v is not None for v in weights) else None
    volume = sum(volumes) if volumes and all(v is not None for v in volumes) else None
    max_pieces_raw = resource.get("max_pieces")
    capacity_orders = resource.get("capacity_orders", resource.get("capacity", INF))
    max_pieces = int(max_pieces_raw) if max_pieces_raw is not None else int(capacity_orders)
    max_weight = _number(resource.get("max_weight_kg"))
    max_volume = _number(resource.get("max_volume_m3"))
    missing = []
    if max_pieces_raw is None:
        missing.append("max_pieces")
    if max_weight is None:
        missing.append("max_weight_kg")
    if max_volume is None:
        missing.append("max_volume_m3")
    if weight is None:
        missing.append("order_weight_kg")
    if volume is None:
        missing.append("order_volume_m3")
    exceeded = []
    if pieces > max_pieces:
        exceeded.append({"field": "pieces", "value": pieces, "limit": max_pieces})
    if weight is not None and max_weight is not None and weight > max_weight:
        exceeded.append({"field": "weight_kg", "value": round(weight, 3), "limit": max_weight})
    if volume is not None and max_volume is not None and volume > max_volume:
        exceeded.append({"field": "volume_m3", "value": round(volume, 4), "limit": max_volume})
    return {
        "pieces": pieces, "weight_kg": round(weight, 3) if weight is not None else None,
        "volume_m3": round(volume, 4) if volume is not None else None,
        "max_pieces": max_pieces, "max_pieces_source": "max_pieces" if max_pieces_raw is not None else "capacity_orders",
        "max_weight_kg": max_weight, "max_volume_m3": max_volume,
        "missing_fields": missing, "verified": not missing, "exceeded": exceeded,
    }


def local_dt(ts):
    return datetime.fromtimestamp(int(ts), TZ_SH)


def in_shift(ts, start_hm, end_hm):
    t = local_dt(ts).time()
    sh, sm = map(int, start_hm.split(":"))
    eh, em = map(int, end_hm.split(":"))
    return (sh, sm) <= (t.hour, t.minute) <= (eh, em)


def resource_window(resource, resource_type, evaluated_at):
    """返回当前业务日的可上岗窗口；已过窗口返回 (None, 原因)。

    before shift/operating start 仍保留为“未来可用”候选（B7/E14），由调用方
    计算 waiting 分钟；E17 再用整趟返站时间判断是否真的能在窗口内完成。
    """
    if resource_type == "courier":
        start_hm = resource.get("shift_start", "08:00")
        end_hm = resource.get("shift_end", "20:00")
    else:
        op = resource.get("operating_hours", {}) or {}
        start_hm = op.get("start", "00:00")
        end_hm = op.get("end", "23:59")
    start = local_hm_to_ts(evaluated_at, start_hm)
    end = local_hm_to_ts(evaluated_at, end_hm)
    if int(evaluated_at) > end:
        reason = "已过班次时间" if resource_type == "courier" else "已过运营时间"
        return None, reason
    available_from = max(int(evaluated_at), start)
    return {
        "shift_start": start, "shift_end": end,
        "available_from": available_from,
        "waiting": available_from > int(evaluated_at),
    }, ""


# ---------------------------------------------------------------------------
# 候选运力与规则判定
# ---------------------------------------------------------------------------
def evaluate_candidate(store, resource, resource_type, point, evaluated_at, mode_name, thresholds,
                       start_cache=None, window=None, parcel_count=1):
    """计算单个运力的完整候选时间。

    新订单必须回网点装货后起算；在途运力先完成当前趟；未来已锁定趟次
    （含装货段）全部参与空档判断；GPS/位置日志只用于估算回站成本。
    """
    rid = resource["courier_id"] if resource_type == "courier" else resource["vehicle_id"]
    mode = store.modes[mode_name]
    speed = mode["speed_m_per_min"]
    connector = store.connectors.get(point["point_id"])
    handoff_m = connector["length_m"] if connector else 0.0
    walk_speed = thresholds.get("connector_walk_speed_m_per_min", 80)
    service_min = thresholds.get("service_minutes_per_order", 4)
    defaults = store.station.get("defaults", {}) or {}
    load_minutes = (int(defaults.get("load_prepare_seconds", 180))
                    + int(defaults.get("load_seconds_per_parcel", 12)) * max(1, int(parcel_count))) / 60.0
    deadline = int(point["_deadline"])

    station = positions_mod.STATION_NODE
    if window is None:
        window, _ = resource_window(resource, resource_type, evaluated_at)
        if window is None:
            return None
    state = positions_mod.current_trip_state(rid, evaluated_at)
    intervals = sorted(state.get("locked_intervals") or [], key=lambda item: item["start"])
    busy = state if state.get("busy") else None
    position_source = None
    return_to_station_min = None
    if window.get("waiting"):
        # 尚未到班/到运营时间：人在网点待命，等到 available_from 再开始装载
        start = {"node": station, "offset_m": 0.0, "source": "waiting_shift",
                 "updated_at": evaluated_at, "available_from": window["available_from"]}
        ready_at = int(window["available_from"])
    elif busy:
        start = {"node": station, "offset_m": 0.0, "source": "after_current_trip",
                 "updated_at": evaluated_at, "busy_until": busy["busy_until"],
                 "busy_remaining_minutes": busy.get("remaining_minutes"),
                 "current_trip": busy.get("trip_no")}
        ready_at = max(int(window["available_from"]), int(busy["busy_until"]))
    else:
        # 新订单的包裹在网点。位置数据只用于估算回到网点的成本，不作为取货起点。
        pos_cands = positions_mod.start_candidates(store, rid, evaluated_at, mode_name)
        position_source = pos_cands[0].get("source") if pos_cands else "station"
        for pc in pos_cands:
            ret_home = dijkstra(store, pc["node"], station, mode_name)
            if ret_home["reachable"]:
                cost = (ret_home["distance_m"] + float(pc.get("offset_m", 0.0))) / speed
                if return_to_station_min is None or cost < return_to_station_min:
                    return_to_station_min = cost
        start = {"node": station, "offset_m": 0.0, "source": "station",
                 "updated_at": evaluated_at}
        return_to_station_min = return_to_station_min or 0.0
        ready_at = max(int(window["available_from"]),
                       int(evaluated_at) + int(round(return_to_station_min * 60)))
    if return_to_station_min is None:
        return_to_station_min = 0.0
    road = dijkstra(store, station, point["access_node"], mode_name)
    ret = dijkstra(store, point["access_node"], station, mode_name)
    if not road["reachable"] or not ret["reachable"]:
        return None
    total_road = road["distance_m"]
    to_min = load_minutes + total_road / speed + handoff_m / walk_speed + service_min
    back_min = handoff_m / walk_speed + ret["distance_m"] / speed
    duration_sec = int(round((to_min + back_min) * 60))
    start_at = int(ready_at)
    for iv in intervals:
        if iv["end"] <= start_at:
            continue
        if start_at + duration_sec <= iv["start"]:
            break
        start_at = max(start_at, iv["end"])
    eta_at = start_at + int(round(to_min * 60))
    return_at = eta_at + int(round(back_min * 60))
    shift_ok = return_at <= int(window["shift_end"])
    eta_min = round((eta_at - int(evaluated_at)) / 60.0, 2)
    slack = round((deadline - eta_at) / 60.0, 2)
    mode_can_connector = bool(mode.get("can_use_connector"))
    return {
        "resource_id": rid,
        "resource_type": resource_type,
        "name": resource["name"],
        "routing_mode": mode_name,
        "start_position": {
            "source": start.get("source", "station"),
            "node": start["node"],
            "offset_m": start.get("offset_m", 0.0),
            "x": start.get("x"), "y": start.get("y"),
            "updated_at": start.get("updated_at"),
            "available_from": window["available_from"],
            "available_from_str": local_dt(window["available_from"]).strftime("%Y-%m-%d %H:%M:%S"),
            "waiting": bool(window.get("waiting")),
            "position_source": position_source,
            "return_to_station_minutes": round(return_to_station_min, 2),
            **({"busy": True, "current_trip": start.get("current_trip"),
                "busy_until": start.get("busy_until"),
                "busy_until_str": local_dt(start["busy_until"]).strftime("%Y-%m-%d %H:%M:%S"),
                "busy_remaining_minutes": start.get("busy_remaining_minutes")}
               if start.get("source") == "after_current_trip" else {}),
        },
        "distance_m": round(total_road, 1),
        "return_to_station_m": round(ret["distance_m"], 1),
        "connector_m": handoff_m if mode_can_connector else 0.0,
        "load_minutes": round(load_minutes, 2),
        "return_minutes": round(back_min, 2),
        "eta_minutes": eta_min,
        "eta_at": eta_at,
        "slack_minutes": slack,
        "return_at": return_at,
        "return_at_str": local_dt(return_at).strftime("%Y-%m-%d %H:%M:%S") if return_at else None,
        "shift_end": int(window["shift_end"]),
        "shift_end_str": local_dt(window["shift_end"]).strftime("%Y-%m-%d %H:%M:%S"),
        "shift_ok": shift_ok,
        "wait_minutes": round((start_at - int(evaluated_at)) / 60.0, 2),
        "available_from": int(window["available_from"]),
        "immediate": start_at <= int(evaluated_at),
        "state_known": bool(state.get("state_known")),
        "locked_intervals": intervals,
        "valid": slack >= 0 and shift_ok,
        "path_nodes": road["path_nodes"],
        "edge_ids": road["edge_ids"],
        "road_names": road["road_names"],
    }


def build_candidates(store, order, point, evaluated_at, current_routes=None):
    thresholds = store.rules["thresholds"]
    zone = point["zone_id"]
    current_routes = current_routes or {}
    candidates, excluded = [], []
    start_cache = {}
    weekday = local_dt(evaluated_at).isoweekday()
    parcel_count = parcel_count_of(order)

    for c in store.couriers:
        cid = c["courier_id"]
        reason = ""
        if not c.get("online"):
            reason = "未在线"
        elif zone not in c.get("service_areas", []):
            reason = "不在服务片区"
        elif weekday not in c.get("work_days", [1, 2, 3, 4, 5, 6, 7]):
            reason = "休息日不在班"
        elif len(current_routes.get(cid, [])) >= int(c.get("capacity_orders", INF)):
            reason = "容量已满"
        if reason:
            excluded.append({"resource_id": cid, "resource_type": "courier", "reason": reason})
            continue
        window, window_reason = resource_window(c, "courier", evaluated_at)
        if window is None:
            excluded.append({"resource_id": cid, "resource_type": "courier", "reason": window_reason})
            continue
        cand = evaluate_candidate(store, c, "courier", point, evaluated_at, c["routing_mode"], thresholds,
                                  start_cache, window, parcel_count)
        if cand is None:
            excluded.append({"resource_id": cid, "resource_type": "courier", "reason": "路网不可达"})
        else:
            cand["capacity"] = capacity_totals(c, [order])
            if cand["capacity"]["exceeded"]:
                cand["valid"] = False
            candidates.append(cand)

    for v in store.vehicles:
        vid = v["vehicle_id"]
        reason = ""
        if not v.get("online"):
            reason = "未在线（维护中）" if v.get("status") == "maintenance" else "未在线"
        elif zone not in v.get("service_areas", []):
            reason = "不在服务片区"
        elif len(current_routes.get(vid, [])) >= int(v.get("capacity_orders", INF)):
            reason = "容量已满"
        if reason:
            excluded.append({"resource_id": vid, "resource_type": "vehicle", "reason": reason})
            continue
        window, window_reason = resource_window(v, "vehicle", evaluated_at)
        if window is None:
            excluded.append({"resource_id": vid, "resource_type": "vehicle", "reason": window_reason})
            continue
        cand = evaluate_candidate(store, v, "vehicle", point, evaluated_at, v["routing_mode"], thresholds,
                                  start_cache, window, parcel_count)
        if cand is None:
            excluded.append({"resource_id": vid, "resource_type": "vehicle", "reason": "路网不可达"})
        else:
            cand["capacity"] = capacity_totals(v, [order])
            if cand["capacity"]["exceeded"]:
                cand["valid"] = False
            candidates.append(cand)

    # 候选排序：可行优先 → 立即可执行优先（B7/E14，无需等待时先比较可立即执行的方案）
    # → 无人车优先（无人车段不计入人工耗时）→ 余量降序 → 距离升序 → 编号
    candidates.sort(key=lambda x: (0 if x["valid"] else 1,
                                   0 if x.get("immediate") else 1,
                                   0 if x["resource_type"] == "vehicle" else 1,
                                   -x["slack_minutes"], x["distance_m"], x["resource_id"]))
    return candidates, excluded


def judge_order(store, order, now_ts=None, current_routes=None, incident_type=""):
    """对单张订单做 L1/L2/L3 判定，返回判定结果字典（不修改任何状态）。"""
    rules_cfg = store.rules
    thresholds = rules_cfg["thresholds"]
    keywords = rules_cfg["keywords"]

    # ---- 基础数据解析 ----
    point = match_point(store, order)
    eligible_at = parse_order_timestamp(order.get("eligible_at"))
    deadline = parse_order_timestamp(order.get("deadline"))
    parsed_now = parse_timestamp(now_ts) if now_ts is not None else None
    evaluated_at = parsed_now if parsed_now is not None else (eligible_at or 0)
    if eligible_at is not None and evaluated_at < eligible_at:
        evaluated_at = eligible_at
    history = parse_history(order)
    failures = history_failures(history) if history else []
    time_invalid = eligible_at is None or deadline is None or deadline <= eligible_at
    price = parse_price(order)
    feats = features_of(order)
    weather = order.get("weather_forecast") or ""
    customer_note = (order.get("customer_note") or "").strip()

    hit = []          # list of (rule_id, reason)
    candidates, excluded = [], []

    # ---- L3 硬规则 ----
    if point is None or not (order.get("address") or "").strip() or history is None or time_invalid:
        hit.append(("G01", "订单点位无法匹配地图、地址为空、历史记录非法或时间字段缺失/非法/截止不晚于可调度时间"))

    if not any(r[0] == "G01" for r in hit):
        point = dict(point)
        point["_deadline"] = deadline
        candidates, excluded = build_candidates(store, order, point, evaluated_at, current_routes)
        feasible = [c for c in candidates if c["valid"]]
        if not candidates:
            hit.append(("G03", "候选池为空：片区无在线可用运力"))
        elif not feasible or evaluated_at >= deadline:
            hit.append(("G02", "所有候选路线均预计超时或无法在班次/运营结束前完成，时效不可行"))

    if keyword_hit(weather, keywords["weather_stop"]):
        hit.append(("G04", "天气预告含停派级关键词（停派/封路/暴雪等），需人工决定是否暂停"))
    if history:
        controversy = any(str(h.get("exception_type", "")) in keywords["history_controversy_exception_types"]
                          for h in failures)
        if len(failures) >= thresholds["history_takeover_failures"] or controversy:
            hit.append(("G05", f"派送历史失败 {len(failures)} 次或含争议异常，需人工接管"))
    high_value = (price is not None and price >= thresholds["high_value_threshold_yuan"]) or ("贵重物品" in feats)
    if incident_type and high_value:
        hit.append(("G06", "高价值件发生异常，须人工接管"))

    # ---- L2 风险规则 ----
    l2_hits = []
    if high_value and not incident_type:
        l2_hits.append(("G07", "高价值件首次派单，须人工确认"))
    high_feat_hits = [f for f in feats if f in keywords["high_risk_item_features"] and f != "贵重物品"]
    if customer_note or high_feat_hits:
        why = []
        if customer_note:
            why.append("客户特殊要求")
        if high_feat_hits:
            why.append("高风险物品特征(" + ",".join(high_feat_hits) + ")")
        l2_hits.append(("G08", "；".join(why) + "，须人工确认"))
    if keyword_hit(weather, keywords["weather_warning"]) and not any(r[0] == "G04" for r in hit):
        l2_hits.append(("G09", "天气预告含预警关键词，须人工确认"))
    if candidates:
        valid_sorted = [c for c in candidates if c["valid"]]
        if valid_sorted:
            best = valid_sorted[0]
            if 0 <= best["slack_minutes"] <= thresholds["auto_min_slack_minutes"]:
                l2_hits.append(("G10", f"最优候选最小余量 {best['slack_minutes']} 分钟，未超过 "
                                       f"{thresholds['auto_min_slack_minutes']} 分钟"))
            # 候选并列只在同一优先级类别内比较：无人车已按策略优先，不因与人工余量相同而再要求人工确认
            same_class = [c for c in valid_sorted[1:] if c["resource_type"] == best["resource_type"]]
            if same_class:
                gap = round(best["slack_minutes"] - same_class[0]["slack_minutes"], 2)
                if gap <= thresholds["candidate_tie_epsilon_minutes"]:
                    l2_hits.append(("G11", f"最优与次优余量差 {gap} 分钟，候选并列"))
    if history and failures and len(failures) < thresholds["history_takeover_failures"]:
        # 常规二次派送（历史异常均为“无人接/无法进入”且未达接管次数）可由智能体自主重约，不再强制 L2；
        # 改址、拒收/退货等争议异常仍落 G12（拒收/退货同时命中 L3 G05）
        auto_types = set(keywords.get("history_auto_retry_exception_types", []))
        routine = bool(auto_types) and all(
            isinstance(h, dict) and str(h.get("exception_type", "")) in auto_types for h in failures)
        if not routine:
            l2_hits.append(("G12", "历史异常后重新派送，须人工确认地址/联系结果"))
    if price is None:
        l2_hits.append(("G13", "物品价格未知，无法判断是否高价值，须人工确认"))

    # ---- 汇总层级 ----
    l3_hits = [r for r in hit if r[0] in ("G01", "G02", "G03", "G04", "G05", "G06")]
    if l3_hits:
        hit = l3_hits
        level = "L3"
    elif l2_hits:
        hit = l2_hits
        level = "L2"
    else:
        level = "L1"
        valid_sorted = [c for c in candidates if c["valid"]]
        if valid_sorted:
            best0 = valid_sorted[0]
            prefix = "无人车优先（无人车段不计入人工耗时）：" if best0["resource_type"] == "vehicle" else ""
            hit = [("G14", f"{prefix}{best0['name']}为最优人选，最小余量 {best0['slack_minutes']} 分钟")]
        else:
            hit = [("G14", "满足自主条件")]

    rules = [h[0] for h in hit]
    reason = "；".join(h[1] for h in hit)
    valid_sorted = [c for c in candidates if c["valid"]]
    best = valid_sorted[0] if valid_sorted else None

    fallback_map = {
        "L1": [
            "下发后回执延迟或写入失败 → 冻结重发并人工核对",
            "下发前候选签名变化 → 回退重算;仍变化 → L3",
            f"已核实 L1 回退率 > {int(thresholds['fallback_rate_limit'] * 100)}% → 暂停新增 L1 并主管复测",
        ],
        "L2": [
            f"人工确认超时 {thresholds['confirmation_timeout_seconds']} 秒 → L3",
            f"连续 {thresholds['max_reject_before_takeover']} 次整组否决 → L3",
            "确认后路线/候选变化 → 回退重算，仍变化 → L3",
        ],
        "L3": ["保持人工工单，不自动恢复"],
    }
    next_step_map = {
        "L1": {"go_to": "agent2_plan -> agent3_audit", "pass_to_agent2": True, "need_human": False,
               "desc": "L1 智能体自主：交给 Agent 2 生成路径推荐，再由 Agent 3 审核后直接下发"},
        "L2": {"go_to": "agent2_plan -> human_confirm -> agent3_audit", "pass_to_agent2": True, "need_human": True,
               "desc": "L2 人工确认：交给 Agent 2 生成路径推荐，再由人工确认后进入 Agent 3 审核"},
        "L3": {"go_to": "manual_takeover", "pass_to_agent2": False, "need_human": True,
               "desc": "L3 人工接管：不进入 Agent 2，直接转人工处理"},
    }

    tz_name = store.station.get("timezone", "Asia/Shanghai")
    return {
        "agent": "agent1_takeover_judge",
        "dispatch_id": order.get("dispatch_id", ""),
        "level": level,
        "level_label": rules_cfg["levels"][level]["label"],
        "rules": rules,
        "reason": reason,
        "evaluated_at": evaluated_at,
        "evaluated_at_str": local_dt(evaluated_at).strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": tz_name,
        "point": {k: point[k] for k in ("point_id", "name", "zone_id", "access_node")} if point else None,
        "evidence": {
            "candidates_available": len(candidates),
            "candidates_feasible": len(valid_sorted),
            "best_slack_minutes": best["slack_minutes"] if best else None,
        },
        "next_step": next_step_map[level],
        "fallback_conditions": fallback_map[level],
        "responsible": rules_cfg["levels"][level]["responsible"],
        "note": "Agent 1 只输出 L1/L2/L3 判定，不生成派送路径方案（路径由 Agent 2 生成；L3 不进入 Agent 2）",
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="接管判定智能体（L1/L2/L3）")
    ap.add_argument("dispatch_id", nargs="?", help="派单ID，如 SF2600001；不填时需配合 --limit/--stats")
    ap.add_argument("--limit", type=int, default=0, help="批量评估前 N 条订单并输出层级统计")
    ap.add_argument("--stats", action="store_true", help="评估全部订单并输出层级统计")
    a = ap.parse_args()

    store = DataStore()
    if a.dispatch_id:
        order = store.order_by_id(a.dispatch_id)
        if order is None:
            raise SystemExit(f"未找到订单 {a.dispatch_id}")
        print(json.dumps(judge_order(store, order), ensure_ascii=False, indent=2))
        return

    orders = store.orders()
    if a.limit:
        orders = orders[:a.limit]
    results = [judge_order(store, o) for o in orders]
    counts = {}
    rule_counts = {}
    for r in results:
        counts[r["level"]] = counts.get(r["level"], 0) + 1
        for rule in r["rules"]:
            rule_counts[rule] = rule_counts.get(rule, 0) + 1
    print(json.dumps({
        "evaluated_orders": len(results),
        "level_counts": counts,
        "rule_counts": dict(sorted(rule_counts.items())),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
