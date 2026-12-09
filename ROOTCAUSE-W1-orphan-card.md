# ROOTCAUSE-W1 · orphan answer card 回卡 99992354（24h × 58）根因报告

> 工单：W1 根因工单 —— `FeishuAPIError: reply_card_by_id: code=99992354, msg=The request
> you send is not a valid {open_message_id} or not exist`，日志语境行
> `lark_hls_v2: orphan answer card reply failed msg=[...]`。
>
> 仓库：`/home/ubuntu/workspace/lark-hls-v2`（按本单铁条 6，只改本仓）
> 基线：`69ea975`（工单下发时 HEAD）→ 修复后 `5ad0601`

---

## 0. TL;DR

**为什么会对着已失效的 open_message_id 发起回卡**：`on_completed`（调度源头）在 **session
生命周期已经结束** 之后仍会收到带答案的完成事件（TTL 回收 → `TERMINATED`、用户中断 →
`ABORTED`、gateway 重启丢内存 session、/background 任务迟到返回）。此时承载投递目标
（`chat_id` / `anchor_id`）的 `CardSession` 已被回收/删除，代码手里只剩 `message_id`，
于是 `_deliver_orphan_answer` **把 `message_id` 当 reply 锚点**去调 `reply_card_by_id`。
但 `message_id` 只是插件内部的生命周期登记键：bg 任务是 `task_id`、delegate_task 续接是
合成 id `<anchor>-cont-N`、系统内部通知根本没有飞书 id；真实 `om_` id 迟到时也可能已被
撤回/删除。飞书对这些 id 一律回 **99992354「not a valid open_message_id or not exist」**。
更糟：99992354 当时不在消息终态码表里，死 id 从不记账，每个迟到事件都重新对同一个死 id
发起一次 reply（放大器），且失败后答案内容直接丢（gateway 已被抑制文本投递）。

**修复**（治本 = 发起点 + 生命周期；兜底 = guard，分工见 §4）：
1. **生命周期**：`chat_id/anchor_id` 从「只活在 session 上」改为登记进 `_dest_map`
   注册表（比 session 长命）——`05d70d8`；
2. **发起点**：`_deliver_orphan_answer` 先解析目的地，**只用 `send_cardkit_to_chat`
   投 chat，函数体内不再存在任何对 `message_id` 的 reply 调用**；解析不到目的地就返回
   `False` 把答案交回 gateway 原文本路径 —— `d83f2b3`；
3. **兜底**：99992354 计入消息终态码 + 死锚点 reply 降级 chat（建卡路径）—— `11ecfe0`；
4. **同根因第二发起点**：文本兜底 `_send_text_fallback` 同规则 —— `be0da0b`；
5. 回归用例 W1.x 锁死行为 —— `5ad0601`。

---

## 1. 前提验证（铁条 2 / 3 / 4）

### 1.1 工单引用的文件/函数是否还存在（铁条 2）

| 工单引用 | 核实结果 |
|---|---|
| `orphan answer card reply failed msg=[...]` | ✅ 存在，修复前 `controller.py:812`（`69ea975`），与工单日志行逐字一致 |
| `_deliver_orphan_answer` | ✅ 存在，修复前 `controller.py:776` |
| `reply_card_by_id`（`feishu/client.py`） | ✅ 存在，`feishu/client.py:429`（调用点修复前 `controller.py:809`） |
| errors.log 样本 | ⚠️ **本环境不可达**，见 §1.3 |

`git log --oneline -10`（工单下发时）：

```
69ea975 fix(hls): GatewayRunner 解析加 import fallback（0.21.x 加载时序）
2fd4e44 fix(hls): 修 UnboundLocalError + 99992354 锚点防御 + sender 提取链（on_ union 支持）
8f5e4d5 fix(hls): phase-6 测试 ROOT 探测 + CONTENT_DENSITY 默认值
1daedb2 fix(hls): phase-6 单卡生命周期——TTL 视觉 seal，同卡续写优先
e86cd5c fix(hls): 正文不丢——并入卡片，失败则单独发出
8659a94 docs(hls): phase-5 对 0.21.6 完整卡片审计
4feb049 fix(hls): vendor PyYAML，摆脱 tools 环境清包
09f63ba fix(hls): register() 快速返回，apply_patches 后台化
4dc8340 fix(hls): phase-4 identity/230002/可观测/late drain
adf855b docs(hls): phase-3 运行时深度审计
```

