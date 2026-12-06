# pairwise-prompt-favorites

## 领域

应用开发

## 主题

提示词收藏与分组

## 说明

收藏按去重、改名按标识、插入按原文。

## 目录

- `ai/__init__.py`
- `ai/promptfav.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_promptfav.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
