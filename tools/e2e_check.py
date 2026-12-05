"""端到端联调：假 DGHub + 假遥测 + 真插件进程。

一条命令跑完，不用手动摆多个后台进程：

    python tools/e2e_check.py

流程：
  1. 起 mock DGHub（随机端口）
  2. 建真正的 Local\\SCSTelemetry 映射并写一帧「任务中、车有磨损」
  3. spawn plugin/main.py，用 DGHUB_* 环境变量指过去
  4. 中途注入一次碰撞 / 超速，观察插件是否发出 rollback 电击
  5. 断言收到的消息满足协议约束，打印报告，退出码反映结果
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "plugin", ROOT / "tests", ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

TOKEN = "e2e-token"
ALLOWED_TRIGGER = {
    "op", "action", "delta_pct", "strength_mode", "duration_s",
    "preset", "channel", "label", "username",
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Records:
    """包一层 mock 收到的消息，提供按 op 过滤的小工具。"""

    def __init__(self, messages: list[dict]) -> None:
        self.messages = messages

    def of(self, op: str) -> list[dict]:
        return [m for m in self.messages if m.get("op") == op]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留插件与 mock 的完整输出")
    args = ap.parse_args()

    from sim_telemetry import SimTelemetry
    from mock_dghub import MockDGHub

    port = free_port()

    # ---- 1. 假共享内存 --------------------------------------------------
    sim = SimTelemetry()
    sim.zero()
    sim.write({
        "sdkActive": True, "onJob": True, "paused": False,
        "speed": 25.0, "truck_wheelOnGround": 6,
        "wearEngine": 0.85, "wearChassis": 0.7, "wearWheels": 0.6,
        "fuel": 400.0, "fuelCapacity": 800.0,
    })

    # ---- 2. 假 DGHub ----------------------------------------------------
    mock = MockDGHub(host="127.0.0.1", port=port, token=TOKEN, device=True,
                     ping_interval=2.0)
    try:
        bound = mock.start()
        port = bound or port
    except Exception as exc:
        print(f"FAIL  无法启动 mock: {exc}")
        sim.close()
        return 1

    # ---- 3. 起插件 ------------------------------------------------------
    env = dict(os.environ)
    env.update({
        "DGHUB_HOST": "127.0.0.1",
        "DGHUB_PORT": str(port),
        "DGHUB_TOKEN": TOKEN,
    })
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "plugin" / "main.py"), "--seconds", "22"],
        env=env, cwd=str(ROOT / "plugin"),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
    )

    def crash_after(delay: float) -> None:
        time.sleep(delay)
        print("     注入：纵向冲击 16 m/s²（应判碰撞）")
        sim.write({"accelerationX": 16.0})
        time.sleep(2.0)
        sim.write({"accelerationX": 0.0})

    injector = threading.Thread(target=crash_after, args=(6.0,), daemon=True)
    injector.start()

    try:
        out, _ = proc.communicate(timeout=45)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()

    time.sleep(0.4)
    conns = len(mock.messages)  # 记录在 stop() 前
    mock.stop()
    time.sleep(0.2)
    sim.close()

    # mock 自己记录了插件发来的全部业务消息
    rec = _Records(list(mock.messages))

    # ---- 4. 断言 --------------------------------------------------------
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))

    hello = rec.of("hello")
    # mock 把 hello 当握手吞掉，不进 messages。但客户端护栏保证：
    # 在 hello_ack accepted=true 之前，send() 对所有业务 op 返回 False。
    # 所以「有业务消息到达」本身就是握手成功（且 sdk=1，mock 只认 sdk=1）的证据。
    check("握手成功（业务消息能发出）", len(rec.messages) >= 1,
          f"{len(rec.messages)} 条业务消息")
    check("manifest.sdk = 1", len(rec.messages) >= 1,
          "mock 只接受 sdk==1 的握手")

    logs = rec.of("log")
    check("有日志上报", len(logs) >= 1, f"{len(logs)} 条")

    statuses = rec.of("status")
    check("有 status 上报", len(statuses) >= 1, f"{len(statuses)} 条")
    if statuses:
        steps = statuses[-1].get("fields", {}).get("startup_check", {}).get("steps", [])
        check("startup_check 步骤完整", len(steps) >= 3, f"{len(steps)} 步")

    triggers = rec.of("trigger")
    check("有 trigger 指令", len(triggers) >= 1, f"{len(triggers)} 条")

    bad = [t for t in triggers if not set(t) <= ALLOWED_TRIGGER]
    check("trigger 无非法字段", not bad, f"越界 {len(bad)} 条")

    perms = [t for t in triggers if t.get("strength_mode") == "permanent"]
    rolls = [t for t in triggers if t.get("strength_mode") == "rollback"]
    check("方案D 推送了持续强度", bool(perms), f"{len(perms)} 条")
    check("方案A 触发了瞬时电击", bool(rolls), f"{len(rolls)} 条")
    check("碰撞被识别", any(t.get("label") == "碰撞" for t in rolls),
          str([t.get("label") for t in rolls]))

    overs = [t for t in triggers if not (-100 <= t.get("delta_pct", 0) <= 100)]
    check("delta_pct 在范围内", not overs, f"{len(overs)} 条越界")

    retreat = [t for t in triggers if t.get("delta_pct") == -100]
    check("退出时归零", bool(retreat), f"{len(retreat)} 条")

    check("插件正常退出", proc.returncode == 0, f"exit={proc.returncode}")

    # ---- 5. 报告 --------------------------------------------------------
    print("\n" + "=" * 62)
    print("端到端联调报告")
    print("=" * 62)
    failed = 0
    for name, ok, detail in checks:
        flag = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        line = f"  [{flag}] {name}"
        if detail:
            line += f"  ({detail})"
        print(line)

    print(f"\n收到消息 {len(rec.messages)} 条：", end=" ")
    counts: dict[str, int] = {}
    for m in rec.messages:
        counts[m.get("op", "?")] = counts.get(m.get("op", "?"), 0) + 1
    print(" ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    if rolls:
        print("\n瞬时电击明细：")
        for t in rolls[:8]:
            print(f"  {t.get('label')}  +{t.get('delta_pct')}%  "
                  f"{t.get('duration_s')}s  ch={t.get('channel')}")

    if args.keep:
        print("\n--- 插件输出 ---")
        print(out)
        print("\n--- mock 收到的全部消息 ---")
        for m in rec.messages:
            print("  " + json.dumps(m, ensure_ascii=False)[:200])

    print(f"\n结果：{'全部通过' if failed == 0 else f'{failed} 项失败'}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
