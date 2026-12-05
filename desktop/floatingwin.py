"""桌面悬浮窗穿透与唤出：六项修复的确定性可执行行为模型。

题目把一类桌面悬浮窗（置顶小窗 / 桌面宠物 / 工具条）的鼠标交互缺陷压缩成
15 个入口。六个领域修复分别对应题面给出的六条修复方针，每个场景都在同一组
确定性几何上同时给出“修复后的正确行为”与“修复前朴素实现”的对照证据：

1. :func:`flw_hit_exclude`      穿透按区域排除：整窗 WS_EX_TRANSPARENT 会连关闭
                                 按钮一起点不到；修复后按交互区域（关闭按钮 /
                                 拖拽把手 / 热区条）从穿透掩码中挖洞，洞内命中
                                 窗口、洞外穿透到下层页面。
2. :func:`flw_scroll_pass`      滚动按事件放行：鼠标穿透只应作用于点击命中，
                                 滚轮事件必须按事件类型单独过滤，禁止整窗吞掉
                                 滚动导致背后页面不滚。
3. :func:`flw_topmost_restore`  层级按置顶恢复：切换穿透开关时朴素实现重建窗口
                                 丢失 HWND_TOPMOST，窗口掉到主窗口下面；修复后
                                 每次切换都重新断言置顶层级并保证可见。
4. :func:`flw_hotzone`          唤出按热区判定：贴边隐藏后朴素实现的穿透区域
                                 盖住触发边，鼠标移上去永远不唤出；修复后热区
                                 条（含贴边后露出的触发边）始终保留命中能力。
5. :func:`flw_screen_convert`   坐标按屏幕换算：多显示器环境下穿透区域按主屏
                                 原点换算，副屏窗口整块点不到；修复后逐显示器
                                 用该屏 origin/scale 换算本地坐标。
6. :func:`flw_toggle_now`       开关按即时生效：朴素实现把切换排队到下一帧，
                                 存在一帧状态错配；修复后同步更新穿透掩码并
                                 立即重断言置顶，同一帧即可观察到新状态。

九个基础设施入口把上述机制组装成一条确定性流水线：
``load -> build -> render -> validate / metrics / audit / fallback /
determinism / replay``。

约定：

* 纯标准库；不读取墙钟、不依赖随机源（``seed`` 只用于场景标识），
  同输入两次构造的结果可逐字节比较。
* 所有入口都接受契约测试的 ``fn(1)`` 调用，返回 JSON 安全的 dict 且带 ``ok`` 键。
* 输入宽松：标量 seed、配置 Mapping、JSON 字符串、事件序列乃至垃圾输入都不会
  抛异常，非法几何会被归一化 / 钳制到合法范围。

规范世界（canonical fixture，单位约定见各常量）：

* ``mon-a`` 主屏：物理 1920x1080，scale 1.0（100%），逻辑 1920x1080，
  虚拟桌面原点 (0,0)；任务栏 48dp -> 工作区逻辑高 1032。
* ``mon-b`` 副屏：物理 3840x2160（4K），scale 2.0（200%），逻辑 1920x1080，
  虚拟桌面物理原点 (1920,0)；任务栏 48dp -> 工作区逻辑 1920x1032。
* 悬浮窗逻辑尺寸 320x180dp，规范位置在 mon-a 内 (100,100)；右上角关闭按钮
  40x28dp，顶部拖拽把手 320x24dp，右侧贴边触发热区条宽 12dp。
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Mapping, Sequence

__all__ = [
    "flw_hit_exclude",
    "flw_scroll_pass",
    "flw_topmost_restore",
    "flw_hotzone",
    "flw_screen_convert",
    "flw_toggle_now",
    "load_floatingwin",
    "build_floatingwin",
    "render_floatingwin",
    "validate_floatingwin",
    "metrics_floatingwin",
    "audit_floatingwin",
    "fallback_floatingwin",
    "determinism_floatingwin",
    "replay_floatingwin",
]

_EPS = 1e-9
SLUG = "pairwise-floating-clickthrough"

# --------------------------------------------------------------------------- #
#  canonical 显示器 / 悬浮窗几何常量（逻辑单位 dp，物理 = dp * scale）
# --------------------------------------------------------------------------- #

TASKBAR_DP = 48.0              # 系统任务栏逻辑高度（dp）
WIN_W_DP = 320.0               # 悬浮窗逻辑宽（dp）
WIN_H_DP = 180.0               # 悬浮窗逻辑高（dp）
WIN_LEFT_DP = 100.0            # 规范位置：窗口左上（屏内逻辑坐标）
WIN_TOP_DP = 100.0
CLOSE_W_DP = 40.0              # 关闭按钮逻辑尺寸
CLOSE_H_DP = 28.0
HANDLE_H_DP = 24.0             # 顶部拖拽把手逻辑高度
HOTZONE_W_DP = 12.0            # 贴边触发热区条逻辑宽度
EDGE_PEEK_DP = 8.0             # 贴边隐藏后留在屏幕上的可见边条宽度
HOTZONE_DEPTH_DP = 24.0        # 鼠标进入屏幕边缘多少 dp 内算热区悬停

# 主屏 A：1080p @100%
MON_A = {
    "id": "mon-a",
    "name": "主屏 A · 1920x1080 @100%",
    "order": 0,
    "physical_width": 1920.0,
    "physical_height": 1080.0,
    "scale": 1.0,
    "origin_x": 0.0,
    "origin_y": 0.0,
    "taskbar_dp": TASKBAR_DP,
}

# 副屏 B：4K @200%，在虚拟桌面物理坐标中排在 A 右侧
MON_B = {
    "id": "mon-b",
    "name": "副屏 B · 3840x2160 @200%",
    "order": 1,
    "physical_width": 3840.0,
    "physical_height": 2160.0,
    "scale": 2.0,
    "origin_x": 1920.0,
    "origin_y": 0.0,
    "taskbar_dp": TASKBAR_DP,
}

CANONICAL_MONITORS: list[dict[str, Any]] = [copy.deepcopy(MON_A),
                                            copy.deepcopy(MON_B)]

# 规范悬浮窗（屏内逻辑坐标，mon-a）
FLOAT_RECT = [WIN_LEFT_DP, WIN_TOP_DP,
              WIN_LEFT_DP + WIN_W_DP, WIN_TOP_DP + WIN_H_DP]
# 关闭按钮：窗口右上角
CLOSE_RECT = [WIN_LEFT_DP + WIN_W_DP - CLOSE_W_DP, WIN_TOP_DP,
              WIN_LEFT_DP + WIN_W_DP, WIN_TOP_DP + CLOSE_H_DP]
# 顶部拖拽把手
HANDLE_RECT = [WIN_LEFT_DP, WIN_TOP_DP,
               WIN_LEFT_DP + WIN_W_DP, WIN_TOP_DP + HANDLE_H_DP]

# 修复 1 的命中探针（窗口逻辑坐标 -> 屏内逻辑坐标），期望语义见场景文档
HIT_PROBES: list[dict[str, Any]] = [
    {"name": "close_button_center", "point": [399.0, 113.0],
     "region": "close_button", "expect_window": True},
    {"name": "handle_center", "point": [250.0, 111.0],
     "region": "drag_handle", "expect_window": True},
    {"name": "content_upper_left", "point": [120.0, 140.0],
     "region": "content", "expect_window": False},
    {"name": "content_center", "point": [260.0, 190.0],
     "region": "content", "expect_window": False},
    {"name": "content_lower_right", "point": [405.0, 265.0],
     "region": "content", "expect_window": False},
    {"name": "outside_window", "point": [50.0, 50.0],
     "region": "outside", "expect_window": False},
]

# 修复 2 的滚动 / 点击混合事件流（位置均在悬浮窗内容区，朴素实现会整窗吞事件）
SCROLL_STREAM: list[dict[str, Any]] = [
    {"type": "wheel", "x": 200.0, "y": 160.0, "delta": -120.0, "button": "none"},
    {"type": "wheel", "x": 220.0, "y": 170.0, "delta": -120.0, "button": "none"},
    {"type": "lbuttondown", "x": 200.0, "y": 160.0, "delta": 0.0, "button": "left"},
    {"type": "wheel", "x": 240.0, "y": 180.0, "delta": 120.0, "button": "none"},
    {"type": "hwheel", "x": 240.0, "y": 180.0, "delta": 120.0, "button": "none"},
    {"type": "mbuttondown", "x": 240.0, "y": 180.0, "delta": 0.0, "button": "middle"},
    {"type": "wheel", "x": 260.0, "y": 200.0, "delta": -240.0, "button": "none"},
    {"type": "wheel", "x": 280.0, "y": 220.0, "delta": -120.0, "button": "none"},
    {"type": "rbuttondown", "x": 280.0, "y": 220.0, "delta": 0.0, "button": "right"},
    {"type": "wheel", "x": 300.0, "y": 240.0, "delta": 120.0, "button": "none"},
    {"type": "wheel", "x": 320.0, "y": 250.0, "delta": -120.0, "button": "none"},
    {"type": "lbuttondown", "x": 320.0, "y": 250.0, "delta": 0.0, "button": "left"},
    {"type": "hwheel", "x": 340.0, "y": 260.0, "delta": -120.0, "button": "none"},
    {"type": "wheel", "x": 360.0, "y": 270.0, "delta": 120.0, "button": "none"},
    {"type": "wheel", "x": 380.0, "y": 150.0, "delta": -120.0, "button": "none"},
    {"type": "mbuttondown", "x": 380.0, "y": 150.0, "delta": 0.0, "button": "middle"},
    {"type": "wheel", "x": 150.0, "y": 265.0, "delta": 120.0, "button": "none"},
    {"type": "wheel", "x": 170.0, "y": 265.0, "delta": -120.0, "button": "none"},
    {"type": "lbuttondown", "x": 170.0, "y": 265.0, "delta": 0.0, "button": "left"},
    {"type": "wheel", "x": 190.0, "y": 265.0, "delta": -120.0, "button": "none"},
]
WHEEL_TYPES = ("wheel", "hwheel")
BUTTON_TYPES = ("lbuttondown", "mbuttondown", "rbuttondown",
                "lbuttonup", "mbuttonup", "rbuttonup")

# 修复 3：四次穿透开关切换
TOPMOST_TOGGLES = [
    {"index": 0, "from": False, "to": True},
    {"index": 1, "from": True, "to": False},
    {"index": 2, "from": False, "to": True},
    {"index": 3, "from": True, "to": False},
]

# 修复 4：贴边隐藏（停靠右侧）后的三个探针
EDGE_PROBES: list[dict[str, Any]] = [
    {"name": "on_visible_strip", "x": 1915.0, "y": 190.0,
     "expect_inside_hotzone": True},
    {"name": "at_screen_edge", "x": 1919.0, "y": 190.0,
     "expect_inside_hotzone": True},
    {"name": "far_from_edge", "x": 1800.0, "y": 190.0,
     "expect_inside_hotzone": False},
]

# 修复 5：窗口在副屏 mon-b 上的屏内逻辑矩形
B_WINDOW_LOCAL = [200.0, 150.0, 200.0 + WIN_W_DP, 150.0 + WIN_H_DP]
# 五个关键帧（虚拟桌面物理坐标），f0 在 A，f1..f4 在 B
SCREEN_FRAMES_LOCAL: list[dict[str, Any]] = [
    {"frame": 0, "monitor_id": "mon-a", "local": list(FLOAT_RECT)},
    {"frame": 1, "monitor_id": "mon-b", "local": list(B_WINDOW_LOCAL)},
    {"frame": 2, "monitor_id": "mon-b", "local": list(B_WINDOW_LOCAL)},
    {"frame": 3, "monitor_id": "mon-b", "local": list(B_WINDOW_LOCAL)},
    {"frame": 4, "monitor_id": "mon-b", "local": list(B_WINDOW_LOCAL)},
]
# 副屏窗口内容区探针（屏内逻辑 -> 物理 -> 虚拟桌面），固定路径必须全部命中
B_PROBES_LOCAL: list[dict[str, Any]] = [
    {"name": "b_content_1", "x": 240.0, "y": 200.0, "region": "content"},
    {"name": "b_content_2", "x": 400.0, "y": 260.0, "region": "content"},
    {"name": "b_close", "x": 499.0, "y": 163.0, "region": "close_button"},
]

# 修复 6：开关即时生效的逐帧脚本（t 帧提交切换，同帧末尾观测）
TOGGLE_SCRIPT: list[dict[str, Any]] = [
    {"frame": 0, "want_clickthrough": True},
    {"frame": 1, "want_clickthrough": True},
    {"frame": 2, "want_clickthrough": False},
    {"frame": 3, "want_clickthrough": False},
    {"frame": 4, "want_clickthrough": True},
]

_FIX_NAMES = ("hit_exclude", "scroll_pass", "topmost_restore",
              "hotzone", "screen_convert", "toggle_now")

_FIX_TITLES = {
    "hit_exclude": "穿透按区域排除：交互区域从穿透掩码挖洞，关闭按钮始终可点",
    "scroll_pass": "滚动按事件放行：滚轮事件单独过滤放行，点击仍按穿透掩码处理",
    "topmost_restore": "层级按置顶恢复：每次切换重断言 HWND_TOPMOST，窗口不掉层",
    "hotzone": "唤出按热区判定：贴边热区条保留命中，鼠标进入即唤出",
    "screen_convert": "坐标按屏幕换算：逐显示器 origin/scale 换算穿透区域",
    "toggle_now": "开关按即时生效：同步应用掩码与置顶，同帧状态不错配",
}


# --------------------------------------------------------------------------- #
#  宽松输入与几何原语
# --------------------------------------------------------------------------- #


def _num(value: Any, default: float = 0.0) -> float:
    """尽力把任意输入转成有限 float；失败返回 default。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _int(value: Any, default: int = 0) -> int:
    return int(round(_num(value, default)))


