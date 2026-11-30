# ADR-001: HTTP Gateway 替代逐侧专用 MCP 脚本

> 状态：已实现，已提交（commit cc485e6）
> 日期：2026-11-15
> 决策人：用户 + Hermes

## 0. 问题

### 现状

```
Session 0（SSH / 云 agent）
  └─ 每侧 agent 都要写一个 Python MCP 脚本
      └─ DV-RELAY 1 caller=xxx 前言
          └─ TCP → relay.py（每个连接起一个新子进程）
              └─ python -m dv.entry.mcp（stdio MCP）
                  └─ App.call()
```

### 痛点

| # | 问题 | 影响 |
|---|---|---|
| 1 | 每侧 agent 都要写专用 MCP 桥接脚本 | 每次接入新 agent = 新开发 |
| 2 | relay 每个 TCP 连接起一个新 `python -m dv.entry.mcp` 子进程 | 冷启动开销，无连接复用 |
| 3 | Session 0 的 `127.0.0.1` 与 Session 1 的 loopback 物理隔离 | 云 agent 无法直连 relay |
| 4 | MCP 协议本身有门槛 | 非 Python 环境接入困难 |
| 5 | 项目要开源，脚本散在各处 | 不可接受 |

### 约束

- 不破坏现有 MCP / relay 链路（hermes-mux 还在用它）
- `app.py` 核心分发逻辑不动
- 桌面工具排队先不管，后续处理
- 代码结构要适合开源

## 1. 方案：HTTP Gateway

### 架构

```
┌──────────────────────────────────────────────────────────┐
│ Session 0（云 agent / SSH / 任何网络可达方）              │
│                                                          │
│  curl POST http://<host>:56202/call                       │
│      {"verb": "click", "args": {"ref": "..."}}           │
│                                                          │
│  任何语言、任何框架，只要能发 HTTP 就能用                  │
└──────────────────────┬───────────────────────────────────┘
                       │ TCP（本机 IP，非 loopback）
                       ▼
┌──────────────────────────────────────────────────────────┐
│ Session 1（交互桌面，UIA 可见）                            │
│                                                          │
│  entry/http.py — 常驻进程，bind 0.0.0.0:56202            │
│  ┌────────────────────────────────────────────┐          │
│  │ POST /call                                 │          │
│  │   Body: {"verb": "...", "args": {...}}     │          │
│  │   Header: X-Caller: <caller-id>            │          │
│  │   → 解析 → App.call(verb, args, caller)    │          │
│  │   → 回执 JSON                               │          │
│  ├────────────────────────────────────────────┤          │
│  │ GET  /verbs                                │          │
│  │   → 动词目录                                │          │
│  ├────────────────────────────────────────────┤          │
│  │ GET  /health                               │          │
│  │   → {"ok": true, "providers": {...}}       │          │
│  └────────────────────────────────────────────┘          │
│                                                          │
│  内部调 App（in-process，不起子进程）                      │
│  App 内部路由到 ad / cua provider                         │
│  Provider 调上游二进制（UIA / SendInput）                  │
└──────────────────────────────────────────────────────────┘
```

### 网关职责

| 职责 | 方式 |
|---|---|
| 动词分发 | `App.call(verb, args, caller)` — in-process，零拷贝 |
| 调用者身份 | `X-Caller` header → ref 归属 + 写锁 key |
| 并发 | `ThreadPoolExecutor`，max_workers 配置化 |
| 超时 | per-request timeout，保护上游 120s 上限 |
| 错误映射 | 复用 `errors.py` 现有 10 个错误码 |
| 认证 | 后续加（API key / mTLS），v1 先留接口 |

## 2. 为什么选 HTTP 而不是其他方案

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| relay bind 0.0.0.0 | 改动最小 | 裸 TCP 字节流，无语义，客户端仍需 MCP 脚本 | ❌ 不解决核心问题 |
| named pipe + 每侧脚本 | 安全 | 客户端还是要写专用代码 | ❌ 不解决 |
| **HTTP Gateway** | curl 就能打，开放后任何语言都能接，自带线程模型，可加认证 | 需要新写一个文件 | ✅ |
| WebSocket | 双向，有推送能力 | 当前不需要推送，过度设计 | ❌ v2 再说 |

