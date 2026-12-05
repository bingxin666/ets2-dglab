"""pytest 单测：plugin/dghub_client.py

全部离线运行：服务端是本仓库的 tools/mock_dghub.py，绑定 127.0.0.1 的随机空闲端口
（``port=0`` 让内核分配），不依赖外网。

运行::

    cd /e/ets2-dglab && python -m pytest tests/test_dghub_client.py -q
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

websockets = pytest.importorskip("websockets", reason="需要 websockets 才能跑本测试")

from plugin.dghub_client import (  # noqa: E402
    DGHubClient,
    MANIFEST_REQUIRED_KEYS,
    OP_KEYS,
    validate_outgoing,
)
from tools.mock_dghub import MockDGHub  # noqa: E402


MANIFEST = {
    "id": "ets2_dglab",
    "name": "欧卡2 x DG-LAB",
    "version": "0.1.0",
    "sdk": "1",
}

TOKEN = "test123"

#: 一条合法的 trigger，测试里反复复用
TRIGGER = {
    "op": "trigger",
    "action": "both",
    "delta_pct": 50,
    "strength_mode": "rollback",
    "duration_s": 1.5,
    "preset": "呼吸",
    "channel": "both",
    "label": "超速",
    "username": "",
}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def wait_true(predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
    """轮询等待 predicate 为真（客户端侧状态没有 Condition 可等）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def settle(seconds: float = 0.2) -> None:
    """给"不该到达服务端"的断言留出传播时间。"""
    time.sleep(seconds)


@pytest.fixture()
def mock():
    server = MockDGHub(token=TOKEN, ping_interval=None)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def client(mock):
    instance = DGHubClient(
        host="127.0.0.1",
        port=mock.listening_port,
        token=TOKEN,
        manifest=MANIFEST,
        reconnect_delay=0.05,
        loop_interval=0.02,
    )
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture()
def connected(client, mock):
    assert client.connect() is True, f"握手失败: {client.last_error}"
    assert client.connected is True
    return client


class LoopThread:
    """在后台线程里跑 run_forever，方便测试退出条件。"""

    def __init__(self, client: DGHubClient, tick_interval: float = 0.02):
        self.client = client
        self.messages: list[dict] = []
        self.ticks: list[float] = []
        self.errors: list[BaseException] = []
        self.tick_interval = tick_interval
        self._thread = threading.Thread(target=self._run, name="run-forever", daemon=True)

    def _run(self) -> None:
        try:
            self.client.run_forever(
                on_message=self.messages.append,
                on_tick=lambda c: self.ticks.append(time.monotonic()),
                tick_interval=self.tick_interval,
            )
        except BaseException as exc:  # noqa: BLE001 - 测试里要把异常暴露出来
            self.errors.append(exc)

    def start(self) -> "LoopThread":
        self._thread.start()
        return self

    def join(self, timeout: float = 5.0) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


# --------------------------------------------------------------------------- #
# 1. 握手
# --------------------------------------------------------------------------- #


def test_handshake_success_sets_connected(client, mock):
    assert client.connect() is True, f"握手失败: {client.last_error}"
    assert client.connected is True
    assert client.accepted is True

    # 服务端确实收到了一次合法 hello，且 manifest 原样透传
    assert mock.hello_count == 1
    hello = mock.hellos[0]
    assert hello["op"] == "hello"
    assert hello["manifest"] == MANIFEST
    assert hello["token"] == TOKEN
    # 服务端没有任何拒绝
    assert mock.rejects == []


def test_handshake_wrong_token_fails(mock):
    bad = DGHubClient(
        host="127.0.0.1",
        port=mock.listening_port,
        token="wrong-token",
        manifest=MANIFEST,
        reconnect_delay=0.05,
    )
    try:
        assert bad.connect() is False
        assert bad.connected is False
        assert bad.accepted is False
        # 服务端把坏 token 记下来了，且没接受过握手
        assert mock.wait_until(lambda: mock.bad_token_count >= 1, timeout=3.0)
        assert mock.hello_count == 0
    finally:
        bad.close()


