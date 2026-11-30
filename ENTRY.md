# 入口：云 agent 能看见什么

云 agent 从隧道进来，看到这里的 **24 个工具**。旧的 67 个 `desktop_*` 全部作废，收进 `dv(verb, args)`。

## 一条原则

入口的价值 = 你本机的**环境 + 身份**。

- **环境**：真实登录态的浏览器、桌面 GUI、终端 —— agent 拿不到这些，它用自己那台机器就好了，还过来干什么
- **身份**：以你的名义读会话、发消息、处理审批 —— agent 替你回一句话，比它绕远路自己搭通道有用

所以：**权限尽可能放开，不靠砍工具来收紧。** 边界在"谁进得来"（隧道 + 密钥），不在"进来后少给几个工具"。

代价写清楚，不藏着：

| 放开的东西 | 意味着 |
|---|---|
| `browser_exec` | 能在你真实登录态的浏览器里跑任意 Python |
| `messages_send` | 能以你的身份在任何已接入渠道对外发言 |
| `permissions_respond` | **能代你批准 Hermes 的审批请求，包括它自己的** |

## 工具清单（24）

| 组 | 工具 | 数量 |
|---|---|---|
| 桌面动词 | `dv(verb, args)`<br>`dv_verbs(query)` | 2 |
| **浏览器** | **`browser_exec`** ← 首要工具，本机登录态 | 1 |
| 终端 | `pane_spawn` `pane_send` `pane_read` `pane_list` `pane_kill` | 5 |
| 网页 / 视觉 | `web_search` `web_extract` `vision_analyze` | 3 |
| 技能 / 语音 | `skills_list` `skill_view` `text_to_speech` | 3 |
| 消息会话 | `conversations_list` `conversation_get` `messages_read` `messages_send` `events_poll` `events_wait` `channels_list` `permissions_list_open` `permissions_respond` `attachments_fetch` | 10 |

## 旧 89 个工具的去向

旧的 `89 = 5 pane + 67 desktop + 17 hermes` 是**上一版设计**，67 个 `desktop_*` 是上游原样透传，不许跟进来。

| 旧 | 数量 | 去向 |
|---|---|---|
| `desktop_*` | 67 | **全部删除** → 收进 `dv(verb,args)`，72 个动词取代 |
| `pane_*` | 5 | 原样保留（不是桌面工具，是终端） |
| `browser_exec` | 1 | 保留，且提为首要 |
| `web_search` `web_extract` `vision_analyze` | 3 | 保留 |
| `skills_*` `text_to_speech` | 3 | 保留 |
| 消息会话 10 个 | 10 | 保留（身份类同样是入口价值） |

**89 → 24：少的 67 个是 desktop 的重复包装，一个能力都没丢。**

## 动词覆盖核算（2026-11-12 实测）

上游 agent-desktop 声明 55 个动词，新动词集覆盖 47 个。剩余 8 个中 7 个已有对应动词：

```
launch_app → launch_app      query → query             session_start → session_start
session_end → session_end    trace_export → trace_export
provider.health → provider.health                     provider.session → provider.session
```

唯一"缺"的是 **`click_at`（坐标点击）**，但查了参数后这不是漏项、是权限边界：

```
$ agent-desktop mouse-click --help
  --xy <XY>    Absolute coordinates as x,y; requires --headed
```

`mouse-click` 明写要 `--headed`，`click` 没有 `--xy`。**CLI 通道没有后台坐标点击这条路**，跟 `drag` 同类，归 `needs_foreground`。

处理：`click` 保持 ref-only，坐标点击不新增动词，在 `PROVIDERS.md` 记一条边界。
（旧设计的 `desktop_click(x,y)` 之所以能后台，是因为它在 MCP 层做了 UIA hit-test，CLI 没暴露这个入口。）

## 入口层已落地

`dv/entry/mcp.py`，起法：

```
python tools/dv.py serve          # stdio MCP
DV_CALLER=agent-3 python tools/dv.py serve   # 指定调用者名（决定 ref 作用域）
DV_TIMEOUT=180                    # 单次调用总超时，默认 180s
```

协议实测：官方 `mcp` 客户端库连得上，协商到 `2025-11-25`，`tools/list`、`tools/call`、`isError` 都正常。

### 两个工具

| 工具 | 参数 | 返回 |
|---|---|---|
| `dv` | `verb` + `args`（参数也可以平铺） | 回执 JSON：`{ok, verified, verb, provider, observed, error}` |
| `dv_verbs` | `query` / `group` / `verbose` | 目录；**支持中文说法**（"输入" → `type`/`set_value`，"点" → `click`） |

