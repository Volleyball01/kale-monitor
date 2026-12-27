// 联想游戏本小助手（可选，需要管理员权限）：每秒只读一次温度、风扇、性能模式和电池电压。
// 只调用 Get 类方法，不改任何设置。主程序退出或发出停止事件时自动退出。
// 编译：csc /target:winexe /platform:x64 /optimize /r:System.Management.dll /out:lenovo_helper.exe lenovo_helper.cs
using System;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Threading;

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
                    ms.ToString("F1", System.Globalization.CultureInfo.InvariantCulture)));
            }
        }
        return 0;
    }
}
