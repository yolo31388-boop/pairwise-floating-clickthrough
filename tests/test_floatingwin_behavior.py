"""桌面悬浮窗穿透与唤出的深度行为测试。

仓库自带的 ``test_floatingwin.py`` 只做 ``fn(1) is not None`` 契约检查；
本文件对 ``desktop.floatingwin`` 的六个修复场景与九条流水线入口做属性级
断言，任何一条修复回退都会在这里失败。

六条修复方针与入口一一对应：

1. ``flw_hit_exclude``      穿透按区域排除
2. ``flw_scroll_pass``      滚动按事件放行
3. ``flw_topmost_restore``  层级按置顶恢复
4. ``flw_hotzone``          唤出按热区判定
5. ``flw_screen_convert``   坐标按屏幕换算
6. ``flw_toggle_now``       开关按即时生效
"""

from __future__ import annotations

import json

import pytest

import desktop.floatingwin as mod

ENTRIES = [
    "flw_hit_exclude", "flw_scroll_pass", "flw_topmost_restore",
    "flw_hotzone", "flw_screen_convert", "flw_toggle_now",
    "load_floatingwin", "build_floatingwin", "render_floatingwin",
    "validate_floatingwin", "metrics_floatingwin", "audit_floatingwin",
    "fallback_floatingwin", "determinism_floatingwin", "replay_floatingwin",
]

FIX_NAMES = [
    "hit_exclude", "scroll_pass", "topmost_restore",
    "hotzone", "screen_convert", "toggle_now",
]


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, f"{name}(1) 未返回 ok=True: {result}"


@pytest.mark.parametrize("seed", [1, 2, 3, 7, 42])
def test_scenarios_stable_across_seeds(seed):
    for name in ENTRIES[:6]:
        result = getattr(mod, name)(seed)
        assert result["ok"] is True
        assert result["proof"]["canonical_fixture_strong"] is True


def test_results_are_json_safe():
    for name in ENTRIES:
        json.dumps(getattr(mod, name)(1), ensure_ascii=False)  # 不抛异常即可


# --------------------------------------------------------------------------- #
#  修复 1：穿透按区域排除
# --------------------------------------------------------------------------- #


