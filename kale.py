"""卡了监测的命令入口。用法：kale <命令>，不带命令时显示帮助。"""
import argparse
import datetime as dt
import subprocess
import sys
import time
from pathlib import Path

from settings import GAMES, ROOT


def main():
    if sys.stdout:                                   # pythonw 没有标准输出
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="kale", description="🥬 卡了监测：记录并排查 Windows 游戏卡顿")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="命令")
    sub.add_parser("start", help="在后台开始监测")
    sub.add_parser("stop", help="停止监测")
    sub.add_parser("status", help="查看是否在监测")
    sub.add_parser("run", help="在当前进程里监测（开机启动项用这个）")
    w = sub.add_parser("why", help="解释最近一次卡顿，或指定时间的那次")
    w.add_argument("time", nargs="?", type=dt.time.fromisoformat, help="大概几点卡的，例如 21:35")
    r = sub.add_parser("report", help="总结一天的卡顿，默认最近一次玩的那天")
    r.add_argument("--all", action="store_true", help="列出全部卡顿")
    sub.add_parser("test", help="用编出来的数据演示一遍判断和输出，不碰真实记录")
    for p in (w, r):
        p.add_argument("--date", type=dt.date.fromisoformat, help="日期，例如 2026-01-10")
        p.add_argument("--game", choices=list(GAMES), help="只看某款游戏")
    a = ap.parse_args()

    if a.cmd == "test":
        import simulate
        print(simulate.run())
        return
    if a.cmd in ("why", "report"):
        import report
        print(report.why(a.time, a.date, a.game) if a.cmd == "why" else report.report(a.date, a.game, a.all))
        return
    import recorder
    if a.cmd == "run":
        recorder.run()
    elif a.cmd == "status":
        print("运行中" if recorder.open_stop_event() else "未运行")
    elif a.cmd == "stop":
        print("已发送停止指令" if recorder.stop() else "未运行")
    elif recorder.open_stop_event():
        print("已经在运行")
    else:
        exe = Path(sys.executable).with_name("pythonw.exe")
        subprocess.Popen([exe, ROOT / "kale.py", "run"], cwd=ROOT, close_fds=True,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        for _ in range(20):
            time.sleep(0.25)
            if recorder.open_stop_event():
                print("已开始监测")
                return
        print("启动失败，看一下 kale.log")
        sys.exit(1)


if __name__ == "__main__":
    main()
