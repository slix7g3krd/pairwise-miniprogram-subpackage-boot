"""六个修复场景的严格回归测试 + 15 入口富契约/健壮性冒烟。

运行：python -m pytest -q
原 tests/test_subpkg.py 的 15 个参数化契约用例保持不动。
"""

from __future__ import annotations

import json

import pytest

import web.subpkg as mod

ENTRIES = [
    "sub_preload_placeholder",
    "sub_task_dedup",
    "sub_param_ready",
    "sub_build_align",
    "sub_refcount",
    "sub_retry_state",
    "load_subpkg",
    "build_subpkg",
    "render_subpkg",
    "validate_subpkg",
    "metrics_subpkg",
    "audit_subpkg",
    "fallback_subpkg",
    "determinism_subpkg",
    "replay_subpkg",
]


# ---------------------------------------------------------------------------
# 0. 15 个入口的 f(1) 富契约：返回 dict、内部检查全部通过、可 JSON 序列化
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ENTRIES)
def test_entry_seed_report_passes_all_checks(name):
    report = getattr(mod, name)(1)
    assert isinstance(report, dict)
    assert report is not None
    if isinstance(report.get("checks"), list):
        assert report["ok"] is True, name
        assert all(c["pass"] for c in report["checks"]), name
    json.dumps(report, ensure_ascii=False, default=str)  # 不允许不可序列化对象


@pytest.mark.parametrize("name", ENTRIES)
def test_entry_callable_without_arguments(name):
    assert getattr(mod, name)() is not None


@pytest.mark.parametrize("name", ENTRIES)
@pytest.mark.parametrize("weird", [None, "a-string", [1, 2], {"x": 1}, 3.5])
def test_entry_never_raises_on_weird_input(name, weird):
    result = getattr(mod, name)(weird)
    assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# 修复 4：版本按构建号对齐
# ---------------------------------------------------------------------------


def test_parse_build_is_integer_and_avoids_lexicographic_trap():
    assert ("101" < "99") is True  # 字符串比较的坑
    assert mod.parse_build("101") > mod.parse_build("99")
    assert mod.parse_build(101) == 101
    assert mod.parse_build("v101") == 101
    assert mod.parse_build("build-202") == 202
    assert mod.parse_build("1.2.0+101") == 101
    with pytest.raises(ValueError):
        mod.parse_build("not-a-build")


def test_align_cached_stale_needs_redownload():
    result = mod.align_build(101, 101, cached_build=100)
    assert result["aligned"] is False
    assert result["action"] == "invalidate_and_redownload"
    assert result["cache_valid"] is False


def test_align_manifest_train_mismatch():
    result = mod.align_build(101, 100)
    assert result["train_aligned"] is False
    assert result["action"] == "realign_train"


def test_align_matching_builds_keeps_cache():
    result = mod.align_build(100, 100, cached_build=100)
    assert result["aligned"] is True
    assert result["action"] == "keep_cached"


def test_canonical_world_build_align_invalidates_stale_mine():
    world = mod.build_canonical_world(1)
    assert world["alignment"]["invalidated"] == ["mine"]
    mine = world["rt"].cache.entries["mine"]
    assert mine.build == 100 and mine.state == "ready"
    assert world["requirements"]["build_align"] is True


def test_sub_build_align_dict_primitive_dispatch():
    result = mod.sub_build_align({"main_build": 101, "sub_build": 101,
                                  "cached_build": 99})
    assert result["action"] == "invalidate_and_redownload"


# ---------------------------------------------------------------------------
# 修复 6：失败按可重试状态
# ---------------------------------------------------------------------------


def test_failure_classification_and_exponential_backoff():
    assert mod.classify_failure("network_error") == "retryable"
    assert mod.classify_failure("timeout") == "retryable"
    assert mod.classify_failure("not_found") == "terminal"
    assert mod.classify_failure("build_mismatch") == "terminal"
    assert mod.backoff_seconds(0) == 1.0
    assert mod.backoff_seconds(1) == 2.0
    assert mod.backoff_seconds(2) == 4.0
    assert mod.backoff_seconds(10) == 8.0  # 封顶