HTTP 是**你的对外契约**。加了 HTTP 之后，relay/MCP 路径保留给内部（hermes-mux），对外统一走 HTTP。

## 3. 文件变更

### 新增

| 文件 | 说明 |
|---|---|
| `dv/entry/http.py` | HTTP Gateway 常驻进程 |
| `dv/entry/http.py` 里的两个端点 | POST /call, GET /verbs, GET /health |

### 不改的

| 文件 | 原因 |
|---|---|
| `app.py` | 核心分发逻辑，通过 import 直接调用 |
| `relay.py` | MCP 路径保留，hermes-mux 依赖 |
| `entry/mcp.py` | 不动 |
| `providers/*.py` | 不动 |
| `registry.json` / `VERBS.md` | 不动 |

### 可选后续（不在本次范围）

| 文件 | 说明 |
|---|---|
| `dv/entry/http.py` 加认证中间件 | API key header 校验 |
| relay 改持久化模式 | 复用同一个 mcp 子进程而非每次新建 |
| hermes-mux 改走 HTTP | 去掉 relay，mux 直接调 gateway |

## 4. 并发模型

```
entry/http.py 常驻进程
  └─ ThreadPoolExecutor(max_workers=N)
      └─ 每个请求一个线程
          └─ App.call(verb, args, caller)
              └─ 内部写锁（middleware 层已有）→ 写操作串行
                  └─ Provider.call()
                      └─ 上游二进制
```

- **读操作**（snapshot, find, get, list_windows）可并行
- **写操作**（click, press, type 等）通过 middleware 层的写锁串行
- 高并发先靠线程池消化，写锁天然限流
- 桌面工具排队（drag 链式操作等）后续单独处理

## 5. 安全

| 层面 | 措施 | 状态 |
|---|---|---|
| 网络 | bind 0.0.0.0 默认，生产可 bind 具体 IP 或加防火墙规则 | v1 |
| 认证 | 预留 `X-API-Key` header 校验接口，v1 可选关闭 | v1 留口 |
| 调用者隔离 | `X-Caller` header → ref 归属 + 写锁 key（现有机制复用） | 已有 |
| 超时 | per-request timeout，防止挂死 | v1 |

## 6. 启动方式

```bash
# 前台
cd /path/to/verbdesk && python -m dv.entry.http --port 56202

# 后台（自启）
pythonw <repo>\dv\entry\http.py --port 56202
```

自启快捷方式放 `Startup\` 目录，跟 relay 平级。

## 7. 客户端调用示例

```bash
# 动词目录
curl http://127.0.0.1:56202/verbs

# 执行动词
curl -X POST http://127.0.0.1:56202/call \
  -H "Content-Type: application/json" \
  -H "X-Caller: my-agent" \
  -d '{"verb": "click", "args": {"ref": "btn_submit"}}'

# 健康检查
curl http://127.0.0.1:56202/health
```

## 8. F-08 影响评估

F-08（press 定向）的调试不需要改 HTTP gateway——它调的是同一份 `app.py` → `ad._b_press` / `cua` 的同一代码路径。gateway 只是多了一层 HTTP 传输，不影响行为。

F-08 的后续三条路径（手动点前台 / 换前台入口 / 双窗口后台）照样在原代码上做，不受影响。

## 9. 实施顺序

| 序 | 步骤 | 说明 |
|---|---|---|
| 1 | 写 `dv/entry/http.py` | 核心实现 |
| 2 | 起进程，curl 打通 | 端到端验证 |
| 3 | 跑契约确认行为一致 | `python tools/contract_run.py` |
| 4 | 加自启快捷方式 | Startup\ 目录 |
| 5 | relay / mux 迁移到 HTTP | 后续，不急 |
| 6 | 加认证 | 后续 |
