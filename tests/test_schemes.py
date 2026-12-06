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
        assert s.tone == "conservative"
        assert s.channel == "both"

    def test_unknown_keys_ignored(self):
        s = Settings.from_config({"nope": 1, "channel": "a"})
        assert s.channel == "a"

    def test_bad_values_fall_back(self):
        s = Settings.from_config({"channel": "z", "tone": "wat", "idle_strength": 999})
        assert s.channel == "both"
        assert s.tone == "conservative"
        assert s.idle_strength == 100  # 钳制，不是回落

    def test_always_on_raises_floor(self):
        s = Settings.from_config({"tone": "always_on"})
        assert s.idle_strength >= 8
        assert s.damage_weight == 1.0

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
        assert e.on_snapshot(FakeSnapshot(ok=False), now=1.0) == []

    def test_paused_emits_nothing(self):
        e = _engine()
        assert e.on_snapshot(FakeSnapshot(paused=True), now=1.0) == []

    def test_not_on_job_emits_nothing(self):
        e = _engine()
        snap = FakeSnapshot(on_job=False, accel_long=50.0)
        assert e.on_snapshot(snap, now=1.0) == []

    def test_not_on_job_disabled_still_fires(self):
        e = _engine(require_on_job=False)
        snap = FakeSnapshot(on_job=False, accel_long=20.0)
        cmds = e.on_snapshot(snap, now=1.0)
        assert cmds, "关掉 require_on_job 后应当能触发"

    def test_idle_frame_emits_nothing(self):
        e = _engine()
        assert e.on_snapshot(FakeSnapshot(), now=1.0) == []