def test_handshake_rejected_when_manifest_incomplete(client, mock):
    """manifest 缺 sdk：客户端本地就拦下，连 hello 都不发。"""
    client.manifest = {"id": "ets2_dglab", "name": "x", "version": "0.1.0"}
    assert client.connect() is False
    assert client.connected is False
    settle(0.15)
    assert mock.hello_count == 0
    assert mock.connection_count() == 0


def test_handshake_rejected_when_server_wants_other_sdk():
    server = MockDGHub(token=TOKEN, manifest_sdk="2", ping_interval=None)
    server.start()
    probe = DGHubClient(
        host="127.0.0.1",
        port=server.listening_port,
        token=TOKEN,
        manifest=MANIFEST,
        reconnect_delay=0.05,
    )
    try:
        assert probe.connect() is False
        assert probe.connected is False
    finally:
        probe.close()
        server.stop()


# --------------------------------------------------------------------------- #
# 2. 合法消息全部到达
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "payload, op",
    [
        (TRIGGER, "trigger"),
        (
            {
                "op": "event",
                "label": "罚款",
                "name": "超速",
                "username": "dglab",
                "strength_pct": None,
                "duration": 1.5,
                "event_id": None,
            },
            "event",
        ),
        ({"op": "pulse", "preset": "潮汐", "channel": "both"}, "pulse"),
        ({"op": "set_strength", "channel": "both", "pct": 50}, "set_strength"),
        ({"op": "adjust_strength", "channel": "a", "delta_pct": 10}, "adjust_strength"),
        ({"op": "status", "fields": {"display_status": "运行中"}}, "status"),
        ({"op": "log", "level": "info", "message": "hello from test"}, "log"),
        ({"op": "set_config", "key": "channel", "value": "a"}, "set_config"),
    ],
)
def test_each_legal_message_reaches_server(connected, mock, payload, op):
    assert connected.send(payload) is True, f"{op} 被本地拒了"
    received = mock.wait_for_op(op, timeout=3.0)
    assert received is not None, f"服务端没收到 {op}；实际收到 {mock.ops()}"
    for key, value in payload.items():
        assert received[key] == value
    assert mock.rejects == [], f"服务端拒绝了合法消息: {mock.rejects}"


def test_server_pushes_config_and_client_receives(connected, mock):
    """握手后服务端立刻推 config；poll 能取到。"""
    seen: list[dict] = []
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        message = connected.poll(0.1)
        if message:
            seen.append(message)
            if message.get("op") == "config":
                break
    assert any(m.get("op") == "config" for m in seen), f"没收到 config: {seen}"
    config = next(m for m in seen if m.get("op") == "config")
    assert isinstance(config.get("data"), dict)
    assert config["data"]["channel"] == "both"