结论：前提成立，继续。

### 1.2 是否上游已修（铁条 3）

`2fd4e44` 已经修过 **建卡路径** 的 99992354 三层防御（锚点非 `om_` 判无效 → chat 直发 →
两者皆无则跳过卡片），证据 `card_flow.py:287-318`（现行行号 289-344）：

```
289: reply_to = session.anchor_id or session.message_id
292: if reply_to and is_unavailable(reply_to):            # ← 本次新增（见 §4）
302:     "anchor %r is not a Feishu message id; send card to chat %s instead"
321: card_msg_id = await self._client.reply_card_by_id(reply_to, card_id)
```

**但 orphan 路径（`controller.py:_deliver_orphan_answer`）没有被同一补丁覆盖**，仍然是
「拿 message_id 当 reply 目标；失败则记录并放弃」（`69ea975:controller.py:806-807`）。
工单的 58 次失败全部出自这条路径（日志行 `orphan answer card reply failed` 是该路径独有）。
→ **该路径未被上游修复，属本单范围**，动手。

### 1.3 样本日志不可达（反绕圈：2 次失败即记档跳过）

- 尝试 1：`/home/ubuntu/.hermes/logs/errors.log` → 该目录在本工作区不存在（`/home/ubuntu/.hermes` 为空）；
- 尝试 2：宿主挂载 `/opt/host/home/ubuntu/.hermes/logs/` → 不存在。

样本日志在「容器内」，而铁条 6 禁止碰 h0/h1/h2 目录与任何容器，故**记档跳过**，改以
①工单引用的日志行（与 `69ea975:controller.py:812` 逐字吻合）+ ②代码级可证事实作为因果链证据。
id 的具体形态分布（`task_id` / `-cont-` / 非法 id）需在运行侧按下文 §5.3 的 grep 一次性确认。

### 1.4 反绕圈与验证工具记录

- grep 每个目标 ≤ 2 次，其余直接读文件；
- 本沙箱 `python3` 不在 PATH，回归用 `/opt/host/usr/bin/python3.14` **只读**执行
  （`PYTHONDONTWRITEBYTECODE=1 HOME=/tmp/opencode`，不写运行侧、不碰容器）；
- 主工作区存在**他人未提交 WIP**（见 §7.3），我未触碰；因此回归在基于 HEAD 的干净
  worktree `/tmp/opencode/w1-fixed` 内执行（基线 worktree：`/tmp/opencode/w1-base`）。

---

## 2. 因果链（每一环带 file:line）

> 行号除标注 `69ea975:`（修复前）外，均为修复后 `5ad0601` 树。

### 环 0 · 完成事件从哪里来

飞书消息处理结束时，gateway 包装层把结果回调进插件钩子：
`interceptors/gateway.py:546`（正常路径）/ `:458`（中断子消息）/ `:736`（/background 任务）
→ `interceptors/hooks.py:218 on_message_completed` → `interceptors/hooks.py:238 ctrl.on_completed(...)`
→ `controller.py:1053 def on_completed`。

### 环 1 · 调度源头：session 生命周期结束后仍会收到带答案的完成事件

三条真实时序：

1. **TTL 回收（最主要）**：`controller.py:552 _prune_stale_sessions` 对 idle 超 TTL 的
   非流式 session 直接 `set_state(TERMINATED, source="_prune_stale_sessions", ...)`
   （`controller.py:631-634`，TTL 默认 600s：`config/defaults.py:40 CARD_TTL_SEC`），
   session 对象留在表里但已终态。长任务/长思考的完成事件随后到达。
2. **中断 / abort**：`on_interrupted`（`controller.py:978`）把旧消息打成 `ABORTED`；
   旧 run 的完成事件仍可能带答案回来。
