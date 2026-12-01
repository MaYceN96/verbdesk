# verbdesk

中文 | [English](README.en.md)

[![MaYceN96/verbdesk MCP server](https://glama.ai/mcp/servers/MaYceN96/verbdesk/badges/score.svg)](https://glama.ai/mcp/servers/MaYceN96/verbdesk)

让多个云端 agent 通过一张固定的动词表，共用一台 Windows 电脑的桌面、浏览器和命令行，并且每一步都带可核对的回执。

> 状态：0.10.1，Windows 10/11，Python。作者自用中，接口仍可能调整。
>
> 作者日常让 Muse、Hark 等云端 agent 通过它操作自己的 Windows 电脑。

## 和单 agent 桥接方案有什么不同

很多"让云端 agent 用我电脑"的项目是给一个 agent 用的桥：一条隧道或一个 SSH，一把 key，谁拿到谁就什么都能做。一个 agent 时这样够用。verbdesk 解决的是几个 agent 共用同一台电脑：

| | 单 agent 桥接 | verbdesk |
|---|---|---|
| agent 数量 | 一个 | 多个，各自是独立 caller |
| key | 共用一把 | 每个 agent 一把，可单独吊销 |
| 权限 | 全有或全无 | 每把 key 分 `gui` / `shell` / `shell:elevated` |
| 共用桌面 | 互相抢鼠标键盘 | 请求排队执行 |
| 管理员命令 | 在同一进程里跑 | 独立提权 broker，主人在本机确认 |
| 办成没有 | 只知道"发出去了" | 回执带 `verified` 和证据 |

## 它是什么

```
云端 agent A ─┐
云端 agent B ─┼─ HTTP / MCP ──> 网关（每个 caller 一把 key + 权限范围）
云端 agent C ─┘                   │
                                  ├─ 桌面/浏览器动词 ──> provider（agent-desktop、cua-driver，可替换）
                                  ├─ 普通 shell
                                  └─ 提权 shell ──> 受保护的提权 broker（另一进程、另一权限）
```

调用方只认识动词（`click`、`find`、`page_navigate`、`shell_run`……），不认识底层用的是哪个自动化驱动。设计目标是驱动出故障时可以替换或降级，而动词表不变。

## 适合谁：personal agent

为 personal agent 设计：一个人、一台自己的 Windows 电脑，身边有几个替自己办事的 agent（跑在云端、手机或别的机器上）。它们需要用到只在这台电脑上才有的东西，比如已登录的浏览器、本地软件和文件，但电脑仍归主人管：

- 每个 agent 是一个独立 caller，有自己的 key 和权限范围，可以随时单独吊销；
- 发 key、提权这类事必须主人在本机确认，agent 自己拿不到；
- 每一步都有回执和日志，事后能查清是谁、在什么时候、做了什么。

它不是给企业批量托管桌面用的，也不负责 agent 本身的推理和记忆。

## 四个硬点

### 1. 回执分级：做了 ≠ 做成了

每次调用同步返回一张收据：`ok / verified / checks / observed / result`。

- `ok=true` 只说明动作发出去了；`verified=true` 才说明事后核对过结果。`ok=true, verified=false` 按没办成处理。
- `verified` 尽量标注证据出处，有例外以 `ERRORS.md` / `CONTRACTS.md` 为准，例如导航用上游返回的新 URL 比对（`upstream_url`），上游自己说无法确认的就如实标 `unverifiable`，不拿不相干的检查凑数。

### 2. 带版本的 ref

元素引用不是上游驱动的临时句柄，而是本层管理的锚点：记录内容特征，句柄失效时按锚点重新定位；ref 的作用域是一条连接，连接或 caller 回收后旧 ref 自然失效，不会悄悄指到别的元素上。

### 3. 提权走独立 broker

需要管理员权限的命令不在普通网关里执行：

- broker 由最高权限计划任务启动，代码装在普通用户不可写的目录，启动前自检 ACL，发现可写就拒绝运行；
- 普通网关以受限的中等权限令牌运行，只能通过 broker 传给它的继承句柄提请求；
- 固定解释器与 `cmd.exe` 路径，拒绝调用方覆盖 `PATH`、`PYTHONPATH` 等变量；
- 提权审计写在普通用户只读的位置，与网关请求日志用 `request_id` 关联。

详见 `docs/ADR-002`、`docs/ADR-003`。

### 4. 多 caller 网关

- 一个 caller 一把 key，权限范围分 `gui` / `shell` / `shell:elevated`；key 的创建、轮换、吊销需要主人在本机安全桌面上确认。
- 请求有完整生命周期：同步调用、异步提交、查询、取消；排队时间和执行时间分开记。
- 多个 caller 共用一块桌面时排队执行，避免互相抢鼠标键盘。

## 动词

73 个桌面/浏览器动词，分 14 组（读取、操作、输入、状态、窗口、通知、剪贴板、核对、会话、批处理、页面等），另有 shell 组与网关管理动词（`whoami`、`gateway_status`、`keys_*`）。完整表见 [`VERBS.md`](VERBS.md)，单一来源是 `verbs/registry.json`。运行中的旧版本可能多出 6 个，为历史遗留，见 CHANGELOG。

## 作为 MCP 服务使用

MCP 入口是一个 stdio 服务，只有两个工具：`dv`（执行动词）和 `dv_verbs`（动词目录）。它是薄客户端：网关跑在 Windows 电脑上，MCP 服务可以跑在 agent 那一侧。

```json
{
  "mcpServers": {
    "verbdesk": {
      "command": "python",
      "args": ["-m", "dv.entry.mcp"],
      "cwd": "/path/to/verbdesk",
      "env": { "DV_GATEWAY_URL": "https://your-tunnel.example", "DV_API_KEY": "<caller key>" }
    }
  }
}
```

也可以用 `python tools/agent_access.py configure` 把地址和 key 存一次。没配网关时服务照样能启动、列出工具，`dv` 返回 `not_configured`。仓库附带 `Dockerfile`，用途相同。

## 快速了解

| 想看什么 | 看哪里 |
|---|---|
| 架构与分层 | `ARCHITECTURE.md` |
| 动词与参数 | `VERBS.md`、`GLOSSARY.md` |
| 回执与错误码 | `CONTRACTS.md`、`ERRORS.md` |
| 入口（HTTP / MCP / relay） | `ENTRY.md`、`docs/ADR-001`、`docs/ADR-005` |
| 云端 agent 怎么接入 | `docs/CLOUD-AGENT-ACCESS.md` |
| 底层驱动与补丁 | `PROVIDERS.md`、`PATCHES.md`、`DEPENDENCIES.md` |
| 真机验收基线 | `docs/CAPABILITY-BASELINE.md` |
| 主人面板（Kotlin 桌面程序：登录、看状态、管 key） | `panel/` |

底层驱动二进制不随仓库分发，用 `tools/fetch_vendor.py` 拉取；`config.example.json` 复制为 `config.json` 后按需修改。

## 安装主人面板

1. 在 [Releases](https://github.com/MaYceN96/verbdesk/releases/latest) 下载 `verbdesk-panel-*.msi`（或 `.exe`）。安装包未签名，Windows SmartScreen 会提示，点“更多信息 → 仍要运行”。
2. 准备好本仓库的一份 clone 和 Python 3.11 及以上。
3. 首次启动走向导：选语言 → 选项目目录与 Python（可自动探测）→ 设控制台密码（需 UAC 确认）→ 配置出口代理（可跳过）。
4. 进入控制台后可按顺序全启、反序全停各服务，签发与吊销 key（公开版不含 `mux` 终端池，见“已知限制”）。配置与日志在 `%LOCALAPPDATA%\desktop-verbs-panel\`。

## 已知限制

- 只支持 Windows；需要一个已登录的桌面会话（Session 1）。
- 不自动开机启动，按需手动启动。
- 请求记录只在内存中，网关重启后清空。
- `key_down` / `key_up` 上游驱动不支持；`click_at` 在安装版下的成功路径尚未完成验收。
- 面板的服务列表里有 `mux`（终端池）：它对接作者自用的外部组件，公开版不含。“全启”时 `mux` 会报 `Missing mux executable or script in project directory`，其余服务（sshd / relay / gateway / tunnel）不受影响，忽略即可。
- 远程访问需要自行准备隧道（作者使用 VPS 反向 SSH 隧道，网关只监听回环地址）。
- 网关和提权 broker 都只应监听本机回环地址，不要直接暴露到公网。安全问题请看 [`SECURITY.md`](SECURITY.md)。

## 许可

Apache-2.0。第三方组件见 `THIRD_PARTY_NOTICES.md`。
