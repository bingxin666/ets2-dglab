"""插件主循环的回归测试。

重点是 `status` 上报：客户端的护栏对畸形的 `startup_check` 会整条拒绝，
对一个安全相关的插件来说，那会让面板永久空白 —— 用户失去可观测性。
所以 main.py 必须**自己**把 status 收紧成必然合法的形状。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "plugin", ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import main as M  # noqa: E402
from schemes import Command, SchemeEngine, Settings  # noqa: E402


class Snap:
    """最小的遥测快照替身。"""

    def __init__(self, **kw):
        self.ok = kw.get("ok", True)
        self.paused = kw.get("paused", False)
        self.on_job = kw.get("on_job", True)
        self.speed_kmh = kw.get("speed_kmh", 0.0)


class CapturingClient:
    """假客户端，记录发出的 payload。"""

    def __init__(self):
        self.sent: list[dict] = []

    def send(self, payload: dict) -> bool:
        self.sent.append(payload)
        return True

    def ops(self) -> list[str]:
        return [p.get("op") for p in self.sent]


# --------------------------------------------------------------------------
# startup_check 收紧
# --------------------------------------------------------------------------
class TestStartupCheckSanitising:
    def test_illegal_state_downgraded(self):
        sc = M._build_startup_check("t", [{"key": "a", "title": "A", "state": "broken"}])
        assert sc["steps"][0]["state"] == "idle"

    def test_every_state_is_legal(self):
        for st in M._VALID_STATES:
            sc = M._build_startup_check("t", [{"key": "a", "state": st}])
            assert sc["steps"][0]["state"] == st

    def test_none_fields_replaced(self):
        sc = M._build_startup_check(None, [
            {"key": None, "title": None, "state": None, "detail": None}
        ])
        step = sc["steps"][0]
        assert isinstance(step["key"], str) and step["key"]
        assert isinstance(step["title"], str) and step["title"]
        assert isinstance(step["detail"], str)

    def test_overlong_fields_clipped(self):
        sc = M._build_startup_check("T" * 999, [
            {"key": "k" * 999, "title": "t" * 999, "state": "ok",
             "detail": "d" * 999, "hint": "h" * 999}
        ])
        assert len(sc["title"]) <= 60
        for k in ("key", "title", "detail", "hint"):
            assert len(sc["steps"][0][k]) <= M._MAX_TEXT, k

    def test_empty_steps_allowed(self):
        sc = M._build_startup_check("t", [])
        assert sc["steps"] == []

    def test_result_is_json_serialisable(self):
        sc = M._build_startup_check("t", [{"key": "a", "state": "ok"}])
        json.dumps(sc, ensure_ascii=False)

    def test_clip_helper(self):
        assert M._clip(None) == ""
        assert M._clip(5) == "5"
        assert len(M._clip("x" * 500)) == M._MAX_TEXT


# --------------------------------------------------------------------------
# status 上报
# --------------------------------------------------------------------------
class TestStatusPublishing:
    def _plugin(self, client):
        p = M.Plugin(SchemeEngine(Settings()), None, client)
        p._last_snapshot_ok_at = 100.0
        return p

    def test_publishes_status(self):
        c = CapturingClient()
        p = self._plugin(c)
        p._publish_status(Snap(speed_kmh=88.0), 100.5)
        assert c.ops() == ["status"]
        fields = c.sent[0]["fields"]
        assert fields["display_status"]
        assert fields["speed_kmh"] == 88.0

    def test_has_four_startup_steps(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(), 100.5)
        steps = c.sent[0]["fields"]["startup_check"]["steps"]
        assert len(steps) == 4
        assert {s["key"] for s in steps} == {"plugin", "telemetry_plugin", "game", "device"}

    def test_payload_has_only_op_and_fields(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(), 100.5)
        assert set(c.sent[0]) == {"op", "fields"}

    def test_no_telemetry_marks_fail(self):
        c = CapturingClient()
        p = self._plugin(c)
        p._publish_status(Snap(ok=False), 200.0)   # 早已超过 STALE
        steps = {s["key"]: s for s in c.sent[0]["fields"]["startup_check"]["steps"]}
        assert steps["telemetry_plugin"]["state"] == "fail"
        assert steps["game"]["state"] == "pending"

    def test_paused_state(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(paused=True), 100.5)
        assert c.sent[0]["fields"]["display_status"] == "游戏暂停"

    def test_on_job_state(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(on_job=True, speed_kmh=77.0), 100.5)
        assert "77" in c.sent[0]["fields"]["display_status"]

    def test_not_on_job_state(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(on_job=False), 100.5)
        assert c.sent[0]["fields"]["display_status"] == "未接任务"

    def test_device_step_reflects_connection(self):
        c = CapturingClient()
        p = self._plugin(c)
        p._device = {"connected": True, "device_type": "v3",
                     "max_strength_a": 200, "max_strength_b": 150}
        p._publish_status(Snap(), 100.5)
        steps = {s["key"]: s for s in c.sent[0]["fields"]["startup_check"]["steps"]}
        assert steps["device"]["state"] == "ok"
        assert "v3" in steps["device"]["detail"]
        assert "150" in steps["device"]["detail"]

    def test_device_step_pending_when_disconnected(self):
        c = CapturingClient()
        self._plugin(c)._publish_status(Snap(), 100.5)
        steps = {s["key"]: s for s in c.sent[0]["fields"]["startup_check"]["steps"]}
        assert steps["device"]["state"] == "pending"

    def test_recent_is_bounded(self):
        c = CapturingClient()
        p = self._plugin(c)
        p._recent = [f"ev{i}" for i in range(50)]
        p._publish_status(Snap(), 100.5)
        assert len(c.sent[0]["fields"]["recent"]) <= 5

    def test_hostile_data_still_legal(self):
        """最坏情况也必须能通过客户端护栏。"""
        c = CapturingClient()
        p = self._plugin(c)
        p._recent = ["碰撞" * 100] * 50
        p._frames = 10 ** 9
        p._device = {"connected": True, "device_type": "x" * 500}
        p.engine.last_reason = "y" * 500
        p._publish_status(Snap(speed_kmh=1e9), 100.5)

        fields = c.sent[0]["fields"]
        raw = json.dumps({"op": "status", "fields": fields}, ensure_ascii=False)
        assert len(raw.encode("utf-8")) < 32 * 1024, "超过客户端 32KB 护栏"
        for s in fields["startup_check"]["steps"]:
            assert s["state"] in M._VALID_STATES

    def test_overspeed_diagnostics_reported(self):
        """面板要能看到超速状态，否则「没触发」无法自助排查。"""
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._last_snapshot_ok_at = 100.0
        p._publish_status(Snap(speed_kmh=95.0), 100.5)
        # Snap 的 speed_limit_kmh 默认 0 -> 应提示去开游戏选项
        got = c.sent[0]["fields"]["overspeed"]
        assert got.startswith("无限速数据"), got
        assert "Route Advisor" in got

    def test_overspeed_diagnostics_with_limit(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._last_snapshot_ok_at = 100.0
        snap = Snap(speed_kmh=100.0)
        snap.speed_limit_kmh = 90.0
        p._publish_status(snap, 100.5)
        got = c.sent[0]["fields"]["overspeed"]
        assert got.startswith("超 ") and "9.5" in got, got

    def test_overspeed_diagnostics_not_exceeded(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._last_snapshot_ok_at = 100.0
        snap = Snap(speed_kmh=80.0)
        snap.speed_limit_kmh = 90.0
        p._publish_status(snap, 100.5)
        assert c.sent[0]["fields"]["overspeed"] == "未超速"

    def test_state_strength_is_logged(self):
        """状态型（超速/离地）的持续强度变化要能看见。"""
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._dispatch(Command(payload={
            "op": "trigger", "action": "strength", "delta_pct": 28,
            "strength_mode": "permanent", "duration_s": 0.0,
            "channel": "a", "label": "超速 8",
        }))
        logs = [m["message"] for m in c.sent if m.get("op") == "log"]
        assert any("超速" in m and "28" in m for m in logs), logs

    def test_plain_damage_strength_not_logged(self):
        """纯车况（损伤基线）仍不记，避免刷屏。"""
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._dispatch(Command(payload={
            "op": "trigger", "action": "strength", "delta_pct": 20,
            "strength_mode": "permanent", "duration_s": 0.0,
            "channel": "a", "label": "车况",
        }))
        assert [m for m in c.sent if m.get("op") == "log"] == []

    def test_dry_run_does_not_send(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c, dry_run=True)
        p._last_snapshot_ok_at = 100.0
        p._publish_status(Snap(), 100.5)
        assert c.sent == []


# --------------------------------------------------------------------------
# 主循环 / 分发
# --------------------------------------------------------------------------
class TestEventLogging:
    """用户在 DGHub 面板里要能看到「发生了什么」，这是核心可用性。"""

    def _plugin(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        return p, c

    def _logs(self, c) -> list[str]:
        return [m["message"] for m in c.sent if m.get("op") == "log"]

    def test_rollback_command_is_logged(self):
        p, c = self._plugin()
        p._dispatch(Command(payload={
            "op": "trigger", "action": "strength", "delta_pct": 35,
            "strength_mode": "rollback", "duration_s": 0.8,
            "channel": "both", "label": "碰撞",
        }))
        logs = self._logs(c)
        assert any("碰撞" in m and "35" in m for m in logs), logs

    def test_permanent_baseline_is_not_logged(self):
        """持续强度每 2 秒就更新，记进日志会淹没面板。"""
        p, c = self._plugin()
        p._dispatch(Command(payload={
            "op": "trigger", "action": "strength", "delta_pct": 3,
            "strength_mode": "permanent", "duration_s": 0.0,
            "channel": "both", "label": "车况",
        }, key="baseline"))
        assert self._logs(c) == []

    def test_log_includes_duration_and_channel(self):
        p, c = self._plugin()
        p._dispatch(Command(payload={
            "op": "trigger", "action": "strength", "delta_pct": 20,
            "strength_mode": "rollback", "duration_s": 1.5,
            "channel": "a", "label": "罚款",
        }))
        msg = [m for m in self._logs(c) if "罚款" in m][0]
        assert "1.5s" in msg and "ch=a" in msg

    def test_log_includes_preset_when_present(self):
        p, c = self._plugin()
        p._dispatch(Command(payload={
            "op": "trigger", "action": "both", "delta_pct": 20,
            "strength_mode": "rollback", "duration_s": 1.0,
            "channel": "both", "label": "翻车", "preset": "心跳",
        }))
        msg = [m for m in self._logs(c) if "翻车" in m][0]
        assert "心跳" in msg

    def test_on_job_transition_logged_once(self):
        p, c = self._plugin()
        p._log_transitions(Snap(on_job=True), 1.0)
        p._log_transitions(Snap(on_job=True), 2.0)   # 没变化
        logs = [m for m in self._logs(c) if "接单" in m]
        assert len(logs) == 1, logs

    def test_leaving_job_logged(self):
        p, c = self._plugin()
        p._log_transitions(Snap(on_job=True), 1.0)
        p._log_transitions(Snap(on_job=False), 2.0)
        assert any("离开任务" in m for m in self._logs(c))

    def test_paused_transition_logged(self):
        p, c = self._plugin()
        p._log_transitions(Snap(paused=False), 1.0)
        p._log_transitions(Snap(paused=True), 2.0)
        assert any("暂停" in m for m in self._logs(c))

    def test_telemetry_lost_logged(self):
        p, c = self._plugin()
        p._log_transitions(Snap(ok=True), 1.0)
        p._log_transitions(Snap(ok=False), 2.0)
        assert any("遥测断开" in m for m in self._logs(c))

    def test_telemetry_reconnect_logged(self):
        p, c = self._plugin()
        p._log_transitions(Snap(ok=True), 1.0)
        p._log_transitions(Snap(ok=False), 2.0)
        p._log_transitions(Snap(ok=True), 3.0)
        assert any("遥测已连通" in m for m in self._logs(c))

    def test_no_log_spam_when_stable(self):
        """稳定运行 100 帧，日志条数应该很少。"""
        p, c = self._plugin()
        for i in range(100):
            p._log_transitions(Snap(on_job=True), float(i))
        assert len(self._logs(c)) <= 2, self._logs(c)

    def test_dry_run_logs_to_stderr_not_network(self, capsys):
        p = M.Plugin(SchemeEngine(Settings()), None, None, dry_run=True)
        p._log_transitions(Snap(on_job=True), 1.0)
        assert "接单" in capsys.readouterr().err


class TestDispatch:
    def test_dispatch_forwards_payload(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._dispatch(Command(payload={"op": "trigger", "action": "strength",
                                     "delta_pct": 10}, key="x"))
        assert c.sent[0]["delta_pct"] == 10
        assert p._sent == 1
        assert p._recent == ["x"]

    def test_dispatch_records_recent_labels(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        for i in range(10):
            p._dispatch(Command(payload={"op": "trigger", "label": f"L{i}"}))
        assert len(p._recent) <= 5

    def test_dry_run_prints(self, capsys):
        p = M.Plugin(SchemeEngine(Settings()), None, None, dry_run=True)
        p._dispatch(Command(payload={"op": "trigger", "label": "x"}))
        assert "[dry]" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 服务端消息
# --------------------------------------------------------------------------
class TestMessageHandling:
    def _plugin(self, client=None):
        return M.Plugin(SchemeEngine(Settings()), None, client or CapturingClient())

    def test_config_applied(self):
        p = self._plugin()
        p._on_message({"op": "config", "data": {"channel": "a", "max_delta_pct": 20}})
        assert p.engine.settings.channel == "a"
        assert p.engine.settings.max_delta_pct == 20

    def test_config_changed_is_partial(self):
        p = self._plugin()
        p._on_message({"op": "config", "data": {"channel": "a", "crash_threshold": 12.0}})
        p._on_message({"op": "config_changed", "key": "channel", "value": "b"})
        # 只改 channel，别的字段不该被默认值覆盖
        assert p.engine.settings.channel == "b"
        assert p.engine.settings.crash_threshold == 12.0

    def test_device_info_stored(self):
        p = self._plugin()
        p._on_message({"op": "device_info", "connected": True, "device_type": "v3",
                       "max_strength_a": 200, "max_strength_b": 200})
        assert p._device["connected"] is True

    def test_stop_requests_shutdown(self):
        p = self._plugin()
        p._on_message({"op": "stop", "reason": "manager.stop_plugin"})
        assert p._stop is True

    def test_rejected_hello_requests_shutdown(self):
        p = self._plugin()
        p._on_message({"op": "hello_ack", "accepted": False, "reason": "sdk mismatch"})
        assert p._stop is True

    def test_accepted_hello_does_not_stop(self):
        p = self._plugin()
        p._on_message({"op": "hello_ack", "accepted": True})
        assert p._stop is False

    def test_unknown_op_ignored(self):
        p = self._plugin()
        p._on_message({"op": "something_new"})
        assert p._stop is False

    def test_no_snapshots_does_not_crash(self):
        p = self._plugin()
        p._on_message({"op": "config", "data": {}})
        p._on_message({"op": "device_info", "connected": False})


# --------------------------------------------------------------------------
# 退出归零
# --------------------------------------------------------------------------
class TestShutdown:
    def test_shutdown_retreats_when_raised(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        # 手动把 baseline 抬起来
        p.engine._last_base_sent = 30
        p._shutdown()
        retreats = [x for x in c.sent if x.get("delta_pct") == -100]
        assert retreats, "退出时必须归零"

    def test_shutdown_is_noop_when_idle(self):
        c = CapturingClient()
        p = M.Plugin(SchemeEngine(Settings()), None, c)
        p._shutdown()
        assert [x for x in c.sent if x.get("delta_pct") == -100] == []

    def test_shutdown_survives_client_errors(self):
        class Boom:
            def send(self, payload):
                raise RuntimeError("network gone")

            def close(self):
                raise RuntimeError("already closed")

        p = M.Plugin(SchemeEngine(Settings()), None, Boom())
        p.engine._last_base_sent = 50
        p._shutdown()      # 不该抛


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------
class TestManifest:
    def test_loads(self):
        m = M.load_manifest()
        assert m["id"] == "ets2_dglab"
        assert m["sdk"] == "1"

    def test_schema_types_legal(self):
        legal = {"bool", "percent", "duration", "number", "text",
                 "select", "channel", "preset", "path"}
        m = M.load_manifest()
        for section in m["config_schema"]:
            for field in section["fields"]:
                assert field["type"] in legal, field["key"]

    def test_config_keys_unique(self):
        m = M.load_manifest()
        keys = [f["key"] for s in m["config_schema"] for f in s["fields"]]
        assert len(keys) == len(set(keys))

    def test_all_schema_keys_understood_by_settings(self):
        """schema 里写了的字段，Settings 必须都认识，否则面板改了没反应。"""
        import dataclasses
        known = {f.name for f in dataclasses.fields(Settings)}
        m = M.load_manifest()
        for section in m["config_schema"]:
            for field in section["fields"]:
                assert field["key"] in known, f"Settings 不认识 {field['key']}"
