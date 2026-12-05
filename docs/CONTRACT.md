# 技术契约 (CONTRACT)

本文件是各个模块之间的**唯一事实来源**。改动前先改这里。

---

## 1. 环境事实（已实测）

| 项 | 值 |
|---|---|
| 工作目录 | `E:\ets2-dglab` |
| ETS2 安装 | `D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2` |
| ETS2 版本 | 1.62.3.3（`bin/win_x64/eurotrucks2.exe`） |
| ETS2 存档 | `%USERPROFILE%\Documents\Euro Truck Simulator 2` |
| ETS2 插件目录 | `D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2\bin\win_x64\plugins`（不存在，需创建） |
| DGHub | `%LOCALAPPDATA%\Programs\DGHub`，版本 2.0.7，主程序 `DGLab-Console.exe` |
| DGHub 外部插件目录 | `%LOCALAPPDATA%\Programs\DGHub\plugins\<plugin_id>\` |
| DGHub 配置 | `%LOCALAPPDATA%\Programs\DGHub\config.json` |
| DGHub 日志 | `%LOCALAPPDATA%\Programs\DGHub\logs\app.log` |
| DGHub 内嵌 Python | 3.11，`_internal\python311.dll`，纯 stdlib + `websockets` 12.0 |
| 系统 Python | 3.14.7（`python`） |
| MSVC / MinGW | **都没有**。不要写 C/C++ 编译步骤 |

### 1.1 Python 模块可用性（关键）

DGHub 冻结的 Python 3.11 **没有 `mmap` 模块**（`_internal` 无 `mmap.pyd`）。
因此**禁止 `import mmap`**，读 ETS2 共享内存必须用 `ctypes` + `kernel32`：

```
OpenFileMappingW(FILE_MAP_READ=0x0004, False, "Local\\SCSTelemetry")
MapViewOfFile(h, FILE_MAP_READ, 0, 0, 0)  -> void*
ctypes.string_at(ptr, 32768)
CloseHandle / UnmapViewOfFile
```

`ctypes`、`json`、`struct`、`asyncio`、`websockets` 都可用。

---

## 2. ETS2 遥测共享内存布局

来源：`truckermudgeon/scs-sdk-plugin` v1.12.1（MIT），`scs-telemetry/inc/scs-telemetry-common.hpp`，`PLUGIN_REVID 12`。
DLL 已 vendor 到 `vendor/scs-telemetry.dll`（45056 字节，导出 `scs_telemetry_init` / `scs_telemetry_shutdown`）。

- 共享内存对象名：`Local\SCSTelemetry`
- 大小：`32 * 1024` 字节
- 小端；`bool` = 1 字节；`float` = 4 字节；`double` = 8 字节；字符串 `char[64]`，UTF-8/ASCII，`\0` 结尾

### 2.1 用到的字段偏移（已按 zone 边界手算校验）

| 偏移 | 类型 | 字段 | 说明 |
|---:|---|---|---|
| 0 | u8 | `sdkActive` | 插件是否激活 |
| 4 | u8 | `paused` | 游戏暂停/菜单 |
| 8 | u64 | `time` | 刷新时间戳（变化即数据新鲜） |
| 40 | u32 | `telemetry_plugin_revision` | 应为 12 |
| 44 | u32 | `version_major` | 游戏主版本（1） |
| 48 | u32 | `version_minor` | 游戏次版本（62） |
| 52 | u32 | `game` | 1=ETS2, 2=ATS |
| 64 | u32 | `time_abs` | 游戏内时间（分钟） |
| 68 | u32 | `gears` | 前进档数 |
| 72 | u32 | `gears_reverse` | 倒档数 |
| 504 | i32 | `gear` | 当前档（负=倒档） |
| 508 | i32 | `gearDashboard` | 仪表显示档 |
| 700 | f32 | `scale` | 全局缩放 |
| 704 | f32 | `fuelCapacity` | |
| 740 | f32 | `engineRpmMax` | |
| 748 | f32 | `cargoMass` | |
| 948 | f32 | `speed` | **m/s** |
| 952 | f32 | `engineRpm` | |
| 956 | f32 | `userSteer` | -1..1 |
| 960 | f32 | `userThrottle` | 0..1 |
| 964 | f32 | `userBrake` | 0..1 |
| 968 | f32 | `userClutch` | 0..1 |
| 988 | f32 | `cruiseControlSpeed` | m/s |
| 992 | f32 | `airPressure` | |
| 996 | f32 | `brakeTemperature` | |
| 1000 | f32 | `fuel` | 升 |
| 1004 | f32 | `fuelAvgConsumption` | |
| 1036 | f32 | `wearEngine` | 0..1 |
| 1040 | f32 | `wearTransmission` | 0..1 |
| 1044 | f32 | `wearCabin` | 0..1 |
| 1048 | f32 | `wearChassis` | 0..1 |
| 1052 | f32 | `wearWheels` | 0..1 |
| 1056 | f32 | `truckOdometer` | km |
| 1060 | f32 | `routeDistance` | m |
| 1068 | f32 | `speedLimit` | m/s |
| 1460 | f32 | `jobDeliveredDistanceKm` | |
| 1468 | f32 | `job.cargoDamage` | 0..1 |
| 1566 | u8 | `parkBrake` | |
| 1570 | u8 | `fuelWarning` | |
| 1576 | u8 | `engineEnabled` | |
| 1580 | u8 | `blinkerLeftOn` | |
| 1581 | u8 | `blinkerRightOn` | |
| 1584 | u8 | `lightsBeamHigh` | |
| 1585 | u8 | `lightsBeacon` | |
| 1586 | u8 | `lightsBrake` | |
| 1588 | u8 | `lightsHazard` | |
| 1589 | u8 | `cruiseControl` | 插件自算 |
| 1590 | u8[16] | `truck_wheelOnGround` | 每轮着地 |
| 1868 | f32 | `lv_accelerationX` | 局部线性加速度 m/s² |
| 1872 | f32 | `lv_accelerationY` | |
| 1876 | f32 | `lv_accelerationZ` | |
| 1892 | f32 | `accelerationX` | 局部加速度（含重力补偿差异，实际用这组） |
| 1896 | f32 | `accelerationY` | |
| 1900 | f32 | `accelerationZ` | |
| 2300 | char[64] | `truckBrandId` | |
| 2364 | char[64] | `truckBrand` | |
| 2428 | char[64] | `truckId` | |
| 2492 | char[64] | `truckName` | |
| 2620 | char[64] | `cargo` | 货物名 |
| 2748 | char[64] | `cityDst` | |
| 3004 | char[64] | `citySrc` | |
| 4000 | u64 | `jobIncome` | |
| 4216 | i64 | `fineAmount` | 罚款 |
| 4224 | i64 | `tollgatePayAmount` | 过路费 |
| 4232 | i64 | `ferryPayAmount` | 渡轮费 |
| 4300 | u8 | `onJob` | 在任务中 |
| 4301 | u8 | `jobFinished` | |
| 4302 | u8 | `jobCancelled` | |
| 4303 | u8 | `jobDelivered` | |
| 4304 | u8 | `fined` | |
| 4305 | u8 | `tollgate` | |
| 4306 | u8 | `ferry` | |
| 4307 | u8 | `train` | |
| 4308 | u8 | `refuel` | |

### 2.2 挂车区（zone 14，起始 6000，每挂车 1560 字节）

第 n 个挂车基址 `6000 + 1560*n`，n∈[0,10)：

| 基址+ | 类型 | 字段 |
|---:|---|---|
| 152 | f32 | `cargoDamage` |
| 156 | f32 | `wearChassis` |
| 160 | f32 | `wearWheels` |
| 164 | f32 | `wearBody` |

只读 `trailer[0]` 足够（单挂车场景），多挂车时取第一个 `cargoDamage > 0` 的。

---

## 3. DGHub 外部插件协议（SDK v1）

来源：`curtainsmall/dghub-sdk-toolkit`，`docs/PLUGIN_DEVELOPMENT.md`。

- 插件是**独立进程**，DGHub 通过 spawn 启动并注入环境变量：
  `DGHUB_HOST`、`DGHUB_PORT`、`DGHUB_TOKEN`、`DGHUB_PLUGIN_ID`、`DGHUB_PLUGIN_ROOT`
- 工作目录 = 插件根目录
- 鉴权 + 协议：WebSocket，URL `ws://{DGHUB_HOST}:{DGHUB_PORT}/ws/plugin?token={DGHUB_TOKEN}`
- 第一帧必须是 `hello`，否则断开
- 所有消息单行 JSON，`op` 字段分发；**未知字段会被 `extra=forbid` 拒绝**，只发文档里有的字段

