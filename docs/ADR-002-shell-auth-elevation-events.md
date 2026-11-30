# ADR-002: S3 链式排队 + shell 动词 + gateway 认证 + 提权 helper + 事件流

> 状态：**框架已实现，已验证**（2026-11-15，见 §8；细节待定项已落地，见 §9）
> 日期：2026-11-15
> 决策人：项目维护者
> 前置：`docs/ADR-001-http-gateway.md`、`docs/PLAN-session1-concurrency.md`

## 0. 目标

让 agent 从“点界面”升级成“完整使用这台机器”。shell 一上线就等于远程执行，所以**认证与 shell 同一版本落地**，不允许 shell 先于认证出现在任何分支的可运行状态。

## 1. S3 链式排队

- **链** = 一次请求提交一串步骤，整链持有桌面写锁，其他 caller 的写操作插不进来。顺带解决“A 的 snapshot 和 click 之间被 B 换了前台”。
- 读动词仍可并行，不占链。
- **失败收尾**：链中途失败必须执行收尾步骤——drag 停在 hold 时松开鼠标，按住的修饰键抬起。收尾由框架保证，不依赖调用方。
- 待定：
  - 链最长时长 / 步数上限
  - 链内能否引用上一步结果作下一步参数（如 find 返回的 ref 传给 click）

## 2. shell 动词

- 回执：`exit_code`、`stdout` / `stderr`（截断并标注截断长度）、`cwd`、耗时。
- 超时必填默认值；超过同步阈值的命令返回 `job_id`，输出走事件流。
- 进程用 **Job Object** 包起来，终止按 job 终止，**不按进程名杀**（F-08 探针按进程名杀 pythonw.exe 误杀 relay 的教训）。
- 运行在 Session 1（与桌面同一用户环境），不在 Session 0。
- 两档：普通 shell（gateway 自身权限）、提权 shell（转给提权 helper，见第 4 节）。

## 3. gateway 认证（与 shell 同时上线）

- 每个 agent 一把 key；**caller 由 key 推导**，不再信任 `X-Caller` 自报（修复冒充，ref 归属与写锁隔离才真正成立）。
- key 带权限范围：
  - `gui` — 界面动词
  - `shell` — 普通 shell
  - `shell:elevated` — 提权 shell
  不是每个 agent 都拿 shell。
- 默认 bind 从 `0.0.0.0` 收回到 `127.0.0.1`（或显式指定 IP），关联 F-19。
- key 存储与轮换方式待定。

## 4. 提权：用户一次授权，永久有效

- 做法：登录时由**计划任务以“最高权限”**拉起一个提权 helper。用户只在建任务时点一次 UAC，之后永久免弹窗。
- **gateway 本身保持普通权限**，只把 `shell:elevated` 范围的请求转给 helper。gateway 出问题不等于管理员失守。
- helper 只接受来自本机 gateway 的请求（本地 named pipe + ACL）。
- 提权调用单独写审计日志（caller、命令、时间、exit code）。
- 撤销：删除该计划任务即撤销。

## 5. 事件流

- 采用 **SSE**（`GET /events`），仍是 HTTP，curl 能收；带 event id，断线用 `Last-Event-ID` 续传。与原计划“不做 WebSocket”不冲突。
- 推送内容：
  - shell 输出与 job 结束
  - 长链进度、失败与收尾结果
  - 窗口 / 前台变化
  - 审批请求（approve 中间件经 HTTP 时的出口）
  - gateway 健康变化（draining 等）
- 解决此前两个缺口：上游 120s 调用硬等；审批请求弹给谁。
- 待定：事件按 caller 隔离，还是另设一个能看全部的管理身份。

## 6. 云 agent 入口：隧道加 56202 转发

- 现状：VPS 上 `127.0.0.1:2222` 是反向转发口，通向本机 sshd。云 agent 打不到本机 56202。
- **不能把 gateway 改到 2222**：同一端口只能接一个服务，会和 sshd 转发冲突。
- 做法：在现有隧道（`<本机脚本目录>/tunnel.py`，同一条 SSH 连接）里**再加一条反向转发**：VPS `127.0.0.1:56202` → 本机 `127.0.0.1:56202`。不新增进程。
- VPS 上的 agent 直接打 `127.0.0.1:56202`；VPS 以外的 agent 需要 VPS 侧另设带认证（§3）的入口，不直接把 56202 绑公网。
- 本机 gateway 随之可从 `0.0.0.0` 收回到 `127.0.0.1`（隧道走 loopback 即可）。
- 隧道断开 / 电脑睡眠时，VPS 侧 56202 连接被拒；云 agent 应据此判定“桌面离线”，而不是重试到超时。
- 涉及 SSH，改前告知用户。

## 7. 不做的

- 不让 gateway 以管理员身份常驻
- 不按进程名终止任何进程
- 不做 WebSocket（SSE 足够）

---

## 8. 实现状态（2026-11-15）

### 新增文件