`ok=true` 但 `verified=false` = 动作发了但没验到结果，调用方要自己复核。

### 三条只有入口层能做对的事

| 事 | 做法 | 实测 |
|---|---|---|
| **ref 归属** | 会话名 = `<caller>__<子会话>`，调用方改不了前缀 | A 的 ref 拿到 B 的会话里 → `stale_ref` ✅ |
| **写锁** | `WRITE_VERBS`（动作类 + launch/close/session）串行，读并行 | ad daemon 单例，动作之间不再交错 |
| **超时** | `DV_TIMEOUT` 兜底，超时也回同结构回执，不崩会话 | 超时回 `unsupported_action` + "调用超时" |

### ref 的作用域：一条连接，不是一次调用

实测（2026-11-13/14）：

| 情形 | 结果 |
|---|---|
| 同一条连接内，先 `snapshot` 拿 ref，**下一次 tools/call** 再用这个 ref | **可用**（`ok/verified:true`，`find` 读回命中）——`tools/probe_relay_refs.py` |
| 换一条连接（客户端重开了 `dv` 进程）再用旧 ref | `stale_ref`（锚点表随进程消失） |
| 上游句柄本身跨进程 | ad 的 `@s…:e1` 直接可用；cua 的句柄必须配原 `session` 名，而 dv 默认会话名带 pid → 换进程即失效 |

所以这条约束**不在 dv 里**，在调用方的进程生命周期：实测那个云 agent 每轮重开一次
`ssh … mcp_aggregator.py`（VPS 侧 75 分钟内 406 条 `Accepted publickey`），于是每次都换一张空锚点表。

调用方能做的两件事：

1. 让 MCP 服务器**常驻**（同一条连接里连续调用，ref 就能跨调用复用，直到元素消失或 300s TTL）；
2. 做不到常驻，就在每条新连接的第一批调用里重新 `snapshot`/`find`，别假设上一轮的 ref 还在。

`batch` 不是解法：它的 `steps[].ref` 也在本次调用的同一张表里解析，不能把「这一轮 snapshot 的**新** ref」串给下一步。

### 踩到的坑

| 坑 | 现象 |
|---|---|
| ad 的 `--session` 字符集 | 只认 `letters/numbers/-/_`；带 `/` 直接 `INVALID_ARGS: Session id must be 1-64 chars` → 会话名必须净化 |
| 跨会话用 ref 的错误码 | 原来 `SNAPSHOT_NOT_FOUND` 落到 `unsupported_action`，语义错；已映射成 `stale_ref` |

测试：**64 条单测**（其中 16 条是入口层：协议、目录、会话隔离、超时）。

## 切换记录（2026-11-12，已上线）

旧的桌面上游（`desktop_mcp_bridge.py`，67 个 `desktop_*`）已下线，换成 `dv` 入口。

| 环节 | 现在是什么 |
|---|---|
| 聚合器的桌面上游 | `mcp_aggregator.py` → `dv/entry/relay.py --connect`（备份：`mcp_aggregator.py.bak-dvswitch-*`） |
| 真正的服务 | `dv/entry/relay.py --listen`，监听 `127.0.0.1:56201`，**必须在 session 1**（UIA 只看得到交互式桌面） |
| 登录自启 | 启动项 `dv-entry-relay.vbs`（pythonw，无窗口） |
| 手动拉起 | `start.bat` 加了 `[2.5/3] 动词中继` 一步 |
| 云 agent 看到 | `tools/list` = **24 个**：`dv` `dv_verbs` 5 个 pane + 17 个 Hermes 工具 |

**为什么必须中转**：sshd 服务在 session 0，UIA 看不到 session 1。实测在 SSH 里跑 `agent-desktop list-apps` 返回空数组。所以入口跑在 session 1，聚合器用 loopback TCP 接进来。

**实测（切完之后，走完整链路）**：

| 检查 | 结果 |
|---|---|
| `tools/list` | 24 个，`desktop_*` 0 个 |
| `dv list_windows` | `ok=true` |
| `dv snapshot` | `ok=true`，224 refs |
| `dv launch_app notepad.exe` → `close_app` | `ok=true` / `verified=true`，关后剩 0 窗口 |
| 回滚 | 覆盖回 `mcp_aggregator.py.bak-dvswitch-*`，再重启调用方即可 |
