"""生成进入顺丰网点的模拟订单数据（离线、纯标准库、固定随机种子可复现）。

仅生成订单表 dataset/dispatch_orders.csv。
口径：赛题 1.1 附件《模拟数据包 SF-AI-DP-2026-V1》§一至§五 + 黑龙江赛区（哈尔滨南岗区）场景。
所有姓名、地址、订单号、坐标与价格均为虚构，仅用于比赛原型演示。

用法：
    python generate_dataset.py
    python generate_dataset.py --days 5 --volume 6000 --seed 7 --out dataset
"""
import argparse
import csv
import json
import math
import random
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ_SH = timezone(timedelta(hours=8))
BASE_DATE = "2026-12-15"
EPOCH_BASE = int(datetime(2026, 12, 15, 0, 0, 0, tzinfo=TZ_SH).timestamp())


def ts(day, minute_of_day=None):
    if minute_of_day is None:
        day, minute_of_day = divmod(int(day), 1440)
    return EPOCH_BASE + int(day) * 86400 + int(minute_of_day) * 60


def date_str(day):
    return datetime.fromtimestamp(EPOCH_BASE + int(day) * 86400, TZ_SH).strftime("%Y-%m-%d")


DEFAULTS = dict(
    seed=20261215,
    volume=3000,
    days=3,
    mode="offpeak",
    high_value=5000,
    high_value_rate=0.003,
    note_rate=0.03,
    shift_start=480,
    shift_close=1200,
)

MAP_PATH = Path(__file__).resolve().parent / "map" / "hit_station_map.json"
_MAP_POINTS = None


def map_points():
    """从 data/map/hit_station_map.json 读取 24 个派送点位（坐标/地址/片区）。"""
    global _MAP_POINTS
    if _MAP_POINTS is None:
        data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
        _MAP_POINTS = data["delivery_points"]
    return _MAP_POINTS


# 每日到件波次：(当日分钟, 单量占比, 波次说明, 各类型条件权重(同城两小时,半日,次日), 是否顺延次日)
STOP_DISPATCH_TOD = 1110  # 18:30 截单
WAVES = [
    (480, 0.19, "早班到件", (0.35, 0.45, 0.20), False),                 # 08:00
    (600, 0.19, "上午加车", (0.35, 0.45, 0.20), False),                 # 10:00
    (780, 0.14, "午后到件", (0.35, 0.00, 0.65), False),                 # 13:00
    (960, 0.24, "16:00新批次", (0.35, 0.00, 0.65), False),              # 16:00
    (1080, 0.14, "晚班到件", (0.00, 0.00, 1.00), False),                # 18:00
    (1170, 0.10, "临近收班到件（仅次日件，顺延次晨入池）", (0.00, 0.00, 1.00), True),  # 19:30
]
DISPATCH_TYPES = ["同城两小时", "半日", "次日"]

NOTES = ["到楼下后先电话联系，交本人签收", "请放前台或驿站，勿打电话", "需本人签收并出示取件码",
         "请送货上门", "工作日白天无人，请改约傍晚"]
CATALOG = {
    "文件证件": (["合同文件", "毕业证书", "营业执照", "发票单据", "档案材料"], (50, 300), ["薄件", "需签收"]),
    "服饰鞋包": (["羽绒服", "运动鞋", "双肩包", "毛衣外套", "围巾手套"], (100, 1500), ["怕潮", "怕压"]),
    "数码产品": (["手机", "笔记本电脑", "平板电脑", "蓝牙耳机", "智能手表", "相机"], (800, 4500),
                 ["易碎", "怕压", "锂电池"]),
    "食品生鲜": (["哈尔滨红肠", "冷冻水饺", "东北大米", "野生蘑菇", "蓝莓礼盒", "冻梨"], (60, 600),
                 ["有保质期", "生鲜", "需冷藏", "易腐"]),
    "美妆个护": (["化妆品套装", "护肤品", "香水", "洗发水礼盒"], (100, 2500), ["液体", "易碎", "怕压"]),
    "医药保健": (["保健食品", "常用药品", "维生素片", "医用敷料"], (50, 500), ["有保质期", "怕潮"]),
    "日用百货": (["日用套装", "收纳箱", "厨房用品", "保温杯", "床上四件套"], (30, 300), ["无特殊特征", "怕压"]),
    "母婴用品": (["奶粉", "纸尿裤", "婴儿车", "儿童玩具"], (100, 2000), ["有保质期", "怕潮", "怕压"]),
    "家电家具": (["电饭煲", "取暖器", "空气净化器", "小型洗衣机", "折叠桌"], (200, 3000),
                 ["易碎", "怕压", "不可倒置"]),
    "其他": (["杂项物品"], (30, 500), ["无特殊特征"]),
}
WEATHER_NORMAL = [
    "晴，-22~-13℃，西北风3级，路面干燥",
    "多云，-19~-11℃，风力2级，能见度良好",
    "晴转多云，-20~-12℃，微风，路面有薄霜",
    "阴，-17~-9℃，东北风3级，气温偏低",
]
WEATHER_SNOW = "中雪，-16~-9℃，东北风4级，道路湿滑有结冰，能见度较低，可能影响时效"