### 3.1 客户端 → 服务端

```jsonc
// 握手（必须第一帧）
{"op":"hello","token":"...","manifest":{"id":"ets2_dglab","name":"...","version":"0.1.0","sdk":"1"}}
// 推荐：统一触发
{"op":"trigger","action":"both","delta_pct":50,"strength_mode":"rollback",
 "duration_s":1.5,"preset":"<主程序预设名>","channel":"both","label":"...","username":""}
// 其它
{"op":"event","label":"...","name":"...","username":"","strength_pct":null,"duration":1.5,"event_id":null}
{"op":"pulse","preset":"...","channel":"both"}
{"op":"set_strength","channel":"both","pct":50}
{"op":"adjust_strength","channel":"a","delta_pct":10}
{"op":"status","fields":{"display_status":"运行中"}}
{"op":"log","level":"info","message":"..."}
{"op":"set_config","key":"...","value":...}
```

**`extra=forbid` 只作用于消息顶层字段，不作用于 `status.fields` 内部。**
`fields` 是自由 key/value map，主程序会自行宽松清洗。其中：

> 长度上限：**未实测**。插件侧不依赖任何具体上限，各字段一律自行截断收敛
> （见 `plugin/main.py` 的 `_clip()`）。不要把下面某个实现里出现的数字
> 当成协议保证 —— 它们只是本仓库的保守取值。