def test_retry_decision_lifecycle():
    first = mod.retry_decision(reason="timeout", attempts=1, now=0.0)
    assert first["state"] == mod.ST_RETRY_WAIT
    assert first["backoff_s"] == 1.0
    assert first["next_retry_at"] == 1.0
    assert first["auto_retries_remaining"] == 2

    exhausted = mod.retry_decision(reason="timeout", attempts=4,
                                   max_auto_retries=3)
    assert exhausted["state"] == mod.ST_EXHAUSTED
    assert exhausted["manual_retry_available"] is True

    terminal = mod.retry_decision(reason="not_found", attempts=1)
    assert terminal["state"] == mod.ST_TERMINAL
    assert terminal["retryable"] is False
    assert terminal["manual_retry_available"] is False
    assert terminal["fallback_action"] == "show_fallback_page"


def test_runtime_transient_failures_backoff_then_ready():
    rt = mod.SubpkgRuntime(seed=7, scripts={
        "shop": [
            {"fail": "network_error", "fail_tick": 1},
            {"fail": "timeout", "fail_tick": 1},
            {"fail": "cdn_5xx", "fail_tick": 1},
            {"ok": True, "ticks": 2},
        ]
    })
    task, created = rt.ensure_download("shop")
    assert created is True
    rt.run()
    assert task.state == mod.ST_READY
    assert task.attempts == 4
    backoffs = [e["backoff_s"] for e in rt.events
                if e["name"] == "download_failed"]
    assert backoffs == [1.0, 2.0, 4.0]


def test_runtime_exhausted_is_recoverable_by_manual_retry():
    rt = mod.SubpkgRuntime(scripts={
        "order": [{"fail": "network_error"}] * 4 + [{"ok": True, "ticks": 2}],
    })
    task, _ = rt.ensure_download("order")
    rt.run()
    assert task.state == mod.ST_EXHAUSTED
    assert task.attempts == 4
    assert rt.manual_retry("order")["ok"] is True
    rt.run()
    assert task.state == mod.ST_READY
    assert task.attempts == 5


def test_runtime_terminal_failure_refuses_manual_retry():
    rt = mod.SubpkgRuntime(scripts={"share": [{"fail": "not_found"}]})
    task, _ = rt.ensure_download("share")
    rt.run()
    assert task.state == mod.ST_TERMINAL
    assert rt.manual_retry("share")["ok"] is False
    assert mod.fallback_policy("not_found")["action"] == "show_fallback_page"
    assert mod.fallback_subpkg({"reason": "build_mismatch"})["action"] == "realign_build"


# ---------------------------------------------------------------------------
# 修复 2：任务按页面/分包去重 + 进度扇出
# ---------------------------------------------------------------------------


def test_registry_coalesces_same_subpackage():
    registry = mod.TaskRegistry()
    t1, created1 = registry.coalesce("shop")
    t2, created2 = registry.coalesce("shop", page="shop/pages/list")
    assert created1 is True and created2 is False
    assert t1 is t2
    assert len(registry.tasks) == 1


def test_progress_fanout_is_identical_and_monotonic():
    rt = mod.SubpkgRuntime(scripts={"shop": [{"ok": True, "ticks": 4}]})
    rt.navigate("shop/pages/list", {"a": 1})
    task = rt.registry.get("shop")
    series_a: list[float] = []
    series_b: list[float] = []
    task.add_listener(page="ui", cb=lambda s: series_a.append(s["progress"]))
    task.add_listener(page="banner", cb=lambda s: series_b.append(s["progress"]))
    rt.run()
    assert series_a == series_b
    assert len(series_a) >= 4
    assert all(x <= y for x, y in zip(series_a, series_a[1:]))
    assert series_a[-1] == 1.0
    assert task.ready_count == 1


def test_double_click_suppressed_at_navigation_layer():
    rt = mod.SubpkgRuntime(scripts={"shop": [{"ok": True, "ticks": 4}]})
    first = rt.navigate("shop/pages/list", {"id": 1})
    second = rt.navigate("shop/pages/list", {"id": 1})
    assert first["mode"] == "placeholder"
    assert second["deduplicated"] is True
    rt.run()
    page = rt.pages["shop/pages/list"]
    assert page.onload_calls == 1
    assert page.onload_options == {"id": 1}
    assert rt.download_count == 1


