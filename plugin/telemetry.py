"""ETS2 / ATS 共享内存遥测读取器。

目标运行时是 DGHub 内嵌的 Python 3.11，**没有 ``mmap`` 模块**，
所以这里用 ``ctypes`` 直接调 ``kernel32``：

    OpenFileMappingW(FILE_MAP_READ, False, "Local\\\\SCSTelemetry")
        -> MapViewOfFile(h, FILE_MAP_READ, 0, 0, 0) -> void*
        -> ctypes.string_at(ptr, 32768)
        -> UnmapViewOfFile(ptr) / CloseHandle(h)

字段偏移来自 ``docs/CONTRACT.md`` §2.1 / §2.2，已对照
``scs-telemetry-common.hpp`` (PLUGIN_REVID 12) 的 zone 边界复算过。

只用 stdlib：``ctypes`` / ``struct`` / ``dataclasses`` / ``typing`` / ``os`` / ``sys`` / ``time``。
"""

from __future__ import annotations

import ctypes
import dataclasses
import struct
import sys
from typing import Callable, Dict, Optional, Tuple

__all__ = [
    "Snapshot",
    "TelemetryReader",
    "DEFAULT_MAP_NAME",
    "MAP_SIZE",
    "FIELD_OFFSETS",
]

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

DEFAULT_MAP_NAME = "Local\\SCSTelemetry"
MAP_SIZE = 32 * 1024  # SCS_PLUGIN_MMF_SIZE
STRING_SIZE = 64  # stringsize
TELEMETRY_REVISION = 12  # PLUGIN_REVID
TRAILER_ZONE_BASE = 6000
TRAILER_ZONE_SIZE = 1560
TRAILER_COUNT = 10

GAME_ETS2 = 1
GAME_ATS = 2

MS_TO_KMH = 3.6

# Win32 常量
FILE_MAP_READ = 0x0004
FILE_MAP_WRITE = 0x0002
PAGE_READWRITE = 0x04
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_IS_WINDOWS = sys.platform.startswith("win")


# --------------------------------------------------------------------------
# 字段偏移表（CONTRACT §2.1 / §2.2）
# --------------------------------------------------------------------------
# 供测试与诊断「逐字段断言」用；解析本身走 _PARSERS 里的闭包。
FIELD_OFFSETS: Dict[str, int] = {
    "sdkActive": 0,
    "paused": 4,
    "time": 8,
    "telemetry_plugin_revision": 40,
    "version_major": 44,
    "version_minor": 48,
    "game": 52,
    "time_abs": 64,
    "gears": 68,
    "gears_reverse": 72,
    "gear": 504,
    "gearDashboard": 508,
    "scale": 700,
    "fuelCapacity": 704,
    "engineRpmMax": 740,
    "cargoMass": 748,
    "speed": 948,
    "engineRpm": 952,
    "userSteer": 956,
    "userThrottle": 960,
    "userBrake": 964,
    "userClutch": 968,
    "cruiseControlSpeed": 988,
    "airPressure": 992,
    "brakeTemperature": 996,
    "fuel": 1000,
    "fuelAvgConsumption": 1004,
    "wearEngine": 1036,
    "wearTransmission": 1040,
    "wearCabin": 1044,
    "wearChassis": 1048,
    "wearWheels": 1052,
    "truckOdometer": 1056,
    "routeDistance": 1060,
    "speedLimit": 1068,
    "jobDeliveredDistanceKm": 1460,
    "job.cargoDamage": 1468,
    "parkBrake": 1566,
    "fuelWarning": 1570,
    "engineEnabled": 1576,
    "blinkerLeftOn": 1580,
    "blinkerRightOn": 1581,
    "lightsBeamHigh": 1584,
    "lightsBeacon": 1585,
    "lightsBrake": 1586,
    "lightsHazard": 1588,
    "cruiseControl": 1589,
    "truck_wheelOnGround": 1590,
    "lv_accelerationX": 1868,
    "lv_accelerationY": 1872,
    "lv_accelerationZ": 1876,
    "accelerationX": 1892,
    "accelerationY": 1896,
    "accelerationZ": 1900,
    "truckBrandId": 2300,
    "truckBrand": 2364,
    "truckId": 2428,
    "truckName": 2492,
    "cargo": 2620,
    "cityDst": 2748,
    "citySrc": 3004,
    "jobIncome": 4000,
    "fineAmount": 4216,
    "tollgatePayAmount": 4224,
    "ferryPayAmount": 4232,
    "onJob": 4300,
    "jobFinished": 4301,
    "jobCancelled": 4302,
    "jobDelivered": 4303,
    "fined": 4304,
    "tollgate": 4305,
    "ferry": 4306,
    "train": 4307,
    "refuel": 4308,
}

