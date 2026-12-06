"""提示词收藏与分组。

修复要点：

1. 收藏按内容去重：内容做空白归一化后取 SHA-256 内容键，重复收藏只累计
   命中次数，不再产生第二条记录。
2. 分组改名按标识更新：只改 ``groups[group_id]["name"]``，提示词通过
   ``group_id`` 关联分组，改名不会触碰提示词。
3. 搜索按索引查询：维护倒排索引（token -> prompt_id），查询时只取
   倒排列表求交集，不在查询路径上扫描全部原文。
4. 删除分组按二次确认：未确认时只返回 ``confirmation_required``，不修改
   任何数据；确认后才删除分组及其提示词。
5. 插入按模板原文：默认原样返回收藏的模板，占位符保持原样；不会使用
   ``last_values`` 里的上一次值。只有显式 ``apply_variables=True`` 且传入
   ``values`` 时才替换占位符。
6. 排序按最近使用：按 ``last_used_at`` 倒序，从未使用过的排在最后。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from pathlib import Path

_CJK = "一-鿿"
_TOKEN_RE = re.compile(rf"[a-z0-9_]+|[{_CJK}]+", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}|\{\s*([^{}\s]+)\s*\}")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _now() -> float:
    return time.time()


def _normalize_content(content: object) -> str:
    """内容去重前统一空白，避免只差回车/连续空格的两条收藏。"""
    return re.sub(r"\s+", " ", str(content)).strip()


def _content_key(content: object) -> str:
    return hashlib.sha256(_normalize_content(content).encode("utf-8")).hexdigest()


def _extract_variables(content: object) -> list[str]:
    names: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(str(content)):
        name = match.group(1) or match.group(2)
        if name not in names:
            names.append(name)
    return names


def _tokenize(text: object) -> list[str]:
    """把文本切成检索 token。

    拉丁文按单词切分；中文同时切单字和双字，兼顾短查询和短语精度。
    """
    tokens: list[str] = []
    for part in _TOKEN_RE.findall(str(text).lower()):
        if re.fullmatch(rf"[{_CJK}]+", part):
            tokens.extend(part)
            tokens.extend(part[i : i + 2] for i in range(len(part) - 1))
        else:
            tokens.append(part)
    return tokens


def _prompt_text(prompt: dict) -> str:
    parts = [
        prompt.get("content", ""),
        prompt.get("title", ""),
        " ".join(str(v) for v in prompt.get("variables", []) or []),
        " ".join(str(t) for t in prompt.get("tags", []) or []),
    ]
    return " ".join(parts)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _id_order(identifier: str) -> tuple[str, int]:
    match = re.match(r"([a-z]+)(\d+)$", str(identifier))
    if match:
        return match.group(1), int(match.group(2))
    return str(identifier), -1


def _new_state(seed: int = 0) -> dict:
    return {
        "version": 1,
        "seed": int(seed),
        "groups": {},
        "prompts": {},
        "content_index": {},
        "search_index": {},
        "events": [],
        "stats": {
            "added": 0,
            "duplicates_blocked": 0,
            "renames": 0,
            "deletes": 0,
            "inserts": 0,
            "searches": 0,
            "uses": 0,
        },
        "counters": {"group": 0, "prompt": 0},
    }


def _is_state(value: object) -> bool:
    return (
        isinstance(value, dict)
        and "prompts" in value
        and "groups" in value
        and "content_index" in value
    )


def _ensure_defaults(state: dict) -> dict:
    template = _new_state(state.get("seed", 0))
    for key, default in template.items():
        state.setdefault(key, default)
    for key, default in template["stats"].items():
        state["stats"].setdefault(key, default)
    for key, default in template["counters"].items():
        state["counters"].setdefault(key, default)
    state.setdefault("search_index", {})
    state.setdefault("content_index", {})
    state.setdefault("events", [])
    return state


# ---------------------------------------------------------------------------
# 索引维护
# ---------------------------------------------------------------------------


def _index_prompt(state: dict, prompt_id: str) -> None:
    prompt = state["prompts"][prompt_id]
    for token in sorted(set(_tokenize(_prompt_text(prompt)))):
        bucket = state["search_index"].setdefault(token, [])
        if prompt_id not in bucket:
            bucket.append(prompt_id)


def _unindex_prompt(state: dict, prompt_id: str) -> None:
    empty = []
    for token, bucket in state["search_index"].items():
        if prompt_id in bucket:
            bucket.remove(prompt_id)
        if not bucket:
            empty.append(token)
    for token in empty:
        del state["search_index"][token]


def _rebuild_index(state: dict) -> None:
    state["search_index"] = {}
    state["content_index"] = {}
    for prompt_id in sorted(state["prompts"], key=_id_order):
        content_index = state["content_index"]
        content_index[_content_key(state["prompts"][prompt_id].get("content", ""))] = prompt_id
        _index_prompt(state, prompt_id)


def _ensure_index(state: dict) -> None:
    if state["prompts"] and not state["search_index"]:
        _rebuild_index(state)


# ---------------------------------------------------------------------------
# 分组与收藏的增删改
# ---------------------------------------------------------------------------


def _create_group(state: dict, name: str, at: float | None = None) -> str:
    name = str(name).strip()
    if not name:
        raise ValueError("分组名称不能为空")
    state["counters"]["group"] += 1
    group_id = f"g{state['counters']['group']}"
    state["groups"][group_id] = {
        "id": group_id,
        "name": name,
        "created_at": float(at if at is not None else _now()),
    }
    state["events"].append({"type": "group_add", "group_id": group_id, "at": state["groups"][group_id]["created_at"]})
    return group_id


def _add_prompt(
    state: dict,
    content: object,
    title: str = "",
    group_id: str | None = None,
    tags: list[str] | None = None,
    variables: list[str] | None = None,
    at: float | None = None,
    prompt_id: str | None = None,
) -> tuple[str, bool]:
    """新增收藏；按内容去重。返回 ``(prompt_id, 是否真正新增)``。"""
    content = str(content)
    normalized = _normalize_content(content)
    if not normalized:
        raise ValueError("收藏内容不能为空")
    key = _content_key(content)
    existing = state["content_index"].get(key)
    if existing is not None:
        prompt = state["prompts"][existing]
        prompt["duplicate_hits"] = int(prompt.get("duplicate_hits", 0)) + 1
        state["stats"]["duplicates_blocked"] += 1
        state["events"].append(
            {
                "type": "duplicate_blocked",
                "prompt_id": existing,
                "at": float(at if at is not None else _now()),
            }
        )
        return existing, False

    if group_id is not None and group_id not in state["groups"]:
        raise KeyError(f"未知分组: {group_id}")

    state["counters"]["prompt"] += 1
    if prompt_id is None:
        prompt_id = f"p{state['counters']['prompt']}"
        while prompt_id in state["prompts"]:
            state["counters"]["prompt"] += 1
            prompt_id = f"p{state['counters']['prompt']}"
    prompt_id = str(prompt_id)
    if prompt_id in state["prompts"]:
        raise ValueError(f"收藏标识重复: {prompt_id}")
    created_at = float(at if at is not None else _now())
    prompt = {
        "id": prompt_id,
        "content": content,
        "title": str(title or ""),
        "group_id": group_id,
        "variables": list(variables) if variables is not None else _extract_variables(content),
        "tags": list(tags or []),
        "created_at": created_at,
        "last_used_at": None,
        "use_count": 0,
        "duplicate_hits": 0,
        "last_values": {},
    }
    state["prompts"][prompt_id] = prompt
    state["content_index"][key] = prompt_id
    _index_prompt(state, prompt_id)
    state["stats"]["added"] += 1
    state["events"].append({"type": "prompt_add", "prompt_id": prompt_id, "at": created_at})
    return prompt_id, True


def _delete_prompt(state: dict, prompt_id: str) -> dict:
    prompt = state["prompts"].pop(prompt_id)
    key = _content_key(prompt.get("content", ""))
    if state["content_index"].get(key) == prompt_id:
        del state["content_index"][key]
    _unindex_prompt(state, prompt_id)
    state["stats"]["deletes"] += 1
    state["events"].append({"type": "prompt_delete", "prompt_id": prompt_id, "at": _now()})
    return prompt


def _delete_group(state: dict, group_id: str) -> list[str]:
    if group_id not in state["groups"]:
        raise KeyError(f"未知分组: {group_id}")
    removed = [
        prompt_id
        for prompt_id, prompt in state["prompts"].items()
        if prompt.get("group_id") == group_id
    ]
    for prompt_id in removed:
        _delete_prompt(state, prompt_id)
    del state["groups"][group_id]
    state["stats"]["deletes"] += 1
    state["events"].append({"type": "group_delete", "group_id": group_id, "at": _now()})
    return removed


def _rename_group(state: dict, group_id: str, new_name: str) -> dict:
    """按分组标识改名；提示词通过 group_id 关联，完全不受影响。"""
    group = state["groups"].get(group_id)
    if group is None:
        raise KeyError(f"未知分组: {group_id}")
    name = str(new_name).strip()
    if not name:
        raise ValueError("分组名称不能为空")
    old_name = group.get("name")
    group["name"] = name
    state["stats"]["renames"] += 1
    state["events"].append(
        {
            "type": "group_rename",
            "group_id": group_id,
            "old_name": old_name,
            "new_name": name,
            "at": _now(),
        }
    )
    return group


def _record_use(state: dict, prompt_id: str, at: float | None = None) -> None:
    prompt = state["prompts"][prompt_id]
    stamp = float(at if at is not None else _now())
    prompt["last_used_at"] = stamp
    prompt["use_count"] = int(prompt.get("use_count", 0)) + 1
    state["stats"]["uses"] += 1
    state["events"].append({"type": "use", "prompt_id": prompt_id, "at": stamp})


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def _recent_key(prompt: dict) -> tuple[float, float, tuple[str, int]]:
    last_used = prompt.get("last_used_at")
    return (
        float(last_used) if last_used is not None else -1.0,
        float(prompt.get("created_at", 0.0)),
        _id_order(prompt.get("id", "")),
    )


def _sorted_prompts(state: dict) -> list[dict]:
    prompts = [copy.deepcopy(p) for p in state["prompts"].values()]
    prompts.sort(key=_recent_key, reverse=True)
    return prompts


def _search_prompts(state: dict, query: str) -> dict:
    """倒排索引查询；返回带索引统计的报告。"""
    _ensure_index(state)
    terms = sorted(set(_tokenize(query)))
    if not terms:
        results = _sorted_prompts(state)
        return {
            "query": query,
            "terms": [],
            "index_used": True,
            "linear_scan": False,
            "scanned": 0,
            "candidates": len(results),
            "results": results,
        }

    postings = {term: state["search_index"].get(term, []) for term in terms}
    # 查询只触碰包含 query token 的倒排列表，不遍历提示词全文。
    touched: set[str] = set()
    for bucket in postings.values():
        touched.update(bucket)
    scanned = len(touched)
    # 从最短的倒排列表开始求交，命中越稀疏越省。
    ordered_terms = sorted(terms, key=lambda term: len(postings[term]))
    if any(not postings[term] for term in ordered_terms):
        matched_ids: set[str] = set()
    else:
        matched_ids = set(postings[ordered_terms[0]])
        for term in ordered_terms[1:]:
            matched_ids &= set(postings[term])

    results = [
        copy.deepcopy(state["prompts"][prompt_id])
        for prompt_id in matched_ids
        if prompt_id in state["prompts"]
    ]
    results.sort(key=_recent_key, reverse=True)
    state["stats"]["searches"] += 1
    state["events"].append(
        {
            "type": "search",
            "query": str(query),
            "terms": terms,
            "hits": len(results),
            "scanned": scanned,
            "index_used": True,
            "at": _now(),
        }
    )
    return {
        "query": query,
        "terms": terms,
        "index_used": True,
        "linear_scan": False,
        "scanned": scanned,
        "candidates": len(matched_ids),
        "results": results,
    }


def _linear_search(state: dict, query: str) -> dict:
    """兜底：索引不可用时才逐条扫描原文。"""
    terms = sorted(set(_tokenize(query)))
    results = []
    for prompt in state["prompts"].values():
        if terms:
            haystack = set(_tokenize(_prompt_text(prompt)))
            if all(term in haystack for term in terms):
                results.append(copy.deepcopy(prompt))
        else:
            results.append(copy.deepcopy(prompt))
    results.sort(key=_recent_key, reverse=True)
    return {
        "query": query,
        "terms": terms,
        "index_used": False,
        "linear_scan": True,
        "scanned": len(state["prompts"]),
        "candidates": len(results),
        "results": results,
    }


def _render_template(template: str, values: dict) -> str:
    def replace(match: re.Match) -> str:
        name = match.group(1) or match.group(2)
        return str(values[name]) if name in values else match.group(0)

    return _PLACEHOLDER_RE.sub(replace, template)


def _insert_template(
    state: dict,
    prompt_id: str,
    values: dict | None = None,
    apply_variables: bool = False,
) -> str:
    prompt = state["prompts"].get(prompt_id)
    if prompt is None:
        raise KeyError(f"未知收藏: {prompt_id}")
    template = str(prompt.get("content", ""))
    # 默认按模板原文插入：不使用 prompt["last_values"]，占位符保持原样。
    if apply_variables and values:
        text = _render_template(template, values)
    else:
        text = template
    state["stats"]["inserts"] += 1
    state["events"].append(
        {
            "type": "insert",
            "prompt_id": prompt_id,
            "applied": bool(apply_variables and values),
            "at": _now(),
        }
    )
    return text


def _resolve_prompt_id(state: dict, prompt_id: str | None) -> str | None:
    """允许用导入时的原始 id 引用收藏。"""
    if prompt_id is None:
        return _first_prompt_id(state)
    prompt_id = str(prompt_id)
    if prompt_id in state["prompts"]:
        return prompt_id
    return state.get("external_ids", {}).get(prompt_id)


def _first_prompt_id(state: dict) -> str | None:
    if not state["prompts"]:
        return None
    return min(state["prompts"], key=_id_order)


# ---------------------------------------------------------------------------
# 演示数据
# ---------------------------------------------------------------------------


def _demo_state(seed: int = 1) -> dict:
    """构造确定性的演示收藏集，时间戳由 seed 派生，便于复现。"""
    seed = int(seed)
    state = _new_state(seed)
    base = 1_700_000_000 + (seed % 100_000) * 10

    g_writing = _create_group(state, "写作", at=base + 1)
    g_code = _create_group(state, "编程", at=base + 2)
    g_translate = _create_group(state, "翻译", at=base + 3)
    g_temp = _create_group(state, "临时", at=base + 4)

    p_mail, _ = _add_prompt(
        state,
        "请帮我写一封请假邮件，收件人是{manager}，请假原因{reason}。",
        title="请假邮件",
        group_id=g_writing,
        tags=["邮件", "写作"],
        at=base + 10,
    )
    # 同一模板（仅首尾空白不同）被重复收藏，必须被内容键拦截。
    _, created = _add_prompt(
        state,
        "  请帮我写一封请假邮件，收件人是{manager}，请假原因{reason}。\n",
        title="请假邮件副本",
        group_id=g_writing,
        tags=["邮件"],
        at=base + 11,
    )
    assert not created
    p_code, _ = _add_prompt(
        state,
        "用 Python 写一个快速排序，输入 {items}。",
        title="快速排序",
        group_id=g_code,
        tags=["编程", "排序"],
        at=base + 12,
    )
    p_translate, _ = _add_prompt(
        state,
        "把下面的英文翻译成中文：{text}。",
        title="英译中",
        group_id=g_translate,
        tags=["翻译"],
        at=base + 13,
    )
    p_copy, _ = _add_prompt(
        state,
        "为产品写一段 50 字以内的宣传文案，主题是{theme}。",
        title="宣传文案",
        group_id=g_writing,
        tags=["写作", "文案"],
        at=base + 14,
    )
    p_temp, _ = _add_prompt(
        state,
        "这是一条临时收藏。",
        title="临时",
        group_id=g_temp,
        tags=["临时"],
        at=base + 15,
    )

    _record_use(state, p_code, base + 30)
    _record_use(state, p_copy, base + 20)
    _record_use(state, p_mail, base + 50)
    # 模拟历史遗留的上一次变量值；插入时默认绝不使用它们。
    state["prompts"][p_mail]["last_values"] = {
        "manager": "上一次的收件人",
        "reason": "上一次的原因",
    }
    state["prompts"][p_temp]["last_values"] = {}
    return state


# ---------------------------------------------------------------------------
# 入口：六个修复点
# ---------------------------------------------------------------------------


def pfv_content_dedupe(source=None, *items, **kwargs):
    """收藏按内容去重。

    - 传状态字典：把后续 item 加入状态并返回状态；
    - 传收藏列表：返回去重后的列表；
    - 传种子或空：对演示数据执行一次重复收藏并返回状态。
    """
    if _is_state(source):
        for item in items:
            spec = _as_prompt_spec(item)
            _add_prompt(
                state=source,
                content=spec.get("content", ""),
                title=spec.get("title", ""),
                group_id=spec.get("group_id"),
                tags=spec.get("tags"),
                variables=spec.get("variables"),
            )
        return source

    if isinstance(source, (list, tuple)):
        records = list(source) + [
            _as_prompt_spec(item) for item in items
        ]
        seen: dict[str, dict] = {}
        deduped: list = []
        for record in records:
            spec = _as_prompt_spec(record)
            content = spec.get("content", "")
            key = _content_key(content)
            if key in seen:
                original = seen[key]
                if isinstance(original, dict):
                    original["duplicate_hits"] = int(original.get("duplicate_hits", 0)) + 1
                continue
            if isinstance(record, dict):
                record.setdefault("duplicate_hits", 0)
            seen[key] = record
            deduped.append(record)
        return deduped

    state = _demo_state(int(source) if isinstance(source, int) else 1)
    for item in items:
        spec = _as_prompt_spec(item)
        _add_prompt(
            state,
            spec.get("content", ""),
            title=spec.get("title", ""),
            group_id=spec.get("group_id"),
            tags=spec.get("tags"),
        )
    return state


def pfv_rename_identity(source=None, group_id=None, new_name=None, *args, **kwargs):
    """分组改名按标识更新。

    传状态时返回改名后的状态；传种子时对演示数据的“写作”分组改名后返回状态。
    """
    if isinstance(source, (list, tuple)):
        groups = source
        if not groups:
            return groups
        target = None
        for group in groups:
            if isinstance(group, dict) and group.get("id") == group_id:
                target = group
                break
        if target is None and group_id is None:
            target = groups[0]
        if target is None:
            raise KeyError(f"未知分组: {group_id}")
        if new_name is not None:
            target["name"] = str(new_name).strip() or target.get("name")
        return groups

    if _is_state(source):
        state = source
        target_id = group_id
        if target_id is None and state["groups"]:
            target_id = next(iter(state["groups"]))
        if target_id not in state["groups"]:
            raise KeyError(f"未知分组: {target_id}")
        if new_name is None:
            # 未给新名称时保持原名称，但只允许通过标识命中分组。
            return state
        _rename_group(state, target_id, new_name)
        return state

    state = _demo_state(int(source) if isinstance(source, int) else 1)
    if group_id is None:
        group_id = next(iter(state["groups"]))
    _rename_group(state, group_id, new_name or "写作与文案")
    return state


def pfv_search_index(source=None, query=None, *args, **kwargs):
    """搜索按索引查询，返回命中的收藏列表。"""
    if _is_state(source):
        state = source
    elif isinstance(source, (list, tuple)):
        state = _state_from_prompts(source)
    else:
        state = _demo_state(int(source) if isinstance(source, int) else 1)

    if query is None:
        query = "邮件" if not _is_state(source) else ""
    report = _search_prompts(state, str(query))
    return report["results"]


def pfv_delete_confirm(source=None, target_id=None, *args, confirm=False, **kwargs):
    """删除分组（或单条收藏）必须二次确认；未确认时不改动数据。"""
    if _is_state(source):
        state = source
        if target_id is None:
            target_id = next(reversed(state["groups"]), None) if state["groups"] else None
        return _delete_target(state, target_id, confirm=confirm)

    if isinstance(source, (list, tuple)):
        records = list(source)
        if not confirm:
            return {
                "target_id": target_id,
                "target_type": "prompt",
                "prompt_count": 1 if target_id else 0,
                "deleted": False,
                "status": "confirmation_required",
            }
        removed = []
        for record in records:
            if isinstance(record, dict) and record.get("id") == target_id:
                removed.append(record)
        for record in removed:
            records.remove(record)
        return {
            "target_id": target_id,
            "target_type": "prompt",
            "prompt_count": len(removed),
            "deleted": bool(removed),
            "status": "deleted" if removed else "not_found",
        }

    state = _demo_state(int(source) if isinstance(source, int) else 1)
    target_id = target_id or (next(reversed(state["groups"]), None) if state["groups"] else None)
    before = len(state["prompts"])
    first = _delete_target(state, target_id, confirm=False)
    second = _delete_target(state, target_id, confirm=True)
    return {
        "target_id": target_id,
        "prompt_count": first.get("prompt_count", 0),
        "before_prompts": before,
        "after_prompts": len(state["prompts"]),
        "first_attempt": first,
        "second_attempt": second,
        "deleted": second.get("deleted", False),
    }


def pfv_insert_template(source=None, prompt_id=None, *args, values=None, apply_variables=False, **kwargs):
    """按模板原文插入；占位符保持原样，不受上一次变量值影响。"""
    if isinstance(source, str):
        return source
    if isinstance(source, dict) and not _is_state(source):
        return str(source.get("content", ""))
    if isinstance(source, (list, tuple)):
        record = None
        for item in source:
            if isinstance(item, dict) and (prompt_id is None or item.get("id") == prompt_id):
                record = item
                break
        return str(record.get("content", "")) if record else ""

    if _is_state(source):
        state = source
        pid = _resolve_prompt_id(state, prompt_id)
        if pid is None:
            return ""
        return _insert_template(state, pid, values=values, apply_variables=apply_variables)

    state = _demo_state(int(source) if isinstance(source, int) else 1)
    pid = prompt_id or _first_prompt_id(state)
    return _insert_template(state, pid, values=values, apply_variables=apply_variables)


def pfv_recent_sort(source=None, limit=None, *args, **kwargs):
    """按最近使用排序，最近用过的在前，从未使用的排在最后。"""
    if _is_state(source):
        state = source
    elif isinstance(source, (list, tuple)):
        records = [record for record in source if isinstance(record, dict)]
        records.sort(key=_recent_key, reverse=True)
        return records[:limit] if isinstance(limit, int) and limit >= 0 else records
    else:
        state = _demo_state(int(source) if isinstance(source, int) else 1)

    prompts = _sorted_prompts(state)
    if isinstance(limit, int) and limit >= 0:
        return prompts[:limit]
    return prompts


# ---------------------------------------------------------------------------
# 配套入口
# ---------------------------------------------------------------------------


def _as_prompt_spec(item) -> dict:
    if isinstance(item, dict):
        return item
    if isinstance(item, str):
        return {"content": item}
    return {"content": str(item)}


def _state_from_prompts(records) -> dict:
    state = _new_state(0)
    by_original_id: dict[str, str] = {}
    group_map: dict[str, str] = {}
    for record in records or []:
        spec = _as_prompt_spec(record)
        group_ref = spec.get("group_id") or spec.get("group")
        if group_ref is not None:
            if group_ref not in state["groups"]:
                if not str(group_ref).startswith("g") or str(group_ref).isdigit():
                    if group_ref not in group_map:
                        group_map[group_ref] = _create_group(state, str(group_ref))
                    group_ref = group_map[group_ref]
                else:
                    group_map[group_ref] = str(group_ref)
                    state["groups"].setdefault(
                        str(group_ref),
                        {
                            "id": str(group_ref),
                            "name": str(spec.get("group_name") or group_ref),
                            "created_at": float(spec.get("created_at", 0.0)),
                        },
                    )
        original_id = spec.get("id")
        new_id, _ = _add_prompt(
            state,
            spec.get("content", ""),
            title=spec.get("title", ""),
            group_id=str(group_ref) if group_ref is not None else None,
            tags=spec.get("tags"),
            variables=spec.get("variables"),
            at=spec.get("created_at"),
            prompt_id=original_id,
        )
        if original_id is not None:
            by_original_id[str(original_id)] = new_id
    if by_original_id:
        state["external_ids"] = by_original_id
    return state


def _delete_target(state: dict, target_id: str | None, confirm: bool) -> dict:
    if target_id is None:
        return {"target_id": None, "target_type": None, "deleted": False, "status": "not_found"}

    target_id = str(target_id)
    if target_id in state["groups"]:
        prompt_count = sum(
            1
            for prompt in state["prompts"].values()
            if prompt.get("group_id") == target_id
        )
        if not confirm:
            return {
                "target_id": target_id,
                "target_type": "group",
                "prompt_count": prompt_count,
                "deleted": False,
                "status": "confirmation_required",
            }
        removed = _delete_group(state, target_id)
        return {
            "target_id": target_id,
            "target_type": "group",
            "prompt_count": len(removed),
            "removed_prompt_ids": removed,
            "deleted": True,
            "status": "deleted",
        }

    resolved = _resolve_prompt_id(state, target_id) or target_id
    if resolved in state["prompts"]:
        if not confirm:
            return {
                "target_id": target_id,
                "target_type": "prompt",
                "prompt_count": 1,
                "deleted": False,
                "status": "confirmation_required",
            }
        _delete_prompt(state, resolved)
        return {
            "target_id": target_id,
            "target_type": "prompt",
            "prompt_count": 1,
            "deleted": True,
            "status": "deleted",
        }

    return {"target_id": target_id, "target_type": None, "deleted": False, "status": "not_found"}


def _state_for_report(source=None) -> dict:
    if _is_state(source):
        return source
    if isinstance(source, (list, tuple)):
        return _state_from_prompts(source)
    if isinstance(source, (dict, str, Path)):
        try:
            if isinstance(source, dict):
                return _build_from_config(source)
            path = Path(source)
            if path.exists() and path.is_file():
                return load_promptfav(path)
        except (OSError, ValueError):
            pass
    return _demo_state(int(source) if isinstance(source, int) else 1)


def _build_from_config(config: dict) -> dict:
    state = _new_state(int(config.get("seed", 0)))
    group_map: dict[str, str] = {}
    for group in config.get("groups", []) or []:
        if isinstance(group, dict):
            name = group.get("name", "")
            created = group.get("created_at")
            group_id = _create_group(state, name, at=created)
            if group.get("id") is not None:
                group_map[str(group["id"])] = group_id
            group_map[name] = group_id
        else:
            group_id = _create_group(state, str(group))
            group_map[str(group)] = group_id
    for prompt in config.get("prompts", []) or []:
        spec = _as_prompt_spec(prompt)
        group_ref = spec.get("group_id") or spec.get("group")
        if group_ref is not None:
            group_ref = group_map.get(str(group_ref), group_ref)
        _add_prompt(
            state,
            spec.get("content", ""),
            title=spec.get("title", ""),
            group_id=str(group_ref) if group_ref is not None else None,
            tags=spec.get("tags"),
            variables=spec.get("variables"),
            at=spec.get("created_at"),
        )
    for event in config.get("events", []) or []:
        if isinstance(event, dict):
            state["events"].append(dict(event))
    for prompt in config.get("uses", []) or []:
        if isinstance(prompt, dict) and prompt.get("prompt_id") in state["prompts"]:
            _record_use(state, prompt["prompt_id"], prompt.get("at"))
    return state


def load_promptfav(source=None):
    """加载收藏状态。

    支持状态字典、收藏列表、JSON 文件路径或 JSON 文本；传种子时返回确定性
    演示状态。加载后会重建索引，避免旧数据把搜索退化成全量扫描。
    """
    if source is None:
        return _new_state(0)
    if isinstance(source, int):
        return _demo_state(source)
    if _is_state(source):
        state = _ensure_defaults(copy.deepcopy(source))
        _rebuild_index(state)
        return state
    if isinstance(source, (list, tuple)):
        return _state_from_prompts(source)
    if isinstance(source, dict):
        return _build_from_config(source)
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.exists() and path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
        else:
            payload = json.loads(str(source))
        if _is_state(payload):
            state = _ensure_defaults(payload)
            _rebuild_index(state)
            return state
        if isinstance(payload, dict):
            return _build_from_config(payload)
        if isinstance(payload, list):
            return _state_from_prompts(payload)
        raise ValueError("无法识别的收藏数据")
    raise TypeError(f"无法加载类型: {type(source)!r}")


def build_promptfav(config=None):
    """从配置构建收藏状态；传种子时返回演示状态。"""
    if config is None:
        return _new_state(0)
    if isinstance(config, int):
        return _demo_state(config)
    if _is_state(config):
        return load_promptfav(config)
    if isinstance(config, dict):
        return _build_from_config(config)
    if isinstance(config, (list, tuple)):
        return _state_from_prompts(config)
    return load_promptfav(config)


def render_promptfav(source=None, *args, **kwargs):
    """渲染收藏概览文本。"""
    state = _state_for_report(source)
    lines = ["提示词收藏概览", f"分组数: {len(state['groups'])}"]
    for group_id, group in sorted(state["groups"].items(), key=lambda kv: _id_order(kv[0])):
        count = sum(
            1 for prompt in state["prompts"].values() if prompt.get("group_id") == group_id
        )
        lines.append(f"  - {group.get('name', '')} ({count} 条)")
    lines.append(f"收藏数: {len(state['prompts'])}")
    lines.append(f"索引词条: {len(state.get('search_index', {}))}")
    recent = _sorted_prompts(state)[:5]
    if recent:
        lines.append("最近使用:")
        for prompt in recent:
            used = prompt.get("last_used_at")
            stamp = "未使用" if used is None else time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(float(used))
            )
            lines.append(
                f"  - [{prompt.get('id')}] {prompt.get('title') or '无标题'} ({stamp})"
            )
    return "\n".join(lines)


def validate_promptfav(source=None):
    """校验收藏数据与索引的一致性。"""
    state = _state_for_report(source)
    errors: list[str] = []
    warnings: list[str] = []

    for group_id, group in state["groups"].items():
        if group.get("id") != group_id:
            errors.append(f"分组 {group_id} 的 id 字段不一致")
        if not str(group.get("name", "")).strip():
            errors.append(f"分组 {group_id} 名称为空")

    seen_contents: dict[str, str] = {}
    for prompt_id, prompt in state["prompts"].items():
        if prompt.get("id") != prompt_id:
            errors.append(f"收藏 {prompt_id} 的 id 字段不一致")
        if not _normalize_content(prompt.get("content", "")):
            errors.append(f"收藏 {prompt_id} 内容为空")
        group_id = prompt.get("group_id")
        if group_id is not None and group_id not in state["groups"]:
            errors.append(f"收藏 {prompt_id} 引用了不存在的分组 {group_id}")
        key = _content_key(prompt.get("content", ""))
        if key in seen_contents:
            errors.append(
                f"收藏 {prompt_id} 与 {seen_contents[key]} 内容重复，去重索引被破坏"
            )
        seen_contents[key] = prompt_id
        if not prompt.get("title"):
            warnings.append(f"收藏 {prompt_id} 没有标题")

    for key, prompt_id in state.get("content_index", {}).items():
        prompt = state["prompts"].get(prompt_id)
        if prompt is None:
            errors.append(f"内容索引指向不存在的收藏 {prompt_id}")
        elif _content_key(prompt.get("content", "")) != key:
            errors.append(f"内容索引键与收藏 {prompt_id} 内容不匹配")

    if state["prompts"] and not state.get("search_index"):
        errors.append("搜索索引为空")

    for token, bucket in state.get("search_index", {}).items():
        for prompt_id in bucket:
            if prompt_id not in state["prompts"]:
                errors.append(f"搜索索引 {token!r} 指向不存在的收藏 {prompt_id}")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "counts": {"groups": len(state["groups"]), "prompts": len(state["prompts"])},
    }


def metrics_promptfav(source=None, *args, **kwargs):
    """收藏与搜索索引指标。"""
    state = _state_for_report(source)
    prompts = state["prompts"]
    last_values = [p["last_used_at"] for p in prompts.values() if p.get("last_used_at") is not None]
    per_group: dict[str, int] = {}
    for group_id, group in state["groups"].items():
        per_group[group.get("name", group_id)] = sum(
            1 for prompt in prompts.values() if prompt.get("group_id") == group_id
        )
    return {
        "groups": len(state["groups"]),
        "prompts": len(prompts),
        "unique_contents": len(state.get("content_index", {})),
        "duplicates_blocked": state["stats"].get("duplicates_blocked", 0),
        "search_terms": len(state.get("search_index", {})),
        "events": len(state.get("events", [])),
        "uses": state["stats"].get("uses", 0),
        "searches": state["stats"].get("searches", 0),
        "inserts": state["stats"].get("inserts", 0),
        "never_used": len(prompts) - len(last_values),
        "prompts_per_group": per_group,
        "latest_use": max(last_values) if last_values else None,
    }


def audit_promptfav(source=None, *args, **kwargs):
    """审计收藏数据，输出可操作的发现。"""
    state = _state_for_report(source)
    findings: list[dict] = []
    for group_id, group in state["groups"].items():
        count = sum(1 for p in state["prompts"].values() if p.get("group_id") == group_id)
        if count == 0:
            findings.append(
                {"level": "warning", "code": "empty_group", "group_id": group_id,
                 "message": f"分组 {group.get('name', group_id)} 没有收藏"}
            )
    for prompt_id, prompt in state["prompts"].items():
        if prompt.get("last_used_at") is None:
            findings.append(
                {"level": "info", "code": "never_used", "prompt_id": prompt_id,
                 "message": f"收藏 {prompt.get('title') or prompt_id} 从未使用"}
            )
        variables = _extract_variables(prompt.get("content", ""))
        if variables and not prompt.get("variables"):
            findings.append(
                {"level": "warning", "code": "variables_missing", "prompt_id": prompt_id,
                 "message": f"收藏 {prompt_id} 含占位符但未记录变量"}
            )
    if state["prompts"] and not state.get("search_index"):
        findings.append(
            {"level": "error", "code": "index_missing", "message": "搜索索引缺失"}
        )
    errors = [f for f in findings if f["level"] == "error"]
    return {
        "ok": not errors,
        "findings": findings,
        "summary": {
            "groups": len(state["groups"]),
            "prompts": len(state["prompts"]),
            "warnings": sum(1 for f in findings if f["level"] == "warning"),
            "infos": sum(1 for f in findings if f["level"] == "info"),
        },
    }


def fallback_promptfav(source=None, query=None, *args, **kwargs):
    """索引不可用时的兜底全量扫描，返回与索引查询兼容的结果结构。"""
    if _is_state(source):
        state = source
    elif isinstance(source, (list, tuple)):
        state = _state_from_prompts(source)
    else:
        state = _demo_state(int(source) if isinstance(source, int) else 1)
    if query is None:
        query = "邮件" if not _is_state(source) else ""
    report = _linear_search(state, str(query))
    report["mode"] = "linear_scan"
    return report


def determinism_promptfav(source=None, *args, **kwargs):
    """对同一输入执行两遍固定流水线，比较序列化结果。"""
    if _is_state(source):
        base = copy.deepcopy(source)
    elif isinstance(source, (list, tuple)):
        base = _state_from_prompts(source)
    else:
        base = _demo_state(int(source) if isinstance(source, int) else 1)

    def run(state: dict) -> str:
        state = copy.deepcopy(state)
        _search_prompts(state, "邮件")
        prompt_id = _first_prompt_id(state)
        if prompt_id is not None:
            _insert_template(state, prompt_id)
        _sorted_prompts(state)
        # 事件带墙钟时间戳，不参与确定性比较。
        comparable = {key: value for key, value in state.items() if key != "events"}
        return _canonical(comparable)

    first = run(base)
    second = run(base)
    return {
        "deterministic": first == second,
        "digest": hashlib.sha256(first.encode("utf-8")).hexdigest()[:16],
        "checks": ["search", "insert", "sort"],
        "seed": base.get("seed"),
    }


def replay_promptfav(source=None, *args, **kwargs):
    """从事件日志回放使用记录，重建最近使用排序。"""
    state = copy.deepcopy(_state_for_report(source))
    for prompt in state["prompts"].values():
        prompt["last_used_at"] = None
        prompt["use_count"] = 0

    use_events = [
        event
        for event in state.get("events", [])
        if isinstance(event, dict) and event.get("type") == "use"
        and event.get("prompt_id") in state["prompts"]
    ]
    use_events.sort(key=lambda event: float(event.get("at", 0.0)))
    for event in use_events:
        prompt = state["prompts"][event["prompt_id"]]
        prompt["last_used_at"] = float(event.get("at", 0.0))
        prompt["use_count"] = int(prompt.get("use_count", 0)) + 1

    ordered = _sorted_prompts(state)
    return {
        "replayed": len(use_events),
        "order": [prompt["id"] for prompt in ordered],
        "last_used_at": {
            prompt_id: prompt["last_used_at"]
            for prompt_id, prompt in state["prompts"].items()
        },
    }
