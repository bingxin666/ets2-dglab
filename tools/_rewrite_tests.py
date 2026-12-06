"""生成重写后的关键测试类（供 patch 脚本使用）。

持久强度从 trigger+permanent 改成 set_strength 之后，相关断言全部需要重写。
与其逐行打补丁，不如整段替换受影响的类。
"""

TESTS = {}

TESTS["TestSchemeA"] = '''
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
        e.on_snapshot(fast, now=0.0)
        assert peak_pct(e, fast) > 0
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
'''

TESTS["TestStateVsEvent"] = '''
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
        t0 = e.on_snapshot(snap, now=0.0)
        assert shocks(t0), "翻车瞬间应电一次"
        t1 = e.on_snapshot(snap, now=5.0)
        assert any(c.payload.get("op") == "set_strength" for c in t1), "之后应转为持续"
        t2 = e.on_snapshot(snap, now=10.0)
        assert not shocks(t2)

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
'''

TESTS["TestSchemeD"] = '''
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
'''

TESTS["TestPerSignalTogglesD"] = '''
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
'''

TESTS["TestRetreat"] = '''
class TestRetreat:
    def _raise(self, e):
        """把持续强度抬起来。"""
        snap = FakeSnapshot(wear_engine=1.0, wear_chassis=1.0, speed_kmh=100.0)
        e.on_snapshot(snap, now=0.0)
        assert sustain_pct(e.on_snapshot(snap, now=10.0)) is not None
        return snap

    def _worn(self):
        return FakeSnapshot(wear_engine=1.0, wear_chassis=1.0, speed_kmh=100.0,
                            a_abs_speed=False) if False else \\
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
        self._raise(e)
        assert e.retreat(now=10.2) == []
        assert e.retreat(now=10.2, reason="x", force=True)
'''

TESTS["TestProtocolCompliance"] = '''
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
        cmds = run_frames(e, FakeSnapshot(accel_long=20.0))
        assert waves(cmds) and waves(cmds)[0]["preset"] == "测试波形"

    def test_channel_respected(self):
        for ch in ("a", "b", "both"):
            e = _engine(channel=ch, a_abs_speed=False)
            cmds = run_frames(e, FakeSnapshot(accel_long=20.0),
                              times=(0.0,))
            for p in [c.payload for c in cmds]:
                assert p["channel"] == ch, p
'''

if __name__ == "__main__":
    import json
    print(json.dumps({k: len(v.splitlines()) for k, v in TESTS.items()}))
