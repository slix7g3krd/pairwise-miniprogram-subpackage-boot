import pytest
import web.subpkg as mod

CASES = [
    ("sub_preload_placeholder", (1,)),
    ("sub_task_dedup", (1,)),
    ("sub_param_ready", (1,)),
    ("sub_build_align", (1,)),
    ("sub_refcount", (1,)),
    ("sub_retry_state", (1,)),
    ("load_subpkg", (1,)),
    ("build_subpkg", (1,)),
    ("render_subpkg", (1,)),
    ("validate_subpkg", (1,)),
    ("metrics_subpkg", (1,)),
    ("audit_subpkg", (1,)),
    ("fallback_subpkg", (1,)),
    ("determinism_subpkg", (1,)),
    ("replay_subpkg", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