# 挂车区相对基址的偏移（CONTRACT §2.2）
TRAILER_FIELD_OFFSETS: Dict[str, int] = {
    "cargoDamage": 152,
    "wearChassis": 156,
    "wearWheels": 160,
    "wearBody": 164,
}

# struct 格式串（全部显式小端 "<"）
_FMT_U8 = "<B"
_FMT_I32 = "<i"
_FMT_U32 = "<I"
_FMT_U64 = "<Q"
_FMT_I64 = "<q"
_FMT_F32 = "<f"

_U8 = struct.Struct(_FMT_U8).unpack_from
_U32 = struct.Struct(_FMT_U32).unpack_from
_LEFT = struct.Struct(_FMT_I32).unpack_from
_U64 = struct.Struct(_FMT_U64).unpack_from
_I64 = struct.Struct(_FMT_I64).unpack_from
_F32 = struct.Struct(_FMT_F32).unpack_from

_OFF = FIELD_OFFSETS


def _pad(buf: bytes, size: int = MAP_SIZE) -> bytes:
    """短 buffer 补 0（越界读返回 0，而不是抛 struct.error）。"""
    if len(buf) >= size:
        return buf
    return bytes(buf) + b"\x00" * (size - len(buf))


# --------------------------------------------------------------------------
# 解析原语
# --------------------------------------------------------------------------


def _u8(buf: bytes, offset: int) -> int:
    return _U8(buf, offset)[0]


def _bool(buf: bytes, offset: int) -> bool:
    return _U8(buf, offset)[0] != 0


def _i32(buf: bytes, offset: int) -> int:
    return _LEFT(buf, offset)[0]


def _u32(buf: bytes, offset: int) -> int:
    return _U32(buf, offset)[0]


def _u64(buf: bytes, offset: int) -> int:
    return _U64(buf, offset)[0]


def _i64(buf: bytes, offset: int) -> int:
    return _I64(buf, offset)[0]


def _f32(buf: bytes, offset: int) -> float:
    return _F32(buf, offset)[0]


def _string(buf: bytes, offset: int, size: int = STRING_SIZE) -> str:
    """char[size]，截到第一个 NUL，errors="replace" 解码。"""
    raw = bytes(buf[offset:offset + size])
    nul = raw.find(b"\x00")
    if nul >= 0:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace")


def _wheels_on_ground(buf: bytes, offset: int = 1590, count: int = 16) -> int:
    """bool[16] 里 True 的个数。"""
    raw = bytes(buf[offset:offset + count])
    return sum(1 for byte in raw if byte)


