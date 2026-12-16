# -*- coding: utf-8 -*-
"""构建并渲染哈工大顺丰网点（模拟）固定地图：输出 hit_station_map.json / hit_station_map.png。"""
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Polygon as MplPolygon, FancyBboxPatch, FancyArrowPatch, Circle
import matplotlib.patheffects as pe
from matplotlib.lines import Line2D
from matplotlib import font_manager

ROOT = Path(__file__).resolve().parent
FONT = "C:/Windows/Fonts/msyh.ttc"
FONT_B = "C:/Windows/Fonts/msyhbd.ttc"
fp = font_manager.FontProperties(fname=FONT)
fpb = font_manager.FontProperties(fname=FONT_B)

MAP_ID = "HRB-HIT-MAP-V1"

# ---------------- 节点（局部平面坐标，单位：米，x 向东、y 向北） ----------------
NODES = {
    "XDZ_W": (60, 580), "HX_X1": (210, 610), "XDZ_2": (380, 645), "XDZ_3": (600, 688),
    "XDZ_4": (800, 710), "XDZ_5": (960, 728), "XDZ_6": (1100, 745), "XDZ_E": (1290, 765),
    "HX_NN": (70, 930), "HX_N": (130, 780), "HX_X2": (290, 420), "HX_S1": (350, 240),
    "HX_S2": (420, 60), "XF_W": (40, 180), "XF_M": (170, 320),
    "JIAO_N": (1120, 950), "JIAO_0": (1110, 850), "JIAO_1": (1070, 520), "JIAO_2": (1040, 330),
    "JIAO_S": (1010, 100),
    "FAN_W": (230, 790), "FAN_1": (330, 800), "FAN_2": (600, 820), "FAN_3": (820, 855),
    "FAN_4": (1020, 915), "FH_M": (600, 760), "ST": (615, 725), "QX_M": (350, 720),
    "GS_M": (810, 800), "HC_M": (975, 820), "HC_N": (1050, 980),
    "GATE_N": (620, 640), "MAIN": (650, 540), "LIB": (760, 555), "DORM": (850, 515),
    "GYM": (780, 430), "EAST_GATE": (930, 565), "WEST_PLAZA": (510, 560), "SOUTH": (680, 350),
    "SOUTH_W": (500, 430), "EAST_S": (920, 400),
}
NODE_NAMES = {
    "XDZ_W": "西大直街西口", "HX_X1": "西大直街×和兴路", "XDZ_2": "西大直街×曲线街",
    "XDZ_3": "西大直街×复华街", "XDZ_4": "西大直街×公司街", "XDZ_5": "西大直街×海城街",
    "XDZ_6": "西大直街×教化街", "XDZ_E": "西大直街东口", "HX_NN": "和兴路北口",
    "HX_N": "和兴路×繁荣街", "HX_X2": "和兴路×学府路", "HX_S1": "和兴路南段",
    "HX_S2": "和兴路南口", "XF_W": "学府路西口", "XF_M": "学府路中段",
    "JIAO_N": "教化街北口", "JIAO_0": "教化街北段", "JIAO_1": "教化街×校园东门",
    "JIAO_2": "教化街×校园南路", "JIAO_S": "教化街南口", "FAN_W": "繁荣街西段",
    "FAN_1": "繁荣街×曲线街", "FAN_2": "繁荣街×复华街", "FAN_3": "繁荣街×公司街",
    "FAN_4": "繁荣街×海城街", "FH_M": "复华街中段", "ST": "顺丰哈工大网点",
    "QX_M": "曲线街中段", "GS_M": "公司街中段", "HC_M": "海城街中段", "HC_N": "海城街北口",
    "GATE_N": "工大正门", "MAIN": "工大主楼", "LIB": "工大图书馆", "DORM": "工大12公寓",
    "GYM": "工大体育馆", "EAST_GATE": "工大东门", "WEST_PLAZA": "工大西广场",
    "SOUTH": "工大南门", "SOUTH_W": "校园西南路口", "EAST_S": "校园东南路口",
}

