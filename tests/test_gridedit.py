import pytest
import web.gridedit as mod

CASES = [
    ("ged_commit_once", (1,)),
    ("ged_row_identity", (1,)),
    ("ged_fail_rollback", (1,)),
    ("ged_row_txn", (1,)),
    ("ged_dirty_clear", (1,)),
    ("ged_leave_confirm", (1,)),
    ("load_gridedit", (1,)),
    ("build_gridedit", (1,)),
    ("render_gridedit", (1,)),
    ("validate_gridedit", (1,)),
    ("metrics_gridedit", (1,)),
    ("audit_gridedit", (1,)),
    ("fallback_gridedit", (1,)),
    ("determinism_gridedit", (1,)),
    ("replay_gridedit", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
