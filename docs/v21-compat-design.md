# lark-hls-v2 v2.1 兼容设计 — 双路自适应（Olympus / Legacy）

> 2026-12-08 · 目标：Hermes v1.0.0「Olympus」（upstream 2e0157dd）与 v0.23.x 同仓共存。
> 决策依据全部来自 v1.0.0 实树侦察（plugins/AGENTS.md、plugins_dispatch.py、plugin_api.json、plugin-catalog/feishu.yaml）。

---

## 0. 新规则的四条铁律（v1.0.0，来自 plugins/AGENTS.md）

1. **插件永不碰核心**：禁改 `run_agent.py`、`gateway/run.py`、`hermes_cli/main.py` 等；只准走 **ABC / hooks / `ctx`** 面。
2. **内部旧导入路径已移除**：PR #102117 的临时兼容层 2026-09-14 后删掉，旧路径直接 **ImportError**——v2.0.9 的补丁面在 1.0.0 上不是「碎」，是「非法」。
3. **导入白名单**：`hermes_cli/data/plugin_api.json`（`module` 放行整个非下划线命名空间，`module:Name` 放行单名），
   `hermes plugins validate` 静态稽核（`plugin_validate_private_imports.py`），boundary lint CI 强制。
4. **兼容=行为契约**（additive）：hook payload 只增关键字字段（签名内省分发）；`PluginContext` 方法只增不删不改名。
   → 按钩子面写的东西跨 minor 稳定，按私有补丁写的东西每版必碎。

**已确认的利好**：`pre_gateway_dispatch` 仍在 hook 注册表（我们 plugin.yaml 的 provides_hooks 契约延续）；
**`on_stream_delta` / `on_stream_start` / `on_stream_end` 存在** —— 逐 token 流式卡片可纯钩子实现，无需重写平台适配器；
`pre/post_approval_request`（审批/澄清卡）、`on_human_input_request/resolved`、`on_tool_start`、`on_interim_message`、
`on_session_prompt(_settled)`、`pre/post_llm_call`、`pre/post_auxiliary_call` 全在册。

---

## 1. 探针矩阵（HermesCompat v2.1）

| 探针 | 判据 | 含义 |
|---|---|---|
| `layout_class` | `hermes_cli.data.plugin_api.json` 可读且 `plugins_context.PluginContext` 含 `redact_text` → `olympus`；否则 `legacy` | 总开关 |
| `has_old_internal_paths` | 受控 try-import 旧内部模块名（ImportError → False） | Path O 可用性 |
| `has_stream_hooks` | hook 注册表含 `on_stream_delta` | 流式颗粒度 |
| `has_gateway_dispatch_hook` | 注册表含 `pre_gateway_dispatch` | 网关分发面 |
| `has_approval_hooks` | 含 `pre_approval_request` | 澄清/审批卡面 |
| 既有五件（GatewayRunner/AIAgent/FeishuAdapter/CronScheduler/create_adapter_hook） | 不变 | Path O 补丁落点 |

**择道规则**：逐面 dispatch——新钩子面优先（N），探针缺位且旧补丁落点在（O），两者皆缺 → 文本路径（现行为）。
两路都不许抛异常打断主流程（沿用 v2.0.9 优雅降级纪律）。

---

## 2. 双路策略映射表

| 旧设计补丁面 | 职责 | Path N（olympus，官方面） | Path O（legacy，≤0.23.6） |
|---|---|---|---|
| `interceptors/callbacks.py`（AIAgent 流/思考/工具包装） | 逐 token 增量、思考、工具事件 | `on_stream_delta`/`on_stream_end` + `on_tool_start` + `pre/post_llm_call` | 原补丁不动 |
| `interceptors/hooks.py`（消息生命周期） | 卡片创建/定稿、续写、吞没修复 | `on_session_prompt`/`on_session_prompt_settled`/`on_interim_message`/`on_session_open/finalize` | 原 hook（`pre_gateway_dispatch` 两路通用） |
| `interceptors/gateway.py`（GatewayRunner 包装 + cron 投递） | 网关分发、定时卡片 | `pre_gateway_dispatch` + `on_session_prompt`（cron 载荷） | 原补丁不动 |
| `interceptors/adapter.py`（FeishuAdapter 发/编/表情/澄清） | 卡片 ops | **本仓 `feishu/client.py` 直发**（lark-oapi 是我们的依赖，非核心）；澄清卡走 `pre/post_approval_request` + `on_human_input_request/resolved` | 原补丁不动 |
| `interceptors/__init__.py`（补丁编排） | 探针+应用 | 双路 dispatcher（§1） | 同左 |

**不属于路径选择、两路同保的行为契约**（全在 card_flow/state/flush/，是本仓自有代码）：
卡片流 create→flush→seal · 空卡 fallback · continuation 同卡追加 · 吞没修复 · orphan 分级（仅 `om_` 前缀 WARN）· flush 节流。

---

## 3. 导入合规计划

1. 全仓 import 对 `hermes_cli/data/plugin_api.json` 静态对账（列出每个 hermes_* 导入 → 白名单命中/需改写）。
2. 改写策略：白名单内直用；能力用 `ctx` 方法；确无接缝 → 先按官方规矩提「generic seam PR」或降级，**不走私有路径**。
3. **回归门禁加一关**：`hermes plugins validate` 全绿（挂进 `docs/phase2_regression.py` 的跑前检查或并列脚本）。

---

## 4. 实施阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0（h2 试点随行）** | 探针矩阵 + dispatcher + 导入安全（ImportError 不炸、按 layout_class 降级） | 1.0.0 上插件加载无错、文本路径通；0.23.6 回归 57 全绿 |
| **P1** | Path N 事件捕获接线（session/tool/interim/approval 钩子 → 现有 card_flow 状态机） | 卡片功能级可用（消息粒度），validate 绿 |
| **P2** | `on_stream_delta` 流式接线（逐 token flush） | 打字机体验对齐 v2.0.9；h2 飞书实测 |
| **P3** | Path O 冻结退役（舰队全 ≥1.0.0 后） | 双路折叠为 N |

## 5. 风险与参照

- **hook payload 形状**：文档只承诺「关键字字段只增」，具体字段名以运行时内省为准——P0 落一个 payload 形状探针（debug 日志一次/形状）。
- **参照实现**：目录插件 `feishu-card2`（HateYouLittle，平台适配器路线的 typewriter streaming）与官方 `feishu` v2.0.0
  （`hermes-official-plugins@e4bebe24`，requires≥0.23.4）——后者是平台本体，前者证明流式卡片的社区正路。
- **平台冲突纪律**：我们不注册第二飞书平台（token-lock），卡片发送继续走本仓 client 直发——不与官方 feishu 插件争 adapter 席位。
- **回归**：`python3 docs/phase2_regression.py`（57 用例，双路都要绿）；1.0.0 冒烟=h2 试点清单。

## 6. 今日随行修复（并入 P0 提交）

- orphan 分级两行（仅 `om_` 前缀丢目的地 WARN，其余 DEBUG）——已在 main（ce375d4）。
- 启动告警分级：CRITICAL 判据=双缺或 GatewayRunner 缺失；hook 覆盖时功能等价降 info——已在 main（d916c82）。
