# providers

三个 provider，各自解决一段。**动词表里没有的东西不接**，provider 有但我们暂时不用的能力写在「未接入」里备查。

## 一览

| provider | 版本（pin） | 许可 | 形态 | 强项 | 缺口 |
|---|---|---|---|---|---|
| `ad` = **agent-desktop** | 1.2.0 | Apache-2.0 | 单 exe，CLI + `mcp` 子命令 | 读得细（`find`/`get`/`is`）、状态型控件（`toggle`/`check`/`expand`）、Windows 壳层（通知、开始菜单、窗口几何） | 浏览器 DOM 全无；无批量+差异回执；无原生分辨率放大 |
| `cua` = **cua-driver** | 0.46.1 | MIT AND MPL-2.0 | daemon（命名管道）+ CLI | 浏览器 `browser_*` 全套（含 `<input type=file>`）、`run_steps`/`run_script`、`verify_state`、`zoom`、`clipboard` 图片/文件 | 无通知/壳层；无 `toggle`/`check`/`expand`；`list_displays` 只报主屏 |
| `own` = **自研** | 0.0.1 | Apache-2.0 | 我们写 | 补两者缺口、做 anchor/回执/路由；`read_text`（截图 + 本机 Tesseract OCR）在本层实现，见 DEPENDENCIES.md | —— |

覆盖数字由 `tools/gen_verbs_doc.py` 从动词表算出，见 [VERBS.md](VERBS.md) 顶部。

## agent-desktop

- 发行：npm 包 `agent-desktop`（`vercel-labs/agent-desktop`）。
- 本机形态：`agent-desktop-win32-x64.exe`，1.2.0。
- 关键概念：`snapshot` 产出带 `@ref` 的元素树；动作按 ref 走无障碍语义调用；默认**无头语义投递**，只有 `--headed` 才做物理输入。
- 会踩的坑（已归档到 CONTRACTS 的用例里）：
  - ref 属于某一次 snapshot，UI 变了就作废；
  - 无名图标/孪生按钮报 `AMBIGUOUS_TARGET`；
  - `role=option` 的语义点击是空操作、`focus` 不支持；
  - 最小化窗口元素全 `offscreen`。
- 未接入（暂不做的能力）：`skills`（我们有自己的文档）、`trace`（我们有 `trace_export` 动词，但格式自定）。

## cua-driver

- 发行：GitHub Release `cua-driver-rs-v*` + npm `@trycua/cua-driver-*`；官方安装脚本 `irm https://cua.ai/driver/install.ps1 | iex`。
- 本机形态：daemon `cua-driver serve`（命名管道 `\\.\pipe\cua-driver`）+ CLI（`list-tools` / `describe` / `call`）。
- 关键概念：
  - UIA 动作按 `element_token` 寻址（0.46 起**已移除** `element_index`，只剩 token + `capture_id`）；
  - `run_steps` 一次调用多步，`observe` 返回变化 diff，stale token 会**自动重试一次**；
  - `browser_*` 走 CDP，且允许**附着已运行的浏览器**（`strategy:{"kind":"existing_profile"}`），不复制 profile；
  - `browser_set_input_files` 直接把本地文件塞进 `<input type=file>`，不弹系统对话框。
- 注意：**默认 profile 的浏览器不接受调试端口**（Chromium 136+ 的行为）。`page_prepare` 的 `existing_profile` 是官方授权通道，别用 `--user-data-dir` 之类的手法规避。
- 未接入：`install_ffmpeg`、`parse_visual_regions`、`install_extension`、`check_for_update`（评估后可能进 S4）。
- `browser_prepare` 的 `strategy` **只吃对象**：`{"kind":"existing_profile"|"isolated_new"|"isolated_named"}`。
  传字符串会被 schema 拒，报成 `cua 退出码 1`，报错里唯一线索是那句 `strategy.kind=existing_profile`。
  dv 层现在把 `strategy="existing_profile"` 这类**kind 简写归一成对象**，未知 kind 直接 `invalid_args` 并列出合法值；
  `existing_profile` 缺 `window_id` 也在本地拒（上游要一个精确窗口的审批锚点）。

## 上游行为观测（实测账）

只记**跑出来**的数字和原文错误，不记推测。升级 provider 时逐条对照：行为变了就是 breaking change。日期：2026-11-11 / 12，Windows 11，ad 1.2.0 + cua 0.46.1。

### ad（agent-desktop 1.2.0）

