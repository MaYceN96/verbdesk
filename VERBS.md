# 动词表（VERBS）

> **生成物，别手改。** 来源 `verbs/registry.json`，由 `tools/gen_verbs_doc.py` 生成。
> 本版：2026-11-11　动词总数：**73**

这一张表就是对外唯一的命名。云 agent 只见动词，不见 provider；provider 的名字只出现在配置文件和 `PROVIDERS.md` 里。

## 覆盖总览

| provider | 版本 | 许可 | 完整实现 | 部分/折算实现 | 缺 |
|---|---|---|---|---|---|
| `ad` = agent-desktop | 1.2.0 | Apache-2.0 | 48 | 8 | 15 |
| `cua` = cua-driver | 0.46.1 | MIT AND MPL-2.0 | 28 | 9 | 34 |
| `own` = own | 0.0.1 | Apache-2.0 | 0 | 2 | 0 |

“部分/折算”= 上游没有同名能力，需要用别的参数组合或语义近似实现；这类动词必须在 `CONTRACTS.md` 里有用例，否则不算通过。

## 分组计数

| 组 | 动词数 |
|---|---|
| provider（驱动层自检） | 3 |
| read（读结构/属性） | 7 |
| act（点击类） | 6 |
| write（写入类） | 7 |
| state（状态型控件） | 8 |
| drag（拖拽） | 1 |
| window（窗口与壳层） | 12 |
| notify（系统通知） | 4 |
| clipboard（剪贴板） | 3 |
| verify（等待与校验） | 3 |
| session（会话与轨迹） | 4 |
| batch（批量与脚本） | 2 |
| meta（元信息） | 3 |
| page（浏览器页面语义） | 10 |

## provider（驱动层自检）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`provider.install`** | 安装并校验一个 provider 的固定版本 | `provider`, `version`, `sha256` | ok | — | — |
| **`provider.health`** | 常驻进程健康检查与自愈 | `provider` | health | `status` | `health_report` |
| **`provider.session`** | 交互式桌面会话可见性自检（session 1 才能看到窗口） | `provider` | session_state | `status` | `get_session` |

## read（读结构/属性）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`find`** | 按 role/name/value/文本内容搜索元素，返回 ref 列表 | `app`, `role`, `name`, `value`, `text`, `limit` | refs | `find` | `get_window_state(query)` |
| **`get`** | 读单个元素的属性 | `ref`, `property` | value | `get` | `get_window_state(projected)` |
| **`is`** | 状态谓词：visible/enabled/checked/focused/expanded/selected | `ref`, `state` | bool | `is` | `get_window_state(projected)` |
| **`snapshot`** | 取整窗结构树（可 interactive_only/compact/skeleton） | `app`, `window_id`, `max_elements`, `max_depth`, `mode` | tree | `snapshot` | `get_window_state` |
| **`query`** | 在同一棵树内做子串投影，保留祖先链 | `app`, `window_id`, `query`, `max_elements`, `max_depth` | tree_slice | `find` | `get_window_state(query)` |
| **`screenshot`** | 窗口 PNG（可整屏）；默认落盘回 path，传 inline=true 才回 base64 | `app`, `window_id`, `scope`, `screen`, `path`, `inline` | png_path | `screenshot` | — |
| **`zoom`** | 按矩形区域原生分辨率放大 | `app`, `window_id`, `rect` | png_path | — | `zoom` |

## act（点击类）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`click`** | 语义点击（ref） | `ref` | receipt | `click` | `click(element_token)` |
| **`click_at`** | 坐标点击（窗口本地像素） | `app`, `window_id`, `x`, `y`, `delivery_mode` | receipt | `mouse-click(--headed)` | — |
| **`double_click`** | 双击 | `ref|xy` | receipt | `double-click(--headed)` | `double_click` |
| **`right_click`** | 右键（语义展开或物理） | `ref|xy` | receipt | `right-click` | `right_click` |
| **`hover`** | 悬停 | `ref|xy` | receipt | `hover(--headed)` | — |
| **`close_app`** | 退出应用（关掉它的所有窗口，实测走 graceful） | `app`, `force` | receipt | `close-app` | — |

## write（写入类）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`set_value`** | 直接写元素值（不动光标，无头可用） | `ref`, `value` | receipt | `set-value` | `set_value` |
| **`type`** | 向焦点输入文本；不给 ref 就走「向焦点输入」（cua），能否回读由目标决定（读不回 → verified:false + extras.verify=unverifiable，别重发）；foreground=true 才允许前台物理输入 | `ref`, `text`, `delay_ms`, `foreground` | receipt | `type(--headed)` | `type_text` |
| **`press`** | 按一次键组合（return / ctrl+t …）；不给 app/window_id 就是全局按键，落到当前前台窗口 | `combo`, `app`, `pid`, `window_id`, `foreground` | receipt | `press` | `press_key + hotkey` |
| **`key_down`** | 按住键或修饰键 | `key` | receipt | `key-down` | — |
| **`key_up`** | 释放按住的键 | `key` | receipt | `key-up` | — |
| **`clear`** | 清空元素值 | `ref` | receipt | `clear` | — |
| **`paste_text`** | 剪贴板 + 物理 ctrl+v 粘贴（中文不掉字）；会覆盖剪贴板，粘贴本身不可回读，带 contains 才走 OCR 确认 | `text`, `window_id`, `app`, `click_at`, `contains`, `verify`, `lang` | receipt | — | — |

