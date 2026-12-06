"""``plugin/telemetry.py`` 的单测。

覆盖：
- 模拟器写入**真实** ``Local\\SCSTelemetry`` 命名映射 -> reader 读出正确值
- 注入 source（构造好的 bytes）测同一套解析，不依赖真实映射
- 映射不存在 -> ``read()`` 返回 ``ok=False`` 且不抛异常
- ``paused`` / ``sdkActive=0`` 时 ``ok`` 的语义
- CONTRACT §2.1 表里每个字段至少断言一次（用不同数值，偏移写错即失败）
"""

from __future__ import annotations

import dataclasses
import os
import struct
import sys

import pytest

# --- 让 pytest 以任意方式调用都能 import 到项目包（没有 conftest.py） -------
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from plugin import telemetry as telem  # noqa: E402
from plugin.telemetry import (  # noqa: E402
    FIELD_OFFSETS,
    MAP_SIZE,
    TRAILER_FIELD_OFFSETS,
    Snapshot,
    TelemetryReader,
    empty_snapshot,
    parse_buffer,
)

try:  # 默认路径
    from tests import sim_telemetry as sim_mod  # noqa: E402
    from tests.sim_telemetry import SimTelemetry, build_buffer  # noqa: E402
except ImportError:  # pytest 把 tests/ 塞进 sys.path 时
    import sim_telemetry as sim_mod  # type: ignore[no-redef]  # noqa: E402
    from sim_telemetry import SimTelemetry, build_buffer  # type: ignore[no-redef]  # noqa: E402


REAL_MAP = "Local\\SCSTelemetry"


# ==========================================================================
# CONTRACT §2.1 —— 独立转录的偏移表（不 import plugin 里的表）
# --------------------------------------------------------------------------
# 键 -> (偏移, 类型)；类型是 u8/u32/i32/u64/i64/f32/str
# 手抄自 docs/CONTRACT.md §2.1，用于和实现里的表做集合/取值双向校验。
# ==========================================================================
CONTRACT_2_1 = {
    "sdkActive": (0, "u8"),
    "paused": (4, "u8"),
    "time": (8, "u64"),
    "telemetry_plugin_revision": (40, "u32"),
    "version_major": (44, "u32"),
    "version_minor": (48, "u32"),
    "game": (52, "u32"),
    "time_abs": (64, "u32"),
    "gears": (68, "u32"),
    "gears_reverse": (72, "u32"),
    "gear": (504, "i32"),
    "gearDashboard": (508, "i32"),
    "scale": (700, "f32"),
    "fuelCapacity": (704, "f32"),
    "engineRpmMax": (740, "f32"),
    "cargoMass": (748, "f32"),
    "speed": (948, "f32"),
    "engineRpm": (952, "f32"),
    "userSteer": (956, "f32"),
    "userThrottle": (960, "f32"),
    "userBrake": (964, "f32"),
    "userClutch": (968, "f32"),
    "cruiseControlSpeed": (988, "f32"),
    "airPressure": (992, "f32"),
    "brakeTemperature": (996, "f32"),
    "fuel": (1000, "f32"),
    "fuelAvgConsumption": (1004, "f32"),
    "wearEngine": (1036, "f32"),
    "wearTransmission": (1040, "f32"),
    "wearCabin": (1044, "f32"),
    "wearChassis": (1048, "f32"),
    "wearWheels": (1052, "f32"),
    "truckOdometer": (1056, "f32"),
    "routeDistance": (1060, "f32"),
    "speedLimit": (1068, "f32"),
    "jobDeliveredDistanceKm": (1460, "f32"),
    "job.cargoDamage": (1468, "f32"),
    "parkBrake": (1566, "u8"),
    "fuelWarning": (1570, "u8"),
    "engineEnabled": (1576, "u8"),
    "blinkerLeftOn": (1580, "u8"),
    "blinkerRightOn": (1581, "u8"),
    "lightsBeamHigh": (1584, "u8"),
    "lightsBeacon": (1585, "u8"),
    "lightsBrake": (1586, "u8"),
    "lightsHazard": (1588, "u8"),
    "cruiseControl": (1589, "u8"),
    "truck_wheelOnGround": (1590, "u8x16"),
    "lv_accelerationX": (1868, "f32"),
    "lv_accelerationY": (1872, "f32"),
    "lv_accelerationZ": (1876, "f32"),
    "accelerationX": (1892, "f32"),
    "accelerationY": (1896, "f32"),
    "accelerationZ": (1900, "f32"),
    "truckBrandId": (2300, "str"),
    "truckBrand": (2364, "str"),
    "truckId": (2428, "str"),
    "truckName": (2492, "str"),
    "cargo": (2620, "str"),
    "cityDst": (2748, "str"),
    "citySrc": (3004, "str"),
    "jobIncome": (4000, "u64"),
    "fineAmount": (4216, "i64"),
    "tollgatePayAmount": (4224, "i64"),
    "ferryPayAmount": (4232, "i64"),
    "onJob": (4300, "u8"),
    "jobFinished": (4301, "u8"),
    "jobCancelled": (4302, "u8"),
    "jobDelivered": (4303, "u8"),
    "fined": (4304, "u8"),
    "tollgate": (4305, "u8"),
    "ferry": (4306, "u8"),
    "train": (4307, "u8"),
    "refuel": (4308, "u8"),
}