| 文件 | 说明 |
|---|---|
| `dv/shell.py` | shell 执行层：Job Object 包裹、挂起→入 job→恢复、按 job 终止、头尾保留的截断、watchdog 超时、`shell.*` 事件、审计 |
| `dv/elevation.py` | 提权传输层：named pipe 客户端（4 字节长度前缀 + JSON）、SDDL（SY/BA/本用户 + `S:(ML;;NW;;;ME)`）、token SID/提权检测、审计写入器 |
| `dv/entry/elevated_helper.py` | 提权 helper 进程：每 worker 一个 pipe 实例、校验客户端 SID、Job Object 执行、`--self-test` 自测 |
| `dv/auth.py` | key→caller、scopes（gui / shell / shell:elevated / admin）、`KeyStore`（只存 sha256、明文只出现一次）、`Guard` |
| `dv/events.py` | 事件总线：单调 id、环形缓冲、`Last-Event-ID` 续传、按 caller 隔离 + admin 全量、慢订阅者丢旧、SSE 序列化 |
| `dv/chain.py` | 链式排队：整链持 `App._write_lock`、失败收尾（显式 + `key_down`→`key_up` 自动推导）、`{{steps.N.receipt.x}}` 占位符 |
| `bin/dv-keys.py` | key 管理 CLI：create / list / revoke / rotate |
| `bin/dv-elevated-install.ps1` | 建「登录时最高权限」计划任务（一次 UAC），立即启动并 ping 验证 |
| `bin/dv-elevated-uninstall.ps1` | 删任务 = 撤销提权 |
| `bin/dv-elevated-ping.py` | helper 连通性/提权状态探针（只读） |

### 改动文件

| 文件 | 改动 |
|---|---|
| `dv/entry/http.py` | 认证前置（key→caller，`args.caller` 忽略）、`/events` SSE、`/chain`、shell 动词分发（普通/提权两档）、`/verbs` 加 shell 组、`/health` 加 auth/events/shell/elevation/chain、默认 bind 改 `127.0.0.1`、`_ThreadedHTTPServer` 改 `ThreadingTCPServer`（原实现名为 threaded 实为串行，一条 SSE 会卡死全站）、`App._write_lock` 换 `RLock` 以支持整链持锁 |

### 已实测（真实执行，非纸面）

| 项 | 结果 |
|---|---|
| shell 同步 / 退出码 / stderr 分离 | `echo` → exit 0，`exit 3` → ok=false + `nonzero_exit` |
| shell 超时 | `ping -n 10` + `timeout_s=2` → 2.0s 终止，`error.code=timeout`，已收输出保留 |
| shell 按 job 终止整棵树 | `start /b cmd /c "ping … & echo alive> file"`，kill 后 7s 标记文件未生成 |
| 自动异步 | `timeout_s=40`（> 20s 阈值）→ 立即回 `job_id`，`shell_status` 由 running → exited |
| 截断 | 3000 字符 + `max_chars=200` → 保留 220 字符，标 `omitted_chars=2802` |
| 提权转发 | gateway → pipe → helper → Job Object，回执 `provider=shell-elevated`、`elevated=true`、带 `client_pid` |
| 提权超时 | helper 侧同样 2s 终止，审计写 `status=timeout` |
| pipe ACL + 完整性标签 | **中等完整性（`runas /trustlevel:0x20000`）客户端连上高完整性 helper** —— 这正是非提权 gateway 的真实路径 |
| scope 隔离 | 只有 `gui,shell` 的 key 提权 → `denied`；无 key 文件时 gui 放行、shell 一律 `scope_denied` |
| caller 不可冒充 | `args.caller=admin-tester` 被忽略，回执 caller 仍是 key 的 caller |
| SSE | 事件 id 单调、`Last-Event-ID=3` 重放 4/5、tester 看不到 admin 事件、admin 能看到 tester 事件 |
| 审计 | `.state/audit-shell.jsonl`、`.state/audit-elevated.jsonl` 均有 caller/命令/exit_code |
| 链 | 读链成功；失败在第 1 步停止并回 `chain_failed`；`key_down` 自动补 `key_up` 收尾；占位符取不到值 → `invalid_args`；写动词链不死锁 |

### 未做 / 已知限制

| 项 | 说明 |
|---|---|
| 提权 job 的输出不走 SSE | helper 与 gateway 是两个进程，gateway 只能转发请求；提权 job 的输出用 `shell_status` 轮询。要真流式得让 helper 回连 gateway 的事件口（后续） |
| `key_down`/`key_up` 上游不支持 | 当前 ad provider 在 stateless 模式返回 `ACTION_NOT_SUPPORTED`；链的收尾框架已就位，等 provider 支持 held input 后自动生效 |
| `/chain` 只跑登记动词 | shell 动词不在 chain 里（shell 自己已有 `job_id`，不需要链） |
| 计划任务未在本机安装 | 安装需要一次 UAC，由用户执行 `bin/dv-elevated-install.ps1`；本次验证用手动启动的 helper |
| 隧道 §6 未做 | 归部署方自行准备 |

---

## 9. 待定项的落地结论

| 原待定项 | 结论 |
|---|---|
| §1 链最长时长 / 步数上限 | `MAX_STEPS=50`、`MAX_SECONDS=600`，超了直接拒（`invalid_args` / `timeout`） |
| §1 链内引用上一步结果 | 支持 `{{steps.<index>.receipt.<字段>}}`，整值占位保留原类型；取不到值报 `invalid_args`，不猜 |
| §3 key 存储与轮换 | `.state/api-keys.json`（gitignore），只存 sha256；`bin/dv-keys.py rotate` 建新撤旧；gateway 每 60s 按 mtime 自动重载 |
| §5 事件隔离 | 默认按 caller 隔离；`admin` scope 看全部；`audience="all"` 的系统事件（gateway.ready / draining）所有人可见 |
| §2 两档 shell 的分界 | 普通 = gateway 自身权限（Session 1 用户环境）；`elevated=true` → 提权 helper（管理员 token，同 Session 1） |

### 新增的错误码（不改 `errors.py` 的 10 个对外码）

shell 回执沿用 `ok/verified/error.code` 结构，`error.code` 可能是
`timeout` / `denied` / `invalid_args` / `provider_unavailable`（现有码），外加
`nonzero_exit`（命令跑了但退出码非 0，不是框架错误）与 `internal`。

