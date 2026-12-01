"""小程序分包六项修复的端到端行为自检（不依赖 pytest，不替换仓库契约测试）。

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式也可（脚本自行把仓库根加入 sys.path）

逐条断言题目中的七个症状对应的六个修复机制，并检查九个生命周期入口。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import web.subpkg as mod  # noqa: E402

failures: list[str] = []
passed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {name} {detail}")
    else:
        failures.append(name)
        print(f"[FAIL] {name} {detail}")


def check_report(name: str, report: dict) -> None:
    """每个 sub_* / 生命周期入口的 f(1) 报告必须 ok 且全部内部检查通过。"""
    check(f"{name}(1) 返回 dict", isinstance(report, dict))
    check(f"{name}(1) ok", report.get("ok") is True, str(report.get("error", "")))
    checks = report.get("checks")
    if isinstance(checks, list):
        bad = [c["name"] for c in checks if not c.get("pass")]
        check(f"{name}(1) 内部断言全过 ({len(checks)} 项)", not bad, str(bad))


# ---------------------------------------------------------------------------
# 0. 15 个入口 f(1) 全部可用、富语义、可 JSON 序列化
# ---------------------------------------------------------------------------

ENTRIES = [
    "sub_preload_placeholder", "sub_task_dedup", "sub_param_ready",
    "sub_build_align", "sub_refcount", "sub_retry_state",
    "load_subpkg", "build_subpkg", "render_subpkg", "validate_subpkg",
    "metrics_subpkg", "audit_subpkg", "fallback_subpkg",
    "determinism_subpkg", "replay_subpkg",
]
reports = {name: getattr(mod, name)(1) for name in ENTRIES}
for name in ENTRIES:
    check_report(name, reports[name])
json.dumps(reports, ensure_ascii=False, default=str)
check("全部 15 份报告可 JSON 序列化", True)

# ---------------------------------------------------------------------------
# 1. 分包按预下载占位
# ---------------------------------------------------------------------------

pre = reports["sub_preload_placeholder"]
check("预下载集合为 shop/order", pre["preloaded_keys"] == ["shop", "order"],
      str(pre["preloaded_keys"]))
check("点击未就绪分包时占位进度=0.25 且无白屏",
      pre["placeholder_progress_at_click"] == 0.25
      and pre["placeholder"]["white_screen"] is False
      and pre["placeholder"]["rendered_before_ready"] is True)
check("骨架至少 3 个结构块", len(pre["placeholder"]["skeleton"]) >= 3)
check("已预取 shop 点击秒开", "shop/pages/list" in pre["instant_hits"])
check("蜂窝网络延后 wifi-only 预取",
      pre["cellular_deferred"][0]["key"] == "shop")
check("旧流程对照：下载期间白屏", mod.legacy_white_screen()["white_screen"] is True)

# 直接用运行时复核“占位先于就绪”
rt = mod.SubpkgRuntime(scripts={"order": [{"ok": True, "ticks": 8}]})
rt.preload(keys=["order"])
rt.tick(2)
click = rt.navigate("order/pages/list", {"id": 9})
check("运行时：下载中导航立即得到占位",
      click["mode"] == "placeholder" and click["placeholder"]["progress"] == 0.25)
mid = rt.render_view()
check("运行时：中间视图含 order 占位块",
      any(b.get("block") == "placeholder" and b.get("key") == "order"
          for b in mid["blocks"]))
rt.run()
check("运行时：就绪后参数投递、占位消失",
      rt.pages["order/pages/list"].onload_options == {"id": 9}
      and rt.render_view()["placeholder_count"] == 0)

# ---------------------------------------------------------------------------
# 2. 任务按页面去重 + 进度扇出
# ---------------------------------------------------------------------------

dedup = reports["sub_task_dedup"]
check("去重后固定只有 1 个任务", dedup["task_count_fixed"] == 1)
check("两个监听者进度序列完全一致且单调",
      dedup["listener_series_equal"] and dedup["progress_monotonic"]
      and dedup["fixed_series"][-1] == 1.0, str(dedup["fixed_series"]))
check("第二次连点被合并", dedup["second_nav_mode"] == "placeholder_duplicate")
leg = dedup["legacy"]
check("旧实现：两个任务、共享进度倒退、双完成回调",
      leg["tasks_created"] == 2 and leg["monotonic"] is False
      and leg["progress_backward_events"] >= 1 and leg["ready_callbacks"] == 2,
      str(leg["shared_progress_series"]))

# ---------------------------------------------------------------------------
# 3. 参数按就绪后消费（分享卡片冷启动）
# ---------------------------------------------------------------------------

param = reports["sub_param_ready"]
check("冷启完整参数在就绪后投递",
      param["delivered_cold_params"]
      == {"id": "SHARE-42", "from": "share_card", "scene": "1007"})
check("投递时刻 == 就绪时刻", param["delivered_after_ready"] is True)
check("参数信封只消费一次、邮箱清空",
      param["consumed_once"] and param["mailbox_remaining"] == 0)
check("就绪后暖启动立即拿到新参数",
      param["warm_reentry_options"] == {"id": "SHARE-99", "from": "share_card"})
check("旧流程对照：就绪前消费得到空参数",
      param["legacy"]["page_got_empty_params"] is True
      and param["legacy"]["early_onload_options"] == {})

# ---------------------------------------------------------------------------
# 4. 版本按构建号对齐
# ---------------------------------------------------------------------------

align = reports["sub_build_align"]
check("发现旧缓存 shop@100 与主包 101 不对齐",
      align["mismatched_keys"] == ["shop"] and align["invalidated"] == ["shop"])
check("作废后按 101 重下就绪",
      align["redownloaded_builds"]["shop"] == 101 and align["aligned_after"] is True)
check("已对齐 order 保留", align["retained_aligned_keys"] == ["order"])
trap = align["lexicographic_trap"]
check("字符串比较陷阱被整数构建号规避",
      trap["lexicographic_101_lt_99"] is True
      and trap["integer_compare_101_gt_99"] is True)
check("纯函数：缓存陈旧 -> invalidate_and_redownload",
      align["pure_decisions"]["cached_stale"] == "invalidate_and_redownload")
check("纯函数：列车不一致 -> realign_train",
      align["pure_decisions"]["train_mismatch"] == "realign_train")

# ---------------------------------------------------------------------------
# 5. 分包按引用计数保留
# ---------------------------------------------------------------------------

refc = reports["sub_refcount"]
check("引用轨迹 1->2->1->0->1",
      [t["refcount"] for t in refc["refcount_trace"]] == [1, 2, 1, 0, 1],
      str([t["refcount"] for t in refc["refcount_trace"]]))
check("归零后分包保留、再进秒开且下载数仍为 1",
      refc["retained_at_zero"] and refc["reenter_mode"] == "instant"
      and refc["downloads_after_reenter"] == 1)
check("显式淘汰后再进入才重新下载（下载数 2）",
      refc["downloads_after_explicit_evict"] == 2)
check("旧策略对照：返回即回收 -> 二次下载",
      refc["legacy"]["downloads"] == 2 and refc["legacy"]["retained"] is False)

# ---------------------------------------------------------------------------
# 6. 失败按可重试状态
# ---------------------------------------------------------------------------

retry = reports["sub_retry_state"]
check("瞬时错误退避序列 1/2/4 且第 4 次成功",
      retry["auto_backoff_series"] == [1.0, 2.0, 4.0]
      and retry["transient_final_state"] == "ready"
      and retry["transient_attempts"] == 4)
check("自动重试耗尽是可手动恢复的活状态",
      retry["exhausted_state"] == "retryable_exhausted"
      and retry["manual_retry_recovered"] is True
      and retry["order_attempts_after_manual"] == 5)
check("永久错误 not_found 进入 terminal 并给兜底页",
      retry["terminal_state"] == "terminal"
      and retry["fallback_for_not_found"]["action"] == "show_fallback_page")
check("全部失败均有结构化记录",
      all(v and v.get("reason") for v in retry["structured_errors"].values()))

# ---------------------------------------------------------------------------
# 7. 九个生命周期入口的关键语义
# ---------------------------------------------------------------------------

load = reports["load_subpkg"]
check("load 给出清单与空运行时状态",
      load["loaded"] is True and load["subpackage_count"] == 4
      and load["validation"]["valid"] is True)

plan = reports["build_subpkg"]
stage_names = {s["step"] for s in plan["steps"]}
check("build 计划串起 7 个阶段（含六修复）",
      {"validate_manifest", "build_align", "preload_placeholder", "task_dedup",
       "param_ready", "refcount", "retry_state"} <= stage_names,
      str(sorted(stage_names)))
check("build 计划 ready 且退避序列正确",
      plan["ready"] is True
      and next(s for s in plan["steps"] if s["step"] == "retry_state")["backoff"]["sequence"]
      == [1.0, 2.0, 4.0])

rend = reports["render_subpkg"]
check("render 中间态有占位、最终态全部就绪",
      rend["placeholder_count"] >= 1 and rend["final_render"]["placeholder_count"] == 0
      and rend["white_screen"] is False)

val = reports["validate_subpkg"]
check("validate 合法清单通过、坏清单被拒",
      val["valid_config"] is True and val["bad_config_rejected"] is True
      and val["invalid_report"]["errors"])

met = reports["metrics_subpkg"]
check("metrics 六项需求全部达成", met["all_requirements_met"] is True,
      str(met["requirements"]))
check("metrics 统计到 4 个分包就绪、2 次可重试失败与占位/合并事件",
      met["subpackages_ready"] == 4 and met["download_failures"] == 2
      and met["placeholder_shown"] == 2 and met["coalesced_requests"] >= 1,
      f"ready={met['subpackages_ready']} fails={met['download_failures']} "
      f"placeholder={met['placeholder_shown']} coalesced={met['coalesced_requests']}")

aud = reports["audit_subpkg"]
check("audit 覆盖六个修复阶段且条目有序号",
      aud["all_stages_ran"] is True and aud["accepted"] > 20
      and [e["seq"] for e in aud["entries"]] == list(range(aud["accepted"])))

fb = reports["fallback_subpkg"]
check("fallback 全原因结构化且安全",
      fb["all_safe"] is True and fb["all_errors_structured"] is True
      and len(fb["policies"]) >= 13)

det = reports["determinism_subpkg"]
check("determinism 同种子两次运行哈希一致",
      det["deterministic"] is True
      and det["hash_world_a"] == det["hash_world_b"]
      and det["hash_fixes_a"] == det["hash_fixes_b"])

rep = reports["replay_subpkg"]
check("replay 与实时运行对账一致",
      rep["matches_live"] is True and rep["state"]["params_consumed"] == 2,
      str(rep.get("live")))

# 事件列表模式的生命周期入口
events = mod.build_canonical_world(3)["events"]
check("metrics(events) 列表模式可用", mod.metrics_subpkg(events)["events"] == len(events))
check("audit(events) 列表模式可用", mod.audit_subpkg(events)["accepted"] == len(events))
replayed = mod.replay_subpkg(events)
check("replay(events) 重建 4 个任务终态 ready",
      all(t["state"] == "ready" for t in replayed["state"]["tasks"].values())
      and len(replayed["state"]["tasks"]) == 4)

# 坏输入不抛异常
for name in ENTRIES:
    r = getattr(mod, name)(object())
    check(f"{name} 对非法入参不抛异常且返回 dict", isinstance(r, dict))

print()
if failures:
    print(f"{len(failures)} 项行为验证失败：")
    for name in failures:
        print("  -", name)
    sys.exit(1)
print(f"全部行为验证通过（{passed} 项断言）")
sys.exit(0)
