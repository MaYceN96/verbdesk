# 桌面动词验收基线

范围：以每条路径的实际证据为准，不把注册为支持、health通过或`ok=true`等同于动作效果已验收。

| 证据类别 | 含义 |
|---|---|
| 生产效果已验证 | 通过当前受保护HTTP/MCP入口执行，并独立读回效果 |
| 仓库效果已验证 | 仓库App.call与真实provider执行，有独立状态读回；是否同步安装版须看具体条目，不能据此推断安装版通过 |
| 正确拒绝已验证 | 已确认失败时拒绝或报出明确错误，不代表成功路径可用 |
| 历史证据 | 旧版本/旧环境报告，不能替代当前版本正控 |
| 尚未验证 | 没有收录能证明该路径的验收证据；不等于已知故障 |

## 当前证据

首版定位为具备shell与Session 1的agent执行底座，而非完整GUI动词全集。key_down/key_up和page_download专用成功路径不属于首版必备能力，不阻塞首版交付；cursor_overlay继续延后UI阶段。shell替代方案并不等于对应动词已通过，Session 1不自动解决权限、登录态及可靠性问题。当前click_at安装成功路径仍待补验或明确限制。

| 路径 | provider | 证据类别 | 条件与边界 |
|---|---|---|---|
| snapshot→set_value | AD | 生产效果已验证 | 自建Win32 EDIT，原生WM_GETTEXT读回；包括MCP中继路径 |
| screenshot | AD | 生产效果已验证 | PNG落盘可解码、尺寸与回执一致；仓库另核对DWM可见边框 |
| scroll down/amount=3 | CUA | 生产效果已验证 | 自建窗口原生滚动条位移；control窗口不变 |
| move_window | AD | 生产效果已验证 | 自建窗口GetWindowRect读回 |
| batch中途失败停止 | AD | 生产效果已验证 | 第一笔写入保留、失败后末步未执行；外层ok=true不代表每步成功 |
| wait target | AD | 正确拒绝已验证 | 明确invalid_args，必须使用window/text/element；纯timeout_ms为延时 |
| 旧ref_version/跨caller ref | AD | 正确拒绝已验证 | 未写入目标；caller来自key，不能自报替代 |
| 强制collapse provider=cua | CUA | 正确拒绝已验证 | registry未登记实现，拒绝绕过边界 |
| wait窗口变化/超时 | AD | 仓库效果已验证 | 延迟窗口标题变化及不存在目标；未覆盖所有text/element成功路径 |
| resize/minimize/maximize/restore/focus | AD | 仓库效果已验证 | 聚焦正控需先获得前台许可；不能承诺任意后台抢焦点 |
| batch失败继续执行 | AD | 仓库效果已验证 | 逐步计数/索引与原生EDIT最终值读回 |
| scroll上下左右 | CUA | 仓库效果已验证 | 指定PID/HWND，自建顶层滚动条；不外推嵌套面、Chromium或所有应用 |
| scroll_to | AD | 仓库效果已验证 | Win32 LISTBOX离屏项滚入可见区域、原生top index与矩形读回 |
| double_click/right_click | AD/CUA | 仓库效果已验证 | 原生EDIT单词选区、原生菜单owner；AD成功路径需显式headed |
| hover/drag | AD | 仓库效果已验证 | 显式headed测试实例；光标位置/文本选区读回，未改全局headless配置 |
| F-08 press | CUA | 历史专项效果证据 | 三轮native EDIT定向成功，范围限已测控件；不当作所有应用支持 |
| F-04密集重复ref | CUA | 历史专项效果证据 | 密集靶窗两个重复checkbox真实toggle与BM_GETCHECK读回 |
| page_*常用路径 | CUA | 历史证据，逐项证据强度不同 | 旧page_click/type/select/upload有状态证据；hover/坐标点击部分仅证明投递 |
| page_dialog | CUA | 本机生产 HTTP/MCP 效果已验证 | 两入口均通过alert确认、confirm确认/取消、prompt输入确认/取消、beforeunload取消留页/确认离页；inspect取得当前dialog_id，页面状态及loopback回传核对结果。专项各9/9（含就绪及脚本）。见 `reports/production-dialog-batch-20261119-065734-2bc39c30/result.json` |
| batch_script | CUA | 本机生产 HTTP/MCP 真实驱动调用已验证 | 两入口内部执行cua.listWindows，各driver_calls=1，调用日志op=list_windows且ok=true，返回数组形状与整数计数；未覆盖脚本写入或复杂循环。见同一生产专项报告；旧value=2不作为驱动调用证据 |
| 已有 Edge profile 附着与标签页只读 | CUA | 本机生产认证 HTTP 已验证 | 用户打开的现有 profile 附着成功，`page_state` 返回 2 个标签页。未导航、修改页面或保存 URL/页面内容。见 `reports/existing-edge-attachment-preflight.json` |
| 已有 Edge 页面 hover | CUA | 本机生产 HTTP 派发 3/3 | 每次 fresh snapshot 后 hover；操作后两个 tab 与活动 tab 仍可读取。receipt 为 `verified=false`，只证明派发与后续可读，不证明站点视觉状态改变。未导航/输入/提交。见 `reports/existing-edge-hover-interaction.json` |
| 已有 Edge 搜索框输入/恢复 | CUA | 本机生产 HTTP，截图验效果 | 随机临时标记进入搜索框且未提交；恢复原文字并从最终截图确认。provider receipt `verified=false`，以截图独立读回为准。见 `reports/edge-site-interactions.json` |
| 视频点赞 | CUA | 本机生产 HTTP，截图验效果 | 初始未选，经一次点击后点赞控件呈蓝色高亮；未重复点赞。receipt `verified=false`，以点击前后截图为准。见 `reports/edge-site-interactions.json` |
| click / page_click_at | AD / CUA | 安装版 HTTP 效果已验证 | 分别通过 Win32 原生列表选中索引、隔离靶页独立事件回传核对，各三次。见 `reports/first-verb-gaps-20261119-081044-d1a5a8ad/result.json` |
| status / permissions / skills | AD | 安装版 HTTP 结果已验证 | 对照 Windows 平台、版本、权限状态与指南正文。见同一报告 |
| click_at / verify_state | AD / CUA | click_at仓库正控；verify_state安装版已通过 | click_at仍需显式headed，安装默认拒绝。verify_state已同步，安装HTTP/MCP各验满足/不满足谓词，verified正确区分，专项5/5含健康，见 `reports/production-state-20261120-041701-ab4a38fb/result.json` |
| cursor_overlay | AD | 后续 UI 阶段暂缓（当前未通过） | 配置成功但 `rendered=false`，独立像素采样未看到叠层；保留实测报告 `reports/first-verb-gaps-20261119-081044-d1a5a8ad/result.json`，不计入当前首验待补项 |
| open_system_surface / list_notifications | AD | 安装版本机实测部分通过 | 开始菜单可打开并关闭；Win+N通知中心打开后列表返回数量1；均恢复Hermes前台。action-center旧入口超时，未保存通知正文 |
| dismiss_notification / notification_action | AD | 本机安装HTTP/MCP效果已验证 | 单次foreground=true、身份匹配后删除；系统dismiss按钮由独立WinRT history确认消失，不宣称应用回调。默认headless及错误身份拒绝；两入口专项各7/7，见下方当前汇总 |
| dismiss_all_notifications | AD | 本机安装HTTP/MCP效果已验证 | app来源限定、有界清除折叠组逐批显露通知，独立history确认target归零/control保留；无进展或未知结果停止，不自动重发。空目标不发修改操作有单测覆盖 |
| page_download | CUA | 正确拒绝已验证；成功路径暂缓 | 需host级破坏性确认和事先批准的规范目录；CLI/裸MCP均不能提供该host批准，unrestricted+bypass仍拒绝。因此本机生产HTTP/MCP在任何下载请求/落盘之前正确拒绝，见 `reports/production-download-20261119-071417-ac6cd992/result.json`。成功下载/内容哈希仍未验收。要支持需扩展为真正MCP host并处理交互确认，不属于普通HTTP/relay适配层传参改动。 |
| 通知安装版入口 | AD | 同步与回归完成 | 本轮四文件更新、40文件哈希一致；HTTP7/7、MCP7/7及代表性入口15/15，未重验VPS |
| 嵌套滚动区坐标定位 | CUA | 本机生产 HTTP/MCP 6/6 | 后台返回 `needs_foreground`，两个列表均未移动。预读同一测试会话的靶窗截图后显式启用前台，命中的列表从索引 0 滚至 9，另一侧保持不变。见 `reports/production-nested-scroll-20261119-024107-68666239/live.json` |
| 多屏/不同缩放/负坐标 | 相应provider | 尚未验证 | 当前单环境正控不外推 |
| 已结束会话恢复与局部查询后的旧引用拒绝 | CUA | 已部署，本机 HTTP 实测通过 | 安全读取恢复后，旧版和跨 caller 引用被拒绝。新快照的 `ref_version` 可正常写入。见 `reports/recovery-production-20261119-v3/live.json` |
| daemon 重启与动作回执丢失 | CUA | 隔离专项 13/13 | 模拟回执丢失后仅发生一次原生位移。故障注入在独立 daemon 上完成。见 `reports/cua-recovery-20261119-001259-089c4433/result.json` |
| 隔离浏览器会话恢复 | CUA | 仓库专项 4/4 | 会话可重启，旧标签页绑定不可复用，旧版本引用在下发前被拒绝。重新启动并绑定隔离浏览器后，新引用写入由本地页独立回报。见 `reports/browser-recovery-20261119-025329-e479d82d/result.json` |
| 隔离浏览器自然空闲过期 | CUA | 仓库专项通过 | 报告闲置期 300 秒；无触碰等待 370 秒后 session ended、浏览器 PID 退出。安全读重启 session 但拒绝旧 binding；新启隔离浏览器并绑定后通过。见 `reports/cua-idle-multicaller-20261119-034247-2c3be3b0/result.json` |
| 四 caller 持续写入 | CUA | 仓库隔离 150 秒通过 | 4×12 次 set_value 全由 Win32 原生读回验证；caller session/store 独立，错版本 ref 在下发前拒绝。共享桌面队列串行，平均每次动作约 12 秒；不得外推到生产网关或并行桌面动作。见 `reports/cua-idle-multicaller-20261119-034247-2c3be3b0/result.json` |