# CONTRACT §2.2 挂车区
CONTRACT_2_2 = {
    "cargoDamage": 152,
    "wearChassis": 156,
    "wearWheels": 160,
    "wearBody": 164,
}

# CONTRACT §4.1 Snapshot 字段顺序（逐字转录）
CONTRACT_4_1_FIELDS = [
    "ok", "paused", "game", "game_version", "telemetry_revision", "stamp",
    "speed_ms", "speed_kmh", "speed_limit_kmh", "engine_rpm", "engine_rpm_max",
    "gear", "throttle", "brake", "steer", "cruise_control",
    "accel_long", "accel_lat", "accel_vert",
    "air_pressure", "brake_temperature", "fuel", "fuel_capacity", "fuel_warning",
    "wear_engine", "wear_transmission", "wear_cabin", "wear_chassis", "wear_wheels",
    "cargo_damage", "trailer_cargo_damage", "trailer_wear", "odometer_km",
    "on_job", "job_delivered", "job_cancelled", "job_finished",
    "fined", "tollgate", "ferry", "train", "refuel",
    "park_brake", "engine_on", "beam_high", "beacon", "brake_light", "hazard",
    "blinker_left", "blinker_right", "wheels_on_ground",
    "truck_brand", "truck_name", "cargo_name", "city_src", "city_dst",
    "fine_amount", "job_income",
]

# 全是标识符的“魔数”值：互不相同，且都能被 float32 精确表示。
FULL_VALUES = {
    # zone 1
    "sdkActive": 1,
    "paused": 0,
    "time": 1_760_000_000_123,
    # zone 2
    "telemetry_plugin_revision": 12,
    "version_major": 1,
    "version_minor": 62,
    "game": 1,
    "time_abs": 1234,          # 未暴露给 Snapshot
    "gears": 12,               # 未暴露
    "gears_reverse": 2,        # 未暴露
    # zone 3
    "gear": -3,                # 负值验证 i32 符号
    "gearDashboard": 3,
    # zone 4
    "scale": 1.25,
    "fuelCapacity": 800.0,
    "engineRpmMax": 2500.0,
    "cargoMass": 18500.0,
    "speed": 25.0,             # 90.0 km/h
    "engineRpm": 1500.0,
    "userSteer": -0.5,
    "userThrottle": 0.75,
    "userBrake": 0.25,
    "userClutch": 0.125,
    "cruiseControlSpeed": 27.0,
    "airPressure": 8.5,
    "brakeTemperature": 45.25,
    "fuel": 640.5,
    "fuelAvgConsumption": 0.3125,
    "wearEngine": 0.11,
    "wearTransmission": 0.12,
    "wearCabin": 0.13,
    "wearChassis": 0.14,
    "wearWheels": 0.15,
    "truckOdometer": 123456.5,
    "routeDistance": 98765.0,
    "speedLimit": 22.5,        # 81.0 km/h
    "jobDeliveredDistanceKm": 456.75,
    "job.cargoDamage": 0.25,
    # zone 5
    "parkBrake": 1,
    "fuelWarning": 0,
    "engineEnabled": 1,
    "blinkerLeftOn": 1,
    "blinkerRightOn": 0,
    "lightsBeamHigh": 1,
    "lightsBeacon": 0,
    "lightsBrake": 1,
    "lightsHazard": 0,
    "cruiseControl": 1,
    "truck_wheelOnGround": [True, True, True] + [False] * 13,
    # zone 6
    "lv_accelerationX": 1.0,
    "lv_accelerationY": 2.0,
    "lv_accelerationZ": 3.0,
    "accelerationX": -1.5,
    "accelerationY": -2.5,
    "accelerationZ": 9.75,
    # zone 9
    "truckBrandId": "scania",
    "truckBrand": "Scania",
    "truckId": "vehicle.scania.r",
    "truckName": "R 2009",
    "cargo": "Cement",
    "cityDst": "Berlin",
    "citySrc": "Praha",
    # zone 10 / 11
    "jobIncome": 15234,
    "fineAmount": -300,        # 负值验证 i64 符号
    "tollgatePayAmount": 45,
    "ferryPayAmount": 67,
    # zone 12
    "onJob": 1,
    "jobFinished": 0,
    "jobCancelled": 0,
    "jobDelivered": 1,
    "fined": 1,
    "tollgate": 0,
    "ferry": 0,
    "train": 0,
    "refuel": 1,
    # zone 14（挂车 0）
    "trailer[0].cargoDamage": 0.375,
    "trailer[0].wearChassis": 0.1,
    "trailer[0].wearWheels": 0.2,
    "trailer[0].wearBody": 0.3,
}


# ==========================================================================
# 1. 静态结构：表与数据类必须和 CONTRACT 一字不差
# ==========================================================================


def test_field_offsets_cover_contract_2_1_exactly():
    """reader 的偏移表 == CONTRACT §2.1 的全部字段（不多不少）。"""
    assert set(FIELD_OFFSETS) == set(CONTRACT_2_1)
    mismatched = {
        name: (FIELD_OFFSETS[name], offset)
        for name, (offset, _kind) in CONTRACT_2_1.items()
        if FIELD_OFFSETS[name] != offset
    }
    assert mismatched == {}, "偏移与 CONTRACT 不一致: %r" % (mismatched,)


