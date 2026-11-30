# 契约测试（CONTRACTS）

测试对象是**动词**，不是上游工具名。换 provider、升级 provider，这套用例必须照样跑、结果照样一致。

## 三个靶子（fixtures）

| 代号 | 靶子 | 用来测什么 | 准备 |
|---|---|---|---|
| **F1** | 资源管理器，打开 `<repo>\fixtures` | 树结构、窗口几何、图标类无名元素、键盘导航 | 无 |
| **F2** | Edge 普通页（`example.com` 或本地静态页） | 页面读取、地址栏输入、tab 操作、不依赖登录 | 无 |
| **F3** | Edge 抖音页（搜索页 + 视频详情页） | 真实密集页：无名图标、`role=option`、自动播放导致节点重建、评论区 | 需登录态；**只读为主**，写操作人工确认 |

三条硬规定：

1. 测试**不得**触发任何有副作用的外部动作（点赞、发布、下单）。需要验证写操作时，用 F1 的本地文件重命名代替。
2. 测试**不得**启动带 `--user-data-dir` 指向真实 profile 的浏览器。
3. F3 的登录态由使用者提供；测试自己不做登录。

## 实现状态（2026-11-26）

已落地 **87 项**（A/B/C/D/E/F/G/H/I/J/K 组，I 组用隔离浏览器，K 组补窗口几何/缩放/元动词、J 组补契约 v0.5 自检），跑法 `python tools/contract_run.py`，报告落在 `reports/`。

| 结果 | 数量 | 说明 |
|---|---|---|
| 通过 | 77 | 含 `J01~J06`、`J08~J13` 契约自检、`K01~K04c` 窗口读回、D/I 组与 `C11` `paste_text` OCR（加渲染等待重试） |
| 跳过 | 10 | C02 坐标点击 / C04 物理键入 / E02 前台窗口切换 / F01–F03 通知 / I01 附着已有浏览器 / K06 / K07 / K11 —— 均为无头策略或无运行中目标下的如实拒绝/跳过，不伪造通过 |
| 跨 provider | 1 | D05：ad 三种动作全部超时 → 点名 `cua` 的 `select` 成功 → 再用 ad 复核 |
| 失败 | 0 | |

I01 在有运行中的 Chromium 实例时可通（daemon 以 `standard + --grant existing-profile` 运行，附着后 profile 未被复制/新建）；`page_download`（原 I11/I12）已按 R-013/T-048 删除。

### K 组：窗口几何 / 缩放 / 元动词（11 项）

| 用例 | 验什么 | 结果 |
|---|---|---|
| K01/K02 | `move_window` / `resize_window` 后重读 bounds 比对 | ✅ 坐标与宽高都对上，回执 `verified=True` |
| K03 | `minimize` 后读回窗口状态（是否最小化），`restore` 后读回窗口状态（是否已还原） | ✅ |
| K04 | `maximize` 后读回窗口状态（是否最大化），`restore` 后读回窗口状态（是否已还原） | ✅ |
| K04b | `maximize` 后读回窗口状态（`readback`，是否最大化） | ✅ |
| K04c | `restore` 后读回窗口状态（`readback`，是否已还原） | ✅ |
| K05 | `list_surfaces` 只给 window_id 也能解析出 app | ✅（powershell 多实例时上游报 `ambiguous_ref`，用单实例兜底验证 builder） |
| K08 | `zoom` 裁剪放大并落盘 | ✅ jpeg 308x164 → `.state/zooms/` |
| K09 | `page_click_at` 视口坐标点击 | ✅ |
| K10 | `provider.health/session/install` | ✅ cua 0.46.1、session active、ad sha256 校验通过 |
| K06/K07/K11 | 打开开始菜单 / 按住键 / 拖拽 | ⏭️ 无头下分别 `denied` / `unsupported_action` / `needs_foreground`，如实拒绝 |

### I 组跑在隔离浏览器上

`browser_prepare {allow_launch: true, profile: {mode: "isolated_new"}}` —— 驱动自己起的临时 Chromium，profile 用完即弃（`copied_profile_data: false`）。靶子页是 `fixtures/pages/*.html`，由 `python -m http.server 8765 --directory fixtures` 提供（浏览器拒绝 `file://`）。

