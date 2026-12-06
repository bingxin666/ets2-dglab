"""生成 manifest.json 的 config_schema（方案合并成单 Tab，每个信号独立开关）。

一次性脚本：跑一次生成 manifest.json，之后手改文件即可。
保留在这里是为了让 schema 的来源可追溯、可复现。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _bool(key: str, label: str, default: bool = True, desc: str = "") -> dict:
    d = {"key": key, "type": "bool", "label": label, "default": default}
    if desc:
        d["description"] = desc
    return d


def _num(key, label, default, lo, hi, step, desc="") -> dict:
    d = {"key": key, "type": "number", "label": label, "default": default,
         "min": lo, "max": hi, "step": step}
    if desc:
        d["description"] = desc
    return d


def _pct(key, label, default, desc="") -> dict:
    d = {"key": key, "type": "percent", "label": label, "default": default}
    if desc:
        d["description"] = desc
    return d


def _dur(key, label, default, desc="") -> dict:
    d = {"key": key, "type": "duration", "label": label, "default": default}
    if desc:
        d["description"] = desc
    return d


BASIC = [
    {"key": "channel", "type": "channel", "label": "输出通道", "default": "both",
     "description": "A / B / 双通道。与 CS2 插件一致。"},
    _pct("idle_strength", "常驻强度", 0,
         "不驾驶时（不在任务 / 暂停 / 菜单）一律不出电。平时保持 0 即可。"),
    _bool("require_on_job", "只在任务中生效", True,
          "关掉后自由漫游也会电，不建议。"),
]

#: 方案 A 的每个可感知信号：key = 开关字段名
SCHEME_A_SIGNALS = [
    ("a_crash", "碰撞", True,
     "纵向冲击超过阈值时电一下，撞得越狠越强。"),
    ("a_crash_after", "碰撞余震", True,
     "撞完 3 秒内给一个渐弱的尾包，模拟车身还在震。"),
    ("a_rollover", "翻车 / 侧倾", True,
     "横向冲击大且轮子离地时，直接给到单次上限。"),
    ("a_airborne", "冲出路面", True,
     "轮子不着地但速度还不低时触发。"),
    ("a_overspeed", "超速（相对限速）", True,
     "超过当前路段限速时持续电。注意：ETS2 1.62 的限速遥测实测恒为 0，"
     "这项通常不生效，请优先用下面的「绝对速度阈值」。"),
    ("a_abs_speed", "绝对速度阈值", True,
     "不看限速，只要开过某个速度就电。不依赖任何缺失数据，推荐主力使用。"),
    ("a_fined", "罚款", True,
     "被拍照罚款时按金额映射强度。"),
    ("a_cargo_damage", "货损增加", True,
     "货物损坏增量越大电得越强，含挂车货损。"),
    ("a_job_cancelled", "任务取消", True,
     "任务被取消时给一记重的。"),
]

#: 方案 D 的每个可感知信号：key -> (开关, [(权重字段, 权重标签, 默认权重), ...])
SCHEME_D_SIGNALS = [
    ("d_engine", "发动机磨损", [("w_engine", "发动机权重", 25.0)]),
    ("d_transmission", "变速箱磨损", [("w_transmission", "变速箱权重", 15.0)]),
    ("d_chassis", "底盘磨损", [("w_chassis", "底盘权重", 10.0)]),
    ("d_wheels", "轮胎磨损", [("w_wheels", "轮胎权重", 12.0)]),
    # 货损开关同时管「本车货损」和「挂车货损」，两个权重都可单独调
    ("d_cargo", "货损 / 挂车货损",
     [("w_cargo", "本车货损权重", 15.0), ("w_trailer_cargo", "挂车货损权重", 20.0)]),
    ("d_brake_heat", "刹车过热", [("w_brake_heat", "刹车过热权重", 9.0)]),
    ("d_air_pressure", "气压不足", [("w_air_pressure", "气压不足权重", 8.0)]),
    ("d_fuel", "缺油", [("w_fuel", "缺油权重", 5.0)]),
    ("d_wheels_off", "轮子离地", [("w_wheels_off", "轮子离地权重", 20.0)]),
]

PRESETS = [
    {"key": "preset_impact", "type": "preset", "label": "冲击波形", "default": "",
     "description": "碰撞/翻车/超速/罚款用。列表由 DGHub 自动填。"},
    {"key": "preset_sustained", "type": "preset", "label": "持续波形", "default": "",
     "description": "货损类用。"},
    {"key": "preset_soft", "type": "preset", "label": "轻柔波形", "default": "",
     "description": "余震/尾包用。"},
]

SAFETY = [
    _pct("max_delta_pct", "单次电击上限", 40,
         "撞车/翻车这类「瞬间一下」最多加多少。这是安全红线。"),
    _pct("max_sustain_pct", "持续强度上限", 100,
         "速度/磨损这类持续状态最多到多少。与上面的「单次电击上限」各自独立 —— "
         "早期两者共用一个值，导致持续强度也被压在 40%，车速再高设备也只有 80/200，"
         "几乎感觉不到。"),
    _dur("min_interval_s", "最短触发间隔", 0.8,
         "两次电击之间至少隔这么久，防止连续刷。"),
    _dur("base_throttle_s", "持续强度刷新间隔", 2.0,
         "方案D 的持续强度最快多久更新一次。"),
]


def build_schema() -> list[dict]:
    # --- 一个「电击方案」section：先总开关，再逐信号，最后各自参数 ---
    scheme_fields: list[dict] = [
        {"key": "a_enabled", "type": "bool", "label": "启用事故方案（A）",
         "default": True, "description": "关掉则完全不响应对事故类事件。"},
    ]
    scheme_fields += [_bool(k, f"  └ {label}", d, desc) for k, label, d, desc in
                      SCHEME_A_SIGNALS]

    scheme_fields += [{"key": "d_enabled", "type": "bool", "label": "启用损伤方案（D）",
                       "default": True,
                       "description": "关掉则持续强度恒为「常驻强度」。"}]
    for key, label, _weights in SCHEME_D_SIGNALS:
        scheme_fields.append(_bool(key, f"  └ {label}", True))

    # 各信号参数
    scheme_fields += [
        _num("crash_threshold", "碰撞阈值（m/s²）", 8.0, 3.0, 30.0, 0.5,
             "纵向冲击超过它就算碰撞。越小越灵敏。"),
        _pct("crash_max_delta", "最猛碰撞强度", 35),
        _num("lateral_threshold", "翻车阈值（m/s²）", 5.0, 2.0, 20.0, 0.5,
             "横向冲击超过它，且着地轮 ≤4，才算翻车。"),
        _num("overspeed_tolerance_kmh", "超速容差（km/h）", 0.5, 0.0, 20.0, 0.1,
             "超限速多少才算超速。0 = 超一点点就触发。"),
        _num("abs_speed_slow_kmh", "速度阈值（开始）", 90.0, 20.0, 250.0, 5.0,
             "超过这个车速开始电。默认 90 km/h —— 超过就电，你可以按自己习惯改。"),
        _num("abs_speed_fast_kmh", "速度阈值（满档）", 130.0, 20.0, 250.0, 5.0,
             "到这个车速达到最大强度，中间线性过渡。默认 130 km/h。"),
        _pct("abs_speed_min_pct", "刚超速时的强度", 10),
        _pct("abs_speed_max_pct", "满档强度", 30),
        _pct("overspeed_fallback_kmh", "限速缺失时的假定限速", 0,
             "重要：ETS2 的限速遥测只在游戏选项「Route Advisor speed limit」"
             "开启时才有值（官方 SDK 明确注明）。关着的话读出来恒为 0，"
             "超速功能就完全失效。若你的路线顾问不显示限速，把这里设成"
             "你常跑的限速（如 80 或 90），插件会在读不到限速时用它兜底。"
             "设 0 = 不兜底（推荐先设 0，确认限速能读到再说）。"),
        _dur("overspeed_hold_s", "超速持续时长", 2.0, "超这么久才触发，防抖。"),
        _pct("fine_delta_small", "小额罚款强度", 15),
        _pct("fine_delta_large", "大额罚款强度", 45),
        _num("fine_amount_scale", "罚款满档金额", 2000, 100, 100000, 100),
        _pct("cargo_damage_scale", "货损最大强度", 25,
             "每 1% 货损 → +1%，封顶这个值。"),
        _num("damage_weight", "损伤总权重", 0.6, 0.0, 1.0, 0.05,
             "损伤对持续强度的总体缩放。0 = 完全不计损伤。"),
        _num("damage_speed_floor", "静止衰减系数", 0.3, 0.0, 1.0, 0.05,
             "停车时损伤强度衰减到这个比例。"),
    ]
    # 各信号权重
    for _key, label, weights in SCHEME_D_SIGNALS:
        for wkey, wlabel, wdef in weights:
            scheme_fields.append(
                _num(wkey, f"  └ {wlabel}", wdef, 0.0, 100.0, 1.0,
                     f"{label} 的贡献。0 = 等同于关掉该信号。")
            )

    return [
        {"section": "基础", "fields": BASIC},
        {"section": "电击方案", "fields": scheme_fields},
        {"section": "波形", "fields": PRESETS},
        {"section": "安全", "fields": SAFETY},
    ]


def main() -> None:
    path = ROOT / "plugin" / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["config_schema"] = build_schema()
    manifest["description"] = (
        "把《Euro Truck Simulator 2》遥测接进郊狼。"
        "事故与损伤信号合并在一个方案页，每个信号都能单独开关；"
        "碰撞/翻车/超速/罚款/货损触发瞬时电击，磨损与货损驱动持续强度。"
    )
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    n = sum(len(s["fields"]) for s in manifest["config_schema"])
    print(f"已写入 {path}")
    print(f"section 数：{len(manifest['config_schema'])}，字段数：{n}")


if __name__ == "__main__":
    main()
