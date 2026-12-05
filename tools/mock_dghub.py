"""假的 DGHub 主程序（WebSocket 服务端），用于离线联调与单测。

两种用法：

命令行（人工联调）::

    python tools/mock_dghub.py --port 8765 --token test123
    python tools/mock_dghub.py --device --ping-interval 5

进程内（单测）::

    from tools.mock_dghub import MockDGHub

    mock = MockDGHub(token="test123")
    port = mock.start()                 # 起后台线程，返回真实监听端口（port=0 => 随机空闲端口）
    ...
    mock.push_stop()                    # 给所有连接推 {"op":"stop",...}
    mock.messages                       # 服务端收到的业务消息（不含 hello）
    mock.rejects                        # 被拒的消息记录
    mock.stop()

行为对齐 docs/CONTRACT.md：

* ``/ws/plugin?token=`` 路径 + token 校验，token 不对直接关闭（4001）。
* 第一帧必须是 ``hello``，且 ``manifest.sdk == "1"``、``id/name/version`` 非空，
  否则回 ``hello_ack accepted=false``（或直接关闭）后断开。
* 握手成功后立刻推一次 ``config``；``--device`` 时再推 ``device_info``。
* 定期发 ``ping``，记录客户端回的 ``pong``。
* 严格校验客户端发来的 ``op`` 与字段（照 CONTRACT 3.1 各校验一遍）。遇到表外字段
  就往 stdout 打 ``REJECT <op> extra=<key>`` 并记录——这是抓客户端 bug 的主要手段。

注意：本文件里的白名单是**独立**于 ``plugin/dghub_client.py`` 手写的一份，
故意不 import 客户端那张表，这样两边才能互相验证（同源的话同一处笔误会同时掩盖）。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import sys
import threading
import time
import traceback
import urllib.parse

import websockets

__all__ = ["MockDGHub", "serve", "main", "check_client_message", "DEFAULT_CONFIG"]


DEFAULT_CONFIG = {
    "channel": "both",
    "idle_strength": 0,
    "presets": ["呼吸", "潮汐", "连击", "心跳"],
    "max_delta_pct": 40,
    "min_interval_s": 0.8,
}

#: 客户端 -> 服务端允许的顶层字段（CONTRACT 3.1，加 protocol 的 pong）
CLIENT_OP_KEYS = {
    "hello": frozenset({"op", "token", "manifest"}),
    "pong": frozenset({"op", "t"}),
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
}

ENUM_VALUES = {
    "action": frozenset({"both", "strength", "waveform"}),
    "strength_mode": frozenset({"rollback", "permanent"}),
    "channel": frozenset({"a", "b", "both"}),
    "level": frozenset({"debug", "info", "warning", "error"}),
}

#: status.fields 的最大序列化体积（与客户端一致）
STATUS_FIELDS_MAX_BYTES = 32 * 1024

MANIFEST_REQUIRED = ("id", "name", "version", "sdk")


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(key: str, value: object, lo: float, hi: float) -> str:
    if not _is_number(value):
        return f"{key}=not_a_number"
    if float(value) < lo or float(value) > hi:  # type: ignore[arg-type]
        return f"{key}=out_of_range({lo:g}..{hi:g})"
    return ""


def _text(key: str, value: object, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        return f"{key}=not_a_string"
    if not allow_empty and not value:
        return f"{key}=empty"
    return ""


def _enum(key: str, value: object) -> str:
    allowed = ENUM_VALUES[key]
    if not isinstance(value, str) or value not in allowed:
        return f"{key}=not_in({''.join(sorted(allowed))})"
    return ""


def check_client_message(message: object) -> tuple[bool, str, str]:
    """校验一条客户端消息，返回 ``(ok, kind, detail)``。

    ``kind``：``""``（通过）/ ``"extra"``（表外字段，``detail`` 是那个 key）/
    ``"invalid"``（取值或必需字段有问题，``detail`` 是原因）。
    """
    if not isinstance(message, dict):
        return False, "invalid", "payload_not_object"

    op = message.get("op")
    if not isinstance(op, str) or not op:
        return False, "invalid", "op_missing"

    allowed = CLIENT_OP_KEYS.get(op)
    if allowed is None:
        return False, "invalid", f"unknown_op({op})"

    for key in message:
        if not isinstance(key, str) or key not in allowed:
            return False, "extra", str(key)

    reason = ""
    if op == "pong":
        if "t" not in message:
            reason = "t=missing"
    elif op == "trigger":
        if "action" not in message:
            reason = "action=missing"
        else:
            reason = _enum("action", message["action"])
            if not reason and "delta_pct" in message:
                reason = _number("delta_pct", message["delta_pct"], -100.0, 100.0)
            if not reason and "strength_mode" in message:
                reason = _enum("strength_mode", message["strength_mode"])
            if not reason and "duration_s" in message:
                reason = _number("duration_s", message["duration_s"], 0.0, 300.0)
            if not reason and "channel" in message:
                reason = _enum("channel", message["channel"])
            for key in ("preset", "label", "username"):
                if not reason and key in message:
                    reason = _text(key, message[key])
    elif op == "event":
        for key in ("label", "name", "username"):
            if not reason and key in message:
                reason = _text(key, message[key])
        if not reason and message.get("strength_pct") is not None:
            reason = _number("strength_pct", message["strength_pct"], 0.0, 100.0)
        if not reason and message.get("duration") is not None:
            reason = _number("duration", message["duration"], 0.0, 300.0)
        if not reason and "event_id" in message:
            value = message["event_id"]
            if value is not None and not isinstance(value, (str, int)):
                reason = "event_id=not_a_string_or_int"
    elif op == "pulse":
        if "preset" not in message:
            reason = "preset=missing"
        else:
            reason = _text("preset", message["preset"], allow_empty=False)
            if not reason and "channel" in message:
                reason = _enum("channel", message["channel"])
    elif op == "set_strength":
        if "channel" not in message:
            reason = "channel=missing"
        else:
            reason = _enum("channel", message["channel"])
            if not reason:
                if "pct" not in message:
                    reason = "pct=missing"
                elif not _is_number(message["pct"]):
                    reason = "pct=not_a_number"
                elif isinstance(message["pct"], float) and not float(message["pct"]).is_integer():
                    reason = "pct=not_an_integer_percent"
                else:
                    reason = _number("pct", message["pct"], 0.0, 100.0)
    elif op == "adjust_strength":
        if "channel" not in message:
            reason = "channel=missing"
        else:
            reason = _enum("channel", message["channel"])
            if not reason:
                if "delta_pct" not in message:
                    reason = "delta_pct=missing"
                else:
                    reason = _number("delta_pct", message["delta_pct"], -100.0, 100.0)
    elif op == "status":
        # fields 内部是任意 key/value（CONTRACT 3.1），只校验它是 dict 且可序列化，
        # 不能按键做白名单——startup_check 等嵌套结构就是靠这个通道传的。
        fields = message.get("fields")
        if not isinstance(fields, dict):
            reason = "fields=not_an_object"
        else:
            try:
                encoded = json.dumps(fields, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                reason = "fields=not_json_serializable"
                encoded = b""
            if not reason and len(encoded) > STATUS_FIELDS_MAX_BYTES:
                reason = f"fields=too_large({len(encoded)})"
            if not reason:
                for key in fields:
                    if not isinstance(key, str) or not key:
                        reason = "fields=non_string_key"
                        break
    elif op == "log":
        if "level" not in message:
            reason = "level=missing"
        else:
            reason = _enum("level", message["level"])
            if not reason:
                if "message" not in message:
                    reason = "message=missing"
                else:
                    reason = _text("message", message["message"], allow_empty=False)
    elif op == "set_config":
        if "key" not in message:
            reason = "key=missing"
        else:
            reason = _text("key", message["key"], allow_empty=False)
            if not reason:
                if "value" not in message:
                    reason = "value=missing"
                else:
                    try:
                        json.dumps(message["value"])
                    except (TypeError, ValueError):
                        reason = "value=not_json_serializable"

    if reason:
        return False, "invalid", reason
    return True, "", ""


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def _timestamp() -> str:
    now = time.time()
    return time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"


def _parse_query(path: str) -> dict:
    query = {}
    if not path or "?" not in path:
        return query
    raw = path.partition("?")[2]
    for part in raw.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        query[urllib.parse.unquote(key)] = urllib.parse.unquote(value)
    return query


def _split_path(path: str) -> str:
    if not path:
        return ""
    return path.partition("?")[0]


class _Connection:
    """一条已建立的连接。"""

    __slots__ = ("ws", "path", "remote", "connected_at", "pongs", "ping_task", "next_seq")

    def __init__(self, ws, path: str):
        self.ws = ws
        self.path = path
        self.remote = getattr(ws, "remote_address", None)
        self.connected_at = time.time()
        self.pongs = 0
        self.ping_task: asyncio.Task | None = None
        self.next_seq = 0


# --------------------------------------------------------------------------- #
# 服务端
# --------------------------------------------------------------------------- #


class MockDGHub:
    """可编程的假 DGHub 服务端。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str = "test123",
        *,
        manifest_sdk: str = "1",
        send_config: bool = True,
        device: bool = False,
        device_type: str = "v3",
        max_strength: int = 200,
        ping_interval: float | None = None,
        strict_close: bool = True,
        path_prefix: str = "/ws/plugin",
        config: dict | None = None,
        verbose: bool = False,
    ):
        self.host = host
        self.port = port
        self.token = token
        self.manifest_sdk = str(manifest_sdk)
        self.send_config = send_config
        self.device = device
        self.device_type = device_type
        self.max_strength = max_strength
        self.ping_interval = ping_interval
        self.strict_close = strict_close
        self.path_prefix = path_prefix
        self.config = dict(DEFAULT_CONFIG if config is None else config)
        self.verbose = verbose

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._connections: dict[int, _Connection] = {}
        self._stopping = False

        # 观测数据（供测试断言）
        self.messages: list[dict] = []
        self.hellos: list[dict] = []
        self.rejects: list[dict] = []
        self.events: list[dict] = []
        self.hello_count = 0
        self.accepted_connections = 0
        self.rejected_connections = 0
        self.bad_token_count = 0
        self.pong_count = 0
        self.ping_sent = 0
        self.disconnects = 0
        self.listening_port: int | None = None

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self, timeout: float = 10.0) -> int:
        """启动服务端并返回监听端口（阻塞到确实在监听）。"""
        with self._lock:
            if self.running and self.listening_port:
                return self.listening_port
            self._ready.clear()
            self._startup_error = None
            self._stopping = False
            thread = threading.Thread(
                target=self._thread_main, name="mock-dghub", daemon=True
            )
            self._thread = thread
            thread.start()

        if not self._ready.wait(timeout):
            raise RuntimeError("mock DGHub failed to start within %.1fs" % timeout)
        if self._startup_error is not None:
            raise RuntimeError(f"mock DGHub failed to start: {self._startup_error!r}")
        if self.listening_port is None:
            raise RuntimeError("mock DGHub started without a listening socket")
        return self.listening_port

    def stop(self, timeout: float = 5.0) -> None:
        """关闭服务端（幂等，任意线程可调）。"""
        loop = self._loop
        self._stopping = True
        if loop is not None and loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(self._async_stop(), loop)
                try:
                    future.result(timeout=timeout)
                except BaseException:
                    future.cancel()
            except BaseException:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except BaseException:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None
        self.listening_port = None

    def __enter__(self) -> "MockDGHub":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def url(self, token: str | None = None) -> str:
        port = self.listening_port or self.port
        token = self.token if token is None else token
        return f"ws://{self.host}:{port}{self.path_prefix}?token={token}"

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
        except BaseException:  # pragma: no cover
            pass
        self._loop = loop
        try:
            loop.run_until_complete(self._async_start())
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
            try:
                loop.close()
            except BaseException:  # pragma: no cover
                pass
            return

        self._ready.set()
        try:
            loop.run_forever()
        except BaseException:  # pragma: no cover
            if self.verbose:
                traceback.print_exc()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except BaseException:  # pragma: no cover
                pass
            finally:
                try:
                    loop.close()
                except BaseException:  # pragma: no cover
                    pass

    async def _async_start(self) -> None:
        server = await websockets.serve(
            self._handle,
            self.host,
            self.port,
            ping_interval=None,  # 应用层自己发 ping，不用协议层心跳
            max_size=1024 * 1024,
        )
        self._server = server
        sockets = getattr(server, "sockets", None) or ()
        if sockets:
            self.listening_port = int(sockets[0].getsockname()[1])
        else:  # pragma: no cover - 老版本可能没有 sockets 属性
            self.listening_port = int(self.port)

    async def _async_stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                result = server.close()
                if inspect.isawaitable(result):
                    await result
            except BaseException:  # pragma: no cover
                pass

        for conn in list(self._connections.values()):
            try:
                await conn.ws.close(code=1001, reason="mock shutting down")
            except BaseException:
                pass
            if conn.ping_task is not None and not conn.ping_task.done():
                conn.ping_task.cancel()

        if server is not None:
            wait_closed = getattr(server, "wait_closed", None)
            if wait_closed is not None:
                try:
                    result = wait_closed()
                    if inspect.isawaitable(result):
                        await result
                except BaseException:  # pragma: no cover
                    pass

    # -- 连接处理 ---------------------------------------------------------- #

    @staticmethod
    def _split_args(args: tuple):
        """兼容 handle(ws) 与 handle(ws, path) 两种调用约定。"""
        ws = None
        path = ""
        for item in args:
            if hasattr(item, "recv") and hasattr(item, "send"):
                ws = item
            elif isinstance(item, str):
                path = item
        if not path and ws is not None:
            request = getattr(ws, "request", None)
            path = getattr(request, "path", None) or getattr(ws, "path", None) or ""
        return ws, path

    async def _handle(self, *args) -> None:
        ws, path = self._split_args(args)
        if ws is None:  # pragma: no cover
            return

        query = _parse_query(path)
        token = query.get("token")
        prefix = _split_path(path)

        if prefix != self.path_prefix:
            self._record_event("bad_path", path=path)
            self._log(f"REJECT connection path={prefix!r} (want {self.path_prefix!r})")
            await self._safe_close(ws, 4004, "bad path")
            return

        if self.token is not None and token != self.token:
            with self._cond:
                self.bad_token_count += 1
                self.rejected_connections += 1
                self._cond.notify_all()
            self._record_event("bad_token", token=token, path=path)
            self._log(f"REJECT connection token={token!r} (want {self.token!r})")
            await self._safe_close(ws, 4001, "bad token")
            return

        conn = _Connection(ws, path)
        with self._cond:
            self._connections[id(ws)] = conn
            self.accepted_connections += 1
            self._cond.notify_all()
        self._log(f"CONNECT {path} from {conn.remote}")

        try:
            await self._serve_connection(conn)
        except asyncio.CancelledError:  # pragma: no cover
            raise
        except BaseException as exc:
            self._log(f"CONNECTION ERROR {exc!r}")
            if self.verbose:
                traceback.print_exc()
        finally:
            if conn.ping_task is not None and not conn.ping_task.done():
                conn.ping_task.cancel()
            with self._cond:
                self._connections.pop(id(ws), None)
                self.disconnects += 1
                self._cond.notify_all()
            self._log(f"DISCONNECT {path}")

    async def _serve_connection(self, conn: _Connection) -> None:
        first_frame = True
        async for raw in conn.ws:
            message = self._decode(raw)
            if message is None:
                self._reject("<raw>", "invalid", "malformed_json", raw)
                if self.strict_close:
                    await self._safe_close(conn.ws, 4002, "malformed json")
                    return
                continue

            op = message.get("op")

            if first_frame:
                first_frame = False
                accepted, reason = await self._accept_hello(conn, message)
                if not accepted:
                    await self._safe_close(conn.ws, 4003, reason or "hello rejected")
                    return
                continue

            if op == "hello":
                self._reject("hello", "invalid", "duplicate_hello", raw)
                if self.strict_close:
                    await self._safe_close(conn.ws, 4005, "duplicate hello")
                    return
                continue

            ok, kind, detail = check_client_message(message)

            with self._cond:
                self.messages.append(dict(message))
                if op == "pong":
                    self.pong_count += 1
                    conn.pongs += 1
                self._cond.notify_all()

            if op == "pong":
                self._log(f"<- pong t={message.get('t')!r}")
                continue

            self._log(f"<- {op} {json.dumps(message, ensure_ascii=False)}")

            if not ok:
                self._reject(str(op), kind, detail, raw)
                if self.strict_close:
                    await self._safe_close(conn.ws, 4004, f"invalid {op}")
                    return

        self._log("PEER CLOSED")

    async def _accept_hello(self, conn: _Connection, message: dict) -> tuple[bool, str]:
        if message.get("op") != "hello":
            self._reject(str(message.get("op")), "invalid", "first_frame_not_hello", message)
            return False, "first frame must be hello"

        manifest = message.get("manifest")
        if not isinstance(manifest, dict):
            await self._safe_send(
                conn.ws,
                {
                    "op": "hello_ack",
                    "sdk_version": "1.0",
                    "accepted": False,
                    "reason": "manifest missing",
                },
            )
            self._reject("hello", "invalid", "manifest_not_object", message)
            return False, "manifest missing"

        for key in MANIFEST_REQUIRED:
            value = manifest.get(key)
            if not isinstance(value, str) or not value.strip():
                await self._safe_send(
                    conn.ws,
                    {
                        "op": "hello_ack",
                        "sdk_version": "1.0",
                        "accepted": False,
                        "reason": f"manifest.{key} required",
                    },
                )
                self._reject("hello", "invalid", f"manifest.{key}=empty", message)
                return False, f"manifest.{key} required"

        sdk = manifest.get("sdk")
        if str(sdk) != self.manifest_sdk:
            await self._safe_send(
                conn.ws,
                {
                    "op": "hello_ack",
                    "sdk_version": "1.0",
                    "accepted": False,
                    "reason": f"unsupported sdk {sdk!r}",
                },
            )
            self._reject("hello", "invalid", f"sdk={sdk!r}", message)
            return False, f"unsupported sdk {sdk!r}"

        with self._cond:
            self.hellos.append(dict(message))
            self.hello_count += 1
            self._cond.notify_all()
        self._log(f"<- hello manifest={json.dumps(manifest, ensure_ascii=False)}")

        sent = await self._safe_send(
            conn.ws,
            {"op": "hello_ack", "sdk_version": "1.0", "accepted": True, "reason": None},
        )
        if not sent:  # pragma: no cover
            return False, "client gone"

        if self.send_config:
            await self._safe_send(conn.ws, {"op": "config", "data": self.config})
        if self.device:
            await self._push_device_info(conn)

        if self.ping_interval:
            conn.ping_task = asyncio.get_running_loop().create_task(self._ping_loop(conn))
        return True, ""

    async def _ping_loop(self, conn: _Connection) -> None:
        interval = float(self.ping_interval or 0)
        if interval <= 0:  # pragma: no cover
            return
        try:
            while True:
                await asyncio.sleep(interval)
                payload = {"op": "ping", "t": round(time.monotonic(), 6)}
                if not await self._safe_send(conn.ws, payload):
                    return
                with self._cond:
                    self.ping_sent += 1
                    self._cond.notify_all()
        except asyncio.CancelledError:
            raise
        except BaseException:  # pragma: no cover
            return

    async def _push_device_info(self, conn: _Connection) -> bool:
        return await self._safe_send(
            conn.ws,
            {
                "op": "device_info",
                "connected": True,
                "device_type": self.device_type,
                "max_strength_a": self.max_strength,
                "max_strength_b": self.max_strength,
            },
        )

    # -- 工具 -------------------------------------------------------------- #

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

    async def _safe_send(self, ws, payload: dict) -> bool:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except BaseException:
            return False

    @staticmethod
    async def _safe_close(ws, code: int, reason: str) -> None:
        try:
            await ws.close(code=code, reason=reason)
        except BaseException:
            pass

    def _reject(self, op: str, kind: str, detail: str, raw) -> None:
        record = {
            "op": op,
            "kind": kind,
            "detail": detail,
            "key": detail if kind == "extra" else None,
            "raw": raw if isinstance(raw, (str, dict)) else repr(raw),
            "at": time.time(),
        }
        with self._cond:
            self.rejects.append(record)
            self._cond.notify_all()
        if kind == "extra":
            self._log(f"REJECT {op} extra={detail}")
        else:
            self._log(f"REJECT {op} invalid={detail}")

    def _record_event(self, kind: str, **payload) -> None:
        record = {"kind": kind, "at": time.time(), **payload}
        with self._cond:
            self.events.append(record)
            self._cond.notify_all()

    def _log(self, text: str) -> None:
        if not self.verbose:
            return
        try:
            print(f"[{_timestamp()}] {text}", flush=True)
        except BaseException:  # pragma: no cover - stdout 关闭等
            pass

    # -- 外部驱动 ---------------------------------------------------------- #

    def _submit(self, coro, timeout: float):
        loop = self._loop
        if loop is None or not loop.is_running():
            coro.close()
            return None
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=timeout)
        except BaseException:
            try:
                future.cancel()
            except BaseException:  # pragma: no cover
                pass
            return None

    async def _async_broadcast(self, payload: dict) -> int:
        count = 0
        for conn in list(self._connections.values()):
            if await self._safe_send(conn.ws, payload):
                count += 1
        return count

    def push(self, payload: dict, timeout: float = 3.0) -> int:
        """向所有在线连接推一条消息，返回成功发送的连接数。"""
        if not isinstance(payload, dict) or not payload.get("op"):
            raise ValueError("push() 需要一个至少含 op 的 dict")
        result = self._submit(self._async_broadcast(dict(payload)), timeout)
        return int(result or 0)

    def push_stop(self, reason: str = "manager.stop_plugin", timeout: float = 3.0) -> int:
        return self.push({"op": "stop", "reason": reason}, timeout=timeout)

    def push_ping(self, timeout: float = 3.0) -> int:
        return self.push({"op": "ping", "t": round(time.monotonic(), 6)}, timeout=timeout)

    def push_config(self, data: dict | None = None, timeout: float = 3.0) -> int:
        return self.push({"op": "config", "data": data if data is not None else self.config}, timeout=timeout)

    async def _async_drop_connections(self) -> int:
        count = 0
        for conn in list(self._connections.values()):
            try:
                await conn.ws.close(code=1011, reason="mock drop for reconnect test")
                count += 1
            except BaseException:
                pass
        return count

    def drop_connections(self, timeout: float = 3.0) -> int:
        """主动踢掉所有连接（模拟网络断开），供重连测试使用。"""
        result = self._submit(self._async_drop_connections(), timeout)
        return int(result or 0)

    # -- 等待 -------------------------------------------------------------- #

    def wait_until(self, predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
        """在锁内轮询配合 Condition 等待，直到 predicate() 为真。"""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                if predicate():
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return bool(predicate())
                self._cond.wait(min(interval, remaining))

    def wait_for_op(self, op: str, count: int = 1, timeout: float = 3.0) -> dict | None:
        """等到至少收到 ``count`` 条该 op 的消息，返回最后一条（超时返回 None）。"""
        self.wait_until(
            lambda: sum(1 for m in self.messages if m.get("op") == op) >= count,
            timeout=timeout,
        )
        matched = [m for m in self.messages if m.get("op") == op]
        return matched[-1] if len(matched) >= count else None

    def wait_for_reject(self, timeout: float = 3.0, count: int = 1) -> dict | None:
        self.wait_until(lambda: len(self.rejects) >= count, timeout=timeout)
        return self.rejects[-1] if len(self.rejects) >= count else None

    def ops(self) -> list[str]:
        with self._lock:
            return [str(m.get("op")) for m in self.messages]

    def has_op(self, op: str) -> bool:
        with self._lock:
            return any(m.get("op") == op for m in self.messages)

    def connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    def reset_records(self) -> None:
        with self._cond:
            self.messages.clear()
            self.hellos.clear()
            self.rejects.clear()
            self.events.clear()
            self._cond.notify_all()


async def serve(
    host: str = "127.0.0.1",
    port: int = 0,
    token: str = "test123",
    **kwargs,
) -> tuple[MockDGHub, int]:
    """在**当前**事件循环里起服务端（async 测试用），返回 ``(mock, port)``。

    同步单测请直接用 :meth:`MockDGHub.start`。
    """
    mock = MockDGHub(host=host, port=port, token=token, **kwargs)
    mock._loop = asyncio.get_running_loop()
    await mock._async_start()
    return mock, int(mock.listening_port or port)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mock_dghub",
        description="假 DGHub 主程序：本地 WebSocket 服务端，用于插件离线联调。",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765；0=随机）")
    parser.add_argument(
        "--token",
        default=os.environ.get("DGHUB_TOKEN") or "test123",
        help="校验的 token（默认取 DGHUB_TOKEN，否则 test123）",
    )
    parser.add_argument("--device", action="store_true", help="握手后额外推一次 device_info")
    parser.add_argument("--device-type", default="v3", help="device_info.device_type（默认 v3）")
    parser.add_argument("--max-strength", type=int, default=200, help="device_info 的强度上限")
    parser.add_argument(
        "--ping-interval",
        type=float,
        default=5.0,
        help="应用层 ping 间隔秒（默认 5.0；0 表示不发）",
    )
    parser.add_argument("--no-config", action="store_true", help="握手后不推 config")
    parser.add_argument(
        "--lenient", action="store_true", help="收到非法字段只记录不断开（默认断开，模拟 extra=forbid）"
    )
    parser.add_argument("--sdk", default="1", help="接受的 manifest.sdk（默认 1）")
    parser.add_argument("-q", "--quiet", action="store_true", help="不打印收到/发出的消息")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    mock = MockDGHub(
        host=args.host,
        port=args.port,
        token=args.token,
        manifest_sdk=args.sdk,
        send_config=not args.no_config,
        device=args.device,
        device_type=args.device_type,
        max_strength=args.max_strength,
        ping_interval=args.ping_interval if args.ping_interval > 0 else None,
        strict_close=not args.lenient,
        verbose=not args.quiet,
    )

    try:
        port = mock.start()
    except BaseException as exc:
        print(f"启动失败: {exc!r}", file=sys.stderr)
        return 1

    print("=" * 68)
    print("mock DGHub 已启动")
    print(f"  URL    : {mock.url()}")
    print(f"  token  : {args.token}")
    print(f"  sdk    : {args.sdk}   ping: {args.ping_interval}s   device: {args.device}")
    print("  环境变量： DGHUB_HOST=%s DGHUB_PORT=%d DGHUB_TOKEN=%s"
          % (args.host, port, args.token))
    print("  Ctrl+C 退出")
    print("=" * 68, flush=True)

    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n[ctrl-c] 正在关闭 ...", flush=True)
    finally:
        mock.stop()
        print("[mock] 已退出", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