3. **进程内 session 丢失**：gateway 重启丢内存 session（`docs/phase3-runtime-audit.md:101`
   「CardSession 纯内存：gateway 重启丢 session（已知，靠 orphan/静态路径兜底）」），
   `_cleanup` 删除 session（`controller.py:397`）同理。

于是 `on_completed` 的三层查找全部落空或命中终态：
`controller.py:202-205 _get_active_session` **把终态 session 一律当不存在**
（`if session is None or session.is_terminal_phase: return None`）；
`direct_session` 分支只认 `COMPLETING/COMPLETED`（`controller.py:1087`）；
interrupt_map 重定向也救不回来 → 落到 `controller.py:1131-1142`：

```
1131:            if session is None:
1136:                if answer:
1137:                    return self._deliver_orphan_answer(
1138:                        message_id, answer, footer_payload,
1139:                        error_message=error_message,
1140:                        extra_ids=(redirected_id,) if redirected_id else (),
```

（`extra_ids` 是本次新增；修复前此处只传 `message_id`。）

### 环 2 · 旧实现如何排定这次 reply（修复前 `69ea975:controller.py`）

```
776: def _deliver_orphan_answer(self, message_id, answer, footer_payload, *, error_message="")
806: # 无 reply anchor 时投到会话不可行；gateway 文本路径会带 chat。
807: # 退化：尝试以 message_id 为 reply 目标；失败则记录并放弃。
809:     await self._client.reply_card_by_id(message_id, card_id)     ← ★ 发起点
810: except Exception:
812:     _logger.warning("orphan answer card reply failed msg=%s", ...) ← ★ 工单日志行
816:     return                                                        ← 放弃（内容丢失）
822: self._fire_and_forget(_run(), loop)
823: return True
```

即：**在「完成」这个时点**，fire-and-forget 排定一次 `reply_card_by_id(message_id, card_id)`。
reply 目标是否存活由飞书在执行时裁决，插件侧既不校验也不拥有该 id 的生命周期。

两个次生伤害：
- **内容丢失**：`_deliver_orphan_answer` 无条件 `return True`（:823）→ `on_message_completed`
  返回 True → `interceptors/gateway.py:571 result["already_sent"] = True` → gateway 抑制
  原文本投递。而 `_run` 内 reply 失败只 `return`（:816）→ **答案既没上卡也没走文本**。
- **卡片泄漏**：`cardkit_create` 成功（:805）但卡片没投出去，CardKit 侧留下一张孤卡。

### 环 3 · 为什么 `message_id` 不是（或不再是）有效 open_message_id

`message_id` 是插件的生命周期登记键，不是飞书消息 id：

| 来源 | 证据 | 是 om_ 吗 |
|---|---|---|
| 普通消息 | `interceptors/gateway.py:101 mid = event.message_id`、`:102 anchor_id = self._reply_anchor_for_event(event)`（**两者并存，说明 message_id ≠ reply 锚点**） | 有时是 |
| /background 任务 | `interceptors/gateway.py:668 "message_id": task_id`、`:687 on_message_started(message_id=task_id, chat_id=chat_id, anchor_id=None)`、`:737 message_id=task_id` | ❌ task_id |
| delegate_task 续接 | `controller.py:289 new_message_id = f"{anchor_id}-cont-{seq}"`（合成 id，真锚点另存 `session.anchor_id`） | ❌ 合成 id |
| 系统内部通知 `[IMPORTANT]…` | `card_flow.py:290-305`（2fd4e44 注释：无真实飞书 om_ id） | ❌ 无 id |

即使 `message_id` 恰好是真实 `om_` id，**迟到投递时点也不受我们控制**（环 1 的三种时序都
发生在原消息之后很久），此时消息可能已被撤回/删除；飞书对「非法 id」和「不存在的消息」
统一回 99992354（`not a valid open_message_id or not exist`）。飞书不提供可靠的存活预检
（查存在本身也是 TOCTOU）。

### 环 4 · 放大器：死 id 从不记账