# 解析闭包表：字段名 -> 从 buffer 取值的函数。
_PARSERS: Dict[str, Callable[[bytes], object]] = {
    "sdkActive": lambda b: _bool(b, _OFF["sdkActive"]),
    "paused": lambda b: _bool(b, _OFF["paused"]),
    "time": lambda b: _u64(b, _OFF["time"]),
    "telemetry_plugin_revision": lambda b: _u32(b, _OFF["telemetry_plugin_revision"]),
    "version_major": lambda b: _u32(b, _OFF["version_major"]),
    "version_minor": lambda b: _u32(b, _OFF["version_minor"]),
    "game": lambda b: _u32(b, _OFF["game"]),
    "time_abs": lambda b: _u32(b, _OFF["time_abs"]),
    "gears": lambda b: _u32(b, _OFF["gears"]),
    "gears_reverse": lambda b: _u32(b, _OFF["gears_reverse"]),
    "gear": lambda b: _i32(b, _OFF["gear"]),
    "gearDashboard": lambda b: _i32(b, _OFF["gearDashboard"]),
    "scale": lambda b: _f32(b, _OFF["scale"]),
    "fuelCapacity": lambda b: _f32(b, _OFF["fuelCapacity"]),
    "engineRpmMax": lambda b: _f32(b, _OFF["engineRpmMax"]),
    "cargoMass": lambda b: _f32(b, _OFF["cargoMass"]),
    "speed": lambda b: _f32(b, _OFF["speed"]),
    "engineRpm": lambda b: _f32(b, _OFF["engineRpm"]),
    "userSteer": lambda b: _f32(b, _OFF["userSteer"]),
    "userThrottle": lambda b: _f32(b, _OFF["userThrottle"]),
    "userBrake": lambda b: _f32(b, _OFF["userBrake"]),
    "userClutch": lambda b: _f32(b, _OFF["userClutch"]),
    "cruiseControlSpeed": lambda b: _f32(b, _OFF["cruiseControlSpeed"]),
    "airPressure": lambda b: _f32(b, _OFF["airPressure"]),
    "brakeTemperature": lambda b: _f32(b, _OFF["brakeTemperature"]),
    "fuel": lambda b: _f32(b, _OFF["fuel"]),
    "fuelAvgConsumption": lambda b: _f32(b, _OFF["fuelAvgConsumption"]),
    "wearEngine": lambda b: _f32(b, _OFF["wearEngine"]),
    "wearTransmission": lambda b: _f32(b, _OFF["wearTransmission"]),
    "wearCabin": lambda b: _f32(b, _OFF["wearCabin"]),
    "wearChassis": lambda b: _f32(b, _OFF["wearChassis"]),
    "wearWheels": lambda b: _f32(b, _OFF["wearWheels"]),
    "truckOdometer": lambda b: _f32(b, _OFF["truckOdometer"]),
    "routeDistance": lambda b: _f32(b, _OFF["routeDistance"]),
    "speedLimit": lambda b: _f32(b, _OFF["speedLimit"]),
    "jobDeliveredDistanceKm": lambda b: _f32(b, _OFF["jobDeliveredDistanceKm"]),
    "job.cargoDamage": lambda b: _f32(b, _OFF["job.cargoDamage"]),
    "parkBrake": lambda b: _bool(b, _OFF["parkBrake"]),
    "fuelWarning": lambda b: _bool(b, _OFF["fuelWarning"]),
    "engineEnabled": lambda b: _bool(b, _OFF["engineEnabled"]),
    "blinkerLeftOn": lambda b: _bool(b, _OFF["blinkerLeftOn"]),
    "blinkerRightOn": lambda b: _bool(b, _OFF["blinkerRightOn"]),
    "lightsBeamHigh": lambda b: _bool(b, _OFF["lightsBeamHigh"]),
    "lightsBeacon": lambda b: _bool(b, _OFF["lightsBeacon"]),
    "lightsBrake": lambda b: _bool(b, _OFF["lightsBrake"]),
    "lightsHazard": lambda b: _bool(b, _OFF["lightsHazard"]),
    "cruiseControl": lambda b: _bool(b, _OFF["cruiseControl"]),
    "truck_wheelOnGround": lambda b: _wheels_on_ground(b, _OFF["truck_wheelOnGround"]),
    "lv_accelerationX": lambda b: _f32(b, _OFF["lv_accelerationX"]),
    "lv_accelerationY": lambda b: _f32(b, _OFF["lv_accelerationY"]),
    "lv_accelerationZ": lambda b: _f32(b, _OFF["lv_accelerationZ"]),
    "accelerationX": lambda b: _f32(b, _OFF["accelerationX"]),
    "accelerationY": lambda b: _f32(b, _OFF["accelerationY"]),
    "accelerationZ": lambda b: _f32(b, _OFF["accelerationZ"]),
    "truckBrandId": lambda b: _string(b, _OFF["truckBrandId"]),
    "truckBrand": lambda b: _string(b, _OFF["truckBrand"]),
    "truckId": lambda b: _string(b, _OFF["truckId"]),
    "truckName": lambda b: _string(b, _OFF["truckName"]),
    "cargo": lambda b: _string(b, _OFF["cargo"]),
    "cityDst": lambda b: _string(b, _OFF["cityDst"]),
    "citySrc": lambda b: _string(b, _OFF["citySrc"]),
    "jobIncome": lambda b: _u64(b, _OFF["jobIncome"]),
    "fineAmount": lambda b: _i64(b, _OFF["fineAmount"]),
    "tollgatePayAmount": lambda b: _i64(b, _OFF["tollgatePayAmount"]),
    "ferryPayAmount": lambda b: _i64(b, _OFF["ferryPayAmount"]),
    "onJob": lambda b: _bool(b, _OFF["onJob"]),
    "jobFinished": lambda b: _bool(b, _OFF["jobFinished"]),
    "jobCancelled": lambda b: _bool(b, _OFF["jobCancelled"]),
    "jobDelivered": lambda b: _bool(b, _OFF["jobDelivered"]),
    "fined": lambda b: _bool(b, _OFF["fined"]),
    "tollgate": lambda b: _bool(b, _OFF["tollgate"]),
    "ferry": lambda b: _bool(b, _OFF["ferry"]),
    "train": lambda b: _bool(b, _OFF["train"]),
    "refuel": lambda b: _bool(b, _OFF["refuel"]),
    # 挂车（CONTRACT §2.2）：基址 6000 + 1560*n
    "trailer.cargoDamage": lambda b: _f32(
        b, TRAILER_ZONE_BASE + TRAILER_FIELD_OFFSETS["cargoDamage"]
    ),
    "trailer.wearChassis": lambda b: _f32(
        b, TRAILER_ZONE_BASE + TRAILER_FIELD_OFFSETS["wearChassis"]
    ),
    "trailer.wearWheels": lambda b: _f32(
        b, TRAILER_ZONE_BASE + TRAILER_FIELD_OFFSETS["wearWheels"]
    ),
    "trailer.wearBody": lambda b: _f32(
        b, TRAILER_ZONE_BASE + TRAILER_FIELD_OFFSETS["wearBody"]
    ),
}


