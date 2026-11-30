# 计划：Session 1 常驻层 + 并发架构

> 代号 dsh 维护 | 2026-11-15
> 范围：框架、架构、工具链。**不包含 bug 修复与调试。**
> 前置阅读：`docs/ADR-001-http-gateway.md`

---

## 0. 目标

**云 agent 进来后，除了网络延迟，感觉不到自己在远程操作。**

它发一个 HTTP 请求，得到回执，跟操作本地机器一样。不需要写 MCP 脚本，不需要知道 relay 是什么，不需要关心中间有几层。

## 1. 现状（2026-11-15）

```
Session 0（SSH / 云 agent 落点）
  │
  │  HTTP POST http://<host>:56202/call
  │  curl GET http://<host>:56202/verbs
  │
  ▼  TCP（本机 IP，非 loopback — session 隔离已穿透）
  │
Session 1（交互桌面，UIA 唯一可见的会话）
  │
  ├── entry/http.py（常驻，0.0.0.0:56202）
  │     └── App.call(verb, args, caller) — in-process，零冷启动
  │           ├── 中间件链（redact → approve → record → retry）
  │           ├── 写锁（WRITE_VERBS 串行，读并行）
  │           └── Router → ad / cua provider → 上游二进制
  │
  ├── entry/relay.py（127.0.0.1:56201，MCP 路径）
  │     └── 每个 TCP 连接起一个 python -m dv.entry.mcp 子进程
  │           └── MCP stdio → App（同一份核心逻辑）
  │
  ├── cua-driver daemon（\\.\pipe\dv-cua，cua provider 上游）
  │
  └── agent-desktop（ad provider 上游，UIA 引擎）
```

**已完成：**
- HTTP Gateway 三端点全通（`/call`、`/verbs`、`/health`）
- Gateway 绑定 start/stop.bat 生命周期（隧道起来它起来，隧道断它断）
- relay / MCP 路径保留（hermes-mux 还在用）

**已完成（续）：** S1 全部、S2-1 / S2-3 / S2-4（见第 5 节）

**未完成：**
- S2-2 请求队列 + 优先级（未做）
- S3 桌面工具链式排队
- CI 集成（契约一键跑）
- CI 集成（契约一键跑）

## 2. Session 1 常驻层计划

### 2.1 当前架构（已就位）

```
entry/http.py
  ├── ThreadingHTTPServer（每个请求一个线程）
  ├── App 单例（预热一次，全进程共享）
  ├── 写锁（threading.Lock，WRITE_VERBS 串行）
  ├── 三个端点：
  │     POST /call   → App.call(verb, caller, **args)
  │     GET  /verbs  → Registry.all() 动词目录
  │     GET  /health → Router.health_sweep()
  └── X-Caller header → ref 归属 + 写锁 key
```

**设计原则：**
- 一个进程，一个 App 实例，零冷启动
- 写操作天然串行（UIA 单例，两个 agent 同时点会互踩）
- 读操作自由并行（snapshot、find、list_windows）
- 超时 180s 兜底（上游最长 120s）

### 2.2 近期优化（S1，1-2 天）

| 序 | 项 | 内容 | 为什么 |
|---|---|---|---|
| S1-1 | 通用客户端脚本 | `bin/dv-client.py` — 封装 POST /call，处理重试、超时、错误码映射 | 云 agent 不用自己写 MCP 桥，import 或 `python dv-client.py click --ref xxx` 就能用 |
| S1-2 | 请求幂等键 | POST /call 支持 `Idempotency-Key` header，重复键直接返回上次回执 | 网络抖动重试不会导致双击 |
| S1-3 | 健康检查增强 | /health 返回 uptime、请求计数、平均延迟、provider 状态 | 云 agent 和 mux 能感知 gateway 是否健康 |
| S1-4 | 优雅关闭 | SIGTERM 处理：拒绝新请求，等当前请求完成，清理 App | stop.bat 杀进程时不会丢中间态 |

### 2.3 并发模型（S2，排期）

**当前瓶颈分析：**

```
ThreadingHTTPServer
  └── 线程池（无上限，系统默认）
       └── App.call()
            ├── 读动词（snapshot, find, get）→ 无锁，可并行
            ├── 写动词（click, press, type）→ _write_lock 串行
            └── Provider.call()
                 ├── ad：子进程调用 agent-desktop.exe（IO 密集）
                 └── cua：named pipe 通信（IO 密集）
```

**问题：**
1. 线程数无上限 → 极端情况下资源耗尽
2. 写锁串行 → 高并发时排队，但没有优先级
3. 同一个 ref 被多个请求同时使用 → 竞态

**S2 方案：**

| 序 | 项 | 内容 |
|---|---|---|
| S2-1 | 线程池上限 | `ThreadPoolExecutor(max_workers=20)`，超出返回 429 |
| S2-2 | 请求队列 + 优先级 | 写操作进高优队列，读操作进普通队列；高优队列空时才处理普通 |
| S2-3 | ref 版本化 | AnchorStore 给每个 anchor 加版本号，调用时校验版本，过期自动刷新 |
| S2-4 | 请求去重 | 同一个 (caller, verb, args_hash) 在 500ms 内重复 → 返回缓存回执 |

