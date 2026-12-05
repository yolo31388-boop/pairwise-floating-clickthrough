import pytest
import desktop.floatingwin as mod

CASES = [
    ("flw_hit_exclude", (1,)),
    ("flw_scroll_pass", (1,)),
    ("flw_topmost_restore", (1,)),
    ("flw_hotzone", (1,)),
    ("flw_screen_convert", (1,)),
    ("flw_toggle_now", (1,)),
    ("load_floatingwin", (1,)),
    ("build_floatingwin", (1,)),
    ("render_floatingwin", (1,)),
    ("validate_floatingwin", (1,)),
    ("metrics_floatingwin", (1,)),
    ("audit_floatingwin", (1,)),
    ("fallback_floatingwin", (1,)),
    ("determinism_floatingwin", (1,)),
    ("replay_floatingwin", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
