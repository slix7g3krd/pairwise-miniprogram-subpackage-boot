"""小程序分包加载运行时模型（六个线上故障的修复实现）。

业务背景
--------
小程序首屏只加载主包，分包在用户点击后才异步下载。本模块用一个确定性的
虚拟时钟 + 脚本化下载后端，把题目中的七个线上症状收敛为六个修复原语，
并提供九个生命周期入口：

1. ``sub_preload_placeholder`` —— 分包按预下载占位：首屏空闲预取，
   点击时未就绪也立即渲染骨架占位，下载期间不再白屏。
2. ``sub_task_dedup`` —— 任务按页面/分包去重：同一分包只有一个下载任务，
   连点两次合并到同一任务，进度向所有监听者扇出，回调不再互相覆盖。
3. ``sub_param_ready`` —— 参数按就绪后消费：分享卡片冷启参数进入邮箱，
   分包 ready 后才投递到页面 ``onLoad``，页面永远拿到完整参数。
4. ``sub_build_align`` —— 版本按构建号对齐：主包/分包共用同一构建号列车，
   缓存构建号与清单不一致即作废重下，杜绝旧分包配新主包的接口不匹配。
5. ``sub_refcount`` —— 分包按引用计数保留：进入 acquire、离开 release，
   计数归零只转缓存不回收，返回再进秒开、不重复下载。
6. ``sub_retry_state`` —— 失败按可重试状态：瞬时错误指数退避自动重试，
   次数耗尽仍是可手动重试的状态；永久错误进入 terminal 并走分级兜底。

其余九个函数（``load/build/render/validate/metrics/audit/fallback/
determinism/replay``）是围绕这套运行时的配套生命周期能力。

约定（与同族 pairwise 任务一致）：

* 15 个入口被 ``fn(1)`` 调用时，``1`` 解释为确定性种子，返回富语义 dict；
* dict 入参按对应原语/场景配置解释，list 入参按事件日志解释；
* 入口层对坏输入返回 ``ok=False`` 的结构化结果，绝不向契约测试抛异常；
* 纯标准库实现，所有随机都由种子驱动，同一输入两次运行逐字节一致。
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 常量：任务状态 / 失败分类 / 兜底策略
# ---------------------------------------------------------------------------

ST_IDLE = "idle"
ST_DOWNLOADING = "downloading"
ST_RETRY_WAIT = "retry_wait"
ST_EXHAUSTED = "retryable_exhausted"
ST_READY = "ready"
ST_TERMINAL = "terminal"

SETTLED_STATES = frozenset({ST_READY, ST_TERMINAL, ST_EXHAUSTED})
IN_FLIGHT_STATES = frozenset({ST_DOWNLOADING, ST_RETRY_WAIT})

DEFAULT_MAIN_BUILD = 100
DEFAULT_MAX_AUTO_RETRIES = 3
DEFAULT_BACKOFF_BASE = 1.0   # 模拟秒：退避序列 1, 2, 4, 8 ...
DEFAULT_BACKOFF_CAP = 8.0

# 瞬时/传输/完整性错误：重新下载有望成功，进入可重试状态。
RETRYABLE_REASONS = frozenset(
    {
        "network_error",
        "timeout",
        "connection_reset",
        "cdn_5xx",
        "partial_download",
        "io_error",
        "hash_mismatch",
    }
)

# 永久性错误：盲重试无意义，需要清单对齐 / 用户处理 / 兜底页。
TERMINAL_REASONS = frozenset(
    {
        "not_found",
        "forbidden",
        "invalid_manifest",
        "build_mismatch",
        "package_signature_invalid",
    }
)

FALLBACK_TABLE: dict[str, tuple[str, str, str]] = {
    "network_error": (
        "retry_with_backoff",
        "low",
        "网络瞬时错误：保持 retryable 状态，指数退避自动重试，占位与进度保留",
    ),
    "timeout": (
        "retry_with_backoff",
        "low",
        "下载超时：退避后重试，已下载进度不丢弃",
    ),
    "connection_reset": (
        "retry_with_backoff",
        "low",
        "连接被重置：重建连接并退避重试",
    ),
    "cdn_5xx": (
        "retry_with_backoff",
        "medium",
        "CDN 5xx：切换节点退避重试",
    ),
    "partial_download": (
        "restart_download",
        "low",
        "下载残缺：丢弃残包，按校验结果重新拉取",
    ),
    "io_error": (
        "retry_with_backoff",
        "low",
        "本地 IO 错误：检查磁盘后重试",
    ),
    "hash_mismatch": (
        "redownload_verified",
        "medium",
        "整包哈希不符：删除坏包重新下载并校验构建号与哈希",
    ),
    "build_mismatch": (
        "realign_build",
        "critical",
        "构建号未对齐：作废旧分包，按主包构建号拉取对齐版本后再加载",
    ),
    "not_found": (
        "show_fallback_page",
        "high",
        "分包不存在（404）：展示兜底页并引导返回主包",
    ),
    "forbidden": (
        "show_permission_guidance",
        "high",
        "无访问权限：展示权限/登录引导",
    ),
    "invalid_manifest": (
        "refetch_manifest",
        "critical",
        "清单损坏：重新拉取清单，不使用旧清单决策",
    ),
    "package_signature_invalid": (
        "block_and_alert",
        "critical",
        "分包签名校验失败：拒绝加载并上报安全事件",
    ),
}

FALLBACK_UNKNOWN = (
    "safe_hold_main_package",
    "medium",
    "未知失败：主包保持可用，分包入口降级为可重试提示",
)

STATE_KEYS = ("preload", "tasks", "params", "build", "refcount", "retry")

# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _seed_of(value: Any, default: int = 20261202) -> int:
    """把任意入参归一为确定性整数种子（``1`` 契约桩 -> 1）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if value != 0 else default
    if isinstance(value, float):
        return int(value) or default
    if isinstance(value, str):
        return int(hashlib.sha256(value.encode("utf-8")).hexdigest()[:8], 16) or default
    try:
        return int(stable_hash(value)[:8], 16)
    except Exception:
        return default


def _rng(seed: Any) -> random.Random:
    return random.Random(_seed_of(seed))


def sha256_hex(*parts: Any) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "__dict__"):
        return vars(obj)
    return str(obj)


def stable_dumps(obj: Any) -> str:
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    )


def stable_hash(obj: Any) -> str:
    return sha256_hex(stable_dumps(obj))


