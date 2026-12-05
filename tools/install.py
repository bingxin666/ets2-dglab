"""安装 / 卸载：把遥测 DLL 放进 ETS2，把插件放进 DGHub。

    python tools/install.py status      # 只看装没装
    python tools/install.py install      # 两样都装
    python tools/install.py install --telemetry-only
    python tools/install.py install --plugin-only
    python tools/install.py uninstall    # 两样都撤

为什么需要遥测 DLL：
    ETS2 官方只提供 SDK 头文件，游戏本身不写共享内存。必须有第三方插件
    scs-telemetry.dll 放在 bin/win_x64/plugins/ 下，游戏才会加载它并开始
    往 Local\\SCSTelemetry 写数据。这个 DLL 已 vendor 在 vendor/ 下
    （MIT，来自 truckermudgeon/scs-sdk-plugin v1.12.1）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR_DLL = ROOT / "vendor" / "scs-telemetry.dll"
PLUGIN_SRC = ROOT / "plugin"

#: 拷贝到 DGHub 的东西。只带运行必需的，测试和工具不进去。
PLUGIN_FILES = ("main.py", "schemes.py", "telemetry.py", "dghub_client.py", "manifest.json")

#: ETS2 可能的安装位置（按常见顺序探测）
ETS2_CANDIDATES = (
    r"D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2",
    r"C:\Program Files (x86)\Steam\steamapps\common\Euro Truck Simulator 2",
    r"E:\SteamLibrary\steamapps\common\Euro Truck Simulator 2",
)


def find_ets2() -> Path | None:
    """按候选路径 + 环境变量找 ETS2 安装目录。"""
    env = os.environ.get("ETS2_DIR")
    if env:
        p = Path(env)
        if (p / "bin" / "win_x64").is_dir():
            return p
    for cand in ETS2_CANDIDATES:
        p = Path(cand)
        if (p / "bin" / "win_x64" / "eurotrucks2.exe").is_file():
            return p
    return None


def find_dghub() -> Path | None:
    """找 DGHub 安装目录。"""
    env = os.environ.get("DGHUB_DIR")
    if env and (Path(env) / "DGLab-Console.exe").is_file():
        return Path(env)
    cand = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DGHub"
    if (cand / "DGLab-Console.exe").is_file():
        return cand
    return None


def ets2_plugins_dir(ets2: Path) -> Path:
    return ets2 / "bin" / "win_x64" / "plugins"


def approx(path: Path) -> str:
    """把绝对路径缩写显示，避免刷屏。"""
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------
def do_status() -> int:
    ok = True

    ets2 = find_ets2()
    if ets2 is None:
        print("  ETS2          : 未找到（可用 ETS2_DIR 环境变量指定）")
        ok = False
    else:
        dll = ets2_plugins_dir(ets2) / "scs-telemetry.dll"
        state = "已装" if dll.is_file() else "未装"
        print(f"  ETS2          : {approx(ets2)}")
        print(f"  遥测 DLL      : {state}  {approx(dll)}")
        ok = ok and dll.is_file()

    dghub = find_dghub()
    if dghub is None:
        print("  DGHub         : 未找到（可用 DGHUB_DIR 环境变量指定）")
        ok = False
    else:
        target = dghub / "plugins" / "ets2_dglab"
        state = "已装" if (target / "manifest.json").is_file() else "未装"
        print(f"  DGHub         : {approx(dghub)}")
        print(f"  插件          : {state}  {approx(target)}")
        ok = ok and (target / "manifest.json").is_file()

        cfg = dghub / "config.json"
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                enabled = data.get("plugins", {}).get("ets2_dglab", {}).get("enabled")
                print(f"  插件已启用    : {'是' if enabled else '否（去面板打开）'}")
            except (json.JSONDecodeError, OSError):
                pass

    print()
    print("  状态：两样都装好了" if ok else "  状态：还缺东西，跑 install")
    return 0 if ok else 1


def do_install(telemetry: bool, plugin: bool) -> int:
    rc = 0

    if telemetry:
        ets2 = find_ets2()
        if ets2 is None:
            print("FAIL  找不到 ETS2 安装目录")
            print("      用环境变量指定：set ETS2_DIR=D:\\...\\Euro Truck Simulator 2")
            rc = 1
        elif not VENDOR_DLL.is_file():
            print(f"FAIL  缺少 {VENDOR_DLL}")
            rc = 1
        else:
            dest_dir = ets2_plugins_dir(ets2)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / "scs-telemetry.dll"
            if dest.is_file() and dest.read_bytes() == VENDOR_DLL.read_bytes():
                print(f"OK    遥测 DLL 已是最新：{approx(dest)}")
            else:
                shutil.copy2(VENDOR_DLL, dest)
                print(f"OK    遥测 DLL -> {approx(dest)}")

    if plugin:
        dghub = find_dghub()
        if dghub is None:
            print("FAIL  找不到 DGHub 安装目录")
            print("      用环境变量指定：set DGHUB_DIR=%LOCALAPPDATA%\\Programs\\DGHub")
            rc = 1
        else:
            target = dghub / "plugins" / "ets2_dglab"
            target.mkdir(parents=True, exist_ok=True)
            missing = []
            for name in PLUGIN_FILES:
                src = PLUGIN_SRC / name
                if not src.is_file():
                    missing.append(name)
                    continue
                shutil.copy2(src, target / name)
            if missing:
                print(f"FAIL  插件源文件缺失：{missing}")
                rc = 1
            else:
                print(f"OK    插件 -> {approx(target)}")
                print("      打开 DGHub → 插件中心 → 外部插件 → 启用「欧卡2 x DG-LAB」")

    print()
    if rc == 0:
        print("下一步：")
        if telemetry:
            print("  1. 重启 ETS2（插件只在启动时加载）")
        print("  2. DGHub 里启用本插件，进游戏接个任务")
        print("  3. 想看原始遥测：python tools/probe_telemetry.py")
    return rc


def do_uninstall() -> int:
    ets2 = find_ets2()
    if ets2:
        dll = ets2_plugins_dir(ets2) / "scs-telemetry.dll"
        if dll.is_file():
            dll.unlink()
            print(f"OK    已移除 {approx(dll)}")
        else:
            print("      遥测 DLL 本来就没装")

    dghub = find_dghub()
    if dghub:
        target = dghub / "plugins" / "ets2_dglab"
        if target.is_dir():
            shutil.rmtree(target)
            print(f"OK    已移除 {approx(target)}")
        else:
            print("      插件本来就没装")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="安装 ETS2 x DG-LAB 联动")
    ap.add_argument("action", choices=("status", "install", "uninstall"))
    ap.add_argument("--telemetry-only", action="store_true")
    ap.add_argument("--plugin-only", action="store_true")
    args = ap.parse_args(argv)

    if args.action == "status":
        return do_status()
    if args.action == "uninstall":
        return do_uninstall()

    telemetry = not args.plugin_only
    plugin = not args.telemetry_only
    return do_install(telemetry, plugin)


if __name__ == "__main__":
    raise SystemExit(main())
