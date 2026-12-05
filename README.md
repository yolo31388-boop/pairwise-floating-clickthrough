# pairwise-floating-clickthrough

## 领域

应用开发

## 主题

悬浮窗穿透与唤出

## 说明

穿透按区域排除、层级按置顶恢复、坐标按屏幕换算。

## 目录

- `desktop/__init__.py`
- `desktop/floatingwin.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_floatingwin.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