ROADS = [
    dict(id="R01", name="西大直街", klass="主干道", access=["human", "vehicle"],
         nodes=["XDZ_W", "HX_X1", "XDZ_2", "XDZ_3", "XDZ_4", "XDZ_5", "XDZ_6", "XDZ_E"]),
    dict(id="R02", name="和兴路", klass="主干道", access=["human", "vehicle"],
         nodes=["HX_NN", "HX_N", "HX_X1", "HX_X2", "HX_S1", "HX_S2"]),
    dict(id="R03", name="学府路", klass="主干道", access=["human", "vehicle"],
         nodes=["XF_W", "XF_M", "HX_X2"]),
    dict(id="R04", name="教化街", klass="主干道", access=["human", "vehicle"],
         nodes=["JIAO_N", "JIAO_0", "XDZ_6", "JIAO_1", "JIAO_2", "JIAO_S"]),
    dict(id="R05", name="繁荣街", klass="次干道", access=["human", "vehicle"],
         nodes=["HX_N", "FAN_W", "FAN_1", "FAN_2", "FAN_3", "FAN_4", "JIAO_N"]),
    dict(id="R06", name="复华街", klass="次干道", access=["human", "vehicle"],
         nodes=["FAN_2", "FH_M", "ST", "XDZ_3"]),
    dict(id="R07", name="曲线街", klass="次干道", access=["human", "vehicle"],
         nodes=["XDZ_2", "QX_M", "FAN_1"]),
    dict(id="R08", name="公司街", klass="次干道", access=["human", "vehicle"],
         nodes=["XDZ_4", "GS_M", "FAN_3"]),
    dict(id="R09", name="海城街", klass="次干道", access=["human", "vehicle"],
         nodes=["XDZ_5", "HC_M", "FAN_4", "HC_N"]),
    dict(id="R10", name="校园主路", klass="校园道路", access=["human", "vehicle"],
         nodes=["XDZ_3", "GATE_N", "MAIN", "SOUTH"]),
    dict(id="R11", name="校园中轴路", klass="校园道路", access=["human", "vehicle"],
         nodes=["MAIN", "LIB", "DORM", "EAST_GATE", "JIAO_1"]),
    dict(id="R12", name="校园西路", klass="校园道路", access=["human", "vehicle"],
         nodes=["XDZ_2", "WEST_PLAZA", "MAIN"]),
    dict(id="R13", name="校园南路", klass="校园道路", access=["human", "vehicle"],
         nodes=["WEST_PLAZA", "SOUTH_W", "GYM", "EAST_S", "JIAO_2"]),
    dict(id="R14", name="校园步行道", klass="步行小径", access=["human"],
         nodes=["LIB", "GYM", "DORM"]),
    dict(id="R15", name="校园南支路", klass="步行小径", access=["human"],
         nodes=["SOUTH", "SOUTH_W"]),
]

ZONES = [
    dict(zone_id="A", name="校园片区", note="哈尔滨工业大学一校区内部及门口"),
    dict(zone_id="B", name="繁荣片区", note="繁荣街、复华街、曲线街、公司街、海城街北侧住宅区"),
    dict(zone_id="C", name="西大直街片区", note="西大直街沿线写字楼与教化街商圈"),
    dict(zone_id="D", name="和兴片区", note="和兴路、学府路沿线住宅与地铁口"),
]