def test_simulator_offset_table_matches_contract():
    """模拟器自己那张表也必须与 CONTRACT 一致（防止两边一起写错）。"""
    # CONTRACT 用 job.cargoDamage，模拟器用裸名 cargoDamage
    alias = {"job.cargoDamage": "cargoDamage"}
    for name, (offset, kind) in CONTRACT_2_1.items():
        sim_name = alias.get(name, name)
        if kind == "str":
            assert sim_mod.STRING_FIELDS[sim_name] == offset, name
            continue
        if kind == "u8x16":
            assert sim_mod.BOOL_ARRAY_FIELDS[sim_name][0] == offset, name
            continue
        assert sim_mod.FIELD_SPECS[sim_name][0] == offset, name


def test_trailer_offsets_match_contract_2_2():
    assert TRAILER_FIELD_OFFSETS == CONTRACT_2_2
    assert sim_mod.TRAILER_FIELD_OFFSETS == CONTRACT_2_2
    assert telem.TRAILER_ZONE_BASE == 6000
    assert telem.TRAILER_ZONE_SIZE == 1560
    # 10 个挂车 × 1560 必须落在 32768 里
    assert 6000 + 1560 * 10 <= MAP_SIZE


def test_snapshot_field_order_matches_contract_4_1():
    names = [f.name for f in dataclasses.fields(Snapshot)]
    assert names == CONTRACT_4_1_FIELDS
    assert tuple(Snapshot.__slots__) == tuple(CONTRACT_4_1_FIELDS)


def test_snapshot_is_slots_dataclass():
    snap = empty_snapshot()
    assert isinstance(snap, Snapshot)
    assert not hasattr(snap, "__dict__"), "slots=True 不应有 __dict__"
    with pytest.raises(AttributeError):
        snap.not_a_field = 1  # type: ignore[attr-defined]


def test_empty_snapshot_is_all_zero_and_complete():
    snap = empty_snapshot()
    assert snap.ok is False
    assert snap.paused is False
    assert snap.game == 0
    assert snap.game_version == (0, 0)
    for field in dataclasses.fields(Snapshot):
        value = getattr(snap, field.name)
        if field.name in ("game_version",):
            continue
        if isinstance(value, bool):
            assert value is False, field.name
        elif isinstance(value, str):
            assert value == "", field.name
        else:
            assert value == 0, field.name


def test_zero_buffer_parses_to_empty_snapshot():
    assert parse_buffer(bytes(MAP_SIZE)) == empty_snapshot()


# ==========================================================================
# 2. 真实命名共享内存：模拟器写入 -> TelemetryReader 读出
# ==========================================================================


#: 测试专用的映射名。绝不与游戏的 ``Local\\SCSTelemetry`` 共用。
TEST_MAP = "Local\\SCSTelemetry__unit_test__"


@pytest.fixture()
def sim(monkeypatch):
    """测试专用映射 + 把 ``TelemetryReader()`` 的默认名指向它。

    为什么不用真实名字：玩家可能正在跑游戏，游戏会持续往
    ``Local\\SCSTelemetry`` 写数据，和测试写入互相覆盖 —— 实测会导致
    随机失败（读到 85 km/h 而不是测试写的 10 m/s）。

    这里同时 patch ``DEFAULT_MAP_NAME``，这样测试里写
    ``TelemetryReader()`` 也会落到测试映射上，不必改几十处调用。
    """
    monkeypatch.setattr(telem, "DEFAULT_MAP_NAME", TEST_MAP)
    with SimTelemetry(TEST_MAP) as s:
        s.zero()
        yield s


def test_real_mapping_roundtrip_all_fields(sim: SimTelemetry):
    """用真实映射写入全字段，逐项断言（偏移写错立刻暴露）。"""
    sim.write(FULL_VALUES)

    reader = TelemetryReader()  # 默认名 Local\\SCSTelemetry / 32768
    with reader:
        assert reader.available is True
        snap = reader.read()

    assert snap.ok is True
    assert snap.paused is False
    assert snap.game == 1
    assert snap.game_name == "ETS2"
    assert snap.game_version == (1, 62)
    assert snap.telemetry_revision == 12
    assert snap.stamp == 1_760_000_000_123

    # 速度换算
    assert snap.speed_ms == pytest.approx(25.0)
    assert snap.speed_kmh == pytest.approx(90.0)
    assert snap.speed_limit_kmh == pytest.approx(81.0)

    assert snap.engine_rpm == pytest.approx(1500.0)
    assert snap.engine_rpm_max == pytest.approx(2500.0)
    assert snap.gear == -3
    assert snap.throttle == pytest.approx(0.75)
    assert snap.brake == pytest.approx(0.25)
    assert snap.steer == pytest.approx(-0.5)
    assert snap.cruise_control is True

    # 加速度用 1892..1900 那组（不是 1868 的 lv_*）
    assert snap.accel_long == pytest.approx(-1.5)
    assert snap.accel_lat == pytest.approx(-2.5)
    assert snap.accel_vert == pytest.approx(9.75)

    assert snap.air_pressure == pytest.approx(8.5)
    assert snap.brake_temperature == pytest.approx(45.25)
    assert snap.fuel == pytest.approx(640.5)
    assert snap.fuel_capacity == pytest.approx(800.0)
    assert snap.fuel_warning is False

    assert snap.wear_engine == pytest.approx(0.11)
    assert snap.wear_transmission == pytest.approx(0.12)
    assert snap.wear_cabin == pytest.approx(0.13)
    assert snap.wear_chassis == pytest.approx(0.14)
    assert snap.wear_wheels == pytest.approx(0.15)

    assert snap.cargo_damage == pytest.approx(0.25)          # job.cargoDamage 1468
    assert snap.trailer_cargo_damage == pytest.approx(0.375)  # 6000+152
    assert snap.trailer_wear == pytest.approx(0.3)            # max(0.1, 0.2, 0.3)
    assert snap.odometer_km == pytest.approx(123456.5)

    assert snap.on_job is True
    assert snap.job_delivered is True
    assert snap.job_cancelled is False
    assert snap.job_finished is False
    assert snap.fined is True
    assert snap.tollgate is False
    assert snap.ferry is False
    assert snap.train is False
    assert snap.refuel is True

    assert snap.park_brake is True
    assert snap.engine_on is True
    assert snap.beam_high is True
    assert snap.beacon is False
    assert snap.brake_light is True
    assert snap.hazard is False
    assert snap.blinker_left is True
    assert snap.blinker_right is False
    assert snap.wheels_on_ground == 3

    assert snap.truck_brand == "Scania"
    assert snap.truck_name == "R 2009"
    assert snap.cargo_name == "Cement"
    assert snap.city_src == "Praha"
    assert snap.city_dst == "Berlin"

    assert snap.fine_amount == -300
    assert snap.job_income == 15234