def test_legacy_double_click_reproduces_callback_overwrite():
    legacy = mod.legacy_double_click()
    assert legacy["tasks_created"] == 2
    assert legacy["monotonic"] is False
    assert legacy["progress_backward_events"] >= 1
    assert legacy["ready_callbacks"] == 2
    assert legacy["callback_slot_overwrites"] == 1


def test_dedup_entry_config_requests():
    result = mod.sub_task_dedup({
        "requests": [{"page": "shop/pages/list", "params": {"id": 1}}],
        "double_first": True,
        "scripts": {"shop": [{"ok": True, "ticks": 3}]},
    })
    assert result["ok"] is True
    assert result["task_count"] == 1
    assert result["monotonic"] is True
    assert result["deduplicated"][1] is True


# ---------------------------------------------------------------------------
# 修复 3：参数按就绪后消费
# ---------------------------------------------------------------------------


def test_cold_share_params_wait_for_ready_then_deliver_once():
    rt = mod.SubpkgRuntime(scripts={"share": [
        {"fail": "network_error"}, {"fail": "timeout"}, {"ok": True, "ticks": 3},
    ]})
    params = {"id": "S1", "from": "share_card"}
    cold = rt.cold_launch("share/pages/landing", params)
    assert cold["mode"] == "placeholder"
    assert rt.pages == {}  # 就绪前不实例化页面
    assert len(rt.mailbox.pending_of("share")) == 1

    rt.run()
    page = rt.pages["share/pages/landing"]
    ready_t = [e for e in rt.events if e["name"] == "subpkg_ready"][0]["t"]
    assert page.onload_options == params
    assert page.onload_at == ready_t
    assert rt.mailbox.pending_of("share") == []

    warm = rt.navigate("share/pages/landing", {"id": "S2"})
    assert warm["mode"] == "instant"
    assert page.onload_options == {"id": "S2"}
    assert page.onload_calls == 2


def test_param_mailbox_drains_each_envelope_once():
    mailbox = mod.ParamMailbox()
    mailbox.enqueue("k", {"a": 1}, launch_id="x")
    mailbox.enqueue("k", {"a": 2}, launch_id="y")
    drained = mailbox.drain("k")
    assert [e["params"] for e in drained] == [{"a": 1}, {"a": 2}]
    assert mailbox.drain("k") == []


def test_legacy_eager_params_are_empty():
    legacy = mod.legacy_eager_params()
    assert legacy["page_got_empty_params"] is True
    assert legacy["early_onload_options"] == {}
    assert legacy["params_lost"] is True


def test_param_entry_config_dispatches():
    result = mod.sub_param_ready({"page": "share/pages/landing",
                                  "params": {"id": "cfg-1"}})
    assert result["ok"] is True
    assert result["delivered_options"] == {"id": "cfg-1"}
    assert result["mailbox_remaining"] == 0


# ---------------------------------------------------------------------------
# 修复 5：引用计数保留
# ---------------------------------------------------------------------------


def test_refcount_retain_at_zero_and_reenter_instant():
    rt = mod.SubpkgRuntime(scripts={"shop": [{"ok": True, "ticks": 2}]})
    rt.navigate("shop/pages/list", {"id": 1})
    rt.run()
    assert rt.cache.entries["shop"].refcount == 1

    rt.navigate("shop/pages/detail", {"id": 2})
    assert rt.cache.entries["shop"].refcount == 2

    detail_release = rt.release("shop/pages/detail")
    list_release = rt.release("shop/pages/list")
    assert detail_release["refcount"] == 1
    assert list_release["refcount"] == 0
    entry = rt.cache.entries["shop"]
    assert entry.state == "ready"  # 归零不回收

    again = rt.navigate("shop/pages/list", {"id": 1})
    assert again["mode"] == "instant"
    assert rt.download_count == 1  # 没有重新下载
    assert rt.cache.entries["shop"].refcount == 1