def test_hit_exclude_digs_holes_for_interactive_regions():
    r = mod.flw_hit_exclude(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    # 规范窗口 320x180 = 57600 dp^2
    assert r["fixed"]["window_area"] == 57600.0
    # 掩码 + 挖洞恰好把窗口矩形划分干净，无重叠无遗漏
    assert r["proof"]["mask_partitions_window"] is True
    assert r["fixed"]["mask_plus_holes_equals_window"] is True
    assert r["fixed"]["mask_area"] + r["fixed"]["excluded_area"] == 57600.0

    # 朴素实现：整窗穿透，关闭按钮 / 拖拽把手全部被拦
    naive = r["naive"]
    assert naive["close_button_clickable"] is False
    assert naive["drag_handle_clickable"] is False
    assert naive["must_kill_process_to_close"] is True
    assert naive["interactive_probes_blocked"] >= 2

    # 修复后：交互区可点、内容区仍穿透
    fixed = r["fixed"]
    assert fixed["close_button_clickable"] is True
    assert fixed["drag_handle_clickable"] is True
    assert fixed["interactive_regions_kept"] == 2
    assert fixed["content_probes_passthrough"] >= 1

    by_name = {p["name"]: p for p in r["probes"]}
    assert by_name["close_button_center"]["fixed_hit"] is True
    assert by_name["close_button_center"]["naive_hit"] is False
    assert by_name["handle_center"]["fixed_hit"] is True
    assert by_name["content_center"]["fixed_hit"] is False
    assert by_name["outside_window"]["fixed_hit"] is False
    assert r["proof"]["every_probe_matches_expectation"] is True


def test_hit_exclude_custom_geometry_keeps_partition():
    r = mod.flw_hit_exclude({
        "window_rect": [0, 0, 200, 100],
        "close_rect": [160, 0, 200, 20],
        "handle_rect": [0, 0, 200, 16],
    })
    assert r["ok"] is True
    assert r["fixed"]["window_area"] == 20000.0
    assert r["fixed"]["mask_plus_holes_equals_window"] is True
    # 把手 (200x16=3200) 与关闭按钮 (40x20=800) 在顶部 16dp 带内重叠 40x16=640
    assert r["fixed"]["excluded_area"] == pytest.approx(3200.0 + 800.0 - 640.0)


def test_hit_exclude_garbage_probes_do_not_raise():
    r = mod.flw_hit_exclude({"probes": ["junk", None, {"name": "p", "x": 1, "y": 2}]})
    assert r["ok"] is True
    assert any(p["name"] == "p" for p in r["probes"])


# --------------------------------------------------------------------------- #
#  修复 2：滚动按事件放行
# --------------------------------------------------------------------------- #


def test_scroll_pass_forwards_every_wheel_event():
    r = mod.flw_scroll_pass(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    fixed = r["fixed"]
    assert fixed["wheel_events"] == fixed["wheel_forwarded_to_below"]
    assert fixed["background_page_scrolls"] is True
    assert fixed["click_policy_unchanged"] is True
    # 纵向 + 横向滚轮都算滚轮
    assert fixed["wheel_events"] == 14
    # delta 守恒：放行的滚动量总和等于输入总和
    assert r["proof"]["delta_conservation"] is True
    assert fixed["wheel_delivered_delta"] == -600.0

    naive = r["naive"]
    assert naive["background_page_scrolls"] is False
    assert naive["wheel_swallowed_in_window"] == fixed["wheel_events"]
    assert r["proof"]["naive_swallow_demonstrated"] is True

    # 按钮事件仍按穿透掩码放行给下层，没有被错误地改成窗口吞掉
    assert fixed["button_events"] == 6
    assert fixed["button_events_transparent"] == 6
    for ev in r["events_fixed"]:
        if ev["type"] in mod.WHEEL_TYPES:
            assert ev["delivered_to_below"] is True
            assert ev["action"] == "wheel_forwarded"


def test_scroll_pass_custom_stream():
    r = mod.flw_scroll_pass({"stream": [
        {"type": "wheel", "x": 150, "y": 150, "delta": -100},
        {"type": "lbuttondown", "x": 150, "y": 150},
    ]})
    assert r["ok"] is True
    assert r["fixed"]["wheel_forwarded_to_below"] == 1
    assert r["fixed"]["button_events"] == 1


# --------------------------------------------------------------------------- #
#  修复 3：层级按置顶恢复
# --------------------------------------------------------------------------- #


def test_topmost_restore_reasserts_hwnd_topmost_every_toggle():
    r = mod.flw_topmost_restore(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True
    assert r["toggles"] == 4

    naive = r["naive"]
    assert naive["recreations"] == 4
    assert naive["drops_below_main_window"] == 4
    assert naive["window_invisible_to_user"] is True
    assert all(rec["visible_to_user"] is False for rec in r["naive_toggle_trace"])

    fixed = r["fixed"]
    assert fixed["recreations"] == 0
    assert fixed["hwnd_changed_every_toggle"] is False
    assert fixed["stable_hwnd"] == 1
    assert fixed["topmost_assertions"] == 4
    assert fixed["always_above_main_window"] is True
    assert all(rec["z_position"] == "HWND_TOPMOST" for rec in r["fixed_toggle_trace"])
    assert all(rec["visible_to_user"] is True for rec in r["fixed_toggle_trace"])


def test_topmost_restore_custom_toggle_count():
    r = mod.flw_topmost_restore({"toggles": [
        {"index": 0, "from": False, "to": True},
        {"index": 1, "from": True, "to": False},
    ]})
    assert r["ok"] is True
    assert r["toggles"] == 2
    assert r["fixed"]["topmost_assertions"] == 2
    assert r["naive"]["drops_below_main_window"] == 2


# --------------------------------------------------------------------------- #
#  修复 4：唤出按热区判定
# --------------------------------------------------------------------------- #


def test_hotzone_keeps_trigger_edge_hit_testable():
    r = mod.flw_hotzone(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    # 贴边停靠：窗口滑出右缘，仅留 8dp 可见边条
    assert r["docked_window_rect"]["l"] == 1912.0
    assert r["docked_window_rect"]["r"] == 2232.0
    # 热区条：屏幕右缘向内 24dp
    assert r["hotzone_rect"] == {"l": 1896.0, "t": 100.0, "r": 1920.0, "b": 280.0}

    naive = r["naive"]
    assert naive["hotzone_clickable"] is False
    assert naive["reveal_works"] is False
    fixed = r["fixed"]
    assert fixed["hotzone_clickable"] is True
    assert fixed["reveal_works"] is True
    assert r["proof"]["hotzone_contains_visible_strip"] is True

    by_name = {p["name"]: p for p in r["probes"]}
    assert by_name["on_visible_strip"]["fixed_hover_recognized"] is True
    assert by_name["on_visible_strip"]["naive_hover_recognized"] is False
    assert by_name["at_screen_edge"]["fixed_would_reveal"] is True
    assert by_name["far_from_edge"]["fixed_would_reveal"] is False


def test_hotzone_zero_peek_still_reveals():
    r = mod.flw_hotzone({"edge_peek": 0})
    assert r["ok"] is True
    assert r["fixed"]["hotzone_clickable"] is True
    assert r["fixed"]["reveal_works"] is True


# --------------------------------------------------------------------------- #
#  修复 5：坐标按屏幕换算
# --------------------------------------------------------------------------- #


def test_screen_convert_uses_per_monitor_origin_and_scale():
    r = mod.flw_screen_convert(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True

    mon_b = next(m for m in r["monitors"] if m["id"] == "mon-b")
    assert mon_b["origin_x"] == 1920.0
    assert mon_b["scale"] == 2.0

    # 副屏窗口本地 (200,150,520,330) -> 虚拟桌面物理 (2320,300,2960,660)
    assert r["b_window_virtual_rect"] == {"l": 2320.0, "t": 300.0,
                                          "r": 2960.0, "b": 660.0}
    assert r["proof"]["fixed_roundtrip_identity"] is True
    assert r["proof"]["fixed_frames_within_bounds"] is True
    for frame in r["frames"]:
        assert frame["roundtrip_ok"] is True
        assert frame["fixed_inside_monitor_bounds"] is True

    # 朴素路径按主屏 (origin 0, scale 1.0) 换算，副屏探针全部偏离
    assert r["naive"]["secondary_probe_misses"] == len(r["probes"])
    assert r["fixed"]["secondary_probe_hits"] == len(r["probes"])
    assert r["fixed"]["secondary_window_clickable"] is True
    for probe in r["probes"]:
        assert probe["fixed_hits_window"] is True
        assert probe["naive_hits_window"] is False

    # 朴素换算对副屏 bounds 产生正的越界量
    b_frames = [f for f in r["frames"] if f["monitor_id"] == "mon-b"]
    assert all(f["naive_overflow_px"] > 0 for f in b_frames)


def test_screen_convert_roundtrip_helpers():
    world = mod.canonical_world()
    mon_b = world[1]
    local = mod.make_rect(200, 150, 520, 330)
    virtual = mod.local_to_virtual(local, mon_b)
    back = mod.virtual_to_local(virtual, mon_b)
    for key in ("l", "t", "r", "b"):
        assert back[key] == pytest.approx(local[key])


# --------------------------------------------------------------------------- #
#  修复 6：开关按即时生效
# --------------------------------------------------------------------------- #


def test_toggle_now_applies_synchronously_with_zero_lag():
    r = mod.flw_toggle_now(1)
    assert r["ok"] is True
    assert r["proof"]["canonical_fixture_strong"] is True
    assert len(r["frames"]) == 5

    naive = r["naive"]
    assert naive["immediate"] is False
    assert naive["lag_frames"] == 1
    assert naive["state_mismatch_frames"] >= 1

    fixed = r["fixed"]
    assert fixed["immediate"] is True
    assert fixed["lag_frames"] == 0
    assert fixed["state_mismatch_frames"] == 0
    assert fixed["topmost_reassertions"] == 5
    assert fixed["mask_rebuilds"] == 5
    assert r["proof"]["fixed_every_frame_matches"] is True
    assert r["proof"]["close_button_served_under_both_states"] is True

    for frame in r["frames"]:
        assert frame["fixed_observed_clickthrough"] == frame["want_clickthrough"]
        assert frame["fixed_topmost_reasserted"] is True
        assert frame["fixed_close_button_hit"] is True


def test_toggle_now_custom_script():
    r = mod.flw_toggle_now({"script": [
        {"frame": 0, "want_clickthrough": False},
        {"frame": 1, "want_clickthrough": True},
    ]})
    assert r["ok"] is True
    assert r["fixed"]["state_mismatch_frames"] == 0
    assert r["naive"]["state_mismatch_frames"] == 1


# --------------------------------------------------------------------------- #
#  流水线：load / build / render / validate / metrics / audit / fallback /
#          determinism / replay
# --------------------------------------------------------------------------- #


def test_build_runs_all_fixes_and_replay_invariants():
    b = mod.build_floatingwin(1)
    assert b["ok"] is True
    assert b["summary"]["all_fixes_ok"] is True
    assert b["summary"]["replay_invariants_ok"] is True
    assert set(b["summary"]["fixes"]) == set(FIX_NAMES)
    assert len(b["scene"]["timeline"]) >= 15


def test_validate_checks_all_invariants():
    v = mod.validate_floatingwin(1)
    required_ids = {f"fix_{n}" for n in FIX_NAMES} | {
        "hit_exclude_holes", "scroll_wheel_forward", "topmost_reassert",
        "hotzone_reveal", "screen_per_monitor", "toggle_zero_lag",
        "timeline_replay_invariants",
    }
    assert v["ok"] is True
    assert v["errors"] == []
    assert required_ids <= {c["id"] for c in v["checks"]}
    assert all(c["passed"] for c in v["checks"])


def test_audit_six_checks_and_event_counts():
    au = mod.audit_floatingwin(1)
    assert au["ok"] is True
    assert len(au["checks"]) == 6
    assert all(c["passed"] for c in au["checks"])
    assert au["failed"] == []
    counts = au["event_type_counts"]
    assert counts.get("toggle_clickthrough") == 4
    assert counts.get("hit_test") == 3
    assert counts.get("monitor_move") == 1
    assert counts.get("dock_hide") == 2


def test_metrics_flat_key_indicators():
    mm = mod.metrics_floatingwin(1)
    json.dumps(mm, ensure_ascii=False)
    assert mm["ok"] is True
    assert mm["hit_close_button_clickable"] is True
    assert mm["hit_mask_partitions_window"] is True
    assert mm["scroll_wheel_forwarded"] == mm["scroll_wheel_events"] == 14
    assert mm["scroll_naive_wheel_swallowed"] == 14
    assert mm["topmost_fixed_assertions"] == 4
    assert mm["topmost_naive_drops"] == 4
    assert mm["hotzone_reveal_works"] is True
    assert mm["screen_fixed_probe_hits"] == 3
    assert mm["screen_naive_probe_misses"] == 3
    assert mm["screen_roundtrip_ok"] is True
    assert mm["screen_b_virtual_left"] == 2320.0
    assert mm["toggle_fixed_lag_frames"] == 0
    assert mm["toggle_naive_mismatch_frames"] >= 1
    assert mm["replay_invariants_ok"] is True


def test_fallback_six_resilience_cases():
    fb = mod.fallback_floatingwin(1)
    assert fb["ok"] is True
    assert fb["passed_cases"] == fb["total_cases"] == 6
    assert all(case["ok"] for case in fb["cases"].values())


def test_determinism_build_and_metrics_equal():
    d = mod.determinism_floatingwin(1)
    assert d["ok"] is True
    assert d["deterministic"] is True
    assert d["build_equal"] is True
    assert d["metrics_equal"] is True


def test_replay_default_matches_built_snapshot():
    rp = mod.replay_floatingwin(1)
    built = mod.build_floatingwin(1)
    assert rp["ok"] is True
    assert rp["matches_built_snapshot"] is True
    assert rp["replayed_events"] == len(built["scene"]["timeline"]) == 19


def test_replay_custom_events_tolerant():
    rt = mod.replay_floatingwin([
        {"type": "toggle_clickthrough", "to": True},
        {"type": "scroll_batch", "wheel": 3, "button": 1},
        {"type": "weird_unknown"},
        "garbage",
    ])
    assert rt["ok"] is True
    assert rt["ignored_events"] == 2
    assert rt["snapshot"]["toggle_count"] == 1
    assert rt["snapshot"]["wheel_forwarded"] == 3


def test_render_layout_tree_and_ascii_evidence():
    rnd = mod.render_floatingwin(1)
    assert rnd["ok"] is True
    roles = {node["role"] for node in rnd["layout_tree"]}
    assert {"screen", "monitor", "work_area", "floating_window",
            "close_button", "drag_handle", "transparent_mask",
            "scroll_router", "hotzone", "topmost_badge",
            "secondary_surface"} <= roles
    assert mod.SLUG in rnd["text"]
    assert "HWND_TOPMOST" in rnd["text"]
    assert all(rnd["rendered_fixes"].values())


def test_load_accepts_mapping_json_sequence_and_garbage():
    ld = mod.load_floatingwin({"seed": 5, "window_rect": [1, 2, 3, 4]})
    assert ld["ok"] is True and ld["seed"] == 5
    assert mod.load_floatingwin('{"seed": 9}')["seed"] == 9
    assert mod.load_floatingwin([{"type": "topology"}])["event_count"] == 1
    assert mod.load_floatingwin("not-json")["config"]["raw_text"] == "not-json"
    assert mod.load_floatingwin(object())["ok"] is True


# --------------------------------------------------------------------------- #
#  输入健壮性：各种奇葩输入都不得抛异常
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("call", [
    lambda: mod.flw_hit_exclude("garbage"),
    lambda: mod.flw_scroll_pass(None),
    lambda: mod.flw_topmost_restore([1, 2, 3]),
    lambda: mod.flw_hotzone(object()),
    lambda: mod.flw_screen_convert(-5),
    lambda: mod.flw_toggle_now("garbage"),
    lambda: mod.load_floatingwin(object()),
    lambda: mod.build_floatingwin({"seed": 3}),
    lambda: mod.validate_floatingwin(),
    lambda: mod.replay_floatingwin("not-a-list"),
    lambda: mod.audit_floatingwin(None),
    lambda: mod.metrics_floatingwin(0),
    lambda: mod.render_floatingwin(float("nan")),
    lambda: mod.fallback_floatingwin("x"),
    lambda: mod.determinism_floatingwin(None),
    lambda: mod.flw_screen_convert({"monitors": [{"scale": 0}, {"scale": 9}]}),
])
def test_weird_inputs_never_raise_and_stay_json_safe(call):
    result = call()
    assert isinstance(result, dict)
    json.dumps(result, ensure_ascii=False)