## state（状态型控件）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`toggle`** | 切换复选框/开关 | `ref` | receipt | `toggle` | `click(action=toggle)` |
| **`check`** | 设为选中（幂等） | `ref` | receipt | `check` | — |
| **`uncheck`** | 设为未选中（幂等） | `ref` | receipt | `uncheck` | — |
| **`expand`** | 展开折叠项/树节点 | `ref` | receipt | `expand` | — |
| **`collapse`** | 折叠折叠项/树节点 | `ref` | receipt | `collapse` | — |
| **`select`** | 在列表/下拉里选中一项 | `ref`, `option` | receipt | `select` | `browser_select(页面内)` |
| **`scroll`** | 滚动；Windows后台针对顶层窗口，嵌套区域x/y需后台无效后显式foreground；ref不定位Windows子区域 | `window_id`, `pid`, `x`, `y`, `direction`, `amount`, `by`, `foreground` | receipt | — | `scroll` |
| **`scroll_to`** | 滚动到元素可见 | `ref` | receipt | `scroll-to` | — |

## drag（拖拽）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`drag`** | 拖拽（元素→元素 或 坐标→坐标） | `from`, `to` | receipt | `drag(--headed)` | — |

## window（窗口与壳层）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`launch_app`** | 启动应用并返回进程/窗口 | `app`, `args`, `activate` | process | `launch` | `launch_app` |
| **`list_apps`** | 列出运行中的 GUI 应用 | `filter` | apps | `list-apps` | `list_apps` |
| **`list_windows`** | 列出可见顶层窗口 | `app` | windows | `list-windows` | `list_windows` |
| **`list_displays`** | 列出显示器与缩放 | — | displays | `list-displays` | — |
| **`focus_window`** | 前置窗口并确认获得焦点 | `app`, `window_id` | receipt | `focus-window` | — |
| **`move_window`** | 移动窗口 | `app`, `x`, `y` | receipt | `move-window` | `set_window_frame` |
| **`resize_window`** | 调整窗口尺寸 | `app`, `w`, `h` | receipt | `resize-window` | `set_window_frame` |
| **`minimize`** | 最小化 | `app` | receipt | `minimize` | — |
| **`maximize`** | 最大化 | `app` | receipt | `maximize` | — |
| **`restore`** | 还原最小化/最大化 | `app` | receipt | `restore` | — |
| **`open_system_surface`** | 打开系统壳层（开始菜单/任务栏等） | `surface` | window | `open-system-surface` | — |
| **`list_surfaces`** | 列出一个应用的可用无障碍表面（window/menu/sheet） | `app` | surfaces | `list-surfaces` | — |

## notify（系统通知）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`list_notifications`** | 列出通知中心的通知 | `app`, `text`, `limit`, `foreground` | notifications | `list-notifications` | — |
| **`dismiss_notification`** | 按索引关闭一条通知 | `index`, `expected_title`, `expected_app`, `foreground` | receipt | `dismiss-notification` | — |
| **`dismiss_all_notifications`** | 关闭全部通知 | `app`, `foreground` | receipt | `dismiss-all-notifications` | — |
| **`notification_action`** | 点击通知上的动作按钮 | `index`, `action`, `expected_title`, `expected_app`, `foreground` | receipt | `notification-action` | — |

## clipboard（剪贴板）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`clipboard_get`** | 读剪贴板（文本/图片/文件） | `type` | content | `clipboard-get(文本)` | `clipboard_read` |
| **`clipboard_set`** | 写剪贴板（文本/图片/文件） | `type`, `value` | receipt | `clipboard-set(文本)` | `clipboard_write` |
| **`clipboard_clear`** | 清空剪贴板 | — | receipt | `clipboard-clear` | — |

## verify（等待与校验）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`wait`** | 等待：时间 / 文本出现 / 元素出现 / 窗口出现 | `window|text|element`, `timeout_ms` | matched | `wait / --wait-for` | — |
| **`read_text`** | 截图 + OCR 回文本（本地 Tesseract）；给没有无障碍树的目标（微信这类 Qt 应用）用，可带 contains 做断言 | `window_id`, `app`, `screen`, `region`, `lang`, `psm`, `contains`, `keep` | receipt | — | — |
| **`verify_state`** | 确定性谓词校验（含稳定采样） | `expect`, `timeout_ms`, `stable_samples` | verified | — | `verify_state` |