**不做的：**
- 不用 asyncio 重写（当前线程模型够用，重写风险高）
- 不做 WebSocket（不需要推送，HTTP 足够）
- 不做分布式（单机单桌面，没有横向扩展需求）

### 2.4 桌面工具排队（S3，排期）

**场景：** drag 操作需要 click → hold → move → release 四个原子步骤，中间不能被打断。

**方案：** 在 middleware 层加一个 `SequentialMiddleware`，对同一个 caller 的请求按时间顺序排队执行。写动词自动进入 caller 的序列，读动词可以并行。

```
SequentialMiddleware（per-caller）
  ├── caller "agent-A" 发 click → 进队，执行
  ├── caller "agent-A" 发 drag  → 进队，等 click 完成
  ├── caller "agent-B" 发 snapshot → 并行，不占队
  └── caller "agent-A" 发 press → 进队，等 drag 完成
```

**不做的：**
- 不做全局排队（不同 caller 之间不需要互等）
- 不做超时打断（桌面操作本身有上游超时保护）

## 3. 云 agent 体验目标

### 3.1 理想体验

```python
# 云 agent 侧只需要这些
from dv_client import DVClient

client = DVClient("http://desktop-host:56202")

# 跟操作本地一样
windows = client.call("list_windows")
client.call("snapshot", pid=1234, window_id="w-123")
client.call("click", ref="btn_submit")
result = client.call("find", query="搜索按钮")
```

```bash
# 或者直接用 curl
curl -s -X POST http://desktop-host:56202/call \
  -H "X-Caller: my-agent" \
  -d '{"verb": "list_windows", "args": {}}' | jq
```

**云 agent 不需要知道：**
- relay 是什么
- MCP 协议
- Session 0 / Session 1 隔离
- ref 的 TTL 和重定位机制
- ad 和 cua 的区别

**它只需要知道：**
- Gateway 地址（一个 URL）
- 动词名字（从 /verbs 查）
- 参数（从 /verbs 的参数表看）

### 3.2 达到目标的路径

```
现在                 S1（近期）            S2（中期）            S3（远期）
  │                   │                   │                    │
curl 能打    →   客户端脚本封装    →    请求队列+优先级    →    桌面工具链式排队
MCP 桥接     →   幂等键+重试      →    ref 版本化        →    SequentialMiddleware
单请求响应   →   健康检查增强      →    线程池上限        →    按 caller 序列化
```

## 4. 代码结构（目标态）

```
<repo>\
├── dv/
│   ├── app.py                    # 核心分发（不动）
│   ├── middleware.py             # 中间件链（不动）
│   ├── router.py                 # 路由（不动）
│   ├── errors.py                 # 错误码（不动）
│   ├── ref.py                    # 锚点管理（S2 改：加版本号）
│   ├── registry.py / verbs/      # 动词表（不动）
│   ├── providers/
│   │   ├── base.py / fake.py     # 接口 + 假 provider（不动）
│   │   ├── ad.py                 # agent-desktop 适配（不动）
│   │   └── cua.py                # cua-driver 适配（不动）
│   ├── entry/
│   │   ├── mcp.py                # stdio MCP（不动，hermes-mux 用）
│   │   ├── relay.py              # TCP 中继（不动，MCP 路径用）
│   │   └── http.py               # ✅ HTTP Gateway（S1-1~4 迭代）
│   └── input_win.py              # 物理输入（F-08 修的时候动）
│   ├── tools/
│   │   ├── contract_run.py       # 契约执行器（不动）
│   │   ├── gen_verbs_doc.py      # VERBS.md 生成（不动）
│   │   ├── probe_*.py            # 探针（按需）
│   │   （客户端实际位置：仓库根 `bin/dv-client.py`，S1-1 ✅）
│   └── ...
├── docs/
│   ├── ADR-001-http-gateway.md   # Gateway 方案决策（已完成）
│   ├── ADR-002-concurrency.md    # 🆕 并发方案决策（S2 时写）
│   ├── ADR-003-sequential.md     # 🆕 桌面排队方案决策（S3 时写）
└── <本机运维目录>/              # 不在本仓
    ├── start.bat                 # ✅ 已更新（含 gateway 启动）
    ├── stop.bat                  # ✅ 已更新（含 gateway 停止）
    └── bin/
        └── tunnel.py             # 隧道（不动）
```

**原则：**
- 只改 entry/http.py，不动 app.py 以下的核心层
- 每个改动先写 ADR，再写代码，再更新台账
- 不合并职责（HTTP 只管传输，不管 MCP；排队只管顺序，不管路由）

## 5. 实施顺序总览

```
S0 ✅  HTTP Gateway（已完成）
S1 ✅ 通用客户端 + 幂等键 + 健康增强 + 优雅关闭
S2 ✅ 线程池上限 + 请求去重 + ref 版本化（S2-2 优先级队列未做；去重有 F-18 问题）
S3    桌面工具链式排队（per-caller SequentialMiddleware）
```

S0 → S1 → S2 → S3 线性推进，每一层完成后验证契约通过再进下一层。

## 6. 不做的事

- 不改 app.py 核心分发逻辑
- 不调试、不修 bug（归用户/其他 agent）
- 不用 asyncio 重写
- 不做 WebSocket
- 不做分布式
- 不碰用户浏览器 profile
- 不用 taskkill /F 杀进程（只按 PID 精确杀）
