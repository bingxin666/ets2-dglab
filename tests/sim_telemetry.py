"""假的 ETS2 遥测共享内存模拟器 —— 没有游戏也能测。

用法（真实映射，验证 ``TelemetryReader`` 的 kernel32 路径）::

    from tests.sim_telemetry import SimTelemetry
    from plugin.telemetry import TelemetryReader

    with SimTelemetry() as sim:
        sim.write({"sdkActive": 1, "speed": 25.0, "gear": 5})
        reader = TelemetryReader()          # 名称必须是 Local\\SCSTelemetry
        snap = reader.read()
        assert snap.ok is True
        assert snap.speed_kmh == pytest.approx(90.0)

用法（纯字节，验证解析逻辑，不依赖真实映射）::

    buf = build_buffer({"speed": 10.0})
    reader = TelemetryReader(source=lambda: buf)
    assert reader.read().speed_kmh == pytest.approx(36.0)

实现要点：
- ``CreateFileMappingW(INVALID_HANDLE_VALUE, None, PAGE_READWRITE, 0, size, name)``
  + ``MapViewOfFile``，名字是 ``Local\\SCSTelemetry``，大小 32768。
- 映射已存在（游戏在跑 / 上一个模拟器没关）时复用：CreateFileMappingW 会
  返回同一个对象的新句柄（并置 ``ERROR_ALREADY_EXISTS``）；若因大小不同失败，
  退回 ``OpenFileMappingW``。
- 这里的偏移表是**按 CONTRACT §2.1 / §2.2 独立手抄**的，和
  ``plugin/telemetry.py`` 里的表互为校验：两边写错会立刻在测试里对不上。
"""

from __future__ import annotations

import ctypes
import struct
import sys
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple, Union

__all__ = [
    "SimTelemetry",
    "build_buffer",
    "FIELD_SPECS",
    "STRING_FIELDS",
    "TRAILER_STRING_OFFSETS",
    "DEFAULT_MAP_NAME",
    "MAP_SIZE",
]

DEFAULT_MAP_NAME = "Local\\SCSTelemetry"
MAP_SIZE = 32 * 1024
STRING_SIZE = 64

# Win32 常量
_FILE_MAP_READ = 0x0004
_FILE_MAP_WRITE = 0x0002
_FILE_MAP_ALL = _FILE_MAP_READ | _FILE_MAP_WRITE
_PAGE_READWRITE = 0x04
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_ALREADY_EXISTS = 183

_IS_WINDOWS = sys.platform.startswith("win")

Value = Union[int, float, bool, str, bytes, Sequence[Any], Tuple[int, int]]