# --------------------------------------------------------------------------
# 方案 A
# --------------------------------------------------------------------------
class TestSchemeA:
    def test_crash_triggers_rollback(self):
        e = _engine()
        cmds = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)
        assert len(cmds) == 1
        p = cmds[0].payload
        assert p["op"] == "trigger"
        assert p["strength_mode"] == "rollback"
        assert p["delta_pct"] > 0
        assert p["label"] == "碰撞"

    def test_harder_crash_is_stronger(self):
        soft = _engine().on_snapshot(FakeSnapshot(accel_long=9.0), now=10.0)[0].payload
        hard = _engine().on_snapshot(FakeSnapshot(accel_long=30.0), now=10.0)[0].payload
        assert hard["delta_pct"] > soft["delta_pct"]

    def test_crash_never_exceeds_max_delta(self):
        e = _engine(max_delta_pct=20)
        p = e.on_snapshot(FakeSnapshot(accel_long=200.0), now=10.0)[0].payload
        assert p["delta_pct"] <= 20

    def test_crash_cooldown(self):
        e = _engine()
        snap = FakeSnapshot(accel_long=20.0)
        assert e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=10.5) == []
        assert e.on_snapshot(snap, now=13.0), "冷却过后应能再次触发"

    def test_rollover_needs_airborne_wheels(self):
        e = _engine()
        # 横向冲击够大但轮子还在地上 -> 不判翻车
        assert e.on_snapshot(FakeSnapshot(accel_lat=9.0, wheels_on_ground=6), now=10.0) == []

    def test_rollover_fires_when_wheels_lift(self):
        e = _engine()
        cmds = e.on_snapshot(FakeSnapshot(accel_lat=9.0, wheels_on_ground=2), now=10.0)
        assert cmds and cmds[0].payload["label"] == "翻车"

    def test_rollover_uses_max_delta(self):
        e = _engine(max_delta_pct=40)
        p = e.on_snapshot(FakeSnapshot(accel_lat=20.0, wheels_on_ground=0), now=10.0)[0].payload
        assert p["delta_pct"] == 40

    def test_overspeed_needs_hold_time(self):
        e = _engine()
        snap = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        assert e.on_snapshot(snap, now=10.0) == []          # 刚开始超
        assert e.on_snapshot(snap, now=11.0) == []          # 还在等
        cmds = e.on_snapshot(snap, now=12.1)                # 超过 hold
        assert cmds and cmds[0].payload["label"] == "超速"

    def test_overspeed_resets_when_slowing(self):
        e = _engine()
        fast = FakeSnapshot(speed_kmh=100.0, speed_limit_kmh=80.0)
        e.on_snapshot(fast, now=10.0)
        e.on_snapshot(fast, now=11.0)
        e.on_snapshot(FakeSnapshot(speed_kmh=70.0, speed_limit_kmh=80.0), now=11.5)
        # 重新超速要从头计时
        assert e.on_snapshot(fast, now=12.0) == []
        assert e.on_snapshot(fast, now=14.1)

    def test_overspeed_scales_with_amount(self):
        def delta(kmh: float) -> int:
            e = _engine()
            snap = FakeSnapshot(speed_kmh=kmh, speed_limit_kmh=80.0)
            e.on_snapshot(snap, now=10.0)
            return e.on_snapshot(snap, now=13.0)[0].payload["delta_pct"]

        assert delta(120.0) > delta(85.0)

    # -- 超速阈值：只要超过限速就触发（用户要求）-------------------------
    def test_overspeed_fires_on_just_over_limit(self):
        """超 0% —— 只要比限速快一点点就触发，不需要超 15%。"""
        e = _engine()
        snap = FakeSnapshot(speed_kmh=81.0, speed_limit_kmh=80.0)   # 超 1 km/h
        e.on_snapshot(snap, now=10.0)
        cmds = e.on_snapshot(snap, now=13.0)
        assert cmds and cmds[0].payload["label"] == "超速"

    def test_overspeed_at_exact_limit_does_not_fire(self):
        """正好等于限速不算超速。"""
        e = _engine()
        snap = FakeSnapshot(speed_kmh=80.0, speed_limit_kmh=80.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0) == []

    def test_overspeed_below_limit_does_not_fire(self):
        e = _engine()
        snap = FakeSnapshot(speed_kmh=79.0, speed_limit_kmh=80.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0) == []

    def test_overspeed_tolerance_configurable_to_zero(self):
        """容差设 0：超 0.1 km/h 就触发。"""
        e = _engine(overspeed_tolerance_kmh=0.0)
        snap = FakeSnapshot(speed_kmh=80.1, speed_limit_kmh=80.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0)

    def test_overspeed_within_default_tolerance_is_quiet(self):
        """默认 0.5 km/h 容差内不触发，避免定速巡航在临界线抖动连续电。"""
        e = _engine()
        snap = FakeSnapshot(speed_kmh=80.3, speed_limit_kmh=80.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0) == []

    def test_overspeed_is_absolute_not_ratio(self):
        """低速路也灵敏：限速 20 超 2 km/h 就该触发（按比例 1.15 需要超 3）。"""
        e = _engine()
        snap = FakeSnapshot(speed_kmh=22.0, speed_limit_kmh=20.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0)

    def test_no_speed_limit_data_is_quiet(self):
        """限速为 0（未采到）时不能把任何速度都判成超速。"""
        e = _engine()
        snap = FakeSnapshot(speed_kmh=200.0, speed_limit_kmh=0.0)
        e.on_snapshot(snap, now=10.0)
        assert e.on_snapshot(snap, now=13.0) == []

    def test_fined_edge_trigger_only_once(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(fined=False), now=10.0)
        cmds = e.on_snapshot(FakeSnapshot(fined=True, fine_amount=500), now=11.0)
        assert cmds and cmds[0].payload["label"] == "罚款"
        # 同一笔罚款持续为 true，不该重复
        assert e.on_snapshot(FakeSnapshot(fined=True, fine_amount=500), now=13.0) == []

    def test_fine_amount_maps_to_strength(self):
        def delta(amount: int) -> int:
            e = _engine()
            e.on_snapshot(FakeSnapshot(fined=False), now=10.0)
            return e.on_snapshot(
                FakeSnapshot(fined=True, fine_amount=amount), now=11.0
            )[0].payload["delta_pct"]

        assert delta(5000) > delta(100)

    def test_cargo_damage_increment_fires(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(cargo_damage=0.0), now=10.0)
        cmds = e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=11.0)
        assert cmds and cmds[0].payload["label"] == "货损"

    def test_cargo_damage_unchanged_does_not_fire(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=10.0)
        assert e.on_snapshot(FakeSnapshot(cargo_damage=0.05), now=11.0) == []

    def test_cargo_damage_capped(self):
        e = _engine(max_delta_pct=40, cargo_damage_scale=25)
        e.on_snapshot(FakeSnapshot(cargo_damage=0.0), now=10.0)
        p = e.on_snapshot(FakeSnapshot(cargo_damage=1.0), now=11.0)[0].payload
        assert p["delta_pct"] <= 25

    def test_job_cancelled_edge_trigger(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(job_cancelled=False), now=10.0)
        cmds = e.on_snapshot(FakeSnapshot(job_cancelled=True), now=11.0)
        assert cmds and cmds[0].payload["label"] == "任务取消"

    def test_scheme_a_can_be_disabled(self):
        e = _engine(a_enabled=False)
        assert e.on_snapshot(FakeSnapshot(accel_long=50.0), now=10.0) == []


