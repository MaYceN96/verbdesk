# 错误码

对外只有 **14 个错误码**。调用方只需要认识这 14 个；上游有多少种错误码与我们无关。

> **兼容性变更（v0，2026-11-26）**：
> - 错误码 **10 → 14**，新增四个：`busy`、`limit_exceeded`、`cancelled`、`internal_error`。
> - 错误对象字段从 `details` 迁移到 `detail`（保留键：`reason / limit / retry_after / display / source`）。**双发过渡期**：从契约 v0（`contract_version="0"`）起同时发 `detail` 与 `details`（内容相同），旧字段 `details` 在契约 v1 停发。
> - `needs_foreground` 语义放宽为“目标状态不就绪”（如窗口不在前台、手机锁屏、会话未出提示符），原因放 `detail.reason`。
> - `stale_ref` / `ambiguous_ref` 的 `ref` 语义放宽为“任何句柄”（`job_id`、会话 `label`、浏览器 tab、`display_id` 失效都归 `stale_ref`，命中多个归 `ambiguous_ref`）。

## 我们的码

| 码 | 含义 | 调用方该做什么 | 会自动重试吗 |
|---|---|---|---|
| `stale_ref` | ref/句柄定位不到目标了（元素被销毁/重建/移出可视区，或跨连接、job_id/tab/display_id 失效） | 重新 `snapshot` 或 `find` 拿新 ref；跨调用场景见下节「ref 的作用域」 | 是，一次（内部先刷新快照再定位；跨连接不适用） |
| `ambiguous_ref` | 同一个 ref/句柄命中多个目标，我们拒绝猜 | 用更具体的条件重新 `find`（名字/角色/父容器） | 否 |
| `not_visible` | 目标存在但不可见（最小化、被遮挡、`offscreen`；仅对 UI 层有意义） | `restore` / `focus_window` 后重试 | 否 |
| `needs_foreground` | 目标状态不就绪（必须前台物理输入、手机锁屏、会话未出提示符等，原因见 `detail.reason`） | 显式传前台模式，或等待目标就绪后换用语义动作 | 是，一次 |
| `denied` | 策略拒绝（权限、审批、白名单） | 走审批，或换动作；不要重试 | 否 |
| `invalid_args` | 调用方少给了参数（缺 `ref` / `combo` / `x,y` / `app` / `steps`） | 补参数再调；不要原样重试 | 否 |
| `verify_failed` | 动作**已送达**，但上游读回的写后状态没对上（Electron 输入框典型：字进了 DOM，`ValuePattern` 读不到） | 别重试（会重复）；用 `screenshot`/`get` 自己确认，或改用 `page_type` | 否（`retry: unsafe`） |
| `timeout` | 上游没在时限内完成（`close_app` 优雅关闭、`click`、shell 执行等动作超时） | 目标可能卡住/有对话框；shell 超时标 `retry: unsafe`，不得盲目重试 | 否（超时为 unknown 语义） |
| `unsupported_action` | 该动词在当前 provider 无实现，且无备选 | 换 provider 配置，或等 `own` 补 | 否（路由会先试备选） |
| `provider_unavailable` | 依赖的下游服务/进程不可用（ad/cua daemon 挂了、CDP 不可达、未装 Tesseract） | 触发 `provider.health` 自愈或稍后重试 | 是，一次 |
| `busy` | 对象被占用，稍后就行（如会话已有命令在跑、锁被占），带 `detail.retry_after` | 等一等再来 | 否 |
| `limit_exceeded` | 配额/上限到顶（如每 caller 会话数到顶），带 `detail.limit` 与可选 `detail.retry_after` | 释放资源或等窗口 | 否 |
| `cancelled` | 被人或上层主动叫停（用户点 Stop、上层取消、`shell_kill`） | 停止；统计时不计入失败 | 否 |
| `internal_error` | 服务本身未预期的内部故障（程序 bug、本地配置损坏、状态不一致；非下游不可用） | 报修/上报，不盲目重试 | 否 |

> 14 个码是硬约束（`VerbError` 拒绝第 15 个码）；其中 `provider_unavailable` 属于下游基础设施故障，`internal_error` 属于服务自身故障。

### ref 的作用域（实测 2026-11-13/14）

**ref 只活在拿到它的那条 MCP 会话里**：一条连接 = 一个 `dv.entry.mcp` 进程 = 一张 AnchorStore。
换连接（换进程、换一次 `dv` 工具调用）后旧 ref 一律 `stale_ref`，这不是 bug，是设计边界。

