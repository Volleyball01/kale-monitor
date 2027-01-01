"""后台录制：每秒一行汇总，卡顿时自动存下前后的逐帧数据。

只读系统计数器、显卡驱动和 ETW 帧事件，不打开、不注入游戏进程。
由 kale.py 启动；可调参数在 config.toml。
"""
import collections
import ctypes as C
import ctypes.wintypes as W
import datetime as dt
import gzip
import os
import socket
import statistics
import struct
import subprocess
import threading
import time
import winreg

from settings import CONFIG, DATA, GAMES, LOG, ROOT, find_presentmon

SPIKE_MS = CONFIG["stutter"]["spike_ms"]
SLOW_MS, SLOW_COUNT = CONFIG["stutter"]["slow_ms"], CONFIG["stutter"]["slow_count"]
PRE, POST = CONFIG["stutter"]["before_s"], CONFIG["stutter"]["after_s"]
KEEP_DAYS, MAX_MB = CONFIG["storage"]["keep_days"], CONFIG["storage"]["max_mb"]
PING_HOST = CONFIG["network"]["ping_host"]

POLL_SECONDS = 10           # 多久看一次有没有游戏在运行
RETRY_SECONDS = 60          # 逐帧录制中断后，多久重试一次
LOW_MS, LOW_RATIO = 28, 1.8 # 连续 2 秒平均帧时间 >=28 ms 且 > 之前 30 秒中位数的 1.8 倍
MAX_EVENT = 105 + PRE       # 单段最长秒数
COOLDOWN = 60               # 单段录满后暂停触发的秒数
FOCUS_GRACE = 3             # 切回游戏后的宽限秒数
RING = max(45, PRE + 15)    # 内存里保留多少秒的细节
FAST = 0.1                  # 高频采样间隔（秒）
PING_SECONDS = 2            # 每隔几秒测一次路由器和公网延迟
PERF_LOW, PERF_FLOOR = 60, 30  # CPU 性能连续两次低于 60%，或一次低于 30%，算被强制降速

PM_SESSION = "KaleMonitor"
MUTEX = "Local\\KaleMonitor"
STOP_EVENT = "Local\\KaleMonitorStop"
NO_WINDOW = 0x08000000
EC_EXE = ROOT / "lenovo_helper.exe"
EC_FILE = DATA / "ec.tmp"
EC_STOP = "Local\\KaleLenovoStop"

k32 = C.WinDLL("kernel32", use_last_error=True)
u32 = C.WinDLL("user32")
nt = C.WinDLL("ntdll")
pdh = C.WinDLL("pdh")
powrprof = C.WinDLL("powrprof")
shell32 = C.WinDLL("shell32")
iphlp = C.WinDLL("iphlpapi")
iphlp.IcmpCreateFile.restype = W.HANDLE
iphlp.IcmpCloseHandle.argtypes = [W.HANDLE]
iphlp.IcmpSendEcho.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.WORD, C.c_void_p, C.c_void_p, W.DWORD, W.DWORD]
iphlp.GetBestRoute.argtypes = [W.DWORD, W.DWORD, C.c_void_p]
for f in (k32.CreateMutexW, k32.CreateEventW, k32.OpenEventW, k32.CreateJobObjectW, k32.GetCurrentProcess):
    f.restype = W.HANDLE
k32.CreateMutexW.argtypes = [C.c_void_p, W.BOOL, W.LPCWSTR]
k32.CreateEventW.argtypes = [C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR]
k32.OpenEventW.argtypes = [W.DWORD, W.BOOL, W.LPCWSTR]
k32.SetEvent.argtypes = k32.ResetEvent.argtypes = [W.HANDLE]
k32.GetSystemPowerStatus.argtypes = [C.c_void_p]
shell32.ShellExecuteW.argtypes = [W.HWND, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_int]
shell32.ShellExecuteW.restype = C.c_ssize_t
k32.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
k32.CreateJobObjectW.argtypes = [C.c_void_p, W.LPCWSTR]
k32.SetInformationJobObject.argtypes = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD]
k32.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
k32.SetPriorityClass.argtypes = [W.HANDLE, W.DWORD]
u32.GetForegroundWindow.restype = W.HWND
u32.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
nt.NtQuerySystemInformation.argtypes = [C.c_int, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)]
pdh.PdhOpenQueryW.argtypes = [W.LPCWSTR, C.c_size_t, C.POINTER(W.HANDLE)]
pdh.PdhAddEnglishCounterW.argtypes = [W.HANDLE, W.LPCWSTR, C.c_size_t, C.POINTER(W.HANDLE)]
pdh.PdhCollectQueryData.argtypes = [W.HANDLE]
pdh.PdhCloseQuery.argtypes = [W.HANDLE]
pdh.PdhGetFormattedCounterValue.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, C.c_void_p]