`feishu/guard.py` 维护「消息已死」缓存（`mark_unavailable` / `is_unavailable`），
但修复前 `_TERMINAL_MESSAGE_CODES = {231003, 1000023, 230011}`（`69ea975:feishu/guard.py:35-40`）
**不含 99992354** → `is_terminal_api_code(99992354)` 为 False → 失败既不进缓存也不终止 pipeline；
且 orphan 路径根本**没有 session**，也就没有 `UnavailableGuard` 托管锚点
（guard 只在 session 构造时创建：`state/session.py:145-149`，watch 的还是 `message_id`）。
结果：同一个死 id 每来一次迟到事件就重新被 reply 一次 —— 这正是 58 次/24h 的成因。

### 环 5 · 设计层必然性：投递目标的生命周期比 session 短

`chat_id` / `anchor_id` 只在 `on_message_started`（`controller.py:673-700`）写进
`CardSession`；session 会被 TTL 打终态（`controller.py:631`）、被 `_cleanup` 删除
（`controller.py:397`）。orphan 路径被触发的前提恰恰是「session 没了」——
**目标信息和它的唯一载体一起消失**，代码只剩 `message_id` 可用，误用为 reply 锚点是
结构性必然，不是某一行手滑。

**一句话因果链**：
`on_completed` 在 session 生命周期结束后仍收到答案（环 1）→ orphan 路径被排定一次
「完成时点的 reply」（环 2）→ 目标只能拿 `message_id` 顶替（环 5），而它不是/不再是有效
open_message_id（环 3）→ 99992354 → 失败不记账（环 4）→ 反复发生、且答案丢失。

---

## 3. 设计原则：飞书 open_message_id 有效期约束如何进入设计

> open_message_id 只在消息存活期内有效，无可靠预检；因此 **reply-by-id 只允许出现在
> 锚点生命周期有人托管的时点**，任何「迟到投递」只走 chat（`oc_` 会话 id 不受消息
> 生命周期约束），拿不到 chat 就交回 gateway 文本路径（自带 chat），**绝不 reply**。

| 时点 | 锚点生命周期谁托管 | 允许的通道 |
|---|---|---|
| 建卡（紧跟入站事件） | session + `UnavailableGuard`（`card_flow.py:287-344`） | reply 锚点（`om_` 且未在不可用缓存）→ 失败降级 chat |
| 流式更新 / 封卡 | 只碰 `card_id`（CardKit，与消息 id 无关） | cardkit_update 等 |
| **迟到/孤儿投递** | **无人托管（session 已亡）** | **只 chat 直发；无 chat → 返回 False 走文本路径** |

---

## 4. 修复设计与分工（治本 vs 兜底）

| commit | 文件 | 角色 | 内容 |
|---|---|---|---|
| `05d70d8` | `controller.py` | **治本①·生命周期** | `_dest_map` 投递目的地注册表：`on_message_started`（`controller.py:681`）/ `on_interrupted`（`:1039`）/ 续接建会话（`:303`）登记 `message_id → {chat_id, anchor_id}`（TTL 24h + 上限 512）；`_resolve_delivery_dest`（`:368`）供迟到事件解析目的地（注册表 → 存活 session 回退）。纯簿记，不改投递行为。 |
| `d83f2b3` | `controller.py` | **治本②·发起点** | `_deliver_orphan_answer`（`:873`）重写：先解析目的地（`extra_ids` 支持中断重定向 id）；`oc_` chat 可用 → `send_cardkit_to_chat` 直投；否则 `return False`（不建卡、不发请求、答案交回 gateway 文本路径）。**函数体内不存在任何 reply 调用**（发起点证据 §5.1）。 |
| `11ecfe0` | `feishu/guard.py`、`feishu/client.py`、`feishu/__init__.py`、`card_flow.py` | **兜底** | ① 99992354（`MSG_ID_INVALID`）计入 `_TERMINAL_MESSAGE_CODES`（`feishu/guard.py:37-42`）→ 死 id 一次记账、永久不再发起；② 建卡路径：`is_unavailable(锚点)` 直接 chat（`card_flow.py:292`）、reply 撞终态码 → `mark_unavailable` + 降级 `send_cardkit_to_chat`（`card_flow.py:321-337`），卡片与内容不丢。 |
| `be0da0b` | `controller.py`、`feishu/client.py` | **治本②的第二个发起点**（同根因） | `_send_text_fallback`（`controller.py:1306`）此前无条件 `reply_text(anchor_id or message_id)`；改为 `om_` 且未在不可用缓存才 reply，撞终态码降级 `send_text_to_chat`（新 client 方法），无目标则明确告警放弃。 |
| `5ad0601` | `docs/phase2_regression.py` | 验收 | W1.x 回归 28 项（§5.2）。 |