# --------------------------------------------------------------------------
# 全局节流 / 冷却
# --------------------------------------------------------------------------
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
        e = _engine(min_interval_s=0.0)
        e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)
        # crash 冷却 2s：0.5s 后同事件不发
        assert self._rollback(e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.5)) == []
        # 但另一个事件 key 能发（余震窗口已过，用超速来验另一个 key）
        fast = FakeSnapshot(speed_kmh=130.0, speed_limit_kmh=80.0)
        t = 20.0
        e.on_snapshot(fast, now=t)
        e.on_snapshot(fast, now=t + 1.0)
        got = self._rollback(e.on_snapshot(fast, now=t + 2.5))
        assert got and got[0]["label"] == "超速"

    def test_all_cooldowns_positive(self):
        for k, v in DEFAULT_EVENT_COOLDOWN.items():
            assert v > 0, k


# --------------------------------------------------------------------------
# 每信号独立开关（用户要求：方案合并成一个 Tab，每个遥测都能单独关）
# --------------------------------------------------------------------------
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
        on = _engine(a_overspeed=True)
        on.on_snapshot(fast, now=1.0)
        assert on.on_snapshot(fast, now=13.0)

        off = _engine(a_overspeed=False)
        off.on_snapshot(fast, now=1.0)
        assert off.on_snapshot(fast, now=13.0) == []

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
        assert e.on_snapshot(FakeSnapshot(ok=False), now=1.0) == []


class TestPerSignalTogglesD:
    """方案 D 的每个信号都能单独关，关掉后该信号不再贡献强度。"""

    def _target(self, **flags) -> int:
        """跑两帧拿 baseline 目标值（用满权重方便比较）。"""
        e = _engine(damage_weight=1.0, **flags)
        snap = FakeSnapshot(wear_engine=1.0, wear_transmission=1.0,
                            wear_chassis=1.0, wear_wheels=1.0,
                            trailer_cargo_damage=1.0, cargo_damage=1.0,
                            speed_kmh=120.0)
        e.on_snapshot(snap, now=0.0)
        for c in e.on_snapshot(snap, now=10.0):
            if c.payload.get("strength_mode") == "permanent":
                return c.payload["delta_pct"]
        return 0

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
        """权重全调 0 与关开关等价。

        注意 d_cargo 同时管「本车货损」和「挂车货损」两个权重，
        所以要把两个都调 0 才等价于关掉它。
        """
        both_zero = self._target(w_cargo=0.0, w_trailer_cargo=0.0)
        switched_off = self._target(d_cargo=False)
        assert both_zero == switched_off

    def test_aux_signals_toggle(self):
        def target(**kw):
            e = _engine(damage_weight=1.0, **kw)
            snap = FakeSnapshot(brake_temperature=900.0, air_pressure=3.0,
                                fuel=10.0, fuel_capacity=800.0,
                                wheels_on_ground=0, speed_kmh=90.0)
            e.on_snapshot(snap, now=0.0)
            for c in e.on_snapshot(snap, now=10.0):
                if c.payload.get("strength_mode") == "permanent":
                    return c.payload["delta_pct"]
            return 0

        full = target()
        assert full > 0
        for flag in ("d_brake_heat", "d_air_pressure", "d_fuel", "d_wheels_off"):
            assert target(**{flag: False}) < full, flag

    def test_master_switch_overrides_all(self):
        e = _engine(d_enabled=False, damage_weight=1.0)
        worn = FakeSnapshot(wear_engine=1.0, wear_chassis=1.0)
        e.on_snapshot(worn, now=0.0)
        assert e.on_snapshot(worn, now=10.0) == []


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
    def _baseline(self, **kw) -> int:
        """跑两帧让 baseline 稳定下来，返回目标强度。"""
        e = _engine(**kw)
        snap = FakeSnapshot(**{k: v for k, v in kw.items()
                               if k in {f.name for f in dataclasses.fields(FakeSnapshot)}})
        e.on_snapshot(snap, now=0.0)          # 首帧只初始化
        cmds = e.on_snapshot(snap, now=10.0)
        return e._last_base_sent if not cmds else cmds[0].payload["delta_pct"]

    def test_wear_raises_baseline(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=0.9, wear_chassis=0.9, wear_wheels=0.9)
        e.on_snapshot(worn, now=0.0)
        cmds = e.on_snapshot(worn, now=10.0)
        assert cmds, "磨损应该抬高持续强度"
        assert cmds[0].payload["strength_mode"] == "permanent"

    def test_more_wear_means_more_strength(self):
        def level(**wear) -> int:
            e = _engine()
            snap = FakeSnapshot(**wear)
            e.on_snapshot(snap, now=0.0)
            for c in e.on_snapshot(snap, now=10.0):
                return c.payload["delta_pct"]
            return 0

        low = level(wear_engine=0.2)
        high = level(wear_engine=0.9)
        assert high > low

    def test_perfect_truck_stays_at_zero(self):
        e = _engine()
        pristine = FakeSnapshot()
        e.on_snapshot(pristine, now=0.0)
        assert e.on_snapshot(pristine, now=10.0) == []

    def test_stationary_attenuates_damage(self):
        def at_speed(kmh: float) -> int:
            e = _engine()
            snap = FakeSnapshot(wear_engine=1.0, speed_kmh=kmh)
            e.on_snapshot(snap, now=0.0)
            for c in e.on_snapshot(snap, now=10.0):
                return c.payload["delta_pct"]
            return 0

        assert at_speed(100.0) > at_speed(0.0)

    def test_baseline_is_throttled(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(wear_engine=1.0), now=0.0)
        first = e.on_snapshot(FakeSnapshot(wear_engine=1.0), now=10.0)
        assert first
        # 立刻再来一帧，baked-in 节流应挡住
        assert e.on_snapshot(FakeSnapshot(wear_engine=1.0), now=10.1) == []

    def test_scheme_d_can_be_disabled(self):
        e = _engine(d_enabled=False)
        worn = FakeSnapshot(wear_engine=1.0, wear_chassis=1.0)
        e.on_snapshot(worn, now=0.0)
        assert e.on_snapshot(worn, now=10.0) == []

    def test_low_air_pressure_adds(self):
        def level(air: float) -> int:
            e = _engine()
            snap = FakeSnapshot(wear_engine=0.3, air_pressure=air)
            e.on_snapshot(snap, now=0.0)
            for c in e.on_snapshot(snap, now=10.0):
                return c.payload["delta_pct"]
            return 0

        assert level(3.0) > level(10.0)


