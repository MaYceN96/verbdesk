# 变更记录

遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)；版本号用语义化。

## [0.10.0] — 2026-11-29

第一版发布整理。11-14 之后的改动合并为一个版本提交：

### 新增
- 多 caller HTTP 网关：每 caller 一把 key 与权限范围（gui / shell / shell:elevated），key 创建、轮换、吊销需主人在本机安全桌面确认；主人控制台（本机密码登录）。
- 提权：受保护安装目录中的提权 broker，普通网关以受限中等权限令牌运行，经继承句柄请求（ADR-002、ADR-003）。
- shell 动词组（shell_run / shell_start / shell_status / shell_kill / shell_jobs）。
- 请求生命周期：异步提交、查询、取消；多 caller 共用桌面时排队执行（ADR-004、ADR-005）。
- 通知、等待、批处理等动词；contract_version。

### 删除
- page_download（契约层裁决删除）。

### 发布整理
- 本机验收报告（reports/）与本机 config.json 不再纳入版本库。
- 重写 README。
- 主人面板（Kotlin，`panel/`，0.1.0）并入本仓库：网关客户端、首次向导与登录、皮肤、中日英界面。

## [0.9.19] — 2026-11-14

### 修：page_* 的 `verified` 用上游真有的证据
现场实测两条：
- `page_navigate` 的上游回执里**自带新 url**（`status:"ok", url:"http://…/pages/index.html"`），
  我们却去调了 `verify_state`（那是验**窗口**的），结果稳定 `verified:false`；
- `page_click_at` 的上游明确回 `effect:"unverifiable"` + "read the page again"。

- `dv/app.py` 新增 `_verify_page()`：page_* 先看上游回执 —— `page_navigate` 比 `url`（忽略末尾斜杠/片段，
  不猜重定向）对上才算 `verified:true`，出处 `verify: "upstream_url"`；上游说 `effect:"unverifiable"` 就
  如实 `verified:false` 但出处写 **`unverifiable`**（不再是误导性的 `verify_state`）；
  调用方给了 `expect` 时仍走 `verify_state`。
- 测试：新增 4 条单测（url 对上/对不上/末尾斜杠/click 如实 false），共 129 条。
- 真机：新增契约 **I13** → `navigate verified=True src=upstream_url | click_at verified=False src=unverifiable`；
  I 组 **12 通过 / 0 失败 / 1 跳过**（`reports/contract-20261114-0252.md`）。

## [0.9.18] — 2026-11-14

### 改：`screenshot` 一律落盘回路径，不再把 base64 塞进回执
现场复核：她的原话是"base64 被 `_shrink` 截断到 4000 字符"，**这条今天复现不出来** ——
`_shrink` 只对 list/dict 收缩，字符串原样通过（实测 18,780 字的 base64 完整通过、PNG 能解码）。
真实问题是另一件事：**回执里带着整张图的 base64**（几百 KB～几 MB），而且因为总长超预算被打上
`_truncated: true`（看着像被截了），远端拿到这种回执既费上下文又没法确认图是否完整。

- `dv/app.py`：`screenshot` 默认给一个 `.state/shots/shot-<ts>.png` 路径往下传（ad 的 CLI 本来就支持直接落盘），
  回执只留 `path/bytes/width/height/format`；provider 若仍回 base64（cua 系），dv 侧解码落盘后再换路径。
  想自己处理图片的调用方传 `inline=true` 才拿 base64。
- 效果（真机）：回执 **18,908 字 → 275 字**，图 14,085 字节落在磁盘上、PNG 头校验通过；
  走中继从远端拿到的同样只有路径、无 base64。
- 测试：新增 2 条单测（base64 落盘 / `inline=true` 仍回 base64），共 125 条；新增契约 **C14**。
  C 组整体 **11 通过 / 0 失败 / 2 跳过**（`reports/contract-20261114-0248.md`）。

## [0.9.17] — 2026-11-14

### 修：`read_text` 传 `app` 名不再必然失败
问题：`_read_text` 把 `args["app"]` 原样当 `window_id` 交给截图 provider → 抓空 → `provider_unavailable`
（"抓图失败（provider 不可用或窗口不在）"），看着像权限/引擎问题，其实是参数没解析。

- 新增 `_scope_for_capture()`：`window_id` / `app` / `screen` 统一归一 —— `app` 走 `_auto_scope`（本会话 launch 过的窗口 →
  该 app 唯一窗口 → 唯一聚焦窗口）；解析不出来就 `invalid_args` 并提示用 `list_windows` 拿 `window_id`，**不猜**。
- `_read_text` 与 OCR 自检（`_ocr_contains`）都走这条归一，两处不再各写一套。
- 测试：新增 2 条单测（`app` 解析成 `window_id`、同名窗口 → `invalid_args` 不猜），共 123 条。
- 真机：新增契约 **C13** `read_text(app=notepad.exe)` → `app→window_id=w-722226`，读到 71 字，OCR 447ms；
  C 组整体 **10 通过 / 0 失败 / 2 跳过**（`reports/contract-20261114-0245.md`）。
- 顺带把契约 C10 的 OCR 比对加了常见混淆归一（`l→1`/`O→0`/`S→5`…）：OCR 会把 `1` 认成 `l`，导致偶发假失败；动词本身仍是严格包含。

## [0.9.16] — 2026-11-14

### 备案：ref 的作用域是「一条 MCP 会话」，不是「一次调用」
复核清楚了三跳里到底哪一跳丢状态，结论是**不在 dv**：