# --------------------------------------------------------------------------
# 字段表：名字 -> (偏移, struct 格式)。全部显式小端。
# 逐条对应 docs/CONTRACT.md §2.1。
# --------------------------------------------------------------------------
FIELD_SPECS: Dict[str, Tuple[int, str]] = {
    # zone 1
    "sdkActive": (0, "<B"),
    "paused": (4, "<B"),
    "time": (8, "<Q"),
    # zone 2
    "telemetry_plugin_revision": (40, "<I"),
    "version_major": (44, "<I"),
    "version_minor": (48, "<I"),
    "game": (52, "<I"),
    "time_abs": (64, "<I"),
    "gears": (68, "<I"),
    "gears_reverse": (72, "<I"),
    # zone 3
    "gear": (504, "<i"),
    "gearDashboard": (508, "<i"),
    # zone 4
    "scale": (700, "<f"),
    "fuelCapacity": (704, "<f"),
    "engineRpmMax": (740, "<f"),
    "cargoMass": (748, "<f"),
    "speed": (948, "<f"),
    "engineRpm": (952, "<f"),
    "userSteer": (956, "<f"),
    "userThrottle": (960, "<f"),
    "userBrake": (964, "<f"),
    "userClutch": (968, "<f"),
    "cruiseControlSpeed": (988, "<f"),
    "airPressure": (992, "<f"),
    "brakeTemperature": (996, "<f"),
    "fuel": (1000, "<f"),
    "fuelAvgConsumption": (1004, "<f"),
    "wearEngine": (1036, "<f"),
    "wearTransmission": (1040, "<f"),
    "wearCabin": (1044, "<f"),
    "wearChassis": (1048, "<f"),
    "wearWheels": (1052, "<f"),
    "truckOdometer": (1056, "<f"),
    "routeDistance": (1060, "<f"),
    "speedLimit": (1068, "<f"),
    "jobDeliveredCargoDamage": (1456, "<f"),  # 未用，方便对照
    "jobDeliveredDistanceKm": (1460, "<f"),
    "cargoDamage": (1468, "<f"),  # job.cargoDamage
    "refuelAmount": (1464, "<f"),  # 未用，方便对照
    # zone 5（bool）
    "parkBrake": (1566, "<B"),
    "fuelWarning": (1570, "<B"),
    "engineEnabled": (1576, "<B"),
    "blinkerLeftOn": (1580, "<B"),
    "blinkerRightOn": (1581, "<B"),
    "lightsBeamHigh": (1584, "<B"),
    "lightsBeacon": (1585, "<B"),
    "lightsBrake": (1586, "<B"),
    "lightsHazard": (1588, "<B"),
    "cruiseControl": (1589, "<B"),
    # zone 6（fvector）
    "lv_accelerationX": (1868, "<f"),
    "lv_accelerationY": (1872, "<f"),
    "lv_accelerationZ": (1876, "<f"),
    "accelerationX": (1892, "<f"),
    "accelerationY": (1896, "<f"),
    "accelerationZ": (1900, "<f"),
    # zone 10（u64）
    "jobIncome": (4000, "<Q"),
    # zone 11（i64）
    "fineAmount": (4216, "<q"),
    "tollgatePayAmount": (4224, "<q"),
    "ferryPayAmount": (4232, "<q"),
    # zone 12（特殊事件 bool）
    "onJob": (4300, "<B"),
    "jobFinished": (4301, "<B"),
    "jobCancelled": (4302, "<B"),
    "jobDelivered": (4303, "<B"),
    "fined": (4304, "<B"),
    "tollgate": (4305, "<B"),
    "ferry": (4306, "<B"),
    "train": (4307, "<B"),
    "refuel": (4308, "<B"),
}

# 字符串字段：名字 -> 绝对偏移（char[64]）
STRING_FIELDS: Dict[str, int] = {
    "truckBrandId": 2300,
    "truckBrand": 2364,
    "truckId": 2428,
    "truckName": 2492,
    "cargo": 2620,
    "cityDst": 2748,
    "citySrc": 3004,
}

# 挂车区（zone 14）：基址 6000 + 1560*n
TRAILER_ZONE_BASE = 6000
TRAILER_ZONE_SIZE = 1560
TRAILER_COUNT = 10
TRAILER_FIELD_OFFSETS: Dict[str, int] = {
    "cargoDamage": 152,
    "wearChassis": 156,
    "wearWheels": 160,
    "wearBody": 164,
}

# bool[16]：名字 -> (偏移, 元素个数)
BOOL_ARRAY_FIELDS: Dict[str, Tuple[int, int]] = {
    "truck_wheelOnGround": (1590, 16),
}

# truck_wheelOnGround 这类 bool 数组的便捷写法：名字 -> 名字
_WHEEL_GROUND_KEY = "truck_wheelOnGround"

# Snapshot 风格的自定义键 -> 原始字段名（方便手工造数据，不参与断言）
ALIASES: Dict[str, str] = {
    "ok": "sdkActive",
    "stamp": "time",
    "telemetry_revision": "telemetry_plugin_revision",
    "speed_ms": "speed",
    "engine_rpm": "engineRpm",
    "engine_rpm_max": "engineRpmMax",
    "throttle": "userThrottle",
    "brake": "userBrake",
    "steer": "userSteer",
    "cruise_control": "cruiseControl",
    "accel_long": "accelerationX",
    "accel_lat": "accelerationY",
    "accel_vert": "accelerationZ",
    "air_pressure": "airPressure",
    "brake_temperature": "brakeTemperature",
    "fuel_capacity": "fuelCapacity",
    "fuel_warning": "fuelWarning",
    "wear_engine": "wearEngine",
    "wear_transmission": "wearTransmission",
    "wear_cabin": "wearCabin",
    "wear_chassis": "wearChassis",
    "wear_wheels": "wearWheels",
    "cargo_damage": "cargoDamage",
    "odometer_km": "truckOdometer",
    "on_job": "onJob",
    "job_delivered": "jobDelivered",
    "job_cancelled": "jobCancelled",
    "job_finished": "jobFinished",
    "park_brake": "parkBrake",
    "engine_on": "engineEnabled",
    "beam_high": "lightsBeamHigh",
    "beacon": "lightsBeacon",
    "brake_light": "lightsBrake",
    "hazard": "lightsHazard",
    "blinker_left": "blinkerLeftOn",
    "blinker_right": "blinkerRightOn",
    "truck_brand": "truckBrand",
    "truck_name": "truckName",
    "cargo_name": "cargo",
    "city_src": "citySrc",
    "city_dst": "cityDst",
    "fine_amount": "fineAmount",
    "job_income": "jobIncome",
    "trailer_cargo_damage": "trailer[0].cargoDamage",
    "trailer_wear_chassis": "trailer[0].wearChassis",
    "trailer_wear_wheels": "trailer[0].wearWheels",
    "trailer_wear_body": "trailer[0].wearBody",
}


