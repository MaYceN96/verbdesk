# ADR-003: 受保护的 Python 提权 broker 与继承句柄通信

> 状态：生产56202、活动提权树撤销、整套stop/start及本机/VPS/完整SSH回归通过；按需启动，无登录/开机自启
> 日期：2026-11-17
> 决策人：用户 + Hermes
> 前置：ADR-002-shell-auth-elevation-events.md

## 0. 问题

ADR-002 的 named pipe helper 只校验客户端 SID。helper 与普通 gateway 属于同一 Windows 用户时，浏览器、脚本或其他同用户进程也可能连接 `\\.\pipe\dv-elevated`，绕过 gateway 的 API key 与 `shell:elevated` scope。helper 任务直接从仓库目录运行时，普通用户可改高权限代码；`.state` 审计也可被普通用户篡改。

## 1. 决策

暂不打包 exe，采用 Python 实现，但改变进程拓扑：

```text
计划任务（最高权限）
  └─ elevated_broker（受保护安装目录）
       ├─ 使用 broker token 的受限 Medium 派生 token 启动 gateway
       ├─ 通过两条匿名继承管道与 gateway 建立专用双向通道
       ├─ 高权限 Job Object 管理 elevated job
       └─ 写 C:\ProgramData\desktop-verbs\audit-elevated.jsonl

普通 gateway（Session 1，TokenElevation=0，Medium）
  ├─ HTTP 认证与 scope 判断
  ├─ 普通 shell / GUI / SSE
  └─ 只有继承到的句柄可请求 elevated broker
```

公开 HTTP API 保持不变。`shell:elevated` 仍由 gateway 根据 API key 判定；broker 的 caller 字段是审计与 owner 隔离信息，不作为独立认证边界。named pipe helper 不再作为新方案安装。

## 2. 安全边界