# 派送点位：(id, 名称, 类别, 所属片区, 地址, x, y, 接入节点, 备注)
RAW_POINTS = [
    ("P01", "工大一校区·主楼", "校园", "A", "南岗区西大直街92号（工大主楼）", 640, 555, "MAIN", "校园核心楼宇"),
    ("P02", "工大一校区·图书馆", "校园", "A", "哈尔滨工业大学一校区图书馆", 775, 570, "LIB", ""),
    ("P03", "工大一校区·12公寓", "校园", "A", "哈尔滨工业大学一校区12公寓", 870, 525, "DORM", "顺丰校园服务点所在公寓"),
    ("P04", "工大一校区·体育馆", "校园", "A", "哈尔滨工业大学一校区体育馆", 765, 415, "GYM", ""),
    ("P05", "工大一校区·东门驿站", "快递驿站", "A", "工大东门教化街侧驿站", 950, 570, "EAST_GATE", "可代收/暂存"),
    ("P06", "工大一校区·西广场", "校园", "A", "工大西广场实验楼群", 495, 570, "WEST_PLAZA", ""),
    ("P07", "工大一校区·南门实验楼", "校园", "A", "工大南门材料/航天实验楼", 695, 335, "SOUTH", ""),
    ("P08", "繁荣小区·南区", "住宅", "B", "南岗区繁荣街112号繁荣小区南区", 575, 840, "FAN_2", "网点所在小区"),
    ("P09", "繁荣小区·北区", "住宅", "B", "南岗区繁荣街北侧繁荣小区", 305, 825, "FAN_1", ""),
    ("P10", "复华小区·南区", "住宅", "B", "南岗区复华街复华小区南区", 630, 755, "FH_M", ""),
    ("P11", "复华小区·北区", "住宅", "B", "南岗区繁荣街复华小区北区", 625, 845, "FAN_2", ""),
    ("P12", "曲线街社区", "住宅", "B", "南岗区曲线街居民区", 325, 735, "QX_M", ""),
    ("P13", "公司街小区", "住宅", "B", "南岗区公司街小区", 838, 805, "GS_M", ""),
    ("P14", "海城街小区", "住宅", "B", "南岗区海城街小区", 1003, 825, "HC_M", ""),
    ("P15", "西大直街·写字楼A座", "写字楼", "C", "南岗区西大直街写字楼A座（模拟）", 800, 740, "XDZ_4", ""),
    ("P16", "西大直街·写字楼B座", "写字楼", "C", "南岗区西大直街写字楼B座（模拟）", 960, 755, "XDZ_5", ""),
    ("P17", "教化电子城", "写字楼", "C", "南岗区教化街电子商城（模拟）", 1095, 540, "JIAO_1", ""),
    ("P18", "教化街公寓", "住宅", "C", "南岗区教化街北段公寓", 1140, 860, "JIAO_0", ""),
    ("P19", "工大正门快递柜", "快递驿站", "C", "西大直街工大正门智能快递柜", 645, 650, "GATE_N", "无人车接驳点"),
    ("P20", "和兴路地铁口", "交通枢纽", "D", "和兴路地铁站出入口（模拟）", 232, 632, "HX_X1", ""),
    ("P21", "和兴花园（模拟）", "住宅", "D", "和兴路东侧住宅小区（模拟）", 260, 435, "HX_X2", ""),
    ("P22", "林兴社区（模拟）", "住宅", "D", "和兴路南段林兴社区（模拟）", 380, 250, "HX_S1", ""),
    ("P23", "学府路驿站", "快递驿站", "D", "学府路中段驿站（模拟）", 190, 335, "XF_M", ""),
    ("P24", "和兴路商业街", "写字楼", "D", "和兴路北段商业街（模拟）", 160, 798, "HX_N", ""),
]

BOUNDARY = [(15, 870), (70, 970), (300, 985), (480, 955), (650, 985), (880, 1000), (1090, 985),
            (1230, 930), (1320, 790), (1370, 640), (1320, 460), (1240, 250), (1160, 90),
            (1040, 30), (870, 10), (640, 20), (430, 35), (330, 130), (180, 110), (80, 220),
            (40, 430), (15, 620)]

LANDMARKS = [
    dict(name="哈尔滨工业大学（一校区）", kind="campus",
         polygon=[(430, 640), (600, 678), (800, 703), (1000, 700), (1060, 520), (1030, 350),
                  (925, 295), (860, 350), (700, 320), (525, 430), (465, 555)]),
    dict(name="繁荣小区", kind="residential",
         polygon=[(240, 748), (360, 752), (382, 828), (252, 840)]),
    dict(name="复华小区", kind="residential",
         polygon=[(525, 765), (700, 775), (715, 835), (540, 845)]),
    dict(name="海城小区", kind="residential",
         polygon=[(905, 765), (1005, 772), (1020, 862), (925, 862)]),
]