- `display_status`（string）：驱动桌面悬浮窗状态卡片
- `startup_check`（嵌套结构）：驱动「启动检查」面板，形状：

```jsonc
{"startup_check":{
  "title":"欧卡2 联机自检",
  "steps":[{"key":"plugin","title":"插件进程","state":"ok",
            "detail":"已接入 DGHub","hint":"可选建议"}]
}}
```
`state` ∈ `idle` / `pending` / `ok` / `warn` / `fail`。
主程序只保留 `title/updated_at/steps[].key/title/state/detail/hint`，非法 state 降级，超长截断。
**设备连接由前端统一追加，插件不要重复上报。**

其余键（`frames` / `sent` / `speed_kmh` / `on_job` / `recent` …）纯展示，随便加。

字段约束：`action` ∈ both/strength/waveform（**必填**）；`delta_pct` -100..100；`strength_mode` ∈ rollback/permanent；
`duration_s` 0..300（**`0.0` 合法**，方案D 的 permanent 就用它）；`channel` ∈ a/b/both；`level` ∈ debug/info/warning/error。

三处易踩的放宽：
- `trigger.preset` 在 `action="strength"` 时**可省**（`action` 含 waveform 才必填）
- `event.strength_pct` 可以传 `null`；`event.event_id` 也可 `null`
- `set_strength.pct` 必须是整数语义（`50` 或 `50.0` 可以，`50.5` 拒绝）

**`send()` 在 `hello_ack accepted=true` 之前对所有业务 op 返回 False。**
`pong` 是唯一例外，且边界更细：**只要 TCP/WS 已连上就允许发**，不要求 `accepted` —— 因为握手阶段就可能先收到服务端 `ping`。
`hello` 不能经 `send()` 发 —— 握手由 `connect()` 独占，外部再塞第二帧 hello 会被主程序断连。

### 3.2 服务端 → 客户端

```jsonc
{"op":"hello_ack","sdk_version":"1.0","accepted":true,"reason":null}
{"op":"config","data":{...}}
{"op":"config_changed","key":"...","value":...}
{"op":"device_info","connected":true,"device_type":"v3","max_strength_a":200,"max_strength_b":200}
{"op":"stop","reason":"manager.stop_plugin"}
{"op":"ping","t":0.0}
```

收到 `ping` 必须回 `{"op":"pong","t":<同值>}`。

### 3.3 强度模型（重要）

- 每个插件有**自己的一层**强度；设备 A/B 取**所有插件层的最大值**，绝不相加
- 每个插件有 `baseline`，来自 `config.idle_strength`（默认 0）
- `strength_mode=permanent` 会**修改 baseline 并写盘**
- `strength_mode=rollback` 临时顶掉 baseline，`duration_s` 后自动回正
- 因此「持续强度」= 改 baseline；「瞬时电一下」= rollback

### 3.4 manifest.json（含 config_schema）

```jsonc
{
  "id": "ets2_dglab",            // ^[a-z][a-z0-9_-]{1,31}$
  "name": "欧卡2 x DG-LAB",
  "version": "0.1.0",
  "sdk": "1",
  "author": "...",
  "description": "...",
  "entry": "main.py",
  "capabilities": {"startup_check": true},
  "config_schema": [
    {"section":"基础","fields":[
      {"key":"channel","type":"channel","label":"通道","default":"both"},
      {"key":"idle_strength","type":"percent","label":"常驻强度","default":0},
      {"key":"preset_soft","type":"preset","label":"轻微波形","default":""},
      ...
    ]}
  ]
}
```