# --------------------------------------------------------------------------
# 纯字节构造（不碰真实映射）
# --------------------------------------------------------------------------


def _encode_string(value: Value) -> bytes:
    """str/bytes -> char[64]（截断 + NUL 补齐）。"""
    if isinstance(value, str):
        raw = value.encode("utf-8", errors="replace")
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        raise TypeError("string field expects str/bytes, got %r" % (type(value).__name__,))
    raw = raw[:STRING_SIZE]
    return raw + b"\x00" * (STRING_SIZE - len(raw))


def _normalize_keys(values: Mapping[str, Value]) -> Dict[str, Value]:
    """展开别名、展开 trailer[n] 写法。"""
    out: Dict[str, Value] = {}
    for key, value in values.items():
        name = ALIASES.get(key, key)
        if name == "job.cargoDamage":
            name = "cargoDamage"
        out[name] = value
    return out


def _trailer_spec(name: str) -> Optional[Tuple[int, str]]:
    """把 "trailer[0].cargoDamage" / "trailer0.cargoDamage" 解析成绝对偏移。"""
    if not name.startswith("trailer"):
        return None
    rest = name[len("trailer"):]
    index = 0
    if rest.startswith("["):
        end = rest.find("]")
        if end < 0:
            return None
        try:
            index = int(rest[1:end])
        except ValueError:
            return None
        rest = rest[end + 1:]
    rest = rest.lstrip(".")
    field = TRAILER_FIELD_OFFSETS.get(rest)
    if field is None or not (0 <= index < TRAILER_COUNT):
        return None
    offset = TRAILER_ZONE_BASE + TRAILER_ZONE_SIZE * index + field
    return (offset, "<f")


def _pack_field(name: str, value: Value) -> Tuple[int, bytes]:
    """单个字段 -> (偏移, 打包后的字节)。"""
    spec = FIELD_SPECS.get(name)
    if spec is not None:
        offset, fmt = spec
        if fmt == "<B" and isinstance(value, bool):
            value = 1 if value else 0
        return (offset, struct.pack(fmt, value))

    offset = STRING_FIELDS.get(name)
    if offset is not None:
        return (offset, _encode_string(value))

    array = BOOL_ARRAY_FIELDS.get(name)
    if array is not None:
        offset, count = array
        return (offset, _pack_bool_array(value, count))

    trailer = _trailer_spec(name)
    if trailer is not None:
        offset, fmt = trailer
        return (offset, struct.pack(fmt, float(value)))

    raise KeyError("unknown telemetry field: %r" % (name,))


def _pack_bool_array(value: Value, count: int) -> bytes:
    """bool[N] 写入：int => 前 N 个为 True；序列 => 逐项；bool => 全 True/False。"""
    if isinstance(value, bool):
        flags = [value] * count
    elif isinstance(value, int):
        fill = max(0, min(count, value))
        flags = [True] * fill + [False] * (count - fill)
    elif isinstance(value, (bytes, bytearray)):
        flags = [bool(b) for b in bytes(value)[:count]]
        flags += [False] * (count - len(flags))
    elif isinstance(value, Iterable):
        flags = [bool(v) for v in list(value)[:count]]
        flags += [False] * (count - len(flags))
    else:
        raise TypeError(
            "bool array field expects bool/int/sequence, got %r"
            % (type(value).__name__,)
        )
    return bytes(1 if f else 0 for f in flags)