# --------------------------------------------------------------------------
# Snapshot（CONTRACT §4.1，字段名/顺序/类型一字不差）
# --------------------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class Snapshot:
    ok: bool  # 共享内存可读且 sdkActive
    paused: bool
    game: int  # 1=ETS2 2=ATS
    game_version: Tuple[int, int]
    telemetry_revision: int
    stamp: int  # 共享内存 time 字段，用于判断数据是否刷新
    speed_ms: float  # 948
    speed_kmh: float  # speed_ms * 3.6
    speed_limit_kmh: float  # 1068 * 3.6
    engine_rpm: float  # 952
    engine_rpm_max: float  # 740
    gear: int  # 504
    throttle: float  # 960
    brake: float  # 964
    steer: float  # 956
    cruise_control: bool  # 1589
    accel_long: float  # 1892 (m/s^2)
    accel_lat: float  # 1896
    accel_vert: float  # 1900
    air_pressure: float  # 992
    brake_temperature: float  # 996
    fuel: float  # 1000
    fuel_capacity: float  # 704
    fuel_warning: bool  # 1570
    wear_engine: float  # 1036
    wear_transmission: float  # 1040
    wear_cabin: float  # 1044
    wear_chassis: float  # 1048
    wear_wheels: float  # 1052
    cargo_damage: float  # 1468 job.cargo.damage
    trailer_cargo_damage: float  # 6000+152
    trailer_wear: float  # 6000+156..164 最大值
    odometer_km: float  # 1056
    on_job: bool  # 4300
    job_delivered: bool  # 4303
    job_cancelled: bool  # 4302
    job_finished: bool  # 4301
    fined: bool  # 4304
    tollgate: bool  # 4305
    ferry: bool  # 4306
    train: bool  # 4307
    refuel: bool  # 4308
    park_brake: bool  # 1566
    engine_on: bool  # 1576
    beam_high: bool  # 1584
    beacon: bool  # 1585
    brake_light: bool  # 1586
    hazard: bool  # 1588
    blinker_left: bool  # 1580
    blinker_right: bool  # 1581
    wheels_on_ground: int  # 1590 里 True 的个数
    truck_brand: str  # 2364
    truck_name: str  # 2492
    cargo_name: str  # 2620
    city_src: str  # 3004
    city_dst: str  # 2748
    fine_amount: int  # 4216
    job_income: int  # 4000

    @property
    def game_name(self) -> str:
        """1 -> "ETS2"，2 -> "ATS"，其余 "Unknown"。"""
        if self.game == GAME_ETS2:
            return "ETS2"
        if self.game == GAME_ATS:
            return "ATS"
        return "Unknown"


