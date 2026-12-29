"""读取已录的数据，给每段卡顿找疑似原因。

标准来自少量实际录制的数据，换一台电脑可能要调整。它们只说明两件事同时发生，
不等于因果，所以除了显卡驱动直接上报的计数，其余都标「疑似」。
"""
import csv
import datetime as dt
import gzip
import re
from collections import Counter

from settings import CONFIG, DATA, game_name

NEAR = 3                    # 信号离卡顿帧几秒以内才算有关
SPIKE_MS, SLOW_MS = CONFIG["stutter"]["spike_ms"], CONFIG["stutter"]["slow_ms"]
PERF_LOW, PERF_FLOOR = 60, 30  # 和 recorder.py 的降速触发条件一致
LONG_MS = 1000
BLIND_S = 60                # 前台没有帧数据累计达到这么多秒，就不说「很丝滑」
READ_LONG, READ_SHORT = 60, 100  # 每秒读盘 MB：长卡 / 短卡。不卡时超过它们的时间约占 2% / 0.4%
BUSY_CORES, BUSY_CPU = 300, 60   # 其他程序合计占满 3 个核心，且整体 CPU 达到 60%

POWER, HEAT, SLOWDOWN = "供电", "过热", "降速，触发原因不明"
LOADING, BACKGROUND, UNKNOWN = "疑似加载", "疑似后台占用", "原因不明"
CAUSES = [POWER, HEAT, SLOWDOWN, LOADING, BACKGROUND, UNKNOWN]

EVENT_RE = re.compile(r"(\d{8}-\d{6})(?:_([a-z0-9-]+))?_卡顿(_启动1分钟内)?\.csv\.gz")
SECOND_RE = re.compile(r"(\d{8}-\d{6})(?:_([a-z0-9-]+))?_每秒\.csv")


def num(row, key):
    try:
        return float(row.get(key) or "")
    except ValueError:
        return None


def nums(rows, key):
    return [v for v in (num(r, key) for r in rows) if v is not None]


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def stamp(text):
    return dt.datetime.strptime(text, "%Y%m%d-%H%M%S")


def clock(text, anchor):
    """片段里只有时分秒，按文件名的日期补全，跨午夜时修正。"""
    t = dt.datetime.combine(anchor.date(), dt.time.fromisoformat(text))
    if t - anchor > dt.timedelta(hours=12):
        t -= dt.timedelta(days=1)
    elif anchor - t > dt.timedelta(hours=12):
        t += dt.timedelta(days=1)
    return t


class Recording:
    """一次游戏的每秒汇总。"""

    def __init__(self, path):
        m = SECOND_RE.fullmatch(path.name)
        self.start, self.game = stamp(m[1]), m[2] or ""
        with path.open(encoding="utf-8", newline="") as f:
            rows = [r for r in csv.DictReader(f) if r.get("time")]
        self.rows = {}
        for r in rows:
            try:
                self.rows[dt.datetime.fromisoformat(r["time"])] = r
            except ValueError:                       # 录制中途断电可能留下半行
                continue
        self.end = max(self.rows, default=self.start)

    @property
    def played(self):
        return sum(r.get("fg") == "1" for r in self.rows.values())

    @property
    def blind(self):
        """在前台、却没收到帧的秒数。"""
        return sum(r.get("fg") == "1" and not num(r, "fps") for r in self.rows.values())

    @property
    def has_frames(self):
        return any(num(r, "fps") for r in self.rows.values())


