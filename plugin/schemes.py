"""欧卡2 x DG-LAB 电击方案引擎。

方案 A（事故与危险，惩罚型、事件驱动）+ 方案 D（拟真损伤，磨损连续强度）。

本模块是**纯逻辑**：输入一个 `Snapshot` 和当前时间，输出一串要发给 DGHub 的
`trigger` 消息。不碰网络、不碰共享内存、不读配置文件，便于单测和复用。

设计要点（见 docs/CONTRACT.md 6.1）：

- **持续强度**（D 的磨损基线 / always_on 背景）用 ``trigger`` + ``strength_mode="permanent"``
  推动 baseline。DGHub 文档里「节奏游戏血量越掉越强」就是这个用法。
  节流：步进 ≥ ``base_step_min`` 且间隔 ≥ ``base_throttle_s`` 才发，稳态时几乎零写盘。
- **瞬时电击**（A 的事故/罚款/货损）用 ``trigger`` + ``strength_mode="rollback"``，
  ``delta_pct`` 相对 baseline，播完自动回正 —— 所以是「持续强度之上再加多少」，天然叠加。
- 两条路径都用 baseline 语义，不混 ``set_strength``，不会互相打架。由 DGHub 负责
  回正计时、通道选择、波形播放和高强度事件音效。
- ``delta_pct`` 一律被 ``max_delta_pct`` 钳制，这是安全红线。
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# 调参常量（都是"安全上限"性质，面板里只能往小调）
# ---------------------------------------------------------------------------

#: 超速判定的速度容差（km/h）。
#: 遥测里的 speed / speedLimit 都是浮点，定速巡航卡在限速线上时会
#: 在临界值附近抖动。容差太小会连续触发，所以留 0.5 km/h。
OVERSPEED_TOLERANCE_KMH = 0.5

#: 每个事件 key 的冷却时长（秒）。防止同一件事连续刷屏。
DEFAULT_EVENT_COOLDOWN: dict[str, float] = {
    "crash": 2.0,
    "crash_after": 3.0,
    "rollover": 4.0,
    "airborne": 3.0,
    "overspeed": 5.0,
    "fined": 3.0,
    "cargo_damage": 2.5,
    "trailer_damage": 2.5,
    "job_cancelled": 5.0,
}

#: 事件优先级，高者胜出（用于日志与未来冲突合并）。
PRIORITY: dict[str, int] = {
    "rollover": 100,
    "crash": 90,
    "job_cancelled": 70,
    "fined": 60,
    "trailer_damage": 55,
    "cargo_damage": 50,
    "airborne": 40,
    "overspeed": 30,
    "crash_after": 10,
}


@dataclasses.dataclass(slots=True)
class Settings:
    """从 DGHub ``config`` 消息烘焙出来的运行参数。"""

    # --- 基础 ---
    channel: str = "both"
    tone: str = "conservative"          # conservative | always_on
    idle_strength: int = 0              # 0..100
    require_on_job: bool = True

    # --- 安全 ---
    max_delta_pct: int = 40             # 单次最大增量
    min_interval_s: float = 0.8         # 全局最短触发间隔
    base_throttle_s: float = 2.0        # baseline 变更最短间隔
    base_step_min: int = 1              # baseline 变更最小步进

    # --- 方案 A：每个信号独立开关 ---
    a_enabled: bool = True              # 方案 A 总开关
    a_crash: bool = True
    a_crash_after: bool = True
    a_rollover: bool = True
    a_airborne: bool = True
    a_overspeed: bool = True
    a_fined: bool = True
    a_cargo_damage: bool = True
    a_job_cancelled: bool = True

    # --- 方案 A：参数 ---
    crash_threshold: float = 8.0        # m/s^2，纵向冲击
    crash_max_delta: int = 35
    lateral_threshold: float = 5.0      # m/s^2，横向冲击（翻车判据）
    overspeed_tolerance_kmh: float = OVERSPEED_TOLERANCE_KMH  # 超限速多少 km/h 才算
    overspeed_hold_s: float = 2.0
    fine_delta_small: int = 15
    fine_delta_large: int = 45
    fine_amount_scale: int = 2000       # 罚款金额到这个数就取满档
    cargo_damage_scale: int = 25        # 每 1% 货损 -> +1%，封顶该值

    # --- 方案 D：每个信号独立开关 ---
    d_enabled: bool = True              # 方案 D 总开关
    d_engine: bool = True
    d_transmission: bool = True
    d_chassis: bool = True
    d_wheels: bool = True
    d_cargo: bool = True
    d_brake_heat: bool = True
    d_air_pressure: bool = True
    d_fuel: bool = True
    d_wheels_off: bool = True

    # --- 方案 D：参数 ---
    damage_weight: float = 0.6          # conservative 用 0.6，always_on 用 1.0
    damage_speed_floor: float = 0.3     # 静止时损伤强度衰减到 30%

    # --- 方案 D：各信号权重（0 = 关，等价于该信号开关关闭）---
    w_engine: float = 25.0
    w_transmission: float = 15.0
    w_chassis: float = 10.0
    w_wheels: float = 12.0
    w_cargo: float = 15.0
    w_trailer_cargo: float = 20.0
    w_brake_heat: float = 9.0
    w_air_pressure: float = 8.0
    w_fuel: float = 5.0
    w_wheels_off: float = 20.0

    # --- 波形 ---
    preset_impact: str = ""
    preset_sustained: str = ""
    preset_soft: str = ""

    @classmethod
    def from_config(cls, data: dict[str, Any] | None) -> "Settings":
        """从 DGHub 下发的 config 字典构造，未知键忽略、非法值回落默认。"""
        data = dict(data or {})
        s = cls()
        for f in dataclasses.fields(cls):
            if f.name not in data:
                continue
            raw = data[f.name]
            cur = getattr(s, f.name)
            try:
                if isinstance(cur, bool):
                    setattr(s, f.name, bool(raw))
                elif isinstance(cur, int):
                    setattr(s, f.name, int(raw))
                elif isinstance(cur, float):
                    setattr(s, f.name, float(raw))
                else:
                    setattr(s, f.name, str(raw))
            except (TypeError, ValueError):
                pass  # 保留默认值
        s.channel = s.channel if s.channel in ("a", "b", "both") else "both"
        s.tone = s.tone if s.tone in ("conservative", "always_on") else "conservative"
        s.idle_strength = _clamp(s.idle_strength, 0, 100)
        s.max_delta_pct = _clamp(s.max_delta_pct, 0, 100)
        s.min_interval_s = _clamp(s.min_interval_s, 0.2, 30.0)
        s.base_throttle_s = _clamp(s.base_throttle_s, 0.5, 60.0)
        s.base_step_min = _clamp(s.base_step_min, 1, 50)
        s.overspeed_tolerance_kmh = _clamp(s.overspeed_tolerance_kmh, 0.0, 20.0)
        s.damage_weight = _clamp(s.damage_weight, 0.0, 1.0)
        for name in ("w_engine", "w_transmission", "w_chassis", "w_wheels",
                     "w_cargo", "w_trailer_cargo", "w_brake_heat",
                     "w_air_pressure", "w_fuel", "w_wheels_off"):
            setattr(s, name, _clamp(getattr(s, name), 0.0, 100.0))
        if s.tone == "always_on":
            s.damage_weight = 1.0
            s.idle_strength = max(s.idle_strength, 8)
        return s


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


@dataclasses.dataclass(slots=True)
class Command:
    """一条待发送指令。

    ``payload`` 里只放 DGHub 协议允许的键（``extra=forbid``，多一个键整条被拒）。
    """

    payload: dict[str, Any]
    key: str = ""       # 内部去重键，不外发
    priority: int = 0   # 内部优先级，不外发


class SchemeEngine:
    """把遥测快照翻译成 DGHub 指令。

    用法::

        eng = SchemeEngine(Settings.from_config(cfg))
        for cmd in eng.on_snapshot(snap, now=time.monotonic()):
            client.send(cmd.payload)
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self._cooldown: dict[str, float] = {}
        self._last_event_at: float = -1e9       # 全局最短间隔
        self._last_base_at: float = -1e9        # baseline 节流
        self._last_base_sent: int | None = None

        # 边沿检测用的上一帧
        self._prev: Any = None

        # 超速持续计时
        self._overspeed_since: float | None = None

        # 上一次触发后向包络用的起点
        self._crash_after_until: float = 0.0

        # 统计
        self.stats: dict[str, int] = {}
        self.last_reason: str = ""

    # -- 配置热更新 -------------------------------------------------------
    def update_settings(self, settings: Settings) -> None:
        """热更新配置。若档位/通道/常驻强度变了，强制下一帧重发 baseline。"""
        old = self.settings
        self.settings = settings
        if (old.channel != settings.channel or old.tone != settings.tone
                or old.idle_strength != settings.idle_strength):
            # -1 是不可能的目标强度，用来跳过「首帧不发」的判断，
            # 保证新档位在下一帧立刻生效，而不是再多等一帧
            self._last_base_sent = -1
            self._last_base_at = -1e9

    def retreat(self, now: float | None = None, reason: str = "manual",
                *, force: bool = False) -> list[Command]:
        """公开的回收入口：把强度拉回 idle_strength（退出、急停时用）。"""
        return self._retreat(
            now if now is not None else time.monotonic(), reason, force=force
        )

    def snapshot_settings(self) -> dict[str, Any]:
        """当前配置的扁平字典，供 config_changed 局部更新用。"""
        return {f.name: getattr(self.settings, f.name) for f in dataclasses.fields(Settings)}

    # -- 主入口 -----------------------------------------------------------
    def on_snapshot(self, snap: Any, now: float | None = None) -> list[Command]:
        """消化一帧遥测，返回本帧要发送的指令（可能为空）。"""
        if now is None:
            now = time.monotonic()

        prev = self._prev
        self._prev = snap

        # 读不到数据 / 暂停 / 不在任务 -> 收回到基线，绝不残留强度
        if not getattr(snap, "ok", False):
            return self._retreat(now, reason="no-telemetry")

        if getattr(snap, "paused", False):
            return self._retreat(now, reason="paused")

        if self.settings.require_on_job and not getattr(snap, "on_job", False):
            return self._retreat(now, reason="not-on-job")

        out: list[Command] = []
        if self.settings.a_enabled:
            out.extend(self._scheme_a(prev, snap, now))
        if self.settings.d_enabled:
            out.extend(self._scheme_d(snap, prev, now))
        return out

    # -- 方案 A：事故与危险 -----------------------------------------------
    def _scheme_a(self, prev: Any, snap: Any, now: float) -> list[Command]:
        out: list[Command] = []
        s = self.settings

        # 1) 碰撞：纵向冲击尖峰
        impact = abs(_f(snap, "accel_long"))
        if s.a_crash and impact >= s.crash_threshold:
            # 越猛越强，阈值 -> 小档，2x 阈值 -> 满档
            t = _clamp((impact - s.crash_threshold) / max(s.crash_threshold, 1e-6), 0.0, 1.0)
            delta = 18 + (s.crash_max_delta - 18) * t
            fired = self._fire(
                "crash", delta, 0.8, s.preset_impact,
                label="碰撞", name=f"撞击 {impact:.1f} m/s²", now=now,
            )
            # 只有真的电了才开余震窗口。被节流挡掉的那一帧不该留下余震。
            if fired:
                self._crash_after_until = now + 3.0
            out += fired

        # 2) 碰撞余震：撞完 3 秒内给一个渐弱尾包
        elif s.a_crash_after and self._crash_after_until and now < self._crash_after_until:
            if self._cooldown_ok("crash_after", now, cooldown=2.0):
                remain = self._crash_after_until - now
                fade = _clamp(remain / 3.0, 0.0, 1.0)
                out += self._fire(
                    "crash_after", 6 + 8 * fade, min(2.0, remain), s.preset_soft,
                    label="余震", name="车身余震", now=now, cooldown=2.0,
                )

        # 3) 翻车 / 侧倾：横向冲击 + 轮子离地
        lat = abs(_f(snap, "accel_lat"))
        on_ground = _i(snap, "wheels_on_ground")
        if s.a_rollover and lat >= s.lateral_threshold and on_ground <= 4:
            if self._cooldown_ok("rollover", now):
                out += self._fire(
                    "rollover", s.max_delta_pct, 2.5, s.preset_impact,
                    label="翻车", name=f"侧倾 {lat:.1f} m/s² / 着地 {on_ground}",
                    now=now,
                )

        # 4) 冲出路面：轮子不着地但速度还不低
        speed_kmh = _f(snap, "speed_kmh")
        if s.a_airborne and on_ground < 4 and speed_kmh > 30 and lat < s.lateral_threshold:
            if self._cooldown_ok("airborne", now):
                out += self._fire(
                    "airborne", 25, 1.2, s.preset_impact,
                    label="离地", name=f"着地轮 {on_ground} / {speed_kmh:.0f} km/h",
                    now=now,
                )

        # 5) 超速：只要实际速度超过限速（哪怕是 0.1 km/h）就算
        #
        # 判定用绝对 km/h 差，不用比例 —— 限速 80 时超 1 km/h 触发，
        # 限速 20 时也超 1 km/h 触发，不因低速路而变得迟钝。
        # 加 0.5 km/h 的容差是防抖：遥测本身有量化噪声，
        # 定速巡航压在限速线上时会在临界值来回跳，否则会连续触发。
        limit = _f(snap, "speed_limit_kmh")
        if not s.a_overspeed:
            self._overspeed_since = None
        elif limit > 1.0 and speed_kmh > limit + s.overspeed_tolerance_kmh:
            if self._overspeed_since is None:
                self._overspeed_since = now
            held = now - self._overspeed_since
            if held >= s.overspeed_hold_s and self._cooldown_ok("overspeed", now):
                over_kmh = speed_kmh - limit
                # 超得越多越强：0 km/h -> 12%，25 km/h 以上 -> 20%
                t = _clamp(over_kmh / 25.0, 0.0, 1.0)
                out += self._fire(
                    "overspeed", 12 + 8 * t, 0.6, s.preset_impact,
                    label="超速",
                    name=f"{speed_kmh:.1f} / 限 {limit:.0f} km/h（超 {over_kmh:.1f}）",
                    now=now,
                )
        else:
            self._overspeed_since = None

        # 6) 罚款：按金额映射档位
        if (s.a_fined and prev is not None
                and getattr(snap, "fined", False) and not getattr(prev, "fined", False)):
            amount = _i(snap, "fine_amount")
            t = _clamp(amount / max(s.fine_amount_scale, 1), 0.0, 1.0)
            delta = s.fine_delta_small + (s.fine_delta_large - s.fine_delta_small) * t
            out += self._fire(
                "fined", delta, 1.0, s.preset_impact,
                label="罚款", name=f"罚款 {amount}", now=now,
            )

        # 7) 货损增加：按增量给强度
        if s.a_cargo_damage and prev is not None:
            for key, cur, prv, label in (
                ("cargo_damage", _f(snap, "cargo_damage"), _f(prev, "cargo_damage"), "货损"),
                ("trailer_damage", _f(snap, "trailer_cargo_damage"),
                 _f(prev, "trailer_cargo_damage"), "挂车货损"),
            ):
                d = cur - prv
                if d > 0.002:  # 忽略浮点噪声
                    delta = min(s.cargo_damage_scale, d * 100 * 1.0)
                    out += self._fire(
                        key, max(6.0, delta), 1.5, s.preset_sustained,
                        label=label, name=f"{label} +{d * 100:.1f}%", now=now,
                    )

        # 8) 任务取消
        if (s.a_job_cancelled and prev is not None
                and getattr(snap, "job_cancelled", False)
                and not getattr(prev, "job_cancelled", False)):
            out += self._fire(
                "job_cancelled", 40, 3.0, s.preset_impact,
                label="任务取消", name="任务被取消", now=now,
            )

        return out

    # -- 方案 D：拟真损伤 ------------------------------------------------
    def _scheme_d(self, snap: Any, prev: Any, now: float) -> list[Command]:
        """把磨损/货损算成一条持续 baseline，节流后再发。

        信号总开关 ``d_enabled`` 关掉时，直接回落到 ``idle_strength``
        （由 ``on_snapshot`` 不给本函数机会调用实现），这里不再重复判断。
        """
        s = self.settings

        # 每个信号只有在开关打开时按自己的权重累加。
        # 权重和开关是两条独立途径：关开关 = 该信号完全不参与；
        # 调权重 = 参与但力度不同。用户从面板上都能改。
        damage = 0.0
        if s.d_engine:
            damage += s.w_engine * _f(snap, "wear_engine")
        if s.d_transmission:
            damage += s.w_transmission * _f(snap, "wear_transmission")
        if s.d_chassis:
            damage += s.w_chassis * _f(snap, "wear_chassis")
        if s.d_wheels:
            damage += s.w_wheels * _f(snap, "wear_wheels")
        if s.d_cargo:
            damage += s.w_trailer_cargo * _f(snap, "trailer_cargo_damage")
            damage += s.w_cargo * _f(snap, "cargo_damage")

        # 附加项：刹车过热 / 气压不足 / 缺油 / 轮子不着地
        if s.d_brake_heat:
            brake_t = _f(snap, "brake_temperature")
            if brake_t > 350:
                damage += min(s.w_brake_heat, (brake_t - 350) / 50.0 * 3.0)

        if s.d_air_pressure:
            air = _f(snap, "air_pressure")
            if 0.0 < air < 6.5:
                damage += s.w_air_pressure

        if s.d_fuel:
            fuel = _f(snap, "fuel")
            cap = _f(snap, "fuel_capacity")
            if cap > 1.0 and fuel / cap < 0.1:
                damage += s.w_fuel

        if s.d_wheels_off and _i(snap, "wheels_on_ground") < 4:
            damage += s.w_wheels_off

        # 静止时衰减：慢下来就没必要一直绷着
        speed_kmh = _f(snap, "speed_kmh")
        factor = s.damage_speed_floor + (1.0 - s.damage_speed_floor) * _clamp(
            speed_kmh / 80.0, 0.0, 1.0
        )

        target = s.idle_strength + s.damage_weight * damage * factor
        target = int(round(_clamp(target, 0.0, 100.0)))

        # 节流：步进够大 + 间隔够久 才发，避免刷爆配置写盘
        # 首帧不发：baseline 本来就是 idle_strength，不必再声明一次
        if self._last_base_sent is None:
            self._last_base_sent = s.idle_strength
            return []
        if abs(target - self._last_base_sent) < s.base_step_min:
            return []
        if now - self._last_base_at < s.base_throttle_s:
            return []

        self._last_base_at = now
        delta = target - s.idle_strength
        self._last_base_sent = target
        payload = self._trigger_payload(
            action="strength", delta_pct=delta,
            mode="permanent", duration_s=0.0, preset="",
            label="车况", name=f"持续强度 {target}%",
        )
        return [Command(payload=payload, key="baseline", priority=5)]

    # -- 回收 / 急停 ------------------------------------------------------
    def _retreat(self, now: float, reason: str, *, force: bool = False) -> list[Command]:
        """把 baseline 拉回 idle_strength。幂等：已归位就不再发。

        ``force=True`` 只绕过时间节流（退出/急停要立刻生效），
        但仍尊重「已经是 idle_strength 就不用发」——
        baseline 为 0 时设备侧本来就没强度，多发一条只是噪声。
        """
        s = self.settings
        self.last_reason = reason
        if self._last_base_sent is None:
            # 从未推送过 baseline，设备侧还是初始值
            self._last_base_sent = s.idle_strength
            return []
        if self._last_base_sent == s.idle_strength:
            return []
        # 0.5s 节流只保护“软回收”；force 走急停路径，必须立刻发
        if not force and now - self._last_base_at < 0.5:
            return []
        self._last_base_at = now
        self._last_base_sent = s.idle_strength
        payload = self._trigger_payload(
            action="strength", delta_pct=-100,
            mode="permanent", duration_s=0.0, preset="",
            label="回收", name=f"归零（{reason}）",
        )
        return [Command(payload=payload, key="baseline", priority=1)]

    # -- 工具 -------------------------------------------------------------
    def _trigger_payload(
        self,
        *,
        action: str,
        delta_pct: float,
        mode: str,
        duration_s: float,
        preset: str,
        label: str,
        name: str,
    ) -> dict[str, Any]:
        s = self.settings
        # action=strength 时不能带 preset（协议要求 action 含 waveform 才必填，但
        # 带了也无害；这里为了干净，不带）
        p: dict[str, Any] = {
            "op": "trigger",
            "action": action,
            "delta_pct": int(round(_clamp(delta_pct, -100, 100))),
            "strength_mode": mode,
            "duration_s": round(float(_clamp(duration_s, 0.0, 300.0)), 3),
            "channel": s.channel,
            "label": label,
        }
        if action in ("both", "waveform") and preset:
            p["preset"] = preset
        return p

    def _cooldown_ok(self, key: str, now: float, cooldown: float | None = None) -> bool:
        cd = DEFAULT_EVENT_COOLDOWN.get(key, 2.0) if cooldown is None else cooldown
        last = self._cooldown.get(key, -1e9)
        return now - last >= cd

    def _fire(
        self,
        key: str,
        delta_pct: float,
        duration_s: float,
        preset: str,
        *,
        label: str,
        name: str,
        now: float,
        cooldown: float | None = None,
    ) -> list[Command]:
        """产生一条瞬时电击指令，带全局节流 + 单键冷却 + 强度钳制。"""
        s = self.settings

        if not self._cooldown_ok(key, now, cooldown):
            return []
        if now - self._last_event_at < s.min_interval_s:
            return []
        # 冷却检查通过后再判全局，避免"空转"占掉冷却
        cd = DEFAULT_EVENT_COOLDOWN.get(key, 2.0) if cooldown is None else cooldown
        self._cooldown[key] = now
        self._last_event_at = now

        delta = _clamp(delta_pct, 0.0, float(s.max_delta_pct))
        if delta <= 0:
            return []

        action = "both" if preset else "strength"
        payload = self._trigger_payload(
            action=action,
            delta_pct=delta,
            mode="rollback",
            duration_s=duration_s,
            preset=preset,
            label=label,
            name=name,
        )
        self.stats[key] = self.stats.get(key, 0) + 1
        self.last_reason = key
        _ = cd  # 已用于 self._cooldown
        return [Command(payload=payload, key=key, priority=PRIORITY.get(key, 20))]

    # -- 诊断 -------------------------------------------------------------
    def describe(self) -> str:
        s = self.settings
        parts = [f"档位={s.tone}", f"通道={s.channel}", f"上限={s.max_delta_pct}%"]
        if self.settings.a_enabled:
            parts.append("A=开")
        if self.settings.d_enabled:
            parts.append("D=开")
        if self._last_base_sent is not None:
            parts.append(f"基线={self._last_base_sent}%")
        return " ".join(parts)


def _f(snap: Any, name: str) -> float:
    try:
        return float(getattr(snap, name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _i(snap: Any, name: str) -> int:
    try:
        return int(getattr(snap, name, 0) or 0)
    except (TypeError, ValueError):
        return 0
