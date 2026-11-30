# shell 与提权 helper 使用手册

> 配套决策：`docs/ADR-002-shell-auth-elevation-events.md`
> 面向：要在这台机器上跑命令的 agent、以及要装/撤提权的用户

---

## 1. 先建 key（shell 没有 key 跑不了）

```bash
cd /path/to/verbdesk

# 只操作界面
python bin/dv-keys.py create --caller my-agent --scopes gui

# 界面 + 普通 shell（gateway 自身权限）
python bin/dv-keys.py create --caller my-agent --scopes gui,shell

# 再加提权 shell（谨慎）
python bin/dv-keys.py create --caller my-agent --scopes gui,shell,shell:elevated

# 管理身份：能看所有 caller 的事件
python bin/dv-keys.py create --caller ops --scopes gui,admin

python bin/dv-keys.py list                      # 脱敏列表
python bin/dv-keys.py rotate --caller my-agent --scopes gui,shell   # 轮换
python bin/dv-keys.py revoke --caller my-agent  # 撤销
```

- key 文件：`.state/api-keys.json`，只存 sha256，明文**只打印一次**。
- gateway 每 60 秒按 mtime 自动重载，改 key 不用重启。
- 没有 key 文件时：界面动词仍可用（兼容旧 `X-Caller`），**shell 一律拒绝**
  （`scope_denied`）。这是故意的——shell 不允许先于认证可用。

请求头：

```bash
curl -H "X-API-Key: dv_xxx" ...
```

`args.caller` / `X-Caller` 在有 key 时一律忽略：caller 由 key 推导。

---

## 2. shell 动词

| 动词 | 作用 | 关键参数 |
|---|---|---|
| `shell_run` | 跑一条命令并等结果 | `command`, `cwd`, `timeout_s`, `wait_s`, `stdin`, `env`, `max_chars`, `elevated` |
| `shell_start` | 异步起一条命令 | 同上（无 `wait_s`/`max_chars`） |
| `shell_status` | 取 job 状态与输出 | `job_id`, `max_chars` |
| `shell_kill` | 按 job 终止整棵进程树 | `job_id` |
| `shell_jobs` | 列出本进程的 job | — |

```bash
# 普通 shell
curl -s -X POST http://127.0.0.1:56202/call \
  -H "X-API-Key: $DV_API_KEY" -H "Content-Type: application/json" \
  -d '{"verb":"shell_run","args":{"command":"cd","cwd":"<repo>"}}'

# 长时间任务：timeout_s 超过 20s 就自动转异步，先回 job_id
curl -s -X POST http://127.0.0.1:56202/call -H "X-API-Key: $DV_API_KEY" \
  -d '{"verb":"shell_run","args":{"command":"ping -n 60 127.0.0.1","timeout_s":120}}'
# → {"ok":true,"status":"running","job_id":"job_xxx", ...}

curl -s -X POST http://127.0.0.1:56202/call -H "X-API-Key: $DV_API_KEY" \
  -d '{"verb":"shell_status","args":{"job_id":"job_xxx"}}'

curl -s -X POST http://127.0.0.1:56202/call -H "X-API-Key: $DV_API_KEY" \
  -d '{"verb":"shell_kill","args":{"job_id":"job_xxx"}}'
```

回执结构（与界面动词同一套）：

```json
{
  "ok": true, "verified": true, "exit_code": 0, "status": "exited",
  "stdout": "...", "stderr": "...", "cwd": "<repo>",
  "elapsed_ms": 21, "job_id": "job_abc", "pid": 1234,
  "truncated": {"stdout": {"bytes": 3002, "omitted_chars": 2802}},
  "elevated": false, "provider": "shell"
}
```

- `ok=false` + `error.code=nonzero_exit`：命令跑了，退出码非 0。
- `error.code=timeout`：超时，job 已按 job 终止，已收到的输出仍带回。
- 输出默认每流保留 400 万字节（头 512KB + 尾部滚动），回执按 `max_chars`
  再截断，中间标 `...[截断 N 字符]...`。
- **终止只按 job**（`TerminateJobObject`），从不按进程名杀。

---

## 3. 提权 helper（一次 UAC，永久免弹窗）

```powershell
# 安装：注册「登录时以最高权限运行」的计划任务，并立刻启动 + 自检
powershell -ExecutionPolicy Bypass -File <repo>\bin\dv-elevated-install.ps1
#   -Repo 指定仓库路径；-TaskName 指定任务名（默认 DV-ElevatedHelper）

python bin\dv-elevated-ping.py        # 在线？提权？
powershell -ExecutionPolicy Bypass -File <repo>\bin\dv-elevated-uninstall.ps1   # 撤销
```