def test_real_mapping_matches_injected_source(sim: SimTelemetry):
    """真实映射读出来的结果，必须和注入 source 的同一份字节完全相同。"""
    sim.write(FULL_VALUES)
    raw = sim.read_back()

    with TelemetryReader() as real_reader:
        from_map = real_reader.read()
    from_source = TelemetryReader(source=lambda: raw).read()

    assert from_map == from_source


def test_real_mapping_speed_conversion_is_ms_to_kmh(sim: SimTelemetry):
    """speed 字段是 m/s，Snapshot 要额外给 km/h。"""
    sim.write({"sdkActive": 1, "speed": 27.5, "speedLimit": 13.5})
    snap = TelemetryReader().read()
    assert snap.speed_ms == pytest.approx(27.5)
    assert snap.speed_kmh == pytest.approx(99.0)
    assert snap.speed_limit_kmh == pytest.approx(48.6)


def test_real_mapping_one_bool_at_a_time_is_isolated(sim: SimTelemetry):
    """逐个把 bool 置 1，确认其它 bool 仍为 False（最强的偏移错误检测）。"""
    pairs = {
        "parkBrake": "park_brake",
        "fuelWarning": "fuel_warning",
        "engineEnabled": "engine_on",
        "blinkerLeftOn": "blinker_left",
        "blinkerRightOn": "blinker_right",
        "lightsBeamHigh": "beam_high",
        "lightsBeacon": "beacon",
        "lightsBrake": "brake_light",
        "lightsHazard": "hazard",
        "cruiseControl": "cruise_control",
        "onJob": "on_job",
        "jobFinished": "job_finished",
        "jobCancelled": "job_cancelled",
        "jobDelivered": "job_delivered",
        "fined": "fined",
        "tollgate": "tollgate",
        "ferry": "ferry",
        "train": "train",
        "refuel": "refuel",
    }
    reader = TelemetryReader()
    with reader:
        for raw_name, attr in pairs.items():
            sim.zero()
            sim.write({"sdkActive": 1, raw_name: 1})
            snap = reader.read()
            assert getattr(snap, attr) is True, "%s (%s) 没读出来" % (attr, raw_name)
            for other_raw, other_attr in pairs.items():
                if other_attr == attr:
                    continue
                assert getattr(snap, other_attr) is False, (
                    "%s 写入污染了 %s（偏移可能重叠）" % (raw_name, other_raw)
                )
            assert snap.speed_ms == 0.0
        sim.zero()


def test_real_mapping_wheels_on_ground_counts_true_bits(sim: SimTelemetry):
    reader = TelemetryReader()
    with reader:
        for count in (0, 1, 6, 16):
            sim.zero()
            sim.write({
                "sdkActive": 1,
                "truck_wheelOnGround": [True] * count + [False] * (16 - count),
            })
            assert reader.read().wheels_on_ground == count

        # 混着来：第 2、5、16 个轮子着地
        flags = [False] * 16
        flags[1] = flags[4] = flags[15] = True
        sim.zero()
        sim.write({"sdkActive": 1, "truck_wheelOnGround": flags})
        assert reader.read().wheels_on_ground == 3
        sim.zero()


def test_real_mapping_trailer_zone_is_per_trailer(sim: SimTelemetry):
    """挂车 0..2 各自独立；Snapshot 只取挂车 0。"""
    sim.write({
        "sdkActive": 1,
        "trailer[0].cargoDamage": 0.125,
        "trailer[0].wearChassis": 0.05,
        "trailer[0].wearWheels": 0.06,
        "trailer[0].wearBody": 0.07,
        "trailer[1].cargoDamage": 0.5,
        "trailer[1].wearChassis": 0.9,
        "trailer[1].wearWheels": 0.9,
        "trailer[1].wearBody": 0.9,
        "trailer[2].cargoDamage": 0.75,
    })
    snap = TelemetryReader().read()
    assert snap.trailer_cargo_damage == pytest.approx(0.125)
    assert snap.trailer_wear == pytest.approx(0.07)


