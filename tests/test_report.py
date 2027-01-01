"""用合成数据检查归因规则。运行：python -m unittest discover tests"""
import csv
import datetime as dt
import gzip
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import report

T0 = dt.datetime(2026, 1, 2, 21, 0, 0)
at = lambda s: T0 + dt.timedelta(seconds=s)
hms = lambda s: at(s).strftime("%H:%M:%S.%f")[:-3]


def make(spikes=((0, 200),), brake=None, therm=None, perf=None, second=None, base=T0):
    """spikes 是 (秒, 毫秒)；brake、therm、perf 是 秒 -> 值 的函数。"""
    frames = [{"t": hms(s), "frame_ms": str(ms), "gpu_busy": "5", "fg": "1"} for s, ms in spikes]
    frames += [{"t": hms(s), "frame_ms": "7", "gpu_busy": "5", "fg": "1"} for s in range(-15, 15)]
    fast = [{"t": hms(s / 10), "cpu_perf": str(perf(s / 10) if perf else 140), "ac": "1",
             "brake": str(brake(s / 10) if brake else 0), "sw_therm": str(therm(s / 10) if therm else 0),
             "hw_therm": "0"} for s in range(-150, 150)]
    seconds = {at(s): {"fg": "1", "game_read_mb": "1", "cpu_util": "30", "top": "System:10"} | (second or {})
               for s in range(-15, 15)}
    return report.analyze(frames, fast, seconds, base)


class Causes(unittest.TestCase):
    def test_unknown(self):
        self.assertEqual(make()["cause"], report.UNKNOWN)

    def test_power_brake_wins_over_everything(self):
        e = make(brake=lambda s: 2500 if s > 0 else 0, therm=lambda s: 2500 if s > 0 else 0,
                 perf=lambda s: 17 if 0 < s < 1 else 140,
                 second={"game_read_mb": "200", "cpu_util": "90", "top": "browser.exe:500"})
        self.assertEqual(e["cause"], report.POWER)
        self.assertIn("2.5 秒", e["notes"][0])
        self.assertIn("17%", e["notes"][0])
        self.assertIn("信号来源未知", e["notes"][0])
        self.assertIn("温度限速", e["notes"][1])
        self.assertEqual(len(e["notes"]), 4)

    def test_ac_and_brake_are_distinct(self):
        rows = [{"t": hms(0), "ac": "1", "brake": "0"}, {"t": hms(1), "ac": "0", "brake": "0"}]
        e = report.analyze([], rows, {}, T0)
        self.assertEqual(e["cause"], report.AC)
        self.assertNotIn("HW Power Brake", str(e["notes"]))
        rows[1]["brake"] = "2500"
        e = report.analyze([], rows, {}, T0)
        self.assertEqual(e["cause"], "HW Power Brake")
        self.assertIn("交流电", e["notes"][0])
        self.assertNotIn("CPU", e["notes"][0])

    def test_missing_router_is_unknown(self):
        self.assertIn("缺少路由器数据", make(second={"ping_net": "-1"})["notes"][0])

    def test_brake_far_from_stutter_is_ignored(self):
        self.assertEqual(make(brake=lambda s: 2500 if s > 10 else 0)["cause"], report.UNKNOWN)

    def test_two_hitches_in_one_event(self):
        e = make(spikes=((-10, 3000), (5, 300)), brake=lambda s: 2500 if s > 5 else 0)
        self.assertEqual((e["cause"], e["longest"]), (report.POWER, 300))
        self.assertTrue(any("3000 毫秒" in n for n in e["notes"]))

    def test_short_brake(self):
        e = make(brake=lambda s: 15 if s > 0 else 0)
        self.assertIn("15 毫秒", e["notes"][0])

    def test_heat(self):
        self.assertEqual(make(therm=lambda s: 800 if s > 0 else 0)["cause"], report.HEAT)

    def test_slowdown_without_signal(self):
        self.assertEqual(make(perf=lambda s: 20 if 0 < s < 1 else 140)["cause"], report.SLOWDOWN)

    def test_loading_threshold_depends_on_length(self):
        disk = {"game_read_mb": "80"}
        self.assertEqual(make(spikes=((0, 1500),), second=disk)["cause"], report.LOADING)
        self.assertEqual(make(spikes=((0, 200),), second=disk)["cause"], report.UNKNOWN)

    def test_background_needs_busy_cpu(self):
        top = {"top": "browser.exe:300 browser.exe:150"}
        self.assertEqual(make(second=top | {"cpu_util": "80"})["cause"], report.BACKGROUND)
        self.assertEqual(make(second=top | {"cpu_util": "40"})["cause"], report.UNKNOWN)

    def test_network_is_only_a_note(self):
        e = make(second={"ping_net": "-1", "ping_router": "2"})
        self.assertEqual(e["cause"], report.UNKNOWN)
        self.assertIn("到路由器正常", e["notes"][0])

    def test_missing_values(self):
        self.assertEqual(report.analyze([], [], {}, T0)["cause"], report.UNKNOWN)

    def test_clock_across_midnight(self):
        anchor = dt.datetime(2026, 1, 3, 0, 0, 5)
        self.assertEqual(report.clock("23:59:55.000", anchor).day, 2)
        self.assertEqual(report.clock("00:00:01.000", dt.datetime(2026, 1, 2, 23, 59, 58)).day, 3)


