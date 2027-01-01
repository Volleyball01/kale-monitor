"""kale test 只能用模拟数据，不能碰真实记录。运行：python -m unittest discover tests"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import report
import settings
import simulate


class Simulate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.real = Path(tmp.name)
        (self.real / "20260102-210000_cs2_每秒.csv").write_text("time,fg,fps\n", encoding="utf-8")
        self.old, report.DATA = report.DATA, self.real
        self.addCleanup(lambda: setattr(report, "DATA", self.old))

    def test_every_cause_shows_up(self):
        text = simulate.run()
        for cause in report.CAUSES:
            self.assertIn(f"{cause}：1 段", text)
        self.assertIn("真卡了", text)
        self.assertIn("没查到卡顿", text)
        self.assertIn("全是编的", text)
        self.assertIn("IsACFitForOC 有变化 1 → 0 → 1", text)

    def test_real_records_untouched(self):
        before = sorted((p.name, p.read_bytes()) for p in self.real.iterdir())
        simulate.run()
        self.assertIs(report.DATA, self.real)
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.real.iterdir()), before)
        self.assertNotIn(simulate.GAME, settings.GAMES)

    def test_temp_folder_is_removed(self):
        with simulate.sandbox() as folder:
            simulate.build(folder)
            self.assertTrue(any(folder.iterdir()))
            self.assertNotEqual(report.DATA, self.real)
        self.assertFalse(folder.exists())
        self.assertIs(report.DATA, self.real)

    def test_restores_even_on_error(self):
        with self.assertRaises(RuntimeError):
            with simulate.sandbox():
                raise RuntimeError
        self.assertIs(report.DATA, self.real)
        self.assertNotIn(simulate.GAME, settings.GAMES)


if __name__ == "__main__":
    unittest.main()
