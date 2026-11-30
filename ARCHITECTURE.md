# 架构与契约

本文只讲**契约**：什么东西是我们保证不变的，什么允许 provider 换。

---

## 1. 分层职责

| 层 | 负责 | 明确不负责 |
|---|---|---|
| contract | 动词表、ref 规范、错误码、回执格式 | 具体实现 |
| adapter | 把动词翻译成 provider 调用；ref 重定位；错误映射；回执组装；路由；中间件 | 自己实现点击/读取（那是 provider 的事，除非 `own` provider） |
| provider | 真正的 UIA 遍历、输入注入、CDP 会话 | 对外命名、错误语义、ref 生命周期 |

判据：**换掉所有 provider，contract 与 adapter 的代码不应改一行。**

---

## 2. ref 规范（最重要的一条）

### 问题

每个上游都有自己的元素句柄，而且都会过期：

| 上游 | 句柄形态 | 失效条件 |
|---|---|---|
| agent-desktop | `@s1b66sh2sop0kz:e8` | 下一次 snapshot 覆盖该窗口 |
| cua-driver | `element_token` + `snapshot_id`/`capture_id` | 快照被替换；节点重建 |
| 真实世界 | —— | 自动播放的进度文本每秒变一次，节点重建 |

如果对外透传上游句柄，调用方就被绑死在一个 provider 上，provider 一换全部脚本作废。

### 我们的做法：内容锚（anchor）

对外暴露的 ref **不是**上游句柄，而是我们生成的内容锚：

```
ref = "{app}|{window_title_hash}|{role}|{normalized_name}|{parent_path_hash}"
对外展示形如   R7f3a:click:提交
```

| 组成 | 说明 |
|---|---|
| `role` | UIA 角色（button/text/edit/option…） |
| `normalized_name` | 去空白、去实时变化部分（进度条、时间戳、倒计时）后的名字 |
| `parent_path_hash` | 祖先链角色序列的哈希，避免同名不同位置冲突 |
| 唯一性 | 同一窗口内该锚必须唯一；不唯一 → `ambiguous_ref`，绝不猜 |

### 生命周期

| 时机 | 行为 |
|---|---|
| `snapshot` / `find` 返回 | 注册 anchor → 当前 provider 句柄的映射，带 TTL |
| 动作前 | 用 anchor **重新定位**句柄；命中即执行，不命中则刷新一次快照再定位 |
| 定位到多个 | 立刻返回 `ambiguous_ref`，附候选列表（含 bounds），不执行 |
| 定位不到 | `stale_ref`，附「上一次命中时的 role/name/bounds」，提示重新 `snapshot` |

这样调用方拿到的 ref 只在「页面语义变了」时才失效，而不是「每次重绘」都失效。

---

## 3. 回执（receipt）

所有返回 `receipt` 的动词，统一结构：

```json
{
  "ok": true,
  "verb": "click",
  "ref": "R7f3a:click:提交",
  "provider": "ad",
  "verified": true,
  "observed": {
    "changed": ["tree:3 nodes", "title:'编辑资料'"],
    "method": "verify_state"
  },
  "duration_ms": 412,
  "extras": {}
}
```

| 字段 | 语义 |
|---|---|
| `ok` | 动作被 provider 接受并执行 |
| `verified` | **我们**做过一次校验（谓词或子树差异），确认真的生效 |
| `observed.changed` | 发生了什么变化；没有变化 = 很可能没生效 |
| `extras` | 开放字段，供中间件与未来扩展，不承诺稳定 |

规则：`ok: true` 但 `verified: false` 一律视为**未完成**，调用方不应继续下一步。这条直接解决「回执全是 unverified，每个动作都要补一次读」的老问题。

---

## 4. 错误码

本地动词（`read_text` = 截图 + 本机 Tesseract OCR，不走 provider 路由）见 [DEPENDENCIES.md](DEPENDENCIES.md)。错误码只有 10 个，见 [ERRORS.md](ERRORS.md)（0.9.5 起新增 `timeout`，0.9.6 起 `invalid_args`，0.9.9 起 `verify_failed`）。上游错误必须在 adapter 映射，**不允许直出**。

---

## 5. 路由

每个动词在 `verbs/registry.json` 里有 `map`，指向一个或多个 provider 实现。

