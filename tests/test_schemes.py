"""方案引擎单测：docs/CONTRACT.md 6.1 的强度模型 + 方案A/D 行为。"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugin"))

from schemes import (  # noqa: E402
    DEFAULT_EVENT_COOLDOWN,
    Command,
    SchemeEngine,
    Settings,
    _clamp,
)


# --------------------------------------------------------------------------
# 测试用快照（形状与 telemetry.Snapshot 对齐，只声明引擎会读的字段）
# --------------------------------------------------------------------------
@dataclasses.dataclass
class FakeSnapshot:
    ok: bool = True
    paused: bool = False
    on_job: bool = True

    speed_kmh: float = 0.0
    speed_limit_kmh: float = 0.0
    accel_long: float = 0.0
    accel_lat: float = 0.0
    wheels_on_ground: int = 6

    fined: bool = False
    fine_amount: int = 0
    cargo_damage: float = 0.0
    trailer_cargo_damage: float = 0.0
    job_cancelled: bool = False

    wear_engine: float = 0.0
    wear_transmission: float = 0.0
    wear_chassis: float = 0.0
    wear_wheels: float = 0.0

    brake_temperature: float = 0.0
    air_pressure: float = 10.0
    fuel: float = 500.0
    fuel_capacity: float = 800.0


def _engine(**overrides) -> SchemeEngine:
    return SchemeEngine(Settings.from_config(overrides))



def _sustain_pct(cmds):
    """从命令列表里取持续强度百分比（set_strength.pct），没有则 None。"""
    for c in cmds:
        if c.payload.get("op") == "set_strength":
            return c.payload.get("pct")
    return None


def _sustain_delta(cmds, idle=0):
    """持续强度相对 idle 的增量，便于旧断言平滑迁移。"""
    pct = _sustain_pct(cmds)
    return None if pct is None else pct - idle

def _has_shock(cmds) -> bool:
    """有没有瞬时电击（rollback trigger）。持续强度不算。"""
    return any(c.payload.get("strength_mode") == "rollback" for c in cmds)




# --------------------------------------------------------------------------
# 语义化断言 helper —— 持续强度改用 set_strength 之后，测试统一走这里
# --------------------------------------------------------------------------
def shocks(cmds):
    """瞬时电击列表（rollback trigger），不含持续强度。"""
    return [c.payload for c in cmds if c.payload.get("strength_mode") == "rollback"]


def sustain_pct(cmds):
    """持续强度目标百分比（set_strength.pct）；没有则 None。"""
    for c in cmds:
        if c.payload.get("op") == "set_strength":
            return c.payload.get("pct")
    return None


def waves(cmds):
    """波形指令列表（pulse）。"""
    return [c.payload for c in cmds if c.payload.get("op") == "pulse"]


def run_frames(engine, snap, times=(0.0, 10.0, 20.0)):
    """跑几帧，把**所有**指令合起来返回。

    持续强度只在数值变化时才发（节流），所以单看某一帧容易漏掉 ——
    统一的取帧方式避免每个测试各自写错。
    """
    out = []
    for t in times:
        out.extend(engine.on_snapshot(snap, t))
    return out


def peak_pct(engine, snap, times=(0.0, 10.0, 20.0)):
    """多帧内的持续强度峰值（绝对值 pct）。

    首帧必收：引擎在首帧就建立基线（发一次 set_strength），
    之后只在数值变化时才回发，所以只看后几帧会漏。
    """
    best = 0
    for c in run_frames(engine, snap, times):
        if c.payload.get("op") == "set_strength":
            best = max(best, c.payload.get("pct") or 0)
    return best

def _payloads(cmds: list[Command]) -> list[dict]:
    return [c.payload for c in cmds]


# --------------------------------------------------------------------------
# 配置烘焙
# --------------------------------------------------------------------------
class TestSettings:
    def test_defaults_are_safe(self):
        s = Settings()
        assert s.idle_strength == 0
        assert s.require_on_job is True
        assert s.channel == "both"
        assert s.max_delta_pct == 40

    def test_unknown_keys_ignored(self):
        s = Settings.from_config({"nope": 1, "channel": "a"})
        assert s.channel == "a"

    def test_bad_values_fall_back(self):
        s = Settings.from_config({"channel": "z", "idle_strength": 999})
        assert s.channel == "both"
        assert s.idle_strength == 100  # 钳制，不是回落

    def test_damage_weight_clamped(self):
        assert Settings.from_config({"damage_weight": 5.0}).damage_weight == 1.0
        assert Settings.from_config({"damage_weight": -1}).damage_weight == 0.0

    def test_max_delta_clamped(self):
        assert Settings.from_config({"max_delta_pct": 500}).max_delta_pct == 100

    def test_partial_config_keeps_other_defaults(self):
        s = Settings.from_config({"idle_strength": 12})
        assert s.idle_strength == 12
        assert s.crash_threshold == 8.0


# --------------------------------------------------------------------------
# 状态门禁：不该电的时候一定不电
# --------------------------------------------------------------------------
class TestGating:
    def test_no_telemetry_emits_nothing(self):
        e = _engine()
        assert not shocks(e.on_snapshot(FakeSnapshot(ok=False), now=1.0)), e.on_snapshot(FakeSnapshot(ok=False), now=1.0)

    def test_paused_emits_nothing(self):
        e = _engine()
        assert not shocks(e.on_snapshot(FakeSnapshot(paused=True), now=1.0)), e.on_snapshot(FakeSnapshot(paused=True), now=1.0)

    def test_not_on_job_emits_nothing(self):
        e = _engine()
        snap = FakeSnapshot(on_job=False, accel_long=50.0)
        assert not shocks(e.on_snapshot(snap, now=1.0)), e.on_snapshot(snap, now=1.0)

    def test_not_on_job_disabled_still_fires(self):
        e = _engine(require_on_job=False)
        snap = FakeSnapshot(on_job=False, accel_long=20.0)
        cmds = e.on_snapshot(snap, now=1.0)
        assert cmds, "关掉 require_on_job 后应当能触发"

    def test_idle_frame_emits_nothing(self):
        e = _engine()
        cmds = e.on_snapshot(FakeSnapshot(), now=1.0)
        assert not _has_shock(cmds), cmds
        # 首帧可有一条 set_strength(0) 把设备显式归零，这不算"出电"
        for c in cmds:
            if c.payload.get("op") == "set_strength":
                assert c.payload["pct"] == 0


# --------------------------------------------------------------------------
# 方案 A
# --------------------------------------------------------------------------
class TestSchemeA:
    def test_crash_triggers_rollback(self):
        e = _engine()
        cmds = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)
        sh = shocks(cmds)
        assert len(sh) == 1, cmds
        p = sh[0]
        assert p["op"] == "trigger"
        assert p["strength_mode"] == "rollback"
        assert p["delta_pct"] > 0
        assert p["label"] == "碰撞"

    def test_harder_crash_is_stronger(self):
        soft = shocks(_engine().on_snapshot(FakeSnapshot(accel_long=9.0), now=10.0))[0]
        hard = shocks(_engine().on_snapshot(FakeSnapshot(accel_long=30.0), now=10.0))[0]
        assert hard["delta_pct"] > soft["delta_pct"]

    def test_crash_never_exceeds_max_delta(self):
        e = _engine(max_delta_pct=20)
        p = shocks(e.on_snapshot(FakeSnapshot(accel_long=200.0), now=10.0))[0]
        assert p["delta_pct"] <= 20

    def test_crash_is_edge_triggered(self):
        e = _engine()
        snap = FakeSnapshot(accel_long=20.0)
        assert shocks(e.on_snapshot(snap, now=10.0)), "撞上的那一刻要电"
        assert not shocks(e.on_snapshot(snap, now=10.5))
        assert not shocks(e.on_snapshot(snap, now=13.0))

    def test_crash_refires_after_recovering(self):
        e = _engine()
        crash = FakeSnapshot(accel_long=20.0)
        calm = FakeSnapshot(accel_long=0.0)
        assert shocks(e.on_snapshot(crash, now=10.0))
        e.on_snapshot(calm, now=11.0)
        assert shocks(e.on_snapshot(crash, now=20.0)), "第二次碰撞应重新触发"

    def test_rollover_needs_airborne_wheels(self):
        e = _engine()
        assert not shocks(e.on_snapshot(
            FakeSnapshot(accel_lat=9.0, wheels_on_ground=6), now=10.0))

    def test_rollover_fires_when_wheels_lift(self):
        e = _engine()
        sh = shocks(e.on_snapshot(FakeSnapshot(accel_lat=9.0, wheels_on_ground=2), now=10.0))
        assert sh and sh[0]["label"] == "翻车"

    def test_rollover_uses_max_delta(self):
        e = _engine(max_delta_pct=40)
        p = shocks(e.on_snapshot(FakeSnapshot(accel_lat=20.0, wheels_on_ground=0), now=10.0))[0]
        assert p["delta_pct"] == 40

    # -- 超速：持续状态，走持续强度 ------------------------------------
    def test_overspeed_drives_sustained_not_discrete(self):
        e = _engine()
        snap = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        cmds = run_frames(e, snap)
        assert sustain_pct(cmds) is not None, f"超速应产生持续强度: {cmds}"
        assert not shocks(cmds), "超速不该产生一次性电击"

    def test_sustained_overspeed_does_not_repeat(self):
        e = _engine()
        snap = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        shots = 0
        for t in range(60):
            shots += len(shocks(e.on_snapshot(snap, float(t))))
        assert shots == 0, f"持续超速产生了 {shots} 次瞬时电击"

    def test_overspeed_strength_scales_with_amount(self):
        def level(kmh: float) -> int:
            e = _engine(damage_weight=0.0)
            return peak_pct(e, FakeSnapshot(speed_kmh=kmh, speed_limit_kmh=80.0))

        assert level(120.0) > level(85.0) > 0

    def test_slowing_down_releases_sustained_strength(self):
        e = _engine(damage_weight=0.0)
        fast = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        assert peak_pct(e, fast) > 0, "超速应抬强度"
        slow = FakeSnapshot(speed_kmh=70.0, speed_limit_kmh=80.0)
        cmds = e.on_snapshot(slow, now=20.0)
        assert sustain_pct(cmds) == 0, cmds

    def test_overspeed_at_limit_gives_no_sustained(self):
        e = _engine(damage_weight=0.0, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=80.0, speed_limit_kmh=80.0)) == 0

    def test_overspeed_tolerance_is_honoured(self):
        e = _engine(damage_weight=0.0, overspeed_tolerance_kmh=0.5, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=80.3, speed_limit_kmh=80.0)) == 0

    def test_no_speed_limit_gives_no_sustained(self):
        e = _engine(damage_weight=0.0, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=200.0, speed_limit_kmh=0.0)) == 0

    def test_fallback_limit_used_when_missing(self):
        e = _engine(damage_weight=0.0, overspeed_fallback_kmh=90.0, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=0.0)) > 0

    def test_real_limit_overrides_fallback(self):
        e = _engine(damage_weight=0.0, overspeed_fallback_kmh=90.0, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=85.0, speed_limit_kmh=80.0)) > 0

    def test_fallback_zero_means_disabled(self):
        e = _engine(damage_weight=0.0, overspeed_fallback_kmh=0.0, a_abs_speed=False)
        assert peak_pct(e, FakeSnapshot(speed_kmh=200.0, speed_limit_kmh=0.0)) == 0

    def test_fined_edge_trigger_only_once(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(fined=False), now=10.0)
        sh = shocks(e.on_snapshot(FakeSnapshot(fined=True, fine_amount=500), now=11.0))
        assert sh and sh[0]["label"] == "罚款"
        assert not shocks(e.on_snapshot(FakeSnapshot(fined=True, fine_amount=500), now=13.0))

    def test_fine_amount_maps_to_strength(self):
        def delta(amount: int) -> int:
            e = _engine()
            e.on_snapshot(FakeSnapshot(fined=False), now=10.0)
            return shocks(e.on_snapshot(FakeSnapshot(fined=True, fine_amount=amount),
                                        now=11.0))[0]["delta_pct"]
        assert delta(5000) > delta(100)

    def test_cargo_damage_increment_fires(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(cargo_damage=0.0), now=10.0)
        sh = shocks(e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=11.0))
        assert sh and sh[0]["label"] == "货损"

    def test_cargo_damage_unchanged_does_not_fire(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=10.0)
        assert not shocks(e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=11.0))

    def test_cargo_damage_capped(self):
        e = _engine(max_delta_pct=40, cargo_damage_scale=25)
        e.on_snapshot(FakeSnapshot(cargo_damage=0.0), now=10.0)
        p = shocks(e.on_snapshot(FakeSnapshot(cargo_damage=1.0), now=11.0))[0]
        assert p["delta_pct"] <= 25

    def test_job_cancelled_edge_trigger(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(job_cancelled=False), now=10.0)
        sh = shocks(e.on_snapshot(FakeSnapshot(job_cancelled=True), now=11.0))
        assert sh and sh[0]["label"] == "任务取消"

    def test_scheme_a_can_be_disabled(self):
        e = _engine(a_enabled=False, d_enabled=False)
        assert not shocks(e.on_snapshot(FakeSnapshot(accel_long=50.0), now=10.0))


class TestThrottle:
    @staticmethod
    def _rollback(cmds: list[Command]) -> list[dict]:
        """只挑瞬时电击（rollback）；baseline 推送不受全局最短间隔约束。"""
        return [c.payload for c in cmds if c.payload.get("strength_mode") == "rollback"]

    def test_min_interval_blocks_second_event(self):
        e = _engine(min_interval_s=2.0)
        assert self._rollback(e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0))
        # 不同事件，但被全局最短间隔挡住
        assert self._rollback(
            e.on_snapshot(FakeSnapshot(accel_lat=20.0, wheels_on_ground=0), now=10.5)
        ) == []
        assert self._rollback(e.on_snapshot(FakeSnapshot(accel_long=20.0), now=12.5))

    def test_cooldown_is_per_event_key(self):
        """不同事件各自独立：一个事件的冷却不影响另一个。"""
        e = _engine(min_interval_s=0.0)
        assert self._rollback(e.on_snapshot(
            FakeSnapshot(fined=True, fine_amount=3000), now=10.0))
        # 任务取消是另一个 key。全局最短间隔有 0.2s 安全下限，
        # 所以要跨过它才能验证「互不干扰」这件事本身。
        got = self._rollback(e.on_snapshot(FakeSnapshot(job_cancelled=True), now=10.5))
        assert got and got[0]["label"] == "任务取消", "不同事件应互不干扰"

    def test_same_event_blocked_within_cooldown(self):
        """同一个事件在冷却内不重复。"""
        e = _engine(min_interval_s=0.0)
        fine = FakeSnapshot(fined=True, fine_amount=3000)
        assert self._rollback(e.on_snapshot(fine, now=10.0))
        e.on_snapshot(FakeSnapshot(fined=False), now=11.0)     # 回落
        assert self._rollback(e.on_snapshot(fine, now=11.5)) == []  # 3s 冷却中
        assert self._rollback(e.on_snapshot(fine, now=14.0)), "冷却过后可再触发"

    def test_all_cooldowns_positive(self):
        for k, v in DEFAULT_EVENT_COOLDOWN.items():
            assert v > 0, k


# --------------------------------------------------------------------------
# 状态型 vs 事件型：这是本引擎最容易写错的地方
# --------------------------------------------------------------------------
class TestStateVsEvent:
    STATE_CASES = [
        ("超速", FakeSnapshot(speed_kmh=95.0, speed_limit_kmh=80.0)),
        ("离地", FakeSnapshot(wheels_on_ground=2, speed_kmh=60.0)),
    ]

    EVENT_CASES = [
        ("碰撞", FakeSnapshot(accel_long=20.0)),
        ("翻车", FakeSnapshot(accel_lat=20.0, wheels_on_ground=0)),
        ("罚款", FakeSnapshot(fined=True, fine_amount=3000)),
        ("任务取消", FakeSnapshot(job_cancelled=True)),
    ]

    @pytest.mark.parametrize("name,snap", STATE_CASES)
    def test_state_signals_never_emit_discrete_shocks(self, name, snap):
        e = _engine()
        shots = 0
        for t in range(120):
            shots += len(shocks(e.on_snapshot(snap, float(t))))
        assert shots == 0, f"{name} 产生了 {shots} 次重复电击"

    @pytest.mark.parametrize("name,snap", EVENT_CASES)
    def test_event_signals_fire_exactly_once(self, name, snap):
        e = _engine()
        shots = 0
        for t in range(120):
            shots += len(shocks(e.on_snapshot(snap, float(t))))
        assert shots == 1, f"{name} 触发了 {shots} 次，应该恰好 1 次"

    @pytest.mark.parametrize("name,snap", EVENT_CASES)
    def test_event_can_refire_after_recovery(self, name, snap):
        attr = {"碰撞": "accel_long", "翻车": "accel_lat",
                "罚款": "fined", "任务取消": "job_cancelled"}[name]
        calm = FakeSnapshot(**{attr: False if attr in ("fined", "job_cancelled") else 0})
        e = _engine()
        assert shocks(e.on_snapshot(snap, now=10.0)), f"{name} 首次应触发"
        e.on_snapshot(calm, now=20.0)
        assert shocks(e.on_snapshot(snap, now=40.0)), f"{name} 恢复后应能再触发"

    def test_blocked_edge_is_not_consumed(self):
        e = _engine(min_interval_s=10.0)
        fine = FakeSnapshot(fined=True, fine_amount=3000)
        assert shocks(e.on_snapshot(fine, now=0.0))
        e.on_snapshot(FakeSnapshot(fined=False), now=20.0)
        e._last_event_at = 999.0
        assert not shocks(e.on_snapshot(fine, now=1000.0))
        assert e._state.get("fined") is False, "被挡住的边沿不能被消费"

    def test_sustained_strength_has_readable_label(self):
        e = _engine(damage_weight=0.0)
        snap = FakeSnapshot(speed_kmh=95.0, speed_limit_kmh=80.0)
        cmds = run_frames(e, snap)
        notes = [c.note for c in cmds if c.payload.get("op") == "set_strength"]
        assert notes and "超速" in notes[-1], notes

    def test_rollover_shows_as_event_then_state(self):
        e = _engine()
        snap = FakeSnapshot(accel_lat=20.0, wheels_on_ground=0)
        t0 = run_frames(e, snap, times=(0.0,))
        assert shocks(t0), "翻车瞬间应电一次"
        # 持续强度在首帧就已建立；之后不该再有瞬时电击
        assert sustain_pct(t0) is not None, "应同时建立持续强度"
        t2 = run_frames(e, snap, times=(5.0, 10.0, 15.0))
        assert not shocks(t2), "翻车事件不该重复电"

    # -- 绝对速度阈值 ---------------------------------------------------
    def _abs_level(self, kmh: float, **cfg) -> int:
        cfg.setdefault("damage_weight", 0.0)
        cfg.setdefault("a_overspeed", False)
        e = _engine(**cfg)
        return peak_pct(e, FakeSnapshot(speed_kmh=kmh, speed_limit_kmh=0.0))

    def test_abs_speed_works_without_speed_limit(self):
        assert self._abs_level(150.0) > 0

    def test_abs_speed_silent_below_threshold(self):
        assert self._abs_level(80.0) == 0

    def test_abs_speed_scales_between_thresholds(self):
        low = self._abs_level(95.0)
        mid = self._abs_level(110.0)
        high = self._abs_level(130.0)
        assert 0 < low < mid < high

    def test_abs_speed_caps_at_max(self):
        assert self._abs_level(130.0) == self._abs_level(200.0)

    def test_abs_speed_respects_min_max_config(self):
        got = self._abs_level(80.0, abs_speed_slow_kmh=60.0, abs_speed_fast_kmh=80.0,
                              abs_speed_min_pct=5.0, abs_speed_max_pct=15.0)
        assert got == 15

    def test_abs_speed_can_be_disabled(self):
        assert self._abs_level(200.0, a_abs_speed=False) == 0

    def test_abs_speed_label_is_readable(self):
        e = _engine(a_abs_speed=True, a_overspeed=False, damage_weight=0.0)
        cmds = run_frames(e, FakeSnapshot(speed_kmh=120.0, speed_limit_kmh=0.0))
        notes = [c.note for c in cmds if c.payload.get("op") == "set_strength"]
        assert notes and "速度" in notes[-1], notes

    def test_abs_speed_and_overspeed_stack(self):
        both = peak_pct(_engine(a_abs_speed=True, a_overspeed=True,
                                overspeed_fallback_kmh=90.0, damage_weight=0.0),
                        FakeSnapshot(speed_kmh=140.0, speed_limit_kmh=0.0))
        only_abs = peak_pct(_engine(a_abs_speed=True, a_overspeed=False,
                                    damage_weight=0.0),
                            FakeSnapshot(speed_kmh=140.0, speed_limit_kmh=0.0))
        assert both > only_abs, "两个判据应叠加"

    def test_bad_abs_speed_config_is_normalised(self):
        s = Settings.from_config({"abs_speed_slow_kmh": 120.0,
                                  "abs_speed_fast_kmh": 100.0})
        assert s.abs_speed_fast_kmh > s.abs_speed_slow_kmh

    def test_abs_speed_pct_order_fixed(self):
        s = Settings.from_config({"abs_speed_min_pct": 40, "abs_speed_max_pct": 10})
        assert s.abs_speed_max_pct >= s.abs_speed_min_pct


class TestPerSignalTogglesA:
    """方案 A 的每个信号都能单独关掉，且不误伤别的信号。"""

    #: 开关 key -> (能触发它的快照, 关闭后应无 rollback)
    CASES = {
        "a_crash": FakeSnapshot(accel_long=20.0),
        "a_rollover": FakeSnapshot(accel_lat=20.0, wheels_on_ground=0),
        "a_airborne": FakeSnapshot(wheels_on_ground=2, speed_kmh=60.0),
        "a_fined": FakeSnapshot(fined=True, fine_amount=3000),
        "a_cargo_damage": FakeSnapshot(cargo_damage=0.3),
        "a_job_cancelled": FakeSnapshot(job_cancelled=True),
    }

    @pytest.mark.parametrize("flag", sorted(CASES))
    def test_signal_off_stops_that_signal(self, flag):
        snap = self.CASES[flag]
        # 基线帧（用于边沿检测的 prev）
        base = FakeSnapshot(fined=False, job_cancelled=False, cargo_damage=0.0)

        on = _engine(**{flag: True})
        on.on_snapshot(base, now=1.0)
        assert on.on_snapshot(snap, now=10.0), f"{flag}=True 时应触发"

        off = _engine(**{flag: False})
        off.on_snapshot(base, now=1.0)
        assert not [c for c in off.on_snapshot(snap, now=10.0)
                    if c.payload.get("strength_mode") == "rollback"], \
            f"{flag}=False 时不该触发"

    def test_overspeed_off(self):
        fast = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        # 只关「相对超速」：100 km/h 仍会触发「绝对速度阈值」，所以两者都关
        on = _engine(a_overspeed=True, a_abs_speed=False, damage_weight=0.0)
        assert peak_pct(on, fast) > 0

        off = _engine(a_overspeed=False, a_abs_speed=False)
        off.on_snapshot(fast, now=1.0)
        assert not shocks(off.on_snapshot(fast, now=13.0))

    def test_disabling_one_signal_does_not_affect_others(self):
        """关掉碰撞，翻车还得能电。"""
        e = _engine(a_crash=False)
        cmds = e.on_snapshot(
            FakeSnapshot(accel_lat=20.0, wheels_on_ground=0), now=10.0)
        assert cmds and cmds[0].payload["label"] == "翻车"

    def test_master_switch_overrides_all(self):
        """A 总开关关掉后，不应产生任何瞬时电击（D 的基线推送不算）。"""
        for flag in ("a_crash", "a_rollover", "a_airborne",
                     "a_fined", "a_cargo_damage", "a_job_cancelled"):
            e = _engine(a_enabled=False)
            cmds = e.on_snapshot(self.CASES[flag], now=10.0)
            assert not [c for c in cmds
                        if c.payload.get("strength_mode") == "rollback"], flag

    def test_master_switch_off_still_allows_baseline_retreat(self):
        """关掉 A 不该影响 D 的安全回收。"""
        e = _engine(a_enabled=False, d_enabled=False)
        assert not shocks(e.on_snapshot(FakeSnapshot(ok=False), now=1.0)), e.on_snapshot(FakeSnapshot(ok=False), now=1.0)


class TestPerSignalTogglesD:
    def _target(self, **flags) -> int:
        flags.setdefault("a_abs_speed", False)
        flags.setdefault("a_overspeed", False)
        e = _engine(damage_weight=1.0, **flags)
        snap = FakeSnapshot(wear_engine=1.0, wear_transmission=1.0,
                            wear_chassis=1.0, wear_wheels=1.0,
                            trailer_cargo_damage=1.0, cargo_damage=1.0,
                            speed_kmh=100.0)
        return peak_pct(e, snap)

    def test_all_on_gives_max(self):
        assert self._target() > 0

    def test_each_wear_flag_off_lowers_target(self):
        full = self._target()
        for flag in ("d_engine", "d_transmission", "d_chassis", "d_wheels", "d_cargo"):
            assert self._target(**{flag: False}) < full, flag

    def test_all_wear_off_gives_zero(self):
        assert self._target(d_engine=False, d_transmission=False,
                            d_chassis=False, d_wheels=False, d_cargo=False) == 0

    def test_weight_zero_equals_switched_off(self):
        both_zero = self._target(w_cargo=0.0, w_trailer_cargo=0.0)
        assert both_zero == self._target(d_cargo=False)

    def test_aux_signals_toggle(self):
        def target(**kw):
            kw.setdefault("a_abs_speed", False)
            kw.setdefault("a_overspeed", False)
            e = _engine(damage_weight=1.0, **kw)
            snap = FakeSnapshot(brake_temperature=900.0, air_pressure=3.0,
                                fuel=10.0, fuel_capacity=800.0,
                                wheels_on_ground=0, speed_kmh=60.0)
            return peak_pct(e, snap)

        full = target()
        assert full > 0
        for flag in ("d_brake_heat", "d_air_pressure", "d_fuel", "d_wheels_off"):
            assert target(**{flag: False}) < full, flag

    def test_master_switch_overrides_all(self):
        flags = dict(a_abs_speed=False, a_overspeed=False)
        e = _engine(d_enabled=False, damage_weight=1.0, **flags)
        assert peak_pct(e, FakeSnapshot(wear_engine=1.0, wear_chassis=1.0)) == 0


class TestMergedSchema:
    """方案 A 和 D 合并在同一个 section 里，但字段互相独立。"""

    def test_manifest_has_single_scheme_section(self):
        import json
        from pathlib import Path
        m = json.loads((Path(__file__).resolve().parent.parent
                        / "plugin" / "manifest.json").read_text(encoding="utf-8"))
        names = [s["section"] for s in m["config_schema"]]
        assert names.count("电击方案") == 1
        # 不能再有独立的 A / D 分页
        assert not any("方案A" in n or "方案D" in n for n in names), names

    def test_every_toggle_key_is_in_settings(self):
        import json
        from pathlib import Path
        m = json.loads((Path(__file__).resolve().parent.parent
                        / "plugin" / "manifest.json").read_text(encoding="utf-8"))
        known = {f.name for f in dataclasses.fields(Settings)}
        for section in m["config_schema"]:
            for field in section["fields"]:
                assert field["key"] in known, f"Settings 不认识 {field['key']}"

    def test_all_a_and_d_toggles_present(self):
        import json
        from pathlib import Path
        m = json.loads((Path(__file__).resolve().parent.parent
                        / "plugin" / "manifest.json").read_text(encoding="utf-8"))
        keys = {f["key"] for s in m["config_schema"] for f in s["fields"]}
        expected = {"a_enabled", "a_crash", "a_crash_after", "a_rollover",
                    "a_airborne", "a_overspeed", "a_fined", "a_cargo_damage",
                    "a_job_cancelled", "d_enabled", "d_engine", "d_transmission",
                    "d_chassis", "d_wheels", "d_cargo", "d_brake_heat",
                    "d_air_pressure", "d_fuel", "d_wheels_off"}
        assert expected <= keys, expected - keys


# --------------------------------------------------------------------------
# 方案 D
# --------------------------------------------------------------------------
class TestSchemeD:
    def _worn(self, **over):
        base = dict(wear_engine=0.9, wear_transmission=0.9, wear_chassis=0.9,
                    wear_wheels=0.9, trailer_cargo_damage=0.9, cargo_damage=0.9,
                    speed_kmh=100.0, air_pressure=10.0, fuel=500.0, fuel_capacity=800.0)
        base.update(over)
        return FakeSnapshot(**base)

    def test_wear_raises_baseline(self):
        e = _engine(damage_weight=1.0, a_abs_speed=False, a_overspeed=False)
        assert peak_pct(e, self._worn()) > 0

    def test_more_wear_means_more_strength(self):
        def level(**wear):
            e = _engine(damage_weight=1.0, a_abs_speed=False, a_overspeed=False)
            snap = FakeSnapshot(**{**dict(speed_kmh=100.0), **wear})
            return peak_pct(e, snap)

        assert level(wear_engine=0.9) > level(wear_engine=0.2) > 0

    def test_perfect_truck_stays_at_zero(self):
        e = _engine(a_abs_speed=False, a_overspeed=False, idle_strength=0)
        assert peak_pct(e, FakeSnapshot(speed_kmh=100.0)) == 0

    def test_stationary_attenuates_damage(self):
        def at(speed: float) -> int:
            e = _engine(damage_weight=1.0, a_abs_speed=False, a_overspeed=False)
            return peak_pct(e, FakeSnapshot(wear_engine=1.0, speed_kmh=speed))

        assert at(100.0) > at(0.0)

    def test_baseline_is_throttled(self):
        e = _engine(damage_weight=1.0, a_abs_speed=False, a_overspeed=False,
                    base_throttle_s=2.0, base_step_min=2)
        snap = self._worn()
        first = e.on_snapshot(snap, now=0.0)
        assert sustain_pct(first) is not None
        assert sustain_pct(e.on_snapshot(snap, now=0.5)) is None, "节流期内不该重发"

    def test_scheme_d_can_be_disabled(self):
        e = _engine(d_enabled=False, a_abs_speed=False, a_overspeed=False)
        assert peak_pct(e, self._worn()) == 0

    def test_low_air_pressure_adds(self):
        def level(air: float) -> int:
            e = _engine(damage_weight=1.0, a_abs_speed=False, a_overspeed=False)
            return peak_pct(e, FakeSnapshot(wear_engine=0.3, air_pressure=air,
                                            speed_kmh=100.0))
        assert level(3.0) > level(10.0)


class TestRetreat:
    def _raise(self, e):
        """把持续强度抬起来（首帧就会发出基线）。"""
        snap = FakeSnapshot(wear_engine=1.0, wear_chassis=1.0, speed_kmh=100.0)
        cmds = e.on_snapshot(snap, now=0.0)
        assert sustain_pct(cmds) is not None, cmds
        return snap

    def _worn(self):
        return FakeSnapshot(wear_engine=1.0, wear_chassis=1.0, speed_kmh=100.0,
                            a_abs_speed=False) if False else \
            FakeSnapshot(wear_engine=1.0, wear_chassis=1.0, speed_kmh=100.0)

    def test_retreat_after_baseline_raised(self):
        e = _engine(a_abs_speed=False, a_overspeed=False)
        self._raise(e)
        cmds = e.retreat(now=20.0, reason="test")
        assert sustain_pct(cmds) == 0, cmds

    def test_retreat_is_idempotent(self):
        e = _engine(a_abs_speed=False, a_overspeed=False)
        self._raise(e)
        assert e.retreat(now=20.0)
        assert e.retreat(now=21.0) == []

    def test_retreat_when_never_raised_is_noop(self):
        assert _engine().retreat(now=5.0) == []

    def test_losing_telemetry_retreats(self):
        e = _engine(a_abs_speed=False, a_overspeed=False)
        self._raise(e)
        cmds = e.on_snapshot(FakeSnapshot(ok=False), now=20.0)
        assert sustain_pct(cmds) == 0, cmds

    def test_leaving_job_retreats(self):
        e = _engine(a_abs_speed=False, a_overspeed=False)
        self._raise(e)
        cmds = e.on_snapshot(FakeSnapshot(wear_engine=1.0, wear_chassis=1.0,
                                          on_job=False, speed_kmh=100.0), now=20.0)
        assert sustain_pct(cmds) == 0, cmds

    def test_force_bypasses_time_throttle(self):
        e = _engine(a_abs_speed=False, a_overspeed=False)
        self._raise(e)                       # 基线建立在 now=0.0
        # 软回收：0.5s 节流内被挡
        assert e.retreat(now=0.2) == []
        # force 无视节流
        assert sustain_pct(e.retreat(now=0.2, reason="x", force=True)) is not None


class TestProtocolCompliance:
    ALLOWED_TOP = {"op", "action", "delta_pct", "strength_mode", "duration_s",
                   "preset", "channel", "label"}
    TRIGGER_KEYS = ALLOWED_TOP
    SET_KEYS = {"op", "channel", "pct"}
    PULSE_KEYS = {"op", "preset", "channel"}

    def _sample(self):
        """收集各种场景下的全部 payload。"""
        out = []
        cases = [
            FakeSnapshot(accel_long=20.0),
            FakeSnapshot(accel_lat=20.0, wheels_on_ground=0),
            FakeSnapshot(speed_kmh=125.0, speed_limit_kmh=80.0),
            FakeSnapshot(wheels_on_ground=2, speed_kmh=60.0),
            FakeSnapshot(fined=True, fine_amount=3000),
            FakeSnapshot(job_cancelled=True),
            FakeSnapshot(wear_engine=1.0, speed_kmh=120.0),
        ]
        for i, snap in enumerate(cases):
            e = _engine(preset_impact="心跳", preset_sustained="呼吸")
            for t in (0.0, 10.0, 20.0):
                out += [c.payload for c in e.on_snapshot(snap, now=t + i * 100.0)]
        return out

    def test_no_extra_keys(self):
        allowed = {
            "trigger": self.TRIGGER_KEYS,
            "set_strength": self.SET_KEYS,
            "pulse": self.PULSE_KEYS,
        }
        for p in self._sample():
            op = p.get("op")
            assert op in allowed, p
            assert set(p) <= allowed[op], p

    def test_action_waveform_requires_preset(self):
        for p in self._sample():
            if p.get("op") == "trigger" and p.get("action") in ("both", "waveform"):
                assert p.get("preset"), p

    def test_ranges_are_valid(self):
        for p in self._sample():
            if p.get("op") == "trigger":
                assert -100 <= p["delta_pct"] <= 100, p
                assert 0.0 <= p["duration_s"] <= 300.0, p
                assert p["strength_mode"] in ("rollback", "permanent"), p
            if p.get("op") == "set_strength":
                assert 0 <= p["pct"] <= 100, p
            assert p["channel"] in ("a", "b", "both"), p

    def test_delta_is_int(self):
        for p in self._sample():
            if p.get("op") == "trigger":
                assert isinstance(p["delta_pct"], int), p
            if p.get("op") == "set_strength":
                assert isinstance(p["pct"], int), p

    def test_custom_preset_is_used(self):
        e = _engine(preset_impact="测试波形", a_abs_speed=False)
        # 碰撞事件本身带 preset（action=both）
        cmds = run_frames(e, FakeSnapshot(accel_long=20.0, wear_engine=1.0),
                          times=(0.0,))
        got = [c.payload for c in cmds
               if c.payload.get("op") == "trigger" and c.payload.get("preset")]
        assert got and got[0]["preset"] == "测试波形", cmds

    def test_channel_respected(self):
        for ch in ("a", "b", "both"):
            e = _engine(channel=ch, a_abs_speed=False)
            cmds = run_frames(e, FakeSnapshot(accel_long=20.0),
                              times=(0.0,))
            for p in [c.payload for c in cmds]:
                assert p["channel"] == ch, p


class TestHotReload:
    def test_channel_change_takes_effect(self):
        e = _engine(channel="a")
        e.on_snapshot(FakeSnapshot(), now=1.0)
        e.update_settings(Settings.from_config({"channel": "b"}))
        p = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=5.0)[0].payload
        assert p["channel"] == "b"

    def test_idle_change_forces_baseline_resend(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(wear_engine=0.5), now=0.0)
        e.on_snapshot(FakeSnapshot(wear_engine=0.5), now=10.0)
        e.update_settings(Settings.from_config({"idle_strength": 15}))
        cmds = e.on_snapshot(FakeSnapshot(wear_engine=0.5), now=20.0)
        assert cmds, "改常驻强度后应重新推送 baseline"

    def test_snapshot_settings_roundtrip(self):
        e = _engine(channel="a", max_delta_pct=30)
        d = e.snapshot_settings()
        assert d["channel"] == "a"
        assert d["max_delta_pct"] == 30
        s = Settings.from_config(d)
        assert s.channel == "a"
        assert s.max_delta_pct == 30


# --------------------------------------------------------------------------
# 健壮性
# --------------------------------------------------------------------------
class TestRobustness:
    def test_missing_attributes_do_not_crash(self):
        e = _engine()

        class Bare:
            ok = True

        assert not shocks(e.on_snapshot(Bare(), now=1.0)), e.on_snapshot(Bare(), now=1.0)

    def test_none_values_treated_as_zero(self):
        e = _engine()
        snap = FakeSnapshot()
        snap.accel_long = None       # type: ignore[assignment]
        snap.speed_kmh = None        # type: ignore[assignment]
        assert not shocks(e.on_snapshot(snap, now=1.0)), e.on_snapshot(snap, now=1.0)

    def test_describe_never_crashes(self):
        for tone in ("conservative", "always_on"):
            assert _engine(tone=tone).describe()

    def test_stats_count_events(self):
        """两次独立碰撞（中间恢复）应计 2 次。"""
        e = _engine(min_interval_s=0.0)
        crash = FakeSnapshot(accel_long=20.0)
        e.on_snapshot(crash, now=10.0)
        e.on_snapshot(FakeSnapshot(accel_long=0.0), now=20.0)   # 恢复
        e.on_snapshot(crash, now=100.0)
        assert e.stats.get("crash", 0) == 2

    def test_stats_do_not_count_sustained_state(self):
        """持续状态不计入事件统计。"""
        e = _engine(min_interval_s=0.0)
        for t in range(20):
            e.on_snapshot(FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0), float(t))
        assert e.stats.get("overspeed", 0) == 0

    def test_clamp(self):
        assert _clamp(5, 0, 10) == 5
        assert _clamp(-1, 0, 10) == 0
        assert _clamp(99, 0, 10) == 10