| 实测 | 结果 |
|---|---|
| 同一条连接内：第 1 次 `snapshot` 拿 ref，下一次 tools/call 用它 | **可用**（`probe_relay_refs.py`：`verified:true`，`find` 读回命中） |
| 换连接（换进程） | `stale_ref` —— 锚点表随进程消失 |
| 上游句柄跨进程 | ad 的 `@s…:e1` 直接可用；cua 必须配原 `session`，而 dv 默认会话名带 pid → 换进程即失效 |
| 调用方生命周期 | 那台云 agent **每轮重开** `ssh … mcp_aggregator.py`：VPS `journalctl` 75 分钟内 406 条 `Accepted publickey`（≈134 条连接） |

- `dv/ref.py`：`stale_ref` 的报错（未注册 + TTL 过期两处）现在**带作用域说明**：同一条会话内可跨调用复用（300s TTL），换连接就没了，只能重新 `snapshot`/`find`。
- `ERRORS.md` 新增「ref 的作用域」一节；`ENTRY.md` 新增同名小节，写清调用方能做的两件事（让 MCP 服务器常驻 / 每条新连接重新 snapshot）。
- 顺手纠正一处**我差点写进文档的错**：dv 的 `batch` 里**没有** `$n.path` 串接（全仓没有这个实现），她报告里的 `$n.path` 是她自己 agent 运行时的机制。
- 测试：121 条（新增 2 条——`stale_ref` 必须说清作用域）。

## [0.9.15] — 2026-11-14

### 修：`page_prepare` 的 strategy 归一
问题：上游 `browser_prepare` 的 `strategy` **只吃对象** `{"kind": ...}`，文档只写了参数名不写形态；
传字符串被 schema 拒，报成 `cua 退出码 1`，报错里唯一线索是那句 `strategy.kind=existing_profile`。

- 合法 kind 从驱动二进制里核出来（不是猜的）：`existing_profile` / `isolated_new` / `isolated_named`。
- `dv/providers/cua.py` 新增模块级 `_strategy()`：`strategy="existing_profile"` 这类 **kind 简写归一成对象**
  （同一个概念的简写，不是第二套叫法）；未知 kind / 错误类型 → `invalid_args` 并**列出合法值**，不流到上游。
- `strategy=existing_profile` 缺 `window_id` 在本地就拒：上游要一个精确窗口的审批锚点，光给 pid 附着不上
  （这条以前只能从上游报错里反推）。
- 文档：`registry.json` 的 `page_prepare` 摘要写清形态（生成进 VERBS.md），`PROVIDERS.md` 观测段补一条。
- 测试：新增 `tests/test_page.py`（10 个用例）——归一、未知值、错误类型、缺 window_id、以及「非法参数绝不到上游」（拦 argv 验 payload）。
- 真机：`tools/probe_page_strategy.py` → **4/4 通过**。隔离 Chromium（pid 15444 / window 394864）上
  `strategy="existing_profile"` 附着成功（3.01s，`devtools_active_ports_file`，listener_pid=owner_pid），
  上游实际收到 `{"kind": "isolated_new"}`。

## [0.9.14] — 2026-11-14

### 修：页面动词的参数表与实现对齐
问题：`verbs/registry.json` 里 page_* 的 `params` 是**手写**的，从没和 `PAGE_MAP` 对过。
结果是文档写了 5 个实现根本不接受的键，其中 `binding` 被 `CuaDriverProvider.ref_fields_`
当成锚点字段去 `AnchorStore` 解析 → 一律报 `stale_ref`（看起来像句柄过期，实际参数不存在）。

- `verbs/registry.json`：11 个 page 动词的 `params` 改成**实现真正转发给上游的键**（以 `PAGE_MAP` 为唯一来源）：
  - `binding` → 全删；窗口作用域用 `pid`/`window_id`，页面链用 `target_id` + `tab_id`
  - `ref|focus` → `ref`（`page_type` 没有 focus 模式）
  - `option` → `value`/`label`（`page_select`）
  - `gesture`/`target` → `action` + `x/y/to_x/to_y/delta_x/delta_y`（`page_pointer`）
  - `dir` → `destination_root`（`page_download`）；`text` → `prompt_text`（`page_dialog`）
  - `page_prepare` 的 `returns` 从 `binding` 改成 `receipt`（它从不返回句柄，回的是 `prepared_pid` 等回执字段）
- `dv/providers/cua.py`：`ref_fields_` 去掉 `binding`——它从来不是锚点。
- `dv/app.py`：新增 `DEAD_PARAMS` + `_reject_dead_params()`，这类键**当场报 `invalid_args` 并附正确写法**，
  不再一路流到 ref 解析变成误导性的 `stale_ref`；动词自己声明了同名参数（如 `select` 的 `option`）照常放行。
- 测试锁死根因（`tests/test_docs.py`）：页面动词的参数表必须是实现接受的键的子集、且不许出现 `a|b` 伪参数。
  另加 3 个单测（`tests/test_app.py::TestDeadParams`）：`binding`/`focus` 被拒且报错里带正确写法、`select(option)` 不被误伤。
- 真机：`python tools/contract_run.py I` → **10 通过 / 0 失败 / 2 跳过（共 12）**，报告 `reports/contract-20261114-0128.md`。
  I06 `page_select(value)`、I08/I09 `page_pointer(action)`、I10 `page_dialog(prompt_text)` 全过 —— 反证旧文档里的
  `option`/`gesture`/`text` 三个键确实是死参数。

## [0.9.13] — 2026-11-13

### 加：契约执行器补上今天这批用例（72 → 76），整体回归通过
- 新增 4 个用例（`tools/contract_run.py`）：
  - **C08** `type` 不带 ref → 走 cua 向焦点输入（不再是 `stale_ref`）
  - **C09** `launch_app` 回执带 `window.id` + 真实 pid（UWP 跳板 pid 降级成 `launcher_pid`）
  - **C10** `read_text` OCR 读回刚写进 EDIT 靶子的标记
  - **C11** `paste_text` 中文粘贴 + OCR 确认（`verified:true`）
  - 顺带加了原生 EDIT 靶子的复用 helper（`_edit_window`，20s 内没起来就 skip）