# --------------------------------------------------------------------------- #
# 3. 非法字段被客户端拦下
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "payload, reason_part",
    [
        # 表外字段（DGHub 是 extra=forbid，必须本地拦掉）
        ({**TRIGGER, "extra": 1}, "extra_key:extra"),
        ({"op": "log", "level": "info", "message": "x", "ts": 123}, "extra_key:ts"),
        # 未知 op
        ({"op": "shutdown"}, "op:unknown(shutdown)"),
        # 枚举越界
        ({**TRIGGER, "action": "everything"}, "action:not_in"),
        ({**TRIGGER, "strength_mode": "sticky"}, "strength_mode:not_in"),
        ({**TRIGGER, "channel": "c"}, "channel:not_in"),
        # 数值越界
        ({**TRIGGER, "delta_pct": 101}, "delta_pct:out_of_range"),
        ({**TRIGGER, "delta_pct": -101}, "delta_pct:out_of_range"),
        ({**TRIGGER, "duration_s": 301}, "duration_s:out_of_range"),
        ({"op": "set_strength", "channel": "both", "pct": 150}, "pct:out_of_range"),
        ({"op": "adjust_strength", "channel": "b", "delta_pct": 200}, "delta_pct:out_of_range"),
        # 类型错误
        ({"op": "log", "level": "loud", "message": "x"}, "level:not_in"),
        ({"op": "log", "level": "info", "message": 42}, "message:not_a_string"),
        ({"op": "status", "fields": "not-a-dict"}, "fields:not_an_object"),
        ({"op": "status", "fields": {1: "x"}}, "fields:non_string_key"),
        (
            {"op": "status", "fields": {"startup_check": "not-a-dict"}},
            "fields.startup_check:not_an_object",
        ),
        (
            {"op": "status", "fields": {"startup_check": {"steps": "nope"}}},
            "fields.startup_check.steps:not_a_list",
        ),
        ({"op": "event", "strength_pct": True}, "strength_pct:not_a_number"),
        # 缺必需字段
        ({"op": "pulse"}, "preset:missing"),
        ({"op": "set_config", "key": "x"}, "value:missing"),
        ({"op": "set_config", "key": "x", "value": object()}, "value:not_json_serializable"),
        # 非 dict
        ("not-a-dict", "payload:not_an_object"),
    ],
)
def test_invalid_field_is_blocked_locally(connected, mock, payload, reason_part):
    assert connected.send(payload) is False
    settle(0.2)
    # 关键断言：服务端**一条都没收到**（否则 DGHub 会把连接搞挂）
    assert mock.messages == [], f"非法消息漏到服务端了: {mock.messages}"
    assert mock.rejects == [], f"服务端拒绝了，说明漏网: {mock.rejects}"
    # 客户端记录了拒绝原因
    assert any(reason_part in reason for _, reason in connected.rejects), connected.rejects


def test_extra_field_stripped_variants_are_all_rejected(connected, mock):
    """逐个字母地试：任意多一个 key 都不能出去。"""
    for extra in ("op_", "id", "timestamp", "sig", "ts_ms", "meta"):
        assert connected.send({**TRIGGER, extra: "x"}) is False
    settle(0.2)
    assert mock.messages == []
    assert len(connected.rejects) == 6


def test_send_before_connect_returns_false_no_raise(mock):
    """未连接时 send 返回 False，不抛异常。"""
    instance = DGHubClient(
        host="127.0.0.1",
        port=mock.listening_port,
        token=TOKEN,
        manifest=MANIFEST,
    )
    try:
        assert instance.connected is False
        assert instance.send({"op": "log", "level": "info", "message": "x"}) is False
        assert instance.send({"op": "pong", "t": 0.0}) is False
        settle(0.15)
        assert mock.messages == []
    finally:
        instance.close()


def test_hello_cannot_be_injected_through_send(connected, mock):
    """hello 只能由 connect() 发；外部再塞一个会让 DGHub 当第二帧 hello 断连。"""
    assert connected.send({"op": "hello", "token": TOKEN, "manifest": MANIFEST}) is False
    assert any("hello_not_sendable" in reason for _, reason in connected.rejects)
    settle(0.2)
    assert mock.hello_count == 1, f"服务端收到重复 hello: {mock.hellos}"


# --------------------------------------------------------------------------- #
# 4. 白名单表本身（防止表被误改宽）
# --------------------------------------------------------------------------- #


def test_whitelist_tables_match_contract():
    assert set(OP_KEYS) == {
        "hello",
        "trigger",
        "event",
        "pulse",
        "set_strength",
        "adjust_strength",
        "status",
        "log",
        "set_config",
        "pong",
    }
    assert OP_KEYS["trigger"] == {
        "op",
        "action",
        "delta_pct",
        "strength_mode",
        "duration_s",
        "preset",
        "channel",
        "label",
        "username",
    }
    assert OP_KEYS["event"] == {
        "op",
        "label",
        "name",
        "username",
        "strength_pct",
        "duration",
        "event_id",
    }
    assert MANIFEST_REQUIRED_KEYS == ("id", "name", "version", "sdk")

    ok, reason = validate_outgoing(TRIGGER)
    assert ok is True and reason == ""


def test_trigger_without_action_is_rejected():
    payload = {k: v for k, v in TRIGGER.items() if k != "action"}
    ok, reason = validate_outgoing(payload)
    assert ok is False
    assert reason == "action:missing"


# --------------------------------------------------------------------------- #
# 5. ping -> pong
# --------------------------------------------------------------------------- #