**分工说明**（工单要求）：治本是 `05d70d8` + `d83f2b3`（+ `be0da0b` 同规则收敛第二发起点）
—— 让「对失效 message_id 的回卡」**在发起点就不存在**；`11ecfe0` 只是兜底 ——
给仍然可能撞到死锚点的建卡路径加记账与降级，**不承担本单的主要修复责任**。
没有任何一处把异常吞掉了事：所有失败路径要么降级到可达通道，要么显式返回 False 交回
gateway 文本路径，日志级别与 `exc_info` 全部保持原样（§7.1）。

---

## 5. 修复前后对照

### 5.1 行为矩阵

| 场景 | 修复前（69ea975） | 修复后（5ad0601） |
|---|---|---|
| bg 任务（`task_id`）迟到完成 | `reply_card_by_id(task_id)` → **99992354**，答案丢、卡泄漏 | `send_cardkit_to_chat(oc_)` 直投，答案上卡 |
| 合成续接 id `om_x-cont-1` 迟到完成 | `reply_card_by_id("om_x-cont-1")` → **99992354** | 注册表给到真 chat → chat 卡片 |
| 真实 `om_` 但已撤回/删除 | reply → **99992354**，且每个迟到事件重复一次 | chat 卡片；该 id 被记账后**任何路径都不再 reply 它** |
| 无 chat 无锚点（内部通知等） | 建卡 + reply → 失败，卡片泄漏 + 答案丢 | 不建卡、不发请求，`return False` → gateway 文本路径带 chat 兜底 |
| 建卡时锚点已死 | `raise` → `CREATION_FAILED` → 文本兜底再撞 99992354 → 答案丢 | `mark_unavailable` + chat 直发（`card_flow.py:321-337`） |
| 文本兜底时锚点已死 | `reply_text` 失败 → 答案丢 | 降级 `send_text_to_chat`（`controller.py:1306+`） |
| TTL 回收后（TERMINATED）完成事件 | orphan reply → **99992354** | 目的地回退查 session → chat 卡片（回归 W1.18-1.20） |

### 5.2 验收方法 A · 静态与回归（已执行）

发起点证据（回归断言 `W1.0b`）：`_deliver_orphan_answer` 函数体内 **不存在** `.reply_card_by_id(`，
**仅存在** `.send_cardkit_to_chat(` —— 对失效 message_id 的回卡**不再被发起**，而非被吞掉
（无目的地时显式 `return False`，答案交回 gateway 文本路径，见 `W1.5-1.7`：零请求、零任务）。

```bash
# 干净 worktree（= 修复后 HEAD 5ad0601）内执行
python3 docs/phase2_regression.py      # RESULT: 57 passed, 0 failed（基线 29 + 新增 28）
python3 docs/test_phase6_single_card.py # RESULT: 24 passed, 0 failed（与基线一致）
```

新增断言覆盖（`docs/phase2_regression.py:test_orphan_delivery_targets`）：
- `W1.0b/W1.0c` 发起点源码证据；`W1.1-1.4` task_id 场景只 chat、reply 一旦发生即 `AssertionError`；
- `W1.5-1.7` 无目的地 → False + 零请求；`W1.8*` 合成续接 id 不 reply、走注册表 chat；
- `W1.9-1.11` guard：99992354 终态、230011 终态、code 0 非终态；
- `W1.15-1.17` 调度源头 `on_completed` 迟到完成事件不 reply；
- `W1.18-1.20` TTL 回收链路（TERMINATED session + 迟到答案）不 reply、投 session chat；
- `W1.12-1.14` 建卡/文本兜底两条路径的死锚点防护。