def empty_snapshot() -> Snapshot:
    """字段全 0 / False / "" 的完整 Snapshot（read() 的错误兜底）。"""
    return Snapshot(
        ok=False,
        paused=False,
        game=0,
        game_version=(0, 0),
        telemetry_revision=0,
        stamp=0,
        speed_ms=0.0,
        speed_kmh=0.0,
        speed_limit_kmh=0.0,
        engine_rpm=0.0,
        engine_rpm_max=0.0,
        gear=0,
        throttle=0.0,
        brake=0.0,
        steer=0.0,
        cruise_control=False,
        accel_long=0.0,
        accel_lat=0.0,
        accel_vert=0.0,
        air_pressure=0.0,
        brake_temperature=0.0,
        fuel=0.0,
        fuel_capacity=0.0,
        fuel_warning=False,
        wear_engine=0.0,
        wear_transmission=0.0,
        wear_cabin=0.0,
        wear_chassis=0.0,
        wear_wheels=0.0,
        cargo_damage=0.0,
        trailer_cargo_damage=0.0,
        trailer_wear=0.0,
        odometer_km=0.0,
        on_job=False,
        job_delivered=False,
        job_cancelled=False,
        job_finished=False,
        fined=False,
        tollgate=False,
        ferry=False,
        train=False,
        refuel=False,
        park_brake=False,
        engine_on=False,
        beam_high=False,
        beacon=False,
        brake_light=False,
        hazard=False,
        blinker_left=False,
        blinker_right=False,
        wheels_on_ground=0,
        truck_brand="",
        truck_name="",
        cargo_name="",
        city_src="",
        city_dst="",
        fine_amount=0,
        job_income=0,
    )


# --------------------------------------------------------------------------
# buffer -> Snapshot
# --------------------------------------------------------------------------