| 情形 | 实测结果 |
|---|---|
| 同一条连接内，第 1 次 `snapshot` 拿 ref，第 2 次 `set_value` 用它 | **可用**（`verified:true`，`find` 读回命中）——`tools/probe_relay_refs.py` |
| 换一条连接（= 换一个进程）再用旧 ref | `stale_ref` |
| 上游句柄本身跨进程 | **可用**，但要同一个会话名：ad `@s26…:e1` 直接可用；cua 句柄必须配原 `session`（`dv` 默认会话名带 pid，所以换进程即变） |

**同一条会话内可以跨多次调用**：拿一次 `snapshot`，后面几次调用都能用这些 ref（300s TTL，元素没被重建/移走就行）。
**换连接就没了**：客户端每轮重开一个 `dv` 进程/连接，就等于每次都换了一张空表 —— 此时只有重新 `snapshot`/`find`。
`dv` 的 `batch` 只是「一条消息里发多步」，它的 `steps[].ref` 也在本次调用的同一张表里解析，**不能**用它把「这一轮 snapshot 的新 ref」串给下一步；
真想一条连接内做完，得让客户端把 MCP 服务器保持常驻。

## 上游 → 我们的映射

| 上游 | 原始错误 | 映射为 | 备注 |
|---|---|---|---|
| agent-desktop | `STALE_REF` | `stale_ref` | 快照被覆盖 |
| agent-desktop | `AMBIGUOUS_TARGET` | `ambiguous_ref` | 无名图标/孪生按钮的典型报错 |
| agent-desktop | `POLICY_DENIED` | `denied` | 无头模式下的物理输入 |
| agent-desktop | `ACTION_NOT_SUPPORTED` | `unsupported_action` | 如 option 不支持 focus |
| agent-desktop | `ACTION_FAILED: Post-action state does not match the requested change` | `verify_failed` | **动作已送达**、只是回读没对上（Electron 输入框）；以前误判 `stale_ref` → 自动重试 → 重复输入 |
| agent-desktop | 其它 `ACTION_FAILED` | `stale_ref`（若 retryable）否则 `not_visible` | 深树枚举失败多为瞬时 |
| agent-desktop | `offscreen` | `not_visible` | 最小化窗口 |
| agent-desktop | `TIMEOUT: Operation exceeded its deadline` | `timeout` | 实测 `close-app` 优雅关闭 5.06s 后（应用有未保存状态/忽略 WM_CLOSE） |
| 两者 | `did not match within Nms` | `not_visible` | 目标没在时限内出现（**优先级高于**通用 `timeout`，wait 的「没等到」归这里） |
| cua-driver | `background_unavailable` | `needs_foreground` | 后台投递被目标吞掉 |
| cua-driver | `browser_consent_required` | `denied` | 需 `page_prepare` 走授权流程 |
| cua-driver | `browser_requires_setup` | `denied` | 同上 |
| cua-driver | `no on-screen window` | `not_visible` | 最小化/隐藏 |
| 适配层自己 | `invalid_args: …需要 ref/combo/x,y/app/steps` | `invalid_args` | 参数没给全，以前混报 `stale_ref`（缺句柄）或 `unsupported_action` |
| 适配层自己 | `needs_foreground: press 不带 app/window_id …` | `needs_foreground` | 落点校验：不让全局按键替调用者猜前台 |
| 适配层自己 | `needs_foreground: 前台是 …，目标是 …` | `needs_foreground` | headed 物理按键前前台不一致，一次键都没发 |
| cua-driver | `token stale` / `snapshot_id_required` | `stale_ref` | 我们内部刷新即可，通常调用方看不到 |
| 其它/未知 | —— | `unsupported_action` + `extras.upstream` | 未知错误不伪装成已知码 |

## 规则

| 规则 | 原因 |
|---|---|
| 上游错误码**永不直出** | 否则调用方要学 N 套错误语义 |
| 未知错误必须保留 `extras.upstream` 原文 | 便于排障，但不作为契约 |
| `denied` 不自动重试；`needs_foreground` 只重试一次 | 重试等于绕过审批；落点校验在发键前，重试不会重复发键 |
| 映射表由测试校验 | `tests/test_error_mapping.py` 覆盖上表每一行 |