`config_schema` 的 `type` 可选：`bool` / `percent`(0-100 int) / `duration`(float 秒) / `number` / `text` / `select` / `channel` / `preset`（**自动从主程序拉真实预设名下拉**） / `path`。

> 因为 `preset` 类型是前端自动填的，**代码里不要硬编码波形名**；从 `config` 消息读，空则退回 `action=strength`（不带 preset）。

---

## 4. 模块划分与文件归属（防写冲突）

| 路径 | 负责 | 内容 |
|---|---|---|
| `plugin/main.py` | Lead | 入口：spawn 后握手、心跳、事件循环、优雅退出 |
| `plugin/dghub_client.py` | **dghub-dev** | WS 客户端封装：连接/握手/重连/发送/接收分发 |
| `plugin/telemetry.py` | **telemetry-dev** | ETS2 共享内存读取器（ctypes），产出 `Snapshot` |
| `plugin/schemes.py` | Lead | 方案（scheme）定义与引擎 |
| `plugin/manifest.json` | Lead | 插件清单 + config_schema |
| `tools/mock_dghub.py` | **dghub-dev** | 假 DGHub 服务器，用于离线联调 |
| `tools/probe_telemetry.py` | **telemetry-dev** | 打印实时遥测的 CLI |
| `tests/sim_telemetry.py` | **telemetry-dev** | 造/写假共享内存的模拟器 |
| `tests/test_dghub_client.py` | **dghub-dev** | 单测 |
| `tests/test_telemetry.py` | **telemetry-dev** | 单测 |
| `tests/test_schemes.py` | Lead | 单测 |

### 4.1 `telemetry.Snapshot` 数据类（Telemetry-dev 必须严格照这个实现）

```python
@dataclasses.dataclass(slots=True)
class Snapshot:
    ok: bool                 # 共享内存可读且 sdkActive
    paused: bool
    game: int                # 1=ETS2 2=ATS
    game_version: tuple[int,int]
    telemetry_revision: int
    stamp: int               # 共享内存 time 字段，用于判断数据是否刷新
    speed_ms: float          # 948
    speed_kmh: float         # speed_ms * 3.6
    speed_limit_kmh: float   # 1068 * 3.6
    engine_rpm: float        # 952
    engine_rpm_max: float    # 740
    gear: int                # 504
    throttle: float          # 960
    brake: float             # 964
    steer: float             # 956
    cruise_control: bool     # 1589
    accel_long: float        # 1892 (m/s^2)
    accel_lat: float         # 1896
    accel_vert: float        # 1900
    air_pressure: float      # 992
    brake_temperature: float # 996
    fuel: float              # 1000
    fuel_capacity: float     # 704
    fuel_warning: bool       # 1570
    wear_engine: float       # 1036
    wear_transmission: float # 1040
    wear_cabin: float        # 1044
    wear_chassis: float      # 1048
    wear_wheels: float       # 1052
    cargo_damage: float      # 1468 job.cargo.damage
    trailer_cargo_damage: float  # 6000+152
    trailer_wear: float      # 6000+156..164 最大值
    odometer_km: float       # 1056
    on_job: bool             # 4300
    job_delivered: bool      # 4303
    job_cancelled: bool      # 4302
    job_finished: bool       # 4301
    fined: bool              # 4304
    tollgate: bool           # 4305
    ferry: bool              # 4306
    train: bool              # 4307
    refuel: bool             # 4308
    park_brake: bool         # 1566
    engine_on: bool          # 1576
    beam_high: bool          # 1584
    beacon: bool             # 1585
    brake_light: bool        # 1586
    hazard: bool             # 1588
    blinker_left: bool       # 1580
    blinker_right: bool      # 1581
    wheels_on_ground: int    # 1590 里 True 的个数
    truck_brand: str         # 2364
    truck_name: str          # 2492
    cargo_name: str          # 2620
    city_src: str            # 3004
    city_dst: str            # 2748
    fine_amount: int         # 4216
    job_income: int          # 4000
```

接口：
```python
class TelemetryReader:
    def __init__(self, map_name: str = "Local\\SCSTelemetry", size: int = 32768): ...
    def open(self) -> bool            # 打开/重开映射，幂等
    def close(self) -> None
    def read(self) -> Snapshot        # 永不抛异常；读不到就 ok=False 且字段全 0
    @property
    def available(self) -> bool
```

要求：`read()` 必须容错（`try/except` 兜底），返回的 `Snapshot` 一定是完整对象。