- broker、gateway 启动文件和依赖复制到 `C:\Program Files\desktop-verbs\`；计划任务不直接执行用户可写仓库。
- broker 使用显式可继承句柄，只把专用协议句柄传给它启动的 gateway；关闭父端对应句柄，避免复用或泄漏。
- 当前实现使用 broker token 的受限 Medium 派生 token（restricted_medium_token），通过 `CreateProcessAsUserW` 启动 gateway；实测 Session 1、TokenElevation=0、Medium。Explorer token 探针是历史实验，不代表当前启动实现。
- elevated 命令使用固定 `C:\Windows\System32\cmd.exe /d /s /c`；拒绝调用方覆盖 `PATH`、`PATHEXT`、`COMSPEC`、`PYTHONPATH`、`PYTHONHOME`、`CLASSPATH` 等变量。默认只使用受控环境。
- `cwd` 必须是本地已存在目录；后续安装阶段可收紧为 allowlist。第一版拒绝 UNC 路径和临时目录。
- 提权审计写入 `C:\ProgramData\desktop-verbs\audit-elevated.jsonl`；普通用户只读，SYSTEM/Administrators 可写。gateway 保留请求侧审计，用 `request_id` 关联。
- broker 启动前检查受保护目录、脚本和解释器 ACL；发现普通用户可写则拒绝启动。

## 3. 协议

两条匿名管道组成双向通道，沿用 4 字节 little-endian 长度 + UTF-8 JSON frame：

- gateway → broker：`ping`, `run`, `start`, `status`, `kill`, `jobs`, `shutdown`
- broker → gateway：每个请求一个响应 frame
- 每个请求带 `request_id`、`protocol`、`caller`；broker 不接受来自 HTTP 客户端的独立连接。
- 断管道视为 broker unavailable；gateway 不自动降级为管理员执行。
- broker 给每个 job 记录 owner caller；status/kill/jobs 只允许 owner，未来 admin 由 gateway 显式转发管理能力。

## 4. 生命周期

- 安装脚本只创建/更新受保护副本和任务定义，复制或更新需要 UAC。
- 任务无自动触发器，双击start.bat按需启动最高权限broker，再由broker启动普通gateway；未来生命周期绑定上层程序进程，不配置登录/开机自启。
- gateway 退出或通道断开时 broker 清理自身 job；broker 退出时不留下可复用的 elevated endpoint。broker 退出保留普通 gateway，普通 GUI/shell 继续服务；提权请求返回 provider_unavailable。
- 升级 broker/helper 必须重新安装并经过 UAC；不从仓库热加载。
- 撤销通过删除任务并停止 broker；不修改 gateway 公开端口。

## 5. 验收

1. 受保护目录普通用户不可写；ProgramData 审计普通用户不可写。 **（普通 token 文件写拒绝 6/6；安装版目录树 ACL 1065 项、0 违规；见 §7.5/7.6。目录树为 ACL 配置检查，普通 token 实际写打开覆盖三个代表文件。）**
2. broker 启动的 gateway 为 Session 1、TokenElevation=0、Medium；公开 56202 仍可用。
3. 随机同用户进程无法发现或连接 broker 通道。
4. 无 elevated key 时 `elevated=true` 返回 `denied`。
5. 专用 elevated key 只在后续用户批准安装后创建；提权命令、环境、cwd、超时、Job Object、审计和撤销全部验收。
6. broker/gateway 断线时普通 GUI/shell 继续可用，elevated 请求快速返回 `provider_unavailable`。

## 6. 实施范围

新增：`dv/elevated_broker.py`、`dv/broker_client.py`、`bin/dv-broker-install.ps1`、`bin/dv-broker-uninstall.ps1`、`bin/dv-broker-selftest.py`。

改动：`dv/entry/http.py` 的内部 elevated client 注入、`dv/shell.py` 的安全环境/cwd策略、`start.bat`/`stop.bat` 的 gateway 生命周期。

保留：ADR-002 的 HTTP 认证、caller 推导、Job Object、SSE、普通 shell owner 隔离。旧 `dv/elevation.py` 和 `elevated_helper.py` 归档前不删除，避免未验证时破坏回退路径。

## 7. 实施记录（补录）

### 当前补验：安装修复同步与本机入口基线

2026-11-18同步8个差异代码/registry文件，40个dv/verbs文件与仓库哈希一致；原文件和哈希manifest保存在受保护rollback/baseline-20261118-233212。配置/key未变，任务XML无自动触发器。目录ACL1110项零违规，实际Medium隔离解释器对代码/运行时/审计写打开拒绝通过；普通HTTP shell Medium、既有专用提权HTTP命令High通过。本机生产HTTP/MCP14/14，caller/ref/version隔离与实际原生控件读回通过；并发重复读完整回执、失败chain停止通过。详见`CAPABILITY-BASELINE.md`及`reports/production-baseline-20261118-233212/`。本轮未重新验VPS隧道或整套stop/start；以下旧记录保留为各阶段历史证据。

> **本段由 default profile 的 Hermes agent 事后补写**（2026-11-17），非原执行者自述。
> 依据：xingchi profile 会话 `local-d763c2…` rowid 870–881 原文 + 磁盘 / ACL / git 直接核实。

### 7.1 已完成：受保护副本安装

| 项 | 事实 |
|---|---|
| 安装脚本 | `<本机脚本目录>/install-broker-protected.ps1`（02:12，2514B），执行返回 `install exit=0` |
| 代码副本 | `C:\Program Files\desktop-verbs\`，868 文件：`runtime\`（uv 3.11.15 精简解释器，`python311._pth` = `Lib / DLLs / ..\app`）、`app\dv`（含 `entry/`、`providers/` 全模块）、`app\verbs`、`app\vendor`（ad/cua provider exe）、`app\config.json` |
| 数据副本 | `C:\ProgramData\desktop-verbs\`：`audit-elevated.jsonl`（0 字节）、`install-result.json`（`installed=true, task_created=false`） |
| ACL | 断开继承；SYSTEM / Administrators = FullControl；Users = ReadAndExecute；`icacls /reset /T` 已扫全部子项 |
| 副本一致性（补录者复核） | `broker_launcher / broker_restricted_token / broker_supervisor / broker_transport / broker_client / shell / elevated_broker / entry/* / providers/*` 与仓库目录逐文件 md5 一致 |
| 副本可运行性（补录者复核） | 副本解释器 `-I` 隔离运行通过；`sys.path` 仅 `runtime\Lib`、`DLLs`、`app`，无 site-packages、无仓库路径；`import dv.broker_supervisor` 成功 |

### 7.2 部署未完成项（历史 PID 不代表当前观测）

- 计划任务未创建（`task_created=false`），broker 从未以真实高权限常驻运行。
- 生产 `56202` 未接管：监听 PID 7952 仍是旧 gateway 链路。
- `shell:elevated` 未发放。
- §5 验收第 1 条：普通 token 代表文件写拒绝见 7.5；完整目录树 ACL 配置扫描及不安全启动拒绝见 7.6。

### 7.3 中断点：最后在测什么

- 02:18 写 `<本机脚本目录>/verify-protected-install.py`（914B）。目的：以**非提权进程**打开副本的代码 / 运行时 / 审计文件，断言 `PermissionError`，证明"普通用户不可写"（§5-1 本地半段）。
- 第一次执行（rowid 876）：只回表头 `ExitCode --------`，脚本未被真正拉起，无 JSON 输出。
- 第二次执行（rowid 878）：PowerShell 解析失败——`C:\Program Files` 的引号在拼接 `$cmd` 时被吞，`ParserError: UnexpectedToken`，退出码 1。
- 随后该轮返回 `This turn did not complete`（rowid 879），turn 中断；重发后为 `Your request was not processed`（rowid 881）。
- 原执行者当时已正确指出"管理员上下文下写入成功不能证明普通用户被拒"，但没来得及补测就断了。
- **历史中断时状态**：当时仅核对了 ACL 配置；普通权限实测已在后续 §7.5 完成。

### 7.4 同期遗留

- ADR-002 / ADR-003 全部变更**无 Git 提交**：`git log` 停在 `6c74af8`；`docs/ADR-002*`、`docs/ADR-003*`、`dv/*.py`（auth / broker_* / chain / elevated_* 等）均 untracked 或 modified。
- 会话中记的"git 不可用（`/mingw64/bin/git` Permission denied）"是环境问题；`C:/Program Files/Git/bin/git.exe` 可正常运行。
- 补录时 `:2222` 无监听，隧道在 UAC 重启后未拉起；`127.0.0.1:56202` 仍在（旧链路）。

### 7.5 续接验收：普通权限写拒绝与导入隔离

- 新增 `<本机脚本目录>/verify-protected-install-v2.py`；通过短 cmd 包装文件避免前次 PowerShell 路径引号问题，使用 runas trustlevel 0x20000 启动安装版 Python `-I`。
- 直接查询验证子进程 token：TokenElevation=0，Integrity SID=S-1-16-8192；不以启动命令或管理员组成员关系代替权限证据。
- 安装版 sys.path 仅 runtime/Lib、runtime/DLLs、app；supervisor 从 Program Files 副本导入。
- 对 broker_supervisor.py、runtime/python.exe、ProgramData/audit-elevated.jsonl 以 O_WRONLY 打开，均返回 PermissionError(errno=13)，未写入或截断内容。Python 此路径的 winerror 为 null，按 errno=13 正确判定。
- 6 项断言全部通过，验证进程 exit=0。报告：`reports/adr003/protected-install-verification.json`。
- 范围：所测现有文件的有效写拒绝及隔离导入；不宣称目录树逐项 ACL、生产生命周期、断线、撤销已通过。本次未创建任务、切换生产或发放 elevated key。

### 7.6 安装版链路、启动前保护、断线及强制终止验收

- 安装版核心链路/断管道 22/22、独立 supervisor 10/10，两个进程 exit=0；目录树检查最终 1065 项、0 违规。不安全 repo 根目录启动 exit=1，56203 无监听。
- 使用安装版 Python 与模块；High broker 与 Session 1 Medium gateway 实测，ad/GUI snapshot/普通 Medium shell/High shell、scope/env/UNC cwd/跨 caller status/kill 拒绝及 owner 操作通过。
- 新增 broker_acl.py；修改 broker_supervisor.py、elevated_broker.py、shell.py、entry/http.py。安装版普通 shell 审计位于 LOCALAPPDATA/desktop-verbs/gateway-state；提权审计仍为受保护 ProgramData。
- BrokerServer 取消阻塞读触发断管道清理自有 job；独立 supervisor 被强制终止时提权进程退出且延迟子进程标记未出现。两种情况下普通 shell/GUI 继续可用，提权快速 provider_unavailable；HTTP 200 回执错误码单独判定。
- 修复审计并发追加竞争，新增记录逐行 JSON 解析通过；此前失败测试产生的坏行原样保留，未删改历史。health HTTP 503 因 cua 未运行，ad 明确健康，不声称全 provider 健康。
- 报告：reports/adr003/installed-chain-verification.json、installed-supervisor-verification.json；对应退出码文件 installed-run-exit.json、supervisor-run-exit.json。
- 临时 56203 已关闭、临时 key 已删。此节为临时安装版历史验收，后续生产状态见下节。

### 7.7 生产运行中提权任务撤销验收

- 生产DV-ProtectedBroker实际Revoke（禁用+停止任务），撤销前明确观察到提权Python根进程及两个子进程；对三个预先持有的SYNCHRONIZE句柄等待退出均通过，延迟15秒写文件标记未出现。
- 撤销期间普通Medium shell/GUI可用，专用提权key返回provider_unavailable；恢复任务后High shell/普通Medium shell/GUI通过，VPS补验6/6。
- 报告：reports/adr003/production/active-job-revoke.json（12/12、completed=true）、active-job-revoke-exit.json（exit_code=0）、vps-after-active-revoke.json。
- 后续整套stop/start已实测通过，见7.8；注销/重启触发仍未验。

### 7.8 整套停止/启动回归

- 实际执行原stop.bat/start.bat；独立控制台启动，full-stop-start.json 11/11、completed=true，full-stop-start-exit.json exit_code=0。停止sshd/gateway/隧道且保留relay，之后22/56201/56202/代理与隧道锁恢复。
- mux pane.list应用层成功；VPS HTTP6/6；经VPS跳板2222完整Windows SSH登录exit=0、whoami=desktop-vusbhps\\admin。
- 首轮无控制台重定向启动失败已恢复并重跑；47821是只bind的单实例锁，不能用connect证明不存在。运维mux连接文件位于Hermes根目录，RPC名为pane.list。
- 本轮只修正验收脚本，未改生产实现，未注销/重启。证据位于reports/adr003/production/{full-stop-start,mux-after-full-start,vps-after-full-start,ssh-after-full-start}.json。