# --------------------------------------------------------------------------
# 回收 / 急停
# --------------------------------------------------------------------------
class TestRetreat:
    def test_retreat_after_baseline_raised(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=1.0)
        e.on_snapshot(worn, now=0.0)
        assert e.on_snapshot(worn, now=10.0)
        cmds = e.retreat(now=20.0, reason="test")
        assert cmds and cmds[0].payload["delta_pct"] == -100

    def test_retreat_is_idempotent(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=1.0)
        e.on_snapshot(worn, now=0.0)
        e.on_snapshot(worn, now=10.0)
        assert e.retreat(now=20.0)
        assert e.retreat(now=21.0) == []

    def test_retreat_when_never_raised_is_noop(self):
        e = _engine()
        assert e.retreat(now=5.0) == []

    def test_losing_telemetry_retreats(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=1.0)
        e.on_snapshot(worn, now=0.0)
        e.on_snapshot(worn, now=10.0)
        cmds = e.on_snapshot(FakeSnapshot(ok=False), now=20.0)
        assert cmds and cmds[0].payload["delta_pct"] == -100

    def test_leaving_job_retreats(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=1.0, on_job=True)
        e.on_snapshot(worn, now=0.0)
        e.on_snapshot(worn, now=10.0)
        cmds = e.on_snapshot(FakeSnapshot(wear_engine=1.0, on_job=False), now=20.0)
        assert cmds and cmds[0].payload["delta_pct"] == -100

    def test_force_bypasses_time_throttle(self):
        e = _engine()
        worn = FakeSnapshot(wear_engine=1.0)
        e.on_snapshot(worn, now=0.0)
        e.on_snapshot(worn, now=10.0)
        assert e.retreat(now=10.2) == []          # 被 0.5s 节流挡住
        assert e.retreat(now=10.2, reason="x", force=True)


# --------------------------------------------------------------------------
# 协议合规：payload 只能有 DGHub 允许的键
# --------------------------------------------------------------------------
ALLOWED_TRIGGER_KEYS = {
    "op", "action", "delta_pct", "strength_mode", "duration_s",
    "preset", "channel", "label", "username",
}
ALLOWED_TOP = {"op", "action", "delta_pct", "strength_mode", "duration_s",
               "preset", "channel", "label"}


