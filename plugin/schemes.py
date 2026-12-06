"""欧卡2 x DG-LAB 电击方案引擎。

方案 A（事故与危险，惩罚型、事件驱动）+ 方案 D（拟真损伤，磨损连续强度）。

本模块是**纯逻辑**：输入一个 `Snapshot` 和当前时间，输出一串要发给 DGHub 的
`trigger` 消息。不碰网络、不碰共享内存、不读配置文件，便于单测和复用。

设计要点（见 docs/CONTRACT.md 6.1）：

- **持续强度**（D 的磨损基线）用 ``trigger`` + ``strength_mode="permanent"``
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

#: 波形续播间隔（秒）。DG-LAB 的 pulse 是一段有限帧数，播完就停；
#: 必须周期性重发，否则持续强度只有数值、没有电流。
WAVE_REFRESH_S = 1.5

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
    idle_strength: int = 0              # 0..100
    require_on_job: bool = True

    # --- 安全 ---
    max_delta_pct: int = 40             # 单次瞬时电击的最大增量（安全红线）
    max_sustain_pct: int = 100          # 持续强度的上限（独立于单次电击）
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
    # 绝对速度阈值 —— 不依赖 speedLimit，靠纯车速判定。
    a_abs_speed: bool = True
    abs_speed_slow_kmh: float = 90.0      # 超过这个速度开始（用户要求 90）
    abs_speed_fast_kmh: float = 130.0     # 到这里达到满档
    abs_speed_min_pct: float = 10.0       # 刚超过 slow 时的强度
    abs_speed_max_pct: float = 30.0       # 到达 fast 时的强度
    a_fined: bool = True
    a_cargo_damage: bool = True
    a_job_cancelled: bool = True

    # --- 方案 A：参数 ---
    crash_threshold: float = 8.0        # m/s^2，纵向冲击
    crash_max_delta: int = 35
    lateral_threshold: float = 5.0      # m/s^2，横向冲击（翻车判据）
    overspeed_tolerance_kmh: float = OVERSPEED_TOLERANCE_KMH  # 超限速多少 km/h 才算
    overspeed_fallback_kmh: float = 0.0  # 读不到限速时的兜底值，0 = 不兜底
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
    damage_weight: float = 0.6          # 损伤对持续强度的总体缩放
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
        s.idle_strength = _clamp(s.idle_strength, 0, 100)
        s.max_delta_pct = _clamp(s.max_delta_pct, 0, 100)
        s.max_sustain_pct = _clamp(s.max_sustain_pct, 0, 100)
        s.min_interval_s = _clamp(s.min_interval_s, 0.2, 30.0)
        s.base_throttle_s = _clamp(s.base_throttle_s, 0.5, 60.0)
        s.base_step_min = _clamp(s.base_step_min, 1, 50)
        s.overspeed_tolerance_kmh = _clamp(s.overspeed_tolerance_kmh, 0.0, 20.0)
        s.overspeed_fallback_kmh = _clamp(s.overspeed_fallback_kmh, 0.0, 200.0)
        s.abs_speed_slow_kmh = _clamp(s.abs_speed_slow_kmh, 0.0, 300.0)
        s.abs_speed_fast_kmh = _clamp(s.abs_speed_fast_kmh, 0.0, 300.0)
        # fast 必须大于 slow，否则线性插值会除零/反向
        if s.abs_speed_fast_kmh <= s.abs_speed_slow_kmh:
            s.abs_speed_fast_kmh = s.abs_speed_slow_kmh + 1.0
        s.abs_speed_min_pct = _clamp(s.abs_speed_min_pct, 0.0, 100.0)
        s.abs_speed_max_pct = _clamp(s.abs_speed_max_pct, 0.0, 100.0)
        if s.abs_speed_max_pct < s.abs_speed_min_pct:
            s.abs_speed_max_pct = s.abs_speed_min_pct
        s.damage_weight = _clamp(s.damage_weight, 0.0, 1.0)
        for name in ("w_engine", "w_transmission", "w_chassis", "w_wheels",
                     "w_cargo", "w_trailer_cargo", "w_brake_heat",
                     "w_air_pressure", "w_fuel", "w_wheels_off"):
            setattr(s, name, _clamp(getattr(s, name), 0.0, 100.0))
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
    note: str = ""      # 给日志用的人类可读说明，不外发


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
        #: 上一次补发波形的时间，用于周期续播
        self._last_wave_at: float = -1e9

        #: 各"事件型"信号上一次的开关状态，用于边沿触发。
        #: 只有从 False -> True 那一刻才算"发生了这件事"，
        #: 状态持续期间不会再电。这是防止"持续状态被当成重复事件"的核心。
        self._state: dict[str, bool] = {
            "crash": False,
            "rollover": False,
            "fined": False,
            "job_cancelled": False,
        }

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
        if (old.channel != settings.channel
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
        # 持续强度始终要算：A 的「超速/离地/侧倾」和 D 的「损伤」共用一个通道，
        # 任一方案开着都得更新 baseline。
        if self.settings.a_enabled or self.settings.d_enabled:
            out.extend(self._scheme_d(snap, prev, now))
        return out

    # -- 方案 A：事故与危险 -----------------------------------------------
    def _scheme_a(self, prev: Any, snap: Any, now: float) -> list[Command]:
        out: list[Command] = []
        s = self.settings

        # 1) 碰撞：纵向冲击尖峰。**边沿触发** —— 只有从「没撞」变成「撞了」
        #    的那一刻才电。持续高加速度（比如被一直顶着）不该反复触发。
        impact = abs(_f(snap, "accel_long"))
        crash_now = s.a_crash and impact >= s.crash_threshold
        if crash_now and not self._state.get("crash"):
            # 越猛越强，阈值 -> 小档，2x 阈值 -> 满档
            t = _clamp((impact - s.crash_threshold) / max(s.crash_threshold, 1e-6), 0.0, 1.0)
            delta = 18 + (s.crash_max_delta - 18) * t
            fired = self._fire(
                "crash", delta, 0.8, s.preset_impact,
                label="碰撞", name=f"撞击 {impact:.1f} m/s²", now=now,
            )
            if fired:
                self._state["crash"] = True
                # 只有真的电了才开余震窗口
                self._crash_after_until = now + 3.0
            out += fired
        elif not crash_now:
            self._state["crash"] = False

        # 2) 碰撞余震：撞完 3 秒内给一个渐弱尾包
        if not crash_now and s.a_crash_after and self._crash_after_until and now < self._crash_after_until:
            if self._cooldown_ok("crash_after", now, cooldown=2.0):
                remain = self._crash_after_until - now
                fade = _clamp(remain / 3.0, 0.0, 1.0)
                out += self._fire(
                    "crash_after", 6 + 8 * fade, min(2.0, remain), s.preset_soft,
                    label="余震", name="车身余震", now=now, cooldown=2.0,
                )

        # 3) 翻车：**边沿触发**。翻出去那一刻电一次；
        #    之后车侧躺着的持续姿态由 _scheme_sustained() 负责。
        lat = abs(_f(snap, "accel_lat"))
        on_ground = _i(snap, "wheels_on_ground")
        roll_now = s.a_rollover and lat >= s.lateral_threshold and on_ground <= 4
        if roll_now and not self._state.get("rollover"):
            fired = self._fire(
                "rollover", s.max_delta_pct, 2.5, s.preset_impact,
                label="翻车", name=f"侧倾 {lat:.1f} m/s² / 着地 {on_ground}",
                now=now,
            )
            if fired:
                self._state["rollover"] = True
            out += fired
        elif not roll_now:
            self._state["rollover"] = False

        # 4) 冲出路面 / 超速 / 持续侧倾是**持续状态**，由 _scheme_sustained() 负责，
        #    这里不发射离散电击 —— 否则会变成"每几秒重复一次"，既非持续也非一次性。

        # 5) 罚款：**边沿触发**，按金额映射档位。
        #    关键：只有在真的发出电击后才把 _state 置为 True。
        #    否则被冷却挡掉的那一帧会把状态推进到 True，
        #    后面再超速/再罚款就永远检测不到边沿了（实测会漏触发）。
        fined_now = getattr(snap, "fined", False)
        if s.a_fined and fined_now and not self._state.get("fined"):
            amount = _i(snap, "fine_amount")
            t = _clamp(amount / max(s.fine_amount_scale, 1), 0.0, 1.0)
            delta = s.fine_delta_small + (s.fine_delta_large - s.fine_delta_small) * t
            fired = self._fire(
                "fined", delta, 1.0, s.preset_impact,
                label="罚款", name=f"罚款 {amount}", now=now,
            )
            if fired:
                self._state["fined"] = True
            out += fired
        elif not fined_now:
            self._state["fined"] = False

        # 6) 货损增加：按**增量**给强度（天然就是边沿：只有变大才触发）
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

        # 7) 任务取消：**边沿触发**（同样只在真的发出后才置位）
        cancel_now = getattr(snap, "job_cancelled", False)
        if s.a_job_cancelled and cancel_now and not self._state.get("job_cancelled"):
            fired = self._fire(
                "job_cancelled", 40, 3.0, s.preset_impact,
                label="任务取消", name="任务被取消", now=now,
            )
            if fired:
                self._state["job_cancelled"] = True
            out += fired
        elif not cancel_now:
            self._state["job_cancelled"] = False

        return out

    # -- 持续强度：损伤(D) + 行驶状态(A) 合并成一条 baseline --------------
    def _scheme_d(self, snap: Any, prev: Any, now: float) -> list[Command]:
        """把「损伤 + 持续行驶状态」合成一条持续强度，节流后再发。

        为什么要合并 A 和 D：

        ``超速`` / ``离地`` / ``持续侧倾`` 描述的是**当前正在持续的状态**，
        不是"某一刻发生了什么"。用「事件 + 冷却」表达它们，结果就是
        每 5 秒重复电一次 —— 既不持续，也不一次性，手感是错的。

        改成持续强度后：超速时强度随超速量抬升并一直保持，一降速立刻回落。
        撞车 / 罚款 / 任务取消 / 货损增量仍然是真事件，继续走 ``_fire()``。
        """
        s = self.settings

        # --- D：损伤部分 ---
        damage = 0.0
        if s.d_enabled:
            # 每个信号只有在开关打开时按自己的权重累加。
            # 权重和开关是两条独立途径：关开关 = 该信号完全不参与；
            # 调权重 = 参与但力度不同。用户从面板上都能改。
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

        # --- A：持续行驶状态部分 ---
        reach = 0.0
        if s.a_enabled:
            reach = self._sustained_reach(snap)
            # 持续状态用自己的上限，**不受 max_delta_pct 约束**。
            #
            # max_delta_pct 是给「单次瞬时电击」用的安全红线（撞一下最多多狠）。
            # 早期把它也套在持续强度上，导致无论车速多高、车况多烂，
            # 输出永远卡在 40% 换算的设备值 80/200 上 —— 用户完全感觉不到，
            # 还以为插件没工作（实测反馈：「互动是有了，但没有实际电我」）。
            # 持续强度有自己的、更宽的区间。
            reach = _clamp(reach, 0.0, float(s.max_sustain_pct))

        if reach > 0.0:
            # 行驶状态直接叠加，不乘速度衰减 —— 它本身就是由速度/姿态定义的
            target = s.idle_strength + s.damage_weight * damage + reach
        else:
            # 静止时衰减：慢下来就没必要一直绷着
            speed_kmh = _f(snap, "speed_kmh")
            factor = s.damage_speed_floor + (1.0 - s.damage_speed_floor) * _clamp(
                speed_kmh / 80.0, 0.0, 1.0
            )
            target = s.idle_strength + s.damage_weight * damage * factor

        target = int(round(_clamp(target, 0.0, float(s.max_sustain_pct))))

        reason = self._reach_reason(snap) if reach > 0 else "车况"
        # 持续强度用哪个波形：状态型（速度/超速）用冲击波形，
        # 纯车况用持续波形。两者都为空时只能设强度（用户没配波形）。
        preset = s.preset_impact if reach > 0 else s.preset_sustained

        out: list[Command] = []

        # --- 1) 强度：节流后才发（步进够大 + 间隔够久）---
        # 用 set_strength（绝对百分比），不能用 trigger+permanent。
        #
        # trigger 的 permanent 是**累加**语义（文档：「baseline 永久 +10%」），
        # 而我们算出来的是「当前应该处于多少」这个绝对目标值。
        # 早期版本用 permanent 发 target，每变一次就在 baseline 上再加一次，
        # 强度一路累积膨胀直到撞上 max_delta_pct，
        # 用户看到的是「一直卡在某个固定值」，根本感觉不到它跟着车速走。
        strength_due = (
            self._last_base_sent is None
            or abs(target - self._last_base_sent) >= s.base_step_min
        ) and now - self._last_base_at >= s.base_throttle_s

        if strength_due:
            self._last_base_at = now
            self._last_base_sent = target
            out.append(Command(
                payload={"op": "set_strength", "channel": s.channel, "pct": int(target)},
                key="baseline", priority=5,
                note=f"{reason} 持续强度 {target}%",
            ))

        # --- 2) 波形：**独立续播**，不受强度节流影响 ---
        #
        # set_strength 只设强度不送波形。DG-LAB 必须有波形在播，电极才会真正输出；
        # 只有强度没有波形，设备上就是「有数值、无电流」—— 用户完全感觉不到。
        #
        # 而 pulse 是一段有限帧数，播完就停，所以必须周期重发。
        # 这是实测踩到的坑：日志里强度改了上百次，波形全天只发过 1 次。
        #
        # 两个节流必须分开：早期把波形挂在强度节流后面 return，
        # 强度不变时波形也永远不发 —— 正好就是「速度稳定在 105 就一直没电」。
        if preset and now - self._last_wave_at >= WAVE_REFRESH_S:
            self._last_wave_at = now
            out.append(Command(
                payload={"op": "pulse", "preset": preset, "channel": s.channel},
                key="wave", priority=4,
                note=f"波形 {preset}",
            ))

        return out

    def _sustained_reach(self, snap: Any) -> float:
        """A 方案里那些**持续状态**折算成强度增量（百分比）。

        返回 0 表示当前没有任何持续状态。
        """
        s = self.settings
        reach = 0.0

        # 超速：这是**用户最需要即时感知**的违规，所以给得比损伤更狠。
        # 之前给 12%~22%，在高磨损的 50%+ 背景上几乎感觉不到，
        # 用户实测反馈「超速没触发」。现在拉到 18%~32%，且不再被损伤稀释。
        #
        # 注意：ETS2 的 speedLimit 在某些路段会是 0（无标志/刚切路段），
        # 这时无法判定超速。这不是 bug，但必须**可诊断** ——
        # 由 _reach_reason() 回报「有限速数据」与否，日志里能看出来。
        # 绝对速度阈值：不依赖 speedLimit，靠纯车速判定。
        #
        # 为什么需要它：ETS2 1.62 的 ``truck.navigation.speed.limit``
        # 实测恒为 0（官方 SDK 定义为「Route Advisor speed limit 选项状态」，
        # 而该通道在新版路线顾问下不回传数据）。SDK 没有任何替代通道，
        # 所以「相对限速的超速」在大半个版本上是被动失效的。
        # 绝对阈值绕开这个依赖，只要车在跑就能生效。
        if s.a_abs_speed:
            speed = _f(snap, "speed_kmh")
            slow = s.abs_speed_slow_kmh
            if slow > 1.0 and speed > slow:
                # 从 slow 到 fast 之间线性爬升到满档
                span = max(s.abs_speed_fast_kmh - slow, 1e-6)
                t = _clamp((speed - slow) / span, 0.0, 1.0)
                reach += s.abs_speed_min_pct + (s.abs_speed_max_pct -
                                                s.abs_speed_min_pct) * t

        if s.a_overspeed:
            limit = _resolve_speed_limit(snap, s)
            speed = _f(snap, "speed_kmh")
            if limit > 1.0:
                over = speed - limit - s.overspeed_tolerance_kmh
                if over > 0:
                    # 超 0 -> 18%，超 25+ -> 32%
                    t = _clamp(over / 25.0, 0.0, 1.0)
                    reach += 18.0 + 14.0 * t

        # 离地：轮子不着地但还在跑，一直压着一档强度
        on_ground = _i(snap, "wheels_on_ground")
        if s.a_airborne and on_ground < 4 and _f(snap, "speed_kmh") > 30:
            # 着地轮越少越强：3 轮 +18%，0 轮 +25%
            missing = 4 - on_ground
            reach += min(25.0, 15.0 + 3.0 * missing)

        # 持续侧倾：横向加速度压在阈值以上时保持一档
        if s.a_rollover:
            lat = abs(_f(snap, "accel_lat"))
            if lat >= s.lateral_threshold:
                t = _clamp((lat - s.lateral_threshold) / max(s.lateral_threshold, 1e-6),
                           0.0, 1.0)
                reach += 15.0 + 10.0 * t

        return reach

    def _reach_reason(self, snap: Any) -> str:
        """给持续强度起个能看懂的名字，用在高强度事件音效与日志里。"""
        s = self.settings
        parts = []

        # 绝对速度阈值（与 _sustained_reach 保持同一判据）
        if s.a_abs_speed:
            speed = _f(snap, "speed_kmh")
            slow = s.abs_speed_slow_kmh
            if slow > 1.0 and speed > slow:
                parts.append(f"速度 {speed:.0f}")

        limit = _resolve_speed_limit(snap, s)
        if s.a_overspeed and limit > 1.0:
            over = _f(snap, "speed_kmh") - limit - s.overspeed_tolerance_kmh
            if over > 0:
                parts.append(f"超速 {over:.0f}")
        if s.a_airborne and _i(snap, "wheels_on_ground") < 4:
            parts.append("离地")
        if s.a_rollover and abs(_f(snap, "accel_lat")) >= s.lateral_threshold:
            parts.append("侧倾")
        return "+".join(parts) if parts else "车况"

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
        # 与持续强度一致的绝对语义：直接设到 idle_strength。
        # 用 trigger+permanent(-100) 会把 baseline 减 100 而不是"设为 0"，
        # 两者语义不同，混用会让设备值对不上。
        return [Command(
            payload={"op": "set_strength", "channel": s.channel,
                     "pct": int(s.idle_strength)},
            key="baseline", priority=1,
            note=f"归零（{reason}）",
        )]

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
        parts = [f"通道={s.channel}", f"上限={s.max_delta_pct}%"]
        if self.settings.a_enabled:
            parts.append("A=开")
        if self.settings.d_enabled:
            parts.append("D=开")
        if self._last_base_sent is not None:
            parts.append(f"基线={self._last_base_sent}%")
        return " ".join(parts)


def _resolve_speed_limit(snap: Any, s: "Settings") -> float:
    """取当前路段限速（km/h）。读不到时用配置的兜底值。

    背景：ETS2 的 ``truck.navigation.speed.limit`` 通道由官方 SDK 定义为
    「Route Advisor speed limit 选项的当前状态」。**选项关着时这个值恒为 0**，
    哪怕路边有实体限速牌（那是纯视觉，不进遥测）。

    所以读不到时给用户一个兜底值，否则超速功能在关闭路线顾问限速的存档上
    完全失效，而且没有任何提示。
    """
    limit = _f(snap, "speed_limit_kmh")
    if limit > 1.0:
        return limit
    return float(getattr(s, "overspeed_fallback_kmh", 0.0) or 0.0)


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
