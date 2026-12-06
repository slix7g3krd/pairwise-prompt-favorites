import pytest
import ai.promptfav as mod

CASES = [
    ("pfv_content_dedupe", (1,)),
    ("pfv_rename_identity", (1,)),
    ("pfv_search_index", (1,)),
    ("pfv_delete_confirm", (1,)),
    ("pfv_insert_template", (1,)),
    ("pfv_recent_sort", (1,)),
    ("load_promptfav", (1,)),
    ("build_promptfav", (1,)),
    ("render_promptfav", (1,)),
    ("validate_promptfav", (1,)),
    ("metrics_promptfav", (1,)),
    ("audit_promptfav", (1,)),
    ("fallback_promptfav", (1,)),
    ("determinism_promptfav", (1,)),
    ("replay_promptfav", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