- **整体回归结果**：`65 通过 / 0 失败 / 11 跳过（共 76）`，报告 `reports/contract-20261113-0238.md`。
  11 项跳过全是「如实拒绝」：`needs_foreground`/`denied`/上游 `unsupported_action`/没有运行中的浏览器 —— 没有一项是本轮改动引起的。
- 用例侧的一个真实教训：OCR 会把长数字串按光标与字距**断成几段**（`dvref1794508514` → `dvref1 79450851 4`），
  所以 C10 用「去掉非字母数字后包含」比对；`read_text` 动词本身仍然只做严格包含，不在动词里塞模糊逻辑。

## [0.9.12] — 2026-11-13

### 加：`paste_text`（剪贴板 + 物理 ctrl+v）——中文不再掉字
问题：cua 的 `type_text` 走 SendInput 直接打中文**会掉字**，微信实测 "微信通道实测" 落成 "信通"（ASCII 稳定）。
剪贴板粘贴不走键盘映射，中文原样进去。

- 新动词 **`paste_text`**（本地动词，`provider:"own"`）：`clipboard_set(text)` → 可选 `click_at=[x,y]` 落焦 → cua `press ctrl+v foreground`（SendInput）→ 可选 `contains` 走 OCR 确认。
  - `click_at` 用**绝对屏幕坐标**，由本地 ctypes 实现（`dv/input_win.py`）：ad 的 `mouse-click` 要 `--headed` 启动参数，cua 根本没有 `click_at`（`ACTION_NOT_SUPPORTED`），两头都靠不上。
  - 默认 `verified:false` + `extras.verify:"unverifiable"`（粘贴读不回来，不假装成功）；给 `contains`/`verify` 才走 OCR 判 `found`。
  - 副作用写进文档：**会覆盖剪贴板**、`click_at` 会**移动鼠标**；不点回车、不发送。
- 顺带修一个真 bug：cua 的 `press` 把 `"ctrl+v"` 原样塞进 `keys` → `invalid_arguments: unknown argument keys`；现在按 cua 的契约拆成 `key` + `modifiers`，并做键名归一（`Return→return`、`BackSpace→backspace`、`Esc→escape`…）。
- 真机（`tools/probe_paste_text.py`，微信）：`paste_text` 3.16s、`verified:true`、OCR `found:true`；`tesseract -l chi_sim+eng` 读回 "dv 适配层: 微信中文粘贴测试 2026"，**一个中文都没掉**。
- 契约新增 **C17 / C17b / C17c**；单测 99 → **104**；动词 73 → **74**。

## [0.9.11] — 2026-11-13

### 加：`read_text`（截图 + 本地 OCR）补上「没有无障碍树」的验证缺口
起因：微信（Qt）`snapshot` 回 0 个元素，动作回执只能给 `effect:"unverifiable"`，我为了确认字有没有进去，连着截了 5 次图交给视觉模型看——慢、贵、判定不确定。这一层之前没有工具。

- 新动词 **`read_text`**（本地动词，不走 provider 路由，`provider:"own"`）：
  - `window_id` / `app` / `screen` 抓图（复用 `ad screenshot` 的窗口级抓帧，**不受遮挡影响**）
  - 参数：`region=[x,y,w,h]`（图像坐标裁剪）、`lang`（默认 `eng`）、`psm`（默认 6）、`contains`（不区分大小写包含判定，回 `found`）、`keep`（保留 png 便于排障）
  - 回执：`text` / `lang` / `psm` / `region` / `elapsed_ms` / `engine` / `langs_available` / `source`
- `verify_failed` 的送达自查现在**两级**：先查 UIA 树；目标没有树（Qt/自绘）或树里查不到时，**降级到 OCR 自查**，仍然读不到才回 `delivered:null`。
- 新模块 `dv/ocr.py`：找引擎（`DV_TESSERACT` → `PATH` → 常见路径）、`TESSDATA_PREFIX` 兜底、可选 Pillow 裁剪。**找不到引擎抛 `provider_unavailable`，绝不返回空文本当成功。**
- 真机（`tools/probe_read_text.py`）：原生 EDIT 靶子 `read_text` 0.37s、OCR 95ms、`found:true`；微信窗口 `snapshot ref_count=0` 但 `read_text` 读出 662 字符。
- **能力边界（写进契约 C16b）**：白底黑字可靠；深色主题小字不可靠（实测把 `ocrprobe4681` 读成 `dvQR`）；中文小字会掉字 → 只能做「包含/前后差异」断言，不做精确相等。

### 新增文档：`DEPENDENCIES.md`
开源前必须留档的本机依赖清单（为什么做这个动词、要装什么、版本/路径/覆盖方式、缺了会怎样、能力边界、换机器的检查步骤）。单测 95 → **99**；动词 72 → **73**。

## [0.9.10] — 2026-11-13

### 加：`foreground=true` 走物理输入；`effect:unverifiable` 不再假装可验证（微信实测）
微信（`Weixin.exe`，Qt 4.x）是个硬骨头，实测结论：

| 事实 | 证据 |
|---|---|
| 两个 provider 的 `snapshot`/`find` 都是 **0 个元素** | ad、cua 各跑一次，`ref_count:0`；`find(text='文件传输助手')` 也 0 命中 |
| 元素级动词（`set_value`/`get`/`click(ref)`）在微信上**不可用** | 没有元素 = 没有 ref，不是报错而是空 |
| 定向 `press`（PostMessage）对 Qt **完全无效**，却回 `ok:true` | `press ctrl+a` + `BackSpace` 打两遍，输入框内容纹丝不动；回执 ok |
| `type` 的后台 PostMessage 路径**时灵时不灵** | 同样调用，有时落进输入框，有时一个字都不落 |
| 只有**物理路径**能真操作 | `ad mouse-click --headed --xy` 点输入框 → `cua type_text delivery_mode:foreground`（SetForegroundWindow+SendInput）→ `press_key return` → 消息真的发出去了 |
| SendInput 打**中文会掉字** | "微信通道实测" 落成 "信通"；ASCII 稳定 |