def build_data():
    edges = []
    seq = 0
    for road in ROADS:
        nids = road["nodes"]
        polyline = [list(NODES[n]) for n in nids]
        length = 0.0
        for a, b in zip(nids, nids[1:]):
            seq += 1
            (x1, y1), (x2, y2) = NODES[a], NODES[b]
            seg = round(math.hypot(x2 - x1, y2 - y1), 1)
            length += seg
            edges.append(dict(edge_id=f"E{seq:03d}", road_id=road["id"], road_name=road["name"],
                              road_class=road["klass"], from_node=a, to_node=b, length_m=seg,
                              access=road["access"], bidirectional=True))
        road["polyline"] = polyline
        road["length_m"] = round(length, 1)
        road["edges"] = [e["edge_id"] for e in edges if e["road_id"] == road["id"]]

    nodes = [dict(node_id=nid, name=NODE_NAMES.get(nid, nid), x=c[0], y=c[1],
                  node_type="station" if nid == "ST" else ("intersection" if sum(nid in r["nodes"] for r in ROADS) > 1 else "road_point"))
             for nid, c in NODES.items()]

    points = []
    for pid, name, cat, zone, addr, x, y, node, note in RAW_POINTS:
        points.append(dict(point_id=pid, name=name, category=cat, zone_id=zone,
                           address=addr, x=x, y=y, access_node=node, note=note,
                           offset_m=round(math.hypot(x - NODES[node][0], y - NODES[node][1]), 1)))

    roads_out = [{k: r[k] for k in ("id", "name", "klass", "access", "length_m", "nodes", "polyline", "edges")}
                 for r in ROADS]
    connectors = []
    for p in points:
        n = NODES[p["access_node"]]
        connectors.append(dict(
            connector_id=f"X{p['point_id']}", point_id=p["point_id"], from_node=p["access_node"],
            to_x=p["x"], to_y=p["y"], length_m=p["offset_m"], access=["human"],
            connector_type="point_access",
            note="点位到路网接入节点的末端接驳边；仅人工末端可用，无人车停靠接入节点后由人工完成上门"
            if p["offset_m"] > 0 else "点位与路网节点重合",
            geometry=[[n[0], n[1]], [p["x"], p["y"]]]))
    return {
        "map_id": MAP_ID, "version": "1.0",
        "name": "顺丰哈工大网点服务地图（模拟）",
        "station_id": "HRB-HIT-01",
        "coordinate_system": {"type": "local_planar_meters", "unit": "米", "x_axis": "向东", "y_axis": "向北",
                              "origin": "地图左下角 (0,0) 为模拟参考原点，非真实经纬度"},
        "extent": {"x": [0, 1400], "y": [0, 1000]},
        "scale": {"pixels_per_meter_note": "以 extent 与 PNG 画布比例为准；比例尺见 PNG 左下角"},
        "station": {"station_id": "HRB-HIT-01", "name": "顺丰速运·哈尔滨工业大学网点（模拟）",
                    "node_id": "ST", "x": NODES["ST"][0], "y": NODES["ST"][1],
                    "address": "哈尔滨市南岗区西大直街92号繁荣小区内（模拟定位）"},
        "service_boundary": [list(p) for p in BOUNDARY],
        "zones": ZONES,
        "nodes": nodes,
        "roads": roads_out,
        "edges": edges,
        "connector_edges": connectors,
        "graph_meta": {
            "directed": False,
            "weight": "length_m",
            "node_count": len(nodes),
            "edge_count": len(edges),
            "connector_edge_count": len(connectors),
            "modes": {
                "human_walk": {"access": ["human"], "road_classes": ["主干道", "次干道", "校园道路", "步行小径"]},
                "human_ebike": {"access": ["human"], "road_classes": ["主干道", "次干道", "校园道路"]},
                "unmanned_campus_vehicle": {"access": ["vehicle"], "road_classes": ["主干道", "次干道", "校园道路"]},
                "unmanned_shuttle": {"access": ["vehicle"], "road_classes": ["主干道", "次干道", "校园道路"]}
            },
            "path_rule": "路径只能在 roads/edges 上沿相邻节点前进，禁止点位之间的直线跳跃；"
                         "起点/终点为点位时先经 connector_edges 接入 access_node（无人车只走 vehicle 边，不进入 connector 末端）",
            "routing_config": "config/routing.json"
        },
        "delivery_points": points,
        "landmarks": LANDMARKS,
        "legend": {"node_types": ["station", "intersection", "road_point"],
                   "road_classes": ["主干道", "次干道", "校园道路", "步行小径"],
                   "access": {"human": "全部道路可通行", "vehicle": "仅可通行 access 含 vehicle 的道路"},
                   "point_categories": ["校园", "住宅", "写字楼", "快递驿站", "交通枢纽"]},
        "note": "所有坐标、地址与名称均为赛事原型模拟数据；街道布局参考哈尔滨市南岗区哈工大周边真实路名。",
    }


