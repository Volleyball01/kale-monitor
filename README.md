<img src="assets/icon.svg" width="96" align="right" alt="">

# 🥬 卡了监测 · kale-monitor

“卡了兄弟，卡了”<br>
“输了就是卡了，懂你意思🤓”<br>
“别叫，真卡了，等我查一下”

一个蹲在后台的 Windows 游戏卡顿记录器。游戏突然卡一下，它就把前后的逐帧、供电、温度和网络数据存下来。<br>
敲一句 `kale why`，看看刚才更可能是谁的锅。

不提帧，不注入游戏，只负责查。

[English](#english)

输出长这样（示例，数据是编的）：

```text
> kale why 21:35
真卡了，没骗你。

CS2  2026-01-10
21:35:08  最长 310 毫秒  供电
  - 显卡收到主板的供电制动，累计 2.5 秒；CPU 同时降到基础频率的 20%
  - 其他程序占了约 3 个核心（browser.exe），整体 CPU 70%
```

## 为什么写它

有的卡顿就那么一下，系统日志里什么都没有，人们多半先怪网。可有时不是网，也不是游戏：主板让显卡和 CPU 一起急刹车，速度掉到平时的零头，过一会儿又恢复。不在当时录下来，事后根本看不出来。

## 开始用

需要 Windows 11、[Python 3.11 以上](https://www.python.org/downloads/)和 [Intel PresentMon](https://github.com/GameTechDev/PresentMon/releases)。不用装别的 Python 包。

当前用户要在 `Performance Log Users` 组里，否则录不到逐帧数据。用管理员 PowerShell 运行下面这句，然后注销再登录：

```powershell
Add-LocalGroupMember -SID S-1-5-32-559 -Member $env:USERNAME
```

在本文件夹打开 PowerShell：

```powershell
.\kale start          # 在后台开始监测
.\kale status
.\kale stop
.\kale test           # 用编出来的数据演示一遍输出，不碰真实记录
```

`kale test` 只说明判断和显示正常，不说明这台电脑能录到逐帧数据；要确认录制，还是开一把游戏试试。

想在任何位置直接敲 `kale`，就把本文件夹加进 PATH。想开机自动运行，按 `Win+R` 输入 `shell:startup`，在里面建一个快捷方式，目标填 `pythonw "<本文件夹>\kale.py" run`。

**请在开游戏之前就让它运行。** 有的反作弊启动后不允许新开录制，所以它会提前待命。

## 卡了之后

```powershell
.\kale why            # 最近一次卡顿
.\kale why 21:35      # 大概这个时间的那次
.\kale report         # 最近一次玩的那天，总共卡了多少、分别像什么原因
.\kale report --date 2026-01-10 --all
```

卡顿后要等大约 20 秒，数据才会存好。

| 结果 | 依据 |
|---|---|
| 供电 | 显卡驱动报告了主板发来的供电制动，或者电源在插电和电池之间切换 |
| 过热 | 显卡驱动报告了温度限速 |
| 降速，触发原因不明 | CPU 突然掉到很低，但没有上面两种信号 |
| 疑似加载 | 卡的同时，游戏在大量读盘 |
| 疑似后台占用 | 卡的同时，其他程序占满 3 个以上核心 |
| 原因不明 | 证据不足，暂不甩锅 |

“疑似”只说明两件事同时发生，不代表一定是它造成的。判断标准来自少量实际数据，换一台电脑可能要调整。供电制动也只说明主板踩了刹车，分不清是适配器、插头还是主板的问题。

## 给 Agent 用

六十多项数据，人看着头大，Agent 正好用得上。让它打开本文件夹，然后把这句发给它：

```text
刚才打游戏卡了一下，大概是 21:35。先读 AGENTS.md，再翻一下录到的数据，用人话告诉我更可能是谁的锅。证据不够就直说，别硬猜。
```

每列什么意思、按什么顺序查、哪些话不能说死，都写在 [AGENTS.md](AGENTS.md) 里。kale 自己不上传数据；如果你用的是联网的 Agent，它读到的内容会发给对应的 AI 服务。

## 支持哪些游戏

默认名单有五款。要加别的，在 [config.toml](config.toml) 里加三行。

| 游戏 | 情况 |
|---|---|
| 卡拉彼丘 | 实测可用 |
| Combat Master | 新版待实测 |
| CS2、三角洲行动、Apex | 用 PresentMon 录到过逐帧数据，没用本工具测过 |

它只读系统计数器、显卡驱动和 Windows 的帧事件，不打开游戏进程、不读游戏内存。但我没有找到各家反作弊对这类工具的正式说明，不能保证零风险。

显卡的功率、温度和限速数据只支持 NVIDIA。其他显卡仍有逐帧、CPU、读盘和网络数据，但看不到供电制动。

<details>
<summary>部分联想游戏本：再加上 CPU 温度和风扇</summary>

靠联想自带的系统接口读取，没有测试过各个机型，读不到就留空。先编译：

```powershell
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize /r:System.Management.dll /out:lenovo_helper.exe lenovo_helper.cs
```

它需要管理员权限。为了不在打游戏时弹窗，只有 UAC 设为“从不通知”时才会启动。**不建议为了这个去改 UAC**，不启动它，其他功能照常。

</details>

## 数据

都在 `data` 文件夹里，不上传。默认保留 14 天、最多 200 MB。

- `*_每秒.csv`：每秒一行汇总
- `*_卡顿.csv.gz`：卡顿前后各约 15 秒的逐帧数据
- `*_卡顿_高频.csv.gz`：同一段时间，每 0.1 秒的频率、功率和限速计数

监测数据可能包含游戏运行时间及占用 CPU 较高的后台进程名称。向他人分享日志或诊断数据前，请注意检查其中的个人信息。

唯一的联网动作是每 2 秒 ping 一次 1.1.1.1，用来看网络稳不稳，可以在配置里关掉。这不是游戏里显示的 ping。

## 想查得更深

[Stuttometer](https://github.com/xdr0p/stuttometer) 能查驱动、着色器编译等更多软件原因。[CapFrameX](https://github.com/CXWorld/CapFrameX) 适合跑分和对比帧数。

## English

Named after "kǎ le" (卡了), what Chinese gamers yell when a game stutters. It also happens to be a vegetable.

kale-monitor waits in the background on Windows. When a game hitches, it saves about 15 seconds of data on each side: every frame time, plus CPU and GPU clocks, power, throttling signals, disk reads, background load and ping. `kale why` then shows what else was going wrong at that moment, or tells you the evidence isn't there.

It was written to catch hitches that leave nothing in the system logs, such as the motherboard briefly slamming the brakes on the CPU and GPU. Command output is in Chinese. NVIDIA GPUs only for power and throttling data. It doesn't boost FPS.

Sixty-odd columns are a lot for a human, so hand them to your AI agent. Open this folder with it and ask: "My game just stuttered at around 21:35. Read AGENTS.md, check the recorded data, and tell me what most likely caused it. If the evidence isn't there, say so." The guide is in Chinese, but the agent can answer in your language. kale-monitor never uploads your data; a cloud-based agent will send what it reads to its AI provider.

Needs Windows 11, Python 3.11+ and [Intel PresentMon](https://github.com/GameTechDev/PresentMon/releases); your user must be in the `Performance Log Users` group. Run `.\kale start` before launching the game.

*No vegetables were harmed. No game memory was touched.*

## License

[MIT](LICENSE)
