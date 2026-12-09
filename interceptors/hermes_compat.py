"""Hermes compatibility adapter — isolates all Hermes internal interface access."""

# ================================================================
# lark-hls-v2 · interceptors/hermes_compat.py 总导游图（改代码前必读，读完再动手）
# ▍这是什么
# ① 干什么：封装所有对 Hermes 内部模块的 import 和类查找。
#    隔离 Hermes 版本差异（v0.5 ~ v0.19+），让 interceptors/ 其他模块
#    不直接 import gateway.run / run_agent 等不稳定的内部路径。
# ② 技术栈：importlib + sys.modules + pathlib，纯 Python。
# ③ 依赖：Hermes 内部模块（gateway.run、run_agent、agent.conversation_loop、
#    cron.scheduler 等）— 这些路径在不同 Hermes 版本间可能变化。
# ④ 给谁看：interceptors/__init__.py（apply_patches 用它获取类引用）。
# ▍结构
# HermesCompat 类：
#   __init__() → _detect_version() + _resolve_modules()
#   _resolve_modules() → 解析 GatewayRunner / AIAgent / FeishuAdapter / CronScheduler / ConversationLoop
#   _resolve_feishu_adapter() → 按优先级尝试 3 个 import 路径
#   _resolve_conversation_loop() → 3 级策略：sys.modules → anchor-based → 标准 import
#   has_* 属性 + get_layout_report() → 供 apply_patches() 查询可用性
# ▍修改铁律
# 1. FeishuAdapter 的 import 路径顺序很关键：真身（hermes_plugins.feishu_platform.adapter）
#    必须优先于替身（plugins.platforms.feishu.adapter），否则 deferred loading 场景下
#    会 patch 错误的类（详见 hls-plugin-dev skill 的 v1.4.0/v1.6.0 坑记录）。
# 2. conversation_loop 的 anchor-based 发现策略是为了绕过 Apple Silicon 命名空间冲突，
#    改了可能导致 macOS 上加载失败。
# 3. 所有 import 都用 try/except 包裹 — Hermes 版本差异导致的 ImportError 是正常的。
# ================================================================

from __future__ import annotations
import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any, Optional

_logger = logging.getLogger("lark_hls_v2")