def build_buffer(
    values: Optional[Mapping[str, Value]] = None,
    size: int = MAP_SIZE,
    base: Optional[bytes] = None,
) -> bytes:
    """构造一块共享内存字节。``base`` 提供底稿，``values`` 覆盖字段。"""
    if base is None:
        buf = bytearray(size)
    else:
        buf = bytearray(base)
        if len(buf) < size:
            buf.extend(b"\x00" * (size - len(buf)))
    if values:
        for name, value in _normalize_keys(values).items():
            offset, data = _pack_field(name, value)
            if offset + len(data) > size:
                raise ValueError(
                    "field %r at %d (+%d) exceeds buffer size %d"
                    % (name, offset, len(data), size)
                )
            buf[offset:offset + len(data)] = data
    return bytes(buf)


# --------------------------------------------------------------------------
# kernel32 绑定
# --------------------------------------------------------------------------


class _Kernel32Writer(object):
    """CreateFileMappingW / MapViewOfFile / UnmapViewOfFile / CloseHandle。"""

    __slots__ = ("dll", "create_file_mapping", "open_file_mapping",
                 "map_view_of_file", "unmap_view_of_file", "close_handle",
                 "get_last_error")

    def __init__(self) -> None:
        if not _IS_WINDOWS:
            raise RuntimeError(
                "SimTelemetry needs Windows named shared memory "
                "(named mappings are a Win32 feature)."
            )
        dll = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]

        create_file_mapping = dll.CreateFileMappingW
        create_file_mapping.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_wchar_p,
        ]
        create_file_mapping.restype = ctypes.c_void_p

        open_file_mapping = dll.OpenFileMappingW
        open_file_mapping.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p,
        ]
        open_file_mapping.restype = ctypes.c_void_p

        map_view_of_file = dll.MapViewOfFile
        map_view_of_file.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_size_t,
        ]
        map_view_of_file.restype = ctypes.c_void_p

        unmap_view_of_file = dll.UnmapViewOfFile
        unmap_view_of_file.argtypes = [ctypes.c_void_p]
        unmap_view_of_file.restype = ctypes.c_int

        close_handle = dll.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        self.dll = dll
        self.create_file_mapping = create_file_mapping
        self.open_file_mapping = open_file_mapping
        self.map_view_of_file = map_view_of_file
        self.unmap_view_of_file = unmap_view_of_file
        self.close_handle = close_handle
        self.get_last_error = ctypes.get_last_error


_K32: Optional[_Kernel32Writer] = None


def _kernel32() -> _Kernel32Writer:
    global _K32
    if _K32 is None:
        _K32 = _Kernel32Writer()
    return _K32


# --------------------------------------------------------------------------
# 模拟器
# --------------------------------------------------------------------------