def test_real_mapping_trailer_wear_is_max_of_three():
    for values, expected in (
        ({"wearChassis": 0.4, "wearWheels": 0.2, "wearBody": 0.1}, 0.4),
        ({"wearChassis": 0.1, "wearWheels": 0.5, "wearBody": 0.2}, 0.5),
        ({"wearChassis": 0.1, "wearWheels": 0.2, "wearBody": 0.6}, 0.6),
    ):
        buf = build_buffer({
            "sdkActive": 1,
            "trailer[0].wearChassis": values["wearChassis"],
            "trailer[0].wearWheels": values["wearWheels"],
            "trailer[0].wearBody": values["wearBody"],
        })
        assert parse_buffer(buf).trailer_wear == pytest.approx(expected)


def test_real_mapping_string_truncation_at_64_bytes(sim: SimTelemetry):
    """char[64]：超过 63 个可见字符必须被截断，且不能溢到下一个字段。"""
    long_name = "T" * 200
    sim.write({
        "sdkActive": 1,
        "truckName": long_name,
        "cargo": "Salt",       # 紧跟其后 128 字节的字段，验证没被踩
        "cityDst": "Wien",     # 再下一个 128 字节
    })
    snap = TelemetryReader().read()
    assert snap.truck_name == "T" * 64
    assert snap.cargo_name == "Salt"
    assert snap.city_dst == "Wien"


def test_real_mapping_string_stops_at_first_nul(sim: SimTelemetry):
    """字符串截到第一个 \\0，后面的垃圾字节不算。"""
    sim.zero()
    sim.write({"sdkActive": 1})
    # 直接往 2492 (truckName) 写 "AB\0CD" + 0xFF 垃圾
    sim.write_bytes(2492, b"AB\x00CD" + b"\xff" * 58)
    reader = TelemetryReader()
    with reader:
        assert reader.read().truck_name == "AB"


def test_real_mapping_invalid_utf8_is_replaced(sim: SimTelemetry):
    sim.zero()
    sim.write({"sdkActive": 1})
    sim.write_bytes(2620, b"\xff\xfe\x41\x00" + b"\x00" * 60)  # cargo
    snap = TelemetryReader().read()
    assert snap.cargo_name == "\ufffd\ufffdA"


def test_real_mapping_reader_survives_repeated_open(sim: SimTelemetry):
    """open() 幂等；close() 可重复。"""
    sim.write({"sdkActive": 1, "speed": 10.0})
    reader = TelemetryReader()
    assert reader.open() is True
    assert reader.open() is True
    assert reader.available is True
    assert reader.read().speed_kmh == pytest.approx(36.0)
    reader.close()
    assert reader.available is False
    reader.close()  # 再次 close 不抛
    assert reader.read().speed_kmh == pytest.approx(36.0)  # 自动重开
    reader.close()


def test_reader_as_context_manager(sim: SimTelemetry):
    sim.write({"sdkActive": 1, "gear": 7})
    with TelemetryReader() as reader:
        assert reader.available is True
        assert reader.read().gear == 7
    assert reader.available is False


def test_real_mapping_written_after_open_is_visible(sim: SimTelemetry):
    """reader 先打开，之后模拟器再写，reader 应能读到新值（共享同一对象）。"""
    sim.write({"sdkActive": 1, "speed": 5.0})
    with TelemetryReader() as reader:
        assert reader.read().speed_kmh == pytest.approx(18.0)
        sim.write({"speed": 20.0})
        assert reader.read().speed_kmh == pytest.approx(72.0)


# ==========================================================================
# 3. 注入 source：同一套解析，不依赖真实映射
# ==========================================================================


def test_source_mode_does_not_touch_kernel32():
    buf = build_buffer(FULL_VALUES)
    reader = TelemetryReader(source=lambda: buf)
    assert reader.source_mode == "source"
    assert reader.available is True
    assert reader.open() is True

    snap = reader.read()
    assert snap.ok is True
    assert snap.speed_kmh == pytest.approx(90.0)
    assert snap.gear == -3
    assert snap.truck_name == "R 2009"
    assert snap.trailer_cargo_damage == pytest.approx(0.375)


def test_source_mode_ignores_map_name():
    """source 模式下 map_name/size 无关，随便给一个不存在的名字也能读。"""
    buf = build_buffer({"sdkActive": 1, "speed": 36.0})
    reader = TelemetryReader(map_name="Local\\definitely-not-a-real-map", source=lambda: buf)
    assert reader.read().speed_kmh == pytest.approx(129.6)


def test_source_mode_reflects_new_bytes_each_read():
    state = {"speed": 1.0}

    def source() -> bytes:
        return build_buffer({"sdkActive": 1, "speed": state["speed"]})

    reader = TelemetryReader(source=source)
    assert reader.read().speed_kmh == pytest.approx(3.6)
    state["speed"] = 10.0
    assert reader.read().speed_kmh == pytest.approx(36.0)


def test_source_mode_accepts_bytearray_and_memoryview():
    buf = build_buffer({"sdkActive": 1, "engineRpm": 900.0})
    assert TelemetryReader(source=lambda: bytearray(buf)).read().engine_rpm == 900.0
    assert TelemetryReader(source=lambda: memoryview(buf)).read().engine_rpm == 900.0


def test_source_mode_short_buffer_is_zero_padded():
    """短 buffer 不抛异常，缺失的字节按 0 处理。"""
    reader = TelemetryReader(source=lambda: b"\x01\x00\x00\x00")
    snap = reader.read()
    assert snap.ok is True            # sdkActive = 1
    assert snap.paused is False
    assert snap.speed_ms == 0.0
    assert snap.truck_brand == ""


