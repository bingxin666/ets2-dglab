"""欧卡2 x DG-LAB —— DGHub 外部插件入口。

由 DGHub 主程序 spawn，环境变量提供 host/port/token，工作目录固定为插件根目录。

主循环（同步、20Hz）：

    telemetry.read()  ->  Snapshot
    SchemeEngine.on_snapshot(snap)  ->  [Command]
    DGHubClient.send(cmd.payload)

另外每 1 秒通过 ``op:status`` 汇报运行态，供 DGHub 的「启动检查」和悬浮窗使用。

直接运行（调试，不起 DGHub）::

    python plugin/main.py --dry-run          # 只读遥测、打印指令，不发网络
    python plugin/main.py                    # 走 DGHUB_* 环境变量连真 DGHub
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from schemes import Command, SchemeEngine, Settings  # noqa: E402

try:
    from dghub_client import DGHubClient
except Exception:  # pragma: no cover - 调试期允许缺件
    DGHubClient = None  # type: ignore[assignment]

try:
    from telemetry import TelemetryReader
except Exception:  # pragma: no cover
    TelemetryReader = None  # type: ignore[assignment]


MANIFEST_PATH = _HERE / "manifest.json"
STATUS_INTERVAL_S = 1.0
TICK_INTERVAL_S = 0.05

#: 遥测连续这么久读不到，就在面板上标红
STALE_TELEMETRY_S = 3.0

#: startup_check 里合法的 state 值
_VALID_STATES = {"idle", "pending", "ok", "warn", "fail"}

#: 单条字符串字段的安全上限（DGHub 侧真实限制未实测，留足余量）
_MAX_TEXT = 200


def _clip(text: object, limit: int = _MAX_TEXT) -> str:
    """把任意值转成有界字符串。面板字段一律走这里，避免超长把整条 status 拖死。"""
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _build_startup_check(display: str, steps: list[dict]) -> dict:
    """构造**必然合法**的 startup_check。

    客户端护栏对畸形的 startup_check 会整条拒绝（宁可报错也不半发）。
    对一个安全相关的插件来说，那意味着状态面板永久空白 —— 危险。
    所以这里先自己收紧：非法 state 降级成 idle，缺字段补默认，超长截断。
    宁可显示得不精确，也不能让用户失去可观测性。
    """
    clean: list[dict] = []
    for step in steps:
        key = _clip(step.get("key") or "step")
        title = _clip(step.get("title") or key, 60)
        state = step.get("state")
        if state not in _VALID_STATES:
            state = "idle"
        item = {
            "key": key,
            "title": title,
            "state": state,
            "detail": _clip(step.get("detail") or "", 160),
        }
        hint = step.get("hint")
        if hint:
            item["hint"] = _clip(hint, 160)
        clean.append(item)

    return {"title": _clip(display or "欧卡2 联机自检", 60), "steps": clean}


def load_manifest() -> dict:
    with open(MANIFEST_PATH, encoding="utf-8") as fh:
        return json.load(fh)


class Plugin:
    """把遥测、方案引擎、DGHub 客户端串起来。"""

    def __init__(
        self,
        engine: SchemeEngine,
        reader: "TelemetryReader | None",
        client: "DGHubClient | None",
        dry_run: bool = False,
    ) -> None:
        self.engine = engine
        self.reader = reader
        self.client = client
        self.dry_run = dry_run

        self._stop = False
        self._last_status_at = 0.0
        self._last_snapshot_ok_at = 0.0
        self._frames = 0
        self._sent = 0
        self._recent: list[str] = []
        self._device: dict = {}
        self._superseded_warned = False

        # 边沿检测的上一状态，用于「只在变化时写日志」
        self._last_tele_ok: bool | None = None
        self._last_paused: bool = False
        self._last_on_job: bool = False

    # -- 生命周期 ---------------------------------------------------------
    def request_stop(self, reason: str = "") -> None:
        self._stop = True
        if reason:
            self.log("info", f"收到停止请求：{reason}")

    def run(self) -> int:
        if self.reader is not None:
            try:
                self.reader.open()
            except Exception as exc:
                self.log("warning", f"遥测打开失败（继续运行，会在面板报错）：{exc}")

        if self.client is not None and not self.dry_run:
            try:
                ok = self.client.connect()
            except Exception as exc:
                self.log("error", f"DGHub 连接异常：{exc}")
                return 2
            if not ok:
                self.log("error", "DGHub 握手失败，插件将退出")
                return 2
            self.log("info", f"已接入 DGHub（{self.engine.describe()}）")

        try:
            self._loop()
        finally:
            self._shutdown()
        return 0

    def _shutdown(self) -> None:
        """退出前把强度归零 —— 绝不能把强度留在设备上。"""
        try:
            for cmd in self.engine.retreat(reason="shutdown", force=True):
                self._dispatch(cmd)
        except Exception:
            pass
        try:
            if self.client is not None:
                self.client.close()
        except Exception:
            pass
        try:
            if self.reader is not None:
                self.reader.close()
        except Exception:
            pass

    # -- 主循环 -----------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop:
            tick_start = time.monotonic()
            try:
                self._tick(tick_start)
            except Exception:
                self.log("error", "tick 异常：" + traceback.format_exc(limit=3).replace("\n", " | "))

            # 客户端有心跳/收消息职责；poll 非阻塞地取一条
            if self.client is not None and not self.dry_run:
                msg = self.client.poll(0.0)
                if msg:
                    self._on_message(msg)

            elapsed = time.monotonic() - tick_start
            time.sleep(max(0.0, TICK_INTERVAL_S - elapsed))

    def _tick(self, now: float) -> None:
        self._frames += 1

        snap = None
        if self.reader is not None:
            snap = self.reader.read()
            if getattr(snap, "ok", False):
                self._last_snapshot_ok_at = now

        if snap is not None:
            self._log_transitions(snap, now)
            for cmd in self.engine.on_snapshot(snap, now):
                self._dispatch(cmd)

        if now - self._last_status_at >= STATUS_INTERVAL_S:
            self._last_status_at = now
            self._publish_status(snap, now)

    def _log_transitions(self, snap, now: float) -> None:
        """只在状态**变化**时写日志，不刷屏。

        这样你在 DGHub 面板看到的是「进任务了 / 出任务了 / 遥测断了」
        这种有意义的节点，而不是每秒一条心跳。

        dry-run 时也要走一遍 —— 调试期正是最需要看到这些状态的时候，
        ``log()`` 自己会把消息落到 stderr。
        """
        # 遥测可用性翻转
        tele_ok = bool(getattr(snap, "ok", False))
        if tele_ok != self._last_tele_ok:
            self._last_tele_ok = tele_ok
            if tele_ok:
                brand = getattr(snap, "truck_brand", "") or "未知车型"
                self.log("info", f"遥测已连通：{brand}")
            else:
                err = getattr(self.reader, "last_error", "") if self.reader else ""
                self.log("warning", f"遥测断开{('：' + err) if err else ''}")

        if not tele_ok:
            return

        # 暂停（菜单 / ESC）
        paused = bool(getattr(snap, "paused", False))
        if paused != self._last_paused:
            self._last_paused = paused
            self.log("info", "游戏已暂停，强度归零" if paused else "游戏已恢复")

        # 任务状态
        on_job = bool(getattr(snap, "on_job", False))
        if on_job != self._last_on_job:
            self._last_on_job = on_job
            if on_job:
                src = getattr(snap, "city_src", "") or "?"
                dst = getattr(snap, "city_dst", "") or "?"
                cargo = getattr(snap, "cargo_name", "") or "货物"
                self.log("info", f"接单：{src} → {dst}（{cargo}）")
            else:
                self.log("info", "已离开任务，强度归零")

    def _dispatch(self, cmd: Command) -> None:
        payload = cmd.payload
        if self.dry_run or self.client is None:
            print(f"[dry] {json.dumps(payload, ensure_ascii=False)}", flush=True)
            self._sent += 1
            return
        if self.client.send(payload):
            self._sent += 1
            self._recent.append(str(payload.get("label") or cmd.note or cmd.key))
            del self._recent[:-5]
            self._log_command(cmd)
        elif not self._superseded_warned:
            self._superseded_warned = True
            self.log("warning", "指令被客户端护栏拦下，检查字段是否越界")

    def _log_command(self, cmd: Command) -> None:
        """把每条真正发出的电击指令写进 DGHub 日志面板。"""
        payload = cmd.payload
        ch = payload.get("channel", "both")

        # 持续强度：set_strength 是绝对值，直接显示目标百分比
        if payload.get("op") == "set_strength":
            pct = payload.get("pct", 0)
            note = cmd.note or "持续强度"
            # 纯车况基线不记（每 2 秒一条会淹没面板），
            # 但状态型（速度/超速/离地/侧倾）值得记 —— 用户要确认它真的在工作。
            if not note.startswith("车况"):
                self.log("info", f"▲ {note} ch={ch}")
            return

        label = payload.get("label") or "未知"
        delta = payload.get("delta_pct", 0)

        if payload.get("strength_mode") == "rollback":
            dur = payload.get("duration_s", 0)
            preset = payload.get("preset")
            extra = f" 波形={preset}" if preset else ""
            self.log("info", f"⚡ {label} +{delta}% {dur:g}s ch={ch}{extra}")

    # -- 服务端消息 -------------------------------------------------------
    def _on_message(self, msg: dict) -> None:
        op = msg.get("op")

        if op == "config":
            data = msg.get("data") or {}
            self.engine.update_settings(Settings.from_config(data))
            self.log("info", f"配置已应用：{self.engine.describe()}")

        elif op == "config_changed":
            key = msg.get("key")
            value = msg.get("value")
            if key:
                # 局部更新：只改这一个键，其余沿用当前生效值
                data = self.engine.snapshot_settings()
                data[str(key)] = value
                self.engine.update_settings(Settings.from_config(data))
                self.log("info", f"配置变更 {key} -> {value}")

        elif op == "device_info":
            self._device = dict(msg)
            state = "已连接" if msg.get("connected") else "未连接"
            self.log("info", f"设备{state}：{msg.get('device_type') or '?'}")

        elif op == "stop":
            self.request_stop(str(msg.get("reason") or ""))

        elif op == "hello_ack":
            if not msg.get("accepted"):
                self.log("error", f"握手被拒：{msg.get('reason')}")
                self.request_stop("handshake-rejected")

    # -- 状态上报 ---------------------------------------------------------
    def _publish_status(self, snap, now: float) -> None:
        if self.client is None or self.dry_run:
            return

        tele_ok = snap is not None and getattr(snap, "ok", False)
        fresh = tele_ok and (now - self._last_snapshot_ok_at) < STALE_TELEMETRY_S
        on_job = bool(getattr(snap, "on_job", False)) if snap is not None else False
        paused = bool(getattr(snap, "paused", False)) if snap is not None else False

        if fresh:
            if paused:
                display = "游戏暂停"
            elif on_job:
                display = f"任务中 {getattr(snap, 'speed_kmh', 0):.0f} km/h"
            else:
                display = "未接任务"
        else:
            display = "等待 ETS2 遥测"

        steps = [
            {
                "key": "plugin",
                "title": "插件进程",
                "state": "ok",
                "detail": "已接入 DGHub",
            },
            {
                "key": "telemetry_plugin",
                "title": "ETS2 遥测插件",
                "state": "ok" if tele_ok else "fail",
                "detail": "共享内存可读" if tele_ok else "读不到 Local\\SCSTelemetry",
                "hint": "" if tele_ok else
                        "确认 scs-telemetry.dll 已放进 ETS2 的 bin/win_x64/plugins/ 后重启游戏",
            },
            {
                "key": "game",
                "title": "游戏状态",
                "state": "ok" if (fresh and not paused) else ("warn" if fresh else "pending"),
                "detail": display,
                "hint": "" if fresh else "启动游戏并进入世界后会自动更新",
            },
            {
                "key": "device",
                "title": "输出通道",
                "state": "ok" if self._device.get("connected") else "pending",
                "detail": (f"{self._device.get('device_type') or '?'} "
                           f"A≤{self._device.get('max_strength_a', '?')} "
                           f"B≤{self._device.get('max_strength_b', '?')}")
                          if self._device.get("connected") else "等待郊狼连接",
            },
        ]

        fields = {
            "display_status": _clip(display, 60),
            "startup_check": _build_startup_check(display, steps),
            "frames": int(self._frames),
            "sent": int(self._sent),
            "speed_kmh": round(float(getattr(snap, "speed_kmh", 0.0) or 0.0), 1) if snap else 0.0,
            "on_job": bool(on_job),
            "engine": _clip(self.engine.describe(), 120),
            "last": _clip(self.engine.last_reason or "", 40),
            "recent": [_clip(x, 24) for x in self._recent[-5:]],
        }
        # 超速诊断：把「限速有没有读到」「超了多少」直接摆到面板上。
        # 用户实测反馈「超速没触发」时，多半是这条路段的 speedLimit 为 0，
        # 这类问题没有可观测数据就没法自助排查。
        if snap is not None and self.engine.settings.a_overspeed:
            st = self.engine.settings
            raw_limit = float(getattr(snap, "speed_limit_kmh", 0.0) or 0.0)
            limit = raw_limit if raw_limit > 1.0 else float(st.overspeed_fallback_kmh)
            speed = float(getattr(snap, "speed_kmh", 0.0) or 0.0)
            if limit > 1.0:
                over = speed - limit - st.overspeed_tolerance_kmh
                src = "" if raw_limit > 1.0 else "（兜底）"
                if over > 0:
                    fields["overspeed"] = f"超 {over:.1f} km/h{src}"
                else:
                    fields["overspeed"] = f"未超速{src}"
            else:
                fields["overspeed"] = "无限速数据（去游戏选项开启 Route Advisor 限速）"
        self.client.send({"op": "status", "fields": fields})

    # -- 日志 -------------------------------------------------------------
    def log(self, level: str, message: str) -> None:
        """优先转发到 DGHub 日志面板；未连上时退回 stderr，绝不吞掉错误。"""
        print(f"[{level}] {message}", file=sys.stderr, flush=True)
        if self.client is not None and not self.dry_run:
            self.client.send({"op": "log", "level": level, "message": message})


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ETS2 x DG-LAB DGHub 插件")
    p.add_argument("--dry-run", action="store_true",
                   help="只读遥测并打印指令，不连 DGHub")
    p.add_argument("--host", default=None)
    p.add_argument("--port", default=None)
    p.add_argument("--token", default=None)
    p.add_argument("--seconds", type=float, default=0.0,
                   help="运行多少秒后自动退出（0 = 一直跑），调试用")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = load_manifest()

    engine = SchemeEngine(Settings())

    reader = None
    if TelemetryReader is not None:
        try:
            reader = TelemetryReader()
        except Exception:
            reader = None

    client = None
    if not args.dry_run and DGHubClient is not None:
        try:
            client = DGHubClient(
                host=args.host, port=args.port, token=args.token,
                manifest=manifest, loop_interval=TICK_INTERVAL_S,
            )
        except Exception:
            client = None
            print("无法构造 DGHub 客户端", file=sys.stderr)

    if args.dry_run:
        print("=== dry-run：不连 DGHub，只打印将要发送的指令 ===", file=sys.stderr)

    plugin = Plugin(engine, reader, client, dry_run=args.dry_run)

    if args.seconds > 0:
        import threading
        timer = threading.Timer(args.seconds, plugin.request_stop, kwargs={"reason": "timeout"})
        timer.daemon = True
        timer.start()

    return plugin.run()


if __name__ == "__main__":
    raise SystemExit(main())