def log(msg):
    if LOG.exists() and LOG.stat().st_size > 1_000_000:
        LOG.write_text("", encoding="utf-8")
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def make_job():
    """监测进程无论怎么结束，录制子进程都会跟着退出。"""
    job = k32.CreateJobObjectW(None, None)
    info = (C.c_byte * 144)()                      # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    struct.pack_into("<I", info, 16, 0x2000)       # KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, info, 144):
        log(f"job object 设置失败 {C.get_last_error()}")
    return job


_buf = C.create_string_buffer(2 << 20)


def processes():
    """一次系统调用取得全部进程：{pid: (名称, CPU秒, 线程数, 私有字节, 硬缺页, 读字节, 写字节)}"""
    global _buf
    need = W.ULONG()
    while True:
        st = nt.NtQuerySystemInformation(5, _buf, len(_buf), C.byref(need)) & 0xFFFFFFFF
        if st == 0:
            break
        if st != 0xC0000004:
            raise OSError(f"NtQuerySystemInformation {st:#x}")
        _buf = C.create_string_buffer(need.value + (1 << 20))
    out, off = {}, 0
    while True:
        nxt, threads = struct.unpack_from("<II", _buf, off)
        hard, = struct.unpack_from("<I", _buf, off + 16)
        user, kernel = struct.unpack_from("<qq", _buf, off + 40)
        nlen, = struct.unpack_from("<H", _buf, off + 56)
        ptr, = struct.unpack_from("<Q", _buf, off + 64)
        pid, = struct.unpack_from("<Q", _buf, off + 80)
        priv, = struct.unpack_from("<Q", _buf, off + 200)
        rd, wr = struct.unpack_from("<QQ", _buf, off + 232)
        name = C.wstring_at(ptr, nlen // 2) if ptr else "Idle"
        out[pid] = (name, (user + kernel) / 1e7, threads, priv, hard, rd, wr)
        if not nxt:
            return out
        off += nxt


def find_game():
    """返回 (pid, 短名)；没有游戏在运行就返回 None。"""
    exes = {g["exe"].lower(): game_id for game_id, g in GAMES.items()}
    return next(((p, exes[v[0].lower()]) for p, v in processes().items() if v[0].lower() in exes), None)


class Pdh:
    COUNTERS = {
        "cpu_util": r"\Processor Information(_Total)\% Processor Utility",
        "cpu_perf": r"\Processor Information(_Total)\% Processor Performance",
        "cpu_limit": r"\Processor Information(_Total)\% Performance Limit",
        "limit_flags": r"\Processor Information(_Total)\Performance Limit Flags",
        "dpc_pct": r"\Processor Information(_Total)\% DPC Time",
        "irq_pct": r"\Processor Information(_Total)\% Interrupt Time",
        "cpu_queue": r"\System\Processor Queue Length",
        "pkg_mw": r"\Energy Meter(RAPL_Package0_PKG)\Power",
        "mem_avail_mb": r"\Memory\Available MBytes",
        "mem_commit_pct": r"\Memory\% Committed Bytes In Use",
        "pages_in": r"\Memory\Pages Input/sec",
        "disk_read_s": r"\PhysicalDisk(_Total)\Avg. Disk sec/Read",
        "disk_write_s": r"\PhysicalDisk(_Total)\Avg. Disk sec/Write",
        "disk_queue": r"\PhysicalDisk(_Total)\Current Disk Queue Length",
    }

    def __init__(self, names=None, core="Utility"):
        self.q = W.HANDLE()
        pdh.PdhOpenQueryW(None, 0, C.byref(self.q))
        paths = {k: v for k, v in self.COUNTERS.items() if not names or k in names}
        for i in range(os.cpu_count()):
            paths[f"core{i}"] = rf"\Processor Information(0,{i})\% Processor {core}"
        self.h = {}
        for name, path in paths.items():
            h = W.HANDLE()
            rc = pdh.PdhAddEnglishCounterW(self.q, path, 0, C.byref(h)) & 0xFFFFFFFF
            if rc:
                log(f"计数器不可用 {name} {rc:#x}")
            else:
                self.h[name] = h
        pdh.PdhCollectQueryData(self.q)

    def read(self):
        """读不到的指标不放进结果，写出时留空，不记成 0。"""
        pdh.PdhCollectQueryData(self.q)
        out, buf = {}, (C.c_byte * 16)()
        for name, h in self.h.items():
            if pdh.PdhGetFormattedCounterValue(h, 0x200 | 0x8000, None, buf) == 0:
                out[name] = struct.unpack_from("<d", buf, 8)[0]
        cores = [out.pop(k) for k in list(out) if k.startswith("core")]
        if cores:
            out["core_max"] = max(cores)
            out["cores"] = " ".join(f"{c:.0f}" for c in cores)
        return out

    def close(self):
        pdh.PdhCloseQuery(self.q)


class FieldValue(C.Structure):
    _fields_ = [("id", C.c_uint), ("scope", C.c_uint), ("ts", C.c_longlong), ("lat", C.c_longlong),
                ("type", C.c_int), ("ret", C.c_int), ("val", C.c_ulonglong)]


class Nvml:
    # 驱动累计计数（纳秒）：软件功率限制、软件温度限制、硬件温度降速、HW Power Brake（外部信号触发的 GPU 降频）
    TOTALS = {"sw_power": 74, "sw_therm": 269, "hw_therm": 270, "brake": 271}

    def __init__(self):
        self.n = C.WinDLL("nvml.dll")
        self.h = C.c_void_p()
        if self.n.nvmlInit_v2() or self.n.nvmlDeviceGetHandleByIndex_v2(0, C.byref(self.h)):
            raise OSError("NVML 初始化失败")
        self.fields = (FieldValue * len(self.TOTALS))()

    def _uint(self, name, *args):
        v = C.c_uint()
        return v.value if getattr(self.n, name)(self.h, *args, C.byref(v)) == 0 else None

    def read(self):
        util, reason = (C.c_uint * 2)(), C.c_ulonglong()
        mw, lim = self._uint("nvmlDeviceGetPowerUsage"), self._uint("nvmlDeviceGetEnforcedPowerLimit")
        out = {"gpu_mhz": self._uint("nvmlDeviceGetClockInfo", 0), "gpu_temp": self._uint("nvmlDeviceGetTemperature", 0),
               "gpu_w": None if mw is None else mw / 1000, "gpu_lim_w": None if lim is None else lim / 1000,
               "pstate": self._uint("nvmlDeviceGetPerformanceState")}
        if self.n.nvmlDeviceGetUtilizationRates(self.h, C.byref(util)) == 0:
            out["gpu_util"] = util[0]
        if self.n.nvmlDeviceGetCurrentClocksThrottleReasons(self.h, C.byref(reason)) == 0:
            out["gpu_reason"] = reason.value
        for f, i in zip(self.fields, self.TOTALS.values()):
            f.id = i
        if self.n.nvmlDeviceGetFieldValues(self.h, len(self.fields), self.fields) == 0:
            for f, k in zip(self.fields, self.TOTALS):
                if f.ret == 0:
                    out[k] = f.val / 1e6
        return out

    def memory_mb(self):
        m = (C.c_ulonglong * 3)()
        return m[2] >> 20 if self.n.nvmlDeviceGetMemoryInfo(self.h, C.byref(m)) == 0 else None

    def close(self):
        self.n.nvmlShutdown()


def ac_online():
    b = (C.c_ubyte * 12)()
    return b[0] if k32.GetSystemPowerStatus(b) and b[0] in (0, 1) else None


def battery():
    """(充放电 mW，负数为放电；剩余 mWh)"""
    b = (C.c_ubyte * 32)()
    if powrprof.CallNtPowerInformation(5, None, 0, b, 32):
        return {}
    left, rate = struct.unpack_from("<Ii", b, 12)
    return {"bat_mwh": left, "bat_mw": rate}


def ping(handle, addr, timeout=900):
    """返回延迟毫秒；超时或不通记 -1。"""
    buf = C.create_string_buffer(256)
    n = iphlp.IcmpSendEcho(handle, addr, b"kale-mon", 8, None, buf, 256, timeout)
    status, rtt = struct.unpack_from("<II", buf, 4)
    return rtt if n and status == 0 else -1


def gateway(addr):
    """当前去公网走的下一跳，也就是路由器；没有就返回 None。"""
    row = (W.DWORD * 14)()
    return row[3] or None if iphlp.GetBestRoute(addr, 0, row) == 0 else None


def silent_admin():
    """只有 UAC 设为不提示时才启动提权助手，避免打游戏时弹窗。"""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System") as k:
            return winreg.QueryValueEx(k, "ConsentPromptBehaviorAdmin")[0] == 0
    except OSError:
        return False


FAST_COLS = ["t", "gap_ms", "cost_ms", "cpu_perf", "cpu_util", "limit_flags", "pkg_mw", "gpu_mhz", "gpu_util", "gpu_w",
             "gpu_lim_w", "gpu_temp", "pstate", "gpu_reason", "sw_power", "sw_therm", "hw_therm", "brake", "ac", "cores"]
FRAME_COLS = ["t", "frame_ms", "cpu_busy", "cpu_wait", "gpu_busy", "gpu_time", "in_present", "display_ms", "fg"]
Frame = collections.namedtuple("Frame", FRAME_COLS)
PM_COLS = ["MsBetweenPresents", "MsCPUBusy", "MsCPUWait", "MsGPUBusy", "MsGPUTime", "MsInPresentAPI",
           "MsBetweenDisplayChange"]
SUMMARY = ["time", "fg", "fps", "avg_ms", "max_ms", "slow28", "slow50", "cpu_busy", "gpu_busy",
           "max_cpu_busy", "max_gpu_busy", "cpu_util", "core_max", "cpu_perf", "cpu_limit", "limit_flags",
           "dpc_pct", "irq_pct", "cpu_queue", "pkg_mw", "mem_avail_mb", "mem_commit_pct", "pages_in",
           "disk_read_s", "disk_write_s", "disk_queue", "gpu_temp", "gpu_w", "gpu_mhz", "gpu_util", "gpu_mem",
           "gpu_reason", "pstate", "gpu_lim_w", "cpu_perf_min", "pkg_mw_min", "gpu_mhz_min", "gpu_lim_min",
           "d_sw_power", "d_sw_therm", "d_hw_therm", "d_brake", "ac", "bat_mw", "bat_mwh", "cpu_temp", "ec_gpu_temp",
           "fan0", "fan1", "mode", "bat_mv", "ec_ms", "fast_n", "fast_gap", "game_cpu", "game_threads", "game_priv_mb", "game_hardfaults", "game_read_mb",
           "game_write_mb", "pm_cpu", "self_ms", "lag_ms", "ping_router", "ping_net", "top",
           "ac_fit_oc", "charge_mode", "ec_sample_time", "power_query_ms"]  # 新列只加在末尾
EC_COLS = ["cpu_temp", "ec_gpu_temp", "fan0", "fan1", "mode", "bat_mv", "ec_ms"]
POWER_COLS = ["ac_fit_oc", "charge_mode", "ec_sample_time", "power_query_ms"]  # 旧版小助手没有这四列


def fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.4g}" if abs(v) < 1000 else f"{v:.0f}"
    return str(v).replace(",", " ")