def test_client_replies_pong_to_server_ping(connected, mock):
    assert mock.push_ping() == 1
    assert mock.wait_until(lambda: mock.pong_count >= 1, timeout=3.0), (
        f"客户端没回 pong；服务端收到 {mock.ops()}"
    )
    pong = next(m for m in mock.messages if m.get("op") == "pong")
    assert "t" in pong
    assert mock.rejects == []


def test_pong_never_leaks_to_poll(connected):
    """ping/pong 是协议层，不进 poll 的消息队列。"""
    for _ in range(3):
        assert connected.send({"op": "log", "level": "debug", "message": "tick"}) is True
    time.sleep(0.3)
    ops = []
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        message = connected.poll(0.05)
        if not message:
            break
        ops.append(message.get("op"))
    assert "ping" not in ops and "pong" not in ops, ops


# --------------------------------------------------------------------------- #
# 6. stop -> run_forever 退出
# --------------------------------------------------------------------------- #


def test_server_stop_breaks_run_forever(client, mock):
    runner = LoopThread(client).start()
    assert wait_true(lambda: client.connected, timeout=3.0)

    assert mock.push_stop() == 1
    assert runner.join(timeout=5.0), "run_forever 没因 stop 退出"
    assert runner.errors == []
    assert any(m.get("op") == "stop" for m in runner.messages), runner.messages
    assert client.stopped is True
    # 退出后客户端已自我关闭
    assert client.connected is False
    assert client.closed is True


def test_run_forever_calls_on_tick(client):
    runner = LoopThread(client, tick_interval=0.02).start()
    try:
        assert wait_true(lambda: len(runner.ticks) >= 3, timeout=3.0), runner.ticks
        assert client.connected is True
    finally:
        client.close()
    assert runner.join(timeout=5.0)
    assert runner.errors == []


# --------------------------------------------------------------------------- #
# 7. 断线 -> 自动重连 -> 重新握手
# --------------------------------------------------------------------------- #


def test_reconnect_after_disconnect_rehandshakes(client, mock):
    runner = LoopThread(client).start()
    assert wait_true(lambda: client.connected, timeout=3.0)
    assert mock.hello_count == 1

    assert mock.drop_connections() == 1
    # 断开后客户端应重新握手（hello 第二次）
    assert mock.wait_until(lambda: mock.hello_count >= 2, timeout=6.0), (
        f"没重连: hellos={mock.hello_count}"
    )
    assert wait_true(lambda: client.connected, timeout=6.0)
    assert client.connect_count >= 2

    # 重连后业务消息仍然能发到（新连接上）
    mock.reset_records()
    assert client.send({"op": "log", "level": "info", "message": "after reconnect"}) is True
    assert mock.wait_for_op("log", timeout=3.0) is not None
    assert mock.rejects == []

    client.close()
    assert runner.join(timeout=5.0)
    assert runner.errors == []


def test_send_returns_false_while_disconnected_then_recovers(client, mock):
    runner = LoopThread(client).start()
    try:
        assert wait_true(lambda: client.connected, timeout=3.0)
        mock.drop_connections()
        # 立刻发：此刻连接状态已翻转，允许 False
        result = client.send({"op": "log", "level": "info", "message": "dropped window"})
        assert isinstance(result, bool)
        # 等重连完成后再发必须成功
        assert mock.wait_until(lambda: mock.hello_count >= 2, timeout=6.0)
        assert wait_true(lambda: client.connected, timeout=6.0)
        assert client.send({"op": "log", "level": "info", "message": "recovered"}) is True
    finally:
        client.close()
    assert runner.join(timeout=5.0)
    assert runner.errors == []


# --------------------------------------------------------------------------- #
# 8. close() 从别的线程安全退出
# --------------------------------------------------------------------------- #