改动：
- `type` / `press` 支持 `foreground=true` → 透传 cua 的 `delivery_mode:"foreground"`（显式升级，绝不预判；cua 的 background 是强制的第一尝试）。
- `effect:"unverifiable"`（上游说"送出去了但读不回来"）→ `verified:false` + `extras.verify="unverifiable"`，message 提醒「重发会重复」。以前这种回执被算进 `verify_state` 分支，看不出是"没验"还是"验不过"。
- 真机验证：往「文件传输助手」发了一条 `dv adapter: wechat send test`，截图确认已发出、输入框清空。
- 单测仍 95 通过；`VERBS.md` 已重新生成（`type` 增 `foreground`）。

## [0.9.9] — 2026-11-13

### 修：Electron 写入「已送达却报 stale_ref，调用方重试导致重复输入」
- 复现（Hermes 自己的输入框 = Electron）：`set_value` 把文字写进去了（截图确认），回执却是 `code:stale_ref`。
- 根因三层，全在适配层：
  1. Electron 的输入框字进了 DOM，但 `ValuePattern` 读不到 → 上游回 `ACTION_FAILED: Post-action state does not match the requested change`；
  2. `errors.py` 把**所有** `ACTION_FAILED` 一刀切成 `stale_ref` 且标为可重试；
  3. `_call_with_retry` 见 `stale_ref` 就 `store.invalidate(ref)` + 刷新快照重来 → **第二次输入**，且调用方手里的 ref 被作废（所以 `get` 也跟着报 `stale_ref`）。
- 修：
  - 新增错误码 **`verify_failed`**（9 → 10 个）：动作**已送达**但写后状态没对上。映射规则排在通用 `ACTION_FAILED` 之前，**不可重试**（不在 `RETRYABLE`）。
  - 该错误的 `details` 明确带 `delivered:true` + `retry:"unsafe"`，message 直说「可能已经生效，重试会重复」。
  - 不再作废 ref → 后续 `get`/再写都能用同一个 ref。
- 真机验证（`tools/probe_electron_write.py`，Hermes 窗口）：
  - 搜索框：`attempts` **2 → 1**（以前第一次就误判 stale_ref 又重写一遍），`get` 同一 ref 正常
  - 消息输入框：`verify_failed` + `delivered:true` / `retry:"unsafe"`，只写一次；`get` 同一 ref **不再** stale_ref
- 契约新增 **C15 / C15b**；单元测试 91 → **93**；错误码文档 10 个（`ERRORS.md`/`README.md`/`ARCHITECTURE.md` 同步）。

## [0.9.8] — 2026-11-13

### 修：`launch_app` 回执只给跳板 pid、不给窗口
- 现象：`launch_app("notepad.exe")` 回 `pid=17240`，但 Win11 记事本是 UWP，窗口挂在 `pid=18140` 上，回执里**没有 window id** —— 调用方不知道该对着哪个窗口动作。
- 根因：认窗逻辑 `_remember_launched` 只在**带文件参数**时才轮询（注释假设「UWP 轮询也没用」），且认到的 window id 只写进内部 `_window_cache`，**从不进回执**。
- 修：
  - launch 前先记该应用**已有**的窗口 id（`_pre_launch_window_ids`），启动后轮询 ≤ ~2.5s（窗口晚出现是常态），认窗优先级：pid 命中 → 启动后**新出现**的窗口 → 标题里的文件名
  - 回执加 `window{id,pid,title,app_name}`；当上游 pid ≠ 窗口 pid 时给 `pid_is_launcher:true` + `launcher_pid`，并把 `pid` 换成**真实窗口 pid**
  - 没等到窗口就如实写 `window:null` + `window_absent:true`，不假装
- 真机 A/B（`tools/probe_launch_window.py`，记事本）：修前回执 `pid=14704, window=null`（真实窗口 w-1377162/pid 7788）；修后 `window.id=w-1312320`、`pid=14760`、`launcher_pid=4592`，与 `list_windows` 完全一致。
- 契约新增 **C14 / C14b**；单元测试 89 → **91**。
- 遗留：`launch_app` 的 `verified` 仍表示「上游说起来了」，窗口有没有出来看 `window`/`window_absent`（服务类启动本来就没有窗口，不宜用窗口有无当 verified）。

## [0.9.7] — 2026-11-13

### 修：`set_value` 上游已确认写入，回执却 `verified:false`
- 根因：`_verify()` 只认 `verify_state` 能力。ad 没有这个能力（它的 `is` 动词要一个 ref，拼不出来），于是**所有 ad 动作动词**都走 `return False` —— 哪怕上游回执里明写着 `post_state.value` 已等于请求值、`steps[0].verified=true`。
- 修：`_verify()` 变成三级：窗口几何 → `verify_state`（若有）→ **上游回执自带的证据** → 如实 False。证据按这个顺序读（都是 ad 实测回执里的字段）：
  1. `post_state.value` vs **请求的 value**（`set_value`/`clear` 专用，对上才算）
  2. `steps[].verified` 全 true（任一 false → 不算）
  3. `disposition.delivery == "delivered_verified"`（反之 `delivered_unverified`/`not_delivered` → 明确不算）