def test_source_mode_empty_buffer_is_ok_false():
    snap = TelemetryReader(source=lambda: b"").read()
    assert snap == empty_snapshot()


def test_source_exception_returns_ok_false_without_raising():
    def boom() -> bytes:
        raise RuntimeError("nope")

    reader = TelemetryReader(source=boom)
    snap = reader.read()  # 不抛
    assert snap.ok is False
    assert snap == empty_snapshot()
    assert "nope" in reader.last_error


def test_source_returning_wrong_type_returns_ok_false():
    reader = TelemetryReader(source=lambda: "not bytes")  # type: ignore[arg-type]
    snap = reader.read()
    assert snap.ok is False
    assert snap == empty_snapshot()


def test_parse_buffer_rejects_non_bytes():
    with pytest.raises(TypeError):
        parse_buffer(1234567)  # type: ignore[arg-type]


def test_injected_source_matches_manual_struct_packing():
    """手工按 CONTRACT 偏移 pack 一段字节，验证解析取值不依赖模拟器。"""
    buf = bytearray(MAP_SIZE)
    struct.pack_into("<B", buf, 0, 1)         # sdkActive
    struct.pack_into("<Q", buf, 8, 42)        # time
    struct.pack_into("<I", buf, 508, 9)       # gearDashboard
    struct.pack_into("<i", buf, 504, -2)      # gear
    struct.pack_into("<f", buf, 948, 12.5)    # speed => 45 km/h
    struct.pack_into("<f", buf, 1068, 5.0)    # speedLimit => 18 km/h
    struct.pack_into("<B", buf, 1589, 1)      # cruiseControl
    struct.pack_into("<B", buf, 1576, 1)      # engineEnabled
    struct.pack_into("<f", buf, 6000 + 156, 0.42)  # trailer[0].wearChassis
    buf[2300:2300 + 6] = b"volvo\x00"         # truckBrandId

    snap = parse_buffer(bytes(buf))
    assert snap.ok is True
    assert snap.stamp == 42
    assert snap.gear == -2
    assert snap.speed_kmh == pytest.approx(45.0)
    assert snap.speed_limit_kmh == pytest.approx(18.0)
    assert snap.cruise_control is True
    assert snap.engine_on is True
    assert snap.trailer_wear == pytest.approx(0.42)
    assert snap.truck_brand == ""             # brandId 不是 brand
    assert FIELD_OFFSETS["truckBrandId"] == 2300


# ==========================================================================
# 4. 映射不存在 / 异常输入：read() 永不抛异常
# ==========================================================================


def test_missing_mapping_returns_ok_false_without_raising():
    name = "Local\\SCSTelemetry__definitely_not_created__"
    reader = TelemetryReader(map_name=name)
    assert reader.open() is False
    assert reader.available is False

    snap = reader.read()  # 关键：不抛
    assert snap.ok is False
    assert snap == empty_snapshot()


def test_missing_mapping_repeated_reads_are_stable():
    reader = TelemetryReader(map_name="Local\\SCSTelemetry__also_missing__")
    for _ in range(5):
        assert reader.read().ok is False


def test_reader_with_bad_map_name_returns_ok_false():
    reader = TelemetryReader(map_name="")
    snap = reader.read()
    assert snap.ok is False


def test_read_after_mapping_gone_returns_ok_false():
    """映射被销毁（没有别的句柄）后 read() 仍是 ok=False 而不是抛。"""
    name = "Local\\SCSTelemetry__gone__"
    sim = SimTelemetry(name)
    sim.write({"sdkActive": 1, "speed": 3.0})
    reader = TelemetryReader(map_name=name)
    assert reader.read().ok is True
    reader.close()
    sim.close()          # 最后一个句柄关闭，映射对象消失
    # 确认真的没了（否则这个测试没有意义）
    assert TelemetryReader(map_name=name).open() is False
    snap = reader.read()
    assert snap.ok is False
    assert snap == empty_snapshot()


def test_read_returns_fresh_object_each_time(sim: SimTelemetry):
    sim.write({"sdkActive": 1, "speed": 1.0})
    reader = TelemetryReader()
    first = reader.read()
    second = reader.read()
    assert first is not second
    assert first == second
    reader.close()


# ==========================================================================
# 5. ok / paused 语义
# ==========================================================================


def test_ok_requires_sdk_active_when_stamp_static(sim: SimTelemetry):
    """``sdkActive=0`` 且时间戳不动 -> 判定为无效（静止的僵尸映射）。"""
    sim.zero()
    sim.write({"sdkActive": 0, "speed": 25.0, "gear": 4, "time": 777})
    reader = TelemetryReader()
    # 连续两次时间戳相同（不动），不该被提升为 ok
    assert reader.read().ok is False
    assert reader.read().ok is False
    snap = reader.read()
    assert snap.speed_kmh == pytest.approx(90.0)  # 其它字段照常解析
    assert snap.gear == 4


