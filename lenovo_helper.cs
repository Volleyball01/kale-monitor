// 联想游戏本小助手（可选，需要管理员权限）：每秒只读一次温度、风扇、性能模式、电池电压和联想电源状态。
// 只调用 Get 类方法，不改任何设置。主程序退出或发出停止事件时自动退出。
// 编译：csc /target:winexe /platform:x64 /optimize /r:System.Management.dll /out:lenovo_helper.exe lenovo_helper.cs
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Management;
using System.Threading;

// 两项联想电源状态单独用一个线程查。查得慢时本次留空，不拖住温度和风扇，也不会同时排起多个查询；
// 晚到的结果只交一次，时间仍是它真正开始查询的时刻。
class PowerSampler
{
    public const string Empty = ",,,";
    readonly Func<Func<string, string>> connect;      // 在查询线程里连接；返回 null 表示没有这个接口
    readonly AutoResetEvent go = new AutoResetEvent(false), done = new AutoResetEvent(false);
    string result = Empty;
    bool busy;

    public PowerSampler(Func<Func<string, string>> connect)
    {
        this.connect = connect;
        new Thread(Loop) { IsBackground = true }.Start();
    }

    static string Read(Func<string, string> read, string method)
    {
        try { return read(method) ?? ""; } catch { return ""; }
    }

    void Loop()
    {
        Func<string, string> read = null;
        try { read = connect(); } catch { }
        while (true)
        {
            go.WaitOne();
            if (read != null)
            {
                string at = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff", CultureInfo.InvariantCulture);
                long t0 = Stopwatch.GetTimestamp();
                string fit = Read(read, "IsACFitForOC"), charge = Read(read, "GetPowerChargeMode");
                double ms = (Stopwatch.GetTimestamp() - t0) * 1000.0 / Stopwatch.Frequency;
                result = string.Join(",", fit, charge, at, ms.ToString("F1", CultureInfo.InvariantCulture));
            }
            done.Set();
        }
    }

    // 返回四列：ac_fit_oc, charge_mode, ec_sample_time, power_query_ms
    public string Sample(int waitMs)
    {
        if (busy) waitMs = 0;                         // 上次的还没查完，只看一眼，不再等
        else { busy = true; go.Set(); }
        if (!done.WaitOne(waitMs)) return Empty;
        busy = false;
        return result;
    }
}

static class EcHelper
{
    static ManagementObject First(string cls)
    {
        try
        {
            using (var s = new ManagementObjectSearcher(@"root\wmi", "SELECT * FROM " + cls))
                foreach (ManagementObject o in s.Get()) return o;
        }
        catch (ManagementException) { }              // 不是联想机型就没有这些类
        return null;
    }

    static string Call(ManagementObject o, string method, string arg, byte id, string result)
    {
        try
        {
            ManagementBaseObject input = null;
            if (arg != null) { input = o.GetMethodParameters(method); input[arg] = id; }
            using (var r = o.InvokeMethod(method, input, null)) return Convert.ToString(r[result]);
        }
        catch { return ""; }
    }

    static int Main(string[] a)
    {
        // 参数：主程序 pid、输出文件、停止事件名
        var parent = Process.GetProcessById(int.Parse(a[0]));
        using (var stop = EventWaitHandle.OpenExisting(a[2]))
        using (var fs = new FileStream(a[1], FileMode.Create, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete))
        using (var w = new StreamWriter(fs))
        {
            w.AutoFlush = true;
            var fan = First("LENOVO_FAN_METHOD");
            var zone = First("LENOVO_GAMEZONE_DATA");
            if (fan == null && zone == null) return 1;
            var power = new PowerSampler(() =>
            {
                var z = First("LENOVO_GAMEZONE_DATA");
                if (z == null) return null;
                return m => Call(z, m, null, 0, "Data");
            });
            while (!stop.WaitOne(1000) && !parent.HasExited)
            {
                long t0 = Stopwatch.GetTimestamp();
                string cpu = Call(fan, "Fan_GetCurrentSensorTemperature", "SensorID", 3, "CurrentSensorTemperature");
                string gpu = Call(fan, "Fan_GetCurrentSensorTemperature", "SensorID", 4, "CurrentSensorTemperature");
                string f0 = Call(fan, "Fan_GetCurrentFanSpeed", "FanID", 0, "CurrentFanSpeed");
                string f1 = Call(fan, "Fan_GetCurrentFanSpeed", "FanID", 1, "CurrentFanSpeed");
                string mode = Call(zone, "GetThermalMode", null, 0, "Data");
                string mv = "";
                try { using (var b = First("BatteryStatus")) mv = Convert.ToString(b["Voltage"]); } catch { }
                double ms = (Stopwatch.GetTimestamp() - t0) * 1000.0 / Stopwatch.Frequency;
                w.WriteLine(string.Join(",", cpu, gpu, f0, f1, mode, mv,
                    ms.ToString("F1", CultureInfo.InvariantCulture), power.Sample(300)));
            }
        }
        return 0;
    }
}