### D 组为什么自己做靶子

`fixtures/state_app_wpf.ps1` —— WPF 窗口，标题 `dv-state-fixture`，含复选框/单选组/下拉框/树/文本框。
不用「文件夹选项」这类系统对话框：D 组会真的改控件状态，动系统对话框等于改用户设置。
WinForms 版本（`state_app.ps1`）保留作对照：它的单选与下拉不支持 UIA pattern，ad 直接失败。

### 靶子陷阱（踩过的）

| 陷阱 | 说明 |
|---|---|
| **Win11 记事本所有窗口共用一个宿主进程** | 按 pid 杀会把用户自己打开的记事本一起关掉（2026-11-11 实际踩到）。清理测试窗口必须按 `window_id`，或者干脆别杀 |
| UWP 记事本的正文不支持语义输入 | `type` 报 `Target is not actionable` → `unsupported_action`；写内容用 `set_value` |
| `launch` 会阻塞满 `--timeout`，不是冷启动 | 每次 launch 白等就是在这里；默认给 1200ms，要等窗口用 `activate` |
| 别拿用户在用的窗口当靶子 | explorer 被最小化/改了布局就是假失败；用 `B00` 我们自己拉起的窗口 |
| 同名应用多窗口 → `AMBIGUOUS_TARGET` | 适配层会自动用「本会话 launch 的 pid / 带文件名的标题」锁定 window_id；锁不上就报 `ambiguous_ref` 附候选，不猜 |

## 用例格式

```
[编号] 动词(args) @ 靶子 → 期望
```

例：
```
[C07] click(ref=铅笔) @ F3 → ok, verified=true, observed 出现"编辑资料"
```

## 待测清单

### A. provider 层（先跑，全部依赖它）

| # | 用例 | 期望 |
|---|---|---|
| A01 | `provider.install(ad, 1.2.0, <sha256>)` | 校验通过；篡改 hash 时必须拒绝 |
| A02 | `provider.install(cua, 0.46.1, <sha256>)` | 同上 |
| A03 | `provider.health(ad)` @ 冷启动 | 返回 `ok`；杀掉进程后能自愈 |
| A04 | `provider.health(cua)` @ 冷启动 | 返回 `ok`；daemon 重启后能自愈 |
| A05 | `provider.session(ad)` @ session 1 | `windows_visible=true` |
| A06 | `provider.session(ad)` @ session 0 | 明确返回 `provider_unavailable`，**不是**空数组 |

### B. 读（read）

| # | 用例 | 期望 |
|---|---|---|
| B01 | `snapshot(app=explorer)` @ F1 | 树非空；`interactive_only` 与全量两种模式都通 |
| B02 | `find(role=button, name="刷新")` @ F1 | 命中 1 个 ref |
| B03 | `find(text="客户端")` @ F3 | 命中 ≥1，且不依赖全量快照 |
| B04 | `query("评论")` @ F3 | 返回祖先链完整 |
| B05 | `get(ref, "bounds")` @ F1 | 返回四元组，落在窗口范围内 |
| B06 | `is(ref, "enabled")` @ F1 | 返回布尔 |
| B07 | `screenshot(app=explorer)` @ F1 | 产出 PNG，尺寸与窗口一致 |
| B08 | `zoom(rect)` @ F3 | 放大图能看清按钮图标（人工判读一次） |
| B09 | `snapshot` 拿 ref → `find` 查另一个元素 → 再用**原 ref** 动作 | 原 ref 仍可用，且回执 `extras.attempts=1`（不许靠 stale_ref 重试兜） |
| B10 | `find` 查一个不存在的名字 | `ok:true` 但 `observed = {refs:[], ref_count:0, matched:0}`（不是空的 `{}`）；命中全同锚时 `ref_count:0` 而 `matched>0` |

### C. 点击与写入（act / write）