class SimTelemetry(object):
    """创建/写入真的 ``Local\\SCSTelemetry`` 命名共享内存。

    作为上下文管理器使用最方便；``close()`` 之后映射消失（若没有别的句柄）。

    参数
    ----
    map_name : 默认 ``Local\\SCSTelemetry``，与 ETS2 SDK 一致
    size     : 默认 32768，与 ``SCS_PLUGIN_MMF_SIZE`` 一致
    """

    __slots__ = ("map_name", "size", "_handle", "_ptr", "reused")

    def __init__(
        self,
        map_name: str = DEFAULT_MAP_NAME,
        size: int = MAP_SIZE,
    ) -> None:
        self.map_name = map_name
        self.size = int(size)
        self._handle: Optional[int] = None
        self._ptr: Optional[int] = None
        self.reused = False
        self._open()

    # -- 生命周期 ---------------------------------------------------------

    def _open(self) -> None:
        k32 = _kernel32()
        handle = k32.create_file_mapping(
            _INVALID_HANDLE_VALUE, None, _PAGE_READWRITE, 0,
            self.size, self.map_name,
        )
        last_error = ctypes.get_last_error()

        if handle and last_error == _ERROR_ALREADY_EXISTS:
            # 同名的已经有人建好了（游戏在跑 / 上一个模拟器没关），复用它。
            self.reused = True
        elif not handle:
            # 大小不一致（ERROR_INVALID_PARAMETER）等：退回打开已有映射。
            handle = k32.open_file_mapping(_FILE_MAP_ALL, 0, self.map_name)
            if not handle:
                raise OSError(
                    "CreateFileMappingW/OpenFileMappingW failed for %r "
                    "(WinError %d)" % (self.map_name, ctypes.get_last_error())
                )
            self.reused = True

        ptr = k32.map_view_of_file(handle, _FILE_MAP_ALL, 0, 0, 0)
        if not ptr:
            k32.close_handle(handle)
            raise OSError(
                "MapViewOfFile failed for %r (WinError %d)"
                % (self.map_name, ctypes.get_last_error())
            )
        self._handle = handle
        self._ptr = ptr

    def close(self) -> None:
        """解除映射 + 关句柄；可重复调用。"""
        k32 = _kernel32()
        ptr, handle = self._ptr, self._handle
        self._ptr = None
        self._handle = None
        if ptr:
            k32.unmap_view_of_file(ptr)
        if handle:
            k32.close_handle(handle)

    def __enter__(self) -> "SimTelemetry":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 调试
        return "<SimTelemetry %r size=%d open=%s>" % (
            self.map_name, self.size, self._ptr is not None,
        )

    def __del__(self) -> None:
        """兜底：被回收时释放句柄，别让映射泄漏到后面的测试。"""
        try:
            self.close()
        except Exception:
            pass

    # -- 写入 -------------------------------------------------------------

    @property
    def open(self) -> bool:
        return self._ptr is not None

    def _require_open(self) -> None:
        if self._ptr is None:
            raise RuntimeError("SimTelemetry is closed")

    def write_field(self, offset: int, fmt: str, value: Any) -> None:
        """按绝对偏移写一个字段。``fmt`` 是 struct 格式，如 ``"<f"`` / ``"<i"``。"""
        self._require_open()
        if not fmt.startswith(("<", ">", "=", "!", "@")):
            fmt = "<" + fmt
        data = struct.pack(fmt, value)
        if offset < 0 or offset + len(data) > self.size:
            raise ValueError(
                "write out of range: offset=%d size=%d buf=%d"
                % (offset, len(data), self.size)
            )
        ctypes.memmove(self._ptr + offset, data, len(data))

    def write_bytes(self, offset: int, data: bytes) -> None:
        """按绝对偏移写一段原始字节。"""
        self._require_open()
        payload = bytes(data)
        if offset < 0 or offset + len(payload) > self.size:
            raise ValueError(
                "write out of range: offset=%d size=%d buf=%d"
                % (offset, len(payload), self.size)
            )
        ctypes.memmove(self._ptr + offset, payload, len(payload))

    def write(self, values: Mapping[str, Value]) -> "SimTelemetry":
        """批量写字段。键可用原始名、Snapshot 别名或 ``trailer[0].xxx``。"""
        self._require_open()
        for name, value in _normalize_keys(values).items():
            offset, data = _pack_field(name, value)
            if offset + len(data) > self.size:
                raise ValueError(
                    "field %r at %d (+%d) exceeds mapping size %d"
                    % (name, offset, len(data), self.size)
                )
            ctypes.memmove(self._ptr + offset, data, len(data))
        return self

    def zero(self) -> "SimTelemetry":
        """整块清零。"""
        self._require_open()
        ctypes.memmove(self._ptr, b"\x00" * self.size, self.size)
        return self

    # -- 回读 -------------------------------------------------------------

    def read_back(self) -> bytes:
        """把映射内容读出来（和 TelemetryReader 用同一条路径）。"""
        self._require_open()
        return ctypes.string_at(self._ptr, self.size)

    def read_field(self, offset: int, fmt: str) -> Any:
        """按偏移读回单个字段。"""
        self._require_open()
        size = struct.calcsize(fmt if fmt[0] in "<>=!@" else "<" + fmt)
        raw = ctypes.string_at(self._ptr + offset, size)
        return struct.unpack(fmt if fmt[0] in "<>=!@" else "<" + fmt, raw)[0]


def build_buffer_for_pairs(pairs: Sequence[Tuple[int, str, Any]], size: int = MAP_SIZE) -> bytes:
    """按 ``(offset, fmt, value)`` 三元组造 buffer（测试自定义偏移用）。"""
    buf = bytearray(size)
    for offset, fmt, value in pairs:
        if not fmt.startswith(("<", ">", "=", "!", "@")):
            fmt = "<" + fmt
        data = struct.pack(fmt, value)
        buf[offset:offset + len(data)] = data
    return bytes(buf)


if __name__ == "__main__":  # pragma: no cover - 手工冒烟
    with SimTelemetry() as _sim:
        _sim.write({"sdkActive": 1, "speed": 25.0, "gear": 7, "truckBrand": "scania"})
        print("wrote, reused =", _sim.reused, "size =", _sim.size)
        print("read_back[948:952] =", _sim.read_back()[948:952].hex())
        print("speed =", _sim.read_field(948, "<f"))
