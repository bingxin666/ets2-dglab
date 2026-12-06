# 欧卡2 × DG-LAB 联动

把《Euro Truck Simulator 2》的遥测数据接进郊狼（DG-LAB），通过 [DGHub](http://dghub.top/) 插件协议输出电击。

**方案 A + D**：A 事故与危险（撞车、翻车、超速、罚款、货损、任务取消），
D 拟真损伤（五个部件磨损 + 货损 → 持续强度）。

事件型信号（碰撞/翻车/罚款/货损/任务取消）只在发生那一刻电一次；
状态型信号（车速/离地/侧倾）折算成持续强度，一直保持、条件消失自动回落。
17 个信号每个都能在面板里单独开关，通道和所有阈值也都可调。

> ⚠️ **电刺激有风险。** 从最低强度开始试，不要在洗澡、开车、独处、无人知情时使用。
> 心脏起搏器、癫痫、孕期、皮肤破损部位禁用。本软件按「默认不使用」设计：
> 不在任务中、游戏暂停、读不到遥测时，强度一律归零。

---

## 它是怎么工作的

```
ETS2 ──(SDK 插件 DLL)──▶ Local\SCSTelemetry (共享内存)
                                    │
                          telemetry.py (ctypes)
                                    ▼
                           Snapshot (58 个字段)
                                    │
                            schemes.py (方案引擎)
                                    ▼
                        trigger / status / log
                                    │
                      dghub_client.py (WebSocket)
                                    ▼
                        DGHub ──▶ 郊狼 App ──▶ 设备
```

- **ETS2 本身不写共享内存。** 必须有第三方插件 `scs-telemetry.dll` 放到
  `<ETS2>/bin/win_x64/plugins/`，游戏启动时才会加载它并开始喂数据。
  本仓库已 vendor 该 DLL（MIT，来自 [scs-sdk-plugin](https://github.com/truckermudgeon/scs-sdk-plugin) v1.12.1）。
- **插件是独立进程。** DGHub 通过环境变量把 host/port/token 传进来并 spawn 本插件，
  WebSocket + JSON 通信，第一帧必须是 `hello`。

---

## 安装

```bash
python tools/install.py status    # 先看装没装
python tools/install.py install   # 装两样
python tools/install.py uninstall # 卸载
```

它会自动探测 Steam 库里的 ETS2 和 `%LOCALAPPDATA%\Programs\DGHub`。
探测不到就用环境变量指定：

```bash
set ETS2_DIR=D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2
set DGHUB_DIR=%LOCALAPPDATA%\Programs\DGHub
```

装完：
1. **重启 ETS2**（插件只在启动时加载一次）
2. DGHub → 插件中心 → 外部插件 → 启用「欧卡2 x DG-LAB」
3. 郊狼 App 扫码连上，接个任务→出发

---

## 用起来

进游戏接任务后，DGHub 面板会显示实时状态与四步自检：

| 自检项 | 含义 |
|---|---|
| 插件进程 | 本插件已接入 DGHub |
| ETS2 遥测插件 | 共享内存可读（读不到会提示检查 DLL 路径） |
| 游戏状态 | 任务中 / 未接任务 / 暂停，带实时速度 |
| 输出通道 | 郊狼型号与 A/B 上限 |

想看原始遥测（排查 DLL 装没装好）：

```bash
python tools/probe_telemetry.py            # 实时表格
python tools/probe_telemetry.py --once     # 只读一次
python tools/probe_telemetry.py --all      # 全字段
python tools/probe_telemetry.py --offsets  # 偏移对照表
```

---

## 配置项

全部在 DGHub 面板里，分 4 组 55 项。【电击方案】这一页把「事故」和「损伤」
合在一起，**每个信号都能单独开关**，并且每个还有自己的权重。

**基础** — 通道（a/b/both）、常驻强度、只在任务中生效

**电击方案** — A/D 总开关 + 每个信号独立开关 + 各自阈值和权重

**波形** — 冲击 / 持续 / 轻柔三条，下拉列表由 DGHub 自动填真实预设名

**安全** — 单次最大增量、最短触发间隔、持续强度刷新间隔

### 信号分两类（这是设计的核心）

**事件型** —— 只在「发生那一刻」电一次，状态持续期间不重复：

| 信号 | 强度 |
|---|---|
| 碰撞（纵向冲击 ≥ 阈值） | 18% ~ 最猛碰撞强度，撞越狠越强 |
| 碰撞余震（撞后 3s 内） | 6%~14% 渐弱尾包 |
| 翻车（横向冲击 ≥ 阈值 且 着地轮 ≤4） | 满档（单次上限） |
| 罚款 | 15%~45% 按金额映射 |
| 货损增加 / 挂车货损 | 每 1% → +1%，封顶 25% |
| 任务取消 | 40% |

**状态型** —— 折算成**持续强度**，一直保持，条件消失自动回落：

| 信号 | 强度 |
|---|---|
| 绝对速度阈值 | **90 km/h 起 10%，130 km/h 满档 30%**（可改） |
| 超速（相对限速） | 18%~32%，随超速量线性提升 |
| 离地（着地轮 <4） | 15%~25%，轮子越少越强 |
| 持续侧倾 | 15%~25%，随横向加速度 |

> 为什么这么分：早期版本把「超速」当事件处理，结果每 5 秒重复电一次，
> 既不是持续也不是一次性。状态和事件混在一起是错的，详见
> [docs/CONTRACT.md](docs/CONTRACT.md)。

### 关于「超速」这个信号的已知限制

ETS2 1.62 的 `truck.navigation.speed.limit` **实测恒为 0**。官方 SDK 把它定义为
「Route Advisor speed limit 选项的当前状态」，而新版路线顾问把小部件化之后
这条通道不再回传数据。SDK 里没有任何替代通道。

所以：

- **推荐用「绝对速度阈值」**，它只看车速，不依赖限速数据，稳定可用。
  默认 **90 km/h 起电、130 km/h 满档**，面板里可随时改
- 「超速（相对限速）」保留，若将来 SCS 修复可自动生效
- 想让它现在就能用，可在面板设「限速缺失时的假定限速」（如 90）

### 持续强度公式

```
target = 常驻强度
       + 损伤权重 × (Σ 各部件磨损 × 各自权重) × 速度系数
       + 状态型信号贡献（速度阈值 / 超速 / 离地 / 侧倾）
```

速度系数：静止时衰减到 30%，80 km/h 以上满额。所以停车不麻、开起来才觉得到。

---

## 安全机制

| 机制 | 默认 | 说明 |
|---|---|---|
| 常驻强度 | 0% | 不在任务 / 暂停 / 菜单 → 完全不出电 |
| 单次最大增量 | 40% | 代码里钳制，面板只能往小调 |
| 最短触发间隔 | 0.8s | 防连续刷 |
| 单事件冷却 | 2~5s | 防止同一件事反复电 |
| 离开任务 / 暂停 / 断流 | 立即回收 | baseline 拉回常驻值 |
| 插件退出 | 强制归零 | `force=True` 绕过节流，一定发 |
| 协议层 | 只用 `trigger` | 不用裸 `set_strength`，强度语义由 DGHub 统一管 |

DGHub 侧还有一层：设备 A/B 通道取**所有插件层的最大值，绝不相加**。
所以本插件和其他插件同时开也不会叠加。

---

## 开发

```bash
python -m pytest tests/ -q                # 299 个测试
python tools/mock_dghub.py --port 8765    # 假 DGHub，手动联调
python tools/e2e_check.py                 # 一条命令跑完整链路（13 项断言）
python tools/e2e_check.py --keep          # 带上全部原始输出
```

`e2e_check.py` 会起假 DGHub + 假共享内存 + 真插件进程，中途注入一次碰撞，
断言插件确实发出了正确的电击指令。

### 目录

| 路径 | 内容 |
|---|---|
| `plugin/main.py` | 入口：20Hz 主循环、status 上报、退出归零 |
| `plugin/schemes.py` | 方案引擎（纯逻辑，无 IO） |
| `plugin/telemetry.py` | 共享内存读取器（ctypes，不用 mmap） |
| `plugin/dghub_client.py` | WebSocket 客户端 + 字段护栏 |
| `plugin/manifest.json` | 插件清单 + 23 项配置 schema |
| `tools/mock_dghub.py` | 假 DGHub 服务端 |
| `tools/e2e_check.py` | 端到端联调 |
| `tools/install.py` | 安装 / 卸载 |
| `tools/probe_telemetry.py` | 遥测 CLI |
| `docs/CONTRACT.md` | **协议 + 偏移 + 接口的唯一事实来源** |
| `docs/SCHEMES.md` | 5 个方案的设计与取舍 |

### 两条硬约束（踩过坑）

1. **不能用 `import mmap`。** DGHub 内嵌的 Python 3.11 没编进 `mmap` 模块。
   读共享内存必须走 `ctypes` + `kernel32`（`OpenFileMappingW` / `MapViewOfFile`）。
2. **`extra=forbid` 只作用于消息顶层字段。** `status.fields` 内部是自由 map，
   但对畸形 `startup_check` 客户端会整条拒绝 —— 所以 `main.py` 必须自己先把
   payload 收敛成必然合法的形状（`_clip()` / `_build_startup_check()`）。

### 兼容性

实测跑通 **websockets 12.0**（DGHub 自带版本）与 15.0.1（本机）：

```bash
PYTHONPATH=<websockets-12.0 解压目录> python -m pytest tests/ -q   # 299 passed
PYTHONPATH=<websockets-12.0 解压目录> python tools/e2e_check.py     # 全部通过
```

### 协议与偏移

共享内存布局、DGHub 消息 schema、各模块接口签名全部在
[`docs/CONTRACT.md`](docs/CONTRACT.md)。改任何跨模块的东西先改它。

---

## 许可

- 本仓库代码：MIT
- `vendor/scs-telemetry.dll`：MIT，来自 [truckermudgeon/scs-sdk-plugin](https://github.com/truckermudgeon/scs-sdk-plugin)
- DGHub 插件协议：遵循 DGHub 自身的条款