原理：

```
gateway（普通权限，Session 1）
  └─ \\.\pipe\dv-elevated  ──▶ helper（管理员 token，Session 1）
       DACL: SYSTEM / Administrators / 当前用户
       标签: S:(ML;;NW;;;ME) ← 没有这条，中等完整性进程读不了高完整性 pipe
```

- helper **不监听任何 TCP**，只有本地 pipe。
- 每个连接校验客户端 SID 必须与 helper 相同；`--allow-caller` 可再收窄 caller。
- 提权调用写 `.state/audit-elevated.jsonl`（caller / 命令 / cwd / job / pid /
  exit code / 是否超时）。
- gateway 永不提权：helper 挂了，界面动词和普通 shell 照常。

```bash
curl -s -X POST http://127.0.0.1:56202/call -H "X-API-Key: $DV_API_KEY" \
  -d '{"verb":"shell_run","args":{"command":"whoami","elevated":true}}'
# → {"provider":"shell-elevated","elevated":true,"stdout":"...\\Admin","client_pid":...}
```

没装 helper / 没起任务时的回执：

```json
{"ok": false, "error": {"code": "provider_unavailable",
 "message": "提权 helper 未运行（计划任务未安装/已退出）"}, "elevated": true}
```

---

## 4. 事件流（SSE）

```bash
# 持续收；-N 关掉 curl 缓冲
curl -N -H "X-API-Key: $DV_API_KEY" http://127.0.0.1:56202/events

# 断线续传：带上最后收到的事件 id
curl -N -H "X-API-Key: $DV_API_KEY" -H "Last-Event-ID: 128" http://127.0.0.1:56202/events
```

事件类型：

| event | data 要点 |
|---|---|
| `gateway.ready` / `gateway.draining` | 起停（所有人可见） |
| `shell.start` / `shell.output` / `shell.exit` | job_id、stream、text、exit_code |
| `chain.start` / `chain.step` / `chain.done` | chain_id、index、ok |
| `verb.error` | 界面动词内部异常 |

隔离：默认只收自己 caller 的事件；`admin` scope 收全部。环形缓冲 2000 条，
`Last-Event-ID` 早于缓冲起点时只能收到当前还在缓冲里的事件（不报错）。

---

## 5. 链式排队 `/chain`

```bash
curl -s -X POST http://127.0.0.1:56202/chain -H "X-API-Key: $DV_API_KEY" \
  -H "Content-Type: application/json" -d '{
    "steps": [
      {"verb": "snapshot", "args": {}},
      {"verb": "click", "args": {"ref": "{{steps.0.receipt.observed.ref}}"}}
    ],
    "stop_on_error": true
  }'
```

- 整链持桌面写锁：别人的写操作排队等这条链跑完，读不占锁。
- 上限：50 步 / 600 秒。
- 失败收尾：显式 `cleanup` 按给定顺序执行；`key_down` 没有配对的 `key_up` 时框架自动补。
- 占位符取不到值 → `invalid_args`，不会猜一个参数继续。

---

## 6. 排查

| 现象 | 检查 |
|---|---|
| `401 missing_key` / `invalid_key` | 请求头是否带 `X-API-Key`；`python bin/dv-keys.py list` 看 key 是否被撤 |
| `403 scope_denied` | key 的 scopes；提权还要 `shell:elevated` |
| `provider_unavailable`（提权） | `python bin/dv-elevated-ping.py`；`.state/elevated-helper.log` |
| shell 立刻 `exit_code=1` 且 stderr 空 | 命令本身不存在 / cmd 解析失败，换个写法（`where xxx`） |
| `/health` 503 | `providers` 里谁不 ok（cua daemon 常没起，属正常） |
| SSE 收不到事件 | 是否用 `-N`；caller 是否与事件 caller 一致（或用 admin key） |
| 端口被占 | `Get-NetTCPConnection -LocalPort 56202 -State Listen`，按 PID 精确 kill |

日志与状态都在 `.state/`：

```
.state/api-keys.json                 key（只有 hash）
.state/audit-shell.jsonl             普通 shell 审计
.state/audit-elevated.jsonl          提权 shell 审计
.state/audit-elevated-requests.jsonl gateway 侧转发审计（超时/失败）
.state/elevated-helper.log           helper 进程日志
```