def test_close_from_other_thread_stops_run_forever(client):
    runner = LoopThread(client).start()
    assert wait_true(lambda: client.connected, timeout=3.0)

    closer = threading.Thread(target=client.close, name="closer")
    closer.start()
    closer.join(timeout=5.0)
    assert not closer.is_alive()

    assert runner.join(timeout=5.0), "close() 没能让 run_forever 退出"
    assert runner.errors == []
    assert client.connected is False
    assert client.closed is True

    background = client._thread
    assert background is None or not background.is_alive(), "后台事件循环线程泄漏"
    alive = [t.name for t in threading.enumerate() if t.name == "dghub-client-loop"]
    assert alive == [], f"线程未回收: {alive}"


def test_close_is_idempotent_and_safe_before_connect(mock):
    instance = DGHubClient(host="127.0.0.1", port=mock.listening_port, token=TOKEN)
    instance.close()
    instance.close()
    assert instance.closed is True
    assert instance.connect() is False


def test_close_while_connected_does_not_raise(connected, mock):
    assert connected.connected is True
    connected.close()
    assert connected.connected is False
    assert mock.wait_until(lambda: mock.disconnects >= 1, timeout=3.0)


# --------------------------------------------------------------------------- #
# 9. 无环境变量 / 无参数
# --------------------------------------------------------------------------- #


def test_no_env_no_args_constructor_ok(monkeypatch):
    for name in ("DGHUB_HOST", "DGHUB_PORT", "DGHUB_TOKEN", "DGHUB_PLUGIN_ID"):
        monkeypatch.delenv(name, raising=False)

    instance = DGHubClient()
    assert instance.host is None
    assert instance.port is None
    assert instance.token is None
    assert instance.url is None
    # 默认 manifest 仍可用
    assert instance.manifest["id"] == "ets2_dglab"
    assert instance.manifest["sdk"] == "1"
    # 不能崩：只是 connect 返回 False
    assert instance.connect() is False
    assert instance.connected is False
    assert instance.send(TRIGGER) is False
    assert instance.poll(0.0) == {}
    instance.close()


def test_bad_env_values_do_not_crash(monkeypatch):
    monkeypatch.setenv("DGHUB_HOST", "")
    monkeypatch.setenv("DGHUB_PORT", "not-a-port")
    monkeypatch.setenv("DGHUB_TOKEN", "   ")
    instance = DGHubClient()
    assert instance.host is None
    assert instance.port is None
    assert instance.token is None
    assert instance.connect() is False
    instance.close()


def test_env_is_used_when_no_explicit_args(monkeypatch, mock):
    monkeypatch.setenv("DGHUB_HOST", "127.0.0.1")
    monkeypatch.setenv("DGHUB_PORT", str(mock.listening_port))
    monkeypatch.setenv("DGHUB_TOKEN", TOKEN)
    instance = DGHubClient()
    assert instance.url == f"ws://127.0.0.1:{mock.listening_port}/ws/plugin?token={TOKEN}"
    try:
        assert instance.connect() is True
    finally:
        instance.close()


def test_explicit_args_override_env(monkeypatch, mock):
    monkeypatch.setenv("DGHUB_HOST", "10.255.255.1")
    monkeypatch.setenv("DGHUB_PORT", "1")
    monkeypatch.setenv("DGHUB_TOKEN", "env-token")
    instance = DGHubClient(host="127.0.0.1", port=mock.listening_port, token=TOKEN)
    assert instance.host == "127.0.0.1"
    assert instance.port == mock.listening_port
    assert instance.token == TOKEN
    try:
        assert instance.connect() is True
    finally:
        instance.close()


# --------------------------------------------------------------------------- #
# 10. 假服务器本身的 CLI / 独立入口
# --------------------------------------------------------------------------- #


def test_mock_standalone_main_parses_args(monkeypatch):
    from tools import mock_dghub

    parser = mock_dghub.build_arg_parser()
    args = parser.parse_args(["--port", "8765", "--token", "test123", "--device"])
    assert args.port == 8765
    assert args.token == "test123"
    assert args.device is True


def test_mock_rejects_extra_field_at_server_side():
    """服务端自己也要能抓表外字段（防客户端校验表被改宽后静默通过）。"""
    from tools.mock_dghub import check_client_message

    ok, kind, detail = check_client_message({"op": "log", "level": "info", "message": "x", "z": 1})
    assert ok is False and kind == "extra" and detail == "z"

    ok, kind, detail = check_client_message(
        {"op": "trigger", "action": "everything", "channel": "both"}
    )
    assert ok is False and kind == "invalid" and detail.startswith("action=not_in")

    ok, kind, detail = check_client_message({"op": "pong", "t": 1.0})
    assert ok is True and kind == "" and detail == ""