| # | 用例 | 期望 |
|---|---|---|
| C01 | `click(ref=链接)` @ F2 | ok + verified；页面跳转 |
| C02 | `click_at(x,y)` @ F1 | ok；**不抢焦点**（前台窗口不变） |
| C03 | `set_value(地址栏, url)` + `press("return", window_id=窗口)` @ F2 | 导航成功；`observed.title` 变化 |
| C04 | `type(text)` @ F2 搜索框 | 中文不乱码 |
| C05 | `press("ctrl+t", window_id=窗口)` / `press("alt+left", window_id=窗口)` @ F2 | 均生效 |
| C05b | `press("ctrl+a")` **不带** app/window_id，前台是别的窗口 | `needs_foreground`；目标窗口内容不变（一次键都没发） |
| C05c | `press("ctrl+a", window_id=目标)`，目标窗口**不在前台** | ok；键仍送进目标（定向投递不依赖焦点），前台窗口不受影响 |
| C06 | `key_down("shift")` + `click(ref)` + `key_up("shift")` @ F1 | 多选生效 |
| C07 | `clear(ref=输入框)` @ F2 | 值为空串 |
| C08 | `double_click` / `right_click` @ F1 | 分别打开文件、弹出菜单 |
| C09 | `hover(ref)` @ F3 | 触发悬停态（对比前后截图） |
| C12 | `type(text)` **不带 ref**，目标 = 原生 Win32 EDIT @ F4 | ok；provider=cua；文本读回一致；目标窗口**不获焦点** |
| C12b | `type(text)` **不带 ref**，目标 = WPF/XAML 文本框 | `needs_foreground`（XAML 不吃后台 WM_CHAR）——不许回 `stale_ref` |
| C17 | `paste_text("dv 粘贴通道实测 2026", window_id, click_at=[x,y], contains="2026")` 打微信输入框 | `ok:true`、`verified:true`、`extras.verify:"ocr"`；输入框里中文**无掉字**（SendInput 直打会掉成"信通"） |
| C17b | `paste_text` 不带 `contains` | `ok:true` 但 `verified:false` + `extras.verify:"unverifiable"`（粘贴本身读不回来，不假装成功） |
| C17c | `paste_text` 时剪贴板写失败 / 物理粘贴送不出去 | `provider_unavailable` / `needs_foreground`，且**不点回车、不发送** |
| C16 | `read_text(window_id, contains="ocrprobe4681")`，目标 = 原生 Win32 EDIT 靶子（白底黑字） | `ok:true`、`found:true`、`observed.data.text` 含该标记、`provider:"own"`；总耗时 < 1s |
| C16b | `read_text` 打**深色小字**窗口（WPF 深色靶子） | 允许 `found:false` —— OCR 能力边界，不许为了"通过"放宽成模糊匹配 |
| C16c | 本机没装 Tesseract 时调 `read_text` | `provider_unavailable`，message 写明要装什么/怎么覆盖路径；**不许返回空文本当成功** |
| C15 | `set_value(ref)` 打 Electron 输入框（Hermes「消息」） | `code:"verify_failed"`（**不是** `stale_ref`）；`detail.delivered:true`（双发期内 `detail` 与 `details` 都有）+ `retry:"unsafe"`；**一次**发送（不重试、不重复输入） |
| C15b | 上一条失败之后，用**同一个 ref** `get` | 仍可用（不许因为内部重试把 ref 作废） |
| C14 | `launch_app("notepad.exe")`（Win11 UWP，上游 pid 是跳板） | 回执 `window.id` 与 `list_windows` 里真实窗口一致；`pid`=真实窗口 pid，`launcher_pid`=上游 pid，`pid_is_launcher:true` |
| C14b | `launch_app` 起了一个没有窗口的东西（服务） | `window:null` + `window_absent:true`，不假装有窗口 |
| C13 | `set_value(ref, "ZZZ")` @ F4 | `verified:true` 且 `extras.verify="upstream"`（上游 `post_state.value` 已对上、`steps[].verified=true`） |
| C13b | `click(ref)` @ F4（上游回 `delivered_unverified`） | `verified:false`，`extras.verify` 如实标出来源 —— 不许为了「好看」报 true |
| C11 | `close_app(app)` 打一个忽略 WM_CLOSE 的窗口 | `code=timeout`，message 带上游原文 + suggestion；窗口仍在（不谎报已关）。要强关由调用方显式传 `force` |

### D. 状态型控件（state）