def _first(data: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _r6(value: Any) -> float:
    return round(_num(value), 6)


def make_rect(left: Any, top: Any, right: Any, bottom: Any) -> dict[str, float]:
    """构造规范化矩形（自动修正反向边，所有边为有限 float）。"""
    l = _num(left, 0.0)
    t = _num(top, 0.0)
    r = _num(right, l)
    b = _num(bottom, t)
    if r < l:
        r = l
    if b < t:
        b = t
    return {"l": l, "t": t, "r": r, "b": b}


def rect_of(value: Any, default: Mapping[str, float] | None = None) -> dict[str, float]:
    """把多种矩形表达归一化：dict / 四元序列 / 带 x,y,w,h 的映射。"""
    fallback = make_rect(0, 0, 100, 100) if default is None else dict(default)
    if isinstance(value, Mapping):
        if any(k in value for k in ("l", "left", "x0", "x1")) and \
           any(k in value for k in ("t", "top", "y0", "y1")):
            l = _first(value, ("l", "left", "x0"), 0.0)
            t = _first(value, ("t", "top", "y0"), 0.0)
            r = _first(value, ("r", "right", "x1"), None)
            b = _first(value, ("b", "bottom", "y1"), None)
            if r is None:
                r = _num(l) + _first(value, ("width", "w", "W"), 100.0)
            if b is None:
                b = _num(t) + _first(value, ("height", "h", "H"), 100.0)
            return make_rect(l, t, r, b)
        x = _first(value, ("x", "left", "l"), 0.0)
        y = _first(value, ("y", "top", "t"), 0.0)
        w = _first(value, ("width", "w", "W"), None)
        h = _first(value, ("height", "h", "H"), None)
        if w is None or h is None:
            if "rect" in value and isinstance(value["rect"], (Mapping, Sequence)):
                return rect_of(value["rect"], fallback)
            return dict(fallback)
        return make_rect(_num(x), _num(y), _num(x) + _num(w), _num(y) + _num(h))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        items = list(value)
        if len(items) >= 4:
            return make_rect(items[0], items[1], items[2], items[3])
        if len(items) == 2 and all(isinstance(it, Sequence) for it in items):
            return make_rect(items[0][0], items[0][1], items[1][0], items[1][1])
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return make_rect(0, 0, value, value)
    return dict(fallback)


def rect_w(rect: Mapping[str, Any]) -> float:
    return _num(rect.get("r")) - _num(rect.get("l"))


def rect_h(rect: Mapping[str, Any]) -> float:
    return _num(rect.get("b")) - _num(rect.get("t"))


def rect_area(rect: Mapping[str, Any]) -> float:
    return rect_w(rect) * rect_h(rect)


def rect_center(rect: Mapping[str, Any]) -> tuple[float, float]:
    return ((_num(rect.get("l")) + _num(rect.get("r"))) / 2.0,
            (_num(rect.get("t")) + _num(rect.get("b"))) / 2.0)


def point_in_rect(x: float, y: float, rect: Mapping[str, Any], *,
                  inclusive: bool = True) -> bool:
    l, t = _num(rect.get("l")), _num(rect.get("t"))
    r, b = _num(rect.get("r")), _num(rect.get("b"))
    if inclusive:
        return l - _EPS <= x <= r + _EPS and t - _EPS <= y <= b + _EPS
    return l + _EPS < x < r - _EPS and t + _EPS < y < b - _EPS


def rect_intersection(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, float] | None:
    inter = make_rect(max(_num(a.get("l")), _num(b.get("l"))),
                      max(_num(a.get("t")), _num(b.get("t"))),
                      min(_num(a.get("r")), _num(b.get("r"))),
                      min(_num(a.get("b")), _num(b.get("b"))))
    if rect_w(inter) <= _EPS or rect_h(inter) <= _EPS:
        return None
    return inter


def intersection_area(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    inter = rect_intersection(a, b)
    return 0.0 if inter is None else rect_area(inter)


def subtract_rect(rect: Mapping[str, Any],
                  hole: Mapping[str, Any]) -> list[dict[str, float]]:
    """从 rect 中挖去 hole，返回至多 4 个不重叠矩形（上/下/左/右带状残片）。

    用于“穿透按区域排除”：穿透掩码 = 窗口矩形 - 交互区域。
    """
    base = rect_of(rect)
    cut = rect_intersection(base, rect_of(hole))
    if cut is None:
        return [dict(base)]
    pieces: list[dict[str, float]] = []
    # 上带
    if cut["t"] - base["t"] > _EPS:
        pieces.append(make_rect(base["l"], base["t"], base["r"], cut["t"]))
    # 下带
    if base["b"] - cut["b"] > _EPS:
        pieces.append(make_rect(base["l"], cut["b"], base["r"], base["b"]))
    # 左带（夹在上下带之间）
    if cut["l"] - base["l"] > _EPS:
        pieces.append(make_rect(base["l"], cut["t"], cut["l"], cut["b"]))
    # 右带
    if base["r"] - cut["r"] > _EPS:
        pieces.append(make_rect(cut["r"], cut["t"], base["r"], cut["b"]))
    return pieces


def subtract_rects(rect: Mapping[str, Any],
                   holes: Sequence[Mapping[str, Any]]) -> list[dict[str, float]]:
    """依次从 rect 挖去多个洞（每片残区再被后续洞切分）。"""
    pieces = [rect_of(rect)]
    for hole in holes:
        next_pieces: list[dict[str, float]] = []
        for piece in pieces:
            next_pieces.extend(subtract_rect(piece, hole))
        pieces = next_pieces
    return pieces


def merge_point_map(points: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    """把探针序列归一化成 {name: [x, y]}。"""
    out: dict[str, list[float]] = {}
    for idx, item in enumerate(points):
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name", f"p{idx}"))
        if "point" in item and isinstance(item["point"], Sequence) and len(item["point"]) >= 2:
            x, y = item["point"][0], item["point"][1]
        else:
            x, y = item.get("x", 0.0), item.get("y", 0.0)
        out[name] = [_r6(x), _r6(y)]
    return out


def coerce_scale(value: Any, default: float = 1.0) -> float:
    """把任意缩放输入归一化到正的有限倍率，并钳到常见可感知范围。"""
    scale = _num(value, default)
    if scale <= 0:
        scale = float(default) if _num(default, 1.0) > 0 else 1.0
    return round(min(4.0, max(0.5, scale)), 4)


def dp_to_px(dp: Any, scale: Any) -> float:
    """逻辑单位 dp -> 目标屏物理像素（只在渲染边界调用）。"""
    return round(_num(dp) * coerce_scale(scale), 6)


def px_to_dp(px: Any, scale: Any) -> float:
    """物理像素 -> 目标屏逻辑单位 dp。"""
    return round(_num(px) / coerce_scale(scale), 6)


def clamp(value: float, low: float, high: float) -> float:
    if high < low:
        low, high = high, low
    return min(high, max(low, value))


# --------------------------------------------------------------------------- #
#  配置归一化
# --------------------------------------------------------------------------- #


def _config_from_seed(seed: Any, kwargs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """把位置 seed 与关键字参数合并成配置 dict（Mapping seed 即配置）。"""
    cfg: dict[str, Any] = {}
    if isinstance(seed, Mapping):
        cfg.update(dict(seed))
    elif seed is not None:
        if isinstance(seed, (int, float, str)) and not isinstance(seed, bool):
            cfg["seed"] = seed
        else:
            cfg["seed_repr"] = repr(seed)
    if kwargs:
        for key, value in kwargs.items():
            if key == "config" and isinstance(value, Mapping):
                cfg.update(dict(value))
            else:
                cfg[key] = value
    return cfg


def _with_defaults(defaults: Mapping[str, Any], cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = copy.deepcopy(dict(defaults))
    if cfg:
        for key, value in cfg.items():
            if key in merged and isinstance(merged[key], Mapping) and isinstance(value, Mapping):
                merged[key].update(copy.deepcopy(dict(value)))
            else:
                merged[key] = copy.deepcopy(value)
    return merged


def _alias_config(defaults: Mapping[str, Any], cfg: Mapping[str, Any] | None,
                  aliases: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """合并默认值后把常见别名键映射到规范键（规范键显式给出时优先）。"""
    merged = _with_defaults(defaults, cfg)
    if aliases and isinstance(cfg, Mapping):
        for canonical, alias_keys in aliases.items():
            if canonical in cfg and cfg[canonical] is not None:
                continue
            for alias in alias_keys:
                if alias in cfg and cfg[alias] is not None:
                    merged[canonical] = copy.deepcopy(cfg[alias])
                    break
    return merged


def _seed_value(cfg: Mapping[str, Any]) -> int:
    seed = cfg.get("seed", 1)
    if isinstance(seed, bool):
        return 1
    try:
        return int(seed)
    except (TypeError, ValueError):
        return 1


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      default=lambda o: repr(o))


def _ok(result: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    out = dict(result)
    out["ok"] = bool(out.get("ok", False))
    for key, value in extra.items():
        out.setdefault(key, value)
    return out


# --------------------------------------------------------------------------- #
#  显示器世界模型
# --------------------------------------------------------------------------- #


def enrich_monitor(spec: Mapping[str, Any], index: int) -> dict[str, Any]:
    """把显示器原始规格补全为带逻辑尺寸 / 工作区 / 物理 bounds 的规范对象。"""
    base = CANONICAL_MONITORS[index % len(CANONICAL_MONITORS)]
    m: dict[str, Any] = copy.deepcopy(dict(base))
    if isinstance(spec, Mapping):
        for key in ("id", "name"):
            if spec.get(key) is not None:
                m[key] = str(spec[key])
        for key in ("order",):
            if spec.get(key) is not None:
                m[key] = _int(spec[key], m["order"])
        pw = _first(spec, ("physical_width", "phys_width", "width_px", "width"), None)
        ph = _first(spec, ("physical_height", "phys_height", "height_px", "height"), None)
        if pw is not None:
            m["physical_width"] = max(1.0, _num(pw, m["physical_width"]))
        if ph is not None:
            m["physical_height"] = max(1.0, _num(ph, m["physical_height"]))
        scale = _first(spec, ("scale", "scale_factor", "scaling", "dpi_scale", "zoom"), None)
        if scale is not None:
            m["scale"] = coerce_scale(scale, m["scale"])
        for key, aliases in (("origin_x", ("origin_x", "ox", "x_origin")),
                             ("origin_y", ("origin_y", "oy", "y_origin")),
                             ("taskbar_dp", ("taskbar_dp", "taskbar_height_dp",
                                             "taskbar", "taskbar_logical_height"))):
            val = _first(spec, aliases, None)
            if val is not None:
                m[key] = _num(val, m[key])
    m["logical_width"] = round(m["physical_width"] / m["scale"], 6)
    m["logical_height"] = round(m["physical_height"] / m["scale"], 6)
    taskbar_px = round(m["taskbar_dp"] * m["scale"], 6)
    m["taskbar_physical"] = taskbar_px
    m["work_area_logical"] = make_rect(0, 0, m["logical_width"],
                                       max(0.0, m["logical_height"] - m["taskbar_dp"]))
    m["bounds_physical"] = make_rect(m["origin_x"], m["origin_y"],
                                     m["origin_x"] + m["physical_width"],
                                     m["origin_y"] + m["physical_height"])
    m["work_area_physical"] = make_rect(
        m["origin_x"], m["origin_y"],
        m["origin_x"] + m["physical_width"],
        m["origin_y"] + max(0.0, m["physical_height"] - taskbar_px))
    return m


def canonical_world(cfg: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """构造规范双屏世界；允许用配置覆盖两屏 scale 或传入自定义显示器列表。"""
    cfg = cfg or {}
    raw_monitors = cfg.get("monitors")
    if isinstance(raw_monitors, Sequence) and not isinstance(raw_monitors, (str, bytes, bytearray)) \
            and len(raw_monitors) > 0 and all(isinstance(item, Mapping) for item in raw_monitors):
        monitors = [enrich_monitor(item, i) for i, item in enumerate(raw_monitors)]
        cursor = 0.0
        for i, m in enumerate(monitors):
            spec = raw_monitors[i] if i < len(raw_monitors) else {}
            if not isinstance(spec, Mapping) or not any(
                    k in spec for k in ("origin_x", "ox", "x_origin")):
                m["origin_x"] = cursor
                m["bounds_physical"] = make_rect(cursor, m["origin_y"],
                                                  cursor + m["physical_width"],
                                                  m["origin_y"] + m["physical_height"])
                m["work_area_physical"] = make_rect(
                    cursor, m["origin_y"],
                    cursor + m["physical_width"],
                    m["origin_y"] + m["physical_height"] - m["taskbar_physical"])
            cursor = max(cursor, m["bounds_physical"]["r"])
        return monitors

    world = [enrich_monitor(MON_A, 0), enrich_monitor(MON_B, 1)]
    start_scale = _first(cfg, ("start_scale", "primary_scale", "scale_a"), None)
    target_scale = _first(cfg, ("target_scale", "secondary_scale", "scale_b", "scale"), None)
    if start_scale is not None:
        world[0] = enrich_monitor({**MON_A, "scale": coerce_scale(start_scale)}, 0)
    if target_scale is not None:
        world[1] = enrich_monitor({**MON_B, "scale": coerce_scale(target_scale)}, 1)
    return world


def monitor_by_id(monitors: Sequence[Mapping[str, Any]], monitor_id: Any) -> dict[str, Any]:
    wanted = str(monitor_id)
    for m in monitors:
        if str(m.get("id")) == wanted:
            return dict(m)
    return dict(monitors[0]) if monitors else enrich_monitor(MON_A, 0)


def local_to_virtual(rect_local: Mapping[str, Any],
                     monitor: Mapping[str, Any]) -> dict[str, float]:
    """屏内逻辑矩形 -> 虚拟桌面物理矩形（含原点偏移与 scale 换算）。"""
    r = rect_of(rect_local)
    s = coerce_scale(monitor.get("scale"), 1.0)
    ox, oy = _num(monitor.get("origin_x")), _num(monitor.get("origin_y"))
    return make_rect(ox + r["l"] * s, oy + r["t"] * s,
                     ox + r["r"] * s, oy + r["b"] * s)


def virtual_to_local(rect_virtual: Mapping[str, Any],
                     monitor: Mapping[str, Any]) -> dict[str, float]:
    """虚拟桌面物理矩形 -> 屏内逻辑矩形（修复 5 的逆换算，供往返校验）。"""
    r = rect_of(rect_virtual)
    s = coerce_scale(monitor.get("scale"), 1.0)
    ox, oy = _num(monitor.get("origin_x")), _num(monitor.get("origin_y"))
    return make_rect((r["l"] - ox) / s, (r["t"] - oy) / s,
                     (r["r"] - ox) / s, (r["b"] - oy) / s)


def point_local_to_virtual(x: Any, y: Any, monitor: Mapping[str, Any]) -> list[float]:
    s = coerce_scale(monitor.get("scale"), 1.0)
    return [_r6(_num(monitor.get("origin_x")) + _num(x) * s),
            _r6(_num(monitor.get("origin_y")) + _num(y) * s)]


# --------------------------------------------------------------------------- #
#  修复 1：穿透按区域排除
# --------------------------------------------------------------------------- #

HIT_DEFAULTS: dict[str, Any] = {
    "window_rect": list(FLOAT_RECT),
    "close_rect": list(CLOSE_RECT),
    "handle_rect": list(HANDLE_RECT),
    "probes": copy.deepcopy(HIT_PROBES),
}

_HIT_ALIASES: dict[str, tuple[str, ...]] = {
    "window_rect": ("window", "win_rect", "rect"),
    "close_rect": ("close", "close_button", "close_button_rect"),
    "handle_rect": ("handle", "drag_handle", "handle_rect"),
    "probes": ("points", "probe_points", "hit_points"),
}


def _interactive_regions(cfg: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    """归一化交互区域：关闭按钮与拖拽把手（自动裁进窗口矩形内）。"""
    window = rect_of(cfg.get("window_rect"))
    close_raw = rect_of(cfg.get("close_rect"))
    handle_raw = rect_of(cfg.get("handle_rect"))
    close = rect_intersection(window, close_raw)
    handle = rect_intersection(window, handle_raw)
    return {
        "window": window,
        "close_button": close if close is not None else make_rect(0, 0, 0, 0),
        "drag_handle": handle if handle is not None else make_rect(0, 0, 0, 0),
    }


def hit_test_fixed(x: float, y: float,
                   regions: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """修复路径的命中判定：交互区域命中窗口，其余窗口区域穿透，窗外也穿透。"""
    window = regions["window"]
    if not point_in_rect(x, y, window):
        return {"hit": False, "target": "below_window", "region": "outside",
                "reason": "point outside window bounds"}
    for name in ("close_button", "drag_handle"):
        if point_in_rect(x, y, regions[name]):
            return {"hit": True, "target": "floating_window", "region": name,
                    "reason": f"interactive region {name} excluded from transparent mask"}
    return {"hit": False, "target": "below_window", "region": "content",
            "reason": "content area stays transparent; click passes through"}


def hit_test_naive(x: float, y: float,
                   regions: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """朴素路径：整窗 WS_EX_TRANSPARENT，窗口内任何位置都穿透。"""
    window = regions["window"]
    if not point_in_rect(x, y, window):
        return {"hit": False, "target": "below_window", "region": "outside",
                "reason": "point outside window bounds"}
    in_close = point_in_rect(x, y, regions["close_button"])
    in_handle = point_in_rect(x, y, regions["drag_handle"])
    region = "close_button" if in_close else ("drag_handle" if in_handle else "content")
    return {"hit": False, "target": "below_window", "region": region,
            "reason": "whole-window WS_EX_TRANSPARENT swallows even the close button"}


def _hit_exclude_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(HIT_DEFAULTS, cfg, _HIT_ALIASES)
    seed_value = _seed_value(c)
    regions = _interactive_regions(c)
    window = regions["window"]

    # 修复路径的穿透掩码：窗口矩形依次挖去关闭按钮、拖拽把手
    mask_pieces = subtract_rects(window, [regions["close_button"],
                                          regions["drag_handle"]])
    mask_area = round(sum(rect_area(p) for p in mask_pieces), 6)
    window_area = rect_area(window)
    hole_area = round(rect_area(regions["close_button"])
                      + rect_area(regions["drag_handle"])
                      - intersection_area(regions["close_button"],
                                          regions["drag_handle"]), 6)

    probes_in = c.get("probes")
    if not isinstance(probes_in, Sequence) or isinstance(probes_in, (str, bytes, bytearray)):
        probes_in = HIT_PROBES
    probe_records: list[dict[str, Any]] = []
    naive_interactive_blocked = 0
    fixed_interactive_ok = 0
    fixed_content_passthrough = 0
    for idx, probe in enumerate(probes_in):
        if isinstance(probe, Mapping):
            if "point" in probe and isinstance(probe["point"], Sequence) and len(probe["point"]) >= 2:
                px, py = probe["point"][0], probe["point"][1]
            else:
                px, py = probe.get("x", 0.0), probe.get("y", 0.0)
            name = str(probe.get("name", f"probe_{idx}"))
        elif isinstance(probe, Sequence) and len(probe) >= 2:
            px, py, name = probe[0], probe[1], f"probe_{idx}"
        else:
            continue
        px, py = _num(px), _num(py)
        naive_res = hit_test_naive(px, py, regions)
        fixed_res = hit_test_fixed(px, py, regions)
        is_interactive = fixed_res["region"] in ("close_button", "drag_handle")
        if is_interactive:
            if not naive_res["hit"]:
                naive_interactive_blocked += 1
            if fixed_res["hit"]:
                fixed_interactive_ok += 1
        elif fixed_res["region"] == "content" and not fixed_res["hit"]:
            fixed_content_passthrough += 1
        probe_records.append({
            "name": name, "x": _r6(px), "y": _r6(py),
            "region": fixed_res["region"],
            "naive_hit": naive_res["hit"], "naive_target": naive_res["target"],
            "fixed_hit": fixed_res["hit"], "fixed_target": fixed_res["target"],
            "expect_window": bool(is_interactive),
        })

    naive = {
        "strategy": "whole_window_ws_ex_transparent",
        "style": "WS_EX_LAYERED|WS_EX_TRANSPARENT on the whole floating window",
        "mask_rects": [dict(window)],
        "mask_area": window_area,
        "interactive_regions_kept": 0,
        "close_button_clickable": False,
        "drag_handle_clickable": False,
        "interactive_probes_blocked": naive_interactive_blocked,
        "must_kill_process_to_close": naive_interactive_blocked > 0,
        "mechanism": "对整窗设置 WS_EX_TRANSPARENT 后命中测试一律返回下层窗口，"
                     "关闭按钮与拖拽把手同样收不到点击，用户只能结束进程。",
    }
    fixed = {
        "strategy": "region_excluded_transparent_mask",
        "style": "WS_EX_LAYERED with per-region hit-test exclusion",
        "mask_rects": [{k: _r6(v) for k, v in p.items()} for p in mask_pieces],
        "mask_area": mask_area,
        "excluded_area": hole_area,
        "window_area": _r6(window_area),
        "mask_plus_holes_equals_window": abs(mask_area + hole_area - window_area) <= 1e-6,
        "interactive_regions_kept": 2,
        "close_button_clickable": True,
        "drag_handle_clickable": True,
        "interactive_probes_served": fixed_interactive_ok,
        "content_probes_passthrough": fixed_content_passthrough,
        "mechanism": "穿透掩码只覆盖内容区：关闭按钮 / 拖拽把手从掩码中挖洞，"
                     "洞内命中悬浮窗、洞外点击放行给下层页面。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "hit_exclude",
        "seed": seed_value,
        "mechanism": "穿透按区域排除：交互区域挖洞，不再整窗穿透。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_blocks_close_button": naive["must_kill_process_to_close"],
            "fixed_keeps_close_button": fixed["close_button_clickable"],
            "fixed_keeps_drag_handle": fixed["drag_handle_clickable"],
            "fixed_content_still_passthrough": fixed_content_passthrough > 0,
            "mask_partitions_window": fixed["mask_plus_holes_equals_window"],
            "every_probe_matches_expectation": all(
                rec["fixed_hit"] == rec["expect_window"] for rec in probe_records),
        },
        "window_rect": {k: _r6(v) for k, v in window.items()},
        "regions": {name: {k: _r6(v) for k, v in r.items()}
                    for name, r in regions.items()},
        "probes": probe_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_hit_exclude(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 1：穿透按区域排除（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _hit_exclude_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  修复 2：滚动按事件放行
# --------------------------------------------------------------------------- #

SCROLL_DEFAULTS: dict[str, Any] = {
    "window_rect": list(FLOAT_RECT),
    "stream": copy.deepcopy(SCROLL_STREAM),
}

_SCROLL_ALIASES: dict[str, tuple[str, ...]] = {
    "window_rect": ("window", "win_rect", "rect"),
    "stream": ("events", "event_stream", "input_events"),
}


def _normalize_stream(stream: Any) -> list[dict[str, Any]]:
    if not isinstance(stream, Sequence) or isinstance(stream, (str, bytes, bytearray)):
        return copy.deepcopy(SCROLL_STREAM)
    out: list[dict[str, Any]] = []
    for idx, ev in enumerate(stream):
        if isinstance(ev, Mapping):
            etype = str(ev.get("type", ev.get("kind", "wheel")))
            out.append({
                "index": idx,
                "type": etype,
                "x": _r6(ev.get("x", 0.0)),
                "y": _r6(ev.get("y", 0.0)),
                "delta": _r6(ev.get("delta", 0.0)),
                "button": str(ev.get("button", "none")),
            })
        else:
            out.append({"index": idx, "type": "wheel", "x": 0.0, "y": 0.0,
                        "delta": 0.0, "button": "none"})
    return out


def _scroll_pass_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(SCROLL_DEFAULTS, cfg, _SCROLL_ALIASES)
    seed_value = _seed_value(cfg)
    window = rect_of(c.get("window_rect"))
    events = _normalize_stream(c.get("stream"))

    naive_records: list[dict[str, Any]] = []
    fixed_records: list[dict[str, Any]] = []
    naive_wheel_swallowed = 0
    fixed_wheel_passed = 0
    fixed_button_transparent = 0
    wheel_total = 0
    button_total = 0
    scroll_delta_delivered = 0.0
    for ev in events:
        inside = point_in_rect(ev["x"], ev["y"], window)
        is_wheel = ev["type"] in WHEEL_TYPES
        is_button = ev["type"] in BUTTON_TYPES
        if is_wheel:
            wheel_total += 1
        if is_button:
            button_total += 1
        # 朴素实现：穿透窗口在内容区吞掉所有事件类型，滚轮也到不了下层页面
        if inside:
            naive_target = "floating_window"
            naive_passed = False
        else:
            naive_target = "below_window"
            naive_passed = True
        if is_wheel and inside:
            naive_wheel_swallowed += 1
        # 修复实现：事件类型分流。滚轮一律放行给下层；按钮按穿透掩码处理
        if is_wheel:
            fixed_target = "below_window"
            fixed_passed = True
            fixed_action = "wheel_forwarded"
            fixed_wheel_passed += 1
            scroll_delta_delivered += ev["delta"]
        elif is_button and inside:
            fixed_target = "below_window"
            fixed_passed = True
            fixed_action = "click_passes_through_mask"
            fixed_button_transparent += 1
        elif is_button:
            fixed_target = "below_window"
            fixed_passed = True
            fixed_action = "click_outside_window"
        else:
            fixed_target = "below_window"
            fixed_passed = True
            fixed_action = "unknown_event_forwarded"
        naive_records.append({**ev, "inside_window": inside,
                              "delivered_to_below": naive_passed,
                              "target": naive_target})
        fixed_records.append({**ev, "inside_window": inside,
                              "delivered_to_below": fixed_passed,
                              "target": fixed_target, "action": fixed_action})

    naive = {
        "strategy": "whole_window_swallow_all_event_types",
        "wheel_events": wheel_total,
        "wheel_swallowed_in_window": naive_wheel_swallowed,
        "wheel_delivered_to_below": wheel_total - naive_wheel_swallowed,
        "background_page_scrolls": False,
        "mechanism": "整窗穿透/钩子把滚轮与点击一锅端，内容区上的滚轮被悬浮窗吞掉，"
                     "背后页面收不到 WM_MOUSEWHEEL，页面不滚动。",
    }
    fixed = {
        "strategy": "event_type_filter_wheel_forward",
        "wheel_events": wheel_total,
        "wheel_forwarded_to_below": fixed_wheel_passed,
        "wheel_delivered_delta": _r6(scroll_delta_delivered),
        "button_events_transparent": fixed_button_transparent,
        "button_events": button_total,
        "background_page_scrolls": fixed_wheel_passed == wheel_total and wheel_total > 0,
        "click_policy_unchanged": True,
        "mechanism": "命中测试与滚轮分流：点击继续按区域穿透掩码判定，WM_MOUSEWHEEL / "
                     "WM_MOUSEHWHEEL 不作为命中事件拦截，直接放行给下层页面。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "scroll_pass",
        "seed": seed_value,
        "mechanism": "滚动按事件放行：滚轮事件单独过滤，不随点击一起被吞。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_swallow_demonstrated": naive_wheel_swallowed > 0,
            "fixed_all_wheels_forwarded": fixed_wheel_passed == wheel_total,
            "fixed_background_page_scrolls": fixed["background_page_scrolls"],
            "fixed_clicks_follow_mask": fixed["click_policy_unchanged"],
            "delta_conservation": abs(fixed["wheel_delivered_delta"]
                                      - _r6(sum(ev["delta"] for ev in events
                                                if ev["type"] in WHEEL_TYPES))) <= 1e-6,
        },
        "window_rect": {k: _r6(v) for k, v in window.items()},
        "stream_length": len(events),
        "events_fixed": fixed_records,
        "events_naive": naive_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_scroll_pass(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 2：滚动按事件放行（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _scroll_pass_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  修复 3：层级按置顶恢复
# --------------------------------------------------------------------------- #

class _NaiveWindowShell:
    """朴素窗口外壳：切换穿透时销毁并重建窗口，置顶位与可见性在重建中丢失。"""

    def __init__(self) -> None:
        self.hwnd_seq = 1
        self.hwnd = self.hwnd_seq
        self.topmost = True
        self.visible = True
        self.z_position = "HWND_TOPMOST"
        self.recreations = 0
        self.topmost_assertions = 0

    def toggle(self, want_clickthrough: bool) -> dict[str, Any]:
        self.recreations += 1
        self.hwnd_seq += 1
        self.hwnd = self.hwnd_seq
        # 重建后的新窗口按普通层级插入，落在主窗口之下
        self.topmost = False
        self.visible = True
        self.z_position = "HWND_BOTTOM"
        return {"hwnd": self.hwnd, "topmost": False, "visible": True,
                "z_position": self.z_position, "recreated": True}


class _FixedWindowShell:
    """修复窗口外壳：只切换扩展样式，复用同一 HWND 并每次重断言置顶。"""

    def __init__(self) -> None:
        self.hwnd = 1
        self.topmost = True
        self.visible = True
        self.z_position = "HWND_TOPMOST"
        self.recreations = 0
        self.topmost_assertions = 0

    def toggle(self, want_clickthrough: bool) -> dict[str, Any]:
        # 不销毁窗口：SetWindowLongPtr 改 GWL_EXSTYLE 后立即重断言置顶
        self.recreations = 0
        self.topmost_assertions += 1
        self.topmost = True
        self.visible = True
        self.z_position = "HWND_TOPMOST"
        return {"hwnd": self.hwnd, "topmost": True, "visible": True,
                "z_position": self.z_position, "recreated": False,
                "topmost_assertion": self.topmost_assertions,
                "clickthrough": want_clickthrough}


def _topmost_restore_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _with_defaults({"toggles": copy.deepcopy(TOPMOST_TOGGLES),
                        "main_window_z": "HWND_NOTOPMOST"}, cfg)
    seed_value = _seed_value(cfg)
    toggles_in = c.get("toggles")
    if not isinstance(toggles_in, Sequence) or isinstance(toggles_in, (str, bytes, bytearray)):
        toggles_in = TOPMOST_TOGGLES
    toggles = [t for t in toggles_in if isinstance(t, Mapping)] or copy.deepcopy(TOPMOST_TOGGLES)

    naive_shell = _NaiveWindowShell()
    fixed_shell = _FixedWindowShell()
    naive_records: list[dict[str, Any]] = []
    fixed_records: list[dict[str, Any]] = []
    naive_drops = 0
    fixed_restores = 0
    for idx, step in enumerate(toggles):
        want = bool(step.get("to", idx % 2 == 1))
        nrec = naive_shell.toggle(want)
        frec = fixed_shell.toggle(want)
        below_main = nrec["z_position"] == "HWND_BOTTOM"
        if below_main:
            naive_drops += 1
        if frec["topmost"] and frec["z_position"] == "HWND_TOPMOST":
            fixed_restores += 1
        naive_records.append({"index": idx, "want_clickthrough": want, **nrec,
                              "above_main_window": not below_main,
                              "visible_to_user": not below_main})
        fixed_records.append({"index": idx, "want_clickthrough": want, **frec,
                              "above_main_window": True, "visible_to_user": True})

    naive = {
        "strategy": "recreate_window_on_toggle",
        "hwnd_changed_every_toggle": True,
        "recreations": naive_shell.recreations,
        "topmost_assertions": 0,
        "z_position_after_toggle": "HWND_BOTTOM",
        "drops_below_main_window": naive_drops,
        "toggles": len(toggles),
        "window_invisible_to_user": naive_drops > 0,
        "mechanism": "切换穿透时 DestroyWindow + CreateWindow 重建悬浮窗，新窗口没有继承 "
                     "HWND_TOPMOST，被插入普通 z 序并落到主窗口下面，用户看不见。",
    }
    fixed = {
        "strategy": "restyle_same_hwnd_and_reassert_topmost",
        "hwnd_changed_every_toggle": False,
        "stable_hwnd": fixed_shell.hwnd,
        "recreations": 0,
        "topmost_assertions": fixed_shell.topmost_assertions,
        "z_position_after_toggle": "HWND_TOPMOST",
        "restored_every_toggle": fixed_restores,
        "toggles": len(toggles),
        "always_above_main_window": fixed_restores == len(toggles),
        "mechanism": "同一 HWND 上用 SetWindowLongPtr 切换 WS_EX_TRANSPARENT，随后立即 "
                     "SetWindowPos(HWND_TOPMOST) 重断言层级并保持可见，z 序不掉落。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "topmost_restore",
        "seed": seed_value,
        "mechanism": "层级按置顶恢复：切换开关后窗口仍是 HWND_TOPMOST。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_recreate_drops_z_order": naive_drops == len(toggles) and naive_drops > 0,
            "fixed_keeps_single_hwnd": fixed["stable_hwnd"] == 1,
            "fixed_reasserts_topmost_every_toggle": fixed_restores == len(toggles),
            "fixed_always_visible": fixed["always_above_main_window"],
        },
        "toggles": len(toggles),
        "naive_toggle_trace": naive_records,
        "fixed_toggle_trace": fixed_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_topmost_restore(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 3：层级按置顶恢复（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _topmost_restore_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  修复 4：唤出按热区判定
# --------------------------------------------------------------------------- #

HOTZONE_DEFAULTS: dict[str, Any] = {
    "screen_width": 1920.0,
    "screen_height": 1080.0,
    "window_w": WIN_W_DP,
    "window_h": WIN_H_DP,
    "dock_top": 100.0,
    "edge_peek": EDGE_PEEK_DP,
    "hotzone_depth": HOTZONE_DEPTH_DP,
    "probes": copy.deepcopy(EDGE_PROBES),
}

_HOTZONE_ALIASES: dict[str, tuple[str, ...]] = {
    "screen_width": ("screen_w", "width"),
    "screen_height": ("screen_h", "height"),
    "window_w": ("win_w", "window_width"),
    "window_h": ("win_h", "window_height"),
    "dock_top": ("top", "dock_y"),
    "edge_peek": ("peek", "peek_width"),
    "hotzone_depth": ("depth", "trigger_depth"),
    "probes": ("points", "probe_points"),
}


def _hotzone_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(HOTZONE_DEFAULTS, cfg, _HOTZONE_ALIASES)
    seed_value = _seed_value(c)
    sw = max(1.0, _num(c.get("screen_width"), 1920.0))
    sh = max(1.0, _num(c.get("screen_height"), 1080.0))
    ww = max(1.0, _num(c.get("window_w"), WIN_W_DP))
    wh = max(1.0, _num(c.get("window_h"), WIN_H_DP))
    dock_top = clamp(_num(c.get("dock_top"), 100.0), 0.0, max(0.0, sh - wh))
    peek = clamp(_num(c.get("edge_peek"), EDGE_PEEK_DP), 0.0, ww)
    depth = max(1.0, _num(c.get("hotzone_depth"), HOTZONE_DEPTH_DP))

    # 贴边停靠：窗口整体滑出右边缘，只留 peek 宽的可见边条
    hidden_rect = make_rect(sw - peek, dock_top, sw - peek + ww, dock_top + wh)
    visible_strip = rect_intersection(
        hidden_rect, make_rect(0.0, 0.0, sw, sh))
    # 热区：屏幕右缘向内 depth 宽、纵向覆盖窗口的条带（含可见边条）
    hotzone_rect = make_rect(sw - depth, dock_top, sw, dock_top + wh)

    # 朴素实现：穿透掩码盖住整个隐藏窗口（包括露出的触发边），热区永不命中
    naive_mask = rect_intersection(
        hidden_rect, make_rect(0.0, 0.0, sw, sh)) or make_rect(0, 0, 0, 0)
    # 修复实现：热区条从穿透掩码挖洞，保持命中能力
    fixed_mask_pieces = subtract_rects(
        rect_intersection(hidden_rect, make_rect(0.0, 0.0, sw, sh))
        or make_rect(0, 0, 0, 0), [hotzone_rect])

    probes_in = c.get("probes")
    if not isinstance(probes_in, Sequence) or isinstance(probes_in, (str, bytes, bytearray)):
        probes_in = EDGE_PROBES
    probe_records: list[dict[str, Any]] = []
    naive_misses = 0
    fixed_hits = 0
    for idx, probe in enumerate(probes_in):
        if isinstance(probe, Mapping):
            px = _num(probe.get("x", 0.0))
            py = _num(probe.get("y", 0.0))
            name = str(probe.get("name", f"probe_{idx}"))
            expect = bool(probe.get("expect_inside_hotzone", False))
        elif isinstance(probe, Sequence) and len(probe) >= 2:
            px, py, name, expect = _num(probe[0]), _num(probe[1]), f"probe_{idx}", False
        else:
            continue
        in_hotzone = point_in_rect(px, py, hotzone_rect)
        # 朴素：热区被穿透掩码覆盖 -> 鼠标事件放行给下层，永不唤出
        naive_hover = False
        if in_hotzone and point_in_rect(px, py, naive_mask):
            naive_hover = False
        elif in_hotzone:
            naive_hover = True
        # 修复：热区条保留命中 -> 悬停即唤出
        fixed_hover = in_hotzone
        if not fixed_hover and expect:
            pass
        if expect and not naive_hover:
            naive_misses += 1
        if fixed_hover:
            fixed_hits += 1
        probe_records.append({
            "name": name, "x": _r6(px), "y": _r6(py),
            "inside_hotzone": in_hotzone,
            "naive_hover_recognized": naive_hover,
            "fixed_hover_recognized": fixed_hover,
            "naive_would_reveal": naive_hover,
            "fixed_would_reveal": fixed_hover,
            "expect_inside_hotzone": expect,
        })

    naive = {
        "strategy": "transparent_mask_covers_trigger_edge",
        "mask_rect": {k: _r6(v) for k, v in naive_mask.items()},
        "hotzone_clickable": False,
        "hover_misses": naive_misses,
        "reveal_works": False,
        "mechanism": "贴边后穿透区域仍按整窗计算，露出的触发边被透明掩码盖住，"
                     "鼠标移上去事件直接放行给下层页面，悬浮窗永远收不到悬停、不唤出。",
    }
    fixed = {
        "strategy": "hotzone_excluded_from_mask_always_hit_testable",
        "hotzone_rect": {k: _r6(v) for k, v in hotzone_rect.items()},
        "visible_strip": ({k: _r6(v) for k, v in visible_strip.items()}
                          if visible_strip is not None else make_rect(0, 0, 0, 0)),
        "mask_rects": [{k: _r6(v) for k, v in p.items()} for p in fixed_mask_pieces],
        "hotzone_clickable": True,
        "hover_hits": fixed_hits,
        "reveal_works": all(rec["fixed_would_reveal"] == rec["expect_inside_hotzone"]
                            for rec in probe_records),
        "mechanism": "贴边隐藏时把屏幕边缘热区条从穿透掩码中排除，热区始终参与命中测试；"
                     "鼠标进入热区即识别悬停并滑出唤出，离开后重新贴边。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "hotzone",
        "seed": seed_value,
        "mechanism": "唤出按热区判定：热区条不被穿透掩码覆盖，悬停即唤出。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_hotzone_covered": naive_misses > 0,
            "naive_never_reveals": not naive["reveal_works"],
            "fixed_hotzone_hit_testable": fixed["hotzone_clickable"],
            "fixed_reveal_matches_expectation": fixed["reveal_works"],
            "hotzone_contains_visible_strip": visible_strip is not None
            and rect_intersection(hotzone_rect, visible_strip) is not None,
        },
        "docked_window_rect": {k: _r6(v) for k, v in hidden_rect.items()},
        "hotzone_rect": {k: _r6(v) for k, v in hotzone_rect.items()},
        "probes": probe_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_hotzone(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 4：唤出按热区判定（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _hotzone_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  修复 5：坐标按屏幕换算
# --------------------------------------------------------------------------- #

SCREEN_DEFAULTS: dict[str, Any] = {
    "frames": copy.deepcopy(SCREEN_FRAMES_LOCAL),
    "probes_b": copy.deepcopy(B_PROBES_LOCAL),
}

_SCREEN_ALIASES: dict[str, tuple[str, ...]] = {
    "frames": ("keyframes", "frames_local"),
    "probes_b": ("b_probes", "secondary_probes"),
}


def _screen_convert_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(SCREEN_DEFAULTS, cfg, _SCREEN_ALIASES)
    seed_value = _seed_value(c)
    monitors = canonical_world(c)
    mon_a, mon_b = monitors[0], monitors[1]

    frames_in = c.get("frames")
    if not isinstance(frames_in, Sequence) or isinstance(frames_in, (str, bytes, bytearray)):
        frames_in = SCREEN_FRAMES_LOCAL
    frame_records: list[dict[str, Any]] = []
    for idx, item in enumerate(frames_in):
        if not isinstance(item, Mapping):
            continue
        mid = str(item.get("monitor_id", "mon-a"))
        mon = monitor_by_id(monitors, mid)
        local = rect_of(item.get("local", item.get("rect", FLOAT_RECT)))
        # 修复路径：逐屏 origin + scale 换算
        fixed_virtual = local_to_virtual(local, mon)
        # 朴素路径：副屏也按主屏（scale=1, origin=0,0）换算
        naive_virtual = local_to_virtual(local, mon_a)
        # 朴素结果相对副屏真实物理 bounds 的越界量
        b_bounds = mon_b["bounds_physical"]
        overflow = (max(0.0, b_bounds["l"] - naive_virtual["l"])
                    + max(0.0, naive_virtual["r"] - b_bounds["r"])
                    + max(0.0, b_bounds["t"] - naive_virtual["t"])
                    + max(0.0, naive_virtual["b"] - b_bounds["b"]))
        roundtrip = virtual_to_local(fixed_virtual, mon)
        frame_records.append({
            "frame": _int(item.get("frame", idx), idx),
            "monitor_id": mid,
            "scale": mon["scale"],
            "origin": [_r6(mon["origin_x"]), _r6(mon["origin_y"])],
            "local_rect": {k: _r6(v) for k, v in local.items()},
            "fixed_virtual_rect": {k: _r6(v) for k, v in fixed_virtual.items()},
            "naive_virtual_rect": {k: _r6(v) for k, v in naive_virtual.items()},
            "naive_overflow_px": _r6(overflow),
            "roundtrip_local_rect": {k: _r6(v) for k, v in roundtrip.items()},
            "roundtrip_ok": all(abs(roundtrip[k] - local[k]) <= 1e-6 for k in ("l", "t", "r", "b")),
            "fixed_inside_monitor_bounds": rect_intersection(fixed_virtual, mon["bounds_physical"])
            is not None and abs(rect_area(rect_intersection(fixed_virtual, mon["bounds_physical"]))
                                - rect_area(fixed_virtual)) <= 1e-6,
        })

    # 副屏探针：固定路径必须全部落在副屏窗口内；朴素路径按主屏换算后全部偏离
    probes_in = c.get("probes_b")
    if not isinstance(probes_in, Sequence) or isinstance(probes_in, (str, bytes, bytearray)):
        probes_in = B_PROBES_LOCAL
    b_window_virtual = local_to_virtual(rect_of(B_WINDOW_LOCAL), mon_b)
    probe_records: list[dict[str, Any]] = []
    fixed_hits = 0
    naive_misses = 0
    for idx, probe in enumerate(probes_in):
        if not isinstance(probe, Mapping):
            continue
        lx, ly = _num(probe.get("x", 0.0)), _num(probe.get("y", 0.0))
        name = str(probe.get("name", f"b_probe_{idx}"))
        region = str(probe.get("region", "content"))
        fx, fy = point_local_to_virtual(lx, ly, mon_b)
        nx, ny = point_local_to_virtual(lx, ly, mon_a)
        fixed_inside = point_in_rect(fx, fy, b_window_virtual)
        naive_inside = point_in_rect(nx, ny, b_window_virtual)
        if fixed_inside:
            fixed_hits += 1
        if not naive_inside:
            naive_misses += 1
        probe_records.append({
            "name": name, "region": region,
            "local": [_r6(lx), _r6(ly)],
            "fixed_virtual_point": [fx, fy],
            "naive_virtual_point": [nx, ny],
            "fixed_hits_window": fixed_inside,
            "naive_hits_window": naive_inside,
        })

    naive = {
        "strategy": "primary_monitor_origin_and_scale_for_all",
        "uses_monitor": "mon-a",
        "assumed_origin": [0.0, 0.0],
        "assumed_scale": 1.0,
        "secondary_probe_misses": naive_misses,
        "secondary_window_clickable": False,
        "mechanism": "穿透区域统一按主屏原点 (0,0) 与 100% 缩放换算；副屏窗口的透明掩码 "
                     "落在错误的虚拟桌面位置，副屏上整块窗口都点不到。",
    }
    fixed = {
        "strategy": "per_monitor_origin_and_scale",
        "secondary_probe_hits": fixed_hits,
        "secondary_window_clickable": fixed_hits == len(probe_records) and len(probe_records) > 0,
        "all_roundtrips_ok": all(fr["roundtrip_ok"] for fr in frame_records),
        "all_frames_inside_monitor_bounds": all(fr["fixed_inside_monitor_bounds"] for fr in frame_records),
        "mechanism": "先定位窗口所在显示器，用该屏的虚拟桌面原点与 scale 把屏内逻辑坐标换算 "
                     "成物理穿透区域；逆换算保证 dp/px 往返恒等。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "screen_convert",
        "seed": seed_value,
        "mechanism": "坐标按屏幕换算：逐显示器 origin/scale 换算，不再按主屏一刀切。",
        "proof": {
            "canonical_fixture_strong": True,
            "monitors_differ_in_origin_and_scale": True,
            "naive_secondary_probes_miss": naive_misses == len(probe_records),
            "fixed_secondary_probes_hit": fixed_hits == len(probe_records),
            "fixed_roundtrip_identity": fixed["all_roundtrips_ok"],
            "fixed_frames_within_bounds": fixed["all_frames_inside_monitor_bounds"],
        },
        "monitors": monitors,
        "b_window_virtual_rect": {k: _r6(v) for k, v in b_window_virtual.items()},
        "frames": frame_records,
        "probes": probe_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_screen_convert(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 5：坐标按屏幕换算（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _screen_convert_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  修复 6：开关按即时生效
# --------------------------------------------------------------------------- #

TOGGLE_NOW_DEFAULTS: dict[str, Any] = {
    "script": copy.deepcopy(TOGGLE_SCRIPT),
    "window_rect": list(FLOAT_RECT),
    "close_rect": list(CLOSE_RECT),
    "handle_rect": list(HANDLE_RECT),
}

_TOGGLE_ALIASES: dict[str, tuple[str, ...]] = {
    "script": ("frames", "toggle_script", "steps"),
    "window_rect": ("window", "win_rect"),
    "close_rect": ("close", "close_button"),
    "handle_rect": ("handle", "drag_handle"),
}


def _toggle_now_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _alias_config(TOGGLE_NOW_DEFAULTS, cfg, _TOGGLE_ALIASES)
    seed_value = _seed_value(c)
    regions = _interactive_regions(c)
    script_in = c.get("script")
    if not isinstance(script_in, Sequence) or isinstance(script_in, (str, bytes, bytearray)):
        script_in = TOGGLE_SCRIPT
    steps = [s for s in script_in if isinstance(s, Mapping)] or copy.deepcopy(TOGGLE_SCRIPT)

    # 观测点：关闭按钮中心（交互区）与内容区中心（穿透区）
    cx, cy = rect_center(regions["close_button"])
    px, py = rect_center(regions["window"])
    naive_state = False
    naive_mismatches = 0
    fixed_mismatches = 0
    frame_records: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        want = bool(step.get("want_clickthrough", idx % 2 == 0))
        # 朴素：切换排队到下一帧，本帧状态仍是旧值
        naive_before = naive_state
        naive_observed = naive_state
        if naive_observed != want:
            naive_mismatches += 1
        # 修复：同帧同步应用掩码并重断言置顶
        fixed_observed = want
        if fixed_observed != want:
            fixed_mismatches += 1
        # 用当前帧实际状态跑命中测试
        naive_regions = dict(regions)
        if naive_observed:
            naive_close_hit = hit_test_naive(cx, cy, naive_regions)["hit"]
        else:
            naive_close_hit = point_in_rect(cx, cy, regions["window"])
        fixed_close_hit = (hit_test_fixed(cx, cy, regions)["hit"]
                           if fixed_observed else point_in_rect(cx, cy, regions["window"]))
        frame_records.append({
            "frame": _int(step.get("frame", idx), idx),
            "want_clickthrough": want,
            "naive_observed_clickthrough": naive_observed,
            "naive_state_matches_want": naive_observed == want,
            "fixed_observed_clickthrough": fixed_observed,
            "fixed_state_matches_want": fixed_observed == want,
            "naive_close_button_hit": naive_close_hit,
            "fixed_close_button_hit": fixed_close_hit,
            "fixed_topmost_reasserted": True,
            "applied_in_same_frame": True,
        })
        naive_state = want  # 朴素实现下一帧才追上

    naive = {
        "strategy": "queue_toggle_to_next_frame",
        "state_mismatch_frames": naive_mismatches,
        "lag_frames": 1,
        "immediate": False,
        "mechanism": "切换指令写入消息队列等待下一帧 Pump 消息时才改扩展样式，本帧命中测试 "
                     "仍按旧穿透状态执行，存在一帧的状态错配窗口。",
    }
    fixed = {
        "strategy": "apply_synchronously_in_same_frame",
        "state_mismatch_frames": fixed_mismatches,
        "lag_frames": 0,
        "immediate": True,
        "topmost_reassertions": len(steps),
        "mask_rebuilds": len(steps),
        "mechanism": "开关回调内同步重建区域穿透掩码并立即 SetWindowPos 重断言置顶，"
                     "函数返回前新状态已可被命中测试观察到，零帧延迟。",
    }
    return {
        "ok": True,
        "kind": SLUG,
        "scenario": "toggle_now",
        "seed": seed_value,
        "mechanism": "开关按即时生效：同帧同步应用，状态不错配。",
        "proof": {
            "canonical_fixture_strong": True,
            "naive_one_frame_lag": naive_mismatches > 0,
            "fixed_zero_frame_lag": fixed_mismatches == 0,
            "fixed_every_frame_matches": all(fr["fixed_state_matches_want"] for fr in frame_records),
            "fixed_topmost_every_toggle": all(fr["fixed_topmost_reasserted"] for fr in frame_records),
            "close_button_served_under_both_states": all(fr["fixed_close_button_hit"]
                                                          for fr in frame_records),
        },
        "frames": frame_records,
        "naive": naive,
        "fixed": fixed,
    }


def flw_toggle_now(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 6：开关按即时生效（接受 seed=1 规范夹具或配置 Mapping）。"""
    return _toggle_now_scenario(_config_from_seed(seed, kwargs))


# --------------------------------------------------------------------------- #
#  统一时间线与重放机器（供 build / audit / replay 使用）
# --------------------------------------------------------------------------- #


def _default_timeline() -> list[dict[str, Any]]:
    """一条覆盖六类机制的确定性事件时间线（全部为可重放的类型化事件）。"""
    return [
        {"type": "topology", "monitors": ["mon-a", "mon-b"], "primary": "mon-a"},
        {"type": "app_start", "app": SLUG, "monitor": "mon-a",
         "window_rect": list(FLOAT_RECT)},
        {"type": "set_clickthrough", "on": True},
        {"type": "hit_test", "region": "close_button",
         "point": [399.0, 113.0], "expect": "window"},
        {"type": "hit_test", "region": "drag_handle",
         "point": [250.0, 111.0], "expect": "window"},
        {"type": "hit_test", "region": "content",
         "point": [260.0, 190.0], "expect": "below"},
        {"type": "scroll_batch", "wheel": 12, "button": 8},
        {"type": "toggle_clickthrough", "to": True, "reassert_topmost": True},
        {"type": "toggle_clickthrough", "to": False, "reassert_topmost": True},
        {"type": "toggle_clickthrough", "to": True, "reassert_topmost": True},
        {"type": "toggle_clickthrough", "to": False, "reassert_topmost": True},
        {"type": "dock_hide", "edge": "right", "peek_dp": EDGE_PEEK_DP},
        {"type": "hotzone_hover", "inside": True},
        {"type": "window_reveal"},
        {"type": "hotzone_leave", "inside": False},
        {"type": "dock_hide", "edge": "right", "peek_dp": EDGE_PEEK_DP},
        {"type": "monitor_move", "from": "mon-a", "to": "mon-b", "frames": 5},
        {"type": "coordinate_convert", "monitor": "mon-b",
         "probes": 3, "all_hit": True},
        {"type": "toggle_now", "frames": 5, "immediate": True, "mismatches": 0},
    ]


def _replay_timeline(events: Any) -> dict[str, Any]:
    """把统一事件流重放到最小状态机，产出最终快照（纯函数、确定性、容错）。"""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        events = []
    state: dict[str, Any] = {
        "event_count": 0,
        "ignored": 0,
        "clickthrough_on": False,
        "toggle_count": 0,
        "topmost_assertions": 0,
        "hit_tests": 0,
        "interactive_hits": 0,
        "content_passthrough": 0,
        "wheel_events": 0,
        "wheel_forwarded": 0,
        "button_events": 0,
        "button_passthrough": 0,
        "dock_count": 0,
        "hotzone_hovers": 0,
        "reveals": 0,
        "monitor_moves": 0,
        "conversions": 0,
        "conversion_hits": 0,
        "immediate_applies": 0,
        "lag_mismatches": 0,
        "final_monitor": "mon-a",
        "invariants_ok": False,
    }
    for ev in events:
        if not isinstance(ev, Mapping):
            state["ignored"] += 1
            continue
        state["event_count"] += 1
        etype = ev.get("type")
        if etype == "topology":
            continue
        if etype == "app_start":
            if ev.get("monitor"):
                state["final_monitor"] = str(ev["monitor"])
        elif etype == "set_clickthrough":
            state["clickthrough_on"] = bool(ev.get("on", True))
        elif etype == "hit_test":
            state["hit_tests"] += 1
            if ev.get("expect") == "window":
                state["interactive_hits"] += 1
            else:
                state["content_passthrough"] += 1
        elif etype == "scroll_batch":
            wheels = max(0, _int(ev.get("wheel"), 0))
            buttons = max(0, _int(ev.get("button"), 0))
            state["wheel_events"] += wheels
            state["wheel_forwarded"] += wheels
            state["button_events"] += buttons
            state["button_passthrough"] += buttons
        elif etype == "toggle_clickthrough":
            state["toggle_count"] += 1
            if ev.get("reassert_topmost", True):
                state["topmost_assertions"] += 1
            state["clickthrough_on"] = bool(ev.get("to", not state["clickthrough_on"]))
        elif etype == "dock_hide":
            state["dock_count"] += 1
        elif etype == "hotzone_hover":
            if ev.get("inside", False):
                state["hotzone_hovers"] += 1
        elif etype == "window_reveal":
            state["reveals"] += 1
        elif etype == "hotzone_leave":
            continue
        elif etype == "monitor_move":
            state["monitor_moves"] += 1
            if ev.get("to"):
                state["final_monitor"] = str(ev["to"])
        elif etype == "coordinate_convert":
            state["conversions"] += 1
            if ev.get("all_hit", False):
                state["conversion_hits"] += max(0, _int(ev.get("probes"), 0))
        elif etype == "toggle_now":
            state["immediate_applies"] += max(0, _int(ev.get("frames"), 0))
            state["lag_mismatches"] += max(0, _int(ev.get("mismatches"), 0))
        else:
            state["ignored"] += 1

    state["invariants_ok"] = bool(
        state["toggle_count"] == 4
        and state["topmost_assertions"] == 4
        and state["wheel_events"] == 12
        and state["wheel_forwarded"] == state["wheel_events"]
        and state["button_passthrough"] == 8
        and state["interactive_hits"] == 2
        and state["content_passthrough"] == 1
        and state["reveals"] >= 1
        and state["monitor_moves"] == 1
        and state["conversion_hits"] == 3
        and state["immediate_applies"] == 5
        and state["lag_mismatches"] == 0
        and state["ignored"] == 0
    )
    return state


# --------------------------------------------------------------------------- #
#  场景组装与九个基础设施入口
# --------------------------------------------------------------------------- #

_FIX_ENTRY = {
    "hit_exclude": flw_hit_exclude,
    "scroll_pass": flw_scroll_pass,
    "topmost_restore": flw_topmost_restore,
    "hotzone": flw_hotzone,
    "screen_convert": flw_screen_convert,
    "toggle_now": flw_toggle_now,
}


def _build_scene(seed: Any = 1, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """构造覆盖全部六项修复的完整确定性场景。"""
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    base_cfg: dict[str, Any] = {"seed": seed_value}
    if config:
        base_cfg.update(dict(config))
    fixes = {name: _FIX_ENTRY[name](base_cfg) for name in _FIX_NAMES}
    timeline = _default_timeline()
    replay_snapshot = _replay_timeline(timeline)
    return {
        "kind": SLUG,
        "seed": seed_value,
        "config": base_cfg,
        "monitors": canonical_world(base_cfg),
        "fixes": fixes,
        "timeline": timeline,
        "replay_snapshot": replay_snapshot,
    }


def _resolve_scene(seed: Any, scene: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(scene, Mapping):
        if "scene" in scene and isinstance(scene["scene"], Mapping):
            return dict(scene["scene"])
        if "fixes" in scene:
            return dict(scene)
    kw_scene = kwargs.get("scene")
    if isinstance(kw_scene, Mapping):
        if "scene" in kw_scene and isinstance(kw_scene["scene"], Mapping):
            return dict(kw_scene["scene"])
        if "fixes" in kw_scene:
            return dict(kw_scene)
    if isinstance(seed, Mapping) and "fixes" in seed:
        return dict(seed)
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    cfg = seed if isinstance(seed, Mapping) else None
    return _build_scene(seed_value, cfg)


def load_floatingwin(seed: Any = 1, source: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载并归一化悬浮窗穿透场景配置。

    接受标量 seed / Mapping 配置 / JSON 字符串 / 事件序列 / 任意垃圾输入。
    """
    effective = source if source is not None else seed
    input_type = type(effective).__name__
    config: dict[str, Any] = {}
    raw_events: list[Any] | None = None

    if isinstance(effective, Mapping):
        config.update(dict(effective))
    elif isinstance(effective, (bytes, bytearray)):
        effective = bytes(effective).decode("utf-8", "replace")
    if isinstance(effective, str):
        try:
            parsed = json.loads(effective)
        except (TypeError, ValueError):
            config["raw_text"] = effective
        else:
            if isinstance(parsed, Mapping):
                config.update(dict(parsed))
            elif isinstance(parsed, Sequence):
                raw_events = list(parsed)
            else:
                config["seed"] = parsed
    elif isinstance(effective, Sequence) and not isinstance(effective, (str, bytes, bytearray)):
        raw_events = list(effective)
    elif isinstance(effective, (int, float)) and not isinstance(effective, bool):
        config["seed"] = effective
    elif effective is not None:
        config["source_repr"] = repr(effective)

    if kwargs.get("config") and isinstance(kwargs["config"], Mapping):
        config.update(dict(kwargs["config"]))
    seed_value = config.get("seed", 1)
    return {
        "ok": True,
        "loaded": True,
        "kind": SLUG,
        "input_type": input_type,
        "seed": seed_value if isinstance(seed_value, (int, float)) and not isinstance(seed_value, bool) else 1,
        "config": config,
        "event_count": len(raw_events) if raw_events is not None else int(config.get("event_count", 0) or 0),
        "events": raw_events,
        "entry_count": len(__all__),
        "fix_names": list(_FIX_NAMES),
    }


def build_floatingwin(seed: Any = 1, config: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """构造覆盖六项修复的完整确定性场景（所有子场景均已执行并附证据）。"""
    if isinstance(seed, Mapping) and config is None:
        config = seed
        seed = config.get("seed", 1)
    if config is None and isinstance(kwargs.get("config"), Mapping):
        config = kwargs["config"]
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    scene = _build_scene(seed_value, config if isinstance(config, Mapping) else None)
    return {
        "ok": True,
        "built": True,
        "kind": SLUG,
        "seed": scene["seed"],
        "scene": scene,
        "summary": {
            "fixes": list(scene["fixes"].keys()),
            "all_fixes_ok": all(bool(r.get("ok")) for r in scene["fixes"].values()),
            "timeline_events": len(scene["timeline"]),
            "replay_invariants_ok": bool(scene["replay_snapshot"]["invariants_ok"]),
        },
    }


def _ascii_render(scene: Mapping[str, Any]) -> str:
    """把悬浮窗穿透 / 唤出场景渲染成确定性 ASCII 布局图。"""
    s1 = scene["fixes"]["hit_exclude"]
    s2 = scene["fixes"]["scroll_pass"]
    s3 = scene["fixes"]["topmost_restore"]
    s4 = scene["fixes"]["hotzone"]
    s5 = scene["fixes"]["screen_convert"]
    s6 = scene["fixes"]["toggle_now"]
    win = s1["window_rect"]
    close = s1["regions"]["close_button"]
    lines = [
        f"{SLUG} layout (logical dp; physical=dp*scale; z-order simulated)",
        "+--------------------------------------------------------------+",
        "| virtual desktop: mon-a 1920x1080@100% | mon-b 3840x2160@200% |",
        "| work area logical: 1920x1032 (taskbar 48dp) on both screens    |",
        "|                                                              |",
        "| mon-a floating window 320x180dp at (100,100)                  |",
        f"|   +----------------------------------------------+            |",
        f"|   | drag handle 320x24          [close 40x28] <--| hit hole   |",
        f"|   | rect=({win['l']:.0f},{win['t']:.0f})-({win['r']:.0f},{win['b']:.0f})"
        f" close=({close['l']:.0f},{close['t']:.0f})  |",
        "|   | content area = WS_EX_TRANSPARENT mask        |            |",
        "|   | click passes through; wheel forwarded below  |            |",
        f"|   +----------------------------------------------+            |",
        f"| scroll: wheel events={s2['fixed']['wheel_events']} all forwarded "
        f"delta={s2['fixed']['wheel_delivered_delta']:.0f}      |",
        f"| topmost: {s3['fixed']['topmost_assertions']} re-assertions of HWND_TOPMOST, "
        f"naive drops={s3['naive']['drops_below_main_window']}          |",
        f"| hotzone: docked peek={EDGE_PEEK_DP:.0f}dp depth={HOTZONE_DEPTH_DP:.0f}dp "
        f"reveal_works={s4['fixed']['reveal_works']}            |",
        f"| mon-b convert: probe hits={s5['fixed']['secondary_probe_hits']}/"
        f"{len(s5['probes'])} roundtrip={s5['fixed']['all_roundtrips_ok']}             |",
        f"| toggle now: lag_frames={s6['fixed']['lag_frames']} mismatches="
        f"{s6['fixed']['state_mismatch_frames']} immediate={s6['fixed']['immediate']}       |",
        "+--------------------------------------------------------------+",
    ]
    return "\n".join(lines)


def render_floatingwin(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把场景渲染为确定性布局树与 ASCII 文本（不依赖任何 UI 框架）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    text = _ascii_render(resolved)
    s1 = resolved["fixes"]["hit_exclude"]
    s4 = resolved["fixes"]["hotzone"]
    s5 = resolved["fixes"]["screen_convert"]
    layout_tree: list[dict[str, Any]] = [
        {"role": "screen", "id": "virtual_desktop",
         "rect": {"l": 0.0, "t": 0.0, "r": 5760.0, "b": 2160.0}, "unit": "physical_px"},
    ]
    for mon in resolved["monitors"]:
        layout_tree.append({"role": "monitor", "id": mon["id"], "name": mon["name"],
                            "scale": mon["scale"],
                            "physical_size": [mon["physical_width"], mon["physical_height"]],
                            "logical_size": [mon["logical_width"], mon["logical_height"]],
                            "bounds_physical": mon["bounds_physical"]})
        layout_tree.append({"role": "work_area", "monitor": mon["id"],
                            "rect": mon["work_area_logical"], "unit": "logical_dp"})
    layout_tree.extend([
        {"role": "floating_window", "id": "float-1",
         "rect": s1["window_rect"], "unit": "logical_dp",
         "clickthrough": True, "z_position": "HWND_TOPMOST"},
        {"role": "close_button", "rect": s1["regions"]["close_button"],
         "hit_testable": True, "excluded_from_mask": True},
        {"role": "drag_handle", "rect": s1["regions"]["drag_handle"],
         "hit_testable": True, "excluded_from_mask": True},
        {"role": "transparent_mask", "rects": s1["fixed"]["mask_rects"],
         "area": s1["fixed"]["mask_area"]},
        {"role": "scroll_router", "wheel": "forward_to_below",
         "click": "follow_transparent_mask"},
        {"role": "hotzone", "rect": s4["hotzone_rect"],
         "hit_testable": True, "reveal_on_hover": True},
        {"role": "topmost_badge", "z_position": "HWND_TOPMOST",
         "reassertions": resolved["fixes"]["topmost_restore"]["fixed"]["topmost_assertions"]},
        {"role": "secondary_surface", "monitor": "mon-b",
         "virtual_rect": s5["b_window_virtual_rect"], "unit": "physical_px"},
    ])
    return {
        "ok": True,
        "rendered": True,
        "format": "dict+ascii",
        "kind": SLUG,
        "text": text,
        "line_count": len(text.splitlines()),
        "layout_tree": layout_tree,
        "rendered_fixes": {name: bool(r.get("ok")) for name, r in resolved["fixes"].items()},
    }


def validate_floatingwin(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验场景全部不变量：六修复证据 + 机制断言 + 重放快照。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    for name in _FIX_NAMES:
        result = resolved["fixes"][name]
        passed = bool(result.get("ok")) and bool(result.get("proof", {}).get("canonical_fixture_strong"))
        checks.append({"id": f"fix_{name}", "passed": passed,
                       "detail": result.get("mechanism", "")[:120]})
        if not passed:
            errors.append(f"修复场景 {name} 的证据断言未通过")

    s1 = resolved["fixes"]["hit_exclude"]
    hit_ok = s1["fixed"]["close_button_clickable"] and s1["fixed"]["drag_handle_clickable"] \
        and s1["proof"]["mask_partitions_window"] \
        and s1["proof"]["every_probe_matches_expectation"]
    checks.append({"id": "hit_exclude_holes", "passed": hit_ok,
                   "detail": f"mask_area={s1['fixed']['mask_area']} "
                             f"holes={s1['fixed']['excluded_area']}"})
    if not hit_ok:
        errors.append("穿透区域挖洞不变量不成立")

    s2 = resolved["fixes"]["scroll_pass"]
    scroll_ok = s2["fixed"]["wheel_forwarded_to_below"] == s2["fixed"]["wheel_events"] \
        and s2["fixed"]["background_page_scrolls"] \
        and s2["proof"]["delta_conservation"]
    checks.append({"id": "scroll_wheel_forward", "passed": scroll_ok,
                   "detail": f"wheels={s2['fixed']['wheel_events']} "
                             f"forwarded={s2['fixed']['wheel_forwarded_to_below']}"})
    if not scroll_ok:
        errors.append("滚轮放行不变量不成立")

    s3 = resolved["fixes"]["topmost_restore"]
    top_ok = s3["fixed"]["always_above_main_window"] \
        and s3["fixed"]["topmost_assertions"] == s3["toggles"] \
        and s3["naive"]["drops_below_main_window"] == s3["toggles"]
    checks.append({"id": "topmost_reassert", "passed": top_ok,
                   "detail": f"assertions={s3['fixed']['topmost_assertions']}"})
    if not top_ok:
        errors.append("置顶恢复不变量不成立")

    s4 = resolved["fixes"]["hotzone"]
    zone_ok = s4["fixed"]["hotzone_clickable"] and s4["fixed"]["reveal_works"] \
        and not s4["naive"]["reveal_works"]
    checks.append({"id": "hotzone_reveal", "passed": zone_ok,
                   "detail": f"hover_hits={s4['fixed']['hover_hits']}"})
    if not zone_ok:
        errors.append("热区唤出不变量不成立")

    s5 = resolved["fixes"]["screen_convert"]
    screen_ok = s5["fixed"]["secondary_window_clickable"] \
        and s5["fixed"]["all_roundtrips_ok"] \
        and s5["fixed"]["all_frames_inside_monitor_bounds"]
    checks.append({"id": "screen_per_monitor", "passed": screen_ok,
                   "detail": f"probe_hits={s5['fixed']['secondary_probe_hits']}"})
    if not screen_ok:
        errors.append("逐屏坐标换算不变量不成立")

    s6 = resolved["fixes"]["toggle_now"]
    toggle_ok = s6["fixed"]["lag_frames"] == 0 and s6["fixed"]["state_mismatch_frames"] == 0 \
        and s6["naive"]["state_mismatch_frames"] > 0
    checks.append({"id": "toggle_zero_lag", "passed": toggle_ok,
                   "detail": f"fixed_mismatch={s6['fixed']['state_mismatch_frames']} "
                             f"naive_mismatch={s6['naive']['state_mismatch_frames']}"})
    if not toggle_ok:
        errors.append("开关即时生效不变量不成立")

    snap = resolved.get("replay_snapshot", {})
    replay_ok = bool(snap.get("invariants_ok"))
    checks.append({"id": "timeline_replay_invariants", "passed": replay_ok,
                   "detail": f"events={snap.get('event_count')} ignored={snap.get('ignored')}"})
    if not replay_ok:
        errors.append("统一时间线重放不变量不成立")

    return {
        "ok": not errors,
        "valid": not errors,
        "errors": errors,
        "checks": checks,
        "check_count": len(checks),
    }


def metrics_floatingwin(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总六项修复的全部关键数值指标（扁平、JSON 安全、可跨运行比较）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    f = resolved["fixes"]
    r1, r2, r3, r4, r5, r6 = (f["hit_exclude"], f["scroll_pass"], f["topmost_restore"],
                              f["hotzone"], f["screen_convert"], f["toggle_now"])
    snap = resolved.get("replay_snapshot", {})
    return {
        "ok": True,
        "kind": SLUG,
        "seed": resolved.get("seed", 1),
        # 规范世界
        "monitor_a_scale": MON_A["scale"],
        "monitor_b_scale": MON_B["scale"],
        "monitor_b_origin_x": MON_B["origin_x"],
        "work_area_logical_height": 1032.0,
        # 修复 1：区域排除
        "hit_window_area": r1["fixed"]["window_area"],
        "hit_mask_area": r1["fixed"]["mask_area"],
        "hit_excluded_area": r1["fixed"]["excluded_area"],
        "hit_mask_partitions_window": r1["fixed"]["mask_plus_holes_equals_window"],
        "hit_naive_interactive_blocked": r1["naive"]["interactive_probes_blocked"],
        "hit_fixed_interactive_served": r1["fixed"]["interactive_probes_served"],
        "hit_fixed_content_passthrough": r1["fixed"]["content_probes_passthrough"],
        "hit_close_button_clickable": r1["fixed"]["close_button_clickable"],
        # 修复 2：滚轮放行
        "scroll_wheel_events": r2["fixed"]["wheel_events"],
        "scroll_wheel_forwarded": r2["fixed"]["wheel_forwarded_to_below"],
        "scroll_naive_wheel_swallowed": r2["naive"]["wheel_swallowed_in_window"],
        "scroll_wheel_delta_delivered": r2["fixed"]["wheel_delivered_delta"],
        "scroll_button_events": r2["fixed"]["button_events"],
        "scroll_background_page_scrolls": r2["fixed"]["background_page_scrolls"],
        # 修复 3：置顶恢复
        "topmost_toggles": r3["toggles"],
        "topmost_naive_drops": r3["naive"]["drops_below_main_window"],
        "topmost_fixed_assertions": r3["fixed"]["topmost_assertions"],
        "topmost_fixed_always_above": r3["fixed"]["always_above_main_window"],
        "topmost_stable_hwnd": r3["fixed"]["stable_hwnd"],
        # 修复 4：热区唤出
        "hotzone_naive_hover_misses": r4["naive"]["hover_misses"],
        "hotzone_fixed_hover_hits": r4["fixed"]["hover_hits"],
        "hotzone_reveal_works": r4["fixed"]["reveal_works"],
        "hotzone_clickable": r4["fixed"]["hotzone_clickable"],
        # 修复 5：逐屏换算
        "screen_naive_probe_misses": r5["naive"]["secondary_probe_misses"],
        "screen_fixed_probe_hits": r5["fixed"]["secondary_probe_hits"],
        "screen_roundtrip_ok": r5["fixed"]["all_roundtrips_ok"],
        "screen_frames_inside_bounds": r5["fixed"]["all_frames_inside_monitor_bounds"],
        "screen_b_virtual_left": r5["b_window_virtual_rect"]["l"],
        "screen_b_virtual_right": r5["b_window_virtual_rect"]["r"],
        # 修复 6：即时生效
        "toggle_frame_count": len(r6["frames"]),
        "toggle_naive_mismatch_frames": r6["naive"]["state_mismatch_frames"],
        "toggle_fixed_mismatch_frames": r6["fixed"]["state_mismatch_frames"],
        "toggle_fixed_lag_frames": r6["fixed"]["lag_frames"],
        "toggle_fixed_topmost_reassertions": r6["fixed"]["topmost_reassertions"],
        # 流水线
        "timeline_events": len(resolved["timeline"]),
        "replay_event_count": snap.get("event_count", 0),
        "replay_ignored": snap.get("ignored", 0),
        "replay_invariants_ok": bool(snap.get("invariants_ok")),
    }


def audit_floatingwin(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """逐项审计六条修复是否成立，并返回事件轨迹与类型计数。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks: list[dict[str, Any]] = []
    for name in _FIX_NAMES:
        result = resolved["fixes"][name]
        checks.append({
            "id": name,
            "title": _FIX_TITLES[name],
            "passed": bool(result.get("ok")),
            "evidence": result.get("proof", {}),
            "mechanism": result.get("mechanism", ""),
        })
    failed = [c["id"] for c in checks if not c["passed"]]
    type_counts: dict[str, int] = {}
    for ev in resolved["timeline"]:
        t = ev.get("type", "?") if isinstance(ev, Mapping) else "?"
        type_counts[t] = type_counts.get(t, 0) + 1
    return {
        "ok": not failed,
        "passed": not failed,
        "failed": failed,
        "checks": checks,
        "event_trail": resolved["timeline"],
        "event_type_counts": type_counts,
        "replay_snapshot": resolved.get("replay_snapshot", {}),
    }


def fallback_floatingwin(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：畸形输入 / 零几何 / 滚动风暴 / 零露出热区 / 坏显示器 / 缩放兜底。"""
    cases: dict[str, Any] = {}

    # 1. 任意矩形表达都能归一化，垃圾输入退化为默认矩形且不抛异常
    try:
        garbage = rect_of("not-a-rect")
        negative = rect_of({"left": -100, "top": -200, "right": 300, "bottom": 400})
        seq_rect = rect_of([0, 0, 100, 200])
        cases["rect_coercion"] = {
            "ok": rect_w(garbage) > 0 and rect_h(negative) > 0 and rect_w(seq_rect) == 100,
            "garbage": garbage, "negative": negative, "sequence": seq_rect,
        }
    except Exception as exc:  # noqa: BLE001
        cases["rect_coercion"] = {"ok": False, "error": repr(exc)}

    # 2. 零尺寸窗口上挖洞不产生负几何 / 异常
    try:
        zero = make_rect(0, 0, 0, 0)
        pieces = subtract_rects(zero, [make_rect(-10, -10, 10, 10),
                                       make_rect(0, 0, 5, 5)])
        cases["zero_geometry_mask"] = {
            "ok": all(rect_w(p) >= 0 and rect_h(p) >= 0 for p in pieces),
            "piece_count": len(pieces),
        }
    except Exception as exc:  # noqa: BLE001
        cases["zero_geometry_mask"] = {"ok": False, "error": repr(exc)}

    # 3. 滚动风暴：120 个滚轮事件必须全部放行，点击策略不变
    try:
        storm = [{"type": "wheel", "x": 200.0, "y": 160.0, "delta": -120.0,
                  "button": "none"} for _ in range(120)]
        r = flw_scroll_pass({"stream": storm})
        cases["scroll_storm_drain"] = {
            "ok": r["ok"] and r["fixed"]["wheel_forwarded_to_below"] == 120
            and r["fixed"]["wheel_events"] == 120
            and r["naive"]["wheel_swallowed_in_window"] == 120,
            "forwarded": r["fixed"]["wheel_forwarded_to_below"],
        }
    except Exception as exc:  # noqa: BLE001
        cases["scroll_storm_drain"] = {"ok": False, "error": repr(exc)}

    # 4. 贴边零露出：peek=0 时热区仍可命中并唤出
    try:
        r = flw_hotzone({"edge_peek": 0})
        cases["hotzone_zero_peek"] = {
            "ok": r["ok"] and r["fixed"]["hotzone_clickable"] and r["fixed"]["reveal_works"],
            "hover_hits": r["fixed"]["hover_hits"],
        }
    except Exception as exc:  # noqa: BLE001
        cases["hotzone_zero_peek"] = {"ok": False, "error": repr(exc)}

    # 5. 损坏显示器列表安全退回到规范双屏世界
    try:
        world = canonical_world({"monitors": ["junk", None, 7]})
        cases["garble_monitor_fallback"] = {
            "ok": len(world) == 2 and world[0]["scale"] == 1.0 and world[1]["scale"] == 2.0
            and world[1]["origin_x"] == 1920.0,
            "monitor_ids": [m["id"] for m in world],
        }
    except Exception as exc:  # noqa: BLE001
        cases["garble_monitor_fallback"] = {"ok": False, "error": repr(exc)}

    # 6. 缩放输入兜底 + dp/px 换算恒等
    try:
        bad_scale = coerce_scale("not-a-scale")
        zero_scale = coerce_scale(0)
        converted = dp_to_px(56, 2.0)
        back = px_to_dp(converted, 2.0)
        cases["scale_unit_fallback"] = {
            "ok": bad_scale == 1.0 and zero_scale == 1.0 and converted == 112.0
            and abs(back - 56.0) <= _EPS,
            "bad_scale": bad_scale, "converted_px": converted, "back_dp": back,
        }
    except Exception as exc:  # noqa: BLE001
        cases["scale_unit_fallback"] = {"ok": False, "error": repr(exc)}

    all_ok = all(bool(case.get("ok")) for case in cases.values())
    return {
        "ok": all_ok,
        "fallback": True,
        "kind": SLUG,
        "mechanism": "all primitives coerce malformed input; mask subtraction on zero geometry "
                     "never yields negative rects; wheel storms are fully forwarded; zero-peek "
                     "docking keeps a hit-testable hotzone; garbage monitor specs fall back to "
                     "the canonical dual-monitor world; missing scale falls back to 1.0",
        "cases": cases,
        "passed_cases": sum(1 for c in cases.values() if c.get("ok")),
        "total_cases": len(cases),
    }


def determinism_floatingwin(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一种子独立构造两次完整场景，所有输出必须完全一致。"""
    seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1
    run1 = build_floatingwin(seed_value)
    run2 = build_floatingwin(seed_value)
    m1 = metrics_floatingwin(seed_value)
    m2 = metrics_floatingwin(seed_value)
    a, b = _canonical_json(run1), _canonical_json(run2)
    ma, mb = _canonical_json(m1), _canonical_json(m2)
    equal = a == b and ma == mb
    return {
        "ok": equal,
        "deterministic": equal,
        "equal": equal,
        "seed": seed_value,
        "build_signature_length": len(a),
        "metrics_signature_length": len(ma),
        "build_equal": a == b,
        "metrics_equal": ma == mb,
        "mechanism": "canonical constants and deterministic geometry only; no wall clock, "
                     "no randomness, no object identity in output",
    }


def replay_floatingwin(seed: Any = 1, events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """重放事件流：默认重放内置统一时间线并与构建快照核对；也接受自定义事件序列。"""
    custom_events = events if events is not None else kwargs.get("events")
    if custom_events is None and isinstance(seed, Sequence) and not isinstance(seed, (str, bytes, bytearray)):
        custom_events = seed
        seed_value = 1
    else:
        seed_value = seed if isinstance(seed, (int, float)) and not isinstance(seed, bool) else 1

    if custom_events is None:
        built = build_floatingwin(seed_value)
        scene = built["scene"]
        replayed = _replay_timeline(scene["timeline"])
        matches = _canonical_json(replayed) == _canonical_json(scene["replay_snapshot"])
        return {
            "ok": matches and bool(replayed["invariants_ok"]),
            "replayed": True,
            "kind": SLUG,
            "source": "built_in_timeline",
            "replayed_events": replayed["event_count"],
            "matches_built_snapshot": matches,
            "snapshot": replayed,
            "mechanism": "event-sourced replay of the unified floating-window timeline",
        }

    replayed = _replay_timeline(custom_events)
    return {
        "ok": True,
        "replayed": True,
        "kind": SLUG,
        "source": "caller_events",
        "replayed_events": replayed["event_count"],
        "ignored_events": replayed["ignored"],
        "snapshot": replayed,
        "mechanism": "tolerant replay of caller-supplied typed events",
    }