def q(x):
    return max(0, min(100, int(round(x))))


def pick_weighted(rng, items, weights):
    r = rng.random() * sum(weights)
    acc = 0.0
    for item, w in zip(items, weights):
        acc += w
        if r <= acc:
            return item
    return items[-1]


def allocate(total, shares):
    names = [s[0] for s in shares]
    raw = [total * s[1] for s in shares]
    counts = [max(1, int(math.floor(r))) for r in raw]
    diff = total - sum(counts)
    order = sorted(range(len(shares)), key=lambda i: raw[i] - math.floor(raw[i]), reverse=True)
    i = 0
    while diff > 0:
        counts[order[i % len(order)]] += 1
        diff -= 1
        i += 1
    while diff < 0:
        for j in order[::-1]:
            if counts[j] > 1:
                counts[j] -= 1
                diff += 1
                break
    return dict(zip(names, counts))


def sample_sort_minutes(rng, wave_tod):
    """分拣时滞（分钟）：基础 10–46（众数约 22），16:00 批次叠加 0–26 拥堵，4% 长尾，截断 8–90。"""
    base = rng.triangular(10, 46, 22)
    peak = rng.triangular(0, 26, 10) if wave_tod == 960 else 0.0
    tail = rng.randint(30, 56) if rng.random() < 0.04 else 0.0
    return int(max(8, min(90, round(base + peak + tail))))


def deadline_of(arrived_day, arrived_tod, dtype, deferred=False):
    if deferred:
        if dtype == "同城两小时":
            return (arrived_day + 1) * 1440 + 480 + 120
        if dtype == "半日":
            return (arrived_day + 1) * 1440 + 720
        return (arrived_day + 1) * 1440 + 1200
    if dtype == "同城两小时":
        return arrived_day * 1440 + arrived_tod + 120
    if dtype == "半日":
        due_tod = 840 if arrived_tod < 720 else 1200
        return arrived_day * 1440 + due_tod
    return (arrived_day + 1) * 1440 + 1200


def make_item(rng):
    itype = pick_weighted(rng, list(CATALOG), [0.08, 0.14, 0.10, 0.12, 0.08, 0.06, 0.16, 0.08, 0.10, 0.08])
    names, (lo, hi), feat_pool = CATALOG[itype]
    name = rng.choice(names)
    item_name = name if (itype == "文件证件" or rng.random() < 0.35) else ""
    price = rng.randint(lo, hi)
    high_value = rng.random() < DEFAULTS["high_value_rate"]
    if high_value:
        itype = "数码产品"
        item_name = rng.choice(["手机", "笔记本电脑", "相机", "智能手表"])
        price = rng.randrange(5000, 20001, 100)
    if not high_value and rng.random() < 0.04:
        item_price, price_basis = "", rng.choice(["按品类估值-低", "按品类估值-中", "按品类估值-高"])
    elif high_value:
        item_price, price_basis = price, "保价金额"
    else:
        item_price, price_basis = price, "寄件人申报"
    feats = set()
    if high_value:
        feats.update(["贵重物品", "需本人签收"])
    else:
        base = feat_pool[:]
        rng.shuffle(base)
        take = rng.choice([0, 1, 1, 2]) if base[0] != "无特殊特征" else 0
        feats.update(base[:take] if take else base[:1])
    return itype, item_name, item_price, price_basis, (";".join(sorted(feats)) if feats else "无特殊特征"), high_value


def make_history(rng, orders_so_far, zone, day):
    if rng.random() >= 0.03:
        return "[]"
    prev_date = date_str(day - 1)
    cands = [o for o in orders_so_far if o["_zone"] == zone and o["arrival_date"] == prev_date]
    if cands:
        prev_address = rng.choice(cands)["address"]
    else:
        zone_addrs = [p["address"] for p in map_points() if p["zone_id"] == zone]
        prev_address = rng.choice(zone_addrs)
    etype = rng.choice(["无人接", "无法进入", "改址"])
    remark = {"无人接": "首次派送无人接听，转次日重派",
              "无法进入": "首次派送园区/门禁无法进入，转次日重派",
              "改址": "客户改址后重新建单派送"}[etype]
    hh, mm = map(int, rng.choice(["09:35", "11:20", "14:10", "16:45"]).split(":"))
    rec = [dict(attempt=1, time=ts(day - 1, hh * 60 + mm),
                courier_id=f"C{rng.randint(1, 20):02d}", status="异常",
                exception_type=etype, remark=remark, address=prev_address)]
    return json.dumps(rec, ensure_ascii=False)