全量“动词×provider”登记见`reports/production-baseline-20261118-233212/capability-matrix.json`。无映射项明确为不支持；有映射但缺少本轮效果证据的项不标为已验收。

## 部署与回退

当前2026-11-20：UAC批准后同步app/ad/cua/registry四文件，40个代码/注册表文件哈希一致；配置与key哈希/ACL未变、无自动触发器。通知HTTP7/7、MCP7/7、基线15/15、verify_state5/5，共34/34；临时来源/靶窗/专用会话清理通过。当前汇总 `reports/notification-install-20261120-v2/final.json`。备份 `C:/Program Files/desktop-verbs/rollback/notification-20261120-v2/`；管理员回退 `<本机回退脚本> -Mode Rollback`。首轮v1因历史rollback目录属主检查失败自动回退，修正范围后v2通过；本轮未再次演练回退、未重验VPS。

以下为2026-11-18历史基线（不用于回退当前通知修复）：当时同步8个差异文件，40个dv/verbs文件一致；目录ACL检查1110项零违规、Medium代表文件写打开拒绝，普通shell Medium及已有专用提权High命令通过。

回退文件：`C:/Program Files/desktop-verbs/rollback/baseline-20261118-233212/`，包含旧文件与原始哈希manifest。管理员运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File <本机回退脚本> -Mode Rollback
```

此命令仅回退本轮8个文件并重启broker/gateway，保留认证配置；不是旧gateway架构回退。回退文件已验证，本轮未为演练再次切回旧代码。

实际入口报告：`reports/production-baseline-20261118-233212/live.json`、`protection-and-elevation.json`、`concurrency-chain.json`。本轮本机HTTP/MCP通过，不等于VPS远程隧道已经重新验收。