class FrameSource:
    """常驻的 PresentMon。游戏启动前就开始待命，因为有的反作弊启动后不允许再新开录制。"""

    def __init__(self, job):
        self.job, self.exe, self.proc = job, find_presentmon(), None
        self.session = None                          # 当前接收帧的 Session
        self.tried = float("-inf")
        if not self.exe:
            log("找不到 PresentMon，没有逐帧数据，只记录硬件和系统状态")

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    def ensure(self):
        """没在运行就启动；失败后隔一段时间再试。"""
        if not self.exe or (self.proc and self.proc.poll() is None):
            return
        now = time.perf_counter()
        if now - self.tried < RETRY_SECONDS:
            return
        if self.proc:
            log(f"PresentMon 已退出（代码 {self.proc.returncode}），重新启动")
        self.tried = now
        args = [self.exe, "--output_stdout", "--no_console_stats", "--no_track_input",
                "--session_name", PM_SESSION, "--stop_existing_session"]
        for g in GAMES.values():
            args += ["--process_name", g["exe"]]
        try:
            self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except OSError as e:
            log(f"PresentMon 启动失败：{e}")
            return
        k32.AssignProcessToJobObject(self.job, int(self.proc._handle))
        threading.Thread(target=self.read, args=(self.proc,), daemon=True).start()

    def read(self, proc):
        idx = offset = None
        for raw in proc.stdout:
            arrived = time.perf_counter()
            parts = raw.decode("utf-8", "replace").strip().split(",")
            if idx is None:
                if "MsBetweenPresents" in parts:
                    idx = [parts.index(c) for c in PM_COLS]
                    t_idx, pid_idx = parts.index("TimeInMs"), parts.index("ProcessID")
                continue
            try:
                t, pid = float(parts[t_idx]) / 1000, int(parts[pid_idx])
                vals = [None if parts[i] == "NA" else float(parts[i]) for i in idx]
            except (ValueError, IndexError):
                continue
            # 到达时间减帧时间的最小值就是两个时钟的差，可以消掉管道缓冲的延迟
            offset = arrived - t if offset is None else min(offset, arrived - t)
            s = self.session
            if s and s.pid == pid and vals[0] is not None:
                s.add_frame(Frame(t + offset, *vals, int(s.fg_since is not None)))

    def close(self):
        if not self.proc:
            return
        try:
            subprocess.run([self.exe, "--session_name", PM_SESSION, "--terminate_existing_session"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=15)
        finally:
            if self.proc.poll() is None:
                self.proc.terminate()


class Session:
    def __init__(self, pid, game, source, stop):
        self.pid, self.game, self.source, self.stop = pid, game, source, stop
        now = dt.datetime.now()
        self.start = time.perf_counter()
        self.wall = now.timestamp() - self.start    # 单调时钟换算成本地时间
        self.day = f"{now:%Y%m%d-%H%M%S}"
        self.lock = threading.Lock()
        self.ring = collections.deque()
        self.buckets = {}                            # 秒 -> 该秒的帧
        self.averages = collections.deque(maxlen=30)
        self.low_streak = 0
        self.event = None
        self.pending = []                            # 录完等待落盘的片段
        self.cooldown_until = 0
        self.fg_since = None
        self.fast_ring = collections.deque()
        self.fast_sec = []
        self.last_totals = {}
        self.done = threading.Event()
        self.ec_rows = 0
        self.ec_tail = ""
        self.net_row = {}
        self.frames = self.events = 0

    def clock(self, t):
        return dt.datetime.fromtimestamp(t + self.wall)

    # ---- 逐帧 ----
    def add_frame(self, f):
        with self.lock:
            self.frames += 1
            self.ring.append(f)
            while self.ring and f.t - self.ring[0].t > RING:
                self.ring.popleft()
            self.buckets.setdefault(int(f.t), []).append(f)
            if self.event:
                self.event["frames"].append(f)
            if f.frame_ms >= SPIKE_MS:
                self.trigger(f.t, f"单帧{f.frame_ms:.0f}ms")
            elif f.frame_ms > SLOW_MS:
                n = sum(1 for g in self.buckets[int(f.t)] if g.frame_ms > SLOW_MS)
                if n >= SLOW_COUNT:
                    self.trigger(f.t, "1秒内多次慢帧")
            self.check_event_end(f.t)

    def trigger(self, t, reason, machine=False):
        """调用时已持有锁。"""
        if not machine:                              # 整机降速和前后台无关，其余只在前台算
            if self.fg_since is None or t - self.fg_since < FOCUS_GRACE:
                return
            if not self.game_in_front():             # 每秒的前台状态会滞后，触发时再现查一次
                self.fg_since = None
                return
        if self.event:
            self.event["last"] = t
            return
        if t < self.cooldown_until:
            return
        self.event = {"first": t, "last": t, "reason": reason,
                      "frames": [g for g in self.ring if g.t >= t - PRE],
                      "fast": [g for g in self.fast_ring if g["t"] >= t - PRE]}

    def check_event_end(self, t, force=False):
        e = self.event
        if not e:
            return
        full = t - e["first"] >= MAX_EVENT - PRE
        if force or full or t - e["last"] >= POST:
            if full:
                self.cooldown_until = t + COOLDOWN
            self.pending.append(e)
            self.event = None

    def write_events(self):
        with self.lock:
            done, self.pending = self.pending, []
        for e in done:
            self.events += 1
            when = self.clock(e["first"])
            warm = "_启动1分钟内" if e["first"] - self.start < 60 else ""
            path = DATA / f"{when:%Y%m%d-%H%M%S}_{self.game}_卡顿{warm}.csv.gz"
            lines = [",".join(FRAME_COLS)]
            for f in e["frames"]:
                lines.append(f"{self.clock(f.t):%H:%M:%S.%f}"[:-3] + "," + ",".join(fmt(v) for v in f[1:]))
            with gzip.open(path, "wt", encoding="utf-8", compresslevel=3) as out:
                out.write("\n".join(lines) + "\n")
            lines = [",".join(FAST_COLS)]
            for r in e["fast"]:
                lines.append(f"{self.clock(r['t']):%H:%M:%S.%f}"[:-3] + "," + ",".join(fmt(r.get(k)) for k in FAST_COLS[1:]))
            with gzip.open(path.with_name(path.name.replace(".csv", "_高频.csv")), "wt", encoding="utf-8", compresslevel=3) as out:
                out.write("\n".join(lines) + "\n")
            worst = max((f.frame_ms for f in e["frames"]), default=0)
            log(f"卡顿 {when:%H:%M:%S} {e['reason']} 最长 {worst:.0f}ms，{len(e['frames'])} 帧 -> {path.name}")

    # ---- 高频：CPU 和显卡的频率、功率上限、限制计数 ----
    def read_fast(self):
        cpu = Pdh(("cpu_perf", "cpu_util", "limit_flags", "pkg_mw"), "Time")
        prev = time.perf_counter()
        low, brake = 0, None
        try:
            while not self.done.wait(max(0.0, prev + FAST - time.perf_counter())):
                t = time.perf_counter()
                row = {"t": t, "gap_ms": (t - prev) * 1000, "ac": ac_online()} | cpu.read()
                if self.nvml:
                    row |= self.nvml.read()
                row["cost_ms"] = (time.perf_counter() - t) * 1000
                prev = t
                perf = row.get("cpu_perf")
                low = low + 1 if perf is not None and perf < PERF_LOW else 0
                with self.lock:
                    self.fast_ring.append(row)
                    while t - self.fast_ring[0]["t"] > RING:
                        self.fast_ring.popleft()
                    self.fast_sec.append(row)
                    if self.event:
                        self.event["fast"].append(row)
                    if low >= 2 or (low and perf < PERF_FLOOR):
                        self.trigger(t, f"CPU降到{perf:.0f}%", machine=True)
                    if brake is not None and row.get("brake", 0) > brake:
                        self.trigger(t, "HW Power Brake", machine=True)
                    brake = row.get("brake", brake)
        except Exception as e:
            log(f"高频采样停止：{type(e).__name__}: {e}")
        finally:
            cpu.close()

    def fast_stats(self):
        with self.lock:
            rows, self.fast_sec = self.fast_sec, []
        if not rows:
            return {"fast_n": 0}
        last = rows[-1]
        out = {k: last.get(k) for k in ("gpu_temp", "gpu_w", "gpu_mhz", "gpu_util", "pstate", "gpu_lim_w")}
        reason = 0
        for r in rows:
            reason |= r.get("gpu_reason") or 0
        out |= {"gpu_reason": hex(reason), "fast_n": len(rows), "fast_gap": max(r["gap_ms"] for r in rows)}
        for name, key in (("cpu_perf_min", "cpu_perf"), ("pkg_mw_min", "pkg_mw"), ("gpu_mhz_min", "gpu_mhz"),
                          ("gpu_lim_min", "gpu_lim_w"), ("ac", "ac")):
            vals = [r[key] for r in rows if r.get(key) is not None]
            out[name] = min(vals) if vals else None
        for k in Nvml.TOTALS:
            if last.get(k) is not None:
                if k in self.last_totals:
                    out[f"d_{k}"] = last[k] - self.last_totals[k]
                self.last_totals[k] = last[k]
        return out

    # ---- 网络延迟 ----
    def read_net(self):
        if not PING_HOST:
            return
        handle = iphlp.IcmpCreateFile()
        host, = struct.unpack("<I", socket.inet_aton(PING_HOST))
        try:
            while not self.done.wait(PING_SECONDS):
                gw = gateway(host)
                self.net_row = {"ping_router": ping(handle, gw) if gw else None, "ping_net": ping(handle, host)}
        except Exception as e:
            log(f"网络延迟停止记录：{type(e).__name__}: {e}")
        finally:
            iphlp.IcmpCloseHandle(handle)

    def net_stats(self):
        row, self.net_row = self.net_row, {}         # 没测的那一秒留空
        return row

    # ---- 提权助手 ----
    def start_ec(self):
        self.ec_stop = k32.CreateEventW(None, True, False, EC_STOP)
        k32.ResetEvent(self.ec_stop)
        self.ec_file = None
        EC_FILE.unlink(missing_ok=True)
        if not CONFIG["tools"]["lenovo_helper"] or not EC_EXE.exists():
            return
        if not silent_admin():
            log("UAC 会弹窗，未启动联想小助手，CPU 温度留空")
            return
        rc = shell32.ShellExecuteW(None, "runas", str(EC_EXE), f'{os.getpid()} "{EC_FILE}" {EC_STOP}', str(ROOT), 0)
        if rc <= 32:
            log(f"联想小助手启动失败 {rc}")

    def ec_stats(self):
        try:
            if self.ec_file is None:
                self.ec_file = EC_FILE.open(encoding="ascii")
            # 最后一行可能只写了一半，留到下次再拼，免得半行新格式被当成旧格式
            *lines, self.ec_tail = (self.ec_tail + self.ec_file.read()).split("\n")
        except OSError:
            return {}
        out, power = {}, []
        for line in lines:
            vals = line.strip().split(",")
            if len(vals) not in (len(EC_COLS), len(EC_COLS) + len(POWER_COLS)):
                continue
            self.ec_rows += 1
            out = dict(zip(EC_COLS, vals))           # 温度、风扇取最新的一次
            if any(vals[len(EC_COLS):]):
                power.append(vals[len(EC_COLS):])
        # 一秒里读到几次就全留下，用分号隔开，短暂变化不会被后一次盖掉
        return out | dict(zip(POWER_COLS, map(";".join, zip(*power))))

    def last_ec(self, row):
        """结束时把还没读的联想电源读数补进最后一行，不动这一行原有的温度和风扇。"""
        late = self.ec_stats()
        if "ec_sample_time" in late:
            for k in POWER_COLS:
                row[k] = f"{row[k]};{late[k]}" if k in row else late[k]

    # ---- 每秒 ----
    def frame_stats(self, sec):
        with self.lock:
            fs = self.buckets.pop(sec, [])
            for old in [s for s in self.buckets if s < sec]:
                del self.buckets[old]
            if not fs:
                self.low_streak = 0
                return {"fps": 0}
            ms = [f.frame_ms for f in fs]
            avg = statistics.fmean(ms)
            base = statistics.median(self.averages) if len(self.averages) >= 10 else None
            low = base is not None and avg >= LOW_MS and avg > base * LOW_RATIO
            self.low_streak = self.low_streak + 1 if low else 0
            if self.low_streak >= 2:
                self.trigger(fs[-1].t, "持续低帧")
            if self.fg_since is not None:            # 后台帧率不算进平时水平
                self.averages.append(avg)
            worst = max(fs, key=lambda f: f.frame_ms)
            mean = lambda k: statistics.fmean([getattr(f, k) for f in fs if getattr(f, k) is not None] or [0])
            return {"fps": len(fs), "avg_ms": avg, "max_ms": worst.frame_ms,
                    "slow28": sum(m > LOW_MS for m in ms), "slow50": sum(m > SLOW_MS for m in ms),
                    "cpu_busy": mean("cpu_busy"), "gpu_busy": mean("gpu_busy"),
                    "max_cpu_busy": worst.cpu_busy, "max_gpu_busy": worst.gpu_busy}

    def process_stats(self, prev, cur, dt_s):
        row, deltas = {}, []
        for pid, v in cur.items():
            old = prev.get(pid)
            if not pid or not old or old[0] != v[0]:
                continue
            cpu = (v[1] - old[1]) / dt_s * 100        # 100 = 占满一个逻辑核心
            if pid == self.pid:
                row |= {"game_cpu": cpu, "game_threads": v[2], "game_priv_mb": v[3] >> 20,
                        "game_hardfaults": (v[4] - old[4]) & 0xFFFFFFFF,
                        "game_read_mb": (v[5] - old[5]) / 1048576, "game_write_mb": (v[6] - old[6]) / 1048576}
            elif pid == self.source.pid:
                row["pm_cpu"] = cpu
            elif cpu >= 1:
                deltas.append((cpu, v[0]))
        deltas.sort(reverse=True)
        row["top"] = " ".join(f"{n.replace(' ', '_')}:{c:.0f}" for c, n in deltas[:3])
        return row

    def game_in_front(self):
        pid = W.DWORD()
        u32.GetWindowThreadProcessId(u32.GetForegroundWindow(), C.byref(pid))
        return pid.value == self.pid

    def foreground(self):
        fg = self.game_in_front()
        with self.lock:
            if not fg:
                self.fg_since = None
            elif self.fg_since is None:
                self.fg_since = time.perf_counter()
        return fg

    def run(self):
        try:
            self.nvml = Nvml()
        except OSError as e:
            self.nvml = None
            log(f"显卡数据不可用：{e}")
        self.start_ec()
        self.source.session = self
        fast = threading.Thread(target=self.read_fast, daemon=True)
        fast.start()
        threading.Thread(target=self.read_net, daemon=True).start()
        counters = Pdh()
        path = DATA / f"{self.day}_{self.game}_每秒.csv"
        log(f"开始录制 {GAMES[self.game]['name']} pid={self.pid} -> {path.name}")
        waiting = {}
        prev, prev_t = processes(), time.perf_counter()
        prev_self = time.process_time()
        tick = int(time.perf_counter()) + 1
        reason = "游戏退出"
        try:
            with path.open("w", encoding="utf-8") as out:
                out.write(",".join(SUMMARY) + "\n")
                while True:
                    wait = max(0, tick + 1 - time.perf_counter())
                    if k32.WaitForSingleObject(self.stop, int(wait * 1000) + 1) == 0:
                        reason = "收到停止指令"
                        break
                    now = time.perf_counter()
                    row = {"lag_ms": (now - tick - 1) * 1000, "fg": int(self.foreground())}
                    cur = processes()
                    if cur.get(self.pid, ("",))[0].lower() != GAMES[self.game]["exe"].lower():
                        break
                    row |= counters.read() | self.process_stats(prev, cur, now - prev_t)
                    row |= self.fast_stats() | battery() | self.ec_stats() | self.net_stats()
                    if self.nvml:
                        row["gpu_mem"] = self.nvml.memory_mb()
                    self.wall = time.time() - time.perf_counter()  # 跟随系统校时，便于和事件日志对齐
                    used = time.process_time()
                    row["self_ms"] = (used - prev_self) * 1000
                    prev, prev_t, prev_self = cur, now, used
                    waiting[tick] = row
                    tick = int(now)
                    # 等 3 秒再写，让晚到的帧归到正确的秒
                    for sec in [s for s in waiting if s <= tick - 3]:
                        self.emit(out, sec, waiting.pop(sec))
                    if tick % 5 == 0:
                        out.flush()
                    with self.lock:
                        self.check_event_end(now)
                    self.write_events()
                    self.source.ensure()             # 逐帧录制断了就重试，其余数据照常记录
                if waiting:
                    self.last_ec(waiting[max(waiting)])
                for sec in sorted(waiting):
                    self.emit(out, sec, waiting[sec])
        finally:
            self.source.session = None
            self.done.set()
            fast.join(3)
            k32.SetEvent(self.ec_stop)
            with self.lock:
                self.check_event_end(time.perf_counter(), force=True)
            self.write_events()
            counters.close()
            if self.nvml:
                self.nvml.close()
            if self.ec_file:
                self.ec_file.close()
            log(f"结束录制（{reason}）：{self.frames} 帧，{self.events} 段卡顿，CPU 温度 {self.ec_rows} 次")

    def emit(self, out, sec, row):
        row |= self.frame_stats(sec)
        row["time"] = f"{self.clock(sec):%Y-%m-%d %H:%M:%S}"
        out.write(",".join(fmt(row.get(k)) for k in SUMMARY) + "\n")


def cleanup():
    """只处理 data 文件夹里本脚本生成的两类文件。"""
    files = sorted((f for pat in ("*_每秒.csv", "*_卡顿*.csv.gz") for f in DATA.glob(pat)),
                   key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    limit = time.time() - KEEP_DAYS * 86400
    for f in files:
        st = f.stat()
        if st.st_mtime < limit or total > MAX_MB * 1048576:
            f.unlink()
            total -= st.st_size
            log(f"清理旧数据 {f.name}")


def open_stop_event():
    """后台在运行就返回停止事件，否则返回 None。"""
    return k32.OpenEventW(0x0002, False, STOP_EVENT)


def stop():
    h = open_stop_event()
    return bool(h and k32.SetEvent(h))


def run():
    k32.CreateMutexW(None, False, MUTEX)
    if C.get_last_error() == 183:
        return
    stop_event = k32.CreateEventW(None, True, False, STOP_EVENT)
    DATA.mkdir(exist_ok=True)
    k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)  # 低于正常优先级，让着游戏
    source = FrameSource(make_job())
    log("监测已启动")
    cleaned = float("-inf")
    try:
        while True:
            try:
                source.ensure()
                if time.monotonic() - cleaned > 3600:
                    cleanup()
                    cleaned = time.monotonic()
                found = find_game()
                if found:
                    Session(*found, source, stop_event).run()
                    cleanup()
            except Exception as e:
                log(f"出错：{type(e).__name__}: {e}")
            if k32.WaitForSingleObject(stop_event, POLL_SECONDS * 1000) == 0:
                break
    finally:
        source.close()
    log("监测已停止")
