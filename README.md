# pairwise-grid-inline-edit

## 领域

应用开发

## 主题

表格行内编辑提交语义与行复用

## 说明

提交按一次语义、行按稳定标识绑定、失败按原值回滚。

## 目录

- `web/__init__.py`
- `web/gridedit.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_gridedit.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
