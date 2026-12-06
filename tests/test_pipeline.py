"""端到端集成测试：模拟器 -> 真实共享内存 -> TelemetryReader -> SchemeEngine。

验证三个模块拼起来真的会产生正确的 DGHub 指令，而不是各自单测都过、拼起来不通。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "plugin", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from schemes import SchemeEngine, Settings  # noqa: E402
from sim_telemetry import SimTelemetry  # noqa: E402
from telemetry import TelemetryReader  # noqa: E402


@pytest.fixture()
def pipeline():
    """一条干净的 模拟器 + 读取器 + 引擎 流水线。"""
    sim = SimTelemetry()
    sim.zero()                 # 全零：Makefile/上轮测试可能留下脏数据
    reader = TelemetryReader()
    reader.open()
    engine = SchemeEngine(Settings())
    try:
        yield sim, reader, engine
    finally:
        reader.close()
        sim.close()


def _rollbacks(cmds):
    return [c.payload for c in cmds if c.payload.get("strength_mode") == "rollback"]


class TestPipeline:
    def test_clean_drive_produces_nothing(self, pipeline):
        sim, reader, engine = pipeline
        # 显式清零：模拟器映射可能被上一次测试留下数据
        sim.zero()
        sim.write({"sdkActive": True, "onJob": True, "speed": 20.0,
                   "truck_wheelOnGround": 6})
        snap = reader.read()
        assert snap.ok and snap.on_job
        engine.on_snapshot(snap, now=0.0)          # 初始化 baseline
        assert _rollbacks(engine.on_snapshot(snap, now=10.0)) == []

    def test_crash_flows_through_to_trigger(self, pipeline):
        sim, reader, engine = pipeline
        sim.write({"sdkActive": True, "onJob": True, "speed": 20.0})
        engine.on_snapshot(reader.read(), now=0.0)

        # 14 m/s² 纵向冲击 -> 应判碰撞
        sim.write({"accelerationX": 14.0})
        snap = reader.read()
        assert abs(snap.accel_long - 14.0) < 0.01

        cmds = _rollbacks(engine.on_snapshot(snap, now=10.0))
        assert cmds, "碰撞应当产生一条瞬时电击"
        p = cmds[0]
        assert p["op"] == "trigger"
        assert p["label"] == "碰撞"
        assert 0 < p["delta_pct"] <= 40

    def test_wear_flows_through_to_baseline(self, pipeline):
        sim, reader, engine = pipeline
        sim.write({"sdkActive": True, "onJob": True, "speed": 30.0,
                   "wearEngine": 0.95, "wearChassis": 0.9, "wearWheels": 0.9})
        # 首帧就建立基线（发一次 set_strength），所以收两帧合并看
        cmds = list(engine.on_snapshot(reader.read(), now=0.0))
        cmds += list(engine.on_snapshot(reader.read(), now=10.0))
        perms = [c.payload for c in cmds if c.payload.get("op") == "set_strength"]
        assert perms, "严重磨损应当抬高持续强度"
        assert max(p["pct"] for p in perms) > 0

    def test_paused_in_game_retreats(self, pipeline):
        sim, reader, engine = pipeline
        sim.write({"sdkActive": True, "onJob": True, "speed": 30.0, "wearEngine": 1.0})
        assert engine.on_snapshot(reader.read(), now=0.0)

        sim.write({"paused": True})
        snap = reader.read()
        assert snap.paused
        cmds = engine.on_snapshot(snap, now=20.0)
        assert any(c.payload.get("op") == "set_strength" and c.payload.get("pct") == 0
                   for c in cmds)

    def test_leaving_job_retreats(self, pipeline):
        sim, reader, engine = pipeline
        sim.write({"sdkActive": True, "onJob": True, "speed": 30.0, "wearEngine": 1.0})
        assert engine.on_snapshot(reader.read(), now=0.0)

        sim.write({"onJob": False})
        cmds = engine.on_snapshot(reader.read(), now=20.0)
        assert any(c.payload.get("op") == "set_strength" and c.payload.get("pct") == 0
                   for c in cmds)

    def test_sdk_inactive_reports_not_ok(self, pipeline):
        sim, reader, engine = pipeline
        sim.write({"sdkActive": False})
        snap = reader.read()
        assert snap.ok is False
        # 引擎见到 ok=False 必须什么都不发（也不该崩）
        assert engine.on_snapshot(snap, now=1.0) == []

    def test_missing_mapping_does_not_crash_engine(self):
        reader = TelemetryReader(map_name="Local\\SCSTelemetry__definitely_missing")
        snap = reader.read()
        assert snap.ok is False
        engine = SchemeEngine(Settings())
        assert engine.on_snapshot(snap, now=1.0) == []
        reader.close()


class TestSafetyBoundsAcrossPipeline:
    def _seed(self, sim, **over):
        """清零后写一帧"干净在路上跑"的基线，避免残留的着地轮=0 误判离地。"""
        sim.zero()
        base = {"sdkActive": True, "onJob": True, "speed": 20.0,
                "truck_wheelOnGround": 6}
        base.update(over)
        sim.write(base)

    def test_delta_never_exceeds_config(self, pipeline):
        sim, reader, engine = pipeline
        engine.update_settings(Settings.from_config({"max_delta_pct": 15}))
        self._seed(sim)
        engine.on_snapshot(reader.read(), now=0.0)

        sim.write({"accelerationX": 60.0})      # 极猛撞击
        cmds = _rollbacks(engine.on_snapshot(reader.read(), now=10.0))
        assert cmds and cmds[0]["delta_pct"] <= 15

    def test_channel_honoured_end_to_end(self, pipeline):
        sim, reader, engine = pipeline
        engine.update_settings(Settings.from_config({"channel": "b"}))
        self._seed(sim)
        engine.on_snapshot(reader.read(), now=0.0)
        sim.write({"accelerationX": 20.0})
        cmds = _rollbacks(engine.on_snapshot(reader.read(), now=10.0))
        assert cmds and cmds[0]["channel"] == "b"

    def test_wear_keeps_background(self, pipeline):
        sim, reader, engine = pipeline
        self._seed(sim, wearEngine=0.2)
        # update_settings 会在第一帧就强制重推 baseline，所以要收两帧来看
        first = engine.on_snapshot(reader.read(), now=0.0)
        second = engine.on_snapshot(reader.read(), now=10.0)
        perms = [c.payload for c in (*first, *second)
                 if c.payload.get("op") == "set_strength"]
        assert perms, "磨损应当产生背景强度"
        assert max(p["pct"] for p in perms) > 0
