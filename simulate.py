"""kale test：用编出来的数据走一遍判断和显示，不碰真实记录。

数据写在系统临时文件夹里，跑完就删；不读也不写 data 文件夹，不启动 PresentMon，
游戏开着时也能跑。它只检查“录到之后怎么判、怎么说”，不检查这台电脑能不能录到。
"""
import contextlib
import csv
import datetime as dt
import gzip
import tempfile
from pathlib import Path

import report
import settings

GAME = "simulated"                                   # 只在这次运行里登记，不写进 config.toml
DAY = dt.datetime(2000, 1, 1, 21, 0, 0)              # 故意用一个不会和真实记录混淆的日期
LENGTH = 30 * 60                                     # 这次“游戏”的秒数
FRAME_COLS = ["t", "frame_ms", "gpu_busy", "cpu_busy", "fg"]
FAST_COLS = ["t", "cpu_perf", "ac", "brake", "hw_therm", "sw_therm", "gpu_lim_w"]
SECOND_COLS = ["time", "fg", "fps", "cpu_util", "game_read_mb", "top",
               "ac_fit_oc", "charge_mode", "ec_sample_time", "power_query_ms"]

# 场景：(名字, 第几秒卡, 最长一帧毫秒, 高频数据怎么变, 每秒数据怎么变)
# 高频函数的参数是离卡顿的秒数，返回要覆盖的列。
SCENES = [
    ("HW Power Brake", 120, 310, lambda s: {"brake": 2500 if s > 0 else 0, "cpu_perf": 17 if 0 < s < 1 else 140,
                                           "gpu_lim_w": 15 if 0 < s < 1 else 140}, {}),
    ("电源切换", 240, 200, lambda s: {"ac": int(s <= 0)}, {}),
    ("显卡温度限速", 360, 220, lambda s: {"sw_therm": 800 if s > 0 else 0}, {}),
    ("降速", 600, 180, lambda s: {"cpu_perf": 20 if 0 < s < 1 else 140}, {}),
    ("加载", 840, 260, lambda s: {}, {"game_read_mb": "200"}),
    ("后台", 1080, 150, lambda s: {}, {"cpu_util": "85", "top": "browser.exe:400"}),
    ("原因不明", 1320, 200, lambda s: {}, {}),
]
QUIET = 1560                                         # 这一刻前后 3 分钟没有卡顿


def at(s):
    return DAY + dt.timedelta(seconds=s)


def hms(t):
    return t.strftime("%H:%M:%S.%f")[:-3]


def write_gz(path, cols, rows):
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        w.writerows(rows)


def build(folder):
    """在 folder 里写一次 30 分钟的游戏和七段卡顿，格式和 recorder.py 写的一样。"""
    seconds = {s: {"time": at(s).isoformat(" "), "fg": 1, "fps": 144, "cpu_util": "30",
                   "game_read_mb": "1", "top": "System:10", "ac_fit_oc": 1, "charge_mode": 1,
                   "ec_sample_time": at(s + 0.4).isoformat(" ", "milliseconds"), "power_query_ms": 6.5}
               for s in range(LENGTH)}
    seconds[SCENES[0][1]] |= {"ac_fit_oc": 0, "charge_mode": 2}  # 演示联想读数短暂变化
    for _, sec, ms, fast, second in SCENES:
        for s in range(sec - 1, sec + 2):            # 卡顿那一秒和前后各一秒
            seconds[s] |= second
        frames = [{"t": hms(at(sec + i / 144)), "frame_ms": "7", "gpu_busy": "5", "cpu_busy": "3", "fg": "1"}
                  for i in range(-15 * 144, 15 * 144, 12)]
        frames.append({"t": hms(at(sec)), "frame_ms": str(ms), "gpu_busy": "5", "cpu_busy": "3", "fg": "1"})
        frames.sort(key=lambda r: r["t"])
        tick = [{"t": hms(at(sec + i / 10)), "cpu_perf": 140, "ac": 1, "brake": 0, "hw_therm": 0, "sw_therm": 0,
                 "gpu_lim_w": 140}
                | fast(i / 10) for i in range(-150, 150)]
        name = f"{at(sec):%Y%m%d-%H%M%S}_{GAME}_卡顿"
        write_gz(folder / f"{name}.csv.gz", FRAME_COLS, frames)
        write_gz(folder / f"{name}_高频.csv.gz", FAST_COLS, tick)
    with (folder / f"{DAY:%Y%m%d-%H%M%S}_{GAME}_每秒.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, SECOND_COLS)
        w.writeheader()
        w.writerows(seconds[s] for s in range(LENGTH))


@contextlib.contextmanager
def sandbox():
    """让 report 临时只看一个新建的空文件夹，退出时恢复并删掉它。"""
    old = report.DATA
    added = GAME not in settings.GAMES
    with tempfile.TemporaryDirectory(prefix="kale-test-") as tmp:
        try:
            report.DATA = Path(tmp)
            if added:
                settings.GAMES[GAME] = {"name": "模拟游戏", "exe": ""}
            yield Path(tmp)
        finally:
            report.DATA = old
            if added:
                settings.GAMES.pop(GAME, None)


def run():
    out = ["🥬 模拟测试：下面的数据全是编的，不来自这台电脑，也不会写进 data 文件夹。",
           "它只检查判断和显示，不检查能不能录到；想确认录制，还是要真玩一把。", ""]
    with sandbox() as folder:
        build(folder)
        first = SCENES[0][1]
        out += ["── 模拟日报（kale report --all）", report.report(DAY.date(), everything=True), "",
                f"── 问其中一次（kale why {at(first):%H:%M}）", report.why(at(first).time(), DAY.date()), "",
                f"── 问一个没卡的时间（kale why {at(QUIET):%H:%M}）", report.why(at(QUIET).time(), DAY.date()), ""]
    out.append("模拟结束，临时文件已删除。")
    return "\n".join(out)