def test_ok_promoted_when_stamp_advances_but_sdk_active_is_zero(sim: SimTelemetry):
    """实测某些 DLL 构建在正常刷数据时 ``sdkActive`` 恒为 0。

    真实场景（ETS2 1.62 + scs-telemetry v1.12.1）：数据全在刷新、
    ``time`` 每秒递增，但 ``sdkActive`` / ``rev`` / ``game`` 一直是 0。
    只认标志位会让插件永远连不上，所以时间戳推进时必须能认。
    """
    sim.zero()
    sim.write({"sdkActive": 0, "speed": 20.0, "gear": 6, "time": 1000})
    reader = TelemetryReader()
    assert reader.read().ok is False          # 首帧只记录基准

    sim.write({"time": 2000})                 # 时间戳前进
    snap = reader.read()
    assert snap.ok is True
    assert snap.speed_kmh == pytest.approx(72.0)
    assert snap.gear == 6


def test_stamp_frozen_again_drops_back_to_not_ok(sim: SimTelemetry):
    """数据停住后要能回到 not-ok，不能一次提升就永远有效。"""
    sim.zero()
    sim.write({"sdkActive": 0, "time": 1000})
    reader = TelemetryReader()
    reader.read()                              # 基准
    sim.write({"time": 2000})
    assert reader.read().ok is True            # 在动 -> ok
    assert reader.read().ok is False           # 停在 2000 -> 不 ok


def test_sdk_active_true_means_ok(sim: SimTelemetry):
    sim.zero()
    sim.write({"sdkActive": 1})
    assert TelemetryReader().read().ok is True


def test_sdk_active_wins_over_static_stamp(sim: SimTelemetry):
    """sdkActive=1 时即使时间戳没动也认为是 ok（最可信信号）。"""
    sim.zero()
    sim.write({"sdkActive": 1, "time": 42})
    reader = TelemetryReader()
    assert reader.read().ok is True
    assert reader.read().ok is True


def test_paused_does_not_change_ok(sim: SimTelemetry):
    """暂停/菜单里 sdkActive 仍为 1，所以 ok 仍为 True，只有 paused 变 True。"""
    sim.zero()
    sim.write({"sdkActive": 1, "paused": 1, "speed": 0.0})
    snap = TelemetryReader().read()
    assert snap.ok is True
    assert snap.paused is True


def test_paused_true_while_not_active_is_not_ok(sim: SimTelemetry):
    sim.zero()
    sim.write({"sdkActive": 0, "paused": 1})
    snap = TelemetryReader().read()
    assert snap.ok is False
    assert snap.paused is True


def test_sdk_active_any_nonzero_byte_is_true(sim: SimTelemetry):
    reader = TelemetryReader()
    with reader:
        for raw in (1, 2, 255):
            sim.zero()
            sim.write({"sdkActive": raw})
            assert reader.read().ok is True
        sim.zero()


def test_stamp_changes_when_time_changes(sim: SimTelemetry):
    """time 字段变化即数据新鲜，调用方靠它判断是否卡住。"""
    reader = TelemetryReader()
    with reader:
        sim.zero()
        sim.write({"sdkActive": 1, "time": 1000})
        assert reader.read().stamp == 1000
        sim.write({"time": 1001})
        assert reader.read().stamp == 1001
        sim.zero()


# ==========================================================================
# 6. 数值边界
# ==========================================================================


def test_game_identification():
    allowed = {
        1: ("ETS2", (1, 62)),
        2: ("ATS", (1, 50)),
        0: ("Unknown", (0, 0)),
    }
    for game, (name, version) in allowed.items():
        buf = build_buffer({
            "sdkActive": 1,
            "game": game,
            "version_major": version[0],
            "version_minor": version[1],
        })
        snap = parse_buffer(buf)
        assert snap.game == game
        assert snap.game_name == name
        assert snap.game_version == version


def test_extreme_values_roundtrip():
    buf = build_buffer({
        "sdkActive": 1,
        "time": 2 ** 64 - 1,
        "gear": -128,
        "jobIncome": 2 ** 64 - 1,
        "fineAmount": -(2 ** 63),
        "fuel": 1e6,
        "speed": -5.0,     # 倒车时为负
    })
    snap = parse_buffer(buf)
    assert snap.stamp == 2 ** 64 - 1
    assert snap.gear == -128
    assert snap.job_income == 2 ** 64 - 1
    assert snap.fine_amount == -(2 ** 63)
    assert snap.fuel == pytest.approx(1e6)
    assert snap.speed_kmh == pytest.approx(-18.0)


def test_map_size_constant_matches_sdk():
    assert MAP_SIZE == 32 * 1024
    assert telem.DEFAULT_MAP_NAME == REAL_MAP
    assert telem.TELEMETRY_REVISION == 12


# ==========================================================================
# 7. 模拟器自身行为
# ==========================================================================


def test_simulator_write_field_by_offset():
    with SimTelemetry("Local\\SCSTelemetry__sim_write_field__") as sim:
        sim.write_field(948, "<f", 33.5)
        assert sim.read_field(948, "<f") == pytest.approx(33.5)
        sim.write_field(10, "<I", 0xAABBCCDD)  # 偏移 10 落在 placeHolder2 里
        assert sim.read_field(10, "<I") == 0xAABBCCDD


def test_simulator_reuses_existing_mapping():
    name = "Local\\SCSTelemetry__sim_reuse__"
    first = SimTelemetry(name)
    try:
        first.write({"sdkActive": 1, "speed": 7.0})
        second = SimTelemetry(name)
        try:
            assert second.reused is True
            assert second.read_field(948, "<f") == pytest.approx(7.0)
            second.write({"speed": 8.0})
            assert first.read_field(948, "<f") == pytest.approx(8.0)
        finally:
            second.close()
    finally:
        first.close()