| # | 用例 | 期望 |
|---|---|---|
| D01 | `toggle(ref=复选框)` @ F1（文件夹选项） | 状态翻转，回执带前后值 |
| D02 | `check` / `uncheck` 各连调两次 | 幂等，第二次无变化但 `ok=true` |
| D03 | `expand` / `collapse` @ F1（树） | 子节点出现/消失 |
| D04 | `select(ref=下拉, option)` @ F1 | 选中项正确 |
| D05 | `scroll` / `scroll_to` @ F3 | 元素进入可视区，无 `offscreen` |
| D06 | `drag(from, to)` @ F1 | 文件被移动；两种寻址（元素/坐标）都测 |

### E. 窗口与壳层（window）

| # | 用例 | 期望 |
|---|---|---|
| E01 | `list_apps` / `list_windows` @ 桌面 | 与任务管理器目视一致 |
| E02 | `list_displays` @ 多显示器 | 每块屏的 bounds 与缩放正确 |
| E03 | `focus_window` @ F1 | 前台切换且确认获得焦点 |
| E04 | `move_window` / `resize_window` | 事后读回几何一致（不是"发完就算"） |
| E05 | `minimize` → `restore` → `maximize` | 三步都不丢句柄 |
| E06 | `open_system_surface(start-menu)` | 返回开始菜单窗口 |
| E07 | `list_surfaces(app=msedge.exe)` | 至少 window 一个；有菜单时能列出 |

### F. 通知与剪贴板（notify / clipboard）

| # | 用例 | 期望 |
|---|---|---|
| F01 | `list_notifications` @ 有一条系统通知时 | 能读到标题 |
| F02 | `dismiss_notification(index)` | 该条消失 |
| F03 | `notification_action` | 触发对应动作（用无害通知：系统音量提示等） |
| F04 | `clipboard_set("文本")` → `clipboard_get` | 往返一致；中文不乱码 |
| F05 | `clipboard_set(图片路径)` → `clipboard_get` | `ad` 不支持时返回 `unsupported_action`，`cua` 通 |
| F06 | `clipboard_clear` | 读回为空 |

### G. 等待与校验（verify）

| # | 用例 | 期望 |
|---|---|---|
| G01 | `wait(text="综合", timeout=5000)` @ F3 | 命中；**不允许**出现"wait 超时但 find 能找到" |
| G02 | `wait(element, timeout)` 目标不存在 | 准时报超时，耗时接近 timeout |
| G03 | `wait(window_appears)` | 启动记事本后命中 |
| G04 | `verify_state(expect=title contains "编辑")` | 返回 `verified=true` 与采样次数 |

### H. 会话与批（session / batch）

| # | 用例 | 期望 |
|---|---|---|
| H01 | `session_start` → 3 个动作 → `session_end` | 会话内 ref 不失效 |
| H02 | `cursor_overlay(theme)` | 光标可见性可变 |
| H03 | `trace_export(path)` | 产出轨迹文件，含每步耗时 |
| H04 | `batch([click, set_value, verify])` | 一次调用完成；每步状态齐全；带 `observed` 差异 |
| H05 | `batch` 中途某步失败 | 在失败处停止，前面的回执仍返回 |
| H06 | `batch_script(带循环)` | 只有最终结果回传（`cua` 专属，`ad` 报 `unsupported_action`） |

### I. 页面动词（page，最主要的缺口）

