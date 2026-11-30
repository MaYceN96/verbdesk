# 首次动词验收

## 逐动词证据盘点

注册表共74个动词，清单程序核对无遗漏、无重复；70个已有正常路径实测证据（部分为历史/仓库路径，不等于当前安装版全部通过），2个当前上游不支持、2个按用户决定暂缓。通知3项已完成安装HTTP/MCP各7/7，四文件同步及代表性入口回归15/15、verify_state专项5/5通过；汇总 `reports/notification-install-20261120-v2/final.json`。首次验收整体尚未签收：click_at仍只有仓库显式headed正控，待安装版补验或明确限制。key_down/key_up及page_download专用成功路径已明确不属于首版必备能力，不再作为签收阻塞项。`cursor_overlay` 暂缓到UI阶段，`page_download`成功路径暂缓。

| 状态 | 动词 | 证据或补测条件 |
|---|---|---|
| 有证据 | `provider.install`, `provider.health`, `provider.session`, `find`, `get`, `is`, `snapshot`, `screenshot`, `zoom`, `set_value`, `clear`, `toggle`, `check`, `uncheck`, `expand`, `collapse`, `select`, `launch_app`, `list_apps`, `list_windows`, `list_displays`, `list_surfaces`, `clipboard_get`, `clipboard_set`, `clipboard_clear`, `paste_text`, `read_text`, `type`, `session_start`, `session_end`, `trace_export`, `page_navigate`, `page_click`, `page_type`, `page_select`, `page_upload`, `page_pointer` | `reports/contract-20261114-0256.json`。桌面 `type` 采用 C08 与 C10 的同一靶窗及标记联查。`page_pointer` 采用 I09 的双击结果回读 |
| 有证据 | `close_app`, `press`, `query` | `ENTRY.md` 完整链路关闭后剩 0 窗口。F-08 原生 EDIT 读回见项目台账。`reports/recovery-production-20261119-v3/live.json` 的 `partial_recovered` 核对靶窗查询 |
| 有证据 | `scroll`, `scroll_to`, `double_click`, `right_click`, `hover`, `drag` | `reports/input-verbs-20261118-235940-237f024a5f/result.json`。`hover`、`drag` 使用 AD 显式 headed 路径 |
| 有证据 | `focus_window`, `move_window`, `resize_window`, `minimize`, `maximize`, `restore`, `wait`, `batch` | `reports/gui-verbs-20261118-232144-e6a5e9c49d/result.json` |
| 有证据 | `page_prepare`, `page_state`, `page_dialog`, `batch_script` | `reports/existing-edge-attachment-preflight.json` 和 `reports/production-dialog-batch-20261119-065734-2bc39c30/result.json`。`batch_script` 已有单次真实驱动调用和结果断言。循环及分支仍待补，另计覆盖项 |
| 有证据 | `click`, `page_click_at`, `status`, `permissions`, `skills` | 安装版 HTTP：原生列表选中索引、隔离测试页三次独立事件回传、Windows 状态、权限结果及 Windows 指南内容。见 `reports/first-verb-gaps-20261119-081044-d1a5a8ad/result.json` |
| 有证据 | `click_at`, `verify_state` | click_at仓库AD显式headed三次原生光标读回，安装默认headless仍拒绝。verify_state已同步，安装HTTP/MCP均正确区分满足/不满足，verified分别true/false；报告 `reports/production-state-20261120-041701-ab4a38fb/result.json`，5/5含健康检查 |
| 暂缓（UI 阶段） | `cursor_overlay` | 当前未通过：配置成功但 `rendered=false`，独立像素采样未看到叠层。后续 UI 阶段再验，保留实测报告 `reports/first-verb-gaps-20261119-081044-d1a5a8ad/result.json` |
| 有证据 | `open_system_surface` | 安装版 CLI 打开开始菜单成功，随后 Escape 关闭并恢复 Hermes 前台；报告中未保留窗口正文。`action-center` 被 Windows 11 路由到快速设置并超时，通知中心另用 Win+N 成功打开 |
| 有证据 | `list_notifications` | Win+N 打开通知中心后，安装版列表调用成功，只保留数量（首次1条）；恢复原焦点。未保存或展示通知正文 |
| 有证据 | `dismiss_notification`, `notification_action`, `dismiss_all_notifications` | 安装HTTP/MCP各7/7；单次foreground=true、独立WinRT history确认删除及系统dismiss按钮效果，非应用回调；来源限定清除处理折叠组且保留control，错误身份及默认headless拒绝。报告 `reports/notification-verbs-20261120-041352-4dd22b2de8/result.json`、`reports/notification-verbs-20261120-041421-8c4020506a/result.json`；清理通过 |
| 环境观察 | 通知列表 | 当前有非测试通知，类别为系统安全维护；未保存标题或正文，未对其执行动作 |
| 首版非必备、当前不支持 | `key_down`, `key_up` | AD stateless路径缺少持久按键事务；不阻塞首版。具备shell和Session 1可探索Windows输入API替代，但持键脚本未验收，仍须处理前台权限及失败松键 |
| 首版非必备、暂缓 | `page_download` | 保留生产HTTP/MCP审批拒绝证据；普通公开文件可走shell下载，登录态/动态内容不保证等价。shell替代路径未在本轮验收，不绕过浏览器宿主审批 |

## 通过标准

以 Windows 本机安装版为交付环境。每个本期交付动词至少验证一条正常路径，选文档推荐的 provider 和实际使用的公开入口。写入、点击等动作独立读回目标状态。查询类用已知靶窗或靶页核对返回值。预期拒绝类检查错误码及目标状态。HTTP 与 MCP 共用分发，两个入口各跑一轮代表性回归。两套入口的独有行为单独验证。

`page_download` 按用户决定暂缓，保留已验证的拒绝证据。多屏、各 provider 的交叉组合及扩展参数边界另列覆盖项。若某个交付动词没有成功证据或被环境阻塞，登记缺口供补测或明确调整交付范围。

| 步骤 | 前提与涉及文件 | 产出与验收证据 |
|---|---|---|
| 1. 对齐清单 | `verbs/registry.json`、`CONTRACTS.md`、`docs/CAPABILITY-BASELINE.md` 与历史报告 | 逐动词记录推荐路径、预期结果、可复用报告和缺口。核对本地实现与 provider 映射。按实测版本、入口和断言判断旧证据是否适用 |
| 2. 补测缺口 | 复用 `tools/contract_run.py` 和现有专项脚本，使用自建靶窗、隔离浏览器和可逆操作 | 每个缺项至少一个正控。确认 `batch_script` 的代表性循环或分支实际调用驱动并产生预期结果。按用例保留回执和独立读回 |
| 3. 入口回归与签收 | 当前安装版、认证 HTTP 与 MCP 入口 | 两入口各跑代表性读写和关键拒绝。汇总通过、待补、阻塞和暂缓项。所有本期交付动词有适用证据才签收 |

测试结束清理本轮靶窗、浏览器和会话。依赖真实通知、特定权限或显示硬件的用例在条件不可用时登记阻塞。若补测发现缺陷，记录复现与影响，修复后重跑对应动词和代表性入口回归。