- 出处也一并给出来：回执 `extras.verify = verify_state | upstream | frame_reread | not_attempted | verify_state_failed`。以前只有一个恒定的 `not_attempted`，调用方分不清「没人校验」和「校验没过」。
- 真机 @ F4（WPF 靶子）：`set_value("ZZZ")` → `verified:true extras.verify=upstream`；`click(复选框)` 上游回 `delivered_unverified` → 仍 `verified:false`（没有为了好看而放宽）。
- 契约新增 **C13 / C13b**；单元测试 83 → **89**。

## [0.9.6] — 2026-11-13

### 修：`type` 不带 ref 报 `stale_ref「缺少已解析的 provider 句柄」`
- 根因：ad 的 `type` 上游强制 `<REF>`（`type <REF> [TEXT]`），没 ref 时构造器拿不到句柄，抛的却是 **stale_ref** —— 调用方会以为自己手上的 ref 过期了，其实根本没给 ref。
- 修：无 ref 时**点名 cua**（`type_text` 有 pid/desktop 级路径：`PostMessage(WM_CHAR)` 到目标进程的焦点控件，不抢焦点）。有 ref 时仍留在 ad（ref 的句柄是 per-provider 的，不跨 provider 乱用锚）。
- 真机两条路径都验了（`tools/probe_type_no_ref.py`）：
  - **原生 Win32 EDIT**（新靶子 `fixtures/win32_edit_target.pyw`）：`type(text="hello", window_id=…)` 无 ref → `ok:true provider:cua`，读回 `'hello'`，目标 `is_focused=false`（没抢焦点）
  - **WPF/XAML 文本框**：如实回 `needs_foreground`（XAML 的输入栈不吃后台 WM_CHAR，要么给 `element_token` 用 `set_value`，要么允许前台）—— **不再是 stale_ref**
- 顺带把「调用方少给参数」从别的码里摘出来：新增错误码 **`invalid_args`**（8 → 9 个）。ad 的 14 处构造器（缺 `ref`/`combo`/`x,y`/`app`/`steps`）、cua 的 `_Missing` 与 `get/is` 缺 token，全部改报 `invalid_args`。
- 契约新增 **C12 / C12b**；单元测试 78 → **83**。
- 已知限制（没动）：带 ref 的 `type` 仍走 ad，而 ad 的 `type` 需要 `--headed`，严格 headless 下会回 `denied` —— 写文本请用 `set_value`。要根治得做「跨 provider 的锚重定位」（ref 是内容锚，可在 cua 侧用同一 anchor 重新定位），那是下一轮的事。

## [0.9.5] — 2026-11-13

### 修：`close_app` 超时却报 `unsupported_action`
- 根因：上游超时回的是 `{"code":"TIMEOUT","message":"Operation exceeded its deadline"}`（实测 5.06s），映射表里没有 timeout 规则 → 落进默认的 `unsupported_action`。调用方会以为「这个动作做不到」，其实只是目标没在时限内退出。
- 修：
  - `ERROR_CODES` 增加 **`timeout`**（7 → 8 个码），`ERRORS.md` 同步（含义/下一步/不自动重试）
  - 映射规则：`exceeded its deadline` / `超时` 提前匹配；通用 `timeout` / `timed out` 放在 `not_visible` **之后**，别抢走 wait 的「did not match within」（那是目标没出现，语义不同）
  - `_fail_from` 现在把上游 `suggestion` 一起带进 message —— close-app 的「The target application may be busy or unresponsive」是调用方唯一的下一步线索
- 真机 A/B（`tools/probe_close_timeout.py`，tkinter 靶子忽略 WM_CLOSE）：修前 `unsupported_action`、修后 `timeout` + 上游原文，窗口确实还在（不谎报已关）。要强关由调用方显式传 `force`。
- 契约新增 **C11**；单元测试 78（映射用例 +3）。

## [0.9.4] — 2026-11-13

### 修：`find` 零命中回 `ok:true verified:true observed:{}`
- 根因：回执只在 `refs` 非空时才写 `refs`/`ref_count`，零命中就什么都不写 → 调用方分不清「没命中」和「命中但没注册上」。
- 修：元素类动词（snapshot/find/query）**永远**回 `refs` + `ref_count`；另加 `matched`（上游命中总数）。`matched != ref_count` 即说明命中了但有同锚冲突（降级成 `ambiguous_ref`），这种以前也长得像「没找到」。
- 保留 `ok:true`：查不到是有效答案，不是错误（若改报 `not_found` 之类的错误码，调用方会把一次正常搜索当成失败处理）。
- 真机（Hermes 自己的窗口，只读）：`find(name=绝对不存在的元素zzz)` → `{refs:[], ref_count:0, matched:0}`；`find(name=Hermes)` → `matched:7 ref_count:7`。
- 契约新增 **B10**；单元测试 75 → **78**。

## [0.9.3] — 2026-11-13

### 修：`find` 覆盖了 snapshot 注册的 ref
- 根因：`AnchorStore.register_snapshot()` 每次整体替换该 provider 的 anchor 表。`find`/`query` 只回**命中**的那几个元素，于是「snapshot 拿 ref → 动作 → find 查一下 → 再用原 ref」里原 ref 被清掉。
- 修：`register_snapshot(..., merge=True)` 追加注册（新增 `app.PARTIAL_ELEMENT_VERBS = find/query` 走 merge）。合并规则：
  - 本次唯一的锚 → 覆盖同锚旧项，并解除该锚旧的冲突
  - 本次命中多个同锚元素 → 该锚降级为 `ambiguous_ref`（不许猜）
  - `snapshot`（整棵树）仍是整体替换：树上没有的元素理应失效
- 实测（`tools/probe_ref_merge.py`，WPF 靶子）：修复前原 ref 能用但**靠内部重试兜**（`extras.attempts=2`，中间白跑一次全量快照）；修复后 `attempts=1`。这个「靠重试兜」正是调用方收到 stale_ref 后重复写入的来源。
- 契约新增 **B09**；单元测试 71 → **75**。
- 顺带：`find` 零命中时不再把 anchor 表清空（merge 空列表 = 不动）。

