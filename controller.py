# ================================================================
# lark-hls-v2 · controller.py 总导游图（改代码前必读，读完再动手）
# ▍这是什么（四问）
# ① 干什么：流式卡片控制器 — 插件的入口门面。接收 Hermes 的生命周期事件（消息开始/思考/推理/工具/回答/完成/中断/终止），分发到对应处理逻辑。
# ② 技术栈：asyncio + threading 混合模型。session 管理用 threading.RLock 保护，异步操作用 fire-and-forget。
# ③ 依赖：card_flow.py (UnifiedControllerMixin 提供卡片生命周期)、config、state、feishu 客户端。
# ④ 给谁看：接入新事件、改 session 管理逻辑、排查中断/续接问题的人。
#
# ▍文件从上到下的结构
# StreamCardController(UnifiedControllerMixin) — 单例控制器
#   ├─ __init__ — 初始化 Config/FeishuClient/session 存储/interrupt_map/continuation_map
#   ├─ Session CRUD — _sess_get/put/pop/items_snapshot/active_count/clear (线程安全)
#   ├─ FeishuClient init — _ensure_init (double-check locking)
#   ├─ Continuation — delegate_task 续接机制，旧 session streaming_closed 后创建新 session
#   ├─ Destination registry — _dest_put/_resolve_delivery_dest（投递目标 chat/anchor，比 session 长命）
#   ├─ Cleanup — _cleanup / _reset_session_state / _prune_stale_sessions
#   ├─ Public hooks — on_message_started / on_thinking / on_reasoning / on_tool_update / on_answer
#   │                 on_aborted / on_interrupted / on_completed
#   ├─ Completion — _dispatch_completion / _complete_with_fallback / _send_text_fallback
#   └─ Delivery — on_cron_deliver_async / _do_gateway_deliver / _do_gateway_card_update
# get_controller() — 模块级单例工厂
#
# ▍修改铁律（血泪教训）
# 1. session 存储用 RLock 保护 — 异步回调和定时器可能并发访问。
# 2. interrupt_map 有上限 (200) — 超限淘汰旧条目，防止内存泄漏。
# 3. on_message_started 会中断同 chat 的旧 session — 改了会影响多轮对话。
# 4. continuation 机制: streaming_closed 的旧 session 可被续接，创建新卡片继续回答。
# 5. on_completed 先查 continuation_map 再查 direct session 再查 interrupt_map — 三层查找。
# 6. _send_text_fallback 是卡片不可用时的兜底 — 文本限制 4000 字。
# 7. 单例模式: get_controller() 用全局 _controller 变量，非线程安全。
#
# ▍特殊机制
# "中断 + 续接"双表: interrupt_map(旧→新消息ID) + continuation_map(旧→续接消息ID)。
# 同一旧消息只能续接一次 (_continuation_reactivation_count 限制)。
#
# ▍更新记录
# *v2 fork: 从原版 controller.py 重构，拆分 card_flow 到独立模块*
# ================================================================