def test_explicit_eviction_is_the_only_redownload_path():
    rt = mod.SubpkgRuntime(scripts={"shop": [{"ok": True, "ticks": 2}]})
    rt.navigate("shop/pages/list")
    rt.run()
    rt.release("shop/pages/list")
    rt.evict_package("shop", reason="lru")
    again = rt.navigate("shop/pages/list")
    assert again["mode"] == "placeholder"
    assert rt.download_count == 2
    rt.run()
    assert rt.registry.get("shop").state == mod.ST_READY


def test_package_cache_lru_evicts_only_idle_entries():
    cache = mod.PackageCache(max_cached=2)
    cache.seed("a", 1)
    cache.seed("b", 1)
    cache.seed("c", 1)
    cache.acquire("a", "page-a")  # a 有引用，不可淘汰
    assert cache.evict_lru() == ["b"]
    assert "a" in cache.entries and "c" in cache.entries and "b" not in cache.entries


def test_legacy_evict_on_back_redownloads():
    legacy = mod.legacy_evict_on_back()
    assert legacy["retained"] is False
    assert legacy["downloads"] == 2
    assert legacy["redownloaded"] is True


def test_refcount_entry_config_operations():
    result = mod.sub_refcount({"operations": [
        {"op": "seed", "key": "shop", "build": 100},
        {"op": "acquire", "key": "shop", "page": "p1"},
        {"op": "acquire", "key": "shop", "page": "p2"},
        {"op": "release", "key": "shop", "page": "p1"},
    ]})
    assert result["ok"] is True
    assert result["cache"]["entries"]["shop"]["refcount"] == 1
    assert result["trace"][-1]["refcount"] == 1


# ---------------------------------------------------------------------------
# 修复 1：预下载占位
# ---------------------------------------------------------------------------


def test_plan_preload_wifi_cellular_and_force():
    manifest = mod.default_manifest()
    wifi = mod.plan_preload(manifest)
    assert wifi["preload_keys"] == ["shop", "order"]

    cellular = mod.plan_preload(manifest, network="cellular")
    assert cellular["preload_keys"] == []
    assert set(cellular["deferred_keys"]) == {"shop", "order"}

    forced = mod.plan_preload(manifest, network="cellular", force=True)
    assert set(forced["preload_keys"]) == {"shop", "order"}


def test_placeholder_view_invariants():
    ph = mod.placeholder_view(key="order", page="order/pages/list", progress=0.3)
    assert ph["white_screen"] is False
    assert ph["rendered_before_ready"] is True
    assert ph["progress_percent"] == 30
    assert len(ph["skeleton"]) >= 3
    assert ph["blocks"][0]["block"] == "placeholder"


def test_preload_demo_captures_quarter_progress_placeholder():
    report = mod.demo_preload_placeholder(1)
    assert report["ok"] is True
    assert report["placeholder_progress_at_click"] == 0.25
    assert report["preloaded_keys"] == ["shop", "order"]
    assert report["cellular_deferred"]


def test_render_runtime_mid_state_has_placeholder_block():
    rt = mod.SubpkgRuntime(scripts={"order": [{"ok": True, "ticks": 8}]})
    rt.preload(keys=["order"])
    rt.tick(2)
    rt.navigate("order/pages/list", {"id": 1})
    view = mod.render_subpkg(rt)
    assert view["placeholder_count"] == 1
    assert view["white_screen"] is False
    assert view["blocks"][0]["progress_percent"] == 25


# ---------------------------------------------------------------------------
# 生命周期入口
# ---------------------------------------------------------------------------


def test_load_subpkg_dict_and_json_file(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"seed": 3}), encoding="utf-8")
    loaded = mod.load_subpkg(str(state_file))
    assert loaded["loaded"] is True
    assert loaded["subpackage_count"] == 4

    from_manifest = mod.load_subpkg({"manifest": mod.default_manifest(101)})
    assert from_manifest["manifest"]["main_build"] == 101

    bad = mod.load_subpkg("/nonexistent/path/state.json")
    assert bad["ok"] is False  # 不抛异常