class TestProtocolCompliance:
    def _sample_payloads(self) -> list[dict]:
        out = []
        cases = [
            FakeSnapshot(accel_long=20.0),
            FakeSnapshot(accel_lat=20.0, wheels_on_ground=0),
            FakeSnapshot(speed_kmh=120.0, speed_limit_kmh=80.0),
            FakeSnapshot(wheels_on_ground=2, speed_kmh=60.0),
        ]
        for i, snap in enumerate(cases):
            e = _engine()
            out += _payloads(e.on_snapshot(snap, now=10.0 + i * 100))
            out += _payloads(e.on_snapshot(FakeSnapshot(cargo_damage=0.3), now=10.5 + i * 100))
        e = _engine()
        e.on_snapshot(FakeSnapshot(fined=False), now=1.0)
        out += _payloads(e.on_snapshot(FakeSnapshot(fined=True, fine_amount=3000), now=2.0))
        out += _payloads(e.on_snapshot(FakeSnapshot(job_cancelled=True), now=5.0))
        e2 = _engine()
        worn = FakeSnapshot(wear_engine=1.0)
        e2.on_snapshot(worn, now=0.0)
        out += _payloads(e2.on_snapshot(worn, now=10.0))
        out += _payloads(e2.retreat(now=30.0))
        return out

    def test_no_extra_keys(self):
        for p in self._sample_payloads():
            assert set(p) <= ALLOWED_TOP, p
            assert p["op"] == "trigger"

    def test_action_waveform_requires_preset(self):
        for p in self._sample_payloads():
            if p["action"] in ("both", "waveform"):
                assert p.get("preset"), p

    def test_ranges_are_valid(self):
        for p in self._sample_payloads():
            assert -100 <= p["delta_pct"] <= 100, p
            assert 0.0 <= p["duration_s"] <= 300.0, p
            assert p["strength_mode"] in ("rollback", "permanent"), p
            assert p["channel"] in ("a", "b", "both"), p
            assert isinstance(p["label"], str)

    def test_delta_is_int(self):
        for p in self._sample_payloads():
            assert isinstance(p["delta_pct"], int), p

    def test_custom_preset_is_used(self):
        e = _engine(preset_impact="测试波形")
        p = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)[0].payload
        assert p["action"] == "both"
        assert p["preset"] == "测试波形"

    def test_channel_respected(self):
        for ch in ("a", "b", "both"):
            e = _engine(channel=ch)
            p = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)[0].payload
            assert p["channel"] == ch


# --------------------------------------------------------------------------
# 热更新
# --------------------------------------------------------------------------
class TestHotReload:
    def test_channel_change_takes_effect(self):
        e = _engine(channel="a")
        e.on_snapshot(FakeSnapshot(), now=1.0)
        e.update_settings(Settings.from_config({"channel": "b"}))
        p = e.on_snapshot(FakeSnapshot(accel_long=20.0), now=5.0)[0].payload
        assert p["channel"] == "b"

    def test_tone_change_forces_baseline_resend(self):
        e = _engine()
        e.on_snapshot(FakeSnapshot(wear_engine=0.5), now=0.0)
        e.on_snapshot(FakeSnapshot(wear_engine=0.5), now=10.0)
        e.update_settings(Settings.from_config({"tone": "always_on"}))
        worn = FakeSnapshot(wear_engine=0.5)
        cmds = e.on_snapshot(worn, now=20.0)
        assert cmds, "换档位后应重新推送 baseline"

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

        assert e.on_snapshot(Bare(), now=1.0) == []

    def test_none_values_treated_as_zero(self):
        e = _engine()
        snap = FakeSnapshot()
        snap.accel_long = None       # type: ignore[assignment]
        snap.speed_kmh = None        # type: ignore[assignment]
        assert e.on_snapshot(snap, now=1.0) == []

    def test_describe_never_crashes(self):
        for tone in ("conservative", "always_on"):
            assert _engine(tone=tone).describe()

    def test_stats_count_events(self):
        e = _engine(min_interval_s=0.0)
        e.on_snapshot(FakeSnapshot(accel_long=20.0), now=10.0)
        e.on_snapshot(FakeSnapshot(accel_long=20.0), now=100.0)
        assert e.stats.get("crash", 0) == 2

    def test_clamp(self):
        assert _clamp(5, 0, 10) == 5
        assert _clamp(-1, 0, 10) == 0
        assert _clamp(99, 0, 10) == 10