"""StreamCardController v2 — thin orchestrator composing lifecycle + card + flush."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Coroutine
from typing import Any

from .config import Config
from .state.phase import (
    CardPhase,
    TerminalReason,
    TERMINAL_PHASES,
    _TERMINAL,
    is_legal_transition,
)
from .state.session import CardSession
from .state.linear import UnifiedLinearState
from .state.text import TextState, strip_reasoning_tags
from .state.tooluse import ToolUseTracker
from .feishu import (
    FeishuClient,
    FeishuClientConfig,
    FeishuAPIError,
    CARDKIT_STREAMING_CLOSED,
    CARDKIT_SCHEMA_ERROR,
    is_element_not_found_error,
    is_schema_error,
    is_terminal_api_code,
    is_unavailable,
    mark_unavailable,
    UnavailableGuard,
)
from .flush import FlushController
from .card_flow import UnifiedControllerMixin

_logger = logging.getLogger("lark_hls_v2")

# State constants
IDLE = CardPhase.IDLE
CREATING = CardPhase.CREATING
STREAMING = CardPhase.STREAMING
COMPLETING = CardPhase.COMPLETING
COMPLETED = CardPhase.COMPLETED
CREATION_FAILED = CardPhase.CREATION_FAILED
TERMINATED = CardPhase.TERMINATED
ABORTED = CardPhase.ABORTED

# v1.3.2: module-level constant
_INTERRUPT_MAP_MAX = 200
_CONTINUATION_MAP_MAX = 100

# 投递目的地注册表（message_id → {chat_id, anchor_id, at, src}）。
# 目的地（chat_id/anchor_id）的生命周期必须比 session 长：session 会被 TTL
# 回收 / _cleanup 删除，而迟到的完成事件仍需要一个可投递目标 —— 否则只能拿
# message_id 当 reply 锚点（99992354 根因，见 _deliver_orphan_answer）。
_DEST_MAP_MAX = 512
_DEST_TTL_SEC = 24 * 3600


class StreamCardController(UnifiedControllerMixin):
    """流式卡片控制器 v2 — 组合 lifecycle + card + flush 模块."""

    def __init__(self) -> None:
        self._cfg = Config()
        self._client: FeishuClient | None = None
        self._initialized = False
        self._init_lock = threading.Lock()
        self._session_ttl = self._cfg.card_duration_sec
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_tasks: set[asyncio.Task] = set()

        # Session storage
        self._sessions: dict[str, CardSession] = {}
        self._sessions_lock = threading.RLock()

        # Interrupt map (old_msg_id → new_msg_id)
        self._interrupt_map: dict[str, str] = {}
        self._interrupt_map_lock = threading.Lock()

        # Continuation map (old_msg_id → new_cont_msg_id)
        self._continuation_map: dict[str, str] = {}
        self._continuation_map_lock = threading.Lock()

        # Delivery destination map (message_id → {chat_id, anchor_id, at, src})
        self._dest_map: dict[str, dict[str, Any]] = {}
        self._dest_map_lock = threading.Lock()

    # ── Session CRUD ────────────────────────────────────────────────

    def _sess_get(self, message_id: str) -> CardSession | None:
        with self._sessions_lock:
            return self._sessions.get(message_id)

    def _sess_put(self, key: str, session: CardSession) -> None:
        with self._sessions_lock:
            self._sessions[key] = session

    def _sess_pop(self, key: str) -> CardSession | None:
        with self._sessions_lock:
            return self._sessions.pop(key, None)

    def _sess_items_snapshot(self) -> list[tuple[str, CardSession]]:
        with self._sessions_lock:
            return list(self._sessions.items())

    def _sess_active_count(self) -> int:
        with self._sessions_lock:
            return sum(1 for s in self._sessions.values() if not s.is_terminal_phase)

    def _sess_clear(self) -> None:
        with self._sessions_lock:
            self._sessions.clear()

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled and bool(self._cfg.feishu_app_id or self._cfg.env_app_id)

    # ── FeishuClient init ───────────────────────────────────────────

    async def _ensure_init(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            app_id = self._cfg.feishu_app_id or self._cfg.env_app_id
            app_secret = self._cfg.feishu_app_secret or self._cfg.env_app_secret
            if not app_id or not app_secret:
                raise RuntimeError("feishu credentials not configured")
            self._client = FeishuClient(
                FeishuClientConfig(
                    app_id=app_id,
                    app_secret=app_secret,
                    base_url=self._cfg.feishu_base_url,
                )
            )
            self._initialized = True

    def _client_ok(self) -> bool:
        return self._initialized and self._client is not None

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        """Get event loop -- prefer running loop, then cached, then get_event_loop."""
        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
            return loop
        except RuntimeError:
            pass
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        try:
            loop = asyncio.get_event_loop()
            self._loop = loop
            return loop
        except RuntimeError:
            return None

    def _get_active_session(self, message_id: str) -> CardSession | None:
        session = self._sess_get(message_id)
        if session is None or session.is_terminal_phase:
            return None
        return session

    def _fire_and_forget(self, coro: Coroutine[Any, Any, Any], loop: asyncio.AbstractEventLoop) -> None:
        """fire-and-forget -- holds Task strong reference to prevent GC.
        Two paths: loop.create_task (same thread) / run_coroutine_threadsafe (cross thread).
        """
        try:
            task = loop.create_task(coro)
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
        except RuntimeError:
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.add_done_callback(self._on_bg_task_done)
            except Exception:
                coro.close()

    @staticmethod
    def _on_bg_task_done(fut):
        try:
            fut.result()
        except Exception:
            _logger.warning("background task failed", exc_info=True)

    # ── Continuation (delegate_task) ────────────────────────────────

    def _resolve_continuation_id(self, message_id: str) -> str | None:
        with self._continuation_map_lock:
            return self._continuation_map.get(message_id)

    def _register_continuation(self, old_message_id: str, new_message_id: str) -> None:
        with self._continuation_map_lock:
            self._continuation_map[old_message_id] = new_message_id
            if len(self._continuation_map) > _CONTINUATION_MAP_MAX:
                excess = len(self._continuation_map) - _CONTINUATION_MAP_MAX
                for old_key in list(self._continuation_map.keys())[:excess]:
                    self._continuation_map.pop(old_key, None)

    def _pop_continuation_id(self, message_id: str) -> str | None:
        with self._continuation_map_lock:
            return self._continuation_map.pop(message_id, None)

    def _maybe_reactivate_for_continuation(self, message_id: str) -> str | None:
        existing = self._resolve_continuation_id(message_id)
        if existing is not None:
            return existing

        stale = self._sess_get(message_id)
        if stale is None:
            return None
        # Phase-6: 同卡优先。只要还有 card_id 就继续写同一张卡（含已终态）。
        # 开新卡仅当无卡可写（创建失败/被删），由 orphan 路径兜底。
        if stale.card_id and stale.unified_state is not None:
            return message_id
        if stale.is_terminal_phase:
            return None
        if not stale._streaming_closed:
            return None
        if stale._is_continuation:
            return None
        if stale._continuation_reactivation_count >= 1:
            return None
        if stale._continuation_reactivation_count >= 1:
            return None

        new_session = self._reactivate_session_for_continuation(stale)
        if new_session is None:
            return None
        self._register_continuation(message_id, new_session.message_id)
        return new_session.message_id

    def _reactivate_session_for_continuation(self, stale_session: CardSession) -> CardSession | None:
        chat_id = stale_session.chat_id
        anchor_id = stale_session.anchor_id or stale_session.message_id
        if not chat_id or not anchor_id:
            return None

        loop = self._get_loop()
        if loop is None:
            return None

        stale_session._continuation_reactivation_count += 1
        seq = stale_session._continuation_reactivation_count
        new_message_id = f"{anchor_id}-cont-{seq}"

        with self._sessions_lock:
            if new_message_id in self._sessions:
                return None

        new_session = CardSession(new_message_id, chat_id, loop)
        new_session.anchor_id = anchor_id if anchor_id != new_message_id else None
        new_session._is_continuation = True
        new_session.linear = True
        new_session.unified_state = UnifiedLinearState()
        self._sess_put(new_message_id, new_session)
        # 合成 id（<anchor>-cont-N）不是飞书 open_message_id，但它的目的地
        # （chat + 真锚点）必须登记，否则该 id 的迟到完成事件无法投递。
        self._dest_put(
            new_message_id, chat_id=chat_id,
            anchor_id=new_session.anchor_id, src="continuation",
        )

        self._fire_and_forget(self._do_create_linear_card(new_session), loop)

        try:
            if not stale_session.is_terminal_phase and stale_session.state != COMPLETING:
                stale_session.set_state(COMPLETING, source="continuation")
                self._fire_and_forget(
                    self._complete_with_fallback(stale_session),
                    stale_session._loop,
                )
        except Exception:
            pass

        return new_session

    # ── Delivery destination registry (message_id → chat/anchor) ────

    def _dest_store(self) -> tuple[dict[str, dict[str, Any]], threading.Lock]:
        """Lazy-init-safe access（测试用 __new__ 构造的控制器也兼容）。"""
        store = self.__dict__.get("_dest_map")
        lock = self.__dict__.get("_dest_map_lock")
        if store is None:
            store = {}
            self.__dict__["_dest_map"] = store
        if lock is None:
            lock = threading.Lock()
            self.__dict__["_dest_map_lock"] = lock
        return store, lock

    def _dest_put(
        self, message_id: str | None, *,
        chat_id: str | None = None, anchor_id: str | None = None, src: str = "",
    ) -> None:
        """登记消息的投递目的地（chat + 锚点）。

        生命周期设计：session 只是「卡片会话」的载体，会被 TTL 回收 / _cleanup
        删除；而飞书投递目标（chat_id / anchor_id）是消息的属性，必须活到该消息
        的最后一个迟到事件到达为止。在 on_message_started / on_interrupted /
        续接建会话时登记，供 orphan（无 session）投递路径解析目标。
        """
        if not message_id:
            return
        store, lock = self._dest_store()
        now = time.time()
        with lock:
            if len(store) > _DEST_MAP_MAX:
                expired = [
                    k for k, v in store.items()
                    if now - float(v.get("at", 0)) > _DEST_TTL_SEC
                ]
                for k in expired:
                    store.pop(k, None)
                while len(store) >= _DEST_MAP_MAX:
                    store.pop(next(iter(store)), None)
            store[str(message_id)] = {
                "chat_id": str(chat_id or ""),
                "anchor_id": str(anchor_id or "") or None,
                "at": now,
                "src": src,
            }

    def _resolve_delivery_dest(
        self, message_id: str | None, *, extra_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """解析迟到/孤儿事件的投递目的地：注册表 → 存活 session。

        返回 {"chat_id": ..., "anchor_id": ..., "src": ...}；无解返回 {}。
        只回答「往哪儿投」，不回答「能不能 reply」—— reply 锚点的有效期由飞书
        消息生命周期决定，迟到投递一律走 chat（见 _deliver_orphan_answer）。
        """
        store, lock = self._dest_store()
        candidates = [m for m in (message_id, *extra_ids) if m]
        for cand in candidates:
            with lock:
                entry = dict(store.get(str(cand)) or {})
            if entry:
                entry["src"] = entry.get("src") or "dest_map"
                return entry
        for cand in candidates:
            sess = self._sess_get(cand)
            if sess is not None:
                return {
                    "chat_id": str(sess.chat_id or ""),
                    "anchor_id": str(sess.anchor_id or "") or None,
                    "src": "session",
                }
        return {}

    # ── Cleanup ─────────────────────────────────────────────────────

    def _cleanup(self, message_id: str) -> None:
        session = self._sess_pop(message_id)
        if session is None:
            return
        anchor = getattr(session, "anchor_id", None)
        if anchor:
            with self._sessions_lock:
                if self._sessions.get(anchor) is session:
                    del self._sessions[anchor]
        with self._interrupt_map_lock:
            stale_keys = [k for k, v in self._interrupt_map.items() if v == message_id]
            for k in stale_keys:
                del self._interrupt_map[k]
        with self._continuation_map_lock:
            self._continuation_map.pop(message_id, None)
            stale_cont_keys = [k for k, v in self._continuation_map.items() if v == message_id]
            for k in stale_cont_keys:
                del self._continuation_map[k]
        session.flush.mark_completed()

    def _reset_session_state(self, session: CardSession) -> None:
        """Reset heavy session data after card finalization. Session keeps minimal metadata for _prune_stale_sessions."""
        session.unified_state = None
        if session.text is not None:
            session.text = TextState()
        session.tool_use = ToolUseTracker()
        # Keep session.footer — long-session completion often arrives AFTER prune
        # started seal; clearing footer here guarantees a missing seal footer.

    def _build_completion_footer(
        self,
        session: CardSession | None,
        *,
        duration: float = 0.0,
        model: str = "",
        tokens: dict | None = None,
        context: dict | None = None,
        api_calls: int = 0,
        history_offset: int = 0,
        compression_exhausted: bool = False,
        reasoning_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        cost_status: str = "unknown",
    ) -> dict:
        footer: dict[str, Any] = {}
        try:
            if duration and duration > 0:
                footer["duration"] = duration
            elif session is not None and session.created_at:
                footer["duration"] = max(0.0, time.time() - session.created_at)
        except Exception:
            pass
        if model:
            footer["model"] = model
        if tokens:
            footer.update({
                k: v for k, v in {
                    "input_tokens": tokens.get("input_tokens"),
                    "output_tokens": tokens.get("output_tokens"),
                    "cache_read_tokens": tokens.get("cache_read_tokens"),
                    "cache_write_tokens": tokens.get("cache_write_tokens"),
                    "reasoning_tokens": reasoning_tokens,
                }.items() if v
            })
        if context:
            footer.update({
                k: v for k, v in {
                    "context_used": context.get("used_tokens"),
                    "context_max": context.get("max_tokens"),
                }.items() if v
            })
        if api_calls:
            footer["api_calls"] = api_calls
        if history_offset:
            footer["history_offset"] = history_offset
        if compression_exhausted:
            footer["compression_exhausted"] = compression_exhausted
        if estimated_cost_usd:
            footer["estimated_cost_usd"] = estimated_cost_usd
        if cost_status and cost_status != "unknown":
            footer["cost_status"] = cost_status
        return footer

    def _apply_completion_footer(self, session: CardSession, footer: dict) -> None:
        """Merge footer metadata even if seal already started (long-session race)."""
        if not footer:
            return
        current = dict(session.footer or {})
        # Prefer non-empty real values over prune placeholders
        for k, v in footer.items():
            if v in (None, "", 0, 0.0):
                continue
            if k == "duration" and current.get("duration") and footer.get("duration"):
                # Keep the longer/real duration if prune already wrote one
                try:
                    if float(current.get("duration") or 0) >= float(v):
                        continue
                except Exception:
                    pass
            current[k] = v
        # Drop prune-only placeholder once real completion data arrives
        if current.get("seal_reason") == "ttl_idle" and any(
            current.get(k) for k in ("model", "input_tokens", "output_tokens", "api_calls")
        ):
            current.pop("seal_reason", None)
        session.footer = current

    async def _late_footer_patch(self, session: CardSession) -> None:
        """If seal ran with empty footer, append footer elements after the fact."""
        if not session.card_id or not self._client:
            return
        if getattr(session, "_footer_patched", False):
            return
        if session._streaming_closed is False:
            return  # normal seal path will handle it
        try:
            from .card.elements import build_seal_actions
            footer_data = dict(session.footer or {})
            if not footer_data:
                return
            actions = build_seal_actions(
                footer_data=footer_data,
                is_error=bool(session.error_message) and not session._was_aborted,
                is_aborted=session._was_aborted,
                error_message="",
                footer_fields=self._cfg.footer_fields,
                footer_show_label=self._cfg.footer_show_label,
                existing_elements=session.existing_elements or None,
                footer_before_panel=True,
            )
            # Only keep add_elements footer inserts — no deletes/re-errors
            footer_actions = [
                a for a in actions
                if a.get("action") == "add_elements"
            ]
            if not footer_actions:
                return
            await self._client.cardkit_batch_update(
                session.card_id, footer_actions, sequence=session.sequence,
            )
            session._footer_patched = True
            _logger.info(
                "late footer patch ok: card=%s msg=%s keys=%s",
                (session.card_id or "")[:12],
                (session.message_id or "?")[:12],
                sorted(footer_data.keys()),
            )
        except Exception:
            _logger.warning(
                "late footer patch failed: card=%s msg=%s",
                (session.card_id or "")[:12],
                (session.message_id or "?")[:12],
                exc_info=True,
            )

    def _prune_stale_sessions(self) -> None:
        """TTL prune. Long agent sessions must still get a sealed card + footer.

        Historical bug: age > 2*TTL force-TERMINATED + _cleanup immediately.
        Later on_completed then found no session / TERMINATED → skipped seal,
        gateway static card also fired → result card + static card both show
        data, seal footer missing.
        """
        # Always honor live config (card_ttl_sec), not just controller __init__
        try:
            self._session_ttl = self._cfg.card_duration_sec or self._session_ttl
        except Exception:
            pass
        ttl = self._session_ttl or 600
        now = time.time()
        for mid, s in self._sess_items_snapshot():
            if mid is None:
                continue
            age = now - s.created_at
            if s.is_terminal_phase:
                # Keep terminal sessions briefly so adapter suppression can
                # still see card_msg_id after a long run; clean after 3x TTL.
                if age > 3 * ttl:
                    self._cleanup(mid)
                continue
            if age <= ttl:
                continue
            last_act = getattr(s.flush, "last_update_time", 0) or 0.0
            idle = (now - last_act) if last_act else age
            # Long agent sessions MUST NOT be sealed on age alone.
            # Only seal when the card has been idle past TTL (no flush traffic).
            # Historical bug: age > 2/3*TTL force-sealed a live stream → empty
            # footer + gateway static card raced the result card.
            if idle < ttl:
                continue
            if s.state in (STREAMING, COMPLETING, CREATING) and idle < 2 * ttl:
                continue
            if age <= 2 * ttl and idle < ttl:
                continue

            _logger.warning(
                "prune: stale non-terminal session state=%s age=%.0fs idle=%.0fs "
                "card=%s msg=%s — attempting seal instead of silent terminate",
                s.state, age, idle,
                (s.card_id or "")[:12] or "-",
                (mid or "?")[:12],
            )
            # Phase-6: STREAMING 卡 idle 超时只做视觉收束，【不】打成终态。
            # 否则后续 token 只能开新卡 → 思考断裂 + 全文截断（10min 新卡问题）。
            if s.card_id and s.state == STREAMING and not s._completion_dispatched:
                _logger.warning(
                    "prune: TTL idle visual-seal only (keep STREAMING) age=%.0fs idle=%.0fs "
                    "card=%s msg=%s",
                    age, idle, (s.card_id or "")[:12], (mid or "?")[:12],
                )
                try:
                    if not s.error_message:
                        s.error_message = ""
                    s.footer.setdefault("seal_reason", "ttl_idle_visual")
                    # 仅折叠/收尾视觉，不 _dispatch_completion
                    self._fire_and_forget(
                        self._ttl_visual_seal(s), s._loop or self._get_loop(),
                    )
                except Exception:
                    _logger.debug("ttl visual seal failed", exc_info=True)
                continue
            if s.card_id and not s._completion_dispatched:
                if not s.error_message:
                    s.error_message = "Session idle past card TTL; sealing final card"
                self._apply_completion_footer(s, self._build_completion_footer(
                    s, duration=age,
                ))
                s.footer["seal_reason"] = "ttl_idle"
                s.set_state(
                    COMPLETING, source="_prune_stale_sessions",
                    reason=TerminalReason.ERROR,
                )
                self._dispatch_completion(s)
                continue
            if s.set_state(
                TERMINATED, source="_prune_stale_sessions",
                reason=TerminalReason.UNAVAILABLE, terminal=True,
            ):
                pass

    async def _ttl_visual_seal(self, session: CardSession) -> None:
        """TTL 视觉收束：折叠面板、不 close 终态。可继续收 token。"""
        try:
            if not session.card_id or not self._client:
                return
            from .card.elements import UNIFIED_PANEL_ELEMENT_ID
            state = session.unified_state
            if state is not None:
                state.finalize()
            session.sequence += 1
            # 尽力折叠 panel；失败不致命
            if UNIFIED_PANEL_ELEMENT_ID in (session.existing_elements or set()):
                panel = self._build_panel(session, state or UnifiedLinearState(), expanded=False)
                await self._client.cardkit_batch_update(
                    session.card_id,
                    [{
                        "action": "partial_update_element",
                        "params": {
                            "element_id": UNIFIED_PANEL_ELEMENT_ID,
                            "partial_element": {
                                "header": panel.get("header", {}),
                                "elements": panel.get("elements", []),
                            },
                        },
                    }],
                    sequence=session.sequence,
                )
            _logger.warning(
                "HLS: TTL visual seal done (not terminal) card=%s",
                (session.card_id or "?")[:12],
            )
        except Exception:
            _logger.warning("HLS: TTL visual seal failed", exc_info=True)

    # ── Public hook entry points ────────────────────────────────────

    def on_message_started(
        self, *, message_id: str | None, chat_id: str, anchor_id: str | None = None,
    ) -> None:
        if not self.enabled:
            return
        if not message_id:
            return
        # 目的地先行登记：即使 session 已存在/稍后被回收，迟到事件仍可解析到 chat
        self._dest_put(
            message_id, chat_id=chat_id, anchor_id=anchor_id, src="message_started",
        )
        if self._sess_get(message_id) is not None:
            return

        self._prune_stale_sessions()

        seen_sessions: set[int] = set()
        for existing_msg_id, existing_session in self._sess_items_snapshot():
            if existing_session.chat_id != chat_id:
                continue
            if existing_session.is_terminal_phase:
                continue
            if existing_msg_id == message_id:
                continue
            if id(existing_session) in seen_sessions:
                continue
            seen_sessions.add(id(existing_session))
            try:
                self.on_interrupted(
                    old_message_id=existing_msg_id,
                    new_message_id=message_id,
                    chat_id=chat_id,
                    anchor_id=anchor_id,
                )
            except Exception:
                pass

        loop = self._get_loop()
        if loop is None:
            return

        existing = self._sess_get(message_id)
        if existing is not None:
            if not existing._card_ready.is_set():
                self._fire_and_forget(self._do_create_linear_card(existing), loop)
            return

        session = CardSession(message_id, chat_id, loop)
        self._sess_put(message_id, session)
        if anchor_id and anchor_id != message_id:
            session.anchor_id = anchor_id
            self._sess_put(anchor_id, session)

        self._fire_and_forget(self._do_create_linear_card(session), loop)

    def on_thinking(self, *, message_id: str, text: str) -> bool:
        if not self.enabled:
            return False
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_thinking"):
            return False

        from .card.elements import _LOADING_HINT_ELEMENT_ID

        if not session._thinking_hint_upgraded and _LOADING_HINT_ELEMENT_ID in session.existing_elements:
            session._thinking_hint_upgraded = True
            try:
                loop = self._get_loop()
                if loop is not None and not loop.is_closed():
                    self._fire_and_forget(self._upgrade_loading_hint_to_thinking(session), loop)
            except Exception:
                pass

        self._linear_on_thinking(session, text)
        return True

    def on_reasoning(self, *, message_id: str, text: str) -> bool:
        if not self.enabled:
            return False
        if not self._cfg.show_reasoning:
            return False
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_reasoning"):
            return False

        epoch = session.create_epoch
        if session.is_stale_create(epoch):
            return False

        if session.unified_state is None:
            return False
        session.unified_state.on_reasoning_delta(text)
        self._schedule_linear_flush(session)
        return True

    def on_tool_update(
        self, *, message_id: str, tool_name: str, status: str, detail: str = "",
    ) -> bool:
        if not self.enabled:
            return False
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_tool_update"):
            return False

        epoch = session.create_epoch
        if session.is_stale_create(epoch):
            return False

        if status in ("running", "started", "tool.started"):
            session.tool_use.record_start(tool_name, detail)
        else:
            is_error = status in ("error", "failed")
            session.tool_use.record_end(
                tool_name,
                error=detail if is_error else "",
                output="" if is_error else detail,
            )

        if session.unified_state is None:
            return False
        is_new_tool = status in ("running", "started", "tool.started")
        session.unified_state.on_tool_event(is_new_tool=is_new_tool)
        self._schedule_linear_flush(session)
        return True

    def on_answer(self, *, message_id: str, text: str) -> bool:
        """Answer delta 入账。返回 True 表示内容已被卡片状态吸收。

        返回 False 时调用方（callbacks）必须继续走原始回调，否则消息被吞没。
        """
        if not self.enabled:
            return False

        if text:
            new_id = self._maybe_reactivate_for_continuation(message_id)
            if new_id is not None:
                message_id = new_id

        session = self._get_active_session(message_id)
        if session is None:
            # Phase-6: 有 card_id 的 session（含终态）继续同卡写入，避免开新卡。
            _any = self._sess_get(message_id)
            if _any is not None and _any.card_id and _any.unified_state is not None:
                session = _any
        if session is None or session.guard.should_skip("on_answer"):
            return False

        epoch = session.create_epoch
        if session.is_stale_create(epoch):
            return False

        if session._first_answer_time == 0.0:
            session._first_answer_time = time.monotonic()

        # 流式 delta：只剥推理标签。Reasoning: 整段清空规则会吞掉同 chunk 的答案尾。
        from .state.text import strip_thinking_tags_only
        answer_text = strip_thinking_tags_only(text)
        if answer_text:
            if session.unified_state is None:
                return False
            session.unified_state.on_answer_delta(answer_text)
            if session._streaming_closed and session.card_id:
                # Sealed card: flush via partial_update (anti-split continuation)
                _loop = session._loop or self._get_loop()
                if _loop is not None:
                    self._fire_and_forget(self._flush_sealed_answer(session), _loop)
            else:
                self._schedule_linear_flush(session)
            return True
        # 空文本 / 纯推理标签：未入账答案
        return False

    async def _flush_sealed_answer(self, session) -> None:
        """把后续答案写回已封卡（partial_update），避免另开一张流卡。"""
        if not session.card_id or session.unified_state is None:
            return
        state = session.unified_state
        if not state.answer_dirty and not state.answer_text:
            return
        try:
            from .card_flow import _cached_markdown_pipeline, _fallback_write_answer
            from .card.md import optimize_markdown_style, escape_markdown_asterisks, _downgrade_tables
            content = escape_markdown_asterisks(
                _downgrade_tables(optimize_markdown_style(state.answer_text or ""))
            ) or state.answer_text or " "
            content = _cached_markdown_pipeline(content)
            session.sequence += 1
            ok = await _fallback_write_answer(
                self._client, session.card_id, content,
                sequence=session.sequence,
            )
            if ok:
                state.answer_dirty = False
        except Exception:
            _logger.warning(
                "sealed answer flush failed: msg=%s",
                (session.message_id or "?")[:12],
                exc_info=True,
            )

    def _deliver_orphan_answer(
        self, message_id: str, answer: str, footer_payload: dict,
        *, error_message: str = "", extra_ids: tuple[str, ...] = (),
    ) -> bool:
        """无 session 的完成事件：结果卡直投 chat；【绝不】对 message_id 发 reply。

        ── 因果链（为什么会对着已失效的 open_message_id 发起回卡）──
        调度源头是 on_completed：session 生命周期结束后（TTL 回收 → TERMINATED、
        用户中断 → ABORTED、gateway 重启丢 session、外部任务迟到返回）仍会收到
        带答案的完成事件，此时 session 连同 anchor_id / chat_id 已不可得。旧实现
        在这种情况下把 message_id 当 reply 锚点 fire-and-forget 排定一次
        reply_card_by_id —— 但 message_id 只是生命周期登记键，不是飞书
        open_message_id：
          · /background 任务是 task_id（interceptors/gateway.py _wrap_run_background_task）
          · delegate_task 续接是合成 id <anchor>-cont-N（本文件 _reactivate_session_for_continuation）
          · 系统内部通知没有真实飞书 id（card_flow.py 建卡路径早已识别）
          · 真实 om_ id 也可能已被撤回/删除（迟到投递时点不受我们控制）
        对这些 id 发 reply，飞书必然回 99992354「not a valid open_message_id or
        not exist」—— 58 次/24h 的报错即来自这条路径。

        ── 设计：飞书 open_message_id 有效期约束如何进入投递规则 ──
        open_message_id 只在消息存活期内有效，且无可靠存活预检（查存在本身是
        TOCTOU）。所以 reply 只允许出现在锚点生命周期有人托管的时点 —— 建卡时
        （card_flow._do_create_linear_card，紧跟入站事件，UnavailableGuard 托管）。
        orphan 是迟到投递，锚点生命周期已无人托管 → 只走 chat 直发（oc_ 会话 id
        不受消息生命周期约束）。拿不到 chat 时返回 False：不建卡、不发任何请求，
        把答案交回 gateway 原文本路径（自带 chat 兜底），内容不丢。
        """
        try:
            from .state.text import strip_reasoning_tags
            content = strip_reasoning_tags(answer) or answer
            if not content.strip():
                return False
            loop = self._get_loop()
            if loop is None:
                return False

            dest = self._resolve_delivery_dest(message_id, extra_ids=extra_ids)
            chat_id = str(dest.get("chat_id") or "").strip()
            if not chat_id.startswith("oc_"):
                # W1 设计：解析不到飞书目的地 → 静默 return False 交回 gateway 文本路径。
                # bg 任务 / delegate 续接合成 id / 桌面 TUI 会话（chat_id=session id）都走
                # 这里，属设计内路径、内容不丢；只有真飞书消息（om_ id）丢失目的地才值得
                # 告警（W1 真异常面：注册表丢失飞书投递目标）。
                if str(message_id or "").startswith("om_"):
                    _logger.warning(
                        "orphan answer: no live chat for lark msg=%s dest=%s — defer to "
                        "gateway text path (no reply to a possibly dead message_id)",
                        (message_id or "?")[:12], dest or "-",
                    )
                else:
                    _logger.debug(
                        "orphan answer: non-lark dest chat=%s msg=%s — gateway text path delivers",
                        (chat_id or "-")[:16], (message_id or "?")[:12],
                    )
                return False

            async def _run() -> None:
                await self._ensure_init()
                assert self._client is not None
                from .card.special import build_gateway_card
                # Phase-6: 新卡必须可见完整正文 + 来源标记（思考在旧卡则无法带走）
                # 修 UnboundLocalError：不能对闭包变量 content 直接赋值（会遮蔽），
                # 改用新变量 full_content（2026-10-30，orphan answer 触发即崩）
                full_content = (
                    "续 · 无会话结果卡（思考过程若在更早卡片，请对照上一条）\n\n" + content
                )
                try:
                    card = build_gateway_card(full_content, category="session")
                except Exception:
                    from .card import build_cron_card
                    card = build_cron_card(full_content, status="success")
                card_id = await self._client.cardkit_create(card)
                try:
                    # 迟到投递只发 chat：不对任何 message_id 发 reply
                    # （destination registry 保证这里拿得到 chat，见 _dest_put）
                    await self._client.send_cardkit_to_chat(chat_id, card_id)
                except Exception:
                    _logger.warning(
                        "orphan answer card send failed chat=%s msg=%s",
                        (chat_id or "?")[:12], (message_id or "?")[:12],
                        exc_info=True,
                    )
                    return
                _logger.info(
                    "orphan answer delivered as chat card: chat=%s msg=%s len=%d",
                    (chat_id or "?")[:12], (message_id or "?")[:12], len(content),
                )

            self._fire_and_forget(_run(), loop)
            return True
        except Exception:
            _logger.warning("orphan answer deliver failed", exc_info=True)
            return False

    def on_aborted(self, *, message_id: str) -> None:
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None:
            return

        if session.state == COMPLETING:
            session._was_aborted = True
            return

        session._was_aborted = True
        if not session.set_state(
            ABORTED, source="on_aborted",
            reason=TerminalReason.ABORT, terminal=True,
        ):
            return
        session.flush.mark_completed()
        self._dispatch_completion(session)

    def on_interrupted(
        self, *, old_message_id: str, new_message_id: str, chat_id: str,
        anchor_id: str | None = None,
    ) -> None:
        if not self.enabled:
            return

        old_session = self._get_active_session(old_message_id)
        if old_session is not None:
            if old_session.state == COMPLETING:
                pass
            else:
                old_session._was_aborted = True
                old_session.error_message = "Interrupted by new message"

                if old_session.flush._flush_in_progress:
                    loop = self._get_loop()
                    if loop is not None:
                        async def _wait_and_abort():
                            try:
                                await asyncio.wait_for(
                                    old_session.flush.wait_for_flush(), timeout=3.0,
                                )
                            except (asyncio.TimeoutError, Exception):
                                pass
                            if old_session.state in (COMPLETING, *TERMINAL_PHASES):
                                return
                            if not old_session.set_state(
                                ABORTED, source="_wait_and_abort",
                                reason=TerminalReason.ABORT, terminal=True,
                            ):
                                return
                            old_session.flush.mark_completed()
                            self._dispatch_completion(old_session)
                        self._fire_and_forget(_wait_and_abort(), loop)
                    else:
                        if old_session.set_state(
                            ABORTED, source="on_interrupted",
                            reason=TerminalReason.ABORT, terminal=True,
                        ):
                            old_session.flush.mark_completed()
                            self._dispatch_completion(old_session)
                else:
                    if old_session.set_state(
                        ABORTED, source="on_interrupted",
                        reason=TerminalReason.ABORT, terminal=True,
                    ):
                        old_session.flush.mark_completed()
                        self._dispatch_completion(old_session)

        if self._sess_get(new_message_id) is None:
            loop = self._get_loop()
            if loop is not None:
                reply_anchor_id = anchor_id if anchor_id and anchor_id != new_message_id else None
                session = CardSession(new_message_id, chat_id, loop)
                session.anchor_id = reply_anchor_id
                self._sess_put(new_message_id, session)
                if reply_anchor_id:
                    self._sess_put(reply_anchor_id, session)
                self._fire_and_forget(self._do_create_linear_card(session), loop)
        # 中断后的新消息同样要能被迟到事件解析到 chat（session 可能先被回收）
        self._dest_put(
            new_message_id, chat_id=chat_id, anchor_id=anchor_id, src="interrupted",
        )

        with self._interrupt_map_lock:
            self._interrupt_map[old_message_id] = new_message_id
            for key, val in list(self._interrupt_map.items()):
                if val == old_message_id:
                    self._interrupt_map[key] = new_message_id
            if len(self._interrupt_map) > _INTERRUPT_MAP_MAX:
                excess = len(self._interrupt_map) - _INTERRUPT_MAP_MAX
                for old_key in list(self._interrupt_map.keys())[:excess]:
                    self._interrupt_map.pop(old_key, None)

    def on_completed(
        self, *, message_id: str | None, answer: str = "", duration: float = 0.0,
        model: str = "", tokens: dict | None = None, context: dict | None = None,
        api_calls: int = 0, history_offset: int = 0, compression_exhausted: bool = False,
        aborted: bool = False, error_message: str = "", reasoning_tokens: int = 0,
        estimated_cost_usd: float = 0.0, cost_status: str = "unknown",
    ) -> bool:
        """完成事件: 收集 footer 数据 (duration/model/tokens/context) -> COMPLETING -> 封卡。
        三层查找: continuation_map -> direct session -> interrupt_map。
        """
        if not self.enabled:
            return False
        if not message_id:
            return False

        cont_id = self._pop_continuation_id(message_id)
        if cont_id is not None:
            message_id = cont_id

        direct_session = self._sess_get(message_id)
        # Always compute footer first — long-session prune may have sealed early
        footer_payload = self._build_completion_footer(
            direct_session,
            duration=duration,
            model=model,
            tokens=tokens,
            context=context,
            api_calls=api_calls,
            history_offset=history_offset,
            compression_exhausted=compression_exhausted,
            reasoning_tokens=reasoning_tokens,
            estimated_cost_usd=estimated_cost_usd,
            cost_status=cost_status,
        )
        if direct_session is not None and direct_session.state in (COMPLETING, COMPLETED):
            # Race: prune/TTL seal may already be in flight. Merge real footer
            # metadata and try a late footer patch; do NOT drop the completion data.
            if answer and direct_session.text is not None:
                try:
                    direct_session.text.on_deliver(answer)
                except Exception:
                    pass
            if answer and direct_session.unified_state is not None:
                try:
                    clean_answer = strip_reasoning_tags(answer)
                    if clean_answer and not direct_session.unified_state.answer_text:
                        direct_session.unified_state.on_answer_delta(clean_answer)
                        direct_session.unified_state.answer_dirty = True
                except Exception:
                    pass
            if error_message:
                direct_session.error_message = error_message
            self._apply_completion_footer(direct_session, footer_payload)
            if direct_session.state == COMPLETED and direct_session.card_id:
                _loop = direct_session._loop or self._get_loop()
                if _loop is not None:
                    self._fire_and_forget(
                        self._late_footer_patch(direct_session),
                        _loop,
                    )
            return True

        session = self._get_active_session(message_id)
        if session is None:
            with self._interrupt_map_lock:
                redirected_id = self._interrupt_map.pop(message_id, None)
            if redirected_id is not None:
                redir_session = self._sess_get(redirected_id)
                if redir_session is not None and redir_session.state in (COMPLETING, COMPLETED):
                    self._apply_completion_footer(redir_session, footer_payload)
                    if redir_session.state == COMPLETED and redir_session.card_id:
                        _loop = redir_session._loop or self._get_loop()
                        if _loop is not None:
                            self._fire_and_forget(
                                self._late_footer_patch(redir_session),
                                _loop,
                            )
                    return True
                session = self._get_active_session(redirected_id)
            if session is None:
                # Phase-2: external-task / late return with a real answer but no
                # live session — deliver a sealed result card instead of letting
                # the adapter turn it into a static text card.
                if answer:
                    return self._deliver_orphan_answer(
                        message_id, answer, footer_payload,
                        error_message=error_message,
                        extra_ids=(redirected_id,) if redirected_id else (),
                    )
                return False
            message_id = redirected_id or message_id

        if session.state in (CREATION_FAILED, TERMINATED):
            # Long-session TTL / unavailable path: still try to seal a live card
            # so footer + close_streaming run. TERMINATED→COMPLETING is illegal,
            # so dispatch completion without forcing COMPLETING.
            self._apply_completion_footer(session, footer_payload)
            if session.card_id and not session._completion_dispatched:
                _logger.info(
                    "on_completed: late seal for terminal session state=%s card=%s msg=%s",
                    session.state,
                    (session.card_id or "")[:12],
                    (message_id or "?")[:12],
                )
                if not session.error_message and session.state == TERMINATED:
                    session.error_message = session.error_message or ""
                self._dispatch_completion(session)
                return True
            if session.state == CREATION_FAILED or not session.card_id:
                self._cleanup(message_id)
                return False

        if answer:
            session.text.on_deliver(answer)
            if session.linear and session.unified_state is not None:
                clean_answer = strip_reasoning_tags(answer)
                if clean_answer:
                    _existing = session.unified_state.answer_text
                    _existing_len = len(_existing)
                    _clean_len = len(clean_answer)
                    if _existing_len == 0:
                        session.unified_state.on_answer_delta(clean_answer)
                    elif _clean_len > _existing_len and clean_answer[:_existing_len] == _existing:
                        _diff = clean_answer[_existing_len:]
                        if _diff:
                            session.unified_state.on_answer_delta(_diff)
                    elif _clean_len > _existing_len and clean_answer[:_existing_len] != _existing:
                        session.unified_state.answer_text = clean_answer
                        session.unified_state.answer_dirty = True

        if error_message:
            session.error_message = error_message
        if aborted:
            session._was_aborted = True

        self._apply_completion_footer(session, footer_payload)

        session.set_state(COMPLETING, source="on_completed")
        self._dispatch_completion(session)
        return True

    def defer_background_review(
        self, *, message_id: str, text: str, sender: Callable[[str], Any],
    ) -> bool:
        """后台审查: 延迟发送的审查内容，写入 unified_state 或 deferred 列表。"""
        if not self.enabled or not text or not callable(sender):
            return False
        session = self._get_active_session(message_id)
        if session is None:
            return False

        if session.linear and session.unified_state:
            session.unified_state.on_background_review(text)
            self._schedule_linear_flush(session)
            return True

        with session.deferred_background_review_lock:
            if session.deferred_background_review_closed:
                return False
            session.deferred_background_reviews.append((text, sender))
        return True

    def _flush_deferred_background_reviews(self, session: CardSession) -> None:
        lock = getattr(session, "deferred_background_review_lock", None)
        reviews = getattr(session, "deferred_background_reviews", None)
        if lock is None or reviews is None:
            return
        with lock:
            session.deferred_background_review_closed = True
            pending = list(reviews)
            reviews.clear()
        for text, sender in pending:
            try:
                sender(text)
            except Exception:
                pass

    # ── Completion paths (delegate to card_flow) ─────────────────

    def _dispatch_completion(self, session: CardSession) -> None:
        """分发封卡: 通过 fire_and_forget 异步执行 _complete_with_fallback。"""
        if session._completion_dispatched:
            return
        session._completion_dispatched = True
        self._fire_and_forget(self._complete_with_fallback(session), session._loop)

    async def _complete_with_fallback(self, session: CardSession) -> None:
        """封卡 + 文本兜底: _complete_card_flow 失败时发送纯文本回复。
        ⚠️ fallback_text 在调用前快照 — 防止 _reset_session_state 清除数据。
        """
        # Snapshot fallback text before _complete_card_flow potentially releases it
        _fallback_text = ""
        if session.error_message:
            _fallback_text = session.error_message
        elif session.unified_state and session.unified_state.answer_text:
            _fallback_text = session.unified_state.answer_text
        elif session.text and session.text.display_text:
            _fallback_text = session.text.display_text

        try:
            result = await self._complete_card_flow(session)
            if not result:
                await self._send_text_fallback(session, fallback_text=_fallback_text)
        except Exception:
            _logger.warning(
                "linear complete with fallback failed: msg=%s",
                (session.message_id or "?")[:12],
                exc_info=True,
            )
            await self._send_text_fallback(session, fallback_text=_fallback_text)

    async def merge_text_into_card(
        self, session: CardSession, text: str, *, label: str = "",
    ) -> bool:
        """并入迟到/Recovered 正文到已有卡片。True=已上卡，无需再发文本。

        铁律：并入或单独发出，禁止静默丢弃。失败必须让调用方走文本。
        """
        if not session or not session.card_id or not text or not text.strip():
            return False
        if self._client is None:
            return False
        body = text.strip()
        content = f"**{label}**\n\n{body}" if label else body
        if len(content.encode("utf-8")) > 8000:
            content = content.encode("utf-8")[:8000].decode("utf-8", "ignore") + "\n\n…（原文过长已截断）"
        try:
            from .card.elements import ANSWER_ELEMENT_ID
            session.sequence += 1
            elem = {"tag": "markdown", "content": content}
            if ANSWER_ELEMENT_ID in (session.existing_elements or set()):
                actions = [{
                    "action": "add_elements",
                    "params": {
                        "type": "insert_after",
                        "target_element_id": ANSWER_ELEMENT_ID,
                        "elements": [elem],
                    },
                }]
            else:
                actions = [{"action": "add_elements", "params": {"elements": [elem]}}]
            await self._client.cardkit_batch_update(
                session.card_id, actions, sequence=session.sequence,
            )
            _logger.warning(
                "HLS: merged late text into card card=%s len=%d label=%s",
                (session.card_id or "?")[:12], len(content), label or "-",
            )
            return True
        except Exception as e:
            _logger.warning("HLS: merge_text_into_card failed (caller must text-send): %s", e)
            return False

    async def _send_text_fallback(self, session: CardSession, *, fallback_text: str = "") -> None:
        """文本兜底: 卡片不可用时发送纯文本。限制 4000 字，会做 markdown 优化。

        与 _deliver_orphan_answer 同一条投递规则（飞书 open_message_id 只在消息
        存活期内有效）：reply 只对存活锚点发起；锚点非法/已知失效时改投 chat，
        不再对死 message_id 发起 reply（99992354）。
        """
        if not self._client:
            return
        try:
            # 优先使用调用方传入的 fallback_text（在 _reset_session_state 前快照的）
            # 其次从 session 读取（用于 _complete_with_fallback 以外的调用路径）
            text = fallback_text or session.error_message or (session.text.display_text if session.text else "") or ""
            if not text.strip():
                return
            # 限制长度避免过长
            if len(text) > 4000:
                text = text[:4000] + "..."
            from .card.md import optimize_markdown_style
            content = optimize_markdown_style(text) or text
            reply_id = session.anchor_id or session.message_id
            chat_id = str(session.chat_id or "")
            use_reply = (
                str(reply_id or "").startswith("om_")
                and not is_unavailable(reply_id)
            )
            if use_reply:
                try:
                    await self._client.reply_text(reply_id, content)
                except FeishuAPIError as e:
                    # 锚点死了（99992354/撤回/删除）：记账后降级 chat，内容不丢
                    if not (
                        is_terminal_api_code(e.code)
                        and chat_id.startswith("oc_")
                    ):
                        raise
                    mark_unavailable(reply_id, e.code, "_send_text_fallback")
                    _logger.warning(
                        "text fallback anchor %r dead (code=%s); degrading to chat %s",
                        reply_id, e.code, chat_id[:12],
                    )
                    await self._client.send_text_to_chat(chat_id, content)
            elif chat_id.startswith("oc_"):
                await self._client.send_text_to_chat(chat_id, content)
            else:
                _logger.warning(
                    "text fallback dropped: no live anchor/chat for msg=%s",
                    (session.message_id or "?")[:12],
                )
                return
            _logger.info(
                "text fallback sent: msg=%s len=%d",
                (session.message_id or "?")[:12],
                len(content),
            )
        except Exception:
            _logger.exception('send_text_fallback failed')

    # ── card_flow methods are inherited from UnifiedControllerMixin ──
    # _do_create_linear_card, _schedule_linear_flush, _do_unified_flush,
    # _upgrade_loading_hint_to_thinking, _linear_on_thinking,
    # _finalize_card, _complete_card_flow are all implemented in card_flow.py

    async def _do_cron_deliver(
        self,
        chat_id: str,
        content: str,
        *,
        job_name: str = "",
        job_id: str = "",
        status: str = "success",
        schedule: dict | None = None,
        failure_streak: int = 0,
        last_error: str = "",
    ) -> None:
        """Cron 投递 — 发送卡片到指定 chat。新参数全部有默认值，向后兼容。"""
        from .card import build_cron_card
        _logger.info("cron _do_cron_deliver: chat=%s content_len=%d job=%s status=%s", chat_id[:12], len(content), job_name, status)
        await self._ensure_init()
        assert self._client is not None
        card = build_cron_card(
            content,
            job_name=job_name,
            status=status,
            job_id=job_id,
            schedule=schedule,
            failure_streak=failure_streak,
            last_error=last_error,
        )
        await self._client.send_card_to_chat(chat_id, card)

    async def _do_gateway_deliver(
        self,
        chat_id: str,
        content: str,
        *,
        category: str = "",
    ) -> tuple[str | None, str | None]:
        """Send a gateway-internal message as a card."""
        # Phase-4: 230002 等终态错误按 chat 降噪，避免 cron 刷屏
        _terminal = getattr(self, "_gateway_deliver_terminal", None)
        if _terminal is None:
            _terminal = self._gateway_deliver_terminal = {}
        now = time.time()
        last = _terminal.get(chat_id)
        if last and now - last < 600:
            return None, None
        try:
            from .card import build_gateway_card
            await self._ensure_init()
            assert self._client is not None
            card = build_gateway_card(content, category=category)
            card_msg_id = await self._client.send_card_to_chat(chat_id, card)
            _terminal.pop(chat_id, None)
            _logger.info(
                "gateway card delivered: chat=%s category=%s card_msg_id=%s content_len=%d",
                chat_id[:12], category or "system",
                card_msg_id[:12] if card_msg_id else None, len(content),
            )
            return card_msg_id, None
        except Exception as e:
            code = getattr(e, "code", None)
            msg = str(e)
            # 230002 Bot not in chat / 1000023 消息不存在：终态，10 分钟内不再打全栈
            if code == 230002 or "can NOT be out of the chat" in msg:
                _terminal[chat_id] = now
                _logger.warning(
                    "gateway card delivery blocked chat=%s code=%s (mute 10m) %s",
                    (chat_id or "?")[:12], code, msg[:120],
                )
                return None, None
            _logger.warning("gateway card delivery failed code=%s chat=%s: %s",
                            code, (chat_id or "?")[:12], msg[:200], exc_info=True)
            return None, None

    async def _do_gateway_card_update(
        self,
        *,
        chat_id: str,
        card_msg_id: str,
        card_id: str | None = None,
        content: str,
        category: str = "",
    ) -> bool:
        """Update a gateway card's content (called from edit_message interception)."""
        try:
            from .card import build_gateway_card
            await self._ensure_init()
            assert self._client is not None
            card = build_gateway_card(content, category=category)
            if card_id:
                await self._client.cardkit_update(card_id, card)
            else:
                await self._client.update_card(card_msg_id, card)
            return True
        except Exception:
            return False

    async def on_cron_deliver_async(
        self,
        *,
        chat_id: str,
        content: str,
        loop: asyncio.AbstractEventLoop,
        category: str = "",
        job_name: str = "",
        job_id: str = "",
        status: str = "success",
        schedule: dict | None = None,
        failure_streak: int = 0,
        last_error: str = "",
    ) -> bool:
        if not self.enabled or not content or not chat_id:
            return False
        try:
            await self._do_cron_deliver(
                chat_id,
                content,
                job_name=job_name,
                job_id=job_id,
                status=status,
                schedule=schedule,
                failure_streak=failure_streak,
                last_error=last_error,
            )
            return True
        except Exception:
            return False


# ── Singleton ───────────────────────────────────────────────────────

_controller: StreamCardController | None = None


def get_controller() -> StreamCardController:
    """模块级单例工厂 — 全局唯一 StreamCardController 实例。"""
    global _controller
    if _controller is None:
        _controller = StreamCardController()
    return _controller
