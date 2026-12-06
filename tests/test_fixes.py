"""回归用例：对应六个用户反馈的修复点。"""

import copy
import json
import tempfile
from pathlib import Path

import pytest

import ai.promptfav as mod


def demo():
    return mod._demo_state(1)


def test_content_dedupe_same_content_only_one_entry():
    state = mod._new_state(0)
    gid = mod._create_group(state, "写作")
    p1, created1 = mod._add_prompt(state, "你好，{name}", group_id=gid)
    p2, created2 = mod._add_prompt(state, "  你好，{name}\n", group_id=gid)
    assert created1 is True
    assert created2 is False
    assert p1 == p2
    assert len(state["prompts"]) == 1
    assert state["stats"]["duplicates_blocked"] == 1
    assert state["prompts"][p1]["duplicate_hits"] == 1


def test_rename_group_keeps_prompts():
    state = demo()
    gid = next(iter(state["groups"]))
    before = copy.deepcopy(state["prompts"])
    mod.pfv_rename_identity(state, gid, "写作与文案")
    assert state["groups"][gid]["name"] == "写作与文案"
    assert set(state["prompts"]) == set(before)
    for pid, prompt in before.items():
        assert state["prompts"][pid]["content"] == prompt["content"]
        assert state["prompts"][pid]["group_id"] == prompt["group_id"]


def test_search_uses_index_not_scan():
    state = demo()
    report = mod._search_prompts(state, "邮件")
    assert report["index_used"] is True
    assert report["linear_scan"] is False
    assert len(report["results"]) == 1
    assert report["scanned"] < len(state["prompts"])
    # 索引与全量扫描结果一致
    linear = mod.fallback_promptfav(state, "邮件")
    assert [p["id"] for p in report["results"]] == [p["id"] for p in linear["results"]]


def test_search_index_hit_count_does_not_grow_with_corpus():
    state = mod._new_state(0)
    for i in range(300):
        mod._add_prompt(state, f"第 {i} 条：主题是写作与邮件" if i % 2 else f"第 {i} 条：主题是编程")
    report = mod._search_prompts(state, "邮件")
    # 只触碰包含查询词的倒排列表，而不是全部 300 条原文
    assert report["scanned"] <= 150
    assert report["index_used"]


def test_delete_group_requires_confirmation():
    state = demo()
    gid = next(iter(state["groups"]))
    prompts_before = copy.deepcopy(state["prompts"])
    first = mod.pfv_delete_confirm(state, gid, confirm=False)
    assert first["status"] == "confirmation_required"
    assert first["deleted"] is False
    assert first["prompt_count"] >= 1
    assert state["prompts"] == prompts_before
    second = mod.pfv_delete_confirm(state, gid, confirm=True)
    assert second["deleted"] is True
    assert gid not in state["groups"]


def test_insert_uses_template_literal_not_last_values():
    state = demo()
    pid = mod._first_prompt_id(state)
    state["prompts"][pid]["last_values"] = {"manager": "上次的值", "reason": "上次的原因"}
    text = mod.pfv_insert_template(state, pid)
    assert text == state["prompts"][pid]["content"]
    assert "{manager}" in text
    assert "上次的值" not in text
    # 显式传入新值时才替换
    applied = mod.pfv_insert_template(state, pid, values={"manager": "张三", "reason": "病假"}, apply_variables=True)
    assert "张三" in applied and "{manager}" not in applied


def test_recent_sort_orders_by_last_used():
    state = demo()
    order = [p["id"] for p in mod.pfv_recent_sort(state)]
    used = [p for p in state["prompts"].values() if p.get("last_used_at") is not None]
    unused = [p["id"] for p in state["prompts"].values() if p.get("last_used_at") is None]
    expected_used = sorted(used, key=lambda p: p["last_used_at"], reverse=True)
    assert order[: len(expected_used)] == [p["id"] for p in expected_used]
    assert set(order[len(expected_used):]) == set(unused)


def test_validate_and_determinism():
    state = demo()
    assert mod.validate_promptfav(state)["ok"] is True
    assert mod.determinism_promptfav(state)["deterministic"] is True


def test_load_and_rebuild_index_roundtrip():
    state = demo()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "favs.json"
        payload = copy.deepcopy(state)
        payload["search_index"] = {}  # 旧数据没有索引
        path.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        loaded = mod.load_promptfav(path)
    assert loaded["search_index"]
    assert len(loaded["prompts"]) == len(state["prompts"])