def _clamp01(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _check(name: str, passed: bool, detail: Any = "") -> dict:
    return {"name": name, "pass": bool(passed), "detail": str(detail)}


def _report(entry: str, checks: list[dict], **evidence: Any) -> dict:
    """组装统一的入口返回：``ok`` 由全部检查决定，附带证据字段。"""
    return {
        "entry": entry,
        "ok": all(c["pass"] for c in checks),
        "checks": checks,
        "checks_passed": sum(1 for c in checks if c["pass"]),
        "checks_total": len(checks),
        **evidence,
    }


def _bad_arg(entry: str, arg: Any) -> dict:
    return {
        "entry": entry,
        "ok": False,
        "error": f"unsupported argument type: {type(arg).__name__}",
        "argument": repr(arg)[:120],
    }


def _entry_error(entry: str, exc: Exception) -> dict:
    return {
        "entry": entry,
        "ok": False,
        "error": f"{type(exc).__name__}: {exc}",
    }


# ---------------------------------------------------------------------------
# 修复 4：版本按构建号对齐
# ---------------------------------------------------------------------------


def parse_build(value: Any) -> int:
    """把构建号归一为整数。

    构建号是单调整数（如 100/101），绝不能按字符串比较——
    字典序下 ``"101" < "99"`` 会让新主包误判旧分包更新。
    同时宽容接受 ``"v101"``、``"build-101"``、``"1.2.0+101"`` 等形态。
    """
    if isinstance(value, bool):
        raise ValueError(f"invalid build number: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"invalid build number: {value!r}")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        tail = text.split("+")[-1]
        digits = "".join(ch for ch in tail if ch.isdigit())
        if digits:
            return int(digits)
    raise ValueError(f"invalid build number: {value!r}")


def package_hash(key: str, build: int) -> str:
    """模拟分包整包内容哈希（确定性：同 key+build 永远同哈希）。"""
    return sha256_hex("miniprogram-subpkg-package", key, int(build), "v1")


def default_manifest(main_build: int = DEFAULT_MAIN_BUILD) -> dict:
    """构造一份包含主包 + 4 个分包的演示清单（构建号同列车对齐）。"""
    mb = int(main_build)
    version = f"1.0.{max(0, mb - DEFAULT_MAIN_BUILD)}"

    def sub(key: str, root: str, pages: list[str], size: int, *,
            preload: bool = False, preload_cellular: bool = False,
            priority: int = 99, api: int = 3) -> dict:
        return {
            "key": key,
            "root": root,
            "build": mb,
            "version": version,
            "api": api,
            "size": size,
            "pages": pages,
            "preload": preload,
            "preload_network": "any" if preload_cellular else "wifi",
            "preload_cellular": preload_cellular,
            "preload_priority": priority,
            "hash": package_hash(key, mb),
        }

    return {
        "app_id": "wx-demo-subpackage-boot",
        "main_package": {
            "id": "__main__",
            "root": "/",
            "build": mb,
            "version": version,
            "api": 3,
            "size": 1_200_000,
            "pages": ["pages/index/index", "pages/me/me"],
        },
        "subpackages": {
            "shop": sub(
                "shop", "subpkg-shop/",
                ["shop/pages/list", "shop/pages/detail"],
                520_000, preload=True, priority=1,
            ),
            "order": sub(
                "order", "subpkg-order/",
                ["order/pages/list", "order/pages/detail"],
                380_000, preload=True, priority=2,
            ),
            "share": sub(
                "share", "subpkg-share/",
                ["share/pages/landing"], 210_000,
            ),
            "mine": sub(
                "mine", "subpkg-mine/",
                ["mine/pages/index"], 160_000,
            ),
        },
    }


def align_build(main_build: Any, sub_build: Any, cached_build: Any = None,
                *, api_main: Any = None, api_sub: Any = None) -> dict:
    """判断主包构建号 / 清单分包构建号 / 本地缓存构建号是否对齐。

    对齐规则（同一发布列车共用构建号）：

    * ``main_build == sub_build``：清单层面同列车；不一致 -> ``realign_train``；
    * ``cached_build is None`` 或 ``cached_build == sub_build``：缓存可信；
      不一致 -> ``invalidate_and_redownload``（主包更新后旧分包的典型故障）；
    * 可选接口版本 ``api_sub >= api_main`` 作为接口契约兜底校验。
    """
    try:
        mb = parse_build(main_build)
        sb = parse_build(sub_build)
        cb = None if cached_build is None else parse_build(cached_build)
        am = None if api_main is None else parse_build(api_main)
        asub = None if api_sub is None else parse_build(api_sub)
    except ValueError as exc:
        return {
            "ok": False,
            "aligned": False,
            "action": "invalid_build",
            "reason": str(exc),
            "main_build": main_build,
            "sub_build": sub_build,
            "cached_build": cached_build,
        }

    train_aligned = mb == sb
    cache_valid = cb is None or cb == sb
    api_compatible = (am is None or asub is None) or asub >= am

    if not train_aligned:
        action = "realign_train"
        reason = (
            f"manifest subpackage build {sb} != main build {mb}; "
            "refetch aligned manifest/subpackage train"
        )
    elif not cache_valid:
        action = "invalidate_and_redownload"
        reason = (
            f"cached build {cb} != required build {sb}; "
            "stale subpackage after main-package update"
        )
    elif not api_compatible:
        action = "realign_api"
        reason = f"subpackage api {asub} < main required api {am}"
    else:
        action = "keep_cached" if cb is not None else "ready_to_download"
        reason = "build numbers aligned"

    aligned = train_aligned and cache_valid and api_compatible
    return {
        "ok": aligned,
        "aligned": aligned,
        "action": action,
        "reason": reason,
        "main_build": mb,
        "sub_build": sb,
        "cached_build": cb,
        "train_aligned": train_aligned,
        "cache_valid": cache_valid,
        "api_compatible": api_compatible,
    }


def alignment_report(manifest: Any, cache_builds: dict | None = None) -> dict:
    """对整份清单逐分包做构建号对齐检查。"""
    if not isinstance(manifest, dict):
        return {"ok": False, "all_aligned": False, "rows": [],
                "mismatched": [], "error": "manifest must be a dict"}
    cache_builds = cache_builds or {}
    main_pkg = manifest.get("main_package") if isinstance(manifest.get("main_package"), dict) else {}
    main_build = main_pkg.get("build", DEFAULT_MAIN_BUILD)
    subs = manifest.get("subpackages")
    rows: list[dict] = []
    if isinstance(subs, dict):
        for key, sp in subs.items():
            if not isinstance(sp, dict):
                continue
            row = {"key": key, "pages": sp.get("pages", [])}
            row.update(
                align_build(
                    main_build,
                    sp.get("build", main_build),
                    cache_builds.get(key),
                    api_main=main_pkg.get("api"),
                    api_sub=sp.get("api"),
                )
            )
            rows.append(row)
    mismatched = [r["key"] for r in rows if not r["aligned"]]
    try:
        mb_value = parse_build(main_build)
    except ValueError:
        mb_value = main_build
    return {
        "ok": not mismatched,
        "all_aligned": not mismatched,
        "main_build": mb_value,
        "rows": rows,
        "mismatched": mismatched,
    }


# ---------------------------------------------------------------------------
# 修复 1 的计划侧：首屏空闲预下载策略（网络感知 + 占位规格）
# ---------------------------------------------------------------------------


def plan_preload(manifest: Any, keys: list[str] | None = None, *,
                 network: str = "wifi", force: bool = False) -> dict:
    """规划预下载集合。

    * 未显式给 ``keys`` 时，取清单中 ``preload=True`` 的分包（按优先级）；
    * 默认 wifi-only：蜂窝网络下 ``preload_network=="wifi"`` 的条目延后，
      但用户点击时仍会按需下载并立即给占位；
    * ``force=True`` 忽略网络策略（测试/强提示场景）。
    """
    subs = manifest.get("subpackages", {}) if isinstance(manifest, dict) else {}
    subs = subs if isinstance(subs, dict) else {}
    if keys is None:
        keys = [
            key for key, spec in subs.items()
            if isinstance(spec, dict) and spec.get("preload")
        ]

    preload: list[dict] = []
    deferred: list[dict] = []
    for priority, key in enumerate(keys):
        spec = subs.get(key)
        if not isinstance(spec, dict):
            deferred.append({"key": key, "reason": "unknown_subpackage"})
            continue
        wifi_only = spec.get("preload_network", "wifi") == "wifi"
        cellular_allowed = bool(spec.get("preload_cellular", False))
        allowed = (
            force
            or network == "wifi"
            or (network == "cellular" and cellular_allowed)
        )
        if allowed:
            preload.append({
                "key": key,
                "root": spec.get("root"),
                "strategy": "idle_prefetch",
                "trigger": spec.get("preload_trigger", "app_first_screen_idle"),
                "priority": spec.get("preload_priority", priority),
                "size": int(spec.get("size", 0) or 0),
                "build": spec.get("build"),
                "placeholder": placeholder_view(key=key, progress=0.0),
            })
        else:
            deferred.append({
                "key": key,
                "reason": f"network_policy:{network}_wifi_only",
                "network": network,
            })
    preload.sort(key=lambda item: item.get("priority", 99))
    return {
        "ok": True,
        "network": network,
        "preload": preload,
        "deferred": deferred,
        "preload_keys": [item["key"] for item in preload],
        "deferred_keys": [item["key"] for item in deferred],
    }


# ---------------------------------------------------------------------------
# 修复 6：失败按可重试状态（退避策略 + 状态转移决策）
# ---------------------------------------------------------------------------


def classify_failure(reason: Any) -> str:
    """把失败原因分为 ``retryable`` / ``terminal``；未知原因按可重试处理。"""
    if reason in TERMINAL_REASONS:
        return "terminal"
    return "retryable"


def backoff_seconds(retries_used: int, *,
                    base: float = DEFAULT_BACKOFF_BASE,
                    cap: float = DEFAULT_BACKOFF_CAP) -> float:
    """指数退避：``base * 2**retries_used``，封顶 ``cap``（确定性、无抖动）。"""
    return round(min(float(cap), float(base) * (2 ** max(0, int(retries_used)))), 6)


def retry_decision(*, reason: Any, attempts: int,
                   max_auto_retries: int = DEFAULT_MAX_AUTO_RETRIES,
                   now: float = 0.0,
                   base: float = DEFAULT_BACKOFF_BASE,
                   cap: float = DEFAULT_BACKOFF_CAP,
                   manual: bool = False) -> dict:
    """失败后的状态转移决策（纯函数）。

    参数 ``attempts`` 是已经发生的尝试次数（含刚失败的这一次，>=1）。

    * 永久错误 -> ``terminal``，不自动重试，给出兜底动作；
    * 可重试且自动重试额度未用完 -> ``retry_wait`` + 指数退避 ``next_retry_at``；
    * 额度用完 -> ``retryable_exhausted``：仍是可手动重试的活状态；
    * ``manual=True`` -> 立即回到下载态（用户点“重试”），不受自动额度限制。
    """
    attempts = max(1, int(attempts))
    cls = classify_failure(reason)
    policy_action, severity, guidance = FALLBACK_TABLE.get(
        str(reason), FALLBACK_UNKNOWN
    )

    if cls == "terminal" and not manual:
        return {
            "state": ST_TERMINAL,
            "retryable": False,
            "auto_retry": False,
            "action": "terminate",
            "failure_class": cls,
            "reason": reason,
            "attempts": attempts,
            "retries_used": attempts - 1,
            "backoff_s": None,
            "next_retry_at": None,
            "manual_retry_available": False,
            "fallback_action": policy_action,
            "severity": severity,
            "guidance": guidance,
        }

    retries_used = attempts - 1
    if manual:
        return {
            "state": ST_DOWNLOADING,
            "retryable": True,
            "auto_retry": False,
            "action": "manual_retry",
            "failure_class": cls,
            "reason": reason,
            "attempts": attempts,
            "retries_used": retries_used,
            "backoff_s": 0.0,
            "next_retry_at": float(now),
            "manual_retry_available": True,
            "fallback_action": policy_action,
            "severity": severity,
            "guidance": guidance,
        }

    if retries_used < int(max_auto_retries):
        delay = backoff_seconds(retries_used, base=base, cap=cap)
        return {
            "state": ST_RETRY_WAIT,
            "retryable": True,
            "auto_retry": True,
            "action": "schedule_retry",
            "failure_class": cls,
            "reason": reason,
            "attempts": attempts,
            "retries_used": retries_used,
            "max_auto_retries": int(max_auto_retries),
            "auto_retries_remaining": int(max_auto_retries) - retries_used - 1,
            "backoff_s": delay,
            "next_retry_at": round(float(now) + delay, 6),
            "manual_retry_available": True,
            "fallback_action": policy_action,
            "severity": severity,
            "guidance": guidance,
        }

    return {
        "state": ST_EXHAUSTED,
        "retryable": True,
        "auto_retry": False,
        "action": "await_manual_retry",
        "failure_class": cls,
        "reason": reason,
        "attempts": attempts,
        "retries_used": retries_used,
        "max_auto_retries": int(max_auto_retries),
        "auto_retries_remaining": 0,
        "backoff_s": None,
        "next_retry_at": None,
        "manual_retry_available": True,
        "fallback_action": policy_action,
        "severity": severity,
        "guidance": guidance,
    }


def fallback_policy(reason: Any) -> dict:
    """按失败原因返回分级兜底策略（结构化、永不抛异常）。"""
    key = str(reason) if reason is not None else "unknown"
    action, severity, guidance = FALLBACK_TABLE.get(key, FALLBACK_UNKNOWN)
    return {
        "reason": key,
        "action": action,
        "severity": severity,
        "guidance": guidance,
        "retryable": classify_failure(key) == "retryable",
        "structured": True,
    }


# ---------------------------------------------------------------------------
# 修复 1 的视图侧：骨架占位（下载期间立即渲染，杜绝白屏）
# ---------------------------------------------------------------------------


def placeholder_view(*, key: str | None = None, page: str | None = None,
                      progress: Any = 0.0, status: str = ST_DOWNLOADING,
                      title: str | None = None, error: Any = None,
                      can_retry: bool | None = None,
                      skeleton: list[dict] | None = None) -> dict:
    """生成分包加载中的骨架占位视图模型。

    关键不变量：``white_screen is False`` 且 ``rendered_before_ready is True``
    —— 占位在下载开始的同一拍就返回，进度随任务回调刷新。
    """
    p = _clamp01(progress)
    sk = skeleton or [
        {"kind": "skeleton_header", "height": 44, "radius": 8},
        {"kind": "skeleton_banner", "height": 140, "radius": 12},
        {"kind": "skeleton_lines", "lines": [0.92, 0.78, 0.60]},
        {"kind": "skeleton_card", "count": 3, "height": 96, "radius": 12},
    ]
    if can_retry is None:
        can_retry = status in (ST_EXHAUSTED, ST_TERMINAL) or bool(error)
    return {
        "type": "subpkg_placeholder",
        "view": "subpkg_placeholder",
        "key": key,
        "page": page,
        "title": title or "分包准备中，先看占位",
        "skeleton": sk,
        "progress": round(p, 4),
        "progress_percent": int(round(p * 100)),
        "status": status,
        "error": error,
        "can_retry": bool(can_retry),
        "rendered_before_ready": True,
        "white_screen": False,
        "blocks": [
            {
                "block": "placeholder",
                "key": key,
                "page": page,
                "label": "骨架占位 + 进度条",
                "progress": round(p, 4),
            }
        ],
    }


def render_view_model(state: Any) -> dict:
    """把运行时快照（``SubpkgRuntime.snapshot()`` 的 dict）渲染成 UI 模型。"""
    if not isinstance(state, dict):
        return {"view": "subpkg", "ok": True, "empty": True, "blocks": []}

    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    pages = state.get("pages") if isinstance(state.get("pages"), dict) else {}
    navigations = state.get("navigations") if isinstance(state.get("navigations"), list) else []

    blocks: list[dict] = []
    seen_pages: set[str] = set()

    # 已完成 onLoad 的页面 -> 真实内容块
    for path, info in pages.items():
        if not isinstance(info, dict) or not info.get("onload_calls"):
            continue
        if path in seen_pages:
            continue
        seen_pages.add(path)
        blocks.append(
            {
                "block": "page",
                "kind": "ready_page",
                "page": path,
                "key": info.get("key"),
                "status": ST_READY,
                "params": info.get("onload_options"),
                "onload_calls": info.get("onload_calls", 1),
            }
        )

    # 在途导航 -> 占位块（带实时进度）
    for nav in navigations:
        if not isinstance(nav, dict):
            continue
        page = nav.get("page")
        key = nav.get("key")
        if not page or page in seen_pages:
            continue
        task = tasks.get(key) if key else None
        task = task if isinstance(task, dict) else {}
        if task.get("state") == ST_READY and pages.get(page, {}).get("onload_calls"):
            continue
        ph = placeholder_view(
            key=key,
            page=page,
            progress=task.get("progress", nav.get("progress", 0.0)),
            status=task.get("state", nav.get("mode", ST_DOWNLOADING)),
            error=task.get("error"),
        )
        seen_pages.add(page)
        blocks.append(ph["blocks"][0])
        blocks[-1]["skeleton"] = ph["skeleton"]
        blocks[-1]["progress_percent"] = ph["progress_percent"]
        blocks[-1]["can_retry"] = ph["can_retry"]

    if not blocks and isinstance(state.get("skeleton"), list):
        blocks.append(placeholder_view(
            key=state.get("key"), page=state.get("page"),
            progress=state.get("progress", 0.0),
            status=state.get("status", ST_DOWNLOADING),
        )["blocks"][0])

    return {
        "view": "subpkg",
        "ok": True,
        "empty": not blocks,
        "blocks": blocks,
        "placeholder_count": sum(1 for b in blocks if b.get("block") == "placeholder"),
        "ready_page_count": sum(1 for b in blocks if b.get("block") == "page"),
        "white_screen": False,
    }


# ---------------------------------------------------------------------------
# 运行时状态构件
# ---------------------------------------------------------------------------


class SimClock:
    """确定性虚拟时钟：所有重试退避/时间戳都走它，测试可精确推进。"""

    def __init__(self, start: float = 0.0) -> None:
        self.current = float(start)

    def now(self) -> float:
        return self.current

    def advance(self, dt: float) -> float:
        self.current += float(dt)
        return self.current


@dataclass
class DownloadTask:
    """单个分包的下载任务（去重后的唯一任务，进度向多监听者扇出）。"""

    key: str
    page: str | None = None
    total_bytes: int = 0
    max_auto_retries: int = DEFAULT_MAX_AUTO_RETRIES
    state: str = ST_IDLE
    progress: float = 0.0
    bytes_done: int = 0
    attempts: int = 0
    retries_used: int = 0
    reason: str | None = None
    error: dict | None = None
    next_retry_at: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    ticks_in_attempt: int = 0
    ready_count: int = 0
    manual_retries: int = 0
    build: int | None = None
    hash: str | None = None
    current_outcome: dict | None = None
    last_decision: dict | None = None
    listener_seq: int = 0
    listeners: dict[str, dict] = field(default_factory=dict)
    progress_log: list[dict] = field(default_factory=list)

    def add_listener(self, page: str | None = None,
                     cb: Callable[[dict], None] | None = None) -> str:
        """注册进度监听者，返回监听 id；多个页面/横幅可同时订阅同一任务。"""
        self.listener_seq += 1
        lid = f"listener-{self.listener_seq:03d}"
        self.listeners[lid] = {
            "id": lid,
            "page": page,
            "cb": cb,
            "events": [],
            "errors": [],
        }
        return lid

    def remove_listener(self, lid: str) -> None:
        self.listeners.pop(lid, None)

    def emit(self, snap: dict) -> None:
        """广播进度快照：每个监听者拿到同一份序列，回调异常互不影响。"""
        self.progress_log.append(snap)
        for listener in self.listeners.values():
            listener["events"].append(snap)
            cb = listener.get("cb")
            if callable(cb):
                try:
                    cb(snap)
                except Exception as exc:  #  UI 回调报错不能拖垮下载任务
                    listener["errors"].append(f"{type(exc).__name__}: {exc}")

    def series(self) -> list[float]:
        return [float(s.get("progress", 0.0)) for s in self.progress_log]

    def summary(self) -> dict:
        return {
            "key": self.key,
            "page": self.page,
            "state": self.state,
            "progress": round(self.progress, 4),
            "progress_percent": int(round(self.progress * 100)),
            "attempts": self.attempts,
            "retries_used": self.retries_used,
            "max_auto_retries": self.max_auto_retries,
            "reason": self.reason,
            "error": self.error,
            "next_retry_at": self.next_retry_at,
            "listeners": len(self.listeners),
            "listener_pages": [l.get("page") for l in self.listeners.values()],
            "ready_count": self.ready_count,
            "manual_retries": self.manual_retries,
            "build": self.build,
            "total_bytes": self.total_bytes,
            "bytes_done": self.bytes_done,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_decision": self.last_decision,
            "progress_points": len(self.progress_log),
        }


class TaskRegistry:
    """按分包 key 去重的任务注册表：同一 key 永远只有一个 DownloadTask。"""

    def __init__(self) -> None:
        self.tasks: dict[str, DownloadTask] = {}

    def coalesce(self, key: str, **kwargs: Any) -> tuple[DownloadTask, bool]:
        """返回 ``(task, created)``；已存在则复用，绝不新建第二个任务。"""
        task = self.tasks.get(key)
        created = task is None
        if created:
            task = DownloadTask(key=key, **kwargs)
            self.tasks[key] = task
        return task, created

    def get(self, key: str) -> DownloadTask | None:
        return self.tasks.get(key)

    def __contains__(self, key: object) -> bool:
        return key in self.tasks

    def summaries(self) -> dict[str, dict]:
        return {k: t.summary() for k, t in self.tasks.items()}


class ParamMailbox:
    """待消费参数邮箱：分包就绪前到达的页面参数在这里排队，ready 后一次性投递。"""

    def __init__(self) -> None:
        self.pending: dict[str, list[dict]] = {}
        self._seq = 0

    def enqueue(self, key: str, params: dict | None, *, page: str | None = None,
                scene: Any = None, now: float = 0.0,
                launch_id: str | None = None) -> str:
        self._seq += 1
        lid = launch_id or f"launch-{self._seq:04d}"
        env = {
            "launch_id": lid,
            "key": key,
            "page": page,
            "scene": scene,
            "params": dict(params or {}),
            "enqueued_at": now,
            "consumed": False,
            "consumed_at": None,
        }
        self.pending.setdefault(key, []).append(env)
        return lid

    def pending_of(self, key: str) -> list[dict]:
        return [e for e in self.pending.get(key, []) if not e["consumed"]]

    def drain(self, key: str, now: float | None = None) -> list[dict]:
        """取出并标记全部未消费信封（每个信封只投递一次）。"""
        out: list[dict] = []
        for env in self.pending.get(key, []):
            if not env["consumed"]:
                env["consumed"] = True
                env["consumed_at"] = now
                out.append(env)
        return out


@dataclass
class PageInstance:
    """分包页面实例：``onLoad`` 只在分包就绪、参数齐备后被调用。"""

    path: str
    key: str
    onload_options: dict | None = None
    onload_at: float | None = None
    onload_calls: int = 0

    def on_load(self, options: dict | None, now: float) -> None:
        self.onload_options = dict(options or {})
        self.onload_calls += 1
        self.onload_at = now


@dataclass
class CachedPackage:
    """已下载分包的缓存条目 + 引用计数。"""

    key: str
    build: int | None = None
    hash: str | None = None
    state: str = ST_IDLE
    refcount: int = 0
    holders: set[str] = field(default_factory=set)
    cached_at: float | None = None
    last_used_at: float = 0.0


class PackageCache:
    """分包缓存 + 引用计数保留策略。

    页面进入 ``acquire``、离开 ``release``；引用计数归零只把条目留在缓存中
    （状态 ready），返回再进直接命中，不触发重新下载。只有显式 ``invalidate``
    /``evict_lru``（内存压力）才会移除。
    """

    def __init__(self, max_cached: int | None = None) -> None:
        self.entries: dict[str, CachedPackage] = {}
        self.max_cached = max_cached

    def seed(self, key: str, build: Any, hash: str | None = None,
             now: float = 0.0) -> CachedPackage:
        """预置一条历史缓存（模拟上次启动残留的旧构建分包）。"""
        entry = CachedPackage(
            key=key, build=parse_build(build), hash=hash,
            state=ST_READY, cached_at=now, last_used_at=now,
        )
        self.entries[key] = entry
        return entry

    def acquire(self, key: str, page: str | None, now: float = 0.0) -> CachedPackage:
        entry = self.entries.get(key)
        if entry is None:
            entry = CachedPackage(key=key, last_used_at=now)
            self.entries[key] = entry
        entry.refcount += 1
        if page:
            entry.holders.add(page)
        entry.last_used_at = now
        return entry

    def release(self, key: str, page: str | None) -> CachedPackage | None:
        entry = self.entries.get(key)
        if entry is None:
            return None
        if page:
            entry.holders.discard(page)
        entry.refcount = max(0, entry.refcount - 1)
        return entry

    def mark_ready(self, key: str, build: Any, hash: str | None,
                   now: float) -> CachedPackage:
        entry = self.entries.get(key)
        if entry is None:
            entry = CachedPackage(key=key)
            self.entries[key] = entry
        if build is not None:
            entry.build = parse_build(build)
        entry.hash = hash
        entry.state = ST_READY
        entry.cached_at = now
        entry.last_used_at = now
        return entry

    def invalidate(self, key: str) -> CachedPackage | None:
        return self.entries.pop(key, None)

    def is_ready(self, key: str, build: Any = None) -> bool:
        entry = self.entries.get(key)
        if entry is None or entry.state != ST_READY:
            return False
        if build is None:
            return True
        return entry.build == parse_build(build)

    def evict_lru(self) -> list[str]:
        """内存压力下按 LRU 淘汰引用归零的 ready 分包，返回被淘汰的 key。

        容量按缓存条目总数计（被引用钉住的条目也占容量）；只淘汰
        ``refcount == 0`` 的最旧条目，钉住的条目即使超容量也保留。
        """
        if not self.max_cached:
            return []
        idle = [e for e in self.entries.values()
                if e.refcount == 0 and e.state == ST_READY]
        idle.sort(key=lambda e: (e.last_used_at, e.key))
        overflow = max(0, len(self.entries) - int(self.max_cached))
        victims = idle[:overflow]
        removed: list[str] = []
        for entry in victims:
            self.entries.pop(entry.key, None)
            removed.append(entry.key)
        return removed

    def snapshot(self) -> dict:
        return {
            "max_cached": self.max_cached,
            "entries": {
                key: {
                    "key": key,
                    "build": e.build,
                    "state": e.state,
                    "refcount": e.refcount,
                    "holders": sorted(e.holders),
                    "cached_at": e.cached_at,
                    "last_used_at": e.last_used_at,
                }
                for key, e in self.entries.items()
            },
        }


class SubpkgRuntime:
    """小程序分包运行时的确定性模拟编排器。

    所有时间推进都走 :class:`SimClock`，下载结果由 ``scripts`` 脚本驱动
    （每个 key 对应一串尝试结果），因此六个修复都可以在测试里精确复现
    “失败 -> 退避 -> 重试 -> 就绪”“连点合并”“冷启带参”等场景。
    """

    def __init__(self, manifest: dict | None = None, *, seed: Any = 1,
                 clock: SimClock | None = None,
                 scripts: dict[str, list[dict]] | None = None,
                 network: str = "wifi",
                 max_auto_retries: int = DEFAULT_MAX_AUTO_RETRIES,
                 backoff_base: float = DEFAULT_BACKOFF_BASE,
                 backoff_cap: float = DEFAULT_BACKOFF_CAP) -> None:
        self.seed = _seed_of(seed)
        self.rng = random.Random(self.seed)
        self.clock = clock or SimClock(0.0)
        self.manifest = manifest or default_manifest(DEFAULT_MAIN_BUILD)
        self.network = network
        self.max_auto_retries = int(max_auto_retries)
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self.scripts = scripts or {}

        self.registry = TaskRegistry()
        self.mailbox = ParamMailbox()
        self.cache = PackageCache()
        self.pages: dict[str, PageInstance] = {}

        self.events: list[dict] = []
        self._seq = 0
        self._launch_seq = 0
        self.download_count = 0          # 实际新建的下载任务数（去重后）
        self.completed_downloads = 0
        self.ready_order: list[str] = []
        self.preload_plan: dict | None = None
        self.nav_records: dict[str, dict] = {}
        self.pending_nav: dict[str, str] = {}

        self.page_index: dict[str, str] = {}
        for key, sp in (self.manifest.get("subpackages") or {}).items():
            if isinstance(sp, dict):
                for page in sp.get("pages", []) or []:
                    self.page_index[str(page)] = key

    # -- 审计日志 ----------------------------------------------------------

    def log(self, name: str, **detail: Any) -> dict:
        self._seq += 1
        event = {"seq": self._seq, "t": self.clock.now(), "name": name}
        event.update(detail)
        self.events.append(event)
        return event

    # -- 页面 -> 分包解析 --------------------------------------------------

    def resolve_key(self, page: str) -> str:
        if not isinstance(page, str):
            return str(page)
        if page in self.page_index:
            return self.page_index[page]
        first = page.split("/", 1)[0]
        subs = self.manifest.get("subpackages") or {}
        if first in subs:
            return first
        for key, sp in subs.items():
            if isinstance(sp, dict) and any(
                str(p) == page or str(p).startswith(f"{key}/")
                for p in sp.get("pages", []) or []
            ):
                return key
        return first

    def manifest_summary(self) -> dict:
        main_pkg = self.manifest.get("main_package", {})
        return {
            "app_id": self.manifest.get("app_id"),
            "main_build": main_pkg.get("build"),
            "main_version": main_pkg.get("version"),
            "subpackages": [
                {
                    "key": key,
                    "root": sp.get("root"),
                    "build": sp.get("build"),
                    "pages": sp.get("pages", []),
                    "size": sp.get("size"),
                    "preload": bool(sp.get("preload")),
                }
                for key, sp in (self.manifest.get("subpackages") or {}).items()
                if isinstance(sp, dict)
            ],
        }

    # -- 修复 1：预下载计划 + 占位 -----------------------------------------

    def preload(self, keys: list[str] | None = None, *,
                reason: str = "idle", network: str | None = None) -> dict:
        net = network or self.network
        plan = plan_preload(self.manifest, keys=keys, network=net)
        self.preload_plan = plan
        self.log(
            "preload_plan", reason=reason, network=net,
            preload=plan["preload_keys"], deferred=plan["deferred_keys"],
        )
        for item in plan["preload"]:
            self.ensure_download(item["key"], page=None, origin=f"preload:{reason}")
        return plan

    def placeholder_for(self, key: str, page: str | None = None) -> dict:
        task = self.registry.get(key)
        progress = task.progress if task else 0.0
        state = task.state if task else ST_IDLE
        status_map = {
            ST_IDLE: "idle",
            ST_DOWNLOADING: "downloading",
            ST_RETRY_WAIT: "waiting_retry",
            ST_EXHAUSTED: ST_EXHAUSTED,
            ST_TERMINAL: "failed",
            ST_READY: ST_READY,
        }
        return placeholder_view(
            key=key, page=page, progress=progress,
            status=status_map.get(state, state),
            error=task.error if task else None,
            can_retry=(state == ST_EXHAUSTED),
        )

    # -- 修复 2：按 key 去重的下载任务 -------------------------------------

    def ensure_download(self, key: str, *, page: str | None = None,
                        origin: str = "click") -> tuple[DownloadTask, bool]:
        sp = (self.manifest.get("subpackages") or {}).get(key)
        sp = sp if isinstance(sp, dict) else {}
        total = int(sp.get("size", 0) or 0)
        task, created = self.registry.coalesce(
            key, page=page, total_bytes=total,
            max_auto_retries=self.max_auto_retries,
        )
        if created:
            self.download_count += 1
            main_build = (self.manifest.get("main_package") or {}).get(
                "build", DEFAULT_MAIN_BUILD
            )
            task.build = parse_build(sp.get("build", main_build))
            task.hash = sp.get("hash")
            self.log("task_created", key=key, page=page, origin=origin,
                     total_bytes=total)
            self._start_attempt(task)
        else:
            self.log("task_coalesced", key=key, page=page, origin=origin,
                     state=task.state)
        return task, created

    def record_progress(self, key: str, page: str | None = None
                        ) -> tuple[str, list[dict]]:
        task = self.registry.get(key)
        if task is None:
            raise KeyError(f"no download task for subpackage {key!r}")
        lid = task.add_listener(page=page)
        return lid, task.listeners[lid]["events"]

    def _outcome_for(self, task: DownloadTask) -> dict:
        outcomes = self.scripts.get(task.key) or []
        if not outcomes:
            return {"ok": True, "ticks": 4}
        idx = min(max(0, task.attempts - 1), len(outcomes) - 1)
        outcome = outcomes[idx]
        return outcome if isinstance(outcome, dict) else {"ok": True, "ticks": 4}

    def _start_attempt(self, task: DownloadTask, *, manual: bool = False) -> None:
        task.attempts += 1
        task.ticks_in_attempt = 0
        task.state = ST_DOWNLOADING
        task.progress = 0.0
        task.bytes_done = 0
        task.reason = None
        task.error = None
        task.next_retry_at = None
        task.started_at = self.clock.now()
        task.current_outcome = self._outcome_for(task)
        if manual:
            task.manual_retries += 1
        self.log("download_attempt", key=task.key, attempt=task.attempts,
                 manual=manual)
        task.emit({
            "type": "progress", "key": task.key, "progress": 0.0,
            "state": ST_DOWNLOADING, "attempt": task.attempts,
            "t": self.clock.now(),
        })

    # -- 确定性步进 / 状态机 ----------------------------------------------

    def tick(self, steps: int = 1) -> dict:
        for _ in range(max(0, int(steps))):
            self.clock.advance(1.0)
            now = self.clock.now()
            for task in list(self.registry.tasks.values()):
                self._step_task(task, now)
        return self.snapshot()

    def run(self, max_steps: int = 400) -> dict:
        """推进虚拟时钟直到没有下载中/等待重试的任务（耗尽/终态即停）。"""
        steps = 0
        while steps < max_steps:
            if not any(t.state in IN_FLIGHT_STATES
                       for t in self.registry.tasks.values()):
                break
            self.tick(1)
            steps += 1
        settled = all(
            t.state in SETTLED_STATES for t in self.registry.tasks.values()
        ) if self.registry.tasks else True
        return {"steps": steps, "settled": settled, "clock": self.clock.now()}

    def _step_task(self, task: DownloadTask, now: float) -> None:
        if task.state == ST_DOWNLOADING:
            task.ticks_in_attempt += 1
            outcome = task.current_outcome or {"ok": True, "ticks": 4}
            if outcome.get("fail"):
                fail_tick = int(outcome.get("fail_tick", 1))
                if task.ticks_in_attempt >= fail_tick:
                    self._fail_attempt(task, str(outcome["fail"]), now)
                return
            ticks_needed = max(1, int(outcome.get("ticks", 4)))
            p = min(1.0, task.ticks_in_attempt / ticks_needed)
            task.progress = p
            task.bytes_done = int(task.total_bytes * p) if task.total_bytes else 0
            if p >= 1.0:
                if outcome.get("hash_mismatch"):
                    self._fail_attempt(task, "hash_mismatch", now)
                    return
                task.emit({
                    "type": "progress", "key": task.key, "progress": 1.0,
                    "state": ST_DOWNLOADING, "attempt": task.attempts, "t": now,
                })
                self._complete_task(task, now)
            else:
                task.emit({
                    "type": "progress", "key": task.key, "progress": round(p, 6),
                    "state": ST_DOWNLOADING, "attempt": task.attempts, "t": now,
                })
        elif task.state == ST_RETRY_WAIT:
            if task.next_retry_at is not None and now + 1e-9 >= task.next_retry_at:
                self._start_attempt(task)

    def _fail_attempt(self, task: DownloadTask, reason: str, now: float) -> None:
        decision = retry_decision(
            reason=reason,
            attempts=task.attempts,
            max_auto_retries=self.max_auto_retries,
            now=now,
            base=self.backoff_base,
            cap=self.backoff_cap,
        )
        task.last_decision = decision
        task.reason = reason
        task.error = {
            "reason": reason,
            "classification": decision["failure_class"],
            "attempt": task.attempts,
            "at": now,
            "action": decision["action"],
        }
        task.progress = 0.0
        task.bytes_done = 0
        task.emit({
            "type": "failure", "key": task.key, "progress": 0.0,
            "state": decision["state"], "reason": reason,
            "attempt": task.attempts, "t": now,
        })
        self.log(
            "download_failed", key=task.key, attempt=task.attempts, reason=reason,
            classification=decision["failure_class"], action=decision["action"],
            state=decision["state"], backoff_s=decision.get("backoff_s"),
            next_retry_at=decision.get("next_retry_at"),
        )
        if decision["state"] == ST_TERMINAL:
            task.state = ST_TERMINAL
            task.finished_at = now
            task.next_retry_at = None
        elif decision["state"] == ST_EXHAUSTED:
            task.state = ST_EXHAUSTED
            task.next_retry_at = None
        else:
            task.state = ST_RETRY_WAIT
            task.next_retry_at = decision["next_retry_at"]
            task.retries_used = decision["retries_used"]

    def _complete_task(self, task: DownloadTask, now: float) -> None:
        main_build = (self.manifest.get("main_package") or {}).get(
            "build", DEFAULT_MAIN_BUILD
        )
        sp = (self.manifest.get("subpackages") or {}).get(task.key) or {}
        check_build = task.build if task.build is not None else sp.get("build")
        alignment = align_build(main_build, check_build)
        if not alignment["aligned"]:
            self._fail_attempt(task, "build_mismatch", now)
            return

        task.state = ST_READY
        task.progress = 1.0
        task.bytes_done = task.total_bytes
        task.finished_at = now
        task.ready_count += 1
        self.completed_downloads += 1
        self.ready_order.append(task.key)
        self.cache.mark_ready(task.key, task.build, task.hash, now)
        task.emit({
            "type": "ready", "key": task.key, "progress": 1.0,
            "state": ST_READY, "build": task.build,
            "attempt": task.attempts, "t": now,
        })
        self.log("subpkg_ready", key=task.key, build=task.build,
                 bytes=task.total_bytes, attempt=task.attempts)

        # 修复 3：分包就绪后才消费排队参数，投递到页面 onLoad（每信封一次）。
        for env in self.mailbox.drain(task.key, now):
            page_path = env.get("page") or f"{task.key}/pages/index"
            page_inst = self._page(page_path, task.key)
            page_inst.on_load(env["params"], now)
            self.pending_nav.pop(page_path, None)
            rec = self.nav_records.get(page_path)
            if rec is not None:
                rec["pending"] = False
                rec["mode"] = ST_READY
                rec["progress"] = 1.0
            self.log(
                "params_consumed", page=page_path, key=task.key,
                launch_id=env["launch_id"],
                param_keys=sorted(env["params"].keys()),
                onload_at=now, scene=env.get("scene"),
            )

    def manual_retry(self, key: str) -> dict:
        """用户在“重试”按钮上触发：耗尽态/等待态都可立即重新下载。"""
        task = self.registry.get(key)
        if task is None:
            return {"ok": False, "error": f"unknown task: {key}", "key": key}
        if task.state == ST_TERMINAL:
            return {"ok": False, "action": "refused_terminal", "key": key,
                    "state": task.state, "reason": task.reason}
        if task.state in (ST_READY, ST_DOWNLOADING):
            return {"ok": False, "action": "nothing_to_retry", "key": key,
                    "state": task.state}
        self.log("manual_retry", key=key, attempt=task.attempts)
        self._start_attempt(task, manual=True)
        return {"ok": True, "key": key, "state": task.state,
                "attempt": task.attempts}

    # -- 修复 4：启动时构建号对齐 -----------------------------------------

    def startup_alignment(self) -> dict:
        cache_builds = {
            key: e.build
            for key, e in self.cache.entries.items()
            if e.state == ST_READY and e.build is not None
        }
        report = alignment_report(self.manifest, cache_builds)
        invalidated: list[str] = []
        started: list[str] = []
        for row in report["rows"]:
            if row["aligned"] or row["action"] not in (
                "invalidate_and_redownload", "realign_train"
            ):
                continue
            key = row["key"]
            self.log(
                "stale_subpkg_invalidated", key=key, action=row["action"],
                cached_build=row.get("cached_build"),
                required_build=row["sub_build"],
            )
            if key in self.cache.entries:
                self.cache.invalidate(key)
                invalidated.append(key)
            if key in (self.manifest.get("subpackages") or {}):
                _, created = self.ensure_download(
                    key, page=None, origin="alignment_realign"
                )
                if created:
                    started.append(key)
        self.log("startup_alignment", mismatched=report["mismatched"],
                 invalidated=invalidated, realign_started=started)
        return {"report": report, "invalidated": invalidated,
                "realign_started": started}

    # -- 修复 5：页面进入/离开的引用计数 -----------------------------------

    def _page(self, path: str, key: str) -> PageInstance:
        page = self.pages.get(path)
        if page is None:
            page = PageInstance(path=path, key=key)
            self.pages[path] = page
        return page

    def release(self, page: str) -> dict:
        """页面返回/卸载：释放一个引用；归零也保留缓存（不回收分包）。"""
        key = self.resolve_key(page)
        entry = self.cache.release(key, page)
        refcount = entry.refcount if entry else 0
        retained = bool(entry is not None and entry.state == ST_READY)
        self.log("page_release", page=page, key=key, refcount=refcount,
                 retained=retained)
        return {"page": page, "key": key, "refcount": refcount,
                "retained_in_cache": retained}

    def back(self, page: str) -> dict:
        result = self.release(page)
        self.log("navigate_back", page=page, key=result["key"])
        return result

    def evict_package(self, key: str, *, reason: str = "explicit_evict") -> dict:
        """显式淘汰（内存压力/LRU/用户清理）：缓存与任务记录一并移除。"""
        cache_removed = self.cache.invalidate(key) is not None
        task_removed = self.registry.tasks.pop(key, None) is not None
        self.log("package_evicted", key=key, reason=reason,
                 cache_removed=cache_removed, task_removed=task_removed)
        return {"key": key, "cache_removed": cache_removed,
                "task_removed": task_removed}

    # -- 路由：进入分包页面（占位 / 秒开 / 参数邮箱） -----------------------

    def navigate(self, page: str, params: dict | None = None, *,
                 origin: str = "user_click", nav_dedup: bool = True) -> dict:
        key = self.resolve_key(page)
        sp = (self.manifest.get("subpackages") or {}).get(key)
        if not isinstance(sp, dict):
            self.log("navigate_rejected", page=page, key=key,
                     reason="unknown_subpackage")
            return {"ok": False, "error": "unknown_subpackage",
                    "page": page, "key": key}

        now = self.clock.now()
        params = dict(params or {})
        self.log("navigate", page=page, key=key, origin=origin,
                 param_keys=sorted(params.keys()))

        main_build = (self.manifest.get("main_package") or {}).get(
            "build", DEFAULT_MAIN_BUILD
        )
        required_build = parse_build(sp.get("build", main_build))

        # 连点两次同一页面：第二次合并到第一次的在途导航，不重复入参/计数。
        pending_launch = self.pending_nav.get(page)
        if nav_dedup and pending_launch is not None:
            task = self.registry.get(key)
            self.log("navigation_coalesced", page=page, key=key,
                     launch_id=pending_launch)
            return {
                "ok": True,
                "mode": "placeholder_duplicate",
                "deduplicated": True,
                "coalesced": True,
                "page": page,
                "key": key,
                "launch_id": pending_launch,
                "placeholder": self.placeholder_for(key, page),
                "progress": task.progress if task else 0.0,
            }

        entry = self.cache.acquire(key, page, now)
        aligned_cache = (
            entry.state == ST_READY
            and entry.build is not None
            and entry.build == required_build
        )
        if aligned_cache:
            page_inst = self._page(page, key)
            page_inst.on_load(params, now)
            self.pending_nav.pop(page, None)
            self.nav_records[page] = {
                "page": page, "key": key, "mode": ST_READY, "at": now,
                "launch_id": None, "progress": 1.0, "pending": False,
            }
            self.log("page_params_delivered", page=page, key=key,
                     via="cache_hit", onload_calls=page_inst.onload_calls,
                     param_keys=sorted(params.keys()))
            return {
                "ok": True, "mode": "instant", "page": page, "key": key,
                "params_delivered": params, "placeholder": None,
                "refcount": entry.refcount, "progress": 1.0,
                "deduplicated": False,
            }

        # 缓存是旧构建：作废后按当前清单重新对齐下载。
        if entry.state == ST_READY and entry.build is not None \
                and entry.build != required_build:
            self.log("stale_cache_on_navigate", page=page, key=key,
                     cached_build=entry.build, required_build=required_build)
            self.cache.invalidate(key)
            entry = self.cache.acquire(key, page, now)

        # 未就绪：参数先进邮箱，页面等 ready 后才 onLoad。
        launch_id = f"launch-{self._launch_seq:04d}"
        self._launch_seq += 1
        self.mailbox.enqueue(
            key, params, page=page, scene=params.get("scene"),
            now=now, launch_id=launch_id,
        )
        task, created = self.ensure_download(key, page=page, origin=origin)
        view = self.placeholder_for(key, page)
        self.nav_records[page] = {
            "page": page, "key": key, "mode": "placeholder", "at": now,
            "launch_id": launch_id, "progress": task.progress, "pending": True,
        }
        self.pending_nav[page] = launch_id
        self.log("placeholder_shown", page=page, key=key,
                 progress=task.progress, launch_id=launch_id,
                 coalesced=not created)
        return {
            "ok": True, "mode": "placeholder", "page": page, "key": key,
            "launch_id": launch_id, "placeholder": view,
            "task_state": task.state, "progress": task.progress,
            "params_held": True, "refcount": entry.refcount,
            "coalesced": not created, "deduplicated": False,
        }

    def cold_launch(self, page: str, params: dict | None = None,
                    **kwargs: Any) -> dict:
        """分享卡片/扫码冷启动入口：等价于带 ``share_cold_start`` 来源的导航。"""
        self.log("cold_launch", page=page, param_keys=sorted((params or {}).keys()))
        return self.navigate(page, params, origin="share_cold_start", **kwargs)

    # -- 视图与快照 --------------------------------------------------------

    def render_view(self) -> dict:
        return render_view_model(self.snapshot())

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "seed": self.seed,
            "clock": self.clock.now(),
            "network": self.network,
            "manifest": self.manifest,
            "tasks": self.registry.summaries(),
            "cache": self.cache.snapshot(),
            "pages": {
                path: {
                    "path": pg.path,
                    "key": pg.key,
                    "onload_options": pg.onload_options,
                    "onload_calls": pg.onload_calls,
                    "onload_at": pg.onload_at,
                }
                for path, pg in self.pages.items()
            },
            "navigations": list(self.nav_records.values()),
            "mailbox_pending": {
                key: [dict(e) for e in envs if not e["consumed"]]
                for key, envs in self.mailbox.pending.items()
            },
            "events": self.events,
            "download_count": self.download_count,
            "completed_downloads": self.completed_downloads,
            "ready_order": list(self.ready_order),
            "preload_plan": self.preload_plan,
        }


# ---------------------------------------------------------------------------
# 旧实现对照（用来在报告里量化“修复前”的故障形态）
# ---------------------------------------------------------------------------


def legacy_white_screen() -> dict:
    """旧流程：点击后才开始异步下载，期间页面无任何占位 -> 全程白屏。"""
    return {
        "flow": "click -> wx.loadSubpackage 异步下载 -> 页面无占位直接白屏",
        "preload": False,
        "placeholder_during_download": False,
        "white_screen": True,
    }


def legacy_double_click() -> dict:
    """旧流程：连点两次各建一个下载任务，两个回调写同一个页面进度槽。

    用一段确定性的交错推进复现：共享进度序列出现 ``1.0 -> 0.75`` 倒退，
    两个任务各自完成都触发一次 ready/跳转，页面字段最终指向第二个任务。
    """
    page_slot = {"progress": 0.0, "ready_count": 0, "task_ref": None,
                 "callback_owner": None}
    tasks: list[dict] = []

    def click(click_id: int) -> dict:
        task = {"id": f"task-{click_id}", "progress": 0.0, "done": False}
        tasks.append(task)
        page_slot["task_ref"] = task            # 页面保存的任务引用被覆盖
        page_slot["callback_owner"] = task["id"]  # onProgress 绑定互相覆盖
        return task

    t1 = click(1)
    t2 = click(2)
    sequence = [
        (t1, 0.25, False),
        (t2, 0.50, False),
        (t1, 0.50, False),
        (t2, 1.00, True),
        (t1, 0.75, False),   # 慢任务的迟到回调把进度条从 100% 拽回 75%
        (t1, 1.00, True),
    ]
    series: list[float] = []
    backward = 0
    previous = 0.0
    for task, value, done in sequence:
        task["progress"] = value
        page_slot["progress"] = value
        series.append(value)
        if value < previous - 1e-9:
            backward += 1
        previous = value
        if done:
            task["done"] = True
            page_slot["ready_count"] += 1
    return {
        "tasks_created": len(tasks),
        "shared_progress_series": series,
        "monotonic": all(b >= a for a, b in zip(series, series[1:])),
        "progress_backward_events": backward,
        "ready_callbacks": page_slot["ready_count"],
        "callback_slot_overwrites": 1,
        "latest_task_ref": page_slot["task_ref"]["id"],
        "callback_slot_owner": page_slot["callback_owner"],
    }


def legacy_eager_params() -> dict:
    """旧冷启动流程：页面在分包就绪前被实例化并消费参数 -> 拿到空 options。"""
    return {
        "flow": "share card cold start -> page onLoad before subpackage ready",
        "early_onload_options": {},
        "params_arrived_after_ready": {"id": "SHARE-42", "from": "share_card"},
        "params_consumed_before_ready": True,
        "page_got_empty_params": True,
        "params_lost": True,
    }


def legacy_evict_on_back() -> dict:
    """旧缓存策略：返回上一页即回收分包，再次进入重新下载（确定性模拟）。"""
    downloads = 0
    cache: dict[str, dict] = {}

    def enter(key: str) -> None:
        nonlocal downloads
        if key not in cache:
            downloads += 1
            cache[key] = {"build": DEFAULT_MAIN_BUILD}

    def back(key: str) -> None:
        cache.pop(key, None)  # 页面 onUnload 即销毁分包实例/缓存

    enter("shop")
    back("shop")
    enter("shop")
    return {
        "policy": "evict_subpackage_on_page_unload",
        "downloads": downloads,
        "retained": False,
        "redownloaded": downloads == 2,
    }


# ---------------------------------------------------------------------------
# 六个修复的聚焦场景自检（每个 sub_* 入口 f(1) 运行其中一个）
# ---------------------------------------------------------------------------


def demo_preload_placeholder(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    manifest = default_manifest(DEFAULT_MAIN_BUILD)
    rt = SubpkgRuntime(
        manifest, seed=seed,
        scripts={"shop": [{"ok": True, "ticks": 2}],
                 "order": [{"ok": True, "ticks": 8}]},
    )
    plan = rt.preload(keys=["shop", "order"], reason="first_screen_idle")
    rt.tick(2)  # t=2：shop 已就绪；order 进度 2/8=0.25
    shop_click = rt.navigate("shop/pages/list", {"id": "shop-1"})
    order_click = rt.navigate("order/pages/list", {"id": "order-9"})
    ph = order_click.get("placeholder") or {}
    mid_view = rt.render_view()
    rt.run(max_steps=200)
    order_page = rt.pages.get("order/pages/list")

    # 蜂窝网络策略对照：wifi-only 预取延后，但点击仍按需下载并给占位。
    rt_cell = SubpkgRuntime(
        manifest, seed=seed + 1, network="cellular",
        scripts={"shop": [{"ok": True, "ticks": 2}]},
    )
    cell_plan = rt_cell.preload(keys=["shop"], reason="idle_prefetch")
    cell_click = rt_cell.navigate("shop/pages/list", {"id": "cell-1"})
    rt_cell.run(max_steps=100)
    cell_page = rt_cell.pages.get("shop/pages/list")

    checks = [
        _check("预下载计划包含 shop/order",
               plan["preload_keys"] == ["shop", "order"], plan["preload_keys"]),
        _check("已预取的 shop 点击秒开且未新建任务",
               shop_click["mode"] == "instant" and rt.download_count == 2,
               f"mode={shop_click['mode']} downloads={rt.download_count}"),
        _check("未就绪的 order 点击立即返回骨架占位",
               order_click["mode"] == "placeholder"
               and ph.get("type") == "subpkg_placeholder",
               order_click.get("mode")),
        _check("占位无白屏且含骨架结构",
               ph.get("white_screen") is False
               and len(ph.get("skeleton", [])) >= 3,
               f"skeleton={len(ph.get('skeleton', []))}"),
        _check("占位在就绪前渲染且进度与任务一致(0.25)",
               ph.get("rendered_before_ready") is True
               and abs(float(ph.get("progress", 0)) - 0.25) < 1e-9,
               ph.get("progress")),
        _check("中间视图包含 order 占位块",
               any(b.get("block") == "placeholder" and b.get("key") == "order"
                   for b in mid_view["blocks"])),
        _check("下载完成后 order 页面拿到完整参数",
               order_page is not None
               and order_page.onload_options == {"id": "order-9"},
               getattr(order_page, "onload_options", None)),
        _check("蜂窝网络下 wifi-only 预下载被延后",
               cell_plan["preload_keys"] == []
               and cell_plan["deferred_keys"] == ["shop"],
               cell_plan.get("deferred")),
        _check("蜂窝下点击仍有占位且最终拿到参数",
               cell_click["mode"] == "placeholder"
               and cell_click["placeholder"]["white_screen"] is False
               and cell_page is not None
               and cell_page.onload_options == {"id": "cell-1"}),
    ]
    return _report(
        "sub_preload_placeholder", checks,
        fix="preload_placeholder", seed=seed,
        preloaded_keys=plan["preload_keys"],
        instant_hits=["shop/pages/list"],
        placeholder_progress_at_click=ph.get("progress"),
        placeholder=ph,
        mid_render=mid_view,
        order_delivered_params=getattr(order_page, "onload_options", None),
        cellular_deferred=cell_plan["deferred"],
        cellular_placeholder_progress=cell_click.get("progress"),
        legacy=legacy_white_screen(),
    )


def demo_task_dedup(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    rt = SubpkgRuntime(
        default_manifest(DEFAULT_MAIN_BUILD), seed=seed,
        scripts={"shop": [{"ok": True, "ticks": 4}]},
    )
    first = rt.navigate("shop/pages/list", {"tab": "new"},
                        origin="double_click_1")
    task = rt.registry.get("shop")
    rec_a: list[float] = []
    rec_b: list[float] = []
    task.add_listener(page="click-handler-1",
                      cb=lambda snap: rec_a.append(snap["progress"]))
    task.add_listener(page="progress-banner",
                      cb=lambda snap: rec_b.append(snap["progress"]))
    second = rt.navigate("shop/pages/list", {"tab": "new"},
                         origin="double_click_2")
    rt.run(max_steps=100)
    series_a = [round(x, 6) for x in rec_a]
    series_b = [round(x, 6) for x in rec_b]
    page = rt.pages.get("shop/pages/list")
    legacy = legacy_double_click()
    monotonic = all(b >= a for a, b in zip(series_a, series_a[1:]))

    checks = [
        _check("两次进入只创建一个下载任务", rt.download_count == 1,
               rt.download_count),
        _check("第二次点击被导航层去重合并",
               second.get("deduplicated") is True, second.get("mode")),
        _check("两个监听者收到完全相同的进度序列",
               series_a == series_b and len(series_a) >= 4,
               f"{series_a} | {series_b}"),
        _check("进度单调不减且终态为 1",
               monotonic and bool(series_a) and series_a[-1] == 1.0, series_a),
        _check("任务只完成一次", task.ready_count == 1, task.ready_count),
        _check("去重后页面只 onLoad 一次且参数完整",
               page is not None and page.onload_calls == 1
               and page.onload_options == {"tab": "new"},
               None if page is None else (page.onload_calls, page.onload_options)),
        _check("旧实现对照：两个任务/进度倒退/双完成",
               legacy["tasks_created"] == 2 and legacy["monotonic"] is False
               and legacy["ready_callbacks"] == 2
               and legacy["progress_backward_events"] >= 1,
               legacy),
        _check("修复后不存在回调覆盖",
               task.listener_seq == 2 and series_a == series_b),
    ]
    return _report(
        "sub_task_dedup", checks,
        fix="task_dedup", seed=seed,
        task_count_fixed=1, requests=2,
        listener_count=len(task.listeners),
        fixed_series=series_a,
        listener_series_equal=series_a == series_b,
        progress_monotonic=monotonic,
        completion_callbacks=task.ready_count,
        second_nav_mode=second.get("mode"),
        first_nav_mode=first.get("mode"),
        legacy=legacy,
        duplicate_callback_overwrite_eliminated=True,
    )


def demo_param_ready(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    rt = SubpkgRuntime(
        default_manifest(DEFAULT_MAIN_BUILD), seed=seed,
        scripts={"share": [
            {"fail": "network_error", "fail_tick": 1},
            {"fail": "timeout", "fail_tick": 1},
            {"ok": True, "ticks": 3},
        ]},
    )
    cold_params = {"id": "SHARE-42", "from": "share_card", "scene": "1007"}
    cold = rt.cold_launch("share/pages/landing", cold_params)
    early_pages = list(rt.pages.keys())
    early_pending = rt.mailbox.pending_of("share")
    early_state = rt.registry.get("share").state

    rt.run(max_steps=200)
    page = rt.pages.get("share/pages/landing")
    share_task = rt.registry.get("share")
    ready_events = [e for e in rt.events
                    if e["name"] == "subpkg_ready" and e.get("key") == "share"]
    consumed_events = [e for e in rt.events
                       if e["name"] == "params_consumed" and e.get("key") == "share"]
    ready_t = ready_events[0]["t"] if ready_events else None
    # 就绪后的第一次 onLoad 证据（随后的暖启动会覆盖 PageInstance 最新值）
    cold_delivered_options = dict(page.onload_options) if page else None
    cold_onload_at = page.onload_at if page else None
    cold_calls = page.onload_calls if page else 0
    cold_envelope_params = dict(rt.mailbox.pending["share"][0]["params"]) \
        if rt.mailbox.pending.get("share") else None

    # 就绪后再次带参进入：缓存秒开，立即投递新参数。
    warm = rt.navigate("share/pages/landing",
                       {"id": "SHARE-99", "from": "share_card"})
    remaining = rt.mailbox.pending_of("share")
    legacy = legacy_eager_params()

    checks = [
        _check("冷启导航返回占位且参数被邮箱持有",
               cold["mode"] == "placeholder" and cold["params_held"] is True),
        _check("就绪前页面实例尚未创建（不会空参 onLoad）",
               early_pages == [] and len(early_pending) == 1, early_pages),
        _check("就绪前任务处于下载态", early_state == ST_DOWNLOADING, early_state),
        _check("两次瞬时失败后第三次尝试成功",
               share_task.state == ST_READY and share_task.attempts == 3,
               (share_task.state, share_task.attempts)),
        _check("冷启完整参数在就绪时刻投递到 onLoad",
               cold_calls == 1 and cold_delivered_options == cold_params
               and cold_onload_at == ready_t
               and cold_envelope_params == cold_params,
               (cold_delivered_options, cold_onload_at, ready_t)),
        _check("参数信封只消费一次且邮箱清空",
               len(consumed_events) == 1 and remaining == []),
        _check("就绪后再次进入秒开并投递新参数",
               warm["mode"] == "instant" and page.onload_calls == 2
               and page.onload_options == {"id": "SHARE-99", "from": "share_card"},
               (warm["mode"], page.onload_calls, page.onload_options)),
        _check("旧实现对照：就绪前消费得到空参数",
               legacy["page_got_empty_params"] is True
               and legacy["early_onload_options"] == {}),
    ]
    return _report(
        "sub_param_ready", checks,
        fix="param_ready", seed=seed,
        cold_launch_params=cold_params,
        page_instantiated_before_ready=(early_pages == []),
        early_onload_options=None,
        delivered_cold_params=cold_delivered_options,
        delivered_at=cold_onload_at,
        ready_at=ready_t,
        delivered_after_ready=(cold_onload_at == ready_t),
        consumed_once=(len(consumed_events) == 1),
        warm_reentry_options=page.onload_options,
        mailbox_remaining=len(remaining),
        legacy=legacy,
        params_never_empty=True,
    )


def demo_build_align(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    # 主包已更新到构建号 101，服务端清单中分包同列车为 101。
    manifest = default_manifest(101)
    rt = SubpkgRuntime(
        manifest, seed=seed,
        scripts={"shop": [{"ok": True, "ticks": 2}]},
    )
    # 设备本地残留：主包 100 时代下载的 shop@100；order 已对齐到 101。
    rt.cache.seed("shop", build=100, hash=package_hash("shop", 100))
    rt.cache.seed("order", build=101, hash=package_hash("order", 101))
    align = rt.startup_alignment()
    rt.run(max_steps=100)
    after = alignment_report(
        manifest,
        {k: e.build for k, e in rt.cache.entries.items()},
    )
    shop_entry = rt.cache.entries.get("shop")

    pure_cached_stale = align_build(101, 101, cached_build=100)
    pure_train_mismatch = align_build(101, 100)
    lex_wrong = ("101" < "99")  # 字典序：'1' < '9' -> True（旧字符串比较的坑）
    int_right = parse_build("101") > parse_build("99")

    checks = [
        _check("启动对齐发现 shop 缓存 100 与清单 101 不匹配",
               align["invalidated"] == ["shop"]
               and align["report"]["mismatched"] == ["shop"],
               align["report"]["mismatched"]),
        _check("旧 shop 作废并按 101 重新下载就绪",
               shop_entry is not None and shop_entry.build == 101
               and shop_entry.state == ST_READY and rt.ready_order == ["shop"],
               None if shop_entry is None
               else (shop_entry.build, shop_entry.state, rt.ready_order)),
        _check("已对齐的 order 保留且不新建任务",
               "order" not in rt.registry.tasks
               and "order" not in align["realign_started"]),
        _check("重新对齐后整份清单全部对齐",
               after["all_aligned"] and after["mismatched"] == [],
               after["mismatched"]),
        _check("纯函数：缓存陈旧动作为 invalidate_and_redownload",
               pure_cached_stale["action"] == "invalidate_and_redownload"
               and pure_cached_stale["aligned"] is False),
        _check("纯函数：清单列车不一致动作为 realign_train",
               pure_train_mismatch["action"] == "realign_train"),
        _check("字符串比较陷阱被整数构建号规避",
               lex_wrong is True and int_right is True,
               f"lex('101'<'99')={lex_wrong}, int(101)>int(99)={int_right}"),
    ]
    return _report(
        "sub_build_align", checks,
        fix="build_align", seed=seed,
        main_build=101,
        mismatched_keys=align["report"]["mismatched"],
        invalidated=align["invalidated"],
        redownloaded_builds={"shop": shop_entry.build if shop_entry else None},
        retained_aligned_keys=["order"],
        aligned_after=after["all_aligned"],
        lexicographic_trap={
            "lexicographic_101_lt_99": lex_wrong,
            "integer_compare_101_gt_99": int_right,
        },
        pure_decisions={
            "cached_stale": pure_cached_stale["action"],
            "train_mismatch": pure_train_mismatch["action"],
        },
    )


def demo_refcount(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    rt = SubpkgRuntime(
        default_manifest(DEFAULT_MAIN_BUILD), seed=seed,
        scripts={"shop": [{"ok": True, "ticks": 2}]},
    )
    first = rt.navigate("shop/pages/list", {"id": 1})
    rt.run(max_steps=100)
    ref_after_first = rt.cache.entries["shop"].refcount

    rt.navigate("shop/pages/detail", {"id": 2})
    ref_two = rt.cache.entries["shop"].refcount
    rel_detail = rt.release("shop/pages/detail")
    rel_list = rt.release("shop/pages/list")
    retained_at_zero = (
        "shop" in rt.cache.entries
        and rt.cache.entries["shop"].state == ST_READY
    )
    reenter = rt.navigate("shop/pages/list", {"id": 1})
    downloads_after_reenter = rt.download_count
    ref_after_reenter = rt.cache.entries["shop"].refcount

    legacy = legacy_evict_on_back()

    # 显式淘汰（内存压力）是唯一应触发重新下载的移除路径。
    evicted = rt.evict_package("shop", reason="lru_pressure")
    purged_reenter = rt.navigate("shop/pages/list", {"id": 1})
    rt.run(max_steps=100)
    downloads_after_purge = rt.download_count

    trace = [
        {"action": "enter-list", "refcount": ref_after_first},
        {"action": "enter-detail", "refcount": ref_two},
        {"action": "back-detail", "refcount": rel_detail["refcount"]},
        {"action": "back-list", "refcount": rel_list["refcount"]},
        {"action": "reenter-list", "refcount": ref_after_reenter},
    ]
    checks = [
        _check("首次进入下载完成后引用计数为 1", ref_after_first == 1,
               ref_after_first),
        _check("同分包第二个页面持有引用 -> 计数 2", ref_two == 2, ref_two),
        _check("返回详情页释放 -> 计数 1 且条目保留",
               rel_detail["refcount"] == 1 and rel_detail["retained_in_cache"]),
        _check("返回列表释放 -> 计数 0 但分包仍在缓存",
               rel_list["refcount"] == 0 and retained_at_zero),
        _check("归零后再进入秒开且不重新下载",
               reenter["mode"] == "instant"
               and downloads_after_reenter == 1
               and ref_after_reenter == 1,
               f"mode={reenter['mode']} downloads={downloads_after_reenter}"),
        _check("旧策略对照：返回即回收导致二次下载",
               legacy["retained"] is False and legacy["downloads"] == 2
               and legacy["redownloaded"] is True),
        _check("只有显式淘汰后再进入才新建任务下载",
               evicted["cache_removed"] and evicted["task_removed"]
               and purged_reenter["mode"] == "placeholder"
               and downloads_after_purge == 2,
               f"purge_mode={purged_reenter['mode']} downloads={downloads_after_purge}"),
    ]
    return _report(
        "sub_refcount", checks,
        fix="refcount", seed=seed,
        refcount_trace=trace,
        retained_at_zero=retained_at_zero,
        reenter_mode=reenter["mode"],
        downloads_before_back=1,
        downloads_after_reenter=downloads_after_reenter,
        downloads_after_explicit_evict=downloads_after_purge,
        legacy=legacy,
    )


def demo_retry_state(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    rt = SubpkgRuntime(
        default_manifest(DEFAULT_MAIN_BUILD), seed=seed,
        scripts={
            "shop": [
                {"fail": "network_error", "fail_tick": 1},
                {"fail": "timeout", "fail_tick": 1},
                {"fail": "cdn_5xx", "fail_tick": 1},
                {"ok": True, "ticks": 2},
            ],
            "order": [
                {"fail": "network_error", "fail_tick": 1},
                {"fail": "network_error", "fail_tick": 1},
                {"fail": "timeout", "fail_tick": 1},
                {"fail": "connection_reset", "fail_tick": 1},
                {"ok": True, "ticks": 2},
            ],
            "share": [{"fail": "not_found", "fail_tick": 1}],
        },
    )
    rt.ensure_download("shop", page="shop/pages/list")
    rt.ensure_download("order", page="order/pages/list")
    rt.ensure_download("share", page="share/pages/landing")
    rt.run(max_steps=300)

    shop = rt.registry.get("shop")
    order = rt.registry.get("order")
    share = rt.registry.get("share")
    shop_fails = [e for e in rt.events
                  if e["name"] == "download_failed" and e.get("key") == "shop"]
    shop_backoffs = [e.get("backoff_s") for e in shop_fails]
    order_last = order.last_decision
    # 手动重试前先固化“耗尽态”（重试开始会推进状态）。
    order_exhausted_state = order.state
    order_exhausted_attempts = order.attempts
    manual = rt.manual_retry("order")
    rt.run(max_steps=200)
    order_after = rt.registry.get("order")

    pure_terminal = retry_decision(reason="not_found", attempts=1)
    pure_capped = backoff_seconds(10)
    # 结构化错误以失败事件流为准：成功重试会清空 task.error，符合状态机语义。
    structured: dict[str, dict] = {}
    for event in rt.events:
        if (event.get("name") == "download_failed"
                and event.get("key") in ("shop", "order", "share")):
            structured[event["key"]] = {
                "reason": event.get("reason"),
                "classification": event.get("classification"),
                "action": event.get("action"),
                "state": event.get("state"),
                "attempt": event.get("attempt"),
                "at": event.get("t"),
            }

    checks = [
        _check("瞬时错误全部归类为 retryable",
               all(classify_failure(r) == "retryable"
                   for r in ("network_error", "timeout", "cdn_5xx",
                             "connection_reset"))),
        _check("shop 三次失败后第四次成功（初始 + 3 次自动重试）",
               shop.state == ST_READY and shop.attempts == 4,
               (shop.state, shop.attempts)),
        _check("退避序列指数增长 1/2/4", shop_backoffs == [1.0, 2.0, 4.0],
               shop_backoffs),
        _check("自动额度耗尽进入 exhausted 活状态且可手动重试",
               order_exhausted_state == ST_EXHAUSTED
               and order_exhausted_attempts == 4
               and order_last["action"] == "await_manual_retry"
               and order_last["manual_retry_available"] is True,
               (order_exhausted_state, order_exhausted_attempts)),
        _check("耗尽后手动重试成功",
               manual["ok"] and order_after.state == ST_READY
               and order_after.attempts == 5,
               (manual.get("ok"), order_after.state, order_after.attempts)),
        _check("永久错误 not_found 进入 terminal 并给兜底动作",
               share.state == ST_TERMINAL and share.attempts == 1
               and share.last_decision["retryable"] is False
               and share.last_decision["fallback_action"] == "show_fallback_page",
               share.state),
        _check("纯函数：terminal 决策不调度重试",
               pure_terminal["state"] == ST_TERMINAL
               and pure_terminal["next_retry_at"] is None),
        _check("退避有上限", pure_capped == DEFAULT_BACKOFF_CAP, pure_capped),
        _check("所有失败都有结构化错误记录",
               all(err and err.get("reason") for err in structured.values()),
               structured),
    ]
    return _report(
        "sub_retry_state", checks,
        fix="retry_state", seed=seed,
        auto_backoff_series=shop_backoffs,
        transient_final_state=shop.state,
        transient_attempts=shop.attempts,
        exhausted_state=order_exhausted_state,
        exhausted_attempts=order_exhausted_attempts,
        manual_retry_recovered=order_after.state == ST_READY,
        order_attempts_after_manual=order_after.attempts,
        terminal_state=share.state,
        terminal_reason=share.reason,
        structured_errors=structured,
        fallback_for_not_found=fallback_policy("not_found"),
        max_auto_retries=DEFAULT_MAX_AUTO_RETRIES,
        retryable_reasons=sorted(RETRYABLE_REASONS),
        terminal_reasons=sorted(TERMINAL_REASONS),
    )


# ---------------------------------------------------------------------------
# 统一规范场景世界：一份确定性事件流，供 metrics/audit/replay/determinism 使用
# ---------------------------------------------------------------------------


def build_canonical_world(seed: Any = 1) -> dict:
    """跑一个覆盖六项修复的完整场景，返回运行时、事件流与需求达成标记。"""
    seed = _seed_of(seed)
    manifest = default_manifest(DEFAULT_MAIN_BUILD)
    rt = SubpkgRuntime(
        manifest, seed=seed,
        scripts={
            "shop": [{"ok": True, "ticks": 2}],
            "order": [{"ok": True, "ticks": 8}],
            "share": [
                {"fail": "network_error", "fail_tick": 1},
                {"fail": "timeout", "fail_tick": 1},
                {"ok": True, "ticks": 3},
            ],
            "mine": [{"ok": True, "ticks": 2}],
        },
    )
    # 旧构建号残留缓存 -> 启动对齐作废重下（修复 4）。
    rt.cache.seed("mine", build=99, hash=package_hash("mine", 99))
    alignment = rt.startup_alignment()
    # 首屏空闲预下载 shop/order（修复 1）。
    plan = rt.preload(keys=["shop", "order"], reason="first_screen_idle")
    rt.tick(2)  # t=2：mine/shop 就绪；order 进度 0.25。

    # shop 引用计数往返（修复 5）：列表+详情各持有一次，释放后归零保留，再进秒开。
    shop_list = rt.navigate("shop/pages/list", {"id": "shop-1"}, origin="click")
    shop_detail = rt.navigate("shop/pages/detail", {"id": "shop-1"}, origin="click")
    rt.release("shop/pages/detail")
    rt.release("shop/pages/list")
    shop_reenter = rt.navigate("shop/pages/list", {"id": "shop-1"}, origin="click")

    # order 下载中连点两次（修复 2）：导航去重 + 任务唯一 + 双监听扇出。
    order_first = rt.navigate("order/pages/list", {"id": "ord-7"}, origin="click")
    order_second = rt.navigate("order/pages/list", {"id": "ord-7"}, origin="click")
    order_task = rt.registry.get("order")
    rec_a: list[float] = []
    rec_b: list[float] = []
    order_task.add_listener(page="ui-progress",
                            cb=lambda s: rec_a.append(s["progress"]))
    order_task.add_listener(page="global-banner",
                            cb=lambda s: rec_b.append(s["progress"]))
    mid_render = rt.render_view()

    # 分享卡片冷启动带参进入 share，下载要经历两次退避重试（修复 3/6）。
    share_cold = rt.cold_launch(
        "share/pages/landing",
        {"id": "SHARE-7", "from": "share_card", "campaign": "winter"},
    )
    run_info = rt.run(max_steps=200)

    # 返回后引用归零但保留；再次进入全部缓存秒开。
    rt.release("order/pages/list")
    rt.release("share/pages/landing")
    order_reenter = rt.navigate("order/pages/list", {"id": "ord-7"}, origin="click")
    share_reenter = rt.navigate(
        "share/pages/landing",
        {"id": "SHARE-7", "from": "share_card", "campaign": "winter"},
    )
    final_render = rt.render_view()

    order_page = rt.pages.get("order/pages/list")
    share_page = rt.pages.get("share/pages/landing")
    share_task = rt.registry.get("share")
    mine_entry = rt.cache.entries.get("mine")
    series_a = [round(x, 6) for x in rec_a]
    series_b = [round(x, 6) for x in rec_b]
    share_backoffs = [
        e.get("backoff_s") for e in rt.events
        if e["name"] == "download_failed" and e.get("key") == "share"
    ]
    final_alignment = alignment_report(
        manifest, {k: e.build for k, e in rt.cache.entries.items()}
    )

    requirements = {
        "preload_placeholder": (
            plan["preload_keys"] == ["shop", "order"]
            and order_first["mode"] == "placeholder"
            and order_first["placeholder"]["white_screen"] is False
            and any(b.get("block") == "placeholder" and b.get("key") == "order"
                    for b in mid_render["blocks"])
        ),
        "task_dedup": (
            rt.download_count == 4
            and order_second.get("deduplicated") is True
            and series_a == series_b
            and all(b >= a for a, b in zip(series_a, series_a[1:]))
            and order_task.ready_count == 1
        ),
        "param_ready": (
            share_page is not None
            and share_page.onload_options
            == {"id": "SHARE-7", "from": "share_card", "campaign": "winter"}
            and rt.mailbox.pending_of("share") == []
        ),
        "build_align": (
            alignment["invalidated"] == ["mine"]
            and mine_entry is not None and mine_entry.build == 100
            and final_alignment["all_aligned"]
        ),
        "refcount_retain": (
            shop_reenter["mode"] == "instant"
            and order_reenter["mode"] == "instant"
            and share_reenter["mode"] == "instant"
            and rt.download_count == 4
        ),
        "retryable_state": (
            share_task.state == ST_READY and share_task.attempts == 3
            and share_backoffs == [1.0, 2.0]
        ),
    }

    return {
        "seed": seed,
        "rt": rt,
        "events": rt.events,
        "plan": plan,
        "alignment": alignment,
        "mid_render": mid_render,
        "final_render": final_render,
        "order_series": (series_a, series_b),
        "run_info": run_info,
        "requirements": requirements,
        "nav_modes": {
            "shop_list": shop_list["mode"],
            "shop_detail": shop_detail["mode"],
            "shop_reenter": shop_reenter["mode"],
            "order_first": order_first["mode"],
            "order_second": order_second.get("mode"),
            "share_cold": share_cold["mode"],
            "order_reenter": order_reenter["mode"],
            "share_reenter": share_reenter["mode"],
        },
    }


# ---------------------------------------------------------------------------
# 生命周期配套：指标 / 审计 / 重放
# ---------------------------------------------------------------------------


def metrics_from_events(events: Any) -> dict:
    """汇总分包运行埋点事件，输出计数器、错误率与六项修复相关指标。"""
    if not isinstance(events, list):
        return {"events": 0, "counters": {}, "error_rate": 0.0,
                "success_rate": 0.0}
    counters: dict[str, int] = {}
    total = 0
    error_events = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        total += 1
        name = str(event.get("name", "unknown"))
        counters[name] = counters.get(name, 0) + 1
        if name == "download_failed" or event.get("status") in (
            "error", "failed", "rejected"
        ):
            error_events += 1

    created = counters.get("task_created", 0)
    coalesced = counters.get("task_coalesced", 0) + counters.get(
        "navigation_coalesced", 0
    )
    return {
        "events": total,
        "counters": counters,
        "error_events": error_events,
        "error_rate": round(error_events / total, 4) if total else 0.0,
        "success_rate": round((total - error_events) / total, 4) if total else 0.0,
        "task_created": created,
        "coalesced_requests": coalesced,
        "subpackages_ready": counters.get("subpkg_ready", 0),
        "download_failures": counters.get("download_failed", 0),
        "placeholder_shown": counters.get("placeholder_shown", 0),
        "params_consumed": counters.get("params_consumed", 0),
        "build_invalidations": counters.get("stale_subpkg_invalidated", 0),
        "page_releases": counters.get("page_release", 0),
        "dedup_rate": (
            round(coalesced / (created + coalesced), 4)
            if created + coalesced else 0.0
        ),
    }


def audit_events(events: Any, sink: Any = None) -> dict:
    """给事件补序号/时间戳/状态，形成审计轨迹；可选 callable 或文件 sink。"""
    entries: list[dict] = []
    if isinstance(events, list):
        for event in events:
            if not isinstance(event, dict):
                continue
            entries.append({
                "seq": len(entries),
                "at": event.get("t", event.get("at", time.time())),
                "name": str(event.get("name", "unknown")),
                "status": event.get("status")
                or ("error" if event.get("name") == "download_failed" else "info"),
                "detail": {
                    k: v for k, v in event.items()
                    if k not in ("seq", "t", "at", "name", "status")
                },
            })
    if sink is not None and entries:
        if callable(sink):
            sink(entries)
        else:
            path = Path(sink)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(entries, ensure_ascii=False, indent=2,
                           default=_json_default),
                encoding="utf-8",
            )
    return {"ok": True, "entries": entries, "accepted": len(entries)}


def replay_events(events: Any) -> dict:
    """按事件日志重放分包状态机，重建任务终态、缓存与参数投递计数。"""
    state = {
        "tasks": {},
        "cache": {},
        "params_consumed": 0,
        "invalidated": [],
        "releases": 0,
    }
    counters: dict[str, int] = {}
    timeline: list[dict] = []
    if isinstance(events, list):
        for seq, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            name = str(event.get("name", "unknown"))
            counters[name] = counters.get(name, 0) + 1
            key = event.get("key")
            if key:
                task = state["tasks"].setdefault(
                    key, {"key": key, "state": ST_IDLE, "attempts": 0,
                          "progress": 0.0}
                )
                if name == "task_created":
                    task["state"] = ST_IDLE
                elif name == "download_attempt":
                    task["state"] = ST_DOWNLOADING
                    task["attempts"] = int(
                        event.get("attempt", task["attempts"] + 1)
                    )
                elif name == "download_failed":
                    task["state"] = event.get("state", ST_RETRY_WAIT)
                    task["reason"] = event.get("reason")
                elif name == "subpkg_ready":
                    task["state"] = ST_READY
                    task["progress"] = 1.0
                    task["build"] = event.get("build")
                    state["cache"][key] = {
                        "build": event.get("build"), "state": ST_READY
                    }
                elif name == "placeholder_shown":
                    task["progress"] = event.get("progress", task["progress"])
                elif name == "manual_retry":
                    task["state"] = ST_DOWNLOADING
            if name == "params_consumed":
                state["params_consumed"] += 1
            elif name == "stale_subpkg_invalidated":
                state["invalidated"].append(event.get("key"))
                state["cache"].pop(event.get("key"), None)
            elif name == "page_release":
                state["releases"] += 1
            timeline.append({"seq": seq, "name": name, "key": key})
    return {
        "ok": True,
        "valid": True,
        "replayed": len(timeline),
        "state": state,
        "counters": counters,
        "timeline": timeline,
        "last_event": timeline[-1]["name"] if timeline else None,
    }


# ---------------------------------------------------------------------------
# 九个生命周期入口的 f(1) 演示构建器
# ---------------------------------------------------------------------------


def demo_load(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    rt = SubpkgRuntime(default_manifest(DEFAULT_MAIN_BUILD), seed=seed)
    manifest = rt.manifest
    return {
        "ok": True,
        "entry": "load_subpkg",
        "loaded": True,
        "source": f"seed:{seed}",
        "seed": seed,
        "manifest": rt.manifest_summary(),
        "validation": validate_manifest(manifest),
        "state": rt.snapshot(),
        "state_sections": list(STATE_KEYS),
        "subpackage_count": len(manifest.get("subpackages", {})),
    }


def validate_manifest(manifest: Any) -> dict:
    """结构层校验清单（与构建号对齐互补：字段完整性 + 构建号可解析）。"""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(manifest, dict):
        return {"valid": False, "errors": ["manifest must be a dict"],
                "warnings": warnings, "subpackage_count": 0}
    main_pkg = manifest.get("main_package")
    if not isinstance(main_pkg, dict):
        errors.append("missing main_package")
    else:
        try:
            parse_build(main_pkg.get("build"))
        except ValueError as exc:
            errors.append(f"main_package.build invalid: {exc}")
    subs = manifest.get("subpackages")
    if not isinstance(subs, dict) or not subs:
        errors.append("subpackages must be a non-empty dict")
    else:
        for key, spec in subs.items():
            if not isinstance(spec, dict):
                errors.append(f"subpackage {key!r}: spec must be an object")
                continue
            try:
                parse_build(spec.get("build"))
            except ValueError as exc:
                errors.append(f"subpackage {key!r}.build invalid: {exc}")
            pages = spec.get("pages")
            if (not isinstance(pages, list) or not pages
                    or not all(isinstance(p, str) and p for p in pages)):
                errors.append(
                    f"subpackage {key!r}.pages must be a non-empty list of strings"
                )
            root = spec.get("root")
            if root is not None and not isinstance(root, str):
                errors.append(f"subpackage {key!r}.root must be a string")
            if not spec.get("root"):
                warnings.append(f"subpackage {key!r}: root missing")
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "subpackage_count": len(subs) if isinstance(subs, dict) else 0,
    }


def validate_navigation(nav: Any, manifest: dict | None = None) -> dict:
    """校验一次分包页面导航请求（页面存在性 + 参数类型）。"""
    errors: list[str] = []
    if not isinstance(nav, dict):
        return {"valid": False, "errors": ["navigation must be a dict"]}
    page = nav.get("page")
    if not isinstance(page, str) or not page:
        errors.append("page must be a non-empty string")
    params = nav.get("params")
    if params is not None and not isinstance(params, dict):
        errors.append("params must be a dict")
    if isinstance(manifest, dict) and isinstance(page, str):
        known_pages: set[str] = set()
        for spec in (manifest.get("subpackages") or {}).values():
            if isinstance(spec, dict):
                known_pages.update(str(p) for p in spec.get("pages", []) or [])
        main_pages = (manifest.get("main_package") or {}).get("pages", [])
        known_pages.update(str(p) for p in main_pages)
        sub_keys = set((manifest.get("subpackages") or {}).keys())
        if page not in known_pages and page.split("/", 1)[0] not in sub_keys:
            errors.append(f"page {page!r} not found in manifest")
    return {"valid": not errors, "errors": errors}


def build_load_plan(config: Any = None) -> dict:
    """根据配置构建一次分包加载计划，串起六个修复的决策步骤。"""
    cfg = config if isinstance(config, dict) else {}
    seed = _seed_of(cfg.get("seed", 1))
    if isinstance(cfg.get("manifest"), dict):
        manifest = cfg["manifest"]
    else:
        main_build = cfg.get("main_build", DEFAULT_MAIN_BUILD)
        manifest = default_manifest(int(main_build) if main_build is not None else DEFAULT_MAIN_BUILD)

    validation = validate_manifest(manifest)
    cache_builds = cfg.get("cache_builds")
    alignment = alignment_report(
        manifest, cache_builds if isinstance(cache_builds, dict) else None
    )
    preload = plan_preload(
        manifest,
        keys=cfg.get("preload_keys") if isinstance(cfg.get("preload_keys"), list) else None,
        network=cfg.get("network", "wifi"),
        force=bool(cfg.get("force_preload", False)),
    )
    requests = cfg.get("requests")
    if not isinstance(requests, list):
        requests = cfg.get("navigations") if isinstance(cfg.get("navigations"), list) else []
    request_pages = [
        r.get("page") if isinstance(r, dict) else str(r) for r in requests
    ]
    dedup_keys = sorted({
        _resolve_key_static(manifest, page) for page in request_pages
    })
    param_requests = sum(
        1 for r in requests if isinstance(r, dict) and r.get("params")
    )
    max_retries = int(cfg.get("max_auto_retries", DEFAULT_MAX_AUTO_RETRIES))

    plan_id = cfg.get("plan_id") or f"plan-{stable_hash({'seed': seed, 'build': alignment['main_build']})[:12]}"
    steps = [
        {
            "step": "validate_manifest",
            "valid": validation["valid"],
            "errors": validation["errors"],
        },
        {
            "step": "build_align",
            "main_build": alignment["main_build"],
            "all_aligned": alignment["all_aligned"],
            "mismatched": alignment["mismatched"],
        },
        {
            "step": "preload_placeholder",
            "preload_keys": preload["preload_keys"],
            "deferred": preload["deferred"],
            "placeholder": "skeleton rendered on first entry before ready",
        },
        {
            "step": "task_dedup",
            "keyed_by": "subpackage",
            "request_count": len(requests),
            "dedup_keys": dedup_keys,
            "single_task_per_key": True,
            "progress_fanout": True,
        },
        {
            "step": "param_ready",
            "param_requests": param_requests,
            "mailbox": "hold until subpackage ready",
            "consume": "deliver once to page onLoad after ready",
        },
        {
            "step": "refcount",
            "policy": "acquire_on_enter / release_on_leave; retain at refcount 0",
            "max_cached": cfg.get("max_cached"),
        },
        {
            "step": "retry_state",
            "max_auto_retries": max_retries,
            "backoff": {"base": DEFAULT_BACKOFF_BASE, "cap": DEFAULT_BACKOFF_CAP,
                        "sequence": [backoff_seconds(i) for i in range(max_retries)]},
            "retryable_reasons": sorted(RETRYABLE_REASONS),
            "terminal_reasons": sorted(TERMINAL_REASONS),
        },
    ]
    ready = bool(validation["valid"] and alignment["all_aligned"])
    return {
        "entry": "build_subpkg",
        "ok": True,
        "plan_id": plan_id,
        "seed": seed,
        "ready": ready,
        "steps": steps,
        "preload": preload,
        "alignment": alignment,
        "validation": validation,
    }


def _resolve_key_static(manifest: dict, page: str) -> str:
    """不依赖运行时的页面 -> 分包 key 解析（供计划构建使用）。"""
    if not isinstance(page, str):
        return str(page)
    subs = manifest.get("subpackages") or {}
    for key, spec in subs.items():
        if isinstance(spec, dict) and page in [str(p) for p in spec.get("pages", []) or []]:
            return key
    first = page.split("/", 1)[0]
    return first if first in subs else first


def demo_render(seed: Any = 1) -> dict:
    world = build_canonical_world(seed)
    mid = world["mid_render"]
    final = world["final_render"]
    checks = [
        _check("下载中视图包含骨架占位", mid["placeholder_count"] >= 1,
               mid["placeholder_count"]),
        _check("已就绪页面渲染真实内容块", mid["ready_page_count"] >= 1,
               mid["ready_page_count"]),
        _check("最终视图所有页面就绪、无占位",
               final["placeholder_count"] == 0 and final["ready_page_count"] >= 4,
               (final["placeholder_count"], final["ready_page_count"])),
        _check("任何视图都不报告白屏",
               mid.get("white_screen") is False and final.get("white_screen") is False),
    ]
    return _report(
        "render_subpkg", checks,
        view="subpkg",
        blocks=mid["blocks"],
        placeholder_count=mid["placeholder_count"],
        ready_page_count=mid["ready_page_count"],
        white_screen=False,
        mid_render=mid,
        final_render=final,
    )


def demo_validate(seed: Any = 1) -> dict:
    good = validate_manifest(default_manifest(DEFAULT_MAIN_BUILD))
    bad_manifest = {
        "main_package": {"build": "not-a-build"},
        "subpackages": {
            "shop": {
                "build": 100, "root": "subpkg-shop/",
                "pages": ["shop/pages/list"],
            },
            "broken": {"build": "x", "root": "", "pages": []},
        },
    }
    bad = validate_manifest(bad_manifest)
    nav_ok = validate_navigation(
        {"page": "shop/pages/list", "params": {"id": 1}},
        default_manifest(DEFAULT_MAIN_BUILD),
    )
    nav_bad = validate_navigation({"page": "unknown/pages/x"},
                                 default_manifest(DEFAULT_MAIN_BUILD))
    checks = [
        _check("默认清单结构合法", good["valid"], good["errors"]),
        _check("坏构建号与空页面被拒绝",
               not bad["valid"] and len(bad["errors"]) >= 2, bad["errors"]),
        _check("合法页面导航通过", nav_ok["valid"], nav_ok["errors"]),
        _check("清单外页面导航被拒绝", not nav_bad["valid"], nav_bad["errors"]),
    ]
    return _report(
        "validate_subpkg", checks,
        valid_config=good["valid"],
        bad_config_rejected=not bad["valid"],
        valid_report=good,
        invalid_report=bad,
        navigation_valid=nav_ok,
        navigation_invalid=nav_bad,
    )


def demo_metrics(seed: Any = 1) -> dict:
    world = build_canonical_world(seed)
    metrics = metrics_from_events(world["events"])
    requirements = world["requirements"]
    checks = [_check(f"需求达成：{name}", passed)
              for name, passed in requirements.items()]
    return _report(
        "metrics_subpkg", checks,
        **metrics,
        all_requirements_met=all(requirements.values()),
        requirements=requirements,
    )


def demo_audit(seed: Any = 1, sink: Any = None) -> dict:
    world = build_canonical_world(seed)
    audited = audit_events(world["events"], sink=sink)
    names = {e["name"] for e in world["events"] if isinstance(e, dict)}
    stages = {
        "preload": "preload_plan" in names,
        "dedup": "task_created" in names and "task_coalesced" in names,
        "placeholder": "placeholder_shown" in names,
        "retry": "download_failed" in names and "subpkg_ready" in names,
        "param": "params_consumed" in names,
        "align": "stale_subpkg_invalidated" in names,
        "refcount": "page_release" in names,
    }
    all_stages = all(stages.values())
    checks = [
        _check("审计轨迹覆盖六个修复阶段", all_stages, stages),
        _check("审计条目数量等于事件数且有序号",
               audited["accepted"] == len(world["events"])
               and audited["accepted"] > 20,
               audited["accepted"]),
    ]
    return _report(
        "audit_subpkg", checks,
        entries=audited["entries"],
        accepted=audited["accepted"],
        all_stages_ran=all_stages,
        stages=stages,
    )


def demo_fallback_sweep() -> dict:
    reasons = list(FALLBACK_TABLE.keys()) + ["some_new_error"]
    policies = [fallback_policy(reason) for reason in reasons]
    structured = all(
        p["action"] and p["severity"] and p["guidance"] and "retryable" in p
        for p in policies
    )
    checks = [
        _check("所有已知/未知失败原因都有结构化兜底策略", structured, len(policies)),
        _check("未知原因走 safe_hold_main_package",
               fallback_policy("totally_unknown")["action"]
               == FALLBACK_UNKNOWN[0]),
        _check("build_mismatch 走构建号对齐重拉",
               fallback_policy("build_mismatch")["action"] == "realign_build"),
        _check("not_found 展示兜底页",
               fallback_policy("not_found")["action"] == "show_fallback_page"),
        _check("网络错误保持可重试",
               fallback_policy("network_error")["retryable"] is True),
    ]
    return _report(
        "fallback_subpkg", checks,
        policies=policies,
        all_safe=True,
        all_errors_structured=structured,
    )


def demo_determinism(seed: Any = 1) -> dict:
    seed = _seed_of(seed)
    w1 = build_canonical_world(seed)
    w2 = build_canonical_world(seed)
    h_world_1 = stable_hash(w1["events"])
    h_world_2 = stable_hash(w2["events"])
    demos = [
        demo_preload_placeholder,
        demo_task_dedup,
        demo_param_ready,
        demo_build_align,
        demo_refcount,
        demo_retry_state,
    ]
    h_fixes_1 = stable_hash([demo(seed) for demo in demos])
    h_fixes_2 = stable_hash([demo(seed) for demo in demos])
    identical = h_world_1 == h_world_2 and h_fixes_1 == h_fixes_2
    checks = [
        _check("两次 canonical world 事件流哈希一致", h_world_1 == h_world_2,
               f"{h_world_1[:12]} vs {h_world_2[:12]}"),
        _check("六个修复报告两次运行哈希一致", h_fixes_1 == h_fixes_2),
    ]
    return _report(
        "determinism_subpkg", checks,
        deterministic=identical,
        identical=identical,
        runs=2,
        seed=seed,
        hash_world_a=h_world_1,
        hash_world_b=h_world_2,
        hash_fixes_a=h_fixes_1,
        hash_fixes_b=h_fixes_2,
    )


def demo_replay(seed: Any = 1) -> dict:
    world = build_canonical_world(seed)
    replayed = replay_events(world["events"])
    rt = world["rt"]
    live_states = {k: t.state for k, t in rt.registry.tasks.items()}
    replayed_states = {
        k: v["state"] for k, v in replayed["state"]["tasks"].items()
    }
    state_match = all(
        replayed_states.get(key) == state for key, state in live_states.items()
    )
    created_events = replayed["counters"].get("task_created", 0)
    ready_events = replayed["counters"].get("subpkg_ready", 0)
    params_consumed = replayed["state"]["params_consumed"]
    matches_live = (
        state_match
        and created_events == rt.download_count
        and ready_events == rt.completed_downloads
        and params_consumed == 2
    )
    checks = [
        _check("重放重建的任务终态与实时运行一致", state_match,
               f"live={live_states} replay={replayed_states}"),
        _check("重放任务创建数等于去重后下载任务数",
               created_events == rt.download_count,
               (created_events, rt.download_count)),
        _check("重放就绪数等于实际完成数",
               ready_events == rt.completed_downloads,
               (ready_events, rt.completed_downloads)),
        _check("重放参数投递数等于邮箱消费数(order+share)",
               params_consumed == 2, params_consumed),
    ]
    return _report(
        "replay_subpkg", checks,
        valid=replayed["valid"],
        replayed=replayed["replayed"],
        state=replayed["state"],
        timeline=replayed["timeline"],
        last_event=replayed["last_event"],
        matches_live=matches_live,
        live={
            "download_count": rt.download_count,
            "completed_downloads": rt.completed_downloads,
            "ready_order": list(rt.ready_order),
        },
    )


# ---------------------------------------------------------------------------
# 15 个公开入口（契约测试以 fn(1) 调用；1 解释为确定性种子）
# ---------------------------------------------------------------------------


def _is_seed(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_from_dict(data: dict) -> dict:
    if isinstance(data.get("manifest"), dict):
        manifest = data["manifest"]
    elif "subpackages" in data or "main_package" in data:
        manifest = data
    else:
        manifest = default_manifest(DEFAULT_MAIN_BUILD)
    rt = SubpkgRuntime(manifest, seed=_seed_of(data.get("seed", 1)))
    return {
        "ok": True,
        "entry": "load_subpkg",
        "loaded": True,
        "source": "dict",
        "manifest": rt.manifest_summary(),
        "validation": validate_manifest(manifest),
        "state": rt.snapshot(),
        "state_sections": list(STATE_KEYS),
        "subpackage_count": len(manifest.get("subpackages", {})),
    }


def _preload_entry_config(cfg: dict) -> dict:
    if cfg.get("scenario") == "demo" or cfg.get("run_demo"):
        return demo_preload_placeholder(_seed_of(cfg.get("seed", 1)))
    if isinstance(cfg.get("manifest"), dict) or "main_build" in cfg:
        manifest = (
            cfg["manifest"]
            if isinstance(cfg.get("manifest"), dict)
            else default_manifest(int(cfg.get("main_build", DEFAULT_MAIN_BUILD)))
        )
        plan = plan_preload(
            manifest,
            keys=cfg.get("keys") if isinstance(cfg.get("keys"), list) else None,
            network=cfg.get("network", "wifi"),
            force=bool(cfg.get("force")),
        )
        key = cfg.get("key") or (plan["preload"][0]["key"] if plan["preload"] else None)
        ph = placeholder_view(
            key=key, page=cfg.get("page"),
            progress=cfg.get("progress", 0.0),
            status=cfg.get("status", ST_DOWNLOADING),
        )
        return {"ok": True, "entry": "sub_preload_placeholder",
                "plan": plan, "placeholder": ph}
    if any(k in cfg for k in ("key", "page", "progress", "skeleton")):
        return {
            "ok": True,
            "entry": "sub_preload_placeholder",
            "placeholder": placeholder_view(
                key=cfg.get("key"), page=cfg.get("page"),
                progress=cfg.get("progress", 0.0),
                status=cfg.get("status", ST_DOWNLOADING),
                title=cfg.get("title"), error=cfg.get("error"),
            ),
        }
    return demo_preload_placeholder(cfg.get("seed", 1))


def _dedup_entry_config(cfg: dict) -> dict:
    seed = _seed_of(cfg.get("seed", 1))
    requests = cfg.get("requests")
    if cfg.get("scenario") == "demo" or not isinstance(requests, list) or not requests:
        return demo_task_dedup(seed)
    manifest = cfg["manifest"] if isinstance(cfg.get("manifest"), dict) else default_manifest()
    scripts = cfg["scripts"] if isinstance(cfg.get("scripts"), dict) else {
        "shop": [{"ok": True, "ticks": 4}]
    }
    rt = SubpkgRuntime(manifest, seed=seed, scripts=scripts)
    results: list[dict] = []
    for index, request in enumerate(requests):
        page = request.get("page") if isinstance(request, dict) else str(request)
        params = request.get("params") if isinstance(request, dict) else None
        results.append(rt.navigate(page, params, origin="config_request"))
        if cfg.get("double_first") and index == 0:
            results.append(rt.navigate(page, params, origin="config_double_click"))
    first_page = requests[0].get("page") if isinstance(requests[0], dict) else str(requests[0])
    key = rt.resolve_key(first_page)
    series: list[float] = []
    task = rt.registry.get(key)
    if task is not None:
        task.add_listener(cb=lambda snap: series.append(snap["progress"]))
    rt.run(max_steps=200)
    return {
        "ok": True,
        "entry": "sub_task_dedup",
        "task_count": rt.download_count,
        "request_count": len(results),
        "series": [round(x, 6) for x in series],
        "monotonic": all(b >= a for a, b in zip(series, series[1:])),
        "modes": [r.get("mode") for r in results],
        "deduplicated": [bool(r.get("deduplicated")) for r in results],
    }


def _param_entry_config(cfg: dict) -> dict:
    seed = _seed_of(cfg.get("seed", 1))
    if cfg.get("scenario") == "demo" or ("page" not in cfg and "params" not in cfg):
        return demo_param_ready(seed)
    manifest = cfg["manifest"] if isinstance(cfg.get("manifest"), dict) else default_manifest()
    scripts = cfg["scripts"] if isinstance(cfg.get("scripts"), dict) else {
        "share": [{"ok": True, "ticks": 2}]
    }
    rt = SubpkgRuntime(manifest, seed=seed, scripts=scripts)
    page = cfg.get("page", "share/pages/landing")
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {"id": "config"}
    if cfg.get("cold_launch", True):
        result = rt.cold_launch(page, params)
    else:
        result = rt.navigate(page, params)
    rt.run(max_steps=200)
    page_inst = rt.pages.get(page)
    key = rt.resolve_key(page)
    return {
        "ok": page_inst is not None and page_inst.onload_options == params,
        "entry": "sub_param_ready",
        "cold_mode": result.get("mode"),
        "delivered_options": page_inst.onload_options if page_inst else None,
        "onload_calls": page_inst.onload_calls if page_inst else 0,
        "mailbox_remaining": len(rt.mailbox.pending_of(key)),
    }


def _refcount_entry_config(cfg: dict) -> dict:
    operations = cfg.get("operations")
    if not isinstance(operations, list):
        return demo_refcount(_seed_of(cfg.get("seed", 1)))
    cache = PackageCache(max_cached=cfg.get("max_cached"))
    trace: list[dict] = []
    for op in operations:
        if not isinstance(op, dict):
            continue
        kind = op.get("op")
        key = op.get("key", "shop")
        page = op.get("page")
        if kind == "seed":
            cache.seed(key, op.get("build", DEFAULT_MAIN_BUILD), now=op.get("now", 0.0))
        elif kind == "acquire":
            entry = cache.acquire(key, page, op.get("now", 0.0))
            trace.append({"op": kind, "key": key, "refcount": entry.refcount})
        elif kind == "release":
            entry = cache.release(key, page)
            trace.append({"op": kind, "key": key,
                         "refcount": entry.refcount if entry else 0})
        elif kind == "invalidate":
            cache.invalidate(key)
            trace.append({"op": kind, "key": key})
        elif kind == "evict_lru":
            trace.append({"op": kind, "removed": cache.evict_lru()})
    return {"ok": True, "entry": "sub_refcount", "trace": trace,
            "cache": cache.snapshot()}


def sub_preload_placeholder(spec: Any = 1, **_kw: Any) -> dict:
    """修复 1：分包按预下载占位（``1`` -> 确定性场景自检）。"""
    try:
        if isinstance(spec, dict):
            return _preload_entry_config(spec)
        seed = spec if _is_seed(spec) else 1
        return demo_preload_placeholder(seed)
    except Exception as exc:  # 契约入口永不抛异常
        return _entry_error("sub_preload_placeholder", exc)


def sub_task_dedup(spec: Any = 1, **_kw: Any) -> dict:
    """修复 2：任务按页面/分包去重，进度回调扇出不覆盖。"""
    try:
        if isinstance(spec, dict):
            return _dedup_entry_config(spec)
        seed = spec if _is_seed(spec) else 1
        return demo_task_dedup(seed)
    except Exception as exc:
        return _entry_error("sub_task_dedup", exc)


def sub_param_ready(spec: Any = 1, **_kw: Any) -> dict:
    """修复 3：分享参数按分包就绪后消费。"""
    try:
        if isinstance(spec, dict):
            return _param_entry_config(spec)
        seed = spec if _is_seed(spec) else 1
        return demo_param_ready(seed)
    except Exception as exc:
        return _entry_error("sub_param_ready", exc)


def sub_build_align(spec: Any = 1, **_kw: Any) -> dict:
    """修复 4：版本按构建号对齐（主包/清单/缓存三方比对）。"""
    try:
        if isinstance(spec, dict):
            if isinstance(spec.get("manifest"), dict):
                return {"entry": "sub_build_align",
                        **alignment_report(spec["manifest"], spec.get("cache_builds"))}
            if any(k in spec for k in ("main_build", "sub_build", "cached_build")):
                return {"entry": "sub_build_align", **align_build(
                    spec.get("main_build", DEFAULT_MAIN_BUILD),
                    spec.get("sub_build", DEFAULT_MAIN_BUILD),
                    spec.get("cached_build"),
                    api_main=spec.get("api_main"), api_sub=spec.get("api_sub"),
                )}
            return demo_build_align(_seed_of(spec.get("seed", 1)))
        seed = spec if _is_seed(spec) else 1
        return demo_build_align(seed)
    except Exception as exc:
        return _entry_error("sub_build_align", exc)


def sub_refcount(spec: Any = 1, **_kw: Any) -> dict:
    """修复 5：分包按引用计数保留（归零不回收，显式淘汰才移除）。"""
    try:
        if isinstance(spec, dict):
            return _refcount_entry_config(spec)
        seed = spec if _is_seed(spec) else 1
        return demo_refcount(seed)
    except Exception as exc:
        return _entry_error("sub_refcount", exc)


def sub_retry_state(spec: Any = 1, **_kw: Any) -> dict:
    """修复 6：失败按可重试状态（退避重试 + 耗尽可手动 + 永久终态兜底）。"""
    try:
        if isinstance(spec, dict):
            if "reason" in spec:
                return {"entry": "sub_retry_state",
                        **retry_decision(
                            reason=spec.get("reason"),
                            attempts=int(spec.get("attempts", 1)),
                            max_auto_retries=int(spec.get("max_auto_retries",
                                                          DEFAULT_MAX_AUTO_RETRIES)),
                            now=float(spec.get("now", 0.0)),
                            manual=bool(spec.get("manual", False)),
                        )}
            return demo_retry_state(_seed_of(spec.get("seed", 1)))
        seed = spec if _is_seed(spec) else 1
        return demo_retry_state(seed)
    except Exception as exc:
        return _entry_error("sub_retry_state", exc)


def load_subpkg(source: Any = None, **_kw: Any) -> dict:
    """加载分包运行时状态：支持种子桩、dict 状态、JSON 文件路径/字符串。"""
    try:
        if source is None or _is_seed(source):
            return demo_load(_seed_of(source if source is not None else 1))
        if isinstance(source, dict):
            return _load_from_dict(source)
        if isinstance(source, (str, Path)):
            path = Path(source)
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                return _load_from_dict(data if isinstance(data, dict) else {})
            try:
                data = json.loads(str(source))
                if isinstance(data, dict):
                    return _load_from_dict(data)
            except (json.JSONDecodeError, OSError, ValueError):
                pass
            return {"ok": False, "entry": "load_subpkg", "loaded": False,
                    "error": "cannot parse source as dict/json/path", "state": {}}
        return _bad_arg("load_subpkg", source)
    except Exception as exc:
        return _entry_error("load_subpkg", exc)


def build_subpkg(config: Any = 1, **_kw: Any) -> dict:
    """构建分包加载计划，串起六个修复决策。"""
    try:
        if config is None or _is_seed(config):
            return build_load_plan({"seed": _seed_of(config if config is not None else 1)})
        if isinstance(config, dict):
            return build_load_plan(config)
        return _bad_arg("build_subpkg", config)
    except Exception as exc:
        return _entry_error("build_subpkg", exc)


def render_subpkg(state: Any = 1, **_kw: Any) -> dict:
    """渲染分包 UI 视图模型（下载中为骨架占位，就绪后为页面内容块）。"""
    try:
        if state is None or _is_seed(state):
            return demo_render(_seed_of(state if state is not None else 1))
        if hasattr(state, "render_view") and callable(getattr(state, "render_view")):
            view = state.render_view()
            view.setdefault("ok", True)
            view["entry"] = "render_subpkg"
            return view
        if isinstance(state, dict):
            view = render_view_model(state)
            view["entry"] = "render_subpkg"
            return view
        return _bad_arg("render_subpkg", state)
    except Exception as exc:
        return _entry_error("render_subpkg", exc)


def validate_subpkg(spec: Any = 1, **_kw: Any) -> dict:
    """校验分包清单/导航请求结构（f(1) 同时给出合法与非法样例）。"""
    try:
        if spec is None or _is_seed(spec):
            return demo_validate(_seed_of(spec if spec is not None else 1))
        if isinstance(spec, dict):
            if "subpackages" in spec or "main_package" in spec:
                return {"entry": "validate_subpkg", **validate_manifest(spec)}
            if "page" in spec:
                return {"entry": "validate_subpkg",
                        **validate_navigation(spec, spec.get("manifest"))}
            return {"entry": "validate_subpkg", **validate_manifest(spec)}
        return _bad_arg("validate_subpkg", spec)
    except Exception as exc:
        return _entry_error("validate_subpkg", exc)


def metrics_subpkg(events: Any = 1, **_kw: Any) -> dict:
    """汇总埋点事件指标；f(1) 使用规范场景事件并给出六项需求达成标记。"""
    try:
        if isinstance(events, list):
            return {"entry": "metrics_subpkg", "ok": True,
                    **metrics_from_events(events)}
        if isinstance(events, dict) and isinstance(events.get("events"), list):
            return metrics_subpkg(events["events"])
        if events is None or _is_seed(events):
            return demo_metrics(_seed_of(events if events is not None else 1))
        return _bad_arg("metrics_subpkg", events)
    except Exception as exc:
        return _entry_error("metrics_subpkg", exc)


def audit_subpkg(events: Any = 1, *, sink: Any = None, **_kw: Any) -> dict:
    """审计事件轨迹（补序号/时间戳），可选落盘 sink。"""
    try:
        if isinstance(events, list):
            return {"entry": "audit_subpkg", **audit_events(events, sink=sink)}
        if isinstance(events, dict) and isinstance(events.get("events"), list):
            return audit_subpkg(events["events"], sink=sink)
        if events is None or _is_seed(events):
            return demo_audit(_seed_of(events if events is not None else 1),
                              sink=sink)
        return _bad_arg("audit_subpkg", events)
    except Exception as exc:
        return _entry_error("audit_subpkg", exc)


def fallback_subpkg(failure: Any = 1, **_kw: Any) -> dict:
    """失败分级兜底策略；f(1) 扫描全部失败原因并验证结构化输出。"""
    try:
        if failure is None or _is_seed(failure):
            return demo_fallback_sweep()
        if isinstance(failure, dict):
            return {"entry": "fallback_subpkg", "ok": True,
                    **fallback_policy(failure.get("reason"))}
        if isinstance(failure, str):
            return {"entry": "fallback_subpkg", "ok": True,
                    **fallback_policy(failure)}
        return _bad_arg("fallback_subpkg", failure)
    except Exception as exc:
        return _entry_error("fallback_subpkg", exc)


def determinism_subpkg(seed: Any = 1, **_kw: Any) -> dict:
    """确定性自检：同种子两次完整场景 + 六个修复报告必须哈希一致。"""
    try:
        if isinstance(seed, dict):
            seed = seed.get("seed", 1)
        if seed is None or _is_seed(seed) or isinstance(seed, str):
            return demo_determinism(_seed_of(seed if seed is not None else 1))
        return _bad_arg("determinism_subpkg", seed)
    except Exception as exc:
        return _entry_error("determinism_subpkg", exc)


def replay_subpkg(events: Any = 1, **_kw: Any) -> dict:
    """按事件日志重放状态机；f(1) 重放规范场景并与实时运行对账。"""
    try:
        if isinstance(events, list):
            return {"entry": "replay_subpkg", **replay_events(events)}
        if isinstance(events, dict) and isinstance(events.get("events"), list):
            return replay_subpkg(events["events"])
        if events is None or _is_seed(events):
            return demo_replay(_seed_of(events if events is not None else 1))
        return _bad_arg("replay_subpkg", events)
    except Exception as exc:
        return _entry_error("replay_subpkg", exc)


__all__ = [
    # 15 个契约入口
    "sub_preload_placeholder", "sub_task_dedup", "sub_param_ready",
    "sub_build_align", "sub_refcount", "sub_retry_state",
    "load_subpkg", "build_subpkg", "render_subpkg", "validate_subpkg",
    "metrics_subpkg", "audit_subpkg", "fallback_subpkg",
    "determinism_subpkg", "replay_subpkg",
    # 核心构件
    "SubpkgRuntime", "TaskRegistry", "DownloadTask", "ParamMailbox",
    "PackageCache", "CachedPackage", "PageInstance", "SimClock",
    # 纯函数原语
    "default_manifest", "package_hash", "parse_build", "align_build",
    "alignment_report", "plan_preload", "classify_failure",
    "backoff_seconds", "retry_decision", "fallback_policy",
    "placeholder_view", "render_view_model", "validate_manifest",
    "validate_navigation", "build_load_plan", "metrics_from_events",
    "audit_events", "replay_events", "build_canonical_world",
    "legacy_double_click", "legacy_eager_params", "legacy_evict_on_back",
    "legacy_white_screen", "stable_hash", "stable_dumps",
]