def span(s):
    """秒数写成“2 小时 5 分钟”；不满 1 分钟但不为 0 时算 1 分钟。"""
    h, m = divmod(max(int(s) // 60, 1) if s else 0, 60)
    return f"{h} 小时" + (f" {m} 分钟" if m else "") if h else f"{m} 分钟"


def recordings(game=None):
    paths = sorted(p for p in DATA.glob("*_每秒.csv") if SECOND_RE.fullmatch(p.name))
    return [p for p in paths if not game or SECOND_RE.fullmatch(p.name)[2] == game]


def event_paths(game=None):
    paths = sorted(p for p in DATA.glob("*_卡顿*.csv.gz") if EVENT_RE.fullmatch(p.name))
    return [p for p in paths if not game or EVENT_RE.fullmatch(p.name)[2] == game]


def path_time(path):
    return stamp(path.name[:15])


def risen(rows, key, near):
    """累计计数在卡顿附近增加了多少毫秒，以及增加的时刻。"""
    total, prev, times = 0.0, None, []
    for t, r in rows:
        v = num(r, key)
        if v is None:
            continue
        if prev is not None and v > prev and near(t):
            total += v - prev
            times.append(t)
        prev = v
    return total, times


def analyze(frames, fast, seconds, anchor):
    """返回 {cause, longest, count, at, notes, foreground}。frames 和 fast 是片段的原始行。"""
    frames = [(clock(r["t"], anchor), num(r, "frame_ms") or 0, r) for r in frames]
    fast = [(clock(r["t"], anchor), r) for r in fast]
    bad = [f for f in frames if f[1] >= SPIKE_MS] or [f for f in frames if f[1] >= SLOW_MS]
    # 每个慢帧占的时间段；没有慢帧（持续低帧或只有整机降速）就看触发点
    spans = [(t - dt.timedelta(milliseconds=ms), t) for t, ms, _ in bad] or [(anchor, anchor)]
    margin = dt.timedelta(seconds=NEAR)
    near = lambda t: any(a - margin <= t <= b + margin for a, b in spans)
    second = dt.timedelta(seconds=1)
    # 每秒一行的数据，取慢帧所在的那几秒和前后各一秒
    rows = [r for t, r in seconds.items() if any(a - 2 * second <= t <= b + second for a, b in spans)]
    close = [r for t, r in fast if near(t)]

    at, longest, worst = max(frames, key=lambda f: f[1], default=(anchor, 0, {}))
    found = []

    ac = set(nums(close, "ac"))
    brake, brake_at = risen(fast, "brake", near)
    perf = nums(close, "cpu_perf")
    low = min(perf, default=100)
    slowed = low < PERF_FLOOR or any(a < PERF_LOW and b < PERF_LOW for a, b in zip(perf, perf[1:]))
    if brake or ac == {0, 1}:
        why = []
        if brake:
            why.append(f"显卡收到主板的供电制动，累计 {brake / 1000:.1f} 秒")
        if ac == {0, 1}:
            why.append("电源在插电和电池之间切换过")
        if slowed:
            why.append(f"CPU 同时降到基础频率的 {low:.0f}%")
        found.append((POWER, "；".join(why)))
    # 供电制动时驱动也会累加温度计数，所以有制动就不再算过热
    heat = max(risen(fast, k, near)[0] for k in ("hw_therm", "sw_therm"))
    if heat and not brake:
        found.append((HEAT, f"显卡因温度限速，累计 {heat / 1000:.1f} 秒"))
    if slowed and not found:
        found.append((SLOWDOWN, f"CPU 降到基础频率的 {low:.0f}%，但没有供电或过热信号"))

    read = max(nums(rows, "game_read_mb"), default=0)
    if read >= (READ_LONG if longest >= LONG_MS else READ_SHORT):
        found.append((LOADING, f"游戏同时在大量读盘，每秒最多 {read:.0f} MB"))

    busiest, names = 0, ""
    for r in rows:
        top = [x.rsplit(":", 1) for x in (r.get("top") or "").split() if ":" in x]
        total = sum(float(c) for _, c in top)
        if total > busiest:
            busiest, names = total, "、".join(dict.fromkeys(n for n, _ in top))
    cpu = max(nums(rows, "cpu_util"), default=0)
    if busiest >= BUSY_CORES and cpu >= BUSY_CPU:
        found.append((BACKGROUND, f"其他程序占了约 {busiest / 100:.0f} 个核心（{names}），整体 CPU {cpu:.0f}%"))

    notes = [text for _, text in found]
    if brake_at:
        # 一段里可能混着两次停顿，时长只算制动附近的
        touches = lambda f, m: any(f[0] - dt.timedelta(milliseconds=f[1]) - m <= t <= f[0] + m for t in brake_at)
        hit = [f for f in bad if touches(f, second)] or [f for f in bad if touches(f, margin)]
        if hit and max(f[1] for f in hit) < longest:
            notes.append(f"同一段里 {at:%H:%M:%S} 还有一次 {longest:.0f} 毫秒的停顿，不在制动的时刻，可能是另一回事")
            at, longest, worst = max(hit, key=lambda f: f[1])
    pings = nums(rows, "ping_net")
    if pings and (min(pings) < 0 or max(pings) >= 100):
        router = nums(rows, "ping_router")
        where = "到路由器也不稳" if router and (min(router) < 0 or max(router) >= 100) else "到路由器正常"
        notes.append(f"网络当时也不稳（{where}），但网络一般不会拉长帧时间")
    if not found and bad:
        busy = num(worst, "gpu_busy")
        if busy is not None and longest:
            side = "显卡一直在忙" if busy >= longest * 0.7 else "时间花在 CPU 一侧，也就是游戏还没交出画面"
            notes.append(f"最长的那一帧里，{side}")
    return {"cause": found[0][0] if found else UNKNOWN, "longest": longest, "count": len(bad), "at": at,
            "notes": notes, "foreground": not bad or any(r.get("fg") == "1" for _, _, r in bad)}


def load_event(path, seconds):
    m = EVENT_RE.fullmatch(path.name)
    anchor = stamp(m[1])
    fast = path.with_name(path.name.replace(".csv.gz", "_高频.csv.gz"))
    e = analyze(read_gz(path), read_gz(fast) if fast.exists() else [], seconds, anchor)
    return e | {"path": path, "game": m[2] or "", "time": anchor, "warm": bool(m[3]), "fast": fast.exists()}


def describe(e, indent="  "):
    tags = [t for t, on in (("开始录制 1 分钟内", e["warm"]), ("当时在后台", not e["foreground"]),
                            ("旧数据，没有供电记录", not e["fast"])) if on]
    line = f"{e['at']:%H:%M:%S}  最长 {e['longest']:.0f} 毫秒  {e['cause']}" + (f"（{'，'.join(tags)}）" if tags else "")
    return "\n".join([line] + [f"{indent}- {n}" for n in e["notes"]])


def report(day=None, game=None, everything=False):
    """某一天的总结；不指定就取最近一次录制的那天。"""
    paths = recordings(game)
    if not paths:
        return "还没有录到数据。先运行 kale start，再开游戏。"
    day = day or path_time(paths[-1]).date()
    recs = [Recording(p) for p in paths if path_time(p).date() == day]
    if not recs:
        return f"{day} 没有录制。"
    seconds = {}
    for r in recs:
        seconds |= r.rows
    first, last = min(r.start for r in recs), max(r.end for r in recs)
    margin = dt.timedelta(minutes=2)
    events = [load_event(p, seconds) for p in event_paths(game) if first - margin <= path_time(p) <= last + margin]

    played = sum(r.played for r in recs)
    games = "、".join(dict.fromkeys(game_name(r.game) for r in recs))
    out = [f"🥬 卡了监测 · {day}", f"{games}，在前台玩了 {span(played)}", ""]
    anywhere = any(r.has_frames for r in recs)
    blind = sum(r.blind for r in recs) if anywhere else played
    none = played - blind <= 0                        # 前台一帧都没有，后台有帧也不算
    partial = not none and blind >= BLIND_S
    if not anywhere:
        out += ["注意：这天没有录到逐帧数据，只能发现整机降速。原因见 kale.log。", ""]
    elif none and played:
        out += ["注意：游戏在前台时没有录到逐帧数据，只能发现整机降速。原因见 kale.log。", ""]
    elif partial:
        out += [f"注意：在前台的时间里，有 {span(blind)}没有逐帧数据，那段时间的卡顿可能漏掉了。原因见 kale.log。", ""]
    if not events:
        if not played:
            last = "游戏一直在后台，没有判断卡顿。"
        elif none:
            last = "没录到卡顿，但没有逐帧数据，不能说今天没卡。"
        elif partial:
            last = f"录到逐帧数据的 {span(played - blind)}里没发现卡顿，其余时间无法判断。"
        else:
            last = "今天很丝滑，未检测到卡顿。"
        return "\n".join(out + [last])

    out.append(f"共 {len(events)} 段卡顿：")
    count = Counter(e["cause"] for e in events)
    for cause in CAUSES:
        if count[cause]:
            top = max(e["longest"] for e in events if e["cause"] == cause)
            out.append(f"  {cause}：{count[cause]} 段，最长一帧 {top:.0f} 毫秒")
    if count[UNKNOWN]:
        out.append("  原因不明的：证据不足，暂不甩锅。")

    hard = [e for e in events if e["cause"] in (POWER, HEAT, SLOWDOWN)]
    rest = sorted((e for e in events if e not in hard), key=lambda e: -e["longest"])
    shown = events if everything else sorted(hard + rest[:max(0, 10 - len(hard))], key=lambda e: e["time"])
    out += ["", "明细：" if len(shown) == len(events) else f"最值得看的 {len(shown)} 段（加 --all 看全部）："]
    for e in shown:
        out += ["", describe(e)]
    return "\n".join(out)


def why(at=None, day=None, game=None):
    """解释最近一段卡顿，或离指定时间最近的一段。"""
    paths = recordings(game)
    if not paths:
        return "还没有录到数据。先运行 kale start，再开游戏。"
    if at:
        rec = target = None
        for p in reversed(paths):                    # 从最近的录制往前找，录制可能跨午夜
            start = path_time(p)
            days = [day] if day else [start.date() + dt.timedelta(days=1), start.date()]
            if all(abs(dt.datetime.combine(d, at) - start) > dt.timedelta(days=1) for d in days):
                continue
            r = Recording(p)
            slack = dt.timedelta(minutes=1)
            target = next((t for t in (dt.datetime.combine(d, at) for d in days)
                           if r.start - slack <= t <= r.end + slack), None)
            if target:
                rec = r
                break
        if not rec:
            return f"{f'{day} ' if day else ''}{at:%H:%M} 没有在录制。"
        close = [p for p in event_paths(game) if abs(path_time(p) - target) <= dt.timedelta(minutes=3)]
        if not close:
            return no_event(rec, f"{target:%Y-%m-%d %H:%M} 前后 3 分钟没有录到卡顿。")
        path = min(close, key=lambda p: abs(path_time(p) - target))
    else:
        days = [p for p in paths if path_time(p).date() == day] if day else paths
        if not days:
            return f"{day} 没有录制。"
        rec = Recording(days[-1])
        inside = [p for p in event_paths(game) if path_time(p) >= rec.start - dt.timedelta(minutes=1)
                  and path_time(p) <= rec.end + dt.timedelta(minutes=1)]
        if not inside:
            return no_event(rec, f"最近一次录制：{rec.start:%m-%d %H:%M} 到 {rec.end:%H:%M}。")
        path = inside[-1]
    e = load_event(path, rec.rows)
    opening = "确实卡了，但证据不足，暂不甩锅。" if e["cause"] == UNKNOWN else "真卡了，没骗你。"
    return f"{opening}\n\n{game_name(e['game'])}  {e['time']:%Y-%m-%d}\n{describe(e)}"


def no_event(rec, detail):
    """没有逐帧数据时不能说没卡。"""
    if not rec.has_frames:
        return f"这次没录到逐帧数据，没法判。原因见 kale.log。\n{detail}"
    return f"没查到卡顿，兄弟，这把可能真是输了🤓\n{detail}"
