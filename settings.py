"""读取 config.toml，并定义各处共用的路径。"""
import re
import shutil
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
LOG = ROOT / "kale.log"
CONFIG = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8-sig"))
GAMES = CONFIG["games"]                              # 短名 -> {name, exe}
for _id in GAMES:
    if not re.fullmatch(r"[a-z0-9-]+", _id):
        raise ValueError(f"config.toml 里的游戏短名只能用小写字母、数字和连字符：{_id}")


def game_name(game_id):
    return GAMES.get(game_id, {}).get("name", game_id or "未标记")


def find_presentmon():
    path = CONFIG["tools"]["presentmon"]
    if path:
        return path if Path(path).exists() else None
    folder = Path(r"C:\Program Files\Intel\PresentMon\PresentMonConsoleApplication")
    version = lambda p: [int(n) for n in re.findall(r"\d+", p.stem)]
    found = sorted(folder.glob("PresentMon-*-x64.exe"), key=version)
    return str(found[-1]) if found else shutil.which("PresentMon")
