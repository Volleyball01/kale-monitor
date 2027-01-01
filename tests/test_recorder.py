"""联想小助手的录制兼容性。不启动监测，不碰真实记录。运行：python -m unittest discover tests"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import recorder

CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
OLD = "92,45,3700,3800,3,16438,18.2"


def new(fit="1", charge="1", sec=0, temp=92):
    return f"{temp},45,3700,3800,3,16438,18.2,{fit},{charge},2026-01-02 21:00:{sec:02d}.400,6.5"


class Reading(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old, recorder.EC_FILE = recorder.EC_FILE, Path(tmp.name) / "ec.tmp"
        self.addCleanup(lambda: setattr(recorder, "EC_FILE", old))
        self.s = recorder.Session(1, "cs2", None, None)
        self.s.ec_file = None
        self.out = recorder.EC_FILE.open("w", encoding="ascii", newline="")
        self.addCleanup(lambda: self.s.ec_file and self.s.ec_file.close())
        self.addCleanup(self.out.close)

    def write(self, text):
        self.out.write(text)
        self.out.flush()

    def test_old_helper_still_works(self):
        self.write(OLD + "\r\n")
        row = self.s.ec_stats()
        self.assertEqual((row["cpu_temp"], row["ec_ms"]), ("92", "18.2"))
        self.assertNotIn("ac_fit_oc", row)

    def test_zero_is_a_value_and_nothing_is_reused(self):
        self.write(new("0", "2") + "\r\n")
        row = self.s.ec_stats()
        self.assertEqual((row["ac_fit_oc"], row["charge_mode"], row["power_query_ms"]), ("0", "2", "6.5"))
        self.assertEqual(recorder.fmt(row["ac_fit_oc"]), "0")
        self.assertEqual(self.s.ec_stats(), {})      # 没有新读数就留空，不沿用旧值

    def test_two_samples_in_one_second_are_both_kept(self):
        self.write(new("0", "2", 1, 80) + "\r\n" + new("1", "1", 2, 90) + "\r\n")
        row = self.s.ec_stats()
        self.assertEqual((row["ac_fit_oc"], row["charge_mode"], row["cpu_temp"]), ("0;1", "2;1", "90"))
        self.assertEqual(row["ec_sample_time"], "2026-01-02 21:00:01.400;2026-01-02 21:00:02.400")
        self.assertEqual(self.s.ec_stats(), {})

    def test_last_readings_are_saved(self):
        self.write(new("1", "1", 1, 80) + "\r\n")
        row = self.s.ec_stats()
        self.write(new("0", "2", 2, 90) + "\r\n")
        self.s.last_ec(row)
        self.assertEqual((row["ac_fit_oc"], row["cpu_temp"]), ("1;0", "80"))
        self.s.last_ec(row)                          # 没有新读数就不动
        self.assertEqual(row["ac_fit_oc"], "1;0")
        empty = {}
        self.write(new("0", "2", 3) + "\r\n")
        self.s.last_ec(empty)
        self.assertEqual(empty["charge_mode"], "2")

    def test_half_written_line(self):
        line = new("0", "2")
        cut = len(OLD) - 1                           # 断在这里正好也是 7 列
        self.write(line[:cut])
        self.assertEqual(self.s.ec_stats(), {})
        self.write(line[cut:] + "\r\n")
        self.assertEqual(self.s.ec_stats()["charge_mode"], "2")

    def test_failures_do_not_hide_other_readings(self):
        self.write(OLD + ",,,,\r\n" + "bad,line\r\n")
        row = self.s.ec_stats()
        self.assertEqual(row["cpu_temp"], "92")
        self.assertNotIn("ec_sample_time", row)
        self.write(new("", "1") + "\r\n")
        row = self.s.ec_stats()
        self.assertEqual((row["ac_fit_oc"], row["charge_mode"]), ("", "1"))

    def test_columns_line_up(self):
        self.assertEqual(recorder.SUMMARY[-4:], recorder.POWER_COLS)
        self.assertEqual(recorder.SUMMARY[-5], "top")
        self.assertEqual(len(recorder.SUMMARY), len(set(recorder.SUMMARY)))


HARNESS = """
using System; using System.Diagnostics; using System.Threading;
static class Harness {
    static void Main() {
        var ok = new PowerSampler(() => m => m == "IsACFitForOC" ? "0" : "2");
        Console.WriteLine("ok|" + ok.Sample(5000));
        var half = new PowerSampler(() => m => { if (m == "IsACFitForOC") throw new Exception(); return "1"; });
        Console.WriteLine("half|" + half.Sample(5000));
        Console.WriteLine("none|" + new PowerSampler(() => null).Sample(5000));
        Console.WriteLine("denied|" + new PowerSampler(() => { throw new Exception(); }).Sample(5000));
        int calls = 0; var gate = new ManualResetEvent(false);
        var slow = new PowerSampler(() => m => { Interlocked.Increment(ref calls); gate.WaitOne(); return "7"; });
        Console.WriteLine("slow1|" + slow.Sample(200));
        var w = Stopwatch.StartNew();
        Console.WriteLine("slow2|" + slow.Sample(5000));
        Console.WriteLine("calls|" + calls);
        Console.WriteLine("waited|" + w.ElapsedMilliseconds);
        gate.Set();
        Thread.Sleep(500);
        Console.WriteLine("late|" + slow.Sample(5000));
        Console.WriteLine("next|" + slow.Sample(5000));
    }
}
"""


@unittest.skipUnless(CSC.exists(), "没有 csc，跳过小助手编译")
class Helper(unittest.TestCase):
    """编译到临时文件夹，用假的读取函数检查，不需要联想电脑和管理员权限。"""

    def test_build_and_slow_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, exe = Path(tmp) / "harness.cs", Path(tmp) / "harness.exe"
            src.write_text(HARNESS, encoding="utf-8")
            r = subprocess.run([CSC, "/nologo", "/platform:x64", "/r:System.Management.dll", "/main:Harness",
                                f"/out:{exe}", src, ROOT / "lenovo_helper.cs"], capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout)
            text = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=True).stdout
        got = dict(x.split("|", 1) for x in text.splitlines())
        self.assertRegex(got["ok"], r"^0,2,\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3},\d+\.\d$")
        self.assertTrue(got["half"].startswith(",1,2"))
        for name in ("none", "denied", "slow1", "slow2"):
            self.assertEqual(got[name], ",,,", name)
        self.assertEqual(got["calls"], "1")          # 上次没查完，不再发起新的
        self.assertLess(int(got["waited"]), 2000)   # 上次没查完时不再等满 5 秒
        late, after = got["late"].split(","), got["next"].split(",")
        self.assertGreaterEqual(float(late[3]), 50)
        self.assertLess(late[2], after[2])           # 晚到的结果保留原来的查询时刻，且只交一次


if __name__ == "__main__":
    unittest.main()