| 规则 | 说明 |
|---|---|
| 默认 provider | 每个动词配置一个默认实现，优先选「语义完整」而非「能凑合」的那个 |
| 备选 | 默认实现返回 `unsupported_action` 时，按顺序尝试备选 |
| 能力探测 | 启动时读 provider 的 `status`/`health_report`，把不可用的 provider 从路由表剔除 |
| 不静默降级 | 降级必须出现在回执的 `provider` 字段里，调用方能看见是谁干的 |

---

## 6. 中间件

插在「动词 → provider」之间，不改 provider、不改契约：

| 中间件 | 作用 |
|---|---|
| `approve` | 危险动词（`click`/`type`/`page_upload`）前置审批钩子 |
| `record` | 记录每个动作的参数、回执、耗时，供轨迹导出与审计 |
| `redact` | 参数与回执脱敏（密码、cookie、文件路径） |
| `retry` | 只对 `stale_ref` / `needs_foreground` 自动重试一次，其它错误不重试 |

顺序固定：`redact → approve → record → retry → provider`。

---

## 7. 明确不做

| 不做 | 原因 |
|---|---|
| 合并两个 provider 的源码 | 会把两条上游生命周期绑在一起，此后每次它们发版都要调和 |
| 复制 / 挂载 / 改写用户的浏览器 profile | 会触发 cookie 解密失败，且是数据安全问题 |
| 对日常浏览器加调试端口 | Chromium 对默认 profile 有硬限制，绕过它等于赌用户的登录态 |
| 把上游工具名暴露给调用方 | 换 provider 即破坏兼容 |
| 万能抽象（把桌面与页面合成一套动词） | 语义差异太大，会造出又大又空的接口 |

## 7.1 已知限制

| 限制 | 影响 | 计划 |
|---|---|---|
| anchor 表按 **(provider, session)** 分区，**不按 window 分区** | 同一命名空间里对另一个窗口再取一次快照，会覆盖上一个窗口的 ref | 需要时再加 window 维度（会话维度已解决"会话结束后 ref 全死"的问题） |
| `verified` 只在 provider 支持 `verify_state` 时为真 | `ad` 没有该动词 → 动作类回执多为 `verified:false` + `extras.verify="not_attempted"` | 用 `is` + 快照差异给 `ad` 做兜底校验 |
| `cua` provider 依赖 daemon 版本 | 系统里那个是 0.6.8（无 `health_report`），不能直接用 | ✅ 已解：自己起 0.46.1 在 `\\.\pipe\dv-cua`（`tools/cua_daemon.py`），与系统那个隔离 |
| 单实例应用已在跑时 `launch` 不会开新窗口 | 想靠 `launch` 拉起浏览器/资源管理器窗口会落空 | 需要窗口时调用方自己 spawn，或等上游支持 `--new-window` 语义 |

---


## 8. 与 provider 的边界（谁修什么）

| 现象 | 该谁修 |
|---|---|
| 某控件读不到名字、树不全 | provider（或 `own` provider 补） |
| ref 一秒过期 | 我们（anchor + 重定位） |
| 回执不可信 | 我们（verify 中间件） |
| 错误码语义混乱 | 我们（映射表） |
| 上游工具有 bug | 先提 upstream；不许用 >3 个补丁都不行时再考虑 fork（见 PATCHES.md） |

## 9. daemon 的权限姿态

我们自己的 daemon（`\.\pipe\dv-cua`）跑 **standard + `--grant existing-profile`**：

- `standard` 是默认模式，其余边界（前台抢占、通知变更、物理键入）保持原样，我们靠错误码如实上报，不靠放大权限绕过。
- `--grant existing-profile` 只做一件事：允许 `page_prepare(strategy=existing_profile)` 附着你已经在跑的浏览器。上游仍保证 `copied_profile_data: false`。
- **实测结论：下载放不开**。`browser_download` 要求「host 侧的破坏性操作确认 + 事先批准的规范目录」，`unrestricted + --dangerously-bypass-approvals` 也照样拒绝（见 PROVIDERS 实测账）。所以不放宽到 unrestricted —— 宽了也没用，只会平白多给权限。
- 想真正支持下载，得由适配层自己当 MCP host（stdio + 确认交互），这是后续功能，不是配置问题。