class LenovoPower(unittest.TestCase):
    """联想电源状态只作旁证：要分清没采到、没变化和有变化。"""

    def event(self, value, brake=True, delay=0, lenovo=True):
        """value：秒 -> (ac_fit_oc, charge_mode)，None 表示这一秒没采到。delay：晚几秒才写出。"""
        seconds = {at(s): {"fg": "1"} | ({"mode": "3"} if lenovo else {}) for s in range(-15, 15)}
        for s in range(-15, 15 - delay):
            v = value(s)
            if v:
                seconds[at(s + delay)] |= {"ac_fit_oc": v[0], "charge_mode": v[1], "power_query_ms": "6.5",
                                           "ec_sample_time": at(s + 0.4).isoformat(" ", "milliseconds")}
        frames = [{"t": hms(0), "frame_ms": "200", "gpu_busy": "5", "fg": "1"}]
        fast = [{"t": hms(s / 10), "cpu_perf": "140", "ac": "1", "brake": "2500" if brake and s > 0 else "0",
                 "gpu_lim_w": "15" if brake and 0 < s < 10 else "140"} for s in range(-150, 150)]
        return report.analyze(frames, fast, seconds, T0)

    def note(self, *args, **kw):
        return next((n for n in self.event(*args, **kw)["notes"] if n.startswith("联想电源状态")), None)

    def test_change(self):
        for delay in (0, 1, 4):                      # 晚写出也按实际查询时刻算
            n = self.note(lambda s: ("0", "2") if s == 0 else ("1", "1"), delay=delay)
            self.assertIn("IsACFitForOC 有变化 1 → 0 → 1（首次变化在 20:59:59.400 到 21:00:00.400 之间）", n)
            self.assertIn("GetPowerChargeMode 有变化 1 → 2 → 1", n)
            self.assertIn("Windows 显示插电", n)
            self.assertIn("计数从 21:00:00.100 起增加", n)
            self.assertIn("不能据此认定故障", n)

    def test_only_one_changes(self):
        n = self.note(lambda s: ("1", "2" if s == 0 else "1"))
        self.assertIn("IsACFitForOC 采到 6 次，都是 1", n)
        self.assertIn("GetPowerChargeMode 有变化", n)

    def test_stable_even_when_zero(self):
        n = self.note(lambda s: ("0", "1"))
        self.assertIn("IsACFitForOC 采到 6 次，都是 0", n)
        self.assertIn("更短的变化可能漏掉", n)
        self.assertNotIn("有变化", n)

    def test_missing_and_failed(self):
        self.assertIn("附近没有采到", self.note(lambda s: None))
        self.assertIn("附近没有采到", self.note(lambda s: ("0", "2") if s < -8 else None))
        self.assertIn("没读到数值", self.note(lambda s: ("", "")))
        self.assertIn("IsACFitForOC 没读到", self.note(lambda s: ("", "1")))
        self.assertIn("最长隔了 3.0 秒", self.note(lambda s: None if s in (0, 1) else ("1", "1")))

    def test_several_samples_in_one_row(self):
        row = {"fg": "1", "ac_fit_oc": "1;0;", "charge_mode": "1;2;1", "power_query_ms": "6;7;8",
               "ec_sample_time": ";".join(at(s).isoformat(" ", "milliseconds") for s in (-1, 0, 1))}
        text, changed = report.lenovo_power({at(2): row}, [(T0, T0)], lambda t: True, [], [])
        self.assertTrue(changed)
        self.assertIn("IsACFitForOC 有变化 1 → 0（", text)
        self.assertIn("GetPowerChargeMode 有变化 1 → 2 → 1", text)
        self.assertIn("查询最长 8 毫秒", text)

    def test_two_hitches_are_not_a_sampling_gap(self):
        seconds = {at(s): {"ac_fit_oc": "1", "charge_mode": "1", "power_query_ms": "6",
                           "ec_sample_time": at(s).isoformat(" ")} for s in range(-15, 15)}
        frames = [{"t": hms(s), "frame_ms": "200", "fg": "1"} for s in (-6, 6)]
        fast = [{"t": hms(s / 10), "ac": "1", "brake": "9" if s > 60 else "0"} for s in range(-150, 150)]
        text = str(report.analyze(frames, fast, seconds, T0)["notes"])
        self.assertIn("IsACFitForOC 采到", text)
        self.assertNotIn("最长隔了", text)

    def test_other_computers_see_nothing(self):
        self.assertIsNone(self.note(lambda s: None, lenovo=False))

    def test_cause_is_not_affected(self):
        change = lambda s: ("0", "2") if s == 0 else ("1", "1")
        self.assertEqual(self.event(change)["cause"], report.POWER)
        self.assertEqual(self.event(change, brake=False)["cause"], report.UNKNOWN)
        self.assertIn("有变化", self.note(change, brake=False))
        self.assertIsNone(self.note(lambda s: ("1", "1"), brake=False))

    def test_power_limit(self):
        self.assertIn("显卡功率上限最高 140 W、最低 15 W", self.event(lambda s: None)["notes"][0])


