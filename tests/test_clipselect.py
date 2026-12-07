import pytest
import mobile.clipselect as mod

CASES = [
    ("vcs_handle_independent", (1,)),
    ("vcs_range_crop", (1,)),
    ("vcs_reverse_swap", (1,)),
    ("vcs_av_align", (1,)),
    ("vcs_thumb_frame", (1,)),
    ("vcs_preview_sync", (1,)),
    ("load_clipselect", (1,)),
    ("build_clipselect", (1,)),
    ("render_clipselect", (1,)),
    ("validate_clipselect", (1,)),
    ("metrics_clipselect", (1,)),
    ("audit_clipselect", (1,)),
    ("fallback_clipselect", (1,)),
    ("determinism_clipselect", (1,)),
    ("replay_clipselect", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