## [0.9.2] — 2026-11-13

### 修：`press` 的按键打到当前前台窗口，不是目标窗口
- 根因：`_b_press` 把 scope 丢了，只发 `press <COMBO>`。上游**不带 scope 时走全局按键**（回执 `data.action="press"`），落点是当前前台窗口 —— 实测打进了刚弹出的终端。
- 修：
  - `_b_press` 带上 `--app/--window-id`：上游改为**定向投递**（回执 `data.action="press_key"`）
  - 新增 `_foreground_guard()`（发键之前跑）：
    - 无 scope → `needs_foreground`，除非显式 `foreground=true`；**一次键都不发**
    - 有 scope 且 headed（物理按键）→ 先比对 `list-windows` 的 `is_focused`，前台与目标不一致就回 `needs_foreground`，不发键
    - 有 scope 且非 headed → 定向投递，不依赖焦点（实测目标 `is_focused=false`、前台是别的窗口，键照样进得去）
  - `errors.map_upstream` 补 `needs_foreground` 前缀规则 —— 原来适配层自己这个前缀落到 `unsupported_action`，正是上游报告的错误码。
- 契约：C03/C05 改成带 scope；新增 **C05b**（无 scope → `needs_foreground` 且目标内容不变）、**C05c**（目标不在前台 → 定向投递仍生效、前台不受影响）。`VERBS.md` 重新生成（press 参数 = `combo/app/window_id/foreground`）。
- 探针：`tools/probe_press_scope.py`（WPF 靶子：写 AAA → 无 scope 被拒且仍是 AAA → 定向 ctrl+a + delete → 空串）。
- 单元测试 64 → **71**。
- 顺手修文档：`ERRORS.md` 写的是「`needs_foreground` 不自动重试」，与 `RETRYABLE`/config 不符（实际重试一次，且落点校验在发键前，重试不会重复发键）。

## [0.9.1] — 2026-11-13

### 修：每次 dv 调用都弹一个控制台窗口并抢焦点
- 根因：ad/cua 都是**控制台子系统** exe（`PE subsystem=3`）。父进程**没有控制台**时（relay / MCP 聚合器 / 计划任务），Windows 会给子进程新分配一个控制台 —— Win11 由 WindowsTerminal 承接，于是每次调用弹一个窗口、标题是该 exe 的全路径、并抢焦点；窗口关掉即进程结束，所以下次还是冷启。
- 修：`dv/providers/base.py` 的 `CliProvider.run_raw()` 统一加 `creationflags=CREATE_NO_WINDOW`。ad 与 cua 共用这一个底座，一处生效。
- 验证：新增 `tools/probe_console_window.py`（用 `pythonw.exe` 起**无控制台**父进程，50ms 密集采样，枚举**全部**顶层窗口）
  - 不带修复：新增 2 个可见窗口，标题 `\vendor\bin\ad\agent-desktop-win32-x64.exe`，前台被抢 → 与报告现象一致
  - 带修复：新增可见窗口 0、前台不变，回执仍 `ok:true verified:true`
- 回归范围：`ad` 已验；`cua` 未覆盖（`\\.\pipe\dv-cua` 上的 daemon 当前没在跑，与本次改动无关），起 daemon 后需补测。
- 遗留：报告里「改常驻」这次没做 —— 先消窗；单次 ad 调用本身是 0.5s 量级，常驻的作用要另算。

## [0.9.0] — 2026-11-12

### 新增：入口层（P4）
- `dv/entry/mcp.py`：stdio MCP 服务，只暴露 **2 个工具**——`dv(verb, args)` 和 `dv_verbs(query)`
- `python tools/dv.py serve` 起服务；`DV_CALLER` 定调用者名，`DV_TIMEOUT` 定总超时（默认 180s）
- **会话隔离**：会话名 = `<caller>__<子会话>`，ad 的 `--session` 在上游强制 ref 作用域，A 的 ref 拿到 B 那里用 → `stale_ref`（实测）
- **写锁**：`App.WRITE_VERBS`（动作类 + launch/close/session）串行，读并行
- **超时兜底**：超时也回同结构回执，不把 MCP 会话挂死
- 目录支持中文说法（"输入" → `type`/`set_value`），`verbose` 带参数表与路由
- 官方 `mcp` 客户端库互通实测：协商 `2025-11-25`、`tools/list`、`tools/call`、`isError` 全通

### 修
- `SNAPSHOT_NOT_FOUND` 映射成 `stale_ref`（原来落到 `unsupported_action`，语义错）
- ad 的 `--session` 字符集限制（只认 `letters/numbers/-/_`）→ 会话名净化

单元测试 48 → **64**；`ENTRY.md` 记录入口的 24 个工具与旧 89 的对照。

## [0.8.0] — 2026-11-12

### 新增（补齐空动词：72 个动词全部有实现）
- 窗口几何：`move_window` / `resize_window` / `minimize` / `maximize` / `restore`（ad，cua `set_window_frame` 作后备）
- 壳层：`list_surfaces`（window_id → app 反查）、`open_system_surface`
- 输入：`key_down` / `key_up`（上游 stateless 模式不支持，如实报 `unsupported_action`）、`drag`（ad 要 headed，cua 归 `needs_foreground`）
- 读取：`zoom`（cua，先预热截图，结果落盘 `.state/zooms/`，回执只留路径+尺寸）
- 元动词：`provider.health` / `provider.session` / **`provider.install`（内置：按 vendor/manifest.json 校验 sha256+size）**
- 页面：`page_click_at`
- **窗口类回执自校验**：`FRAME_VERBS` 动作后重读 `list_windows` 比对 bounds/minimized，`verified` 不再恒为 False
- **路由 `prefer`**：registry 里可指定某动词优先某 provider（drag/zoom/page_click_at → cua）
- cua provider 修三处真问题：lifecycle session 轮换、`zoom/drag` 截图预热、「外层 ok 但 data 带 code」判为失败