## session（会话与轨迹）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`session_start`** | 开始一个动作会话（可带光标/录制选项） | `name`, `no_trace`, `cursor` | session_id | `session start` | — |
| **`session_end`** | 结束会话并收尾 | `session_id` | ok | `session end` | — |
| **`cursor_overlay`** | 配置展示用光标（主题/动效/可见性） | `session_id`, `label`, `fill`, `enable` | ok | `cursor-overlay` | — |
| **`trace_export`** | 导出会话轨迹时间线 | `session_id`, `path`, `limit` | path | `trace` | — |

## batch（批量与脚本）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`batch`** | 一次调用执行多步（步间可带等待），返回每步状态与是否继续 | `steps`, `stop_on_error`, `timeout_ms`, `observe`, `delay_ms` | receipts + diff | `batch` | `run_steps` |
| **`batch_script`** | 用脚本表达带逻辑的多步（循环/条件/重试） | `script` | result | — | `run_script` |

## meta（元信息）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`status`** | 驱动/桥健康与平台信息 | `provider` | status | `status` | — |
| **`permissions`** | 权限状态（无障碍/截屏/自动化） | `provider` | permissions | `permissions` | — |
| **`skills`** | 驱动自带的使用指南（按主题） | `topic` | text | `skills` | — |

## page（浏览器页面语义）

| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |
|---|---|---|---|---|---|
| **`page_prepare`** | 把页面动词附着一个浏览器；strategy 须为 {"kind": existing_profile|isolated_new|isolated_named}（existing_profile 还要精确 window_id） | `allow_launch`, `profile`, `strategy`, `pid`, `window_id`, `delivery_mode` | receipt | — | `browser_prepare` |
| **`page_state`** | 读页面结构与 tab 绑定 | `pid`, `window_id`, `target_id`, `tab_id`, `query`, `snapshot_format`, `scope_ref`, `include_screenshot` | page_state | — | `get_browser_state` |
| **`page_navigate`** | 导航一个已绑定 tab | `target_id`, `tab_id`, `url` | receipt | — | `browser_navigate` |
| **`page_click`** | 按 DOM ref 点击页面元素 | `target_id`, `tab_id`, `ref`, `x`, `y`, `delivery_mode`, `input_route` | receipt | — | `browser_click` |
| **`page_click_at`** | 按视口坐标点击 | `target_id`, `tab_id`, `x`, `y`, `delivery_mode`, `input_route` | receipt | — | `browser_click(x,y)` |
| **`page_type`** | 向页面输入文本 | `target_id`, `tab_id`, `ref`, `text`, `mode`, `replace` | receipt | — | `browser_type` |
| **`page_select`** | 选择原生 <select> 选项 | `target_id`, `tab_id`, `ref`, `value`, `label` | receipt | — | `browser_select` |
| **`page_upload`** | 把本地文件塞进 <input type=file> | `target_id`, `tab_id`, `ref`, `paths` | receipt | — | `browser_set_input_files` |
| **`page_pointer`** | 页面内 hover/右键/双击/滚轮/拖拽 | `target_id`, `tab_id`, `action`, `x`, `y`, `to_x`, `to_y`, `ref`, `destination_ref`, `delta_x`, `delta_y` | receipt | — | `browser_pointer` |
| **`page_dialog`** | 处理 alert/confirm/prompt/beforeunload | `target_id`, `tab_id`, `action`, `dialog_id`, `prompt_text` | dialog_result | — | `browser_dialog` |

---

## 命名约定

| 规则 | 说明 |
|---|---|
| 动词一律小写 + 下划线 | `set_value` 不是 `setValue` |
| 页面动词统一 `page_` 前缀 | 桌面动作与页面动作永不混名 |
| 参数里 `ref` 一律指本项目的 ref | 不是上游的 `ref_id`/`element_token`/`element_index` |
| `ref|xy` 表示二选一寻址 | 语义优先，坐标是兜底 |
| 返回 `receipt` 的动词 | 必须带 `ok` / `verified` / `checks` / `observed` / `result` / `contract_version` 六个顶层字段；动作动词 `ok:true` 且 `verified:false` 视为**未完成**（读动词 `read_text`/`shell_status`/`shell_jobs` 除外） |

## 迁移与操作说明（v0.5）

- **shell 退出码变更**：非 0 退出码现返回 `ok:true` + `result.exit_code`（不再报 `nonzero_exit`）；**判断命令成败看 `result.exit_code`，不看 `ok`**。
- **下载能力说明（`page_download` 已删除）**：
  1. **shell 接不住的下载**：POST、blob、脚本生成的下载没有直接 URL，shell 下不了。
  2. **shell 下载可用浏览器登录态，读写不另设限**：shell 提权本身已设计授权，授权后可直接使用。
  3. **操作注意**：浏览器开着时可能锁住或加密 cookie 存储，读不到如实报告；写 profile 前先关浏览器。