| 观测 | 证据 | 对策 |
|---|---|---|
| **`launch` 必然阻塞满 `--timeout`** | `launch cmd.exe --timeout 4000` → 4090ms；`notepad.exe` 4000 → 4084ms；12000 → 12084ms；300/800/1500 → 380/881/1581ms | 默认给 1200ms；要等窗口用 `activate=true` |
| 小 timeout 仍返回 `pid` | 300ms 也拿到 `{"app","pid","process_instance"}` | 可以放心把默认值压小 |
| `is` 的 state 是 **`--property`** | `is <ref> enabled` → exit 2 `INVALID_ARGS` | 构造器写 `is <ref> --property <state>` |
| `wait` **只接受一种模式** | `wait --text X 3000` → `wait accepts exactly one mode` | 超时用 `--timeout`（`--wait-timeout` 只配 `--wait-for`） |
| `get` 的属性是 **`--property`** | `get <ref> bounds` 报参数错误 | 同上 |
| **非 0 退出码也带结构化 JSON** | `focus-window` 返回 `{"ok":false,"error":{"code":"ACTION_FAILED","disposition":{"retry":"safe"}}}` 且 rc=1 | 不能当传输失败丢弃，否则错误码映射全失效 |
| 写入路径耗时（已开窗口 24 元素） | snapshot 218ms / set_value 213ms / get 172ms / clear 185ms | 单步 200ms 量级，批量才值得做 |
| 点关闭按钮 | 197–338ms（偶发一次 2504ms） | 清理窗口按窗口点关闭 |
| 多窗口命中 | `AMBIGUOUS_TARGET` + `candidates[{id,title,pid,is_focused,visible}]` | 适配层按「本会话 launch 的 pid / 标题里的文件名」锁窗口，锁不上就如实报 `ambiguous_ref` |
| **UWP 记事本所有窗口共用一个宿主 pid** | 实测 8 个 Notepad 窗口 `pid=14664` 全是同一个 | 绝不能按 pid 杀（会误伤用户窗口），只能按 `window_id` 点关闭 |
| 最小化窗口 | snapshot 仍返回元素；`find --role treeitem` 返回 0；`screenshot` 报 `Cannot capture a minimized window` | 映射为 `not_visible`；契约靶子不要用用户在用的窗口 |
| 后台进程不能抢前台 | `focus-window` → `ACTION_FAILED: Target window did not become foreground before headed delivery`，`disposition.retry=safe` | 映射为 `needs_foreground`；这是环境限制不是 bug |
| 记事本正文不支持语义输入 | `type` → `Target is not actionable: supported_action` | 写文字用 `set_value` |
| **batch 的字段名与 CLI 不同** | `{"command":"is","args":{"ref":…}}` → `unknown field ref, expected ref_id` | batch 里 `ref` 必须写成 `ref_id` |
| batch 中途失败**信封仍是 ok:true** | `--stop-on-error` 下返回 `ok:true` + `results[0].ok:false` + `not_started_entries:2` | 判成功要看 `completed_entries` 与每步 `ok`，不能只看信封 |
| **会话内快照的生命周期绑会话** | 会话内 snapshot 的句柄，`session end` 后再用 → `Snapshot 's1x…' not found` | anchor 表按 (provider, session) 分区 |
| `cursor-overlay` 需活会话 | 不带会话 → `Cursor overlay settings require an active session` | 先 `session start` 再启用 |
| **单实例应用已在跑时 `launch` 不开新窗口** | `launch explorer.exe --arg <path>` → `ok:true, pid=已存在进程`，list-windows 仍无窗口 | 要窗口就自己 spawn，别指望 `launch` |
| `trace export` 产物 | `--out <path>` → 26KB HTML，含每步事件 | `trace_export(path=…)` 可用 |

| **RadioButton 上 click/toggle/select 全部 TIMEOUT** | WPF 与 WinForms 都一样：等满 5s 后报 `TIMEOUT`（`WaitForActionability` 超时） | 单选框只能走 `cua` 的 `click(action=select)`；见下面 cua 段 |
| `wait --text` 只搜**最前台**窗口 | 后台记事本里明明有的文字，`wait --text` 5s 等不到（G02 曾因此假通过） | 需要确定语义时用 `wait --window` |
| WPF 树收起后子节点仍在 UIA 树里 | `collapse` 后 `find` 仍能命中子节点 | 判定展开/收起用 `is --property expanded`，别数子节点 |
| **通知类动词在无头下被策略挡住** | `list-notifications` → `POLICY_DENIED: The Action Center is closed and observation cannot open it in headless mode`；`dismiss-notification` → "Notification mutations open and focus the operating system notification center" | 映射为 `denied` / `needs_foreground`，不用 `--headed` 去抢用户焦点 |
| `dismiss-notification` / `notification-action` 必须带预期身份 | 不带 `--expected-app/--expected-title` → 参数错误；索引是 **1 基** | 构造器自动补 `--expected-*` |
| WPF ComboBox 的 `get value` 返回空串 | select 成功但读回 `""`（ValuePattern 未实现） | 观测点选窗口标题或状态文本 |