### 4.2 `dghub_client.DGHubClient` 接口（dghub-dev 必须严格照这个实现）

```python
class DGHubClient:
    def __init__(self, host=None, port=None, token=None, manifest=None,
                 loop_interval=0.05, reconnect_delay=2.0): ...
    # host/port/token 默认从环境变量 DGHUB_* 读；显式传参优先
    def connect(self) -> bool                # 同步阻塞握手，返回 accepted
    def send(self, payload: dict) -> bool     # 线程安全；未连接返回 False
    def poll(self, timeout: float) -> dict   # 取下一条服务端消息，无消息返回 {}
    def close(self) -> None
    def run_forever(self, on_message, on_tick, tick_interval=1/20) -> None
        # 阻塞主循环：维护连接、自动重连、处理 ping->pong、
        # 每次 poll 到消息回调 on_message(msg)，每 tick 调 on_tick(client)
        # 退出条件：close() 被调用，或收到服务端 stop。
        # 退出时自行 close()，不泄漏线程；从任意线程调 close() 都安全。
    @property
    def connected(self) -> bool
```

- 依赖只有 `websockets`（DGHub 自带 12.0）、`asyncio`、`json`、`os`、`threading`
- **不要**用 `websockets.sync.client`（12.0 已有，但也保持 asyncio 版本兼容）——
  实现方式：在后台线程跑一个 asyncio 事件循环，主线程 `send`/`poll` 通过线程安全队列交互。这样 `run_forever` 是同步阻塞的，`main.py` 用普通 while 循环驱动，最好测试。

### 4.3 必须能离线跑

`tests/sim_telemetry.py` 要能在**没有游戏**的情况下创建名为 `Local\SCSTelemetry` 的映射并写入任意快照值，
让 `TelemetryReader` 读出来 —— 用 `ctypes` + `CreateFileMappingW`/`MapViewOfFile` 实现，
或者退一步：`TelemetryReader.__init__` 接受 `source=` 参数（`"mmap"` 或一个返回 `bytes` 的可调用对象），
测试时注入假 buffer。**推荐后者为主，前者为辅**（前者能验证真实 read 路径）。

---

## 5. 安全红线（写进代码和文档）

1. 默认 `idle_strength = 0`：不进游戏、不挂任务时**不出电**
2. 所有强度变化必须走 DGHub 的 `trigger`（有 rollback/permanent 语义），禁止裸 `set_strength` 到 100
3. 硬上限 `max_delta_pct`（默认 40），代码里钳制，配置可降不可升超 100
4. 急停：`stop` 消息 / 游戏退出 / 遥控失联 → 立刻 `adjust_strength` 回 0 并 `set_strength 0`
5. 单次电击有最短间隔（`min_interval_s`，默认 0.8s），防抖
6. 无 `on_job` 时降级：只允许 ≤ idle_strength 的维护性脉冲

---

## 6. 已确认的产品决策

| 项 | 决定 |
|---|---|
| 方案 | **A 事故与危险为主**（惩罚型，事件驱动）+ **D 拟真损伤为辅**（磨损连续强度） |
| 手感档位 | 两套都做，DGHub 面板 `tone` 下拉切换：`conservative`（少电但准）/ `always_on`（一直有感觉） |
| 通道 | **不硬编码**，走 `config.channel`（`a`/`b`/`both`），与 CS2 插件一致 |
| 波形 | 不硬编码名字，走 `config_schema` 的 `preset` 类型，由 DGHub 前端自动填真实预设名 |
| 常驻强度 | `idle_strength` 默认 0；`require_on_job` 默认 true（不在任务→不出电） |

### 6.1 强度模型决定（重要，实现时照此）

**只用 `trigger`，不用 `set_strength`。**

- **持续强度**（D 磨损基线 / always_on 背景）= `trigger` + `strength_mode="permanent"` 驱动 baseline。
  节流：变更 ≥ `base_step_min`（默认 1%）且距上次 ≥ `base_throttle_s`（默认 2s）才发，避免配置写盘刷屏。
- **瞬时电击**（A 的事故/罚款/货损）= `trigger` + `strength_mode="rollback"`，`delta_pct` 相对 baseline。
- 因为 permanent 已经把 baseline 抬到「当前持续强度」，rollback 的 `delta_pct` 语义正好是
  「在持续强度之上再加多少」——两者天然叠加，无需 `set_strength`，也不会互相打架。

### 6.2 config_schema 最终字段表

见 `plugin/manifest.json`，分组：基础 / 方案A 事故 / 方案D 损伤 / 波形 / 安全。
