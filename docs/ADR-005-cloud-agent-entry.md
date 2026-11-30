# ADR-005: 云 agent 统一接入与请求生命周期

> 状态：已实现并更新生产，验收通过

## 定位
调用方是拥有自己云电脑的 agent，通过网络连接 Windows 执行服务。profile不是安全主体，API key对应caller。保持双击按需启动，不新增自动启动。

## 决策
HTTP gateway为统一执行入口。MCP为云电脑可运行的HTTP适配器；relay认证后启动适配器，不再启动本地provider App。旧无key relay调用拒绝，现有客户端需迁移凭据配置。

请求记录提供caller隔离的查询与取消，排队与执行分开计时；运行中取消不宣称撤销已发生的动作。有限容量与终态TTL回收。caller App闲置30分钟且无活跃调用时回收，旧ref自然失效。

API key接入先提供脚本：服务端签发/撤销，云电脑隐藏录入与配置、身份检查。key不出现在命令参数或日志。

## 实施记录

新增dv/client.py、dv/requests.py、dv/entry/remote.py及tools/agent_access.py与测试；扩展App闲置回收、scheduler指标、HTTP请求生命周期、MCP/relay认证转发。实施中的检查点已由下列最终验收替代。

## 最终验收与边界

- 全套178项，2项环境跳过，0失败/错误。报告reports/adr003/production/adr005-tests.json。
- 临时真实gateway/relay端到端7/7：identity、快照、异步快照、计时、CLI check、无key旧relay拒绝、relay认证调用gateway。临时56204/56205进程结束，临时key/config删除。报告adr005-live.json。
- 受保护安装更新，核心4文件hash读回匹配；生产本机/VPS各6/6、local-mcp身份和/runtime读回成功。报告adr005-production.json。
- 本机默认配置已安全录入独立local-mcp普通gui,shell凭据；重启驻留relay，实际relay.py --connect调用list_windows成功，caller=local-mcp且带request_id。修复直接脚本运行时同目录http.py遮蔽标准库问题。
- 云电脑录入脚本 tools/agent_access.py 及使用说明 docs/CLOUD-AGENT-ACCESS.md 可用；VPS 上的普通 key 保持有效。
- running取消是协作意图，不强停已执行provider；shell后台job仍用原job生命周期；请求记录内存256条/终态300秒，重启清空，不提供持久恢复。caller空闲回收采用惰性触发；不会销毁provider daemon已有上游会话，本轮仅回收本地状态。
- CLI为可信本机开发执行入口；远端服务入口MCP/relay统一转发HTTP。无新增开机自启。Git执行仍拒绝，未提交/推送。
