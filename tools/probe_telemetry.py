#!/usr/bin/env python
"""实时打印 ETS2 / ATS 遥测字段的 CLI。

前提：游戏在跑，并且 ``vendor/scs-telemetry.dll`` 已经放到
``<ETS2>/bin/win_x64/plugins/`` 里（插件负责创建 ``Local\\SCSTelemetry``）。

用法::

    python tools/probe_telemetry.py                # 每 0.5s 刷一屏，Ctrl+C 退出
    python tools/probe_telemetry.py --once         # 只读一次
    python tools/probe_telemetry.py -n 20 -i 0.1   # 读 20 次，间隔 0.1s
    python tools/probe_telemetry.py --json         # 每次输出一行 JSON（便于 tee/分析）
    python tools/probe_telemetry.py --all          # 打印全部字段（默认表格只挑常用的）
    python tools/probe_telemetry.py --raw          # 打印原始共享内存 hexdump 片段
    python tools/probe_telemetry.py --offsets      # 打印字段偏移表后退出

退出码：读到有效数据（ok=True）至少一次为 0，否则 1。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time

# 允许 ``python tools/probe_telemetry.py`` 从任意目录运行
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from plugin.telemetry import (  # noqa: E402
    DEFAULT_MAP_NAME,
    FIELD_OFFSETS,
    MAP_SIZE,
    TRAILER_FIELD_OFFSETS,
    TRAILER_ZONE_BASE,
    TRAILER_ZONE_SIZE,
    Snapshot,
    TelemetryReader,
)

# 默认表格：(Snapshot 字段, 列名, 格式串, 单位, 列宽)
_TABLE_FIELDS = [
    ("ok", "ok", "{}", "", 3),
    ("paused", "paused", "{}", "", 6),
    ("game", "game", "{}", "", 4),
    ("speed_kmh", "speed", "{:.1f}", "km/h", 8),
    ("speed_limit_kmh", "limit", "{:.1f}", "km/h", 8),
    ("engine_rpm", "rpm", "{:.0f}", "", 5),
    ("gear", "gear", "{}", "", 4),
    ("throttle", "thr", "{:.2f}", "", 5),
    ("brake", "brk", "{:.2f}", "", 5),
    ("steer", "steer", "{:+.2f}", "", 6),
    ("accel_long", "a.long", "{:+.2f}", "", 7),
    ("accel_lat", "a.lat", "{:+.2f}", "", 7),
    ("accel_vert", "a.vert", "{:+.2f}", "", 7),
    ("on_job", "on_job", "{}", "", 6),
    ("park_brake", "park", "{}", "", 4),
    ("engine_on", "engine", "{}", "", 6),
    ("cruise_control", "cc", "{}", "", 3),
    ("beam_high", "high", "{}", "", 4),
    ("brake_light", "brklt", "{}", "", 5),
    ("hazard", "hazard", "{}", "", 6),
    ("blinker_left", "blinkL", "{}", "", 6),
    ("blinker_right", "blinkR", "{}", "", 6),
    ("wheels_on_ground", "wheels", "{}/16", "", 7),
    ("fuel", "fuel", "{:.1f}", "", 6),
    ("fuel_capacity", "cap", "{:.0f}", "", 5),
    ("cargo_damage", "cargoDmg", "{:.3f}", "", 9),
    ("trailer_cargo_damage", "trlDmg", "{:.3f}", "", 7),
    ("odometer_km", "odo", "{:.0f}", "", 8),
]


def _fmt_bool(value: object) -> str:
    return "1" if value else "0"


def _snapshot_to_dict(snap: Snapshot) -> dict:
    data = {}
    for field in dataclasses.fields(Snapshot):
        value = getattr(snap, field.name)
        if isinstance(value, tuple):
            value = list(value)
        data[field.name] = value
    data["game_name"] = snap.game_name
    return data


def _print_header() -> None:
    cells = []
    for _name, label, _fmt, unit, width in _TABLE_FIELDS:
        text = label if not unit else "%s %s" % (label, unit)
        cells.append(text.ljust(width))
    print("  ".join(cells))


def _print_row(snap: Snapshot) -> None:
    cells = []
    for name, _label, fmt, _unit, width in _TABLE_FIELDS:
        value = getattr(snap, name)
        if isinstance(value, bool):
            text = _fmt_bool(value)
        else:
            try:
                text = fmt.format(value)
            except (ValueError, TypeError):
                text = str(value)
        cells.append(text.ljust(width))
    print("  ".join(cells))


def _print_all(snap: Snapshot) -> None:
    width = max(len(f.name) for f in dataclasses.fields(Snapshot))
    for field in dataclasses.fields(Snapshot):
        value = getattr(snap, field.name)
        print("  %-*s = %r" % (width, field.name, value))
    print("  %-*s = %s" % (width, "game_name", snap.game_name))


def _print_offsets() -> None:
    print("# CONTRACT §2.1 字段偏移（reader 实际使用的表）")
    print("%-28s %8s" % ("field", "offset"))
    print("-" * 38)
    for name, offset in sorted(FIELD_OFFSETS.items(), key=lambda kv: (kv[1], kv[0])):
        print("%-28s %8d" % (name, offset))
    print()
    print("# CONTRACT §2.2 挂车区（基址 %d，每挂车 %d 字节）"
          % (TRAILER_ZONE_BASE, TRAILER_ZONE_SIZE))
    for name, offset in sorted(TRAILER_FIELD_OFFSETS.items(), key=lambda kv: kv[1]):
        print("%-28s 基址+%-6d 绝对 %-6d"
              % ("trailer[n]." + name, offset, TRAILER_ZONE_BASE + offset))
    print()
    print("映射大小 %d 字节；10 个挂车尾部 %d"
          % (MAP_SIZE, TRAILER_ZONE_BASE + TRAILER_ZONE_SIZE * 10))


def _print_raw(reader: TelemetryReader) -> None:
    """打印原始字节。只挑有内容的区域，避免整屏 0。"""
    raw = reader.read_raw()
    if raw is None:
        print("（读不到原始字节：%s）" % (reader.last_error or "unknown"))
        return
    print("raw: %d bytes" % len(raw))
    # (标签, 起址, 宽度) —— 起址都锚在真实字段上
    regions = [
        ("header sdk/paused/time", 0, 16),
        ("gear/gearDashboard", FIELD_OFFSETS["gear"], 8),
        ("speed..clutch", FIELD_OFFSETS["speed"], 24),
        ("bools park..hazard", FIELD_OFFSETS["parkBrake"], 24),
        ("wheelOnGround[16]", FIELD_OFFSETS["truck_wheelOnGround"], 16),
        ("accel long/lat/vert", FIELD_OFFSETS["accelerationX"], 12),
        ("truckBrand", FIELD_OFFSETS["truckBrand"], 16),
        ("cargo", FIELD_OFFSETS["cargo"], 16),
        ("citySrc", FIELD_OFFSETS["citySrc"], 16),
        ("money", FIELD_OFFSETS["jobIncome"], 8),
        ("fineAmount", FIELD_OFFSETS["fineAmount"], 16),
        ("events onJob..refuel", FIELD_OFFSETS["onJob"], 9),
        ("trailer0 cargoDamage..wearBody",
         TRAILER_ZONE_BASE + TRAILER_FIELD_OFFSETS["cargoDamage"], 16),
    ]
    for label, base, width in regions:
        if base >= len(raw):
            continue
        chunk = raw[base:base + width]
        hexes = " ".join("%02x" % b for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        print("  %-36s %06d  %-*s |%-*s|"
              % (label, base, width * 3 - 1, hexes, width, ascii_part))


def _emit(snap: Snapshot, args: argparse.Namespace, reader: TelemetryReader) -> None:
    if args.json:
        print(json.dumps(_snapshot_to_dict(snap), ensure_ascii=False))
        return
    if args.all:
        _print_all(snap)
    else:
        _print_row(snap)
    if args.raw:
        _print_raw(reader)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe_telemetry",
        description="实时打印 ETS2/ATS 共享内存遥测（Local\\SCSTelemetry）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-i", "--interval", type=float, default=0.5,
                        help="轮询间隔（秒）")
    parser.add_argument("-n", "--count", type=int, default=0,
                        help="读取次数，0 = 无限")
    parser.add_argument("--once", action="store_true", help="只读一次（等价 -n 1）")
    parser.add_argument("--json", action="store_true", help="每次输出一行 JSON")
    parser.add_argument("--all", action="store_true", help="打印全部 Snapshot 字段")
    parser.add_argument("--raw", action="store_true", help="附带打印原始字节 hexdump")
    parser.add_argument("--offsets", action="store_true", help="打印字段偏移表后退出")
    parser.add_argument("--map-name", default=DEFAULT_MAP_NAME,
                        help="共享内存对象名")
    parser.add_argument("--size", type=int, default=MAP_SIZE, help="映射大小（字节）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.offsets:
        _print_offsets()
        return 0
    if args.once:
        args.count = 1

    reader = TelemetryReader(map_name=args.map_name, size=args.size)
    saw_ok = False
    reads = 0
    try:
        if not args.json:
            _print_header()
        while True:
            snap = reader.read()
            _emit(snap, args, reader)
            if snap.ok:
                saw_ok = True
            reads += 1
            if args.count and reads >= args.count:
                break
            if args.interval > 0:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        if not args.json:
            print("\n已中断。", file=sys.stderr)
    finally:
        reader.close()

    if not saw_ok:
        if not args.json:
            msg = reader.last_error or "共享内存不可用"
            print(
                "\n没读到有效数据（%s）。\n"
                "  检查：1) 游戏是否在跑 2) 插件 DLL 是否装到 "
                "<ETS2>/bin/win_x64/plugins/ 3) 是否在驾驶中（菜单里 sdkActive 可能为 0）"
                % msg,
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