**复现方法（修复前必现）**：给 `on_completed` 喂一个无 session 的 `message_id`
（如 `task-42` / `om_a-cont-1`）+ 非空 `answer` —— 旧代码必走 `69ea975:controller.py:809`
对合成/任务 id 发 reply，飞书必回 99992354。回归脚本用 `FakeClient.reply_card_by_id`
抛 `AssertionError` 的方式把「不再发起」钉死：任何回归把它改回去都会红。

### 5.3 验收方法 B · 运行侧（同步上线后执行，只读）

```bash
# 1) 不再出现（0 次）—— 这条日志行是 orphan 路径独有
grep -c "orphan answer card reply failed" /home/ubuntu/.hermes/logs/errors.log

# 2) 新签名出现（orphan 答案改投 chat）
grep -c "orphan answer delivered as chat card" /home/ubuntu/.hermes/logs/errors.log

# 3) 残余 99992354 只可能来自建卡路径（一次即降级 + 记账，不会重复同一 id）
grep "99992354" /home/ubuntu/.hermes/logs/errors.log | grep -c "degrading card delivery to chat"

# 4) 形态确认（补 §1.3 缺失的样本证据）：失败 id 的前缀分布
grep -o "orphan answer card reply failed msg=[^ ]*" /home/ubuntu/.hermes/logs/errors.log | sort | uniq -c
```

判据：`1)` 归零且 `2)` 非零 = 修复生效；若 `3)` 出现，说明仍有锚点在建卡时已死，
但已按设计降级 chat 且同一 id 不会二次发起（`mark_unavailable`）。

---

## 6. 仓内 commit 清单（每项一 commit，未 push）

```
5ad0601 test(hls): W1 回归——orphan 投递目标解析 + 不对失效 message_id 发起回卡
be0da0b fix(hls): 文本兜底同规则——不对死锚点 reply_text，降级 chat 直发
11ecfe0 fix(hls): 99992354 计入消息终态 + 死锚点 reply 降级 chat（兜底层）
d83f2b3 fix(hls): orphan 回答不再 reply 失效 message_id——迟到投递只走 chat
05d70d8 fix(hls): 投递目的地注册表——chat/anchor 生命周期与 session 解耦
```

改动文件（全路径）：

- `/home/ubuntu/workspace/lark-hls-v2/controller.py`（05d70d8 / d83f2b3 / be0da0b）
- `/home/ubuntu/workspace/lark-hls-v2/card_flow.py`（11ecfe0）
- `/home/ubuntu/workspace/lark-hls-v2/feishu/guard.py`（11ecfe0）
- `/home/ubuntu/workspace/lark-hls-v2/feishu/client.py`（11ecfe0 / be0da0b）
- `/home/ubuntu/workspace/lark-hls-v2/feishu/__init__.py`（11ecfe0）
- `/home/ubuntu/workspace/lark-hls-v2/docs/phase2_regression.py`（5ad0601）
- `/home/ubuntu/workspace/lark-hls-v2/ROOTCAUSE-W1-orphan-card.md`（本报告）

同步状态：**仅工作区仓（/home/ubuntu/workspace/lark-hls-v2），未上 prod，未重启任何
gateway/服务**（铁条 6：运行侧只读；上线与重启须用户确认，AGENTS.md §2.4）。
另注：AGENTS.md §1 把开发树写作 `/home/ubuntu/.hermes/profiles/bo/plugins/lark-hls-v2`，
与本单铁条 6「只改本仓 /home/ubuntu/workspace/lark-hls-v2」冲突 —— 本单以铁条为准，
该目录在本环境中亦不存在（§1.3）。

---

## 7. 明确「没有改」的东西（证明没拿压制冒充修复）

### 7.1 日志 / 降噪类：一处未动

- **没有任何**日志级别下调（无 error→warning、无 warning→info、无删日志）；
- **没有任何**「加 try/except 静默吞掉」：异常路径全部保留 `exc_info=True` 或显式
  `raise`；唯一的降级分支（chat 替代 reply）都带 `warning` + 原因 + code；