class HermesCompat:
    """Encapsulates all Hermes internal module access."""

    def __init__(self):
        self._detect_version()
        self._resolve_modules()
        self._probe_olympus()

    def _detect_version(self) -> None:
        """Detect Hermes version from various sources."""
        self.hermes_version: str = "unknown"

        # Try importlib.metadata
        try:
            from importlib.metadata import version
            self.hermes_version = version("hermes-agent")
        except Exception:
            pass

        # Try __version__ attribute
        if self.hermes_version == "unknown":
            try:
                import hermes_cli
                self.hermes_version = getattr(hermes_cli, "__version__", "unknown")
            except Exception:
                pass

        _logger.info("HLS: Hermes version detected: %s", self.hermes_version)

    def _resolve_modules(self) -> None:
        """Resolve all Hermes internal modules, recording what's available."""
        self.gateway_runner_class: Any | None = None
        self.aiagent_class: Any | None = None
        self.feishu_adapter_class: Any | None = None
        self.cron_scheduler_module: Any | None = None
        self.conversation_loop_module: Any | None = None
        self.conversation_loop_func: Any | None = None
        self.run_agent_module: Any | None = None

        # GatewayRunner — 从 sys.modules 缓存读取，避免 import 锁死锁；
        # 0.21.x 时序修复（2026-11-02）：插件加载早于 gateway.run import 时缓存永久
        # miss（"NOT FOUND after 60s"，卡片全降级）——补主动 import fallback。
        # 延迟轮询线程上下文不在 import 锁内，import 安全。
        gateway_run = sys.modules.get("gateway.run")
        if gateway_run is None:
            try:
                import importlib as _importlib
                gateway_run = _importlib.import_module("gateway.run")
            except Exception as e:
                _logger.debug("HLS: gateway.run import fallback failed: %s", e)
                gateway_run = None
        if gateway_run is not None:
            self.gateway_runner_class = getattr(gateway_run, "GatewayRunner", None)
        else:
            _logger.debug("HLS: GatewayRunner not available yet (will retry)")

        # AIAgent — 从 sys.modules 缓存读取，避免 import 锁死锁
        run_agent = sys.modules.get("run_agent")
        if run_agent is not None:
            self.aiagent_class = getattr(run_agent, "AIAgent", None)
            self.run_agent_module = run_agent
        else:
            _logger.debug("HLS: AIAgent not available yet (will retry)")

        # FeishuAdapter — 抽取到 _resolve_feishu_adapter()，
        # 便于 resolve_feishu_adapter_class_fresh() 复用（v1.4.0: fix deferred loading patch miss）
        self.feishu_adapter_class = self._resolve_feishu_adapter()

        # Cron scheduler
        for mod_name in ("cron.scheduler", "gateway.cron.scheduler"):
            try:
                mod = importlib.import_module(mod_name)
                if hasattr(mod, "_deliver_result"):
                    self.cron_scheduler_module = mod
                    break
            except ImportError:
                continue

        # Conversation loop (with namespace collision workaround)
        self._resolve_conversation_loop()

    def _resolve_feishu_adapter(self) -> Any | None:
        """Resolve FeishuAdapter class through the gateway's namespace."""
        # 顺序很关键：真身（hermes_plugins.feishu_platform.adapter）优先，确保
        # 如果 deferred loader 已触发，我们能拿到 gateway 实际使用的 class object。
        _feishu_import_paths = [
            "hermes_plugins.feishu.adapter",           # Hermes v0.23.x: feishu 为 soul 插件（hermes_plugins.<插件名> 命名空间）
            "hermes_plugins.feishu_platform.adapter",  # Hermes v0.17+ (gateway runtime 真身，旧名)
            "plugins.platforms.feishu.adapter",        # Source path (替身，always available)
            "gateway.platforms.feishu",                # Legacy path (Hermes < v0.17)
        ]
        for _mod_path in _feishu_import_paths:
            try:
                mod = importlib.import_module(_mod_path)
                if hasattr(mod, "FeishuAdapter"):
                    cls = getattr(mod, "FeishuAdapter")
                    _logger.debug("HLS: FeishuAdapter resolved via %s", _mod_path)
                    return cls
            except Exception:
                if _mod_path == "hermes_plugins.feishu_platform.adapter":
                    pass
                continue
        _logger.debug("HLS: FeishuAdapter not available via any import path")
        return None

    def resolve_feishu_adapter_class_fresh(self) -> Any | None:
        """Re-resolve FeishuAdapter class without reusing cached state."""
        return self._resolve_feishu_adapter()

    def _resolve_conversation_loop(self) -> None:
        """Resolve agent.conversation_loop, handling Apple Silicon namespace collision."""
        # Strategy 1: sys.modules cache
        cl_mod = sys.modules.get("agent.conversation_loop")
        if cl_mod is not None:
            func = getattr(cl_mod, "run_conversation", None)
            if func is not None:
                self.conversation_loop_module = cl_mod
                self.conversation_loop_func = func
                _logger.debug("HLS: conversation_loop resolved via sys.modules")
                return

        # Strategy 2: Anchor-based discovery
        for anchor_name in ("gateway.run", "run_agent"):
            anchor = sys.modules.get(anchor_name)
            if anchor is None:
                try:
                    anchor = importlib.import_module(anchor_name)
                except ImportError:
                    continue
            anchor_file = getattr(anchor, "__file__", None)
            if not anchor_file:
                continue
            repo_root = Path(anchor_file).resolve().parent
            if anchor_name == "gateway.run":
                repo_root = repo_root.parent
            cl_file = repo_root / "agent" / "conversation_loop.py"
            if not cl_file.is_file():
                continue
            spec = importlib.util.spec_from_file_location("agent.conversation_loop", str(cl_file))
            if spec is None or spec.loader is None:
                continue
            try:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["agent.conversation_loop"] = mod
                spec.loader.exec_module(mod)
                func = getattr(mod, "run_conversation", None)
                if func is not None:
                    self.conversation_loop_module = mod
                    self.conversation_loop_func = func
                    _logger.debug("HLS: conversation_loop resolved via anchor %s", anchor_name)
                    return
            except Exception as e:
                _logger.debug("HLS: anchor-based load failed: %s", e)

        # Strategy 3: Standard import
        try:
            from agent.conversation_loop import run_conversation as _func
            import agent.conversation_loop as _mod
            self.conversation_loop_module = _mod
            self.conversation_loop_func = _func
        except Exception:
            pass

    @property
    def has_gateway_runner(self) -> bool:
        return self.gateway_runner_class is not None

    @property
    def has_aiagent(self) -> bool:
        return self.aiagent_class is not None

    @property
    def has_feishu_adapter(self) -> bool:
        return self.feishu_adapter_class is not None

    @property
    def has_cron_scheduler(self) -> bool:
        return self.cron_scheduler_module is not None

    @property
    def has_conversation_loop(self) -> bool:
        return self.conversation_loop_func is not None

    def get_layout_report(self) -> dict[str, bool | str]:
        """Return a dict of what's available — for doctor command and logging."""
        return {
            "has_gateway_runner": self.has_gateway_runner,
            "has_aiagent": self.has_aiagent,
            "has_feishu_adapter": self.has_feishu_adapter,
            "has_cron_scheduler": self.has_cron_scheduler,
            "has_conversation_loop": self.has_conversation_loop,
            "hermes_version": self.hermes_version,
            # v2.1 双路探针（docs/v21-compat-design.md §1）——只增不改，旧消费方无感
            "layout_class": self.layout_class,
            "has_old_internal_paths": self.has_old_internal_paths,
            "has_stream_hooks": self.has_stream_hooks,
            "has_gateway_dispatch_hook": self.has_gateway_dispatch_hook,
            "has_approval_hooks": self.has_approval_hooks,
        }

    # ── v2.1 双路探针（Olympus / Legacy）────────────────────────────
    # 判据全部来自 v1.0.0 实树侦察：plugin_api.json 白名单存在 + PluginContext.redact_text
    # = olympus；hook 面按 plugins_dispatch 源文本探测（不 import 执行，零副作用）。

    def _probe_olympus(self) -> None:
        self.layout_class = "legacy"
        self.has_old_internal_paths = False
        self.has_stream_hooks = False
        self.has_gateway_dispatch_hook = False
        self.has_approval_hooks = False

        # ① layout_class：白名单文件 + ctx.redact_text 双判据
        try:
            spec = importlib.util.find_spec("hermes_cli")
            base = Path(spec.origin).resolve().parent if spec and spec.origin else None
            api_json = base / "data" / "plugin_api.json" if base else None
            ctx_mod = importlib.import_module("hermes_cli.plugins_context")
            ctx_cls = getattr(ctx_mod, "PluginContext", None)
            if api_json and api_json.is_file() and ctx_cls is not None and hasattr(ctx_cls, "redact_text"):
                self.layout_class = "olympus"
        except Exception:
            pass

        # ② 旧内部路径存活探测（#102117 后 ImportError → False）
        try:
            self.has_old_internal_paths = importlib.util.find_spec("agent.conversation_loop") is not None
        except Exception:
            pass

        # ③ hook 面探测：注册表分散在 plugins_dispatch / plugins / plugins_activation 多模块，
        #    源文本并集探测（只读不执行）——单文件扫会假阴性（2026-12-09 h2 实错）
        try:
            srcs = []
            for mod_name in ("hermes_cli.plugins_dispatch", "hermes_cli.plugins", "hermes_cli.plugins_activation"):
                try:
                    m = importlib.import_module(mod_name)
                    f = getattr(m, "__file__", None)
                    if f:
                        srcs.append(Path(f).read_text(encoding="utf-8"))
                except Exception:
                    continue
            src = "\n".join(srcs)
            self.has_stream_hooks = '"on_stream_delta"' in src
            self.has_gateway_dispatch_hook = '"pre_gateway_dispatch"' in src
            self.has_approval_hooks = '"pre_approval_request"' in src
        except Exception:
            pass

        _logger.info(
            "HLS: layout=%s old_paths=%s stream_hooks=%s dispatch_hook=%s approval_hooks=%s",
            self.layout_class, self.has_old_internal_paths,
            self.has_stream_hooks, self.has_gateway_dispatch_hook, self.has_approval_hooks,
        )