# --------------------------------------------------------------------------- #
# 10. status.fields 是任意 key/value（回归：曾把整个 fields 做白名单导致 panel 无状态）
# --------------------------------------------------------------------------- #


#: e2e 里 main.py 真实发送的 status 形状（含嵌套 startup_check）
RICH_STATUS = {
    "op": "status",
    "fields": {
        "display_status": "运行中 · 92km/h",
        "startup_check": {
            "title": "欧卡2 联机自检",
            "updated_at": "2026-12-05T16:00:00",
            "steps": [
                {
                    "key": "plugin",
                    "title": "插件进程",
                    "state": "ok",
                    "detail": "已接入 DGHub",
                    "hint": "",
                },
                {
                    "key": "telemetry_plugin",
                    "title": "ETS2 遥测插件",
                    "state": "ok",
                    "detail": "共享内存可读",
                },
            ],
        },
        "frames": 42,
        "sent": 3,
        "speed_kmh": 90.0,
        "on_job": True,
        "engine": "running",
        "last": "超速",
        "recent": ["碰撞", "罚款"],
    },
}


def test_status_with_arbitrary_fields_reaches_server(connected, mock):
    """回归：fields 内部任意 key/value 必须原样送到（含 startup_check 嵌套结构）。"""
    assert connected.send(RICH_STATUS) is True, f"被本地拒了: {connected.rejects}"
    received = mock.wait_for_op("status", timeout=3.0)
    assert received is not None, "服务端没收到 status"
    # 嵌套结构原样透传
    assert received["fields"]["startup_check"]["steps"][0]["key"] == "plugin"
    assert received["fields"]["frames"] == 42
    assert received["fields"]["recent"] == ["碰撞", "罚款"]
    assert mock.rejects == []


def test_status_accepts_plain_display_status(connected, mock):
    assert connected.send({"op": "status", "fields": {"display_status": "x"}}) is True
    assert mock.wait_for_op("status", timeout=3.0) is not None


def test_status_rejects_oversized_fields():
    ok, reason = validate_outgoing({"op": "status", "fields": {"display_status": "x" * 40000}})
    assert ok is False
    assert "too_large" in reason


def test_status_startup_check_shape_guarded():
    """startup_check 形状明显不对时整条拒绝，主程序的 bug 在本地暴露。"""
    ok, reason = validate_outgoing({"op": "status", "fields": {"startup_check": "oops"}})
    assert ok is False and "startup_check" in reason

    ok, reason = validate_outgoing({"op": "status", "fields": {"startup_check": {"steps": "x"}}})
    assert ok is False and "steps" in reason

    ok, reason = validate_outgoing(
        {"op": "status", "fields": {"startup_check": {"steps": [{"state": 1}]}}}
    )
    assert ok is False and "state" in reason


def test_status_still_forbids_extra_top_level_key():
    """fields 内部放开，但消息顶层依旧严格（DGHub 的 extra=forbid 在这里）。"""
    ok, reason = validate_outgoing({"op": "status", "fields": {}, "extra": 1})
    assert ok is False and reason == "extra_key:extra"


# --------------------------------------------------------------------------- #
# 11. 字段可缺省 / 可为 null 的边界（Lead 的引擎实际这么发）
# --------------------------------------------------------------------------- #


def test_event_allows_null_strength_pct_and_event_id():
    ok, reason = validate_outgoing(
        {
            "op": "event",
            "label": "罚款",
            "name": "超速",
            "username": "",
            "strength_pct": None,
            "duration": 1.5,
            "event_id": None,
        }
    )
    assert ok is True, reason


def test_trigger_preset_optional_for_strength_action():
    """action=strength 时不带 preset 必须接受（引擎就是这么发的）。"""
    ok, reason = validate_outgoing(
        {"op": "trigger", "action": "strength", "delta_pct": 30, "channel": "both"}
    )
    assert ok is True, reason