### 契约
**72 项 → 61 通过 / 11 跳过 / 0 失败**（K01–K05、K08–K10 全绿）
单元测试 39 → **48**

## [0.7.0] — 2026-11-12

### 新增
- daemon 权限姿态可配置：`providers.cua.permission_mode` / `dangerously_bypass_approvals` / `grants`，由 `tools/cua_daemon.py` 拼参数
- 当前姿态 **standard + `--grant existing-profile`**：允许附着用户已在跑的浏览器，其余边界不动
- I01 用例加强：附着前后比对 profile 文件数与最新 mtime，并核对上游 `side_effects.copied_profile_data / created_profile`
- 契约执行器自动起本地页面服务（8765），I 组不再依赖手工起服务

### 契约
**61 项 → 54 通过 / 7 跳过 / 0 失败**（I01 通过：附着 msedge，`copied_profile_data=False`）

### 实测结论
- `--grant` 只在 standard 模式有效；unrestricted 需额外 `--dangerously-bypass-approvals`
- **下载放不开**：`browser_download` 的确认在 host 层，unrestricted + bypass 仍拒绝；`destination_root` 还要「事先批准的规范目录」。要支持得自己当 MCP host

## [0.6.0] — 2026-11-12

### 新增（I 组：页面动词 / P3）
- cua 页面通道接线：`browser_prepare / get_browser_state / browser_navigate / browser_click / browser_type / browser_select / browser_set_input_files / browser_pointer / browser_dialog / browser_download`
- 页面 ref（`p<snapshot>:<i>`）接入 anchor 体系：`page_state` 像 snapshot 一样注册 anchor，`page_click(ref=…)` 自动解析
- 靶子页 `fixtures/pages/index.html` + `unload.html`；契约执行器自动起 `127.0.0.1:8765` 静态服务
- **I 组跑在驱动自己的隔离 Chromium 上**（`isolated_new`），不碰用户浏览器与 profile

### 契约
**61 项 → 53 通过 / 8 跳过 / 0 失败**（I02–I10、I12 全绿：导航/点击/输入/下拉/上传/hover/双击/dialog/坐标点击）

### 实测账新增 8 条
页面 ref 命名空间、每次读都换 ref、`query` 需 semantic_v2、下载需 host 确认、pointer action 枚举、隔离浏览器、进程堆积、state 要 pid+window_id

## [0.5.0] — 2026-11-12

### 新增（F 组：通知 + 剪贴板）
- ad 通知动词接线：`list_notifications` / `dismiss_notification` / `dismiss_all_notifications` / `notification_action`（索引 1 基，自动补 `--expected-app/--expected-title`）
- ad 剪贴板：`clipboard_set(type≠text)` 如实报 `unsupported_action`（它只能写文本）
- cua 剪贴板：`clipboard_write {text|image_path|file_path}`、`clipboard_read {include_text}`
- **错误映射修正**：`_fail_from` 以前只取 `error.message`，把 `POLICY_DENIED` 这类只存在于 `code` 里的信息丢了；现在 `code: message` 一起送映射表
- 映射表补：`notification center` → `needs_foreground`

### 契约
**49 项 → 43 通过 / 6 跳过 / 0 失败**

### 亮点用例
F05：ad 写图片剪贴板 → `unsupported_action`（符合语义）→ 点名 cua 写入 → 用 ad 读回 32×32 PNG（跨 provider 交叉验证）

## [0.4.0] — 2026-11-12

### 新增（D 组：状态型控件 + cua provider 重写）
- WPF 靶子 `fixtures/state_app_wpf.ps1`（标题 `dv-state-fixture`，状态同步写进窗口标题）
- cua provider 重写：`session` 全链路透传、`window_id` 整数映射、`pid` 反查、`tree_format: elements`、`include_screenshot: false`
- cua 动作映射：`toggle/expand/collapse/select` → `click(action=…)`；`get/is` → 读一次窗口按 token 取属性
- **跨 provider 点名**：`app.call(verb, provider="cua")`，显式指定不降级（router.force）
- ad `TIMEOUT` 映射为 `not_visible`；`was not found with exact process identity` / `no matching window found` → `stale_ref`（可重试，重试前清窗口缓存）

### 契约
**44 项 → 41 通过 / 3 跳过 / 0 失败**（D01–D06 全绿，其中 D05 是 ad 失败→cua 成功→ad 复核的跨 provider 用例）

### 实测账新增 7 条
ad：RadioButton 三种语义动作全超时、`wait --text` 只搜最前台、WPF 树收起后子节点仍在、WPF ComboBox 读不回值
cua：session 不传 token 立刻失效、window_id 是自家整数、必须带 pid、单选只有 select、effect 可能 unverifiable、关掉截图省 payload

## [0.3.0] — 2026-11-12

### 新增（H 组：会话与批量）
- ad 构造器：`session start/end`、`cursor-overlay enable|disable`、`trace export`、`batch <JSON>`
- `batch` 支持 `steps` / `stop_on_error` / `timeout_ms`，步内 `ref` 自动换成 provider 句柄并改名为 `ref_id`
- `--session` 全局透传（除 session_start/end 自身）
- anchor 表按 **(provider, session)** 分区：会话内快照不再覆盖默认命名空间
- 窗口缓存失效（窗口没了）映射为 `stale_ref` → 自动清缓存并重试一次
- `batch_script` 走 cua `run_script`：`return 1+1` 实跑返回 `value: 2`

### 契约
**38 项 → 35 通过 / 3 跳过 / 0 失败**（新增 H01–H06 全绿）