# 各波次基准占比（再按天加扰动）
WAVE_BASE_SHARES = [w[1] for w in WAVES]


def sample_daily_volume(rng, mode="offpeak"):
    """随机取当日总单量：淡季 3000–6000；旺季峰值 = 淡季 × 2.5–3.5。"""
    base = rng.randint(3000, 6000)
    if mode == "peak":
        return int(round(base * rng.uniform(2.5, 3.5)))
    return base


def perturbed_wave_shares(rng, jitter=0.15):
    """在波次基准占比上逐波加 ±jitter 的均匀扰动，再归一化。"""
    raw = [base * rng.uniform(1 - jitter, 1 + jitter) for base in WAVE_BASE_SHARES]
    total = sum(raw)
    return [r / total for r in raw]


def allocate_counts(total, weights):
    """按权重把 total 精确分配到各波次（最大余数法，每波至少 1 单）。"""
    n = len(weights)
    if total < n:
        return [1 if i < total else 0 for i in range(n)]
    raw = [total * w / sum(weights) for w in weights]
    counts = [max(1, int(math.floor(r))) for r in raw]
    diff = total - sum(counts)
    order = sorted(range(n), key=lambda i: raw[i] - math.floor(raw[i]), reverse=True)
    i = 0
    while diff > 0:
        counts[order[i % n]] += 1
        diff -= 1
        i += 1
    while diff < 0:
        for j in sorted(range(n), key=lambda k: counts[k], reverse=True):
            if counts[j] > 1:
                counts[j] -= 1
                diff += 1
                break
    return counts


