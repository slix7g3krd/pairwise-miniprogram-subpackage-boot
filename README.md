# pairwise-miniprogram-subpackage-boot

## 领域

应用开发

## 主题

小程序分包加载与冷启参数

## 说明

分包按预下载占位、任务按页面去重、参数按就绪后消费。

## 目录

- `web/__init__.py`
- `web/subpkg.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_subpkg.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
