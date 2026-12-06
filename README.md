# pairwise-prompt-favorites

## 领域

应用开发

## 主题

提示词收藏与分组

## 说明

收藏按去重、改名按标识、插入按原文。

## 目录

- `ai/__init__.py`
- `ai/promptfav.py`：收藏与分组的核心实现，15 个入口全部可用
- `tests/test_promptfav.py`：15 个参数化契约用例
- `tests/test_fixes.py`：针对六个反馈的回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 修复点

| 反馈 | 修复 |
| --- | --- |
| 重复收藏同一条出现两条 | 内容空白归一化后取内容键，重复收藏只累计 `duplicate_hits` |
| 分组改名后组内提示词消失 | 提示词只通过 `group_id` 关联分组，改名仅更新分组 `name` |
| 收藏超过两百条后搜索卡三秒 | 维护 token 倒排索引，查询只求交倒排列表，不扫描全文 |
| 删除分组无二次确认 | 未确认返回 `confirmation_required` 且不改动数据，确认后才删除 |
| 插入时占位符被替换成上次的值 | 默认按模板原文插入，`last_values` 不参与；只有显式传值才渲染 |
| 排序不按最近使用 | 统一按 `last_used_at` 倒序，从未使用的排最后 |

## 运行

```bash
python -m pytest -q
```
