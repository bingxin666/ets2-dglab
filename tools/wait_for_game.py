"""等 ETS2 重启后验证遥测链路是否真的打通。

用途：装完 DLL 后游戏还没重启，这个脚本会轮询共享内存，
      一旦游戏重新加载插件并写出数据，就打印第一帧真实遥测。

    python tools/wait_for_game.py            # 最多等 10 分钟
    python tools/wait_for_game.py --timeout 1800
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugin"))

from telemetry import TelemetryReader  # noqa: E402


FIELDS = (
    ("speed_kmh", "速度 km/h", "{:.1f}"),
    ("speed_limit_kmh", "限速 km/h", "{:.1f}"),
    ("engine_rpm", "转速", "{:.0f}"),
    ("gear", "档位", "{:d}"),
    ("throttle", "油门", "{:.2f}"),
    ("brake", "刹车", "{:.2f}"),
    ("on_job", "任务中", "{}"),
    ("wear_engine", "发动机磨损", "{:.2f}"),
    ("cargo_damage", "货损", "{:.3f}"),
    ("truck_brand", "品牌", "{}"),
)


def show(snap) -> None:
    print("\n" + "=" * 56)
    print("遥测已连通！插件 DLL 加载成功。")
    print("=" * 56)
    print(f"  游戏            : {'ETS2' if snap.game == 1 else 'ATS' if snap.game == 2 else '?'}")
    print(f"  游戏版本        : {snap.game_version[0]}.{snap.game_version[1]}")
    print(f"  插件版本        : {snap.telemetry_revision}")
    print(f"  暂停            : {snap.paused}")
    for attr, label, fmt in FIELDS:
        val = getattr(snap, attr, None)
        try:
            shown = fmt.format(val)
        except (ValueError, TypeError):
            shown = str(val)
        print(f"  {label:<14}: {shown}")
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=600.0,
                    help="最多等多少秒（默认 600）")
    ap.add_argument("--interval", type=float, default=1.0)
    args = ap.parse_args(argv)

    reader = TelemetryReader()
    deadline = time.time() + args.timeout
    waited = 0.0
    ticked = 0

    print("等待 ETS2 写出遥测…（重启游戏，进入世界后会自动检测到）")
    print("按 Ctrl+C 取消\n")

    try:
        while time.time() < deadline:
            if not reader.available:
                reader.open()
            snap = reader.read()
            if snap.ok:
                show(snap)
                return 0

            waited += args.interval
            if ticked % 10 == 0:
                mm, ss = divmod(int(waited), 60)
                print(f"  [{mm:02d}:{ss:02d}] 还没数据（映射"
                      f"{'存在但未激活' if reader.available else '不存在'}）…")
            ticked += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n已取消")
        return 130
    finally:
        reader.close()

    print("\n超时。排查顺序：")
    print("  1. DLL 在不在   <ETS2>/bin/win_x64/plugins/scs-telemetry.dll")
    print("  2. 游戏重启过没  插件只在游戏启动时加载一次")
    print("  3. 在看 game.log.txt  搜 'plugin' 看有没有加载失败")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