def parse_buffer(buf: bytes) -> Snapshot:
    """把一块共享内存字节解析成 Snapshot。

    低位语义：``ok`` = 共享内存可读（走到这里就已可读）且 ``sdkActive``。
    短 buffer 会被补 0 而不是抛异常。
    """
    if not isinstance(buf, (bytes, bytearray, memoryview)):
        raise TypeError("buf must be bytes-like")
    buf = _pad(bytes(buf))

    f = _PARSERS
    speed_ms = f["speed"](buf)
    speed_limit_ms = f["speedLimit"](buf)
    trailer_wear = max(
        f["trailer.wearChassis"](buf),
        f["trailer.wearWheels"](buf),
        f["trailer.wearBody"](buf),
    )
    return Snapshot(
        ok=f["sdkActive"](buf),
        paused=f["paused"](buf),
        game=f["game"](buf),
        game_version=(f["version_major"](buf), f["version_minor"](buf)),
        telemetry_revision=f["telemetry_plugin_revision"](buf),
        stamp=f["time"](buf),
        speed_ms=speed_ms,
        speed_kmh=speed_ms * MS_TO_KMH,
        speed_limit_kmh=speed_limit_ms * MS_TO_KMH,
        engine_rpm=f["engineRpm"](buf),
        engine_rpm_max=f["engineRpmMax"](buf),
        gear=f["gear"](buf),
        throttle=f["userThrottle"](buf),
        brake=f["userBrake"](buf),
        steer=f["userSteer"](buf),
        cruise_control=f["cruiseControl"](buf),
        accel_long=f["accelerationX"](buf),
        accel_lat=f["accelerationY"](buf),
        accel_vert=f["accelerationZ"](buf),
        air_pressure=f["airPressure"](buf),
        brake_temperature=f["brakeTemperature"](buf),
        fuel=f["fuel"](buf),
        fuel_capacity=f["fuelCapacity"](buf),
        fuel_warning=f["fuelWarning"](buf),
        wear_engine=f["wearEngine"](buf),
        wear_transmission=f["wearTransmission"](buf),
        wear_cabin=f["wearCabin"](buf),
        wear_chassis=f["wearChassis"](buf),
        wear_wheels=f["wearWheels"](buf),
        cargo_damage=f["job.cargoDamage"](buf),
        trailer_cargo_damage=f["trailer.cargoDamage"](buf),
        trailer_wear=trailer_wear,
        odometer_km=f["truckOdometer"](buf),
        on_job=f["onJob"](buf),
        job_delivered=f["jobDelivered"](buf),
        job_cancelled=f["jobCancelled"](buf),
        job_finished=f["jobFinished"](buf),
        fined=f["fined"](buf),
        tollgate=f["tollgate"](buf),
        ferry=f["ferry"](buf),
        train=f["train"](buf),
        refuel=f["refuel"](buf),
        park_brake=f["parkBrake"](buf),
        engine_on=f["engineEnabled"](buf),
        beam_high=f["lightsBeamHigh"](buf),
        beacon=f["lightsBeacon"](buf),
        brake_light=f["lightsBrake"](buf),
        hazard=f["lightsHazard"](buf),
        blinker_left=f["blinkerLeftOn"](buf),
        blinker_right=f["blinkerRightOn"](buf),
        wheels_on_ground=f["truck_wheelOnGround"](buf),
        truck_brand=f["truckBrand"](buf),
        truck_name=f["truckName"](buf),
        cargo_name=f["cargo"](buf),
        city_src=f["citySrc"](buf),
        city_dst=f["cityDst"](buf),
        fine_amount=f["fineAmount"](buf),
        job_income=f["jobIncome"](buf),
    )


# --------------------------------------------------------------------------
# kernel32 绑定（延迟到真正需要时才碰，导入本模块不依赖 Windows）
# --------------------------------------------------------------------------


