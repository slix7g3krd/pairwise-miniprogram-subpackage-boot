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

## 修复实现（web/subpkg.py）

纯标准库、确定性（种子驱动）的小程序分包加载运行时模型：`SubpkgRuntime`
用虚拟时钟 + 脚本化下载后端复现下载/失败/退避/重试/就绪全过程，
六个修复各对应一个入口函数，`fn(1)` 会运行该修复的完整场景并返回
带 `checks` 断言清单的富 dict（全部通过时 `ok=True`）。

| 线上故障 | 修复入口 | 修复机制 |
| --- | --- | --- |
| 点击分包后异步下载，期间白屏无占位；首屏只载主包 | `sub_preload_placeholder` | 首屏空闲按清单 `preload` 规则预取（wifi 策略、蜂窝延后）；未就绪进入时立即返回骨架占位视图（`white_screen=False`），进度随任务刷新，就绪后切换真实页面 |
| 连点两次进入同一分包，两个下载任务互相覆盖进度回调 | `sub_task_dedup` | `TaskRegistry` 按分包 key 去重，同 key 永远一个 `DownloadTask`；导航层对同页在途请求合并；任务维护多监听者集合，进度快照扇出，序列一致且单调；旧实现对照 `legacy_double_click` 复现进度倒退与双完成 |
| 分享卡片带参冷启，参数在分包就绪前被消费，页面拿到空参数 | `sub_param_ready` | `ParamMailbox` 按分包排队参数信封；页面实例只在任务 ready 后创建，`onLoad` 收到完整参数且每信封只投递一次；就绪后暖启动立即投递 |
| 主包更新后旧分包与新主包接口不匹配（字符串比较还会把 101 判成 < 99） | `sub_build_align` | 构建号整数化比较，主包/清单/缓存三方对齐：列车号不一致 `realign_train`，缓存构建号陈旧 `invalidate_and_redownload`；`startup_alignment` 作废旧缓存并按新构建号重下 |
| 返回上一页分包被回收，再次进入重新下载 | `sub_refcount` | `PackageCache` 引用计数：进入 `acquire`、离开 `release`，归零只转 ready 缓存不回收；再进秒开且下载数不增；只有显式 `evict_package`/LRU 压力才移除（LRU 只淘汰无引用最旧条目） |
| 下载失败按固定次数重试、失败即死路 | `sub_retry_state` | 失败分 `retryable`（网络/超时/5xx/哈希等）与 `terminal`（404/无权限/清单/构建不匹配）；可重试错误指数退避 1/2/4…（封顶 8）自动重试，额度耗尽进入 `retryable_exhausted` 仍是可手动重试的活状态；永久错误进 `terminal` 并走分级兜底表 |

九个生命周期入口：`load_subpkg`（dict/JSON 文件/字符串加载状态）、
`build_subpkg`（串起六修复的加载计划）、`render_subpkg`（占位/内容视图模型）、
`validate_subpkg`（清单与导航结构校验）、`metrics_subpkg`（埋点指标 + 六项需求达成）、
`audit_subpkg`（序号/时间戳审计轨迹，支持文件 sink）、`fallback_subpkg`（分级兜底策略表）、
`determinism_subpkg`（同种子双跑哈希一致）、`replay_subpkg`（事件日志重放并与实时运行对账）。

## 验证

```bash
python -m pytest -q                 # 15 个原契约用例 + tests/test_fixes.py 143 个回归/健壮性用例，共 158 passed
python3 verify_behaviors.py         # 105 项端到端行为断言（支持 python3 -I 隔离运行）
```

- `tests/test_subpkg.py`：题目自带的 15 个参数化契约用例，未修改。
- `tests/test_fixes.py`：六个故障场景的严格回归（退避时序、去重扇出、
  参数邮箱、构建对齐、引用计数/LRU、耗尽手动重试/终态兜底）与生命周期测试。
- `verify_behaviors.py`：仓库根目录的独立行为自检脚本，逐条断言业务行为，
  不依赖 pytest。