def test_build_plan_wires_all_six_fixes():
    plan = mod.build_subpkg(1)
    assert plan["ok"] is True
    assert plan["ready"] is True
    stages = {step["step"] for step in plan["steps"]}
    assert {
        "validate_manifest", "build_align", "preload_placeholder",
        "task_dedup", "param_ready", "refcount", "retry_state",
    } <= stages
    retry_step = next(s for s in plan["steps"] if s["step"] == "retry_state")
    assert retry_step["backoff"]["sequence"] == [1.0, 2.0, 4.0]


def test_validate_manifest_good_and_bad():
    assert mod.validate_subpkg(mod.default_manifest())["valid"] is True
    bad = {
        "main_package": {"build": "x"},
        "subpackages": {"a": {"build": 1, "pages": []}},
    }
    result = mod.validate_subpkg(bad)
    assert result["valid"] is False
    assert result["errors"]


def test_metrics_event_aggregation_and_world_requirements():
    events = [
        {"name": "task_created"},
        {"name": "download_failed"},
        {"name": "subpkg_ready", "status": "ok"},
    ]
    metrics = mod.metrics_subpkg(events)
    assert metrics["events"] == 3
    assert metrics["error_rate"] == pytest.approx(1 / 3, abs=1e-3)

    world_metrics = mod.metrics_subpkg(1)
    assert world_metrics["all_requirements_met"] is True
    assert world_metrics["subpackages_ready"] == 4


def test_audit_events_seq_and_file_sink(tmp_path):
    events = [{"name": "preload_plan", "t": 0.0},
              {"name": "subpkg_ready", "t": 3.0}]
    sink_path = tmp_path / "audit.json"
    result = mod.audit_subpkg(events, sink=str(sink_path))
    assert result["accepted"] == 2
    assert sink_path.exists()
    written = json.loads(sink_path.read_text(encoding="utf-8"))
    assert [entry["seq"] for entry in written] == [0, 1]
    assert mod.audit_subpkg(1)["all_stages_ran"] is True


def test_fallback_sweep_and_policy():
    sweep = mod.fallback_subpkg(1)
    assert sweep["all_safe"] is True
    assert sweep["all_errors_structured"] is True
    assert mod.fallback_subpkg("network_error")["retryable"] is True
    assert mod.fallback_subpkg({"reason": "unknown-xyz"})["action"] == "safe_hold_main_package"


def test_determinism_same_seed_same_hash():
    first = mod.determinism_subpkg(1)
    second = mod.determinism_subpkg(1)
    assert first["deterministic"] is True
    assert first["hash_world_a"] == first["hash_world_b"]
    assert first["hash_fixes_a"] == first["hash_fixes_b"]
    assert second["hash_world_a"] == first["hash_world_a"]
    other_seed = mod.determinism_subpkg(2)
    assert other_seed["deterministic"] is True
    assert other_seed["hash_world_a"] == other_seed["hash_world_b"]
    # 稳定哈希对不同输入敏感（脚本化世界本身不随种子改变剧情）
    assert mod.stable_hash({"a": 1}) != mod.stable_hash({"a": 2})


def test_replay_list_and_canonical_world():
    replayed = mod.replay_subpkg([
        {"name": "task_created", "key": "shop"},
        {"name": "download_attempt", "key": "shop", "attempt": 1},
        {"name": "download_failed", "key": "shop", "state": "retry_wait"},
        {"name": "subpkg_ready", "key": "shop", "build": 100},
        {"name": "params_consumed", "key": "shop"},
    ])
    assert replayed["valid"] is True
    assert replayed["state"]["tasks"]["shop"]["state"] == mod.ST_READY
    assert replayed["state"]["params_consumed"] == 1
    assert replayed["last_event"] == "params_consumed"

    world_replay = mod.replay_subpkg(1)
    assert world_replay["ok"] is True
    assert world_replay["matches_live"] is True


def test_canonical_world_all_requirements_true():
    world = mod.build_canonical_world(42)
    assert all(world["requirements"].values()), world["requirements"]
    assert world["order_series"][0] == world["order_series"][1]