def test_simulator_rejects_unknown_field():
    with SimTelemetry("Local\\SCSTelemetry__sim_unknown__") as sim:
        with pytest.raises(KeyError):
            sim.write({"notARealField": 1})


def test_simulator_write_bytes_out_of_range():
    with SimTelemetry("Local\\SCSTelemetry__sim_oob__") as sim:
        with pytest.raises(ValueError):
            sim.write_bytes(MAP_SIZE - 2, b"\x00\x00\x00\x00")


def test_simulator_closed_guard():
    sim = SimTelemetry("Local\\SCSTelemetry__sim_closed__")
    sim.close()
    with pytest.raises(RuntimeError):
        sim.write({"sdkActive": 1})


def test_simulator_zero_and_read_back():
    with SimTelemetry("Local\\SCSTelemetry__sim_zero__") as sim:
        sim.write({"sdkActive": 1, "speed": 1.0})
        assert sim.read_back()[948:952] != b"\x00\x00\x00\x00"
        sim.zero()
        assert sim.read_back() == b"\x00" * MAP_SIZE


def test_alias_keys_map_to_raw_fields():
    """模拟器接受 Snapshot 风格别名，省得测试里到处记原始字段名。"""
    buf = build_buffer({
        "ok": True,
        "speed_ms": 12.0,
        "gear": 5,
        "truck_name": "Volvo FH",
        "trailer_cargo_damage": 0.5,
    })
    snap = parse_buffer(buf)
    assert snap.ok is True
    assert snap.speed_kmh == pytest.approx(43.2)
    assert snap.gear == 5
    assert snap.truck_name == "Volvo FH"
    assert snap.trailer_cargo_damage == pytest.approx(0.5)


# ==========================================================================
# 8. probe CLI（tools/probe_telemetry.py）冒烟
# ==========================================================================


def _load_probe():
    """按文件路径加载 tools/probe_telemetry.py（tools 不是包）。"""
    import importlib.util

    path = os.path.join(_PROJECT_ROOT, "tools", "probe_telemetry.py")
    spec = importlib.util.spec_from_file_location("probe_telemetry_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_cli_offsets_subcommand(capsys):
    probe = _load_probe()
    assert probe.main(["--offsets"]) == 0
    out = capsys.readouterr().out
    assert "948" in out                 # speed
    assert "1076" not in out            # 不存在的偏移
    assert "trailer[n].cargoDamage" in out


def test_probe_cli_json_once_against_real_mapping(capsys):
    import json

    probe = _load_probe()
    # 用独立映射名：真实游戏可能正在写 Local\SCSTelemetry，
    # 共用一个名字会让断言读到游戏数据（实测会这样）。
    map_name = "Local\\SCSTelemetry__probe_json__"
    with SimTelemetry(map_name) as sim:
        sim.zero()
        sim.write({
            "sdkActive": 1, "game": 1, "version_major": 1, "version_minor": 62,
            "telemetry_plugin_revision": 12, "time": 777,
            "speed": 25.0, "gear": 7, "truckBrand": "Scania",
            "cargo": "Cement", "onJob": 1, "cruiseControl": 1,
            "trailer[0].cargoDamage": 0.125, "truck_wheelOnGround": [True] * 6,
        })
        try:
            assert probe.main(["--once", "--json", "--map-name", map_name]) == 0
        finally:
            sim.zero()
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is True
    assert payload["speed_kmh"] == pytest.approx(90.0)
    assert payload["gear"] == 7
    assert payload["game_name"] == "ETS2"
    assert payload["truck_brand"] == "Scania"
    assert payload["wheels_on_ground"] == 6
    assert payload["trailer_cargo_damage"] == pytest.approx(0.125)
    # 全字段都在
    assert set(payload) - {"game_name"} == set(CONTRACT_4_1_FIELDS)


def test_probe_cli_table_once_against_real_mapping(capsys):
    probe = _load_probe()
    map_name = "Local\\SCSTelemetry__probe_table__"
    with SimTelemetry(map_name) as sim:
        sim.zero()
        sim.write({"sdkActive": 1, "speed": 10.0, "gear": 3})
        try:
            assert probe.main(["--once", "--map-name", map_name]) == 0
        finally:
            sim.zero()
    out = capsys.readouterr().out
    assert "speed" in out and "km/h" in out
    assert "36.0" in out        # 10 m/s -> 36 km/h


def test_probe_cli_missing_mapping_exits_1(capsys):
    probe = _load_probe()
    code = probe.main(["--once", "--map-name", "Local\\SCSTelemetry__probe_missing__"])
    assert code == 1
    captured = capsys.readouterr()
    assert "没读到有效数据" in captured.err


def test_probe_cli_sdk_inactive_exits_1(capsys):
    """映射在但 sdkActive=0 且时间戳不动（僵尸映射）时应退出 1 并提示。"""
    probe = _load_probe()
    map_name = "Local\\SCSTelemetry__probe_inactive__"
    with SimTelemetry(map_name) as sim:
        sim.zero()
        # time 固定不动，模拟 DLL 没在写
        sim.write({"sdkActive": 0, "paused": 1, "time": 12345})
        try:
            assert probe.main(["--once", "--json", "--map-name", map_name]) == 1
        finally:
            sim.zero()
    assert '"ok": false' in capsys.readouterr().out