### cua（cua-driver 0.46.1）

| 观测 | 证据 | 对策 |
|---|---|---|
| daemon 版本不匹配会直接失效 | 系统里的 0.6.8 收到新客户端请求 → `Unknown method: metadata` | 我们自己起 0.46.1 在 `\\.\pipe\dv-cua`，用 `tools/cua_daemon.py` 管 |
| socket 字符串**必须 2 个反斜杠** | `\\.\pipe\dv-cua` 成功；1/3/4/5 个都报 `os error 123` 或 “not running” | 从 bash/MSYS 传参会吞反斜杠，一律用 Python 直接传 argv |
| `health_report` 要 2 秒 | 每次 2000–2100ms | 契约里只跑一次，别放进热路径 |
| **`session` 不传 = token 立刻失效** | 每次 `call` 是独立客户端；不传 session 时上一步的 `element_token` 报 `stale_element_token`（`current_snapshots: []`） | 适配层每条调用都带同一个 `session`（默认 `desktop-verbs`） |
| `window_id` 是**它自己的整数** | ad 的 `w-657364` ↔ cua 的 `657364`；传 ad 的字符串会被拒（"Missing required integer field window_id"） | 适配层做 `w-` 前缀剥离 |
| `get_window_state` **必须同时给 pid** | 只给 window_id → 退出码 1 | 按 window_id 反查 pid（`list_windows` 两者都有） |
| 单选按钮**只有 `select` 动作** | `tree_format: elements` 里 `RadioButton [actions=[select]]`；ad 做不了，这里 `click(action=select)` 成功（ad 复核 selected=True） | D05 用它，跨 provider 交叉验证 |
| 动作成功也可能 **`effect: "unverifiable"`** | 返回 `delivery.mode=background` + `effect: unverifiable` | 回执 `verified` 保持 False，另读一次状态确认 |
| 图片剪贴板只有它能写 | `clipboard_write {image_path}` 写入后 `types: [CF_BITMAP, CF_DIB, CF_DIBV5, PNG]`；ad 的 `clipboard-get --format image` 能读回 32x32 | F05 用它，读回用 ad（跨 provider 交叉验证） |
| `clipboard_read` 没有 type 参数 | 输入只有 `include_text`，返回 `types` 列表 + `found` | 按需从 types 判断，别指望按类型取 |
| **`zoom` 从「最近一次读过的截图」裁剪** | 没读过 → `{"code":"screenshot_context_missing","reason":"window_never_read"}`（且外层 `ok:true`） | 适配层先 `get_window_state(include_screenshot:true)` 预热；并把「外层 ok 但 data 带 code」判为失败 |
| **同名 session end 过就 start 不回来** | `{"code":"session_unavailable"}`；必须换标签 | 标签按 `base-pid`（重试时 `-sN`）轮换，见 `_rotate_session` |
| `list_windows` 返回**扁平** x/y/width/height | 和 ad 的 `bounds{}` 不同，套 `bounds` 会全 0 → `set_window_frame` 静默无效 | `_window_frame` 两种都认 |
| `set_window_frame` 用自家坐标系 | 让移到 x=500，实际 493（偏 7px）；改宽 760 得 774（偏 14px，含阴影/DPI） | cua 只作后备，ad 的 move/resize 是准的 |
| **页面 ref 是 `p<snapshot>:<i>` 命名空间** | 传我们自己的 `Rxxxx` → `browser_ref_stale: not a browser page ref` | 适配层把 anchor 解析成页面 ref 再下发；`page_pointer` 也要解析（漏过这个，双击直接失败） |
| 每次读页面都会**换掉上一份 ref** | navigate 返回 `refs_invalidated: true`；键入/点击后旧 ref 失效 | 每步动作前重读一次 `get_browser_state`（I05 就是这么做的） |
| `query` / `scope_ref` 需 `snapshot_format: semantic_v2` | 否则 `scope_ref, query, and continuation require snapshot_format="semantic_v2"` | 验证页面文本用 legacy `page get_text`（只读，默认允许） |
| **下载需 host 级破坏性操作确认** | `browser_download` → `browser_consent_required: requires approval through the MCP host's destructive-tool confirmation flow` | standard 模式 daemon 如实拒绝；要放开得换 permission-mode（用户决定） |
| `browser_pointer` 的 action 枚举 | `hover / right_click / double_click / scroll / drag`（下划线，不是连字符） | 枚举照抄 |
| `browser_prepare` 可起**驱动自己的隔离浏览器** | `{allow_launch: true, profile: {mode: "isolated_new"}}` → `prepared_pid`，`side_effects.copied_profile_data: false` | I 组全跑在隔离实例上，绝不碰用户浏览器 |
| 隔离实例用久了会堆进程 | 每次 prepare 起一个新 Chromium（实测堆了 48 个进程） | 跑完清理 `CuaDriver\BrowserProfiles` 的 chrome |
| `get_browser_state` 要 pid + window_id | 只给 pid → `Missing required integer field: window_id`；且 window_id 要 driver 的整数 | 适配层统一转 | 
| **`list-surfaces` 只吃 `--app`** | 传 `--window-id` → `INVALID_ARGS: unexpected argument '--window-id' found`；app 有多个实例 → `AMBIGUOUS_TARGET` | 适配层用 window_id 反查 app_name；多实例时如实报 `ambiguous_ref` |
| **`key-down`/`key-up` 在 stateless 模式恒不可用** | `ACTION_NOT_SUPPORTED: key-down is unavailable in stateless mode`；**连 `session start` 之后也一样** | 跨调用的「按住键」不成立，用 `press` 组合键代替；动词保留但如实报错 |
| **CLI 没有后台坐标点击** | `click` 只吃 `--ref`，没有 `--xy`；`mouse-click --xy` 帮助原文 `requires --headed` | `click_at` 归 `needs_foreground`，不新增动词。旧 `desktop_click(x,y)` 能后台是因为 MCP 层做了 UIA hit-test，CLI 不暴露 |
| `drag` 两条路都要前台 | ad：`--from/--to/--from-xy` 全部 `requires --headed`；cua：先要截图上下文，拿不到就 `background_unavailable` | drag 归到 `needs_foreground` |
| `open-system-surface` 要前台 | 无头下 `POLICY_DENIED` | 如实拒绝 |
| **`--grant existing-profile` 只在 standard 模式有效** | bounded/unrestricted 下传它 → `--grant is valid only in standard permission mode` | 我们 daemon 就用 `standard + --grant existing-profile`：够用而且权限最窄 |
| `unrestricted` 要额外一句授权 | `permission mode unrestricted requires --dangerously-bypass-approvals` | 想放开必须两个都写 |
| bounded 需能力清单，格式还挑 | `{version:1, mode:"bounded", expires_after, idle_timeout, allow:{tools:[...]}, resources:{apps:[],browser:{},desktop:{},files:{},processes:{}}}`；`resources` 里缺少声明就连浏览器 pid 都拒 | 写清单成本高；不是必需就别用 bounded |
| **下载的确认在 host 层，任何模式都绕不过** | CLI：`browser_consent_required: requires approval through the MCP host's destructive-tool confirmation flow`；**unrestricted + --dangerously-bypass-approvals 仍然同样拒绝** | 结论文档化：CLI 与裸 MCP 客户端都拿不到这套确认 |
| `destination_root` 还有规范形式检查 | 裸 MCP 下 `E:\...` → `must already be in canonical form`；加 `\?\` 前缀 → `must be absolute` | 说明放行目录是「host 事先批准过的规范路径」，不是随便给一个绝对路径 |
| MCP 通道要多一步 `start_session` | 不先 `start_session {session}` → `session has ended; tool call was rejected` | 裸 MCP 探针里记一次即可 |
| `include_screenshot: false` 省掉巨量 payload | 默认带 base64 截图，单次响应几十 KB～几百 KB | 适配层固定传 false |

## 版本策略

| 项 | 规定 |
|---|---|
| 基线 | `vendor/manifest.json` 写死 provider 版本 + SHA256 |
| 升级 | 必须先在旧版本跑一遍 `CONTRACTS.md`，升级后结果必须一致（除新增能力） |
| 降级 | 回滚 = 改 manifest 的两个字段 + 重跑 `fetch_vendor.py` |
| 二进制 | **不进 git**（96MB），由 `fetch_vendor.py` 从官方源拉取并校验 |

## 许可义务（摘要）

| provider | 义务 | 我们怎么做 |
|---|---|---|
| agent-desktop（Apache-2.0） | 保留 LICENSE/NOTICE，标注修改 | 附全文；我们未修改 |
| cua-driver（MIT） | 保留版权与许可声明 | 附全文 |
| `cua_driver_node_runtime.node`（MPL-2.0） | 改该文件须公开其源码 | 我们不改它；附其 NOTICE 并指向上游源码 |