- 旧日志行 `orphan answer card reply failed` 被 `orphan answer card send failed` /
  `orphan answer delivered as chat card` 取代 —— 这是**行为变更后的描述更新**，
  不是降噪：失败仍是 warning（`controller.py:942`），成功仍记 chat 与长度；
- `2fd4e44` 里的「skip card: 降级 logger.info 不打 traceback」是上游已有降噪，**我没动**。

### 7.2 没修但已知的相关问题（记档，不混进本单）

1. `controller.py:1144-1163` 的 `if session.state in (CREATION_FAILED, TERMINATED)` late-seal
   分支实际**不可达**（`_get_active_session` 已过滤终态，`controller.py:202-205`）。
   若复活它，TTL 后的迟到答案会并回旧卡而不是开 orphan 新卡（体验更好），但属行为变更，
   建议单独立单。
2. `state/session.py:146` `UnavailableGuard(reply_to_message_id=message_id)` 监听的是
   `message_id` 而非真实锚点 `anchor_id`，锚点≠message_id 时 guard 的缓存判错对象
   （本次已在调用点直接 `mark_unavailable(真实锚点)` 绕开危害，但结构问题仍在）。
3. `interceptors/adapter.py:675`（HEAD 行号）clarify 卡的 `reply_card(metadata.reply_to)`：
   目标来自短期 clarify 元数据，风险低，未改（该文件在本单下发时即有他人未提交改动，见 §7.3）。
4. 99992354 的**服务端语义**（「id 非法」与「消息不存在」合并报错）无法从客户端区分；
   本单按「两者都禁止发起 reply」处理，不做区分。

### 7.3 主工作区既有的未提交改动（他人 WIP，我未触碰）

工单下发时 `git status` 即存在（与本单无关，未纳入任何 commit）：
`__init__.py`、`card/md.py`、`config/schema.py`、`interceptors/{__init__,adapter,callbacks}.py`、
`plugin.yaml`、`plugin/__init__.py`、`state/linear.py`、`state/text.py`（修改）+
`feishu_identity.py`、`_vendor/yaml/*.so`（未跟踪）。

⚠️ 需要提醒：该 WIP 把 `state/text.py` 回退到不含 `strip_thinking_tags_only` 的版本
（`git diff state/text.py` 显示删除了该函数与「Reasoning: 尾部答案保留」逻辑），
而 `controller.py:on_answer` 仍 `from .state.text import strip_thinking_tags_only`，
且 AGENTS.md §4 红线要求保留「吞没修复」。**这会使主工作区直接跑回归在
`delta strip does not wipe mixed` 处失败（基线即失败，非我引入）**；我的验证因此在
基于 HEAD 的干净 worktree 完成。请该 WIP 的作者确认是否为误回退。

### 7.4 运行侧

未修改 `/home/ubuntu/.hermes`、h0/h1/h2、任何容器、任何 secrets；未安装/变更任何运行侧
依赖；验证用解释器 `/opt/host/usr/bin/python3.14` 仅以 `PYTHONDONTWRITEBYTECODE=1
HOME=/tmp/opencode` 只读执行仓库内测试脚本。未重启任何 gateway/服务，未同步 prod。

---

## 8. 验证环境与限制

- 沙箱无 `python3`/`timeout` 在 PATH；用 `/opt/host/usr/bin/python3.14` 执行仓库测试
  （隔离 HOME + 禁止写字节码），不触碰运行侧。
- 样本日志（容器内 errors.log）不可达（§1.3），id 形态分布待运行侧按 §5.3 第 4 条确认；
  但这不影响因果链成立：`message_id` 的非 om_ 来源（task_id / `-cont-` 合成 id / 内部通知）
  与「迟到时点消息可亡」两条都有 file:line 级证据，且与工单日志行、99992354 语义自洽。
- 回归结果（干净 worktree，`5ad0601`）：
  - `docs/phase2_regression.py` → **57 passed, 0 failed**（基线 29 + 本单 28）
  - `docs/test_phase6_single_card.py` → **24 passed, 0 failed**（与基线一致，无回归）