class Commands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.old, report.DATA = report.DATA, Path(tmp.name)
        self.addCleanup(lambda: setattr(report, "DATA", self.old))

    def record(self, fps=100, start=0, length=600, framed=None):
        """framed：只有开头这么多秒有帧，其余秒 fps 为 0。"""
        name = f"{at(start):%Y%m%d-%H%M%S}_cs2_每秒.csv"
        with (report.DATA / name).open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "fg", "fps"])
            w.writerows([at(s).isoformat(" "), 1, fps if framed is None or s - start < framed else 0]
                        for s in range(start, start + length))
            f.write("2026-01-0")                     # 断电留下的半行

    def event(self):
        with gzip.open(report.DATA / "20260102-210500_cs2_卡顿.csv.gz", "wt", encoding="utf-8") as f:
            f.write("t,frame_ms,fg\n21:05:00.000,200,1\n")

    def test_no_data(self):
        self.assertIn("还没有录到数据", report.report())
        self.assertIn("还没有录到数据", report.why())

    def test_smooth(self):
        self.record()
        self.assertIn("今天很丝滑", report.report())
        self.assertIn("可能真是输了", report.why())

    def test_no_frames_is_not_called_smooth_silently(self):
        self.record(fps=0)
        text = report.report()
        self.assertIn("没有录到逐帧数据", text)
        self.assertIn("不能说今天没卡", text)
        self.assertNotIn("丝滑", text)
        for text in (report.why(), report.why(dt.time(21, 1))):
            self.assertIn("没法判", text)
            self.assertNotIn("输了", text)

    def test_some_recordings_without_frames(self):
        self.record()
        self.record(fps=0, start=3600)
        text = report.report()
        self.assertIn("有 10 分钟没有逐帧数据", text)
        self.assertIn("录到逐帧数据的 10 分钟里没发现卡顿，其余时间无法判断", text)
        self.assertNotIn("丝滑", text)

    def test_long_session_with_one_minute_of_frames(self):
        self.record(length=2 * 3600 + 60, framed=60)
        text = report.report()
        self.assertIn("玩了 2 小时 1 分钟", text)
        self.assertIn("有 2 小时没有逐帧数据", text)
        self.assertIn("录到逐帧数据的 1 分钟里没发现卡顿，其余时间无法判断", text)
        self.assertNotIn("丝滑", text)

    def background_only_frames(self, fg_seconds):
        """前台 fg_seconds 秒一帧都没有，之后 600 秒在后台、有帧。"""
        with (report.DATA / "20260102-210000_cs2_每秒.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "fg", "fps"])
            w.writerows([at(s).isoformat(" "), 1, 0] for s in range(fg_seconds))
            w.writerows([at(s).isoformat(" "), 0, 100] for s in range(fg_seconds, fg_seconds + 600))

    def test_foreground_without_frames_is_unknown(self):
        for fg_seconds in (30, 300):                 # 低于和超过 60 秒的门槛
            with self.subTest(fg_seconds=fg_seconds):
                for p in report.DATA.iterdir():
                    p.unlink()
                self.background_only_frames(fg_seconds)
                text = report.report()
                self.assertIn("游戏在前台时没有录到逐帧数据", text)
                self.assertIn("不能说今天没卡", text)
                self.assertNotIn("丝滑", text)
                self.assertNotIn("0 分钟里", text)

    def test_a_few_blind_seconds_still_smooth(self):
        self.record(framed=600 - 30)
        self.assertIn("今天很丝滑", report.report())

    def test_brake_without_frames(self):
        self.record(fps=0)
        base = report.DATA / "20260102-210500_cs2_卡顿"
        with gzip.open(str(base) + ".csv.gz", "wt", encoding="utf-8") as f:
            f.write("t,frame_ms,fg\n")
        with gzip.open(str(base) + "_高频.csv.gz", "wt", encoding="utf-8") as f:
            f.write("t,brake\n21:05:00.000,0\n21:05:00.100,100\n")
        text = report.why()
        self.assertIn("HW Power Brake", text)
        self.assertIn("无法确认", text)
        self.assertNotIn("真卡了", text)
        self.assertNotIn("最长一帧 0 毫秒", report.report())

    def test_event(self):
        self.record()
        self.event()
        self.assertIn("共 1 段卡顿", report.report())
        self.assertIn("确实卡了", report.why())
        self.assertIn("CS2", report.why(dt.time(21, 6)))
        self.assertIn("可能真是输了", report.why(dt.time(21, 1)))
        self.assertIn("没有在录制", report.why(dt.time(12, 0)))
        self.assertIn("没有录制", report.report(dt.date(2026, 1, 1)))


if __name__ == "__main__":
    unittest.main()