def test_trigger_duration_zero_is_accepted():
    """方案 D 的 permanent 用 duration_s=0.0。"""
    ok, reason = validate_outgoing(
        {
            "op": "trigger",
            "action": "both",
            "delta_pct": 10,
            "strength_mode": "permanent",
            "duration_s": 0.0,
            "channel": "both",
        }
    )
    assert ok is True, reason


def test_trigger_duration_and_preset_end_to_end(connected, mock):
    payload = {
        "op": "trigger",
        "action": "strength",
        "delta_pct": 30,
        "strength_mode": "permanent",
        "duration_s": 0.0,
        "channel": "both",
    }
    assert connected.send(payload) is True
    received = mock.wait_for_op("trigger", timeout=3.0)
    assert received is not None and received["duration_s"] == 0.0
    assert mock.rejects == []


def test_mock_main_exits_cleanly_on_ctrl_c(monkeypatch, capsys):
    """CLI 的 Ctrl+C 路径：KeyboardInterrupt 必须让 main() 干净返回 0 并关闭服务端。"""
    from tools import mock_dghub

    def fake_sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(mock_dghub.time, "sleep", fake_sleep)
    code = mock_dghub.main(["--port", "0", "--token", TOKEN, "--quiet"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mock DGHub 已启动" in out
    assert "[ctrl-c]" in out
    assert "[mock] 已退出" in out


def test_mock_and_client_whitelists_agree():
    """两份独立白名单必须一致（不一致说明其中一份有笔误）。"""
    from tools import mock_dghub

    assert set(mock_dghub.CLIENT_OP_KEYS) == set(OP_KEYS)
    for op, keys in OP_KEYS.items():
        assert set(mock_dghub.CLIENT_OP_KEYS[op]) == set(keys), op


def _code_text(path: Path) -> str:
    """只保留代码部分：用 AST 取所有非文档字符串节点，剔除注释与 docstring。

    直接 grep 源码会把文档里"提到了 websockets.exceptions 这个词"误判成"用了它"。
    """
    import ast

    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(
                getattr(body[0], "value", None), ast.Constant
            ):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            # 重建形如 websockets.exceptions 的访问链
            parts = [node.attr]
            cur = node.value
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                parts.append(cur.id)
                lines.append(".".join(reversed(parts)))
        elif isinstance(node, ast.Name):
            lines.append(node.id)
    return "\n".join(lines)


def test_only_version_compatible_websockets_api_is_used():
    """代码只能引用 12.0 与 15.x 都存在的 API（DGHub 自带 12.0）。

    顺带把"实际加载的是哪个 websockets"暴露出来：本地默认 15.x，
    把 PYTHONPATH 指向 12.0 时应为 "12.0"（两版都应各跑一次）。
    """
    src = _code_text(ROOT / "plugin" / "dghub_client.py")
    node = _code_text(ROOT / "tools" / "mock_dghub.py")
    raw_src = (ROOT / "plugin" / "dghub_client.py").read_text(encoding="utf-8")
    raw_node = (ROOT / "tools" / "mock_dghub.py").read_text(encoding="utf-8")

    # 只允许顶层 websockets.connect / websockets.serve
    for forbidden in (
        "websockets.asyncio",
        "websockets.legacy",
        "websockets.sync",
        "websockets.exceptions",
        "WebSocketServerProtocol",
        "WebSocketClientProtocol",
        "WebSocketServer",
    ):
        assert forbidden not in src, f"dghub_client.py 用了 12.0 不保证存在的 API: {forbidden}"
        assert forbidden not in node, f"mock_dghub.py 用了 12.0 不保证存在的 API: {forbidden}"

    assert "websockets.connect(" in raw_src
    assert "websockets.serve(" in raw_node

    version = getattr(websockets, "__version__", "unknown")
    path = getattr(websockets, "__file__", "?")
    print(f"\n[info] websockets {version} @ {path}")
    major = int(str(version).split(".")[0])
    assert major in (12, 13, 14, 15), f"未验证过的 websockets 版本: {version}"