def make_day_orders(rng, volume, day, wd, start_seq=1, orders_so_far=None, jitter=0.15):
    """生成某一天的订单列表，当日总数精确等于 volume。返回 (orders, meta)。"""
    points = map_points()
    wave_shares = perturbed_wave_shares(rng, jitter)
    per_wave = allocate_counts(volume, wave_shares)
    prev_orders = orders_so_far if orders_so_far is not None else []
    orders = []
    seq = start_seq - 1
    for wi, (wave_tod, share, note, type_weights, deferred) in enumerate(WAVES):
        batch_id = f"B{wd.replace('-', '')}-W{wi + 1}"
        for _ in range(per_wave[wi]):
            seq += 1
            tod = wave_tod + rng.randint(0, 5)
            arrived_min = day * 1440 + tod
            pt = rng.choice(points)
            zone = pt["zone_id"]
            x, y = int(pt["x"]), int(pt["y"])
            dtype = pick_weighted(rng, DISPATCH_TYPES, list(type_weights))
            dl_min = deadline_of(day, tod, dtype, deferred=deferred)
            sort_min = sample_sort_minutes(rng, wave_tod)
            eligible_min = ((day + 1) * 1440 + DEFAULTS["shift_start"] + sort_min) if deferred \
                else (arrived_min + sort_min)
            itype, iname, iprice, pbasis, ifeatures, high_value = make_item(rng)
            history = make_history(rng, prev_orders or orders, zone, day)
            if zone == "B" and wd == "2026-12-16" and tod >= 780:
                weather = WEATHER_SNOW
            else:
                weather = WEATHER_NORMAL[(tod // 60 + len(zone)) % len(WEATHER_NORMAL)] \
                    if rng.random() < 0.7 else rng.choice(WEATHER_NORMAL)
            cnote = rng.choice(NOTES) if rng.random() < DEFAULTS["note_rate"] else ""
            orders.append(dict(
                dispatch_id=f"SF26{seq:05d}", station_id="HRB-HIT-01", arrived_at=ts(day, tod),
                address=pt["address"], norm_x=x, norm_y=y,
                dispatch_type=dtype, deadline=ts(0, dl_min),
                item_type=itype, item_name=iname, item_price=iprice, price_basis=pbasis,
                item_features=ifeatures, delivery_history=history, weather_forecast=weather,
                batch_id=batch_id, arrival_date=wd,
                cross_day="true" if dl_min // 1440 > day else "false",
                deferred_next_day="true" if deferred else "false",
                eligible_at=ts(0, eligible_min), sort_minutes=sort_min,
                customer_note=cnote, _zone=zone, _high_value=high_value))
    meta = dict(date=wd, volume_total=sum(per_wave),
                wave_counts={f"W{i + 1}": c for i, c in enumerate(per_wave)},
                wave_shares={f"W{i + 1}": round(w, 4) for i, w in enumerate(wave_shares)})
    return orders, meta


def generate_day(volume=None, date="2026-12-15", mode="offpeak", seed=None, jitter=0.15):
    """生成某一天的订单数据（供外部直接调用）。

    volume: 当日总单量，如 5555；None 时按 mode 随机抽取（淡季 3000–6000，旺季淡季×2.5–3.5）。
    date:   "YYYY-MM-DD"，基于 2026-12-15 计算日偏移。
    seed:   随机种子；None 用默认种子。
    返回 (orders, meta)，orders 为订单字典列表，meta 含当日总数与各波次实际数量/占比。
    """
    rng = random.Random(DEFAULTS["seed"] if seed is None else seed)
    if volume is None:
        volume = sample_daily_volume(rng, mode)
    d0 = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=TZ_SH)
    day = (d0 - datetime(2026, 12, 15, tzinfo=TZ_SH)).days
    wd = d0.strftime("%Y-%m-%d")
    return make_day_orders(rng, volume, day, wd, start_seq=1, orders_so_far=None, jitter=jitter)


def make_orders(rng, volume, days):
    all_orders = []
    for d in range(days):
        day_orders, _meta = make_day_orders(rng, volume, d, date_str(d),
                                           start_seq=len(all_orders) + 1,
                                           orders_so_far=all_orders)
        all_orders.extend(day_orders)
    return all_orders


ORDER_FIELDS = ["dispatch_id", "station_id", "arrived_at", "address", "norm_x", "norm_y",
                "dispatch_type", "deadline", "item_type", "item_name", "item_price",
                "price_basis", "item_features", "delivery_history", "weather_forecast",
                "batch_id", "arrival_date", "cross_day", "deferred_next_day", "eligible_at",
                "sort_minutes", "customer_note"]


def generate(out, seed=None, volume=None, mode=None, days=None):
    d = dict(DEFAULTS)
    if seed is not None:
        d["seed"] = seed
    if mode is not None:
        d["mode"] = mode
        if volume is None:
            volume = 3000 if mode == "offpeak" else 9000
    if volume is None:
        volume = d["volume"]
    if days is None:
        days = d["days"]
    rng = random.Random(d["seed"])
    out = Path(out) if out else Path(__file__).resolve().parent
    out.mkdir(parents=True, exist_ok=True)

    orders, wave_info = [], {}
    for day_idx in range(days):
        day_orders, meta = make_day_orders(rng, volume, day_idx, date_str(day_idx),
                                           start_seq=len(orders) + 1, orders_so_far=orders)
        orders.extend(day_orders)
        wave_info[date_str(day_idx)] = meta
    with open(out / "dispatch_orders.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ORDER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(orders)

    n = len(orders)
    assert len({o["dispatch_id"] for o in orders}) == n
    assert all(o["station_id"] == "HRB-HIT-01" for o in orders)
    assert all(o["dispatch_type"] in DISPATCH_TYPES for o in orders)
    assert all(o["deadline"] > o["arrived_at"] for o in orders)
    assert all(8 <= o["sort_minutes"] <= 90 for o in orders)
    for o in orders:
        if o["deferred_next_day"] == "true":
            d0 = (int(o["arrived_at"]) - EPOCH_BASE) // 86400
            expect = EPOCH_BASE + (d0 + 1) * 86400 + DEFAULTS["shift_start"] * 60 + o["sort_minutes"] * 60
        else:
            expect = int(o["arrived_at"]) + o["sort_minutes"] * 60
        assert o["eligible_at"] == expect
        assert o["deadline"] > o["eligible_at"]
    return dict(volume=n, days=days, seed=d["seed"], wave_info=wave_info)


def main():
    ap = argparse.ArgumentParser(description="生成顺丰网点入站模拟订单数据（哈尔滨南岗区，多日分批）")
    ap.add_argument("--out", default=None, help="输出目录（默认脚本所在目录 data/）")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--volume", type=int, default=None, help="每日派单量")
    ap.add_argument("--days", type=int, default=None, help="连续运行天数")
    ap.add_argument("--mode", choices=["offpeak", "peak"], default=None)
    a = ap.parse_args()
    m = generate(a.out, seed=a.seed, volume=a.volume, mode=a.mode, days=a.days)
    out_dir = Path(a.out) if a.out else Path(__file__).resolve().parent
    print(f"已生成 {out_dir / 'dispatch_orders.csv'}（{m['days']} 天，共 {m['volume']} 单，seed={m['seed']}）")
    if m.get("wave_info"):
        for day, info in m["wave_info"].items():
            print(f"  {day}: {info['volume_total']} 单，各波次 {info['wave_counts']}")


if __name__ == "__main__":
    main()