class _Kernel32(object):
    """kernel32 里读共享内存需要的 5 个函数。"""

    __slots__ = ("_dll", "open_file_mapping", "map_view_of_file",
                 "unmap_view_of_file", "close_handle", "_loaded")

    def __init__(self) -> None:
        self._dll = None
        self._loaded = False
        self.open_file_mapping = None
        self.map_view_of_file = None
        self.unmap_view_of_file = None
        self.close_handle = None

    def load(self) -> bool:
        """成功返回 True；非 Windows 或 kernel32 不可用时返回 False。"""
        if self._loaded:
            return self._dll is not None
        self._loaded = True
        if not _IS_WINDOWS:
            return False
        try:
            dll = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        except Exception:
            return False

        try:
            open_file_mapping = dll.OpenFileMappingW
            open_file_mapping.argtypes = [
                ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p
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
        except Exception:
            return False

        self._dll = dll
        self.open_file_mapping = open_file_mapping
        self.map_view_of_file = map_view_of_file
        self.unmap_view_of_file = unmap_view_of_file
        self.close_handle = close_handle
        return True

    @property
    def available(self) -> bool:
        return self.load()


_KERNEL32 = _Kernel32()


# --------------------------------------------------------------------------
# TelemetryReader
# --------------------------------------------------------------------------


class TelemetryReader(object):
    """ETS2 / ATS 共享内存读取器。

    ``source=None``（默认）走真实 kernel32 映射；
    ``source=callable`` 时每次 read() 调它拿 ``bytes`` 再解析 —— 用于离线单测。

    read() 永不抛异常：任何错误都返回 ``ok=False`` 的完整 Snapshot。
    """

    __slots__ = ("map_name", "size", "source", "_handle", "_ptr", "_last_error",
                 "_last_stamp")

    def __init__(
        self,
        map_name: Optional[str] = None,
        size: int = MAP_SIZE,
        source: Optional[Callable[[], bytes]] = None,
    ) -> None:
        # 用 None 哨兵、运行时取模块常量，而不是把 DEFAULT_MAP_NAME 绑进
        # 默认参数 —— 后者在函数定义时就固定了，测试想改默认映射名改不动。
        self.map_name = map_name if map_name is not None else DEFAULT_MAP_NAME
        self.size = int(size) if size and int(size) > 0 else MAP_SIZE
        self.source = source
        self._handle = None
        self._ptr = None
        self._last_error = ""
        #: 上一次读到的 ``time`` 时间戳，用于判断 DLL 是否真的在写
        self._last_stamp: Optional[int] = None

    # -- 生命周期 ---------------------------------------------------------

    def open(self) -> bool:
        """打开/重开映射，幂等。已打开时直接返回 True。"""
        if self.source is not None:
            return True
        if self._handle is not None and self._ptr is not None:
            return True
        self._release()
        if not _KERNEL32.load():
            self._last_error = "kernel32 unavailable"
            return False
        try:
            handle = _KERNEL32.open_file_mapping(
                FILE_MAP_READ, 0, self.map_name
            )
            if not handle:
                self._last_error = "OpenFileMappingW failed"
                return False
            ptr = _KERNEL32.map_view_of_file(handle, FILE_MAP_READ, 0, 0, 0)
            if not ptr:
                _KERNEL32.close_handle(handle)
                self._last_error = "MapViewOfFile failed"
                return False
        except Exception as exc:  # pragma: no cover - 极端环境
            self._last_error = "open error: %r" % (exc,)
            return False
        self._handle = handle
        self._ptr = ptr
        self._last_error = ""
        return True

    def close(self) -> None:
        """解除映射并关句柄；可重复调用。"""
        self._release()

    def _release(self) -> None:
        ptr, handle = self._ptr, self._handle
        self._ptr = None
        self._handle = None
        if ptr and _KERNEL32.unmap_view_of_file is not None:
            try:
                _KERNEL32.unmap_view_of_file(ptr)
            except Exception:
                pass
        if handle and _KERNEL32.close_handle is not None:
            try:
                _KERNEL32.close_handle(handle)
            except Exception:
                pass

    def __enter__(self) -> "TelemetryReader":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        """兜底：对象被回收时释放 Win32 句柄，避免映射一直活着。"""
        try:
            self._release()
        except Exception:
            pass

    # -- 属性 -------------------------------------------------------------

    @property
    def available(self) -> bool:
        """能否读到共享内存（source 模式下恒为 True）。"""
        if self.source is not None:
            return True
        return self._ptr is not None and self._handle is not None

    @property
    def last_error(self) -> str:
        """最近一次失败的简短描述，空串表示没记录到错误。"""
        return self._last_error

    @property
    def source_mode(self) -> str:
        return "source" if self.source is not None else "kernel32"

    # -- 读取 -------------------------------------------------------------

    def _read_raw(self) -> bytes:
        """取一块原始共享内存字节；失败抛异常（由 read() 兜）。"""
        if self.source is not None:
            data = self.source()
            if isinstance(data, memoryview):
                return bytes(data)
            if isinstance(data, bytearray):
                return bytes(data)
            if not isinstance(data, bytes):
                raise TypeError(
                    "source() must return bytes, got %r" % (type(data).__name__,)
                )
            return data

        if not self.available and not self.open():
            raise OSError("shared memory not open: %s" % (self._last_error or self.map_name,))
        return ctypes.string_at(self._ptr, self.size)

    def read(self) -> Snapshot:
        """读一次快照。永不抛异常。

        ``ok`` 的判定比单纯的 ``sdkActive`` 更宽容，原因：

        某些 ``scs-telemetry.dll`` 构建（实测 v1.12.1 的 Windows release）
        在游戏内正常刷数据时，``sdkActive`` / ``telemetry_plugin_revision``
        / ``game`` 这几个头字段会一直是 0 —— 但 ``time`` 时间戳每秒递增、
        ``speed`` / ``gear`` / ``rpm`` 都给出合理值。只认 ``sdkActive``
        会让整个插件永远"连不上"。

        所以这里用「**数据在动**」作为等价判据：``time`` 时间戳相比上一次
        读取有变化，就说明 DLL 确实在写，可以放心用。``sdkActive`` 仍然
        被视为最强的肯定信号（它为 1 就直接认）。
        """
        try:
            buf = self._read_raw()
        except Exception as exc:
            if not self._last_error:
                self._last_error = "read failed: %r" % (exc,)
            return empty_snapshot()
        try:
            snap = parse_buffer(buf)
        except Exception as exc:  # pragma: no cover - 防御性
            self._last_error = "parse failed: %r" % (exc,)
            return empty_snapshot()

        return self._promote_if_fresh(snap)

    def _promote_if_fresh(self, snap: Snapshot) -> Snapshot:
        """``sdkActive`` 为 0 但时间戳在前进时，把快照提升为 ok。

        只在**确认时间戳有推进**时才提升，避免把一块静止的僵尸映射
        （游戏崩溃后残留）当成有效数据。
        """
        if snap.ok:
            self._last_stamp = snap.stamp
            return snap

        prev = self._last_stamp
        self._last_stamp = snap.stamp

        # 第一次读没有基准，无法判断是否在动；先记下不提升
        if prev is None:
            return snap
        if snap.stamp == prev or snap.stamp == 0:
            return snap

        # 时间戳在推进 -> DLL 在写，数据可用
        snap.ok = True
        return snap

    # -- 便利 -------------------------------------------------------------

    def read_raw(self) -> Optional[bytes]:
        """原始字节（调试用）；失败返回 None。"""
        try:
            return self._read_raw()
        except Exception:
            return None

    def release(self) -> None:
        """关闭真实映射（模拟器关闭自身映射前调用，避免句柄占着对象）。"""
        self.close()


if __name__ == "__main__":  # pragma: no cover - 手工冒烟
    import time as _time

    with TelemetryReader() as _reader:
        for _ in range(5):
            _snap = _reader.read()
            print(
                "ok=%s paused=%s game=%s v=%s rev=%s stamp=%s "
                "speed=%.1fkm/h gear=%s rpm=%.0f"
                % (
                    _snap.ok, _snap.paused, _snap.game_name, _snap.game_version,
                    _snap.telemetry_revision, _snap.stamp,
                    _snap.speed_kmh, _snap.gear, _snap.engine_rpm,
                )
            )
            _time.sleep(0.5)