def render(data):
    x_min, x_max = data["extent"]["x"]
    y_min, y_max = data["extent"]["y"]
    fig = plt.figure(figsize=(14, 10.2), dpi=220)
    fig.patch.set_facecolor("#f5f2ea")
    ax = fig.add_axes([0.035, 0.145, 0.93, 0.775])
    ax.set_facecolor("#f5f2ea")

    # 背景微网格
    for gx in range(0, 1401, 100):
        ax.plot([gx, gx], [y_min, y_max], color="#ebe6da", lw=0.55, zorder=0)
    for gy in range(0, 1001, 100):
        ax.plot([x_min, x_max], [gy, gy], color="#ebe6da", lw=0.55, zorder=0)

    # 服务范围
    ax.add_patch(MplPolygon(data["service_boundary"], closed=True, facecolor="#e7f1e6",
                            edgecolor="#3f7d5a", linewidth=2.2, linestyle=(0, (8, 4)), zorder=1, alpha=0.95))
    ax.add_patch(MplPolygon(data["service_boundary"], closed=True, facecolor="none",
                            edgecolor="#ffffff", linewidth=5.5, zorder=0.9, alpha=0.6))

    # 地标区块
    for lm in LANDMARKS:
        if lm["kind"] == "campus":
            fc, ec = "#dce9f4", "#a9c3d8"
            size = 16
        else:
            fc, ec = "#f0e9db", "#d4c8b4"
            size = 8.5
        ax.add_patch(MplPolygon(lm["polygon"], closed=True, facecolor=fc, edgecolor=ec,
                                linewidth=0.9, zorder=2, alpha=0.95, joinstyle="round"))
        cx = sum(p[0] for p in lm["polygon"]) / len(lm["polygon"])
        cy = sum(p[1] for p in lm["polygon"]) / len(lm["polygon"])
        ax.text(cx, cy, lm["name"], fontproperties=fpb, fontsize=size,
                color="#5d6f7f" if lm["kind"] == "campus" else "#93866f",
                ha="center", va="center", alpha=0.55 if lm["kind"] == "campus" else 0.75, zorder=3)

    # 道路
    color_map = {"主干道": "#e9a44c", "次干道": "#93a5b5", "校园道路": "#6f9ec7", "步行小径": "#7fa98a"}
    width_map = {"主干道": 10.5, "次干道": 6.6, "校园道路": 6.0, "步行小径": 3.0}
    order = {"步行小径": 0, "校园道路": 1, "次干道": 2, "主干道": 3}
    for r in sorted(data["roads"], key=lambda r: order[r["klass"]]):
        xs = [p[0] for p in r["polyline"]]
        ys = [p[1] for p in r["polyline"]]
        ls = (0, (4, 3)) if r["klass"] == "步行小径" else "-"
        # 阴影 + 白色描边 + 路面
        ax.plot([x + 4 for x in xs], [y - 4 for y in ys], color="#2f3540", alpha=0.07,
                linewidth=width_map[r["klass"]] + 7, solid_capstyle="round", solid_joinstyle="round", zorder=4)
        ax.plot(xs, ys, color="#ffffff", linewidth=width_map[r["klass"]] + 4.6, solid_capstyle="round",
                solid_joinstyle="round", zorder=5)
        ax.plot(xs, ys, color=color_map[r["klass"]], linewidth=width_map[r["klass"]], linestyle=ls,
                solid_capstyle="round", solid_joinstyle="round", zorder=6, alpha=0.96)
        if r["klass"] == "主干道":
            ax.plot(xs, ys, color="#fff4dc", linewidth=1.3, linestyle=(0, (7, 6)), zorder=6.5, alpha=0.85)

    # 道路名（沿道路排布，白描边文字）
    def road_angle(points):
        (x1, y1), (x2, y2) = points
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1))
        if ang > 90:
            ang -= 180
        if ang < -90:
            ang += 180
        return ang

    road_labels = [
        ("西大直街", [(1100, 745), (1290, 765)], (1195, 758)),
        ("和兴路", [(210, 610), (290, 420)], (250, 515)),
        ("学府路", [(40, 180), (170, 320)], (102, 248)),
        ("教化街", [(1070, 520), (1040, 330)], (1055, 425)),
        ("繁荣街", [(330, 800), (600, 820)], (465, 810)),
        ("复华街", [(600, 760), (615, 725)], (590, 745)),
        ("曲线街", [(350, 720), (330, 800)], (346, 762)),
        ("公司街", [(800, 710), (810, 800)], (812, 760)),
        ("海城街", [(975, 820), (1020, 915)], (1005, 868)),
        ("校园主路", [(620, 640), (650, 540)], (628, 592)),
        ("校园中轴路", [(650, 540), (760, 555)], (708, 548)),
        ("校园西路", [(510, 560), (650, 540)], (470, 600)),
        ("校园南路", [(780, 430), (920, 400)], (850, 415)),
    ]
    stroke = [pe.withStroke(linewidth=3.8, foreground="#ffffff")]
    for name, seg, (lx, ly) in road_labels:
        ang = road_angle(seg)
        if name in ("校园主路", "复华街", "曲线街", "公司街", "海城街", "校园西路"):
            ang = 0
        col = "#a86412" if name in ("西大直街", "和兴路", "学府路", "教化街") else "#5e7285"
        if name in ("校园主路", "校园中轴路", "校园西路", "校园南路"):
            col = "#3f6f97"
        ax.text(lx, ly, name, fontproperties=fpb, fontsize=9.2, color=col, ha="center", va="center",
                rotation=ang, rotation_mode="anchor", zorder=7, path_effects=stroke)

    # 节点小点
    for n in data["nodes"]:
        if n["node_id"] == "ST":
            continue
        ax.scatter([n["x"]], [n["y"]], s=13, c="#4a4a4a", zorder=7, alpha=0.5, linewidths=0)

    # 点位接入路网的末端接驳线
    for c in data.get("connector_edges", []):
        (x1, y1), (x2, y2) = c["geometry"]
        ax.plot([x1, x2], [y1, y2], color="#7b8794", linewidth=0.9, linestyle=(0, (2, 2)),
                alpha=0.55, zorder=7.5)

    # 图钉点位
    cat_style = {
        "校园": ("#3b82f6", "o"), "住宅": ("#16a36a", "o"), "写字楼": ("#8b5cf6", "s"),
        "快递驿站": ("#f59e0b", "^"), "交通枢纽": ("#0ea5e9", "D"),
    }
    label_offsets = {
        "P01": (8, 11), "P02": (10, -18), "P03": (10, -18), "P04": (8, -15), "P05": (10, 8),
        "P06": (-10, 14), "P07": (8, -13), "P08": (-10, 15), "P09": (-8, 14), "P10": (-64, -18),
        "P11": (8, 12), "P12": (8, -15), "P13": (8, 10), "P14": (12, -21), "P15": (12, -30),
        "P16": (10, 16), "P17": (10, -12), "P18": (8, 8), "P19": (10, 6), "P20": (8, -16),
        "P21": (-10, 14), "P22": (8, 10), "P23": (-8, 14), "P24": (10, 8),
    }
    for p in data["delivery_points"]:
        color, marker = cat_style[p["category"]]
        ax.scatter([p["x"]], [p["y"]], s=95, c="#ffffff", marker=marker, zorder=8.8, linewidths=0)
        ax.scatter([p["x"]], [p["y"]], s=64, c=color, marker=marker, edgecolors="white",
                   linewidths=1.2, zorder=9)
        dx, dy = label_offsets.get(p["point_id"], (8, 8))
        ax.annotate(p["name"], (p["x"], p["y"]), xytext=(dx, dy), textcoords="offset points",
                    fontproperties=fp, fontsize=7.4, color="#2f3540", zorder=10,
                    arrowprops=dict(arrowstyle="-", color=color, alpha=0.35, lw=0.6) if abs(dx) > 40 or abs(dy) > 20 else None,
                    bbox=dict(boxstyle="round,pad=0.22", facecolor="white", edgecolor=color,
                              linewidth=0.5, alpha=0.86))

    # 片区标签（彩色胶囊）
    zone_badges = [
        (980, 465, "A  校园片区", "#3b82f6"),
        (760, 935, "B  繁荣片区", "#16a36a"),
        (1235, 640, "C  西大直街片区", "#8b5cf6"),
        (185, 165, "D  和兴片区", "#0ea5e9"),
    ]
    for x, y, t, c in zone_badges:
        ax.text(x, y, t, fontproperties=fpb, fontsize=10.5, color=c, ha="center", va="center", zorder=12,
                bbox=dict(boxstyle="round,pad=0.45", facecolor="white", edgecolor=c, linewidth=1.1, alpha=0.92))

    # 网点标记
    st = data["station"]
    ax.scatter([st["x"]], [st["y"]], s=760, c="#ffffff", marker="o", zorder=11, alpha=0.95, linewidths=0)
    ax.scatter([st["x"]], [st["y"]], s=430, c="#e14436", marker="*", edgecolors="#ffffff", linewidths=1.5, zorder=12)
    ax.annotate("顺丰哈工大网点\nHRB-HIT-01 · 08:00–20:00", (st["x"], st["y"]), xytext=(18, 18),
                textcoords="offset points", fontproperties=fpb, fontsize=8.8, color="#b3261e", zorder=13,
                bbox=dict(boxstyle="round,pad=0.35", facecolor="white", edgecolor="#e14436",
                          linewidth=1.1, alpha=0.97),
                arrowprops=dict(arrowstyle="-", color="#e14436", lw=1.0, alpha=0.7))

    # 图例（底部独立卡片）
    legend_items = [
        Line2D([0], [0], marker="*", color="w", markerfacecolor="#e14436", markersize=15, label="顺丰网点"),
        Line2D([0], [0], color="#e9a44c", lw=7, label="主干道（人/车）"),
        Line2D([0], [0], color="#93a5b5", lw=5, label="次干道（人/车）"),
        Line2D([0], [0], color="#6f9ec7", lw=4.5, label="校园道路（人/车）"),
        Line2D([0], [0], color="#7fa98a", lw=2.5, ls=(0, (4, 3)), label="步行小径（仅人工）"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor="#3b82f6", markersize=9, label="校园"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor="#16a36a", markersize=9, label="住宅"),
        Line2D([0], [0], marker="s", color="w", markerfacecolor="#8b5cf6", markersize=9, label="写字楼"),
        Line2D([0], [0], marker="^", color="w", markerfacecolor="#f59e0b", markersize=10, label="快递驿站"),
        Line2D([0], [0], marker="D", color="w", markerfacecolor="#0ea5e9", markersize=8, label="交通枢纽"),
    ]
    leg = ax.legend(handles=legend_items, loc="upper center", bbox_to_anchor=(0.5, -0.028), fontsize=8.8,
                    frameon=True, facecolor="white", edgecolor="#ddd7ca", framealpha=1.0, ncol=5,
                    prop=fp, columnspacing=1.6, handletextpad=0.6, borderpad=0.8,
                    title="图  例", title_fontproperties=fpb)
    leg.get_frame().set_linewidth(1.0)
    leg.set_zorder(20)

    # 标题区
    fig.add_artist(plt.Rectangle((0.045, 0.842), 0.006, 0.075, transform=fig.transFigure,
                                 facecolor="#e14436", edgecolor="none", zorder=30))
    fig.text(0.063, 0.918, "顺丰哈工大网点服务地图", fontproperties=fpb, fontsize=24,
             color="#28323c", ha="left", va="center")
    fig.text(0.063, 0.878, "HRB-HIT-01  ·  哈尔滨市南岗区西大直街 92 号繁荣小区附近（模拟）  ·  网点营业 08:00–20:00",
             fontproperties=fp, fontsize=10.5, color="#6f6a5e", ha="left", va="center")
    fig.text(0.063, 0.848, "服务边界 / 路网 / 24 个派送点位 / 4 个片区  ·  坐标单位：米  ·  局部平面坐标系（模拟）",
             fontproperties=fp, fontsize=9, color="#918b7d", ha="left", va="center")

    # 指北针
    ax.add_patch(Circle((1330, 905), 46, facecolor="white", edgecolor="#ddd7ca", linewidth=1.0, zorder=19))
    ax.add_patch(FancyArrowPatch((1330, 872), (1330, 935), arrowstyle="-|>", mutation_scale=18,
                                 color="#3d4a3a", linewidth=2.0, zorder=20))
    ax.text(1330, 952, "N", fontproperties=fpb, fontsize=12, ha="center", va="center", color="#3d4a3a", zorder=20)

    # 比例尺卡片
    ax.add_patch(FancyBboxPatch((70, 38), 320, 92, boxstyle="round,pad=0.02,rounding_size=14",
                                facecolor="white", edgecolor="#ddd7ca", linewidth=1.0, zorder=19, alpha=0.96))
    sx, sy = 100, 70
    for i in range(4):
        ax.add_patch(plt.Rectangle((sx + i * 50, sy), 50, 7, facecolor="#3d4a3a" if i % 2 == 0 else "white",
                                   edgecolor="#3d4a3a", linewidth=0.9, zorder=20))
    for i in range(5):
        ax.text(sx + i * 50, sy + 16, str(i * 50), fontproperties=fp, fontsize=7.5, ha="center", color="#3d4a3a", zorder=20)
    ax.text(sx + 200, sy + 36, "比例尺（米）", fontproperties=fp, fontsize=8, ha="center", color="#6f6a5e", zorder=20)

    # 免责说明
    ax.text(1360, 28, "模拟地图 · 仅供赛事原型演示 · 街道名参考哈工大周边真实路名，坐标与点位为虚构",
            fontproperties=fp, fontsize=8, ha="right", va="bottom", color="#8a867a", zorder=20)

    ax.set_xlim(x_min, x_max)
    ax.set_ylim(y_min, y_max)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    for sp in ax.spines.values():
        sp.set_color("#d6d0c2")
        sp.set_linewidth(1.0)
    out_png = ROOT / "hit_station_map.png"
    fig.savefig(out_png, dpi=220, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_png


def main():
    data = build_data()
    with open(ROOT / "hit_station_map.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    png = render(data)
    print("已生成:", ROOT / "hit_station_map.json")
    print("已生成:", png, "| 节点", len(data["nodes"]), "道路", len(data["roads"]),
          "边", len(data["edges"]), "点位", len(data["delivery_points"]))


if __name__ == "__main__":
    main()