| # | 用例 | 期望 |
|---|---|---|
| I01 | `page_prepare(pid, window_id, strategy=existing_profile)` @ 用户正在跑的 Edge | 附着成功；**profile 未被复制/改写**（事后比对 profile 目录 mtime 与文件数）；`checks=[presence]` |
| I02 | `page_state(pid, window_id)` | 能读到 tab 列表与当前页；回 `tabs[].tab_id/target_id`（**没有 binding 参数**） |
| I03 | `page_navigate(target_id, tab_id, url)` | 触发导航，读回 URL 与目标对比（`checks=[readback]`；`title` 只作 `observed` 附带） |
| I04 | `page_click(ref=铅笔)` @ F3 | 打开编辑资料框；`checks=[]`、`verified:false` |
| I05 | `page_click(ref=搜索结果的视频)` @ F3 | 打开详情页；`checks=[]`、`verified:false` |
| I06 | `page_click(ref=评论按钮之一)` @ F3 | 评论区展开；`checks=[]`、`verified:false` |
| I07 | `page_type(target_id, tab_id, ref=标题框, text)` | 文本进入 slate 编辑器（无 `focus` 模式，必带 ref）；`checks=[readback]` |
| I08 | `page_select(ref=原生下拉, value 或 label)` | 选中项正确；`checks=[readback]`（ComboBox 空串视为读不回） |
| I09 | `page_upload(ref=file input, 本地视频)` | 文件被接受，页面显示文件名放 `result`；`checks=[readback]` |
| I10 | `page_pointer(hover/右键/双击/滚轮/拖拽)` | 五种手势逐一验，按 `action` 分 `checks`（hover/double_click→`[]`、right_click→缺省 `[]`、wheel→`presence`、drag→`snapshot_diff`） |
| I11 | `page_dialog(accept)` @ 有 `beforeunload` 的页 | 对话框被处理，不卡死 |

### J. 契约自身（必须全绿才算实现完成）

| # | 用例 | 期望 |
|---|---|---|
| J01 | ref 跨快照重定位 | 同一 anchor 连续 5 次动作，不出现 `stale_ref` |
| J02 | 活节点（自动播放带进度） | 5 秒内多次动作不失效（对照：旧行为会 `STALE_REF`） |
| J03 | 错误映射表全覆盖 | `ERRORS.md` 每一行都有用例 |
| J04 | 回执字段完整 | 所有返回 `receipt` 的动词都带 `ok`/`verified`/`checks`/`observed`/`result`/`contract_version` 六个顶层字段 |
| J05 | 路由可观测 | 回执里的 `provider` 与实际执行者一致 |
| J06 | `VERBS.md` 与 registry 一致 | `python tools/gen_verbs_doc.py --check` 通过 |
| J07 | 升级不改变行为 | 同一用例在新旧 provider 版本上结果一致（除新增能力） |
| J08 | 只出现契约里的码 | 所有错误回执的 `error.code` 都在 14 个 `ERROR_CODES` 内 |
| J09 | `ok` 真 `verified` 假不被当成功 | 动作动词 `ok:true` 且 `verified:false` 时不视为成功完成（读动词 `read_text`/`shell_status`/`shell_jobs` 除外） |
| J10 | `verified` 为真时 `checks` 非空 | 任意回执 `verified:true` 时 `checks` 必非空且全 `pass:true` |
| J11 | 上游原始码不泄露 | 上游错误文本经 `_UPSTREAM_RULES` 映射，不直出原始错误码 |
| J12 | `details` / `detail` 双发一版 | 契约 v0 双发期内 `error.detail` 与 `error.details` 都有且内容相同 |
| J13 | 成功回执与失败回执都带 `contract_version` | 成功回执与 `error_receipt` 均带 `contract_version`（引用 `dv.receipt.CONTRACT_VERSION`） |

## 统计

| 组 | 用例数 |
|---|---|
| A provider | 6 |
| B 读 | 10 |
| C 点击写入 | 16 |
| D 状态控件 | 6 |
| E 窗口壳层 | 7 |
| F 通知剪贴板 | 6 |
| G 等待校验 | 4 |
| H 会话批 | 6 |
| I 页面 | 11 |
| J 契约自身 | 13 |
| K 窗口几何/缩放/元动词 | 13 |
| **合计** | **98** |

## 跑法

测试用 **stdlib unittest**（零第三方依赖，与项目定位一致；pytest 也能直接跑这些用例）。

```bash
# 全部单元测试（不需要真实 UI，不碰系统状态）
python -m unittest discover -s tests -t .

# 只跑某一个文件
python -m unittest tests.test_app -v

# 契约组的真实 UI 用例（P2 起逐步实现）
python -m unittest tests.contracts -k blk 2>/dev/null || echo "P2 尚未实现"
```

## 验收口径

| 阶段 | 门槛 |
|---|---|
| P1 完成 | A + B + C 全绿 |
| P2 完成 | 再 + D/E/F/G/H/J，且 J07 在 `ad` 升级前后一致 |
| P3 完成 | 再 + I 全绿（I01 的"profile 未被改写"是硬门槛） |
