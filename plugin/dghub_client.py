"""DGHub 外部插件 WebSocket 客户端封装（SDK v1）。

设计要点（对应 docs/CONTRACT.md 第 3 节 / 4.2 节）：

* 对外是**同步阻塞**接口：``connect`` / ``send`` / ``poll`` / ``run_forever`` / ``close``。
* 内部用一个后台线程跑自己的 asyncio 事件循环；主线程与后台线程通过
  ``queue.Queue``（收）和 ``loop.call_soon_threadsafe``（发）交互。
* 只依赖 ``websockets`` / ``asyncio`` / ``json`` / ``os`` / ``threading`` / ``queue``。
  ``websockets`` 必须同时兼容 DGHub 自带的 12.0（legacy）与开发机的 15.x
  （asyncio 实现）：只用两版都有的顶层 API——``websockets.connect``、``websockets.serve``、
  ``WebSocket.recv`` / ``WebSocket.send`` / ``WebSocket.close``。连接断开一律靠
  ``recv`` 抛异常感知，不依赖 ``websockets.exceptions`` 里的具体异常类
  （12.0 与 15.x 的异常层级与模块路径都不同）。
* 客户端 → 服务端消息做**字段白名单校验**：DGHub 侧是 ``extra=forbid`` 的严格模型，
  一个多余字段就会把连接搞挂，所以非法消息一律在本地丢弃并返回 ``False``，绝不发出去。
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
import traceback

try:  # DGHub 运行时一定有 websockets；缺库时构造函数仍不应崩
    import websockets

    _WEBSOCKETS_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - 仅在缺库环境触发
    websockets = None  # type: ignore[assignment]

    _WEBSOCKETS_IMPORT_ERROR = exc


__all__ = [
    "DGHubClient",
    "validate_outgoing",
    "OP_KEYS",
    "ENUM_VALUES",
    "STATUS_FIELDS_MAX_BYTES",
    "MANIFEST_REQUIRED_KEYS",
]


# --------------------------------------------------------------------------- #
# 协议字段白名单（docs/CONTRACT.md 3.1 / 3.2）
# --------------------------------------------------------------------------- #

#: 每个 ``op`` 允许出现的顶层 key。列表外的一切 key 都会被丢弃（DGHub 是 extra=forbid）。
OP_KEYS = {
    # 3.1 客户端 -> 服务端
    "hello": frozenset({"op", "token", "manifest"}),
    "trigger": frozenset(
        {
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
    ),
    "event": frozenset(
        {"op", "label", "name", "username", "strength_pct", "duration", "event_id"}
    ),
    "pulse": frozenset({"op", "preset", "channel"}),
    "set_strength": frozenset({"op", "channel", "pct"}),
    "adjust_strength": frozenset({"op", "channel", "delta_pct"}),
    "status": frozenset({"op", "fields"}),
    "log": frozenset({"op", "level", "message"}),
    "set_config": frozenset({"op", "key", "value"}),
    # 3.2 要求收到 ping 必须回 pong；pong 不是业务消息，握手前也允许
    "pong": frozenset({"op", "t"}),
}

#: 枚举取值域（契约 3.1「字段约束」）
ENUM_VALUES = {
    "action": frozenset({"both", "strength", "waveform"}),
    "strength_mode": frozenset({"rollback", "permanent"}),
    "channel": frozenset({"a", "b", "both"}),
    "level": frozenset({"debug", "info", "warning", "error"}),
}

#: ``status.fields`` 的最大序列化体积。超过就丢弃整条（DGHub 面板不需要这么大）。
STATUS_FIELDS_MAX_BYTES = 32 * 1024

#: ``hello.manifest`` 里必须有非空值的四项
MANIFEST_REQUIRED_KEYS = ("id", "name", "version", "sdk")

_DEFAULT_OPEN_TIMEOUT = 5.0
_HANDSHAKE_TIMEOUT = 5.0
_SEND_QUEUE_LIMIT = 512


def _debug_enabled() -> bool:
    return bool(os.environ.get("DGHUB_DEBUG"))


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_number(key: str, value: object, lo: float, hi: float) -> str:
    """区间校验；返回空串表示通过，否则返回原因。"""
    if not _is_number(value):
        return f"{key}:not_a_number"
    number = float(value)
    if number < lo or number > hi:
        return f"{key}:out_of_range({lo:g}..{hi:g})"
    return ""


def _check_percent_int(key: str, value: object) -> str:
    """``percent`` 类型按契约是 0-100 的 int；接受 50.0 这种整数浮点。"""
    if not _is_number(value):
        return f"{key}:not_a_number"
    number = float(value)
    if number < 0.0 or number > 100.0:
        return f"{key}:out_of_range(0..100)"
    if isinstance(value, float) and not float(number).is_integer():
        return f"{key}:not_an_integer_percent"
    return ""


def _check_str(key: str, value: object, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        return f"{key}:not_a_string"
    if not allow_empty and not value:
        return f"{key}:empty"
    return ""


def _check_enum(key: str, value: object) -> str:
    allowed = ENUM_VALUES[key]
    if not isinstance(value, str) or value not in allowed:
        return f"{key}:not_in({'/'.join(sorted(allowed))})"
    return ""


def _check_manifest(value: object) -> str:
    if not isinstance(value, dict):
        return "manifest:not_an_object"
    for key in MANIFEST_REQUIRED_KEYS:
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            return f"manifest.{key}:empty"
    return ""


def _validate_hello(payload: dict) -> str:
    reason = _check_manifest(payload.get("manifest"))
    if reason:
        return reason
    if "token" in payload:
        reason = _check_str("token", payload["token"], allow_empty=True)
        if reason:
            return reason
    sdk = payload["manifest"].get("sdk")
    if sdk != "1" and _debug_enabled():
        print(f"[dghub] warning: manifest.sdk={sdk!r} != '1'", file=sys.stderr)
    return ""


def _validate_trigger(payload: dict) -> str:
    # action 是 trigger 的语义开关，契约示例里始终出现；缺失视为非法，早发现 main.py 的 bug
    if "action" not in payload:
        return "action:missing"
    reason = _check_enum("action", payload["action"])
    if reason:
        return reason

    if "delta_pct" in payload:
        reason = _check_number("delta_pct", payload["delta_pct"], -100.0, 100.0)
        if reason:
            return reason
    if "strength_mode" in payload:
        reason = _check_enum("strength_mode", payload["strength_mode"])
        if reason:
            return reason
    if "duration_s" in payload:
        reason = _check_number("duration_s", payload["duration_s"], 0.0, 300.0)
        if reason:
            return reason
    if "channel" in payload:
        reason = _check_enum("channel", payload["channel"])
        if reason:
            return reason
    for key in ("preset", "label", "username"):
        if key in payload:
            reason = _check_str(key, payload[key], allow_empty=True)
            if reason:
                return reason
    return ""


def _validate_event(payload: dict) -> str:
    for key in ("label", "name", "username"):
        if key in payload:
            reason = _check_str(key, payload[key], allow_empty=True)
            if reason:
                return reason
    # 契约示例里 strength_pct 可以是 null
    if "strength_pct" in payload and payload["strength_pct"] is not None:
        reason = _check_number("strength_pct", payload["strength_pct"], 0.0, 100.0)
        if reason:
            return reason
    if "duration" in payload and payload["duration"] is not None:
        reason = _check_number("duration", payload["duration"], 0.0, 300.0)
        if reason:
            return reason
    if "event_id" in payload:
        value = payload["event_id"]
        if value is not None and not isinstance(value, (str, int)):
            return "event_id:not_a_string_or_int"
    return ""


def _validate_pulse(payload: dict) -> str:
    # pulse 的实质就是 preset，空 preset 没有意义，直接拦下让调用方回退到 action=strength
    if "preset" not in payload:
        return "preset:missing"
    reason = _check_str("preset", payload["preset"], allow_empty=False)
    if reason:
        return reason
    if "channel" in payload:
        reason = _check_enum("channel", payload["channel"])
        if reason:
            return reason
    return ""


def _validate_set_strength(payload: dict) -> str:
    if "channel" not in payload:
        return "channel:missing"
    reason = _check_enum("channel", payload["channel"])
    if reason:
        return reason
    if "pct" not in payload:
        return "pct:missing"
    return _check_percent_int("pct", payload["pct"])


def _validate_adjust_strength(payload: dict) -> str:
    if "channel" not in payload:
        return "channel:missing"
    reason = _check_enum("channel", payload["channel"])
    if reason:
        return reason
    if "delta_pct" not in payload:
        return "delta_pct:missing"
    return _check_number("delta_pct", payload["delta_pct"], -100.0, 100.0)


#: ``status.fields`` 的最大序列化体积。超过就丢弃整条（DGHub 面板不需要这么大）。
STATUS_FIELDS_MAX_BYTES = 32 * 1024


def _validate_status(payload: dict) -> str:
    """``status`` 只校验结构，**不校验 ``fields`` 内部的键**。

    契约 3.1 与官方文档都写明 ``fields`` 是任意 key/value，``startup_check`` 等
    嵌套自检结构由主程序自己去宽松清洗。在客户端按键做白名单会把整条 status
    丢掉，导致面板永远没有状态。
    """
    fields = payload.get("fields")
    if not isinstance(fields, dict):
        return "fields:not_an_object"

    try:
        encoded = json.dumps(fields, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return "fields:not_json_serializable"
    if len(encoded) > STATUS_FIELDS_MAX_BYTES:
        return f"fields:too_large({len(encoded)}>{STATUS_FIELDS_MAX_BYTES})"

    # 值必须是 JSON 可序列化的；键必须是字符串
    for key in fields:
        if not isinstance(key, str) or not key:
            return "fields:non_string_key"

    # startup_check 是主程序依赖的结构：形状明显不对就整条拒绝，
    # 让 main.py 的 bug 在本地暴露，而不是把畸形数据推给 DGHub。
    if "startup_check" in fields:
        check = fields["startup_check"]
        if not isinstance(check, dict):
            return "fields.startup_check:not_an_object"
        steps = check.get("steps")
        if steps is not None and not isinstance(steps, list):
            return "fields.startup_check.steps:not_a_list"
        for step in steps or ():
            if not isinstance(step, dict):
                return "fields.startup_check.steps[]:not_an_object"
            if "state" in step and not isinstance(step["state"], str):
                return "fields.startup_check.steps[].state:not_a_string"
    return ""


def _validate_log(payload: dict) -> str:
    if "level" not in payload:
        return "level:missing"
    reason = _check_enum("level", payload["level"])
    if reason:
        return reason
    if "message" not in payload:
        return "message:missing"
    return _check_str("message", payload["message"], allow_empty=False)


def _validate_set_config(payload: dict) -> str:
    if "key" not in payload:
        return "key:missing"
    reason = _check_str("key", payload["key"], allow_empty=False)
    if reason:
        return reason
    if "value" not in payload:
        return "value:missing"
    try:
        json.dumps(payload["value"])
    except (TypeError, ValueError):
        return "value:not_json_serializable"
    return ""


def _validate_pong(payload: dict) -> str:
    if "t" not in payload:
        return "t:missing"
    return ""


_VALIDATORS = {
    "hello": _validate_hello,
    "trigger": _validate_trigger,
    "event": _validate_event,
    "pulse": _validate_pulse,
    "set_strength": _validate_set_strength,
    "adjust_strength": _validate_adjust_strength,
    "status": _validate_status,
    "log": _validate_log,
    "set_config": _validate_set_config,
    "pong": _validate_pong,
}


def _validate(payload: object) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "payload:not_an_object"

    op = payload.get("op")
    if not isinstance(op, str) or not op:
        return False, "op:missing"

    allowed = OP_KEYS.get(op)
    if allowed is None:
        return False, f"op:unknown({op})"

    for key in payload:
        if not isinstance(key, str):
            return False, "key:not_a_string"
        if key not in allowed:
            return False, f"extra_key:{key}"

    reason = _VALIDATORS[op](payload)
    if reason:
        return False, reason
    return True, ""


def validate_outgoing(payload: object) -> tuple[bool, str]:
    """校验一条客户端 -> 服务端消息。

    返回 ``(ok, reason)``。``ok`` 为 False 时 ``reason`` 是形如
    ``extra_key:foo`` / ``action:not_in(both/strength/waveform)`` 的短串，
    用来打日志定位 bug。被判定非法的消息调用方必须丢弃，**绝不发送**。
    """
    return _validate(payload)


# --------------------------------------------------------------------------- #
# 默认值
# --------------------------------------------------------------------------- #


def _env_truthy(name: str) -> bool:
    value = os.environ.get(name)
    if value is None:
        return False
    return value.strip().lower() not in ("", "0", "false", "no", "off")


def _default_manifest() -> dict:
    plugin_id = (os.environ.get("DGHUB_PLUGIN_ID") or "").strip() or "ets2_dglab"
    return {
        "id": plugin_id,
        "name": "欧卡2 x DG-LAB",
        "version": "0.1.0",
        "sdk": "1",
    }


def _parse_port(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= 65535 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        port = int(text)
    except (TypeError, ValueError):
        return None
    return port if 0 < port <= 65535 else None


def _parse_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #


class DGHubClient:
    """DGHub 外部插件 WebSocket 客户端（同步接口 + 内部后台事件循环）。

    >>> client = DGHubClient()
    >>> client.connect()
    >>> client.send({"op": "log", "level": "info", "message": "hi"})
    """

    def __init__(
        self,
        host=None,
        port=None,
        token=None,
        manifest=None,
        loop_interval=0.05,
        reconnect_delay=2.0,
    ):
        self.host = _parse_text(host if host is not None else os.environ.get("DGHUB_HOST"))
        self.port = _parse_port(port if port is not None else os.environ.get("DGHUB_PORT"))
        self.token = _parse_text(
            token if token is not None else os.environ.get("DGHUB_TOKEN")
        )

        if manifest is None:
            self.manifest = _default_manifest()
        elif isinstance(manifest, dict):
            self.manifest = dict(manifest)  # 透传，只做浅拷贝防止调用方改动
        else:
            self.manifest = None  # type: ignore[assignment]

        self.loop_interval = self._positive_float(loop_interval, 0.05)
        self.reconnect_delay = self._positive_float(reconnect_delay, 2.0, allow_zero=True)
        self.debug = _debug_enabled()

        self._lock = threading.RLock()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_ready = threading.Event()
        self._outbound: asyncio.Queue | None = None
        self._connect_lock: asyncio.Lock | None = None

        self._ws = None
        self._reader_task: asyncio.Task | None = None
        self._writer_task: asyncio.Task | None = None

        self._connected = False
        self._accepted = False
        self._stop_event = threading.Event()
        self._remote_stop = False

        self._inbound: queue.Queue = queue.Queue()
        self._pending_inbound: list[dict] = []

        # 诊断计数 / 记录
        self.rejects: list[tuple[str, str]] = []
        self.sent_count = 0
        self.recv_count = 0
        self.connect_count = 0
        self.last_error: str | None = None
        self.last_ack: dict | None = None

    # -- 基础属性 --------------------------------------------------------- #

    @staticmethod
    def _positive_float(value: object, default: float, allow_zero: bool = False) -> float:
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        if number < 0 or (number == 0 and not allow_zero):
            return default
        return number

    @property
    def url(self) -> str | None:
        """``ws://host:port/ws/plugin?token=token``；缺 host/port/token 时为 None。"""
        if not self.host or self.port is None or not self.token:
            return None
        return f"ws://{self.host}:{self.port}/ws/plugin?token={self.token}"

    @property
    def connected(self) -> bool:
        with self._lock:
            return bool(self._connected and self._accepted)

    @property
    def accepted(self) -> bool:
        with self._lock:
            return self._accepted

    @property
    def stopped(self) -> bool:
        """是否收到过服务端 ``stop``。"""
        return self._remote_stop

    @property
    def closed(self) -> bool:
        return self._closed

    def __repr__(self) -> str:  # pragma: no cover - 诊断用
        return (
            f"<DGHubClient host={self.host!r} port={self.port!r} "
            f"connected={self.connected} closed={self._closed}>"
        )

    # -- 后台线程 / 事件循环 ----------------------------------------------- #

    def _ensure_thread(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return True
            self._loop_ready.clear()
            thread = threading.Thread(
                target=self._thread_main, name="dghub-client-loop", daemon=True
            )
            self._thread = thread
            thread.start()
        return self._loop_ready.wait(5.0)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
        except Exception:  # pragma: no cover
            pass

        self._outbound = asyncio.Queue(maxsize=_SEND_QUEUE_LIMIT)
        self._connect_lock = asyncio.Lock()
        self._loop = loop
        self._loop_ready.set()

        try:
            loop.run_forever()
        except BaseException:  # pragma: no cover - run_forever 不应抛
            if self.debug:
                traceback.print_exc()
        finally:
            self._loop_ready.clear()
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except BaseException:  # pragma: no cover
                pass
            finally:
                try:
                    loop.close()
                except BaseException:  # pragma: no cover
                    pass

    # -- 连接 / 握手 ------------------------------------------------------- #

    def connect(self) -> bool:
        """同步阻塞握手；返回服务端 ``hello_ack.accepted``。"""
        url = self.url
        if url is None:
            self.last_error = "missing host/port/token"
            return False
        if websockets is None:
            self.last_error = f"websockets unavailable: {_WEBSOCKETS_IMPORT_ERROR}"
            return False
        if not self._ensure_thread():
            self.last_error = "event loop thread failed to start"
            return False
        loop = self._loop
        if loop is None or not loop.is_running():
            return False

        try:
            future = asyncio.run_coroutine_threadsafe(self._async_connect(), loop)
        except BaseException as exc:  # pragma: no cover
            self.last_error = f"submit failed: {exc!r}"
            return False

        try:
            return bool(future.result(timeout=_DEFAULT_OPEN_TIMEOUT + _HANDSHAKE_TIMEOUT + 5.0))
        except BaseException as exc:
            self.last_error = f"connect failed: {exc!r}"
            try:
                future.cancel()
            except BaseException:  # pragma: no cover
                pass
            self._set_connected(False)
            return False

    async def _async_connect(self) -> bool:
        lock = self._connect_lock
        if lock is None:  # pragma: no cover
            return False
        async with lock:
            if self._closed:
                return False
            if self._connected and self._accepted:
                return True

            await self._async_teardown_connection()

            url = self.url
            if url is None:
                return False

            try:
                ws = await asyncio.wait_for(
                    websockets.connect(
                        url,
                        ping_interval=None,
                        open_timeout=_DEFAULT_OPEN_TIMEOUT,
                        close_timeout=1.0,
                        max_size=1024 * 1024,
                    ),
                    timeout=_DEFAULT_OPEN_TIMEOUT + 2.0,
                )
            except asyncio.CancelledError:  # pragma: no cover
                raise
            except BaseException as exc:
                self.last_error = f"ws open failed: {exc!r}"
                self._set_connected(False)
                return False

            self._ws = ws
            self._pending_inbound = []

            try:
                accepted = await self._async_handshake(ws)
            except BaseException as exc:
                self.last_error = f"handshake failed: {exc!r}"
                accepted = False

            if not accepted:
                await self._async_teardown_connection()
                self._set_connected(False)
                return False

            self._start_io_tasks(ws)
            self._accept_pending()
            with self._lock:
                self._accepted = True
                self._connected = True
            self.connect_count += 1
            return True

    async def _async_handshake(self, ws) -> bool:
        hello = self._build_hello()
        ok, reason = validate_outgoing(hello)
        if not ok:  # pragma: no cover - 默认 manifest 一定合法
            self.last_error = f"manifest invalid: {reason}"
            return False

        try:
            await ws.send(json.dumps(hello, ensure_ascii=False))
        except BaseException as exc:
            self.last_error = f"hello send failed: {exc!r}"
            return False

        loop = asyncio.get_event_loop()
        deadline = loop.time() + _HANDSHAKE_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                self.last_error = "hello_ack timeout"
                return False
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                self.last_error = "hello_ack timeout"
                return False
            except asyncio.CancelledError:  # pragma: no cover
                raise
            except BaseException as exc:
                self.last_error = f"hello_ack read failed: {exc!r}"
                return False

            message = self._decode(raw)
            if message is None:
                continue

            op = message.get("op")
            if op == "hello_ack":
                self.last_ack = message
                if bool(message.get("accepted")):
                    return True
                self.last_error = f"hello_ack rejected: {message.get('reason')!r}"
                return False
            if op == "ping":
                await self._async_pong(ws, message.get("t"))
                continue
            # 极端情况下服务端先发 config 再 acks：缓存，握手成功后按序交给 poll
            self._pending_inbound.append(message)

    def _build_hello(self) -> dict:
        manifest = self.manifest if isinstance(self.manifest, dict) else _default_manifest()
        hello: dict = {"op": "hello"}
        if self.token:
            hello["token"] = self.token
        hello["manifest"] = dict(manifest)
        return hello

    def _start_io_tasks(self, ws) -> None:
        loop = self._loop
        if loop is None:  # pragma: no cover
            return
        self._writer_task = loop.create_task(self._writer_loop(ws))
        self._reader_task = loop.create_task(self._reader_loop(ws))

    def _accept_pending(self) -> None:
        pending = self._pending_inbound
        self._pending_inbound = []
        for message in pending:
            self.recv_count += 1
            self._inbound.put_nowait(message)

    # -- 收 / 发 ----------------------------------------------------------- #

    async def _reader_loop(self, ws) -> None:
        try:
            while True:
                try:
                    raw = await ws.recv()
                except asyncio.CancelledError:
                    raise
                except BaseException:
                    break
                message = self._decode(raw)
                if message is None:
                    continue
                op = message.get("op")
                if op == "ping":
                    await self._async_pong(ws, message.get("t"))
                    continue
                if op == "pong":
                    continue  # 我们不主动 ping，收到就丢
                self.recv_count += 1
                self._inbound.put_nowait(message)
        except asyncio.CancelledError:
            pass
        except BaseException as exc:  # pragma: no cover
            self.last_error = f"reader crashed: {exc!r}"
        finally:
            if self._ws is ws:
                self._set_connected(False)
            writer = self._writer_task
            if writer is not None and not writer.done():
                writer.cancel()

    async def _writer_loop(self, ws) -> None:
        outbound = self._outbound
        if outbound is None:  # pragma: no cover
            return
        try:
            while True:
                data = await outbound.get()
                await ws.send(data)
        except asyncio.CancelledError:
            pass
        except BaseException as exc:
            self.last_error = f"writer stopped: {exc!r}"

    async def _async_pong(self, ws, t) -> None:
        payload = {"op": "pong", "t": t}
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except BaseException:  # pragma: no cover
            pass

    @staticmethod
    def _decode(raw) -> dict | None:
        if isinstance(raw, (bytes, bytearray, memoryview)):
            try:
                raw = bytes(raw).decode("utf-8", "replace")
            except BaseException:  # pragma: no cover
                return None
        if not isinstance(raw, str):
            return None
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(message, dict):
            return None
        return message

    # -- 对外同步接口 ------------------------------------------------------ #

    def send(self, payload: dict) -> bool:
        """线程安全地发一条消息。非法字段 / 未连接 → False（不抛异常）。"""
        if not isinstance(payload, dict):
            self._record_reject("<payload>", "payload:not_an_object")
            return False

        ok, reason = validate_outgoing(payload)
        if not ok:
            self._record_reject(str(payload.get("op")), reason)
            return False

        op = payload["op"]
        if op == "hello":
            # 握手只能由 connect() 内部发起。外部重复注入 hello 会被 DGHub 当成
            # 第二帧 hello 直接断开，所以这里主动拦下。
            self._record_reject("hello", "hello_not_sendable_via_send")
            return False
        with self._lock:
            if op == "pong":
                if not self._connected:
                    return False
            elif not (self._connected and self._accepted):
                return False

        try:
            data = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError):
            self._record_reject(op, "payload:not_json_serializable")
            return False

        loop = self._loop
        outbound = self._outbound
        if loop is None or outbound is None or not loop.is_running():
            return False

        try:
            loop.call_soon_threadsafe(outbound.put_nowait, data)
        except BaseException as exc:
            self.last_error = f"send failed: {exc!r}"
            return False

        self.sent_count += 1
        return True

    def _record_reject(self, op: str, reason: str) -> None:
        entry = (str(op), str(reason))
        self.rejects.append(entry)
        if len(self.rejects) > 256:
            del self.rejects[: len(self.rejects) - 256]
        if self.debug:
            print(f"[dghub] REJECT {op} reason={reason}", file=sys.stderr)

    def poll(self, timeout: float = 0.0) -> dict:
        """取下一条服务端消息；没有则返回 ``{}``。"""
        try:
            if timeout is None:
                return self._inbound.get()
            if timeout <= 0:
                return self._inbound.get_nowait()
            return self._inbound.get(timeout=timeout)
        except queue.Empty:
            return {}

    def _next_message(self, timeout: float) -> dict | None:
        message = self.poll(timeout)
        return message or None

    @property
    def pending_count(self) -> int:
        return self._inbound.qsize()

    # -- 主循环 ------------------------------------------------------------ #

    def run_forever(self, on_message, on_tick, tick_interval=1 / 20) -> None:
        """阻塞主循环：维持连接、自动重连、ping->pong、派发消息与 tick。

        退出条件：``close()`` 被调用、或收到服务端 ``stop``。
        返回后客户端已被关闭（线程结束），不会泄漏。
        """
        tick = self._positive_float(tick_interval, 1 / 20.0)
        next_tick = time.monotonic() + tick
        try:
            while not self._stop_event.is_set():
                if not self.connected:
                    if not self.connect():
                        if self._stop_event.wait(self.reconnect_delay):
                            break
                        continue
                    next_tick = time.monotonic() + tick

                now = time.monotonic()
                if now >= next_tick:
                    self._invoke(on_tick, self)
                    next_tick = time.monotonic() + tick

                wait = min(self.loop_interval, max(0.0, next_tick - time.monotonic()))
                message = self._next_message(wait)
                if message is None:
                    continue

                self._dispatch(on_message, message)
                if message.get("op") == "stop":
                    self._remote_stop = True
                    break

                while True:
                    follow = self._next_message(0.0)
                    if follow is None:
                        break
                    self._dispatch(on_message, follow)
                    if follow.get("op") == "stop":
                        self._remote_stop = True
                        break
                if self._remote_stop:
                    break
        finally:
            try:
                self.close()
            except BaseException:  # pragma: no cover
                pass

    def _invoke(self, callback, *args) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except BaseException:
            if self.debug:
                traceback.print_exc()

    def _dispatch(self, on_message, message: dict) -> None:
        self._invoke(on_message, message)

    # -- 关闭 -------------------------------------------------------------- #

    def close(self) -> None:
        """任意线程可调；幂等；不抛异常，不泄漏线程。"""
        with self._lock:
            self._closed = True
        self._stop_event.set()

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(self._async_shutdown(), loop)
                try:
                    future.result(timeout=3.0)
                except BaseException:
                    try:
                        future.cancel()
                    except BaseException:  # pragma: no cover
                        pass
            except BaseException:  # pragma: no cover
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except BaseException:  # pragma: no cover
                pass

        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            try:
                thread.join(timeout=5.0)
            except BaseException:  # pragma: no cover
                pass

        self._set_connected(False)

    def __enter__(self) -> "DGHubClient":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    async def _async_shutdown(self) -> None:
        await self._async_teardown_connection()

    async def _async_teardown_connection(self) -> None:
        ws = self._ws
        self._ws = None
        for task in (self._reader_task, self._writer_task):
            if task is not None and not task.done():
                try:
                    task.cancel()
                except BaseException:  # pragma: no cover
                    pass
        tasks = [t for t in (self._reader_task, self._writer_task) if t is not None]
        self._reader_task = None
        self._writer_task = None
        if tasks:
            try:
                current = asyncio.current_task()
            except BaseException:  # pragma: no cover
                current = None
            wait_for = [t for t in tasks if t is not current]
            if wait_for:
                try:
                    await asyncio.gather(*wait_for, return_exceptions=True)
                except BaseException:  # pragma: no cover
                    pass
        if ws is not None:
            try:
                await ws.close()
            except BaseException:
                pass

    def _set_connected(self, value: bool) -> None:
        with self._lock:
            self._connected = bool(value)
            if not value:
                self._accepted = False