### 实测账新增 6 条
batch 字段名要 `ref_id`、batch 失败信封仍 ok:true、会话快照绑会话、cursor-overlay 需活会话、单实例应用 launch 不开新窗口、trace export 26KB HTML

## [0.2.1] — 2026-11-12

### 修正：launch_app 白等 10 秒
- 实测 `launch` 会**阻塞满 `--timeout` 才返回**（`cmd.exe` 给 4000ms → 实测 4090ms；给 12000 → 12084ms），与冷启动、应用类型都无关
- 小 timeout（300/800/1500ms）也照样返回 `pid`，所以默认值从 10000 降到 **1200**（要等窗口用 `activate=true` → 5000，或显式传 `timeout_ms`）
- `_remember_launched` 只在带文件名参数时才轮询认窗（UWP 窗口挂在共享宿主 pid 上，没标题线索时轮询是白等）
- 契约耗时：C00 10.2s → **1.6s**，C03 12.5s → **2.4s**

### 最终数字
契约 **32 项 → 29 通过 / 3 跳过 / 0 失败**（新增 B00 专用靶子窗口）

### 修正：回执与靶子
- 最小化窗口截图 → `not_visible`（原来错记成 `unsupported_action`）
- B 组改用 `B00` 自己拉起的 explorer 窗口（用户窗口的布局/最小化状态不可控，是假失败源）
- 契约执行器会先确保我们的 cua daemon 起着，不再因为「昨晚手动停了」而假失败

## [0.2.0] — 2026-11-11

### 新增（P2 真实 UI 契约跑通）
- `launch_app` 动词（ad `launch` / cua `launch_app`），动词表 70 → **71**
- 自动 window 作用域：给了 `app` 没给 `window_id` 时，按「本会话 launch 的 pid」或「带文件名的窗口标题」锁定窗口，解决同名应用多窗口的 `AMBIGUOUS_TARGET`
- 回执 `data` 超长时保留结构摘要（`count` + `sample`）而不是丢弃
- 元素类动词（snapshot/find/query）不再把原始树放进回执 —— 原始树含上游句柄
- `tools/contract_run.py`：契约用例执行器，产出 `reports/contract-<时间>.md|.json`
- `tools/cua_daemon.py`：起我们自己的 0.46.1 daemon（`\.\pipe\dv-cua`，不碰系统里的 0.6.8）

### 修正（真机跑出来的）
- `is` 的 state 是 `--property`，不是位置参数
- `wait` 只接受一种模式；超时用 `--timeout`（`--wait-timeout` 只配 `--wait-for`）
- `get` 的属性是 `--property`
- ad 用非 0 退出码返回**结构化错误**，不能当传输失败丢掉
- 映射表补：`did not become foreground` → `needs_foreground`、`more than one window matches` → `ambiguous_ref`、`did not match within` → `not_visible`

### 契约结果
28 通过 / 0 失败 / 3 跳过（跳过均因「后台进程不能抢前台」，适配层如实报错）

## [未发布]

### 计划中
- P2：把 `CONTRACTS.md` 的 A–H/J 组在真实 UI 上跑通
- P3：浏览器 `page_*` 通道打通（含 `existing_profile` 附着）
- anchor 表按 (provider, window_id) 分区

## [0.1.0] — 2026-11-11

### 新增（P1 适配层）
- `dv/` 包（Python 3.11，零第三方依赖）：
  - `registry.py` 动词表读取与覆盖统计
  - `ref.py` 内容锚（role + 归一化名字 + 祖先路径）→ anchor；注册/解析/冲突/失效；进度类文本归一化
  - `errors.py` 7 个错误码 + 上游映射（未知错误不伪装）
  - `receipt.py` 回执结构（`ok`/`verified`/`observed`）
  - `router.py` 按顺序与能力路由，健康不合格即剔除
  - `middleware.py` redact / approve / record + RetryPolicy
  - `app.py` 对外统一入口，含"stale_ref 刷新快照后重试一次"
  - `providers/ad.py` agent-desktop（已核对 20 个动词的 CLI 参数，其余显式 unsupported）
  - `providers/cua.py` cua-driver（`call <tool> <json>`，支持 `--socket` 指向自有 daemon）
  - `providers/fake.py` 测试用脚本化 provider
- `tools/dv.py` 本机命令行（verbs / health / snapshot / call）
- `tests/` 34 项单元测试（Python 3.11 全绿）
- `config.example.json`

### 验证
- `ad` provider 实跑通过：`health`、`snapshot app=explorer.exe`（返回 21+ 个 ref）、`find text=文件`
- `cua` provider 如实报 `provider_unavailable`（系统 daemon 0.6.8 无 `health_report`，与预期一致）

## [0.0.1] — 2026-11-11

### 新增
- 动词表 `verbs/registry.json`（70 个动词，14 个分组，`page_*` 11 个）
- `VERBS.md` 生成器（`tools/gen_verbs_doc.py`，带 `--check` 供 CI 校验）
- 契约文档：`ARCHITECTURE.md`（ref/回执/路由/中间件）、`ERRORS.md`（7 个错误码 + 上游映射）、`GLOSSARY.md`（名词表）
- provider 文档与固定版本基线：`PROVIDERS.md`、`vendor/manifest.json`（含 SHA256）
- `tools/fetch_vendor.py`：下载 + 校验 + 回填 manifest
- 契约测试设计：`CONTRACTS.md`（3 个靶子 / 71 项用例）
- 许可：本项目 Apache-2.0；第三方义务见 `THIRD_PARTY_NOTICES.md`

### 说明
- 本版只有文档、动词表与 vendor 基线，**没有可执行实现**。
- 二进制约 98MB，不进 git；由 `tools/fetch_vendor.py` 从官方源拉取。
